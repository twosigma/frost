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

// Floating-point dot products: a0 = a, a1 = b, a2 = n elements. The float32
// and float64 kernels return in fa0; the float16 kernels (Zvfh, Zvfhmin)
// return the binary16 bit pattern or a float32 in fa0 as noted.

    .text

// float32 dot product: vfmul, ordered reduction (bit-exact against a scalar loop without FMA)
    .globl  dot_f32_ord
    .type   dot_f32_ord, @function
dot_f32_ord:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.s.x v31, zero
1:  beqz    a2, 2f
    vsetvli t0, a2, e32, m1, ta, ma
    vle32.v v0, (a0)
    vle32.v v1, (a1)
    vfmul.vv v2, v0, v1
    vfredosum.vs v31, v2, v31
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetivli zero, 1, e32, m1, ta, ma
    vfmv.f.s fa0, v31
    ret
    .size   dot_f32_ord, . - dot_f32_ord

// float32 dot product: per-lane vfmacc, tail undisturbed, ordered reduction at the end
    .globl  dot_f32_fma
    .type   dot_f32_fma, @function
dot_f32_fma:
    vsetvli t0, zero, e32, m1, ta, ma
    vmv.v.i v4, 0
1:  beqz    a2, 2f
    vsetvli t0, a2, e32, m1, tu, ma
    vle32.v v0, (a0)
    vle32.v v1, (a1)
    vfmacc.vv v4, v0, v1
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v31, v4, v31
    vfmv.f.s fa0, v31
    ret
    .size   dot_f32_fma, . - dot_f32_fma

// float64 dot product: vfmul, ordered reduction (bit-exact against a scalar loop without FMA)
    .globl  dot_f64_ord
    .type   dot_f64_ord, @function
dot_f64_ord:
    // Reuse the same VL for every complete strip. Only a partial
    // final strip needs to change VL. Keep the ordered sum in v31.
    vsetivli a3, 16, e64, m8, ta, ma
    vmv.s.x v31, zero
    j       2f
1:  vle64.v v0, (a0)
    vle64.v v8, (a1)
    vfmul.vv v16, v0, v8
    vfredosum.vs v31, v16, v31
    sub     a2, a2, a3
    sh3add  a0, a3, a0
    sh3add  a1, a3, a1
2:  bgeu    a2, a3, 1b
    beqz    a2, 3f
    vsetvli a3, a2, e64, m8, ta, ma
    j       1b
3:  vfmv.f.s fa0, v31
    ret
    .size   dot_f64_ord, . - dot_f64_ord

// float64 dot product: per-lane vfmacc, tail undisturbed, ordered reduction at the end
    .globl  dot_f64_fma
    .type   dot_f64_fma, @function
#ifdef VPERF_STABLE_LAYOUT
dot_f64_fma:
    .option push
    .option norelax
    tail    dot_f64_fma_body
    .org    dot_f64_fma + 58, 0
    .option pop
    .size   dot_f64_fma, . - dot_f64_fma
    .pushsection .vperf_short,"ax",@progbits
    .type   dot_f64_fma_body, @function
#else
#define dot_f64_fma_body dot_f64_fma
#endif
dot_f64_fma_body:
    vsetvli t0, zero, e64, m1, ta, ma
    vmv.v.i v16, 0
    slli    t2, t0, 3       // elements in two full m4 strips
    bltu    a2, t2, 1f
    slli    t3, t2, 2       // bytes in one m4 strip
    vsetvli t0, zero, e64, m4, ta, ma
    vle64.v v0, (a0)
    vle64.v v4, (a1)
    add     a0, a0, t3
    add     a1, a1, t3
