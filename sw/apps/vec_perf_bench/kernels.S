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

// Vector microbenchmark kernels for measuring engine throughput, latency,
// overlap, scalar transfer cost, i32 dot product, and m1 memcpy.

    .text

// Helper macro: repeat a single instruction 16 times
.macro REP16 insn:vararg
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
.endm

// Helper macro: repeat a single instruction 8 times
.macro REP8 insn:vararg
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
    \insn
.endm

// The first eight bytes hold the original scalar result. Save every
// active destination after the second counter read, starting at byte 8.
.macro STORE4 reg, ptr=a1
    addi    \ptr, \ptr, 16
    vse32.v \reg, (\ptr)
.endm

// uint64_t bench_vadd_m1_vl4(unsigned iters, struct probe_result *out)
// Runs 16 * iters dependent vadd.vv at e32, m1, vl=4. Returns elapsed cycles.
    .globl  bench_vadd_m1_vl4
    .type   bench_vadd_m1_vl4, @function
bench_vadd_m1_vl4:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v16, 1
    csrr    t1, cycle
1:  REP16   vadd.vv v8, v8, v16
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v8
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v8, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vadd_m1_vl4, . - bench_vadd_m1_vl4

// uint64_t bench_vadd_m4_vl4(unsigned iters, struct probe_result *out)
// Runs 16 * iters dependent vadd.vv at e32, m4, vl=4. Returns elapsed cycles.
    .globl  bench_vadd_m4_vl4
    .type   bench_vadd_m4_vl4, @function
bench_vadd_m4_vl4:
    vsetivli zero, 4, e32, m4, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v16, 1
    csrr    t1, cycle
1:  REP16   vadd.vv v8, v8, v16
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v8
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v8, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vadd_m4_vl4, . - bench_vadd_m4_vl4

// uint64_t bench_vadd_m8_vl4(unsigned iters, struct probe_result *out)
// Runs 16 * iters dependent vadd.vv at e32, m8, vl=4. Returns elapsed cycles.
    .globl  bench_vadd_m8_vl4
    .type   bench_vadd_m8_vl4, @function
bench_vadd_m8_vl4:
    vsetivli zero, 4, e32, m8, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v16, 1
    csrr    t1, cycle
1:  REP16   vadd.vv v8, v8, v16
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v8
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v8, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vadd_m8_vl4, . - bench_vadd_m8_vl4

// uint64_t bench_vadd_indep(unsigned iters, struct probe_result *out)
// Runs 16 * iters independent vadd.vv at e32, m1, vl=4 across 8 distinct
// destinations (v1..v8). Returns elapsed cycles.
    .globl  bench_vadd_indep
    .type   bench_vadd_indep, @function
bench_vadd_indep:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v9, 3
    vmv.v.i v10, 4
    .irp    reg, v1,v2,v3,v4,v5,v6,v7,v8
    vmv.v.i \reg, -1
    .endr
    csrr    t1, cycle
1:  vadd.vv v1, v9, v10
    vadd.vv v2, v9, v10
    vadd.vv v3, v9, v10
    vadd.vv v4, v9, v10
    vadd.vv v5, v9, v10
    vadd.vv v6, v9, v10
    vadd.vv v7, v9, v10
    vadd.vv v8, v9, v10
    vadd.vv v1, v9, v10
    vadd.vv v2, v9, v10
    vadd.vv v3, v9, v10
    vadd.vv v4, v9, v10
    vadd.vv v5, v9, v10
    vadd.vv v6, v9, v10
    vadd.vv v7, v9, v10
    vadd.vv v8, v9, v10
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v8
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v1, (a1)
    STORE4  v2
    STORE4  v3
    STORE4  v4
    STORE4  v5
    STORE4  v6
    STORE4  v7
    STORE4  v8
    sub     a0, t2, t1
    ret
    .size   bench_vadd_indep, . - bench_vadd_indep

// uint64_t bench_vadd_dep(unsigned iters, struct probe_result *out)
// Runs 16 * iters dependent vadd.vv at e32, m1, vl=4 (RAW chain on v1).
    .globl  bench_vadd_dep
    .type   bench_vadd_dep, @function
bench_vadd_dep:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 0
    vmv.v.i v9, 1
    csrr    t1, cycle
