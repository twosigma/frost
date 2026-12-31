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

"""Contract tests for the order of the CI jobs and the setup each job does."""

from __future__ import annotations

import configparser
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

import ci_formal
import ci_startup_plan
from ci_landing_guard import HOST_TESTS
from ci_matrix import workflow_jobs
from ci_sim_plan import registry_tests
from ci_verilator import HOSTED_SECONDS_FILE, job_matrix

ROOT = Path(__file__).resolve().parents[1]
SUBMODULE_ACTION = "./.github/actions/submodules"
# The standard hosted-runner limit of the account that runs the workflow.
RUNNER_LIMIT = 20


def _submodules() -> set[str]:
    parser = configparser.ConfigParser()
    parser.read(ROOT / ".gitmodules")
    return {parser[section]["path"] for section in parser.sections()}


def _fetch_step(job: dict[str, Any]) -> dict[str, Any] | None:
    for step in job.get("steps", []):
        if step.get("uses") == SUBMODULE_ACTION:
            found: dict[str, Any] = step
            return found
    return None


def _fetched(step: dict[str, Any]) -> set[str]:
    with_ = step.get("with", {})
    return set(with_.get("paths", "").split()) | set(with_.get("recursive", "").split())


def test_big_matrices_cap_their_concurrency_at_the_runner_limit() -> None:
    """Cap the matrices of the two longest families at the runner limit.

    The intent is that GitHub creates the jobs in matrix order, which lists the
    longest first, and holds back those beyond the cap. GitHub does not promise
    that order at dispatch, so this checks the setting; only a run shows the
    start order.
    """
    jobs = workflow_jobs()
    for name in ("test-verilator", "test-formal"):
        assert jobs[name]["strategy"]["max-parallel"] == RUNNER_LIMIT, name


def test_shorter_simulation_matrices_leave_room_for_long_jobs_on_main() -> None:
    """Bound the competing fan-out at the simulator barrier, even with full queues."""
    jobs = workflow_jobs()
    competing = {
        name: job
        for name, job in jobs.items()
        if "build-sim-models" in job.get("needs", []) and name != "test-verilator"
    }
    assert {"test-rvv", "test-pa-width", "test-arch-compliance"} <= competing.keys()
    slots = 0
    for name, job in competing.items():
        if "strategy" not in job:
            slots += 1
            continue
        limit = job["strategy"]["max-parallel"]
        if name == "test-pa-width":
            # Bound main and the optional sweep without serializing the 15
            # boundary jobs ahead of the coverage join.
            assert limit == (
                "${{ (github.event_name == 'push' || "
                "(github.event_name == 'workflow_dispatch' && inputs.pa_width_sweep)) "
                "&& 2 || 256 }}"
            )
            slots += 2
            continue
        complete_campaign = (
            r"inputs\.campaign == 'complete' && 9 \|\| " if name == "test-rvv" else ""
        )
        match = re.fullmatch(
            r"\$\{\{ github\.event_name == 'push' && ([1-9]\d*) \|\| "
            + complete_campaign
            + r"256 \}\}",
            limit,
        )
        assert match, (name, limit)
        slots += int(match[1])
    assert slots < RUNNER_LIMIT


# Each planner input holds the solo and concurrent costs, peak bytes and node ID.
FormalTasks = dict[str, tuple[Decimal, Decimal, int | None, str]]


@pytest.fixture(scope="module")
def formal_tasks_by_shard() -> dict[str, FormalTasks]:
    """Select the recorded costs once for dispatch estimates and worker replay."""
    from _pytest.mark.expression import Expression

    budget = ci_formal.FORMAL_MEMORY_BUDGET_BYTES
    records = ci_formal.load_formal_budgets()["measurements"]
    by_shard = {}
    for shard in workflow_jobs()["test-formal"]["strategy"]["matrix"]["include"]:
        name, workers = shard["shard"], shard["workers"]
        expression = Expression.compile(shard["pytest_filter"])
        tasks: FormalTasks = {}
        for node, record in records.items():
            if not expression.evaluate(
                lambda word, /, **kw: not kw and word.casefold() in node.casefold()
            ):
                continue
            peak = ci_formal.recorded_memory_peak_bytes(record)
            serial = ci_formal.planned_task_seconds(record)
            parallel = serial
            if (
                peak is not None
                and peak <= budget
                and record.get("parallel_workers", 1) < workers
            ):
                parallel *= ci_formal.PARALLEL_CONTENTION_FACTOR[workers]
            tasks[node] = (serial, parallel, peak, node)
        assert tasks, name
        by_shard[name] = tasks
    return by_shard


