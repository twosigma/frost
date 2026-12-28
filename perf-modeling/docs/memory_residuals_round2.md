# Memory residual audit: round 2 archive

**Round 2 remains blocked: 3 of ten RTL comparisons fail the unchanged
5% cycle target.** The published sequential-read residual is back within 5%
at -4.60% (126.1 versus 132.2 MB/s), down from +21.03%.
U08 is -18.92% (139.7 versus 172.3 MB/s), compared with
-20.04% in round one and -45.36% before the hint change. This is progress on
mechanism coverage, not an accepted explanation of the copy discrepancy.
Several other published predictions regress beyond the allowed budget.

No fitter was run. The published configuration still uses
`l2_data_cycles=39` and `ddr.latency_cycles=148`; the simulation mirror still
uses `l2_data_cycles=29` and DDR latency plus 24 cycles. Changing the home
stages changes the meaning of that aggregate path allowance. The evidence
below exposes this problem; it is not resolved by choosing new constants.

## What changed and what the probes establish

The reference remains `699b7068e8e8f192463ea9727266e0248f4c5fff`.
Two fresh simulations in the pinned `frost` image add L1D and home observers:
the read/write/chase group at DDR 80, and copy at DDR 160. Both use the
archived scalar workload, reduced 16 KiB L1D / 256 KiB L2 capacities and
one CPU cycle per home cycle. The
[capture manifest](../results/l1d_lookahead_r2/captures.json) records executable,
source, image and compressed-log identities. The
[stream observer](../results/l1d_lookahead_r2/probe-stream.patch) and
[copy observer](../results/l1d_lookahead_r2/probe-copy.patch) apply to the pinned
revision and do not alter functional RTL. The original ten reference windows
remain unchanged in [rtl.json](../results/l1d_lookahead/rtl.json).

The L1D rule now includes replacement-probe service:

1. An offered ProbeRead wins local selection unless the preceding accepted
   reply credited one local turn. Ownership excludes local controller work
   through R acceptance. Clean or absent probes use tags only; Modified
   probes read data and downgrade the resident sector to Shared.
2. R credits a ready grant, head store, younger store look-ahead, or a ready
   read when the two-bit consecutive-probe count was three. Thus a pending
   read can get a turn after the fourth consecutive probe. Endpoint zero
   still outranks the separate read turn credited by a demand installation.
3. Any offered P cancels a hint at LookupWait or Acquire, even if its address
   differs. Other ownership conflicts use the previous edge's
   `lookup_conflict_q`. A store arriving on Acquire itself therefore orders
   after that sampled check. A read credited ahead of a waiting grant may
   look up a hit or attach to an endpoint, but cannot start a new acquisition.
4. Read slots use the lowest free old slot vector; a responding slot is
   reusable on the following edge. The independent hit port also refuses
   active probe service. Victims remain visible to probes until installation.

The home now distinguishes D acceptance from tag service. Accepted hart
requests, including hits and retries that have not yet reached their first
lookup, train the prefetch table once. Every matching successor entry advances;
a simultaneous request load and observation use the same old table image.
Request identities remain owned beyond the decision through modeled minimum
result/G/C/U stages. A live demand can mark a queued prefetch no-fill before
its modeled dispatch boundary. A prefetch still completes after one decision even when declined;
its later hits can train further predictions. There is no kernel-name policy.

Every valid victim reserves a writeback slot, including a clean victim.
The replacement memory read overlaps two unconditional 32-byte ProbeRead
transactions and the home row read. Clean ownership ends at Detach only after
both replies and the row data are available. Dirty ownership continues until
the memory write response. Parked demand readers wake for another tag/data
service instead of all receiving the primary's forward immediately.

Five home cycles between tag decisions and one home cycle of sampled room
are now defaults. At a 2:1 CPU/home ratio these are ten and two CPU cycles.
Explicit lookup/room overrides remain diagnostic controls; the corresponding
three historical study cases now equal the baseline.

