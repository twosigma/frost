// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Two Sigma Open Source, LLC
// Supplement the pinned b15 RNE programs with directed fused operations.
#include "model_test.h"

.section .text.init
.globl rvtest_entry_point, rvtest_init
rvtest_entry_point:
rvtest_init:
    li t0, 0x6000
    csrs mstatus, t0
    la a0, begin_signature

.macro fused width, load, operands
    la t0, \operands
    li t1, 7
1:
    \load f1, 0(t0)
    \load f2, 8(t0)
    \load f3, 16(t0)
    li t2, 0
2:
    slli t3, t2, 5
    csrw fcsr, t3
    fmadd.\width f4, f1, f2, f3, dyn
    csrr t3, fcsr
    fsd f4, 0(a0)
    sd t3, 8(a0)
    addi a0, a0, 16
    addi t2, t2, 1
    li t3, 5
    bltu t2, t3, 2b
    addi t0, t0, 24
    addi t1, t1, -1
    bnez t1, 1b
.endm

    fused s, flw, singles
    fused d, fld, doubles
    RVMODEL_HALT

.data
.balign 8
// 1 + half an ulp, minimum subnormal / 2, overflow, infinity * zero,
// infinity, quiet NaN and negative zero. Each result includes frm and flags.
singles:
    .dword 0x3f800000, 0x3f800000, 0x33800000
    .dword 1, 0x3f000000, 0
    .dword 0x7f7fffff, 0x40000000, 0
    .dword 0x7f800000, 0, 0
    .dword 0xff800000, 0x3f800000, 0
    .dword 0x7fc01234, 0x3f800000, 0
    .dword 0x80000000, 0x3f800000, 0x80000000
doubles:
    .dword 0x3ff0000000000000, 0x3ff0000000000000, 0x3ca0000000000000
    .dword 1, 0x3fe0000000000000, 0
    .dword 0x7fefffffffffffff, 0x4000000000000000, 0
    .dword 0x7ff0000000000000, 0, 0
    .dword 0xfff0000000000000, 0x3ff0000000000000, 0
    .dword 0x7ff8000000001234, 0x3ff0000000000000, 0
    .dword 0x8000000000000000, 0x3ff0000000000000, 0x8000000000000000
RVMODEL_DATA_BEGIN
    .fill 70, 8, 0xdeadbeef
    .fill 70, 8, 0xdeadbeef
RVMODEL_DATA_END
