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

    .equ PATTERN, 0x11223340
    .equ STATUS_WORD, 0x80000001
    .equ MIP_ALL, 0x2220

    /* Supervisor probes. Each runs with the harness result page in a0 (inputs from +0x700) and
     * returns through RA to an EBREAK, so RA and the stack stay untouched. */
    .macro leaf name
    .globl op_\name
op_\name:
    .endm

    /* Read one payload word of the 64-byte fill and record it. */
    .macro payload_load i,name
site_pl\i\()_\name:
    lw t1, 4*\i(s5)
    sd t1, 64+8*\i(a0)
    .endm

    /* DMA to CPU handoff. A flag word that lives behind a retargeted alias is polled with
     * AMOOR.W.AQ (or with LW and a read fence for the relaxed control). The 16 payload words are
     * ordinary loads whose address does not depend on the flag. The engine is started once. */
    .macro handoff name,relaxed
    leaf \name
    ld s1, 0x700(a0)
    ld s2, 0x708(a0)
    ld s3, 0x710(a0)
    ld s4, 0x718(a0)
    ld s5, 0x720(a0)
    ld s6, 0x728(a0)
    ld s7, 0x730(a0)
    ld s8, 0x738(a0)
    ld s9, 0x740(a0)
    ld s10, 0x748(a0)
    ld s11, 0x750(a0)
site_warma_\name:
    lw t0, 0(s1)
site_warmb_\name:
    lw t1, 0(s2)
    sd t0, 0(a0)
    sd t1, 8(a0)
site_warmp0_\name:
    ld t2, 0(s5)
site_warmp1_\name:
    ld t2, 32(s5)
site_pte_\name:
    sd s4, 0(s3)
    fence rw,rw
site_sfence_\name:
    sfence.vma s1, zero
    ld t3, 0x768(a0)
site_dirty_\name:
    sd t3, 0(s7)
site_gold_\name:
    ld t2, 0(s11)
site_gnew_\name:
    ld t3, 0(s10)
    sd t2, 16(a0)
    sd t3, 24(a0)
    sw zero, 0x08(s6)
    ld t0, 0x758(a0)
    sw t0, 0x0c(s6)
    li t0, 64
    sw t0, 0x10(s6)
    sw s8, 0x14(s6)
    li t0, PATTERN
    sw t0, 0x18(s6)
    sw s9, 0x1c(s6)
    li t0, STATUS_WORD
    sw t0, 0x20(s6)
    fence w,o
    li t0, 1
site_start_\name:
    sw t0, 0(s6)
    ld t5, 0x760(a0)
site_poll_\name:
.if \relaxed
    lw t0, 0(s1)
.else
    amoor.w.aq t0, zero, (s1)
.endif
    bnez t0, 1f
    addi t5, t5, -1
    bnez t5, site_poll_\name
1:
.if \relaxed
site_rfence_\name:
    fence r,r
.endif
    li t3, 0xffffffff80000001
site_check_\name:
    beq t0, t3, 2f
    li t4, 1
    sd t4, 0x118(a0)
2:
    sd t0, 32(a0)
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
    payload_load \i,\name
    .endr
    ld t5, 0x760(a0)
site_ctrl_\name:
    lw t0, 0(s6)
    andi t1, t0, 1
    beqz t1, 3f
    addi t5, t5, -1
    bnez t5, site_ctrl_\name
3:
    sd t0, 40(a0)
    li t1, 1
site_ack_\name:
    sw t1, 4(s6)
    fence rw,rw
    andi t0, s2, -8
site_rb_old_\name:
    ld t0, 0(t0)
    sd t0, 48(a0)
    andi t0, s1, -8
site_rb_new_\name:
    ld t0, 0(t0)
    sd t0, 56(a0)