The [recall summaries](../results/l1d_lookahead_r2/recall_L80_stream.json) and
[copy summary](../results/l1d_lookahead_r2/recall_L160_copy.json) retain edge-span
distributions and invariant counts. They check reply sectors, both replies
and row readiness before Detach, local-turn credit, and fill/way/victim
reserves at prefetch admission. The copy observer additionally checks accepted
local selection under probe exclusion and both hint decision stages. The
stream observer's original `TOTAL` field counted a combinational candidate;
it is deliberately excluded from acceptance. Hint-path checks are retained
separately in the [stream](../results/l1d_lookahead_r2/l1d_L80_stream.json) and
[copy](../results/l1d_lookahead_r2/l1d_L160_copy.json) summaries.

| Observation | Read/write/chases, DDR 80 | Copy, DDR 160 |
|---|---:|---:|
| Accepted replacement probes | 113,204 | 73,736 |
| Clean / dirty Detach events | 40,218 / 16,384 | 22,532 / 14,336 |
| Checked victim-slot releases | 56,602 | 36,868 |
| Accepted local turns after R | 44,784 | 20,870 |
| Checked idle edges under probe ownership | Not instrumented | 147,472 |
| Offered-P vetoes at hint LookupWait / Acquire | Not instrumented | 2,803 / 44 |
| Observer invariant violations | 0 | 0 |

The W records independently check ownership throughout each recall. A clean
slot's cleared valid bit appears one edge after Detach; a dirty slot's cleared
bit appears one edge after its memory response. All 93,470 releases satisfy
those rules. Neither run observes an absorbed reply. Frozen-Put absorption is therefore
a known model omission, not an established cause of these errors. The
prefetch identity analysis excludes duplicate table requests dropped by the
agent; those requests have neither a D transaction nor a U return.

A clean or absent probe's capture-to-R span is **three edge differences**;
a Modified reply without absorption takes six. Round one's four-cycle
median used an inclusive count; it did not measure an extra stage. The new
summarizer consistently uses edge differences. Offered-probe waiting,
local turns, row arbitration and home phases are additional service, so
these figures are not fixed per-victim penalties.

## All ten comparisons

[model_validation.json](../results/l1d_lookahead_r2/model_validation.json)
contains complete configurations, counters, source identities and unchanged
reference identities. Positive cycle error means the model is slower.
Streams use cycles per 64-byte line (copy per source line); chases use cycles
per hop. Every row must have absolute error at most 5%.

| DDR latency | Kernel | RTL cycles/unit | Model cycles/unit | Cycle error | Gate |
|---:|---|---:|---:|---:|---|
| 80 | copy_steady_h2 | 140.10 | 165.87 | +18.39% | FAIL |
| 80 | read_steady_h2 | 88.52 | 102.33 | +15.60% | FAIL |
| 80 | write_steady_h2 | 116.89 | 121.48 | +3.92% | pass |
| 80 | chase_l2 | 53.21 | 53.66 | +0.85% | pass |
| 80 | chase_dram | 133.04 | 139.48 | +4.84% | pass |
| 160 | copy_steady_h2 | 204.81 | 229.11 | +11.87% | FAIL |
| 160 | read_steady_h2 | 85.39 | 84.83 | -0.65% | pass |
| 160 | write_steady_h2 | 187.01 | 192.32 | +2.84% | pass |
| 160 | chase_l2 | 53.46 | 53.89 | +0.82% | pass |
| 160 | chase_dram | 212.81 | 219.01 | +2.91% | pass |

These are scalar micro-op mirrors, not instruction replays. The sequential
read body now follows the archived disassembly's interleaved last four loads
and accumulation/pointer order; the previous mirror grouped all loads first.
No instruction count, latency or scale was fitted to a measured result.
The fresh DDR-80 grouped read is 702,388 cycles versus the original reference's
725,120; retaining the original reference avoids selecting the more convenient
window. This small grouping effect does not explain the remaining error.

The DDR-160 read prefetch fill share is
96.9%, compared with the earlier RTL observation near 97%. At DDR 80 it
reaches 37.5%, versus about 86% in the original capture. Copy
also retains too many L1D hint acquisitions. Matching one read stream does
not validate the recovery schedule for all streams.

The failed rows have not been declared unavoidable. The present abstraction
cannot give a justified correction for them with its existing scalar latency
allowances. Remaining structural differences include:

