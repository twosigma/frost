# FROST Architectural Optimization & Design Refinement Report

**Target Evaluation**: `coremark` (9328 micro-ops simulated)\
**Baseline Performance**: 7288 cycles, **IPC 1.2799**\
**Model Grounding**: FROST `platform_top.sv` (`cpu_top` + `soc_top` single-channel 512-bit AXI memory)

---

## 1. Design Variants Evaluation Summary

| Variant | Cycles | Delta | Speedup | IPC | ROB Stalls | Mem RS Stalls | L2 MSHR Backpressure |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ddr_fast_20cyc` | 6942 | -346 | **+4.75%** | 1.3437 | 983 | 0 | 0 |
| `ddr_slow_45cyc` | 6971 | -317 | **+4.35%** | 1.3381 | 934 | 0 | 0 |
| `l2_mshr_12_wb_4` | 7119 | -169 | **+2.32%** | 1.3103 | 951 | 0 | 0 |
| `core_rob_64` | 7212 | -76 | **+1.04%** | 1.2934 | 359 | 0 | 32 |
| `frost_balanced_v2` | 7220 | -68 | **+0.93%** | 1.2920 | 1359 | 0 | 39 |
| `core_expanded_window` | 7221 | -67 | **+0.92%** | 1.2918 | 1476 | 0 | 31 |
| `core_lq_sq_12` | 7262 | -26 | **+0.36%** | 1.2845 | 2047 | 519 | 50 |
| `baseline` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `core_mem_rs_12` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `core_mem_rs_16` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `core_int_rs_24` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `core_int_rs_32` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `l2_mshr_8` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `l2_mshr_8_wb_4` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `l2_waiters_4` | 7288 | +0 | **+0.00%** | 1.2799 | 1225 | 0 | 13 |
| `early_wakeup_off` | 7291 | +3 | **-0.04%** | 1.2794 | 1225 | 10 | 13 |
| `l2_prefetch_inflight_8` | 7297 | +9 | **-0.12%** | 1.2783 | 1342 | 0 | 28 |
| `l2_prefetch_dist_12` | 7378 | +90 | **-1.23%** | 1.2643 | 1305 | 0 | 13 |
| `l2_prefetch_aggressive` | 7407 | +119 | **-1.63%** | 1.2593 | 1334 | 0 | 71 |
| `core_rob_48` | 7460 | +172 | **-2.36%** | 1.2504 | 758 | 0 | 32 |
| `l2_prefetch_off` | 8588 | +1300 | **-17.84%** | 1.0862 | 1507 | 0 | 0 |
| `l0_fastpath_off` | 14212 | +6924 | **-95.01%** | 0.6563 | 8641 | 0 | 13 |

## 2. Identified Hardware Bottlenecks in Current FROST Design

### Bottleneck: `rob` (1225 stall cycles)
- **Diagnosis**: Reorder Buffer (32 entries) fills up while waiting for long-latency instructions.
- **Suggested RTL Refinement**: Increase ROB_DEPTH from 32 to 48 or 64.

### Bottleneck: `l2_mshr` (13 stall cycles)
- **Diagnosis**: L2 MSHR concurrency limit (4 slots) causes backpressure during concurrent cache misses.
- **Suggested RTL Refinement**: Increase L2_NUM_MSHR from 4 to 8, with 4 writeback slots.

## 3. Prioritized Design Recommendations for FROST RTL

1. **Adopt `ddr_fast_20cyc`**: Yields **+4.75% speedup** (346 cycles saved).
2. **Adopt `ddr_slow_45cyc`**: Yields **+4.35% speedup** (317 cycles saved).
3. **Adopt `l2_mshr_12_wb_4`**: Yields **+2.32% speedup** (169 cycles saved).
4. **Adopt `core_rob_64`**: Yields **+1.04% speedup** (76 cycles saved).
5. **Adopt `frost_balanced_v2`**: Yields **+0.93% speedup** (68 cycles saved).
