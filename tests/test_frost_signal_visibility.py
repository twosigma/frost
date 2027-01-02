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

"""Verify selective VPI visibility, bench path coverage, retirement trace gating, and thread caps."""

from __future__ import annotations

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import fnmatch
import functools
import importlib.util
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from subprocess_workers import bounded_subprocess_workers
from ci_required import AXIL_CHECKER_VIOLATIONS
from slang_frontend import expand_filelist

ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
VISIBILITY_FILE = ROOT / "hw" / "sim" / "frost_cocotb_visibility.vlt"
REORDER_BUFFER_SV = (
    ROOT
    / "hw"
    / "rtl"
    / "cpu_and_mem"
    / "cpu"
    / "tomasulo"
    / "reorder_buffer"
    / "reorder_buffer.sv"
)
RULE_RE = re.compile(
    r'^(public_flat_rw|public_flat_rd)\s+-module\s+"([^"]+)"\s+-var\s+"([^"]+)"$'
)
MOD_RE = re.compile(r"\b(module|interface)\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)")
END_RE = re.compile(r"\bend(module|interface)\b")
PACKAGE_RE = re.compile(
    r"\bpackage\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)\s*;(.*?)\bendpackage\b",
    re.S,
)
SUBPROGRAM_RE = re.compile(r"\b(function|task|class)\b.*?\bend\1\b", re.S)
CONDITIONAL_RE = re.compile(r"`(ifdef|ifndef|elsif|else|endif)\b")
CONSTANT_RE = re.compile(r"\b(?:localparam|parameter)\b(?!\s+type\b)([^;]*)")
BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}")
DOTTED_PATH_RE = re.compile(
    r"^[A-Za-z_]\w*(?:\[\d+\])?(?:\.[A-Za-z_]\w*(?:\[\d+\])?)+$"
)
ANY_SIGNAL_PATH_RE = re.compile(
    r"^[A-Za-z_]\w*(?:\[\d+\])?(?:\.[A-Za-z_]\w*(?:\[\d+\])?)*$"
)
MAX_LOG_READ_BYTES = 1024 * 1024
RTL_PATH_HELPERS = frozenset(
    {
        "_get_signal",
        "_lookup_signal",
        "_first_signal",
        "_signal",
        "_packed_struct",
        "_struct_field",
    }
)
DYNAMIC_PATH_HELPERS = RTL_PATH_HELPERS | {"getattr", "hasattr"}

SV_KEYWORDS = frozenset(
    """
    always always_comb always_ff always_latch assign begin end if else for foreach
    while case casez casex endcase generate endgenerate genvar localparam parameter
    input output inout wire reg logic bit int integer function endfunction task
    endtask module endmodule return typedef struct union enum packed signed unsigned
    initial final assert assume cover property sequence default posedge negedge or
    and not import export package endpackage var automatic static const string real
    realtime time unique priority void modport interface endinterface do break
    continue forever repeat disable fork join join_any join_none wait
    """.split()
)

COCOTB_HANDLE_ATTRS = frozenset(
    {
        "append",
        "value",
        "_name",
        "_path",
        "_handle",
        "_log",
        "_type",
        "_def_name",
        "_def_file",
        "setimmediatevalue",
        "_discover_all",
        "_sub_handles",
        "_get",
        "_id",
        "_keys",
        "_items",
        "_values",
        "is_resolvable",
        "integer",
        "signed_integer",
        "binstr",
    }
)

NON_SIGNAL_EXTENSIONS = frozenset(
    {
        "S",
        "bin",
        "cfg",
        "elf",
        "fst",
        "gdb",
        "gz",
        "json",
        "jsonl",
        "log",
        "mem",
        "py",
        "sv",
        "txt",
        "v",
    }
)

FROST_PLATFORMS = ("platform_top", "frost_rvfi_platform")
SHARED_ALT_TOPS = ("cpu_tb", "soc_top")


