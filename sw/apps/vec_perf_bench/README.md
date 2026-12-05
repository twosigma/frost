# Vector performance against scalar

The goal is for every complete vector kernel to finish faster than its scalar
version at VLEN 128, 256, and 512. A larger vector length or an average speedup
does not compensate for a losing pair.

Run `./scripts/frost.py cocotb vec_perf_bench_v128` (and `_v256`, `_v512`).
All runs use cached DDR and the same vector-length-agnostic program, built for
minimum VLEN 128. Use the repository container for comparable measurements.

CI checks every `PAIR` row against [known_slower.json](known_slower.json), keyed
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

The CI roster also includes 24 short string workloads: lengths 16, 32 and 64
for length, copy, search (miss, first and last hit), and comparison (equal,
first and last mismatch). Their admission measurements are appended to the
baseline without rewriting the original 53 rows. New baseline rows must
strictly beat scalar at every width; they cannot enlarge the exception list.

The list currently retains 77 pairs: 32, 26 and 19 at the three widths.
After a later main merge, `memset_256` at VLEN 512 measured 150 vector cycles
against 152 scalar cycles and at VLEN 256 measured 154 against 157 and left
the list. The single-group SHA-256 transfer path also removes `sha256_block_64`
at all three widths. The historical baseline is unchanged. The two signed i8
dot-product cases at VLEN 128 (`dot_i8_n64`, `dot_i8_wrap_n64`), the two i16
dot-product cases and `memcpy_256` at VLEN 256, and `add_i32_n64`,
`dot_i32_n64`, `dot_i32_vwmacc_n64`, and `memcpy_256` at VLEN 512 beat scalar
with the vector memory and reservation changes, which also remove
`memcpy_m8_word_256` at VLEN 128. Combined with the FP datapath, the
half-precision fused dot (`dot_f16_fma_n64` at VLEN 512), widening fused dot
(`dot_f16_fwma_n64` at all three widths), explicit widening dot
(`dot_f16_widen_n64` at all three widths), `gemm_f32_8x8x8` (at VLEN 256/512),
and `dot_f32_fma_n64`, `saxpy_f32_n64`, `gemv_f32_8x64`, and
`softmax_poly6_f32_n64` (at VLEN 512) also beat scalar and leave the list.
The string front ends also remove `memcmp_first_256`, `strlen_empty`, and
`strcpy_empty` at all three widths by checking the first byte before vector
configuration. Two retired memory descriptor entries, with the next memory
instruction prepared beside them, remove `dot_su8_n64` at VLEN 128 and
`gemv_f32_8x64` at VLEN 256. Load-to-store forwarding in the memory unit,
with its posted-store record, removes `memcpy_256` at VLEN 128 (185 vector
cycles against 191 scalar). Byte-range waits, under which a store sector waits
only for the load sector with its bytes, remove `memcpy_m1_word_256` at VLEN
512 (213 vector cycles against 217 scalar).

The fast suite compares the list with the PR base or push predecessor. CI
fetches that history and supplies `FROST_VEC_PERF_BASE`; local checks default
to `origin/main`. An unavailable base is an error. To check explicitly, run
`./scripts/frost.py run python3 tests/vector_perf.py check-list --base-ref origin/main`.
Saved UART output can be checked with `check-log --vlen 128 <log>` instead.

All widths run in the Vector programs, scalar comparisons CI shard. This shard
runs on the BRAM matrix axis, with the program forced into cached DDR. The
DDR axis skips the duplicate. The shard uses the normal simulator build with
coverage collection disabled to bound its runtime.
The per-width cycle limits allow 2.2 times the measured 77-row runs. The CI wall allowances in
`tests/fixtures/ci_real_program_budgets.json` also cover at least 2.2 times
the measured container runs, including fresh simulator builds.
The comparisons pin DDR latency to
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
The legacy memory intervals have no completion fence before the final counter
read, so posted stores may still await acknowledgement when the interval ends.
Use the fenced `PAIR` rows below to compare complete-call costs.

