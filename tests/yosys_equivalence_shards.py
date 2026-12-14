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

"""Pack measured frontend comparisons and supervise isolated proof workers."""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "tests/fixtures/ci_yosys_equivalence_shards.json"
TARGET_SHARDS = 128
# GitHub allows 256 jobs in one matrix. Automatic planning may grow past
# TARGET_SHARDS up to this limit when unmeasured variants need more runners.
MAX_SHARDS = 256
MAX_WORKERS = 4
MAX_PARALLEL = 6
WEEKLY_MAX_PARALLEL = 2
# Standard public Linux runners have 16 GB. The container ceiling leaves
# at least 2 GB for the host, Docker and artifact handling, with no swap.
CONTAINER_MEMORY_BYTES = 14_000_000_000
PARENT_MEMORY_BYTES = 256 * 1024**2
WORKER_OVERHEAD_BYTES = 512 * 1024**2
JOB_MINUTES = 360
SETUP_SECONDS = 600


def load_profile() -> dict[str, Any]:
    """Read versioned job timings and process memory measurements."""
    profile = json.loads(PROFILE.read_text())
    profile["cases"] = {}
    profile["inventory"] = {}
    for view, relative in profile["profiles"].items():
        data = json.loads((PROFILE.parent / relative).read_text())
        profile["cases"][view] = data["cases"]
        profile["inventory"][view] = data["inventory"]
    return profile


