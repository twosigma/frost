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

"""Exercise formal budget policy failures independently of the current matrix."""

from copy import deepcopy
from typing import Any

import pytest

from ci_formal import TaskBudget, check_formal_shard_budgets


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
    assert "tests/fixtures/ci_formal_budgets.json" in message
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
