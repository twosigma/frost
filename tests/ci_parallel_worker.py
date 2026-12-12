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

"""Pytest plugin loaded by ci_parallel.py workers for dynamic task scheduling.

Each worker imports the test suite once, then repeatedly claims the next
eligible node ID from a file-locked queue prepared by ci_parallel.py and runs
pytest's normal test protocol (fixtures, setup, call, teardown) for that node.
When a memory budget is configured, tasks are only launched while the sum of
concurrently running recorded memory peaks stays within the budget, and any
task without a recorded peak (or with a peak above the budget) runs alone.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from pathlib import Path
from collections.abc import Callable
from typing import Any

import pytest

from ci_formal_memory import (
    RECORDS_ENV,
    SAMPLE_INTERVAL_S,
    append_record,
    choose_peak,
    make_record,
)

DEFAULT_POLL_INTERVAL_S = 0.1
DEFAULT_MEMORY_SAMPLE_INTERVAL_S = SAMPLE_INTERVAL_S


def _read_cgroup_current_bytes() -> int | None:
    """Return live container cgroup memory usage in bytes when available."""
    for candidate in (
        Path("/sys/fs/cgroup/memory.current"),
        Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            raw = candidate.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        except OSError:
            continue
    return None


def _read_cgroup_peak_bytes() -> int | None:
    """Return the container cgroup's own high-water mark (cgroup v2 only)."""
    try:
        raw = Path("/sys/fs/cgroup/memory.peak").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def _process_tree_rss_bytes(root_pid: int) -> int | None:
    """Return total VmRSS in bytes across ``root_pid`` and all descendants."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None
    children: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            status = (entry / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ppid = 0
        vm_rss = 0
        for line in status.splitlines():
            if line.startswith("PPid:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    ppid = int(parts[1])
            elif line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    vm_rss = int(parts[1]) * 1024
        children.setdefault(ppid, []).append(pid)
        rss[pid] = vm_rss
    if root_pid not in rss:
        return None
    total = 0
    stack = [root_pid]
    visited: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        total += rss.get(cur, 0)
        stack.extend(children.get(cur, ()))
    return total


class _TaskMemorySampler:
    """Sample cgroup memory and worker subtree RSS while a single test runs."""

    def __init__(
        self,
        root_pid: int | None = None,
        interval_s: float = DEFAULT_MEMORY_SAMPLE_INTERVAL_S,
        overlap_probe: Callable[[], int] | None = None,
    ) -> None:
        self.root_pid = os.getpid() if root_pid is None else root_pid
        self.interval_s = interval_s
        self.overlap_probe = overlap_probe
        self.samples = 0
        self.max_overlap = 1
        self.cgroup_peak_bytes: int | None = None
        self.rss_peak_bytes: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample_once(self) -> None:
        self.samples += 1
        if self.overlap_probe is not None:
            self.max_overlap = max(self.max_overlap, self.overlap_probe())
        cg = _read_cgroup_current_bytes()
        if cg is not None and (
            self.cgroup_peak_bytes is None or cg > self.cgroup_peak_bytes
        ):
            self.cgroup_peak_bytes = cg
        rss = _process_tree_rss_bytes(self.root_pid)
        if rss is not None and (
            self.rss_peak_bytes is None or rss > self.rss_peak_bytes
        ):
            self.rss_peak_bytes = rss

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._sample_once()

    def __enter__(self) -> _TaskMemorySampler:
        self._sample_once()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._sample_once()


def _normalize_queue_state(raw: Any) -> dict[str, Any]:
    """Accept either the structured scheduler state or a plain list of nodes."""
    if isinstance(raw, list):
        return {
            "pending": list(raw),
            "running": {},
            "memory_bytes": {},
            "memory_budget_bytes": None,
            "max_scheduled_bytes": 0,
            "max_concurrent_workers": 0,
        }
    return {
        "pending": list(raw.get("pending", [])),
        "running": dict(raw.get("running", {})),
        "memory_bytes": dict(raw.get("memory_bytes", {})),
        "memory_budget_bytes": raw.get("memory_budget_bytes"),
        "max_scheduled_bytes": int(raw.get("max_scheduled_bytes", 0)),
        "max_concurrent_workers": int(raw.get("max_concurrent_workers", 0)),
    }


def _is_exclusive_task(peak: Any, memory_budget_bytes: int) -> bool:
    """Return True when a task must run alone under ``memory_budget_bytes``."""
    return (
        type(peak) is bool
        or not isinstance(peak, int)
        or peak <= 0
        or peak > memory_budget_bytes
    )


def select_next_task(
    pending: list[str],
    running: dict[str, dict[str, Any]],
    memory_bytes: dict[str, int | None],
    memory_budget_bytes: int | None,
) -> tuple[str, int | None]:
    """Choose the next pending task index to launch under a memory budget.

    Returns:
      ``("done", None)`` when no pending tasks remain;
      ``("wait", None)`` when pending tasks remain but none can launch yet;
      ``("run", index)`` when ``pending[index]`` may start immediately.

    Any task without a recorded positive ``memory_peak_bytes`` (or whose own
    recorded peak exceeds ``memory_budget_bytes``) is exclusive: it starts only
    when ``running`` is empty, and blocks all other launches while running.
    """
    if not pending:
        return "done", None
    if memory_budget_bytes is None or memory_budget_bytes <= 0:
        return "run", 0
    if any(bool(entry.get("exclusive")) for entry in running.values()):
        return "wait", None
    used_bytes = sum(
        int(entry["memory_bytes"])
        for entry in running.values()
        if isinstance(entry.get("memory_bytes"), int)
        and type(entry.get("memory_bytes")) is not bool
        and int(entry["memory_bytes"]) > 0
    )
    for idx, nodeid in enumerate(pending):
        peak = memory_bytes.get(nodeid)
        if _is_exclusive_task(peak, memory_budget_bytes):
            if not running:
                return "run", idx
        else:
            assert isinstance(peak, int)
            if used_bytes + peak <= memory_budget_bytes:
                return "run", idx
    return "wait", None


def _write_queue_state_atomic(queue_path: Path, state: dict[str, Any]) -> None:
    tmp = queue_path.with_suffix(f".tmp.{os.getpid()}.{time.monotonic_ns()}")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, queue_path)


def release_worker_slot(queue_dir: Path, worker_id: str) -> None:
    """Remove ``worker_id`` from ``running`` under the shared queue lock."""
    queue_path = queue_dir / "queue.json"
    queue_lock = queue_dir / "queue.lock"
    if not queue_path.exists():
        return
    with queue_lock.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if not queue_path.exists():
                return
            state = _normalize_queue_state(json.loads(queue_path.read_text()))
            if worker_id in state["running"]:
                state["running"].pop(worker_id, None)
                _write_queue_state_atomic(queue_path, state)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _claim_timeout_s() -> float | None:
    """Return the longest a worker may wait for a slot, or None for no limit.

    Set ``FROST_PARALLEL_CLAIM_TIMEOUT_SEC`` so a slot that is never released
    fails the worker instead of leaving it polling forever.
    """
    raw = os.environ.get("FROST_PARALLEL_CLAIM_TIMEOUT_SEC", "").strip()
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _poll_interval_s() -> float:
    raw = os.environ.get("FROST_PARALLEL_POLL_SEC", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_POLL_INTERVAL_S


class _ParallelWorkerPlugin:
    """Pull test node IDs from a shared queue and record per-item outcomes."""

    def __init__(self, queue_dir: Path, worker_id: str) -> None:
        self.queue_dir = queue_dir
        self.worker_id = worker_id
        self.queue_path = queue_dir / "queue.json"
        self.queue_lock = queue_dir / "queue.lock"
        self.results_path = queue_dir / "results.jsonl"
        self.results_lock = queue_dir / "results.lock"
        self.poll_interval_s = _poll_interval_s()
        self.claim_timeout_s = _claim_timeout_s()
        raw_records = os.environ.get(RECORDS_ENV, "").strip()
        self.memory_records_path = Path(raw_records) if raw_records else None
        self._current_nodeid: str | None = None
        self._current_outcome: str = "passed"
        self._current_error: str = ""

    def _running_count(self) -> int:
        """Return how many workers hold a task right now (0 if unreadable)."""
        try:
            raw = json.loads(self.queue_path.read_text())
            return len(raw.get("running", {}))
        except (OSError, ValueError, AttributeError):
            return 0

    def _claim_next(self) -> tuple[str, int | None, bool] | None:
        wait_started = time.monotonic()
        while True:
            with self.queue_lock.open("a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    state = _normalize_queue_state(
                        json.loads(self.queue_path.read_text())
                    )
                    pending = state["pending"]
                    running = state["running"]
                    memory_bytes = state["memory_bytes"]
                    budget = state["memory_budget_bytes"]
                    action, idx = select_next_task(
                        pending, running, memory_bytes, budget
                    )
                    if action == "done":
                        return None
                    if action == "run":
                        assert idx is not None
                        nodeid = pending.pop(idx)
                        raw_peak = memory_bytes.get(nodeid)
                        peak = (
                            raw_peak if type(raw_peak) is int and raw_peak > 0 else None
                        )
                        exclusive = bool(
                            budget is not None
                            and budget > 0
                            and _is_exclusive_task(peak, budget)
                        )
                        running[self.worker_id] = {
                            "nodeid": nodeid,
                            "memory_bytes": peak,
                            "exclusive": exclusive,
                        }
                        cur_bytes = sum(
                            int(entry["memory_bytes"])
                            for entry in running.values()
                            if isinstance(entry.get("memory_bytes"), int)
                            and type(entry.get("memory_bytes")) is not bool
                            and int(entry["memory_bytes"]) > 0
                        )
                        state["max_scheduled_bytes"] = max(
                            state["max_scheduled_bytes"], cur_bytes
                        )
                        state["max_concurrent_workers"] = max(
                            state["max_concurrent_workers"], len(running)
                        )
                        _write_queue_state_atomic(self.queue_path, state)
                        return nodeid, peak, exclusive
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            if (
                self.claim_timeout_s is not None
                and time.monotonic() - wait_started > self.claim_timeout_s
            ):
                raise RuntimeError(
                    f"worker {self.worker_id} waited {self.claim_timeout_s:g}s for "
                    "a task slot that was never released"
                )
            time.sleep(self.poll_interval_s)

    def _release_current(self) -> None:
        release_worker_slot(self.queue_dir, self.worker_id)

    def _record_result(self, record: dict[str, Any]) -> None:
        with self.results_lock.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                with self.results_path.open("a") as stream:
                    stream.write(json.dumps(record, sort_keys=True) + "\n")
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.nodeid != self._current_nodeid:
            return
        if report.failed:
            self._current_outcome = (
                "error" if report.when in ("setup", "teardown") else "failed"
            )
            detail = str(report.longrepr)
            if detail:
                self._current_error = (
                    f"{self._current_error}\n{detail}".strip()
                    if self._current_error
                    else detail
                )
        elif report.skipped and self._current_outcome == "passed":
            self._current_outcome = "skipped"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session: Any) -> bool:
        if (
            session.testsfailed
            and not session.config.option.continue_on_collection_errors
        ):
            raise session.Interrupted("collection failed")
        if session.config.option.collectonly:
            return True

        expected = json.loads((self.queue_dir / "nodes.json").read_text())
        if sorted(item.nodeid for item in session.items) != sorted(expected):
            raise pytest.UsageError("worker collection differs from the queue")
        items_by_id = {item.nodeid: item for item in session.items}
        while True:
            claimed = self._claim_next()
            if claimed is None:
                break
            nodeid, memory_bytes, exclusive = claimed
            try:
                item = items_by_id.get(nodeid)
                if item is None:
                    self._record_result(
                        {
                            "worker": self.worker_id,
                            "nodeid": nodeid,
                            "outcome": "error",
                            "seconds": 0.0,
                            "memory_bytes": memory_bytes,
                            "exclusive": exclusive,
                            "error": f"worker did not collect {nodeid}",
                        }
                    )
                    session.testsfailed += 1
                    continue
                self._current_nodeid = nodeid
                self._current_outcome = "passed"
                self._current_error = ""
                started = time.monotonic()
                caught: BaseException | None = None
                peak_before = _read_cgroup_peak_bytes()
                with _TaskMemorySampler(
                    overlap_probe=self._running_count
                ) as mem_sampler:
                    try:
                        item.ihook.pytest_runtest_protocol(item=item, nextitem=None)
                    except BaseException as exc:
                        caught = exc
                        self._current_outcome = "error"
                        detail = f"worker protocol exception: {exc!r}"
                        self._current_error = (
                            f"{self._current_error}\n{detail}".strip()
                            if self._current_error
                            else detail
                        )
                elapsed = time.monotonic() - started
                outcome = self._current_outcome
                error = self._current_error
                self._current_nodeid = None
                record: dict[str, Any] = {
                    "worker": self.worker_id,
                    "nodeid": nodeid,
                    "outcome": outcome,
                    "seconds": round(elapsed, 3),
                    "memory_bytes": memory_bytes,
                    "exclusive": exclusive,
                    "error": error,
                }
                if mem_sampler.cgroup_peak_bytes is not None:
                    record["cgroup_peak_bytes"] = mem_sampler.cgroup_peak_bytes
                if mem_sampler.rss_peak_bytes is not None:
                    record["rss_peak_bytes"] = mem_sampler.rss_peak_bytes
                self._record_result(record)
                peak_after = _read_cgroup_peak_bytes()
                chosen = choose_peak(
                    mem_sampler.rss_peak_bytes,
                    mem_sampler.cgroup_peak_bytes,
                    peak_before,
                    peak_after,
                    mem_sampler.max_overlap,
                )
                if (
                    self.memory_records_path is not None
                    and outcome == "passed"
                    and chosen is not None
                ):
                    append_record(
                        self.memory_records_path,
                        make_record(
                            nodeid,
                            chosen[0],
                            elapsed,
                            chosen[1],
                            samples=mem_sampler.samples,
                            max_overlap=mem_sampler.max_overlap,
                            exact=chosen[2],
                            upper_bound_bytes=peak_after,
                        ),
                    )
                mem_parts: list[str] = []
                if mem_sampler.cgroup_peak_bytes is not None:
                    mem_parts.append(
                        f"cgroup_peak {mem_sampler.cgroup_peak_bytes / 1e9:.2f} GB"
                    )
                if mem_sampler.rss_peak_bytes is not None:
                    mem_parts.append(
                        f"rss_peak {mem_sampler.rss_peak_bytes / 1e9:.2f} GB"
                    )
                mem_note = f"  [{', '.join(mem_parts)}]" if mem_parts else ""
                print(
                    f"{outcome.upper():7s} {elapsed:7.2f}s{mem_note}  {nodeid}",
                    flush=True,
                )
                if error:
                    print(error, flush=True)
                if caught is not None:
                    raise caught
            finally:
                self._release_current()
            if session.shouldfail or session.shouldstop:
                break
        return True


def pytest_configure(config: Any) -> None:
    """Register the queue worker when spawned by ci_parallel.py."""
    queue_dir = os.environ.get("FROST_PARALLEL_QUEUE_DIR", "").strip()
    worker_id = os.environ.get("FROST_PARALLEL_WORKER_ID", "").strip()
    if queue_dir and worker_id:
        config.pluginmanager.register(
            _ParallelWorkerPlugin(Path(queue_dir), worker_id),
            name="frost_ci_parallel_worker",
        )


def pytest_collection_finish(session: pytest.Session) -> None:
    """Export selected IDs without scraping terminal output or warning text."""
    if path := os.environ.get("FROST_PARALLEL_COLLECTION"):
        Path(path).write_text(json.dumps([item.nodeid for item in session.items]))
