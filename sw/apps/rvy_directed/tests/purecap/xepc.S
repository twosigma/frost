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

// mepc and sepc: an odd address written at YLEN or at XLEN clears the tag;
// even addresses keep it; the cleared tag makes the return fault.
#include "rvy_test.h"

.macro EPC_CASES name, csr
    LADDR   s1, target
    csrw    \csr, s1
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: even capability write keeps the tag", s0, 1
    yeq     s0, a3, s1
    CHECK_EQ "\name: reads back whole", s0, 1
    yaddi   s2, s1, 2
    csrw    \csr, s2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: address bit 1 set keeps the tag", s0, 1
    yaddi   s2, s1, 1
    csrw    \csr, s2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: odd capability write clears the tag", s0, 0
    CHECK_RR "\name: odd write stores the even address", a3, s1
    yhir    a4, a3
    yhir    a5, s1
    CHECK_RR "\name: odd write keeps the metadata", a4, a5
    // XLEN writes: CSRRS, CSRRC and the immediate forms write the address.
    csrw    \csr, s1
    li      t2, 4
    csrs    \csr, t2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrs even keeps the tag", s0, 1
    yaddi   t3, s1, 4
    CHECK_RR "\name: csrrs even address", a3, t3
    li      t2, 1
    csrs    \csr, t2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrs odd clears the tag", s0, 0
    CHECK_RR "\name: csrrs odd stores the even address", a3, t3
    csrw    \csr, s1
    csrsi   \csr, 1
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrsi odd clears the tag", s0, 0
    csrw    \csr, s1
    csrci   \csr, 1
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrci of a clear bit keeps the tag", s0, 1
    csrw    \csr, s1
    csrwi   \csr, 8
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrwi even keeps the tag", s0, 1
    CHECK_EQ "\name: csrrwi address", a3, 8
    csrw    \csr, s1
    csrwi   \csr, 9
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrwi odd clears the tag", s0, 0
    CHECK_EQ "\name: csrrwi odd stores the even address", a3, 8
    // csrrs with x0 does not write.
    csrw    \csr, s1
    csrrs   a3, \csr, zero
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrs x0 does not write", s0, 1
    // An untagged or sealed capability is stored as it is.
    yseale  s2, s1
    csrw    \csr, s2
    csrr    a3, \csr
    yeq     s0, a3, s2
    CHECK_EQ "\name: a sentry is stored whole", s0, 1
.endm

    TEST_BEGIN "xepc: odd writes to mepc and sepc clear the tag"
    EPC_CASES "mepc", CSR_MEPC
    EPC_CASES "sepc", CSR_SEPC

    // The return through a cleared tag faults at the target.
    LADDR   s1, target
    yaddi   s2, s1, 1
    csrw    CSR_MEPC, s2
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    TRAP_ARM 1f
    mret
1:  CHECK_TRAP "mret after an odd write", CAUSE_CHERI_FETCH
    CHECK_TVAL "mret after an odd write", 0
    CHECK_RR "mret after an odd write: mepc", s10, s1
    // The return through a sentry in mepc unseals it.
    yseale  s2, s1
    csrw    CSR_MEPC, s2
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    li      a4, 0
    TRAP_ARM 1f
    mret
1:  CHECK_NO_TRAP "mret through a sentry"
    CHECK_EQ "mret through a sentry: arrived", a4, 0x55
    j       2f
target:
    li      a4, 0x55
    jr      s7
2:
    TEST_END
