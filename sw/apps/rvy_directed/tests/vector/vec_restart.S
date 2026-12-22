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

// Restart after a CHERI fault: vstart holds the faulting element; with the
// authority repaired and the instruction run again, the elements before it
// are neither checked nor accessed again.
//
// Between the fault and the restart the program changes the source: the
// elements ahead of the fault must keep what the first run gave them.
#include "rvy_test.h"
#include "vec.inc"

// The source of the second run: the pattern from byte 0x100 of the area.
.macro SECOND_SOURCE base
    yaddi   a4, s1, 0x100
    ymv     a3, \base
    li      a5, 0x100
    jal     ra, vec_copy
.endm

// RESTART_LOAD name, elem, bytes, regs, insn: loads that fault at the
// element; `bytes` of the destination come from the first run. The repaired
// authority reaches only from the faulting element on.
.macro RESTART_LOAD name, elem, bytes, regs, total, insn:vararg
    PATTERN s4
    VOLD
    vsetivli zero, \total / 4, e32, m2, tu, mu
    ymv     a7, a6
    VFAULT_KEEP "\name", CAUSE_CHERI_LOAD, \elem, \insn
    SECOND_SOURCE s4
    ymv     a7, t6
    VOK "\name, restarted", \insn
    EXP_OLD
    EXP_COPY 0, s1, 0, \bytes
    EXP_COPY \bytes, s1, 0x100 + \bytes, \total - \bytes
    CHECK_GROUP "\name, restarted: data", \regs
.endm

.macro RESTART where
    // Unit-stride: bounds of 20 bytes, then of the rest only.
    li      t0, 20
    ybndsw  a6, s4, t0
    yaddi   t6, s4, 20
    li      t0, 12
    ybndsw  t6, t6, t0
    yaddi   t6, t6, -20
    yaddi   t4, s4, 20
    RESTART_LOAD "\where: vle32.v", 5, 20, 2, 32, vle32.v v8, (a7)
    li      t3, 4
    RESTART_LOAD "\where: vlse32.v", 5, 20, 2, 32, vlse32.v v8, (a7), t3
    vsetivli zero, 8, e32, m2, tu, mu
    vid.v   v24
    vsll.vi v24, v24, 2
    RESTART_LOAD "\where: vluxei32.v", 5, 20, 2, 32, vluxei32.v v8, (a7), v24
    RESTART_LOAD "\where: vl1re32.v", 5, 20, 1, 32, vl1re32.v v8, (a7)

    // A store: after the fault, what it wrote is overwritten.
    yaddi   a3, s1, 0x40
    vl2re8.v v16, (a3)
    FILL    s4, 0
    vsetivli zero, 8, e32, m2, tu, mu
    ymv     a7, a6
    VFAULT_KEEP "\where: vse32.v", CAUSE_CHERI_STORE, 5, vse32.v v16, (a7)
    lwu     a3, 16(s4)
    lwu     a4, 0x50(s1)
    CHECK_RR "\where: vse32.v: element 4 is stored", a3, a4
    FILL    s4, VEC_OLD
    ymv     a7, t6
    VOK "\where: vse32.v, restarted", vse32.v v16, (a7)
    EXP_OLD
    EXP_COPY 20, s1, 0x54, 12
    CHECK_MEM "\where: vse32.v, restarted: memory", s4, 0x40

    // Two faults in one instruction: elements 2 and 5 of an indexed store.
    vsetivli zero, 8, e32, m2, tu, mu
    li      t0, 8
    ybndsw  a7, s4, t0
    FILL    s4, VEC_OLD
    yaddi   t4, s4, 8
    VFAULT_KEEP "\where: vsoxei32.v, first fault", CAUSE_CHERI_STORE, 2, vsoxei32.v v16, (a7), v24
    ymv     a7, a6
    yaddi   t4, s4, 20
    VFAULT_KEEP "\where: vsoxei32.v, second fault", CAUSE_CHERI_STORE, 5, vsoxei32.v v16, (a7), v24
    ymv     a7, t6
    VOK "\where: vsoxei32.v, restarted twice", vsoxei32.v v16, (a7), v24
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 32
    CHECK_MEM "\where: vsoxei32.v, restarted twice: memory", s4, 0x40

    // A segment load restarts at the segment, with all its fields.
    PATTERN s4
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    ymv     a7, a6
    yaddi   t4, s4, 20
    VFAULT_KEEP "\where: vlseg2e32.v", CAUSE_CHERI_LOAD, 2, vlseg2e32.v v8, (a7)
    SECOND_SOURCE s4
    li      t0, 32
    ybndsw  a7, s4, t0
    VOK "\where: vlseg2e32.v, restarted", vlseg2e32.v v8, (a7)
    EXP_OLD
    .irp    i, 0, 1
    EXP_COPY 4 * \i, s1, 8 * \i, 4
    EXP_COPY VLENB + 4 * \i, s1, 8 * \i + 4, 4
    .endr
    .irp    i, 2, 3
    EXP_COPY 4 * \i, s1, 0x100 + 8 * \i, 4
    EXP_COPY VLENB + 4 * \i, s1, 0x104 + 8 * \i, 4
    .endr
    CHECK_GROUP "\where: vlseg2e32.v, restarted: data", 2

    // The authority not repaired: the same fault again.
    vsetivli zero, 8, e32, m2, tu, mu
    ymv     a7, a6
    VFAULT_KEEP "\where: vle32.v, not repaired, first", CAUSE_CHERI_LOAD, 5, vle32.v v8, (a7)
    VFAULT "\where: vle32.v, not repaired, second", CAUSE_CHERI_LOAD, 5, vle32.v v8, (a7)
.endm

    VEC_BEGIN "vec_restart: vstart restart after a CHERI fault"
    CAPAT   s4, VEC_DATA + 0x1000
    RESTART "DDR"
    LABS    s4, ram_area
    RESTART "low RAM"
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
