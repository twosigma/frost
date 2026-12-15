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

"""Measure tagged DMA throughput and latency with frost_cache_test_harness.

Report cycles per line, mean and maximum latency, and time in each sequencer
phase; no performance limit is asserted. The load-queue stub delays admit
and invalidation by one cycle. Results include geometry and memory latency
in ``results/dma_envelope_lock<N>_mem<latency>_l2_<KiB>k.json``.

``write_l2_only`` requires an L2 larger than twice the L1D, so the reads that
evict its lines from the L1D leave them in the L2; every DMA write must then
hit L2.
``write_beyond_l2`` requires a stream at least four times the L2 size.
"""

import json
import os
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge

from cocotb_tests.cache.line_scoreboard import drained

from cocotb_tests.cache.test_frost_cache import (
    ALIAS_BASE,
    BASE_ADDR,
    LINE_BYTES,
    RESP_TIMEOUT_CYCLES,
    _line_transaction,
    _perf_field,
    _setup,
    cache_geometry,
)
from cocotb_tests.cache.test_frost_cache_concurrency import _fire
from cocotb_tests.cache.test_frost_cache_dma import FULL, LoadQueueStub, _pattern

STREAM_LINES = 64
BIG_LINES = 512
DEPTHS = (1, 2, 3, 4, 6, 8)
PHASES = ("FREE", "ADMIT", "PROBE", "PROBE_WAIT", "INVAL", "ISSUE", "RESP")
# Everything stays inside the harness's memory model. At the registry's
# 128 KiB L1D, the flood's lines occupy the bottom 2 MiB (16 tags of one L1D
# set), the 64-line streams take 4 KiB regions above that, and the 512-line
# streams take 16 KiB regions above those. write_l2_only's eviction reads
# come from the cache benches' alias region.
FLOOD_REGION = BASE_ADDR
SMALL_BASE = BASE_ADDR + 0x200000
SMALL_STRIDE = 0x1000
BIG_BASE = BASE_ADDR + 0x300000
BIG_STRIDE = 0x4000


class _PhaseSampler:
    """Accumulate per-phase sequencer entries and L2 hits and misses, per cycle."""

    def __init__(self, dut: Any) -> None:
        self._dut = dut
        self._seq = dut.cache_hierarchy.cluster_cache.dma_sequencer
        self.num_lock = int(self._seq.NUM_LOCK.value)
        self.counts = [0] * len(PHASES)
        self.l2_hits = 0
        self.l2_misses = 0
        self.active = False
        self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        while True:
            await FallingEdge(self._seq.i_clk)
            if not self.active:
                continue
            for k in range(self.num_lock):
                state = int(self._seq.state_q[k].value)
                self.counts[state] += 1
            self.l2_hits += _perf_field(self._dut, "l2", "hit")
            self.l2_misses += _perf_field(self._dut, "l2", "miss")

    def reset(self) -> None:
        """Clear the accumulated counts."""
        self.counts = [0] * len(PHASES)
        self.l2_hits = 0
        self.l2_misses = 0

    def stop(self) -> None:
        """Stop sampling."""
        self._task.cancel()


class _DmaStream:
    """Issue DMA requests keeping up to `depth` in flight; record timings."""

    def __init__(self, dut: Any, depth: int) -> None:
        self._dut = dut
        self.depth = depth
        self.cycle = 0
        self.outstanding: dict[int, int] = {}  # id -> issue cycle
        self.latencies: list[int] = []
        self.first_fire = -1
        self.last_resp = -1
        self._free = list(range(8))
        self._task = cocotb.start_soon(self._collect())

    async def _collect(self) -> None:
        dut = self._dut
        while True:
            await RisingEdge(dut.i_clk)
            self.cycle += 1
            if int(dut.o_dma_resp_valid.value) == 1:
                rid = int(dut.o_dma_resp_id.value)
                assert rid in self.outstanding, f"response for id {rid} not outstanding"
                self.latencies.append(self.cycle - self.outstanding.pop(rid))
                self.last_resp = self.cycle
                self._free.append(rid)
            if dut.i_dma_req_valid.value and dut.o_dma_req_ready.value:
                rid = int(dut.i_dma_req_id.value)
                assert rid not in self.outstanding and rid not in self._free
                self.outstanding[rid] = self.cycle
                if self.first_fire < 0:
                    self.first_fire = self.cycle

    async def run(self, requests: list[tuple[bool, int, int, int]]) -> None:
        """Issue (write, addr, wdata, wstrb) requests and wait for every response."""
        dut = self._dut
        for write, addr, wdata, wstrb in requests:
            for _ in range(RESP_TIMEOUT_CYCLES):
                if len(self.outstanding) < self.depth and self._free:
                    break
                await FallingEdge(dut.i_clk)
            else:
                raise AssertionError("DMA stream stalled waiting for a free slot")
            rid = self._free.pop(0)
            await _fire(
                dut, "dma", write=write, addr=addr, req_id=rid, wdata=wdata, wstrb=wstrb
            )
        for _ in range(RESP_TIMEOUT_CYCLES):
            if not self.outstanding:
                break
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError("DMA stream never drained")

    def stop(self) -> None:
        """Stop collecting responses."""
        assert not self.outstanding and len(self._free) == 8
        self._task.cancel()


