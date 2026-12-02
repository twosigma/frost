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

// Four-row floating-point kernels with explicit register allocation.

    .text
// Eight rows, eight columns, eight k steps. Each output retains k order.
    .globl gemm_f32_tile4
    .type gemm_f32_tile4, @function
gemm_f32_tile4:
    li a3, 2
1:  li a4, 8
    li a5, 0
2:  vsetvli t0, a4, e32, m1, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v9, 0
    vmv.v.i v10, 0
    vmv.v.i v11, 0
    add t1, a1, a5
    mv t2, a0
    li t3, 8
3:  vle32.v v0, (t1)
    flw ft0, 0(t2)
    flw ft1, 32(t2)
    flw ft2, 64(t2)
    flw ft3, 96(t2)
    vfmacc.vf v8, ft0, v0
    vfmacc.vf v9, ft1, v0
    vfmacc.vf v10, ft2, v0
    vfmacc.vf v11, ft3, v0
    addi t1, t1, 32
    addi t2, t2, 4
    addi t3, t3, -1
    bnez t3, 3b
    add t5, a2, a5
    vse32.v v8, (t5)
    addi t5, t5, 32
    vse32.v v9, (t5)
    addi t5, t5, 32
    vse32.v v10, (t5)
    addi t5, t5, 32
    vse32.v v11, (t5)
    slli t4, t0, 2
    add a5, a5, t4
    sub a4, a4, t0
    bnez a4, 2b
    addi a0, a0, 128
    addi a2, a2, 128
    addi a3, a3, -1
    bnez a3, 1b
    ret
    .size gemm_f32_tile4, .-gemm_f32_tile4

// Eight rows of n elements. Preserve the original lane FMA sequence and
// final ordered lane sum, including zero lanes and an undisturbed tail.
    .globl gemv_f32_tile4
    .type gemv_f32_tile4, @function
gemv_f32_tile4:
    slli a4, a3, 2
    li a5, 2
1:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v9, 0
    vmv.v.i v10, 0
    vmv.v.i v11, 0
    mv a6, a3
    mv t1, a0
    mv t2, a1
    beqz a6, 3f
2:  vsetvli t0, a6, e32, m1, tu, ma
    vle32.v v0, (t2)
    vle32.v v1, (t1)
    add t3, t1, a4
    vle32.v v2, (t3)
    add t3, t3, a4
    vle32.v v3, (t3)
    add t3, t3, a4
    vle32.v v4, (t3)
    vfmacc.vv v8, v1, v0
    vfmacc.vv v9, v2, v0
    vfmacc.vv v10, v3, v0
    vfmacc.vv v11, v4, v0
    slli t4, t0, 2
    add t1, t1, t4
    add t2, t2, t4
    sub a6, a6, t0
    bnez a6, 2b
3:  vsetvli t0, zero, e32, m1, ta, ma
    vmv.s.x v31, zero
    vfredosum.vs v8, v8, v31
    vfredosum.vs v9, v9, v31
    vfredosum.vs v10, v10, v31
    vfredosum.vs v11, v11, v31
    vfmv.f.s ft0, v8
    vfmv.f.s ft1, v9
    vfmv.f.s ft2, v10
    vfmv.f.s ft3, v11
    fsw ft0, 0(a2)
    fsw ft1, 4(a2)
    fsw ft2, 8(a2)
    fsw ft3, 12(a2)
    slli t4, a4, 2
    add a0, a0, t4
    addi a2, a2, 16
    addi a5, a5, -1
    bnez a5, 1b
    ret
    .size gemv_f32_tile4, .-gemv_f32_tile4
