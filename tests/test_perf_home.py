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

from test_perf_memory import HeldLower, advance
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
    advance(loop, loop.cycle)
    assert not cache.prefetch_room(1)
    advance(loop, loop.cycle)
    assert cache.prefetch_room(1)


@pytest.mark.parametrize(
    "changes",
    [
        {"l2_lookup_interval_cycles": 0},
        {"l2_prefetch_room_delay_cycles": -1},
        {"l2_clock_cycles": 0},
    ],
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
        "l2_clock_cycles": 2,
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


def test_refused_miss_leaves_lookup_port_available() -> None:
    """MSHR backpressure does not block a same-cycle resident or prefetch lookup."""
    loop, cache = home(l2_mshrs=1, l2_lookup_interval_cycles=10)
    assert cache.submit(request(0))
    advance(loop, 9)
    assert not cache.submit(request(1))
    assert cache._last_accept_cycle == 0
    assert cache.prefetch_lookup(0x80000000 // 64, 0)
    assert cache.stats["prefetch_in_flight"] == 1
    assert len(cache.mshrs) == 1


@pytest.mark.parametrize("source,slot", [("l1d", 1), ("store", 0)])
def test_l1d_victim_put_waits_for_grant_installation(source: str, slot: int) -> None:
    """A blocked PutM cannot precede GetS/GetM or lose its frozen victim after install."""
    loop = model.EventLoop()

    class Lower:
        def __init__(self) -> None:
            self.allow_put = False
            self.accepted: list[Any] = []
            self.put_offers: list[int] = []

        def submit(self, req: Any) -> bool:
            if req.is_write:
                self.put_offers.append(loop.cycle)
                if not self.allow_put:
                    return False
            elif loop.cycle < 5:
                return False
            self.accepted.append(req)
            return True

    lower = Lower()
    cache = model.CoherentL1d(loop, lower, model.ModelConfig())
    victim_address = 0x80000000
    _, index, tag = cache._set_and_tag(victim_address)
    cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True, dirty=True)
    address = victim_address + cache.sets_count * cache.line_bytes
    primary = model.Request(address, source == "store", source, 0, lambda ok: None)
    status = cache._allocate_miss(primary, address // cache.line_bytes, index, 0, slot)
    assert status is not None and status.wb_slot is not None
    if source == "store":
        cache.records.append(
            model.StoreRecord(status.line_address, status=status, sealed=True)
        )
    advance(loop, 20)
    assert len(lower.accepted) == 1
    assert lower.accepted[0].request_id.kind == "fill"
    assert not lower.put_offers
    lower.accepted[0].complete(True)
    advance(loop, 25)
    assert not lower.put_offers  # a buffered grant alone does not freeze a victim
    assert cache._start_grant()
    freeze = loop.cycle + cache.lookup_cycles + cache.data_cycles + 1
    advance(loop, freeze - 1)
    assert not lower.put_offers
    advance(loop, cache.busy_until + 5)
    assert lower.put_offers[0] == freeze
    assert status.line_address not in cache.mshrs
    assert status.wb_slot in cache._used_wb_slots
    assert cache._wb_holds(victim_address // cache.line_bytes)
    lower.allow_put = True
    advance(loop, loop.cycle + 10)
    assert [req.request_id.kind for req in lower.accepted] == ["fill", "writeback"]
    put = lower.accepted[-1]
    assert put.address == victim_address
    assert status.wb_slot in cache._used_wb_slots
    put.complete(True)
    assert not cache._used_wb_slots
    assert not cache._wb_holds(victim_address // cache.line_bytes)


def test_prefetch_runs_on_home_edges_and_ignores_subcycle_room_dips() -> None:
    """Training, pump and room admission use the same two-CPU-cycle clock."""
    config = replace(
        model.ModelConfig(),
        l2_mshrs=4,
        l2_clock_cycles=2,
        l2_prefetch_room_delay_cycles=2,
    )
    loop = model.EventLoop()
    memory = model.CpuTopMemoryHierarchy(config, loop)
    cache, pf = memory.l2, memory.prefetcher
    cache.lower = HeldLower()
    trained: list[int] = []
    pumped: list[int] = []
    issued: list[int] = []
    train, pump, lookup = pf._train, pf._pump, cache.prefetch_lookup

    def observe_train(line: int) -> None:
        trained.append(loop.cycle)
        train(line)

    def observe_pump() -> None:
        pumped.append(loop.cycle)
        pump()

    def observe_lookup(line: int, reserve: int) -> bool:
        accepted = lookup(line, reserve)
        if accepted:
            issued.append(loop.cycle)
        return accepted

    pf._train, pf._pump, cache.prefetch_lookup = (
        observe_train,
        observe_pump,
        observe_lookup,
    )
    pf.observe(0x80000000 // 64)
    advance(loop, 0)
    pf.observe(0x80000040 // 64)  # accepted between home edges
    advance(loop, 20)
    assert trained == [2, 4]
    assert issued == [6, 8, 10]
    assert all(cycle % 2 == 0 for cycle in pumped)
    assert len(pumped) == len(set(pumped))
    assert len(cache.mshrs) == 3
    assert cache.stats["prefetch_declined"] == 0
    # Free at CPU cycle 21 and restore at edge 22: neither sampled edge
    # observes a count below three, so this is not another prefetch credit.
    cache._install_and_respond(next(iter(cache.mshrs.values())), True)
    advance(loop, 21)
    assert cache.submit(request(100))
    advance(loop, 30)
    assert issued == [6, 8, 10]
    assert pf.stats["room_stall"] > 0
    assert len(cache.mshrs) == 3


@pytest.mark.parametrize("bad_ratio", [True, False])
def test_study_rejects_incompatible_clock_or_lookup_capture(bad_ratio: bool) -> None:
    """Do not derive a CPU service interval from an invalid capture or ratio."""
    calibration = _load("tools/board_calibration.py", "board_calibration")
    study = _load("tools/residual_study.py", "residual_study_validation_test")
    directory = PERF_MODELING / "results/vcu118_sync10i"
    manifest, _, _ = calibration.load_set(directory)
    capture = json.loads((directory / "home_lookup.json").read_text())
    if bad_ratio:
        manifest["clocks_mhz"]["l2_home"] = 120
        message = "integral CPU/home ratio"
    else:
        capture["interval_cycles"][-1] = 6
        message = "constant service interval"
    with pytest.raises(ValueError, match=message):
        study.experiments(manifest, capture)
