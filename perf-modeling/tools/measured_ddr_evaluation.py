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

"""Evaluate the measurement-derived opt-in DDR profile on budgets and RTL controls.

The profile sets ddr.latency_cycles = 115 from the stride_128 Little's-Law bound
(zero prefetch, zero stores/writebacks, seven active load endpoints, 0.0016
DTLB walks/line) and ddr.write_latency_cycles = round(115 * wr_x3 / rd_x3) = 81
from the X3 write/read endpoint ratio (28.97302 / 41.00984 = 0.70649). No
per-kernel fitting is performed, and ModelConfig defaults remain unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

TOOLS = Path(__file__).resolve().parent
PERF = TOOLS.parent
sys.path.insert(0, str(PERF))
sys.path.insert(0, str(TOOLS))

import board_calibration as calibration  # noqa: E402
import frost_perf_model as model  # noqa: E402
import lookahead_validation as validation  # noqa: E402

PROFILE_PATH = PERF / "configs/vcu118_sync10i_measured_ddr.json"
VCU_DIR = PERF / "results/vcu118_sync10i"
SERVICE_CAL_PATH = PERF / "results/x3_copy_pair/service_calibration.json"
RTL_REF_PATH = PERF / "results/l1d_lookahead/rtl.json"


def copy_cycles_per_line(mb_per_s: float, cpu_mhz: float) -> float:
    """Convert memcpy throughput (128 moved bytes per 64B line) to CPU cycles/line."""
    return 128.0 * cpu_mhz / mb_per_s


def evaluate(include_historical_rtl: bool = True) -> dict[str, Any]:
    """Run all published budgets and (optionally) all ten historical RTL controls."""
    profile = model.load_config(PROFILE_PATH)
    svc = json.loads(SERVICE_CAL_PATH.read_text(encoding="utf-8"))
    rd_x3 = svc["calibration"]["read_parameter_cycles"]
    wr_x3 = svc["calibration"]["write_parameter_cycles"]
    wr_rd_ratio = wr_x3 / rd_x3
    derived_wr = round(profile.ddr.latency_cycles * wr_rd_ratio)
    if (
        profile.ddr.latency_cycles != 115
        or profile.ddr.write_latency_cycles != derived_wr
    ):
        raise ValueError(
            "measured DDR profile must match rd=115 and wr=round(rd * wr_x3 / rd_x3)"
        )

    manifest, measurements, base_cfg = calibration.load_set(VCU_DIR)
    cpu_mhz = manifest["clocks_mhz"]["cpu"]
    orig_rs = json.loads((VCU_DIR / "residual_study.json").read_text(encoding="utf-8"))
    orig_base = {p["name"]: p for p in orig_rs["cases"]["baseline"]["points"]}
    ceilings = {name: abs(p["residual"]) + 0.05 for name, p in orig_base.items()}

    optin_148 = model.with_config(
        base_cfg,
        "vcu118_sync10i_optin_148",
        l1d_lookahead_hints=True,
        l1d_recall_controller=True,
        l2_coherent_home=True,
        l2_lookup_interval_cycles=10,
        l2_prefetch_room_delay_cycles=2,
    )

    published: dict[str, Any] = {}
    for point in measurements["points"]:
        name = point["name"]
        board = point["value"]
        run_new = calibration.run_kernel(profile, point["kernel"], cpu_mhz)
        res_new = run_new["figure"] / board - 1.0
        ceiling = ceilings[name]
        profile_role = (
            "calibration_bound"
            if name == "stride_128"
            else "inherited_l2_fit"
            if name == "l2_chain"
            else "holdout"
        )
        entry: dict[str, Any] = {
            "kernel": point["kernel"],
            "baseline_role": point["role"],
            "profile_role": profile_role,
            "unit": run_new["unit"],
            "board": board,
            "default_model": orig_base[name]["figure"],
            "default_residual": orig_base[name]["residual"],
            "model": run_new["figure"],
            "residual": res_new,
            "ceiling": ceiling,
            "budget_passed": abs(res_new) <= ceiling,
            "within_ten_percent": abs(res_new) <= 0.10,
            "cycles_per_access": run_new["cycles_per_access"],
        }
        if name == "memcpy":
            run_148 = calibration.run_kernel(optin_148, point["kernel"], cpu_mhz)
            c_board = copy_cycles_per_line(board, cpu_mhz)
            c_148 = copy_cycles_per_line(run_148["figure"], cpu_mhz)
            c_new = copy_cycles_per_line(run_new["figure"], cpu_mhz)
            gap_148 = c_148 - c_board
            removed = c_148 - c_new
            entry["optin_148_model"] = run_148["figure"]
            entry["optin_148_residual"] = run_148["figure"] / board - 1.0
            entry["cycle_accounting"] = {
                "board_cycles_per_line": c_board,
                "optin_148_cycles_per_line": c_148,
                "measured_ddr_cycles_per_line": c_new,
                "initial_gap_cycles_per_line": gap_148,
                "removed_by_measured_ddr_cycles_per_line": removed,
                "removed_fraction": removed / gap_148,
                "remaining_cycles_per_line": c_new - c_board,
            }
        published[name] = entry

    historical: list[dict[str, Any]] = []
    if include_historical_rtl:
        ref = json.loads(RTL_REF_PATH.read_text(encoding="utf-8"))
        for latency in (80, 160):
            cfg = validation.config(latency)
            for kname in (
                "copy_steady_h2",
                "read_steady_h2",
                "write_steady_h2",
                "chase_l2",
                "chase_dram",
            ):
                build, dirty, warm, nbytes = validation.kernels()[kname]
                res = validation.run_body(cfg, build, dirty, warm)
                units = nbytes // 64 if nbytes else validation.HOPS
                rtl_cycles = ref[str(latency)][kname]["cycles"]
                err = res["cycles"] / rtl_cycles - 1.0
                historical.append(
                    {
                        "latency": latency,
                        "kernel": kname,
                        "rtl_cycles": rtl_cycles,
                        "model_cycles": res["cycles"],
                        "excess_cycles_per_unit": (res["cycles"] - rtl_cycles) / units,
                        "residual": err,
                        "passed": abs(err) <= 0.05,
                    }
                )

    source_paths = [
        Path(__file__),
        PROFILE_PATH,
        PERF / "frost_perf_model.py",
        PERF / "tools/board_calibration.py",
        PERF / "tools/lookahead_validation.py",
        SERVICE_CAL_PATH,
        VCU_DIR / "measurements.json",
        VCU_DIR / "residual_study.json",
    ]
    sources = {
        str(p.relative_to(PERF)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in source_paths
    }

    pub_pass = sum(1 for v in published.values() if v["budget_passed"])
    rtl_pass = sum(1 for v in historical if v["passed"])
    return {
        "profile": str(PROFILE_PATH.relative_to(PERF)),
        "configuration": model.configuration_record(profile),
        "derivation": {
            "read_latency_cycles": profile.ddr.latency_cycles,
            "read_source": "vcu118_sync10i stride_128 Little's-Law bound (7 active L1D load endpoints, 0.0016 DTLB walks/line, zero prefetch/stores/writebacks)",
            "x3_read_parameter_cycles": rd_x3,
            "x3_write_parameter_cycles": wr_x3,
            "x3_write_to_read_ratio": wr_rd_ratio,
            "write_latency_cycles": profile.ddr.write_latency_cycles,
            "per_kernel_fitting": False,
        },
        "default_changed": False,
        "published_summary": {
            "passed": pub_pass,
            "total": len(published),
            "within_ten_percent": sum(
                1 for v in published.values() if v["within_ten_percent"]
            ),
            "all_passed": pub_pass == len(published),
        },
        "published": published,
        "historical_rtl_summary": {
            "passed": rtl_pass,
            "total": len(historical),
            "all_passed": bool(historical) and rtl_pass == len(historical),
            "note": "Historical 699b7068 RTL simulations use a symmetric constant-latency DDR stub (latency + 24) with the opt-in CoherentHome and recall/lookahead L1D.",
        },
        "historical_rtl": historical,
        "sources": sources,
    }


def main() -> int:
    """Run evaluation and write JSON output."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--skip-historical-rtl",
        action="store_true",
        help="Evaluate only the ten published vcu118_sync10i budgets.",
    )
    args = parser.parse_args()
    result = evaluate(include_historical_rtl=not args.skip_historical_rtl)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
