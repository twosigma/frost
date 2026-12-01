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

// Integer dot products at 8, 16, 32 and 64 bits for any VLEN, each strip-mined
// with vsetvli: a0 = a, a1 = b, a2 = n elements, result in a0.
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

// uint8 x uint8 into uint32
    .globl  dot_u8
    .type   dot_u8, @function
dot_u8:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m1, ta, ma
    vle8.v v0, (a0)
    vle8.v v1, (a1)
    vwmulu.vv v2, v0, v1
    vsetvli zero, t0, e16, m2, ta, ma
    vwredsumu.vs v31, v2, v31
    slli    t1, t0, 0
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e32, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_u8, . - dot_u8

// int8 (a) x uint8 (b) into int32
    .globl  dot_su8
    .type   dot_su8, @function
dot_su8:
    vsetivli zero, 1, e32, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m1, ta, ma
    vle8.v v0, (a0)
    vle8.v v1, (a1)
    vwmulsu.vv v2, v0, v1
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
    .size   dot_su8, . - dot_su8

// int16 x int16 into int64
    .globl  dot_i16
    .type   dot_i16, @function
dot_i16:
    beqz    a2, .Li16_zero
    vsetvli t0, zero, e16, m1, ta, ma
    vmv.v.i v31, 0
    bgeu    a2, t0, .Li16_first
    vsetvli t0, a2, e16, m1, ta, ma
.Li16_first:
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vwmul.vv v4, v0, v1
    slli    t1, t0, 1
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bltu    a2, t0, .Li16_single
    // Two full m1 strips occupy adjacent m2 product groups, forming m4.
    vle16.v v0, (a0)
    vle16.v v1, (a1)
    vwmul.vv v6, v0, v1
    sub     a2, a2, t0
    slli    t2, t0, 1
    vsetvli zero, t2, e32, m4, ta, ma
    vwredsum.vs v31, v4, v31
    beqz    a2, .Li16_done
    add     a0, a0, t1
    add     a1, a1, t1
    j       .Li16_next
.Li16_single:
    vsetvli zero, t0, e32, m2, ta, ma
    vwredsum.vs v31, v4, v31
    beqz    a2, .Li16_done
.Li16_next:
    bgeu    a2, t0, .Li16_retype
    mv      t0, a2
.Li16_retype:
    vsetvli zero, t0, e16, m1, ta, ma
    j       .Li16_first
.Li16_done:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
.Li16_zero:
    li a0, 0
    ret
    // Keep downstream code placement stable while changing this loop.
    .org dot_i16 + 120, 0
    .size   dot_i16, . - dot_i16

// int32 dot product into int64: vwmul then vredsum at e64
    .globl  dot_i32
    .type   dot_i32, @function
dot_i32:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e32, m1, ta, ma
    vle32.v v0, (a0)
    vle32.v v1, (a1)
    vwmul.vv v2, v0, v1
    vsetvli zero, t0, e64, m2, ta, ma
    vredsum.vs v31, v2, v31
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_i32, . - dot_i32

// int64 dot product, wraps modulo 2^64: vmul then vredsum
    .globl  dot_i64
    .type   dot_i64, @function
dot_i64:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
    beqz    a2, 2f
1:  vsetvli t0, a2, e64, m1, ta, ma
    vle64.v v0, (a0)
    vle64.v v1, (a1)
    vmul.vv v2, v0, v1
    vredsum.vs v31, v2, v31
    slli    t1, t0, 3
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_i64, . - dot_i64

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

// int32 dot product, per-lane vmacc, wraps modulo 2^32
    .globl  dot_i32_vmacc
    .type   dot_i32_vmacc, @function
dot_i32_vmacc:
    vsetvli t0, zero, e32, m1, ta, ma
    vmv.v.i v4, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e32, m1, tu, ma
    vle32.v v0, (a0)
    vle32.v v1, (a1)
    vmacc.vv v4, v0, v1
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v4, v31
    vmv.x.s a0, v31
    ret
    .size   dot_i32_vmacc, . - dot_i32_vmacc

// int64 dot product, per-lane vmacc, wraps modulo 2^64
    .globl  dot_i64_vmacc
    .type   dot_i64_vmacc, @function
dot_i64_vmacc:
    vsetvli t0, zero, e64, m1, ta, ma
    vmv.v.i v4, 0
    beqz    a2, 2f
1:  vsetvli t0, a2, e64, m1, tu, ma
    vle64.v v0, (a0)
    vle64.v v1, (a1)
    vmacc.vv v4, v0, v1
    slli    t1, t0, 3
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    bnez    a2, 1b
2:  vsetvli t0, zero, e64, m1, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v4, v31
    vmv.x.s a0, v31
    ret
    .size   dot_i64_vmacc, . - dot_i64_vmacc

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

// Two lane accumulators, modulo 2^SEW. Configure once for full strips, then
// shrink only for the final tail. Reduce only the initialized active lanes.
    .macro DOT_ACC2 name, sew, shift, group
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
    vmacc.vv v16, v0, v8
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 2f
    vsetvli t0, a2, e\sew, m\group, tu, ma
2:  vle\sew\().v v0, (a0)
    vle\sew\().v v8, (a1)
    vmacc.vv v24, v0, v8
    slli t1, t0, \shift
    add a0, a0, t1
    add a1, a1, t1
    sub a2, a2, t0
    beqz a2, 4f
    bgeu a2, t0, 1b
    vsetvli t0, a2, e\sew, m\group, tu, ma
    j 1b
4:  vsetvli zero, a3, e\sew, m\group, ta, ma
    vadd.vv v16, v16, v24
    vmv.s.x v0, zero
    vredsum.vs v0, v16, v0
    vmv.x.s a0, v0
    ret
5:  li a0, 0
    ret
    .size \name, . - \name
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
