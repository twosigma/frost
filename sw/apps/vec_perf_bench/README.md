# Vector performance against scalar

The goal is for every complete vector kernel to finish faster than its scalar
version at VLEN 128, 256, and 512. A larger vector length or an average speedup
does not compensate for a losing pair.

Run `./scripts/frost.py cocotb vec_perf_bench_v128` (and `_v256`, `_v512`).
All runs use cached DDR and the same vector-length-agnostic program, built for
minimum VLEN 128. Use the repository container for comparable measurements.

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
including its word-copy paths. Both m1 and m8 copies also have a paired
64-bit scalar loop, so byte-at-a-time references cannot hide their overhead.
The scalar half-precision baseline uses Zfhmin conversions and single-precision
arithmetic with explicit half rounding; the scalar unit does not implement full
Zfh arithmetic. Any unexpected trap fails the whole program.

Each side warms once, then one complete call is measured with `cycle`. A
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
polynomial on [-1, 0], sum and normalization. It measures a specified small-model
approximation, not a general-purpose `expf`. Layer normalization computes mean,
population variance, epsilon 1e-5, reciprocal square root, scale 0.75 and bias
0.125. Their scalar/vector outputs must agree within 1e-5 times (1 + absolute
reference value). Other cases use exact comparisons; dyadic FP inputs make
the reordered dot/GEMM results exact for these inputs. The full FP correctness
program separately tests arbitrary rounding-sensitive data.

For service analysis set `FROST_VEC_PERF_TRACE` to a CSV output path. The
recorder binds named signals in the vector unit, engine, integer/FP executors,
head MMU, VMU, ROB and scalar queues. `sscratch` contains twice the row ID for
scalar samples, twice the ID plus one for vector samples, and zero otherwise.
The markers enclose the counter reads and contribute a small fixed number of
extra trace cycles, excluded from printed kernel cycles. Stage occupancy can
overlap; do not sum raw occupancies as if they were disjoint latency.
