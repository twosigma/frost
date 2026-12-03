# Vector string and memory routines

Include `string_rvv.h` to use the inline entries checked by the correctness
program. The paired performance benchmark shares their bulk implementations. `memcmp_rvv`, `strlen_rvv`, `strchr_rvv`,
and `strcpy_rvv` check the first byte inline, before a call or vector setup.
A zero-length `memcmp_rvv` reads neither pointer. Comparisons and `strchr_rvv`'s
search argument use unsigned bytes; `strchr_rvv(s, 0)` returns the terminator.
`strcpy_rvv` returns the original destination and copies exactly through NUL.

The bulk entries assume the first-byte checks succeeded. The original callable
assembly symbols also perform those checks, preserving calls from assembly
or C code that does not include the header. Memory-copy, fill, and move entries
retain their existing vector loops.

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
empty-length, and copy return within one 64-byte fetch line. Its length callback publishes zero before checking for bulk work.

Aligned `memcmp_rvv` bulk calls compare short whole words with scalar loads
and retain an unrolled 256-byte word prefix for longer inputs. Remaining whole
words use vectors. Zbb `ctz` locates the first different unsigned byte within a
word. Unaligned inputs through 80 bytes use bounded byte comparisons; longer
unaligned inputs use the byte vector path. No comparison load exceeds the
supplied count.

Run the `vec_string_v128`, `vec_string_v256`, and `vec_string_v512` cocotb
entries through the repository container. The quick selection retains directed
first-byte, unsigned-character, alignment, strip-boundary, zero-length, and
callable-entry checks. The Spike reference suite also runs each build at its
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

The recovered rows below show vector/scalar cycles. These nine pairs leave
the exception list, reducing it from 114 to 105.

| Kernel | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| `memcmp_first_256` | 40/49 | 40/49 | 40/49 |
| `strlen_empty` | 40/44 | 40/44 | 40/44 |
| `strcpy_empty` | 33/42 | 33/42 | 33/42 |

Short-input measurements

[Short-input counts](short_performance.json) retain the reference and candidate
rows from the current benchmark build. Each phase uses one frozen executable
at VLEN 128, 256 and 512 with the same per-width hardware model. The scratch
rows follow the original application workloads, use the existing scalar and
vector callbacks and measurement boundary, and keep all 263 original symbol
addresses and sizes. The library change retains 243 non-string symbols and
the instruction bytes of 161 non-string functions. The earlier counts above
remain the record of the original early-exit change.

A seven-byte prefix admitted these inputs to a 120-byte fault-only-first load.
Word probes and bounded byte comparisons now handle them before vector setup.
The following cells show vector/scalar cycles. The additional equal-compare
and first/last-search controls remain in the measurement file.

| Kernel | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| `strlen_16` | 87/104 | 87/100 | 87/100 |
| `strchr_miss_16` | 97/138 | 97/138 | 97/138 |
| `strcpy_16` | 101/119 | 101/111 | 101/111 |
| `memcmp_first_16` | 44/58 | 44/52 | 44/52 |
| `memcmp_last_16` | 104/122 | 104/122 | 104/122 |
| `strlen_32` | 95/146 | 95/146 | 95/146 |
| `strchr_miss_32` | 111/214 | 111/214 | 111/214 |
| `strcpy_32` | 113/197 | 113/197 | 113/197 |
| `memcmp_first_32` | 28/47 | 28/47 | 28/47 |
| `memcmp_last_32` | 116/200 | 119/200 | 116/200 |
| `strlen_64` | 99/263 | 99/263 | 99/263 |
| `strchr_miss_64` | 147/324 | 147/324 | 147/324 |
| `strcpy_64` | 129/329 | 129/329 | 129/329 |
| `memcmp_first_64` | 31/38 | 31/38 | 31/38 |
| `memcmp_last_64` | 113/326 | 113/326 | 113/326 |

Short-input measurements

[Short-input counts](short_performance.json) retain the reference and candidate
rows from the current benchmark build. Each phase uses one frozen executable
at VLEN 128, 256 and 512 with the same per-width hardware model. The scratch
rows follow the original application workloads, use the existing scalar and
vector callbacks and measurement boundary, and keep all 263 original symbol
addresses and sizes. The library change retains 243 non-string symbols and
the instruction bytes of 161 non-string functions. The earlier counts above
remain the record of the original early-exit change.

A seven-byte prefix admitted these inputs to a 120-byte fault-only-first load.
Word probes and bounded byte comparisons now handle them before vector setup.
The following cells show vector/scalar cycles. The additional equal-compare
and first/last-search controls remain in the measurement file.

| Kernel | VLEN 128 | VLEN 256 | VLEN 512 |
|---|---:|---:|---:|
| `strlen_16` | 87/104 | 87/100 | 87/100 |
| `strchr_miss_16` | 97/138 | 97/138 | 97/138 |
| `strcpy_16` | 101/119 | 101/111 | 101/111 |
| `memcmp_first_16` | 44/58 | 44/52 | 44/52 |
| `memcmp_last_16` | 104/122 | 104/122 | 104/122 |
| `strlen_32` | 95/146 | 95/146 | 95/146 |
| `strchr_miss_32` | 111/214 | 111/214 | 111/214 |
| `strcpy_32` | 113/197 | 113/197 | 113/197 |
| `memcmp_first_32` | 28/47 | 28/47 | 28/47 |
| `memcmp_last_32` | 116/200 | 119/200 | 116/200 |
| `strlen_64` | 99/263 | 99/263 | 99/263 |
| `strchr_miss_64` | 147/324 | 147/324 | 147/324 |
| `strcpy_64` | 129/329 | 129/329 | 129/329 |
| `memcmp_first_64` | 31/38 | 31/38 | 31/38 |
| `memcmp_last_64` | 113/326 | 113/326 | 113/326 |

The additional first-character search control retains main's callback body.
At 16 bytes it records 49/48, 49/48, 49/48 vector/scalar cycles at the three
widths; main recorded 49/45. The first-character controls at 32 and 64 bytes
remain 30/33. These extra controls are retained alongside the requested
length, copy, search and comparison rows.
