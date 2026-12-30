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

// Whole-register and mask loads and stores. A whole-register access covers
// NFIELDS * VLEN / EEW elements whatever vl and vtype hold (a store has byte
// elements); a mask access covers ceil(vl / 8) bytes.
#include "rvy_test.h"
#include "vec.inc"

// n registers with the given element width for the load: exact bounds, then
// a top `short` bytes before the end.
.macro WHOLE n, eew, short
    CAPAT   s4, VEC_DATA + 0x1000
    MKCAP   a6, VEC_DATA, \n * VLENB
    MKCAP   a7, VEC_DATA, \n * VLENB - \short
    VOLD
    vsetivli zero, 1, e8, m1, tu, mu
    VOK "vl\n\()re\eew\().v, exact bounds", vl\n\()re\eew\().v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, \n * VLENB
    CHECK_GROUP "vl\n\()re\eew\().v, exact bounds: data", 8
    VOLD
    yaddi   t4, a7, ((\n * VLENB - \short) / (\eew / 8)) * (\eew / 8)
    VFAULT "vl\n\()re\eew\().v past the top", CAUSE_CHERI_LOAD, (\n * VLENB - \short) / (\eew / 8), vl\n\()re\eew\().v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, ((\n * VLENB - \short) / (\eew / 8)) * (\eew / 8)
    CHECK_GROUP "vl\n\()re\eew\().v past the top: data", 8
    MKCAP   a6, VEC_DATA + 0x1000, \n * VLENB
    MKCAP   a7, VEC_DATA + 0x1000, \n * VLENB - \short
    FILL    s4, VEC_OLD
    VOK "vs\n\()r.v, exact bounds", vs\n\()r.v v16, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, \n * VLENB
    CHECK_MEM "vs\n\()r.v, exact bounds: memory", s4, 0x140
    FILL    s4, VEC_OLD
    yaddi   t4, a7, \n * VLENB - \short
    VFAULT "vs\n\()r.v past the top", CAUSE_CHERI_STORE, \n * VLENB - \short, vs\n\()r.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, \n * VLENB - \short
    CHECK_MEM "vs\n\()r.v past the top: memory", s4, 0x140
.endm

    VEC_BEGIN "vec_whole: whole-register and mask loads and stores"
    yaddi   a3, s1, 0x40
    vl8re8.v v16, (a3)

    WHOLE   1, 64, 4
    WHOLE   2, 32, 16
    WHOLE   4, 16, 33
    WHOLE   8, 8, 1

    // vl = 0 and vill do not empty a whole-register access.
    MKCAP   a6, VEC_DATA, VLENB
    yhir    t2, a6
    yhiw    a7, a6, t2
    PMV     t4, a7
    vsetivli zero, 0, e8, m1, tu, mu
    VFAULT "vl1re64.v, vl = 0, untagged", CAUSE_CHERI_LOAD, 0, vl1re64.v v8, (a7)
    VFAULT "vs1r.v, vl = 0, untagged", CAUSE_CHERI_STORE, 0, vs1r.v v8, (a7)
    li      t2, -1
    vsetvl  zero, zero, t2
    csrr    a3, vtype
    srli    a3, a3, 63
    CHECK_EQ "vill is set", a3, 1
    VOK "vl1re64.v, vill", vl1re64.v v8, (a6)
    VFAULT "vl1re64.v, vill, untagged", CAUSE_CHERI_LOAD, 0, vl1re64.v v8, (a7)
    // vstart: elements before it are not checked; none left, no check.
    yaddi   a7, a6, VLENB - 8
    li      t0, 8
    ybndsw  a7, a7, t0
    yaddi   a7, a7, -(VLENB - 8)
    VOLD
    csrwi   vstart, VLENB / 8 - 1
    VOK "vl1re64.v, vstart at the last element", vl1re64.v v8, (a7)
    EXP_OLD
    EXP_COPY VLENB - 8, s1, VLENB - 8, 8
    CHECK_GROUP "vl1re64.v, vstart at the last element: data", 1

    // Permissions.
    MKCAP   a6, VEC_DATA + 0x1000, VLENB
    PMV     t4, a6
    li      t2, PERM_R
    ypermc  a7, a6, t2
    VFAULT "vl1re8.v without R", CAUSE_CHERI_LOAD, 0, vl1re8.v v8, (a7)
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VFAULT "vs1r.v without W", CAUSE_CHERI_STORE, 0, vs1r.v v8, (a7)

    // Mask accesses: vl = 17 is three bytes.
    MKCAP   a6, VEC_DATA, 3
    MKCAP   a7, VEC_DATA, 2
    VOLD
    li      t3, 17
    vsetvli zero, t3, e8, m2, tu, mu
    VOK "vlm.v, vl = 17, three bytes", vlm.v v8, (a6)
    vs1r.v  v8, (s2)
    EXP_OLD
    EXP_COPY 0, s1, 0, 3
    CHECK_MEM "vlm.v, vl = 17: data", s2, 3
    VOLD
    vsetvli zero, t3, e8, m2, tu, mu
    yaddi   t4, a7, 2
    VFAULT "vlm.v, vl = 17, two bytes", CAUSE_CHERI_LOAD, 2, vlm.v v8, (a7)
    vs1r.v  v8, (s2)
    EXP_OLD
    EXP_COPY 0, s1, 0, 2
    CHECK_MEM "vlm.v, vl = 17, two bytes: data", s2, 2
    MKCAP   a6, VEC_DATA + 0x1000, 3
    MKCAP   a7, VEC_DATA + 0x1000, 2
    FILL    s4, VEC_OLD
    VOK "vsm.v, vl = 17, three bytes", vsm.v v16, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 3
    CHECK_MEM "vsm.v, vl = 17: memory", s4, 0x20
    FILL    s4, VEC_OLD
    yaddi   t4, a7, 2
    VFAULT "vsm.v, vl = 17, two bytes", CAUSE_CHERI_STORE, 2, vsm.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 2
    CHECK_MEM "vsm.v, vl = 17, two bytes: memory", s4, 0x20
    yhir    t2, a6
    yhiw    a7, a6, t2
    PMV     t4, a7
    VFAULT "vlm.v, untagged", CAUSE_CHERI_LOAD, 0, vlm.v v8, (a7)
    VFAULT "vsm.v, untagged", CAUSE_CHERI_STORE, 0, vsm.v v8, (a7)
    vsetivli zero, 0, e8, m1, tu, mu
    VOK "vlm.v, vl = 0, untagged", vlm.v v8, (a7)
    VOK "vsm.v, vl = 0, untagged", vsm.v v8, (a7)

    // Low RAM.
    LABS    s4, ram_area
    PATTERN s4
    li      t0, 24
    ybndsw  a7, s4, t0
    VOLD
    yaddi   t4, a7, 24
    VFAULT "low RAM: vl1re64.v past the top", CAUSE_CHERI_LOAD, 3, vl1re64.v v8, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_GROUP "low RAM: vl1re64.v past the top: data", 1
    FILL    s4, VEC_OLD
    VFAULT "low RAM: vs1r.v past the top", CAUSE_CHERI_STORE, 24, vs1r.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 24
    CHECK_MEM "low RAM: vs1r.v past the top: memory", s4, 0x40
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
