# Shared F/D arithmetic, then overlapping FP instructions

The subsequent [rounded operand forwarding design](vector_fp_forward.md) extends
this independent-overlap protocol with qualified dependent admission and shorter
first-group capture and completion. The sections below record the preceding
implementation sequence.

This sequence starts from `4cc6e4a868125edd657d82f00e7898148645365a` and keeps
two physical element lanes. The second lane is intended to land together with
the arithmetic replacement; it is not a standalone delivery.

## Shared F/D arithmetic pipeline per lane

Replace each lane's separate FP32 and FP64 `vec_fma` instances with one
`fp_fma_pipe`, the scalar unit's seven-stage F/D arithmetic. Retain the FP16
`vec_fma`, all other functional units, the existing registered operand entry,
exact widening conversion, and registered result/flag boundary.

A small vector adapter maps add/subtract, multiply and the four fused sign
combinations to scalar operation codes. Box each FP32 input explicitly, since
vector register elements are raw bits, and strip the scalar result's boxing
before vector writeback. Negated multiplication flips an input sign and uses
multiply without an addend, preserving the product's signed-zero rule. Add
ignores the unused multiplicand; multiply ignores the unused addend. Neither
unused operand may raise an exception.

Carry the destination format alongside every arithmetic transaction. Delay
widening-conversion flags by the chosen arithmetic latency and OR them with
that transaction's arithmetic flags. FP16 retains its original latency. Active
lane flags still accumulate once into their owning instruction; masked slots
never launch. Reset discards all valid markers.

The shared-arithmetic and overlap checkpoints use lane 0 for sequential FP
reductions with the existing rounding order and seed handling. A later change
adds the dedicated FP32/FP64 ordered-sum adders with four or five stages and a
four-to-five-cycle recurrence. FP16 sums still use lane 0's multiply-add, and
min/max reductions use its `vec_fp_misc_multi`. See the
[ordered accumulation notes](../hw/rtl/cpu_and_mem/cpu/vector/README.md). Another
later change moves FP16 multiply-adds from `vec_fma` into the shared pipeline at
their original latency.

Check the new adapter directly against SoftFloat at both widths, including
mixed formats, signs, rounding modes, bubbles and reset, in addition to the
60,000 retained FP16 FMA cases and 120,000 separate reference-core cases.
Repeat all six executor configurations, initiation
checks, vector FP programs, frozen comparisons and scalar controls. Record
arithmetic and complete-lane resource counts separately. Complete the arithmetic gates
before modifying instruction overlap.

The [shared-arithmetic and overlap summary](vector_fp_results.md) records the
verification scope, qualitative conclusions, and repository gates.

## Independent instructions while an earlier instruction drains

After arithmetic verification passes, separate instruction ownership from
element-lane occupancy.
Keep two instruction contexts with register masks, pending-write counts,
producer completion and flags. One operand producer holds the operation,
captured scalar operand, rounding mode, widths, indices and VRF snapshots.
An active context's read/write register masks remain live through ordered
completion after its destination writes finish. Admission checks RAW,
WAW and WAR against every older context and uses the existing VMU hazard mask.
Integer, cryptographic and ordered operations retain their existing sequencing
unless the overlap protocol explicitly proves them safe.

Share the existing VRF ports and two element lanes. Register read ownership and
result ownership rather than adding wide ports. Each accepted element beat
carries its instruction context, element index, active lanes and destination
format through return and writeback. Different unit latencies must not depend
on a single instruction's FIFO ordering: reserve a return/write slot or stall
launch when a collision would occur. Iterative operations may remain exclusive.
Each instruction publishes its own accumulated flags only after all its writes
finish, and global idle includes every live context, queued return and flag
publication. Reset clears ownership and validity.

The overlap checkpoint must demonstrate actual admission during an older
instruction's drain, disjoint-register progress, stalls for all three register
dependencies and VMU conflicts, mixed-format/unit returns, masking and precise
flags. Measure softmax, layer normalization and explicit FP16 widening, then
repeat the complete shared arithmetic gate set. Memory service changes remain in the separate
vector-memory item. Full beat-width expansion is outside this sequence.

