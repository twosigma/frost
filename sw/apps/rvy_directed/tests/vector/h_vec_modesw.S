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

// Pointer mode switches between vector accesses: each access is authorised
// by the mode it is fetched in, ddc in integer pointer mode and cs1 in
// capability mode, also when it stands right behind the switch and older vector
// work is still running. A CSR write of ddc takes effect for the next access.
#include "rvy_test.h"
#include "vec.inc"

.macro OLDER
    vdivu.vv v24, v24, v28
    vdivu.vv v24, v24, v28
.endm
// The recorded trap of a refused load: element 0, tval in t4, mepc at 2b.
.macro REFUSED name
    CHECK_TRAP "\name", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "\name", t4
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, 0
    vmv.x.s a3, v8
    CHECK_EQ "\name: data", a3, 0
.endm
.macro LOADED name
    CHECK_NO_TRAP "\name"
    vmv.x.s a3, v8
    ld      a4, 0(s1)
    CHECK_RR "\name: data", a3, a4
.endm

    VEC_BEGIN "h_vec_modesw: mode switches between vector accesses"
    vsetivli zero, 4, e64, m1, tu, mu
    vmv.v.i v24, -1
    vmv.v.i v28, 3
    MKCAP   a6, VEC_DATA, 32
    yhir    t2, a6
    yhiw    a7, a6, t2                  // untagged, the same address
    mv      t4, s1

    // ddc null, cs1 good: allowed in capability mode, refused in the other.
    vmv.v.i v8, 0
    TRAP_ARM 1f
    csrw    CSR_DDC, zero
    CAP_ON
    vle64.v v8, (a6)
    CAP_OFF
1:  csrw    CSR_DDC, gp
    LOADED "capability mode, null ddc"
    vmv.v.i v8, 0
    TRAP_ARM 1f
    CAP_ON
    vle64.v v9, (a6)
    CAP_OFF
    csrw    CSR_DDC, zero
    vle64.v v8, (a6)
1:  csrw    CSR_DDC, gp
    REFUSED "integer pointer mode, null ddc"
    // ddc the root, cs1 untagged: the other way round.
    vmv.v.i v8, 0
    TRAP_ARM 1f
    vle64.v v8, (a7)
1:  LOADED "integer pointer mode, untagged rs1"
    vmv.v.i v8, 0
    TRAP_ARM 1f
    vle64.v v9, (a7)
    CAP_ON
    vle64.v v8, (a7)
1:  CAP_OFF
    REFUSED "capability mode, untagged cs1"

    // The same behind divides.
    vmv.v.i v8, 0
    TRAP_ARM 1f
    OLDER
    CAP_ON
    vle64.v v8, (a7)
1:  CAP_OFF
    REFUSED "capability mode behind divides, untagged cs1"
    vmv.v.i v8, 0
    TRAP_ARM 1f
    CAP_ON
    OLDER
    CAP_OFF
    vle64.v v8, (a7)
1:  LOADED "integer pointer mode behind divides, untagged rs1"
    vmv.v.i v8, 0
    TRAP_ARM 1f
    csrw    CSR_DDC, zero
    CAP_ON
    OLDER
    vle64.v v9, (a6)
    CAP_OFF
    vle64.v v8, (a6)
1:  csrw    CSR_DDC, gp
    REFUSED "integer pointer mode behind a capability-mode load, null ddc"

    // ddc written just before the access.
    vmv.v.i v8, 0
    MKCAP   t6, VEC_DATA, 16
    addi    t4, s1, 16
    TRAP_ARM 1f
    vle64.v v9, (s1)
    csrw    CSR_DDC, t6
    vle64.v v8, (s1)
1:  csrw    CSR_DDC, gp
    CHECK_TRAP "ddc made narrow just before", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "ddc made narrow just before", t4
    csrr    a3, vstart
    CHECK_EQ "ddc made narrow just before: vstart", a3, 2
    // The rest of it in the other mode, with an authority for the rest.
    MKCAP   t6, VEC_DATA + 16, 16
    yaddi   t6, t6, -16
    TRAP_ARM 1f
    CAP_ON
    vle64.v v8, (t6)
    CAP_OFF
1:  CHECK_NO_TRAP "restarted in capability mode"
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "restarted in capability mode: data", 1
    vsetivli zero, 4, e64, m1, tu, mu
    TRAP_ARM 1f
    csrw    CSR_DDC, zero
    csrw    CSR_DDC, gp
    vle64.v v8, (s1)
1:  LOADED "ddc made whole just before"

    // Base x0: legal in integer pointer mode, reserved in capability mode.
    TRAP_ARM 1f
    vle64.v v8, (x0)
1:  CHECK_NO_TRAP "x0, integer pointer mode"
    TRAP_ARM 1f
    vle64.v v8, (x0)
    CAP_ON
2:  vle64.v v8, (x0)
1:  CAP_OFF
    CHECK_TRAP "x0, capability mode", CAUSE_ILLEGAL
    LADDR   t5, 2b
    CHECK_RR "x0, capability mode: mepc", s10, t5

    // Sixteen rounds of one load in each mode at one address, with an
    // authority that is good for that mode only.
    li      t3, 16
    li      s0, 0
    csrw    CSR_DDC, zero
3:  TRAP_ARM 4f
    CAP_ON
    vle64.v v8, (a6)
    vse64.v v8, (a6)
    CAP_OFF
4:  addi    t2, s8, 1                   // no trap
    snez    t2, t2
    add     s0, s0, t2
    TRAP_ARM 5f
    vle64.v v8, (a6)                    // refused, ddc is null
5:  addi    t2, s8, -CAUSE_CHERI_LOAD
    snez    t2, t2
    add     s0, s0, t2
    csrw    CSR_DDC, gp
    TRAP_ARM 6f
    vse64.v v8, (a7)                    // allowed, ddc is the root
    CAP_ON
    vse64.v v8, (a7)                    // refused, cs1 is untagged
6:  CAP_OFF
    addi    t2, s8, -CAUSE_CHERI_STORE
    snez    t2, t2
    add     s0, s0, t2
    csrw    CSR_DDC, zero
    addi    t3, t3, -1
    bnez    t3, 3b
    csrw    CSR_DDC, gp
    CHECK_EQ "sixteen rounds: accesses that went wrong", s0, 0
    VEC_END
