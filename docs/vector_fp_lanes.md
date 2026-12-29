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

BF16 conversions use two lanes. BF16 multiply-accumulate can use all the
selected lanes. At VLEN 256 and 512, `FROST_VECTOR_BF16_ROLLING` enables
the dedicated reader on two-lane builds with Zvfbfmin. Without the dedicated
reader, `FROST_VEC_FP_ROLLING` can serve widening and multiply-accumulate
on either lane configuration, and narrowing on four-lane builds.
For narrowing, each FP32 source register fills half a BF16 destination
register. Device-tree generation lists all enabled BF16 extensions in
both ISA properties, independently of read-ahead and lane count.

## Limits

Division and square root cannot overlap across instructions. Neither
configuration implements eight lanes or a fully parallel reduction tree.
The [two-lane profile](vector_fp_profile.md) records the earlier
measurements and the workloads behind them.

## Resource use

These measurements use the RTL from the commit
`cpu: rank integer candidates before wakeup selects the winner`. Later
hardware changes can shift the cell counts and logic depth.

The two VLEN 256 configurations below include tile transfers, integer
matrix products and BF16 matrix products. Only `VECTOR_FP_LANES`
changes. Other vector options keep their defaults. Yosys 0.70 reads
`hw/rtl/cpu_and_mem/cpu/riscv_pkg.sv`,
`hw/rtl/cpu_and_mem/cpu/misaligned/ma_pkg.sv`,
`hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/bf16_convert.sv`,
`hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_pipe_lzc.sv`,
`hw/rtl/cpu_and_mem/cpu/ex_stage/fpu/fp_fma_pipe.sv` and
`hw/rtl/cpu_and_mem/cpu/vector/vector.f` with
`read_slang --single-unit --top vec_unit -D SYNTHESIS -Ihw/rtl/cpu_and_mem/cpu/vector -G VLEN=256 -G VECTOR_FP_LANES=<2|4>`
and maps the full vector unit with
`synth_xilinx -flatten -top vec_unit -family xcup -noiopad -noclkbuf`.

| FP lanes | LUTs | Flip-flops | DSP blocks | Logic levels |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 176,488 | 72,494 | 144 | 56 |
| 4 | 195,443 | 79,105 | 172 | 56 |

At this width, selecting two lanes saves 18,955 LUTs, 6,611 flip-flops
and 28 DSP blocks.
The longest chain in each case contains one LUT and 55 carry cells.

LUTs count LUT1 through LUT6, flip-flops count FD cells, and DSP
blocks count DSP48E2 cells. Logic levels count the longest chain of
LUTs, carry cells, multiplexers and inverters. Each carry cell counts
as one level. Registers, RAM, shift registers and DSP blocks bound
the paths. These generic synthesis results exclude placement and
routing. Only a full build can show how much space the complete
design occupies on a particular device.
