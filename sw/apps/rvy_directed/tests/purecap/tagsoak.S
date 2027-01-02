//    Copyright (c) 2026 John Goodacre.
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// Capability tags through main memory, seeded pseudo-random soak.
//
// The memory under test is TS_CHUNKS chunks of TS_CHUNK_BYTES, TS_CHUNK_STRIDE
// apart from TS_BASE. Each of TS_ITERS iterations draws a value for every
// 16-byte granule from a xorshift64* sequence seeded by TS_SEED and the
// iteration number, writes them all, reads the flush region (TS_FLUSH_BYTES
// at 0x8070_0000, 0 for none) so that every line leaves the caches, replays
// the sequence and checks every granule with LY and YEQ (tag and all 128
// bits). A granule is, by the low two bits of its draw:
//   0  a tagged capability: the root with a drawn address, bounds and
//      permissions, sometimes sealed as an entry
//   1  plain data, two drawn doublewords stored by SD
//   2  the same capability's bits stored untagged
//   3  the capability stored tagged, then one drawn byte overwritten with a
//      drawn value: untagged
// Each iteration overwrites every granule the previous one wrote, so a tag
// left in memory by the previous iteration must be cleared by the new
// stores. Before the first iteration every granule must read untagged.
// Each iteration prints its mismatch check, a check that some granules were
// tagged, and the number of tagged granules it checked; a mismatch prints its
// address and both values (at most 8 per iteration).
//
// Every size is an assembler symbol (-Wa,-defsym,NAME=value, through the
// Makefile's RVY_DIRECTED_ASFLAGS). The defaults suit simulation with the
// lane's caches (4 KiB L1D, 16 KiB L2; tests/test_run_cocotb.py,
// rvy_directed_hybridcap_tagsoak): 8 chunks of 8 KiB, 4 MiB apart, so that all their
// tag lines fall in one set of the tag controller's direct-mapped tag-line
// cache (512 sets of one tag line per 8 KiB: a 4 MiB reach), 2 iterations,
// a 64 KiB flush region. On a board with FROST's default caches (128 KiB L1D,
// 2 MiB L2) the flush region must be at least 0x440000 (or the memory under
// test itself that large); for example TS_CHUNKS=4, TS_CHUNK_BYTES=0x800000,
// TS_CHUNK_STRIDE=0x1000000, TS_ITERS=64, TS_FLUSH_BYTES=0x440000. The
// memory under test must stay inside cached DDR, below the tag table (the
// top 1/128 of main memory), and clear of the flush region and the program.
#include "rvy_test.h"

.ifndef TS_BASE
    .set TS_BASE, 0x80800000
.endif
.ifndef TS_CHUNKS
    .set TS_CHUNKS, 8
.endif
.ifndef TS_CHUNK_BYTES
    .set TS_CHUNK_BYTES, 0x2000
.endif
.ifndef TS_CHUNK_STRIDE
    .set TS_CHUNK_STRIDE, 0x400000
.endif
.ifndef TS_ITERS
    .set TS_ITERS, 2
.endif
.ifndef TS_SEED
    .set TS_SEED, 0x1d872b41c3f09a65
.endif
.ifndef TS_FLUSH_BYTES
    .set TS_FLUSH_BYTES, 0x10000
.endif

#define TM_FLUSH_BASE  0x80700000
#define TM_FLUSH_BYTES TS_FLUSH_BYTES
#define TM_REPORTS     8

// Register use outside the check macros (see tagmem.inc): s0 mismatches,
// s1 the current granule, s2 the memory authority (the root), s3 the
// sequence's state, s4 tagged values checked, tp the chunk, a1 the end of
// the chunk.

// FOR_GRANULES r1[, r2]: for every granule of every chunk, with a0 its
// address, call r1 and then r2.
.macro FOR_GRANULES r1, r2
    li      tp, 0
2001:
    li      t0, TS_CHUNK_STRIDE
    mul     t0, t0, tp
    li      s1, TS_BASE
    add     s1, s1, t0
    li      a1, TS_CHUNK_BYTES
    add     a1, a1, s1
2002:
    mv      a0, s1
    jal     ra, \r1
    .ifnb \r2
    jal     ra, \r2
    .endif
    addi    s1, s1, 16
    bltu    s1, a1, 2002b
    addi    tp, tp, 1
    li      t0, TS_CHUNKS
    bltu    tp, t0, 2001b
.endm

    TEST_BEGIN "tagsoak: seeded capability tags through DDR and back"

    ymv     s2, gp

    li      s0, 0
    FOR_GRANULES tm_tagged
    CHECK_EQ "before: tagged granules", s0, 0

    LABS    t3, ts_iter
    sd      zero, 0(t3)
