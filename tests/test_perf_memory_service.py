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

"""Keep capture qualification and memory-boundary calibration independent."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from test_perf_model import _load

PERF = Path(__file__).resolve().parents[1] / "perf-modeling"
DATA = PERF / "results/x3_copy_pair"


def service() -> Any:
    """Load the analysis tool without running a pipeline simulation."""
    return _load("tools/memory_service_calibration.py", "memory_service_test")


def records() -> list[dict[str, Any]]:
    """Read the qualified windows, including the corrected periodic captures."""
    return [
        json.loads(line)
        for line in (DATA / "measurements.jsonl").read_text().splitlines()
    ]


def test_service_calibration_uses_counters_not_application_cycles() -> None:
    """CPU work may change without silently refitting memory service."""
    tool = service()
    rows = records()
    before = tool.summarize(rows)
    for row in rows:
        row["cycles"] *= 2
    after = tool.summarize(rows)
    for key in ("copy_pair/chase_dram", "copy_pair/read_dirty"):
        for metric in ("fill_residence_cycles", "write_response_cycles"):
            assert before[key]["median"][metric] == after[key]["median"][metric]
    assert (
        before["copy_pair/chase_dram"]["median"]["cycles"]
        != after["copy_pair/chase_dram"]["median"]["cycles"]
    )


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("duplicate", "duplicate"),
        ("counter", "counter vector"),
        ("duty", "complete-handler"),
        ("reserve", "reserve"),
        ("refused", "start gate"),
        ("overlap", "overlap"),
        ("runs", "repeatability"),
    ],
)
def test_service_rejects_invalid_capture(mutation: str, message: str) -> None:
    """Incomplete or superseded observations must not enter the calibration."""
    rows = records()
    periodic = next(row for row in rows if "_dmap" in row["kernel"])
    if mutation == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif mutation == "counter":
        rows[0]["pc"].pop()
    elif mutation == "duty":
        periodic["periodic_duty_valid"] = None
    elif mutation == "reserve":
        periodic["handler_steady_duty_upper_bound"] = 0.00401
    elif mutation == "refused":
        periodic["refused_starts"] = 1
    elif mutation == "overlap":
        rows[0]["continuous_overlap_valid"] = False
    else:
        rows.pop(0)
    with pytest.raises(ValueError, match=message):
        service().summarize(rows)


def test_counter_offset_retains_snapshot_edge_and_rejects_service_drift() -> None:
    """One extra occupied-slot edge is visible; a changed service is rejected."""
    captures = json.loads(
        (PERF / "results/capture_simulation/measurements.json").read_text()
    )["captures"]
    boundary, _ = service().controls(captures)
    assert boundary["read_offset"] == 12
    assert boundary["write_offset"] == 5
    assert {row["extra_slot_cycles"] for row in boundary["read"]} == {0, 1}
    row = next(
        row
        for capture in captures
        if capture["application"] == "dram_timing"
        for row in capture["records"]
        if row["kernel"] == "row_hits"
    )
    row["pc"][120] += 2
    with pytest.raises(ValueError, match="boundary edge"):
        service().controls(captures)


def test_measured_constraints_and_unresolved_tail() -> None:
    """The new data determines endpoint means but rejects constant-latency tails."""
    result = service().derive(
        DATA, PERF / "results/capture_simulation/measurements.json"
    )
    assert result["accepted_windows"] == 190
    assert len(result["groups"]) == 38
    assert result["calibration"]["nearest_integer_read_parameter"] == 41
    assert result["calibration"]["nearest_integer_write_parameter"] == 29
    assert not result["calibration"]["application_cycles_used_to_fit"]
    assert not result["default_configuration_changed"]
    assert not result["refresh"]["constant_latency_tail_passed"]
    assert all(
        value == -1
        for value in result["refresh"]["constant_latency_tail_residuals"].values()
    )
    assert result["dma"]["read_dmap_h2"]["cycle_increase"] > 0.08
    # Counter and cycle brackets differ; preserve that observation.
    assert result["dma"]["read_dma_h2"]["pause_to_cycle_bracket_ratio"] > 1
    archived = json.loads((DATA / "service_calibration.json").read_text())
    assert not archived["store_traffic_gate"]["passed"]
    for witness in archived["store_witness"]:
        assert witness["reads_per_written_line"] == 1
        assert witness["drained_at_cycle"] > witness["cycles"]
        assert not any(witness["drained_l1d_occupancy"].values())
        assert not any(witness["drained_l2_occupancy"].values())


def test_empty_write_stream_does_not_claim_zero_service() -> None:
    """No write responses means unmeasured latency rather than zero cycles."""
    row = next(row for row in records() if row["kernel"] == "write_clean")
    measured = service().measures(row)
    assert measured["write_response_cycles"] is None
    assert measured["memory_reads_per_unit"] <= 0.02
