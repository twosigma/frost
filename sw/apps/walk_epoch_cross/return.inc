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

/* Return paths. The supervisor dispatcher either ends the trial through the harness' ECALL,
 * resumes the interrupted code at the saved PC, or first performs one undelegated ECALL to
 * machine mode and resumes after the machine handler returned. The machine entry below keeps
 * the harness' own vector for every other trap. Both private stacks lie outside every U mapping. */
    .text
    .option push
    .option norelax
    .option norvc
    .option arch, +v
    .globl initial_s, dispatch_s, hop_site, hop_resume, walk_m_entry, mm_round

    .balign 4
initial_s:
    j return_m

dispatch_s:
    li sp, S_STACK
    lla gp, __global_pointer$
    call on_s
    beqz a0, return_m
    li t0, 2
    bne a0, t0, resume_s
hop_site:
    ecall
hop_resume:
hop_sfence:
    sfence.vma
resume_s:
    lla sp, s_frame
    ld t0, 264(sp)
    csrw sepc, t0
    ld t0, 280(sp)
    csrw sstatus, t0
    csrw sscratch, sp
    .irp n,1,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    ld x\n, 8*\n(sp)
    .endr
    ld sp, 16(sp)
    sret

/* mtvec target. Only the ECALL at hop_site is handled here. */
    .balign 4
walk_m_entry:
    csrrw sp, mscratch, sp
    beqz sp, .Lunarmed
    sd t0, 40(sp)
    sd t1, 48(sp)
    csrr t0, mcause
    li t1, 9
    bne t0, t1, .Lforward
    csrr t0, mepc
    lla t1, hop_site
    bne t0, t1, .Lforward
    li sp, M_STACK
    lla gp, __global_pointer$
    call on_m
    lla t0, m_frame
    csrw mscratch, t0
    lla t0, hop_resume
    csrw mepc, t0
    li t0, 0x20000
    csrs mstatus, t0
    mret
.Lforward:
    ld t0, 40(sp)
    ld t1, 48(sp)
.Lunarmed:
    csrrw sp, mscratch, sp
    j m_vector

/* MRET from M to M with MPRV set: returns mstatus as observed right after the MRET. */
    .balign 4
mm_round:
    li t0, 0x1800
    csrs mstatus, t0
    li t0, 0x20000
    csrs mstatus, t0
    lla t1, 1f
    csrw mepc, t1
    mret
1:  csrr a0, mstatus
    li t0, 0x20000
    csrc mstatus, t0
    ret
    .option pop
