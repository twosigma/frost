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

// Random capability-width and integer accesses against an integer-only model
// (capsoak.c), in M-mode, on a DDR window whose lines keep leaving the caches.
// The check's value is 0, or names the first access whose result differs from
// the model's (capsoak.c, soak). Then loads of lines that have just left the
// caches dirty (capsoak.c, reread).
#include "rvy_test.h"

    TEST_BEGIN "capsoak: random accesses against a model"

    ymv     a0, gp
    li      a1, CAPSOAK_DDR
    jal     ra, soak
    CHECK_EQ "DDR window", a0, 0

    ymv     a0, gp
    li      a1, CAPSOAK_DDR
    jal     ra, reread
    CHECK_EQ "DDR: evicted lines read back at once", a0, 0
    TEST_END