def test_formal_shards_are_listed_longest_first_by_hosted_duration(
    formal_tasks_by_shard: dict[str, FormalTasks],
) -> None:
    """Round each plan up before breaking ties by stable memory index."""
    shards = workflow_jobs()["test-formal"]["strategy"]["matrix"]["include"]
    hosted = json.loads(HOSTED_SECONDS_FILE.read_text())
    assert len(formal_tasks_by_shard) == len(shards)
    assert hosted["formal"].keys() == formal_tasks_by_shard.keys()
    assert hosted["estimated"].keys() == formal_tasks_by_shard.keys()
    order = []
    for shard in shards:
        name = shard["shard"]
        plan = ci_formal.SETUP_SECONDS + ci_formal.memory_parallel_plan_seconds(
            list(formal_tasks_by_shard[name].values()),
            shard["workers"],
            ci_formal.FORMAL_MEMORY_BUDGET_BYTES,
        )
        seconds = hosted["formal"][name]
        assert type(seconds) is int and seconds == math.ceil(plan), name
        total = re.search(r"totals ([0-9.]+) s\.$", hosted["estimated"][name])
        assert total and Decimal(total[1]) == plan, name
        order.append((-seconds, shard["memory_index"]))
    assert order == sorted(order)


def test_reordering_keeps_artifacts_attached_to_their_shards() -> None:
    """A duration refresh must not renumber coverage or memory uploads."""
    from ci_matrix import coverage_artifacts

    jobs = workflow_jobs()
    formal = jobs["test-formal"]
    rows = formal["strategy"]["matrix"]["include"]
    indices = {row["shard"]: row["memory_index"] for row in rows}
    assert len(set(indices.values())) == len(rows)
    retired = {41, 44, 47, 48, 56, 59, 60, 61, 62, 63, 68}
    assert retired.isdisjoint(indices.values())
    assert indices["Coherence L1D 1"] == 0
    assert indices["Other tasks"] == 33
    assert indices["Coherence L1D serial 1"] == 34
    assert any(
        step.get("with", {}).get("name") == "formal-memory-${{ matrix.memory_index }}"
        for step in formal["steps"]
    )
    artifacts = coverage_artifacts(jobs)
    assert (
        artifacts["coverage-job-test-verilator-0"]
        == "test-verilator / Unit Tests B / bram"
    )
    assert artifacts["coverage-job-test-verilator-13"] == (
        "test-verilator / Real Programs (C library and RTOS) / ddr"
    )
    assert artifacts["coverage-job-test-verilator-144"] == (
        "test-verilator / Real Programs (Debug program buffer) / bram"
    )
    assert any(
        row["artifact_index"] == 145
        and row["mem_config"] == "ddr"
        and row["shard"]["name"] == "Real Programs (Debug program buffer)"
        for row in job_matrix(coverage_only=False)["include"]
    )
    # Retire the former combined BRAM slot. The three replacements must
    # keep their own coverage names even when their dispatch order changes.
    assert "coverage-job-test-verilator-27" not in artifacts
    for index, group in enumerate(("trap pair", "probes", "fuzz"), start=146):
        assert artifacts[f"coverage-job-test-verilator-{index}"] == (
            f"test-verilator / Real Programs (Fetch and branch prediction, {group}) / bram"
        )
    assert artifacts["coverage-job-test-verilator-153"] == (
        "test-verilator / Unit Tests F / bram"
    )
    assert artifacts["coverage-job-test-verilator-154"] == (
        "test-verilator / Unit Tests G / bram"
    )
    assert artifacts["coverage-job-test-verilator-155"] == (
        "test-verilator / Unit Tests H / bram"
    )
    assert artifacts["coverage-job-test-verilator-156"] == (
        "test-verilator / Unit Tests I / bram"
    )
    assert artifacts["coverage-job-test-verilator-158"] == (
        "test-verilator / Unit Tests J / bram"
    )
    # Retired single-worker shard slots keep their reserved indices; packed
    # replacements append at 159..162 without renumbering earlier artifacts.
    active_by_index = {
        row["artifact_index"]: f"{row['mem_config']}/{row['shard']['name']}"
        for row in job_matrix(coverage_only=False)["include"]
    }
    retired_indices = {18, 23, 26, 27, 48, 57, 66, 68, 75, 77, 79, 80, 95, 105, 120}
    assert not (retired_indices & active_by_index.keys())
    assert active_by_index[159] == "bram/Real Programs (Memory and cache benchmarks)"
    assert active_by_index[160] == "ddr/Real Programs (Memory and cache benchmarks)"
    assert active_by_index[161] == "bram/Real Programs (CoreMark-PRO / long)"
    assert active_by_index[162] == "ddr/Real Programs (CoreMark-PRO / long)"
    assert active_by_index[163] == "bram/Real Programs (Vector programs, BF16)"
    assert active_by_index[164] == "ddr/Real Programs (Vector programs, BF16)"


