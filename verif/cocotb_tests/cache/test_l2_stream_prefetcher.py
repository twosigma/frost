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

"""Test l2_stream_prefetcher: stream confirmation, distance, pages, and the read cap."""

import os
import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

CLOCK_PERIOD_NS = 10
L1_LINE = 32
L2_LINE = 64
PAGE = 4096
DISTANCE = 8  # the module's default
BACKWARD_DISTANCE = min(2 * DISTANCE - 1, PAGE // L2_LINE - 1)


@dataclass
class Stream:
    """Last trained line and furthest reserved read, in byte addresses."""

    last: int
    frontier: int
    confirmed: bool = False


class PrefetchBench:
    """Feeds L1D misses, answers the prefetcher's reads, and records them."""

    def __init__(self, dut: Any, ready_pct: int = 100, resp_delay: int = 3) -> None:
        """Bind the bench to the DUT, with the port's readiness and response delay."""
        self.dut = dut
        self.rng = random.Random(7)
        self.ready_pct = ready_pct
        self.resp_delay = resp_delay
        self.edge = 0
        self.reads: list[int] = []  # L2 line addresses, in issue order
        self.pending: list[tuple[int, int]] = []  # (due edge, id)
        self.max_outstanding = 0
        args = os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "").split()
        self.limit = 8 if "-GMAX_INFLIGHT=8" in args else 4
        assert int(dut.MAX_INFLIGHT.value) == self.limit
        self.instruction = "-GIGNORE_BACKWARD=1" in args
        self.streams: list[Stream | None] = [None] * (2 if self.instruction else 4)
        self.victim = 0
        self.training: int | None = None
        self.offer: tuple[int, int] | None = None
        self.busy: set[int] = set()
        self.reordered = self.reused_gap = False

    def select(self, miss: int | None) -> None:
        """Predict the new registered offer before this edge frees a response ID."""
        line, self.training = self.training, miss
        advances = []
        allocate = False
        if line is not None:
            line -= line % L2_LINE
            advances = [s for s in self.streams if s and line == s.last + L2_LINE]
            backward = BACKWARD_DISTANCE * L2_LINE if self.instruction else 0
            allocate = not advances and not any(
                s and line // PAGE == s.last // PAGE and 0 <= s.last - line <= backward
                for s in self.streams
            )
        free = sorted(set(range(self.limit)) - self.busy)
        if self.offer is None and free and self.dut.i_enable.value:
            for index, stream in enumerate(self.streams):
                if not stream or not stream.confirmed:
                    continue
                addr = stream.frontier + L2_LINE
                if (
                    addr // PAGE != stream.last // PAGE
                    or addr > stream.last + DISTANCE * L2_LINE
                ):
                    continue
                if allocate and index == self.victim:
                    break
                rid = free[0]
                self.reused_gap |= self.reordered and rid != 0 and 0 in self.busy
                self.offer = (addr, rid)
                self.busy.add(rid)
                stream.frontier = addr
                break
        if line is not None:
            for stream in advances:
                stream.last = line
                stream.confirmed = True
                stream.frontier = max(stream.frontier, line)
            if allocate:
                self.streams[self.victim] = Stream(line, line)
                self.victim = (self.victim + 1) % len(self.streams)

    async def start(self) -> None:
        """Start the clock and reset."""
        dut = self.dut
        Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
        dut.i_miss_vector.value = 0
        dut.i_vector_enable.value = 0
        dut.i_miss_valid.value = 0
        dut.i_miss_addr.value = 0
        dut.i_enable.value = 1
        dut.i_req_ready.value = 0
        dut.i_resp_valid.value = 0
        dut.i_resp_id.value = 0
        dut.i_rst.value = 1
        for _ in range(3):
            await RisingEdge(dut.i_clk)
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = 0

    async def cycle(self, miss: int | None = None) -> None:
        """One cycle, with an optional L1D miss address."""
        dut = self.dut
        dut.i_miss_valid.value = int(miss is not None)
        dut.i_miss_addr.value = miss if miss is not None else 0
        ready = self.rng.randrange(100) < self.ready_pct
        dut.i_req_ready.value = int(ready)
        assert bool(dut.o_req_valid.value) == (self.offer is not None), (
            self.edge,
            self.offer,
        )
        if self.offer is not None:
            assert (int(dut.o_req_addr.value), int(dut.o_req_id.value)) == self.offer
        fire = ready and self.offer is not None
        if fire:
            addr = int(dut.o_req_addr.value)
            rid = int(dut.o_req_id.value)
            assert addr % L2_LINE == 0, f"unaligned prefetch {addr:#x}"
            assert all(rid != pending_id for _, pending_id in self.pending), rid
            self.reads.append(addr)
            delay = self.resp_delay
            if delay == 200 and rid == 0:
                delay += 40  # younger reads return and reuse IDs while 0 is live
            self.pending.append((self.edge + 1 + delay, rid))
            self.offer = None
        await Timer(1, unit="ns")  # settle a same-cycle enable change
        self.select(miss)
        due = [p for p in self.pending if p[0] <= self.edge + 1]
        resp = due[0] if due else None
        dut.i_resp_valid.value = int(resp is not None)
        dut.i_resp_id.value = resp[1] if resp else 0
        if resp:
            self.reordered |= resp != self.pending[0]
            self.pending.remove(resp)
            self.busy.remove(resp[1])
        await RisingEdge(dut.i_clk)
        self.edge += 1
        self.max_outstanding = max(self.max_outstanding, len(self.pending))
        await FallingEdge(dut.i_clk)

    async def idle(self, cycles: int) -> None:
        """Run cycles with no miss."""
        for _ in range(cycles):
            await self.cycle()


