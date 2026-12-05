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

"""Summarize L1D observations without interpreting host execution rates."""

import gzip
import hashlib
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path


def summarize(path):
    """Count hint decisions and check every observed admission guard."""
    path = Path(path)
    regions = {
        "copy_steady_h1": (0x83400000, 524288),
        "copy_steady_h2": (0x83480000, 524288),
        "read_steady_h1": (0x82800000, 524288),
        "read_steady_h2": (0x82880000, 524288),
        "write_steady_h1": (0x84000000, 524288),
        "write_steady_h2": (0x84080000, 524288),
    }
    counts = defaultdict(Counter)
    distances = defaultdict(Counter)
    lookup_spans = defaultdict(Counter)
    first = {}
    idle = {}
    selected = {}
    captured = {}
    checked = {}
    violations = []
    windows = {}
    probe_start = None
    probes = []
    for line in gzip.open(path, "rt") if path.suffix == ".gz" else path.open():
        f = line.split()
        if len(f) < 3:
            continue
        kind, cycle, addr = f[0], int(f[1]), int(f[2], 16)
        kernel = next(
            (k for k, (base, size) in regions.items() if base <= addr < base + size),
            None,
        )
        if kind == "B":
            probe_start = cycle
        if kind == "E" and probe_start is not None:
            probes.append((probe_start, cycle))
            probe_start = None
        if kind == "I":
            idle[cycle] = f
        if kind == "H":
            captured[addr] = cycle
            checked.pop(addr, None)
        if kind == "C":
            checked[addr] = (cycle, int(f[3]))
        if kind == "L":
            selected[addr] = cycle
            prev = idle.get(cycle - 1)
            if (
                prev is None
                or int(prev[2], 16) != addr
                or any(int(x) for x in prev[4:])
            ):
                violations.append(
                    {
                        "cycle": cycle,
                        "reason": "lookup without lowest-priority Idle selection",
                    }
                )
            sample = checked.get(addr)
            if (
                sample is None
                or sample[1] != 0
                or not captured.get(addr, cycle) < sample[0] < cycle - 1
            ):
                violations.append(
                    {"cycle": cycle, "reason": "lookup without registered hint checks"}
                )
        if kind == "A" and len(f) == 8:
            first.setdefault(addr & ~63, cycle)
            if f[3] == "7":
                lookup_cycle = selected.pop(addr, None)
                if lookup_cycle is None:
                    violations.append(
                        {"cycle": cycle, "reason": "acquisition without hint lookup"}
                    )
                elif kernel is not None:
                    lookup_spans[kernel][str(cycle - lookup_cycle)] += 1
                frontier = int(f[5], 16)
                if (
                    int(f[4]) not in (6, 7)
                    or f[6:] != ["1", "1"]
                    or not (frontier < addr <= frontier + 256)
                    or addr // 4096 != frontier // 4096
                ):
                    violations.append(
                        {
                            "cycle": cycle,
                            "reason": "hint acquisition outside endpoint/window/ownership rule",
                        }
                    )
        if kernel is None:
            continue
        if kind in {"S", "A"}:
            window = windows.setdefault(kernel, [cycle, cycle])
            window[1] = cycle
        counts[kernel][kind] += 1
        if kind == "S" and len(f) == 8:
            counts[kernel]["demand_miss_reports"] += int(f[3])
            counts[kernel]["confirmed_reports"] += int(f[5])
            counts[kernel]["replacements"] += int(f[7])
            if f[7] == "1" and addr // 4096 == int(f[4], 16) // 4096:
                counts[kernel]["same_page_replacements"] += 1
        if kind == "A" and len(f) == 8:
            counts[kernel][
                "hint_acquisitions" if f[3] == "7" else "demand_acquisitions"
            ] += 1
            if f[3] == "7":
                distances[kernel][str((addr - int(f[5], 16)) // 32)] += 1
    rows = {
        k: {
            "counts": dict(v),
            "hint_distance_sectors": dict(distances[k]),
            "hint_lookup_to_acquire_cycles": dict(lookup_spans[k]),
        }
        for k, v in counts.items()
    }
    for k, (base, size) in regions.items():
        if not k.startswith("copy") or k not in rows:
            continue
        gaps = [
            first[a + 64] - first[a + 0x400000]
            for a in range(base, base + size - 64, 64)
            if a + 64 in first and a + 0x400000 in first
        ]
        rows[k]["next_source_before_destination_fraction"] = (
            sum(x < 0 for x in gaps) / len(gaps) if gaps else None
        )
        rows[k]["next_source_minus_destination_median"] = (
            statistics.median(gaps) if gaps else None
        )
    if not rows:
        raise ValueError("no kernel observations in L1D log")
    for kernel, row in rows.items():
        if kernel not in windows:
            continue
        begin, end = windows[kernel]
        spans = [
            last - first + 1 for first, last in probes if begin <= first and last <= end
        ]
        row["address_window_cycles"] = [begin, end]
        row["recall_probes"] = len(spans) if probes else None
        row["probe_capture_to_response_median"] = (
            statistics.median(spans) if spans else None
        )
        row["probe_capture_to_response_cycles_sum"] = sum(spans) if probes else None
    return {
        "log_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "kernels": rows,
        "rule_violations": violations[:20],
        "rule_violation_count": len(violations),
    }


def main():
    """Write a compact summary from a plain or compressed observer log."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    record = summarize(args.log)
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return int(record["rule_violation_count"] != 0)


if __name__ == "__main__":
    raise SystemExit(main())
