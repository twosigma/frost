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

// The 32-bit RVY instructions are available in integer pointer mode (with the Y
// enable set): the same results as in capability mode.
#include "rvy_test.h"
    TEST_BEGIN "h_int_rvy: 32-bit RVY instructions in integer pointer mode"

    CAPAT   s1, DDR_SCRATCH
    li      t2, 0x100
    ybndsw  s1, s1, t2
    ytagr   s0, s1
    CHECK_EQ "ybndsw", s0, 1
    yhir    s0, s1
    CHECK_EQ "yhir: bounded, root permissions, P = 1", s0, 0xf01ff80004400000
    ylenr   s0, s1
    CHECK_EQ "ylenr", s0, 0x100
    ybaser  s0, s1
    CHECK_EQ "ybaser", s0, DDR_SCRATCH
    ytopr   s0, s1
    CHECK_EQ "ytopr", s0, DDR_SCRATCH + 0x100
    ypermr  s0, s1
    CHECK_EQ "ypermr", s0, PERM_ROOT
    yaddi   s2, s1, 0x10
    CHECK_EQ "yaddi", s2, DDR_SCRATCH + 0x10
    ytagr   s0, s2
    CHECK_EQ "yaddi tag", s0, 1
    li      t2, 0x20
    yadd    s2, s1, t2
    CHECK_EQ "yadd", s2, DDR_SCRATCH + 0x20
    li      t2, DDR_SCRATCH + 0x30
    yaddrw  s2, s1, t2
    CHECK_EQ "yaddrw", s2, DDR_SCRATCH + 0x30
    ymv     s3, s1
    yeq     s0, s3, s1
    CHECK_EQ "ymv and yeq", s0, 1
    ybndswi s3, s1, 0x40
    ylenr   s0, s3
    CHECK_EQ "ybndswi", s0, 0x40
    li      t2, 0x41
    ybndsrw s3, s1, t2
    ylenr   s0, s3
    CHECK_EQ "ybndsrw", s0, 0x41
    yss     s0, s1, s3
    CHECK_EQ "yss", s0, 1
    li      t2, PERM_W
    ypermc  s3, s1, t2
    ypermr  s0, s3
    CHECK_EQ "ypermc", s0, PERM_ROOT & ~(PERM_W | PERM_SL)
    yseale  s3, s1
    ytyper  s0, s3
    CHECK_EQ "yseale and ytyper", s0, 1
    yunseals a3, gp, s3
    yeq     s0, a3, s1
    CHECK_EQ "yunseals", s0, 1
    yhir    t3, s1
    yhiw    a3, s1, t3
    ybld    a4, gp, a3
    yeq     s0, a4, s1
    CHECK_EQ "yhiw and ybld", s0, 1
    li      t2, 4096
    yamask  s0, t2
    CHECK_EQ "yamask", s0, -8
    // The sp-relative and jump instructions that are capability forms only
    // in capability mode: here ADDI on a capability register is an integer
    // add.
    ymv     a3, s1
    addi    a3, a3, 4
    ytagr   s0, a3
    CHECK_EQ "addi clears the tag", s0, 0
    TEST_END