1:  jal     ra, tm_reset_reports
    jal     ra, ts_seed
    FOR_GRANULES ts_gen, tm_put
    jal     ra, tm_flush
    jal     ra, ts_seed
    li      s0, 0
    li      s4, 0
    FOR_GRANULES ts_gen, tm_check
    CHECK_EQ "iteration: mismatches", s0, 0
    snez    s0, s4
    CHECK_EQ "iteration: some granules tagged", s0, 1
    jal     ra, ts_print_count
    LABS    t3, ts_iter
    ld      t0, 0(t3)
    addi    t0, t0, 1
    sd      t0, 0(t3)
    li      t1, TS_ITERS
    bltu    t0, t1, 1b
    TEST_END

    .text
    // ts_seed: s3 = TS_SEED ^ ((iteration + 1) * 0x9e3779b97f4a7c15), or 1
    // if that is 0. Clobbers t0, t1, t3.
ts_seed:
    LABS    t3, ts_iter
    ld      t0, 0(t3)
    addi    t0, t0, 1
    li      t1, 0x9e3779b97f4a7c15
    mul     t0, t0, t1
    li      t1, TS_SEED
    xor     s3, t0, t1
    bnez    s3, 1f
    li      s3, 1
1:  ret

    // ts_gen: draw the granule at a0 (see tagmem.inc for the outputs).
    // r = xorshift64*(s3):
    //   a5  the root with address r >> 30 (34 bits, a valid address), bounds
    //       set exactly (YBNDSW) to ((r >> 4) & 0x7ff) + 1 bytes when bit 3 of
    //       r is clear, else rounded (YBNDSRW) from ((r >> 4) & 0xffff) + 1
    //       bytes, permissions (r >> 32) & 0x3f cleared when bit 2 of r is
    //       set, sealed as an entry when (r >> 8) & 7 = 0
    //   a4  r & 3
    //   data: r and r ^ (a0 << 3) ^ 0x0123456789abcdef
    //   scrub: byte (r >> 12) & 15 becomes (r >> 40) & 0xff
    // Clobbers t0 to t6.
ts_gen:
    srli    t0, s3, 12
    xor     s3, s3, t0
    slli    t0, s3, 25
    xor     s3, s3, t0
    srli    t0, s3, 27
    xor     s3, s3, t0
    li      t1, 0x2545f4914f6cdd1d
    mul     t6, s3, t1
    srli    t0, t6, 30
    yaddrw  a5, gp, t0
    andi    t2, t6, 8
    srli    t1, t6, 4
    bnez    t2, 6f
    andi    t1, t1, 0x7ff
    addi    t1, t1, 1
    ybndsw  a5, a5, t1
    j       7f
6:  li      t2, 0xffff
    and     t1, t1, t2
    addi    t1, t1, 1
    ybndsrw a5, a5, t1
7:
    andi    t1, t6, 4
    beqz    t1, 1f
    srli    t1, t6, 32
    andi    t1, t1, 0x3f
    ypermc  a5, a5, t1
1:  srli    t1, t6, 8
    andi    t1, t1, 7
    bnez    t1, 2f
    yseale  a5, a5
2:  andi    a4, t6, 3
    ymv     a3, a5
    bnez    a4, 3f
    ret
3:  li      t1, 1
    beq     a4, t1, 4f
    li      t1, 2
    beq     a4, t1, 5f
    srli    a6, t6, 12
    andi    a6, a6, 15
    srli    a7, t6, 40
    andi    a7, a7, 0xff
    j       tm_patch
4:  slli    t1, a0, 3
    xor     t1, t1, t6
    li      t2, 0x0123456789abcdef
    xor     t1, t1, t2
    yhiw    a3, t6, t1
    ret
5:  yhir    t1, a5
    yhiw    a3, a5, t1
    ret

    // ts_print_count: print "  tagged granules checked: <s4>".
ts_print_count:
    LABS    t3, ts_save
    sy      ra, 0(t3)
    LADDR   a0, ts_s_count
    jal     ra, rvy_puts
    mv      a0, s4
    jal     ra, rvy_puthex
    li      a1, 10
    jal     ra, rvy_putc
    LABS    t3, ts_save
    ly      ra, 0(t3)
    ret

    .section .rodata
ts_s_count: .asciz "  tagged granules checked: "

    .bss
    .balign 16
ts_save: .zero 16
ts_iter: .zero 16

#include "tests/purecap/tagmem.inc"
