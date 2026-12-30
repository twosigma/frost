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

"""Run Fast Python pytest suites concurrently across isolated worker processes.

The container image omits pytest-xdist, so CI and local checks can use this
stdlib runner to collect pytest's exact selection once, partition the selected
files and independent cases into balanced work units, and execute them
concurrently across bounded CPU slots with isolated per-unit temporary
directories and strict node-for-node completion accounting.

This module also serves as a lightweight pytest plugin when loaded with
``-p ci_fast_python`` under ``FROST_FAST_PYTHON_COLLECTION``,
``FROST_FAST_PYTHON_SHARD_NODES``, or ``FROST_FAST_PYTHON_RESULTS``.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import site
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from subprocess_workers import INNER_WORKERS_ENV, environment_worker_count

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

COLLECTION_ENV = "FROST_FAST_PYTHON_COLLECTION"
SHARD_NODES_ENV = "FROST_FAST_PYTHON_SHARD_NODES"
RESULTS_ENV = "FROST_FAST_PYTHON_RESULTS"

ZVVM_FILE = "tests/test_zvvm.py"
ZVVM_GUARD = "::test_cpu_ooo_zvvm_elaboration_guards["
GUARDS_PER_SHARD = 4

# Known heavy non-host files that parallelize independent read-only subprocesses
# internally. Host test files declare FAST_PYTHON_CPU_SLOTS / FAST_PYTHON_WEIGHT /
# FAST_PYTHON_SHARDABLE directly in their own module globals (read via AST).
# When a large multi-file suite already saturates all outer workers, files run
# with 1 slot (INNER_WORKERS=1) to keep every core busy without inner-tail idle
# waste; targeted small invocations still grant these multi-slot reservations.
MULTICORE_FILE_SLOTS: dict[str, tuple[int, float]] = {
    "tests/test_vector_reference.py": (4, 260.0),
    "tests/test_slang_frontend.py": (4, 237.0),
    "tests/test_asic_macro_placement.py": (2, 210.0),
    ZVVM_FILE: (4, 1000.0),
}

# Approximate single-slot weights (seconds) for longest-first ordering of
# untouched slow files so slower files/shards launch first and shorter files
# backfill cleanly.
FILE_WEIGHT_HINTS: dict[str, float] = {
    "tests/test_run_formal.py": 268.0,
    "tests/test_smp_order.py": 125.0,
    "tests/test_ci_reuse.py": 107.0,
    "tests/test_ci_sim_reuse.py": 145.0,
    "tests/test_run_cocotb.py": 86.0,
    "tests/test_perf_model.py": 85.0,
    "tests/test_linux_packaging.py": 76.0,
    "tests/test_testrig_vector.py": 61.0,
    "tests/test_libc_memcpy.py": 56.0,
    "tests/test_axi_checker_negative.py": 48.0,
    "tests/test_fpga_build.py": 40.0,
    "tests/test_riscv_vector_tests.py": 39.0,
    "tests/test_smp_model.py": 38.0,
    "tests/test_run_yosys.py": 38.0,
    "tests/test_frost_signal_visibility.py": 35.0,
    "tests/test_fpga_managed_flows.py": 30.0,
    "tests/test_rvv_ci.py": 30.0,
    "tests/test_native_sim.py": 25.0,
    "tests/test_demo_show.py": 21.0,
}

# Large untouched files whose module-scoped fixtures are verified cheap/isolated
# enough to shard safely across workers when running targeted subsets.
SHARDABLE_MODULE_FIXTURE_FILES: frozenset[str] = frozenset(
    {
        "tests/test_ci_sim_reuse.py",
        "tests/test_smp_order.py",
    }
)

# Minimum single-file estimated weight (seconds) to justify sharding when the
# outer suite already has plenty of files to saturate all workers.
FULL_SUITE_SHARD_MIN_WEIGHT = 240.0

SMALL_FILE_NODE_LIMIT = 24
SMALL_FILE_BATCH_SIZE = 10


@dataclass(frozen=True)
class WorkUnit:
    """One scheduled pytest invocation (a file, file batch, or file shard)."""

    label: str
    files: tuple[str, ...]
    nodes: tuple[str, ...]
    slots: int
    weight: float
    shard_only: bool = False


def available_cpus() -> int:
    """Return the usable CPU count inside the current container or host."""
    env_cores = environment_worker_count("NUMBER_OF_CPU_CORES")
    if env_cores:
        return env_cores
    process_cpus = getattr(os, "process_cpu_count", None)
    if process_cpus is not None:
        count = process_cpus()
        if count:
            return count
    try:
        return len(os.sched_getaffinity(0)) or 1
    except AttributeError:
        return os.cpu_count() or 1


def extract_pytest_args(command: Sequence[str]) -> list[str]:
    """Accept ``pytest ...``, ``python3 -m pytest ...``, or raw pytest args."""
    args = list(command)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        raise ValueError("missing pytest command or arguments")
    if Path(args[0]).name == "pytest":
        return args[1:]
    if (
        len(args) >= 3
        and Path(args[0]).name.startswith("python")
        and args[1] == "-m"
        and args[2] == "pytest"
    ):
        return args[3:]
    return args


_VALUE_OPTIONS = {
    "-c",
    "-k",
    "-m",
    "-o",
    "-p",
    "-r",
    "-W",
    "--assert",
    "--basetemp",
    "--capture",
    "--code-highlight",
    "--color",
    "--confcutdir",
    "--config-file",
    "--deselect",
    "--doctest-glob",
    "--doctest-report",
    "--durations",
    "--durations-min",
    "--ignore",
    "--ignore-glob",
    "--import-mode",
    "--junit-prefix",
    "--junit-xml",
    "--junitprefix",
    "--junitxml",
    "--last-failed-no-failures",
    "--lfnf",
    "--log-auto-indent",
    "--log-cli-date-format",
    "--log-cli-format",
    "--log-cli-level",
    "--log-date-format",
    "--log-disable",
    "--log-file",
    "--log-file-date-format",
    "--log-file-format",
    "--log-file-level",
    "--log-file-mode",
    "--log-format",
    "--log-level",
    "--maxfail",
    "--override-ini",
    "--pastebin",
    "--pdbcls",
    "--pythonwarnings",
    "--rootdir",
    "--show-capture",
    "--tb",
    "--verbosity",
}


def split_pytest_args(pytest_args: Sequence[str]) -> tuple[list[str], list[str]]:
    """Separate pytest option flags from positional file/directory targets."""
    options: list[str] = []
    targets: list[str] = []
    idx = 0
    positional_only = False
    while idx < len(pytest_args):
        arg = pytest_args[idx]
        if positional_only:
            targets.append(arg)
            idx += 1
            continue
        if arg == "--":
            positional_only = True
            idx += 1
            continue
        if arg.startswith("-"):
            options.append(arg)
            if arg in _VALUE_OPTIONS and idx + 1 < len(pytest_args):
                options.append(pytest_args[idx + 1])
                idx += 2
            else:
                idx += 1
        else:
            targets.append(arg)
            idx += 1
    return options, targets


def _strip_reporting_flags(args: Sequence[str]) -> list[str]:
    """Remove output-only flags that distort --collect-only or worker runs."""
    cleaned: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        if arg == "--":
            cleaned.extend((arg, *remaining))
            break
        if arg in ("-v", "--verbose", "-vv", "-s"):
            continue
        if arg == "--durations":
            next(remaining, None)
            continue
        if arg.startswith("--durations="):
            continue
        cleaned.append(arg)
        if arg in _VALUE_OPTIONS:
            value = next(remaining, None)
            if value is not None:
                cleaned.append(value)
    return cleaned


@dataclass(frozen=True)
class _FileHints:
    """Static AST scheduling hints extracted from a test file without importing it."""

    has_broad_fixture: bool
    cpu_slots: int | None = None
    weight: float | None = None
    shardable: bool = False


def _inspect_test_file(file_path: Path) -> _FileHints:
    """Inspect a test file's AST for broad fixtures and declarative FAST_PYTHON_* hints."""
    if not file_path.is_file():
        return _FileHints(has_broad_fixture=True)
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return _FileHints(has_broad_fixture=True)

    cpu_slots: int | None = None
    weight: float | None = None
    shardable = False
    for stmt in tree.body:
        target_name: str | None = None
        value_node: ast.expr | None = None
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
            value_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
            value_node = stmt.value
        if target_name is None or not isinstance(value_node, ast.Constant):
            continue
        val = value_node.value
        if (
            target_name == "FAST_PYTHON_CPU_SLOTS"
            and isinstance(val, int)
            and not isinstance(val, bool)
            and val >= 1
        ):
            cpu_slots = val
        elif (
            target_name == "FAST_PYTHON_WEIGHT"
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
            and val > 0
        ):
            weight = float(val)
        elif target_name == "FAST_PYTHON_SHARDABLE" and isinstance(val, bool):
            shardable = val

    has_broad = False
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            func = dec.func
            is_fixture = (isinstance(func, ast.Name) and func.id == "fixture") or (
                isinstance(func, ast.Attribute) and func.attr == "fixture"
            )
            if not is_fixture:
                continue
            for kw in dec.keywords:
                if (
                    kw.arg == "scope"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value in ("module", "package", "session")
                ):
                    has_broad = True
                    break
            if has_broad:
                break
        if has_broad:
            break
    return _FileHints(
        has_broad_fixture=has_broad,
        cpu_slots=cpu_slots,
        weight=weight,
        shardable=shardable,
    )


