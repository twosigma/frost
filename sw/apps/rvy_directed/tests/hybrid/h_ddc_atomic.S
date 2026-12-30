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

// Integer-pointer-mode atomics under ddc: LR/SC and AMO for integers and for
// capabilities; LR needs R, SC needs W, AMO needs both.
#include "rvy_test.h"
#define LR_B(rd, rs1)       .insn r 0x2f, 0, 0x08, rd, rs1, x0
#define SC_B(rd, rs2, rs1)  .insn r 0x2f, 0, 0x0c, rd, rs1, rs2

.macro DDC_FAULT name, ddcreg, cause, insn:vararg
    WITH_DDC \ddcreg, \insn
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
.endm

    TEST_BEGIN "h_ddc_atomic: integer-pointer-mode atomics under ddc"

    MKCAP   s1, DDR_SCRATCH, 0x100          // a capability to store
    MKCAP   a7, DDR_SCRATCH2, 0x100         // a narrow ddc
    li      t2, PERM_W
    ypermc  s3, a7, t2                      // read-only ddc
    li      t2, PERM_R
    ypermc  a6, a7, t2                      // write-only ddc
    li      s2, DDR_SCRATCH2
    mv      t4, s2

    // Integer LR/SC and AMO.
    li      t3, 100
    sd      t3, 0(s2)
    WITH_DDC a7, lr.d a3, (s2)
    CHECK_NO_TRAP "lr.d"
    CHECK_EQ "lr.d value", a3, 100
    li      a4, 200
    WITH_DDC a7, sc.d a5, a4, (s2)
    CHECK_NO_TRAP "sc.d"
    CHECK_EQ "sc.d succeeds", a5, 0
    WITH_DDC a7, amoadd.d a3, a4, (s2)
    CHECK_NO_TRAP "amoadd.d"
    CHECK_EQ "amoadd.d old value", a3, 200
    ld      a3, 0(s2)
    CHECK_EQ "amoadd.d memory", a3, 400
    WITH_DDC a7, amoswap.w a3, a4, (s2)
    CHECK_EQ "amoswap.w old value", a3, 400
    WITH_DDC a7, LR_B(a3, s2)
    CHECK_NO_TRAP "lr.b"
    CHECK_EQ "lr.b value", a3, 200 - 256
    DDC_FAULT "lr.d, ddc without R", a6, CAUSE_CHERI_LOAD, lr.d a3, (s2)
    DDC_FAULT "sc.d, ddc without W", s3, CAUSE_CHERI_STORE, sc.d a5, a4, (s2)
    DDC_FAULT "amoadd.w, ddc without W", s3, CAUSE_CHERI_STORE, amoadd.w a3, a4, (s2)
    DDC_FAULT "amoadd.w, ddc without R", a6, CAUSE_CHERI_STORE, amoadd.w a3, a4, (s2)
    DDC_FAULT "lr.b, ddc without R", a6, CAUSE_CHERI_LOAD, LR_B(a3, s2)
    DDC_FAULT "lr.w, null ddc", zero, CAUSE_CHERI_LOAD, lr.w a3, (s2)
    addi    t4, s2, 0x100
    addi    a5, s2, 0x100
    DDC_FAULT "lr.d out of bounds", a7, CAUSE_CHERI_LOAD, lr.d a3, (a5)
    DDC_FAULT "sc.d out of bounds", a7, CAUSE_CHERI_STORE, sc.d a3, a4, (a5)
    DDC_FAULT "amoor.d out of bounds", a7, CAUSE_CHERI_STORE, amoor.d a3, a4, (a5)
    // rs1 = x0 is legal: address 0 under a narrow ddc faults on the
    // capability check, not as an illegal instruction.
    li      t4, 0
    DDC_FAULT "lr.d (x0) under a narrow ddc", a7, CAUSE_CHERI_LOAD, INSN32(0x100036af)

    // Capability atomics.
    mv      t4, s2
    sy      s1, 0(s2)
    WITH_DDC a7, lr.y a3, (s2)
    CHECK_NO_TRAP "lr.y"
    yeq     s0, a3, s1
    CHECK_EQ "lr.y value", s0, 1
    WITH_DDC a7, sc.y a5, zero, (s2)
    CHECK_NO_TRAP "sc.y"
    CHECK_EQ "sc.y succeeds", a5, 0
    WITH_DDC a7, amoswap.y a3, s1, (s2)
    CHECK_NO_TRAP "amoswap.y"
    yeq     s0, a3, zero
    CHECK_EQ "amoswap.y returns the old value", s0, 1
    ly      a3, 0(s2)
    yeq     s0, a3, s1
    CHECK_EQ "amoswap.y stored the capability", s0, 1
    DDC_FAULT "lr.y, ddc without R", a6, CAUSE_CHERI_LOAD, lr.y a3, (s2)
    DDC_FAULT "sc.y, ddc without W", s3, CAUSE_CHERI_STORE, sc.y a5, s1, (s2)
    DDC_FAULT "amoswap.y, ddc without R", a6, CAUSE_CHERI_STORE, amoswap.y a3, s1, (s2)
    DDC_FAULT "amoswap.y, ddc without W", s3, CAUSE_CHERI_STORE, amoswap.y a3, s1, (s2)
    // The filters come from ddc.
    li      t2, PERM_LM
    ypermc  a5, a7, t2
    WITH_DDC a5, lr.y a3, (s2)
    ypermr  s0, a3
    CHECK_EQ "lr.y, ddc without LM: W, LM and SL cleared", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL)
    li      t2, PERM_C
    ypermc  a5, a7, t2
    WITH_DDC a5, amoswap.y a3, s1, (s2)
    ytagr   s0, a3
    CHECK_EQ "amoswap.y, ddc without C: loaded tag clear", s0, 0
    ly      a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "amoswap.y, ddc without C: stored tag clear", s0, 0
    TEST_END
