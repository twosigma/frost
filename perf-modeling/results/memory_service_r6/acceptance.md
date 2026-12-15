# Candidate acceptance gates

**BLOCKED. The candidate is not the default.** Positive cycle residuals mean the model is slower.

## Independent service constraints

| Endpoint | Target (cycles) | Model mean (cycles) | Model minus target (cycles) | Half-cycle gate |
|---|---:|---:|---:|---|
| read | 41.00984 | 41.71709 | +0.70725 | FAIL |
| write | 28.97302 | 29.63452 | +0.66150 | FAIL |

The targets subtract the matched RTL offsets of 12 read cycles and 5 write cycles from the median counter intervals of 53.00984 and 33.97302 cycles. The half-cycle gate uses the magnitude of each difference. Integer-cycle response edges and deterministic refresh phase produce discontinuous means; failed constraints are retained without widening the gate or fitting jitter.

| Contrast | Measured cycles/unit | Model cycles/unit |
|---|---:|---:|
| row_conflict | 4.45941 | 6.29907 |
| bank_group | 1.02173 | 0.00000 |

The measured sampled tail above mode + 20 is 2.20947%. Its model prediction is unsupported: CSR sample interval and histogram writes are not represented.
The endpoint-only histogram diagnostic is {"comparable_to_sampled_interval": false, "count": 16263, "mode": 41, "tail_rate": 0.02982229600934637}; it measures a different interval and is not a tail validation.

## Native capture groups

| Kernel group | Measured median cycles | Model cycles | Cycle error | All capture gates |
|---|---:|---:|---:|---|
| chase_dram | 1,280,765 | 1,170,165 | -8.64% | pass |
| chase_dram_dirty | 1,281,835 | 1,170,700 | -8.67% | pass |
| chase_l2 | 526,504 | 513,311 | -2.51% | FAIL |
| copy_clean | 684,982 | 1,076,029 | +57.09% | FAIL |
| copy_dirty | 712,097 | 1,077,105 | +51.26% | FAIL |
| copy_dma_h1 | 6,856,400 | 9,439,446 | +37.67% | FAIL |
| copy_dma_h2 | 6,890,823 | 9,425,683 | +36.79% | FAIL |
| copy_dmap_h1 | 5,610,419 | 8,572,883 | +52.80% | FAIL |
| copy_dmap_h2 | 5,641,474 | 8,542,546 | +51.42% | FAIL |
| copy_offset_h1 | 5,578,399 | 8,672,104 | +55.46% | FAIL |
| copy_offset_h2 | 5,604,322 | 8,593,027 | +53.33% | FAIL |
| copy_steady_h1 | 5,560,329 | 8,554,190 | +53.84% | FAIL |
| copy_steady_h2 | 5,582,042 | 8,531,211 | +52.83% | FAIL |
| one_bank | 452,539 | 337,362 | -25.45% | FAIL |
| read_clean | 369,356 | 707,786 | +91.63% | FAIL |
| read_dirty | 430,695 | 705,465 | +63.80% | FAIL |
| read_dma_h1 | 3,856,538 | 6,843,362 | +77.45% | FAIL |
| read_dma_h2 | 3,863,622 | 6,840,351 | +77.05% | FAIL |
| read_dmap_h1 | 3,199,760 | 5,800,466 | +81.28% | FAIL |
| read_dmap_h2 | 3,196,551 | 5,785,521 | +80.99% | FAIL |
| read_steady_h1 | 2,957,301 | 5,775,562 | +95.30% | FAIL |
| read_steady_h2 | 2,952,135 | 5,791,509 | +96.18% | FAIL |
| refresh_samples | 1,727,007 | 1,170,165 | -32.24% | FAIL |
| row_conflicts | 1,156,907 | 1,083,818 | -6.32% | pass |
| row_hits | 1,083,844 | 980,614 | -9.52% | pass |
| seven_banks | 435,803 | 337,362 | -22.59% | FAIL |
| stride16 | 2,607,016 | 3,430,447 | +31.59% | FAIL |
| stride16_dma | 3,172,903 | 4,108,677 | +29.49% | FAIL |
| stride16_dmap | 2,679,531 | 3,442,178 | +28.46% | FAIL |
| stride32 | 2,006,988 | 2,110,340 | +5.15% | pass |
| stride32_dma | 2,458,970 | 2,484,918 | +1.06% | FAIL |
| stride32_dmap | 2,027,993 | 2,119,639 | +4.52% | FAIL |
| write_clean | 314,846 | 320,982 | +1.95% | pass |
| write_dirty | 321,747 | 324,625 | +0.89% | pass |
| write_steady_h1 | 2,558,767 | 2,588,311 | +1.15% | pass |
| write_steady_h2 | 2,573,990 | 2,598,394 | +0.95% | pass |
| dram_timing/chase_dram | 1,280,728 | 1,170,165 | -8.63% | pass |
| dram_timing/chase_dram_dirty | 1,281,615 | 1,170,700 | -8.65% | pass |

