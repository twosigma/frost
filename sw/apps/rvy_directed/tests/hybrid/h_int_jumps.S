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

// Integer-pointer-mode JAL, JALR and AUIPC: integer results (no tag, no
// metadata); an integer-pointer-mode JALR takes only the address of rs1 and
// leaves the metadata of PCC alone.
#include "rvy_test.h"
    TEST_BEGIN "h_int_jumps: integer-pointer-mode AUIPC JAL JALR"

1:  auipc   a3, 0
    ytagr   s0, a3
    CHECK_EQ "auipc: no tag", s0, 0
    yhir    s0, a3
    CHECK_EQ "auipc: no metadata", s0, 0
    lla     t3, 1b
    CHECK_RR "auipc: address", a3, t3
2:  auipc   a3, 0x12345
    li      t3, 0x12345000
    sub     a3, a3, t3
    lla     t3, 2b
    CHECK_RR "auipc with an immediate", a3, t3

    CAPAT   a4, 0                           // a tagged value in the link register first
3:  jal     a4, 4f
4:  ytagr   s0, a4
    CHECK_EQ "jal link: no tag", s0, 0
    yhir    s0, a4
    CHECK_EQ "jal link: no metadata", s0, 0
    lla     t3, 4b
    CHECK_RR "jal link: address", a4, t3

    lla     a3, 6f
    CAPAT   a4, 0
    jalr    a4, 0(a3)
5:  nop
6:  ytagr   s0, a4
    CHECK_EQ "jalr link: no tag", s0, 0
    yhir    s0, a4
    CHECK_EQ "jalr link: no metadata", s0, 0
    lla     t3, 5b
    CHECK_RR "jalr link: address", a4, t3

    // rs1 holds a narrow, non-executable, capability-mode capability whose
    // address is the target: only the address is used.
    lla     t3, 7f
    yaddrw  a3, gp, t3
    ybndswi a3, a3, 4
    li      t2, PERM_X | PERM_R
    ypermc  a3, a3, t2
    TRAP_ARM 7f
    jalr    a4, 0(a3)
    nop
7:  CHECK_NO_TRAP "jalr through a narrow non-executable capability"
    // rs1 sealed, rs1 untagged: the same.
    lla     t3, 8f
    yaddrw  a3, gp, t3
    yseale  a3, a3
    TRAP_ARM 8f
    jalr    a4, 0(a3)
    nop
8:  CHECK_NO_TRAP "jalr through a sealed capability"
    // PCC still has the root's metadata: read it in capability mode.
    CAP_ON
    auipc   a5, 0
    CAP_OFF
    yhir    s0, a5
    CHECK_EQ "PCC metadata unchanged by integer jumps", s0, META_ROOT_Y
    // JALR clears bit 0 of the target and takes an offset.
    lla     a3, 9f
    addi    a3, a3, -7
    li      a5, 0
    jalr    a4, 8(a3)
    li      a5, 1
9:  CHECK_EQ "jalr offset and bit 0", a5, 0
    // A call and return.
    li      a5, 0
    jal     ra, 10f
    j       11f
10: li      a5, 0x33
    ret
11: CHECK_EQ "call and return", a5, 0x33
    TEST_END
