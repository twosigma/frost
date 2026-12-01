# Shared F/D arithmetic, then overlapping FP instructions

This sequence starts from `4cc6e4a868125edd657d82f00e7898148645365a` and keeps
two physical element lanes. The second lane is intended to land together with
the arithmetic replacement; it is not a standalone delivery.

## E7: one shared F/D arithmetic pipeline per lane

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

The executor's ordered reduction controller and rounding sequence remain
unchanged. Its F/D additions also use the replacement core, so their recurrence
gets shorter without reassociation. N6 separately supplies the dedicated
four/five-stage ordered adder with a four-to-five-cycle recurrence. The earlier
profile's three-stage O3 column is a historical planning scenario, not N6's
current implementation specification.

Check the new adapter directly against SoftFloat at both widths, including
mixed formats, signs, rounding modes, bubbles and reset, in addition to the
existing 180,000 FMA cases. Repeat all six executor configurations, initiation
checks, vector FP programs, frozen comparisons and scalar controls. Record
arithmetic and complete-lane resource counts separately. Complete E7's gates
before modifying instruction overlap.

The [arithmetic checkpoint measurements](vector_fp_results.md) record the
completed numerical and cycle results, resource counts and remaining gates.

## I50: independent work while an earlier instruction drains

After E7 passes, separate instruction ownership from element-lane occupancy.
Keep a bounded set of instruction contexts with their operation, captured
scalar operand, rounding mode, masks, source/destination widths, indices and
flag accumulator. An active context's read/write register masks remain live
until its operand reads and destination writes finish. Admission checks RAW,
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
repeat the complete E7 gate set. Memory service changes remain in the separate
vector-memory item. Full beat-width expansion is outside this sequence.
