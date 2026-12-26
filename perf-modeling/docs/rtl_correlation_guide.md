# FROST Performance Model — RTL Correlation & Trace Extraction Guide

This document describes the methodology for capturing cycle-accurate microarchitectural and memory traces from FROST Verilator RTL simulations, validating trace contracts, and correlating hardware RTL measurements against the fast architectural performance model.

---

## 1. Overview & Objectives

The performance model approximates cycle counts for `platform_top` using
Verilator RTL traces for comparison. Probes read simulation state without
driving RTL signals. Set separate output paths for the aggregate trace,
counters, and manifest. The manifest records wall time and available binary
and tool identities, plus the DDR seed when supplied.

---

## 2. Trace Contract & Event Schema

The first record in the JSONL trace is `meta`. The real-program bench
records dispatch from the ROB allocation valid and slot-2 packet,
retirement from the two commit valids, and AXI requests and responses on
valid-and-ready handshakes. It sums stall cycles in the counters. Idle
cycles can be absent. Each AXI request's `bytes` field records the 64-byte
bus width. Local data and fetch clients can transfer narrower values.

`calibration/trace_contract.py` checks JSON objects for known event names,
required common and event-specific fields, nondecreasing integer CPU cycle
stamps, and a `bytes` value of 64 for requests. It requires a `meta` header
and permits additional fields. The
[event table](../README.md#supported-trace-events) also lists the accepted
cache, MSHR, and backpressure records. `calibration/trace_schema.json`
documents the fields.

CoreMark calibration also uses `frost-instructions-v1`, a separate compressed
instruction stream. Its [contract](instruction_capture.md) contains dynamic
PCs, binary bytes, architectural operands, resolved addresses and recorded
prediction tiers. The replay consumes these instruction records.

---

## 3. How to Extract Traces from Verilator RTL

Trace extraction is integrated into the cocotb test harness (`verif/cocotb_tests/calibration_trace.py`, called from `verif/cocotb_tests/test_real_program.py`). When the target environment variables are set, the testbench emits aggregate records only inside the timed region. The separate instruction observer also follows earlier register writes to resolve addresses in that region. A simulation that lacks a signal the capture reads fails with an error that names the signal.

### Example: CoreMark Trace Extraction

Follow the [BRAM CoreMark recipe](../README.md#step-1-execute-simulation-with-trace-capture)
to capture both streams. The window starts the cycle after the return from
`start_time` retires and includes both slots in the cycle in which the first
instruction of `stop_time` retires. The bench finds those PCs in `sw.S`.
`FROST_CALIBRATION_START_PC` and `FROST_CALIBRATION_STOP_PC` override either
end. Other programs default to the whole run.

Set `FROST_GIT_COMMIT` from the host checkout. Without it, the recorder
tries Git and records `unknown` if it cannot resolve HEAD. Relative paths
start at the repository root. Use a fresh output directory for each capture.

### Example: Tomasulo Microarchitectural Benchmark Suite
```bash
FROST_CALIBRATION_TRACE_PATH=tests/calibration/tomasulo_perf/events.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=tests/calibration/tomasulo_perf/counters.json \
FROST_CALIBRATION_MANIFEST_PATH=tests/calibration/tomasulo_perf/manifest.json \
FROST_CALIBRATION_TARGET_RUN=1 \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb tomasulo_perf
```

### Example: DDR Memory-Level Parallelism (MLP) Stress Test
```bash
FROST_CALIBRATION_TRACE_PATH=tests/calibration/ddr_mlp_test/events.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=tests/calibration/ddr_mlp_test/counters.json \
FROST_CALIBRATION_MANIFEST_PATH=tests/calibration/ddr_mlp_test/manifest.json \
FROST_CALIBRATION_TARGET_RUN=1 \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb ddr_mlp_test
```

---

## 4. Validating Trace Integrity & Calibration

For CI's current binary-bound BRAM comparison, use `--baseline`, `--manifest`,
`--counters` and `--instructions`. The comparator validates the UART report
and trace digest, checks binary hashes, run, memory tier, and window PCs
between the instruction stream and manifest, and compares the RTL commit
and retirement count across the streams. The counter totals check the
aggregate stream, and the IPC gate uses a 10% tolerance. See the
[CI comparison command](../README.md#calibration-check-in-ci).

An aggregate-only comparison with `--model-run` checks the event contract
and records deltas in cycles and retired operations. Pass the event
header's commit as `--rtl-commit`. For generic comparisons, the header or
capture manifest supplies the `benchmark` label. CoreMark requires a manifest
with `coremark_uart` and a matching `trace_sha256`. Use the synthetic model
fixture with the shell variables and files from the
[BRAM CoreMark capture](../README.md#step-1-execute-simulation-with-trace-capture).

```bash
./scripts/frost.py run python3 perf-modeling/tools/run_calibration.py \
    --trace "$capture_dir/events.jsonl" \
    --manifest "$capture_dir/manifest.json" \
    --out "$capture_dir/aggregate_comparison.json" \
    --rtl-commit "$rtl_commit" \
    --model-run perf-modeling/results/coremark/model_coremark_output.json
```

The baseline check prints the deltas and exits with 1 if a check fails.
With `--refresh`, a passing check updates the baseline figures and
instruction and source identities.

---

## 5. Directory Structure & Deliverables

The original CoreMark manifest records binary hashes, tool versions and
window boundaries. The Tomasulo and DDR MLP manifests record a memory-image
hash and duration, with both boundary cycles set to zero. Their
`calibration.json` files summarize the aggregate traces with `model: null`.

New captures write to the requested paths. The aggregate trace records
cycle-accurate events in the timed region and identifies the workload in the
first `meta` record's `benchmark` field. `FROST_CALIBRATION_COUNTERS_PATH`
selects the file for cycle and uop counts, IPC, dispatch and retirement slot
distributions, and AXI totals.

`FROST_CALIBRATION_MANIFEST_PATH` selects the file for run identity,
available binary hashes, memory tier and DDR settings, simulated clock,
timed window, and wall time. The commit comes from `FROST_GIT_COMMIT` or
Git when it is unset. The recorder gets the compiler version from the
program's ELF, tool versions from cocotb and the simulator, and the clock
from the bench. The recorder writes CoreMark's validated UART report in
`coremark_uart` and the event trace's SHA-256 digest in `trace_sha256`.
`run_calibration.py` writes the comparison to the path given by `--out`.

## 6. Memory-system resource comparisons

`tools/sweep_memory.py` writes workload results and a direct controller probe with source hashes and full configurations. The controller probe uses sequential 64-byte reads balanced across physical channels. It measures the ID budget needed for the configured service rate behind one shared AXI read port. It does not predict how many independent misses a CPU program can generate. Compare its saturation point with the workload's load queue, cache miss slots, and observed AXI occupancy.

Use the same binary, region, cache state, and memory timing for each RTL comparison point. Compare simulated cycles and retired work. An IPC ratio alone can hide a change in the amount of work. Synthetic kernel micro-operation counts need not equal compiler instruction counts; report that difference with absolute and relative cycle errors.

The DDR kernel generators preserve addresses and dependency structure from the C loop bodies. They omit profiling and surrounding program activity and assume warm fetches and cold data. DDR bench chase addresses follow the benchmark's address-based data pattern. MLP addresses assume the seeded ring. Match `scale_shift` and `mlp_lines` to the program and record any eviction preparation. `passes` controls reuse within the model, independently of cocotb's reset-and-rerun setting.

The default behavioral DDR endpoint represents the RTL simulation endpoint. The interleaved endpoint describes physical channels with explicit stripe size, queue depth, latency, and service interval. Its reads and writes share each physical channel's bandwidth and one AXI return port. It has no bank or refresh timing. Channel experiments record these settings separately from cache resource counts.

The AXI bridge preserves internal cache IDs until completion. Its pool size bounds live transactions independently of cache miss slots and wire width. It does not renumber or truncate IDs. A width comparison must specify which additional internal IDs can be issued. Production widths are four bits for L1D and five bits for L2 and the DDR port.

In synthetic execution, an eligible load can use an idle registered CDB
lane for early memory wakeup. Scalar replay uses that lane-limited path
for integer and multiply issue. Memory pre-issue has a third load token
even with both registered lanes occupied. A granted product can also wake
integer consumers before broadcast. See [scalar replay timing](frontend_calibration.md)
for lane priority and the hardware parameters used by CI.

Cache replacement in the model uses the `frost_cache.sv` tree-PLRU victim
walk and skips reserved ways. Hits update replacement state. In caches
with bimodal insertion enabled, an allocation updates it when the low
five bits of the insertion LFSR are zero. Only the modeled L1D enables
bimodal insertion by default. The multiway coherent L1D RTL uses 1-bit
per-way NRU with 1-in-128 bimodal insertion. Abstract cache-stage timing
can shift the sampling phase relative to RTL, so compare miss counts as
well as cycles when evaluating capacity or insertion policy.

Board measurements form a data set in `results/` with a manifest, measured
figures and raw lines, and the model configuration. Mark points as a `fit`
when they set a latency and as a `prediction` when used to evaluate it.
Record unmodeled page walks, TLB misses, or OS events that contribute to a
fitted latency. The calibration preloads L1D and L2 with unrelated lines
for all kernels except `l2_chase`. The kernel sets the dirty fraction and
warm-up share. Measurements start after that share retires.

## 7. Instruction replay inputs

The aggregate capture is an event log, not an executable instruction trace. Dispatch includes speculative work. AXI traffic includes instruction fetches and writebacks as well as data requests. Cache hits need not produce AXI traffic. Aggregate events therefore cannot reconstruct instruction kinds, addresses before the caches, or register dependencies. Program replay requires those fields from the separate instruction capture or a workload generator.

The replay loader rejects aggregate events. Instruction records require a fetch address and kind; loads and stores also require a data address. IDs are consecutive from zero, and dependencies name earlier instructions. Replay does not infer register dependencies or memory addresses from dispatch counts. A stored calibration with `model: null` validates observed events only and supplies no model IPC.

### L1D hit-path stage calibration

README section 12 and `results/l1d_hit_path/calibration.json` record the
current hit-path comparison. Count MEM_RS launches, L1D arrivals, stage-4
slot completions, read responses and CDB results separately: the four-cycle
slot completion is only part of a dependent load's nine-cycle interval.
Compare first-to-last launch spans on identical addresses and dependencies,
with warm L1D sectors and deliberate L0 aliases for a cache-only chain.
Random loads also exercise L0 and pipeline scheduling, so report their
residual independently of the cache stage fit. The older VCU118 data set
predates the hit path and explicitly selects the earlier model configuration.
