# FP software shape measurements

**Checkpoint blocked:** 18 of the 18 new method/VLEN pairs still lose to
scalar. The strict paired gate rejects those rows. No exceptions were added or
removed; `known_slower.json` retains 117 entries (43/38/36). The software
methods and numerical checks are ready for further executor experiments,
but this change does not satisfy the acceptance gate on its stated base.

The base is `c641bb2a3ecb146dd0b8eff63b423dec8e0c0016`. The original 53 rows remain in the original executable.
Six additional rows use a companion executable compiled from the same scalar
functions and `bench.c`, with the same compiler options. The measurements use
cached DDR, latency 80, zero jitter/reordering, seed 1 and zero initialization.
Each side warms once and measures one complete call, including its final fence.
These are separate software images; the new rows use their own same-run scalar
counts. No average or altered scalar denominator decides a win.

The VLEN128 scalar-context trace aligns the first `rdcycle` observation at
PC `0x800008a0`. For softmax's repeated scalar routine, the first primary-commit
divergence is its entry at `0x80000d96`, observed at +19 versus +23 cycles.
For layernorm, it already appears at the wrapper's indirect call `0x800008a4`,
at +8 versus +6 cycles. The same scalar functions and measurement code are
used. These observations identify an entry-history difference at VLEN128;
they do not substitute a common denominator or claim a complete wider-width
stall attribution. Every width retains its actual paired scalar count.

Every cell below is **vector / scalar cycles**.

| New method | VLEN128 | VLEN256 | VLEN512 |
| --- | ---: | ---: | ---: |
| `gemv_f32_8x64_tile4` | 23176 / 3576 | 20488 / 3576 | 20736 / 3576 |
| `gemm_f32_8x8x8_tile4` | 18824 / 2989 | 16856 / 2989 | 16856 / 2989 |
| `softmax_poly6_f32_n64_hoist` | 23789 / 3348 | 21469 / 3348 | 20694 / 3348 |
| `softmax_poly6_f32_n64_group16` | 20750 / 3341 | 20707 / 3307 | 20707 / 3307 |
| `layernorm_f32_n64_hoist` | 17157 / 1635 | 15238 / 1631 | 14494 / 1631 |
| `layernorm_f32_n64_group16` | 14413 / 1567 | 14420 / 1567 | 14985 / 1567 |

GEMM is bit-exact against its existing scalar reference, including the directed
arbitrary inputs: every output retains its k=0..7 fused recurrence. GEMV is
bit-exact against the scalar benchmark on its dyadic inputs. For arbitrary
inputs, it preserves the original per-lane FMA recurrence and final ordered
lane sum; it is checked bit-exactly against an independent scalar lane model
and the original dot method. The sequential scalar k sum has a different
rounding contract on arbitrary inputs.

Softmax and layernorm retain the existing output tolerance
`1e-5 * (1 + abs(reference))`. Softmax retains the six Horner FMAs per element.
The m1 hoisted variants additionally match the original methods bit-exactly on
the benchmark inputs. Logical-group-16 variants use m4/m2/m1 at
VLEN128/256/512 and only change unordered reduction grouping within that
numerical contract. All three finalized programs pass 2,966 numerical checks:
all five rounding modes, cancellation, signed zeros, subnormals, quiet/signaling
NaNs and infinities, plus lengths 0/1/3/17/63/64/65 and destination guards.

The original rows were rerun on both base and branch at all three widths:
**0 of 159 scalar/vector count pairs moved**. The four corresponding original
FP rows are retained below; every other original row was also compared.
All 19 historical `BENCH` rows are also unchanged at each width (57 rows).

| Original method | VLEN128 | VLEN256 | VLEN512 |
| --- | ---: | ---: | ---: |
| `gemv_f32_8x64` | 27429 / 3574 | 22725 / 3574 | 22085 / 3574 |
| `gemm_f32_8x8x8` | 22958 / 2970 | 18916 / 2967 | 18916 / 2967 |
| `softmax_poly6_f32_n64` | 27836 / 3316 | 24754 / 3316 | 23300 / 3316 |
| `layernorm_f32_n64` | 18009 / 1635 | 15959 / 1635 | 15079 / 1635 |

