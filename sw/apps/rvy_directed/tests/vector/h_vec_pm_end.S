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

// Vector accesses in integer pointer mode with pointer masking: spans,
// elements and segments at the end of the masked address space without
// translation, and tagged pointers into the upper half under Sv39.
//
// RULED (expected/ruled/h_vec_pm_end.txt): expected by hand; the model has no
// pointer masking.
#include "rvy_test.h"
#define VEC_AREA 128                        /* no check here is of more */
#include "vec.inc"
#include "vec_pm.inc"

#define UP_DATA 0xffffffffc0100000          /* VEC_DATA through the upper half */
#define PTE_LEAF_U (0xd7 | 1 << 58)         /* V R W U A D and Y */

// The end of the masked address space (`top` bytes) without translation. The
// byte after its last is byte 0, the start of this program.
.macro WRAP pre, pmm, top
    SET_PMM \pmm
    MKCAP   a5, 0, \top                     // the masked space, whole
    MKCAP   a4, \top - 0x1000, 0x1000       // its last page
    MKCAP   t6, 0, 0x1000                   // its first page
    MKCAP   a6, \top - 0x1000, 0x2000       // past its end
    li      s0, \top - 16
    E64x4
    // Elements 0 and 1 are the last of the space, 2 and 3 the first.
    PV_FAULT_AT "\pre vle64.v, whole space", a5, CAUSE_LOAD_ACCESS, 0, \top - 16, vle64.v v8, (s0)
    PV_FAULT_AT "\pre vle64.v, first page", t6, CAUSE_CHERI_LOAD, 0, \top - 16, vle64.v v8, (s0)
    PV_FAULT_AT "\pre vse64.v, whole space", a5, CAUSE_STORE_ACCESS, 0, \top - 16, vse64.v v8, (s0)
    // From element 2, the span is bytes 0 to 15.
    vmv.v.i v8, 0
    csrwi   vstart, 2
    PV_OK "\pre vle64.v from element 2, first page", t6, vle64.v v8, (s0)
    vslidedown.vi v9, v8, 2
    vmv.x.s a3, v9
    ld      a4, 0(zero)
    CHECK_RR "\pre vle64.v from element 2: data", a3, a4
    MKCAP   a4, \top - 0x1000, 0x1000
    csrwi   vstart, 2
    PV_FAULT_AT "\pre vle64.v from element 2, last page", a4, CAUSE_CHERI_LOAD, 2, 0, vle64.v v8, (s0)

    // A segment across the end: field 0 at the last doubleword, field 1 at
    // byte 0. The first field that ddc refuses gives the trap value; when it
    // refuses none, there is still no memory at field 0.
    li      s0, \top - 8
    PV_FAULT_AT "\pre vlseg2e64.v, field 1 out", a4, CAUSE_CHERI_LOAD, 0, 0, vlseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vlseg2e64.v, field 1 out, ddc past the end", a6, CAUSE_CHERI_LOAD, 0, 0, vlseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vsseg2e64.v, field 1 out, ddc past the end", a6, CAUSE_CHERI_STORE, 0, 0, vsseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vlseg2e64.v, field 0 out", t6, CAUSE_CHERI_LOAD, 0, \top - 8, vlseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vlseg2e64.v, no field out", a5, CAUSE_LOAD_ACCESS, 0, \top - 8, vlseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vsseg2e64.v, no field out", a5, CAUSE_STORE_ACCESS, 0, \top - 8, vsseg2e64.v v8, (s0)
    PV_FAULT_AT "\pre vlseg2e64.v, infinite ddc", gp, CAUSE_LOAD_ACCESS, 0, \top - 8, vlseg2e64.v v8, (s0)
    li      s0, \top - 16
    PV_FAULT_AT "\pre vlseg4e64.v, field 2 out", a4, CAUSE_CHERI_LOAD, 0, 0, vlseg4e64.v v8, (s0)
    // An element across the end.
    li      s0, \top - 4
    PV_FAULT_AT "\pre vle64.v, element across the end", a5, CAUSE_CHERI_LOAD, 0, \top - 4, vle64.v v8, (s0)
    PV_FAULT_AT "\pre vlse64.v, element across the end, ddc past it", a6, CAUSE_CHERI_LOAD, 0, \top - 4, vlse64.v v8, (s0), zero
