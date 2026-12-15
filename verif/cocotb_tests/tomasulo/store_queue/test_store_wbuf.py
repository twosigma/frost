#    Copyright 2026 John Goodacre
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Post-commit write buffer (store_wbuf) unit tests.

A Python store queue presents committed stores on the buffer's SQ port under
its credit, an L1D model gives random credit and returns in-order completions
with variable latency, and a load checker probes the buffer during the stream.
Checks:

- no lost store: after the stream stops and the buffer drains, every byte the
  router wrote equals the last value the SQ wrote to it;
- per-byte order: the values the router writes to a byte follow the order in
  which the SQ wrote them (an older value never follows a newer one);
- L1D contract: a drain write follows a cycle with L1D credit; at most two
  drains outstanding; a zero write alone; pass-through only when empty;
- forwarding: a forwarded byte equals the latest value the SQ wrote before
  the check cycle; a check with no match has every byte of its dword (block
  for cbo.zero) already written by the router;
- o_sq_store_pending covers every buffered store through its final completion;
- a waiting SQ cursor overrides both gathering and yielding to loads.

The byte-reuse test checks that repeated byte stores extend gathering only
within one sector between fences.
"""

import random
from collections import deque
from typing import Any, NamedTuple

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

BASE = 0x8000_0000
SIZE_BYTES = [1, 2, 4, 8]
MASK64 = (1 << 64) - 1


class PendingWrite(NamedTuple):
    """A router beat whose completion may be delayed behind earlier beats."""

    due: int
    addr: int
    drain: bool
    zero: bool


def strobe(size: int, off: int) -> int:
    """Return the 8-lane strobe of an access (riscv_pkg::mem_strobe_for)."""
    if size == 0:
        return 1 << off
    if size == 1:
        return 0x3 << (off & 6)
    if size == 2:
        return 0xF0 if off & 4 else 0x0F
    return 0xFF


class Model:
    """Byte histories of the SQ's writes and the router's writes."""

    def __init__(self) -> None:
        """Start with empty histories and images."""
        self.hist: dict[int, list[int]] = {}  # byte addr -> values in SQ write order
        self.pos: dict[int, int] = {}  # byte addr -> index of the last router write
        self.mem: dict[int, int] = {}  # router-written image
        self.latest: dict[int, int] = {}  # SQ-written image

    def sq_write(self, addr: int, data: int, strb: int, zero: bool) -> None:
        """Record one SQ write, a zeroed 64-byte block when zero is set."""
        if zero:
            base = addr & ~63
            for i in range(64):
                self._sq_byte(base + i, 0)
            return
        for b in range(8):
            if strb >> b & 1:
                self._sq_byte((addr & ~7) + b, (data >> (8 * b)) & 0xFF)

    def _sq_byte(self, a: int, v: int) -> None:
        self.hist.setdefault(a, []).append(v)
        self.latest[a] = v

    def router_write(self, addr: int, data: int, strb: int, zero: bool) -> None:
        """Check one router write against the SQ's byte histories."""
        if zero:
            base = addr & ~63
            for i in range(64):
                self._router_byte(base + i, 0)
            return
        for b in range(8):
            if strb >> b & 1:
                self._router_byte((addr & ~7) + b, (data >> (8 * b)) & 0xFF)

    def _router_byte(self, a: int, v: int) -> None:
        h = self.hist.get(a, [])
        start = self.pos.get(a, 0)
        for i in range(start, len(h)):
            if h[i] == v:
                self.pos[a] = i
                self.mem[a] = v
                return
        raise AssertionError(
            f"byte {a:#x}: router wrote {v:#x}, not a value at or after SQ write #{start} "
            f"(history {h})"
        )


async def reset(dut: Any) -> None:
    """Clear every input and pulse the reset."""
    for name in (
        "i_fence",
        "i_sq_write_en",
        "i_sq_write_addr",
        "i_sq_write_data",
        "i_sq_write_byte_en",
        "i_sq_write_size",
        "i_sq_write_buffered",
        "i_sq_write_is_mmio",
        "i_sq_write_is_cached",
        "i_sq_write_sc",
        "i_sq_write_zero",
        "i_sq_write_more",
        "i_sq_write_tag",
        "i_sq_waits_drain",
        "i_l1d_store_ready",
        "i_l1d_store_pending",
        "i_write_done",
        "i_write_error",
        "i_check_capture_valid",
        "i_check_addr",
        "i_check_size",
        "i_lq_launch_blocked",
    ):
        getattr(dut, name).value = 0
    dut.i_rst_n.value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1


