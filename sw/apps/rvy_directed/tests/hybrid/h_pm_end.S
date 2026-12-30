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

// Integer pointer mode with pointer masking and a restricted ddc: scalar
// accesses at the end of the masked address space without translation, and
// tagged pointers into both halves of the address space under Sv39.
//
// RULED (expected/ruled/h_pm_end.txt): expected by hand; the model has no
// pointer masking.
#include "rvy_test.h"
#include "pm.inc"

#define DATA DDR_SCRATCH
#define UP_DATA 0xffffffffc0100000          /* DATA through the upper half */
#define PTE_LEAF_U (0xd7 | 1 << 58)         /* V R W U A D and Y */

// The end of the masked address space (`top` bytes) without translation.
// No memory is there: an access ddc allows raises an access fault.
.macro BARE_WRAP pre, pmm, top
    SET_PMM \pmm
    MKCAP   a5, 0, \top                     // the masked space, whole
    MKCAP   a4, \top - 0x1000, 0x2000       // past its end
    MKCAP   t6, \top - 0x1000, 0x1000       // its last page
    li      s2, \top - 8
    PM_FAULT_AT "\pre ld, last doubleword", a5, CAUSE_LOAD_ACCESS, \top - 8, ld a3, 0(s2)
    PM_FAULT_AT "\pre sd, last doubleword", a5, CAUSE_STORE_ACCESS, \top - 8, sd a3, 0(s2)
    PM_FAULT_AT "\pre ld, past the end, ddc to the end", a5, CAUSE_CHERI_LOAD, \top - 4, ld a3, 4(s2)
    PM_FAULT_AT "\pre ld, past the end, ddc past the end", a4, CAUSE_CHERI_LOAD, \top - 4, ld a3, 4(s2)
    PM_FAULT_AT "\pre sd, past the end, ddc past the end", a4, CAUSE_CHERI_STORE, \top - 4, sd a3, 4(s2)
    PM_FAULT_AT "\pre sh, past the end, ddc past the end", a4, CAUSE_CHERI_STORE, \top - 1, sh a3, 7(s2)
    PM_FAULT_AT "\pre ld, past the end, infinite ddc", gp, CAUSE_LOAD_ACCESS, \top - 4, ld a3, 4(s2)
    PM_FAULT_AT "\pre lw, up to the end", t6, CAUSE_LOAD_ACCESS, \top - 4, lw a3, 4(s2)
    PM_FAULT_AT "\pre cbo.zero, last block", t6, CAUSE_STORE_ACCESS, \top - 8, cbo.zero (s2)
    // The offset carries the address over the end, to byte 8.
    MKCAP   a5, 8, 8
    ld      t3, 8(zero)
    li      a3, 0
    PM_OK "\pre ld, offset over the end", a5, ld a3, 16(s2)
    CHECK_RR "\pre ld, offset over the end: data", a3, t3
    PM_FAULT_AT "\pre ld, offset over the end, out of bounds", a5, CAUSE_CHERI_LOAD, 16, ld a3, 24(s2)
    // And below byte 0, to the end: a zero-extended address, not a negative
    // one.
    li      s2, \top                        // byte 0, with a tag
    PM_FAULT_AT "\pre ld, offset below 0", t6, CAUSE_LOAD_ACCESS, \top - 8, ld a3, -8(s2)
    MKCAP   t6, 0xfffffffffffff000, 0x1000
    PM_FAULT_AT "\pre ld, offset below 0, ddc around -8", t6, CAUSE_CHERI_LOAD, \top - 8, ld a3, -8(s2)
.endm

// Under Sv39: DATA through the low half and through the upper half, with the
// masked bits set to `tag` and, for the upper half, to anything but ones.
.macro SV39 pre, pmm, tag, keep, hole
    SET_PMM \pmm
    li      t3, 0x1020304050607080
    sd      t3, 0(s1)
    sd      t3, 8(s1)
    li      s2, \tag | DATA
    li      a3, 0
    addi    t4, s1, 8
    PM_OK "\pre ld, low half", a6, ld a3, 8(s2)
    CHECK_RR "\pre ld, low half: data", a3, t3
    PM_FAULT "\pre ld, low half, last byte out", a7, CAUSE_CHERI_LOAD, ld a3, 8(s2)
    MKCAP   a5, UP_DATA, 16
    MKCAP   a4, UP_DATA, 15
    li      s2, \tag | (UP_DATA & \keep)
    li      t4, UP_DATA + 8
    li      a3, 0
    PM_OK "\pre ld, upper half", a5, ld a3, 8(s2)
    CHECK_RR "\pre ld, upper half: data", a3, t3
    PM_FAULT "\pre ld, upper half, last byte out", a4, CAUSE_CHERI_LOAD, ld a3, 8(s2)
    li      a3, 0x77
    PM_OK "\pre sd, upper half", a5, sd a3, 8(s2)
    ld      a3, 8(s1)
    CHECK_EQ "\pre sd, upper half: memory", a3, 0x77
    PM_FAULT "\pre sd, upper half, last byte out", a4, CAUSE_CHERI_STORE, sd a3, 8(s2)
    addi    s0, s2, 8
    PM_FAULT "\pre amoadd.w, upper half, out", a4, CAUSE_CHERI_STORE, amoadd.d a3, a3, (s0)
    PM_FAULT "\pre ld, upper half, ddc around the low half", a6, CAUSE_CHERI_LOAD, ld a3, 8(s2)
    // An address that is not canonical in the bits that are left: a page
    // fault under infinite bounds, and out of any others.
    li      s2, \tag | \hole | DATA
    PM_FAULT_AT "\pre ld, not canonical, infinite ddc", gp, CAUSE_LOAD_PAGE, \hole | DATA, ld a3, 0(s2)
    PM_FAULT_AT "\pre sd, not canonical, infinite ddc", gp, CAUSE_STORE_PAGE, \hole | DATA, sd a3, 0(s2)
    MKCAP   t6, \hole | DATA, 16
    PM_FAULT_AT "\pre ld, not canonical, ddc around it", t6, CAUSE_CHERI_LOAD, \hole | DATA, ld a3, 0(s2)
    // Over the end of the address space, from the upper half to the lower.
    li      s2, \tag | (-8 & \keep)
    PM_FAULT_AT "\pre ld, offset over the end", gp, CAUSE_LOAD_PAGE, 8, ld a3, 16(s2)
    PM_FAULT_AT "\pre ld, across the end, finite ddc", a5, CAUSE_CHERI_LOAD, -4, ld a3, 4(s2)
.endm

    TEST_BEGIN "h_pm_end: the end of the masked space, and Sv39"
    li      s1, DATA
    MKCAP   a6, DATA, 16
    MKCAP   a7, DATA, 15

    BARE_WRAP "Bare, 2^57:", PMM_7, 1 << 57
    BARE_WRAP "Bare, 2^48:", PMM_16, 1 << 48

    // One 1 GiB leaf of DDR in each half; nothing else is mapped.
    PT_AT   s3
    li      t2, (0x80000000 >> 2) | PTE_LEAF_U
    sd      t2, 16(s3)
    li      t3, 511 * 8
    add     t3, s3, t3
    sd      t2, 0(t3)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    SV39 "Sv39, PMLEN 7:", PMM_7, 0x5400000000000000, 0x01ffffffffffffff, 1 << 50
    SV39 "Sv39, PMLEN 16:", PMM_16, 0x25c3000000000000, 0x0000ffffffffffff, 1 << 45
    csrw    CSR_SATP, zero
    sfence.vma
    SET_PMM PMM_OFF
    TEST_END