@cocotb.test()
async def test_stream_is_confirmed_then_read_ahead(dut: Any) -> None:
    """Misses on consecutive L2 lines start reads up to DISTANCE lines ahead."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x8010_0000
    await bench.cycle(base)  # allocates
    await bench.idle(4)
    assert not bench.reads, f"read before confirmation: {[hex(a) for a in bench.reads]}"
    await bench.cycle(base + L2_LINE)  # confirms
    await bench.idle(20)
    expected = [base + L2_LINE * k for k in range(2, 2 + DISTANCE)]
    assert bench.reads == expected, [hex(a) for a in bench.reads]
    # The stream advances one line: one more read, still DISTANCE ahead.
    await bench.cycle(base + 2 * L2_LINE)
    await bench.idle(20)
    assert bench.reads == expected + [base + L2_LINE * (2 + DISTANCE)], [
        hex(a) for a in bench.reads
    ]


@cocotb.test()
async def test_second_half_of_a_line_leaves_the_stream(dut: Any) -> None:
    """The other 32-byte half of the stream's last line neither confirms nor resets."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x8020_0000
    for addr in (base, base + L1_LINE, base + L2_LINE, base + L2_LINE + L1_LINE):
        await bench.cycle(addr)
    await bench.idle(20)
    assert bench.reads == [base + L2_LINE * k for k in range(2, 2 + DISTANCE)], [
        hex(a) for a in bench.reads
    ]


@cocotb.test()
async def test_reads_stop_at_the_page(dut: Any) -> None:
    """No read leaves the page of the stream's last miss."""
    bench = PrefetchBench(dut)
    await bench.start()
    page = 0x8030_0000
    last = page + PAGE - L2_LINE  # the page's last line
    await bench.cycle(last - 2 * L2_LINE)
    await bench.cycle(last - L2_LINE)
    await bench.idle(20)
    assert bench.reads == [last], [hex(a) for a in bench.reads]
    await bench.cycle(last)
    await bench.idle(20)
    assert bench.reads == [last], "read past the page"


@cocotb.test()
async def test_outstanding_reads_are_capped(dut: Any) -> None:
    """Two streams wait at the request cap and resume as response IDs return."""
    bench = PrefetchBench(dut, resp_delay=200)
    await bench.start()
    base = 0x8040_0000
    for stream in (base, base + 0x10000):
        await bench.cycle(stream)
        await bench.cycle(stream + L2_LINE)
    await bench.idle(80)
    limit = bench.limit
    assert len(bench.reads) == len(bench.pending) == limit
    bench.resp_delay = 3
    await bench.idle(300)
    assert bench.max_outstanding == limit, bench.max_outstanding
    assert bench.reordered and bench.reused_gap
    assert not bench.busy
    assert len(bench.reads) == 2 * DISTANCE, [hex(a) for a in bench.reads]
    assert not bench.pending


