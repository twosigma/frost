/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Timing loops for alulat_probe. Each loop runs a0 groups of 32 dependent
 * operations between two rdcycle reads and returns the cycle count. The
 * group counter and branch are independent of the chain. sscratch carries
 * a1, the trace id of the timed window (zero outside). Store both results
 * and the retired count at a2 after timing.
 */
    .option norvc
    .text

.macro chain name, op:vararg
    .global \name
\name:
    li t3, 3
    li t4, 1
    li t5, 2
    csrw sscratch, a1
    rdinstret t0
    rdcycle t1
1:  .rept 32
    \op
    .endr
    addi a0, a0, -1
    bnez a0, 1b
    rdcycle t2
    rdinstret t6
    csrw sscratch, zero
    sub t6, t6, t0
    sd t4, 0(a2)
    sd t5, 8(a2)
    sd t6, 16(a2)
    sub a0, t2, t1
    ret
.endm

    chain add_chain, add t4, t4, t3
    chain addi_chain, addi t4, t4, 1
    chain xor_chain, xor t4, t4, t3
    chain addw_chain, addw t4, t4, t3
    chain sub_chain, sub t4, t4, t3
/* add, sub, xor, or, and, addiw: one operation of each kind per step. The
 * assembler ends a statement at ';', so multi-instruction steps are macros. */
.macro mix_step
    add t4, t4, t3
    sub t4, t4, t5
    xor t4, t4, t3
    or t4, t4, t5
    and t4, t4, t4
    addiw t4, t4, 7
.endm
    chain mix_chain, mix_step
/* Two independent chains. */
.macro pair_step
    add t4, t4, t3
    add t5, t5, t3
.endm
    chain pair_chain, pair_step
/* A shift chain. */
    chain slli_chain, slli t4, t4, 1
