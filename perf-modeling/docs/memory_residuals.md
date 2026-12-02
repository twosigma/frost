# Memory residual audit

Shared home lookup occupancy has a substantial effect in the published
workload abstraction. The registered prefetch-room indication has a smaller,
schedule-sensitive effect once the prefetch agent runs on home clock edges.
Both have explicit, opt-in settings and regression checks; lookup occupancy
also has an RTL service capture. Neither closes the complete discrepancy.
DMA activity, request identity transport, DDR4 service and the missing memcpy
throughput remain unresolved;
the available evidence does **not** establish that they are insignificant.

The study does not search parameters or change either historical fit:
`l2_data_cycles=39` and `ddr.latency_cycles=148`. The configuration now states
the measured CPU/home ratio with `l2_clock_cycles=2`. L1D victim writebacks
now wait for grant installation, changing store and copy predictions even
without the optional home constraints. The comparison at the end records
both corrections; BRAM replay remains exact. Lookup occupancy and registered
room remain experiment inputs, not newly fitted defaults.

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

[`residual_study.json`](../results/vcu118_sync10i/residual_study.json) contains
all ten experiments, their configurations, every point's rate, cycles per
access, IPC, cache and prefetch counters, and SHA-256 input/source identities.
`tools/residual_study.py` verifies the lookup capture's revision against the
manifest and derives its CPU interval from the recorded clock ratio. It
rejects source changes during execution. It never calls the latency fitter.

Every error below is `100 * (prediction / measurement - 1)`. A positive
bandwidth error means too fast; a positive chase error means too slow.
Each mechanism is compared independently with the **corrected baseline**:
post-grant PutM, home period two, lookup interval one, and no room delay.
The final comparison separately shows the errors before these corrections.
Controls illustrate sensitivity, **not** measured attribution or proposed
corrections. Unchanged errors for unresolved mechanisms mean no justified
mechanism-specific change was applied, not zero physical effect.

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
The earlier description of one service engine serializing all work was wrong.

`l2_lookup_interval_cycles=10` shares admission among demand, prefetch and
incoming writeback lookups while retaining the old response latencies. It
reduces the 32-byte-stride overprediction by 14.44 percentage points. Stores
improve relative to the corrected baseline, while copy worsens. This is a
measurable contribution in the workload abstraction, not a complete
implementation of the home. Engine queues, retry lookups, claim hazards and
arbitration fairness remain abstract; the complete integration sources are
still needed to validate that boundary.

The L1D ordering matters here. At `699b7068`, `coherence_l1d.sv` selects a
modified victim's data during `GrantOp`, freezes it in `Freeze`, and lets
`coherence_put_endpoint` offer W while the replacement installs. GetS/GetM
has already been sent and answered. The previous inherited
`CacheLevel._begin_miss` instead offered PutM before the acquisition.
`CoherentL1d` now sends only the acquisition on a miss, then freezes the
victim after the grant lookup and data read. PutM retries independently
through replacement installation and holds its slot and original address
until acknowledgement. Tests exercise both GetS and GetM, acquisition and
PutM backpressure, a buffered grant, and a PutM that outlives installation.
Generic L2 victim handling retains its existing behavior.

Simply swapping the two offers at miss launch still sends PutM before the
grant, so it does not reproduce the freeze stage. Waiting for the grant
lengthens writeback-slot occupancy and changes store
look-ahead overlap. With the CPU-clock control and lookup plus room, the
corrected errors are -14.94% for sequential write and -47.63% for copy.
At the measured home cadence, they are -14.94% and -46.93%. The combined
store run has 4,074 L1D writeback-backpressure attempts where the earlier
run had none. These are attempts, not disjoint stall cycles.

Victim ways and writeback slots are still reserved at acquisition in this
abstraction. The RTL reserves endpoint 0's slot then, but nonzero endpoints
need a slot only for grant installation. This remaining scheduling limit,
and the pre-existing latency fit, prevent treating the new store residual
as an isolated measurement of lookup occupancy. No latency or capacity was
adjusted to recover the earlier store agreement.

| sync10i benchmark | Error before | Error after |
|---|---:|---:|
| Sequential read | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.09% |
| Stride 32 B | +41.16% | +26.72% |
| Stride 64 B | +1.18% | +1.15% |
| Stride 128 B | -21.64% | -7.66% |
| Sequential write | -19.17% | -14.94% |
| memcpy | -45.36% | -46.93% |
| memset | -19.10% | -14.87% |
| DRAM chase (historical fit) | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +2.36% |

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

| sync10i benchmark | Error before | Error after | Diagnostic control |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -53.23% |
| Stride 16 B | +19.34% | +19.34% | -41.50% |
| Stride 32 B | +41.16% | +41.16% | -21.62% |
| Stride 64 B | +1.18% | +1.18% | -15.92% |
| Stride 128 B | -21.64% | -21.64% | -21.64% |
| Sequential write | -19.17% | -19.17% | -34.16% |
| memcpy | -45.36% | -45.36% | -43.72% |
| memset | -19.10% | -19.10% | -34.11% |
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

