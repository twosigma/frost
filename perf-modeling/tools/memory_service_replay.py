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

"""Fit independent DDR service means and expose capture holdout failures.

This candidate is never installed as the default by this command. Its CPU
bodies are the repository's scalar capture descriptions, not an instruction
trace. Clean/dirty priming and any first half execute on the same hierarchy and
fully drain before the measured window. No synthetic dirty image is used.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import board_calibration as calibration
import memory_service_calibration as evidence
import capture_workloads as workloads
import frost_perf_model as model
from memory_service import CoherentDma

DATA = calibration.PERF / "results/x3_copy_pair"
PREPARED: dict[tuple[str, bool], Any] = {}
HALVES: dict[tuple[str, str], Any] = {}
HOME_DATA_CYCLES = 6


def service_parameters() -> dict[str, float]:
    """Convert the generated DDR settings using the recorded CPU period."""
    manifest = json.loads((DATA / "manifest.json").read_text())
    ddr = manifest["ddr"]
    ratio = ddr["tck_ps"] / manifest["cpu_period_ps"]
    return dict(
        read_fixed=41.0,
        write_fixed=29.0,
        row_activate=ddr["trcd_clocks"] * ratio,
        row_precharge=ddr["trp_clocks"] * ratio,
        refresh_interval=ddr["trefi_clocks"] * ratio,
        refresh_busy=ddr["trfc_clocks"] * ratio,
        read_to_write=ddr["trtw_clocks"] * ratio,
        write_to_read_same_group=ddr["twtr_l_clocks"] * ratio,
        write_to_read_other_group=ddr["twtr_s_clocks"] * ratio,
        burst=4 * ratio,
    )


def configuration(
    service: dict[str, float] | None,
    shift: int = 0,
    latency: int = 41,
    full_line: bool = True,
) -> Any:
    """Use the capture cache geometry and optional independently fitted service."""
    return model.ModelConfig(
        l1d_bytes=(128 << 10) >> shift,
        l2_bytes=(2 << 20) >> shift,
        l1d_lookahead_hints=True,
        l1d_recall_controller=True,
        l2_coherent_home=True,
        l2_lookup_interval_cycles=4,
        l2_prefetch_room_delay_cycles=None,
        l2_data_cycles=HOME_DATA_CYCLES,
        l1d_full_line_stores=full_line,
        ddr=model.DdrConfig(
            controller="ddr4" if service else "behavioral",
            latency_cycles=latency,
            write_latency_cycles=29 if service else None,
            service=service,
        ),
    )


def drain(pipeline: Any) -> None:
    """Wait for the final writes, ownership, prefetches and controller responses."""
    memory, loop = pipeline.memory, pipeline.loop
    end = loop.cycle + 2000000
    while loop.cycle < end:
        loop.run_ready()
        pipeline._drain_stores()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        loop.cycle += 1
        pf = memory.prefetcher
        if not (
            pipeline.committed_stores
            or (pipeline.dma and pipeline.dma.outstanding)
            or any(memory.l1d.occupancy().values())
            or any(memory.l2.occupancy().values())
            or memory.l2._home_live
            or memory.l2._engine_count
            or memory.axi.inflight
            or memory.l1d.probes
            or memory.l1d._probe_active
            or not memory.l1d._idle()
            or pf.live
            or pf.offers
            or pf.observations
            or pf._candidate()
        ):
            return
    raise RuntimeError("capture failed to drain")


class CapturePipeline(calibration.MeasuredPipeline):
    """Count pause cycles over precisely the model's retirement window."""

    def __init__(self, config: Any, ops: list[Any]) -> None:
        """Start a fresh CPU with warm fetches and an optional DMA observer."""
        super().__init__(config, ops, 0)
        self.dma: CoherentDma | None = None
        self.pause_cycles = 0

    def _retire(self) -> None:
        super()._retire()
        if self.dma is not None and self.dma.paused():
            self.pause_cycles += 1


def prepared(config: Any, name: str, shift: int) -> Any:
    """Cache only fully quiescent preparation state, not measured CPU work."""
    case = workloads.CAPTURES[name]
    config_key = json.dumps(model.configuration_record(config), sort_keys=True)
    if case.half:
        first = name[:-1] + "1"
        key = (config_key, first)
        if key not in HALVES:
            run_capture(first, config, shift)
        return copy.deepcopy(HALVES[key])
    key = (config_key, case.dirty)
    if key not in PREPARED:
        phase = workloads.build_preparation(model.ProgramBuilder, name, shift)[0]
        pipeline = CapturePipeline(config, phase.operations)
        pipeline.run(max_cycles=50000000)
        drain(pipeline)
        # Scheduled, superseded pump events are harmless but their closures
        # must not be copied to a new hierarchy. Let every one retire first.
        while pipeline.loop._events:
            pipeline.loop.run_ready()
            pipeline.loop.cycle += 1
        PREPARED[key] = pipeline.memory
    return copy.deepcopy(PREPARED[key])


