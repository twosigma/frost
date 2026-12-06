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

// Streaming vector memory kernels: copies at m1 (single and two registers per
// iteration), m4 and m8, and an i32 add strip (two loads, an add and a store),
// with scalar references.

    .text

// void memcpy_m1_rvv(void *dst, const void *src, size_t n)
    .globl  memcpy_m1_rvv
    .type   memcpy_m1_rvv, @function
memcpy_m1_rvv:
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m1, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, t0
    sub     a2, a2, t0
    vse8.v  v0, (a0)
    add     a0, a0, t0
    bnez    a2, 1b
2:  ret
    .size   memcpy_m1_rvv, . - memcpy_m1_rvv

// void memcpy_m1x2_rvv(void *dst, const void *src, size_t n)
// Two registers per iteration: both loads, then both stores. n is a multiple
// of twice the register length.
    .globl  memcpy_m1x2_rvv
    .type   memcpy_m1x2_rvv, @function
memcpy_m1x2_rvv:
    beqz    a2, 2f
    vsetvli t0, zero, e8, m1, ta, ma
    slli    t1, t0, 1
1:  add     t2, a1, t0
    vle8.v  v0, (a1)
    vle8.v  v1, (t2)
    add     a1, a1, t1
    add     t2, a0, t0
    vse8.v  v0, (a0)
    vse8.v  v1, (t2)
    add     a0, a0, t1
    sub     a2, a2, t1
    bnez    a2, 1b
2:  ret
    .size   memcpy_m1x2_rvv, . - memcpy_m1x2_rvv

// void memcpy_m4_rvv(void *dst, const void *src, size_t n)
    .globl  memcpy_m4_rvv
    .type   memcpy_m4_rvv, @function
memcpy_m4_rvv:
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m4, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, t0
    sub     a2, a2, t0
    vse8.v  v0, (a0)
    add     a0, a0, t0
    bnez    a2, 1b
2:  ret
    .size   memcpy_m4_rvv, . - memcpy_m4_rvv

// void memcpy_m8_rvv(void *dst, const void *src, size_t n)
    .globl  memcpy_m8_rvv
    .type   memcpy_m8_rvv, @function
memcpy_m8_rvv:
    beqz    a2, 2f
1:  vsetvli t0, a2, e8, m8, ta, ma
    vle8.v  v0, (a1)
    add     a1, a1, t0
    sub     a2, a2, t0
    vse8.v  v0, (a0)
    add     a0, a0, t0
    bnez    a2, 1b
2:  ret
    .size   memcpy_m8_rvv, . - memcpy_m8_rvv

// void memcpy_scalar_asm(void *dst, const void *src, size_t n_bytes_mult8)
    .globl  memcpy_scalar_asm
    .type   memcpy_scalar_asm, @function
memcpy_scalar_asm:
    beqz    a2, 2f
1:  ld      t0, 0(a1)
    sd      t0, 0(a0)
    addi    a1, a1, 8
    addi    a0, a0, 8
    addi    a2, a2, -8
    bnez    a2, 1b
2:  ret
    .size   memcpy_scalar_asm, . - memcpy_scalar_asm

// void add_i32_rvv(int32_t *c, const int32_t *a, const int32_t *b, size_t n)
// The add strip: two loads, an add and a store per strip at e32, m1.
    .globl  add_i32_rvv
    .type   add_i32_rvv, @function
add_i32_rvv:
    beqz    a3, 2f
1:  vsetvli t0, a3, e32, m1, ta, ma
    vle32.v v0, (a1)
    vle32.v v1, (a2)
    vadd.vv v2, v0, v1
    vse32.v v2, (a0)
    slli    t1, t0, 2
    add     a1, a1, t1
    add     a2, a2, t1
    add     a0, a0, t1
    sub     a3, a3, t0
    bnez    a3, 1b
2:  ret
    .size   add_i32_rvv, . - add_i32_rvv

// void add_i32_scalar_asm(int32_t *c, const int32_t *a, const int32_t *b, size_t n)
    .globl  add_i32_scalar_asm
    .type   add_i32_scalar_asm, @function
add_i32_scalar_asm:
    beqz    a3, 2f
1:  lw      t0, 0(a1)
    lw      t1, 0(a2)
    addw    t0, t0, t1
    sw      t0, 0(a0)
    addi    a1, a1, 4
    addi    a2, a2, 4
    addi    a0, a0, 4
    addi    a3, a3, -1
    bnez    a3, 1b
2:  ret
    .size   add_i32_scalar_asm, . - add_i32_scalar_asm
