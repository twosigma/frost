# Memory residual audit

**Round 4 is blocked by model mechanisms and acceptance gates. The independent
memory-service acquisition is complete.** Current main was merged before the
analysis. Its optional separate write latency retains the previous default;
no new latency or throughput adjustment was adopted. U08 remains **-18.92%**
(139.7 versus 172.3 MB/s), and sequential read remains **-4.60%** (126.1 versus
132.2 MB/s). Three historical RTL comparisons and four regression budgets
remain failures. None is an approved exception.

The new [data set](../results/x3_copy_pair/README.md) supplies measured endpoint
constraints and rejects a scalar-latency recalibration of the current model.
The [round-three audit](memory_residuals_round3.md) preserves the scheduler
probes and conditional historical-service bound; its acquisition request is
superseded by the evidence below.

## Accepted measurements and boundaries

The capture uses RTL `816a109e98801dbb7272e49db90393d74bf5ffe4`, equal CPU/home
periods, and the MT40A1G16RC-062E configuration. Five independent executions
per kernel supply **160 nonperiodic windows** and **30 periodic windows**.
Accepted windows pass spread, overlap, refused-start, complete-handler duty
and ECC gates. The original file's 30 periodic windows lacked a complete-handler
bound and are excluded. Their replacements use program
`1e9dcafc03f551b114af126bd32395842e745cd4`, 2,048-byte copy bursts every
131,072 CPU cycles, and retain the complete-handler qualification.

The [manifest](../results/x3_copy_pair/manifest.json) records source, executable,
assembly, capture, configuration and ECC-log identities. The
[records](../results/x3_copy_pair/measurements.jsonl) retain every accepted raw
PAIR line and all 141 counters. The
[sample archive](../results/x3_copy_pair/refresh_samples.json) retains all five
512-bin histograms and all five ordered 4,096-delta prefixes.

The home, capture library and DRAM workload source hashes match the existing
[main simulation controls](../results/capture_simulation/README.md).
Counter 120 sums occupied fill slots; it does **not** directly measure DDR
latency. For the serial clean controls at L38, L80 and L160, its mean is
`L + 12`, with zero or one extra occupied-slot edge per entire window.
Those edges remain explicit. Counter 134 divided by counter 117 measures
sent writeback residence. The read-dirty simulation control is exactly
`L + 5` (87,040 slot cycles / 1,024 writes at L80).

Using only these counters gives the following calibration, without using
application cycle counts as fit targets:

| Quantity | Calibration observation | Boundary subtraction | Behavioral RTL parameter |
|---|---:|---:|---:|
| Read, clean random chase | 53.00984 fill-slot cycles/fill | 12 | 41.00984; nearest integer 41 |
| Write response, read-dirty window | 33.97302 sent-slot cycles/write | 5 | 28.97302; nearest integer 29 |

These parameters describe the behavioral **RTL endpoint**. They cannot simply
replace `DdrConfig` values while retaining the model's aggregate transport
allowances. They also describe a different target from the historical Linux
profile. The [reproducer](../tools/memory_service_calibration.py) retains the
calibration and input hashes in
[service_calibration.json](../results/x3_copy_pair/service_calibration.json).

## U08: measured service, unimplemented full-line stores

The new source uses gather/pair windows and GetMZero/GrantMZero to install a
fully overwritten 64-byte line without reading memory. The current model has
32-byte records and GetM acquisitions and does not implement that path.

Cold `write_clean` measures **one memory read for 8,192 written lines**:
0.000122 reads/line. Main simulation measures one read for 1,024 lines. The
model's drained transaction-count witness issues approximately one read per
line at endpoint latencies 0, 41 and 80. It uses the captured write addresses
at shift 3, warm fetches, and unrelated clean cache contents. Retirement and
final drain are recorded separately. This is a traffic-count witness, not an
end-to-end cycle comparison.

The permitted absolute difference is **0.02 memory reads per written line**.
A latency change cannot eliminate these GetM reads. No copy/write calibration
is accepted until the full-line store protocol, gather/pair admission and
twin installation are represented and validated against main. A kernel
multiplier or a smaller write latency would conceal the wrong transactions.

The captured dirty/clean cycle ratios are **1.0396 for copy**, **1.0219 for
write**, and **1.1661 for read**. Copy's second/first steady-half ratio is
1.0039; shifting the destination by one line changes the two half costs by
only 0.325% and 0.399%. These pair constraints are retained as holdouts;
they are not used to choose per-kernel delays.

Historical no-hint memcpy started at 94.1 versus 172.3 MB/s (-45.36%). Earlier
L1D hint/recall work improved it to 139.7 MB/s (-18.92%), still outside 10%.
Round 4 changes that residual by **zero points**. The new bare-metal target
cannot supply the translation contribution in the historical 148-cycle fit,
whose provenance includes 0.54 DTLB misses per hop. The historical regression
bound, [rerun after the merge](../results/x3_copy_pair/historical_service_bound.json),
remains conditional on treating 148 as literal service: at least
883.8 ns/hop versus a permitted 861.1 ns/hop. These new endpoint measurements
do not justify refitting that different target.

## U04: pause and periodic interaction are measured

Continuous DMA produces zero prefetch fills in all six windows. Counter 139
spans essentially the entire window; its ratio to the narrower cycle bracket
is 100.0037–100.0112%. The counter snapshot encloses additional boundary work;
the report preserves these values instead of clamping them to 100%.

Periodic DMA pauses admissions for **8.68–9.46%** of the cycle bracket. The
complete-handler upper bound is at most **0.219%** at the per-kernel median,
below both qualification limits. Slowdown relative to the matching no-DMA
window is:

