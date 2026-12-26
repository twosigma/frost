# Vector floating-point lanes

A two-lane vector unit uses less logic. Four lanes let independent
operations such as multiply-add start up to four elements together.
Both configurations use the same register length, instructions, rounding
rules and exception reporting.

| VLEN in bits | Legal FP lane counts | Simulation default | X3 default | VCU118 vector default |
| --- | --- | --- | --- | --- |
| 128 | 2 | 2 | n/a | 2 |
| 256 | 2, 4 | 4 | 4 | 2 |
| 512 | 2, 4 | 4 | n/a | 2 |

Use [`build.py --vector-fp-lanes`](../fpga/build/README.md) to change the
board setting. VCU118 needs `--vector`. In RTL, `VECTOR_FP_LANES` sets
`vec_fp_exec.LANES`. Unsupported combinations fail at elaboration.

## What the lanes do

The first two lanes support all operations. The optional second pair
handles fused multiply-add and miscellaneous operations, including
comparisons. Division, square root, estimates and conversions always use
the first pair. An instruction may start fewer elements at a register
boundary or when a mask, restart or short vector leaves positions inactive.
Only active elements contribute flags or result bytes.

Both dividers must be free before the next pair of elements can start,
even when a mask selects just one lane. The executor saves early results
and flags for the oldest beat until all its active lanes return. The
next beat of the same instruction can enter while the last result crosses
the lane output register. The two destination tags then overlap for one
clock. Empty beats need no tag.

The executor reads register snapshots and packs returning elements onto
the existing write port. The lane count does not add register file ports
or change memory access width. Ordered sums follow element order. For a
given build, vector type and length, unordered sums use a fixed tree of
element positions. Changing the lane count can change that tree, the
rounded result and the exception flags.
See the [execution details](../hw/rtl/cpu_and_mem/cpu/vector/README.md)
and [operand forwarding](vector_fp_forward.md).

BF16 widening conversion uses two lanes. BF16 multiply-accumulate can use
all the selected lanes. At VLEN 256 the two-lane configuration
uses dedicated BF16 read-ahead for eligible streams. Four lanes use
general FP read-ahead for widening, narrowing and multiply-accumulate.
For narrowing, each FP32 source register fills half a BF16 destination
register. Device-tree generation lists all enabled BF16 extensions in
both ISA properties, independently of read-ahead and lane count.

## Limits

Division and square root cannot overlap across instructions. Neither
configuration implements eight lanes or a fully parallel reduction tree.
The [two-lane profile](vector_fp_profile.md) records the earlier
measurements and the workloads behind them.

## Resource use

The comparison uses VLEN 256, the common board default. Yosys 0.70 reads
the synthesis sources for `vec_unit` with the default vector options.
Only `VECTOR_FP_LANES` varies. Both runs use
`synth_xilinx -flatten -top vec_unit -family xcup -noiopad -noclkbuf`.

| FP lanes | LUTs | Flip-flops | DSP blocks | Logic levels |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 163,944 | 62,958 | 124 | 56 |
| 4 | 182,566 | 69,569 | 152 | 56 |

At this width, selecting two lanes saves 18,622 LUTs, 6,611 flip-flops
and 28 DSP blocks. The longest chain in each case contains one LUT and
55 carry cells.

The counts include the whole vector unit. LUTs count LUT1 through LUT6,
flip-flops count FD cells, and DSP blocks count DSP48E2 cells. Logic levels
count the longest chain of LUTs, carry cells, multiplexers and inverters.
Each carry cell counts as one level. Registers, RAM, shift registers and
DSP blocks bound the paths. The figures apply to generic
synthesis of the vector unit. Only a full build can show how much space
the complete design occupies on a particular device.
