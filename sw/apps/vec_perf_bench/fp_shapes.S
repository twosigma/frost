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

// Four-row tiled matrix multiply kernel with explicit register allocation.

#ifdef VSTR_STABLE_LAYOUT
    .section .vstr_early.fp,"ax",@progbits
#else
    .text
#endif
// Eight rows, eight columns, eight k steps. Each output retains k order.
// Use m2 at VLEN 128 so all eight columns fit in one strip without splitting k.
    .globl gemm_f32_tile4
    .type gemm_f32_tile4, @function
gemm_f32_tile4:
    csrr t0, vlenb
    li t1, 32
    li a3, 2
1:  li a4, 8
    li a5, 0
2:  bltu t0, t1, 4f
    vsetvli t2, a4, e32, m1, ta, ma
    j 5f
4:  vsetvli t2, a4, e32, m2, ta, ma
5:  vmv.v.i v8, 0
    vmv.v.i v10, 0
    vmv.v.i v12, 0
    vmv.v.i v14, 0
    add t3, a1, a5
    mv t4, a0
    li t5, 8
3:  vle32.v v0, (t3)
    flw ft0, 0(t4)
    flw ft1, 32(t4)
    flw ft2, 64(t4)
    flw ft3, 96(t4)
    vfmacc.vf v8, ft0, v0
    vfmacc.vf v10, ft1, v0
    vfmacc.vf v12, ft2, v0
    vfmacc.vf v14, ft3, v0
    addi t3, t3, 32
    addi t4, t4, 4
    addi t5, t5, -1
    bnez t5, 3b
    add t6, a2, a5
    vse32.v v8, (t6)
    addi t6, t6, 32
    vse32.v v10, (t6)
    addi t6, t6, 32
    vse32.v v12, (t6)
    addi t6, t6, 32
    vse32.v v14, (t6)
    slli t4, t2, 2
    add a5, a5, t4
    sub a4, a4, t2
    bnez a4, 2b
    addi a0, a0, 128
    addi a2, a2, 128
    addi a3, a3, -1
    bnez a3, 1b
    ret
    .size gemm_f32_tile4, .-gemm_f32_tile4
