# Memory residual audit

**Round 6 remains blocked. U08 is not closed as an explained discrepancy,
and no new default is adopted.** The historical model still gives 139.695
versus 172.3 MB/s, **-18.92%**. The remaining **34.67831 cycles per copied
line** cannot be divided into measured home, hint, controller and instruction
contributions from the retained observations. Their individual shares and
the historical measurement noise are unidentified, not zero.

The [gap audit](../results/memory_service_r6/gap_audit.md) records the numerical
attribution limits, a new instruction-replay experiment, all ten historical
RTL comparisons and every published residual. The
[acceptance audit](../results/memory_service_r6/acceptance.md) lists all 38
native groups and 21 pairs, including every failed metric and its measured
and predicted values. Three historical cycle comparisons, four published
budgets, 27 native groups and seven pairs still fail. Unchanged failures
remain failures; none is an approved exception.

## U08: the gap and what can be attributed

The published memcpy accounting counts both the read and write: 128 moved
bytes per 64-byte copied line. At the archived CPU frequency, 139.695 and
172.3 MB/s correspond to **183.25638 and 148.57806 cycles/line**. The
throughput residual of -18.92% is therefore **23.34% extra cycles**, not
18.92% extra cycles. Any additive attribution must use the 34.67831-cycle
difference first.

The measurement also retains an integer-copy result of **171.5 MB/s**.
Using that target, which better matches the historical model's scalar body,
reduces the difference by **0.69308 cycles/line**, or **2.00%** of the gap.
It leaves **33.98524 cycles/line**. This is an observed benchmark-target
difference, not an isolated measurement of instruction replay. The archive
retains best results without the individual repeats; throughput rounding
does not establish an empirical noise floor.

| Proposed explanation | Identified contribution to historical U08 | Evidence |
|---|---:|---|
| Full-line GetMZero acquisition | 0 cycles/line; inapplicable | It is absent from `699b7068`, although needed for the newer capture. |
| New hint-port lookup (`PREFETCH_PORT`) | 0 cycles/line; inapplicable | This port is also absent from the historical reference. |
| CSR sampling and histogram instructions | 0 cycles/line; inapplicable | They belong to the refresh sampler, not memcpy. |
| Home, hint and controller scheduling | Unidentified separately | The matched RTL controls expose a joint error; overlapping stage spans do not divide its critical path. |
| Historical compiled-copy replay | Unidentified | The available executable-bound trace is a different program on newer RTL. |
| Historical DDR service and translation | Unidentified | The new physical endpoint measurement does not separate the older fit's page walks. |

The [source identities](../results/memory_service_r6/rule_scope.json) retain
the older and newer protocol/port definitions. These exclusions do not
assign the remaining gap to a particular missing stage.

At fixed DDR inputs of 80 and 160, the historical copy model takes
**25.76562 and 24.30066 extra cycles/line** respectively. These controls
establish a substantial CPU/L1D/home discrepancy independently of physical
DDR fitting. They use equal CPU/home periods, whereas the historical
calibration has two CPU cycles per home cycle. The software, priming and
address placement also differ. Subtracting these amounts from 34.67831
would assume an unmeasured transfer between experiments.

The retained home probes establish a minimum nine home edges from demand
acceptance to decision, ten for prefetch; tag, row and update replies take
five, seven and three edges. At L160, memory reply to forward takes one
edge and forward to primary grant takes two to three. All **31,484**
observed primary grants precede the array update, by one to seven edges.
Writeback W-to-WA spans 14–42 edges. These observations include preparation
and are concurrent with CPU work and other transactions. Adding them as
serial per-line penalties would double-count overlap. See the
[schedule evidence](../results/l1d_lookahead_r3/schedule_L160_copy.json) and
[R3 limitations](memory_residuals_round3.md).

