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

"""Check that a push marked [no-rtl] changes only documentation and host tests.

A push to main whose head commit message contains [no-rtl] runs beside the
other main runs instead of waiting behind them. This check fails the run if
the push changes anything else: RTL, formal files, benches, software, scripts,
fixtures, build files or workflows. Every file is protected unless a rule
below allows it.

GitHub keeps one waiting run per group, so a marked push can replace a marked
run that had not started. A push can also start no run at all, for example
because of a [skip ci] in a commit message, because a workflow made it with
the repository's own token, or because the workflow was disabled. The check
therefore starts at the end of the last push without the marker for which
GitHub lists a CI run. The messages do not decide this: GitHub's list does. A
push that it does not list counts as unchecked, and GitHub's list of pushes
tells where such a push began. If the lists do not reach far enough, the check
fails. A listed run may be waiting, or an unmarked push may have replaced it.

Every commit since then is checked by itself, on side branches too, so a
change that a later commit takes back is found.

Before a landing, run it on the branch. It needs gh with access to GitHub:

    python3 tests/ci_landing_guard.py --before origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import ast
import builtins
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from ci_main_runs import COUNTING_JOB, MARKER, RunListError, workflow_runs

# With one of these in a commit message, a push can start no run.
SKIPPED = (
    "[skip ci]",
    "[ci skip]",
    "[no ci]",
    "[skip actions]",
    "[actions skip]",
    "skip-checks:true",
    "skip-checks: true",
)
ROOT = Path(__file__).resolve().parents[1]
DOCUMENTATION = ("docs/", "perf-modeling/docs/", "perf-modeling/results/")
# Text, figures and recorded results. No job runs a file of these types.
DOCUMENTATION_TYPES = {
    ".csv",
    ".gz",
    ".json",
    ".jsonl",
    ".md",
    ".patch",
    ".png",
    ".sha256",
    ".svg",
    ".txt",
}
# An added, a changed and a deleted regular file that is not executable.
PLAIN_MODES = {"000000", "100644"}
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# The test files that only the host test job runs. Every other job gives pytest
# the names of its own test files (tests/test_ci_job_order.py checks this), and
# no other file uses these. A marked push may change or delete one that keeps
# to the rules of host_code. A push without the marker adds a file here, or
# takes it off if another file starts to use it.
HOST_TESTS = frozenset(
    {
        "tests/test_aplic_msi_mutations.py",
        "tests/test_asic_sram.py",
        "tests/test_attributed_net_initialisers.py",
        "tests/test_axi_bridge_roster.py",
        "tests/test_capture_program.py",
        "tests/test_ci_coverage_jobs.py",
        "tests/test_ci_formal_budgets.py",
        "tests/test_ci_formal_memory.py",
        "tests/test_ci_image.py",
        "tests/test_ci_landing_guard.py",
        "tests/test_ci_ownership.py",
        "tests/test_ci_script_imports.py",
        "tests/test_ci_sim_models.py",
        "tests/test_ci_transfers.py",
        "tests/test_ci_unit_budgets.py",
        "tests/test_cocotb_make.py",
        "tests/test_coherent_local_source.py",
        "tests/test_combinational_reset.py",
        "tests/test_coverage_report.py",
        "tests/test_coverage_toggle.py",
        "tests/test_ddr_timing.py",
        "tests/test_docker_entrypoint.py",
        "tests/test_fetch_pc_selection_equiv.py",
        "tests/test_formal_control_partitions.py",
        "tests/test_fp_area_references.py",
        "tests/test_fplat_probe.py",
        "tests/test_frost_script.py",
        "tests/test_fu_cdb_adapter_age.py",
        "tests/test_irq_latency_limits.py",
        "tests/test_l2tlb_request_equiv.py",
        "tests/test_near_critical.py",
        "tests/test_opensbi_smoke_make.py",
        "tests/test_perf_lookahead.py",
        "tests/test_perf_measured_ddr.py",
        "tests/test_perf_memory_service.py",
        "tests/test_perf_recall.py",
        "tests/test_perf_replay.py",
        "tests/test_perf_schedule.py",
        "tests/test_perf_service_replay.py",
        "tests/test_perf_sweep.py",
        "tests/test_pipeline_timing.py",
        "tests/test_riscv_toolchain.py",
        "tests/test_rva23_linux.py",
        "tests/test_rva23_u_edge.py",
        "tests/test_rva23_u_exec.py",
        "tests/test_rva23_u_mem.py",
        "tests/test_sby_includes.py",
        "tests/test_store_completion_projection.py",
        "tests/test_suite_guard.py",
        "tests/test_uboot_drivers.py",
        "tests/test_vcu118_flash.py",
        "tests/test_vec_admission_environment.py",
        "tests/test_vector_perf_shapes.py",
        "tests/test_verible_lint.py",
        "tests/test_x3_ecc_capture.py",
        "tests/test_x3_endpoint_physopt.py",
        "tests/test_x3_flush_guidance.py",
        "tests/test_x3_local_placement.py",
        "tests/test_x3_pd_target_pin_swaps.py",
        "tests/test_x3_post_place_gate.py",
        "tests/test_yosys_equivalence_shards.py",
    }
)
# Marks that select no job.
HOST_MARKS = {"filterwarnings", "parametrize", "skip", "skipif", "usefixtures", "xfail"}
# Ways to load or run code that the file does not import by name, and to give
# a test a mark that does not show.
DYNAMIC_MODULES = {"imp", "importlib", "pkgutil", "runpy"}
DYNAMIC_NAMES = {
    "__builtins__",
    "__dict__",
    "__import__",
    "__test__",
    "add_marker",
    "attrgetter",
    "compile",
    "eval",
    "exec",
    "getattr",
    "globals",
    "import_module",
    "locals",
    "pytest_plugins",
    "pytestmark",
    "setattr",
    "vars",
}
# re.compile and monkeypatch.setattr only share a name with these, and a local
# variable can be called modules.
DYNAMIC_ATTRIBUTES = DYNAMIC_NAMES - {"compile", "setattr"} | {"modules"}
# pytest collects a function, a method or a class whose name starts like this,
# wherever it was defined.
COLLECTED = ("test", "Test")


class GuardError(Exception):
    """The push cannot be checked."""


def git(root: Path, *arguments: str, allowed: tuple[int, ...] = (0,)) -> str:
    """Return the output of a Git command, or raise GuardError.

    A replaced object or a setting that hides submodules would hide a change.
    """
    options = ("--no-replace-objects", "-c", "diff.ignoreSubmodules=none")
    result = subprocess.run(
        ["git", *options, "-C", str(root), *arguments], capture_output=True, text=True
    )
    if result.returncode not in allowed:
        raise GuardError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout


def pushes(root: Path) -> dict[str, str]:
    """Return the commit before each recent push to main, by the pushed commit.

    A commit that two pushes ended at has no single commit before it, so it is
    left out.
    """
    command = ["gh", "api", "repos/{owner}/{repo}/activity?ref=refs/heads/main"]
    command[-1] += "&per_page=100"
    try:
        result = subprocess.run(command, cwd=root, capture_output=True, text=True)
        listed = json.loads(result.stdout) if result.returncode == 0 else None
        if not isinstance(listed, list):
            raise ValueError(result.stderr.strip() or "unexpected answer")
        ends = [push["after"] for push in listed]
        return {p["after"]: p["before"] for p in listed if ends.count(p["after"]) == 1}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise GuardError(f"GitHub does not list the pushes: {error}") from error


def started(root: Path) -> set[str]:
    """Return the pushed commits for which GitHub lists a run of the CI workflow."""
    try:
        runs = workflow_runs(COUNTING_JOB, root).values()
    except RunListError as error:
        raise GuardError(str(error)) from error
    return {run.commit for run in runs if run.push}


def unchecked(root: Path, before: str, after: str) -> str:
    """Explain why a push that GitHub lists no run for may have started none."""
    for line in git(root, "rev-list", f"{before}..{after}").splitlines():
        message = git(root, "log", "-1", "--format=%B", line).lower()
        if found := [text for text in SKIPPED if text in message]:
            return f"{line[:10]} contains {found[0]}"
    return "no commit message explains it"


def last_checked(root: Path, before: str, head: str) -> str:
    """Return the end of the last push that started a run without the marker.

    before must be the end of the push before this one, and an ancestor of head
    along first parents, as in a push that adds commits. GitHub compares
    messages without regard to case.
    """
    name = git(root, "rev-parse", "--verify", "--quiet", f"{before}^{{commit}}").strip()
    history = set(git(root, "rev-list", "--first-parent", head).split())
    ran = started(root)
    starts: dict[str, str] | None = None
    while True:
        if name not in history:
            raise GuardError(f"{name} is not a first-parent ancestor of {head}")
        marked = MARKER in git(root, "log", "-1", "--format=%B", name).lower()
        if name in ran and not marked:
            return name
        if starts is None:
            starts = pushes(root)
        if name not in starts:
            raise GuardError(f"GitHub lists no single push to main that ends at {name}")
        begin = starts[name]
        reason = f"it is marked {MARKER}" if marked else "GitHub lists no CI run for it"
        history.discard(name)
        if begin in history and not marked:
            reason += f" ({unchecked(root, begin, name)})"
        print(f"Also checking the push that ended at {name[:10]}: {reason}")
        name = begin


def own_tests(tree: ast.Module) -> bool:
    """Return whether a test file defines all its tests and shows their marks.

    A test that it imports, assigns or inherits has the marks that it got
    elsewhere. So can a decorator that does not come from pytest.
    """
    functions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    bound = []
    # The names in the module and in its classes, but not those of a function.
    outside: list[ast.AST] = [tree]
    while outside:
        for node in ast.iter_child_nodes(outside.pop()):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bound.append(node.id)
            if not isinstance(node, functions):
                outside.append(node)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            bound.append(node.attr)
        elif isinstance(node, ast.Global):
            bound += node.names
        elif isinstance(node, ast.Import):
            bound += [alias.asname for alias in node.names if alias.asname]
        elif isinstance(node, ast.ImportFrom):
            bound += [alias.asname or alias.name for alias in node.names]
        elif isinstance(node, ast.ClassDef):
            if node.keywords or not all(
                isinstance(base, ast.Name) and base.id in {*classes, *dir(builtins)}
                for base in node.bases
            ):
                return False
        if isinstance(node, (*functions[:2], ast.ClassDef)):
            shown = [ast.unparse(item) for item in node.decorator_list]
            if node.name.startswith(COLLECTED) and not all(
                text.startswith("pytest.") for text in shown
            ):
                return False
    return not any(name.startswith(COLLECTED) for name in bound)


def host_code(source: str) -> bool:
    """Return whether a test file shows all it loads, its tests and their marks.

    It imports pytest and other modules under their own names, uses only marks
    that select no job, and runs no code that it builds or finds by name.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    if not own_tests(tree):
        return False
    bases = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    # Calls of getattr that spell out a harmless name.
    lookups = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value not in {*DYNAMIC_ATTRIBUTES, "mark"}
    }
    marks = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in HOST_MARKS
    }
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            origin = getattr(node, "module", None) or ""
            for alias in node.names:
                name = alias.name if isinstance(node, ast.Import) else origin
                if name.partition(".")[0] in DYNAMIC_MODULES:
                    return False
                if {alias.name, alias.asname} & {*DYNAMIC_NAMES, "modules", "*"}:
                    return False
                if name.partition(".")[0] in {"pytest", "_pytest"} and (
                    isinstance(node, ast.ImportFrom) or alias.asname
                ):
                    return False
        elif isinstance(node, ast.Name):
            if node.id in DYNAMIC_NAMES and not (
                node.id == "getattr" and id(node) in lookups
            ):
                return False
            # pytest is used only as pytest.<name>, so that no other name can
            # stand for its marks.
            if node.id == "pytest" and id(node) not in bases:
                return False
        elif isinstance(node, ast.Attribute):
            if node.attr in DYNAMIC_ATTRIBUTES:
                return False
            if node.attr == "mark" and id(node) not in marks:
                return False
    return True