@pytest.mark.parametrize("toggle", [False, True])
def test_physical_map_units_use_the_budgeted_bram_jobs(toggle: bool) -> None:
    """Exercise the matrix selectors used for both modes of hosted coverage."""
    expected = {
        "dmmu_pa56": [("bram", "Unit Tests E")],
        "immu_pa56": [("bram", "Unit Tests B")],
        "ptw_pa56": [("bram", "Unit Tests B")],
        "ptw_relocated_ddr": [("bram", "Unit Tests B")],
    }
    owners: dict[str, list[tuple[str, str]]] = {case: [] for case in expected}
    for row in job_matrix(coverage_only=toggle)["include"]:
        shard = row["shard"]
        if shard["name"].startswith("Unit Tests"):
            for case in expected.keys() & set(registry_tests(row)):
                assert row["mem_config"] in shard["coverage"]
                owners[case].append((row["mem_config"], shard["name"]))
    assert owners == expected


def test_parallel_formal_jobs_follow_their_memory_plan(
    formal_tasks_by_shard: dict[str, FormalTasks],
) -> None:
    """Replay every parallel job through the worker's own queue.

    The planner behind the job budgets and the queue the workers share are
    separate code. With the planned durations, both must finish at the same
    time, overlapping tasks must fit the memory budget, and a task above the
    budget must run alone.
    """
    import ci_parallel
    from ci_parallel_worker import select_next_task

    budget = ci_formal.FORMAL_MEMORY_BUDGET_BYTES
    estimates = ci_parallel._formal_duration_estimates()
    worker_peaks = ci_parallel._formal_memory_peaks()
    peaks: dict[str, int | None] = {**worker_peaks}
    shards = workflow_jobs()["test-formal"]["strategy"]["matrix"]["include"]
    parallel = [shard for shard in shards if shard["workers"] > 1]
    assert Counter(row["workers"] for row in shards) == {1: 11, 2: 56, 3: 6}
    assert {
        row["memory_index"]: (row["shard"], row["timeout_minutes"])
        for row in parallel
        if row["workers"] == 3
    } == {
        7: ("Coherence L1D 8", 330),
        8: ("Coherence L1D 9", 330),
        24: ("Load and store queues 1", 360),
        64: ("Coherence system serial 15", 360),
        65: ("Coherence system serial 16", 360),
        72: ("Core and vector serial 6", 360),
    }
    for shard in parallel:
        name, workers = shard["shard"], shard["workers"]
        tasks = formal_tasks_by_shard[name]
        if workers == 3:
            largest = sorted((worker_peaks[node] for node in tasks), reverse=True)
            assert len(largest) >= 3 and sum(largest[:3]) < budget, name
        pending = ci_parallel._order_longest_first(list(tasks), estimates)
        running: dict[str, dict[str, Any]] = {}
        now = Decimal(0)
        while pending or running:
            while pending and len(running) < workers:
                action, index = select_next_task(pending, running, peaks, budget)
                if action != "run":
                    break
                assert index is not None
                serial, slowed, peak, node = tasks[pending.pop(index)]
                assert estimates[node] == float(serial), (name, node)
                assert peak is not None and peaks[node] == peak, (name, node)
                # With nothing left that fits beside it, a task runs alone.
                alone = not running and all(
                    peak + worker_peaks[other] > budget for other in pending
                )
                running[node] = {
                    "memory_bytes": peak,
                    "exclusive": peak > budget,
                    "end": now + (serial if alone else slowed),
                }
                assert len(running) == 1 or (
                    sum(entry["memory_bytes"] for entry in running.values()) <= budget
                ), (name, sorted(running))
            now = min(entry["end"] for entry in running.values())
            running = {
                node: entry for node, entry in running.items() if entry["end"] > now
            }
        assert now == ci_formal.memory_parallel_plan_seconds(
            list(tasks.values()), workers, budget
        ), name


