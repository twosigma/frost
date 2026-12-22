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

// Base register x0 is reserved for every vector memory instruction in
// capability pointer mode: an illegal instruction, whatever vl holds, before
// any capability check. mtval holds the instruction.
#include "rvy_test.h"
#include "vec.inc"

.macro X0 insn:vararg
    TRAP_ARM 801f
800: \insn
801: CHECK_TRAP "\insn", CAUSE_ILLEGAL
    LADDR   t5, 800b
    CHECK_RR "\insn: mepc", s10, t5
    lwu     t5, 0(t5)
    CHECK_RR "\insn: mtval", s9, t5
.endm

    VEC_BEGIN "vec_x0: base register x0 is reserved"
    li      t3, 8
    vsetivli zero, 2, e64, m1, tu, mu
    vmv.v.i v16, 0
    X0 vle8.v v8, (x0)
    X0 vle64.v v8, (x0)
    X0 vse8.v v8, (x0)
    X0 vse64.v v8, (x0)
    X0 vle32.v v8, (x0), v0.t
    X0 vse16.v v8, (x0), v0.t
    X0 vle8ff.v v8, (x0)
    X0 vle64ff.v v8, (x0)
    X0 vlm.v v8, (x0)
    X0 vsm.v v8, (x0)
    X0 vl1re8.v v8, (x0)
    X0 vl8re64.v v8, (x0)
    X0 vs1r.v v8, (x0)
    X0 vs8r.v v8, (x0)
    X0 vlse64.v v8, (x0), t3
    X0 vsse64.v v8, (x0), t3
    X0 vluxei64.v v8, (x0), v16
    X0 vloxei64.v v8, (x0), v16
    X0 vsuxei64.v v8, (x0), v16
    X0 vsoxei64.v v8, (x0), v16
    X0 vlseg2e64.v v8, (x0)
    X0 vsseg2e64.v v8, (x0)
    X0 vlseg2e64ff.v v8, (x0)
    X0 vlsseg2e64.v v8, (x0), t3
    X0 vssseg2e64.v v8, (x0), t3
    X0 vluxseg2ei64.v v8, (x0), v16
    X0 vsoxseg2ei64.v v8, (x0), v16
    // No element active: still reserved. The indexed form with every address
    // in the index register is no exception.
    vsetivli zero, 0, e64, m1, tu, mu
    X0 vle32.v v8, (x0)
    X0 vsuxei32.v v8, (x0), v16
    // vstart and vl are kept.
    vsetivli zero, 2, e64, m1, tu, mu
    csrwi   vstart, 1
    X0 vse32.v v8, (x0)
    csrr    a3, vstart
    CHECK_EQ "vstart is kept", a3, 1
    csrr    a3, vl
    CHECK_EQ "vl is kept", a3, 2
    csrw    vstart, zero
    // x0 as the stride, the other operand of the encoding, is not reserved.
    VOK "vlse64.v v8, (s1), x0", vlse64.v v8, (s1), x0
    VEC_END
