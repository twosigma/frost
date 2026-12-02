# Rounded vector FP operand forwarding

This change builds on the two-lane instruction-overlap executor at
`53281d2df17dc1f9a4ecac77dc2ed58cf3d842f2`. It retains the arithmetic units,
rounding sequence, two instruction owners, VRF ports and tagged return calendar.

Ordinary streaming instructions starting at element zero capture their first
operand register group alongside the mask snapshot. The admission read already
provides those addresses, including the optional VRF output register. Later
groups and restarted instructions retain the address/read/capture sequence.
Streaming extraction prepares the lane operand registers directly. The producer
releases its snapshots on its final launch, while its context retains writes
and flags. Ordered completion can coincide with the final actual VRF write;
the completion indication and nonzero flag publication remain registered.

A dependent instruction may enter while a finished producer's results drain
when both instructions are unmasked, same-width FP32/64 add, subtract, multiply
or fused arithmetic. Each destination must have a one-register write mask,
`vstart` must be zero, and the consumer's active length must not exceed the
producer's. These conditions ensure every requested forwarded element exists.
Multi-register masks, longer consumers, conversions, widening, narrowing,
reductions, comparisons, broadcasts, slides, divides and estimates keep the
existing dependency interlocks. Ordinary independent overlap remains available.

Each eligible producer retains its rounded beats in storage tagged by owner
and beat position. A consumer identifies which of its three source registers
match that producer's destination. Its other operands come from the VRF
snapshot. When a requested beat arrives, the lane result register feeds the
consumer's operand register; an earlier result comes from beat storage. The
consumer waits when neither is available. Arithmetic launches only from these
operand registers. Flags stay with the producing instruction and are never
forwarded as consumer exceptions.

The older producer has captured all source registers before dependent admission,
so a younger write cannot destroy an unread older source. Every older beat has
also reserved its return position. The existing calendar keeps younger returns
and writes after those older reservations, including writes to the same register.
Both contexts retain their complete register masks until ordered completion,
so vector memory, integer work and scalar vector-register reads remain protected.
An owner may be reused on its final-write/completion edge; its flags are published
from the old owner before the new owner starts accumulating flags.
Allocation also requires the current operand producer to have released its
snapshots. A consumer has therefore captured its last required beat before a
later allocation can invalidate the older owner's stored results.
Admission uses the producer's registered finish state. A finished producer cannot
reserve further beats, which both the runtime assertions and context proof
enforce. An empty producer may complete on its finish edge, but admission sees
its freed owner after that edge. Streaming producers enter idle after the final
launch; prepared dependent operands still launch on the next rounded return.

The vector issue queue qualifies operand preparation with its VMU hazard mask,
head validity and issue guard. Once the current single-register producer has
captured its operands, the executor uses the free read addresses for that
qualified candidate. Eligibility and producer length checks are registered during
that read. Context hazards use a registered candidate descriptor, and admission
with live owners requires that descriptor to match the current queue head.
An empty executor accepts directly. This keeps queue selection and external
hazard qualification out of the context hazard calculation. Operand preparation
requires the candidate instruction, register masks, width, length and start
position to remain stable for the complete VRF read latency. External hazards
withdraw preparation, and a conflicting FP write restarts the read unless the current
producer supplies that source through forwarding. This also protects a third
instruction from stale data written by a retiring owner. A prepared admission
starts at extraction; other admissions retain the normal read sequence. Scalar
scheduling is unchanged.

A new instruction still needs its independent operands and an available context.
Prepared single-register chains achieve a ten-cycle first-beat recurrence
in the directed executor checks. The eligibility bound limits an instruction
to at most eight FP32 beats at the largest supported VLEN. Repeated reuse of
both owners in those checks verifies sustained recurrence across long chains,
including the final write of an older owner and allocation of its successor.
An exposed external source dependency, unsupported geometry or late queue
arrival retains the normal preparation costs. Memory-interposed GEMV/GEMM
schedules still include their memory admission and service.

The context proof checks admitted dependencies, ordered flags, reservation
accounting and completion on the final write, with thirteen reachability covers.
The forwarding proof follows a symbolic owner and beat through direct returns,
stored reads, owner reuse and reset, with six covers. Executor checks compare
dependent chains with SoftFloat across rounding modes, exceptional operands,
source/destination aliases, scalar forms and NaN boxing, short producers,
masked/restarted producers and consumers, changed candidate geometry, repeated
owner reuse and reset. Directed cases also check shrinking same-register writers
followed by a longer consumer, and two live producers supplying separate consumer
sources through the VRF refresh and forwarding paths. The complete instruction
matrix continues to exercise all supported geometries at each VLEN and VRF read mode.

