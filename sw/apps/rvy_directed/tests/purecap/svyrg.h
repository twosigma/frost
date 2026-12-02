/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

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

// Shared set-up of the Svyrg programs (svyrg_*.S): an Sv39 table of 1 GiB
// leaves, and ACCESS macros that run one instruction in S-mode or U-mode
// through a test PTE and come back to M-mode with the outcome.
//
// The page table (at DDR_PT, in DDR):
//   slot 0  VA 0           -> PA 0           code, RAM (supervisor or user)
//   slot 1  VA 0x4000_0000 -> PA 0x4000_0000 console (not used below M)
//   slot 3  VA 0xc000_0000 -> PA 0x8000_0000 the test PTE: VA_T reaches
//                                            DDR_SCRATCH, so xtval (a VA)
//                                            differs from the PA
// All checks run in M-mode, which is not translated. Only the instruction
// under test runs in S or U; every trap goes to M (medeleg = 0 unless a
// program delegates).
//
// Registers: s1 = the page table; s0 = DDR_SCRATCH by its PA (M-mode set-up and
// read-back); s3 = VA_T; s2 = a tagged capability; s4 = s2 untagged.
// After ACCESS: a6 = cause (-1: no trap), a7 = xtval, a5 = mepc minus the
// address of the instruction under test (0 when it trapped there); a3 and
// a4 keep what the instruction wrote.
//
// riscv-cheri f24621e3 names (src/cheri/cheri-pte-ext.adoc:23-43,
// src/cheri/attributes.adoc:72-99): pte bits 55 YR, 56 YRG, 57 YW, 58 YD
// (58 is Y when YRGE = 0); mstatus/sstatus bits 59 YRGE, 60 SYRG, 61 UYRG.

#define PTE_V 0x01
#define PTE_R 0x02
#define PTE_W 0x04
#define PTE_X 0x08
#define PTE_U 0x10
#define PTE_A 0x40
#define PTE_D 0x80
#define YR (1 << 55)
#define YRG (1 << 56)
#define YW (1 << 57)
#define YD (1 << 58)
#define PTE_Y YD /* bit 58 with YRGE = 0 */
#define MS_YRGE (1 << 59)
#define MS_SYRG (1 << 60)
#define MS_UYRG (1 << 61)
#define MS_SUM (1 << 18)
#define MS_MXR (1 << 19)
#define MS_MPRV (1 << 17)
#define CAUSE_FETCH_PF 12
#define CAUSE_LOAD_PF 13
#define CAUSE_STORE_PF 15

#define DATA_PPN (0x80000 << 10) /* 1 GiB leaf at PA 0x8000_0000 */
#define RW_S (PTE_V | PTE_R | PTE_W | PTE_A | PTE_D)
#define RW_U (RW_S | PTE_U)
#define CODE_S (0xcf | PTE_Y) /* V R W X A D */
#define CODE_U (0xdf | PTE_Y) /* the same, user */
#define VA_T 0xc0100000
#define SLOT_T 3
#define SLOT_OFF 24 /* SLOT_T * 8 */

// SVYRG_SETUP: page table on, registers as above. M-mode.
.macro SVYRG_SETUP
    PT_AT   s1
    li      t2, CODE_S
    sd      t2, 0(s1)
    li      t2, (0x40000 << 10) | CODE_S
    sd      t2, 8(s1)
    li      t2, DATA_PPN | RW_S | PTE_Y
    sd      t2, SLOT_OFF(s1)
    srli    t2, s1, 12
    li      t3, 8 << 60
    or      t2, t2, t3
    csrw    CSR_SATP, t2
    sfence.vma zero, zero
    MKCAP   s2, DDR_SCRATCH, 0x100
    yhir    t2, s2
    yhiw    s4, s2, t2
    CAPAT   s3, VA_T
    CAPAT   s0, DDR_SCRATCH
    csrw    CSR_MEDELEG, zero
.endm

// SET_MS bits / CLR_MS bits: set or clear mstatus bits, then SFENCE.VMA
// (src/cheri/cheri-pte-ext.adoc:45 asks for it after a YRGE change).
.macro SET_MS bits
    li      t2, \bits
    csrs    CSR_MSTATUS, t2
    sfence.vma zero, zero
.endm
.macro CLR_MS bits
    li      t2, \bits
    csrc    CSR_MSTATUS, t2
    sfence.vma zero, zero
.endm

// ACCESS_IN mpp, code, pte, insn: code page = code, test PTE = pte, then run
// insn at privilege mpp and return to M-mode.
.macro ACCESS_IN mpp, code, pte, insn:vararg
    li      t2, \code
    sd      t2, 0(s1)
    li      t2, \pte
    sd      t2, SLOT_OFF(s1)
    sfence.vma zero, zero
    ENTER_LOWER \mpp, 9001f
9001:
    TRAP_ARM 9002f
9003: \insn
9002:
    mv      a6, s8
    mv      a7, s9
    LADDR   t3, 9003b
    sub     a5, s10, t3
    TO_MMODE
.endm
// The same with one more instruction, given as the name of an argument-less
// macro, run first in the lower mode (pre: e.g. LRY_S3).
.macro ACCESS_PRE_IN mpp, code, pte, pre, insn:vararg
    li      t2, \code
    sd      t2, 0(s1)
    li      t2, \pte
    sd      t2, SLOT_OFF(s1)
    sfence.vma zero, zero
    ENTER_LOWER \mpp, 9001f
9001:
    TRAP_ARM 9002f
    \pre
9003: \insn
9002:
    mv      a6, s8
    mv      a7, s9
    LADDR   t3, 9003b
    sub     a5, s10, t3
    TO_MMODE
.endm
.macro S_ACCESS_PRE pte, pre, insn:vararg
    ACCESS_PRE_IN MSTATUS_MPP_S, CODE_S, \pte, \pre, \insn
.endm
.macro LRY_S3
    lr.y    a4, (s3)
.endm
.macro S_ACCESS pte, insn:vararg
    ACCESS_IN MSTATUS_MPP_S, CODE_S, \pte, \insn
.endm
.macro U_ACCESS pte, insn:vararg
    ACCESS_IN 0, CODE_U, \pte, \insn
.endm

// The outcome of the last ACCESS.
.macro EXPECT_TRAP name, cause, tval
    CHECK_EQ "\name: cause", a6, \cause
    CHECK_EQ "\name: tval", a7, \tval
.endm
.macro EXPECT_TRAP_AT name, cause, tval
    EXPECT_TRAP "\name", \cause, \tval
    CHECK_EQ "\name: mepc", a5, 0
.endm
.macro EXPECT_OK name
    CHECK_EQ "\name: no trap", a6, -1
.endm

// Memory at DDR_SCRATCH + off, by its PA (M-mode).
.macro PUT_TAGGED off
    sy      s2, \off(s0)
.endm
.macro PUT_UNTAGGED off
    sy      s4, \off(s0)
.endm
// TAG_AT reg, off: reg = tag of the capability at DDR_SCRATCH + off.
.macro TAG_AT reg, off
    ly      \reg, \off(s0)
    ytagr   \reg, \reg
.endm
