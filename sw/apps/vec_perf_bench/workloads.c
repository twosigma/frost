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
static int8_t a8[N], b8[N];
static int16_t a16[N], b16[N];
static int32_t a32[N * 2], b32[N];
static int64_t a64[N], b64[N];
static float af[N * 8], bf[N * 8];
static double ad[N], bd[N];
static uint8_t text[B + 128] __attribute__((aligned(64)));
static uint8_t equal_text[B + 128] __attribute__((aligned(64)));
static union {
    uint8_t bytes[4096];
    uint32_t u32[1024];
    uint64_t u64[512];
    float f32[1024];
    double f64[512];
} output __attribute__((aligned(64)));
static size_t length;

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

static NOINLINE void copy_s(void)
{
    memcpy(output.bytes, text, length);
}
static NOINLINE void copy_v(void)
{
    memcpy_rvv(output.bytes, text, length);
}
static NOINLINE void set_s(void)
{
    memset(output.bytes, 0x37, length);
}
static NOINLINE void set_v(void)
{
    memset_rvv(output.bytes, 0x37, length);
}
/* Separate source/destination is the common forward memmove path. Overlap is
 * already tested by vec_string; its mutable inputs would need a reset per sample. */
static NOINLINE void move_s(void)
{
    memmove(output.bytes, text, length);
}
static NOINLINE void move_v(void)
{
    memmove_rvv(output.bytes, text, length);
}
static NOINLINE void compare_s(void)
{
    int result = 0;
    for (size_t i = 0; i < length; i++)
        if (text[i] != equal_text[i]) {
            result = text[i] - equal_text[i];
            break;
        }
    output.u64[0] = (uint64_t) (int64_t) result;
}
static NOINLINE void compare_v(void)
{
    output.u64[0] = (uint64_t) (int64_t) memcmp_rvv(text, equal_text, length);
}
static NOINLINE void strlen_s(void)
{
    size_t i = 0;
    while (text[i])
        i++;
    output.u64[0] = i;
}
static NOINLINE void strlen_v(void)
{
    output.u64[0] = strlen_rvv((char *) text);
}
static NOINLINE void strchr_s(void)
{
    const uint8_t *p = text;
    while (*p && *p != 'z')
        p++;
    output.u64[0] = *p == 'z' ? (uint64_t) (p - text + 1) : 0;
}
static NOINLINE void strchr_v(void)
{
    const char *p = strchr_rvv((char *) text, 'z');
    output.u64[0] = p ? (uint64_t) (p - (char *) text + 1) : 0;
}
static NOINLINE void strcpy_s(void)
{
    size_t i = 0;
    do {
        output.bytes[i] = text[i];
    } while (text[i++]);
}
static NOINLINE void strcpy_v(void)
{
    strcpy_rvv((char *) output.bytes, (char *) text);
}
int64_t dot_i8(const int8_t *, const int8_t *, size_t);
static NOINLINE void dot_i8_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((int32_t) ((int8_t *) a8)[i] * ((int8_t *) b8)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_i8_v(void)
{
    output.u64[0] = (uint64_t) dot_i8((const int8_t *) a8, (const int8_t *) b8, N);
}
int64_t dot_u8(const uint8_t *, const uint8_t *, size_t);
static NOINLINE void dot_u8_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((uint32_t) ((uint8_t *) a8)[i] * ((uint8_t *) b8)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_u8_v(void)
{
    output.u64[0] = (uint64_t) dot_u8((const uint8_t *) a8, (const uint8_t *) b8, N);
}
int64_t dot_su8(const int8_t *, const uint8_t *, size_t);
static NOINLINE void dot_su8_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((int32_t) ((int8_t *) a8)[i] * ((uint8_t *) b8)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_su8_v(void)
{
    output.u64[0] = (uint64_t) dot_su8((const int8_t *) a8, (const uint8_t *) b8, N);
}
int64_t dot_i16(const int16_t *, const int16_t *, size_t);
static NOINLINE void dot_i16_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((int64_t) ((int16_t *) a16)[i] * ((int16_t *) b16)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_i16_v(void)
{
    output.u64[0] = (uint64_t) dot_i16((const int16_t *) a16, (const int16_t *) b16, N);
}
int64_t dot_i32(const int32_t *, const int32_t *, size_t);
static NOINLINE void dot_i32_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((int64_t) ((int32_t *) a32)[i] * ((int32_t *) b32)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_i32_v(void)
{
    output.u64[0] = (uint64_t) dot_i32((const int32_t *) a32, (const int32_t *) b32, N);
}
int64_t dot_i64(const int64_t *, const int64_t *, size_t);
static NOINLINE void dot_i64_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc += (uint64_t) ((uint64_t) ((int64_t *) a64)[i] * ((int64_t *) b64)[i]);
    output.u64[0] = acc;
}
static NOINLINE void dot_i64_v(void)
{
    output.u64[0] = (uint64_t) dot_i64((const int64_t *) a64, (const int64_t *) b64, N);
}
int64_t dot_i8_vmacc(const int8_t *, const int8_t *, size_t);
static NOINLINE void mac_i8_s(void)
{
    uint8_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = (uint8_t) (acc + (uint64_t) (uint8_t) a8[i] * (uint8_t) b8[i]);
    output.u64[0] = acc;
}
static NOINLINE void mac_i8_v(void)
{
    output.u64[0] = (uint8_t) dot_i8_vmacc(a8, b8, N);
}
int64_t dot_i16_vmacc(const int16_t *, const int16_t *, size_t);
static NOINLINE void mac_i16_s(void)
{
    uint16_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = (uint16_t) (acc + (uint64_t) (uint16_t) a16[i] * (uint16_t) b16[i]);
    output.u64[0] = acc;
}
static NOINLINE void mac_i16_v(void)
{
    output.u64[0] = (uint16_t) dot_i16_vmacc(a16, b16, N);
}
int64_t dot_i32_vmacc(const int32_t *, const int32_t *, size_t);
static NOINLINE void mac_i32_s(void)
{
    uint32_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = (uint32_t) (acc + (uint64_t) (uint32_t) a32[i] * (uint32_t) b32[i]);
    output.u64[0] = acc;
}
static NOINLINE void mac_i32_v(void)
{
    output.u64[0] = (uint32_t) dot_i32_vmacc(a32, b32, N);
}
int64_t dot_i64_vmacc(const int64_t *, const int64_t *, size_t);
static NOINLINE void mac_i64_s(void)
{
    uint64_t acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = (uint64_t) (acc + (uint64_t) (uint64_t) a64[i] * (uint64_t) b64[i]);
    output.u64[0] = acc;
}
static NOINLINE void mac_i64_v(void)
{
    output.u64[0] = (uint64_t) dot_i64_vmacc(a64, b64, N);
}
float dot_f32_ord(const float *, const float *, size_t);
static NOINLINE void dot_f32_ord_s(void)
{
    float acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = acc + af[i] * bf[i];
    output.f32[0] = acc;
}
static NOINLINE void dot_f32_ord_v(void)
{
    output.f32[0] = dot_f32_ord(af, bf, N);
}
float dot_f32_fma(const float *, const float *, size_t);
static NOINLINE void dot_f32_fma_s(void)
{
    float acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = __builtin_fmaf(af[i], bf[i], acc);
    output.f32[0] = acc;
}
static NOINLINE void dot_f32_fma_v(void)
{
    output.f32[0] = dot_f32_fma(af, bf, N);
}
double dot_f64_ord(const double *, const double *, size_t);
static NOINLINE void dot_f64_ord_s(void)
{
    double acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = acc + ad[i] * bd[i];
    output.f64[0] = acc;
}
static NOINLINE void dot_f64_ord_v(void)
{
    output.f64[0] = dot_f64_ord(ad, bd, N);
}
double dot_f64_fma(const double *, const double *, size_t);
static NOINLINE void dot_f64_fma_s(void)
{
    double acc = 0;
    for (size_t i = 0; i < N; i++)
        acc = __builtin_fma(ad[i], bd[i], acc);
    output.f64[0] = acc;
}
static NOINLINE void dot_f64_fma_v(void)
{
    output.f64[0] = dot_f64_fma(ad, bd, N);
}

static NOINLINE void add_s(void)
{
    for (size_t i = 0; i < N; i++)
        output.u32[i] = (uint32_t) a32[i] + (uint32_t) b32[i];
}
static NOINLINE void add_v(void)
{
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vint32m1_t a = __riscv_vle32_v_i32m1(a32 + i, vl), b = __riscv_vle32_v_i32m1(b32 + i, vl);
        __riscv_vse32_v_i32m1((int32_t *) output.u32 + i, __riscv_vadd_vv_i32m1(a, b, vl), vl);
    }
}
static NOINLINE void stride_s(void)
{
    for (size_t i = 0; i < N; i++)
        output.u32[i] = (uint32_t) a32[2 * i];
}
static NOINLINE void stride_v(void)
{
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vint32m1_t a = __riscv_vlse32_v_i32m1(a32 + 2 * i, 8, vl);
        __riscv_vse32_v_i32m1((int32_t *) output.u32 + i, a, vl);
    }
}
static NOINLINE void sum_s(void)
{
    uint32_t sum = 0;
    for (size_t i = 0; i < N; i++)
        sum += (uint32_t) a32[i];
    output.u32[0] = sum;
}
static NOINLINE void sum_v(void)
{
    vint32m1_t sum = __riscv_vmv_v_x_i32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        sum = __riscv_vredsum_vs_i32m1_i32m1(__riscv_vle32_v_i32m1(a32 + i, vl), sum, vl);
    }
    output.u32[0] = (uint32_t) __riscv_vmv_x_s_i32m1_i32(sum);
}
static NOINLINE void max_s(void)
{
    int32_t m = a32[0];
    for (size_t i = 1; i < N; i++)
        if (a32[i] > m)
            m = a32[i];
    output.u32[0] = (uint32_t) m;
}
static NOINLINE void max_v(void)
{
    vint32m1_t m = __riscv_vmv_v_x_i32m1(INT32_MIN, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        m = __riscv_vredmax_vs_i32m1_i32m1(__riscv_vle32_v_i32m1(a32 + i, vl), m, vl);
    }
    output.u32[0] = (uint32_t) __riscv_vmv_x_s_i32m1_i32(m);
}
static NOINLINE void saxpy_s(void)
{
    for (size_t i = 0; i < N; i++)
        output.f32[i] = __builtin_fmaf(0.75f, af[i], bf[i]);
}
static NOINLINE void saxpy_v(void)
{
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vfloat32m1_t a = __riscv_vle32_v_f32m1(af + i, vl), b = __riscv_vle32_v_f32m1(bf + i, vl);
        __riscv_vse32_v_f32m1(output.f32 + i, __riscv_vfmacc_vf_f32m1(b, 0.75f, a, vl), vl);
    }
}
static NOINLINE void daxpy_s(void)
{
    for (size_t i = 0; i < N; i++)
        output.f64[i] = __builtin_fma(0.75, ad[i], bd[i]);
}
static NOINLINE void daxpy_v(void)
{
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e64m1(N - i);
        vfloat64m1_t a = __riscv_vle64_v_f64m1(ad + i, vl), b = __riscv_vle64_v_f64m1(bd + i, vl);
        __riscv_vse64_v_f64m1(output.f64 + i, __riscv_vfmacc_vf_f64m1(b, 0.75, a, vl), vl);
    }
}
static NOINLINE void gemv_s(void)
{
    for (size_t row = 0; row < 8; row++) {
        float sum = 0;
        for (size_t k = 0; k < N; k++)
            sum = __builtin_fmaf(af[row * N + k], bf[k], sum);
        output.f32[row] = sum;
    }
}
static NOINLINE void gemv_v(void)
{
    for (size_t row = 0; row < 8; row++)
        output.f32[row] = dot_f32_fma(af + row * N, bf, N);
}
static NOINLINE void gemm_s(void)
{
    for (size_t row = 0; row < 8; row++)
        for (size_t col = 0; col < 8; col++) {
            float sum = 0;
            for (size_t k = 0; k < 8; k++)
                sum = __builtin_fmaf(af[row * 8 + k], bf[k * 8 + col], sum);
            output.f32[row * 8 + col] = sum;
        }
}
static NOINLINE void gemm_v(void)
{
    for (size_t row = 0; row < 8; row++)
        for (size_t col = 0, vl; col < 8; col += vl) {
            vl = __riscv_vsetvl_e32m1(8 - col);
            vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, vl);
            for (size_t k = 0; k < 8; k++)
                sum = __riscv_vfmacc_vf_f32m1(
                    sum, af[row * 8 + k], __riscv_vle32_v_f32m1(bf + k * 8 + col, vl), vl);
            __riscv_vse32_v_f32m1(output.f32 + row * 8 + col, sum, vl);
        }
}
static NOINLINE void softmax_s(void)
{
    float max = af[0], sum = 0;
    for (size_t i = 1; i < N; i++)
        if (af[i] > max)
            max = af[i];
    for (size_t i = 0; i < N; i++) {
        float x = af[i] - max;
        float y = 1.0f / 720.0f;
        y = __builtin_fmaf(y, x, 1.0f / 120.0f);
        y = __builtin_fmaf(y, x, 1.0f / 24.0f);
        y = __builtin_fmaf(y, x, 1.0f / 6.0f);
        y = __builtin_fmaf(y, x, 0.5f);
        y = __builtin_fmaf(y, x, 1.0f);
        y = __builtin_fmaf(y, x, 1.0f);
        output.f32[i] = y;
        sum += y;
    }
    float inverse = 1.0f / sum;
    for (size_t i = 0; i < N; i++)
        output.f32[i] *= inverse;
}
static NOINLINE void softmax_v(void)
{
    vfloat32m1_t max = __riscv_vfmv_v_f_f32m1(af[0], 1);
    for (size_t i = 1, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        max = __riscv_vfredmax_vs_f32m1_f32m1(__riscv_vle32_v_f32m1(af + i, vl), max, vl);
    }
    float m = __riscv_vfmv_f_s_f32m1_f32(max);
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vfloat32m1_t x = __riscv_vfsub_vf_f32m1(__riscv_vle32_v_f32m1(af + i, vl), m, vl);
        vfloat32m1_t y = __riscv_vfmv_v_f_f32m1(1.0f / 720.0f, vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(1.0f / 120.0f, vl), vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(1.0f / 24.0f, vl), vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(1.0f / 6.0f, vl), vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(0.5f, vl), vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(1.0f, vl), vl);
        y = __riscv_vfmadd_vv_f32m1(y, x, __riscv_vfmv_v_f_f32m1(1.0f, vl), vl);
        __riscv_vse32_v_f32m1(output.f32 + i, y, vl);
        sum = __riscv_vfredusum_vs_f32m1_f32m1(y, sum, vl);
    }
    float inverse = 1.0f / __riscv_vfmv_f_s_f32m1_f32(sum);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        __riscv_vse32_v_f32m1(
            output.f32 + i,
            __riscv_vfmul_vf_f32m1(__riscv_vle32_v_f32m1(output.f32 + i, vl), inverse, vl),
            vl);
    }
}
static NOINLINE void layernorm_s(void)
{
    float sum = 0, var = 0;
    for (size_t i = 0; i < N; i++)
        sum += af[i];
    float mean = sum / N;
    for (size_t i = 0; i < N; i++) {
        float x = af[i] - mean;
        var += x * x;
    }
    float inverse = 1.0f / __builtin_sqrtf(var / N + 0.00001f);
    for (size_t i = 0; i < N; i++)
        output.f32[i] = __builtin_fmaf((af[i] - mean) * inverse, 0.75f, 0.125f);
}
static NOINLINE void layernorm_v(void)
{
    vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        sum = __riscv_vfredusum_vs_f32m1_f32m1(__riscv_vle32_v_f32m1(af + i, vl), sum, vl);
    }
    float mean = __riscv_vfmv_f_s_f32m1_f32(sum) / N;
    sum = __riscv_vfmv_v_f_f32m1(0, 1);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vfloat32m1_t x = __riscv_vfsub_vf_f32m1(__riscv_vle32_v_f32m1(af + i, vl), mean, vl);
        sum = __riscv_vfredusum_vs_f32m1_f32m1(__riscv_vfmul_vv_f32m1(x, x, vl), sum, vl);
    }
    float inverse = 1.0f / __builtin_sqrtf(__riscv_vfmv_f_s_f32m1_f32(sum) / N + 0.00001f);
    for (size_t i = 0, vl; i < N; i += vl) {
        vl = __riscv_vsetvl_e32m1(N - i);
        vfloat32m1_t x = __riscv_vfsub_vf_f32m1(__riscv_vle32_v_f32m1(af + i, vl), mean, vl);
        x = __riscv_vfmul_vf_f32m1(x, inverse, vl);
        x = __riscv_vfmacc_vf_f32m1(__riscv_vfmv_v_f_f32m1(0.125f, vl), 0.75f, x, vl);
        __riscv_vse32_v_f32m1(output.f32 + i, x, vl);
    }
}