def _l1_alias(dut: Any) -> int:
    """Return the L1D size: +size is the same set with another tag."""
    return int(dut.L1_CACHE_BYTES.value)


def _l2_holds_l1_evictions(dut: Any) -> bool:
    """Report whether write_l2_only's eviction reads leave its lines in the L2.

    The reads take other L2 sets than the lines, and an L2 more than twice the
    L1D holds the stream beside them.
    """
    return int(dut.L2_CACHE_BYTES.value) > 2 * _l1_alias(dut)


def _stream_beyond_l2(dut: Any) -> bool:
    """Report whether the 512-line stream is at least four times the L2."""
    return BIG_LINES * LINE_BYTES >= 4 * int(dut.L2_CACHE_BYTES.value)


async def _cpu_touch(dut: Any, addrs: list[int], *, write: bool) -> None:
    """Make the data side read or write each line (resident clean or dirty)."""
    for i, addr in enumerate(addrs):
        if write:
            await _line_transaction(
                dut, write=True, addr=addr, wdata=_pattern(200 + i), wstrb=FULL
            )
        else:
            await _line_transaction(dut, write=False, addr=addr)


async def _evict_l1d(dut: Any, addrs: list[int]) -> None:
    """Push the given lines out of the L1D, keeping them in the L2.

    After a line's last access, 2 * ways - 1 reads of other lines of its L1D
    set evict it. The reads come from the alias region, one L1D way apart,
    in other L2 sets than the line; reusing them for every line and depth
    is fine, since cached ones count too.
    """
    geom = cache_geometry(dut)
    for addr in addrs:
        offset = addr % geom.l1d_way_bytes
        reads = 0
        k = 0
        while reads < geom.evicting_misses(geom.l1d_ways):
            alias = ALIAS_BASE + k * geom.l1d_way_bytes + offset
            k += 1
            if geom.l2_set(alias) == geom.l2_set(addr):
                continue
            await _line_transaction(dut, write=False, addr=alias)
            reads += 1


def _region(index: int) -> int:
    return SMALL_BASE + index * SMALL_STRIDE


def _write_stream(base: int, wstrb: int = FULL) -> list[tuple[bool, int, int, int]]:
    return [
        (True, base + i * LINE_BYTES, _pattern(i), wstrb) for i in range(STREAM_LINES)
    ]


def _read_stream(base: int) -> list[tuple[bool, int, int, int]]:
    return [(False, base + i * LINE_BYTES, 0, 0) for i in range(STREAM_LINES)]


async def _measure(
    dut: Any,
    sampler: _PhaseSampler,
    name: str,
    depth: int,
    requests: list[tuple[bool, int, int, int]],
    results: dict[str, Any],
) -> tuple[int, int]:
    """Run, log and record one stream at one depth; return its L2 hits and misses."""
    stream = _DmaStream(dut, depth)
    sampler.reset()
    sampler.active = True
    await stream.run(requests)
    sampler.active = False
    stream.stop()
    n = len(requests)
    total = stream.last_resp - stream.first_fire + 1
    per_line = total / n
    mean_lat = sum(stream.latencies) / n
    max_lat = max(stream.latencies)
    phases = {PHASES[i]: round(sampler.counts[i] / n, 2) for i in range(1, len(PHASES))}
    dut._log.info(
        "ENVELOPE %-16s depth=%d  cycles/line=%6.2f  lat mean=%6.1f max=%4d  "
        "L2 hit=%d miss=%d  %s",
        name,
        depth,
        per_line,
        mean_lat,
        max_lat,
        sampler.l2_hits,
        sampler.l2_misses,
        " ".join(f"{k}={v}" for k, v in phases.items()),
    )
    results.setdefault(name, {})[str(depth)] = {
        "cycles_per_line": round(per_line, 3),
        "latency_mean": round(mean_lat, 2),
        "latency_max": max_lat,
        "l2_hits": sampler.l2_hits,
        "l2_misses": sampler.l2_misses,
        "phase_residence": phases,
    }
    return sampler.l2_hits, sampler.l2_misses


async def _flood(dut: Any, stop: list[bool]) -> None:
    """Data-side miss stream: thrash one set with many tags, dirty victims."""
    n = 0
    alias = _l1_alias(dut)
    while not stop[0]:
        addr = FLOOD_REGION + (n % 16) * alias
        await _line_transaction(
            dut, write=True, addr=addr, wdata=_pattern(n), wstrb=FULL
        )
        n += 1