The `PAIR` rows compare complete kernels. They cover signed, unsigned, mixed,
and wrapping integer dots; FP16/32/64 dots; memory and string routines;
strided copies; integer sum and maximum; FP32 saxpy and FP64 axpy; FP32 GEMV
and small GEMM; softmax and layer normalization; popcount; and AES, GHASH,
GCM, and SHA-256. The string, dot, and crypto routines use the implementations
from `vec_string`, `vec_dot_int`, `vec_dot_fp`, and `vec_crypto`. The performance
suite uses scalar first-byte checks and shares the bulk string routines with
the correctness program. The callable assembly symbols also perform those
checks for callers without the header. Exhaustive correctness programs for
the other kernels remain separate.

The DDR benchmark linker places new string entries and callbacks in
`.text.vstr_early` after the original code and data. Original string code and
callback slots remain allocated; weak callback aliases redirect dispatch to
the new entries. All other code and data retain their original addresses,
including the global pointer, stack top, and heap bounds. The appended code
uses the bottom of the DDR stack reservation; a linker assertion leaves at
least 64 KiB for the stack. The comparison, first-character search,
empty-length, and copy return paths each fit within one 64-byte fetch line.
The short workload runner and its names follow the string code in that
section. The original workload function delegates its final return to the
new runner, preserving its address and size as well.
The length callback publishes zero before reading the separate input buffer.
The search callback computes its independent output address alongside the
input load and keeps its first-hit store and return in the same fetch line. An untimed empty search also
checks the callback's immediate-NUL path. The short cases are unrolled in the
same order as the earlier scratch measurements.

Compare a reference image and a candidate with
`python3 sw/apps/vec_perf_bench/check_layout.py main.elf candidate.elf` inside
the repository container. It checks every original non-string symbol's address
and size, the retained string slots, and the bytes of every non-string function
except string entries, their retained callback aliases, and `bench_workloads`,
whose string callback relocations and final delegation change. Retained string slots still
have to keep their reference addresses and sizes. The checker accepts a
reference that already contains the appended string section as well.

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
first/last mismatches expose startup and early-exit costs. Short cases contain
16, 32 or 64 nonzero characters followed by NUL in the same aligned buffers;
`memcmp` compares exactly the named number of bytes. Crypto uses one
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
recorder binds named signals in the vector unit, engine, integer/FP/crypto
executors, head MMU, VMU, ROB and scalar queues. Both retirement slots and the
crypto operand, arithmetic and writeback states are recorded. `sscratch`
contains twice the row ID for scalar samples, twice the ID plus one for vector
samples, and zero otherwise.
Set `FROST_VEC_PERF_TRACE_MARKERS` to a comma-separated list to restrict the
recording to selected windows, for example `152,153` for SHA-256.
The markers enclose the counter reads and contribute a small number of extra
trace cycles, excluded from printed kernel cycles and counted per window.
Stage occupancy can overlap; do not sum raw occupancies as if they were disjoint latency.

For the FP cycle breakdown, set `FROST_VEC_FP_PROFILE` to a CSV output path.
This selects the 13 FP pairs and the m1/m8 memory references. It additionally
captures the two actual `cycle` reads, lane/core valid signals, queue register
masks and scalar FP operand service. The profiler does not modify the program.
Use the matching executable disassembly and saved UART output when analyzing
it; instruction mnemonics from a different build can misclassify control work.

Analyze a saved run with:

```bash
./scripts/frost.py run python3 tests/analyze_vector_fp.py \
  --trace fp256.csv --disassembly sw/apps/vec_perf_bench/sw.S \
  --uart fp256.log --vlen 256 --output fp256.json
```

The analysis requires all FP pairs and both memory references, both sides of
each pair, consecutive cycle samples, matched lane/memory handshakes, and
counter intervals equal to the printed counts. Its disjoint occupancy buckets
and inclusive overlap counts have different meanings; see the
[FP profile](../../../docs/vector_fp_profile.md) for the accounting rules.