def case_budget(
    view: str, ident: str, profile: dict[str, Any], case_seconds: int
) -> tuple[float, int, int]:
    """Reserve memory headroom; unknown or incomplete measurements run alone."""
    sample = profile.get("cases", {}).get(view, {}).get(ident)
    if sample is None:
        return float(case_seconds), CONTAINER_MEMORY_BYTES - PARENT_MEMORY_BYTES, 1
    seconds = float(sample["seconds"])
    peak = int(sample["peak_bytes"])
    if not math.isfinite(seconds) or seconds <= 0 or peak < 0:
        raise ValueError(f"invalid comparison measurement: {view}/{ident}")
    if not sample.get("memory_complete") or not peak:
        return seconds, CONTAINER_MEMORY_BYTES - PARENT_MEMORY_BYTES, 1
    reservation = math.ceil(peak * 1.5) + WORKER_OVERHEAD_BYTES
    available = CONTAINER_MEMORY_BYTES - PARENT_MEMORY_BYTES
    if reservation > available:
        raise ValueError(f"{view}/{ident}: measured memory leaves insufficient margin")
    workers = min(MAX_WORKERS, available // reservation)
    return seconds, reservation, workers


def pack_shards(
    groups: dict[tuple[str, int], list[tuple[str, float, int]]], target: int
) -> list[dict[str, Any]]:
    """Split each view/memory class into shards, totalling at most target shards."""
    counts = {key: 1 for key in groups}
    if len(groups) > target:
        raise ValueError("shard target is smaller than the view/memory classes")
    while sum(counts.values()) < target:
        key = max(
            (key for key in groups if counts[key] < len(groups[key])),
            key=lambda key: (
                sum(item[1] for item in groups[key]) / key[1] / counts[key],
                key,
            ),
        )
        counts[key] += 1
    shards = []
    for (view, workers), items in sorted(groups.items()):
        bins: list[dict[str, Any]] = [
            dict(view=view, workers=workers, cases=[], lanes=[0.0] * workers, memory=0)
            for _ in range(counts[view, workers])
        ]
        for ident, seconds, memory in sorted(
            items, key=lambda item: (-item[1], item[0])
        ):
            shard = min(bins, key=lambda item: (min(item["lanes"]), sum(item["lanes"])))
            lane = min(range(workers), key=lambda lane: shard["lanes"][lane])
            shard["lanes"][lane] += seconds
            shard["cases"].append(ident)
            shard["memory"] = max(shard["memory"], memory)
        for shard in bins:
            if not shard["cases"]:
                continue
            shard["workers"] = min(workers, len(shard["cases"]))
            shard["seconds"] = round(max(shard.pop("lanes")), 3)
            shard["memory_bytes"] = (
                shard.pop("memory") * shard["workers"] + PARENT_MEMORY_BYTES
            )
            if shard["seconds"] + SETUP_SECONDS >= JOB_MINUTES * 60 * 0.8:
                raise ValueError(f"{view}: planned shard exceeds job headroom")
            shards.append(shard)
    return shards


def proof_matrix(
    selections: dict[str, list[str]],
    case_seconds: int,
    *,
    profile: dict[str, Any] | None = None,
    target: int | None = None,
) -> dict[str, Any]:
    """Balance longest-first lanes within view and memory classes, without sampling."""
    if target is not None and not 1 <= target <= MAX_SHARDS:
        raise ValueError("shard target must be between 1 and 256")
    if profile is None:
        profile = load_profile()
    groups: dict[tuple[str, int], list[tuple[str, float, int]]] = defaultdict(list)
    for view, selected in selections.items():
        if len(selected) != len(set(selected)):
            raise ValueError(f"{view}: duplicate comparison in inventory")
        for ident in selected:
            seconds, memory, workers = case_budget(view, ident, profile, case_seconds)
            groups[view, workers].append((ident, seconds, memory))
    if not groups:
        return {"include": []}
    auto = target is None
    if target is None:
        # Preserve the complete-pass budget while reducing runner starts for
        # changed-module selections. Each view/memory class needs at least one.
        reference_work = 0.0
        for view, identifiers in profile.get("inventory", {}).items():
            for ident in identifiers:
                seconds, _, workers = case_budget(view, ident, profile, case_seconds)
                reference_work += seconds / workers
        selected_work = sum(
            sum(item[1] for item in items) / workers
            for (_, workers), items in groups.items()
        )
        reference_work = reference_work or TARGET_SHARDS * 900
        target = min(
            TARGET_SHARDS,
            max(len(groups), math.ceil(TARGET_SHARDS * selected_work / reference_work)),
        )
    total = sum(map(len, groups.values()))
    limit = min(MAX_SHARDS, total)
    target = min(target, total)
    if len(groups) > target:
        raise ValueError("shard target is smaller than the view/memory classes")
    while True:
        try:
            shards = pack_shards(groups, target)
            break
        except ValueError as failure:
            # A change that adds many unmeasured variants (each assumed to run
            # for CASE_SECONDS alone) needs more runners, not a failed plan.
            # Only the automatic target grows; an explicit target is kept.
            if not auto or target >= limit or "job headroom" not in str(failure):
                raise
            target = min(limit, target + max(1, target // 4))
    shards.sort(key=lambda item: (-item["seconds"], item["view"], item["cases"]))
    for index, shard in enumerate(shards):
        shard["shard"] = index
    return {"include": shards}


def stop_worker(process: subprocess.Popen[Any]) -> None:
    """Kill only this worker's session, including orphaned Yosys process groups."""
    # Stop the launcher first so it cannot start another process group while
    # cleanup enumerates the session. Yosys and its helpers retain this session.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    groups = set()
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = path.read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == process.pid:
                groups.add(int(fields[2]))
        except (OSError, ValueError, IndexError):
            continue
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_shard(
    directory: Path,
    shard: dict[str, Any],
    case_seconds: int,
    *,
    command: list[str] | None = None,
    shard_seconds: float = JOB_MINUTES * 60 - SETUP_SECONDS,
) -> None:
    """Require a passing receipt and zero exit for every module, even after kills."""
    work = directory / shard["view"]
    inventory = json.loads((work / "inventory.json").read_text())
    lookup = {case["id"]: case for case in inventory}
    selected = shard["cases"]
    workers = shard["workers"]
    if (
        not selected
        or len(selected) != len(set(selected))
        or set(selected) - lookup.keys()
        or not 1 <= workers <= MAX_WORKERS
        or not PARENT_MEMORY_BYTES < shard["memory_bytes"] <= CONTAINER_MEMORY_BYTES
    ):
        raise ValueError("invalid shard selection or resource budget")
    receipts = work / "receipts"
    receipts.mkdir(exist_ok=True)
    for ident in selected:
        (receipts / f"{ident}.json").unlink(missing_ok=True)
    pending = list(selected)
    active: dict[str, tuple[subprocess.Popen[Any], float]] = {}
    results: dict[str, dict[str, Any]] = {
        ident: dict(
            id=ident,
            module=lookup[ident]["module"],
            instance=lookup[ident]["instance"],
            status="pending",
            seconds=0,
        )
        for ident in selected
    }
    started = time.monotonic()
    command = command or [
        sys.executable,
        str(ROOT / "tests/yosys_slang_equiv.py"),
        "prove",
    ]

    def write_results() -> None:
        """Preserve a complete inventory even if the supervisor itself is killed."""
        temporary = work / "results.tmp"
        temporary.write_text(json.dumps(list(results.values()), indent=2) + "\n")
        temporary.replace(work / "results.json")

    write_results()

    def record(ident: str, error: str | None, elapsed: float) -> None:
        case = lookup[ident]
        result: dict[str, Any] = dict(
            id=ident,
            module=case["module"],
            instance=case["instance"],
            status="fail" if error else "pass",
            seconds=round(elapsed, 3),
        )
        if error:
            result["error"] = error
            print(
                f"::error::{shard['view']}/{ident} ({case['instance']}): {error}",
                flush=True,
            )
        results[ident] = result
        write_results()
        print(json.dumps(result), flush=True)

    try:
        while pending or active:
            expired = time.monotonic() - started >= shard_seconds
            while pending and len(active) < workers and not expired:
                ident = pending.pop(0)
                results[ident]["status"] = "running"
                write_results()
                print(
                    f"Starting {shard['view']}/{ident} ({lookup[ident]['instance']})",
                    flush=True,
                )
                try:
                    with (receipts / f"{ident}.log").open("wb") as log:
                        process = subprocess.Popen(
                            [
                                *command,
                                "--directory",
                                str(directory),
                                "--view",
                                shard["view"],
                                "--cases",
                                json.dumps([ident]),
                                "--result-file",
                                str(receipts / f"{ident}.json"),
                            ],
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                except OSError as failure:
                    record(ident, f"cannot start comparison worker: {failure}", 0)
                    continue
                active[ident] = process, time.monotonic()
            for ident, (process, case_started) in list(active.items()):
                elapsed = time.monotonic() - case_started
                status = process.poll()
                error = None
                if expired or elapsed > case_seconds:
                    error = (
                        "shard deadline exceeded" if expired else "comparison timed out"
                    )
                    stop_worker(process)
                elif status is None:
                    continue
                elif status != 0:
                    error = (
                        f"comparison worker exited {status}; see receipts/{ident}.log"
                    )
                    stop_worker(process)
                else:
                    try:
                        receipt = json.loads((receipts / f"{ident}.json").read_text())
                        if (
                            len(receipt) != 1
                            or receipt[0]["id"] != ident
                            or receipt[0]["status"] != "pass"
                        ):
                            raise ValueError(
                                "receipt is not a pass for this comparison"
                            )
                    except (OSError, ValueError, KeyError, TypeError) as failure:
                        error = f"missing or invalid comparison result: {failure}"
                    stop_worker(process)
                record(ident, error, elapsed)
                del active[ident]
            if expired:
                for ident in pending:
                    record(
                        ident, "shard deadline exceeded before comparison started", 0
                    )
                pending.clear()
            if active:
                time.sleep(0.1)
    finally:
        for process, _ in active.values():
            stop_worker(process)
        for ident in selected:
            if results[ident]["status"] in ("pending", "running"):
                elapsed = time.monotonic() - active[ident][1] if ident in active else 0
                record(ident, "shard interrupted before comparison completed", elapsed)
        resources: dict[str, Any] = {
            "workers": workers,
            "planned_memory_bytes": shard["memory_bytes"],
        }
        for key, filename in (
            ("cgroup_peak_bytes", "memory.peak"),
            ("cgroup_limit_bytes", "memory.max"),
        ):
            try:
                resources[key] = int((Path("/sys/fs/cgroup") / filename).read_text())
            except (OSError, ValueError):
                resources[key] = None
        (work / "resources.json").write_text(json.dumps(resources, indent=2) + "\n")
    failed = [
        ident for ident in selected if results.get(ident, {}).get("status") != "pass"
    ]
    if failed:
        raise RuntimeError("frontend equivalence failed: " + ", ".join(failed))


def verify_shard_evidence(directory: Path, shard: dict[str, Any]) -> None:
    """Reconcile the exported results, resource record and individual receipts."""
    work = directory / shard["view"]
    selected = shard["cases"]
    results = json.loads((work / "results.json").read_text())
    resources = json.loads((work / "resources.json").read_text())
    receipts = work / "receipts"
    if (
        not selected
        or sorted(r["id"] for r in results) != sorted(selected)
        or any(r["status"] != "pass" for r in results)
        or resources["workers"] != shard["workers"]
        or resources["planned_memory_bytes"] != shard["memory_bytes"]
        or sorted(path.stem for path in receipts.glob("*.json")) != sorted(selected)
    ):
        raise ValueError("Incomplete frontend shard evidence")
    for ident in selected:
        receipt = json.loads((receipts / f"{ident}.json").read_text())
        if (
            len(receipt) != 1
            or receipt[0]["id"] != ident
            or receipt[0]["status"] != "pass"
        ):
            raise ValueError(f"Invalid receipt for {ident}")
