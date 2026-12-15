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

"""Unit tests for nic_dma_front (hw/rtl/peripherals/nic/nic_dma_front.sv).

A Python model of the coherent DMA port: it may refuse a request whose
line it "holds locked", answers after a random latency and out of order,
and echoes a function of the address as read data. Every request an engine
hands the front-end must get exactly one response, steered back to that
engine with the request's kind and tag.
"""

import random
from collections.abc import Callable
from itertools import pairwise
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import FallingEdge, RisingEdge, Timer

BASE = 0x8000_0000
LINE = 32


def _rdata(addr: int) -> int:
    return (addr * 0x9E3779B1) & ((1 << 256) - 1)


class _PortModel:
    """The DMA port slave: locks, latency, out-of-order responses."""

    def __init__(
        self,
        dut: Any,
        latency: tuple[int, int] = (2, 12),
        reorder: bool = True,
        seed: int = 0,
        ready: Callable[[int], bool] = lambda _: True,
    ) -> None:
        self._dut = dut
        self.locked: set[int] = set()
        self.latency = latency
        self.reorder = reorder
        self.ready = ready
        self.rng = random.Random(seed)
        self.accepted: list[dict[str, int]] = []
        self.errors: set[int] = set()
        self.hold = False  # withhold every response
        self._pending: list[list[int]] = []  # [cycles_left, id, addr]
        self.cycle = 0
        self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        dut = self._dut
        dut.i_dma_req_ready.value = 0
        dut.i_dma_resp_valid.value = 0
        while True:
            await FallingEdge(dut.i_clk)
            self.cycle += 1
            # Responses.
            dut.i_dma_resp_error.value = 0
            dut.i_dma_resp_valid.value = 0
            if not self.hold:
                ready_ones = [p for p in self._pending if p[0] <= 0]
                if ready_ones:
                    p = self.rng.choice(ready_ones) if self.reorder else ready_ones[0]
                    self._pending.remove(p)
                    dut.i_dma_resp_valid.value = 1
                    dut.i_dma_resp_id.value = p[1]
                    dut.i_dma_resp_rdata.value = _rdata(p[2])
                    dut.i_dma_resp_error.value = int(p[2] in self.errors)
            for p in self._pending:
                p[0] -= 1
            # Requests: decide ready on the presented request once the bench's
            # falling-edge writes (i_stop) have settled.
            await Timer(1, unit="ps")
            if int(dut.o_dma_req_valid.value) == 1:
                addr = int(dut.o_dma_req_addr.value)
                if addr // LINE in self.locked or not self.ready(self.cycle):
                    dut.i_dma_req_ready.value = 0
                    continue
                dut.i_dma_req_ready.value = 1
                req = {
                    "id": int(dut.o_dma_req_id.value),
                    "write": int(dut.o_dma_req_write.value),
                    "addr": addr,
                    "wstrb": int(dut.o_dma_req_wstrb.value),
                    "cycle": self.cycle,
                }
                self.accepted.append(req)
                self._pending.append([self.rng.randint(*self.latency), req["id"], addr])
            else:
                dut.i_dma_req_ready.value = 0
            # ready was set for this cycle's request; it fires at the next rising edge.
            # (The request register is stable until the fire.)

    def stop(self) -> None:
        self._task.cancel()


class _ReqBus:
    """Shadow of the packed per-side request inputs.

    Both engines write their own side here and push the whole vectors, so
    concurrent drivers never read a stale packed value back from the simulator.
    """

    def __init__(self, dut: Any) -> None:
        self.dut = dut
        self.valid = [0, 0]
        self.write = [0, 0]
        self.addr = [0, 0]
        self.kind = [0, 0]
        self.tag = [0, 0]

    def push(self) -> None:
        d = self.dut
        d.i_req_valid.value = self.valid[0] | (self.valid[1] << 1)
        d.i_req_write.value = self.write[0] | (self.write[1] << 1)
        d.i_req_addr.value = self.addr[0] | (self.addr[1] << 32)
        d.i_req_kind.value = self.kind[0] | (self.kind[1] << 2)
        d.i_req_tag.value = self.tag[0] | (self.tag[1] << 4)


