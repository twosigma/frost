# Memory residual audit

**Round 5 remains blocked. The optional profile fixes cold full-line write
traffic, but the accuracy gates do not permit adopting it as the default.**
U08 stays **-18.92%**, 139.7 versus 172.3 MB/s; sequential read stays **-4.60%**,
126.1 versus 132.2 MB/s. Three historical RTL comparisons and four published
regression budgets still fail. The candidate fails at least one cycle or traffic
gate in **27 of 38 native groups**, and **7 of 21 pair ratios** fail. None is an
approved exception.

The [numerical audit](../results/memory_service_r5/acceptance.md) compares
each kernel group's five-run median with a model prediction. It lists
failed metrics and relevant model limitations, paired DMA effects,
historical RTL comparisons, and published residuals. Individual windows
are in [`measurements.jsonl`](../results/x3_copy_pair/measurements.jsonl).
The [capture study](memory_residuals_round4.md) preserves the
accepted acquisition and endpoint derivation. The [R3 audit](memory_residuals_round3.md)
preserves the historical scheduler probes and their remaining gaps.

## Accepted evidence and fit boundaries

The accepted set remains 160 nonperiodic and 30 periodic windows, with five
executions per group, clean ECC and all acquisition gates passing. The
[manifest](../results/x3_copy_pair/manifest.json),
[raw records](../results/x3_copy_pair/measurements.jsonl), and
[refresh samples](../results/x3_copy_pair/refresh_samples.json) retain their
identities. No failed or superseded acquisition is added to the fit.

The current capture uses RTL `816a109e9`; the older look-ahead controls use
`699b7068`. Full-line store acquisition exists only in the newer reference.
The candidate uses the capture's cache geometry, equal CPU/home periods and
physical addresses. It executes and drains priming and any preceding half
before each measured window. It does not substitute a synthetic dirty cache
image. Scalar instruction bodies remain representative, not executable-bound
instruction replay.

Counter 120 divided by clean random-chase fills measures 53.00984 occupied
fill-slot cycles. Matched constant-service RTL controls establish an `L + 12`
boundary, giving a **41.00984-cycle read endpoint**. Counter 134 divided by
the read-dirty window's 8,192 writebacks measures 33.97302 cycles. Its control
is `L + 5`, giving a **28.97302-cycle write endpoint**. These observations
alone choose the candidate's fixed read/write components. Application cycle
counts, copy throughput and DMA slowdown are held out. The fit records every
trial and uses a half-cycle absolute endpoint tolerance; it never adjusts a
kernel multiplier or the target means.

The selected candidate gives **41.71709 read cycles** and **29.63452 write
cycles**, errors of +0.70725 and +0.66150 against those endpoint targets.
Both miss the fixed half-cycle fit gate. Eight retained trials bracket a
discontinuous response caused by integer completion edges and deterministic
refresh phase. The bounded search is not proof that no other constants could
match the means; the independent scheduling failures below already prevent
adoption.

The generated memory settings supply `tRP=tRCD=19`, `tRFC=467`, `tREFI=10400`,
`tRTW=13`, and `tWTR_L/S=10/4` memory clocks, with a 750 ps memory period.
Using the recorded 6206.0606253182 ps CPU period gives 4.59229 cycles for
precharge plus activation, a 1256.83593-cycle refresh period and a
56.43677-cycle blackout. These values are not tuned to the holdouts.
The home data component is constrained separately by the matched L80 L2
chase: 63,570 model cycles versus 64,627 RTL cycles (-1.64%) at a ten-cycle
component. The four-point sensitivity record is retained in
[fit_seed.json](../results/memory_service_r5/fit_seed.json).

## U08: full-line reads are explained; memcpy is still open

The model now has byte masks, the three-cycle youngest-record gather,
twelve-cycle lower/upper pair wait, sibling ownership checks and paired
installation. A complete 64-byte overwrite sends GetMZero, installs both
32-byte sectors and holds its endpoint through the upper installation.
Incomplete or conflicting acquisitions retain GetM when the RTL requires it.
Store look-ahead excludes older records and live store owners in a conflicting
home set through U. Dirty victims still require recalls and writeback.

An L1D/home probe in `816a109e9` passed all eleven full-line pressure tests.
Across their independent resets it observed 256 pair decisions and 256 upper
installations, 765 gather cycles, 3,762 pair-wait cycles and 5,477 sibling
conflict cycles. The [patch and counts](../results/memory_service_r5/rtl_probe.json)
bind these observations to the sources. They are aggregate rule evidence,
not a single throughput window.