3:  vle64.v v8, (a0)
    vle64.v v12, (a1)
    add     a0, a0, t3
    add     a1, a1, t3
    vsetvli t0, zero, e64, m1, tu, ma
    vfmacc.vv v16, v0, v4
    vfmacc.vv v16, v1, v5
    vfmacc.vv v16, v2, v6
    vfmacc.vv v16, v3, v7
    sub     a2, a2, t2
    bltu    a2, t2, 4f
    // Refill the first bank while consuming the second.
    vsetvli t0, zero, e64, m4, ta, ma
    vle64.v v0, (a0)
    vle64.v v4, (a1)
    add     a0, a0, t3
    add     a1, a1, t3
    vsetvli t0, zero, e64, m1, tu, ma
4:  vfmacc.vv v16, v8, v12
    vfmacc.vv v16, v9, v13
    vfmacc.vv v16, v10, v14
    vfmacc.vv v16, v11, v15
    bltu    a2, t2, 1f
    vsetvli t0, zero, e64, m4, ta, ma
    j       3b

    // Finish any short input or suffix with the original m1 arithmetic.
1:  beqz    a2, 2f
    vsetvli t0, a2, e64, m1, tu, ma
    vle64.v v0, (a0)
    vle64.v v1, (a1)
    vfmacc.vv v16, v0, v1
    slli    t1, t0, 3
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetvli t0, zero, e64, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v31, v16, v31
    vfmv.f.s fa0, v31
    ret
    .size   dot_f64_fma_body, . - dot_f64_fma_body
#ifdef VPERF_STABLE_LAYOUT
    .popsection
#else
#undef dot_f64_fma_body
#endif

#ifndef VT_NO_ZVFH
// float16 dot product: per-lane vfmacc, tail undisturbed, ordered reduction at the end
    .globl  dot_f16_fma
    .type   dot_f16_fma, @function
#ifdef VPERF_STABLE_LAYOUT
dot_f16_fma:
    .option push
    .option norelax
    tail dot_f16_fma_body
    .org dot_f16_fma + 58, 0
    .option pop
    .size dot_f16_fma, . - dot_f16_fma
    .pushsection .vperf_kernels,"ax",@progbits
    .type dot_f16_fma_body, @function
#else
#define dot_f16_fma_body dot_f16_fma
#endif
dot_f16_fma_body:
    beqz a2, 3f
    vsetvli t0, zero, e16, m1, ta, ma
    vmv.v.i v4, 0
1:  vsetvli t0, a2, e16, m1, tu, ma
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vfmacc.vv v4, v0, v1
    slli    t1, t0, 1
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e16, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v31, v4, v31
    vmv.x.s a0, v31
    ret
3:  li a0, 0
    ret
    .size   dot_f16_fma_body, . - dot_f16_fma_body
#ifdef VPERF_STABLE_LAYOUT
    .popsection
#endif

// float16 dot product with vfwmacc (Zvfh): float16 inputs, float32 lane sums, float32 result
    .globl  dot_f16_fwma
    .type   dot_f16_fwma, @function
dot_f16_fwma:
    vsetvli t0, zero, e32, m1, ta, ma
    vmv.v.i v4, 0
1:  beqz    a2, 2f
    vsetvli t0, a2, e16, mf2, tu, ma
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vfwmacc.vv v4, v0, v1
    slli    t1, t0, 1
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v31, v4, v31
    vfmv.f.s fa0, v31
    ret
    .size   dot_f16_fwma, . - dot_f16_fwma

#endif
// float16 dot product with Zvfhmin only: widen with vfwcvt.f.f.v, float32 vfmacc and ordered reduction; float32 result
    .globl  dot_f16_widen
    .type   dot_f16_widen, @function
dot_f16_widen:
    vsetvli t0, zero, e32, m1, ta, ma
    vmv.v.i v4, 0
1:  beqz    a2, 2f
    vsetvli t0, a2, e16, mf2, ta, ma
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vfwcvt.f.f.v v2, v0
    vfwcvt.f.f.v v3, v1
    vsetvli zero, t0, e32, m1, tu, ma
    vfmacc.vv v4, v2, v3
    slli    t1, t0, 1
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v31, v4, v31
    vfmv.f.s fa0, v31
    ret
    .size   dot_f16_widen, . - dot_f16_widen

