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

// YMODER and YMODEW, and the pointer-mode bit under YPERMC.
#include "rvy_test.h"
    TEST_BEGIN "h_ymode: YMODER, YMODEW, P under YPERMC"

    // gp is the root with P = 1.
    ymoder  s0, gp
    CHECK_EQ "ymoder root: integer pointer mode", s0, 1
    ymoder  s0, zero
    CHECK_EQ "ymoder null: 0", s0, 0
    li      t2, 0
    ymodew  s1, gp, t2
    ymoder  s0, s1
    CHECK_EQ "ymodew 0 then ymoder", s0, 0
    ytagr   s0, s1
    CHECK_EQ "ymodew keeps the tag", s0, 1
    yhir    s0, s1
    CHECK_EQ "ymodew 0: metadata", s0, META_ROOT_Y
    li      t2, 1
    ymodew  s2, s1, t2
    yeq     s0, s2, gp
    CHECK_EQ "ymodew 1 gives back the original", s0, 1
    li      t2, 0xfffffffffffffffe
    ymodew  s2, gp, t2
    ymoder  s0, s2
    CHECK_EQ "ymodew uses bit 0 of rs2 only (even)", s0, 0
    li      t2, 0x8000000000000001
    ymodew  s2, s1, t2
    ymoder  s0, s2
    CHECK_EQ "ymodew uses bit 0 of rs2 only (odd)", s0, 1
    // Without X there is no mode: YMODER reads 0, YMODEW changes nothing.
    li      t2, PERM_X
    ypermc  s3, gp, t2
    yhir    s0, s3
    CHECK_EQ "ypermc clearing X clears P", s0, 0xf01ce80000000000
    ymoder  s0, s3
    CHECK_EQ "ymoder without X", s0, 0
    li      t2, 1
    ymodew  s2, s3, t2
    yeq     s0, s2, s3
    CHECK_EQ "ymodew without X: unchanged", s0, 1
    // YPERMC that keeps X keeps P.
    li      t2, PERM_W
    ypermc  s2, gp, t2
    ymoder  s0, s2
    CHECK_EQ "ypermc keeping X keeps P", s0, 1
    // Sealed: the tag is cleared and the mode is not changed.
    yseale  s2, gp
    li      t2, 0
    ymodew  a3, s2, t2
    ytagr   s0, a3
    CHECK_EQ "ymodew sealed: tag clear", s0, 0
    ymoder  s0, a3
    CHECK_EQ "ymodew sealed: mode unchanged", s0, 1
    ymoder  s0, s2
    CHECK_EQ "ymoder of a sealed capability", s0, 1
    // Untagged, well formed: the bit is still updated.
    yhir    t3, gp
    yhiw    s2, zero, t3
    ymodew  a3, s2, t2
    ymoder  s0, a3
    CHECK_EQ "ymodew untagged: mode written", s0, 0
    ytagr   s0, a3
    CHECK_EQ "ymodew untagged: no tag", s0, 0
    // Malformed (reserved bit): tag clear, bits unchanged; YMODER reads 0.
    li      t2, 1 << 28
    or      t3, t3, t2
    yhiw    s2, zero, t3
    li      t2, 0
    ymodew  a3, s2, t2
    yhir    s0, a3
    CHECK_RR "ymodew malformed: bits unchanged", s0, t3
    ymoder  s0, s2
    CHECK_EQ "ymoder malformed", s0, 0
    // P set without X is malformed.
    li      t3, 0xf01cf80000000000
    yhiw    s2, zero, t3
    ypermr  s0, s2
    CHECK_EQ "P without X: malformed, no permissions", s0, PERM_NONE
    ymoder  s0, s2
    CHECK_EQ "P without X: ymoder 0", s0, 0
    // YMODEW with rd = x0 is not YMODEW (that space holds YMODESW).
    TRAP_ARM 1f
    INSN32(0x56c4807b)                      // ymodew zero, s1, a2
1:  CHECK_TRAP "ymodew rd=x0", CAUSE_ILLEGAL
    CHECK_TVAL "ymodew rd=x0", 0x56c4807b
    // The mode bit takes part in YEQ, YSS and YBLD like any metadata bit.
    li      t2, 0
    ymodew  s1, gp, t2
    yeq     s0, s1, gp
    CHECK_EQ "yeq: modes differ", s0, 0
    yss     s0, gp, s1
    CHECK_EQ "yss: bounds and permissions equal, modes differ", s0, 1
    yhir    t3, s1
    yhiw    s2, zero, t3
    ybld    a3, gp, s2
    ytagr   s0, a3
    CHECK_EQ "ybld of a capability-mode value from an integer-pointer-mode root", s0, 1
    ymoder  s0, a3
    CHECK_EQ "ybld keeps the mode of rs2", s0, 0
    // JAL link in capability mode is a sentry with P = 0.
    CAP_ON
    jal     a3, 2f
2:  CAP_OFF
    ymoder  s0, a3
    CHECK_EQ "capability-mode link: P = 0", s0, 0
    ytyper  s0, a3
    CHECK_EQ "capability-mode link: sealed", s0, 1
    TEST_END