class _Engine:
    """Drives one engine port and collects its responses."""

    def __init__(self, dut: Any, side: int, bus: _ReqBus) -> None:
        self.dut = dut
        self.side = side
        self.bus = bus
        self.responses: list[dict[str, int]] = []
        self._task = cocotb.start_soon(self._collect())

    async def _collect(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_clk)
            if int(dut.o_resp_valid.value) >> self.side & 1:
                self.responses.append(
                    {
                        "kind": (int(dut.o_resp_kind.value) >> (2 * self.side)) & 3,
                        "tag": (int(dut.o_resp_tag.value) >> (4 * self.side)) & 0xF,
                        "error": (int(dut.o_resp_error.value) >> self.side) & 1,
                        "rdata": int(dut.o_resp_rdata.value),
                    }
                )

    async def request(
        self, addr: int, kind: int, tag: int, write: bool = False, limit: int = 4000
    ) -> int:
        """Present one request until accepted; return the cycles it waited."""
        dut = self.dut
        s = self.side
        bus = self.bus
        for n in range(limit):
            await FallingEdge(dut.i_clk)
            bus.valid[s] = 1
            bus.write[s] = 1 if write else 0
            bus.addr[s] = addr
            bus.kind[s] = kind
            bus.tag[s] = tag
            bus.push()
            await Timer(2, unit="ps")
            if (int(dut.o_req_ready.value) >> s) & 1:
                await RisingEdge(dut.i_clk)
                await Timer(1, unit="ps")
                bus.valid[s] = 0
                bus.push()
                return n
        raise AssertionError(f"side {s}: request never accepted")

    def stop(self) -> None:
        self._task.cancel()


async def _setup(dut: Any) -> None:
    Clock(dut.i_clk, 10, unit="ns").start()
    for sig in (
        dut.i_stop,
        dut.i_req_valid,
        dut.i_req_write,
        dut.i_req_addr,
        dut.i_req_wdata,
        dut.i_req_wstrb,
        dut.i_req_kind,
        dut.i_req_tag,
        dut.i_dma_req_ready,
        dut.i_dma_resp_valid,
        dut.i_dma_resp_error,
        dut.i_dma_resp_id,
        dut.i_dma_resp_rdata,
    ):
        sig.value = 0
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)


async def _idle(dut: Any, limit: int = 2000) -> None:
    for _ in range(limit):
        await FallingEdge(dut.i_clk)
        if int(dut.o_idle.value) == 1:
            return
    raise AssertionError("front-end never idle")


@cocotb.test()
async def test_clocked_reset_at_time_zero(dut: Any) -> None:
    """A driven clocked reset arms the checker even at time zero."""
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = Immediate(0)
    dut.i_rst.value = Immediate(1)
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    assert int(dut.reset_seen_q.value) == 1
    dut.i_rst.value = 0
    dut.i_clk.value = 0
    await Timer(1, unit="ns")
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    assert int(dut.reset_seen_q.value) == 1


