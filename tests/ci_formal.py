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

import importlib
import json
import math
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

SETUP_SECONDS = 600
MAX_FORMAL_WORKERS = 4
# Cap concurrent formal tasks' recorded container peaks at 12.0 GB (11.18 GiB)
# on 16 GB standard hosted runners, leaving 4.0 GB for host OS, Docker, runner
# overhead, and ~10-15% simultaneous solver variance (staying below the repo's
# 13.75-14.0 GB single-task container ceiling).
FORMAL_MEMORY_BUDGET_BYTES = 12_000_000_000
# Empirical 4-vCPU contention multipliers derived from 4-CPU / 15 GiB container
# runs (1-worker vs 2-worker and 4-worker concurrent formal execution).
PARALLEL_CONTENTION_FACTOR: dict[int, Decimal] = {
    1: Decimal("1.00"),
    2: Decimal("1.10"),
    3: Decimal("1.28"),
    4: Decimal("1.45"),
}
FORMAL_BUDGET_DIR = Path(__file__).with_name("fixtures") / "ci_formal_budgets"


def planned_task_seconds(record: dict[str, Any]) -> Decimal:
    """Keep the completed measurement and reserve at least the time already spent."""
    seconds = Decimal(str(record["seconds"]))
    for observation in record.get("observations", []):
        if observation.get("kind") != "timeout_lower_bound" or observation.get(
            "superseded"
        ):
            continue
        bound = observation.get("seconds")
        if type(bound) not in (int, float) or not math.isfinite(bound) or bound <= 0:
            raise ValueError(f"Invalid timeout lower bound: {bound!r}")
        seconds = max(seconds, Decimal(str(bound)))
    return seconds


def _valid_peak_bytes(value: Any) -> int | None:
    """Return a positive integer byte count or None when invalid."""
    if type(value) is bool or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return int(math.ceil(value))


def _memory_peak_errors(node: str, record: dict[str, Any]) -> list[str]:
    """Validate optional memory peak fields in a measurement record."""
    errors: list[str] = []
    for field in ("memory_peak_bytes", "peak_bytes"):
        if field in record and _valid_peak_bytes(record[field]) is None:
            errors.append(f"{node}: invalid {field}")
    observations = record.get("observations")
    if isinstance(observations, list):
        for idx, obs in enumerate(observations):
            if not isinstance(obs, dict):
                continue
            for field in ("memory_peak_bytes", "peak_bytes"):
                if field in obs and _valid_peak_bytes(obs[field]) is None:
                    errors.append(f"{node}: invalid observations[{idx}].{field}")
    return errors


def recorded_memory_peak_bytes(record: dict[str, Any]) -> int | None:
    """Return the largest recorded container memory peak in bytes, or None.

    Reads both ``memory_peak_bytes`` and ``peak_bytes`` from the top-level
    measurement record and from any retained ``observations`` entries.
    """
    peaks: list[int] = []
    for field in ("memory_peak_bytes", "peak_bytes"):
        if field in record:
            peak = _valid_peak_bytes(record[field])
            if peak is not None:
                peaks.append(peak)
    observations = record.get("observations")
    if isinstance(observations, list):
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            for field in ("memory_peak_bytes", "peak_bytes"):
                if field in obs:
                    peak = _valid_peak_bytes(obs[field])
                    if peak is not None:
                        peaks.append(peak)
    return max(peaks) if peaks else None


