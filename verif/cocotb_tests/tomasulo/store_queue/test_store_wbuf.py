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
The reference gathers only into the open tail and predicts each registered
drain, including byte masks, last beats, credits and completion ownership.
It tracks repeated same-sector byte writes that extend the gather window.
It checks the youngest entry holding a requested byte and capture-edge
hazards, the fill veto for the whole dword in every cycle, the full serial
pass-through tuple and error, and both final byte images. A separate test
forces a waiting SQ cursor to override gathering and load priority.

Every cycle also compares the two sets of buffered beats and the veto that
the load queue's exclusion check reads: no buffered beat may be missing from
them, except one absorbed in the last cycle, which the SQ still names. A
directed test steps them through allocation, merging, zero blocks, the last
completion and pass-through writes.

The byte-reuse test checks that repeated byte stores extend gathering only
within one sector between fences.

On an RVY build (FROST_RVY=1) the forwarding result is wider and the buffer
has a capability lane per granule: directed tests check a capability store's
single drain write and forward, the tag clear when a scalar store merges into
a buffered capability, and a random stream of capability, scalar and zero
stores checks memory bytes and tags and every forward against the program.
"""

import random
from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.byte_coverage import Cases
from cocotb_tests.clock_start import start_clock_low
from config import RVY

BASE = 0x8000_0000


class Write(NamedTuple):
    """SQ and router write packet in port order."""

    addr: int
    data: int
    byte_en: int
    size: int
    zero: bool = False
    sc: bool = False
    is_mmio: bool = False
    is_cached: bool = True
    buffered: bool = False
    more: bool = False
    tag: int = 0

    @property
    def serial(self) -> bool:
        """Only plain cached writes and cached zero blocks gather."""
        return self.sc or self.is_mmio or not self.is_cached

    def apply(self, image: dict[int, int]) -> None:
        """Install the enabled bytes only."""
        if self.zero:
            image.update(dict.fromkeys(range(self.addr, self.addr + 64), 0))
        else:
            for lane in range(8):
                if self.byte_en >> lane & 1:
                    image[(self.addr & ~7) + lane] = self.data >> (8 * lane) & 255


@dataclass
class Entry:
    """Keep the entire sector available for forwarding until final ack."""

    sector: int
    zero: bool
    buffered: bool
    image: dict[int, int] = field(default_factory=dict)
    unsent: set[int] = field(default_factory=set)
    sealed: bool = False


class PendingWrite(NamedTuple):
    """A drain frees its owner on the last beat's ack. Serial writes have no entry."""

    due: int
    packet: Write
    owner: Entry | None
    last: bool
    error: bool


def beat_sets(beats: Iterable[int]) -> tuple[int, int]:
    """Return the sets of address bits [6:3] and {[8:7],[5:4]} over some beats."""
    keys = {beat & 63 for beat in beats}
    present_a = sum(1 << low for low in {key & 15 for key in keys})
    groups = {(key >> 4) << 2 | (key >> 1 & 3) for key in keys}
    return present_a, sum(1 << group for group in groups)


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
    """Ordered gather list, pending drain port and load-check pipeline."""

    def __init__(self) -> None:
        """Start with empty histories and images."""
        self.mem: dict[int, int] = {}
        self.latest: dict[int, int] = {}
        self.entries: list[Entry] = []
        self.launch: tuple[Write, Entry, bool] | None = None
        self.idle = self.age = 0
        self.byte_sector: int | None = None
        self.seen_bytes: set[int] = set()
        self.extend_gather = False
        self.blocked = self.force = False

    def excluded(self) -> tuple[int, int]:
        """Return the beat sets of the entries. A zero block names its low sector."""
        return beat_sets(
            beat
            for e in self.entries
            for beat in (
                range(e.sector >> 3, (e.sector >> 3) + 4)
                if e.zero
                else {addr >> 3 for addr in e.image}
            )
        )

    def probe(
        self, addr: int, size: int, absorb: Write | None, stats: Counter[str]
    ) -> tuple[int, int, int, bool]:
        """Predict match, can_forward, requested bytes and a registered drain request."""
        word = addr & ~7
        mask = strobe(size, addr & 7)
        current = absorb is not None and (
            (addr & ~63) == absorb.addr
            if absorb.zero
            else (absorb.addr & ~7) == word and bool(mask & absorb.byte_en)
        )
        if current:
            stats["overlap"] += 1
        for e in reversed(self.entries):
            if not any(a in e.image for a in range(addr, addr + (1 << size))):
                stats["beside"] += any(word + i in e.image for i in range(8))
                continue
            if e.zero or any(a not in e.image for a in range(addr, addr + (1 << size))):
                stats["zero_wait" if e.zero else "partial"] += 1
                return 1, 0, 0, True
            data = int.from_bytes(
                bytes(e.image[a] for a in range(addr, addr + (1 << size))), "little"
            )
            return 1, int(not current), data, False
        return int(current), 0, 0, False

    def fill_veto(self, addr: int, absorb: Write | None) -> bool:
        """Tell whether an entry or this cycle's write holds a byte of the dword."""
        word = addr & ~7
        if absorb is not None:
            if (addr ^ absorb.addr) & ~(63 if absorb.zero else 7) == 0:
                return True
        return any(word + i in e.image for e in self.entries for i in range(8))

    def step(
        self,
        write: Write | None,
        ready: bool,
        blocked: bool,
        force: bool,
        writes: deque[PendingWrite],
        done: PendingWrite | None,
    ) -> None:
        """Reserve next cycle's port before merging the incoming write."""
        absorb = write if write is not None and not write.serial else None
        self.launch = None
        head = next((e for e in self.entries if e.unsent), None)
        urgent = self.force or self.age >= 16
        tail = self.entries[-1] if self.entries else None
        gather = (
            head is not None
            and head is tail
            and not urgent
            and (
                absorb is not None
                or (not head.zero and not head.sealed and self.idle < 4)
            )
        )
        yielding = self.blocked and len(self.entries) < 3 and not urgent
        room = len(writes) - int(done is not None) < 2
        if (
            head is not None
            and not gather
            and not yielding
            and ready
            and room
            and not (head.zero and writes)
            and not any(w.packet.zero for w in writes)
        ):
            head.sealed = True
            addr = min(head.unsent)
            head.unsent.remove(addr)
            mask = sum(1 << i for i in range(8) if addr + i in head.image)
            data = sum(head.image.get(addr + i, 0) << (8 * i) for i in range(8))
            behind = next((e for e in self.entries if e is not head and e.unsent), None)
            more = not head.zero and (
                bool(head.unsent) or (behind is not None and not behind.zero)
            )
            self.launch = (
                Write(
                    addr, data, mask, 3, head.zero, buffered=head.buffered, more=more
                ),
                head,
                not head.unsent,
            )
        if absorb:
            sector = absorb.addr & ~31
            if (
                tail is None
                or tail.sealed
                or tail.zero
                or absorb.zero
                or tail.sector != sector
                or (tail is head and urgent)
            ):
                tail = Entry(sector, absorb.zero, absorb.buffered)
                self.entries.append(tail)
            absorb.apply(tail.image)
            tail.unsent.add(absorb.addr & ~7)
        if done is not None and done.last:
            assert self.entries.pop(0) is done.owner
        self.age = self.age + 1 if head is not None and self.launch is None else 0
        self.idle = 0 if absorb or self.extend_gather else self.idle + 1
        self.extend_gather = False
        if write is not None:
            if absorb is None or write.zero or write.size != 0:
                self.seen_bytes.clear()
            else:
                sector = write.addr & ~31
                if sector != self.byte_sector:
                    self.byte_sector = sector
                    self.seen_bytes.clear()
                self.extend_gather = write.addr in self.seen_bytes
                self.seen_bytes.add(write.addr)
        self.blocked, self.force = blocked, force


