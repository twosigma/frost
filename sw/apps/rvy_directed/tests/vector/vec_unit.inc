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

// The body of vec_unit.S and vec_unit_v128.S, which set VEC_VLEN and
// VEC_UNIT_NAME: unit-stride vector loads and stores against the bounds,
// permissions, tag and seal of cs1. Accesses inside exact bounds, the first
// element past the top with its cause, xtval and vstart, what the elements
// before it did, and the elements that are not checked (masked off, prestart
// and tail).
#include "rvy_test.h"
#include "vec.inc"

// One element width: vl = two registers of elements; the capability covers
// both registers, then only the first one.
.macro UNIT_EEW eew
    MKCAP   a6, VEC_DATA, 2 * VLENB
    MKCAP   a7, VEC_DATA, VLENB
    li      t3, 2 * VLENB / (\eew / 8)
    VOLD
    vsetvli t2, t3, e\eew, m2, tu, mu
    VOK "vle\eew\().v, exact bounds", vle\eew\().v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, 2 * VLENB
    CHECK_GROUP "vle\eew\().v, exact bounds: data", 4
    VOLD
    vsetvli t2, t3, e\eew, m2, tu, mu
    yaddi   t4, a7, VLENB
    VFAULT "vle\eew\().v past the top", CAUSE_CHERI_LOAD, VLENB / (\eew / 8), vle\eew\().v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, VLENB
    CHECK_GROUP "vle\eew\().v past the top: data", 4

    // Stores: the pattern from byte 64 of the area goes to VEC_DATA + 0x1000.
    yaddi   a3, s1, 0x40
    vl2re8.v v16, (a3)
    MKCAP   a6, VEC_DATA + 0x1000, 2 * VLENB
    MKCAP   a7, VEC_DATA + 0x1000, VLENB
    CAPAT   s4, VEC_DATA + 0x1000
    FILL    s4, VEC_OLD
    vsetvli t2, t3, e\eew, m2, tu, mu
    VOK "vse\eew\().v, exact bounds", vse\eew\().v v16, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 2 * VLENB
    CHECK_MEM "vse\eew\().v, exact bounds: memory", s4, 0x100
    FILL    s4, VEC_OLD
    vsetvli t2, t3, e\eew, m2, tu, mu
    yaddi   t4, a7, VLENB
    VFAULT "vse\eew\().v past the top", CAUSE_CHERI_STORE, VLENB / (\eew / 8), vse\eew\().v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, VLENB
    CHECK_MEM "vse\eew\().v past the top: memory", s4, 0x100
.endm

// A refused authority: element 0 faults and nothing is loaded or stored.
.macro REFUSED name, base
    PMV     t4, \base
    VFAULT "vle64.v, \name", CAUSE_CHERI_LOAD, 0, vle64.v v8, (\base)
    VFAULT "vse64.v, \name", CAUSE_CHERI_STORE, 0, vse64.v v16, (\base)
