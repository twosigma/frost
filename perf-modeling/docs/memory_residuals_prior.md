# Previous memory residual audit

This is the audit retained from revision `2bd1abc15`, before the L1D read-slot
and registered-hint changes. Its current-baseline columns refer to that
revision. The [current audit](memory_residuals.md) records the new results
and the failed acceptance checks. The complete earlier experiment data is
preserved in [before.json](../results/l1d_lookahead/before.json).

Shared home lookup occupancy has a substantial effect in the published
workload abstraction. Registered prefetch room has a smaller, schedule-sensitive
effect when the prefetch agent runs on home clock edges. Both constraints
are optional and have regression checks; lookup occupancy also has an RTL
service capture. DMA activity, identity transport, DDR4 service and the
missing memcpy throughput remain unresolved. The evidence does not establish
that those four are insignificant.

No parameter was fitted: `l2_data_cycles=39` and `ddr.latency_cycles=148`
retain their upstream values. The configuration adds the measured CPU/home
ratio, `l2_clock_cycles=2`. The L1D now sends PutM during grant installation,
reserves acquisition writeback credit only for endpoint 0, and gates nonzero
grants on a free slot. A pending head store yields the controller until its
writeback credit returns. These corrections also affect predictions without
the optional home constraints. BRAM replay remains exact.

## Evidence and interpretation

The published platform evidence consists of **one** data set,
[`vcu118_sync10i`](../results/vcu118_sync10i/manifest.json): ten measurements,
raw result excerpts, clock ratios and a model configuration. Its upstream
revision is `699b7068e8e8f192463ea9727266e0248f4c5fff`, plus an integration series
whose complete revision is not identified by the manifest. The full logs,
benchmark sources, executables, linked libc and generated memory-controller
configuration are absent from this checkout. The three missing originals,
in the integration repository's `tools/bench/results/`, are:

- `20261108T090519Z_hpm_sync10i.txt`
- `20261108T090552Z_stride_sync10i.txt`
- `20261108T090143Z_sync10i_cpu200_soc100_drv0039.txt`

The model loop descriptions point to `tools/bench/hpm/stream.c` and
`tools/bench/membench.c` in that repository. Those files are also absent.
The excerpts are enough to reproduce the published residuals, but do not
identify event-by-event causes or establish run-to-run variability.

PR #170 introduced the coherent comparison. The no-hint change associated
with #588 is present as `5e0fcd339`, with refreshed results in `1669fed6a`
and integration merge #591. Its logged hint experiment is evidence against
restoring hints as a correction: 133 hints for 8,192 sequential sectors;
raising priority to issue about 8,000 changed sequential throughput by only
0.3% and harmed the 16/32-byte strides. The underlying full simulation trace
for that experiment is not checked in here.

[`residual_study.json`](../results/l1d_lookahead/before.json) contains
all ten experiments, their configurations, every point's rate, cycles per
access, IPC, cache and prefetch counters, and SHA-256 input/source identities.
`tools/residual_study.py` verifies the lookup capture's revision against the
manifest and derives its CPU interval from the recorded clock ratio. It
rejects source changes during execution. It never calls the latency fitter.

The before reference is a fresh execution of upstream main revision
`536266ca83d9ea41d33fe3a492138f7b98a36fc3`. Its model source SHA-256 is
`eb2894bf643d272596f3976dfd38192670f9f1a03e249cebdfe506927c658d3c`.
[`main_reference.json`](../results/vcu118_sync10i/main_reference.json) records
all ten results, counters, the original configuration and source identities.

Every error below is `100 * (prediction / measurement - 1)`. Positive
bandwidth error means too fast; positive chase error means too slow.
**Main** uses the upstream implementation and configuration. **Current baseline**
uses the corrected writeback lifecycle and home period two, with lookup
interval one and no room delay. **Lookup + room** uses interval ten and delay
two on that same implementation. The current-baseline columns isolate the
additional effect of each optional constraint from the lifecycle correction.
Controls illustrate sensitivity, not measured attribution or proposed fits.
For unresolved mechanisms, current-baseline changes relative to main come
from the implemented corrections; they do not quantify the missing mechanism.

## 1. Shared home lookup capacity

