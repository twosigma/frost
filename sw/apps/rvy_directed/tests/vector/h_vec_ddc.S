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

// Vector accesses in integer pointer mode: ddc is the authority of every
// form, rs1 gives only the address, and x0 is a base like any other.
#include "rvy_test.h"
#include "vec.inc"

// One vector instruction with ddc = a capability; ddc is the root again
// before the checks.
.macro DFAULT name, ddcreg, cause, elem, insn:vararg
    TRAP_ARM 811f
    csrw    CSR_DDC, \ddcreg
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
.macro DOK name, ddcreg, insn:vararg
    TRAP_ARM 812f
    csrw    CSR_DDC, \ddcreg
    \insn
812: csrw   CSR_DDC, gp
    CHECK_NO_TRAP "\name"
.endm

    VEC_BEGIN "h_vec_ddc: integer-pointer-mode vector accesses under ddc"
    MKCAP   a6, VEC_DATA, 32
    MKCAP   a7, VEC_DATA, 24
    li      s4, VEC_DATA + 0x1000
    addi    t4, s1, 24

    // Four 64-bit elements at the area; ddc covers them, then only three.
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    DOK "vle64.v, exact bounds", a6, vle64.v v8, (s1)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "vle64.v, exact bounds: data", 1
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    DFAULT "vle64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vle64.v v8, (s1)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_GROUP "vle64.v, element 3 out: data", 1
    li      t3, 8
    vid.v   v24
    vsll.vi v24, v24, 3
    vmv.v.i v16, 0
    DFAULT "vlse64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vlse64.v v8, (s1), t3
    DFAULT "vluxei64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vluxei64.v v8, (s1), v24
    DFAULT "vl1re64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vl1re64.v v8, (s1)
    addi    t4, s1, 24
    DFAULT "vlseg2e64.v, segment 1 field 1 out", a7, CAUSE_CHERI_LOAD, 1, vlseg2e64.v v8, (s1)
    DOK "vle64ff.v, element 3 out", a7, vle64ff.v v8, (s1)
    csrr    a3, vl
    CHECK_EQ "vle64ff.v, element 3 out: vl", a3, 3
    li      t2, 25
    vsetvli zero, t2, e8, m1, tu, mu
    MKCAP   a5, VEC_DATA, 3
    ymv     t6, a5
    addi    t4, s1, 3
    DFAULT "vlm.v, byte 3 out", t6, CAUSE_CHERI_LOAD, 3, vlm.v v8, (s1)

    // Stores.
    MKCAP   a6, VEC_DATA + 0x1000, 32
    MKCAP   a7, VEC_DATA + 0x1000, 24
    addi    t4, s4, 24
    vsetivli zero, 4, e64, m1, tu, mu
    vle64.v v16, (s1)
    FILL    s4, VEC_OLD
    DFAULT "vse64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vse64.v v16, (s4)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_MEM "vse64.v, element 3 out: memory", s4, 0x40
    DFAULT "vsse64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vsse64.v v16, (s4), t3
    DFAULT "vsoxei64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vsoxei64.v v16, (s4), v24
    DFAULT "vs1r.v, byte 24 out", a7, CAUSE_CHERI_STORE, 24, vs1r.v v16, (s4)
    DOK "vse64.v, exact bounds", a6, vse64.v v16, (s4)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_MEM "vse64.v, exact bounds: memory", s4, 0x40

    // ddc itself.
    mv      t4, s4
    li      t2, PERM_R
    ypermc  t6, a6, t2
    DFAULT "vle64.v, ddc without R", t6, CAUSE_CHERI_LOAD, 0, vle64.v v8, (s4)
    DOK "vse64.v, ddc without R", t6, vse64.v v16, (s4)
    li      t2, PERM_W
    ypermc  t6, a6, t2
    DFAULT "vse64.v, ddc without W", t6, CAUSE_CHERI_STORE, 0, vse64.v v16, (s4)
    DFAULT "vle64.v, null ddc", zero, CAUSE_CHERI_LOAD, 0, vle64.v v8, (s4)
    yseale  t6, a6
    DFAULT "vse64.v, sealed ddc", t6, CAUSE_CHERI_STORE, 0, vse64.v v16, (s4)
    vsetivli zero, 0, e64, m1, tu, mu
    DOK "vle64.v, vl = 0, null ddc", zero, vle64.v v8, (s4)
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, 0x07
    vmv.s.x v0, t2
    vsetivli zero, 4, e64, m1, tu, mu
    DOK "vse64.v, element 3 out and masked off", a7, vse64.v v16, (s4), v0.t

    // rs1 holds a capability: its bounds and permissions do not matter, and
    // they do not help.
    MKCAP   t6, VEC_DATA, 8
    li      t2, PERM_R | PERM_W
    ypermc  t6, t6, t2
    VOK "vle64.v, rs1 a narrow capability without R", vle64.v v8, (t6)
    CAPAT   t6, VEC_DATA + 0x1000
    addi    t4, s4, 24
    DFAULT "vle64.v, rs1 the root, ddc narrow", a7, CAUSE_CHERI_LOAD, 3, vle64.v v8, (t6)
    ymv     t6, a6
    mv      t4, s4
    DFAULT "vse64.v, rs1 a capability, null ddc", zero, CAUSE_CHERI_STORE, 0, vse64.v v16, (t6)

    // x0 as the base: address 0, the start of this program.
    vsetivli zero, 2, e64, m1, tu, mu
    ld      s0, 0(zero)
    VOK "vle64.v from x0", vle64.v v8, (x0)
    vmv.x.s a3, v8
    CHECK_RR "vle64.v from x0: data", a3, s0
    vid.v   v24
    vsll.vi v24, v24, 3
    vmv.v.i v8, 0
    VOK "vluxei64.v from x0", vluxei64.v v8, (x0), v24
    vmv.x.s a3, v8
    CHECK_RR "vluxei64.v from x0: data", a3, s0
    vmv.v.i v8, 0
    VOK "vlse64.v from x0", vlse64.v v8, (x0), t3
    vmv.x.s a3, v8
    CHECK_RR "vlse64.v from x0: data", a3, s0
    // The indices are whole addresses then.
    vmv.v.x v24, s4
    ld      s0, 0(s4)
    VOK "vluxei64.v from x0, whole addresses", vluxei64.v v8, (x0), v24
    vmv.x.s a3, v8
    CHECK_RR "vluxei64.v from x0, whole addresses: data", a3, s0
    li      t4, 0
    DFAULT "vle64.v from x0, ddc without address 0", a6, CAUSE_CHERI_LOAD, 0, vle64.v v8, (x0)
    DFAULT "vse64.v to x0, ddc without address 0", a6, CAUSE_CHERI_STORE, 0, vse64.v v16, (x0)
    DFAULT "vs1r.v to x0, ddc without address 0", a6, CAUSE_CHERI_STORE, 0, vs1r.v v16, (x0)
    DFAULT "vlseg2e64.v from x0, ddc without address 0", a6, CAUSE_CHERI_LOAD, 0, vlseg2e64.v v8, (x0)
    DFAULT "vle64ff.v from x0, ddc without address 0", a6, CAUSE_CHERI_LOAD, 0, vle64ff.v v8, (x0)

    // A vector store in integer pointer mode clears the tag it writes over.
    sy      a6, 0(s4)
    sy      a6, 16(s4)
    vsetivli zero, 1, e8, m1, tu, mu
    vse8.v  v16, (s4)
    ly      a3, 0(s4)
    ly      a4, 16(s4)
    ytagr   s0, a3
    ytagr   t6, a4
    CHECK_EQ "vse8.v: tag", s0, 0
    CHECK_EQ "vse8.v: the next granule's tag", t6, 1

    // Restart after ddc is repaired.
    VOLD
    vsetivli zero, 4, e64, m1, tu, mu
    MKCAP   a7, VEC_DATA, 24
    addi    t4, s1, 24
    TRAP_ARM 1f
    csrw    CSR_DDC, a7
    vle64.v v8, (s1)
1:  csrw    CSR_DDC, gp
    CHECK_TRAP "vle64.v before the repair", CAUSE_CHERI_LOAD
    MKCAP   a6, VEC_DATA + 24, 8
    TRAP_ARM 1f
    csrw    CSR_DDC, a6
    vle64.v v8, (s1)
1:  csrw    CSR_DDC, gp
    CHECK_NO_TRAP "vle64.v restarted, ddc only element 3"
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "vle64.v restarted: data", 1

    // Low RAM.
    LABS    s4, ram_area
    PATTERN s4
    yaddrw  a7, gp, s4
    li      t0, 20
    ybndsw  a7, a7, t0
    addi    t4, s4, 20
    vsetivli zero, 8, e32, m1, tu, mu
    DFAULT "low RAM: vle32.v, element 5 out", a7, CAUSE_CHERI_LOAD, 5, vle32.v v8, (s4)
    DFAULT "low RAM: vse32.v, element 5 out", a7, CAUSE_CHERI_STORE, 5, vse32.v v8, (s4)
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