The native cold-write model test now gives exactly **one memory read for
8,192 written lines**, or **0.0001220703125 reads/line**, matching all five
accepted write-clean observations. The old path charged approximately
**one read/line**. Tests require reads for incomplete or conflicting
acquisitions and retain writeback credit through dirty upper installation.
This closes the specific transaction-count discrepancy identified in R4.

It does not close memcpy. Candidate comparisons retain source-load replay,
SQ launch, late victim selection and shared home completion inaccuracies.
The full-line option is therefore not promoted. Historical U08 is unchanged
from R4: **-18.92% to -18.92%** (139.7 versus 172.3 MB/s), compared with the
original 94.1 MB/s (-45.36%). The current bare-metal endpoint cannot identify
the historical Linux fit's translation contribution, whose provenance has
0.54 DTLB misses per hop. Replacing the older 148-cycle parameter with 41
would conflate those targets. The conditional 883.8 ns/load floor and
861.1 ns ceiling remain documented in the R4 audit; this is a bound on that
parameter interpretation, not a claim of hardware impossibility.

## U04: DMA pause is implemented; predictive agreement remains open

The optional capture adapter offers one coherent 32-byte transfer at a time.
Read completion consumes G; write completion waits through C/U. It reproduces
the accepted 2,048-byte periodic copy every 131,072 CPU cycles, including
source/destination restart and final abort/drain. New prefetch loading pauses
through seven quiet home edges. Training observations and an already loaded
offer continue; no average-duty throughput multiplier is used.

A second probe passed the same eleven tests and observed a probe handshake
for all 328 resident DMA-read and 15 resident DMA-write decisions, including
absent L1D sectors. Decision-to-probe was two home edges; clean read R-to-G
was two. Write service traversed R-to-W, W-to-I and I-to-G in 2, 3 and 2 edges.
The [stage distributions](../results/memory_service_r5/dma_probe.json) also
retain the slower dirty cases. The adapter pins the home image through C/U
and models the absent-sector path. Use disjoint CPU and DMA buffers. At
service time it rejects a DMA sector held by an L1D line, store record,
writeback, or request endpoint.
The component harness leaves the clean-admission input at zero; it does not
contain the CPU admission interface. The adapter's assumed clean cut for
disjoint buffers and its minimum transport spans therefore remain unvalidated
in the integrated CPU, even though mandatory probe and post-reply stages were
observed. The complete DMA acceptance rate is checked separately.

