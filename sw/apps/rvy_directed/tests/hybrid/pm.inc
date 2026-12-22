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

// Shared code of the pointer-masking programs (Ssnpm in integer pointer
// mode; hybrid profile). M-mode makes data accesses at effective privilege U
// with mstatus.MPRV set and MPP = U, where senvcfg.PMM selects the masking.
//
// The reference model has no pointer masking in a build with CHERI, so every
// expected value here is written by hand from the two specifications: the
// address is transformed first (the Pointer Masking extension), and ddc is
// checked at the transformed address (riscv-cheri, integer pointer mode),
// which is also the trap value.
//
// Uses t2, besides what the macros of rvy_test.h clobber.

#define MSTATUS_MPRV (1 << 17)
#define MSTATUS_MXR (1 << 19)
#define ENVCFG_CBO 0xf0                     /* CBIE = 11, CBCFE, CBZE */
#define PMM_OFF 0
#define PMM_7 (2 << 32)
#define PMM_16 (3 << 32)
#define CAUSE_LOAD_PAGE 13
#define CAUSE_STORE_PAGE 15

.option arch, +zicbom, +zicboz

.macro SET_PMM value
    li      t2, ENVCFG_CBO | \value
    csrw    CSR_SENVCFG, t2
.endm

// PM_BEGIN ddcreg ... PM_END: the instructions between run with that ddc and
// effective data privilege U. A trap resumes at PM_END. t2 is not to be
// changed between them.
.macro PM_BEGIN ddcreg
    TRAP_ARM 921f
    csrw    CSR_DDC, \ddcreg
    li      t2, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t2
    li      t2, MSTATUS_MPRV
    csrs    CSR_MSTATUS, t2
.endm
.macro PM_END
921: csrc   CSR_MSTATUS, t2
    csrw    CSR_DDC, gp
.endm

// One instruction: it completes, or it traps with the cause, the trap value
// in t4 and mepc at the instruction.
.macro PM_OK name, ddcreg, insn:vararg
    PM_BEGIN \ddcreg
    \insn
    PM_END
    CHECK_NO_TRAP "\name"
.endm
.macro PM_FAULT name, ddcreg, cause, insn:vararg
    PM_BEGIN \ddcreg
922: \insn
    PM_END
    CHECK_TRAP "\name", \cause
    CHECK_TVAL_R "\name", t4
    LADDR   t5, 922b
    CHECK_RR "\name: mepc", s10, t5
.endm
// PM_FAULT with the trap value given as a constant. Changes t4.
.macro PM_FAULT_AT name, ddcreg, cause, tval, insn:vararg
    li      t4, \tval
    PM_FAULT "\name", \ddcreg, \cause, \insn
.endm