The existing hit-port control removes only **2.06928 cycles/line** from the
historical model, a conditional 5.97% of the gap, while sequential-read
error becomes **+14.84%**, beyond its 10% limit. Disabling hints adds
108.92196 cycles/line; disabling L2 prefetch adds 13.70725. These are model
ablations, not measured causal shares. They neither identify the largest
missing mechanism nor justify a default change.

## Recorded copy instructions: a new bounded experiment

The archived capture manifest binds **43,019 retired instructions**, their
addresses, dependency graph and branch observations to an executable and
RTL source inventory rooted at `cf4736435`. Both the instruction stream and
aggregate event stream are now included in
[the R6 evidence](../results/memory_service_r6/README.md). Event records
establish **88,207 cycles, 1,554 DDR reads, one local instruction request and
zero DDR writes**. This isolated window is distinct from the grouped
copy-clean capture; the latter's cycle count is not substituted.

All model variants use the same constant DDR input of 80, scaled cache
geometry and executed, drained preparation. No copy cycle count chooses a
parameter; the ten-cycle home data setting is retained from the separate
R5 L2-chase control. With full-line stores enabled:

| Instruction representation | Model cycles |
|---|---:|
| Existing representative body, 36,869 operations | 137,774 |
| Recorded order, dependencies and branch outcomes | 135,652 |
| Recorded scalar execution rules | 136,220 |
| Existing fetch frontend with resident code | 135,432 |

The complete replacement removes **2,342 cycles**, only **4.72%** of this
window's initial 49,567-cycle excess. **47,225 cycles (95.28%) remain**.
Replay issues **1,938 DDR reads versus 1,554**, a 24.71% traffic excess,
so instruction representation alone does not validate L1D/home service.
The split is **1,024 source reads in both**, but **914 destination reads
versus 530**. All **384 extra reads** are in the destination region. This
locates the traffic discrepancy in destination acquisition/retention;
source-load scheduling can still affect whether upper stores arrive within
the pairing window. It does not measure the extra reads' critical-path
cycle cost or establish an independent service-time contribution.
All variants have 8,192 unique loads and zero L0 hits; the three-cycle
dependent L0 rule does not account for this difference.

With full-line stores disabled, the same instruction replacement instead
adds **2,008 cycles**: 137,165 becomes 139,173. The resulting
**4,350-cycle interaction** prevents adding independent instruction and
store-rule effects. These are conditional model experiments anchored to a
measured window, not a causal decomposition of historical U08.

The experiment begins with empty CPU queues and L0, uses representative
preparation and resident instruction fetch, and does not restore the
captured initial microarchitectural state. The one observed local fetch
is retained in the reference but not charged in the resident-code case.
It is useful for bounding claims about the scalar generator; it is not
instruction-exact end-to-end validation or a replacement calibration.

## Independent optional mechanisms

[l1d_full_line_experiment.json](../configs/l1d_full_line_experiment.json)
enables only the verified full-line option over constructor defaults.
Byte masks, three-cycle gather, twelve-cycle pair wait, sibling exclusions,
GetMZero and twin installation remain as recorded in the
[R5 rule probe](../results/memory_service_r5/rtl_probe.json). Protocol tests
now load this public option. The separate cold-write witness reproduces
**one read per 8,192 lines
(0.0001220703125 reads/line)**. Partial or conflicting acquisitions retain
their reads, and dirty victims retain writeback ownership.

[ddr4_service_experiment.json](../configs/ddr4_service_experiment.json)
enables only the existing experimental controller and its retained
parameters; it does not enable full-line stores or DMA. The profile's DDR
fields must exactly match the source-bound R5 experiment. It has the
separately constrained fixed read/write components, generated bank mapping,
row delays, bus-direction delays and refresh cadence/blackout. Its failed
endpoint and bank/tail validation remain visible below.