The two `dram_timing/chase_*` rows reuse the identical scalar body and addresses from the copy application; these are 36 executions compared with all 38 measured groups. Traffic is counted after draining; the retirement snapshot is also retained in the input record. Failed metrics and relevant model limitations follow. Individual runs are in [measurements.jsonl](../x3_copy_pair/measurements.jsonl).

- **chase_l2** — reads_per_unit: measured 0.000183105, model 0.00012207. The warmed chase emits 2 memory reads versus 3 over 16,384 hops. Preparation and counter brackets are not instruction-exact; the transaction discrepancy has not been localized. The relative traffic gate is retained rather than replacing it with an endpoint fit.
- **copy_clean** — cycles: measured 684982, model 1.07603e+06; reads_per_unit: measured 1.74487, model 1.96899; prefetch_share: measured 0.520492, model 0.379789. Nominal L1D controller service sums to 1028120 cycles against the measured 684982 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_dirty** — cycles: measured 712097, model 1.0771e+06; reads_per_unit: measured 1.53638, model 1.95996. Nominal L1D controller service sums to 1027882 cycles against the measured 712097 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_dma_h1** — cycles: measured 6.8564e+06, model 9.43945e+06; reads_per_unit: measured 2.28996, model 3.26607; writebacks_per_unit: measured 1.44443, model 1.99722. Nominal L1D controller service sums to 8741027 cycles against the measured 6856400 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_dma_h2** — cycles: measured 6.89082e+06, model 9.42568e+06; reads_per_unit: measured 2.28197, model 3.26128; writebacks_per_unit: measured 1.69893, model 2.36902. Nominal L1D controller service sums to 8726049 cycles against the measured 6890823 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_dmap_h1** — cycles: measured 5.61042e+06, model 8.57288e+06; reads_per_unit: measured 1.74567, model 1.96272. Nominal L1D controller service sums to 8182771 cycles against the measured 5610419 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_dmap_h2** — cycles: measured 5.64147e+06, model 8.54255e+06; reads_per_unit: measured 1.70354, model 1.95845. Nominal L1D controller service sums to 8156041 cycles against the measured 5641474 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_offset_h1** — cycles: measured 5.5784e+06, model 8.6721e+06; reads_per_unit: measured 1.63702, model 1.96606. Nominal L1D controller service sums to 8310243 cycles against the measured 5578399 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_offset_h2** — cycles: measured 5.60432e+06, model 8.59303e+06; reads_per_unit: measured 1.59724, model 1.95811. Nominal L1D controller service sums to 8223421 cycles against the measured 5604322 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_steady_h1** — cycles: measured 5.56033e+06, model 8.55419e+06; reads_per_unit: measured 1.60925, model 1.96425. Nominal L1D controller service sums to 8171415 cycles against the measured 5560329 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **copy_steady_h2** — cycles: measured 5.58204e+06, model 8.53121e+06; reads_per_unit: measured 1.56335, model 1.96162. Nominal L1D controller service sums to 8146438 cycles against the measured 5582042 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **one_bank** — cycles: measured 452539, model 337362. The candidate has row delays and a shared bus, but no ACT/column command scheduler or controller queue policy; the seven-load body is representative arithmetic.
- **read_clean** — cycles: measured 369356, model 707786. Nominal L1D controller service sums to 688101 cycles against the measured 369356 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_dirty** — cycles: measured 430695, model 705465. Nominal L1D controller service sums to 672381 cycles against the measured 430695 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_dma_h1** — cycles: measured 3.85654e+06, model 6.84336e+06; reads_per_unit: measured 1.41905, model 2.00169; writebacks_per_unit: measured 0.294083, model 0.751694. Nominal L1D controller service sums to 6423778 cycles against the measured 3856538 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_dma_h2** — cycles: measured 3.86362e+06, model 6.84035e+06; reads_per_unit: measured 1.41942, model 2.00159; writebacks_per_unit: measured 0.419418, model 1.00159. Nominal L1D controller service sums to 6420307 cycles against the measured 3863622 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_dmap_h1** — cycles: measured 3.19976e+06, model 5.80047e+06; writebacks_per_unit: measured 0.0229492, model 0; prefetch_share: measured 0.664412, model 0.90503. Nominal L1D controller service sums to 5656848 cycles against the measured 3199760 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_dmap_h2** — cycles: measured 3.19655e+06, model 5.78552e+06; writebacks_per_unit: measured 0.0234375, model 0; prefetch_share: measured 0.671613, model 0.877426. Nominal L1D controller service sums to 5640099 cycles against the measured 3196551 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_steady_h1** — cycles: measured 2.9573e+06, model 5.77556e+06; prefetch_share: measured 0.585724, model 0.915985. Nominal L1D controller service sums to 5637605 cycles against the measured 2957301 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **read_steady_h2** — cycles: measured 2.95214e+06, model 5.79151e+06; prefetch_share: measured 0.585617, model 0.948944. Nominal L1D controller service sums to 5655474 cycles against the measured 2952135 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **refresh_samples** — cycles: measured 1.72701e+06, model 1.17016e+06. The scalar body omits the sampled CSR brackets and histogram updates. The endpoint histogram is a different observable and cannot validate the sampled tail.
- **seven_banks** — cycles: measured 435803, model 337362. The candidate has row delays and a shared bus, but no ACT/column command scheduler or controller queue policy; the seven-load body is representative arithmetic.
- **stride16** — cycles: measured 2.60702e+06, model 3.43045e+06. Nominal L1D controller service sums to 3294141 cycles against the measured 2607016 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **stride16_dma** — cycles: measured 3.1729e+06, model 4.10868e+06; reads_per_unit: measured 1.33562, model 1.59769; writebacks_per_unit: measured 0.210632, model 0.375. Nominal L1D controller service sums to 3783412 cycles against the measured 3172903 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **stride16_dmap** — cycles: measured 2.67953e+06, model 3.44218e+06; writebacks_per_unit: measured 0.019043, model 0; prefetch_share: measured 0.635779, model 0.760976. Nominal L1D controller service sums to 3303256 cycles against the measured 2679531 cycle window. This diagnostic can include overlapping spans and is not a lower bound. Lookup/replay/probe scheduling remains approximate. The candidate retains the historical controller-based hint lookup; current RTL enables PREFETCH_PORT. Scalar instruction order and replacement policy also differ. The independently measured endpoint cannot absorb these errors.
- **stride32_dma** — writebacks_per_unit: measured 0.125, model 0.223038. The model represents mandatory absent-sector probes and the prefetch pause. DMA transport and home arbitration remain approximate. The RTL L1D uses NRU with 1-in-128 bimodal insertion. The model L1D uses tree PLRU with 1-in-32 insertion. The L2 home uses tree PLRU. This kernel starts continuous DMA. The traffic totals cover their combined effects.
- **stride32_dmap** — writebacks_per_unit: measured 0.0141602, model 0; prefetch_share: measured 0.612429, model 0.427698. The model represents mandatory absent-sector probes and the prefetch pause. DMA transport and home arbitration remain approximate. The RTL L1D uses NRU with 1-in-128 bimodal insertion. The model L1D uses tree PLRU with 1-in-32 insertion. The L2 home uses tree PLRU. This kernel starts periodic DMA. The model omits its timer-handler instructions. The traffic totals cover their combined effects.

