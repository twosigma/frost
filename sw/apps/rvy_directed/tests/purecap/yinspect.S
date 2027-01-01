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

// Field readers: YTAGR, YPERMR, YTYPER, YBASER, YTOPR, YLENR on the root, on
// NULL, on a bounded capability and on malformed values.
#include "rvy_test.h"
    TEST_BEGIN "yinspect: YTAGR YPERMR YTYPER YBASER YTOPR YLENR"

    ytagr   s0, gp
    CHECK_EQ "root tag", s0, 1
    ypermr  s0, gp
    CHECK_EQ "root perms", s0, PERM_ROOT
    ytyper  s0, gp
    CHECK_EQ "root type", s0, 0
    ybaser  s0, gp
    CHECK_EQ "root base", s0, 0
    ytopr   s0, gp
    CHECK_EQ "root top saturates", s0, -1
    ylenr   s0, gp
    CHECK_EQ "root length saturates", s0, -1

    ytagr   s0, zero
    CHECK_EQ "null tag", s0, 0
    ypermr  s0, zero
    CHECK_EQ "null perms", s0, PERM_NONE
    ytyper  s0, zero
    CHECK_EQ "null type", s0, 0
    ybaser  s0, zero
    CHECK_EQ "null base", s0, 0
    ytopr   s0, zero
    CHECK_EQ "null top saturates", s0, -1
    ylenr   s0, zero
    CHECK_EQ "null length saturates", s0, -1

    MKCAP   s1, DDR_SCRATCH + 0x40, 0x230
    ybaser  s0, s1
    CHECK_EQ "bounded base", s0, DDR_SCRATCH + 0x40
    ytopr   s0, s1
    CHECK_EQ "bounded top", s0, DDR_SCRATCH + 0x270
    ylenr   s0, s1
    CHECK_EQ "bounded length", s0, 0x230
    // The address moves; the bounds do not.
    yaddi   s2, s1, 0x100
    ybaser  s0, s2
    CHECK_EQ "base after address move", s0, DDR_SCRATCH + 0x40
    ytopr   s0, s2
    CHECK_EQ "top after address move", s0, DDR_SCRATCH + 0x270
    // The readers do not need a tag.
    yhir    s3, s1
    yhiw    s2, s1, s3
    ybaser  s0, s2
    CHECK_EQ "untagged base", s0, DDR_SCRATCH + 0x40
    ylenr   s0, s2
    CHECK_EQ "untagged length", s0, 0x230
    ypermr  s0, s2
    CHECK_EQ "untagged perms", s0, PERM_ROOT
    yseale  s2, s1
    ytyper  s0, s2
    CHECK_EQ "sealed type", s0, 1
    ypermr  s0, s2
    CHECK_EQ "sealed perms", s0, PERM_ROOT

    // Malformed: a reserved metadata bit set (bit 28).
    li      t2, 1 << 28
    or      s3, s3, t2
    yhiw    s2, s1, s3
    ybaser  s0, s2
    CHECK_EQ "reserved bit: base 0", s0, 0
    ytopr   s0, s2
    CHECK_EQ "reserved bit: top 0", s0, 0
    ylenr   s0, s2
    CHECK_EQ "reserved bit: length 0", s0, 0
    ypermr  s0, s2
    CHECK_EQ "reserved bit: no perms", s0, PERM_NONE
#ifdef RVY_HYBRID_ENTRY
    // P is valid for an executable capability, even when its tag is clear.
    li      s3, META_ROOT_I
    yhiw    s2, zero, s3
    ypermr  s0, s2
    CHECK_EQ "integer-pointer root perms", s0, PERM_ROOT
    ylenr   s0, s2
    CHECK_EQ "integer-pointer root length saturates", s0, -1
    // P must be zero on a non-executable capability.
    li      s3, META_ROOT_I & ~((1 << 48) | (1 << 49))
    yhiw    s2, zero, s3
    ypermr  s0, s2
    CHECK_EQ "P without X: no perms", s0, PERM_NONE
    ylenr   s0, s2
    CHECK_EQ "P without X: length 0", s0, 0
#else
    // Malformed: the pointer-mode bit, reserved without Zyhybrid.
    li      s3, META_ROOT_I
    yhiw    s2, zero, s3
    ypermr  s0, s2
    CHECK_EQ "P bit without Zyhybrid: no perms", s0, PERM_NONE
    ylenr   s0, s2
    CHECK_EQ "P bit without Zyhybrid: length 0", s0, 0
#endif
    // Malformed permissions: ASR without X (AP bit 49 without bit 48).
    li      s3, 0xf01ee80000000000
    yhiw    s2, zero, s3
    ypermr  s0, s2
    CHECK_EQ "ASR without X: no perms", s0, PERM_NONE
    ylenr   s0, s2
    CHECK_EQ "ASR without X: length 0", s0, 0
    // Malformed bounds: internal exponent above the maximum (EF = 0, E field 63).
    li      s3, 0xf01fe80000000000 | (7 << 14) | 7
    yhiw    s2, zero, s3
    ylenr   s0, s2
    CHECK_EQ "exponent too large: length 0", s0, 0
    ybaser  s0, s2
    CHECK_EQ "exponent too large: base 0", s0, 0
    ypermr  s0, s2
    CHECK_EQ "exponent too large: no perms", s0, PERM_NONE
    TEST_END
