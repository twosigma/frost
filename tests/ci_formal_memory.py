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

"""Per-task memory records written by CI formal jobs and read by the importer.

``ci_parallel.py formal --memory-records FILE`` makes every worker append one
JSON line per passed task: the pytest node id, the task's peak memory, its wall
time and the method that produced the number. The importer
(``import_formal_memory.py``) turns those lines into ``memory_peak_bytes`` in
``tests/fixtures/ci_formal_budgets/``.

The scheduler tracks ``max_overlap`` from claim to release of each task's slot.
Failed, timed-out and skipped tasks count toward concurrent tasks' overlap
while holding a slot. Only passed tasks emit memory records.

The job's container cannot create or reset a cgroup (``/sys/fs/cgroup`` is
read-only), so the peak is sampled every ``SAMPLE_INTERVAL_S``:

* ``cgroup-sampler``, used while no other task runs: the container's
  ``memory.current``, the quantity the fixtures' existing container
  ``memory.peak`` records measure. When the container's own ``memory.peak``
  rose during the task, that exact value replaces the sample and the record
  is marked ``exact``.
* ``rss-tree-sampler``, used when tasks overlap: the summed resident memory of
  the task's worker and every process it started.

A sample can miss an allocation that lives less than the interval, so only an
``exact`` record is a measured peak. Every record also carries
``upper_bound_bytes``: the container's ``memory.peak`` after the task. The
container's lifetime peak is at least the task's own peak whatever the task did
and however short its spikes were, so it is a sound (if pessimistic) bound. The
importer uses exact peaks, else upper bounds, and takes plain samples only with
``--accept-sampled``.
"""

from __future__ import annotations

import fcntl
import json
import math
from pathlib import Path
from typing import Any

RECORDS_ENV = "FROST_MEMORY_RECORDS"
METHOD_CGROUP = "cgroup-sampler"
METHOD_RSS = "rss-tree-sampler"
SAMPLE_INTERVAL_S = 0.2


def choose_peak(
    rss_peak: int | None,
    cgroup_sampled: int | None,
    cgroup_peak_before: int | None,
    cgroup_peak_after: int | None,
    max_overlap: int,
) -> tuple[int, str, bool] | None:
    """Pick the task's peak, method and whether it is exact; None if unmeasured.

    The container-wide numbers are the task's own only while it runs alone
    (``max_overlap`` counts simultaneously occupied slots, including its own).
    """
    if max_overlap == 1 and cgroup_sampled is not None:
        peak = cgroup_sampled
        if (
            cgroup_peak_before is not None
            and cgroup_peak_after is not None
            and cgroup_peak_after > cgroup_peak_before
        ):
            # The task set a new container high-water mark: it is exact.
            return max(peak, cgroup_peak_after), METHOD_CGROUP, True
        return peak, METHOD_CGROUP, False
    if rss_peak is not None:
        return rss_peak, METHOD_RSS, False
    return None


def make_record(
    nodeid: str,
    peak_bytes: int,
    seconds: float,
    method: str,
    *,
    samples: int,
    max_overlap: int,
    exact: bool = False,
    upper_bound_bytes: int | None = None,
) -> dict[str, Any]:
    """Build one record."""
    record: dict[str, Any] = {
        "task": nodeid,
        "peak_bytes": int(peak_bytes),
        "seconds": round(float(seconds), 3),
        "method": method,
        "interval_s": SAMPLE_INTERVAL_S,
        "samples": int(samples),
        "max_overlap": int(max_overlap),
        "exact": bool(exact),
    }
    if upper_bound_bytes is not None:
        record["upper_bound_bytes"] = int(upper_bound_bytes)
    return record


def append_record(path: Path, record: dict[str, Any]) -> None:
    """Append one record as a JSON line, safe against concurrent workers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def load_records(path: Path) -> list[dict[str, Any]]:
    """Read memory records, allowing legacy records to omit ``max_overlap``."""
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{lineno}: {exc}") from exc
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("task"), str)
            or not _positive(record.get("peak_bytes"))
            or not isinstance(record.get("method"), str)
        ):
            raise ValueError(f"{path}:{lineno}: not a memory record")
        max_overlap = record.get("max_overlap", 1)
        if type(max_overlap) is not int or max_overlap < 1:
            raise ValueError(f"{path}:{lineno}: max_overlap must be a positive integer")
        records.append(record)
    return records
