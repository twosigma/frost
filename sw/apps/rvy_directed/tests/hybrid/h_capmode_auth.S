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

// In capability mode on the hybrid build the authority is rs1 and ddc plays
// no part; rs1 = x0 is reserved again; faults come from rs1.
#include "rvy_test.h"
    TEST_BEGIN "h_capmode_auth: capability mode ignores ddc"

    MKCAP   s1, DDR_SCRATCH, 0x100
    li      s2, DDR_SCRATCH
    li      t3, 0xabcd
    sd      t3, 0(s2)
    yaddi   s3, s1, 0x100

    // With a null ddc, capability-mode accesses through s1 work.
    lla     s7, 1f
    li      s8, -1
    csrw    CSR_DDC, zero
    CAP_ON
    ld      a3, 0(s1)
    sd      a3, 8(s1)
    sy      s1, 16(s1)
    ly      a4, 16(s1)
    lr.d    a5, (s1)
    sc.d    a6, a5, (s1)
1:  csrw    CSR_DDC, gp
    CAP_OFF
    CHECK_NO_TRAP "capability mode with a null ddc"
    CHECK_EQ "ld through cs1", a3, 0xabcd
    yeq     s0, a4, s1
    CHECK_EQ "sy and ly through cs1", s0, 1
    CHECK_EQ "sc.d through cs1", a6, 0
    // With the root in ddc, a capability-mode access outside rs1 faults.
    lla     s7, 2f
    li      s8, -1
    li      s9, -1
    CAP_ON
    ld      a3, 0x100(s1)
2:  CAP_OFF
    CHECK_TRAP "capability mode: outside cs1 although ddc is the root", CAUSE_CHERI_LOAD
    CHECK_TVAL_R "capability mode: outside cs1", s3
    // An integer in rs1 authorises nothing in capability mode.
    lla     s7, 3f
    li      s8, -1
    CAP_ON
    ld      a3, 0(s2)
3:  CAP_OFF
    CHECK_TRAP "capability mode: integer in rs1", CAUSE_CHERI_LOAD
    // The same instruction in integer pointer mode is fine.
    TRAP_ARM 4f
    ld      a3, 0(s2)
4:  CHECK_NO_TRAP "integer pointer mode: integer in rs1"
    // rs1 = x0: reserved in capability mode, legal in integer pointer mode.
    lla     s7, 5f
    li      s8, -1
    li      s9, -1
    CAP_ON
    INSN32(0x00003683)                      // ld a3, 0(zero)
5:  CAP_OFF
    CHECK_TRAP "capability mode: ld a3, 0(x0)", CAUSE_ILLEGAL
    CHECK_TVAL "capability mode: ld a3, 0(x0)", 0x00003683
    TRAP_ARM 6f
    INSN32(0x00003683)
6:  CHECK_NO_TRAP "integer pointer mode: ld a3, 0(x0)"
    lla     s7, 7f
    li      s8, -1
    CAP_ON
    INSN32(0x000016fb)                      // ly a3, 0(zero)
7:  CAP_OFF
    CHECK_TRAP "capability mode: ly a3, 0(x0)", CAUSE_ILLEGAL
    TRAP_ARM 8f
    INSN32(0x000016fb)
8:  CHECK_NO_TRAP "integer pointer mode: ly a3, 0(x0)"
    // The store filters come from rs1 in capability mode, from ddc in
    // integer pointer mode: the same SY of a local capability.
    li      t2, PERM_G
    ypermc  a5, s1, t2                      // local
    li      t2, PERM_SL
    ypermc  a6, s1, t2                      // authority without SL
    CAP_ON
    sy      a5, 32(a6)                      // rs1 lacks SL: tag cleared
    sy      a5, 48(s1)                      // rs1 has SL: kept
    CAP_OFF
    ly      a3, 32(s2)
    ytagr   s0, a3
    CHECK_EQ "capability mode: SL taken from cs1 (absent)", s0, 0
    ly      a3, 48(s2)
    ytagr   s0, a3
    CHECK_EQ "capability mode: SL taken from cs1 (present)", s0, 1
    sy      a5, 64(a6)                      // integer pointer mode: ddc (root) has SL
    ly      a3, 64(s2)
    ytagr   s0, a3
    CHECK_EQ "integer pointer mode: SL taken from ddc, not from rs1", s0, 1
    TEST_END
