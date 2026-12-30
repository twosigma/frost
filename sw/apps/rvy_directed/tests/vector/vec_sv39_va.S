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

// Vector accesses to addresses that are not valid for Sv39 (bits 63 to 39 do
// not repeat bit 38). With infinite bounds they are page faults, as without
// RVY. With finite bounds they are CHERI load and store faults even where the
// address is inside the bounds, because the bounds cannot be relied on.
#include "rvy_test.h"
#include "vec.inc"
#define PTE_RW (0xc7 | 1 << 58)             /* V R W A D and Y, supervisor */
#define PTE_RWX (0xcf | 1 << 58)
#define CAUSE_LOAD_PAGE 13

    VEC_BEGIN "vec_sv39_va: invalid Sv39 addresses inside finite bounds"

    // 1 GiB leaves for low memory, the console and DDR; nothing else is
    // mapped. The last valid address below the gap is 0x3fffffffff.
    PT_AT   s1
    li      t2, PTE_RWX
    sd      t2, 0(s1)
    li      t2, (0x40000000 >> 2) | PTE_RW
    sd      t2, 8(s1)
    li      t2, (0x80000000 >> 2) | PTE_RWX
    sd      t2, 16(s1)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    // The first address above the valid ones.
    vsetivli zero, 4, e64, m1, tu, mu
    MKCAP   a7, 0x4000000000, 0x1000
    PMV     t4, a7
    VFAULT "S: vle64.v, invalid address in bounds", CAUSE_CHERI_LOAD, 0, vle64.v v8, (a7)
    VFAULT "S: vse64.v, invalid address in bounds", CAUSE_CHERI_STORE, 0, vse64.v v8, (a7)
    CAPAT   a6, 0x4000000000
    PMV     t4, a6
    VFAULT "S: vle64.v, invalid address, infinite bounds", CAUSE_LOAD_PAGE, 0, vle64.v v8, (a6)
    // Elements 0 and 1 are the last valid addresses, elements 2 and 3 are not
    // valid; first with 0 and 1 masked off, then with all four active.
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, 0x0c
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    MKCAP   a7, 0x3ffffff000, 0x2000
    li      t2, 0x3ffffffff0
    yaddrw  a7, a7, t2
    yaddi   t4, a7, 16
    VFAULT "S: vle64.v, element 2 the first invalid address", CAUSE_CHERI_LOAD, 2, vle64.v v8, (a7), v0.t
    PMV     t4, a7
    VFAULT "S: vle64.v, element 0 not mapped, 2 invalid", CAUSE_LOAD_PAGE, 0, vle64.v v8, (a7)
    TO_MMODE
    csrw    CSR_SATP, zero
    VEC_END
