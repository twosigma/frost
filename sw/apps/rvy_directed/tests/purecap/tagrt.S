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

// Capability tags through main memory: SY, write-back, refill, LY.
//
// Every granule this program checks has left the caches and come back from
// DDR, so on FROST each of its tags has been through the L1D, the home and
// the tag controller (or, in the external tag setup, the memory's own tag
// store). Between writing and checking, a flush sweep reads a region at
// least twice the size of the L1D and L2 together.
//
//   dense  TR_DENSE_BYTES at TR_DENSE_BASE. Line i (0, 1, ...) has the
//          granules whose bit of i & 15 is set tagged: every tag mask of a
//          64-byte line, from all clear to fully tagged. The other granules
//          hold, by (i >> 4) & 3: plain data (two doublewords); untagged
//          capabilities (a tagged value's bits, tag clear); capabilities
//          stored tagged and then overwritten by one byte store, which
//          clears the tag in the cache; or data and untagged capabilities
//          alternately.
//   span   32 lines, 4 MiB apart in groups of 4 and one tag line apart
//          within a group. 4 MiB is the reach of the tag controller's
//          direct-mapped tag-line cache (512 sets, one tag line per 8 KiB of
//          memory), so the span's tag lines and the dense region's first 8
//          contend for the same 8 sets: the controller must write tag lines
//          back to memory and fetch them again.
//   fold   one tag line's worth of memory (8 KiB, aligned), every granule
//          stored tagged, flushed, refilled and checked tagged; then one byte
//          of each granule overwritten, flushed again and checked untagged.
//          Its tag line becomes all clear on the way back to memory. It is in
//          set 0 of the tag-line cache, with the dense region's first tag
//          line, whose refills in the final check evict it: an all-clear tag
//          line leaving the cache is folded into its root bit.
//
// Before writing, every granule of the three regions must read untagged.
// A lane runs the program twice with a reset between, so the second run
// checks that the reset cleared the tags the first run left in memory.
//
// The tagged values vary address, bounds, permissions and sealing; a check
// is YEQ of the loaded value with the expected one (tag and all 128 bits).
// A mismatch prints its address and both values (at most 8 lines), and the
// count check of its region fails.
//
// Sizes are assembler symbols, set by -Wa,-defsym,NAME=value (the Makefile's
// RVY_DIRECTED_ASFLAGS): TR_DENSE_BYTES and TR_FLUSH_BYTES, multiples of
// 1 KiB. The defaults (64 KiB each) are at least twice a 4 KiB L1D plus a
// 16 KiB L2, the caches of the lane (tests/test_run_cocotb.py,
// rvy_directed_hybridcap_tagrt). With FROST's default caches (128 KiB L1D, 2 MiB L2)
// both need to be at least 0x440000. Every region is below 0x8380_0000,
// inside the simulation's 64 MiB dense DDR model; the lane uses the sparse
// model, which also holds the tag table (the top 1/128 of the 1 GiB main
// memory).
#include "rvy_test.h"

.ifndef TR_DENSE_BYTES
    .set TR_DENSE_BYTES, 0x10000
.endif
.ifndef TR_FLUSH_BYTES
    .set TR_FLUSH_BYTES, 0x10000
.endif

#define TR_AUTH_BASE  0x80000000
#define TR_AUTH_BYTES 0x04000000
#define TR_DENSE_BASE 0x80400000
#define TR_SPAN_BASE  0x81000000
#define TR_SPAN_ALIAS 0x00400000
#define TR_SPAN_STEP  0x00002040
#define TR_SPAN_LINES 32
#define TR_FOLD_BASE  0x82000000
#define TR_FOLD_BYTES 0x2000
#define TM_FLUSH_BASE 0x80700000
#define TM_FLUSH_BYTES TR_FLUSH_BYTES
#define TM_REPORTS    8

// Register use outside the check macros (see tagmem.inc): s0 mismatches,
// s1 the current line, s2 the memory authority, s3 the end of a region or
// the span's line count, s4 tagged values checked, tp the line index, a2
// the granule.

// FOR_LINES base, bytes, body: run body for each 64-byte line of a region,
// with s1 its address and tp = 0, 1, ...
.macro FOR_LINES base, bytes, body:vararg
    li      s1, \base
    li      s3, \base + \bytes
    li      tp, 0
1001:
    \body
    addi    s1, s1, 64
    addi    tp, tp, 1
    bltu    s1, s3, 1001b
.endm

// FOR_SPAN body: the same for the span's lines; line k has tp = 37 + k.
.macro FOR_SPAN body:vararg
    li      s3, 0
1002:
    srli    t0, s3, 3
    li      t1, TR_SPAN_ALIAS
    mul     t0, t0, t1
    andi    t1, s3, 7
    li      t2, TR_SPAN_STEP
    mul     t1, t1, t2
    add     t0, t0, t1
    li      s1, TR_SPAN_BASE
    add     s1, s1, t0
    addi    tp, s3, 37
    \body
    addi    s3, s3, 1
    li      t0, TR_SPAN_LINES
    bltu    s3, t0, 1002b
.endm

// EACH_GRANULE r1[, r2]: for a2 = 0 to 3, with a0 = s1 + 16 * a2 and
// a1 = tp, call r1 and then r2.
.macro EACH_GRANULE r1, r2
    li      a2, 0
1003:
    slli    a0, a2, 4
    add     a0, a0, s1
    mv      a1, tp
    jal     ra, \r1
    .ifnb \r2
    jal     ra, \r2
    .endif
    addi    a2, a2, 1
    li      t0, 4
    bltu    a2, t0, 1003b