@cocotb.test()
async def test_steering_and_data(dut: Any) -> None:
    """Route mixed RX/TX responses with the correct kind, tag, and data."""
    await _setup(dut)
    port = _PortModel(dut, seed=1)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    rng = random.Random(2)
    plan = []
    for i in range(60):
        side = rng.randrange(2)
        addr = BASE + 0x100 * i
        kind = rng.randrange(4)
        tag = rng.randrange(16)
        plan.append((side, addr, kind, tag))

    async def drive(engine: _Engine, items: list[tuple[int, int, int]]) -> None:
        for addr, kind, tag in items:
            await engine.request(addr, kind, tag, write=(kind == 0))

    a = cocotb.start_soon(drive(rx, [(p[1], p[2], p[3]) for p in plan if p[0] == 0]))
    b = cocotb.start_soon(drive(tx, [(p[1], p[2], p[3]) for p in plan if p[0] == 1]))
    await a
    await b
    await _idle(dut)
    for side, engine in ((0, rx), (1, tx)):
        expected = [(p[2], p[3], _rdata(p[1])) for p in plan if p[0] == side]
        got = [(r["kind"], r["tag"], r["rdata"]) for r in engine.responses]
        assert sorted(got) == sorted(expected), f"side {side}: responses differ"
        assert all(r["error"] == 0 for r in engine.responses)
    assert len(port.accepted) == 60
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
@cocotb.parametrize(stalls=[1, 2])
async def test_identical_reads_keep_engine_tags(dut: Any, stalls: int) -> None:
    """An identical RX/TX read pair keeps both tags through OKAY and error."""
    await _setup(dut)
    addr, kind = BASE + 0x420, 2
    bus = _ReqBus(dut)
    bus.addr = [addr, addr]
    bus.kind = [kind, kind]
    bus.tag = [5, 12]
    bus.valid = [1, 1]
    bus.push()
    await RisingEdge(dut.i_clk)
    assert int(dut.o_req_ready.value) == 3
    await FallingEdge(dut.i_clk)
    bus.valid = [0, 0]
    bus.push()
    # RX has initial priority. Each refusal hands the next turn to its peer.
    for _ in range(stalls):
        await RisingEdge(dut.i_clk)
        assert int(dut.o_req_ready.value) == 0
        assert int(dut.o_dma_req_valid.value) and not int(dut.o_resp_valid.value)
    await FallingEdge(dut.i_clk)
    dut.i_dma_req_ready.value = 1
    owners = (stalls % 2, 1 - stalls % 2)
    ids = []
    for owner in owners:
        await RisingEdge(dut.i_clk)
        assert int(dut.o_dma_req_valid.value) and not int(dut.o_resp_valid.value)
        assert int(dut.o_dma_req_write.value) == 0
        assert int(dut.o_dma_req_addr.value) == addr
        assert int(dut.o_dma_req_kind.value) == kind
        ids.append(int(dut.o_dma_req_id.value))
        await FallingEdge(dut.i_clk)
        # Only the engine whose request left its register becomes ready.
        assert int(dut.o_req_ready.value) == (1 << owner if len(ids) == 1 else 3)
    assert ids[0] != ids[1]
    # The response data bus is shared. Only the valid owner consumes it.
    payload = int.from_bytes(bytes(range(LINE)), "little")
    for error, owner in enumerate(owners):
        dut.i_dma_resp_valid.value = 1
        dut.i_dma_resp_id.value = ids[error]
        dut.i_dma_resp_error.value = error
        dut.i_dma_resp_rdata.value = 0 if error else payload
        await RisingEdge(dut.i_clk)
        assert not int(dut.o_idle.value) and not int(dut.o_dma_req_valid.value)
        assert int(dut.o_resp_valid.value) == 1 << owner
        assert int(dut.o_resp_tag.value) >> (4 * owner) & 15 == bus.tag[owner]
        assert int(dut.o_resp_kind.value) >> (2 * owner) & 3 == kind
        assert int(dut.o_resp_error.value) == error << owner
        if not error:
            assert int(dut.o_resp_rdata.value) == payload
        await FallingEdge(dut.i_clk)
    dut.i_dma_resp_valid.value = 0
    # Idle means all fabric entries have been freed. Both engines can issue again.
    for _ in range(3):
        await RisingEdge(dut.i_clk)
        assert int(dut.o_idle.value) and int(dut.o_req_ready.value) == 3
        assert not int(dut.o_resp_valid.value) and not int(dut.o_dma_req_valid.value)
    dut._log.info("Read IDs %s returned OKAY/error to engines %s", ids, owners)