| sync10i benchmark | Error before | Error after | Diagnostic control |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% | +19.34% |
| Stride 32 B | +41.16% | +41.16% | +41.16% |
| Stride 64 B | +1.18% | +1.18% | -4.98% |
| Stride 128 B | -21.64% | -21.64% | -21.64% |
| Sequential write | -19.17% | -19.17% | -14.34% |
| memcpy | -45.36% | -45.36% | -45.36% |
| memset | -19.10% | -19.10% | -14.26% |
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

The previous 24.31-point isolated stride-32 improvement was overstated: a
CPU-rate prefetch pump observed intermediate occupancy changes and generated
168 declined requests. At the home cadence the isolated change is only
**1.58 points** (+41.16% -> +39.58%), with zero declines. With lookup occupancy
already enabled it is **0.51 points** (+26.72% -> +26.21%). For stride 64,
lookup alone and lookup plus room now both make 21 prefetch fills and zero
declines; previously the latter made 1,311 fills and 704 declines. The error
changes by only +0.01 points between those corrected cases. Thus the old
large change was a clock-rate artifact, not evidence of hardware attribution.

The residual room effect is measurable in this abstraction but remains
phase-sensitive. Demand acceptance, fill completion and the full home FSM
are not all quantized, and the allocation rule above is still approximate.
A phase-resolved fill-live/room/request capture is required before assigning
the remaining change to the measured hardware gap.

| sync10i benchmark | Error before | Error after |
|---|---:|---:|
| Sequential read | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% |
| Stride 32 B | +41.16% | +39.58% |
| Stride 64 B | +1.18% | +1.18% |
| Stride 128 B | -21.64% | -21.64% |
| Sequential write | -19.17% | -19.17% |
| memcpy | -45.36% | -45.36% |
| memset | -19.10% | -19.10% |
| DRAM chase (historical fit) | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% |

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
bus direction changes. The earlier 105-cycle alternative improved one stride while overstating
stores before the ordering correction; it is not an independent controller
measurement and was not adopted or searched again.

No bank parameters were guessed. Recover the generated controller settings,
address mapping and physical access sequence; capture AXI AR/AW/W/R/B
acceptance/completion and, where available, command/refresh activity. Run
translation-controlled dependent chases, same-row and conflicting-row
streams, read-only, write-only and alternating read/write streams. A controller
extension requires checking all of those independently, with translation
cost outside the DRAM controller. The significance remains undetermined.

| sync10i benchmark | Error before | Error after |
|---|---:|---:|
| Sequential read | -1.93% | -1.93% |
| Stride 16 B | +19.34% | +19.34% |
| Stride 32 B | +41.16% | +41.16% |
| Stride 64 B | +1.18% | +1.18% |
| Stride 128 B | -21.64% | -21.64% |
| Sequential write | -19.17% | -19.17% |
| memcpy | -45.36% | -45.36% |
| memset | -19.10% | -19.10% |
| DRAM chase (historical fit) | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +0.07% |

## 6. memcpy without look-ahead hints

The model's copy body is four loads, four dependent stores, two pointer
increments and a branch. It counts 16 bytes per copied dword, matching the
published convention of read plus write traffic. The quoted libc result is
172.3 MB/s and the integer-copy result is 171.5 MB/s. Comparing with the latter
changes the corrected baseline error from -45.36% to about -45.10%, far too
little to explain it.
The 128 MiB copy and best 1.558 seconds also imply about 172.3 MB/s when both
directions are counted; a factor-of-two denominator correction is unsupported.

The table's after column applies both sourced home constraints; the copy
error worsens from the corrected baseline's -45.36% to -46.93%. Relative to
the earlier combined experiment's -51.02%, the ordering and clock corrections
recover 4.09 percentage points, leaving a large unexplained gap.
The diagnostic column restores hints and gives -11.78%, but contradicts the
prior hint evidence. A separate hit-path control gives -45.86%; that path is absent in the historical L1D and is not a repair.
Missing store overlap, execution order and source/destination placement
cannot be distinguished from the excerpts. None is asserted as the cause.

Recover the exact compiler flags, executable, linked libc and disassembly
of both libc copy and integer copy. Capture their timed instruction stream,
source/destination physical alignment, retired loads/stores, store-record
combining, L1D acquisitions, prefetches and home traffic. Check the byte
accounting and copy correctness, then compare identical bodies and windows.
Keep hints off while testing any proposed overlap correction.

| sync10i benchmark | Error before | Error after | Diagnostic control |
|---|---:|---:|---:|
| Sequential read | -1.93% | -1.93% | +18.41% |
| Stride 16 B | +19.34% | +19.09% | +30.18% |
| Stride 32 B | +41.16% | +26.21% | +41.16% |
| Stride 64 B | +1.18% | +1.16% | +1.18% |
| Stride 128 B | -21.64% | -7.66% | -21.64% |
| Sequential write | -19.17% | -14.94% | -19.17% |
| memcpy | -45.36% | -46.93% | -11.78% |
| memset | -19.10% | -14.87% | -19.10% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +0.07% | +2.04% | +0.07% |

## Combined constraints and the implementation corrections

