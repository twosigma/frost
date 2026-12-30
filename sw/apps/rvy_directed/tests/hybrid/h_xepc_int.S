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

// mepc and sepc written in integer pointer mode: the address is written and the
// metadata kept. An odd integer-pointer-mode write clears bit 0 as standard
// RV64 does and keeps the tag; a capability-width write, or any write made in
// capability mode, of an odd address clears the tag.
#include "rvy_test.h"

.macro EPC_CASES name, csr
    lla     t3, target
    yaddrw  s1, gp, t3
    CAP_ON
    csrw    \csr, s1
    CAP_OFF
    // Even integer write: tag and metadata kept.
    addi    t2, t3, 8
    csrw    \csr, t2
    csrr    a3, \csr
    CHECK_RR "\name: integer read is the address", a3, t2
    CAP_ON
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: even integer write keeps the tag", s0, 1
    yhir    s0, a4
    CHECK_EQ "\name: even integer write keeps the metadata", s0, META_ROOT_I
    // Address bit 1 set is fine (16-bit instructions exist).
    addi    t2, t3, 2
    csrw    \csr, t2
    CAP_ON
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: address bit 1 keeps the tag", s0, 1
    // Odd integer write: the even address is stored and the tag kept.
    addi    t2, t3, 1
    csrw    \csr, t2
    csrr    a3, \csr
    CHECK_RR "\name: odd integer write stores the even address", a3, t3
    CAP_ON
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: odd integer write keeps the tag", s0, 1
    yhir    s0, a4
    CHECK_EQ "\name: odd integer write keeps the metadata", s0, META_ROOT_I
    // csrrs of bit 0, in integer pointer mode and in capability mode.
    CAP_ON
    csrw    \csr, s1
    CAP_OFF
    csrsi   \csr, 1
    CAP_ON
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: integer-pointer-mode csrrsi of bit 0 keeps the tag", s0, 1
    CHECK_RR "\name: integer-pointer-mode csrrsi of bit 0 stores the even address", a4, t3
    CAP_ON
    csrw    \csr, s1
    csrsi   \csr, 1
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: capability-mode csrrsi of bit 0 clears the tag", s0, 0
    // An odd whole-capability write from capability mode.
    yaddi   a5, s1, 1
    CAP_ON
    csrw    \csr, a5
    csrr    a4, \csr
    CAP_OFF
    ytagr   s0, a4
    CHECK_EQ "\name: odd capability write clears the tag", s0, 0
.endm

    TEST_BEGIN "h_xepc_int: integer-pointer-mode writes to mepc and sepc"
    EPC_CASES "mepc", CSR_MEPC
    EPC_CASES "sepc", CSR_SEPC
    // The consequence for integer software: MRET after an odd integer
    // write returns to the even address.
    lla     t3, target
    yaddrw  s1, gp, t3
    CAP_ON
    csrw    CSR_MEPC, s1
    CAP_OFF
    addi    t2, t3, 1
    csrw    CSR_MEPC, t2
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    li      a4, 0
    TRAP_ARM_FULL 1f
    mret
1:  CHECK_NO_TRAP "mret after an odd integer write"
    CHECK_EQ "mret after an odd integer write: arrived", a4, 0x55
    // After an odd capability-width write it faults at the target.
    yaddi   a5, s1, 1
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    CAP_ON
    csrw    CSR_MEPC, a5
    CAP_OFF
    TRAP_ARM_FULL 3f
    mret
3:  CHECK_TRAP "mret after an odd capability write", CAUSE_CHERI_FETCH
    CHECK_TVAL "mret after an odd capability write", 0
    lla     t3, target
    CHECK_RR "mret after an odd capability write: mepc", s10, t3
    j       2f
target:
    li      a4, 0x55
    jr      s7
2:
    TEST_END
