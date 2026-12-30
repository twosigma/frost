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

// The RV64Y-reserved 16-bit encodings (C.ADDI rd, 0; C.SLLI rd, 0; C.SRLI 0;
// C.SRAI 0) are ordinary hints in integer pointer mode and illegal in
// capability mode.
#include "rvy_test.h"
#define C16(x) .2byte x, 0x0001

.macro HINT_CASE name, bits
    li      a3, 0x1234
    TRAP_ARM 801f
    C16(\bits)
801: CHECK_NO_TRAP "integer pointer mode: \name"
    lla     s7, 802f
    li      s8, -1
    li      s9, -1
    CAP_ON
    C16(\bits)
802: CAP_OFF
    CHECK_TRAP "capability mode: \name", CAUSE_ILLEGAL
    CHECK_TVAL "capability mode: \name", \bits
.endm

    TEST_BEGIN "h_rvc_hints: RV64Y-reserved 16-bit encodings by mode"
    HINT_CASE "c.addi a3, 0", 0x0681
    HINT_CASE "c.addi x31, 0", 0x0f81
    HINT_CASE "c.slli a3, 0", 0x0682
    HINT_CASE "c.srli a3, 0", 0x8281
    HINT_CASE "c.srai a3, 0", 0x8681
    CHECK_EQ "the hints changed nothing", a3, 0x1234
    // In integer pointer mode the encodings are the standard hints. C.ADDI a3,
    // 0 is executed as the integer add it encodes, which clears the tag of a
    // capability in a3 as any integer write does.
    CAPAT   a3, 0x100
    C16(0x0681)
    ytagr   s0, a3
    CHECK_EQ "integer pointer mode: tag of a3 after c.addi a3, 0", s0, 0
    // Legal in both modes: c.nop, c.addi with a non-zero immediate.
    li      a3, 5
    lla     s7, 1f
    li      s8, -1
    CAP_ON
    C16(0x0001)
    C16(0x0685)
1:  CAP_OFF
    CHECK_NO_TRAP "capability mode: c.nop and c.addi a3, 1"
    CHECK_EQ "c.addi a3, 1", a3, 6
    TEST_END
