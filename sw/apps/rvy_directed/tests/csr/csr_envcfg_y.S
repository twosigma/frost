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

// The checks of sstc_test that fail with RVY on: reset values and WARL
// behaviour of menvcfg and senvcfg, for bit 9 (Y). No RVY: reads zero.
// Purecap: read-only one. Hybrid: resets to 0 and is writable. One source for
// the three builds; the other bits are left to sstc_test.
#include "rvy_test.h"
#if defined(RVY_PROFILE_RVY0)
#define Y_RESET 0
#define Y_AFTER_SET 0
#define Y_AFTER_CLEAR 0
#elif defined(RVY_PROFILE_PURECAP)
#define Y_RESET ENVCFG_Y
#define Y_AFTER_SET ENVCFG_Y
#define Y_AFTER_CLEAR ENVCFG_Y
#else
#define Y_RESET 0
#define Y_AFTER_SET ENVCFG_Y
#define Y_AFTER_CLEAR 0
#endif

.macro Y_CASES name, csr
    csrr    s1, \csr
    CHECK_EQ "\name: reset value", s1, Y_RESET
    li      t2, -1
    csrw    \csr, t2
    csrr    s2, \csr                        // the all-ones readback
    andi    a3, s2, ENVCFG_Y
    CHECK_EQ "\name: Y after writing all ones", a3, Y_AFTER_SET
    csrw    \csr, zero
    csrr    a3, \csr
    CHECK_EQ "\name: after writing 0", a3, Y_AFTER_CLEAR
    // Setting and clearing Y alone moves no other bit.
    li      t2, ENVCFG_Y
    csrs    \csr, t2
    csrr    a3, \csr
    CHECK_EQ "\name: after setting Y alone", a3, Y_AFTER_SET
    csrc    \csr, t2
    csrr    a3, \csr
    CHECK_EQ "\name: after clearing Y alone", a3, Y_AFTER_CLEAR
    // The other bits of the all-ones readback do not depend on Y: writing
    // all ones without bit 9 gives the same value with Y as cleared.
    li      t2, ~ENVCFG_Y
    csrw    \csr, t2
    csrr    a3, \csr
    li      t3, ~ENVCFG_Y
    and     a4, s2, t3
    ori     a4, a4, Y_AFTER_CLEAR
    CHECK_RR "\name: all ones without Y", a3, a4
    csrw    \csr, zero
.endm

    TEST_BEGIN "csr_envcfg_y: the Y bit of menvcfg and senvcfg"
    Y_CASES "menvcfg", CSR_MENVCFG
    Y_CASES "senvcfg", CSR_SENVCFG
    // From S-mode: senvcfg behaves the same. Smstateen: mstateen0.ENVCFG
    // opens senvcfg to S.
    li      t0, STATEEN_ENVCFG
    csrs    CSR_MSTATEEN0, t0
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    li      t2, ENVCFG_Y
    csrs    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    andi    a3, a3, ENVCFG_Y
    csrc    CSR_SENVCFG, t2
    csrr    a4, CSR_SENVCFG
    andi    a4, a4, ENVCFG_Y
    TO_MMODE
    CHECK_EQ "S: senvcfg.Y after setting", a3, Y_AFTER_SET
    CHECK_EQ "S: senvcfg.Y after clearing", a4, Y_AFTER_CLEAR
    TEST_END
