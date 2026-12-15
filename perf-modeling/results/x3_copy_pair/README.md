# X3 capture audit and memory-service constraints

This directory holds both the PR #677 X3 capture audit (`audit.json`,
`duty_validation.json`, `image_identity.json`) and the memory-service
calibration inputs derived from the 160 qualified nonperiodic windows and 30
corrected periodic-DMA windows (`manifest.json`, `measurements.jsonl`,
`refresh_samples.json`, `service_calibration.json`, `model_validation.json`,
`historical_service_bound.json`, `checks.json`).

---

## X3 capture audit

The session used hardware/software revision `816a109e98801dbb7272e49db90393d74bf5ffe4`
with profiling counters enabled at the recorded CPU clock. The retained
image SHA-256 is `cb3721740ac176e4b74a2ab1b255190707c43e1a696a3a026ec191e2001956c1`;
an independent read of the saved image matches it. The DDR configuration is
MT40A1G16RC-062E, ROW_COLUMN_BANK, one rank, one bank-group bit, two bank bits,
72 data/ECC bits and ECC enabled. All twelve before/after/per-run ECC reports
are clean. The original implementation and clock configuration reports are retained in
the operator session.

The source logs and executables remain in the operator's original
`perfcapture_u08/runs` directory. `audit.json` binds every retained input by
SHA-256. Set `session_dir` to the session's path relative to the repository
root so the container can read it. Then run the audit.

```sh
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/x3-capture-audit.XXXXXX)
./scripts/frost.py run python3 perf-modeling/tools/audit_capture_session.py \
  "$session_dir" --out "$results_dir/capture-audit.json"
```

The audit reparses the raw UART, compares it with the saved measurements,
checks executable hashes against the manifest, and compares entry points and
every loaded segment, including permissions and BSS extents. Each application's
five ELF files differ in metadata but execute identical loaded programs.
It also checks the saved DDR IP hashes, ECC reports and five-run analysis gates.

### Why the initial session returned 4

`CAPTURE_ISR` was emitted only by `CaptureServiceMonitor` in cocotb. It watches
handler PCs and adjacent retirement signals and appends the observed count and
cycle bracket to a simulation log. Firmware emitted no such record: its
`isr_cycles` field starts after the compiler prologue and ends before the
compiler epilogue and MRET. The 141 hardware counters are present; none exposes
this per-interrupt retirement bracket. General flush and commit-stall counters
are not a substitute for all entry, save/restore and return costs.

The parser therefore left `periodic_duty_valid=null` for all six periodic
windows in each of five runs. The final result contains exactly 30 unmeasured
items, no measured gate failures and no repeat requests. Exit 4 was the older
procedure's acquisition-only exception; it never established native periodic
duty. Those 30 rows remain excluded from periodic calibration.

### Data retained from the initial session

All ten executions passed their functional checks, emitted ordered framing-2
records with all 141 counters, and passed the requested repetition checks.
The 160 nonperiodic windows (125 copy_pair and 35 dram_timing) pass the analysis
gates independently. Continuous DMA remains busy at every window end, refused
starts are zero, and writeback occupancy integrals have the expected ordering.
All refresh captures retain 16,384 histogram samples without overflow and
4,096 ordered deltas. The histogram mode is 88 cycles in all five runs.
Legacy counters 0 through 105 still include setup and are diagnostic only;
cache counters, HPM and instret use the documented tight windows.

Selected medians below use cycles per 64-byte line for streams, cycles per hop
for chases, and cycles per load for the other DRAM kernels. The chase result is
end-to-end service, not a value to copy directly into `DdrConfig.latency_cycles`.

