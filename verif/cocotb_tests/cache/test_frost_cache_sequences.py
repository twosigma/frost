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


"""Exercise the cluster and private cache interfaces in frost_cache_test_harness."""

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge

from cocotb_tests.cache.line_scoreboard import drained
from cocotb_tests.cache.test_frost_cache import (
    BASE_ADDR,
    LINE_BYTES,
    ReferenceModel,
    _check_read,
    _fence_sync,
    _port_transaction,
    _setup,
    cache_geometry,
    evict_l2,
    l1d_tag_state,
    l2_line_bytes,
)
from cocotb_tests.cache.test_frost_cache_concurrency import _Collector, _fire
from cocotb_tests.cache.test_frost_cache_dma import (
    FULL,
    LoadQueueStub,
    _cpu_write,
    _pattern,
)


async def _until(dut: Any, condition: Callable[[], bool], reason: str) -> None:
    for _ in range(2048):
        if condition():
            return
        await FallingEdge(dut.i_clk)
    raise AssertionError(reason)


def _seed(dut: Any, base: int, size: int) -> ReferenceModel:
    """Initialize cold behavioral DDR and a separate byte image once, before traffic."""
    rng = random.Random(base ^ 0xD047)
    model = ReferenceModel()
    for addr in range(base, base + size, LINE_BYTES):
        data = rng.getrandbits(256)
        model.write_line(addr, data, FULL)
        for i in range(8):
            dut.main_memory.memory[(addr - BASE_ADDR) // 4 + i].value = (
                data >> (32 * i)
            ) & 0xFFFF_FFFF
    return model


@dataclass(frozen=True)
class Request:
    """Expected owner and data captured on the original interface's fire."""

    port: str
    ident: int
    addr: int
    expected: int | None


