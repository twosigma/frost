# Memory residual audit

The [archived DDR profile evaluation](../results/measured_ddr_profile/evaluation.json)
uses the sources and data at `38bcbab5f`. The later hashed L2 index changed
the `faas_cold` eviction counts and the RTL alignment record, and changed
the model and residual-study source hashes. The archived CoreMark and VCU118
cycle and throughput results still apply to their recorded configurations.

Stream look-ahead hints, the recall controller, the coherent home, full-line
stores, and the experimental DDR and DMA mechanisms are opt-in. The coherent
home requires the recall controller. Store look-ahead is enabled by default
and can lend a load endpoint to a younger record.

## Copy throughput on VCU118

On `vcu118_sync10i` the CPU runs at 200 MHz and the home at 100 MHz. A
64-byte copied line moves 128 bytes.

- Hardware `memcpy` measures 172.3 MB/s (148.58 cycles/line). The scalar
  integer-copy sibling measures 171.5 MB/s (149.27 cycles/line).
- With the restored default configuration, the model predicts 94.1 MB/s
  (-45.36%).
- With stream hints, recalls, and the coherent home at 148-cycle DDR read
  and write latency, the model predicts 139.70 MB/s (-18.92%). This is
  183.26 cycles/line, or 34.678 excess cycles/line. The archived model
  counters record 383 dirty L2 evictions, 383 clean recall allocations,
  and 383 completed L2 writebacks.

### Measurement-derived DDR read and write inputs

The [opt-in profile](../configs/vcu118_sync10i_measured_ddr.json) uses 115
CPU cycles for reads and 81 for writes. It retains the stream hints,
recalls, coherent home, ten-cycle lookup interval, and two-cycle room
sampling delay used in the 148-cycle comparison.

The VCU118 `stride_128` run covers 1,108 MB of buffer per second (23.10 CPU
cycles per access), with 3,320 DTLB misses for 2,097,152 loads. The
Little's-Law estimate of a 115-cycle read input assumes seven active L1D
load endpoints and negligible prefetch, writeback, and translation effects.
At 148 cycles, the opt-in model predicts 918.7 MB/s (-17.08%). At 115 cycles
with the new write input, it predicts 1,107.1 MB/s (-0.08%).

The X3 `copy_pair/chase_dram` and `copy_pair/read_dirty` windows give
median counter intervals of 53.00984 and 33.97302 cycles. Subtracting the
RTL control offsets of 12 and 5 gives read and write parameter estimates
of 41.00984 and 28.97302 cycles. Their ratio of 0.70649 gives
`round(115 * 0.70649) = 81` for the VCU118 write input.
[`service_calibration.json`](../results/x3_copy_pair/service_calibration.json)
records the counter and control values.

Changing the two DDR inputs moves `memcpy` to 162.27 MB/s (-5.82%), or
157.76 cycles/line. The difference of 25.494 cycles/line leaves 9.184 of
the original 34.678 excess cycles/line.

### Remaining copy error and scheduling evidence

The remaining 9.184 cycles/line are unassigned. The fixed-latency RTL
controls at `699b7068` identify home and L1D scheduling as possible
contributors.

- The modeled `copy_steady_h2` takes 25.77 more cycles/line at L80
  (+18.39%) and 24.30 more at L160 (+11.87%). At L80, `read_steady_h2`
  takes 15.60% more cycles than RTL. At L160, the modeled L2 prefetch fill
  share is 96.9% for the read stream and 1.5% for the copy stream.
- The [L160 schedule probe](../results/l1d_lookahead_r3/schedule_L160_copy.json)
  shows primary grants forwarding one to seven home cycles before the L2
  finishes its array update. The model holds primary grants until the update.
  The probe also shows home writeback taking 14–42 edges from W to WA in
  parallel with fill forwarding.
- For 16,384 destination sectors, the model allocates 19,785 store records at
  L80 and 17,728 at L160. Nominal controller service totals equal 81.4% and
  58.2% of those respective model windows. These totals can count overlapping
  work. The RTL probe reports scheduling events separately.
- The VCU118 model schedules L1D endpoint release eight CPU cycles after
  installation. The historical L160 RTL probe observed two home edges from
  C to U and six to eight from L1D installation to U.

### Controls on possible copy effects

