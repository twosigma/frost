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
import re
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import sby_config
from ci_formal import (
    FORMAL_MEMORY_BUDGET_BYTES,
    TaskBudget,
    check_formal_shard_budgets,
    load_formal_budgets,
    memory_parallel_plan_seconds,
    parallel_plan_seconds,
    recorded_memory_peak_bytes,
    shard_rosters,
    worst_case_concurrent_memory_bytes,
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


@pytest.mark.parametrize("fault", ["drop", "duplicate", "replace"])
def test_formal_shards_reject_bad_multiplicity(fault: str) -> None:
    """Reject a missing or repeated case even when the total count matches."""
    prefix = "tests/test_run_formal.py::TestFormalVerification::"
    proof = "test_formal[alpha_prove]"
    cover = "test_formal[alpha_cover]"
    other = "test_formal[beta_bmc]"
    nodes = [prefix + case for case in (proof, cover, other)]
    rows: list[dict[str, Any]] = [
        {"shard": "A", "pytest_filter": f"{proof} or {cover}"},
        {"shard": "B", "pytest_filter": other},
    ]
    assert set(shard_rosters(rows, nodes)) == {"A", "B"}
    if fault in ("drop", "replace"):
        rows[0]["pytest_filter"] = proof
    if fault in ("duplicate", "replace"):
        rows[1]["pytest_filter"] = f"{other} or {proof}"
    with pytest.raises(ValueError, match="do not partition the budgeted nodes"):
        shard_rosters(rows, nodes)


def test_split_prefix_binds_each_roster_to_its_selected_case() -> None:
    """Swapping cases between equal-sized jobs must invalidate both rosters."""
    prefix = "tests/test_run_formal.py::TestFormalVerification::"
    bmc = "test_formal[coherent_local_atomic_sc_bmc]"
    cover = "test_formal[coherent_local_atomic_sc_cover]"
    nodes = [prefix + bmc, prefix + cover]
    rows: list[dict[str, Any]] = [
        {"shard": "A", "pytest_filter": bmc},
        {"shard": "B", "pytest_filter": cover},
    ]
    before = shard_rosters(rows, nodes)
    assert before["A"] != before["B"]
    rows[0]["pytest_filter"], rows[1]["pytest_filter"] = cover, bmc
    assert shard_rosters(rows, nodes) == {"A": before["B"], "B": before["A"]}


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


def test_three_workers_scale_two_worker_observations() -> None:
    """The full three-worker factor applies even after a two-worker pass."""
    shards, selected, _, fixture = plan()
    shards[0]["workers"] = 3
    selected["New job"] = ["proof"]
    fixture["measurements"] = {
        "proof": {"seconds": 100, "parallel_workers": 2, "source": "receipt"}
    }
    # 100 * 1.28 * 2.2 = 281.6 seconds. Both limits must round up.
    check_formal_shard_budgets(
        shards, selected, {"proof": TaskBudget(282, 282)}, fixture
    )
    for limit in (TaskBudget(281), TaskBudget(282, 281)):
        with pytest.raises(AssertionError, match="below 2.2"):
            check_formal_shard_budgets(shards, selected, {"proof": limit}, fixture)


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


_DOC_TIME_RE = (
    r"(?<![\d.])(\d[\d,]*)(?!\.\d)\s*(?:-|\s)?\s*"
    r"(seconds?|secs?|s(?![a-zA-Z0-9_])|minutes?|mins?)"
)
_DOC_HISTORY_RE = re.compile(
    r"\b(passed in|measured|measurements|took|timed out|exhausted|timeout at|"
    r"earlier runs|before this split|original|peaked|in a serial|against a)\b",
    re.I,
)


def _load_all_sby_timeouts(
    formal_dir: Path,
) -> tuple[dict[str, dict[str, int]], dict[str, list[tuple[str, int]]]]:
    """Load explicit SBY task timeouts keyed by target and by unique task name."""
    by_target: dict[str, dict[str, int]] = {}
    by_task: dict[str, list[tuple[str, int]]] = {}
    for sby_path in sorted(formal_dir.glob("*.sby")):
        source = sby_config.source(sby_path)
        tmap = {
            name: int(value)
            for name in source.tasks
            if (value := source.task(name).options.get("timeout")) is not None
        }
        by_target[sby_path.stem] = tmap
        for task_name, seconds in tmap.items():
            by_task.setdefault(task_name, []).append((sby_path.stem, seconds))
    return by_target, by_task


def _to_seconds(number: str, unit: str) -> int:
    value = int(number.replace(",", ""))
    return value * 60 if unit.lower().startswith("min") else value


def _find_stale_doc_sby_timeouts(
    text: str,
    doc_name: str,
    by_target: dict[str, dict[str, int]],
    by_task: dict[str, list[tuple[str, int]]],
) -> list[str]:
    """Return mismatches where a doc states a per-task timeout differing from .sby."""
    mismatches: list[str] = []
    lines = text.splitlines()

    def resolve(tok: str, target_hint: str | None) -> list[tuple[str, str, int]]:
        if ":" in tok:
            tgt, tsk = tok.split(":", 1)
            if tgt in by_target and tsk in by_target[tgt]:
                return [(tgt, tsk, by_target[tgt][tsk])]
            return []
        if target_hint and tok in by_target.get(target_hint, {}):
            return [(target_hint, tok, by_target[target_hint][tok])]
        if tok in by_task and len(by_task[tok]) == 1:
            tgt, secs = by_task[tok][0]
            return [(tgt, tok, secs)]
        return []

    # 1. Markdown tables carrying an Allowance column.
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if (
            line.startswith("|")
            and "allowance" in line.lower()
            and idx + 1 < len(lines)
            and re.match(r"^\|\s*---", lines[idx + 1])
        ):
            headers = [h.strip() for h in line.strip().strip("|").split("|")]
            allow_col = next(
                (c for c, h in enumerate(headers) if "allowance" in h.lower()), None
            )
            ctx = "\n".join(lines[max(0, idx - 25) : idx])
            ctx_targets = [t for t in by_target if re.search(rf"`{re.escape(t)}`", ctx)]
            target_hint = ctx_targets[-1] if ctx_targets else None
            row_idx = idx + 2
            while row_idx < len(lines) and lines[row_idx].startswith("|"):
                cells = [
                    c.strip() for c in lines[row_idx].strip().strip("|").split("|")
                ]
                if allow_col is not None and allow_col < len(cells):
                    bt = re.findall(r"`([^`]+)`", cells[0])
                    allow_cell = cells[allow_col]
                    nums = [
                        int(n.replace(",", ""))
                        for n in re.findall(r"\d[\d,]*", allow_cell)
                    ]
                    if len(bt) == 2 and bt[0] in by_target and len(nums) == 2:
                        tgt, prefix = bt
                        for suffix, doc_s in (("prove", nums[0]), ("cover", nums[1])):
                            tsk = f"{prefix}_{suffix}"
                            if tsk in by_target[tgt] and by_target[tgt][tsk] != doc_s:
                                mismatches.append(
                                    f"{doc_name}:{row_idx + 1} {tgt}:{tsk}: "
                                    f"doc={doc_s}s, sby={by_target[tgt][tsk]}s"
                                )
                    elif (
                        len(bt) == 1
                        and target_hint
                        and "cover / bmc" in headers[allow_col].lower()
                        and len(nums) == 2
                    ):
                        prefix = bt[0]
                        for suffix, doc_s in (("cover", nums[0]), ("bmc", nums[1])):
                            tsk = f"{prefix}_{suffix}"
                            if (
                                tsk in by_target[target_hint]
                                and by_target[target_hint][tsk] != doc_s
                            ):
                                mismatches.append(
                                    f"{doc_name}:{row_idx + 1} {target_hint}:{tsk}: "
                                    f"doc={doc_s}s, sby={by_target[target_hint][tsk]}s"
                                )
                    elif bt and len(nums) == 1:
                        doc_s = nums[0]
                        for tgt, tsk, sby_s in resolve(bt[0], target_hint):
                            if doc_s != sby_s:
                                mismatches.append(
                                    f"{doc_name}:{row_idx + 1} {tgt}:{tsk}: "
                                    f"doc={doc_s}s, sby={sby_s}s"
                                )
                row_idx += 1
            idx = row_idx
            continue
        idx += 1

    # 2. Target-table rows and inline/multi-line prose stating per-task limits.
    # Collapse single line breaks inside non-table paragraphs so wrapped phrases
    # such as "`coh_l1d_full_payload_bmc`\n95 minutes" are checked too.
    chunks: list[tuple[int, str, str | None, str | None]] = []
    para_start = 1
    para_lines: list[str] = []

    def flush_para() -> None:
        if para_lines:
            chunks.append((para_start, " ".join(para_lines), None, None))
            para_lines.clear()

    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            flush_para()
            continue
        if line.startswith("|"):
            flush_para()
            m_row = re.match(r"^\|\s*`([a-z0-9_]+)`(?:\s*\(`([^`]+)`\))?\s*\|", line)
            rt = m_row.group(1) if m_row and m_row.group(1) in by_target else None
            rs = m_row.group(2) if m_row and rt else None
            chunks.append((lineno, line, rt, rs))
        else:
            if not para_lines:
                para_start = lineno
            para_lines.append(line.strip())
    flush_para()

    for lineno, chunk, row_target, row_subtask in chunks:
        if row_target is not None:
            for m_whole in re.finditer(
                r"(?:within a|has a|Each proof and cover task has a|Both tasks have)"
                r"\s+"
                + _DOC_TIME_RE
                + r"(?:\s+(?:limit|allowance|budget|solver limit))?"
                + r"|"
                + _DOC_TIME_RE
                + r"\s+per task",
                chunk,
                re.I,
            ):
                if m_whole.group(1):
                    doc_s = _to_seconds(m_whole.group(1), m_whole.group(2))
                else:
                    doc_s = _to_seconds(m_whole.group(3), m_whole.group(4))
                before = chunk[max(0, m_whole.start() - 60) : m_whole.start()]
                is_named_task = bool(
                    re.search(r"`[a-z0-9_*]+`[^.;|]{0,40}$", before)
                ) and not re.search(
                    r"Each proof and cover task|Both tasks", m_whole.group(0), re.I
                )
                if is_named_task:
                    continue
                tmap = by_target[row_target]
                if row_subtask and row_subtask in tmap:
                    if tmap[row_subtask] != doc_s:
                        mismatches.append(
                            f"{doc_name}:{lineno} {row_target}:{row_subtask}: "
                            f"doc={doc_s}s, sby={tmap[row_subtask]}s"
                        )
                elif not row_subtask and tmap:
                    vals = set(tmap.values())
                    uniform_phrase = any(
                        p in m_whole.group(0).lower()
                        for p in ("within a", "per task", "both tasks", "each proof")
                    )
                    if doc_s not in vals or (uniform_phrase and len(vals) > 1):
                        mismatches.append(
                            f"{doc_name}:{lineno} {row_target}: "
                            f"doc={doc_s}s, sby={sorted(vals)}"
                        )

        # (a) `task` (..., N s/seconds/minutes)
        for m in re.finditer(
            r"`([a-z0-9_:]+)`\s*\(([^()]{0,90}?)"
            + _DOC_TIME_RE
            + r"(?:\s*(?:limit|allowance))?\)",
            chunk,
        ):
            tok, inner, num_s, unit = m.group(1), m.group(2), m.group(3), m.group(4)
            if _DOC_HISTORY_RE.search(inner) or _DOC_HISTORY_RE.search(
                chunk[max(0, m.start() - 60) : m.start()]
            ):
                continue
            doc_s = _to_seconds(num_s, unit)
            for tgt, tsk, sby_s in resolve(tok, row_target):
                if doc_s != sby_s:
                    mismatches.append(
                        f"{doc_name}:{lineno} {tgt}:{tsk}: doc={doc_s}s, sby={sby_s}s"
                    )

        # (b) (`task`, N s/seconds/minutes)
        for m in re.finditer(r"\(`([a-z0-9_:]+)`\s*,\s*" + _DOC_TIME_RE + r"\)", chunk):
            tok, num_s, unit = m.group(1), m.group(2), m.group(3)
            doc_s = _to_seconds(num_s, unit)
            for tgt, tsk, sby_s in resolve(tok, row_target):
                if doc_s != sby_s:
                    mismatches.append(
                        f"{doc_name}:{lineno} {tgt}:{tsk}: doc={doc_s}s, sby={sby_s}s"
                    )

        # (c) `task` has/uses/allows/proves ... N seconds/minutes
        for m in re.finditer(
            r"`([a-z0-9_:]+)`\s+"
            r"(?:(?:has(?:\s+a)?|have|uses|allows?|proves\b[^.;|]{0,40}\bwith\s+a)\s+)?"
            r"(?:depth\s+\d+\s+and\s+(?:a\s+)?)?"
            + _DOC_TIME_RE
            + r"(?:\s+(?:allowance|limit|SBY\s+and\s+runner\s+limit|timeout))?",
            chunk,
            re.I,
        ):
            tok, num_s, unit = m.group(1), m.group(2), m.group(3)
            phrase = m.group(0)
            # Require either a verb/allowance keyword or minutes/seconds immediately following `task`
            if not re.search(
                r"\b(has|have|uses|allows?|allowance|limit|timeout|minutes?|seconds?)\b",
                phrase,
                re.I,
            ):
                continue
            prefix = chunk[max(0, m.start() - 50) : m.start()]
            if _DOC_HISTORY_RE.search(prefix) or _DOC_HISTORY_RE.search(phrase):
                continue
            doc_s = _to_seconds(num_s, unit)
            for tgt, tsk, sby_s in resolve(tok, row_target):
                if doc_s != sby_s:
                    mismatches.append(
                        f"{doc_name}:{lineno} {tgt}:{tsk}: doc={doc_s}s, sby={sby_s}s"
                    )

    return mismatches


def test_formal_docs_match_sby_timeouts() -> None:
    """Any per-task timeout stated in formal or test docs must match its .sby file."""
    repo_root = Path(__file__).resolve().parents[1]
    by_target, by_task = _load_all_sby_timeouts(repo_root / "formal")
    mismatches: list[str] = []
    for rel in (
        "formal/README.md",
        "formal/operand_independence.md",
        "tests/README.md",
    ):
        mismatches.extend(
            _find_stale_doc_sby_timeouts(
                (repo_root / rel).read_text(), rel, by_target, by_task
            )
        )
    assert mismatches == [], "Stale per-task SBY timeouts in docs:\n" + "\n".join(
        mismatches
    )


def test_formal_doc_timeout_checker_catches_stale_figures() -> None:
    """The doc timeout checker fails on stale inline, wrapped, target-row, and table values."""
    by_target = {
        "fp_forward_wake": {"delivery_bmc": 9300, "slot2_program_bmc": 2040},
        "coherence_l1d": {"coh_l1d_full_payload_bmc": 6480},
        "store_queue_twin": {"sq_twin_default": 120, "sq_twin_cpu": 180},
        "zkt_scalar": {"mul_prove": 180, "mul_cover": 180},
    }
    by_task = {
        task: [(target, secs)]
        for target, tasks in by_target.items()
        for task, secs in tasks.items()
    }

    # Matching figures and decimal measurements pass cleanly.
    ok_doc = (
        "| `fp_forward_wake` | The 20-frame `delivery_bmc` (9,300 s) runs cleanly. |\n"
        "Serial measurements include `coh_l1d_full_payload_bmc` (2,546.0 s).\n"
    )
    assert _find_stale_doc_sby_timeouts(ok_doc, "ok.md", by_target, by_task) == []

    # Stale inline, wrapped prose, uniform target-row, and table-allowance figures fail.
    bad_doc = (
        "| `fp_forward_wake` | The 20-frame `delivery_bmc` (7,200 s) runs. |\n"
        "| `store_queue_twin` | Proves equivalence, within a 120-second limit. |\n\n"
        "The task `coh_l1d_full_payload_bmc`\n95 minutes, at depth 40.\n\n"
        "Target `zkt_scalar`:\n\n"
        "| Target / task prefix | Prove (s) | Cover (s) | Prove / cover allowance (s) |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| `zkt_scalar` `mul` | 39 | 41 | 180 / 120 |\n"
    )
    hits = _find_stale_doc_sby_timeouts(bad_doc, "bad.md", by_target, by_task)
    assert any(
        "fp_forward_wake:delivery_bmc: doc=7200s, sby=9300s" in h for h in hits
    ), hits
    assert any("store_queue_twin: doc=120s, sby=[120, 180]" in h for h in hits), hits
    assert any(
        "coherence_l1d:coh_l1d_full_payload_bmc: doc=5700s, sby=6480s" in h
        for h in hits
    ), hits
    assert any("zkt_scalar:mul_cover: doc=120s, sby=180s" in h for h in hits), hits


def test_recorded_memory_peak_bytes_reads_top_level_and_observations() -> None:
    """Extract the largest valid peak across memory_peak_bytes, peak_bytes, and observations."""
    assert recorded_memory_peak_bytes({"seconds": 10}) is None
    assert recorded_memory_peak_bytes({"seconds": 10, "memory_peak_bytes": 500}) == 500
    assert recorded_memory_peak_bytes({"seconds": 10, "peak_bytes": 750}) == 750
    assert (
        recorded_memory_peak_bytes(
            {
                "seconds": 10,
                "memory_peak_bytes": 500,
                "observations": [
                    {"seconds": 9, "peak_bytes": 900},
                    {"seconds": 11, "memory_peak_bytes": 800},
                ],
            }
        )
        == 900
    )


@pytest.mark.parametrize("bad_peak", [0, -1, True, "123", float("nan")])
def test_formal_budget_rejects_invalid_memory_peak_bytes(bad_peak: Any) -> None:
    """Malformed memory_peak_bytes or observation peaks fail budget validation."""
    shards, selected, limits, fixture = deepcopy(plan("measured"))
    fixture["measurements"]["proof"]["memory_peak_bytes"] = bad_peak
    with pytest.raises(AssertionError, match="proof: invalid memory_peak_bytes"):
        check_formal_shard_budgets(shards, selected, limits, fixture)

    shards2, selected2, limits2, fixture2 = deepcopy(plan("measured"))
    fixture2["measurements"]["proof"]["observations"] = [
        {"seconds": 900, "peak_bytes": bad_peak}
    ]
    with pytest.raises(
        AssertionError, match=r"proof: invalid observations\[0\]\.peak_bytes"
    ):
        check_formal_shard_budgets(shards2, selected2, limits2, fixture2)


def test_memory_parallel_plan_seconds_serializes_heavy_and_unrecorded_tasks() -> None:
    """Memory-capped simulation prevents heavy overlap, backfills small tasks, and isolates unknowns."""
    budget = FORMAL_MEMORY_BUDGET_BYTES  # 12.0 GB
    gb = 1_000_000_000
    # Two 10 GB tasks cannot overlap -> 200s; two 1 GB covers backfill cleanly beside them.
    tasks = [
        (Decimal(100), Decimal(100), 10 * gb, "heavy_a"),
        (Decimal(100), Decimal(100), 10 * gb, "heavy_b"),
        (Decimal(80), Decimal(80), 1 * gb, "cover_a"),
        (Decimal(80), Decimal(80), 1 * gb, "cover_b"),
    ]
    assert memory_parallel_plan_seconds(tasks, 4, budget) == Decimal(200)

    # An unrecorded task runs alone at serial_cost, while recorded small tasks overlap.
    mixed = [
        (Decimal(100), Decimal(145), None, "unknown"),
        (Decimal(80), Decimal(80), 1 * gb, "small_a"),
        (Decimal(80), Decimal(80), 1 * gb, "small_b"),
    ]
    assert memory_parallel_plan_seconds(mixed, 2, budget) == Decimal(180)

    # An over-budget task (12.7 GB > 12.0 GB) runs alone at serial_cost without deadlocking.
    over = [
        (Decimal(100), Decimal(145), 12_700_000_000, "huge"),
        (Decimal(80), Decimal(80), 1 * gb, "small_a"),
        (Decimal(80), Decimal(80), 1 * gb, "small_b"),
    ]
    assert memory_parallel_plan_seconds(over, 2, budget) == Decimal(180)

    # Heavy tasks that cannot pair with any remaining task run solo at serial_cost.
    unpairable = [
        (Decimal(100), Decimal(208), 8 * gb, "heavy_a"),
        (Decimal(100), Decimal(208), 8 * gb, "heavy_b"),
    ]
    assert memory_parallel_plan_seconds(unpairable, 3, budget) == Decimal(200)


def test_worst_case_concurrent_memory_bytes_bounds_and_unrecorded_counts() -> None:
    """Report uncapped top-W sums, capped subset maxima, and unrecorded task counts."""
    gb = 1_000_000_000
    peaks: list[int | None] = [
        int(10.75 * gb),
        int(10.50 * gb),
        int(8.50 * gb),
        int(8.24 * gb),
        int(1.18 * gb),
        None,
    ]
    uncapped, unrec = worst_case_concurrent_memory_bytes(peaks, 4, None)
    assert unrec == 1
    assert uncapped == int((10.75 + 10.50 + 8.50 + 8.24) * gb)

    capped, unrec_c = worst_case_concurrent_memory_bytes(
        peaks, 4, FORMAL_MEMORY_BUDGET_BYTES
    )
    assert unrec_c == 1
    assert capped == int((10.75 + 1.18) * gb)

    # Single recorded peak above the budget is still reported as the single-task worst case.
    oversized, _ = worst_case_concurrent_memory_bytes(
        [int(12.7 * gb), int(1.0 * gb)], 4, FORMAL_MEMORY_BUDGET_BYTES
    )
    assert oversized == int(12.7 * gb)


def test_check_formal_shard_budgets_enforces_memory_serialized_wall() -> None:
    """Memory-constrained validation rejects shards whose heavy or unrecorded tasks serialize past timeout."""
    gb = 1_000_000_000
    names = [f"h{i}" for i in range(4)]
    shards = [
        {
            "shard": "Heavy",
            "timeout_minutes": 60,
            "budget_convention": "measured",
            "workers": 4,
        }
    ]
    selected = {"Heavy": names}
    limits = {n: TaskBudget(2400, 2200) for n in names}
    fixture: dict[str, Any] = {
        "sources": {"r": {"description": "4-CPU parallel run"}},
        "measurements": {
            n: {
                "seconds": 1000,
                "source": "r",
                "parallel_workers": 4,
                "memory_peak_bytes": 8 * gb,
            }
            for n in names
        },
    }
    # Without a memory cap all four run concurrently (wall = 600 + 1000 = 1600s).
    check_formal_shard_budgets(shards, selected, limits, fixture)
    # Under a 12 GB budget no two 8 GB tasks can overlap (wall = 600 + 4000 = 4600s > 60m).
    with pytest.raises(AssertionError, match="below 2.2 x parallel measured job wall"):
        check_formal_shard_budgets(
            shards,
            selected,
            limits,
            fixture,
            memory_budget_bytes=FORMAL_MEMORY_BUDGET_BYTES,
        )

    # Parallel shards must record memory_peak_bytes for every task.
    unrec_fixture = deepcopy(fixture)
    for rec in unrec_fixture["measurements"].values():
        rec.pop("memory_peak_bytes")
    with pytest.raises(
        AssertionError, match="workers=4 requires memory_peak_bytes for every task"
    ):
        check_formal_shard_budgets(
            shards,
            selected,
            limits,
            unrec_fixture,
            memory_budget_bytes=FORMAL_MEMORY_BUDGET_BYTES,
        )

    # A workers=1 shard may omit memory_peak_bytes, and still requires 2.2x wall margin.
    serial_shards = [
        {
            "shard": "Serial",
            "timeout_minutes": 170,
            "budget_convention": "measured",
            "workers": 1,
        }
    ]
    serial_selected = {"Serial": names}
    # Wall = 600 + 4000 = 4600s; 2.2x = 10120s (168.7m) <= 170m passes.
    check_formal_shard_budgets(
        serial_shards,
        serial_selected,
        limits,
        unrec_fixture,
        memory_budget_bytes=FORMAL_MEMORY_BUDGET_BYTES,
    )
    serial_shards[0]["timeout_minutes"] = 165
    with pytest.raises(AssertionError, match="below 2.2 x measured job wall"):
        check_formal_shard_budgets(
            serial_shards,
            serial_selected,
            limits,
            unrec_fixture,
            memory_budget_bytes=FORMAL_MEMORY_BUDGET_BYTES,
        )


def test_ric3_unavailable_tasks_are_excluded_and_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the 25 rIC3 tasks outside CI selection and keep skip checks strict."""
    import os
    import subprocess

    import ci_formal
    import ci_parallel
    import test_run_formal
    import yaml  # type: ignore[import-untyped]

    root = Path(__file__).resolve().parents[1]
    ric3_tasks = ci_formal.ric3_task_names(root)
    listed = ci_formal.RIC3_UNAVAILABLE_TASKS
    assert set(listed) == ric3_tasks
    assert len(listed) == 25, sorted(listed)
    assert sum(t.startswith("frost_tag_controller_open_") for t in listed) == 11
    assert sum(t.startswith("rvy_sail_ref_sail_") for t in listed) == 6
    assert sum(t.startswith("rvy_sail_ref_hybrid_") for t in listed) == 8
    assert all(
        reason == ci_formal.RIC3_UNAVAILABLE_REASON for reason in listed.values()
    )

    # None of the 25 may be selected in FORMAL_TARGETS (required CI); all stay
    # runnable explicitly via --target (all_formal_targets).
    ci_selected = {
        f"{t.name}_{task}" for t in test_run_formal.FORMAL_TARGETS for task in t.tasks
    }
    all_defined = {
        f"{t.name}_{task}"
        for t in test_run_formal.all_formal_targets()
        for task in t.tasks
    }
    assert ci_selected.isdisjoint(listed), sorted(ci_selected & set(listed))
    assert set(listed) <= all_defined, sorted(set(listed) - all_defined)

    # Shard expression reporting picks out each shard's not-run tasks.
    assert len(ci_formal.ric3_not_run_for_expression("tag_controller")) == 11
    assert len(ci_formal.ric3_not_run_for_expression("(rvy and hybrid)")) == 8

    # Formal skip checking stays strict: an un-reused rIC3 skip is rejected.
    reuse_report = tmp_path / "reuse.jsonl"
    reuse_report.write_text("", encoding="utf-8")
    monkeypatch.setenv("FROST_REUSE_REPORT", str(reuse_report))
    sample = "frost_tag_controller_open_tagctl_open_e2e_prove"
    node = f"tests/test_run_formal.py::TestFormalVerification::test_formal[{sample}]"
    with pytest.raises(ValueError, match="Unexpected formal skips"):
        ci_parallel.check_completions(
            "formal",
            [node],
            [{"nodeid": node, "outcome": "skipped"}],
            str(tmp_path / "memory.jsonl"),
        )

    # Workflow summary prints the not-run list to stderr and step summary on
    # both fresh runs (CHECK_QUEUE=true) and warm reuse hits (CHECK_QUEUE=false).
    from _pytest.mark.expression import Expression

    ci = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    for shard in ci["jobs"]["test-formal"]["strategy"]["matrix"]["include"]:
        expr = shard["pytest_filter"]
        compiled = Expression.compile(expr)
        expected_matches = [
            name
            for name in sorted(listed)
            if compiled.evaluate(
                lambda word, /, **kw: (
                    not kw
                    and word.casefold()
                    in (
                        f"tests/test_run_formal.py::TestFormalVerification"
                        f"::test_formal[{name}]"
                    ).casefold()
                )
            )
        ]
        assert ci_formal.ric3_not_run_for_expression(expr) == expected_matches, shard[
            "shard"
        ]

    cli = subprocess.run(
        [
            "python3",
            "-S",
            str(root / "tests/ci_formal.py"),
            "ric3-not-run",
            "tag_controller",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    tagctl_expected = sorted(
        t for t in listed if t.startswith("frost_tag_controller_open_")
    )
    assert cli.stdout.strip() == ci_formal.format_ric3_not_run(tagctl_expected)

    summary_step = next(
        s for s in ci["jobs"]["test-formal"]["steps"] if s.get("id") == "proof-summary"
    )
    run_script = (
        summary_step["run"]
        .replace("tests/ci_reuse.py", str(root / "tests/ci_reuse.py"))
        .replace("tests/ci_formal.py", str(root / "tests/ci_formal.py"))
    )

    # Path 1: fresh queue run (CHECK_QUEUE=true).
    (tmp_path / "formal-queue.json").write_text(
        json.dumps(
            {
                "tasks": [{"nodeid": "example", "outcome": "passed"}],
                "ric3_not_run": [sample],
                "ric3_not_run_count": 1,
            }
        ),
        encoding="utf-8",
    )
    step_out = tmp_path / "gh_output"
    step_sum = tmp_path / "gh_summary"
    proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "true",
            "SHARD": "RVY tag controller",
            "PYTEST_FILTER": "tag_controller",
            "GITHUB_OUTPUT": str(step_out),
            "GITHUB_STEP_SUMMARY": str(step_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    expected_note = ci_formal.format_ric3_not_run([sample])
    assert expected_note in proc.stderr
    assert expected_note in step_sum.read_text(encoding="utf-8")

    # Path 2: warm reuse hit (CHECK_QUEUE=false, no formal-queue.json).
    (tmp_path / "formal-queue.json").unlink()
    warm_sum = tmp_path / "gh_summary_warm"
    warm_filter = (
        "((rvy and hybrid) or pointer_masking_hybrid) and not lq_l0_store_update"
    )
    warm_expected = sorted(t for t in listed if t.startswith("rvy_sail_ref_hybrid_"))
    warm_note = ci_formal.format_ric3_not_run(warm_expected)
    warm_proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "false",
            "SHARD": "RVY Zyhybrid",
            "PYTEST_FILTER": warm_filter,
            "GITHUB_OUTPUT": str(tmp_path / "gh_output_warm"),
            "GITHUB_STEP_SUMMARY": str(warm_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert warm_note in warm_proc.stderr
    assert warm_note in warm_sum.read_text(encoding="utf-8")

    # Warm reuse hit on an unaffected shard prints no Not run line.
    clean_sum = tmp_path / "gh_summary_clean"
    clean_proc = subprocess.run(
        ["bash", "-ec", run_script],
        cwd=tmp_path,
        env={
            **os.environ,
            "CHECK_QUEUE": "false",
            "SHARD": "Vector FP 512",
            "PYTEST_FILTER": "test_vec_fp_512",
            "GITHUB_OUTPUT": str(tmp_path / "gh_output_clean"),
            "GITHUB_STEP_SUMMARY": str(clean_sum),
            "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
        },
        text=True,
        capture_output=True,
        check=True,
    )
    assert "Not run (" not in clean_proc.stderr
    assert "Not run (" not in clean_sum.read_text(encoding="utf-8")

    # Malformed and unsupported expressions match pytest's verdict and fail closed.
    probe_exprs = [
        "",
        "   \t  ",
        "tag_controller\n",
        "tag_controller|hybrid",
        "tag_controller&hybrid",
        "tag_controller*",
        "tag_controller$1",
        "tag_controller;hybrid",
        "'tag_controller'",
        '"tag_controller"',
        "tag_controller and",
        "and tag_controller",
        "tag_controller or",
        "not",
        "(tag_controller",
        "tag_controller)",
        "()",
        "tag_controller hybrid",
        "a:b+c-d.e[f]\\g/h",
    ]
    for expr in probe_exprs:
        try:
            compiled = Expression.compile(expr)
        except SyntaxError:
            pytest_ok = False
            pytest_matches: list[str] | None = None
        else:
            pytest_ok = True
            pytest_matches = [
                name
                for name in sorted(listed)
                if compiled.evaluate(
                    lambda word, /, **kw: (
                        not kw
                        and word.casefold()
                        in (
                            f"tests/test_run_formal.py::TestFormalVerification"
                            f"::test_formal[{name}]"
                        ).casefold()
                    )
                )
            ]
        if pytest_ok:
            assert ci_formal.ric3_not_run_for_expression(expr) == pytest_matches, expr
        else:
            with pytest.raises(ValueError):
                ci_formal.ric3_not_run_for_expression(expr)
            bad_cli = subprocess.run(
                [
                    "python3",
                    "-S",
                    str(root / "tests/ci_formal.py"),
                    "ric3-not-run",
                    expr,
                ],
                text=True,
                capture_output=True,
            )
            assert bad_cli.returncode != 0, expr
            assert "ci_formal:" in bad_cli.stderr, (expr, bad_cli.stderr)
            bad_warm = subprocess.run(
                ["bash", "-ec", run_script],
                cwd=tmp_path,
                env={
                    **os.environ,
                    "CHECK_QUEUE": "false",
                    "SHARD": "RVY tag controller",
                    "PYTEST_FILTER": expr,
                    "GITHUB_OUTPUT": str(tmp_path / "gh_output_bad"),
                    "GITHUB_STEP_SUMMARY": str(tmp_path / "gh_summary_bad"),
                    "FROST_REUSE_REPORT": "ci-reuse-report.jsonl",
                },
                text=True,
                capture_output=True,
            )
            assert bad_warm.returncode != 0, expr
            assert "ci_formal:" in bad_warm.stderr, (expr, bad_warm.stderr)