def _strip_sv_comments_and_strings(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', text)


def _skip_balanced_parens(text: str, start: int) -> int:
    depth = 0
    idx = start
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx + 1
        idx += 1
    return length


@functools.cache
def _rtl_sources() -> tuple[str, ...]:
    """Read every RTL source without its comments and string contents."""
    return tuple(
        _strip_sv_comments_and_strings(
            path.read_text(encoding="utf-8", errors="replace")
        )
        for subdir in ("hw", "asic", "verif")
        for ext in ("*.sv", "*.v", "*.svh")
        for path in (ROOT / subdir).rglob(ext)
    )


@functools.cache
def build_rtl_hierarchy() -> dict[str, dict[str, object]]:
    """Parse RTL modules, child instances, generate scopes, and declared identifiers."""
    modules: dict[str, dict[str, object]] = {}
    for cleaned in _rtl_sources():
        pos = 0
        while True:
            match = MOD_RE.search(cleaned, pos)
            if match is None:
                break
            mod_name = match.group(2)
            end_match = END_RE.search(cleaned, match.end())
            body_end = end_match.start() if end_match else len(cleaned)
            body = cleaned[match.end() : body_end]
            pos = end_match.end() if end_match else len(cleaned)
            entry = modules.setdefault(
                mod_name,
                {"inst": {}, "gen": set(), "idents": set(), "bodies": []},
            )
            entry["bodies"].append(body)  # type: ignore[attr-defined]

    known_modules = set(modules)
    decl_ident_re = re.compile(r"(?<![.:])\b([A-Za-z_]\w*)\b(?!\s*::)")
    for entry in modules.values():
        inst_map: dict[str, set[str]] = entry["inst"]  # type: ignore[assignment]
        gen_set: set[str] = entry["gen"]  # type: ignore[assignment]
        ident_set: set[str] = entry["idents"]  # type: ignore[assignment]
        for body in entry["bodies"]:  # type: ignore[attr-defined]
            for ident in decl_ident_re.findall(body):
                if ident not in SV_KEYWORDS and ident not in known_modules:
                    ident_set.add(ident)
            for gen_m in re.finditer(r"\bbegin\s*:\s*([A-Za-z_]\w*)", body):
                gen_set.add(gen_m.group(1))
            for gen_m in re.finditer(r"\b([A-Za-z_]\w*)\s*:\s*(?:if|for|case)\b", body):
                gen_set.add(gen_m.group(1))
            for tok in re.finditer(r"\b([A-Za-z_]\w*)\b", body):
                mod_type = tok.group(1)
                if mod_type not in known_modules or mod_type in SV_KEYWORDS:
                    continue
                idx = tok.end()
                while idx < len(body) and body[idx].isspace():
                    idx += 1
                if idx < len(body) and body[idx] == "#":
                    idx += 1
                    while idx < len(body) and body[idx].isspace():
                        idx += 1
                    if idx < len(body) and body[idx] == "(":
                        idx = _skip_balanced_parens(body, idx)
                    else:
                        continue
                    while idx < len(body) and body[idx].isspace():
                        idx += 1
                inst_m = re.match(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)*\(", body[idx:])
                if inst_m:
                    inst_name = inst_m.group(1)
                    if inst_name not in SV_KEYWORDS:
                        inst_map.setdefault(inst_name, set()).add(mod_type)
        ident_set.difference_update(inst_map)
        ident_set.difference_update(gen_set)
        del entry["bodies"]
    return modules


def _declared_constants(text: str) -> set[str]:
    """Return the names declared by localparam and parameter statements."""
    names: set[str] = set()
    for statement in CONSTANT_RE.findall(text):
        flat = statement
        while (shorter := BRACKETS_RE.sub(" ", flat)) != flat:
            flat = shorter
        for declaration in flat.split(","):
            if match := re.search(r"([A-Za-z_]\w*)\s*=(?!=)", declaration):
                names.add(match[1])
    return names


def _package_constants(body: str) -> set[str]:
    """Return the constants that a package declares in every configuration.

    A constant inside a preprocessor conditional counts only if an `else
    exists and every branch declares it.
    """
    text, *rest = CONDITIONAL_RE.split(SUBPROGRAM_RE.sub(" ", body))
    names = [_declared_constants(text)]
    branches: list[list[set[str]]] = []
    for directive, text in zip(rest[::2], rest[1::2], strict=True):
        if directive in ("ifdef", "ifndef"):
            # Until an `else follows, one branch declares nothing.
            branches.append([set()])
        else:
            branches[-1].append(names.pop())
            if directive == "else":
                branches[-1].pop(0)
        if directive == "endif":
            names[-1] |= set.intersection(*branches.pop())
        else:
            names.append(set())
        names[-1] |= _declared_constants(text)
    return names[0]


@functools.cache
def build_rtl_packages() -> dict[str, set[str]]:
    """Map each RTL package to the constants it declares in every configuration.

    Packages have no instances, so they stay out of the module hierarchy that
    resolves DUT paths.
    """
    packages: dict[str, set[str]] = {}
    for source in _rtl_sources():
        for name, body in PACKAGE_RE.findall(source):
            constants = _package_constants(body)
            packages[name] = packages.get(name, constants) & constants
    return packages


@functools.cache
def _scalar_replica_names() -> tuple[str, ...]:
    """Load SCALAR_REPLICA_BITS names from generate_imem_predecode_init.py."""
    script_path = ROOT / "sw" / "common" / "generate_imem_predecode_init.py"
    spec = importlib.util.spec_from_file_location("imem_predecode_init", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(name for name, _ in module.SCALAR_REPLICA_BITS)


# Only these monitors run exclusively on capability builds. Helpers shared
# with ordinary programs must still resolve with the unconditional rules.
RVY_MONITORS = {
    ROOT / "verif/cocotb_tests/cache/tag_controller_watch.py",
    ROOT / "verif/cocotb_tests/mmu/cap_device_watch.py",
}
VisibilityRule = tuple[str, str, str, int]


def parse_vlt_blocks(
    vlt_text: str,
) -> tuple[list[VisibilityRule], list[VisibilityRule]]:
    """Read the common rules followed by a single guarded RVY extension."""
    lines = vlt_text.splitlines()
    common: list[VisibilityRule] = []
    extra: list[VisibilityRule] = []
    config_seen = guarded = closed = False
    for line_no, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("//"):
            assert not stripped[2:].lstrip().lower().startswith("verilator"), (
                f"line {line_no} starts a comment with 'verilator', which "
                "Verilator parses as an inline pragma"
            )
            continue
        if stripped == "`verilator_config":
            assert not config_seen, f"repeated configuration on line {line_no}"
            config_seen = True
            continue
        assert config_seen, f"rule before `verilator_config on line {line_no}"
        directive = stripped.partition("//")[0].split()
        if directive == ["`ifdef", "FROST_RVY"]:
            assert not guarded and not closed, f"unexpected guard on line {line_no}"
            guarded = True
            continue
        if directive == ["`endif"]:
            assert guarded, f"unexpected endif on line {line_no}"
            guarded = False
            closed = True
            continue
        assert not closed, f"rule after RVY block on line {line_no}"
        match = RULE_RE.match(stripped)
        assert match is not None, f"malformed rule on line {line_no}: {raw}"
        rule = (match.group(1), match.group(2), match.group(3), line_no)
        (extra if guarded else common).append(rule)
    assert config_seen
    assert not guarded, "unterminated RVY guard"
    return common, extra


def parse_vlt_rules(vlt_text: str) -> list[VisibilityRule]:
    """Read just the rules in a build without RVY."""
    return parse_vlt_blocks(vlt_text)[0]


def check_dead_rules(
    modules: dict[str, dict[str, object]],
    packages: dict[str, set[str]],
    rules: list[tuple[str, str, str, int]],
) -> list[str]:
    """Return rules whose -module or -var pattern matches no RTL declaration."""
    declared: dict[str, set[str]] = {
        name: entry["idents"]  # type: ignore[misc]
        for name, entry in modules.items()
    }
    for name, constants in packages.items():
        declared[name] = declared.get(name, set()) | constants
    dead: list[str] = []
    for directive, mod_pat, var_pat, line_no in rules:
        if not any(
            fnmatch.fnmatchcase(var, var_pat)
            for scope, names in declared.items()
            if fnmatch.fnmatchcase(scope, mod_pat)
            for var in names
        ):
            dead.append(
                f'line {line_no}: {directive} -module "{mod_pat}" -var "{var_pat}"'
            )
    return dead


def _frost_toplevel_condition(node: ast.AST) -> bool | None:
    """Evaluate a direct comparison against the active simulation top."""
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and len(node.comparators) == 1
        and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
    ):
        right = node.comparators[0]
        if (
            ast.unparse(node.left)
            in (
                "os.environ.get('COCOTB_TOPLEVEL')",
                "os.environ['COCOTB_TOPLEVEL']",
                "os.getenv('COCOTB_TOPLEVEL')",
            )
            and isinstance(right, ast.Constant)
            and isinstance(right.value, str)
        ):
            matches = right.value == "frost"
            return matches if isinstance(node.ops[0], ast.Eq) else not matches
    return None


def _frost_bench_tree(path: Path) -> ast.Module:
    """Resolve module-level top selection before following imports and DUT paths."""
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def active_statements(statements: list[ast.stmt]) -> list[ast.stmt]:
        active: list[ast.stmt] = []
        for stmt in statements:
            if isinstance(stmt, ast.If):
                selected = _frost_toplevel_condition(stmt.test)
                if selected is not None:
                    active.extend(
                        active_statements(stmt.body if selected else stmt.orelse)
                    )
                    continue
            active.append(stmt)
        return active

    tree.body = active_statements(tree.body)
    return tree


@functools.cache
def _discover_frost_benches_and_helpers() -> tuple[
    tuple[Path, ...], tuple[tuple[Path, tuple[str, ...]], ...]
]:
    """Find every TOPLEVEL=frost bench and any helpers imported from non-frost tests."""
    tests_dir = str(ROOT / "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_run_cocotb import TEST_REGISTRY

    frost_mods: set[str] = set()
    non_frost_mods: set[str] = set()
    for config in TEST_REGISTRY.values():
        if config.hdl_toplevel_module == "frost":
            frost_mods.add(config.python_test_module)
        else:
            non_frost_mods.add(config.python_test_module)
    frost_mods.add("cocotb_tests.test_random_start_smoke")

    visited: set[str] = set()
    shared_helpers: dict[str, set[str]] = {}
    queue = list(frost_mods)
    while queue:
        mod_name = queue.pop()
        if (
            mod_name in visited
            or (mod_name in non_frost_mods and mod_name not in frost_mods)
            or mod_name in ("cocotb_tests.hang_probe", "config")
            or mod_name.endswith("_interface")
        ):
            continue
        py_path = ROOT / "verif" / (mod_name.replace(".", "/") + ".py")
        if not py_path.is_file():
            continue
        visited.add(mod_name)
        tree = _frost_bench_tree(py_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                target_py = ROOT / "verif" / (node.module.replace(".", "/") + ".py")
                if target_py.is_file():
                    if node.module in non_frost_mods and node.module not in frost_mods:
                        shared_helpers.setdefault(node.module, set()).update(
                            alias.name for alias in node.names if alias.name != "*"
                        )
                    else:
                        queue.append(node.module)
                for alias in node.names:
                    sub = f"{node.module}.{alias.name}"
                    if (ROOT / "verif" / (sub.replace(".", "/") + ".py")).is_file():
                        queue.append(sub)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if (
                        ROOT / "verif" / (alias.name.replace(".", "/") + ".py")
                    ).is_file():
                        queue.append(alias.name)
    full_files = tuple(
        sorted(ROOT / "verif" / (m.replace(".", "/") + ".py") for m in visited)
    )
    helper_files = tuple(
        sorted(
            (ROOT / "verif" / (m.replace(".", "/") + ".py"), tuple(sorted(names)))
            for m, names in shared_helpers.items()
            if m not in visited and names
        )
    )
    return full_files, helper_files


@functools.cache
def discover_frost_bench_files() -> tuple[Path, ...]:
    """Find every Python bench and helper imported by TOPLEVEL=frost tests."""
    return _discover_frost_benches_and_helpers()[0]


@functools.cache
def discover_frost_shared_helpers() -> tuple[tuple[Path, tuple[str, ...]], ...]:
    """Find helper functions imported by frost benches from non-frost test modules."""
    return _discover_frost_benches_and_helpers()[1]


@functools.cache
def _imported_modules_in_frost_sources() -> frozenset[str]:
    """Return every module imported across all discovered frost benches and helpers."""
    imported: set[str] = set()
    sources = set(discover_frost_bench_files()) | {
        path for path, _ in discover_frost_shared_helpers()
    }
    for path in sources:
        for node in ast.walk(_frost_bench_tree(path)):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    return frozenset(imported)


def forced_full_visibility_files() -> set[Path]:
    """Find direct benches whose every registry configuration forces full VPI.

    Imported helpers still need selective rules, even when a full-visibility
    bench also uses them. Their callers may select another model configuration.
    """
    from test_run_cocotb import TEST_REGISTRY

    configurations: dict[str, list[bool]] = {}
    for config in TEST_REGISTRY.values():
        if config.hdl_toplevel_module == "frost":
            configurations.setdefault(config.python_test_module, []).append(
                dict(config.extra_env).get("FROST_FULL_VISIBILITY") == "1"
            )
    candidates = {name for name, values in configurations.items() if all(values)}
    candidates.difference_update(_imported_modules_in_frost_sources())
    return {ROOT / "verif" / (name.replace(".", "/") + ".py") for name in candidates}


def resolve_rtl_path(
    modules: dict[str, dict[str, object]], path: str, top: str = "frost"
) -> list[tuple[str, str]]:
    """Resolve a dotted HDL path from `top`; return (module_name, leaf_or_SCOPE) pairs."""
    parts = [re.sub(r"\[[^\]]*\]$", "", p) for p in path.split(".") if p]
    if not parts:
        return []
    states: list[str] = [top]
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        next_states: list[str] = []
        leaves: list[tuple[str, str]] = []
        for mod in states:
            ent = modules.get(mod)
            if ent is None:
                continue
            inst_map: dict[str, set[str]] = ent["inst"]  # type: ignore[assignment]
            gen_set: set[str] = ent["gen"]  # type: ignore[assignment]
            ident_set: set[str] = ent["idents"]  # type: ignore[assignment]
            if mod == "frost" and part == "cpu_and_memory_subsystem":
                if is_last:
                    leaves.append((mod, "<SCOPE>"))
                else:
                    next_states.extend(FROST_PLATFORMS)
                continue
            if part in inst_map:
                if is_last:
                    leaves.append((mod, "<SCOPE>"))
                else:
                    next_states.extend(sorted(inst_map[part]))
            elif part in gen_set:
                if is_last:
                    leaves.append((mod, "<SCOPE>"))
                else:
                    next_states.append(mod)
            elif is_last and part in ident_set:
                leaves.append((mod, part))
        if is_last:
            return leaves
        states = list(dict.fromkeys(next_states))
        if not states:
            return []
    return []


def _is_modeled_memory(
    function: ast.FunctionDef | ast.AsyncFunctionDef, parameter: ast.arg
) -> bool:
    """Recognize a dictionary parameter when it uses dictionary attributes."""
    annotation = parameter.annotation
    memory_type = (
        annotation.value if isinstance(annotation, ast.Subscript) else annotation
    )
    if not isinstance(memory_type, ast.Name) or memory_type.id != "dict":
        return False

    nodes = tuple(ast.walk(function))
    aliases = {parameter.arg}
    assignments = [
        (target.id, node.value.id)
        for node in nodes
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and isinstance(node.value, ast.Name)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    ]
    for _ in assignments:
        added = {
            target for target, source in assignments if source in aliases
        } - aliases
        if not added:
            break
        aliases.update(added)

    def refers_to_memory(expression: ast.AST) -> bool:
        while isinstance(expression, (ast.Attribute, ast.Subscript)):
            expression = expression.value
        return isinstance(expression, ast.Name) and expression.id in aliases

    dict_attributes = frozenset(dir({}))
    for node in nodes:
        if isinstance(node, ast.Attribute) and refers_to_memory(node.value):
            if not isinstance(node.value, ast.Name) or node.attr not in dict_attributes:
                return False
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in DYNAMIC_PATH_HELPERS
            and len(node.args) >= 2
            and refers_to_memory(node.args[0])
        ):
            key = node.args[1]
            if (
                node.func.id not in ("getattr", "hasattr")
                or not isinstance(node.args[0], ast.Name)
                or not isinstance(key, ast.Constant)
                or not isinstance(key.value, str)
                or key.value not in dict_attributes
            ):
                return False
    return True


@functools.cache
def extract_bench_dut_paths(
    py_path: Path,
    only_functions: tuple[str, ...] | None = None,
) -> tuple[tuple[tuple[int, str, bool], ...], tuple[str, ...]]:
    """Extract (line, path, written) accesses and unresolvable f-string fields."""
    tree = _frost_bench_tree(py_path)
    found: list[tuple[int, str, bool]] = []
    unresolved: set[str] = set()
    hierarchy = build_rtl_hierarchy()
    dut_roots = {"cpu_and_memory_subsystem"}
    for top in ("frost", *FROST_PLATFORMS, *SHARED_ALT_TOPS):
        dut_roots.update(hierarchy[top]["inst"])  # type: ignore[arg-type]
        dut_roots.update(hierarchy[top]["gen"])  # type: ignore[arg-type]

    module_bool_consts: dict[str, bool] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            val_bool = _frost_toplevel_condition(stmt.value)
            if val_bool is not None:
                module_bool_consts[stmt.targets[0].id] = val_bool

    def _eval_bool_const(node: ast.AST) -> bool | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.Name) and node.id in module_bool_consts:
            return module_bool_consts[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            inner = _eval_bool_const(node.operand)
            return None if inner is None else not inner
        return _frost_toplevel_condition(node)

    def _is_skipped_on_frost(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for dec in fn.decorator_list:
            if isinstance(dec, ast.Call) and ast.unparse(dec.func) == "cocotb.test":
                for kw in dec.keywords:
                    if kw.arg == "skip" and _eval_bool_const(kw.value) is True:
                        return True
        return False

    # When auditing a shared non-frost test module, restrict to imported helpers
    # and the local helpers/classes they reference.
    if only_functions is not None:
        top_defs = {
            stmt.name: stmt
            for stmt in tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        keep_names: set[str] = set()
        fn_queue = [name for name in only_functions if name in top_defs]
        while fn_queue:
            cur = fn_queue.pop()
            if cur in keep_names:
                continue
            keep_names.add(cur)
            for node in ast.walk(top_defs[cur]):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in top_defs
                    and node.func.id not in keep_names
                ):
                    fn_queue.append(node.func.id)
        active_body = [
            stmt
            for stmt in tree.body
            if not isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            or stmt.name in keep_names
        ]
        tree = ast.Module(body=active_body, type_ignores=[])
    else:
        active_body = [
            stmt
            for stmt in tree.body
            if not (
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _is_skipped_on_frost(stmt)
            )
        ]
        tree = ast.Module(body=active_body, type_ignores=[])

    module_str_consts: dict[str, set[str]] = {
        "parity": {"even", "odd"},
        "port": {"0", "1"},
        "ep": {"0"},
        "pc_tap": {"dbg_rob_commit_reg_pc", "dbg_rob_commit_2_reg_pc"},
    }
    # Load imported string-tuple constants from local verif/ modules
    # (e.g. `from testrig.wfi import COUNTERS as WFI_COUNTERS`).
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module:
            mod_py = ROOT / "verif" / (stmt.module.replace(".", "/") + ".py")
            if not mod_py.is_file():
                continue
            mod_tree = _frost_bench_tree(mod_py)
            wanted = {
                alias.name: (alias.asname or alias.name)
                for alias in stmt.names
                if alias.name != "*"
            }
            for mod_stmt in mod_tree.body:
                if (
                    isinstance(mod_stmt, ast.Assign)
                    and len(mod_stmt.targets) == 1
                    and isinstance(mod_stmt.targets[0], ast.Name)
                    and mod_stmt.targets[0].id in wanted
                    and isinstance(mod_stmt.value, (ast.Tuple, ast.List))
                ):
                    vals = {
                        elt.value
                        for elt in mod_stmt.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
                    if vals:
                        module_str_consts.setdefault(
                            wanted[mod_stmt.targets[0].id], set()
                        ).update(vals)
        elif (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, (ast.Tuple, ast.List))
        ):
            vals = {
                elt.value
                for elt in stmt.value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            if vals:
                module_str_consts.setdefault(stmt.targets[0].id, set()).update(vals)
    class_signal_lists: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if (
                    isinstance(item, ast.Assign)
                    and len(item.targets) == 1
                    and isinstance(item.targets[0], ast.Name)
                    and item.targets[0].id == "SIGNALS"
                    and isinstance(item.value, (ast.Tuple, ast.List))
                ):
                    vals = {
                        elt.value
                        for elt in item.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
                    if vals:
                        class_signal_lists[node.name] = vals

    def constant_strings(node: ast.AST, env: dict[str, set[str]]) -> set[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.Name):
            return set(env.get(node.id, set()))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = constant_strings(node.left, env)
            right = constant_strings(node.right, env)
            if left and right:
                return {a + b for a in left for b in right}
            return set()
        if isinstance(node, ast.IfExp):
            return constant_strings(node.body, env) | constant_strings(node.orelse, env)
        if isinstance(node, ast.JoinedStr):
            prefixes = {""}
            for value in node.values:
                part = constant_strings(
                    value.value if isinstance(value, ast.FormattedValue) else value,
                    env,
                )
                if not part:
                    return set()
                prefixes = {p + suffix for p in prefixes for suffix in part}
            return prefixes
        return set()

    def _direct_nodes(
        stmts: list[ast.stmt],
    ) -> tuple[list[ast.Assign], list[ast.JoinedStr]]:
        """Collect Assign and JoinedStr nodes directly in `stmts` (skip nested defs)."""
        assigns: list[ast.Assign] = []
        jnodes: list[ast.JoinedStr] = []

        def _walk(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                assigns.append(node)
            elif isinstance(node, ast.JoinedStr):
                jnodes.append(node)
            for child in ast.iter_child_nodes(node):
                _walk(child)

        for stmt in stmts:
            _walk(stmt)
        return assigns, jnodes

    def _propagate_str_assigns(
        assigns: list[ast.Assign], env: dict[str, set[str]]
    ) -> None:
        for _ in range(len(assigns) + 1):
            changed_constants = False
            for assignment in assigns:
                target, value = assignment.targets[0], assignment.value
                bindings = (
                    list(zip(target.elts, value.elts))
                    if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple)
                    else [(target, value)]
                )
                for target, value in bindings:
                    if isinstance(target, ast.Name):
                        values = constant_strings(value, env)
                        if not values:
                            continue
                        known = env.setdefault(target.id, set())
                        if not values.issubset(known):
                            known.update(values)
                            changed_constants = True
            if not changed_constants:
                break

    mod_assigns, _ = _direct_nodes(tree.body)
    _propagate_str_assigns(mod_assigns, module_str_consts)

    # Scope local string constants per function/method to avoid cross-function
    # collisions (e.g. two functions binding different `base` prefixes).
    fstr_vars: dict[int, dict[str, set[str]]] = {}
    scope_str_consts: dict[int, dict[str, set[str]]] = {}

    def _build_str_scopes(
        stmts: list[ast.stmt],
        parent_env: dict[str, set[str]],
        cls_name: str = "",
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                cls_env = {k: set(v) for k, v in parent_env.items()}
                if stmt.name in class_signal_lists:
                    cls_env["name"] = set(class_signal_lists[stmt.name])
                cls_assigns, cls_jnodes = _direct_nodes(stmt.body)
                _propagate_str_assigns(cls_assigns, cls_env)
                for jn in cls_jnodes:
                    fstr_vars[id(jn)] = {k: set(v) for k, v in cls_env.items() if v}
                _build_str_scopes(stmt.body, cls_env, stmt.name)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_env = {k: set(v) for k, v in parent_env.items()}
                for call in ast.walk(tree):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == stmt.name
                    ):
                        call_bindings = [
                            (arg.arg, value)
                            for arg, value in zip(
                                [*stmt.args.posonlyargs, *stmt.args.args], call.args
                            )
                        ]
                        call_bindings.extend(
                            (kw.arg, kw.value)
                            for kw in call.keywords
                            if kw.arg is not None
                        )
                        for arg_name, arg_val in call_bindings:
                            vals = constant_strings(arg_val, parent_env)
                            if vals:
                                fn_env.setdefault(arg_name, set()).update(vals)
                fn_assigns, fn_jnodes = _direct_nodes(stmt.body)
                _propagate_str_assigns(fn_assigns, fn_env)
                scope_str_consts[id(stmt)] = fn_env
                for jn in fn_jnodes:
                    fstr_vars[id(jn)] = {k: set(v) for k, v in fn_env.items() if v}
                _build_str_scopes(stmt.body, fn_env, cls_name)

    _build_str_scopes(tree.body, module_str_consts)

    def expand_fstr(
        jnode: ast.JoinedStr,
        extra_vars: dict[str, set[str]] | None = None,
        *,
        required: bool = False,
    ) -> list[str]:
        variables = {
            **module_str_consts,
            **fstr_vars.get(id(jnode), {}),
            **(extra_vars or {}),
        }
        prefixes = [""]
        unknown: set[str] = set()
        for idx, val in enumerate(jnode.values):
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                prefixes = [p + val.value for p in prefixes]
            elif isinstance(val, ast.FormattedValue) and isinstance(
                val.value, ast.Name
            ):
                var_name = val.value.id
                if val.conversion != -1 or val.format_spec is not None:
                    unknown.update(
                        field.id
                        for field in ast.walk(val)
                        if isinstance(field, ast.Name)
                    )
                cands: set[str] | None = None
                if var_name in variables:
                    cands = variables[var_name]
                elif var_name == "name":
                    next_val = (
                        jnode.values[idx + 1] if idx + 1 < len(jnode.values) else None
                    )
                    next_const = (
                        next_val.value
                        if isinstance(next_val, ast.Constant)
                        and isinstance(next_val.value, str)
                        else ""
                    )
                    prev_val = jnode.values[idx - 1] if idx > 0 else None
                    prev_const = (
                        prev_val.value
                        if isinstance(prev_val, ast.Constant)
                        and isinstance(prev_val.value, str)
                        else ""
                    )
                    if next_const == "_bank":
                        cands = set(_scalar_replica_names())
                    elif prev_const == "_":
                        cands = {"cold", "frontend_hot", "sideband", "compressed"}
                if not cands:
                    unknown.add(var_name)
                    cands = {"0" if prefixes[0].endswith("[") else "unresolved"}
                prefixes = [p + c for p in prefixes for c in sorted(cands)]
            else:
                unknown.add(ast.unparse(val))
                prefixes = [p + "unresolved" for p in prefixes]
        if unknown:
            if required or (
                any(
                    is_candidate(p, False) and p.split(".", 1)[0] in dut_roots
                    for p in prefixes
                )
            ):
                unresolved.update(
                    f"{jnode.lineno}: unresolvable f-string variable {var!r}"
                    for var in unknown
                )
            return []
        return prefixes

    fstr_child_constants: set[int] = {
        id(val)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for val in node.values
        if isinstance(val, ast.Constant)
    }

    non_dut_roots = {
        "cocotb_tests",
        "utils",
        "encoders",
        "testrig",
        "cpu_inst",
        "_log",
    }

    def is_candidate(raw_path: str, allow_single_segment: bool) -> bool:
        regex = ANY_SIGNAL_PATH_RE if allow_single_segment else DOTTED_PATH_RE
        if not regex.match(raw_path):
            return False
        parts = raw_path.split(".")
        first = parts[0].split("[", 1)[0]
        if first in non_dut_roots or first.startswith("_"):
            return False
        if len(parts) == 2 and parts[1] in NON_SIGNAL_EXTENSIONS:
            return False
        return True

    def add_candidate(lineno: int, raw_path: str, allow_single_segment: bool) -> None:
        if is_candidate(raw_path, allow_single_segment):
            found.append((lineno, raw_path, False))

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in fstr_child_constants
        ):
            add_candidate(node.lineno, node.value, allow_single_segment=False)
        elif isinstance(node, ast.JoinedStr):
            for expanded in expand_fstr(node):
                add_candidate(node.lineno, expanded, allow_single_segment=False)

    # Also capture single-segment or f-string paths passed to probing helpers,
    # including class-scoped SIGNALS tuples (e.g. WfiRecoveryWatch).
    for cls_node in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        cls_extra = (
            {"name": class_signal_lists[cls_node.name]}
            if cls_node.name in class_signal_lists
            else None
        )
        if cls_extra:
            for jnode in [
                n for n in ast.walk(cls_node) if isinstance(n, ast.JoinedStr)
            ]:
                for expanded in expand_fstr(jnode, extra_vars=cls_extra):
                    add_candidate(jnode.lineno, expanded, allow_single_segment=True)

    for call_node in [n for n in ast.walk(tree) if isinstance(n, ast.Call)]:
        if (
            isinstance(call_node.func, ast.Name)
            and call_node.func.id in RTL_PATH_HELPERS
        ):
            if len(call_node.args) >= 2:
                arg = call_node.args[1]
                arg_nodes = (
                    arg.elts if isinstance(arg, (ast.List, ast.Tuple)) else [arg]
                )
                for call_arg in arg_nodes:
                    if isinstance(call_arg, ast.Constant) and isinstance(
                        call_arg.value, str
                    ):
                        add_candidate(
                            call_arg.lineno, call_arg.value, allow_single_segment=True
                        )
                    elif isinstance(call_arg, ast.JoinedStr):
                        for expanded in expand_fstr(call_arg, required=True):
                            add_candidate(
                                call_arg.lineno, expanded, allow_single_segment=True
                            )

    scopes = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    classes = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    class_inits: dict[str, ast.FunctionDef] = {}
    for cls_name, cls_node in classes.items():
        for item in cls_node.body:
            if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                class_inits[cls_name] = item
    scope_classes = {
        id(fn): cls.name
        for cls in ast.walk(tree)
        if isinstance(cls, ast.ClassDef)
        for fn in ast.walk(cls)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    nested_scopes = {
        id(child)
        for fn in scopes
        for child in ast.walk(fn)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        and child is not fn
    }
    functions = {n.name: n for n in scopes if id(n) not in scope_classes}
    class_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        f"{scope_classes[id(n)]}.{n.name}": n for n in scopes if id(n) in scope_classes
    }
    nested_functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        n.name: n for n in scopes if id(n) in nested_scopes
    }
    local_calls = {
        call.func.id
        for fn in scopes
        for call in ast.walk(fn)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id != fn.name
    }
    parameters: dict[str, dict[str, set[str]]] = {name: {} for name in functions}
    for cls_name in class_inits:
        parameters[f"{cls_name}.__init__"] = {}
    returns: dict[str, set[str]] = {}
    members: dict[str, dict[str, set[str]]] = {}
    changed = False
    active_str_consts: dict[str, set[str]] = module_str_consts
    active_cls = ""
    inline_stack: set[int] = set()

    def _resolves_anywhere(path: str) -> bool:
        if resolve_rtl_path(hierarchy, path):
            return True
        if any(resolve_rtl_path(hierarchy, path, alt) for alt in SHARED_ALT_TOPS):
            return True
        if not path.startswith("cpu_and_memory_subsystem") and resolve_rtl_path(
            hierarchy, f"cpu_and_memory_subsystem.{path}"
        ):
            return True
        if path.startswith("cpu_and_memory_subsystem.") and not path.startswith(
            "cpu_and_memory_subsystem.soc."
        ):
            rest = path.removeprefix("cpu_and_memory_subsystem.")
            if resolve_rtl_path(hierarchy, f"cpu_and_memory_subsystem.soc.{rest}"):
                return True
        return False

    def merge_paths(dest: dict[str, set[str]], key: str, paths: set[str]) -> None:
        nonlocal changed
        if not paths.issubset(dest.get(key, set())):
            dest.setdefault(key, set()).update(paths)
            changed = True

    def _string_compare_cond(
        node: ast.AST, aliases: dict[str, set[str]]
    ) -> bool | None:
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and len(node.comparators) == 1
            and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
        ):
            left = string_values(node.left, aliases)
            right = string_values(node.comparators[0], aliases)
            if len(left) == 1 and len(right) == 1:
                eq = left[0] == right[0]
                return eq if isinstance(node.ops[0], ast.Eq) else not eq
        return None

    def string_values(
        node: ast.AST, aliases: dict[str, set[str]], *, required: bool = False
    ) -> list[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = string_values(node.left, aliases, required=required)
            right = string_values(node.right, aliases, required=required)
            if left and right:
                return sorted({a + b for a in left for b in right})
            return []
        if isinstance(node, ast.IfExp):
            cond = _string_compare_cond(node.test, aliases)
            if cond is True:
                return string_values(node.body, aliases, required=required)
            if cond is False:
                return string_values(node.orelse, aliases, required=required)
            return sorted(
                set(string_values(node.body, aliases, required=required))
                | set(string_values(node.orelse, aliases, required=required))
            )
        if isinstance(node, ast.JoinedStr):
            return expand_fstr(
                node,
                {
                    k.removeprefix("__STR__:"): v
                    for k, v in aliases.items()
                    if k.startswith("__STR__:")
                },
                required=required,
            )
        if isinstance(node, (ast.Tuple, ast.List)):
            return [
                s
                for elt in node.elts
                for s in string_values(elt, aliases, required=required)
            ]
        if isinstance(node, ast.Name):
            return sorted(
                aliases.get(f"__STR__:{node.id}", active_str_consts.get(node.id, set()))
            )
        return []

    def expr_prefixes(node: ast.AST, aliases: dict[str, set[str]]) -> set[str]:
        if isinstance(node, ast.Name):
            return set(aliases.get(node.id, set()))
        if isinstance(node, ast.Subscript):
            return expr_prefixes(node.value, aliases)
        if isinstance(node, ast.Attribute):
            key = ast.unparse(node)
            if key in aliases:
                return set(aliases[key])
            if isinstance(node.value, ast.Name):
                inst_classes = aliases.get(f"__CLS__:{node.value.id}", set())
                if inst_classes:
                    out_cls: set[str] = set()
                    for cls_name in inst_classes:
                        out_cls |= members.get(cls_name, {}).get(
                            f"self.{node.attr}", set()
                        )
                    if out_cls:
                        return out_cls
            bases = expr_prefixes(node.value, aliases)
            if node.attr in COCOTB_HANDLE_ATTRS or node.attr.startswith("_"):
                return set()
            return {f"{b}.{node.attr}".lstrip(".") for b in bases}
        if isinstance(node, (ast.List, ast.Tuple)):
            return {p for elt in node.elts for p in expr_prefixes(elt, aliases)}
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            comp_aliases = {k: set(v) for k, v in aliases.items()}
            for gen in node.generators:
                if isinstance(gen.target, ast.Name):
                    comp_aliases[gen.target.id] = expr_prefixes(gen.iter, comp_aliases)
                    if isinstance(gen.iter, (ast.Tuple, ast.List)):
                        str_elts = {
                            e.value
                            for e in gen.iter.elts
                            if isinstance(e, ast.Constant) and isinstance(e.value, str)
                        }
                        if str_elts:
                            comp_aliases[f"__STR__:{gen.target.id}"] = str_elts
            return expr_prefixes(node.elt, comp_aliases)
        if isinstance(node, ast.IfExp):
            cond = frost_condition(node.test, aliases)
            if cond is None:
                cond = _string_compare_cond(node.test, aliases)
            if cond is True:
                return expr_prefixes(node.body, aliases)
            if cond is False:
                return expr_prefixes(node.orelse, aliases)
            return expr_prefixes(node.body, aliases) | expr_prefixes(
                node.orelse, aliases
            )
        if isinstance(node, ast.Call):
            fn = ast.unparse(node.func)
            if fn == "_program_soc" and node.args:
                return {
                    "cpu_and_memory_subsystem.soc",
                    "cpu_and_memory_subsystem",
                }
            if fn == "_nic_engine" and node.args:
                bases = expr_prefixes(node.args[0], aliases)
                resolved = {b for b in bases if _resolves_anywhere(b)} | {
                    f"{b}.u_engine"
                    for b in bases
                    if _resolves_anywhere(f"{b}.u_engine")
                }
                return resolved or bases
            if fn in ("tuple", "list", "enumerate") and node.args:
                return expr_prefixes(node.args[0], aliases)
            if (
                fn
                in (
                    "getattr",
                    "_get_signal",
                    "_lookup_signal",
                    "_first_signal",
                    "_signal",
                )
                and len(node.args) >= 2
            ):
                bases = expr_prefixes(node.args[0], aliases)
                attrs = (
                    string_values(node.args[1], aliases, required=True) if bases else []
                )
                has_default = fn == "getattr" and len(node.args) >= 3
                out: set[str] = set()
                for b in bases:
                    for a in attrs:
                        if not a or a.startswith("_"):
                            continue
                        cand = f"{b}.{a}".lstrip(".")
                        if has_default and b and _resolves_anywhere(b):
                            if not _resolves_anywhere(cand):
                                continue
                        out.add(cand)
                if has_default:
                    out |= expr_prefixes(node.args[2], aliases)
                return out
            if fn in functions:
                return set(returns.get(fn, set()))
        return set()

    def frost_condition(node: ast.AST, aliases: dict[str, set[str]]) -> bool | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.Name):
            values = aliases.get(f"__BOOL__:{node.id}", set())
            if len(values) == 1:
                return next(iter(values)) == "1"
            if node.id in module_bool_consts:
                return module_bool_consts[node.id]
            return None
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            value = frost_condition(node.operand, aliases)
            return None if value is None else not value
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "hasattr"
            and len(node.args) == 2
            and expr_prefixes(node.args[0], aliases) == {""}
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            return bool(resolve_rtl_path(hierarchy, node.args[1].value))
        return _frost_toplevel_condition(node)

    def visit_expr(expr: ast.AST, aliases: dict[str, set[str]]) -> None:
        if isinstance(expr, ast.IfExp):
            visit_expr(expr.test, aliases)
            cond = frost_condition(expr.test, aliases)
            if cond is None:
                cond = _string_compare_cond(expr.test, aliases)
            if cond is True:
                visit_expr(expr.body, aliases)
            elif cond is False:
                visit_expr(expr.orelse, aliases)
            else:
                visit_expr(expr.body, aliases)
                visit_expr(expr.orelse, aliases)
            return

        if isinstance(
            expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_aliases = {k: set(v) for k, v in aliases.items()}
            for gen in expr.generators:
                visit_expr(gen.iter, comp_aliases)
                if isinstance(gen.target, ast.Name):
                    prefs = {
                        p
                        for p in expr_prefixes(gen.iter, comp_aliases)
                        if not p.startswith("__SELF__")
                    }
                    if prefs:
                        comp_aliases[gen.target.id] = prefs
                    str_elts = set(string_values(gen.iter, comp_aliases))
                    if str_elts:
                        comp_aliases[f"__STR__:{gen.target.id}"] = str_elts
                for gen_if in gen.ifs:
                    visit_expr(gen_if, comp_aliases)
            if isinstance(expr, ast.DictComp):
                visit_expr(expr.key, comp_aliases)
                visit_expr(expr.value, comp_aliases)
            else:
                visit_expr(expr.elt, comp_aliases)
            return

        if isinstance(expr, ast.Attribute):
            is_value = expr.attr == "value"
            paths = expr_prefixes(expr.value if is_value else expr, aliases)
            found.extend(
                (expr.lineno, p, is_value and isinstance(expr.ctx, ast.Store))
                for p in paths
                if p and not p.startswith("__SELF__")
            )
        elif (
            isinstance(expr, ast.Call)
            and ast.unparse(expr.func) in DYNAMIC_PATH_HELPERS
            and len(expr.args) >= 2
        ):
            call_fn = ast.unparse(expr.func)
            bases = expr_prefixes(expr.args[0], aliases)
            if call_fn == "hasattr" and frost_condition(expr, aliases) is False:
                return
            has_default = call_fn == "getattr" and len(expr.args) >= 3
            attrs = string_values(expr.args[1], aliases, required=True) if bases else []
            for b in bases:
                if not b.startswith("__SELF__"):
                    for attr_name in attrs:
                        if (
                            attr_name
                            and attr_name not in COCOTB_HANDLE_ATTRS
                            and not attr_name.startswith("_")
                        ):
                            cand = f"{b}.{attr_name}".lstrip(".")
                            if has_default and b and _resolves_anywhere(b):
                                if not _resolves_anywhere(cand):
                                    continue
                            found.append((expr.lineno, cand, False))

        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and expr.func.attr in (
                "set",
                "setimmediatevalue",
            ):
                found.extend(
                    (expr.lineno, p, True)
                    for p in expr_prefixes(expr.func.value, aliases)
                    if p and not p.startswith("__SELF__")
                )

            def _bind_call(
                target_key: str,
                target_fn: ast.FunctionDef | ast.AsyncFunctionDef,
                *,
                drop_self: bool = False,
            ) -> None:
                all_args = [*target_fn.args.posonlyargs, *target_fn.args.args]
                if drop_self and all_args and all_args[0].arg in ("self", "cls"):
                    all_args = all_args[1:]
                bindings = list(zip((a.arg for a in all_args), expr.args))
                bindings.extend(
                    (kw.arg, kw.value) for kw in expr.keywords if kw.arg is not None
                )
                for name, value in bindings:
                    merge_paths(
                        parameters[target_key], name, expr_prefixes(value, aliases)
                    )

            def _inline_single_return(
                target_fn: ast.FunctionDef | ast.AsyncFunctionDef,
                *,
                drop_self: bool = False,
                inherit_aliases: bool = False,
            ) -> bool:
                if id(target_fn) in inline_stack:
                    return False
                body_stmts = [
                    s
                    for s in target_fn.body
                    if not (
                        isinstance(s, ast.Expr)
                        and isinstance(s.value, ast.Constant)
                        and isinstance(s.value.value, str)
                    )
                ]
                if len(body_stmts) != 1 or not isinstance(body_stmts[0], ast.Return):
                    return False
                if body_stmts[0].value is None:
                    return False
                all_args = [*target_fn.args.posonlyargs, *target_fn.args.args]
                if drop_self and all_args and all_args[0].arg in ("self", "cls"):
                    all_args = all_args[1:]
                bindings = list(zip((a.arg for a in all_args), expr.args))
                bindings.extend(
                    (kw.arg, kw.value) for kw in expr.keywords if kw.arg is not None
                )
                call_aliases = (
                    {k: set(v) for k, v in aliases.items()} if inherit_aliases else {}
                )
                for name, value in bindings:
                    prefs = {
                        p
                        for p in expr_prefixes(value, aliases)
                        if not p.startswith("__SELF__")
                    }
                    if prefs:
                        call_aliases[name] = prefs
                    else:
                        call_aliases.pop(name, None)
                    str_vals = set(string_values(value, aliases))
                    if str_vals:
                        call_aliases[f"__STR__:{name}"] = str_vals
                    else:
                        call_aliases.pop(f"__STR__:{name}", None)
                inline_stack.add(id(target_fn))
                try:
                    visit_expr(body_stmts[0].value, call_aliases)
                finally:
                    inline_stack.discard(id(target_fn))
                return True

            fn = ast.unparse(expr.func)
            if fn in functions:
                _bind_call(fn, functions[fn])
            elif fn in nested_functions:
                _inline_single_return(nested_functions[fn], inherit_aliases=True)
            elif fn in class_inits:
                _bind_call(f"{fn}.__init__", class_inits[fn], drop_self=True)
            elif (
                isinstance(expr.func, ast.Attribute)
                and isinstance(expr.func.value, ast.Name)
                and expr.func.value.id == "self"
                and active_cls
                and f"{active_cls}.{expr.func.attr}" in class_methods
            ):
                _inline_single_return(
                    class_methods[f"{active_cls}.{expr.func.attr}"], drop_self=True
                )

        for child in ast.iter_child_nodes(expr):
            if (
                isinstance(expr, ast.Call)
                and child is expr.func
                and isinstance(child, ast.Attribute)
                and child.attr in ("set", "setimmediatevalue", "read")
            ):
                child = child.value
            visit_expr(child, aliases)

    def _bind_target(
        tgt: ast.AST, value: ast.AST, aliases: dict[str, set[str]]
    ) -> None:
        if (
            isinstance(tgt, ast.Tuple)
            and isinstance(value, ast.Tuple)
            and len(tgt.elts) == len(value.elts)
        ):
            for sub_tgt, sub_val in zip(tgt.elts, value.elts):
                _bind_target(sub_tgt, sub_val, aliases)
            return
        visit_expr(tgt, aliases)
        key = ast.unparse(tgt)
        condition = frost_condition(value, aliases)
        if isinstance(tgt, ast.Name) and condition is not None:
            aliases[f"__BOOL__:{key}"] = {str(int(condition))}
        if (
            isinstance(tgt, ast.Name)
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in classes
        ):
            aliases[f"__CLS__:{key}"] = {value.func.id}
        if not isinstance(tgt, ast.Name) and not (
            isinstance(tgt, ast.Attribute)
            and isinstance(tgt.value, ast.Name)
            and tgt.value.id == "self"
            and tgt.attr != "value"
        ):
            return
        prefs = {
            p for p in expr_prefixes(value, aliases) if not p.startswith("__SELF__")
        }
        if prefs:
            aliases[key] = prefs
        else:
            aliases.pop(key, None)
            if isinstance(tgt, ast.Name):
                str_vals = string_values(value, aliases)
                if str_vals:
                    aliases[f"__STR__:{key}"] = set(str_vals)

    def visit_stmts(stmts: list[ast.stmt], aliases: dict[str, set[str]]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for key, paths in aliases.items():
                    merge_paths(parameters.setdefault(stmt.name, {}), key, paths)
                continue
            if isinstance(stmt, ast.ClassDef):
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if stmt.value is None:
                    continue
                visit_expr(stmt.value, aliases)
                targets = (
                    stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                )
                for tgt in targets:
                    _bind_target(tgt, stmt.value, aliases)
                continue
            if isinstance(stmt, ast.Return):
                if stmt.value is not None:
                    visit_expr(stmt.value, aliases)
                    aliases.setdefault("__RETURN__", set()).update(
                        expr_prefixes(stmt.value, aliases)
                    )
                return True
            if isinstance(stmt, ast.Raise):
                for child in ast.iter_child_nodes(stmt):
                    visit_expr(child, aliases)
                return True
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and stmt.value.func.attr == "append"
                and isinstance(stmt.value.func.value, ast.Name)
                and stmt.value.args
            ):
                visit_expr(stmt.value, aliases)
                prefs = {
                    p
                    for p in expr_prefixes(stmt.value.args[0], aliases)
                    if not p.startswith("__SELF__")
                }
                if prefs:
                    aliases.setdefault(stmt.value.func.value.id, set()).update(prefs)
                continue
            if isinstance(stmt, ast.If):
                condition = frost_condition(stmt.test, aliases)
                if condition is not None:
                    visit_expr(stmt.test, aliases)
                    if visit_stmts(stmt.body if condition else stmt.orelse, aliases):
                        return True
                    continue
                visit_expr(stmt.test, aliases)
                body_aliases = {k: set(v) for k, v in aliases.items()}
                else_aliases = {k: set(v) for k, v in aliases.items()}
                body_exits = visit_stmts(stmt.body, body_aliases)
                else_exits = visit_stmts(stmt.orelse, else_aliases)
                if body_exits and else_exits:
                    return True
                for k in set(body_aliases) | set(else_aliases):
                    aliases[k] = body_aliases.get(k, set()) | else_aliases.get(k, set())
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                visit_expr(stmt.iter, aliases)
                iter_node = stmt.iter
                if (
                    isinstance(stmt.target, ast.Name)
                    and isinstance(iter_node, (ast.Tuple, ast.List))
                    and iter_node.elts
                    and all(
                        isinstance(e, ast.Constant) and isinstance(e.value, str)
                        for e in iter_node.elts
                    )
                ):
                    for str_elt in iter_node.elts:
                        assert isinstance(str_elt, ast.Constant)
                        assert isinstance(str_elt.value, str)
                        loop_aliases = {k: set(v) for k, v in aliases.items()}
                        loop_aliases[f"__STR__:{stmt.target.id}"] = {str_elt.value}
                        visit_stmts(stmt.body, loop_aliases)
                        visit_stmts(stmt.orelse, loop_aliases)
                        for k, v in loop_aliases.items():
                            if not k.startswith("__STR__:"):
                                aliases.setdefault(k, set()).update(v)
                    continue
                loop_aliases = {k: set(v) for k, v in aliases.items()}
                if (
                    isinstance(iter_node, ast.Call)
                    and isinstance(iter_node.func, ast.Name)
                    and iter_node.func.id == "enumerate"
                    and iter_node.args
                    and isinstance(stmt.target, ast.Tuple)
                    and len(stmt.target.elts) == 2
                    and isinstance(stmt.target.elts[1], ast.Name)
                ):
                    prefs = expr_prefixes(iter_node.args[0], loop_aliases)
                    if prefs:
                        loop_aliases[stmt.target.elts[1].id] = prefs
                elif isinstance(stmt.target, ast.Name):
                    prefs = {
                        p
                        for p in expr_prefixes(iter_node, loop_aliases)
                        if not p.startswith("__SELF__")
                    }
                    if prefs:
                        loop_aliases[stmt.target.id] = prefs
                visit_stmts(stmt.body, loop_aliases)
                visit_stmts(stmt.orelse, loop_aliases)
                for k, v in loop_aliases.items():
                    if not k.startswith("__STR__:"):
                        aliases.setdefault(k, set()).update(v)
                continue
            if isinstance(stmt, ast.While):
                visit_expr(stmt.test, aliases)
                visit_stmts(stmt.body, aliases)
                visit_stmts(stmt.orelse, aliases)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    visit_expr(item.context_expr, aliases)
                visit_stmts(stmt.body, aliases)
                continue
            if isinstance(stmt, ast.Try):
                visit_stmts(stmt.body, aliases)
                for handler in stmt.handlers:
                    visit_stmts(handler.body, aliases)
                visit_stmts(stmt.orelse, aliases)
                visit_stmts(stmt.finalbody, aliases)
                continue
            for child in ast.iter_child_nodes(stmt):
                visit_expr(child, aliases)
        return False

    # Propagate handle arguments, helper returns, and class members to writes.
    for _ in range(len(scopes) + 2):
        changed = False
        for fn_node in scopes:
            active_str_consts = scope_str_consts.get(id(fn_node), module_str_consts)
            cls = scope_classes.get(id(fn_node), "")
            active_cls = cls
            entry = id(fn_node) not in nested_scopes and (
                bool(cls)
                or fn_node.name not in local_calls
                or any(
                    isinstance(dec, ast.Call) and ast.unparse(dec.func) == "cocotb.test"
                    for dec in fn_node.decorator_list
                )
            )
            aliases: dict[str, set[str]] = (
                {"dut": {""}, "self.dut": {""}} if entry else {}
            )
            aliases.update({k: set(v) for k, v in members.get(cls, {}).items()})
            param_key = (
                fn_node.name
                if id(fn_node) in nested_scopes
                else (f"{cls}.{fn_node.name}" if cls else fn_node.name)
            )
            aliases.update(
                {k: set(v) for k, v in parameters.get(param_key, {}).items()}
            )
            arg_names = [a.arg for a in fn_node.args.args]
            if "soc" in arg_names and "dut" not in arg_names:
                aliases.setdefault("soc", {"cpu_and_memory_subsystem.soc"})
            if "memory" in arg_names and "dut" not in arg_names:
                parameter = fn_node.args.args[arg_names.index("memory")]
                if not _is_modeled_memory(fn_node, parameter):
                    aliases.setdefault(
                        "memory", {"cpu_and_memory_subsystem.soc.instruction_memory"}
                    )
            if "bank" in arg_names and "dut" not in arg_names:
                aliases.setdefault(
                    "bank",
                    {"cpu_and_memory_subsystem.soc.instruction_memory.u_even_cold"},
                )
            if "bridge" in arg_names:
                aliases.setdefault(
                    "bridge",
                    {"cpu_and_memory_subsystem.soc.gen_cached_tier.dma_bridge"},
                )
            # FullLineWatch and BusFault pass the cluster home to HomeOrder
            # across module boundaries, including on builds without RVY.
            if cls == "HomeOrder" and "home" in arg_names:
                aliases.setdefault(
                    "home",
                    {
                        "cpu_and_memory_subsystem.cpu.cluster_memory.gen_coherent_tier.home"
                    },
                )
            if "ingress" in arg_names:
                aliases.setdefault(
                    "ingress",
                    {
                        "cpu_and_memory_subsystem.cpu.cluster_memory"
                        ".gen_coherent_tier.gen_dma_ingress.ingress"
                    },
                )
            visit_stmts(fn_node.body, aliases)
            merge_paths(returns, fn_node.name, aliases.get("__RETURN__", set()))
            if cls:
                for key, paths in aliases.items():
                    if key.startswith("self."):
                        merge_paths(members.setdefault(cls, {}), key, paths)
        if not changed:
            break
    else:
        unresolved.add("1: handle alias analysis did not converge")

    earliest: dict[tuple[str, bool], int] = {}
    for lineno, p, written in found:
        access_key = (p, written)
        if access_key not in earliest or lineno < earliest[access_key]:
            earliest[access_key] = lineno
    return tuple(sorted((ln, p, wr) for (p, wr), ln in earliest.items())), tuple(
        sorted(unresolved)
    )


_RESOLVED_BENCH_CACHE: dict[
    tuple[int, tuple[tuple[Path, int, int, tuple[str, ...] | None], ...]],
    tuple[
        tuple[str, ...],
        tuple[tuple[Path, Path, int, str, bool, tuple[tuple[str, str], ...]], ...],
    ],
] = {}


def _resolve_bench_targets(
    modules: dict[str, dict[str, object]],
    targets: list[tuple[Path, tuple[str, ...] | None]],
) -> tuple[
    tuple[str, ...],
    tuple[tuple[Path, Path, int, str, bool, tuple[tuple[str, str], ...]], ...],
]:
    """Extract and resolve all DUT paths in targets independently of .vlt rules."""
    use_cache = modules is build_rtl_hierarchy()
    cache_key: (
        tuple[int, tuple[tuple[Path, int, int, tuple[str, ...] | None], ...]] | None
    ) = None
    if use_cache:
        sig = []
        for bf, only_functions in targets:
            stat = bf.stat()
            sig.append((bf, stat.st_mtime_ns, stat.st_size, only_functions))
        cache_key = (id(modules), tuple(sig))
        cached = _RESOLVED_BENCH_CACHE.get(cache_key)
        if cached is not None:
            return cached

    @functools.cache
    def resolve(path: str, top: str = "frost") -> list[tuple[str, str]]:
        return resolve_rtl_path(modules, path, top)

    unresolved: list[str] = []
    resolved_entries: list[
        tuple[Path, Path, int, str, bool, tuple[tuple[str, str], ...]]
    ] = []
    for bf, only_functions in targets:
        rel = bf.relative_to(ROOT) if bf.is_relative_to(ROOT) else bf
        paths, unresolvable = extract_bench_dut_paths(bf, only_functions)
        unresolved.extend(f"{rel}:{message}" for message in unresolvable)
        for lineno, path, written in paths:
            if rel.name == "test_frost_visibility_probes.py" and path.endswith(
                ".prog_port_imem_we"
            ):
                continue
            frost_leaves = list(resolve(path))
            if not frost_leaves:
                frost_leaves = [
                    leaf for alt in SHARED_ALT_TOPS for leaf in resolve(path, alt)
                ]
                if not path.startswith("cpu_and_memory_subsystem"):
                    frost_leaves.extend(resolve(f"cpu_and_memory_subsystem.{path}"))
                if path.startswith("cpu_and_memory_subsystem.") and not path.startswith(
                    "cpu_and_memory_subsystem.soc."
                ):
                    rest = path.removeprefix("cpu_and_memory_subsystem.")
                    frost_leaves.extend(resolve(f"cpu_and_memory_subsystem.soc.{rest}"))
            if not frost_leaves:
                unresolved.append(f"{rel}:{lineno}: {path}")
                continue
            leaves = tuple(
                (mod, var) for mod, var in sorted(set(frost_leaves)) if var != "<SCOPE>"
            )
            if leaves:
                resolved_entries.append((bf, rel, lineno, path, written, leaves))
    result = (tuple(unresolved), tuple(resolved_entries))
    if cache_key is not None:
        if len(_RESOLVED_BENCH_CACHE) >= 64:
            _RESOLVED_BENCH_CACHE.clear()
        _RESOLVED_BENCH_CACHE[cache_key] = result
    return result


def check_bench_paths_against_rules(
    modules: dict[str, dict[str, object]],
    rules: list[tuple[str, str, str, int]],
    bench_files: tuple[Path, ...],
    shared_helpers: tuple[tuple[Path, tuple[str, ...]], ...] = (),
    *,
    rvy_rules: tuple[VisibilityRule, ...] = (),
) -> tuple[list[str], list[str]]:
    """Return (unresolved_paths, uncovered_leaves) across all frost bench files."""
    targets: list[tuple[Path, tuple[str, ...] | None]] = [
        (bf, None) for bf in bench_files
    ]
    targets.extend(shared_helpers)
    unresolved_tuple, resolved_entries = _resolve_bench_targets(modules, targets)
    unresolved = list(unresolved_tuple)
    uncovered: list[str] = []

    @functools.cache
    def covered(mod: str, var: str, written: bool, rvy: bool) -> bool:
        return any(
            fnmatch.fnmatchcase(mod, mp)
            and fnmatch.fnmatchcase(var, vp)
            and (not written or directive == "public_flat_rw")
            for directive, mp, vp, _ in (all_rules if rvy else rules)
        )

    all_rules = [*rules, *rvy_rules]
    full_visibility = forced_full_visibility_files()
    ordinary: set[tuple[str, str]] = set()
    monitors: set[tuple[str, str]] = set()
    for bf, rel, lineno, path, written, leaves in resolved_entries:
        if bf in full_visibility:
            continue
        (monitors if bf in RVY_MONITORS else ordinary).update(leaves)
        for mod, var in leaves:
            if not covered(mod, var, written, bf in RVY_MONITORS):
                uncovered.append(
                    f"{rel}:{lineno}: {path} "
                    f"(leaf {mod}.{var} requires "
                    f"{'public_flat_rw for write' if written else 'a visibility rule'} "
                    "in frost_cocotb_visibility.vlt)"
                )
    if rvy_rules and RVY_MONITORS <= set(bench_files):
        # A monitor can also observe signals used by ordinary benches. Only
        # its exclusive signals belong behind the guard.
        for mod, var in sorted(monitors - ordinary):
            if covered(mod, var, False, False):
                uncovered.append(f"{mod}.{var} is visible without RVY")
    return unresolved, uncovered


@functools.cache
def _verilator_supports_fico_change_detect(verilator_path: str) -> bool:
    """Probe once per Verilator executable whether -fico-change-detect is supported."""
    probe = subprocess.run(
        [verilator_path, "-E", "-fico-change-detect", "/dev/null"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return probe.returncode == 0


def _ensure_verilator_stub_if_needed(tmp_path: Path) -> list[str]:
    """Use the ambient Verilator when it supports -fico-change-detect, else a 5.052 stub."""
    ambient = shutil.which("verilator")
    if ambient is not None and _verilator_supports_fico_change_detect(ambient):
        return []
    stub_dir = tmp_path / "verilator_5052_stub"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "verilator"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "--version" ]]; then echo "Verilator 5.052 2026-09-05 rev v5.052"; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return [f"VERILATOR_BIN_DIR={stub_dir}"]


def _make_dry_run(tmp_path: Path, toplevel: str, *extra: str) -> str:
    """Return the Verilator command line that tests/Makefile emits."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    build = tmp_path / "sim_build"
    build.mkdir(exist_ok=True)
    stub_args = _ensure_verilator_stub_if_needed(tmp_path)
    cmd = [
        "make",
        "--no-print-directory",
        "-f",
        str(ROOT / "tests" / "Makefile"),
        f"ROOT={ROOT}",
        f"TOPLEVEL={toplevel}",
        f"SIM_BUILD={build}",
        "NUMBER_OF_CPU_CORES=4",
        *stub_args,
        *extra,
        f"{build}/Vtop.mk",
        "-n",
    ]
    env = os.environ.copy()
    for key in (
        "WAVES",
        "FROST_COVERAGE",
        "FROST_COVERAGE_TOGGLE",
        "FROST_FULL_VISIBILITY",
        "FROST_HANG_PROBE",
        "FROST_RETIRE_TRACE",
        "FROST_SIM_CXX",
        "FROST_VERILATOR_THREADS",
        "FROST_VERILATOR_EXTRA_ARGS",
    ):
        env.pop(key, None)
    result = subprocess.run(
        cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return next(line for line in result.stdout.splitlines() if " -cc --exe " in line)


def test_visibility_file_well_formed() -> None:
    """Check syntax, pragma safety, uniqueness, and sorting of the vlt list."""
    common, extra = parse_vlt_blocks(VISIBILITY_FILE.read_text(encoding="utf-8"))
    assert common and extra, "expected common rules and RVY visibility rules"
    for block in (common, extra):
        # Writable rules precede read-only rules within each block.
        order = [(op == "public_flat_rd", mod, var) for op, mod, var, _ in block]
        assert order == sorted(order), f"unsorted rules from line {block[0][3]}"
    assert any(r[:3] == ("public_flat_rw", "frost", "i_*") for r in common)
    assert any(r[:3] == ("public_flat_rd", "frost", "o_*") for r in common)
    pairs = [(mod, var) for _, mod, var, _ in common + extra]
    assert len(pairs) == len(set(pairs)), "duplicate or overlapping visibility rules"
    rw_rules = [(m, v) for op, m, v, _ in common + extra if op == "public_flat_rw"]

    packages = build_rtl_packages()
    driven_packages = {module for module, _ in rw_rules}.intersection(packages)
    assert not driven_packages, f"writable package constants: {driven_packages}"
    known_scopes = {*build_rtl_hierarchy(), *packages}
    referenced_scopes = {module for module, _ in pairs if "*" not in module}
    missing_scopes = sorted(referenced_scopes - known_scopes)
    assert not missing_scopes, (
        f"unknown modules or packages in visibility file: {missing_scopes}"
    )


def test_frost_benches_and_visibility_rules_resolve() -> None:
    """Resolve every path and require rules unless its bench forces full VPI."""
    modules = build_rtl_hierarchy()
    rules, extra = parse_vlt_blocks(VISIBILITY_FILE.read_text(encoding="utf-8"))
    dead = check_dead_rules(modules, build_rtl_packages(), rules + extra)
    assert not dead, "dead rules in frost_cocotb_visibility.vlt:\n  " + "\n  ".join(
        dead
    )

    bench_files = discover_frost_bench_files()
    shared_helpers = discover_frost_shared_helpers()
    assert len(bench_files) >= 24, f"unexpectedly few frost bench files: {bench_files}"
    assert RVY_MONITORS <= set(bench_files)
    unresolved, uncovered = check_bench_paths_against_rules(
        modules, rules, bench_files, shared_helpers, rvy_rules=tuple(extra)
    )
    assert not unresolved, "unresolved DUT paths in frost benches:\n  " + "\n  ".join(
        unresolved
    )
    assert not uncovered, (
        "unlisted DUT signals touched by frost benches:\n  " + "\n  ".join(uncovered)
    )


def test_full_visibility_requires_every_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing either smoke's full-VPI override restores selective-rule checks."""
    from dataclasses import replace

    from test_run_cocotb import TEST_REGISTRY

    bench = ROOT / "verif/cocotb_tests/test_rvfi_memory.py"
    assert bench in forced_full_visibility_files()
    assert ROOT / "verif/cocotb_tests/test_real_program.py" not in (
        forced_full_visibility_files()
    )
    for name in ("rvfi_memory", "rvfi_memory_l1i32"):
        config = TEST_REGISTRY[name]
        with monkeypatch.context() as patch:
            patch.setitem(
                TEST_REGISTRY,
                name,
                replace(
                    config,
                    extra_env=tuple(
                        pair
                        for pair in config.extra_env
                        if pair[0] != "FROST_FULL_VISIBILITY"
                    ),
                ),
            )
            assert bench not in forced_full_visibility_files()
            unresolved, uncovered = check_bench_paths_against_rules(
                build_rtl_hierarchy(),
                parse_vlt_rules(VISIBILITY_FILE.read_text()),
                (bench,),
            )
            assert not unresolved
            assert any("fetch_provider.i_line_resp_valid" in item for item in uncovered)
    modules = dict(build_rtl_hierarchy())
    provider = dict(modules["fetch_provider"])
    idents = provider["idents"]
    assert isinstance(idents, set)
    provider["idents"] = idents - {"fill_busy_q"}
    modules["fetch_provider"] = provider
    unresolved, _ = check_bench_paths_against_rules(modules, [], (bench,))
    assert any("fill_busy_q" in item for item in unresolved)


def test_visibility_resolver_detects_missing_and_dead_rules() -> None:
    """Deleting a live rule or adding a dead rule must fail and name the path or rule."""
    modules = build_rtl_hierarchy()
    bench_files = discover_frost_bench_files()
    vlt_text = VISIBILITY_FILE.read_text(encoding="utf-8")

    # Deleting a rule used via _get_signal must fail and name the bench path.
    shared_helpers = discover_frost_shared_helpers()
    without_mtime = "\n".join(
        line
        for line in vlt_text.splitlines()
        if line.strip() != 'public_flat_rd -module "soc_top" -var "mtime"'
    )
    assert without_mtime != vlt_text
    unresolved, uncovered = check_bench_paths_against_rules(
        modules, parse_vlt_rules(without_mtime), bench_files, shared_helpers
    )
    assert not unresolved
    assert any(
        "test_real_program.py" in item
        and "cpu_and_memory_subsystem.soc.mtime" in item
        and "soc_top.mtime" in item
        for item in uncovered
    ), uncovered

    # Moving the missing rule to the guarded block must still fail for
    # ordinary real programs, even when their capability monitors can see it.
    moved = without_mtime.replace(
        "`endif", 'public_flat_rd -module "soc_top" -var "mtime"\n`endif'
    )
    common, extra = parse_vlt_blocks(moved)
    assert any(rule[1:3] == ("soc_top", "mtime") for rule in extra)
    _, misplaced = check_bench_paths_against_rules(
        modules, common, bench_files, shared_helpers, rvy_rules=tuple(extra)
    )
    assert any("test_real_program.py" in x and "soc_top.mtime" in x for x in misplaced)

    # The tag monitor shares this signal with the ordinary home scoreboard.
    common, extra = parse_vlt_blocks(vlt_text)
    shared = next(r for r in common if r[1:3] == ("coherence_home", "decision_engine"))
    common.remove(shared)
    _, misplaced = check_bench_paths_against_rules(
        modules, common, bench_files, shared_helpers, rvy_rules=(*extra, shared)
    )
    assert any(
        "home_order.py" in x and "coherence_home.decision_engine" in x
        for x in misplaced
    )

    # Conversely, exposing a capability-only signal in the common list
    # changes the ordinary model even if the RVY bench still resolves.
    common, extra = parse_vlt_blocks(vlt_text)
    leaked = next(r for r in extra if r[1:3] == ("frost_tag_controller", "o_fatal"))
    extra.remove(leaked)
    _, misplaced = check_bench_paths_against_rules(
        modules, [*common, leaked], bench_files, shared_helpers, rvy_rules=tuple(extra)
    )
    assert "frost_tag_controller.o_fatal is visible without RVY" in misplaced

    # Deleting a rule used via direct attribute chain must also fail and name the path.
    without_reset_seen = "\n".join(
        line
        for line in vlt_text.splitlines()
        if line.strip() != 'public_flat_rw -module "nic_dma_front" -var "reset_seen_q"'
    )
    _, uncovered_chain = check_bench_paths_against_rules(
        modules, parse_vlt_rules(without_reset_seen), bench_files, shared_helpers
    )
    assert any(
        "reset_seen_q" in item and "nic_dma_front.reset_seen_q" in item
        for item in uncovered_chain
    ), uncovered_chain

    # Adding a rule whose variable does not exist in RTL must fail check_dead_rules.
    with_dead_rule = vlt_text.replace(
        "`ifdef", 'public_flat_rw -module "frost_sram_2rw" -var "memory"\n`ifdef'
    )
    dead = check_dead_rules(
        modules, build_rtl_packages(), parse_vlt_rules(with_dead_rule)
    )
    assert len(dead) == 1
    assert 'public_flat_rw -module "frost_sram_2rw" -var "memory"' in dead[0]


@pytest.mark.parametrize(
    ("package", "constant", "live"),
    [
        ("riscv_pkg", "XLEN", True),
        ("vec_pkg", "FpRolling", True),
        ("vec_pkg", "FpRoling", False),
        ("vec_pgk", "FpRolling", False),
        # Declared only in builds that define FROST_VEC_FP_ROLLING.
        ("vec_pkg", "RollingValue0Bit", False),
        # A function and an enum member are not package constants.
        ("coherence_pkg", "QBits", True),
        ("coherence_pkg", "is_getm", False),
        ("coherence_pkg", "GetM", False),
    ],
)
def test_package_rules_name_constants_of_every_configuration(
    package: str, constant: str, live: bool
) -> None:
    """A package rule is dead unless every build declares its constant."""
    rule = ("public_flat_rd", package, constant, 7)
    dead = check_dead_rules(build_rtl_hierarchy(), build_rtl_packages(), [rule])
    assert dead == (
        []
        if live
        else [f'line 7: public_flat_rd -module "{package}" -var "{constant}"']
    )


def test_removed_package_constant_makes_its_rule_dead() -> None:
    """Deleting or renaming an anchored declaration fails the dead-rule check."""
    packages = build_rtl_packages()
    rules = [
        rule
        for rule in parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8"))
        if rule[1] in packages
    ]
    assert rules and not check_dead_rules({}, packages, rules)
    for rule in rules:
        _, package, constant, line_no = rule
        body = next(
            body
            for source in _rtl_sources()
            for name, body in PACKAGE_RE.findall(source)
            if name == package
        )
        renamed = re.sub(rf"\b{constant}\b(?=\s*=)", f"{constant}Renamed", body)
        assert renamed != body
        changed = {**packages, package: _package_constants(renamed)}
        assert check_dead_rules({}, changed, rules) == [
            f'line {line_no}: public_flat_rd -module "{package}" -var "{constant}"'
        ]


def test_package_constants_follow_preprocessor_branches() -> None:
    """Only constants declared whichever branches are taken can carry a rule."""
    body = _strip_sv_comments_and_strings(
        """
        // localparam int Commented = 0;
        localparam int First = 1, Second = f(First, 2);
        parameter logic [First-1:0][3:0] Table [2] = '{'{1, 2}, '{3, 4}};
        localparam type word_t = logic [7:0];
        typedef enum logic {Idle = 1'b0, Busy = 1'b1} state_e;
        function automatic int f(int a, int b);
          localparam int Inner = 3;
          return a == b ? Inner : 0;
        endfunction
        `ifdef ONE
        localparam bit Both = 1'b1;
        localparam bit OnlyOne = 1'b1;
        `ifndef TWO
        localparam bit Nested = 1'b0;
        `endif
        `elsif THREE
        localparam bit Both = 1'b0, Nested = 1'b1;
        `else
        localparam bit Both = 1'b0, Nested = 1'b1;
        `endif
        `ifdef FOUR
        localparam bit WithoutElse = 1'b1;
        `endif
        localparam bit Selected =
        `ifdef FIVE
          1'b1;
        `else
          1'b0;
        `endif
        localparam string Text = "localparam int Quoted = 1;";
        """
    )
    assert _package_constants(body) == {
        "First",
        "Second",
        "Table",
        "Both",
        "Selected",
        "Text",
    }


def _package_leaks_in_children(
    children: dict[str, set[str]], packages: set[str]
) -> set[str]:
    """Return package names present as a child instance name or child module type."""
    return packages.intersection(set(children).union(*children.values()))


def test_packages_stay_out_of_the_module_hierarchy() -> None:
    """A package is neither a module, a child instance nor part of a DUT path."""
    modules = build_rtl_hierarchy()
    packages = set(build_rtl_packages())
    assert {"riscv_pkg", "vec_pkg"} <= packages
    assert not packages.intersection(modules)
    for name, entry in modules.items():
        children = entry["inst"]
        assert isinstance(children, dict)
        assert not _package_leaks_in_children(children, packages), name
    assert not resolve_rtl_path(modules, "riscv_pkg.XLEN")
    assert not resolve_rtl_path(modules, "XLEN", "riscv_pkg")


def test_package_leak_check_catches_single_child_key_or_type() -> None:
    """A leaked package in one child key or module-type set cannot hide behind siblings."""
    packages = {"riscv_pkg", "vec_pkg"}
    assert _package_leaks_in_children({}, packages) == set()
    assert (
        _package_leaks_in_children({"u_alu": {"alu"}, "u_sub": {"sub"}}, packages)
        == set()
    )
    assert _package_leaks_in_children(
        {"u_alu": {"alu"}, "riscv_pkg": {"alu"}}, packages
    ) == {"riscv_pkg"}
    assert _package_leaks_in_children(
        {"u_alu": {"alu"}, "u_bad": {"vec_pkg"}}, packages
    ) == {"vec_pkg"}


def _packages_without_anchor(rules: list[tuple[str, str, str, int]]) -> set[str]:
    """Return compiled packages whose function coverage depends on a missing rule."""
    needed: set[str] = set()
    for entry in expand_filelist(ROOT / "hw/rtl/frost.f"):
        if not entry.endswith((".sv", ".v")):
            continue
        source = _strip_sv_comments_and_strings(Path(entry).read_text(encoding="utf-8"))
        needed.update(
            name
            for name, body in PACKAGE_RE.findall(source)
            if re.search(r"\bfunction\b", body)
            and _declared_constants(SUBPROGRAM_RE.sub(" ", body))
        )
    assert needed, "no package in hw/rtl/frost.f has functions and constants"
    return needed - {module for _, module, _, _ in rules}


def test_every_package_with_functions_keeps_a_coverage_anchor() -> None:
    """Private constants alone would drop a package's functions from coverage."""
    rules = parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8"))
    assert not _packages_without_anchor(rules)
    anchors = {rule for rule in rules if rule[1] in build_rtl_packages()}
    assert anchors
    for anchor in anchors:
        others = [rule for rule in rules if rule != anchor]
        assert _packages_without_anchor(others) == {anchor[1]}


def test_forceable_overlays_have_public_flat_rw_rules() -> None:
    """Every per-test forceable .vlt rule must also be public_flat_rw in frost_cocotb_visibility.vlt."""
    rw_rules = [
        (mod, var)
        for directive, mod, var, _ in parse_vlt_rules(
            VISIBILITY_FILE.read_text(encoding="utf-8")
        )
        if directive == "public_flat_rw"
    ]
    forceable_re = re.compile(r'^forceable\s+-module\s+"([^"]+)"\s+-var\s+"([^"]+)"$')
    overlay_files = sorted((ROOT / "verif" / "cocotb_tests").glob("*.vlt"))
    assert overlay_files, "expected per-test forceable .vlt overlays"
    checked = 0
    for overlay in overlay_files:
        for line_no, raw in enumerate(
            overlay.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = forceable_re.match(raw.strip())
            if not match:
                continue
            checked += 1
            mod, var = match.groups()
            assert any(
                fnmatch.fnmatchcase(mod, mp) and fnmatch.fnmatchcase(var, vp)
                for mp, vp in rw_rules
            ), (
                f"{overlay.relative_to(ROOT)}:{line_no}: forceable target {mod}.{var} "
                "requires public_flat_rw in hw/sim/frost_cocotb_visibility.vlt so "
                "Verilator registers a VPI handle for cocotb Force()"
            )
    assert checked >= 5


def test_visibility_resolver_handles_tuples_classes_early_return_and_concat(
    tmp_path: Path,
) -> None:
    """Resolve structured handle aliases while allowing ordinary Python data."""
    bench = tmp_path / "structured_bench.py"
    bench.write_text(
        "def sample_memory(memory: dict[int, int]):\n"
        "    return memory.get(0, 0)\n"
        "class Watcher:\n"
        "    def __init__(self, top):\n"
        "        self.soc = top.cpu_and_memory_subsystem.soc\n"
        "    def sample(self):\n"
        "        s, = (self.soc,)\n"
        "        return int(getattr(s, 'm' + 'time').value)\n"
        "def bench(dut):\n"
        "    if hasattr(dut, 'i_rst_n'):\n"
        "        w = Watcher(dut)\n"
        "        w.sample()\n"
        "        return int(w.soc.mtimecmp.value)\n"
        "    dut.i_axi_awvalid.value = 1\n",
        encoding="utf-8",
    )
    modules = build_rtl_hierarchy()
    unresolved, uncovered = check_bench_paths_against_rules(modules, [], (bench,))
    assert not unresolved, unresolved
    leaves = {item.split("(leaf ", 1)[1].split(" ", 1)[0] for item in uncovered}
    assert leaves == {"frost.i_rst_n", "soc_top.mtime", "soc_top.mtimecmp"}, uncovered


@pytest.mark.parametrize(
    ("body", "suffix"),
    [
        ("return memory.secret_rtl_sig.value", ".secret_rtl_sig"),
        ("return memory.value", ""),
        ("alias = memory\n    return alias.secret_rtl_sig.value", ".secret_rtl_sig"),
        ("return getattr(memory, 'secret_rtl_sig').value", ".secret_rtl_sig"),
        ("return _get_signal(memory, 'secret_rtl_sig').value", ".secret_rtl_sig"),
    ],
)
def test_visibility_resolver_checks_hdl_attributes_on_annotated_memory(
    tmp_path: Path, body: str, suffix: str
) -> None:
    """An annotation cannot hide an instruction-memory handle access."""
    bench = tmp_path / "annotated_memory.py"
    bench.write_text(
        f"def helper(memory: dict[int, int]):\n    {body}\n", encoding="utf-8"
    )
    paths, _ = extract_bench_dut_paths(bench)
    path = "cpu_and_memory_subsystem.soc.instruction_memory" + suffix
    line = body.count("\n") + 2
    assert (line, path, False) in paths
    if suffix:
        unresolved, _ = check_bench_paths_against_rules(
            build_rtl_hierarchy(), [], (bench,)
        )
        assert f"{bench}:{line}: {path}" in unresolved


@pytest.mark.parametrize(
    "expression",
    [
        '_get_signal(dut, f"cpu_and_memory_subsystem.soc.{unknown_tap}")',
        '_get_signal(dut, f"{unknown_tap}")',
        'getattr(dut.cpu_and_memory_subsystem.soc, f"{unknown_tap}")',
        'f"cpu_and_memory_subsystem.soc.{unknown_tap}"',
    ],
)
def test_visibility_resolver_rejects_unknown_fstring_variables(
    tmp_path: Path, expression: str
) -> None:
    """Unresolvable path fields must name the bench, line, and variable."""
    bench = tmp_path / "unknown_fstring.py"
    bench.write_text(f"def bench(dut):\n    path = {expression}\n", encoding="utf-8")
    unresolved, _ = check_bench_paths_against_rules(build_rtl_hierarchy(), [], (bench,))
    assert unresolved == [f"{bench}:2: unresolvable f-string variable 'unknown_tap'"]


def test_visibility_resolver_rejects_unknown_fields_in_exported_paths(
    tmp_path: Path,
) -> None:
    """A path constant requires resolution even without a local DUT handle."""
    bench = tmp_path / "path_constants.py"
    bench.write_text(
        'PATH = f"cpu_and_memory_subsystem.soc.{unknown_tap}"\n', encoding="utf-8"
    )
    unresolved, _ = check_bench_paths_against_rules(build_rtl_hierarchy(), [], (bench,))
    assert unresolved == [f"{bench}:1: unresolvable f-string variable 'unknown_tap'"]


def test_visibility_resolver_rejects_fstring_format_fields(tmp_path: Path) -> None:
    """Formatting a known path field cannot hide unknown formatting variables."""
    bench = tmp_path / "formatted_path.py"
    bench.write_text(
        'def bench(dut):\n    _get_signal(dut, f"cpu_and_memory_subsystem.cpu.hart.cpu_inst.{pc_tap:{unknown_width}}")\n',
        encoding="utf-8",
    )
    rules = parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8"))
    unresolved, _ = check_bench_paths_against_rules(
        build_rtl_hierarchy(), rules, (bench,)
    )
    assert f"{bench}:2: unresolvable f-string variable 'unknown_width'" in unresolved


@pytest.mark.parametrize(
    ("path", "module", "signal"),
    [
        ("instruction_from_testbench", "cpu_tb", "instruction_from_testbench"),
        ("mtime", "soc_top", "mtime"),
        ("soc.mtime", "soc_top", "mtime"),
        ("cpu_and_memory_subsystem.local_state_q", "soc_top", "local_state_q"),
    ],
)
def test_visibility_resolver_checks_alternative_roots(
    tmp_path: Path, path: str, module: str, signal: str
) -> None:
    """Shared tops and implicit platform prefixes require matching rules."""
    bench = tmp_path / "alternative_root.py"
    bench.write_text(
        f'def bench(dut):\n    _get_signal(dut, "{path}")\n', encoding="utf-8"
    )
    modules = build_rtl_hierarchy()
    assert not resolve_rtl_path(modules, path)
    unresolved, uncovered = check_bench_paths_against_rules(modules, [], (bench,))
    assert not unresolved
    assert any(
        f"{bench}:2: {path}" in item and f"{module}.{signal}" in item
        for item in uncovered
    )
    assert check_bench_paths_against_rules(
        modules,
        [
            *parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8")),
            ("public_flat_rd", module, signal, 1),
        ],
        (bench,),
    ) == ([], [])


@pytest.mark.parametrize(
    "body",
    [
        "    signal.value = 1",
        "    signal.value = Force(1)",
        "    signal.value = Release()",
        "    signal.value += 1",
        "    signal.set(Force(1))",
        "    signal.set(Release())",
        "    signal.setimmediatevalue(1)",
        '    _get_signal(dut, "cpu_and_memory_subsystem.soc.mtime").value = 1',
        '    _first_signal(dut, ["cpu_and_memory_subsystem.soc.mtime"]).value = 1',
        '    getattr(dut.cpu_and_memory_subsystem.soc, "mtime").value = 1',
        "    _load_image(signal)\ndef _load_image(target):\n    target.value = Immediate(1)",
        "    alias = _handle(signal)\n    alias.value = 1\ndef _handle(target):\n    return target",
        "    array = [signal]\n    for element in array:\n        element.value = 1",
        "    signal[0].value = 1",
        "    self.saved = signal\n    self.saved.value = 1",
    ],
)
def test_visibility_resolver_requires_writable_rules(tmp_path: Path, body: str) -> None:
    """Deposits, forced values, releases, and image loads require public_flat_rw."""
    bench = tmp_path / "readonly_write.py"
    bench.write_text(
        "def bench(dut):\n    signal = dut.cpu_and_memory_subsystem.soc.mtime\n"
        + body
        + "\n",
        encoding="utf-8",
    )
    modules = build_rtl_hierarchy()
    rd_rules = [("public_flat_rd", "soc_top", "mtime", 1)]
    unresolved, uncovered = check_bench_paths_against_rules(modules, rd_rules, (bench,))
    assert not unresolved
    assert any(
        "soc_top.mtime requires public_flat_rw for write" in item for item in uncovered
    ), uncovered
    assert check_bench_paths_against_rules(
        modules, [("public_flat_rw", "soc_top", "mtime", 1)], (bench,)
    ) == ([], [])


def test_visibility_resolver_allows_readonly_reads(tmp_path: Path) -> None:
    """Sampling a signal does not require public_flat_rw."""
    bench = tmp_path / "readonly_read.py"
    bench.write_text(
        "def bench(dut):\n    return int(dut.cpu_and_memory_subsystem.soc.mtime.value)\n",
        encoding="utf-8",
    )
    assert check_bench_paths_against_rules(
        build_rtl_hierarchy(), [("public_flat_rd", "soc_top", "mtime", 1)], (bench,)
    ) == ([], [])


def test_visibility_resolver_selects_module_imports_and_tests(tmp_path: Path) -> None:
    """A shared module can import another bus driver only on its standalone top."""
    bench = tmp_path / "shared.py"
    bench.write_text(
        'if os.environ.get("COCOTB_TOPLEVEL") == "cpu_top":\n'
        "    import tile_driver\n"
        'elif os.getenv("COCOTB_TOPLEVEL") != "frost":\n'
        "    import standalone_driver\n"
        "    def standalone(dut):\n"
        "        dut.i_axi_rst.value = 1\n"
        "else:\n"
        "    import soc_driver\n"
        "    def soc_test(dut):\n"
        "        dut.i_rst_n.value = 1\n",
        encoding="utf-8",
    )
    assert [
        node.names[0].name
        for node in ast.walk(_frost_bench_tree(bench))
        if isinstance(node, ast.Import)
    ] == ["soc_driver"]
    paths, errors = extract_bench_dut_paths(bench)
    assert not errors
    assert {path for _, path, _ in paths} == {"i_rst_n"}
    assert (10, "i_rst_n", True) in paths


def test_visibility_resolver_checks_only_active_shared_top_branches(
    tmp_path: Path,
) -> None:
    """A shared helper's alternate-top writes are checked when the helper is called."""
    bench = tmp_path / "shared_top.py"
    source = (
        "def other_top(dut):\n    dut.instruction_from_testbench.value = 1\n"
        "def bench(dut):\n    is_frost = hasattr(dut, 'i_rst_n')\n"
        "    if not is_frost:\n        other_top(dut)\n"
    )
    bench.write_text(source, encoding="utf-8")
    modules = build_rtl_hierarchy()
    rules = parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8"))
    assert check_bench_paths_against_rules(modules, rules, (bench,)) == ([], [])

    unguarded = tmp_path / "unguarded_top.py"
    unguarded.write_text(source + "    other_top(dut)\n", encoding="utf-8")
    unresolved, uncovered = check_bench_paths_against_rules(
        modules, rules, (unguarded,)
    )
    assert not unresolved
    assert any(
        "cpu_tb.instruction_from_testbench requires public_flat_rw for write" in item
        for item in uncovered
    ), uncovered


@pytest.mark.parametrize("mode", ["0", "1"])
def test_visibility_resolver_checks_code_behind_a_visibility_guard(
    tmp_path: Path, mode: str
) -> None:
    """A check that reads the visibility mode cannot exempt its signals from rules."""
    bench = tmp_path / "guarded.py"
    bench.write_text(
        f'if os.environ.get("FROST_SELECTIVE_VISIBILITY") == "{mode}":\n'
        "    def check(dut):\n"
        "        return int(dut.cpu_and_memory_subsystem.soc.mtime.value)\n",
        encoding="utf-8",
    )
    unresolved, uncovered = check_bench_paths_against_rules(
        build_rtl_hierarchy(), [], (bench,)
    )
    assert not unresolved
    assert len(uncovered) == 1 and "soc_top.mtime" in uncovered[0], uncovered


@pytest.mark.parametrize(
    ("module", "signal"),
    [
        ("cpu_ooo", "atomic_drain_wait_q"),
        ("cpu_ooo", "defer_atomic_start"),
        ("cpu_ooo", "device_start_hold"),
        ("cpu_ooo", "uncached_store_pending"),
        ("tomasulo_wrapper", "lq_reservation_valid"),
    ],
)
def test_deferred_sc_watcher_needs_its_visibility_rules(
    module: str, signal: str
) -> None:
    """The watcher of a deferred SC runs in every build, so each signal is listed."""
    rules = parse_vlt_rules(VISIBILITY_FILE.read_text(encoding="utf-8"))
    kept = [rule for rule in rules if rule[1:3] != (module, signal)]
    assert len(kept) == len(rules) - 1
    unresolved, uncovered = check_bench_paths_against_rules(
        build_rtl_hierarchy(),
        kept,
        (ROOT / "verif/cocotb_tests/test_real_program.py",),
    )
    assert not unresolved
    assert any(f"leaf {module}.{signal} requires" in item for item in uncovered)


@pytest.mark.parametrize("name", ["read", "set"])
def test_visibility_resolver_distinguishes_methods_from_signal_names(
    tmp_path: Path, name: str
) -> None:
    """A handle method name can also name an HDL leaf in a hierarchy."""
    bench = tmp_path / "method_name.py"
    bench.write_text(f"def bench(dut):\n    dut.{name}.value = 1\n", encoding="utf-8")
    modules: dict[str, dict[str, object]] = {
        "frost": {"inst": {}, "gen": set(), "idents": {name}}
    }
    unresolved, uncovered = check_bench_paths_against_rules(
        modules, [("public_flat_rd", "frost", name, 1)], (bench,)
    )
    assert not unresolved
    assert any(
        f"frost.{name} requires public_flat_rw for write" in item for item in uncovered
    ), uncovered
    assert check_bench_paths_against_rules(
        modules, [("public_flat_rw", "frost", name, 1)], (bench,)
    ) == ([], [])


@pytest.mark.parametrize(
    ("module", "signal"),
    [
        (mod, var)
        for directive, mod, var, _ in parse_vlt_rules(
            VISIBILITY_FILE.read_text(encoding="utf-8")
        )
        if directive == "public_flat_rw"
    ],
)
def test_visibility_resolver_detects_downgraded_write_rules(
    module: str, signal: str
) -> None:
    """Every driven rule must be checked as writable in the full bench inventory."""
    rules = [
        (
            "public_flat_rd" if (mod, var) == (module, signal) else directive,
            mod,
            var,
            line,
        )
        for directive, mod, var, line in parse_vlt_rules(
            VISIBILITY_FILE.read_text(encoding="utf-8")
        )
    ]
    unresolved, uncovered = check_bench_paths_against_rules(
        build_rtl_hierarchy(),
        rules,
        discover_frost_bench_files(),
        discover_frost_shared_helpers(),
    )
    assert not unresolved, unresolved
    assert any("requires public_flat_rw for write" in item for item in uncovered), (
        module,
        signal,
        uncovered,
    )


def test_selective_visibility_makefile_and_thread_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check visibility and threads for each build mode, and the Verilator 5.052 check."""
    if shutil.which("cocotb-config") is None:
        pytest.skip("cocotb-config is not on PATH")
    # Give the Makefile enough visible CPUs for a leaked --threads in the
    # single-threaded modes to be observable even on a one-CPU worker.
    monkeypatch.setenv("PYTHON_CPU_COUNT", "4")
    full_overrides = (
        "FROST_COVERAGE=1 FROST_COVERAGE_TOGGLE=1",
        "FROST_COVERAGE=1 FROST_COVERAGE_TOGGLE=control",
        "FROST_COVERAGE=1 FROST_FULL_VISIBILITY=1",
        "FROST_COVERAGE=1 FROST_HANG_PROBE=1",
        "FROST_FULL_VISIBILITY=1",
        "FROST_HANG_PROBE=1",
    )
    dry_run_specs: dict[str, tuple[str, tuple[str, ...]]] = {
        "default_frost": ("frost", ()),
        "retire_on": ("frost", ("FROST_RETIRE_TRACE=1",)),
        "waves_cmd": ("frost", ("WAVES=1", "FROST_VERILATOR_THREADS=4")),
        "coverage_cmd": ("frost", ("FROST_COVERAGE=1", "FROST_VERILATOR_THREADS=4")),
        "unit_cmd": (
            "cdb_arbiter",
            ("FROST_VERILATOR_THREADS=4", "FROST_RETIRE_TRACE=0"),
        ),
        **{
            f"full:{override}": (
                "frost",
                (*override.split(), "FROST_VERILATOR_THREADS=4"),
            )
            for override in full_overrides
        },
    }

    def _run_spec(
        item: tuple[int, str, tuple[str, tuple[str, ...]]],
    ) -> tuple[str, str]:
        idx, name, (toplevel, extra) = item
        work = tmp_path / f"dry_{idx}"
        work.mkdir()
        return name, _make_dry_run(work, toplevel, *extra)

    indexed = [
        (idx, name, spec) for idx, (name, spec) in enumerate(dry_run_specs.items())
    ]
    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            dry_runs = dict(pool.map(_run_spec, indexed))
    else:
        dry_runs = dict(map(_run_spec, indexed))

    default_frost = dry_runs["default_frost"]
    assert "--public-flat-rw" not in default_frost
    assert "-fico-change-detect" in default_frost
    assert "+define+FROST_NO_RETIRE_TRACE" in default_frost
    assert "--threads" not in default_frost
    assert default_frost.index("frost_cocotb_visibility.vlt") < default_frost.index(
        " -f "
    )

    retire_on = dry_runs["retire_on"]
    assert "+define+FROST_NO_RETIRE_TRACE" not in retire_on
    assert "--public-flat-rw" not in retire_on

    # WAVES=1 stays on the selective build, remains single-threaded, and passes --trace at runtime.
    waves_cmd = dry_runs["waves_cmd"]
    assert "--public-flat-rw" not in waves_cmd
    assert "frost_cocotb_visibility.vlt" in waves_cmd
    assert "-fico-change-detect" in waves_cmd
    assert "--trace-fst" in waves_cmd
    assert "--threads" not in waves_cmd

    waves_build = tmp_path / "waves_sim_build"
    waves_build.mkdir(exist_ok=True)
    (waves_build / "Vtop.mk").write_text("", encoding="utf-8")
    (waves_build / "Vtop").write_text("", encoding="utf-8")
    waves_run = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(ROOT / "tests" / "Makefile"),
            f"ROOT={ROOT}",
            "TOPLEVEL=frost",
            f"SIM_BUILD={waves_build}",
            "NUMBER_OF_CPU_CORES=4",
            *_ensure_verilator_stub_if_needed(tmp_path),
            "WAVES=1",
            "results.xml",
            "-n",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert waves_run.returncode == 0, waves_run.stdout + waves_run.stderr
    assert any(
        f"{waves_build}/Vtop" in line and " --trace " in f" {line} "
        for line in waves_run.stdout.splitlines()
    ), waves_run.stdout

    # Line, branch, and user coverage keeps the selective build on one thread.
    coverage_cmd = dry_runs["coverage_cmd"]
    assert "--coverage-line --coverage-user +define+FROST_COVERAGE" in coverage_cmd
    assert "--public-flat-rw" not in coverage_cmd
    assert "frost_cocotb_visibility.vlt" in coverage_cmd
    assert "-fico-change-detect" in coverage_cmd
    assert "-fno-split" in coverage_cmd
    assert "--threads" not in coverage_cmd

    for override in full_overrides:
        full_cmd = dry_runs[f"full:{override}"]
        assert "--public-flat-rw" in full_cmd, override
        assert "frost_cocotb_visibility.vlt" not in full_cmd, override
        assert "-fico-change-detect" not in full_cmd, override
        assert "--threads" not in full_cmd, override

    unit_cmd = dry_runs["unit_cmd"]
    assert "--public-flat-rw" in unit_cmd
    assert "frost_cocotb_visibility.vlt" not in unit_cmd
    assert "+define+FROST_NO_RETIRE_TRACE" not in unit_cmd
    assert "--threads" not in unit_cmd

    # A Verilator lacking -fico-change-detect (e.g. 5.045) must fail with one clear sentence.
    old_vlt_dir = tmp_path / "verilator_5045_stub"
    old_vlt_dir.mkdir()
    old_vlt = old_vlt_dir / "verilator"
    old_vlt.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1" == "--version" ]]; then echo "Verilator 5.045 devel"; exit 0; fi\n'
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "-fico-change-detect" ]]; then exit 1; fi\n'
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    old_vlt.chmod(0o755)
    old_proc = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(ROOT / "tests" / "Makefile"),
            f"ROOT={ROOT}",
            "TOPLEVEL=frost",
            f"SIM_BUILD={tmp_path / 'old_vlt_build'}",
            f"VERILATOR_BIN_DIR={old_vlt_dir}",
            "-n",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert old_proc.returncode != 0
    assert (
        "Selective-visibility frost builds require Verilator 5.052 or newer for "
        "-fico-change-detect" in old_proc.stderr
    )
    assert "5.045" in old_proc.stderr
    assert "FROST_FULL_VISIBILITY=1" in old_proc.stderr

    bad_args = (
        ("FROST_FULL_VISIBILITY=2", "FROST_FULL_VISIBILITY must be 0 or 1"),
        ("FROST_RETIRE_TRACE=yes", "FROST_RETIRE_TRACE must be 0 or 1"),
        (
            "FROST_VERILATOR_THREADS=0",
            "FROST_VERILATOR_THREADS must be a positive integer",
        ),
    )
    stub_args = _ensure_verilator_stub_if_needed(tmp_path)

    def _run_bad(
        item: tuple[int, tuple[str, str]],
    ) -> tuple[str, subprocess.CompletedProcess[str]]:
        idx, (bad_arg, expected) = item
        return expected, subprocess.run(
            [
                "make",
                "--no-print-directory",
                "-f",
                str(ROOT / "tests" / "Makefile"),
                f"ROOT={ROOT}",
                "TOPLEVEL=frost",
                f"SIM_BUILD={tmp_path / f'bad_{idx}'}",
                *stub_args,
                bad_arg,
                "-n",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )

    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(bad_args))) as pool:
            bad_results = list(pool.map(_run_bad, enumerate(bad_args)))
    else:
        bad_results = [_run_bad(item) for item in enumerate(bad_args)]
    for expected, proc in bad_results:
        assert proc.returncode != 0
        assert expected in proc.stderr


@pytest.mark.parametrize(
    ("requested", "build_limit", "available", "expected"),
    [
        (2, 6, 4, 2),  # Requested count wins.
        (8, 2, 4, 2),  # Build limit wins.
        (8, 6, 3, 3),  # Process limit wins.
        (4, 1, 3, 1),
        (4, 3, 1, 1),
    ],
)
def test_verilator_thread_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requested: int,
    build_limit: int,
    available: int,
    expected: int,
) -> None:
    """Each limit can independently determine the selective build's thread count."""
    # Only the dry run sees the synthetic process limit. On Python 3.12
    # make's Python helper uses the actual affinity mask instead.
    monkeypatch.setenv("PYTHON_CPU_COUNT", str(available))
    if sys.version_info < (3, 13):
        expected = min(requested, build_limit, len(os.sched_getaffinity(0)))
    command = _make_dry_run(
        tmp_path,
        "frost",
        f"FROST_VERILATOR_THREADS={requested}",
        f"NUMBER_OF_CPU_CORES={build_limit}",
    )
    if expected == 1:
        assert "--threads" not in command
    else:
        assert command.count("--threads") == 1
        assert f"--threads {expected} -Wno-UNOPTTHREADS" in command


def test_compiler_choice_changes_only_the_compiler_flags(tmp_path: Path) -> None:
    """Clang adds warning options to verilation and nothing to the simulator run."""
    if not (shutil.which("clang++") and shutil.which("g++")):
        pytest.skip("clang++ and g++ are not both on PATH")
    clang_flags = [
        "-CFLAGS",
        "-Wno-unknown-warning-option",
        "-CFLAGS",
        "-Wno-parentheses-equality",
    ]
    for toplevel in ("frost", "cdb_arbiter"):
        top_dir = tmp_path / toplevel
        top_dir.mkdir(exist_ok=True)
        _ensure_verilator_stub_if_needed(top_dir)
    cases = [
        (toplevel, cxx)
        for toplevel in ("frost", "cdb_arbiter")
        for cxx in ("g++", "clang++")
    ]

    def _run_compiler(
        case: tuple[str, str],
    ) -> tuple[tuple[str, str], list[str]]:
        toplevel, cxx = case
        return (
            case,
            _make_dry_run(
                tmp_path / toplevel, toplevel, f"FROST_SIM_CXX={cxx}"
            ).split(),
        )

    workers = bounded_subprocess_workers(4)
    if workers > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(cases))) as pool:
            cmds = dict(pool.map(_run_compiler, cases))
    else:
        cmds = dict(_run_compiler(case) for case in cases)
    for toplevel in ("frost", "cdb_arbiter"):
        gcc = cmds[(toplevel, "g++")]
        clang = cmds[(toplevel, "clang++")]
        start = clang.index("-CFLAGS")
        end = start + len(clang_flags)
        assert clang[start:end] == clang_flags, toplevel
        assert clang[:start] + clang[end:] == gcc, toplevel

    # EXTRA_ARGS also reaches the simulator, so the flags must not be there.
    build = tmp_path / "run_build"
    build.mkdir()
    (build / "Vtop.mk").write_text("", encoding="utf-8")
    (build / "Vtop").write_text("", encoding="utf-8")
    run = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-f",
            str(ROOT / "tests" / "Makefile"),
            f"ROOT={ROOT}",
            "TOPLEVEL=frost",
            f"SIM_BUILD={build}",
            "NUMBER_OF_CPU_CORES=4",
            *_ensure_verilator_stub_if_needed(tmp_path),
            "FROST_SIM_CXX=clang++",
            "results.xml",
            "-n",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert f"{build}/Vtop " in run.stdout, run.stdout
    assert not any(flag in run.stdout for flag in clang_flags), run.stdout


def test_selective_visibility_error_message_and_probing_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check HierarchyObject.__getattr__, _get_signal, _first_signal, and UartMonitor."""
    verif_dir = str(ROOT / "verif")
    if verif_dir not in sys.path:
        sys.path.insert(0, verif_dir)
    import cocotb_tests  # noqa: F401
    from cocotb.handle import HierarchyObject
    from cocotb_tests import test_real_program

    fake = object.__new__(HierarchyObject)
    object.__setattr__(fake, "_sub_handles", {})
    object.__setattr__(fake, "_discovered", True)
    object.__setattr__(fake, "_path", "frost.cpu_and_memory_subsystem.soc")

    monkeypatch.setenv("FROST_SELECTIVE_VISIBILITY", "1")
    assert not hasattr(fake, "unlisted_wire")
    with pytest.raises(AttributeError) as exc_info:
        _ = fake.unlisted_wire
    message = str(exc_info.value)
    assert "hw/sim/frost_cocotb_visibility.vlt" in message
    assert "FROST_FULL_VISIBILITY=1" in message

    dut = SimpleNamespace(
        i_clk=object(),
        cpu_and_memory_subsystem=SimpleNamespace(soc=SimpleNamespace()),
    )
    with pytest.raises(AttributeError, match="frost_cocotb_visibility.vlt"):
        test_real_program._get_signal(dut, "cpu_and_memory_subsystem.soc.mtime")
    with pytest.raises(AttributeError, match="frost_cocotb_visibility.vlt"):
        test_real_program._first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.soc.mmio_read_pulse",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_mmio_read_pulse",
            ],
        )
    # Optional per-platform prefixes still return None cleanly when absent.
    assert (
        test_real_program._get_signal(
            dut,
            "cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model.i_axi_awvalid",
        )
        is None
    )

    # UartMonitor must re-raise AttributeError under selective visibility.
    monkeypatch.setattr(test_real_program, "RisingEdge", lambda clk: clk)
    monitor = test_real_program.UartMonitor(dut)
    with pytest.raises(AttributeError):
        asyncio.run(monitor._monitor_uart())

    monkeypatch.setenv("FROST_SELECTIVE_VISIBILITY", "0")
    assert (
        test_real_program._get_signal(dut, "cpu_and_memory_subsystem.soc.mtime") is None
    )
    with pytest.raises(AttributeError) as plain_exc:
        _ = fake.unlisted_wire
    assert "hw/sim/frost_cocotb_visibility.vlt" not in str(plain_exc.value)


@pytest.mark.parametrize("selective", ["0", "1"])
def test_deferred_sc_take_is_required_in_every_build(
    monkeypatch: pytest.MonkeyPatch, selective: str
) -> None:
    """irq_take_hold_test always watches for a timer take from a deferred SC."""
    verif_dir = str(ROOT / "verif")
    if verif_dir not in sys.path:
        sys.path.insert(0, verif_dir)
    from cocotb_tests import test_real_program as bench

    class FirstEdgeError(Exception):
        """Ends the monitor at its first clock edge."""

    def first_edge(_clock: object) -> None:
        raise FirstEdgeError

    started: list[Any] = []
    monkeypatch.setenv("FROST_SELECTIVE_VISIBILITY", selective)
    monkeypatch.setattr(bench, "_load_symbol_address", lambda *_: 0x80)
    monkeypatch.setattr(bench, "RisingEdge", first_edge)
    monkeypatch.setattr(bench.cocotb, "start_soon", started.append)
    # cocotb creates its logger only inside a simulation.
    monkeypatch.setattr(bench.cocotb, "log", logging.getLogger(__name__), raising=False)
    dut = SimpleNamespace(
        i_clk=None, cpu_and_memory_subsystem=SimpleNamespace(soc=None)
    )
    watch = bench.DeferredScCoverage(dut)
    with pytest.raises(FirstEdgeError):
        asyncio.run(watch.run())
    assert [task.__name__ for task in started] == ["_watch_deferred_sc"]
    started[0].close()

    watch.writes = [0x12345678FFFFFFF0 + index for index in range(385)]
    for takes, deferred in ((0, False), (0, True), (1, True)):
        watch.takes, watch.deferred = takes, deferred
        with pytest.raises(AssertionError, match="no completed timer take"):
            watch.verify(1)
    watch.takes, watch.deferred = 1, False
    watch.verify(1)
    watch.writes.pop()
    with pytest.raises(AssertionError, match="BRAM writes including initialization"):
        watch.verify(1)


def test_reorder_buffer_preprocessed_views_match_without_guard(
    tmp_path: Path,
) -> None:
    """Check synthesis, formal, and unit preprocessed views of reorder_buffer.sv."""
    verilator = shutil.which("verilator")
    if verilator is None:
        pytest.skip("verilator is not on PATH")

    source = REORDER_BUFFER_SV.read_text(encoding="utf-8")
    guard_pattern = re.compile(
        r"`ifndef FROST_NO_RETIRE_TRACE\n(.*?)\n(\s*)`endif\n", re.DOTALL
    )
    match = guard_pattern.search(source)
    assert match is not None, "missing FROST_NO_RETIRE_TRACE guard in reorder_buffer.sv"
    unguarded_source = (
        source[: match.start()] + match.group(1) + "\n" + source[match.end() :]
    )
    assert unguarded_source != source

    unguarded_file = tmp_path / "reorder_buffer_unguarded.sv"
    unguarded_file.write_text(unguarded_source, encoding="utf-8")

    packages = [
        str(ROOT / "hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv"),
        str(
            ROOT
            / "hw/rtl/cpu_and_mem/cpu/tomasulo/reorder_buffer/sfence_operand_store.sv"
        ),
    ]

    def preprocess(target: Path, *defines: str) -> str:
        proc = subprocess.run(
            [verilator, "-E", "-P", *defines, *packages, str(target)],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return proc.stdout

    for flag in ("-DSYNTHESIS", "-DFORMAL", ""):
        extra = (flag,) if flag else ()
        actual = preprocess(REORDER_BUFFER_SV, *extra)
        reference = preprocess(unguarded_file, *extra)
        assert actual == reference, f"preprocessed view differs for {flag or 'unit'}"

    unit_view = preprocess(REORDER_BUFFER_SV)
    assert "retire_trace_fd" in unit_view
    suppressed_view = preprocess(REORDER_BUFFER_SV, "-DFROST_NO_RETIRE_TRACE")
    assert "retire_trace_fd" not in suppressed_view


def test_ci_workflow_verilator_threads_bounded() -> None:
    """Check Part B thread policy across CI jobs and test-verilator matrix rows."""
    from ci_verilator import job_matrix

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    single_thread_jobs = (
        "test-pa-width",
        "test-rvy-hybrid",
        "test-rvy-off",
        "test-arch-compliance",
        "test-riscv-tests",
        "test-riscv-benchmarks",
        "test-riscv-torture",
        "test-testrig",
        "test-testrig-vector",
        "test-native",
        "test-required",
    )

    # build-sim-models builds per-model configs from matrix.models without a
    # hardcoded global FROST_VERILATOR_THREADS override.
    builder = jobs["build-sim-models"]
    builder_envs = [
        builder.get("env", {}),
        *(step.get("env", {}) for step in builder.get("steps", [])),
    ]
    assert not any(
        isinstance(env_map, dict) and "FROST_VERILATOR_THREADS" in env_map
        for env_map in builder_envs
    ), "build-sim-models must not hardcode FROST_VERILATOR_THREADS"

    # test-verilator uses the resolved per-row matrix.verilator_threads value.
    tv_job = jobs["test-verilator"]
    tv_envs = [
        env_map
        for env_map in (
            tv_job.get("env", {}),
            *(step.get("env", {}) for step in tv_job.get("steps", [])),
        )
        if isinstance(env_map, dict) and "FROST_VERILATOR_THREADS" in env_map
    ]
    assert len(tv_envs) == 1, tv_envs
    assert (
        str(tv_envs[0]["FROST_VERILATOR_THREADS"]).strip()
        == "${{ matrix.verilator_threads }}"
    )

    for coverage_only in (False, True):
        for row in job_matrix(coverage_only=coverage_only)["include"]:
            threads = row["verilator_threads"]
            assert type(threads) is int and threads in (1, 4), row
            if coverage_only:
                assert threads == 1, row
            if threads > 1:
                assert row["shard"].get("workers", 1) == 1, row
                assert row["mem_config"] not in row["shard"]["coverage"], row
                assert row["shard"].get("allow_verilator_threads", False) is True, row
                assert threads == 4, row

    csr_rows = {
        row["mem_config"]: row["verilator_threads"]
        for row in job_matrix(coverage_only=False)["include"]
        if row["shard"]["name"] == "Real Programs (Vector programs, CSR ordering)"
    }
    assert csr_rows == {"bram": 1, "ddr": 4}, csr_rows

    for job_id in single_thread_jobs:
        job = jobs[job_id]
        candidate_envs = [
            job.get("env", {}),
            *(step.get("env", {}) for step in job.get("steps", [])),
        ]
        env_maps = [
            env_map
            for env_map in candidate_envs
            if isinstance(env_map, dict) and "FROST_VERILATOR_THREADS" in env_map
        ]
        assert env_maps, f"{job_id} is missing FROST_VERILATOR_THREADS"
        for env_map in env_maps:
            expr = str(env_map["FROST_VERILATOR_THREADS"]).strip()
            assert expr == "1", (
                f"{job_id} must keep FROST_VERILATOR_THREADS at 1, got: {expr}"
            )

        for step in job.get("steps", []):
            run_cmd = str(step.get("run", ""))
            if "docker run" in run_cmd and "FROST_VERILATOR_THREADS" in step.get(
                "env", {}
            ):
                assert "-e FROST_VERILATOR_THREADS" in run_cmd, (
                    f"{job_id} docker run does not forward FROST_VERILATOR_THREADS"
                )


def _run_negative_probe(
    tmp_path: Path, test_name: str, *, env_overrides: dict[str, str] | None = None
) -> tuple[int, str]:
    """Execute one negative probe through test_run_cocotb.py into a log file."""
    env = os.environ.copy()
    for key in (
        "WAVES",
        "FROST_COVERAGE",
        "FROST_COVERAGE_TOGGLE",
        "FROST_FULL_VISIBILITY",
        "FROST_HANG_PROBE",
        "COCOTB_TEST_FILTER",
    ):
        env.pop(key, None)
    if env_overrides is not None:
        env.update(env_overrides)
    log_path = tmp_path / f"{test_name}.log"
    with log_path.open("w", encoding="utf-8") as log_file:
        result = subprocess.run(
            [
                "bash",
                "-c",
                'cd tests && make clean && ./test_run_cocotb.py "$1"',
                "bash",
                test_name,
            ],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            timeout=900,
            check=False,
        )
    with log_path.open("rb") as log_bytes:
        size = log_path.stat().st_size
        if size > MAX_LOG_READ_BYTES:
            log_bytes.seek(size - MAX_LOG_READ_BYTES)
        output = log_bytes.read(MAX_LOG_READ_BYTES).decode("utf-8", errors="replace")
    return result.returncode, output


@pytest.mark.cocotb
@pytest.mark.slow
def test_unlisted_signal_probe_fails_with_clear_message(tmp_path: Path) -> None:
    """Touching an unlisted internal signal fails and names the visibility file."""
    returncode, output = _run_negative_probe(tmp_path, "frost_unlisted_signal_probe")
    assert returncode != 0, output
    assert "prog_port_imem_we" in output
    assert "hw/sim/frost_cocotb_visibility.vlt" in output
    assert "FROST_FULL_VISIBILITY=1" in output


@pytest.mark.cocotb
@pytest.mark.slow
def test_deliberate_assertion_violation_fires_in_selective_flow(
    tmp_path: Path,
) -> None:
    """Tripping nic_engine's assertion control fires its post-reset assertion."""
    returncode, output = _run_negative_probe(
        tmp_path, "frost_deliberate_assertion_violation"
    )
    assert returncode != 0, output
    assert "nic_rst_q is not the registered reset OR the RESET pulse" in output


@pytest.mark.cocotb
@pytest.mark.slow
def test_device_shield_stall_trips_the_shield_check(tmp_path: Path) -> None:
    """A device store never answered trips cpu_ooo's shield check after drain.

    The store first waits for cached stores held by the L2 reset sweep, which
    counts toward the longer drain budget, then holds the shield with nothing
    left to drain until it exceeds the service budget of 4096 qualifying samples.
    """
    returncode, output = _run_negative_probe(tmp_path, "device_shield_stall_probe")
    assert returncode != 0, output
    assert (
        "cpu_ooo: device interrupt shield exceeded service budget of 4096 qualifying samples"
        in output
    ), output
    assert "device interrupt shield exceeded drain budget" not in output, output
    assert "the external window store completed" not in output, output


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.parametrize("phase", ("debug", "step"))
def test_completion_owner_catches_dropped_dispatch(tmp_path: Path, phase: str) -> None:
    """Debug execution and an unfinished step still require physical owners."""
    returncode, output = _run_negative_probe(tmp_path, f"completion_owner_drop_{phase}")
    assert returncode != 0, output
    assert f"COMPLETION DROP {phase}:" in output, output
    assert "p_live_incomplete_has_owner" in output, output
    assert "cpu_ooo: completion owner missing tag=" in output, output


def _require_axil_checker_assertion(returncode: int, output: str, pin: str) -> None:
    """Require the selected pin change and exactly its fatal RTL assertion."""
    assert returncode != 0, f"AXI-Lite violation on {pin} exited cleanly\n{output}"
    marker = f"Injecting held AXI-Lite change on {pin}\n"
    assert output.count(marker) == 1, output
    assert "Traceback (most recent call last):" not in output, output
    before, after = output.split(marker)
    assert "%Error:" not in before, output
    errors = re.findall(r"^(?:\[\d+\] )?%Error: .+$", after, re.MULTILINE)
    assert errors, output
    channel = pin.split(".")[0].upper()
    diagnostic = f"axil_checker: {channel} withdrawn or changed before {channel}READY"
    match = re.fullmatch(
        r"\[\d+\] %Error: axil_checker\.sv:(\d+): Assertion failed in axil_checker: "
        + re.escape(diagnostic),
        errors[0],
    )
    assert match is not None, output
    # Verilator can report the following $stop action at the same source line.
    assert len(errors) == 1 or (
        len(errors) == 2
        and re.fullmatch(
            rf"%Error: (?:.*/)?axil_checker\.sv:{match[1]}: Verilog \$stop", errors[1]
        )
    ), output


@pytest.mark.cocotb
@pytest.mark.slow
@pytest.mark.parametrize("pin", AXIL_CHECKER_VIOLATIONS)
def test_axil_checker_rejects_held_change(tmp_path: Path, pin: str) -> None:
    """Each held VALID or payload change trips its channel's stability assertion."""
    returncode, output = _run_negative_probe(
        tmp_path,
        "axil_checker_violation",
        env_overrides={"FROST_AXIL_CHECKER_VIOLATION": pin},
    )
    _require_axil_checker_assertion(returncode, output, pin)


_AXIL_AW_ASSERTION_LOG = (
    "15.00ns INFO cocotb.axil_checker Injecting held AXI-Lite change on aw.addr\n"
    "[15000] %Error: axil_checker.sv:71: Assertion failed in axil_checker: "
    "axil_checker: AW withdrawn or changed before AWREADY\n"
    "%Error: /rtl/axil_checker.sv:71: Verilog $stop\n"
)


def test_axil_checker_wrapper_accepts_assertion() -> None:
    """Accept the selected stability diagnostic and its simulator stop action."""
    _require_axil_checker_assertion(1, _AXIL_AW_ASSERTION_LOG, "aw.addr")


@pytest.mark.parametrize(
    ("returncode", "output"),
    (
        pytest.param(0, _AXIL_AW_ASSERTION_LOG, id="clean-exit"),
        pytest.param(
            1,
            "ModuleNotFoundError: No module named 'cocotb_tests'\n",
            id="import-error",
        ),
        pytest.param(
            1, _AXIL_AW_ASSERTION_LOG.replace("aw.addr", "aw.prot"), id="wrong-pin"
        ),
        pytest.param(
            1,
            _AXIL_AW_ASSERTION_LOG.replace("before AWREADY", "before WREADY"),
            id="wrong-rule",
        ),
        pytest.param(
            1,
            _AXIL_AW_ASSERTION_LOG.replace("axil_checker.sv", "other.sv"),
            id="wrong-source",
        ),
        pytest.param(
            1,
            _AXIL_AW_ASSERTION_LOG
            + "[15000] %Error: other.sv:1: Assertion failed in other: bad\n",
            id="additional-assertion",
        ),
    ),
)
def test_axil_checker_wrapper_rejects_other_outcomes(
    returncode: int, output: str
) -> None:
    """Reject outcomes that fail to demonstrate the selected stability assertion."""
    with pytest.raises(AssertionError):
        _require_axil_checker_assertion(returncode, output, "aw.addr")