| Application | Kernel | Median cycles | Spread | Cycles/unit | Prefetch share | Mean write response |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| copy_pair | copy_steady_h1 | 5,560,329 | 0.1376% | 84.8439 | 32.064% | 33.718 |
| copy_pair | copy_steady_h2 | 5,582,042 | 0.0783% | 85.1752 | 24.792% | 33.714 |
| copy_pair | read_steady_h1 | 2,957,301 | 0.6539% | 45.1248 | 58.572% | — |
| copy_pair | read_steady_h2 | 2,952,135 | 0.2902% | 45.0460 | 58.562% | — |
| copy_pair | stride16 | 2,607,016 | 0.5473% | 39.7799 | 71.535% | — |
| copy_pair | stride32 | 2,006,988 | 0.1058% | 30.6242 | 51.897% | — |
| copy_pair | write_steady_h1 | 2,558,767 | 0.0125% | 39.0437 | 0.000% | 33.930 |
| copy_pair | write_steady_h2 | 2,573,990 | 0.0007% | 39.2760 | 0.000% | 33.952 |
| dram_timing | chase_dram | 1,280,728 | 0.0586% | 78.1694 | 0.000% | — |
| dram_timing | chase_dram_dirty | 1,281,615 | 0.0514% | 78.2236 | 0.000% | 33.121 |
| dram_timing | one_bank | 452,539 | 0.0130% | 27.6275 | 0.000% | — |
| dram_timing | refresh_samples | 1,727,007 | 0.0779% | 105.4081 | 0.000% | — |
| dram_timing | row_conflicts | 1,156,907 | 0.0074% | 70.6120 | 0.000% | — |
| dram_timing | row_hits | 1,083,844 | 0.0056% | 66.1526 | 0.000% | — |
| dram_timing | seven_banks | 435,803 | 0.0158% | 26.6058 | 0.000% | — |

The full per-kernel table and source identities are in `audit.json`. Five
identical executions satisfy the 1% chase and 2% throughput spread limits.
Neither the missing periodic observation nor a session-wide exit 4 changes
these independent records into failed measurements.

### Periodic duty repair and qualification

The repaired firmware prints `CAPTURE_DUTY` bounds from each scheduled timer
deadline through a checkpoint after returning to the interrupted kernel. Entry
delay, store-queue drain, save/restore, MRET and return recovery are inside the
interval. Normal work up to the checkpoint makes the bound conservative. A
cycle/time bracket checks the fixed clock offset. For each window in
simulation the total observed request-to-normal-retirement cycles must
fit inside the firmware total with matching interrupt counts. The summed
firmware bound must be below 0.5% of the window and at most 0.4% of
`interrupts × 131072` cycles. The latter compares the window average.
Checkpoint instructions are part of the periodic workload.

Follow [the exact rerun procedure](../../../sw/apps/copy_pair/rerun_periodic.md):
five periodic-only executions, mask `0x080`, shift 0, with the R5 software SHA
and the existing identified image. The final checked exit must be 0. The old
full-session files stay unchanged, and the new periodic series is kept
separate. `duty_validation.json` records the completed qualification and source
identities.

The scaled executions at latencies 38, 80 and 160 pass these checks.
Reparsing only the executable's UART lines also passes the duty gates.
The cycles-per-interrupt maximum below is the largest window average at
each latency.

| Latency | Maximum window average (cycles/interrupt) | Maximum window duty | Maximum steady duty | Minimum reserve against 0.5% |
| --- | ---: | ---: | ---: | ---: |
| 38 | 297.600 | 0.2130% | 0.2271% | 54.59% |
| 80 | 323.000 | 0.2329% | 0.2464% | 50.71% |
| 160 | 299.667 | 0.2142% | 0.2286% | 54.27% |

The shortest L38 stride window contains an interrupt. All windows have zero
refused starts. The schedule remains 2,048 bytes every 131,072 cycles;
the strict 0.5% window gate and 0.4% steady qualification gate are unchanged.
Six nonperiodic program selections have identical loaded segments before
and after the repair.

---

## Memory-service capture constraints

The combined 190-window dataset (160 nonperiodic windows from the initial
session plus 30 corrected periodic-DMA windows from `1e9dcafc03f551b114af126bd32395842e745cd4`)
supplies the independent memory-service constraints for the optional full-line,
DMA and DDR4 experiments. Historical RTL and regression status remain visible
in the [residual audit](../../docs/memory_residuals.md). No default
configuration is changed and no per-kernel correction is applied.

