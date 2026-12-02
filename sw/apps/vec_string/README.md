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