These configuration files make the pieces independently selectable and
testable. They are not accepted calibrations. They load constructor defaults
for other settings; reproducing the full native candidate also requires its
recorded cache, home and workload configuration. Tests check option
independence and unchanged constructors. No core model or measured service
parameter changes in R6. This isolation does **not** satisfy the requested
all-pass landing condition while the baseline already fails seven gates.

## U04 and U07 before and after R6

The native predictions below are retained with verified unchanged model,
replay, configuration and measurement identities. R6 reruns the historical
matrix and published study, not all 36 native scalar executions.

| Observable | Measurement or derived target | Earlier model | Later model |
|---|---:|---:|---:|
| U08 memcpy | 172.3 MB/s | 139.695 (-18.92%) | 139.695 (-18.92%) |
| U04 periodic read penalty, second half | +8.2793% | -0.1034% | -0.1034% |
| Read/write service parameters | 41.00984 / 28.97302 cycles | 41.71709 / 29.63452 | 41.71709 / 29.63452 |
| U07 row-conflict contrast | 4.45941 cycles/hop | 6.29907 | 6.29907 |
| U07 one-bank contrast | 1.02173 cycles/load | 0 | 0 |
| U07 sampled tail above mode + 20 | 2.20947% | Unsupported | Unsupported |

U04's periodic-read ratio residual remains **-7.74%**, outside 5%.
The first half remains +0.43% predicted versus +8.20% measured. The adapter
implements the seven-quiet-edge prefetch pause and mandatory probes, but
underpredicts DMA occupancy: the first copy half has **26.52 versus 97.78
pause cycles per accepted request**. These are quotients of window counters,
not measured individual transaction durations. Integrated clean admission,
transport and shared home arbitration remain unvalidated. The median
firmware interrupt bound is 0.165% across periodic windows. The largest
per-kernel median is 0.219%, for `copy_dmap_h2`. These bounds apply to the
periodic timer workload.

The parameter targets subtract 12 and 5 cycles from median read and write
counter intervals of 53.00984 and 33.97302 cycles. The endpoint errors
(model minus target) are **+0.70725 / +0.66150 cycles**, both outside the
half-cycle gate. The row-delay/shared-bus controller
omits complete ACT/column constraints, queue/batch behavior and refresh
postponement. Its seven-bank and one-bank predictions both take 337,362
cycles against **435,803 and 452,539**, respectively. About 0.68 cycles/load
of the measured bank contrast already exists in constant-service RTL
controls, so the whole contrast cannot be assigned to physical banks.
The endpoint histogram's 2.98223% tail measures a different interval from
the sampled-load loop with CSR brackets and histogram writes. No jitter or
kernel multiplier is fitted to disguise that omission.

## Regression gates and disposition

Historical copy remains **+18.39% at L80 and +11.87% at L160**, and read
**+15.60% at L80**; the other seven controls pass 5%. Published stride-64,
write, memset and DRAM chase remain **-17.08%, -33.20%, -33.14% and +7.53%**,
beyond their respective **6.18%, 7.90%, 8.00% and 5.20%** regression ceilings.
Sequential read remains **-4.60%**, inside its separate 10% limit.
The [complete before/after table](../results/memory_service_r6/gap_audit.md#every-published-budget)
retains all ten kernels, their measurements, predictions and original
ceilings. Software tests passing is separate from these numerical failures.

U08 closes only through an accepted measured calibration or an attribution
that accounts for the discrepancy within measured uncertainty. Neither is
established here. No largest historical contributor is identified well
enough to implement as a measured correction, and neither a new default nor
the strict all-pass landing claim is justified. The existing traces remain
useful for completing the RTL schedule; no further acquisition is asserted
as a prerequisite for that implementation work.

The [R6 reproduction record](../results/memory_service_r6/README.md) links
inputs, commands and checks. The [R5 audit](memory_residuals_round5.md)
preserves the full-line/DMA probes and parameter derivation; earlier
[R4](memory_residuals_round4.md) and [R3](memory_residuals_round3.md) audits
preserve acquisition and historical scheduling evidence.
