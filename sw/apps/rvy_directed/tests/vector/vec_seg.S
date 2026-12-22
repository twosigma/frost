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

// Segment loads and stores (unit-stride, strided, indexed, fault-only-first).
// The exception of a segment that leaves the bounds is that of its first
// field out of bounds: that field's address and the segment's index.
//
// RULED (expected/ruled/vec_seg.txt): the checks marked [FIELDS] state what
// the reference model does with the fields ahead of the failing one: it has
// loaded or stored them. FROST checks a whole segment before it accesses any
// field and leaves all of them alone.
#include "rvy_test.h"
#include "vec.inc"

    VEC_BEGIN "vec_seg: segment loads and stores"
    CAPAT   s4, VEC_DATA + 0x1000
    yaddi   a3, s1, 0x40
    vl4re8.v v16, (a3)

    // vlseg3e16: segments of 6 bytes, 4 of them. v8, v9 and v10 receive the
    // fields.
    MKCAP   a6, VEC_DATA, 24
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    VOK "vlseg3e16.v, exact bounds", vlseg3e16.v v8, (a6)
    .macro SEG3 segments
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    .if     \i < \segments
    EXP_COPY 2 * \i, s1, 6 * \i, 2
    EXP_COPY VLENB + 2 * \i, s1, 6 * \i + 2, 2
    EXP_COPY 2 * VLENB + 2 * \i, s1, 6 * \i + 4, 2
    .endif
    .endr
    .endm
    SEG3    4
    CHECK_GROUP "vlseg3e16.v, exact bounds: data", 4
    // The top at a segment's first byte: nothing of segment 2 is in bounds.
    MKCAP   a7, VEC_DATA, 12
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    yaddi   t4, a7, 12
    VFAULT "vlseg3e16.v, segment 2 out", CAUSE_CHERI_LOAD, 2, vlseg3e16.v v8, (a7)
    SEG3    2
    CHECK_GROUP "vlseg3e16.v, segment 2 out: data", 4
    // The top inside segment 2, in its last field.
    MKCAP   a7, VEC_DATA, 17
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    yaddi   t4, a7, 16
    VFAULT "vlseg3e16.v, segment 2 field 2 partly out", CAUSE_CHERI_LOAD, 2, vlseg3e16.v v8, (a7)
    SEG3    2
    EXP_COPY 4, s1, 12, 2
    EXP_COPY VLENB + 4, s1, 14, 2
    CHECK_GROUP "[FIELDS] vlseg3e16.v, segment 2 field 2 partly out: data", 4
    // The base inside segment 0: field 0 is the one that fails.
    MKCAP   a7, VEC_DATA + 2, 22
    yaddi   a7, a7, -2
    PMV     t4, a7
    VOLD
    vsetivli zero, 4, e16, m1, tu, mu
    VFAULT "vlseg3e16.v, segment 0 field 0 below the base", CAUSE_CHERI_LOAD, 0, vlseg3e16.v v8, (a7)
    EXP_OLD
    CHECK_GROUP "vlseg3e16.v, segment 0 field 0 below the base: data", 4
    // An out-of-bounds segment that is masked off.
    MKCAP   a7, VEC_DATA, 14
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x03
    vmv.s.x v0, t2
    vsetivli zero, 4, e16, m1, tu, mu
    VOK "vlseg3e16.v, segments 2 and 3 out and masked off", vlseg3e16.v v8, (a7), v0.t
    SEG3    2
    CHECK_GROUP "vlseg3e16.v, segments 2 and 3 out and masked off: data", 4

    // vsseg2e64: field 1 of segment 1 out. A capability lies under field 0
    // of that segment and one under the segment after it.
    MKCAP   a7, VEC_DATA + 0x1000, 28
    MKCAP   t6, VEC_DATA, 0x100
    FILL    s4, VEC_OLD
    sy      t6, 16(s4)
    sy      t6, 32(s4)
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   t4, a7, 24
    VFAULT "vsseg2e64.v, segment 1 field 1 partly out", CAUSE_CHERI_STORE, 1, vsseg2e64.v v16, (a7)
    ld      a3, 0(s4)
    ld      a4, 0x40(s1)
    CHECK_RR "vsseg2e64.v: segment 0 field 0", a3, a4
    ld      a3, 8(s4)
    ld      a4, 0x40 + VLENB(s1)
    CHECK_RR "vsseg2e64.v: segment 0 field 1", a3, a4
    ld      a3, 16(s4)
    ld      a4, 0x48(s1)
    CHECK_RR "[FIELDS] vsseg2e64.v: segment 1 field 0", a3, a4
    ly      a3, 16(s4)
    ytagr   a3, a3
    CHECK_EQ "[FIELDS] vsseg2e64.v: tag under segment 1", a3, 0
    ld      a3, 24(s4)
    yhir    a4, t6
    CHECK_RR "vsseg2e64.v: segment 1 field 1", a3, a4
    ly      a3, 32(s4)
    ytagr   a3, a3
    CHECK_EQ "vsseg2e64.v: tag under segment 2", a3, 1

    // Strided: segments of two words at 0, 20, 40.
    MKCAP   a7, VEC_DATA, 45
    li      t3, 20
    VOLD
    vsetivli zero, 3, e32, m1, tu, mu
    yaddi   t4, a7, 44
    VFAULT "vlsseg2e32.v, segment 2 field 1 partly out", CAUSE_CHERI_LOAD, 2, vlsseg2e32.v v8, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 4
    EXP_COPY VLENB, s1, 4, 4
    EXP_COPY 4, s1, 20, 4
    EXP_COPY VLENB + 4, s1, 24, 4
    EXP_COPY 8, s1, 40, 4
    CHECK_GROUP "[FIELDS] vlsseg2e32.v, segment 2 field 1 partly out: data", 2
    MKCAP   a7, VEC_DATA + 0x1000, 45
    FILL    s4, VEC_OLD
    vsetivli zero, 3, e32, m1, tu, mu
    yaddi   t4, a7, 44
    VFAULT "vssseg2e32.v, segment 2 field 1 partly out", CAUSE_CHERI_STORE, 2, vssseg2e32.v v16, (a7), t3
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4
    EXP_COPY 4, s1, 0x40 + VLENB, 4
    EXP_COPY 20, s1, 0x44, 4
    EXP_COPY 24, s1, 0x44 + VLENB, 4
    EXP_COPY 40, s1, 0x48, 4
    CHECK_MEM "[FIELDS] vssseg2e32.v, segment 2 field 1 partly out: memory", s4, 0x40

    // Indexed: segments of four bytes at 32, 16, 40.
    LABS    t6, idx
    li      t2, 0x00281020
    sw      t2, 0(t6)
    MKCAP   a7, VEC_DATA, 42
    VOLD
    vsetivli zero, 3, e8, m1, tu, mu
    vle8.v  v24, (t6)
    yaddi   t4, a7, 42
    VFAULT "vluxseg4ei8.v, segment 2 field 2 out", CAUSE_CHERI_LOAD, 2, vluxseg4ei8.v v8, (a7), v24
    EXP_OLD
    .irp    f, 0, 1, 2, 3
    EXP_COPY \f * VLENB, s1, 32 + \f, 1
    EXP_COPY \f * VLENB + 1, s1, 16 + \f, 1
    .endr
    EXP_COPY 2, s1, 40, 1
    EXP_COPY VLENB + 2, s1, 41, 1
    CHECK_GROUP "[FIELDS] vluxseg4ei8.v, segment 2 field 2 out: data", 4
    MKCAP   a7, VEC_DATA + 0x1000, 42
    FILL    s4, VEC_OLD
    vsetivli zero, 3, e8, m1, tu, mu
    yaddi   t4, a7, 42
    VFAULT "vsoxseg4ei8.v, segment 2 field 2 out", CAUSE_CHERI_STORE, 2, vsoxseg4ei8.v v16, (a7), v24
    EXP_OLD
    .irp    f, 0, 1, 2, 3
    EXP_COPY 32 + \f, s1, 0x40 + \f * VLENB, 1
    EXP_COPY 16 + \f, s1, 0x41 + \f * VLENB, 1
    .endr
    EXP_COPY 40, s1, 0x42, 1
    EXP_COPY 41, s1, 0x42 + VLENB, 1
    CHECK_MEM "[FIELDS] vsoxseg4ei8.v, segment 2 field 2 out: memory", s4, 0x40

    // Fault-only-first: a field out of bounds in segment 2 trims vl; in
    // segment 0 it traps, at that field.
    MKCAP   a7, VEC_DATA, 40
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vlseg2e64ff.v, segment 2 field 1 out", vlseg2e64ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "vlseg2e64ff.v, segment 2 field 1 out: vl", a3, 2
    vs2r.v  v8, (s2)
    ld      a3, 8(s2)
    ld      a4, 16(s1)
    CHECK_RR "vlseg2e64ff.v: segment 1 field 0", a3, a4
    ld      a3, VLENB + 8(s2)
    ld      a4, 24(s1)
    CHECK_RR "vlseg2e64ff.v: segment 1 field 1", a3, a4
    MKCAP   a7, VEC_DATA, 8
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   t4, a7, 8
    VFAULT "vlseg2e64ff.v, segment 0 field 1 out", CAUSE_CHERI_LOAD, 0, vlseg2e64ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "vlseg2e64ff.v, segment 0 field 1 out: vl", a3, 4
    EXP_OLD
    EXP_COPY 0, s1, 0, 8
    CHECK_GROUP "[FIELDS] vlseg2e64ff.v, segment 0 field 1 out: data", 2

    // Eight fields of eight bytes: the largest segment, its last field out.
    MKCAP   a7, VEC_DATA, 127
    VOLD
    vsetivli zero, 2, e64, m1, tu, mu
    yaddi   t4, a7, 120
    VFAULT "vlseg8e64.v, segment 1 field 7 partly out", CAUSE_CHERI_LOAD, 1, vlseg8e64.v v8, (a7)
    EXP_OLD
    .irp    f, 0, 1, 2, 3, 4, 5, 6, 7
    EXP_COPY \f * VLENB, s1, 8 * \f, 8
    .if     \f < 7
    EXP_COPY \f * VLENB + 8, s1, 64 + 8 * \f, 8
    .endif
    .endr
    CHECK_GROUP "[FIELDS] vlseg8e64.v, segment 1 field 7 partly out: data", 8

    // Refused authorities: the first field of the first segment.
    MKCAP   a6, VEC_DATA + 0x1000, 0x40
    PMV     t4, a6
    yhir    t2, a6
    yhiw    a7, a6, t2
    VFAULT "vlseg2e64.v, untagged", CAUSE_CHERI_LOAD, 0, vlseg2e64.v v8, (a7)
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VFAULT "vsseg2e64.v without W", CAUSE_CHERI_STORE, 0, vsseg2e64.v v8, (a7)
    li      t2, PERM_R
    ypermc  a7, a6, t2
    VFAULT "vlseg2e64.v without R", CAUSE_CHERI_LOAD, 0, vlseg2e64.v v8, (a7)

    // Low RAM.
    LABS    s4, ram_area
    PATTERN s4
    li      t0, 28
    ybndsw  a7, s4, t0
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    yaddi   t4, a7, 28
    VFAULT "low RAM: vlseg2e32.v, segment 3 field 1 out", CAUSE_CHERI_LOAD, 3, vlseg2e32.v v8, (a7)
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    EXP_COPY 4 * \i, s1, 8 * \i, 4
    .if     \i < 3
    EXP_COPY VLENB + 4 * \i, s1, 8 * \i + 4, 4
    .endif
    .endr
    CHECK_GROUP "[FIELDS] low RAM: vlseg2e32.v, segment 3 field 1 out: data", 2
    FILL    s4, VEC_OLD
    VFAULT "low RAM: vsseg2e32.v, segment 3 field 1 out", CAUSE_CHERI_STORE, 3, vsseg2e32.v v16, (a7)
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    EXP_COPY 8 * \i, s1, 0x40 + 4 * \i, 4
    .if     \i < 3
    EXP_COPY 8 * \i + 4, s1, 0x40 + VLENB + 4 * \i, 4
    .endif
    .endr
    CHECK_MEM "[FIELDS] low RAM: vsseg2e32.v, segment 3 field 1 out: memory", s4, 0x40
    VEC_END

    .bss
    .balign 16
idx: .zero 16
ram_area: .zero VEC_AREA
