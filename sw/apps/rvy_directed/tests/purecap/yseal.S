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

// Sealing and building: YSEALE (sentries), YUNSEALS, YBLD, YSS, YEQ.
#include "rvy_test.h"
    TEST_BEGIN "yseal: YSEALE YUNSEALS YBLD YSS YEQ"

    MKCAP   s1, DDR_SCRATCH, 0x100
    yhir    s5, s1

    // YSEALE.
    yseale  s2, s1
    ytagr   s0, s2
    CHECK_EQ "yseale tag", s0, 1
    ytyper  s0, s2
    CHECK_EQ "yseale type", s0, 1
    CHECK_RR "yseale address", s2, s1
    yseale  s3, s2
    ytagr   s0, s3
    CHECK_EQ "yseale of a sealed capability: tag clear", s0, 0
    ytyper  s0, s3
    CHECK_EQ "yseale of a sealed capability: still sealed", s0, 1
    yhiw    s4, s1, s5
    yseale  s3, s4
    ytagr   s0, s3
    CHECK_EQ "yseale untagged: tag clear", s0, 0
    ytyper  s0, s3
    CHECK_EQ "yseale untagged: sealed", s0, 1
    li      t2, 1 << 28
    or      t3, s5, t2
    yhiw    s4, s1, t3
    yseale  s3, s4
    ytagr   s0, s3
    CHECK_EQ "yseale malformed: tag clear", s0, 0
    // A JAL link is a sentry.
    jal     s3, 1f
1:  ytyper  s0, s3
    CHECK_EQ "jal link is sealed", s0, 1
    ytagr   s0, s3
    CHECK_EQ "jal link tag", s0, 1

    // YUNSEALS rd, rs1 (authority), rs2 (sealed).
    yunseals s3, gp, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by the root: tag", s0, 1
    ytyper  s0, s3
    CHECK_EQ "yunseals by the root: unsealed", s0, 0
    yeq     s0, s3, s1
    CHECK_EQ "yunseals gives back the original", s0, 1
    yunseals s3, s1, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by an equal capability", s0, 1
    yunseals s3, gp, s1
    ytagr   s0, s3
    CHECK_EQ "yunseals of an unsealed capability: tag clear", s0, 0
    yunseals s3, s2, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by a sealed authority: tag clear", s0, 0
    ybndswi s4, s1, 0x80
    yunseals s3, s4, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by a smaller authority: tag clear", s0, 0
    ytyper  s0, s3
    CHECK_EQ "yunseals by a smaller authority: unsealed anyway", s0, 0
    li      t2, PERM_W
    ypermc  s4, s1, t2
    yunseals s3, s4, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by an authority with fewer permissions: tag clear", s0, 0
    yhir    t3, gp
    yhiw    s4, zero, t3
    yunseals s3, s4, s2
    ytagr   s0, s3
    CHECK_EQ "yunseals by an untagged authority: tag clear", s0, 0

    // YBLD rd, rs1 (authority), rs2 (bits).
    yhiw    s4, s1, s5
    ybld    s3, gp, s4
    ytagr   s0, s3
    CHECK_EQ "ybld from the root: tag", s0, 1
    yeq     s0, s3, s1
    CHECK_EQ "ybld gives the original", s0, 1
    ybld    s3, s1, s4
    ytagr   s0, s3
    CHECK_EQ "ybld from an equal authority", s0, 1
    ybndswi a3, s1, 0x80
    ybld    s3, a3, s4
    ytagr   s0, s3
    CHECK_EQ "ybld bounds beyond the authority: tag clear", s0, 0
    yhir    s0, s3
    CHECK_RR "ybld failed: rs2 bits kept", s0, s5
    li      t2, PERM_LM
    ypermc  a3, s1, t2
    ybld    s3, a3, s4
    ytagr   s0, s3
    CHECK_EQ "ybld permissions beyond the authority: tag clear", s0, 0
    li      t2, PERM_G
    ypermc  a3, s1, t2
    ybld    s3, a3, s4
    ytagr   s0, s3
    CHECK_EQ "ybld level above the authority: tag clear", s0, 0
    yseale  a3, gp
    ybld    s3, a3, s4
    ytagr   s0, s3
    CHECK_EQ "ybld sealed authority: tag clear", s0, 0
    yhir    t3, gp
    yhiw    a3, zero, t3
    ybld    s3, a3, s4
    ytagr   s0, s3
    CHECK_EQ "ybld untagged authority: tag clear", s0, 0
    li      t2, 1 << 28
    or      t3, s5, t2
    yhiw    a3, s1, t3
    ybld    s3, gp, a3
    ytagr   s0, s3
    CHECK_EQ "ybld malformed bits: tag clear", s0, 0
    // Sealed bits: the result is sealed and tagged.
    yseale  a3, s1
    yhir    t3, a3
    yhiw    a3, s1, t3
    ybld    s3, gp, a3
    ytagr   s0, s3
    CHECK_EQ "ybld sealed bits: tag", s0, 1
    ytyper  s0, s3
    CHECK_EQ "ybld sealed bits: sealed", s0, 1
    // A tagged rs2 works the same.
    ybld    s3, gp, s1
    yeq     s0, s3, s1
    CHECK_EQ "ybld tagged rs2", s0, 1

    // YSS rd, rs1, rs2: rs2 is a subset of rs1 and the tags are equal.
    yss     s0, gp, s1
    CHECK_EQ "yss root contains bounded", s0, 1
    yss     s0, s1, gp
    CHECK_EQ "yss bounded does not contain root", s0, 0
    yss     s0, s1, s1
    CHECK_EQ "yss reflexive", s0, 1
    yhiw    s4, s1, s5
    yss     s0, s1, s4
    CHECK_EQ "yss tags differ", s0, 0
    yss     s0, s4, s4
    CHECK_EQ "yss both untagged", s0, 1
    li      t2, PERM_W
    ypermc  a3, s1, t2
    yss     s0, s1, a3
    CHECK_EQ "yss fewer permissions is a subset", s0, 1
    yss     s0, a3, s1
    CHECK_EQ "yss more permissions is not", s0, 0
    li      t2, PERM_G
    ypermc  a3, s1, t2
    yss     s0, s1, a3
    CHECK_EQ "yss lower level is a subset", s0, 1
    yss     s0, a3, s1
    CHECK_EQ "yss higher level is not", s0, 0
    yaddi   a3, s1, 0x40
    yss     s0, s1, a3
    CHECK_EQ "yss ignores the address", s0, 1
    yseale  a3, s1
    yss     s0, s1, a3
    CHECK_EQ "yss ignores the seal", s0, 1
    li      t2, 1 << 28
    or      t3, s5, t2
    yhiw    a3, s1, t3
    yss     s0, a3, a3
    CHECK_EQ "yss malformed", s0, 0

    // YEQ: every bit and the tag.
    ymv     a3, s1
    yeq     s0, a3, s1
    CHECK_EQ "yeq equal", s0, 1
    yeq     s0, s4, s1
    CHECK_EQ "yeq tags differ", s0, 0
    yaddi   a3, s1, 1
    yeq     s0, a3, s1
    CHECK_EQ "yeq addresses differ", s0, 0
    li      t2, PERM_G
    ypermc  a3, s1, t2
    yeq     s0, a3, s1
    CHECK_EQ "yeq levels differ", s0, 0
    yeq     s0, zero, zero
    CHECK_EQ "yeq null null", s0, 1
    TEST_END
