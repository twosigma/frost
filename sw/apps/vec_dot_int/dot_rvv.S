//    Copyright 2026 Two Sigma Open Source, LLC
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// Integer dot products at 8, 16, 32 and 64 bits for VLEN >= 128.
// a0 = a, a1 = b, a2 = n elements, result in a0.
// The 64-element i64 methods overlap one vector strip with scalar pairs.
// Other lengths run a strip-mined loop.
//   dot_i8, dot_u8, dot_su8: widening multiply, widening reduction into 32 bits
//   dot_i16:  widening multiply, widening reduction into 64 bits
//   dot_i32:  widening multiply, reduction at e64
//   dot_i64:  low 64 bits of each product, wrapping sum
//   dot_*_vmacc: multiply-accumulate into per-lane sums with a
//   tail-undisturbed vsetvli, one reduction at the end; wraps modulo 2^SEW

    .text

// int8 x int8 into int32
    .globl  dot_i8
    .type   dot_i8, @function
dot_i8:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m1, ta, ma
    vle8.v v0, (a0)
    vle8.v v1, (a1)
    vwmul.vv v2, v0, v1
    vsetvli zero, t0, e16, m2, ta, ma
    vwredsum.vs v31, v2, v31
    slli    t1, t0, 0
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e32, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_i8, . - dot_i8

// uint8 x uint8 into uint32, with m4 inputs and m8 widening products.
    .globl  dot_u8
    .type   dot_u8, @function
dot_u8:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.v.i v31, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m4, ta, ma
    vle8.v  v0, (a0)
    vle8.v  v4, (a1)
    vwmulu.vv v8, v0, v4
    vsetvli zero, t0, e16, m8, ta, ma
    vwredsumu.vs v31, v8, v31
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e32, m1, ta, ma
    vmv.x.s a0, v31
    ret
#ifdef VPERF_STABLE_LAYOUT
    .org    dot_u8 + 58, 0
#endif
    .size   dot_u8, . - dot_u8

// int8 (a) x uint8 (b) into int32, with m4 inputs and m8 widening products.
    .globl  dot_su8
    .type   dot_su8, @function
dot_su8:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.v.i v31, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m4, ta, ma
    vle8.v  v0, (a0)
    vle8.v  v4, (a1)
    vwmulsu.vv v8, v0, v4
    vsetvli zero, t0, e16, m8, ta, ma
    vwredsum.vs v31, v8, v31
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e32, m1, ta, ma
    vmv.x.s a0, v31
    ret
#ifdef VPERF_STABLE_LAYOUT
    .org    dot_su8 + 58, 0
#endif
    .size   dot_su8, . - dot_su8

// int16 x int16 into int64, with m4 inputs and m8 widening products.
    .globl  dot_i16
    .type   dot_i16, @function
#ifdef VPERF_STABLE_LAYOUT
dot_i16:
    .option push
    .option norelax
    tail dot_i16_body
    .org dot_i16 + 58, 0
    .option pop
    .size dot_i16, . - dot_i16
    .pushsection .vperf_kernels,"ax",@progbits
    .type dot_i16_body, @function
#else
#define dot_i16_body dot_i16
#endif
dot_i16_body:
    beqz    a2, .Li16_zero
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
.Li16_strip:
    vsetvli t0, a2, e16, m4, ta, ma
    vle16.v v0, (a0)
    vle16.v v4, (a1)
    vwmul.vv v8, v0, v4
    vsetvli zero, t0, e32, m8, ta, ma
    vwredsum.vs v31, v8, v31
    sh1add  a0, t0, a0
    sh1add  a1, t0, a1
    sub     a2, a2, t0
    bnez    a2, .Li16_strip
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
.Li16_zero:
    li      a0, 0
    ret
    // Preserve following entry addresses while grouping widening products.
    .org dot_i16_body + 120, 0
    .size   dot_i16_body, . - dot_i16_body
#ifdef VPERF_STABLE_LAYOUT
    .popsection
#endif

