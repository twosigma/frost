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

"""Measure instruction-representation effects without attributing them across targets.

The sealed copy stream supplies instructions, addresses, dependencies and branch
outcomes. Its measured cycle count never supplies a service parameter. All cases
start from the same executed, drained preparation for their configuration.
"""

from __future__ import annotations

import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

import memory_service_replay as capture

model = capture.model
PERF = capture.calibration.PERF


def read_region(address: int) -> str:
    """Classify operands by the captured physical regions, not their requester."""
    for name, base in (("source", 0x82200000), ("destination", 0x82600000)):
        if base <= address < base + 65536:
            return name
    return "other"


def check_events(path: Path, reference: dict[str, Any]) -> dict[str, int]:
    """Verify the measured bracket and traffic against the archived event stream."""
    raw = gzip.decompress(path.read_bytes())
    if hashlib.sha256(raw).hexdigest() != reference["aggregate_sha256"]:
        raise ValueError("event identity differs from the captured reference")
    rows = [json.loads(line) for line in raw.splitlines()]
    requests = [r for r in rows if r["event"] == "axi_request"]
    replies = [r for r in rows if r["event"] == "axi_response"]
    totals = dict(
        ddr_reads=sum(
            not r["is_write"] and int(r["address"], 16) >= 0x80000000 for r in requests
        ),
        local_requests=sum(int(r["address"], 16) < 0x80000000 for r in requests),
        retired=sum(r["uops"] for r in rows if r["event"] == "retire"),
    )
    if (
        totals != reference["totals"]
        or max(r["cycle"] for r in rows) + 1 != reference["cycles"]
    ):
        raise ValueError("event-derived totals differ from the measured reference")
    if len(requests) != len(replies) or not all(r["ok"] for r in replies):
        raise ValueError("reference has incomplete or failed transactions")
    if any(r["is_write"] for r in requests):
        raise ValueError("the isolated clean-copy reference must not write memory")
    return dict(
        Counter(
            read_region(int(r["address"], 16))
            for r in requests
            if int(r["address"], 16) >= 0x80000000
        )
    )


def trace_program(stream: Any, execution: bool) -> list[Any]:
    """Keep the exact dependency graph, optionally using scalar execution rules."""
    return [
        model.MicroOp(
            insn.index,
            insn.kind,
            insn.pc,
            insn.address,
            insn.depends_on,
            bool(insn.prediction and insn.prediction.execute_redirect),
            execution_cycles=model.instruction_execution_cycles(insn.instruction)
            if execution
            else None,
            memory_bytes=insn.memory_bytes or 8,
            instruction=insn.instruction,
            store_base=insn.store_base,
        )
        for insn in stream.instructions
    ]


