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
import dataclasses
import json
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath

from ci_main_runs import (
    COUNTING_JOB,
    MARKER,
    QUERY_TIMEOUT,
    RunListError,
    workflow_runs,
)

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
# Third-party packages used in host tests that cannot define pytest fixtures or
# parameter marks.
SAFE_EXTERNAL_MODULES = frozenset({"yaml"})
# Names in another module that indicate pytest fixture or mark construction.
FIXTURE_NAMES = frozenset(
    {
        "fixture",
        "yield_fixture",
        "FixtureFunctionDefinition",
        "FixtureFunctionMarker",
        "_pytestfixturefunction",
    }
)
PYTEST_MARK_NAMES = frozenset(
    {
        "pytest",
        "_pytest",
        "ParameterSet",
        "Mark",
        "MarkDecorator",
        "MarkGenerator",
    }
)
SAFE_BUILTINS = (frozenset(dir(builtins)) - DYNAMIC_NAMES) | {
    "__doc__",
    "__file__",
    "__name__",
    "__package__",
}
SAFE_DATA_METHODS = frozenset(
    {
        "append",
        "clear",
        "copy",
        "count",
        "endswith",
        "extend",
        "format",
        "get",
        "index",
        "insert",
        "items",
        "join",
        "keys",
        "lower",
        "lstrip",
        "pop",
        "read_bytes",
        "read_text",
        "remove",
        "replace",
        "resolve",
        "rstrip",
        "setdefault",
        "sort",
        "split",
        "splitlines",
        "startswith",
        "strip",
        "union",
        "update",
        "upper",
        "values",
        "with_name",
        "with_suffix",
    }
)
SAFE_CLASS_DECORATORS = frozenset({"dataclass", "dataclasses.dataclass"})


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
        result = subprocess.run(
            command, cwd=root, capture_output=True, text=True, timeout=QUERY_TIMEOUT
        )
        listed = json.loads(result.stdout) if result.returncode == 0 else None
        if not isinstance(listed, list):
            raise ValueError(result.stderr.strip() or "unexpected answer")
        ends = [push["after"] for push in listed]
        return {p["after"]: p["before"] for p in listed if ends.count(p["after"]) == 1}
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        raise GuardError(f"GitHub does not list the pushes: {error}") from error


def started(root: Path) -> set[str]:
    """Return the pushed commits for which GitHub lists a run of the CI workflow."""
    try:
        runs = list(workflow_runs(COUNTING_JOB, root).values())
    except RunListError as error:
        raise GuardError(str(error)) from error
    if len({run.id for run in runs}) != len(runs):
        raise GuardError("GitHub lists a CI run ID more than once")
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


# pytest collects a function, a method or a class whose name starts like this,
# wherever it was defined.
COLLECTED = ("test", "Test")


def _dotted(node: ast.AST) -> str | None:
    """Return dotted attribute path for simple Name/Attribute chains, else None."""
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _is_pytest_call(node: ast.AST, target: str) -> bool:
    """Return whether node is a call to pytest.<target>(...)."""
    return isinstance(node, ast.Call) and _dotted(node.func) == target


def _is_main_guard(stmt: ast.stmt) -> bool:
    """Return whether stmt is `if __name__ == '__main__':` with no else branch."""
    if not isinstance(stmt, ast.If) or stmt.orelse:
        return False
    test = stmt.test
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        pair = (test.left, test.comparators[0])
        has_name = any(isinstance(n, ast.Name) and n.id == "__name__" for n in pair)
        has_main = any(
            isinstance(n, ast.Constant) and n.value == "__main__" for n in pair
        )
        return has_name and has_main
    return False


