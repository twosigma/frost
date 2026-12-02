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

// Smstateen and the thread identifier CSRs: bit 3 (TIDC) of mstateen0
// controls access to stidc and utidc below M, and bit 3 of sstateen0
// controls U-mode access to utidc. A blocked access is an illegal
// instruction; M-mode is never blocked. Both bits reset to 0 and are
// writable; sstateen0.TIDC reads 0 while mstateen0.TIDC is 0. The reference
// profile has Smstateen and Ssstateen, with TIDC writable in both.
#include "rvy_test.h"

#define MSTATUS_MPP_U 0

// Run one instruction in S- or U-mode and return to M-mode:
// a5 = the cause of its trap (-1 if none), a6 = the trap value, a3 = rd.
.macro PROBE mpp, insn:vararg
    li      a3, -1
    ENTER_LOWER \mpp, 801f
801: TRAP_ARM 802f
    \insn
802: mv     a5, s8
    mv      a6, s9
    TO_MMODE
.endm
.macro BLOCKED name, bits
    CHECK_EQ "\name: cause", a5, CAUSE_ILLEGAL
    CHECK_EQ "\name: tval", a6, \bits
.endm
.macro ALLOWED name
    CHECK_EQ "\name: no trap", a5, -1
.endm

    TEST_BEGIN "stateen_tidc: mstateen0.TIDC and sstateen0.TIDC gate stidc and utidc"

    // Reset: both bits are 0.
    csrr    a3, CSR_MSTATEEN0
    andi    a3, a3, STATEEN_TIDC
    CHECK_EQ "mstateen0.TIDC resets to 0", a3, 0
    csrr    a3, CSR_SSTATEEN0
    CHECK_EQ "sstateen0 resets to 0", a3, 0

    // M-mode is never blocked.
    TRAP_ARM 1f
    li      t2, 0x55
    csrw    CSR_STIDC, t2
    li      t2, 0x66
    csrw    CSR_UTIDC, t2
    csrr    a3, CSR_STIDC
1:  CHECK_NO_TRAP "M, TIDC = 0: stidc"
    CHECK_EQ "M: stidc value", a3, 0x55
    TRAP_ARM 1f
    csrr    a3, CSR_UTIDC
1:  CHECK_NO_TRAP "M, TIDC = 0: utidc"
    CHECK_EQ "M: utidc value", a3, 0x66

    // mstateen0.TIDC = 0: S and U are blocked.
    PROBE   MSTATUS_MPP_S, csrr a3, CSR_STIDC
    BLOCKED "mTIDC=0: S csrr stidc", 0x17f026f3
    PROBE   MSTATUS_MPP_S, csrw CSR_STIDC, zero
    BLOCKED "mTIDC=0: S csrw stidc", 0x17f01073
    PROBE   MSTATUS_MPP_S, csrr a3, CSR_UTIDC
    BLOCKED "mTIDC=0: S csrr utidc", 0x07f026f3
    PROBE   MSTATUS_MPP_U, csrr a3, CSR_UTIDC
    BLOCKED "mTIDC=0 sTIDC=0: U csrr utidc", 0x07f026f3

    // sstateen0.TIDC reads 0 while mstateen0.TIDC is 0.
    li      s1, STATEEN_TIDC
    csrs    CSR_SSTATEEN0, s1
    csrr    a3, CSR_SSTATEEN0
    CHECK_EQ "sstateen0.TIDC reads 0 while mstateen0.TIDC is 0", a3, 0

    // The bits are writable.
    csrs    CSR_MSTATEEN0, s1
    csrr    a3, CSR_MSTATEEN0
    andi    a3, a3, STATEEN_TIDC
    CHECK_EQ "mstateen0.TIDC can be set", a3, STATEEN_TIDC
    csrc    CSR_SSTATEEN0, s1
    csrr    a3, CSR_SSTATEEN0
    CHECK_EQ "sstateen0.TIDC can be cleared", a3, 0

    // mstateen0.TIDC = 1, sstateen0.TIDC = 0: S has both, U neither.
    PROBE   MSTATUS_MPP_S, csrr a3, CSR_STIDC
    ALLOWED "mTIDC=1: S csrr stidc"
    CHECK_EQ "mTIDC=1: S stidc value", a3, 0x55
    li      t2, 0x77
    PROBE   MSTATUS_MPP_S, csrw CSR_STIDC, t2
    ALLOWED "mTIDC=1: S csrw stidc"
    csrr    a3, CSR_STIDC
    CHECK_EQ "stidc written from S", a3, 0x77
    PROBE   MSTATUS_MPP_S, csrr a3, CSR_UTIDC
    ALLOWED "mTIDC=1 sTIDC=0: S csrr utidc"
    CHECK_EQ "mTIDC=1: S utidc value", a3, 0x66
    PROBE   MSTATUS_MPP_U, csrr a3, CSR_UTIDC
    BLOCKED "mTIDC=1 sTIDC=0: U csrr utidc", 0x07f026f3

    // Both bits set: U has utidc, and still not stidc.
    csrs    CSR_SSTATEEN0, s1
    csrr    a3, CSR_SSTATEEN0
    CHECK_EQ "sstateen0.TIDC can be set", a3, STATEEN_TIDC
    PROBE   MSTATUS_MPP_U, csrr a3, CSR_UTIDC
    ALLOWED "mTIDC=1 sTIDC=1: U csrr utidc"
    CHECK_EQ "mTIDC=1 sTIDC=1: U utidc value", a3, 0x66
    PROBE   MSTATUS_MPP_U, csrr a3, CSR_STIDC
    BLOCKED "mTIDC=1 sTIDC=1: U csrr stidc", 0x17f026f3

    // mstateen0.TIDC = 0 again blocks U whatever sstateen0 holds.
    csrc    CSR_MSTATEEN0, s1
    csrr    a3, CSR_SSTATEEN0
    CHECK_EQ "sstateen0.TIDC reads 0 again", a3, 0
    PROBE   MSTATUS_MPP_U, csrr a3, CSR_UTIDC
    BLOCKED "mTIDC=0 again: U csrr utidc", 0x07f026f3
    PROBE   MSTATUS_MPP_S, csrr a3, CSR_STIDC
    BLOCKED "mTIDC=0 again: S csrr stidc", 0x17f026f3
    TRAP_ARM 1f
    csrr    a3, CSR_STIDC
1:  CHECK_NO_TRAP "M, TIDC = 0 again: stidc"
    TEST_END
