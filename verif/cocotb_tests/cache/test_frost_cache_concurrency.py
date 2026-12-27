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

"""Test concurrent tagged transactions through frost_cache_test_harness.

Keep multiple requests in flight per port and collect responses by id.
Check same-line traffic against the reference model in acceptance order.
"""

import random
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, Lock, ReadOnly

from cocotb_tests.cache.line_scoreboard import drained, ports
from cocotb_tests.cache.test_frost_cache import (
    check_window,
    ALIAS_BASE,
    ALIAS_BYTES,
    BASE_ADDR,
    LINE_BYTES,
    UP_ID_BITS,
    ReferenceModel,
    _fence_sync,
    _line_int,
    _line_transaction,
    _monitor_perf_events,
    _new_perf_counts,
    _setup,
    cache_geometry,
    evict_l1d,
    evict_l2,
    fresh_aliases,
    l1d_tag_state,
    l2_line_bytes,
    make_l1d_next_victim,
    make_l2_next_victim,
)

FULL = (1 << LINE_BYTES) - 1
NUM_IDS = 1 << UP_ID_BITS
MEM_LATENCY = 12  # harness default
L1_LINES = 1024 // LINE_BYTES  # harness L1 = 1 KiB
FRESH_BYTES = 0x10000

# Each test uses a separate 256 KiB region. Behavioral DDR persists across
# resets between tests. Reference models capture backing bytes before reads
# and partial writes.
PIPE_BASE = BASE_ADDR + 0x400000
HUM_BASE = BASE_ADDR + 0x440000
MUM_BASE = BASE_ADDR + 0x480000
MERGE_BASE = BASE_ADDR + 0x4C0000
WAITER_BASE = BASE_ADDR + 0x500000
CONFLICT_BASE = BASE_ADDR + 0x540000
WBFILL_BASE = BASE_ADDR + 0x580000
FENCE_BASE = BASE_ADDR + 0x5C0000
RANDOM_BASE = BASE_ADDR + 0x600000
TAG_INSTALL_BASE = BASE_ADDR + 0x640000
STALE_BASE = BASE_ADDR + 0x680000
STARVE_BASE = BASE_ADDR + 0x6C0000
TURNS_BASE = BASE_ADDR + 0x700000
FILL_TURNS_BASE = BASE_ADDR + 0x740000
READ_HITS_BASE = BASE_ADDR + 0x780000
STORE_HITS_BASE = BASE_ADDR + 0x7C0000
PROBE_ACK_BASE = BASE_ADDR + 0xEC0000
# Offset of a test's eviction reads inside its region.
EVICT_OFFSET = 0x30000
RESP_TIMEOUT_CYCLES = 5_000

# frost_cache.sv WbStarveLimit: the loads of the downstream request register
# a pending writeback may lose to fills before the next load is a
# writeback's. A writeback that becomes pending while the register holds a
# fill therefore fires after at most WB_STARVE_LIMIT + 1 fill acceptances.
WB_STARVE_LIMIT = 3
# The writeback slots take turns (the pick rotates from the slot after the
# last one loaded), so a pending slot is loaded within NUM_WB writeback loads:
# NUM_WB * (WB_STARVE_LIMIT + 1) loads of the register. NUM_WB is 2.
WB_SLOT_TURN_BOUND = 2 * (WB_STARVE_LIMIT + 1)
WB_FREE = 0  # wb_state_e ordinals: FREE, FILLING, PEND, SENT
WB_PEND = 2
MS_FREE = 0  # mshr_state_e ordinal of a free miss slot
# Acceptances are spaced so that the fill accepted at one completes, responds,
# and its reader re-issues into a re-allocated miss slot before the next, and
# so that a writeback's acknowledgement (one memory latency) frees its slot
# well before the next acceptance.
STARVE_GRANT_SPACING = 64
# The bench gives up on a writeback after this many acceptances. The cache's
# own tripwire (32 lost loads) is below it, so a pick that starves the
# writeback stops the run there first.
STARVE_GIVE_UP_FILLS = 48