int64_t dot_i32_rvv_vwmacc(const int32_t *, const int32_t *, size_t);
int64_t dot_i32_rvv_vwmul(const int32_t *, const int32_t *, size_t);
int32_t dot_i32_rvv_vmacc(const int32_t *, const int32_t *, size_t);
void memcpy_m1_rvv(void *, const void *, size_t);
static NOINLINE void dot_wmac_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_rvv_vwmacc(a32, b32, N);
}
static NOINLINE void dot_wmul_v(void)
{
    output.u64[0] = (uint64_t) dot_i32_rvv_vwmul(a32, b32, N);
}
static NOINLINE void dot_mac_v(void)
{
    output.u64[0] = (uint32_t) dot_i32_rvv_vmacc(a32, b32, N);
}
static NOINLINE void copy_word_s(void)
{
    const uint64_t *src = (const uint64_t *) text;
    for (size_t i = 0; i < B / 8; i++)
        output.u64[i] = src[i];
}
static NOINLINE void copy_m8_v(void)
{
    memcpy_m8_rvv(output.bytes, text, B);
}
static NOINLINE void copy_m1_v(void)
{
    memcpy_m1_rvv(output.bytes, text, B);
}
static _Float16 ah[N], bh[N];
unsigned long dot_f16_fma(const uint16_t *, const uint16_t *, size_t);
float dot_f16_fwma(const uint16_t *, const uint16_t *, size_t);
float dot_f16_widen(const uint16_t *, const uint16_t *, size_t);
static NOINLINE void dot_half_s(void)
{
    float sum = 0;
    /* The scalar ISA supplies half conversions. Round each fused result back
     * to half; these small integer inputs are exactly representable. */
    for (size_t i = 0; i < N; i++)
        sum = (float) (_Float16) __builtin_fmaf((float) ah[i], (float) bh[i], sum);
    _Float16 result = (_Float16) sum;
    memcpy(output.bytes, &result, 2);
}
static NOINLINE void dot_half_v(void)
{
    uint16_t sum = (uint16_t) dot_f16_fma((const uint16_t *) ah, (const uint16_t *) bh, N);
    memcpy(output.bytes, &sum, 2);
}
static NOINLINE void dot_halfwide_s(void)
{
    float sum = 0;
    for (size_t i = 0; i < N; i++)
        sum = __builtin_fmaf((float) ah[i], (float) bh[i], sum);
    output.f32[0] = sum;
}
static NOINLINE void dot_halfwide_v(void)
{
    output.f32[0] = dot_f16_fwma((const uint16_t *) ah, (const uint16_t *) bh, N);
}
static NOINLINE void dot_halfconvert_v(void)
{
    output.f32[0] = dot_f16_widen((const uint16_t *) ah, (const uint16_t *) bh, N);
}
/* Representative streaming Zvbb work, with hardware scalar instructions. */
static NOINLINE void popcount_s(void)
{
    for (size_t i = 0; i < N; i++)
        output.u64[i] = (uint64_t) __builtin_popcountll((uint64_t) a64[i]);
}
static NOINLINE void popcount_v(void)
{
    popcount_u64_rvv(output.u64, (const uint64_t *) a64, N);
}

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

