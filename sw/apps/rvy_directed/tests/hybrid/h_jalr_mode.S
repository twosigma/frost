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

// A capability-mode JALR installs the target capability in PCC, pointer mode
// included: a target with P = 1 enters integer pointer mode. An
// integer-pointer-mode JALR never changes the mode. Links carry the mode of the
// caller.
#include "rvy_test.h"
    TEST_BEGIN "h_jalr_mode: mode change by capability-mode JALR"

    // From capability mode to a capability with P = 1.
    lla     t3, 1f
    yaddrw  a3, gp, t3                      // root, P = 1
    CAP_ON
    jalr    a4, 0(a3)
    CAP_OFF
1:  auipc   a5, 0
    ytagr   s0, a5
    CHECK_EQ "capability-mode jalr to P = 1: now integer pointer mode", s0, 0
    ytyper  s0, a4
    CHECK_EQ "the link is a sentry", s0, 1
    ymoder  s0, a4
    CHECK_EQ "the link carries the caller's mode (P = 0)", s0, 0
    // Returning through that link from integer pointer mode: an integer JALR
    // uses its address only and stays in integer pointer mode.
    lla     t3, 2f
    yaddrw  a3, gp, t3
    li      t2, 0
    ymodew  a3, a3, t2
    yseale  a3, a3                          // a capability-mode sentry
    li      a6, 0
    jalr    a4, 0(a3)                       // integer pointer mode
    li      a6, 1
2:  auipc   a5, 0
    ytagr   s0, a5
    CHECK_EQ "integer-pointer-mode jalr through a capability-mode sentry: still integer pointer mode", s0, 0
    CHECK_EQ "integer-pointer-mode jalr through a sentry jumped", a6, 0
    ytagr   s0, a4
    CHECK_EQ "integer-pointer-mode jalr link is an integer", s0, 0

    // From capability mode to a capability with P = 0: stays.
    lla     t3, 3f
    yaddrw  a3, gp, t3
    li      t2, 0
    ymodew  a3, a3, t2
    CAP_ON
    jalr    a4, 0(a3)
3:  auipc   a5, 0
    CAP_OFF
    ytagr   s0, a5
    CHECK_EQ "capability-mode jalr to P = 0: still capability mode", s0, 1
    // A sentry with P = 1 entered from capability mode: unsealed, integer
    // pointer mode.
    lla     t3, 4f
    yaddrw  a3, gp, t3
    yseale  a3, a3
    CAP_ON
    jalr    a4, 0(a3)
    CAP_OFF
4:  auipc   a5, 0
    ytagr   s0, a5
    CHECK_EQ "capability-mode jalr to a sentry with P = 1: integer pointer mode", s0, 0
    // A capability-mode call of an integer-pointer-mode function and its
    // return: the callee returns with an integer JALR, so the caller continues
    // in integer pointer mode at the return address and switches back itself.
    lla     t3, callee
    yaddrw  a3, gp, t3
    li      a6, 0
    CAP_ON
    jalr    ra, 0(a3)
    CAP_OFF                                 // executed in integer pointer mode: no effect
    auipc   a5, 0
    ytagr   s0, a5
    CHECK_EQ "after an integer-pointer-mode callee returned: integer pointer mode", s0, 0
    CHECK_EQ "the callee ran", a6, 0x44
    // The offset form: the mode comes from the capability as well.
    lla     t3, 5f
    addi    t3, t3, -16
    yaddrw  a3, gp, t3
    CAP_ON
    jalr    a4, 16(a3)
    CAP_OFF
5:  auipc   a5, 0
    ytagr   s0, a5
    CHECK_EQ "capability-mode jalr with an offset to P = 1: integer pointer mode", s0, 0
    // C.JALR does the same.
    lla     t3, 6f
    yaddrw  a3, gp, t3
    mv      a6, ra
    CAP_ON
    .2byte  0x9682, 0x0001                  // c.jalr a3
    CAP_OFF
6:  auipc   a5, 0
    mv      ra, a6
    ytagr   s0, a5
    CHECK_EQ "capability-mode c.jalr to P = 1: integer pointer mode", s0, 0
    j       done
callee:
    li      a6, 0x44
    ret
done:
    TEST_END
