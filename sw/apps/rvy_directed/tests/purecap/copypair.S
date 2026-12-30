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

// A copy of a base register followed by a load through the copy. The two can
// dispatch together, and the core then may give the load the copy's source
// register instead of waiting for the copy. In capability mode that is right
// only for a copy that keeps the capability (YMV, C.YMV): ADDI with a zero
// immediate and ADD with x0 write an integer, which authorises nothing, so
// the load must take the CHERI load fault. Each pair is run at the four word
// offsets of a 16-byte fetch block, so in either dispatch slot, and three
// times, with the code cached from the second.
#include "rvy_test.h"

// PAIR name, offset, copy: a3 = the copy of s2, then ld a4, 0(a3), in a loop
// of three. s0 counts loads that trapped with the load's own mepc.
.macro PAIR offset, copy:vararg
    li      s0, 0
    li      s3, 3
    TRAP_ARM 802f
    .balign 16
801:
    .rept \offset
    nop
    .endr
    \copy
800: ld     a4, 0(a3)
    .balign 16
802:
    li      t4, CAUSE_CHERI_LOAD
    bne     s8, t4, 803f
    bne     s9, s4, 803f
    LADDR   t5, 800b
    sub     t5, t5, s10
    bnez    t5, 803f
    addi    s0, s0, 1
803:
    li      s8, -1
    li      s9, -1
    addi    s3, s3, -1
    bnez    s3, 801b
.endm

.macro MUST_FAULT name, copy:vararg
    PAIR    0, \copy
    CHECK_EQ "\name, word 0", s0, 3
    PAIR    1, \copy
    CHECK_EQ "\name, word 1", s0, 3
    PAIR    2, \copy
    CHECK_EQ "\name, word 2", s0, 3
    PAIR    3, \copy
    CHECK_EQ "\name, word 3", s0, 3
.endm

.macro MUST_LOAD name, copy:vararg
    PAIR    0, \copy
    CHECK_EQ "\name, word 0: no fault", s0, 0
    CHECK_EQ "\name, word 0: value", a4, 0x5a17
    li      a4, 0
    PAIR    1, \copy
    CHECK_EQ "\name, word 1: no fault", s0, 0
    CHECK_EQ "\name, word 1: value", a4, 0x5a17
    li      a4, 0
.endm

    TEST_BEGIN "copypair: a load through a copy of its base"

    MKCAP   s2, DDR_SCRATCH2, 0x100
    li      s4, DDR_SCRATCH2
    li      t0, 0x5a17
    sd      t0, 0(s2)

    // The integer copies, by encoding: addi a3, s2, 0; add a3, s2, x0;
    // add a3, x0, s2.
    MUST_FAULT "addi rd, rs, 0", .4byte 0x00090693
    MUST_FAULT "add rd, rs, x0", .4byte 0x000906b3
    MUST_FAULT "add rd, x0, rs", .4byte 0x012006b3
    // The copy itself is an integer with the address.
    .4byte  0x00090693
    ytagr   s0, a3
    CHECK_EQ "addi rd, rs, 0: tag", s0, 0
    CHECK_EQ "addi rd, rs, 0: address", a3, DDR_SCRATCH2

    // The capability copies.
    li      a4, 0
    MUST_LOAD "ymv", ymv a3, s2
    MUST_LOAD "yaddi rd, rs, 0", yaddi a3, s2, 0
    // An integer copy of an integer: still no authority.
    li      s2, DDR_SCRATCH2
    MUST_FAULT "integer source", .4byte 0x00090693
    TEST_END
