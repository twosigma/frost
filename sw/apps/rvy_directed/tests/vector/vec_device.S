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

// Vector accesses to device registers: the console's data and status
// registers. Each element is an access of its own, made only when the
// capability allows it. What a store writes to the data register is part of
// the console, so an element that is refused, or that follows a refused one,
// would show there.
#include "rvy_test.h"
#include "vec.inc"

// CHARS a, b, c, d: v16 = four characters.
.macro CHARS a, b, c, d
    vsetivli zero, 4, e8, m1, tu, mu
    li      t2, (\d << 24) | (\c << 16) | (\b << 8) | \a
    sw      t2, 0(s2)
    vle8.v  v16, (s2)
.endm

// WAIT_TX: the console takes more characters.
.macro WAIT_TX
1:  lbu     t2, UART_TX_STATUS(s4)
    andi    t2, t2, 1
    beqz    t2, 1b
.endm

    VEC_BEGIN "vec_device: vector accesses to device registers"
    CAPAT   s4, UART_BASE
    // Offsets 0, 0, 1, 0 for the indexed stores.
    vsetivli zero, 4, e8, m1, tu, mu
    li      t2, 0x00010000
    sw      t2, 0(s2)
    vle8.v  v24, (s2)

    // All four elements allowed: a line of the console.
    CHARS   'v', 'e', 'c', '\n'
    MKCAP   a7, UART_BASE, 1
    WAIT_TX
    VOK "vsse8.v, stride 0, to the data register", vsse8.v v16, (a7), zero

    // Element 2 refused: elements 0 and 1 are written, 2 and 3 are not.
    CHARS   '>', '\n', '!', '!'
    yaddi   t4, a7, 1
    WAIT_TX
    VFAULT "vsoxei8.v, element 2 out of bounds", CAUSE_CHERI_STORE, 2, vsoxei8.v v16, (a7), v24

    // Nothing is written without W, and without a tag.
    CHARS   '!', '!', '!', '!'
    li      t2, PERM_W
    ypermc  a6, a7, t2
    ymv     t4, a6
    WAIT_TX
    VFAULT "vsse8.v, no W", CAUSE_CHERI_STORE, 0, vsse8.v v16, (a6), zero
    mv      a6, a7
    ymv     t4, a6
    VFAULT "vse8.v, no tag", CAUSE_CHERI_STORE, 0, vse8.v v16, (a6)

    // Loads of the status register, whose bit 0 is one.
    MKCAP   a7, UART_BASE + UART_TX_STATUS, 1
    vsetivli zero, 1, e8, m1, tu, mu
    VOK "vle8.v of the status register", vle8.v v8, (a7)
    vmv.x.s a3, v8
    andi    a3, a3, 1
    CHECK_EQ "vle8.v of the status register: ready", a3, 1
    vsetivli zero, 2, e8, m1, tu, mu
    yaddi   t4, a7, 1
    VFAULT "vle8.v, element 1 out of bounds", CAUSE_CHERI_LOAD, 1, vle8.v v8, (a7)
    VOK "vle8ff.v, element 1 out of bounds", vle8ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "vle8ff.v, element 1 out of bounds: vl", a3, 1
    VEC_END
