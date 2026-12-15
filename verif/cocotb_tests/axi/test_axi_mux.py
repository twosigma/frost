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

from collections import deque
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.axi.streams import Streams
from cocotb_tests.axi.axi_models import (
    EXOKAY,
    FIXED,
    INCR,
    OKAY,
    PAGE_BYTES,
    SLVERR,
    WRAP,
    AxiMaster,
    AxiSlaveMemory,
    apply_write,
    beat_addresses,
    beat_lanes,
    bus_rng,
    check_ready_path,
)

PORTS = 3
CLOCK_PERIOD_NS = 10
TIMEOUT_CYCLES = 60_000


class _Bench:
    """Three masters, the mux, and a slave memory."""

    def __init__(self, dut: Any, seed: int, gap_bias: float, ready_bias: float) -> None:
        self.dut = dut
        streams = Streams(f"mux/{seed}", seed)
        self.rng = streams.rng("traffic")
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
            streams.rng("memory"),
            ready_bias=0.7,
            interleave=True,
        )
        self.masters = [
            AxiMaster(
                dut,
                dut.i_clk,
                f"i_up{p}_",
                f"o_up{p}_",
                self.bus,
                streams.rng(f"master/{p}"),
                ready_bias=ready_bias,
                gap_bias=gap_bias,
            )
            for p in range(PORTS)
        ]
        self.refs: list[dict[int, int]] = [{} for _ in range(PORTS)]

        self.grants: deque[int] = deque()
        self.requests: dict[tuple[str, int], tuple[int, ...]] = {}
        self.responses: dict[str, tuple[int, ...]] = {}
        self.monitor = cocotb.start_soon(self._monitor())

    async def _monitor(self) -> None:
        """Match each accepted input to its output, including fall-through beats."""

        def sample(port: str, name: str) -> int:
            return int(getattr(self.dut, f"{port}_{name}").value)

        addr_fields = (
            "id",
            "addr",
            "len",
            "size",
            "burst",
            "lock",
            "cache",
            "prot",
            "qos",
        )
        fields = {
            "aw": addr_fields,
            "ar": addr_fields,
            "w": ("data", "strb", "last"),
            "b": ("id", "resp"),
            "r": ("id", "resp", "data", "last"),
        }

        def payload(side: str, ch: str) -> tuple[int, ...]:
            return tuple(sample(side, ch + field) for field in fields[ch])

        stalled: dict[str, int] = {}
        armed: bool | None = None
        while True:
            await FallingEdge(self.dut.i_clk)
            await ReadOnly()
            if int(self.dut.i_rst.value):
                self.requests.clear()
                self.responses.clear()
                self.grants.clear()
                stalled.clear()
                armed = False
                continue

            # Each incoming channel can accept one beat independently. Record
            # all handshakes first so a beat can also come out on this edge.
            for ch in ("aw", "ar", "w"):
                for port in range(PORTS):
                    key = (ch, port)
                    ready = sample(f"o_up{port}", ch + "ready")
                    if armed is not None:
                        assert ready == (armed and key not in self.requests), key
                    if ready and sample(f"i_up{port}", ch + "valid"):
                        assert key not in self.requests, key
                        self.requests[key] = payload(f"i_up{port}", ch)

            for ch in ("aw", "ar"):
                if not sample("o_dn", ch + "valid"):
                    assert ch not in stalled, ch
                    continue
                tag, *rest = payload("o_dn", ch)
                port, ident = divmod(tag, self.ids)
                assert (ident, *rest) == self.requests[ch, port], (ch, port)
                if ch in stalled:
                    assert port == stalled[ch], ch
                elif ch == "aw":
                    # Reserve the burst on the first presentation. Its data
                    # can finish while this same AW is still stalled.
                    assert ("w", port) in self.requests, port
                    self.grants.extend([port] * (1 + sample("o_dn", "awlen")))
                if sample("i_dn", ch + "ready"):
                    del self.requests[ch, port]
                    stalled.pop(ch, None)
                else:
                    stalled[ch] = port

            owner = self.grants[0] if self.grants else None
            w_valid = sample("o_dn", "wvalid")
            assert w_valid == (owner is not None and ("w", owner) in self.requests)
            if w_valid:
                assert owner is not None
                assert payload("o_dn", "w") == self.requests["w", owner], owner
                if sample("i_dn", "wready"):
                    del self.requests["w", owner]
                    self.grants.popleft()

            for ch in ("b", "r"):
                ready = sample("o_dn", ch + "ready")
                if armed is not None:
                    assert ready == (armed and ch not in self.responses), ch
                if ready and sample("i_dn", ch + "valid"):
                    assert ch not in self.responses, ch
                    self.responses[ch] = payload("i_dn", ch)
                targets = [p for p in range(PORTS) if sample(f"o_up{p}", ch + "valid")]
                if ch not in self.responses:
                    assert not targets, (ch, targets)
                    continue
                tag, *rest = self.responses[ch]
                port, ident = divmod(tag, self.ids)
                assert targets == [port], (ch, targets, port)
                assert payload(f"o_up{port}", ch) == (ident, *rest), (ch, port)
                if sample(f"i_up{port}", ch + "ready"):
                    del self.responses[ch]
            armed = True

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
            self.rng.randrange(self.ids),
            addr,
            length,
            size,
            kind,
            beats,
            cache=(3, 7, 15)[port],
        )

    def read(self, port: int, burst: tuple[int, int, int, int]) -> Any:
        """Queue a read on a port."""
        return self.masters[port].read(
            self.rng.randrange(self.ids), *burst, cache=(3, 7, 15)[port]
        )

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

    def check_memory(self) -> None:
        """Compare the complete byte map, including bytes never read back."""
        union = {addr: value for ref in self.refs for addr, value in ref.items()}
        assert len(union) == sum(map(len, self.refs))
        assert self.mem == union

    def check_clean(self) -> None:
        """Fail on any protocol violation the models saw."""
        for port, master in enumerate(self.masters):
            master.trace.report()
            assert not master.violations, (port, master.violations[:5])
        assert not self.slave.violations, self.slave.violations[:5]

    async def drain(self) -> None:
        """Check that no extra transfers follow completion."""
        for _ in range(8):
            await RisingEdge(self.dut.i_clk)
            self.check_clean()
            assert not self.requests and not self.responses
            assert not self.grants and not self.slave.busy()
            assert not any(master.busy() for master in self.masters)
        self.check_memory()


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
        bench.check_memory()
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
        bench.check_memory()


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
async def test_wvalid_before_awready(dut: Any) -> None:
    """Check that a receiver can wait for write data before accepting AW."""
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
async def test_mux_ready_isolation(dut: Any, source: str, ready: str) -> None:
    """Probe each mux channel for a same-interface READY path."""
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
@cocotb.parametrize(early_w=[False, True])
async def test_slave_w_before_aw(dut: Any, early_w: bool) -> None:
    """Require held or accepted leading W, then simultaneous AW/W transfers."""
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
        Streams("mux/bypass", 14).rng("memory"),
        ready_bias=1.0,
        max_latency=1,
    )
    master = AxiMaster(
        dut,
        dut.i_clk,
        "i_up0_",
        "i_dn_",
        bus,
        Streams("mux/bypass", 15).rng("master"),
        ready_bias=1.0,
        gap_bias=0.0,
    )
    assert bus == 8
    slave.early_w = early_w
    for length in (0, 3):
        addr = 0x1000 + length * bus
        beats = [(0x12345678 + n, 255) for n in range(length + 1)]
        txn = master.write(length, addr, length, 3, INCR, beats)
        delayed_aw = master._aw_queue.popleft()
        before = len(slave.w_fires)
        for _ in range(10):
            await RisingEdge(dut.i_clk)
            assert not int(dut.i_up0_awvalid.value)
        assert len(slave.w_fires) - before == (length + 1 if early_w else 0)
        if not early_w:
            assert int(dut.i_up0_wvalid.value)
        master._aw_queue.append(delayed_aw)
        await _wait(dut, [txn], limit=100)
        assert txn.resp == OKAY
        assert (slave.w_fires[-1][0] < slave.aw_cycles[-1]) == early_w
        # Fixed little-endian fixture, independent of the burst helpers.
        for n in range(length + 1):
            for lane, value in enumerate((0x78 + n, 0x56, 0x34, 0x12, 0, 0, 0, 0)):
                ref[addr + 8 * n + lane] = value
        assert mem == ref
    assert len(master.completions) == 2
    slave.early_w = True
    writes = [master.write(2, 0x2003, 0, 0, INCR, [(v << 24, 8)]) for v in (0xAB, 0xCD)]
    reads = [master.read(1, addr, 0, 3, INCR) for addr in (0x1018, 0x1020)]
    await _wait(dut, writes + reads, limit=100)
    assert [r.beats for r in reads] == [[(0x12345678, OKAY)], [(0x12345679, OKAY)]]
    assert all(w.resp == OKAY for w in writes)
    ref[0x2003] = 0xCD
    assert mem == ref
    assert slave.aw_cycles[-2:] == [c for c, *_ in slave.w_fires[-2:]]
    for responses in (slave.b_fires[-2:], slave.r_fires):
        assert [c for c, *_ in responses] == [
            slave.aw_cycles[-2] + 1,
            slave.aw_cycles[-2] + 2,
        ]
    assert not master.busy() and not slave.busy()
    assert not master.violations, master.violations
    assert not slave.violations, slave.violations