@cocotb.test()
async def test_side_cap_leaves_an_entry(dut: Any) -> None:
    """With responses withheld, RX holds three entries and TX still gets the fourth."""
    await _setup(dut)
    port = _PortModel(dut, seed=3)
    port.hold = True
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    for i in range(3):
        await rx.request(BASE + 0x40 * i, 0, i, write=True)
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    assert (int(dut.o_req_ready.value) & 1) == 0, "RX accepted beyond its cap"
    n = await tx.request(BASE + 0x1000, 3, 7)
    assert n < 10, "TX could not get the remaining entry"
    for _ in range(4):
        await FallingEdge(dut.i_clk)
    assert len(port.accepted) == 4
    port.hold = False
    await _idle(dut)
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_tx_served_within_bound_under_rx_stream(dut: Any) -> None:
    """TX fires within STARVATION_LIMIT RX grants against a port ready every other cycle.

    Such a port locks onto the RX stream (RX has priority whenever both are
    presented, and each side presents every other cycle), so only the grant
    bound serves TX.
    """
    await _setup(dut)
    port = _PortModel(
        dut, latency=(1, 3), reorder=False, seed=4, ready=lambda cycle: cycle % 2 == 0
    )
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    stop = [False]

    async def rx_stream() -> None:
        i = 0
        while not stop[0]:
            await rx.request(BASE + 0x40 * (i % 64), 0, i % 16, write=True)
            i += 1

    task = cocotb.start_soon(rx_stream())
    for _ in range(80):
        await FallingEdge(dut.i_clk)
    limit = int(dut.STARVATION_LIMIT.value)
    before = len(port.accepted)
    await tx.request(BASE + 0x8000, 3, 5)
    for _ in range(40 * limit):
        await FallingEdge(dut.i_clk)
        if any(r["addr"] == BASE + 0x8000 for r in port.accepted):
            break
    else:
        raise AssertionError("TX starved behind the RX stream")
    fired_at = next(
        i for i, r in enumerate(port.accepted) if r["addr"] == BASE + 0x8000
    )
    rx_grants = fired_at - before
    assert rx_grants <= limit + 2, f"TX fired behind {rx_grants} RX grants"
    stop[0] = True
    await task
    await _idle(dut)
    port.stop()
    rx.stop()
    tx.stop()


async def _check_service(
    dut: Any,
    waiting: str,
    ready_after_warmup: Callable[[int, int, bool], bool],
    max_gap: int,
    max_runs: int,
) -> None:
    """Keep the peer busy for 4,096 cycles and check the first grant and all replies."""
    await _setup(dut)
    window = 4096
    writes = waiting == "TX"
    # Port cycle 1 accepts both writes, or just the TX read. In the latter
    # case RX loads at cycle 2 as TX fires. Saturate TX age on writes first.
    start = 1 if writes else 2
    limit = int(dut.STARVATION_LIMIT.value)
    warmup = 2 * limit if writes else 2

    def ready(cycle: int) -> bool:
        if cycle > start + window:
            return True
        if cycle <= warmup:
            return cycle % 2 == 0
        gap = cycle - port.accepted[-1]["cycle"]
        peer_offer = int(dut.avail.value) == 3 and int(dut.sel.value) == peer.side
        return ready_after_warmup(cycle - warmup, gap, peer_offer)

    # The model counts down three intervening cycles, replying on the fourth.
    port = _PortModel(dut, latency=(3, 3), reorder=False, ready=ready)
    bus = _ReqBus(dut)
    victim = _Engine(dut, int(writes), bus)
    peer = _Engine(dut, 1 - victim.side, bus)
    if writes:
        dut.i_req_wstrb.value = (1 << 64) - 1

    async def stream() -> int:
        count = 0
        while port.cycle <= start + window:
            await peer.request(BASE, 0, count % 16, write=writes)
            count += 1
        return count

    traffic = cocotb.start_soon(stream())
    if not writes:
        await FallingEdge(dut.i_clk)
    kind = 2 if writes else 1  # TX status write or RX descriptor read
    await victim.request(BASE + LINE, kind, 7, write=writes)
    assert port.cycle == start
    count = await traffic
    await _idle(dut)
    port.stop()
    victim.stop()
    peer.stop()
    assert [(r["tag"], r["error"]) for r in peer.responses] == [
        (i % 16, 0) for i in range(count)
    ]
    assert [(r["kind"], r["tag"], r["error"]) for r in victim.responses] == [
        (kind, 7, 0)
    ]
    (grant,) = (r for r in port.accepted if r["addr"] == BASE + LINE)
    wait = grant["cycle"] - start
    cycles = [
        r["cycle"] for r in port.accepted if warmup <= r["cycle"] <= grant["cycle"]
    ]
    # Every ready cycle while the request is eligible must be a grant.
    # The final warmup grant gives the waiting request priority.
    opportunities = len(cycles) - 1
    bound = warmup - start + (max_runs * limit + 1) * max_gap
    dut._log.info(
        "%s gap=%d fired c%d bound=%d opportunities=%d peer replies=%d",
        waiting,
        max_gap,
        wait,
        bound,
        opportunities,
        count,
    )
    assert wait <= bound <= window, (waiting, max_gap, wait, bound)
    assert cycles[0] == warmup
    assert max(b - a for a, b in pairwise(cycles)) == max_gap
    assert opportunities <= max_runs * limit + 1


