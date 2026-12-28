# Memory residual audit before replacement recalls

This is the archived round-one audit at `9b50c2073`; current results are in
[memory_residuals.md](memory_residuals.md).

The L1D source-overlap mechanism is confirmed, but **U08 is not closed and
this default change has not passed acceptance**. The model now issues
registered L1D stream hints and uses circular read-slot arbitration. The
published copy prediction changes from 94.1 to 137.8 MB/s against
172.3 MB/s: -45.36% to -20.04%. The sequential-read prediction becomes
160.0 MB/s (+21.03%), which is a regression.
Equal-service RTL checks also fail the 5% target for several streams.
These failures prevent treating the smaller copy residual as a validated
correction or assigning the remaining discrepancy entirely to memory service.

No latency was fitted. The historical `l2_data_cycles=39` and
`ddr.latency_cycles=148` are unchanged. The simulation mirror retains its
previously established RTL quantities, `l2_data_cycles=29` and DDR latency
plus 24 cycles. Neither comparison searches parameters or changes tolerances.

## What the L1D probe establishes

The pinned revision is `699b7068e8e8f192463ea9727266e0248f4c5fff`. Separate
throwaway checkouts run the archived scalar workload with 16 KiB L1D,
256 KiB L2 and a home sharing the CPU clock. The added observer records
first demand reports, cursor capture, conflict sampling, Idle selection and
accepted acquisitions. The kernel addresses identify the steady halves;
marker loads are not used as window boundaries. The
[capture manifest](../results/l1d_lookahead/captures.json), summary files
and the [observer patch](../results/l1d_lookahead/probe.patch) retain the evidence.
The fresh read/write/chase group uses mask `0x304`, and the copy uses `0x020`;
these groupings differ from the original latency-80 multi-kernel captures.
The comparison below keeps the original captures as its reference. The
latency-160 write stream was absent from that archive and is supplemented
by this capture; its provenance is marked in `rtl.json`.

The rule in `coherence_read_stream.sv` and `coherence_l1d.sv` is:

1. Three adjacent first-look-up demand misses confirm an ascending stream.
   Once confirmed, adjacent hits also advance its frontier. A nonadjacent
   miss, including a return to the preceding sector, replaces the stream.
2. A one-entry hint buffer consumes the cursor independently of controller
   availability. A later edge, outside an active hint operation, samples
   ownership conflicts. A sampled conflict discards the hint even if it disappears before Idle selection.
3. A hint stays within eight 32-byte sectors of the frontier and within its
   4 KiB page. With eight endpoints it uses endpoint 7, then 6. Ownership
   includes live endpoints through U, buffered stores and frozen victims.
4. Maintenance and atomics cancel hinting. Offered or retained probes and
   invalidation-cut state suppress it too. Hint selection has the lowest Idle
   priority. LookupWait and Acquire recheck eligibility. The historical
   PrefetchOp reads both tags and data: it sets neither early-reply flag.
   A resident hint then stops without an acquisition or replacement touch.
   LookupWait selects the endpoint; Acquire retains that choice even if a
   higher endpoint becomes free. A deferred conflict check needs another
   edge before Idle selection can consume it.
5. CPU reads occupy independently captured slots even without the hit port.
   The lowest free slot is allocated; controller selection is circular.
   Released attached reads compete with new reads in that slot order.
   A demand grant with waiters can credit a read turn; a hint grant cannot.

The original model only implemented the stream detector, endpoint pool and
an immediate hint lookup. It also coupled historical read admission to an
idle controller. Correcting the buffer without correcting read arbitration
left the unwanted sequential-read hint rate essentially unchanged. Circular
selection explains why a read stream has many more same-page replacements
than a copy stream. There is no kernel-name or load/store-ratio policy.