@cocotb.test()
async def test_three_masters(dut: Any) -> None:
    """Concurrent bursts from three ports land and return to the right port."""
    bench = await _start(dut, seed=11)
    await _traffic(bench, rounds=3, per_port=20)
    await bench.drain()
    fires = bench.slave.r_fires
    assert bench.slave.r_gaps, "no slave-inserted intra-burst gap"
    assert any(
        not last and rid // bench.ids != following // bench.ids
        for (_, rid, last), (_, following, _) in zip(fires, fires[1:])
    ), "no cross-port RID switch within a burst"


@cocotb.test()
async def test_late_write_data(dut: Any) -> None:
    """W data that trails its AW never takes the W channel out of AW order."""
    bench = await _start(dut, seed=12, gap_bias=0.8, ready_bias=0.5)
    await _traffic(bench, rounds=2, per_port=15)
    await bench.drain()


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
    bench.check_clean()
    bench.monitor.cancel()
    for master in bench.masters:
        master.trace.report()
        master._task.cancel()
    bench.slave._task.cancel()
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    fresh = _Bench(dut, 14, 0.3, 0.8)
    await _traffic(fresh, rounds=1, per_port=10)
    await fresh.drain()


@cocotb.test()
async def test_premature_offers_under_backpressure(dut: Any) -> None:
    """Inject held B before WLAST and R before and on the AR edge."""
    dut.i_rst.value = 1
    dut.i_dn_awready.value = 1
    dut.i_dn_wready.value = 0
    dut.i_dn_arready.value = 0
    dut.i_dn_bvalid.value = 0
    dut.i_dn_rvalid.value = 0
    dut.i_dn_bid.value = 2
    dut.i_dn_rid.value = 1
    dut.i_dn_bresp.value = 0
    dut.i_dn_rresp.value = 0
    dut.i_dn_rlast.value = 1
    dut.i_dn_rdata.value = 0
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start(start_high=False)
    master = AxiMaster(
        dut, dut.i_clk, "i_up0_", "i_dn_", 8, bus_rng(16), ready_bias=0, gap_bias=0
    )
    write = master.write(2, 0, 0, 3, INCR, [(0, 255)])
    read = master.read(1, 8, 0, 3, INCR)
    await FallingEdge(dut.i_clk)
    await RisingEdge(dut.i_clk)
    dut.i_dn_bvalid.value = 1
    dut.i_dn_rvalid.value = 1
    for ready in (0, 1):
        dut.i_dn_wready.value = ready
        dut.i_dn_arready.value = ready
        await RisingEdge(dut.i_clk)
        assert len(master.violations) == 2 * (ready + 1)
        assert "before WLAST" in master.violations[-2]
        assert "no read outstanding" in master.violations[-1]
        assert not write.done.is_set() and not read.done.is_set()
    master.ready_bias = 1
    await RisingEdge(dut.i_clk)
    assert write.done.is_set() and read.done.is_set()
    assert len(master.violations) == 4

    # A fresh ordinary pair can complete but must never receive EXOKAY.
    dut.i_dn_bvalid.value = 0
    dut.i_dn_rvalid.value = 0
    master.write(2, 0, 0, 3, INCR, [(0, 255)])
    master.read(1, 8, 0, 3, INCR)
    await RisingEdge(dut.i_clk)
    dut.i_dn_bvalid.value = 1
    dut.i_dn_rvalid.value = 1
    dut.i_dn_bresp.value = EXOKAY
    dut.i_dn_rresp.value = EXOKAY
    await RisingEdge(dut.i_clk)
    assert len(master.violations) == 6
    assert all("EXOKAY" in error for error in master.violations[-2:])


