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

"""Test axi_coherent_bridge against a model of cpu_top's coherent ingress.

AxiMaster drives bursts of every type, size and alignment. The scoreboard
predicts ordered segments and every response offer from accepted AXI inputs.
A separate byte reference updated in AW order checks the final memory image.
Malformed strobes have a dedicated test. Locally rejected bursts must send
no line request and answer their code on B or on every R beat.
"""

import os
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests.byte_coverage import Cases
from cocotb_tests.axi.streams import Streams
from cocotb_tests.axi.axi_models import (
    DECERR,
    FIXED,
    INCR,
    OKAY,
    PAGE_BYTES,
    SLVERR,
    WRAP,
    AxiMaster,
    AxiRead,
    AxiWrite,
    LineIngress,
    apply_write,
    beat_addresses,
    beat_lanes,
    burst_is_legal,
)
from cocotb_tests.axi.bridge_scoreboard import BridgeScoreboard

REGION_BASE = 0x8000_0000
REGION_BYTES = 0x4000_0000
CLOCK_PERIOD_NS = 10
TIMEOUT_CYCLES = 60_000


class _Bench:
    """The bridge with a master, an ingress model and a reference memory."""

    def __init__(
        self, dut: Any, seed: int, ingress_ready: float, master_ready: float
    ) -> None:
        self.dut = dut
        self.streams = Streams(f"bridge/{seed}", seed)
        self.rng = self.streams.rng("traffic")
        self.master_rng = self.streams.rng("master")
        self.bus = len(dut.i_axi_wdata) // 8
        self.max_size = self.bus.bit_length() - 1
        self.ids = 1 << len(dut.i_axi_awid)
        self.mem: dict[int, int] = {}
        self.ref: dict[int, int] = {}
        ingress_type = LineIngress
        if hasattr(dut, "o_d_valid"):
            from cocotb_tests.axi.coherent_axi_home import CoherentHome

            ingress_type = CoherentHome
        self.ingress = ingress_type(
            dut,
            dut.i_clk,
            self.mem,
            (REGION_BASE, REGION_BYTES),
            self.streams.rng("ingress"),
            ingress_ready,
        )
        line_ids = 1 << (len(dut.o_line_req_id) - 1)
        assert line_ids == int(os.environ.get("FROST_AXI_LINE_IDS", line_ids))
        self.score = BridgeScoreboard(
            dut, self.bus, self.ingress.region, self.ingress.error_lines, line_ids
        )
        cocotb.start_soon(self.score.run())
        self.start_master(master_ready)

    def start_master(self, ready_bias: float) -> None:
        """Start a fresh master without restarting the random stream."""
        self.master = AxiMaster(
            self.dut,
            self.dut.i_clk,
            "i_axi_",
            "o_axi_",
            self.bus,
            self.master_rng,
            ready_bias,
            reset=self.dut.i_rst,
        )

    def initialize(self, addr: int, count: int) -> None:
        """Install nonzero sentinels in all three images before issuing traffic."""
        for a in range(addr, addr + count):
            value = self.rng.randrange(1, 256)
            self.mem[a] = self.ref[a] = self.score.image[a] = value

    def cancel_master(self) -> None:
        """Abandon live work at reset after checking the old epoch."""
        self.master._task.cancel()
        assert not self.master.violations, self.master.violations[:5]
        assert not self.ingress.violations, self.ingress.violations[:5]

    def write(
        self,
        addr: int,
        length: int,
        size: int,
        burst: int,
        strobe_bias: float = 0.9,
        wid: int | None = None,
    ) -> AxiWrite:
        """Queue a write of random data; the reference applies it in AW order."""
        rng = self.rng
        beats = []
        for beat_addr in beat_addresses(addr, length, size, burst):
            data = rng.getrandbits(8 * self.bus)
            strb = 0
            for lane in beat_lanes(beat_addr, size, self.bus):
                if rng.random() < strobe_bias:
                    strb |= 1 << lane
            beats.append((data, strb & ((1 << self.bus) - 1)))
        if _in_region(addr) and burst_is_legal(addr, length, size, burst, self.bus):
            apply_write(self.ref, addr, length, size, burst, beats, self.bus)
        wid = rng.randrange(self.ids) if wid is None else wid
        return self.master.write(wid, addr, length, size, burst, beats)

    def read(
        self, addr: int, length: int, size: int, burst: int, rid: int | None = None
    ) -> AxiRead:
        """Queue a read burst."""
        rid = self.rng.randrange(self.ids) if rid is None else rid
        return self.master.read(rid, addr, length, size, burst)

    def check_read(self, txn: AxiRead, expect: int = OKAY) -> None:
        """Compare a completed read's lanes with the reference memory."""
        assert len(txn.beats) == txn.length + 1, (
            f"read {txn} returned {len(txn.beats)} beats"
        )
        for (data, resp), beat_addr in zip(
            txn.beats, beat_addresses(txn.addr, txn.length, txn.size, txn.burst)
        ):
            assert resp == expect, f"read at {beat_addr:#x}: resp {resp}, want {expect}"
            if expect != OKAY:
                continue
            word = beat_addr - beat_addr % self.bus
            for lane in beat_lanes(beat_addr, txn.size, self.bus):
                got = (data >> (8 * lane)) & 0xFF
                want = self.ref.get(word + lane, 0)
                assert got == want, (
                    f"read byte {word + lane:#x}: got {got:#04x} want {want:#04x}"
                )

    def random_burst(self, page: int) -> tuple[int, int, int, int]:
        """Return a legal (addr, len, size, burst) inside one page."""
        rng = self.rng
        size = rng.randint(0, self.max_size)
        nbytes = 1 << size
        burst = rng.choice((INCR, INCR, INCR, WRAP, FIXED))
        if burst == WRAP:
            length = rng.choice((1, 3, 7, 15))
            addr = page + rng.randrange(0, PAGE_BYTES, nbytes)
        elif burst == FIXED:
            length = rng.randint(0, 15)
            addr = page + rng.randrange(0, PAGE_BYTES - nbytes + 1)
        else:
            addr = page + rng.randrange(0, PAGE_BYTES)
            start = (addr - page) - (addr - page) % nbytes
            room = (PAGE_BYTES - start) // nbytes
            length = rng.randint(0, min(255, room - 1, rng.choice((3, 15, 63, 255))))
        return addr, length, size, burst

    async def check_clean(self, limit: int = 400) -> None:
        """Wait for every obligation and then watch eight quiet edges for extras."""
        quiet = 0
        for _ in range(limit):
            await RisingEdge(self.dut.i_clk)
            assert not self.master.violations, self.master.violations[:5]
            assert not self.ingress.violations, self.ingress.violations[:5]
            if self.master.busy() or self.score.busy() or self.ingress.busy():
                quiet = 0
            else:
                quiet += 1
                if quiet == 8:
                    self.master.trace.report()
                    return
        raise AssertionError(
            f"bridge did not drain: master={self.master.busy()}, "
            f"scoreboard={self.score.busy()}, outstanding={self.ingress.outstanding}"
        )

    def check_memory(self) -> None:
        """Check the union, including bytes written only by the observed side."""
        for addr in self.mem.keys() | self.ref.keys():
            got = self.mem.get(addr)
            want = self.ref.get(addr)
            assert got == want, f"memory byte {addr:#x}: got {got} want {want}"


