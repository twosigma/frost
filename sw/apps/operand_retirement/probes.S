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


    .section .text.users,"ax"
    .option push
    .option norelax
    .option norvc
    .balign 4096
    .globl u_begin, u_done, u_end
u_begin:
u_done:
    ecall
    j .
#include "ops.inc"
#ifndef RVA23_REFERENCE
    .balign 4096
u_end:
#endif
    .option pop

/* Isolated counter bodies and their machine-mode launcher. The launcher enters a body by MRET with
 * the privilege in a1 (0 = U, 1 = S) and a0 = 3, so no lower-mode instruction other than the body
 * itself retires. Every trap, including the ECALL that ends a body, reaches q7_mvec, which saves the
 * result registers and the trap CSRs and returns to the C caller. The paging mode is Bare. */
    .text
    .option push
    .option norelax
    .option norvc

    .globl q7_launch, q7_mvec, q7_area, q7_sp
    .balign 16
q7_launch:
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
    slli a1, a1, 11
    csrs mstatus, a1
    li a0, 3
    li a1, 0
    li a2, 0xa5a5a5a5a5a5a5a5
    li a3, 0xa5a5a5a5a5a5a5a5
    li a4, 0xa5a5a5a5a5a5a5a5
    li a5, 0xa5a5a5a5a5a5a5a5
    li a6, 0xa5a5a5a5a5a5a5a5
    mret

    .balign 16
q7_mvec:
    csrrw t6, mscratch, t6
    sd a1, 0(t6)
    sd a2, 8(t6)
    sd a3, 16(t6)
    sd a4, 24(t6)
    sd a5, 32(t6)
    sd a6, 40(t6)
    csrr t5, mcause
    sd t5, 48(t6)
    csrr t5, mepc
    sd t5, 56(t6)
    csrr t5, mtval
    sd t5, 64(t6)
    csrr t5, mstatus
    sd t5, 72(t6)
    lla t5, q7_sp
    ld sp, 0(t5)
    lla t5, m_vector
    csrw mtvec, t5
    ld ra, 0(sp)
    ld gp, 8(sp)
    ld tp, 16(sp)
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11
    ld s\n, 24+8*\n(sp)
    .endr
    addi sp, sp, 128
    ret

/* Three iterations of addi/bnez, one final addi, then ECALL: 7 retired instructions, 3 of them
 * branches. */
    .balign 16
    .globl q7_body_wrap
q7_body_wrap:
site_w_addi:
    addi a0, a0, -1
site_w_bnez:
    bnez a0, site_w_addi
site_w_final:
    addi a1, a1, 1
site_w_ecall:
    ecall

/* The first instruction after the privilege change reads the overflow shadow. */
    .balign 16
    .globl q7_body_ovf
q7_body_ovf:
site_o_csrr:
    csrr a2, 0xda0
site_o_ecall:
    ecall

/* Clear LCOFIP through sip, then read sip back masked to that bit. */
    .balign 16
    .globl q7_body_clr
q7_body_clr:
site_c_lui:
    lui t0, 2
site_c_csrc:
    csrc 0x144, t0
site_c_csrr:
    csrr a2, 0x144
site_c_and:
    and a2, a2, t0
site_c_ecall:
    ecall

/* Write all ones to scounteren and read it back. */
    .balign 16
    .globl q7_body_sen
q7_body_sen:
site_n_li:
    addi t0, zero, -1
site_n_csrw:
    csrw 0x106, t0
site_n_csrr:
    csrr a2, 0x106
site_n_ecall:
    ecall

/* Claim the top identity of the supervisor interrupt file with CSRRW, then read the file again. */
    .balign 16
    .globl q7_body_topei
q7_body_topei:
site_e_claim:
    csrrw a2, 0x15c, zero
site_e_read:
    csrr a3, 0x15c
site_e_ecall:
    ecall

/* A sled of 16 NOPs lets the overflow request reach LCOFIP, CSRSI enables SIE, and the ADDI after
 * it retires only after the supervisor handler returns. */
    .balign 16
    .globl q7_body_svc
q7_body_svc:
site_s_nop:
    .rept 16
    nop
    .endr
site_s_en:
    csrsi 0x100, 2
site_s_mark:
    addi a1, a1, 1
site_s_ecall:
    ecall

/* Supervisor handler for the delegated overflow interrupt: scause, sepc, sip masked to LCOFIP, the
 * S view of scountovf, clear LCOFIP through sip and read it back masked. */
    .balign 16
    .globl q7_svc_vec
q7_svc_vec:
site_h0:
    csrr a2, 0x142
site_h1:
    csrr a3, 0x141
site_h2:
    csrr a4, 0x144
site_h3:
    lui t1, 2
site_h4:
    and a4, a4, t1
site_h5:
    csrr a5, 0xda0
site_h6:
    csrc 0x144, t1
site_h7:
    csrr a6, 0x144
site_h8:
    and a6, a6, t1
site_h9:
    sret

    .bss
    .balign 16
q7_area:
    .zero 80
q7_sp:
    .zero 8
    .option pop

#ifndef RVA23_REFERENCE
#include "../rva23_u_exec/markers.inc"
#endif
