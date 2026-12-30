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

// 16-bit forms whose meaning depends on the pointer mode: C.MV, C.ADDI16SP,
// C.ADDI4SPN, C.JR, C.JALR. The same encodings are executed in both modes.
#include "rvy_test.h"
#define C16(x) .2byte x, 0x0001

    TEST_BEGIN "h_rvc_int: mode-dependent 16-bit moves, sp adds and jumps"
    MKCAP   s3, DDR_SCRATCH, 0x100
    MKCAP   a7, DDR_SCRATCH2, 0x100
    mv      a6, sp

    // C.MV a4, a3.
    ymv     a3, s3
    C16(0x8736)
    ytagr   s0, a4
    CHECK_EQ "integer pointer mode: c.mv is an integer move (no tag)", s0, 0
    CHECK_EQ "integer pointer mode: c.mv value", a4, DDR_SCRATCH
    yhir    s0, a4
    CHECK_EQ "integer pointer mode: c.mv result has no metadata", s0, 0
    CAP_ON
    C16(0x8736)
    CAP_OFF
    yeq     s0, a4, s3
    CHECK_EQ "capability mode: c.mv is ymv", s0, 1

    // C.ADDI16SP sp, 32 and C.ADDI4SPN a3, sp, 16 on a capability in sp.
    ymv     sp, a7
    C16(0x6105)
    ymv     a4, sp
    ymv     sp, a7
    C16(0x0814)
    ymv     a5, a3
    mv      sp, a6
    ytagr   s0, a4
    CHECK_EQ "integer pointer mode: c.addi16sp result has no tag", s0, 0
    CHECK_EQ "integer pointer mode: c.addi16sp value", a4, DDR_SCRATCH2 + 32
    ytagr   s0, a5
    CHECK_EQ "integer pointer mode: c.addi4spn result has no tag", s0, 0
    CHECK_EQ "integer pointer mode: c.addi4spn value", a5, DDR_SCRATCH2 + 16
    CAP_ON
    ymv     sp, a7
    C16(0x6105)
    ymv     a4, sp
    ymv     sp, a7
    C16(0x0814)
    ymv     a5, a3
    CAP_OFF
    mv      sp, a6
    ytagr   s0, a4
    CHECK_EQ "capability mode: c.addi16sp keeps the tag", s0, 1
    CHECK_EQ "capability mode: c.addi16sp value", a4, DDR_SCRATCH2 + 32
    ytagr   s0, a5
    CHECK_EQ "capability mode: c.addi4spn result is tagged", s0, 1
    CHECK_EQ "capability mode: c.addi4spn value", a5, DDR_SCRATCH2 + 16

    // C.JALR a3: the link in ra.
    mv      a5, ra
    lla     a3, 1f
    .2byte  0x9682                          // c.jalr a3
2:  .2byte  0x0001
1:  ymv     a4, ra
    mv      ra, a5
    ytagr   s0, a4
    CHECK_EQ "integer pointer mode: c.jalr link has no tag", s0, 0
    lla     t3, 2b
    CHECK_RR "integer pointer mode: c.jalr link is pc+2", a4, t3
    lla     t3, 3f
    yaddrw  a3, gp, t3
    li      t2, 0
    ymodew  a3, a3, t2                      // target stays in capability mode
    CAP_ON
    .2byte  0x9682                          // c.jalr a3
4:  .2byte  0x0001
3:  ymv     a4, ra
    CAP_OFF
    mv      ra, a5
    ytagr   s0, a4
    CHECK_EQ "capability mode: c.jalr link is tagged", s0, 1
    ytyper  s0, a4
    CHECK_EQ "capability mode: c.jalr link is a sentry", s0, 1
    lla     t3, 4b
    CHECK_RR "capability mode: c.jalr link is pc+2", a4, t3
    // C.JR a3 through an untagged integer: fine in integer pointer mode, a
    // fetch fault in capability mode.
    lla     a3, 5f
    li      a4, 0
    TRAP_ARM 5f
    .2byte  0x8682                          // c.jr a3
    .2byte  0x0001
    li      a4, 1
5:  CHECK_NO_TRAP "integer pointer mode: c.jr through an integer"
    CHECK_EQ "integer pointer mode: c.jr jumped", a4, 0
    lla     a3, 6f
    TRAP_ARM_FULL 7f
    CAP_ON
    .2byte  0x8682                          // c.jr a3
    .2byte  0x0001
6:  CAP_OFF
7:
    CHECK_TRAP "capability mode: c.jr through an integer", CAUSE_CHERI_FETCH
    CHECK_TVAL "capability mode: c.jr through an integer", 0
    TEST_END