At `699b7068`, `hw/rtl/lib/cache/coherence_home.sv` has `RESULTS=8` and shared
tag arbitration. `coherence_home_array.sv` accepts in Idle or a consumed
Reply, with three Tags cycles, Select and Reply. Twelve independent requests
in the exported historical RTL produced eleven acceptance intervals of
exactly five home cycles; all twelve responses also took five cycles.
[`home_lookup.json`](../results/vcu118_sync10i/home_lookup.json) records the
edges, source hashes and container tool versions. The probe passes
`CACHE_BYTES=1024`, `ULTRA=1` and `TAG_READ_LATENCY=3` explicitly to the build
and records the same parameter dictionary. The probe excludes
same-set claims and update hazards, so this is the **minimum** occupancy.
At the manifest's CPU/home ratio of two, it gives ten CPU cycles per lookup.
Fills have `tag_valid[Client]=0`; their installation uses the update port.

`l2_lookup_interval_cycles=10` shares admission among demand, prefetch and
incoming writeback lookups while retaining the fitted response latencies.
Relative to the current baseline it reduces stride-32 overprediction by
14.44 percentage points and slows sequential write from 100.54 to 95.01 MB/s.
Engine queues, retry lookups, claim hazards and
arbitration fairness remain abstract; the complete integration sources are
needed to validate that boundary.

The L1D lifecycle must be represented as a whole. In `699b7068`,
`coherence_l1d.sv:2405-2411` reserves a writeback slot at Acquire only for
endpoint 0 (`wb_reserved_q`). Nonzero endpoints, including store look-ahead,
acquire without that reservation. `coherence_grant_select.i_other_credit(wb_free)`
gates their GrantOp selection; a modified victim takes its slot there.
GrantOp reads the victim and freezes PutM after the acquisition has been
answered. The put drains independently of installation and holds its original
address and slot through acknowledgement. Endpoint 0 releases unused credit
at installation and retains that credit if its PutM acknowledges earlier.
Shared-to-Modified upgrades follow the same endpoint-0 reservation rule.

`coherence_l1d.sv:869-871,2072-2074,2276-2279` also gates a pending head
miss on endpoint-0 credit. A missing or Shared head that finds both writeback
slots busy pays for the lookup, then returns to Idle without an Acquire
cycle. While `pending_miss_q` is set, it cannot repeat that lookup until
credit returns. The controller can select a younger store's look-ahead
acquisition in the meantime. The pending indication clears when the head
pops; `StoreRecord.pending_miss` follows that record's lifetime.

`CoherentL1d` follows these rules. Reserving every endpoint's slot early while
deferring PutM to installation would create starvation that the RTL does not
have. Tests verify that loads and store look-ahead acquire with both slots
occupied, wait at grant selection, and proceed when a slot becomes free.
They also cover clean grants, endpoint-0 upgrades, early acknowledgements,
and PutM backpressure through installation. Separate missing-line and
Shared-upgrade cases check that a blocked head occupies only its initial
lookup, yields to look-ahead at the next idle cycle, and acquires once credit
returns. Generic L2 victim handling is unchanged.

The current sequential-write baseline and combined profile each have
510 store look-ahead acquisitions, two prefetch-stream allocations and
zero L2 writeback-backpressure attempts. Adding lookup occupancy slows
stores. The store-stream regression checks both cases so a lookup constraint
cannot mask artificial acquisition starvation.

One remaining coupling is explicit: `CacheLevel._submit()` charges L2-hitting
PutM the same `l2_tag_cycles + l2_data_cycles + 1 = 46` CPU cycles as a read.
But `coherence_home.sv:1168-1219` sets `read_valid[Client]=0` for PutM and uses
PutLookup -> PutUpdate -> PutUpdateWait -> PutAck, without a data read.
The fitted 39-cycle read component is not an independent PutM acknowledgement
measurement. With the pending-head gate, the baseline and combined runs have
248 and 231 failed acquisition lookups, respectively. Each occupies four
controller cycles, then the head waits without occupying the controller or
repeating its lookup while both slots remain busy. Total controller occupancy
is 16,294 and 16,221 cycles, including successful operations. The coupled
PutM service still affects credit availability, but these counters alone do
not attribute its contribution to the hardware gap. No new acknowledgement
latency was fitted; an isolated PutM-hit acceptance-to-WA capture is needed
first.

