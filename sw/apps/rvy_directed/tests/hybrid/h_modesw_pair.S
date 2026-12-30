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

// A mode switch right behind a branch that is not taken. The fetch unit pairs
// such a branch with its successor, but a mode switch must not pair: dispatch
// would hold the pair for good. The same code runs in place in low RAM and
// from cached DDR, whose fetch predecode is made on another path, in M, S and
// U mode, with 32-bit and 16-bit branches at both halfword alignments.
#include "rvy_test.h"
#define ROUNDS 4

// Both switches, each behind a branch; the AUIPC after each shows the mode.
// Adds 1 to a5 for a capability-mode AUIPC after ymodeswy and 1 to a6 for an
// integer-pointer-mode one after ymodeswi.
.macro SWITCHES branch:vararg
    \branch
    ymodeswy
    .option capmode
    auipc   a3, 0
    \branch
    ymodeswi
    .option nocapmode
    auipc   a4, 0
    ytagr   a3, a3
    add     a5, a5, a3
    ytagr   a4, a4
    xori    a4, a4, 1
    add     a6, a6, a4
.endm

// Run the code at reg in the mode the caller is in and check it.
.macro CHECK_SWITCHES name
    CHECK_EQ "\name: ymodeswy", a5, 4 * ROUNDS
    CHECK_EQ "\name: ymodeswi", a6, 4 * ROUNDS
.endm
.macro RUN_LOWER name, mpp, reg
    ENTER_LOWER \mpp, 970f
970: jalr   ra, 0(\reg)
    TO_MMODE
    CHECK_SWITCHES "\name"
.endm

    TEST_BEGIN "h_modesw_pair: mode switches behind branches not taken"
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    csrs    CSR_SENVCFG, t2
    lla     s1, switches
    li      s2, DDR_SCRATCH
    mv      t0, s1
    mv      t1, s2
    lla     t3, switches_end
1:  ld      t2, 0(t0)
    sd      t2, 0(t1)
    addi    t0, t0, 8
    addi    t1, t1, 8
    bltu    t0, t3, 1b
    fence.i

    jalr    ra, 0(s1)
    CHECK_SWITCHES "M, low RAM"
    jalr    ra, 0(s2)
    CHECK_SWITCHES "M, cached DDR"
    RUN_LOWER "S, low RAM", MSTATUS_MPP_S, s1
    RUN_LOWER "S, cached DDR", MSTATUS_MPP_S, s2
    RUN_LOWER "U, low RAM", 0, s1
    RUN_LOWER "U, cached DDR", 0, s2
    j       done

    .balign 8
    .option push
    .option norvc
switches:
    li      a5, 0
    li      a6, 0
    li      a0, 0
    li      a2, ROUNDS
2:  SWITCHES bne zero, zero, 3f             // at a word boundary
    .option rvc
    c.nop
    .option norvc
    SWITCHES bne zero, zero, 3f             // two bytes past one
    .option rvc
    SWITCHES c.bnez a0, 3f                  // the switch at a word boundary
    c.nop
    SWITCHES c.bnez a0, 3f                  // and two bytes past one
    .option norvc
    addi    a2, a2, -1
    bnez    a2, 2b
    ret
3:  li      a5, -1                          // a branch was taken
    ret
    .balign 8
switches_end:
    .option pop

done:
    TEST_END
