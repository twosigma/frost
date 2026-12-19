#    Copyright 2026 Two Sigma Open Source, LLC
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

"""Test DMA coherence through frost_cache_test_harness.

Drive the DMA port and model the load queue's admit, invalidate, and release
handshakes. CPU, DMA, and walker reads are checked against shared memory
state without fences before walker reads.
"""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge
from cocotb_tests.cache.line_scoreboard import drained, ports

from cocotb_tests.cache.test_frost_cache import (
    BASE_ADDR,
    LINE_BYTES,
    RESP_TIMEOUT_CYCLES,
    ReferenceModel,
    _check_read,
    _fence_sync,
    _line_int,
    _line_transaction,
    _port_transaction,
    _settle,
    _setup,
    evict_l1d,
    check_window,
    l1d_tag_state,
)
from cocotb_tests.cache.test_frost_cache_concurrency import _Collector, _fire

FULL = (1 << LINE_BYTES) - 1
# Per-test disjoint 256 KiB regions (the behavioral DDR persists across
# in-run resets), above the ranges the other cache benches use and inside the
# harness's memory model.
ABSENT_BASE = BASE_ADDR + 0x800000
CLEAN_BASE = BASE_ADDR + 0x840000
DIRTY_BASE = BASE_ADDR + 0x880000
READ_BASE = BASE_ADDR + 0x8C0000
TRANSIT_BASE = BASE_ADDR + 0x900000
LOCK_BASE = BASE_ADDR + 0x940000
SERIAL_BASE = BASE_ADDR + 0x980000
FENCE_BASE = BASE_ADDR + 0x9C0000
FLOOD_BASE = BASE_ADDR + 0xA00000
DISJOINT_BASE = BASE_ADDR + 0xA40000
ORDER_BASE = BASE_ADDR + 0xA80000
RANDOM_BASE = BASE_ADDR + 0xAC0000

L1_ALIAS = 1024  # harness L1 = 1 KiB: +1024 is the same set, another tag


@dataclass
class DmaOp:
    """An accepted request owns a fresh generation until its response."""

    ident: int
    addr: int
    write: bool
    data: int
    mask: int
    start: int
    phase: str
    ordered: int = 0
    finish: int = 0