async def run_stream(
    dut: Any,
    seed: int,
    n_stores: int,
    span: int,
    p_store: float,
    p_ready: float,
    p_blocked: float,
    p_zero: float,
    p_pass: float,
    p_seq: float = 0.0,
    p_pause: float = 0.0,
    seq_sizes: tuple = (0, 0, 1, 2, 3),
    max_delay: int = 9,
) -> dict[str, int]:
    """Drive a random SQ store stream and check the router's writes against the model."""
    rng = random.Random(seed)
    delay_rng = random.Random(seed ^ 0xD0CE)
    clock = Clock(dut.i_clk, 10, unit="ns")
    clock.start()
    await reset(dut)
    m = Model()
    stats = {"fwd": 0, "wait": 0, "none": 0, "drains": 0, "absorbed": 0, "pass": 0}

    sq_out = 0  # SQ writes awaiting o_sq_write_done
    next_write: Any = None  # the write the SQ launches in the next cycle
    waiting_pass = None  # keep the serial store at the cursor until it can launch
    pend_l1d = 0  # cycles of L1D pending left
    prev_ready = 0
    writes: deque[PendingWrite] = deque()
    absorb_done = False
    check_prev = None  # address, size, byte histories and unanswered drain match
    issued = 0
    cycle = 0
    idle_cycles = 0
    seq_addr = [BASE]
    pause = [0]

    def make_store() -> tuple:
        kind = rng.random()
        if rng.random() < p_seq:
            # A sequential stream: the next naturally aligned element.
            size = rng.choice(seq_sizes)
            a = (seq_addr[0] + (1 << size) - 1) & ~((1 << size) - 1)
            if a >= BASE + span:
                a = BASE
            seq_addr[0] = a + (1 << size)
            nbytes = 1 << size
            value = rng.getrandbits(8 * nbytes)
            data = 0
            for rep in range(8 // nbytes):
                data |= value << (8 * nbytes * rep)
            return (a, data, strobe(size, a & 7), size, False, False)
        if kind < p_zero:
            addr = BASE + (rng.randrange(span) & ~63)
            return (addr, 0, 0xFF, 3, True, False)
        if kind < p_zero + p_pass:
            # A pass-through (uncached) store, outside the cached window.
            size = rng.randrange(4)
            off = rng.randrange(8) & ~((1 << size) - 1)
            addr = 0x1000 + (rng.randrange(64) & ~7) + off
            return (addr, rng.getrandbits(64), strobe(size, off), size, False, True)
        size = rng.randrange(4)
        off = rng.randrange(8) & ~((1 << size) - 1)
        addr = BASE + (rng.randrange(span) & ~7) + off
        nbytes = 1 << size
        value = rng.getrandbits(8 * nbytes)
        data = 0
        for r in range(8 // nbytes):
            data |= value << (8 * nbytes * r)
        return (addr, data, strobe(size, off), size, False, False)

    while True:
        await FallingEdge(dut.i_clk)
        cycle += 1
        # ---- last cycle's check result (registered on the edge) ----
        if check_prev is not None:
            fwd = int(dut.o_forward.value)
            match, canf, fdata = fwd >> 65 & 1, fwd >> 64 & 1, fwd & MASK64
            caddr, csize, snap, awaiting_done = check_prev
            lmask = strobe(csize, caddr & 7)
            if match and canf:
                stats["fwd"] += 1
                for b in range(8):
                    if lmask >> b & 1:
                        a = (caddr & ~7) + b
                        exp = snap[a][0]
                        got = (fdata >> (8 * b)) & 0xFF
                        assert exp is not None and got == exp, (
                            f"cycle {cycle}: forward byte {a:#x} = {got:#x}, expected {exp}"
                        )
            elif match:
                stats["wait"] += 1
            else:
                stats["none"] += 1
                assert not awaiting_done, f"cycle {cycle}: lost match before drain done"
                for a, (latest, written) in snap.items():
                    assert latest == written, (
                        f"cycle {cycle}: no match for {caddr:#x} but byte {a:#x} latest "
                        f"{latest} is not written ({written})"
                    )
            check_prev = None

        # ---- this cycle's check: the buffer holds the SQ writes before now ----
        do_check = rng.random() < 0.7
        if do_check:
            csize = rng.randrange(4)
            coff = rng.randrange(8) & ~((1 << csize) - 1)
            caddr = BASE + (rng.randrange(span) & ~7) + coff
            dut.i_check_capture_valid.value = 1
            dut.i_check_addr.value = caddr
            dut.i_check_size.value = csize
            snap = {}
            for b in range(8):
                a = (caddr & ~7) + b
                snap[a] = (m.latest.get(a), m.mem.get(a))
            awaiting_done = any(
                w.drain and (w.addr ^ caddr) < (64 if w.zero else 8) for w in writes
            )
            check_prev = (caddr, csize, snap, awaiting_done)
        else:
            dut.i_check_capture_valid.value = 0

        # ---- the SQ's write this cycle ----
        sq_write = next_write
        next_write = None
        if sq_write is not None:
            addr, data, strb, size, zero, uncached = sq_write
            dut.i_sq_write_en.value = 1
            dut.i_sq_write_addr.value = addr
            dut.i_sq_write_data.value = data
            dut.i_sq_write_byte_en.value = strb
            dut.i_sq_write_size.value = size
            dut.i_sq_write_is_cached.value = 0 if uncached else 1
            dut.i_sq_write_zero.value = 1 if zero else 0
            m.sq_write(addr, data, strb, zero)
            sq_out += 1
            if uncached:
                stats["pass"] += 1
            else:
                stats["absorbed"] += 1
        else:
            dut.i_sq_write_en.value = 0
            dut.i_sq_write_zero.value = 0

        # ---- L1D / memory: dones in order ----
        done = writes[0] if writes and writes[0].due <= cycle else None
        dut.i_write_done.value = int(done is not None)
        dut.i_sq_waits_drain.value = int(waiting_pass is not None)
        ready = 1 if rng.random() < p_ready else 0
        dut.i_l1d_store_ready.value = ready
        l1dp = 1 if pend_l1d else 0
        dut.i_l1d_store_pending.value = l1dp
        pend_l1d = max(0, pend_l1d - 1)
        dut.i_lq_launch_blocked.value = 1 if rng.random() < p_blocked else 0
        await Timer(1, unit="ns")

        # ---- combinational outputs this cycle ----
        en = int(dut.o_write_en.value)
        drain = int(dut.o_drain_write.value)
        empty = int(dut.o_empty.value)
        pending = int(dut.o_sq_store_pending.value)
        assert pending == int(l1dp or not empty), (
            f"cycle {cycle}: pending does not cover"
        )
        if writes and writes[0].drain:
            assert not empty, f"cycle {cycle}: freed before drain done"
        if en:
            waddr = int(dut.o_write_addr.value)
            wdata = int(dut.o_write_data.value)
            wstrb = int(dut.o_write_byte_en.value)
            wzero = int(dut.o_write_zero.value)
            if drain:
                assert prev_ready, f"cycle {cycle}: drain write without L1D credit"
                assert int(dut.o_write_is_cached.value) == 1
                # The registered launch already consumed credit before this
                # cycle's done. Count both beats even when they overlap a pop.
                assert len(writes) < 2, f"cycle {cycle}: three drains outstanding"
                if writes:
                    assert writes[0].drain and not (wzero or writes[0].zero)
                stats["drains"] += 1
                pend_l1d = max(pend_l1d, rng.randrange(1, 6))
            else:
                assert empty and not writes
                assert sq_write is not None and sq_write[5], (
                    f"cycle {cycle}: router write is neither a drain nor a pass-through"
                )
            m.router_write(waddr, wdata, wstrb, bool(wzero))
            due = cycle + delay_rng.randint(1, max_delay)
            writes.append(PendingWrite(due, waddr, bool(drain), bool(wzero)))
        if done is not None:
            writes.popleft()
        prev_ready = ready
        assert int(dut.o_sq_write_done.value) == int(
            absorb_done or (done is not None and not done.drain)
        ), f"cycle {cycle}: completion routed to the wrong owner"
        absorb_done = sq_write is not None and not sq_write[5]
        if int(dut.o_sq_write_done.value):
            assert sq_out > 0
            sq_out -= 1

        # ---- the SQ's launch decision for the next cycle ----
        credit = int(dut.o_sq_store_ready.value)
        if pause[0]:
            pause[0] -= 1
        elif rng.random() < p_pause:
            pause[0] = rng.randrange(5, 40)
        if (
            waiting_pass is None
            and issued < n_stores
            and not pause[0]
            and rng.random() < p_store
        ):
            st = make_store()
            if st[5]:
                waiting_pass = st
            elif credit and (not writes or writes[0].drain):
                next_write = st
                issued += 1
        if waiting_pass and sq_out == 0 and sq_write is None and not pending:
            next_write = waiting_pass
            waiting_pass = None
            issued += 1

        if (
            issued >= n_stores
            and empty
            and sq_out == 0
            and next_write is None
            and not writes
        ):
            idle_cycles += 1
            if idle_cycles > 4:
                break
        assert cycle < 200 * n_stores + 2000, "buffer did not drain"

    clock.stop()
    for a, v in m.latest.items():
        assert m.mem.get(a) == v, (
            f"lost store: byte {a:#x} latest {v:#x}, memory {m.mem.get(a)}"
        )
    dut._log.info(f"store_wbuf seed {seed}: {stats}")
    return stats


@cocotb.test()
async def test_byte_reuse_window(dut: Any) -> None:
    """Only repeated bytes within a sector and fence interval get an extra cycle."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await reset(dut)
    dut.i_l1d_store_ready.value = 1
    dut.i_sq_write_is_cached.value = 1

    async def cycle() -> None:
        await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)

    async def isolated_store(addr: int, size: int, expected: int) -> None:
        dut.i_sq_write_addr.value = addr
        dut.i_sq_write_size.value = size
        dut.i_sq_write_byte_en.value = strobe(size, addr & 7)
        dut.i_sq_write_en.value = 1
        await cycle()
        dut.i_sq_write_en.value = 0
        assert int(dut.o_sq_write_done.value)
        for waited in range(1, expected + 1):
            await cycle()
            assert int(dut.o_drain_write.value) == int(waited == expected)
        await cycle()
        dut.i_write_done.value = 1
        await cycle()
        dut.i_write_done.value = 0
        assert int(dut.o_empty.value)

    await isolated_store(BASE, 0, 5)
    await isolated_store(BASE + 8, 0, 5)
    await isolated_store(BASE, 0, 6)
    for i in range(1, 32):
        if i != 8:
            await isolated_store(BASE + i, 0, 5)
    await isolated_store(BASE, 0, 6)
    await isolated_store(BASE + 31, 0, 6)
    await isolated_store(BASE + 4096, 0, 5)
    for i in range(1, 32):
        await isolated_store(BASE + 4096 + i, 0, 5)
    await isolated_store(BASE + 4096, 2, 5)
    await isolated_store(BASE + 4096, 0, 5)
    for i in range(1, 32):
        await isolated_store(BASE + 4096 + i, 0, 5)
    dut.i_fence.value = 1
    await cycle()
    dut.i_fence.value = 0
    await isolated_store(BASE + 4096, 0, 5)


@cocotb.test()
async def test_waiting_cursor_and_late_done(dut: Any) -> None:
    """Force an open sector to drain, fill both credits and delay its last done."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await reset(dut)
    dut.i_l1d_store_ready.value = 1
    dut.i_lq_launch_blocked.value = 1
    dut.i_sq_write_is_cached.value = 1
    dut.i_sq_write_size.value = 3
    dut.i_sq_write_byte_en.value = 0xFF
    data = 0x1122_3344_5566_7788
    for beat in range(3):
        dut.i_sq_write_en.value = 1
        dut.i_sq_write_addr.value = BASE + 8 * beat
        dut.i_sq_write_data.value = data + beat
        await FallingEdge(dut.i_clk)
        assert dut.o_sq_write_done.value and not dut.o_write_en.value
        assert int(dut.o_count.value) == 1

    # A single open entry is below the pressure threshold. Only the waiting
    # cursor can override both the gather window and the blocked load here.
    dut.i_sq_write_en.value = 0
    dut.i_sq_waits_drain.value = 1
    dut.i_check_capture_valid.value = 1
    dut.i_check_addr.value = BASE
    dut.i_check_size.value = 3
    await FallingEdge(dut.i_clk)
    assert not dut.o_write_en.value

    async def tick(*, done: bool = False, launch: int | None = None) -> None:
        """Check each registered launch and the oldest dword's lifetime."""
        dut.i_write_done.value = int(done)
        await Timer(1, unit="ns")
        assert not dut.o_sq_write_done.value
        assert int(dut.o_count.value) == 1 and dut.o_sq_store_pending.value
        await FallingEdge(dut.i_clk)
        assert bool(dut.o_write_en.value) == (launch is not None)
        assert bool(dut.o_drain_write.value) == (launch is not None)
        if launch is not None:
            assert int(dut.o_write_addr.value) == BASE + 8 * launch
            assert int(dut.o_write_data.value) == data + launch
            assert int(dut.o_write_byte_en.value) == 0xFF
        assert int(dut.o_forward.value) == (3 << 64) | data

    await tick(launch=0)
    await tick(launch=1)
    for _ in range(5):
        await tick()
    # The first done makes room for the third decision on that very edge.
    await tick(done=True, launch=2)
    await tick()
    await tick(done=True)
    for _ in range(12):
        await tick()
    await tick(done=True)
    assert dut.o_empty.value and not dut.o_sq_store_pending.value
    dut.i_write_done.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_forward.value) >> 64 == 0
    assert not dut.o_sq_write_done.value and not dut.o_write_en.value


@cocotb.test()
async def test_merge_stream(dut: Any) -> None:
    """Dense stores to a few sectors: merging, forwarding, ordering."""
    s = await run_stream(dut, 1, 3000, 128, 0.8, 0.7, 0.3, 0.0, 0.0)
    assert s["fwd"] > 0 and s["drains"] < s["absorbed"]


@cocotb.test()
async def test_wide_mixed(dut: Any) -> None:
    """Wider spread, zero blocks, pass-through stores, slow L1D credit."""
    await run_stream(dut, 2, 3000, 1024, 0.6, 0.4, 0.5, 0.05, 0.03)


@cocotb.test()
async def test_sequential_streams(dut: Any) -> None:
    """Measure coalescing at the L1D's normal next-cycle write latency."""
    # Delayed completions can fill the buffer and stall absorption past the
    # gather window. Keep the original latency for these ratio thresholds.
    s = await run_stream(
        dut, 3, 4000, 4096, 0.9, 0.5, 0.4, 0.0, 0.0, p_seq=0.95, max_delay=1
    )
    assert s["drains"] * 10 < s["absorbed"] * 7, s
    s = await run_stream(
        dut,
        5,
        4000,
        4096,
        0.9,
        0.5,
        0.4,
        0.0,
        0.0,
        p_seq=1.0,
        seq_sizes=(0,),
        max_delay=1,
    )
    assert s["drains"] * 5 < s["absorbed"], s


@cocotb.test()
async def test_pass_through(dut: Any) -> None:
    """Uncached stores at the SQ cursor wait for buffered stores to drain."""
    s = await run_stream(
        dut, 4, 3000, 512, 0.8, 0.6, 0.3, 0.02, 0.2, p_seq=0.5, p_pause=0.05
    )
    assert s["pass"] > 10, s


@cocotb.test()
async def test_random_seeds(dut: Any) -> None:
    """Several random mixes."""
    for seed in range(10, 16):
        rng = random.Random(seed)
        await run_stream(
            dut,
            seed,
            1500,
            rng.choice([64, 256, 4096]),
            rng.uniform(0.3, 1.0),
            rng.uniform(0.2, 1.0),
            rng.uniform(0.0, 0.9),
            rng.uniform(0.0, 0.1),
            rng.uniform(0.0, 0.2),
            p_seq=rng.uniform(0.0, 0.9),
            p_pause=rng.uniform(0.0, 0.05),
        )


@cocotb.test()
async def test_four_dword_drain_under_load_pressure(dut: Any) -> None:
    """Keep load yielding asserted while one sector merges until its age limit."""
    Clock(dut.i_clk, 10, unit="ns").start()
    dut.i_sq_waits_drain.value = 0
    await reset(dut)
    dut.i_lq_launch_blocked.value = 1
    dut.i_l1d_store_ready.value = 1
    dut.i_sq_write_is_cached.value = 1
    dut.i_sq_write_byte_en.value = 255
    dut.i_sq_write_size.value = 3
    await FallingEdge(dut.i_clk)
    expected = [0] * 4
    writes: list[int] = []
    done = 0
    for cycle in range(72):
        # The first write allocates. Keep merging until the 16th skipped turn.
        send = cycle < 17
        lane = cycle % 4
        dut.i_sq_write_en.value = int(send)
        dut.i_sq_write_addr.value = BASE + 8 * lane
        dut.i_sq_write_data.value = 100 + cycle
        dut.i_write_done.value = done
        await Timer(1, unit="ns")
        if send:
            assert dut.o_sq_store_ready.value
            expected[lane] = 100 + cycle
        assert int(dut.o_count.value) <= 1
        assert bool(dut.o_sq_write_done.value) == (1 <= cycle <= 17)
        done = int(dut.o_write_en.value)
        if done:
            lane = len(writes)
            assert dut.o_drain_write.value and dut.o_write_is_cached.value
            assert int(dut.o_write_addr.value) == BASE + lane * 8
            assert int(dut.o_write_data.value) == expected[lane]
            assert int(dut.o_write_byte_en.value) == 255
            writes.append(cycle)
        await FallingEdge(dut.i_clk)
    assert dut.o_empty.value
    assert writes == [18, 35, 52, 69], writes
    dut._log.info("Four dword writes on clocks %s from allocation", writes)
