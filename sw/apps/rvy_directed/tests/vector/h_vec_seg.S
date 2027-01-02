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
// authorised by ddc. Repeat in S with Y disabled and PCC.P clear.
//
// RULED (expected/ruled/h_vec_seg.txt): FROST checks a whole segment before
// accessing any field and leaves all of them alone. The checks marked
// [FIELDS] compare every byte against that rule, including the untouched
// fields of the refused segment and the tail behind it.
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
    .irp    i, 0, 1, 2
    EXP_COPY 4 * \i, s1, 8 * \i, 4
    EXP_COPY VLENB + 4 * \i, s1, 8 * \i + 4, 4
    .endr
    CHECK_GROUP "[FIELDS] vlseg2e32.v, segment 3 field 1 out: data", 2
    MKCAP   a7, VEC_DATA + 0x1000, 28
    addi    t4, s4, 28
    FILL    s4, VEC_OLD
    vsetivli zero, 4, e32, m1, tu, mu
    DFAULT "vsseg2e32.v, segment 3 field 1 out", a7, CAUSE_CHERI_STORE, 3, vsseg2e32.v v16, (s4)
    EXP_OLD
    .irp    i, 0, 1, 2
    EXP_COPY 8 * \i, s1, 0x40 + 4 * \i, 4
    EXP_COPY 8 * \i + 4, s1, 0x40 + VLENB + 4 * \i, 4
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

// Enter S with Y disabled and a capability-mode PCC. The wide base register
// would permit both segments. Only the first fits in ddc. Save the fault
// before the ecall back to M replaces the trap record.
.macro S_SEGMENT name, address, cause, insn:vararg
    vsetivli zero, 2, e32, m1, tu, mu
    CAPAT   a6, \address
    MKCAP   a7, \address, 8
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    LADDR   t2, 820f
    yaddrw  t2, gp, t2
    ymodew  t2, t2, zero
    CAP_ON
    csrw    CSR_MEPC, t2
    CAP_OFF
    csrw    CSR_DDC, a7
    mret
820: auipc  a5, 0
    TRAP_ARM 822f
821: \insn
822: mv     t3, s8
    mv      t4, s9
    mv      t5, s10
    csrr    t6, vstart
    csrw    vstart, zero
    TO_MMODE
    // AUIPC in S must return an integer. M resumes with the same PCC.P
    // and Y enabled, so its AUIPC must return a tagged capability.
    auipc   a4, 0
    ymodeswi
    csrw    CSR_DDC, gp
    ytagr   t2, a5
    CHECK_EQ "\name: S auipc tag", t2, 0
    ytagr   t2, a4
    CHECK_EQ "\name: M auipc tag", t2, 1
    CHECK_EQ "\name: cause", t3, \cause
    CHECK_EQ "\name: tval", t4, \address + 8
    LADDR   a3, 821b
    CHECK_RR "\name: mepc", t5, a3
    CHECK_EQ "\name: vstart", t6, 1
.endm


    // The first field of segment 1 faults. Both fields of segment 0 complete.
    li      t0, ENVCFG_Y
    csrc    CSR_MENVCFG, t0
    csrw    CSR_MEDELEG, zero
    VOLD
    S_SEGMENT "S Y=0 vlseg2e32.v", VEC_DATA, CAUSE_CHERI_LOAD, vlseg2e32.v v8, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0, 4
    EXP_COPY VLENB, s1, 4, 4
    CHECK_GROUP "S Y=0 vlseg2e32.v: data", 2

    FILL    s4, VEC_OLD
    S_SEGMENT "S Y=0 vsseg2e32.v", VEC_DATA + 0x1000, CAUSE_CHERI_STORE, vsseg2e32.v v16, (a6)
    EXP_OLD
    EXP_COPY 0, s1, 0x40, 4
    EXP_COPY 4, s1, 0x40 + VLENB, 4
    CHECK_MEM "S Y=0 vsseg2e32.v: memory", s4, 0x40
    VEC_END