def test_jobs_fetch_only_the_submodules_they_build_against() -> None:
    """Check every job that fetches fewer submodules than the checkout action."""
    known = _submodules()
    jobs = workflow_jobs()
    for name, job in jobs.items():
        steps = job.get("steps", [])
        uses_checkout_submodules = any(
            step.get("uses", "").startswith("actions/checkout@")
            and step.get("with", {}).get("submodules")
            for step in steps
        )
        fetch = _fetch_step(job)
        assert not uses_checkout_submodules, name
        assert all("git submodule update" not in step.get("run", "") for step in steps)
        if fetch is None and name != "test-pa-width":
            continue
        if name == "test-verilator":
            assert fetch and fetch["if"] == (
                "matrix.shard.submodules && steps.reuse.outputs.run != 'false'"
            )
            assert fetch["with"] == {"paths": "${{ matrix.shard.submodules }}"}
        elif name == "test-verilator-tier1":
            assert fetch and fetch["if"] == "matrix.shard.submodules"
            assert fetch["with"] == {"paths": "${{ matrix.shard.submodules }}"}
        elif fetch:
            assert _fetched(fetch) <= known, (name, _fetched(fetch) - known)
        # The entrypoint of the image fetches every missing submodule unless
        # told not to, so each container the job starts must carry the switch.
        assert job["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1", name
        for step in steps:
            for line in str(step.get("run", "")).splitlines():
                if "docker run" in line and "frost-demo:local" not in line:
                    assert "-e FROST_SKIP_SUBMODULE_INIT" in line, (name, line)


SUBMODULE_NEEDLES = {
    "sw/apps/riscv_tests/riscv-tests": re.compile(r"riscv-tests"),
    "linux/buildroot": re.compile(r"linux/buildroot(?!-)"),
    "sw/apps/arch_test/riscv-arch-test": re.compile(r"riscv-arch-test"),
}


def submodule_users(apps: set[str], path: str) -> list[str]:
    """Name the apps whose build files, or the shared makefiles, use a submodule."""
    needle = SUBMODULE_NEEDLES[path]
    shared = "\n".join(p.read_text() for p in sorted((ROOT / "sw/common").glob("*.mk")))
    users = []
    for app in sorted(apps):
        directory = ROOT / "sw/apps" / app
        if not directory.is_dir():
            continue
        text = shared
        for found in sorted(directory.iterdir()):
            if found.is_file() and (
                found.name.startswith("Makefile")
                or found.suffix in (".mk", ".py", ".sh")
            ):
                text += "\n" + found.read_text()
        if needle.search(text):
            users.append(app)
    return users


def test_submodule_guard_finds_a_program_that_needs_buildroot() -> None:
    """The guard flags linux_boot, whose makefile names Buildroot without a slash."""
    assert submodule_users({"linux_boot"}, "linux/buildroot") == ["linux_boot"]
    assert submodule_users({"hello_world"}, "linux/buildroot") == []


def test_program_jobs_fetch_the_submodules_their_programs_use() -> None:
    """Tie the fetched set of the program jobs to the programs they run."""
    from ci_sim_plan import registry_tests
    from ci_verilator import aperture_matrix
    from test_run_cocotb import REAL_PROGRAM_TESTS, TEST_REGISTRY

    jobs = workflow_jobs()
    fetched = {name: _fetched(_fetch_step(jobs[name]) or {}) for name in jobs}
    dependencies = {
        "coremark": "sw/apps/coremark/coremark",
        "coremark_pro": "sw/apps/coremark_pro/coremark-pro",
        "freertos_demo": "sw/FreeRTOS-Kernel",
        "opensbi_smoke": "linux/opensbi",
    }
    assert set(dependencies.values()) | set(SUBMODULE_NEEDLES) == _submodules()

    def required(cases: list[str]) -> set[str]:
        paths = set()
        for case in cases:
            app = TEST_REGISTRY[case].app_name or ""
            if app.startswith("coremark_pro_"):
                app = "coremark_pro"
            if app in dependencies:
                paths.add(dependencies[app])
        return paths

    for toggle in (False, True):
        for row in job_matrix(coverage_only=toggle)["include"]:
            planned = set(row["shard"].get("submodules", "").split())
            assert planned == required(registry_tests(row)), row
    assert not fetched["test-pa-width"]
    for row in aperture_matrix(sweep=True)["include"]:
        assert not required(row["tests"])
    apps = {app for name in REAL_PROGRAM_TESTS if (app := TEST_REGISTRY[name].app_name)}
    for path in SUBMODULE_NEEDLES:
        assert not submodule_users(apps, path), path
    assert fetched["test-arch-compliance"] == {"sw/apps/arch_test/riscv-arch-test"}
    for name in (
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
        "test-rvv",
    ):
        assert fetched[name] == {"sw/apps/riscv_tests/riscv-tests"}, name
    assert fetched["build-frost-linux-mmu"] == {"linux/buildroot", "linux/opensbi"}
    assert (
        fetched["test-demo-image"]
        == fetched["test-native"]
        == {"sw/apps/coremark/coremark"}
    )
    assert fetched["lint"] == _submodules() - {
        "linux/buildroot",
        "linux/opensbi",
        "sw/apps/arch_test/riscv-arch-test",
    }


def test_riscv_tests_are_fetched_with_their_nested_environment() -> None:
    """The riscv-tests headers are in its env submodule, so fetch it recursively."""
    riscv_tests = "sw/apps/riscv_tests/riscv-tests"
    for name, job in workflow_jobs().items():
        step = _fetch_step(job)
        if step and riscv_tests in _fetched(step):
            assert riscv_tests in step["with"].get("recursive", "").split(), name
            assert riscv_tests not in step["with"].get("paths", "").split(), name


def test_submodule_action_uses_checked_fetches() -> None:
    """All paths go through the shallow, parallel fetch and pin check."""
    action = yaml.safe_load(
        (ROOT / ".github/actions/submodules/action.yml").read_text()
    )
    (step,) = action["runs"]["steps"]
    assert step["run"] == "python3 tests/ci_transfers.py submodules"
    assert step["env"] == {
        "PATHS": "${{ inputs.paths }}",
        "RECURSIVE": "${{ inputs.recursive }}",
    }


def test_job_seeds_come_from_the_job_identity_not_its_position() -> None:
    """Reordering the Cocotb matrix must not change any job's seed bases."""
    step = next(
        s
        for s in workflow_jobs()["test-verilator"]["steps"]
        if s.get("name", "").startswith("Run Cocotb")
    )
    for name in (
        "FROST_DDR_MODEL_SEED",
        "FROST_STARTUP_SEED_BASE",
        "FROST_RANDOM_START_SEED",
    ):
        seed = step["env"][name]
        assert "job-index" not in seed, name
        assert "matrix.mem_config" in seed and "matrix.shard.name" in seed, name

    for coverage_only in (False, True):
        rows = job_matrix(coverage_only=coverage_only)["include"]
        identities = [(row["mem_config"], row["shard"]["name"]) for row in rows]
        assert len(identities) == len(set(identities)), coverage_only


STARTUP_FLOOR_FILE = Path(__file__).with_name("fixtures") / "ci_startup_samples.json"
# The floors are the startup plan of main at this commit, before the jobs were
# reordered or merged.
BASELINE_COMMIT = "031f7b698"


def _load_workflow() -> dict[str, Any]:
    from ci_matrix import workflow

    return workflow()


def _plans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workflow: dict[str, Any] | None = None,
    modes: tuple[str, ...] = ci_startup_plan.MODES,
) -> dict[str, dict[str, dict[str, int]]]:
    return ci_startup_plan.current_plans(
        workflow or _load_workflow(), tmp_path, monkeypatch, modes
    )


