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

// Original benchmark code slots retain the addresses of the other kernels.

// int memcmp_rvv_layout(const void *a, const void *b, size_t n)
    .globl  memcmp_rvv_layout
    .type   memcmp_rvv_layout, @function
memcmp_rvv_layout:
    beqz    a2, 3f
1:  vsetvli t0, a2, e8, m8, ta, ma
    vle8.v  v0, (a0)
    vle8.v  v8, (a1)
    vmsne.vv v16, v0, v8
    vfirst.m t1, v16
    bgez    t1, 2f
    add     a0, a0, t0
    add     a1, a1, t0
    sub     a2, a2, t0
    bnez    a2, 1b
3:  li      a0, 0
    ret
2:  add     a0, a0, t1
    add     a1, a1, t1
    lbu     t2, 0(a0)
    lbu     t3, 0(a1)
    sub     a0, t2, t3
    ret
    .size   memcmp_rvv_layout, . - memcmp_rvv_layout

// size_t strlen_rvv_layout(const char *s)
    .globl  strlen_rvv_layout
    .type   strlen_rvv_layout, @function
strlen_rvv_layout:
    mv      a3, a0
1:  vsetvli t0, zero, e8, m8, ta, ma
    vle8ff.v v8, (a3)
    csrr    t1, vl
    vmseq.vi v0, v8, 0
    vfirst.m t2, v0
    bgez    t2, 2f
    add     a3, a3, t1
    j       1b
2:  add     a3, a3, t2
    sub     a0, a3, a0
    ret
    .size   strlen_rvv_layout, . - strlen_rvv_layout

// char *strchr_rvv_layout(const char *s, int c): NULL when the NUL comes first.
    .globl  strchr_rvv_layout
    .type   strchr_rvv_layout, @function
strchr_rvv_layout:
1:  vsetvli t0, zero, e8, m8, ta, ma
    vle8ff.v v8, (a0)
    csrr    t1, vl
    vmseq.vx v16, v8, a1
    vmseq.vi v17, v8, 0
    vmor.mm v18, v16, v17
    vfirst.m t2, v18
    bgez    t2, 2f
    add     a0, a0, t1
    j       1b
2:  add     a0, a0, t2
    lbu     t3, 0(a0)
    andi    t4, a1, 0xff
    beq     t3, t4, 3f
    li      a0, 0
3:  ret
    .size   strchr_rvv_layout, . - strchr_rvv_layout

// char *strcpy_rvv_layout(char *dst, const char *src)
    .globl  strcpy_rvv_layout
    .type   strcpy_rvv_layout, @function
strcpy_rvv_layout:
    mv      a3, a0
1:  vsetvli t0, zero, e8, m8, ta, ma
    vle8ff.v v8, (a1)
    csrr    t1, vl
    vmseq.vi v16, v8, 0
    vfirst.m t2, v16
    bgez    t2, 2f
    vse8.v  v8, (a3)
    add     a1, a1, t1
    add     a3, a3, t1
    j       1b
2:  addi    t2, t2, 1               // copy through the NUL
    vsetvli zero, t2, e8, m8, ta, ma
    vse8.v  v8, (a3)
    ret
    .size   strcpy_rvv_layout, . - strcpy_rvv_layout
