# Vector performance against scalar

The goal is for every complete vector kernel to finish faster than its scalar
version at VLEN 128, 256 and 512. Each width is checked separately.

Run `./scripts/frost.py cocotb vec_perf_bench_v128` and the corresponding
`_v256` and `_v512` entries. They use cached DDR and one identical executable,
built for minimum VLEN 128.

The program emits 81 `PAIR` rows and 79 `VARIANT` rows at each width. The
original 53 pairs, four grouped methods and all 24 admitted short-string
workloads are strict comparisons. Nine additional memory crossover workloads
remain measured alternatives. Overlapping workloads appear once, under their
existing names.

Every row requires a correct result, valid integer counts and ratio, a unique
consecutive ID, and the expected name and width. Missing variants fail too.
Five wrapping methods also require strict wins:
`dot_i8_acc2_m2_n64`, `dot_i8_acc2_m4_n64`, `dot_i16_acc2_m4_n64`,
`dot_i8_acc2_m8_n64` and `dot_i16_acc2_m8_n64`. They retain their `VARIANT`
labels and cannot use exceptions. The other 74 variants report experimental
methods without replacing strict workloads.

CI rejects an unlisted ordinary loss or tie. A listed pair that wins fails
until its exception is removed. A new ordinary workload must win without
adding an exception. The original `strlen_empty`, `strcpy_empty` and
`memcmp_first_256` rows and all 24 short-string rows retain main's strict
comparison.

The additional `memcpy`, `memmove` and `memset` rows at 16, 32 and 64 bytes
report cycle counts without a performance requirement. Their names, results,
ratios and complete coverage are still checked. They cannot enter the
exception list or relax any admitted string comparison. Future strict
workloads must win without adding exceptions.

The earlier 2026-11-30 schema-2 baseline (measured with a single untimed call
before one timed sample) recorded 53 workloads at each width and initially lost
43, 38 and 37 pairs (118 of 159), later adding 24 short string workloads. Those
single-warmup schema-2 counts are superseded by the warmed schema-3 [baseline](baseline.json),
which preserves full workload coverage across all 77 workloads at each width.

The warmed [baseline](baseline.json) (schema version 3) re-measures all 77
workloads at each width with predictor and cache warming before timed samples.
In the historical warmed comparison, the exception list dropped
`dot_su8_n64` (`349` vs `309`) and `dot_u8_n64` (`350` vs `311`) at VLEN 128
and `dot_i32_vmacc_n64` (`344` vs `342`) and
`dot_i32_wrap_n64` (`344` vs `340`) at VLEN 512, while `dot_i8_n64` at VLEN 128
(`286` vs `309`), `memcpy_m8_word_256` at VLEN 256 (`168` vs `169`) and VLEN
512 (`168` vs `169`), and `dot_i32_n64` (`290` vs `365`) and
`dot_i32_vwmacc_n64` (`290` vs `349`) at VLEN 512 moved into the losing set once
cold scalar penalties were removed. In that comparison, warmed
`memset_256` beat scalar at all three widths with the
vector memory pipeline (`128` vs `115` at VLEN 256 and `128` vs `113` at VLEN
512 on main; pipelined sector production with streaming store gather removes
`memset_256` at VLEN 128 as well).

The [baseline](baseline.json) retains the 53 original workloads and the
24 short-string workloads admitted with strict wins under the warmed schema-3
snapshot. The [known-slower list](known_slower.json) gives the current
exceptions at each VLEN. The list can only shrink against that baseline.
Remove an exception in the change that makes the vector workload beat scalar.
The six remaining exceptions cover `memcpy_m1_word_256` and
`popcount_u64_n64` at VLEN 128, 256 and 512.
The instruction probe for the generic m1 byte loop remains separate
from the fixed-size comparison with the scalar word copy.

At VLEN 256 the four-cycle FP64 ordered adder recovers
`dot_f64_ord_n64`. In warmed simulation its vector time fell from
504 cycles to 441 against 487 scalar.

At VLEN 128, starting alignment when a load reply arrives recovers
`gemv_f32_8x64`. In warmed simulation its vector time fell from 3,601
cycles to 3,473 against 3,563 scalar. Writing element zero directly
from a scalar had recovered `dot_f64_fma_n64` at VLEN 256 with 472
vector cycles against 480 scalar. Starting short aligned loads at
allocation recovered three pairs. In that simulation at VLEN 128, `dot_f32_ord_n64` took 455 vector cycles against
487 scalar and `dot_f32_fma_n64` took 476 against 480. At VLEN 256,
`dot_i32_vwmacc_n64` took 285 against 289.

