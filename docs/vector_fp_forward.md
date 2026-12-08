# Rounded vector FP operand forwarding

This change builds on the two-lane instruction-overlap executor at
`25d866d17` (parallel FP lanes, tagged contexts, ordered reduction adders, and
registered context conflict tracking). It retains the arithmetic units,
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
that read. In `vec_unit`, context conflicts are registered on the edge that
changes the queue head or allocates an owner (`REGISTERED_HAZARD`), and the
queued head descriptor stays constant while preparation remains asserted without
acceptance, so fast admission and write-hazard checking read registered
preparation state rather than re-comparing the queue storage. Standalone
executors without registered context conflicts query hazards from the registered
candidate descriptor and require that descriptor to match the current candidate
before admission with live owners; an empty executor accepts directly. Operand
preparation requires the candidate instruction, register masks, width, length
and start position to remain stable for the complete VRF read latency. External
hazards withdraw preparation, and a conflicting FP write restarts the read
unless the current producer supplies that source through forwarding. This also
protects a third instruction from stale data written by a retiring owner. A
prepared admission starts at extraction; other admissions retain the normal read
sequence. Scalar scheduling is unchanged.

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

Compared against `25d866d17` on `vec_perf_bench` at VLEN 128, 256 and 512, both
revisions execute identical loaded images at every width (`sw.bin` SHA-256
`35e466bef28ccd6bbb9ffa10f1a98a3b2000db5374f6fd292c07a317b1e2b91e`, `sw_ddr.bin`
SHA-256 `07e6ada757b3e9c8ac2f4f690497d0b26776efeda0b14b87e8bf13904bc313af`),
with cached DDR, latency 80 and zero jitter/reordering.

Across all 243 `PAIR` rows (81 per width), all 39 FP pairs improve, all 204
other pairs retain their exact vector counts, and 0 pairs regress. Across all
237 `VARIANT` rows (79 per width), 105 improve, 132 retain their exact vector
counts, and 0 regress. The following entries are complete vector-call cycles,
`25d866d17` to forwarding:

| Workload | VLEN 128 | VLEN 256 | VLEN 512 |
| --- | ---: | ---: | ---: |
| dot_f32_ord_n64 | 1212 → 1111 | 674 → 617 | 528 → 496 |
| dot_f32_fma_n64 | 1030 → 933 | 598 → 549 | 429 → 404 |
| dot_f64_ord_n64 | 2308 → 2103 | 1216 → 1119 | 736 → 672 |
| dot_f64_fma_n64 | 1920 → 1731 | 1034 → 937 | 653 → 604 |
| saxpy_f32_n64 | 1396 → 1300 | 740 → 692 | 464 → 440 |
| axpy_f64_n64 | 2709 → 2525 | 1397 → 1301 | 848 → 800 |
| gemv_f32_8x64 | 8114 → 7323 | 4647 → 4267 | 3292 → 3098 |
| gemm_f32_8x8x8 | 6687 → 5919 | 3503 → 3119 | 3503 → 3119 |
| softmax_poly6_f32_n64 | 5922 → 4467 | 3438 → 2630 | 2355 → 1871 |
| layernorm_f32_n64 | 4481 → 3569 | 2729 → 2225 | 1988 → 1688 |
| dot_f16_fma_n64 | 819 → 770 | 731 → 706 | 958 → 945 |
| dot_f16_fwma_n64 | 1174 → 1077 | 670 → 621 | 442 → 417 |
| dot_f16_widen_n64 | 1281 → 1182 | 731 → 668 | 499 → 448 |

`softmax_poly6_f32_n64` at VLEN 256 now beats its scalar count (2,630 vector
versus 3,122 scalar; VLEN 512 already beat scalar on `25d866d17` and improves
further from 2,355 to 1,871). Only `softmax_poly6_f32_n64` at VLEN 256 is
removed from `sw/apps/vec_perf_bench/known_slower.json`, leaving 75 entries
(29/25/21 by width).

## Exact scalar controls

All ten CoreMark and `csr_test` configurations (BRAM, DDR, and vector-enabled
DDR at VLEN 128, 256 and 512) match `25d866d17` in loaded-image hashes,
complete-run counts, hardware counters and all 1,875,072 recorded cycle events.
CoreMark retains 189,872 ticks and 290,743 complete-run cycles in BRAM; DDR and
all three vector-enabled DDR configurations retain 192,253 ticks and 296,240
cycles. `csr_test` retains 49,550/49,303 cycles across its two BRAM reset runs
and 49,855 cycles in DDR, including all three vector-enabled configurations.
