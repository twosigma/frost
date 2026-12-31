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


"""Check the emitted unit selections and the budgets of named Cocotb jobs."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from ci_matrix import workflow_jobs
from ci_sim_plan import registry_tests
from ci_verilator import (
    UNIT_BUDGET_FILE,
    aperture_matrix,
    extended_job_matrix,
    weekly_job_matrix,
    job_matrix,
)

BUDGETS = Path(__file__).with_name("fixtures") / "ci_named_cocotb_budgets.json"


def test_unit_selectors_and_timeouts() -> None:
    """Tie both emitted matrices to the same budgeted units and hosted ceiling."""
    budgets = json.loads(UNIT_BUDGET_FILE.read_text())
    job = workflow_jobs()["test-verilator"]
    assert job["timeout-minutes"] == (
        "${{ matrix.shard.timeout_minutes || (startsWith(matrix.shard.name, 'Unit Tests') && 360 || 240) }}"
    )
    ordinary: dict[str, Counter[str]] = {}
    for toggle in (False, True):
        current: dict[str, Counter[str]] = {}
        for row in job_matrix(coverage_only=toggle)["include"]:
            shard = row["shard"]
            label = shard["name"]
            if not label.startswith("Unit Tests"):
                continue
            assert label not in current
            assert row["mem_config"] == "bram" and shard["coverage"] == ["bram"]
            current[label] = Counter(registry_tests(row))
            cap = shard.get("timeout_minutes", 360)
            planned = budgets["shard_planned_seconds"][label]
            assert 0 < cap <= 360 and 11 * planned <= 5 * 60 * cap
        if toggle:
            assert current == ordinary
        else:
            ordinary = current
            assert ordinary.keys() == budgets["shard_planned_seconds"].keys()
            assert sum(ordinary.values(), Counter()) == Counter(
                budgets["case_seconds"].keys()
            )


def _check_budget(
    budget: dict[str, Any], keys: list[str], minutes: int, startup: int = 0
) -> int:
    """Charge serial cold builds and setup without taking credit for cache hits."""
    assert type(minutes) is int and 0 < minutes <= 360
    assert budget["setup_seconds"] == 600 and budget["startup_seconds"] == startup
    allowances = budget["case_seconds"]
    assert keys and keys == list(allowances)
    assert all(type(value) is int and value > 0 for value in allowances.values())
    for key, seconds in budget.get("local_seconds", {}).items():
        assert 0 < seconds <= allowances[key], key
    wall = int(budget["setup_seconds"] + startup + sum(allowances.values()))
    assert 5 * wall < 4 * 60 * minutes, (keys, wall, minutes)
    return wall


def test_named_budgets() -> None:
    """Match allowances to actual emitted rows, order, keys, tiers and timeouts."""
    ledger = json.loads(BUDGETS.read_text())
    pa = ledger["test-pa-width"]
    for row in aperture_matrix(sweep=True)["include"]:
        shard = row["shard"]
        label = f"{row['capacity_gib']}/{shard['name']}"
        if row["capacity_gib"] in (1, 64, 128) and label != "64/Unit boundaries":
            continue
        keys = row["tests"]
        if shard["name"] in ("Bare access and DMA", "Translated fetch and NIC"):
            assert shard["timeout_minutes"] == 45
            assert keys == [
                f"{app}_{row['capacity_gib']}g"
                for app in (
                    ("pa_width_test", "pa_dma_test")
                    if shard["name"] == "Bare access and DMA"
                    else ("pa_vm_fetch_test", "pa_nic_mmio_test")
                )
            ]
            continue
        unit = shard["name"] == "Unit boundaries"
        minutes = shard.get("timeout_minutes", 360)
        assert minutes == (360 if row["capacity_gib"] == 64 else 30 if unit else 90)
        budget = pa.pop(label)
        _check_budget(budget, keys, minutes, 0 if unit else 300)
        measured = ["dma_test_engine_wide"] if row["capacity_gib"] == 64 else keys
        assert set(measured) <= budget["local_seconds"].keys()
    assert not pa

    extended = ledger["test-cocotb-extended"]
    rows = extended_job_matrix()["include"]
    assert [row["shard"] for row in rows[:8]] == [
        "stale-misses8",
        "stale-stages",
        "stale-prefetch",
        "full-line-on",
        "full-line-off",
        "fence",
        "l2-slots",
        "alias-core-reset",
    ]
    order = []
    for index, row in enumerate(rows):
        name, tier = row["shard"], row["mem_config"]
        minutes = row["timeout_minutes"]
        budget = extended.pop(f"{name}/{tier}")
        wall = _check_budget(budget, row["cases"].split(), minutes)
        if name in ("vcu118-boot", "vcu118-boot-checks"):
            key = row["cases"]
            assert budget["case_seconds"][key] >= 5 * budget["local_seconds"][key]
        if index < 8:
            assert minutes == 78 and tier == "bram"
        else:
            assert budget["local_seconds"].keys() == budget["case_seconds"].keys()
            order.append((-wall, name))
    for row in weekly_job_matrix()["include"]:
        budget = extended.pop(f"{row['shard']}/{row['mem_config']}")
        _check_budget(budget, row["cases"].split(), row["timeout_minutes"])
        assert budget["local_seconds"].keys() == budget["case_seconds"].keys()
    assert not extended
    assert order == sorted(order)


@pytest.mark.parametrize("cap", [0, 361, 60.5, True])
def test_invalid_named_timeout(cap: Any) -> None:
    """The hosted cap must be a positive integer number of minutes."""
    with pytest.raises(AssertionError):
        _check_budget(
            {"setup_seconds": 600, "startup_seconds": 0, "case_seconds": {"test": 1}},
            ["test"],
            cap,
        )


def test_named_budget_requires_headroom() -> None:
    """Reject even equality at 80 percent, including setup and startup."""
    row = {"setup_seconds": 600, "startup_seconds": 300, "case_seconds": {"test": 3419}}
    assert _check_budget(row, ["test"], 90, 300) == 4319
    row["case_seconds"] = {"test": 3420}
    with pytest.raises(AssertionError):
        _check_budget(row, ["test"], 90, 300)
