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

"""Merge CI formal memory records into tests/fixtures/ci_formal_budgets/.

Every formal job uploads a ``formal-memory-<shard>`` artifact holding one JSON
line per passed task (see ``ci_formal_memory.py``). This script reads those
lines from a GitHub run (``--run ID``, downloaded with ``gh``) or from a
directory or files of them, and writes ``memory_peak_bytes`` into the task's
measurement file:

* The recorded value is the largest peak seen for the task times a margin: 1.10
  for ``cgroup-sampler`` records and 1.20 for ``rss-tree-sampler`` records, or
  ``--margin`` for both. The sampler can miss a spike shorter than its 0.2 s
  interval (the paired comparison in formal/README.md found it at most 3% under
  the container's own peak for cgroup records and 10% under for RSS records);
  the container-measured records already in the fixtures are raw peaks.
* An existing ``memory_peak_bytes`` is never lowered unless ``--allow-lower`` is
  given; a larger new value raises it.
* A task with no measurement file is reported and skipped.

A task only runs beside others once every task of its shard has a record; this
script does not change any job's ``workers``.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_formal import FORMAL_BUDGET_DIR  # noqa: E402
from ci_formal_memory import METHOD_CGROUP, METHOD_RSS, load_records  # noqa: E402

# Allowance over the sampled peak per method, from the paired comparison of
# the samplers against the container's memory.peak in formal/README.md.
METHOD_MARGINS = {METHOD_CGROUP: 1.10, METHOD_RSS: 1.20}
ARTIFACT_PATTERN = "formal-memory-*"


@dataclass
class Summary:
    """Counts of what an import did, printed at the end."""

    added: list[str] = field(default_factory=list)
    raised: list[str] = field(default_factory=list)
    lowered: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)


def download_run(run_id: str, destination: Path, repo: str | None) -> Path:
    """Download a run's memory artifacts with gh and return their directory."""
    command = ["gh", "run", "download", run_id, "--pattern", ARTIFACT_PATTERN]
    if repo:
        command += ["--repo", repo]
    command += ["--dir", str(destination)]
    subprocess.run(command, check=True)
    return destination


def collect_peaks(paths: Sequence[Path], margin: float | None = None) -> dict[str, int]:
    """Return each task's largest recorded peak, with its margin applied.

    ``margin`` replaces the per-method margins in ``METHOD_MARGINS``.
    """
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(path.rglob("*.jsonl")))
        else:
            files.append(path)
    if not files:
        raise ValueError("no record files found")
    peaks: dict[str, int] = {}
    for file in files:
        for record in load_records(file):
            factor = margin or METHOD_MARGINS.get(
                record["method"], max(METHOD_MARGINS.values())
            )
            peak = int(math.ceil(record["peak_bytes"] * factor))
            task = record["task"]
            peaks[task] = max(peaks.get(task, 0), peak)
    return peaks


def index_measurements(directory: Path) -> dict[str, Path]:
    """Map every task id to the one-record file that holds it."""
    index: dict[str, Path] = {}
    for path in sorted((directory / "measurements").rglob("*.json")):
        for task in json.loads(path.read_text()):
            index[task] = path
    return index


def _with_memory(record: dict[str, Any], peak: int, source: str) -> dict[str, Any]:
    """Return ``record`` with the memory fields, placed after ``source``."""
    updated: dict[str, Any] = {}
    for key, value in record.items():
        if key in ("memory_peak_bytes", "memory_source"):
            continue
        updated[key] = value
        if key == "source":
            updated["memory_peak_bytes"] = peak
            updated["memory_source"] = source
    if "memory_peak_bytes" not in updated:
        updated["memory_peak_bytes"] = peak
        updated["memory_source"] = source
    return updated


def merge(
    peaks: dict[str, int],
    directory: Path,
    *,
    source: str,
    allow_lower: bool = False,
    dry_run: bool = False,
) -> Summary:
    """Write the (margined) peaks into the fixtures and return what changed."""
    summary = Summary()
    index = index_measurements(directory)
    for task, candidate in sorted(peaks.items()):
        path = index.get(task)
        if path is None:
            summary.unknown.append(task)
            continue
        data = json.loads(path.read_text())
        record = data[task]
        old = record.get("memory_peak_bytes")
        old_valid = type(old) is int and old > 0
        if not old_valid:
            new, bucket = candidate, summary.added
        elif candidate > old:
            new, bucket = candidate, summary.raised
        elif candidate < old and allow_lower:
            new, bucket = candidate, summary.lowered
        else:
            summary.kept.append(task)
            continue
        bucket.append(task)
        if not dry_run:
            data[task] = _with_memory(record, new, source)
            path.write_text(json.dumps(data, indent=2) + "\n")
    return summary


def coverage(directory: Path) -> tuple[int, int]:
    """Return (tasks with a top-level memory_peak_bytes, all tasks)."""
    index = index_measurements(directory)
    have = 0
    for task, path in index.items():
        peak = json.loads(path.read_text())[task].get("memory_peak_bytes")
        have += type(peak) is int and peak > 0
    return have, len(index)


def print_summary(
    summary: Summary, peaks: dict[str, int], directory: Path, dry_run: bool
) -> None:
    """Print the counts and the first few names of every category."""
    verb = "would change" if dry_run else "changed"
    print(f"{len(peaks)} tasks in the records; {verb}:")
    for label, names in (
        ("added", summary.added),
        ("raised", summary.raised),
        ("lowered", summary.lowered),
        ("kept (existing value not lower)", summary.kept),
        ("not in the fixtures (skipped)", summary.unknown),
    ):
        print(f"  {label}: {len(names)}")
        for name in names[:5]:
            print(f"    {name}")
        if len(names) > 5:
            print(f"    ... and {len(names) - 5} more")
    have, total = coverage(directory)
    note = " (before this dry run)" if dry_run else ""
    print(f"fixtures with memory_peak_bytes: {have} of {total}{note}")


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and run the import."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "paths", nargs="*", type=Path, help="record files or directories"
    )
    parser.add_argument("--run", help="GitHub Actions run id to download with gh")
    parser.add_argument("--repo", help="owner/name for gh (default: the checkout's)")
    parser.add_argument("--fixtures", type=Path, default=FORMAL_BUDGET_DIR)
    parser.add_argument(
        "--margin",
        type=float,
        help="factor over every recorded peak (default: 1.10 cgroup, 1.20 rss records)",
    )
    parser.add_argument("--source", help="memory_source label (default ci-<run id>)")
    parser.add_argument("--allow-lower", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.run) == bool(args.paths):
        parser.error("give either --run or record paths")
    if args.margin is not None and args.margin < 1.0:
        parser.error("--margin below 1.0 would record less than the measured peak")
    source = args.source or (f"ci-{args.run}" if args.run else "ci-records")
    with tempfile.TemporaryDirectory(prefix="formal_memory_") as tmp:
        paths = (
            [download_run(args.run, Path(tmp), args.repo)] if args.run else args.paths
        )
        peaks = collect_peaks(paths, args.margin)
    summary = merge(
        peaks,
        args.fixtures,
        source=source,
        allow_lower=args.allow_lower,
        dry_run=args.dry_run,
    )
    print_summary(summary, peaks, args.fixtures, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