@cocotb.test()
async def test_random_misses_read_nothing(dut: Any) -> None:
    """Misses on unrelated lines never confirm a stream."""
    bench = PrefetchBench(dut, ready_pct=70)
    await bench.start()
    rng = random.Random(3)
    seen: set[int] = set()
    for _ in range(400):
        line = 0x8000_0000 + rng.randrange(1 << 16) * L2_LINE * 3
        if any(abs(line - other) == L2_LINE for other in seen):
            continue
        seen.add(line)
        await bench.cycle(line)
    await bench.idle(20)
    assert not bench.reads, [hex(a) for a in bench.reads[:8]]


@cocotb.test()
async def test_interleaved_streams(dut: Any) -> None:
    """Each table entry follows its stream when misses arrive in turn."""
    bench = PrefetchBench(dut, ready_pct=80)
    await bench.start()
    bases = [0x8050_0000 + n * 0x10_0000 for n in range(int(dut.STREAMS.value))]
    for step in range(6):
        for base in bases:
            await bench.cycle(base + step * L2_LINE)
    await bench.idle(60)
    for base in bases:
        ahead = [a for a in bench.reads if base <= a < base + PAGE]
        assert ahead, f"no reads for the stream at {base:#x}"
        assert max(ahead) == base + (5 + DISTANCE) * L2_LINE, [hex(a) for a in ahead]
    assert len(bench.reads) == len(set(bench.reads)), "a line was read twice"


@cocotb.test()
async def test_backward_refills_and_forward_progress(dut: Any) -> None:
    """Nearby backward refills preserve a confirmed stream's frontier."""
    bench = PrefetchBench(dut, ready_pct=70, resp_delay=7)
    await bench.start()
    base = 0x8070_0000
    for line in range(1, 6):
        await bench.cycle(base + line * L2_LINE)
        await bench.idle(30)
    await bench.idle(100)
    expected = [base + k * L2_LINE for k in range(3, 6 + DISTANCE)]
    assert bench.reads == expected

    for _ in range(3):
        await bench.cycle(base + 3 * L2_LINE)
        await bench.cycle(base + 4 * L2_LINE)
        await bench.idle(100)
    if int(dut.IGNORE_BACKWARD.value):
        assert bench.reads == expected, "backward refills repeated the prefetches"
    else:
        assert len(bench.reads) > len(expected), "backward misses did not train"

    before = len(bench.reads)
    await bench.cycle(base + 6 * L2_LINE)
    await bench.idle(100)
    if int(dut.IGNORE_BACKWARD.value) or int(dut.STREAMS.value) >= 4:
        assert bench.reads[before:] == [base + (6 + DISTANCE) * L2_LINE]
    else:
        assert len(bench.reads) == before
        await bench.cycle(base + 7 * L2_LINE)
        await bench.idle(100)
        assert bench.reads[before:] == [
            base + k * L2_LINE for k in range(8, 8 + DISTANCE)
        ]

    before = len(bench.reads)
    lower_page = base - PAGE
    await bench.cycle(lower_page + L2_LINE)
    await bench.cycle(lower_page + 2 * L2_LINE)
    await bench.idle(100)
    assert bench.reads[before:] == [
        lower_page + k * L2_LINE for k in range(3, 3 + DISTANCE)
    ], "a lower address in another page did not train"


@cocotb.test()
async def test_backward_refills_before_confirmation(dut: Any) -> None:
    """A tentative instruction entry survives nearby backward refills."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x80C0_0000
    for line in (20, 18, 19):
        await bench.cycle(base + line * L2_LINE)
        await bench.idle(40)
    if int(dut.IGNORE_BACKWARD.value):
        assert not bench.reads
    else:
        assert bench.reads, "backward data misses did not train"
    await bench.cycle(base + 21 * L2_LINE)
    await bench.idle(100)
    if int(dut.IGNORE_BACKWARD.value):
        assert bench.reads == [
            base + line * L2_LINE for line in range(22, 22 + DISTANCE)
        ]


@cocotb.test()
async def test_backward_distance_boundary(dut: Any) -> None:
    """The filter includes its backward bound and permits training beyond it."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x8080_0000
    frontier = 20
    await bench.cycle(base + (frontier - 1) * L2_LINE)
    await bench.cycle(base + frontier * L2_LINE)
    await bench.idle(40)
    before = len(bench.reads)
    for line in (frontier - BACKWARD_DISTANCE, frontier - BACKWARD_DISTANCE + 1):
        await bench.cycle(base + line * L2_LINE)
    await bench.idle(40)
    if int(dut.IGNORE_BACKWARD.value):
        assert len(bench.reads) == before
    else:
        assert len(bench.reads) > before

    base += PAGE
    await bench.cycle(base + (frontier - 1) * L2_LINE)
    await bench.cycle(base + frontier * L2_LINE)
    await bench.idle(40)
    before = len(bench.reads)
    for line in (frontier - BACKWARD_DISTANCE - 1, frontier - BACKWARD_DISTANCE):
        await bench.cycle(base + line * L2_LINE)
    await bench.idle(40)
    assert bench.reads[before:] == [
        base + k * L2_LINE
        for k in range(
            frontier - BACKWARD_DISTANCE + 1,
            frontier - BACKWARD_DISTANCE + DISTANCE + 1,
        )
    ]


