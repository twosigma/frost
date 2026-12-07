/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */
#define VT_TRAP_EXTERN


/* Paired application kernels. Scalar loops use -O2 without vectorization. */
#include "bench.h"
#include "dot_variants.h"
#include "vec_test.h"
#include <riscv_vector.h>

#define N 64
#define B 256
#define NOINLINE __attribute__((noinline))
extern int8_t a8[N] __asm__("vperf_a8"), b8[N] __asm__("vperf_b8");
extern int16_t a16[N] __asm__("vperf_a16"), b16[N] __asm__("vperf_b16");
extern int32_t a32[N * 2] __asm__("vperf_a32"), b32[N] __asm__("vperf_b32");
extern int64_t a64[N] __asm__("vperf_a64"), b64[N] __asm__("vperf_b64");
extern float af[N * 8] __asm__("vperf_af"), bf[N * 8] __asm__("vperf_bf");
extern double ad[N] __asm__("vperf_ad"), bd[N] __asm__("vperf_bd");
extern uint8_t text[B + 128] __asm__("vperf_text") __attribute__((aligned(64)));
extern uint8_t equal_text[B + 128] __asm__("vperf_equal_text") __attribute__((aligned(64)));
extern union {
    uint8_t bytes[4096];
    uint32_t u32[1024];
    uint64_t u64[512];
    float f32[1024];
    double f64[512];
} output __asm__("vperf_output") __attribute__((aligned(64)));
extern size_t length __asm__("vperf_length");

extern _Float16 ah[N] __asm__("vperf_ah"), bh[N] __asm__("vperf_bh");
void *memcpy_rvv(void *, const void *, size_t);
/* The shared byte-copy implementation already uses e8/m8 strips. */
void *memcpy_m8_rvv(void *, const void *, size_t) __asm__("memcpy_rvv");
void *memmove_rvv(void *, const void *, size_t);
void *memset_rvv(void *, int, size_t);
int memcmp_rvv(const void *, const void *, size_t);
size_t strlen_rvv(const char *);
char *strchr_rvv(const char *, int);
char *strcpy_rvv(char *, const char *);
void popcount_u64_rvv(uint64_t *, const uint64_t *, size_t);


extern void add_s(void) __asm__("vperf_add_s");
extern void compare_s(void) __asm__("vperf_compare_s");
extern void copy_s(void) __asm__("vperf_copy_s");
extern void copy_v(void) __asm__("vperf_copy_v");
extern void copy_word_s(void) __asm__("vperf_copy_word_s");
extern void daxpy_s(void) __asm__("vperf_daxpy_s");
extern void dot_f32_fma_s(void) __asm__("vperf_dot_f32_fma_s");
extern void dot_f32_ord_s(void) __asm__("vperf_dot_f32_ord_s");
extern void dot_f64_fma_s(void) __asm__("vperf_dot_f64_fma_s");
extern void dot_f64_ord_s(void) __asm__("vperf_dot_f64_ord_s");
extern void dot_half_s(void) __asm__("vperf_dot_half_s");
extern void dot_halfwide_s(void) __asm__("vperf_dot_halfwide_s");
extern void dot_i16_s(void) __asm__("vperf_dot_i16_s");
extern void dot_i32_s(void) __asm__("vperf_dot_i32_s");
extern void dot_i64_s(void) __asm__("vperf_dot_i64_s");
extern void dot_i8_s(void) __asm__("vperf_dot_i8_s");
extern void dot_su8_s(void) __asm__("vperf_dot_su8_s");
extern void dot_u8_s(void) __asm__("vperf_dot_u8_s");
extern void gemm_s(void) __asm__("vperf_gemm_s");
extern void gemv_s(void) __asm__("vperf_gemv_s");
extern void layernorm_s(void) __asm__("vperf_layernorm_s");
extern void mac_i16_s(void) __asm__("vperf_mac_i16_s");
extern void mac_i32_s(void) __asm__("vperf_mac_i32_s");
extern void mac_i64_s(void) __asm__("vperf_mac_i64_s");
extern void mac_i8_s(void) __asm__("vperf_mac_i8_s");
extern void max_s(void) __asm__("vperf_max_s");
extern void move_s(void) __asm__("vperf_move_s");
extern void move_v(void) __asm__("vperf_move_v");
extern void popcount_s(void) __asm__("vperf_popcount_s");
extern void saxpy_s(void) __asm__("vperf_saxpy_s");
extern void set_s(void) __asm__("vperf_set_s");
extern void set_v(void) __asm__("vperf_set_v");
extern void softmax_s(void) __asm__("vperf_softmax_s");
extern void strchr_s(void) __asm__("vperf_strchr_s");
extern void strcpy_s(void) __asm__("vperf_strcpy_s");
extern void stride_s(void) __asm__("vperf_stride_s");
extern void strlen_s(void) __asm__("vperf_strlen_s");
extern void sum_s(void) __asm__("vperf_sum_s");

/* Grouped alternatives retain separate method rows. Fixed-size strips divide
 * N, so vtype setup can stay outside the loop. */