def _fixture() -> dict[str, Any]:
    fixture: dict[str, Any] = json.loads(STARTUP_FLOOR_FILE.read_text())
    return fixture


def test_startup_job_drops_stale_scratch_and_restores_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing a job's temporary directory and caller must be safe."""
    import ci_sim_plan
    import random_start_sweep

    monkeypatch.setattr(ci_sim_plan, "registry_tests", lambda _row: ["nic_loopback"])
    monkeypatch.setenv("FROST_STARTUP_SEEDS", "11")
    row: dict[str, Any] = {"shard": {"workers": 1}}
    plan_path = tmp_path / "startup_sweep/plan.json"
    plan_path.parent.mkdir()
    plan_path.write_text('{"count": 1}')
    assert ci_startup_plan.plan_job(row, {}, tmp_path, monkeypatch) == {
        "nic_loopback": 0
    }
    assert not plan_path.exists()

    module_file = random_start_sweep.__file__
    settings = {"FROST_STARTUP_SWEEP": "1", "FROST_STARTUP_SEEDS": "7"}
    expected = {"nic_loopback": 7}
    assert ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch) == expected
    assert os.environ["FROST_STARTUP_SEEDS"] == "11"
    assert random_start_sweep.__file__ == module_file
    plan_path.write_text('{"count": 1}')
    assert ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch) == expected
    assert not plan_path.exists()


def test_startup_job_cache_accounts_for_control_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserving one more control costs a seed even on a repeated job."""
    import ci_sim_plan
    import random_start_sweep

    monkeypatch.setattr(ci_sim_plan, "registry_tests", lambda _row: ["nic_loopback"])
    row: dict[str, Any] = {"shard": {"workers": 1}}
    settings = {"FROST_STARTUP_SWEEP": "1", "FROST_COVERAGE": "0"}
    first = ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch)
    monkeypatch.setattr(
        random_start_sweep, "CONTROL_STARTS", random_start_sweep.CONTROL_STARTS + 1
    )
    second = ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch)
    assert first == {"nic_loopback": 69}
    assert second == {"nic_loopback": 68}


@pytest.mark.parametrize("value", ["", "false", "2"])
def test_startup_job_excludes_nonrunning_models_from_shared_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A disabled model must leave every startup sample to the active model."""
    from dataclasses import replace

    import ci_sim_plan
    from test_run_cocotb import TEST_REGISTRY

    names = ["nic_loopback", "ddr_reset_distribution"]
    monkeypatch.setattr(ci_sim_plan, "registry_tests", lambda _row: names)
    config = TEST_REGISTRY[names[1]]
    monkeypatch.setitem(
        TEST_REGISTRY,
        names[1],
        replace(config, extra_env=(*config.extra_env, ("FROST_STARTUP_SWEEP", value))),
    )
    row: dict[str, Any] = {"shard": {"workers": 1}}
    settings = {"FROST_STARTUP_SWEEP": "1", "FROST_COVERAGE": "0"}
    assert ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch) == {
        "nic_loopback": 69,
        "ddr_reset_distribution": 0,
    }


