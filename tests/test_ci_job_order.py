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
import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from ci_matrix import workflow_jobs
from ci_verilator import HOSTED_SECONDS_FILE

ROOT = Path(__file__).resolve().parents[1]
SUBMODULE_ACTION = "./.github/actions/submodules"
# The standard hosted-runner limit of the account that runs the workflow.
RUNNER_LIMIT = 20
# Jobs that fetch every submodule: the Linux image build needs Buildroot.
FULL_SUBMODULE_JOBS = {"build-frost-linux-mmu"}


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


def test_big_matrices_start_jobs_in_matrix_order() -> None:
    """Cap the matrices of the two longest families at the runner limit.

    The intent is that GitHub creates the jobs in matrix order, which lists the
    longest first, and holds back those beyond the cap. GitHub does not promise
    that order at dispatch, so this checks the setting; only a run shows the
    start order.
    """
    jobs = workflow_jobs()
    for name in ("test-verilator", "test-formal"):
        assert jobs[name]["strategy"]["max-parallel"] == RUNNER_LIMIT, name


def test_formal_shards_are_listed_longest_first_by_hosted_duration() -> None:
    """List the formal shards by how long their jobs took on a hosted runner."""
    shards = workflow_jobs()["test-formal"]["strategy"]["matrix"]["include"]
    hosted = json.loads(HOSTED_SECONDS_FILE.read_text())
    names = [shard["shard"] for shard in shards]
    missing = [name for name in names if name not in hosted["formal"]]
    assert not missing, (
        "add these shards to tests/fixtures/ci_hosted_job_seconds.json "
        f"(an estimate goes under 'estimated' as well): {missing}"
    )
    assert set(hosted["formal"]) == set(names)
    assert set(hosted["estimated"]) <= set(names)
    seconds = [hosted["formal"][name] for name in names]
    assert seconds == sorted(seconds, reverse=True), [
        (name, second) for name, second in zip(names, seconds, strict=True)
    ]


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
        if uses_checkout_submodules:
            # The slow, complete form is for the Linux image build only.
            assert name in FULL_SUBMODULE_JOBS, name
        if fetch is None:
            continue
        assert not uses_checkout_submodules, name
        assert _fetched(fetch) <= known, (name, _fetched(fetch) - known)
        # The entrypoint of the image fetches every missing submodule unless
        # told not to, so each container the job starts must carry the switch.
        assert job["env"]["FROST_SKIP_SUBMODULE_INIT"] == "1", name
        for step in steps:
            for line in str(step.get("run", "")).splitlines():
                if "docker run" in line:
                    assert "-e FROST_SKIP_SUBMODULE_INIT" in line, (name, line)


