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

// Every top of the bounds, byte by byte, for eight forms of access at two
// alignments: the faulting element, xtval, the elements loaded before it and
// the register contents after it are compared with values this program
// computes from the element addresses alone. One line per form counts the
// tops that go wrong.
#include "rvy_test.h"
#include "vec.inc"

#define TOPS 72

// SWEEP name, eew, step, vl, vtype, ff, insn: the element addresses are
// a6 + i * step. For each top the capability a7 has bounds of `top` bytes
// from a6. ff = 1: the element trims vl unless it is element 0.
.macro SWEEP name, eew, step, elems, vtype, ff, insn:vararg
    li      s0, 0
    .irp    align, 0, 20
    CAPAT   a6, VEC_DATA + \align
    // v16: every element, loaded with the root.
    vsetivli zero, \elems, \vtype
    li      t3, \step
    ymv     a7, a6
    vmv.v.i v8, 0
    \insn
    vmv.v.v v16, v8
    li      a5, 0                       // the top
700:
    // t6: the first element that is not in bounds, or elems.
    li      t6, 0
    li      a4, \eew / 8
701: bgtu   a4, a5, 702f
    addi    t6, t6, 1
    addi    a4, a4, \step
    li      t2, \elems
    bne     t6, t2, 701b
702:
    ybndsw  a7, a6, a5
    csrw    vstart, zero
    vsetivli zero, \elems, \vtype
    vmv.v.i v8, -3
    TRAP_ARM 703f
    \insn
703: csrr   t4, vstart
    csrr    t5, vl
    csrw    vstart, zero
    // Expect a trap at t6, or (ff, t6 not 0) vl = t6, or all elements.
    li      a3, -1                      // cause
    li      a4, 0                       // vstart
    li      a1, \elems                  // vl
    li      t2, \elems
    beq     t6, t2, 705f
    .if     \ff
    beqz    t6, 704f
    mv      a1, t6
    j       705f
    .endif
704: li     a3, CAUSE_CHERI_LOAD
    mv      a4, t6
    li      t2, \step
    mul     t2, t2, t6
    add     t2, t2, a6                  // its address
    bne     s9, t2, 708f
705: bne    s8, a3, 708f
    bne     t4, a4, 708f
    bne     t5, a1, 708f
    // Elements below t6 are loaded and the others are not.
    vsetivli zero, \elems, \vtype
    vmv.v.i v20, -3
    vid.v   v24
    vmsltu.vx v0, v24, t6
    vmerge.vvm v20, v20, v16, v0
    vmsne.vv v1, v20, v8
    vcpop.m t2, v1
    beqz    t2, 709f
708: addi   s0, s0, 1
709: addi   a5, a5, 1
    li      t2, TOPS
    bne     a5, t2, 700b
    .endr
    CHECK_EQ "\name: tops that go wrong", s0, 0
.endm

    VEC_BEGIN "vec_sweep: every top of the bounds"
    SWEEP "vle8.v", 8, 1, 31, "e8, m2, tu, mu", 0, vle8.v v8, (a7)
    SWEEP "vle32.v", 32, 4, 12, "e32, m2, tu, mu", 0, vle32.v v8, (a7)
    SWEEP "vlse8.v, stride 3", 8, 3, 16, "e8, m1, tu, mu", 0, vlse8.v v8, (a7), t3
    SWEEP "vlse32.v, stride 8", 32, 8, 8, "e32, m1, tu, mu", 0, vlse32.v v8, (a7), t3
    SWEEP "vlse64.v, stride 8", 64, 8, 7, "e64, m2, tu, mu", 0, vlse64.v v8, (a7), t3
    SWEEP "vle8ff.v", 8, 1, 31, "e8, m2, tu, mu", 1, vle8ff.v v8, (a7)
    SWEEP "vle16ff.v", 16, 2, 16, "e16, m1, tu, mu", 1, vle16ff.v v8, (a7)
    SWEEP "vle64ff.v", 64, 8, 8, "e64, m2, tu, mu", 1, vle64ff.v v8, (a7)
    VEC_END