def _file_shards(
    file_path: str, nodes: list[str], num_shards: int, weight: float
) -> list[WorkUnit]:
    """Balance elaborations independently and keep shared trace fixtures together."""
    shards: list[list[str]] = [[] for _ in range(num_shards)]
    if file_path == ZVVM_FILE:
        # Filtering or reordering the selection must not concentrate the
        # expensive cases. Preserve collection order within each shard.
        counts: Counter[bool] = Counter()
        for nodeid in nodes:
            guard = ZVVM_GUARD in nodeid
            shards[counts[guard] % num_shards].append(nodeid)
            counts[guard] += 1
    elif file_path == "tests/test_smp_order.py":
        # Keep the two trace-module fixture tests in shard 0 so their module
        # fixture builds only once, and balance the rest round-robin.
        trace_nodes: list[str] = []
        rest_nodes: list[str] = []
        for nodeid in nodes:
            if "::test_trace_module_" in nodeid:
                trace_nodes.append(nodeid)
            else:
                rest_nodes.append(nodeid)
        shards[0].extend(trace_nodes)
        for idx, nodeid in enumerate(rest_nodes):
            shards[idx % num_shards].append(nodeid)
    else:
        for idx, nodeid in enumerate(nodes):
            shards[idx % num_shards].append(nodeid)
    shards = [shard for shard in shards if shard]
    return [
        WorkUnit(
            label=f"{file_path}#shard{idx}/{len(shards)}",
            files=(file_path,),
            nodes=tuple(shard),
            slots=1,
            weight=weight / len(shards),
            shard_only=True,
        )
        for idx, shard in enumerate(shards, 1)
    ]