Victim selection is also still early: `_allocate_miss` reserves the way and
clears its valid bit before Freeze records the old address in `_wb_lines`.
An intervening access to that dirty victim can therefore miss and reach its
older L2 copy; the RTL keeps the victim valid until GrantOp. The model tracks
addresses and dependencies, not data values, so this is a remaining reuse and
ordering abstraction, not evidence of data correctness. It is recorded in
`rtl_audit()` and requires a victim-reuse capture before broader claims.

| sync10i benchmark | Error on main | Current baseline | With lookup |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% | +19.09% |
| Stride 32 B | +41.80% | +41.16% | +26.72% |
| Stride 64 B | +1.17% | +1.18% | +1.15% |
| Stride 128 B | -21.64% | -21.64% | -7.66% |
| Sequential write | +6.42% | +2.90% | -2.75% |
| memcpy | -45.58% | -45.36% | -46.93% |
| memset | +6.51% | +3.00% | -2.67% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +2.36% |

## 2. Prefetch pause beside Ethernet DMA

`hw/rtl/lib/cache/coherence_prefetch_pause.sv` tracks accepted DMA until its
response and keeps a three-bit quiet counter at seven while DMA is offered
or outstanding. `coherence_prefetch_agent.sv` gates new endpoint admission
with `!i_pause`; already occupied identities continue their protocol. Both
are connected in `hw/rtl/cpu_top/frost_cluster_memory.sv` at the historical
revision. No DMA requests or pause-duration samples appear in the excerpts.
A zero-DMA execution has zero pause after reset, but the Linux measurements
do not establish that condition. A guessed pause duty cycle would be a fit.

No pause schedule was invented. The diagnostic column disables all home
prefetching. Its changes show this mechanism could matter, but disabling a
prefetcher is not equivalent to intermittent DMA and is not a numerical
bound: even memcpy improves slightly in this control. A paired capture must
record DMA offer/accept/response, pause and prefetch admission, with network
traffic quiescent and active while preserving the executable and memory map.

| sync10i benchmark | Error on main | Current baseline | Prefetch-off control |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -53.23% |
| Stride 16 B | +19.34% | +19.34% | -41.50% |
| Stride 32 B | +41.80% | +41.16% | -21.62% |
| Stride 64 B | +1.17% | +1.18% | -15.92% |
| Stride 128 B | -21.64% | -21.64% | -21.64% |
| Sequential write | +6.42% | +2.90% | -24.71% |
| memcpy | -45.58% | -45.36% | -43.72% |
| memset | +6.51% | +3.00% | -24.64% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +0.12% |

## 3. GrantAck/C/U identity lifetime and the clock crossing

`coherence_request_endpoint.sv` retains ownership through WaitG, Grant,
Done, SendC and WaitU; it frees on U. `coherence_home_endpoint.sv` moves from
WaitC to SendU after a legal completion when no cancellation remains.
`coherence_prefetch_agent.sv` returns its stream-table identity on U, not on
data fill. The model already separates this identity from the fill lifetime.

In the checked-in historical topology, the source-3 prefetch agent, its D/C
arbiters, and home share `frost_cluster_memory.i_clk`. There is no source-3
clock crossing there. Source-0 L1D transport is a separate issue. The external
integration series is needed before attributing extra prefetch lifetime to
a crossing. The current scalar `coherence_release_cycles=8` also affects L1D
endpoints, so doubling it is not an isolated prefetch experiment. The
control below uses 16 only as a diagnostic, leaves the historical default
unchanged, and does not claim to measure an actual crossing.

Capture D/G/C/U timestamps and identity reuse separately for source 0 and
source 3 on both sides of any transport boundary, including clock phase,
queue occupancy and backpressure. Separate those distributions from data
fill completion before introducing distinct transport parameters.

| sync10i benchmark | Error on main | Current baseline | Release-doubled control |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% | +19.34% |
| Stride 32 B | +41.80% | +41.16% | +41.16% |
| Stride 64 B | +1.17% | +1.18% | -4.98% |
| Stride 128 B | -21.64% | -21.64% | -21.64% |
| Sequential write | +6.42% | +2.90% | -1.22% |
| memcpy | -45.58% | -45.36% | -45.36% |
| memset | +6.51% | +3.00% | -1.13% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +0.07% |

