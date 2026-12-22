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

// Vector accesses in integer pointer mode with pointer masking and a
// restricted ddc. Each element's address is transformed on its own and ddc
// is checked at the result. Without translation; h_vec_pm_end has the rest.
//
// RULED (expected/ruled/h_vec_pm.txt): expected by hand; the model has no
// pointer masking.
#include "rvy_test.h"
#define VEC_AREA 128                        /* no check here is of more */
#include "vec.inc"
#include "vec_pm.inc"

// Every form through a tagged pointer. `tag` is what the masked bits hold and
// `step` the lowest masked bit, so that a stride or an index changes them.
.macro FORMS pre, pmm, tag, step
    SET_PMM \pmm
    li      s0, \tag | VEC_DATA
    MKCAP   a6, VEC_DATA, 32
    MKCAP   a7, VEC_DATA, 24
    addi    t4, s1, 24
    VOLD
    E64x4
    PV_OK "\pre vle64.v, exact bounds", a6, vle64.v v8, (s0)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "\pre vle64.v, exact bounds: data", 1
    VOLD
    E64x4
    PV_FAULT "\pre vle64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vle64.v v8, (s0)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_GROUP "\pre vle64.v, element 3 out: data", 1
    E64x4
    PV_FAULT "\pre vl1re64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vl1re64.v v8, (s0)

    // A stride and indices that change the masked bits at every element.
    li      t3, \step | 8
    VOLD
    E64x4
    PV_OK "\pre vlse64.v, a tag per element", a6, vlse64.v v8, (s0), t3
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "\pre vlse64.v, a tag per element: data", 1
    E64x4
    PV_FAULT "\pre vlse64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vlse64.v v8, (s0), t3
    vid.v   v24
    vmul.vx v24, v24, t3
    VOLD
    E64x4
    PV_OK "\pre vluxei64.v, a tag per element", a6, vluxei64.v v8, (s0), v24
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_GROUP "\pre vluxei64.v, a tag per element: data", 1
    E64x4
    PV_FAULT "\pre vluxei64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vluxei64.v v8, (s0), v24
    vadd.vx v24, v24, s0
    PV_FAULT "\pre vluxei64.v from x0, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vluxei64.v v8, (x0), v24

    // Segments, fault-only-first, an element that is not active.
    VOLD
    E64x4
    PV_FAULT "\pre vlseg2e64.v, segment 1 field 1 out", a7, CAUSE_CHERI_LOAD, 1, vlseg2e64.v v8, (s0)
    vsetivli zero, 2, e64, m1, tu, mu
    PV_OK "\pre vlseg2e64.v, exact bounds", a6, vlseg2e64.v v8, (s0)
    vmv.x.s a3, v9
    ld      a4, 8(s1)
    CHECK_RR "\pre vlseg2e64.v, exact bounds: field 1", a3, a4
    E64x4
    PV_OK "\pre vle64ff.v, element 3 out", a7, vle64ff.v v8, (s0)
    csrr    a3, vl
    CHECK_EQ "\pre vle64ff.v, element 3 out: vl", a3, 3
    vsetivli zero, 8, e8, m1, ta, ma
    li      t2, 0x07
    vmv.s.x v0, t2
    E64x4
    PV_OK "\pre vle64.v, element 3 out and masked off", a7, vle64.v v8, (s0), v0.t

    // Stores, in a page of their own.
    li      s4, VEC_DATA + 0x1000
    li      s0, \tag | (VEC_DATA + 0x1000)
    MKCAP   a6, VEC_DATA + 0x1000, 32
    MKCAP   a7, VEC_DATA + 0x1000, 24
    addi    t4, s4, 24
    E64x4
    vle64.v v16, (s1)
    FILL    s4, VEC_OLD
    PV_FAULT "\pre vse64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vse64.v v16, (s0)
    EXP_OLD
    EXP_COPY 0, s1, 0, 24
    CHECK_MEM "\pre vse64.v, element 3 out: memory", s4, 0x40
    PV_FAULT "\pre vsse64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vsse64.v v16, (s0), t3
    PV_FAULT "\pre vsseg2e64.v, segment 1 field 1 out", a7, CAUSE_CHERI_STORE, 1, vsseg2e64.v v16, (s0)
    PV_OK "\pre vse64.v, exact bounds", a6, vse64.v v16, (s0)
    EXP_OLD
    EXP_COPY 0, s1, 0, 32
    CHECK_MEM "\pre vse64.v, exact bounds: memory", s4, 0x40

    // Low RAM, whose accesses go one element at a time.
    LABS    s4, ram_area
    PATTERN s4
    yaddrw  a7, gp, s4
    li      t0, 20
    ybndsw  a7, a7, t0
    addi    t4, s4, 20
    li      s0, \tag
    or      s0, s0, s4
    vsetivli zero, 8, e32, m1, tu, mu
    PV_FAULT "\pre low RAM: vle32.v, element 5 out", a7, CAUSE_CHERI_LOAD, 5, vle32.v v8, (s0)
    PV_FAULT "\pre low RAM: vse32.v, element 5 out", a7, CAUSE_CHERI_STORE, 5, vse32.v v8, (s0)

    // ddc around the pointer as it is; the same ddc without masking.
    li      t3, \tag | VEC_DATA
    yaddrw  t6, gp, t3
    li      t0, 32
    ybndsw  t6, t6, t0
    mv      t4, s1
    li      s0, \tag | VEC_DATA
    E64x4
    PV_FAULT "\pre vle64.v, ddc around the tagged address", t6, CAUSE_CHERI_LOAD, 0, vle64.v v8, (s0)
    SET_PMM PMM_OFF
    mv      t4, s0
    PV_FAULT "\pre vle64.v, masking off", t6, CAUSE_LOAD_ACCESS, 0, vle64.v v8, (s0)

    // Capability mode ignores PMM: cs1 is the authority, at its own address.
    SET_PMM \pmm
    yaddrw  a5, gp, t3
    PM_BEGIN gp
    vle64.v v8, (a5)
    CAP_ON
1:  vle64.v v8, (a5)
    PM_END
    CAP_OFF
    CHECK_TRAP "\pre capability mode, tagged", CAUSE_LOAD_ACCESS
    CHECK_TVAL_R "\pre capability mode, tagged", t4
    LADDR   t5, 1b
    CHECK_RR "\pre capability mode, tagged: mepc", s10, t5
    csrw    vstart, zero
.endm

    VEC_BEGIN "h_vec_pm: vector accesses through tagged pointers"
    FORMS "PMLEN 7:", PMM_7, 0x5400000000000000, 1 << 57
    FORMS "PMLEN 16:", PMM_16, 0xa5c3000000000000, 1 << 48
    csrw    CSR_SENVCFG, zero
    VEC_END

    .bss
    .balign 16
ram_area: .zero VEC_AREA
