# Vector floating-point instruction ownership

The vector executor uses a shared arithmetic pipeline in each FP lane for
FP16, FP32 and FP64. Conversion, estimate and iterative units are available
on the first two lanes. See the [lane guide](vector_fp_lanes.md) for supported
lane counts and the [RTL reference](../hw/rtl/cpu_and_mem/cpu/vector/README.md#lane-return-ownership)
for return latencies.

## Instruction contexts

`vec_fp_contexts` tracks two committed instructions. Each live context
holds source and destination register masks, a pending-write count, a
producer-completion bit and its exception flags. One operand producer holds
the instruction, scalar operand, rounding mode and register snapshots.
Once its operand work is complete, the producer can accept an eligible
instruction while an older context finishes its writes.

Admission checks read and write conflicts against the live contexts and
the vector memory unit's register reservation. A finished producer can
supply a rounded destination directly to an eligible consumer. See the
[forwarding rules](vector_fp_forward.md) for how the executor qualifies
those operands.

## Writeback and completion

Fixed-latency operations reserve return positions in order. Each returned
beat carries its context, destination and active slots through writeback.
The context counts reserved writes until the register file accepts them.
Operations that combine several beats into one register write reserve at
their write granularity. The pending broadcast write yields to returned
arithmetic and keeps its context until granted.

The oldest context completes when its producer has finished and its last
write is accepted. The executor reports completion even when all
exception flags are zero. Reset clears the outstanding contexts and
return validity. [Vector retirement](vector-retirement.md) describes how
the flags reach architectural state.

The [formal guide](../formal/README.md) describes the context and release
checks. The [simulation guide](../tests/README.md) lists the vector FP
benches.