class ClusterLedger:
    """Join client handshakes to the L2 and check both sides of line widening."""

    def __init__(
        self, dut: Any, model: ReferenceModel, writes: dict[int, tuple[int, int]]
    ) -> None:
        """Track cold reads in distinct L2 sets during the burst."""
        self.dut = dut
        self.c = dut.cache_hierarchy.cluster_cache
        self.size = l2_line_bytes(dut)
        self.model = model
        self.writes = writes
        self.live: dict[int, Request] = {}
        self.memory: dict[int, int] = {}
        self.initial: dict[int, int] = {}
        self.returns: list[int] = []
        self.prefetched: list[int] = []
        self.reorders = 0
        self.last_fill = False
        self.maintenance = 0
        # Each tuple gives the request, ready and response prefixes and
        # the independently constructed high bits of the shared ID.
        bits = int(dut.UP_ID_BITS.value)
        unit = 1 << (bits - 1)
        self.clients = (
            ("d", self.c, "i_l1d_down_", "o_l1d_down_", 0),
            ("walk", self.c, "i_walk_down_", "o_walk_down_", 2 * unit),
            ("i", self.c, "i_l1i_down_", "o_l1i_down_", 3 * unit),
            ("dma", self.c.dma_sequencer, "o_down_", "i_down_", 4 * unit),
            ("pf", self.c.gen_prefetch.prefetcher, "o_", "i_", 5 * unit),
        )
        self.task = cocotb.start_soon(self.run())

    def _reply(self) -> None:
        l2 = self.c.l2_cache
        replies = [
            (port, obj, prefix)
            for port, obj, _, prefix, _ in self.clients
            if getattr(obj, prefix + "resp_valid").value
        ]
        assert len(replies) == int(l2.o_up_resp_valid.value)
        if not replies:
            return
        port, obj, prefix = replies[0]
        req = self.live.pop(int(l2.o_up_resp_id.value))
        assert (port, int(getattr(obj, prefix + "resp_id").value)) == (
            req.port,
            req.ident,
        )
        assert not l2.o_up_resp_error.value
        if req.expected is not None:
            sector = req.addr % self.size
            actual = int(l2.o_up_resp_rdata.value) >> (sector * 8)
            assert actual & ((1 << 256) - 1) == req.expected, req
            assert int(self.c.arb_down_resp_rdata.value) == req.expected, req
            if port != "pf":
                assert int(getattr(obj, prefix + "resp_rdata").value) == req.expected, (
                    req
                )
            if port == "d" and not any(r.port == "d" for r in self.live.values()):
                # The private cache must still be waiting for its last fill.
                l1 = self.dut.cache_hierarchy.hart_cache.l1_cache
                assert l1.i_writeback_all.value and not l1.o_maint_busy.value
                assert (
                    not self.dut.o_up_req_ready.value
                    and not self.dut.o_fence_done.value
                )
                self.last_fill = True

    def _request(self) -> None:
        l2 = self.c.l2_cache
        fires = [
            (port, obj, prefix, high)
            for port, obj, prefix, back, high in self.clients
            if getattr(obj, prefix + "req_valid").value
            and getattr(obj, back + "req_ready").value
        ]
        assert len(fires) == int(l2.i_up_req_valid.value and l2.o_up_req_ready.value)
        if not fires:
            return
        port, obj, prefix, high = fires[0]
        addr = int(getattr(obj, prefix + "req_addr").value)
        ident = int(getattr(obj, prefix + "req_id").value)
        key = high | ident
        assert key == int(l2.i_up_req_id.value) and key not in self.live
        assert int(l2.i_up_req_addr.value) == addr - addr % self.size
        assert bool(l2.i_up_req_maintenance.value) == (
            port == "d" and bool(self.c.i_l1d_down_req_maintenance.value)
        )
        if port == "pf":
            self.prefetched.append(addr)
        write = port in ("dma", "d") and bool(getattr(obj, prefix + "req_write").value)
        assert bool(l2.i_up_req_write.value) == write
        if write:
            value, mask = self.writes.pop(addr)
            assert int(getattr(obj, prefix + "req_wdata").value) == value
            assert int(getattr(obj, prefix + "req_wstrb").value) == mask
            assert int(l2.i_up_req_wstrb.value) == mask << (addr % self.size)
            data = int(l2.i_up_req_wdata.value) >> (8 * (addr % self.size))
            assert data & ((1 << 256) - 1) == value
            self.model.write_line(addr, value, mask)
            if port == "d":
                assert self.last_fill and l2.i_up_req_maintenance.value
                self.maintenance += 1
        self.live[key] = Request(
            port, ident, addr, None if write else self.model.read_line(addr)
        )

    async def run(self) -> None:
        """Track reordered lower IDs independently from client IDs."""
        d = self.dut
        while True:
            await RisingEdge(d.i_clk)
            self._reply()
            self._request()
            if d.stack_down_resp_valid.value:
                ident = int(d.stack_down_resp_id.value)
                self.reorders += int(ident != next(iter(self.memory)))
                addr = self.memory.pop(ident)
                self.returns.append(addr)
                assert int(d.stack_down_resp_rdata.value) == self.initial[addr], hex(
                    addr
                )
            if d.stack_down_req_valid.value and d.stack_down_req_ready.value:
                ident = int(d.stack_down_req_id.value)
                addr = int(d.stack_down_req_addr.value)
                assert not d.stack_down_req_write.value and ident not in self.memory
                assert addr in self.initial and addr not in self.returns
                self.memory[ident] = addr