1:  REP16   vadd.vv v1, v1, v9
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v1
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v1, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vadd_dep, . - bench_vadd_dep

// uint64_t bench_vadd_vmu_overlap(unsigned iters, const int32_t *src, struct probe_result *out)
// Runs iters iterations of: one vle32.v into v0 followed by two independent
// vadd.vv on v4 and v7 (reading v5, v6). Measures engine+VMU overlap.
    .globl  bench_vadd_vmu_overlap
    .type   bench_vadd_vmu_overlap, @function
bench_vadd_vmu_overlap:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v4, 0
    vmv.v.i v5, 2
    vmv.v.i v6, 3
    vmv.v.i v7, 0
    vmv.v.i v0, -1
    csrr    t1, cycle
1:  vle32.v v0, (a1)
    vadd.vv v4, v5, v6
    vadd.vv v7, v5, v6
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v4
    sd      t0, 0(a2)
    addi    a2, a2, 8
    vse32.v v4, (a2)
    STORE4  v7, a2
    STORE4  v0, a2
    sub     a0, t2, t1
    ret
    .size   bench_vadd_vmu_overlap, . - bench_vadd_vmu_overlap

// uint64_t bench_vwmacc_vl4(unsigned iters, struct probe_result *out)
// Runs 8 * iters 4-element vwmacc.vv at e32, m1, vl=4 (accumulating into e64 v4..v5).
    .globl  bench_vwmacc_vl4
    .type   bench_vwmacc_vl4, @function
bench_vwmacc_vl4:
    vsetivli zero, 4, e64, m2, ta, ma
    vmv.v.i v4, 0
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 3
    vmv.v.i v2, 5
    csrr    t1, cycle
1:  REP8    vwmacc.vv v4, v1, v2
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vsetivli zero, 4, e64, m2, ta, ma
    vmv.x.s t0, v4
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse64.v v4, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vwmacc_vl4, . - bench_vwmacc_vl4

// uint64_t bench_vwmul_vl4(unsigned iters, struct probe_result *out)
// Runs 8 * iters 4-element vwmul.vv at e32, m1, vl=4.
    .globl  bench_vwmul_vl4
    .type   bench_vwmul_vl4, @function
bench_vwmul_vl4:
    vsetivli zero, 4, e64, m2, ta, ma
    vmv.v.i v4, -1
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 3
    vmv.v.i v2, 7
    csrr    t1, cycle
1:  REP8    vwmul.vv v4, v1, v2
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vsetivli zero, 4, e64, m2, ta, ma
    vmv.x.s t0, v4
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse64.v v4, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vwmul_vl4, . - bench_vwmul_vl4

// uint64_t bench_vmacc_vl4(unsigned iters, struct probe_result *out)
// Runs 8 * iters 4-element vmacc.vv at e32, m1, vl=4.
    .globl  bench_vmacc_vl4
    .type   bench_vmacc_vl4, @function
bench_vmacc_vl4:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v4, 0
    vmv.v.i v1, 3
    vmv.v.i v2, 5
    csrr    t1, cycle
1:  REP8    vmacc.vv v4, v1, v2
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v4
    sd      t0, 0(a1)
    addi    a1, a1, 8
    vse32.v v4, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vmacc_vl4, . - bench_vmacc_vl4

// uint64_t bench_vredsum_vl4(unsigned iters, struct probe_result *out)
// Runs 8 * iters 4-element vredsum.vs at e32, m1, vl=4.
    .globl  bench_vredsum_vl4
    .type   bench_vredsum_vl4, @function
bench_vredsum_vl4:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 2
    vmv.s.x v3, zero
    csrr    t1, cycle
1:  REP8    vredsum.vs v3, v1, v3
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v3
    sd      t0, 0(a1)
    sub     a0, t2, t1
    ret
    .size   bench_vredsum_vl4, . - bench_vredsum_vl4

// uint64_t bench_vredsum_e64_vl4(unsigned iters, struct probe_result *out)
// Runs 8 * iters 4-element vredsum.vs at e64, m2, vl=4 (the dot_i32 reduction).
    .globl  bench_vredsum_e64_vl4
    .type   bench_vredsum_e64_vl4, @function