@cocotb.test()
@drained
async def test_dma_envelope(dut: Any) -> None:
    """Measure DMA-port cycles per line across scenarios and producer depths."""
    await _setup(dut)
    lq = LoadQueueStub(dut, admit_delay=1, inval_delay=1)
    sampler = _PhaseSampler(dut)
    num_lock = sampler.num_lock
    mem_latency = int(dut.MEM_LATENCY.value)
    l1_bytes = _l1_alias(dut)
    l2_bytes = int(dut.L2_CACHE_BYTES.value)
    l2_only = _l2_holds_l1_evictions(dut)
    beyond_l2 = _stream_beyond_l2(dut)
    dut._log.info(
        "ENVELOPE NUM_DMA_LOCK=%d MEM_LATENCY=%d L1D=%d L2=%d stream=%d lines",
        num_lock,
        mem_latency,
        l1_bytes,
        l2_bytes,
        STREAM_LINES,
    )
    skipped = [
        name
        for name, runs in (("write_l2_only", l2_only), ("write_beyond_l2", beyond_l2))
        if not runs
    ]
    if skipped:
        dut._log.info("ENVELOPE geometry skips %s", ", ".join(skipped))
    results: dict[str, Any] = {
        "num_dma_lock": num_lock,
        "mem_latency": mem_latency,
        "l1_cache_bytes": l1_bytes,
        "l2_cache_bytes": l2_bytes,
        "stream_lines": STREAM_LINES,
        "skipped_scenarios": skipped,
    }
    region = 0

    for depth in DEPTHS:
        # 1. Full-line writes to lines no cache holds.
        base = _region(region)
        region += 1
        await _measure(
            dut, sampler, "write_absent", depth, _write_stream(base), results
        )

        # 2. Lines clean in the L1D (read by the data side first).
        base = _region(region)
        region += 1
        addrs = [base + i * LINE_BYTES for i in range(STREAM_LINES)]
        await _cpu_touch(dut, addrs, write=False)
        await _measure(
            dut, sampler, "write_clean_l1d", depth, _write_stream(base), results
        )

        # 3. Lines dirty in the L1D (written by the data side first).
        base = _region(region)
        region += 1
        addrs = [base + i * LINE_BYTES for i in range(STREAM_LINES)]
        await _cpu_touch(dut, addrs, write=True)
        await _measure(
            dut, sampler, "write_dirty_l1d", depth, _write_stream(base), results
        )

        # 4. Lines the L2 holds but the L1D does not: read, then evicted from
        # the L1D by reads that keep them in a large enough L2.
        base = _region(region)
        region += 1
        if l2_only:
            addrs = [base + i * LINE_BYTES for i in range(STREAM_LINES)]
            await _cpu_touch(dut, addrs, write=False)
            await _evict_l1d(dut, addrs)
            hits, misses = await _measure(
                dut, sampler, "write_l2_only", depth, _write_stream(base), results
            )
            # The L2 counts each DMA write as one hit or one miss, and other
            # traffic in the window can only add to the counts, so no miss and
            # at least a hit per line mean every DMA write hit.
            assert misses == 0 and hits >= STREAM_LINES, (
                "write_l2_only: not every DMA write hit in the L2 "
                f"({STREAM_LINES} writes; L2 hits {hits}, misses {misses})"
            )

        # 5. Partial-strobe writes to absent lines: the L2 fetches the line.
        base = _region(region)
        region += 1
        await _measure(
            dut,
            sampler,
            "write_partial_abs",
            depth,
            _write_stream(base, wstrb=FULL & ~0x3),
            results,
        )

        # 6. Reads of absent lines and of lines dirty in the L1D (the TX path).
        base = _region(region)
        region += 1
        await _measure(dut, sampler, "read_absent", depth, _read_stream(base), results)
        base = _region(region)
        region += 1
        addrs = [base + i * LINE_BYTES for i in range(STREAM_LINES)]
        await _cpu_touch(dut, addrs, write=True)
        await _measure(
            dut, sampler, "read_dirty_l1d", depth, _read_stream(base), results
        )

        # 7. Full-line writes to absent lines under a data-side miss flood.
        base = _region(region)
        region += 1
        stop = [False]
        flood_task = cocotb.start_soon(_flood(dut, stop))
        for _ in range(40):
            await FallingEdge(dut.i_clk)
        await _measure(
            dut, sampler, "write_under_flood", depth, _write_stream(base), results
        )
        stop[0] = True
        await flood_task

        # 8. A stream four times the harness L2 (4 KiB = 128 lines).
        if beyond_l2:
            base = BIG_BASE + DEPTHS.index(depth) * BIG_STRIDE
            big = [
                (True, base + i * LINE_BYTES, _pattern(i), FULL)
                for i in range(BIG_LINES)
            ]
            await _measure(dut, sampler, "write_beyond_l2", depth, big, results)

    sampler.stop()
    lq.stop()
    out_dir = os.path.join(os.getcwd(), "results")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(
        out_dir,
        f"dma_envelope_lock{num_lock}_mem{mem_latency}_l2_{l2_bytes // 1024}k.json",
    )
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2)
    dut._log.info("ENVELOPE results written to %s", path)
