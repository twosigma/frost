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

// Tile loads and stores (Zvvm): cs1 authorises every element of a tile on its
// own, and vstart counts the elements in the order they are accessed. A tile
// that ends exactly at the bound, one element beyond it, a tile across a page
// boundary with and without translation, a restart at a nonzero vstart, the
// tags of the capabilities a tile store writes over, and x0, which is reserved
// as a base. The reference model has no tile instructions; tests/MANIFEST says
// what the expected consoles are.
#include "rvy_test.h"
#include "vec.inc"
#include "vec_tile.inc"
#define PTE_RW (0xc7 | 1 << 58)             /* V R W A D and Y, supervisor */
#define PTE_RWX (0xcf | 1 << 58)
#define PAGE (VEC_DATA + 0x1000)

// One tile instruction that is illegal, before any capability check.
.macro ILLEGAL name, insn:vararg
    TRAP_ARM 801f
800: \insn
801: CHECK_TRAP "\name", CAUSE_ILLEGAL
    LADDR   t5, 800b
    CHECK_RR "\name: mepc", s10, t5
    lwu     t5, 0(t5)
    CHECK_RR "\name: mtval", s9, t5
.endm

// Tiles of the pattern whose second line starts a page: two lines of four
// 32-bit elements, the second line 0x40 bytes on.
.macro PAGES where
    MKCAP   a7, PAGE - 0x40, 0x50
    li      t3, 16
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    VOK "\where: vmtl.v, line 1 on the next page, exact bounds", VMTL 8, a7, t3
    EXP_OLD
    LINE_EXP 0, s4, 0
    LINE_EXP 1, s4, 0x40
    CHECK_GROUP "\where: vmtl.v, line 1 on the next page, exact bounds: data", 4
    MKCAP   a7, PAGE - 0x40, 0x40
    yaddi   t4, a7, 0x40
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    VFAULT "\where: vmtl.v, line 1 on the next page and out", CAUSE_CHERI_LOAD, 4, VMTL 8, a7, t3
    EXP_OLD
    LINE_EXP 0, s4, 0
    CHECK_GROUP "\where: vmtl.v, line 1 on the next page and out: data", 4
    // The last element of the first line has two bytes on each page.
    MKCAP   a7, PAGE - 0xe, 0x10
    vsetivli zero, 4, e32, m4, tu, mu
    VOK "\where: vmtl.v, element 3 across the page, exact bounds", VMTL 8, a7, t3
    MKCAP   a7, PAGE - 0xe, 0xf
    yaddi   t4, a7, 12
    VFAULT "\where: vmtl.v, element 3 across the page, one byte out", CAUSE_CHERI_LOAD, 3, VMTL 8, a7, t3
