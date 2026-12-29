# Rounded vector FP operand forwarding

The vector FP executor uses
[tagged instruction contexts](vector_fp_next.md), ordered reduction adders
and registered context-conflict tracking. An eligible consumer can read a
rounded result from the older context's return or writeback path.

## Read-ahead within an instruction

Ordinary streaming instructions starting at element zero capture their first
operand register group alongside the mask snapshot. The admission read already
provides those addresses, including the optional VRF output register.
With the read-ahead option enabled, two or four lanes, VLEN 256 or 512
and registered VRF data, independent elements of
eligible multi-register operations use rolling snapshots. For multi-beat
groups, the penultimate step saves the last beat in the lane operand registers
and captures the next group, and the final step extracts the first beat of the
next group. For single-beat groups at VLEN 256 under effective four-wide dispatch
(`beat_width=4`: 4-lane FP64 FMA/misc and FP32-to-FP64 widening FMA/add/sub/mul),
`roll_single` reads ahead by three words and extracts each arriving word
directly; a conversion producing FP64 steps at `beat_width=2` on the two full
lanes and therefore takes two beats per 256-bit register (`roll_short`). A
fully masked beat advances without a launch. The mask covers the
whole instruction. Restarted streams and other operations use a separate read
and capture sequence at register boundaries.

`FROST_VEC_FP_ROLLING` defaults to `1` on 256-bit and 512-bit vector cores.
Set it to `0` to disable the general read-ahead path. On two-lane builds,
`FROST_VECTOR_BF16_ROLLING` controls the dedicated BF16 reader. The cocotb
runner and synthesis build accept only an explicit `0` or `1` for
`FROST_VEC_FP_ROLLING`. Leave the option unset to use the default. The
production path passes the option through the CPU, unit, split engine and
executor. On cores without a vector unit or at VLEN 128, the
default cleanly gates read-ahead off while an explicit `FROST_VEC_FP_ROLLING=1`
fails elaboration of `cpu_ooo`. The engine requires predecoded overlap and
registered conflict tracking.
The option has no effect on dot capability or the five-read, two-write VRF.

A 256-bit destination word spans 8, 4, or 2 beats at `beat_width=2` (FP16,
FP32, or FP64, including conversions producing FP64), and 4, 2, or 1 beats at
effective `beat_width=4` (4-lane FMA/misc).
At VLEN 512, count elements using the wider of input and output.
FP16, FP32 and FP64 occupy 16, 8 and 4 beats per word with two active
lanes or 8, 4 and 2 with four. A four-bit position counts the longest
word. An eight-bit remaining count covers 128 beats across eight words.
With four or more beats per word the first next-word request starts at the
mask snapshot, and each successful swap requests the following word if present.
Two beats per word (`roll_short`) occur for FP64 at four lanes at VLEN 512.
At VLEN 256 they occur for FP64 at two lanes or FP32 at four, including
widening into these formats. The reader requests words one and two
at PRE2 and EXTRACT, then requests three words ahead at a crossing, always
within the group.
For eligible single-beat streams at VLEN 256 (`roll_single`: effective four-wide FP64 or
FP32-to-FP64 widening, `last_pair == 0`) the reader requests words one, two and
three at PRE, PRE2 and SNAP, then requests four words ahead at each crossing,
always within the group.
A widening source advances on every second destination word. The mask
stays at v0 and each active bit uses the absolute element index.

The executor samples the selected physical rows and route with the
address and follows the response through the fabric register. It checks
validity, context, word, route, both used sources and old destination
against the expected next word on the consuming step. Each 32-bit
snapshot slice has a local due bit and expected word register. Its
enable combines those checks with the current step and the common
route, row, owner and validity checks. The phase proof checks agreement
of every copy and every slice enable. Acceptance and reset invalidate
older tokens. A match one clock earlier gives no
permission to swap. On mismatch on a multi-beat word, the old last beat still
enters the operand registers; on a due `roll_single` step with
`current_match=0`, the sole old beat is already in the operand registers and
steps while the next operand sample is discarded on the fresh-address path.
The snapshot holds, lookahead tokens clear and the next boundary goes through
ADDRESS, READ, READ2 and CAPTURE (entering STREAM directly when operands are
ready, or through EXTRACT when needed).
This fresh address also applies to equal widths. A mismatch disables
read-ahead until the next instruction.

A stall when a one-beat or two-beat group needs the next word discards
the outstanding responses. After the stalled group finishes, ADDRESS
rebuilds the first missing row and starts its tag at that absolute word.
READ and CAPTURE request further words. A one-beat group also uses READ2.
All schedules stop advancing when the registered address tag reaches the
last group. A stalled final beat of a multi-beat group keeps a completed
swap. Reduction feedback and boundary reads are unchanged.

