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

// Vector accesses from U-mode, without translation and under Sv39: each
// active element is checked against the base register's capability as in the
// other modes, ahead of the page's own rules, and the trap is taken in M-mode
// with vstart naming the element.
#include "rvy_test.h"
#include "vec.inc"
#define PTE_U (0xdf | 1 << 58)              /* V R W X U A D and Y */
#define PTE_S (0xcf | 1 << 58)              /* the same without U */
#define CAUSE_LOAD_PAGE 13
#define CAUSE_STORE_PAGE 15

// The accesses, made in U-mode.
.macro U_CHECKS where
    vsetivli zero, 8, e32, m1, tu, mu
    MKCAP   a7, VEC_DATA, 32
    VOK "\where: vle32.v in bounds", vle32.v v16, (a7)
    MKCAP   a7, VEC_DATA, 20
    yaddi   t4, a7, 20
    VFAULT "\where: vle32.v past the bounds", CAUSE_CHERI_LOAD, 5, vle32.v v8, (a7)
    li      t3, 8
    yaddi   t4, a7, 24
    VFAULT "\where: vlse32.v past the bounds", CAUSE_CHERI_LOAD, 3, vlse32.v v8, (a7), t3
    MKCAP   a7, VEC_RES, 20
    sw      zero, 16(a7)
    yaddi   t4, a7, 20
    VFAULT "\where: vse32.v past the bounds", CAUSE_CHERI_STORE, 5, vse32.v v16, (a7)
    lwu     a3, 16(a7)
    lwu     a4, 16(s1)
    CHECK_RR "\where: vse32.v: element 4 is stored", a3, a4
    mv      a7, a7
    ymv     t4, a7
    VFAULT "\where: vle32.v, no tag", CAUSE_CHERI_LOAD, 0, vle32.v v8, (a7)
.endm

    VEC_BEGIN "vec_u: vector accesses from U-mode"
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER 0, u_bare
u_bare:
    U_CHECKS "U, no translation"
    TO_MMODE

    // Identity maps by 1 GiB leaves, all for U; the fourth GiB is DDR again,
    // for S only.
    PT_AT   s4
    li      t2, PTE_U
    sd      t2, 0(s4)
    li      t2, (0x40000000 >> 2) | PTE_U
    sd      t2, 8(s4)
    li      t2, (0x80000000 >> 2) | PTE_U
    sd      t2, 16(s4)
    li      t2, (0x80000000 >> 2) | PTE_S
    sd      t2, 24(s4)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    ENTER_LOWER 0, u_sv39
u_sv39:
    U_CHECKS "U, Sv39"
    vsetivli zero, 8, e32, m1, tu, mu
    CAPAT   a7, VEC_DATA + 0x40000000
    ymv     t4, a7
    VFAULT "U, Sv39: vle32.v, supervisor page", CAUSE_LOAD_PAGE, 0, vle32.v v8, (a7)
    VFAULT "U, Sv39: vse32.v, supervisor page", CAUSE_STORE_PAGE, 0, vse32.v v16, (a7)
    mv      a7, a7
    ymv     t4, a7
    VFAULT "U, Sv39: vle32.v, supervisor page, no tag", CAUSE_CHERI_LOAD, 0, vle32.v v8, (a7)
    TO_MMODE
    csrw    CSR_SATP, zero
    VEC_END