def fwd_width(dut: Any) -> int:
    """Return the forwarding result's data width (riscv_pkg::ValW)."""
    return len(dut.o_forward) - 2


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
        "i_sq_write_cap",
        "i_sq_write_hi",
        "i_sq_write_ctag",
        "i_check_cap",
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
    stats: Counter[str] = Counter()
    traffic = random.Random(seed ^ 0x5CA1)

    sq_out = 0  # SQ writes awaiting o_sq_write_done
    next_write: Write | None = None  # the write the SQ launches in the next cycle
    waiting_pass = None  # keep the serial store at the cursor until it can launch
    pend_l1d = 0  # cycles of L1D pending left
    prev_ready = 0
    writes: deque[PendingWrite] = deque()
    absorb_done = False
    sets = (0, 0)  # the entries' beat sets of the cycle before
    exclude_veto = False
    queued = (0, 0)  # the SQ's names for the write absorbed in the cycle before
    check_prev = None
    staged: int | None = None  # the check address, held between captures
    issued = 0
    cycle = 0
    idle_cycles = 0
    seq_addr = [BASE]
    pause = [0]

    def make_store() -> Write:
        kind = rng.random()
        serial = False
        sc = mmio = False
        if rng.random() < p_seq:
            size = rng.choice(seq_sizes)
            addr = (seq_addr[0] + (1 << size) - 1) & ~((1 << size) - 1)
            if addr >= BASE + span:
                addr = BASE
            seq_addr[0] = addr + (1 << size)
        elif kind < p_zero:
            return Write(BASE + (rng.randrange(span) & ~63), 0, 255, 3, True)
        else:
            serial = kind < p_zero + p_pass
            if serial:
                sc, mmio = traffic.choice(
                    ((True, False), (False, True), (False, False))
                )
            size = rng.randrange(2 if sc else 0, 4)
            off = rng.randrange(8) & ~((1 << size) - 1)
            base = BASE if sc or not serial else (0x40000000 if mmio else 0x1000)
            addr = base + (rng.randrange(64 if serial else span) & ~7) + off
        n = 1 << size
        data = int.from_bytes(
            rng.getrandbits(8 * n).to_bytes(n, "little") * (8 // n), "little"
        )
        return Write(
            addr,
            data,
            strobe(size, addr & 7),
            size,
            sc=sc,
            is_mmio=mmio,
            is_cached=sc or not serial,
            buffered=not serial,
            tag=issued % 32,
        )

    width = fwd_width(dut)
    try:
        while True:
            await FallingEdge(dut.i_clk)
            cycle += 1
            fwd = int(dut.o_forward.value)
            if check_prev is not None:
                addr, size, match, can, data = check_prev
                assert fwd >> width == 2 * match + can, (
                    cycle,
                    hex(addr),
                    size,
                    match,
                    can,
                    hex(fwd),
                )
                if can:
                    stats["fwd"] += 1
                    assert fwd >> (8 * (addr & 7)) & ((1 << (8 << size)) - 1) == data
                else:
                    stats["wait" if match else "none"] += 1
            else:
                assert fwd >> width == 0
            check_prev = None
            sq_write, next_write = next_write, None
            absorb = sq_write if sq_write and not sq_write.serial else None
            serial = sq_write if sq_write and sq_write.serial else None
            probe_wait = False
            do_check = rng.random() < 0.7
            dut.i_check_capture_valid.value = int(do_check)
            if do_check:
                size = rng.randrange(4)
                off = rng.randrange(8) & ~((1 << size) - 1)
                addr = BASE + (rng.randrange(span) & ~7) + off
                # Keep the coalescing benchmark's uniform load distribution.
                if max_delay > 1 and absorb and traffic.randrange(4) == 0:
                    addr, size = (
                        (absorb.addr + 56 if absorb.zero else absorb.addr),
                        absorb.size,
                    )
                dut.i_check_addr.value = addr
                dut.i_check_size.value = size
                staged = addr
                match, can, data, probe_wait = m.probe(addr, size, absorb, stats)
                check_prev = (addr, size, match, can, data)
                # Memory holds the bytes of a load that finds no match, and with
                # the veto low it holds the whole beat an L0 fill would install.
                veto = m.fill_veto(addr, absorb)
                word = addr & ~7
                for a in range(word, word + 8):
                    if veto and (match or not addr <= a < addr + (1 << size)):
                        continue
                    assert m.latest.get(a) == m.mem.get(a)
                    assert not any(
                        w.owner
                        and (
                            w.packet.addr <= a < w.packet.addr + 64
                            if w.packet.zero
                            else w.packet.addr == word
                            and w.packet.byte_en >> (a - word) & 1
                        )
                        for w in writes
                    )

            dut.i_sq_write_en.value = int(sq_write is not None)
            if sq_write:
                for key, val in sq_write._asdict().items():
                    getattr(dut, "i_sq_write_" + key).value = int(val)
                sq_out += 1
                stats["pass" if serial else "absorbed"] += 1
            done = writes[0] if writes and writes[0].due <= cycle else None
            error = bool(done and done.error)
            dut.i_write_done.value = int(done is not None)
            dut.i_write_error.value = int(error)
            dut.i_sq_waits_drain.value = int(waiting_pass is not None)
            ready = rng.random() < p_ready
            dut.i_l1d_store_ready.value = int(ready)
            l1dp = bool(pend_l1d)
            dut.i_l1d_store_pending.value = int(l1dp)
            pend_l1d = max(0, pend_l1d - 1)
            blocked = rng.random() < p_blocked
            dut.i_lq_launch_blocked.value = int(blocked)
            await Timer(1, unit="ns")

            empty = not m.entries
            pending = l1dp or not empty
            credit = len(m.entries) + int(absorb is not None) < 4
            assert int(dut.o_count.value) == len(m.entries), cycle
            assert int(dut.o_empty.value) == empty
            assert int(dut.o_sq_store_pending.value) == pending
            assert int(dut.o_sq_store_ready.value) == credit
            # The stage can hold its load for many cycles before it launches, so
            # the veto must follow the buffer with and without a capture.
            if staged is not None:
                veto = m.fill_veto(staged, absorb)
                assert int(dut.o_fill_veto.value) == veto, (cycle, hex(staged))
                stats["veto_held"] += int(veto and not do_check)
            assert int(dut.o_sq_write_done.value) == (
                absorb_done or bool(done and done.owner is None)
            )
            assert int(dut.o_sq_write_error.value) == error
            shown = (
                int(dut.o_exclude_present_a.value),
                int(dut.o_exclude_present_b.value),
            )
            assert shown == sets, (cycle, shown, sets)
            assert bool(dut.o_exclude_block.value) == exclude_veto, cycle
            # While the veto is low, both sets hold the beat of every buffered byte
            # except the last cycle's write, which the SQ still names.
            sets = m.excluded()
            missing = any(now & ~old for now, old in zip(sets, shown))
            hidden = any(now & ~(old | sq) for now, old, sq in zip(sets, shown, queued))
            assert exclude_veto or not hidden, (cycle, shown, sets)
            stats["queue_needed"] += missing and not exclude_veto
            stats["exclusion"] += bool(m.entries) and not exclude_veto
            exclude_veto = any(e.zero for e in m.entries)
            queued = (0, 0)
            if absorb is not None:
                queued = beat_sets(range(64) if absorb.zero else [absorb.addr >> 3])
            if absorb_done or (done and done.owner is None):
                assert sq_out > 0
                sq_out -= 1
            absorb_done = absorb is not None
            assert int(dut.o_drain_write.value) == (m.launch is not None)
            assert int(dut.o_write_en.value) == bool(m.launch or serial)
            owner = None
            last = False
            expected = serial
            if m.launch:
                assert prev_ready and not serial and len(writes) < 2
                expected, owner, last = m.launch
                assert int(dut.o_next_same.value) == (not last)
                if writes:
                    assert writes[0].owner and not (
                        expected.zero or writes[0].packet.zero
                    )
                    stats["two"] += 1
                stats["drains"] += 1
                pend_l1d = max(pend_l1d, rng.randrange(1, 6))
            elif serial:
                assert empty and not writes
                stats[
                    "sc" if serial.sc else "mmio" if serial.is_mmio else "uncached"
                ] += 1
            if expected:
                actual = Write._make(
                    int(getattr(dut, "o_write_" + k).value) for k in Write._fields
                )
                active = sum(
                    255 << (8 * i) for i in range(8) if expected.byte_en >> i & 1
                )
                if owner:
                    actual = actual._replace(data=actual.data & active)
                assert actual == expected, (cycle, actual, expected)
                fail = bool(serial and not serial.sc and traffic.randrange(4) == 0)
                stats["errors"] += int(fail)
                due = cycle + delay_rng.randint(1, max_delay)
                writes.append(PendingWrite(due, actual, owner, last, fail))
                if not fail:
                    actual.apply(m.mem)
            if absorb or (serial and not writes[-1].error):
                assert sq_write
                sq_write.apply(m.latest)
            m.step(
                sq_write,
                ready,
                blocked,
                probe_wait or waiting_pass is not None,
                writes,
                done,
            )
            if done:
                writes.popleft()
            prev_ready = int(ready)

            # ---- the SQ's launch decision for the next cycle ----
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
                if st.serial:
                    waiting_pass = st
                elif credit and (not writes or writes[0].owner is not None):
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
            assert cycle < 200 * n_stores + 2000, (
                f"buffer did not drain at cycle {cycle}"
            )
    finally:
        clock.stop()
    assert m.mem == m.latest and not m.launch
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
async def test_exclusion_sets(dut: Any) -> None:
    """Step the beat sets and the veto through every change of the entries.

    A beat enters the sets one cycle after its entry, for a new entry and for a
    merge that adds a dword. The SQ covers that cycle, so the veto stays low.
    The beats stay until the cycle after the last completion. A zero block keeps
    the veto up because the sets name only its low sector.
    """
    Clock(dut.i_clk, 10, unit="ns").start()
    await reset(dut)
    dut.i_sq_write_is_cached.value = 1

    async def cycle(
        beats: Iterable[int],
        veto: bool,
        count: int,
        *,
        write: int | None = None,
        zero: bool = False,
        cached: bool = True,
        done: bool = False,
        ready: bool = False,
    ) -> bool:
        """Drive one cycle, check its outputs and return whether a beat drains."""
        dut.i_sq_write_en.value = int(write is not None)
        dut.i_sq_write_is_cached.value = int(cached)
        dut.i_sq_write_zero.value = int(zero)
        dut.i_write_done.value = int(done)
        dut.i_l1d_store_ready.value = int(ready)
        if write is not None:
            dut.i_sq_write_addr.value = write
            dut.i_sq_write_size.value = 3
            dut.i_sq_write_byte_en.value = 255
        await Timer(1, unit="ns")
        got = (int(dut.o_exclude_present_a.value), int(dut.o_exclude_present_b.value))
        assert (got, bool(dut.o_exclude_block.value)) == (beat_sets(beats), veto)
        assert int(dut.o_count.value) == count
        drain = bool(dut.o_drain_write.value)
        await FallingEdge(dut.i_clk)
        return drain

    async def drain_all(beats: Iterable[int], veto: bool, count: int) -> None:
        """Release one entry's drain and acknowledge each beat in the next cycle."""
        done = False
        for _ in range(24):
            sent = await cycle(beats, veto, count, done=done, ready=True)
            if done and not int(dut.o_count.value):
                return
            done = sent
        raise AssertionError("the entry did not drain")

    first = BASE >> 3
    await cycle((), False, 0)
    # A new entry: held but not yet in the sets, then in the sets.
    await cycle((), False, 0, write=BASE)
    await cycle((), False, 1)
    await cycle((first,), False, 1)
    # A merge into the same dword changes no set. One into another dword does.
    await cycle((first,), False, 1, write=BASE)
    await cycle((first,), False, 1)
    await cycle((first,), False, 1, write=BASE + 24)
    await cycle((first,), False, 1)
    await cycle((first, first + 3), False, 1)
    # Consecutive merges enter the sets one after another.
    await cycle((first, first + 3), False, 1, write=BASE + 8)
    await cycle((first, first + 3), False, 1, write=BASE + 16)
    await cycle((first, first + 1, first + 3), False, 1)
    whole = tuple(range(first, first + 4))
    await cycle(whole, False, 1)
    await drain_all(whole, False, 1)
    await cycle(whole, False, 0)  # freed on the last edge
    await cycle((), False, 0)

    # A zero block vetoes from the cycle in which its low sector is in the sets.
    await cycle((), False, 0, write=BASE + 0x100, zero=True)
    await cycle((), False, 1)
    low = tuple(range(first + 0x20, first + 0x24))
    await cycle(low, True, 1)
    await cycle(low, True, 1)
    await drain_all(low, True, 1)
    await cycle(low, True, 0)
    await cycle((), False, 0)

    # An uncached store passes through the empty buffer without a trace.
    await cycle((), False, 0, write=0x4000_0000, cached=False)
    await cycle((), False, 0)
    await cycle((), False, 0, done=True)
    await cycle((), False, 0)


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
        assert int(dut.o_forward.value) == (3 << fwd_width(dut)) | data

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
    assert int(dut.o_forward.value) >> fwd_width(dut) == 0
    assert not dut.o_sq_write_done.value and not dut.o_write_en.value


@cocotb.test(timeout_time=30, timeout_unit="us")
async def test_run_stream_deadline(dut: Any) -> None:
    """run_stream fails at cycle 200 * n_stores + 2000 when L1D never gives credit."""
    try:
        await run_stream(dut, 1, 1, 64, 1.0, 0.0, 0.0, 0.0, 0.0)
    except AssertionError as exc:
        assert str(exc).splitlines()[0] == "buffer did not drain at cycle 2200", exc
        return
    raise AssertionError("run_stream returned without hitting its drain deadline")


@cocotb.test()
async def test_merge_stream(dut: Any) -> None:
    """Dense stores to a few sectors: merging, forwarding, ordering."""
    s = await run_stream(dut, 1, 3000, 128, 0.8, 0.7, 0.3, 0.0, 0.0)
    assert s["fwd"] > 0 and s["drains"] < s["absorbed"]
    assert s["exclusion"] and s["queue_needed"]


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
    """Exercise delayed SC, uncached and device stores after drain."""
    s = await run_stream(
        dut, 4, 3000, 512, 0.8, 0.6, 0.3, 0.02, 0.2, p_seq=0.5, p_pause=0.05
    )
    assert s["pass"] > 10, s
    for name in (
        "mmio",
        "uncached",
        "sc",
        "errors",
        "two",
        "zero_wait",
        "partial",
        "overlap",
        "exclusion",
        "queue_needed",
        "beside",
        "veto_held",
    ):
        assert s[name], s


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


@cocotb.test()
async def test_byte_hot_drains(dut: Any) -> None:
    """Probe three overlapping histories before, on and after each registered drain."""
    Clock(dut.i_clk, 10, unit="ns").start()
    await reset(dut)
    width = fwd_width(dut)
    cases = Cases(
        dut,
        "hot drains",
        (
            (lane, relation)
            for lane in range(8)
            for relation in ("nested", "same", "adjacent")
        ),
    )
    beats = [BASE + 8 * i for i in range(3)]
    dut.i_sq_write_is_cached.value = 1
    dut.i_sq_write_buffered.value = 1
    dut.i_check_capture_valid.value = 1
    dut.i_check_size.value = 3

    absorbed = False

    async def cycle(
        addr: int,
        expected: bytes | None,
        *,
        ready: bool = False,
        done: bool = False,
        drain: bool = False,
        store: tuple[int, bytes] | None = None,
    ) -> None:
        nonlocal absorbed
        dut.i_check_addr.value = addr
        dut.i_write_done.value = int(done)
        dut.i_l1d_store_ready.value = int(ready)
        dut.i_sq_write_en.value = int(store is not None)
        if store is not None:
            offset, payload = store
            size = len(payload)
            dut.i_sq_write_addr.value = addr + offset
            dut.i_sq_write_size.value = size.bit_length() - 1
            dut.i_sq_write_byte_en.value = ((1 << size) - 1) << offset
            dut.i_sq_write_data.value = int.from_bytes(payload * (8 // size), "little")
        await Timer(1, unit="ns")
        assert bool(dut.o_sq_write_done.value) == absorbed
        absorbed = store is not None
        assert bool(dut.o_write_en.value) == bool(dut.o_drain_write.value) == drain
        if drain:
            assert (int(dut.o_write_addr.value), int(dut.o_write_byte_en.value)) == (
                addr,
                255,
            )
            assert int(dut.o_write_data.value).to_bytes(8, "little") == expected
        if store is not None:
            assert dut.o_sq_store_ready.value
        await FallingEdge(dut.i_clk)
        result = int(dut.o_forward.value)
        if store is not None:
            assert result >> width == 2, "capture must wait for overlapping store"
        elif expected is None:
            assert result >> width == 0, "stale forwarding after final acknowledgement"
        else:
            assert result >> width == 3, (hex(addr), hex(result))
            assert (result & ((1 << 64) - 1)).to_bytes(8, "little") == expected

    for key in cases.order:
        lane, relation = key
        images = {addr: bytearray(cases.rng.randbytes(8)) for addr in beats}
        for addr in beats:
            await cycle(addr, None, store=(0, bytes(images[addr])))
        # Repeat the exact byte or one of two adjacent bytes as controls for
        # the overwrite of a single byte within a wider halfword.
        for addr in beats:
            offset = lane & ~1 if relation == "nested" else lane
            size = 2 if relation == "nested" else 1
            image = images[addr]
            for i in range(offset, offset + size):
                image[i] ^= 0x55
            await cycle(
                addr, None, store=(offset, bytes(image[offset : offset + size]))
            )
        for addr in beats:
            offset = lane ^ int(relation == "adjacent")
            images[addr][offset] ^= 0xAA
            await cycle(addr, None, store=(offset, bytes([images[addr][offset]])))
        cases.accept(key)
        for _ in range(cases.rng.randint(6, 9)):
            await cycle(BASE, bytes(images[BASE]))
        for addr in beats:
            expected = bytes(images[addr])
            await cycle(addr, expected, ready=True)
            await cycle(addr, expected, drain=True)
            await cycle(addr, expected)
            if addr == beats[-1]:
                # Refill the same beat while the sealed owner still awaits
                # its final ack. The younger entry must survive that ack.
                expected = bytes(b ^ 255 for b in expected)
                await cycle(addr, None, store=(0, expected))
            await cycle(addr, expected, done=True)
        await cycle(BASE, None)
        for _ in range(5):
            await cycle(beats[-1], expected)
        await cycle(beats[-1], expected, ready=True)
        await cycle(beats[-1], expected, drain=True)
        await cycle(beats[-1], expected, done=True)
        assert dut.o_empty.value
        for addr in beats:
            await cycle(addr, None)
        cases.check(key)
    cases.finish(24)


# ---------------------------------------------------------------------------
# RVY capability lanes
# ---------------------------------------------------------------------------
GRANULE = (1 << 128) - 1


async def tick(dut: Any) -> None:
    """Advance one clock, to just after the falling edge."""
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)


async def sq_write(
    dut: Any,
    addr: int,
    data: int,
    size: int = 3,
    cap: bool = False,
    hi: int = 0,
    ctag: bool = False,
) -> None:
    """Present one cached plain store (or a capability store) for one cycle."""
    dut.i_sq_write_en.value = 1
    dut.i_sq_write_is_cached.value = 1
    dut.i_sq_write_addr.value = addr
    dut.i_sq_write_data.value = data
    dut.i_sq_write_size.value = size
    dut.i_sq_write_byte_en.value = strobe(size, addr & 7)
    dut.i_sq_write_cap.value = int(cap)
    dut.i_sq_write_hi.value = hi
    dut.i_sq_write_ctag.value = int(ctag)
    await tick(dut)
    dut.i_sq_write_en.value = 0
    dut.i_sq_write_cap.value = 0
    dut.i_sq_write_hi.value = 0
    dut.i_sq_write_ctag.value = 0


async def probe(dut: Any, addr: int, size: int = 3, cap: bool = False) -> int:
    """Check one load against the buffer; return the registered result."""
    dut.i_check_capture_valid.value = 1
    dut.i_check_addr.value = addr
    dut.i_check_size.value = size
    dut.i_check_cap.value = int(cap)
    await tick(dut)
    dut.i_check_capture_valid.value = 0
    dut.i_check_cap.value = 0
    await Timer(1, unit="ns")
    return int(dut.o_forward.value)


async def collect_drains(dut: Any, cycles: int) -> list[tuple[int, ...]]:
    """Give credit and next-cycle completions; return the router writes."""
    dut.i_l1d_store_ready.value = 1
    seen: list[tuple[int, ...]] = []
    owed = 0
    for _ in range(cycles):
        dut.i_write_done.value = int(owed > 0)
        owed -= int(owed > 0)
        await Timer(1, unit="ns")
        if int(dut.o_write_en.value):
            owed += 1
            seen.append(
                tuple(
                    int(getattr(dut, "o_write_" + k).value)
                    for k in ("addr", "data", "byte_en", "cap", "hi", "ctag", "zero")
                )
            )
        await FallingEdge(dut.i_clk)
    dut.i_write_done.value = 0
    dut.i_l1d_store_ready.value = 0
    assert int(dut.o_empty.value)
    return seen


@cocotb.test(skip=not RVY)
async def test_rvy_capability_store_and_forward(dut: Any) -> None:
    """A buffered capability store forwards whole and drains as one tagged write."""
    width = fwd_width(dut)
    start_clock_low(dut, 10, i_rst_n=0)
    await reset(dut)
    lo, hi = 0x1111_2222_3333_4444, 0x5555_6666_7777_8888
    await sq_write(dut, BASE + 16, lo, cap=True, hi=hi, ctag=True)
    fwd = await probe(dut, BASE + 16, cap=True)
    assert fwd >> width == 3, hex(fwd)
    assert fwd & ((1 << 129) - 1) == (1 << 128) | (hi << 64) | lo, hex(fwd)
    # A scalar load of the high dword forwards its bytes.
    fwd = await probe(dut, BASE + 24)
    assert fwd >> width == 3 and fwd & ((1 << 64) - 1) == hi, hex(fwd)
    # A capability load of the other granule of the sector does not conflict.
    assert await probe(dut, BASE, cap=True) >> width == 0
    drains = await collect_drains(dut, 30)
    assert drains == [(BASE + 16, lo, 0xFF, 1, hi, 1, 0)], drains


@cocotb.test(skip=not RVY)
async def test_rvy_partial_write_clears_tag(dut: Any) -> None:
    """A scalar store merged over a buffered capability clears the granule's tag."""
    width = fwd_width(dut)
    start_clock_low(dut, 10, i_rst_n=0)
    await reset(dut)
    lo, hi = 0x0102_0304_0506_0708, 0x1112_1314_1516_1718
    await sq_write(dut, BASE + 32, lo, cap=True, hi=hi, ctag=True)
    # One byte of the high dword, merged into the same open entry.
    await sq_write(dut, BASE + 32 + 13, 0xAB << 40, size=0)
    assert int(dut.o_count.value) == 1
    # A capability load of the granule now waits: the lane is clear.
    fwd = await probe(dut, BASE + 32, cap=True)
    assert fwd >> width == 2, hex(fwd)
    # Wait-forced drain: the two dwords leave as plain writes with no tag.
    drains = await collect_drains(dut, 30)
    hi_new = hi & ~(0xFF << 40) | (0xAB << 40)
    assert drains == [
        (BASE + 32, lo, 0xFF, 0, 0, 0, 0),
        (BASE + 40, hi_new, 0xFF, 0, 0, 0, 0),
    ], drains

    # A capability store over a buffered scalar store of its granule sets the
    # lane again and drains as one capability write.
    await sq_write(dut, BASE + 64 + 8, 0xDEAD, size=2)
    await sq_write(dut, BASE + 64, lo, cap=True, hi=hi, ctag=False)
    fwd = await probe(dut, BASE + 64, cap=True)
    assert fwd >> width == 3 and fwd & ((1 << 129) - 1) == (hi << 64) | lo, hex(fwd)
    drains = await collect_drains(dut, 30)
    assert drains == [(BASE + 64, lo, 0xFF, 1, hi, 0, 0)], drains

    # An older entry's capability and a younger scalar entry of the same
    # granule: the capability load waits on the younger entry.
    await sq_write(dut, BASE + 96, lo, cap=True, hi=hi, ctag=True)
    await sq_write(dut, BASE + 128, 1)  # another sector seals the first entry
    await sq_write(dut, BASE + 96 + 8, 0x77, size=0)
    assert int(dut.o_count.value) == 3
    assert await probe(dut, BASE + 96, cap=True) >> width == 2
    drains = await collect_drains(dut, 40)
    assert drains[0] == (BASE + 96, lo, 0xFF, 1, hi, 1, 0), drains
    assert drains[-1] == (BASE + 104, 0x77, 0x01, 0, 0, 0, 0), drains


async def run_rvy_stream(
    dut: Any,
    seed: int,
    n_stores: int,
    span: int,
    p_store: float,
    p_ready: float,
    p_cap: float,
    p_zero: float,
    max_delay: int,
) -> Counter[str]:
    """Random capability, scalar and zero stores against a byte and tag model.

    Memory takes each router write: a capability write sets its granule's 16
    bytes and tag, any other write of a granule clears the tag, a zero block
    clears its four granules. Every forward must carry the program's latest
    bytes (and tag, for a capability load); a load that does not match must
    find memory up to date; memory ends equal to the program.
    """
    rng = random.Random(seed)
    width = fwd_width(dut)
    await reset(dut)
    stats: Counter[str] = Counter()
    latest: dict[int, int] = {}
    latest_tag: dict[int, int] = {}
    mem: dict[int, int] = {}
    mem_tag: dict[int, int] = {}

    def install(image: dict[int, int], tags: dict[int, int], w: dict) -> None:
        if w["zero"]:
            for a in range(w["addr"], w["addr"] + 64):
                image[a] = 0
            for g in range(w["addr"] >> 4, (w["addr"] >> 4) + 4):
                tags[g] = 0
        elif w["cap"]:
            word = w["hi"] << 64 | w["data"]
            for i in range(16):
                image[w["addr"] + i] = word >> (8 * i) & 255
            tags[w["addr"] >> 4] = w["ctag"]
        else:
            base = w["addr"] & ~7
            for lane in range(8):
                if w["byte_en"] >> lane & 1:
                    image[base + lane] = w["data"] >> (8 * lane) & 255
            if w["byte_en"]:
                tags[w["addr"] >> 4] = 0

    def make_store() -> dict:
        kind = rng.random()
        if kind < p_zero:
            addr = BASE + (rng.randrange(span) & ~63)
            return dict(
                addr=addr, data=0, byte_en=255, size=3, zero=1, cap=0, hi=0, ctag=0
            )
        if kind < p_zero + p_cap:
            addr = BASE + (rng.randrange(span) & ~15)
            return dict(
                addr=addr,
                data=rng.getrandbits(64),
                byte_en=255,
                size=3,
                zero=0,
                cap=1,
                hi=rng.getrandbits(64),
                ctag=rng.randrange(2),
            )
        size = rng.randrange(4)
        addr = BASE + (rng.randrange(span) & ~((1 << size) - 1))
        n = 1 << size
        data = int.from_bytes(
            rng.getrandbits(8 * n).to_bytes(n, "little") * (8 // n), "little"
        )
        return dict(
            addr=addr,
            data=data,
            byte_en=strobe(size, addr & 7),
            size=size,
            zero=0,
            cap=0,
            hi=0,
            ctag=0,
        )

    writes: deque[int] = deque()  # due cycles of the router writes in flight
    next_write: dict | None = None
    check_prev = None
    issued = idle = cycle = progress = 0
    while True:
        await FallingEdge(dut.i_clk)
        cycle += 1
        fwd = int(dut.o_forward.value)
        if check_prev is not None:
            addr, size, cap, expect, up_to_date, absorb_hit = check_prev
            match, can = fwd >> (width + 1) & 1, fwd >> width & 1
            if absorb_hit:
                assert match and not can, (cycle, hex(addr))
            if can:
                assert expect is not None, (cycle, hex(addr), cap)
                if cap:
                    assert fwd & ((1 << 129) - 1) == expect, (
                        cycle,
                        hex(addr),
                        hex(fwd),
                        hex(expect),
                    )
                    stats["cap_fwd"] += 1
                else:
                    sel = (fwd >> (8 * (addr & 7))) & ((1 << (8 << size)) - 1)
                    assert sel == expect, (cycle, hex(addr), hex(sel), hex(expect))
                    stats["fwd"] += 1
            elif match:
                stats["cap_wait" if cap else "wait"] += 1
            else:
                assert up_to_date, (cycle, hex(addr), cap)
        check_prev = None

        w, next_write = next_write, None
        dut.i_sq_write_en.value = int(w is not None)
        if w is not None:
            dut.i_sq_write_is_cached.value = 1
            for k in ("addr", "data", "byte_en", "size", "zero", "cap", "hi", "ctag"):
                getattr(dut, "i_sq_write_" + k).value = w[k]
            stats["cap" if w["cap"] else "zero" if w["zero"] else "scalar"] += 1

        # Probe against the program before this cycle's write.
        do_check = rng.random() < 0.7
        dut.i_check_capture_valid.value = int(do_check)
        if do_check:
            cap = rng.random() < 0.4
            if cap:
                addr, size = BASE + (rng.randrange(span) & ~15), 3
                if w is not None and rng.random() < 0.25:
                    addr = w["addr"] & ~15
                span_bytes = range(addr, addr + 16)
            else:
                size = rng.randrange(4)
                addr = BASE + (rng.randrange(span) & ~((1 << size) - 1))
                span_bytes = range(addr, addr + (1 << size))
            dut.i_check_addr.value = addr
            dut.i_check_size.value = size
            dut.i_check_cap.value = int(cap)
            expect = None
            if all(a in latest for a in span_bytes):
                expect = int.from_bytes(bytes(latest[a] for a in span_bytes), "little")
                if cap:
                    expect |= latest_tag.get(addr >> 4, 0) << 128
            up_to_date = all(latest.get(a) == mem.get(a) for a in span_bytes)
            if cap:
                up_to_date &= latest_tag.get(addr >> 4, 0) == mem_tag.get(addr >> 4, 0)
            absorb_hit = False
            if w is not None:
                if w["zero"]:
                    absorb_hit = (addr & ~63) == w["addr"]
                elif cap or w["cap"]:
                    absorb_hit = (addr >> 4) == (w["addr"] >> 4)
                else:
                    absorb_hit = (addr & ~7) == (w["addr"] & ~7) and bool(
                        strobe(size, addr & 7) & w["byte_en"]
                    )
            check_prev = (addr, size, cap, expect, up_to_date, absorb_hit)

        # A bool, not the deque: an empty deque would alias the list appended below.
        due = bool(writes) and writes[0] <= cycle
        dut.i_write_done.value = int(due)
        dut.i_l1d_store_ready.value = int(rng.random() < p_ready)
        dut.i_lq_launch_blocked.value = int(rng.random() < 0.3)
        await Timer(1, unit="ns")

        if int(dut.o_write_en.value):
            assert int(dut.o_drain_write.value)
            out = {
                k: int(getattr(dut, "o_write_" + k).value)
                for k in ("addr", "data", "byte_en", "zero", "cap", "hi", "ctag")
            }
            if out["cap"]:
                assert (
                    out["addr"] & 15 == 0 and out["byte_en"] == 0xFF and not out["zero"]
                ), out
                stats["cap_drain"] += 1
            else:
                assert not out["ctag"] and not out["hi"], out
            install(mem, mem_tag, out)
            writes.append(cycle + rng.randint(1, max_delay))
            assert len(writes) <= 2
        if w is not None:
            install(latest, latest_tag, w)
        if due:
            writes.popleft()

        if (
            issued < n_stores
            and rng.random() < p_store
            and int(dut.o_sq_store_ready.value)
        ):
            next_write = make_store()
            issued += 1
        if (
            issued >= n_stores
            and next_write is None
            and not writes
            and int(dut.o_empty.value)
        ):
            idle += 1
            if idle > 4:
                break
        if int(dut.o_write_en.value) or w is not None:
            progress = cycle
        assert cycle - progress <= 2000, ("buffer did not drain", cycle, issued)

    assert mem == latest
    for g, t in latest_tag.items():
        assert mem_tag.get(g, 0) == t, (hex(g << 4), t)
    dut._log.info(f"store_wbuf RVY seed {seed}: {stats}")
    return stats


@cocotb.test(skip=not RVY)
async def test_rvy_random_streams(dut: Any) -> None:
    """Random capability, scalar and zero streams keep bytes and tags exact."""
    start_clock_low(dut, 10, i_rst_n=0)
    s = await run_rvy_stream(dut, 21, 3000, 128, 0.8, 0.7, 0.3, 0.0, 3)
    assert s["cap_fwd"] and s["cap_wait"] and s["cap_drain"] and s["fwd"], s
    for seed in range(22, 26):
        rng = random.Random(seed)
        await run_rvy_stream(
            dut,
            seed,
            1500,
            rng.choice([64, 256, 1024]),
            rng.uniform(0.3, 1.0),
            rng.uniform(0.2, 1.0),
            rng.uniform(0.1, 0.6),
            rng.uniform(0.0, 0.05),
            rng.choice([1, 4, 9]),
        )