@cocotb.test()
@drained
async def test_cluster_prefetch_reorder(dut: Any) -> None:
    """Overlap all five clients, then fence while the cold response IDs reorder."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    width = l2_line_bytes(dut)
    base = BASE_ADDR + 0x10000
    upper = width - LINE_BYTES
    model = _seed(dut, base, 16 * width)
    dirty = base + 14 * width + upper
    target = base + 6 * width + upper
    old = model.read_line(dirty)
    await _cpu_write(dut, model, dirty, _pattern(31), 0x00FF_0000)
    await _check_read(dut, model, dirty)
    dirty_data = model.read_line(dirty)
    assert dirty_data != old
    model.write_line(dirty, old, FULL)  # L2 sees the old version until writeback.
    value, mask = _pattern(72), 0x501B_2091
    ledger = ClusterLedger(
        dut, model, {dirty: (dirty_data, FULL), target: (value, mask)}
    )
    ledger.initial = {
        addr: sum(
            model.read_line(addr + i) << (8 * i) for i in range(0, width, LINE_BYTES)
        )
        for addr in range(base, base + 8 * width, width)
    }
    dut.i_down_hold.value = 1
    reads = [
        ("up", 1, base),
        ("up", 2, base + width + upper),
        ("iup", 1, base + 4 * width + upper),
        ("dma", 1, base + 5 * width),
        ("wup", 1, base + 7 * width + upper),
    ]
    cols = {port: _Collector(dut, port) for port in ("up", "iup", "wup", "dma")}
    for port, ident, addr in reads:
        await _fire(dut, port, write=False, req_id=ident, addr=addr)
    await _fire(dut, "dma", write=True, req_id=2, addr=target, wdata=value, wstrb=mask)
    await _until(
        dut,
        lambda: (
            {r.port for r in ledger.live.values()} == {"pf", "d", "i", "dma", "walk"}
            and len(ledger.prefetched) == 2
        ),
        "missing concurrent prefetch, DMA or hart requests",
    )
    assert ledger.prefetched == [base + 2 * width, base + 3 * width]
    fence = cocotb.start_soon(_fence_sync(dut))
    await _until(
        dut,
        lambda: bool(dut.cache_hierarchy.hart_cache.l1_cache.i_writeback_all.value),
        "writeback-all never started",
    )
    dut.i_down_hold.value = 0
    for port, ident, addr in reads:
        assert (await cols[port].wait_for(ident))[1] == model.read_line(addr)
    await cols["dma"].wait_for(2)
    await fence
    for col in cols.values():
        col.stop()
    await _until(
        dut, lambda: not ledger.live and not ledger.memory, "undrained cluster"
    )
    assert ledger.last_fill and ledger.maintenance == 1 and not ledger.writes
    assert sorted(ledger.returns) == sorted(ledger.initial)
    assert ledger.reorders, "all downstream IDs returned in request order"
    ledger.task.cancel()
    dut._log.info(
        "L2 width %d, %d reordered fills, returns %s",
        width,
        ledger.reorders,
        ledger.returns,
    )
    # Consume both prefetched lines and check the untouched sibling of the
    # partial DMA update as well as the published dirty bytes.
    for addr in [*ledger.prefetched, target, target - upper, dirty]:
        assert await _port_transaction(
            dut, "iup", write=False, addr=addr
        ) == model.read_line(addr)
    lq.stop()


@cocotb.test()
@drained
async def test_maintenance_last_fill(dut: Any) -> None:
    """Keep a fence writeback behind an I-side fill of the same L2 line."""
    await _setup(dut)
    width = l2_line_bytes(dut)
    base = BASE_ADDR + 0x20000
    addr = base + width - LINE_BYTES
    model = _seed(dut, base, width)
    stale = model.read_line(base)
    await _cpu_write(dut, model, addr, _pattern(40), 0xFF00)
    await _check_read(dut, model, addr)
    await evict_l2(dut, addr)
    assert l1d_tag_state(dut, addr) == (True, True)
    dut.i_down_hold.value = 1
    col = _Collector(dut, "iup")
    await _fire(dut, "iup", write=False, addr=base, req_id=3)
    await _until(
        dut, lambda: bool(dut.stack_down_req_valid.value), "missing I-side fill"
    )
    assert int(dut.stack_down_req_addr.value) == base
    rid = int(dut.stack_down_req_id.value)
    fence = cocotb.start_soon(_fence_sync(dut))
    l2 = dut.cache_hierarchy.cluster_cache.l2_cache
    await _until(
        dut,
        lambda: bool(l2.t_maint_q.value and l2.stall_conflict.value),
        "maintenance did not collide with the outstanding fill",
    )
    maintenance_id = int(l2.t_id_q.value)
    dut.i_down_hold.value = 0
    fired = False
    for _ in range(512):
        await RisingEdge(dut.i_clk)
        # Conflict pulses on lookup decisions. T must also retain this
        # exact operation throughout the tag retry cycles between pulses.
        assert l2.t_valid_q.value and l2.t_maint_q.value and l2.t_write_q.value
        assert (int(l2.t_addr_q.value), int(l2.t_id_q.value)) == (base, maintenance_id)
        assert not l2.t_done.value and not dut.o_fence_done.value
        if l2.decide.value:
            assert l2.stall_conflict.value
        if dut.stack_down_req_valid.value and dut.stack_down_req_ready.value:
            assert not fired and int(dut.stack_down_req_id.value) == rid
            fired = True
        if dut.stack_down_resp_valid.value:
            assert fired and int(dut.stack_down_resp_id.value) == rid
            break
    else:
        raise AssertionError("last fill failed to return while maintenance waited")
    assert (await col.wait_for(3))[1] == stale
    col.stop()
    await fence
    assert l1d_tag_state(dut, addr) == (True, False)
    for offset in range(0, width, LINE_BYTES):
        line = base + offset
        assert await _port_transaction(
            dut, "iup", write=False, addr=line
        ) == model.read_line(line)


@cocotb.test()
@drained
async def test_hart_dirty_eviction(dut: Any) -> None:
    """Swap victim and resident probe targets under simultaneous walker/DMA demand."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    h = dut.cache_hierarchy.hart_cache
    c = dut.cache_hierarchy.cluster_cache
    probe_base = 1 << int(dut.UP_ID_BITS.value)
    walker = probe_base + int(dut.NUM_DMA_LOCK.value)
    stride = cache_geometry(dut).l1d_way_bytes
    assert int(dut.L1D_WAYS.value) == 1
    for trial in range(2):
        victim = BASE_ADDR + 0x30000 + trial * 0x2000
        resident = victim + 0x100
        alias = victim + stride
        model = _seed(dut, victim, stride + 64)
        for n, addr in enumerate((victim, resident)):
            await _cpu_write(
                dut, model, addr, _pattern(132 + n + 2 * trial), 0xFF << (8 * n)
            )
            await _check_read(dut, model, addr)
            assert l1d_tag_state(dut, addr) == (True, True)
        walk, dma = (victim, resident) if not trial else (resident, victim)
        expected = {walker: (walk, 6), probe_base: (dma, 1)}
        clients = {port: _Collector(dut, port) for port in ("up", "wup", "dma")}
        await _fire(dut, "up", write=False, addr=alias, req_id=3)
        await _until(dut, lambda: bool(h.l1_cache.wb_valid.value), "no dirty victim")
        # Both sequencers have a read ready on the same edge. Capture must
        # prioritize the walker even when the victim belongs to DMA.
        tasks = [
            cocotb.start_soon(_fire(dut, port, write=False, addr=addr, req_id=tag))
            for port, (addr, tag) in zip(("wup", "dma"), expected.values(), strict=True)
        ]
        captured: list[int] = []
        injected: list[int] = []
        pending_wb: dict[int, int] = {}
        visible: set[int] = set()
        acked: set[int] = set()
        released: set[int] = set()
        due = None
        collided = False
        for _ in range(1024):
            await RisingEdge(dut.i_clk)
            if h.walk_probe_req_valid.value and h.i_dma_probe_req_valid.value:
                assert h.l1_cache.wb_valid.value
                assert (
                    h.walk_probe_req_ready.value and not h.o_dma_probe_req_ready.value
                )
                collided = True
            if h.walk_probe_req_valid.value and h.walk_probe_req_ready.value:
                captured.append(int(h.walk_probe_req_id.value))
            if h.i_dma_probe_req_valid.value and h.o_dma_probe_req_ready.value:
                captured.append(int(h.i_dma_probe_req_id.value))
            if h.l1d_up_req_valid.value and h.l1d_up_req_ready.value:
                tag = int(h.l1d_up_req_id.value)
                assert tag == captured[len(injected)]
                assert int(h.l1d_up_req_addr.value) == expected[tag][0]
                assert not h.l1d_up_req_write.value and not h.pinj_inval_q.value
                injected.append(tag)
            if (
                c.i_l1d_down_req_valid.value
                and c.o_l1d_down_req_ready.value
                and c.i_l1d_down_req_write.value
            ):
                addr = int(c.i_l1d_down_req_addr.value)
                assert addr == (resident if pending_wb or visible else victim)
                assert addr not in visible and addr not in pending_wb.values()
                assert int(c.i_l1d_down_req_wstrb.value) == FULL
                assert int(c.i_l1d_down_req_wdata.value) == model.read_line(addr)
                wb = int(c.i_l1d_down_req_id.value)
                assert wb not in pending_wb
                pending_wb[wb] = addr
            if c.o_l1d_down_resp_valid.value:
                rid = int(c.o_l1d_down_resp_id.value)
                if rid in pending_wb:
                    assert not c.o_l1d_down_resp_error.value
                    visible.add(pending_wb.pop(rid))
            if h.probe_ack_valid.value:
                tag = int(h.l1d_up_resp_id.value)
                assert tag in injected and tag not in acked
                assert expected[tag][0] in visible, (
                    "probe escaped before writeback response"
                )
                assert bool(h.walk_probe_ack_valid.value) == (tag == walker)
                assert bool(h.o_dma_probe_ack_valid.value) == (tag == probe_base)
                acked.add(tag)
            assert bool(h.probe_release_valid.value) == (due is not None)
            if due is not None:
                assert int(h.probe_release_id.value) == due and due not in released
                released.add(due)
                due = None
            for tag, obj in ((walker, h.walk_sequencer), (probe_base, c.dma_sequencer)):
                if obj.o_down_req_valid.value and obj.i_down_req_ready.value:
                    assert tag in acked and due is None and tag not in released
                    assert (
                        int(obj.o_down_req_addr.value),
                        int(obj.o_down_req_id.value),
                    ) == expected[tag]
                    due = tag
            if all(col.pending for col in clients.values()):
                break
        else:
            raise AssertionError(
                (captured, injected, pending_wb, visible, acked, released)
            )
        for task in tasks:
            await task
        assert collided and captured == injected == [walker, probe_base]
        assert visible == {victim, resident} and not pending_wb
        assert acked == released == set(expected)
        for port, addr, ident in (("wup", walk, 6), ("dma", dma, 1), ("up", alias, 3)):
            assert (await clients[port].wait_for(ident))[1] == model.read_line(addr)
            clients[port].stop()
        assert not l1d_tag_state(dut, victim)[0]
        assert l1d_tag_state(dut, resident) == (True, False)
    lq.stop()