## Matched executable measurements

The [results data](vector_fp_forward_results.json) records all 159 integer-count
comparisons against the reviewed base above, image hashes and trace summaries.
Both revisions execute identical loaded images at every VLEN, with cached DDR,
latency 80, zero jitter/reordering, seed 1 and zero initialization. The main DDR
image has SHA-256
`071c35802b671e3560415f4c4544738f78d4d5ad5de8fac1cdf3943f18eb33f0`.

All 39 FP pairs improve, all 120 other pairs retain their counts, and every
scalar count is unchanged. The following entries are complete vector-call
cycles, base to forwarding:

| Workload | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | ---: | ---: | ---: |
| dot_f32_ord_n64 | 2794 → 2682 | 1866 → 1810 | 1442 → 1414 |
| dot_f32_fma_n64 | 1854 → 1758 | 1066 → 1018 | 790 → 766 |
| dot_f64_ord_n64 | 4645 → 4421 | 2789 → 2677 | 1941 → 1885 |
| dot_f64_fma_n64 | 3510 → 3318 | 1856 → 1760 | 1148 → 1100 |
| saxpy_f32_n64 | 2547 → 2451 | 1307 → 1259 | 751 → 727 |
| axpy_f64_n64 | 5028 → 4836 | 2548 → 2452 | 1437 → 1389 |
| gemv_f32_8x64 | 14541 → 13773 | 8237 → 7853 | 6029 → 5837 |
| gemm_f32_8x8x8 | 9417 → 8649 | 4856 → 4472 | 4856 → 4472 |
| softmax_poly6_f32_n64 | 8015 → 6591 | 4861 → 4069 | 3347 → 2871 |
| layernorm_f32_n64 | 6977 → 6097 | 4543 → 4055 | 3471 → 3179 |
| dot_f16_fma_n64 | 1217 → 1169 | 930 → 906 | 1060 → 1048 |
| dot_f16_fwma_n64 | 1998 → 1902 | 1138 → 1090 | 786 → 762 |
| dot_f16_widen_n64 | 2264 → 2056 | 1284 → 1180 | 872 → 820 |

Softmax at VLEN 512 now beats its unchanged scalar count of 3,326. Only that
exception is removed, leaving 111 entries (43/36/32 by width). The inherited
`memset_256/VLEN512` ratchet failure remains 150 vector versus 132 scalar on
both revisions. Its exception is not restored; the updated VLEN 512 policy
check still reports that existing loss.

The matched traces measure isolated ordinary FP32 admission-to-completion
lifetimes of 18/20/24 clocks for 4/8/16 elements, versus 24/26/30 in the base.
The registered completion indication is sampled using the same convention on
both revisions. Directed chains check a ten-clock first-beat recurrence at
both FP widths and both VRF read latencies, with one registered cycle from the
first rounded producer return to the consumer launch. The actual softmax
program also records ten-clock gaps on all 80/40/20 internal Horner links,
compared with 24/26/30 clocks in the base.

Softmax witnesses 80/40/20 dependent forwarded admissions and 1,040/520/260
cycles with both contexts live. Layernorm witnesses 48/24/12 dependent
admissions and 480/240/120 such cycles. These overlap counts are inclusive and
must not be added to complete-call counts. GEMV and GEMM have no dependent
forwarded admissions in the existing programs: their gains come from shorter
ordinary instruction service. Loads still separate their FP operations.
Exposed memory admission in GEMV remains 3,328/1,664/832 clocks, and in GEMM
remains 1,872/936/936 clocks. This change does not claim the separate proposed
three-clock reduction in memory-command head admission.

The fast-suite history check uses this change's base. At qualification time,
`origin/main` is `39f1f14831f17d66add2d7f3e5d130248d307d4a`; it has separately
removed SHA-256 exceptions at all three widths. Those unchanged losses remain
on the pinned base and this candidate. The default history check against that
later main therefore needs integration with its SHA-256 work; this change
removes no exception without a measured win.

## Exact scalar controls

All ten CoreMark/CSR configurations match the base in loaded-image hashes,
complete-run counts, counters and 1,883,909 recorded cycle events. The trace
comparison ignores only the revision label in its metadata. CoreMark retains
200,627 ticks and 303,588 complete-run cycles in BRAM; DDR and all three
vector-enabled DDR configurations retain 243,861 ticks and 353,909 cycles.
CSR retains 49,898/49,652 cycles across its two BRAM reset runs and 50,523 in
DDR, including all three vector-enabled configurations.
