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

// The check of pm_test that fails with RVY on: senvcfg.PMM (bits 33:32).
// Without RVY FROST has Ssnpm: 10 and 11 read back and the reserved 01 keeps
// the old value. With RVY (purecap and hybrid) pointer masking is off and the
// field reads zero whatever is written. One source for the three builds.
//
// RULED for the no-RVY build: the reference model has no pointer masking, so
// its run of this program fails the three no-RVY checks marked [FROST]; the
// expectation there is upstream FROST's.
#include "rvy_test.h"
#define PMM_MASK (3 << 32)
#if defined(RVY_PROFILE_RVY0)
#define PMM_10 (2 << 32)
#define PMM_11 (3 << 32)
#else
#define PMM_10 0
#define PMM_11 0
#endif


    TEST_BEGIN "csr_pmm: senvcfg.PMM"
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
    CHECK_EQ "PMM resets to 00", a3, 0
    li      t2, 1 << 32
    csrs    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
    CHECK_EQ "PMM = 01 (reserved) keeps 00", a3, 0
    li      t2, 2 << 32
    csrw    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
#if defined(RVY_PROFILE_RVY0)
    CHECK_EQ "[FROST] PMM = 10 reads back", a3, PMM_10
#else
    CHECK_EQ "PMM = 10 reads zero", a3, PMM_10
#endif
    li      t2, 1 << 32
    csrw    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
#if defined(RVY_PROFILE_RVY0)
    CHECK_EQ "[FROST] PMM = 01 keeps 10", a3, PMM_10
#else
    CHECK_EQ "PMM = 01 reads zero", a3, 0
#endif
    li      t2, 3 << 32
    csrw    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
#if defined(RVY_PROFILE_RVY0)
    CHECK_EQ "[FROST] PMM = 11 reads back", a3, PMM_11
#else
    CHECK_EQ "PMM = 11 reads zero", a3, PMM_11
#endif
    csrw    CSR_SENVCFG, zero
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
    CHECK_EQ "PMM = 00", a3, 0
#if !defined(RVY_PROFILE_RVY0)
    // With PMM zero no address is masked: a U-mode access through an
    // address with high bits set is not turned into the low address. (The
    // no-RVY behaviour is pm_test's subject.)
    li      t2, -1
    csrw    CSR_SENVCFG, t2
    csrr    a3, CSR_SENVCFG
    li      t2, PMM_MASK
    and     a3, a3, t2
    CHECK_EQ "all ones: PMM still zero", a3, 0
    csrw    CSR_SENVCFG, zero
#endif
    TEST_END