@cocotb.test()
@drained
async def test_dma_line_hold(dut: Any) -> None:
    """A different line admits while a matching atomic prevents a second admit."""
    await _setup(dut)
    lq = LoadQueueStub(dut, inval_delay=24)
    a = BASE_ADDR + 0x40000
    b = a + 32
    control = a + 64
    model = _seed(dut, a, 128)
    await _cpu_write(dut, model, a, _pattern(41), 0xFF00_FF00)
    await _check_read(dut, model, a)
    lq.copies = {a + 8, control}
    lq.observed = {3: a + 16, 6: control}
    lq.reservation = a + 24
    assert lq.begin_atomic(a + 8)
    dma = _Collector(dut, "dma")
    for ident, addr in enumerate((b, a)):
        data = _pattern(51 + ident)
        mask = 0xF03C_C303
        model.write_line(addr, data, mask)
        await _fire(
            dut, "dma", write=True, req_id=ident, addr=addr, wdata=data, wstrb=mask
        )
    await dma.wait_for(0)
    assert lq.admits == [(0, b)] and lq.releases == [0]
    assert lq.reservation == a + 24 and not lq.replay
    assert dut.o_coh_admit_valid.value and int(dut.o_coh_admit_addr.value) == a
    assert not dut.i_coh_admit_ready.value
    lq.end_atomic(a + 8)
    await _until(dut, lambda: 1 in lq.open_slots, "no admission after atomic drain")
    assert lq.open_slots[1] == a
    assert lq.begin_atomic(control)
    lq.end_atomic(control)

    def check_invalidation() -> None:
        assert lq.replay == {3} and lq.reservation is None
        assert lq.copies == {control}

    stalled = 0
    for _ in range(1024):
        if 1 in lq.releases:
            break
        assert not lq.begin_atomic(a + 16), "matching atomic entered an admitted line"
        if dut.o_coh_inval_valid.value and not dut.i_coh_inval_done.value:
            stalled += 1
            assert not lq.history[1].ordered
        if lq.history[1].ordered:
            check_invalidation()
        await FallingEdge(dut.i_clk)
    assert stalled >= 24 and lq.releases == [0, 1]
    assert lq.begin_atomic(a + 16)
    lq.end_atomic(a + 16)
    await dma.wait_for(1)
    dma.stop()
    check_invalidation()
    for addr in (a, b, control):
        await _check_read(dut, model, addr)
    lq.stop()
