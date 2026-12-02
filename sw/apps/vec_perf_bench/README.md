# Vector performance against scalar

The goal is for every complete vector kernel to finish faster than its scalar
version at VLEN 128, 256, and 512. A larger vector length or an average speedup
does not compensate for a losing pair.

Run `./scripts/frost.py cocotb vec_perf_bench_v128` (and `_v256`, `_v512`).
All runs use cached DDR and the same vector-length-agnostic program, built for
minimum VLEN 128. Use the repository container for comparable measurements.

CI checks every original-program `PAIR` row against [known_slower.json](known_slower.json), keyed
by kernel and VLEN. An unlisted pair with vector cycles greater than or equal
to scalar fails. A listed pair that now wins also fails: remove its exception
in the same change. The integer counts decide the result, even when the printed
ratio rounds to 1.000. Missing, duplicate, incorrect and malformed rows fail.

The corrected [baseline](baseline.json), measured on 2026-11-30 with one
shared compiled measurement function, records 53 workloads at each width on
main. It initially loses 43, 38 and 37 pairs at VLEN 128, 256 and 512:
118 of 159 total. These form the initial exception set; the list may only
shrink from this baseline. The earlier measurements with an asymmetric counter
spill are superseded. Retain the corrected historical counts and workload
coverage when adding future cases. A new workload must pass without adding
an exception. The baseline stores only the per-width counts consumed by the gate.

The list currently retains 117 pairs: 43, 38 and 36 at the three widths.
After a later main merge, `memset_256` at VLEN 512 measured 150 vector cycles
against 152 scalar cycles and left the list. The historical baseline is unchanged.

The fast suite compares the list with the PR base or push predecessor. CI
fetches that history and supplies `FROST_VEC_PERF_BASE`; local checks default
to `origin/main`. An unavailable base is an error. To check explicitly, run
`./scripts/frost.py run python3 tests/vector_perf.py check-list --base-ref origin/main`.
Saved UART output can be checked with `check-log --vlen 128 <log>` instead.

All widths run in the Vector programs, scalar comparisons CI shard. This shard
runs on the BRAM matrix axis, with the program forced into cached DDR. The
DDR axis skips the duplicate. The shard uses the normal simulator build with
coverage collection disabled to bound its runtime.
Each run has a two-million-cycle limit. The comparisons pin DDR latency to
80 cycles, jitter and response reordering to zero, and the cocotb seed to 1.
For comparable cycle counts the performance entries use default zero register
initialization, matching the archived measurements. They disable startup sweeps
and override the job's randomized startup setting: even a fixed random seed changes scalar costs
enough to reverse narrow wins. Optional CSV capture is off in CI.

The original instruction probes remain: four-element `vadd` at m1/m4/m8,
independent and dependent adds, engine/memory overlap, integer multiply/MAC,
reductions, and vector-to-scalar results. They report cycles per operation and
have no scalar kernel counterpart. The original i32 dots and m1 copy also
retain their `BENCH` output for comparison with earlier reports.

The `PAIR` rows compare complete kernels. They cover signed, unsigned, mixed,
and wrapping integer dots; FP16/32/64 dots; memory and string routines;
strided copies; integer sum and maximum; FP32 saxpy and FP64 axpy; FP32 GEMV
and small GEMM; softmax and layer normalization; popcount; and AES, GHASH,
GCM, and SHA-256. The string, dot, and crypto routines use the implementations
from `vec_string`, `vec_dot_int`, `vec_dot_fp`, and `vec_crypto`. The performance
suite calls these kernels directly; their exhaustive correctness programs
remain separate.

Scalar C is compiled at `-O2`, with automatic vectorization disabled and no
forced loop unrolling. Its inputs and accumulators are ordinary objects, not volatile
references. The explicit fused FP kernels use fused operations on both sides;
ordered dots preserve their ordered accumulation. The original hand-written
scalar loops are retained only in the historical instruction benchmark section.
The ordinary memcpy and memset baselines call the repository C library,
including its word-copy paths. Memmove uses the library's byte-wise scalar
version, and memcmp an inline byte-wise loop with the same algorithm as the
library's; the memmove sample uses non-overlapping buffers.
Both m1 and m8 copies also have a paired 64-bit scalar loop, so byte-at-a-time references cannot hide their overhead.
The scalar half-precision baseline uses Zfhmin conversions and single-precision
arithmetic with explicit half rounding; the scalar unit does not implement full
Zfh arithmetic. Any unexpected trap fails the whole program.

Each side warms once, then one complete call is measured with `cycle`. Both
sides call the same non-inlined measurement function, so their counter reads,
call sequence and register saves are instruction-identical. A
`fence rw,rw` before the final counter read charges both sides for completion,
including outstanding stores. UART output, poisoning, reference copying and
correctness comparisons are outside the interval. The ratio is vector cycles
divided by scalar cycles, printed to three decimals; compare the integer counts
when deciding whether a pair wins. Setup and call costs are intentionally
included. Values below 1 win; equality does not meet the strict goal.

