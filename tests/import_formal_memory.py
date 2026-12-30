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

Formal jobs with new passes upload a ``formal-memory-<memory_index>`` artifact
with one JSON line per fresh pass (see ``ci_formal_memory.py``). This script reads those
lines from a GitHub run (``--run ID``, downloaded with ``gh``) or from a
directory or files of them, and writes ``memory_peak_bytes`` into the task's
measurement file:

* A task's value covers every run seen: for each run its exact peak, else its
  container ``upper_bound_bytes`` (never below its own sample), the largest of
  those, times 1.10 (or ``--margin``) for run-to-run variation.
  One records file is one job container, and a container's ``memory.peak`` is
  a lifetime figure: a task that ran alone after overlapping ones inherits their
  combined peak. The records cannot tell a bound that includes earlier
  overlapping tasks from one that does not, so when any record in a file has
  ``max_overlap`` above 1, no record of that file is imported unless
  ``--accept-overlapped`` is given. That flag makes the whole file eligible,
  including later solo tasks and exact records. Failed and timed-out tasks
  count toward concurrent tasks' overlap while holding slots. Only passes
  emit records. ``max_overlap`` must be a positive integer when present and
  defaults to 1 for legacy records that omit it. Older artifacts sampled
  overlap and may undercount it.
  A record that is only a 0.2 s sample can miss a short spike, so it is not
  imported unless ``--accept-sampled`` is given (then 1.10 for cgroup and 1.20
  for RSS records). The container-measured records already in the fixtures are
  raw peaks.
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

from ci_formal import FORMAL_BUDGET_DIR, _valid_peak_bytes
from ci_formal_memory import METHOD_CGROUP, METHOD_RSS, load_records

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


def _scaled(value: float, factor: float) -> int:
    """Round ``value * factor`` up to whole bytes, ignoring float noise."""
    return int(math.ceil(round(value * factor, 6)))


def collect_peaks(
    paths: Sequence[Path],
    margin: float | None = None,
    accept_sampled: bool = False,
    accept_overlapped: bool = False,
) -> tuple[dict[str, int], list[str], list[str]]:
    """Return (candidate peak per task, sampled-only tasks, overlapped tasks).

    Per task: the largest over runs of each run's exact peak or, failing that,
    its ``upper_bound_bytes`` (never below its sample), times the margin;
    runs with neither count only with ``accept_sampled`` (method margins). Anything else is
    uncertified and left out, because a sample can miss a short spike.
    ``margin`` replaces the margins in ``METHOD_MARGINS``. A record
    in a file where any record has ``max_overlap`` above 1 is left out unless
    ``accept_overlapped`` (see the module docstring); a task left with no peak
    for that reason is the third result.
    """
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(path.rglob("*.jsonl")))
        else:
            files.append(path)
    if not files:
        raise ValueError("no record files found")
    certified: dict[str, int] = {}
    sampled: dict[str, int] = {}
    overlapped: set[str] = set()
    for file in files:
        records = load_records(file)
        skip_file = not accept_overlapped and any(
            record.get("max_overlap", 1) > 1 for record in records
        )
        for record in records:
            task = record["task"]
            if skip_file:
                overlapped.add(task)
                continue
            sample = record["peak_bytes"]
            bound = _valid_peak_bytes(record.get("upper_bound_bytes"))
            if record.get("exact") is True:
                # This run's own measured peak.
                run = _scaled(sample, margin or 1.10)
            elif bound is not None:
                # This run's own bound, never below its own sample.
                run = _scaled(max(bound, sample), margin or 1.10)
            else:
                factor = margin or METHOD_MARGINS.get(
                    record["method"], max(METHOD_MARGINS.values())
                )
                sampled[task] = max(sampled.get(task, 0), _scaled(sample, factor))
                continue
            certified[task] = max(certified.get(task, 0), run)
    peaks: dict[str, int] = {}
    uncertified: list[str] = []
    for task in sorted(set(certified) | set(sampled)):
        # Runs differ, so the value covers every run seen: the largest
        # certified run value, and any sample that was larger still.
        if task in certified:
            peaks[task] = max(certified[task], sampled.get(task, 0))
        elif accept_sampled:
            peaks[task] = sampled[task]
        else:
            uncertified.append(task)
    return peaks, uncertified, sorted(overlapped - set(peaks) - set(uncertified))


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
        old = _valid_peak_bytes(record.get("memory_peak_bytes"))
        if old is None:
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
        have += _valid_peak_bytes(peak) is not None
    return have, len(index)


def print_summary(
    summary: Summary,
    peaks: dict[str, int],
    directory: Path,
    dry_run: bool,
    uncertified: Sequence[str] = (),
    overlapped: Sequence[str] = (),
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
        ("sampled only, not imported (see --accept-sampled)", list(uncertified)),
        ("overlapped, not imported (see --accept-overlapped)", list(overlapped)),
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
        help=(
            "factor over the recorded peak or bound (default: 1.10 for exact, "
            "upper-bound and sampled cgroup records, 1.20 for other samples)"
        ),
    )
    parser.add_argument("--source", help="memory_source label (default ci-<run id>)")
    parser.add_argument("--allow-lower", action="store_true")
    parser.add_argument(
        "--accept-sampled",
        action="store_true",
        help="also import tasks whose only record is a sampled peak (can miss a spike)",
    )
    parser.add_argument(
        "--accept-overlapped",
        action="store_true",
        help=(
            "allow every record in a file that reports overlap, including exact peaks "
            "and later solo tasks. Bounds may inherit the combined peak of earlier "
            "overlapping tasks."
        ),
    )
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
        peaks, uncertified, overlapped = collect_peaks(
            paths, args.margin, args.accept_sampled, args.accept_overlapped
        )
    summary = merge(
        peaks,
        args.fixtures,
        source=source,
        allow_lower=args.allow_lower,
        dry_run=args.dry_run,
    )
    print_summary(summary, peaks, args.fixtures, args.dry_run, uncertified, overlapped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
