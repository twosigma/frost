# Scalar and vector glibc routines at VLEN 256

For short copies the best routine depends on both length and alignment.
For example, a warm aligned 16-byte copy took 84 simulated cycles with
RVV and 197 with the generic scalar routine. At 512 bytes the scalar
routine won, 259 cycles to 352. For the aligned warm case RVV won at
every sampled length from 16 through 127 and lost from 128 onwards.

Across all sampled lengths, offsets and cache conditions, RVV beat
the generic routine in 69 of 168 copies and 18 of 126 fills. Its only
win in 126 length scans was a cold aligned 63-byte string, 213 cycles
to 215. Scalar code won or tied all 168 equal-string comparisons and
126 unsuccessful byte searches. No fixed length made RVV consistently
faster than the generic routine on this grid.

The second scalar copy routine targets machines with fast unaligned
access. Against that routine, RVV won from 16 bytes onwards at every
sampled length for a destination offset of 0 and a source offset of 1.
This was the only layout with a sustained win. The tables use 0 for
a zero-byte copy, fill or search, or a string with an immediate NUL.

These measurements use the RTL from `b812c08431` with glibc 2.44 in a
user-mode simulation. See [build options](#choosing-a-linux-build) for
ways to change the code emitted by GCC and the limits of those options
for a library call.

## Simulated cycles for aligned arguments

Each cell gives **scalar / vector** cycles for warm data. All pointers
are on 64-byte boundaries. For copy, scalar means the generic implementation.
The [full table](vector_libc_cycles.csv) also gives every offset, cold data,
the other scalar copy routine, instruction counts and vector activity.
A negative cycle difference there favors the vector implementation.

| Bytes | `memcpy` | `memset` | `strlen` | `strcmp` | `memchr` |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 31 / 28 | 12 / 24 | 56 / 121 | 26 / 130 | 12 / 46 |
| 1 | 58 / 87 | 32 / 66 | 30 / 117 | 22 / 130 | 33 / 81 |
| 8 | 64 / 85 | 55 / 62 | 55 / 115 | 44 / 139 | 23 / 81 |
| 16 | 197 / 84 | 54 / 62 | 77 / 115 | 62 / 139 | 43 / 81 |
| 31 | 133 / 84 | 70 / 62 | 86 / 115 | 57 / 140 | 66 / 82 |
| 32 | 99 / 84 | 50 / 62 | 49 / 116 | 59 / 277 | 50 / 82 |
| 33 | 98 / 95 | 62 / 72 | 81 / 115 | 59 / 266 | 63 / 115 |
| 63 | 118 / 95 | 75 / 73 | 97 / 114 | 108 / 272 | 87 / 115 |
| 64 | 98 / 95 | 60 / 73 | 87 / 222 | 76 / 422 | 90 / 115 |
| 65 | 114 / 107 | 85 / 95 | 73 / 222 | 76 / 398 | 92 / 160 |
| 127 | 173 / 145 | 137 / 108 | 105 / 227 | 142 / 548 | 125 / 191 |
| 128 | 145 / 148 | 70 / 103 | 141 / 345 | 192 / 688 | 131 / 182 |
| 129 | 140 / 154 | 117 / 130 | 100 / 328 | 132 / 672 | 125 / 214 |
| 255 | 181 / 187 | 165 / 151 | 187 / 451 | 226 / 1089 | 204 / 318 |
| 256 | 170 / 197 | 158 / 156 | 234 / 562 | 216 / 1214 | 204 / 318 |
| 257 | 181 / 265 | 152 / 190 | 175 / 556 | 211 / 1209 | 209 / 401 |
| 511 | 278 / 370 | 218 / 263 | 323 / 870 | 411 / 2143 | 384 / 625 |
| 512 | 259 / 352 | 221 / 263 | 302 / 990 | 408 / 2278 | 372 / 625 |
| 513 | 275 / 412 | 216 / 317 | 303 / 971 | 391 / 2265 | 377 / 714 |
| 1024 | 420 / 665 | 352 / 505 | 562 / 1850 | 753 / 4403 | 708 / 1253 |
| 2048 | 714 / 1290 | 633 / 989 | 1111 / 3674 | 1456 / 8669 | 1380 / 2480 |

## Where vector code wins

Offsets count bytes from a 64-byte boundary in argument order. For
`memcpy` they are destination then source. A cell gives the first
tested length at which the vector code wins and the first from which
it wins at every larger **sampled** length, including that length.
A dash means there was no such sample. A tie ends a winning streak.
Zero denotes a zero-length call. A gap between the points means a
single length cutoff would miss a later tie or loss.

| Routine | Offsets | Warm first / sustained | Cold first / sustained | Warm wins of 21 | Cold wins of 21 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `memcpy` | 0, 0 | 0 / – | 0 / – | 9 | 7 |
| `memcpy` | 1, 1 | 16 / – | 16 / – | 9 | 13 |
| `memcpy` | 0, 1 | 31 / – | 31 / – | 7 | 10 |
| `memcpy` | 31, 31 | 16 / – | 16 / – | 3 | 11 |
| `memcpy` vs unaligned | 0, 0 | 0 / – | 0 / – | 8 | 11 |
| `memcpy` vs unaligned | 1, 1 | 8 / – | 8 / – | 15 | 17 |
| `memcpy` vs unaligned | 0, 1 | 16 / 16 | 16 / 16 | 18 | 18 |
| `memcpy` vs unaligned | 31, 31 | 8 / – | 8 / – | 15 | 17 |
| `memset` | 0 | 31 / – | 127 / – | 5 | 1 |
| `memset` | 1 | 32 / – | – / – | 9 | 0 |
| `memset` | 31 | 8 / – | 256 / – | 2 | 1 |
| `strlen` | 0 | – / – | 63 / – | 0 | 1 |
| `strlen` | 1 | – / – | – / – | 0 | 0 |
| `strlen` | 31 | – / – | – / – | 0 | 0 |
| `strcmp` | 0, 0 | – / – | – / – | 0 | 0 |
| `strcmp` | 1, 1 | – / – | – / – | 0 | 0 |
| `strcmp` | 1, 0 | – / – | – / – | 0 | 0 |
| `strcmp` | 31, 31 | – / – | – / – | 0 | 0 |
| `memchr` | 0 | – / – | – / – | 0 | 0 |
| `memchr` | 1 | – / – | – / – | 0 | 0 |
| `memchr` | 31 | – / – | – / – | 0 | 0 |

## What the hardware does

These are event counts for the warm vector calls with aligned addresses.
Walk requests count accepted vector translation requests, including TLB hits.
A checked run can wait for a response and writeback for each group.
Run wait counts cycles in that state. It excludes ordinary transfers
that continue after retirement. These events may overlap.

| Routine | Bytes | Cycles | Vector instructions | Set length | Fault-only-first loads | Walk requests | Sector requests | Run wait cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `memcpy` | 32 | 84 | 3 | 1 | 0 | 2 | 2 | 0 |
| `memcpy` | 512 | 352 | 6 | 2 | 0 | 4 | 32 | 0 |
| `memset` | 32 | 62 | 4 | 2 | 0 | 1 | 1 | 0 |
| `memset` | 512 | 263 | 6 | 3 | 0 | 2 | 16 | 0 |
| `strlen` | 32 | 116 | 4 | 1 | 1 | 1 | 2 | 52 |
| `strlen` | 512 | 990 | 36 | 9 | 9 | 9 | 18 | 474 |
| `strcmp` | 32 | 277 | 14 | 2 | 4 | 4 | 4 | 105 |
| `strcmp` | 512 | 2278 | 119 | 17 | 34 | 34 | 34 | 890 |
| `memchr` | 32 | 82 | 4 | 1 | 1 | 1 | 1 | 27 |
| `memchr` | 512 | 625 | 8 | 2 | 2 | 2 | 16 | 421 |

At VLEN 256, a register holds 32 bytes. The copy and fill routines
use groups of eight registers. One iteration can handle 256 bytes,
but the vector memory unit still transfers 32-byte sectors through the
coherent line port. A 512-byte copy needs 16 reads and 16 writes even
with warm data. Scalar accesses can use the private data caches.
A zero in the run wait column only means that the checked transfer
state was idle.

The search routines use fault-only-first loads. A later element can
shorten the vector on a fault, so the processor has to check progress
before using the result. For equal strings, `strcmp` checks two groups
of 32 bytes per iteration. A 512-byte prefix needs a seventeenth
iteration to find the terminator. The 34 loads spend 890 cycles in the
wait state. With 64-byte groups, `strlen` needs nine loads and waits
474 cycles. Even `memchr`, with two 256-byte groups, waits 421 cycles
out of 625. Reusing a page translation can save address checks.
The coherent transfers and fault-only-first checks still take time.

## Choosing a Linux build

First check which code runs. An inlined copy, a loop written in C and
a call to a shared library can take different paths. Inspect the
application's disassembly and the implementation chosen by the loader.

With the tested GCC 16.2 build, try the following for a translation unit
whose short loops lose cycles. Keep the rest of the program on its usual
flags and measure the result on the lengths the program uses.

```sh
riscv64-linux-gcc -O3 -march=rv64gcv -mabi=lp64d \
    -fno-tree-vectorize -mstringop-strategy=scalar \
    -fno-tree-loop-distribute-patterns -S loops.c -o loops.s
```

The three extra options address loop and basic-block vectorization,
inline string expansion and replacement of loops with library calls.
The simulation build also used `-mcmodel=medany -static -fno-pie`.
On ten C loops including copy, fill and length, these flags together
removed all vector instructions and all calls to string routines.
Disabling tree vectorization alone left vector string operations.
Choosing scalar string expansion alone left the compiler free to
vectorize loops. See the [GCC RISC-V options](https://gcc.gnu.org/onlinedocs/gcc-16.1.0/gcc/RISC-V-Options.html)
for the scope of the string expansion setting.

The tested glibc 2.44 RISC-V loader has no
`glibc.cpu.hwcaps` switch for V. Its five resolvers test the V bit
reported by Linux through `riscv_hwprobe`. The copy resolver checks V
before considering the scalar implementation for fast unaligned
accesses. A compiler option cannot change this choice. Even with all
three flags, wrappers around the five variable-length builtins still
tail-called the library routines. For a measured small-size bottleneck,
a separate scalar leaf function under these flags can handle the short
case. Keep a normal library call for lengths that benefit from it.

Check a different distribution with its own dynamic loader and
`--list-tunables` before assuming that it offers the same controls.
Available [glibc hardware capability tunables](https://sourceware.org/glibc/manual/latest/html_node/Hardware-Capability-Tunables.html)
depend on the architecture and build.

## What the measurements include

The test linked the generic scalar and RVV objects directly from the
same RISC-V glibc 2.44 archive. It also measured the separate scalar
`memcpy` implementation for fast unaligned access. Direct calls isolate
the routine bodies from dynamic symbol resolution. Each measurement
counts simulated cycles from retirement of the leading memory fence to
retirement of the trailing fence, including the call and return.

A user-mode driver ran under Sv39 at VLEN 256, with a 64 KiB instruction
cache and an 80-cycle DDR model. Each input and destination occupied a
separate page. The driver touched an unrelated part of each page for
translation. Warm cases also touched all operand sectors. Cold cases
used fresh lines. The trace checks accepted DDR reads against the
operand addresses and the two retirement markers. A warm input can
hit any level of the cache hierarchy.

The comparison uses equal, NUL-terminated strings for `strcmp`, a byte
absent from the input for `memchr` and nonzero bytes before the
terminator for `strlen`. String lengths exclude the NUL. The driver
checks return values, copied and filled bytes and guard regions outside
the destination. Shorter searches, differing prefixes and page-edge
faults can change the result. Each cell is one deterministic simulation
of a particular order and address placement. Verify small margins in
the application.
