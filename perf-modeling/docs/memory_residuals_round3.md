# Memory residual audit

**Round 3 is blocked at the calibration boundary. No performance-model or
latency parameter changed in this round.** U08 remains -18.92% (139.7 versus
172.3 MB/s); sequential read remains -4.60% (126.1 versus 132.2 MB/s).
Three of ten equal-service RTL comparisons still fail 5%, and stride-64,
write, memset and DRAM chase still exceed their regression budgets.
The home/controller implementation is not complete and is not accepted.

The new probes establish additional missing scheduler stages. Even a
conservative lower bound using those stages and the published literal
148-cycle DDR service exceeds the DRAM chase's permitted regression.
Under the instruction to stop when a kernel requires fitting, this round
records the conflict instead of choosing a new delay. It does not claim
that the hardware result is impossible, or that all three failed RTL rows
are irreducible. Their scheduling errors remain actionable.

## New simulation evidence

Two fresh captures use `699b7068e8e8f192463ea9727266e0248f4c5fff` in the
pinned image, with `make clean` before each cocotb run. The read/write/chase
group uses DDR 80 and copy uses DDR 160. Both retain the step-one scalar
workload, 16 KiB L1D, 256 KiB L2, and equal CPU/home periods.
The [manifest](../results/l1d_lookahead_r3/captures.json) records the image,
source, executable and compressed-log hashes. The
[stream](../results/l1d_lookahead_r3/probe-stream.patch) and
[copy](../results/l1d_lookahead_r3/probe-copy.patch) patches add observers;
functional RTL is unchanged. The complete original reference matrix in
[rtl.json](../results/l1d_lookahead/rtl.json) is retained.

The [stream summary](../results/l1d_lookahead_r3/schedule_L80_stream.json)
and [copy summary](../results/l1d_lookahead_r3/schedule_L160_copy.json)
check source-derived stage bounds, transaction identity ownership and
nonvacuous counterexamples. Counts cover initialization and measured loops;
spans are edge differences. They are observations, not fitted parameters.

| Rule | Source at the pinned revision | Observed minimum, home edges unless stated |
|---|---|---:|
| D admission, registered work selection, tag arbitration and reply | `coherence_home_completions.sv`, `coherence_home_array.sv` | D to first demand decision: 9 |
| Prefetch group has another registered selection | `coherence_home_completions.sv` | D to first prefetch decision: 10 |
| Fill request uses the registered memory selector | `coherence_home.sv` | Fill decision to memory request: 2 |
| Primary forward can precede the array update | `coherence_home.sv`, `coherence_home_completions.sv` | Memory response to forward: 1; forward to G: 2 |
| Independent tag, row and update ports | `coherence_home_array.sv` | Request to response: 5, 7 and 3 |
| PutM uses W, a two-entry put path and WA | `coherence_home.sv` | W to WA: 14 |
| Read miss passes through Lookup, LookupWait and Acquire | `coherence_l1d.sv` | Idle selection to Acquire: 4 CPU edges |
| Acquire traverses endpoint and D selectors | `coherence_request_endpoint.sv`, `coherence_d_arbiter.sv` | Acquire to D: 3 CPU edges |
| Grant selects the L1D victim again | `coherence_l1d.sv` | Captured grant lookups choose a different way from the acquisition lookup |

The summaries check that granted GetS/GetM completions retain their way
pins through U. They record same-sector predecessors, but none occur in
either capture: their predecessor-order checks are vacuous and supply no
validation of that rule. Neither capture exercises DMA handoff.
Tag/read/update latencies are fixed in these captures, while arbitration
spans vary. The dispatch
masks are sampled after work selection, so they do **not** validate every
round-robin choice. A complete selector implementation would need that
additional observation before being claimed as verified.

| Checked observation | Read/write/chases, DDR 80 | Copy, DDR 160 |
|---|---:|---:|
| Completed D/G/C/U identities | 226,786 | 158,117 |
| Tag / row / update responses | 277,638 / 151,176 / 149,569 | 196,838 / 87,308 / 110,464 |
| W/WA pairs | 32,269 | 32,632 |
| Primary G before update / forwarded primary G | 25,851 / 25,852 | 31,484 / 31,484 |
| Changed victim way / paired grant lookups | 194 / 106,922 | 27 / 80,671 |
| Pin ownership checks before U | 416,876 | 259,957 |
| Same-sector predecessors | 0: not exercised | 0: not exercised |
| Checked invariant violations | 0 | 0 |

For example, the copy capture's first demand is accepted at 2127, decides
at 2136, issues its memory request at 2138, receives memory at 2302,
forwards at 2303 and grants at 2305. The array update is accepted at 2304
and completes at 2307. Waiting for that update before delivering the
primary's forward is too conservative. Treating PutM as a read response
and reserving the L1D victim at acquisition are also contradicted by the
new W/WA and grant-lookup observations. These are recorded implementation
requirements, not changes made to the model in this round.

## Why the unchanged calibration cannot meet the regression budget