def plan_work_units(
    nodes: Sequence[str],
    workers: int,
    *,
    root: Path = ROOT,
    outside_files: dict[str, str] | None = None,
    shard_threshold: int | None = None,
    batch_small_files: bool = True,
) -> list[WorkUnit]:
    """Partition collected pytest node IDs into balanced, slot-aware WorkUnits."""
    by_file: dict[str, list[str]] = defaultdict(list)
    file_order: list[str] = []
    for nodeid in nodes:
        file_key = nodeid.split("::", 1)[0]
        if outside_files and nodeid in outside_files:
            file_key = outside_files[nodeid]
        if file_key not in by_file:
            file_order.append(file_key)
        by_file[file_key].append(nodeid)

    units: list[WorkUnit] = []
    small_files: list[str] = []
    # When outer file-level parallelism already saturates all workers (e.g. a
    # full suite), running each file on 1 slot avoids idle-tail waste from
    # multi-slot exclusivity and avoids duplicating fixture/import setup across
    # unnecessary shards. Targeted small invocations still use multi-slot and
    # aggressive sharding so individual heavy files finish quickly.
    outer_saturated = workers > 1 and len(file_order) >= workers * 4
    threshold = shard_threshold if shard_threshold is not None else 120

    for file_key in file_order:
        file_nodes = by_file[file_key]
        if (
            file_key == ZVVM_FILE
            and workers > 1
            and (shard_threshold is None or 0 < threshold <= len(file_nodes))
        ):
            # The module fixture elaborates only the selected flag vectors.
            # Limit work per invocation even when shards outnumber workers.
            guards = sum(ZVVM_GUARD in node for node in file_nodes)
            if guards > GUARDS_PER_SHARD:
                count = (guards + GUARDS_PER_SHARD - 1) // GUARDS_PER_SHARD
                weight = MULTICORE_FILE_SLOTS[file_key][1]
                units.extend(_file_shards(file_key, file_nodes, count, weight))
                continue

        hints = _inspect_test_file(root / file_key)
        multi_slots: int | None = None
        multi_weight: float | None = None
        if hints.cpu_slots is not None and hints.cpu_slots > 1:
            multi_slots = hints.cpu_slots
            multi_weight = (
                hints.weight
                if hints.weight is not None
                else FILE_WEIGHT_HINTS.get(file_key, max(30.0, len(file_nodes) * 0.5))
            )
        elif file_key in MULTICORE_FILE_SLOTS:
            multi_slots, multi_weight = MULTICORE_FILE_SLOTS[file_key]

        if multi_slots is not None and multi_weight is not None:
            slots = 1 if outer_saturated else max(1, min(workers, multi_slots))
            units.append(
                WorkUnit(
                    label=file_key,
                    files=(file_key,),
                    nodes=tuple(file_nodes),
                    slots=slots,
                    weight=multi_weight,
                    shard_only=False,
                )
            )
            continue

        base_weight = (
            hints.weight
            if hints.weight is not None
            else FILE_WEIGHT_HINTS.get(file_key, max(1.0, len(file_nodes) * 0.15))
        )
        can_shard = (
            workers > 1
            and threshold > 0
            and len(file_nodes) >= threshold
            and (not outer_saturated or base_weight >= FULL_SUITE_SHARD_MIN_WEIGHT)
            and (
                hints.shardable
                or file_key in SHARDABLE_MODULE_FIXTURE_FILES
                or not hints.has_broad_fixture
            )
        )
        if can_shard:
            if outer_saturated:
                num_shards = min(workers, max(2, int(base_weight // 150.0) + 1))
            else:
                num_shards = min(workers, max(2, len(file_nodes) // threshold))
                if base_weight >= 50.0:
                    num_shards = min(workers, max(num_shards, workers))
            units.extend(_file_shards(file_key, file_nodes, num_shards, base_weight))
            continue

        small_limit = (
            min(SMALL_FILE_NODE_LIMIT, threshold - 1)
            if threshold > 0
            else SMALL_FILE_NODE_LIMIT
        )
        if (
            batch_small_files
            and hints.weight is None
            and file_key not in FILE_WEIGHT_HINTS
            and len(file_nodes) <= small_limit
        ):
            small_files.append(file_key)
        else:
            units.append(
                WorkUnit(
                    label=file_key,
                    files=(file_key,),
                    nodes=tuple(file_nodes),
                    slots=1,
                    weight=base_weight,
                    shard_only=False,
                )
            )

    # Pack tiny files into small deterministic batches to cut Python startup cost.
    small_files.sort()
    for batch_idx in range(0, len(small_files), SMALL_FILE_BATCH_SIZE):
        batch = small_files[batch_idx : batch_idx + SMALL_FILE_BATCH_SIZE]
        batch_nodes: list[str] = []
        for file_key in batch:
            batch_nodes.extend(by_file[file_key])
        label = (
            batch[0]
            if len(batch) == 1
            else f"batch-{batch_idx // SMALL_FILE_BATCH_SIZE + 1} ({len(batch)} files)"
        )
        units.append(
            WorkUnit(
                label=label,
                files=tuple(batch),
                nodes=tuple(batch_nodes),
                slots=1,
                weight=max(1.0, len(batch_nodes) * 0.15 + len(batch) * 0.2),
                shard_only=False,
            )
        )

    # Order multi-slot units first (largest slot requirement first so they start
    # immediately at t=0 without idling cores), then descending weight, then label.
    units.sort(key=lambda u: (-u.slots, -u.weight, u.label))
    return units


def _collect_nodes(
    pytest_args: Sequence[str],
    env: dict[str, str],
    cwd: Path,
    tmp_dir: Path,
) -> tuple[int, list[str], Path, dict[str, str], str]:
    """Collect the exact pytest node list and its resolved root directory."""
    collect_args = _strip_reporting_flags(pytest_args)
    col_file = tmp_dir / "collected_nodes.json"
    col_env = env.copy()
    col_env[COLLECTION_ENV] = str(col_file)
    col_env.pop(SHARD_NODES_ENV, None)
    col_env.pop(RESULTS_ENV, None)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "ci_fast_python",
        *collect_args,
    ]
    result = subprocess.run(
        cmd,
        cwd=cwd,
        env=col_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        return result.returncode, [], cwd, {}, combined
    if not col_file.is_file():
        return (
            1,
            [],
            cwd,
            {},
            combined + "\nERROR: collection plugin wrote no node list\n",
        )
    collected = json.loads(col_file.read_text(encoding="utf-8"))
    nodes: list[str] = collected["nodes"]
    if len(nodes) != len(set(nodes)):
        return 1, [], cwd, {}, combined + "\nERROR: duplicate node IDs collected\n"
    return 0, nodes, Path(collected["rootdir"]), collected["outside"], combined


def _select_next_unit(pending: list[WorkUnit], free_slots: int) -> int | None:
    """Choose the highest-priority pending unit that fits in free_slots."""
    for idx, unit in enumerate(pending):
        if unit.slots <= free_slots:
            return idx
    return None


def _run_unit(
    unit_idx: int,
    unit: WorkUnit,
    option_args: Sequence[str],
    base_env: dict[str, str],
    cwd: Path,
    file_base: Path,
    run_tmp: Path,
) -> dict[str, Any]:
    """Execute one WorkUnit in an isolated subprocess and parse its JSONL results."""
    unit_tmp = run_tmp / f"u{unit_idx}"
    unit_home = unit_tmp / "home"
    unit_home.mkdir(parents=True, exist_ok=True)
    results_file = run_tmp / f"u{unit_idx}_results.jsonl"

    w_env = base_env.copy()
    w_env.pop(COLLECTION_ENV, None)
    w_env[RESULTS_ENV] = str(results_file)
    w_env[INNER_WORKERS_ENV] = str(unit.slots)
    w_env["TMPDIR"] = str(unit_tmp)
    w_env["TEMP"] = str(unit_tmp)
    w_env["TMP"] = str(unit_tmp)
    if "PYTHONUSERBASE" not in w_env:
        user_base = site.getuserbase()
        if user_base:
            w_env["PYTHONUSERBASE"] = user_base
    w_env["HOME"] = str(unit_home)
    w_env["XDG_CACHE_HOME"] = str(unit_tmp / "cache")
    w_env["XDG_CONFIG_HOME"] = str(unit_tmp / "config")

    if unit.shard_only:
        shard_file = run_tmp / f"u{unit_idx}_nodes.json"
        shard_file.write_text(json.dumps(list(unit.nodes)), encoding="utf-8")
        w_env[SHARD_NODES_ENV] = str(shard_file)
    else:
        w_env.pop(SHARD_NODES_ENV, None)

    worker_opts = _strip_reporting_flags(option_args)
    # Use the file that produced the node ID even if cwd contains a namesake.
    target_files = [
        str(file_base / f) if (file_base / f).is_file() else f for f in unit.files
    ]
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        *worker_opts,
        f"--rootdir={file_base}",
        "-p",
        "no:cacheprovider",
        "-p",
        "ci_fast_python",
        "-q",
        "--no-header",
        "--tb=short",
        "--",
        *target_files,
    ]
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=w_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    elapsed = time.monotonic() - t0
    combined = (proc.stdout or "") + (proc.stderr or "")

    records: list[dict[str, Any]] = []
    parse_errors: list[str] = []
    if results_file.is_file():
        for lineno, line in enumerate(
            results_file.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                parse_errors.append(f"{results_file.name}:{lineno}: {exc}")

    return {
        "label": unit.label,
        "files": list(unit.files),
        "slots": unit.slots,
        "expected_nodes": len(unit.nodes),
        "returncode": proc.returncode,
        "seconds": round(elapsed, 3),
        "records": records,
        "parse_errors": parse_errors,
        "output": combined,
    }


def run_fast_python_parallel(
    workers: int,
    command: Sequence[str],
    *,
    report_json: str | None = None,
    shard_threshold: int | None = None,
    batch_small_files: bool = True,
    cwd: Path | None = None,
) -> int:
    """Collect pytest nodes and execute all work units concurrently with full parity checks."""
    pytest_args = extract_pytest_args(command)
    option_args, _targets = split_pytest_args(pytest_args)
    run_cwd = (cwd or ROOT).resolve()
    workers = available_cpus() if workers <= 0 else max(1, workers)

    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    tests_str = str(TESTS)
    if tests_str not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = (
            f"{tests_str}{os.pathsep}{existing_pp}" if existing_pp else tests_str
        )

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="frost_fastpy_") as tmp_root:
        tmp_dir = Path(tmp_root)
        collect_t0 = time.monotonic()
        collect_rc, nodes, file_base, outside, collect_out = _collect_nodes(
            pytest_args, env, run_cwd, tmp_dir
        )
        collect_s = time.monotonic() - collect_t0
        if collect_rc != 0:
            sys.stdout.write(collect_out)
            sys.stdout.flush()
            return collect_rc
        if not nodes:
            sys.stdout.write(collect_out)
            sys.stdout.flush()
            return 5

        units = plan_work_units(
            nodes,
            workers,
            root=file_base,
            outside_files=outside,
            shard_threshold=shard_threshold,
            batch_small_files=batch_small_files,
        )
        print(
            f"Fast Python parallel: collected {len(nodes)} tests into "
            f"{len(units)} unit(s) in {collect_s:.2f}s (workers={workers})",
            flush=True,
        )

        pending = list(units)
        unit_results: list[dict[str, Any]] = []
        worker_errors: list[str] = []
        next_idx = 0
        used_slots = 0
        cond = threading.Condition()
        print_lock = threading.Lock()
        active_threads: list[threading.Thread] = []

        def launch_unit(u_idx: int, unit: WorkUnit) -> None:
            nonlocal used_slots
            try:
                res = _run_unit(
                    u_idx, unit, option_args, env, run_cwd, file_base, tmp_dir
                )
                counts = Counter(r["outcome"] for r in res["records"])
                status = (
                    "PASS"
                    if res["returncode"] == 0
                    else f"FAIL(rc={res['returncode']})"
                )
                with print_lock:
                    print(
                        f"  [{status}] {res['seconds']:6.2f}s  slots={unit.slots}  "
                        f"n={len(res['records']):4d}/{len(unit.nodes):4d}  "
                        f"(pass={counts['passed']} skip={counts['skipped']} "
                        f"fail={counts['failed'] + counts['error']})  {unit.label}",
                        flush=True,
                    )
                with cond:
                    unit_results.append(res)
            except Exception as exc:  # noqa: BLE001
                with cond:
                    worker_errors.append(f"{unit.label}: {exc!r}")
                with print_lock:
                    print(f"  [ERROR] {unit.label}: {exc!r}", flush=True)
            finally:
                with cond:
                    used_slots -= unit.slots
                    cond.notify_all()

        with cond:
            while pending or used_slots > 0:
                launched = False
                while pending:
                    free_slots = workers - used_slots
                    pick = _select_next_unit(pending, free_slots)
                    if pick is None:
                        break
                    unit = pending.pop(pick)
                    u_idx = next_idx
                    next_idx += 1
                    used_slots += unit.slots
                    thread = threading.Thread(
                        target=launch_unit, args=(u_idx, unit), daemon=False
                    )
                    thread.start()
                    active_threads.append(thread)
                    launched = True
                if not launched and (pending or used_slots > 0):
                    cond.wait(timeout=0.5)

        for thread in active_threads:
            thread.join()

        wall_s = time.monotonic() - started
        all_records: list[dict[str, Any]] = []
        parse_errors: list[str] = []
        failed_units: list[dict[str, Any]] = []
        for res in unit_results:
            all_records.extend(res["records"])
            parse_errors.extend(res["parse_errors"])
            if res["returncode"] != 0:
                failed_units.append(res)

        expected_counter = Counter(nodes)
        observed_counter = Counter(
            str(r["nodeid"])
            for r in all_records
            if isinstance(r, dict) and "nodeid" in r
        )
        missing = list((expected_counter - observed_counter).elements())
        extra = list((observed_counter - expected_counter).elements())

        outcome_counts = Counter(r["outcome"] for r in all_records)
        failed_records = [r for r in all_records if r["outcome"] in ("failed", "error")]
        unit_sum_s = sum(float(r["seconds"]) for r in unit_results)

        if failed_units:
            print("\n=== Failed unit outputs ===", flush=True)
            for res in failed_units:
                print(
                    f"\n--- {res['label']} (rc={res['returncode']}, {res['seconds']:.2f}s) ---",
                    flush=True,
                )
                sys.stdout.write(res["output"])
                sys.stdout.flush()

        print(
            f"\n=== Fast Python parallel summary (workers={workers}, "
            f"collect={collect_s:.2f}s, wall={wall_s:.2f}s, "
            f"unit_sum={unit_sum_s:.2f}s) ===",
            flush=True,
        )
        print("Slowest units:", flush=True)
        for res in sorted(unit_results, key=lambda r: -float(r["seconds"]))[:15]:
            print(
                f"  {float(res['seconds']):7.2f}s  slots={res['slots']}  "
                f"rc={res['returncode']}  n={res['expected_nodes']:4d}  {res['label']}",
                flush=True,
            )
        summary_parts = [
            f"{outcome_counts[k]} {k}"
            for k in ("passed", "failed", "error", "skipped", "xfailed", "xpassed")
            if outcome_counts[k]
        ]
        skip_reasons = Counter(
            str(r.get("skip_reason") or "no reason recorded")
            for r in all_records
            if r["outcome"] == "skipped"
        )
        if missing:
            summary_parts.append(f"{len(missing)} missing")
        if extra:
            summary_parts.append(f"{len(extra)} extra")
        print(
            f"Summary: {', '.join(summary_parts) or 'no tests'} "
            f"(collected={len(nodes)})",
            flush=True,
        )
        for reason, count in sorted(skip_reasons.items()):
            print(f"Skipped {count} test(s): {reason}", flush=True)

        if report_json:
            payload = {
                "workers": workers,
                "collect_seconds": round(collect_s, 3),
                "wall_seconds": round(wall_s, 3),
                "unit_sum_seconds": round(unit_sum_s, 3),
                "collected": len(nodes),
                "counts": dict(outcome_counts),
                "skip_reasons": dict(sorted(skip_reasons.items())),
                "missing": missing,
                "extra": extra,
                "units": [
                    {
                        "label": r["label"],
                        "files": r["files"],
                        "slots": r["slots"],
                        "expected_nodes": r["expected_nodes"],
                        "reported_nodes": len(r["records"]),
                        "returncode": r["returncode"],
                        "seconds": r["seconds"],
                    }
                    for r in sorted(unit_results, key=lambda x: -float(x["seconds"]))
                ],
            }
            target = Path(report_json)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )

        ok = True
        if failed_units:
            print(
                f"ERROR: {len(failed_units)} unit(s) exited non-zero: "
                f"{[r['label'] for r in failed_units[:10]]}",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        if failed_records:
            print(
                f"ERROR: {len(failed_records)} test(s) failed or errored",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        if missing:
            print(
                f"ERROR: {len(missing)} collected test(s) did not report completion: "
                f"{missing[:10]}",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        if extra:
            print(
                f"ERROR: {len(extra)} unexpected or duplicate test completion(s): "
                f"{extra[:10]}",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        if parse_errors:
            print(
                f"ERROR: malformed result record(s): {parse_errors[:5]}",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        if worker_errors:
            print(
                f"ERROR: worker exception(s): {worker_errors[:5]}",
                file=sys.stderr,
                flush=True,
            )
            ok = False
        return 0 if ok else 1


# ---------------------------------------------------------------------------
# Pytest plugin hooks (active only when loaded with -p ci_fast_python)
# ---------------------------------------------------------------------------


class _FastPythonResultRecorder:
    """Record per-node outcomes to a unit-local JSONL file without stdout parsing."""

    def __init__(self, results_path: Path) -> None:
        self.results_path = results_path
        self._pending: dict[str, dict[str, Any]] = {}

    def _emit(self, nodeid: str) -> None:
        entry = self._pending.pop(nodeid, None)
        if entry is None:
            return
        with self.results_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")

    def pytest_runtest_logreport(self, report: Any) -> None:
        """Accumulate setup/call/teardown phases and emit one record per node."""
        nodeid = str(report.nodeid)
        entry = self._pending.setdefault(
            nodeid,
            {
                "nodeid": nodeid,
                "outcome": "passed",
                "seconds": 0.0,
            },
        )
        entry["seconds"] = round(
            float(entry["seconds"]) + float(getattr(report, "duration", 0.0)), 6
        )
        wasxfail = getattr(report, "wasxfail", None) is not None
        skip_reason = ""
        if report.skipped and not wasxfail:
            longrepr = getattr(report, "longrepr", None)
            if isinstance(longrepr, tuple) and len(longrepr) >= 3:
                skip_reason = str(longrepr[2]).removeprefix("Skipped: ").strip()
            elif longrepr:
                skip_reason = str(longrepr).removeprefix("Skipped: ").strip()
        if report.when == "setup":
            if report.failed:
                entry["outcome"] = "error"
            elif report.skipped:
                entry["outcome"] = "xfailed" if wasxfail else "skipped"
                if skip_reason:
                    entry["skip_reason"] = skip_reason
        elif report.when == "call":
            if report.failed:
                entry["outcome"] = "failed"
            elif report.skipped:
                entry["outcome"] = "xfailed" if wasxfail else "skipped"
                if skip_reason:
                    entry["skip_reason"] = skip_reason
            elif report.passed and wasxfail:
                entry["outcome"] = "xpassed"
        elif report.when == "teardown":
            if report.failed:
                entry["outcome"] = "error"
            self._emit(nodeid)

    def pytest_sessionfinish(self, session: Any) -> None:
        """Record an error for any node that did not complete teardown."""
        del session
        for nodeid, entry in list(self._pending.items()):
            entry["outcome"] = "error"
            self._emit(nodeid)


def pytest_configure(config: Any) -> None:
    """Register the JSONL outcome recorder when invoked by ci_fast_python."""
    raw = os.environ.get(RESULTS_ENV, "").strip()
    if raw:
        config.pluginmanager.register(
            _FastPythonResultRecorder(Path(raw)),
            name="frost_ci_fast_python_recorder",
        )


def pytest_collection_modifyitems(items: list[Any]) -> None:
    """Restrict a sharded worker to its assigned exact node IDs."""
    raw = os.environ.get(SHARD_NODES_ENV, "").strip()
    if not raw:
        return
    allowed_list: list[str] = json.loads(Path(raw).read_text(encoding="utf-8"))
    allowed = set(allowed_list)
    kept = [item for item in items if item.nodeid in allowed]
    kept_ids = {item.nodeid for item in kept}
    if kept_ids != allowed:
        missing = sorted(allowed - kept_ids)[:10]
        raise RuntimeError(
            f"shard collection mismatch: missing {len(allowed - kept_ids)} node(s): {missing}"
        )
    items[:] = kept


def pytest_collection_finish(session: Any) -> None:
    """Export collected node IDs and their root during initial collection."""
    raw = os.environ.get(COLLECTION_ENV, "").strip()
    if raw:
        collected = {
            "rootdir": str(session.config.rootpath),
            "nodes": [item.nodeid for item in session.items],
            # A file outside --rootdir can produce an ID such as ::test_x.
            # Preserve its real path separately so reporting keeps the exact ID.
            "outside": {
                item.nodeid: str(item.path)
                for item in session.items
                if item.nodeid.startswith("::")
            },
        }
        Path(raw).write_text(json.dumps(collected), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and run the Fast Python parallel runner."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-j",
        "--workers",
        type=int,
        default=min(4, available_cpus()),
        help="Number of concurrent worker slots (0 = auto-detect available CPUs).",
    )
    parser.add_argument(
        "--report-json",
        default=None,
        help="Optional path to write a JSON summary report.",
    )
    parser.add_argument(
        "--shard-threshold",
        type=int,
        help="Minimum collected nodes per file for sharding (default 120, "
        "or five for Zvvm elaborations, 0 disables).",
    )
    parser.add_argument(
        "--no-batch-small-files",
        action="store_true",
        help="Disable batching of small test files into shared worker invocations.",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        return run_fast_python_parallel(
            args.workers,
            args.command,
            report_json=args.report_json,
            shard_threshold=args.shard_threshold,
            batch_small_files=not args.no_batch_small_files,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