class LoadQueueStub:
    """Model the external LQ by 32-byte line and score each DMA slot.

    Admission waits for older atomics. Invalidation discards copies and LR
    state and marks observations for replay before returning done. Both
    replies can be delayed independently. An admitted line stays blocked
    until the release following its L2 handshake.
    """

    def __init__(self, dut: Any, *, admit_delay: int = 0, inval_delay: int = 0) -> None:
        """Start the stub; it drives i_coh_admit_ready and i_coh_inval_done."""
        self._dut = dut
        self.admit_delay = admit_delay
        self.inval_delay = inval_delay
        self.admits: list[tuple[int, int]] = []  # (slot, line-aligned address)
        self.invals: list[int] = []  # slot
        self.releases: list[int] = []  # slot
        self.open_slots: dict[int, int] = {}  # slot -> address, admitted not released
        self.atomic_lines: set[int] = set()
        self.reservation: int | None = None
        self.copies: set[int] = set()
        self.observed: dict[int, int] = {}
        self.replay: set[int] = set()
        self.history: list[DmaOp] = []
        self.live: dict[int, DmaOp] = {}
        self.release_due: int | None = None
        self._task = cocotb.start_soon(self._run())

    @staticmethod
    def line(addr: int) -> int:
        """Map any atomic byte address to the corresponding probe line."""
        return addr & -LINE_BYTES

    def begin_atomic(self, addr: int) -> bool:
        """Return whether the CPU can start an atomic on this line."""
        line = self.line(addr)
        if line in self.open_slots.values() or line in self.atomic_lines:
            return False
        self.atomic_lines.add(line)
        return True

    def end_atomic(self, addr: int) -> None:
        """Complete an AMO or drain a committed SC."""
        self.atomic_lines.remove(self.line(addr))

    def _invalidate(self, line: int) -> None:
        self.copies = {a for a in self.copies if self.line(a) != line}
        if self.reservation is not None and self.line(self.reservation) == line:
            self.reservation = None
        self.replay.update(t for t, a in self.observed.items() if self.line(a) == line)

    async def _run(self) -> None:
        dut = self._dut
        seq = dut.cache_hierarchy.cluster_cache.dma_sequencer
        slots = range(int(dut.NUM_DMA_LOCK.value))
        stalled_admit = None
        stalled_inval = None
        admit_wait = inval_wait = 0
        cycle = ports["dma"].cycle
        while True:
            addr = int(dut.o_coh_admit_addr.value)
            dut.i_coh_admit_ready.value = int(
                dut.o_coh_admit_valid.value
                and admit_wait >= self.admit_delay
                and addr not in self.atomic_lines
            )
            if dut.o_coh_inval_valid.value and not inval_wait:
                self._invalidate(self.open_slots[int(dut.o_coh_inval_slot.value)])
            dut.i_coh_inval_done.value = int(
                dut.o_coh_inval_valid.value and inval_wait >= self.inval_delay
            )
            await RisingEdge(dut.i_clk)
            cycle += 1
            release = (
                int(dut.o_coh_release_slot.value)
                if dut.o_coh_release_valid.value
                else None
            )
            assert release == self.release_due, (cycle, release, self.release_due)
            self.release_due = None
            if release is not None:
                op = self.live[release]
                assert op.phase == "release" and self.open_slots.pop(release) == op.addr
                self.releases.append(release)
                op.phase = "response"

            if seq.o_down_req_valid.value and seq.i_down_req_ready.value:
                rid = int(seq.o_down_req_id.value)
                (slot,) = [
                    k for k, request in self.live.items() if request.ident == rid
                ]
                op = self.live[slot]
                assert op.phase == "issue", op
                assert (
                    int(seq.o_down_req_addr.value),
                    bool(seq.o_down_req_write.value),
                ) == (op.addr, op.write)
                op.ordered = cycle
                if op.write:
                    assert (
                        int(seq.o_down_req_wdata.value),
                        int(seq.o_down_req_wstrb.value),
                    ) == (op.data, op.mask)
                    self.release_due = slot
                    op.phase = "release"
                else:
                    op.phase = "response"

            inval = (
                int(dut.o_coh_inval_slot.value) if dut.o_coh_inval_valid.value else None
            )
            assert stalled_inval is None or inval == stalled_inval
            if inval is not None:
                op = self.live[inval]
                assert op.phase == "invalidate" and self.open_slots[inval] == op.addr
                if dut.i_coh_inval_done.value:
                    self.invals.append(inval)
                    op.phase = "issue"
                    stalled_inval = None
                    inval_wait = 0
                else:
                    stalled_inval = inval
                    inval_wait += 1

            admit = (
                (int(dut.o_coh_admit_slot.value), int(dut.o_coh_admit_addr.value))
                if dut.o_coh_admit_valid.value
                else None
            )
            assert stalled_admit is None or admit == stalled_admit
            if admit is not None:
                slot, addr = admit
                op = self.live[slot]
                assert (
                    op.phase == "admit"
                    and op.addr == addr
                    and slot not in self.open_slots
                )
                if dut.i_coh_admit_ready.value:
                    assert addr not in self.atomic_lines
                    self.open_slots[slot] = addr
                    self.admits.append(admit)
                    op.phase = "invalidate"
                    stalled_admit = None
                    admit_wait = 0
                else:
                    stalled_admit = admit
                    admit_wait += 1

            if dut.o_dma_resp_valid.value:
                rid = int(dut.o_dma_resp_id.value)
                (slot,) = [
                    k for k, request in self.live.items() if request.ident == rid
                ]
                op = self.live.pop(slot)
                assert op.phase == "response" and op.ordered < cycle
                op.finish = cycle
            if dut.i_dma_req_valid.value and dut.o_dma_req_ready.value:
                slot = min(k for k in slots if k not in self.live)
                addr = int(dut.i_dma_req_addr.value)
                assert all(r.addr != addr for r in self.live.values())
                write = bool(dut.i_dma_req_write.value)
                op = DmaOp(
                    int(dut.i_dma_req_id.value),
                    addr,
                    write,
                    int(dut.i_dma_req_wdata.value),
                    int(dut.i_dma_req_wstrb.value),
                    cycle,
                    "admit" if write else "issue",
                )
                self.live[slot] = op
                self.history.append(op)
            await FallingEdge(dut.i_clk)

    def stop(self) -> None:
        """Every accepted request has exactly one response and all writes released."""
        assert not self.atomic_lines
        assert not self.live and not self.open_slots and self.release_due is None
        assert all(op.finish for op in self.history)
        writes = sum(op.write for op in self.history)
        assert len(self.admits) == len(self.invals) == len(self.releases) == writes
        self._task.cancel()


