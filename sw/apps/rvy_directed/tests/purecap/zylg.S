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

// Zylg (capability levels) and the load filter: G, LG and SL on loads and
// stores, and W/LM removal on a load without LM.
#include "rvy_test.h"
    TEST_BEGIN "zylg: levels and the load filter"

    MKCAP   s1, DDR_SCRATCH, 0x100         // global object
    li      t2, PERM_G
    ypermc  s2, s1, t2                     // local object (G = 0)
    MKCAP   s3, DDR_SCRATCH2, 0x100        // authority, all permissions

    // Store-local.
    li      t2, PERM_SL
    ypermc  a6, s3, t2                     // authority without SL
    sy      s2, 0(s3)
    ly      a3, 0(s3)
    ytagr   s0, a3
    CHECK_EQ "local stored with SL: tag kept", s0, 1
    sy      s2, 16(a6)
    ly      a3, 16(s3)
    ytagr   s0, a3
    CHECK_EQ "local stored without SL: tag clear", s0, 0
    yhir    a4, a3
    yhir    a5, s2
    CHECK_RR "local stored without SL: bits kept", a4, a5
    sy      s1, 32(a6)
    ly      a3, 32(s3)
    ytagr   s0, a3
    CHECK_EQ "global stored without SL: tag kept", s0, 1
    // A sealed local capability is still stopped.
    yseale  a7, s2
    sy      a7, 48(a6)
    ly      a3, 48(s3)
    ytagr   s0, a3
    CHECK_EQ "sealed local stored without SL: tag clear", s0, 0

    // Load-global.
    li      t2, PERM_LG
    ypermc  a6, s3, t2                     // authority without LG
    sy      s1, 0(s3)
    ly      a3, 0(a6)
    ytagr   s0, a3
    CHECK_EQ "load without LG: tag kept", s0, 1
    ypermr  s0, a3
    CHECK_EQ "load without LG: G and LG cleared", s0, PERM_ROOT & ~(PERM_G | PERM_LG)
    ly      a3, 0(s3)
    ypermr  s0, a3
    CHECK_EQ "load with LG: unchanged", s0, PERM_ROOT
    yseale  a7, s1
    sy      a7, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "sealed load without LG: only G cleared", s0, PERM_ROOT & ~PERM_G
    ytagr   s0, a3
    CHECK_EQ "sealed load without LG: tag kept", s0, 1
    ytyper  s0, a3
    CHECK_EQ "sealed load without LG: still sealed", s0, 1
    yhir    t3, s1
    yhiw    a7, s1, t3
    sy      a7, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "untagged load without LG: unchanged", s0, PERM_ROOT

    // Load-mutable.
    li      t2, PERM_LM
    ypermc  a6, s3, t2                     // authority without LM
    sy      s1, 0(s3)
    ly      a3, 0(a6)
    ytagr   s0, a3
    CHECK_EQ "load without LM: tag kept", s0, 1
    ypermr  s0, a3
    CHECK_EQ "load without LM: W, LM and SL cleared", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL)
    yseale  a7, s1
    sy      a7, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "sealed load without LM: unchanged", s0, PERM_ROOT
    sy      a7, 0(s3)
    yhiw    a7, s1, t3
    sy      a7, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "untagged load without LM: unchanged", s0, PERM_ROOT
    // Both filters at once.
    li      t2, PERM_LM | PERM_LG
    ypermc  a6, s3, t2
    sy      s1, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "load without LM and LG", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL | PERM_G | PERM_LG)
    // The filtered result is a subset of the stored capability.
    yss     s0, s1, a3
    CHECK_EQ "filtered capability is a subset", s0, 1
    // A read-only source loaded without LM keeps what it had.
    li      t2, PERM_W
    ypermc  a7, s1, t2
    sy      a7, 0(s3)
    ly      a3, 0(a6)
    ypermr  s0, a3
    CHECK_EQ "read-only source without LM and LG", s0, PERM_ROOT & ~(PERM_W | PERM_LM | PERM_SL | PERM_G | PERM_LG)
    TEST_END