.endm

    VEC_BEGIN VEC_UNIT_NAME

    UNIT_EEW 8
    UNIT_EEW 16
    UNIT_EEW 32
    UNIT_EEW 64

    // The authority itself. vl = 2.
    CAPAT   s4, VEC_DATA + 0x1000
    FILL    s4, VEC_OLD
    MKCAP   a6, VEC_DATA + 0x1000, 0x40
    VOLD
    vsetivli t2, 2, e64, m1, tu, mu
    yhir    t2, a6
    yhiw    a7, a6, t2
    REFUSED "untagged", a7
    yseale  a7, a6
    REFUSED "sealed", a7
    li      t2, PERM_R
    ypermc  a7, a6, t2
    PMV     t4, a7
    VFAULT "vle64.v without R", CAUSE_CHERI_LOAD, 0, vle64.v v8, (a7)
    VOK "vse64.v without R", vse64.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 16
    CHECK_MEM "vse64.v without R: memory", s4, 0x40
    li      t2, PERM_W
    ypermc  a7, a6, t2
    PMV     t4, a7
    FILL    s4, VEC_OLD
    VFAULT "vse64.v without W", CAUSE_CHERI_STORE, 0, vse64.v v16, (a7)
    EXP_OLD
    CHECK_MEM "refused stores: memory", s4, 0x40
    CHECK_GROUP "refused loads: data", 1
    VOK "vle64.v without W", vle64.v v8, (a7)
    // No other permission is asked for.
    li      t2, PERM_C | PERM_LM | PERM_LG | PERM_SL | PERM_X | PERM_ASR | PERM_G
    ypermc  a7, a6, t2
    VOK "vle64.v with R and W only", vle64.v v8, (a7)
    VOK "vse64.v with R and W only", vse64.v v16, (a7)

    // An address below the base, and an element that is only partly inside.
    yaddi   a7, a6, -8
    REFUSED "one element below the base", a7
    MKCAP   a7, VEC_DATA, 12
    yaddi   t4, a7, 8
    VFAULT "vle64.v, element 1 half inside", CAUSE_CHERI_LOAD, 1, vle64.v v8, (a7)
    VFAULT "vse64.v, element 1 half inside", CAUSE_CHERI_STORE, 1, vse64.v v16, (a7)

    // Masked-off elements out of bounds are not checked. Eight 16-bit
    // elements; the capability covers elements 2 to 4 only.
    MKCAP   a7, VEC_DATA + 4, 6
    yaddi   a7, a7, -4
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x1c
    vmv.s.x v0, t2
    VOLD
    vsetivli t2, 8, e16, m1, tu, mu
    VOK "vle16.v, elements out of bounds masked off", vle16.v v8, (a7), v0.t
    EXP_OLD
    EXP_COPY 4, s1, 4, 6
    CHECK_GROUP "vle16.v, elements out of bounds masked off: data", 1
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x58                    // elements 3, 4 and 6
    vmv.s.x v0, t2
    VOLD
    vsetivli t2, 8, e16, m1, tu, mu
    yaddi   t4, a7, 12
    VFAULT "vle16.v, element 6 active and out of bounds", CAUSE_CHERI_LOAD, 6, vle16.v v8, (a7), v0.t
    EXP_OLD
    EXP_COPY 6, s1, 6, 4
    CHECK_GROUP "vle16.v, element 6 active and out of bounds: data", 1
    // The same for a store: elements 3 and 4 are written, the rest kept.
    FILL    s4, VEC_OLD
    MKCAP   a7, VEC_DATA + 0x1004, 6
    yaddi   a7, a7, -4
    yaddi   t4, a7, 12
    vsetivli t2, 8, e16, m1, tu, mu
    VFAULT "vse16.v, element 6 active and out of bounds", CAUSE_CHERI_STORE, 6, vse16.v v16, (a7), v0.t
    EXP_OLD
    EXP_COPY 6, s1, 0x46, 4
    CHECK_MEM "vse16.v, element 6 active and out of bounds: memory", s4, 0x40
    // An active element below the base, after inactive ones.
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x0a                    // elements 1 and 3
    vmv.s.x v0, t2
    vsetivli t2, 8, e16, m1, tu, mu
    yaddi   t4, a7, 2
    VFAULT "vse16.v, element 1 below the base", CAUSE_CHERI_STORE, 1, vse16.v v16, (a7), v0.t
    // No element at all: nothing is checked.
    yhir    t2, a6
    yhiw    a7, a6, t2
    vsetivli t2, 8, e8, m1, ta, ma
    vmv.v.i v0, 0
    vsetivli t2, 8, e16, m1, tu, mu
    VOK "vle16.v, every element masked off, untagged", vle16.v v8, (a7), v0.t
    VOK "vse16.v, every element masked off, untagged", vse16.v v16, (a7), v0.t
    vsetivli t2, 0, e64, m1, tu, mu
    VOK "vle64.v, vl = 0, untagged", vle64.v v8, (a7)
    VOK "vse64.v, vl = 0, untagged", vse64.v v16, (a7)

    // Prestart elements are not checked: vstart = 2 of 4 32-bit elements,
    // elements 0 and 1 below the base.
    MKCAP   a7, VEC_DATA + 8, 8
    yaddi   a7, a7, -8
    VOLD
    vsetivli t2, 4, e32, m1, tu, mu
    csrwi   vstart, 2
    VOK "vle32.v, vstart = 2", vle32.v v8, (a7)
    EXP_OLD
    EXP_COPY 8, s1, 8, 8
    CHECK_GROUP "vle32.v, vstart = 2: data", 1
    vsetivli t2, 4, e32, m1, tu, mu
    yaddi   t4, a7, 4
    csrwi   vstart, 1
    VFAULT "vle32.v, vstart = 1", CAUSE_CHERI_LOAD, 1, vle32.v v8, (a7)
    yhir    t2, a6
    yhiw    a7, a6, t2
    csrwi   vstart, 4
    VOK "vle32.v, vstart = vl, untagged", vle32.v v8, (a7)

    // Across a 4 KiB boundary, the top on the boundary and past it.
    CAPAT   s4, VEC_DATA + 0xff0
    FILL    s4, VEC_OLD
    PATTERN s4
    MKCAP   a7, VEC_DATA + 0xff0, 16
    VOLD
    vsetivli t2, 8, e32, m2, tu, mu
    yaddi   t4, a7, 16
    VFAULT "vle32.v, top at a page boundary", CAUSE_CHERI_LOAD, 4, vle32.v v8, (a7)
    VFAULT "vse32.v, top at a page boundary", CAUSE_CHERI_STORE, 4, vse32.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s4, 0, 16
    CHECK_GROUP "vle32.v, top at a page boundary: data", 2
    MKCAP   a7, VEC_DATA + 0xff0, 28
    VOLD
    vsetivli t2, 8, e32, m2, tu, mu
    yaddi   t4, a7, 28
    VFAULT "vle32.v, top in the second page", CAUSE_CHERI_LOAD, 7, vle32.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s4, 0, 28
    CHECK_GROUP "vle32.v, top in the second page: data", 2

    // Low RAM.
    LABS    s4, ram_area
    PATTERN s4
    li      t0, 16
    ybndsw  a7, s4, t0
    VOLD
    vsetivli t2, 8, e32, m2, tu, mu
    yaddi   t4, a7, 16
    VFAULT "low RAM: vle32.v past the top", CAUSE_CHERI_LOAD, 4, vle32.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s4, 0, 16
    CHECK_GROUP "low RAM: vle32.v past the top: data", 2
    yaddi   a3, s1, 0x40
    vl2re8.v v16, (a3)
    FILL    s4, VEC_OLD
    VFAULT "low RAM: vse32.v past the top", CAUSE_CHERI_STORE, 4, vse32.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 16
    CHECK_MEM "low RAM: vse32.v past the top: memory", s4, 0x40
    li      t0, 32
    ybndsw  a7, s4, t0
    VOK "low RAM: vse32.v, exact bounds", vse32.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 32
    CHECK_MEM "low RAM: vse32.v, exact bounds: memory", s4, 0x40
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