| Latency | Kernel, second half | Hint GetS / source sectors | Same-page stream replacements | Next source before destination |
|---:|---|---:|---:|---:|
| 80 | copy_steady_h2 | 5,685 / 16,384 | 557 | 95.73% |
| 80 | read_steady_h2 | 1,233 / 16,384 | 3,942 | N/A |
| 160 | copy_steady_h2 | 11,900 / 16,384 | 2 | 100.00% |
| 160 | read_steady_h2 | 12 / 16,384 | 6,128 | N/A |

The ordering column uses L1D endpoint acceptance; the earlier study measured
home acceptance. The summaries also retain each hint's Lookup-to-Acquire
cycle distribution: every successful observed hint takes five cycles from
Lookup to Acquire, consistent with the full data read. At latency 160, the
read and copy address windows contain 16,384 and 32,764 captured recall
probes, respectively. The median from capture to accepted reply is three
cycles, or four samples counting both endpoints. The spans exclude
offered-probe waiting and subsequent home work.

Every recorded hint lookup has an eligible preceding Idle selection, and
every accepted hint uses the permitted endpoints and page/window/ownership
guards. The summaries also check the register edges from capture through
conflict sampling and selection, and report zero violations. This establishes
the hint rule and source overlap; it does not establish whole-model cycle accuracy.

## Equal-service comparison with RTL

[model_validation.json](../results/l1d_lookahead/model_validation.json)
records the configurations, source hashes, counters and predictions from
`tools/lookahead_validation.py`. It retains the original step-1 micro-op
mirror, rather than claiming an instruction replay. Throughput units are
cycles per 64-byte line, with copy counted per source line; chases use cycles
per hop. A positive error is slower than RTL. The target is an absolute
cycle error no greater than 5% for every row.

| DDR latency | Kernel | RTL cycles/unit | Model cycles/unit | Cycle error |
|---:|---|---:|---:|---:|
| 80 | copy_steady_h2 | 140.10 | 142.68 | +1.84% |
| 80 | read_steady_h2 | 88.52 | 75.09 | -15.17% |
| 80 | write_steady_h2 | 116.89 | 96.72 | -17.26% |
| 80 | chase_l2 | 53.21 | 53.80 | +1.11% |
| 80 | chase_dram | 133.04 | 133.51 | +0.36% |
| 160 | copy_steady_h2 | 204.81 | 190.19 | -7.14% |
| 160 | read_steady_h2 | 85.39 | 76.34 | -10.60% |
| 160 | write_steady_h2 | 187.01 | 141.42 | -24.38% |
| 160 | chase_l2 | 53.46 | 53.93 | +0.89% |
| 160 | chase_dram | 212.81 | 213.04 | +0.11% |

The acceptance result is **failed**. The copy's overlap improves, but its
prefetch share still differs substantially from RTL. At latency 80, the
final reconstruction prefetched 42.6% of its copy fills against 14% in
RTL, and 98.4% of read fills against 86%. The write kernel issues no L1D
read-stream hints and retains its previous large error. These are not
independent confirmations of the new default. The model implements the
registered buffer and read-slot rules, but has no recall-probe input to
reproduce the RTL's global hint exclusion during probe service. Its hint
acquisition counts also remain incorrect: 15,682 for the copy
against 5,685 in the fresh capture, and zero for the read against 1,233.
The buffer change alone is therefore incomplete.

The generic L2 still omits the RTL's unconditional two-sector victim recalls
and clean-victim writeback-slot lifetime. Real recalls also consume L1D
controller service ahead of hints and reads. The RTL can recover prefetch
coverage through hit-triggered training. The previous study varied lookup
timing, room sampling, and other controls. Clean-victim slot lifetime
remains unmodeled in this study.

## Every published residual

The before figures are retained in
[before.json](../results/l1d_lookahead/before.json), from revision `2bd1abc15`.
The older comparison with `536266ca8` and its detailed lifecycle audit remain
in [the previous audit](memory_residuals_prior.md). The new
[residual study](../results/l1d_lookahead_r2/before.json) and
[calibration](../results/l1d_lookahead_r2/calibration_before.json) were regenerated
with the repository scripts. Each error is `100 * (prediction / measurement
- 1)`. Rates are MB/s; the last two rows are ns per load. Positive rate error
means too fast; positive chase error means too slow.

