# FROST Performance Model — Configuration Study (aligned to FROST cpu_top + soc_top)

## Decision

**l2_mshr_12** has the lowest modeled geomean cycle ratio (**0.993**) relative to `rtl_baseline`. It uses **12 L2 fill slots**.

## RTL reference and model baseline

- `platform_top.sv` joins `cpu_top.sv` and `soc_top.sv` across a 6-bit-ID, 512-bit AXI4 boundary. L1 uses 32-byte lines and L2 uses 64-byte lines.
- At `410aa8f3e866fffb078fc8f7fd3672866d83d131` (22 October 2026), `cpu_top.sv` defaulted to four L2 fill slots and `soc_top.sv` set behavioral DDR latency to 30 cycles.
- Current `cpu_top.sv` uses a two-wide core, a 32-entry ROB, an eight-entry LQ and a 16-entry SQ. Its four-way caches default to 16 KiB L1I, 128 KiB L1D and 2 MiB L2. It defaults to eight L1D request endpoints, eight L2 fill slots and four L2 writeback slots, with L2 prefetch enabled.
- `soc_axi_slave.sv` routes cached DDR addresses to a single 5-bit-ID, 512-bit DDR AXI port and low BRAM/MMIO addresses to a local port. `soc_top.sv` defaults to 80 cycles of behavioral DDR latency and `NUM_SLOTS=max(L2MaxSlots, 8)`.
- The sweep's `rtl_baseline` uses **8 L2 fill slots** and **80 cycles** of behavioral DDR latency as recorded in its `ModelConfig`.

## Sweep result

| Candidate | Geomean cycles / baseline | Mean cycles | Mean IPC | L2-MSHR backpressure |
|---|---:|---:|---:|---:|
| l2_mshr_12 | 0.993 | 38690.7 | 0.256 | 0 |
| l2_mshr_12_wb_4 | 0.993 | 38690.7 | 0.256 | 0 |
| rtl_baseline | 1.000 | 38825.2 | 0.255 | 1557 |
| l2_mshr_8 | 1.000 | 38825.2 | 0.255 | 1557 |
| l2_mshr_8_wb_4 | 1.000 | 38825.2 | 0.255 | 1557 |
| l2_mshr_8_prefetch_off | 1.046 | 39246.2 | 0.204 | 1554 |

| Workload | Baseline cycles | Recommended cycles | Delta |
|---|---:|---:|---:|
| redis_kv | 16103 | 16103 | +0.0% |
| http_api | 37117 | 37117 | +0.0% |
| faas_cold | 92752 | 92752 | +0.0% |
| linux_service | 59471 | 59471 | +0.0% |
| memory_stress | 20454 | 19666 | -3.9% |
| coremark (synthetic) | | | -0.3% |

The synthetic CoreMark delta compares the recommended model configuration
with the model baseline. The [sweep data](frost_perf_sweep.json) records the
underlying model counters.

The baseline has 1557 modeled L2-MSHR backpressure events across the workload set. The sweep holds L1D capacity fixed at 8 request endpoints.

In RTL, `coherence_request_endpoint.sv` encodes source, port class, slot and epoch as separate fields. Class-0 L1D uses slots 0–7, with slot 0 serving the head store and atomics. The model's local four-bit `{type, slot}` abstraction checks a capacity of eight slots per type.

## Follow-up experiments

1. **Use the current eight-fill RTL default as the reference for L2 capacity experiments.** The five-bit DDR-facing `{type, slot}` ID can encode up to 16 slots of each type. Check response and waiter ordering and synthesis resource use.
2. **Start with two L2 writeback slots.** Both pairs of two- and four-writeback candidates produced the same cycle counts in this workload mix. Use a dirty-eviction trace to test writeback capacity.
3. **Calibrate prefetch behavior with traces.** Compare useful-prefetch rate, L2 waiter pressure, and AXI/DDR queue occupancy.

## What the executable model contains

- `FrostPipeline` models the pipeline and uses `CpuTopMemoryHierarchy` for the caches and AXI master. The hierarchy connects through `SocTopPort`, which `SocTopModel` implements by default.
- Resource-bounded pipeline, ROB/RS/LQ/SQ ownership, CDB pressure, non-speculative stores and branch-recovery penalty.
- Independent L1I/L1D, L2 sector adaptation, MSHR victim reservation/coalescing, writeback slots, transaction-ID checks and valid/ready-style backpressure.
- `soc_axi_slave` physical address decode (DDR vs. local BRAM/MMIO) and a swappable single-channel 512-bit AXI DDR controller (`SingleChannelDdrController`) aligned with `axi_behavioral_memory.sv`.
- Deterministic Redis-like key-value, HTTP/API, FaaS cold-start, Linux-service and memory-stress generators, plus self-tests and a repeatable sweep.

## Calibration and interpretation limits

The cache stage latencies, insertion-LFSR phase, workload instruction mixes, and branch rates are explicit modelling assumptions. Treat sweep results as comparative sensitivity directions until calibrated against Verilator RTL traces.