bench_vredsum_e64_vl4:
    vsetivli zero, 4, e64, m2, ta, ma
    vmv.v.i v4, 2
    vmv.s.x v31, zero
    csrr    t1, cycle
1:  REP8    vredsum.vs v31, v4, v31
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    vmv.x.s t0, v31
    sd      t0, 0(a1)
    sub     a0, t2, t1
    ret
    .size   bench_vredsum_e64_vl4, . - bench_vredsum_e64_vl4

// uint64_t bench_vmv_xs_idle(unsigned iters, struct probe_result *out)
// Runs 8 * iters back-to-back vmv.x.s + dependent scalar add with backend idle.
    .globl  bench_vmv_xs_idle
    .type   bench_vmv_xs_idle, @function
bench_vmv_xs_idle:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 5
    li      t3, 0
    csrr    t1, cycle
1:  vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    vmv.x.s t0, v1
    add     t3, t3, t0
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    sd      t3, 0(a1)
    sub     a0, t2, t1
    ret
    .size   bench_vmv_xs_idle, . - bench_vmv_xs_idle

// uint64_t bench_vmv_xs_behind_vec(unsigned iters, struct probe_result *out)
// Measures vmv.x.s reading independent v1 behind an unrelated multi-group vadd
// writing v8..v11 (m4, vl=16 at e32), plus scalar work consuming t0.
    .globl  bench_vmv_xs_behind_vec
    .type   bench_vmv_xs_behind_vec, @function
bench_vmv_xs_behind_vec:
    vsetivli zero, 4, e32, m1, ta, ma
    vmv.v.i v1, 7
    vsetivli zero, 16, e32, m4, ta, ma
    vmv.v.i v8, 0
    vmv.v.i v16, 1
    li      t3, 0
    csrr    t1, cycle
1:  vadd.vv v8, v8, v16
    vmv.x.s t0, v1
    add     t3, t3, t0
    addi    a0, a0, -1
    bnez    a0, 1b
    csrr    t2, cycle
    sd      t3, 0(a1)
    addi    a1, a1, 8
    vse32.v v8, (a1)
    sub     a0, t2, t1
    ret
    .size   bench_vmv_xs_behind_vec, . - bench_vmv_xs_behind_vec

// int64_t dot_i32_scalar_asm(const int32_t *a, const int32_t *b, size_t n)
    .globl  dot_i32_scalar_asm
    .type   dot_i32_scalar_asm, @function
dot_i32_scalar_asm:
    li      t0, 0
    beqz    a2, 2f
1:  lw      t1, 0(a0)
    lw      t2, 0(a1)
    mul     t1, t1, t2
    add     t0, t0, t1
    addi    a0, a0, 4
    addi    a1, a1, 4
    addi    a2, a2, -1
    bnez    a2, 1b
2:  mv      a0, t0
    ret
    .size   dot_i32_scalar_asm, . - dot_i32_scalar_asm

// int64_t dot_i32_rvv_vwmacc(const int32_t *a, const int32_t *b, size_t n)
// Clear and reduce all e64,m8 lanes regardless of entry VL or final strip
// length. The e32,m4 MAC leaves earlier partial sums above a short tail intact.
    .globl  dot_i32_rvv_vwmacc
    .type   dot_i32_rvv_vwmacc, @function
dot_i32_rvv_vwmacc:
    vsetvli t0, zero, e64, m8, ta, ma
    vmv.v.i v16, 0
1:  beqz    a2, 2f
    vsetvli t0, a2, e32, m4, tu, ma
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    vwmacc.vv v16, v0, v8
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetvli t0, zero, e64, m8, ta, ma
    vmv.s.x v31, zero
    vredsum.vs v31, v16, v31
    vmv.x.s a0, v31
    ret
    .size   dot_i32_rvv_vwmacc, . - dot_i32_rvv_vwmacc

// int64_t dot_i32_rvv_vwmul(const int32_t *a, const int32_t *b, size_t n)
// Same shape as sw/apps/vec_dot_int/dot_rvv.S: vwmul + vredsum per strip.
    .globl  dot_i32_rvv_vwmul
    .type   dot_i32_rvv_vwmul, @function
