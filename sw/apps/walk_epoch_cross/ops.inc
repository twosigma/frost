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

/* Supervisor probes (physical addresses, entered with a0 = result page, a1 = parameter words) and
 * user probes. Every probe site is a labeled instruction: the checker compares the linked bytes
 * of each one and orders the retirements of each trial by these labels. The supervisor probes
 * keep the caller's return address in s11 because the instruction pad is entered through ra. */

/* ---- Q6a: root and mode changes. One stable instruction page and one data page. ---- */
    .macro root_step n, change, loc
    .if \change
    ld t0, (8*\n)(s4)
site_wsatp_\n:
    csrw satp, t0
    .if \loc
site_wsfence_\n:
    sfence.vma zero, a2
    .else
site_wsfence_\n:
    sfence.vma
    .endif
site_wfencei_\n:
    fence.i
    .endif
site_rcall1_\n:
    jalr ra, 0(s1)
site_rback1_\n:
    sd t3, (32*\n)(s3)
site_rld_\n:
    ld t4, 0(s2)
    sd t4, (32*\n+8)(s3)
site_rcall2_\n:
    jalr ra, 0(s1)
site_rback2_\n:
    sd t3, (32*\n+16)(s3)
site_rsatp_\n:
    csrr t5, satp
    sd t5, (32*\n+24)(s3)
    .endm

    .balign 4
    .globl op_roots
op_roots:
    mv s11, ra
    li s1, VI
    li s2, VD
    mv s3, a0
    mv s4, a1
    ld a2, 40(a1)
    root_step 0, 0, 0
    root_step 1, 1, 0
    root_step 2, 1, 0
    root_step 3, 1, 1
    root_step 4, 1, 0
    jr s11

    .macro mode_step n
site_mold_\n:
    csrr t0, satp
    sd t0, (40*\n)(s3)
    ld t1, (8*\n)(s4)
    sd t1, (40*\n+8)(s3)
site_mwr_\n:
    csrw satp, t1
site_mnew_\n:
    csrr t2, satp
    sd t2, (40*\n+16)(s3)
site_mcall_\n:
    jalr ra, 0(s1)
    sd t3, (40*\n+24)(s3)
site_mld_\n:
    ld t4, 0(s2)
    sd t4, (40*\n+32)(s3)
    .endm

    .balign 4
    .globl op_mode
op_mode:
    mv s11, ra
    li s1, VI
    li s2, VD
    mv s3, a0
    mv s4, a1
    mode_step 0
    mode_step 1
    jr s11

/* ---- Q6b: one 64 KiB region through the end of an L0 table. s10 holds the subroutine return. ---- */
    .balign 4
napot_visit:
    vsetivli zero, 4, e32, m1, ta, ma
1:
    ld s1, 0(s5)
site_ncall:
    jalr ra, 0(s1)
site_nback:
    sd t3, 0(s3)
site_nload:
    ld t4, OFF_DATA(s1)
    sd t4, 8(s3)
    addi t5, s1, OFF_VEC
site_nvle:
    vle32.v v8, (t5)
    addi t6, s3, 16
site_nvse:
    vse32.v v8, (t6)
    addi s5, s5, 8
    addi s3, s3, 32
    addi s6, s6, -1
    bnez s6, 1b
    jr s10

    .balign 4
napot_all16:
    li s6, 16
1:
site_nall:
    ld t4, OFF_DATA(s5)
    sd t4, 0(s3)
    add s5, s5, s7
    addi s3, s3, 8
    addi s6, s6, -1
    bnez s6, 1b
    jr s10

    .balign 4
    .globl op_napot_read
op_napot_read:
    mv s11, ra
    mv s3, a0
    mv s5, a1
    li s6, 3
    jal s10, napot_visit
    li s5, NB
    li s7, 4096
    jal s10, napot_all16
    jr s11

/* a1: [0] address of the first entry, [1..16] its replacement, [17] the ASID, a2: visit list. */
    .macro napot_change loc
    mv s11, ra
    li s7, 4096
    mv s3, a0
    mv s8, a1
    mv s9, a2
    mv s5, s9
    li s6, 3
    jal s10, napot_visit
    ld t0, 0(s8)
    mv t2, t0
    li t1, 16
1:
site_pinv_\loc:
    sd zero, 0(t2)
    addi t2, t2, 8
    addi t1, t1, -1
    bnez t1, 1b
site_pfence1_\loc:
    fence rw, rw
    .if \loc
    ld a4, 136(s8)
    li t2, NB
    li t1, 16
2:
site_plocal1:
    sfence.vma t2, a4
    add t2, t2, s7
    addi t1, t1, -1
    bnez t1, 2b
    .else
site_psfence1:
    sfence.vma
    .endif
    mv t2, t0
    addi t6, s8, 8
    li t1, 16
3:
    ld t4, 0(t6)
site_pinst_\loc:
    sd t4, 0(t2)
    addi t2, t2, 8
    addi t6, t6, 8
    addi t1, t1, -1
    bnez t1, 3b
site_pfence2_\loc:
    fence rw, rw
    .if \loc
    li t2, NB
    li t1, 16
4:
site_plocal2:
    sfence.vma t2, a4
    add t2, t2, s7
    addi t1, t1, -1
    bnez t1, 4b
    .else