## Pair and DMA ratios

| Changed / baseline | Measured ratio | Model ratio | Ratio error | Gate |
|---|---:|---:|---:|---|
| copy_dirty/copy_clean | 1.03958 | 1.00100 | -3.71% | pass |
| write_dirty/write_clean | 1.02192 | 1.01135 | -1.03% | pass |
| read_dirty/read_clean | 1.16607 | 0.99672 | -14.52% | FAIL |
| copy_steady_h2/copy_steady_h1 | 1.00390 | 0.99731 | -0.66% | pass |
| write_steady_h2/write_steady_h1 | 1.00595 | 1.00390 | -0.20% | pass |
| read_steady_h2/read_steady_h1 | 0.99825 | 1.00276 | +0.45% | pass |
| copy_offset_h1/copy_steady_h1 | 1.00325 | 1.01378 | +1.05% | pass |
| copy_offset_h2/copy_steady_h2 | 1.00399 | 1.00725 | +0.32% | pass |
| copy_offset_h2/copy_offset_h1 | 1.00465 | 0.99088 | -1.37% | pass |
| copy_dma_h1/copy_steady_h1 | 1.23309 | 1.10349 | -10.51% | FAIL |
| copy_dmap_h1/copy_steady_h1 | 1.00901 | 1.00219 | -0.68% | pass |
| copy_dma_h2/copy_steady_h2 | 1.23446 | 1.10485 | -10.50% | FAIL |
| copy_dmap_h2/copy_steady_h2 | 1.01065 | 1.00133 | -0.92% | pass |
| read_dma_h1/read_steady_h1 | 1.30407 | 1.18488 | -9.14% | FAIL |
| read_dmap_h1/read_steady_h1 | 1.08199 | 1.00431 | -7.18% | FAIL |
| read_dma_h2/read_steady_h2 | 1.30876 | 1.18110 | -9.75% | FAIL |
| read_dmap_h2/read_steady_h2 | 1.08279 | 0.99897 | -7.74% | FAIL |
| stride16_dma/stride16 | 1.21706 | 1.19771 | -1.59% | pass |
| stride16_dmap/stride16 | 1.02782 | 1.00342 | -2.37% | pass |
| stride32_dma/stride32 | 1.22520 | 1.17750 | -3.89% | pass |
| stride32_dmap/stride32 | 1.01047 | 1.00441 | -0.60% | pass |

