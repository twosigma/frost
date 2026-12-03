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

After a short scalar prefix, the string scans request 120 bytes in their first
vector chunk and 128 bytes in later chunks, at e8/m8. Including the eight-byte
prefix, the first two chunks cover 256 bytes at every supported VLEN. This
bounds short-input over-reads and avoids requesting a larger chunk merely
because VLEN grew. Fault-only-first loads still handle a terminator at a mapped
page's last byte. The scan reads `vl` only when advancing after a chunk without
a match. The `strcpy_rvv` bulk body in `string_copy.inc` is shared by the inline
and callable entries. It stops its final vector store before NUL, then stores
the terminator as a scalar byte. The performance benchmark keeps each comparison, empty-length, and copy
return within one 64-byte fetch line. The length callback publishes zero before checking for bulk work. The copy
callback shares the header's first-byte check and inline continuation.

Aligned `memcmp_rvv` bulk calls compare up to a 256-byte scalar word prefix,
then compare remaining whole 64-bit words with vectors. Zbb `ctz` locates the
first different byte within the first differing word. Unaligned
addresses and partial-word tails use the byte vector path. No load exceeds the
supplied byte count.

Run the `vec_string_v128`, `vec_string_v256`, and `vec_string_v512` cocotb
entries through the repository container. The quick selection retains directed
first-byte, unsigned-character, alignment, strip-boundary, zero-length, and
callable-entry checks. The Spike reference suite also runs each build at its
own VLEN and the VLEN-128 executable at both wider widths.

Recorded comparisons

The [recorded counts](performance.json) retain all 53 benchmark rows and all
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
