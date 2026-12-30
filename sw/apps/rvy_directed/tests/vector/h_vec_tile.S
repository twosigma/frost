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

// Tile loads and stores (Zvvm) in integer pointer mode: rs1 is an ordinary
// integer address and ddc authorises every element. A tile that ends exactly
// at ddc's bound, one element beyond it, a tile across a page boundary, a
// restart at a nonzero vstart, a base register that holds a capability, x0 as
// the base, and the tags of the capabilities a tile store writes over. The
// reference model has no tile instructions; tests/MANIFEST says what the
// expected console is.
#include "rvy_test.h"
#include "vec.inc"
#include "vec_tile.inc"

// One tile instruction with ddc = a capability and vstart = start; ddc is the
// root again before the checks. DFAULT leaves vstart at 0.
.macro DFAULT name, ddcreg, cause, elem, start, insn:vararg
    TRAP_ARM 811f
    csrw    CSR_DDC, \ddcreg
    csrwi   vstart, \start
810: \insn
811: csrw   CSR_DDC, gp
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 810b
    CHECK_RR "\name: mepc", s10, t5
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, \elem
    csrw    vstart, zero
.endm
.macro DOK name, ddcreg, start, insn:vararg
    TRAP_ARM 812f
    csrw    CSR_DDC, \ddcreg
    csrwi   vstart, \start
    \insn