@cocotb.test()
@cocotb.parametrize(waiting=["TX", "RX"], period=[3, 5, 7, 11])
async def test_service_under_periodic_stalls(
    dut: Any, waiting: str, period: int
) -> None:
    """Check both engines with a ready opportunity every 3, 5, 7 or 11 cycles."""
    # At period 11 the first retry run reverses the phase of alternating offers.
    await _check_service(
        dut, waiting, lambda t, _gap, _peer: t % period == 0, period, 1
    )


@cocotb.test()
@cocotb.parametrize(waiting=["TX", "RX"])
async def test_service_on_31_cycle_schedule(dut: Any, waiting: str) -> None:
    """Eight ready pulses three cycles apart, then a ten-cycle gap, independent of offers."""

    def ready(elapsed: int, _gap: int, _peer: bool) -> bool:
        return (elapsed - 3) % 31 in range(0, 24, 3)

    await _check_service(dut, waiting, ready, max_gap=10, max_runs=2)


@cocotb.test()
@cocotb.parametrize(waiting=["TX", "RX"], max_gap=[8, 9, 10, 12, 16, 32, 48, 64])
async def test_service_against_adversary(dut: Any, waiting: str, max_gap: int) -> None:
    """Accept only contested peer offers after three cycles, or any offer at the deadline."""

    def ready(_elapsed: int, gap: int, peer_offer: bool) -> bool:
        return gap >= max_gap or (gap >= 3 and peer_offer)

    # Seven runs suffice to reach the 64-cycle cap from seven suppressed handoffs.
    await _check_service(dut, waiting, ready, max_gap, max_runs=7)


