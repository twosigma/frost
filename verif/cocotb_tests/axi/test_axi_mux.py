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

"""Test axi_mux with three masters in front of an AXI4 slave memory.

Each master works in its own pages, so a byte reference per master checks
every read. The slave reorders responses across ids, the masters share id
values, and W data often comes late, so B and R must route by port and W
must follow the AW grants. Separate directed tests check progress with a
data-first receiver and probe READY between clock edges.
"""

import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge

from cocotb_tests.axi.axi_models import (
    FIXED,
    INCR,
    OKAY,
    PAGE_BYTES,
    WRAP,
    AxiMaster,
    AxiSlaveMemory,
    apply_write,
    beat_addresses,
    beat_lanes,
    check_ready_path,
)

PORTS = 3
CLOCK_PERIOD_NS = 10
TIMEOUT_CYCLES = 60_000


class _Bench:
    """Three masters, the mux, and a slave memory."""

    def __init__(self, dut: Any, seed: int, gap_bias: float, ready_bias: float) -> None:
        self.dut = dut
        self.rng = random.Random(seed)
        self.bus = len(dut.o_dn_wdata) // 8
        self.max_size = self.bus.bit_length() - 1
        self.ids = 1 << len(dut.i_up0_awid)
        self.mem: dict[int, int] = {}
        self.slave = AxiSlaveMemory(
            dut,
            dut.i_clk,
            "i_dn_",
            "o_dn_",
            self.bus,
            self.mem,
            self.rng,
            ready_bias=0.7,
        )
        self.masters = [
            AxiMaster(
                dut,
                dut.i_clk,
                f"i_up{p}_",
                f"o_up{p}_",
                self.bus,
                self.rng,
                ready_bias=ready_bias,
                gap_bias=gap_bias,
            )
            for p in range(PORTS)
        ]
        self.refs: list[dict[int, int]] = [{} for _ in range(PORTS)]

    def page(self, port: int, n: int) -> int:
        """Return a page that only `port` uses."""
        return 0x1000_0000 + (port * 16 + n) * PAGE_BYTES

    def random_burst(self, page: int) -> tuple[int, int, int, int]:
        """Return a legal (addr, len, size, burst) inside one page."""
        rng = self.rng
        size = rng.randint(0, self.max_size)
        nbytes = 1 << size
        burst = rng.choice((INCR, INCR, WRAP, FIXED))
        if burst == WRAP:
            return (
                page + rng.randrange(0, PAGE_BYTES, nbytes),
                rng.choice((1, 3, 7, 15)),
                size,
                WRAP,
            )
        if burst == FIXED:
            return (
                page + rng.randrange(0, PAGE_BYTES - nbytes + 1),
                rng.randint(0, 15),
                size,
                FIXED,
            )
        addr = page + rng.randrange(0, PAGE_BYTES)
        start = (addr - page) - (addr - page) % nbytes
        room = (PAGE_BYTES - start) // nbytes
        return addr, rng.randint(0, min(31, room - 1)), size, INCR

    def write(self, port: int, burst: tuple[int, int, int, int]) -> Any:
        """Queue a write on a port; its reference applies it in queue order."""
        addr, length, size, kind = burst
        beats = []
        for beat_addr in beat_addresses(addr, length, size, kind):
            mask = 0
            for lane in beat_lanes(beat_addr, size, self.bus):
                if self.rng.random() < 0.9:
                    mask |= 1 << lane
            beats.append((self.rng.getrandbits(8 * self.bus), mask))
        apply_write(self.refs[port], addr, length, size, kind, beats, self.bus)
        return self.masters[port].write(
            self.rng.randrange(self.ids), addr, length, size, kind, beats
        )

    def read(self, port: int, burst: tuple[int, int, int, int]) -> Any:
        """Queue a read on a port."""
        return self.masters[port].read(self.rng.randrange(self.ids), *burst)

    def check_read(self, port: int, txn: Any) -> None:
        """Compare a read's lanes with its port's reference."""
        assert len(txn.beats) == txn.length + 1
        for (data, resp), beat_addr in zip(
            txn.beats, beat_addresses(txn.addr, txn.length, txn.size, txn.burst)
        ):
            assert resp == OKAY
            word = beat_addr - beat_addr % self.bus
            for lane in beat_lanes(beat_addr, txn.size, self.bus):
                want = self.refs[port].get(word + lane, 0)
                got = (data >> (8 * lane)) & 0xFF
                assert got == want, (
                    f"port {port} byte {word + lane:#x}: got {got:#x} want {want:#x}"
                )

    def check_clean(self) -> None:
        """Fail on any protocol violation the models saw."""
        for port, master in enumerate(self.masters):
            assert not master.violations, (port, master.violations[:5])
        assert not self.slave.violations, self.slave.violations[:5]