def run_capture(name: str, config: Any, shift: int = 0) -> dict[str, Any]:
    """Replay one window after executing and draining its required preparation."""
    memory = prepared(config, name, shift)
    pipeline = CapturePipeline(
        config, workloads.build_capture(model.ProgramBuilder(), name, shift)
    )
    pipeline.loop, pipeline.memory, pipeline.soc = memory.loop, memory, memory.soc
    memory.prefetcher.dma_pause = lambda: False
    if name == "chase_l2":
        # Fill the same random footprint, then discard CPU state at quiescence.
        pipeline.run(max_cycles=pipeline.loop.cycle + 50000000)
        drain(pipeline)
        warm = pipeline
        pipeline = CapturePipeline(
            config, workloads.build_capture(model.ProgramBuilder(), name, shift)
        )
        pipeline.loop, pipeline.memory, pipeline.soc = warm.loop, warm.memory, warm.soc
    memory = pipeline.memory
    counters = (
        memory.controller.stats,
        memory.l1d.stats,
        memory.l2.stats,
        memory.prefetcher.stats,
    )
    before = [dict(c) for c in counters]
    before_hist = dict(getattr(memory.controller, "read_histogram", {}))
    start = pipeline.loop.cycle
    schedule = workloads.dma_schedule(name, shift)
    if schedule:
        pipeline.dma = CoherentDma(memory, schedule)
    result = pipeline.run(max_cycles=start + 50000000)
    cycles = result["cycles"] - start
    dma = dict(pipeline.dma.stats) if pipeline.dma else {}
    if pipeline.dma:
        pipeline.dma.stop()
    at_retirement = [dict(c) for c in counters]
    drain(pipeline)
    if pipeline.dma:
        pipeline.loop._events = [
            event
            for event in pipeline.loop._events
            if getattr(event[2], "__self__", None) is not pipeline.dma
        ]
    while pipeline.loop._events:
        pipeline.loop.run_ready()
        pipeline.loop.cycle += 1
    if name.endswith("_h1"):
        memory.prefetcher.dma_pause = lambda: False
        HALVES[
            (json.dumps(model.configuration_record(config), sort_keys=True), name)
        ] = memory
    differences = [
        {k: v - old.get(k, 0) for k, v in c.items()} for old, c in zip(before, counters)
    ]
    ddr, l1d, l2, pf = differences
    return dict(
        cycles=cycles,
        drained_at=pipeline.loop.cycle - start,
        memory_reads=ddr.get("reads", 0),
        memory_writes=ddr.get("writes", 0),
        read_service_mean=ddr.get("read_service_sum", 0)
        / max(1, ddr.get("read_service_samples", 0)),
        write_service_mean=ddr.get("write_service_sum", 0)
        / max(1, ddr.get("write_service_samples", 0)),
        prefetch_share=l2.get("prefetch_fills", 0) / max(1, ddr.get("reads", 0)),
        read_service_histogram={
            str(k): v - before_hist.get(k, 0)
            for k, v in getattr(memory.controller, "read_histogram", {}).items()
            if v - before_hist.get(k, 0)
        },
        pause_fraction=pipeline.pause_cycles / max(1, cycles),
        dma=dma,
        l1d=l1d,
        l2=l2,
        controller=ddr,
        prefetcher=pf,
        counters_at_retirement=[
            {k: v - old.get(k, 0) for k, v in c.items()}
            for old, c in zip(before, at_retirement)
        ],
    )


def fit_home() -> dict[str, Any]:
    """Constrain the hit component with the matched main L2 chase control only."""
    global HOME_DATA_CYCLES
    controls = json.loads(
        (calibration.PERF / "results/capture_simulation/measurements.json").read_text()
    )
    observed = next(
        row["cycles"]
        for capture in controls["captures"]
        if capture["application"] == "copy_pair" and capture["latency"] == 80
        for row in capture["records"]
        if row["kernel"] == "chase_l2"
    )
    points = []
    for cycles in (6, 8, 10, 12):
        HOME_DATA_CYCLES = cycles
        prediction = run_capture("chase_l2", configuration(None, 3, 80), 3)["cycles"]
        points.append(
            dict(
                l2_data_cycles=cycles,
                model=prediction,
                rtl=observed,
                residual=prediction / observed - 1,
            )
        )
        print("HOME", points[-1], flush=True)
    best = min(points, key=lambda p: abs(p["residual"]))
    HOME_DATA_CYCLES = best["l2_data_cycles"]
    return dict(points=points, selected=best, used_native_throughput=False)


