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

"""Validate PAIR captures and retain raw records with repeatability statistics."""

import argparse
import hashlib
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any


GROUPS = {
    "copy_pair_main_pairs": 6,
    "copy_pair_main_steady": 8,
    "copy_pair_main_chases": 3,
    "copy_pair_main_dma_cont": 6,
    "copy_pair_main_dma_periodic": 6,
    "copy_pair_main_strides": 2,
    "dram_timing_main_chases": 2,
    "dram_timing_main_rows": 2,
    "dram_timing_main_refresh": 1,
    "dram_timing_main_banks": 2,
}


def read_capture(path: Path) -> dict[str, Any]:
    """Require a successful program and complete, nonzero measured windows."""
    text = path.read_text(errors="replace").replace("\r", "\n")
    if not re.search(r"^<<PASS>>", text, re.M):
        raise ValueError(f"{path.name}: no final success marker")
    if re.search(r"<<FAIL>>|ERROR word=|trap=", text):
        raise ValueError(f"{path.name}: failed data or trap check")
    counts = re.findall(r"CAPTURE pc_count=(\d+)", text)
    if len(counts) != 1:
        raise ValueError(f"{path.name}: expected exactly one program execution")
    records = []
    names = set()
    for raw in re.findall(r"^PAIR [^\n]+", text, re.M):
        fields = dict(part.split("=", 1) for part in raw.split()[1:])
        name = fields.pop("kernel")
        if name in names:
            raise ValueError(f"{path.name}: duplicate window {name}")
        names.add(name)
        pc = [int(x) for x in fields.pop("pc", "").split(",") if x]
        if len(pc) != int(counts[0]):
            raise ValueError(f"{path.name}: truncated profiling counters")
        row: dict[str, Any] = {key: int(value) for key, value in fields.items()}
        if not row.get("cycles") or not row.get("bytes"):
            raise ValueError(f"{path.name}: zero-length window")
        row.update(kernel=name, pc=pc, raw=raw)
        row["continuous_overlap_valid"] = not (
            "_dma" in name and "_dmap" not in name
        ) or bool(row["dma_busy_end"])
        row["periodic_duty_valid"] = (
            row["refused_starts"] == 0 and row["isr_cycles"] / row["cycles"] < 0.005
        )
        records.append(row)
    if not records:
        raise ValueError(f"{path.name}: no PAIR records")
    matched = re.fullmatch(r"(.+)_L(38|80|160)\.log", path.name)
    if matched and matched[1] in GROUPS and len(records) != GROUPS[matched[1]]:
        raise ValueError(f"{path.name}: missing kernel records")
    return {
        "log": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "latency": int(matched[2]) if matched else None,
        "records": records,
    }


def summarize(captures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute spread within each kernel and service setting, preserving all runs."""
    groups: dict[tuple[str, int | None], list[int]] = defaultdict(list)
    for capture in captures:
        for row in capture["records"]:
            groups[(row["kernel"], capture["latency"])].append(row["cycles"])
    result = []
    for (kernel, latency), values in sorted(
        groups.items(), key=lambda item: str(item[0])
    ):
        median = statistics.median(values)
        spread = (max(values) - min(values)) / median
        result.append(
            {
                "kernel": kernel,
                "latency": latency,
                "runs": len(values),
                "median_cycles": median,
                "spread": spread,
                "more_repetitions": spread > (0.01 if "chase" in kernel else 0.02),
            }
        )
    return result


def main() -> None:
    """Write validated records or fail before any calibration consumes them."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--require-matrix", action="store_true")
    args = parser.parse_args()
    if args.require_matrix:
        required = {
            f"{entry}_L{latency}.log" for entry in GROUPS for latency in (38, 80, 160)
        }
        missing = required - {path.name for path in args.logs}
        if missing:
            parser.error("missing simulations: " + ", ".join(sorted(missing)))
    try:
        captures = [read_capture(path) for path in args.logs]
    except ValueError as error:
        parser.error(str(error))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps({"captures": captures, "summary": summarize(captures)}, indent=2)
        + "\n"
    )
    print(
        f"Validated {len(captures)} executions, {sum(len(c['records']) for c in captures)} windows"
    )


if __name__ == "__main__":
    main()