## 4. Registered home room indication

At `699b7068`, `coherence_home.sv:785-803` registers
`$countones(~fill_live_q) > PREFETCH_RESERVE`. The stream table uses that
previous-cycle indication. The allocation decision, `prefetch_fill_q`, is
also registered, on Select -> Reply. No other allocation can occur between
those phases, so it protects the demand reserve, but it can conservatively
miss capacity freed on that edge. The generic cache's live allocation check
preserves the reserve without representing that extra conservative case.

`frost_cluster_memory.sv` clocks the prefetch agent on the 100 MHz home
clock; `o_accepted` registers its training event for one home cycle.
`l2_clock_cycles=2` now aligns training, request issue and identity release
to home edges, with registered training one home period after acceptance
and at most one observation per edge. Room observation samples occupancy on
those edges and publishes it after `l2_prefetch_room_delay_cycles=2` CPU
cycles. A dip wholly between home edges cannot create prefetch credit.
The end-to-end test uses the real stream prefetcher and holds lower fills;
it checks training, issue, reset, a between-edge dip and demand-reserve safety.

With home-rate prefetching, the isolated room effect on stride 32 is
1.58 points (+41.16% -> +39.58%); with lookup occupancy already enabled it is
0.51 points (+26.72% -> +26.21%). Stride 64 has
21 prefetch fills and 0 declines with lookup alone, and
21 fills and 0 declines with lookup plus room.

The CPU-clock cases below are controlled ablations of the same current
implementation. They deliberately use period one; they are not a hardware
calibration or a before revision. The lookup-plus-room control yields
1,311 fills and 704 declines on stride 64, showing why CPU-rate
room observations are unsuitable for this topology.

The remaining room effect is measurable in this abstraction but phase-sensitive.
Demand acceptance, fill completion and the full home FSM are not all quantized,
and the allocation rule above is still approximate. A phase-resolved
fill-live/room/request capture is required before attributing the remaining
change to the measured hardware gap.

| sync10i benchmark | Error on main | Current baseline | With registered room |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% | +19.34% |
| Stride 32 B | +41.80% | +41.16% | +39.58% |
| Stride 64 B | +1.17% | +1.18% | +1.18% |
| Stride 128 B | -21.64% | -21.64% | -21.64% |
| Sequential write | +6.42% | +2.90% | +2.90% |
| memcpy | -45.58% | -45.36% | -45.36% |
| memset | +6.51% | +3.00% | +3.00% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +0.07% |

## 5. DDR4 banks, refresh and read/write turnaround

`SingleChannelDdrController` in `frost_perf_model.py` schedules transactions
using fixed latency, optional jitter and ordering; it has no bank/row state,
refresh schedule or read/write command turnaround. The current
`fpga/build/vcu118_ddr_bd.tcl` identifies DDR4 IP and a component part, but it
is not the missing sync10i generated controller or its address map. Using
current settings to explain that earlier capture would mix configurations.

The fitted 148-cycle latency includes translation work: the chase excerpt
records 565,399 DTLB misses over 1,048,576 hops (about 0.539 per hop).
An aggregate rate cannot separate page walks, bank conflicts, refresh and
bus direction changes. A different constant could absorb a different share of those costs, but
would not independently identify the controller. No alternative was fitted.

No bank parameters were guessed. Recover the generated controller settings,
address mapping and physical access sequence; capture AXI AR/AW/W/R/B
acceptance/completion and, where available, command/refresh activity. Run
translation-controlled dependent chases, same-row and conflicting-row
streams, read-only, write-only and alternating read/write streams. A controller
extension requires checking all of those independently, with translation
cost outside the DRAM controller. The significance remains undetermined.

| sync10i benchmark | Error on main | Current baseline; no DDR extension |
|---|---:|---:|
| Sequential read | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% |
| Stride 32 B | +41.80% | +41.16% |
| Stride 64 B | +1.17% | +1.18% |
| Stride 128 B | -21.64% | -21.64% |
| Sequential write | +6.42% | +2.90% |
| memcpy | -45.58% | -45.36% |
| memset | +6.51% | +3.00% |
| DRAM chase (historical fit) | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% |

## 6. memcpy without look-ahead hints