async def _dma(
    dut: Any, *, write: bool, addr: int, wdata: int = 0, wstrb: int = 0
) -> int:
    """One DMA-port transaction to completion (see _port_transaction)."""
    return await _port_transaction(
        dut, "dma", write=write, addr=addr, wdata=wdata, wstrb=wstrb
    )


def _pattern(seed: int) -> int:
    return _line_int(bytes([(seed * 37 + b * 11) & 0xFF for b in range(LINE_BYTES)]))


async def _cpu_write(
    dut: Any, model: ReferenceModel, addr: int, wdata: int, wstrb: int
) -> None:
    model.write_line(addr, wdata, wstrb)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=wstrb)


async def _dma_write(
    dut: Any, model: ReferenceModel, addr: int, wdata: int, wstrb: int
) -> None:
    model.write_line(addr, wdata, wstrb)
    await _dma(dut, write=True, addr=addr, wdata=wdata, wstrb=wstrb)


async def _check_dma_read(dut: Any, model: ReferenceModel, addr: int) -> None:
    expected = model.read_line(addr)
    got = await _dma(dut, write=False, addr=addr)
    assert got == expected, (
        f"DMA read mismatch @0x{addr:08x}: got 0x{got:064x} expected 0x{expected:064x}"
    )


def _l1d_tag_state(dut: Any, addr: int) -> tuple[bool, bool]:
    """Return (held, dirty) of addr's line in the L1D, from every way's tags."""
    return l1d_tag_state(dut, addr)


@cocotb.test()
@drained
async def test_dma_write_to_absent_line(dut: Any) -> None:
    """A DMA write to a line the L1D does not hold is visible to a CPU read."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    addr = ABSENT_BASE + 3 * LINE_BYTES
    await _dma_write(dut, model, addr, _pattern(1), FULL)
    await _check_read(dut, model, addr)
    # A partial DMA write over the now-resident line: the CPU's copy is
    # invalidated and the merged line comes back from the shared level.
    await _dma_write(dut, model, addr, _pattern(2), 0x0000_FF00)
    await _check_read(dut, model, addr)
    assert (
        lq.admits
        and len(lq.admits) == 2
        and len(lq.invals) == 2
        and len(lq.releases) == 2
    )
    lq.stop()


@cocotb.test()
@drained
async def test_dma_write_invalidates_clean_copy(dut: Any) -> None:
    """A clean L1D copy is invalidated by the probe; the re-read fetches new data."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    addr = CLEAN_BASE + 7 * LINE_BYTES
    await _cpu_write(dut, model, addr, _pattern(3), FULL)
    await _fence_sync(dut)  # writeback-all leaves the line valid and clean
    assert _l1d_tag_state(dut, addr) == (True, False)
    await _dma_write(dut, model, addr, _pattern(4), FULL)
    assert _l1d_tag_state(dut, addr)[0] is False, "probe left a stale clean copy"
    await _check_read(dut, model, addr)
    lq.stop()


@cocotb.test()
@drained
async def test_dma_write_merges_with_dirty_copy(dut: Any) -> None:
    """A partial DMA write to a dirty L1D line keeps the CPU's other bytes.

    The probe writes the dirty line back and invalidates it, so the DMA
    strobes merge at the shared level; the CPU then re-reads the union.
    """
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    addr = DIRTY_BASE + 11 * LINE_BYTES
    await _cpu_write(dut, model, addr, _pattern(5), 0x00FF_00FF)
    await _settle(dut)  # a partial write miss is acknowledged before its fill installs
    assert _l1d_tag_state(dut, addr) == (True, True)
    await _dma_write(dut, model, addr, _pattern(6), 0x0F00_0F00)
    assert _l1d_tag_state(dut, addr)[0] is False
    await _check_read(dut, model, addr)
    await _check_dma_read(dut, model, addr)
    # Dirty again, then a whole-line DMA write, then both readers.
    await _cpu_write(dut, model, addr, _pattern(7), 0xF000_0000)
    await _dma_write(dut, model, addr, _pattern(8), FULL)
    await _check_dma_read(dut, model, addr)
    await _check_read(dut, model, addr)
    lq.stop()


