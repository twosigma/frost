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

// The pointer mode across trap entry and return in M-mode, all four pairs of
// (interrupted mode, handler mode): entry takes the mode from mtvec, mepc
// saves the interrupted PCC with its mode, MRET restores it.
#include "rvy_test.h"

// One trap. The handler records its own mode in a6 (1 = capability mode),
// the saved mode in a7 (ymoder of mepc read whole) and skips the instruction.
.macro TRAP_HERE
    li      a6, -1
    li      a7, -1
    INSN32(0)
.endm

    TEST_BEGIN "h_trap_mode: pointer mode across M trap entry and MRET"
    csrr    s3, CSR_MTVEC

    // Handler in integer pointer mode (mtvec P = 1).
    lla     t2, handler
    csrw    CSR_MTVEC, t2
    TRAP_HERE
    auipc   a3, 0
    ytagr   s1, a6
    CHECK_EQ "int code, int handler: handler mode", s1, 0
    CHECK_EQ "int code, int handler: saved P", a7, 1
    ytagr   s0, a3
    CHECK_EQ "int code, int handler: resumed in integer pointer mode", s0, 0

    CAP_ON
    TRAP_HERE
    auipc   a3, 0
    CAP_OFF
    ytagr   s1, a6
    CHECK_EQ "cap code, int handler: handler mode", s1, 0
    CHECK_EQ "cap code, int handler: saved P", a7, 0
    ytagr   s0, a3
    CHECK_EQ "cap code, int handler: resumed in capability mode", s0, 1

    // Handler in capability mode (mtvec P = 0, written whole).
    lla     t2, handler
    yaddrw  a4, gp, t2
    li      t2, 0
    ymodew  a4, a4, t2
    CAP_ON
    csrw    CSR_MTVEC, a4
    CAP_OFF
    TRAP_HERE
    auipc   a3, 0
    ytagr   s1, a6
    CHECK_EQ "int code, cap handler: handler mode", s1, 1
    CHECK_EQ "int code, cap handler: saved P", a7, 1
    ytagr   s0, a3
    CHECK_EQ "int code, cap handler: resumed in integer pointer mode", s0, 0

    CAP_ON
    TRAP_HERE
    auipc   a3, 0
    CAP_OFF
    ytagr   s1, a6
    CHECK_EQ "cap code, cap handler: handler mode", s1, 1
    CHECK_EQ "cap code, cap handler: saved P", a7, 0
    ytagr   s0, a3
    CHECK_EQ "cap code, cap handler: resumed in capability mode", s0, 1

    // MRET takes the mode from mepc: a whole capability with the other mode
    // written to mepc switches mode on return.
    lla     t2, 1f
    yaddrw  a4, gp, t2
    li      t2, 0
    ymodew  a4, a4, t2                      // target in capability mode
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    CAP_ON
    csrw    CSR_MEPC, a4
    CAP_OFF
    mret                                    // from integer pointer mode
1:  auipc   a3, 0
    ymodeswi
    ytagr   s0, a3
    CHECK_EQ "mret to a capability-mode mepc from integer pointer mode", s0, 1
    lla     t2, 2f
    yaddrw  a4, gp, t2                      // P = 1
    li      t2, MSTATUS_MPP_M
    csrs    CSR_MSTATUS, t2
    CAP_ON
    csrw    CSR_MEPC, a4
    mret                                    // from capability mode
    CAP_OFF
2:  auipc   a3, 0
    ytagr   s0, a3
    CHECK_EQ "mret to an integer-pointer-mode mepc from capability mode", s0, 0
    csrw    CSR_MTVEC, s3
    j       done

    // The handler runs in either mode with the same instructions: AUIPC
    // gives a tagged result only in capability mode; the CSR accesses are
    // XLEN or YLEN by mode; YADDI works on either.
    .balign 4
handler:
    auipc   a6, 0
    csrr    s10, CSR_MEPC
    // The saved mode, from the whole mepc.
    ymodeswy
    csrr    a7, CSR_MEPC
    ymoder  a7, a7
    ytagr   s5, a6
    bnez    s5, 3f
    ymodeswi
3:  yaddi   s10, s10, 4
    csrw    CSR_MEPC, s10
    mret
done:
    TEST_END