Before R5 the model had no executable coherent-DMA prediction. It now produces
continuous and periodic holdouts, recorded with measured/model ratios and
pause fractions in the [candidate audit](../results/memory_service_r5/acceptance.md#pair-and-dma-ratios).
The measured periodic read penalty is **8.20% / 8.28%** across the two halves;
copy is **0.90% / 1.06%**. The candidate predicts **+0.43% / -0.10%** for
periodic read, giving ratio residuals of **-7.18% / -7.74%** against the 5%
gate. Its copy penalties are +0.22% / +0.13%, within the ratio gate even though
absolute copy cycles fail. The median ratios of pause counts to timed cycles
are **8.68–9.46%**. The pause counter includes work outside the timed interval.
The first periodic-copy half predicts only **2.57% pause** against **9.37%**
measured. Its pause-cycle/accepted-request diagnostic is **26.52** versus
**97.78**, despite the same programmed burst length and period. These are
quotients of window counters, not individual transaction latencies. The
minimum transport model does not reproduce the observed occupancy.
Transport, array/result arbitration and instruction dependencies remain
approximate, and the bounded interrupt instructions are omitted. Their
measured median upper bound is at most 0.219% of a window, too small to absorb
large ratio errors. Neither these schedules nor their pause percentages
establish Ethernet duty. U04 remains open rather than being assigned an
invented pre-change zero slowdown.

## U07: endpoint constraints are separate from command and sample behavior

The optional controller has eight open rows, bank selection from offset bits
8:6, bank-group selection from bit 6 and rows beginning at bit 16. It adds
precharge/activation, direction-change and periodic refresh waits to separately
fitted fixed service. Queue slots, identity ownership and response arbitration
retain the existing endpoint rules. Complete ACT/column command limits and
the controller's queue/batch and refresh-postponement policies are not
implemented. This is a constrained hypothesis, not a validated DDR4 controller.

Measured row conflicts add **4.4594 cycles/hop**; one-bank groups add
**1.0217 cycles/load** over seven-bank groups. The latter includes about
0.68 cycles/load already present in constant-service RTL controls. It cannot
all be attributed to physical bank serialization. The candidate gives
**6.2991 cycles/hop** for the row contrast and **zero** for the bank contrast.
Seven-bank service is 337,362 versus 435,803 cycles (-22.59%); one-bank service
is the same 337,362 versus 452,539 (-25.45%). Its row-delay/shared-bus
abstraction therefore fails the bank experiment despite using the generated
address mapping. Neither contrast is fitted.

The sampled-load histogram has mode 88 cycles, p99 136–139 and maximum
153–154. Its median rate above mode + 20 is **2.20947%**. The prior fixed-service
control predicts zero tail, a **-100% relative residual**. The candidate
records a nonconstant **endpoint** histogram with a **2.98223%** tail, but the capture's interval also
contains CSR brackets and the sampled loop writes histogram and ordered-delta
data. `capture_workloads.py` does not represent those instructions or writes.
The two histograms are not the same observable, so the audit leaves the
candidate's sampled-tail prediction unsupported and the 20% tail gate failed.
Changing refresh duration or injecting random jitter to match that fraction
would conceal the missing interval model. U07 moves from a constant endpoint
to an explicit constrained hypothesis; tail, bank scheduling and bus direction
remain unvalidated.

## Historical RTL and published budgets

The [numerical audit](../results/memory_service_r5/acceptance.md#historical-rtl-controls)
retains all ten controlled-latency comparisons. Copy at L80 remains
**+18.39%**, copy at L160 **+11.87%**, and read at L80 **+15.60%**, all outside
5%. The other seven pass. Full-line stores remain disabled for this older
reference. Refitting its deliberately fixed DDR latency from a newer native
capture would invalidate the experiment. Its unresolved independent array
arbiters, registered work/result/G/C/U selectors, completion pins, no-fill
precedence, primary forwarding and W/WA ownership are listed in the R3 audit.

Calibration and the complete published residual study are rerun without
changing their measurements or ceilings. Every numerical residual is unchanged
from R4. Sequential read meets its documented 10% tolerance. Stride-64
(-17.08%), write (-33.20%), memset (-33.14%) and DRAM chase (+7.53%) still fail
their R1 absolute error plus five-percentage-point ceilings. The audit gives
all ten measured values, predictions, before/after errors and ceilings. These
four failures are not waived by passing protocol tests or BRAM replay.

## Reproduction and disposition

The [candidate README](../results/memory_service_r5/README.md) supplies image
commands, source identities and the check record. Archived R4 measurements
and historical reference inputs are unchanged. The candidate is explicit
and opt-in; configuration constructors and existing profiles keep their
previous defaults. Remaining work is executable-bound sampled and stream
replay, the unfinished home/controller schedule and a validated memory
command scheduler, then the same gates. No further acquisition is asserted
as a prerequisite, and no per-kernel fit is adopted.

### Concrete differences in the native stream comparison

The final candidate's cold read is 707,786 versus 369,356 cycles (+91.63%),
with the same 8,192 memory reads. Read-dirty is 705,465 versus 430,695
(+63.80%), with 8,192 reads and 8,192 writes. Its prefetch share is 18.20%
versus 18.42%, so matching those traffic counters does not validate service
inside L1D and the home. Copy-clean is 1,076,029 versus 684,982 cycles
(+57.09%), and 16,130 versus 14,294 memory reads; its traffic also fails.

The candidate retains the historical controller-based hint residency lookup;
`816a109e9` enables `PREFETCH_PORT`, which checks hints on the hit port. The
current multiway L1D uses NRU with 1-in-128 bimodal insertion. The model's
L1D uses tree PLRU with 1-in-32 insertion. The L2 home uses tree PLRU.
Registered record-conflict snapshots,
source-load replay and the full home engine/array/result schedule remain
incomplete. These are architectural differences, not DDR fit parameters.

The [captured instruction order](../results/memory_service_r5/instruction_order.json)
provides another independent check. The read loop computes seven addresses
before four consecutive loads; the scalar generator interleaves address work,
loads and accumulations. It emits 294,917 operations against 278,569 measured
instructions in the read window. Copy has 294,917 operations against 344,098
instructions; write has 229,381 against 229,411. These are representative
operations, not a decoded trace. The count differences alone do not explain
the cycle excess, but they disqualify attributing the entire error to memory
service. A new endpoint constant cannot repair the port, replay and instruction
schedule while respecting the independent read/write constraints.