With the vector floating-point datapath and the vector memory changes
(overlapped admission, load-to-store forwarding, and pipelined sector
production with streaming store gather), cached-sector runs recovered
additional pairs. Reusing ordinary decode across aligned operand registers
and overlapping admission recovers
`dot_i8_n64` at VLEN 128 (267 vector cycles against 286 scalar) and
`dot_f32_ord_n64` at VLEN 512 (486 against 487). Streaming whole-register
moves through the group ALU recovers `layernorm_f32_n64` at VLEN 512
(1,545 vector cycles against 1,614 scalar). Continuous integer multiply
and reduction feed recovers `dot_i32_wrap_n64` and `dot_i32_vmacc_n64`
at VLEN 128 and 256. Both beat 287 scalar cycles at each width. Widening
`saxpy_v` to vector-length-agnostic e32/m8 strips with alternating
`v0`/`v8` and `v16`/`v24` register groups in `.vstr_early.fp.saxpy`
(preserving the original `.text` layout) recovers `saxpy_f32_n64` across
all three widths (`274`, `288`, and `272` vector cycles against `364`
scalar at VLEN 128, 256, and 512). Enabling early retired vector loads
(`FROST_VEC_EARLY_LOAD`),
stride-8 word load spans (`FROST_VEC_STRIDE_SPAN`), and faster memory
context turnaround (`FROST_VEC_FAST_TURN`) by default recovers 14 more
pairs: `dot_i16_wrap_n64` at VLEN 128; `dot_i32_n64`, `dot_i32_vwmul_n64`,
`dot_f32_fma_n64`, `sum_i32_n64`, `max_i32_n64` and `gemv_f32_8x64` at
VLEN 256; and `dot_i32_n64`, `dot_i32_vwmul_n64`, `dot_i32_vwmacc_n64`,
`dot_f64_fma_n64`, `sum_i32_n64`, `max_i32_n64` and `stride2_i32_n64` at
VLEN 512. Widening the integer reduction pipeline to 128/256 bits with SEW
early exit further accelerates `sum_i32_n64` and `max_i32_n64`.
Widening `sum_v` and
`max_v` to dual 32-word e32/m8 strips, `stride_v` to e32/m8 (disjoint
register groups at VLEN 128), and `mac_i16_v` to a single e16/m8 strip,
together with an aligned 256-byte prefix in `set_v` and store-before-load
first-byte hit handling in `strchr_v`, recovers `sum_i32_n64`,
`max_i32_n64`, and `stride2_i32_n64` at VLEN 128 and `stride2_i32_n64`
at VLEN 256. The FP sum unit recovers `dot_f32_ord_n64` at VLEN 256 and
`dot_f64_ord_n64` at VLEN 512. The unordered sum path also recovers
`layernorm_f32_n64` at VLEN 256.
Sector runs recover
`strlen_255`, `strcpy_255`, `strchr_miss_255` and `strchr_last_255` at every
VLEN. The earlier pipeline also dropped `memset_256` at VLEN 128 beyond the
prior vector floating-point and integer recoveries.
[added_pairs.json](added_pairs.json) retains the 34 additional workloads and
their historical counts. Where main subsequently admitted an overlapping
workload, its strict baseline takes precedence while both historical
records remain unchanged. Its nine additional memory probes are classified
as variants; all other added workloads remain strict. This cannot authorize
a new exception or relax a strict string comparison. Additional exception
files are forbidden.
[variants.json](variants.json) retains all experimental coverage and permits
promotion into strict coverage.

CI supplies the PR base or push predecessor through `FROST_VEC_PERF_BASE`;
local checks default to `origin/main`. Missing history fails. Run
`./scripts/frost.py run python3 tests/vector_perf.py check-list --base-ref origin/main`
to check the ratchet, or `check-log --vlen 128 <log>` to check saved UART output.
For both this benchmark and the shape benchmark, save the program output
through its single final `<<PASS>>` line. A final line ending is optional.
A failure marker, a nonzero failure count in the firmware summary or any
further output invalidates the capture.