dot_i32_rvv_vwmul:
    vsetivli zero, 1, e64, m1, ta, ma
    vmv.s.x v31, zero
1:  beqz    a2, 2f
    vsetvli t0, a2, e32, m4, ta, ma
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    vwmul.vv v16, v0, v8
    vsetvli zero, t0, e64, m8, ta, ma
    vredsum.vs v31, v16, v31
    slli    t1, t0, 2
    add     a0, a0, t1
    add     a1, a1, t1
    sub     a2, a2, t0
    j       1b
2:  vsetivli zero, 1, e64, m1, ta, ma
    vmv.x.s a0, v31
    ret
    .size   dot_i32_rvv_vwmul, . - dot_i32_rvv_vwmul

// int32_t dot_i32_rvv_vmacc(const int32_t *a, const int32_t *b, size_t n)
// Matches dot_i32_vmacc in sw/apps/vec_dot_int/dot_rvv.S: m8 vmacc per strip.
    .globl  dot_i32_rvv_vmacc
    .type   dot_i32_rvv_vmacc, @function
dot_i32_rvv_vmacc:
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
    .size   dot_i32_rvv_vmacc, . - dot_i32_rvv_vmacc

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

// void popcount_u64_rvv(uint64_t *dst, const uint64_t *src, size_t n)
    .globl  popcount_u64_rvv
    .type   popcount_u64_rvv, @function
popcount_u64_rvv:
    beqz    a2, 2f
1:  vsetvli t0, a2, e64, m1, ta, ma
    vle64.v v8, (a1)
    vcpop.v v8, v8
    vse64.v v8, (a0)
    sub     a2, a2, t0
    slli    t1, t0, 3
    add     a1, a1, t1
    add     a0, a0, t1
    bnez    a2, 1b
2:  ret
    .size   popcount_u64_rvv, . - popcount_u64_rvv

#ifdef VSTR_STABLE_LAYOUT
    .section .vperf_short,"ax",@progbits

// At Zvl128b or wider, e32/m8 always holds 32 elements. Load both halves
// into disjoint groups so the first reduction can run during the second load.
    .p2align 4
    .globl  sum_v
    .type   sum_v, @function
sum_v:
    li      a2, 32
    vsetvli zero, a2, e32, m8, ta, ma
    la      a0, vperf_a32
    vle32.v v8, (a0)
    addi    a0, a0, 128
    vle32.v v16, (a0)
    vmv.s.x v1, zero
    vredsum.vs v1, v8, v1
    vredsum.vs v1, v16, v1
    vmv.x.s a0, v1
    sw      a0, vperf_output, a1
    ret
    .size   sum_v, . - sum_v

    .p2align 4
    .globl  max_v
    .type   max_v, @function
max_v:
    li      a2, 32
    vsetvli zero, a2, e32, m8, ta, ma
    la      a0, vperf_a32
    vle32.v v8, (a0)
    addi    a0, a0, 128
    vle32.v v16, (a0)
    // max(x, x) = x, so the first input also supplies the signed seed.
    vredmax.vs v1, v8, v8
    vredmax.vs v1, v16, v1
    vmv.x.s a0, v1
    sw      a0, vperf_output, a1
    ret
    .size   max_v, . - max_v

// The destination is 64-byte aligned. Handle an aligned 256-byte prefix with
// unrolled doubleword stores before vector admission, matching the medium-size
// prefix in memcmp_rvv_bulk, and tail-call memset_rvv for any remaining bytes
// or shorter lengths.
    .p2align 4
    .globl  set_v
    .type   set_v, @function
set_v:
    ld      a2, vstr_length
    la      a0, vstr_output
    li      a1, 0x37
    li      a4, 256
    bltu    a2, a4, 1f
    li      a5, 0x37373737
    slli    a4, a5, 32
    or      a5, a5, a4
    .irp off, 0, 8, 16, 24, 32, 40, 48, 56, 64, 72, 80, 88, 96, 104, 112, 120, 128, 136, 144, 152, 160, 168, 176, 184, 192, 200, 208, 216, 224, 232, 240, 248
    sd      a5, \off(a0)
    .endr
    addi    a2, a2, -256
    beqz    a2, 2f
    addi    a0, a0, 256
1:  tail    memset_rvv
2:  ret
    .size   set_v, . - set_v