.endm

    TEST_BEGIN "tagrt: capability tags through DDR and back"

    MKCAP   s2, TR_AUTH_BASE, TR_AUTH_BYTES

    // Nothing is tagged before the program stores (after a reset as well).
    li      s0, 0
    FOR_LINES TR_DENSE_BASE, TR_DENSE_BYTES, EACH_GRANULE tm_tagged
    FOR_LINES TR_FOLD_BASE, TR_FOLD_BYTES, EACH_GRANULE tm_tagged
    FOR_SPAN EACH_GRANULE tm_tagged
    CHECK_EQ "before: tagged granules", s0, 0

    // Write: span and fold first, so that the dense region pushes them out.
    FOR_SPAN EACH_GRANULE tr_gen, tm_put
    FOR_LINES TR_FOLD_BASE, TR_FOLD_BYTES, EACH_GRANULE tr_gen_fold, tm_put_cap
    FOR_LINES TR_DENSE_BASE, TR_DENSE_BYTES, EACH_GRANULE tr_gen, tm_put
    jal     ra, tm_flush

    // Fold, refilled: every granule tagged as stored; then a byte of each.
    li      s0, 0
    li      s4, 0
    FOR_LINES TR_FOLD_BASE, TR_FOLD_BYTES, EACH_GRANULE tr_gen_fold, tm_check_cap
    CHECK_EQ "fold refilled: mismatches", s0, 0
    CHECK_EQ "fold refilled: tagged granules", s4, TR_FOLD_BYTES / 16
    FOR_LINES TR_FOLD_BASE, TR_FOLD_BYTES, EACH_GRANULE tr_gen_fold, tm_put_byte
    jal     ra, tm_flush

    // Check every region against its pattern.
    li      s0, 0
    li      s4, 0
    FOR_LINES TR_DENSE_BASE, TR_DENSE_BYTES, EACH_GRANULE tr_gen, tm_check
    CHECK_EQ "dense: mismatches", s0, 0
    CHECK_EQ "dense: tagged granules", s4, TR_DENSE_BYTES / 32
    li      s0, 0
    li      s4, 0
    FOR_SPAN EACH_GRANULE tr_gen, tm_check
    CHECK_EQ "span: mismatches", s0, 0
    CHECK_EQ "span: tagged granules", s4, 64
    li      s0, 0
    li      s4, 0
    FOR_LINES TR_FOLD_BASE, TR_FOLD_BYTES, EACH_GRANULE tr_gen_fold, tm_check
    CHECK_EQ "fold cleared: mismatches", s0, 0
    CHECK_EQ "fold cleared: tagged granules", s4, 0
    TEST_END

    .text
    // tr_gen: the pattern of granule a2 of line a1 at address a0.
    //   a5  the root with address a0 + (a1 << 8) + (a2 << 6), bounds of
    //       16 * (((7 * a1 + a2) & 0xff) + 1) bytes, W and C cleared when
    //       (a1 + a2) & 3 = 1, sealed as an entry when (a1 + a2) & 7 = 6
    //   a4  tagged (0) when bit a2 of a1 & 15 is set; otherwise by
    //       (a1 >> 4) & 3: data (1), untagged capability (2, a5's bits),
    //       scrub (3: byte (a1 + 3 * a2) & 15 becomes (a1 ^ 0xa5) & 0xff),
    //       or data and untagged capability for even and odd a2
    //   a3  the value a load must return
    // Clobbers t0 to t5.
tr_gen:
    slli    t0, a1, 8
    add     t0, t0, a0
    slli    t1, a2, 6
    add     t0, t0, t1
    yaddrw  a5, gp, t0
    slli    t1, a1, 3
    sub     t1, t1, a1
    add     t1, t1, a2
    andi    t1, t1, 0xff
    addi    t1, t1, 1
    slli    t1, t1, 4
    ybndsw  a5, a5, t1
    add     t2, a1, a2
    andi    t1, t2, 3
    li      t3, 1
    bne     t1, t3, 1f
    li      t1, PERM_W | PERM_C
    ypermc  a5, a5, t1
1:  andi    t1, t2, 7
    li      t3, 6
    bne     t1, t3, 2f
    yseale  a5, a5
2:  andi    t1, a1, 15
    srl     t1, t1, a2
    andi    t1, t1, 1
    li      a4, 0
    ymv     a3, a5
    beqz    t1, 3f
    ret
3:  srli    t1, a1, 4
    andi    t1, t1, 3
    li      t3, 3
    bne     t1, t3, 4f
    andi    t1, a2, 1
4:  addi    a4, t1, 1
    li      t3, 1
    beq     a4, t3, 5f
    li      t3, 2
    beq     a4, t3, 6f
    add     t1, a1, a2
    slli    t2, a2, 1
    add     t1, t1, t2
    andi    a6, t1, 15
    xori    a7, a1, 0xa5
    andi    a7, a7, 0xff
    j       tm_patch
5:  li      t0, 0x5a5a5a5a00000000
    xor     t0, t0, a0
    slli    t1, a1, 4
    xor     t0, t0, t1
    not     t1, a0
    slli    t2, a2, 32
    add     t1, t1, t2
    yhiw    a3, t0, t1
    ret
6:  yhir    t1, a5
    yhiw    a3, a5, t1
    ret

    // tr_gen_fold: tr_gen for line a1 of the fold region as line
    // 32 + 64 * a1: no tagged granule, all scrub.
tr_gen_fold:
    slli    a1, a1, 6
    addi    a1, a1, 32
    j       tr_gen

#include "tests/purecap/tagmem.inc"
