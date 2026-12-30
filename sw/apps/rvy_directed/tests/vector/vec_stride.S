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

// Strided loads and stores: every active element is checked on its own, at
// cs1 + i * rs2 modulo 2^64. Positive, zero and negative strides, the
// element that leaves the bounds, elements that come back into them, and
// element addresses that wrap.
#include "rvy_test.h"
#include "vec.inc"

    VEC_BEGIN "vec_stride: strided loads and stores"
    CAPAT   s4, VEC_DATA + 0x1000
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   a3, s1, 0x40
    vl1re8.v v16, (a3)

    // Positive: elements at 0, 24, 48, 72.
    li      t3, 24
    MKCAP   a6, VEC_DATA, 80
    MKCAP   a7, VEC_DATA, 72
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vlse64.v, stride 24, exact bounds", vlse64.v v8, (a6), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    EXP_COPY 8, s1, 24, 8
    EXP_COPY 16, s1, 48, 8
    EXP_COPY 24, s1, 72, 8
    CHECK_GROUP "vlse64.v, stride 24, exact bounds: data", 1
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   t4, a7, 72
    VFAULT "vlse64.v, stride 24, element 3 out", CAUSE_CHERI_LOAD, 3, vlse64.v v8, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    EXP_COPY 8, s1, 24, 8
    EXP_COPY 16, s1, 48, 8
    CHECK_GROUP "vlse64.v, stride 24, element 3 out: data", 1
    MKCAP   a7, VEC_DATA + 0x1000, 71
    FILL    s4, VEC_OLD
    yaddi   t4, a7, 72
    VFAULT "vsse64.v, stride 24, element 3 out", CAUSE_CHERI_STORE, 3, vsse64.v v16, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 8
    EXP_COPY 24, s1, 0x48, 8
    EXP_COPY 48, s1, 0x50, 8
    CHECK_MEM "vsse64.v, stride 24, element 3 out: memory", s4, 0x80

    // Zero stride: every element is the same access.
    MKCAP   a6, VEC_DATA, 2
    li      t3, 0
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    VOK "vlse16.v, stride 0", vlse16.v v8, (a6), t3
    VOK "vlse16.v, stride x0", vlse16.v v8, (a6), zero
    EXP_OLD
    EXP_COPY 0, s1, 0, 2
    EXP_COPY 2, s1, 0, 2
    EXP_COPY 4, s1, 0, 2
    EXP_COPY 6, s1, 0, 2
    CHECK_GROUP "vlse16.v, stride 0: data", 1
    MKCAP   a7, VEC_DATA, 1
    PMV     t4, a7
    VFAULT "vlse16.v, stride 0, one byte in bounds", CAUSE_CHERI_LOAD, 0, vlse16.v v8, (a7), t3
    VFAULT "vsse16.v, stride 0, one byte in bounds", CAUSE_CHERI_STORE, 0, vsse16.v v8, (a7), t3

    // Negative: elements at 0x40, 0x30, 0x20, 0x10.
    li      t3, -16
    MKCAP   a6, VEC_DATA + 0x10, 0x34
    yaddi   a6, a6, 0x30
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    VOK "vlse32.v, stride -16, exact bounds", vlse32.v v8, (a6), t3
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4
    EXP_COPY 4, s1, 0x30, 4
    EXP_COPY 8, s1, 0x20, 4
    EXP_COPY 12, s1, 0x10, 4
    CHECK_GROUP "vlse32.v, stride -16, exact bounds: data", 1
    MKCAP   a7, VEC_DATA + 0x21, 0x23
    yaddi   a7, a7, 0x1f
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    yaddi   t4, a7, -32
    VFAULT "vlse32.v, stride -16, element 2 below the base", CAUSE_CHERI_LOAD, 2, vlse32.v v8, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4
    EXP_COPY 4, s1, 0x30, 4
    CHECK_GROUP "vlse32.v, stride -16, element 2 below the base: data", 1

    // Both ends inside the bounds of one element and the middle outside:
    // elements at 0, 2^63 and 0 again.
    li      t3, 1 << 63
    MKCAP   a7, VEC_DATA, 16
    li      t4, VEC_DATA + (1 << 63)
    VOLD
    vsetivli zero, 3, e64, m1, tu, mu
    VFAULT "vlse64.v, stride 2^63, element 1 out", CAUSE_CHERI_LOAD, 1, vlse64.v v8, (a7), t3
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x05                    // element 1 masked off
    vmv.s.x v0, t2
    vsetivli zero, 3, e64, m1, tu, mu
    VOK "vlse64.v, stride 2^63, element 1 masked off", vlse64.v v8, (a7), t3, v0.t
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    EXP_COPY 16, s1, 0, 8
    CHECK_GROUP "vlse64.v, stride 2^63, element 1 masked off: data", 1
    // The mask chooses what is checked: only element 2 is out and active.
    li      t3, 8
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x0d
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   t4, a7, 16
    VFAULT "vlse64.v, element 2 out, element 1 masked off", CAUSE_CHERI_LOAD, 2, vlse64.v v8, (a7), t3, v0.t
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x03
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vsse64.v, elements 2 and 3 out and masked off", vsse64.v v8, (a7), t3, v0.t
    PATTERN s1

    // The address wraps past 2^64: with the infinite bounds of the root the
    // element is at the wrapped address; with a top of 2^64 it is out.
    LABS    t6, ram_area                // below 2^18
    PATTERN t6
    li      t3, VEC_DATA                // element 1 at the RAM's address
    neg     t3, t3
    add     t3, t3, t6
    CAPAT   a6, VEC_DATA
    VOLD
    vsetivli zero, 2, e64, m1, tu, mu
    VOK "vlse64.v, root, element 1 wraps to low RAM", vlse64.v v8, (a6), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    EXP_COPY 8, s1, 0, 8
    CHECK_GROUP "vlse64.v, root, element 1 wraps to low RAM: data", 1
    MKCAP   a7, VEC_DATA, 0x100
    mv      t4, t6
    VFAULT "vlse64.v, element 1 wraps to low RAM", CAUSE_CHERI_LOAD, 1, vlse64.v v8, (a7), t3
    MKCAP   a7, 0xffffffff00000000, 0x100000000
    li      t2, -8
    yaddrw  a7, a7, t2
    ytagr   a3, a7
    CHECK_EQ "a capability with top 2^64 and address -8", a3, 1
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x02                    // element 0, at -8, masked off
    vmv.s.x v0, t2
    vsetivli zero, 2, e64, m1, tu, mu
    li      t3, 8
    li      t4, 0
    VFAULT "vlse64.v, top 2^64, element 1 at 0", CAUSE_CHERI_LOAD, 1, vlse64.v v8, (a7), t3, v0.t
    VFAULT "vle64.v, top 2^64, element 1 at 0", CAUSE_CHERI_LOAD, 1, vle64.v v8, (a7), v0.t
    VFAULT "vse64.v, top 2^64, element 1 at 0", CAUSE_CHERI_STORE, 1, vse64.v v8, (a7), v0.t

    // Refused authorities, and none asked for when no element is active.
    MKCAP   a6, VEC_DATA, 0x100
    PMV     t4, a6
    yhir    t2, a6
    yhiw    a7, a6, t2
    VFAULT "vlse64.v, untagged", CAUSE_CHERI_LOAD, 0, vlse64.v v8, (a7), t3
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VFAULT "vsse64.v without W", CAUSE_CHERI_STORE, 0, vsse64.v v8, (a7), t3
    li      t2, PERM_R
    ypermc  a7, a6, t2
    VFAULT "vlse64.v without R", CAUSE_CHERI_LOAD, 0, vlse64.v v8, (a7), t3
    yseale  a7, a6
    VFAULT "vsse64.v, sealed", CAUSE_CHERI_STORE, 0, vsse64.v v8, (a7), t3
    yhiw    a7, a6, t2
    vsetivli zero, 0, e64, m1, tu, mu
    VOK "vlse64.v, vl = 0, untagged", vlse64.v v8, (a7), t3

    // Low RAM.
    LABS    s4, ram_area
    li      t0, 40
    ybndsw  a7, s4, t0
    li      t3, 20
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    yaddi   t4, a7, 40
    VFAULT "low RAM: vlse32.v, element 2 out", CAUSE_CHERI_LOAD, 2, vlse32.v v8, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 4
    EXP_COPY 4, s1, 20, 4
    CHECK_GROUP "low RAM: vlse32.v, element 2 out: data", 1
    FILL    s4, VEC_OLD
    VFAULT "low RAM: vsse32.v, element 2 out", CAUSE_CHERI_STORE, 2, vsse32.v v16, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4
    EXP_COPY 20, s1, 0x44, 4
    CHECK_MEM "low RAM: vsse32.v, element 2 out: memory", s4, 0x40
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
