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

"""Check complete shard packing and failure propagation from isolated workers."""

from __future__ import annotations

import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import yosys_equivalence_shards as shards

from yosys_equivalence_shards import (
    CONTAINER_MEMORY_BYTES,
    JOB_MINUTES,
    MAX_SHARDS,
    PARENT_MEMORY_BYTES,
    SETUP_SECONDS,
    TARGET_SHARDS,
    case_budget,
    load_profile,
    proof_matrix,
    run_shard,
)
from yosys_slang_equiv import CASE_SECONDS, VIEWS


def test_current_inventory_has_exactly_one_comparison_per_variant() -> None:
    """Repack the recorded complete current inventories with measured resource limits."""
    profile = load_profile()
    inventory = profile["inventory"]
    assert set(inventory) == set(VIEWS)
    plan = proof_matrix(inventory, CASE_SECONDS, profile=profile)["include"]
    assert len(plan) == TARGET_SHARDS
    assert Counter(
        (row["view"], ident) for row in plan for ident in row["cases"]
    ) == Counter((view, ident) for view, ids in inventory.items() for ident in ids)
    assert all(row["seconds"] + SETUP_SECONDS < JOB_MINUTES * 60 * 0.8 for row in plan)
    assert all(row["memory_bytes"] <= CONTAINER_MEMORY_BYTES for row in plan)
    assert any(row["workers"] > 1 and len(row["cases"]) > 5 for row in plan)
    for row in plan:
        budgets = [
            case_budget(row["view"], ident, profile, CASE_SECONDS)
            for ident in row["cases"]
        ]
        assert all(row["workers"] <= budget[2] for budget in budgets)
        assert (
            max(budget[1] for budget in budgets) * row["workers"] + PARENT_MEMORY_BYTES
            == row["memory_bytes"]
        )
    # Descending job order puts the measured tail at the front of the queue.
    assert [row["seconds"] for row in plan] == sorted(
        (row["seconds"] for row in plan), reverse=True
    )
    assert proof_matrix(inventory, CASE_SECONDS, profile=profile) == {"include": plan}
    assert max(row["seconds"] for row in plan) < 2 * statistics.median(
        row["seconds"] for row in plan
    )


def test_longest_first_packing_balances_worker_lanes() -> None:
    """Unequal comparisons should balance by duration rather than module count."""
    samples = {
        str(i): {"seconds": seconds, "peak_bytes": 100_000_000, "memory_complete": True}
        for i, seconds in enumerate([100] * 8 + [10] * 80)
    }
    plan = proof_matrix(
        {"generic": list(samples)},
        CASE_SECONDS,
        profile={"cases": {"generic": samples}},
        target=2,
    )["include"]
    assert [row["seconds"] for row in plan] == [200, 200]
    assert all(row["workers"] == 4 for row in plan)
    assert all(len(row["cases"]) == 44 for row in plan)


def test_small_selection_shares_one_shard_without_adding_unselected_modules() -> None:
    """Scale runner starts by selected work, with exact coverage of the subset."""
    samples = {
        str(i): {"seconds": 10, "peak_bytes": 100_000_000, "memory_complete": True}
        for i in range(2000)
    }
    profile = {"cases": {"generic": samples}, "inventory": {"generic": list(samples)}}
    selected = ["4", "17", "29", "53", "91"]
    plan = proof_matrix({"generic": selected}, CASE_SECONDS, profile=profile)["include"]
    assert len(plan) == 1
    assert Counter(plan[0]["cases"]) == Counter(selected)
    assert plan[0]["workers"] == 4
    assert plan[0]["memory_bytes"] <= CONTAINER_MEMORY_BYTES
    assert proof_matrix({"generic": []}, CASE_SECONDS, profile=profile) == {
        "include": []
    }


def test_recent_partial_and_empty_selections_preserve_exact_coverage() -> None:
    """Replan actual selections without expanding them to the complete inventory."""
    evidence = json.loads(
        (
            shards.ROOT / "tests/fixtures/ci_yosys_equivalence_selections.json"
        ).read_text()
    )
    for sample in evidence["samples"]:
        if sample["complete"]:
            continue
        selection = sample.get("selection", {})
        rows = proof_matrix(selection, CASE_SECONDS)["include"]
        assert len(rows) < TARGET_SHARDS
        assert Counter(
            (row["view"], ident) for row in rows for ident in row["cases"]
        ) == Counter(
            (view, ident)
            for view, identifiers in selection.items()
            for ident in identifiers
        )
        assert sum(len(row["cases"]) for row in rows) == sample["total"]
        assert all(row["memory_bytes"] <= CONTAINER_MEMORY_BYTES for row in rows)
        if not sample["total"]:
            assert rows == []


