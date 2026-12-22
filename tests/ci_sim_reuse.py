#!/usr/bin/env python3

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

"""Reuse simulation jobs whose inputs are unchanged.

A push to main skips a hosted simulation job if the job passed before with the
same key and the same Python files. The key is a SHA-256 over the RTL, the
programs, build files and submodule commits, the job's registry entries, matrix
row, workflow definition and build settings, and the tool image's identity. The
job's random seeds come from the key, so a job with the same key runs the same
simulation.

A job that passes records which tracked files it read, from the access times
of its fresh checkout. The Python files among them become part of the record. A
job that read any other file outside its key records nothing, so a file the
rules miss costs a simulation and does not hide a change. An added file cannot
be in that list. The key therefore names every file that a rule above covers,
and every Python module that could be loaded without being named or could take
the place of another one.

What the key and the record still miss is bounded as in ci_reuse.py. The key
holds the block of FULL_RUN_PERIOD main runs, so the first run of each block
simulates everything with fresh seeds. In each run one job in CANARY_PERIOD is
simulated again, and a commit message can force them all.

CI selects and decides on the runner host with the standard library, before
it downloads the image, and records in the image. tests/README.md describes
the CI side.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ci_reuse import (
    FULL_RUN_PERIOD,
    WRAPPERS,
    ModuleSource,
    ReuseKeyError,
    canary,
    canonical_digest,
    describe_origin,
    digest,
    environment_origin,
    no_rtl_push,
    write_output,
)
from ci_sim_models import CACHE_BUILD_FILES, CACHE_FULL_TREES

# Bump SCHEMA when the meaning of a key or a record changes. Bump SALT to make
# every key new, for example after a change to an input the key leaves out.
SCHEMA = 1
SALT = "2026-12-21"

ROOT = Path(__file__).resolve().parents[1]
# The planner's choice for this job, and the directory CI caches for its key.
SELECTION = Path(".ci-sim-reuse/selection.json")
STORE = Path(".ci-sim-reuse/pass")
RUNNER = "tests/test_run_cocotb.py"
# The status that GitHub gives a job that passed.
PASSED = "success"


@dataclasses.dataclass(frozen=True)
class JobRule:
    """What the planner does not know about the jobs of one workflow job."""

    # Directories in sw/apps that the suite builds, besides the applications
    # of its registry entries.
    applications: tuple[str, ...] = ()
    # A Python file that only the simulation container reads. It shows that
    # the runner keeps access times.
    witness: str = RUNNER


# Scalar TestRIG draws other sequences in every run, so it is not listed.
JOBS = {
    "test-verilator": JobRule(),
    "test-pa-width": JobRule(),
    "test-arch-compliance": JobRule(("arch_test",)),
    "test-riscv-tests": JobRule(("riscv_tests",)),
    "test-riscv-benchmarks": JobRule(("riscv_tests",)),
    "test-riscv-torture": JobRule(("riscv_torture", "riscv_tests")),
    "test-testrig-vector": JobRule(),
    "test-rvv": JobRule(("riscv_tests",), "tests/rvv_ci.py"),
}

# Files that no simulation job reads. Any other file outside sw/apps that is
# neither Python nor Markdown enters every key.
UNREAD = (
    ".github/",
    ".vscode/",
    "demo/",
    "docs/",
    "formal/",
    "fpga/",
    "linux/",
    "perf-modeling/",
    "tools/",
    "tests/fixtures/ci_cocotb_artifacts.json",
    "tests/fixtures/ci_formal_budgets/",
    "tests/fixtures/ci_hosted_job_seconds.json",
    "tests/fixtures/ci_named_cocotb_budgets.json",
    "tests/fixtures/ci_startup_samples.json",
    "tests/fixtures/ci_toggle_budgets.json",
    "tests/fixtures/ci_yosys_",
    "tests/fixtures/formal_control_partitions.json",
    "tests/formal_define_inputs.json",
    "tests/formal_model.cc",
    "tests/sby_dump.sby",
)
HDL_SUFFIXES = {".sv", ".svh", ".v", ".vh", ".vlt", ".f"}
# Another job builds the simulators, so their Python inputs enter by name.
STATIC_PYTHON = {*CACHE_BUILD_FILES, *WRAPPERS}
# Files whose relevant parts enter by value: the runner without its registry,
# and the budgets of the job's own tests.
UNIT_BUDGETS = "tests/fixtures/ci_unit_budgets.json"
PROGRAM_BUDGETS = "tests/fixtures/ci_real_program_budgets.json"
BY_VALUE = {RUNNER, UNIT_BUDGETS, PROGRAM_BUDGETS}
# The runner's names that list the tests or assign them to jobs.
REGISTRY_NAMES = frozenset(
    {
        "DDR_TIER_EXCLUDE",
        "REAL_PROGRAM_TESTS",
        "REAL_PROGRAM_TEST_PARAMS",
        "TEST_REGISTRY",
        "UNIT_TESTS",
        "UNIT_TESTS_IN_JOB_B",
        "UNIT_TESTS_IN_JOB_C",
        "UNIT_TESTS_IN_JOB_D",
        "UNIT_TESTS_IN_JOB_E",
        "UNIT_TEST_PARAMS",
    }
)
# Python and pytest load these without a file that names them.
UNNAMED_MODULES = {"__init__.py", "__main__.py", "conftest.py"}
APPLICATION_NAME = re.compile(r"(?:\.\./|apps/)([A-Za-z0-9_.-]+)")
LOCAL_ACTION = re.compile(r"\./(\.github/actions/[A-Za-z0-9_-]+)")


def static_input(path: str) -> bool:
    """Return whether a file outside sw/apps enters every key."""
    if path.endswith(".md") or path in BY_VALUE:
        return False
    if path in STATIC_PYTHON or path.startswith(
        tuple(f"{t}/" for t in CACHE_FULL_TREES)
    ):
        return True
    if path.endswith(".py") or path.startswith((*UNREAD, "asic/")):
        return False
    return not path.startswith("boards/") or PurePosixPath(path).suffix in HDL_SUFFIXES


def named_module(path: str) -> bool:
    """Return whether only a file that names a Python file can load it.

    That holds for the test modules and for the modules of the cocotb_tests
    package. Any other added module could hide one that a job imports.
    """
    if PurePosixPath(path).name in UNNAMED_MODULES:
        return False
    return path.startswith(("tests/test_", "verif/cocotb_tests/"))


class Checkout:
    """The files tracked by a checkout's HEAD commit."""

    def __init__(self, root: Path) -> None:
        """Read each file's mode and blob, or a submodule's commit, from HEAD."""
        self.root = root.resolve()
        listing = subprocess.run(
            ["git", "-C", str(self.root), "ls-tree", "-r", "-z", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.entries: dict[str, str] = {}
        for line in listing.split("\0")[:-1]:
            description, _, path = line.partition("\t")
            mode, _, identity = description.split()
            self.entries[path] = f"{mode} {identity}"
        directories = {str(d) for p in self.entries for d in PurePosixPath(p).parents}
        self.static = set()
        self.modules = []
        self.applications: dict[str, list[str]] = {}
        self._named: dict[str, set[str]] = {}
        for path, entry in self.entries.items():
            parts = path.split("/")
            if path.startswith("sw/apps/") and len(parts) > 3:
                if not path.endswith(".md"):
                    self.applications.setdefault(parts[2], []).append(path)
            elif static_input(path):
                self.static.add(path)
            # Reads inside a submodule do not show in the checkout.
            if entry.startswith("160000"):
                self.static.add(path)
            # A module with a directory's name replaces a package without
            # __init__.py.
            if path.endswith(".py") and not path.startswith((*UNREAD, "asic/")):
                if not named_module(path) or path.removesuffix(".py") in directories:
                    self.modules.append(path)

    def text(self, path: str) -> str:
        """Return the text of a tracked file, or nothing for a link or submodule."""
        if not self.entries[path].startswith("100"):
            return ""
        return (self.root / path).read_text(errors="replace")

    def named_applications(self, name: str) -> set[str]:
        """Return the applications whose directories an application's files name."""
        if name not in self.applications:
            raise ReuseKeyError(f"sw/apps/{name} is not an application directory")
        if name not in self._named:
            found: set[str] = set()
            for path in self.applications[name]:
                found.update(APPLICATION_NAME.findall(self.text(path)))
            self._named[name] = found & self.applications.keys()
        return self._named[name]

    def application_files(self, names: Iterable[str]) -> set[str]:
        """Return the files of the applications and of those their files name."""
        pending = list(names)
        seen: set[str] = set()
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(self.named_applications(name))
        return {path for name in seen for path in self.applications[name]}

    def files(self, applications: Iterable[str], definition: str) -> dict[str, str]:
        """Return the files in a job's key with their modes and contents.

        The definition is the job's workflow text. It names the local actions
        that the runner reads.
        """
        actions = tuple(f"{name}/" for name in LOCAL_ACTION.findall(definition))
        used = {path for path in self.entries if path.startswith(actions)}
        selected = self.static | self.application_files(applications) | used
        return {path: self.entries[path] for path in sorted(selected)}

    def read_files(self, started_ns: int) -> set[str]:
        """Return the tracked files read since the checkout was written.

        A file that was written after the job started has lost that
        information.
        """
        read = set()
        for path, entry in self.entries.items():
            if entry.startswith("160000"):
                continue
            file = self.root / path
            try:
                status = os.lstat(file)
            except FileNotFoundError as error:
                raise ReuseKeyError(f"{path} disappeared during the job") from error
            if status.st_mtime_ns >= started_ns:
                raise ReuseKeyError(f"{path} was written during the job")
            if status.st_atime_ns > status.st_mtime_ns:
                read.add(path)
            elif path.endswith(".py") and any(
                (file.parent / "__pycache__").glob(f"{file.stem}.*.pyc")
            ):
                # Python can run a compiled copy without reading its source.
                raise ReuseKeyError(f"{path} was compiled before the job")
        return read


def registry_statement(node: ast.stmt) -> bool:
    """Return whether a runner statement only lists tests.

    A loop does if it assigns registry entries and every other name it binds
    is private, so that no later code uses it.
    """
    if not isinstance(node, ast.For):
        return bool(ModuleSource.names(node) & REGISTRY_NAMES)
    bound = {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
    }
    assigned = {
        name
        for child in ast.walk(node)
        if isinstance(child, (ast.Assign, ast.AnnAssign))
        for name in ModuleSource.names(child)
    }
    return "TEST_REGISTRY" in assigned and all(name.startswith("_") for name in bound)


def runner_code(source: str) -> str:
    """Return the runner's statements except those that only list tests.

    The text is kept as written, because the runner host and the image can
    have different Python versions.
    """
    lines = source.splitlines()
    kept = []
    for node in ast.parse(source).body:
        if not registry_statement(node):
            decorators = getattr(node, "decorator_list", [])
            first = min(item.lineno for item in (node, *decorators))
            kept.append("\n".join(lines[first - 1 : node.end_lineno]))
    return "\n".join(kept)


@dataclasses.dataclass(frozen=True)
class SimulationJob:
    """One matrix row of a simulation job, as the planner selected it."""

    job: str
    label: str
    row: Mapping[str, Any]
    settings: list[dict[str, str]]
    # Registry entries of the row's tests, in the order they were collected,
    # and the directories in sw/apps that build their programs.
    tests: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    applications: frozenset[str] = frozenset()

    @property
    def name(self) -> str:
        """Identify the row among all jobs."""
        return f"{self.job}/{self.label}"


def push_context(tools_id: str, main_run: str, lifetime: str) -> dict[str, Any]:
    """Return what a push adds to its keys besides the checkout.

    That is the tool image and the block of main runs whose passes the push
    can use. A [no-rtl] push has the newest run's count. The first run of a
    block may still be simulating, so for that count it uses the block before.
    """
    if not tools_id or not lifetime or not main_run.isdigit():
        raise ReuseKeyError("no tool image identity or main run count given")
    count = int(main_run)
    if no_rtl_push():
        count = max(count - 1, 0)
    return {"tools": tools_id, "lifetime": lifetime, "block": count // FULL_RUN_PERIOD}


class KeyMaker:
    """Compute the keys of one push from its checkout and push_context."""

    def __init__(
        self,
        checkout: Checkout,
        workflow: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> None:
        """Read what the keys share."""
        self.checkout = checkout
        self.workflow = workflow
        self.context = dict(context)
        self.runner = digest(runner_code(checkout.text(RUNNER)).encode())
        self.budgets = [
            json.loads(checkout.text(name)) for name in (PROGRAM_BUDGETS, UNIT_BUDGETS)
        ]
        self.common = {
            "schema": SCHEMA,
            "salt": SALT,
            "modules": sorted(checkout.modules),
            **context,
        }

    def definition(self, job: str) -> dict[str, Any]:
        """Return the workflow text a job depends on, without its matrix."""
        jobs = self.workflow["jobs"]
        return {
            "env": self.workflow.get("env"),
            **{
                name: {k: v for k, v in jobs[name].items() if k != "strategy"}
                for name in ("build-sim-models", job)
            },
        }

    def tests(self, tests: Mapping[str, Any]) -> list[Any]:
        """Return each test's name, registry entry and scheduling budgets."""
        entries = []
        for name, config in tests.items():
            entry = dataclasses.asdict(config)
            budgets = [
                [
                    budget.get("case_seconds", {}).get(name),
                    budget.get("case_seconds", {}).get("bram", {}).get(name),
                    budget.get("case_seconds", {}).get("ddr", {}).get(name),
                    budget.get("case_memory_peak_bytes", {}).get(name),
                    budget.get("toplevel_memory_peak_bytes", {}).get(
                        entry["hdl_toplevel_module"]
                    ),
                ]
                for budget in self.budgets
            ]
            entries.append([name, entry, budgets])
        return entries

    def applications(self, job: SimulationJob) -> frozenset[str]:
        """Return the directories in sw/apps that a job builds."""
        return job.applications.union(JOBS[job.job].applications)

    def inputs(self, job: SimulationJob) -> dict[str, Any]:
        """Return a job's key inputs except its matrix row."""
        definition = json.dumps(self.definition(job.job), sort_keys=True)
        # Registry entries and TestRIG settings hold absolute checkout paths.
        cases = json.dumps([job.settings, self.tests(job.tests)], sort_keys=True)
        return {
            **self.common,
            "job": job.job,
            "definition": definition,
            "cases": cases.replace(f"{self.checkout.root}/", "<root>/"),
            "runner": self.runner,
            "files": self.checkout.files(self.applications(job), definition),
        }

    def key(self, job: SimulationJob) -> str:
        """Return a job's key."""
        row = {"label": job.label, "row": dict(job.row)}
        return canonical_digest({**self.inputs(job), **row})


def seed_from(key: str) -> str:
    """Return the seed that a key gives its simulations."""
    return f"sim-{key[:32]}"


def main_plan(
    maker: KeyMaker, jobs: Iterable[SimulationJob], fresh: Iterable[str]
) -> dict[str, Any]:
    """Return the key and seed of every job, as the build-docker job passes them on.

    The fresh rows always run. The shards of the vector campaign share one
    seed, which its report compares, so it cannot depend on the shard.
    """
    rows: dict[str, dict[str, Any]] = {}
    campaign = ""
    for job in jobs:
        key = maker.key(job)
        seed = seed_from(key)
        if job.job == "test-rvv":
            seed = campaign = seed_from(canonical_digest(maker.inputs(job)))
        rows.setdefault(job.job, {})[job.label] = {"key": key, "seed": seed}
    for name in fresh:
        job_name, _, label = name.partition("/")
        rows.setdefault(job_name, {})[label] = {"key": "", "seed": ""}
    return {
        "enabled": True,
        "context": maker.context,
        "campaign_seed": campaign,
        "jobs": rows,
    }


def read_json(path: Path) -> Any:
    """Return a JSON file's value, or None if there is no readable file."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def evidence_files(root: Path, names: Iterable[str]) -> list[str]:
    """Return the files of a job's evidence paths, relative to the checkout."""
    files = []
    for name in names:
        path = root / name
        found = [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else [path]
        if not found or not all(p.is_file() and not p.is_symlink() for p in found):
            raise ReuseKeyError(f"the job left no evidence in {name}")
        files += [p.relative_to(root).as_posix() for p in found]
    return sorted(files)


def copy(source: Path, target: Path) -> str:
    """Copy an evidence file and return the digest of the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return digest(target.read_bytes())


def rejection(record: Any, name: str, key: str, checkout: Checkout, store: Path) -> str:
    """Return why a restored record cannot replace a simulation, or nothing."""
    if record is None:
        return "no earlier run recorded a result for its key"
    expected = {"schema": SCHEMA, "test": name, "key": key}
    if not isinstance(record, dict) or any(
        record.get(field) != value for field, value in expected.items()
    ):
        return "the record belongs to another key"
    if record.get("status") != PASSED or not isinstance(record.get("origin"), dict):
        return "the last job with its key did not pass"
    python, evidence = record.get("python"), record.get("evidence")
    if not isinstance(python, dict) or not python or not isinstance(evidence, dict):
        return "the record is incomplete"
    changed = sorted(p for p, e in python.items() if checkout.entries.get(p) != e)
    if changed:
        return f"{len(changed)} Python files it read changed, first {changed[0]}"
    for path, value in evidence.items():
        saved = store / "evidence" / path
        if ".." in PurePosixPath(path).parts or not saved.resolve().is_relative_to(
            store.resolve()
        ):
            return f"the evidence path {path} is outside the record"
        if not saved.is_file() or digest(saved.read_bytes()) != value:
            return f"the evidence file {path} is missing or changed"
    return ""


def decide(
    root: Path,
    name: str,
    key: str,
    commit: str,
    forced: bool,
    context: Mapping[str, Any],
) -> tuple[bool, str]:
    """Return whether a job runs and why.

    For a job that runs, save what record needs. For a job that is reused, put
    the evidence of the earlier pass where the upload steps expect it.
    """
    checkout = Checkout(root)
    store = root / STORE
    record = read_json(store / "record.json")
    reason = rejection(record, name, key, checkout, store)
    known = "" if reason else describe_origin(record["origin"])
    if not reason and forced:
        reason = "every simulation is forced"
    if not reason and canary(name, commit):
        reason = f"it is a canary for the pass in {known}"
    if not reason:
        for path in record["evidence"]:
            copy(store / "evidence" / path, root / path)
        return False, known
    shutil.rmtree(store, ignore_errors=True)
    selection = {
        "test": name,
        "key": key,
        "known": known,
        "context": context,
        "started_ns": time.time_ns(),
    }
    (root / SELECTION).parent.mkdir(parents=True, exist_ok=True)
    (root / SELECTION).write_text(json.dumps(selection) + "\n")
    return True, reason


def python_inputs(
    read: set[str], keyed: Mapping[str, str], witness: str, checkout: Checkout
) -> dict[str, str]:
    """Check what a job read and return the Python files its key leaves out."""
    if witness not in read:
        raise ReuseKeyError(
            f"{witness} does not show as read, so the runner keeps no access times"
        )
    outside = read - keyed.keys() - BY_VALUE
    unkeyed = sorted(path for path in outside if not path.endswith(".py"))
    if unkeyed:
        # A step that compares the whole checkout, like git status, reads it all.
        first = ", ".join(unkeyed[:5])
        raise ReuseKeyError(
            f"it read files outside its key, {len(unkeyed)} in all, first {first}"
        )
    return {path: checkout.entries[path] for path in sorted(outside)}


def write_record(store: Path, record: Mapping[str, Any]) -> None:
    """Write the record that CI saves for the job's key."""
    store.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"schema": SCHEMA, **record}, indent=1, sort_keys=True)
    (store / "record.json").write_text(text + "\n")


def record_pass(
    root: Path,
    selection: Mapping[str, Any],
    job: SimulationJob,
    maker: KeyMaker,
    read: set[str],
    evidence: Iterable[str],
) -> None:
    """Record a job that passed, with its evidence, or raise ReuseKeyError.

    maker holds the inputs of this commit, computed again after the job.
    """
    if maker.key(job) != selection["key"]:
        raise ReuseKeyError("the runner host and the image computed different keys")
    keyed = maker.inputs(job)["files"]
    python = python_inputs(read, keyed, JOBS[job.job].witness, maker.checkout)
    store = root / STORE
    shutil.rmtree(store, ignore_errors=True)
    digests = {
        path: copy(root / path, store / "evidence" / path)
        for path in evidence_files(root, evidence)
    }
    write_record(
        store,
        {
            "test": job.name,
            "key": selection["key"],
            "status": PASSED,
            "origin": environment_origin(),
            "python": python,
            "evidence": digests,
        },
    )


# ---------------------------------------------------------------------------
# CI commands
# ---------------------------------------------------------------------------


def planned(plan: Mapping[str, Any], job: str, label: str) -> dict[str, str]:
    """Return a row's key and seed, which are empty if the row always runs.

    A row that the planner does not list fails the job.
    """
    if not plan["enabled"]:
        return {"key": "", "seed": ""}
    return dict(plan["jobs"][job][label])


def command_select(arguments: argparse.Namespace) -> int:
    """Look up a job's key and seed in the planner's output."""
    entry = planned(json.loads(arguments.plan), arguments.job, arguments.label)
    write_output("key", entry["key"])
    write_output("seed", entry["seed"])
    return 0


def command_decide(arguments: argparse.Namespace) -> int:
    """Decide on the runner host whether a job runs."""
    plan = json.loads(arguments.plan)
    key = planned(plan, arguments.job, arguments.label)["key"]
    name = f"{arguments.job}/{arguments.label}"
    if not key:
        run, reason = True, "it does not reuse passes in this run"
    else:
        # A person who reruns a job asks for its simulation.
        forced = arguments.force == "true" or arguments.attempt != "1"
        run, reason = decide(ROOT, name, key, arguments.commit, forced, plan["context"])
    text = (
        f"`{name}` runs: {reason}."
        if run
        else f"`{name}` is reused. The same simulation passed in {reason}."
    )
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            stream.write(text + "\n")
    write_output("run", "true" if run else "false")
    return 0


def command_record(arguments: argparse.Namespace) -> int:
    """Record a pass in the image. A refused record does not fail the job."""
    selection = json.loads((ROOT / SELECTION).read_text())
    name = selection["test"]
    if selection["known"]:
        print(f"{name} passed again, as in {selection['known']}")
        return 0
    try:
        checkout = Checkout(ROOT)
        # Loading the planner reads files that the job did not.
        read = checkout.read_files(selection["started_ns"])
        import ci_sim_plan

        maker = ci_sim_plan.key_maker(checkout, selection["context"])
        jobs = ci_sim_plan.reuse_jobs(
            maker.workflow["jobs"], ci_sim_plan.push_vectors()
        )
        found = [job for job in jobs if job.name == name]
        if len(found) != 1:
            raise ReuseKeyError("the image does not plan this job")
        record_pass(ROOT, selection, found[0], maker, read, arguments.evidence)
    except ReuseKeyError as error:
        shutil.rmtree(ROOT / STORE, ignore_errors=True)
        print(f"::warning::{name} passed but records nothing: {error}")
        return 0
    print(f"{name} recorded its pass")
    return 0


def command_revoke(arguments: argparse.Namespace) -> int:
    """Record that a job did not pass, so that no earlier pass is reused.

    A job that ran out of time counts as cancelled.
    """
    selection = json.loads((ROOT / SELECTION).read_text())
    name = selection["test"]
    shutil.rmtree(ROOT / STORE, ignore_errors=True)
    write_record(
        ROOT / STORE,
        {
            "test": name,
            "key": selection["key"],
            "status": arguments.status,
            "origin": environment_origin(),
        },
    )
    if selection["known"] and arguments.status == "failure":
        print(
            f"::error::{name} failed although the same simulation passed in "
            f"{selection['known']}. Its key misses an input, or the simulation "
            "is not deterministic."
        )
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    """Run a CI helper command."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler, text in (
        ("select", command_select, "print a job's key and seed"),
        ("decide", command_decide, "decide whether a job runs"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--plan", required=True, help="the planner's sim_keys")
        command.add_argument("--job", required=True)
        command.add_argument("--label", required=True, help="the job's matrix row")
        if name == "decide":
            command.add_argument("--commit", required=True)
            command.add_argument("--attempt", required=True)
            command.add_argument("--force", choices=["true", "false"], required=True)
        command.set_defaults(handler=handler)
    record = commands.add_parser("record", help="record a pass, in the image")
    record.add_argument("--evidence", nargs="*", default=[], help="files to keep")
    record.set_defaults(handler=command_record)
    revoke = commands.add_parser("revoke", help="record a job that did not pass")
    revoke.add_argument("--status", choices=["failure", "cancelled"], required=True)
    revoke.set_defaults(handler=command_revoke)
    arguments = parser.parse_args(None if argv is None else list(argv))
    return int(arguments.handler(arguments))


if __name__ == "__main__":
    sys.exit(main())
