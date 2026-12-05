# Memory residual audit

**U08 is recorded as an explained discrepancy. `origin/main`'s default model is
unchanged.** All default `ModelConfig` numerical outputs and checked-in
default artifacts (`FROST_perf_model_report.md`, `frost_perf_sweep.json`,
`coremark/model_coremark_output.json`, `coremark_exploration.json`,
`coremark_optimization_report.md`, `frost_perf_rtl_alignment.json`,
`frost_perf_selftest.json`, and `vcu118_sync10i/calibration.json`) are
byte-identical to `origin/main`; `ci_baseline.json` and
`vcu118_sync10i/residual_study.json` differ only in their refreshed
implementation SHA-256 source fingerprints, and freshly run
`board_calibration.py`, `residual_study.py`, and `sweep_memory.py` preserve
`origin/main`'s emitted `"write_latency_cycles": null` schema. Every
look-ahead, home, recall, full-line, DDR4-service, coherent-DMA, and
measured-DDR extension is opt-in (selecting `l2_coherent_home=true` requires
`l1d_recall_controller=true` so replacement recalls can complete).

Under the measurement-derived opt-in profile
[`configs/vcu118_sync10i_measured_ddr.json`](../configs/vcu118_sync10i_measured_ddr.json)
(`ddr.latency_cycles = 115`, `ddr.write_latency_cycles = 81`, with opt-in
`l1d_lookahead_hints`, `l1d_recall_controller`, `l2_coherent_home`,
`l2_lookup_interval_cycles = 10`, and `l2_prefetch_room_delay_cycles = 2`),
**25.50 of the 34.68 excess cycles/line (73.5%)** in U08 (exact ledger:
25.49393 of 34.67831 cycles/line, 73.52%, with 25.50 from the rounded
183.26 - 157.76 difference) come from the measurement-derived DDR read and
write latencies, reducing `memcpy` error from **-18.92%** (139.70 MB/s,
183.26 cycles/line) to **-5.82%** (162.27 MB/s, 157.76 cycles/line against
172.3 MB/s / 148.58 cycles/line). The remaining **9.18 cycles/line (26.5%,
exact 9.18439)** are attributed to the home and L1D scheduling differences
observed on constant-DDR RTL in
[`schedule_L160_copy.json`](../results/l1d_lookahead_r3/schedule_L160_copy.json).

Because the opt-in profile passes **9 of 10** published `vcu118_sync10i`
budgets (failing `dram_chase` at **-12.02%** against its **5.20%** ceiling
because the model has no Sv39 page walker) and **7 of 10** historical
`699b7068` RTL comparisons within 5% (failing three controls because of the
remaining constant-DDR home/L1D scheduling gap), the default model is not
changed.

## U08: explained discrepancy (34.68 cycles/line)

On `vcu118_sync10i` (200 MHz CPU, 100 MHz L2 home, 128 moved bytes per 64-byte
copied line):

- Hardware `memcpy` measures **172.3 MB/s** (**148.58 cycles/line**, exact
  148.57806); the scalar integer-copy sibling measures **171.5 MB/s**
  (**149.27 cycles/line**, a 0.69 cycles/line difference).
- Default `origin/main` (`CacheLevel`, `l1d_lookahead_hints=False`,
  `rd = wr = 148`) models **94.1 MB/s** (**-45.36%**).
- Opt-in R1+R2 home/recall/look-ahead (`CoherentHome`, `l1d_recall_controller`,
  `l1d_lookahead_hints`, `l2_lookup_interval_cycles = 10`,
  `l2_prefetch_room_delay_cycles = 2`) at the archived symmetric `rd = wr = 148`
  models **139.70 MB/s** (**-18.92%**, **183.26 cycles/line**, exact
  183.25638) — an unexplained excess of **34.68 cycles/line** (exact 34.67831).
  In that state the store queue is full **99.1%** of cycles, destination misses
  occur on **0.78/line** (mean 183.70 cycles/line), L2 writeback slots are
  occupied **196.93 slot-cycles/line** (173.17 dirty + 24.55 clean), L1D is
  busy **67.0%** of cycles, and L2 prefetch supplies **20.2%** of fills.

