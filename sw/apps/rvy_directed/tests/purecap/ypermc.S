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

// YPERMC: each permission cleared, the legalisation rules, sealed and
// malformed sources.
#include "rvy_test.h"

// Clear MASK from the root and expect the permission word WANT.
.macro PERMC_CASE name, MASK, WANT
    li      t2, \MASK
    ypermc  s2, gp, t2
    ypermr  s0, s2
    CHECK_EQ "\name", s0, \WANT
    ytagr   s0, s2
    CHECK_EQ "\name: tag kept", s0, 1
.endm

    TEST_BEGIN "ypermc: YPERMC and permission legalisation"

    PERMC_CASE "clear nothing", 0, PERM_ROOT
    PERMC_CASE "clear undefined bits only", 0xffffffffff00fc00, PERM_ROOT
    PERMC_CASE "clear LM", PERM_LM, PERM_ROOT & ~PERM_LM
    PERMC_CASE "clear LG", PERM_LG, PERM_ROOT & ~PERM_LG
    PERMC_CASE "clear SL", PERM_SL, PERM_ROOT & ~PERM_SL
    PERMC_CASE "clear G", PERM_G, PERM_ROOT & ~PERM_G
    PERMC_CASE "clear ASR", PERM_ASR, PERM_ROOT & ~PERM_ASR
    PERMC_CASE "clear SDP bit 0", 1 << 6, PERM_ROOT & ~(1 << 6)
    PERMC_CASE "clear SDP", PERM_SDP, PERM_ROOT & ~PERM_SDP
    // W gone: SL goes with it.
    PERMC_CASE "clear W", PERM_W, PERM_ROOT & ~(PERM_W | PERM_SL)
    // R gone: LM and LG go with it.
    PERMC_CASE "clear R", PERM_R, PERM_ROOT & ~(PERM_R | PERM_LM | PERM_LG)
    // X gone: ASR goes with it.
    PERMC_CASE "clear X", PERM_X, PERM_ROOT & ~(PERM_X | PERM_ASR)
    // C gone: LM, LG and SL go with it.
    PERMC_CASE "clear C", PERM_C, PERM_ROOT & ~(PERM_C | PERM_LM | PERM_LG | PERM_SL)
    // R and W gone: C goes, then LM, LG and SL.
    PERMC_CASE "clear R and W", PERM_R | PERM_W, PERM_ROOT & ~(PERM_R | PERM_W | PERM_C | PERM_LM | PERM_LG | PERM_SL)
    PERMC_CASE "clear everything", -1, PERM_NONE

    // The metadata encoding after a reduction (execute-only, global).
    li      t2, PERM_R | PERM_W | PERM_ASR | PERM_SDP
    ypermc  s2, gp, t2
    yhir    s0, s2
    CHECK_EQ "execute-only metadata", s0, 0x0001080000000000
    // Reductions accumulate and cannot be undone.
    li      t2, PERM_W
    ypermc  s2, gp, t2
    li      t2, PERM_LM
    ypermc  s2, s2, t2
    ypermr  s0, s2
    CHECK_EQ "two reductions", s0, PERM_ROOT & ~(PERM_W | PERM_SL | PERM_LM)
    ypermc  s3, s2, zero
    yeq     s0, s3, s2
    CHECK_EQ "mask 0 returns the same capability", s0, 1

    // Sealed source: the tag goes if a permission changes; the level alone
    // may be lowered.
    MKCAP   s1, DDR_SCRATCH, 0x100
    yseale  s4, s1
    li      t2, PERM_W
    ypermc  s2, s4, t2
    ytagr   s0, s2
    CHECK_EQ "sealed, W cleared: tag clear", s0, 0
    li      t2, 1 << 6
    ypermc  s2, s4, t2
    ytagr   s0, s2
    CHECK_EQ "sealed, SDP cleared: tag clear", s0, 0
    ypermc  s2, s4, zero
    ytagr   s0, s2
    CHECK_EQ "sealed, mask 0: tag kept", s0, 1
    li      t2, PERM_G
    ypermc  s2, s4, t2
    ytagr   s0, s2
    CHECK_EQ "sealed, G cleared: tag kept", s0, 1
    ypermr  s0, s2
    CHECK_EQ "sealed, G cleared: perms", s0, PERM_ROOT & ~PERM_G
    ytyper  s0, s2
    CHECK_EQ "sealed, G cleared: still sealed", s0, 1

    // Untagged source: the reduction still happens.
    yhir    t3, s1
    yhiw    s4, s1, t3
    li      t2, PERM_W
    ypermc  s2, s4, t2
    ytagr   s0, s2
    CHECK_EQ "untagged source: tag clear", s0, 0
    ypermr  s0, s2
    CHECK_EQ "untagged source: perms reduced", s0, PERM_ROOT & ~(PERM_W | PERM_SL)

    // Malformed source (a reserved bit set, G = 1 in the source): the result
    // has no tag, no permissions and G = 0, whatever the mask.
    li      t3, META_ROOT_Y | (1 << 28)
    yhiw    s4, zero, t3
    ypermc  s2, s4, zero
    ytagr   s0, s2
    CHECK_EQ "malformed source: tag clear", s0, 0
    ypermr  s0, s2
    CHECK_EQ "malformed source, mask 0: no perms, G 0", s0, PERM_NONE
    yhir    s0, s2
    li      t3, 1 << 43
    and     s0, s0, t3
    CHECK_EQ "malformed source, mask 0: G bit of the result is 0", s0, 0
    li      t2, PERM_W
    ypermc  s2, s4, t2
    ypermr  s0, s2
    CHECK_EQ "malformed source, W mask: no perms, G 0", s0, PERM_NONE
    // Malformed permissions in the source (ASR without X).
    li      t3, 0xf01ee80000000000
    yhiw    s4, zero, t3
    ypermc  s2, s4, zero
    ypermr  s0, s2
    CHECK_EQ "malformed permissions: no perms, G 0", s0, PERM_NONE
    yhir    s0, s2
    li      t3, 1 << 43
    and     s0, s0, t3
    CHECK_EQ "malformed permissions: G bit of the result is 0", s0, 0
    TEST_END
