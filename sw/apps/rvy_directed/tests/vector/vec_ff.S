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

// Fault-only-first loads: a CHERI exception only when element 0 is active
// and fails its check; a later active element that fails sets vl to its
// index instead, whatever is wrong with the authority.
#include "rvy_test.h"
#include "vec.inc"

// The load completes without a trap and leaves vl = the element.
.macro VTRIM name, elem, insn:vararg
    VOK "\name", \insn
    csrr    a3, vl
    CHECK_EQ "\name: vl", a3, \elem
.endm

    VEC_BEGIN "vec_ff: fault-only-first loads"

    // vl = 4 64-bit elements; the top after 4, inside element 3, after 1.
    MKCAP   a6, VEC_DATA, 32
    MKCAP   a7, VEC_DATA, 31
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, exact bounds", 4, vle64ff.v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "vle64ff.v, exact bounds: data", 1
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, element 3 partly out", 3, vle64ff.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_GROUP "vle64ff.v, element 3 partly out: data", 1
    MKCAP   a7, VEC_DATA, 8
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, element 1 out", 1, vle64ff.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    CHECK_GROUP "vle64ff.v, element 1 out: data", 1
    // Narrow elements, the first one out in the middle of 32 bytes.
    MKCAP   a7, VEC_DATA, 13
    VOLD
    li      t3, 32
    vsetvli zero, t3, e8, m2, tu, mu
    VTRIM "vle8ff.v, element 13 out", 13, vle8ff.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 13
    CHECK_GROUP "vle8ff.v, element 13 out: data", 2
    VOLD
    vsetivli zero, 16, e16, m2, tu, mu
    VTRIM "vle16ff.v, element 6 out", 6, vle16ff.v v8, (a7)
    vsetivli zero, 8, e32, m2, tu, mu
    VTRIM "vle32ff.v, element 3 out", 3, vle32ff.v v8, (a7)

    // Element 0 fails: a trap, vl kept.
    MKCAP   a7, VEC_DATA, 7
    PMV     t4, a7
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VFAULT "vle64ff.v, element 0 out", CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "vle64ff.v, element 0 out: vl", a3, 4
    yhir    t2, a6
    yhiw    a7, a6, t2
    VFAULT "vle64ff.v, untagged", CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (a7)
    li      t2, PERM_R
    ypermc  a5, a6, t2
    ymv     s4, a5
    VFAULT "vle64ff.v without R", CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (s4)
    yseale  s4, a6
    VFAULT "vle64ff.v, sealed", CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (s4)
    EXP_OLD
    CHECK_GROUP "refused loads: data", 1

    // Element 0 masked off: no trap, whatever the first active element does.
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x0c                    // elements 2 and 3
    vmv.s.x v0, t2
    yhir    t2, a6
    yhiw    a7, a6, t2
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, untagged, element 2 the first active", 2, vle64ff.v v8, (a7), v0.t
    MKCAP   a7, VEC_DATA + 16, 8
    yaddi   a7, a7, -16
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, elements 0 and 1 below the base, masked off", 3, vle64ff.v v8, (a7), v0.t
    EXP_OLD
    EXP_COPY 16, s1, 16, 8
    CHECK_GROUP "vle64ff.v, elements 0 and 1 below the base, masked off: data", 1
    // A masked-off element out of bounds does not trim.
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x05
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    MKCAP   a7, VEC_DATA, 24
    VTRIM "vle64ff.v, element 3 out and masked off", 4, vle64ff.v v8, (a7), v0.t
    // No active element.
    yhir    t2, a6
    yhiw    a7, a6, t2
    vsetivli t2, 8, e8, m1, ta, ma
    vmv.v.i v0, 0
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, untagged, every element masked off", 4, vle64ff.v v8, (a7), v0.t
    vsetivli zero, 0, e64, m1, tu, mu
    VTRIM "vle64ff.v, untagged, vl = 0", 0, vle64ff.v v8, (a7)
    // vstart above 0: element 0 is not active, so no trap.
    vsetivli zero, 4, e64, m1, tu, mu
    csrwi   vstart, 2
    VTRIM "vle64ff.v, untagged, vstart = 2", 2, vle64ff.v v8, (a7)

    // Across a page boundary.
    CAPAT   s4, VEC_DATA + 0xff0
    PATTERN s4
    MKCAP   a7, VEC_DATA + 0xff0, 16
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VTRIM "vle64ff.v, top at a page boundary", 2, vle64ff.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 16
    CHECK_GROUP "vle64ff.v, top at a page boundary: data", 1

    // Low RAM.
    LABS    s4, ram_area
    PATTERN s4
    li      t0, 20
    ybndsw  a7, s4, t0
    VOLD
    vsetivli zero, 8, e32, m1, tu, mu
    VTRIM "low RAM: vle32ff.v, element 5 out", 5, vle32ff.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 20
    CHECK_GROUP "low RAM: vle32ff.v, element 5 out: data", 1
    li      t0, 3
    ybndsw  a7, s4, t0
    PMV     t4, a7
    vsetivli zero, 8, e32, m1, tu, mu
    VFAULT "low RAM: vle32ff.v, element 0 out", CAUSE_CHERI_LOAD, 0, vle32ff.v v8, (a7)
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