async def _start(
    dut: Any, seed: int, gap_bias: float = 0.3, ready_bias: float = 0.8
) -> _Bench:
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    bench = _Bench(dut, seed, gap_bias, ready_bias)
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    return bench


async def _wait(dut: Any, txns: list[Any], limit: int = TIMEOUT_CYCLES) -> None:
    for _ in range(limit):
        if all(txn.done.is_set() for txn in txns):
            return
        await RisingEdge(dut.i_clk)
    raise AssertionError(
        f"{sum(not t.done.is_set() for t in txns)} transactions did not complete"
    )


async def _traffic(bench: _Bench, rounds: int, per_port: int) -> None:
    for _ in range(rounds):
        writes = [
            (
                port,
                bench.write(
                    port, bench.random_burst(bench.page(port, bench.rng.randrange(4)))
                ),
            )
            for port in range(PORTS)
            for _ in range(per_port)
        ]
        await _wait(bench.dut, [txn for _, txn in writes])
        assert all(txn.resp == OKAY for _, txn in writes)
        reads = [
            (
                port,
                bench.read(
                    port, bench.random_burst(bench.page(port, bench.rng.randrange(4)))
                ),
            )
            for port in range(PORTS)
            for _ in range(per_port)
        ]
        await _wait(bench.dut, [txn for _, txn in reads])
        for port, txn in reads:
            bench.check_read(port, txn)


async def _reset_directed(dut: Any) -> None:
    """Start with no write owner or background bus drivers."""
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = 0
    dut.i_rst.value = 1
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start(start_high=False)
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)  # Arm the registered READYs before probing.
    dut.i_up0_awsize.value = 3
    dut.i_up0_awburst.value = INCR
    dut.i_up0_wstrb.value = 0xFF
    dut.i_dn_wready.value = 1


class WriteDataWaitError(AssertionError):
    """The first W beat needed the receiver to stop waiting and accept AW."""


@cocotb.test()
async def axirev_l1_wvalid_before_awready(dut: Any) -> None:
    """AXIREV L1. A receiver can wait for write data before accepting AW."""
    await _reset_directed(dut)
    dut.i_up0_awvalid.value = 1
    dut.i_up0_awaddr.value = 0x1000
    dut.i_up0_wvalid.value = 1
    dut.i_up0_wlast.value = 1
    dut.i_up0_wdata.value = 0x12345678
    # WREADY stays high. Accept AW after the first W transfer. If neither
    # channel moves, release AWREADY as a control and check the same write.
    limit = 16
    aw_cycle = w_cycle = None
    for cycle in range(2 * limit):
        dut.i_dn_awready.value = int(w_cycle is not None or cycle >= limit)
        await RisingEdge(dut.i_clk)
        if cycle in (0, limit - 1, limit, limit + 1):
            dut._log.info(
                "cycle %d AW valid/ready=%s/%s W valid/ready=%s/%s",
                cycle,
                dut.o_dn_awvalid.value,
                dut.i_dn_awready.value,
                dut.o_dn_wvalid.value,
                dut.i_dn_wready.value,
            )
        if int(dut.o_dn_awvalid.value) and int(dut.i_dn_awready.value):
            assert aw_cycle is None and int(dut.o_dn_awaddr.value) == 0x1000
            aw_cycle = cycle
        if int(dut.o_dn_wvalid.value):
            assert w_cycle is None and int(dut.o_dn_wlast.value)
            assert int(dut.o_dn_wdata.value) == 0x12345678
            assert int(dut.o_dn_wstrb.value) == 0xFF
            w_cycle = cycle
        if aw_cycle is not None and w_cycle is not None:
            break
        if int(dut.o_up0_awready.value):
            dut.i_up0_awvalid.value = 0
        if int(dut.o_up0_wready.value):
            dut.i_up0_wvalid.value = 0
        await FallingEdge(dut.i_clk)
    assert aw_cycle is not None and w_cycle is not None, (
        "write failed even with AWREADY"
    )
    if w_cycle >= limit:
        assert aw_cycle == limit, "AW was missing when the receiver stopped waiting"
        raise WriteDataWaitError(
            f"no W for {limit} cycles until AWREADY was forced high, "
            f"AW accepted at {aw_cycle}, W at {w_cycle}"
        )
    assert (w_cycle, aw_cycle) == (0, 1)


