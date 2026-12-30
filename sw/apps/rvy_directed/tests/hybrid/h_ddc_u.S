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

// A narrow ddc in U-mode, with the Y enable set and clear: the same cause 33
// and 34 with the address, taken in M and delegated to S.
#include "rvy_test.h"

.macro U_PROBE
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    lla     t0, 801f
    csrw    CSR_MEPC, t0
    mret
801: TRAP_ARM 802f
    ld      a3, 0x100(s2)
802: mv     a5, s8
    mv      a6, s9
    TRAP_ARM 803f
    sd      a3, 0x100(s2)
803: mv     a7, s8
    TRAP_ARM 804f
    ld      a3, 0xf8(s2)
804: mv     t6, s8
    TO_MMODE
.endm

    TEST_BEGIN "h_ddc_u: a narrow ddc in U-mode"
    MKCAP   s1, DDR_SCRATCH, 0x100
    li      s2, DDR_SCRATCH
    csrw    CSR_MEDELEG, zero

    // Y = 0 for U (reset state).
    csrw    CSR_DDC, s1
    U_PROBE
    csrw    CSR_DDC, gp
    CHECK_EQ "U, Y = 0: load outside ddc", a5, CAUSE_CHERI_LOAD
    CHECK_EQ "U, Y = 0: mtval", a6, DDR_SCRATCH + 0x100
    CHECK_EQ "U, Y = 0: store outside ddc", a7, CAUSE_CHERI_STORE
    CHECK_EQ "U, Y = 0: load inside ddc", t6, -1
    // Y = 1 for U.
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    csrw    CSR_DDC, s1
    U_PROBE
    csrw    CSR_DDC, gp
    CHECK_EQ "U, Y = 1: load outside ddc", a5, CAUSE_CHERI_LOAD
    CHECK_EQ "U, Y = 1: mtval", a6, DDR_SCRATCH + 0x100
    CHECK_EQ "U, Y = 1: store outside ddc", a7, CAUSE_CHERI_STORE
    CHECK_EQ "U, Y = 1: load inside ddc", t6, -1
    // U narrows ddc itself and cannot widen it again.
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    lla     t0, u_code
    csrw    CSR_MEPC, t0
    mret
u_code:
    csrr    a4, CSR_DDC                     // the root, read in U
    csrw    CSR_DDC, s1
    TRAP_ARM 1f
    ld      a3, 0x100(s2)
1:  mv      a5, s8
    yaddrw  t5, s1, zero                    // address 0 from the narrow one: no tag
    csrw    CSR_DDC, a4
    TO_MMODE
    CHECK_EQ "U narrowed ddc: load outside", a5, CAUSE_CHERI_LOAD
    ytagr   s0, t5
    CHECK_EQ "U: no capability beyond the narrow one can be made from it", s0, 0
    TEST_END
