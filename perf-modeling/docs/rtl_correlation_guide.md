# FROST Performance Model — RTL Correlation & Trace Extraction Guide

This document describes the methodology for capturing cycle-accurate microarchitectural and memory traces from FROST Verilator RTL simulations, validating trace contracts, and correlating hardware RTL measurements against the fast architectural performance model.

---

## 1. Overview & Objectives

The FROST performance model provides a cycle-approximate simulator with a recorded analytical CoreMark rate of 65,372 simulated cycles/s for the FROST platform (`platform_top` = `cpu_top` + `soc_top`). To ensure that architectural recommendations and design space exploration reflect actual hardware behavior, the model is calibrated directly against cycle-accurate Verilator RTL simulation traces.

Key objectives:
1. **Zero Intrusion**: Probes monitor RTL simulation state without perturbing DUT timing, changing clocking, or altering synthesizable RTL (`hw/rtl/`).
2. **Deterministic & Reproducible**: Every benchmark run records full provenance (`manifest.json` with commit SHA, binary checksums, compiler version, DDR model seed, and execution wall-time).
3. **Structured Trace Contract**: Simulation events are emitted as JSONL records adhering to a strict schema (`calibration/trace_schema.json`), validated automatically by `calibration/trace_contract.py`.

---

## 2. Trace Contract & Event Schema

Traces are formatted as line-delimited JSON (JSONL). The first line is always a `meta` event describing the simulation environment. Subsequent records document accepted handshakes and microarchitectural state on each simulation clock cycle.

### Standard Trace Events

| Event | Required Fields | RTL Observation Point | Purpose |
|---|---|---|---|
| `meta` | `rtl_commit`, `clock_domain`, `memory_configuration` | Testbench initialization | Trace provenance |
| `dispatch` | `cycle`, `uops` | `dbg_rob_alloc_valid` & ready | Accepted dispatch / ROB allocations (1 or 2 uops) |
| `retire` | `cycle`, `uops` | `dbg_commit_valid` & ready | Accepted retirement / commit (1 or 2 uops) |
| `cache_request` | `cycle`, `cache`, `address`, `is_write`, `request_id` | L1I / L1D / L2 input | Cache access requests |
| `cache_response` | `cycle`, `cache`, `request_id`, `ok` | L1I / L1D / L2 output | Cache completion / data return |
| `mshr_allocate` | `cycle`, `cache`, `slot`, `line_address` | Cache MSHR entry allocation | Track miss concurrency & slot occupancy |
| `mshr_release` | `cycle`, `cache`, `slot`, `line_address` | Cache MSHR completion | Miss resolution |
| `axi_request` | `cycle`, `axi_id`, `address`, `is_write`, `bytes` | `o_axi_arvalid` / `o_axi_awvalid` | 512-bit (64-byte) single-beat AXI transactions |
| `axi_response` | `cycle`, `axi_id`, `ok` | `i_axi_rvalid` / `i_axi_bvalid` | AXI read/write completions from DDR/memory |
| `backpressure` | `cycle`, `resource`, `reason` | Stall signals (`dbg_dispatch_stall`, etc.) | Identifies specific architectural bottleneck cycles |

All cycle stamps represent CPU-clock cycles (not wall time).

CoreMark calibration also uses `frost-instructions-v1`, a separate compressed
instruction stream. Its [contract](instruction_capture.md) contains dynamic
PCs, binary bytes, architectural operands, resolved addresses and recorded
prediction tiers. Aggregate events cannot substitute for these records.

---

## 3. How to Extract Traces from Verilator RTL

Trace extraction is integrated into the cocotb test harness (`verif/cocotb_tests/calibration_trace.py`, called from `verif/cocotb_tests/test_real_program.py`). When the target environment variables are set, the testbench emits aggregate records only inside the timed region. The separate instruction observer also follows earlier register writes to resolve addresses in that region. A simulation that lacks a signal the capture reads fails with an error that names the signal.