Failed dirty/clean and stream pairs retain the home victim/writeback and store/load scheduling discrepancies visible in their component windows. Failed DMA ratios additionally retain approximate probe, transport, array/result arbitration and instruction schedules. The interval-level pause and separately constrained endpoint means cannot be used as per-kernel throughput corrections.

| DMA window | Measured pause / cycle bracket | Model pause / cycle window |
|---|---:|---:|
| copy_dma_h1 | 100.004% | 100.000% |
| copy_dma_h2 | 100.004% | 100.000% |
| copy_dmap_h1 | 9.369% | 2.574% |
| copy_dmap_h2 | 9.459% | 2.554% |
| read_dma_h1 | 100.007% | 100.000% |
| read_dma_h2 | 100.007% | 100.000% |
| read_dmap_h1 | 8.677% | 2.491% |
| read_dmap_h2 | 8.693% | 2.449% |
| stride16_dma | 100.008% | 100.000% |
| stride16_dmap | 8.931% | 2.583% |
| stride32_dma | 100.011% | 100.000% |
| stride32_dmap | 9.154% | 2.856% |

| DMA window | Measured accepts | Model accepts | Measured cycles/accept | Model cycles/accept |
|---|---:|---:|---:|---:|
| copy_dma_h1 | 91024 | 179859 | 75.325 | 52.482 |
| copy_dma_h2 | 91612 | 179439 | 75.217 | 52.529 |
| copy_dmap_h1 | 5376 | 8320 | 1043.605 | 1030.395 |
| copy_dmap_h2 | 5432 | 8320 | 1038.563 | 1026.748 |
| read_dma_h1 | 54928 | 131294 | 70.211 | 52.122 |
| read_dma_h2 | 54975 | 131279 | 70.280 | 52.105 |
| read_dmap_h1 | 3072 | 5632 | 1041.589 | 1029.912 |
| read_dmap_h2 | 3072 | 5632 | 1040.544 | 1027.259 |
| stride16_dma | 43991 | 78339 | 72.126 | 52.447 |
| stride16_dmap | 2560 | 3328 | 1046.692 | 1034.308 |
| stride32_dma | 31935 | 45617 | 76.999 | 54.474 |
| stride32_dmap | 1920 | 2048 | 1056.246 | 1034.980 |

