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

"""Exercise formal budget loading and policy failures independently of the matrix."""

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ci_formal import (
    TaskBudget,
    check_formal_shard_budgets,
    load_formal_budgets,
    parallel_plan_seconds,
)


def plan(
    convention: str = "measured",
) -> tuple[
    list[dict[str, Any]], dict[str, list[str]], dict[str, TaskBudget], dict[str, Any]
]:
    """Build a small complete plan with proof, mutation and tool costs."""
    return (
        [{"shard": "New job", "timeout_minutes": 100, "budget_convention": convention}],
        {"New job": ["proof", "mutation", "tool"]},
        {
            "proof": TaskBudget(3000, 2200),
            "mutation": TaskBudget(180),
            "tool": TaskBudget(10),
        },
        {
            "sources": {"receipt": {"description": "Successful task invocations"}},
            "measurements": {
                "proof": {"seconds": 1000, "source": "receipt"},
                "mutation": {"seconds": 50, "source": "receipt"},
                "tool": {"seconds": 1, "source": "receipt"},
            },
        },
    )


@pytest.mark.parametrize("convention", ["allowances", "measured"])
def test_formal_budget_accepts_both_conventions(convention: str) -> None:
    """Accept complete plans under either declared convention."""
    check_formal_shard_budgets(*plan(convention))


@pytest.mark.parametrize("convention", ["allowances", "measured"])
@pytest.mark.parametrize("node", ["proof", "mutation", "tool"])
def test_formal_budget_requires_every_task_measurement(
    convention: str, node: str
) -> None:
    """Require each task's record and explain how to add a missing one."""
    shards, selected, limits, fixture = plan(convention)
    fixture["measurements"].pop(node)
    with pytest.raises(AssertionError, match=f"{node}: missing measurement") as error:
        check_formal_shard_budgets(shards, selected, limits, fixture)
    message = str(error.value)
    assert "tests/fixtures/ci_formal_budgets/measurements/" in message
    assert "seconds" in message and "source" in message