All widths run in the regular Vector programs, scalar comparisons job, once
on its BRAM matrix axis with the program forced into cached DDR. The DDR
axis skips the duplicate. Coverage collection and startup sweeps are disabled.
DDR latency is 80 cycles, jitter and response reordering are zero, and the
cocotb seed is 1. Default zero register initialization keeps the samples
comparable. Because each width shares its 4-thread simulator configuration with
the corresponding `vec_perf_bench_shapes_v*` shard, CI builds (or restores) all
three models once in `build-sim-models` and downloads them into the job.
Per-width watchdogs and execution allowances are recorded in the
registry and CI budget fixture.

The instruction probes report four-element `vadd` at m1/m4/m8, independent
and dependent adds, engine/memory overlap, integer multiply/MAC, reductions,
and vector-to-scalar results. They have no scalar kernel counterpart. The
original i32 dots and m1 copy retain their `BENCH` output. Each probe saves
all active results after the final counter read. The overlap probe includes
both sums and the loaded words. The 64 signed products sum to 8031192467,
with the wrapping implementation compared modulo 2^32. Each timed copy
starts with the bitwise complement of its source and checks all 256 bytes.
The legacy memory intervals have no completion fence before the final counter
read, so posted stores may still await acknowledgement when the interval ends.
Use the fenced `PAIR` rows below to compare complete-call costs.

The paired rows cover integer and FP dots, memory and strings, strided
copies, integer sum and maximum, FP32 saxpy and FP64 axpy, FP32 GEMV and GEMM,
softmax and layer normalization, popcount, AES, GHASH, GCM and SHA-256. They
link the shared implementations from `vec_string`, `vec_dot_int`,
`vec_dot_fp` and `vec_crypto`. The fixed 256-byte m8 copy calls
`memcpy_m8_aligned_256_rvv` from `vec_string`. Both arrays are aligned, so
the callback issues a 128-byte e64/m8 load and store without a size or
alignment test. It copies the remaining 128 bytes in pairs of scalar
doublewords. The ordinary copy and forward move keep the variable-length
path. String callbacks can handle the first byte locally and then call
the shared bulk entries.
`vec_string_sweep` separately checks the shared string routines.

The registered DDR image measures `memcpy_m8_word_256` at eight matched
entry offsets modulo 64 bytes. Offsets 0 through 56 in steps of eight
sample one whole line. Each position gets the same
scalar word loop, vector copy, warmups, destination preparation, checks
and completion fence. A wrong offset or any bad sample fails the row.
The reported scalar and vector counts are the **sums** of the best
samples at each position. Comparing these sums tests the means without
rounding. Divide each count by 8 to compare with the historical single-call
baseline. All other rows and the standalone BRAM build keep single-call
counts.

Scalar C uses `-O2` with automatic vectorization and forced loop unrolling
disabled. Inputs and accumulators are ordinary objects. Both sides use fused
operations for explicit fused FP methods; ordered dots preserve sequential
rounding. Ordinary memcpy and memset call the repository scalar library,
including its word paths. Memmove uses its byte loop on separate buffers;
memcmp uses an inline unsigned byte loop. The m1 and m8 copies also compare
with a 64-bit scalar copy. The half scalar reference uses Zfhmin conversions
and explicit half rounding. Unexpected traps fail the program.

Each side runs untimed warmup calls at a shared indirect call site to prime
cache lines, indirect targets and branch history. The first call determines
the warmup and sample counts. For a first call shorter than 1,024 cycles the
benchmark keeps the smaller of two timed samples. Longer calls use one
timed sample. Both `PAIR` and `VARIANT` keep the first scalar warm-up
result as a reference. Every timed scalar call must reproduce it exactly.
Each timed vector call checks every byte or every FP lane against that
reference using the workload's tolerance. Preparation writes the complement
of the reference for exact results and NaNs for tolerant results. Only a
checked result can supply the minimum. Any failed sample fails the row,
even when a later sample is correct.

Both sides call the same non-inlined measurement function, so their counter reads,
call sequence and register saves are instruction-identical. A
`fence rw,rw` before the final counter read charges both sides for completion,
including outstanding stores. UART output, poisoning, reference copying and
correctness comparisons are outside the interval. The printed ratio is vector
cycles divided by scalar cycles, rounded to three decimals; the gate compares
integer counts. Setup and call costs are included, and equality fails a strict
comparison.

