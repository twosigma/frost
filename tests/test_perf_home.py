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

"""Shared home lookup service and sampled prefetch admission."""

from dataclasses import replace
import hashlib
import json
from typing import Any

import pytest

from test_perf_memory import advance
from test_perf_model import PERF_MODELING, _load, model


def home(**changes: Any) -> tuple[Any, Any]:
    """Make a home with long enough fills to exercise its admission limit."""
    config = replace(model.ModelConfig(), l2_prefetch=False, **changes)
    config.validate()
    loop = model.EventLoop()
    return loop, model.CpuTopMemoryHierarchy(config, loop).l2


def request(line: int, write: bool = False) -> Any:
    """Request a distinct DDR line without training the stream predictor."""
    return model.Request(0x80000000 + line * 64, write, "test", line, lambda ok: None)


def test_demand_prefetch_and_writeback_share_lookup_service() -> None:
    """Ten CPU cycles per lookup limits all three clients on the same port."""
    loop, cache = home(l2_lookup_interval_cycles=10)
    assert cache.submit(request(0))
    for cycle in range(1, 10):
        advance(loop, cycle - 1)
        assert not cache.prefetch_lookup(0x80000100 // 64, 2)
        assert not cache.submit(request(1, write=True))
    advance(loop, 9)
    assert cache.prefetch_lookup(0x80000100 // 64, 2)
    assert not cache.submit(request(1, write=True))
    advance(loop, 19)
    assert cache.submit(request(1, write=True))


def test_lookup_occupancy_does_not_extend_isolated_response() -> None:
    """Bandwidth is independent of the archived fitted hit latency."""
    results = []
    for interval in (1, 10):
        loop, cache = home(l2_lookup_interval_cycles=interval)
        line, index, tag = cache._set_and_tag(0x80000000)
        cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True)
        completions: list[int] = []
        assert cache.submit(
            model.Request(
                line * 64, False, "test", 0, lambda ok: completions.append(loop.cycle)
            )
        )
        advance(loop, 30)
        results.append(completions)
    assert results == [[10], [10]]


def test_registered_room_delays_both_edges_without_overallocating() -> None:
    """A stale high indication may issue a lookup but cannot spend the reserve."""
    loop, cache = home(l2_mshrs=4, l2_prefetch_room_delay_cycles=2)
    assert not cache.prefetch_room(1)
    advance(loop, 2)
    assert cache.prefetch_room(1)
    for line in range(3):
        assert cache.submit(request(line))
        advance(loop, loop.cycle)
    assert cache.prefetch_room(1)
    assert cache.prefetch_lookup(0x80001000 // 64, 1)
    assert len(cache.mshrs) == 3
    assert cache.stats["prefetch_declined"] == 1
    advance(loop, 7)
    assert not cache.prefetch_room(1)
    status = next(iter(cache.mshrs.values()))
    cache._install_and_respond(status, True)
    assert not cache.prefetch_room(1)
    advance(loop, loop.cycle + 1)
    assert not cache.prefetch_room(1)
    advance(loop, loop.cycle)
    assert cache.prefetch_room(1)


@pytest.mark.parametrize(
    "changes", [{"l2_lookup_interval_cycles": 0}, {"l2_prefetch_room_delay_cycles": -1}]
)
def test_invalid_home_service_configuration(changes: dict[str, int]) -> None:
    """Reject nonsensical service intervals before starting a workload."""
    with pytest.raises(ValueError):
        home(**changes)


def test_sourced_home_calibration_reproduces_stride32() -> None:
    """Keep the measured lookup constraint and its full workload check connected."""
    calibration = _load("tools/board_calibration.py", "board_calibration")
    study = _load("tools/residual_study.py", "residual_study_test")
    directory = PERF_MODELING / "results/vcu118_sync10i"
    manifest, _, config = calibration.load_set(directory)
    capture = json.loads((directory / "home_lookup.json").read_text())
    cases = study.experiments(manifest, capture)
    assert capture["interval_cycles"] == [5] * 11
    assert cases["lookup_and_room"] == {
        "l2_lookup_interval_cycles": 10,
        "l2_prefetch_room_delay_cycles": 2,
    }
    trial = calibration.model.with_config(
        config, config.name, **cases["lookup_and_room"]
    )
    assert trial.l2_data_cycles == config.l2_data_cycles == 39
    assert trial.ddr == config.ddr
    actual = calibration.run_kernel(trial, "stride_32", manifest["clocks_mhz"]["cpu"])
    stored = json.loads((directory / "residual_study.json").read_text())
    expected = next(
        p
        for p in stored["cases"]["lookup_and_room"]["points"]
        if p["name"] == "stride_32"
    )
    assert actual["figure"] == pytest.approx(expected["figure"])
    assert actual["l2"] == expected["l2"]
    assert actual["prefetcher"] == expected["prefetcher"]
    for name, digest in stored["sources"].items():
        assert (
            hashlib.sha256((PERF_MODELING / name).read_bytes()).hexdigest() == digest
        ), name
    wrong_capture = {**capture, "rtl_commit": "another-revision"}
    with pytest.raises(ValueError, match="revisions differ"):
        study.experiments(manifest, wrong_capture)