__asm__(".weak compare_v, strlen_v, strchr_v, strcpy_v\n"
        ".globl compare_v_layout, strlen_v_layout, strchr_v_layout, strcpy_v_layout\n"
        ".set compare_v_layout, compare_v\n"
        ".set strlen_v_layout, strlen_v\n"
        ".set strchr_v_layout, strchr_v\n"
        ".set strcpy_v_layout, strcpy_v\n"
        ".globl vstr_text, vstr_equal_text, vstr_output, vstr_length\n"
        ".set vstr_text, text\n"
        ".set vstr_equal_text, equal_text\n"
        ".set vstr_output, output\n"
        ".set vstr_length, length\n");

/* Keep the additional first-hit rows outside the original code/data slots. */
static const char first_names[3][16] __attribute__((section(".vstr_early.names"))) = {
    "strchr_first_16", "strchr_first_32", "strchr_first_64"};

static __attribute__((noinline, section(".vstr_early.workloads"))) unsigned bench_first_hits(void)
{
    for (unsigned i = 0; i < 3; i++) {
        length = (size_t) 16 << i;
        memset(text, 'a', sizeof text);
        text[length] = 0;
        text[0] = 'z';
        bench_pair(first_names[i], strchr_s, strchr_v, &output, 8, 0);
    }
    text[0] = 0;
    strchr_v();
    return bench_failures() + (output.u64[0] != 0);
}