def test_startup_job_cache_accounts_for_waveform_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waveforms add Cocotb startup controls to this native-only job."""
    import ci_sim_plan

    program = "cbo_zero_bench"
    monkeypatch.setattr(ci_sim_plan, "registry_tests", lambda _row: [program])
    row: dict[str, Any] = {"shard": {"workers": 1}}
    settings = {
        "FROST_STARTUP_SWEEP": "1",
        "FROST_COVERAGE": "0",
        "FROST_NATIVE_BENCHMARKS": "1",
    }
    monkeypatch.setenv("WAVES", "0")
    native = ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch)
    monkeypatch.setenv("WAVES", "1")
    with_waves = ci_startup_plan.plan_job(row, settings, tmp_path, monkeypatch)
    assert 0 < with_waves[program] < native[program]


def test_no_job_plans_fewer_startup_samples_than_its_programs_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep each program's random-start samples per build at main's.

    A job runs one startup sweep with a fixed time allocation, shared by the
    build configurations of its programs, so merging jobs or changing the CI
    settings of the startup sweep can cut the samples a program gets. The
    fixture lists, for every program and tier of the ordinary and the toggle
    coverage matrix, the samples per build that main planned, and the programs
    that intentionally have no sweep. Every program in the matrix must be in
    one list, and none may plan fewer samples than its floor, including by
    losing its sweep.
    """
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert not problems, problems


def test_startup_floors_name_their_baseline_commit() -> None:
    """The floors are main's plan, so the fixture says which commit it is."""
    fixture = _fixture()
    assert fixture["baseline"]["commit"].startswith(BASELINE_COMMIT)
    assert len(fixture["baseline"]["commit"]) == 40
    assert (
        set(fixture["floors"]) == set(fixture["no_sweep"]) == set(ci_startup_plan.MODES)
    )
    assert all(
        seeds > 0
        for per_tier in fixture["floors"].values()
        for programs in per_tier.values()
        for seeds in programs.values()
    )


def test_startup_guard_sees_a_program_that_loses_its_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A program that sets FROST_STARTUP_SWEEP=0 is a shortfall, not a skipped job."""
    import dataclasses

    from test_run_cocotb import TEST_REGISTRY

    config = TEST_REGISTRY["opensbi_smoke"]
    monkeypatch.setitem(
        TEST_REGISTRY,
        "opensbi_smoke",
        dataclasses.replace(
            config, extra_env=(*config.extra_env, ("FROST_STARTUP_SWEEP", "0"))
        ),
    )
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert any("opensbi_smoke: plans 0 samples" in problem for problem in problems), (
        problems
    )


@pytest.mark.parametrize("value", ["", "false", "2"])
@pytest.mark.parametrize("program", ["opensbi_smoke", "hello_world"])
def test_startup_guard_sees_a_registry_sweep_value_the_runtime_ignores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str, value: str
) -> None:
    """Only FROST_STARTUP_SWEEP=1 runs the sweep; any other value loses its samples."""
    import dataclasses

    from test_run_cocotb import TEST_REGISTRY

    config = TEST_REGISTRY[program]
    monkeypatch.setitem(
        TEST_REGISTRY,
        program,
        dataclasses.replace(
            config, extra_env=(*config.extra_env, ("FROST_STARTUP_SWEEP", value))
        ),
    )
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert any(f"/{program}: plans 0 samples" in problem for problem in problems), (
        problems
    )


def test_startup_guard_reads_a_blank_seed_count_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime strips FROST_STARTUP_SEEDS, so a blank one changes nothing."""
    import dataclasses

    from test_run_cocotb import TEST_REGISTRY

    config = TEST_REGISTRY["opensbi_smoke"]
    monkeypatch.setitem(
        TEST_REGISTRY,
        "opensbi_smoke",
        dataclasses.replace(
            config, extra_env=(*config.extra_env, ("FROST_STARTUP_SEEDS", "  "))
        ),
    )
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert not problems, problems


def test_startup_guard_sees_a_registry_seed_count_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A program that asks for fewer seeds than the job's plan runs with fewer."""
    import dataclasses

    from test_run_cocotb import TEST_REGISTRY

    config = TEST_REGISTRY["opensbi_smoke"]
    monkeypatch.setitem(
        TEST_REGISTRY,
        "opensbi_smoke",
        dataclasses.replace(
            config, extra_env=(*config.extra_env, ("FROST_STARTUP_SEEDS", "1"))
        ),
    )
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert any(
        "ordinary/bram/opensbi_smoke: plans 1 samples" in problem
        for problem in problems
    ), problems