812: csrw   CSR_DDC, gp
    CHECK_NO_TRAP "\name"
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, 0
.endm

    VEC_BEGIN "h_vec_tile: integer-pointer-mode tile accesses under ddc"
    // Two lines of four 32-bit elements, 0x40 bytes apart: bytes 0 to 0x50.
    li      t3, 16
    MKCAP   a6, VEC_DATA, 0x50
    MKCAP   a7, VEC_DATA, 0x4c
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    DOK "vmtl.v, exact bounds", a6, 0, VMTL 8, s1, t3
    EXP_OLD
    LINE_EXP 0, s1, 0
    LINE_EXP 1, s1, 0x40
    CHECK_GROUP "vmtl.v, exact bounds: data", 4
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    addi    t4, s1, 0x4c
    DFAULT "vmtl.v, element 7 out", a7, CAUSE_CHERI_LOAD, 7, 0, VMTL 8, s1, t3
    EXP_OLD
    LINE_EXP 0, s1, 0
    ELEM_EXP 1, 0, s1, 0x40
    ELEM_EXP 1, 1, s1, 0x44
    ELEM_EXP 1, 2, s1, 0x48
    CHECK_GROUP "vmtl.v, element 7 out: data", 4
    // Bounds of the second line: the first is refused unless vstart passes it.
    MKCAP   a7, VEC_DATA + 0x40, 0x10
    mv      t4, s1
    DFAULT "vmtl.v, the first line out", a7, CAUSE_CHERI_LOAD, 0, 0, VMTL 8, s1, t3
    DOK "vmtl.v, the first line out and ahead of vstart", a7, 4, VMTL 8, s1, t3
    // Without gaps.
    MKCAP   a6, VEC_DATA + 8, 32
    MKCAP   a7, VEC_DATA + 8, 31
    addi    s0, s1, 8
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    DOK "vmtl.v, no gaps, exact bounds", a6, 0, VMTL 8, s0, zero
    EXP_OLD
    EXP_COPY 0, s1, 8, 32
    CHECK_GROUP "vmtl.v, no gaps, exact bounds: data", 1
    addi    t4, s0, 24
    DFAULT "vmtl.v, no gaps, element 3 one byte out", a7, CAUSE_CHERI_LOAD, 3, 0, VMTL 8, s0, zero

    // The second line on the next page.
    li      s4, VEC_DATA + 0xfc0
    PATTERN s4
    PATTERN s1
    MKCAP   a6, VEC_DATA + 0xfc0, 0x50
    MKCAP   a7, VEC_DATA + 0xfc0, 0x40
    VOLD
    vsetivli zero, 8, e32, m4, tu, mu
    DOK "vmtl.v, line 1 on the next page, exact bounds", a6, 0, VMTL 8, s4, t3
    EXP_OLD
    LINE_EXP 0, s4, 0
    LINE_EXP 1, s4, 0x40
    CHECK_GROUP "vmtl.v, line 1 on the next page, exact bounds: data", 4
    addi    t4, s4, 0x40
    DFAULT "vmtl.v, line 1 on the next page and out", a7, CAUSE_CHERI_LOAD, 4, 0, VMTL 8, s4, t3

    // Stores, and the element they resume at.
    addi    a3, s1, 0x20
    vl4re8.v v16, (a3)
    li      s0, VEC_DATA + 0x2000
    FILL    s0, VEC_OLD
    MKCAP   a7, VEC_DATA + 0x2000, 0x46
    MKCAP   a6, VEC_DATA + 0x2044, 12
    addi    t4, s0, 0x44
    vsetivli zero, 8, e32, m4, tu, mu
    DFAULT "vmts.v, element 5 out", a7, CAUSE_CHERI_STORE, 5, 0, VMTS 16, s0, t3
    EXP_OLD
    LINE_MEM 0, 0
    ELEM_MEM 0x40, 1, 0
    CHECK_MEM "vmts.v, element 5 out: memory", s0, 0x80
    DFAULT "vmts.v, element 5 out, from element 5", a7, CAUSE_CHERI_STORE, 5, 5, VMTS 16, s0, t3
    DOK "vmts.v, resumed at element 5", a6, 5, VMTS 16, s0, t3
    EXP_OLD
    LINE_MEM 0, 0
    LINE_MEM 0x40, 1
    CHECK_MEM "vmts.v, resumed at element 5: memory", s0, 0x80

    // Four 64-bit elements, one to a granule; the bounds end in the third.
    PLANT   s0, gp
    CHECK_TAGS "capabilities stored", s0, 0xf
    li      t3, 2
    MKCAP   a7, VEC_DATA + 0x2000, 0x27
    addi    t4, s0, 0x20
    vsetivli zero, 4, e64, m1, tu, mu
    DFAULT "vmts.v over capabilities, element 2 out", a7, CAUSE_CHERI_STORE, 2, 0, VMTS 16, s0, t3
    CHECK_TAGS "vmts.v over capabilities, element 2 out: tags", s0, 0xc

    // rs1 holds a capability: its bounds and permissions do not matter, and
    // they do not help.
    li      t3, 16
    vsetivli zero, 8, e32, m4, tu, mu
    MKCAP   t6, VEC_DATA, 8
    li      t2, PERM_R | PERM_W
    ypermc  t6, t6, t2
    VOK "vmtl.v, rs1 a narrow capability without R", VMTL 8, t6, t3
    CAPAT   t6, VEC_DATA
    MKCAP   a7, VEC_DATA, 0x4c
    addi    t4, s1, 0x4c
    DFAULT "vmtl.v, rs1 the root, ddc narrow", a7, CAUSE_CHERI_LOAD, 7, 0, VMTL 8, t6, t3
    mv      t4, s1
    DFAULT "vmts.v, rs1 the root, null ddc", zero, CAUSE_CHERI_STORE, 0, 0, VMTS 8, t6, t3
    li      t2, PERM_W
    ypermc  a7, a7, t2
    DFAULT "vmts.v, ddc without W", a7, CAUSE_CHERI_STORE, 0, 0, VMTS 8, s1, t3

    // x0 as the base: address 0, the start of this program.
    vsetivli zero, 2, e64, m1, tu, mu
    ld      s0, 0(zero)
    VOK "vmtl.v from x0", VMTL 8, x0, zero
    vmv.x.s a3, v8
    CHECK_RR "vmtl.v from x0: data", a3, s0
    VEC_END
