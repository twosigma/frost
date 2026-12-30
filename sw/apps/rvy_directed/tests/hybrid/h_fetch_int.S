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

// Instruction fetch is checked against PCC in integer pointer mode too: bounds,
// tag and permissions of PCC, cause 32 with mtval 0.
//
// The harness handler writes mepc in integer pointer mode, which changes the
// address only; that cannot leave a narrow PCC. This program installs a handler
// that switches to capability mode and writes a whole capability (s7) to mepc.
#include "rvy_test.h"

// Run the code at "label" with PCC narrowed to "len" bytes, permissions in
// "mask" removed, entered in integer pointer mode; resume at "resume" with the
// root.
.macro ENTER_NARROW label, len, mask, resume
    lla     t3, \resume
    yaddrw  s7, gp, t3
    lla     t3, \label
    yaddrw  a3, gp, t3
    ybndswi a3, a3, \len
    li      t2, \mask
    ypermc  a3, a3, t2
    li      s8, -1
    li      s9, -1
    CAP_ON
    jr      a3
    CAP_OFF
.endm

    TEST_BEGIN "h_fetch_int: PCC checks in integer pointer mode"
    lla     t2, handler
    csrw    CSR_MTVEC, t2

    li      a4, 0
    ENTER_NARROW region, 8, 0, back1
back1:
    CHECK_TRAP "fall off the end of PCC in integer pointer mode", CAUSE_CHERI_FETCH
    CHECK_TVAL "fall off the end of PCC in integer pointer mode", 0
    lla     t3, region
    addi    t3, t3, 8
    CHECK_RR "mepc is the first address outside", s10, t3
    CHECK_EQ "the instructions in bounds ran", a4, 0x11
    ytagr   s0, a5
    CHECK_EQ "the region ran in integer pointer mode", s0, 0
    ylenr   s0, a6
    CHECK_EQ "saved mepc has the narrow bounds", s0, 8
    ymoder  s0, a6
    CHECK_EQ "saved mepc has P = 1", s0, 1

    // An integer-pointer-mode JAL that leaves the bounds.
    ENTER_NARROW region2, 4, 0, back2
back2:
    CHECK_TRAP "integer-pointer-mode jal out of PCC bounds", CAUSE_CHERI_FETCH
    lla     t3, region
    CHECK_RR "jal out of bounds: mepc is the target", s10, t3
    // Without X.
    ENTER_NARROW region, 8, PERM_X, back3
back3:
    CHECK_TRAP "PCC without X", CAUSE_CHERI_FETCH
    CHECK_TVAL "PCC without X", 0
    lla     t3, region
    CHECK_RR "PCC without X: mepc is the target", s10, t3
    // An integer-pointer-mode JALR cannot change the bounds of PCC: from a
    // narrow PCC it faults at any target outside.
    ENTER_NARROW region3, 12, 0, back4
back4:
    CHECK_TRAP "integer-pointer-mode jalr out of PCC bounds", CAUSE_CHERI_FETCH
    lla     t3, region
    CHECK_RR "jalr out of bounds: mepc is the target", s10, t3
    j       done

    .balign 4
region:
    auipc   a5, 0                           // integer pointer mode: an integer
    li      a4, 0x11
    li      a4, 0x22                        // outside the bounds
    .balign 4
region2:
    j       region
    .balign 4
region3:
    lla     t3, region
    jr      t3

    // M handler: entered in integer pointer mode. Record, then return through
    // the whole capability in s7.
    .balign 4
handler:
    csrr    s8, CSR_MCAUSE
    csrr    s9, CSR_MTVAL
    csrr    s10, CSR_MEPC
    addi    s11, s11, 1
    CAP_ON
    csrr    a6, CSR_MEPC                    // the whole saved PCC
    csrw    CSR_MEPC, s7
    mret
    CAP_OFF
done:
    TEST_END
