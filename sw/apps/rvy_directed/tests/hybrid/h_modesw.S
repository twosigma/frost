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

// YMODESWY and YMODESWI: the pointer mode of PCC switches for the next
// instruction; switching to the current mode does nothing.
#include "rvy_test.h"
    TEST_BEGIN "h_modesw: YMODESWY, YMODESWI"

    auipc   a3, 0
    ymodeswi                                // already integer pointer mode: no effect
    auipc   a4, 0
    ymodeswy                                // to capability mode
    auipc   a5, 0                           // the very next instruction
    ymodeswy                                // already capability mode
    auipc   a6, 0
    ymodeswi                                // back
    auipc   a7, 0
    ytagr   s0, a3
    CHECK_EQ "before: integer pointer mode", s0, 0
    ytagr   s0, a4
    CHECK_EQ "ymodeswi in integer pointer mode: still integer", s0, 0
    ytagr   s0, a5
    CHECK_EQ "ymodeswy: the next instruction is in capability mode", s0, 1
    yhir    s0, a5
    CHECK_EQ "PCC after ymodeswy: root with P = 0", s0, META_ROOT_Y
    lla     t2, 1f
    ytagr   s0, a6
    CHECK_EQ "ymodeswy in capability mode: still capability", s0, 1
    ytagr   s0, a7
    CHECK_EQ "ymodeswi: the next instruction is in integer pointer mode", s0, 0
    yhir    s0, a7
    CHECK_EQ "integer AUIPC has no metadata", s0, 0
    sub     a3, a7, a5
    CHECK_EQ "addresses advance normally across the switches", a3, 16
1:
    // A switch changes nothing else: registers, ddc, the trap vector.
    csrr    a3, CSR_DDC
    yeq     s0, a3, gp
    CHECK_EQ "ddc unchanged by the switches", s0, 1
    // Many switches in a row.
    li      a4, 0
    li      t2, 8
2:  ymodeswy
    auipc   a3, 0
    ymodeswi
    ytagr   a3, a3
    add     a4, a4, a3
    addi    t2, t2, -1
    bnez    t2, 2b
    CHECK_EQ "eight round trips", a4, 8
    // The mode is part of PCC: a trap taken in capability mode saves P = 0
    // and the return restores capability mode.
    TRAP_ARM 3f
    ymodeswy
    INSN32(0)                               // illegal, in capability mode
3:  auipc   a5, 0
    ymodeswi
    CHECK_TRAP "trap from capability mode", CAUSE_ILLEGAL
    ytagr   s0, a5
    CHECK_EQ "the return resumed in capability mode", s0, 1
    // The encodings with other operand fields are not mode switches.
    TRAP_ARM 4f
    INSN32(0x5620007b)                      // funct5 00010
4:  CHECK_TRAP "mode-switch encoding with funct5 = 2", CAUSE_ILLEGAL
    CHECK_TVAL "mode-switch encoding with funct5 = 2", 0x5620007b
    TEST_END