def _iter_scope_statements(stmts: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield every statement in a block, recursing into all compound statements.

    Walks if/for/while/with/try/match blocks generically without descending
    into FunctionDef, AsyncFunctionDef, ClassDef, or `if __name__ == '__main__':`
    bodies (which do not execute on import).
    """
    for stmt in stmts:
        if _is_main_guard(stmt):
            continue
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                yield from _iter_scope_statements([child])
            elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                yield from _iter_scope_statements(child.body)


def _is_fixture_decorator(
    node: ast.AST,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> bool:
    """Return whether a decorator is <pytest>.fixture or <fixture_alias>."""
    target = node.func if isinstance(node, ast.Call) else node
    dotted = _dotted(target)
    if dotted is None:
        return False
    if dotted in fixture_aliases:
        return True
    parts = dotted.split(".")
    return (
        len(parts) == 2
        and parts[0] in pytest_mods
        and parts[1]
        in (
            "fixture",
            "yield_fixture",
        )
    )


def _is_hookimpl_decorator(
    node: ast.AST, pytest_mods: frozenset[str] = frozenset({"pytest"})
) -> bool:
    """Return whether a decorator is <pytest>.hookimpl or <pytest>.hookimpl(...)."""
    target = node.func if isinstance(node, ast.Call) else node
    dotted = _dotted(target)
    if dotted is None:
        return False
    parts = dotted.split(".")
    return len(parts) == 2 and parts[0] in pytest_mods and parts[1] == "hookimpl"


def _fixture_defined_name(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> str | None:
    """Return the registered fixture name if func is a local pytest fixture."""
    for dec in func.decorator_list:
        if not _is_fixture_decorator(dec, pytest_mods, fixture_aliases):
            continue
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    return kw.value.value
        return func.name
    return None


def _is_safe_host_mark_expr(node: ast.AST) -> bool:
    """Return whether node is a literal host-only pytest.mark expression."""
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_is_safe_host_mark_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Call):
        if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
            kw.arg is None for kw in node.keywords
        ):
            return False
        node = node.func
    path = _dotted(node)
    if path is None or not path.startswith("pytest.mark."):
        return False
    parts = path.split(".")
    return len(parts) == 3 and parts[2] in HOST_MARKS


def _parametrize_direct_argnames(decorators: Iterable[ast.expr]) -> set[str]:
    """Return parameter names bound directly (not indirectly) by parametrize."""
    names: set[str] = set()
    for dec in decorators:
        if (
            not isinstance(dec, ast.Call)
            or _dotted(dec.func) != "pytest.mark.parametrize"
        ):
            continue
        first = (
            dec.args[0]
            if dec.args
            else next((kw.value for kw in dec.keywords if kw.arg == "argnames"), None)
        )
        argnames: set[str] = set()
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            argnames.update(
                part.strip() for part in first.value.split(",") if part.strip()
            )
        elif isinstance(first, (ast.Tuple, ast.List)):
            for elt in first.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    argnames.add(elt.value)
        indirect = (
            dec.args[2]
            if len(dec.args) >= 3
            else next((kw.value for kw in dec.keywords if kw.arg == "indirect"), None)
        )
        if indirect is None or (
            isinstance(indirect, ast.Constant) and indirect.value is False
        ):
            names.update(argnames)
        elif isinstance(indirect, (ast.List, ast.Tuple)) and all(
            isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            for elt in indirect.elts
        ):
            indirect_names = {
                elt.value
                for elt in indirect.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            names.update(argnames - indirect_names)
        # indirect=True or any dynamic expression leaves all argnames as fixture requests.
    return names


def _usefixtures_names(decorators: Iterable[ast.expr]) -> set[str] | None:
    """Return fixture names from @pytest.mark.usefixtures, or None if non-literal."""
    names: set[str] = set()
    for dec in decorators:
        if (
            not isinstance(dec, ast.Call)
            or _dotted(dec.func) != "pytest.mark.usefixtures"
        ):
            continue
        if dec.keywords:
            return None
        for arg in dec.args:
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                return None
            names.add(arg.value)
    return names


def _module_imported_bindings(tree: ast.Module) -> set[str]:
    """Return module- and class-level names bound from imports (all control flow)."""
    imported: set[str] = set()
    assignments: list[tuple[set[str], ast.AST]] = []

    def scan(stmts: list[ast.stmt]) -> None:
        for stmt in _iter_scope_statements(stmts):
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    imported.add(alias.asname or alias.name.partition(".")[0])
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    imported.add(alias.asname or alias.name)
            elif isinstance(stmt, ast.Assign):
                targets = {
                    node.id
                    for target in stmt.targets
                    for node in ast.walk(target)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
                }
                assignments.append((targets, stmt.value))
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                if isinstance(stmt.target, ast.Name):
                    assignments.append(({stmt.target.id}, stmt.value))
            elif isinstance(stmt, ast.ClassDef):
                scan(stmt.body)

    scan(tree.body)
    changed = True
    while changed:
        changed = False
        for targets, value in assignments:
            referenced = {
                node.id for node in ast.walk(value) if isinstance(node, ast.Name)
            }
            if referenced & imported and not (targets <= imported):
                imported |= targets
                changed = True
    return imported


def _requested_fixtures(tree: ast.Module) -> tuple[set[str], set[str]] | None:
    """Return (requested_fixtures, local_fixtures) for a host test module.

    Walks all conditional/compound statements, mixins, and nested classes, and
    retains indirect @pytest.mark.parametrize arguments as fixture requests.
    Returns None if any @pytest.mark.usefixtures decorator uses non-literal args.
    """
    local_fixtures: set[str] = set()
    class_defs: dict[str, ast.ClassDef] = {}
    for stmt in _iter_scope_statements(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if (name := _fixture_defined_name(stmt)) is not None:
                local_fixtures.add(name)
        elif isinstance(stmt, ast.ClassDef):
            class_defs[stmt.name] = stmt

    class_local_fixtures: dict[str, set[str]] = {}
    for cname, cls in class_defs.items():
        class_local_fixtures[cname] = {
            name
            for item in _iter_scope_statements(cls.body)
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (name := _fixture_defined_name(item)) is not None
        }

    def inherited_fixtures(cname: str, seen: frozenset[str] = frozenset()) -> set[str]:
        if cname in seen or cname not in class_defs:
            return set()
        found = set(class_local_fixtures.get(cname, ()))
        for base in class_defs[cname].bases:
            if isinstance(base, ast.Name) and base.id in class_defs:
                found |= inherited_fixtures(base.id, seen | {cname})
        return found

    requested: set[str] = set()

    def record_func(
        func: ast.FunctionDef | ast.AsyncFunctionDef,
        decorators: list[ast.expr],
        is_method: bool,
        excluded_local: set[str],
    ) -> bool:
        used = _usefixtures_names(decorators)
        if used is None:
            return False
        parametrized = _parametrize_direct_argnames(decorators)
        args = [
            arg.arg
            for arg in (
                *func.args.posonlyargs,
                *func.args.args,
                *func.args.kwonlyargs,
            )
        ]
        if is_method and args and args[0] in ("self", "cls"):
            args = args[1:]
        requested.update(((set(args) - parametrized) | used) - excluded_local)
        return True

    def walk_block(
        stmts: list[ast.stmt],
        enclosing_decorators: list[ast.expr],
        in_class: bool,
        excluded_local: set[str],
    ) -> bool:
        for stmt in _iter_scope_statements(stmts):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    stmt.name.startswith("test")
                    or _fixture_defined_name(stmt) is not None
                ):
                    if not record_func(
                        stmt,
                        [*enclosing_decorators, *stmt.decorator_list],
                        in_class,
                        excluded_local,
                    ):
                        return False
            elif isinstance(stmt, ast.ClassDef):
                cls_used = _usefixtures_names(stmt.decorator_list)
                if cls_used is None:
                    return False
                cls_own = {
                    name
                    for item in _iter_scope_statements(stmt.body)
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and (name := _fixture_defined_name(item)) is not None
                }
                cls_local = excluded_local | cls_own | inherited_fixtures(stmt.name)
                requested.update(cls_used - cls_local)
                if not walk_block(
                    stmt.body,
                    [*enclosing_decorators, *stmt.decorator_list],
                    True,
                    cls_local,
                ):
                    return False
        return True

    if not walk_block(tree.body, [], False, local_fixtures):
        return None
    return requested, local_fixtures


def _is_safe_non_test_class_decorator(dec: ast.expr) -> bool:
    """Allow only pytest.* or dataclass decorators on non-Test classes/mixins."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    dotted = _dotted(target)
    if dotted is None:
        return False
    return dotted.startswith("pytest.") or dotted in SAFE_CLASS_DECORATORS


def own_tests(tree: ast.Module) -> bool:
    """Return whether a test file defines all its tests and shows their marks.

    A test that it imports, assigns or inherits has the marks that it got
    elsewhere. So can a decorator that does not come from pytest, or a fixture
    imported from another module.
    """
    functions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    imported_names = _module_imported_bindings(tree)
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
            if node.name.startswith(COLLECTED):
                if not all(
                    ast.unparse(item).startswith("pytest.")
                    for item in node.decorator_list
                ):
                    return False
            elif not all(
                _is_safe_non_test_class_decorator(item) for item in node.decorator_list
            ):
                return False
        if isinstance(node, functions[:2]):
            shown = [ast.unparse(item) for item in node.decorator_list]
            is_fixture = any(
                _is_fixture_decorator(item) for item in node.decorator_list
            )
            if (node.name.startswith(COLLECTED) or is_fixture) and not all(
                text.startswith("pytest.") for text in shown
            ):
                return False
    # Check that no test or fixture requests an imported name as a fixture.
    fixture_reqs = _requested_fixtures(tree)
    if fixture_reqs is None:
        return False
    requested, _ = fixture_reqs
    if requested & imported_names:
        return False
    return not any(name.startswith(COLLECTED) for name in bound)


def host_code(source: str) -> bool:
    """Return whether a test file shows all it loads, its tests and their marks.

    It imports pytest and other modules under their own names, uses only marks
    that select no job, and runs no code that it builds or finds by name.
    Single-file checks cannot resolve symbols defined in other modules;
    host_test() additionally checks imported fixtures and parametrization
    sources across the commit's modules and re-exports.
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
        elif isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            if dotted in (
                "pytest.param",
                "pytest.mark.parametrize",
                "pytest.fixture",
                "pytest.mark.usefixtures",
            ):
                if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
                    kw.arg is None for kw in node.keywords
                ):
                    return False
                if dotted == "pytest.param":
                    for kw in node.keywords:
                        if kw.arg == "marks" and not _is_safe_host_mark_expr(kw.value):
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


@dataclasses.dataclass(frozen=True)
class _ModuleScope:
    """Module- or class-scope imports, definitions, effects, star imports and fixtures."""

    imports: dict[str, list[tuple[str, str, str, int]]]
    defs: dict[str, list[ast.stmt]]
    mutations: dict[str, list[ast.AST]]
    module_effects: tuple[ast.AST, ...]
    star_imports: tuple[tuple[str, int], ...]
    pytest_module_aliases: frozenset[str]
    pytest_fixture_aliases: frozenset[str]
    fixture_aliases: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]
    decorated_funcs: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]


_MUTATING_METHODS = frozenset(
    {
        "append",
        "clear",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "reverse",
        "setdefault",
        "sort",
        "update",
    }
)


def _collect_scope(stmts: list[ast.stmt]) -> _ModuleScope:
    """Collect all imports, definitions, effects, star imports and fixtures in a block."""
    imports: dict[str, list[tuple[str, str, str, int]]] = {}
    defs: dict[str, list[ast.stmt]] = {}
    mutations: dict[str, list[ast.AST]] = {}
    module_effects: list[ast.AST] = []
    star_imports: list[tuple[str, int]] = []
    pytest_mods: set[str] = {"pytest"}
    pytest_fixture_aliases: set[str] = set()
    funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    decorated_funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

    for stmt in _iter_scope_statements(stmts):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local = alias.asname or alias.name.partition(".")[0]
                imports.setdefault(local, []).append(("module", alias.name, "", 0))
                if alias.name.partition(".")[0] in ("pytest", "_pytest"):
                    pytest_mods.add(local)
        elif isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            for alias in stmt.names:
                if alias.name == "*":
                    star_imports.append((mod, stmt.level))
                    continue
                local = alias.asname or alias.name
                imports.setdefault(local, []).append(
                    ("from", mod, alias.name, stmt.level)
                )
                if (
                    mod.partition(".")[0] in ("pytest", "_pytest")
                    and alias.name in FIXTURE_NAMES
                ):
                    pytest_fixture_aliases.add(local)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.setdefault(stmt.name, []).append(stmt)
            funcs.append(stmt)
            if stmt.decorator_list:
                decorated_funcs.append(stmt)
        elif isinstance(stmt, ast.ClassDef):
            defs.setdefault(stmt.name, []).append(stmt)
        elif isinstance(stmt, ast.Assign):
            has_non_name_target = False
            for target in stmt.targets:
                if isinstance(target, (ast.Subscript, ast.Attribute)):
                    has_non_name_target = True
                    if isinstance(target, ast.Subscript) and isinstance(
                        target.value, ast.Name
                    ):
                        mutations.setdefault(target.value.id, []).append(stmt)
                else:
                    for node in ast.walk(target):
                        if isinstance(node, ast.Name) and isinstance(
                            node.ctx, ast.Store
                        ):
                            defs.setdefault(node.id, []).append(stmt)
            if has_non_name_target:
                module_effects.append(stmt)
            else:
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, ast.Call):
                        if (
                            isinstance(sub.func, ast.Attribute)
                            and sub.func.attr in _MUTATING_METHODS
                        ):
                            module_effects.append(stmt)
                            break
                        if (
                            isinstance(sub.func, ast.Name)
                            and sub.func.id not in SAFE_BUILTINS
                        ):
                            module_effects.append(stmt)
                            break
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.value is not None:
                defs.setdefault(stmt.target.id, []).append(stmt)
            elif isinstance(stmt.target, (ast.Subscript, ast.Attribute)):
                module_effects.append(stmt)
        elif isinstance(stmt, ast.AugAssign):
            module_effects.append(stmt)
            if isinstance(stmt.target, ast.Name):
                defs.setdefault(stmt.target.id, []).append(stmt)
        elif isinstance(stmt, ast.Delete):
            module_effects.append(stmt)
        elif isinstance(stmt, ast.Expr) and any(
            isinstance(sub, ast.Call) for sub in ast.walk(stmt.value)
        ):
            module_effects.append(stmt)
            if (
                isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and isinstance(stmt.value.func.value, ast.Name)
            ):
                mutations.setdefault(stmt.value.func.value.id, []).append(stmt)

    pmod_frozen = frozenset(pytest_mods)
    pfix_frozen = frozenset(pytest_fixture_aliases)
    fixture_aliases: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for fn in funcs:
        if (fname := _fixture_defined_name(fn, pmod_frozen, pfix_frozen)) is not None:
            fixture_aliases.setdefault(fname, []).append(fn)

    return _ModuleScope(
        imports=imports,
        defs=defs,
        mutations=mutations,
        module_effects=tuple(module_effects),
        star_imports=tuple(star_imports),
        pytest_module_aliases=pmod_frozen,
        pytest_fixture_aliases=pfix_frozen,
        fixture_aliases=fixture_aliases,
        decorated_funcs=tuple(decorated_funcs),
    )


def _collect_module_scope(tree: ast.Module) -> _ModuleScope:
    """Collect all module-scope imports, definitions, effects and fixtures."""
    return _collect_scope(tree.body)


def _bound_names_in_node(node: ast.AST) -> set[str]:
    """Return parameter/local/comprehension names bound inside node."""
    bound: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in (
                *sub.args.posonlyargs,
                *sub.args.args,
                *sub.args.kwonlyargs,
                *([sub.args.vararg] if sub.args.vararg else ()),
                *([sub.args.kwarg] if sub.args.kwarg else ()),
            ):
                bound.add(arg.arg)
            for inner in ast.walk(sub):
                if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                    bound.add(inner.id)
                elif isinstance(inner, (ast.Import, ast.ImportFrom)):
                    for alias in inner.names:
                        bound.add(alias.asname or alias.name.partition(".")[0])
        elif isinstance(sub, ast.Lambda):
            for arg in (
                *sub.args.posonlyargs,
                *sub.args.args,
                *sub.args.kwonlyargs,
                *([sub.args.vararg] if sub.args.vararg else ()),
                *([sub.args.kwarg] if sub.args.kwarg else ()),
            ):
                bound.add(arg.arg)
        elif isinstance(sub, ast.comprehension):
            for inner in ast.walk(sub.target):
                if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                    bound.add(inner.id)
    return bound


def _free_references(node: ast.AST) -> tuple[set[tuple[str, ...]], set[str]]:
    """Return (dotted attribute chains, bare names) referenced in node."""
    chains: set[tuple[str, ...]] = set()
    names: set[str] = set()
    bound_in_node = _bound_names_in_node(node)
    inner_attrs: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute):
            inner_attrs.add(id(sub.value))
    consumed_names: set[int] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and id(sub) not in inner_attrs:
            dotted = _dotted(sub)
            if dotted is not None:
                parts = tuple(dotted.split("."))
                if parts[0] not in bound_in_node:
                    chains.add(parts)
                cur: ast.AST = sub
                while isinstance(cur, ast.Attribute):
                    cur = cur.value
                consumed_names.add(id(cur))
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            if id(sub) not in consumed_names and sub.id not in bound_in_node:
                names.add(sub.id)
    return chains, names


def _fixture_params_expr(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> tuple[bool, list[ast.expr]]:
    """Return (has_invalid_unpacking_or_non_pytest_fixture_dec, params_exprs)."""
    params: list[ast.expr] = []
    for dec in func.decorator_list:
        if not _is_fixture_decorator(dec, pytest_mods, fixture_aliases):
            return True, []
        if isinstance(dec, ast.Call):
            if any(isinstance(a, ast.Starred) for a in dec.args) or any(
                kw.arg is None for kw in dec.keywords
            ):
                return True, []
            for kw in dec.keywords:
                if kw.arg == "params":
                    params.append(kw.value)
    return False, params


def _fixture_is_autouse(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> bool:
    """Return whether func has a fixture decorator that may be autouse=True."""
    for dec in func.decorator_list:
        if isinstance(dec, ast.Call) and _is_fixture_decorator(
            dec, pytest_mods, fixture_aliases
        ):
            if any(isinstance(a, ast.Starred) for a in dec.args) or any(
                kw.arg is None for kw in dec.keywords
            ):
                return True
            for kw in dec.keywords:
                if kw.arg == "autouse":
                    return not (
                        isinstance(kw.value, ast.Constant) and kw.value.value is False
                    )
    return False


class _CommitModules:
    """Resolve and statically inspect imported modules at one Git commit."""

    def __init__(self, root: Path, commit: str) -> None:
        self.root = root
        self.commit = commit
        listing = git(root, "ls-tree", "-r", "--name-only", "-z", commit)
        self.files = frozenset(
            path for path in listing.split("\0") if path.endswith(".py")
        )
        self._host_path = ""
        self._trees: dict[str, ast.Module | None] = {}
        self._scopes: dict[str, _ModuleScope] = {}
        self._clean_marks: set[tuple[str, str]] = set()
        self._clean_effects: set[str] = set()
        self._checking_effects: set[str] = set()
        self._clean_nonfixtures: set[tuple[str, str]] = set()
        self._clean_calls: set[tuple[str, str]] = set()

    def parse(self, relpath: str) -> ast.Module | None:
        """Read and parse one Python file from the commit."""
        if relpath not in self._trees:
            try:
                source = git(self.root, "show", f"{self.commit}:{relpath}")
                self._trees[relpath] = ast.parse(source)
            except (GuardError, SyntaxError, ValueError):
                self._trees[relpath] = None
        return self._trees[relpath]

    def scope(self, relpath: str) -> _ModuleScope | None:
        """Return collected module scope for relpath, or None if unparseable."""
        if relpath not in self._scopes:
            tree = self.parse(relpath)
            if tree is None:
                return None
            self._scopes[relpath] = _collect_module_scope(tree)
        return self._scopes[relpath]

    def resolve_module(
        self, module: str, current_path: str, level: int = 0
    ) -> list[str]:
        """Return all tracked Python files in commit that can satisfy an import."""
        hits: list[str] = []
        if level > 0:
            parents = PurePosixPath(current_path).parents
            if level - 1 >= len(parents):
                return []
            base_dir = parents[level - 1]
            rel = module.replace(".", "/")
            base = (base_dir / rel).as_posix() if rel else base_dir.as_posix()
            base = "" if base == "." else base
            candidates = (
                [f"{base}.py", f"{base}/__init__.py"] if base else ["__init__.py"]
            )
            return [c for c in candidates if c in self.files]
        if not module:
            return []
        rel = module.replace(".", "/")
        exact = {f"{rel}.py", f"{rel}/__init__.py"}
        suffixes = (f"/{rel}.py", f"/{rel}/__init__.py")
        for path in sorted(self.files):
            if path in exact or path.endswith(suffixes):
                hits.append(path)
        return hits

    def _is_stdlib_or_safe(self, module: str, level: int) -> bool:
        if level > 0 or not module:
            return False
        top = module.partition(".")[0]
        return top in sys.stdlib_module_names or top in SAFE_EXTERNAL_MODULES

    def _is_pkg_submodule(self, relpath: str, sym: str) -> bool:
        if not relpath.endswith("/__init__.py"):
            return False
        pkg_dir = PurePosixPath(relpath).parent.as_posix()
        base = f"{pkg_dir}/{sym}" if pkg_dir != "." else sym
        return f"{base}.py" in self.files or f"{base}/__init__.py" in self.files

    def _module_may_export(
        self, relpath: str, sym: str, seen: frozenset[str] = frozenset()
    ) -> bool:
        """Return whether relpath may bind or star-export sym."""
        if relpath in seen:
            return True
        scoped = self.scope(relpath)
        if scoped is None:
            return True
        if (
            sym in scoped.imports
            or sym in scoped.defs
            or sym in scoped.fixture_aliases
            or self._is_pkg_submodule(relpath, sym)
        ):
            return True
        for mod, level in scoped.star_imports:
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return True
            if self._is_stdlib_or_safe(mod, level):
                continue
            targets = self.resolve_module(mod, relpath, level)
            if not targets or any(
                self._module_may_export(t, sym, seen | {relpath}) for t in targets
            ):
                return True
        return False

    def _star_targets_for(
        self, relpath: str, sym: str, scoped: _ModuleScope
    ) -> list[str] | None:
        """Return repo modules star-imported into relpath that may export sym.

        Returns None if a star import is pytest or unresolvable (fail closed).
        """
        found: list[str] = []
        for mod, level in scoped.star_imports:
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return None
            if self._is_stdlib_or_safe(mod, level):
                continue
            targets = self.resolve_module(mod, relpath, level)
            if not targets:
                return None
            for target in targets:
                if self._module_may_export(target, sym):
                    found.append(target)
        return found

    def _resolve_dotted_binding(
        self,
        relpath: str,
        parts: tuple[str, ...],
        binding: tuple[str, str, str, int],
    ) -> tuple[list[str], str] | None:
        """Resolve one dotted attribute chain against one import binding.

        Returns (module_files, attr_name) for repo modules, ([], '') for safe
        stdlib/external modules, or None if unresolved/pytest.
        """
        head = parts[0]
        kind, mod, orig, level = binding
        if mod.partition(".")[0] in ("pytest", "_pytest"):
            return None
        if self._is_stdlib_or_safe(mod, level):
            return ([], "")
        if kind == "module":
            full = (
                ".".join(parts)
                if mod.startswith(f"{head}.")
                else f"{mod}.{'.'.join(parts[1:])}"
            )
            split_parts = full.split(".")
            for idx in range(len(split_parts) - 1, 0, -1):
                mod_name = ".".join(split_parts[:idx])
                targets = self.resolve_module(mod_name, relpath, level)
                if targets:
                    return (targets, split_parts[idx])
            return None
        sub_name = f"{mod}.{orig}" if mod else orig
        sub_targets = self.resolve_module(sub_name, relpath, level)
        if sub_targets:
            return (sub_targets, parts[1])
        targets = self.resolve_module(mod, relpath, level)
        return (targets, orig) if targets else None

    def _from_import_nonfixture(
        self,
        relpath: str,
        binding: tuple[str, str, str, int],
        active: frozenset[tuple[str, str]],
    ) -> bool:
        """Check whether one import binding cannot produce a pytest fixture."""
        kind, mod, orig, level = binding
        if kind == "module":
            return True
        if mod.partition(".")[0] in ("pytest", "_pytest"):
            return orig not in FIXTURE_NAMES
        if self._is_stdlib_or_safe(mod, level):
            return True
        sub_name = f"{mod}.{orig}" if mod else orig
        if self.resolve_module(sub_name, relpath, level):
            targets = self.resolve_module(mod, relpath, level)
            if not targets or all(
                (s := self.scope(t)) is not None
                and orig not in s.imports
                and orig not in s.defs
                and not s.star_imports
                for t in targets
            ):
                return True
        targets = self.resolve_module(mod, relpath, level)
        return bool(targets) and all(
            self.is_not_fixture(t, orig, active) for t in targets
        )

    def _assign_value_nonfixture(
        self,
        relpath: str,
        value: ast.AST,
        active: frozenset[tuple[str, str]],
        scoped: _ModuleScope,
    ) -> bool:
        """Return whether an assigned RHS expression cannot evaluate to a fixture."""
        if isinstance(value, ast.Name):
            if value.id in scoped.imports or value.id in scoped.defs:
                return self.is_not_fixture(relpath, value.id, active)
            return value.id not in FIXTURE_NAMES
        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
            mod_name = value.value.id
            if mod_name in scoped.imports:
                for binding in scoped.imports[mod_name]:
                    kind, mod, _, level = binding
                    if kind != "module":
                        continue
                    if mod.partition(".")[0] in ("pytest", "_pytest"):
                        if value.attr in FIXTURE_NAMES:
                            return False
                    elif not self._is_stdlib_or_safe(mod, level):
                        targets = self.resolve_module(mod, relpath, level)
                        if not targets or not all(
                            self.is_not_fixture(t, value.attr, active) for t in targets
                        ):
                            return False
                if all(b[0] == "module" for b in scoped.imports[mod_name]):
                    return True
        return self._expr_nonfixture(relpath, value, active, is_decorator=False)

    def is_not_fixture(
        self, relpath: str, sym: str, active: frozenset[tuple[str, str]]
    ) -> bool:
        """Return whether (relpath, sym) is provably not a pytest fixture."""
        key = (relpath, sym)
        if key in self._clean_nonfixtures:
            return True
        if key in active:
            return False
        next_active = active | {key}
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        imp_list = scoped.imports.get(sym, ())
        def_list = scoped.defs.get(sym, ())
        mut_list = scoped.mutations.get(sym, ())
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return False
        is_sub = self._is_pkg_submodule(relpath, sym)
        if not imp_list and not def_list and not star_targets and not is_sub:
            return False
        for binding in imp_list:
            if not self._from_import_nonfixture(relpath, binding, next_active):
                return False
        for stmt in def_list:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    if not self._expr_nonfixture(
                        relpath, dec, next_active, is_decorator=True
                    ):
                        return False
            elif isinstance(stmt, ast.ClassDef):
                continue
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if stmt.value is not None and not self._assign_value_nonfixture(
                    relpath, stmt.value, next_active, scoped
                ):
                    return False
        for mut in mut_list:
            # A bare method call (e.g. CASES.append(3)) mutates a container's
            # contents (checked by symbol_mark_free) but cannot turn a non-fixture
            # binding into a pytest fixture.
            if isinstance(mut, ast.Expr):
                continue
            if not self._expr_nonfixture(relpath, mut, next_active, is_decorator=False):
                return False
        for target in star_targets:
            if not self.is_not_fixture(target, sym, next_active):
                return False
        self._clean_nonfixtures.add(key)
        return True

    def _function_body_returns_nonfixture(
        self,
        relpath: str,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        active: frozenset[tuple[str, str]],
    ) -> bool:
        """Return whether calling node cannot construct or return a pytest fixture."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not self._expr_nonfixture(relpath, dec, active, is_decorator=True):
                    return False
        store_sys_modules = {
            id(sub.value)
            for sub in ast.walk(node)
            if isinstance(sub, ast.Subscript)
            and isinstance(sub.ctx, ast.Store)
            and _dotted(sub.value) == "sys.modules"
        }
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in (
                FIXTURE_NAMES | DYNAMIC_NAMES | {"pytest", "_pytest"}
            ):
                return False
            if isinstance(sub, ast.Attribute) and sub.attr in (
                FIXTURE_NAMES | DYNAMIC_ATTRIBUTES
            ):
                if id(sub) in store_sys_modules:
                    continue
                return False
            if isinstance(sub, (ast.Import, ast.ImportFrom)):
                mod = getattr(sub, "module", None) or ""
                level = getattr(sub, "level", 0)
                if isinstance(sub, ast.Import):
                    for alias in sub.names:
                        top = alias.name.partition(".")[0]
                        if top in ("pytest", "_pytest") or not self._is_stdlib_or_safe(
                            alias.name, 0
                        ):
                            return False
                elif mod.partition(".")[0] in (
                    "pytest",
                    "_pytest",
                ) or not self._is_stdlib_or_safe(mod, level):
                    return False
        return self._expr_nonfixture(relpath, node, active, is_decorator=False)

    def call_returns_nonfixture(
        self, relpath: str, sym: str, active: frozenset[tuple[str, str]]
    ) -> bool:
        """Return whether calling (relpath, sym)(...) cannot return a pytest fixture."""
        key = (relpath, sym)
        if key in self._clean_calls:
            return True
        if key in active:
            return False
        next_active = active | {key}
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        imp_list = scoped.imports.get(sym, ())
        def_list = scoped.defs.get(sym, ())
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return False
        if not imp_list and not def_list and not star_targets:
            return False
        for kind, mod, orig, level in imp_list:
            if kind == "module" or mod.partition(".")[0] in ("pytest", "_pytest"):
                return False
            if self._is_stdlib_or_safe(mod, level):
                continue
            targets = self.resolve_module(mod, relpath, level)
            if not targets or not all(
                self.call_returns_nonfixture(t, orig, next_active) for t in targets
            ):
                return False
        for stmt in def_list:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not self._function_body_returns_nonfixture(
                    relpath, stmt, next_active
                ):
                    return False
            elif isinstance(stmt, ast.ClassDef):
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Name) and sub.id in (
                        FIXTURE_NAMES | {"pytest", "_pytest"}
                    ):
                        return False
                    if isinstance(sub, ast.Attribute) and sub.attr in FIXTURE_NAMES:
                        return False
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                val = stmt.value
                if isinstance(val, ast.Lambda):
                    if not self._function_body_returns_nonfixture(
                        relpath, val, next_active
                    ):
                        return False
                elif isinstance(val, ast.Name):
                    if val.id in SAFE_BUILTINS:
                        continue
                    if val.id in scoped.imports or val.id in scoped.defs:
                        if not self.call_returns_nonfixture(
                            relpath, val.id, next_active
                        ):
                            return False
                    else:
                        return False
                elif isinstance(val, ast.Attribute) and isinstance(val.value, ast.Name):
                    parts = _dotted(val)
                    if parts is None or val.value.id not in scoped.imports:
                        return False
                    split = tuple(parts.split("."))
                    for binding in scoped.imports[val.value.id]:
                        resolved = self._resolve_dotted_binding(relpath, split, binding)
                        if resolved is None:
                            return False
                        targets, attr = resolved
                        if targets and not all(
                            self.call_returns_nonfixture(t, attr, next_active)
                            for t in targets
                        ):
                            return False
                else:
                    return False
        for target in star_targets:
            if not self.call_returns_nonfixture(target, sym, next_active):
                return False
        self._clean_calls.add(key)
        return True

    def _call_expr_nonfixture(
        self,
        relpath: str,
        call: ast.Call,
        active: frozenset[tuple[str, str]],
        bound_in_expr: set[str],
        scoped: _ModuleScope,
    ) -> bool:
        """Return whether one ast.Call expression cannot return a pytest fixture."""
        func = call.func
        if isinstance(func, ast.Call):
            return False
        if isinstance(func, ast.Name):
            fn = func.id
            if fn in FIXTURE_NAMES:
                return False
            if fn in bound_in_expr or fn in SAFE_BUILTINS:
                return True
            if fn in scoped.imports:
                for kind, mod, orig, level in scoped.imports[fn]:
                    if kind == "module" or mod.partition(".")[0] in (
                        "pytest",
                        "_pytest",
                    ):
                        return False
                    if self._is_stdlib_or_safe(mod, level):
                        continue
                    targets = self.resolve_module(mod, relpath, level)
                    if not targets or not all(
                        self.call_returns_nonfixture(t, orig, active) for t in targets
                    ):
                        return False
                if fn not in scoped.defs:
                    return True
            if fn in scoped.defs:
                return self.call_returns_nonfixture(relpath, fn, active)
            return False
        if isinstance(func, ast.Attribute):
            if func.attr in FIXTURE_NAMES:
                return False
            dotted = _dotted(func)
            if dotted is not None:
                parts = tuple(dotted.split("."))
                root = parts[0]
                if root in bound_in_expr:
                    return True
                if root in scoped.imports:
                    for binding in scoped.imports[root]:
                        if binding[1].partition(".")[0] in ("pytest", "_pytest"):
                            # pytest.param(...) and pytest.mark.*(...) construct
                            # ParameterSets/marks, never pytest fixtures; mark
                            # provenance is checked separately by symbol_mark_free.
                            if binding[0] == "module" and (
                                parts[1:] == ("param",)
                                or (len(parts) >= 3 and parts[1] == "mark")
                            ):
                                continue
                            return False
                        if self._is_stdlib_or_safe(binding[1], binding[3]):
                            continue
                        if (
                            binding[0] == "from"
                            and len(parts) == 2
                            and parts[1] in SAFE_DATA_METHODS
                        ):
                            sub_name = (
                                f"{binding[1]}.{binding[2]}"
                                if binding[1]
                                else binding[2]
                            )
                            if not self.resolve_module(sub_name, relpath, binding[3]):
                                targets = self.resolve_module(
                                    binding[1], relpath, binding[3]
                                )
                                if not targets or not all(
                                    self.is_not_fixture(t, binding[2], active)
                                    for t in targets
                                ):
                                    return False
                                continue
                        resolved = self._resolve_dotted_binding(relpath, parts, binding)
                        if resolved is None:
                            return False
                        targets, attr = resolved
                        if targets and not all(
                            self.call_returns_nonfixture(t, attr, active)
                            for t in targets
                        ):
                            return False
                    return True
        return True

    def _expr_nonfixture(
        self,
        relpath: str,
        expr: ast.AST,
        active: frozenset[tuple[str, str]],
        *,
        is_decorator: bool,
    ) -> bool:
        """Return whether expr/decorator cannot construct or return a pytest fixture."""
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        bound_in_expr = _bound_names_in_node(expr)
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name) and sub.id in FIXTURE_NAMES:
                return False
            if isinstance(sub, ast.Attribute) and sub.attr in FIXTURE_NAMES:
                return False
            if isinstance(sub, ast.Call):
                if not self._call_expr_nonfixture(
                    relpath, sub, active, bound_in_expr, scoped
                ):
                    return False
        chains, names = _free_references(expr)
        for parts in chains:
            mod_local = parts[0]
            if mod_local not in scoped.imports:
                continue
            for binding in scoped.imports[mod_local]:
                kind, mod, _, _ = binding
                if kind == "module" and mod.partition(".")[0] in ("pytest", "_pytest"):
                    if is_decorator or any(p in FIXTURE_NAMES for p in parts[1:]):
                        return False
                    continue
                resolved = self._resolve_dotted_binding(relpath, parts, binding)
                if resolved is None:
                    return False
                targets, attr = resolved
                if targets and not all(
                    self.is_not_fixture(t, attr, active) for t in targets
                ):
                    return False
        for name in names:
            if name in scoped.imports:
                for kind, mod, orig, level in scoped.imports[name]:
                    if mod.partition(".")[0] in ("pytest", "_pytest"):
                        if is_decorator or orig in FIXTURE_NAMES:
                            return False
                    elif is_decorator and not self._is_stdlib_or_safe(mod, level):
                        targets = self.resolve_module(mod, relpath, level)
                        if not targets:
                            return False
                        for target in targets:
                            if not self.symbol_mark_free(target, orig, active):
                                return False
                    elif not self._is_stdlib_or_safe(mod, level) and kind == "from":
                        targets = self.resolve_module(mod, relpath, level)
                        if not targets or not all(
                            self.is_not_fixture(t, orig, active) for t in targets
                        ):
                            return False
            if name in scoped.defs:
                if is_decorator:
                    if not self.symbol_mark_free(relpath, name, active):
                        return False
                elif (relpath, name) not in active:
                    if not self.is_not_fixture(relpath, name, active):
                        return False
        return True

    def _module_effects_mark_free(
        self, relpath: str, active: frozenset[tuple[str, str]]
    ) -> bool:
        """Check that no module-level mutation/effect in relpath injects marks."""
        if relpath in self._clean_effects or relpath in self._checking_effects:
            return True
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        self._checking_effects.add(relpath)
        try:
            in_host = relpath == self._host_path
            for effect in scoped.module_effects:
                if not self._node_mark_free(
                    relpath, effect, active, in_host_test=in_host
                ):
                    return False
        finally:
            self._checking_effects.discard(relpath)
        self._clean_effects.add(relpath)
        return True

    def symbol_mark_free(
        self,
        relpath: str,
        sym: str,
        active: frozenset[tuple[str, str]],
        *,
        reexport_chain: frozenset[tuple[str, str]] = frozenset(),
    ) -> bool:
        """Return whether (relpath, sym) cannot produce pytest marks/ParameterSets."""
        key = (relpath, sym)
        if key in self._clean_marks:
            return True
        if key in reexport_chain:
            return False
        if key in active:
            return True
        next_active = active | {key}
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        imp_list = scoped.imports.get(sym, ())
        def_list = scoped.defs.get(sym, ())
        mut_list = scoped.mutations.get(sym, ())
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return False
        if not imp_list and not def_list and not star_targets:
            return False
        for kind, mod, orig, level in imp_list:
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return False
            if self._is_stdlib_or_safe(mod, level):
                continue
            if kind == "module":
                return False
            targets = self.resolve_module(mod, relpath, level)
            if not targets or not all(
                self.symbol_mark_free(
                    t, orig, next_active, reexport_chain=reexport_chain | {key}
                )
                for t in targets
            ):
                return False
        in_host = relpath == self._host_path
        for stmt in (*def_list, *mut_list):
            if not self._node_mark_free(
                relpath, stmt, next_active, in_host_test=in_host
            ):
                return False
        for target in star_targets:
            if not self.symbol_mark_free(
                target, sym, next_active, reexport_chain=reexport_chain | {key}
            ):
                return False
        if not in_host and not self._module_effects_mark_free(relpath, next_active):
            return False
        self._clean_marks.add(key)
        return True

    def _check_chain_in_scope(
        self,
        relpath: str,
        parts: tuple[str, ...],
        scope_obj: _ModuleScope,
        outer_scopes: tuple[_ModuleScope, ...],
        active: frozenset[tuple[str, str]],
        *,
        in_host_test: bool,
        is_module_scope: bool,
    ) -> bool | None:
        """Check dotted chain against one scope layer; None means unbound here."""
        mod_local = parts[0]
        matched = False
        if mod_local in scope_obj.imports:
            matched = True
            for binding in scope_obj.imports[mod_local]:
                resolved = self._resolve_dotted_binding(relpath, parts, binding)
                if resolved is None:
                    return False
                targets, attr = resolved
                if targets and not all(
                    self.symbol_mark_free(t, attr, active) for t in targets
                ):
                    return False
        if mod_local in scope_obj.defs:
            matched = True
            if is_module_scope:
                if not self.symbol_mark_free(relpath, mod_local, active):
                    return False
            else:
                cls_key = (relpath, f"<cls:{id(scope_obj)}>:{mod_local}")
                if cls_key not in active:
                    next_active = active | {cls_key}
                    for stmt in (
                        *scope_obj.defs[mod_local],
                        *scope_obj.mutations.get(mod_local, ()),
                        *scope_obj.module_effects,
                    ):
                        if not self._node_mark_free(
                            relpath,
                            stmt,
                            next_active,
                            in_host_test=in_host_test,
                            extra_scopes=outer_scopes,
                        ):
                            return False
        return True if matched else None

    def _check_name_in_scope(
        self,
        relpath: str,
        name: str,
        scope_obj: _ModuleScope,
        outer_scopes: tuple[_ModuleScope, ...],
        active: frozenset[tuple[str, str]],
        *,
        in_host_test: bool,
        is_module_scope: bool,
    ) -> bool | None:
        """Check bare name against one scope layer; None means unbound here."""
        matched = False
        if name in scope_obj.imports:
            matched = True
            for kind, mod, orig, level in scope_obj.imports[name]:
                if mod.partition(".")[0] in ("pytest", "_pytest"):
                    return False
                if self._is_stdlib_or_safe(mod, level):
                    continue
                if kind == "module":
                    return False
                targets = self.resolve_module(mod, relpath, level)
                if not targets or not all(
                    self.symbol_mark_free(t, orig, active) for t in targets
                ):
                    return False
        if name in scope_obj.defs:
            matched = True
            if is_module_scope:
                if not self.symbol_mark_free(relpath, name, active):
                    return False
            else:
                cls_key = (relpath, f"<cls:{id(scope_obj)}>:{name}")
                if cls_key not in active:
                    next_active = active | {cls_key}
                    for stmt in (
                        *scope_obj.defs[name],
                        *scope_obj.mutations.get(name, ()),
                        *scope_obj.module_effects,
                    ):
                        if not self._node_mark_free(
                            relpath,
                            stmt,
                            next_active,
                            in_host_test=in_host_test,
                            extra_scopes=outer_scopes,
                        ):
                            return False
        return True if matched else None

    def _node_mark_free(
        self,
        relpath: str,
        node: ast.AST,
        active: frozenset[tuple[str, str]],
        *,
        in_host_test: bool,
        extra_scopes: tuple[_ModuleScope, ...] = (),
    ) -> bool:
        """Check that an AST node/statement cannot introduce foreign pytest marks."""
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        for sub in ast.walk(node):
            if not in_host_test:
                if isinstance(sub, ast.Name) and sub.id in (
                    PYTEST_MARK_NAMES | DYNAMIC_NAMES
                ):
                    return False
                if isinstance(sub, ast.Attribute) and sub.attr in (
                    DYNAMIC_ATTRIBUTES | {"mark", "param"}
                ):
                    return False
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    mod = getattr(sub, "module", None) or ""
                    imported_names = [a.name for a in sub.names]
                    if mod.partition(".")[0] in (
                        "pytest",
                        "_pytest",
                        *DYNAMIC_MODULES,
                    ) or any(
                        n.partition(".")[0] in ("pytest", "_pytest", *DYNAMIC_MODULES)
                        for n in imported_names
                    ):
                        return False
        chains, names = _free_references(node)
        for parts in chains:
            mod_local = parts[0]
            if in_host_test and mod_local == "pytest":
                continue
            if mod_local in SAFE_BUILTINS:
                continue
            resolved_here: bool | None = None
            for idx in range(len(extra_scopes) - 1, -1, -1):
                resolved_here = self._check_chain_in_scope(
                    relpath,
                    parts,
                    extra_scopes[idx],
                    extra_scopes[:idx],
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=False,
                )
                if resolved_here is not None:
                    break
            if resolved_here is False:
                return False
            if resolved_here is None:
                mod_result = self._check_chain_in_scope(
                    relpath,
                    parts,
                    scoped,
                    (),
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=True,
                )
                if mod_result is False:
                    return False
                if mod_result is None:
                    star_targets = self._star_targets_for(relpath, mod_local, scoped)
                    if not star_targets or not all(
                        self.symbol_mark_free(t, mod_local, active)
                        for t in star_targets
                    ):
                        return False
        for name in names:
            if in_host_test and name == "pytest":
                continue
            if name in SAFE_BUILTINS:
                continue
            resolved_name: bool | None = None
            for idx in range(len(extra_scopes) - 1, -1, -1):
                resolved_name = self._check_name_in_scope(
                    relpath,
                    name,
                    extra_scopes[idx],
                    extra_scopes[:idx],
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=False,
                )
                if resolved_name is not None:
                    break
            if resolved_name is False:
                return False
            if resolved_name is None:
                mod_res = self._check_name_in_scope(
                    relpath,
                    name,
                    scoped,
                    (),
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=True,
                )
                if mod_res is False:
                    return False
                if mod_res is None:
                    star_targets = self._star_targets_for(relpath, name, scoped)
                    if not star_targets or not all(
                        self.symbol_mark_free(t, name, active) for t in star_targets
                    ):
                        return False
        return True

    def _fixture_func_mark_free(
        self,
        relpath: str,
        func: ast.FunctionDef | ast.AsyncFunctionDef,
        conftests: tuple[str, ...],
        active: frozenset[tuple[str, str]],
    ) -> bool:
        """Return whether one @pytest.fixture function cannot attach foreign marks."""
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        bad_dec, params_exprs = _fixture_params_expr(
            func, scoped.pytest_module_aliases, scoped.pytest_fixture_aliases
        )
        if bad_dec:
            return False
        for param_expr in params_exprs:
            if not self._node_mark_free(
                relpath, param_expr, frozenset(), in_host_test=False
            ):
                return False
        deps = [
            arg.arg
            for arg in (
                *func.args.posonlyargs,
                *func.args.args,
                *func.args.kwonlyargs,
            )
            if arg.arg != "request"
        ]
        used = _usefixtures_names(func.decorator_list)
        if used is None:
            return False
        for dep in set(deps) | used:
            for cpath in conftests:
                if not self._conftest_name_mark_free(cpath, dep, conftests, active):
                    return False
        return True

    def _binding_may_be_autouse_fixture(
        self, relpath: str, sym: str, active: frozenset[tuple[str, str]]
    ) -> bool:
        """Return whether (relpath, sym) may resolve to an autouse=True fixture."""
        key = (relpath, sym)
        if key in active:
            return True
        scoped = self.scope(relpath)
        if scoped is None:
            return True
        next_active = active | {key}
        for func in scoped.fixture_aliases.get(sym, ()):
            if _fixture_is_autouse(
                func, scoped.pytest_module_aliases, scoped.pytest_fixture_aliases
            ):
                return True
        for kind, mod, orig, level in scoped.imports.get(sym, ()):
            if kind == "module" or self._is_stdlib_or_safe(mod, level):
                continue
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return orig in FIXTURE_NAMES
            targets = self.resolve_module(mod, relpath, level)
            if not targets or any(
                self._binding_may_be_autouse_fixture(t, orig, next_active)
                for t in targets
            ):
                return True
        for stmt in scoped.defs.get(sym, ()):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    _fixture_defined_name(
                        stmt,
                        scoped.pytest_module_aliases,
                        scoped.pytest_fixture_aliases,
                    )
                    is not None
                ):
                    if _fixture_is_autouse(
                        stmt,
                        scoped.pytest_module_aliases,
                        scoped.pytest_fixture_aliases,
                    ):
                        return True
                elif not self.is_not_fixture(relpath, stmt.name, frozenset()):
                    return True
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                val = stmt.value
                if val is None:
                    continue
                if isinstance(val, ast.Name) and (
                    val.id in scoped.imports
                    or val.id in scoped.defs
                    or val.id in scoped.fixture_aliases
                ):
                    if self._binding_may_be_autouse_fixture(
                        relpath, val.id, next_active
                    ):
                        return True
                elif (
                    isinstance(val, ast.Attribute)
                    and isinstance(val.value, ast.Name)
                    and val.value.id in scoped.imports
                ):
                    parts = _dotted(val)
                    if parts is None:
                        return True
                    split = tuple(parts.split("."))
                    for binding in scoped.imports[val.value.id]:
                        resolved = self._resolve_dotted_binding(relpath, split, binding)
                        if resolved is None:
                            return True
                        targets, attr = resolved
                        if targets and any(
                            self._binding_may_be_autouse_fixture(t, attr, next_active)
                            for t in targets
                        ):
                            return True
                elif not self._expr_nonfixture(
                    relpath, val, frozenset(), is_decorator=False
                ):
                    return True
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return True
        return any(
            self._binding_may_be_autouse_fixture(t, sym, next_active)
            for t in star_targets
        )

    def _module_autouse_clean(
        self,
        relpath: str,
        conftests: tuple[str, ...],
        seen: frozenset[str],
    ) -> bool:
        """Audit all autouse fixture providers exported by relpath (closed-world)."""
        if relpath in seen:
            return True
        cscope = self.scope(relpath)
        if cscope is None:
            return False
        next_seen = seen | {relpath}
        # 1. Every module-level decorated function must be either a clean fixture
        #    (if autouse) or a recognized pytest.hookimpl (fail closed otherwise).
        for fn in cscope.decorated_funcs:
            if (
                fname := _fixture_defined_name(
                    fn, cscope.pytest_module_aliases, cscope.pytest_fixture_aliases
                )
            ) is not None:
                if _fixture_is_autouse(
                    fn, cscope.pytest_module_aliases, cscope.pytest_fixture_aliases
                ):
                    if not self._conftest_name_mark_free(
                        relpath, fname, conftests, frozenset()
                    ):
                        return False
            elif not all(
                _is_hookimpl_decorator(dec, cscope.pytest_module_aliases)
                for dec in fn.decorator_list
            ):
                if not self.is_not_fixture(relpath, fn.name, frozenset()):
                    return False
        # 2. Every module-level from-import that may be an autouse fixture.
        for local, bindings in cscope.imports.items():
            if any(
                b[0] == "from" for b in bindings
            ) and self._binding_may_be_autouse_fixture(relpath, local, frozenset()):
                if not self._conftest_name_mark_free(
                    relpath, local, conftests, frozenset()
                ):
                    return False
        # 3. Every module-level assignment (attribute alias, factory product, etc.).
        for local, stmts in cscope.defs.items():
            if any(
                isinstance(s, (ast.Assign, ast.AnnAssign, ast.AugAssign)) for s in stmts
            ) and self._binding_may_be_autouse_fixture(relpath, local, frozenset()):
                if not self._conftest_name_mark_free(
                    relpath, local, conftests, frozenset()
                ):
                    return False
        # 4. Every star import into conftest.py can expose autouse fixtures.
        for mod, level in cscope.star_imports:
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return False
            if self._is_stdlib_or_safe(mod, level):
                continue
            targets = self.resolve_module(mod, relpath, level)
            if not targets or not all(
                self._module_autouse_clean(t, conftests, next_seen) for t in targets
            ):
                return False
        return True

    def _conftest_name_mark_free(
        self,
        relpath: str,
        sym: str,
        conftests: tuple[str, ...],
        active: frozenset[tuple[str, str]],
    ) -> bool:
        """Verify that if relpath provides fixture sym, it carries no foreign marks."""
        key = (relpath, sym)
        if key in active:
            return False
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        alias_funcs = scoped.fixture_aliases.get(sym, ())
        imp_list = scoped.imports.get(sym, ())
        def_list = scoped.defs.get(sym, ())
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return False
        if not alias_funcs and not imp_list and not def_list and not star_targets:
            return True
        next_active = active | {key}
        for func in alias_funcs:
            if not self._fixture_func_mark_free(relpath, func, conftests, next_active):
                return False
        for kind, mod, orig, level in imp_list:
            if kind == "module" or self._is_stdlib_or_safe(mod, level):
                continue
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return orig not in FIXTURE_NAMES
            targets = self.resolve_module(mod, relpath, level)
            if not targets or not all(
                self._conftest_name_mark_free(t, orig, conftests, next_active)
                for t in targets
            ):
                return False
        for stmt in def_list:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    _fixture_defined_name(
                        stmt,
                        scoped.pytest_module_aliases,
                        scoped.pytest_fixture_aliases,
                    )
                    == sym
                ):
                    continue
                if not self.is_not_fixture(relpath, stmt.name, frozenset()):
                    return False
            elif isinstance(stmt, ast.ClassDef):
                continue
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                val = stmt.value
                if val is None:
                    continue
                if isinstance(val, ast.Name) and (
                    val.id in scoped.imports
                    or val.id in scoped.defs
                    or val.id in scoped.fixture_aliases
                ):
                    if not self._conftest_name_mark_free(
                        relpath, val.id, conftests, next_active
                    ):
                        return False
                elif (
                    isinstance(val, ast.Attribute)
                    and isinstance(val.value, ast.Name)
                    and val.value.id in scoped.imports
                ):
                    parts = _dotted(val)
                    if parts is None:
                        return False
                    split = tuple(parts.split("."))
                    for binding in scoped.imports[val.value.id]:
                        resolved = self._resolve_dotted_binding(relpath, split, binding)
                        if resolved is None:
                            return False
                        targets, attr = resolved
                        if targets and not all(
                            self._conftest_name_mark_free(
                                t, attr, conftests, next_active
                            )
                            for t in targets
                        ):
                            return False
                elif not self._expr_nonfixture(
                    relpath, val, frozenset(), is_decorator=False
                ):
                    return False
        for target in star_targets:
            if not self._conftest_name_mark_free(target, sym, conftests, next_active):
                return False
        return True

    def _class_bodies_nonfixture(
        self, path: str, stmts: list[ast.stmt], scoped: _ModuleScope
    ) -> bool:
        """Check every class body (including mixins/conditional/nested) for fixtures."""
        for stmt in _iter_scope_statements(stmts):
            if isinstance(stmt, ast.ClassDef):
                if not self._class_body_statements_nonfixture(path, stmt.body, scoped):
                    return False
        return True

    def _class_body_statements_nonfixture(
        self, path: str, stmts: list[ast.stmt], scoped: _ModuleScope
    ) -> bool:
        """Check statements inside one host-file class body (including nested classes)."""
        for stmt in _iter_scope_statements(stmts):
            if isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                for alias in stmt.names:
                    if alias.name == "*":
                        return False
                    if not self._from_import_nonfixture(
                        path, ("from", mod, alias.name, stmt.level), frozenset()
                    ):
                        return False
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if stmt.value is not None and not self._assign_value_nonfixture(
                    path, stmt.value, frozenset(), scoped
                ):
                    return False
            elif isinstance(stmt, ast.ClassDef):
                if not self._class_body_statements_nonfixture(path, stmt.body, scoped):
                    return False
        return True

    def _check_parametrize_in_block(
        self,
        path: str,
        stmts: list[ast.stmt],
        extra_scopes: tuple[_ModuleScope, ...],
    ) -> bool:
        """Check all @pytest.mark.parametrize and @pytest.fixture(params=) with lexical class scopes."""
        for stmt in _iter_scope_statements(stmts):
            if isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    if not self._check_parametrize_in_expr(path, dec, extra_scopes):
                        return False
                cls_scope = _collect_scope(stmt.body)
                if not self._check_parametrize_in_block(
                    path, stmt.body, (*extra_scopes, cls_scope)
                ):
                    return False
            else:
                if not self._check_parametrize_in_expr(path, stmt, extra_scopes):
                    return False
        return True

    def _check_parametrize_in_expr(
        self,
        path: str,
        node: ast.AST,
        extra_scopes: tuple[_ModuleScope, ...],
    ) -> bool:
        """Check parametrize/fixture param expressions inside node with active class scopes."""
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            dotted = _dotted(sub.func)
            param_expr: ast.AST | None = None
            if dotted == "pytest.mark.parametrize":
                param_expr = (
                    sub.args[1]
                    if len(sub.args) >= 2
                    else next(
                        (kw.value for kw in sub.keywords if kw.arg == "argvalues"),
                        None,
                    )
                )
            elif dotted == "pytest.fixture":
                param_expr = next(
                    (kw.value for kw in sub.keywords if kw.arg == "params"), None
                )
            if param_expr is not None:
                if not self._node_mark_free(
                    path,
                    param_expr,
                    frozenset(),
                    in_host_test=True,
                    extra_scopes=extra_scopes,
                ):
                    return False
        return True

    def host_imports_clean(self, path: str, tree: ast.Module) -> bool:
        """Verify imported fixtures, conftest fixtures, and parametrize sources at commit."""
        self._host_path = path
        self._trees[path] = tree
        scoped = self.scope(path)
        if scoped is None:
            return False
        # 1. No module-level imported or alias-bound symbol may be a pytest fixture.
        for local, bindings in scoped.imports.items():
            if any(b[0] == "from" for b in bindings):
                if not self.is_not_fixture(path, local, frozenset()):
                    return False
        for local, stmts in scoped.defs.items():
            if any(isinstance(s, (ast.Assign, ast.AnnAssign)) for s in stmts):
                if not self.is_not_fixture(path, local, frozenset()):
                    return False
        # 2. No class body (including non-Test* mixins) may import or bind a fixture.
        if not self._class_bodies_nonfixture(path, tree.body, scoped):
            return False
        # 3. Every @pytest.mark.parametrize argvalues and @pytest.fixture(params=...)
        #    must resolve cleanly (including class-scoped imports/aliases) without marks.
        if not self._check_parametrize_in_block(path, tree.body, ()):
            return False
        # 4. Any fixture requested from an enclosing conftest.py (or autouse in one)
        #    must not attach non-host marks.
        fixture_reqs = _requested_fixtures(tree)
        if fixture_reqs is None:
            return False
        requested, _ = fixture_reqs
        conftests = tuple(
            cand
            for parent in reversed(PurePosixPath(path).parents)
            if (
                cand := (
                    "conftest.py"
                    if parent.as_posix() == "."
                    else f"{parent.as_posix()}/conftest.py"
                )
            )
            in self.files
        )
        for cpath in conftests:
            for fname in requested:
                if not self._conftest_name_mark_free(
                    cpath, fname, conftests, frozenset()
                ):
                    return False
            if not self._module_autouse_clean(cpath, conftests, frozenset()):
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
    source = git(root, "show", f"{commit}:{path}")
    if not host_code(source):
        return False
    return _CommitModules(root, commit).host_imports_clean(path, ast.parse(source))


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