@cocotb.test()
async def test_raw_strobe_on_injected_error(dut: Any) -> None:
    """A SLVERR injection must not conceal an illegal extra byte."""
    dut.i_rst.value = 1
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    slave = AxiSlaveMemory(
        dut, dut.i_clk, "i_dn_", "i_up0_", 8, {}, bus_rng(17), ready_bias=1
    )
    slave.error_lines.add(0x1000)
    master = AxiMaster(
        dut, dut.i_clk, "i_up0_", "i_dn_", 8, bus_rng(18), ready_bias=1, gap_bias=0
    )
    writes = [master.write(0, 0x1003, 0, 0, INCR, [(0, mask)]) for mask in (0, 8, 0x18)]
    await _wait(dut, writes, limit=100)
    assert all(w.resp == SLVERR for w in writes)
    assert not master.violations and not slave.mem
    assert (
        len(slave.violations) == 1 and "WSTRB 0x18 outside 0x8" in slave.violations[0]
    )


@cocotb.test()
async def test_bridge_id_reservation_and_independent_delays(dut: Any) -> None:
    """Check independent service times and reserve an AW even if W is late."""
    dut.i_rst.value = 1
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    slave = AxiSlaveMemory(
        dut,
        dut.i_clk,
        "i_dn_",
        "i_up0_",
        8,
        {},
        bus_rng(24),
        ready_bias=1,
        unique_ids=True,
    )
    master = AxiMaster(
        dut, dut.i_clk, "i_up0_", "i_dn_", 8, bus_rng(25), ready_bias=1, gap_bias=0
    )
    for n in range(16):
        write = master.write(0, 0x1000, 0, 3, INCR, [(n, 255)])
        read = master.read(1, 0x2000, 0, 3, INCR)
        await _wait(dut, [write, read], limit=100)
        assert write.resp == OKAY and read.beats == [(0, OKAY)]
    assert slave.aw_cycles == slave.ar_cycles
    assert any(
        b != r for (b, _), (r, _, _) in zip(slave.b_fires, slave.r_fires, strict=True)
    ), "simultaneous read and write always used the same delay"
    assert not slave.busy() and not slave.violations

    # Reuse the ID while its B is blocked, but hold the second W until
    # after that B. Checking the ID at pairing would miss this violation.
    master.ready_bias = 0
    first = master.write(3, 0x3000, 0, 3, INCR, [(1, 255)])
    second = master.write(3, 0x4000, 0, 3, INCR, [(2, 255)])
    delayed = master._w_queue.pop()
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    assert len(slave.violations) == 1 and "reused live ID 3" in slave.violations[0]
    master.ready_bias = 1
    await _wait(dut, [first], limit=100)
    # The first B retired only one reservation. The second AW is still live.
    master._w_queue.append(delayed)
    third = master.write(3, 0x5000, 0, 3, INCR, [(3, 255)])
    await _wait(dut, [second, third], limit=100)
    assert first.resp == second.resp == third.resp == OKAY
    assert len(slave.violations) == 2 and "reused live ID 3" in slave.violations[1]
    assert not master.violations and not slave.busy()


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