site_rb_nb_\name:
    ld t0, 0(s7)
    sd t0, 192(a0)
    ld t0, -8(s5)
    sd t0, 200(a0)
    ld t0, 64(s5)
    sd t0, 208(a0)
    ld t0, 0(s10)
    sd t0, 216(a0)
    ld t0, 0(s11)
    sd t0, 224(a0)
    ret
    .endm
    handoff handoff,0
    handoff handoff_rx,1

    /* Translated LR/SC on an invalid leaf. The first LR takes a load page fault; the handler
     * repairs the leaf and the fault restarts at the same LR, which now retires once. */
    .macro lrsc name,w
    leaf lrsc_\name
    ld s1, 0x700(a0)
site_lr_\name:
.if \w
    lr.w.aq t0, (s1)
.else
    lr.d.aq t0, (s1)
.endif
    addi t1, t0, 1
site_sc_\name:
.if \w
    sc.w.rl t2, t1, (s1)
.else
    sc.d.rl t2, t1, (s1)
.endif
site_retry_\name:
    bnez t2, site_lr_\name
    sd t0, 0(a0)
    sd t1, 8(a0)
    sd t2, 16(a0)
    ret
    .endm
    lrsc w,1
    lrsc d,0

    /* One interrupt rendezvous: a counted S body wraps HPM3, the engine fills and raises its
     * interrupt through APLIC and IMSIC, STIMECMP is already in the past, and the probe waits
     * with SIE clear until all three are pending. It then resumes the continuation with SRET so
     * that SIE rises together with the privilege change. */
    leaf round
    ld s1, 0x700(a0)
    ld s2, 0x708(a0)
    ld s3, 0x710(a0)
    ld s4, 0x718(a0)
    ld s5, 0x720(a0)
    ld s6, 0x728(a0)
    ld s7, 0x730(a0)
    ld s8, 0x738(a0)
    ld s9, 0x748(a0)
    li t0, 10
site_wrap:
    addi t0, t0, -1
site_wrap_b:
    bnez t0, site_wrap
    sw zero, 0x08(s1)
    sw s7, 0x0c(s1)
    li t0, 64
    sw t0, 0x10(s1)
    sw s5, 0x14(s1)
    li t0, PATTERN
    sw t0, 0x18(s1)
    sw s6, 0x1c(s1)
    li t0, STATUS_WORD
    sw t0, 0x20(s1)
    fence w,o
    li t0, 1
site_rstart:
    sw t0, 0(s1)
    li t0, 2
    beq s8, t0, 8f
site_stimecmp:
    csrw 0x14d, zero
8:
    beqz s8, 5f
site_delay:
    li t5, 4000
6:
    addi t5, t5, -1
    bnez t5, 6b
    li t0, 1
    bne s8, t0, 7f
    li t0, 0x70
    csrw 0x150, t0
    csrw 0x151, s9
    j 5f
7:
    csrw 0x14d, zero
5:
    li t4, MIP_ALL
    ld t5, 0x740(a0)
site_rpoll:
    csrr t0, sip
    and t1, t0, t4
    beq t1, t4, 1f
    addi t5, t5, -1
    bnez t5, site_rpoll
1:
    sd t0, 0(a0)
    csrr t1, 0xda0
    sd t1, 8(a0)
site_stopei:
    csrr t1, 0x15c
    sd t1, 16(a0)
    csrr t1, 0x14d
    sd t1, 24(a0)
    csrr t1, sstatus
    andi t1, t1, 2
    sd t1, 32(a0)
    csrr t1, sie
    sd t1, 40(a0)
    csrw stvec, s2
    csrw sepc, s3
    li t0, 0x100
    csrc sstatus, t0
    csrs sstatus, s4
    li t6, 0
site_sret:
    sret

    /* Continuation markers. Every interrupt is taken at one of them and each retires once. */
    .macro cmark pre,k
site_c\pre\k:
    addi t6, t6, 1
    .endm
    .globl cont_s, cont_u
cont_s:
    .irp k,0,1,2,3,4,5,6,7
    cmark s,\k
    .endr
site_cs_ret:
    ret
cont_u:
    .irp k,0,1,2,3,4,5,6,7
    cmark u,\k
    .endr
site_cu_done:
    j u_done