The published `DdrConfig` contract is controller service in CPU cycles.
The configuration still sets `ddr.latency_cycles=148`, with two CPU cycles
per home cycle. Its provenance explicitly says that the value was fitted
to the DRAM chase and includes 0.54 unmodeled DTLB misses per hop. No
capture separates those costs at the memory-service boundary.

The [bound calculation](../results/l1d_lookahead_r3/chase_bound.json) checks
the actual published 600-load workload: all lines are distinct, unrelated
to preconditioning, and aligned to 64 bytes. No observation follows any
of the four live home stream seeds, so no home stream confirms. The L1D
cannot confirm an adjacent 32-byte sector stream either. Every load has
the required dependency on its predecessor through the address operations.
Thus each hop requires a serial memory miss.

Keeping 148 as literal service, a hop must take at least:

```
4 CPU edges from read selection to Acquire
+ (9 + 2 + 3) home edges for D-to-decision, memory issue, response-to-G
+ 148 CPU cycles of memory service
= 180 CPU cycles
```

This deliberately counts Acquire-to-D transport, clock crossing, memory
bridge, grant-to-load return, both dependent integer operations, recalls,
arbitration and retirement as zero. Overlap among recalls and memory
cannot shorten this serial path.

The calculation also overcredits the measurement window: every load in
a full 32-entry ROB may already be complete, and one further hop may be
partly complete when the window starts. That leaves only 442 full serial
intervals charged against as many as 450.099933 reported accesses.
At 200 MHz the lower bound is **883.803730 ns/load (+7.9653%)**.
The old +0.195989% disagreement plus the five-percentage-point regression
budget permits at most **861.134368 ns/load (+5.195989%)**.
This conservative bound therefore excludes the required regression budget.
It does **not**, by itself, exclude the broader 10% comparison tolerance.

Subtracting newly explicit stages from the DDR value to preserve the old
chase would reuse that fitted observation as a new service calibration.
There is no measured boundary decomposition that justifies the subtraction
for streams, writes or page walks. No such subtraction, search, kernel
exception or relaxed tolerance was applied. This is a conditional conflict
between the existing service contract and the required accuracy, not an
unconditional lower bound on the physical platform.

## All ten RTL comparisons

The repository's [validation rerun](../results/l1d_lookahead_r3/model_validation.json)
uses the original references, configurations and source identities.
The results are unchanged from round 2. Positive cycle error means the
model is slower; every row still requires absolute error at most 5%.
Streams use cycles per 64-byte line, copy per source line, chases per hop.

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


The fresh grouped runs are retained as additional evidence, not replacements
for the step-one windows. Copy at 160 exactly reproduces 1,677,780 cycles.
At 80 the fresh read/write/L2-chase/DRAM-chase windows are respectively
702,388 / 957,543 / 108,626 / 272,971 cycles; all are recorded in the manifest. The mirrors remain scalar micro-op bodies, not
instruction replays. The 29-cycle L2 data component and DDR latency plus 24
in the simulation mirror are historical aggregate allowances; the newly
observed boundary spans do not authorize reusing them as physical service
in a complete scheduler.

## Every published residual

The model checkout at `f81a08b22` contains the rerun `calibration.json` and
`residual_study.json` under `perf-modeling/results/vcu118_sync10i/`. The
table uses those parameters and the previous study at `4da7ca95d`. The
current dataset files use the restored defaults.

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


Sequential read remains within 5%, and hence its broad 10% tolerance.
Stride-64, write, memset and DRAM chase remain acceptance failures against
the five-point regression budget. U08 remains outside its 10% target.
None is an approved exception. The
[round-two audit](memory_residuals_round2.md) retains the full sensitivity
cases, prior probe analysis and descriptions of those regressions.

## What remains open

A full home/controller scheduler still needs independent tag/read/update
arbiters, registered work/result/G/C/U selectors, result buffers, completion
seats and pins, exact dispatch no-fill precedence, primary forwarding,
the W/WA path, late L1D victim selection and channel ownership. No claim
that the current FIFO/minimum-delay abstraction implements them is made.
Frozen-Put absorption is another omission; the earlier captures observed
none and do not establish it as the cause of the throughput errors.

The memory-side investigation still needs the planned platform capture
that separates read service, write acknowledgements, victim occupancy,
prefetch pauses and translation effects. That evidence is required to
replace the aggregate fitted value with independently justified service
parameters. Completing the scheduler remains useful, but declaring the
combined RTL and published-residual gates passed under the present
calibration would conceal this conflict.

Recalculate the bound with `tools/schedule_bound.py`, passing
[`schedule_L80_stream.json`](../results/l1d_lookahead_r3/schedule_L80_stream.json)
and [`schedule_L160_copy.json`](../results/l1d_lookahead_r3/schedule_L160_copy.json)
and an `--out` path. Rebuilding a summary with `tools/summarize_schedule.py`
requires the raw `schedule_home`, `schedule_l1d`, and `home_probe` logs for
that run. The archive retains their hashes. Its
[check record](../results/l1d_lookahead_r3/checks.json) records reruns and
verification results.
