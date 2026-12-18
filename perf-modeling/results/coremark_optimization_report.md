# FROST Architectural Sensitivity Report

The model ran `coremark` (9328 micro-ops) with a baseline of 7054 cycles at 1.3224 IPC. It uses the `platform_top.sv` architecture with `cpu_top` and `soc_top` connected by a single 512-bit AXI interface. Built-in workloads use synthetic micro-ops.

## Design variants

**Modeled cycles saved (%)** is `100 × (baseline cycles − variant cycles) / baseline cycles`.
The `ddr_*` variants vary the assumed behavioral DDR delay. The `core_rob_*` variants change only the model's ROB occupancy limit. Use RTL measurements to check whether the modeled savings carry over.

| Variant | Cycles | Delta | Modeled cycles saved (%) | IPC | ROB Stalls | Mem RS Stalls | L2 MSHR Backpressure |
|---|---:|---:|---:|---:|---:|---:|---:|
| `ddr_fast_20cyc` | 6860 | -194 | **+2.75%** | 1.3598 | 784 | 0 | 0 |
| `ddr_slow_45cyc` | 6952 | -102 | **+1.45%** | 1.3418 | 702 | 0 | 0 |
| `core_rob_64` | 6997 | -57 | **+0.81%** | 1.3331 | 370 | 0 | 3 |
| `core_rob_48` | 7010 | -44 | **+0.62%** | 1.3307 | 527 | 0 | 3 |
| `l2_prefetch_inflight_8` | 7024 | -30 | **+0.43%** | 1.3280 | 853 | 0 | 3 |
| `l2_prefetch_aggressive` | 7030 | -24 | **+0.34%** | 1.3269 | 953 | 0 | 3 |
| `l2_mshr_12_wb_4` | 7035 | -19 | **+0.27%** | 1.3259 | 732 | 0 | 0 |
| `l2_prefetch_dist_12` | 7038 | -16 | **+0.23%** | 1.3254 | 825 | 0 | 3 |
| `core_expanded_window` | 7042 | -12 | **+0.17%** | 1.3246 | 1439 | 0 | 0 |
| `core_lq_sq_12` | 7044 | -10 | **+0.14%** | 1.3242 | 1755 | 449 | 0 |
| `baseline` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `core_mem_rs_12` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `core_mem_rs_16` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `core_int_rs_24` | 7054 | +0 | **+0.00%** | 1.3224 | 765 | 0 | 3 |
| `core_int_rs_32` | 7054 | +0 | **+0.00%** | 1.3224 | 765 | 0 | 3 |
| `l2_mshr_8` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `l2_mshr_8_wb_4` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `l2_waiters_4` | 7054 | +0 | **+0.00%** | 1.3224 | 762 | 0 | 3 |
| `early_wakeup_off` | 7070 | +16 | **-0.23%** | 1.3194 | 762 | 13 | 3 |
| `frost_balanced_v2` | 7172 | +118 | **-1.67%** | 1.3006 | 1534 | 0 | 0 |
| `l2_prefetch_off` | 9139 | +2085 | **-29.56%** | 1.0207 | 1533 | 0 | 0 |
| `l0_fastpath_off` | 13963 | +6909 | **-97.94%** | 0.6681 | 8251 | 0 | 3 |

## Modeled bottlenecks

### `rob` (762 modeled events)

The 32-entry modeled ROB reaches its dispatch occupancy limit. Use the occupancy sweep to guide RTL experiments. `reorder_buffer.sv` takes indices from the low pointer bits and detects full when the indices match and the wrap bits differ. A non-power-of-two RTL ROB with 48 entries needs depth-specific wrap and full detection.

## Largest modeled cycle savings

1. `ddr_fast_20cyc` saved **2.75%** (194 modeled cycles).
2. `ddr_slow_45cyc` saved **1.45%** (102 modeled cycles).
3. `core_rob_64` saved **0.81%** (57 modeled cycles).
4. `core_rob_48` saved **0.62%** (44 modeled cycles).