.endm

// Under Sv39 through the upper half, the masked bits anything but ones.
.macro SV39 pre, pmm, tag, keep
    SET_PMM \pmm
    MKCAP   t6, UP_DATA + 0xff0, 32
    MKCAP   a7, UP_DATA + 0xff0, 24
    li      s0, \tag | ((UP_DATA + 0xff0) & \keep)
    li      s4, VEC_DATA + 0xff0
    PATTERN s4
    VOLD
    E64x4
    PV_OK "\pre vle64.v, two pages", t6, vle64.v v8, (s0)
    EXP_OLD
    EXP_COPY 0, s4, 0, 32
    CHECK_GROUP "\pre vle64.v, two pages: data", 1
    E64x4
    li      t4, UP_DATA + 0xff0 + 24
    PV_FAULT "\pre vle64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vle64.v v8, (s0)
    PV_FAULT "\pre vse64.v, element 3 out", a7, CAUSE_CHERI_STORE, 3, vse64.v v8, (s0)
    PV_FAULT "\pre vlseg4e64.v, field 3 out", a7, CAUSE_CHERI_LOAD, 0, vlseg4e64.v v8, (s0)
    li      t3, 8
    PV_FAULT "\pre vlse64.v, element 3 out", a7, CAUSE_CHERI_LOAD, 3, vlse64.v v8, (s0), t3
    li      t4, UP_DATA + 0xff0
    PV_FAULT "\pre vle64.v, ddc around the low half", a6, CAUSE_CHERI_LOAD, 0, vle64.v v8, (s0)
    // Across the end of the address space, to addresses that are not mapped.
    vsetivli zero, 2, e64, m1, tu, mu
    li      s0, \tag | (-8 & \keep)
    csrwi   vstart, 1
    PV_FAULT_AT "\pre vle64.v, element 1 at address 0", gp, CAUSE_LOAD_PAGE, 1, 0, vle64.v v8, (s0)
    li      t4, -8
    MKCAP   a5, 0, 0x1000
    PV_FAULT "\pre vlseg2e64.v across the end, field 0 out", a5, CAUSE_CHERI_LOAD, 0, vlseg2e64.v v8, (s0)
    MKCAP   a5, -0x1000, 0x1000
    PV_FAULT_AT "\pre vlseg2e64.v across the end, field 1 out", a5, CAUSE_CHERI_LOAD, 0, 0, vlseg2e64.v v8, (s0)
.endm

    VEC_BEGIN "h_vec_pm_end: vector accesses at the end of the masked space"
    WRAP "Bare, 2^57:", PMM_7, 1 << 57
    WRAP "Bare, 2^48:", PMM_16, 1 << 48

    // One 1 GiB leaf of DDR in each half; nothing else is mapped.
    PT_AT   s4
    li      t2, (0x80000000 >> 2) | PTE_LEAF_U
    sd      t2, 16(s4)
    li      t3, 511 * 8
    add     t3, s4, t3
    sd      t2, 0(t3)
    li      t2, (8 << 60) | (DDR_PT >> 12)
    csrw    CSR_SATP, t2
    sfence.vma
    MKCAP   a6, VEC_DATA + 0xff0, 32
    SV39 "Sv39, PMLEN 7:", PMM_7, 0x5400000000000000, 0x01ffffffffffffff
    SV39 "Sv39, PMLEN 16:", PMM_16, 0x25c3000000000000, 0x0000ffffffffffff
    csrw    CSR_SATP, zero
    sfence.vma
    csrw    CSR_SENVCFG, zero
    VEC_END
