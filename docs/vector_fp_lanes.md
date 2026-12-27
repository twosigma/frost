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

For divide and square root, a masked beat can use one full lane while the
other lane works on an older beat of the same instruction. Each lane saves
one early result and its flags, even if a younger beat finishes first.
The oldest tag retires when saved and arriving answers cover its active
lanes. Only these lanes contribute flags and release their saved slots.
Empty beats need no tag.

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

The two VLEN 256 configurations below include tile transfers, integer
matrix products and BF16 matrix products. Only `VECTOR_FP_LANES`
changes. Other vector options keep their defaults. Yosys 0.70
reads the sources with `read_slang --single-unit -D SYNTHESIS`
and maps the full vector unit with
`synth_xilinx -flatten -top vec_unit -family xcup -noiopad -noclkbuf`.

| FP lanes | LUTs | Flip-flops | DSP blocks | Logic levels |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 176,770 | 72,720 | 144 | 56 |
| 4 | 195,729 | 79,331 | 172 | 56 |

At this width, selecting two lanes saves 18,959 LUTs, 6,611 flip-flops
and 28 DSP blocks.

LUTs count LUT1 through LUT6, flip-flops count FD cells, and DSP
blocks count DSP48E2 cells. Logic levels count the longest chain of
LUTs, carry cells, multiplexers and inverters. Each carry cell counts
as one level. Registers, RAM, shift registers and DSP blocks bound
the paths. These generic synthesis results exclude placement and
routing. Only a full build can show how much space the complete
design occupies on a particular device.
