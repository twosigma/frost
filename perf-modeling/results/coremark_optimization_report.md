# FROST Architectural Optimization & Design Refinement Report

**Target Evaluation**: `coremark` (9328 micro-ops simulated)\
**Baseline Performance**: 7483 cycles, **IPC 1.2466**\
**Model Grounding**: FROST `platform_top.sv` (`cpu_top` + `soc_top` single-channel 512-bit AXI memory)

---

## 1. Design Variants Evaluation Summary

| Variant | Cycles | Delta | Speedup | IPC | ROB Stalls | Mem RS Stalls | L2 MSHR Backpressure |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ddr_fast_20cyc` | 6964 | -519 | **+6.94%** | 1.3395 | 1086 | 0 | 0 |
| `ddr_slow_45cyc` | 7001 | -482 | **+6.44%** | 1.3324 | 940 | 0 | 0 |
| `core_lq_sq_12` | 7274 | -209 | **+2.79%** | 1.2824 | 2024 | 568 | 0 |
| `frost_balanced_v2` | 7285 | -198 | **+2.65%** | 1.2804 | 1123 | 0 | 2 |
| `core_expanded_window` | 7311 | -172 | **+2.30%** | 1.2759 | 1477 | 0 | 0 |
| `l2_prefetch_dist_12` | 7351 | -132 | **+1.76%** | 1.2689 | 931 | 0 | 3 |
| `core_rob_64` | 7382 | -101 | **+1.35%** | 1.2636 | 414 | 0 | 0 |
| `l2_mshr_12_wb_4` | 7394 | -89 | **+1.19%** | 1.2616 | 1052 | 0 | 0 |
| `core_rob_48` | 7457 | -26 | **+0.35%** | 1.2509 | 686 | 0 | 0 |
| `early_wakeup_off` | 7470 | -13 | **+0.17%** | 1.2487 | 1324 | 9 | 0 |
| `baseline` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `core_mem_rs_12` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `core_mem_rs_16` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `core_int_rs_24` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `core_int_rs_32` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `l2_mshr_8` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `l2_mshr_8_wb_4` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `l2_waiters_4` | 7483 | +0 | **+0.00%** | 1.2466 | 1324 | 0 | 0 |
| `l2_prefetch_inflight_8` | 7649 | +166 | **-2.22%** | 1.2195 | 960 | 0 | 0 |
| `l2_prefetch_aggressive` | 8036 | +553 | **-7.39%** | 1.1608 | 1493 | 0 | 0 |
| `l2_prefetch_off` | 8794 | +1311 | **-17.52%** | 1.0607 | 1541 | 0 | 0 |
| `l0_fastpath_off` | 14374 | +6891 | **-92.09%** | 0.6489 | 8628 | 0 | 0 |

## 2. Identified Hardware Bottlenecks in Current FROST Design

### Bottleneck: `rob` (1324 stall cycles)
- **Diagnosis**: Reorder Buffer (32 entries) fills up while waiting for long-latency instructions.
- **Suggested RTL Refinement**: Increase ROB_DEPTH from 32 to 48 or 64.

## 3. Prioritized Design Recommendations for FROST RTL

1. **Adopt `ddr_fast_20cyc`**: Yields **+6.94% speedup** (519 cycles saved).
2. **Adopt `ddr_slow_45cyc`**: Yields **+6.44% speedup** (482 cycles saved).
3. **Adopt `core_lq_sq_12`**: Yields **+2.79% speedup** (209 cycles saved).
4. **Adopt `frost_balanced_v2`**: Yields **+2.65% speedup** (198 cycles saved).
5. **Adopt `core_expanded_window`**: Yields **+2.30% speedup** (172 cycles saved).