## Forwarding between instructions

The producer releases its snapshots on its final step. Its context keeps
destination reservations and flags until ordered completion, which can
coincide with the final VRF write. With `FROST_VEC_SUM_UNIT=1`, every
FP owner releases source-only reservations on finishing its operand work.
With `FROST_VEC_SUM_UNIT=0`, those reservations last through completion.
The completion indication and nonzero flag publication remain registered.

For arithmetic-to-arithmetic forwarding, a dependent instruction may enter
while a finished producer's results drain. Both instructions must be unmasked,
same-width FP32/64 add, subtract, multiply or fused arithmetic. Each
destination must have a one-register write mask.
Both instructions must have `vstart=0` and a nonzero `vl` that fits in one
register at the selected element width. The consumer's `vl` must be at most
the producer's.
Multi-register masks, longer consumers, conversions, widening, narrowing,
comparisons, broadcasts, slides, divides and estimates keep the existing
dependency interlocks. Among reductions only the eligible sums described
below can consume forwarded results. Independent overlap remains available.

Each eligible producer retains its rounded beats in storage tagged by owner
and beat position. A consumer identifies which of its three source registers
match that producer's destination. Its other operands come from the VRF
snapshot. When a requested beat arrives, the lane result register feeds the
consumer's operand register; an earlier result comes from beat storage. The
consumer waits when neither is available. Arithmetic launches only from these
operand registers. Flags stay with the producing instruction and are never
forwarded as consumer exceptions.

In simulation a forwardable instruction must launch consecutive beats
after the first. The lane test adapter can deny a launch. A dependent
instruction can also wait for the missing beat of a stalled producer.
The check allows this wait only when the forwarded operand is unavailable
on the preceding launch and the consumer returns to extraction.

The older producer has captured all source registers before dependent admission,
so a younger write cannot destroy an unread older source. Every older beat has
also reserved its return position. The existing calendar keeps younger returns
and writes after those older reservations, including writes to the same register.
Vector memory, integer work and scalar vector-register reads use the
remaining context reservations.
For example, after the last launch of `vfadd.vv v4,v8,v12` at LMUL=1,
the default configuration allows a younger load to write v8 while v4
drains. A load into v4 still waits for that destination to be released.
An owner may be reused on its final-write/completion edge; its flags are published
from the old owner before the new owner starts accumulating flags.
Allocation also requires the current operand producer to have released its
snapshots. A consumer has therefore captured its last required beat before a
later allocation can invalidate the older owner's stored results.
Admission uses the producer's registered finish state. A finished producer cannot
reserve further beats, which both the runtime assertions and context proof
enforce. An empty producer may complete on its finish edge, but admission sees
its freed owner after that edge. Streaming producers enter idle after the final
step. Prepared dependent operands launch on the next rounded return.
Each owner independently reports whether it blocks allocation and whether it
retires on the current edge. Admission requires every blocking owner to retire;
the forwarding mask and completion retain their existing final-write behavior.
The executor's `i_valid` is an issue pulse already qualified by `o_ready`, as
checked by its interface assertion. The FSM selects the prepared or normal
entry state once for that pulse, including admission beside a final broadcast.

With two or four lanes, the default `FROST_VEC_SUM_UNIT=1` runs FP16, FP32 and FP64
sums in their own unit. Setting it to `0` selects exclusive serial
accumulation. With the unit enabled, a sum releases its source-only
registers on its last operand beat, allowing a younger load to write them.
Sums with an FP32 or FP64 result can overlap younger FP instructions.
Same-width FP16
sums keep exclusive FP context ownership. An eligible same-width FP32 or FP64
sum of one register can take elements and its seed from a prepared producer's
rounded beats. Integer, group and crypto operations wait for FP idle, or follow
the saved register masks when sharing ports. The
[vector unit notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md) describe this
option.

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

## Matched executable validation

Compare `vec_perf_bench` at VLEN 128, 256 and 512 using identical loaded images
on the baseline, forwarding implementation and any subsequent control changes.
Use the registered benchmark's cached DDR configuration with fixed latency and
zero jitter or reordering. Record vector cycles, scalar cycles and their ratio
for every FP pair and variant; retain each run's scalar denominator because
preceding vector work can change the history within this mixed benchmark.
Check both regressions against the forwarding implementation and any loss of a
vector-over-scalar result. Preserve main's current `known_slower.json` entries
unless the current executable measurements justify changing them.

Run CoreMark and `csr_test` separately with identical loaded images and memory
settings. Their ticks and complete-run cycle counts check that changes confined
to vector admission leave scalar execution unchanged. Historical measurements
from earlier software kernels are not comparable to the current executable.
