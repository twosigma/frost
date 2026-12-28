# FROST Architectural Sensitivity Report

This study uses the built-in `coremark` workload. The model uses the `platform_top.sv` architecture with `cpu_top` and `soc_top` connected by a single 512-bit AXI interface. Built-in workloads use synthetic micro-ops.

## Design variants

**Modeled cycles saved (%)** is `100 × (baseline cycles − variant cycles) / baseline cycles`.
The `ddr_*` variants vary the assumed behavioral DDR delay. The `core_rob_*` variants change only the model's ROB occupancy limit. Use RTL measurements to check whether the modeled savings carry over.
The [exploration data](coremark_exploration.json) records the underlying model counters.

| Variant | Modeled cycles saved (%) |
|---|---:|
| `ddr_fast_20cyc` | **+2.75%** |
| `ddr_slow_45cyc` | **+1.45%** |
| `core_rob_64` | **+0.81%** |
| `core_rob_48` | **+0.62%** |
| `l2_prefetch_inflight_8` | **+0.43%** |
| `l2_prefetch_aggressive` | **+0.34%** |
| `l2_mshr_12_wb_4` | **+0.27%** |
| `l2_prefetch_dist_12` | **+0.23%** |
| `core_expanded_window` | **+0.17%** |
| `core_lq_sq_12` | **+0.14%** |
| `baseline` | **+0.00%** |
| `core_mem_rs_12` | **+0.00%** |
| `core_mem_rs_16` | **+0.00%** |
| `core_int_rs_24` | **+0.00%** |
| `core_int_rs_32` | **+0.00%** |
| `l2_mshr_8` | **+0.00%** |
| `l2_mshr_8_wb_4` | **+0.00%** |
| `l2_waiters_4` | **+0.00%** |
| `early_wakeup_off` | **-0.23%** |
| `frost_balanced_v2` | **-1.67%** |
| `l2_prefetch_off` | **-29.56%** |
| `l0_fastpath_off` | **-97.94%** |

## Modeled bottlenecks

### `rob`

The 32-entry modeled ROB reaches its dispatch occupancy limit. Use the occupancy sweep to guide RTL experiments. `reorder_buffer.sv` takes indices from the low pointer bits and detects full when the indices match and the wrap bits differ. A non-power-of-two RTL ROB with 48 entries needs depth-specific wrap and full detection.

## Largest modeled cycle savings

1. `ddr_fast_20cyc` saved **2.75%**.
2. `ddr_slow_45cyc` saved **1.45%**.
3. `core_rob_64` saved **0.81%**.
4. `core_rob_48` saved **0.62%**.
