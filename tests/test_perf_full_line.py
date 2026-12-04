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

"""Full-line acquisition traffic and the conditions that retain a memory read."""

import dataclasses
import json
from pathlib import Path

from typing import Any

import pytest

from test_perf_model import model, _load

BASE = 0x80000000


def hierarchy(**changes: Any) -> tuple[Any, Any]:
    """Start a cold hierarchy with the current full-line protocol enabled."""
    profile = (
        Path(__file__).resolve().parents[1]
        / "perf-modeling/configs/l1d_full_line_experiment.json"
    )
    cfg = dataclasses.replace(model.load_config(profile), l2_prefetch=False, **changes)
    loop = model.EventLoop()
    return model.CpuTopMemoryHierarchy(cfg, loop), loop


def drain(memory: Any, loop: Any) -> None:
    """Drain acquisitions, records, probes and frozen writebacks."""
    for _ in range(20000):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        loop.cycle += 1
        if not (
            any(memory.l1d.occupancy().values())
            or any(memory.l2.occupancy().values())
            or memory.l2._home_live
            or memory.l2._engine_count
            or memory.axi.inflight
        ):
            return
    raise AssertionError("full-line hierarchy did not drain")


def put_line(cache: Any, address: int = BASE) -> None:
    """Supply all bytes in two adjacent records before controller selection."""
    for off in range(0, 64, 8):
        cache.push_store(address + off, 8, True)


def test_complete_line_allocates_without_read_and_releases_both_sectors() -> None:
    """One GetMZero owns both installations, then relinquishes its identity."""
    memory, loop = hierarchy()
    put_line(memory.l1d)
    drain(memory, loop)
    assert memory.controller.stats["reads"] == 0
    assert memory.l1d.stats["getm_zero"] == 1
    assert memory.l1d.stats["twin_installations"] == 1
    assert memory.l2.stats["zero_fills"] == 1
    for addr in (BASE, BASE + 32):
        _, index, tag = memory.l1d._set_and_tag(addr)
        way = memory.l1d._find(index, tag)
        assert way is not None and memory.l1d._ways(index)[way].dirty
    assert memory.l1d._twin_parent is None


@pytest.mark.parametrize(
    "offsets",
    [
        list(range(0, 56, 8)),
        [0] * 8,
        list(range(32, 64, 8)) + list(range(0, 32, 8)),
        list(range(0, 32, 8)) + list(range(64, 96, 8)),
    ],
)
def test_partial_repeated_reversed_and_nonadjacent_stores_keep_reads(
    offsets: list[int],
) -> None:
    """Contributor count and total byte count do not imply a complete pair."""
    memory, loop = hierarchy()
    for off in offsets:
        memory.l1d.push_store(BASE + off, 8, True)
    drain(memory, loop)
    assert memory.controller.stats["reads"] > 0
    assert memory.l1d.stats["getm_zero"] == 0


@pytest.mark.parametrize("owner", ["endpoint", "writeback", "older"])
def test_upper_owner_excludes_no_read_acquisition(owner: str) -> None:
    """An outstanding upper image prevents replacing it through a zero grant."""
    memory, _ = hierarchy()
    cache = memory.l1d
    if owner == "older":
        cache.push_store(BASE + 32)
    put_line(cache)
    lower = next(r for r in cache.records if r.line_address == BASE // 32)
    if owner == "endpoint":
        cache._endpoint_lines[1] = BASE // 32 + 1
    elif owner == "writeback":
        cache._wb_lines[0] = BASE // 32 + 1
    assert cache._pair_partner(lower) is None


def test_gather_and_pair_windows_expire_without_more_writes() -> None:
    """A partial stream cannot wait indefinitely for bytes the SQ will not send."""
    memory, loop = hierarchy()
    cache = memory.l1d
    cache.push_store(BASE, 8, True)
    assert cache._gather_hold(0)
    loop.cycle = 3
    assert not cache._gather_hold(0)
    for off in (8, 16, 24, 32):
        cache.push_store(BASE + off, 8, True)
    assert cache._gather_hold(0)
    loop.cycle += 12
    assert not cache._gather_hold(0)
    drain(memory, loop)
    assert memory.controller.stats["reads"] == 1


def test_pair_replaces_dirty_victims_without_losing_writeback_credit() -> None:
    """Suppress the new line's read, while preserving both dirty sector victims."""
    memory, loop = hierarchy(l1d_bytes=64, l1d_ways=1, l2_bytes=4096, l2_ways=1)
    put_line(memory.l1d, BASE)
    drain(memory, loop)
    put_line(memory.l1d, BASE + 256)
    drain(memory, loop)
    assert memory.controller.stats["reads"] == 0
    assert memory.l1d.stats["twin_installations"] == 2
    assert memory.l1d.stats["writebacks_completed"] >= 2


def test_full_line_write_matches_native_capture_read_count() -> None:
    """The accepted 8,192-line write emits one startup read, not one per line."""
    tool = _load("tools/memory_service_calibration.py", "full_line_service_test")
    witness = tool.store_witness([41], True, 0)[0]
    path = (
        Path(__file__).resolve().parents[1]
        / "perf-modeling/results/x3_copy_pair/measurements.jsonl"
    )
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    observed = [
        tool.measures(row)["memory_reads_per_unit"]
        for row in rows
        if row["kernel"] == "write_clean"
    ]
    assert len(observed) == 5
    assert witness["memory_reads"] == 1
    assert witness["reads_per_written_line"] == 1 / 8192
    assert min(observed) <= witness["reads_per_written_line"] <= max(observed)
    assert not any(witness["drained_l1d_occupancy"].values())
    assert not any(witness["drained_l2_occupancy"].values())


def test_store_lookahead_excludes_live_owner_until_release() -> None:
    """An installed store still owns its home set until its endpoint takes U."""
    memory, _ = hierarchy(l2_bytes=256, l2_ways=1)
    cache = memory.l1d
    cache.push_store(BASE + 64)
    cache.push_store(BASE + 256)
    cache._endpoint_lines[2] = BASE // 32
    cache._store_endpoints.add(2)
    assert not cache._store_candidates()
    cache._store_endpoints.clear()
    assert cache._store_candidates()
