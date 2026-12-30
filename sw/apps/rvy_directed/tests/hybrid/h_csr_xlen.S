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

// Width of capability CSR accesses by pointer mode. In integer pointer mode the
// widened RISC-V CSRs (mtvec, mepc, mscratch, stvec, sepc, sscratch) are read
// as an address with no metadata and written as an address; the CSRs RVY
// adds (mtidc, stidc, utidc, ddc) are YLEN in both modes.
#include "rvy_test.h"

.macro WIDENED name, csr
    // Put a whole capability in from capability mode.
    CAP_ON
    csrw    \csr, s1
    CAP_OFF
    csrr    a3, \csr                        // integer pointer mode: XLEN read
    ytagr   s0, a3
    CHECK_EQ "\name: integer-pointer-mode read has no tag", s0, 0
    yhir    s0, a3
    CHECK_EQ "\name: integer-pointer-mode read has no metadata", s0, 0
    CHECK_EQ "\name: integer-pointer-mode read is the address", a3, DDR_SCRATCH
    // Integer-pointer-mode csrrw: the old address out, the new address in, the
    // metadata kept.
    li      t2, DDR_SCRATCH + 0x40
    csrrw   a4, \csr, t2
    ytagr   s0, a4
    CHECK_EQ "\name: integer-pointer-mode csrrw result has no tag", s0, 0
    CHECK_EQ "\name: integer-pointer-mode csrrw result is the old address", a4, DDR_SCRATCH
    CAP_ON
    csrr    a5, \csr
    CAP_OFF
    ytagr   s0, a5
    CHECK_EQ "\name: after an integer write: tag kept", s0, 1
    CHECK_EQ "\name: after an integer write: address", a5, DDR_SCRATCH + 0x40
    yhir    a6, a5
    yhir    a7, s1
    CHECK_RR "\name: after an integer write: metadata kept", a6, a7
    // An integer write with a capability in rs1 still writes the address
    // only (the root in rs1 does not replace the narrow metadata).
    CAPAT   t2, DDR_SCRATCH + 0x80
    csrw    \csr, t2
    CAP_ON
    csrr    a5, \csr
    CAP_OFF
    yhir    a6, a5
    CHECK_RR "\name: integer write of a capability register: metadata kept", a6, a7
    CHECK_EQ "\name: integer write of a capability register: address", a5, DDR_SCRATCH + 0x80
    // An integer write to an unrepresentable address clears the tag.
    li      t2, 0x40
    csrw    \csr, t2
    CAP_ON
    csrr    a5, \csr
    CAP_OFF
    ytagr   s0, a5
    CHECK_EQ "\name: integer write, unrepresentable: tag clear", s0, 0
    CHECK_EQ "\name: integer write, unrepresentable: address", a5, 0x40
.endm

.macro ADDED name, csr
    csrw    \csr, s1                        // integer pointer mode: YLEN write
    csrr    a3, \csr                        // integer pointer mode: YLEN read
    yeq     s0, a3, s1
    CHECK_EQ "\name: integer-pointer-mode access is whole", s0, 1
    CAP_ON
    csrr    a4, \csr
    CAP_OFF
    yeq     s0, a4, s1
    CHECK_EQ "\name: capability-mode read agrees", s0, 1
    csrw    \csr, zero
.endm

    TEST_BEGIN "h_csr_xlen: CSR access width by pointer mode"
    csrr    s3, CSR_MTVEC                   // harness handler address
    MKCAP   s1, DDR_SCRATCH, 0x100
    WIDENED "mscratch", CSR_MSCRATCH
    WIDENED "sscratch", CSR_SSCRATCH
    WIDENED "mepc", CSR_MEPC
    WIDENED "sepc", CSR_SEPC
    WIDENED "stvec", CSR_STVEC
    ADDED   "mtidc", CSR_MTIDC
    ADDED   "stidc", CSR_STIDC
    ADDED   "utidc", CSR_UTIDC

    // mtvec: read in integer pointer mode, and its metadata from capability
    // mode.
    csrr    a3, CSR_MTVEC
    ytagr   s0, a3
    CHECK_EQ "mtvec: integer-pointer-mode read has no tag", s0, 0
    CHECK_RR "mtvec: integer-pointer-mode read is the address", a3, s3
    CAP_ON
    csrr    a5, CSR_MTVEC
    CAP_OFF
    yhir    s0, a5
    CHECK_EQ "mtvec: metadata is the reset root", s0, META_ROOT_I
    // Capability-mode CSRRS and immediate forms are address writes too.
    CAP_ON
    csrw    CSR_MSCRATCH, s1
    csrsi   CSR_MSCRATCH, 8
    csrr    a5, CSR_MSCRATCH
    CAP_OFF
    ytagr   s0, a5
    CHECK_EQ "capability-mode csrrsi: tag kept", s0, 1
    CHECK_EQ "capability-mode csrrsi: address", a5, DDR_SCRATCH + 8
    // An integer CSR read into a register that held a capability clears it.
    CAPAT   a3, 0x100
    csrr    a3, CSR_MSTATUS
    ytagr   s0, a3
    CHECK_EQ "integer CSR read clears the tag of rd", s0, 0
    TEST_END
