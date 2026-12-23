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

// The accesses of capsoak.S made in S-mode under Sv39, the window mapped by
// 4 KiB pages. The tables are at DDR_PT: the root, one second-level table and
// a last-level table for the window; low RAM, the devices and DDR are mapped
// one to one by gigapages.
#include "rvy_test.h"

#define PTE_Y       (1 << 58)
#define PTE_RW      0xc7 /* D A W R V */
#define PTE_X       8
#define VA_DDR      0xc0000000
#define PTE_AT(pa)  ((pa) >> 2)

// PTE_SET table, offset, value. Clobbers t0.
.macro PTE_SET table, offset, value
    li      t0, \value
    sd      t0, \offset(\table)
.endm

// MAP_128 table, pa: 128 pages from pa. Clobbers t0, t1, t2, t3.
.macro MAP_128 table, pa
    ymv     t2, \table
    li      t0, PTE_AT(\pa) | PTE_Y | PTE_RW
    li      t1, 128
    li      t3, PTE_AT(0x1000)
9101: sd    t0, 0(t2)
    add     t0, t0, t3
    yaddi   t2, t2, 8
    addi    t1, t1, -1
    bnez    t1, 9101b
.endm

    TEST_BEGIN "capsoak_sv39: random accesses against a model, S-mode under Sv39"

    PT_AT   s0
    PTE_SET s0, 0, PTE_Y | PTE_RW | PTE_X
    PTE_SET s0, 8, PTE_AT(0x40000000) | PTE_RW
    PTE_SET s0, 16, PTE_AT(0x80000000) | PTE_Y | PTE_RW | PTE_X
    PTE_SET s0, 24, PTE_AT(DDR_PT + 0x1000) | 1
    PT_AT   s1, (DDR_PT + 0x1000)
    PTE_SET s1, 0, PTE_AT(DDR_PT + 0x2000) | 1
    PT_AT   s2, (DDR_PT + 0x2000)
    MAP_128 s2, CAPSOAK_DDR
    li      t0, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t0
    sfence.vma zero, zero

    ENTER_LOWER MSTATUS_MPP_S, 1f
1:  ymv     a0, gp
    li      a1, VA_DDR
    jal     ra, soak
    mv      s0, a0
    ymv     a0, gp
    li      a1, VA_DDR
    jal     ra, reread
    mv      s1, a0
    TO_MMODE
    CHECK_EQ "return from S-mode", s8, CAUSE_ECALL_S
    csrw    CSR_SATP, zero
    sfence.vma zero, zero
    CHECK_EQ "DDR window", s0, 0
    CHECK_EQ "DDR: evicted lines read back at once", s1, 0
    TEST_END