// int32 dot product into int64: vwmul then vredsum at e64
    .globl  dot_i32
    .type   dot_i32, @function
dot_i32:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e32, m4, ta, ma
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    vwmul.vv v16, v0, v8
    vsetvli zero, t0, e64, m8, ta, ma
    vredsum.vs v31, v16, v31
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_i32, . - dot_i32

// Low i64 products with vmul and a wrapping reduction.
    .globl  dot_i64
    .type   dot_i64, @function
dot_i64:
    li      t2, 64
    bne     a2, t2, .Ldot_i64_loop
    vsetivli zero, 16, e64, m8, ta, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vmv.s.x v31, zero
    vmul.vv v16, v0, v8
    vredsum.vs v31, v16, v31
    j       .Ldot64_words
#ifdef VPERF_STABLE_LAYOUT
    .org    dot_i64 + 54, 0
    .size   dot_i64, . - dot_i64
    .pushsection .vperf_short,"ax",@progbits
#endif
.Ldot_i64_loop:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e64, m8, ta, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vmul.vv v16, v0, v8
    vredsum.vs v31, v16, v31
    slli    t1, t0, 3
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
#ifdef VPERF_STABLE_LAYOUT
    .popsection
#else
    .size   dot_i64, . - dot_i64
#endif

// int8 dot product, per-lane vmacc, wraps modulo 2^8
    .globl  dot_i8_vmacc
    .type   dot_i8_vmacc, @function
dot_i8_vmacc:
    vsetvli t0, zero, e8, m1, ta, ma
    vmv.v.i v4, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m1, tu, ma
    vle8.v v0, (a0)
    vle8.v v1, (a1)
    vmacc.vv v4, v0, v1
    slli    t1, t0, 0
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e8, m1, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v4, v31
    vmv.x.s a0, v31
    ret
    .size   dot_i8_vmacc, . - dot_i8_vmacc

// int16 dot product, per-lane vmacc, wraps modulo 2^16
    .globl  dot_i16_vmacc
    .type   dot_i16_vmacc, @function
dot_i16_vmacc:
    vsetvli t0, zero, e16, m1, ta, ma
    vmv.v.i v4, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e16, m1, tu, ma
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vmacc.vv v4, v0, v1
    slli    t1, t0, 1
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e16, m1, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v4, v31
    vmv.x.s a0, v31
    ret
    .size   dot_i16_vmacc, . - dot_i16_vmacc

// int32 dot product, per-lane m8 vmacc, wraps modulo 2^32
    .globl  dot_i32_vmacc
    .type   dot_i32_vmacc, @function
dot_i32_vmacc:
    beqz    a2, 2f
    vsetvli a3, a2, e32, m8, tu, ma
    vmv.v.i v16, 0
1:  vsetvli a4, a2, e32, m8, tu, ma
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    vmv.v.i v24, 0
    vmacc.vv v16, v0, v8
    sub     a2, a2, a4
    slli    a4, a4, 2
    add     a0, a0, a4
    add     a1, a1, a4
    bnez    a2, 1b
    vsetvli zero, a3, e32, m8, ta, ma
    vredsum.vs v24, v16, v24
    vmv.x.s a0, v24
    ret
2:  li      a0, 0
    ret
    .size   dot_i32_vmacc, . - dot_i32_vmacc

// Low i64 products with vmacc and a wrapping reduction.
    .globl  dot_i64_vmacc
    .type   dot_i64_vmacc, @function
dot_i64_vmacc:
    li      t2, 64
    bne     a2, t2, .Ldot_i64_vmacc_loop
    vsetivli zero, 16, e64, m8, ta, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vmv.s.x v31, zero
    vmv.v.i v16, 0
    vmacc.vv v16, v0, v8
    vredsum.vs v31, v16, v31
    j       .Ldot64_words
#ifdef VPERF_STABLE_LAYOUT
    .org    dot_i64_vmacc + 58, 0
    .size   dot_i64_vmacc, . - dot_i64_vmacc
    .pushsection .vperf_short,"ax",@progbits
