// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Two Sigma Open Source, LLC
// Zfa + Zvfh on X3. The scalar assembler target remains Zfhmin.
#include "model_test.h"

.section .text.init
.option norvc
.globl rvtest_entry_point, rvtest_init
rvtest_entry_point:
rvtest_init:
    la s0, begin_signature
    la s1, traps
    la t0, trap
    csrw mtvec, t0
    li t0, 0x6000
    csrw mstatus, t0
    li t0, 0xb5
    csrw fcsr, t0
    li s2, 0x6600

// Begin Clean with VS Off. Each FLI.H must dirty FS, preserve VS and
// leave both the sticky flags and the reserved rounding mode untouched.
.macro sample index, state
    li t0, \state
    csrw mstatus, t0
    .word (0xf41005d3 | (\index << 15))
    csrr t0, mstatus
    and t0, t0, s2
    csrr t1, fcsr
    fsd f11, 0(s0)
    or t0, t0, t1
    sd t0, 8(s0)
    addi s0, s0, 16
.endm

    .set index, 0
    .rept 32
        sample index, 0x4000
        .set index, index+1
    .endr
    sample 16, 0x2200

    // VS Initial cannot substitute for FS. Also reject reserved funct3.
    li t0, 0x200
    csrw mstatus, t0
fs_off:
    .word 0xf41005d3
    li t0, 0x6200
    csrw mstatus, t0
reserved:
    .word 0xf41015d3
    fsd f11, 0(s0)
    csrr t0, fcsr
    sd t0, 8(s0)
    RVMODEL_HALT

.balign 4
trap:
    csrr t0, mcause
    csrr t1, mepc
    csrr t2, mtval
    sd t0, 0(s1)
    sd t1, 8(s1)
    sd t2, 16(s1)
    addi s1, s1, 24
    addi t1, t1, 4
    csrw mepc, t1
    mret

.data
RVMODEL_DATA_BEGIN
    .fill 68, 8, 0xdeadbeef
traps:
    .fill 6, 8, 0xdeadbeef
RVMODEL_DATA_END