def select_fit(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Retain the best observed endpoint means, including a failed search."""

    def error(point: dict[str, Any]) -> float:
        return max(
            abs(point["read_mean"] - point["read_target"]),
            abs(point["write_mean"] - point["write_target"]),
        )

    best = min(history, key=error)
    return dict(
        parameters=best["parameters"],
        selected_iteration=best["iteration"],
        iterations=history,
        passed=error(best) <= 0.5,
        absolute_tolerance_cycles=0.5,
        application_cycles_used_to_fit=False,
        refresh_and_row_parameters_fitted=False,
    )


def fit_service(
    evidence_record: dict[str, Any], initial: dict[str, float] | None = None
) -> dict[str, Any]:
    """Fit only fixed R/W components to independent occupied-slot constraints."""
    params = initial or service_parameters()
    constraints = evidence_record["calibration"]
    target_r = constraints["read_parameter_cycles"]
    target_w = constraints["write_parameter_cycles"]
    history = []
    for iteration in range(8):
        config = configuration(params)
        reads = run_capture("chase_dram", config)
        writes = run_capture("read_dirty", config)
        r, w = reads["read_service_mean"], writes["write_service_mean"]
        history.append(
            dict(
                iteration=iteration,
                parameters=dict(params),
                read_mean=r,
                write_mean=w,
                read_target=target_r,
                write_target=target_w,
            )
        )
        print("SERVICE", history[-1], flush=True)
        if max(abs(r - target_r), abs(w - target_w)) <= 0.5:
            break

        def next_fixed(field: str, observed: str, target: float) -> float:
            """Bisect a counter-mean bracket once both sides are observed."""
            below = [
                row["parameters"][field] for row in history if row[observed] < target
            ]
            above = [
                row["parameters"][field] for row in history if row[observed] > target
            ]
            if below and above and max(below) < min(above):
                return (max(below) + min(above)) / 2
            return params[field] + target - history[-1][observed]

        next_r = next_fixed("read_fixed", "read_mean", target_r)
        next_w = next_fixed("write_fixed", "write_mean", target_w)
        if min(next_r, next_w) < 0:
            break
        params = dict(params, read_fixed=next_r, write_fixed=next_w)
    return select_fit(history)


def main() -> int:
    """Save each candidate and all failures without promoting a configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fit", action="store_true")
    parser.add_argument("--fit-home", action="store_true")
    parser.add_argument("--parameters", type=Path)
    parser.add_argument("--kernels", nargs="+", default=list(workloads.CAPTURES))
    parser.add_argument("--shift", type=int, default=0)
    parser.add_argument("--latency", type=int, default=41)
    parser.add_argument("--legacy-stores", action="store_true")
    args = parser.parse_args()
    observation = evidence.derive(
        DATA, calibration.PERF / "results/capture_simulation/measurements.json"
    )
    record = dict(
        default_configuration_changed=False,
        instruction_exact=False,
        preparation="capture priming and prior half executed and drained; no synthetic cache state",
        measurement_sources=observation["sources"],
        accepted_windows=observation["accepted_windows"],
        points={},
        source_sha256={},
    )
    for path in (
        Path(__file__),
        calibration.PERF / "memory_service.py",
        calibration.PERF / "frost_perf_model.py",
        calibration.PERF / "capture_workloads.py",
    ):
        record["source_sha256"][str(path.relative_to(calibration.PERF))] = (
            hashlib.sha256(path.read_bytes()).hexdigest()
        )
    global HOME_DATA_CYCLES
    if args.parameters:
        record["parameter_input_sha256"] = hashlib.sha256(
            args.parameters.read_bytes()
        ).hexdigest()
    if args.fit_home:
        record["home_fit"] = fit_home()
    elif args.parameters:
        HOME_DATA_CYCLES = json.loads(args.parameters.read_text())["configuration"][
            "l2_data_cycles"
        ]
    if args.fit:
        initial = (
            json.loads(args.parameters.read_text())["fit"]["parameters"]
            if args.parameters
            else None
        )
        record["fit"] = fit_service(observation, initial)
        params = record["fit"]["parameters"]
    elif args.parameters:
        source = json.loads(args.parameters.read_text())
        record["fit"] = source["fit"]
        record["fit_reused_from_source_sha256"] = source.get("source_sha256")
        params = record["fit"]["parameters"]
    else:
        params = None
    cfg = configuration(params, args.shift, args.latency, not args.legacy_stores)
    record["configuration"] = model.configuration_record(cfg)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    model.dump_json(args.out, record)
    for name in args.kernels:
        predicted = run_capture(name, cfg, args.shift)
        application = (
            "dram_timing"
            if name in {c.name for c in workloads.DRAM_CAPTURES}
            else "copy_pair"
        )
        observed = observation["groups"][application + "/" + name]["median"]
        record["points"][name] = dict(
            model=predicted,
            measured=observed,
            cycle_residual=predicted["cycles"] / observed["cycles"] - 1
            if args.shift == 0
            else None,
        )
        model.dump_json(args.out, record)
        print(
            name,
            predicted["cycles"],
            observed["cycles"],
            record["points"][name]["cycle_residual"],
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
