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

// The system-register permission: without ASR in PCC, privileged CSRs and
// xRET are illegal instructions; unprivileged CSRs and reads of the
// thread-ID CSRs are not.
#include "rvy_test.h"

// A trap resumes at the instruction after the one under test: the handler
// returns to s7, a capability made here from the PCC of the block (so one
// without ASR in the blocks that have none).
.macro ILLEGAL_CASE name, bits, insn:vararg
    li      s8, -1
    li      s9, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    \insn
    CHECK_TRAP "\name", CAUSE_ILLEGAL
    CHECK_TVAL "\name", \bits
.endm
.macro LEGAL_CASE name, insn:vararg
    li      s8, -1
    auipc   s7, 0
    yaddi   s7, s7, 12
    \insn
    CHECK_NO_TRAP "\name"
.endm

    TEST_BEGIN "asr: CSRs and xRET without the system-register permission"

    // With ASR everything below is legal.
    li      t2, 0x123
    csrw    CSR_MSCRATCH, t2
    csrw    CSR_MTIDC, t2
    csrw    CSR_STIDC, t2
    csrw    CSR_UTIDC, t2
    LADDR   s4, with_asr_again              // ways back, made while PCC has ASR
    LADDR   s3, finish
    LADDR   s1, no_asr
    li      t2, PERM_ASR
    ypermc  s1, s1, t2
    jr      s1

no_asr:
    auipc   a3, 0
    ypermr  s0, a3
    CHECK_EQ "PCC has no ASR", s0, PERM_ROOT & ~PERM_ASR

    ILLEGAL_CASE "csrr mstatus", 0x300026f3, csrr a3, CSR_MSTATUS
    ILLEGAL_CASE "csrr mscratch", 0x340026f3, csrr a3, CSR_MSCRATCH
    ILLEGAL_CASE "csrw mscratch", 0x34069073, csrw CSR_MSCRATCH, a3
    ILLEGAL_CASE "csrr mtvec", 0x305026f3, csrr a3, CSR_MTVEC
    ILLEGAL_CASE "csrr mepc", 0x341026f3, csrr a3, CSR_MEPC
    ILLEGAL_CASE "csrr sstatus", 0x100026f3, csrr a3, CSR_SSTATUS
    ILLEGAL_CASE "csrr sepc", 0x141026f3, csrr a3, CSR_SEPC
    ILLEGAL_CASE "csrr mvendorid", 0xf11026f3, csrr a3, 0xf11
    ILLEGAL_CASE "csrr menvcfg", 0x30a026f3, csrr a3, CSR_MENVCFG
    ILLEGAL_CASE "csrrs mstatus, x0 (no write)", 0x30002073, csrrs zero, CSR_MSTATUS, zero
    ILLEGAL_CASE "mret", 0x30200073, mret
    ILLEGAL_CASE "sret", 0x10200073, sret
    // Thread-ID CSRs: reads need no ASR, writes do.
    LEGAL_CASE "csrr mtidc", csrr a3, CSR_MTIDC
    CHECK_EQ "mtidc value", a3, 0x123
    LEGAL_CASE "csrr stidc", csrr a3, CSR_STIDC
    LEGAL_CASE "csrr utidc", csrr a3, CSR_UTIDC
    ILLEGAL_CASE "csrw mtidc", 0x37f69073, csrw CSR_MTIDC, a3
    ILLEGAL_CASE "csrw stidc", 0x17f69073, csrw CSR_STIDC, a3
    ILLEGAL_CASE "csrw utidc", 0x07f69073, csrw CSR_UTIDC, a3
    LEGAL_CASE "csrrs utidc, x0 (no write)", csrrs a3, CSR_UTIDC, zero
    // Unprivileged counters need no ASR.
    LEGAL_CASE "csrr instret", csrr a3, 0xc02
    // Ordinary instructions are unaffected.
    LEGAL_CASE "an ordinary instruction", addi a3, a3, 1
    jr      s4

with_asr_again:
    auipc   a3, 0
    ypermr  s0, a3
    CHECK_EQ "PCC has ASR again", s0, PERM_ROOT
    csrr    a3, CSR_MSCRATCH
    CHECK_EQ "mscratch was not written", a3, 0x123
    csrr    a3, CSR_MTIDC
    CHECK_EQ "mtidc was not written", a3, 0x123
    csrr    a3, CSR_UTIDC
    CHECK_EQ "utidc was not written", a3, 0x123

    // S-mode without ASR: sret and sstatus are illegal there too. stidc is
    // open to S-mode (mstateen0.TIDC = 1).
    li      t2, STATEEN_TIDC
    csrs    CSR_MSTATEEN0, t2
    LADDR   s1, s_no_asr
    li      t2, PERM_ASR
    ypermc  s1, s1, t2
    li      t0, MSTATUS_MPP_M
    csrc    CSR_MSTATUS, t0
    li      t0, MSTATUS_MPP_S
    csrs    CSR_MSTATUS, t0
    csrw    CSR_MEPC, s1
    mret
s_no_asr:
    ILLEGAL_CASE "S: sret", 0x10200073, sret
    ILLEGAL_CASE "S: csrr sstatus", 0x100026f3, csrr a3, CSR_SSTATUS
    LEGAL_CASE "S: csrr stidc", csrr a3, CSR_STIDC
    ILLEGAL_CASE "S: csrw stidc", 0x17f69073, csrw CSR_STIDC, a3
    // Back to M-mode with ASR: the handler resumes an environment call from
    // S in M-mode at s7.
    ymv     s7, s3
    li      s8, -1
    ecall
finish:
    CHECK_EQ "back from S", s8, CAUSE_ECALL_S
    auipc   a3, 0
    ypermr  s0, a3
    CHECK_EQ "PCC has ASR at the end", s0, PERM_ROOT
    TEST_END