static NOINLINE void add_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m2_t a = __riscv_vle32_v_i32m2(a32 + i, vl), b = __riscv_vle32_v_i32m2(b32 + i, vl);
        __riscv_vse32_v_i32m2((int32_t *) output.u32 + i, __riscv_vadd_vv_i32m2(a, b, vl), vl);
    }
}
static NOINLINE void stride_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m2_t a = __riscv_vlse32_v_i32m2(a32 + 2 * i, 8, vl);
        __riscv_vse32_v_i32m2((int32_t *) output.u32 + i, a, vl);
    }
}
static NOINLINE void saxpy_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat32m2_t a = __riscv_vle32_v_f32m2(af + i, vl), b = __riscv_vle32_v_f32m2(bf + i, vl);
        __riscv_vse32_v_f32m2(output.f32 + i, __riscv_vfmacc_vf_f32m2(b, 0.75f, a, vl), vl);
    }
}
static NOINLINE void daxpy_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e64m2(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat64m2_t a = __riscv_vle64_v_f64m2(ad + i, vl), b = __riscv_vle64_v_f64m2(bd + i, vl);
        __riscv_vse64_v_f64m2(output.f64 + i, __riscv_vfmacc_vf_f64m2(b, 0.75, a, vl), vl);
    }
}
static NOINLINE void popcount_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e64m2(N);
    for (size_t i = 0; i < N; i += vl) {
        vuint64m2_t x = __riscv_vle64_v_u64m2((const uint64_t *) a64 + i, vl);
        __asm__("vcpop.v %0,%1" : "=vr"(x) : "vr"(x));
        __riscv_vse64_v_u64m2(output.u64 + i, x, vl);
    }
}
static NOINLINE void sum_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(0, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(0, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredsum_vs_i32m2_i32m1(__riscv_vle32_v_i32m2(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredsum_vs_i32m2_i32m1(__riscv_vle32_v_i32m2(a32 + i + vl, vl), q, vl);
    }
    uint32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x + y);
}
static NOINLINE void max_v_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredmax_vs_i32m2_i32m1(__riscv_vle32_v_i32m2(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredmax_vs_i32m2_i32m1(__riscv_vle32_v_i32m2(a32 + i + vl, vl), q, vl);
    }
    int32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x > y ? x : y);
}
static NOINLINE void gemv_v_m2(void)
{
    for (size_t row = 0; row < 8; row++)
        output.f32[row] = dot_f32_acc2_m2(af + row * N, bf, N);
}
static NOINLINE void gemm_v_tile4_m2(void)
{
    size_t vl = __riscv_vsetvl_e32m2(8);
    for (size_t row = 0; row < 8; row += 4) {
        vfloat32m2_t s0 = __riscv_vfmv_v_f_f32m2(0, vl);
        vfloat32m2_t s1 = __riscv_vfmv_v_f_f32m2(0, vl);
        vfloat32m2_t s2 = __riscv_vfmv_v_f_f32m2(0, vl);
        vfloat32m2_t s3 = __riscv_vfmv_v_f_f32m2(0, vl);
        for (size_t k = 0; k < 8; k++) {
            vfloat32m2_t b = __riscv_vle32_v_f32m2(bf + k * 8, vl);
            s0 = __riscv_vfmacc_vf_f32m2(s0, af[(row + 0) * 8 + k], b, vl);
            s1 = __riscv_vfmacc_vf_f32m2(s1, af[(row + 1) * 8 + k], b, vl);
            s2 = __riscv_vfmacc_vf_f32m2(s2, af[(row + 2) * 8 + k], b, vl);
            s3 = __riscv_vfmacc_vf_f32m2(s3, af[(row + 3) * 8 + k], b, vl);
        }
        __riscv_vse32_v_f32m2(output.f32 + (row + 0) * 8, s0, vl);
        __riscv_vse32_v_f32m2(output.f32 + (row + 1) * 8, s1, vl);
        __riscv_vse32_v_f32m2(output.f32 + (row + 2) * 8, s2, vl);
        __riscv_vse32_v_f32m2(output.f32 + (row + 3) * 8, s3, vl);
    }
}
static NOINLINE void add_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m4_t a = __riscv_vle32_v_i32m4(a32 + i, vl), b = __riscv_vle32_v_i32m4(b32 + i, vl);
        __riscv_vse32_v_i32m4((int32_t *) output.u32 + i, __riscv_vadd_vv_i32m4(a, b, vl), vl);
    }
}
static NOINLINE void stride_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m4_t a = __riscv_vlse32_v_i32m4(a32 + 2 * i, 8, vl);
        __riscv_vse32_v_i32m4((int32_t *) output.u32 + i, a, vl);
    }
}
static NOINLINE void saxpy_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat32m4_t a = __riscv_vle32_v_f32m4(af + i, vl), b = __riscv_vle32_v_f32m4(bf + i, vl);
        __riscv_vse32_v_f32m4(output.f32 + i, __riscv_vfmacc_vf_f32m4(b, 0.75f, a, vl), vl);
    }
}
static NOINLINE void daxpy_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e64m4(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat64m4_t a = __riscv_vle64_v_f64m4(ad + i, vl), b = __riscv_vle64_v_f64m4(bd + i, vl);
        __riscv_vse64_v_f64m4(output.f64 + i, __riscv_vfmacc_vf_f64m4(b, 0.75, a, vl), vl);
    }
}
static NOINLINE void popcount_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e64m4(N);
    for (size_t i = 0; i < N; i += vl) {
        vuint64m4_t x = __riscv_vle64_v_u64m4((const uint64_t *) a64 + i, vl);
        __asm__("vcpop.v %0,%1" : "=vr"(x) : "vr"(x));
        __riscv_vse64_v_u64m4(output.u64 + i, x, vl);
    }
}
static NOINLINE void sum_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(0, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(0, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredsum_vs_i32m4_i32m1(__riscv_vle32_v_i32m4(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredsum_vs_i32m4_i32m1(__riscv_vle32_v_i32m4(a32 + i + vl, vl), q, vl);
    }
    uint32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x + y);
}
static NOINLINE void max_v_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredmax_vs_i32m4_i32m1(__riscv_vle32_v_i32m4(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredmax_vs_i32m4_i32m1(__riscv_vle32_v_i32m4(a32 + i + vl, vl), q, vl);
    }
    int32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x > y ? x : y);
}
static NOINLINE void gemv_v_m4(void)
{
    for (size_t row = 0; row < 8; row++)
        output.f32[row] = dot_f32_acc2_m4(af + row * N, bf, N);
}
static NOINLINE void gemm_v_tile4_m4(void)
{
    size_t vl = __riscv_vsetvl_e32m4(8);
    for (size_t row = 0; row < 8; row += 4) {
        vfloat32m4_t s0 = __riscv_vfmv_v_f_f32m4(0, vl);
        vfloat32m4_t s1 = __riscv_vfmv_v_f_f32m4(0, vl);
        vfloat32m4_t s2 = __riscv_vfmv_v_f_f32m4(0, vl);
        vfloat32m4_t s3 = __riscv_vfmv_v_f_f32m4(0, vl);
        for (size_t k = 0; k < 8; k++) {
            vfloat32m4_t b = __riscv_vle32_v_f32m4(bf + k * 8, vl);
            s0 = __riscv_vfmacc_vf_f32m4(s0, af[(row + 0) * 8 + k], b, vl);
            s1 = __riscv_vfmacc_vf_f32m4(s1, af[(row + 1) * 8 + k], b, vl);
            s2 = __riscv_vfmacc_vf_f32m4(s2, af[(row + 2) * 8 + k], b, vl);
            s3 = __riscv_vfmacc_vf_f32m4(s3, af[(row + 3) * 8 + k], b, vl);
        }
        __riscv_vse32_v_f32m4(output.f32 + (row + 0) * 8, s0, vl);
        __riscv_vse32_v_f32m4(output.f32 + (row + 1) * 8, s1, vl);
        __riscv_vse32_v_f32m4(output.f32 + (row + 2) * 8, s2, vl);
        __riscv_vse32_v_f32m4(output.f32 + (row + 3) * 8, s3, vl);
    }
}
static NOINLINE void add_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m8_t a = __riscv_vle32_v_i32m8(a32 + i, vl), b = __riscv_vle32_v_i32m8(b32 + i, vl);
        __riscv_vse32_v_i32m8((int32_t *) output.u32 + i, __riscv_vadd_vv_i32m8(a, b, vl), vl);
    }
}
static NOINLINE void stride_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(N);
    for (size_t i = 0; i < N; i += vl) {
        vint32m8_t a = __riscv_vlse32_v_i32m8(a32 + 2 * i, 8, vl);
        __riscv_vse32_v_i32m8((int32_t *) output.u32 + i, a, vl);
    }
}
static NOINLINE void saxpy_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat32m8_t a = __riscv_vle32_v_f32m8(af + i, vl), b = __riscv_vle32_v_f32m8(bf + i, vl);
        __riscv_vse32_v_f32m8(output.f32 + i, __riscv_vfmacc_vf_f32m8(b, 0.75f, a, vl), vl);
    }
}
static NOINLINE void daxpy_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e64m8(N);
    for (size_t i = 0; i < N; i += vl) {
        vfloat64m8_t a = __riscv_vle64_v_f64m8(ad + i, vl), b = __riscv_vle64_v_f64m8(bd + i, vl);
        __riscv_vse64_v_f64m8(output.f64 + i, __riscv_vfmacc_vf_f64m8(b, 0.75, a, vl), vl);
    }
}
static NOINLINE void popcount_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e64m8(N);
    for (size_t i = 0; i < N; i += vl) {
        vuint64m8_t x = __riscv_vle64_v_u64m8((const uint64_t *) a64 + i, vl);
        __asm__("vcpop.v %0,%1" : "=vr"(x) : "vr"(x));
        __riscv_vse64_v_u64m8(output.u64 + i, x, vl);
    }
}
static NOINLINE void sum_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(0, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(0, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredsum_vs_i32m8_i32m1(__riscv_vle32_v_i32m8(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredsum_vs_i32m8_i32m1(__riscv_vle32_v_i32m8(a32 + i + vl, vl), q, vl);
    }
    uint32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x + y);
}
static NOINLINE void max_v_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(N);
    vint32m1_t p = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    vint32m1_t q = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    for (size_t i = 0; i < N; i += 2 * vl) {
        p = __riscv_vredmax_vs_i32m8_i32m1(__riscv_vle32_v_i32m8(a32 + i, vl), p, vl);
        if (i + vl < N)
            q = __riscv_vredmax_vs_i32m8_i32m1(__riscv_vle32_v_i32m8(a32 + i + vl, vl), q, vl);
    }
    int32_t x = __riscv_vmv_x_s_i32m1_i32(p), y = __riscv_vmv_x_s_i32m1_i32(q);
    output.u32[0] = (uint32_t) (x > y ? x : y);
}
static NOINLINE void gemv_v_m8(void)
{
    for (size_t row = 0; row < 8; row++)
        output.f32[row] = dot_f32_acc2_m8(af + row * N, bf, N);
}
static NOINLINE void gemm_v_tile2_m8(void)
{
    size_t vl = __riscv_vsetvl_e32m8(8);
    for (size_t row = 0; row < 8; row += 2) {
        vfloat32m8_t s0 = __riscv_vfmv_v_f_f32m8(0, vl);
        vfloat32m8_t s1 = __riscv_vfmv_v_f_f32m8(0, vl);
        for (size_t k = 0; k < 8; k++) {
            vfloat32m8_t b = __riscv_vle32_v_f32m8(bf + k * 8, vl);
            s0 = __riscv_vfmacc_vf_f32m8(s0, af[(row + 0) * 8 + k], b, vl);
            s1 = __riscv_vfmacc_vf_f32m8(s1, af[(row + 1) * 8 + k], b, vl);
        }
        __riscv_vse32_v_f32m8(output.f32 + (row + 0) * 8, s0, vl);
        __riscv_vse32_v_f32m8(output.f32 + (row + 1) * 8, s1, vl);
    }
}
static NOINLINE void softmax_v_m2(void)
{
    vfloat32m1_t max = __riscv_vfmv_v_f_f32m1(af[0], 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        max = __riscv_vfredmax_vs_f32m2_f32m1(__riscv_vle32_v_f32m2(af + i, vl), max, vl);
    }
    float m = __riscv_vfmv_f_s_f32m1_f32(max);
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    size_t full = __riscv_vsetvl_e32m2(N);
    vfloat32m2_t c0 = __riscv_vfmv_v_f_f32m2(1.0f / 720.0f, full);
    vfloat32m2_t c1 = __riscv_vfmv_v_f_f32m2(1.0f / 120.0f, full);
    vfloat32m2_t c2 = __riscv_vfmv_v_f_f32m2(1.0f / 24.0f, full);
    vfloat32m2_t c3 = __riscv_vfmv_v_f_f32m2(1.0f / 6.0f, full);
    vfloat32m2_t c4 = __riscv_vfmv_v_f_f32m2(0.5f, full);
    vfloat32m2_t c5 = __riscv_vfmv_v_f_f32m2(1.0f, full);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        vfloat32m2_t x = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(af + i, vl), m, vl);
        vfloat32m2_t y = c0;
        y = __riscv_vfmadd_vv_f32m2(y, x, c1, vl);
        y = __riscv_vfmadd_vv_f32m2(y, x, c2, vl);
        y = __riscv_vfmadd_vv_f32m2(y, x, c3, vl);
        y = __riscv_vfmadd_vv_f32m2(y, x, c4, vl);
        y = __riscv_vfmadd_vv_f32m2(y, x, c5, vl);
        y = __riscv_vfmadd_vv_f32m2(y, x, c5, vl);
        __riscv_vse32_v_f32m2(output.f32 + i, y, vl);
        sum = __riscv_vfredusum_vs_f32m2_f32m1(y, sum, vl);
    }
    float inverse = 1.0f / __riscv_vfmv_f_s_f32m1_f32(sum);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        __riscv_vse32_v_f32m2(
            output.f32 + i,
            __riscv_vfmul_vf_f32m2(__riscv_vle32_v_f32m2(output.f32 + i, vl), inverse, vl),
            vl);
    }
}
static NOINLINE void layernorm_v_m2(void)
{
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        sum = __riscv_vfredusum_vs_f32m2_f32m1(__riscv_vle32_v_f32m2(af + i, vl), sum, vl);
    }
    float mean = __riscv_vfmv_f_s_f32m1_f32(sum) / N;
    sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        vfloat32m2_t x = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(af + i, vl), mean, vl);
        sum = __riscv_vfredusum_vs_f32m2_f32m1(__riscv_vfmul_vv_f32m2(x, x, vl), sum, vl);
    }
    float inverse = 1.0f / __builtin_sqrtf(__riscv_vfmv_f_s_f32m1_f32(sum) / N + 0.00001f);
    vfloat32m2_t bias = __riscv_vfmv_v_f_f32m2(0.125f, __riscv_vsetvl_e32m2(N));
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m2(N - i);
        vfloat32m2_t x = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(af + i, vl), mean, vl);
        x = __riscv_vfmul_vf_f32m2(x, inverse, vl);
        x = __riscv_vfmacc_vf_f32m2(bias, 0.75f, x, vl);
        __riscv_vse32_v_f32m2(output.f32 + i, x, vl);
    }
}
static NOINLINE void softmax_v_m4(void)
{
    vfloat32m1_t max = __riscv_vfmv_v_f_f32m1(af[0], 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        max = __riscv_vfredmax_vs_f32m4_f32m1(__riscv_vle32_v_f32m4(af + i, vl), max, vl);
    }
    float m = __riscv_vfmv_f_s_f32m1_f32(max);
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    size_t full = __riscv_vsetvl_e32m4(N);
    vfloat32m4_t c1 = __riscv_vfmv_v_f_f32m4(1.0f / 120.0f, full);
    vfloat32m4_t c2 = __riscv_vfmv_v_f_f32m4(1.0f / 24.0f, full);
    vfloat32m4_t c3 = __riscv_vfmv_v_f_f32m4(1.0f / 6.0f, full);
    vfloat32m4_t c4 = __riscv_vfmv_v_f_f32m4(0.5f, full);
    vfloat32m4_t c5 = __riscv_vfmv_v_f_f32m4(1.0f, full);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        vfloat32m4_t x = __riscv_vfsub_vf_f32m4(__riscv_vle32_v_f32m4(af + i, vl), m, vl);
        /* Rematerialize one seed per strip so the five invariant coefficient
         * groups, x, y and the reduction seed fit without vector spills. */
        vfloat32m4_t y;
        __asm__ volatile("vfmv.v.f %0, %1" : "=vr"(y) : "f"(1.0f / 720.0f), "vr"(x));
        y = __riscv_vfmadd_vv_f32m4(y, x, c1, vl);
        y = __riscv_vfmadd_vv_f32m4(y, x, c2, vl);
        y = __riscv_vfmadd_vv_f32m4(y, x, c3, vl);
        y = __riscv_vfmadd_vv_f32m4(y, x, c4, vl);
        y = __riscv_vfmadd_vv_f32m4(y, x, c5, vl);
        y = __riscv_vfmadd_vv_f32m4(y, x, c5, vl);
        __riscv_vse32_v_f32m4(output.f32 + i, y, vl);
        sum = __riscv_vfredusum_vs_f32m4_f32m1(y, sum, vl);
    }
    float inverse = 1.0f / __riscv_vfmv_f_s_f32m1_f32(sum);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        __riscv_vse32_v_f32m4(
            output.f32 + i,
            __riscv_vfmul_vf_f32m4(__riscv_vle32_v_f32m4(output.f32 + i, vl), inverse, vl),
            vl);
    }
}
static NOINLINE void layernorm_v_m4(void)
{
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        sum = __riscv_vfredusum_vs_f32m4_f32m1(__riscv_vle32_v_f32m4(af + i, vl), sum, vl);
    }
    float mean = __riscv_vfmv_f_s_f32m1_f32(sum) / N;
    sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        vfloat32m4_t x = __riscv_vfsub_vf_f32m4(__riscv_vle32_v_f32m4(af + i, vl), mean, vl);
        sum = __riscv_vfredusum_vs_f32m4_f32m1(__riscv_vfmul_vv_f32m4(x, x, vl), sum, vl);
    }
    float inverse = 1.0f / __builtin_sqrtf(__riscv_vfmv_f_s_f32m1_f32(sum) / N + 0.00001f);
    vfloat32m4_t bias = __riscv_vfmv_v_f_f32m4(0.125f, __riscv_vsetvl_e32m4(N));
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m4(N - i);
        vfloat32m4_t x = __riscv_vfsub_vf_f32m4(__riscv_vle32_v_f32m4(af + i, vl), mean, vl);
        x = __riscv_vfmul_vf_f32m4(x, inverse, vl);
        x = __riscv_vfmacc_vf_f32m4(bias, 0.75f, x, vl);
        __riscv_vse32_v_f32m4(output.f32 + i, x, vl);
    }
}
static NOINLINE void dot_i8_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_i8_m2(a8, b8, N);
}
static NOINLINE void dot_u8_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_u8_m2((const uint8_t *) a8, (const uint8_t *) b8, N);
}
static NOINLINE void dot_su8_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_su8_m2(a8, (const uint8_t *) b8, N);
}
static NOINLINE void dot_i16_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_i16_m2(a16, b16, N);
}
static NOINLINE void dot_i32_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_m2(a32, b32, N);
}
static NOINLINE void dot_i32_wacc2_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_wacc2_m2(a32, b32, N);
}
static NOINLINE void dot_i8_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_i8_m4(a8, b8, N);
}
static NOINLINE void dot_u8_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_u8_m4((const uint8_t *) a8, (const uint8_t *) b8, N);
}
static NOINLINE void dot_su8_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_su8_m4(a8, (const uint8_t *) b8, N);
}
static NOINLINE void dot_i16_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_i16_m4(a16, b16, N);
}
static NOINLINE void dot_i32_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_m4(a32, b32, N);
}
static NOINLINE void dot_i32_wacc2_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_wacc2_m4(a32, b32, N);
}
static NOINLINE void dot_i8_acc2_m2_v(void)
{
    output.u64[0] = (uint8_t) dot_i8_acc2_m2(a8, b8, N);
}
static NOINLINE void dot_i16_acc2_m2_v(void)
{
    output.u64[0] = (uint16_t) dot_i16_acc2_m2(a16, b16, N);
}
static NOINLINE void dot_i32_acc2_m2_v(void)
{
    output.u64[0] = (uint32_t) dot_i32_acc2_m2(a32, b32, N);
}
static NOINLINE void dot_i64_acc2_m2_v(void)
{
    output.u64[0] = (uint64_t) dot_i64_acc2_m2(a64, b64, N);
}
static NOINLINE void dot_f32_ord_m2_v(void)
{
    output.f32[0] = dot_f32_ord_m2(af, bf, N);
}
static NOINLINE void dot_f32_acc2_m2_v(void)
{
    output.f32[0] = dot_f32_acc2_m2(af, bf, N);
}
static NOINLINE void dot_f64_ord_m2_v(void)
{
    output.f64[0] = dot_f64_ord_m2(ad, bd, N);
}
static NOINLINE void dot_f64_acc2_m2_v(void)
{
    output.f64[0] = dot_f64_acc2_m2(ad, bd, N);
}
static NOINLINE void dot_f16_acc2_m2_v(void)
{
    uint16_t h = (uint16_t) dot_f16_acc2_m2((const uint16_t *) ah, (const uint16_t *) bh, N);
    memcpy(output.bytes, &h, 2);
}
static NOINLINE void dot_i8_acc2_m4_v(void)
{
    output.u64[0] = (uint8_t) dot_i8_acc2_m4(a8, b8, N);
}
static NOINLINE void dot_i16_acc2_m4_v(void)
{
    output.u64[0] = (uint16_t) dot_i16_acc2_m4(a16, b16, N);
}
static NOINLINE void dot_i32_acc2_m4_v(void)
{
    output.u64[0] = (uint32_t) dot_i32_acc2_m4(a32, b32, N);
}
static NOINLINE void dot_i64_acc2_m4_v(void)
{
    output.u64[0] = (uint64_t) dot_i64_acc2_m4(a64, b64, N);
}
static NOINLINE void dot_f32_ord_m4_v(void)
{
    output.f32[0] = dot_f32_ord_m4(af, bf, N);
}
static NOINLINE void dot_f32_acc2_m4_v(void)
{
    output.f32[0] = dot_f32_acc2_m4(af, bf, N);
}
static NOINLINE void dot_f64_ord_m4_v(void)
{
    output.f64[0] = dot_f64_ord_m4(ad, bd, N);
}
static NOINLINE void dot_f64_acc2_m4_v(void)
{
    output.f64[0] = dot_f64_acc2_m4(ad, bd, N);
}
static NOINLINE void dot_f16_acc2_m4_v(void)
{
    uint16_t h = (uint16_t) dot_f16_acc2_m4((const uint16_t *) ah, (const uint16_t *) bh, N);
    memcpy(output.bytes, &h, 2);
}
static NOINLINE void dot_i8_acc2_m8_v(void)
{
    output.u64[0] = (uint8_t) dot_i8_acc2_m8(a8, b8, N);
}
static NOINLINE void dot_i16_acc2_m8_v(void)
{
    output.u64[0] = (uint16_t) dot_i16_acc2_m8(a16, b16, N);
}
static NOINLINE void dot_i32_acc2_m8_v(void)
{
    output.u64[0] = (uint32_t) dot_i32_acc2_m8(a32, b32, N);
}
static NOINLINE void dot_i64_acc2_m8_v(void)
{
    output.u64[0] = (uint64_t) dot_i64_acc2_m8(a64, b64, N);
}
static NOINLINE void dot_f32_ord_m8_v(void)
{
    output.f32[0] = dot_f32_ord_m8(af, bf, N);
}
static NOINLINE void dot_f32_acc2_m8_v(void)
{
    output.f32[0] = dot_f32_acc2_m8(af, bf, N);
}
static NOINLINE void dot_f64_ord_m8_v(void)
{
    output.f64[0] = dot_f64_ord_m8(ad, bd, N);
}
static NOINLINE void dot_f64_acc2_m8_v(void)
{
    output.f64[0] = dot_f64_acc2_m8(ad, bd, N);
}
static NOINLINE void dot_f16_acc2_m8_v(void)
{
    uint16_t h = (uint16_t) dot_f16_acc2_m8((const uint16_t *) ah, (const uint16_t *) bh, N);
    memcpy(output.bytes, &h, 2);
}
static NOINLINE void dot_f16_wacc2_m2_v(void)
{
    output.f32[0] = dot_f16_wacc2_m2((const uint16_t *) ah, (const uint16_t *) bh, N);
}
static NOINLINE void dot_f16_convert_m2_v(void)
{
    output.f32[0] = dot_f16_convert_m2((const uint16_t *) ah, (const uint16_t *) bh, N);
}
static NOINLINE void dot_f16_wacc2_m4_v(void)
{
    output.f32[0] = dot_f16_wacc2_m4((const uint16_t *) ah, (const uint16_t *) bh, N);
}
static NOINLINE void dot_f16_convert_m4_v(void)
{
    output.f32[0] = dot_f16_convert_m4((const uint16_t *) ah, (const uint16_t *) bh, N);
}