// e32/m8 selects 32 words at VLEN=128 (two strips with disjoint groups
// v8 and v16) and all 64 words in a single strip at VLEN>=256.
    .p2align 4
    .globl  stride_v
    .type   stride_v, @function
stride_v:
    li      a3, 64
    vsetvli a4, a3, e32, m8, ta, ma
    la      a0, vperf_a32
    la      a1, vperf_output
    li      a2, 8
    vlse32.v v8, (a0), a2
    vse32.v v8, (a1)
    sub     a3, a3, a4
    bnez    a3, 1f
    ret
1:  sh3add  a0, a4, a0
    sh2add  a1, a4, a1
    vlse32.v v16, (a0), a2
    vse32.v v16, (a1)
    ret
    .size   stride_v, . - stride_v

// At Zvl128b or wider, e16/m8 holds all 64 int16 elements in a single strip.
// Zero-extend the low 16 bits to match uint16_t wrapping arithmetic.
    .p2align 4
    .globl  mac_i16_v
    .type   mac_i16_v, @function
mac_i16_v:
    li      a2, 64
    vsetvli zero, a2, e16, m8, ta, ma
    la      a0, vperf_a16
    la      a1, vperf_b16
    vle16.v v8, (a0)
    vle16.v v16, (a1)
    vmul.vv v8, v8, v16
    vmv.s.x v1, zero
    vredsum.vs v1, v8, v1
    vmv.x.s a0, v1
    zext.h  a0, a0
    sd      a0, vperf_output, a1
    ret
    .size   mac_i16_v, . - mac_i16_v

    // The input and output arrays have 64 elements each. Issue one
    // contiguous group before starting independent scalar loads and FMAs.
    .balign 16
    .globl  daxpy_v
    .type   daxpy_v, @function
daxpy_v:
    li      t0, 0x3fe8000000000000
    fmv.d.x ft0, t0
    la      a0, vperf_ad
    la      a1, vperf_bd
    la      a2, vperf_output
    vsetivli zero, 16, e64, m8, ta, ma
    vle64.v v0, (a0)
    vle64.v v8, (a1)
    vfmacc.vf v8, ft0, v0
    vse64.v v8, (a2)
    .macro  axpy_pair off
    fld     ft1, \off(a0)
    fld     ft2, \off(a1)
    fld     ft3, (\off+8)(a0)
    fld     ft4, (\off+8)(a1)
    fmadd.d ft1, ft1, ft0, ft2
    fmadd.d ft3, ft3, ft0, ft4
    fsd     ft1, \off(a2)
    fsd     ft3, (\off+8)(a2)
    .endm
    // Leave a line clear of the vector prefix. Return to the first
    // scalar words after the vector store has had time to complete.
    .irp    off, 256, 272, 288, 304, 320, 336, 352, 368
    axpy_pair \off
    .endr
    .irp    off, 384, 400, 416, 432, 448, 464, 480, 496
    axpy_pair \off
    .endr
    .irp    off, 128, 144, 160, 176, 192, 208, 224, 240
    axpy_pair \off
    .endr
    .purgem axpy_pair
    ret
    .size   daxpy_v, . - daxpy_v

    // Use four, two or one e64/m8 groups. Count in place so two
    // loads can overlap before the first bank is stored.
    .balign 16
    .globl  popcount_v
    .type   popcount_v, @function
popcount_v:
    li      t0, 64
    vsetvli t1, t0, e64, m8, ta, ma
    la      a0, vperf_a64
    la      a1, vperf_output
    vle64.v v0, (a0)
    slli    t2, t1, 3
    beq     t1, t0, 3f
    add     a2, a0, t2
    vle64.v v8, (a2)
    vcpop.v v0, v0
    li      t0, 32
    beq     t1, t0, 2f
    addi    a2, a0, 256
    vle64.v v16, (a2)
    addi    a2, a0, 384
    vle64.v v24, (a2)
    vcpop.v v8, v8
    vse64.v v0, (a1)
    addi    a2, a1, 128
    vcpop.v v16, v16
    vse64.v v8, (a2)
    addi    a2, a1, 256
    vcpop.v v24, v24
    vse64.v v16, (a2)
    addi    a2, a1, 384
    vse64.v v24, (a2)
    ret
