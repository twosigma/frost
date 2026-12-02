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

// YHIR and YHIW: the metadata word read and written whole.
#include "rvy_test.h"
    TEST_BEGIN "yhi: YHIR, YHIW"

    yhir    s0, gp
    CHECK_EQ "yhir root", s0, META_ROOT_Y
    yhir    s0, zero
    CHECK_EQ "yhir x0", s0, 0
    li      s1, 0x1234
    yhir    s0, s1
    CHECK_EQ "yhir of an integer", s0, 0

    // A bounded capability: exponent 0, base 0x80100000, length 0x100.
    MKCAP   s1, DDR_SCRATCH, 0x100
    ytagr   s0, s1
    CHECK_EQ "bounded tag", s0, 1
    yhir    s2, s1
    CHECK_EQ "yhir bounded", s2, 0xf01fe80004400000

    // YHIW: address from rs1, metadata from rs2, tag clear.
    li      s3, 0xdeadbeefcafef00d
    li      s4, 0x1122334455667788
    yhiw    a3, s4, s3
    ytagr   s0, a3
    CHECK_EQ "yhiw tag clear", s0, 0
    yhir    s0, a3
    CHECK_RR "yhiw metadata back", s0, s3
    CHECK_RR "yhiw address", a3, s4
    li      s3, -1
    yhiw    a3, s4, s3
    yhir    s0, a3
    CHECK_EQ "yhiw all ones back", s0, -1
    yhiw    a3, s4, zero
    yhir    s0, a3
    CHECK_EQ "yhiw zero back", s0, 0

    // Metadata of a valid capability written over a tagged one: no tag.
    yhiw    a3, s1, s2
    ytagr   s0, a3
    CHECK_EQ "yhiw from tagged source: tag clear", s0, 0
    yhir    s0, a3
    CHECK_RR "yhiw from tagged source: metadata", s0, s2
    ybaser  s0, a3
    CHECK_EQ "rebuilt base", s0, DDR_SCRATCH
    ylenr   s0, a3
    CHECK_EQ "rebuilt length", s0, 0x100
    // The address operand is taken as an integer: a tagged rs1 gives no tag.
    yhir    s2, gp
    yhiw    a3, gp, s2
    ytagr   s0, a3
    CHECK_EQ "yhiw root metadata on root: tag clear", s0, 0
    // rd = rs1 and rd = rs2.
    ymv     a3, s1
    li      a4, 0x55
    yhiw    a3, a3, a4
    yhir    s0, a3
    CHECK_EQ "yhiw rd=rs1", s0, 0x55
    li      a3, 0x77
    yhiw    a3, s4, a3
    yhir    s0, a3
    CHECK_EQ "yhiw rd=rs2", s0, 0x77
    // YHIR of a sealed capability shows the type bit.
    yseale  a3, s1
    yhir    s0, a3
    CHECK_EQ "yhir sealed", s0, 0xf01fe8000c400000
    // rd = x0 has no effect.
    yhir    zero, s1
    yhiw    zero, s4, s3
    CHECK_EQ "x0 stays zero", zero, 0
    TEST_END