extern unsigned pair_id __asm__("vperf_pair_id");
extern unsigned failures __asm__("vperf_failures");
extern uint8_t reference[4096] __asm__("vperf_reference");
extern uint64_t measure(bench_fn, unsigned) __asm__("vperf_measure");

void bench_variant(
    const char *name, bench_fn scalar, bench_fn vector, void *output, size_t bytes, float tolerance)
{
    unsigned id = ++pair_id;
    if (!bytes || bytes > sizeof reference) {
        failures++;
        return;
    }
    uint64_t sc = measure(scalar, 2 * id);
    memcpy(reference, output, bytes);
    /* Poison the destination so a missing vector write is observable. */
    memset(output, 0xa5, bytes);
    uint64_t vc = measure(vector, 2 * id + 1);
    int correct = 1;
    if (tolerance == 0.0f) {
        correct = memcmp(output, reference, bytes) == 0;
    } else {
        const float *got = output;
        const float *want = (const float *) reference;
        for (size_t i = 0; i < bytes / sizeof(float); i++) {
            float error = __builtin_fabsf(got[i] - want[i]);
            correct &= error <= tolerance * (1.0f + __builtin_fabsf(want[i]));
        }
    }
    failures += !correct;
    vt_puts("VARIANT ");
    vt_puts(name);
    vt_puts(" vlen=");
    vt_dec(vt_vlenb() * 8);
    vt_puts(" scalar=");
    vt_dec(sc);
    vt_puts(" vector=");
    vt_dec(vc);
    vt_puts(" ratio=");
    uint64_t milli = (vc * 1000 + sc / 2) / sc;
    vt_dec(milli / 1000);
    vt_putc('.');
    vt_putc((char) ('0' + milli / 100 % 10));
    vt_putc((char) ('0' + milli / 10 % 10));
    vt_putc((char) ('0' + milli % 10));
    vt_puts(" id=");
    vt_dec(id);
    vt_puts(correct ? " OK\r\n" : " FAIL\r\n");
}