| Kernel | Measured | Before | After | Error before | Error after | Change, points |
|---|---:|---:|---:|---:|---:|---:|
| Sequential 8-byte read | 132.2 | 129.7 | 160.0 | -1.93% | +21.03% | +22.96 |
| Stride 16 B | 209.4 | 249.9 | 261.3 | +19.34% | +24.77% | +5.43 |
| Stride 32 B | 327.5 | 462.3 | 445.7 | +41.16% | +36.10% | -5.06 |
| Stride 64 B | 518.1 | 524.2 | 524.2 | +1.18% | +1.18% | +0.00 |
| Stride 128 B | 1108.0 | 868.2 | 868.2 | -21.64% | -21.64% | +0.00 |
| Sequential 8-byte write | 97.7 | 100.5 | 100.5 | +2.90% | +2.90% | +0.00 |
| memcpy | 172.3 | 94.1 | 137.8 | -45.36% | -20.04% | +25.32 |
| memset | 97.6 | 100.5 | 100.5 | +3.00% | +3.00% | +0.00 |
| DRAM chase | 818.6 | 820.2 | 820.2 | +0.20% | +0.20% | +0.00 |
| L2 chain | 181.9 | 182.0 | 184.1 | +0.07% | +1.21% | +1.15 |

The read and stride-16 regressions are explicit. Independent slot capture
removes serialization that previously compensated for missing service in
the abstraction. Disabling hints on the new read path makes sequential read
+27.30%; simply reverting the hint enable does not
restore the former agreement. The omitted recall/admission behavior and the
approximate pipeline/workload scheduling must be separated by further
captures; their quantitative shares are not established here. No latency
was changed to recover these rows.

The optional sourced home constraints remain lookup interval ten and room
delay two, from five home cycles and the historical 2:1 clock ratio. They
give copy 137.2 MB/s (-20.37%), while materially worsening
the stride-64 and stride-128 comparisons relative to their former combined
profile. Every affected row is retained below; this profile is not accepted
as a replacement calibration either.

| Kernel | Earlier lookup + room | New lookup + room | New hints disabled |
|---|---:|---:|---:|
| Sequential 8-byte read | -1.93% | +15.12% | +27.30% |
| Stride 16 B | +19.09% | +16.52% | +29.34% |
| Stride 32 B | +26.21% | -5.13% | +37.98% |
| Stride 64 B | +1.16% | -15.92% | +1.18% |
| Stride 128 B | -7.66% | -22.88% | -21.64% |
| Sequential 8-byte write | -2.75% | -2.75% | +2.90% |
| memcpy | -46.93% | -20.37% | -45.86% |
| memset | -2.67% | -2.67% | +3.00% |
| DRAM chase | +0.20% | +0.20% | +0.20% |
| L2 chain | +2.04% | +3.30% | +1.21% |

The full JSON also retains lookup-only, room-only, prefetch-disabled,
release-doubled, hit-path and CPU-clock ablations. `hints_disabled_control`
now disables the default hints; the earlier `hints_enabled_control` is
preserved in the before record. Controls demonstrate sensitivity and do not
attribute an observed residual to a particular missing mechanism.

## What remains open

- **U08 model-side acceptance:** complete valid-victim recall and prefetch
  admission/recovery, then repeat all streams and chases at both latencies.
  The L1D rule is established; the 5% cycle target is not met.
- **U08 memory-side evidence:** the planned hardware capture is still
  required. Record read and write response distributions separately, victim
  occupancy, physical source/destination layout, the compiled copy loop and
  translation activity. Compare the same kernels in RTL and on the measured
  platform before assigning a DDR parameter. Current full-line stores and
  the newer `PREFETCH_PORT` hint path also differ from this historical revision and must be modeled for a current
  write/copy comparison. This missing capture does not excuse the failed
  equal-service simulation checks.
