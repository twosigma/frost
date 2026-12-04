# Vector performance against scalar

The goal is for every complete vector kernel to finish faster than its scalar
version at VLEN 128, 256, and 512. A larger vector length or an average speedup
does not compensate for a losing pair.

Run `./scripts/frost.py cocotb vec_perf_bench_v128` (and `_v256`, `_v512`).
All runs use cached DDR and the same vector-length-agnostic program, built for
minimum VLEN 128. Use the repository wrapper for comparable measurements.

The program retains the original 53 `PAIR` workloads and adds four grouped
methods plus 30 crossover workloads: 87 `PAIR` rows per width. Another 70
`VARIANT` rows compare the remaining grouped methods with
the same scalar implementations. Every row must have a correct result, valid
counts and ratio, unique consecutive ID, and the expected name and width.
Missing variants fail too. Five wrapping methods also have strict performance
checks: `dot_i8_acc2_m2_n64`, `dot_i8_acc2_m4_n64`, `dot_i16_acc2_m4_n64`,
`dot_i8_acc2_m8_n64` and `dot_i16_acc2_m8_n64`. They keep their `VARIANT` labels
and cannot use exceptions. The other 65 methods remain exploratory, reporting
losses without creating exceptions or replacing a strict workload. A method
can graduate to `PAIR` only with strict wins at all widths.

CI applies a strict comparison to every ordinary `PAIR`: an unlisted loss or
tie fails, and a listed pair that now wins fails until its exception is removed.
A new ordinary workload must win without adding an exception.

The original `strlen_empty`, `strcpy_empty` and `memcmp_first_256` workloads
retain main's strict comparison at all three widths. None can use an exception.
The 30 additional 16/32/64-byte crossover workloads require vector cycles <=
scalar cycles + 32, giving 90 bounded comparisons. These names cannot appear
in an ordinary exception list. Other lengths and future workloads remain
strict. The current maximum overhead across all 90 bounded
comparisons is 31 cycles across VLEN 128, 256 and 512.

The frozen [baseline](baseline.json) covers 53 workloads at each width,
measured with one shared compiled boundary.
It records 118 initial losses (43/38/37). The original
[known-slower list](known_slower.json) only shrinks from those entries, including
against the immediate predecessor. The current list has 99 entries
(37/31/31 by VLEN); `sha256_block_64` left it at all three widths with the
single-group SHA-256 transfer path, and `memset_256` at VLEN 512 left it when
it measured below scalar. Recoveries leave in the same change.

[added_pairs.json](added_pairs.json) retains the additional workload coverage
and historical measurements. It authorizes no exceptions. The separate added
exception file has been removed, and the checker rejects its reintroduction.
The four grouped `PAIR` methods must win strictly. Historical counts and
coverage cannot be removed or rewritten, and strict rows cannot become
experimental rows. [variants.json](variants.json) retains the experimental
roster and allows promotion into strict coverage.
The fast suite compares the list with the PR base or push predecessor. CI
fetches that history and supplies `FROST_VEC_PERF_BASE`; local checks default
to `origin/main`. An unavailable base is an error. To check explicitly, run
`./scripts/frost.py run python3 tests/vector_perf.py check-list --base-ref origin/main`.
Saved UART output can be checked with `check-log --vlen 128 <log>` instead.

All widths run in the Vector programs, scalar comparisons CI shard. This shard
runs on the BRAM matrix axis, with the program forced into cached DDR. The
DDR axis skips the duplicate. The shard uses the normal simulator build with
coverage collection disabled to bound its runtime.
Each run has a six-million-cycle limit for the expanded roster. The comparisons pin DDR latency to
80 cycles, jitter and response reordering to zero, and the cocotb seed to 1.
For comparable cycle counts the performance entries use default zero register
initialization. They disable startup sweeps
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
least 64 KiB for the stack. The comparison, empty-length, and copy return paths each fit within one
64-byte fetch line.

Compare a reference image and a candidate with
`python3 sw/apps/vec_perf_bench/check_layout.py main.elf candidate.elf` inside
the repository container. It checks every original non-string symbol's address
and size, the retained string slots, and the bytes of every non-string function
except retained string callbacks and `bench_workloads`, whose string call relocations change.
References from before and after the string relocation are supported.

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
first/last mismatches expose startup and early-exit costs. Crossover memory
rows operate on exactly 16, 32 or 64 bytes. String row suffixes count non-NUL
characters: `strlen_16` scans 16 characters plus the terminator, and
`strcpy_16` copies 17 bytes; the analogous cases cover 32 and 64 characters. Crypto uses one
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

