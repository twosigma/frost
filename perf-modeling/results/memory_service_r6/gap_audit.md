# U08 attribution and release audit

**BLOCKED. U08 is not closed as an explained discrepancy; no new default is adopted.**

The historical model is 139.695 versus 172.300 MB/s (-18.92%). This is 183.25638 versus 148.57806 cycles per copied line: **34.67831 excess cycles**, or 23.34% extra cycles. Throughput percentage points are not additive cycle shares.

## What the historical evidence identifies

| Mechanism | Identified excess cycles/line | Evidence or limitation |
|---|---:|---|
| GetMZero | 0 | Absent from the historical RTL target. |
| PREFETCH_PORT | 0 | The newer hint port is absent from the historical RTL target. |
| sampled_CSR_and_histogram_instructions | 0 | These belong to the separate refresh sampler, not memcpy. |
| home_schedule | unidentified | RTL spans overlap CPU work and recalls; their sums are not critical-path excess. |
| hint_and_controller_schedule | unidentified | Equal-service controls measure a joint discrepancy, not independent component interventions. |
| historical_compiled_copy | unidentified | The retained binary-bound trace is from a different executable and RTL revision. |
| historical_memory_service_and_translation | unidentified | The new physical-service capture does not decompose the older translated 148-cycle fit. |

The measured integer-copy target is 171.5 MB/s. Using that target removes 0.69308 cycles/line (2.00% of the gap), leaving **33.98524 cycles/line**. This is a benchmark-target difference, not a causal decomposition. Only a best result is retained; rounded throughput is not a repeated-run noise estimate.

The historical Linux and newer copy experiments use different CPU/home periods and programs. The historical model uses synthetic buffers at `0x90000000` and `0x92000000` and explicit cache priming. The isolated simulation uses `0x82200000` and `0x82600000`. The Linux archive records throughput without physical buffer locations or initial cache contents.

## Newer binary-bound copy experiment

On the same newer simulation window, RTL takes 88,207 cycles. The representative body takes 137,774; instruction replay takes 135,432. The representation change removes **2,342 cycles (4.72% of this window's excess)** and leaves **47,225 (95.28%)**. These amounts are not transferred to the historical -18.92%.

| Representation | Model cycles |
|---|---:|
| representative | 137,774 |
| trace_graph | 135,652 |
| trace_execution | 136,220 |
| trace_frontend | 135,432 |

Recorded order/dependencies, scalar execution and fetch are successive conditional changes. With full-line acquisition disabled the same instruction replacement removes -2,008 cycles; enabled it removes 2,342. Their **4,350-cycle interaction** disproves adding separately measured effects as independent contributions. Replay still issues 1,938 DDR reads versus 1,554 captured in the reference window. Thus fixing instruction representation alone does not validate home/L1D service or traffic.

By operand region, measured reads are {'destination': 530, 'source': 1024}; replay reads are {'destination': 914, 'source': 1024}. These are accepted transactions at the same window boundary, not a decomposition of elapsed cycles. Destination acquisition/retention must be investigated separately from source traffic; neither read-count excess nor isolated full-line eligibility tests measure its critical-path cycle cost.

## Historical model sensitivities

These use the repository's existing switches. They are conditional predictions, not measured causal allocations of the remaining gap.

| Control | Copy MB/s | Cycles/line removed | Share of remaining gap | Sequential-read error |
|---|---:|---:|---:|---:|
| hit_path_control | 141.290 | +2.06928 | +5.97% | +14.84% |
| hints_disabled_control | 87.618 | -108.92196 | -314.09% | -37.67% |
| prefetch_disabled_control | 129.973 | -13.70725 | -39.53% | -44.98% |
| cpu_clock_control | 121.251 | -27.87627 | -80.39% | +8.70% |

The sourced hit-port switch improves copy slightly, but violates the sequential-read 10% limit. Disabling existing hints is an ablation of a present mechanism. Changing the CPU/home ratio changes the target. None is an accepted correction or a way to choose a new default.

## Every historical comparison

| Kernel | DDR input | RTL cycles | Model cycles | Excess cycles/unit | Error | Gate |
|---|---:|---:|---:|---:|---:|---|
| copy_steady_h2 | 80 | 1,147,695 | 1,358,767 | +25.76562 | +18.39% | FAIL |
| read_steady_h2 | 80 | 725,120 | 838,273 | +13.81262 | +15.60% | FAIL |
| write_steady_h2 | 80 | 957,603 | 995,176 | +4.58655 | +3.92% | pass |
| chase_l2 | 80 | 108,969 | 109,893 | +0.45117 | +0.85% | pass |
| chase_dram | 80 | 272,464 | 285,650 | +6.43848 | +4.84% | pass |
| copy_steady_h2 | 160 | 1,677,780 | 1,876,851 | +24.30066 | +11.87% | FAIL |
| read_steady_h2 | 160 | 699,536 | 694,955 | -0.55920 | -0.65% | pass |
| write_steady_h2 | 160 | 1,531,991 | 1,575,484 | +5.30920 | +2.84% | pass |
| chase_l2 | 160 | 109,479 | 110,375 | +0.43750 | +0.82% | pass |
| chase_dram | 160 | 435,826 | 448,530 | +6.20312 | +2.91% | pass |

The copy deficits at the two controlled memory settings are joint CPU/L1D/home errors. The probe spans establish scheduling requirements, but do not isolate how much of those deficits each requirement causes. Their different CPU/home ratio prevents subtracting them from the historical calibration's gap.

## Every published budget

These comparisons use the ceilings retained in the [earlier acceptance report](../memory_service_r5/acceptance.json), derived from the [earlier board study](../l1d_lookahead_r2/before.json) plus five percentage points.

| Kernel | Unit | Measured | Model | Before | After | Ceiling | Gate |
|---|---|---:|---:|---:|---:|---:|---|
| sequential_read | MB/s | 132.200 | 126.114 | -4.60% | -4.60% | 26.03% | pass |
| stride_16 | MB/s | 209.400 | 192.175 | -8.23% | -8.23% | 29.77% | pass |
| stride_32 | MB/s | 327.500 | 266.447 | -18.64% | -18.64% | 41.10% | pass |
| stride_64 | MB/s | 518.100 | 429.584 | -17.08% | -17.08% | 6.18% | FAIL |
| stride_128 | MB/s | 1108.000 | 918.723 | -17.08% | -17.08% | 26.64% | pass |
| sequential_write | MB/s | 97.700 | 65.265 | -33.20% | -33.20% | 7.90% | FAIL |
| memcpy | MB/s | 172.300 | 139.695 | -18.92% | -18.92% | 25.04% | pass |
| memset | MB/s | 97.600 | 65.256 | -33.14% | -33.14% | 8.00% | FAIL |
| dram_chase | ns per load | 818.600 | 880.218 | +7.53% | +7.53% | 5.20% | FAIL |
| l2_chain | ns per load | 181.900 | 184.523 | +1.44% | +1.44% | 6.21% | pass |

The historical before and after columns give the same residuals for this comparison. Stride-64, sequential write, memset, and the DRAM chase exceed their ceilings.