unsigned bench_workloads(void)
{
    for (size_t i = 0; i < N; i++) {
        ah[i] = (_Float16) ((int) (i % 5) - 2);
        bh[i] = (_Float16) ((int) (i % 3) - 1);
        a8[i] = a16[i] = (int) (i % 15) - 7;
        b8[i] = b16[i] = (int) (i % 11) - 5;
        a32[i] = a64[i] = (int) (i % 31) - 15;
        b32[i] = b64[i] = (int) (i % 17) - 8;
        a32[N + i] = (int) i - 19;
        ad[i] = (double) ((int) (i % 9) - 4) / 8;
        bd[i] = (double) ((int) (i % 7) - 3) / 8;
    }
    for (size_t i = 0; i < N * 8; i++) {
        af[i] = (float) ((int) (i % 9) - 4) / 8;
        bf[i] = (float) ((int) (i % 7) - 3) / 8;
    }
    memset(text, 'a', sizeof text);
    text[B - 1] = 0;
    memcpy(equal_text, text, sizeof text);
    length = B;
    bench_pair("dot_i8_n64", dot_i8_s, dot_i8_v, &output, 8, 0);
    bench_pair("dot_u8_n64", dot_u8_s, dot_u8_v, &output, 8, 0);
    bench_pair("dot_su8_n64", dot_su8_s, dot_su8_v, &output, 8, 0);
    bench_pair("dot_i16_n64", dot_i16_s, dot_i16_v, &output, 8, 0);
    bench_pair("dot_i32_n64", dot_i32_s, dot_i32_v, &output, 8, 0);
    bench_pair("dot_i64_n64", dot_i64_s, dot_i64_v, &output, 8, 0);
    bench_pair("dot_i8_wrap_n64", mac_i8_s, mac_i8_v, &output, 8, 0);
    bench_pair("dot_i16_wrap_n64", mac_i16_s, mac_i16_v, &output, 8, 0);
    bench_pair("dot_i32_wrap_n64", mac_i32_s, mac_i32_v, &output, 8, 0);
    bench_pair("dot_i64_wrap_n64", mac_i64_s, mac_i64_v, &output, 8, 0);
    bench_pair("dot_f32_ord_n64", dot_f32_ord_s, dot_f32_ord_v, &output, 4, 0);
    bench_pair("dot_f32_fma_n64", dot_f32_fma_s, dot_f32_fma_v, &output, 4, 0);
    bench_pair("dot_f64_ord_n64", dot_f64_ord_s, dot_f64_ord_v, &output, 8, 0);
    bench_pair("dot_f64_fma_n64", dot_f64_fma_s, dot_f64_fma_v, &output, 8, 0);
    bench_pair("memcpy_256", copy_s, copy_v, &output, B, 0);
    bench_pair("memset_256", set_s, set_v, &output, B, 0);
    bench_pair("memmove_256", move_s, move_v, &output, B, 0);
    bench_pair("memcmp_equal_256", compare_s, compare_v, &output, 8, 0);
    bench_pair("strlen_255", strlen_s, strlen_v, &output, 8, 0);
    bench_pair("strchr_miss_255", strchr_s, strchr_v, &output, 8, 0);
    bench_pair("strcpy_255", strcpy_s, strcpy_v, &output, B, 0);
    equal_text[0] = 'b';
    bench_pair("memcmp_first_256", compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[B - 1] = 1;
    bench_pair("memcmp_last_256", compare_s, compare_v, &output, 8, 0);
    text[B - 2] = 'z';
    bench_pair("strchr_last_255", strchr_s, strchr_v, &output, 8, 0);
    text[0] = 0;
    bench_pair("strlen_empty", strlen_s, strlen_v, &output, 8, 0);
    bench_pair("strcpy_empty", strcpy_s, strcpy_v, &output, 1, 0);
    text[0] = 'a';
    length = 8;
    bench_pair("memcpy_8", copy_s, copy_v, &output, 8, 0);
    bench_pair("add_i32_n64", add_s, add_v, &output, N * 4, 0);
    bench_pair("stride2_i32_n64", stride_s, stride_v, &output, N * 4, 0);
    bench_pair("sum_i32_n64", sum_s, sum_v, &output, 4, 0);
    bench_pair("max_i32_n64", max_s, max_v, &output, 4, 0);
    bench_pair("saxpy_f32_n64", saxpy_s, saxpy_v, &output, N * 4, 0);
    bench_pair("axpy_f64_n64", daxpy_s, daxpy_v, &output, N * 8, 0);
    bench_pair("gemv_f32_8x64", gemv_s, gemv_v, &output, 8 * 4, 0);
    bench_pair("gemm_f32_8x8x8", gemm_s, gemm_v, &output, 64 * 4, 0);
    /* A maximum below -1 exercises initialization from the actual input. */
    for (size_t i = 0; i < N; i++)
        af[i] -= 2.0f;
    bench_pair("softmax_poly6_f32_n64", softmax_s, softmax_v, &output, N * 4, 0.00001f);
    for (size_t i = 0; i < N; i++)
        af[i] += 2.0f;
    bench_pair("layernorm_f32_n64", layernorm_s, layernorm_v, &output, N * 4, 0.00001f);
    bench_pair("dot_i32_vwmacc_n64", dot_i32_s, dot_wmac_v, &output, 8, 0);
    bench_pair("dot_i32_vwmul_n64", dot_i32_s, dot_wmul_v, &output, 8, 0);
    bench_pair("dot_i32_vmacc_n64", mac_i32_s, dot_mac_v, &output, 8, 0);
    length = B;
    bench_pair("memcpy_m8_word_256", copy_word_s, copy_m8_v, &output, B, 0);
    bench_pair("memcpy_m1_word_256", copy_word_s, copy_m1_v, &output, B, 0);
    bench_pair("dot_f16_fma_n64", dot_half_s, dot_half_v, &output, 2, 0);
    bench_pair("dot_f16_fwma_n64", dot_halfwide_s, dot_halfwide_v, &output, 4, 0);
    bench_pair("dot_f16_widen_n64", dot_halfwide_s, dot_halfconvert_v, &output, 4, 0);
    bench_pair("popcount_u64_n64", popcount_s, popcount_v, &output, N * 8, 0);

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
    length = 16;
    memset(text, 'a', sizeof text);
    text[16] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair("memcpy_16", copy_s, copy_v, &output, 16, 0);
    bench_pair("memset_16", set_s, set_v, &output, 16, 0);
    bench_pair("memmove_16", move_s, move_v, &output, 16, 0);
    bench_pair("memcmp_equal_16", compare_s, compare_v, &output, 8, 0);
    bench_pair("strlen_16", strlen_s, strlen_v, &output, 8, 0);
    bench_pair("strchr_miss_16", strchr_s, strchr_v, &output, 8, 0);
    bench_pair("strcpy_16", strcpy_s, strcpy_v, &output, 17, 0);
    equal_text[0] = 'b';
    bench_pair("memcmp_first_16", compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[15] = 'b';
    bench_pair("memcmp_last_16", compare_s, compare_v, &output, 8, 0);
    text[15] = 'z';
    bench_pair("strchr_last_16", strchr_s, strchr_v, &output, 8, 0);
    length = 32;
    memset(text, 'a', sizeof text);
    text[32] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair("memcpy_32", copy_s, copy_v, &output, 32, 0);
    bench_pair("memset_32", set_s, set_v, &output, 32, 0);
    bench_pair("memmove_32", move_s, move_v, &output, 32, 0);
    bench_pair("memcmp_equal_32", compare_s, compare_v, &output, 8, 0);
    bench_pair("strlen_32", strlen_s, strlen_v, &output, 8, 0);
    bench_pair("strchr_miss_32", strchr_s, strchr_v, &output, 8, 0);
    bench_pair("strcpy_32", strcpy_s, strcpy_v, &output, 33, 0);
    equal_text[0] = 'b';
    bench_pair("memcmp_first_32", compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[31] = 'b';
    bench_pair("memcmp_last_32", compare_s, compare_v, &output, 8, 0);
    text[31] = 'z';
    bench_pair("strchr_last_32", strchr_s, strchr_v, &output, 8, 0);
    length = 64;
    memset(text, 'a', sizeof text);
    text[64] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair("memcpy_64", copy_s, copy_v, &output, 64, 0);
    bench_pair("memset_64", set_s, set_v, &output, 64, 0);
    bench_pair("memmove_64", move_s, move_v, &output, 64, 0);
    bench_pair("memcmp_equal_64", compare_s, compare_v, &output, 8, 0);
    bench_pair("strlen_64", strlen_s, strlen_v, &output, 8, 0);
    bench_pair("strchr_miss_64", strchr_s, strchr_v, &output, 8, 0);
    bench_pair("strcpy_64", strcpy_s, strcpy_v, &output, 65, 0);
    equal_text[0] = 'b';
    bench_pair("memcmp_first_64", compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[63] = 'b';
    bench_pair("memcmp_last_64", compare_s, compare_v, &output, 8, 0);
    text[63] = 'z';
    bench_pair("strchr_last_64", strchr_s, strchr_v, &output, 8, 0);
    return bench_first_hits();
}