def test_unknown_variants_are_kept_and_run_alone() -> None:
    """A missing receipt changes scheduling, never coverage or proof semantics."""
    plan = proof_matrix({"generic": ["new"]}, CASE_SECONDS, profile={})["include"]
    assert len(plan) == 1
    assert plan[0]["cases"] == ["new"]
    assert plan[0]["workers"] == 1
    assert plan[0]["memory_bytes"] == CONTAINER_MEMORY_BYTES
    assert plan[0]["seconds"] == CASE_SECONDS
    assert proof_matrix({}, CASE_SECONDS, profile={}) == {"include": []}
    with pytest.raises(ValueError, match="duplicate"):
        proof_matrix({"generic": ["same", "same"]}, CASE_SECONDS, profile={})
    with pytest.raises(ValueError, match="headroom"):
        proof_matrix(
            {"generic": [str(i) for i in range(10)]}, CASE_SECONDS, profile={}, target=1
        )


def test_many_unmeasured_variants_add_shards_instead_of_failing() -> None:
    """A large new-module change spreads over more jobs, never a failed plan."""
    selections = {
        view: [f"{view}-new-{index}" for index in range(200)] for view in VIEWS
    }
    plan = proof_matrix(selections, CASE_SECONDS, profile={})["include"]
    assert TARGET_SHARDS < len(plan) <= MAX_SHARDS
    assert Counter(
        (row["view"], ident) for row in plan for ident in row["cases"]
    ) == Counter((view, ident) for view, ids in selections.items() for ident in ids)
    assert all(row["seconds"] + SETUP_SECONDS < JOB_MINUTES * 60 * 0.8 for row in plan)
    assert sorted(row["shard"] for row in plan) == list(range(len(plan)))
    # The matrix limit still bounds the plan; an explicit target is never grown.
    with pytest.raises(ValueError, match="headroom"):
        proof_matrix(
            {"generic": [str(i) for i in range(2000)]}, CASE_SECONDS, profile={}
        )
    with pytest.raises(ValueError, match="headroom"):
        proof_matrix(selections, CASE_SECONDS, profile={}, target=TARGET_SHARDS)


def test_incomplete_memory_measurements_cannot_enable_parallel_proofs() -> None:
    """Earlier stages' peaks cannot bound a solver that timed out without a peak."""
    profile = {
        "cases": {
            "generic": {
                "censored": {
                    "seconds": 900,
                    "peak_bytes": 100_000_000,
                    "memory_complete": False,
                }
            }
        }
    }
    seconds, memory, workers = case_budget("generic", "censored", profile, CASE_SECONDS)
    assert seconds == 900
    assert workers == 1
    assert memory + PARENT_MEMORY_BYTES == CONTAINER_MEMORY_BYTES


FAKE_WORKER = """\
import argparse, json, os, signal, subprocess, sys, time
from pathlib import Path
p = argparse.ArgumentParser()
for name in ('directory', 'view', 'cases', 'result-file'): p.add_argument('--' + name)
a = p.parse_args()
ident = json.loads(a.cases)[0]
target = Path(a.result_file)
# No stand-in worker outlives this, whatever the shard does with it.
signal.alarm(120)
if ident in ('killed', 'timeout'):
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], process_group=0)
    pid_file = target.parent / (ident + '.pid')
    staged = pid_file.with_suffix('.tmp')
    staged.write_text(str(child.pid))
    staged.replace(pid_file)
    if ident == 'killed': os.kill(os.getpid(), signal.SIGKILL)
    signal.pause()
if ident == 'exit124': sys.exit(124)
if ident == 'missing': sys.exit(0)
target.write_text(json.dumps([{'id': 'other' if ident == 'wrong' else ident, 'status': 'fail' if ident == 'failed' else 'pass'}]))
if ident == 'badexit': sys.exit(1)
"""


def worker_fixture(tmp_path: Path, cases: list[str]) -> tuple[dict, list[str]]:
    """Provide deterministic subprocess outcomes without invoking synthesis tools."""
    work = tmp_path / "generic"
    work.mkdir()
    (work / "inventory.json").write_text(
        json.dumps(
            [dict(id=ident, module=ident, instance="top/" + ident) for ident in cases]
        )
    )
    script = tmp_path / "worker.py"
    script.write_text(FAKE_WORKER)
    shard = dict(view="generic", cases=cases, workers=2, memory_bytes=2_000_000_000)
    return shard, [sys.executable, str(script)]


