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

// RV64V with Zba, hard-float ABI. These functions leave frm unchanged.
// The two reductions use +0 as their first addend. Round the products
// in a dot before adding them to maintain scalar expression order.
    .text
    .macro reduction name, dot
    .p2align 2
    .globl  \name
    .type   \name, @function
\name:
    .if !\dot
    mv      a2, a1
    .endif
    li      t0, 24
    bgeu    a2, t0, .Lwide\@
    fmv.w.x fa0, zero
    beqz    a2, .Ldone\@
1:  flw     ft0, (a0)
    .if \dot
    flw     ft1, (a1)
    addi    a1, a1, 4
    fmul.s  ft0, ft0, ft1
    .endif
    addi    a0, a0, 4
    addi    a2, a2, -1
    fadd.s  fa0, fa0, ft0
    bnez    a2, 1b
    ret
.Lwide\@:
    vsetvli t0, a2, e32, m4, ta, ma
    vmv.s.x v16, zero
2:  vle32.v v0, (a0)
    .if \dot
    vle32.v v8, (a1)
    sh2add  a1, t0, a1
    vfmul.vv v0, v0, v8
    .endif
    sub     a2, a2, t0
    sh2add  a0, t0, a0
    vfredosum.vs v16, v0, v16
    bgeu    a2, t0, 2b
    beqz    a2, 3f
    vsetvli t0, a2, e32, m4, ta, ma
    j       2b
3:  vfmv.f.s fa0, v16
.Ldone\@:
    ret
    .size   \name, . - \name
    .endm
    reduction rvv_dot_f32, 1
    reduction rvv_sum_f32, 0
    .purgem reduction

    .p2align 2
    .globl  rvv_axpy_f32
    .type   rvv_axpy_f32, @function
rvv_axpy_f32:
    li      t0, 24
    bgeu    a3, t0, .Laxpy_set
    beqz    a3, .Laxpy_done
1:  flw     ft0, (a1)
    flw     ft1, (a2)
    addi    a1, a1, 4
    addi    a2, a2, 4
    fmadd.s ft2, fa0, ft0, ft1
    addi    a3, a3, -1
    fsw     ft2, (a0)
    addi    a0, a0, 4
    bnez    a3, 1b
    ret
.Laxpy_set:
    li      t0, 256
    bltu    a3, t0, 2f
    vsetvli t0, a3, e32, m8, ta, ma
    j       3f
2:  vsetvli t0, a3, e32, m4, ta, ma
3:  slli    t1, t0, 1
    bltu    a3, t1, .Laxpy_one
    // Load two independent strips. Both source pairs are in registers
    // before the stores, including when out equals either input.
.Laxpy_pair:
    vle32.v v0, (a1)
    sh2add  a1, t0, a1
    vle32.v v8, (a2)
    sh2add  a2, t0, a2
    vle32.v v16, (a1)
    sh2add  a1, t0, a1
    vfmacc.vf v8, fa0, v0
    vle32.v v24, (a2)
    sh2add  a2, t0, a2
    vse32.v v8, (a0)
    sh2add  a0, t0, a0
    vfmacc.vf v24, fa0, v16
    sub     a3, a3, t1
    vse32.v v24, (a0)
    sh2add  a0, t0, a0
    bgeu    a3, t1, .Laxpy_pair
    bltu    a3, t0, .Laxpy_tail
.Laxpy_one:
    vle32.v v0, (a1)
    sh2add  a1, t0, a1
    vle32.v v8, (a2)
    sh2add  a2, t0, a2
    vfmacc.vf v8, fa0, v0
    sub     a3, a3, t0
    vse32.v v8, (a0)
    sh2add  a0, t0, a0
.Laxpy_tail:
    bnez    a3, .Laxpy_set
.Laxpy_done:
    ret
    .size   rvv_axpy_f32, . - rvv_axpy_f32