@cocotb.test()
async def test_backward_distance_at_page_end(dut: Any) -> None:
    """Backward refills near a page end preserve instruction entries."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x80B0_0000
    last = PAGE // L2_LINE - 1
    await bench.cycle(base + (last - 2) * L2_LINE)
    await bench.cycle(base + (last - 1) * L2_LINE)
    await bench.idle(40)
    before = len(bench.reads)
    await bench.cycle(base + (last - 4) * L2_LINE)
    await bench.cycle(base + (last - 3) * L2_LINE)
    await bench.idle(40)
    if int(dut.IGNORE_BACKWARD.value):
        assert len(bench.reads) == before
    else:
        assert len(bench.reads) > before


@cocotb.test()
async def test_backward_filter_follows_page_crossing(dut: Any) -> None:
    """A stream crossing a page filters nearby backward refills in that page."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x8090_0000
    for line in range(-2, 3):
        await bench.cycle(base + line * L2_LINE)
        await bench.idle(30)
    before = len(bench.reads)
    await bench.cycle(base)
    await bench.cycle(base + L2_LINE)
    await bench.idle(40)
    if int(dut.IGNORE_BACKWARD.value):
        assert len(bench.reads) == before, "a page crossing lost backward filtering"
    else:
        assert len(bench.reads) > before


@cocotb.test()
async def test_backward_refills_while_request_is_held(dut: Any) -> None:
    """Backward refills preserve a held request and its response identity."""
    bench = PrefetchBench(dut, ready_pct=0, resp_delay=10)
    await bench.start()
    base = 0x80A0_0000
    await bench.cycle(base + 10 * L2_LINE)
    await bench.cycle(base + 11 * L2_LINE)
    await bench.idle(4)
    assert int(dut.o_req_valid.value)
    held = (int(dut.o_req_addr.value), int(dut.o_req_id.value))
    for line in (8, 9, 12, 10, 11):
        await bench.cycle(base + line * L2_LINE)
        assert int(dut.o_req_valid.value)
        assert (int(dut.o_req_addr.value), int(dut.o_req_id.value)) == held
    bench.ready_pct = 100
    await bench.idle(100)
    if int(dut.IGNORE_BACKWARD.value):
        assert bench.reads == [
            base + line * L2_LINE for line in range(12, 13 + DISTANCE)
        ]
    assert not bench.pending


@cocotb.test()
async def test_loads_wait_for_the_enable(dut: Any) -> None:
    """A confirmed stream loads nothing while the enable is clear."""
    bench = PrefetchBench(dut)
    await bench.start()
    base = 0x8060_0000
    await bench.cycle(base)
    await bench.cycle(base + L2_LINE)
    await bench.idle(1)
    assert len(bench.reads) <= 1, [hex(a) for a in bench.reads]
    dut.i_enable.value = 0
    await bench.idle(1)
    held = len(bench.reads)
    await bench.idle(30)
    # A request loaded before the enable cleared still goes out.
    assert len(bench.reads) <= held + 1, [hex(a) for a in bench.reads]
    stopped = len(bench.reads)
    await bench.idle(30)
    assert len(bench.reads) == stopped, [hex(a) for a in bench.reads]
    dut.i_enable.value = 1
    await bench.idle(30)
    assert bench.reads == [base + L2_LINE * k for k in range(2, 2 + DISTANCE)], [
        hex(a) for a in bench.reads
    ]