The stride-two copy uses e32/m8 for all 64 elements: a single strip at
VLEN 256 and 512, and two strips with disjoint register groups at VLEN
128. The wrapping 16-bit dot product (`dot_i16_wrap_n64`) uses a single
e16/m8 strip across all 64 elements (`vmul.vv` followed by `vredsum.vs`
and zero-extension to 16 bits).

The 64-element integer sum and signed maximum each load two 32-word
halves into disjoint e32/m8 groups. A single configuration covers both
halves at every supported VLEN. The second reduction takes the first
result as its seed. The sum wraps modulo 2^32 and the maximum uses the
first input as the initial seed.

For the aligned 256-byte fill, the callback writes an unrolled 256-byte
doubleword prefix before vector admission (matching the medium-size
prefix in `memcmp_rvv_bulk`) and tail-calls `memset_rvv` for any
remaining bytes or shorter lengths. The shorter memory probes use the
shared `memset_rvv` loop. The search callback starts the first-byte hit
store before the input load, returns directly on a hit, and checks for
NUL before the bulk search on other inputs.

The DDR linker keeps the string fast paths in `.text.vstr_early`.
Additional kernels, callbacks and constants occupy
`.text.vperf_extra` and `.text.vdot_acc2`. The added workload driver runs
after the admitted rows. The i16 and i64 dots and the half and double
FMA entries can call appended bodies before it. Their instruction traces
can affect later cache and predictor state even when every string
instruction retains its address.
Both row kinds use the same compiled measurement function. Linker assertions
leave at least 64 KiB of stack. The sum, maximum, stride, wrapping
16-bit dot, fill, double AXPY, popcount, m1 copy and normalization
callbacks occupy `.vperf_short` in `.text.vdot_acc2`. The matched word
loops, m8 copies, address tables and driver follow them. Use
`python3 sw/apps/vec_perf_bench/check_layout.py reference.elf candidate.elf`
to verify callback placement, retained entry slots and unrelated code.
For comparisons that also freeze the whole string section use
`python3 sw/apps/vec_perf_bench/check_layout.py --main-layout reference.elf candidate.elf`.
It checks every original slot's address and size, including the retained
callback aliases, and compares the original string, scalar callback and
measurement instructions. In the paired driver it checks the address
loads for relocated vector callbacks. For the matched m8 comparison it
also checks the address of the scalar table and the call target. The m1
comparison still uses the original scalar callback.

Inputs are deterministic. Ordinary dots and elementwise operations use 64
elements; GEMV is 8 by 64 and GEMM is 8 by 8 by 8. Ordinary memory workloads
use 256 bytes, and strings use 255 characters plus NUL. Empty strings, an
8-byte copy and first/last mismatches expose startup costs. Crossover memory
rows operate on exactly 16, 32 or 64 bytes. String suffixes count non-NUL
characters: `strcpy_16` copies 17 bytes. Crypto uses one block or 64 bytes,
with key expansion measured separately. Warm cache-resident cases do not
establish streaming, translated-memory or all-input performance.

`softmax_poly6_f32_n64` subtracts the maximum, evaluates a degree-six
exponential polynomial on [-1, 0], then sums and normalizes. Both maximum
reductions start from the actual first input. This measures a specified
approximation. Layer normalization uses the population variance, epsilon
1e-5, reciprocal square root, scale 0.75 and bias 0.125. These two kernels
allow error <= 1e-5 times (1 + absolute reference value). Other pairs compare
exactly; their dyadic FP inputs make reordered dot/GEMM results exact.
Separate FP correctness tests include rounding-sensitive data.

The ordered FP64 dot uses one e64/m8 setting for strips of 16 doubles.
Only a partial final strip needs another length setting. Each ordered
reduction starts with the previous strip's result. The fused
method loads two banks of four registers per input, then feeds each
register to the original m1 accumulator in order. Short inputs and
remaining elements use tail-undisturbed m1 operations. The per-lane
rounding sequence stays the same across the transition.
Layer normalization keeps four 16-element groups in registers across
both reductions. It reuses the centered values when computing the
variance and scaling each result.

