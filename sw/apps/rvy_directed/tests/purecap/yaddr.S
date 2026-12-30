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

// Address arithmetic: YADD, YADDI, YADDRW, YMV and the Zba forms
// (YSH1ADD..YSH4ADD and the .UW forms, hand-encoded), at the edges of the
// representable range.
#include "rvy_test.h"
#define YSHADD(f7, rd, rs1, rs2) .insn r 0x7b, 0, f7, rd, rs1, rs2
    TEST_BEGIN "yaddr: YADD YADDI YADDRW YMV YSHnADD"

    // Exponent 0, base 0x80100000: representable from base - 0x1000 to
    // base + 0x2fff.
    MKCAP   s1, DDR_SCRATCH, 0x100
    yaddi   s2, s1, 0xff
    ytagr   s0, s2
    CHECK_EQ "yaddi inside", s0, 1
    CHECK_EQ "yaddi address", s2, DDR_SCRATCH + 0xff
    yaddi   s2, s1, 0x100
    ytagr   s0, s2
    CHECK_EQ "yaddi to the top: tag kept", s0, 1
    li      t2, 0x2fff
    yadd    s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yadd last representable", s0, 1
    li      t2, 0x3000
    yadd    s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yadd first unrepresentable above", s0, 0
    CHECK_EQ "address still written", s2, DDR_SCRATCH + 0x3000
    li      t2, -0x1000
    yadd    s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yadd lowest representable", s0, 1
    li      t2, -0x1001
    yadd    s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yadd first unrepresentable below", s0, 0
    yaddi   s2, s1, -1
    ytagr   s0, s2
    CHECK_EQ "yaddi negative", s0, 1
    CHECK_EQ "yaddi negative address", s2, DDR_SCRATCH - 1

    li      t2, DDR_SCRATCH + 0x2fff
    yaddrw  s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yaddrw last representable", s0, 1
    li      t2, DDR_SCRATCH + 0x3000
    yaddrw  s2, s1, t2
    ytagr   s0, s2
    CHECK_EQ "yaddrw unrepresentable", s0, 0
    yhir    s3, s1
    yhir    s0, s2
    CHECK_RR "yaddrw unrepresentable keeps metadata", s0, s3
    yaddrw  s2, s1, zero
    ytagr   s0, s2
    CHECK_EQ "yaddrw to 0 from a small capability", s0, 0

    // Sealed and untagged sources.
    yseale  s4, s1
    yaddi   s2, s4, 4
    ytagr   s0, s2
    CHECK_EQ "yaddi sealed", s0, 0
    yaddi   s2, s4, 0
    ytagr   s0, s2
    CHECK_EQ "yaddi 0 sealed", s0, 0
    li      t2, DDR_SCRATCH
    yaddrw  s2, s4, t2
    ytagr   s0, s2
    CHECK_EQ "yaddrw same address sealed", s0, 0
    yhiw    s4, s1, s3
    yaddi   s2, s4, 4
    ytagr   s0, s2
    CHECK_EQ "yaddi untagged", s0, 0
    yhir    s0, s2
    CHECK_RR "yaddi untagged keeps metadata", s0, s3

    // The root is representable everywhere.
    li      t2, -1
    yaddrw  s2, gp, t2
    ytagr   s0, s2
    CHECK_EQ "root yaddrw all ones", s0, 1
    yaddi   s2, s2, 1
    ytagr   s0, s2
    CHECK_EQ "root wraps", s0, 1
    CHECK_EQ "root wrapped address", s2, 0

    // YMV copies everything; an integer move does not.
    ymv     s2, s1
    yeq     s0, s2, s1
    CHECK_EQ "ymv equal", s0, 1
    yseale  s4, s1
    ymv     s2, s4
    yeq     s0, s2, s4
    CHECK_EQ "ymv sealed equal", s0, 1
    mv      s2, s1
    ytagr   s0, s2
    CHECK_EQ "integer mv clears the tag", s0, 0
    yhir    s0, s2
    CHECK_EQ "integer mv clears the metadata", s0, 0
    add     s2, s1, zero
    yhir    s0, s2
    CHECK_EQ "integer add clears the metadata", s0, 0

    // Zba forms: rd = rs2 (capability) + (rs1 << n).
    li      t2, 0x10
    YSHADD(0x05, s2, t2, s1)
    ytagr   s0, s2
    CHECK_EQ "ysh1add tag", s0, 1
    CHECK_EQ "ysh1add address", s2, DDR_SCRATCH + 0x20
    YSHADD(0x0d, s2, t2, s1)
    CHECK_EQ "ysh2add address", s2, DDR_SCRATCH + 0x40
    YSHADD(0x15, s2, t2, s1)
    CHECK_EQ "ysh3add address", s2, DDR_SCRATCH + 0x80
    YSHADD(0x1d, s2, t2, s1)
    ytagr   s0, s2
    CHECK_EQ "ysh4add tag", s0, 1
    CHECK_EQ "ysh4add address", s2, DDR_SCRATCH + 0x100
    li      t2, 0x600
    YSHADD(0x15, s2, t2, s1)
    ytagr   s0, s2
    CHECK_EQ "ysh3add unrepresentable", s0, 0
    CHECK_EQ "ysh3add unrepresentable address", s2, DDR_SCRATCH + 0x3000
    li      t2, 0xffffffff00000010
    YSHADD(0x25, s2, t2, s1)
    ytagr   s0, s2
    CHECK_EQ "ysh1add.uw tag", s0, 1
    CHECK_EQ "ysh1add.uw address", s2, DDR_SCRATCH + 0x20
    YSHADD(0x2d, s2, t2, s1)
    CHECK_EQ "ysh2add.uw address", s2, DDR_SCRATCH + 0x40
    YSHADD(0x35, s2, t2, s1)
    CHECK_EQ "ysh3add.uw address", s2, DDR_SCRATCH + 0x80
    YSHADD(0x3d, s2, t2, s1)
    CHECK_EQ "ysh4add.uw address", s2, DDR_SCRATCH + 0x100
    YSHADD(0x05, s2, t2, s1)
    ytagr   s0, s2
    CHECK_EQ "ysh1add with a 64-bit index: unrepresentable", s0, 0
    yseale  s4, s1
    li      t2, 1
    YSHADD(0x05, s2, t2, s4)
    ytagr   s0, s2
    CHECK_EQ "ysh1add sealed", s0, 0
    TEST_END