@cocotb.test()
async def test_refused_rx_does_not_block_tx(dut: Any) -> None:
    """RX presenting a locked line: TX's request to another line goes through."""
    await _setup(dut)
    port = _PortModel(dut, seed=5)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    locked = BASE + 0x2000
    port.locked.add(locked // LINE)
    rx_task = cocotb.start_soon(rx.request(locked, 0, 1, write=True, limit=400))
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    await tx.request(BASE + 0x3000, 3, 2, limit=40)
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    assert len([r for r in port.accepted if r["addr"] == BASE + 0x3000]) == 1, (
        "TX not served past the refused RX"
    )
    port.locked.clear()
    await rx_task
    await _idle(dut)
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_refused_tx_under_saturated_priority_does_not_block_rx(dut: Any) -> None:
    """A refused TX request with saturated priority does not block RX.

    TX's line is locked while its grant count saturates against a stream of
    RX grants. Even a run of consecutive TX retries must yield to RX.
    """
    await _setup(dut)
    port = _PortModel(dut, latency=(1, 3), reorder=False, seed=8)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    locked = BASE + 0x9000
    port.locked.add(locked // LINE)
    tx_task = cocotb.start_soon(tx.request(locked, 3, 1, limit=4000))
    stop = [False]

    async def rx_stream() -> None:
        i = 0
        while not stop[0]:
            await rx.request(BASE + 0x40 * (i % 64), 0, i % 16, write=True)
            i += 1

    task = cocotb.start_soon(rx_stream())
    limit = int(dut.STARVATION_LIMIT.value)
    # Let TX's grant count saturate, then watch RX keep flowing.
    for _ in range(4 * limit + 20):
        await FallingEdge(dut.i_clk)
    before = len(port.accepted)
    for _ in range(100):
        await FallingEdge(dut.i_clk)
    rx_grants = len(port.accepted) - before
    assert rx_grants >= 20, (
        f"RX blocked behind a refused TX request: {rx_grants} grants in 100 cycles"
    )
    # Keep the lock through repeated capped runs. RX needs one cycle to
    # reload, then TX can suppress at most HOLD_LIMIT handoffs before the
    # usual refused offer and the following RX grant.
    cap = int(dut.HOLD_LIMIT.value)
    last = port.accepted[-1]["cycle"]
    for _ in range(10 * cap):
        await FallingEdge(dut.i_clk)
        current = port.accepted[-1]["cycle"]
        assert current - last <= cap + 3
        assert port.cycle - current <= cap + 3
        last = current
    port.locked.clear()
    await tx_task
    stop[0] = True
    await task
    await _idle(dut)
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_aperture_refusal_is_local(dut: Any) -> None:
    """An address outside cached DDR yields an error response and no port request."""
    await _setup(dut)
    port = _PortModel(dut, seed=6)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    await rx.request(0x0001_0000, 2, 9)
    await tx.request(0xC000_0000, 3, 4)
    await rx.request(BASE + 0x100, 2, 1)
    await _idle(dut)
    assert len(port.accepted) == 1
    err = [r for r in rx.responses if r["error"]]
    assert len(err) == 1 and err[0]["kind"] == 2 and err[0]["tag"] == 9
    err_tx = [r for r in tx.responses if r["error"]]
    assert len(err_tx) == 1 and err_tx[0]["kind"] == 3 and err_tx[0]["tag"] == 4
    ok = [r for r in rx.responses if not r["error"]]
    assert len(ok) == 1 and ok[0]["rdata"] == _rdata(BASE + 0x100)
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_stop_withdraws_and_drains(dut: Any) -> None:
    """i_stop withdraws registered requests with an error; idle waits for the fired ones."""
    await _setup(dut)
    port = _PortModel(dut, latency=(20, 30), seed=7)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    await rx.request(BASE + 0x100, 0, 1, write=True)
    await tx.request(BASE + 0x200, 3, 2)
    # Lock the next line so the third request sits registered, unfired.
    port.locked.add((BASE + 0x300) // LINE)
    reg = cocotb.start_soon(rx.request(BASE + 0x300, 0, 3, write=True, limit=400))
    for _ in range(4):
        await FallingEdge(dut.i_clk)
    accepted_before = len(port.accepted)
    dut.i_stop.value = 1
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    assert int(dut.o_dma_req_valid.value) == 0, "a request presented under stop"
    port.locked.clear()
    await _idle(dut)
    assert len(port.accepted) == accepted_before, "a withdrawn request fired"
    # The withdrawn request is answered with an error, the fired ones normally.
    assert len(tx.responses) == 1 and tx.responses[0]["error"] == 0
    assert sorted((r["tag"], r["error"]) for r in rx.responses) == [(1, 0), (3, 1)]
    dut.i_stop.value = 0
    reg.cancel()
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_stop_registration_edge_fire_drains_once(dut: Any) -> None:
    """A request firing as stop is registered gets its real response exactly once."""
    await _setup(dut)
    bus = _ReqBus(dut)
    rx = _Engine(dut, 0, bus)
    await rx.request(BASE + 0x100, 2, 9)
    rx.stop()
    await FallingEdge(dut.i_clk)
    assert int(dut.o_dma_req_valid.value) == 1
    entry_id = int(dut.o_dma_req_id.value)
    # The drain takes effect with its registered level on this rising edge.
    # The request already presented before the edge may still fire there.
    dut.i_stop.value = 1
    dut.i_dma_req_ready.value = 1
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ps")
    assert int(dut.o_dma_req_valid.value) == 0
    await FallingEdge(dut.i_clk)
    dut.i_dma_req_ready.value = 0
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_idle.value) == 0, "the fired request was lost during stop"
        assert int(dut.o_resp_valid.value) == 0, "the fired request was withdrawn"
    dut.i_dma_resp_valid.value = 1
    dut.i_dma_resp_id.value = entry_id
    dut.i_dma_resp_rdata.value = _rdata(BASE + 0x100)
    await Timer(1, unit="ps")
    assert int(dut.o_resp_valid.value) == 1
    assert int(dut.o_resp_kind.value) & 3 == 2
    assert int(dut.o_resp_tag.value) & 15 == 9
    assert int(dut.o_resp_error.value) == 0
    assert int(dut.o_resp_rdata.value) == _rdata(BASE + 0x100)
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_dma_resp_valid.value = 0
    await _idle(dut)
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_resp_valid.value) == 0, "the request was answered twice"


@cocotb.test()
async def test_fabric_errors_reach_both_engines(dut: Any) -> None:
    """Preserve failed-response ownership and leave later transfers usable."""
    await _setup(dut)
    port = _PortModel(dut, seed=91)
    port.errors = {BASE + 0x100, BASE + 0x200}
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    await rx.request(BASE + 0x100, 2, 1)
    await tx.request(BASE + 0x200, 3, 2, write=True)
    await rx.request(BASE + 0x300, 1, 3)
    await _idle(dut)
    assert sorted((r["tag"], r["error"]) for r in rx.responses) == [(1, 1), (3, 0)]
    assert [(r["tag"], r["error"]) for r in tx.responses] == [(2, 1)]
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_same_line_stream_cannot_hold_a_request(dut: Any) -> None:
    """A stream of writes to a line cannot hold a read of it for long.

    RX writes the line back to back, each write answered after 8 to 12
    cycles, so one is always in flight. Once the read has waited HOLD_LIMIT
    cycles RX can load no more, its writes drain, and the read goes while RX
    still has writes to issue.
    """
    await _setup(dut)
    port = _PortModel(dut, latency=(8, 12), reorder=False, seed=11)
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    line = BASE + 0xC00
    hold_limit = int(dut.HOLD_LIMIT.value)

    async def stream() -> None:
        for k in range(4 * hold_limit):
            await rx.request(line, 0, k % 16, write=True)

    task = cocotb.start_soon(stream())
    for _ in range(20):
        await FallingEdge(dut.i_clk)
    assert any(r["write"] for r in port.accepted), "the stream never started"
    waited = await tx.request(line + 8, 1, 3)
    start = port.cycle
    for _ in range(hold_limit + 60):
        if any(not r["write"] for r in port.accepted):
            break
        await FallingEdge(dut.i_clk)
    reads = [r for r in port.accepted if not r["write"]]
    assert reads, (
        f"the read waited more than {hold_limit + 60} cycles (load wait {waited})"
    )
    assert reads[0]["cycle"] - start <= hold_limit + 40, reads[0]
    # RX still had writes to issue when the read went.
    assert len([r for r in port.accepted if r["write"]]) < 4 * hold_limit
    await task
    await _idle(dut)
    assert len(rx.responses) == 4 * hold_limit and len(tx.responses) == 1
    port.stop()
    rx.stop()
    tx.stop()


@cocotb.test()
async def test_same_line_waits_for_the_other_direction(dut: Any) -> None:
    """A read of a line with a write in flight waits for its response, and back."""
    await _setup(dut)
    port = _PortModel(dut, seed=9)
    port.hold = True
    bus = _ReqBus(dut)
    rx, tx = _Engine(dut, 0, bus), _Engine(dut, 1, bus)
    line = BASE + 0x400
    other = BASE + 0x800
    # Write then read of one line: the read must wait for the write.
    await rx.request(line, 0, 1, write=True)
    await tx.request(line + 8, 1, 2)
    # The other direction's traffic to other lines still flows.
    await rx.request(other, 0, 3, write=True)
    for _ in range(40):
        await FallingEdge(dut.i_clk)
    assert [r["addr"] for r in port.accepted] == [line, other], port.accepted
    port.hold = False
    await _idle(dut)
    assert [(r["addr"], r["write"]) for r in port.accepted] == [
        (line, 1),
        (other, 1),
        (line + 8, 0),
    ]
    # Read then write of one line: the write must wait for the read.
    port.hold = True
    start = len(port.accepted)
    await tx.request(other + 16, 1, 4)
    await rx.request(other + 4, 2, 5, write=True)
    for _ in range(40):
        await FallingEdge(dut.i_clk)
    assert [r["addr"] for r in port.accepted[start:]] == [other + 16]
    port.hold = False
    await _idle(dut)
    assert [(r["addr"], r["write"]) for r in port.accepted[start:]] == [
        (other + 16, 0),
        (other + 4, 1),
    ]
    assert len(rx.responses) == 3 and len(tx.responses) == 2
    port.stop()
    rx.stop()
    tx.stop()