The grouped methods cover m2/m4/m8 elementwise work and wrapping dots, m2/m4
widening dots with m4/m8 destinations, and m2/m4/m8 ordered FP dots. Widening
beyond m4 would exceed the architectural EMUL limit. Integer reductions use
independent seeds, wrapping and widening MACs use two independent lane sums,
and full strips reuse vtype setup until the final tail. Initialization and
final reduction cover only initialized active lanes; tails preserve prior sums.
Wrapping dots seed their first two strips with products, then accumulate
alternating strips. A partial second strip starts with zeroed tail lanes;
full strips need no clearing. A single strip skips the unused second sum.
Smaller groups alternate disjoint input registers. Two complete m4 strips share whole-register input loads while both products
and accumulators remain m4. Aligned exact pairs use 64-bit transfers without
changing the packed input bits; other cases retain narrow loads. Both complete
strips must fit within the supplied input count. Exact two-strip m4 inputs and single-strip m8 inputs finish
in the retained entry space without dispatching to the larger loop.
The original 112-byte entries redirect to separate bodies. The DDR linker
reserves a fixed area after the string section for those bodies, so their
growth preserves all earlier entry and data addresses.

`dot_f*_acc2_*` and `dot_f16_wacc2_*` are separately named reassociated FMA
methods: alternate strips between two lane vectors, add the vectors lane-wise,
then reduce active lanes **in order**, starting from +0. The other original
integer loops and the m1 half FMA remove a redundant control transfer
without changing strips or arithmetic. The generic i16 widening method uses m4 input groups and m8 product
groups. Products remain signed 32-bit values and are reduced into one
64-bit seed; no partial sum is narrowed to the product width. Larger strips
remove repeated load, multiply and reduction setup while retaining the
widening multiply/reduce method and its exact result. Zba address updates
advance by twice the strip length without an intermediate shift.
Unreachable padding keeps this entry at 120 bytes so unrelated benchmark
loops keep their placement while this loop is changed. The original ordered
multiply/reduce rows retain sequential rounding; none becomes unordered. The
Zvfhmin conversion variants keep one accumulator when m4 exhausts the register
file. Standalone dot tests model each method's rounding order, including n=0/1,
VLMAX +/-1, three-strip tails, signed/overflow boundaries and randomized data.
Half tests include conversion-only scalar models of rounding-sensitive sums;
the standalone and reference FP programs also target scalar Zfhmin.

GEMM tiles four output rows at m2/m4 and two at m8, reusing each B strip while
preserving each output's k-order FMA chain. FP elementwise setup and inference
coefficient broadcasts move outside the strip loops where register capacity
permits. The m4 polynomial rematerializes one seed per strip to avoid spills;
inspection of the executable found no whole-register vector spills.

The string library keeps scalar copy/set paths through 64 bytes. Naturally
aligned accesses use bounded words; other alignments use bytes. `memset`
uses a pointer-end word loop without a length update at every store.
Aligned fills from 65 through 256 bytes use four unrolled word stores per
iteration and bounded word/byte tails. Other large fills retain e8/m8 strips.
`memcmp` returns a first-byte mismatch before dispatch. Short aligned inputs
compare bounded words; unaligned inputs through 80 bytes compare bytes.
Long aligned inputs retain a 256-byte scalar prefix before the vector path.
Zbb locates the first different unsigned byte, and no load extends beyond n.

The string scans retain main's first-byte checks, then align the input and
probe eleven naturally aligned words. Byte masks locate NUL or the search byte
before vector configuration for the measured 16/32/64 inputs. Aligned word
reads stay inside a mapped page. Copy stores a word only after proving it
contains no NUL, and copies the final word byte by byte through the terminator.
Other copy alignments use byte reads and stores through position 80.
The first fault-only-first strip completes the first 128 bytes, and later
strips request 128 bytes independently of VLEN.

The appended section contains the sweep's memory implementations before the
string wrappers and bulk routines, so changes to the string prefix keep those
memory entry addresses fixed. The original memory and string slots remain
allocated. The explicit m8 word-copy row retains its method and bypasses
scalar dispatch. Its first load/store launch before the remaining-length
branch; m1 stays m1.

The string correctness program exercises every early position through 80,
lengths zero and one, all eight start alignments, starts crossing a mapped
4-KiB boundary, the final mapped byte followed by inaccessible memory,
unsigned-character search/compare results, zero-length memory operations at
an inaccessible address, overlap at lengths 63, 64 and 65 across all tested
displacements, and destination guard bytes. Fill tests include zero, 0xff,
0x80, 0x7f, negative values and values outside the byte range. These are
correctness checks; they do not establish translated-memory throughput.

For service analysis set `FROST_VEC_PERF_TRACE` to a CSV output path. The
recorder binds named signals in the vector unit, engine, integer/FP/crypto
executors, head MMU, VMU, ROB and scalar queues. Both retirement slots and the
crypto operand, arithmetic and writeback states are recorded. `sscratch`
contains twice the row ID for scalar samples, twice the ID plus one for vector
samples, and zero otherwise.
Set `FROST_VEC_PERF_TRACE_MARKERS` to a comma-separated list to restrict the
recording to selected windows, for example `104,105` for SHA-256.
The markers enclose the counter reads and contribute a small number of extra
trace cycles, excluded from printed kernel cycles and counted per window.
Stage occupancy can overlap; do not sum raw occupancies as if they were disjoint latency.

[Merge measurements](merge_performance.json) retain all paired and method rows,
the common executable and per-width model hashes, and the layout comparison.
The three original early exits also require strict wins at every width.