### Example: CoreMark Trace Extraction
```bash
FROST_CALIBRATION_TRACE_PATH=perf-modeling/results/coremark/coremark_timed.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=perf-modeling/results/coremark/pipeline_counters.json \
FROST_CALIBRATION_MANIFEST_PATH=perf-modeling/results/coremark/manifest.json \
FROST_INSTRUCTION_TRACE_PATH=perf-modeling/results/coremark/instructions.jsonl.gz \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb coremark
```

CoreMark's window runs from the return of `start_time` to the entry of `stop_time`, which the capture finds in the program's `sw.S`, so it follows changes of the code layout. `FROST_CALIBRATION_START_PC` and `FROST_CALIBRATION_STOP_PC` override either end; for other programs they set the window, which is otherwise the whole run. Without `FROST_GIT_COMMIT`, the capture takes the commit from git. A relative path in a `FROST_CALIBRATION_*_PATH` variable starts at the repository root.

### Example: Tomasulo Microarchitectural Benchmark Suite
```bash
FROST_CALIBRATION_TRACE_PATH=perf-modeling/results/tomasulo_perf/tomasulo_perf_timed.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=perf-modeling/results/tomasulo_perf/pipeline_counters.json \
FROST_CALIBRATION_MANIFEST_PATH=perf-modeling/results/tomasulo_perf/manifest.json \
FROST_CALIBRATION_TARGET_RUN=1 \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb tomasulo_perf
```

### Example: DDR Memory-Level Parallelism (MLP) Stress Test
```bash
FROST_CALIBRATION_TRACE_PATH=perf-modeling/results/ddr_mlp_test/ddr_mlp_timed.jsonl \
FROST_CALIBRATION_COUNTERS_PATH=perf-modeling/results/ddr_mlp_test/pipeline_counters.json \
FROST_CALIBRATION_MANIFEST_PATH=perf-modeling/results/ddr_mlp_test/manifest.json \
FROST_CALIBRATION_TARGET_RUN=1 \
FROST_GIT_COMMIT=$(git rev-parse HEAD) \
./scripts/frost.py cocotb ddr_mlp_test
```

---

## 4. Validating Trace Integrity & Calibration

After capturing an RTL trace, run the validation tool to check contract compliance and calculate correlation metrics:

