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
  - Start simulation cycle (Run 2): 29,455
  - Stop simulation cycle (Run 2): 268,907
  - Measured timed region cycles: **239,452 cycles** (matches console `Total 64-bit ticks : 239459` within 7 cycles of probe entry/exit latency).
- **CRC Validation**:
  - `seedcrc`: `0xe9f5`
  - `[0]crclist`: `0xe714`
  - `[0]crcmatrix`: `0x1fd7`
  - `[0]crcstate`: `0x8e3a`
  - `[0]crcfinal`: `0xe714`
  - Validation status: **PASS** (`<<PASS>>` marker validated).

---

## 3. Pipeline & Memory Bottleneck Analysis

From `pipeline_counters.json`:

### Instruction & Dispatch Throughput
- **Total Retired Micro-ops**: 234,317
- **Sustained IPC**: **0.9786**
- **Dispatch Distribution**:
  - Dual-dispatch (2 uops/cycle): 85,041 cycles (35.5%)
  - Single-dispatch (1 uop/cycle): 82,681 cycles (34.5%)
  - Zero-dispatch (0 uops/cycle): 71,730 cycles (30.0%)
  - Total Dispatched Micro-ops: 252,763
- **Commit Distribution**:
  - Dual-commit (2 uops/cycle): 96,191 cycles (40.2%)
  - Single-commit (1 uop/cycle): 41,935 cycles (17.5%)
  - Zero-commit (0 uops/cycle): 101,326 cycles (42.3%)

### Pipeline Stalls & Occupancy
- **Dispatch Stall**: 37,769 cycles (15.8% of timed execution).
- **Frontend Pipeline Stall**: 19,944 cycles (8.3% of timed execution).
- **Mean ROB Occupancy**: **16.50 entries**.
- **Mean SQ Occupancy**: **1.67 entries**.

Attributing stalled cycles to a structure would require stall reasons or
full-structure cycle counts.

### Branch Misprediction Events

The timed window recorded 411 commit misprediction events, or about 1.75
per thousand retired operations. A per-branch miss rate requires a branch
count. Predictor and loop attribution require predictor and PC information.

### Memory & AXI Bus Activity
- **AXI Read Requests (AR)**: 984 local data reads and 675 instruction fetches.
- **AXI Write Requests (AW)**: 11,798 local data writes.
- **AR Backpressure**: 56 cycles (0.02% of cycles).
- **AW Backpressure**: 0 cycles.

Every request used a local data or instruction fetch ID. The recorded
`bytes` field gives the bus width. Transfer size depends on the request.

---

## 4. Architectural Model Correlation

This archived comparison uses the synthetic CoreMark workload in
`perf-modeling/frost_perf_model.py`.

1. **Schema & Contract Validation**:
   - `perf-modeling/tools/run_calibration.py` validated the aggregate events with `trace_contract.py` and recorded deltas in cycles and retirements.
2. **Aggregate IPC**:
   - RTL CoreMark ran at **0.9786 IPC** (239,452 cycles, 234,317 retirements).
   - The model in [`calibration.json`](calibration.json) ran at **1.0199 IPC**
     (3,067 cycles, 3,128 retirements), **+4.22%** for unequal work.
     The current synthetic [fixture](model_coremark_output.json) records
     **1.3224 IPC** (7,054 cycles, 9,328 retirements). Use the
     [CI BRAM comparison](../../README.md#calibration-check-in-ci) for equal work.
3. **Key Microarchitectural Mechanisms**:
   - **Load Queue L0 Data Cache (`lq_l0_cache.sv`)**: Modeled the 256-entry direct-mapped dword cache (`NormalLqL0Depth = 256`) delivering 1-cycle fast-path bypass.
   - **Early Load Wakeup (`EARLY_LOAD_WAKEUP = 1`)**: Aligned with `mem_wakeup_merge.sv`, allowing a nonfaulting load to wake a dependent memory operation one cycle early when a registered CDB lane is free.
   - **Idealized Instruction Supply**: The analytical run starts with every instruction line ready and feeds up to two micro-ops per cycle directly into dispatch. It does not simulate a decoded queue or predecode stages. See the [front-end calibration investigation](../../docs/frontend_calibration.md) for the limits of applying this historical comparison to the decoupled front end.
   - **CoreMark Kernel Dependencies**: The synthetic generator uses two independent
     matrix accumulators and a CRC lookup chain. It marks three of 912
     branches as mispredicted (0.329% of branches, or 0.032% of 9,328
     operations). A comparison to compiled code needs instruction-level
     evidence of the dependencies and branch outcomes.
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
