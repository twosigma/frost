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

// The four 16-bit slots that depend on the pointer mode: C.FLD, C.FSD,
// C.FLDSP and C.FSDSP (Zcd) in integer pointer mode; C.LY, C.SY, C.LYSP and
// C.SYSP in capability mode. The same encodings are executed in both modes.
#include "rvy_test.h"
#define C16(x) .2byte x, 0x0001
// rs1' = s1, rd'/rs2' = a3 (x13, which is also f13); offset 0.
#define SLOT_LOAD    0x2094                 /* c.fld fa3, 0(s1)  | c.ly a3, 0(s1)  */
#define SLOT_STORE   0xa094                 /* c.fsd fa3, 0(s1)  | c.sy a3, 0(s1)  */
#define SLOT_LOADSP  0x2682                 /* c.fldsp fa3, 0(sp)| c.lysp a3, 0(sp) */
#define SLOT_STORESP 0xa036                 /* c.fsdsp fa3, 0(sp)| c.sysp a3, 0(sp) */

    TEST_BEGIN "h_rvc_zcd: mode-dependent 16-bit load and store slots"
    li      t2, 1 << 13
    csrs    CSR_MSTATUS, t2                 // FS = initial
    MKCAP   s3, DDR_SCRATCH, 0x100          // a capability to move
    li      s2, DDR_SCRATCH2
    MKCAP   a7, DDR_SCRATCH2, 0x100
    mv      a6, sp                          // keep the stack pointer

    // ---- integer pointer mode: floating-point doubleword ----
    li      t3, 0x3ff0000000000000
    sd      t3, 0(s2)
    li      t3, 0x4000000000000000
    sd      t3, 16(s2)
    fmv.d.x f13, zero
    mv      s1, s2
    li      a3, 0x1234
    TRAP_ARM 1f
    C16(SLOT_LOAD)
1:  CHECK_NO_TRAP "integer pointer mode: slot 001..00 executes"
    fmv.x.d a4, f13
    CHECK_EQ "integer pointer mode: it is c.fld (fa3 loaded)", a4, 0x3ff0000000000000
    CHECK_EQ "integer pointer mode: c.fld leaves a3 alone", a3, 0x1234
    sy      s3, 32(s2)                      // a tagged capability in the slot
    addi    s1, s2, 32
    C16(SLOT_STORE)
    ld      a4, 32(s2)
    CHECK_EQ "integer pointer mode: slot 101..00 is c.fsd (fa3 stored)", a4, 0x3ff0000000000000
    ly      a5, 32(s2)
    ytagr   s0, a5
    CHECK_EQ "integer pointer mode: c.fsd cleared the tag", s0, 0
    addi    sp, s2, 16
    C16(SLOT_LOADSP)
    mv      a5, sp
    mv      sp, a6
    fmv.x.d a4, f13
    CHECK_EQ "integer pointer mode: slot 001..10 is c.fldsp", a4, 0x4000000000000000
    addi    sp, s2, 48
    C16(SLOT_STORESP)
    mv      sp, a6
    ld      a4, 48(s2)
    CHECK_EQ "integer pointer mode: slot 101..10 is c.fsdsp", a4, 0x4000000000000000
    // c.fldsp with rd = 0 is legal in integer pointer mode (f0); in capability
    // mode the encoding is reserved.
    addi    sp, s2, 0
    TRAP_ARM 1f
    C16(0x2002)                             // c.fldsp f0, 0(sp)
1:  mv      sp, a6
    CHECK_NO_TRAP "integer pointer mode: c.fldsp f0"
    fmv.x.d a4, f0
    CHECK_EQ "integer pointer mode: c.fldsp f0 value", a4, 0x3ff0000000000000
    // The integer-pointer-mode slots are authorised by ddc.
    addi    s1, s2, 0x100
    addi    t4, s2, 0x100
    WITH_DDC a7, C16(SLOT_LOAD)
    CHECK_TRAP "integer pointer mode: c.fld outside ddc", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "integer pointer mode: c.fld outside ddc", t4
    WITH_DDC a7, C16(SLOT_STORE)
    CHECK_TRAP "integer pointer mode: c.fsd outside ddc", CAUSE_CHERI_STORE

    // ---- capability mode: capability ----
    sy      s3, 64(s2)
    yaddi   s1, a7, 64
    li      a3, 0
    fmv.d.x f13, zero
    CAP_ON
    C16(SLOT_LOAD)                          // c.ly a3, 0(s1)
    ymv     a4, a3
    yaddi   s1, a7, 80
    C16(SLOT_STORE)                         // c.sy a3, 0(s1)
    ymv     sp, a7
    yaddi   sp, sp, 80
    li      a3, 0
    C16(SLOT_LOADSP)                        // c.lysp a3, 0(sp)
    ymv     a5, a3
    yaddi   sp, sp, 16
    C16(SLOT_STORESP)                       // c.sysp a3, 0(sp)
    CAP_OFF
    mv      sp, a6
    yeq     s0, a4, s3
    CHECK_EQ "capability mode: slot 001..00 is c.ly", s0, 1
    fmv.x.d t3, f13
    CHECK_EQ "capability mode: c.ly leaves fa3 alone", t3, 0
    ly      t3, 80(s2)
    yeq     s0, t3, s3
    CHECK_EQ "capability mode: slot 101..00 is c.sy", s0, 1
    yeq     s0, a5, s3
    CHECK_EQ "capability mode: slot 001..10 is c.lysp", s0, 1
    ly      t3, 96(s2)
    yeq     s0, t3, s3
    CHECK_EQ "capability mode: slot 101..10 is c.sysp", s0, 1
    // c.lysp with rd = 0 is illegal in capability mode.
    lla     s7, 2f
    li      s8, -1
    CAP_ON
    C16(0x2002)
2:  CAP_OFF
    CHECK_TRAP "capability mode: slot 001..10 with rd = 0", CAUSE_ILLEGAL
    CHECK_TVAL "capability mode: slot 001..10 with rd = 0", 0x2002
    // With FS off the integer-pointer-mode slot is an illegal instruction (it
    // is an FP instruction); the capability-mode slot does not care.
    li      t2, 3 << 13
    csrc    CSR_MSTATUS, t2
    mv      s1, s2
    TRAP_ARM 1f
    C16(SLOT_LOAD)
1:  CHECK_TRAP "integer pointer mode, FS off: c.fld", CAUSE_ILLEGAL
    yaddi   s1, a7, 64
    lla     s7, 3f
    li      s8, -1
    CAP_ON
    C16(SLOT_LOAD)
3:  CAP_OFF
    CHECK_NO_TRAP "capability mode, FS off: c.ly"
    TEST_END