site_psfence2:
    sfence.vma
    .endif
site_pfencei_\loc:
    fence.i
    mv s5, s9
    li s6, 3
    jal s10, napot_visit
    li s5, NB
    li s7, 4096
    jal s10, napot_all16
    jr s11
    .endm

    .balign 4
    .globl op_napot_change, op_napot_local
op_napot_change:
    napot_change 0
op_napot_local:
    napot_change 1

/* One load or store at a stable PC. The handler repairs every entry and the same PC retries. */
    .balign 4
    .globl op_ad_load, op_ad_store
op_ad_load:
site_adload:
    ld t4, OFF_DATA(a1)
    sd t4, 0(a0)
    ret
op_ad_store:
site_adstore:
    sd a2, OFF_DATA(a1)
    ret

/* ---- Q6c: an older load page fault with an illegal instruction right behind it ---- */
    .balign 4
    .globl op_nested
op_nested:
    li a4, GUARD
site_csent:
    ld s4, 0(a2)
site_cwrite:
    sd s4, 8(a2)
site_cload:
    ld a4, 0(a1)
site_cyoung:
    .word 0xfedcba8b
    j .

/* A 32-bit instruction whose second parcel lies on a page without execute permission. */
    .balign 4
    .globl op_split
op_split:
site_split_call:
    jalr ra, 0(a1)
site_split_back:
    j .

/* ---- Q6d: a user load of a supervisor-only region right after a good user load ---- */
    .balign 4
    .globl op_deny
op_deny:
    li a5, GUARD
site_dgood:
    ld a4, 0(a1)
site_dstore:
    sd a4, 0(a0)
site_dbad:
    ld a5, 0(a2)
    sd a5, 8(a0)
    j .

/* ---- Q6d: a tagged pointer read right after the root changed ---- */
    .balign 4
    .globl op_tag
op_tag:
site_tag_load:
    ld a4, 0(t0)
site_tag_store:
    sd a4, 0(a0)
    ret

#if RVA23_SLICE == 2
/* ---- Q6b slice 2: the same 16-entry change as op_napot_change, with every invalidation form ----
 * Forms 0 to 3 use SFENCE.VMA (all, address only, ASID only, address and ASID). Forms 4 to 7 use the
 * Svinval bracket SFENCE.W.INVAL, SINVAL.VMA with the same four operand choices, SFENCE.INVAL.IR.
 * The Svinval words are written as encodings so the assembler's extension set does not matter.
 * a1: [0] address of the first entry, [1..16] its replacement, [17] the ASID, a2: visit list. */
    .macro inval_one form, n
site_ib_\form\()_\n:
    .if \form == 0
    sfence.vma zero, zero
    .elseif \form == 1
    sfence.vma t2, zero
    .elseif \form == 2
    sfence.vma zero, a4
    .elseif \form == 3
    sfence.vma t2, a4
    .elseif \form == 4
    .word 0x16000073
    .elseif \form == 5
    .word 0x16000073 | (7 << 15)
    .elseif \form == 6
    .word 0x16000073 | (14 << 20)
    .else
    .word 0x16000073 | (7 << 15) | (14 << 20)
    .endif
    .endm

    .macro inval_seq form, n
    .if \form >= 4
site_ia_\form\()_\n:
    .word 0x18000073
    .endif
    .if \form & 1
    li t2, NB
    li t1, 16
5:
    inval_one \form, \n
    add t2, t2, s7
    addi t1, t1, -1
    bnez t1, 5b
    .else
    inval_one \form, \n
    .endif
    .if \form >= 4
site_ic_\form\()_\n:
    .word 0x18100073
    .endif
    .endm

    .macro inval_change form
    mv s11, ra
    li s7, 4096
    mv s3, a0
    mv s8, a1
    mv s9, a2
    mv s5, s9
    li s6, 3
    jal s10, napot_visit
    ld a4, 136(s8)
    ld t0, 0(s8)
    mv t2, t0
    li t1, 16
1:
site_qinv_\form:
    sd zero, 0(t2)
    addi t2, t2, 8
    addi t1, t1, -1
    bnez t1, 1b
site_qfence1_\form:
    fence rw, rw
    inval_seq \form, 1
    mv t2, t0
    addi t6, s8, 8
    li t1, 16
3:
    ld t4, 0(t6)
site_qinst_\form:
    sd t4, 0(t2)
    addi t2, t2, 8
    addi t6, t6, 8
    addi t1, t1, -1
    bnez t1, 3b
site_qfence2_\form:
    fence rw, rw
    inval_seq \form, 2
site_qfencei_\form:
    fence.i
    mv s5, s9
    li s6, 3
    jal s10, napot_visit
    li s5, NB
    li s7, 4096
    jal s10, napot_all16
    jr s11
    .endm

    .balign 4
    .globl op_inval_0, op_inval_1, op_inval_2, op_inval_3, op_inval_4, op_inval_5, op_inval_6, op_inval_7
op_inval_0:
    inval_change 0
op_inval_1:
    inval_change 1
op_inval_2:
    inval_change 2
op_inval_3:
    inval_change 3
op_inval_4:
    inval_change 4
op_inval_5:
    inval_change 5
op_inval_6:
    inval_change 6
op_inval_7:
    inval_change 7
#endif