@pytest.mark.parametrize(
    "failure", ["killed", "timeout", "exit124", "missing", "wrong", "failed", "badexit"]
)
def test_worker_failure_never_becomes_a_passing_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Name the failed module, finish peers, and reap a dead worker's tool group."""
    shard, command = worker_fixture(tmp_path, [failure, "passing", "later"])
    receipts = tmp_path / "generic/receipts"
    receipts.mkdir()
    # A previous pass must not conceal a crash or a missing receipt.
    (receipts / f"{failure}.json").write_text(
        json.dumps([{"id": failure, "status": "pass"}])
    )
    watchdog = 60
    if failure == "timeout":
        # The shard's clock stands still until the stalled worker has spawned its
        # tool and both passing comparisons have finished in the other slot. It
        # then reads one second short of the limit, and then one second past it.
        now = 0.0
        readings = iter((watchdog - 1.0, watchdog + 1.0))

        def poll(delay: float) -> None:
            nonlocal now
            if (receipts / "timeout.pid").is_file():
                rows = json.loads((receipts.parent / "results.json").read_text())
                if all(row["status"] == "pass" for row in rows if row["id"] != failure):
                    now = next(readings, now)
            time.sleep(delay)

        monkeypatch.setattr(
            shards, "time", SimpleNamespace(monotonic=lambda: now, sleep=poll)
        )
    with pytest.raises(RuntimeError, match=failure):
        run_shard(tmp_path, shard, watchdog, command=command)
    results = {
        r["id"]: r for r in json.loads((tmp_path / "generic/results.json").read_text())
    }
    assert set(results) == set(shard["cases"])
    assert results[failure]["status"] == "fail"
    assert results["passing"]["status"] == results["later"]["status"] == "pass"
    if failure in ("killed", "timeout"):
        if failure == "timeout":
            assert results[failure]["error"] == "comparison timed out"
            # It was left alone at the reading short of the limit.
            assert results[failure]["seconds"] == watchdog + 1.0
        pid = int((receipts / f"{failure}.pid").read_text())
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            stat = Path(f"/proc/{pid}/stat")
            try:
                state = stat.read_text().rsplit(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                break
            if state == "Z":
                break
            time.sleep(0.01)
        else:
            pytest.fail("comparison cleanup left a tool process running")


def test_shard_deadline_records_unstarted_modules_as_failures(tmp_path: Path) -> None:
    """An exhausted job allowance must not leave only the passing subset in results."""
    shard, command = worker_fixture(tmp_path, ["one", "two", "three"])
    with pytest.raises(RuntimeError, match="one, two, three"):
        run_shard(tmp_path, shard, 1, command=command, shard_seconds=0)
    results = json.loads((tmp_path / "generic/results.json").read_text())
    assert {r["id"] for r in results} == set(shard["cases"])
    assert all(r["status"] == "fail" for r in results)


def test_success_requires_every_module_receipt(tmp_path: Path) -> None:
    """Accept the shard only after all selected workers have reported a pass."""
    shard, command = worker_fixture(tmp_path, ["first", "second", "third"])
    run_shard(tmp_path, shard, 60, command=command)
    results = json.loads((tmp_path / "generic/results.json").read_text())
    assert len(results) == 3 and all(r["status"] == "pass" for r in results)
    shards.verify_shard_evidence(tmp_path, shard)
    (tmp_path / "generic/receipts/second.json").unlink()
    with pytest.raises(ValueError, match="Incomplete"):
        shards.verify_shard_evidence(tmp_path, shard)


def test_worker_launch_failure_records_every_selected_module(tmp_path: Path) -> None:
    """A failed executable lookup must identify each affected comparison."""
    shard, _ = worker_fixture(tmp_path, ["first", "second"])
    with pytest.raises(RuntimeError, match="first, second"):
        run_shard(tmp_path, shard, 1, command=[str(tmp_path / "absent")])
    results = json.loads((tmp_path / "generic/results.json").read_text())
    assert len(results) == 2 and all(r["status"] == "fail" for r in results)


def test_supervisor_interruption_keeps_a_complete_failure_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace stale aggregate results and identify all unfinished comparisons."""
    shard, command = worker_fixture(tmp_path, ["first", "second"])
    target = tmp_path / "generic/results.json"
    target.write_text('[{"id":"stale","status":"pass"}]')

    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(shards.subprocess, "Popen", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_shard(tmp_path, shard, 1, command=command)
    results = json.loads(target.read_text())
    assert {r["id"] for r in results} == {"first", "second"}
    assert all(r["status"] == "fail" for r in results)
