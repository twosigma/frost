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

    .section .init, "ax"
    .option norelax
    .option norvc
    .globl _start
_start:
    la sp, stack_top
    la t0, .Ltrap
    csrw mtvec, t0
    li t0, 0x6600
    csrs mstatus, t0
    csrw fcsr, zero
    la s0, begin_signature
    csrr t0, vlenb
    sd t0, 0(s0)
    csrr t0, misa
    sd t0, 8(s0)
    addi s0, s0, 16

    .macro trial id, words, operand
    la t1, guards
    li t2, 0x8877665544332211
    li t3, 24
1:  sd t2, 0(t1)
    addi t1, t1, 8
    addi t2, t2, 1
    addi t3, t3, -1
    bnez t3, 1b
    mv a0, s0
    la a1, guards
    addi a1, a1, 64
    li a2, \operand
    .if \id == 10
    la a1, published
    mv a2, a1
    .endif
    call op_\id
    addi s0, s0, 8*\words
    la t1, guards
    li t2, 24
1:  ld t3, 0(t1)
    sd t3, 0(s0)
    addi s0, s0, 8
    addi t1, t1, 8
    addi t2, t2, -1
    bnez t2, 1b
    .endm
#include "selection.inc"
    la t0, tohost
    li t1, 1
    fence
    sd t1, 0(t0)
1:  j 1b

    .balign 4
.Ltrap:
    csrr t1, mcause
    slli t1, t1, 1
    ori t1, t1, 1
    la t0, tohost
    sd t1, 0(t0)
1:  j 1b
    .section .tohost,"aw"
    .balign 64
    .globl tohost,fromhost
tohost: .dword 0
    .balign 64
fromhost: .dword 0
    .section .signature,"aw"
    .balign 16
    .globl begin_signature,end_signature
begin_signature:
    .zero SIGNATURE_BYTES
    .balign 16
end_signature:
    .bss
    .balign 64
guards: .zero 192
published: .zero 8