Grouped methods use m2/m4/m8 elementwise operations and wrapping dots, m2/m4
widening dots with m4/m8 destinations, and m2/m4/m8 ordered FP dots. Widening
beyond m4 would exceed EMUL. Integer reductions and wrapping accumulations
use independent sums; full strips reuse vtype until the final tail. Ordered
multiply/reduce rows retain their numerical order. Separately named
`dot_f*_acc2_*` and `dot_f16_wacc2_*` methods permit reassociation: they
alternate strips between lane accumulators, add those vectors, then reduce
active lanes in order from +0. Conversion variants keep one accumulator when
m4 exhausts the register file.

The two signed i32 multiply/reduce kernels use e32/m4 and e64/m8.
Both i64 methods use e64/m8 with low products and a wrapping sum.
For 64 elements the first strip uses 16 lanes at each width. Two
independent scalar sums cover the other 48 words while the vector
unit reduces the first strip. Combining the three sums preserves
the low 64 bits. Other lengths use strip mining.

The paired FP64 AXPY processes 16 elements at each width
in one vector group. Unrolled scalar instructions finish the other
elements. Both paths use a fused multiply-add. Scalar work starts
away from the last line of the vector transfer and returns to
the adjacent elements at the end.

Popcount uses four, two or one e64/m8 groups and counts in place
with Zvbb `vcpop.v`.
The m1 copy reuses one e8/m1 setting for all 256 bytes and loads
four registers before storing them. Each pass visits 64-byte blocks
in order 1, 3, 0, 2. Within a pass, successive loads and successive
stores use distinct 32-byte sectors at all offsets. Both callbacks use vector
instructions for all their data transfers and operations.

The following mixed rows beat separate fully unrolled scalar controls
in the warmed, aligned simulation. Counts are simulated cycles in
VLEN 128/256/512 order. The usual scalar callbacks and the gate
remain unchanged. The controls unroll 32 pairs of elements with
four loads per pair, followed by two multiplies and two running sums
for the dots, or two fused operations and two stores for AXPY.

| Mixed row | Mixed cycles | Usual scalar cycles | Unrolled scalar cycles |
| --- | --- | --- | --- |
| `dot_i64_n64` | 166 | 259 | 176 |
| `dot_i64_wrap_n64` | 165 | 259 | 168 |
| `axpy_f64_n64` | 282/289/288 | 356 | 298 |

The `dot_i32_vwmacc_n64` pair uses `dot_i32_rvv_vwmacc`, which clears
and reduces all e64/m8 lanes. The e32/m4 strips have the same VLMAX,
and a short final strip preserves partial sums in the inactive lanes.
An empty input returns zero.
[`vec_dot_int`](../vec_dot_int/main.c) checks single calls against a scalar
sum with seeded accumulator lanes and entry VL set to zero, one or VLMAX.
These checks run separately from the warmed measurements.

The u8, su8 and i16 widening dots use m4 inputs and m8 products, reduced into
32-bit (u8/su8) or 64-bit (i16) seeds without narrowing a partial sum; `dot_u8`
and `dot_su8` keep their original 58-byte slots in the DDR benchmark. The
wrapping `dot_i32_vmacc` and `dot_i32_rvv_vmacc` kernels accumulate e32/m8
lanes with `vmacc.vv`, overlap `vmv.v.i` reduction seed initialization with the
vector loads, and keep their original 58-byte slots in the DDR benchmark.
Wrapping alternatives retain two lane sums. Complete aligned strip pairs can use
whole-register loads; partial inputs retain bounded element loads. The larger
i16, i64, half-FMA and double-FMA implementations use the original entry
slots to dispatch to appended bodies in the DDR benchmark. Other programs
call their implementations directly. Wrapping alternatives dispatch to
bodies in `.text.vdot_acc2`, after a fixed reserve following the string section.

GEMM tiles four output rows at m2/m4 and two at m8, sharing each B strip while
preserving each output's k-order FMA chain. FP setup and coefficient
broadcasts move outside strip loops where registers permit. The m4 polynomial
rematerializes one seed per strip to avoid spills.

The string sweep covers every early offset through 80, zero and one byte,
all eight start alignments, mapped-page crossings and the final mapped byte
before inaccessible memory. It checks unsigned search/compare results,
zero-length inaccessible memory operations, and `memmove` at lengths 63,
64 and 65 across 21 displacements, including both overlap directions, equal
pointers and disjoint buffers. It checks destination guards and all seven
memset values. The reference check verifies that each case belongs to exactly
one partition. The FROST observer checks the selected partition's case count,
signature and check count on each run.