The combined profile is an opt-in experiment with an unchanged latency fit.
It is not promoted as a new platform calibration. Neither fit point was
refitted: the L2 chain drifts to +2.04% under the combined constraints.
The table below compares the previous implementation with the corrected
one for all ten measurements. Baseline uses lookup interval one and no room
delay; combined uses ten and two. Both previous columns used CPU-rate
prefetching, and both corrected columns use home-rate prefetching.

| sync10i benchmark | Measurement | Baseline error before | Baseline error after | Combined error before | Combined error after |
|---|---:|---:|---:|---:|---:|
| Sequential read | 132.2 MB/s | -1.93% | -1.93% | -3.60% | -1.93% |
| Stride 16 B | 209.4 MB/s | +19.34% | +19.34% | +15.60% | +19.09% |
| Stride 32 B | 327.5 MB/s | +41.80% | +41.16% | +24.26% | +26.21% |
| Stride 64 B | 518.1 MB/s | +1.17% | +1.18% | -1.99% | +1.16% |
| Stride 128 B | 1108.0 MB/s | -21.64% | -21.64% | -7.66% | -7.66% |
| Sequential write | 97.7 MB/s | +6.42% | -19.17% | -10.89% | -14.94% |
| memcpy | 172.3 MB/s | -45.58% | -45.36% | -51.02% | -46.93% |
| memset | 97.6 MB/s | +6.51% | -19.10% | -10.81% | -14.87% |
| DRAM chase (historical fit) | 818.6 ns per load | +0.20% | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | 181.9 ns per load | +0.07% | +0.07% | +2.22% | +2.04% |

The `cpu_clock_control` and `cpu_clock_lookup_and_room_control` experiments
retain period one to separate the post-grant PutM correction from the clock
correction. The latter control gives these errors with lookup plus room:

| sync10i benchmark | Before corrections | Post-grant PutM, CPU clock | Post-grant PutM, home clock |
|---|---:|---:|---:|
| Sequential read | -3.60% | -3.60% | -1.93% |
| Stride 16 B | +15.60% | +15.60% | +19.09% |
| Stride 32 B | +24.26% | +24.26% | +26.21% |
| Stride 64 B | -1.99% | -1.99% | +1.16% |
| Stride 128 B | -7.66% | -7.66% | -7.66% |
| Sequential write | -10.89% | -14.94% | -14.94% |
| memcpy | -51.02% | -47.63% | -46.93% |
| memset | -10.81% | -14.87% | -14.87% |
| DRAM chase (historical fit) | +0.20% | +0.20% | +0.20% |
| L2 chain (historical fit) | +2.22% | +2.22% | +2.04% |

For the corrected combined profile, predicted read rates are 129.7, 249.4,
413.3, 524.1 and 1,023.2 MB/s for sequential, 16-, 32-, 64- and 128-byte
strides. Sequential write, copy and memset are 83.1, 91.4 and 83.1 MB/s.
The chase and L2 chain are 820.2 and 185.6 ns per load.

## Other calibration data and reproduction

The six mechanisms above concern the one published DDR data set. The BRAM
and L1D calibrations check preservation of the other calibrated paths; the
aggregate event packages cannot supply additional measured residuals for
DMA, identity transport, DDR service or copy execution.

| Other calibration data | Error before | Error after | Evidence |
|---|---:|---:|---|
| BRAM CoreMark, IPC vs RTL | +5.374273% | +5.374273% | Replay exactly 190,556 cycles and 226,801 instructions; every replay counter unchanged |
| L1D dependent chain span | 0.0% | 0.0% | 4,599 cycles |
| L1D two-chain span | 0.0% | 0.0% | 2,296 cycles |
| L1D four-chain span | 0.0% | 0.0% | 1,146 cycles |
| L1D random-load span | -17.7% | -17.7% | 1,090 vs 1,325 cycles; existing residual retained |
| Archived aggregate CoreMark comparison | +2.6% | +2.6% | Historical comparison retained; synthetic CoreMark cycles and IPC unchanged |
| Tomasulo and DDR MLP event packages | N/A | N/A | Event evidence has no comparable model IPC; no new accuracy claim |

The default self-test, CoreMark exploration and synthetic sweep were rerun.
The exploration ranking is unchanged. The sweep's baseline `faas_cold`
changes from 92,896 to 92,752 cycles and `memory_stress` from 20,455 to 20,454;
the other four baseline workloads are unchanged. The six configurations all
retain their ranking; these synthetic changes are not hardware calibration
errors. The sweep and its generated report contain the revised results.

[`preservation.json`](../results/coremark_bram_calibration/preservation.json)
records the same available instruction capture replayed before and after the
corrections. Its compressed digest is `fa56f9eca410ea8324fe830a913c820191a21bb89f3c5d6b0a7b7b7a893968a9`,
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
refused demand does not consume the lookup port. All 210 performance and
trace tests pass. No synthesizable RTL changed.
Complete attribution still requires the missing sync10i integration artifacts
and paired captures for DMA, identity transport, DDR service and copy execution.
None of these four is classified as insignificant.