The model's copy body is four loads, four dependent stores, two pointer
increments and a branch. It counts 16 bytes per copied dword, matching the
published convention of read plus write traffic. The quoted libc result is
172.3 MB/s and the integer-copy result is 171.5 MB/s. Using the latter changes
the current baseline error from -45.36% to
-45.10%, far too little to explain it. The 128 MiB copy and best 1.558 seconds
also imply about 172.3 MB/s when both directions are counted; a factor-of-two
denominator correction is unsupported.

The baseline error changes from main's -45.58% to -45.36% with
the lifecycle and clock corrections. Lookup plus room gives -46.93%,
leaving a large unexplained gap. The hint-enabled diagnostic gives
-15.09% but contradicts the prior hint evidence. A separate
hit-path control gives -45.86%; that path is absent in the historical
L1D and is not a repair. Missing store overlap, execution order and physical
source/destination placement cannot be distinguished from the excerpts.
None is asserted as the cause.

Recover the exact compiler flags, executable, linked libc and disassembly
of both libc copy and integer copy. Capture their timed instruction stream,
source/destination physical alignment, retired loads/stores, store-record
combining, L1D acquisitions, prefetches and home traffic. Check the byte
accounting and copy correctness, then compare identical bodies and windows.
Keep hints off while testing any proposed overlap correction.

| sync10i benchmark | Error on main | Current baseline | Lookup + room | Hints-enabled control |
|---|---:|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -1.93% | +18.41% |
| Stride 16 B | +19.34% | +19.34% | +19.09% | +30.18% |
| Stride 32 B | +41.80% | +41.16% | +26.21% | +41.16% |
| Stride 64 B | +1.17% | +1.18% | +1.16% | +1.18% |
| Stride 128 B | -21.64% | -21.64% | -7.66% | -21.64% |
| Sequential write | +6.42% | +2.90% | -2.75% | +2.90% |
| memcpy | -45.58% | -45.36% | -46.93% | -15.09% |
| memset | +6.51% | +3.00% | -2.67% | +3.00% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +2.04% | +0.07% |

## Comparison with main and controlled clock ablations

The combined profile remains an opt-in experiment with unchanged fitted
latencies. It is not promoted as a new platform calibration. All before
figures below come from the main reference, and all after figures from the
current implementation.

| sync10i benchmark | Measurement | Prediction on main | Current baseline prediction | Lookup + room prediction | Error on main | Baseline error after | Combined error after |
|---|---:|---:|---:|---:|---:|---:|---:|
| Sequential read | 132.2 MB/s | 129.7 | 129.7 | 129.7 | -1.93% | -1.93% | -1.93% |
| Stride 16 B | 209.4 MB/s | 249.9 | 249.9 | 249.4 | +19.34% | +19.34% | +19.09% |
| Stride 32 B | 327.5 MB/s | 464.4 | 462.3 | 413.3 | +41.80% | +41.16% | +26.21% |
| Stride 64 B | 518.1 MB/s | 524.2 | 524.2 | 524.1 | +1.17% | +1.18% | +1.16% |
| Stride 128 B | 1108.0 MB/s | 868.2 | 868.2 | 1023.2 | -21.64% | -21.64% | -7.66% |
| Sequential write | 97.7 MB/s | 104.0 | 100.5 | 95.0 | +6.42% | +2.90% | -2.75% |
| memcpy | 172.3 MB/s | 93.8 | 94.1 | 91.4 | -45.58% | -45.36% | -46.93% |
| memset | 97.6 MB/s | 104.0 | 100.5 | 95.0 | +6.51% | +3.00% | -2.67% |
| DRAM chase (historical fit) | 818.6 ns per load | 820.2 | 820.2 | 820.2 | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | 181.9 ns per load | 182.0 | 182.0 | 185.6 | +0.07% | +0.07% | +2.04% |

The following ablations change only `l2_clock_cycles` on the current
implementation. The first pair has no optional lookup or room constraint;
the second pair has lookup ten and room two. The CPU-clock variants are
diagnostics on the current implementation.

