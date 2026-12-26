# Rounded vector FP operand forwarding

Rounded operand forwarding extends the two-lane instruction-overlap executor
with tagged contexts, ordered reduction adders and registered context conflict
tracking. It retains the arithmetic units, rounding sequence, two instruction
owners, VRF ports and tagged return calendar.

Ordinary streaming instructions starting at element zero capture their first
operand register group alongside the mask snapshot. The admission read already
provides those addresses, including the optional VRF output register.
With the read-ahead option enabled, two lanes, VLEN 256 and registered VRF data, independent elements of eligible
multi-register operations use rolling snapshots. The penultimate step saves
the last pair in the lane operand registers and captures the next group.
The final step of the group extracts the first pair of the next group.
A fully masked pair advances without a launch. The mask covers the whole
instruction. Restarted streams and other operations use a separate read and
capture sequence at register boundaries.

`FROST_VEC_FP_ROLLING` defaults to `1` on 256-bit vector cores (set it to `0`
to disable read-ahead). The cocotb runner and synthesis build accept only an
explicit `0` or `1` when set. Leave the option unset to use the default. The
production path passes the option through the CPU, unit, split engine and
executor. On cores without a vector unit or at a VLEN other than 256, the
default cleanly gates read-ahead off while an explicit `FROST_VEC_FP_ROLLING=1`
fails elaboration of `cpu_ooo`. The engine requires predecoded overlap and
registered conflict tracking.
The option has no effect on dot capability or the five-read, two-write VRF.

A destination word has eight, four or two pairs for FP16, FP32 or FP64.
With four or eight pairs the first next-word request starts at the mask
snapshot. Each successful swap requests the following word if present.
With two pairs the reader requests words one and two at PRE2 and EXTRACT,
then requests three words ahead at a crossing, always within the group.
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
permission to swap. On mismatch, the old last pair still enters the
operand registers. The snapshot holds, lookahead tokens clear and the
next boundary goes through ADDRESS, READ, READ2, CAPTURE and EXTRACT.
This fresh address also applies to equal widths. A stall on the first
pair of a two-pair word cancels read-ahead the same way. A stalled
last pair keeps a completed swap. Both cancellations last until the
next instruction. Reduction feedback and boundary reads are unchanged.

The producer releases its snapshots on its final step. Its context keeps
all register reservations and flags until ordered completion, which can
coincide with the final actual VRF write.
The completion indication and nonzero flag publication remain registered.

A dependent instruction may enter while a finished producer's results drain
when both instructions are unmasked, same-width FP32/64 add, subtract, multiply
or fused arithmetic. Each destination must have a one-register write mask.
Both instructions must have `vstart=0` and a nonzero `vl` that fits in one
register at the selected element width. The consumer's `vl` must be at most
the producer's.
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
step. Prepared dependent operands launch on the next rounded return.
Each owner independently reports whether it blocks allocation and whether it
retires on the current edge. Admission requires every blocking owner to retire;
the forwarding mask and completion retain their existing final-write behavior.
The executor's `i_valid` is an issue pulse already qualified by `o_ready`, as
checked by its interface assertion. The FSM selects the prepared or normal
entry state once for that pulse, including admission beside a final broadcast.

With two lanes, the default `FROST_VEC_SUM_UNIT=1` runs FP16, FP32 and FP64
sums in their own unit. Setting it to `0` selects exclusive serial
accumulation. A sum releases its source registers once its last operand beat is
read, so an eligible younger load can write them while it accumulates. Sums with
an FP32 or FP64 result can overlap younger FP instructions. Same-width FP16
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
