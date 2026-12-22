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

// Segment loads and stores in integer pointer mode, where every field is
// authorised by ddc.
//
// RULED (expected/ruled/h_vec_seg.txt): the checks marked [FIELDS] state
// what the reference model does with the fields ahead of the failing one: it
// has loaded or stored them. FROST checks a whole segment before it accesses
// any field and leaves all of them alone.
#include "rvy_test.h"
#include "vec.inc"

.macro DFAULT name, ddcreg, cause, elem, insn:vararg
    TRAP_ARM 811f
    csrw    CSR_DDC, \ddcreg
    \insn
811: csrw   CSR_DDC, gp
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, \elem
    csrw    vstart, zero
.endm

    VEC_BEGIN "h_vec_seg: integer-pointer-mode segment accesses under ddc"
    li      s4, VEC_DATA + 0x1000
    addi    a3, s1, 0x40
    vl2re8.v v16, (a3)
    MKCAP   a7, VEC_DATA, 28
    addi    t4, s1, 28
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    DFAULT "vlseg2e32.v, segment 3 field 1 out", a7, CAUSE_CHERI_LOAD, 3, vlseg2e32.v v8, (s1)
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    EXP_COPY 4 * \i, s1, 8 * \i, 4
    .if     \i < 3
    EXP_COPY VLENB + 4 * \i, s1, 8 * \i + 4, 4
    .endif
    .endr
    CHECK_GROUP "[FIELDS] vlseg2e32.v, segment 3 field 1 out: data", 2
    MKCAP   a7, VEC_DATA + 0x1000, 28
    addi    t4, s4, 28
    FILL    s4, VEC_OLD
    vsetivli zero, 4, e32, m1, tu, mu
    DFAULT "vsseg2e32.v, segment 3 field 1 out", a7, CAUSE_CHERI_STORE, 3, vsseg2e32.v v16, (s4)
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    EXP_COPY 8 * \i, s1, 0x40 + 4 * \i, 4
    .if     \i < 3
    EXP_COPY 8 * \i + 4, s1, 0x40 + VLENB + 4 * \i, 4
    .endif
    .endr
    CHECK_MEM "[FIELDS] vsseg2e32.v, segment 3 field 1 out: memory", s4, 0x40
    // The base x0: segment 0 is the first bytes of memory, outside ddc.
    li      t4, 0
    DFAULT "vlseg2e32.v from x0", a7, CAUSE_CHERI_LOAD, 0, vlseg2e32.v v8, (x0)
    // Exact bounds.
    MKCAP   a7, VEC_DATA, 32
    VOLD
    vsetivli zero, 4, e32, m1, tu, mu
    TRAP_ARM 1f
    csrw    CSR_DDC, a7
    vlseg2e32.v v8, (s1)
1:  csrw    CSR_DDC, gp
    CHECK_NO_TRAP "vlseg2e32.v, exact bounds"
    EXP_OLD
    .irp    i, 0, 1, 2, 3
    EXP_COPY 4 * \i, s1, 8 * \i, 4
    EXP_COPY VLENB + 4 * \i, s1, 8 * \i + 4, 4
    .endr
    CHECK_GROUP "vlseg2e32.v, exact bounds: data", 2
    VEC_END