def _in_region(addr: int) -> bool:
    return REGION_BASE <= addr < REGION_BASE + REGION_BYTES


async def _start(
    dut: Any, seed: int, ingress_ready: float = 0.7, master_ready: float = 0.8
) -> _Bench:
    """Start the clock and models and release reset."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    dut.i_rst.value = 1
    bench = _Bench(dut, seed, ingress_ready, master_ready)
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    return bench


async def _wait(dut: Any, txns: list[Any], limit: int = TIMEOUT_CYCLES) -> None:
    """Wait until every transaction has completed."""
    for _ in range(limit):
        if all(txn.done.is_set() for txn in txns):
            return
        await RisingEdge(dut.i_clk)
    pending = [txn for txn in txns if not txn.done.is_set()]
    raise AssertionError(
        f"{len(pending)} transactions did not complete, first {pending[0]}"
    )


@cocotb.test()
async def cache_hints_follow_queued_bursts(dut: Any) -> None:
    """Read and write allocation hints follow every segment through stalls."""
    bench = await _start(dut, seed=83, ingress_ready=0.3, master_ready=0.4)
    expected: dict[tuple[int, int], int] = {}
    seen: set[tuple[int, int]] = set()
    txns: list[AxiRead | AxiWrite] = []
    txn: AxiRead | AxiWrite
    caches = (3, 7, 11, 15, 15, 11, 7, 3)
    for index, cache in enumerate(caches + tuple(value ^ 12 for value in caches)):
        for write in (0, 1):
            addr = REGION_BASE + 0x10000 + write * 0x10000 + index * 0x100
            for beat in range(4):
                expected[write, (addr + beat * bench.bus) & -32] = int(
                    not (cache & (8 if write else 4))
                )
            if write:
                beats = [
                    (bench.rng.getrandbits(8 * bench.bus), (1 << bench.bus) - 1)
                    for _ in range(4)
                ]
                apply_write(bench.ref, addr, 3, bench.max_size, INCR, beats, bench.bus)
                txn = bench.master.write(
                    index % bench.ids,
                    addr,
                    3,
                    bench.max_size,
                    INCR,
                    beats,
                    cache=cache,
                )
            else:
                bench.initialize(addr, 4 * bench.bus)
                txn = bench.master.read(
                    index % bench.ids, addr, 3, bench.max_size, INCR, cache=cache
                )
            txns.append(txn)

    async def monitor() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            if int(dut.o_line_req_valid.value):
                key = (
                    int(dut.o_line_req_write.value),
                    int(dut.o_line_req_addr.value),
                )
                assert int(dut.o_line_req_non_alloc.value) == expected[key], (
                    f"allocation hint for {key}: expected {expected[key]}"
                )
                if int(dut.i_line_req_ready.value):
                    seen.add(key)

    task = cocotb.start_soon(monitor())
    await _wait(dut, txns)
    for txn in txns:
        if isinstance(txn, AxiWrite):
            assert txn.resp == OKAY
        else:
            bench.check_read(txn)
    bench.check_memory()
    await bench.check_clean()
    assert seen == expected.keys()
    task.cancel()


@cocotb.test()
async def test_line_transfers(dut: Any) -> None:
    """Whole-bus single-beat bursts, as the NIC and the DMA engine issue them."""
    bench = await _start(dut, seed=1)
    page = REGION_BASE + 0x10000
    size = bench.max_size
    writes = []
    for _ in range(80):
        addr = page + bench.rng.randrange(0, 4 * PAGE_BYTES, bench.bus)
        writes.append(bench.write(addr, 0, size, INCR))
    await _wait(dut, writes)
    assert all(txn.resp == OKAY for txn in writes)
    reads = []
    for line in range(0, 4 * PAGE_BYTES, 128):
        reads.append(bench.read(page + line, 0, size, INCR))
    await _wait(dut, reads)
    for txn in reads:
        bench.check_read(txn)
    bench.check_memory()
    await bench.check_clean()


@cocotb.test()
async def test_random_bursts(dut: Any) -> None:
    """INCR, WRAP and FIXED bursts of every size, overlapping, then read back."""
    bench = await _start(dut, seed=2)
    pages = [REGION_BASE + 0x40000 + n * PAGE_BYTES for n in range(3)]
    bench.initialize(pages[0], len(pages) * PAGE_BYTES)
    for round_ in range(3):
        writes = [
            bench.write(*bench.random_burst(bench.rng.choice(pages))) for _ in range(40)
        ]
        await _wait(dut, writes)
        assert all(txn.resp == OKAY for txn in writes), "a legal write was refused"
        reads = [
            bench.read(*bench.random_burst(bench.rng.choice(pages))) for _ in range(40)
        ]
        await _wait(dut, reads)
        for txn in reads:
            bench.check_read(txn)
        dut._log.info(f"round {round_}: {len(bench.ingress.log)} line requests so far")
    bench.check_memory()
    await bench.check_clean()


@cocotb.test()
async def test_out_of_lane_strobes_are_masked(dut: Any) -> None:
    """Malformed WSTRB is clipped, and empty segments cause no effect."""
    b = await _start(dut, seed=23)
    page = REGION_BASE + 0x60000
    b.initialize(page, PAGE_BYTES)
    # Byte lane 1 is the only legal lane. The second segment contains
    # only invalid strobes and the third uses a legal empty strobe.
    writes = []
    for n, mask in enumerate((7, 5, 0)):
        addr = page + 32 * n + 1
        writes.append(b.master.write(0, addr, 0, 0, INCR, [(0xDEADBEEF, mask)]))
    b.ref[page + 1] = 0xBE
    await _wait(dut, writes)
    assert all(txn.resp == OKAY for txn in writes)
    await b.check_clean()
    assert [(a, m) for _, _, a, m, _ in b.ingress.log] == [(page, 2)]
    b.check_memory()

    # Keep randomized malformed traffic, including shortened first beats,
    # lane changes, and repeated updates within a segment.
    writes.clear()
    for kind, offset in ((FIXED, 7), (INCR, 31), (WRAP, 24)):
        for size in range(b.max_size):
            addr = page + 256 + (offset if kind != WRAP else 8 * (1 << size))
            beats = []
            for a in beat_addresses(addr, 15, size, kind):
                data = b.rng.getrandbits(8 * b.bus)
                stray = (a + b.bus // 2) % b.bus
                beats.append((data, b.rng.getrandbits(b.bus) | (1 << stray)))
            writes.append(b.master.write(0, addr, 15, size, kind, beats))
            apply_write(b.ref, addr, 15, size, kind, beats, b.bus)
    await _wait(dut, writes)
    assert all(txn.resp == OKAY for txn in writes)
    await b.check_clean()
    b.check_memory()


@cocotb.test()
async def test_error_bursts(dut: Any) -> None:
    """Illegal and out-of-region bursts answer their code and send no line request."""
    bench = await _start(dut, seed=3)
    page = REGION_BASE + 0x80000
    bus, top = bench.bus, bench.max_size
    illegal = [
        (page + PAGE_BYTES - bus, 1, top, INCR, SLVERR),  # crosses 4 KiB
        (page + 2, 3, 2, WRAP, SLVERR),  # unaligned WRAP
        (page, 2, 0, WRAP, SLVERR),  # three beats
        (page, 0, 0, 3, SLVERR),  # reserved burst type
        (page, 16, 0, FIXED, SLVERR),  # FIXED over 16 beats
        (REGION_BASE - PAGE_BYTES, 3, top, INCR, DECERR),
        (REGION_BASE + REGION_BYTES, 0, 0, INCR, DECERR),
        ((1 << 40) | page, 0, top, INCR, DECERR),
    ]
    if top < 7:
        illegal.append((page, 0, top + 1, INCR, SLVERR))  # wider than the bus
    writes, reads, codes = [], [], []
    for addr, length, size, burst, code in illegal:
        writes.append(bench.write(addr, length, size, burst))
        reads.append(bench.read(addr, length, size, burst))
        codes.append(code)
    await _wait(dut, writes + reads)
    assert not bench.ingress.log, f"an error burst sent {bench.ingress.log[:3]}"
    for txn, read, code in zip(writes, reads, codes):
        assert txn.resp == code, f"write {txn.addr:#x}: resp {txn.resp}, want {code}"
        bench.check_read(read, expect=code)
        assert all(data == 0 for data, _ in read.beats), "an error beat carried data"
    # Legal traffic still flows afterwards.
    ok = bench.write(page, 0, top, INCR)
    await _wait(dut, [ok])
    assert ok.resp == OKAY
    await bench.check_clean()


@cocotb.test()
async def test_ingress_errors(dut: Any) -> None:
    """A failed line answers SLVERR on its B or on exactly its R beats."""
    bench = await _start(dut, seed=4)
    page = REGION_BASE + 0xC0000
    bad = page + 2 * 32
    bench.ingress.error_lines.add(bad)
    top = bench.max_size
    beats = 8 * 32 // bench.bus  # eight lines
    write = bench.write(page, beats - 1, top, INCR, strobe_bias=1.0)
    clean = bench.write(page + PAGE_BYTES, beats - 1, top, INCR, strobe_bias=1.0)
    await _wait(dut, [write, clean])
    assert write.resp == SLVERR and clean.resp == OKAY
    read = bench.read(page, beats - 1, top, INCR)
    await _wait(dut, [read])
    for (_, resp), beat_addr in zip(
        read.beats, beat_addresses(page, beats - 1, top, INCR)
    ):
        want = SLVERR if beat_addr - beat_addr % 32 == bad else OKAY
        assert resp == want, f"beat at {beat_addr:#x}: resp {resp}, want {want}"
    await bench.check_clean()


@cocotb.test()
async def test_order_under_backpressure(dut: Any) -> None:
    """B returns in AW order and R in AR order, whatever the ids and stalls."""
    bench = await _start(dut, seed=5, ingress_ready=0.5, master_ready=0.15)
    pages = [REGION_BASE + 0x100000 + n * PAGE_BYTES for n in range(4)]
    # Disjoint images make every R byte deterministic. Equal IDs and
    # lengths carry different outcomes, followed by randomized traffic.
    read_base = pages[0] + 8 * PAGE_BYTES
    bench.initialize(read_base, 4 * PAGE_BYTES)
    directed = read_base + 5 * PAGE_BYTES
    bench.initialize(directed, 256)
    bench.ingress.error_lines.add(directed + 512)
    writes = [
        bench.write(directed + offset, 1, bench.max_size, INCR, 1.0, wid=1)
        for offset in (384, 512, 640)
    ]
    reads = [
        bench.read(directed + offset, 1, bench.max_size, INCR, rid=1)
        for offset in (0, 128)
    ]
    writes.extend(
        bench.write(*bench.random_burst(bench.rng.choice(pages))) for _ in range(30)
    )
    reads.extend(
        bench.read(*bench.random_burst(read_base + bench.rng.randrange(4) * PAGE_BYTES))
        for _ in range(30)
    )

    # Record the wires independently of the master's per-ID queues. Compare
    # the stream to the original stimulus, including every intermediate R.
    b_fires: list[tuple[int, int]] = []
    r_fires: list[tuple[int, int, int]] = []

    async def observe() -> None:
        while True:
            await RisingEdge(dut.i_clk)
            if int(dut.o_axi_bvalid.value) and int(dut.i_axi_bready.value):
                b_fires.append((int(dut.o_axi_bid.value), int(dut.o_axi_bresp.value)))
            if int(dut.o_axi_rvalid.value) and int(dut.i_axi_rready.value):
                r_fires.append(
                    (
                        int(dut.o_axi_rid.value),
                        int(dut.o_axi_rresp.value),
                        int(dut.o_axi_rlast.value),
                    )
                )

    observer = cocotb.start_soon(observe())
    await _wait(dut, writes + reads)
    await bench.check_clean()
    observer.cancel()
    assert b_fires == [
        (txn.id, SLVERR if n == 1 else OKAY) for n, txn in enumerate(writes)
    ]
    assert r_fires == [
        (read.id, OKAY, int(n == read.length))
        for read in reads
        for n in range(read.length + 1)
    ]
    assert len(bench.master.completions) == len(writes) + len(reads)
    for n, txn in enumerate(writes):
        assert txn.resp == (SLVERR if n == 1 else OKAY)
    for read in reads:
        bench.check_read(read)
    bench.check_memory()
    # Independent fixture for the prefix. Two aligned narrow beats share
    # one segment. Two 32-byte beats occupy two complete lines.
    prefix = [
        (directed + offset + delta, (1 << min(32, 2 * bench.bus)) - 1)
        for offset in (384, 512, 640)
        for delta in range(0, 2 * bench.bus, 32)
    ]
    lines = [(a, mask) for _, write, a, mask, _ in bench.ingress.log if write]
    assert lines[: len(prefix)] == prefix


@cocotb.test()
async def test_reads_progress_under_writes(dut: Any) -> None:
    """A read gets the line port within the starvation bound under a write flood."""
    bench = await _start(dut, seed=6, ingress_ready=0.6, master_ready=1.0)
    page = REGION_BASE + 0x200000
    top = bench.max_size
    flood = [bench.write(page + (n % 64) * bench.bus, 0, top, INCR) for n in range(200)]
    for _ in range(30):
        await RisingEdge(dut.i_clk)
    read = bench.read(page + PAGE_BYTES, 0, top, INCR)
    start = len(bench.ingress.log)
    await _wait(dut, [read])
    reads_at = [n for n, entry in enumerate(bench.ingress.log[start:]) if not entry[1]]
    assert reads_at and reads_at[0] <= 8 + 6, (
        f"the read waited for {reads_at} write grants"
    )
    await _wait(dut, flood)
    await bench.check_clean()


async def _reset_mid_traffic(dut: Any, reset_cycles: int) -> None:
    """Reset for some cycles, then check traffic against a fresh reference."""
    bench = await _start(dut, seed=7)
    page = REGION_BASE + 0x300000
    for _ in range(20):
        bench.write(*bench.random_burst(page))
        bench.read(*bench.random_burst(page))
    for _ in range(60):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    bench.master.trace.report()
    bench.cancel_master()
    for _ in range(reset_cycles):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    bench.start_master(0.8)
    # The reference no longer predicts the region: write it whole, then read it.
    top = bench.max_size
    bench.ref.clear()
    writes = [
        bench.write(page + n * bench.bus, 0, top, INCR, strobe_bias=1.0)
        for n in range(32)
    ]
    await _wait(dut, writes)
    reads = [bench.read(page + n * bench.bus, 0, top, INCR) for n in range(32)]
    await _wait(dut, reads)
    for txn in reads:
        bench.check_read(txn)
    await bench.check_clean()


@cocotb.test()
async def test_reset_mid_traffic(dut: Any) -> None:
    """Reset drops everything in flight; traffic afterwards completes normally."""
    await _reset_mid_traffic(dut, 3)


@cocotb.test()
async def test_single_cycle_reset_mid_traffic(dut: Any) -> None:
    """One reset cycle does the same, with the bridge's outputs live during it."""
    await _reset_mid_traffic(dut, 1)


