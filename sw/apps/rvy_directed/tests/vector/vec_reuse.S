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

// Elements of a strided or indexed access that share a page: a translation
// kept from one element, or from an earlier instruction, allows nothing by
// itself. Each element is checked against the authority of its own
// instruction. In M-mode without translation and in S-mode under Sv39.
#include "rvy_test.h"
#include "vec.inc"
#define PTE_RW (0xc7 | 1 << 58)             /* V R W A D and Y, supervisor */
#define PTE_RWX (0xcf | 1 << 58)

.macro REUSE where
    // One page: elements 0 to 2 in bounds, element 3 not.
    li      t3, 0x20
    MKCAP   a7, VEC_DATA, 0x60
    vsetivli zero, 6, e64, m2, tu, mu
    yaddi   t4, a7, 0x60
    VFAULT "\where: vlse64.v, element 3 out, same page", CAUSE_CHERI_LOAD, 3, vlse64.v v8, (a7), t3
    VFAULT "\where: vsse64.v, element 3 out, same page", CAUSE_CHERI_STORE, 3, vsse64.v v8, (a7), t3
    // Below the base after elements above it.
    MKCAP   a7, VEC_DATA + 0x40, 0x80
    yaddi   a7, a7, 0x40
    li      t3, -0x20
    yaddi   t4, a7, -0x60
    VFAULT "\where: vlse64.v, element 3 below the base", CAUSE_CHERI_LOAD, 3, vlse64.v v8, (a7), t3

    // The whole access with a wide authority, then the same addresses with
    // a narrow one, a W-less one and an R-less one.
    li      t3, 0x20
    CAPAT   a6, VEC_DATA
    MKCAP   a7, VEC_DATA, 0x28
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "\where: vlse64.v, wide authority", vlse64.v v8, (a6), t3
    yaddi   t4, a7, 0x40
    VFAULT "\where: vlse64.v, then a narrow one", CAUSE_CHERI_LOAD, 2, vlse64.v v8, (a7), t3
    PMV     t4, a6
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VOK "\where: vlse64.v without W", vlse64.v v8, (a7), t3
    VFAULT "\where: vsse64.v without W", CAUSE_CHERI_STORE, 0, vsse64.v v8, (a7), t3
    li      t2, PERM_R
    ypermc  a7, a6, t2
    VOK "\where: vsse64.v without R", vsse64.v v8, (a7), t3
    VFAULT "\where: vlse64.v without R", CAUSE_CHERI_LOAD, 0, vlse64.v v8, (a7), t3
    PATTERN s1

    // Two pages in turn: indices 0x1018, 0x20, 0x1028, 0x30, 0x1038, 0x40,
    // 0x1048, 0x50.
    li      t3, 0x1000
    vsetivli zero, 8, e64, m2, tu, mu
    vid.v   v24
    vsll.vi v24, v24, 3
    li      t2, 0x18
    vadd.vx v24, v24, t2
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, 0x55
    vmv.s.x v0, t2
    vsetivli zero, 8, e64, m2, tu, mu
    vadd.vx v24, v24, t3, v0.t
    MKCAP   a7, VEC_DATA + 0x20, 0x1010
    yaddi   a7, a7, -0x20
    li      t4, VEC_DATA + 0x1038
    VFAULT "\where: vluxei64.v, two pages, element 4 out", CAUSE_CHERI_LOAD, 4, vluxei64.v v8, (a7), v24
    MKCAP   a7, VEC_DATA + 0x28, 0x1080
    yaddi   a7, a7, -0x28
    yaddi   t4, a7, 0x20
    VFAULT "\where: vsoxei64.v, two pages, element 1 out", CAUSE_CHERI_STORE, 1, vsoxei64.v v8, (a7), v24
    // The first page only, by the element before and the element after.
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, 0xaa
    vmv.s.x v0, t2
    vsetivli zero, 8, e64, m2, tu, mu
    MKCAP   a7, VEC_DATA, 0x100
    VOK "\where: vluxei64.v, the elements of one page", vluxei64.v v8, (a7), v24, v0.t
    li      t4, VEC_DATA + 0x1018
    VFAULT "\where: vluxei64.v, element 0 in the other page", CAUSE_CHERI_LOAD, 0, vluxei64.v v8, (a7), v24

    // One instruction whose authority alternates between the whole area and
    // its first 0x1f bytes; the addresses stay the same.
    li      t3, 0x18
    MKCAP   a6, VEC_DATA, 0x100
    MKCAP   a7, VEC_DATA, 0x1f
    vsetivli zero, 3, e64, m1, tu, mu
    li      s0, 0
    li      a4, 16
3:  andi    a5, a4, 1
    ymv     t6, a6
    beqz    a5, 4f
    ymv     t6, a7
4:  TRAP_ARM 5f
    vlse64.v v8, (t6), t3
    j       6f
5:  csrr    a3, vstart
    addi    a3, a3, -1
    csrw    vstart, zero
    bnez    a3, 6f                      // the element is 1
    addi    s0, s0, 1
6:  slli    s0, s0, 1
    addi    a4, a4, -1
    bnez    a4, 3b
    CHECK_EQ "\where: alternating bounds: runs that trapped", s0, 0xaaaa

    // Fault-only-first after a load that translated the page.
    vsetivli zero, 4, e64, m1, tu, mu
    vle64.v v8, (a6)
    li      t0, 12
    ybndsw  a7, a7, t0
    VOK "\where: vle64ff.v, element 1 partly out", vle64ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "\where: vle64ff.v, element 1 partly out: vl", a3, 1
.endm

    VEC_BEGIN "vec_reuse: elements that share a translation"
    REUSE   "M"
    PT_AT   a6
    li      t2, PTE_RWX
    sd      t2, 0(a6)
    li      t2, (0x40000000 >> 2) | PTE_RW
    sd      t2, 8(a6)
    li      t2, (0x80000000 >> 2) | PTE_RWX
    sd      t2, 16(a6)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    REUSE   "S"
    TO_MMODE
    csrw    CSR_SATP, zero
    VEC_END
