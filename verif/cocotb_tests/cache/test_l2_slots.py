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

"""L2 miss-slot parallelism with every port missing at once.

Every upstream port keeps as many reads in flight as it can, each to a line
no cache holds: four L1D readers, two L1I readers, the walker, and three DMA
readers. Each reader's lines take one L2 set of their own, and the L1
readers' lines one L1 set each, so a miss waits only for a free miss slot,
not for another reader's line. The bench reports
cycles per line, the mean number of busy L2 miss slots (the integral of the
L2's miss_outstanding event), the L2's slot-full and conflict stalls, and
for each port its longest wait for one read and the cycle its last reader
finished, in ``results/l2_slots_mshr<N>_wb<M>_mem<latency>.json``. Every
read must return its data, and none may wait more than WAIT_LIMIT cycles.
The extended 8x2 and 16x4 runs seed distinct data for every line, hold the
downstream port while cold misses accumulate, then check that every tagged
response returns and the caches go idle.
"""

import json
import os
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, Lock, ReadOnly

from cocotb_tests.cache.test_frost_cache import (
    BASE_ADDR,
    LINE_BYTES,
    CacheGeometry,
    ReferenceModel,
    _monitor_perf_events,
    _new_perf_counts,
    _setup,
    cache_geometry,
)
from cocotb_tests.cache.test_frost_cache_concurrency import _Collector, _fire
from cocotb_tests.cache.test_frost_cache_dma import LoadQueueStub

SLOTS_BASE = BASE_ADDR + 0xE00000
LINES_PER_READER = 48
# The longest any one read may wait. With four L2 miss slots, a DMA read
# waited 4,277 cycles while the DMA sequencer issued its lowest-numbered
# entry first, which let later reads of other entries overtake it; oldest
# first, the longest wait of any port is 280 cycles.
WAIT_LIMIT = 1000
DOWNSTREAM_HOLD_CYCLES = 32
# (port, local ids it alternates between) for each reader.
READERS = (
    ("up", (0, 4)),
    ("up", (1, 5)),
    ("up", (2, 6)),
    ("up", (3, 7)),
    ("iup", (0, 4)),
    ("iup", (1, 5)),
    ("wup", (0, 1)),
    ("dma", (0, 4)),
    ("dma", (1, 5)),
    ("dma", (2, 6)),
)


def _line(geom: CacheGeometry, reader: int, n: int) -> int:
    """Return reader's n-th line: L2 set `reader`, a new tag each time.

    An L2 way is a multiple of an L1 way, so the reader's lines also share an
    L1 set, a different one for each L1 reader.
    """
    return SLOTS_BASE + n * geom.l2_way_bytes + reader * geom.l2_line