#endif
.Ldot_i64_vmacc_loop:
    vsetvli t0, zero, e64, m8, ta, ma
    vmv.v.i v16, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e64, m8, tu, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vmacc.vv v16, v0, v8
    slli    t1, t0, 3
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e64, m8, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v16, v31
    vmv.x.s a0, v31
    ret
#ifdef VPERF_STABLE_LAYOUT
    .popsection
#else
    .size   dot_i64_vmacc, . - dot_i64_vmacc
#endif

// Use both execution paths for a 64-element dot. Each version launches
// one group of low products, then accumulates the remaining words in two
// scalar chains while the vector unit reduces its group. The scalar and
// vector sums both wrap modulo 2^64, so the partition is exact.
#ifdef VPERF_STABLE_LAYOUT
    .pushsection .vperf_short,"ax",@progbits
#endif
    .macro  dot_pair off
    ld      a2, \off(a0)
    ld      a3, \off(a1)
    ld      a4, (\off+8)(a0)
    ld      a5, (\off+8)(a1)
    mul     a2, a2, a3
    mul     a4, a4, a5
    add     t1, t1, a2
    add     t3, t3, a4
    .endm
    .balign 4
.Ldot64_words:
    li      t1, 0
    li      t3, 0
    // Start at least a line clear of the outstanding vector loads.
    // Return to the adjacent scalar words after both loads complete.
    .irp    off, 192, 208, 224, 240, 256, 272, 288, 304
    dot_pair \off
    .endr
    .irp    off, 320, 336, 352, 368, 384, 400, 416, 432
    dot_pair \off
    .endr
    .irp    off, 448, 464, 480, 496, 128, 144, 160, 176
    dot_pair \off
    .endr
    vmv.x.s a0, v31
    add     t1, t1, t3
    add     a0, a0, t1
    ret
    .purgem dot_pair
#ifdef VPERF_STABLE_LAYOUT
    .popsection
    .section .vperf_kernels,"ax",@progbits
#endif

// Grouped widening products retain the original result width. Two independent
// reduction seeds alternate strips; in particular, i8/i16 products never
// accumulate in the narrower product width. m4 sources have m8 products.
    .macro DOT_GROUP name, sew, shift, group, widegroup, productsew, resultsew, mul, reduce
    .globl \name
    .type \name, @function
\name:
    beqz a2, 4f
    vsetivli zero, 1, e\resultsew, m1, ta, ma
    vmv.s.x v24, zero
    vmv.s.x v25, zero
1:  vsetvli t0, a2, e\sew, m\group, ta, ma
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    \mul v16, v0, v8
    vsetvli zero, t0, e\productsew, m\widegroup, ta, ma
    \reduce v24, v16, v24
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 3f
    vsetvli t0, a2, e\sew, m\group, ta, ma
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    \mul v16, v0, v8
    vsetvli zero, t0, e\productsew, m\widegroup, ta, ma
    \reduce v25, v16, v25
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    bnez a2, 1b
3:  vsetivli zero, 1, e\resultsew, m1, ta, ma
    vadd.vv v24, v24, v25
    vmv.x.s a0, v24
    ret
4:  li a0, 0
    ret
    .size \name, . - \name
    .endm
    DOT_GROUP dot_i8_m2, 8, 0, 2, 4, 16, 32, vwmul.vv, vwredsum.vs
    DOT_GROUP dot_u8_m2, 8, 0, 2, 4, 16, 32, vwmulu.vv, vwredsumu.vs
    DOT_GROUP dot_su8_m2, 8, 0, 2, 4, 16, 32, vwmulsu.vv, vwredsum.vs
    DOT_GROUP dot_i16_m2, 16, 1, 2, 4, 32, 64, vwmul.vv, vwredsum.vs
    DOT_GROUP dot_i32_m2, 32, 2, 2, 4, 64, 64, vwmul.vv, vredsum.vs
    DOT_GROUP dot_i8_m4, 8, 0, 4, 8, 16, 32, vwmul.vv, vwredsum.vs
    DOT_GROUP dot_u8_m4, 8, 0, 4, 8, 16, 32, vwmulu.vv, vwredsumu.vs
    DOT_GROUP dot_su8_m4, 8, 0, 4, 8, 16, 32, vwmulsu.vv, vwredsum.vs
    DOT_GROUP dot_i16_m4, 16, 1, 4, 8, 32, 64, vwmul.vv, vwredsum.vs
    DOT_GROUP dot_i32_m4, 32, 2, 4, 8, 64, 64, vwmul.vv, vredsum.vs

