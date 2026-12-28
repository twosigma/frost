# FROST Multi-Benchmark RTL Correlation Report

**Platform Baseline**: FROST `platform_top.sv` (`cpu_top.sv` + `soc_top.sv`)\
**Memory Architecture**: Single-channel 512-bit (64B) AXI4 master/slave interface to DDR (`axi_behavioral_memory.sv`, `LATENCY=30`)\
**RTL Source Commit**: `411dee2224700a3d9d325a4f2df8bcbe83a9bed5`\
**Toolchain**: Bootlin GCC 15.3.0 (`riscv64-buildroot-linux-gnu 15.3.0`)\
**RTL Simulator**: Verilator 5.052 with cocotb 1.9.2\

---

## 1. Executive Summary

This report records cycle-accurate Verilator RTL measurements across three complementary benchmark workloads, with an aggregate CoreMark IPC comparison to the architectural performance model (`perf-modeling/frost_perf_model.py`):

1. **`coremark`**: Real-world integer / state-machine / pointer / matrix benchmark with compiler optimizations (PGO, `-O3 -funroll-loops`). Evaluates sustained pipeline throughput, branch prediction, and L0/L1 cache locality.
2. **`tomasulo_perf`**: Microarchitectural directed benchmark measuring 14 isolated execution primitives (dependent vs. independent ALU, multiplier pipelining, store forwarding, loop buffers, FP, and atomics).
3. **`ddr_mlp_test`**: Memory-Level Parallelism (MLP) probe measuring concurrent L1D/L2 demand misses, MSHR allocation, and single-channel 512-bit AXI DDR latency hiding.

The archived CoreMark model's synthetic IPC is **+4.22%** relative to the
RTL timed window for unequal work. The Tomasulo and DDR MLP calibration
records summarize their RTL traces.

---

## 2. Multi-Benchmark Correlation Summary Table

| Benchmark | RTL cycles | RTL retirements | RTL IPC |
|---|---:|---:|---:|
| **`tomasulo_perf`** (full suite) | 487,313 | 175,025 | **0.3592** |
| **`ddr_mlp_test`** (full run) | 94,010 | 30,427 | **0.3237** |

---

## 3. Workload 1: CoreMark (Compute & Pipeline Steady-State)

- **RTL capture**:
  - The single iteration checks timing. The timed window agrees with the
    console ticks up to probe entry and exit latency.
  - The pipeline counters record dual dispatch, dual commit and commit
    misprediction events. The misprediction count spans all predictors
    and PCs.
