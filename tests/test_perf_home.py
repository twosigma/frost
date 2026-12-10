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
import importlib.util
import json
from pathlib import Path
import random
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


def test_store_stream_keeps_lookahead_under_writeback_pressure() -> None:
    """A constrained lookup port must not cure artificial acquisition starvation."""
    calibration = _load("tools/board_calibration.py", "board_store_calibration")
    study = _load("tools/residual_study.py", "residual_store_study")
    directory = PERF_MODELING / "results/vcu118_sync10i"
    manifest, _, config = calibration.load_set(directory)
    capture = json.loads((directory / "home_lookup.json").read_text())
    cases = study.experiments(manifest, capture)
    stored = json.loads((directory / "residual_study.json").read_text())
    rates = []
    for case in ("baseline", "lookup_and_room"):
        trial = calibration.model.with_config(config, config.name, **cases[case])
        run = calibration.run_kernel(
            trial, "stream_write", manifest["clocks_mhz"]["cpu"]
        )
        assert run["l1d"]["store_lookaheads"] >= run["l1d"]["store_acquisitions"] - 2
        assert run["prefetcher"]["streams_allocated"] == 2
        assert run["l2"].get("writeback_backpressure", 0) == 0
        expected = next(
            p
            for p in stored["cases"][case]["points"]
            if p["name"] == "sequential_write"
        )
        assert run["figure"] == pytest.approx(expected["figure"])
        rates.append(run["figure"])
    assert rates[1] < rates[0]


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
    assert status is not None
    assert (status.wb_slot is not None) == (slot == 0)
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
    assert status.wb_slot is not None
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


