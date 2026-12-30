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

// Shared code of the vector pointer-masking programs: PM_OK and PM_FAULT of
// pm.inc with vstart checked as well.
#include "../hybrid/pm.inc"

.macro PV_OK name, ddcreg, insn:vararg
    PM_OK "\name", \ddcreg, \insn
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, 0
.endm
.macro PV_FAULT name, ddcreg, cause, elem, insn:vararg
    PM_FAULT "\name", \ddcreg, \cause, \insn
    csrr    a3, vstart
    CHECK_EQ "\name: vstart", a3, \elem
    csrw    vstart, zero
.endm
.macro PV_FAULT_AT name, ddcreg, cause, elem, tval, insn:vararg
    li      t4, \tval
    PV_FAULT "\name", \ddcreg, \cause, \elem, \insn
.endm
.macro E64x4
    vsetivli zero, 4, e64, m1, tu, mu
.endm