@cocotb.test()
@cocotb.parametrize(
    (
        ("source", "ready"),
        (
            ("wvalid", "awready"),
            ("arvalid", "arready"),
            ("wvalid", "wready"),
            ("bid", "bready"),
            ("rid", "rready"),
        ),
    )
)
async def axirev_l2_mux_ready(dut: Any, source: str, ready: str) -> None:
    """AXIREV L2. Probe each mux channel for a same-interface READY path."""
    await _reset_directed(dut)
    dut.i_dn_awready.value = 1
    dut.i_dn_arready.value = 1
    if source in ("bid", "rid"):
        # While idle, switch the return ID from stalled port 0 to ready port 1.
        getattr(dut, f"i_up1_{ready}").value = 1
        await check_ready_path(
            getattr(dut, f"i_dn_{source}"),
            1 << len(dut.i_up0_awid),
            getattr(dut, f"o_dn_{ready}"),
        )
        return
    if ready == "awready":
        dut.i_up0_awvalid.value = 1
        dut.i_up0_wlast.value = 1
    elif ready == "wready":
        # Accept AW and the first beat of a two-beat write. The second beat
        # can arrive after a gap, with port 0 still owning W.
        dut.i_up0_awvalid.value = 1
        dut.i_up0_awlen.value = 1
        dut.i_up0_wvalid.value = 1
        for _ in range(16):
            await RisingEdge(dut.i_clk)
            if int(dut.o_up0_awready.value):
                dut.i_up0_awvalid.value = 0
            if int(dut.o_up0_wready.value):
                dut.i_up0_wvalid.value = 0
                await FallingEdge(dut.i_clk)
                break
        else:
            raise AssertionError("first W beat was never accepted")
        dut.i_up0_wlast.value = 1
    await check_ready_path(
        getattr(dut, f"i_up0_{source}"), 1, getattr(dut, f"o_up0_{ready}")
    )


