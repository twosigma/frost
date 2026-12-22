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

// Pointer mode switches while senvcfg.PMM selects masking: an access is
// masked when it is made in integer pointer mode and never in capability
// pointer mode, also right behind the switch.
//
// RULED (expected/ruled/h_pm_modesw.txt): expected by hand; the model has no
// pointer masking.
#include "rvy_test.h"
#include "pm.inc"

#define DATA DDR_SCRATCH

// `tag` is what the masked bits of the pointers hold.
.macro MODES pre, pmm, tag
    SET_PMM \pmm
    li      t3, 0x1234
    sd      t3, 0(s1)
    CAPAT   a6, DATA                        // infinite, untagged address
    CAPAT   a7, \tag | DATA                 // infinite, tagged address
    MKCAP   t6, DATA, 8
    li      t4, \tag | DATA

    // One access in each mode through the same register.
    li      a3, 0
    PM_BEGIN gp
    ld      a3, 0(a7)
    PM_END
    CHECK_NO_TRAP "\pre integer pointer mode, tagged"
    CHECK_RR "\pre integer pointer mode, tagged: data", a3, t3
    PM_BEGIN gp
    CAP_ON
1:  ld      a3, 0(a7)
    PM_END
    CAP_OFF
    CHECK_TRAP "\pre capability mode, tagged", CAUSE_LOAD_ACCESS
    CHECK_TVAL_R "\pre capability mode, tagged", t4
    LADDR   t5, 1b
    CHECK_RR "\pre capability mode, tagged: mepc", s10, t5
    PM_BEGIN gp
    CAP_ON
    sd      a3, 0(a7)
    PM_END
    CAP_OFF
    CHECK_TRAP "\pre capability mode, tagged store", CAUSE_STORE_ACCESS
    CHECK_TVAL_R "\pre capability mode, tagged store", t4
    // A tagged address out of the authority's bounds.
    MKCAP   a5, DATA, 8
    li      t3, \tag | DATA
    yaddrw  a5, a5, t3
    ytagr   s0, a5
    CHECK_EQ "\pre a narrow capability loses its tag at the tagged address", s0, 0
    PM_BEGIN gp
    CAP_ON
    ld      a3, 0(a5)
    PM_END
    CAP_OFF
    CHECK_TRAP "\pre capability mode, narrow, tagged", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "\pre capability mode, narrow, tagged", t4
    PM_BEGIN zero
    CAP_ON
    ld      a3, 0(t6)
    PM_END
    CAP_OFF
    CHECK_NO_TRAP "\pre capability mode, exact authority"
    CHECK_EQ "\pre capability mode, exact authority: data", a3, 0x1234

    // Right behind a switch, each way, with a store ahead of the load.
    li      a4, 0x4321
    li      a3, 0
    PM_BEGIN t6
    CAP_ON
    sd      a4, 0(a6)
    CAP_OFF
    ld      a3, 0(a7)
    PM_END
    CHECK_NO_TRAP "\pre capability store, integer load"
    CHECK_EQ "\pre capability store, integer load: data", a3, 0x4321
    li      a4, 0x5678
    PM_BEGIN t6
    sd      a4, 0(a7)
    CAP_ON
    ld      a3, 0(a6)
    CAP_OFF
    PM_END
    CHECK_NO_TRAP "\pre integer store, capability load"
    CHECK_EQ "\pre integer store, capability load: data", a3, 0x5678
    PM_BEGIN t6
    sd      a4, 0(a7)
    CAP_ON
    sd      a4, 0(a7)
    PM_END
    CAP_OFF
    CHECK_TRAP "\pre integer store, tagged capability store", CAUSE_STORE_ACCESS
    CHECK_TVAL_R "\pre integer store, tagged capability store", t4

    // Sixteen rounds; s0 counts what went wrong.
    li      a5, 16
    li      s0, 0
3:  PM_BEGIN t6
    sd      a5, 0(a7)
    ld      a3, 0(a7)
    CAP_ON
    ld      a4, 0(a6)
    ld      a4, 0(a7)                       // refused
    PM_END
    CAP_OFF
    sub     a3, a3, a5
    snez    a3, a3
    add     s0, s0, a3
    sub     a4, a4, a5
    snez    a4, a4
    add     s0, s0, a4
    addi    t2, s8, -CAUSE_LOAD_ACCESS
    snez    t2, t2
    add     s0, s0, t2
    addi    a5, a5, -1
    bnez    a5, 3b
    CHECK_EQ "\pre sixteen rounds: errors", s0, 0

    // PMM written right ahead of an access in integer pointer mode.
    li      a4, ENVCFG_CBO | \pmm
    li      a5, ENVCFG_CBO
    li      t3, 0x9999
    PM_BEGIN t6
    csrw    CSR_SENVCFG, a5
    csrw    CSR_SENVCFG, a4
    sd      t3, 0(a7)
    ld      a3, 0(a7)
    csrw    CSR_SENVCFG, a5
2:  ld      a3, 0(a7)
    PM_END
    CHECK_RR "\pre PMM just set: data", a3, t3
    CHECK_TRAP "\pre PMM just cleared", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "\pre PMM just cleared", t4
    LADDR   t5, 2b
    CHECK_RR "\pre PMM just cleared: mepc", s10, t5
.endm

    TEST_BEGIN "h_pm_modesw: pointer mode switches with pointer masking on"
    li      s1, DATA
    MODES "PMLEN 7:", PMM_7, 0x5400000000000000
    MODES "PMLEN 16:", PMM_16, 0xa5c3000000000000

    // PMM reads back in either mode; capability mode only ignores it.
    SET_PMM PMM_7
    CAP_ON
    csrr    a3, CSR_SENVCFG
    CAP_OFF
    li      t2, PMM_16
    and     a3, a3, t2
    CHECK_EQ "PMM read in capability mode", a3, PMM_7

    // U-mode with the Y enable set, switching itself.
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    csrw    CSR_MEDELEG, zero
    li      t3, 0x2468
    sd      t3, 0(s1)
    CAPAT   a6, DATA
    CAPAT   a7, 0x5400000000000000 | DATA
    ENTER_LOWER 0, u_code
u_code:
    li      a3, 0
    li      a4, 0
    TRAP_ARM 1f
    ld      a3, 0(a7)
    CAP_ON
    ld      a4, 0(a6)
    ld      a4, 0(a7)
1:  CAP_OFF
    mv      a5, s8
    mv      t6, s9
    TO_MMODE
    CHECK_EQ "U: integer pointer mode, tagged: data", a3, 0x2468
    CHECK_EQ "U: capability mode: data", a4, 0x2468
    CHECK_EQ "U: capability mode, tagged: cause", a5, CAUSE_LOAD_ACCESS
    CHECK_EQ "U: capability mode, tagged: tval", t6, 0x5400000000000000 | DATA
    csrw    CSR_SENVCFG, zero
    TEST_END
