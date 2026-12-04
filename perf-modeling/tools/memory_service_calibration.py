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

"""Derive memory-service constraints without fitting application throughput.

The result calibrates the behavioral RTL endpoint's latency parameter, using
matching home occupancy counters. It is NOT a FrostPipeline configuration:
the pipeline's transport stages and current-main store/DMA paths must pass
their independent checks before these numbers can become its defaults.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

PERF = Path(__file__).resolve().parents[1]


def ratio(numerator: float, denominator: float) -> float | None:
    """Keep an absent event distinct from a measured zero latency."""
    return numerator / denominator if denominator else None


def measures(row: dict[str, Any]) -> dict[str, float | None]:
    """Use the documented home boundary; 120 is occupancy, not DDR service."""
    reads = row["hpm5"] + row["hpm6"]
    pc = row["pc"]
    serial = row["application"] == "dram_timing" or row["kernel"].startswith("chase")
    units = row["bytes"] if serial else row["bytes"] / 64
    return {
        "cycles": row["cycles"],
        "cycles_per_unit": row["cycles"] / units,
        "instructions": row["instret"],
        "memory_reads": reads,
        "memory_reads_per_unit": reads / units,
        "prefetch_share": ratio(row["hpm5"], reads),
        "writebacks": pc[117],
        "writebacks_per_unit": pc[117] / units,
        "fill_residence_cycles": ratio(pc[120], reads),
        "write_response_cycles": ratio(pc[134], pc[117]),
        "sq_full_fraction": row["hpm8"] / row["cycles"],
        # The counter snapshot encloses the narrower rdcycle window. Keep
        # ratios slightly above one rather than silently clamping them.
        "pause_to_cycle_bracket_ratio": pc[139] / row["cycles"],
        "dma_accepted": pc[140],
        "handler_duty_upper_bound": row.get("handler_duty_upper_bound"),
        "handler_steady_duty_upper_bound": row.get("handler_steady_duty_upper_bound"),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Recheck the five-run, overlap and complete-handler acceptance gates."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    identities = set()
    for row in rows:
        identity = (row["run"], row["kernel"])
        if identity in identities:
            raise ValueError("duplicate run/kernel")
        identities.add(identity)
        if len(row["pc"]) != 141 or any(x < 0 for x in row["pc"]):
            raise ValueError("invalid counter vector")
        if not row["cycles"] or not row["bytes"]:
            raise ValueError("empty window")
        if not row["continuous_overlap_valid"] or row["refused_starts"]:
            raise ValueError("DMA overlap or start gate failed")
        if row["periodic_duty_valid"] is not True:
            raise ValueError("missing or failed complete-handler duty gate")
        if "_dmap" in row["kernel"]:
            if (
                row.get("interrupts", 0) < 1
                or row.get("handler_duty_upper_bound", 1) >= 0.005
                or row.get("handler_steady_duty_upper_bound", 1) > 0.004
            ):
                raise ValueError("periodic duty or reserve gate failed")
        groups[row["application"] + "/" + row["kernel"]].append(row)
    result = {}
    for name, group in sorted(groups.items()):
        cycles = [row["cycles"] for row in group]
        median = statistics.median(cycles)
        spread = (max(cycles) - min(cycles)) / median
        tolerance = 0.01 if "chase" in name else 0.02
        if len(group) < 5 or spread > tolerance:
            raise ValueError(f"repeatability gate failed: {name}")
        metrics = [measures(row) for row in group]
        medians = {}
        ranges = {}
        for key in metrics[0]:
            values = [row[key] for row in metrics if row[key] is not None]
            medians[key] = statistics.median(values) if values else None
            ranges[key] = [min(values), max(values)] if values else None
        result[name] = {
            "runs": len(group),
            "spread": spread,
            "median": medians,
            "range": ranges,
        }
    return result


def controls(captures: list[dict[str, Any]]) -> tuple[dict[str, Any], dict]:
    """Measure the counter-to-endpoint offset on serial, clean RTL windows."""
    read, write = [], []
    rows = {}
    for capture in captures:
        latency = capture["latency"]
        for record in capture["records"]:
            row = {"application": capture["application"], **record}
            key = row["application"] + "/" + row["kernel"]
            rows[(key, latency)] = measures(row)
            if row["application"] == "dram_timing" and row["kernel"] in {
                "chase_dram",
                "row_hits",
                "row_conflicts",
                "refresh_samples",
            }:
                measured = measures(row)["fill_residence_cycles"]
                read.append(
                    {
                        "kernel": key,
                        "latency": latency,
                        "offset": measured - latency,
                        "fills": row["hpm5"] + row["hpm6"],
                        "slot_cycles": row["pc"][120],
                    }
                )
            if row["application"] == "copy_pair" and row["kernel"] == "read_dirty":
                measured = measures(row)["write_response_cycles"]
                write.append(
                    {"kernel": key, "latency": latency, "offset": measured - latency}
                )
    if len(read) != 12 or len(write) != 1:
        raise ValueError("missing boundary control")
    offset = min(row["offset"] for row in read)
    for row in read:
        row["extra_slot_cycles"] = (
            row["slot_cycles"] - (row["latency"] + offset) * row["fills"]
        )
        # Several snapshots include one extra occupied-slot edge. Retain
        # it explicitly; do not turn it into a per-request latency fit.
        if row["extra_slot_cycles"] not in (0, 1):
            raise ValueError("read counter offset exceeds one boundary edge")
    return {
        "read": read,
        "write": write,
        "read_offset": offset,
        "write_offset": write[0]["offset"],
    }, rows


def histogram_summary(histogram: list[int]) -> dict[str, Any]:
    """Report a relative tail threshold that also applies to constant-latency RTL."""
    count = sum(histogram)
    if count == 0 or any(x < 0 for x in histogram):
        raise ValueError("empty or invalid histogram")
    mode = max(range(len(histogram)), key=histogram.__getitem__)

    def quantile(fraction: float) -> int:
        total = 0
        for value, n in enumerate(histogram):
            total += n
            if total >= math.ceil(count * fraction):
                return value
        raise AssertionError("missing histogram quantile")

    threshold = mode + 20
    return {
        "count": count,
        "mode": mode,
        "p99": quantile(0.99),
        "p999": quantile(0.999),
        "max": max(i for i, n in enumerate(histogram) if n),
        "tail_threshold_exclusive": threshold,
        "tail_rate": sum(histogram[threshold + 1 :]) / count,
    }


def derive(directory: Path, simulation: Path) -> dict[str, Any]:
    """Freeze service estimates independently of the throughput holdouts."""
    rows = [
        json.loads(line)
        for line in (directory / "measurements.jsonl").read_text().splitlines()
    ]
    manifest = json.loads((directory / "manifest.json").read_text())
    if any(
        not run["ecc_clean"]
        for source in manifest["sources"].values()
        for run in source["runs"]
    ):
        raise ValueError("ECC qualification failed")
    summaries = summarize(rows)
    sims = json.loads(simulation.read_text())
    simulation_manifest = simulation.with_name("manifest.json")
    sim_sources = json.loads(simulation_manifest.read_text())["source_sha256"]
    for name in (
        "hw/rtl/lib/cache/coherence_home.sv",
        "sw/lib/src/perf_capture.c",
        "sw/apps/dram_timing/dram_timing.c",
    ):
        if manifest["source_files"][name] != sim_sources[name]:
            raise ValueError(f"boundary control source differs: {name}")
    boundary, sim_rows = controls(sims["captures"])
    read = summaries["copy_pair/chase_dram"]["median"]["fill_residence_cycles"]
    write = summaries["copy_pair/read_dirty"]["median"]["write_response_cycles"]
    read_parameter = read - boundary["read_offset"]
    write_parameter = write - boundary["write_offset"]
    calibrated = {
        "scope": "Behavioral RTL endpoint parameters; not a pipeline configuration.",
        "read_source": "copy_pair/chase_dram: pc[120] / (hpm5 + hpm6)",
        "write_source": "copy_pair/read_dirty: pc[134] / pc[117]",
        "read_counter_cycles": read,
        "write_counter_cycles": write,
        "read_parameter_cycles": read_parameter,
        "write_parameter_cycles": write_parameter,
        "nearest_integer_read_parameter": round(read_parameter),
        "nearest_integer_write_parameter": round(write_parameter),
        "application_cycles_used_to_fit": False,
    }
    # Interpolation between measured controls is a diagnostic transfer curve,
    # not a newly executed simulator or a prediction from FrostPipeline.
    holdouts = {}
    for name in (
        "chase_dram",
        "chase_dram_dirty",
        "row_hits",
        "row_conflicts",
        "seven_banks",
        "one_bank",
    ):
        key = "dram_timing/" + name
        lo = sim_rows[(key, 38)]["cycles_per_unit"]
        hi = sim_rows[(key, 80)]["cycles_per_unit"]
        interpolated = lo + (hi - lo) * (read_parameter - 38) / (80 - 38)
        actual = summaries[key]["median"]["cycles_per_unit"]
        holdouts[key] = {
            "interpolated_rtl_cycles_per_unit": interpolated,
            "measured_cycles_per_unit": actual,
            "cycle_residual": interpolated / actual - 1,
        }
    pairs = {}
    for first, second in (
        ("copy_clean", "copy_dirty"),
        ("write_clean", "write_dirty"),
        ("read_clean", "read_dirty"),
        ("copy_steady_h1", "copy_steady_h2"),
        ("copy_offset_h1", "copy_offset_h2"),
        ("copy_steady_h1", "copy_offset_h1"),
        ("copy_steady_h2", "copy_offset_h2"),
        ("write_steady_h1", "write_steady_h2"),
        ("read_steady_h1", "read_steady_h2"),
    ):
        a, b = (summaries["copy_pair/" + key]["median"] for key in (first, second))
        pairs[first + ":" + second] = {
            "cycle_ratio": b["cycles"] / a["cycles"],
            "prefetch_share_change": b["prefetch_share"] - a["prefetch_share"],
        }
    dma = {}
    for plain, continuous, periodic in (
        ("copy_steady_h1", "copy_dma_h1", "copy_dmap_h1"),
        ("copy_steady_h2", "copy_dma_h2", "copy_dmap_h2"),
        ("read_steady_h1", "read_dma_h1", "read_dmap_h1"),
        ("read_steady_h2", "read_dma_h2", "read_dmap_h2"),
        ("stride16", "stride16_dma", "stride16_dmap"),
        ("stride32", "stride32_dma", "stride32_dmap"),
    ):
        base = summaries["copy_pair/" + plain]["median"]
        for name in (continuous, periodic):
            observed = summaries["copy_pair/" + name]["median"]
            dma[name] = {
                "reference": plain,
                "cycle_increase": observed["cycles"] / base["cycles"] - 1,
                "pause_to_cycle_bracket_ratio": observed[
                    "pause_to_cycle_bracket_ratio"
                ],
                "prefetch_share": observed["prefetch_share"],
                "dma_accepted": observed["dma_accepted"],
                "handler_duty_upper_bound": observed["handler_duty_upper_bound"],
            }
    samples = json.loads((directory / "refresh_samples.json").read_text())
    native_hist = [histogram_summary(sample["histogram"]) for sample in samples]
    sim_hist = {
        str(c["latency"]): histogram_summary(c["samples"]["histogram"])
        for c in sims["captures"]
        if c.get("samples")
    }
    settings = manifest["ddr"]
    scale = settings["tck_ps"] / manifest["cpu_period_ps"]
    ip_cycles = {
        key: settings[key] * scale
        for key in ("trcd_clocks", "trp_clocks", "trfc_clocks", "trefi_clocks")
    }
    measured_row_penalty = (
        summaries["dram_timing/row_conflicts"]["median"]["cycles_per_unit"]
        - summaries["dram_timing/row_hits"]["median"]["cycles_per_unit"]
    )
    contrasts = {}
    for label, first, second in (
        ("row_conflict", "row_hits", "row_conflicts"),
        ("bank_group", "seven_banks", "one_bank"),
    ):
        a, b = "dram_timing/" + first, "dram_timing/" + second
        observed = (
            summaries[b]["median"]["cycles_per_unit"]
            - summaries[a]["median"]["cycles_per_unit"]
        )
        control = (
            holdouts[b]["interpolated_rtl_cycles_per_unit"]
            - holdouts[a]["interpolated_rtl_cycles_per_unit"]
        )
        contrasts[label] = {
            "measured_increment_cycles": observed,
            "constant_latency_rtl_increment_cycles": control,
            "increment_beyond_control_cycles": observed - control,
        }
    paths = [
        directory / name
        for name in ("manifest.json", "measurements.jsonl", "refresh_samples.json")
    ]
    native_tail = statistics.median(h["tail_rate"] for h in native_hist)
    tail_errors = {
        key: (
            h["tail_rate"] / native_tail - 1
            if native_tail
            else float(bool(h["tail_rate"]))
        )
        for key, h in sim_hist.items()
    }
    paths += [
        simulation,
        simulation_manifest,
        Path(__file__),
        PERF / "frost_perf_model.py",
        PERF / "capture_workloads.py",
    ]
    return {
        "accepted_windows": len(rows),
        "groups": summaries,
        "boundary_controls": boundary,
        "calibration": calibrated,
        "holdout_scope": "Linear interpolation of L38/L80 RTL controls, not a new execution or pipeline prediction. Controls retain equal read/write latency.",
        "interpolated_rtl_holdouts": holdouts,
        "copy_pairs": pairs,
        "dma": dma,
        "refresh": {
            "measured": native_hist,
            "constant_latency_rtl": sim_hist,
            "tail_relative_tolerance": 0.2,
            "constant_latency_tail_residuals": tail_errors,
            "constant_latency_tail_passed": all(
                abs(e) <= 0.2 for e in tail_errors.values()
            ),
            "ordered_deltas_are_absolute_timestamps": False,
        },
        "ddr_configuration_cpu_cycles": ip_cycles,
        "measured_row_conflict_increment_cycles": measured_row_penalty,
        "paired_contrasts": contrasts,
        "default_configuration_changed": False,
        "accepted_for_pipeline": False,
        "unresolved": [
            "Full-line acquisition is optional; end-to-end copy/home accuracy still blocks adoption.",
            "The optional disjoint-buffer DMA path and pause still require end-to-end validation.",
            "A constant-latency endpoint cannot produce the measured refresh tail.",
            "Aggregate write response means do not identify bus direction switches or queue watermarks.",
            "The historical profile has different RTL, clocks and translation; this capture does not refit it.",
        ],
        "sources": {
            str(p.relative_to(PERF)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in paths
        },
    }


def store_witness(
    latencies: list[int], full_line_stores: bool = False, shift: int = 3
) -> list[dict[str, Any]]:
    """Show the cold-write read count independently of the DDR latency choice.

    Warm instruction fetches and a disjoint clean cache avoid readout and
    startup fetch traffic. The witness defaults to shift 3 and uses captured write
    addresses; it is a transaction-count check, not an application cycle fit.
    """
    sys.path.insert(0, str(PERF))
    sys.path.insert(0, str(PERF / "tools"))
    import board_calibration
    import capture_workloads
    import frost_perf_model as model

    results = []
    for latency in latencies:
        config = model.ModelConfig(
            l1d_bytes=(128 << 10) >> shift,
            l2_bytes=(2 << 20) >> shift,
            l1d_lookahead_hints=True,
            l1d_recall_controller=True,
            l2_coherent_home=True,
            l2_lookup_interval_cycles=4,
            l2_prefetch_room_delay_cycles=None,
            l1d_full_line_stores=full_line_stores,
            ddr=model.DdrConfig(latency_cycles=latency),
        )
        builder = model.ProgramBuilder()
        capture_workloads.build_capture(builder, "write_clean", shift=shift)
        pipeline = board_calibration.MeasuredPipeline(config, builder.ops, 0)
        board_calibration.precondition(pipeline, 0)
        result = pipeline.run(max_cycles=2_000_000)
        reads_at_retirement = result["memory"]["ddr"]["stats"].get("reads", 0)
        # Retirement may leave committed stores in the SQ and records. Drain
        # them before dividing by the number of complete written lines.
        memory = pipeline.memory
        while (
            pipeline.committed_stores
            or memory.l1d.records
            or memory.l1d.mshrs
            or memory.l1d._used_mshr_slots
            or memory.l1d._used_wb_slots
            or memory.l2.mshrs
            or memory.l2._home_live
            or memory.l2._engine_count
            or memory.l2._used_wb_slots
            or memory.prefetcher.live
            or memory.prefetcher.offers
            or memory.prefetcher.observations
            or memory.prefetcher._candidate()
        ):
            if pipeline.loop.cycle - result["cycles"] > 100_000:
                raise RuntimeError("store witness did not drain")
            pipeline.loop.run_ready()
            pipeline._drain_stores()
            memory.l1d.step()
            memory.l1d.service_replays()
            memory.l1d.step_after_loads()
            pipeline.loop.cycle += 1
        lines = (512 << 10 >> shift) // 64
        reads = memory.controller.summary()["stats"].get("reads", 0)
        results.append(
            {
                "latency": latency,
                "lines_written": lines,
                "memory_reads_at_retirement": reads_at_retirement,
                "memory_reads": reads,
                "reads_per_written_line": reads / lines,
                "cycles": result["cycles"],
                "micro_ops": len(builder.ops),
                "drained_at_cycle": pipeline.loop.cycle,
                "drained_l1d_occupancy": memory.l1d.occupancy(),
                "drained_l2_occupancy": memory.l2.occupancy(),
                "l1d": dict(memory.l1d.stats),
                "l2": dict(memory.l2.stats),
                "configuration": model.configuration_record(config),
            }
        )
    return results


def main() -> int:
    """Write reproducible constraints and, optionally, the structural witness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-set", type=Path, default=PERF / "results/x3_copy_pair")
    parser.add_argument(
        "--simulation",
        type=Path,
        default=PERF / "results/capture_simulation/measurements.json",
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--store-witness", action="store_true")
    parser.add_argument("--full-line-stores", action="store_true")
    parser.add_argument("--shift", type=int, choices=range(4), default=3)
    parser.add_argument("--latencies", type=int, nargs="+")
    args = parser.parse_args()
    report = derive(args.data_set, args.simulation)
    if args.store_witness:
        report["store_witness"] = store_witness(
            args.latencies
            or [0, report["calibration"]["nearest_integer_read_parameter"], 80],
            args.full_line_stores,
            args.shift,
        )
        measured_reads = report["groups"]["copy_pair/write_clean"]["median"][
            "memory_reads_per_unit"
        ]
        errors = [
            abs(row["reads_per_written_line"] - measured_reads)
            for row in report["store_witness"]
        ]
        report["store_traffic_gate"] = {
            "measured_reads_per_written_line": measured_reads,
            "absolute_tolerance": 0.02,
            "absolute_errors": errors,
            "passed": all(error <= 0.02 for error in errors),
        }
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps(report["calibration"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
