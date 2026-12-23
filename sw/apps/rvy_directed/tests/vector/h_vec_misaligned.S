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

// A misaligned element inside ddc ahead of an element outside it, in integer
// pointer mode. In cached DDR the vector unit completes a misaligned element,
// so the access ends in the CHERI fault of the refused one. In uncached
// memory the misaligned element itself traps, with nothing said of those
// after it: software that emulates the instruction must check each element.
//
// RULED (expected/ruled/h_vec_misaligned.txt): the checks marked [FROST] are
// what FROST does in uncached memory; the reference model completes a
// misaligned access anywhere.
#include "rvy_test.h"
#include "vec.inc"
#define CAUSE_LOAD_MISALIGNED 4
#define CAUSE_STORE_MISALIGNED 6

// One vector instruction with ddc = a7; ddc is the root again before the
// checks. The trap value is the address in t4.
.macro MFAULT name, cause, elem, insn:vararg
    TRAP_ARM 811f
    csrw    CSR_DDC, a7
810: \insn
811: csrw   CSR_DDC, gp
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 810b
    CHECK_RR "\name: mepc", s10, t5
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, \elem
    csrw    vstart, zero
.endm

// ACCESSES tag, where, elem, load cause, store cause, address: elements of 4
// bytes at s4 + 2 (inside ddc) and s4 + 66 (outside).
.macro ACCESSES tag, where, elem, lcause, scause, offset
    addi    t6, s4, 2
    addi    t4, s4, \offset
    MFAULT "\tag\where: vlse32.v", \lcause, \elem, vlse32.v v8, (t6), t3
    MFAULT "\tag\where: vsse32.v", \scause, \elem, vsse32.v v16, (t6), t3
    MFAULT "\tag\where: vluxei32.v", \lcause, \elem, vluxei32.v v8, (t6), v24
    MFAULT "\tag\where: vsoxei32.v", \scause, \elem, vsoxei32.v v16, (t6), v24
    // Read in aligned halves: a misaligned scalar load traps in low RAM too.
    lhu     a3, 66(s4)
    lhu     a4, 68(s4)
    or      a3, a3, a4
    CHECK_EQ "\where: the refused element is not stored", a3, 0
    // Element 0 outside as well: the CHERI fault comes first.
    addi    t6, s4, 66
    addi    t4, s4, 66
    MFAULT "\where: vlse32.v, element 0 outside", CAUSE_CHERI_LOAD, 0, vlse32.v v8, (t6), t3
    MFAULT "\where: vsse32.v, element 0 outside", CAUSE_CHERI_STORE, 0, vsse32.v v16, (t6), t3
    // A segment with field 0 misaligned inside ddc and field 1 outside it:
    // every field is checked before the alignment, so field 1 is refused.
    addi    t6, s4, 2
    addi    t4, s4, 6
    MFAULT "\where: vlseg2e32.v, field 1 outside", CAUSE_CHERI_LOAD, 0, vlseg2e32.v v8, (t6)
    MFAULT "\where: vsseg2e32.v, field 1 outside", CAUSE_CHERI_STORE, 0, vsseg2e32.v v16, (t6)
    MFAULT "\where: vlsseg2e32.v, field 1 outside", CAUSE_CHERI_LOAD, 0, vlsseg2e32.v v8, (t6), t3
    MFAULT "\where: vsoxseg2ei32.v, field 1 outside", CAUSE_CHERI_STORE, 0, vsoxseg2ei32.v v16, (t6), v24
.endm

    VEC_BEGIN "h_vec_misaligned: misaligned elements under a narrow ddc"
    li      t3, 64
    vsetivli zero, 2, e32, m1, tu, mu
    vid.v   v24
    vsll.vi v24, v24, 6
    vmv.v.i v16, -1
    vmv.v.i v17, -1

    li      s4, VEC_DATA + 0x1000
    FILL    s4, 0
    MKCAP   a7, VEC_DATA + 0x1000, 8
    vsetivli zero, 2, e32, m1, tu, mu
    ACCESSES "", "cached DDR", 1, CAUSE_CHERI_LOAD, CAUSE_CHERI_STORE, 66
    lwu     a3, 2(s4)
    CHECK_EQ "cached DDR: the misaligned element is stored", a3, 0xffffffff

    LABS    s4, ram_area
    FILL    s4, 0
    yaddrw  a7, gp, s4
    li      t0, 8
    ybndsw  a7, a7, t0
    vsetivli zero, 2, e32, m1, tu, mu
    ACCESSES "[FROST] ", "low RAM", 0, CAUSE_LOAD_MISALIGNED, CAUSE_STORE_MISALIGNED, 2
    lwu     a3, 0(s4)
    CHECK_EQ "[FROST] low RAM: the misaligned element is not stored", a3, 0
    VEC_END

    .bss
    .balign 64
ram_area: .zero VEC_AREA
