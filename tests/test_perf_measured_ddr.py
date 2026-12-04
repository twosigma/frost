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

"""Verify the measurement-derived opt-in DDR profile and reproduce its table."""

import json
from typing import Any

import pytest

from test_perf_model import PERF_MODELING, _load, model

PROFILE_PATH = PERF_MODELING / "configs/vcu118_sync10i_measured_ddr.json"
SERVICE_CAL_PATH = PERF_MODELING / "results/x3_copy_pair/service_calibration.json"
VCU_DIR = PERF_MODELING / "results/vcu118_sync10i"


@pytest.fixture(scope="module")
def evaluated() -> dict[str, Any]:
    """Run the ten vcu118_sync10i benchmarks once under the opt-in profile."""
    tool = _load("tools/measured_ddr_evaluation.py", "measured_ddr_eval_test")
    return tool.evaluate(include_historical_rtl=False)


def test_measured_ddr_profile_is_opt_in_and_measurement_derived() -> None:
    """rd=115 and wr=round(115 * wr_x3 / rd_x3)=81 leave defaults untouched."""
    default = model.ModelConfig()
    assert not default.l1d_lookahead_hints
    assert not default.l1d_recall_controller
    assert not default.l2_coherent_home
    assert default.l2_lookup_interval_cycles == 1
    assert default.l2_prefetch_room_delay_cycles == 0
    assert default.ddr.write_latency_cycles is None

    profile = model.load_config(PROFILE_PATH)
    svc = json.loads(SERVICE_CAL_PATH.read_text(encoding="utf-8"))
    rd_x3 = svc["calibration"]["read_parameter_cycles"]
    wr_x3 = svc["calibration"]["write_parameter_cycles"]
    ratio = wr_x3 / rd_x3

    assert profile.name == "vcu118_sync10i_measured_ddr"
    assert profile.l1d_lookahead_hints is True
    assert profile.l1d_recall_controller is True
    assert profile.l2_coherent_home is True
    assert profile.l2_lookup_interval_cycles == 10
    assert profile.l2_prefetch_room_delay_cycles == 2
    assert profile.ddr.latency_cycles == 115
    assert ratio == pytest.approx(0.70649, abs=1e-4)
    assert profile.ddr.write_latency_cycles == round(115 * ratio) == 81


@pytest.mark.parametrize(
    "name, expected_residual, expect_budget_pass, expected_profile_role",
    [
        ("stride_128", -0.0008, True, "calibration_bound"),
        ("stride_64", -0.0252, True, "holdout"),
        ("stride_16", -0.0112, True, "holdout"),
        ("sequential_read", +0.0422, True, "holdout"),
        ("sequential_write", -0.0186, True, "holdout"),
        ("memcpy", -0.0582, True, "holdout"),
        ("dram_chase", -0.1202, False, "holdout"),
        ("stride_32", -0.1432, True, "holdout"),
        ("memset", -0.0177, True, "holdout"),
        ("l2_chain", +0.0115, True, "inherited_l2_fit"),
    ],
)
def test_measured_ddr_profile_reproduces_benchmark_table(
    evaluated: dict[str, Any],
    name: str,
    expected_residual: float,
    expect_budget_pass: bool,
    expected_profile_role: str,
) -> None:
    """Every published benchmark matches its reported residual, role and budget gate."""
    point = evaluated["published"][name]
    assert point["residual"] == pytest.approx(expected_residual, abs=0.001)
    assert point["budget_passed"] is expect_budget_pass
    assert point["profile_role"] == expected_profile_role


def test_measured_ddr_profile_explains_memcpy_gap_and_keeps_default(
    evaluated: dict[str, Any],
) -> None:
    """Measured DDR removes 25.49 of 34.68 c/l (73.5%), leaving 9.18 c/l; 9/10 budgets pass."""
    acct = evaluated["published"]["memcpy"]["cycle_accounting"]
    assert acct["initial_gap_cycles_per_line"] == pytest.approx(34.68, abs=0.02)
    assert acct["removed_by_measured_ddr_cycles_per_line"] == pytest.approx(
        25.49, abs=0.02
    )
    assert acct["removed_fraction"] == pytest.approx(0.735, abs=0.002)
    assert acct["remaining_cycles_per_line"] == pytest.approx(9.18, abs=0.02)

    summary = evaluated["published_summary"]
    assert summary["passed"] == 9 and summary["total"] == 10
    assert summary["within_ten_percent"] == 8
    # Because dram_chase fails (-12.02% vs 5.20% ceiling) without an Sv39 page
    # walker, the default model remains unchanged.
    assert not summary["all_passed"]
    assert not evaluated["default_changed"]