def host_test(root: Path, path: str, commit: str) -> bool:
    """Return whether only the host test job can run a test file of a commit."""
    if path not in HOST_TESTS:
        return False
    if not git(root, "ls-tree", commit, "--", path):
        return True
    excluded = ("*.md", path, "tests/ci_landing_guard.py")
    others = (":(top)", *(f":(top,exclude){name}" for name in excluded))
    # Another file that names it can import it or select it for another job.
    search = ("grep", "-lwF", "-e", Path(path).stem, commit, "--", *others)
    if git(root, *search, allowed=(0, 1)):
        return False
    return host_code(git(root, "show", f"{commit}:{path}"))


def documentation(path: str) -> bool:
    """Return whether a file of this name holds text or data that no job runs."""
    suffix = Path(path).suffix
    if path.startswith(DOCUMENTATION):
        return suffix in DOCUMENTATION_TYPES
    return suffix == ".md"


def changes(root: Path, base: str, commit: str) -> dict[str, set[str]]:
    """Return the files that differ between two commits, with their modes."""
    options = ("--raw", "--no-renames", "--ignore-submodules=none", "-z")
    fields = git(root, "diff-tree", "-r", *options, base, commit).split("\0")
    return {
        path: set(description.lstrip(":").split()[:2])
        for description, path in zip(fields[0:-1:2], fields[1::2], strict=True)
    }


