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

// The check of smode_test that fails with RVY on: the all-ones readback of
// medeleg. With RVY the CHERI causes 32 to 36 are delegable as well. One
// source for the three builds.
#include "rvy_test.h"
#if defined(RVY_PROFILE_RVY0)
#define MEDELEG_MASK 0xb3ff
#define MISA_Y       0
#else
#define MEDELEG_MASK 0x1f0000b3ff
#define MISA_Y       1
#endif
    TEST_BEGIN "csr_medeleg: medeleg and mideleg WARL masks"
    csrr    a3, CSR_MISA
    srli    a3, a3, 24
    andi    a3, a3, 1
    CHECK_EQ "misa.Y matches the build", a3, MISA_Y
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg resets to 0", a3, 0
    li      t2, -1
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg all-ones readback", a3, MEDELEG_MASK
    csrw    CSR_MEDELEG, zero
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg clears", a3, 0
    // Each CHERI cause bit on its own.
    li      t2, 1 << 32
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bit 32", a3, MEDELEG_MASK & (1 << 32)
    li      t2, 1 << 33
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bit 33", a3, MEDELEG_MASK & (1 << 33)
    li      t2, 1 << 34
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bit 34", a3, MEDELEG_MASK & (1 << 34)
    li      t2, 1 << 35
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bit 35", a3, MEDELEG_MASK & (1 << 35)
    li      t2, 1 << 36
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bit 36", a3, MEDELEG_MASK & (1 << 36)
    li      t2, (1 << 37) | (1 << 31) | (1 << 63)
    csrw    CSR_MEDELEG, t2
    csrr    a3, CSR_MEDELEG
    CHECK_EQ "medeleg bits 31, 37 and 63 read zero", a3, 0
    csrw    CSR_MEDELEG, zero
    // mideleg: SSI, STI and SEI (0x222), and LCOFI (bit 13) when the hart
    // implements Sscofpmf (riscv-isa-manual, Sscofpmf: mideleg bit 13 is
    // writable). Whether it does is read from mie, whose LCOFIE bit is
    // writable exactly then; FROST implements Sscofpmf in every build.
    csrr    t3, 0x304                   // mie
    li      t2, 1 << 13
    csrs    0x304, t2
    csrr    a4, 0x304
    csrw    0x304, t3
    and     a4, a4, t2
    ori     a4, a4, 0x222
    li      t2, -1
    csrw    CSR_MIDELEG, t2
    csrr    a3, CSR_MIDELEG
    CHECK_RR "mideleg all-ones readback", a3, a4
    csrw    CSR_MIDELEG, zero
    TEST_END
