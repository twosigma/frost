# CoreMark RTL Correlation Findings & Calibration Report

**Target Workload**: CoreMark (1 iteration, PGO enabled, no compressed instructions, Bootlin GCC 15.3.0, stack memory)\
**RTL Source Commit**: `411dee2224700a3d9d325a4f2df8bcbe83a9bed5`\
**Branch**: `perf-modeling`\
**Platform Configuration**: FROST `platform_top` (`cpu_top` + `soc_top`), single-channel 512-bit AXI memory, behavioral DDR (`LATENCY=30`).

---

## 1. Reproduction Commands

The [manifest](manifest.json) identifies the archived binary and configuration.
It records run 2 of a checkout with local changes and the 30-cycle DDR setting.
It predates the `coremark_uart` and `trace_sha256` fields required by the
current comparator.

For a current capture, the bench runs once and derives the timed window
from the new `sw.S`. Use the event, instruction, counter, and manifest files
from that run together for the CI comparison. Follow the
[BRAM CoreMark recipe](../../README.md#step-1-execute-simulation-with-trace-capture).

---

## 2. Benchmark Execution & CRC Validation

- **Timed Region Definition**:
  - Start PC: `0x00005848` (`ret` from `start_time()`)
  - Stop PC: `0x0000584c` (`rdcycle a5` at entry of `stop_time()`)
  - The timed RTL window agrees with the console's `Total 64-bit ticks`
    up to probe entry and exit latency.
- **CRC Validation**:
  - `seedcrc`: `0xe9f5`
  - `[0]crclist`: `0xe714`
  - `[0]crcmatrix`: `0x1fd7`
  - `[0]crcstate`: `0x8e3a`
  - `[0]crcfinal`: `0xe714`
  - Validation status: **PASS** (`<<PASS>>` marker validated).

---

## 3. Pipeline & Memory Bottleneck Analysis

See [the RTL pipeline counters](pipeline_counters.json) for the timed window.

### Dispatch and Commit

The counters distinguish empty, single and dual dispatch and commit cycles.
Dual dispatch occurs slightly more often than single dispatch. Empty and
dual commit cycles occur more often than single commit cycles.

### Pipeline Stalls & Occupancy

The counters track dispatch and front-end stalls separately and report mean
ROB and store queue occupancy. Attributing stalled cycles to a structure
would require stall reasons or full-structure cycle counts.

### Branch Misprediction Events

The timed window counts misprediction events at commit. Normalize by retired
operations for an instruction-based rate. A per-branch miss rate requires a
branch count. Predictor and loop attribution require predictor and PC
information.

### Memory & AXI Bus Activity

The AXI counters separate local data reads from instruction fetches and
record local data writes. The run encountered occasional AR backpressure
and no AW backpressure. Every request used a local data or instruction
fetch ID. The recorded `bytes` field gives the bus width. Transfer size
depends on the request.

---

## 4. Architectural Model Correlation

This archived comparison uses the synthetic CoreMark workload in
`perf-modeling/frost_perf_model.py`.

1. **Schema & Contract Validation**:
   - `perf-modeling/tools/run_calibration.py` validated the aggregate events with `trace_contract.py` and recorded deltas in cycles and retirements.
2. **Aggregate IPC**:
   - The archived [synthetic model run](calibration.json) has IPC **+4.22%**
     relative to the RTL timed region. The separate [synthetic
     fixture](model_coremark_output.json) has IPC **+35.13%** relative to
     the same RTL window and also uses a different DDR latency setting.
     Both comparisons use unequal work. The
     [CI BRAM comparison](../../README.md#calibration-check-in-ci) replays
     the same dynamic instructions as its RTL capture.
3. **Key Microarchitectural Mechanisms**:
   - **Load Queue L0 Data Cache (`lq_l0_cache.sv`)**: Modeled the 256-entry direct-mapped dword cache (`NormalLqL0Depth = 256`) delivering 1-cycle fast-path bypass.
   - **Early Load Wakeup (`EARLY_LOAD_WAKEUP = 1`)**: Aligned with `mem_wakeup_merge.sv`, allowing a nonfaulting load to wake a dependent memory operation one cycle early when a registered CDB lane is free.
   - **Idealized Instruction Supply**: The analytical run starts with every instruction line ready and feeds up to two micro-ops per cycle directly into dispatch. It does not simulate a decoded queue or predecode stages. See the [front-end calibration investigation](../../docs/frontend_calibration.md) for the limits of applying this historical comparison to the decoupled front end.
   - **CoreMark Kernel Dependencies**: The synthetic generator uses two independent
     matrix accumulators and a CRC lookup chain. It marks a small subset of
     branches as mispredicted. A comparison to compiled code needs
     instruction-level evidence of the dependencies and branch outcomes.
4. **Trace Deliverables Summary**:
   - `perf-modeling/results/coremark/manifest.json`: Recorded revision, tool versions, binary hashes, memory settings, and cycle timing.
   - `perf-modeling/results/coremark/coremark_timed.jsonl`: 20 MB cycle-accurate schema-compliant JSONL event trace.
   - `perf-modeling/results/coremark/pipeline_counters.json`: Aggregated stall, occupancy, dispatch, and AXI distribution metrics.
   - `perf-modeling/results/coremark/calibration.json`: Formatted calibration delta and contract validation record.
   - `perf-modeling/results/coremark_optimization_report.md`: Synthetic DDR
     sensitivity study. Its `Modeled cycles saved (%)` column divides cycles
     saved by the modeled baseline cycle count. The latency variants change the
     assumed 80-cycle DDR setting. The 48-entry model ROB would require
     different wrap and full detection in the RTL's power-of-two pointer scheme.
