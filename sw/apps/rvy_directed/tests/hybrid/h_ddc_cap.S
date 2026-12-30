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

// Integer-pointer-mode capability loads and stores (LY, SY) are authorised by
// ddc and take the C, LM, LG and SL rules from it.
#include "rvy_test.h"

.macro DDC_FAULT name, ddcreg, cause, insn:vararg
    WITH_DDC \ddcreg, \insn
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
.endm

    TEST_BEGIN "h_ddc_cap: integer-pointer-mode LY and SY under ddc"

    MKCAP   s1, DDR_SCRATCH, 0x100          // the capability stored
    li      t2, PERM_G
    ypermc  s3, s1, t2                      // a local one
    MKCAP   a7, DDR_SCRATCH2, 0x100         // a narrow ddc over the slots
    li      s2, DDR_SCRATCH2

    sy      s1, 0(s2)
    ly      a3, 0(s2)
    yeq     s0, a3, s1
    CHECK_EQ "root ddc: sy then ly", s0, 1
    li      a3, 0
    WITH_DDC a7, ly a3, 0(s2)
    CHECK_NO_TRAP "narrow ddc: ly inside"
    yeq     s0, a3, s1
    CHECK_EQ "narrow ddc: ly value", s0, 1
    WITH_DDC a7, sy s1, 0xf0(s2)
    CHECK_NO_TRAP "narrow ddc: sy last slot"
    ly      a3, 0xf0(s2)
    yeq     s0, a3, s1
    CHECK_EQ "narrow ddc: sy stored", s0, 1
    addi    t4, s2, 0x100
    DDC_FAULT "ly at the top", a7, CAUSE_CHERI_LOAD, ly a3, 0x100(s2)
    DDC_FAULT "sy at the top", a7, CAUSE_CHERI_STORE, sy s1, 0x100(s2)
    addi    t4, s2, 0xf8
    DDC_FAULT "ly straddling the top", a7, CAUSE_CHERI_LOAD, ly a3, 0xf8(s2)
    addi    t4, s2, 8
    DDC_FAULT "ly misaligned", a7, CAUSE_LOAD_ACCESS, ly a3, 8(s2)
    DDC_FAULT "sy misaligned", a7, CAUSE_STORE_ACCESS, sy s1, 8(s2)
    // rs1 = x0 form: address 0x7f0 + 0... use the offset alone.
    li      t4, 0x7f0
    DDC_FAULT "ly a3, 0x7f0(x0) under a narrow ddc", a7, CAUSE_CHERI_LOAD, ly a3, 0x7f0(zero)
    TRAP_ARM 1f
    ly      a3, 0x7f0(zero)
1:  CHECK_NO_TRAP "ly a3, 0x7f0(x0) under the root ddc"

    // C.
    li      t2, PERM_C
    ypermc  a6, a7, t2
    sy      s1, 0(s2)
    WITH_DDC a6, ly a3, 0(s2)
    ytagr   s0, a3
    CHECK_EQ "ddc without C: loaded tag clear", s0, 0
    yhir    a4, a3
    yhir    a5, s1
    CHECK_RR "ddc without C: loaded bits", a4, a5
    WITH_DDC a6, sy s1, 16(s2)
    CHECK_NO_TRAP "ddc without C: sy"
    ly      a3, 16(s2)
    ytagr   s0, a3
    CHECK_EQ "ddc without C: stored tag clear", s0, 0
    // LM.
    li      t2, PERM_LM
    ypermc  a6, a7, t2
    WITH_DDC a6, ly a3, 0(s2)
    ypermr  s0, a3
    CHECK_EQ "ddc without LM: W, LM and SL cleared", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL)
    ytagr   s0, a3
    CHECK_EQ "ddc without LM: tag kept", s0, 1
    // LG.
    li      t2, PERM_LG
    ypermc  a6, a7, t2
    WITH_DDC a6, ly a3, 0(s2)
    ypermr  s0, a3
    CHECK_EQ "ddc without LG: G and LG cleared", s0, PERM_ROOT & ~(PERM_G | PERM_LG)
    // SL.
    li      t2, PERM_SL
    ypermc  a6, a7, t2
    WITH_DDC a6, sy s3, 32(s2)
    ly      a3, 32(s2)
    ytagr   s0, a3
    CHECK_EQ "ddc without SL: local capability stored without tag", s0, 0
    WITH_DDC a6, sy s1, 32(s2)
    ly      a3, 32(s2)
    ytagr   s0, a3
    CHECK_EQ "ddc without SL: global capability keeps its tag", s0, 1
    // The mode bit is data like any other.
    li      t2, 0
    ymodew  a5, s1, t2
    sy      a5, 48(s2)
    ly      a3, 48(s2)
    yeq     s0, a3, a5
    CHECK_EQ "a capability-mode capability round trip", s0, 1
    TEST_END
