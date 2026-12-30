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

// A copy of a base register and a load through the copy, dispatched together
// (see tests/purecap/copypair.S), in integer pointer mode and across mode
// switches. In integer pointer mode ddc authorises the load at the copy's
// address, so the pair loads, whatever the source register holds, and faults
// when ddc does not reach. The same two instructions fault in capability mode.
// The load's own mode decides, also when it follows a switch directly.
#include "rvy_test.h"

.macro COPY
    .4byte  0x00090693                      // addi a3, s2, 0
.endm

    TEST_BEGIN "h_copypair: a load through a copy of its base, by pointer mode"

    li      s4, DDR_SCRATCH2
    li      t0, 0x5a17
    sd      t0, 0(s4)
    MKCAP   s2, DDR_SCRATCH2, 0x100

.macro ROUND n
    // Integer pointer mode, a capability in the source: ddc authorises.
    TRAP_ARM 1f
    li      a4, 0
    .balign 16
    .rept \n
    nop
    .endr
    COPY
    ld      a4, 0(a3)
1:  CHECK_NO_TRAP "integer pointer mode, word \n"
    CHECK_EQ "integer pointer mode, word \n: value", a4, 0x5a17
    // Integer pointer mode with a ddc that does not reach: the source's
    // authority does not count.
    li      a4, 0
    TRAP_ARM 2f
    csrw    CSR_DDC, zero
    .balign 16
    .rept \n
    nop
    .endr
    COPY
    ld      a4, 0(a3)
2:  csrw    CSR_DDC, gp
    CHECK_TRAP "integer pointer mode, null ddc, word \n", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "integer pointer mode, null ddc, word \n", s4
    // The switch to capability mode just before the pair.
    lla     s7, 3f
    li      s8, -1
    li      s9, -1
    .balign 16
    .rept \n
    nop
    .endr
    CAP_ON
    COPY
    ld      a4, 0(a3)
3:  CAP_OFF
    CHECK_TRAP "switch to capability mode, word \n", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "switch to capability mode, word \n", s4
    // The switch back to integer pointer mode just before the pair.
    li      a4, 0
    lla     s7, 4f
    li      s8, -1
    CAP_ON
    ymv     a5, s2
    .balign 16
    .rept \n
    nop
    .endr
    CAP_OFF
    COPY
    ld      a4, 0(a3)
4:  CHECK_NO_TRAP "switch to integer pointer mode, word \n"
    CHECK_EQ "switch to integer pointer mode, word \n: value", a4, 0x5a17
    // Capability mode, a copy that keeps the capability.
    li      a4, 0
    lla     s7, 5f
    li      s8, -1
    CAP_ON
    ymv     a3, s2
    ld      a4, 0(a3)
5:  CAP_OFF
    CHECK_NO_TRAP "capability mode, ymv, word \n"
    CHECK_EQ "capability mode, ymv, word \n: value", a4, 0x5a17
.endm
    ROUND 0
    ROUND 1
    ROUND 2
    ROUND 3
    TEST_END