- **Home service and ownership:** optional tag-port occupancy and sampled
  fill room do not implement all home arbitration, recall or retry stages.
  PutM still uses the read-side L2 response component despite the RTL's
  read-free acknowledgement path. L1D victim reservation still invalidates
  early. Both are explicit remaining abstractions. The model also uses a
  coarse credited-read turn; the RTL conditionally yields to endpoint zero
  and local traffic. Acquisition ownership checks are evaluated at model
  stage boundaries, without every simultaneous input-register case.
- **DMA pause and identity transport:** the RTL pauses new prefetch
  admissions beside DMA and retains identities through U. There is no
  measured DMA/pause schedule for sync10i, nor a complete integration capture
  of source-0 transport. No guessed pause duty or transport delay was added.
- **DDR4 and translation:** the controller still has fixed service latency,
  no bank/row state, refresh or bus turnaround, and equal read/write latency.
  The 148-cycle historical fit contains about 0.54 DTLB misses per chase hop;
  it cannot identify stream service or write acknowledgements. Recover the
  generated controller/address map and measure translation-controlled row
  hits, conflicts, chases and mixed traffic before extending it.

The original sync10i integration revision, full logs, benchmark executables,
linked libc and generated memory-controller configuration remain absent.
The one published data set cannot establish variability or close these
mechanisms. None is classified as insignificant.

## Other calibrations and checks

The binary-bound BRAM recapture gives **+5.374273%** replay IPC error against
the RTL run for the same instructions, within the 10% tolerance. It
reproduces the preceding replay's cycle and retirement totals.
[bram_calibration.json](../results/l1d_lookahead/bram_calibration.json)
records the fresh comparator result and source hashes. Its compressed stream
is `fa56f9eca410ea8324fe830a913c820191a21bb89f3c5d6b0a7b7b7a893968a9`.
The original baseline stream and ELF identities are retained separately;
only the checked implementation hashes are refreshed after this comparison.

The L1D dependent, two-chain and four-chain spans remain 4,599, 2,296 and
1,146 cycles, checked by the performance tests. The random-load calibration
was replayed from its original captured addresses and retains its existing
-17.7% residual; it is not retuned. The four refreshed cases are in
[hit_path_comparison.json](../results/l1d_lookahead/hit_path_comparison.json). The older aggregate
CoreMark comparison describes an archived run. The model predicts a longer
execution for the default synthetic CoreMark workload than in the preceding
configuration. The exploration, synthetic sweep, source audit and generated
reports were regenerated. Synthetic fixture agreement does not waive the RTL
failures.

To reproduce these comparisons, use the model checkout at `9b50c2073`.
Put outputs in a directory under the checkout so they persist after each
container exits.

```bash
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/l1d-lookahead.XXXXXX)
./scripts/frost.py run python3 perf-modeling/tools/board_calibration.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out "$results_dir/calibration.json"
./scripts/frost.py run python3 perf-modeling/tools/residual_study.py \
    --data-set perf-modeling/results/vcu118_sync10i \
    --out "$results_dir/residual_study.json"
./scripts/frost.py run python3 perf-modeling/tools/lookahead_validation.py \
    --out "$results_dir/lookahead_validation.json"
./scripts/frost.py run pytest tests/test_perf*.py tests/test_instruction_trace.py \
    tests/test_calibration_trace.py -q -p no:cacheprovider
```

The look-ahead comparator exits nonzero when a reference is missing or a
row fails 5%. Recreate the probe in a checkout at the pinned revision, apply
`probe.patch` with `git apply --unidiff-zero`, copy `workload.c.txt` and `workload.Makefile.txt` to
`sw/apps/memprobe/memprobe.c` and `Makefile`, and run the `memprobe_d` entry
in the image after `make clean` in `tests/`. Use group mask `0x304` for
streams/chases or `0x020` for copy and `DDR_MODEL_LATENCY=80` or `160`.
`tools/summarize_l1d_lookahead.py <log> --out <summary>` checks the observer
log. The source patch changes simulation observers and the test registry;
no synthesizable RTL change is proposed.
