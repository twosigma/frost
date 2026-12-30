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

// The effective Y enable for U-mode is menvcfg.Y AND senvcfg.Y. The enable
// bits are writable and reset to 0; a write takes effect for the lower
// privilege only.
#include "rvy_test.h"

// Run one RVY instruction (ytagr a3, gp) and one ddc read in U-mode and
// return to M; a5 = cause of the first (-1 if none), a6 = of the second.
.macro PROBE_U
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    lla     t0, 801f
    csrw    CSR_MEPC, t0
    mret
801: TRAP_ARM 802f
    ytagr   a3, gp
802: mv     a5, s8
    TRAP_ARM 803f
    csrr    a4, CSR_DDC
803: mv     a6, s8
    TO_MMODE
.endm
.macro PROBE_S
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    lla     t0, 801f
    csrw    CSR_MEPC, t0
    mret
801: TRAP_ARM 802f
    ytagr   a3, gp
802: mv     a5, s8
    TRAP_ARM 803f
    csrr    a4, CSR_DDC
803: mv     a6, s8
    TO_MMODE
.endm

    TEST_BEGIN "h_y_off_u: menvcfg.Y, senvcfg.Y and the effective enable"

    // The bits: reset 0, writable, independent.
    csrr    a3, CSR_MENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y resets to 0", a3, 0
    csrr    a3, CSR_SENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "senvcfg.Y resets to 0", a3, 0
    li      s1, ENVCFG_Y
    csrs    CSR_SENVCFG, s1
    csrr    a3, CSR_SENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "senvcfg.Y can be set", a3, ENVCFG_Y
    csrr    a3, CSR_MENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y is independent", a3, 0

    // menvcfg.Y = 0, senvcfg.Y = 1: S and U disabled.
    PROBE_S
    CHECK_EQ "mY=0 sY=1: S ytagr illegal", a5, CAUSE_ILLEGAL
    CHECK_EQ "mY=0 sY=1: S ddc illegal", a6, CAUSE_ILLEGAL
    PROBE_U
    CHECK_EQ "mY=0 sY=1: U ytagr illegal", a5, CAUSE_ILLEGAL
    CHECK_EQ "mY=0 sY=1: U ddc illegal", a6, CAUSE_ILLEGAL

    // menvcfg.Y = 1, senvcfg.Y = 0: S enabled, U disabled.
    csrs    CSR_MENVCFG, s1
    csrc    CSR_SENVCFG, s1
    csrr    a3, CSR_MENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y can be set", a3, ENVCFG_Y
    csrr    a3, CSR_SENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "senvcfg.Y can be cleared", a3, 0
    PROBE_S
    CHECK_EQ "mY=1 sY=0: S ytagr legal", a5, -1
    CHECK_EQ "mY=1 sY=0: S ddc legal", a6, -1
    PROBE_U
    CHECK_EQ "mY=1 sY=0: U ytagr illegal", a5, CAUSE_ILLEGAL
    CHECK_EQ "mY=1 sY=0: U ddc illegal", a6, CAUSE_ILLEGAL

    // Both 1: U enabled; ddc needs neither privilege nor ASR.
    csrs    CSR_SENVCFG, s1
    PROBE_U
    CHECK_EQ "mY=1 sY=1: U ytagr legal", a5, -1
    CHECK_EQ "mY=1 sY=1: U ddc legal", a6, -1
    yeq     s0, a4, gp
    CHECK_EQ "mY=1 sY=1: U read ddc whole", s0, 1

    // S writes senvcfg.Y itself; the change is for U, not for S. Smstateen:
    // mstateen0.ENVCFG opens senvcfg to S.
    li      t0, STATEEN_ENVCFG
    csrs    CSR_MSTATEEN0, t0
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    lla     t0, s_code
    csrw    CSR_MEPC, t0
    mret
s_code:
    li      t2, ENVCFG_Y
    csrc    CSR_SENVCFG, t2
    TRAP_ARM 1f
    ytagr   a3, gp                          // S is still enabled
1:  mv      a5, s8
    csrr    a6, CSR_SENVCFG
    TO_MMODE
    CHECK_EQ "S cleared senvcfg.Y: S still enabled", a5, -1
    andi    a6, a6, ENVCFG_Y
    CHECK_EQ "S cleared senvcfg.Y: reads 0", a6, 0
    PROBE_U
    CHECK_EQ "after S cleared senvcfg.Y: U ytagr illegal", a5, CAUSE_ILLEGAL

    // M clears menvcfg.Y while it runs RVY instructions itself: no effect
    // on M.
    csrc    CSR_MENVCFG, s1
    TRAP_ARM 1f
    ytagr   a3, gp
    csrr    a4, CSR_DDC
    ymodeswy
    ymodeswi
1:  CHECK_NO_TRAP "M with menvcfg.Y = 0: RVY instructions and ddc"
    // U-mode with Y = 0 and a capability in a register: integer instructions
    // use its address; the tag is not observable but is cleared by a write.
    MKCAP   a7, DDR_SCRATCH, 0x100
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    lla     t0, u_code
    csrw    CSR_MEPC, t0
    mret
u_code:
    addi    a7, a7, 8                       // integer add
    mv      a5, gp                          // integer move of a capability
    TO_MMODE
    ytagr   s0, a7
    CHECK_EQ "U, Y = 0: addi cleared the tag", s0, 0
    CHECK_EQ "U, Y = 0: addi result", a7, DDR_SCRATCH + 8
    ytagr   s0, a5
    CHECK_EQ "U, Y = 0: mv cleared the tag", s0, 0
    TEST_END