def memory_parallel_plan_seconds(
    tasks: Sequence[tuple[Decimal, Decimal, int | None, str]],
    workers: int,
    memory_budget_bytes: int | None,
) -> Decimal:
    """Simulate longest-first parallel execution under a concurrent memory cap.

    Each tuple in ``tasks`` is ``(serial_cost, parallel_cost, peak_bytes, nodeid)``.
    When ``memory_budget_bytes`` is None or ``workers <= 1``, this matches
    ``parallel_plan_seconds``. Otherwise, any task with no recorded peak
    (``None``) or a peak above ``memory_budget_bytes`` is exclusive (runs alone
    at ``serial_cost`` with no sibling contention), and concurrent tasks run at
    ``parallel_cost`` subject to ``sum(peak_bytes) <= memory_budget_bytes``.
    """
    if not tasks:
        return Decimal(0)
    if workers <= 1 or len(tasks) == 1:
        return sum((serial for serial, _, _, _ in tasks), Decimal(0))
    if memory_budget_bytes is None or memory_budget_bytes <= 0:
        return parallel_plan_seconds(
            [parallel for _, parallel, _, _ in tasks],
            workers,
        )
    pending = sorted(tasks, key=lambda item: (-item[0], item[3]))
    # Each running entry is (finish_time, peak_bytes, exclusive).
    running: list[tuple[Decimal, int | None, bool]] = []
    now = Decimal(0)
    while pending or running:
        while pending and len(running) < workers:
            if any(excl for _, _, excl in running):
                break
            used = sum(pk for _, pk, _ in running if pk is not None)
            picked_idx: int | None = None
            for idx, (_serial, _parallel, peak, _node) in enumerate(pending):
                if peak is None or peak <= 0 or peak > memory_budget_bytes:
                    if not running:
                        picked_idx = idx
                        break
                elif used + peak <= memory_budget_bytes:
                    picked_idx = idx
                    break
            if picked_idx is None:
                break
            serial, parallel, peak, _node = pending.pop(picked_idx)
            exclusive = peak is None or peak <= 0 or peak > memory_budget_bytes
            unpairable_solo = (
                not running
                and not exclusive
                and peak is not None
                and not any(
                    other_peak is not None
                    and 0 < other_peak <= memory_budget_bytes
                    and peak + other_peak <= memory_budget_bytes
                    for _, _, other_peak, _ in pending
                )
            )
            solo = exclusive or unpairable_solo
            duration = serial if solo else parallel
            running.append((now + duration, peak, solo))
        if not running:
            break
        now = min(finish for finish, _, _ in running)
        running = [entry for entry in running if entry[0] > now]
    return now


def worst_case_concurrent_memory_bytes(
    peaks: Sequence[int | None],
    workers: int,
    memory_budget_bytes: int | None = None,
) -> tuple[int, int]:
    """Return ``(max_concurrent_recorded_bytes, unrecorded_count)`` for a shard.

    Without a memory cap, returns the sum of the ``workers`` largest recorded
    peaks. With a memory cap, returns the largest sum of up to ``workers``
    concurrently eligible peaks ``<= memory_budget_bytes`` (or the largest
    single exclusive recorded peak if it exceeds the budget); unrecorded tasks
    run alone and never add to concurrent memory.
    """
    unrecorded = sum(1 for pk in peaks if pk is None or pk <= 0)
    recorded = sorted((pk for pk in peaks if pk is not None and pk > 0), reverse=True)
    if not recorded or workers <= 0:
        return 0, unrecorded
    if workers == 1:
        return recorded[0], unrecorded
    if memory_budget_bytes is None or memory_budget_bytes <= 0:
        return sum(recorded[:workers]), unrecorded

    best = recorded[0]
    eligible = [pk for pk in recorded if pk <= memory_budget_bytes]
    if not eligible:
        return best, unrecorded

    # Exact bounded search over up to ``workers`` (at most 4) eligible tasks.
    # Suffix sums and sorted order prune rapidly even on large shards.
    cap = memory_budget_bytes
    limit = min(workers, len(eligible))
    n = len(eligible)

    def search(start: int, slots_left: int, current: int) -> None:
        nonlocal best
        if current > best:
            best = current
        if slots_left == 0 or start >= n or best == cap:
            return
        # Upper bound if we took the largest remaining values.
        max_add = sum(eligible[start : start + slots_left])
        if current + max_add <= best:
            return
        prev: int | None = None
        for idx in range(start, n):
            val = eligible[idx]
            if val == prev:
                continue
            prev = val
            nxt = current + val
            if nxt > cap:
                continue
            search(idx + 1, slots_left - 1, nxt)
            if best == cap:
                return

    search(0, limit, 0)
    return best, unrecorded


def parallel_plan_seconds(costs: list[Decimal], workers: int) -> Decimal:
    """Bound makespan when tasks run longest-first across ``workers`` workers.

    With one worker this is the exact sum. When every task starts at t=0
    (``len(costs) <= workers``) it is the longest single task. Otherwise,
    longest-first dynamic dispatch starts the first ``workers`` tasks at t=0;
    any later task k >= workers has duration at most ``ordered[workers]`` and
    starts only while every worker is busy, so its completion is bounded by
    ``sum(costs) / workers + (workers - 1) / workers * ordered[workers]``.
    """
    if not costs:
        return Decimal(0)
    if workers <= 1 or len(costs) == 1:
        return sum(costs, Decimal(0))
    ordered = sorted(costs, reverse=True)
    if len(ordered) <= workers:
        return ordered[0]
    total = sum(ordered, Decimal(0))
    bound = (total + Decimal(workers - 1) * ordered[workers]) / Decimal(workers)
    return max(ordered[0], bound)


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


