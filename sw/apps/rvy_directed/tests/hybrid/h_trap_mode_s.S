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

// The pointer mode across delegated traps and SRET: S and U code in either
// mode, the S handler in either mode (from stvec), sepc saving the mode,
// SRET restoring it.
#include "rvy_test.h"

.macro TRAP_HERE
    li      a6, -1
    li      a7, -1
    INSN32(0)
.endm

    TEST_BEGIN "h_trap_mode_s: pointer mode across S trap entry and SRET"
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    li      t2, 1 << CAUSE_ILLEGAL
    csrw    CSR_MEDELEG, t2
    lla     t2, s_handler
    csrw    CSR_STVEC, t2                   // address only: P = 1 from reset

    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    TRAP_HERE
    auipc   a3, 0
    ytagr   s1, a6
    CHECK_EQ "S int code, int handler: handler mode", s1, 0
    CHECK_EQ "S int code, int handler: saved P", a7, 1
    ytagr   s0, a3
    CHECK_EQ "S int code, int handler: resumed in integer pointer mode", s0, 0
    CAP_ON
    TRAP_HERE
    auipc   a3, 0
    CAP_OFF
    ytagr   s1, a6
    CHECK_EQ "S cap code, int handler: handler mode", s1, 0
    CHECK_EQ "S cap code, int handler: saved P", a7, 0
    ytagr   s0, a3
    CHECK_EQ "S cap code, int handler: resumed in capability mode", s0, 1

    // S handler in capability mode: stvec written whole, in S capability mode.
    csrr    a4, CSR_DDC
    lla     t2, s_handler
    yaddrw  a4, a4, t2
    li      t2, 0
    ymodew  a4, a4, t2
    CAP_ON
    csrw    CSR_STVEC, a4
    CAP_OFF
    TRAP_HERE
    auipc   a3, 0
    ytagr   s1, a6
    CHECK_EQ "S int code, cap handler: handler mode", s1, 1
    CHECK_EQ "S int code, cap handler: saved P", a7, 1
    ytagr   s0, a3
    CHECK_EQ "S int code, cap handler: resumed in integer pointer mode", s0, 0
    CAP_ON
    TRAP_HERE
    auipc   a3, 0
    CAP_OFF
    ytagr   s1, a6
    CHECK_EQ "S cap code, cap handler: handler mode", s1, 1
    CHECK_EQ "S cap code, cap handler: saved P", a7, 0
    ytagr   s0, a3
    CHECK_EQ "S cap code, cap handler: resumed in capability mode", s0, 1

    // SRET to U in capability mode: sepc written whole with P = 0.
    csrr    a4, CSR_DDC
    lla     t2, u_code
    yaddrw  a4, a4, t2
    li      t2, 0
    ymodew  a4, a4, t2
    li      t2, 1 << 8
    csrc    CSR_SSTATUS, t2                 // SPP = U
    CAP_ON
    csrw    CSR_SEPC, a4
    CAP_OFF
    sret
u_code:
    .option capmode
    auipc   a3, 0
    TRAP_HERE
    auipc   a4, 0
    CAP_OFF
    ytagr   s0, a3
    CHECK_EQ "sret to a capability-mode sepc: U in capability mode", s0, 1
    ytagr   s1, a6
    CHECK_EQ "U cap code, cap handler: handler mode", s1, 1
    CHECK_EQ "U cap code, cap handler: saved P", a7, 0
    ytagr   s0, a4
    CHECK_EQ "U cap code: resumed in capability mode", s0, 1
    TRAP_HERE
    auipc   a3, 0
    ytagr   s0, a3
    CHECK_EQ "U int code: resumed in integer pointer mode", s0, 0
    CHECK_EQ "U int code: saved P", a7, 1
    TO_MMODE
    CHECK_EQ "back in M", s8, CAUSE_ECALL_U
    csrw    CSR_MEDELEG, zero
    j       done

    .balign 4
s_handler:
    auipc   a6, 0
    csrr    s10, CSR_SEPC
    ymodeswy
    csrr    a7, CSR_SEPC
    ymoder  a7, a7
    ytagr   s5, a6
    bnez    s5, 3f
    ymodeswi
3:  yaddi   s10, s10, 4
    csrw    CSR_SEPC, s10
    sret
done:
    TEST_END
