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

/* Each probe enters S or U once. The trap handlers and timed_wait
 * append to the signature through a3. Keep a0 live across any SRET so M
 * can also report a skipped, repeated or erroneously written instruction. */
    .text
    .option norvc
    .option norelax

    .macro record reg
    sd     \reg, 0(a3)
    addi   a3, a3, 8
    .endm

    .macro capture csr
    csrr   t1, \csr
    record t1
    .endm

    .globl probe
probe:
    la     t0, .Lmachine
    csrrw  a5, mtvec, t0
    li     t0, 0x6019aa        /* TSR, TW, MPP, SPP, MPIE, SPIE, MIE, SIE */
    csrc   mstatus, t0
    csrs   mstatus, a2
    li     a4, 2              /* At most SEI followed by STI. */
    csrw   mepc, a1
    mret

.Lmachine:
    capture mcause
    capture mepc
    capture mtval
    csrr   t0, mstatus
    li     t1, 0x6219aa        /* As above, also check MPRV. */
    and    t0, t0, t1
    record t0
    record a0
    la     t0, .Lback
    csrw   mepc, t0
    li     t0, 0x1800
    csrs   mstatus, t0
    mret
.Lback:
    csrw   mtvec, a5
    mv     a0, a3
    ret

/* BASE is four bytes past a 64-byte boundary. Every slot links to the
 * same handler. The link minus four identifies the actual entry PC even
 * when the cause is wrong or redirection went to an adjacent slot.
 * The slot before BASE catches a target rounded down to 64 bytes. */
    .balign 64
    jal    t0, .Lsupervisor
    .globl vectors
vectors:
    .rept 16
    jal    t0, .Lsupervisor
    .endr

.Lsupervisor:
    beqz   a4, fault_exit      /* Bound the log on a stuck interrupt. */
    addi   a4, a4, -1
    addi   t0, t0, -4
    record t0
    capture stvec
    csrr   t2, scause
    record t2
    capture sepc
    capture stval
    csrr   t0, sstatus
    andi   t0, t0, 0x122
    record t0
    bltz   t2, .Linterrupt
    li     t0, 2
    beq    t2, t0, .Lskip
    li     t0, 3
    bne    t2, t0, fault_exit
.Lskip:
    csrr   t0, sepc            /* Skip the four-byte EBREAK or denied WFI. */
    addi   t0, t0, 4
    csrw   sepc, t0
    sret
    .globl fault_exit
fault_exit:
    ecall                      /* End a delegated page fault in M. */
    j      .

.Linterrupt:
    capture sip
    capture sie
    capture 0xda0              /* scountovf, as visible to S */
    andi   t2, t2, 0xff
    li     t0, 9
    beq    t2, t0, .Lexternal
    li     t0, 5
    beq    t2, t0, .Ltimer
    li     t0, 13
    bne    t2, t0, fault_exit
    li     t0, 0x2000
    csrc   sip, t0             /* Clear LCOFIP without touching OF. */
    j      .Lack
.Lexternal:
    csrrw  t0, 0x15c, zero     /* Claim the S interrupt file's top ID. */
    record t0
    j      .Lack
.Ltimer:
    capture time
    capture 0x14d
    li     t0, -1
    csrw   0x14d, t0
    capture 0x14d
.Lack:
    capture sip
    capture 0xda0
    sret

    .macro body name
    .globl \name
\name:
    .endm

    body counted
1:  addi   a0, a0, -1
    bnez   a0, 1b
    addi   a0, zero, 0x33
    ecall

    body counters
    /* Each shadow has a two-instruction probe at counters + 8 * bit. */
    .irp num, 00,01,02,03,04,05,06,07,08,09,0a,0b,0c,0d,0e,0f, \
              10,11,12,13,14,15,16,17,18,19,1a,1b,1c,1d,1e,1f
    csrr   a0, 0xc\num
    ecall
    .endr

    body enables
    csrw   scounteren, a0
    csrr   a0, scounteren
    ecall

    body compare_read
    csrr   a0, 0x14d
    ecall
    body compare_write
    csrw   0x14d, a0
    ecall

    body breakpoint
    ebreak
    addi   a0, a0, 1
    ecall

    body wait_for_irq
    wfi
    addi   a0, a0, 1
    ecall

    body return_from_s
    sret
    ecall                      /* Detect fall-through. */

    body timed_wait
    rdtime t0
    record t0                  /* Host derives the deadline from this sample. */
    li     t1, 5000
    add    t0, t0, t1
    csrw   0x14d, t0
    csrr   a0, sip             /* STIP must still be clear. */
    wfi
    body resume
    addi   a0, a0, 1
    ecall

    body load_word
    ld     a0, 0(a0)
    ecall
    body store_word
    li     t0, 0x5a5           /* Data differs from both PC and fault VA. */
    sd     t0, 0(a0)
    ecall
