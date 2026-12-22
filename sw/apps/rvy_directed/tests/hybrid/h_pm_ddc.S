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

// Integer pointer mode with pointer masking and a restricted ddc: scalar, FP,
// atomic and cache-block accesses through tagged pointers, without
// translation. The address is transformed first and ddc is checked at the
// result. h_pm_end has the end of the masked address space and Sv39.
//
// RULED (expected/ruled/h_pm_ddc.txt): expected by hand; the model has no
// pointer masking.
#include "rvy_test.h"
#include "pm.inc"

#define DATA DDR_SCRATCH

// Every kind of access without translation. `tag` is what the masked bits
// hold; `mask` is the width of what is left.
.macro BARE_KINDS pre, pmm, tag
    SET_PMM \pmm
    li      s2, \tag | DATA
    li      t3, 0x1122334455667788
    sd      t3, 0(s1)
    sd      t3, 8(s1)
    li      a3, 0
    addi    t4, s1, 8
    PM_OK "\pre ld, exact bounds", a6, ld a3, 8(s2)
    CHECK_RR "\pre ld: data", a3, t3
    PM_FAULT "\pre ld, last byte out", a7, CAUSE_CHERI_LOAD, ld a3, 8(s2)
    li      t4, DATA + 16
    PM_FAULT "\pre lbu, first byte out", a6, CAUSE_CHERI_LOAD, lbu a3, 16(s2)
    li      t4, DATA - 1
    PM_FAULT "\pre lbu, below", a6, CAUSE_CHERI_LOAD, lbu a3, -1(s2)
    li      t4, DATA + 9
    PM_FAULT "\pre ld, misaligned, last byte out", a6, CAUSE_CHERI_LOAD, ld a3, 9(s2)
    PM_OK "\pre ld, misaligned", a6, ld a3, 1(s2)
    li      t2, 0x8811223344556677
    CHECK_RR "\pre ld, misaligned: data", a3, t2
    addi    t4, s1, 8
    li      t3, 0x0102030405060708
    PM_OK "\pre sd, exact bounds", a6, sd t3, 8(s2)
    ld      a3, 8(s1)
    CHECK_RR "\pre sd: memory", a3, t3
    PM_FAULT "\pre sd, last byte out", a7, CAUSE_CHERI_STORE, sd zero, 8(s2)
    ld      a3, 8(s1)
    CHECK_RR "\pre sd, last byte out: memory", a3, t3
    PM_OK "\pre fld, exact bounds", a6, fld f1, 8(s2)
    fmv.x.d a3, f1
    CHECK_RR "\pre fld: data", a3, t3
    PM_FAULT "\pre fld, last byte out", a7, CAUSE_CHERI_LOAD, fld f1, 8(s2)
    PM_FAULT "\pre fsd, last byte out", a7, CAUSE_CHERI_STORE, fsd f1, 8(s2)
    mv      t4, s1
    PM_OK "\pre fsd, exact bounds", a6, fsd f1, 0(s2)
    ld      a3, 0(s1)
    CHECK_RR "\pre fsd: memory", a3, t3
    addi    s0, s2, 8
    addi    t4, s1, 8
    li      a4, 1
    PM_OK "\pre amoadd.d, exact bounds", a6, amoadd.d a3, a4, (s0)
    CHECK_RR "\pre amoadd.d: old value", a3, t3
    ld      a3, 8(s1)
    addi    a3, a3, -1
    CHECK_RR "\pre amoadd.d: memory", a3, t3
    PM_FAULT "\pre amoadd.d, last byte out", a7, CAUSE_CHERI_STORE, amoadd.d a3, a4, (s0)
    PM_FAULT "\pre lr.d, last byte out", a7, CAUSE_CHERI_LOAD, lr.d a3, (s0)
    PM_FAULT "\pre sc.d, last byte out", a7, CAUSE_CHERI_STORE, sc.d a3, a4, (s0)
    li      a5, -1
    PM_BEGIN a6
    lr.d    a3, (s0)
    sc.d    a5, t3, (s0)
    PM_END
    CHECK_NO_TRAP "\pre lr.d and sc.d"
    CHECK_EQ "\pre sc.d succeeds", a5, 0
    // Capability width.
    li      t4, DATA
    PM_OK "\pre sy, exact bounds", a6, sy a6, 0(s2)
    PM_OK "\pre ly, exact bounds", a6, ly a4, 0(s2)
    yeq     s0, a4, a6
    CHECK_EQ "\pre ly: the capability stored", s0, 1
    PM_FAULT "\pre ly, last byte out", a7, CAUSE_CHERI_LOAD, ly a4, 0(s2)
    PM_FAULT "\pre sy, last byte out", a7, CAUSE_CHERI_STORE, sy a6, 0(s2)
    // Cache blocks: the trap value is rs1's address, transformed.
    MKCAP   a5, DATA, 64
    MKCAP   a4, DATA, 63
    addi    s0, s2, 8
    addi    t4, s1, 8
    PM_OK "\pre cbo.zero, whole block", a5, cbo.zero (s0)
    ld      a3, 0(s1)
    CHECK_EQ "\pre cbo.zero: memory", a3, 0
    PM_FAULT "\pre cbo.zero, last byte out", a4, CAUSE_CHERI_STORE, cbo.zero (s0)
    PM_FAULT "\pre cbo.inval, last byte out", a4, CAUSE_CHERI_STORE, cbo.inval (s0)
    PM_OK "\pre cbo.clean, one byte in", a4, cbo.clean (s0)
    addi    s0, s2, 64
    addi    t4, s1, 64
    PM_FAULT "\pre cbo.flush, the next block", a5, CAUSE_CHERI_STORE, cbo.flush (s0)

    // ddc around the pointer as it is, not around the transformed address.
    li      t3, \tag | DATA
    yaddrw  t6, gp, t3
    li      t0, 16
    ybndsw  t6, t6, t0
    mv      t4, s1
    PM_FAULT "\pre ld, ddc around the tagged address", t6, CAUSE_CHERI_LOAD, ld a3, 0(s2)
    PM_FAULT "\pre sd, ddc around the tagged address", t6, CAUSE_CHERI_STORE, sd a3, 0(s2)
    // The same ddc without masking: allowed there, and no memory answers.
    SET_PMM PMM_OFF
    mv      t4, s2
    PM_FAULT "\pre ld, masking off, ddc around the tagged address", t6, CAUSE_LOAD_ACCESS, ld a3, 0(s2)
    PM_FAULT "\pre ld, masking off, ddc around the memory", a6, CAUSE_CHERI_LOAD, ld a3, 0(s2)
    // MXR turns masking off.
    SET_PMM \pmm
    li      t2, MSTATUS_MXR
    csrs    CSR_MSTATUS, t2
    PM_FAULT "\pre ld, MXR set", a6, CAUSE_CHERI_LOAD, ld a3, 0(s2)
    li      t2, MSTATUS_MXR
    csrc    CSR_MSTATUS, t2
    // Effective privilege M is not masked.
    WITH_DDC a6, ld a3, 0(s2)
    CHECK_TRAP "\pre ld, effective privilege M", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "\pre ld, effective privilege M", t4