// float32 to float16 bit pattern with vfncvt.f.f.w (Zvfhmin)
    .globl  f32_to_f16_sum
    .type   f32_to_f16_sum, @function
f32_to_f16_sum:
    vsetivli zero, 1, e32, m1, ta, ma
    vfmv.s.f v8, fa0
    vsetivli zero, 1, e16, mf2, ta, ma
    vfncvt.f.f.w v9, v8
    vmv.x.s a0, v9
    ret
    .size   f32_to_f16_sum, . - f32_to_f16_sum

#ifdef VPERF_STABLE_LAYOUT
    .section .vperf_kernels,"ax",@progbits
#endif

// Larger groups with exactly the original ordered multiply/reduce contract.
// No independent FP accumulator or unordered reduction is used here.
    .macro FP_ORDERED name, sew, shift, group, move
    .globl \name
    .type \name, @function
\name:
    \move fa0, zero
    beqz a2, 4f
    vsetvli t0, a2, e\sew, m\group, ta, ma
    vmv.s.x v24, zero
1:  vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vfmul.vv v16, v0, v8
    vfredosum.vs v24, v16, v24
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 3f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e\sew, m\group, ta, ma
    j 1b
3:  vfmv.f.s fa0, v24
4:  ret
    .size \name, . - \name
    .endm
    FP_ORDERED dot_f32_ord_m2, 32, 2, 2, fmv.w.x
    FP_ORDERED dot_f32_ord_m4, 32, 2, 4, fmv.w.x
    FP_ORDERED dot_f32_ord_m8, 32, 2, 8, fmv.w.x
    FP_ORDERED dot_f64_ord_m2, 64, 3, 2, fmv.d.x
    FP_ORDERED dot_f64_ord_m4, 64, 3, 4, fmv.d.x
    FP_ORDERED dot_f64_ord_m8, 64, 3, 8, fmv.d.x

// Explicitly reassociated variants: alternate two FMA lane sums, add the
// two lane vectors, then reduce the active lanes in order from +0. This is
// a separate numerical method from both dot_*_ord and the m1 FMA methods.
    .macro FP_ACC2 name, sew, shift, group, move, extract
    .globl \name
    .type \name, @function
\name:
    beqz a2, 5f
    vsetvli t0, a2, e\sew, m\group, tu, ma
    mv a3, t0
    vmv.v.i v16, 0
    vmv.v.i v24, 0
1:  vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vfmacc.vv v16, v0, v8
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 2f
    vsetvli t0, a2, e\sew, m\group, tu, ma
2:  vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vfmacc.vv v24, v0, v8
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e\sew, m\group, tu, ma
    j 1b
4:  vsetvli zero, a3, e\sew, m\group, ta, ma
    vfadd.vv v16, v16, v24
    vmv.s.x v0, zero
    vfredosum.vs v0, v16, v0
    \extract fa0, v0
    ret
5:  \move fa0, zero
    ret
    .size \name, . - \name
    .endm
    FP_ACC2 dot_f32_acc2_m2, 32, 2, 2, fmv.w.x, vfmv.f.s
    FP_ACC2 dot_f32_acc2_m4, 32, 2, 4, fmv.w.x, vfmv.f.s
    FP_ACC2 dot_f32_acc2_m8, 32, 2, 8, fmv.w.x, vfmv.f.s
    FP_ACC2 dot_f64_acc2_m2, 64, 3, 2, fmv.d.x, vfmv.f.s
    FP_ACC2 dot_f64_acc2_m4, 64, 3, 4, fmv.d.x, vfmv.f.s
    FP_ACC2 dot_f64_acc2_m8, 64, 3, 8, fmv.d.x, vfmv.f.s

#ifndef VT_NO_ZVFH
// Half variants return binary16 bits in a0. The arithmetic method is the
// same two-accumulator schedule as above, with half rounding at each step.
    .macro HALF_ACC2 group
    .globl dot_f16_acc2_m\group
    .type dot_f16_acc2_m\group, @function