// Two lane accumulators, modulo 2^SEW. Seed full strips from products;
// only a partial second strip needs zeroed tails before its first multiply.
    .macro ACC2_ADVANCE shift, count=t0
    .if \shift == 0
    add a0, a0, \count
    add a1, a1, \count
    .elseif \shift == 1
    sh1add a0, \count, a0
    sh1add a1, \count, a1
    .elseif \shift == 2
    sh2add a0, \count, a0
    sh2add a1, \count, a1
    .else
    sh3add a0, \count, a0
    sh3add a1, \count, a1
    .endif
    .endm
    .macro DOT_ACC2 name, sew, shift, group
    .globl \name
    .type \name, @function
\name:
    .option push
    .option norelax
    .if \group == 4
    beqz a2, 9f
    vsetvli t0, zero, e\sew, m4, tu, ma
    slli t1, t0, 1
    beq a2, t1, 1f
    j .Lacc2_checked_\name
1:  or a4, a0, a1
    andi a4, a4, 7
    beqz a4, 2f
    j .Lacc2_checked_\name
2:  vl8re64.v v0, (a0)
    vl8re64.v v8, (a1)
    vmv.s.x v20, zero
    vmul.vv v16, v0, v8
    vmul.vv v24, v4, v12
    vadd.vv v16, v16, v24
    vredsum.vs v20, v16, v20
    vmv.x.s a0, v20
    ret
9:  li a0, 0
    ret
    .elseif \group == 8
    beqz a2, 9f
    vsetvli t0, a2, e\sew, m8, tu, ma
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmul.vv v16, v0, v8
    sub a2, a2, t0
    beqz a2, 6f
    mv a3, t0
    j .Lacc2_after_first_\name
6:  vmv.s.x v24, zero
    vredsum.vs v0, v16, v24
    vmv.x.s a0, v0
    ret
9:  li a0, 0
    ret
    .else
    j \name\()_body
    .endif
    // Preserve every following entry while the implementation grows separately.
    .org \name + 112, 0
    .option pop
    .size \name, . - \name
#ifdef VSTR_STABLE_LAYOUT
    .pushsection .vdot_acc2,"ax",@progbits
#else
    .pushsection .text.dot_acc2,"ax",@progbits
#endif
    .balign 4
    .globl \name\()_body
    .hidden \name\()_body
    .type \name\()_body, @function
\name\()_body:
    beqz a2, 9f
    .if \group == 4
    vsetvli t0, zero, e\sew, m4, tu, ma
    slli t1, t0, 1
.Lacc2_checked_\name:
    bltu a2, t1, 0f
    mv a3, t0
    vl8re\sew\().v v0, (a0)
    vl8re\sew\().v v8, (a1)
    vmul.vv v16, v0, v8
    vmul.vv v24, v4, v12
    sub a2, a2, t1
    beqz a2, 7f
    ACC2_ADVANCE \shift, t1
    bgeu a2, t0, 2f
    vsetvli t0, a2, e\sew, m4, tu, ma
    j 2f
0:
    .endif
    vsetvli t0, a2, e\sew, m\group, tu, ma
    mv a3, t0
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmul.vv v16, v0, v8
    sub a2, a2, t0
    beqz a2, 6f
.Lacc2_after_first_\name:
    ACC2_ADVANCE \shift
    bgeu a2, t0, 1f
    vmv.v.i v24, 0
    vsetvli t0, a2, e\sew, m\group, tu, ma
