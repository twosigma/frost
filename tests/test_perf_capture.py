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

"""Capture invariants: physical geometry, dependency chains and optional service."""

import pytest

from test_perf_model import _load, model
from test_perf_workloads import memory_ancestors
from test_perf_memory import advance, transaction

capture = _load("capture_workloads.py", "frost_capture_workloads_test")


@pytest.mark.parametrize("shift", [0, 3])
def test_conflict_passes_are_unique_and_in_one_bank(shift: int) -> None:
    """Eight passes use new columns instead of rereading an L2-resident set."""
    addresses = capture.load_addresses("row_conflicts", shift)
    assert len(addresses) == 16384 >> shift
    assert len({a // 64 for a in addresses}) == len(addresses)
    assert {a & 511 for a in addresses} == {0}
    assert max(addresses) < 0x90000000


@pytest.mark.parametrize("shift", [0, 3])
def test_bank_groups_use_seven_sets_and_fresh_lines(shift: int) -> None:
    """The seven loads fit the load endpoints and cannot exhaust one L1 set."""
    for name, banks in [("seven_banks", 7), ("one_bank", 1)]:
        addresses = capture.load_addresses(name, shift)
        assert len(set(addresses)) == len(addresses)
        sets = ((128 << 10) >> shift) // (4 * 32)
        for start in range(0, len(addresses), 7):
            group = addresses[start : start + 7]
            assert len({a // 32 % sets for a in group}) == 7
            assert len({a >> 6 & 7 for a in group}) == banks


def test_offset_and_chase_dependency() -> None:
    """The offset stays one line and each chase consumes the preceding load."""
    ops = capture.build_capture(model.ProgramBuilder(), "copy_offset_h1", 3)
    stores = [op for op in ops if op.kind == "store"]
    assert stores[0].data_address == 0x83012040
    ops = capture.build_capture(model.ProgramBuilder(), "chase_dram", 3)
    loads = [op for op in ops if op.kind == "load"]
    assert (
        loads[0].data_address == 0x84000000 + (capture.SEED & ((8 << 20) // 8 - 1)) * 8
    )
    for previous, following in zip(loads, loads[1:]):
        assert previous.op_id in memory_ancestors(ops, following)


def test_dma_schedule_has_bounded_regions_and_drain() -> None:
    """Continuous fills stay below priming; periodic bursts keep their duty."""
    continuous = capture.dma_schedule("copy_dma_h1", 3, 3)
    assert continuous["dst"] + continuous["bytes"] <= capture.address(0x90000000, 3)
    periodic = capture.dma_schedule("stride16_dmap", 3)
    assert periodic["period"] == 32768 and periodic["bytes"] == 512
    assert periodic["abort_at_window_end"] and continuous["abort_at_window_end"]


@pytest.mark.parametrize("write_latency,expected", [(None, 80), (7, 7), (160, 160)])
def test_write_response_service_is_independent(
    write_latency: int | None, expected: int
) -> None:
    """A measured response affects only writes; the default retains read service."""
    loop = model.EventLoop()
    controller = model.SingleChannelDdrController(
        loop, model.DdrConfig(latency_cycles=80, write_latency_cycles=write_latency)
    )
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    assert controller.submit(transaction(loop, results, 1, 64, write=True))
    advance(loop, 180)
    assert sorted(results) == [(0, 80, True), (1, expected, True)]


def test_capture_registry_is_opt_in() -> None:
    """Long capture programs neither join the default sweep nor reset twice."""
    from test_run_cocotb import TEST_REGISTRY

    entries = [
        entry
        for entry in TEST_REGISTRY.values()
        if entry.app_name in {"copy_pair", "dram_timing"}
    ]
    assert len(entries) == 10
    assert all(
        not entry.include_in_pytest and not entry.rerun_after_reset for entry in entries
    )
