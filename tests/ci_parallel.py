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

"""Run independent formal, cocotb, or TestRIG tasks concurrently across runner cores.

The container image omits pytest-xdist, so CI uses this module to dispatch
collected pytest nodes (or standalone commands) dynamically across a bounded
pool of worker processes, ordered longest-first by recorded duration budgets.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from ci_formal import (  # noqa: E402
    FORMAL_MEMORY_BUDGET_BYTES as DEFAULT_FORMAL_MEMORY_BUDGET_BYTES,
)
from ci_formal_memory import RECORDS_ENV  # noqa: E402
from ci_reuse import RECORD_NAME, write_formal_selection  # noqa: E402


def available_cpus() -> int:
    """Return the usable CPU count inside the current container or host."""
    env_cores = os.environ.get("NUMBER_OF_CPU_CORES", "").strip()
    if env_cores.isdigit() and int(env_cores) >= 1:
        return int(env_cores)
    process_cpus = getattr(os, "process_cpu_count", None)
    if process_cpus is not None:
        count = process_cpus()
        if count:
            return count
    try:
        return len(os.sched_getaffinity(0)) or 1
    except AttributeError:
        return os.cpu_count() or 1


def _strip_pytest_reporting_flags(args: list[str]) -> list[str]:
    """Strip output-only flags when running --collect-only."""
    cleaned: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in ("-v", "--verbose", "-vv", "-s"):
            continue
        if arg == "--durations":
            skip_next = True
            continue
        if arg.startswith("--durations="):
            continue
        cleaned.append(arg)
    return cleaned


def _collect_pytest_nodes(
    pytest_args: list[str], env: dict[str, str]
) -> tuple[int, list[str], str]:
    """Ask pytest for its exact selection. Workers must collect the same IDs."""
    collect_args = _strip_pytest_reporting_flags(pytest_args)
    with tempfile.TemporaryDirectory(prefix="frost_collection_") as tmp:
        path = Path(tmp) / "nodes.json"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                *collect_args,
                "--collect-only",
                "-q",
                "-p",
                "ci_parallel_worker",
            ],
            cwd=ROOT,
            env={
                **env,
                "FROST_PARALLEL_COLLECTION": str(path),
                "PYTHONPATH": f"{TESTS}:{env.get('PYTHONPATH', '')}",
            },
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        combined = (result.stdout or "") + (result.stderr or "")
        if result.returncode:
            return result.returncode, [], combined
        nodes = json.loads(path.read_text())
        if not nodes or len(nodes) != len(set(nodes)):
            return 1, [], combined + "Missing or duplicate pytest IDs\n"
        return 0, nodes, combined


def _formal_duration_estimates() -> dict[str, float]:
    """Load recorded per-node formal durations for longest-first ordering."""
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    try:
        from ci_formal import load_formal_budgets

        fixture = load_formal_budgets()
        return {
            node: float(record["seconds"])
            for node, record in fixture.get("measurements", {}).items()
            if isinstance(record.get("seconds"), (int, float))
        }
    except Exception:
        return {}


def _formal_memory_peaks() -> dict[str, int]:
    """Load recorded per-node formal memory peaks (bytes) for memory scheduling.

    Missing or unreadable fixtures return an empty mapping so every formal task
    falls back to running alone rather than risking an out-of-memory kill.
    """
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    try:
        from ci_formal import load_formal_budgets, recorded_memory_peak_bytes

        fixture = load_formal_budgets()
        peaks: dict[str, int] = {}
        for node, record in fixture.get("measurements", {}).items():
            peak = recorded_memory_peak_bytes(record)
            if peak is not None:
                peaks[node] = peak
        return peaks
    except Exception as exc:
        print(
            f"WARNING: failed to load formal memory peaks ({exc!r}); "
            "unrecorded tasks will run alone",
            file=sys.stderr,
            flush=True,
        )
        return {}


def _cocotb_duration_estimates(mem_config: str) -> dict[str, float]:
    """Load recorded per-test cocotb durations keyed by test name."""
    estimates: dict[str, float] = {}
    rp_file = TESTS / "fixtures" / "ci_real_program_budgets.json"
    if rp_file.is_file():
        try:
            data = json.loads(rp_file.read_text())
            for name, seconds in (
                data.get("case_seconds", {}).get(mem_config, {}).items()
            ):
                estimates[name] = float(seconds)
        except Exception:
            pass
    unit_file = TESTS / "fixtures" / "ci_unit_budgets.json"
    if unit_file.is_file():
        try:
            data = json.loads(unit_file.read_text())
            for name, seconds in data.get("case_seconds", {}).items():
                estimates[name] = float(seconds)
        except Exception:
            pass
    return estimates


def _cocotb_memory_peaks(nodes: list[str]) -> dict[str, int | None]:
    """Load recorded per-node cocotb memory peaks (bytes) for memory scheduling.

    Resolves each collected test's ``case_memory_peak_bytes`` override first,
    then ``toplevel_memory_peak_bytes`` for its ``hdl_toplevel_module`` from
    ``tests/fixtures/ci_unit_budgets.json``. Missing or unreadable entries map
    to ``None`` so unrecorded cocotb tasks run alone.
    """
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    unit_file = TESTS / "fixtures" / "ci_unit_budgets.json"
    try:
        data = json.loads(unit_file.read_text())
        from test_run_cocotb import TEST_REGISTRY
    except Exception as exc:
        print(
            f"WARNING: failed to load cocotb memory peaks ({exc!r}); "
            "unrecorded tasks will run alone",
            file=sys.stderr,
            flush=True,
        )
        return {node: None for node in nodes}

    case_peaks = data.get("case_memory_peak_bytes", {})
    top_peaks = data.get("toplevel_memory_peak_bytes", {})
    resolved: dict[str, int | None] = {}
    for node in nodes:
        name = _node_test_name(node)
        raw = case_peaks.get(name)
        if raw is None:
            cfg = TEST_REGISTRY.get(name)
            if cfg is not None:
                raw = top_peaks.get(cfg.hdl_toplevel_module)
        if isinstance(raw, dict):
            raw = raw.get("bytes")
        if type(raw) is int and raw > 0:
            resolved[node] = raw
        else:
            resolved[node] = None
    return resolved


def _node_test_name(nodeid: str) -> str:
    """Extract parametrized test name from a node ID like ...[name]."""
    if "[" in nodeid and nodeid.endswith("]"):
        return nodeid.rsplit("[", 1)[-1][:-1]
    return nodeid


def _order_longest_first(
    items: list[str], estimates: dict[str, float], *, by_test_name: bool = False
) -> list[str]:
    """Order items by descending estimated duration, with deterministic tie-breaking."""
    return sorted(
        items,
        key=lambda item: (
            -estimates.get(_node_test_name(item) if by_test_name else item, 0.0),
            item,
        ),
    )


def _local_model_stats(
    test_names: list[str], env: dict[str, str]
) -> tuple[set[str], int]:
    """Return (keys shared by >=2 tests, count of distinct model configs)."""
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    try:
        from ci_sim_models import group, settings
        from test_run_cocotb import DDR_TIER_EXCLUDE, TEST_REGISTRY
    except Exception:
        return set(), len(test_names) or 1

    mem_config = env.get("FROST_COCOTB_MEM_CONFIG", "bram")
    counts: Counter[str] = Counter()
    for name in test_names:
        if name not in TEST_REGISTRY:
            continue
        if mem_config == "ddr" and name in DDR_TIER_EXCLUDE:
            continue
        config = TEST_REGISTRY[name]
        merged = {**env, **dict(config.extra_env)}
        merged["FROST_VERILATOR_EXTRA_ARGS"] = " ".join(
            (*config.verilator_extra_args, env.get("FROST_VERILATOR_EXTRA_ARGS", ""))
        ).strip()
        counts[group(settings(config.hdl_toplevel_module, merged))] += 1
    shared = {key for key, count in counts.items() if count > 1}
    return shared, max(1, len(counts))


def _cgroup_memory_peak_gib() -> float | None:
    """Return container cgroup peak memory in GiB when available."""
    for candidate in (
        Path("/sys/fs/cgroup/memory.peak"),
        Path("/sys/fs/cgroup/memory/memory.max_usage_in_bytes"),
    ):
        try:
            raw = candidate.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw) / (1024**3)
        except OSError:
            continue
    return None


def _command_label(cmd_idx: int, cmd_str: str) -> str:
    """Format a compact display label for a shell command without failing on quoting."""
    try:
        short = shlex.join(shlex.split(cmd_str)[:6])
    except ValueError:
        short = " ".join(cmd_str.split())[:80]
    return f"cmd[{cmd_idx}]: {short}"


def _stream_pipe(stream: Any, prefix: str, lock: threading.Lock) -> None:
    """Forward lines from a worker subprocess with a stable worker prefix."""
    try:
        for line in stream:
            with lock:
                sys.stdout.write(f"{prefix}{line}")
                sys.stdout.flush()
    finally:
        stream.close()


def _stream_pipe_guarded(
    stream: Any,
    prefix: str,
    lock: threading.Lock,
    errors: list[str],
    errors_lock: threading.Lock,
) -> None:
    """Run _stream_pipe in a background reader thread and record any exception."""
    try:
        _stream_pipe(stream, prefix, lock)
    except Exception as exc:
        with errors_lock:
            errors.append(f"{prefix.strip()} reader error: {exc!r}")
        with lock:
            print(f"{prefix}ERROR: stream reader failed: {exc!r}", flush=True)


def _extract_pytest_args(command: list[str]) -> list[str]:
    """Accept either ``pytest ...`` or ``python3 -m pytest ...`` after ``--``."""
    if not command:
        raise ValueError("missing command after --")
    if Path(command[0]).name == "pytest":
        return command[1:]
    if (
        len(command) >= 3
        and Path(command[0]).name.startswith("python")
        and command[1] == "-m"
        and command[2] == "pytest"
    ):
        return command[3:]
    raise ValueError(f"expected a pytest command after --, got: {command!r}")


def _write_report(
    report_path: str | None,
    mode: str,
    workers: int,
    wall_s: float,
    records: list[dict[str, Any]],
    missing: list[str],
    extra: dict[str, Any] | None = None,
) -> None:
    if not report_path:
        return
    payload: dict[str, Any] = {
        "mode": mode,
        "workers": workers,
        "wall_seconds": round(wall_s, 3),
        "task_sum_seconds": round(sum(r.get("seconds", 0.0) for r in records), 3),
        "tasks": records,
        "missing": missing,
    }
    if extra:
        payload.update(extra)
    target = Path(report_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _print_summary(
    mode: str,
    workers: int,
    wall_s: float,
    records: list[dict[str, Any]],
    missing: list[str],
    *,
    memory_budget_bytes: int | None = None,
    max_scheduled_bytes: int | None = None,
) -> None:
    counts = Counter(r["outcome"] for r in records)
    task_sum = sum(float(r.get("seconds", 0.0)) for r in records)
    peak_gib = _cgroup_memory_peak_gib()
    notes: list[str] = []
    if memory_budget_bytes and max_scheduled_bytes is not None:
        notes.append(
            f"scheduled peak {max_scheduled_bytes / 1e9:.2f}/"
            f"{memory_budget_bytes / 1e9:.2f} GB"
        )
    if peak_gib is not None:
        notes.append(f"cgroup peak {peak_gib:.2f} GiB")
    peak_note = (", " + ", ".join(notes)) if notes else ""
    print(
        f"\n=== Parallel {mode} summary ({workers} workers, wall {wall_s:.2f}s, "
        f"task sum {task_sum:.2f}s{peak_note}) ===",
        flush=True,
    )
    print("Slowest durations:", flush=True)
    for rec in sorted(records, key=lambda r: -float(r.get("seconds", 0.0))):
        mem_parts: list[str] = []
        cg = rec.get("cgroup_peak_bytes")
        rss = rec.get("rss_peak_bytes")
        if type(cg) is int and cg > 0:
            mem_parts.append(f"cgroup_peak={cg / 1e9:.2f}GB")
        if type(rss) is int and rss > 0:
            mem_parts.append(f"rss_peak={rss / 1e9:.2f}GB")
        mem_note = ("  " + " ".join(mem_parts)) if mem_parts else ""
        print(
            f"  {float(rec['seconds']):8.2f}s  [{rec['outcome']:7s}]{mem_note}  {rec['nodeid']}",
            flush=True,
        )
    parts = [
        f"{counts[k]} {k}"
        for k in ("passed", "failed", "error", "skipped")
        if counts[k]
    ]
    if missing:
        parts.append(f"{len(missing)} missing")
    print("Summary: " + (", ".join(parts) or "no tasks"), flush=True)


def check_completions(
    mode: str,
    nodes: list[str],
    records: list[dict[str, Any]],
    memory_records: str | None,
) -> None:
    """Match every collected node with one outcome and any required evidence."""
    passed = [r["nodeid"] for r in records if r["outcome"] == "passed"]
    skipped = [r["nodeid"] for r in records if r["outcome"] == "skipped"]
    if not nodes or Counter(passed + skipped) != Counter(nodes):
        raise ValueError("pytest results do not match the selection")
    if mode == "cocotb":
        allowed: set[str] = set()
        if os.environ.get("FROST_COCOTB_MEM_CONFIG") == "ddr":
            from test_run_cocotb import DDR_TIER_EXCLUDE

            allowed = {n for n in nodes if _node_test_name(n) in DDR_TIER_EXCLUDE}
        if not passed or set(skipped) != allowed:
            raise ValueError(f"No executed tests or unexpected Cocotb skips: {skipped}")
    elif memory_records:
        from ci_formal_memory import load_records
        from ci_reuse import FORMAL_NODE

        # Only test_formal reports marker-backed skips. Mutation controls and
        # the SBY installation check always need a fresh measurement.
        if skipped:
            report = Path(os.environ.get("FROST_REUSE_REPORT", "ci-reuse-report.jsonl"))
            reused = [
                row["test"]
                for line in report.read_text().splitlines()
                if (row := json.loads(line))["status"] == "reused"
                and row["kind"] == "formal"
                and row["key"]
            ]
            tasks = [m[1] for node in skipped if (m := FORMAL_NODE.fullmatch(node))]
            if len(tasks) != len(skipped) or Counter(tasks) != Counter(reused):
                raise ValueError(f"Unexpected formal skips: {skipped}")
        path = Path(memory_records)
        measured = load_records(path) if path.exists() else []
        if Counter(r["task"] for r in measured) != Counter(passed):
            raise ValueError("Memory records do not match freshly passed formal tasks")


def _worker_coverage(env: dict[str, str], index: int) -> None:
    """Keep one launch manifest for all workers below the selected directory."""
    if env.get("FROST_COVERAGE") != "1":
        return
    root = ROOT / (env.get("FROST_COVERAGE_DIR") or "tests/coverage")
    worker = root / f"w{index}"
    worker.mkdir(parents=True, exist_ok=True)
    env["FROST_COVERAGE_ROOT"] = str(root)
    env["FROST_COVERAGE_DIR"] = str(worker)


def run_pytest_parallel(
    mode: str,
    workers: int,
    command: list[str],
    report_json: str | None = None,
    memory_budget_bytes: int | None = None,
    memory_records: str | None = None,
    record_selection: str | None = None,
) -> int:
    """Collect pytest nodes and run them dynamically across persistent workers.

    ``memory_records`` names a JSON-lines file that every worker appends one
    peak-memory record per passed task to (see ``ci_formal_memory``); it keeps
    even a single-worker run on the queue path that measures tasks.
    ``record_selection`` is the job's formal filter for the reuse cache.
    """
    pytest_args = _extract_pytest_args(command)
    workers = max(1, workers)
    reuse_dir = os.environ.get("FROST_REUSE_DIR")
    selection_dir = (
        Path(reuse_dir)
        if mode == "formal" and record_selection is not None and reuse_dir
        else None
    )
    if selection_dir is not None:
        (selection_dir / RECORD_NAME).unlink(missing_ok=True)
    if mode == "formal" and memory_records and shutil.which("sby") is None:
        print("ERROR: CI formal jobs require sby", file=sys.stderr)
        return 1
    if mode == "formal" and memory_budget_bytes is None:
        memory_budget_bytes = DEFAULT_FORMAL_MEMORY_BUDGET_BYTES
    if memory_budget_bytes is not None and memory_budget_bytes <= 0:
        memory_budget_bytes = None
    if (
        mode == "formal"
        and workers == 1
        and not report_json
        and not memory_records
        and selection_dir is None
    ):
        result = subprocess.run(
            [sys.executable, "-m", "pytest", *pytest_args], cwd=ROOT
        )
        return result.returncode

    env = os.environ.copy()
    if memory_records:
        env[RECORDS_ENV] = str(Path(memory_records).resolve())
    else:
        env.pop(RECORDS_ENV, None)
    existing_pp = env.get("PYTHONPATH", "")
    tests_str = str(TESTS)
    if tests_str not in existing_pp.split(":"):
        env["PYTHONPATH"] = f"{tests_str}:{existing_pp}" if existing_pp else tests_str

    collect_env = env.copy()
    if mode == "cocotb":
        # Defer startup-sweep planning until active_workers is known so
        # plan.json records the same parallel-scaled limit as the workers.
        collect_env["FROST_PARALLEL_WORKER_ID"] = "collect"
    collect_rc, nodes, collect_out = _collect_pytest_nodes(pytest_args, collect_env)
    if collect_rc != 0:
        sys.stdout.write(collect_out)
        sys.stdout.flush()
        return collect_rc
    if not nodes:
        sys.stdout.write(collect_out)
        sys.stdout.flush()
        return 5
    if selection_dir is not None and record_selection is not None:
        write_formal_selection(
            ROOT,
            selection_dir,
            env.get("FROST_REUSE_TOOLS_ID", ""),
            record_selection,
            nodes,
        )

    memory_by_node: dict[str, int | None] = {}
    if mode == "formal":
        estimates = _formal_duration_estimates()
        ordered = _order_longest_first(nodes, estimates, by_test_name=False)
        if workers == 1 and memory_records:
            # Measuring one worker preserves pytest order, even with a report.
            ordered = list(nodes)
        if memory_budget_bytes is not None:
            peaks = _formal_memory_peaks()
            memory_by_node = {node: peaks.get(node) for node in ordered}
    else:
        mem_config = env.get("FROST_COCOTB_MEM_CONFIG", "bram")
        estimates = _cocotb_duration_estimates(mem_config)
        ordered = _order_longest_first(nodes, estimates, by_test_name=True)
        if memory_budget_bytes is not None:
            memory_by_node = _cocotb_memory_peaks(ordered)

    active_workers = min(workers, len(ordered))
    env["FROST_PARALLEL_WORKERS"] = str(active_workers)
    if mode == "cocotb" and env.get("FROST_STARTUP_SWEEP") == "1":
        if str(TESTS) not in sys.path:
            sys.path.insert(0, str(TESTS))
        from random_start_sweep import plan_startup_sweeps
        from test_run_cocotb import DDR_TIER_EXCLUDE, TEST_REGISTRY

        mem_config = env.get("FROST_COCOTB_MEM_CONFIG", "bram")
        plan_names = [
            name
            for name in (_node_test_name(node) for node in ordered)
            if name in TEST_REGISTRY
            and not (mem_config == "ddr" and name in DDR_TIER_EXCLUDE)
        ]
        plan_startup_sweeps(plan_names, parallel_workers=active_workers)
    budget_note = ""
    if memory_budget_bytes is not None:
        concurrent_count = sum(
            1
            for node in ordered
            if (pk := memory_by_node.get(node)) is not None
            and 0 < pk <= memory_budget_bytes
        )
        alone_count = len(ordered) - concurrent_count
        budget_note = (
            f" (memory budget {memory_budget_bytes / 1e9:.2f} GB: "
            f"{concurrent_count} concurrent-eligible, {alone_count} alone)"
        )
    print(
        f"Parallel {mode}: {len(ordered)} tasks across {active_workers} worker(s){budget_note}",
        flush=True,
    )

    started = time.monotonic()
    cleanup_paths: list[Path] = []
    run_tag = f"{os.getpid()}_{int(time.time() * 1000) % 1000000}"
    try:
        with tempfile.TemporaryDirectory(prefix=f"frost_par_{mode}_") as queue_tmp:
            queue_dir = Path(queue_tmp)
            initial_state = {
                "pending": ordered,
                "running": {},
                "memory_bytes": memory_by_node,
                "memory_budget_bytes": memory_budget_bytes,
                "max_scheduled_bytes": 0,
                "max_concurrent_workers": 0,
            }
            (queue_dir / "nodes.json").write_text(json.dumps(nodes))
            (queue_dir / "queue.json").write_text(json.dumps(initial_state))
            (queue_dir / "results.jsonl").write_text("")

            lock_dir: Path | None = None
            local_cache_dir: Path | None = None
            shared_local_keys = ""
            per_worker_cores = max(1, available_cpus() // active_workers)

            if mode == "cocotb":
                lock_dir = ROOT / f".ci-cocotb-locks-{run_tag}"
                local_cache_dir = ROOT / f".ci-cocotb-local-{run_tag}"
                lock_dir.mkdir(parents=True, exist_ok=True)
                local_cache_dir.mkdir(parents=True, exist_ok=True)
                cleanup_paths.extend([lock_dir, local_cache_dir])
                test_names = [_node_test_name(n) for n in ordered]
                shared_set, _distinct_models = _local_model_stats(test_names, env)
                if env.get("FROST_SIM_MODELS") == "1":
                    from ci_sim_models import reject_local_cache, seed_local_models

                    try:
                        eligible = seed_local_models(local_cache_dir)
                        if eligible:
                            shared_set = shared_set.union(eligible)
                        else:
                            # A rejected directory may contain damaged requests.
                            local_cache_dir = lock_dir / "cold"
                    except Exception as error:
                        # An unexpected seeding failure must not expose partial
                        # imports, change the queue or suppress worker failures.
                        local_cache_dir = lock_dir / "cold"
                        reject_local_cache(error)
                shared_local_keys = ",".join(sorted(shared_set))
                per_worker_cores = max(1, available_cpus() // active_workers)

            worker_args = _strip_pytest_reporting_flags(pytest_args)
            worker_cmd = [
                sys.executable,
                "-m",
                "pytest",
                *worker_args,
                "-p",
                "ci_parallel_worker",
                "-q",
                "--no-header",
                "--no-summary",
            ]

            print_lock = threading.Lock()
            reader_errors_lock = threading.Lock()
            reader_errors: list[str] = []
            procs: list[tuple[int, subprocess.Popen[str], threading.Thread]] = []
            for idx in range(active_workers):
                w_env = env.copy()
                w_env["FROST_PARALLEL_QUEUE_DIR"] = str(queue_dir)
                w_env["FROST_PARALLEL_WORKER_ID"] = str(idx)
                if mode == "cocotb":
                    # Worker directory sits one level under ROOT so ../verif/...
                    # and ../sw/... relative paths resolve identically to tests/.
                    work_dir = ROOT / f".ci-cocotb-w{idx}-{run_tag}"
                    work_dir.mkdir(parents=True, exist_ok=True)
                    cleanup_paths.append(work_dir)
                    w_env["FROST_COCOTB_WORK_DIR"] = str(work_dir)
                    assert lock_dir is not None and local_cache_dir is not None
                    w_env["FROST_COCOTB_LOCK_DIR"] = str(lock_dir)
                    w_env["FROST_COCOTB_LOCAL_CACHE"] = str(local_cache_dir)
                    w_env["FROST_COCOTB_LOCAL_SHARED_KEYS"] = shared_local_keys
                    w_env.setdefault("FROST_SIM_SCOPE", f"local-{run_tag}")
                    w_env["NUMBER_OF_CPU_CORES"] = str(per_worker_cores)
                    w_env["FROST_PARALLEL_BUILD_CORES"] = str(available_cpus())
                    _worker_coverage(w_env, idx)

                proc = subprocess.Popen(
                    worker_cmd,
                    cwd=ROOT,
                    env=w_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                assert proc.stdout is not None
                reader = threading.Thread(
                    target=_stream_pipe_guarded,
                    args=(
                        proc.stdout,
                        f"[w{idx}] ",
                        print_lock,
                        reader_errors,
                        reader_errors_lock,
                    ),
                    daemon=True,
                )
                reader.start()
                procs.append((idx, proc, reader))

            if str(TESTS) not in sys.path:
                sys.path.insert(0, str(TESTS))
            from ci_parallel_worker import release_worker_slot

            exit_codes: dict[int, int] = {}
            exit_lock = threading.Lock()

            def wait_worker(
                w_idx: int,
                w_proc: subprocess.Popen[str],
                w_reader: threading.Thread,
            ) -> None:
                rc = w_proc.wait()
                w_reader.join()
                # Release any slot held by a hard-exiting worker so surviving
                # workers never block waiting on a dead exclusive task.
                release_worker_slot(queue_dir, str(w_idx))
                with exit_lock:
                    exit_codes[w_idx] = rc

            waiters = [
                threading.Thread(target=wait_worker, args=(idx, proc, reader))
                for idx, proc, reader in procs
            ]
            for waiter in waiters:
                waiter.start()
            for waiter in waiters:
                waiter.join()

            wall_s = time.monotonic() - started
            final_state = json.loads((queue_dir / "queue.json").read_text())
            max_scheduled_bytes = int(final_state.get("max_scheduled_bytes", 0))
            max_concurrent_workers = int(final_state.get("max_concurrent_workers", 0))
            records: list[dict[str, Any]] = []
            parse_errors: list[str] = []
            for lineno, line in enumerate(
                (queue_dir / "results.jsonl")
                .read_text(encoding="utf-8", errors="replace")
                .splitlines(),
                1,
            ):
                if not line.strip():
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    parse_errors.append(f"results.jsonl:{lineno}: {exc}")
            seen = {
                r["nodeid"] for r in records if isinstance(r, dict) and "nodeid" in r
            }
            missing = [node for node in ordered if node not in seen]
            _print_summary(
                mode,
                active_workers,
                wall_s,
                records,
                missing,
                memory_budget_bytes=memory_budget_bytes,
                max_scheduled_bytes=max_scheduled_bytes,
            )
            extra_report: dict[str, Any] = {
                "max_concurrent_workers": max_concurrent_workers,
            }
            if memory_budget_bytes is not None:
                extra_report["memory_budget_bytes"] = memory_budget_bytes
                extra_report["max_scheduled_bytes"] = max_scheduled_bytes
            if mode == "formal":
                from ci_formal import (
                    RIC3_UNAVAILABLE_REASON,
                    ric3_not_run_for_expression,
                )

                selector_expr = record_selection or ""
                if not selector_expr and "-k" in pytest_args:
                    k_idx = pytest_args.index("-k")
                    if k_idx + 1 < len(pytest_args):
                        selector_expr = pytest_args[k_idx + 1]
                ric3_not_run = ric3_not_run_for_expression(selector_expr)
                if ric3_not_run:
                    print(
                        f"Not run ({len(ric3_not_run)} task(s), "
                        f"{RIC3_UNAVAILABLE_REASON}): {', '.join(ric3_not_run)}",
                        flush=True,
                    )
                    extra_report["ric3_not_run"] = ric3_not_run
                    extra_report["ric3_not_run_count"] = len(ric3_not_run)
            _write_report(
                report_json,
                mode,
                active_workers,
                wall_s,
                records,
                missing,
                extra=extra_report,
            )

            failed = [r for r in records if r["outcome"] in ("failed", "error")]
            bad_workers = {idx: rc for idx, rc in exit_codes.items() if rc != 0}
            if missing:
                print(
                    f"ERROR: {len(missing)} collected task(s) did not report completion: {missing[:10]}",
                    file=sys.stderr,
                    flush=True,
                )
            if bad_workers:
                print(
                    f"ERROR: worker exit codes: {bad_workers}",
                    file=sys.stderr,
                    flush=True,
                )
            if reader_errors:
                print(
                    f"ERROR: stream reader failures: {reader_errors}",
                    file=sys.stderr,
                    flush=True,
                )
            if parse_errors:
                print(
                    f"ERROR: malformed result record(s): {parse_errors}",
                    file=sys.stderr,
                    flush=True,
                )
            if failed or missing or bad_workers or reader_errors or parse_errors:
                return 1
            try:
                check_completions(mode, nodes, records, memory_records)
            except (OSError, ValueError) as error:
                print(f"ERROR: {error}", file=sys.stderr)
                return 1
            return 0
    finally:
        for path in cleanup_paths:
            shutil.rmtree(path, ignore_errors=True)


def run_cocotb_names_parallel(
    workers: int,
    test_names: list[str],
    report_json: str | None = None,
) -> int:
    """Run named test_run_cocotb.py tests concurrently across isolated workers."""
    from test_run_cocotb import TEST_REGISTRY

    requested = Counter(test_names)
    repeated = [name for name, count in requested.items() if count > 1]
    unknown = sorted(requested.keys() - TEST_REGISTRY.keys())
    if not requested or repeated or unknown:
        print(
            f"Expected nonempty, unique registry names, repeated {repeated}, unknown {unknown}",
            file=sys.stderr,
        )
        return 2
    workers = max(1, workers)
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    tests_str = str(TESTS)
    if tests_str not in existing_pp.split(":"):
        env["PYTHONPATH"] = f"{tests_str}:{existing_pp}" if existing_pp else tests_str

    mem_config = env.get("FROST_COCOTB_MEM_CONFIG", "bram")
    estimates = _cocotb_duration_estimates(mem_config)
    ordered = _order_longest_first(test_names, estimates, by_test_name=False)
    active_workers = min(workers, len(ordered))
    env["FROST_PARALLEL_WORKERS"] = str(active_workers)

    if env.get("FROST_STARTUP_SWEEP") == "1":
        if str(TESTS) not in sys.path:
            sys.path.insert(0, str(TESTS))
        from random_start_sweep import plan_startup_sweeps

        plan_startup_sweeps(ordered, parallel_workers=active_workers)
    per_worker_cores = max(1, available_cpus() // active_workers)

    run_tag = f"{os.getpid()}_{int(time.time() * 1000) % 1000000}"
    cleanup_paths: list[Path] = []
    started = time.monotonic()
    records: list[dict[str, Any]] = []
    worker_errors: list[str] = []
    queue_lock = threading.Lock()
    print_lock = threading.Lock()
    remaining = list(ordered)

    try:
        lock_dir = ROOT / f".ci-cocotb-locks-{run_tag}"
        local_cache_dir = ROOT / f".ci-cocotb-local-{run_tag}"
        lock_dir.mkdir(parents=True, exist_ok=True)
        local_cache_dir.mkdir(parents=True, exist_ok=True)
        cleanup_paths.extend([lock_dir, local_cache_dir])
        shared_set, _distinct_models = _local_model_stats(ordered, env)
        shared_local_keys = ",".join(sorted(shared_set))
        per_worker_cores = max(1, available_cpus() // active_workers)

        def worker_loop(idx: int) -> None:
            try:
                work_dir = ROOT / f".ci-cocotb-w{idx}-{run_tag}"
                work_dir.mkdir(parents=True, exist_ok=True)
                with queue_lock:
                    cleanup_paths.append(work_dir)
                w_env = env.copy()
                w_env["FROST_PARALLEL_WORKER_ID"] = str(idx)
                w_env["FROST_COCOTB_WORK_DIR"] = str(work_dir)
                w_env["FROST_COCOTB_LOCK_DIR"] = str(lock_dir)
                w_env["FROST_COCOTB_LOCAL_CACHE"] = str(local_cache_dir)
                w_env["FROST_COCOTB_LOCAL_SHARED_KEYS"] = shared_local_keys
                w_env.setdefault("FROST_SIM_SCOPE", f"local-{run_tag}")
                w_env["NUMBER_OF_CPU_CORES"] = str(per_worker_cores)
                w_env["FROST_PARALLEL_BUILD_CORES"] = str(available_cpus())
                _worker_coverage(w_env, idx)
            except Exception as exc:
                with queue_lock:
                    worker_errors.append(f"worker {idx} setup failed: {exc!r}")
                with print_lock:
                    print(f"[w{idx}] ERROR: setup failed: {exc!r}", flush=True)
                return

            while True:
                with queue_lock:
                    if not remaining:
                        return
                    test_name = remaining.pop(0)
                t0 = time.monotonic()
                proc: subprocess.Popen[str] | None = None
                err_text = ""
                try:
                    proc = subprocess.Popen(
                        [sys.executable, str(TESTS / "test_run_cocotb.py"), test_name],
                        cwd=ROOT,
                        env=w_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                    )
                    assert proc.stdout is not None
                    _stream_pipe(proc.stdout, f"[w{idx}] ", print_lock)
                    rc = proc.wait()
                    outcome = "passed" if rc == 0 else "failed"
                    if rc != 0:
                        err_text = f"exit status {rc}"
                except Exception as exc:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    outcome = "error"
                    err_text = f"worker exception: {exc!r}"
                dt = time.monotonic() - t0
                record: dict[str, Any] = {
                    "worker": str(idx),
                    "nodeid": test_name,
                    "outcome": outcome,
                    "seconds": round(dt, 3),
                }
                if err_text:
                    record["error"] = err_text
                with queue_lock:
                    records.append(record)
                with print_lock:
                    detail = f" ({err_text})" if outcome == "error" else ""
                    print(
                        f"[w{idx}] {outcome.upper():7s} {dt:7.2f}s  {test_name}{detail}",
                        flush=True,
                    )

        threads = [
            threading.Thread(target=worker_loop, args=(idx,))
            for idx in range(active_workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        wall_s = time.monotonic() - started
        completed = Counter(r["nodeid"] for r in records)
        missing = list((requested - completed).elements())
        extra = list((completed - requested).elements())
        _print_summary("cocotb-names", active_workers, wall_s, records, missing)
        _write_report(
            report_json,
            "cocotb-names",
            active_workers,
            wall_s,
            records,
            missing,
            {"extra": extra},
        )
        if missing or extra:
            print(
                f"ERROR: Cocotb completions missing {missing}, extra {extra}",
                file=sys.stderr,
                flush=True,
            )
        if worker_errors:
            print(
                f"ERROR: worker failures: {worker_errors}",
                file=sys.stderr,
                flush=True,
            )
        failed = [r for r in records if r["outcome"] != "passed"]
        return 1 if (failed or missing or extra or worker_errors) else 0
    finally:
        for path in cleanup_paths:
            shutil.rmtree(path, ignore_errors=True)


def run_commands_parallel(
    workers: int,
    commands: list[str],
    report_json: str | None = None,
) -> int:
    """Run independent shell commands concurrently with isolated cocotb workdirs."""
    if not commands:
        return 0
    workers = max(1, workers)
    active_workers = min(workers, len(commands))
    per_worker_cores = max(1, available_cpus() // active_workers)
    env = os.environ.copy()
    env["FROST_PARALLEL_WORKERS"] = str(active_workers)

    run_tag = f"{os.getpid()}_{int(time.time() * 1000) % 1000000}"
    cleanup_paths: list[Path] = []
    started = time.monotonic()
    records: list[dict[str, Any]] = []
    worker_errors: list[str] = []
    queue_lock = threading.Lock()
    print_lock = threading.Lock()
    labels = [_command_label(i, cmd) for i, cmd in enumerate(commands)]
    remaining = list(enumerate(commands))

    try:
        lock_dir = ROOT / f".ci-cocotb-locks-{run_tag}"
        local_cache_dir = ROOT / f".ci-cocotb-local-{run_tag}"
        lock_dir.mkdir(parents=True, exist_ok=True)
        local_cache_dir.mkdir(parents=True, exist_ok=True)
        cleanup_paths.extend([lock_dir, local_cache_dir])

        def worker_loop(idx: int) -> None:
            try:
                work_dir = ROOT / f".ci-cocotb-w{idx}-{run_tag}"
                work_dir.mkdir(parents=True, exist_ok=True)
                with queue_lock:
                    cleanup_paths.append(work_dir)
                w_env = env.copy()
                w_env["FROST_PARALLEL_WORKER_ID"] = str(idx)
                w_env["FROST_COCOTB_WORK_DIR"] = str(work_dir)
                w_env["FROST_COCOTB_LOCK_DIR"] = str(lock_dir)
                w_env["FROST_COCOTB_LOCAL_CACHE"] = str(local_cache_dir)
                w_env["FROST_COCOTB_LOCAL_SHARE_ALL"] = "1"
                w_env.setdefault("FROST_SIM_SCOPE", f"local-{run_tag}")
                w_env["NUMBER_OF_CPU_CORES"] = str(per_worker_cores)
                w_env["FROST_PARALLEL_BUILD_CORES"] = str(available_cpus())
                _worker_coverage(w_env, idx)
            except Exception as exc:
                with queue_lock:
                    worker_errors.append(f"worker {idx} setup failed: {exc!r}")
                with print_lock:
                    print(f"[w{idx}] ERROR: setup failed: {exc!r}", flush=True)
                return

            while True:
                with queue_lock:
                    if not remaining:
                        return
                    cmd_idx, cmd_str = remaining.pop(0)
                label = labels[cmd_idx]
                t0 = time.monotonic()
                proc: subprocess.Popen[str] | None = None
                err_text = ""
                try:
                    proc = subprocess.Popen(
                        ["bash", "-euo", "pipefail", "-c", cmd_str],
                        cwd=ROOT,
                        env=w_env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                    )
                    assert proc.stdout is not None
                    _stream_pipe(proc.stdout, f"[w{idx}] ", print_lock)
                    rc = proc.wait()
                    outcome = "passed" if rc == 0 else "failed"
                    if rc != 0:
                        err_text = f"exit status {rc}"
                except Exception as exc:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    outcome = "error"
                    err_text = f"worker exception: {exc!r}"
                dt = time.monotonic() - t0
                record: dict[str, Any] = {
                    "worker": str(idx),
                    "cmd_idx": cmd_idx,
                    "nodeid": label,
                    "outcome": outcome,
                    "seconds": round(dt, 3),
                }
                if err_text:
                    record["error"] = err_text
                with queue_lock:
                    records.append(record)
                with print_lock:
                    detail = f" ({err_text})" if outcome == "error" else ""
                    print(
                        f"[w{idx}] {outcome.upper():7s} {dt:7.2f}s  {label}{detail}",
                        flush=True,
                    )

        threads = [
            threading.Thread(target=worker_loop, args=(idx,))
            for idx in range(active_workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        wall_s = time.monotonic() - started
        seen_indices = {
            r["cmd_idx"] for r in records if isinstance(r.get("cmd_idx"), int)
        }
        missing = [labels[i] for i in range(len(commands)) if i not in seen_indices]
        _print_summary("commands", active_workers, wall_s, records, missing)
        _write_report(report_json, "commands", active_workers, wall_s, records, missing)
        if missing:
            print(
                f"ERROR: {len(missing)} command(s) did not report completion: {missing[:10]}",
                file=sys.stderr,
                flush=True,
            )
        if worker_errors:
            print(
                f"ERROR: worker failures: {worker_errors}",
                file=sys.stderr,
                flush=True,
            )
        failed = [r for r in records if r["outcome"] != "passed"]
        return 1 if (failed or missing or worker_errors) else 0
    finally:
        for path in cleanup_paths:
            shutil.rmtree(path, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and run the requested parallel mode."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)

    for mode_name in ("formal", "cocotb"):
        sub = subparsers.add_parser(mode_name)
        sub.add_argument("--workers", type=int, default=1)
        sub.add_argument("--report-json", default=None)
        if mode_name == "formal":
            sub.add_argument(
                "--record-selection",
                help="Record the collection for this formal filter",
            )
        sub.add_argument(
            "--memory-records",
            default=None,
            help=(
                "Append one peak-memory record per passed task to this "
                "JSON-lines file (runs through the measuring worker even at "
                "--workers 1)."
            ),
        )
        sub.add_argument(
            "--memory-budget-bytes",
            type=int,
            default=DEFAULT_FORMAL_MEMORY_BUDGET_BYTES if mode_name == "formal" else 0,
            help=(
                "Maximum sum of recorded memory peaks (bytes) for concurrently "
                f"running {mode_name} tasks (0 disables memory-based scheduling)."
            ),
        )
        sub.add_argument("command", nargs=argparse.REMAINDER)

    names_sub = subparsers.add_parser("cocotb-names")
    names_sub.add_argument("--workers", type=int, default=1)
    names_sub.add_argument("--report-json", default=None)
    names_sub.add_argument("names", nargs=argparse.REMAINDER)

    cmd_sub = subparsers.add_parser("commands")
    cmd_sub.add_argument("--workers", type=int, default=1)
    cmd_sub.add_argument("--report-json", default=None)
    cmd_sub.add_argument("commands", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    if args.mode in ("formal", "cocotb"):
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        return run_pytest_parallel(
            args.mode,
            args.workers,
            cmd,
            args.report_json,
            memory_budget_bytes=args.memory_budget_bytes,
            memory_records=args.memory_records,
            record_selection=getattr(args, "record_selection", None),
        )
    if args.mode == "cocotb-names":
        names = list(args.names)
        if names and names[0] == "--":
            names = names[1:]
        if not names:
            print("cocotb-names: no test names were given", file=sys.stderr)
            return 2
        return run_cocotb_names_parallel(args.workers, names, args.report_json)
    if args.mode == "commands":
        cmds = list(args.commands)
        if cmds and cmds[0] == "--":
            cmds = cmds[1:]
        if not cmds:
            print("commands: no commands were given", file=sys.stderr)
            return 2
        return run_commands_parallel(args.workers, cmds, args.report_json)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