For service analysis, `FROST_VEC_PERF_TRACE` enables CSV recording from the
vector unit, engine, executors, VMU, ROB and scalar queues. `sscratch` holds
twice the row ID for scalar and twice the ID plus one for vector, and zero
outside a sample. `FROST_VEC_PERF_TRACE_MARKERS` limits the capture to selected
windows. Marker overhead is excluded from the printed counts. Occupancies
can overlap and should not be added as disjoint latency.

## Additional FP software methods

Run `./scripts/frost.py cocotb vec_perf_bench_shapes_v128` (and `_v256`,
`_v512`) for the two retained FP method `PAIR` rows (`gemm_f32_8x8x8_tile4`
and `softmax_poly6_f32_n64_group16`) and their 1,025 rounding-mode and tail
numerical checks. The companion executable builds from this directory's scalar
functions and `bench.c`, with the same options, warmup, counter reads and
completion fence. The same two vector kernels (`gemm_f32_tile4` and
`softmax_f32_group16_n64`) also serve as the vector implementations (`gemm_v` and
`softmax_v`) of `gemm_f32_8x8x8` and `softmax_poly6_f32_n64` in `vec_perf_bench`
via `.vstr_early.fp`, preserving the original scalar code and addresses.

| Method suffix | Kernel | Numerical contract |
| --- | --- | --- |
| `_tile4` | `gemm_f32_8x8x8` | Bit-exact against scalar, including arbitrary inputs: retain k=0..7 FMA order for each output (`m2` at VLEN128, `m1` at VLEN256/512). |
| `_group16` | `softmax_poly6_f32_n64` | Hoisted Horner with 16 logical elements: m4/m2/m1 at VLEN128/256/512. Relative-plus-absolute tolerance `1e-5 * (1 + abs(reference))` permits unordered-sum association changes. |

GEMM reads each B slice once for four rows: 16 vector loads at all three widths
(using `m2` at VLEN128 so all eight columns fit in one strip), with four
consecutive independent FMAs and unchanged per-row recurrence order.
The softmax polynomial uses aligned coefficient groups, x and y in 28 registers
at m4, plus separate m1 reduction seeds. No second polynomial tile is live.

The fixed-n64 softmax entry point keeps loop bounds constant; the general-length
entry point checks empty inputs, short lengths and tails. After measuring, the
companion checks cancellation, subnormals, signed zeros, rounding-sensitive
data in all five rounding modes, and NaN/infinity cases. GEMM uses the existing
scalar kernel bit-exactly; softmax checks scalar outputs and destination
guards, including lengths 0/1/3/17/63/64/65. No exceptional-value throughput
claim is made.

[shapes.json](shapes.json) registers the two retained methods, their scalar
reference kernels and measured counts at every VLEN. Every companion row must
strictly beat its same-run scalar reference with no exceptions. The gate always
compares the actual same-run integer counts.

Check the companion policy with
`./scripts/frost.py run python3 tests/vector_perf_shapes.py check-list --base-ref origin/main`,
or a saved run with `check-log --vlen 128 <log>`.
The companion widths run once on the BRAM matrix axis in the separate
Vector programs, FP software shapes VLEN128/256/512 shards, forced into cached DDR with the
same fixed memory/start settings and coverage disabled, downloading their shared
4-thread models from `build-sim-models`. The simulator limit
includes the numerical checks. Method descriptions, numerical checks,
and CI allowances are recorded in [SHAPES.md](SHAPES.md).


## Executable result checks

Use `./scripts/frost.py run env PYTHONPATH=tests:verif python3 -m cocotb_tests.vector.program_controls`
to run the Spike controls. They use disposable copies of the programs to
inject traps, incorrect results, missed writes and invalid returns. The
timer fixture exercises the shared measurement code with a bad first
sample followed by a correct one, including a missing tolerant result.
Add `--shards` to select all quick string partitions and their UART
record controls instead. The normal cocotb entries always run their
checks. In particular, `vec_stream_bench_v128`, `_v256` and `_v512` check
both warm and timed outputs, all 14 timing rows and the configured width.
