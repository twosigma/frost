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

"""Bound the published dependent chase under the literal DDR service contract.

This is a conditional lower bound, not a new prediction or a fitted latency.
It omits transport, load return, arithmetic, recalls, and all contention.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import board_calibration as calibration


def window_bound(ops, warm_ops, retire_width, rob_entries, accesses, hop_cycles):
    """Allow every load in a full ROB and one further partial hop for free."""
    last_start = warm_ops + retire_width - 1
    remaining = sum(op.kind == "load" for op in ops[last_start:])
    overlap = max(
        sum(op.kind == "load" for op in ops[start : start + rob_entries])
        for start in range(len(ops))
    )
    complete_hops = remaining - overlap - 1
    if complete_hops <= 0:
        raise ValueError("window too small for this bound")
    # Earlier retirement gives a larger denominator and a weaker bound.
    credited_accesses = (len(ops) - warm_ops) / len(ops) * accesses
    return {
        "remaining_loads_at_latest_start": remaining,
        "free_completed_loads_in_full_rob": overlap,
        "free_partial_hops": 1,
        "complete_serial_hops": complete_hops,
        "maximum_credited_accesses": credited_accesses,
        "minimum_cycles_per_reported_access": complete_hops
        * hop_cycles
        / credited_accesses,
    }


def derive(schedules: list[dict]) -> dict:
    """Check the workload assumptions, then apply source stages to the old service."""
    perf = calibration.PERF
    directory = perf / "results/vcu118_sync10i"
    manifest, measurements, config = calibration.load_set(directory)
    builder = calibration.model.ProgramBuilder()
    kernel = calibration.board_workloads.KERNELS["dram_chase"]
    kernel.build(builder)
    ops = builder.ops
    loads = [op for op in ops if op.kind == "load"]
    addresses = [op.data_address for op in loads]
    if len(set(addresses)) != len(addresses):
        raise ValueError("chase revisits a line")
    if not all(a % 64 == 0 and a < calibration.FILL_BASE for a in addresses):
        raise ValueError("alignment or unrelated precondition assumption changed")
    # With no successor matches, four rotating unconfirmed entries retain
    # exactly the preceding four observations. No home prefetch can issue.
    successor_matches = sum(
        address == previous + 64
        for i, address in enumerate(addresses)
        for previous in addresses[max(0, i - 4) : i]
    )
    if successor_matches:
        raise ValueError("home stream can confirm")
    # Each load depends on add, which depends on shift, which depends on
    # the previous load. Check this rather than relying on the kernel name.
    for previous, current in zip(loads, loads[1:]):
        dep = current
        for _ in range(3):
            if len(dep.depends_on) != 1:
                raise ValueError("chase dependency changed")
            dep = ops[dep.depends_on[0]]
        if dep is not previous:
            raise ValueError("loads can overlap independently")
    if (
        config.ddr.latency_jitter
        or config.ddr.reorder
        or config.ddr.controller != "behavioral"
    ):
        raise ValueError("DDR service contract changed")

    # These edge counts are derived from 699b7068's state machines; both
    # captures must actually observe them. They are not applied to the model.
    stages = {
        "read_selection_to_A": 4,
        "D_to_first_decision_demand": 9,
        "fill_decision_to_memory": 2,
        "memory_response_to_primary_G": 3,
    }
    for capture in schedules:
        if not capture["passed"]:
            raise ValueError("schedule observer failed")
        for name, cycles in stages.items():
            if capture["spans"][name]["min"] != cycles:
                raise ValueError(f"missing minimum witness: {name}")
    home_cycles = sum(
        value for name, value in stages.items() if name != "read_selection_to_A"
    )
    hop_cycles = (
        config.ddr.latency_cycles
        + stages["read_selection_to_A"]
        + home_cycles * config.l2_clock_cycles
    )
    window = window_bound(
        ops,
        int(len(ops) * kernel.warm_fraction),
        config.retire_width,
        config.rob_entries,
        kernel.accesses,
        hop_cycles,
    )
    measured = next(
        p["value"] for p in measurements["points"] if p["name"] == "dram_chase"
    )
    before = json.loads((perf / "results/l1d_lookahead_r2/before.json").read_text())
    old_error = next(
        p["residual"]
        for p in before["cases"]["baseline"]["points"]
        if p["name"] == "dram_chase"
    )
    ns = (
        window["minimum_cycles_per_reported_access"]
        / manifest["clocks_mhz"]["cpu"]
        * 1000
    )
    regression_ceiling = measured * (1 + abs(old_error) + 0.05)
    sources = [
        perf / "frost_perf_model.py",
        perf / "board_workloads.py",
        perf / "tools/board_calibration.py",
        Path(__file__),
        directory / "model_config.json",
        directory / "manifest.json",
        directory / "measurements.json",
        perf / "results/l1d_lookahead_r2/before.json",
    ]
    return {
        "scope": "Faithful source stages with unchanged literal DDR service; not a new model prediction.",
        "stages": stages,
        "home_period_cpu_cycles": config.l2_clock_cycles,
        "ddr_service_cpu_cycles": config.ddr.latency_cycles,
        "minimum_serial_hop_cpu_cycles": hop_cycles,
        "micro_ops": len(ops),
        "unique_loads": len(loads),
        "home_successor_matches": successor_matches,
        "L1D_adjacent_sector_matches": 0,
        "window": window,
        "minimum_ns_per_reported_load": ns,
        "measured_ns_per_load": measured,
        "minimum_residual": ns / measured - 1,
        "round1_residual": old_error,
        "absolute_error_growth_budget": 0.05,
        "maximum_ns_within_regression_budget": regression_ceiling,
        "regression_budget_impossible_with_literal_service": ns > regression_ceiling,
        "broad_tolerance": 0.10,
        "broad_tolerance_excluded_by_this_bound": ns > measured * 1.10,
        "omitted_nonnegative_costs": [
            "Acquire-to-D transport",
            "home-to-memory bridge and clock crossing",
            "grant acceptance to load response",
            "dependent integer operations",
            "replacement recalls",
            "arbitration and backpressure",
            "return and retirement",
        ],
        "sources_sha256": {
            str(p.relative_to(perf)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sources
        },
    }


def main() -> None:
    """Write the conditional bound from two successful independent captures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schedules", type=Path, nargs=2)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = derive([json.loads(p.read_text()) for p in args.schedules])
    result["schedule_summaries_sha256"] = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in args.schedules
    }
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