| Kernel | Continuous DMA cycle increase | Periodic DMA cycle increase |
|---|---:|---:|
| Copy, first half | +23.31% | +0.90% |
| Copy, second half | +23.45% | +1.06% |
| Read, first half | +30.41% | +8.20% |
| Read, second half | +30.88% | +8.28% |
| Stride 16 B | +21.71% | +2.78% |
| Stride 32 B | +22.52% | +1.05% |

These combine prefetch suppression, DMA contention, cache effects and
interrupts; they do not isolate the pause's causal contribution. The second
read half's prefetch share rises from about 58.6% to 67.2% under periodic DMA
despite paused admissions. An average pause percentage cannot predict this.
The event model still needs offered/outstanding DMA requests, source arbitration,
read-G/write-U completion and the seven-idle-cycle pause rule. U04 is quantified
for these schedules; predictive implementation remains open. These schedules
do not establish the duty of an Ethernet workload.

## U07: mean service is insufficient for the tail

Row conflicts cost about **4.46 more cycles/hop** than row hits. The
constant-latency simulation contributes only about 0.0074 cycles of that
contrast. The generated configuration's `tRP + tRCD` is 38 memory clocks,
about **4.59 CPU cycles**, consistent with the observed size. Eight banks use
byte bits 6–8 for selection and bit 16 upward for rows. The one-bank group
costs about **1.02 more cycles/load** than seven banks, but about **0.68**
already exists without physical banks in the simulation. The entire
difference cannot be assigned to bank serialization.

The configured refresh interval is **1,256.84 CPU cycles** and duration
**56.44 CPU cycles** (`tREFI=10400`, `tRFC=467`, memory clocks). This replaces
the earlier nominal 550 ns estimate with the generated value of 350.25 ns.
Full measured histograms have mode 88, p99 of 136–139, and maximum 153–154
cycles. The fraction above mode + 20 cycles is **1.82–2.45%**, median **2.21%**.
All three constant-latency controls have zero such tail: a **-100% relative
tail residual**, failing the 20% tail budget. Random jitter chosen to produce
that rate would be a fit, not a refresh implementation. Ordered deltas are
not absolute timestamps and do not alone determine refresh phase or the
controller's postponement policy.

Linear interpolation of the L38/L80 controls at the counter-derived read
parameter gives diagnostic mean cycle errors of +0.10% (clean DRAM), +0.02%
(dirty DRAM), +5.86% (row hits), -0.81% (row conflicts), -2.55% (seven banks),
and -3.69% (one bank). These are **interpolated RTL controls**, not fresh
simulations or predictions from `FrostPipeline`; they also retain a common
read/write latency. Passing their broad mean tolerances does not validate
the measured tail, copy streams or periodic DMA.

Write-response means constrain acknowledgement residence but do not identify
read/write bus transitions, scheduling watermarks or hidden queue occupancy.
U07 moves from unmeasured to measured means, bank/row contrasts and refresh
constraints. A validated physical controller remains open.

## Historical RTL comparisons

The validation script was rerun after the merge with unchanged references
and parameters. Positive error means the model is slower. Every row retains
the absolute 5% tolerance.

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

The [R3 probes](memory_residuals_round3.md#new-simulation-evidence) still require
independent array arbiters, registered work/result/G/C/U selectors, completion
seats and pins, no-fill precedence, early primary forwarding, W/WA service,
late L1D victim selection and channel ownership. This round makes no claim
that the FIFO/minimum-delay scheduler implements those mechanisms.

## Every published residual

Calibration and the complete ten-case residual study were rerun after merging
main. Numerical predictions and every residual remain unchanged from R3;
source/configuration identities reflect the merged code. The regression
budget limits growth of absolute error to five percentage points from R1.

| Kernel | Measured | Current model | R1 error | R3 error | R4 error | R4 minus R3, points | Regression gate |
|---|---:|---:|---:|---:|---:|---:|---|
| Sequential 8-byte read | 132.2 | 126.1 | +21.03% | -4.60% | -4.60% | 0 | pass |
| Stride 16 B | 209.4 | 192.2 | +24.77% | -8.23% | -8.23% | 0 | pass |
| Stride 32 B | 327.5 | 266.4 | +36.10% | -18.64% | -18.64% | 0 | pass |
| Stride 64 B | 518.1 | 429.6 | +1.18% | -17.08% | -17.08% | 0 | FAIL |
| Stride 128 B | 1108.0 | 918.7 | -21.64% | -17.08% | -17.08% | 0 | pass |
| Sequential 8-byte write | 97.7 | 65.3 | +2.90% | -33.20% | -33.20% | 0 | FAIL |
| memcpy | 172.3 | 139.7 | -20.04% | -18.92% | -18.92% | 0 | pass |
| memset | 97.6 | 65.3 | +3.00% | -33.14% | -33.14% | 0 | FAIL |
| DRAM chase | 818.6 | 880.2 | +0.20% | +7.53% | +7.53% | 0 | FAIL |
| L2 chain | 181.9 | 184.5 | +1.21% | +1.44% | +1.44% | 0 | pass |

Throughput units are MB/s; chase units are ns/load. A regression pass does not
mean absolute agreement within 10%: U08 still fails that target. Sequential
read satisfies its tolerance. The other four failures remain explicit and
are not excused by passing software tests.

## Reproduction and remaining work

Use the model checkout at `737ae11c6` and run the commands in the
[capture README](../results/x3_copy_pair/README.md) inside the repository
image. The check record accompanies the evidence.
Accepted acquisition constrains service means and falsifies constant-latency
tails. The next model work is the full-line store path, complete home/controller
scheduling, coherent DMA and pause, then a physical controller checked against
the held-out row, bank, refresh and pair data. No additional acquisition is
claimed as a prerequisite for that implementation. The historical Linux
residual needs a separate translation/service explanation; new bare-metal
measurements do not authorize changing its fitted parameter.
