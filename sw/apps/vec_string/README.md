# Vector string and memory routines

Include `string_rvv.h` to use the inline entries checked by the correctness
program. The paired performance benchmark shares their bulk implementations. `memcmp_rvv`, `strlen_rvv`, `strchr_rvv`,
and `strcpy_rvv` check the first byte inline, before a call or vector setup.
A zero-length `memcmp_rvv` reads neither pointer. Comparisons and `strchr_rvv`'s
search argument use unsigned bytes; `strchr_rvv(s, 0)` returns the terminator.
`strcpy_rvv` returns the original destination and copies exactly through NUL.

The bulk entries assume the first-byte checks succeeded. The original callable
assembly symbols also perform those checks, preserving calls from assembly
or C code that does not include the header. `memset_rvv` and backward
overlapping `memmove_rvv` use e8/m8 vector loops. `memcpy_rvv` (and forward
`memmove_rvv`) uses 64-bit word copies for naturally aligned 8-to-64-byte
inputs. Aligned copies of 256 bytes or more reserve 128 bytes for the word
tail and round the vector prefix down to a multiple of 64 bytes. A 128-byte prefix
uses one e8/m8 strip before checking whether the tail can use 64-bit words.
Larger aligned prefixes issue each e8/m8 load and store before advancing the
pointers. After the aligned word tail, a remainder of one to seven bytes
uses scalar byte copies. Longer remainders use the short word-copy loop
(with any trailing 1 to 7 bytes handled by the byte-vector loop). The
byte-vector loop handles other lengths and unaligned ranges that cannot use
the fixed prefix. The assembly labels the shared bulk and remainder paths
with local ELF function symbols for profiling and disassembly.

For two eight-byte-aligned, non-overlapping buffers of exactly 256 bytes,
`memcpy_m8_aligned_256_rvv` can start the first load without checking the
length or the addresses. It copies sixteen doublewords at e64/m8, then
copies the second half in pairs of scalar doublewords. The 128-byte vector
strip fits at every supported VLEN. Call `memcpy_rvv` or the explicit
`memcpy_m8_rvv` entry for arbitrary lengths and alignments.

The length and search routines first align their input with byte reads, then
probe eleven naturally aligned 64-bit words. Zbb byte masks locate the first
NUL or search byte. Each aligned word lies within one page, so a string ending
at a mapped page's last byte does not read into the following page. The word
probes cover every string through 80 characters, including its terminator,
before vector configuration.

The copy routine uses the same word probes when both pointers are naturally
aligned. It stores a whole word only after proving that every byte is nonzero.
The final word is copied a byte at a time through the byte before NUL, and the
front end stores the terminator. Other alignments use byte reads and stores
through position 80 before vector setup. The shared body remains in
`string_copy.inc`, used by both the inline and callable entries.

Longer strings enter a bounded fault-only-first strip that completes the first
128 bytes; subsequent strips request 128 bytes at e8/m8. These bounds do not
grow with VLEN. The scan reads `vl` only when advancing past a strip without a
match. The benchmark retains its first-byte checks and keeps each comparison,
first-character search, empty-length, and copy return within one 64-byte fetch
line. Its length callback publishes zero before reading the separate input
buffer. Its search callback keeps the first-hit store and return in that line.

Aligned `memcmp_rvv` bulk calls compare short whole words with scalar loads
and retain an unrolled 256-byte word prefix for longer inputs. Remaining whole
words use vectors. Zbb `ctz` locates the first different unsigned byte within a
word. Unaligned inputs through 80 bytes use bounded byte comparisons; longer
unaligned inputs use the byte vector path. No comparison load exceeds the
supplied count.

Run the `vec_string_v128`, `vec_string_v256`, and `vec_string_v512` cocotb
entries through the repository container. The quick selection retains directed
first-byte, unsigned-character, alignment, strip-boundary, zero-length, and
callable-entry checks. Every overlap checks both the returned destination
and the bytes. All sections must finish without traps, including those before
the page-end cases. Each registered `vec_string_<part>_v<width>` sweep also
checks the UART case signature and counts against the selected length,
offset, source and direction grid. See the [disposable controls](../vec_perf_bench/README.md#executable-result-checks).
The Spike reference suite also runs each build at its
own VLEN and the VLEN-128 executable at both wider widths.

Recorded comparisons

The earlier [recorded counts](performance.json) retain all 53 benchmark rows and all
15 string/memory pairs at VLEN 128, 256, and 512. One frozen executable per
phase runs unchanged at all widths. Every original non-string address and
size matches the reference image, and the checked non-string kernel bodies retain
their instruction bytes. No longer string/memory vector count increases, and
no other row becomes a loss or a tie after a strict reference win.

The shared control image contains both implementations, shared buffers and
scalar references, and the original measurement function. Each case and
version boots separately and receives its selection over UART. Callbacks and
assembly entries use 64-byte alignment for both versions. All scalar controls
match exactly, and every candidate vector count is at most its reference
count. Unchanged memory routines share one callback pointer.

The recovered rows below show vector/scalar cycles. That comparison removed nine pairs from the
exception list, reducing it from 114 to 105.

| Kernel | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| `memcmp_first_256` | 40/49 | 40/49 | 40/49 |
| `strlen_empty` | 40/44 | 40/44 | 40/44 |
| `strcpy_empty` | 33/42 | 33/42 | 33/42 |

Short-input CI coverage

The [performance benchmark](../vec_perf_bench/README.md) now gates 24 short
rows at each VLEN: `strlen`, `strcpy`, search miss/first/last hit, and comparison
equal/first/last mismatch at lengths 16, 32 and 64. Each must strictly beat
scalar without an exception. The [schema 3 baseline](../vec_perf_bench/baseline.json)
records warmed measurements for the short-input rows and the original roster.
The new runner and its names live after the string code, preserving original
non-string addresses, sizes and function bodies.

A seven-byte prefix previously admitted these inputs to a 120-byte
fault-only-first load. Word probes and bounded byte comparisons now handle
them before vector setup. The first-character search return stays
within the callback's first 64-byte fetch line. Both comparison operands are
zero-extended unsigned bytes before the full-register branch.

The earlier [short-input counts](short_performance.json) remain an archive of
the scratch comparison that identified the slowdown. Its `strchr_first_16`
49/48 result predates the return-path correction and the new CI roster.
The full benchmark includes `strchr_first_16` and `memcmp_first_256` at
each VLEN. Its gate compares the vector and scalar cycle counts from the
current run.
