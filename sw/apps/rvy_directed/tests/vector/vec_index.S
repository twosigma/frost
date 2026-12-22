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

// Indexed loads and stores, ordered and unordered: each active element is
// checked at cs1 + the zero-extended index modulo 2^64. Indices above the
// top, below the base (a 64-bit index that wraps), and narrow indices, which
// are not sign-extended.
#include "rvy_test.h"
#include "vec.inc"

// The index group v24 from a table of this program.
.macro INDEX table, load:vararg
    LABS    t6, \table
    \load
.endm

    VEC_BEGIN "vec_index: indexed loads and stores"
    CAPAT   s4, VEC_DATA + 0x1000
    yaddi   a3, s1, 0x40
    vl2re8.v v16, (a3)
    // The tables are written here: low RAM is not loaded.
    LABS    t6, idx64
    li      t2, 0x38
    sd      t2, 0(t6)
    li      t2, -0x10
    sd      t2, 8(t6)
    li      t2, 0x40
    sd      t2, 16(t6)
    sd      zero, 24(t6)
    LABS    t6, idx8
    li      t2, 0x00f01008                  // bytes 08 10 f0 00
    sw      t2, 0(t6)
    li      t2, 0x0000fff000100008          // halfwords 8, 0x10, 0xfff0, 0
    sd      t2, 8(t6)

    // 64-bit indices 0x38, -0x10, 0x40 and 0 from VEC_DATA + 0x20.
    MKCAP   a6, VEC_DATA + 0x10, 0x58
    yaddi   a6, a6, 0x10
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    INDEX idx64, vle64.v v24, (t6)
    VOK "vluxei64.v, exact bounds", vluxei64.v v8, (a6), v24
    EXP_OLD
    EXP_COPY 0, s1, 0x58, 8
    EXP_COPY 8, s1, 0x10, 8
    EXP_COPY 16, s1, 0x60, 8
    EXP_COPY 24, s1, 0x20, 8
    CHECK_GROUP "vluxei64.v, exact bounds: data", 1
    // One byte less at the top: element 2.
    MKCAP   a7, VEC_DATA + 0x10, 0x57
    yaddi   a7, a7, 0x10
    yaddi   t4, a7, 0x40
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VFAULT "vluxei64.v, element 2 past the top", CAUSE_CHERI_LOAD, 2, vluxei64.v v8, (a7), v24
    VFAULT "vloxei64.v, element 2 past the top", CAUSE_CHERI_LOAD, 2, vloxei64.v v8, (a7), v24
    EXP_OLD
    EXP_COPY 0, s1, 0x58, 8
    EXP_COPY 8, s1, 0x10, 8
    CHECK_GROUP "vloxei64.v, element 2 past the top: data", 1
    // One byte more at the base: element 1.
    MKCAP   a7, VEC_DATA + 0x11, 0x57
    yaddi   a7, a7, 0xf
    yaddi   t4, a7, -0x10
    VFAULT "vloxei64.v, element 1 below the base", CAUSE_CHERI_LOAD, 1, vloxei64.v v8, (a7), v24
    // Stores.
    MKCAP   a7, VEC_DATA + 0x1010, 0x57
    yaddi   a7, a7, 0x10
    yaddi   t4, a7, 0x40
    FILL    s4, VEC_OLD
    VFAULT "vsuxei64.v, element 2 past the top", CAUSE_CHERI_STORE, 2, vsuxei64.v v16, (a7), v24
    EXP_OLD
    EXP_COPY 0x58, s1, 0x40, 8
    EXP_COPY 0x10, s1, 0x48, 8
    CHECK_MEM "vsuxei64.v, element 2 past the top: memory", s4, 0x80
    FILL    s4, VEC_OLD
    VFAULT "vsoxei64.v, element 2 past the top", CAUSE_CHERI_STORE, 2, vsoxei64.v v16, (a7), v24
    CHECK_MEM "vsoxei64.v, element 2 past the top: memory", s4, 0x80
    // Element 2 masked off: the rest completes.
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x0b
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    FILL    s4, VEC_OLD
    VOK "vsoxei64.v, element 2 masked off", vsoxei64.v v16, (a7), v24, v0.t
    EXP_COPY 0x20, s1, 0x58, 8
    CHECK_MEM "vsoxei64.v, element 2 masked off: memory", s4, 0x80

    // 8-bit indices 8, 0x10, 0xf0 and 0: 0xf0 is 240, not -16.
    MKCAP   a6, VEC_DATA, 0xf2
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    INDEX idx8, vle8.v v24, (t6)
    VOK "vluxei8.v, 16-bit data, exact bounds", vluxei8.v v8, (a6), v24
    EXP_OLD
    EXP_COPY 0, s1, 8, 2
    EXP_COPY 2, s1, 0x10, 2
    EXP_COPY 4, s1, 0xf0, 2
    EXP_COPY 6, s1, 0, 2
    CHECK_GROUP "vluxei8.v, 16-bit data, exact bounds: data", 1
    MKCAP   a7, VEC_DATA, 0xf0
    yaddi   t4, a7, 0xf0
    VFAULT "vluxei8.v, index 0xf0 past the top", CAUSE_CHERI_LOAD, 2, vluxei8.v v8, (a7), v24
    VFAULT "vsoxei8.v, index 0xf0 past the top", CAUSE_CHERI_STORE, 2, vsoxei8.v v8, (a7), v24
    // The same from the middle of the bounds: 0xf0 is not -16 either.
    yaddi   a7, a7, 0x20
    yaddi   t4, a7, 0xf0
    VFAULT "vloxei8.v, index 0xf0 from the middle", CAUSE_CHERI_LOAD, 2, vloxei8.v v8, (a7), v24
    // 16-bit indices.
    vsetivli zero, 4, e8, m1, tu, mu
    LABS    t6, idx8
    yaddi   t6, t6, 8
    vle16.v v24, (t6)
    li      t4, VEC_DATA + 0x20 + 0xfff0
    VFAULT "vluxei16.v, index 0xfff0", CAUSE_CHERI_LOAD, 2, vluxei16.v v8, (a7), v24

    // A 64-bit index wraps past 2^64: allowed with the root's infinite
    // bounds, out of bounds otherwise.
    LABS    s4, ram_area
    PATTERN s4
    LABS    t6, idx64
    li      t2, VEC_DATA
    neg     t2, t2
    add     t2, t2, s4
    sd      zero, 0(t6)
    sd      t2, 8(t6)
    CAPAT   a6, VEC_DATA
    VOLD
    vsetivli zero, 2, e64, m1, tu, mu
    vle64.v v24, (t6)
    VOK "vluxei64.v, root, element 1 wraps to low RAM", vluxei64.v v8, (a6), v24
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    EXP_COPY 8, s1, 0, 8
    CHECK_GROUP "vluxei64.v, root, element 1 wraps to low RAM: data", 1
    MKCAP   a7, VEC_DATA, 0x100
    mv      t4, s4
    VFAULT "vluxei64.v, element 1 wraps to low RAM", CAUSE_CHERI_LOAD, 1, vluxei64.v v8, (a7), v24
    VFAULT "vsuxei64.v, element 1 wraps to low RAM", CAUSE_CHERI_STORE, 1, vsuxei64.v v8, (a7), v24

    // Refused authorities.
    PMV     t4, a7
    yhir    t2, a7
    yhiw    a6, a7, t2
    VFAULT "vluxei64.v, untagged", CAUSE_CHERI_LOAD, 0, vluxei64.v v8, (a6), v24
    VFAULT "vsoxei64.v, untagged", CAUSE_CHERI_STORE, 0, vsoxei64.v v8, (a6), v24
    li      t2, PERM_W
    ypermc  a6, a7, t2
    VFAULT "vsuxei64.v without W", CAUSE_CHERI_STORE, 0, vsuxei64.v v8, (a6), v24
    li      t2, PERM_R
    ypermc  a6, a7, t2
    VFAULT "vloxei64.v without R", CAUSE_CHERI_LOAD, 0, vloxei64.v v8, (a6), v24

    // Low RAM.
    li      t0, 0x20
    ybndsw  a7, s4, t0
    vsetivli zero, 4, e32, m1, tu, mu
    vid.v   v24
    li      t2, 12
    vmul.vx v24, v24, t2                // 0, 12, 24, 36
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    yaddi   t4, a7, 36
    VFAULT "low RAM: vluxei32.v, element 3 out", CAUSE_CHERI_LOAD, 3, vluxei32.v v8, (a7), v24
    EXP_OLD
    EXP_COPY 0, s1, 0, 4
    EXP_COPY 4, s1, 12, 4
    EXP_COPY 8, s1, 24, 4
    CHECK_GROUP "low RAM: vluxei32.v, element 3 out: data", 1
    VFAULT "low RAM: vsoxei32.v, element 3 out", CAUSE_CHERI_STORE, 3, vsoxei32.v v8, (a7), v24
    VEC_END

    .bss
    .balign 16
idx64: .zero 32
idx8: .zero 16
ram_area: .zero VEC_AREA
