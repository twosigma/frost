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

#ifdef RVY_HYBRID_ENTRY
// The reset code capabilities keep their integer pointer-mode metadata when
// read in capability pointer mode. The entry switch updates PCC and enables
// Y for the lower modes. The scratch CSRs and untouched registers are untagged.
#include "rvy_test.h"
    TEST_BEGIN "reset: capability state after entry"
    // s4 = mtvec as it was at entry (the harness then wrote its handler).
    ytagr   s0, s4
    CHECK_EQ "mtvec tag", s0, 1
    yhir    s0, s4
    CHECK_EQ "mtvec metadata: root with P = 1", s0, META_ROOT_I
#else
// Reset state of the purecap build: PCC, mtvec, mepc, stvec and sepc hold the
// root in capability pointer mode; the scratch and thread-ID CSRs and the
// registers hold no tag.
#include "rvy_test.h"
    TEST_BEGIN "reset: purecap reset state"
    // s4 = mtvec as it was at entry (the harness then wrote its handler).
    ytagr   s0, s4
    CHECK_EQ "mtvec tag", s0, 1
    yhir    s0, s4
    CHECK_EQ "mtvec metadata is the root", s0, META_ROOT_Y
#endif
    auipc   a3, 0
    yhir    s0, a3
    CHECK_EQ "PCC metadata is the root", s0, META_ROOT_Y
    ytagr   s0, a3
    CHECK_EQ "PCC tag", s0, 1
    csrr    a3, CSR_MEPC
    ytagr   s0, a3
    CHECK_EQ "mepc tag", s0, 1
    yhir    s0, a3
#ifdef RVY_HYBRID_ENTRY
    CHECK_EQ "mepc metadata: root with P = 1", s0, META_ROOT_I
    csrr    a3, CSR_STVEC
    ytagr   s0, a3
    CHECK_EQ "stvec tag", s0, 1
    yhir    s0, a3
    CHECK_EQ "stvec metadata: root with P = 1", s0, META_ROOT_I
    csrr    a3, CSR_SEPC
    ytagr   s0, a3
    CHECK_EQ "sepc tag", s0, 1
    yhir    s0, a3
    CHECK_EQ "sepc metadata: root with P = 1", s0, META_ROOT_I
#else
    CHECK_EQ "mepc metadata is the root", s0, META_ROOT_Y
    csrr    a3, CSR_STVEC
    ytagr   s0, a3
    CHECK_EQ "stvec tag", s0, 1
    yhir    s0, a3
    CHECK_EQ "stvec metadata is the root", s0, META_ROOT_Y
    csrr    a3, CSR_SEPC
    ytagr   s0, a3
    CHECK_EQ "sepc tag", s0, 1
    yhir    s0, a3
    CHECK_EQ "sepc metadata is the root", s0, META_ROOT_Y
#endif
    csrr    a3, CSR_MSCRATCH
    ytagr   s0, a3
    CHECK_EQ "mscratch tag", s0, 0
    csrr    a3, CSR_SSCRATCH
    ytagr   s0, a3
    CHECK_EQ "sscratch tag", s0, 0
    csrr    a3, CSR_MTIDC
    ytagr   s0, a3
    CHECK_EQ "mtidc tag", s0, 0
    csrr    a3, CSR_STIDC
    ytagr   s0, a3
    CHECK_EQ "stidc tag", s0, 0
    csrr    a3, CSR_UTIDC
    ytagr   s0, a3
    CHECK_EQ "utidc tag", s0, 0
    // Registers nothing has written since reset.
    ytagr   s0, s1
    CHECK_EQ "s1 tag", s0, 0
    yhir    s0, s1
    CHECK_EQ "s1 metadata", s0, 0
    ytagr   s0, s2
    CHECK_EQ "s2 tag", s0, 0
    ytagr   s0, s3
    CHECK_EQ "s3 tag", s0, 0
    ytagr   s0, a4
    CHECK_EQ "a4 tag", s0, 0
    ytagr   s0, a5
    CHECK_EQ "a5 tag", s0, 0
    ytagr   s0, t3
    CHECK_EQ "t3 tag", s0, 0
    ytagr   s0, t6
    CHECK_EQ "t6 tag", s0, 0
    csrr    a3, CSR_MENVCFG
    CHECK_EQ "menvcfg", a3, ENVCFG_Y
    csrr    a3, CSR_SENVCFG
    CHECK_EQ "senvcfg", a3, ENVCFG_Y
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg", a3, 0
    TEST_END
