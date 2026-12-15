/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Straight-line streams for fetch_align_probe. Each body is 512 groups of four
 * independent 32-bit operations (8 KiB, 256 fetch lines), so the two-wide
 * front end, not a dependence chain, sets the pace. A body returns with t0 to
 * t3 = 1536, 2560, 43520, 3584 when they start at zero.
 */
    .macro BODY
    .option push
    .option norvc
    .rept 512
    addi t0, t0, 3
    addi t1, t1, 5
    addi t2, t2, 0x55
    addi t3, t3, 7
    .endr
    ret
    .option pop
    .endm

    .macro STREAMS sect, pfx
    .section \sect, "ax", @progbits
    .balign 64
    .global \pfx\()_w0
\pfx\()_w0:
    BODY
    .balign 64
    .skip 4
    .global \pfx\()_w1
\pfx\()_w1:
    BODY
    .balign 64
    .skip 28
    .global \pfx\()_w7
\pfx\()_w7:
    BODY
    .balign 64
    .skip 28
    .global \pfx\()_h28
\pfx\()_h28:
    .option push
    .option rvc
    c.nop
    .option pop
    .global \pfx\()_h30
\pfx\()_h30:
    BODY
    .endm

    STREAMS .ddr_text, fa_ddr
    STREAMS .text, fa_bram

/* a0 = entry, a1 = result buffer. Return cycles in a0. */
    .text
    .global fa_time
fa_time:
    mv t6, ra
    li t0, 0
    li t1, 0
    li t2, 0
    li t3, 0
    fence.i
    rdinstret a2
    rdcycle t4
    jalr ra, 0(a0)
    rdcycle t5
    rdinstret a3
    sub a3, a3, a2
    sd t0, 0(a1)
    sd t1, 8(a1)
    sd t2, 16(a1)
    sd t3, 24(a1)
    sd a3, 32(a1)
    sub a0, t5, t4
    mv ra, t6
    ret
