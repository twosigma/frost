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

// Integer-pointer-mode floating-point loads and stores are authorised by ddc
// like integer ones.
#include "rvy_test.h"

.macro DDC_FAULT name, ddcreg, cause, insn:vararg
    WITH_DDC \ddcreg, \insn
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
.endm

    TEST_BEGIN "h_ddc_fp: integer-pointer-mode FLD FSD FLW FSW under ddc"
    li      t2, 1 << 13
    csrs    CSR_MSTATUS, t2                 // FS = initial

    MKCAP   s1, DDR_SCRATCH, 0x100
    MKCAP   a7, DDR_SCRATCH2, 0x40          // a narrow ddc
    li      s2, DDR_SCRATCH2
    li      t3, 0x400921fb54442d18
    sd      t3, 0(s2)
    WITH_DDC a7, fld f1, 0(s2)
    CHECK_NO_TRAP "fld inside"
    fmv.x.d a3, f1
    CHECK_RR "fld value", a3, t3
    WITH_DDC a7, fsd f1, 0x38(s2)
    CHECK_NO_TRAP "fsd last doubleword"
    ld      a3, 0x38(s2)
    CHECK_RR "fsd memory", a3, t3
    WITH_DDC a7, flw f2, 4(s2)
    CHECK_NO_TRAP "flw inside"
    fmv.x.w a3, f2
    CHECK_EQ "flw value", a3, 0x400921fb
    WITH_DDC a7, fsw f2, 0x10(s2)
    CHECK_NO_TRAP "fsw inside"
    lwu     a3, 0x10(s2)
    CHECK_EQ "fsw memory", a3, 0x400921fb
    addi    t4, s2, 0x40
    DDC_FAULT "fld at the top", a7, CAUSE_CHERI_LOAD, fld f3, 0x40(s2)
    DDC_FAULT "fsd at the top", a7, CAUSE_CHERI_STORE, fsd f1, 0x40(s2)
    DDC_FAULT "flw at the top", a7, CAUSE_CHERI_LOAD, flw f3, 0x40(s2)
    DDC_FAULT "fsw at the top", a7, CAUSE_CHERI_STORE, fsw f1, 0x40(s2)
    addi    t4, s2, 0x3c
    DDC_FAULT "fld straddling the top", a7, CAUSE_CHERI_LOAD, fld f3, 0x3c(s2)
    mv      t4, s2
    li      t2, PERM_R
    ypermc  a6, a7, t2
    DDC_FAULT "fld, ddc without R", a6, CAUSE_CHERI_LOAD, fld f3, 0(s2)
    li      t2, PERM_W
    ypermc  a6, a7, t2
    DDC_FAULT "fsd, ddc without W", a6, CAUSE_CHERI_STORE, fsd f1, 0(s2)
    DDC_FAULT "fld, null ddc", zero, CAUSE_CHERI_LOAD, fld f3, 0(s2)
    // An FP store over a capability clears its tag.
    sy      s1, 0x20(s2)
    fsd     f1, 0x28(s2)
    ly      a3, 0x20(s2)
    ytagr   s0, a3
    CHECK_EQ "fsd clears the tag", s0, 0
    // The same loads and stores in capability mode use rs1.
    CAP_ON
    li      s8, -1
    fld     f4, 0(a7)
    fsd     f4, 8(a7)
    CAP_OFF
    CHECK_NO_TRAP "capability mode: fld and fsd through cs1"
    ld      a3, 8(s2)
    CHECK_RR "capability mode: fsd memory", a3, t3
    TEST_END
