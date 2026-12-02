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

// Capability atomics in cached DDR: LR.Y, SC.Y, AMOSWAP.Y; LR needs R, SC
// needs W, AMOSWAP needs both; the load filter on LR.Y and AMOSWAP.Y; the
// byte and halfword LR/SC forms; Zabha stays illegal.
#include "rvy_test.h"
#define LR_B(rd, rs1)       .insn r 0x2f, 0, 0x08, rd, rs1, x0
#define LR_H(rd, rs1)       .insn r 0x2f, 1, 0x08, rd, rs1, x0
#define SC_B(rd, rs2, rs1)  .insn r 0x2f, 0, 0x0c, rd, rs1, rs2
#define SC_H(rd, rs2, rs1)  .insn r 0x2f, 1, 0x0c, rd, rs1, rs2

.macro FAULT_CASE name, cause, insn:vararg
    TRAP_ARM 801f
800: \insn
801: CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 800b
    CHECK_RR "\name: mepc", s10, t5
.endm

    TEST_BEGIN "capatomic: LR.Y SC.Y AMOSWAP.Y, LR/SC permissions"

    MKCAP   s1, DDR_SCRATCH, 0x100         // object A
    MKCAP   s2, DDR_SCRATCH + 0x1000, 0x40 // object B
    MKCAP   s3, DDR_SCRATCH2, 0x100        // authority
    li      t2, PERM_W
    ypermc  s4, s3, t2                     // read-only authority
    li      t2, PERM_R
    ypermc  a7, s3, t2                     // write-only authority
    ymv     t4, s3

    // LR.Y / SC.Y.
    sy      s1, 0(s3)
    lr.y    a3, (s3)
    yeq     s0, a3, s1
    CHECK_EQ "lr.y loads the capability", s0, 1
    sc.y    a4, s2, (s3)
    CHECK_EQ "sc.y succeeds", a4, 0
    ly      a3, 0(s3)
    yeq     s0, a3, s2
    CHECK_EQ "sc.y stored the capability", s0, 1
    sc.y    a4, s1, (s3)
    CHECK_EQ "sc.y without a reservation fails", a4, 1
    ly      a3, 0(s3)
    yeq     s0, a3, s2
    CHECK_EQ "failed sc.y stores nothing", s0, 1
    // LR through a read-only authority, SC through a write-only one.
    lr.y    a3, (s4)
    sc.y    a4, s1, (a7)
    CHECK_EQ "lr.y read-only, sc.y write-only: succeeds", a4, 0
    ly      a3, 0(s3)
    yeq     s0, a3, s1
    CHECK_EQ "lr.y read-only, sc.y write-only: stored", s0, 1
    FAULT_CASE "lr.y without R", CAUSE_CHERI_LOAD, lr.y a3, (a7)
    lr.y    a3, (s3)
    FAULT_CASE "sc.y without W", CAUSE_CHERI_STORE, sc.y a4, s2, (s4)
    // An unauthorised SC.Y faults with or without a reservation.
    sc.y    a4, s2, (s3)
    FAULT_CASE "sc.y without W, no reservation", CAUSE_CHERI_STORE, sc.y a4, s2, (s4)
    // The load filter applies to LR.Y.
    li      t2, PERM_LM
    ypermc  a6, s3, t2
    sy      s1, 0(s3)
    lr.y    a3, (a6)
    ypermr  s0, a3
    CHECK_EQ "lr.y without LM: W, LM and SL cleared", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL)
    li      t2, PERM_C
    ypermc  a6, s3, t2
    lr.y    a3, (a6)
    ytagr   s0, a3
    CHECK_EQ "lr.y without C: tag clear", s0, 0
    sc.y    a4, s2, (a6)
    CHECK_EQ "sc.y without C: succeeds", a4, 0
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "sc.y without C: stored tag clear", s0, 0
    // Store-local on SC.Y.
    li      t2, PERM_G
    ypermc  a5, s1, t2
    li      t2, PERM_SL
    ypermc  a6, s3, t2
    lr.y    a3, (a6)
    sc.y    a4, a5, (a6)
    CHECK_EQ "sc.y of a local capability without SL: succeeds", a4, 0
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "sc.y of a local capability without SL: tag clear", s0, 0

    // AMOSWAP.Y.
    sy      s1, 0(s3)
    amoswap.y a3, s2, (s3)
    yeq     s0, a3, s1
    CHECK_EQ "amoswap.y returns the old capability", s0, 1
    ly      a3, 0(s3)
    yeq     s0, a3, s2
    CHECK_EQ "amoswap.y stores the new capability", s0, 1
    amoswap.y a3, a3, (s3)
    yeq     s0, a3, s2
    CHECK_EQ "amoswap.y rd=rs2", s0, 1
    FAULT_CASE "amoswap.y without W", CAUSE_CHERI_STORE, amoswap.y a3, s1, (s4)
    FAULT_CASE "amoswap.y without R", CAUSE_CHERI_STORE, amoswap.y a3, s1, (a7)
    ly      a3, 0(s3)
    yeq     s0, a3, s2
    CHECK_EQ "faulting amoswap.y stores nothing", s0, 1
    li      t2, PERM_LM
    ypermc  a6, s3, t2
    sy      s1, 0(s3)
    amoswap.y a3, s2, (a6)
    ypermr  s0, a3
    CHECK_EQ "amoswap.y without LM: W, LM and SL cleared", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL)
    li      t2, PERM_C
    ypermc  a6, s3, t2
    sy      s1, 0(s3)
    amoswap.y a3, s2, (a6)
    ytagr   s0, a3
    CHECK_EQ "amoswap.y without C: loaded tag clear", s0, 0
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "amoswap.y without C: stored tag clear", s0, 0
    // Bounds and alignment.
    yaddi   t4, s3, 0x100
    yaddi   a6, s3, 0x100
    FAULT_CASE "lr.y out of bounds", CAUSE_CHERI_LOAD, lr.y a3, (a6)
    FAULT_CASE "sc.y out of bounds", CAUSE_CHERI_STORE, sc.y a4, s1, (a6)
    FAULT_CASE "amoswap.y out of bounds", CAUSE_CHERI_STORE, amoswap.y a3, s1, (a6)
    yaddi   t4, s3, 8
    yaddi   a6, s3, 8
    FAULT_CASE "lr.y misaligned", CAUSE_LOAD_ACCESS, lr.y a3, (a6)
    FAULT_CASE "amoswap.y misaligned", CAUSE_STORE_ACCESS, amoswap.y a3, s1, (a6)

    // Integer LR/SC and AMO: the same permission rules; an integer atomic
    // store clears the tag of the capability it lands in.
    ymv     t4, s3
    sy      s1, 0(s3)
    lr.d    a3, (s4)
    CHECK_EQ "lr.d read-only", a3, DDR_SCRATCH
    sc.d    a4, a3, (a7)
    CHECK_EQ "sc.d write-only: succeeds", a4, 0
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "sc.d clears the tag", s0, 0
    FAULT_CASE "lr.w without R", CAUSE_CHERI_LOAD, lr.w a3, (a7)
    FAULT_CASE "sc.w without W", CAUSE_CHERI_STORE, sc.w a4, a3, (s4)
    FAULT_CASE "amoadd.w without W", CAUSE_CHERI_STORE, amoadd.w a3, a4, (s4)
    FAULT_CASE "amoadd.d without R", CAUSE_CHERI_STORE, amoadd.d a3, a4, (a7)
    sy      s1, 0(s3)
    li      a4, 1
    amoadd.w a3, a4, (s3)
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "amoadd.w clears the tag", s0, 0
    CHECK_EQ "amoadd.w result", a3, DDR_SCRATCH + 1
    // Byte and halfword LR/SC.
    li      a4, 0x1234
    sd      a4, 16(s3)
    yaddi   a6, s3, 16
    TRAP_ARM 1f
    LR_H(a3, a6)