| Candidate mechanism | Measured or modeled effect | Scope |
|---|---|---|
| DDR4 row hits and row conflicts | X3 `row_conflicts - row_hits = 4.459` c/hop; shifting copy placement (`copy_offset_h2` vs `copy_steady_h2`) moves `RdLat` by `-0.87` c and slows copy by `+0.34` c/l; `Ddr4Service` row modeling alone slows `memcpy` by **`+3.70` c/l**. | Opposite sign in this experiment |
| DDR4 bank parallelism and R/W turnaround | The X3 one-bank penalty is 1.022 cycles/load. The interpolated fixed-latency RTL control gives 0.680 cycles/load, leaving an estimated 0.342 cycles/load beyond that control; `read_dirty` slows reads `+7.49` c/l; `Ddr4Service` turnaround gives **`0.00` c/l** speedup on `memcpy`. | Small or opposite-sign effect in these controls |
| DDR4 refresh cadence | X3 sampled tail above `mode + 20` is `2.209%` (`tRFC / tREFI = 4.49%`); `Ddr4Service` refresh slows `memcpy` by **`+2.66` c/l**. | Opposite sign in this experiment |
| Periodic DMA prefetch pause | Periodic DMA raises cycle counts by 1.06% for X3 `copy_dmap_h2` and 8.28% for `read_dmap_h2`. | Opposite sign in this experiment |
| Full-line `GetMZero` / `PREFETCH_PORT` / destination page edges | The historical `699b7068` protocol predates `GetMZero` and `PREFETCH_PORT`. Its 4 KiB page stop matches the model. On the newer `cf4736435` window, replay has 914 destination reads at retirement and RTL has 530, with 1,024 source reads in each. The model accepts one more destination read while draining. The region counts leave prefetch causes unmeasured. Replaying the recorded instructions removes 2,342 of 49,567 excess cycles (4.72%). | Separate revisions and windows |
| Loop shape / `libc` vs `int-copy` / priming | `172.3` vs `171.5 MB/s` is only **`0.69` c/l (2.00%)**; random 50% dirty (`185.4–187.5` c/l), `+64B` offset (`188.1` c/l), and 8-load/8-store (`191.8` c/l) are all slower than `183.26` c/l. | Small or opposite-sign effect in these controls |

## Periodic DMA

The [X3 capture](../results/x3_copy_pair/README.md) gives cycle increases of
8.28% for `read_dmap_h2`, 8.20% for `read_dmap_h1`, and 1.06% for
`copy_dmap_h2`. These comparisons combine contention, cache effects,
prefetch pause, and interrupts. The median ratios of pause counts to timed
cycles range from 8.68% to 9.46%. The pause counter includes work outside
the timed interval.

The firmware deadline-to-resume bound has a 0.165% median across periodic
windows and a 0.219% maximum per-kernel median. Qualification requires the
sum of the bounds to be below 0.5% of each window and at most 0.4% of
`interrupts × 131072` cycles. The second limit averages across the
interrupts in that window.

The opt-in `CoherentDma` adapter represents the seven-quiet-edge prefetch
pause and mandatory absent-sector probes. It predicts +0.43% and -0.10%
periodic-read cycle changes for the two halves against measured increases
of 8.20% and 8.28%. The first copy half predicts 26.52 pause cycles per
accepted request against 97.78 measured. Use disjoint CPU and DMA buffers.

## DDR4 service controls

The [X3 service calibration](../results/x3_copy_pair/service_calibration.json)
compares derived service parameters and captures of row, bank, direction,
and refresh effects.

| Observable | X3 capture or derived target | `Ddr4Service` model | Comparison |
|---|---:|---:|---|
| Read / write parameter estimates | 41.010 / 28.973 cycles | 41.717 / 29.635 | +0.707 / +0.662 cycles (model minus target) |
| Row-conflict contrast | 4.459 cycles/hop | 6.299 cycles/hop | Row modeling adds 3.70 cycles per copied line |
| One-bank vs seven-bank contrast | 1.022 cycles/load | 0.000 cycles/load | 0.342 cycles/load above the interpolated fixed-latency control |
| Bus direction turnaround | `read_dirty` adds 7.49 cycles/load | 0.00 cycles/line in modeled `memcpy` | Different workloads |
| Sampled refresh tail above mode + 20 | 2.209% | Unsupported in the model | Refresh modeling adds 2.66 cycles per copied line |

The [DDR4 service experiment](../configs/ddr4_service_experiment.json)
exceeds the half-cycle parameter gates. Its one-bank contrast is zero and
its model omits full command scheduling and refresh postponement.

## Evaluation of `configs/vcu118_sync10i_measured_ddr.json`

### Published `vcu118_sync10i` budgets

This evaluation adds five percentage points to the absolute residuals
of the restored default [board study](../results/vcu118_sync10i/residual_study.json).