- The home has result engines, completion seats and way pins, registered
  round-robin selectors, independent tag/read/update ports and shared G/C/U
  channels. The model uses a FIFO decision queue and minimum uncontended
  spans. A parked request's return and a prefetch identity's release can
  therefore change order, affecting recovery after a decline. The copy probe
  measures minimum decision-to-U spans of ten edges for absent prefetches
  and eleven for resident hits, with longer spans under contention; the model
  now uses those minima but does not reproduce all observed queuing.
  It also marks prefetch dispatch at lookup-queue entry; the RTL marks work
  selection earlier, so late-demand no-fill precedence remains approximate.
- The model still starts an ordinary acquisition before representing every
  L1D Acquire and D-transport edge, chooses L1D victims early, and omits
  frozen-Put absorption. Reserved ways exclude ordinary hits sooner than
  the RTL. The minimum stage counts are not a complete channel model.
- The observed minimum home-memory request/response span is DDR latency plus
  four edges for reads and plus five for writes (occasional extra edges reflect
  response serialization). The mirror's single latency-plus-24
  allowance includes other omitted path work and applies to both directions.
  With explicit D-to-decision stages, this no longer provides the previous
  dependent-miss budget. Nine demand-admission stages replace three tag
  cycles at 1:1: six extra cycles explain the chase drift. At 2:1 that adds
  twelve CPU cycles per ordinary miss. PutM also retains a read-side response
  abstraction, unlike the RTL's acknowledgement path.

Changing a hold, release delay, read/write offset or prefetch distance to
make these rows pass would be fitting. Further work must separate the
observed channel boundaries and implement the missing arbitration/ownership,
then repeat the complete matrix. No error is assigned wholly to memory
service, and no row receives a relaxed tolerance.

## Every published residual

Round-one inputs are preserved in [before.json](../results/l1d_lookahead_r2/before.json)
and its [archived audit](memory_residuals_round1.md). The calibration and
residual study for the figures below are under
`perf-modeling/results/vcu118_sync10i/` at `4da7ca95d`. The files at the same
paths in later checkouts describe the restored default configuration.
Errors are `100 * (prediction / measurement - 1)`.
Rates use MB/s; the last two rows use ns/load. The last column measures the
change in absolute disagreement, so positive means worse agreement.

| Kernel | Measured | R1 model | R2 model | R1 error | R2 error | Absolute-error change, points |
|---|---:|---:|---:|---:|---:|---:|
| Sequential 8-byte read | 132.2 | 160.0 | 126.1 | +21.03% | -4.60% | -16.43 |
| Stride 16 B | 209.4 | 261.3 | 192.2 | +24.77% | -8.23% | -16.55 |
| Stride 32 B | 327.5 | 445.7 | 266.4 | +36.10% | -18.64% | -17.46 |
| Stride 64 B | 518.1 | 524.2 | 429.6 | +1.18% | -17.08% | +15.91 |
| Stride 128 B | 1108.0 | 868.2 | 918.7 | -21.64% | -17.08% | -4.56 |
| Sequential 8-byte write | 97.7 | 100.5 | 65.3 | +2.90% | -33.20% | +30.29 |
| memcpy | 172.3 | 137.8 | 139.7 | -20.04% | -18.92% | -1.11 |
| memset | 97.6 | 100.5 | 65.3 | +3.00% | -33.14% | +30.14 |
| DRAM chase | 818.6 | 820.2 | 880.2 | +0.20% | +7.53% | +7.33 |
| L2 chain | 181.9 | 184.1 | 184.5 | +1.21% | +1.44% | +0.23 |

Sequential read is within 5%, and hence within the study's 10% broad
comparison tolerance. Stride-64, sequential write, memset and DRAM chase
worsen by more than five absolute percentage points. Their regressions are
explicit **acceptance failures**, not approved exceptions: the required
combination of matching RTL validation and a measured memory parameter is
absent. Stride-64 reflects adopting the actual shared lookup interval;
write/memset add dirty recall service and keep the historical equal read/write
latency; DRAM chase gains the explicit admission stages described above.
Those mechanisms explain what changed in the model, but do not establish
why the measured platform differs. U08 remains well outside its 10% target.

