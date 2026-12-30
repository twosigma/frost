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

// 16-bit instructions in capability mode: the capability forms (C.LY, C.SY,
// C.LYSP, C.SYSP, C.MV, C.ADDI16SP, C.ADDI4SPN, C.JR, C.JALR) and the
// RV64Y-reserved encodings, which are illegal with the 16 instruction bits
// in mtval.
#include "rvy_test.h"

// A 16-bit instruction followed by a C.NOP to keep 4-byte alignment.
#define C16(x) .2byte x, 0x0001

.macro ILLEGAL16 name, bits
    TRAP_ARM 801f
    C16(\bits)
801: CHECK_TRAP "\name", CAUSE_ILLEGAL
    CHECK_TVAL "\name", \bits
.endm

    TEST_BEGIN "rvc: 16-bit capability forms and RV64Y-reserved encodings"

    MKCAP   s1, DDR_SCRATCH, 0x100
    MKCAP   s2, DDR_SCRATCH2, 0x100
    ymv     s4, sp                          // keep the harness stack

    ymv     s3, s1                          // reference copy
    // C.MV a4, a3 is YMV.
    ymv     a3, s1
    li      a4, 0
    C16(0x8736)                             // c.mv a4, a3
    yeq     s0, a4, s3
    CHECK_EQ "c.mv copies the capability", s0, 1
    // C.SY and C.LY: rs1' = s1, rd'/rs2' = a3.
    ymv     s1, s2
    ymv     a3, s3
    C16(0xa094)                             // c.sy a3, 0(s1)
    li      a3, 0
    C16(0x2094)                             // c.ly a3, 0(s1)
    yeq     s0, a3, s3
    CHECK_EQ "c.sy then c.ly", s0, 1
    C16(0xb094)                             // c.sy a3, 32(s1)
    ly      a4, 32(s2)
    yeq     s0, a4, s3
    CHECK_EQ "c.sy with offset 32", s0, 1
    li      a3, 0
    C16(0x3094)                             // c.ly a3, 32(s1)
    yeq     s0, a3, s3
    CHECK_EQ "c.ly with offset 32", s0, 1
    // Stack-pointer forms.
    sy      zero, 32(s2)
    ymv     sp, s2
    C16(0xb036)                             // c.sysp a3, 32(sp)
    li      a3, 0
    C16(0x3682)                             // c.lysp a3, 32(sp)
    C16(0x6105)                             // c.addi16sp sp, 32
    ymv     a4, sp
    C16(0x713d)                             // c.addi16sp sp, -32
    ymv     a5, sp
    ymv     a6, a3
    C16(0x0814)                             // c.addi4spn a3, sp, 16
    ymv     sp, s4
    yeq     s0, a6, s3
    CHECK_EQ "c.sysp then c.lysp", s0, 1
    ly      a6, 32(s2)
    yeq     s0, a6, s3
    CHECK_EQ "c.sysp stored at sp+32", s0, 1
    ytagr   s0, a4
    CHECK_EQ "c.addi16sp keeps the tag", s0, 1
    CHECK_EQ "c.addi16sp +32 address", a4, DDR_SCRATCH2 + 32
    yeq     s0, a5, s2
    CHECK_EQ "c.addi16sp -32 returns to the original", s0, 1
    ytagr   s0, a3
    CHECK_EQ "c.addi4spn result is tagged", s0, 1
    CHECK_EQ "c.addi4spn address", a3, DDR_SCRATCH2 + 16
    ylenr   s0, a3
    CHECK_EQ "c.addi4spn keeps sp's bounds", s0, 0x100
    // C.JR and C.JALR are capability jumps.
    LADDR   a3, 1f
    yseale  a3, a3
    li      a4, 0
    .2byte  0x8682                          // c.jr a3
    .2byte  0x0001
    li      a4, 1
1:  CHECK_EQ "c.jr through a sentry", a4, 0
    LADDR   a3, 1f
    ymv     a5, ra
    .2byte  0x9682                          // c.jalr a3
2:  .2byte  0x0001
1:  ymv     a6, ra
    ymv     ra, a5
    ytyper  s0, a6
    CHECK_EQ "c.jalr link is a sentry", s0, 1
    LADDR   t3, 2b
    CHECK_RR "c.jalr link address is pc+2", a6, t3
    // Faults through the 16-bit forms report as the 32-bit ones do.
    ymv     s1, s2
    yaddi   s1, s1, 0x100
    ymv     t4, s1
    TRAP_ARM 1f
    C16(0x2094)                             // c.ly a3, 0(s1)
1:  CHECK_TRAP "c.ly out of bounds", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "c.ly out of bounds", t4
    TRAP_ARM 1f
    C16(0xa094)                             // c.sy a3, 0(s1)
1:  CHECK_TRAP "c.sy out of bounds", CAUSE_CHERI_STORE
    CHECK_TVAL_R "c.sy out of bounds", t4

    // Reserved in RV64Y.
    ILLEGAL16 "c.lysp rd=x0", 0x2002
    ILLEGAL16 "c.addi x1, 0", 0x0081
    ILLEGAL16 "c.addi x31, 0", 0x0f81
    ILLEGAL16 "c.slli x1, 0", 0x0082
    ILLEGAL16 "c.slli x31, 0", 0x0f82
    ILLEGAL16 "c.srli x8, 0", 0x8001
    ILLEGAL16 "c.srli x15, 0", 0x8381
    ILLEGAL16 "c.srai x8, 0", 0x8401
    ILLEGAL16 "c.srai x15, 0", 0x8781
    ILLEGAL16 "c.jr x0", 0x8002
    ILLEGAL16 "all zero", 0x0000
    // Still legal: C.NOP, C.ADDI with a non-zero immediate, C.SLLI by 1,
    // C.LI and C.ADDIW.
    li      a3, 5
    TRAP_ARM 1f
    C16(0x0001)                             // c.nop
    C16(0x0685)                             // c.addi a3, 1
    C16(0x0686)                             // c.slli a3, 1
1:  CHECK_NO_TRAP "legal 16-bit forms"
    CHECK_EQ "c.addi and c.slli result", a3, 12
    // The integer C.ADDI clears the metadata of a capability register.
    ymv     a3, s2
    C16(0x0685)                             // c.addi a3, 1
    ytagr   s0, a3
    CHECK_EQ "c.addi on a capability: tag clear", s0, 0
    TEST_END