### 1. Measurement-derived DDR read and write latencies: 25.50 of 34.68 cycles/line (73.5%)

Two measurement-derived parameters (a throughput-bound inference for `rd` and
a write/read ratio transferred from X3, rather than direct endpoint
measurements of both latencies on VCU118) account for three-quarters of the
gap with **no per-kernel fitting**:

1. **Read latency `ddr.latency_cycles = 115` (from `stride_128` Little's-Law bound)**:
   `vcu118_sync10i` `stride_128` (1,108.0 MB/s, 23.10 CPU cycles/access) has
   zero prefetch, zero stores or writebacks, seven active L1D load endpoints,
   and only **0.0016 DTLB misses/line** — isolating physical DDR read service
   without virtual-memory translation contamination. At `rd = 148`, opt-in R1+R2
   underpredicts `stride_128` by **-17.08%** (27.86 vs 23.10 cycles/access).
   Lowering `rd` from `148` to `115` removes two distinct biases baked into the
   archived `dram_chase`-fitted `148`:
   - **12.0 cycles** of `CoherentHome` latency overshoot (+6 home cycles x 2
     CPU/home ratio), and
   - **~21 cycles** of Sv39 DTLB page-walk latency absorbed into `dram_chase`'s
     single scalar latency fit (`dram_chase` drops by -19.68 CPU cycles/hop =
     -98.4 ns, which divided by its 0.5392 DTLB walks/hop equals 36.5
     cycles/walk — matching `l2_chain`'s 36.4 CPU cycles/hop).
   At `rd = 115`, `stride_128` moves from **-17.08%** to **-0.08%** (1,107.1 vs
   1,108.0 MB/s).

2. **Write latency `ddr.write_latency_cycles = 81` (from X3 write/read ratio)**:
   The qualified X3 endpoint captures
   ([`service_calibration.json`](../results/x3_copy_pair/service_calibration.json))
   measure read service at **41.00984 cycles** and write service at
   **28.97302 cycles**, a write/read ratio of **0.70649** (`0.706`) because AXI
   write responses (`B`) complete at the DDR controller write buffer rather
   than waiting for DRAM read return. Scaling `rd = 115` by that measured ratio
   gives `wr = round(115 * 0.70649) = 81` (equivalently `round(115 * 0.706) =
   81`). Because `memcpy`, `sequential_write`, and `memset` are throttled by
   dirty writeback slot residence (173.17 dirty slot-cycles/line on `memcpy`),
   charging `148` instead of `81` on writes starved the store queue.

Combining `rd = 115` and `wr = 81` in
[`configs/vcu118_sync10i_measured_ddr.json`](../configs/vcu118_sync10i_measured_ddr.json)
moves `memcpy` from **183.26** to **157.76 cycles/line** (**162.27 MB/s**,
**-5.82%**), removing **25.49393 cycles/line (25.50 c/l, 73.52%)** of the
34.67831-cycle gap and bringing every write and strided bandwidth kernel except
`stride_32` inside 6% of hardware.

### 2. Remaining 9.18 cycles/line (26.5%): home and L1D scheduling differences

Subtracting the 25.50 cycles/line DDR share leaves **9.18 cycles/line** (exact
9.18439, **26.48%**). The constant-DDR historical RTL controls (`699b7068`,
[`lookahead_validation.py`](../tools/lookahead_validation.py)) support
attributing this remaining excess to home and L1D scheduling differences
independent of physical DDR and page walks:

- At fixed symmetric DDR (`L = 80` and `L = 160`), `copy_steady_h2` still runs
  **+25.77 cycles/line (+18.39%)** slow at `L = 80` and **+24.30 cycles/line
  (+11.87%)** slow at `L = 160` (+18.60 and +18.11 cycles/line even after
  removing the 6-cycle `CoherentHome` overshoot seen on `chase_dram`), while
  `read_steady_h2` at `L = 80` is **+15.60%** slow (with equal ~1% L2 prefetch
  share at `L = 160`).
- Direct RTL probe measurements in
  [`schedule_L160_copy.json`](../results/l1d_lookahead_r3/schedule_L160_copy.json)
  identify four concrete home and L1D scheduling differences present in the
  copy window:
  1. **Early primary forwarding**: all **31,484** observed primary `G` grants
     forward **1–7 home cycles before** L2 array update finishes
     (`memory_to_forward = 1` edge, `forward_to_primary_G = 2–3` edges),
     whereas the model holds primary grants until update completion.
  2. **Store-record over-sealing and L1D arbitration**: the model seals
     **19,785** store records at L80 and **17,728** at L160 versus **16,384**
     ideal and serializes lookup/install/writeback arbitration (`L1D busy =
     67.0%`).
  3. **Shorter release span**: RTL measures `C -> U = 2` home cycles versus `4`
     (`coherence_release_cycles = 8` CPU cycles) in the model.
  4. **Parallel home completion and separate writeback path**: home writeback
     `W`-to-`WA` spans **14–42** home edges in parallel with fill forwarding.

These controls and probes establish scheduling discrepancies on another
workload/configuration, not a closed decomposition on VCU118: a
corrected-model replay implementing these four mechanisms on the `115/81`
VCU118 configuration has not yet been run, so their exact combined share of
the 9.18439-cycle remainder has not been closed directly.

### 3. Ruled-out causes for U08

| Candidate mechanism | Measured / modeled effect on U08 | Disposition |
|---|---|---|
| DDR4 row hits and row conflicts | X3 `row_conflicts - row_hits = 4.459` c/hop; shifting copy placement (`copy_offset_h2` vs `copy_steady_h2`) moves `RdLat` by `-0.87` c and slows copy by `+0.34` c/l; `Ddr4Service` row modeling alone slows `memcpy` by **`+3.70` c/l**. | **Ruled out** (wrong sign) |
| DDR4 bank parallelism and R/W turnaround | X3 `one_bank - seven_banks = 1.022` c/load (`~0.68` c/load already appears in constant-service RTL controls, leaving `<=0.34` c/load physical); `read_dirty` slows reads `+7.49` c/l; `Ddr4Service` turnaround gives **`0.00` c/l** speedup on `memcpy`. | **Ruled out** (small / wrong sign) |
| DDR4 refresh cadence | X3 sampled tail above `mode + 20` is `2.209%` (`tRFC / tREFI = 4.49%`); `Ddr4Service` refresh slows `memcpy` by **`+2.66` c/l**. | **Ruled out** (wrong sign) |
| Periodic DMA prefetch pause (U04) | Periodic DMA slows X3 `copy_dmap_h2` by **`+1.06%`** and `read_dmap_h2` by **`+8.28%`**. | **Ruled out** (wrong sign) |
| Full-line `GetMZero` / `PREFETCH_PORT` / destination page edges | Both `GetMZero` and `PREFETCH_PORT` are absent from `699b7068` ([`rule_scope.json`](../results/memory_service_r6/rule_scope.json)); the 4 KiB page stop already matches RTL. On the newer `cf4736435` window, 384 extra destination reads (`914` model vs `530` RTL, `1,024` source reads in both) stem from `mod 64 == 0, 1` seeding L2 destination prefetch, and replaying all 43,019 recorded instructions removes only 2,342 of 49,567 cycles (**4.72%**). | **Ruled out** for historical U08 |
| Loop shape / `libc` vs `int-copy` / priming | `172.3` vs `171.5 MB/s` is only **`0.69` c/l (2.00%)**; random 50% dirty (`185.4–187.5` c/l), `+64B` offset (`188.1` c/l), and 8-load/8-store (`191.8` c/l) are all slower than `183.26` c/l. | **Ruled out** (negligible / wrong sign) |

## U04: periodic DMA pause slows the board (wrong sign for U08)

U04 is measured across 30 qualified periodic-DMA windows on X3
([`results/x3_copy_pair/README.md`](../results/x3_copy_pair/README.md)):

- **Effect on U08 — wrong sign**: periodic DMA **slows** the board rather than
  speeding it up: `+8.28%` (`+8.2793%`) on `read_dmap_h2`, `+8.20%` on
  `read_dmap_h1`, and `+1.06%` on `copy_dmap_h2`, with L2 prefetch paused for
  **8.68–9.46%** of the cycle bracket.
- **Interrupt overhead is bounded and small**: firmware interrupt overhead has
  a measured **maximum per-kernel median upper bound of 0.219%** (**0.165%**
  overall median across periodic captures; qualification gate `< 0.5%` per
  window and `<= 0.4%` per complete period), too small to account for the
  `+8.28%` read penalty.
- **Opt-in model status**: `CoherentDma` (`memory_service.py`) implements the
  seven-quiet-edge prefetch pause and mandatory absent-sector probes
  (`dma_probes`), but underpredicts native periodic-read slowdown (`-0.10%` /
  `+0.43%` vs `+8.28%` / `+8.20%` measured; `26.52` vs `97.78` pause cycles per
  accepted request on `copy_dmap_h1`). It remains opt-in and restricted to
  disjoint DMA buffers.

## U07: DDR4 banks, turnaround and refresh measured (small or wrong sign for U08)

U07 is measured across 160 qualified non-periodic windows on X3
([`service_calibration.json`](../results/x3_copy_pair/service_calibration.json)):

| Observable | Measured (X3) | `Ddr4Service` model | Contribution to U08 |
|---|---:|---:|---|
| Read / write endpoint means | **41.010 / 28.973 cycles** (`Wr/Rd = 0.70649`) | 41.717 / 29.635 (+0.707 / +0.662) | **Wr/Rd = 0.706** supplies Rank 2 (`wr = 81`) |
| Row-conflict contrast | **4.459 cycles/hop** | 6.299 cycles/hop | Slows `memcpy` **`+3.70` c/l** (wrong sign) |
| One-bank vs seven-bank contrast | **1.022 cycles/load** (`~0.68` c/load in constant-DDR RTL, `<=0.34` physical) | 0.000 cycles/load | Small (`<=0.34` c/load) |
| Bus direction turnaround | `read_dirty` slows reads `+7.49` c/l | `0.00` c/l speedup on `memcpy` | Wrong sign / negligible |
| Sampled refresh tail (`> mode + 20`) | **2.209%** (`tRFC / tREFI = 4.49%`) | Unsupported (`2.982%` endpoint interval differs from CSR loop) | Slows `memcpy` **`+2.66` c/l** (wrong sign) |

Except for the **0.706** write/read endpoint ratio (captured directly by
`ddr.write_latency_cycles = 81` in the opt-in profile), physical DDR4 bank,
row, turnaround, and refresh effects are **small or wrong sign** for U08.
[`configs/ddr4_service_experiment.json`](../configs/ddr4_service_experiment.json)
remains opt-in while its endpoint means (+0.707 / +0.662 cycles vs 0.5-cycle
fit gate), zero bank contrast, and unmodeled refresh postponement stay open.

## Evaluation of `configs/vcu118_sync10i_measured_ddr.json`

### Published `vcu118_sync10i` budgets (9 of 10 pass; 8 of 10 within 10%)

Ceilings are `origin/main`'s published regression budgets
(`|origin/main residual| + 5%`, from
[`results/vcu118_sync10i/residual_study.json`](../results/vcu118_sync10i/residual_study.json)):

| Benchmark | Unit | Board | `origin/main` default | Opt-in R1+R2 (`148/148`) | Opt-in `measured_ddr` (`115/81`) | Residual | Ceiling | Budget | <=10% |
|---|---|---:|---:|---:|---:|---:|---:|:---:|:---:|
| `sequential_read` | MB/s | 132.2 | 129.7 (-1.93%) | 126.1 (-4.60%) | **137.8** | **+4.22%** | 6.93% | **PASS** | **PASS** |
| `stride_16` | MB/s | 209.4 | 249.9 (+19.34%) | 192.2 (-8.23%) | **207.1** | **-1.12%** | 24.34% | **PASS** | **PASS** |
| `stride_32` | MB/s | 327.5 | 462.3 (+41.16%) | 266.4 (-18.64%) | **280.6** | **-14.32%** | 46.16% | **PASS** | FAIL |
| `stride_64` | MB/s | 518.1 | 524.2 (+1.18%) | 429.6 (-17.08%) | **505.1** | **-2.52%** | 6.18% | **PASS** | **PASS** |
| `stride_128` | MB/s | 1108.0 | 868.2 (-21.64%) | 918.7 (-17.08%) | **1107.1** | **-0.08%** | 26.64% | **PASS** | **PASS** |
| `sequential_write` | MB/s | 97.7 | 100.5 (+2.90%) | 65.3 (-33.20%) | **95.9** | **-1.86%** | 7.90% | **PASS** | **PASS** |
| `memcpy` | MB/s | 172.3 | 94.1 (-45.36%) | 139.7 (-18.92%) | **162.3** | **-5.82%** | 50.36% | **PASS** | **PASS** |
| `memset` | MB/s | 97.6 | 100.5 (+3.00%) | 65.3 (-33.14%) | **95.9** | **-1.77%** | 8.00% | **PASS** | **PASS** |
| `dram_chase` | ns/ld | 818.6 | 820.2 (+0.20%) | 880.2 (+7.53%) | **720.2** | **-12.02%** | 5.20% | **FAIL** | **FAIL** |
| `l2_chain` | ns/ld | 181.9 | 182.0 (+0.07%) | 184.5 (+1.44%) | **184.0** | **+1.15%** | 5.07% | **PASS** | **PASS** |

Only `dram_chase` fails its published budget (-12.02% vs 5.20%) because the
model has no Sv39 page walker (`-98.4 ns = -19.68 CPU cycles/hop`, matching
`0.5392 DTLB walks/hop x 36.5 cycles/walk`).

### Historical `699b7068` RTL comparisons (7 of 10 pass within 5%)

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

- **Default model**: unchanged (`== origin/main`). Promoted defaults require
  every published comparison and budget to pass — which in turn requires an
  Sv39 page walker (for `dram_chase`) and the remaining home/L1D scheduling
  rules (early primary forwarding, store-record sealing, `C -> U`, parallel
  writeback arbitration).
- **Opt-in mechanisms**: selectable via configuration files
  ([`vcu118_sync10i_measured_ddr.json`](../configs/vcu118_sync10i_measured_ddr.json),
  [`l1d_full_line_experiment.json`](../configs/l1d_full_line_experiment.json),
  [`ddr4_service_experiment.json`](../configs/ddr4_service_experiment.json)) and
  explicit `ModelConfig` switches (`l1d_lookahead_hints`,
  `l1d_recall_controller`, `l2_coherent_home` [which requires
  `l1d_recall_controller=true`], `l2_lookup_interval_cycles`,
  `l2_prefetch_room_delay_cycles`, `l1d_full_line_stores`, `ddr.controller`,
  `ddr.write_latency_cycles`).
- **Reproducible evaluation**: [`tools/measured_ddr_evaluation.py`](../tools/measured_ddr_evaluation.py)
  and [`results/measured_ddr_profile/evaluation.json`](../results/measured_ddr_profile/evaluation.json);
  automated checks in `tests/test_perf_measured_ddr.py`.
- **Archived round audits**:
  [R6](memory_residuals_round6.md),
  [R5](memory_residuals_round5.md),
  [R4](memory_residuals_round4.md),
  [R3](memory_residuals_round3.md),
  [R2](memory_residuals_round2.md),
  [R1](memory_residuals_round1.md).
