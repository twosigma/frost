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
same key. The key is a SHA-256 over the mode and contents of every tracked
file that the job can see, the submodule commits, the job's registry entries,
matrix row, workflow definition, build settings and environment, and the tool
image's identity. The job's random seeds come from the key, so a job with the
same key runs the same simulation.

A job that simulates first deletes every other tracked file from its checkout,
and so does the job that builds the shared simulators. A file outside the key
can then not be read, listed or found by an import. The rules below only
choose what to keep: a file that they miss makes the job fail and does not
hide a change. The runner and the two budget files stay whole, although only
the parts that a job uses enter its key.

A job records its attempt before it simulates and its pass at the end. The
pass counts only while no other attempt started or failed after it and every
later main run renewed it. A job that was cancelled, ran out of time or could
not save its result therefore leaves nothing that a later push can reuse.

What the key still misses, such as a change of the hosted runner, is bounded
as in ci_reuse.py. The key holds the block of FULL_RUN_PERIOD main runs, so the
first run of each block simulates everything with fresh seeds. In each run one
job in CANARY_PERIOD is simulated again, and a commit message can force them
all.

CI runs these commands on the runner host with the standard library.
tests/README.md describes the CI side.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ci_reuse import (
    FULL_RUN_PERIOD,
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
from ci_sim_models import CACHE_COMPILER_ENV_VARS, CACHE_FULL_TREES

# Bump SCHEMA when the meaning of a key or a record changes. Bump SALT to make
# every key new, for example after a change to an input the key leaves out.
SCHEMA = 2
SALT = "2026-12-21"

ROOT = Path(__file__).resolve().parents[1]
# What this job looked up, and the two directories that CI caches for a key.
SELECTION = Path(".ci-sim-reuse/selection.json")
STATE = Path(".ci-sim-reuse/state")
EVIDENCE = Path(".ci-sim-reuse/evidence")
RUNNER = "tests/test_run_cocotb.py"
# The job that builds the shared simulators sees a part of every job's files.
BUILDER = "build-sim-models"

# The directories in sw/apps that each job builds, besides the applications of
# its registry entries. Scalar TestRIG draws other sequences in every run, so
# it is not listed.
JOBS: dict[str, tuple[str, ...]] = {
    "test-verilator": (),
    "test-pa-width": (),
    "test-arch-compliance": ("arch_test",),
    "test-riscv-tests": ("riscv_tests",),
    "test-riscv-benchmarks": ("riscv_tests",),
    "test-riscv-torture": ("riscv_torture", "riscv_tests"),
    "test-testrig-vector": (),
    "test-rvv": ("riscv_tests",),
}
# Jobs whose results enter the keys by value: the matrix rows, the registry
# entries and the image. Their scripts do not run in a simulation job.
BY_RESULT = ("build-docker", "gate")

# Trees and files that only the jobs that name one of their files see. Any
# other file outside sw/apps that is neither Python nor Markdown is in every
# key.
OTHER_TREES = (
    ".github/",
    ".vscode/",
    "demo/",
    "docs/",
    "formal/",
    "fpga/",
    "linux/",
    "perf-modeling/",
    "tools/",
)
OTHER_FILES = (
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
# Files whose relevant parts enter by value: the runner without its registry,
# and the budgets of the job's own tests.
UNIT_BUDGETS = "tests/fixtures/ci_unit_budgets.json"
PROGRAM_BUDGETS = "tests/fixtures/ci_real_program_budgets.json"
BY_VALUE = {RUNNER, UNIT_BUDGETS, PROGRAM_BUDGETS}
# These look up only the tests that the job's own selection names.
OWN_TESTS_ONLY = {
    RUNNER,
    "tests/ci_parallel.py",
    "tests/conftest.py",
    "tests/random_start_sweep.py",
}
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

# Where the simulation jobs' Python code imports modules from.
IMPORT_ROOTS = (
    "tests",
    "verif",
    "verif/cocotb_tests",
    "sw/apps",
    "sw/common",
    "scripts",
    "",
)
# Python and pytest load these without a file that names them.
UNNAMED_MODULES = ("__init__.py", "__main__.py", "conftest.py")
# Files that a simulation job's code names but never loads, for example in the
# command line of another job. A job does not have them. The jobs' local
# actions are named by the workflow.
NOT_LOADED = tuple(
    {
        ".github/",
        "fpga/build/build.py",
        "perf-modeling/",
        "sw/apps/build_all_apps.py",
        "tests/ci_matrix.py",
        "tests/ci_sim_plan.py",
        "tests/dmmu_ppn_equiv_check.py",
        "tests/formal_predicates.py",
        "tests/l0_store_boundary.py",
        "tests/rs_int_equiv_check.py",
        "tests/sby_config.py",
        "tests/test_fpga_build.py",
        "tests/test_run_formal.py",
        "tests/test_run_yosys.py",
        "tests/test_rvv_ci.py",
    }
)
APPLICATION_NAME = re.compile(r"(?:\.\./|apps/)([A-Za-z0-9_.-]+)")
LOCAL_ACTION = re.compile(r"\./(\.github/actions/[A-Za-z0-9_-]+)")
MODULE_NAME = re.compile(r"[A-Za-z_]\w*(?:\.\w+)*")
PATH_NAME = re.compile(r"[\w.+/-]*\w\.\w+")

# What the expressions of a keyed workflow definition can use. A key holds the
# matrix row, the definitions of the needed jobs and their environment. The
# listed properties of the run only name it or choose which jobs run.
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
CONDITION = re.compile(r"^[ \t-]*if:[ \t]*(?![|>]-?\s*$)(.+)$", re.MULTILINE)
IDENTIFIER = re.compile(r"(?<![\w.\])-])([A-Za-z_][\w-]*(?:\.[\w*-]+)*)(\s*\()?")
KEYED_CONTEXTS = {"env", "inputs", "job", "matrix", "needs", "steps", "strategy"}
RUN_CONTEXTS = {
    "github.event.action",
    "github.event.head_commit.message",
    "github.event.label.name",
    "github.event.pull_request.labels.*.name",
    "github.event.pull_request.number",
    "github.event_name",
    "github.job",
    "github.ref",
    "github.ref_name",
    "github.repository",
    "github.run_attempt",
    "github.run_id",
    "github.server_url",
    "github.sha",
    "github.token",
    "github.workspace",
}
FUNCTIONS = {
    "always",
    "cancelled",
    "contains",
    "failure",
    "format",
    "fromJSON",
    "join",
    "startsWith",
    "success",
    "toJSON",
}
# Workflow fields that choose when it runs or what else runs beside it.
UNSHARED_FIELDS = {"name", "on", "True", "concurrency", "jobs"}

# Environment variables that can change what a simulation does: those that the
# wrapper passes to the image, and those of the compilers and of Python.
WRAPPER = "scripts/frost.py"
BEHAVIOUR_PREFIXES = ("COCOTB_", "FROST_", "PYTEST_", "PYTHON", "VERILATOR_")
# These name the run or choose what it reuses. Any other variable whose value
# differs between two runs gives them different keys.
RUN_VARIABLES = {
    "FROST_REUSE_COMMIT",
    "FROST_REUSE_FORCE",
    "FROST_REUSE_NO_RTL",
    "FROST_REUSE_REF",
    "FROST_REUSE_RUN_URL",
    "FROST_SIM_MODELS",
    "FROST_SIM_REUSE_FORCE",
    "FROST_SIM_SCOPE",
}

# The states of an attempt. The status in GitHub's words for a job that passed
# is "success"; every other one is a failure here.
STARTED = "started"
FAILED = "failed"
PASSED = "passed"
RECORD_FIELDS = {
    "count",
    "entry",
    "evidence",
    "key",
    "lifetime",
    "origin",
    "schema",
    "status",
    "test",
}


def static_input(path: str) -> bool:
    """Return whether a file outside sw/apps is in every key."""
    if path.startswith(tuple(f"{tree}/" for tree in CACHE_FULL_TREES)):
        return not path.endswith(".md")
    if path.endswith((".md", ".py")) or path in BY_VALUE:
        return False
    if path.startswith((*OTHER_TREES, *OTHER_FILES, "asic/")):
        return False
    return not path.startswith("boards/") or PurePosixPath(path).suffix in HDL_SUFFIXES


def blob(data: bytes) -> str:
    """Return the name that Git gives to a file's contents."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def git(root: Path, *arguments: str) -> str:
    """Return the output of a Git command that reads a checkout."""
    command = ["git", "--no-replace-objects", "-C", str(root), *arguments]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise ReuseKeyError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


class Checkout:
    """The files tracked by a checkout's HEAD commit."""

    def __init__(self, root: Path) -> None:
        """Read each file's mode and blob, or a submodule's commit, from HEAD."""
        self.root = root.resolve()
        self.commit = git(self.root, "rev-parse", "HEAD").strip()
        self.entries: dict[str, str] = {}
        listing = git(self.root, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
        for line in listing.split("\0")[:-1]:
            description, _, path = line.partition("\t")
            mode, _, identity = description.split()
            self.entries[path] = f"{mode} {identity}"
        self.static = set()
        self.applications: dict[str, list[str]] = {}
        self.by_name: dict[str, set[str]] = {}
        for path, entry in self.entries.items():
            parts = path.split("/")
            if path.startswith("sw/apps/") and len(parts) > 3:
                if not path.endswith(".md"):
                    self.applications.setdefault(parts[2], []).append(path)
            elif static_input(path):
                self.static.add(path)
            if entry.startswith("160000"):
                self.static.add(path)
            self.by_name.setdefault(parts[-1], set()).add(path)
        self._named: dict[str, set[str]] = {}
        self._references: dict[str, set[str]] = {}

    def text(self, path: str) -> str:
        """Return the text of a tracked file, or nothing for a link or submodule."""
        if not self.entries[path].startswith("100"):
            return ""
        return (self.root / path).read_text(errors="replace")

    # -- What a job sees ----------------------------------------------------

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

    def paths(self, text: str) -> set[str]:
        """Return the tracked files that a text names.

        A name without a directory stands for the Python files with that name.
        """
        found = set()
        for match in PATH_NAME.findall(text):
            name = re.sub(r"^(?:\.{0,2}/)+", "", match)
            named = self.by_name.get(name.rpartition("/")[2], set())
            if "/" in name:
                found |= {p for p in named if p == name or p.endswith(f"/{name}")}
            elif name.endswith(".py"):
                found |= named
        return found

    def build_file_paths(self, path: str) -> set[str]:
        """Return the tracked files that a Makefile names outside its comments."""
        if path not in self._references:
            text = re.sub(r"(?m)#.*$", "", self.text(path))
            self._references[path] = self.paths(text)
        return self._references[path]

    def modules(self, name: str, directory: str) -> set[str]:
        """Return the tracked files that an import of a module can load."""
        if not MODULE_NAME.fullmatch(name):
            return set()
        path = name.replace(".", "/")
        bases = [f"{root}/{path}" if root else path for root in IMPORT_ROOTS]
        bases.append(f"{directory}/{path}")
        files = {f"{base}{end}" for base in bases for end in (".py", "/__init__.py")}
        return files & self.entries.keys()

    def references(self, path: str) -> set[str]:
        """Return the tracked files that a Python file imports or names.

        A string that is a module's name or contains a file's name counts, so
        that importlib and command lines are covered. Documentation does not.
        """
        if path in self._references:
            return self._references[path]
        text = self.text(path)
        tree = ast.parse(runner_code(text) if path == RUNNER else text)
        directory = PurePosixPath(path).parent.as_posix()
        documentation = {
            id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)
        }
        found = set()
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                package = f"{node.module}." if node.module else ""
                names = [package + alias.name for alias in node.names]
                names.append(package.rstrip("."))
                if node.level:
                    parent = PurePosixPath(path).parents[node.level - 1].as_posix()
                    for name in names:
                        base = PurePosixPath(parent, name.replace(".", "/")).as_posix()
                        found |= {f"{base}.py", f"{base}/__init__.py"}
                    continue
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in documentation:
                    names = [node.value]
                    found |= self.paths(node.value)
            for name in names:
                found |= self.modules(name, directory)
        self._references[path] = found & self.entries.keys()
        return self._references[path]

    def closure(self, roots: Iterable[str]) -> set[str]:
        """Return the files that a job's code loads or names, from its first files.

        A Python file in another tree brings the rest of that tree.
        """
        pending = [path for path in roots if path in self.entries]
        seen: set[str] = set()
        while pending:
            path = pending.pop()
            if path in seen or path.endswith(".md"):
                continue
            if path.startswith((*NOT_LOADED, *OTHER_FILES)):
                continue
            seen.add(path)
            for directory in PurePosixPath(path).parents:
                names = (str(directory / name) for name in UNNAMED_MODULES)
                pending.extend(name for name in names if name in self.entries)
            if path.endswith(".py"):
                pending.extend(self.references(path))
        return seen

    def files(self, view: Mapping[str, Iterable[str]]) -> dict[str, str]:
        """Return the files that a job sees, with their modes and contents.

        The view lists the first files of the job's code, its directories in
        sw/apps and the local actions of its workflow definition.
        """
        applications = self.application_files(view["applications"])
        build_files = {
            path
            for path in self.static | applications
            if path.endswith((".mk", "/Makefile"))
            and not path.startswith(("sw/uboot/", "asic/"))
        }
        roots = set(view["roots"]) | {p for p in applications if p.endswith(".py")}
        for path in build_files:
            roots |= self.build_file_paths(path)
        actions = tuple(f"{name}/" for name in view["actions"])
        selected = self.closure(roots) | self.static | applications | BY_VALUE
        trees = {
            tree
            for tree in OTHER_TREES
            if any(p.startswith(tree) and p.endswith(".py") for p in selected)
        }
        selected |= {
            path
            for path in self.entries
            if path.startswith((*actions, *trees)) and not path.endswith(".md")
        }
        return {p: self.entries[p] for p in sorted(selected & self.entries.keys())}

    # -- The working tree ---------------------------------------------------

    def prune(self, files: Mapping[str, str]) -> int:
        """Delete every tracked file that a job does not see, and count them."""
        removed = self.entries.keys() - files.keys()
        for path in removed:
            (self.root / path).unlink()
            for directory in PurePosixPath(path).parents:
                try:
                    (self.root / directory).rmdir()
                except OSError:
                    break
        return len(removed)

    def state(self, path: str) -> str:
        """Return a path's mode and contents in the working tree, like entries."""
        file = self.root / path
        if file.is_symlink():
            return f"120000 {blob(os.readlink(file).encode())}"
        if file.is_file():
            mode = "100755" if file.stat().st_mode & 0o100 else "100644"
            return f"{mode} {blob(file.read_bytes())}"
        if not file.is_dir():
            return "nothing"
        if not any(file.iterdir()):
            # A submodule that this job did not fetch.
            return self.entries[path]
        if not (file / ".git").exists():
            return "a directory"
        inner = Checkout(file)
        if altered := inner.altered(inner.entries):
            return f"a submodule with a different {altered[0]}"
        return f"160000 {inner.commit}"

    def altered(self, files: Mapping[str, str]) -> list[str]:
        """Return the paths that differ from a checkout with only these files.

        It compares contents, because an edit can keep a file's times.
        """
        return sorted(
            path
            for path, entry in self.entries.items()
            if (
                self.state(path) != entry
                if path in files
                else os.path.lexists(self.root / path)
            )
        )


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


def registry_lookups(statement: ast.stmt) -> set[str]:
    """Return the names of the registry entries that a statement looks up.

    The empty name stands for a use that does not spell out one entry.
    """
    found = set()
    plain = set()
    for node in ast.walk(statement):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id == "TEST_REGISTRY" and isinstance(
                node.slice, ast.Constant
            ):
                plain.add(id(node.value))
                found.add(str(node.slice.value))
        elif isinstance(node, ast.alias):
            if node.name in REGISTRY_NAMES and node.asname:
                found.add("")
        elif isinstance(node, ast.Attribute):
            if node.attr in REGISTRY_NAMES or node.attr == "for_test":
                found.add("")
        elif isinstance(node, ast.Name):
            if node.id in REGISTRY_NAMES and id(node) not in plain:
                found.add("")
    return found


def runner_code(source: str) -> str:
    """Return the runner's statements except those that only list tests."""
    lines = source.splitlines()
    kept = []
    for node in ast.parse(source).body:
        if not registry_statement(node):
            decorators = getattr(node, "decorator_list", [])
            first = min(item.lineno for item in (node, *decorators))
            kept.append("\n".join(lines[first - 1 : node.end_lineno]))
    return "\n".join(kept)


def check_expressions(text: str) -> None:
    """Refuse a workflow text whose expressions use a value outside the key."""
    expressions = EXPRESSION.findall(text) + CONDITION.findall(text)
    for expression in expressions:
        code = re.sub(r"'(?:[^']|'')*'", "''", expression)
        for name, call in IDENTIFIER.findall(code):
            if call:
                known = name in FUNCTIONS
            else:
                known = (
                    name.partition(".")[0] in KEYED_CONTEXTS
                    or name in RUN_CONTEXTS
                    or name in ("true", "false", "null")
                )
            if not known:
                raise ReuseKeyError(f"no key holds {name} in {expression.strip()}")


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


def required_evidence(job: str, row: Mapping[str, Any]) -> list[str]:
    """Return a pattern for each file that a pass of a row must leave.

    The job of a reused row uploads the same files again.
    """
    shard = row.get("shard")
    covered = row.get("coverage") == 1
    if job == "test-verilator":
        covered = row["mem_config"] in row["shard"]["coverage"]
    elif job == "test-pa-width" and isinstance(shard, Mapping):
        covered = row["capacity_gib"] in shard["coverage"]
    patterns = {
        "test-pa-width": ["tests/results/pa.json"],
        "test-arch-compliance": ["architecture.jsonl"],
        "test-riscv-tests": ["architecture.jsonl"],
        "test-rvv": [f"rvv-v{row.get('vlen')}-{row.get('index')}.zip"],
    }.get(job, [])
    return patterns + (["coverage-job/*.dat"] if covered else [])


def push_context(tools_id: str, main_run: str, lifetime: str) -> dict[str, Any]:
    """Return the tool image and the place of a push among the main runs.

    A [no-rtl] push has the newest run's count, and that run may not have
    finished. The first run of a block may still be simulating, so for its
    count such a push uses the block before.
    """
    if not tools_id or not lifetime or not main_run.isdigit():
        raise ReuseKeyError("no tool image identity or main run count given")
    count = int(main_run)
    marked = no_rtl_push()
    block = (max(count - 1, 0) if marked else count) // FULL_RUN_PERIOD
    return {
        "tools": tools_id,
        "lifetime": lifetime,
        "block": block,
        "count": count,
        "marked": marked,
    }


class KeyMaker:
    """Compute the keys of one push from its checkout and push_context."""

    def __init__(
        self,
        checkout: Checkout,
        workflow: Mapping[str, Any],
        context: Mapping[str, Any],
        registry: Mapping[str, Any],
    ) -> None:
        """Read what the keys share."""
        self.checkout = checkout
        self.workflow = workflow
        self.context = dict(context)
        self.registry = registry
        self.runner = digest(runner_code(checkout.text(RUNNER)).encode())
        self.budgets = [
            json.loads(checkout.text(name)) for name in (PROGRAM_BUDGETS, UNIT_BUDGETS)
        ]
        self._uses: dict[str, set[str]] = {}
        self._files: dict[tuple[str, ...], tuple[dict[str, str], set[str]]] = {}
        self._views: dict[str, dict[str, list[str]]] = {}
        self._definitions: dict[str, dict[str, Any]] = {}

    def definition(self, job: str) -> dict[str, Any]:
        """Return the workflow text of a job and the jobs it needs, less its matrix."""
        if job not in self._definitions:
            jobs = self.workflow["jobs"]
            needed: dict[str, Any] = {}
            pending = [job]
            while pending:
                name = pending.pop()
                if name not in needed:
                    fields = jobs[name].items()
                    needed[name] = {k: v for k, v in fields if k != "strategy"}
                    needs = jobs[name].get("needs", [])
                    pending += [needs] if isinstance(needs, str) else needs
            shared = {
                str(k): v
                for k, v in self.workflow.items()
                if str(k) not in UNSHARED_FIELDS
            }
            self._definitions[job] = {"shared": shared, "jobs": needed}
        return self._definitions[job]

    def view(self, job: str) -> dict[str, list[str]]:
        """Return the scripts and local actions that a job's definition names."""
        if job in self._views:
            return self._views[job]
        scripts: set[str] = set()
        actions: set[str] = set()
        for name, definition in self.definition(job)["jobs"].items():
            for step in definition.get("steps", []):
                check_expressions(f"${{{{ {step.get('if', '')} }}}}")
            check_expressions(f"${{{{ {definition.get('if', '')} }}}}")
            text = "\n".join(strings(definition))
            check_expressions(text)
            if name in BY_RESULT:
                continue
            actions.update(LOCAL_ACTION.findall(text))
            scripts |= self.checkout.paths(text)
        prefixes = tuple(f"{name}/" for name in actions)
        for path in self.checkout.entries:
            if path.startswith(prefixes):
                text = self.checkout.text(path)
                check_expressions(text)
                scripts |= self.checkout.paths(text)
        check_expressions("\n".join(strings(self.definition(job)["shared"])))
        roots = sorted(p for p in scripts if p.endswith(".py"))
        self._views[job] = {
            "roots": [p for p in roots if not p.startswith(NOT_LOADED)],
            "actions": sorted(actions),
            "applications": sorted(JOBS.get(job, ())),
        }
        return self._views[job]

    def used_tests(self, path: str) -> set[str]:
        """Return the registry entries that a file's code looks up.

        Its pytest functions are separate tests. A lookup of a name that the
        file does not spell out can return any entry, so all of them count.
        """
        if path not in self._uses:
            text = self.checkout.text(path)
            uses: set[str] = set()
            # Parsing every file would take most of the planner's time.
            named = any(name in text for name in (*REGISTRY_NAMES, "for_test"))
            for statement in ast.parse(text).body if named else ():
                name = getattr(statement, "name", "")
                if isinstance(statement, ast.FunctionDef) and name.startswith("test_"):
                    continue
                uses |= registry_lookups(statement)
            self._uses[path] = set(self.registry) if "" in uses else uses
        return self._uses[path]

    def selected(self, job: SimulationJob) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the registry entries a row uses and what the row's job sees.

        A job that is not planned from the registry can still run one of its
        entries, like TestRIG.
        """
        tests = dict(job.tests)
        while True:
            # A name that starts with a dot is in the package cocotb_tests.
            benches = {
                re.sub(r"^cocotb_tests(?=\.)", "", name)
                for config in tests.values()
                for name in config.python_test_module.split(",")
            }
            row = {
                "benches": sorted(benches),
                "applications": sorted(job.applications),
            }
            chosen = (job.job, *row["benches"], "", *row["applications"])
            if chosen not in self._files:
                files = self.checkout.files(joined(self.view(job.job), row))
                if missing := {bench_file(name) for name in benches} - files.keys():
                    raise ReuseKeyError(f"{min(missing)} is not a tracked bench")
                uses: set[str] = set()
                for path in files:
                    if path.endswith(".py") and path not in OWN_TESTS_ONLY:
                        uses |= self.used_tests(path)
                self._files[chosen] = files, uses
            files, uses = self._files[chosen]
            if uses <= tests.keys():
                return tests, {**row, "files": files}
            tests.update({name: self.registry[name] for name in sorted(uses)})

    def entries(self, tests: Mapping[str, Any]) -> list[Any]:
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

    def values(self, job: SimulationJob, tests: Mapping[str, Any]) -> str:
        """Return the digest of a job's inputs besides its files and its row."""
        # Registry entries and TestRIG settings hold absolute checkout paths.
        cases = json.dumps([job.settings, self.entries(tests)], sort_keys=True)
        context = {k: self.context[k] for k in ("tools", "lifetime", "block")}
        return canonical_digest(
            {
                **context,
                "job": job.job,
                "definition": json.dumps(self.definition(job.job), sort_keys=True),
                "cases": cases.replace(f"{self.checkout.root}/", "<root>/"),
                "runner": self.runner,
            }
        )

    def plan(self, job: SimulationJob) -> dict[str, Any]:
        """Return a row's key and what its job needs to compute it again."""
        tests, view = self.selected(job)
        evidence = required_evidence(job.job, job.row)
        common = self.values(job, tests)
        row = {"label": job.label, "row": dict(job.row), "evidence": evidence}
        values = canonical_digest([common, row])
        entry = {
            "key": files_key(values, view["files"]),
            "values": values,
            "evidence": evidence,
            "benches": view["benches"],
            "applications": view["applications"],
        }
        return {**entry, "campaign": files_key(common, view["files"])}

    def key(self, job: SimulationJob) -> str:
        """Return a row's key."""
        key: str = self.plan(job)["key"]
        return key


def bench_file(name: str) -> str:
    """Return the file of a planned row's bench."""
    package = "verif/cocotb_tests" if name.startswith(".") else "tests/"
    return f"{package}{name.replace('.', '/')}.py"


def joined(family: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
    """Return what a row's job sees, from its job's part and its own."""
    return {
        "roots": [*family["roots"], *(bench_file(name) for name in row["benches"])],
        "actions": family["actions"],
        "applications": sorted({*family["applications"], *row["applications"]}),
    }


def strings(value: Any) -> list[str]:
    """Return the strings in a parsed workflow, with their field names."""
    if isinstance(value, Mapping):
        return [text for v in value.values() for text in strings(v)]
    if isinstance(value, list):
        return [text for v in value for text in strings(v)]
    return [str(value)]


def files_key(values: str, files: Mapping[str, str]) -> str:
    """Return the key of a job from the digest of its values and its files.

    The values already hold what the job uses of the files in BY_VALUE.
    """
    keyed = {path: entry for path, entry in files.items() if path not in BY_VALUE}
    return canonical_digest([SCHEMA, SALT, values, keyed])


def seed_from(key: str) -> str:
    """Return the seed that a key gives its simulations."""
    return f"sim-{key[:32]}"


def main_plan(
    maker: KeyMaker, jobs: Iterable[SimulationJob], fresh: Iterable[str], reuse: bool
) -> dict[str, Any]:
    """Return what the build-docker job passes on to look up every row.

    The fresh rows always run in a whole checkout. The shards of the vector
    campaign share one seed, which its report compares, so it cannot depend on
    the shard.
    """
    plan: dict[str, Any] = {BUILDER: {**maker.view(BUILDER), "rows": {}}}
    campaigns = set()
    for job in jobs:
        if job.job not in plan:
            plan[job.job] = {**maker.view(job.job), "rows": {}}
        row = maker.plan(job)
        campaign = row.pop("campaign")
        if job.job == "test-rvv":
            campaigns.add(seed_from(campaign))
        plan[job.job]["rows"][job.label] = row
    if len(campaigns) > 1:
        raise ReuseKeyError("the shards of the vector campaign differ in their inputs")
    for name in fresh:
        job_name, _, label = name.partition("/")
        plan[job_name]["rows"][label] = {}
    return {
        "planned": True,
        "enabled": reuse,
        "commit": maker.checkout.commit,
        "context": maker.context,
        "campaign_seed": campaigns.pop() if reuse and campaigns else "",
        "jobs": plan,
    }


def behaviour(environment: Mapping[str, str]) -> dict[str, str]:
    """Return the environment variables that can change a simulation.

    The wrapper's own lists name what it passes to the image.
    """
    source = ast.parse((ROOT / WRAPPER).read_text())
    names = {
        node.value
        for statement in source.body
        if ModuleSource.names(statement)
        & {"FORWARDED_ENV_NAMES", "COCOTB_ENV_NAMES", "WORKFLOW_ENV_NAMES"}
        for node in ast.walk(statement)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    names |= {*CACHE_COMPILER_ENV_VARS, "SIM", "MAKEFLAGS"}
    return {
        name: value
        for name, value in sorted(environment.items())
        if (name in names or name.startswith(BEHAVIOUR_PREFIXES))
        and name not in RUN_VARIABLES
    }


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def job_key(planned: str, environment: Mapping[str, str]) -> str:
    """Return a job's key from its planned key and its environment."""
    return canonical_digest([planned, dict(environment)])


def prefix(key: str) -> str:
    """Return the start of the names of a key's cache entries."""
    return f"sim-state-v{SCHEMA}-{key}-"


def attempt() -> str:
    """Name this attempt of this run."""
    return f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"


def read_json(path: Path) -> Any:
    """Return a JSON file's value, or None if there is no readable file."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def copy(source: Path, target: Path) -> str:
    """Copy an evidence file and return the digest of the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return digest(target.read_bytes())


def write_record(root: Path, record: Mapping[str, Any]) -> None:
    """Write the only file of the state directory."""
    shutil.rmtree(root / STATE, ignore_errors=True)
    (root / STATE).mkdir(parents=True)
    text = json.dumps(record, indent=1, sort_keys=True)
    (root / STATE / "record.json").write_text(text + "\n")


def new_record(selection: Mapping[str, Any], status: str, entry: str) -> dict[str, Any]:
    """Describe this attempt."""
    return {
        "schema": SCHEMA,
        "test": selection["test"],
        "key": selection["key"],
        "entry": entry,
        "status": status,
        "count": selection["context"]["count"],
        "lifetime": selection["context"]["lifetime"],
        "origin": environment_origin(),
        "evidence": {},
    }


def named_origin(origin: Any) -> bool:
    """Return whether a record names the run and the commit that passed."""
    return (
        isinstance(origin, dict)
        and origin.keys() == {"run_url", "commit", "ref"}
        and all(isinstance(value, str) and value for value in origin.values())
        and re.fullmatch(r"[0-9a-f]{40}", origin["commit"]) is not None
    )


def wrong_evidence(evidence: Any, required: Iterable[str], saved: Path) -> str:
    """Return how the saved files differ from what a pass must leave, or nothing."""
    if not isinstance(evidence, dict):
        return "the record lists no evidence"
    patterns = list(required)
    matches = [
        [path for path in evidence if fnmatch.fnmatchcase(path, pattern)]
        for pattern in patterns
    ]
    if any(len(found) != 1 for found in matches) or len(evidence) != len(patterns):
        return "the record does not list the evidence that the job leaves"
    for path, value in evidence.items():
        file = saved / path
        if ".." in PurePosixPath(path).parts or not file.resolve().is_relative_to(
            saved.resolve()
        ):
            return f"the evidence path {path} is outside the record"
        if (
            file.is_symlink()
            or not file.is_file()
            or digest(file.read_bytes()) != value
        ):
            return f"the evidence file {path} is missing or changed"
    return ""


def refusal(record: Any, matched: str, selection: Mapping[str, Any]) -> str:
    """Return why a key's newest record does not show a pass, or nothing.

    CI passes the name of the entry that it restored, which is empty if there
    was none or the restore failed. Every counted main run renews the records
    of the passes it reuses, so an older record says nothing about the run
    before this one. That run may have failed without saving a record.
    """
    context = selection["context"]
    if not matched:
        return "no earlier run recorded a result for its key"
    if not isinstance(record, dict) or record.keys() != RECORD_FIELDS:
        return "the record is incomplete"
    expected = {
        "schema": SCHEMA,
        "test": selection["test"],
        "key": selection["key"],
        "entry": matched,
        "lifetime": context["lifetime"],
    }
    if any(record[field] != value for field, value in expected.items()):
        return "the record belongs to another entry"
    if record["status"] != PASSED:
        return "the last attempt with its key did not pass"
    recent = (context["count"] - 1, context["count"])
    if type(record["count"]) is not int or record["count"] not in recent:
        return "the main run before this one did not renew the pass"
    if not named_origin(record["origin"]):
        return "the record does not name the run that passed"
    return ""


@dataclasses.dataclass(frozen=True)
class Decision:
    """What a job does."""

    run: bool
    reason: str
    # The cache entry to save before the job continues, and whether a job that
    # cannot save it must stop.
    entry: str = ""
    required: bool = False


def decide(
    root: Path, selection: Mapping[str, Any], matched: str, forced: bool
) -> Decision:
    """Decide whether a job with a key runs, and write its new record.

    A reused job puts the evidence of the earlier pass where the upload steps
    expect it. A job that runs although a pass is known must first replace
    that record, because a later push would reuse the pass if this simulation
    failed and could not save that either.

    A counted run renews the record of a pass that it reuses. A [no-rtl] push
    does not, because the counted run beside it may have started the same
    simulation again.
    """
    context = selection["context"]
    record = read_json(root / STATE / "record.json")
    known = ""
    reason = refusal(record, matched, selection)
    if not reason:
        known = describe_origin(record["origin"])
        if forced:
            reason = "every simulation is forced"
        elif canary(selection["test"], selection["commit"]):
            reason = f"it is a canary for the pass in {known}"
        else:
            saved = root / EVIDENCE
            reason = wrong_evidence(record["evidence"], selection["evidence"], saved)
    start = prefix(selection["key"]) + attempt()
    if reason:
        shutil.rmtree(root / EVIDENCE, ignore_errors=True)
        entry = f"{start}-{STARTED}"
        write_record(root, new_record(selection, STARTED, entry))
        (root / SELECTION).write_text(json.dumps({**selection, "known": known}) + "\n")
        return Decision(True, reason, entry, bool(known))
    for path in record["evidence"]:
        copy(root / EVIDENCE / path, root / path)
    if context["marked"]:
        return Decision(False, known)
    entry = f"{start}-renewed"
    write_record(root, {**record, "entry": entry, "count": context["count"]})
    return Decision(False, known, entry)


def prune(root: Path, plan: Mapping[str, Any], view: Mapping[str, Any]) -> Checkout:
    """Delete the tracked files that a planned job does not see."""
    checkout = Checkout(root)
    if checkout.commit != plan["commit"]:
        raise ReuseKeyError(f"the planner read {plan['commit']}, not {checkout.commit}")
    files = checkout.files(view)
    if "values" in view and files_key(view["values"], files) != view["key"]:
        raise ReuseKeyError("the job and the planner select different files")
    removed = checkout.prune(files)
    print(f"Kept {len(files)} tracked files and deleted the {removed} others")
    return checkout


def verify(root: Path, selection: Mapping[str, Any]) -> None:
    """Check that a job ran in the checkout and environment of its key.

    It raises ReuseKeyError if not.
    """
    try:
        checkout = Checkout(root)
        if checkout.commit != selection["commit"]:
            raise ReuseKeyError("the checkout has another commit")
        files = checkout.files(selection)
        altered = checkout.altered(files)
    except OSError as error:
        raise ReuseKeyError(f"a file of its key is gone: {error}") from error
    if altered:
        raise ReuseKeyError(
            f"{len(altered)} tracked paths changed during the job, first {altered[0]}"
        )
    if files_key(selection["values"], files) != selection["planned"]:
        raise ReuseKeyError("its files give another key")
    if behaviour(os.environ) != selection["environment"]:
        raise ReuseKeyError("its environment changed during the job")


def collect_evidence(root: Path, required: Iterable[str]) -> dict[str, str]:
    """Copy the files that a pass must leave to the cached directory."""
    shutil.rmtree(root / EVIDENCE, ignore_errors=True)
    digests = {}
    for pattern in required:
        # The workflow uploads a directory with all its files.
        name = pattern.rpartition("/")[0] + "/*" if "*" in pattern else pattern
        found = sorted(root.glob(name))
        if (
            len(found) != 1
            or found[0].is_symlink()
            or not found[0].is_file()
            or not found[0].match(pattern)
        ):
            raise ReuseKeyError(f"the job did not leave exactly one {pattern}")
        path = found[0].relative_to(root).as_posix()
        digests[path] = copy(found[0], root / EVIDENCE / path)
    return digests


# ---------------------------------------------------------------------------
# CI commands
# ---------------------------------------------------------------------------


def planned_row(plan: Mapping[str, Any], job: str, label: str) -> dict[str, Any]:
    """Return what a row's job sees and its planned key.

    It is empty if the row always runs in a whole checkout. A row that the
    planner does not list fails the job.
    """
    if not plan["planned"]:
        return {}
    family = plan["jobs"][job]
    row = family["rows"][label]
    if not row:
        return {}
    return {
        **{name: row[name] for name in ("key", "values", "evidence")},
        **joined(family, row),
    }


def command_select(arguments: argparse.Namespace) -> int:
    """Print the key, the seed and the cache entries that a job looks up."""
    plan = json.loads(arguments.plan)
    row = planned_row(plan, arguments.job, arguments.label)
    key = seed = ""
    if row and plan["enabled"]:
        key = job_key(row["key"], behaviour(os.environ))
        seed = seed_from(row["key"])
    write_output("key", key)
    write_output("seed", seed)
    write_output("prefix", prefix(key) if key else "")
    write_output("evidence", "true" if key and row["evidence"] else "false")
    return 0


def command_decide(arguments: argparse.Namespace) -> int:
    """Decide whether a job runs, and delete the files that it does not see."""
    plan = json.loads(arguments.plan)
    row = planned_row(plan, arguments.job, arguments.label)
    name = f"{arguments.job}/{arguments.label}"
    decision = Decision(True, "it does not reuse passes in this run")
    if row and plan["enabled"]:
        environment = behaviour(os.environ)
        selection = {
            "test": name,
            "key": job_key(row["key"], environment),
            "planned": row["key"],
            "commit": plan["commit"],
            "context": plan["context"],
            "environment": environment,
            **{k: v for k, v in row.items() if k != "key"},
        }
        # A person who reruns a job asks for its simulation.
        forced = arguments.force == "true" or os.environ["GITHUB_RUN_ATTEMPT"] != "1"
        decision = decide(ROOT, selection, arguments.matched, forced)
    if row and decision.run:
        prune(ROOT, plan, row)
    text = (
        f"`{name}` runs: {decision.reason}."
        if decision.run
        else f"`{name}` is reused. The same simulation passed in {decision.reason}."
    )
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as stream:
            stream.write(text + "\n")
    write_output("run", "true" if decision.run else "false")
    write_output("entry", decision.entry)
    write_output("required", "true" if decision.required else "false")
    return 0


def command_prune(arguments: argparse.Namespace) -> int:
    """Delete the files that the job that builds the simulators does not see."""
    plan = json.loads(arguments.plan)
    if plan["planned"]:
        prune(ROOT, plan, plan["jobs"][BUILDER])
    return 0


def command_record(arguments: argparse.Namespace) -> int:
    """Record how a job ended. A refused record does not fail the job.

    The record of the attempt's start stays the newest one if the job passed
    but cannot be recorded. The entry names tell CI what to save.
    """
    selection = json.loads((ROOT / SELECTION).read_text())
    name, known = selection["test"], selection["known"]
    start = prefix(selection["key"]) + attempt()
    shutil.rmtree(ROOT / STATE, ignore_errors=True)
    write_output("started", f"{start}-{STARTED}")
    if arguments.status != "success":
        entry = f"{start}-{FAILED}"
        write_record(ROOT, new_record(selection, FAILED, entry))
        write_output("failed", entry)
        if known and arguments.status == "failure":
            print(
                f"::error::{name} failed although the same simulation passed in "
                f"{known}. Its key misses an input, or the simulation is not "
                "deterministic."
            )
        return 0
    try:
        verify(ROOT, selection)
        record = new_record(selection, PASSED, f"{start}-{PASSED}")
        if not named_origin(record["origin"]):
            raise ReuseKeyError("the environment does not name the run")
        record["evidence"] = collect_evidence(ROOT, selection["evidence"])
    except ReuseKeyError as error:
        print(f"::warning::{name} passed but records nothing: {error}")
        return 0
    write_record(ROOT, record)
    write_output("passed", record["entry"])
    if record["evidence"]:
        write_output("evidence", record["entry"].replace("-state-", "-evidence-", 1))
    print(f"{name} can record its pass")
    return 0


def main(argv: Iterable[str] | None = None) -> int:
    """Run a CI helper command."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler, text in (
        ("select", command_select, "print a job's key and seed"),
        ("decide", command_decide, "decide whether a job runs"),
        ("prune", command_prune, "keep what the simulator builds see"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--plan", required=True, help="the planner's sim_keys")
        if name != "prune":
            command.add_argument("--job", required=True)
            command.add_argument("--label", required=True, help="the job's matrix row")
        if name == "decide":
            command.add_argument(
                "--matched", required=True, help="the restored cache entry, or nothing"
            )
            command.add_argument("--force", choices=["true", "false"], required=True)
        command.set_defaults(handler=handler)
    record = commands.add_parser("record", help="record how a job ended")
    record.add_argument(
        "--status", choices=["success", "failure", "cancelled"], required=True
    )
    record.set_defaults(handler=command_record)
    arguments = parser.parse_args(None if argv is None else list(argv))
    return int(arguments.handler(arguments))


if __name__ == "__main__":
    sys.exit(main())
