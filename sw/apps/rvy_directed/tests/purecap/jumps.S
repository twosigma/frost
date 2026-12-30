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

// Capability-mode AUIPC, JAL and JALR: results, links, sentries, and the PCC
// a jump installs.
#include "rvy_test.h"
    TEST_BEGIN "jumps: capability-mode AUIPC JAL JALR"

    // AUIPC: PCC with the address replaced.
1:  auipc   s1, 0
    ytagr   s0, s1
    CHECK_EQ "auipc tag", s0, 1
    yhir    s0, s1
    CHECK_EQ "auipc metadata is PCC's", s0, META_ROOT_Y
    LADDR   t3, 1b
    CHECK_RR "auipc address", s1, t3
2:  auipc   s2, 0x12345
    li      t3, 0x12345000
    sub     a3, s2, t3
    LADDR   t3, 2b
    CHECK_RR "auipc with an immediate", a3, t3
3:  auipc   s2, 0xfffff
    li      t3, -0x1000
    sub     a3, s2, t3
    LADDR   t3, 3b
    CHECK_RR "auipc with a negative immediate", a3, t3

    // JAL: the link is PCC at pc+4, sealed.
4:  jal     s2, 5f
5:  ytagr   s0, s2
    CHECK_EQ "jal link tag", s0, 1
    ytyper  s0, s2
    CHECK_EQ "jal link sealed", s0, 1
    yhir    s0, s2
    CHECK_EQ "jal link metadata", s0, META_ROOT_Y | META_CT
    LADDR   t3, 5b
    CHECK_RR "jal link address", s2, t3
    // rd = x0 writes nothing.
    jal     zero, 6f
6:
    // JALR through a sentry (offset 0) unseals it; the link is a sentry.
    LADDR   a3, 7f
    yseale  a3, a3
    li      a5, 0
    jalr    s2, 0(a3)
8:  li      a5, 1
7:  CHECK_EQ "jalr through a sentry", a5, 0
    ytyper  s0, s2
    CHECK_EQ "jalr link sealed", s0, 1
    LADDR   t3, 8b
    CHECK_RR "jalr link address", s2, t3
    auipc   a4, 0
    ytyper  s0, a4
    CHECK_EQ "PCC after a jump through a sentry is unsealed", s0, 0
    // JALR with an offset from an unsealed capability; bit 0 is cleared.
    LADDR   a3, 9f
    yaddi   a3, a3, -7
    li      a5, 0
    jalr    s2, 8(a3)
    li      a5, 1
9:  CHECK_EQ "jalr with offset 8 from target-7: bit 0 cleared", a5, 0
    // rd = rs1.
    LADDR   a3, 10f
    jalr    a3, 0(a3)
11: nop
10: ytyper  s0, a3
    CHECK_EQ "jalr rd=rs1: link sealed", s0, 1
    LADDR   t3, 11b
    CHECK_RR "jalr rd=rs1: link address", a3, t3

    // JALR installs the target's bounds and permissions in PCC.
    LADDR   a3, region
    ybndswi a3, a3, 32
    li      t2, PERM_ASR | PERM_W | PERM_G
    ypermc  a3, a3, t2
    jalr    s2, 0(a3)
    ytagr   s0, a4
    CHECK_EQ "in the region: auipc tag", s0, 1
    ylenr   s0, a4
    CHECK_EQ "in the region: PCC length", s0, 32
    ypermr  s0, a4
    CHECK_EQ "in the region: PCC permissions", s0, PERM_ROOT & ~(PERM_ASR | PERM_W | PERM_SL | PERM_G)
    ytyper  s0, a5
    CHECK_EQ "in the region: jal link sealed", s0, 1
    ylenr   s0, a5
    CHECK_EQ "in the region: jal link has the region's bounds", s0, 32
    auipc   a4, 0
    yhir    s0, a4
    CHECK_EQ "after returning: PCC is the root again", s0, META_ROOT_Y
    // A return through the JALR link (a sentry made from the root PCC).
    j       12f

    .balign 4
region:
    auipc   a4, 0
    jal     a5, 1f
1:  jr      s2                              // back through the link
    nop
    nop
    nop
    nop
    nop
12:
    // JALR whose target has no tag still links, then faults at the target.
    LADDR   a3, 13f
    yhir    t2, a3
    yhiw    a3, a3, t2
    li      s2, 0
    TRAP_ARM 13f
    jalr    s2, 0(a3)
14: nop
13: CHECK_TRAP "jalr to an untagged capability", CAUSE_CHERI_FETCH
    LADDR   t3, 14b
    CHECK_RR "the link was written before the fault", s2, t3
    TEST_END