@cocotb.test()
async def held_reads_own_every_line_id(dut: Any) -> None:
    """Stall R with all read IDs answered and another accepted AR waiting."""
    b = await _start(dut, seed=91, master_ready=0.0)
    bridge = b.score
    addr = REGION_BASE + 0x500000
    b.initialize(addr, (bridge.ids + 1) * 32)
    full = b.read(addr, 32 * bridge.ids // b.bus - 1, b.max_size, INCR, rid=0)
    waiting = b.read(addr + 32 * bridge.ids, 0, b.max_size, INCR, rid=1)
    for _ in range(500):
        await RisingEdge(dut.i_clk)
        if (
            len(bridge.live) == bridge.ids
            and all(s.answered for s in bridge.live.values())
            and bridge.lines[False]
            and int(dut.o_axi_rvalid.value)
        ):
            break
    else:
        raise AssertionError("did not fill all read IDs with a pending segment")
    for _ in range(16):
        await RisingEdge(dut.i_clk)
        assert int(dut.o_axi_rvalid.value) and not int(dut.i_axi_rready.value)
        assert not int(dut.o_line_req_valid.value)
    b.master.ready_bias = 1.0
    await _wait(dut, [full, waiting])
    b.check_read(full)
    b.check_read(waiting)
    await b.check_clean()


@cocotb.test()
async def test_byte_page_tail(dut: Any) -> None:
    """Hold B and RLAST while admitting the next burst with the same ID."""
    cases = Cases(
        dut,
        "AXI page tail",
        (
            (size, first)
            for size in range((len(dut.i_axi_wdata) // 8).bit_length())
            for first in ("aw", "w", "both")
        ),
    )
    b = await _start(dut, cases.seed)
    m = b.master
    m.gap_bias = 0.0
    boundary = REGION_BASE + PAGE_BYTES
    b.initialize(boundary - 5 * b.bus, 10 * b.bus)
    await RisingEdge(dut.i_clk)

    def write(addr: int, size: int, ident: int) -> AxiWrite:
        width = 1 << size
        beats = []
        for beat in range(4):
            data = bytearray(cases.rng.randbytes(b.bus))
            mask = 0
            # Preserve inactive neighbors in the first and last beat.
            for offset in range(width):
                if (beat == 0 and offset) or (beat == 3 and offset != width - 1):
                    continue
                a = addr + beat * width + offset
                lane = a % b.bus
                b.ref[a] ^= cases.rng.randrange(1, 256)
                data[lane] = b.ref[a]
                mask |= 1 << lane
            beats.append((int.from_bytes(data, "little"), mask))
        return m.write(ident, addr, 3, size, INCR, beats)

    for key in cases.order:
        size, first = key
        ident = cases.rng.randrange(b.ids)
        addr = boundary - (4 << size)
        m.ready_bias = 0.0
        tail = write(addr, size, ident)
        if first == "aw":
            assert m._w_queue.pop() is tail
        if first == "w":
            assert m._aw_queue.pop() is tail
        await RisingEdge(dut.i_clk)
        assert bool(dut.i_axi_awvalid.value) == (first != "w"), key
        assert bool(dut.i_axi_wvalid.value) == (first != "aw"), key
        if first != "w":
            assert dut.o_axi_awready.value
        if first != "both":
            # WREADY requires an earlier AW here. Check the early W offer
            # through the wait instead of counting it as a data transfer.
            for _ in range(3):
                await RisingEdge(dut.i_clk)
                if first == "w":
                    assert dut.i_axi_wvalid.value and not dut.o_axi_wready.value
            (m._w_queue if first == "aw" else m._aw_queue).append(tail)
        for _ in range(500):
            await RisingEdge(dut.i_clk)
            if dut.o_axi_bvalid.value:
                break
        else:
            raise AssertionError(("no B at page end", key))
        assert tail.w_accepted == 4 and not dut.i_axi_bready.value
        following = write(boundary, size, ident)
        for cycle in range(5):
            await RisingEdge(dut.i_clk)
            assert dut.o_axi_bvalid.value and not dut.i_axi_bready.value
            if not cycle:
                assert dut.i_axi_awvalid.value and dut.o_axi_awready.value
        m.ready_bias = 1.0
        await _wait(dut, [tail, following])
        assert tail.resp == following.resp == OKAY and tail.order < following.order
        b.check_memory()

        read = b.read(addr, 3, size, INCR, ident)
        for _ in range(500):
            await RisingEdge(dut.i_clk)
            if len(read.beats) == 3:
                break
        else:
            raise AssertionError(("missing tail beats", key))
        m.ready_bias = 0.0
        for _ in range(500):
            await RisingEdge(dut.i_clk)
            if dut.o_axi_rvalid.value:
                break
        else:
            raise AssertionError(("missing RLAST", key))
        next_page = b.read(boundary, 3, size, INCR, ident)
        repeated = b.read(addr, 3, size, INCR, ident)
        for _ in range(6):
            await RisingEdge(dut.i_clk)
            assert dut.o_axi_rvalid.value and dut.o_axi_rlast.value
            assert not dut.i_axi_rready.value and int(dut.o_axi_rid.value) == ident
        assert 0 <= read.order < next_page.order < repeated.order, key
        cases.accept(key)
        m.ready_bias = 1.0
        await _wait(dut, [read, next_page, repeated])
        for txn in (read, next_page, repeated):
            b.check_read(txn)
        rewrite = write(addr, size, ident)
        await _wait(dut, [rewrite])
        assert rewrite.resp == OKAY
        result = b.read(addr, 3, size, INCR, ident)
        await _wait(dut, [result])
        b.check_read(result)
        b.check_memory()
        cases.check(key)
    await b.check_clean()
    cases.finish(3 * b.bus.bit_length())


@cocotb.test()
async def test_byte_reject_crossing(dut: Any) -> None:
    """Reject one extra beat on both channels, then reuse the address and ID."""
    cases = Cases(dut, "AXI crossing", range((len(dut.i_axi_wdata) // 8).bit_length()))
    b = await _start(dut, cases.seed)
    boundary = REGION_BASE + PAGE_BYTES
    b.initialize(boundary - 4 * b.bus, 5 * b.bus)
    for size in cases.order:
        addr = boundary - (4 << size)
        ident = cases.rng.randrange(b.ids)
        issued = len(b.ingress.log)
        bad = b.write(addr, 4, size, INCR, 1.0, ident)
        rejected = b.read(addr, 4, size, INCR, ident)
        await _wait(dut, [bad, rejected])
        assert bad.w_accepted == 5 and rejected.order >= 0
        cases.accept(size)
        assert len(b.ingress.log) == issued
        assert bad.resp == SLVERR and rejected.beats == [(0, SLVERR)] * 5
        b.check_memory()
        retry = b.write(addr, 3, size, INCR, 1.0, ident)
        await _wait(dut, [retry])
        assert retry.resp == OKAY
        result = b.read(addr, 3, size, INCR, ident)
        await _wait(dut, [result])
        b.check_read(result)
        b.check_memory()
        cases.check(size)
    await b.check_clean()
    cases.finish(b.bus.bit_length())