For CI's current binary-bound BRAM comparison, use `--baseline`, `--manifest`,
`--counters` and `--instructions` as shown in the
[README](../README.md#12-model-tests-and-calibration-scope). It checks matching
binary and window identity and equal retirement counts before comparing IPC.
The `--model-run` example below is for historical or other workload evidence;
it cannot replace the required instruction replay for `coremark_bram`.

The example requires a fresh CoreMark capture and its matching manifest.
The checked-in historical manifest predates `coremark_uart` and
`trace_sha256`.

```bash
python3 perf-modeling/tools/run_calibration.py \
    --trace perf-modeling/results/coremark/coremark_timed.jsonl \
    --manifest perf-modeling/results/coremark/manifest.json \
    --out perf-modeling/results/coremark/calibration.json \
    --rtl-commit $(git rev-parse HEAD) \
    --model-run perf-modeling/results/coremark/model_coremark_output.json
```

The script:
1. Checks every record's fields against the event table in `calibration/trace_contract.py`, which `trace_schema.json` also gives.
2. Verifies that cycles never decrease, that the first record is the `meta` header, and that AXI requests are 64-byte lines.
3. Compares hardware pipeline counters against model output counters (IPC, retired uops, cycles).
4. Emits a structured `calibration.json` report documenting discrepancies, correlation accuracy, and timing.

With `--baseline perf-modeling/calibration/ci_baseline.json`, the script runs
CoreMark from `--instructions` and requires the matching `--manifest`.
It checks the aggregate event classes and pipeline counters and compares the
current replay IPC with current RTL IPC. It prints the deltas and exits
with 1 if a check fails; with `--refresh`, a passing check rewrites the
baseline's figures and instruction/source identities. The tolerance stays 10%.

---

## 5. Directory Structure & Deliverables

Every calibrated benchmark directory in `perf-modeling/results/<benchmark>/`
contains these files.

- `manifest.json` records toolchain versions, binary SHA256 hashes, memory tier
  and DDR model settings, simulated clock, timed cycle window, and wall-clock
  execution time. The commit comes from `FROST_GIT_COMMIT` or from git when it
  is unset. The compiler version comes from the program's ELF, the tool
  versions from cocotb and the simulator, and the clock from the bench's
  clock period. CoreMark manifests also record the validated UART report
  in `coremark_uart` and the trace's SHA-256 digest in `trace_sha256`.
- `<benchmark>_timed.jsonl` records cycle-accurate events from the timed
  benchmark region. The first `meta` record identifies the workload in
  `benchmark`.
- `pipeline_counters.json`: Cycle and uop counts, IPC, dispatch/commit distributions, and AXI transaction totals directly measured from RTL.
- `calibration.json`: Output from `run_calibration.py` comparing RTL vs. performance model.

## 6. Memory-system resource comparisons

`tools/sweep_memory.py` writes workload results and a direct controller probe with source hashes and full configurations. The controller probe uses sequential 64-byte reads balanced across physical channels. It measures the ID budget needed for the configured service rate behind one shared AXI read port. It does not predict how many independent misses a CPU program can generate. Compare its saturation point with the workload's load queue, cache miss slots, and observed AXI occupancy.

Use the same binary, region, cache state, and memory timing for each RTL comparison point. Compare simulated cycles and retired work. An IPC ratio alone can hide a change in the amount of work. Synthetic kernel micro-operation counts need not equal compiler instruction counts; report that difference with absolute and relative cycle errors.

The DDR kernel generators preserve addresses and dependency structure from the C loop bodies. They omit profiling and surrounding program activity and assume warm fetches and cold data. DDR bench chase addresses follow the benchmark's address-based data pattern. MLP addresses assume the seeded ring. Match `scale_shift` and `mlp_lines` to the program and record any eviction preparation. `passes` controls reuse within the model, independently of cocotb's reset-and-rerun setting.

The default behavioral DDR endpoint represents the RTL simulation endpoint. The interleaved endpoint describes physical channels with explicit stripe size, queue depth, latency, and service interval. Its reads and writes share each physical channel's bandwidth and one AXI return port. It has no bank or refresh timing. Channel experiments record these settings separately from cache resource counts.

The AXI bridge preserves internal cache IDs until completion. Its pool size bounds live transactions independently of cache miss slots and wire width. It does not renumber or truncate IDs. A width comparison must specify which additional internal IDs can be issued. Production widths are four bits for L1D and five bits for L2 and the DDR port.

Early load wakeup affects dependent memory operations. A nonfaulting accepted load can use an idle registered CDB lane to bypass one modeled memory-wakeup cycle. Two occupied registered lanes suppress the token. Integer dependencies use the ordinary path. The model omits speculative recovery and uncached-store completion arbitration.

Cache replacement in the model uses the `frost_cache.sv` tree-PLRU victim walk and skips reserved ways. The insertion LFSR advances with modeled core cycles. Bimodal allocation updates replacement state when its low five bits are zero, while hits always update it. The coherent L1D RTL (`coherence_array.sv` with `BIMODAL_INSERT && WAYS > 1`) instead uses 1-bit per-way NRU with 1/128 bimodal insertion (promoting on an upgrade hit, `i_update_touch`, or `lfsr[6:0] == 0`, and clearing the other ways on a miss fill into an all-1 set), which the model omits. The allocation decision samples this state before the fill. Abstract cache-stage timing can shift the sampling phase relative to RTL, so compare miss counts as well as cycles when evaluating capacity or insertion policy.

Board measurements form a data set in `results/` (README section 13): a manifest with the board, build, clocks and raw result files, the measured figures with their raw lines, and the platform's model configuration. Mark each point as a `fit`, when it sets a configuration latency, or a `prediction`. Fit a latency to a dependent chain whose path the model covers; a page walk, a TLB miss or an operating-system event the model omits stays in the fitted latency, so record it in the manifest. Compare streams in their steady state: the calibration starts each body with caches full of unrelated lines, as in the middle of a pass over a buffer far larger than the L2, and measures after its warm-up share retires.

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
