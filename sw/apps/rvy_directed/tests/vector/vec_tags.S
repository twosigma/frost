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

// Vector registers hold no tags. A vector store clears the tag of every
// 16-byte granule it writes a byte of, and of no other: a granule that has
// only masked-off, tail or prestart elements, or elements a fault kept from
// being stored, keeps its tag. A vector load yields data only, and a vector
// result in an integer register is an integer. In DDR and in low RAM.
#include "rvy_test.h"
#include "vec.inc"

// Four capabilities in the granules at 0, 16, 32 and 48 of s4.
.macro PLANT
    sy      a6, 0(s4)
    sy      a6, 16(s4)
    sy      a6, 32(s4)
    sy      a6, 48(s4)
.endm
// CHECK_TAGS name, mask: bit i of the mask is the tag of granule i.
.macro CHECK_TAGS name, mask
    li      a5, 0
    .irp    i, 3, 2, 1, 0
    ly      a3, 16 * \i(s4)
    ytagr   a4, a3
    slli    a5, a5, 1
    or      a5, a5, a4
    .endr
    CHECK_EQ "\name", a5, \mask
.endm
// TSTORE name, mask, insn: plant, store, check.
.macro TSTORE name, mask, insn:vararg
    PLANT
    \insn
    CHECK_TAGS "\name", \mask
.endm
.macro MASK8 value
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, \value
    vmv.s.x v0, t2
.endm

// The checks for one memory; s4 is its address, 64 bytes from gp.
.macro TAGS where
    PLANT
    CHECK_TAGS "\where: planted", 0xf
    vsetivli zero, 1, e8, m1, tu, mu
    vmv.v.i v16, 0
    yaddi   a7, s4, 17
    TSTORE "\where: vse8.v of one byte", 0xd, vse8.v v16, (a7)
    ld      a3, 16(s4)
    ld      a4, 0(s4)
    li      t2, 0xff00
    not     t2, t2
    and     a4, a4, t2
    CHECK_RR "\where: vse8.v of one byte: data", a3, a4
    yaddi   a7, s4, 15
    vsetivli zero, 2, e8, m1, tu, mu
    TSTORE "\where: vse8.v across two granules", 0xc, vse8.v v16, (a7)
    vsetivli zero, 0, e8, m1, tu, mu
    TSTORE "\where: vse8.v, vl = 0", 0xf, vse8.v v16, (s4)
    // Tail: the register group is longer than vl.
    vsetivli zero, 2, e64, m2, tu, mu
    TSTORE "\where: vse64.v of one granule", 0xe, vse64.v v16, (s4)
    // Mask: elements 0 to 7 are the eight doublewords of the area.
    MASK8 0x00
    vsetivli zero, 8, e64, m2, tu, mu
    TSTORE "\where: vse64.v, every element masked off", 0xf, vse64.v v16, (s4), v0.t
    MASK8 0x24
    vsetivli zero, 8, e64, m2, tu, mu
    TSTORE "\where: vse64.v, elements 2 and 5", 0x9, vse64.v v16, (s4), v0.t
    // Prestart.
    PLANT
    csrwi   vstart, 5
    vse64.v v16, (s4)
    CHECK_TAGS "\where: vse64.v, vstart = 5", 0x3
    // Strided, indexed, segment, whole register and mask.
    li      t3, 32
    vsetivli zero, 2, e8, m1, tu, mu
    TSTORE "\where: vsse8.v, stride 32", 0xa, vsse8.v v16, (s4), t3
    vsetivli zero, 2, e64, m1, tu, mu
    vid.v   v24
    vsll.vi v24, v24, 5
    vadd.vi v24, v24, 15                // 15, 47
    vsetivli zero, 2, e8, m1, tu, mu
    TSTORE "\where: vsoxei64.v", 0xa, vsoxei64.v v16, (s4), v24
    vsetivli zero, 2, e64, m1, tu, mu
    vadd.vi v24, v24, 8                 // 23, 55
    vsetivli zero, 2, e8, m1, tu, mu
    TSTORE "\where: vsuxei64.v", 0x5, vsuxei64.v v16, (s4), v24
    vsetivli zero, 1, e64, m1, tu, mu
    yaddi   a7, s4, 24
    TSTORE "\where: vsseg2e64.v", 0x9, vsseg2e64.v v16, (a7)
    yaddi   a7, s4, 16
    TSTORE "\where: vs1r.v", 0x9, vs1r.v v16, (a7)
    TSTORE "\where: vsm.v", 0xd, vsm.v v16, (a7)

    // A faulting store: elements 0 to 2 are written.
    li      t0, 24
    ybndsw  a7, s4, t0
    PLANT
    vsetivli zero, 8, e64, m2, tu, mu
    yaddi   t4, a7, 24
    VFAULT "\where: vse64.v, element 3 out", CAUSE_CHERI_STORE, 3, vse64.v v16, (a7)
    CHECK_TAGS "\where: vse64.v, element 3 out", 0xc
    li      t2, PERM_W
    ypermc  a7, s4, t2
    PLANT
    PMV     t4, a7
    VFAULT "\where: vse64.v without W", CAUSE_CHERI_STORE, 0, vse64.v v16, (a7)
    CHECK_TAGS "\where: vse64.v without W", 0xf

    // Capabilities read and written back, and copied, by vector: every bit
    // of the data and no tag.
    PLANT
    vsetivli zero, 8, e64, m2, tu, mu
    vle64.v v20, (s4)
    CHECK_TAGS "\where: vle64.v keeps the tags", 0xf
    vse64.v v20, (s4)
    CHECK_TAGS "\where: the same bits stored back", 0x0
    ly      a3, 48(s4)
    yhir    a4, a3
    yhir    a5, a6
    CHECK_RR "\where: metadata after the store back", a4, a5
    CHECK_RR "\where: address after the store back", a3, a6
    FILL    s4, 0
    PLANT
    yaddi   a7, s4, 64
    sy      a6, 0(a7)
    vsetivli zero, 2, e64, m1, tu, mu
    vle64.v v20, (s4)
    vse64.v v20, (a7)
    ly      a3, 0(a7)
    ytagr   a4, a3
    CHECK_EQ "\where: a copied capability: tag", a4, 0
    yhir    a4, a3
    yhir    a5, a6
    CHECK_RR "\where: a copied capability: metadata", a4, a5
