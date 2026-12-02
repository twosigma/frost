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

// Svyrg state: mstatus/sstatus UYRG (61), SYRG (60), YRGE (59). Svyrg is part
// of RVY in both RVY builds and absent without RVY.
//
// riscv-cheri f24621e3:
//   src/cheri/riscv-priv-integration.adoc:165-172  the three fields, furnished
//       by Svyrg, reside in mstatus; sstatus is a restricted view of them
//   :174-216, :515-548  positions 59, 60, 61 in mstatus and sstatus; 58 and
//       62 stay WPRI
//   :256  Svyrg is for RV64Y only, so without RVY the fields are not
//       furnished and read zero (src/priv-csrs.adoc:1222-1224)
// No legality rule is stated, so with Svyrg all eight values are kept.
// Reset value: the spec states none; the model resets
// mstatus to zero apart from SXL/UXL, and FROST resets the three bits to 0.
// The reset checks below hold that choice.
#include "rvy_test.h"
#define YRG_SHIFT 59
#define YRG_MASK  (7 << YRG_SHIFT)
#ifdef RVY_PROFILE_RVY0
#define KEEP 0                                  /* not furnished */
#else
#define KEEP 7
#endif

// FIELD reg, csr: reg = bits 61:59 of the CSR.
.macro FIELD reg, csr
    csrr    \reg, \csr
    srli    \reg, \reg, YRG_SHIFT
    andi    \reg, \reg, 7
.endm

// Write value v (0..7) to the field through csr_w; check it in both views.
.macro ONE_VALUE csr_w, name, v
    li      t2, YRG_MASK
    csrc    \csr_w, t2
    li      t2, \v << YRG_SHIFT
    csrs    \csr_w, t2
    FIELD   a3, CSR_MSTATUS
    CHECK_EQ "\name \v: mstatus reads", a3, (\v & KEEP)
    FIELD   a3, CSR_SSTATUS
    CHECK_EQ "\name \v: sstatus reads", a3, (\v & KEEP)
.endm

    TEST_BEGIN "csr_svyrg: mstatus/sstatus UYRG, SYRG, YRGE"
    FIELD   a3, CSR_MSTATUS
    CHECK_EQ "reset: mstatus bits 61:59", a3, 0
    FIELD   a3, CSR_SSTATUS
    CHECK_EQ "reset: sstatus bits 61:59", a3, 0
    .irp v, 1, 2, 4, 3, 5, 6, 7, 0
    ONE_VALUE CSR_MSTATUS, "mstatus write", \v
    .endr
    .irp v, 1, 2, 4, 7, 0
    ONE_VALUE CSR_SSTATUS, "sstatus write", \v
    .endr
    // The WPRI neighbours stay zero.
    li      t2, (1 << 58) | (1 << 62)
    csrs    CSR_MSTATUS, t2
    csrr    a3, CSR_MSTATUS
    and     a3, a3, t2
    CHECK_EQ "mstatus bits 58 and 62 stay zero", a3, 0
    // From S-mode through sstatus.
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    li      t2, YRG_MASK
    csrs    CSR_SSTATUS, t2
    FIELD   a4, CSR_SSTATUS
    csrc    CSR_SSTATUS, t2
    FIELD   a5, CSR_SSTATUS
    TO_MMODE
    CHECK_EQ "S: sstatus after setting all three", a4, KEEP
    CHECK_EQ "S: sstatus after clearing all three", a5, 0
    FIELD   a3, CSR_MSTATUS
    CHECK_EQ "S: mstatus view after clearing", a3, 0
    TEST_END
