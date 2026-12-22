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

// Vector accesses under Sv39: for one element the capability check comes
// before translation, and elements are taken in order, so a page fault of an
// earlier element comes before a CHERI fault of a later one. A vector store
// stores no tag, so a page without the capability bit takes it.
#include "rvy_test.h"
#include "vec.inc"
#define PTE_RW (0xc7 | 1 << 58)             /* V R W A D and Y, supervisor */
#define PTE_RO (0xc3 | 1 << 58)
#define PTE_RW_NOY 0xc7
#define PTE_RWX (0xcf | 1 << 58)
#define VA 0xc0000000
#define LOW_RAM 0x30000                     /* between .bss and the stack */
#define P(n) ((n) * 0x1000)
#define CAUSE_LOAD_PAGE 13
#define CAUSE_STORE_PAGE 15

// PAGE index, pte: one entry of the last-level table at s1.
.macro PAGE index, pte
    li      t2, \pte
    sd      t2, 8 * \index(s1)
.endm

    VEC_BEGIN "vec_sv39: vector accesses under translation"

    // 1 GiB leaves for low memory, the console and DDR; 4 KiB pages from VA:
    // 0 and 1 the area's first two, 2 not mapped, 3 read-only, 4 without
    // the capability bit, 5 mapped to the area's third, 6 to low RAM and 7 to
    // DDR again.
    PT_AT   s1, DDR_PT + 0x2000
    PAGE    0, ((DDR_SCRATCH + P(0)) >> 2) | PTE_RW
    PAGE    1, ((DDR_SCRATCH + P(1)) >> 2) | PTE_RW
    PAGE    3, ((DDR_SCRATCH + P(3)) >> 2) | PTE_RO
    PAGE    4, ((DDR_SCRATCH + P(4)) >> 2) | PTE_RW_NOY
    PAGE    5, ((DDR_SCRATCH + P(2)) >> 2) | PTE_RW
    PAGE    6, (LOW_RAM >> 2) | PTE_RW
    PAGE    7, ((DDR_SCRATCH + P(5)) >> 2) | PTE_RW
    PT_AT   s1, DDR_PT + 0x1000
    PAGE    0, ((DDR_PT + 0x2000) >> 2) | 1
    PT_AT   s1
    PAGE    0, PTE_RWX
    PAGE    1, (0x40000000 >> 2) | PTE_RW
    PAGE    2, (0x80000000 >> 2) | PTE_RWX
    PAGE    3, ((DDR_PT + 0x1000) >> 2) | 1
    BASE    s1, VEC_DATA
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    // The pattern runs on through the end of page 1.
    CAPAT   s4, DDR_SCRATCH + P(2) - 0x100
    PATTERN s4
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    // Across two mapped pages.
    CAPAT   a3, VA + P(1) - 16
    li      t0, 32
    ybndsw  a6, a3, t0
    CAPAT   s4, DDR_SCRATCH + P(1) - 16
    PATTERN s4
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "S: vle64.v across two pages", vle64.v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "S: vle64.v across two pages: data", 1

    // The second page is not mapped: a page fault inside the bounds, a CHERI
    // fault when the bounds end at the page.
    MKCAP   a6, VA + P(2) - 16, 32
    MKCAP   a7, VA + P(2) - 16, 16
    yaddi   t4, a6, 16
    VFAULT "S: vle64.v, element 2 not mapped", CAUSE_LOAD_PAGE, 2, vle64.v v8, (a6)
    VFAULT "S: vse64.v, element 2 not mapped", CAUSE_STORE_PAGE, 2, vse64.v v8, (a6)
    VFAULT "S: vle64.v, element 2 not mapped and out", CAUSE_CHERI_LOAD, 2, vle64.v v8, (a7)
    VFAULT "S: vse64.v, element 2 not mapped and out", CAUSE_CHERI_STORE, 2, vse64.v v8, (a7)
    // Element 2 only not mapped, element 3 out as well: element 2 first.
    MKCAP   a7, VA + P(2) - 16, 24
    VFAULT "S: vle64.v, element 2 not mapped, 3 out", CAUSE_LOAD_PAGE, 2, vle64.v v8, (a7)
    // Element 0 not mapped, a later one out.
    MKCAP   a7, VA + P(2) + 0x20, 24
    PMV     t4, a7
    VFAULT "S: vle64.v, element 0 not mapped, 3 out", CAUSE_LOAD_PAGE, 0, vle64.v v8, (a7)
    li      t3, 0x1000
    VFAULT "S: vlse64.v, element 0 not mapped, 1 out", CAUSE_LOAD_PAGE, 0, vlse64.v v8, (a7), t3
    // Element 0 out and in the page that is not mapped.
    yaddi   a7, a7, -8
    PMV     t4, a7
    VFAULT "S: vle64.v, element 0 out and not mapped", CAUSE_CHERI_LOAD, 0, vle64.v v8, (a7)
    // Strided over pages 1, 2, 3: element 1 not mapped, or out.
    MKCAP   a6, VA + P(1), 0x2010
    CAPAT   t4, VA + P(2)
    vsetivli zero, 3, e64, m1, tu, mu
    VFAULT "S: vlse64.v, element 1 not mapped", CAUSE_LOAD_PAGE, 1, vlse64.v v8, (a6), t3
    li      t3, 0x400
    MKCAP   a7, VA + P(2) - 0x400, 0x407
    VFAULT "S: vlse64.v, element 1 not mapped and partly out", CAUSE_CHERI_LOAD, 1, vlse64.v v8, (a7), t3

    // A read-only page: W is checked before the page's permission.
    MKCAP   a6, VA + P(3), 32
    PMV     t4, a6
    VFAULT "S: vse64.v, read-only page", CAUSE_STORE_PAGE, 0, vse64.v v8, (a6)
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VFAULT "S: vse64.v, read-only page, no W", CAUSE_CHERI_STORE, 0, vse64.v v8, (a7)
    VOK "S: vle64.v, read-only page, no W", vle64.v v8, (a7)

    // Fault-only-first: both faults trim, element 0 traps with its own.
    vsetivli zero, 4, e64, m1, tu, mu
    MKCAP   a6, VA + P(2) - 16, 32
    VOK "S: vle64ff.v, element 2 not mapped", vle64ff.v v8, (a6)
    csrr    a3, vl
    CHECK_EQ "S: vle64ff.v, element 2 not mapped: vl", a3, 2
    MKCAP   a7, VA + P(2) - 16, 15
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "S: vle64ff.v, element 1 partly out", vle64ff.v v8, (a7)
    csrr    a3, vl
    CHECK_EQ "S: vle64ff.v, element 1 partly out: vl", a3, 1
    MKCAP   a7, VA + P(2), 7
    PMV     t4, a7
    vsetivli zero, 4, e64, m1, tu, mu
    VFAULT "S: vle64ff.v, element 0 out and not mapped", CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (a7)
    MKCAP   a7, VA + P(2), 8
    VFAULT "S: vle64ff.v, element 0 not mapped", CAUSE_LOAD_PAGE, 0, vle64ff.v v8, (a7)

    // A page without the capability bit: vector loads and stores need no
    // such bit, and the store clears the tag of the memory it writes.
    CAPAT   s4, DDR_SCRATCH + P(4)
    sy      s4, 0(s4)
    sy      s4, 16(s4)
    sy      s4, 32(s4)
    MKCAP   a6, VA + P(4), 48
    vsetivli zero, 2, e64, m1, tu, mu
    VOK "S: vle64.v, page without Y", vle64.v v8, (a6)
    yaddi   a7, a6, 16
    VOK "S: vse64.v, page without Y", vse64.v v8, (a7)
    li      a5, 0
    ly      a3, 0(s4)
    ytagr   a3, a3
    ly      a4, 32(s4)
    ytagr   a4, a4
    add     a5, a3, a4
    CHECK_EQ "S: vse64.v, page without Y: tags beside", a5, 2
    ly      a3, 16(s4)
    ytagr   a3, a3
    CHECK_EQ "S: vse64.v, page without Y: tag", a3, 0

    // Two addresses of one page: a store through one, LY through the other.
    CAPAT   a6, VA + P(5)
    CAPAT   s4, DDR_SCRATCH + P(2)
    sy      s4, 0(s4)
    vse64.v v8, (a6)
    ly      a3, 0(s4)
    ytagr   a3, a3
    CHECK_EQ "S: vse64.v at another address: tag", a3, 0

    // One access over cached DDR and low RAM, in both orders: 16 bytes in
    // each page, the bounds exact, then two elements short, then short in
    // the first page.
    vsetivli zero, 4, e64, m1, tu, mu
    .irp    page, 5, 6
    CAPAT   s4, VA + P(\page + 1) - 16
    PATTERN s1
    vle64.v v16, (s1)
    MKCAP   a6, VA + P(\page + 1) - 16, 32
    VOK "S: vse64.v from page \page to the next", vse64.v v16, (a6)
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "S: vle64.v from page \page to the next", vle64.v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "S: vle64.v from page \page to the next: data", 1
    MKCAP   a7, VA + P(\page + 1) - 16, 24
    yaddi   t4, a7, 24
    vmv.v.i v16, 0
    VFAULT "S: vse64.v from page \page, element 3 out", CAUSE_CHERI_STORE, 3, vse64.v v16, (a7)
    EXP_OLD
    EXP_COPY 24, s1, 24, 8
    sd      zero, 0(s3)
    sd      zero, 8(s3)
    sd      zero, 16(s3)
    CHECK_MEM "S: vse64.v from page \page, element 3 out: memory", s4, 32
    MKCAP   a7, VA + P(\page + 1) - 16, 8
    yaddi   t4, a7, 8
    VFAULT "S: vle64.v from page \page, element 1 out", CAUSE_CHERI_LOAD, 1, vle64.v v8, (a7)
    .endr

    // Addresses that are not valid for Sv39 (bit 38 is not repeated above):
    // with infinite bounds a page fault, out of bounds a CHERI fault.
    vsetivli zero, 4, e64, m1, tu, mu
    CAPAT   a6, 0x4000000000
    PMV     t4, a6
    VFAULT "S: vle64.v, invalid address, infinite bounds", CAUSE_LOAD_PAGE, 0, vle64.v v8, (a6)
    VFAULT "S: vse64.v, invalid address, infinite bounds", CAUSE_STORE_PAGE, 0, vse64.v v8, (a6)
    // A stride leaves a mapped page for an invalid address.
    li      t3, 1 << 45
    MKCAP   a7, VA, 0x1000
    li      t4, VA + (1 << 45)
    VFAULT "S: vlse64.v, element 1 at an invalid address, out", CAUSE_CHERI_LOAD, 1, vlse64.v v8, (a7), t3
    CAPAT   a6, VA
    VFAULT "S: vlse64.v, element 1 at an invalid address", CAUSE_LOAD_PAGE, 1, vlse64.v v8, (a6), t3
    TO_MMODE
    csrw    CSR_SATP, zero
    VEC_END
