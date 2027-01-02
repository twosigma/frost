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

// Capability-width CSR accesses in capability pointer mode. The envcfg.Y
// fields stay writable and the reserved capability encodings trap in M.
#include "rvy_test.h"

.macro YCSR_CASES name, csr
    csrw    \csr, s1
    csrr    a3, \csr
    yeq     s0, a3, s1
    CHECK_EQ "\name: holds a capability", s0, 1
    csrrw   a3, \csr, s2
    yeq     s0, a3, s1
    CHECK_EQ "\name: csrrw returns the old capability", s0, 1
    csrr    a3, \csr
    yeq     s0, a3, s2
    CHECK_EQ "\name: csrrw wrote the new capability", s0, 1
    // XLEN forms: the address is written, the metadata kept.
    csrw    \csr, s1
    li      t2, 0x8
    csrs    \csr, t2
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrs keeps the tag", s0, 1
    CHECK_EQ "\name: csrrs address", a3, DDR_SCRATCH + 8
    csrc    \csr, t2
    csrr    a3, \csr
    yeq     s0, a3, s1
    CHECK_EQ "\name: csrrc restores the capability", s0, 1
    csrwi   \csr, 5
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrwi to an unrepresentable address: tag clear", s0, 0
    CHECK_EQ "\name: csrrwi address", a3, 5
    yhir    a4, a3
    yhir    a5, s1
    CHECK_RR "\name: csrrwi keeps the metadata", a4, a5
    // A sealed capability: stored whole; an address write clears the tag.
    yseale  a6, s1
    csrw    \csr, a6
    csrr    a3, \csr
    yeq     s0, a3, a6
    CHECK_EQ "\name: sealed stored whole", s0, 1
    csrsi   \csr, 1
    csrr    a3, \csr
    ytagr   s0, a3
    CHECK_EQ "\name: csrrsi on a sealed capability: tag clear", s0, 0
    csrw    \csr, zero
.endm

    TEST_BEGIN "csrcap: capability CSRs and envcfg.Y in capability pointer mode"
    MKCAP   s1, DDR_SCRATCH, 0x100
    MKCAP   s2, DDR_SCRATCH2, 0x40
    YCSR_CASES "mscratch", CSR_MSCRATCH
    YCSR_CASES "sscratch", CSR_SSCRATCH
    YCSR_CASES "mtidc", CSR_MTIDC
    YCSR_CASES "stidc", CSR_STIDC
    YCSR_CASES "utidc", CSR_UTIDC

    // misa.Y.
    csrr    a3, CSR_MISA
    srli    a3, a3, 24
    andi    a3, a3, 1
    CHECK_EQ "misa.Y", a3, 1
    // The entry code enables Y for S and U. Both bits can be cleared and set
    // from capability pointer mode without changing M-mode's mode.
    li      t2, ENVCFG_Y
    csrrc   a3, CSR_MENVCFG, t2
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "menvcfg.Y set at entry", a3, ENVCFG_Y
    csrr    a3, CSR_MENVCFG
    CHECK_EQ "menvcfg.Y clears", a3, 0
    csrr    a3, CSR_SENVCFG
    andi    a3, a3, ENVCFG_Y
    CHECK_EQ "senvcfg.Y set at entry", a3, ENVCFG_Y
    csrw    CSR_SENVCFG, zero
    csrr    a3, CSR_SENVCFG
    CHECK_EQ "senvcfg.Y clears", a3, 0
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    csrr    a3, CSR_MENVCFG
    CHECK_EQ "menvcfg.Y can be set", a3, ENVCFG_Y
    csrr    a3, CSR_SENVCFG
    CHECK_EQ "senvcfg.Y can be set", a3, ENVCFG_Y

    // Other reserved encodings of the RVY opcode.
    TRAP_ARM 1f
    INSN32(0xf48486fb)                      // funct7 1111010, funct5 01000
1:  CHECK_TRAP "reserved two-operand funct5", CAUSE_ILLEGAL
    TRAP_ARM 1f
    INSN32(0x2e0486fb)                      // yseale with rs1 field non-zero
1:  CHECK_TRAP "yseale with a non-zero rs1 field", CAUSE_ILLEGAL
    TRAP_ARM 1f
    INSN32(0xf01486fb)                      // yamask with funct5 non-zero
1:  CHECK_TRAP "yamask with a non-zero funct5", CAUSE_ILLEGAL
    TEST_END
