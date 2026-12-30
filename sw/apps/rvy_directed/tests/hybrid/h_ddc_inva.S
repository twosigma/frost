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

// Writes of ddc with an address that is not valid for Sv39 (bits 63 to 39 do
// not repeat bit 38), from S-mode under Sv39. ddc holds every address, so
// whether such a write of a capability with finite bounds clears the tag is
// implementation-defined: FROST keeps the capability as written, and a write
// of the address alone clears the tag only by the rule for setting an address
// (sealed, or not representable). The code pointers stvec and sepc drop the tag
// of the same capability. The reference profile has
// extensions.Y.invalidate_ddc_with_invalid_addr false for this program.
#include "rvy_test.h"
#define PTE_RW (0xc7 | 1 << 58)             /* V R W A D and Y, supervisor */
#define PTE_RWX (0xcf | 1 << 58)
#define BIT38 0x4000000000
#define VA_BAD (BIT38 + 0x1000)             /* bit 38 set, bits 63 to 39 clear */

// The parts of the capability in a register.
.macro PARTS name, reg, tag, address, base, length
    ytagr   s0, \reg
    CHECK_EQ "\name: tag", s0, \tag
    CHECK_EQ "\name: address", \reg, \address
    ybaser  s0, \reg
    CHECK_EQ "\name: base", s0, \base
    ylenr   s0, \reg
    CHECK_EQ "\name: length", s0, \length
.endm

// Write a capability to a code pointer whole (in capability mode) and read it
// back into a3; the old value is restored.
.macro CODE_POINTER csr, reg
    CAP_ON
    csrrw   a4, \csr, \reg
    csrrw   a3, \csr, a4
    CAP_OFF
.endm

    TEST_BEGIN "h_ddc_inva: ddc with an invalid address"
    li      t2, ENVCFG_Y
    csrs    CSR_MENVCFG, t2
    // 1 GiB leaves for low memory, the console and DDR; nothing else is
    // mapped.
    PT_AT   s1
    li      t2, PTE_RWX
    sd      t2, 0(s1)
    li      t2, (0x40000000 >> 2) | PTE_RW
    sd      t2, 8(s1)
    li      t2, (0x80000000 >> 2) | PTE_RWX
    sd      t2, 16(s1)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    // No memory is accessed while ddc is not the root.
    // The whole capability, in both pointer modes.
    MKCAP   s2, VA_BAD, 0x1000
    csrw    CSR_DDC, s2
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    PARTS "ddc, whole write, invalid address", a3, 1, VA_BAD, VA_BAD, 0x1000
    yeq     s0, a3, s2
    CHECK_EQ "ddc, whole write, invalid address: as written", s0, 1
    CAP_ON
    csrw    CSR_DDC, s2
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    CAP_OFF
    PARTS "ddc, whole write in capability mode, invalid address", a3, 1, VA_BAD, VA_BAD, 0x1000
    // Controls: a valid address, and infinite bounds.
    MKCAP   s3, DDR_SCRATCH, 0x1000
    csrw    CSR_DDC, s3
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    PARTS "ddc, whole write, valid address", a3, 1, DDR_SCRATCH, DDR_SCRATCH, 0x1000
    CAPAT   a5, VA_BAD
    csrw    CSR_DDC, a5
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    yeq     s0, a3, a5
    CHECK_EQ "ddc, whole write, invalid address, infinite bounds: as written", s0, 1

    // The address alone: csrs sets bit 38 of a valid address. The bounds
    // reach the new address, so it is representable.
    li      t4, BIT38
    MKCAP   a5, 0, 0x8000000000
    li      t2, 0x1000
    yaddrw  a5, a5, t2
    csrw    CSR_DDC, a5
    csrs    CSR_DDC, t4
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    PARTS "ddc, address write, invalid address", a3, 1, VA_BAD, 0, 0x8000000000
    // The same with a sealed ddc.
    yseale  a6, a5
    csrw    CSR_DDC, a6
    csrs    CSR_DDC, t4
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    ytagr   s0, a3
    CHECK_EQ "ddc sealed, address write, invalid address: tag", s0, 0
    CHECK_EQ "ddc sealed, address write, invalid address: address", a3, VA_BAD
    // The same with bounds that do not reach the new address.
    csrw    CSR_DDC, s3
    csrs    CSR_DDC, t4
    csrr    a3, CSR_DDC
    csrw    CSR_DDC, gp
    ytagr   s0, a3
    CHECK_EQ "ddc, address write, not representable: tag", s0, 0
    CHECK_EQ "ddc, address write, not representable: address", a3, BIT38 + DDR_SCRATCH

    // Contrast: the first capability in the code pointers, which keep the tag
    // of the one with a valid address.
    CODE_POINTER CSR_STVEC, s2
    ytagr   s0, a3
    CHECK_EQ "stvec, whole write, invalid address: tag", s0, 0
    CHECK_EQ "stvec, whole write, invalid address: address", a3, VA_BAD
    CODE_POINTER CSR_STVEC, s3
    ytagr   s0, a3
    CHECK_EQ "stvec, whole write, valid address: tag", s0, 1
    CODE_POINTER CSR_SEPC, s2
    ytagr   s0, a3
    CHECK_EQ "sepc, whole write, invalid address: tag", s0, 0
    CHECK_EQ "sepc, whole write, invalid address: address", a3, VA_BAD
    CODE_POINTER CSR_SEPC, s3
    ytagr   s0, a3
    CHECK_EQ "sepc, whole write, valid address: tag", s0, 1
    TO_MMODE
    csrw    CSR_SATP, zero
    CHECK_EQ "traps taken", s11, 1
    TEST_END