.endm

// An integer result in a register that held a capability: no tag and zero
// metadata.
.macro INTEGER name, value, insn:vararg
    ymv     a3, a6
    \insn
    ytagr   s0, a3
    yhir    s4, a3
    CHECK_EQ "\name: value", a3, \value
    CHECK_EQ "\name: tag", s0, 0
    CHECK_EQ "\name: metadata", s4, 0
.endm

    VEC_BEGIN "vec_tags: vector stores clear tags, vector results have none"
    MKCAP   a6, DDR_SCRATCH2, 0x100     // the capability planted
    CAPAT   s4, VEC_DATA + 0x1000
    vsetivli zero, 8, e64, m2, tu, mu
    vmv.v.i v16, 0
    TAGS    "DDR"
    LABS    s4, ram_area
    TAGS    "low RAM"

    vsetivli zero, 4, e64, m1, tu, mu
    li      t2, VEC_DATA
    vmv.v.x v16, t2
    INTEGER "vmv.x.s", VEC_DATA, vmv.x.s a3, v16
    vmseq.vv v17, v16, v16
    INTEGER "vcpop.m", 4, vcpop.m a3, v17
    INTEGER "vfirst.m", 0, vfirst.m a3, v17
    INTEGER "vsetvli", 4, vsetvli a3, zero, e64, m1, tu, mu
    INTEGER "vsetivli", 3, vsetivli a3, 3, e64, m1, tu, mu
    INTEGER "csrr vl", 3, csrr a3, vl
    li      t2, 0xd8                    // e64, m1, ta, ma
    li      t3, 3
    INTEGER "vsetvl", 3, vsetvl a3, t3, t2
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