def protected_changes(root: Path, base: str, commit: str) -> set[str]:
    """Return the files that a marked push may not change in this way."""
    return {
        path
        for path, modes in changes(root, base, commit).items()
        if not modes <= PLAIN_MODES
        or not (
            documentation(path)
            or (host_test(root, path, base) and host_test(root, path, commit))
        )
    }


def protected_history(root: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Return each protected change since a commit, and the commit that made it.

    A merge of two branches changes only the files that differ from every
    parent. A landing is also compared with the state of main before it.
    """
    found = []
    landings = set(git(root, "rev-list", "--first-parent", f"{base}..{head}").split())
    listing = git(root, "rev-list", "--reverse", "--parents", f"{base}..{head}")
    for line in listing.splitlines():
        commit, *parents = line.split()
        differences = [
            protected_changes(root, parent, commit)
            for parent in parents or [EMPTY_TREE]
        ]
        protected = set.intersection(*differences)
        if commit in landings:
            protected |= differences[0]
        found += [(commit, path) for path in sorted(protected)]
    return found


def main(argv: Iterable[str] | None = None) -> int:
    """Check a push and explain a failure."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--before", required=True, help="main before the push")
    parser.add_argument("--head", required=True, help="the pushed commit")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    arguments = parser.parse_args(None if argv is None else list(argv))
    try:
        base = last_checked(arguments.root, arguments.before, arguments.head)
        protected = protected_history(arguments.root, base, arguments.head)
    except GuardError as error:
        print(f"::error::The {MARKER} push cannot be checked: {error}")
        return 1
    if protected:
        print(
            f"::error::This push is marked {MARKER} but {len(protected)} protected "
            f"changes landed since {base[:10]}. Push again without the marker."
        )
        print("\n".join(f"{commit[:10]} {path}" for commit, path in protected))
        return 1
    print(f"No protected file changed since {base[:10]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