@pytest.mark.parametrize("convention", ["allowances", "measured"])
def test_formal_budget_rejects_equality_at_eighty_percent(convention: str) -> None:
    """Reject equality at the strict policy boundary for both conventions."""
    shards, selected, limits, fixture = plan(convention)
    selected["New job"] = ["proof"]
    limits = {"proof": TaskBudget(4200 if convention == "allowances" else 9300)}
    seconds = 1000 if convention == "allowances" else 4200
    fixture["measurements"] = {"proof": {"seconds": seconds, "source": "receipt"}}
    with pytest.raises(AssertionError, match="must be below 4800s"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_budget_sums_runner_fallback_and_auxiliary_cases() -> None:
    """Count complete subprocess allowances instead of inner solver limits."""
    shards, selected, limits, fixture = plan("allowances")
    limits["proof"] = TaskBudget(4200, 2200)
    # The inner solver limit does not replace the full runner allowance.
    with pytest.raises(AssertionError, match="4990s"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("declaration", "declare budget_convention"),
        ("convention", "declare budget_convention"),
        ("ceiling", "within 1..360"),
        ("task_does_not_fit", "allowance plus setup exceeds"),
        ("inner_margin", "below 2.2"),
        ("runner_margin", "below 2.2"),
        ("missing_measurement", "missing measurement"),
        ("missing_limit", "exactly one task allowance"),
        ("source", "missing source"),
        ("zero", "invalid measurement"),
        ("nan", "invalid measurement"),
        ("censored", "timed-out measurement"),
        ("stale", "stale formal measurements"),
        ("empty", "empty formal job"),
        ("new_job", "declarations and selections differ"),
        ("duplicate_case", "select exactly one job"),
    ],
)
def test_formal_budget_rejects_incomplete_or_unsafe_plan(
    fault: str, reason: str
) -> None:
    """Reject missing data, invalid declarations and insufficient margins."""
    shards, selected, limits, fixture = deepcopy(plan())
    if fault == "declaration":
        shards[0].pop("budget_convention")
    elif fault == "convention":
        shards[0]["budget_convention"] = "exempt"
    elif fault == "ceiling":
        shards[0]["timeout_minutes"] = 361
    elif fault == "task_does_not_fit":
        limits["proof"] = TaskBudget(5401)
    elif fault == "inner_margin":
        limits["proof"] = TaskBudget(3000, 2199)
    elif fault == "runner_margin":
        limits["proof"] = TaskBudget(2199)
    elif fault == "missing_measurement":
        fixture["measurements"].pop("mutation")
    elif fault == "missing_limit":
        limits.pop("mutation")
    elif fault == "source":
        fixture["measurements"]["proof"]["source"] = "unknown"
    elif fault in ("zero", "nan"):
        fixture["measurements"]["proof"]["seconds"] = (
            0 if fault == "zero" else float("nan")
        )
    elif fault == "censored":
        fixture["measurements"]["proof"]["kind"] = "timeout_lower_bound"
    elif fault == "stale":
        fixture["measurements"]["removed"] = {"seconds": 1, "source": "receipt"}
    elif fault == "empty":
        selected["New job"] = []
    elif fault == "new_job":
        selected["Unbudgeted job"] = ["unbudgeted"]
    elif fault == "duplicate_case":
        selected["New job"].append("proof")
    with pytest.raises(AssertionError, match=reason):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_budget_checks_recorded_margin_for_allowance_jobs() -> None:
    """Apply recorded task margins even when the job sums allowances."""
    shards, selected, limits, fixture = plan("allowances")
    fixture["measurements"]["mutation"]["seconds"] = 100
    with pytest.raises(AssertionError, match="mutation: 180s limit is below 2.2"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_budget_retains_larger_historical_group_measurement() -> None:
    """Retain aggregate observations without masking missing task records."""
    shards, selected, limits, fixture = plan()
    fixture["job_measurements"] = {"New job": {"seconds": 4200, "source": "receipt"}}
    with pytest.raises(AssertionError, match="must be below 4800s"):
        check_formal_shard_budgets(shards, selected, limits, fixture)
    fixture["job_measurements"]["New job"]["seconds"] = 4199
    fixture["measurements"].pop("mutation")
    with pytest.raises(AssertionError, match="missing measurement"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def _write_budget_records(directory: Path, fixture: dict[str, Any]) -> None:
    """Write a small plan using the same independent files as the real fixture."""
    for section in ("sources", "measurements", "job_measurements"):
        section_dir = directory / section
        section_dir.mkdir()
        for index, (name, record) in enumerate(fixture.get(section, {}).items()):
            (section_dir / f"{index}.json").write_text(json.dumps({name: record}))


def test_formal_budget_loader_preserves_complete_records(tmp_path: Path) -> None:
    """Retain source metadata, optional task fields and historical job costs."""
    *_, fixture = plan()
    fixture["sources"]["receipt"]["sby_sha256"] = {"proof": "abc123"}
    fixture["measurements"]["proof"]["queue_paused_seconds"] = 5.5
    fixture["job_measurements"] = {"New job": {"seconds": 1100, "source": "receipt"}}
    _write_budget_records(tmp_path, fixture)
    # Nested module directories keep each task in its own file.
    module_dir = tmp_path / "measurements" / "test_proof"
    module_dir.mkdir()
    (tmp_path / "measurements/0.json").rename(module_dir / "proof.json")
    assert load_formal_budgets(tmp_path) == fixture


def test_formal_budget_loader_allows_no_historical_jobs(tmp_path: Path) -> None:
    """A plan can rely entirely on its per-task observations."""
    *_, fixture = plan()
    _write_budget_records(tmp_path, fixture)
    assert load_formal_budgets(tmp_path) == {**fixture, "job_measurements": {}}


@pytest.mark.parametrize("section", ["sources", "measurements", "job_measurements"])
def test_formal_budget_loader_rejects_duplicates(tmp_path: Path, section: str) -> None:
    """Never let a second file silently overwrite an existing record."""
    *_, fixture = plan()
    fixture["job_measurements"] = {"New job": {"seconds": 1100, "source": "receipt"}}
    _write_budget_records(tmp_path, fixture)
    original = tmp_path / section / "0.json"
    (original.parent / "duplicate.json").write_text(original.read_text())
    with pytest.raises(ValueError, match=f"duplicate {section} record"):
        load_formal_budgets(tmp_path)


@pytest.mark.parametrize("record", [[], {}, {"one": {}, "two": {}}, {"one": 1}])
def test_formal_budget_loader_requires_one_record_per_file(
    tmp_path: Path, record: Any
) -> None:
    """Reject bundled or malformed records that defeat independent additions."""
    *_, fixture = plan()
    _write_budget_records(tmp_path, fixture)
    (tmp_path / "measurements/0.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="exactly one named record object"):
        load_formal_budgets(tmp_path)


@pytest.mark.parametrize("section", ["sources", "measurements", "job_measurements"])
def test_formal_budget_loader_requires_section_directories(
    tmp_path: Path, section: str
) -> None:
    """Missing fixture paths fail instead of returning a partial dictionary."""
    *_, fixture = plan()
    _write_budget_records(tmp_path, fixture)
    for path in (tmp_path / section).iterdir():
        path.unlink()
    (tmp_path / section).rmdir()
    with pytest.raises(FileNotFoundError):
        load_formal_budgets(tmp_path)


@pytest.mark.parametrize("section", ["sources", "measurements"])
def test_formal_budget_loader_rejects_empty_required_sections(
    tmp_path: Path, section: str
) -> None:
    """An empty task or source directory cannot certify any formal plan."""
    *_, fixture = plan()
    _write_budget_records(tmp_path, fixture)
    for path in (tmp_path / section).iterdir():
        path.unlink()
    with pytest.raises(ValueError, match="no budget records"):
        load_formal_budgets(tmp_path)


def test_vector_formal_shard_reserves_twenty_percent() -> None:
    """Keep the vector allowance guard when using the common budget validator."""
    shards, selected, limits, fixture = plan("allowances")
    name = "Vector head preparation"
    shards[0]["shard"] = name
    selected = {name: ["proof"]}
    limits = {"proof": TaskBudget(400)}
    fixture["measurements"] = {"proof": {"seconds": 100, "source": "receipt"}}
    shards[0]["timeout_minutes"] = 21
    check_formal_shard_budgets(shards, selected, limits, fixture)
    for minutes, allowance in ((20, 400), (21, 410), (361, 400)):
        shards[0]["timeout_minutes"] = minutes
        limits["proof"] = TaskBudget(allowance)
        with pytest.raises(AssertionError):
            check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_shard_budget_sum_rejects_overcommitted_shard() -> None:
    """A complete allowance plan must include setup and every task."""
    shards, selected, limits, fixture = plan("allowances")
    check_formal_shard_budgets(shards, selected, limits, fixture)
    limits["mutation"] = TaskBudget(1800)
    with pytest.raises(AssertionError):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_parallel_plan_seconds_bounds_serial_and_parallel_work() -> None:
    """Check serial sum, concurrent start, and LPT Graham bound."""
    costs = [Decimal(1000), Decimal(900), Decimal(800), Decimal(700)]
    assert parallel_plan_seconds(costs, 1) == Decimal(3400)
    assert parallel_plan_seconds(costs, 4) == Decimal(1000)
    five = [*costs, Decimal(200)]
    # sum = 3600; 3600/4 + 3/4 * 200 = 1050 > 1000.
    assert parallel_plan_seconds(five, 4) == Decimal(1050)
    assert parallel_plan_seconds([], 4) == Decimal(0)


@pytest.mark.parametrize("bad_workers", [0, -1, 5, "4", True])
def test_formal_budget_rejects_invalid_worker_count(bad_workers: Any) -> None:
    """Worker counts must be integers within 1..4."""
    shards, selected, limits, fixture = plan("measured")
    shards[0]["workers"] = bad_workers
    with pytest.raises(AssertionError, match="workers must be an integer"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_budget_enforces_parallel_margin_and_allows_concurrent_pack() -> None:
    """Four 1000s parallel-measured tasks fit a 60m parallel job with >= 2.2x margin."""
    names = [f"t{i}" for i in range(4)]
    shards = [
        {
            "shard": "Packed",
            "timeout_minutes": 60,
            "budget_convention": "measured",
            "workers": 4,
        }
    ]
    selected = {"Packed": names}
    limits = {n: TaskBudget(2400, 2200) for n in names}
    fixture = {
        "sources": {"r": {"description": "4-CPU parallel run"}},
        "measurements": {
            n: {"seconds": 1000, "source": "r", "parallel_workers": 4} for n in names
        },
    }
    # Measured wall = 600 + 1000 = 1600s; 2.2x = 3520s <= 3600s (60m).
    check_formal_shard_budgets(shards, selected, limits, fixture)
    # 58m = 3480s < 3520s must fail the 2.2x parallel job margin.
    shards[0]["timeout_minutes"] = 58
    with pytest.raises(AssertionError, match="below 2.2 x parallel measured job wall"):
        check_formal_shard_budgets(shards, selected, limits, fixture)


def test_formal_budget_scales_serial_measurements_under_parallel_workers() -> None:
    """Serial task records are scaled by the 4-CPU contention factor when workers > 1."""
    names = [f"t{i}" for i in range(4)]
    shards = [
        {
            "shard": "Packed",
            "timeout_minutes": 90,
            "budget_convention": "measured",
            "workers": 4,
        }
    ]
    selected = {"Packed": names}
    # 1000s serial * 1.45 (4-worker contention) = 1450s; 2.2 * 1450 = 3190s.
    limits = {n: TaskBudget(3200, 3200) for n in names}
    fixture = {
        "sources": {"r": {"description": "Serial run"}},
        "measurements": {n: {"seconds": 1000, "source": "r"} for n in names},
    }
    check_formal_shard_budgets(shards, selected, limits, fixture)
    # A serial-only 2.2x limit (2200s) must be rejected under 4 parallel workers.
    limits["t0"] = TaskBudget(2200, 2200)
    with pytest.raises(AssertionError, match="t0: 2200s limit is below 2.2"):
        check_formal_shard_budgets(shards, selected, limits, fixture)
