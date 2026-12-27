/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Timing loops for fplat_probe. Each loop takes a0 = timed groups and
 * a1 = input data (constant table, boxed root operand or ring), and
 * returns the cycles of the timed groups (16 bodies per group). A dependent
 * loop chains both operations of its body through f0; a throughput loop's
 * body writes 16 caller-saved registers from constant sources. sscratch
 * carries a2 (a trace id) during the timed window. With nonzero id, a3
 * points to the retired count followed by the final result(s).
 */
    .option norvc
    .text

/* Constant slots (index * 8 for doubles, 128 + index * 4 for singles). */
#define K_ONE 0
#define K_C11 1
#define K_INV11 2
#define K_C07 3
#define K_M07 4
#define K_HALF 5
#define K_MHALF11 6
#define K_QUARTER 7
#define K_C15 8

.macro LDK prec, reg, k
.ifc \prec, d
    fld \reg, (\k * 8)(a1)
.else
    flw \reg, (128 + \k * 4)(a1)
.endif
.endm

.macro PROLOGUE
    li t0, 0x6000
    csrs mstatus, t0
.endm

.macro TSTART
    csrw sscratch, a2
    rdinstret t3
    rdcycle t1
1:
.endm

.macro TEND kind
    addi a0, a0, -1
    bnez a0, 1b
    rdcycle t2
    rdinstret t4
    csrw sscratch, zero
    sub a0, t2, t1
    beqz a2, 2f
    sub t4, t4, t3
    sd t4, 0(a3)
.ifc \kind, chase
    sd a4, 8(a3)
.else
.ifc \kind, stream
    .set offset, 8
    .irp r, 0,1,2,3,4,5,6,7,10,11,12,13,14,15,16,17
    fsd f\r, offset(a3)
    .set offset, offset + 8
    .endr
.else
    fsd f0, 8(a3)
.endif
.endif
2:  ret
.endm

/* 16 bodies of two dependent operations. */
.macro TIMED2 i1:req, i2:req, kind=chain
    TSTART
    .rept 16
    \i1
    \i2
    .endr
    TEND \kind
.endm

/* Each body writes ft0..ft7 and fa0..fa7 from constant sources. */
.macro TIMED16 op:req, srcs:req
    TSTART
    .rept 16
    .irp r, 0,1,2,3,4,5,6,7,10,11,12,13,14,15,16,17
    \op f\r, \srcs
    .endr
    .endr
    TEND stream
.endm

.macro DEFS prec
    .global fadd_dep_\prec
fadd_dep_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C15
    TIMED2 "fadd.\prec f0, f0, f1", "fsub.\prec f0, f0, f1"

    .global fmul_dep_\prec
fmul_dep_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C11
    LDK \prec, f2, K_INV11
    TIMED2 "fmul.\prec f0, f0, f1", "fmul.\prec f0, f0, f2"

    /* acc = b * c + acc: the dependence runs through the addend. */
    .global fmadd_acc_\prec
fmadd_acc_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C11
    LDK \prec, f2, K_C07
    LDK \prec, f3, K_M07
    TIMED2 "fmadd.\prec f0, f1, f2, f0", "fmadd.\prec f0, f1, f3, f0"

    /* x = x * c + d, then x = x / c - d / c: through the multiplicand. */
    .global fmadd_mul_\prec
fmadd_mul_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C11
    LDK \prec, f2, K_HALF
    LDK \prec, f3, K_INV11
    LDK \prec, f4, K_MHALF11
    TIMED2 "fmadd.\prec f0, f0, f1, f2", "fmadd.\prec f0, f0, f3, f4"

    .global fdiv_dep_\prec
fdiv_dep_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C11
    LDK \prec, f2, K_INV11
    TIMED2 "fdiv.\prec f0, f0, f1", "fdiv.\prec f0, f0, f2"

    /* x = sqrt(x) + 0.25: one pair per body. */
    .global fsqrt_pair_\prec
fsqrt_pair_\prec:
    PROLOGUE
    LDK \prec, f0, K_C15
    LDK \prec, f1, K_QUARTER
    TIMED2 "fsqrt.\prec f0, f0", "fadd.\prec f0, f0, f1"

    .global fadd_thr_\prec
fadd_thr_\prec:
    PROLOGUE
    LDK \prec, ft8, K_C11
    LDK \prec, ft9, K_C07
    TIMED16 fadd.\prec, "ft8, ft9"

    .global fmul_thr_\prec
fmul_thr_\prec:
    PROLOGUE
    LDK \prec, ft8, K_C11
    LDK \prec, ft9, K_C07
    TIMED16 fmul.\prec, "ft8, ft9"

    .global fmadd_thr_\prec
fmadd_thr_\prec:
    PROLOGUE
    LDK \prec, ft8, K_C11
    LDK \prec, ft9, K_C07
    LDK \prec, ft10, K_HALF
    TIMED16 fmadd.\prec, "ft8, ft9, ft10"

    /* Dependent fast-pipe sign injection: +1.0 -> -1.0 -> +1.0. */
    .global fsgnj_dep_\prec
fsgnj_dep_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_M07
    TIMED2 "fsgnjn.\prec f0, f0, f0", "fsgnjx.\prec f0, f0, f1"

    /* Dependent fast-pipe min/max (src1 then src2): 1.0 -> 0.7 -> 1.0. */
    .global fmin_dep_\prec
fmin_dep_\prec:
    PROLOGUE
    LDK \prec, f0, K_ONE
    LDK \prec, f1, K_C07
    LDK \prec, f2, K_ONE
    TIMED2 "fmin.\prec f0, f0, f1", "fmax.\prec f0, f2, f0"
.endm

    DEFS d
    DEFS s

    /* Repeated square roots of the representable value just below one. */
    .option push
    .option arch, +zfh
    .irp prec, h,s,d
    .global fsqrt_dep_\prec
fsqrt_dep_\prec:
    PROLOGUE
    fld f0, 0(a1)
    TIMED2 "fsqrt.\prec f0, f0, rne", "fsqrt.\prec f0, f0, rne"
    .endr
    .option pop

    /* FP load-to-use: each ring node costs fld + fmv.x.d. */
    .global fld_chase
fld_chase:
    PROLOGUE
    mv a4, a1
    TIMED2 "fld f0, 0(a4)", "fmv.x.d a4, f0", chase

    /* Integer load-to-use on the same ring: two nodes per body. */
    .global ld_chase
ld_chase:
    mv a4, a1
    TIMED2 "ld a4, 0(a4)", "ld a4, 0(a4)", chase