The branch and base produce identical bytes in all five original loadable
forms (`sw.mem`, `sw64.mem`, `sw.bin`, `sw_ddr.mem`, `sw_ddr.bin`). The DDR
loadable SHA-256 is `071c35802b671e3560415f4c4544738f78d4d5ad5de8fac1cdf3943f18eb33f0`. The new companion's DDR loadable
SHA-256 is `2b43730354cd6120c6ab08d65146368cd60a8768515ca5dea1b30d0c9d9059aa` and is identical at all three widths.

Disassembly confirms four consecutive independent matrix FMAs, with GEMM B
loads reduced to 32/16/16 and GEMV vector loads to 160/80/40. Per-row recurrence
order is unchanged. The m4 polynomial uses coefficient groups v28/v24/v20/v16/v12,
x in v8, y in v4 and the sum seed in v1. No vector spills or dynamic stack
allocations occur in the new kernels. Layernorm broadcasts bias once and
uses a destructive FMA on x, preserving the reusable bias without a strip copy.

The base's FP executor accepts instructions only in its idle state and services
elements serially. Four consecutive FMAs therefore do not establish concurrent
FP execution here. The measured savings come from shared loads, hoisted
constants and fewer logical strips. No additional overlap is credited. The VLEN128 trace confirms 128 GEMM FMAs,
32 B loads and 16 stores, plus 128 GEMV FMAs and 160 loads. Within each
four-FMA batch, issue gaps are 130 cycles for GEMM and 121 for GEMV; the next
FP instruction is admitted after the executor is idle.
Larger logical groups are measured experiments: they do not promise monotonic
gains. For example, the VLEN512 layernorm group16 path retains a whole-register
zero-seed copy after an e8 VLMAX query; the hoisted m1 path copies its seed under
e32. The recorded completed-call counts include these allocation choices.

Each new width has its own uncovered BRAM-axis CI job, forced into cached DDR.
The original comparisons retain their existing shard. Complete measured elapsed
samples include software and simulator compilation. Original-case samples use
the larger base/branch duration; VLEN128 companion capture includes the optional
diagnostic CSV, which CI disables. Allowances are at least 2.2 times measured
seconds, rounded up to a minute.

| CI case | Measured seconds | Allowance seconds |
| --- | ---: | ---: |
| `vec_perf_bench_v128` | 786 | 1740 |
| `vec_perf_bench_v256` | 945 | 2100 |
| `vec_perf_bench_v512` | 1191 | 2640 |
| `vec_perf_bench_shapes_v128` | 1222 | 2700 |
| `vec_perf_bench_shapes_v256` | 1245 | 2760 |
| `vec_perf_bench_shapes_v512` | 1461 | 3240 |

Every affected job includes 500 seconds overhead and an additional 600-second
reserve below 80% of its 14,400-second timeout. The fast shard-budget checks
also retain the repository's stricter ordinary planning limit. The companion
keeps a 12-million-cycle simulator ceiling to include its numerical checks.
The original entries retain their two-million-cycle limit.

The performance failure is intentional evidence of the unmet gate. New rows
cannot inherit original-method exceptions, and historical measurements never
authorize a losing row. All original workloads and the original shrinking
exception policy remain intact. The scalar/vector gate must pass before this
checkpoint can be marked ready.

Validation used the repository container. The full fast selector
`not cocotb and not synthesis and not formal and not slow` passed with all
seven pinned submodules initialized: 4,836 passed, 2 skipped, 2,038 deselected
in 1,739.39 seconds (1,743 seconds elapsed including container startup).
The clean checkout without initialized submodules passed the same selector:
4,833 passed, 5 skipped, 2,038 deselected in 1,688.16 seconds (1,691 seconds
including startup). Full `pre-commit run --all-files` passed without fixes.
Both history policies pass, and the original paired gate passes at every
width. The companion gate rejects exactly six slower pairs per width after
all numerical programs pass. There are no RTL, original-baseline or
slower-list changes.