def collected_case_budget(node: str) -> TaskBudget:
    """Apply a parameter's tighter limit within its mutation test's backstop."""
    from test_run_formal import formal_case_budget

    budget = formal_case_budget(node)
    if budget.sby_s is None and "[" in node:
        path, case = node.split("::", 1)
        module = importlib.import_module(Path(path).stem)
        if timeout := getattr(module, "mutation_timeout_s", None):
            seconds = timeout(case.split("[", 1)[1].removesuffix("]"))
            assert 0 < seconds <= budget.runner_s, node
            return TaskBudget(seconds)
    return budget


def check_formal_shard_budgets(
    shards: list[dict[str, Any]],
    selected: dict[str, list[str]],
    limits: dict[str, TaskBudget],
    fixture: dict[str, Any],
    *,
    memory_budget_bytes: int | None = None,
) -> None:
    """Require complete plans, usable task margins and strict job headroom.

    Convention ``allowances`` sums runner limits, including preprocessing and
    mutation subprocesses. Convention ``measured`` sums task costs including
    retained timeout lower bounds.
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
    node_workers: dict[str, int] = {}
    for row in shards:
        shard_workers = row.get("workers", 1)
        if type(shard_workers) is int and 1 <= shard_workers <= MAX_FORMAL_WORKERS:
            for node in selected.get(row["shard"], []):
                node_workers[node] = shard_workers
    measured_s: dict[str, Decimal] = {}
    parallel_measured_s: dict[str, Decimal] = {}
    memory_peaks: dict[str, int | None] = {}
    for node, record in measurements.items():
        seconds = record.get("seconds")
        recorded_workers = record.get("parallel_workers", 1)
        errors.extend(_memory_peak_errors(node, record))
        memory_peaks[node] = recorded_memory_peak_bytes(record)
        if (
            type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or seconds <= 0
            or type(recorded_workers) is not int
            or recorded_workers < 1
            or record.get("source") not in fixture["sources"]
            or record.get("kind", "pass") not in ("pass", "timeout_lower_bound")
        ):
            errors.append(f"{node}: invalid measurement or missing source")
            continue
        raw_s = planned_task_seconds(record)
        measured_s[node] = raw_s
        assigned_workers = node_workers.get(node, 1)
        peak = memory_peaks[node]
        runs_alone = assigned_workers <= 1 or (
            memory_budget_bytes is not None
            and memory_budget_bytes > 0
            and (peak is None or peak > memory_budget_bytes)
        )
        factor = (
            Decimal("1.00")
            if runs_alone or recorded_workers >= assigned_workers
            else PARALLEL_CONTENTION_FACTOR[assigned_workers]
        )
        parallel_s = raw_s * factor
        parallel_measured_s[node] = parallel_s
        if node in limits and 5 * limits[node].effective_s < 11 * parallel_s:
            errors.append(
                f"{node}: {limits[node].effective_s}s limit is below 2.2 x "
                f"{parallel_s}s (planned {raw_s}s, workers {assigned_workers})"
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
        workers = row.get("workers", 1)
        if type(workers) is not int or not 1 <= workers <= MAX_FORMAL_WORKERS:
            errors.append(
                f"{name}: workers must be an integer within 1..{MAX_FORMAL_WORKERS}"
            )
            continue
        cases = selected.get(name, [])
        if not cases:
            errors.append(f"{name}: empty formal job")
        plan_costs: list[Decimal] = []
        measured_costs: list[Decimal] = []
        plan_mem_tasks: list[tuple[Decimal, Decimal, int | None, str]] = []
        measured_mem_tasks: list[tuple[Decimal, Decimal, int | None, str]] = []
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
            peak = memory_peaks.get(node)
            if convention == "allowances":
                cost = Decimal(limit.runner_s)
                plan_costs.append(cost)
                plan_mem_tasks.append((cost, cost, peak, node))
            elif node in parallel_measured_s:
                plan_costs.append(parallel_measured_s[node])
                plan_mem_tasks.append(
                    (measured_s[node], parallel_measured_s[node], peak, node)
                )
            if node in parallel_measured_s:
                measured_costs.append(parallel_measured_s[node])
                measured_mem_tasks.append(
                    (measured_s[node], parallel_measured_s[node], peak, node)
                )
        if memory_budget_bytes is not None and memory_budget_bytes > 0 and workers > 1:
            missing_peaks = [node for node in cases if memory_peaks.get(node) is None]
            if missing_peaks:
                errors.append(
                    f"{name}: workers={workers} requires memory_peak_bytes for "
                    f"every task ({len(missing_peaks)} missing, e.g. "
                    f"{missing_peaks[0]})"
                )
            total = Decimal(SETUP_SECONDS) + memory_parallel_plan_seconds(
                plan_mem_tasks, workers, memory_budget_bytes
            )
            measured_exec = memory_parallel_plan_seconds(
                measured_mem_tasks, workers, memory_budget_bytes
            )
        else:
            total = Decimal(SETUP_SECONDS) + parallel_plan_seconds(plan_costs, workers)
            measured_exec = parallel_plan_seconds(measured_costs, workers)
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
                job_seconds = Decimal(str(seconds))
                total = max(total, job_seconds + SETUP_SECONDS)
                measured_exec = max(measured_exec, job_seconds)
        if (
            workers > 1 or (memory_budget_bytes is not None and memory_budget_bytes > 0)
        ) and measured_costs:
            measured_wall = Decimal(SETUP_SECONDS) + measured_exec
            if 5 * (minutes * 60) < 11 * measured_wall:
                kind_label = "parallel measured" if workers > 1 else "measured"
                errors.append(
                    f"{name}: {minutes}m timeout is below 2.2 x {kind_label} "
                    f"job wall {measured_wall}s ({workers} workers)"
                )
        if 5 * total >= 4 * minutes * 60:
            errors.append(
                f"{name}: {convention} plan plus setup is {total}s; "
                f"must be below {minutes * 48}s (80%)"
            )
    assert not errors, "Formal CI budget violations:\n" + "\n".join(errors)


RIC3_UNAVAILABLE_REASON = (
    "requires rIC3 through sby's AIGER path, not installed in the project image"
)
# Formal tasks excluded from the required CI selection (moved to
# LOCAL_FORMAL_TARGETS or local_tasks in tests/test_run_formal.py) because
# the project image does not carry rIC3. Run them where rIC3 is on PATH with
# python3 tests/test_run_formal.py --target <stem>.
RIC3_UNAVAILABLE_TASKS: dict[str, str] = {
    name: RIC3_UNAVAILABLE_REASON
    for name in (
        "frost_tag_controller_open_tagctl_open_e2e_prove",
        "frost_tag_controller_open_tagctl_open_fair_e2e_prove",
        "frost_tag_controller_open_tagctl_open_full_prove",
        "frost_tag_controller_open_tagctl_open_joint_prove",
        "frost_tag_controller_open_tagctl_open_r16_prove",
        "frost_tag_controller_open_tagctl_open_r32_prove",
        "frost_tag_controller_open_tagctl_open_r64_prove",
        "frost_tag_controller_open_tagctl_open_r8_e2e_prove",
        "frost_tag_controller_open_tagctl_open_r8_prove",
        "frost_tag_controller_open_tagctl_open_wide_e2e_prove",
        "frost_tag_controller_open_tagctl_open_wide_prove",
        "rvy_sail_ref_sail_bounds_kind_prove",
        "rvy_sail_ref_sail_cu_g3_bmc",
        "rvy_sail_ref_sail_cu_g3_prove",
        "rvy_sail_ref_sail_perms_kind_prove",
        "rvy_sail_ref_sail_setbounds_kind_prove",
        "rvy_sail_ref_sail_subset_kind_prove",
        "rvy_sail_ref_hybrid_sail_bounds_kind_prove",
        "rvy_sail_ref_hybrid_sail_cu_g3_bmc",
        "rvy_sail_ref_hybrid_sail_cu_g3_prove",
        "rvy_sail_ref_hybrid_sail_cu_g6_bmc",
        "rvy_sail_ref_hybrid_sail_cu_g6_prove",
        "rvy_sail_ref_hybrid_sail_perms_kind_prove",
        "rvy_sail_ref_hybrid_sail_setbounds_kind_prove",
        "rvy_sail_ref_hybrid_sail_subset_kind_prove",
    )
}


def ric3_task_names(root: Path) -> set[str]:
    """Return ``<stem>_<task>`` for every formal task whose engine is aiger rIC3."""
    import sby_config

    tasks: set[str] = set()
    for sby_path in sorted((root / "formal").glob("*.sby")):
        source = sby_config.source(sby_path)
        for task in source.tasks:
            engines = source.task(task).engines
            if any(tuple(engine[:2]) == ("aiger", "rIC3") for engine in engines):
                tasks.add(f"{sby_path.stem}_{task}")
    return tasks


def format_ric3_not_run(tasks: Sequence[str]) -> str:
    """Format the log note naming excluded rIC3 tasks."""
    if not tasks:
        return ""
    return (
        f"Not run ({len(tasks)} task(s), {RIC3_UNAVAILABLE_REASON}): {', '.join(tasks)}"
    )


# Strict ASCII subset of pytest -k: only bracketed test-name prefixes and the
# exact bare words used by the current workflow filters, plus (), and/or/not.
_K_TOKEN_RE = re.compile(r"\(|\)|[A-Za-z0-9_\[\]]+")
_ALLOWED_BRACKET_PREFIXES = (
    "test_admission_rejects_planted_bug[",
    "test_formal[",
    "test_l1d_progress_rejects_planted_bug[",
    "test_queue_overlap_rejects_planted_bug[",
    "test_vec_unit_arith_rejects_planted_bug[",
    "test_vec_vmu_fwd_rejects_planted_bug[",
    "test_xilinx_partition[",
)
_ALLOWED_WORKFLOW_WORDS = frozenset(
    {
        "axi_master_tags",
        "bram_window_tags",
        "cache_tag_merge",
        "coh_home_line64",
        "coherence_",
        "hybrid",
        "immu_page_offset",
        "lq_l0_store_update",
        "lq_parked_fault",
        "mem_auth_boundary",
        "mmu_rvy",
        "pointer_masking_hybrid",
        "read_cap_capture",
        "reorder_buffer_csr_head",
        "rvy",
        "rvy_tag_table_pma",
        "sq_forwarding_unit_rvy",
        "tag_controller",
        "test_coherence_l1d_lemma_mutations",
        "test_coherence_l1d_path_mutations",
        "test_coherence_l1d_progress_mutations",
        "test_fp_forward_wake_mutations",
        "test_lq_port1_amo_mutations",
        "test_port4_rejects_capture_grant_theft",
        "test_predictor_mutations",
        "test_probe_launch_mutations",
        "test_rvy_cap_mutation",
        "test_vec_fp_512",
        "test_vec_fp_lane_mutations",
        "test_vec_fp_mem_overlap_mutations",
        "test_vec_fp_mem_overlap_rejects_dropped_fp_read_mask",
        "test_vec_fp_options_mutations",
        "test_vec_head_mmu_lemma_mutations",
        "test_vec_head_mmu_reuse_mutations",
        "test_vec_head_mmu_run_hold_mutations",
        "test_vec_head_prepare_mutations",
        "test_vec_mem_admit_mutations",
        "test_vec_scalar_boundary_mutations",
        "test_vec_sector_mutations",
        "test_vec_sector_rejects_response_class_mutation",
        "test_vec_store_walk_mutations",
        "test_vec_unit_csr_memory_mutations",
        "test_vec_unit_prepare_mutations",
        "test_vec_vmt_mutations",
        "test_vec_vmt_rejects_dropped_completion",
        "test_vec_vmu_fwd_mutations",
        "test_vec_vmu_mutations",
        "test_vec_vmu_pipe_mutations",
        "test_vec_vrf_read_arbiter_mutations",
        "test_xilinx_partition",
        "ycap",
    }
)


def _lex_k_expression(expression: str) -> list[str]:
    """Tokenize the strict filter subset, refusing anything ambiguous."""
    if not expression or not expression.isascii():
        raise ValueError(f"invalid filter expression: {expression!r}")
    if expression.startswith(" ") or expression.endswith(" ") or "  " in expression:
        raise ValueError(f"invalid spacing in filter expression: {expression!r}")
    tokens: list[str] = []
    pos = 0
    while pos < len(expression):
        if expression[pos] == " ":
            pos += 1
            continue
        match = _K_TOKEN_RE.match(expression, pos)
        if match is None:
            raise ValueError(
                f"invalid character {expression[pos]!r} in filter: {expression!r}"
            )
        tok = match.group(0)
        if tok not in ("(", ")", "and", "or", "not") and not (
            tok.startswith(_ALLOWED_BRACKET_PREFIXES) or tok in _ALLOWED_WORKFLOW_WORDS
        ):
            raise ValueError(
                f"Invalid filter word {tok!r} in {expression!r}. Use an allowed "
                "bracketed selector or verify the word against pytest before adding "
                "it to _ALLOWED_WORKFLOW_WORDS in tests/ci_formal.py."
            )
        tokens.append(tok)
        pos = match.end()
    return tokens


def _eval_k_tokens(tokens: list[str], node: str, expression: str) -> bool:
    """Evaluate tokenized strict -k expression against node (ASCII lower())."""
    pos = 0
    haystack = node.lower()

    def parse_or() -> bool:
        nonlocal pos
        val = parse_and()
        while pos < len(tokens) and tokens[pos] == "or":
            pos += 1
            val = parse_and() or val
        return val

    def parse_and() -> bool:
        nonlocal pos
        val = parse_not()
        while pos < len(tokens) and tokens[pos] == "and":
            pos += 1
            val = parse_not() and val
        return val

    def parse_not() -> bool:
        nonlocal pos
        if pos < len(tokens) and tokens[pos] == "not":
            pos += 1
            return not parse_not()
        return parse_primary()

    def parse_primary() -> bool:
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError(f"incomplete filter expression: {expression!r}")
        tok = tokens[pos]
        pos += 1
        if tok == "(":
            val = parse_or()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise ValueError(f"unclosed '(' in filter: {expression!r}")
            pos += 1
            return val
        if tok in (")", "and", "or", "not"):
            raise ValueError(f"unexpected token {tok!r} in filter: {expression!r}")
        return tok.lower() in haystack

    result = parse_or()
    if pos != len(tokens):
        raise ValueError(f"unexpected token {tokens[pos]!r} in filter: {expression!r}")
    return result


def ric3_not_run_for_expression(expression: str | None) -> list[str]:
    """Return sorted excluded tasks matching expression, or all when None."""
    if expression is None:
        return sorted(RIC3_UNAVAILABLE_TASKS)
    tokens = _lex_k_expression(expression)
    return [
        name
        for name in sorted(RIC3_UNAVAILABLE_TASKS)
        if _eval_k_tokens(
            tokens,
            f"tests/test_run_formal.py::TestFormalVerification::test_formal[{name}]",
            expression,
        )
    ]


def shard_rosters(shards: list[dict[str, Any]], nodes: Sequence[str]) -> dict[str, str]:
    """Bind each host shortcut to the independently budgeted formal node IDs."""
    from _pytest.mark.expression import Expression

    from ci_reuse import roster_digest

    rosters: dict[str, str] = {}
    assigned: list[str] = []
    for row in shards:
        selector = Expression.compile(row["pytest_filter"])
        selected = [
            node
            for node in nodes
            if selector.evaluate(
                lambda word, /, **kw: not kw and word.casefold() in node.casefold()
            )
        ]
        if not selected or row["shard"] in rosters:
            raise ValueError(f"Empty or duplicate formal shard: {row['shard']}")
        rosters[row["shard"]] = roster_digest(selected)
        assigned.extend(selected)
    if sorted(assigned) != sorted(nodes):
        raise ValueError("Formal shards do not partition the budgeted nodes")
    return rosters


if __name__ == "__main__":
    if len(sys.argv) in (2, 3) and sys.argv[1] == "ric3-not-run":
        expr = sys.argv[2] if len(sys.argv) == 3 else None
        try:
            note = format_ric3_not_run(ric3_not_run_for_expression(expr))
        except ValueError as exc:
            raise SystemExit(f"ci_formal: {exc}") from None
        if note:
            print(note)
    elif len(sys.argv) == 1:
        from ci_matrix import workflow_jobs

        rows = workflow_jobs()["test-formal"]["strategy"]["matrix"]["include"]
        print(
            json.dumps(shard_rosters(rows, list(load_formal_budgets()["measurements"])))
        )
    else:
        raise SystemExit("Usage: ci_formal.py [ric3-not-run [<expression>]]")