2:  vcpop.v v8, v8
    vse64.v v0, (a1)
    addi    a2, a1, 256
    vse64.v v8, (a2)
    ret
3:  vcpop.v v0, v0
    vse64.v v0, (a1)
    ret
    .size   popcount_v, . - popcount_v

    // Take one m1 group from each 64-byte block per pass. Visit
    // blocks 1, 3, 0 and 2 so adjacent commands never share a
    // 32-byte sector even if the arrays start partway through one.
    .balign 16
    .globl  copy_m1_v
    .type   copy_m1_v, @function
copy_m1_v:
    la      a0, vperf_text
    la      a1, vperf_output
    li      a2, 64
    vsetvli t0, a2, e8, m1, ta, ma
1:  addi    a3, a0, 64
    addi    a4, a0, 192
    addi    a5, a0, 128
    vle8.v  v0, (a3)
    vle8.v  v1, (a4)
    vle8.v  v2, (a0)
    vle8.v  v3, (a5)
    addi    a3, a1, 64
    addi    a4, a1, 192
    addi    a5, a1, 128
    vse8.v  v0, (a3)
    vse8.v  v1, (a4)
    vse8.v  v2, (a1)
    vse8.v  v3, (a5)
    sub     a2, a2, t0
    add     a0, a0, t0
    add     a1, a1, t0
    bnez    a2, 1b
    ret
    .size   copy_m1_v, . - copy_m1_v

    .p2align 4
    .globl  layernorm_v
    .type   layernorm_v, @function
layernorm_v:
    // Keep four groups of 16 elements live through the mean and
    // variance reductions. Subtract the mean once per group.
    la      a0, vperf_af
    la      a1, vperf_output
    vsetivli zero, 16, e32, m4, ta, ma
    vle32.v v0, (a0)
    addi    a0, a0, 64
    vle32.v v4, (a0)
    vmv.s.x v31, zero
    addi    a0, a0, 64
    vfredusum.vs v31, v0, v31
    vle32.v v8, (a0)
    addi    a0, a0, 64
    vle32.v v12, (a0)
    vfredusum.vs v31, v4, v31
    li      t0, 0x3c800000       // 1/64
    fmv.w.x ft0, t0
    vfredusum.vs v31, v8, v31
    vfredusum.vs v31, v12, v31
    vfmv.f.s ft1, v31
    fmul.s  ft1, ft1, ft0
    vmv.s.x v31, zero
    vfsub.vf v0, v0, ft1
    vfsub.vf v4, v4, ft1
    vfmul.vv v16, v0, v0
    vfsub.vf v8, v8, ft1
    vfmul.vv v20, v4, v4
    vfsub.vf v12, v12, ft1
    vfredusum.vs v31, v16, v31
    vfmul.vv v24, v8, v8
    vfredusum.vs v31, v20, v31
    vfmul.vv v16, v12, v12
    vfredusum.vs v31, v24, v31
    vfredusum.vs v31, v16, v31
    li      t0, 0x3727c5ac       // 0.00001f
    fmv.w.x ft2, t0
    li      t0, 0x3f800000       // 1
    fmv.w.x ft3, t0
    vfmv.f.s ft1, v31
    fmul.s  ft1, ft1, ft0
    fadd.s  ft1, ft1, ft2
    fsqrt.s ft1, ft1
    fdiv.s  ft1, ft3, ft1
    li      t0, 0x3e000000       // 1/8
    fmv.w.x ft4, t0
    vfmv.v.f v16, ft4
    li      t0, 0x3f400000       // 3/4
    fmv.w.x ft5, t0
    vfmul.vf v0, v0, ft1
    vfmul.vf v4, v4, ft1
    vfmul.vf v8, v8, ft1
    vfmul.vf v12, v12, ft1
    vfmadd.vf v0, ft5, v16
    vfmadd.vf v4, ft5, v16
    vfmadd.vf v8, ft5, v16
    vfmadd.vf v12, ft5, v16
    .irp    target, 0, 4, 8, 12
    vse32.v v\target, (a1)
    addi    a1, a1, 64
    .endr
    ret
    .size   layernorm_v, . - layernorm_v
#endif