SUBMODULE_NEEDLES = {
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
    from test_run_cocotb import REAL_PROGRAM_TESTS, TEST_REGISTRY

    jobs = workflow_jobs()
    fetched = {name: _fetched(_fetch_step(jobs[name]) or {}) for name in jobs}
    program_jobs = ("test-verilator", "test-pa-width")
    for name in program_jobs:
        assert fetched[name] == {
            "sw/FreeRTOS-Kernel",
            "sw/apps/coremark/coremark",
            "sw/apps/coremark_pro/coremark-pro",
            "linux/opensbi",
            "sw/apps/riscv_tests/riscv-tests",
        }, name
    apps = {app for name in REAL_PROGRAM_TESTS if (app := TEST_REGISTRY[name].app_name)}
    for path in SUBMODULE_NEEDLES:
        assert path not in fetched["test-verilator"], path
        assert not submodule_users(apps, path), path
    assert fetched["test-arch-compliance"] == {"sw/apps/arch_test/riscv-arch-test"}
    for name in ("test-riscv-tests", "test-riscv-benchmarks", "test-riscv-torture"):
        assert fetched[name] == {"sw/apps/riscv_tests/riscv-tests"}, name


def test_riscv_tests_are_fetched_with_their_nested_environment() -> None:
    """The riscv-tests headers are in its env submodule, so fetch it recursively."""
    riscv_tests = "sw/apps/riscv_tests/riscv-tests"
    for name, job in workflow_jobs().items():
        step = _fetch_step(job)
        if step and riscv_tests in _fetched(step):
            assert riscv_tests in step["with"].get("recursive", "").split(), name
            assert riscv_tests not in step["with"].get("paths", "").split(), name


def test_submodule_action_fetches_shallow_and_in_parallel() -> None:
    """Keep the action from fetching history or one submodule at a time."""
    action = yaml.safe_load(
        (ROOT / ".github/actions/submodules/action.yml").read_text()
    )
    script = action["runs"]["steps"][0]["run"]
    assert "--depth 1" in script
    assert "--jobs 8" in script
    assert "--recursive" in script


STARTUP_FLOOR_FILE = Path(__file__).with_name("fixtures") / "ci_startup_samples.json"


def planned_startup_seeds(
    row: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> int | None:
    """Plan the job's random-start sweep as CI does and return its seeds per build."""
    import ci_sim_plan
    import random_start_sweep as sweep

    shard = row["shard"]
    names = ci_sim_plan.registry_tests(row)
    monkeypatch.setattr(sweep, "__file__", str(tmp_path / "random_start_sweep.py"))
    for name in (
        "FROST_STARTUP_SEEDS",
        "FROST_STARTUP_SEED_BASE",
        "FROST_CPU_PERIOD_PS",
        "FROST_DDR_MODEL_SEED",
        "FROST_VERILATOR_EXTRA_ARGS",
        "FROST_STARTUP_TIMEOUT_SEC",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FROST_RANDOM_START_SEED", "startup-floor")
    monkeypatch.setenv(
        "FROST_COVERAGE", str(int(row["mem_config"] in shard["coverage"]))
    )
    monkeypatch.setenv("FROST_COCOTB_MEM_CONFIG", row["mem_config"])
    plan_path = tmp_path / "startup_sweep/plan.json"
    plan_path.unlink(missing_ok=True)
    sweep.plan_startup_sweeps(
        names, parallel_workers=min(int(shard.get("workers", 1)), len(names))
    )
    if not plan_path.exists():
        return None
    count: int = json.loads(plan_path.read_text())["count"]
    return count


def startup_rows() -> list[dict[str, Any]]:
    """List the ordinary real-program jobs."""
    from ci_verilator import job_matrix

    return [
        row
        for row in job_matrix(coverage_only=False)["include"]
        if row["shard"]["name"].startswith("Real Programs (")
    ]


def test_no_job_plans_fewer_startup_samples_than_its_programs_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep each program's random-start samples per build when jobs are merged.

    A job runs one startup sweep with a fixed time allocation, shared by the
    build configurations of its programs. A job that holds more configurations
    than the job its programs had runs fewer samples of each. The fixture lists,
    for each program and tier, the samples per build its job planned when
    the jobs were last split by program.
    """
    import ci_sim_plan

    floor = json.loads(STARTUP_FLOOR_FILE.read_text())
    failures = []
    for row in startup_rows():
        tier = row["mem_config"]
        seeds = planned_startup_seeds(row, tmp_path, monkeypatch)
        if seeds is None:
            continue
        for program in ci_sim_plan.registry_tests(row):
            wanted = floor.get(tier, {}).get(program)
            if wanted is not None and seeds < wanted:
                failures.append((row["shard"]["name"], tier, program, seeds, wanted))
    assert not failures, failures


if __name__ == "__main__":
    # Write the fixture from the current matrix: python3 tests/test_ci_job_order.py
    import tempfile

    import ci_sim_plan

    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as tmp:
        result: dict[str, dict[str, int]] = {"bram": {}, "ddr": {}}
        for job in startup_rows():
            planned = planned_startup_seeds(job, Path(tmp), patch)
            if planned is not None:
                for name in ci_sim_plan.registry_tests(job):
                    result[job["mem_config"]][name] = planned
        STARTUP_FLOOR_FILE.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n"
        )