1:  CHECK_NO_TRAP "lr.h"
    CHECK_EQ "lr.h value", a3, 0x1234
    li      a4, 0x5678
    TRAP_ARM 1f
    SC_H(a5, a4, a6)
1:  CHECK_NO_TRAP "sc.h"
    CHECK_EQ "sc.h succeeds", a5, 0
    TRAP_ARM 1f
    LR_B(a3, a6)
1:  CHECK_NO_TRAP "lr.b"
    CHECK_EQ "lr.b value", a3, 0x78
    li      a4, 0x9a
    TRAP_ARM 1f
    SC_B(a5, a4, a6)
1:  CHECK_NO_TRAP "sc.b"
    CHECK_EQ "sc.b succeeds", a5, 0
    ld      a3, 16(s3)
    CHECK_EQ "memory after sc.h and sc.b", a3, 0x569a
    yaddi   t4, a7, 16
    yaddi   a6, a7, 16
    FAULT_CASE "lr.b without R", CAUSE_CHERI_LOAD, LR_B(a3, a6)
    yaddi   t4, s4, 16
    yaddi   a6, s4, 16
    FAULT_CASE "sc.h without W", CAUSE_CHERI_STORE, SC_H(a5, a4, a6)
    // Zabha: amoswap.b and amoadd.h are illegal.
    yaddi   a6, s3, 16
    TRAP_ARM 1f
    .insn r 0x2f, 0, 0x04, a3, a6, a4       // amoswap.b a3, a4, (a6)
1:  CHECK_TRAP "amoswap.b", CAUSE_ILLEGAL
    TRAP_ARM 1f
    .insn r 0x2f, 1, 0x00, a3, a6, a4       // amoadd.h a3, a4, (a6)
1:  CHECK_TRAP "amoadd.h", CAUSE_ILLEGAL
    // rs1 = x0 is reserved.
    TRAP_ARM 1f
    INSN32(0x100036fb)                      // lr.y a3, (zero)
1:  CHECK_TRAP "lr.y rs1=x0", CAUSE_ILLEGAL
    TRAP_ARM 1f
    INSN32(0x1000362f)                      // lr.d a2, (zero)
1:  CHECK_TRAP "lr.d rs1=x0", CAUSE_ILLEGAL
    TEST_END
