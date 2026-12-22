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
import configparser
import dataclasses
import json
import shlex
import subprocess
import sys
import tomllib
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
    "__subclasses__",
    "__test__",
    "add_marker",
    "attrgetter",
    "compile",
    "delattr",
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
# Third-party packages used in host tests or helper modules that cannot define
# pytest fixtures or parameter marks.
SAFE_EXTERNAL_MODULES = frozenset({"cocotb", "yaml"})
# Pytest decorator factories: binding them as aliases (e.g. `from pytest import
# fixture as make_fixture`) does not itself register a fixture, though any
# function decorated with them is audited as a fixture.
PYTEST_DECORATOR_FACTORY_NAMES = frozenset({"fixture", "yield_fixture"})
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
SAFE_CONFTEST_HOOKS = frozenset({"pytest_configure", "pytest_collection_modifyitems"})
PYTEST_CONFIG_FILES = frozenset(
    {"pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"}
)
FORBIDDEN_HOST_DUNDERS = frozenset(
    {"__init_subclass__", "__class_getitem__", "__getattr__"}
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
COLLECTED_OR_HOOK = ("test", "Test", "pytest_")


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


def _iter_import_time_stmts(stmts: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield every statement executed at import/class-definition time."""
    for stmt in _iter_scope_statements(stmts):
        yield stmt
        if isinstance(stmt, ast.ClassDef):
            yield from _iter_import_time_stmts(stmt.body)


def _iter_expr_eval_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield every AST node evaluated inside an expression (skipping lambda bodies)."""
    yield node
    if isinstance(node, ast.Lambda):
        for default in (
            *node.args.defaults,
            *(d for d in node.args.kw_defaults if d is not None),
        ):
            yield from _iter_expr_eval_nodes(default)
        return
    for child in ast.iter_child_nodes(node):
        yield from _iter_expr_eval_nodes(child)


def _iter_stmt_eval_nodes(stmt: ast.stmt) -> Iterator[ast.AST]:
    """Yield all AST nodes evaluated directly by one statement (not child blocks)."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in stmt.decorator_list:
            yield from _iter_expr_eval_nodes(dec)
        for default in (
            *stmt.args.defaults,
            *(d for d in stmt.args.kw_defaults if d is not None),
        ):
            yield from _iter_expr_eval_nodes(default)
        return
    if isinstance(stmt, ast.ClassDef):
        for dec in stmt.decorator_list:
            yield from _iter_expr_eval_nodes(dec)
        for base in stmt.bases:
            yield from _iter_expr_eval_nodes(base)
        for kw in stmt.keywords:
            yield from _iter_expr_eval_nodes(kw.value)
        return
    for field, val in ast.iter_fields(stmt):
        if field in ("body", "orelse", "finalbody"):
            continue
        if field == "handlers":
            for handler in val:
                if isinstance(handler, ast.ExceptHandler) and handler.type is not None:
                    yield from _iter_expr_eval_nodes(handler.type)
            continue
        if field == "cases":
            for case in val:
                if isinstance(case, ast.match_case) and case.guard is not None:
                    yield from _iter_expr_eval_nodes(case.guard)
            continue
        if isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST):
                    yield from _iter_expr_eval_nodes(item)
        elif isinstance(val, ast.AST):
            yield from _iter_expr_eval_nodes(val)


def _iter_all_eval_nodes(stmts: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield every AST node evaluated when importing a module or defining its classes."""
    for stmt in _iter_scope_statements(stmts):
        yield from _iter_stmt_eval_nodes(stmt)
        if isinstance(stmt, ast.ClassDef):
            yield from _iter_all_eval_nodes(stmt.body)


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
        and parts[1] in PYTEST_DECORATOR_FACTORY_NAMES
    )


def _is_hookimpl_decorator(
    node: ast.AST,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    hookimpl_aliases: frozenset[str] = frozenset(),
) -> bool:
    """Return whether a decorator is <pytest>.hookimpl or <hookimpl_alias>."""
    target = node.func if isinstance(node, ast.Call) else node
    dotted = _dotted(target)
    if dotted is None:
        return False
    if dotted in hookimpl_aliases:
        return True
    parts = dotted.split(".")
    return len(parts) == 2 and parts[0] in pytest_mods and parts[1] == "hookimpl"


def _is_pytest_decorator(dec: ast.expr) -> bool:
    """Return whether dec is a direct pytest.* decorator (excluding hookimpl)."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    dotted = _dotted(target)
    if dotted is None or not dotted.startswith("pytest."):
        return False
    return not _is_hookimpl_decorator(dec)


def _fixture_registration(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> tuple[bool, str | None]:
    """Return (is_fixture, literal_registered_name_or_None) for func."""
    for dec in func.decorator_list:
        if not _is_fixture_decorator(dec, pytest_mods, fixture_aliases):
            continue
        if isinstance(dec, ast.Call):
            if any(isinstance(a, ast.Starred) for a in dec.args) or any(
                kw.arg is None for kw in dec.keywords
            ):
                return True, None
            for kw in dec.keywords:
                if kw.arg == "name":
                    if isinstance(kw.value, ast.Constant) and isinstance(
                        kw.value.value, str
                    ):
                        return True, kw.value.value
                    return True, None
        return True, func.name
    return False, None


def _fixture_defined_name(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
    fixture_aliases: frozenset[str] = frozenset(),
) -> str | None:
    """Return guaranteed literal registered fixture name, or None if not literal."""
    _, literal = _fixture_registration(func, pytest_mods, fixture_aliases)
    return literal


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


def _usefixtures_names(
    decorators: Iterable[ast.expr],
    pytest_mods: frozenset[str] = frozenset({"pytest"}),
) -> set[str] | None:
    """Return fixture names from @<pytest>.mark.usefixtures, or None if non-literal."""
    names: set[str] = set()
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        dotted = _dotted(dec.func)
        if dotted is None:
            continue
        parts = dotted.split(".")
        if not (
            len(parts) == 3
            and parts[0] in pytest_mods
            and parts[1] == "mark"
            and parts[2] == "usefixtures"
        ):
            continue
        if dec.keywords or any(isinstance(a, ast.Starred) for a in dec.args):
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


def _deleted_names_in_block(stmts: list[ast.stmt]) -> set[str]:
    """Return names that may be deleted by `del name` anywhere in stmts."""
    return {
        target.id
        for stmt in _iter_scope_statements(stmts)
        if isinstance(stmt, ast.Delete)
        for target in stmt.targets
        if isinstance(target, ast.Name)
    }


def _requested_fixtures(tree: ast.Module) -> tuple[set[str], set[str]] | None:
    """Return (requested_fixtures, definite_local_fixtures) for a host test module.

    Only unconditional top-level or class-level fixtures with a statically known
    literal registered name (and never deleted) can shadow enclosing conftest.py
    fixtures. Conditional or dynamic-name local fixtures are never subtracted.
    Returns None if any @pytest.mark.usefixtures decorator uses non-literal args.
    """
    deleted_top = _deleted_names_in_block(tree.body)
    definite_local: set[str] = set()
    definite_classes: dict[str, ast.ClassDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lit_name = _fixture_defined_name(stmt)
            if lit_name is not None and stmt.name not in deleted_top:
                definite_local.add(lit_name)
        elif isinstance(stmt, ast.ClassDef) and stmt.name not in deleted_top:
            definite_classes[stmt.name] = stmt

    definite_class_fixtures: dict[str, set[str]] = {}
    for cname, cls in definite_classes.items():
        deleted_cls = _deleted_names_in_block(cls.body)
        definite_class_fixtures[cname] = {
            lit_name
            for item in cls.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name not in deleted_cls
            and (lit_name := _fixture_defined_name(item)) is not None
        }

    def inherited_definite_fixtures(
        cname: str, seen: frozenset[str] = frozenset()
    ) -> set[str]:
        if cname in seen or cname not in definite_classes:
            return set()
        found = set(definite_class_fixtures.get(cname, ()))
        for base in definite_classes[cname].bases:
            if isinstance(base, ast.Name) and base.id in definite_classes:
                found |= inherited_definite_fixtures(base.id, seen | {cname})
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
                is_fix, _ = _fixture_registration(stmt)
                if stmt.name.startswith("test") or is_fix:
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
                deleted_cls = _deleted_names_in_block(stmt.body)
                cls_own = {
                    lit_name
                    for item in stmt.body
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name not in deleted_cls
                    and (lit_name := _fixture_defined_name(item)) is not None
                }
                cls_local = (
                    excluded_local | cls_own | inherited_definite_fixtures(stmt.name)
                )
                requested.update(cls_used - cls_local)
                if not walk_block(
                    stmt.body,
                    [*enclosing_decorators, *stmt.decorator_list],
                    True,
                    cls_local,
                ):
                    return False
        return True

    if not walk_block(tree.body, [], False, definite_local):
        return None
    return requested, definite_local


def _is_safe_non_test_class_decorator(dec: ast.expr) -> bool:
    """Allow only pytest.* (excluding hookimpl) or dataclass decorators on mixins."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    dotted = _dotted(target)
    if dotted is None or _is_hookimpl_decorator(dec):
        return False
    return dotted.startswith("pytest.") or dotted in SAFE_CLASS_DECORATORS


def own_tests(tree: ast.Module) -> bool:
    """Return whether a test file defines all its tests and shows their marks.

    A test that it imports, assigns or inherits has the marks that it got
    elsewhere. So can a decorator that does not come from pytest, a pytest_*
    collection hook, a metaclass/subclass hook, or an imported fixture.
    """
    functions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    imported_names = _module_imported_bindings(tree)
    bound: list[str] = []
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
                if not all(_is_pytest_decorator(item) for item in node.decorator_list):
                    return False
            elif not all(
                _is_safe_non_test_class_decorator(item) for item in node.decorator_list
            ):
                return False
        if isinstance(node, functions[:2]):
            if node.name.startswith("pytest_") or node.name in FORBIDDEN_HOST_DUNDERS:
                return False
            if any(_is_hookimpl_decorator(item) for item in node.decorator_list):
                return False
            is_fixture, _ = _fixture_registration(node)
            if (node.name.startswith(COLLECTED) or is_fixture) and not all(
                _is_pytest_decorator(item) for item in node.decorator_list
            ):
                return False
    # Check that no test or fixture requests an imported name as a fixture.
    fixture_reqs = _requested_fixtures(tree)
    if fixture_reqs is None:
        return False
    requested, _ = fixture_reqs
    if requested & imported_names:
        return False
    return not any(name.startswith(COLLECTED_OR_HOOK) for name in bound)


def host_code(source: str) -> bool:
    """Return whether a test file shows all it loads, its tests and their marks.

    It imports pytest and other modules under their own names, uses only marks
    that select no job, defines no pytest_* collection hooks, and runs no code
    that it builds or finds by name. Single-file checks cannot resolve symbols
    defined in other modules; host_test() additionally verifies configuration
    files, enclosing conftest.py modules, imported fixtures, module-closure
    effects, and parametrization sources at the commit.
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
        and node.args[1].value not in {*DYNAMIC_ATTRIBUTES, "mark", "hookimpl"}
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
            if node.attr in DYNAMIC_ATTRIBUTES or node.attr == "hookimpl":
                return False
            if node.attr == "mark" and id(node) not in marks:
                return False
    return True


def _addopts_clean(raw: object) -> bool:
    """Return whether pytest addopts cannot enable plugins or override ini/collection."""
    tokens: list[str]
    if isinstance(raw, str):
        try:
            tokens = shlex.split(raw)
        except ValueError:
            return False
    elif isinstance(raw, list) and all(isinstance(t, str) for t in raw):
        tokens = list(raw)
    else:
        return False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("-p", "--plugin"):
            if idx + 1 >= len(tokens) or not tokens[idx + 1].startswith("no:"):
                return False
            idx += 2
            continue
        if tok.startswith("-p") and len(tok) > 2:
            if not tok[2:].startswith("no:"):
                return False
        elif tok.startswith("--plugin="):
            if not tok.split("=", 1)[1].startswith("no:"):
                return False
        elif tok in (
            "-o",
            "--override-ini",
            "-c",
            "--config-file",
            "--rootdir",
            "--confcutdir",
            "--usefixtures",
        ) or tok.startswith(
            (
                "-o=",
                "--override-ini=",
                "-c=",
                "--config-file=",
                "--rootdir=",
                "--confcutdir=",
                "--usefixtures=",
            )
        ):
            return False
        idx += 1
    return True


def _pytest_options_clean(options: dict[str, object]) -> bool:
    """Return whether a parsed pytest configuration mapping cannot inject fixtures/plugins."""
    for key in ("usefixtures", "required_plugins"):
        val = options.get(key)
        if isinstance(val, str):
            if val.strip():
                return False
        elif val:
            return False
    for key in ("python_files", "python_classes", "python_functions"):
        if key in options:
            return False
    if "addopts" in options and not _addopts_clean(options["addopts"]):
        return False
    return True


def _pytest_config_clean(
    root: Path, commit: str, host_path: str, all_files: frozenset[str]
) -> bool:
    """Audit all tracked pytest configuration files along host_path's ancestors."""
    candidates: list[str] = []
    for parent in reversed(PurePosixPath(host_path).parents):
        prefix = "" if parent.as_posix() == "." else f"{parent.as_posix()}/"
        for name in sorted(PYTEST_CONFIG_FILES):
            cand = f"{prefix}{name}"
            if cand in all_files:
                candidates.append(cand)
    for relpath in candidates:
        try:
            text = git(root, "show", f"{commit}:{relpath}")
        except GuardError:
            return False
        basename = PurePosixPath(relpath).name
        if basename == "pyproject.toml":
            try:
                parsed = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                return False
            tool = parsed.get("tool")
            if isinstance(tool, dict):
                pytest_tbl = tool.get("pytest")
                if isinstance(pytest_tbl, dict):
                    ini_opts = pytest_tbl.get("ini_options")
                    if isinstance(ini_opts, dict) and not _pytest_options_clean(
                        ini_opts
                    ):
                        return False
                    top_opts = {
                        k: v for k, v in pytest_tbl.items() if k != "ini_options"
                    }
                    if top_opts and not _pytest_options_clean(top_opts):
                        return False
        else:
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read_string(text)
            except configparser.Error:
                return False
            section = "tool:pytest" if basename == "setup.cfg" else "pytest"
            if parser.has_section(section):
                opts: dict[str, object] = dict(parser.items(section))
                if not _pytest_options_clean(opts):
                    return False
    return True


def _safe_conftest_hook_body(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Statically verify that a conftest pytest_configure/modifyitems hook is mark-free."""
    if isinstance(func, ast.AsyncFunctionDef):
        return False
    params = [
        arg.arg
        for arg in (
            *func.args.posonlyargs,
            *func.args.args,
            *func.args.kwonlyargs,
        )
    ]
    if func.args.vararg or func.args.kwarg:
        return False
    if func.name == "pytest_configure":
        if params != ["config"]:
            return False
        for stmt in func.body:
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Return) and stmt.value is None:
                continue
            if isinstance(stmt, ast.Expr):
                if isinstance(stmt.value, ast.Constant) and isinstance(
                    stmt.value.value, str
                ):
                    continue
                if (
                    isinstance(stmt.value, ast.Call)
                    and _dotted(stmt.value.func) == "config.addinivalue_line"
                    and len(stmt.value.args) == 2
                    and not stmt.value.keywords
                    and isinstance(stmt.value.args[0], ast.Constant)
                    and stmt.value.args[0].value == "markers"
                    and isinstance(stmt.value.args[1], ast.Constant)
                    and isinstance(stmt.value.args[1].value, str)
                ):
                    continue
            return False
        return True
    if func.name == "pytest_collection_modifyitems":
        if params != ["items"]:
            return False
        forbidden_names = (DYNAMIC_NAMES - {"getattr"}) | {
            "pytest",
            "_pytest",
            "add_marker",
            "own_markers",
            "keywords",
            "parametrize",
            "mark",
            "param",
            "fixture",
            "setattr",
            "delattr",
        }
        forbidden_attrs = (DYNAMIC_ATTRIBUTES - {"getattr", "modules"}) | {
            "add_marker",
            "own_markers",
            "keywords",
            "parametrize",
            "mark",
            "param",
            "fixture",
            "hookimpl",
        }
        body_nodes = [sub for stmt in func.body for sub in ast.walk(stmt)]
        for sub in body_nodes:
            if isinstance(sub, (ast.Global, ast.Nonlocal)):
                return False
            if isinstance(sub, (ast.Import, ast.ImportFrom)):
                mod = getattr(sub, "module", None) or ""
                if mod.partition(".")[0] in ("pytest", "_pytest", *DYNAMIC_MODULES):
                    return False
                for alias in sub.names:
                    if alias.name == "*" or alias.name.partition(".")[0] in (
                        "pytest",
                        "_pytest",
                        *DYNAMIC_MODULES,
                    ):
                        return False
            elif isinstance(sub, ast.Name) and sub.id in forbidden_names:
                return False
            elif isinstance(sub, ast.Attribute) and sub.attr in forbidden_attrs:
                return False
        # Track tainted references to `items` and iterated `item` objects, plus
        # read-only `callspec` views obtained via getattr(item, "callspec", None).
        tainted: set[str] = {"items"}
        callspec_vars: set[str] = set()
        changed = True
        while changed:
            changed = False
            for sub in body_nodes:
                if isinstance(sub, ast.For):
                    iter_names = {
                        n.id for n in ast.walk(sub.iter) if isinstance(n, ast.Name)
                    }
                    if iter_names & (tainted | callspec_vars):
                        for t in ast.walk(sub.target):
                            if isinstance(t, ast.Name) and t.id not in tainted:
                                tainted.add(t.id)
                                changed = True
                elif isinstance(sub, (ast.Assign, ast.AnnAssign)):
                    val = sub.value
                    if val is None:
                        continue
                    targets = (
                        sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                    )
                    target_names = {
                        n.id
                        for tgt in targets
                        for n in ast.walk(tgt)
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                    }
                    if (
                        isinstance(val, ast.Call)
                        and _dotted(val.func) == "getattr"
                        and len(val.args) in (2, 3)
                        and not val.keywords
                        and isinstance(val.args[0], ast.Name)
                        and val.args[0].id in tainted
                        and isinstance(val.args[1], ast.Constant)
                        and val.args[1].value == "callspec"
                    ):
                        if not (target_names <= callspec_vars):
                            callspec_vars |= target_names
                            changed = True
                        continue
                    val_names = {n.id for n in ast.walk(val) if isinstance(n, ast.Name)}
                    if val_names & tainted and not (target_names <= tainted):
                        tainted |= target_names
                        changed = True
                    elif val_names & callspec_vars:
                        # Allow only reading callspec.params.get(<str>) -> plain value.
                        is_params_get = any(
                            isinstance(c, ast.Call)
                            and isinstance(c.func, ast.Attribute)
                            and c.func.attr == "get"
                            and isinstance(c.func.value, ast.Attribute)
                            and c.func.value.attr == "params"
                            and isinstance(c.func.value.value, ast.Name)
                            and c.func.value.value.id in callspec_vars
                            for c in ast.walk(val)
                        )
                        if not is_params_get and not (target_names <= callspec_vars):
                            callspec_vars |= target_names
                            changed = True
        all_protected = tainted | callspec_vars
        for sub in body_nodes:
            if isinstance(sub, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                for tgt in targets:
                    if isinstance(tgt, (ast.Attribute, ast.Subscript)):
                        base_names = {
                            n.id for n in ast.walk(tgt) if isinstance(n, ast.Name)
                        }
                        if base_names & all_protected:
                            return False
            elif isinstance(sub, ast.Delete):
                for tgt in sub.targets:
                    base_names = {
                        n.id for n in ast.walk(tgt) if isinstance(n, ast.Name)
                    }
                    if base_names & all_protected:
                        return False
            elif isinstance(sub, ast.Call):
                # Allow getattr(item, "callspec", None)
                if (
                    _dotted(sub.func) == "getattr"
                    and len(sub.args) in (2, 3)
                    and not sub.keywords
                    and isinstance(sub.args[0], ast.Name)
                    and sub.args[0].id in tainted
                    and isinstance(sub.args[1], ast.Constant)
                    and sub.args[1].value == "callspec"
                ):
                    continue
                # Allow callspec.params.get(<str>)
                if (
                    isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "get"
                    and isinstance(sub.func.value, ast.Attribute)
                    and sub.func.value.attr == "params"
                    and isinstance(sub.func.value.value, ast.Name)
                    and sub.func.value.value.id in callspec_vars
                ):
                    continue
                # Otherwise no protected name may appear as receiver or argument of any call.
                call_names = {n.id for n in ast.walk(sub) if isinstance(n, ast.Name)}
                if call_names & all_protected:
                    return False
        return True
    return False


@dataclasses.dataclass(frozen=True)
class _ModuleScope:
    """Module- or class-scope imports, definitions, effects, order, and fixtures."""

    imports: dict[str, list[tuple[str, str, str, int]]]
    defs: dict[str, list[ast.stmt]]
    mutations: dict[str, list[ast.AST]]
    star_imports: tuple[tuple[str, int], ...]
    pytest_module_aliases: frozenset[str]
    pytest_fixture_aliases: frozenset[str]
    pytest_hookimpl_aliases: frozenset[str]
    all_funcs: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]
    decorated_funcs: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]
    unconditional_order: dict[str, int]
    stmt_order: dict[int, int]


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
    """Collect imports, definitions, aliases, statement order, and functions in a block."""
    imports: dict[str, list[tuple[str, str, str, int]]] = {}
    defs: dict[str, list[ast.stmt]] = {}
    mutations: dict[str, list[ast.AST]] = {}
    star_imports: list[tuple[str, int]] = []
    pytest_mods: set[str] = {"pytest"}
    pytest_fixture_aliases: set[str] = set()
    pytest_hookimpl_aliases: set[str] = set()
    all_funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    decorated_funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    unconditional_order: dict[str, int] = {}
    stmt_order: dict[int, int] = {}
    deleted = _deleted_names_in_block(stmts)

    for top_idx, top_stmt in enumerate(stmts):
        if _is_main_guard(top_stmt):
            continue
        # Record unconditional direct bindings at top_idx.
        if isinstance(top_stmt, ast.Import):
            for alias in top_stmt.names:
                local = alias.asname or alias.name.partition(".")[0]
                if local not in deleted:
                    unconditional_order.setdefault(local, top_idx)
        elif isinstance(top_stmt, ast.ImportFrom):
            for alias in top_stmt.names:
                if alias.name != "*":
                    local = alias.asname or alias.name
                    if local not in deleted:
                        unconditional_order.setdefault(local, top_idx)
        elif isinstance(
            top_stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if top_stmt.name not in deleted:
                unconditional_order.setdefault(top_stmt.name, top_idx)
        elif isinstance(top_stmt, ast.Assign):
            for target in top_stmt.targets:
                if not isinstance(target, (ast.Subscript, ast.Attribute)):
                    for node in ast.walk(target):
                        if (
                            isinstance(node, ast.Name)
                            and isinstance(node.ctx, ast.Store)
                            and node.id not in deleted
                        ):
                            unconditional_order.setdefault(node.id, top_idx)
        elif (
            isinstance(top_stmt, ast.AnnAssign)
            and isinstance(top_stmt.target, ast.Name)
            and top_stmt.value is not None
            and top_stmt.target.id not in deleted
        ):
            unconditional_order.setdefault(top_stmt.target.id, top_idx)

        for stmt in _iter_scope_statements([top_stmt]):
            stmt_order[id(stmt)] = top_idx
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
                    if mod.partition(".")[0] in ("pytest", "_pytest"):
                        if alias.name in PYTEST_DECORATOR_FACTORY_NAMES:
                            pytest_fixture_aliases.add(local)
                        elif alias.name == "hookimpl":
                            pytest_hookimpl_aliases.add(local)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault(stmt.name, []).append(stmt)
                all_funcs.append(stmt)
                if stmt.decorator_list:
                    decorated_funcs.append(stmt)
            elif isinstance(stmt, ast.ClassDef):
                defs.setdefault(stmt.name, []).append(stmt)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Subscript) and isinstance(
                        target.value, ast.Name
                    ):
                        mutations.setdefault(target.value.id, []).append(stmt)
                    elif not isinstance(target, (ast.Subscript, ast.Attribute)):
                        for node in ast.walk(target):
                            if isinstance(node, ast.Name) and isinstance(
                                node.ctx, ast.Store
                            ):
                                defs.setdefault(node.id, []).append(stmt)
                                dotted_val = _dotted(stmt.value)
                                if dotted_val is not None:
                                    parts = dotted_val.split(".")
                                    if (
                                        len(parts) == 2
                                        and parts[0] in pytest_mods
                                        and parts[1] in PYTEST_DECORATOR_FACTORY_NAMES
                                    ):
                                        pytest_fixture_aliases.add(node.id)
                                    elif (
                                        len(parts) == 2
                                        and parts[0] in pytest_mods
                                        and parts[1] == "hookimpl"
                                    ):
                                        pytest_hookimpl_aliases.add(node.id)
                                    elif dotted_val in pytest_fixture_aliases:
                                        pytest_fixture_aliases.add(node.id)
                                    elif dotted_val in pytest_hookimpl_aliases:
                                        pytest_hookimpl_aliases.add(node.id)
            elif isinstance(stmt, ast.AnnAssign):
                if isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    defs.setdefault(stmt.target.id, []).append(stmt)
            elif isinstance(stmt, ast.AugAssign):
                if isinstance(stmt.target, ast.Name):
                    defs.setdefault(stmt.target.id, []).append(stmt)
            elif isinstance(stmt, ast.Expr) and (
                isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and isinstance(stmt.value.func.value, ast.Name)
            ):
                mutations.setdefault(stmt.value.func.value.id, []).append(stmt)

    return _ModuleScope(
        imports=imports,
        defs=defs,
        mutations=mutations,
        star_imports=tuple(star_imports),
        pytest_module_aliases=frozenset(pytest_mods),
        pytest_fixture_aliases=frozenset(pytest_fixture_aliases),
        pytest_hookimpl_aliases=frozenset(pytest_hookimpl_aliases),
        all_funcs=tuple(all_funcs),
        decorated_funcs=tuple(decorated_funcs),
        unconditional_order=unconditional_order,
        stmt_order=stmt_order,
    )


def _collect_module_scope(tree: ast.Module) -> _ModuleScope:
    """Collect all module-scope imports, definitions, order, and functions."""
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


def _is_bare_pytest_decorator_binding(
    bindings: list[tuple[str, str, str, int]],
    defs: list[ast.stmt],
    pytest_mods: frozenset[str],
    fixture_aliases: frozenset[str],
    hookimpl_aliases: frozenset[str],
) -> bool:
    """Return whether a binding is solely a bare pytest decorator factory or helper.

    For example `from pytest import fixture as make_fixture` or
    `make_fixture = pytest.fixture` binds the decorator factory itself, not a
    FixtureFunctionDefinition registered by pytest.
    """
    if bindings:
        if not all(
            b[0] == "from"
            and b[1].partition(".")[0] in ("pytest", "_pytest")
            and b[2]
            in (
                *PYTEST_DECORATOR_FACTORY_NAMES,
                "hookimpl",
                "mark",
                "param",
            )
            for b in bindings
        ):
            return False
    for stmt in defs:
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None:
            return False
        dotted = _dotted(stmt.value)
        if dotted is None:
            return False
        parts = dotted.split(".")
        is_factory = (
            (
                len(parts) == 2
                and parts[0] in pytest_mods
                and parts[1]
                in (*PYTEST_DECORATOR_FACTORY_NAMES, "hookimpl", "mark", "param")
            )
            or dotted in fixture_aliases
            or dotted in hookimpl_aliases
        )
        if not is_factory:
            return False
    return bool(bindings or defs)


class _CommitModules:
    """Resolve and statically inspect imported modules and configs at one Git commit."""

    def __init__(self, root: Path, commit: str) -> None:
        self.root = root
        self.commit = commit
        listing = git(root, "ls-tree", "-r", "--name-only", "-z", commit)
        self.all_files = frozenset(path for path in listing.split("\0") if path)
        self.files = frozenset(path for path in self.all_files if path.endswith(".py"))
        self._host_path = ""
        self._trees: dict[str, ast.Module | None] = {}
        self._scopes: dict[str, _ModuleScope] = {}
        self._pytest_free_closure: dict[str, bool] = {}
        self._clean_marks: set[tuple[str, str]] = set()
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

    def _enclosing_inits(self, relpath: str) -> list[str]:
        """Return all tracked enclosing package __init__.py files for relpath."""
        inits: list[str] = []
        for parent in PurePosixPath(relpath).parents:
            p = parent.as_posix()
            if p == ".":
                continue
            cand = f"{p}/__init__.py"
            if cand in self.files and cand != relpath:
                inits.append(cand)
        return inits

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

    def _module_import_closure_pytest_free(self, start_mod: str) -> bool:
        """Return whether importing start_mod cannot reach pytest or dynamic loading.

        Walks start_mod, every enclosing package __init__.py, every module
        imported at import/class-definition time (recursively), and the body of
        every repo function invoked at import/class-definition time. If this
        entire closure contains zero pytest/_pytest imports, zero evaluated
        dynamic execution/importlib calls, and zero unresolved third-party
        imports, then no side effect or mutation inside the closure can ever
        construct or inject a pytest mark or ParameterSet.
        """
        if start_mod in self._pytest_free_closure:
            return self._pytest_free_closure[start_mod]
        visited_mods: set[str] = set()
        visited_funcs: set[tuple[str, str]] = set()
        mod_stack: list[str] = [start_mod]
        func_stack: list[tuple[str, str]] = []
        result = True

        def enqueue_mod(path: str) -> None:
            if path not in visited_mods:
                mod_stack.append(path)

        def check_import_stmt(cur_mod: str, stmt: ast.Import | ast.ImportFrom) -> bool:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    top = alias.name.partition(".")[0]
                    if top in ("pytest", "_pytest"):
                        return False
                    if top in DYNAMIC_MODULES:
                        continue
                    if self._is_stdlib_or_safe(alias.name, 0):
                        continue
                    targets = self.resolve_module(alias.name, cur_mod, 0)
                    if not targets:
                        return False
                    for target in targets:
                        enqueue_mod(target)
                return True
            mod = stmt.module or ""
            top = mod.partition(".")[0]
            if stmt.level == 0 and top in ("pytest", "_pytest"):
                return False
            if stmt.level == 0 and top in DYNAMIC_MODULES:
                return True
            if self._is_stdlib_or_safe(mod, stmt.level):
                return True
            targets = self.resolve_module(mod, cur_mod, stmt.level) if mod else []
            for alias in stmt.names:
                if alias.name != "*":
                    sub = f"{mod}.{alias.name}" if mod else alias.name
                    targets.extend(self.resolve_module(sub, cur_mod, stmt.level))
            if not targets:
                return False
            for target in targets:
                enqueue_mod(target)
            return True

        def check_eval_nodes(
            cur_mod: str,
            nodes: Iterable[ast.AST],
            scoped: _ModuleScope,
            dyn_locals: set[str],
        ) -> bool:
            for node in nodes:
                if isinstance(node, ast.Name):
                    if node.id in (
                        "exec",
                        "eval",
                        "compile",
                        "__import__",
                        "globals",
                        "locals",
                        "vars",
                        "setattr",
                        "delattr",
                    ):
                        return False
                    if node.id in dyn_locals:
                        return False
                elif isinstance(node, ast.Attribute):
                    if _dotted(node) == "sys.modules":
                        return False
                    if node.attr in ("__import__", "import_module"):
                        return False
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        fn = node.func.id
                        if fn in scoped.defs:
                            func_stack.append((cur_mod, fn))
                        elif fn in scoped.imports:
                            for kind, mod, orig, level in scoped.imports[fn]:
                                if kind == "from" and not self._is_stdlib_or_safe(
                                    mod, level
                                ):
                                    for t in self.resolve_module(mod, cur_mod, level):
                                        func_stack.append((t, orig))
                    elif isinstance(node.func, ast.Attribute):
                        dotted = _dotted(node.func)
                        if dotted is not None:
                            parts = tuple(dotted.split("."))
                            if parts[0] in scoped.imports:
                                for binding in scoped.imports[parts[0]]:
                                    resolved = self._resolve_dotted_binding(
                                        cur_mod, parts, binding
                                    )
                                    if resolved is not None:
                                        targets, attr = resolved
                                        for t in targets:
                                            func_stack.append((t, attr))
            return True

        while result and (mod_stack or func_stack):
            while mod_stack and result:
                cur = mod_stack.pop()
                if cur in visited_mods:
                    continue
                visited_mods.add(cur)
                for init_path in self._enclosing_inits(cur):
                    enqueue_mod(init_path)
                tree = self.parse(cur)
                scoped = self.scope(cur)
                if tree is None or scoped is None:
                    result = False
                    break
                dyn_locals: set[str] = set()
                pending_imports: list[ast.Import | ast.ImportFrom] = []
                # Fast pass: fail immediately if cur itself imports pytest/_pytest
                # before walking or parsing any transitive dependencies.
                for stmt in _iter_import_time_stmts(tree.body):
                    if isinstance(stmt, ast.Import):
                        for alias in stmt.names:
                            top = alias.name.partition(".")[0]
                            if top in ("pytest", "_pytest"):
                                result = False
                                break
                            if top in DYNAMIC_MODULES:
                                dyn_locals.add(alias.asname or top)
                        if not result:
                            break
                        pending_imports.append(stmt)
                    elif isinstance(stmt, ast.ImportFrom):
                        top = (stmt.module or "").partition(".")[0]
                        if stmt.level == 0 and top in ("pytest", "_pytest"):
                            result = False
                            break
                        if stmt.level == 0 and top in DYNAMIC_MODULES:
                            for alias in stmt.names:
                                dyn_locals.add(alias.asname or alias.name)
                        pending_imports.append(stmt)
                if not result:
                    break
                for imp_stmt in pending_imports:
                    if not check_import_stmt(cur, imp_stmt):
                        result = False
                        break
                if not result:
                    break
                if not check_eval_nodes(
                    cur, _iter_all_eval_nodes(tree.body), scoped, dyn_locals
                ):
                    result = False
                    break
            while func_stack and result:
                fmod, fname = func_stack.pop()
                fkey = (fmod, fname)
                if fkey in visited_funcs:
                    continue
                visited_funcs.add(fkey)
                fscope = self.scope(fmod)
                if fscope is None:
                    result = False
                    break
                dyn_locals_fn: set[str] = {
                    local
                    for local, bindings in fscope.imports.items()
                    if any(b[1].partition(".")[0] in DYNAMIC_MODULES for b in bindings)
                }
                for stmt in fscope.defs.get(fname, ()):
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for sub in ast.walk(stmt):
                            if isinstance(sub, (ast.Import, ast.ImportFrom)):
                                if isinstance(sub, ast.Import):
                                    for a in sub.names:
                                        if a.name.partition(".")[0] in DYNAMIC_MODULES:
                                            dyn_locals_fn.add(
                                                a.asname or a.name.partition(".")[0]
                                            )
                                elif (sub.module or "").partition(".")[
                                    0
                                ] in DYNAMIC_MODULES:
                                    for a in sub.names:
                                        dyn_locals_fn.add(a.asname or a.name)
                                if not check_import_stmt(fmod, sub):
                                    result = False
                                    break
                        if not result:
                            break
                        if not check_eval_nodes(
                            fmod, ast.walk(stmt), fscope, dyn_locals_fn
                        ):
                            result = False
                            break
        self._pytest_free_closure[start_mod] = result
        return result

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
        """Return repo modules star-imported into relpath that may export sym."""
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
        """Resolve one dotted attribute chain against one import binding."""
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
                    if val.id in scoped.imports or val.id in scoped.defs:
                        if not self.call_returns_nonfixture(
                            relpath, val.id, next_active
                        ):
                            return False
                    elif val.id in SAFE_BUILTINS:
                        continue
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
            if fn in FIXTURE_NAMES or fn in scoped.pytest_fixture_aliases:
                return False
            if fn in bound_in_expr:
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
            if fn in SAFE_BUILTINS:
                return True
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
            if isinstance(sub, ast.Name) and (
                sub.id in FIXTURE_NAMES or sub.id in scoped.pytest_fixture_aliases
            ):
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

    def _function_imports_pytest_free(self, relpath: str, node: ast.AST) -> bool:
        """Verify that any imports inside a function/node cannot reach pytest."""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Import):
                for alias in sub.names:
                    top = alias.name.partition(".")[0]
                    if top in ("pytest", "_pytest", *DYNAMIC_MODULES):
                        return False
                    if self._is_stdlib_or_safe(alias.name, 0):
                        continue
                    targets = self.resolve_module(alias.name, relpath, 0)
                    if not targets or not all(
                        self._module_import_closure_pytest_free(t) for t in targets
                    ):
                        return False
            elif isinstance(sub, ast.ImportFrom):
                mod = sub.module or ""
                top = mod.partition(".")[0]
                if sub.level == 0 and top in ("pytest", "_pytest", *DYNAMIC_MODULES):
                    return False
                if self._is_stdlib_or_safe(mod, sub.level):
                    continue
                targets = self.resolve_module(mod, relpath, sub.level) if mod else []
                for alias in sub.names:
                    if alias.name != "*":
                        sub_mod = f"{mod}.{alias.name}" if mod else alias.name
                        targets.extend(self.resolve_module(sub_mod, relpath, sub.level))
                if not targets or not all(
                    self._module_import_closure_pytest_free(t) for t in targets
                ):
                    return False
        return True

    def symbol_mark_free(
        self,
        relpath: str,
        sym: str,
        active: frozenset[tuple[str, str]],
    ) -> bool:
        """Return whether (relpath, sym) cannot produce foreign pytest marks.

        For any imported repo module (relpath != self._host_path), sound
        closed-world verification requires the module's entire import-time
        closure (including enclosing __init__.py files and import-time calls)
        to be pytest-free and dynamic-free, plus any referenced function body
        to contain no lazy pytest/dynamic imports.
        """
        key = (relpath, sym)
        if key in self._clean_marks:
            return True
        if key in active:
            return True
        next_active = active | {key}
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        in_host = relpath == self._host_path
        if not in_host:
            if not self._module_import_closure_pytest_free(relpath):
                return False
            # Also verify no lazy `import pytest` inside a callable symbol's body.
            for stmt in scoped.defs.get(sym, ()):
                if not self._function_imports_pytest_free(relpath, stmt):
                    return False
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not self._node_mark_free(
                        relpath, stmt, next_active, in_host_test=False
                    ):
                        return False
            for kind, mod, orig, level in scoped.imports.get(sym, ()):
                if kind == "from" and not self._is_stdlib_or_safe(mod, level):
                    targets = self.resolve_module(mod, relpath, level)
                    if not targets or not all(
                        self.symbol_mark_free(t, orig, next_active) for t in targets
                    ):
                        return False
            self._clean_marks.add(key)
            return True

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
                self.symbol_mark_free(t, orig, next_active) for t in targets
            ):
                return False
        for stmt in (*def_list, *mut_list):
            if not self._node_mark_free(relpath, stmt, next_active, in_host_test=True):
                return False
        for target in star_targets:
            if not self.symbol_mark_free(target, sym, next_active):
                return False
        self._clean_marks.add(key)
        return True

    def _check_chain_in_layer(
        self,
        relpath: str,
        parts: tuple[str, ...],
        layer: _ModuleScope,
        active: frozenset[tuple[str, str]],
        *,
        in_host_test: bool,
        is_module_scope: bool,
    ) -> bool | None:
        """Check dotted chain against one scope layer; None means unbound here."""
        mod_local = parts[0]
        matched = False
        if mod_local in layer.imports:
            matched = True
            for binding in layer.imports[mod_local]:
                resolved = self._resolve_dotted_binding(relpath, parts, binding)
                if resolved is None:
                    return False
                targets, attr = resolved
                if targets and not all(
                    self.symbol_mark_free(t, attr, active) for t in targets
                ):
                    return False
        if mod_local in layer.defs:
            matched = True
            if is_module_scope:
                if not self.symbol_mark_free(relpath, mod_local, active):
                    return False
            else:
                cls_key = (relpath, f"<cls:{id(layer)}>:{mod_local}")
                if cls_key not in active:
                    next_active = active | {cls_key}
                    for stmt in (
                        *layer.defs[mod_local],
                        *layer.mutations.get(mod_local, ()),
                    ):
                        if not self._node_mark_free(
                            relpath,
                            stmt,
                            next_active,
                            in_host_test=in_host_test,
                            cls_scope=layer,
                            use_idx=layer.stmt_order.get(id(stmt), 0),
                        ):
                            return False
        return True if matched else None

    def _check_name_in_layer(
        self,
        relpath: str,
        name: str,
        layer: _ModuleScope,
        active: frozenset[tuple[str, str]],
        *,
        in_host_test: bool,
        is_module_scope: bool,
    ) -> bool | None:
        """Check bare name against one scope layer; None means unbound here."""
        matched = False
        if name in layer.imports:
            matched = True
            for kind, mod, orig, level in layer.imports[name]:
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
        if name in layer.defs:
            matched = True
            if is_module_scope:
                if not self.symbol_mark_free(relpath, name, active):
                    return False
            else:
                cls_key = (relpath, f"<cls:{id(layer)}>:{name}")
                if cls_key not in active:
                    next_active = active | {cls_key}
                    for stmt in (
                        *layer.defs[name],
                        *layer.mutations.get(name, ()),
                    ):
                        if not self._node_mark_free(
                            relpath,
                            stmt,
                            next_active,
                            in_host_test=in_host_test,
                            cls_scope=layer,
                            use_idx=layer.stmt_order.get(id(stmt), 0),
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
        cls_scope: _ModuleScope | None = None,
        use_idx: int | None = None,
    ) -> bool:
        """Check that an AST node/statement cannot introduce foreign pytest marks.

        Models exact Python scope lookup: inside a class body `cls_scope`, names
        resolve in `cls_scope` first (keeping `cls_scope` active for class-local
        aliases), fall back to module globals whenever not unconditionally bound
        before `use_idx`, NEVER look up enclosing outer class scopes, and check
        `SAFE_BUILTINS` ONLY after all local/class/module/star scopes.
        """
        scoped = self.scope(relpath)
        if scoped is None:
            return False
        if not self._function_imports_pytest_free(relpath, node):
            return False
        if not in_host_test:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and sub.id in (
                    PYTEST_MARK_NAMES | DYNAMIC_NAMES
                ):
                    return False
                if isinstance(sub, ast.Attribute) and sub.attr in (
                    DYNAMIC_ATTRIBUTES | {"mark", "param"}
                ):
                    return False
        chains, names = _free_references(node)
        for parts in chains:
            mod_local = parts[0]
            if in_host_test and mod_local == "pytest":
                continue
            cls_res: bool | None = None
            need_global = True
            if cls_scope is not None:
                cls_res = self._check_chain_in_layer(
                    relpath,
                    parts,
                    cls_scope,
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=False,
                )
                if cls_res is False:
                    return False
                if (
                    cls_res is True
                    and use_idx is not None
                    and mod_local in cls_scope.unconditional_order
                    and cls_scope.unconditional_order[mod_local] < use_idx
                ):
                    need_global = False
            mod_res: bool | None = None
            if need_global:
                mod_res = self._check_chain_in_layer(
                    relpath,
                    parts,
                    scoped,
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=True,
                )
                if mod_res is False:
                    return False
            if cls_res is None and mod_res is None:
                star_targets = self._star_targets_for(relpath, mod_local, scoped)
                if star_targets is None:
                    return False
                if star_targets:
                    if not all(
                        self.symbol_mark_free(t, mod_local, active)
                        for t in star_targets
                    ):
                        return False
                elif mod_local not in SAFE_BUILTINS:
                    return False
        for name in names:
            if in_host_test and name == "pytest":
                continue
            cls_name_res: bool | None = None
            need_global_name = True
            if cls_scope is not None:
                cls_name_res = self._check_name_in_layer(
                    relpath,
                    name,
                    cls_scope,
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=False,
                )
                if cls_name_res is False:
                    return False
                if (
                    cls_name_res is True
                    and use_idx is not None
                    and name in cls_scope.unconditional_order
                    and cls_scope.unconditional_order[name] < use_idx
                ):
                    need_global_name = False
            mod_name_res: bool | None = None
            if need_global_name:
                mod_name_res = self._check_name_in_layer(
                    relpath,
                    name,
                    scoped,
                    active,
                    in_host_test=in_host_test,
                    is_module_scope=True,
                )
                if mod_name_res is False:
                    return False
            if cls_name_res is None and mod_name_res is None:
                star_targets = self._star_targets_for(relpath, name, scoped)
                if star_targets is None:
                    return False
                if star_targets:
                    if not all(
                        self.symbol_mark_free(t, name, active) for t in star_targets
                    ):
                        return False
                elif name not in SAFE_BUILTINS:
                    return False
        return True

    def _fixture_params_mark_free(
        self, relpath: str, func: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> bool:
        """Return whether one @fixture function's decorator and params are mark-free."""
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
        return True

    def _audit_conftest_binding(
        self,
        relpath: str,
        sym: str,
        exposed_name: str,
        all_requested: set[str],
        active: frozenset[tuple[str, str]],
    ) -> tuple[bool, set[str]]:
        """Audit one exposed binding in a conftest or helper re-export chain.

        Returns (is_clean, new_fixture_dependencies). Checks explicit `name=`,
        the conftest module's exposed attribute name `exposed_name` (used by
        pytest when `name=` is omitted), dynamic `name=`, `autouse=True`,
        aliased decorators, factory calls, and re-exports uniformly.
        """
        key = (relpath, sym)
        if key in active:
            return False, set()
        scoped = self.scope(relpath)
        if scoped is None:
            return False, set()
        next_active = active | {key}
        imp_list = scoped.imports.get(sym, [])
        def_list = scoped.defs.get(sym, [])
        star_targets = self._star_targets_for(relpath, sym, scoped)
        if star_targets is None:
            return False, set()
        # A bare pytest decorator factory / helper import is not a registered fixture.
        if not star_targets and _is_bare_pytest_decorator_binding(
            imp_list,
            def_list,
            scoped.pytest_module_aliases,
            scoped.pytest_fixture_aliases,
            scoped.pytest_hookimpl_aliases,
        ):
            return True, set()
        extra_deps: set[str] = set()
        for kind, mod, orig, level in imp_list:
            if kind == "module" or self._is_stdlib_or_safe(mod, level):
                continue
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                if orig in (
                    *PYTEST_DECORATOR_FACTORY_NAMES,
                    "hookimpl",
                    "mark",
                    "param",
                ):
                    continue
                return False, set()
            targets = self.resolve_module(mod, relpath, level)
            if not targets:
                return False, set()
            for target in targets:
                ok, deps = self._audit_conftest_binding(
                    target, orig, exposed_name, all_requested, next_active
                )
                if not ok:
                    return False, set()
                extra_deps |= deps
        for stmt in def_list:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_fix, lit_name = _fixture_registration(
                    stmt, scoped.pytest_module_aliases, scoped.pytest_fixture_aliases
                )
                if is_fix:
                    is_autouse = _fixture_is_autouse(
                        stmt,
                        scoped.pytest_module_aliases,
                        scoped.pytest_fixture_aliases,
                    )
                    applies = (
                        is_autouse
                        or lit_name is None
                        or lit_name in all_requested
                        or exposed_name in all_requested
                    )
                    if applies:
                        if not self._fixture_params_mark_free(relpath, stmt):
                            return False, set()
                        used = _usefixtures_names(
                            stmt.decorator_list, scoped.pytest_module_aliases
                        )
                        if used is None:
                            return False, set()
                        fn_deps = {
                            arg.arg
                            for arg in (
                                *stmt.args.posonlyargs,
                                *stmt.args.args,
                                *stmt.args.kwonlyargs,
                            )
                            if arg.arg != "request"
                        }
                        extra_deps |= fn_deps | used
                elif stmt.decorator_list:
                    if not all(
                        _is_hookimpl_decorator(
                            dec,
                            scoped.pytest_module_aliases,
                            scoped.pytest_hookimpl_aliases,
                        )
                        for dec in stmt.decorator_list
                    ):
                        if not self.is_not_fixture(relpath, stmt.name, frozenset()):
                            return False, set()
            elif isinstance(stmt, ast.ClassDef):
                continue
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                val = stmt.value
                if val is None:
                    continue
                if isinstance(val, ast.Name) and (
                    val.id in scoped.imports or val.id in scoped.defs
                ):
                    ok, deps = self._audit_conftest_binding(
                        relpath, val.id, exposed_name, all_requested, next_active
                    )
                    if not ok:
                        return False, set()
                    extra_deps |= deps
                elif (
                    isinstance(val, ast.Attribute)
                    and isinstance(val.value, ast.Name)
                    and val.value.id in scoped.imports
                ):
                    parts = _dotted(val)
                    if parts is None:
                        return False, set()
                    split = tuple(parts.split("."))
                    for binding in scoped.imports[val.value.id]:
                        if (
                            binding[0] == "module"
                            and binding[1].partition(".")[0] in ("pytest", "_pytest")
                            and len(split) == 2
                            and split[1]
                            in (
                                *PYTEST_DECORATOR_FACTORY_NAMES,
                                "hookimpl",
                                "mark",
                                "param",
                            )
                        ):
                            continue
                        resolved = self._resolve_dotted_binding(relpath, split, binding)
                        if resolved is None:
                            return False, set()
                        targets, attr = resolved
                        for target in targets:
                            ok, deps = self._audit_conftest_binding(
                                target, attr, exposed_name, all_requested, next_active
                            )
                            if not ok:
                                return False, set()
                            extra_deps |= deps
                elif not self._expr_nonfixture(
                    relpath, val, frozenset(), is_decorator=False
                ):
                    return False, set()
        for target in star_targets:
            ok, deps = self._audit_conftest_binding(
                target, sym, exposed_name, all_requested, next_active
            )
            if not ok:
                return False, set()
            extra_deps |= deps
        return True, extra_deps

    def _audit_conftest_module(
        self,
        relpath: str,
        all_requested: set[str],
        seen: frozenset[str],
        *,
        is_conftest: bool,
    ) -> tuple[bool, set[str]]:
        """Closed-world audit of one conftest.py (or star-imported helper) module."""
        if relpath in seen:
            return True, set()
        tree = self.parse(relpath)
        cscope = self.scope(relpath)
        if tree is None or cscope is None:
            return False, set()
        next_seen = seen | {relpath}
        extra_deps: set[str] = set()

        # 1. Refuse pytest_plugins and dynamic module-level escape hatches.
        if (
            "pytest_plugins" in cscope.defs
            or "pytest_plugins" in cscope.imports
            or "pytest_plugins" in cscope.mutations
            or "__getattr__" in cscope.defs
        ):
            return False, set()
        for node in _iter_all_eval_nodes(tree.body):
            if isinstance(node, ast.Name) and node.id in (
                "pytest_plugins",
                "pytestmark",
                "exec",
                "eval",
                "compile",
                "__import__",
                "globals",
                "locals",
                "vars",
                "setattr",
                "delattr",
            ):
                return False, set()
            if isinstance(node, ast.Attribute) and node.attr in (
                "pytest_plugins",
                "pytestmark",
                "add_marker",
            ):
                return False, set()

        # 2. Audit ALL hooks (decorated OR undecorated, local, imported, assigned).
        if is_conftest:
            for fn in cscope.all_funcs:
                has_hookimpl = any(
                    _is_hookimpl_decorator(
                        dec,
                        cscope.pytest_module_aliases,
                        cscope.pytest_hookimpl_aliases,
                    )
                    for dec in fn.decorator_list
                )
                if fn.name.startswith("pytest_") or has_hookimpl:
                    if fn.name not in SAFE_CONFTEST_HOOKS:
                        return False, set()
                    if not all(
                        _is_hookimpl_decorator(
                            dec,
                            cscope.pytest_module_aliases,
                            cscope.pytest_hookimpl_aliases,
                        )
                        for dec in fn.decorator_list
                    ):
                        return False, set()
                    if not _safe_conftest_hook_body(fn):
                        return False, set()
            for name in (*cscope.imports.keys(), *cscope.defs.keys()):
                if name.startswith("pytest_"):
                    defs_here = cscope.defs.get(name, ())
                    if (
                        name in cscope.imports
                        or name not in SAFE_CONFTEST_HOOKS
                        or not defs_here
                        or not all(
                            isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and _safe_conftest_hook_body(s)
                            for s in defs_here
                        )
                    ):
                        return False, set()

        # 3. Audit EVERY exposed function, from-import, and assignment in relpath.
        all_symbols = sorted(set(cscope.defs.keys()) | set(cscope.imports.keys()))
        for sym in all_symbols:
            if sym in cscope.imports and sym not in cscope.defs:
                if all(b[0] == "module" for b in cscope.imports[sym]):
                    continue
            ok, deps = self._audit_conftest_binding(
                relpath, sym, sym, all_requested, frozenset()
            )
            if not ok:
                return False, set()
            extra_deps |= deps

        # 4. Audit import-time mutations/calls in conftest.py itself so a conftest
        #    cannot mutate an imported pure `params` list with a foreign mark.
        if is_conftest:
            if not self._conftest_eval_effects_clean(relpath, tree):
                return False, set()
            if not self._sibling_pytest_modules_clean(relpath):
                return False, set()

        # 5. Audit star-imported modules recursively (hooks, plugins, and fixtures).
        for mod, level in cscope.star_imports:
            if mod.partition(".")[0] in ("pytest", "_pytest"):
                return False, set()
            if self._is_stdlib_or_safe(mod, level):
                continue
            targets = self.resolve_module(mod, relpath, level)
            if not targets:
                return False, set()
            for target in targets:
                ok, deps = self._audit_conftest_module(
                    target, all_requested, next_seen, is_conftest=is_conftest
                )
                if not ok:
                    return False, set()
                extra_deps |= deps
        return True, extra_deps

    def _audit_conftests(self, conftests: tuple[str, ...], requested: set[str]) -> bool:
        """Run fixed-point audit of all enclosing conftest.py files."""
        all_requested = set(requested)
        while True:
            discovered: set[str] = set()
            for cpath in conftests:
                ok, deps = self._audit_conftest_module(
                    cpath, all_requested, frozenset(), is_conftest=True
                )
                if not ok:
                    return False
                discovered |= deps
            if discovered <= all_requested:
                return True
            all_requested |= discovered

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
        cls_scope: _ModuleScope | None,
    ) -> tuple[bool, bool]:
        """Check @pytest.mark.parametrize and @pytest.fixture(params=) in stmts.

        Returns (is_clean, uses_nonbuiltin_param_source). Nested classes receive
        ONLY their own class scope (never an enclosing outer class scope),
        matching Python's exact scope resolution rules.
        """
        scope_for_order = cls_scope if cls_scope is not None else self.scope(path)
        has_nonbuiltin = False
        for stmt in _iter_scope_statements(stmts):
            use_idx = (
                scope_for_order.stmt_order.get(id(stmt), 0) if scope_for_order else 0
            )
            if isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    ok, nb = self._check_parametrize_in_expr(
                        path, dec, cls_scope, use_idx
                    )
                    if not ok:
                        return False, has_nonbuiltin
                    has_nonbuiltin = has_nonbuiltin or nb
                inner_scope = _collect_scope(stmt.body)
                ok, nb = self._check_parametrize_in_block(path, stmt.body, inner_scope)
                if not ok:
                    return False, has_nonbuiltin
                has_nonbuiltin = has_nonbuiltin or nb
            else:
                ok, nb = self._check_parametrize_in_expr(path, stmt, cls_scope, use_idx)
                if not ok:
                    return False, has_nonbuiltin
                has_nonbuiltin = has_nonbuiltin or nb
        return True, has_nonbuiltin

    def _check_parametrize_in_expr(
        self,
        path: str,
        node: ast.AST,
        cls_scope: _ModuleScope | None,
        use_idx: int,
    ) -> tuple[bool, bool]:
        """Check parametrize/fixture param expressions inside node."""
        has_nonbuiltin = False
        scoped = self.scope(path)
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
                chains, names = _free_references(param_expr)
                for parts in chains:
                    if parts[0] != "pytest" and (
                        (
                            cls_scope is not None
                            and (
                                parts[0] in cls_scope.imports
                                or parts[0] in cls_scope.defs
                            )
                        )
                        or (
                            scoped is not None
                            and (parts[0] in scoped.imports or parts[0] in scoped.defs)
                        )
                        or parts[0] not in SAFE_BUILTINS
                    ):
                        has_nonbuiltin = True
                for name in names:
                    if name != "pytest" and (
                        (
                            cls_scope is not None
                            and (name in cls_scope.imports or name in cls_scope.defs)
                        )
                        or (
                            scoped is not None
                            and (name in scoped.imports or name in scoped.defs)
                        )
                        or name not in SAFE_BUILTINS
                    ):
                        has_nonbuiltin = True
                if not self._node_mark_free(
                    path,
                    param_expr,
                    frozenset(),
                    in_host_test=True,
                    cls_scope=cls_scope,
                    use_idx=use_idx,
                ):
                    return False, has_nonbuiltin
        return True, has_nonbuiltin

    def _conftest_eval_effects_clean(self, relpath: str, tree: ast.Module) -> bool:
        """Audit all import-time and class-body mutations/calls in a conftest.py file."""
        for stmt in _iter_import_time_stmts(tree.body):
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for default in (
                    *stmt.args.defaults,
                    *(d for d in stmt.args.kw_defaults if d is not None),
                ):
                    if any(
                        isinstance(n, ast.Call) for n in _iter_expr_eval_nodes(default)
                    ):
                        if not self._node_mark_free(
                            relpath, default, frozenset(), in_host_test=False
                        ):
                            return False
                continue
            if isinstance(stmt, ast.ClassDef):
                for expr in (
                    *stmt.decorator_list,
                    *stmt.bases,
                    *(kw.value for kw in stmt.keywords),
                ):
                    if any(
                        isinstance(n, ast.Call) for n in _iter_expr_eval_nodes(expr)
                    ):
                        if not self._node_mark_free(
                            relpath, expr, frozenset(), in_host_test=False
                        ):
                            return False
                continue
            if isinstance(stmt, (ast.AugAssign, ast.Delete)):
                if not self._node_mark_free(
                    relpath, stmt, frozenset(), in_host_test=False
                ):
                    return False
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = (
                    stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                )
                if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in targets):
                    if not self._node_mark_free(
                        relpath, stmt, frozenset(), in_host_test=False
                    ):
                        return False
                    continue
            has_call = any(isinstance(n, ast.Call) for n in _iter_stmt_eval_nodes(stmt))
            if has_call:
                if not self._node_mark_free(
                    relpath, stmt, frozenset(), in_host_test=False
                ):
                    return False
        return True

    def _is_safe_file_loader_call(
        self, path: str, call: ast.Call, scoped: _ModuleScope
    ) -> bool:
        """Return whether call is a verified literal-path loader of a pytest-free file.

        Supports existing host tests that load standalone non-test scripts under
        `perf-modeling/` or `fpga/` via `test_perf_model._load` or
        `test_fpga_managed_flows.load_module`, while refusing any loader call
        targeting a pytest-importing or unresolved file.
        """
        if not isinstance(call.func, ast.Name) or call.keywords:
            return False
        if len(call.args) != 2 or not all(
            isinstance(a, ast.Constant) and isinstance(a.value, str) for a in call.args
        ):
            return False
        fn = call.func.id
        if fn not in scoped.imports:
            return False
        arg0 = call.args[0]
        arg1 = call.args[1]
        assert isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)
        assert isinstance(arg1, ast.Constant) and isinstance(arg1.value, str)
        for kind, mod, orig, level in scoped.imports[fn]:
            if kind != "from" or self._is_stdlib_or_safe(mod, level):
                return False
            targets = self.resolve_module(mod, path, level)
            if not targets:
                return False
            for target in targets:
                if not self.call_returns_nonfixture(target, orig, frozenset()):
                    return False
                # Match the two known repo file-location loader conventions and
                # verify the literal loaded script itself is pytest-free.
                if target == "tests/test_perf_model.py" and orig == "_load":
                    loaded = f"perf-modeling/{arg0.value}"
                elif (
                    target == "tests/test_fpga_managed_flows.py"
                    and orig == "load_module"
                ):
                    loaded = arg1.value
                else:
                    return False
                if (
                    loaded not in self.files
                    or not self._module_import_closure_pytest_free(loaded)
                ):
                    return False
        return True

    def _host_eval_effects_clean(
        self,
        path: str,
        stmts: list[ast.stmt],
        cls_scope: _ModuleScope | None,
    ) -> bool:
        """Audit every import-time and class-body mutation/call inside the host file."""
        mod_scope = self.scope(path)
        if mod_scope is None:
            return False
        scope_for_order = cls_scope if cls_scope is not None else mod_scope
        for stmt in _iter_scope_statements(stmts):
            use_idx = scope_for_order.stmt_order.get(id(stmt), 0)
            if isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    if any(isinstance(n, ast.Call) for n in _iter_expr_eval_nodes(dec)):
                        if not self._node_mark_free(
                            path,
                            dec,
                            frozenset(),
                            in_host_test=True,
                            cls_scope=cls_scope,
                            use_idx=use_idx,
                        ):
                            return False
                inner_scope = _collect_scope(stmt.body)
                if not self._host_eval_effects_clean(path, stmt.body, inner_scope):
                    return False
                continue
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Audit all decorator arguments (e.g. skipif(add_cases(CASES)))
                # and default arguments evaluated at function definition time.
                for expr in (
                    *stmt.decorator_list,
                    *stmt.args.defaults,
                    *(d for d in stmt.args.kw_defaults if d is not None),
                ):
                    if any(
                        isinstance(n, ast.Call) for n in _iter_expr_eval_nodes(expr)
                    ):
                        if not self._node_mark_free(
                            path,
                            expr,
                            frozenset(),
                            in_host_test=True,
                            cls_scope=cls_scope,
                            use_idx=use_idx,
                        ):
                            return False
                continue
            if isinstance(stmt, (ast.AugAssign, ast.Delete)):
                if not self._node_mark_free(
                    path,
                    stmt,
                    frozenset(),
                    in_host_test=True,
                    cls_scope=cls_scope,
                    use_idx=use_idx,
                ):
                    return False
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                if (
                    stmt.value is not None
                    and isinstance(stmt.value, ast.Call)
                    and self._is_safe_file_loader_call(path, stmt.value, mod_scope)
                ):
                    continue
                targets = (
                    stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                )
                if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in targets):
                    if not self._node_mark_free(
                        path,
                        stmt,
                        frozenset(),
                        in_host_test=True,
                        cls_scope=cls_scope,
                        use_idx=use_idx,
                    ):
                        return False
                    continue
                if stmt.value is not None and any(
                    isinstance(n, ast.Call)
                    and not (
                        (d := _dotted(n.func)) is not None and d.startswith("pytest.")
                    )
                    for n in _iter_expr_eval_nodes(stmt.value)
                ):
                    if not self._node_mark_free(
                        path,
                        stmt.value,
                        frozenset(),
                        in_host_test=True,
                        cls_scope=cls_scope,
                        use_idx=use_idx,
                    ):
                        return False
                continue
            # All other statements (Expr, If.test, While.test, For.iter, With.items,
            # Match.subject/guard, Assert, Raise): check any non-pytest evaluated call
            # with its full enclosing expression so comprehension targets stay bound.
            eval_exprs: list[ast.AST] = []
            if isinstance(stmt, ast.Expr):
                eval_exprs.append(stmt.value)
            elif isinstance(stmt, (ast.If, ast.While)):
                eval_exprs.append(stmt.test)
            elif isinstance(stmt, ast.For):
                eval_exprs.append(stmt.iter)
            elif isinstance(stmt, ast.With):
                eval_exprs.extend(item.context_expr for item in stmt.items)
            elif isinstance(stmt, ast.Match):
                eval_exprs.append(stmt.subject)
                eval_exprs.extend(
                    case.guard for case in stmt.cases if case.guard is not None
                )
            elif isinstance(stmt, ast.Assert):
                eval_exprs.append(stmt.test)
                if stmt.msg is not None:
                    eval_exprs.append(stmt.msg)
            elif isinstance(stmt, ast.Raise):
                if stmt.exc is not None:
                    eval_exprs.append(stmt.exc)
                if stmt.cause is not None:
                    eval_exprs.append(stmt.cause)
            for eval_expr in eval_exprs:
                if any(
                    isinstance(n, ast.Call)
                    and not (
                        (d := _dotted(n.func)) is not None and d.startswith("pytest.")
                    )
                    for n in _iter_expr_eval_nodes(eval_expr)
                ):
                    if not self._node_mark_free(
                        path,
                        eval_expr,
                        frozenset(),
                        in_host_test=True,
                        cls_scope=cls_scope,
                        use_idx=use_idx,
                    ):
                        return False
        return True

    def _sibling_pytest_modules_clean(self, path: str) -> bool:
        """Verify sibling pytest-importing modules imported by host cannot mutate shared data."""
        seen: set[str] = {path}
        stack: list[str] = []
        tree = self.parse(path)
        if tree is None:
            return False

        def enqueue_imports(cur_mod: str, cur_tree: ast.Module) -> None:
            for init_path in self._enclosing_inits(cur_mod):
                if init_path not in seen:
                    stack.append(init_path)
            for stmt in _iter_import_time_stmts(cur_tree.body):
                if isinstance(stmt, ast.Import):
                    for a in stmt.names:
                        top = a.name.partition(".")[0]
                        if top in ("pytest", "_pytest") or self._is_stdlib_or_safe(
                            a.name, 0
                        ):
                            continue
                        for t in self.resolve_module(a.name, cur_mod, 0):
                            if t not in seen:
                                stack.append(t)
                elif isinstance(stmt, ast.ImportFrom):
                    mod = stmt.module or ""
                    top = mod.partition(".")[0]
                    if (
                        stmt.level == 0 and top in ("pytest", "_pytest")
                    ) or self._is_stdlib_or_safe(mod, stmt.level):
                        continue
                    targets = (
                        self.resolve_module(mod, cur_mod, stmt.level) if mod else []
                    )
                    for a in stmt.names:
                        if a.name != "*":
                            sub = f"{mod}.{a.name}" if mod else a.name
                            targets.extend(
                                self.resolve_module(sub, cur_mod, stmt.level)
                            )
                    for t in targets:
                        if t not in seen:
                            stack.append(t)

        enqueue_imports(path, tree)
        while stack:
            mod_path = stack.pop()
            if mod_path in seen:
                continue
            seen.add(mod_path)
            mtree = self.parse(mod_path)
            mscope = self.scope(mod_path)
            if mtree is None or mscope is None:
                return False
            enqueue_imports(mod_path, mtree)
            if self._module_import_closure_pytest_free(mod_path):
                continue
            # This module (or a transitive dependency) touches pytest/dynamic code.
            # Ensure its import-time code cannot mutate any imported binding/module.
            imported_only = set(mscope.imports.keys()) - set(mscope.defs.keys())
            for stmt in _iter_import_time_stmts(mtree.body):
                if isinstance(
                    stmt,
                    (
                        ast.Import,
                        ast.ImportFrom,
                        ast.FunctionDef,
                        ast.AsyncFunctionDef,
                        ast.ClassDef,
                    ),
                ):
                    continue
                if isinstance(stmt, (ast.AugAssign, ast.Delete)):
                    tgt_names = {
                        n.id
                        for n in ast.walk(
                            stmt.target if isinstance(stmt, ast.AugAssign) else stmt
                        )
                        if isinstance(n, ast.Name)
                    }
                    if tgt_names & imported_only:
                        return False
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    )
                    for tgt in targets:
                        if isinstance(tgt, (ast.Attribute, ast.Subscript)):
                            root_names = {
                                n.id for n in ast.walk(tgt) if isinstance(n, ast.Name)
                            }
                            if root_names & imported_only:
                                return False
                for node in _iter_stmt_eval_nodes(stmt):
                    if isinstance(node, ast.Call):
                        # Allow sys.path.<method>(...) and fresh pytest.param /
                        # pytest.mark.* constructors (cannot mutate imported lists).
                        dotted = _dotted(node.func)
                        if dotted is not None:
                            if dotted.startswith("sys.path."):
                                continue
                            dparts = dotted.split(".")
                            if dparts[0] in mscope.pytest_module_aliases and (
                                dparts[1:] == ["param"]
                                or (len(dparts) >= 3 and dparts[1] == "mark")
                            ):
                                continue
                        # Refuse mutating method call on an imported binding.
                        if (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr in _MUTATING_METHODS
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id in imported_only
                        ):
                            return False
                        # Refuse calling a non-pytest-free repo function at import time
                        # with an imported argument (e.g. add_cases(plain_values.CASES)).
                        arg_names = {
                            n.id
                            for arg in (
                                *node.args,
                                *(kw.value for kw in node.keywords),
                            )
                            for n in ast.walk(arg)
                            if isinstance(n, ast.Name)
                        }
                        if arg_names & imported_only:
                            if isinstance(node.func, ast.Name):
                                fn = node.func.id
                                if fn in mscope.imports:
                                    for _, mod, _, level in mscope.imports[fn]:
                                        if not self._is_stdlib_or_safe(mod, level):
                                            mod_targets = self.resolve_module(
                                                mod, mod_path, level
                                            )
                                            if not mod_targets or not all(
                                                self._module_import_closure_pytest_free(
                                                    t
                                                )
                                                for t in mod_targets
                                            ):
                                                return False
                            elif dotted is not None:
                                parts = tuple(dotted.split("."))
                                if parts[0] in mscope.imports:
                                    for binding in mscope.imports[parts[0]]:
                                        resolved = self._resolve_dotted_binding(
                                            mod_path, parts, binding
                                        )
                                        if resolved is None:
                                            return False
                                        mod_targets, _ = resolved
                                        if mod_targets and not all(
                                            self._module_import_closure_pytest_free(t)
                                            for t in mod_targets
                                        ):
                                            return False
        return True

    def host_imports_clean(self, path: str, tree: ast.Module) -> bool:
        """Verify configs, conftests, imported fixtures, scopes, and effects at commit."""
        self._host_path = path
        self._trees[path] = tree
        scoped = self.scope(path)
        if scoped is None:
            return False
        # 0. Audit tracked pytest configuration files along ancestor directories.
        if not _pytest_config_clean(self.root, self.commit, path, self.all_files):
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
        #    must resolve cleanly under exact Python scope rules without foreign marks.
        param_ok, _ = self._check_parametrize_in_block(path, tree.body, None)
        if not param_ok:
            return False
        # 4. Unconditionally audit all import-time and class-body effects in the
        #    host file AND sibling pytest-importing modules (also preventing a
        #    host test without local parametrize from mutating a conftest params list).
        if not self._host_eval_effects_clean(path, tree.body, None):
            return False
        if not self._sibling_pytest_modules_clean(path):
            return False
        # 5. Audit all enclosing conftest.py files (plugins, hooks, autouse & requested
        #    fixtures, including explicit/dynamic name= and transitive dependencies).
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
        if conftests and not self._audit_conftests(conftests, requested):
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
