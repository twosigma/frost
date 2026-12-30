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

// Capability and vector accesses to the same granule back to back, with
// nothing between them that waits: the later access sees the earlier one,
// data and tag, whether the store is still buffered or already in memory.
// Each pattern runs over the granules of an area, 64 times, and counts the
// iterations that go wrong.
#include "rvy_test.h"
#include "vec.inc"

.macro LOOP_BEGIN
    ymv     t6, s4
    li      t3, 64
    li      s0, 0
700:
.endm
.macro LOOP_END name
    yaddi   t6, t6, 16
    andi    t2, t3, 15
    addi    t2, t2, -1
    bnez    t2, 701f
    ymv     t6, s4                      // the area is 16 granules
701: addi   t3, t3, -1
    bnez    t3, 700b
    CHECK_EQ "\name", s0, 0
.endm
// WRONG_NE a, b: count when two registers differ.
.macro WRONG_NE a, b
    xor     t2, \a, \b
    snez    t2, t2
    add     s0, s0, t2
.endm

.macro ORDER where
    // SY, then a vector load of its bytes.
    LOOP_BEGIN
    yaddi   a3, a6, 1
    sy      a3, 0(t6)
    vle64.v v8, (t6)
    vmv.x.s a4, v8
    WRONG_NE a4, a3
    vslidedown.vi v9, v8, 1
    vmv.x.s a4, v9
    WRONG_NE a4, a7
    sy      a6, 0(t6)
    LOOP_END "\where: sy, vle64.v"
    // The same through a strided load, element by element.
    li      a5, 8
    LOOP_BEGIN
    yaddi   a3, a6, 1
    sy      zero, 0(t6)
    sy      a3, 0(t6)
    vlse64.v v8, (t6), a5
    vmv.x.s a4, v8
    WRONG_NE a4, a3
    vslidedown.vi v9, v8, 1
    vmv.x.s a4, v9
    WRONG_NE a4, a7
    LOOP_END "\where: sy, vlse64.v"
    // SY, a vector store into the granule, LY.
    LOOP_BEGIN
    sy      a6, 0(t6)
    vse64.v v16, (t6)
    ly      a3, 0(t6)
    ytagr   a4, a3
    add     s0, s0, a4
    li      a4, 0x55
    WRONG_NE a3, a4
    LOOP_END "\where: sy, vse64.v, ly"
    // One byte only, at a different place each time.
    vsetivli zero, 1, e8, m1, tu, mu
    LOOP_BEGIN
    andi    t2, t3, 15
    yadd    a5, t6, t2
    sy      a6, 0(t6)
    vse8.v  v16, (a5)
    ly      a3, 0(t6)
    ytagr   a4, a3
    add     s0, s0, a4
    LOOP_END "\where: sy, vse8.v of one byte, ly"
    // The other granule of 32 bytes keeps its tag.
    LOOP_BEGIN
    yaddi   a5, t6, 16
    sy      a6, 0(t6)
    sy      a6, 16(t6)
    vse8.v  v16, (a5)
    ly      a3, 0(t6)
    ly      a4, 16(t6)
    ytagr   a3, a3
    ytagr   a4, a4
    xori    a3, a3, 1
    add     s0, s0, a3
    add     s0, s0, a4
    LOOP_END "\where: sy, sy, vse8.v, ly, ly"
    vsetivli zero, 2, e64, m1, tu, mu
    // A vector store, then SY over it: the tag is set.
    LOOP_BEGIN
    vse64.v v16, (t6)
    sy      a6, 0(t6)
    ly      a3, 0(t6)
    ytagr   a4, a3
    xori    a4, a4, 1
    add     s0, s0, a4
    WRONG_NE a3, a6
    LOOP_END "\where: vse64.v, sy, ly"
    // Alternating, ending with the vector store.
    LOOP_BEGIN
    vse64.v v16, (t6)
    sy      a6, 0(t6)
    vse64.v v16, (t6)
    ly      a3, 0(t6)
    ytagr   a4, a3
    add     s0, s0, a4
    ld      a4, 8(t6)
    li      a5, 0x55
    WRONG_NE a4, a5
    LOOP_END "\where: vse64.v, sy, vse64.v, ly"
    // A strided store of one element per half granule.
    li      a5, 8
    LOOP_BEGIN
    sy      a6, 0(t6)
    vsse64.v v16, (t6), a5
    ly      a3, 0(t6)
    sy      a6, 0(t6)
    ytagr   a4, a3
    add     s0, s0, a4
    ly      a3, 0(t6)
    ytagr   a4, a3
    xori    a4, a4, 1
    add     s0, s0, a4
    LOOP_END "\where: sy, vsse64.v, ly, sy, ly"
    // A masked-off store between SY and LY changes nothing.
    vmv.v.i v0, 0
    LOOP_BEGIN
    sy      a6, 0(t6)
    vse64.v v16, (t6), v0.t
    ly      a3, 0(t6)
    ytagr   a4, a3
    xori    a4, a4, 1
    add     s0, s0, a4
    LOOP_END "\where: sy, vse64.v masked off, ly"
    // A refused vector store between them as well.
    li      t2, PERM_W
    ypermc  s3, s4, t2
    LOOP_BEGIN
    TRAP_ARM 702f
    sy      a6, 0(t6)
    vse64.v v16, (s3)
702: ly     a3, 0(t6)
    ytagr   a4, a3
    xori    a4, a4, 1
    add     s0, s0, a4
    li      t2, CAUSE_CHERI_STORE
    WRONG_NE s8, t2
    LOOP_END "\where: sy, vse64.v refused, ly"
    // The capability a vector access uses, just loaded, and its tag just
    // cleared by a vector store.
    LOOP_BEGIN
    TRAP_ARM 703f
    sy      t6, 0(t6)
    ly      a3, 0(t6)
    vle64.v v8, (a3)
703: li     t2, -1
    WRONG_NE s8, t2
    TRAP_ARM 704f
    vse64.v v8, (t6)                    // the same bits
    ly      a3, 0(t6)
    vle64.v v8, (a3)
704: li     t2, CAUSE_CHERI_LOAD
    WRONG_NE s8, t2
    WRONG_NE s9, t6
    LOOP_END "\where: a loaded capability as the base"
.endm

    VEC_BEGIN "vec_order: capability and vector accesses to one granule"
    MKCAP   a6, DDR_SCRATCH2, 0x100
    yhir    a7, a6
    vsetivli zero, 2, e64, m1, tu, mu
    li      t2, 0x55
    vmv.v.x v16, t2
    CAPAT   s4, VEC_DATA + 0x1000
    ORDER   "DDR"
    // A misaligned scalar store takes the same way to memory as a vector
    // store (DDR only: FROST traps it in low RAM).
    li      a5, 0x55
    LOOP_BEGIN
    sy      a6, 0(t6)
    sw      a5, 1(t6)
    ly      a3, 0(t6)
    ytagr   a4, a3
    add     s0, s0, a4
    LOOP_END "DDR: sy, misaligned sw, ly"
    LABS    s4, ram_area
    ORDER   "low RAM"
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