def run_case(config: Any, stream: Any, case: str) -> dict[str, Any]:
    """Change only the instruction representation on a quiescent copied hierarchy."""
    memory = capture.prepared(config, "copy_clean", 3)
    exact = case != "representative"
    execution = case in {"trace_execution", "trace_frontend"}
    frontend = (
        model.FetchFrontend(stream.instructions, config.decoded_queue_bundles)
        if case == "trace_frontend"
        else None
    )
    program = (
        trace_program(stream, execution)
        if exact
        else capture.workloads.build_capture(model.ProgramBuilder(), "copy_clean", 3)
    )
    pipeline = model.FrostPipeline(
        config,
        program,
        frontend=frontend,
        scalar_replay=execution,
        l0_hit_cycles=model.L0_HIT_CYCLES if execution else 1,
    )
    pipeline.loop, pipeline.memory, pipeline.soc = memory.loop, memory, memory.soc
    pipeline.dma = None
    reads_by_region: Counter[str] = Counter()
    submit = memory.controller.submit

    def observe(transaction: Any) -> bool:
        accepted = submit(transaction)
        if accepted and not transaction.is_write:
            # The endpoint receives a DDR offset after soc_top address decoding.
            physical = transaction.address + config.soc.ddr_base
            reads_by_region[read_region(physical)] += 1
        return accepted

    memory.controller.submit = observe
    if frontend is None:
        for op in program:
            pipeline.fetch_state[pipeline._fetch_line(op.fetch_address)] = "ready"
    else:
        provider = model.BramFetchProvider(config, memory.loop, memory.soc)
        # The kernel is called after setup. Use resident code for this comparison;
        # the one observed local instruction fill is retained in the reference.
        for insn in stream.instructions:
            for pc in (insn.pc, insn.pc + insn.length - 1):
                line = pc // config.l1_line_bytes
                provider.tags[line % config.normal_fetch_lines] = line
        frontend.provider_request = provider.request
    counters = [memory.controller.stats, memory.l1d.stats, memory.l2.stats]
    before = [Counter(c) for c in counters]
    start = memory.loop.cycle
    result = pipeline.run(max_cycles=start + 5_000_000)
    cycles = result["cycles"] - start
    at_retirement = [dict(Counter(c) - old) for c, old in zip(counters, before)]
    reads_at_retirement = dict(reads_by_region)
    assert sum(reads_by_region.values()) == at_retirement[0].get("reads", 0)
    capture.drain(pipeline)
    drained = [dict(Counter(c) - old) for c, old in zip(counters, before)]
    assert sum(reads_by_region.values()) == drained[0].get("reads", 0)
    return dict(
        cycles=cycles,
        instructions=len(program),
        counts_at_retirement=at_retirement,
        counts_drained=drained,
        reads_by_region_at_retirement=reads_at_retirement,
        reads_by_region_drained=dict(reads_by_region),
        drained_at=memory.loop.cycle - start,
        pipeline=result["pipeline"],
        frontend=result.get("frontend"),
        preparation="executed and drained clean priming; copied quiescent hierarchy",
        instruction_provider="resident BRAM code",
        initial_cpu_state="empty queues, L0 and architectural dependencies before window omitted",
    )


def main() -> int:
    """Save all paired counterfactuals; none is an automatic calibration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instructions", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    reference = json.loads(args.reference.read_text())
    reads_by_region = check_events(args.events, reference)
    stream = model.read_stream(args.instructions)
    if stream.sha256 != reference["instructions_sha256"]:
        raise ValueError("instruction identity differs from the captured reference")
    if len(stream.instructions) != reference["instructions"]:
        raise ValueError("instruction and retirement counts differ")
    capture.HOME_DATA_CYCLES = 10
    record: dict[str, Any] = dict(
        reference=reference,
        reference_reads_by_region=reads_by_region,
        transferred_to_historical_u08=False,
        fitted_parameters=False,
        sources={
            name: hashlib.sha256((PERF / name).read_bytes()).hexdigest()
            for name in (
                "frost_perf_model.py",
                "fetch_frontend.py",
                "instruction_stream.py",
                "capture_workloads.py",
                "tools/memory_service_replay.py",
                "tools/copy_instruction_attribution.py",
            )
        },
        inputs={
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (args.instructions, args.reference, args.events)
        },
        configurations={},
        points={},
    )
    for full_line in (False, True):
        cfg = capture.configuration(None, 3, 80, full_line)
        label = "full_line" if full_line else "ordinary"
        record["configurations"][label] = model.configuration_record(cfg)
        for case in (
            "representative",
            "trace_graph",
            "trace_execution",
            "trace_frontend",
        ):
            point = run_case(cfg, stream, case)
            point["cycle_residual"] = point["cycles"] / reference["cycles"] - 1
            record["points"][label + "/" + case] = point
            print(label, case, point["cycles"], point["cycle_residual"], flush=True)
            model.dump_json(args.out, record)
    for name, digest in record["sources"].items():
        if hashlib.sha256((PERF / name).read_bytes()).hexdigest() != digest:
            raise RuntimeError("attribution source changed during execution")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