1:
    .if \group == 8
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmul.vv v24, v0, v8
    .else
    vle\sew\().v v4, (a0)
    vle\sew\().v v12, (a1)
    vmul.vv v24, v4, v12
    .endif
    sub a2, a2, t0
    beqz a2, 7f
    ACC2_ADVANCE \shift
    bgeu a2, t0, 2f
    vsetvli t0, a2, e\sew, m\group, tu, ma
2:  vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmacc.vv v16, v0, v8
    sub a2, a2, t0
    beqz a2, 7f
    ACC2_ADVANCE \shift
    bgeu a2, t0, 3f
    vsetvli t0, a2, e\sew, m\group, tu, ma
3:
    .if \group == 8
    vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmacc.vv v24, v0, v8
    .else
    vle\sew\().v v4, (a0)
    vle\sew\().v v12, (a1)
    vmacc.vv v24, v4, v12
    .endif
    sub a2, a2, t0
    beqz a2, 7f
    ACC2_ADVANCE \shift
    bgeu a2, t0, 2b
    vsetvli t0, a2, e\sew, m\group, tu, ma
    j 2b
7:  vsetvli zero, a3, e\sew, m\group, ta, ma
    vadd.vv v16, v16, v24
8:  vmv.s.x v0, zero
    vredsum.vs v0, v16, v0
    vmv.x.s a0, v0
    ret
6:  vmv.s.x v24, zero
    vredsum.vs v0, v16, v24
    vmv.x.s a0, v0
    ret
9:  li a0, 0
    ret
    .size \name\()_body, . - \name\()_body
    // Fixed body slots keep later implementations independent of code growth.
    .org \name\()_body + 512, 0
    .popsection
    .endm
    DOT_ACC2 dot_i8_acc2_m2, 8, 0, 2
    DOT_ACC2 dot_i16_acc2_m2, 16, 1, 2
    DOT_ACC2 dot_i32_acc2_m2, 32, 2, 2
    DOT_ACC2 dot_i64_acc2_m2, 64, 3, 2
    DOT_ACC2 dot_i8_acc2_m4, 8, 0, 4
    DOT_ACC2 dot_i16_acc2_m4, 16, 1, 4
    DOT_ACC2 dot_i32_acc2_m4, 32, 2, 4
    DOT_ACC2 dot_i64_acc2_m4, 64, 3, 4
    DOT_ACC2 dot_i8_acc2_m8, 8, 0, 8
    DOT_ACC2 dot_i16_acc2_m8, 16, 1, 8
    DOT_ACC2 dot_i32_acc2_m8, 32, 2, 8
    DOT_ACC2 dot_i64_acc2_m8, 64, 3, 8

// Widening i32 MACs keep two e64 sums, including m8 destinations at m4.
    .macro DOT_WACC2 name, group, widegroup
    .globl \name
    .type \name, @function
\name:
    beqz a2, 5f
    vsetvli a3, a2, e32, m\group, tu, ma
    vsetvli zero, a3, e64, m\widegroup, ta, ma
    vmv.v.i v16, 0
    vmv.v.i v24, 0
    vsetvli t0, a3, e32, m\group, tu, ma
1:  vle32.v v0, (a0)
    vle32.v v8, (a1)
    vwmacc.vv v16, v0, v8
    slli t1, t0, 2
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 2f
    vsetvli t0, a2, e32, m\group, tu, ma
2:  vle32.v v0, (a0)
    vle32.v v8, (a1)
    vwmacc.vv v24, v0, v8
    slli t1, t0, 2
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e32, m\group, tu, ma
    j 1b
4:  vsetvli zero, a3, e64, m\widegroup, ta, ma
    vadd.vv v16, v16, v24
    vmv.s.x v0, zero
    vredsum.vs v0, v16, v0
    vmv.x.s a0, v0
    ret
5:  li a0, 0
    ret
    .size \name, . - \name
    .endm
    DOT_WACC2 dot_i32_wacc2_m2, 2, 4
    DOT_WACC2 dot_i32_wacc2_m4, 4, 8
