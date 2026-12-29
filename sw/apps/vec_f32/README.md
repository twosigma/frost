# Ordered single-precision reductions and fused AXPY

This program checks the [RV64V FP32 routines](../../lib/include/rvv_f32.h).
Build an application with [rvv_f32.S](../../lib/src/rvv_f32.S) in
`EXTRA_ASM_SRC` and enable both floating-point and vector state before
calling. The source uses Zba and the hard-float ABI. Pass naturally
aligned arrays. With a count of zero no pointer is dereferenced.

| Function | Result |
| --- | --- |
| `rvv_sum_f32(x, n)` | Add x in index order starting at positive zero. |
| `rvv_dot_f32(x, y, n)` | Round each product, then add those results in index order starting at positive zero. |
| `rvv_axpy_f32(out, x, y, n, scale)` | Store each scale times x plus y with a single rounding. The output may be identical to either input or both. Other overlap between output and inputs is unsupported. |

The reductions carry the last result of one ordered strip into the
next. The dot product uses separate multiply and add operations.
AXPY loads both input pairs before the first store in an unrolled
iteration. Each loop can reuse its vector length until the last
partial strip. Counts below 24 use a scalar loop. Longer reductions
use m4. AXPY selects m8 for at least 256 remaining elements and m4
for shorter strips.

## Verification

From the repository root run

```sh
./scripts/frost.py run python3 -m pytest tests/test_vector_reference.py -k vec_f32
```

The Spike tests exercise matching builds at VLEN 128, 256 and 512
and the 128-bit build at both wider lengths. Compare the result bits,
rounding mode and accrued flags against scalar operations under all
five rounding modes. Inputs include signed zeros, subnormals, large
finite values, infinities and NaNs. Tests cover both sides of the
dispatch and strip boundaries, exact aliases, output guards and each
operand ending at the last accessible byte of RAM.

An ordinary DDR build exercises a shorter set of cases, then prints
`F32` rows for eight lengths from 8 to 512. Each row reports scalar
and library cycles for a warmed call with a closing fence.
Keep scalar loops below 24 elements: in native Verilator 5.054
cached-DDR simulation at VLEN 256 (delay 46), all three routines beat
scalar from 24 through 512 elements, whereas 8- and 16-element calls
tie or cost up to 10 extra simulated cycles. This program checks
correctness independently of which implementation is faster.

Run the DDR test at VLEN 256 with

```sh
DDR_MODEL_LATENCY=46 \
FROST_VERILATOR_EXTRA_ARGS='-GVECTOR=1 -GVLEN=256 -GDDR_MODEL_LATENCY_JITTER=0 -GDDR_MODEL_REORDER=0' \
    ./scripts/frost.py native vec_f32 --mem-config ddr --threads 4
```
