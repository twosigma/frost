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

// A unit-stride access right behind older vector work that takes long. An
// implementation may prepare the younger access meanwhile; its check must
// decide before anything of it is loaded or stored, the older work completes
// with its own result, and a trap of the older work leaves nothing of the
// younger access.
#include "rvy_test.h"
#include "vec.inc"

// OLDER: v24 = 81 * (i + 1) in 4 registers, divided by 3 four times. The
// divisor is in v28. Leaves vl = VLMAX for e64, m4.
.macro OLDER
    vsetvli t2, zero, e64, m4, tu, mu
    vid.v   v24
    vadd.vi v24, v24, 1
    li      t2, 81
    vmul.vx v24, v24, t2
    vdivu.vv v24, v24, v28
    vdivu.vv v24, v24, v28
    vdivu.vv v24, v24, v28
    vdivu.vv v24, v24, v28
.endm
.macro CHECK_OLDER name
    csrw    vstart, zero
    vsetvli t2, zero, e64, m4, tu, mu
    vid.v   v4
    vadd.vi v4, v4, 1
    vmsne.vv v3, v24, v4
    vcpop.m a3, v3
    CHECK_EQ "\name: older work", a3, 0
.endm

    VEC_BEGIN "vec_prep: accesses behind older vector work"
    vsetvli t2, zero, e64, m4, tu, mu
    vmv.v.i v28, 3
    yaddi   a3, s1, 0x40
    vl4re8.v v16, (a3)
    CAPAT   s4, VEC_DATA + 0x1000
    MKCAP   a6, VEC_DATA, 4 * VLENB
    yhir    t2, a6
    yhiw    t6, a6, t2                  // untagged

    // The authority is refused as a whole.
    VOLD
    PMV     t4, t6
    OLDER
    VFAULT "vle64.v behind divides, untagged", CAUSE_CHERI_LOAD, 0, vle64.v v8, (t6)
    CHECK_OLDER "vle64.v behind divides, untagged"
    EXP_OLD
    CHECK_GROUP "vle64.v behind divides, untagged: data", 4
    li      t2, PERM_W
    CAPAT   a7, VEC_DATA + 0x1000
    ypermc  a7, a7, t2
    PMV     t4, a7
    FILL    s4, VEC_OLD
    OLDER
    VFAULT "vse64.v behind divides, no W", CAUSE_CHERI_STORE, 0, vse64.v v16, (a7)
    CHECK_OLDER "vse64.v behind divides, no W"
    CHECK_MEM "vse64.v behind divides, no W: memory", s4, 4 * VLENB

    // One byte past the top: the last element.
    MKCAP   a7, VEC_DATA, 4 * VLENB - 1
    VOLD
    OLDER
    yaddi   t4, a7, 4 * VLENB - 8
    VFAULT "vle64.v behind divides, last element out", CAUSE_CHERI_LOAD, VLENB / 2 - 1, vle64.v v8, (a7)
    CHECK_OLDER "vle64.v behind divides, last element out"
    EXP_OLD
    EXP_COPY 0, s1, 0, 4 * VLENB - 8
    CHECK_GROUP "vle64.v behind divides, last element out: data", 4
    MKCAP   a7, VEC_DATA + 0x1000, 4 * VLENB - 1
    FILL    s4, VEC_OLD
    yaddi   t4, a7, 4 * VLENB - 8
    OLDER
    VFAULT "vse64.v behind divides, last element out", CAUSE_CHERI_STORE, VLENB / 2 - 1, vse64.v v16, (a7)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4 * VLENB - 8
    CHECK_MEM "vse64.v behind divides, last element out: memory", s4, 4 * VLENB
    // The same with the bounds exact, and the first element out.
    VOLD
    OLDER
    VOK "vle64.v behind divides, exact bounds", vle64.v v8, (a6)
    CHECK_OLDER "vle64.v behind divides, exact bounds"
    EXP_OLD
    EXP_COPY 0, s1, 0, 4 * VLENB
    CHECK_GROUP "vle64.v behind divides, exact bounds: data", 4
    MKCAP   a7, VEC_DATA + 1, 4 * VLENB
    yaddi   a7, a7, -1
    PMV     t4, a7
    OLDER
    VFAULT "vle64.v behind divides, first element out", CAUSE_CHERI_LOAD, 0, vle64.v v8, (a7)

    // The base is made by the instruction just before.
    PMV     t4, a6
    yhir    t2, a6
    OLDER
    yhir    t2, a6
    yhiw    a7, a6, t2
    VFAULT "vle64.v, tag lost just before", CAUSE_CHERI_LOAD, 0, vle64.v v8, (a7)
    li      t3, 8
    yaddi   t4, a6, 4 * VLENB - 8
    OLDER
    yadd    a7, a6, t3
    // element n - 1 is at the top.
    yaddi   t4, a6, 4 * VLENB
    VFAULT "vle64.v, address moved just before", CAUSE_CHERI_LOAD, VLENB / 2 - 1, vle64.v v8, (a7)

    // Two accesses behind the divides: the first good, the second not.
    VOLD
    OLDER
    vsetivli zero, 4, e32, m1, tu, mu
    PMV     t4, t6
    TRAP_ARM 1f
    vle32.v v8, (a6)
