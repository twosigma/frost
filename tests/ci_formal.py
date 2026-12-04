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

"""Validate every formal job's declared resource convention."""

import json
import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

SETUP_SECONDS = 600
FORMAL_BUDGET_DIR = Path(__file__).with_name("fixtures") / "ci_formal_budgets"


def load_formal_budgets(directory: Path = FORMAL_BUDGET_DIR) -> dict[str, Any]:
    """Assemble the budget dictionary from one named record per JSON file.

    Separate files let independent additions merge with ordinary Git. Keep the
    existing sources, measurements and job_measurements mapping for callers.
    Reject duplicate names rather than silently replacing another file's data.
    """
    fixture: dict[str, Any] = {}
    for section in ("sources", "measurements", "job_measurements"):
        section_dir = directory / section
        if not section_dir.is_dir():
            raise FileNotFoundError(section_dir)
        records: dict[str, Any] = {}
        for path in sorted(section_dir.rglob("*.json")):
            record = json.loads(path.read_text())
            if (
                not isinstance(record, dict)
                or len(record) != 1
                or not isinstance(next(iter(record.values())), dict)
            ):
                raise ValueError(f"{path}: expected exactly one named record object")
            name = next(iter(record))
            if name in records:
                raise ValueError(f"{path}: duplicate {section} record {name!r}")
            records.update(record)
        if not records and section != "job_measurements":
            raise ValueError(f"{section_dir}: no budget records")
        fixture[section] = records
    return fixture


@dataclass(frozen=True)
class TaskBudget:
    """The complete runner allowance and optional inner solver limit."""

    runner_s: int
    sby_s: int | None = None

    @property
    def effective_s(self) -> int:
        """Return the first enforced limit that can stop the task."""
        return min(self.runner_s, self.sby_s or self.runner_s)


def check_formal_shard_budgets(
    shards: list[dict[str, Any]],
    selected: dict[str, list[str]],
    limits: dict[str, TaskBudget],
    fixture: dict[str, Any],
) -> None:
    """Require complete plans, usable task margins and strict job headroom.

    Convention ``allowances`` sums runner limits, including preprocessing and
    mutation subprocesses. Convention ``measured`` sums recorded task costs.
    Both reserve 600 seconds and stay strictly below 80% of the job timeout.
    Every selected task needs a recorded measurement under either convention,
    with a 2.2x margin in both the runner and any inner SBY timeout.
    """
    errors: list[str] = []
    names = [row["shard"] for row in shards]
    if len(set(names)) != len(names) or set(names) != set(selected):
        errors.append("formal job declarations and selections differ or repeat")
    nodes = [node for group in selected.values() for node in group]
    if len(set(nodes)) != len(nodes):
        errors.append("formal cases must select exactly one job")
    if set(limits) != set(nodes):
        errors.append("every selected formal case needs exactly one task allowance")
    measurements = fixture["measurements"]
    for node in sorted(set(nodes) - set(measurements)):
        errors.append(
            f"{node}: missing measurement; add a record with seconds and source "
            "under tests/fixtures/ci_formal_budgets/measurements/"
        )
    if extra := set(measurements) - set(nodes):
        errors.append(f"stale formal measurements: {sorted(extra)}")
    job_measurements = fixture.get("job_measurements", {})
    if stale_jobs := set(job_measurements) - set(names):
        errors.append(f"stale formal job measurements: {sorted(stale_jobs)}")
    measured_s: dict[str, Decimal] = {}
    for node, record in measurements.items():
        seconds = record.get("seconds")
        if (
            type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or seconds <= 0
            or record.get("source") not in fixture["sources"]
            or record.get("kind", "pass") not in ("pass", "timeout_lower_bound")
        ):
            errors.append(f"{node}: invalid measurement or missing source")
            continue
        measured_s[node] = Decimal(str(seconds))
        if node in limits and 5 * limits[node].effective_s < 11 * measured_s[node]:
            errors.append(
                f"{node}: {limits[node].effective_s}s limit is below 2.2 x {seconds}s"
            )
        if record.get("kind") == "timeout_lower_bound":
            errors.append(f"{node}: timed-out measurement needs a completed proof")
    for row in shards:
        name = row["shard"]
        convention = row.get("budget_convention")
        if convention not in ("allowances", "measured"):
            errors.append(
                f"{name}: declare budget_convention as allowances or measured"
            )
            continue
        minutes = row.get("timeout_minutes")
        if type(minutes) is not int or not 0 < minutes <= 360:
            errors.append(f"{name}: timeout_minutes must be within 1..360")
            continue
        cases = selected.get(name, [])
        if not cases:
            errors.append(f"{name}: empty formal job")
        total = Decimal(SETUP_SECONDS)
        for node in cases:
            if node not in limits:
                continue
            limit = limits[node]
            if (
                type(limit.runner_s) is not int
                or limit.runner_s <= 0
                or (
                    limit.sby_s is not None
                    and (
                        type(limit.sby_s) is not int
                        or not 0 < limit.sby_s <= limit.runner_s
                    )
                )
            ):
                errors.append(f"{node}: invalid runner or SBY allowance")
            if limit.runner_s + SETUP_SECONDS > minutes * 60:
                errors.append(f"{name}: {node} allowance plus setup exceeds the job")
            if convention == "allowances":
                total += limit.runner_s
            elif node in measured_s:
                total += measured_s[node]
        if name in job_measurements:
            record = job_measurements[name]
            seconds = record.get("seconds")
            if (
                convention != "measured"
                or type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds <= 0
                or record.get("source") not in fixture["sources"]
            ):
                errors.append(f"{name}: invalid retained job measurement")
            else:
                # Retain larger historical group measurements without assigning
                # invented costs to individual cases or hiding new cases.
                total = max(total, Decimal(str(seconds)) + SETUP_SECONDS)
        if 5 * total >= 4 * minutes * 60:
            errors.append(
                f"{name}: {convention} plan plus setup is {total}s; "
                f"must be below {minutes * 48}s (80%)"
            )
    assert not errors, "Formal CI budget violations:\n" + "\n".join(errors)
