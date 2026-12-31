#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# Assembly landmarks for the debug-module benches. The benches look up every
# label below in the ELF symbol table, so the exact instruction layout matters:
#
#   bp_target       32-bit addi (software breakpoint site; step +4)
#   bp_target_rvc   c.nop (16-bit software breakpoint site; step +2)
#                   c.nop (step +2)
#                   ret   (step lands on the caller's return address)
#   step_wfi_site   div, then wfi: a step over the div halts at the wfi, and
#                   a second step retires the wfi as a nop
#   park_forever    waiting WFI, followed at +4 by the jump back on resume
#   u_loop          the U-mode loop: bump counter, ecall (u_ecall_site) every
#                   64th iteration, loop
#   trap_entry      the M-mode trap entry (single-step over an ecall must halt
#                   exactly here)

#ifdef __CHERI_PURE_CAPABILITY__
#define DATA_ADDR lgy
#define FRAME yaddi
#define SAVE sy
#define RESTORE ly
#else
#define DATA_ADDR la
#define FRAME addi
#define SAVE sd
#define RESTORE ld
#endif
#define SLOT(n) (__SIZEOF_POINTER__ * (n))

    .section .text
    .balign 4
    .globl bp_target
    .globl bp_target_rvc
    .type bp_target, @function
bp_target:
    .option push
    .option norvc
    addi    a0, a0, 1
    .option pop
bp_target_rvc:
    c.nop
    c.nop
    ret
    .size bp_target, .-bp_target

    .balign 4
    .globl step_wfi_site
    .type step_wfi_site, @function
step_wfi_site:
    .option push
    .option norvc
    div     a0, a1, a2
    wfi
    nop
    .option pop
    .size step_wfi_site, .-step_wfi_site

    .balign 4
    .globl park_forever
    .type park_forever, @function
park_forever:
    wfi
    j       park_forever
    .size park_forever, .-park_forever

    .balign 4
    .globl u_loop
    .globl u_ecall_site
    .globl u_loop_end
    .type u_loop, @function
u_loop:
    DATA_ADDR t0, counter
1:
    ld      t1, 0(t0)
    addi    t1, t1, 1
    sd      t1, 0(t0)
    # ecall every 64th iteration to keep most execution in U-mode.
    andi    t2, t1, 63
    bnez    t2, 1b
u_ecall_site:
    .option push
    .option norvc
    ecall
    .option pop
    j       1b
u_loop_end:
    .size u_loop, .-u_loop

# Keep a full pointer-sized slot per register. The U loop holds the
# writable address of counter in t0 across each trap.
# Save the caller-saved registers, call trap_dispatch(mcause,
# mepc), install the returned mepc, restore, mret. Runs in M-mode on its own
# stack frame (traps arrive from M or from the U loop, both with a valid sp:
# the U loop keeps main's sp).
    .balign 4
    .globl trap_entry
    .type trap_entry, @function
trap_entry:
    FRAME   sp, sp, -SLOT(16)
    SAVE    ra, SLOT(0)(sp)
    SAVE    t0, SLOT(1)(sp)
    SAVE    t1, SLOT(2)(sp)
    SAVE    t2, SLOT(3)(sp)
    SAVE    a0, SLOT(4)(sp)
    SAVE    a1, SLOT(5)(sp)
    SAVE    a2, SLOT(6)(sp)
    SAVE    a3, SLOT(7)(sp)
    SAVE    a4, SLOT(8)(sp)
    SAVE    a5, SLOT(9)(sp)
    SAVE    a6, SLOT(10)(sp)
    SAVE    a7, SLOT(11)(sp)
    SAVE    t3, SLOT(12)(sp)
    SAVE    t4, SLOT(13)(sp)
    SAVE    t5, SLOT(14)(sp)
    SAVE    t6, SLOT(15)(sp)
    csrr    a0, mcause
    csrr    a1, mepc
    call    trap_dispatch
    csrw    mepc, a0
    RESTORE ra, SLOT(0)(sp)
    RESTORE t0, SLOT(1)(sp)
    RESTORE t1, SLOT(2)(sp)
    RESTORE t2, SLOT(3)(sp)
    RESTORE a0, SLOT(4)(sp)
    RESTORE a1, SLOT(5)(sp)
    RESTORE a2, SLOT(6)(sp)
    RESTORE a3, SLOT(7)(sp)
    RESTORE a4, SLOT(8)(sp)
    RESTORE a5, SLOT(9)(sp)
    RESTORE a6, SLOT(10)(sp)
    RESTORE a7, SLOT(11)(sp)
    RESTORE t3, SLOT(12)(sp)
    RESTORE t4, SLOT(13)(sp)
    RESTORE t5, SLOT(14)(sp)
    RESTORE t6, SLOT(15)(sp)
    FRAME   sp, sp, SLOT(16)
    mret
    .size trap_entry, .-trap_entry