def test_startup_guard_uses_the_settings_the_workflow_gives_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FROST_STARTUP_SEEDS in the simulation step lowers the planned samples."""
    workflow = _load_workflow()
    step = next(
        s
        for s in workflow["jobs"]["test-verilator"]["steps"]
        if s.get("name", "").startswith("Run Cocotb")
    )
    step["env"]["FROST_STARTUP_SEEDS"] = "1"
    plans = _plans(tmp_path, monkeypatch, workflow)
    problems = ci_startup_plan.shortfalls(plans, _fixture())
    assert any("opensbi_smoke: plans 1 samples" in p for p in problems), problems
    # The same setting in the process of the test run changes nothing.
    monkeypatch.setenv("FROST_STARTUP_SEEDS", "1")
    problems = ci_startup_plan.shortfalls(_plans(tmp_path, monkeypatch), _fixture())
    assert not problems, problems


def test_startup_guard_rejects_an_empty_fixture_and_a_smaller_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither an emptied fixture nor a 150 s allocation passes unnoticed."""
    import random_start_sweep

    monkeypatch.setattr(random_start_sweep, "STARTUP_BUDGET_SECONDS", 150)
    plans = _plans(tmp_path, monkeypatch)
    empty: dict[str, Any] = {"floors": {}, "no_sweep": {}}
    problems = ci_startup_plan.shortfalls(plans, empty)
    assert any(
        "opensbi_smoke: in the matrix, not in the fixture" in p for p in problems
    )
    problems = ci_startup_plan.shortfalls(plans, _fixture())
    assert any("opensbi_smoke: plans" in p and "baseline 39" in p for p in problems)


def test_startup_guard_requires_each_program_in_the_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dropping one program's floor, or listing one that left the matrix, fails."""
    plans = _plans(tmp_path, monkeypatch, modes=("ordinary",))
    fixture = _fixture()
    del fixture["floors"]["ordinary"]["bram"]["opensbi_smoke"]
    fixture["floors"]["ordinary"]["bram"]["gone_program"] = 5
    problems = ci_startup_plan.shortfalls(plans, fixture)
    assert "ordinary/bram/opensbi_smoke: in the matrix, not in the fixture" in problems
    assert "ordinary/bram/gone_program: in the fixture, not in the matrix" in problems


def test_startup_model_rejects_a_workflow_expression_it_does_not_know() -> None:
    """A changed startup expression fails until the model is updated."""
    settings = ci_startup_plan.workflow_environment(_load_workflow())
    row = {
        "mem_config": "bram",
        "shard": {"name": "Real Programs (x)", "coverage": ["bram"]},
    }
    changed = {**settings, "FROST_STARTUP_SWEEP": "${{ matrix.shard.sweep }}"}
    with pytest.raises(AssertionError, match="FROST_STARTUP_SWEEP"):
        ci_startup_plan.effective_environment(changed, row, "ordinary")
    added = {**settings, "FROST_STARTUP_EXTRA": "${{ matrix.shard.extra }}"}
    with pytest.raises(AssertionError, match="FROST_STARTUP_EXTRA"):
        ci_startup_plan.effective_environment(added, row, "ordinary")
    toggle = ci_startup_plan.effective_environment(settings, row, "toggle")
    assert toggle["FROST_COVERAGE"] == toggle["FROST_COVERAGE_TOGGLE"] == "1"
    assert toggle["FROST_VERILATOR_THREADS"] == "1"
    assert toggle["FROST_STARTUP_TIMEOUT_SEC"] == "2400"
    ordinary = ci_startup_plan.effective_environment(settings, row, "ordinary")
    assert ordinary["FROST_COVERAGE_TOGGLE"] == "0"
    assert ordinary["FROST_VERILATOR_THREADS"] == "1"
    assert "FROST_STARTUP_TIMEOUT_SEC" not in ordinary
    threaded = ci_startup_plan.effective_environment(
        settings, {**row, "verilator_threads": 4}, "ordinary"
    )
    assert threaded["FROST_VERILATOR_THREADS"] == "4"


def test_startup_fixture_writer_cannot_lower_a_floor() -> None:
    """Rewriting the fixture from a plan with fewer samples needs a flag."""
    fixture = _fixture()
    plans = json.loads(json.dumps(fixture["floors"]))
    plans["ordinary"]["bram"]["opensbi_smoke"] = 1
    for mode in plans:
        for tier in plans[mode]:
            plans[mode][tier].update({n: 0 for n in fixture["no_sweep"][mode][tier]})
    with pytest.raises(SystemExit, match="allow-reduction"):
        ci_startup_plan.merged_fixture(fixture, plans, allow_reduction=False)
    lowered = ci_startup_plan.merged_fixture(fixture, plans, allow_reduction=True)
    assert lowered["floors"]["ordinary"]["bram"]["opensbi_smoke"] == 39
    # The floor stays main's when the plan is unchanged or higher.
    plans["ordinary"]["bram"]["opensbi_smoke"] = 50
    kept = ci_startup_plan.merged_fixture(fixture, plans, allow_reduction=False)
    assert kept["floors"]["ordinary"]["bram"]["opensbi_smoke"] == 39
    assert kept == fixture


def pytest_paths(command: str) -> Iterator[list[str]]:
    """Return the test paths that each pytest command of a shell step names."""
    for line in command.replace("\\\n", " ").splitlines():
        words = [word.strip("'\"") for word in line.split()]
        for start in (i for i, word in enumerate(words) if word == "pytest"):
            paths = [Path(word.partition("::")[0]) for word in words[start + 1 :]]
            yield [
                str(path)
                for path in paths
                if path.parts[:1] == ("tests",)
                or path.parts[:3] == ("fpga", "ooc", "tests")
            ]