dot_f16_acc2_m\group:
    beqz a2, 5f
    vsetvli t0, a2, e16, m\group, tu, ma
    mv a3, t0
    vmv.v.i v16, 0
    vmv.v.i v24, 0
1:  vle16.v v0, (a0)
    vle16.v v8, (a1)
    vfmacc.vv v16, v0, v8
    slli t1, t0, 1
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 2f
    vsetvli t0, a2, e16, m\group, tu, ma
2:  vle16.v v0, (a0)
    vle16.v v8, (a1)
    vfmacc.vv v24, v0, v8
    slli t1, t0, 1
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e16, m\group, tu, ma
    j 1b
4:  vsetvli zero, a3, e16, m\group, ta, ma
    vfadd.vv v16, v16, v24
    vmv.s.x v0, zero
    vfredosum.vs v0, v16, v0
    vmv.x.s a0, v0
    ret
5:  li a0, 0
    ret
    .size dot_f16_acc2_m\group, . - dot_f16_acc2_m\group
    .endm
    HALF_ACC2 2
    HALF_ACC2 4
    HALF_ACC2 8

// Widening fused half MAC: m4 inputs have two independent m8 FP32 sums.
    .macro HALF_WACC2 group, widegroup
    .globl dot_f16_wacc2_m\group
    .type dot_f16_wacc2_m\group, @function
dot_f16_wacc2_m\group:
    beqz a2, 5f
    vsetvli a3, a2, e16, m\group, tu, ma
    vsetvli zero, a3, e32, m\widegroup, ta, ma
    vmv.v.i v16, 0
    vmv.v.i v24, 0
    vsetvli t0, a3, e16, m\group, tu, ma
1:  vle16.v v0, (a0)
    vle16.v v8, (a1)
    vfwmacc.vv v16, v0, v8
    slli t1, t0, 1
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 2f
    vsetvli t0, a2, e16, m\group, tu, ma
2:  vle16.v v0, (a0)
    vle16.v v8, (a1)
    vfwmacc.vv v24, v0, v8
    slli t1, t0, 1
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e16, m\group, tu, ma
    j 1b
4:  vsetvli zero, a3, e32, m\widegroup, ta, ma
    vfadd.vv v16, v16, v24
    vmv.s.x v0, zero
    vfredosum.vs v0, v16, v0
    vfmv.f.s fa0, v0
    ret
5:  fmv.w.x fa0, zero
    ret
    .size dot_f16_wacc2_m\group, . - dot_f16_wacc2_m\group
    .endm
    HALF_WACC2 2, 4
    HALF_WACC2 4, 8
#endif

// Zvfhmin conversion variant. Four m8 groups at m4 exhaust the register file,
// so this method keeps one FP32 accumulator rather than spilling a second.
    .macro HALF_CONVERT group, widegroup
    .globl dot_f16_convert_m\group
    .type dot_f16_convert_m\group, @function
dot_f16_convert_m\group:
    beqz a2, 3f
    vsetvli a3, a2, e16, m\group, ta, ma
    vsetvli zero, a3, e32, m\widegroup, ta, ma
    vmv.v.i v24, 0
1:  vsetvli t0, a2, e16, m\group, ta, ma
    vle16.v v0, (a0)
    vle16.v v4, (a1)
    vfwcvt.f.f.v v8, v0
    vfwcvt.f.f.v v16, v4
    vsetvli zero, t0, e32, m\widegroup, tu, ma
    vfmacc.vv v24, v8, v16
    slli t1, t0, 1
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    bnez a2, 1b
    vsetvli zero, a3, e32, m\widegroup, ta, ma
    vmv.s.x v0, zero
    vfredosum.vs v0, v24, v0
    vfmv.f.s fa0, v0
    ret
3:  fmv.w.x fa0, zero
    ret
    .size dot_f16_convert_m\group, . - dot_f16_convert_m\group
    .endm
    HALF_CONVERT 2, 4
    HALF_CONVERT 4, 8