def _seed_line(dut: Any, addr: int) -> int:
    """Write a distinct backing pattern and compute its expected line data."""
    first_word = (addr - BASE_ADDR) // 4
    expected = 0
    for offset in range(LINE_BYTES // 4):
        index = first_word + offset
        word = index ^ 0xD36A_5C91
        dut.main_memory.memory[index].value = word
        expected |= word << (32 * offset)
    return expected


async def _reader(
    dut: Any,
    k: int,
    port: str,
    ids: tuple[int, int],
    col: _Collector,
    lock: Lock,
    clock: _Collector,
    timing: dict[str, dict[str, int]],
    expected: list[int],
) -> None:
    """Read reader k's lines one at a time; track its port's waits in timing.

    A read's wait runs from the cycle it is ready to go, before its port's
    other readers or the port's ready can hold it, to its response.
    """
    geom = cache_geometry(dut)
    port_timing = timing.setdefault(port, {"worst_wait": 0, "finished": 0})
    for n in range(LINES_PER_READER):
        req_id = ids[n % 2]
        addr = _line(geom, k, n)
        asked = clock.cycle
        async with lock:
            await _fire(dut, port, write=False, addr=addr, req_id=req_id)
        _, got = await col.wait_for(req_id)
        port_timing["worst_wait"] = max(port_timing["worst_wait"], clock.cycle - asked)
        assert got == expected[n], (
            f"{port} read id={req_id} @0x{addr:08x}: {got:#x} != {expected[n]:#x}"
        )
    port_timing["finished"] = max(port_timing["finished"], clock.cycle)


@cocotb.test()
async def test_l2_slot_parallelism(dut: Any) -> None:
    """Measure cycles per line and miss-slot use with every port missing."""
    await _setup(dut)
    geom = cache_geometry(dut)
    assert geom.l2_way_bytes // geom.l2_line >= len(READERS), "a reader without a set"
    lq = LoadQueueStub(dut)
    l2 = dut.cache_hierarchy.cluster_cache.l2_cache
    num_mshr = int(l2.NUM_MSHR.value)
    num_wb = int(l2.NUM_WB.value)
    mem_latency = int(dut.MEM_LATENCY.value)
    expected_slots = os.environ.get("FROST_L2_SLOT_GEOMETRY")
    backpressure = expected_slots is not None
    addresses = [
        [_line(geom, k, n) for n in range(LINES_PER_READER)]
        for k in range(len(READERS))
    ]
    if backpressure:
        assert f"{num_mshr}x{num_wb}" == expected_slots and mem_latency == 30, (
            f"expected {expected_slots} at 30 cycles, got "
            f"{num_mshr}x{num_wb} at {mem_latency} cycles"
        )
        expected = [[_seed_line(dut, addr) for addr in group] for group in addresses]
        assert len({line for group in expected for line in group}) == sum(
            len(group) for group in addresses
        ), "distinct requests must produce distinct expected data"
        dut.i_down_hold.value = 1
    else:
        model = ReferenceModel(dut)
        expected = [[model.read_line(addr) for addr in group] for group in addresses]

    counts = _new_perf_counts()
    stop = [False]
    cocotb.start_soon(_monitor_perf_events(dut, counts, stop))
    ports = ("up", "iup", "wup", "dma")
    cols = {port: _Collector(dut, port) for port in ports}
    locks = {port: Lock() for port in ports}
    timing: dict[str, dict[str, int]] = {}

    clock = cols["up"]
    start = clock.cycle
    readers = [
        cocotb.start_soon(
            _reader(
                dut, k, port, ids, cols[port], locks[port], clock, timing, expected[k]
            )
        )
        for k, (port, ids) in enumerate(READERS)
    ]
    held_cycles = peak_held_misses = 0
    if backpressure:
        for _ in range(DOWNSTREAM_HOLD_CYCLES):
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            assert not int(dut.stack_down_req_ready.value), (
                "held memory accepted a fill"
            )
            assert not int(dut.stack_down_resp_valid.value), (
                "held memory returned a fill"
            )
            assert not any(
                int(getattr(dut, f"o_{port}_resp_valid").value) for port in ports
            ), "a cold miss responded during the hold"
            held_cycles += int(dut.stack_down_req_valid.value)
            peak_held_misses = max(peak_held_misses, int(l2.miss_count.value))
        assert held_cycles and 2 <= peak_held_misses <= num_mshr, (
            "the hold did not build up concurrent L2 misses"
        )
        await FallingEdge(dut.i_clk)
        dut.i_down_hold.value = 0

    for reader in readers:
        await reader
    cycles = cols["up"].cycle - start
    stop[0] = True
    await FallingEdge(dut.i_clk)

    if backpressure:
        # Watch long enough for another memory return and reject any extra ID.
        for _ in range(mem_latency + 1):
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            assert not any(
                ids for col in cols.values() for ids in col.pending.values()
            ), "extra or unmatched response ID"
            assert not (
                int(dut.stack_down_req_valid.value)
                or int(dut.stack_down_resp_valid.value)
                or int(l2.miss_count.value)
                or int(l2.wb_valid.value)
                or int(dut.o_fatal_error.value)
            ), "L2 did not quiesce after the last read"

    lines = LINES_PER_READER * len(READERS)
    results = {
        "l2_num_mshr": num_mshr,
        "l2_num_wb": num_wb,
        "mem_latency": mem_latency,
        "lines": lines,
        "cycles": cycles,
        "cycles_per_line": round(cycles / lines, 3),
        "mean_busy_miss_slots": round(counts["l2"]["miss_outstanding"] / cycles, 3),
        "l2_slot_full_stalls": counts["l2"]["slot_full_stall"],
        "l2_conflict_stalls": counts["l2"]["conflict_stall"],
        "worst_wait_cycles": {port: timing[port]["worst_wait"] for port in ports},
        "finish_cycles": {port: timing[port]["finished"] - start for port in ports},
    }
    if backpressure:
        results.update(
            held_request_cycles=held_cycles,
            peak_miss_slots_during_hold=peak_held_misses,
        )
    dut._log.info("L2 SLOTS %s", " ".join(f"{k}={v}" for k, v in results.items()))
    out_dir = os.path.join(os.getcwd(), "results")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(
        out_dir, f"l2_slots_mshr{num_mshr}_wb{num_wb}_mem{mem_latency}.json"
    )
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2)
    for col in cols.values():
        col.stop()
    lq.stop()
    for port in ports:
        worst = timing[port]["worst_wait"]
        assert worst <= WAIT_LIMIT, f"a {port} read waited {worst} cycles"