def test_jobs_name_their_test_files() -> None:
    """Only the host test job collects directories.

    A file that a push marked [no-rtl] may change can then add a test to that
    job alone, whatever it imports.
    """
    commands = 0
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps", []):
                for paths in pytest_paths(step.get("run", "")):
                    commands += 1
                    if name == "test-python":
                        assert paths == ["tests", "fpga/ooc/tests"]
                        continue
                    assert paths, (path.name, name)
                    assert all(Path(p).suffix == ".py" for p in paths), (name, paths)
                    assert not HOST_TESTS & set(paths), (name, paths)
    assert commands > 4
    for path in sorted((ROOT / ".github/actions").rglob("*.yml")):
        assert "pytest" not in path.read_text(), path


def test_host_tests_have_no_mark_of_another_job() -> None:
    """A test, a mark or a base class could come from an imported module."""
    files = sorted(path for path in HOST_TESTS if (ROOT / path).is_file())
    marks = "cocotb or synthesis or formal or slow"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", marks]
        + ["-p", "no:cacheprovider", *files],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout
    # The host test job runs all of them.
    assert re.search(r"no tests collected \((\d{3,}) deselected\)", result.stdout)


@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        ("ci", "build-sim-models"),
        ("ci", "build-sim-models-secondary"),
        ("multi-config-sweep", "build-sim-models-sweep"),
    ],
)
def test_model_hit_precedes_every_image_transfer(workflow: str, job: str) -> None:
    """Only a published batch bypasses all transfers. Cancellation cannot upload."""
    plan = yaml.safe_load((ROOT / f".github/workflows/{workflow}.yml").read_text())[
        "jobs"
    ][job]
    assert plan["timeout-minutes"] == 90
    steps = plan["steps"]
    assert steps[0]["uses"].startswith("actions/checkout@")
    tier_zero = job == "build-sim-models"
    if tier_zero:
        assert "ci_sim_reuse.py prune" in steps[1]["run"]
    keys, restore, check, *fallback, upload = steps[2 if tier_zero else 1 :]
    assert [s["id"] for s in (keys, restore, check)] == [
        "model-cache-key",
        "model-cache",
        "allhit",
    ]
    assert (
        check["run"]
        == "python3 tests/ci_sim_models.py restore-allhit sim-model-cache sim-model-export"
    )
    assert check["env"]["CACHE_HITS"] == "${{ toJSON(steps.model-cache.outputs) }}"
    assert check["env"]["IMAGE_ID"] == "${{ needs.build-docker.outputs.image_id }}"
    assert (
        check["env"]["IMAGE_COMPILER_ENV"]
        == "${{ needs.build-docker.outputs.compiler_env }}"
    )
    assert (
        "vars.FROST_SKIP_IMAGE_ON_ALLHIT" in check["env"]["FROST_SKIP_IMAGE_ON_ALLHIT"]
    )
    assert [s["name"] for s in fallback] == [
        *([] if tier_zero else ["Download Docker image"]),
        "Load Docker image",
        "Build or restore in the run's image",
        "Save Verilator model cache",
    ]
    assert fallback[0]["timeout-minutes"] == (30 if tier_zero else 12)
    # A nonzero probe exit leaves outcome=failure even when continue-on-error
    # lets the job proceed. Ignore a stale ready=true in that case.
    assert check["if"] == "steps.model-cache.outcome == 'success'"
    for step in steps:
        optional = step in (restore, check, fallback[-1])
        assert step.get("continue-on-error", False) is optional
    guard = (
        "${{ !cancelled() && success() && "
        "!(steps.allhit.outcome == 'success' && steps.allhit.outputs.ready == 'true') }}"
    )
    assert all(step["if"] == guard for step in fallback)
    build = fallback[-2]["run"]
    assert "sim-model-cache/outputs.env" not in build
    assert '"$hits_json" sim-model-step/outputs.env' in build
    assert 'cat sim-model-step/outputs.env >> "$GITHUB_OUTPUT"' in build
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["if"] == "${{ !cancelled() && success() }}"
    assert upload["with"]["path"] == "sim-model-export/"
    assert upload["with"]["if-no-files-found"] == "error"


if __name__ == "__main__":
    # Add new programs to the fixture: python3 tests/test_ci_job_order.py
    # A program that plans fewer samples than its floor is refused unless
    # --allow-reduction is given.
    import argparse
    import tempfile

    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-reduction", action="store_true")
    arguments = parser.parse_args()
    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as tmp:
        written = ci_startup_plan.merged_fixture(
            _fixture(),
            _plans(Path(tmp), patch),
            allow_reduction=arguments.allow_reduction,
        )
    STARTUP_FLOOR_FILE.write_text(json.dumps(written, indent=1, sort_keys=True) + "\n")
