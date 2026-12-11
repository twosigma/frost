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
from pathlib import Path
from typing import Any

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

    Without a cap GitHub queues every job of a matrix at once and a free runner
    takes any of them, so the longest jobs start at random times. With one, the
    jobs start in matrix order, which lists the longest first.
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


def test_no_formal_shard_is_far_above_the_rest() -> None:
    """Keep the longest formal job within half as much again as the next one.

    One job that outlasts all others sets how soon a run can finish, however
    many runners are free.
    """
    hosted = json.loads(HOSTED_SECONDS_FILE.read_text())["formal"]
    longest, second = sorted(hosted.values(), reverse=True)[:2]
    assert longest <= second * 3 // 2, (longest, second)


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
    # What the program jobs leave out is used by programs of other jobs only.
    left_out = {
        "linux/buildroot": "linux/buildroot/",
        "sw/apps/arch_test/riscv-arch-test": "riscv-arch-test",
    }
    apps = {TEST_REGISTRY[name].app_name for name in REAL_PROGRAM_TESTS}
    for path, needle in left_out.items():
        assert path not in fetched["test-verilator"], path
        users = sorted(
            app
            for app in apps
            if app
            and (ROOT / "sw/apps" / app / "Makefile").is_file()
            and needle in (ROOT / "sw/apps" / app / "Makefile").read_text()
        )
        assert not users, (path, users)
    assert fetched["test-arch-compliance"] == {"sw/apps/arch_test/riscv-arch-test"}
    for name in ("test-riscv-tests", "test-riscv-benchmarks", "test-riscv-torture"):
        assert fetched[name] == {"sw/apps/riscv_tests/riscv-tests"}, name


def test_submodule_action_fetches_shallow_and_in_parallel() -> None:
    """Keep the action from fetching history or one submodule at a time."""
    action = yaml.safe_load(
        (ROOT / ".github/actions/submodules/action.yml").read_text()
    )
    script = action["runs"]["steps"][0]["run"]
    assert "--depth 1" in script
    assert "--jobs 8" in script
    assert "--recursive" in script
