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

/* Matched-timing twin chains. A window is straight-line supervisor code with no memory access, no
 * branch and no privilege change: a marker that precedes the chain (cycle zero), the producer, its
 * dependent consumer, a trailing independent marker, and the ECALL that returns to machine mode.
 * Every window of a chain enters the same aligned body through the same entry sequence in the
 * launcher; only the operand block differs from one window to the next. Operands are loaded and
 * read back before MRET, so a window never waits for a load or for a vector register write. */
    .text
    .option push
    .option norelax
    .option norvc
    .option arch, +v

/* q7a_launch(a0 = body, a1 = operand block, a2 = 1 when the chain is a vector chain).
 * Block words: 0..2 the scalar operands a3 to a5, 3 and 4 the application vector length and vtype
 * of a vector window, 8..11 the four doubleword lanes of v0, 12..15 those of v1. Every trap,
 * including the ECALL that ends the window, reaches q7_mvec, which saves a1 to a6 and the trap CSRs
 * and returns to the C caller. */
    .balign 64
    .globl q7a_launch
q7a_launch:
    addi sp, sp, -128
    sd ra, 0(sp)
    sd gp, 8(sp)
    sd tp, 16(sp)
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11
    sd s\n, 24+8*\n(sp)
    .endr
    lla t0, q7_sp
    sd sp, 0(t0)
    lla t0, q7_mvec
    csrw mtvec, t0
    lla t0, q7_area
    csrw mscratch, t0
    csrw mepc, a0
    li t0, 0x1800
    csrc mstatus, t0
    li t0, 0x800
    csrs mstatus, t0
    beqz a2, 1f
    li t0, 4
    vsetvli zero, t0, e64, m1, ta, ma
    addi t1, a1, 64
    vle64.v v0, (t1)
    addi t1, a1, 96
    vle64.v v1, (t1)
    vmv.v.i v2, 0
    vmv.v.i v3, 0
    vmv.x.s t2, v0
    vmv.x.s t3, v1
    vmv.x.s t4, v2
    vmv.x.s t5, v3
    xor t2, t2, t3
    xor t4, t4, t5
    xor t2, t2, t4
    ld t0, 24(a1)
    ld t1, 32(a1)
    vsetvl zero, t0, t1
1:
    ld a3, 0(a1)
    ld a4, 8(a1)
    ld a5, 16(a1)
    xor t2, a3, a4
    add t2, t2, a5
    li a0, 0
    li a1, 0xa5a5a5a5a5a5a5a5
    li a2, 0xa5a5a5a5a5a5a5a5
    li a6, 0
    li t6, 0
    /* Start a 32-byte fetch line at MRET, with a self-loop behind it so fetch stays inside this
     * resident line until the front-end trap hold or redirect stops it. Previously MRET sat late
     * in its line, fetch crossed into the next line, and whether that line became valid before
     * the redirect decided how the second pair of the window was fetched. */
    .balign 32
    mret
1:
    j 1b

/* q7a_collect(a0 = 18-word block): vl and vtype as the window left them, then v0 to v3 as four
 * doubleword lanes each. Machine mode never touches the vector registers. */
    .balign 16
    .globl q7a_collect
q7a_collect:
    csrr t0, vl
    csrr t1, vtype
    sd t0, 128(a0)
    sd t1, 136(a0)
    vsetivli zero, 4, e64, m1, ta, ma
    vse64.v v0, (a0)
    addi t2, a0, 32
    vse64.v v1, (t2)
    addi t2, a0, 64
    vse64.v v2, (t2)
    addi t2, a0, 96
    vse64.v v3, (t2)
    fence rw, rw
    ret

/* XOR then a dependent ADD. */
    .balign 64
    .globl q7a_xa
q7a_xa:
site_xa_m0:
    addi a6, a6, 1
site_xa_p:
    xor a1, a3, a4
site_xa_c:
    add a2, a1, a5
site_xa_m1:
    addi t6, t6, 1
site_xa_ecall:
    ecall

/* MUL then a dependent XOR. */
    .balign 64
    .globl q7a_mx
q7a_mx:
site_mx_m0:
    addi a6, a6, 1
site_mx_p:
    mul a1, a3, a4
site_mx_c:
    xor a2, a1, a5
site_mx_m1:
    addi t6, t6, 1
site_mx_ecall:
    ecall

/* Vector add then a dependent vector xor, four doubleword lanes. */
    .balign 64
    .globl q7a_va
q7a_va:
site_va_m0:
    addi a6, a6, 1
site_va_p:
    vadd.vv v2, v0, v1
site_va_c:
    vxor.vv v3, v2, v1
site_va_m1:
    addi t6, t6, 1
site_va_ecall:
    ecall

/* Mask xor then a dependent mask or over all 256 mask bits. */
    .balign 64
    .globl q7a_vm
q7a_vm:
site_vm_m0:
    addi a6, a6, 1
site_vm_p:
    vmxor.mm v2, v0, v1
site_vm_c:
    vmor.mm v3, v2, v1
site_vm_m1:
    addi t6, t6, 1
site_vm_ecall:
    ecall

/* Element-zero move to a scalar register, then a dependent ADD. */
    .balign 64
    .globl q7a_vs
q7a_vs:
site_vs_m0:
    addi a6, a6, 1
site_vs_p:
    vmv.x.s a1, v0
site_vs_c:
    add a2, a1, a5
site_vs_m1:
    addi t6, t6, 1
site_vs_ecall:
    ecall

    .bss
    .balign 64
    .globl q7a_ops, q7a_out
q7a_ops:
    .zero 128
q7a_out:
    .zero 144
    .option pop