| DMA window | Measured pause cycles/accept | Model pause cycles/accept |
|---|---:|---:|
| copy_dma_h1 | 75.328 | 52.482 |
| copy_dma_h2 | 75.220 | 52.529 |
| copy_dmap_h1 | 97.777 | 26.518 |
| copy_dmap_h2 | 98.238 | 26.227 |
| read_dma_h1 | 70.215 | 52.122 |
| read_dma_h2 | 70.284 | 52.105 |
| read_dmap_h1 | 90.383 | 25.655 |
| read_dmap_h2 | 90.458 | 25.156 |
| stride16_dma | 72.132 | 52.447 |
| stride16_dmap | 93.477 | 26.713 |
| stride32_dma | 77.008 | 54.474 |
| stride32_dmap | 96.691 | 29.558 |

These products and quotients of median counter/cycle brackets are diagnostics, not individual transaction latencies. The captured counter bracket is wider than its cycle bracket; its pause fraction is retained even when it exceeds 100%. The measured/programmed DMA source is not replaced with a fitted pause percentage.

## Historical RTL controls

| Kernel | DDR input | RTL cycles | Model cycles | Cycle error | 5% gate |
|---|---:|---:|---:|---:|---|
| copy_steady_h2 | 80 | 1,147,695 | 1,358,767 | +18.39% | FAIL |
| read_steady_h2 | 80 | 725,120 | 838,273 | +15.60% | FAIL |
| write_steady_h2 | 80 | 957,603 | 995,176 | +3.92% | pass |
| chase_l2 | 80 | 108,969 | 109,893 | +0.85% | pass |
| chase_dram | 80 | 272,464 | 285,650 | +4.84% | pass |
| copy_steady_h2 | 160 | 1,677,780 | 1,876,851 | +11.87% | FAIL |
| read_steady_h2 | 160 | 699,536 | 694,955 | -0.65% | pass |
| write_steady_h2 | 160 | 1,531,991 | 1,575,484 | +2.84% | pass |
| chase_l2 | 160 | 109,479 | 110,375 | +0.82% | pass |
| chase_dram | 160 | 435,826 | 448,530 | +2.91% | pass |

The failed historical cases retain the incomplete controller/replay and home arbitration. Full-line stores are disabled for this pre-feature RTL revision; replacing its controlled DDR input with a native service fit would invalidate the experiment.

## Published residual budgets

The archived ceilings add five percentage points to the absolute residuals in the [earlier board study](../l1d_lookahead_r2/before.json).

| Kernel | Unit | Measured | Model | Before | After | Absolute ceiling | Gate |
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

Sequential read also retains its separate 10% tolerance and passes it. Memcpy remains outside the 10% closure target; passing its regression ceiling does not close U08.

The historical comparison exceeds these ceilings for stride-64, sequential write, memset, and the DRAM chase. The chase fit may include address-translation costs.