2:  vle32.v v9, (t6)
    vle32.v v10, (a6)
1:  CHECK_TRAP "second of three loads", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "second of three loads", t4
    LADDR   t5, 2b
    CHECK_RR "second of three loads: mepc", s10, t5
    csrr    a3, vstart
    CHECK_EQ "second of three loads: vstart", a3, 0
    EXP_OLD
    EXP_COPY 0, s1, 0, 16
    CHECK_GROUP "only the first load is done: data", 4

    // The older access faults: the younger store, allowed by its own
    // authority, must not be seen.
    FILL    s4, VEC_OLD
    CAPAT   a7, VEC_DATA + 0x1000
    OLDER
    TRAP_ARM 1f
2:  vle64.v v8, (t6)
    vse64.v v16, (a7)
1:  CHECK_TRAP "older load refused", CAUSE_CHERI_LOAD
    LADDR   t5, 2b
    CHECK_RR "older load refused: mepc", s10, t5
    EXP_OLD
    CHECK_MEM "older load refused: the younger store", s4, 4 * VLENB
    // A strided one, late: its last element is out.
    MKCAP   a5, VEC_DATA, 8 * 7 + 7
    ymv     t6, a5
    li      t3, 8
    vsetivli zero, 8, e64, m4, tu, mu
    TRAP_ARM 1f
2:  vlse64.v v8, (t6), t3
    vse64.v v16, (a7)
1:  CHECK_TRAP "older strided load refused", CAUSE_CHERI_LOAD
    csrr    a3, vstart
    CHECK_EQ "older strided load refused: vstart", a3, 7
    csrw    vstart, zero
    EXP_OLD
    CHECK_MEM "older strided load refused: the younger store", s4, 4 * VLENB

    // The configuration changes between the older work and the access: with
    // the new vl the last element is in, then out.
    MKCAP   a7, VEC_DATA, 16
    OLDER
    vsetivli zero, 2, e64, m1, tu, mu
    VOK "vl made smaller just before", vle64.v v8, (a7)
    vsetivli zero, 2, e64, m1, tu, mu
    vdivu.vv v24, v24, v28
    vsetivli zero, 3, e64, m1, tu, mu
    yaddi   t4, a7, 16
    VFAULT "vl made larger just before", CAUSE_CHERI_LOAD, 2, vle64.v v8, (a7)
    // An older store into the bytes the load reads.
    vsetivli zero, 2, e64, m1, tu, mu
    MKCAP   a7, VEC_DATA + 0x1000, 16
    vmv.v.i v12, 5
    vdivu.vv v12, v12, v28
    vse64.v v12, (a7)
    vle64.v v8, (a7)
    vmv.x.s a3, v8
    CHECK_EQ "a load behind a store of a divide", a3, 1

    // One instruction, with an authority that alternates: 16 runs, the odd
    // ones untagged. Traps are counted, and values loaded without one.
    vsetivli zero, 4, e64, m1, tu, mu
    yhir    t2, a6
    yhiw    t6, a6, t2
    li      s0, 0
    li      t3, 16
    li      a4, 0
3:  andi    t2, t3, 1
    ymv     a7, a6
    beqz    t2, 4f
    ymv     a7, t6
4:  vmv.v.i v8, 0
    TRAP_ARM 6f
    vdivu.vv v12, v12, v28
    vle64.v v8, (a7)
6:  csrw    vstart, zero
    vmv.x.s a3, v8
    slli    s0, s0, 1
    li      t2, CAUSE_CHERI_LOAD
    bne     s8, t2, 7f
    addi    s0, s0, 1
    beqz    a3, 7f
    addi    a4, a4, 1                   // a refused load that loaded
7:  addi    t3, t3, -1
    bnez    t3, 3b
    mv      s4, a4
    CHECK_EQ "alternating authority: runs that trapped", s0, 0x5555
    CHECK_EQ "alternating authority: refused runs that loaded", s4, 0
    VEC_END
