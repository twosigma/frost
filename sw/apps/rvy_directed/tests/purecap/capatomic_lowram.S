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

// RULED: capability atomics outside cached DDR. FROST's approved ruling is
// that LR.Y, SC.Y and AMOSWAP.Y fault when the address is not in cached DDR;
// the reference model has one kind of memory and performs them. The checks
// here are the model's behaviour; expected/ruled/capatomic_lowram.txt states
// what FROST must do instead.
#include "rvy_test.h"
    TEST_BEGIN "capatomic_lowram: capability atomics in low RAM [RULED]"

    MKCAP   s1, DDR_SCRATCH, 0x100
    LABS    s3, ram_slot
    li      t0, 0x20
    ybndsw  s3, s3, t0
    sy      s1, 0(s3)

    TRAP_ARM 1f
    lr.y    a3, (s3)
1:  CHECK_NO_TRAP "lr.y in low RAM"
    TRAP_ARM 1f
    sc.y    a4, s1, (s3)
1:  CHECK_NO_TRAP "sc.y in low RAM"
    TRAP_ARM 1f
    amoswap.y a3, s1, (s3)
1:  CHECK_NO_TRAP "amoswap.y in low RAM"
    // Not ruled: plain LY and SY in low RAM, and integer atomics there.
    TRAP_ARM 1f
    ly      a3, 0(s3)
1:  CHECK_NO_TRAP "ly in low RAM"
    yeq     s0, a3, s1
    CHECK_EQ "ly in low RAM: value", s0, 1
    TRAP_ARM 1f
    lr.d    a3, (s3)
1:  CHECK_NO_TRAP "lr.d in low RAM"
    TEST_END

    .bss
    .balign 16
ram_slot: .zero 0x20