static unsigned bench_extra(void)
{
    bench_variant("add_i32_m2_n64", add_s, add_v_m2, &output, 256, 0);
    bench_variant("stride2_i32_m2_n64", stride_s, stride_v_m2, &output, 256, 0);
    bench_variant("sum_i32_m2_n64", sum_s, sum_v_m2, &output, 4, 0);
    bench_variant("max_i32_m2_n64", max_s, max_v_m2, &output, 4, 0);
    bench_variant("saxpy_f32_m2_n64", saxpy_s, saxpy_v_m2, &output, 256, 0);
    bench_variant("axpy_f64_m2_n64", daxpy_s, daxpy_v_m2, &output, 512, 0);
    bench_variant("popcount_u64_m2_n64", popcount_s, popcount_v_m2, &output, 512, 0);
    bench_variant("gemv_f32_m2_8x64", gemv_s, gemv_v_m2, &output, 32, 0);
    bench_variant("gemm_f32_tile4_m2_8x8x8", gemm_s, gemm_v_tile4_m2, &output, 256, 0);
    bench_variant("add_i32_m4_n64", add_s, add_v_m4, &output, 256, 0);
    bench_variant("stride2_i32_m4_n64", stride_s, stride_v_m4, &output, 256, 0);
    bench_variant("sum_i32_m4_n64", sum_s, sum_v_m4, &output, 4, 0);
    bench_variant("max_i32_m4_n64", max_s, max_v_m4, &output, 4, 0);
    bench_variant("saxpy_f32_m4_n64", saxpy_s, saxpy_v_m4, &output, 256, 0);
    bench_variant("axpy_f64_m4_n64", daxpy_s, daxpy_v_m4, &output, 512, 0);
    bench_variant("popcount_u64_m4_n64", popcount_s, popcount_v_m4, &output, 512, 0);
    bench_variant("gemv_f32_m4_8x64", gemv_s, gemv_v_m4, &output, 32, 0);
    bench_variant("gemm_f32_tile4_m4_8x8x8", gemm_s, gemm_v_tile4_m4, &output, 256, 0);
    bench_pair("add_i32_m8_n64", add_s, add_v_m8, &output, 256, 0);
    bench_variant("stride2_i32_m8_n64", stride_s, stride_v_m8, &output, 256, 0);
    bench_variant("sum_i32_m8_n64", sum_s, sum_v_m8, &output, 4, 0);
    bench_variant("max_i32_m8_n64", max_s, max_v_m8, &output, 4, 0);
    bench_variant("saxpy_f32_m8_n64", saxpy_s, saxpy_v_m8, &output, 256, 0);
    bench_variant("axpy_f64_m8_n64", daxpy_s, daxpy_v_m8, &output, 512, 0);
    bench_variant("popcount_u64_m8_n64", popcount_s, popcount_v_m8, &output, 512, 0);
    bench_variant("gemv_f32_m8_8x64", gemv_s, gemv_v_m8, &output, 32, 0);
    bench_variant("gemm_f32_tile2_m8_8x8x8", gemm_s, gemm_v_tile2_m8, &output, 256, 0);
    bench_variant("softmax_poly6_f32_m2_n64", softmax_s, softmax_v_m2, &output, 256, 0.00001f);
    bench_variant("layernorm_f32_m2_n64", layernorm_s, layernorm_v_m2, &output, 256, 0.00001f);
    bench_variant("softmax_poly6_f32_m4_n64", softmax_s, softmax_v_m4, &output, 256, 0.00001f);
    bench_variant("layernorm_f32_m4_n64", layernorm_s, layernorm_v_m4, &output, 256, 0.00001f);
    bench_variant("dot_i8_m2_n64", dot_i8_s, dot_i8_m2_v, &output, 8, 0);
    bench_variant("dot_u8_m2_n64", dot_u8_s, dot_u8_m2_v, &output, 8, 0);
    bench_variant("dot_su8_m2_n64", dot_su8_s, dot_su8_m2_v, &output, 8, 0);
    bench_variant("dot_i16_m2_n64", dot_i16_s, dot_i16_m2_v, &output, 8, 0);
    bench_variant("dot_i32_m2_n64", dot_i32_s, dot_i32_m2_v, &output, 8, 0);
    bench_variant("dot_i32_wacc2_m2_n64", dot_i32_s, dot_i32_wacc2_m2_v, &output, 8, 0);
    bench_pair("dot_i8_m4_n64", dot_i8_s, dot_i8_m4_v, &output, 8, 0);
    bench_pair("dot_u8_m4_n64", dot_u8_s, dot_u8_m4_v, &output, 8, 0);
    bench_pair("dot_su8_m4_n64", dot_su8_s, dot_su8_m4_v, &output, 8, 0);
    bench_variant("dot_i16_m4_n64", dot_i16_s, dot_i16_m4_v, &output, 8, 0);
    bench_variant("dot_i32_m4_n64", dot_i32_s, dot_i32_m4_v, &output, 8, 0);
    bench_variant("dot_i32_wacc2_m4_n64", dot_i32_s, dot_i32_wacc2_m4_v, &output, 8, 0);
    bench_variant("dot_i8_acc2_m2_n64", mac_i8_s, dot_i8_acc2_m2_v, &output, 8, 0);
    bench_variant("dot_i16_acc2_m2_n64", mac_i16_s, dot_i16_acc2_m2_v, &output, 8, 0);
    bench_variant("dot_i32_acc2_m2_n64", mac_i32_s, dot_i32_acc2_m2_v, &output, 8, 0);
    bench_variant("dot_i64_acc2_m2_n64", mac_i64_s, dot_i64_acc2_m2_v, &output, 8, 0);
    bench_variant("dot_f32_ord_m2_n64", dot_f32_ord_s, dot_f32_ord_m2_v, &output, 4, 0);
    bench_variant("dot_f32_acc2_m2_n64", dot_f32_fma_s, dot_f32_acc2_m2_v, &output, 4, 0);
    bench_variant("dot_f64_ord_m2_n64", dot_f64_ord_s, dot_f64_ord_m2_v, &output, 8, 0);
    bench_variant("dot_f64_acc2_m2_n64", dot_f64_fma_s, dot_f64_acc2_m2_v, &output, 8, 0);
    bench_variant("dot_f16_acc2_m2_n64", dot_half_s, dot_f16_acc2_m2_v, &output, 2, 0);
    bench_variant("dot_i8_acc2_m4_n64", mac_i8_s, dot_i8_acc2_m4_v, &output, 8, 0);
    bench_variant("dot_i16_acc2_m4_n64", mac_i16_s, dot_i16_acc2_m4_v, &output, 8, 0);
    bench_variant("dot_i32_acc2_m4_n64", mac_i32_s, dot_i32_acc2_m4_v, &output, 8, 0);
    bench_variant("dot_i64_acc2_m4_n64", mac_i64_s, dot_i64_acc2_m4_v, &output, 8, 0);
    bench_variant("dot_f32_ord_m4_n64", dot_f32_ord_s, dot_f32_ord_m4_v, &output, 4, 0);
    bench_variant("dot_f32_acc2_m4_n64", dot_f32_fma_s, dot_f32_acc2_m4_v, &output, 4, 0);
    bench_variant("dot_f64_ord_m4_n64", dot_f64_ord_s, dot_f64_ord_m4_v, &output, 8, 0);
    bench_variant("dot_f64_acc2_m4_n64", dot_f64_fma_s, dot_f64_acc2_m4_v, &output, 8, 0);
    bench_variant("dot_f16_acc2_m4_n64", dot_half_s, dot_f16_acc2_m4_v, &output, 2, 0);
    bench_variant("dot_i8_acc2_m8_n64", mac_i8_s, dot_i8_acc2_m8_v, &output, 8, 0);
    bench_variant("dot_i16_acc2_m8_n64", mac_i16_s, dot_i16_acc2_m8_v, &output, 8, 0);
    bench_variant("dot_i32_acc2_m8_n64", mac_i32_s, dot_i32_acc2_m8_v, &output, 8, 0);
    bench_variant("dot_i64_acc2_m8_n64", mac_i64_s, dot_i64_acc2_m8_v, &output, 8, 0);
    bench_variant("dot_f32_ord_m8_n64", dot_f32_ord_s, dot_f32_ord_m8_v, &output, 4, 0);
    bench_variant("dot_f32_acc2_m8_n64", dot_f32_fma_s, dot_f32_acc2_m8_v, &output, 4, 0);
    bench_variant("dot_f64_ord_m8_n64", dot_f64_ord_s, dot_f64_ord_m8_v, &output, 8, 0);
    bench_variant("dot_f64_acc2_m8_n64", dot_f64_fma_s, dot_f64_acc2_m8_v, &output, 8, 0);
    bench_variant("dot_f16_acc2_m8_n64", dot_half_s, dot_f16_acc2_m8_v, &output, 2, 0);
    bench_variant("dot_f16_wacc2_m2_n64", dot_halfwide_s, dot_f16_wacc2_m2_v, &output, 4, 0);
    bench_variant("dot_f16_convert_m2_n64", dot_halfwide_s, dot_f16_convert_m2_v, &output, 4, 0);
    bench_variant("dot_f16_wacc2_m4_n64", dot_halfwide_s, dot_f16_wacc2_m4_v, &output, 4, 0);
    bench_variant("dot_f16_convert_m4_n64", dot_halfwide_s, dot_f16_convert_m4_v, &output, 4, 0);
    static const char names[3][3][16] = {
        {"memcpy_16", "memmove_16", "memset_16"},
        {"memcpy_32", "memmove_32", "memset_32"},
        {"memcpy_64", "memmove_64", "memset_64"},
    };
    for (unsigned i = 0; i < 3; i++) {
        length = (size_t) 16 << i;
        memset(text, 'a', sizeof text);
        bench_variant(names[i][0], copy_s, copy_v, &output, length, 0);
        bench_variant(names[i][1], move_s, move_v, &output, length, 0);
        bench_variant(names[i][2], set_s, set_v, &output, length, 0);
    }
    return bench_failures();
}

unsigned __real_bench_crypto(void);
unsigned __wrap_bench_crypto(void)
{
    unsigned failures = __real_bench_crypto();
    return failures + bench_extra();
}