@cocotb.test()
async def test_slave_w_before_aw(dut: Any) -> None:
    """The slave completes writes whose data is presented before the address."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    # Connect the models directly through harness inputs. This exercises
    # the slave model independently of any mux arbitration.
    bus = len(dut.i_up0_wdata) // 8
    mem: dict[int, int] = {}
    ref: dict[int, int] = {}
    slave = AxiSlaveMemory(
        dut,
        dut.i_clk,
        "i_dn_",
        "i_up0_",
        bus,
        mem,
        random.Random(14),
        ready_bias=1.0,
    )
    master = AxiMaster(
        dut,
        dut.i_clk,
        "i_up0_",
        "i_dn_",
        bus,
        random.Random(15),
        ready_bias=1.0,
        gap_bias=0.0,
    )
    for length in (0, 3):
        addr = 0x1000 + length * bus
        size = bus.bit_length() - 1
        beats = [(0x12345678 + n, (1 << bus) - 1) for n in range(length + 1)]
        txn = master.write(length, addr, length, size, INCR, beats)
        delayed_aw = master._aw_queue.popleft()
        await RisingEdge(dut.i_clk)
        await RisingEdge(dut.i_clk)
        assert int(dut.i_up0_wvalid.value)
        assert not int(dut.i_up0_awvalid.value)
        for _ in range(8):
            await RisingEdge(dut.i_clk)
        master._aw_queue.append(delayed_aw)
        await _wait(dut, [txn], limit=100)
        assert txn.resp == OKAY
        apply_write(ref, addr, length, size, INCR, beats, bus)
        assert mem == ref
    assert len(master.completions) == 2
    assert not master.violations, master.violations
    assert not slave.violations, slave.violations


@cocotb.test()
async def test_three_masters(dut: Any) -> None:
    """Concurrent bursts from three ports land and return to the right port."""
    bench = await _start(dut, seed=11)
    await _traffic(bench, rounds=3, per_port=20)
    bench.check_clean()


@cocotb.test()
async def test_late_write_data(dut: Any) -> None:
    """W data that trails its AW never takes the W channel out of AW order."""
    bench = await _start(dut, seed=12, gap_bias=0.8, ready_bias=0.5)
    await _traffic(bench, rounds=2, per_port=15)
    bench.check_clean()


@cocotb.test()
async def test_reset_edge_offers(dut: Any) -> None:
    """Reset drops a W owner and stalled AW/AR grants together."""
    await _reset_directed(dut)
    dut.i_dn_awready.value = 1
    dut.i_dn_wready.value = 0
    dut.i_up0_awvalid.value = 1
    dut.i_up0_wvalid.value = 1
    dut.i_up0_wlast.value = 1
    dut.i_up0_wdata.value = 0xAA
    await RisingEdge(dut.i_clk)
    assert int(dut.o_up0_awready.value) and int(dut.o_up0_wready.value)
    assert int(dut.o_dn_awvalid.value) and int(dut.o_dn_wvalid.value)
    await FallingEdge(dut.i_clk)
    dut.i_up0_awvalid.value = 0
    dut.i_up0_wvalid.value = 0
    dut.i_up0_wdata.value = 0
    dut.i_dn_awready.value = 0
    dut.i_up1_awvalid.value = 1
    dut.i_up1_wvalid.value = 1
    dut.i_up1_wlast.value = 1
    dut.i_up1_arvalid.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.o_up1_awready.value) and int(dut.o_up1_arready.value)
    assert int(dut.o_up1_wready.value)
    await FallingEdge(dut.i_clk)
    dut.i_up1_awvalid.value = 0
    dut.i_up1_wvalid.value = 0
    dut.i_up1_arvalid.value = 0
    dut.i_rst.value = 1
    dut.i_dn_awready.value = 1
    dut.i_dn_wready.value = 1
    dut.i_dn_arready.value = 1
    await RisingEdge(dut.i_clk)
    # Reset takes effect at the edge. The two stalled addresses and the
    # older port's stalled data must all still be on the wire.
    assert int(dut.o_dn_awvalid.value) and int(dut.o_dn_awid.value) == 8
    assert int(dut.o_dn_wvalid.value) and int(dut.o_dn_wdata.value) == 0xAA
    assert int(dut.o_dn_arvalid.value) and int(dut.o_dn_arid.value) == 8
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await RisingEdge(dut.i_clk)
    assert not int(dut.o_dn_awvalid.value)
    assert not int(dut.o_dn_wvalid.value)
    assert not int(dut.o_dn_arvalid.value)
    await FallingEdge(dut.i_clk)
    dut.i_up2_awvalid.value = 1
    dut.i_up2_wvalid.value = 1
    dut.i_up2_wlast.value = 1
    dut.i_up2_wdata.value = 0xCC
    dut.i_up2_arvalid.value = 1
    await RisingEdge(dut.i_clk)
    assert int(dut.o_up2_awready.value) and int(dut.o_up2_arready.value)
    assert int(dut.o_up2_wready.value)
    assert int(dut.o_dn_awvalid.value) and int(dut.o_dn_awid.value) == 16
    assert int(dut.o_dn_arvalid.value) and int(dut.o_dn_arid.value) == 16
    assert int(dut.o_dn_wvalid.value) and int(dut.o_dn_wdata.value) == 0xCC
    await FallingEdge(dut.i_clk)
    dut.i_up2_awvalid.value = 0
    dut.i_up2_arvalid.value = 0
    dut.i_up2_wvalid.value = 0
    await RisingEdge(dut.i_clk)
    assert not int(dut.o_dn_wvalid.value)


@cocotb.test()
async def test_reset_mid_traffic(dut: Any) -> None:
    """Reset abandons transfers in flight; new traffic afterwards completes."""
    bench = await _start(dut, seed=13)
    for port in range(PORTS):
        for _ in range(10):
            bench.write(port, bench.random_burst(bench.page(port, 0)))
    for _ in range(40):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    for master in bench.masters:
        master._task.cancel()
    bench.slave._task.cancel()
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    fresh = _Bench(dut, 14, 0.3, 0.8)
    await _traffic(fresh, rounds=1, per_port=10)
    fresh.check_clean()


@cocotb.test()
async def test_whole_burst_before_aw(dut: Any) -> None:
    """Finish W while AW stalls, then serve a competing port exactly once."""
    await _reset_directed(dut)
    dut.i_up0_awvalid.value = 1
    dut.i_up0_awaddr.value = 0x1000
    dut.i_up0_awlen.value = 2
    dut.i_up0_wvalid.value = 1
    dut.i_up1_awvalid.value = 1
    dut.i_up1_awaddr.value = 0x2000
    dut.i_up1_wvalid.value = 1
    dut.i_up1_wdata.value = 0xB0
    dut.i_up1_wlast.value = 1
    dut.i_up1_wstrb.value = 1
    for cycle in range(9):
        dut.i_dn_awready.value = int(cycle >= 6)
        dut.i_up0_wdata.value = 0xA0 + cycle
        dut.i_up0_wlast.value = int(cycle == 2)
        await RisingEdge(dut.i_clk)
        if cycle == 0:
            assert int(dut.o_up0_awready.value) and int(dut.o_up1_awready.value)
            assert int(dut.o_up1_wready.value)
        assert int(dut.o_dn_awvalid.value) == (cycle <= 7)
        if cycle <= 6:
            assert int(dut.o_dn_awaddr.value) == 0x1000
            assert int(dut.o_dn_awlen.value) == 2
        if cycle == 7:
            assert int(dut.o_dn_awaddr.value) == 0x2000
        assert int(dut.o_dn_wvalid.value) == (cycle <= 2 or cycle == 7)
        if cycle <= 2:
            assert int(dut.o_up0_wready.value)
            assert int(dut.o_dn_wdata.value) == 0xA0 + cycle
            assert int(dut.o_dn_wlast.value) == (cycle == 2)
        if cycle == 7:
            assert int(dut.o_dn_wdata.value) == 0xB0
            assert int(dut.o_dn_wlast.value)
        await FallingEdge(dut.i_clk)
        dut.i_up0_awvalid.value = 0
        dut.i_up1_awvalid.value = 0
        dut.i_up1_wvalid.value = 0
        if cycle == 2:
            dut.i_up0_wvalid.value = 0


@cocotb.test()
async def test_full_rate(dut: Any) -> None:
    """Bypass all five channels, one transfer each per cycle after startup."""
    await _reset_directed(dut)
    dut.i_dn_awready.value = 1
    dut.i_dn_arready.value = 1
    dut.i_up0_bready.value = 1
    dut.i_up0_rready.value = 1
    dut.i_up0_wlast.value = 1
    dut.i_dn_rlast.value = 1
    for cycle in range(17):
        dut.i_up0_awvalid.value = int(cycle < 16)
        dut.i_up0_arvalid.value = int(cycle < 16)
        dut.i_up0_wvalid.value = int(cycle < 16)
        dut.i_up0_awaddr.value = 8 * cycle
        dut.i_up0_araddr.value = 0x1000 + 8 * cycle
        dut.i_up0_wdata.value = 0xA0 + cycle
        dut.i_dn_bvalid.value = int(cycle > 0)
        dut.i_dn_rvalid.value = int(cycle > 0)
        dut.i_dn_rdata.value = 0xB0 + cycle
        await RisingEdge(dut.i_clk)
        for channel in ("aw", "ar", "w"):
            assert int(getattr(dut, f"o_up0_{channel}ready").value)
            assert int(getattr(dut, f"o_dn_{channel}valid").value) == (cycle < 16)
        for channel in ("b", "r"):
            assert int(getattr(dut, f"o_dn_{channel}ready").value)
            assert int(getattr(dut, f"o_up0_{channel}valid").value) == (cycle > 0)
        if cycle < 16:
            assert int(dut.o_dn_awaddr.value) == 8 * cycle
            assert int(dut.o_dn_araddr.value) == 0x1000 + 8 * cycle
            assert int(dut.o_dn_wdata.value) == 0xA0 + cycle
        if cycle:
            assert int(dut.o_up0_rdata.value) == 0xB0 + cycle
        await FallingEdge(dut.i_clk)