Inputs are deterministic. Dots and elementwise operations use 64 elements;
GEMV uses 8 by 64, GEMM uses 8 by 8 by 8, and ordinary byte/string workloads
use 256 bytes (255 characters plus NUL). Empty strings, an 8-byte copy, and
first/last mismatches expose startup and early-exit costs. Crypto uses one
block or 64 bytes, with key expansion measured separately. Working sets are
warm and fit in cache. These cases do not establish streaming DDR, multi-hart,
page-boundary or all-input performance.

`softmax_poly6_f32_n64` uses max subtraction, a degree-six exponential
polynomial on [-1, 0], sum and normalization. Both maximum reductions start
from the first input; the sample has a maximum below -1 to exercise that rule.
It measures a specified small-model approximation, not a general-purpose `expf`. Layer normalization computes mean,
population variance, epsilon 1e-5, reciprocal square root, scale 0.75 and bias
0.125. Their scalar/vector outputs must agree within 1e-5 times (1 + absolute
reference value). Other cases use exact comparisons; dyadic FP inputs make
the reordered dot/GEMM results exact for these inputs. The full FP correctness
program separately tests arbitrary rounding-sensitive data.

For service analysis set `FROST_VEC_PERF_TRACE` to a CSV output path. The
recorder binds named signals in the vector unit, engine, integer/FP executors,
head MMU, VMU, ROB and scalar queues. `sscratch` contains twice the row ID for
scalar samples, twice the ID plus one for vector samples, and zero otherwise.
The markers enclose the counter reads and contribute a small number of extra
trace cycles, excluded from printed kernel cycles and counted per window.
Stage occupancy can overlap; do not sum raw occupancies as if they were disjoint latency.

## Additional FP software methods

Run `./scripts/frost.py cocotb vec_perf_bench_shapes_v128` (and `_v256`,
`_v512`) for six additional `PAIR` rows. The companion executable builds
from this directory's scalar functions and `bench.c`, with the same options,
warmup, counter reads and completion fence. Its separate image preserves the
original executable's layout and all 53 original method rows. The two images
are compared separately against their own same-run scalar references.
Together they measure 59 methods per width, or 177 pairs across the three widths.

| Method suffix | Kernel | Numerical contract |
| --- | --- | --- |
| `_tile4` | `gemm_f32_8x8x8` | Bit-exact against scalar, including arbitrary inputs: retain k=0..7 FMA order for each output. |
| `_tile4` | `gemv_f32_8x64` | Bit-exact against scalar on the benchmark's dyadic inputs; arbitrary inputs retain the original m1 lane FMA sequence and final ordered lane sum. |
| `_hoist` | `softmax_poly6_f32_n64` | The same six Horner FMAs per element; five reusable coefficient vectors initialized once. Relative-plus-absolute tolerance `1e-5 * (1 + abs(reference))`. |
| `_group16` | `softmax_poly6_f32_n64` | Hoisted Horner with 16 logical elements: m4/m2/m1 at VLEN128/256/512. The same `1e-5` output tolerance permits unordered-sum association changes. |
| `_hoist` | `layernorm_f32_n64` | Hoisted bias, with the result accumulated into x so the bias stays reusable. The same `1e-5` output tolerance. |
| `_group16` | `layernorm_f32_n64` | Hoisted bias with the same 16-element logical group and `1e-5` output tolerance. |

GEMM reads each B slice once for four rows: 32/16/16 vector loads at the
three widths, with four consecutive independent FMAs. GEMV reads one x
strip and four matrix strips per tile: 160/80/40 vector loads, or 2560 input
bytes. It keeps four accumulators live across k strips, including undisturbed
tails. Neither method splits a row's recurrence into new partial sums.
The polynomial uses aligned coefficient groups, x and y in 28 registers at
m4, plus separate m1 reduction seeds. No second polynomial tile is live.

The fixed-n64 entry points keep loop bounds and division by 64 constant.
General-length entry points also check empty inputs, short lengths and tails.
After measuring, the companion checks cancellation, subnormals, signed zeros,
rounding-sensitive data in all five rounding modes, and NaN/infinity cases.
GEMV uses an independent scalar lane-order model and the original dot method;
GEMM uses the existing scalar kernel. Both normalization methods check scalar
outputs and destination guards, including lengths 0/1/3/17/63/64/65. The
m1 hoisted methods also check exact agreement with the original methods on
the benchmark inputs. No exceptional-value throughput claim is made.

[shapes.json](shapes.json) registers the six methods, their scalar reference
kernels and measured counts at every VLEN. Every new row must strictly beat
its same-run scalar reference. An original method's exception cannot authorize
a new losing row, and recording measurements does not add an exception.
The recorded counts are immutable historical evidence, like the original
baseline; the gate always compares the actual same-run integer counts. History
checks retain every method, scalar reference and initial measurement.
The original method remains measured, with its original exception until that
row itself wins. See the measurement report for the checkpoint's gate status.

Check the companion policy with
`./scripts/frost.py run python3 tests/vector_perf_shapes.py check-list --base-ref origin/main`,
or a saved run with `check-log --vlen 128 <log>`.
The companion widths run once on the BRAM matrix axis in the separate
Vector programs, FP software shapes VLEN128/256/512 shards, forced into cached DDR with the
same fixed memory/start settings and coverage disabled. The simulator limit
includes the numerical checks. Measured results and CI allowances are recorded
in [SHAPES.md](SHAPES.md).
