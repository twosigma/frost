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

// With the effective Y enable 0 the 16-bit instructions are the standard
// ones whatever PCC.P is: the mode-dependent slots are Zcd, C.MV is an
// integer move, the reserved encodings are hints.
#include "rvy_test.h"
#define C16(x) .2byte x, 0x0001

    TEST_BEGIN "h_y_off_rvc: 16-bit decode in S-mode with menvcfg.Y = 0 and PCC.P = 0"
    li      t2, 1 << 13
    csrs    CSR_MSTATUS, t2                 // FS = initial
    MKCAP   s3, DDR_SCRATCH, 0x100
    li      s2, DDR_SCRATCH2
    li      t3, 0x3ff8000000000000
    sd      t3, 0(s2)
    sy      s3, 32(s2)
    fmv.d.x f13, zero

    // Enter S with a capability-mode PCC (P = 0), Y = 0.
    lla     t2, s_code
    yaddrw  a4, gp, t2
    li      t2, 0
    ymodew  a4, a4, t2
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    CAP_ON
    csrw    CSR_MEPC, a4
    CAP_OFF
    mret
s_code:
    mv      s1, s2
    li      a3, 0x1234
    TRAP_ARM 1f
    C16(0x2094)                             // c.fld fa3, 0(s1)
1:  mv      a5, s8
    addi    s1, s2, 32
    TRAP_ARM 1f
    C16(0xa094)                             // c.fsd fa3, 0(s1)
1:  mv      a6, s8
    mv      t5, gp                          // (integer move; gp is a capability)
    C16(0x8f36)                             // c.mv t5, a3
    TRAP_ARM 1f
    C16(0x0681)                             // c.addi a3, 0
1:  mv      a7, s8
    TO_MMODE
    ymodeswi                                // M resumed with P = 0
    CHECK_EQ "S: slot 001..00 executes", a5, -1
    CHECK_EQ "S: c.fld left a3 alone", a3, 0x1234
    fmv.x.d a4, f13
    CHECK_EQ "S: slot 001..00 was c.fld", a4, 0x3ff8000000000000
    CHECK_EQ "S: slot 101..00 executes", a6, -1
    ld      a4, 32(s2)
    CHECK_EQ "S: slot 101..00 was c.fsd", a4, 0x3ff8000000000000
    ly      a4, 32(s2)
    ytagr   s0, a4
    CHECK_EQ "S: c.fsd cleared the tag", s0, 0
    CHECK_EQ "S: c.mv moved the integer", t5, 0x1234
    ytagr   s0, t5
    CHECK_EQ "S: c.mv result has no tag", s0, 0
    CHECK_EQ "S: c.addi a3, 0 is a hint", a7, -1
    TEST_END