.endm

    VEC_BEGIN "vec_tile: tile loads and stores"
    CAPAT   s4, PAGE - 0x40
    PATTERN s4
    PATTERN s1

    // Two lines of four 32-bit elements, 0x40 bytes apart: bytes 0 to 0x50.
    li      t3, 16
    MKCAP   a6, VEC_DATA, 0x50
    MKCAP   a7, VEC_DATA, 0x4c
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    VOK "vmtl.v, exact bounds", VMTL 8, a6, t3
    EXP_OLD
    LINE_EXP 0, s1, 0
    LINE_EXP 1, s1, 0x40
    CHECK_GROUP "vmtl.v, exact bounds: data", 4
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    yaddi   t4, a7, 0x4c
    VFAULT "vmtl.v, element 7 out", CAUSE_CHERI_LOAD, 7, VMTL 8, a7, t3
    EXP_OLD
    LINE_EXP 0, s1, 0
    ELEM_EXP 1, 0, s1, 0x40
    ELEM_EXP 1, 1, s1, 0x44
    ELEM_EXP 1, 2, s1, 0x48
    CHECK_GROUP "vmtl.v, element 7 out: data", 4
    // The gap between the lines is not checked, and nothing in it is read.
    yaddi   a7, a6, 0x40
    li      t0, 0x10
    ybndsw  a7, a7, t0
    yaddi   a7, a7, -0x40
    PMV     t4, a7
    VFAULT "vmtl.v, the first line out", CAUSE_CHERI_LOAD, 0, VMTL 8, a7, t3
    csrwi   vstart, 4
    VOK "vmtl.v, the first line out and ahead of vstart", VMTL 8, a7, t3

    // The same shape transposed: elements 0 to 3 go down the lines.
    MKCAP   a6, VEC_DATA, 0xc8
    MKCAP   a7, VEC_DATA, 0xc7
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    VOK "vmttl.v, exact bounds", VMTTL 8, a6, t3
    EXP_OLD
    ELEM_EXP 0, 0, s1, 0
    ELEM_EXP 0, 1, s1, 0x40
    ELEM_EXP 0, 2, s1, 0x80
    ELEM_EXP 0, 3, s1, 0xc0
    ELEM_EXP 1, 0, s1, 4
    ELEM_EXP 1, 1, s1, 0x44
    ELEM_EXP 1, 2, s1, 0x84
    ELEM_EXP 1, 3, s1, 0xc4
    CHECK_GROUP "vmttl.v, exact bounds: data", 4
    // Element 7 is the last byte out; element 3, before it, is not.
    yaddi   t4, a7, 0xc4
    VFAULT "vmttl.v, element 7 one byte out", CAUSE_CHERI_LOAD, 7, VMTTL 8, a7, t3
    MKCAP   a7, VEC_DATA, 0xc0
    yaddi   t4, a7, 0xc0
    VFAULT "vmttl.v, element 3 out", CAUSE_CHERI_LOAD, 3, VMTTL 8, a7, t3

    // A tile without gaps: one line of one 64-bit element after the other.
    MKCAP   a6, VEC_DATA + 8, 32
    MKCAP   a7, VEC_DATA + 8, 24
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vmtl.v, no gaps, exact bounds", VMTL 8, a6, zero
    EXP_OLD
    EXP_COPY 0, s1, 8, 32
    CHECK_GROUP "vmtl.v, no gaps, exact bounds: data", 1
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    yaddi   t4, a7, 24
    VFAULT "vmtl.v, no gaps, element 3 out", CAUSE_CHERI_LOAD, 3, VMTL 8, a7, zero
    EXP_OLD
    EXP_COPY 0, s1, 8, 24
    CHECK_GROUP "vmtl.v, no gaps, element 3 out: data", 1

    // Stores: the elements ahead of the refused one are written, no other.
    yaddi   a3, s1, 0x20
    vl4re8.v v16, (a3)
    CAPAT   s0, VEC_DATA + 0x2000
    FILL    s0, VEC_OLD
    MKCAP   a7, VEC_DATA + 0x2000, 0x46
    yaddi   t4, a7, 0x44
    vsetivli zero, 8, e32, m4, tu, mu
    VFAULT_KEEP "vmts.v, element 5 out", CAUSE_CHERI_STORE, 5, VMTS 16, a7, t3
    EXP_OLD
    LINE_MEM 0, 0
    ELEM_MEM 0x40, 1, 0
    CHECK_MEM "vmts.v, element 5 out: memory", s0, 0x80
    // It resumes at vstart under bounds that hold only what is left.
    MKCAP   a6, VEC_DATA + 0x2044, 12
    yaddi   a6, a6, -0x44
    vsetivli zero, 8, e32, m4, tu, mu
    csrwi   vstart, 5
    VOK "vmts.v, resumed at element 5", VMTS 16, a6, t3
    EXP_OLD
    LINE_MEM 0, 0
    LINE_MEM 0x40, 1
    CHECK_MEM "vmts.v, resumed at element 5: memory", s0, 0x80

    // A tile store clears the tag of each capability it writes a byte of,
    // and a refused element leaves its own alone. Four 64-bit elements, one
    // to a granule; the bounds end inside the third.
    PLANT   s0, gp
    CHECK_TAGS "capabilities stored", s0, 0xf
    li      t3, 2
    MKCAP   a7, VEC_DATA + 0x2000, 0x27
    yaddi   t4, a7, 0x20
    vsetivli zero, 4, e64, m1, tu, mu
    VFAULT "vmts.v over capabilities, element 2 out", CAUSE_CHERI_STORE, 2, VMTS 16, a7, t3
    CHECK_TAGS "vmts.v over capabilities, element 2 out: tags", s0, 0xc
    // Without gaps: the elements cover two granules.
    PLANT   s0, gp
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vmts.v over capabilities, no gaps", VMTS 16, s0, zero
    CHECK_TAGS "vmts.v over capabilities, no gaps: tags", s0, 0xc
    // Two capabilities that pass through the registers are data.
    yaddi   a6, s0, 0x20
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vmtl.v of two capabilities", VMTL 8, a6, zero
    PLANT   s0, gp
    vsetivli zero, 4, e64, m1, tu, mu
    VOK "vmts.v of two loaded capabilities", VMTS 8, s0, zero
    CHECK_TAGS "vmts.v of two loaded capabilities: tags", s0, 0xc
    ld      a3, 8(s0)
    ld      a4, 0x38(s0)
    CHECK_RR "vmts.v of two loaded capabilities: metadata", a3, a4

    // Refused authorities, and none asked for when no element is active.
    li      t3, 16
    MKCAP   a6, VEC_DATA, 0x100
    PMV     t4, a6
    vsetivli zero, 8, e32, m4, tu, mu
    yhir    t2, a6
    yhiw    a7, a6, t2
    VFAULT "vmtl.v, untagged", CAUSE_CHERI_LOAD, 0, VMTL 8, a7, t3
    VFAULT "vmts.v, untagged", CAUSE_CHERI_STORE, 0, VMTS 8, a7, t3
    li      t2, PERM_W
    ypermc  a7, a6, t2
    VFAULT "vmts.v without W", CAUSE_CHERI_STORE, 0, VMTS 8, a7, t3
    VOK "vmtl.v without W", VMTL 8, a7, t3
    li      t2, PERM_R
    ypermc  a7, a6, t2
    VFAULT "vmtl.v without R", CAUSE_CHERI_LOAD, 0, VMTL 8, a7, t3
    yseale  a7, a6
    VFAULT "vmts.v, sealed", CAUSE_CHERI_STORE, 0, VMTS 8, a7, t3
    yhir    t2, a6
    yhiw    a7, a6, t2
    vsetivli zero, 0, e32, m4, tu, mu
    VOK "vmtl.v, vl = 0, untagged", VMTL 8, a7, t3
    // The mask chooses what is checked: the second line is out and inactive.
    MKCAP   a7, VEC_DATA, 0x10
    vsetivli t2, 8, e8, m1, ta, ma
    li      t2, 0x0f
    vmv.s.x v0, t2
    vsetivli zero, 8, e32, m4, tu, mu
    VOK "vmtl.v, the second line out and masked off", VMTL_M 8, a7, t3
    // Base register x0 is reserved, whatever vl holds.
    ILLEGAL "vmtl.v from x0", VMTL 8, x0, zero
    ILLEGAL "vmts.v from x0", VMTS 8, x0, t3
    vsetivli zero, 0, e32, m4, tu, mu
    ILLEGAL "vmttl.v from x0, vl = 0", VMTTL 8, x0, zero

    PAGES   "M"
    PT_AT   a6
    li      t2, PTE_RWX
    sd      t2, 0(a6)
    li      t2, (0x40000000 >> 2) | PTE_RW
    sd      t2, 8(a6)
    li      t2, (0x80000000 >> 2) | PTE_RWX
    sd      t2, 16(a6)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    csrw    CSR_MEDELEG, zero
    ENTER_LOWER MSTATUS_MPP_S, s_code
s_code:
    PAGES   "S"
    // The same pages again, their translations known, under narrower bounds.
    MKCAP   a7, PAGE - 0x40, 0x4c
    yaddi   t4, a7, 0x4c
    vsetivli zero, 8, e32, m4, tu, mu
    VFAULT "S: vmtl.v, element 7 out on a page in use", CAUSE_CHERI_LOAD, 7, VMTL 8, a7, t3
    TO_MMODE
    csrw    CSR_SATP, zero
    VEC_END