### Inputs and provenance

- `manifest.json`: hardware and program revisions, source hashes, generated
  DDR configuration, executable/assembly/capture/ECC identities, and accepted
  versus excluded window counts. CPU units use the recorded period. All
  comparisons use cycles, without substituting another platform's clock.
- `measurements.jsonl`: 190 accepted windows, every raw PAIR line and counter,
  and the complete-handler duty observations. Five executions cover each
  of 38 application/kernel groups. The original 30 periodic windows remain
  explicitly excluded by identity; only their corrected replacements enter
  this file. Input qualification status and the exclusion reason are retained.
- `refresh_samples.json`: five complete histograms and ordered sample prefixes.
- `service_calibration.json`: counter-derived endpoint estimates, per-kernel
  medians/ranges, all pair and DMA ratios, row/bank contrasts, refresh tails,
  and a drained model transaction-count witness at three service latencies.
- `model_validation.json`: rerun of all ten historical RTL comparisons.
- `historical_service_bound.json`: rerun of the conditional historical
  regression bound with the merged source identities.
- `checks.json`: commands, source/output identities, software checks and
  unchanged historical residuals. Numerical acceptance and software checks
  have separate results.

The hardware revision is `816a109e98801dbb7272e49db90393d74bf5ffe4`. The corrected
periodic program is `1e9dcafc03f551b114af126bd32395842e745cd4`. The accepted
nonperiodic observations come from the first acquisition, not the superseded
periodic observations in the same input file. All 15 per-execution ECC reports
are clean. File hashes retain provenance without importing generated IP source.

### Calibration boundary

Matched-source serial simulation controls measure fill-slot residence as
`DDR_MODEL_LATENCY + 12`, apart from zero/one occupied-slot boundary edge.
The write control measures sent-slot residence as `DDR_MODEL_LATENCY + 5`.
Counter 120 is fill occupancy; counter 134 is sent writeback occupancy;
counter 117 counts accepted writes. Neither occupancy is silently treated
as the controller's latency parameter.

The clean random chase gives a read parameter **41.00984**, and the
read-dirty write responses give **28.97302** (`Wr/Rd = 0.70649`). Rounded
behavioral RTL inputs would be 41 and 29. The calibration uses no application
throughput target. These are constraints for a correctly staged model, not a
change to constructor defaults.

The L38/L80 interpolation in the report is explicitly a control calculation.
It is not a new simulation, a pipeline prediction, or validation of distinct
read/write parameters. Original controls share the two latencies.

### Reproduction

Use the model checkout at `737ae11c6` to reproduce these comparisons.
That revision's default board model enabled stream hints, recalls, and
the coherent home and predicted 139.7 MB/s for `memcpy`. The restored
default predicts 94.1 MB/s. From the historical checkout's
root, run inside the repository image.

```sh
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/x3-service.XXXXXX)
python3 perf-modeling/tools/memory_service_calibration.py \
  --store-witness --out "$results_dir/service_calibration.json"
python3 perf-modeling/tools/lookahead_validation.py \
  --out "$results_dir/model_validation.json"
python3 perf-modeling/tools/board_calibration.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/calibration.json"
python3 perf-modeling/tools/residual_study.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/residual_study.json"
python3 perf-modeling/tools/schedule_bound.py \
  perf-modeling/results/l1d_lookahead_r3/schedule_L80_stream.json \
  perf-modeling/results/l1d_lookahead_r3/schedule_L160_copy.json \
  --out "$results_dir/historical_service_bound.json"
python3 -m pytest tests/test_perf_memory_service.py
```

The historical RTL validation intentionally exits 1 while three comparisons
exceed 5%. Successful service analysis writes constraints; its exit zero does
not mean pipeline acceptance. The measured full-line write has at most one
read across 8,192 lines, whereas the R4 model acquired about one memory
line per written line. The optional full-line path reproduces the one-read
count; optional coherent DMA and DDR4 service profiles remain open on their
end-to-end acceptance gates.