@cocotb.test()
@drained
async def test_dma_read_sees_dirty_cpu_data(dut: Any) -> None:
    """A DMA read of a dirty line gets the CPU's data; the copy stays valid, clean."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    addr = READ_BASE + 5 * LINE_BYTES
    await _cpu_write(dut, model, addr, _pattern(9), FULL)
    await _cpu_write(dut, model, addr, _pattern(10), 0x0000_00F0)
    await _check_read(dut, model, addr)  # wait for the write-allocated fill
    assert _l1d_tag_state(dut, addr) == (True, True)
    await _check_dma_read(dut, model, addr)
    assert _l1d_tag_state(dut, addr) == (
        True,
        False,
    ), "PROBE_CLEAN must leave a clean copy"
    await _check_read(dut, model, addr)  # still a hit
    await _check_dma_read(dut, model, addr)  # clean hit: no writeback needed
    assert lq.admits == [] and lq.invals == [] and lq.releases == [], (
        "a DMA read must not touch the load-queue handshake"
    )
    lq.stop()


@cocotb.test()
@drained
async def test_probe_waits_for_fill_in_flight(dut: Any) -> None:
    """A DMA write to a line whose CPU fill is in flight orders after the fill.

    The CPU read was accepted first, so it returns the pre-write line; the
    probe waits for the fill to install, then invalidates it; the next CPU
    read returns the post-write line.
    """
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    addr = TRANSIT_BASE + 2 * LINE_BYTES
    old = _pattern(11)
    await _dma_write(dut, model, addr, old, FULL)
    await _fence_sync(dut)
    # Evict the line from the L1D so the next read misses.
    await evict_l1d(dut, addr)
    await _settle(dut)
    read_task = cocotb.start_soon(_line_transaction(dut, write=False, addr=addr))
    for _ in range(2):
        await FallingEdge(dut.i_clk)
    new = _pattern(13)
    write_task = cocotb.start_soon(
        _dma(dut, write=True, addr=addr, wdata=new, wstrb=FULL)
    )
    first = await read_task
    await write_task
    model.write_line(addr, new, FULL)
    assert first == old, "a read accepted before the DMA write must see the old line"
    await _check_read(dut, model, addr)
    lq.stop()


@cocotb.test()
@drained
async def test_lock_serves_post_write_line_to_racing_miss(dut: Any) -> None:
    """A CPU miss during a DMA write's lock must return the post-write line.

    Delay load-queue invalidation and issue a CPU read after L1D invalidation.
    The L1D must hold its fill until the sequencer orders the DMA write and
    releases the probe, preventing the old line from being reinstalled.
    """
    await _setup(dut)
    lq = LoadQueueStub(dut, inval_delay=60)
    model = ReferenceModel(dut)
    addr = LOCK_BASE + 9 * LINE_BYTES
    old = _pattern(14)
    await _cpu_write(dut, model, addr, old, FULL)
    await _fence_sync(dut)  # resident, clean
    new = _pattern(15)
    write_task = cocotb.start_soon(
        _dma(dut, write=True, addr=addr, wdata=new, wstrb=FULL)
    )
    # Wait until the probe has invalidated the copy, then issue the racing read.
    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if _l1d_tag_state(dut, addr)[0] is False:
            break
    else:
        raise AssertionError("probe never invalidated the resident copy")
    blocked_seen = False
    read_task = cocotb.start_soon(_line_transaction(dut, write=False, addr=addr))
    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if int(dut.cache_hierarchy.hart_cache.l1_cache.mshr_fill_held.value) != 0:
            blocked_seen = True
        if read_task.done():
            break
    data = read_task.result()
    await write_task
    model.write_line(addr, new, FULL)
    assert blocked_seen, "the racing fill was never held by the lock"
    assert data == new, "a fill held by the lock must return the post-write line"
    assert _l1d_tag_state(dut, addr) == (True, False)
    await _check_read(dut, model, addr)
    lq.stop()


@cocotb.test()
@drained
async def test_same_line_dma_requests_serialize(dut: Any) -> None:
    """Back-to-back DMA writes to one line take effect in acceptance order.

    The requests are fired without waiting for responses (each with its own
    id); the sequencer accepts a same-line request only once the previous one
    has retired, so the merged line is the writes applied in issue order.
    """
    await _setup(dut)
    lq = LoadQueueStub(dut, admit_delay=3, inval_delay=5)
    model = ReferenceModel(dut)
    col = _Collector(dut, "dma")
    addr = SERIAL_BASE + 4 * LINE_BYTES
    for i in range(6):
        wdata = _pattern(20 + i)
        wstrb = FULL if i % 3 == 0 else (0xFF << (8 * (i % 4)))
        model.write_line(addr, wdata, wstrb)
        await _fire(
            dut, "dma", write=True, addr=addr, req_id=i, wdata=wdata, wstrb=wstrb
        )
    for i in range(6):
        await col.wait_for(i)
    col.stop()
    await _check_dma_read(dut, model, addr)
    await _check_read(dut, model, addr)
    assert len(lq.releases) == 6
    lq.stop()


@cocotb.test()
@drained
async def test_dma_write_during_fence_writeback_all(dut: Any) -> None:
    """A DMA write racing fence.i's writeback-all completes with correct data."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    lines = [FENCE_BASE + i * LINE_BYTES for i in range(12)]
    for i, addr in enumerate(lines):
        await _cpu_write(dut, model, addr, _pattern(40 + i), FULL)
    target = lines[5]
    fence_task = cocotb.start_soon(_fence_sync(dut))
    new = _pattern(60)
    write_task = cocotb.start_soon(
        _dma(dut, write=True, addr=target, wdata=new, wstrb=0x00FF_FF00)
    )
    await fence_task
    await write_task
    model.write_line(target, new, 0x00FF_FF00)
    for addr in lines:
        await _check_read(dut, model, addr)
    await _check_dma_read(dut, model, target)
    lq.stop()