- **Model Correlation**:
  - The [archived synthetic run](coremark/calibration.json) differs from
    the RTL timed window by **+4.22%** in IPC. The separate [synthetic
    fixture](coremark/model_coremark_output.json) differs by **+35.13%** in
    IPC relative to that same window and also uses a different DDR latency
    setting. These comparisons use unequal work. The [BRAM instruction
    replay](../README.md#calibration-check-in-ci) compares equal work.
- **Key Architectural Features Modeled**:
  1. **L0 Data Cache (`lq_l0_cache.sv`)**: Models the 256-dword direct-mapped cache delivering 1-cycle fast-path bypass (`cache_hit_fast_path`).
  2. **Early Load Wakeup (`EARLY_LOAD_WAKEUP = 1`)**: A nonfaulting load wakes a dependent memory operation one cycle early when a registered CDB lane is free. Integer consumers use the ordinary dependency path.

---

## 4. Workload 2: tomasulo_perf (Isolated Microarchitectural Primitives)

`tomasulo_perf` executes 14 directed test benches to isolate individual out-of-order latency-hiding and pipelining primitives:

```
============================================================
     TOMASULO PERFORMANCE MEASUREMENT
============================================================
  Bench 1: Dependent ADD chain (100 instrs)   -> Cycles: 216  Instrs: 103  IPC: 0.47
  Bench 2: Independent ADD chains (4x25 inst) -> Cycles: 98   Instrs: 106  IPC: 1.08
  Bench 3: Dependent MUL chain (50 instrs)    -> Cycles: 466  Instrs: 54   IPC: 0.11
  Bench 4: Independent MUL chains (4x12 inst) -> Cycles: 129  Instrs: 55   IPC: 0.42
  Bench 5: Mixed MUL+ADD (50 pairs)           -> Cycles: 466  Instrs: 106  IPC: 0.22
  Bench 6: Load-store pairs (50 pairs)        -> Cycles: 284  Instrs: 103  IPC: 0.36
  Bench 7: Branch loop (200 iters)            -> Cycles: 434  Instrs: 606  IPC: 1.39
  Bench 8 vs 9: FP FADD.D (dep vs indep)      -> Cycles: 1930 vs 1706 (FP unit serialized)
  Bench 14: Load + younger AMOADD.W           -> Cycles: 1587 Instrs: 308  IPC: 0.19
============================================================
```

### Directed measurements

- Each ADD test executes 100 additions. Four independent chains took 98
  cycles compared with 216 for the dependent chain, a 2.20× cycle ratio.
  The intervals averaged 1.08 and 0.48 IPC, including setup and counter reads.
- The dependent MUL chain took 466 cycles for 50 multiplies (9.32
  cycles per multiply). Four independent chains took 129 cycles for 48
  multiplies (2.69 cycles per multiply), about 3.47 times the rate. These
  intervals also include setup and counter reads.
- The branch loop retired 606 instructions in 434 cycles, about 1.396 IPC.
  The program displays IPC truncated to two decimal places.

---

## 5. Workload 3: ddr_mlp_test (Memory-Level Parallelism & DDR Overlap)

`ddr_mlp_test` configures 4 KiB L1D and 4 KiB L2 caches and sweeps a 16 KiB region (512 lines) to measure memory concurrency under DDR backpressure:

```
DDR memory-level-parallelism probe
==================================
independent loads: sum=0x000000000001ff00 cycles=7262  L1D misses=512 miss-cycles=21709 overlap-cycles=3341
pointer chase:     end=0                  cycles=18483 L1D misses=525 miss-cycles=9349  overlap-cycles=147
store burst:                              cycles=9253  L1D misses=506                   overlap-cycles=5496
<<PASS>>
```

### Memory Subsystem Insights & Verification
1. **Memory-Level Parallelism (MLP) Factor**:
   - The pointer chase took **18,483 cycles**, computing each address from
     the previous load's result. It recorded 147 cycles with at least two
     L1D misses outstanding.
   - Independent loads across 512 sectors took **7,262 cycles** and
     recorded 3,341 cycles with at least two L1D misses outstanding.
2. **AXI Bus Handshakes**:
   - The full trace contains 2,476 reads and 2,967 writes across all
     clients, including 1,907 cache reads and 481 cache writes. The bench
     recorded six AR stall cycles and zero AW stall cycles. The trace's
     `bytes` field records the 64-byte bus width for every request.

---

## 6. Recorded Host Throughput

| RTL run | Recorded wall time | Simulated cycles/s |
|---|---:|---:|
| `tomasulo_perf` | 306.881 s | 1,587 |
| `ddr_mlp_test` | 54.252 s | 1,732 |

The archived CoreMark RTL manifest lacks a wall time for comparison with
the separately recorded host throughput of the synthetic fixture.

---

## 7. Archived Deliverables in `perf-modeling/`

| File | Description |
|---|---|
| `perf-modeling/frost_perf_model.py` | Architectural model. Issue scans the ROB for the oldest unresolved store, then compares each candidate load against that store's ID. |
| `perf-modeling/results/coremark/` | Timed trace, pipeline counters, manifest with cycle boundaries, and aggregate comparison. |
| `perf-modeling/results/tomasulo_perf/` | Full-run trace and counters. The manifest records the memory-image hash and duration, with both boundary cycles set to zero. |
| `perf-modeling/results/ddr_mlp_test/` | Full-run `ddr_mlp_timed.jsonl` and counters. The manifest records the memory-image hash and duration, with both boundary cycles set to zero. |
| `perf-modeling/traces/coremark_head5k.jsonl` | 5,000 records, including the header (315 kB). |
| `perf-modeling/traces/tomasulo_perf_head5k.jsonl` | 5,001 records, including the header (320 kB). |
| `perf-modeling/traces/ddr_mlp_head5k.jsonl` | 5,001 records, including the header (320 kB). |
| `perf-modeling/results/coremark_optimization_report.md` | Synthetic CoreMark sensitivity study. Its classification thresholds flag ROB occupancy as a modeled dispatch bottleneck. |