| Benchmark | Unit | Board | Restored default | Opt-in (`148/148`) | Opt-in `measured_ddr` (`115/81`) | Residual | Ceiling | Budget | <=10% |
|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| `sequential_read` | MB/s | 132.2 | 129.7 (-1.93%) | 126.1 (-4.60%) | **137.8** | **+4.22%** | 6.93% | **PASS** | **PASS** |
| `stride_16` | MB/s | 209.4 | 249.9 (+19.34%) | 192.2 (-8.23%) | **207.0** | **-1.12%** | 24.34% | **PASS** | **PASS** |
| `stride_32` | MB/s | 327.5 | 462.3 (+41.16%) | 266.4 (-18.64%) | **280.6** | **-14.32%** | 46.16% | **PASS** | FAIL |
| `stride_64` | MB/s | 518.1 | 524.2 (+1.18%) | 429.6 (-17.08%) | **505.1** | **-2.52%** | 6.18% | **PASS** | **PASS** |
| `stride_128` | MB/s | 1108.0 | 868.2 (-21.64%) | 918.7 (-17.08%) | **1107.1** | **-0.08%** | 26.64% | **PASS** | **PASS** |
| `sequential_write` | MB/s | 97.7 | 100.5 (+2.90%) | 65.3 (-33.20%) | **95.9** | **-1.86%** | 7.90% | **PASS** | **PASS** |
| `memcpy` | MB/s | 172.3 | 94.1 (-45.36%) | 139.7 (-18.92%) | **162.3** | **-5.82%** | 50.36% | **PASS** | **PASS** |
| `memset` | MB/s | 97.6 | 100.5 (+3.00%) | 65.3 (-33.14%) | **95.9** | **-1.77%** | 8.00% | **PASS** | **PASS** |
| `dram_chase` | ns/ld | 818.6 | 820.2 (+0.20%) | 880.2 (+7.53%) | **720.2** | **-12.02%** | 5.20% | **FAIL** | **FAIL** |
| `l2_chain` | ns/ld | 181.9 | 182.0 (+0.07%) | 184.5 (+1.44%) | **184.0** | **+1.15%** | 5.07% | **PASS** | **PASS** |

Changing the opt-in input from 148/148 to 115/81 reduces `dram_chase`
from 880.22 to 720.18 ns per load, a 160.04 ns change (32.01 CPU cycles).
The new result is 98.42 ns per load below the board (19.68 CPU cycles,
12.02%, beyond the 5.20% ceiling). Unmodeled address translation is one
possible contributor. It would take 36.5 additional cycles per DTLB miss
to account for the full difference at the observed miss rate.

### Historical `699b7068` RTL comparisons

On the constant-DDR `699b7068` RTL suite (`lookahead_validation.py`), the ten
controls test the opt-in structural mechanisms (`CoherentHome` +
recall/look-ahead L1D) under the historical symmetric RTL stub (`latency + 24`,
i.e., `104/104` and `184/184` read/write cycles — not physical `115/81`
latencies against a symmetric stub):

| Kernel | DDR input | RTL cycles | Model cycles | Excess c/unit | Residual | Gate (<=5%) |
|---|---:|---:|---:|---:|---:|:---:|
| `copy_steady_h2` | 80 | 1,147,695 | 1,358,767 | +25.77 | +18.39% | **FAIL** |
| `read_steady_h2` | 80 | 725,120 | 838,273 | +13.81 | +15.60% | **FAIL** |
| `write_steady_h2` | 80 | 957,603 | 995,176 | +4.59 | +3.92% | **PASS** |
| `chase_l2` | 80 | 108,969 | 109,893 | +0.45 | +0.85% | **PASS** |
| `chase_dram` | 80 | 272,464 | 285,650 | +6.44 | +4.84% | **PASS** |
| `copy_steady_h2` | 160 | 1,677,780 | 1,876,851 | +24.30 | +11.87% | **FAIL** |
| `read_steady_h2` | 160 | 699,536 | 694,955 | -0.56 | -0.65% | **PASS** |
| `write_steady_h2` | 160 | 1,531,991 | 1,575,484 | +5.31 | +2.84% | **PASS** |
| `chase_l2` | 160 | 109,479 | 110,375 | +0.44 | +0.82% | **PASS** |
| `chase_dram` | 160 | 435,826 | 448,530 | +6.20 | +2.91% | **PASS** |

## Disposition and archive references

- **Accuracy limits.** The `dram_chase` budget and the historical
  `copy_steady_h2` and L80 `read_steady_h2` comparisons remain outside
  their recorded tolerances.
- **Opt-in mechanisms**: selectable via configuration files
  ([`vcu118_sync10i_measured_ddr.json`](../configs/vcu118_sync10i_measured_ddr.json),
  [`l1d_full_line_experiment.json`](../configs/l1d_full_line_experiment.json),
  [`ddr4_service_experiment.json`](../configs/ddr4_service_experiment.json)) and
  explicit `ModelConfig` switches (`l1d_lookahead_hints`,
  `l1d_recall_controller`, `l2_coherent_home` [which requires
  `l1d_recall_controller=true`], `l2_lookup_interval_cycles`,
  `l2_prefetch_room_delay_cycles`, `l1d_full_line_stores`, `ddr.controller`,
  `ddr.write_latency_cycles`).
- **Evaluation sources.** Use `38bcbab5f` with
  [`tools/measured_ddr_evaluation.py`](../tools/measured_ddr_evaluation.py)
  to match the archived
  [evaluation fingerprints](../results/measured_ddr_profile/evaluation.json).
  The current automated checks in `tests/test_perf_measured_ddr.py` compare
  board predictions against tolerances.

- **Archived round audits**:
  [R6](memory_residuals_round6.md),
  [R5](memory_residuals_round5.md),
  [R4](memory_residuals_round4.md),
  [R3](memory_residuals_round3.md),
  [R2](memory_residuals_round2.md),
  [R1](memory_residuals_round1.md).