| sync10i benchmark | CPU clock control | Home clock baseline | CPU clock, lookup + room | Home clock, lookup + room |
|---|---:|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -3.60% | -1.93% |
| Stride 16 B | +19.34% | +19.34% | +15.60% | +19.09% |
| Stride 32 B | +41.80% | +41.16% | +24.26% | +26.21% |
| Stride 64 B | +1.17% | +1.18% | -1.99% | +1.16% |
| Stride 128 B | -21.64% | -21.64% | -7.66% | -7.66% |
| Sequential write | +2.94% | +2.90% | -3.02% | -2.75% |
| memcpy | -45.28% | -45.36% | -47.63% | -46.93% |
| memset | +3.03% | +3.00% | -2.94% | -2.67% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% | +2.22% | +2.04% |

## Other calibration data and reproduction

The six mechanisms above concern the one published DDR data set. The BRAM
and L1D calibrations check preservation of the other calibrated paths; the
aggregate event packages cannot supply additional measured residuals for
DMA, identity transport, DDR service or copy execution.

| Other calibration data | Error on main | Error after | Evidence |
|---|---:|---:|---|
| BRAM CoreMark, IPC vs RTL | +5.374273% | +5.374273% | Replay exactly 190,556 cycles and 226,801 instructions; every replay counter unchanged |
| L1D dependent chain span | 0.0% | 0.0% | 4,599 cycles |
| L1D two-chain span | 0.0% | 0.0% | 2,296 cycles |
| L1D four-chain span | 0.0% | 0.0% | 1,146 cycles |
| L1D random-load span | -17.7% | -17.7% | 1,090 vs 1,325 cycles; existing residual retained |
| Archived aggregate CoreMark comparison | +4.22% | +4.22% | The [stored comparison](../results/coremark/calibration.json) pairs 1.0199 synthetic IPC with 0.9786 RTL IPC for unequal work |
| Tomasulo and DDR MLP event packages | N/A | N/A | Event evidence has no comparable model IPC; no new accuracy claim |

The default self-test, CoreMark exploration and synthetic sweep were rerun.
The sweep's baseline cycle changes relative to main are `faas_cold`
92,896 -> 92,752 and `memory_stress` 20,455 -> 20,454.
The other baseline workloads are unchanged. The exploration and sweep rankings
are unchanged. These synthetic changes are not hardware calibration errors;
the sweep and generated report contain all refreshed results.

[`preservation.json`](../results/coremark_bram_calibration/preservation.json)
records fresh replays of the same available instruction capture with the
main source and current source. Its `before_source_sha256` matches the main
reference above, and all replay counters agree exactly. Its compressed digest
is `fa56f9eca410ea8324fe830a913c820191a21bb89f3c5d6b0a7b7b7a893968a9`,
from revision `d6e36f40d967ad03926a4312dd9bc5b06ee244a0`; it has the baseline's
`sw.bin` digest, 200,797 RTL cycles and 226,801 retired instructions. Its ELF
digest differs (`7b326d0c...` versus the baseline's `0057d9d3...`); both input
identities remain recorded separately. The original baseline stream with
digest `bb0ee652...` was not found locally. Its recorded identity and figures
were preserved; only the checked implementation hash changes after the exact
before/after replay. This is an available recapture, not a claim that the
missing compressed file was recovered.

Reproduction uses the container commands in README section 13. The lookup
probe exports the selected revision and cleans only its own build directory;
it reproduces the stored capture byte for byte and leaves `tests/sim_build`
intact. The residual study runs all ten points for each of ten experiments.
The performance tests repeat stride-32 calibration, verify source hashes,
reject incompatible clock ratios and lookup captures, and verify that a
refused demand does not consume the lookup port. Store-stream regression
checks preserve look-ahead under writeback pressure. All 220 performance
and trace tests pass with these fixtures. No synthesizable RTL changed.
Complete attribution still requires the missing sync10i integration artifacts
and paired captures for DMA, identity transport, DDR service and copy execution.
None of these four is classified as insignificant.

To reproduce the before comparison, export `main_reference.json`'s
`reference_revision` to a separate directory and run that revision's
`tools/board_calibration.py` with its original `results/vcu118_sync10i`
configuration in the FROST image. Its `run_kernel` function supplies the
unrounded rates and counters retained in `main_reference.json`. Replay the
same BRAM instruction capture with each source and the original baseline;
compare simulated results after excluding host execution-rate fields and
the added configuration fields. The source digests identify both inputs.