.endm

    TEST_BEGIN "h_pm_ddc: tagged pointers under a restricted ddc"
    li      t2, 3 << 13                     // FS
    csrs    CSR_MSTATUS, t2
    li      s1, DATA
    MKCAP   a6, DATA, 16
    MKCAP   a7, DATA, 15

    BARE_KINDS "Bare, PMLEN 7:", PMM_7, 0x5400000000000000
    MKCAP   a6, DATA, 16
    MKCAP   a7, DATA, 15
    BARE_KINDS "Bare, PMLEN 16:", PMM_16, 0xa5c3000000000000
    MKCAP   a6, DATA, 16
    MKCAP   a7, DATA, 15
    // PMLEN 7 keeps bits 56 to 48.
    SET_PMM PMM_7
    li      s2, 0x5404000000000000 | DATA
    PM_FAULT_AT "Bare, PMLEN 7: ld, bit 50 set", a6, CAUSE_CHERI_LOAD, 0x0004000000000000 | DATA, ld a3, 0(s2)
    PM_FAULT_AT "Bare, PMLEN 7: ld, bit 50 set, infinite ddc", gp, CAUSE_LOAD_ACCESS, 0x0004000000000000 | DATA, ld a3, 0(s2)

    // U-mode itself.
    SET_PMM PMM_7
    csrw    CSR_MEDELEG, zero
    li      t3, 0x5151
    sd      t3, 8(s1)
    li      s2, 0x5400000000000000 | DATA
    csrw    CSR_DDC, a6
    ENTER_LOWER 0, u_code
u_code:
    li      a3, 0
    TRAP_ARM 1f
    ld      a3, 8(s2)
1:  mv      a5, s8
    TRAP_ARM 2f
    ld      a4, 16(s2)
2:  mv      a7, s8
    mv      t6, s9
    TO_MMODE
    csrw    CSR_DDC, gp
    CHECK_EQ "U: ld in bounds", a5, -1
    CHECK_EQ "U: ld in bounds: data", a3, 0x5151
    CHECK_EQ "U: ld out of bounds: cause", a7, CAUSE_CHERI_LOAD
    CHECK_EQ "U: ld out of bounds: tval", t6, DATA + 16
    SET_PMM PMM_OFF
    TEST_END
