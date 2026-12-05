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

"""Reproduce isolated residual experiments without searching fitted latencies."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import board_calibration as calibration


def experiments(
    manifest: dict[str, Any], capture: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Separate sourced service constraints from explicitly diagnostic controls."""
    if capture["rtl_commit"] != manifest["build"]["upstream_commit"]:
        raise ValueError("lookup capture and measurement revisions differ")
    ratio = manifest["clocks_mhz"]["cpu"] / manifest["clocks_mhz"]["l2_home"]
    if ratio < 1 or ratio != int(ratio):
        raise ValueError("the study requires an integral CPU/home ratio")
    intervals = capture["interval_cycles"]
    if len(intervals) < 10 or len(set(intervals)) != 1:
        raise ValueError("lookup capture must demonstrate a constant service interval")
    lookup = int(ratio) * intervals[0]
    room = int(ratio)
    variants: dict[str, dict[str, Any]] = {
        "baseline": {},
        "lookup_service": {"l2_lookup_interval_cycles": lookup},
        "registered_room": {"l2_prefetch_room_delay_cycles": room},
        "lookup_and_room": {
            "l2_lookup_interval_cycles": lookup,
            "l2_prefetch_room_delay_cycles": room,
        },
        "prefetch_disabled_control": {"l2_prefetch": False},
        "release_doubled_control": {"coherence_release_cycles": 16},
        "hit_path_control": {"l1d_hit_path": True},
        "hints_enabled_control": {"l1d_lookahead_hints": True},
        "cpu_clock_control": {"l2_clock_cycles": 1},
        "cpu_clock_lookup_and_room_control": {
            "l2_clock_cycles": 1,
            "l2_lookup_interval_cycles": lookup,
            "l2_prefetch_room_delay_cycles": room,
        },
    }
    return {
        name: {"l2_clock_cycles": room, **changes} for name, changes in variants.items()
    }


def study(directory: Path) -> dict[str, Any]:
    """Measure every experiment against every published point, retaining counters."""
    manifest, measurements, baseline = calibration.load_set(directory)
    if manifest["name"] != "vcu118_sync10i":
        raise ValueError("the diagnostic controls describe vcu118_sync10i only")
    capture_path = directory / "home_lookup.json"
    capture = json.loads(capture_path.read_text(encoding="utf-8"))
    paths = [
        directory / name
        for name in (
            "manifest.json",
            "measurements.json",
            "model_config.json",
            "home_lookup.json",
            "main_reference.json",
        )
    ]
    paths.extend(
        calibration.PERF / name
        for name in (
            "frost_perf_model.py",
            "board_workloads.py",
            "tools/board_calibration.py",
            "tools/residual_study.py",
        )
    )
    hashes = {
        str(path.relative_to(calibration.PERF)): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in paths
    }
    cases = {}
    for name, changes in experiments(manifest, capture).items():
        config = calibration.model.with_config(baseline, baseline.name, **changes)
        points = []
        for point in measurements["points"]:
            run = calibration.run_kernel(
                config, point["kernel"], manifest["clocks_mhz"]["cpu"]
            )
            points.append(
                {
                    "name": point["name"],
                    "role": point["role"],
                    "measured": point["value"],
                    "unit": point["unit"],
                    "residual": run["figure"] / point["value"] - 1,
                    **run,
                }
            )
        cases[name] = {"changes": changes, "points": points}
        print(
            name,
            [(p["name"], round(100 * p["residual"], 2)) for p in points],
            flush=True,
        )
    if any(
        hashlib.sha256((calibration.PERF / path).read_bytes()).hexdigest() != digest
        for path, digest in hashes.items()
    ):
        raise RuntimeError(
            "study sources changed during execution; rerun against stable sources"
        )
    return {
        "data_set": manifest["name"],
        "sources": hashes,
        "configuration": calibration.model.configuration_record(
            baseline, include_null_write_latency=True
        ),
        "fixed_latencies": {
            "l2_data_cycles": baseline.l2_data_cycles,
            "ddr.latency_cycles": baseline.ddr.latency_cycles,
        },
        "cases": cases,
    }


def main() -> int:
    """Write the full experiment results; controls are never applied as defaults."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-set", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    record = study(args.data_set.resolve())
    args.out.write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