## Instruction ownership and return protocol

Use two instruction contexts with one operand producer and the existing two
physical lanes. A context retains only live register masks, a pending-write
count, producer completion and accumulated flags. The producer alone holds the
current instruction, scalar operand, rounding mode and wide VRF snapshots. It
releases those registers after its final reads and launches, allowing an
independent instruction to enter while older returns drain. Iterative units,
reductions, mask destinations, slides and non-broadcast moves remain exclusive
among FP instructions. An idle FP backend may admit any legal instruction
alongside a disjoint active VMU transfer; its arithmetic sequence is unchanged.

Admission compares the incoming read/write union against every live write
mask, and the incoming write mask against every live read/write union. These
checks cover RAW, WAW and WAR, including mask-register reads, widened groups
and destination operands. Keep masks until ordered completion after actual
writes. The existing VMU load/store hazard mask also gates FP admission.
Integer and cryptographic admission retain their existing rules. VMU commands
still wait for engine idle; this change permits incoming FP work alongside an
already active VMU transfer without changing memory launch or translation.

Each arithmetic beat's FIFO entry carries its context ID, destination base,
destination width, aligned element index and active slots. Registered returns
and packed writes use that metadata rather than the current producer's fields.
Every launched beat reserves a write in its context; only an actual VRF write
releases that reservation. Ordered completion waits for producer completion
and zero pending writes, then publishes one nonzero-only flag pulse. Completion
also has a separate indication for instructions with zero flags. Consecutive
completions retain distinct flag values, and global idle waits for all contexts,
returned data, pending writes and the last flag pulse. Reset drops validity
through the entire ownership chain.

Different fixed-latency units share a small register calendar in each lane.
The calendar carries only result-selector metadata; the existing result mux and
output register remain. A launch reserves its future return position, and the
executor admits later launches only when their return is strictly later than
the previous reserved return. Equal-latency streams retain one beat per cycle.
This keeps the destination FIFO in order and prevents simultaneous packed
writes without adding VRF ports. A separate entry-stage guard prevents a direct
FMA from colliding with an older widened operation as it enters the shared
arithmetic core. Iterative operations remain exclusive and use their existing
ready/valid protocol.

Broadcasts participate in overlap because they account for most measured
independent softmax waits. Reuse the existing serial write registers as a tagged
one-entry pending broadcast write. Packed arithmetic writes have priority;
a broadcast holds its payload until granted. On the final broadcast formatting
edge, the producer may accept an independent instruction while the old payload
enters this pending register. The old context remains live through the actual
write and completion. Multi-register broadcasts wait for buffer capacity before
advancing. No extra wide payload register or VRF port is introduced.

The single-entry auxiliary write mask clears on an FP admission. Live FP write
masks instead join the engine's aggregate write mask, preserving protection for
off-head vector-to-scalar reads. Keep the existing one-cycle issue guard and
all non-FP admission behavior. A newly allocated context captures metadata only
once; an older completion never clears a younger context's mask or flags.

Verification adds mixed formats, functional units and rounding modes; deadline
collisions and widened-FMA reentry; reset with both contexts occupied; precise
per-instruction flags; broadcasts competing with returned arithmetic writes;
and all three register dependencies, including aliases and mask/group hazards.
A standalone unit-level check exercises disjoint and conflicting active VMU
loads/stores. Frozen benchmark traces must witness two live FP contexts and
FP/VMU overlap, particularly for softmax, layer normalization and explicit FP16
widening. Repeat the complete arithmetic checkpoint's numerical, performance,
scalar-control and repository gates before delivery.

Shared arithmetic's completed checkpoint is `952eed61f0714ae900809935d66bf7a343cf456c`.
This ownership protocol is recorded before its RTL changes.

The [shared-arithmetic and overlap summary](vector_fp_results.md) records both
arithmetic and instruction-overlap conclusions, numerical checks, scalar
controls, and the recovered exception.
