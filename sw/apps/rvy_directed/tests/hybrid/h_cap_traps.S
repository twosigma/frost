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

// Capability-mode faults on the hybrid build with an integer-pointer-mode
// handler: causes and mtval as in the purecap build; mepc keeps P = 0 so the
// return resumes in capability mode.
#include "rvy_test.h"
    TEST_BEGIN "h_cap_traps: capability-mode faults, integer-pointer-mode handler"

    MKCAP   s1, DDR_SCRATCH, 0x40
    yaddi   s3, s1, 0x40
    li      t2, PERM_W
    ypermc  s2, s1, t2

    lla     s7, 1f
    li      s8, -1
    li      s9, -1
    CAP_ON
    ld      a3, 0x40(s1)
1:  auipc   a4, 0
    CAP_OFF
    CHECK_TRAP "load out of bounds", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "load out of bounds", s3
    ytagr   s0, a4
    CHECK_EQ "resumed in capability mode", s0, 1
    lla     s7, 2f
    li      s8, -1
    li      s9, -1
    CAP_ON
    sd      a3, 0(s2)
2:  CAP_OFF
    CHECK_TRAP "store without W", CAUSE_CHERI_STORE
    CHECK_TVAL_R "store without W", s1
    // Fetch fault: a capability-mode jump to a capability without X. The
    // return goes through a whole capability (TRAP_ARM_FULL).
    lla     t3, 3f
    yaddrw  a3, gp, t3
    li      t2, PERM_X
    ypermc  a3, a3, t2
    TRAP_ARM_FULL 3f
    CAP_ON
    jr      a3
    CAP_OFF
3:  CHECK_TRAP "jump to a capability without X", CAUSE_CHERI_FETCH
    CHECK_TVAL "jump to a capability without X", 0
    // The saved mepc of a capability-mode fault, read whole.
    lla     s7, 4f
    li      s8, -1
    CAP_ON
    ld      a3, 0x40(s1)
4:  csrr    a5, CSR_MEPC
    CAP_OFF
    ymoder  s0, a5
    CHECK_EQ "the address-only return left P = 0 in mepc", s0, 0
    ytagr   s0, a5
    CHECK_EQ "mepc tagged", s0, 1
    // Delegated to S with the S handler in integer pointer mode.
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    li      t2, 1 << CAUSE_CHERI_LOAD
    csrw    CSR_MEDELEG, t2
    lla     t2, s_handler
    csrw    CSR_STVEC, t2
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    li      a5, -1
    lla     a7, 5f
    CAP_ON
    ld      a3, 0x40(s1)
5:  auipc   a4, 0
    CAP_OFF
    CHECK_EQ "S: scause", a5, CAUSE_CHERI_LOAD
    CHECK_RR "S: stval", a6, s3
    ytagr   s0, a4
    CHECK_EQ "S: resumed in capability mode", s0, 1
    // S in integer pointer mode: the fault comes from ddc with the same cause.
    csrr    t6, CSR_DDC
    li      a5, -1
    lla     a7, 6f
    csrw    CSR_DDC, s1
    ld      a3, 0x40(s2)
6:  csrw    CSR_DDC, t6
    CHECK_EQ "S integer pointer mode under a narrow ddc: scause", a5, CAUSE_CHERI_LOAD
    CHECK_RR "S integer pointer mode under a narrow ddc: stval", a6, s3
    TO_MMODE
    csrw    CSR_MEDELEG, zero
    j       done
    .balign 4
s_handler:
    csrr    a5, CSR_SCAUSE
    csrr    a6, CSR_STVAL
    csrw    CSR_SEPC, a7
    sret
done:
    TEST_END