@cocotb.test()
async def eligibility_precedes_stalled_service(dut: Any) -> None:
    """Check that a held R burst delays a second eligible AR while B proceeds."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    # As in the W-before-AW control, connect the two Python peers directly.
    bus = len(dut.i_up0_wdata) // 8
    streams = Streams("mux/eligibility", 16)
    slave = AxiSlaveMemory(
        dut,
        dut.i_clk,
        "i_dn_",
        "i_up0_",
        bus,
        {},
        streams.rng("memory"),
        ready_bias=1.0,
        max_latency=1,
    )
    slave.early_w = False
    master = AxiMaster(
        dut,
        dut.i_clk,
        "i_up0_",
        "i_dn_",
        bus,
        streams.rng("master"),
        ready_bias=0.0,
        gap_bias=0.0,
    )
    first = master.read(0, 0, 2, 0, INCR)
    second = master.read(0, 16, 0, 0, INCR)
    write = master.write(1, 32, 0, 0, INCR, [(0x72, 1)])
    for edge in range(1, 10):
        if edge == 6:
            master.ready_bias = 1.0
        await FallingEdge(dut.i_clk)
        await ReadOnly()
        for ch, transfers in {
            "ar": (1, 2),
            "aw": (1,),
            "w": (2,),
            "r": (6, 7, 8, 9),
            "b": (6,),
        }.items():
            forward = ch in ("ar", "aw", "w")
            offer, sink = ("i_up0_", "i_dn_") if forward else ("i_dn_", "i_up0_")
            valid = int(getattr(dut, offer + ch + "valid").value)
            ready = int(getattr(dut, sink + ch + "ready").value)
            assert bool(valid and ready) == (edge in transfers), (edge, ch)
            if ch in ("r", "b"):
                assert bool(valid) == (2 <= edge <= 9 if ch == "r" else 3 <= edge <= 6)
        await RisingEdge(dut.i_clk)
    assert all(t.done.is_set() for t in (first, second, write))
    assert [
        (x.channel, x.accepted, x.eligible, x.first_offer, x.transfers)
        for x in slave.timings
    ] == [
        ("r", 1, 2, 2, [6, 7, 8]),
        ("b", 2, 3, 3, [6]),
        ("r", 2, 3, 9, [9]),
    ]
    assert not master.violations, master.violations
    assert not slave.violations, slave.violations
    master.trace.report()