All ten study cases retain all ten kernels in the JSON. Selected residuals
are shown here to expose sensitivity without selecting a better-looking
configuration as the new default.

| Case | Read | Write | memcpy | DRAM chase |
|---|---:|---:|---:|---:|
| baseline | -4.60% | -33.20% | -18.92% | +7.53% |
| cpu_clock_control | +8.70% | -5.66% | -29.63% | +2.03% |
| cpu_clock_lookup_and_room_control | +3.29% | -12.51% | -24.89% | +2.03% |
| hints_disabled_control | -37.67% | -33.20% | -49.15% | +7.53% |
| hit_path_control | +14.84% | -33.20% | -18.00% | +7.53% |
| lookup_and_room | -4.60% | -33.20% | -18.92% | +7.53% |
| lookup_service | -4.60% | -33.20% | -18.92% | +7.53% |
| prefetch_disabled_control | -44.98% | -33.16% | -24.57% | +7.53% |
| registered_room | -4.60% | -33.20% | -18.92% | +7.53% |
| release_doubled_control | -3.57% | -14.18% | -21.71% | +7.53% |

## What remains open

The model-side half of U08 is still blocked on the failed equal-service
rows and the remaining home/controller scheduling differences. Probe
exclusion, reply-driven clean-victim ownership and registered training are
now represented and directly observed; their throughput consequences have
not passed the full acceptance matrix.

The memory-side half still requires the planned capture: separate read and
write response distributions, victim occupancy, physical source/destination
layout, the compiled copy loop and translation activity. The original
148-cycle fit includes approximately 0.54 DTLB misses per chase hop and
cannot identify streaming or write-response service. No new hardware
measurement was taken. Current RTL also has full-line stores and a newer
hint path that must be represented before comparing current copy/write
results. Missing capture evidence does not excuse the failed simulation gates.

## Regression checks and reproduction

The binary-bound BRAM comparator gives **+5.374273%** replay IPC error against
the RTL run for the same instructions, within the 10% tolerance.
It reproduces the preceding replay's cycle and retirement totals.
[bram_calibration.json](../results/l1d_lookahead_r2/bram_calibration.json)
records that rerun. The one-, two- and four-chain L1D spans remain exactly
4,599, 2,296 and 1,146 cycles in the
[load comparison](../results/l1d_lookahead_r2/hit_path_comparison.json).
The perf-model tests cover the new reply ownership, register edges, local
turn, clean/dirty Detach, table advance/load collision and admission rules.
Stored exploration/sweep outputs are regenerated rather than hand-edited.

Use the model checkout at `4da7ca95d` and run the commands from its root
inside the repository image.

```bash
mkdir -p tests/calibration
results_dir=$(mktemp -d tests/calibration/l1d-recalls.XXXXXX)
python3 perf-modeling/tools/lookahead_validation.py --out "$results_dir/lookahead.json"
python3 perf-modeling/tools/board_calibration.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/calibration.json"
python3 perf-modeling/tools/residual_study.py \
  --data-set perf-modeling/results/vcu118_sync10i --out "$results_dir/residuals.json"
python3 -m pytest tests/test_perf*.py tests/test_instruction_trace.py \
  tests/test_calibration_trace.py -q -p no:cacheprovider
pre-commit run --all-files
```

The RTL comparator intentionally exits 1 while any row fails 5%. For probes,
use an isolated checkout at the pinned revision and apply the corresponding
observer patch with `git apply --unidiff-zero`. Copy the archived
[`workload.c.txt`](../results/l1d_lookahead/workload.c.txt) and
[`workload.Makefile.txt`](../results/l1d_lookahead/workload.Makefile.txt) into
`sw/apps/memprobe/memprobe.c` and `sw/apps/memprobe/Makefile`. The patch includes
the test registration, reduced cache capacities and kernel mask. Set
`DDR_MODEL_LATENCY`, then run `make clean` in `tests/` before `memprobe_d`
inside the image. Summarize its files with `tools/summarize_recall.py` and
`tools/summarize_l1d_lookahead.py`; only the copy observer supports
`--accepted-selection-check`. These observers report facts and do not feed
back fitted delays into the model.