class _Ids:
    """Per-port id allocator: ids cycle so consecutive requests never share one."""

    def __init__(self) -> None:
        self._next = {"up": 0, "iup": 0, "wup": 0}
        self._modulus = {"up": NUM_IDS, "iup": NUM_IDS, "wup": NUM_IDS // 2}

    def take(self, port: str) -> int:
        value = self._next[port]
        self._next[port] = (value + 1) % self._modulus[port]
        return value


_ids = _Ids()


async def _fire(
    dut: Any,
    port: str,
    *,
    write: bool,
    addr: int,
    req_id: int,
    wdata: int = 0,
    wstrb: int = 0,
) -> None:
    """Present one request and return in the cycle after it fired."""
    assert not (port == "up" and write and wstrb == FULL)
    req_valid = getattr(dut, f"i_{port}_req_valid")
    req_ready = getattr(dut, f"o_{port}_req_ready")
    await FallingEdge(dut.i_clk)
    req_valid.value = 1
    getattr(dut, f"i_{port}_req_write").value = 1 if write else 0
    getattr(dut, f"i_{port}_req_addr").value = addr
    getattr(dut, f"i_{port}_req_wdata").value = wdata
    getattr(dut, f"i_{port}_req_wstrb").value = wstrb
    getattr(dut, f"i_{port}_req_id").value = req_id
    for _ in range(RESP_TIMEOUT_CYCLES):
        await ReadOnly()
        if int(req_ready.value) == 1:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(f"{port}: request never accepted (addr=0x{addr:08x})")
    await FallingEdge(dut.i_clk)
    req_valid.value = 0


class _Collector:
    """Background monitor gathering every response on a port keyed by id."""

    def __init__(self, dut: Any, port: str) -> None:
        self.monitor = ports[port]
        assert not self.monitor.collect and self.monitor.dut is dut
        self.monitor.collect = True
        self.monitor.pending.clear()
        self.pending = self.monitor.pending

    @property
    def cycle(self) -> int:
        """Current port edge number."""
        return self.monitor.cycle

    async def wait_for(self, req_id: int) -> tuple[int, int]:
        """Consume one completion, preserving its response edge."""
        op = await self.monitor.take(req_id, RESP_TIMEOUT_CYCLES)
        return op.finish, op.data

    def stop(self) -> None:
        self.monitor.check_empty()
        self.monitor.collect = False


async def _transaction(
    dut: Any,
    port: str,
    col: _Collector,
    *,
    write: bool,
    addr: int,
    wdata: int = 0,
    wstrb: int = 0,
) -> int:
    """One transaction or a sequence of legal dword stores to seed a CPU line."""
    if port == "up" and write and wstrb == FULL:
        for offset in range(0, LINE_BYTES, 8):
            await _transaction(
                dut, port, col, write=True, addr=addr, wdata=wdata, wstrb=0xFF << offset
            )
        return 0
    req_id = _ids.take(port)
    await _fire(
        dut, port, write=write, addr=addr, req_id=req_id, wdata=wdata, wstrb=wstrb
    )
    _, data = await col.wait_for(req_id)
    return data


async def _settle(dut: Any, cycles: int = 80) -> None:
    for _ in range(cycles):
        await FallingEdge(dut.i_clk)


async def _evict_with_reads(
    dut: Any, col: _Collector, base: int, lines: int = 256
) -> None:
    """Read aliasing lines so every level forgets the test's lines.

    The harness caches are tiny, so `lines` lines push everything out with
    clean victims. A fill alone becomes its set's most recently used only
    one time in 32 (bimodal insertion), so each line is read twice through
    the L1D, the second read a hit there, and then each L2 line twice
    through the walker port, which reaches the L2 directly.
    """
    for line in range(lines):
        addr = base + line * LINE_BYTES
        await _transaction(dut, "up", col, write=False, addr=addr)
        await _transaction(dut, "up", col, write=False, addr=addr)
    await _settle(dut)
    walker = _Collector(dut, "wup")
    l2_line = l2_line_bytes(dut)
    for off in range(0, lines * LINE_BYTES, l2_line):
        await _transaction(dut, "wup", walker, write=False, addr=base + off)
        await _transaction(dut, "wup", walker, write=False, addr=base + off)
    walker.stop()
    await _settle(dut)


def _reads_on(dut: Any, port: str, col: _Collector) -> Any:
    """Return a read of one line on port whose response col collects."""

    async def _read(addr: int) -> int:
        return await _transaction(dut, port, col, write=False, addr=addr)

    return _read


async def _evict_through(
    dut: Any, col: _Collector, addr: int, avoid_l2_sets: frozenset[int] = frozenset()
) -> None:
    """Push addr's line out of the L1D (evict_l1d) with reads col collects."""
    await evict_l1d(dut, addr, avoid_l2_sets, read=_reads_on(dut, "up", col))


@cocotb.test()
@drained
async def test_pipelined_hits(dut: Any) -> None:
    """Back-to-back read hits complete one per cycle, not one per hit latency."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    n = 8
    for line in range(n):
        addr = PIPE_BASE + line * LINE_BYTES
        wdata = _line_int(bytes([(0x50 + line + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, FULL)
        await _transaction(
            dut, "up", col, write=True, addr=addr, wdata=wdata, wstrb=FULL
        )
    # Warm: read each once so every line is an L1D hit, then wait for quiet.
    for line in range(n):
        await _transaction(
            dut, "up", col, write=False, addr=PIPE_BASE + line * LINE_BYTES
        )
    await _settle(dut)

    ids = []
    await FallingEdge(dut.i_clk)
    start = col.cycle
    dut.i_up_req_valid.value = 1
    dut.i_up_req_write.value = 0
    for line in range(n):
        req_id = _ids.take("up")
        ids.append((req_id, line))
        dut.i_up_req_addr.value = PIPE_BASE + line * LINE_BYTES
        dut.i_up_req_id.value = req_id
        await FallingEdge(dut.i_clk)
    dut.i_up_req_valid.value = 0
    assert [(op.ident, op.start) for op in col.monitor.history[-n:]] == [
        (rid, start + line + 1) for rid, line in ids
    ], "hit stream did not fire on consecutive edges"
    last = 0
    for req_id, line in ids:
        cycle, data = await col.wait_for(req_id)
        assert data == model.read_line(PIPE_BASE + line * LINE_BYTES), (
            f"line {line} mismatch"
        )
        assert not last or cycle == last + 1, "bubble in hit replies"
        last = max(last, cycle)
    elapsed = last - start
    dut._log.info(f"{n} pipelined hits completed in {elapsed} cycles")
    # Blocking: >= n * 5 cycles. Pipelined: n + latency + a few.
    assert elapsed <= n + 12, f"hits did not pipeline: {elapsed} cycles for {n}"
    col.stop()


@cocotb.test()
@drained
async def test_hit_under_miss(dut: Any) -> None:
    """A hit issued behind a miss completes before the miss."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    hit_addr = HUM_BASE + 3 * LINE_BYTES
    miss_addr = HUM_BASE + 0x20000 + 7 * LINE_BYTES
    hit_data = _line_int(bytes([0x11 + b for b in range(32)]))
    miss_data = _line_int(bytes([0x77 + b for b in range(32)]))
    for addr, data in ((hit_addr, hit_data), (miss_addr, miss_data)):
        model.write_line(addr, data, FULL)
        await _transaction(
            dut, "up", col, write=True, addr=addr, wdata=data, wstrb=FULL
        )
    # Evict everything, then bring only hit_addr back.
    await _evict_with_reads(dut, col, HUM_BASE + EVICT_OFFSET)
    await _transaction(dut, "up", col, write=False, addr=hit_addr)
    await _settle(dut)

    miss_id, hit_id = _ids.take("up"), _ids.take("up")
    await _fire(dut, "up", write=False, addr=miss_addr, req_id=miss_id)
    await _fire(dut, "up", write=False, addr=hit_addr, req_id=hit_id)
    hit_cycle, hit_got = await col.wait_for(hit_id)
    miss_cycle, miss_got = await col.wait_for(miss_id)
    assert hit_got == hit_data and miss_got == miss_data
    assert hit_cycle < miss_cycle, (
        f"hit ({hit_cycle}) did not pass the miss ({miss_cycle})"
    )
    col.stop()


# One isolated miss is selected for installation at R+3 (merge, write,
# registered pick), and for response one cycle after installation. A gap at
# the second loss reaches W two cycles later and L1 hit data three cycles later.
INSTALL_MAX_LOSSES = 3
RESPONSE_MAX_LOSSES = 4


async def _miss_under_hits(dut: Any, *, stores: bool) -> None:
    """Offer a hit every cycle through the miss reply and check all accepted IDs."""
    await _setup(dut)
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    base = STORE_HITS_BASE if stores else READ_HITS_BASE
    # Rotate through three sets to avoid the two held in T and W. With
    # prefetch enabled these reads train L2 lines 0 and 1, predicting line 9.
    hot = [base + i * LINE_BYTES for i in (0, 1, 3)]
    model = ReferenceModel(dut)
    for addr in hot:
        got = await _line_transaction(dut, write=False, addr=addr)
        assert got == model.read_line(addr)
        if not stores:
            # Distinguish every returning hit from its neighbors and the fill.
            model.write_line(addr, addr, 0xFF)
            await _line_transaction(dut, write=True, addr=addr, wdata=addr, wstrb=0xFF)
    miss = base + 18 * LINE_BYTES
    await _fire(dut, "up", write=False, addr=miss, req_id=0)

    # Repeated _fire calls would leave bubbles. Reserve ID 0 for the read miss.
    dut.i_up_req_write.value = int(stores)
    dut.i_up_req_wstrb.value = 0xFF if stores else 0
    live = {0: (miss, -1)}
    sent = stalls = 0
    fill = install = response = None
    for cycle in range(RESP_TIMEOUT_CYCLES):
        # Keep pressure on for another full rotation of IDs after the reply.
        streaming = response is None or cycle - response < NUM_IDS
        ident = 1 + sent % (NUM_IDS - 1)
        addr = hot[sent % len(hot)]
        word = 0x1234 + sent
        assert not streaming or ident not in live
        dut.i_up_req_valid.value = int(streaming)
        dut.i_up_req_addr.value = addr
        dut.i_up_req_id.value = ident
        dut.i_up_req_wdata.value = word
        await ReadOnly()
        if l1.up_req_fire.value:
            live[ident] = (addr, cycle)
            sent += 1
            if stores:
                model.write_line(addr, word, 0xFF)
        elif streaming:
            # A single skid stall suffices. No throttling before contention
            # or once the miss has been served.
            assert fill is not None and response is None
            stalls += 1
            assert stalls <= 1
        if dut.o_up_resp_valid.value:
            assert not dut.o_up_resp_error.value
            reply = int(dut.o_up_resp_id.value)
            target, accepted = live.pop(reply)
            if reply == 0:
                assert install is not None and l1.mshr_resp_fire.value
                response = cycle
            elif fill is None:
                # Before the fill returns, check the uncontended hit latency.
                assert cycle - accepted == (2 if stores else 3)
            if reply == 0 or not stores:
                assert int(dut.o_up_resp_rdata.value) == model.read_line(target)
        if l1.resp_is_fill.value:
            assert fill is None and not l1.i_down_resp_error.value
            assert int(l1.i_down_resp_rdata.value) == model.read_line(miss)
            fill = cycle
        if l1.mshr_write_fire.value:
            assert fill is not None and install is None
            install = cycle
        if fill is not None and cycle >= fill + 3 and install is None:
            assert stores and l1.fw_valid_q.value and l1.w_writes_data.value
            assert cycle - (fill + 3) < INSTALL_MAX_LOSSES, "fill installation overdue"
        if install is not None and cycle > install and response is None:
            assert l1.mshr_resp_any.value
            assert l1.ack_pop.value if stores else l1.resp_data_now.value
            assert cycle - (install + 1) < RESPONSE_MAX_LOSSES, "miss response overdue"
        await FallingEdge(dut.i_clk)
        if not streaming and not live:
            break
    else:
        raise AssertionError(f"undrained IDs {live}")

    assert fill is not None and install is not None and response is not None
    dut._log.info(
        f"install R+{install - fill}, reply R+{response - fill}, "
        f"{sent} hits, {stalls} stall cycles"
    )
    # Require actual contention at the intended port in each test.
    if stores:
        assert install > fill + 3
        for addr in hot:
            got = await _line_transaction(dut, write=False, addr=addr)
            assert got == model.read_line(addr)
    else:
        assert response > install + 1


@cocotb.test()
async def test_l1d_response_under_read_hits(dut: Any) -> None:
    """Read hits can delay a selected miss response by at most four cycles."""
    await _miss_under_hits(dut, stores=False)


@cocotb.test()
async def test_l1d_install_under_store_hits(dut: Any) -> None:
    """Store hits can delay a selected fill installation by at most three cycles."""
    await _miss_under_hits(dut, stores=True)


@cocotb.test()
@drained
async def test_miss_under_miss(dut: Any) -> None:
    """Overlap three cold misses and bound their spread by the longest read delay."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    # Distinct sets at every level.
    addrs = [MUM_BASE + 0x10000 * k + (5 + 3 * k) * LINE_BYTES for k in range(3)]
    for k, addr in enumerate(addrs):
        data = _line_int(bytes([(0x30 * (k + 1) + b) & 0xFF for b in range(32)]))
        model.write_line(addr, data, FULL)
        await _transaction(
            dut, "up", col, write=True, addr=addr, wdata=data, wstrb=FULL
        )
    await _evict_with_reads(dut, col, MUM_BASE + EVICT_OFFSET)

    ids = [_ids.take("up") for _ in addrs]
    for req_id, addr in zip(ids, addrs):
        await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
    last_request = col.cycle
    cycles = []
    for req_id, addr in zip(ids, addrs):
        cycle, got = await col.wait_for(req_id)
        assert got == model.read_line(addr), f"mismatch @0x{addr:08x}"
        cycles.append(cycle)
    spread = max(cycles) - min(cycles)
    dut._log.info(f"three overlapped misses: responses within {spread} cycles")
    assert min(cycles) > last_request, "first response before all misses were in flight"
    # delay_for in axi_behavioral_memory adds up to latency_jitter cycles
    # and, with reordering, the three high bits of the LFSR (0..7).
    mem = dut.main_memory
    longest = (
        int(mem.latency.value)
        + int(mem.latency_jitter.value)
        + (7 if int(mem.reorder.value) else 0)
    )
    assert spread < longest, f"misses serialized: spread {spread}, limit {longest}"
    col.stop()


@cocotb.test()
@drained
async def test_write_miss_early_ack_and_merge(dut: Any) -> None:
    """A write miss is acknowledged before its fill lands; later writes merge into it."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    addr = MERGE_BASE + 11 * LINE_BYTES
    seed = _line_int(bytes([(0xA0 + b) & 0xFF for b in range(32)]))
    model.write_line(addr, seed, FULL)
    await _transaction(dut, "up", col, write=True, addr=addr, wdata=seed, wstrb=FULL)
    await _evict_with_reads(dut, col, MERGE_BASE + EVICT_OFFSET)

    w1 = _line_int(bytes([0x11] * 32))
    w2 = _line_int(bytes([0x22] * 32))
    model.write_line(addr, w1, 0x0000_00FF)
    model.write_line(addr, w2, 0x00FF_0000)
    id1, id2, id3 = (_ids.take("up") for _ in range(3))
    start = col.cycle
    await _fire(
        dut, "up", write=True, addr=addr, req_id=id1, wdata=w1, wstrb=0x0000_00FF
    )
    await _fire(
        dut, "up", write=True, addr=addr, req_id=id2, wdata=w2, wstrb=0x00FF_0000
    )
    await _fire(dut, "up", write=False, addr=addr, req_id=id3)
    ack1, _ = await col.wait_for(id1)
    ack2, _ = await col.wait_for(id2)
    read_cycle, got = await col.wait_for(id3)
    assert ack1 - start < MEM_LATENCY, (
        f"write miss ack waited for the fill ({ack1 - start})"
    )
    assert ack2 - start < MEM_LATENCY, (
        f"merged write ack waited for the fill ({ack2 - start})"
    )
    assert got == model.read_line(addr), (
        "read did not see both merged writes over the fill"
    )
    assert read_cycle >= ack2
    col.stop()


@cocotb.test()
@drained
async def test_read_waiter(dut: Any) -> None:
    """Secondary reads of a line under fill complete with the fill's data."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    addr = WAITER_BASE + 2 * LINE_BYTES
    data = _line_int(bytes([(0xC3 + b) & 0xFF for b in range(32)]))
    model.write_line(addr, data, FULL)
    await _transaction(dut, "up", col, write=True, addr=addr, wdata=data, wstrb=FULL)
    await _evict_with_reads(dut, col, WAITER_BASE + EVICT_OFFSET)

    ids = [_ids.take("up") for _ in range(3)]
    for req_id in ids:
        await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
    for req_id in ids:
        _, got = await col.wait_for(req_id)
        assert got == data, f"id {req_id}: 0x{got:064x}"
    col.stop()


@cocotb.test()
@drained
async def test_set_conflict(dut: Any) -> None:
    """Misses on more lines of one set than it has ways wait for a way.

    With the bridge held, reads of L1D_WAYS + 1 cold lines of one L1 set go
    out back to back: the first L1D_WAYS each own a way of the set until
    their fills install, so the last one waits in the decision stage until
    a way frees. Every read returns its own data. Then a read, a partial
    write and a read of two of the lines run back to back.
    """
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    ways = cache_geometry(dut).l1d_ways
    # 1 KiB apart: one L1 set at any number of ways.
    lines = [CONFLICT_BASE + 6 * LINE_BYTES + n * 1024 for n in range(ways + 1)]
    for k, addr in enumerate(lines):
        data = _line_int(bytes([(0x60 + 0x20 * k + b) & 0xFF for b in range(32)]))
        model.write_line(addr, data, FULL)
        await _transaction(
            dut, "up", col, write=True, addr=addr, wdata=data, wstrb=FULL
        )
    await _evict_with_reads(dut, col, CONFLICT_BASE + EVICT_OFFSET)

    waits = [0]

    async def _count_way_waits() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            waits[0] += int(l1.stall_ways.value)

    counter = cocotb.start_soon(_count_way_waits())
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    ids = [_ids.take("up") for _ in lines]
    for req_id, addr in zip(ids, lines):
        await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
    await _settle(dut, 40)
    assert waits[0] > 0, "no miss waited for a way of its set"
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    for req_id, addr in zip(ids, lines):
        _, got = await col.wait_for(req_id)
        assert got == model.read_line(addr), f"mismatch @0x{addr:08x}"
    counter.cancel()
    # And a write into the set, followed by a read of the written line.
    x, y = lines[0], lines[-1]
    w = _line_int(bytes([0x5A] * 32))
    model.write_line(y, w, 0xF0F0_F0F0)
    ida, idb, idc = (_ids.take("up") for _ in range(3))
    await _fire(dut, "up", write=False, addr=x, req_id=ida)
    await _fire(dut, "up", write=True, addr=y, req_id=idb, wdata=w, wstrb=0xF0F0_F0F0)
    await _fire(dut, "up", write=False, addr=y, req_id=idc)
    _, gx = await col.wait_for(ida)
    await col.wait_for(idb)
    _, gy = await col.wait_for(idc)
    assert gx == model.read_line(x) and gy == model.read_line(y)
    col.stop()


@cocotb.test()
@drained
async def test_fill_waits_for_pending_writeback(dut: Any) -> None:
    """A fill of a line whose writeback is still in flight returns the written-back data."""
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    x = WBFILL_BASE + 4 * LINE_BYTES
    seed = _line_int(bytes([(0x9A + b) & 0xFF for b in range(32)]))
    model.write_line(x, seed, FULL)
    await _transaction(dut, "up", col, write=True, addr=x, wdata=seed, wstrb=FULL)
    await _settle(dut)
    # Read new lines of x's set until its next miss would evict dirty x, then
    # write a new line of the set and re-read x at once. The read's fill must
    # not overtake the writeback.
    await make_l1d_next_victim(dut, x, read=_reads_on(dut, "up", col))
    geom = cache_geometry(dut)
    alias = fresh_aliases(x, geom.l1d_way_bytes, 1)[0]
    w = _line_int(bytes([0x33] * 32))
    model.write_line(alias, w, 0xFF)
    ida, idb = _ids.take("up"), _ids.take("up")
    await _fire(dut, "up", write=True, addr=alias, req_id=ida, wdata=w, wstrb=0xFF)
    await _fire(dut, "up", write=False, addr=x, req_id=idb)
    await col.wait_for(ida)
    _, got = await col.wait_for(idb)
    assert got == seed, f"fill overtook the writeback: 0x{got:064x}"
    # Read back the dirty alias too.
    assert await _transaction(
        dut, "up", col, write=False, addr=alias
    ) == model.read_line(alias)
    col.stop()


class _WritebackPendingMonitor:
    """Record, per writeback slot of one cache, the first cycle it is WB_PEND."""

    def __init__(self, dut: Any, cache: Any) -> None:
        self._dut = dut
        self._cache = cache
        self.cycle = 0
        self.num_wb = int(cache.NUM_WB.value)
        self.pend_cycle: list[int | None] = [None] * self.num_wb
        self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        while True:
            await FallingEdge(self._dut.i_clk)
            self.cycle += 1
            for j in range(self.num_wb):
                if (
                    self.pend_cycle[j] is None
                    and int(self._cache.wb_state_q[j].value) == WB_PEND
                ):
                    self.pend_cycle[j] = self.cycle

    def any_pending(self) -> bool:
        return any(cycle is not None for cycle in self.pend_cycle)

    def all_pending(self) -> bool:
        return all(cycle is not None for cycle in self.pend_cycle)

    def stop(self) -> None:
        self._task.cancel()


class _FreshLines:
    """Lines never touched before, at L1 offsets no reader holds in flight.

    An offset is a line's position within the L1's size, so lines at one
    offset share an L1 set at any number of ways. Each line is a new tag at
    an offset that starts an L2 line (`sectors` L1 lines per L2 line), so
    every read misses at every level with a clean victim and no other fresh
    line shares its L2 line. In-flight lines take distinct offsets, and with
    them distinct L2 sets, so none waits on another's miss slot or on a set
    whose ways all wait for fills. `skip` holds the offsets the test uses
    for its own lines; a fresh line avoids their L2 lines too.
    """

    def __init__(self, base: int, skip: frozenset[int], sectors: int) -> None:
        self._base = base
        self._sectors = sectors
        self._skip_groups = {index // sectors for index in skip}
        self._tag = [0] * L1_LINES
        self.in_flight: set[int] = set()

    def take(self) -> tuple[int, int | None]:
        """Return (addr, index) of a fresh line and mark its index in flight."""
        for index in range(0, L1_LINES, self._sectors):
            if (
                index // self._sectors not in self._skip_groups
                and index not in self.in_flight
            ):
                break
        else:
            raise AssertionError("every L1 offset is in flight")
        assert self._tag[index] < FRESH_BYTES // 1024, "fresh-line region exhausted"
        addr = self._base + self._tag[index] * 1024 + index * LINE_BYTES
        self._tag[index] += 1
        self.in_flight.add(index)
        return addr, index

    def release(self, index: int | None) -> None:
        if index is not None:
            self.in_flight.discard(index)


class _LinesThen:
    """Serve the caller's lines in order, then (if given) fresh ones."""

    def __init__(self, first: list[int], then: _FreshLines | None) -> None:
        self._first = list(first)
        self._then = then

    def take(self) -> tuple[int, int | None]:
        if self._first:
            return self._first.pop(0), None
        if self._then is None:
            raise AssertionError("the reader's lines are exhausted")
        return self._then.take()

    def release(self, index: int | None) -> None:
        if self._then is not None:
            self._then.release(index)


async def _stream_reader(
    dut: Any,
    col: _Collector,
    model: ReferenceModel,
    lines: _FreshLines | _LinesThen,
    port_lock: Lock,
    ids: tuple[int, int],
    stop: list[bool],
) -> None:
    """Keep one read miss in flight, re-issuing as each fill returns.

    Readers alternate between two ids of their own, so ids never repeat
    among in-flight requests however unevenly the fills complete.
    """
    issued = 0
    while not stop[0]:
        addr, index = lines.take()
        req_id = ids[issued % 2]
        issued += 1
        expected = model.read_line(addr)
        async with port_lock:
            await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
        _, got = await col.wait_for(req_id)
        lines.release(index)
        assert got == expected, f"stream read mismatch @0x{addr:08x}"


async def _dirty_victim_reader(
    dut: Any,
    col: _Collector,
    model: ReferenceModel,
    cache: Any,
    aliases: list[int],
    port_lock: Lock,
    ids: tuple[int, int],
    stop: list[bool],
) -> None:
    """Read the aliases of dirty lines, one whenever a writeback slot is free.

    A dirty-victim miss that finds no free slot parks in the decision stage
    and holds every request behind it, which would dry up the fill stream
    the test needs; gated on a free slot, each miss allocates at once and
    takes slot 0 the moment its acknowledgement frees it. Two ids let a read
    whose fill the pick keeps waiting stay in flight while the next issues.
    """
    num_wb = int(cache.NUM_WB.value)
    pending: list[tuple[int, int, int]] = []  # (id, addr, expected)
    issued = 0
    for addr in aliases:
        for _ in range(RESP_TIMEOUT_CYCLES):
            while pending and col.pending.get(pending[0][0]):
                req_id, done, expected = pending.pop(0)
                _, got = await col.wait_for(req_id)
                assert got == expected, f"dirty-victim read @0x{done:08x}"
            if stop[0] or (
                len(pending) < 2
                and any(
                    int(cache.wb_state_q[j].value) == WB_FREE for j in range(num_wb)
                )
            ):
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError("no writeback slot freed for the next dirty victim")
        if stop[0]:
            break
        req_id = ids[issued % 2]
        issued += 1
        expected = model.read_line(addr)
        async with port_lock:
            await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
        pending.append((req_id, addr, expected))
        # Let the miss take its slot before the slots are checked again.
        await _settle(dut, 24)
    for req_id, done, expected in pending:
        _, got = await col.wait_for(req_id)
        assert got == expected, f"dirty-victim read @0x{done:08x}"


async def _release_downstream_once(dut: Any) -> tuple[bool, bool, int]:
    """Let the bridge accept for one cycle; report (fired, write, addr)."""
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    await ReadOnly()
    fired = (
        int(dut.stack_down_req_valid.value) == 1
        and int(dut.stack_down_req_ready.value) == 1
    )
    write = int(dut.stack_down_req_write.value) == 1
    addr = int(dut.stack_down_req_addr.value)
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    return fired, write, addr


@cocotb.test()
@drained
async def test_writeback_wins_within_bound_under_fill_stream(dut: Any) -> None:
    """A writeback fires within WB_STARVE_LIMIT + 1 fill acceptances of becoming pending.

    The downstream pick normally prefers fills. WbStarveLimit bounds how
    many register loads a writeback can lose before it gets a turn.

    Hold the bridge with i_down_hold and release one acceptance every
    STARVE_GRANT_SPACING cycles. Four readers keep L2 fills pending; the
    first evicts a dirty line into a writeback slot. Require the writeback
    to lose at least one acceptance, then meet the bound. The cache's
    32-load tripwire and STARVE_GIVE_UP_FILLS catch starvation. Read back
    the data after the hierarchy drains.
    """
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    model.capture_region(STARVE_BASE, 0x10000 + FRESH_BYTES)
    model.capture_region(ALIAS_BASE, ALIAS_BYTES)
    cache = dut.cache_hierarchy.cluster_cache.l2_cache

    a = STARVE_BASE + 7 * LINE_BYTES
    v0 = _line_int(bytes([(0xA5 + b) & 0xFF for b in range(32)]))
    model.write_line(a, v0, FULL)
    await _transaction(dut, "up", col, write=True, addr=a, wdata=v0, wstrb=FULL)
    # Push the dirty line into the L2 by evicting it from the L1D, and let the
    # L1D's writeback and its acknowledgement drain. Then read new lines of its
    # L2 set until the set's next miss would evict it.
    await _evict_through(dut, col, a)
    await _settle(dut)
    await make_l2_next_victim(dut, a)
    evictor = fresh_aliases(a, cache_geometry(dut).l2_way_bytes, 1)[0]
    await _settle(dut)

    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    mon = _WritebackPendingMonitor(dut, cache)
    l2_line = l2_line_bytes(dut)
    fresh = _FreshLines(
        STARVE_BASE + 0x10000, skip=frozenset({7}), sectors=l2_line // LINE_BYTES
    )
    port_lock = Lock()
    stop = [False]
    readers = [
        cocotb.start_soon(
            _stream_reader(
                dut,
                col,
                model,
                _LinesThen([evictor], fresh) if r == 0 else fresh,
                port_lock,
                (r, r + 4),
                stop,
            )
        )
        for r in range(4)
    ]

    # The evicting fill leaves the line in a writeback slot behind the fill
    # the register already holds; the stream then fills the miss slots.
    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if mon.any_pending():
            break
    else:
        raise AssertionError("the evicting fill never left a writeback pending")
    await _settle(dut, STARVE_GRANT_SPACING)

    fills_before_wb = 0
    wb_fired = False
    while fills_before_wb < STARVE_GIVE_UP_FILLS:
        fired, write, addr = await _release_downstream_once(dut)
        assert fired, "a released acceptance found no request presented"
        if write:
            assert addr == a & ~(l2_line - 1), (
                f"unexpected write fired downstream @0x{addr:08x}"
            )
            wb_fired = True
            break
        fills_before_wb += 1
        await _settle(dut, STARVE_GRANT_SPACING)
    stop[0] = True
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    dut._log.info(f"writeback fired after {fills_before_wb} fill acceptances")
    assert wb_fired, f"writeback still pending after {fills_before_wb} fill acceptances"
    assert fills_before_wb >= 1, "the writeback never lost an acceptance to a fill"
    assert fills_before_wb <= WB_STARVE_LIMIT + 1, (
        f"writeback fired only after {fills_before_wb} fill acceptances; "
        f"the bound is {WB_STARVE_LIMIT + 1}"
    )
    for reader in readers:
        await reader
    mon.stop()
    await _settle(dut)

    assert await _transaction(dut, "up", col, write=False, addr=a) == v0
    expected = model.read_line(evictor)
    assert await _transaction(dut, "up", col, write=False, addr=evictor) == expected
    col.stop()


@cocotb.test()
@drained
async def test_writeback_slots_take_turns_under_dirty_victim_stream(dut: Any) -> None:
    """A pending writeback slot gets a turn while another slot is recycled.

    The pick rotates after each writeback load, bounding a slot's wait by
    NUM_WB writeback loads, or WB_SLOT_TURN_BOUND total register loads.

    At the L2, gate dirty-victim reads on a free slot so they recycle slot 0
    without blocking the decision stage. Two other readers keep fills
    pending between writebacks. Slot 1 must lose at least one writeback
    grant to slot 0, then fire within WB_SLOT_TURN_BOUND + 1 acceptances
    of the first bridge release.
    The cache's 32-load tripwire and STARVE_GIVE_UP_FILLS catch starvation.
    Read every line back after the hierarchy drains.
    """
    await _setup(dut)
    cache = dut.cache_hierarchy.cluster_cache.l2_cache
    if int(cache.NUM_WB.value) != 2:
        dut._log.info("skipped: the bench drives exactly two writeback slots")
        return
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    model.capture_region(TURNS_BASE, 0x10000 + FRESH_BYTES)
    model.capture_region(ALIAS_BASE, ALIAS_BYTES)

    base = TURNS_BASE
    n_dirty = 12
    # One dirty line per L2 line.
    l2_line = l2_line_bytes(dut)
    sectors = l2_line // LINE_BYTES
    dirty = [base + i * l2_line for i in range(n_dirty)]
    geom = cache_geometry(dut)
    dirty_sets = frozenset(geom.l2_set(d) for d in dirty)
    for i, d in enumerate(dirty):
        v = _line_int(bytes([(0x30 + 9 * i + b) & 0xFF for b in range(32)]))
        model.write_line(d, v, FULL)
        await _transaction(dut, "up", col, write=True, addr=d, wdata=v, wstrb=FULL)
        # Push the dirty line into the L2 by evicting it from the L1D, with
        # reads that stay out of every dirty line's L2 set.
        await _evict_through(dut, col, d, avoid_l2_sets=dirty_sets)
    await _settle(dut)
    # Read new lines of each dirty line's L2 set until the set's next miss
    # would evict the line; a read of one more new line then evicts it.
    aliases = []
    for d in dirty:
        await make_l2_next_victim(dut, d)
        aliases.append(fresh_aliases(d, geom.l2_way_bytes, 1)[0])
    await _settle(dut)

    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    mon = _WritebackPendingMonitor(dut, cache)
    port_lock = Lock()
    stop = [False]
    dirty_reader = cocotb.start_soon(
        _dirty_victim_reader(dut, col, model, cache, aliases, port_lock, (2, 6), stop)
    )
    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if mon.all_pending():
            break
    else:
        raise AssertionError("the two evictions never left both slots pending")
    # Both slots hold a writeback and the register holds the first fill;
    # the fresh reads now keep a fill pending at every load.
    fresh = _FreshLines(
        base + 0x10000, skip=frozenset(range(n_dirty * sectors)), sectors=sectors
    )
    clean_readers = [
        cocotb.start_soon(
            _stream_reader(dut, col, model, fresh, port_lock, (r, r + 4), stop)
        )
        for r in range(2)
    ]
    await _settle(dut, STARVE_GRANT_SPACING)

    target = dirty[1]  # the second eviction's line: slot 1
    fires = 0
    other_wb_fires = 0
    target_fired = False
    while fires < STARVE_GIVE_UP_FILLS:
        fired, write, addr = await _release_downstream_once(dut)
        assert fired, "a released acceptance found no request presented"
        fires += 1
        if write and addr == target:
            target_fired = True
            break
        if write:
            other_wb_fires += 1
        await _settle(dut, STARVE_GRANT_SPACING)
    stop[0] = True
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    dut._log.info(
        f"slot 1's writeback fired as acceptance {fires} after {other_wb_fires} "
        "other writebacks"
    )
    assert target_fired, f"slot 1's writeback still pending after {fires} acceptances"
    assert other_wb_fires >= 1, "slot 1 never lost a writeback load to slot 0"
    assert fires <= WB_SLOT_TURN_BOUND + 1, (
        f"slot 1's writeback fired only as acceptance {fires}; "
        f"the bound is {WB_SLOT_TURN_BOUND + 1}"
    )
    await dirty_reader
    for reader in clean_readers:
        await reader
    mon.stop()
    await _settle(dut)

    for d in dirty:
        assert await _transaction(
            dut, "up", col, write=False, addr=d
        ) == model.read_line(d)
    col.stop()


@cocotb.test()
@drained
async def test_fill_slots_take_turns_under_recycled_misses(dut: Any) -> None:
    """A pending fill gets its turn while lower miss slots keep reallocating.

    The fill pick rotates after each fill load, so a fill that can issue is
    loaded within NUM_MSHR fill loads and fires within NUM_MSHR + 1
    acceptances. A fixed lowest-index pick would let low slots that
    reallocate between acceptances starve a high one.

    At the L2, hold the bridge and start one reader per miss slot but the
    last; each keeps one miss in flight and reallocates a low slot as its
    fill returns. Then one more read takes the last slot. Release one
    acceptance every STARVE_GRANT_SPACING cycles: that read's fill must lose
    at least one acceptance, then fire within the bound.
    """
    await _setup(dut)
    cache = dut.cache_hierarchy.cluster_cache.l2_cache
    num_mshr = int(cache.NUM_MSHR.value)
    l2_line = int(cache.LINE_BYTES.value)
    l1d_mshr = int(dut.cache_hierarchy.hart_cache.l1_cache.NUM_MSHR.value)
    if num_mshr > l1d_mshr:
        dut._log.info(
            f"skipped: the L1D's {l1d_mshr} miss slots cannot hold {num_mshr - 1} "
            "L2 miss slots busy"
        )
        return
    if int(dut.L2_PREFETCH.value):
        dut._log.info("skipped: prefetches take L2 miss slots the readers must hold")
        return
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)
    model.capture_region(FILL_TURNS_BASE, 0x10000 + FRESH_BYTES)

    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    target_index = 9
    target = FILL_TURNS_BASE + target_index * LINE_BYTES
    fresh = _FreshLines(
        FILL_TURNS_BASE + 0x10000,
        skip=frozenset({target_index}),
        sectors=l2_line // LINE_BYTES,
    )
    port_lock = Lock()
    stop = [False]
    readers = [
        cocotb.start_soon(
            _stream_reader(dut, col, model, fresh, port_lock, (r, r + 4), stop)
        )
        for r in range(num_mshr - 1)
    ]

    def slots_in_use() -> list[int]:
        return [
            i for i in range(num_mshr) if int(cache.mshr_state_q[i].value) != MS_FREE
        ]

    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if slots_in_use() == list(range(num_mshr - 1)):
            break
    else:
        raise AssertionError("the readers never held every miss slot but the last")
    target_id = 3
    expected = model.read_line(target)
    async with port_lock:
        await _fire(dut, "up", write=False, addr=target, req_id=target_id)
    for _ in range(RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if slots_in_use() == list(range(num_mshr)):
            break
    else:
        raise AssertionError("the last read never took the last miss slot")
    await _settle(dut, STARVE_GRANT_SPACING)

    target_line = target & ~(l2_line - 1)
    fires = 0
    target_fired = False
    while fires < STARVE_GIVE_UP_FILLS:
        fired, write, addr = await _release_downstream_once(dut)
        assert fired, "a released acceptance found no request presented"
        assert not write, f"unexpected write fired downstream @0x{addr:08x}"
        fires += 1
        if addr == target_line:
            target_fired = True
            break
        await _settle(dut, STARVE_GRANT_SPACING)
    stop[0] = True
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    dut._log.info(f"the last slot's fill fired as acceptance {fires}")
    assert target_fired, f"the last slot's fill still pending after {fires} acceptances"
    assert fires >= 2, "the last slot's fill never lost an acceptance"
    assert fires <= num_mshr + 1, (
        f"the last slot's fill fired only as acceptance {fires}; "
        f"the bound is {num_mshr + 1}"
    )
    _, got = await col.wait_for(target_id)
    assert got == expected, f"read mismatch @0x{target:08x}"
    for reader in readers:
        await reader
    col.stop()


@cocotb.test()
@drained
async def test_l2_fill_tag_install_races_resident_lookup(dut: Any) -> None:
    """A tag lookup spanning a same-set fill install retries and hits.

    Launch a walker read two cycles before I-side and D-side reads of the
    same cold line. The walker allocates, one cached request takes the MSHR's
    one waiter seat, and the other waits for installation. A tag response
    spanning that install must be discarded and retried to avoid a duplicate
    miss. Require two misses (allocation and waiter) and one hit (retry).
    """
    seats = int(dut.cache_hierarchy.cluster_cache.l2_cache.NUM_WAITERS.value)
    if seats > 1:
        dut._log.info(f"skipped: with {seats} L2 waiter seats all three reads attach")
        return
    await _setup(dut)
    cols = {port: _Collector(dut, port) for port in ("up", "iup", "wup")}

    addr = TAG_INSTALL_BASE + 13 * LINE_BYTES
    data = _line_int(bytes([(0x39 + 5 * b) & 0xFF for b in range(LINE_BYTES)]))
    await _transaction(
        dut, "up", cols["up"], write=True, addr=addr, wdata=data, wstrb=FULL
    )

    # Publish the dirty L1D line, then evict it from both cached levels, which
    # writes its distinctive data all the way to backing memory.
    await _fence_sync(dut)
    await _evict_through(dut, cols["up"], addr)
    await evict_l2(dut, addr, read=_reads_on(dut, "wup", cols["wup"]))
    await _settle(dut)

    counts = _new_perf_counts()
    stop = [False]
    monitor = cocotb.start_soon(_monitor_perf_events(dut, counts, stop))

    async def _read(port: str) -> tuple[int, int]:
        req_id = _ids.take(port)
        await _fire(dut, port, write=False, addr=addr, req_id=req_id)
        return await cols[port].wait_for(req_id)

    # Each _fire waits for its first falling edge before asserting valid, so
    # tasks started together make simultaneous upstream requests. The walker
    # goes first by two cycles: its probe then decides (a miss, the line is
    # cold everywhere) before the data-side read enters the L1D, so it does
    # not wait behind that read's fill, and all three meet at the shared
    # level in the order walker, L1I, L1D.
    walker = cocotb.start_soon(_read("wup"))
    for _ in range(2):
        await FallingEdge(dut.i_clk)
    tasks = [cocotb.start_soon(_read(port)) for port in ("up", "iup")] + [walker]
    for port, task in zip(("up", "iup", "wup"), tasks):
        _, got = await task
        assert got == data, f"{port} read mismatch: got 0x{got:064x}"

    # Cover the observers' source-register lag before freezing the totals.
    await _settle(dut, 8)
    stop[0] = True
    await FallingEdge(dut.i_clk)
    await monitor

    assert counts["l2"]["access"] == 3
    assert counts["l2"]["miss"] == 2
    assert counts["l2"]["hit"] == 1
    assert counts["l2"]["writeback"] == 0
    assert counts["l2"]["hit"] + counts["l2"]["miss"] == counts["l2"]["access"]

    for col in cols.values():
        col.stop()


@cocotb.test()
@drained
async def test_stale_match_recycled_slot(dut: Any) -> None:
    """A read must not attach to an MSHR reallocated to another line.

    Stage A's matches pass into T, where valid bits mask them. T refreshes
    matches while held; p_secondary_targets_own_line rejects a waiter or
    merge targeting another line.

    Retire slot 3 with its line register naming X, occupy slots 0-2, then
    reallocate slot 3 to Y. Sweep the delay before a read of X and check
    that each response contains its own line's data.
    """
    await _setup(dut)
    col = _Collector(dut, "up")
    model = ReferenceModel(dut)

    for k in range(14):
        base = STALE_BASE + k * 0x4000
        x = base  # set 0 of this region
        data = _line_int(bytes([(0xA0 + k + b * 3) & 0xFF for b in range(32)]))
        model.write_line(x, data, FULL)
        await _transaction(dut, "up", col, write=True, addr=x, wdata=data, wstrb=FULL)
        # Evict X from the L1 so the slot-3 sequence below misses on it. Each
        # eviction read misses alone and takes slot 0.
        await _evict_through(dut, col, x)
        # Slots 0-2 busy on cold lines, then X misses into slot 3: its line
        # register now names X.
        hold = [_ids.take("up") for _ in range(3)]
        for n, req_id in enumerate(hold):
            await _fire(
                dut, "up", write=False, addr=base + (1 + n) * LINE_BYTES, req_id=req_id
            )
        await _transaction(dut, "up", col, write=False, addr=x)
        for req_id in hold:
            await col.wait_for(req_id)
        # Evict X again (slot 0 is reallocated, slot 3 still names X) and settle.
        await _evict_through(dut, col, x)
        await _settle(dut, 20)

        # The race: slots 0-2 busy again, Y reallocates slot 3, and the read of
        # X follows it k cycles behind.
        busy = [_ids.take("up") for _ in range(3)]
        for n, req_id in enumerate(busy):
            await _fire(
                dut, "up", write=False, addr=base + (4 + n) * LINE_BYTES, req_id=req_id
            )
        y_id = _ids.take("up")
        await _fire(dut, "up", write=False, addr=base + 7 * LINE_BYTES, req_id=y_id)
        for _ in range(k):
            await FallingEdge(dut.i_clk)
        x_id = _ids.take("up")
        await _fire(dut, "up", write=False, addr=x, req_id=x_id)
        for req_id in busy:
            await col.wait_for(req_id)
        await col.wait_for(y_id)
        _, got = await col.wait_for(x_id)
        assert got == data, f"k={k}: X returned 0x{got:064x}, expected 0x{data:064x}"
    col.stop()


@cocotb.test()
@drained
async def test_fence_with_pending_misses(dut: Any) -> None:
    """fence.i drains early-acknowledged write misses before the L1I can refetch."""
    await _setup(dut)
    col = _Collector(dut, "up")
    icol = _Collector(dut, "iup")
    model = ReferenceModel(dut)
    lines = [FENCE_BASE + k * LINE_BYTES for k in range(4)]
    model.capture_region(FENCE_BASE, len(lines) * LINE_BYTES)
    ids = []
    for k, addr in enumerate(lines):
        data = _line_int(bytes([(0x70 + k + b) & 0xFF for b in range(32)]))
        model.write_line(addr, data, 0x0F0F_0F0F)
        req_id = _ids.take("up")
        ids.append(req_id)
        await _fire(
            dut,
            "up",
            write=True,
            addr=addr,
            req_id=req_id,
            wdata=data,
            wstrb=0x0F0F_0F0F,
        )
    for req_id in ids:
        await col.wait_for(req_id)
    # The fills are still landing; the sync must wait for them and then push
    # every dirty line down.
    await _fence_sync(dut)
    for addr in lines:
        got = await _transaction(dut, "iup", icol, write=False, addr=addr)
        assert got == model.read_line(addr), f"iup stale @0x{addr:08x}"
    col.stop()
    icol.stop()


@cocotb.test()
@drained
async def test_random_outstanding_traffic(dut: Any) -> None:
    """Random bursts with several transactions in flight per port, same-line sequences included.

    Reads are checked against the model's state at the moment the read was
    issued (acceptance order per line), so a merge or waiter that exposed a
    later write, or a lost write, shows up as a mismatch.
    """
    await _setup(dut)
    rng = random.Random(random.getrandbits(32))
    cols = {"up": _Collector(dut, "up"), "iup": _Collector(dut, "iup")}
    dmodel = ReferenceModel(dut)
    window_lines = 64  # 2 KiB: thrashes the 1 KiB L1D and lands in/out of L2
    dmodel.capture_region(RANDOM_BASE, window_lines * LINE_BYTES)
    bursts = 80

    async def _d_master() -> None:
        local = random.Random(rng.getrandbits(32))
        for _ in range(bursts):
            burst = local.randrange(1, NUM_IDS + 1)
            issued: list[tuple[int, int | None, int]] = []
            for _ in range(burst):
                line = local.randrange(window_lines)
                addr = RANDOM_BASE + line * LINE_BYTES
                req_id = _ids.take("up")
                if local.random() < 0.45:
                    wdata = local.getrandbits(256)
                    style = local.random()
                    wstrb = (
                        0xFF << (8 * local.randrange(4))
                        if style < 0.4
                        else local.randrange(1, FULL)
                    )
                    dmodel.write_line(addr, wdata, wstrb)
                    await _fire(
                        dut,
                        "up",
                        write=True,
                        addr=addr,
                        req_id=req_id,
                        wdata=wdata,
                        wstrb=wstrb,
                    )
                    issued.append((req_id, None, 0))
                else:
                    expected = dmodel.read_line(addr)
                    await _fire(dut, "up", write=False, addr=addr, req_id=req_id)
                    issued.append((req_id, addr, expected))
            for req_id, read_addr, expected in issued:
                _, got = await cols["up"].wait_for(req_id)
                if read_addr is not None:
                    assert got == expected, (
                        f"D read id {req_id} @0x{read_addr:08x}: "
                        f"got 0x{got:064x} expected 0x{expected:064x}"
                    )
            for _ in range(local.randrange(3)):
                await FallingEdge(dut.i_clk)

    async def _i_master() -> None:
        # The I side reads a region the D side never writes after the warm-up
        # below, so its values are stable.
        local = random.Random(rng.getrandbits(32))
        for _ in range(bursts):
            burst = local.randrange(1, NUM_IDS + 1)
            issued_i: list[tuple[int, int]] = []
            for _ in range(burst):
                line = local.randrange(16)
                addr = RANDOM_BASE + 0x20000 + line * LINE_BYTES
                req_id = _ids.take("iup")
                await _fire(dut, "iup", write=False, addr=addr, req_id=req_id)
                issued_i.append((req_id, addr))
            for req_id, addr in issued_i:
                _, got = await cols["iup"].wait_for(req_id)
                expected = imodel.read_line(addr)
                assert got == expected, f"I read @0x{addr:08x}: got 0x{got:064x}"

    # Warm the I region through the D port and push it down to the shared
    # level so the I side sees it.
    imodel = ReferenceModel(dut)
    for line in range(16):
        addr = RANDOM_BASE + 0x20000 + line * LINE_BYTES
        data = _line_int(bytes([(line * 13 + b) & 0xFF for b in range(32)]))
        imodel.write_line(addr, data, FULL)
        await _transaction(
            dut, "up", cols["up"], write=True, addr=addr, wdata=data, wstrb=FULL
        )
    await _fence_sync(dut)

    tasks = [cocotb.start_soon(_d_master()), cocotb.start_soon(_i_master())]
    for task in tasks:
        await task
    # Final sweep of the D window.
    for line in range(window_lines):
        addr = RANDOM_BASE + line * LINE_BYTES
        expected = dmodel.read_line(addr)
        got = await _transaction(dut, "up", cols["up"], write=False, addr=addr)
        assert got == expected, f"final sweep mismatch @0x{addr:08x}"
    for col in cols.values():
        col.stop()
    await check_window(dut, dmodel, RANDOM_BASE, window_lines)


async def _measure_probe_writeback_delay(dut: Any, probe_addr: int) -> int:
    """Measure cycles from wup request fire to L1D probe writeback ack arrival."""
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    await FallingEdge(dut.i_clk)
    wup_id = _ids.take("wup")
    dut.i_wup_req_valid.value = 1
    dut.i_wup_req_write.value = 0
    dut.i_wup_req_addr.value = probe_addr
    dut.i_wup_req_id.value = wup_id
    await ReadOnly()
    assert int(dut.o_wup_req_ready.value) == 1, "walker port busy before calibration"

    wb_delay: int | None = None
    wup_done = False
    for cycle in range(1, 200):
        await FallingEdge(dut.i_clk)
        dut.i_wup_req_valid.value = 0
        await ReadOnly()
        if int(l1.resp_is_wb.value) == 1:
            assert wb_delay is None, "unexpected duplicate writeback ack during probe"
            wb_delay = cycle
        if int(dut.o_wup_resp_valid.value) == 1:
            assert int(dut.o_wup_resp_id.value) == wup_id
            wup_done = True
            break
    assert wb_delay is not None and wup_done, "probe writeback calibration failed"
    assert wb_delay >= 6, f"probe writeback delay too short ({wb_delay})"
    await _settle(dut, 20)
    return wb_delay


async def _run_probe_ack_sequence(
    dut: Any,
    *,
    hot: list[int],
    store_b: int,
    store_c: int,
    probe_addr: int,
    wb_delay: int,
    idle_after_c: bool,
    stream_cycles: int = 512,
) -> tuple[int, int, int, int, int]:
    """Run probe writeback aligned with read hit, store B, read hit, store C, then hits.

    Returns (probe_ack_rel, b_ack_rel, c_ack_rel, hits_stopped_rel, blocked_cycles).
    """
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    num_ids = 1 << int(dut.UP_ID_BITS.value)
    read_ids = [i for i in range(2, num_ids)]
    id_b = 1
    id_c = 0
    read_idx = 0

    await FallingEdge(dut.i_clk)
    wup_id = _ids.take("wup")
    dut.i_wup_req_valid.value = 1
    dut.i_wup_req_write.value = 0
    dut.i_wup_req_addr.value = probe_addr
    dut.i_wup_req_id.value = wup_id
    dut.i_up_req_valid.value = 0
    await ReadOnly()
    assert int(dut.o_wup_req_ready.value) == 1

    live: dict[int, tuple[int, bool]] = {}
    probe_ack_rel: int | None = None
    b_ack_rel: int | None = None
    c_ack_rel: int | None = None
    wup_done = False
    wb_seen = False
    blocked = 0
    stalls = 0
    end_step = 3 + stream_cycles

    for cycle in range(1, wb_delay + 2 * stream_cycles + 64):
        rel = cycle - wb_delay + 2
        # Advance the request sequence only on a handshake. In particular,
        # keep the last read stable if ready falls at the end of the stream.
        step = rel - stalls
        await FallingEdge(dut.i_clk)
        dut.i_wup_req_valid.value = 0

        if step in (-1, 1) or (
            3 <= step < end_step and not (idle_after_c and step == 3)
        ):
            req_id = read_ids[read_idx % len(read_ids)]
            addr = hot[read_idx % len(hot)]
            assert req_id not in live, f"id {req_id} still active at rel={rel}"
            dut.i_up_req_valid.value = 1
            dut.i_up_req_write.value = 0
            dut.i_up_req_addr.value = addr
            dut.i_up_req_wstrb.value = 0
            dut.i_up_req_id.value = req_id
        elif step == 0:
            assert id_b not in live
            dut.i_up_req_valid.value = 1
            dut.i_up_req_write.value = 1
            dut.i_up_req_addr.value = store_b
            dut.i_up_req_wdata.value = store_b
            dut.i_up_req_wstrb.value = 0xFF
            dut.i_up_req_id.value = id_b
        elif step == 2:
            assert id_c not in live
            dut.i_up_req_valid.value = 1
            dut.i_up_req_write.value = 1
            dut.i_up_req_addr.value = store_c
            dut.i_up_req_wdata.value = store_c
            dut.i_up_req_wstrb.value = 0xFF
            dut.i_up_req_id.value = id_c
        else:
            dut.i_up_req_valid.value = 0

        await ReadOnly()
        req_valid_now = int(dut.i_up_req_valid.value)
        if req_valid_now and int(dut.o_up_req_ready.value):
            live[int(dut.i_up_req_id.value)] = (
                int(dut.i_up_req_addr.value),
                bool(dut.i_up_req_write.value),
            )
            if not int(dut.i_up_req_write.value):
                read_idx += 1
        elif req_valid_now:
            stalls += 1

        if int(l1.resp_is_wb.value) == 1:
            assert rel == 2, f"probe writeback ack arrived at rel={rel}, expected 2"
            wb_seen = True

        if int(l1.probe_ack_fire.value) == 1:
            assert probe_ack_rel is None
            probe_ack_rel = rel

        hit = int(l1.resp_data_now.value)
        queued = int(l1.ack_nonempty.value)
        pop = int(l1.ack_pop.value)
        if probe_ack_rel == rel:
            assert queued and not hit and not pop, "probe did not displace a store"
        if int(dut.o_up_resp_valid.value) == 1:
            assert not int(dut.o_up_resp_error.value)
            rid = int(dut.o_up_resp_id.value)
            target, is_write = live.pop(rid)
            if is_write:
                assert queued and pop and not hit, f"invalid store pop at rel={rel}"
            if rid == id_b:
                b_ack_rel = rel
            elif rid == id_c:
                assert b_ack_rel is not None, "store C acknowledged before B"
                c_ack_rel = rel
            else:
                assert int(dut.o_up_resp_rdata.value) == target
                # B has popped and C is the only outstanding store. Count
                # actual read responses, including the pipeline drain.
                if (
                    b_ack_rel is not None
                    and id_c in live
                    and queued
                    and hit
                    and not pop
                ):
                    blocked += 1

        if -1 <= rel <= 8 or end_step - 2 <= step <= end_step + 6:
            dut._log.info(
                f"{'ctrl' if idle_after_c else 'main'} rel={rel} "
                f"req={req_valid_now}:{int(dut.i_up_req_id.value) if req_valid_now else '-'} "
                f"wb={int(l1.resp_is_wb.value)} p_fire={int(l1.probe_ack_fire.value)} "
                f"ack_ne={int(l1.ack_nonempty.value)} ack_pop={int(l1.ack_pop.value)} "
                f"hit={int(l1.resp_data_now.value)} "
                f"resp={int(dut.o_up_resp_valid.value)}:{int(dut.o_up_resp_id.value)}"
            )

        if int(dut.o_wup_resp_valid.value) == 1:
            assert int(dut.o_wup_resp_id.value) == wup_id
            wup_done = True

        if step >= end_step and wup_done and not live:
            break
    else:
        raise AssertionError(
            f"probe or upstream traffic failed to drain: {live=}, {stalls=}"
        )

    await FallingEdge(dut.i_clk)
    dut.i_up_req_valid.value = 0
    await _settle(dut, 20)
    assert wb_seen and wup_done
    assert probe_ack_rel is not None and b_ack_rel is not None and c_ack_rel is not None
    return probe_ack_rel, b_ack_rel, c_ack_rel, end_step + stalls, blocked


@cocotb.test()
async def test_cache_store_ack_after_probe(dut: Any) -> None:
    """Require bounded, ordered store acks under continuous read offers after a probe."""
    await _setup(dut)
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    col = _Collector(dut, "up")
    # Distinct L1 sets (mod 8 and mod 32) and separated L2 lines to keep hits gap-free.
    hot = [PROBE_ACK_BASE + k * LINE_BYTES for k in (0, 4, 14)]
    store_b = PROBE_ACK_BASE + 9 * LINE_BYTES
    store_c = PROBE_ACK_BASE + 11 * LINE_BYTES
    probe_calib = PROBE_ACK_BASE + 18 * LINE_BYTES
    probe_main = PROBE_ACK_BASE + 21 * LINE_BYTES
    probe_ctrl = PROBE_ACK_BASE + 23 * LINE_BYTES

    for addr in (probe_ctrl, probe_main, probe_calib):
        await _transaction(dut, "up", col, write=False, addr=addr)
    for addr in (*hot, store_b, store_c, probe_calib, probe_main, probe_ctrl):
        await _transaction(
            dut, "up", col, write=True, addr=addr, wdata=addr, wstrb=FULL
        )
    col.stop()
    await _settle(dut, 20)
    for addr in (*hot, store_b, store_c, probe_calib, probe_main, probe_ctrl):
        assert l1d_tag_state(dut, addr) == (True, True), (
            f"0x{addr:08x} not dirty in L1D"
        )

    wb_delay = await _measure_probe_writeback_delay(dut, probe_calib)

    ctrl_probe, ctrl_b, ctrl_c, ctrl_stop, ctrl_blocked = await _run_probe_ack_sequence(
        dut,
        hot=hot,
        store_b=store_b,
        store_c=store_c,
        probe_addr=probe_ctrl,
        wb_delay=wb_delay,
        idle_after_c=True,
    )
    assert ctrl_probe < ctrl_b < ctrl_c <= 16, (
        f"control responses: {ctrl_probe=}, {ctrl_b=}, {ctrl_c=}"
    )
    assert ctrl_blocked == 0, (
        f"read hits displaced C after B in control: {ctrl_blocked}"
    )

    main_probe, main_b, main_c, main_stop, blocked = await _run_probe_ack_sequence(
        dut,
        hot=hot,
        store_b=store_b,
        store_c=store_c,
        probe_addr=probe_main,
        wb_delay=wb_delay,
        idle_after_c=False,
    )
    dut._log.info(
        f"probe={main_probe} b_ack={main_b} c_ack={main_c} "
        f"hits_stop={main_stop} blocked={blocked} "
        f"(ctrl probe={ctrl_probe} b_ack={ctrl_b} c_ack={ctrl_c} "
        f"hits_stop={ctrl_stop} blocked={ctrl_blocked})"
    )
    assert int(l1.ack_nonempty.value) == 0
    assert main_probe < main_b < main_c <= 16, (
        f"responses under continuous read offers: {main_probe=}, {main_b=}, {main_c=}"
    )
    assert blocked == 0, f"read hits displaced C after B: {blocked}"