@cocotb.test()
@drained
async def test_dma_completes_under_cpu_miss_flood(dut: Any) -> None:
    """DMA requests under a data-side miss flood complete with correct data."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    model = ReferenceModel(dut)
    stop = [False]

    async def flood() -> None:
        # Thrash one set with more tags than it has ways: every access is a
        # miss with a dirty victim, the busiest the L1D's downstream port gets.
        n = 0
        while not stop[0]:
            addr = FLOOD_BASE + (n % 16) * L1_ALIAS
            await _line_transaction(
                dut, write=True, addr=addr, wdata=_pattern(n), wstrb=FULL
            )
            n += 1

    flood_task = cocotb.start_soon(flood())
    for _ in range(40):
        await FallingEdge(dut.i_clk)
    target = FLOOD_BASE + 0x8000
    start = 0
    for _ in range(8):
        wdata = _pattern(80 + start)
        model.write_line(target, wdata, FULL)
        await _dma(dut, write=True, addr=target, wdata=wdata, wstrb=FULL)
        await _check_dma_read(dut, model, target)
        start += 1
    stop[0] = True
    await flood_task
    await _check_read(dut, model, target)
    lq.stop()


@cocotb.test()
@drained
async def test_concurrent_disjoint_traffic(dut: Any) -> None:
    """CPU+walker and DMA traffic on disjoint line sets, each exact against its model.

    The CPU side interleaves walker reads of its own lines, so walker probes
    (absent, clean and dirty hits) contend with DMA probes for the L1D's
    probe injection register and with DMA requests for the shared level.
    """
    await _setup(dut)
    lq = LoadQueueStub(dut, admit_delay=1, inval_delay=2)
    rng = random.Random(0xD3A1)
    cpu_model = ReferenceModel(dut)
    dma_model = ReferenceModel(dut)
    cpu_model.capture_region(DISJOINT_BASE, 64 * LINE_BYTES)
    dma_model.capture_region(DISJOINT_BASE + 0x10000, 64 * LINE_BYTES)

    async def cpu_side(base: int, seed: int, count: int) -> None:
        model = cpu_model
        r = random.Random(seed)
        for _ in range(count):
            addr = base + r.randrange(64) * LINE_BYTES
            pick = r.random()
            if pick < 0.5:
                wdata = r.getrandbits(256)
                wstrb = (
                    0xFF << (8 * r.randrange(4))
                    if r.random() < 0.5
                    else (0xF << (4 * r.randrange(8)))
                )
                await _cpu_write(dut, model, addr, wdata, wstrb)
            elif pick < 0.75:
                await _check_read(dut, model, addr)
            else:
                expected = model.read_line(addr)
                got = await _port_transaction(dut, "wup", write=False, addr=addr)
                assert got == expected, f"walker read mismatch @0x{addr:08x}"

    async def dma_side(base: int, seed: int, count: int) -> None:
        model = dma_model
        r = random.Random(seed)
        for _ in range(count):
            addr = base + r.randrange(64) * LINE_BYTES
            if r.random() < 0.6:
                wdata = r.getrandbits(256)
                wstrb = FULL if r.random() < 0.5 else r.getrandbits(32) or 1
                await _dma_write(dut, model, addr, wdata, wstrb)
            else:
                await _check_dma_read(dut, model, addr)

    tasks = [
        cocotb.start_soon(cpu_side(DISJOINT_BASE, rng.getrandbits(32), 150)),
        cocotb.start_soon(dma_side(DISJOINT_BASE + 0x10000, rng.getrandbits(32), 150)),
    ]
    for task in tasks:
        await task
    await check_window(dut, cpu_model, DISJOINT_BASE, 64)
    await check_window(dut, dma_model, DISJOINT_BASE + 0x10000, 64)
    lq.stop()


@cocotb.test()
@drained
async def test_cpu_reads_dma_writes_in_coherence_order(dut: Any) -> None:
    """Bound whole-sector versions by actual DMA issue, order and completion."""
    await _setup(dut)
    lq = LoadQueueStub(dut, inval_delay=3)
    lines = [ORDER_BASE + i * LINE_BYTES for i in range(4)]
    model = ReferenceModel(dut)

    def image(addr: int, version: int) -> int:
        return _line_int(
            b"".join(
                ((addr << 32) | (lane << 24) | version).to_bytes(8, "little")
                for lane in range(4)
            )
        )

    for addr in lines:
        await _dma_write(dut, model, addr, image(addr, 0), FULL)
    done = False

    async def dma_writer() -> None:
        nonlocal done
        r = random.Random(0xC0FFEE)
        for n in range(1, 61):
            addr = lines[r.randrange(len(lines))]
            await _dma_write(dut, model, addr, image(addr, n), FULL)
        done = True

    writer = cocotb.start_soon(dma_writer())
    r = random.Random(0xBEEF)
    while not done:
        await _line_transaction(dut, write=False, addr=lines[r.randrange(len(lines))])
    await writer
    last = dict.fromkeys(lines, 0)
    overlaps = 0
    for read in ports["up"].history:
        addr = read.address
        writes = [op for op in lq.history if op.addr == addr]
        overlaps += any(
            op.start < read.finish and read.start < op.finish for op in writes
        )
        low = max(i for i, op in enumerate(writes) if op.ordered < read.start)
        high = max(i for i, op in enumerate(writes) if op.ordered <= read.finish)
        choices = {writes[i].data: i for i in range(max(low, last[addr]), high + 1)}
        assert read.data in choices, (read, choices)
        last[addr] = choices[read.data]
    assert overlaps, "no CPU read overlapped a DMA write of its own line"
    await check_window(dut, model, ORDER_BASE, len(lines))
    lq.stop()


@cocotb.test()
@drained
async def test_random_mixed_traffic_vs_model(dut: Any) -> None:
    """Sequential random CPU, DMA, and walker traffic against one model."""
    await _setup(dut)
    lq = LoadQueueStub(dut, admit_delay=1, inval_delay=1)
    model = ReferenceModel(dut)
    model.capture_region(RANDOM_BASE, 256 * LINE_BYTES)
    rng = random.Random(random.getrandbits(32))
    for _ in range(900):
        addr = RANDOM_BASE + rng.randrange(256) * LINE_BYTES
        pick = rng.random()
        if pick < 0.3:
            wdata = rng.getrandbits(256)
            wstrb = (
                0xFF << (8 * rng.randrange(4))
                if rng.random() < 0.4
                else (0xF << (4 * rng.randrange(8)))
            )
            await _cpu_write(dut, model, addr, wdata, wstrb)
        elif pick < 0.5:
            await _check_read(dut, model, addr)
        elif pick < 0.75:
            wdata = rng.getrandbits(256)
            wstrb = FULL if rng.random() < 0.4 else (rng.getrandbits(32) or 1)
            await _dma_write(dut, model, addr, wdata, wstrb)
        elif pick < 0.9:
            await _check_dma_read(dut, model, addr)
        else:
            # Walker reads probe the L1D on their way to the shared level, so
            # they see CPU and DMA data alike with no fence in between.
            expected = model.read_line(addr)
            got = await _port_transaction(dut, "wup", write=False, addr=addr)
            assert got == expected, f"walker read mismatch @0x{addr:08x}"
    await check_window(dut, model, RANDOM_BASE, 256)
    lq.stop()
