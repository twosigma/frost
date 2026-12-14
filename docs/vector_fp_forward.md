# Rounded vector FP operand forwarding

Rounded operand forwarding extends the two-lane instruction-overlap executor
with tagged contexts, ordered reduction adders and registered context conflict
tracking. It retains the arithmetic units, rounding sequence, two instruction
owners, VRF ports and tagged return calendar.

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
launch; prepared dependent operands still launch on the next rounded return.
Each owner independently reports whether it blocks allocation and whether it
retires on the current edge. Admission requires every blocking owner to retire;
the forwarding mask and completion retain their existing final-write behavior.
The executor's `i_valid` is an issue pulse already qualified by `o_ready`, as
checked by its interface assertion. The FSM selects the prepared or normal
entry state once for that pulse, including admission beside a final broadcast.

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