@pytest.mark.parametrize("source", ["l1d", "store_lookahead"])
@pytest.mark.parametrize("dirty", [False, True])
def test_nonzero_endpoint_takes_writeback_credit_only_at_grant(
    source: str, dirty: bool
) -> None:
    """Even a clean nonzero grant waits for credit; its acquisition needs none."""
    loop, lower = model.EventLoop(), HeldLower()
    cache = model.CoherentL1d(loop, lower, model.ModelConfig())
    victim = 0x80000000
    _, index, tag = cache._set_and_tag(victim)
    cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True, dirty=dirty)
    cache._used_wb_slots.update((0, 1))
    address = victim + cache.sets_count * cache.line_bytes
    req = model.Request(
        address, source == "store_lookahead", source, 0, lambda ok: None
    )
    status = cache._allocate_miss(req, address // cache.line_bytes, index, 0, 1)
    assert status is not None and status.wb_slot is None
    assert status.waiting_for_wb == dirty
    assert cache._used_wb_slots == {0, 1}
    assert cache.stats["writeback_backpressure"] == 0
    if source == "store_lookahead":
        cache.records.append(model.StoreRecord(status.line_address, status=status))
    advance(loop, 5)
    assert len(lower.requests) == 1
    assert lower.requests[0].request_id.kind == "fill"
    lower.requests[0].complete(True)
    before_busy = cache.busy_until
    assert not cache._start_grant()
    assert cache.busy_until == before_busy and status in cache.grants
    assert status.wb_slot is None and len(lower.requests) == 1
    cache._used_wb_slots.remove(0)  # an older PutM is acknowledged
    assert cache._start_grant()
    assert status.wb_slot == (0 if dirty else None)
    advance(loop, cache.busy_until + 5)
    assert status.line_address not in cache.mshrs
    if dirty:
        put = lower.requests[-1]
        assert put.request_id.kind == "writeback" and put.address == victim
        assert cache._used_wb_slots == {0, 1}
        put.complete(True)
    else:
        assert len(lower.requests) == 1
    assert cache._used_wb_slots == {1}


@pytest.mark.parametrize("dirty", [False, True])
def test_zero_endpoint_reserves_credit_through_installation(dirty: bool) -> None:
    """Zero needs credit before Acquire and holds it even if PutM acks early."""
    loop, lower = model.EventLoop(), HeldLower()
    cache = model.CoherentL1d(loop, lower, model.ModelConfig())
    victim = 0x80000000
    _, index, tag = cache._set_and_tag(victim)
    cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True, dirty=dirty)
    cache._used_wb_slots.update((0, 1))
    address = victim + cache.sets_count * cache.line_bytes
    req = model.Request(address, True, "store", 0, lambda ok: None)
    assert cache._allocate_miss(req, address // cache.line_bytes, index, 0, 0) is None
    assert cache._ways(index)[0].valid and not cache.mshrs
    cache._used_wb_slots.remove(0)
    status = cache._allocate_miss(req, address // cache.line_bytes, index, 0, 0)
    assert status is not None and status.wb_slot == 0
    cache.records.append(model.StoreRecord(status.line_address, status=status))
    advance(loop, 5)
    lower.requests[0].complete(True)
    assert cache._start_grant()  # its reserved credit suffices with both slots busy
    if dirty:
        advance(loop, loop.cycle + cache.lookup_cycles + cache.data_cycles + 1)
        put = lower.requests[-1]
        assert put.request_id.kind == "writeback"
        put.complete(True)
        assert cache._used_wb_slots == {0, 1}
        assert not cache._wb_holds(victim // cache.line_bytes)
    advance(loop, cache.busy_until + 5)
    assert cache._used_wb_slots == {1}
    assert cache.stats["writebacks_completed"] == int(dirty)


@pytest.mark.parametrize("shared", [False, True])
def test_pending_head_store_yields_to_lookahead_until_writeback_credit(
    shared: bool,
) -> None:
    """A blocked head pays one lookup, yields to a younger store, then retries."""
    loop, lower = model.EventLoop(), HeldLower()
    cache = model.CoherentL1d(loop, lower, model.ModelConfig())
    address = 0x80000000
    _, index, tag = cache._set_and_tag(address)
    if shared:
        cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True)
    cache.push_store(address)
    cache.push_store(address + 64)
    head, younger = cache.records
    cache._used_wb_slots.update((0, 1))

    cache.step_after_loads()
    assert head.pending_miss and head.status is None
    assert cache.busy_until == cache.lookup_cycles
    assert cache.stats["controller_busy_cycles"] == cache.lookup_cycles
    assert cache.stats["writeback_backpressure"] == 1
    advance(loop, cache.busy_until - 1)
    before_busy, before_stats = cache.busy_until, dict(cache.stats)
    assert not cache._start_store()
    assert cache.busy_until == before_busy and dict(cache.stats) == before_stats

    cache.step_after_loads()
    assert head.status is None
    assert younger.status is not None and younger.status.slot != 0
    assert younger.status.wb_slot is None and not younger.pending_miss
    assert cache.stats["store_lookaheads"] == 1
    assert cache._used_wb_slots == {0, 1}
    advance(loop, cache.busy_until - 1)
    assert len(lower.requests) == 1
    assert lower.requests[0].address == address + 64
    before_busy, before_stats = cache.busy_until, dict(cache.stats)
    for _ in range(3):
        cache.step_after_loads()
        assert cache.busy_until == before_busy and dict(cache.stats) == before_stats
        advance(loop, loop.cycle)

    cache._used_wb_slots.remove(0)  # an older PutM is acknowledged
    cache.step_after_loads()
    status = cache.records[0].status
    assert status is not None and status.slot == 0
    assert status.wb_slot == 0
    assert cache.busy_until == loop.cycle + cache.lookup_cycles + 1
    assert cache.stats["store_acquisitions"] == 1
    assert cache.stats["writeback_backpressure"] == 1
    assert cache._used_wb_slots == {0, 1}
    advance(loop, cache.busy_until - 1)
    assert [req.address for req in lower.requests] == [address + 64, address]


def test_zero_endpoint_upgrade_releases_unused_writeback_credit() -> None:
    """A Shared-to-Modified acquisition reserves zero's credit without a PutM."""
    loop, lower = model.EventLoop(), HeldLower()
    cache = model.CoherentL1d(loop, lower, model.ModelConfig())
    address = 0x80000000
    line, index, tag = cache._set_and_tag(address)
    cache._ways(index)[0] = model.CacheLine(tag=tag, valid=True)
    record = model.StoreRecord(line)
    cache.records.append(record)
    cache._acquire_store(record, 0, "store")
    assert record.status is not None and record.status.wb_slot == 0
    assert cache._used_wb_slots == {0}
    advance(loop, cache.busy_until)
    lower.requests[0].complete(True)
    assert cache._start_grant()
    advance(loop, cache.busy_until + 5)
    assert len(lower.requests) == 1 and not cache._used_wb_slots
    assert cache._ways(index)[0].dirty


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
    assert not cache.prefetch_room(pf.reserve)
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


def test_coherent_home_demand_prefetch_and_writeback_share_lookup_service() -> None:
    """Opt-in CoherentHome accepts D early while sharing the tag decision port."""
    loop, cache = home(
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_lookup_interval_cycles=10,
        l2_clock_cycles=1,
    )
    cache.lower = HeldLower()
    decisions: list[int] = []
    allocate = cache._allocate_miss

    def observe(*args: Any) -> Any:
        decisions.append(loop.cycle)
        return allocate(*args)

    cache._allocate_miss = observe
    assert cache.submit(request(0))
    assert not cache.submit(request(1, write=True))
    advance(loop, 1)
    assert cache.submit(request(1, write=True))
    advance(loop, 3)
    assert cache.accept_prefetch(0x80000100 // 64, 0, lambda ok: None)
    assert not cache.mshrs  # accepted D requests have not reached the tags
    advance(loop, 35)
    assert len(decisions) == 3
    assert [b - a for a, b in zip(decisions, decisions[1:])] == [10, 10]


def test_coherent_home_registered_room_delays_both_edges() -> None:
    """Opt-in CoherentHome cannot spend the reserved demand fill on stale room."""
    loop, cache = home(
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_mshrs=4,
        l2_lookup_interval_cycles=10,
        l2_prefetch_room_delay_cycles=2,
    )
    cache.lower = HeldLower()
    assert not cache.prefetch_room(1)
    advance(loop, 2)
    assert cache.prefetch_room(1)
    for line in range(3):
        req = request(line)
        address, index, _tag = cache._set_and_tag(req.address)
        assert cache._allocate_miss(req, address, index, 0, line) is not None
    assert cache.prefetch_room(1)
    advance(loop, cache._last_accept_cycle + cache.lookup_interval_cycles - 1)
    assert cache.prefetch_lookup(0x80001000 // 64, 1)
    assert len(cache.mshrs) == 3
    assert cache.stats["prefetch_declined"] == 1
    assert not cache.prefetch_room(1)
    cache._free_fill(next(iter(cache.mshrs.values())))
    assert not cache.prefetch_room(1)
    advance(loop, loop.cycle + 3)
    assert cache.prefetch_room(1)


def test_coherent_home_refused_miss_retries_after_admission() -> None:
    """Opt-in CoherentHome stalls tag service on fill credit, not engine intake."""
    loop, cache = home(
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_mshrs=1,
        l2_lookup_interval_cycles=10,
    )
    cache.lower = HeldLower()
    assert cache.submit(request(0))
    advance(loop, 9)
    assert cache.submit(request(1))
    advance(loop, 35)
    assert len(cache.mshrs) == 1
    assert cache.stats["lookup_retries"] > 0
    assert cache._engine_count == 1


def test_coherent_home_prefetch_runs_on_home_edges() -> None:
    """Opt-in CoherentHome schedules training, loading and decisions on home edges."""
    config = replace(
        model.ModelConfig(),
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_mshrs=4,
        l2_clock_cycles=2,
        l2_lookup_interval_cycles=10,
        l2_prefetch_room_delay_cycles=2,
    )
    loop = model.EventLoop()
    memory = model.CpuTopMemoryHierarchy(config, loop)
    cache, pf = memory.l2, memory.prefetcher
    cache.lower = HeldLower()
    pumped: list[int] = []
    issued: list[int] = []
    pump, lookup = pf._pump, cache.prefetch_lookup

    def observe_pump() -> None:
        pumped.append(loop.cycle)
        pump()

    def observe_lookup(line: int, reserve: int) -> bool:
        accepted = lookup(line, reserve)
        if accepted:
            issued.append(loop.cycle)
        return accepted

    pf._pump, cache.prefetch_lookup = observe_pump, observe_lookup
    pf.observe(0x80000000 // 64)
    advance(loop, 0)
    pf.observe(0x80000040 // 64)
    assert list(pf.observations) == [(4, 0x80000000 // 64), (6, 0x80000040 // 64)]
    advance(loop, 100)
    assert pumped and issued
    assert all(cycle % 2 == 0 for cycle in pumped + issued)
    assert len(pumped) == len(set(pumped))
    assert len(cache.mshrs) == 3
    assert pf.stats["room_stall"] > 0
    cache._sample_prefetch_room(2)
    advance(loop, loop.cycle)
    cache._sample_prefetch_room(3)
    advance(loop, loop.cycle + 5)
    assert not cache.prefetch_room(pf.reserve)
    assert len(cache.mshrs) == 3


def test_coherent_home_requires_recall_controller() -> None:
    """Reject CoherentHome without a recall-capable L1D before any recall stalls."""
    cfg = replace(
        model.ModelConfig(), l2_coherent_home=True, l1d_recall_controller=False
    )
    with pytest.raises(ValueError, match="l1d_recall_controller"):
        cfg.validate()
    with pytest.raises(ValueError, match="l1d_recall_controller"):
        model.CpuTopMemoryHierarchy(cfg, model.EventLoop())


@pytest.mark.parametrize(
    "coherent_home, recall_controller",
    [(False, False), (False, True), (True, True)],
)
@pytest.mark.parametrize("dirty", [False, True])
def test_replacement_progress_across_supported_home_and_recall_combinations(
    coherent_home: bool, recall_controller: bool, dirty: bool
) -> None:
    """Every supported home/L1D combination completes and drains L2 replacements."""
    cfg = model.with_config(
        model.ModelConfig(),
        "replacement_progress_regression",
        l2_coherent_home=coherent_home,
        l1d_recall_controller=recall_controller,
    )
    loop = model.EventLoop()
    memory = model.CpuTopMemoryHierarchy(cfg, loop)
    base = cfg.soc.ddr_base
    req_addr = base + cfg.l2_bytes
    _, set_index, req_tag = memory.l2._set_and_tag(req_addr)
    for idx, line in enumerate(memory.l2._ways(set_index)):
        line.tag = (base // cfg.l2_line_bytes // memory.l2.sets_count) + idx
        assert line.tag != req_tag
        line.valid = True
        line.dirty = dirty
    completed: list[tuple[int, bool]] = []
    req = model.Request(
        req_addr,
        False,
        "test",
        ("replace", 0),
        lambda ok: completed.append((loop.cycle, ok)),
    )
    assert memory.l2.submit(req)
    for _ in range(2000):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        loop.cycle += 1
        if (
            completed
            and not any(memory.l1d.occupancy().values())
            and not any(memory.l2.occupancy().values())
            and not memory.l1d.probes
            and not getattr(memory.l2, "_home_live", None)
            and not getattr(memory.l2, "_engine_count", 0)
            and not memory.axi.inflight
        ):
            break
    assert len(completed) == 1 and completed[0][1] is True
    assert not memory.l1d.probes
    assert not memory.l2.mshrs
    assert not any(memory.l2.occupancy().values())
    if coherent_home:
        assert memory.l1d.stats["recall_probes"] == 2
        assert memory.l2.stats["recall_detaches"] == 1
        assert memory.l2.stats["writebacks_completed"] == int(dirty)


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


def _rtl_l2_set_reference(
    address: int, addr_width: int, line_bytes: int, cache_bytes: int, ways: int
) -> int:
    """Compute the RTL's l2_set(addr) directly from coherence_l2_index.svh."""
    offset_bits = line_bytes.bit_length() - 1
    sets = cache_bytes // (line_bytes * ways)
    set_bits = sets.bit_length() - 1
    if set_bits == 0:
        return 0
    way_bits = ways.bit_length() - 1
    masked = address & ((1 << addr_width) - 1)
    result = (masked >> offset_bits) & ((1 << set_bits) - 1)
    for bit_index in range(set_bits):
        if offset_bits + set_bits + way_bits + bit_index < addr_width:
            low_bit = (masked >> (offset_bits + set_bits - 1 - bit_index)) & 1
            high_bit = (masked >> (offset_bits + set_bits + way_bits + bit_index)) & 1
            if low_bit ^ high_bit:
                result |= 1 << (set_bits - 1 - bit_index)
            else:
                result &= ~(1 << (set_bits - 1 - bit_index))
    return result


def _load_cocotb_l2_index() -> Any:
    path = Path(__file__).resolve().parents[1] / "verif/cocotb_tests/cache/l2_index.py"
    spec = importlib.util.spec_from_file_location("cocotb_l2_index_ref", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "l2_bytes, l2_line_bytes, l2_ways, ddr_bytes, coherent_home",
    [
        (2 * 1024 * 1024, 64, 4, 1 << 30, False),
        (2 * 1024 * 1024, 64, 4, 1 << 30, True),
        (4 * 1024 * 1024, 64, 4, 1 << 30, False),
        (2 * 1024 * 1024, 32, 4, 1 << 30, False),
        (256 * 1024, 64, 4, 1 << 30, True),
        (4096, 64, 1, 1 << 30, False),
        (256, 64, 4, 1 << 30, True),
        (512 * 1024, 64, 8, 1 << 30, False),
        (2 * 1024 * 1024, 64, 4, 4 << 30, False),
    ],
)
def test_l2_set_index_matches_rtl_hash_across_supported_configs(
    l2_bytes: int,
    l2_line_bytes: int,
    l2_ways: int,
    ddr_bytes: int,
    coherent_home: bool,
) -> None:
    """Every supported L2 geometry matches coherence_l2_index.svh and reverses cleanly."""
    soc = replace(model.SocConfig(), ddr_bytes=ddr_bytes)
    ddr = replace(model.DdrConfig(), line_bytes=l2_line_bytes)
    cfg = model.with_config(
        model.ModelConfig(),
        "l2_hash_check",
        l2_bytes=l2_bytes,
        l2_line_bytes=l2_line_bytes,
        l2_ways=l2_ways,
        l2_coherent_home=coherent_home,
        l1d_recall_controller=coherent_home,
        axi_data_bytes=l2_line_bytes,
        ddr=ddr,
        soc=soc,
    )
    memory = model.CpuTopMemoryHierarchy(cfg, model.EventLoop())
    addr_width = soc.phys_addr_bits
    sets_count = l2_bytes // (l2_line_bytes * l2_ways)
    cocotb_ref = (
        _load_cocotb_l2_index()
        if l2_line_bytes == 64 and l2_ways == 4 and addr_width == 32 and sets_count > 1
        else None
    )

    rng = random.Random(693)
    addresses = [
        0,
        64,
        soc.ddr_base,
        soc.ddr_base + 1,
        soc.ddr_base + l2_line_bytes - 1,
        soc.ddr_base + l2_line_bytes,
        soc.ddr_base + l2_bytes,
        soc.ddr_base + l2_bytes // l2_ways,
    ]
    # Include the aliased-stream pattern from ddr_bench_streams_aliased_read.
    for step in range(0, 64, 8):
        for lane in range(4):
            addresses.append(0x8280_0000 + lane * (2 << 20) + step)
    for _ in range(128):
        addresses.append(rng.randrange(0, 1 << addr_width))
    # Bits at or above PhysAddrBits must contribute zero.
    addresses.append((1 << addr_width) | soc.ddr_base | 0x12340)

    for address in addresses:
        expected_set = _rtl_l2_set_reference(
            address, addr_width, l2_line_bytes, l2_bytes, l2_ways
        )
        line, model_set, model_tag = memory.l2._set_and_tag(address)
        assert model_set == expected_set
        assert (
            model.l2_set_index(address, l2_line_bytes, sets_count, l2_ways, addr_width)
            == expected_set
        )
        assert memory.l1d._home_set_index(address // l2_line_bytes) == expected_set
        assert model_tag == line // sets_count
        if cocotb_ref is not None and address < (1 << 32):
            assert model_set == cocotb_ref.l2_set(address, l2_bytes)
        masked_line = (address & ((1 << addr_width) - 1)) // l2_line_bytes
        if address < (1 << addr_width):
            assert memory.l2._line_address(model_tag, model_set) == masked_line

    # L1I and L1D arrays keep direct indexing.
    for cache in (memory.l1i, memory.l1d):
        for address in addresses[:16]:
            line, idx, tag = cache._set_and_tag(address)
            assert idx == line % cache.sets_count
            assert tag == line // cache.sets_count


def test_aliased_streams_spread_across_hashed_l2_sets() -> None:
    """2 MiB-strided streams share an L1D set but map to distinct hashed L2 sets."""
    ops = model.build_kernel(
        model.ProgramBuilder(), "ddr_bench_streams_aliased_read", 8
    )
    addresses = [op.data_address for op in ops if op.kind == "load"][:4]
    for l2_bytes, expected_distinct in ((2 << 20, 4), (4 << 20, 2)):
        cfg = model.with_config(model.ModelConfig(), "aliased_check", l2_bytes=l2_bytes)
        memory = model.CpuTopMemoryHierarchy(cfg, model.EventLoop())
        l1d_sets = {memory.l1d._set_and_tag(addr)[1] for addr in addresses}
        l2_sets = {memory.l2._set_and_tag(addr)[1] for addr in addresses}
        assert len(l1d_sets) == 1
        assert len(l2_sets) == expected_distinct


def test_invalid_l2_non_power_of_two_geometry_rejected() -> None:
    """Hashed L2 configurations require power-of-two line sizes and set counts."""
    with pytest.raises(ValueError, match="invalid L2 geometry"):
        model.with_config(model.ModelConfig(), "bad_sets", l2_bytes=3 * 64 * 4)
    with pytest.raises(ValueError, match="invalid L2 geometry"):
        model.with_config(
            model.ModelConfig(),
            "bad_line",
            l2_line_bytes=96,
            axi_data_bytes=96,
            ddr=model.DdrConfig(line_bytes=96, interleave_bytes=96),
            prefetch_page_bytes=96 * 64,
        )
