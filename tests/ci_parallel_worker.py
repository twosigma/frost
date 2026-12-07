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

Each worker imports the test suite once, then repeatedly claims the next node
ID from a file-locked queue prepared by ci_parallel.py and runs pytest's normal
test protocol (fixtures, setup, call, teardown) for that node.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest


class _ParallelWorkerPlugin:
    """Pull test node IDs from a shared queue and record per-item outcomes."""

    def __init__(self, queue_dir: Path, worker_id: str) -> None:
        self.queue_dir = queue_dir
        self.worker_id = worker_id
        self.queue_path = queue_dir / "queue.json"
        self.queue_lock = queue_dir / "queue.lock"
        self.results_path = queue_dir / "results.jsonl"
        self.results_lock = queue_dir / "results.lock"
        self._current_nodeid: str | None = None
        self._current_outcome: str = "passed"
        self._current_error: str = ""

    def _claim_next(self) -> str | None:
        with self.queue_lock.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                queue: list[str] = json.loads(self.queue_path.read_text())
                if not queue:
                    return None
                nodeid = queue.pop(0)
                tmp = self.queue_path.with_suffix(f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(queue))
                os.replace(tmp, self.queue_path)
                return nodeid
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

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

        items_by_id = {item.nodeid: item for item in session.items}
        while True:
            nodeid = self._claim_next()
            if nodeid is None:
                break
            item = items_by_id.get(nodeid)
            if item is None:
                self._record_result(
                    {
                        "worker": self.worker_id,
                        "nodeid": nodeid,
                        "outcome": "error",
                        "seconds": 0.0,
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
            self._record_result(
                {
                    "worker": self.worker_id,
                    "nodeid": nodeid,
                    "outcome": outcome,
                    "seconds": round(elapsed, 3),
                    "error": error,
                }
            )
            print(
                f"{outcome.upper():7s} {elapsed:7.2f}s  {nodeid}",
                flush=True,
            )
            if error:
                print(error, flush=True)
            if caught is not None:
                raise caught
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
