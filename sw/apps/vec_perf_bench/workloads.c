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
        vl = __riscv_vsetvl_e32m8(N - i);
        vint32m8_t a = __riscv_vle32_v_i32m8(a32 + i, vl), b = __riscv_vle32_v_i32m8(b32 + i, vl);
        __riscv_vse32_v_i32m8((int32_t *) output.u32 + i, __riscv_vadd_vv_i32m8(a, b, vl), vl);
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
void *memcpy_m8_rvv(void *, const void *, size_t);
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
static inline __attribute__((always_inline)) void copy_words_256(void)
{
    const uint64_t *src = (const uint64_t *) text;
    for (size_t i = 0; i < B / 8; i++)
        output.u64[i] = src[i];
}
static NOINLINE void copy_word_s(void)
{
    copy_words_256();
}

#ifdef VPERF_STABLE_LAYOUT
#define SCALAR_COPY(offset)                                                                        \
    __attribute__((noipa, section(".vcopy.s" #offset))) static void word_##offset(void)            \
    {                                                                                              \
        copy_words_256();                                                                          \
    }
SCALAR_COPY(0)
SCALAR_COPY(8)
SCALAR_COPY(16)
SCALAR_COPY(24)
SCALAR_COPY(32)
SCALAR_COPY(40)
SCALAR_COPY(48)
SCALAR_COPY(56)
#undef SCALAR_COPY

__attribute__((section(".vcopy.table"))) const bench_fn copy_word_placements[COPY_PLACEMENTS] = {
    word_0, word_8, word_16, word_24, word_32, word_40, word_48, word_56};
#endif
/* Retain the variable-length m8 caller in its original slot. */
static __attribute__((noinline, used, section(".vstr_early.mem"))) void copy_m8_v(void)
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

/* Expose aliases without changing the compiler's original callback layout.
 * Strong callbacks live in appended sections. The linker retains the
 * original slots through their layout aliases. */
__asm__(".weak compare_v, strlen_v, strchr_v, strcpy_v, gemm_v, softmax_v, saxpy_v\n"
        ".globl compare_v_layout, strlen_v_layout, strchr_v_layout, strcpy_v_layout, "
        "gemm_v_layout, softmax_v_layout, saxpy_v_layout\n"
        ".set compare_v_layout, compare_v\n"
        ".set strlen_v_layout, strlen_v\n"
        ".set strchr_v_layout, strchr_v\n"
        ".set strcpy_v_layout, strcpy_v\n"
        ".set gemm_v_layout, gemm_v\n"
        ".set softmax_v_layout, softmax_v\n"
        ".set saxpy_v_layout, saxpy_v\n"
        ".globl vstr_text, vstr_equal_text, vstr_output, vstr_length, vstr_af, vstr_bf\n"
        ".set vstr_text, text\n"
        ".set vstr_equal_text, equal_text\n"
        ".set vstr_output, output\n"
        ".set vstr_length, length\n"
        ".set vstr_af, af\n"
        ".set vstr_bf, bf\n");

/* Keep the new cases and their names outside the original code/data slots. */
static const char short_names[3][8][16] __attribute__((section(".vstr_early.names"))) = {
    {"strlen_16",
     "strchr_miss_16",
     "strcpy_16",
     "memcmp_equal_16",
     "memcmp_first_16",
     "memcmp_last_16",
     "strchr_last_16",
     "strchr_first_16"},
    {"strlen_32",
     "strchr_miss_32",
     "strcpy_32",
     "memcmp_equal_32",
     "memcmp_first_32",
     "memcmp_last_32",
     "strchr_last_32",
     "strchr_first_32"},
    {"strlen_64",
     "strchr_miss_64",
     "strcpy_64",
     "memcmp_equal_64",
     "memcmp_first_64",
     "memcmp_last_64",
     "strchr_last_64",
     "strchr_first_64"},
};

#ifndef VPERF_STABLE_LAYOUT
/* The low-BRAM image writer needs word-aligned sections. The DDR linker
 * script already aligns this section and the constant table that follows. */
__attribute__((aligned(4)))
#endif
static
    __attribute__((noinline, section(".vstr_early.workloads"))) unsigned bench_short_workloads(void)
{
    length = 16;
    memset(text, 'a', sizeof text);
    text[16] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair(short_names[0][0], strlen_s, strlen_v, &output, 8, 0);
    bench_pair(short_names[0][1], strchr_s, strchr_v, &output, 8, 0);
    bench_pair(short_names[0][2], strcpy_s, strcpy_v, &output, 17, 0);
    bench_pair(short_names[0][3], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'b';
    bench_pair(short_names[0][4], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[15] = 'b';
    bench_pair(short_names[0][5], compare_s, compare_v, &output, 8, 0);
    text[15] = 'z';
    bench_pair(short_names[0][6], strchr_s, strchr_v, &output, 8, 0);
    text[0] = 'z';
    bench_pair(short_names[0][7], strchr_s, strchr_v, &output, 8, 0);

    length = 32;
    memset(text, 'a', sizeof text);
    text[32] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair(short_names[1][0], strlen_s, strlen_v, &output, 8, 0);
    bench_pair(short_names[1][1], strchr_s, strchr_v, &output, 8, 0);
    bench_pair(short_names[1][2], strcpy_s, strcpy_v, &output, 33, 0);
    bench_pair(short_names[1][3], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'b';
    bench_pair(short_names[1][4], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[31] = 'b';
    bench_pair(short_names[1][5], compare_s, compare_v, &output, 8, 0);
    text[31] = 'z';
    bench_pair(short_names[1][6], strchr_s, strchr_v, &output, 8, 0);
    text[0] = 'z';
    bench_pair(short_names[1][7], strchr_s, strchr_v, &output, 8, 0);

    length = 64;
    memset(text, 'a', sizeof text);
    text[64] = 0;
    memcpy(equal_text, text, sizeof text);
    bench_pair(short_names[2][0], strlen_s, strlen_v, &output, 8, 0);
    bench_pair(short_names[2][1], strchr_s, strchr_v, &output, 8, 0);
    bench_pair(short_names[2][2], strcpy_s, strcpy_v, &output, 65, 0);
    bench_pair(short_names[2][3], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'b';
    bench_pair(short_names[2][4], compare_s, compare_v, &output, 8, 0);
    equal_text[0] = 'a';
    equal_text[63] = 'b';
    bench_pair(short_names[2][5], compare_s, compare_v, &output, 8, 0);
    text[63] = 'z';
    bench_pair(short_names[2][6], strchr_s, strchr_v, &output, 8, 0);
    text[0] = 'z';
    bench_pair(short_names[2][7], strchr_s, strchr_v, &output, 8, 0);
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
#ifdef VPERF_STABLE_LAYOUT
    bench_copy_pair("memcpy_m8_word_256", copy_word_placements, copy_m8_placements, &output, B, 0);
#else
    bench_pair("memcpy_m8_word_256", copy_word_s, copy_m8_v, &output, B, 0);
#endif
    bench_pair("memcpy_m1_word_256", copy_word_s, copy_m1_v, &output, B, 0);
    bench_pair("dot_f16_fma_n64", dot_half_s, dot_half_v, &output, 2, 0);
    bench_pair("dot_f16_fwma_n64", dot_halfwide_s, dot_halfwide_v, &output, 4, 0);
    bench_pair("dot_f16_widen_n64", dot_halfwide_s, dot_halfconvert_v, &output, 4, 0);
    bench_pair("popcount_u64_n64", popcount_s, popcount_v, &output, N * 8, 0);
    return bench_short_workloads();
}

#ifdef VEC_PERF_FP_SHAPES
#include "fp_shapes.h"

static NOINLINE void gemm_tile4_v(void)
{
    gemm_f32_tile4(af, bf, output.f32);
}
static NOINLINE void softmax_group16_v(void)
{
    softmax_f32_group16_n64(af, output.f32);
}

static uint32_t fp_bits(float value)
{
    uint32_t bits;
    memcpy(&bits, &value, sizeof bits);
    return bits;
}
static float fp_value(uint32_t bits)
{
    float value;
    memcpy(&value, &bits, sizeof value);
    return value;
}
static void fp_close(float got, float want)
{
    if (__builtin_isnan(want))
        VT_EQ(__builtin_isnan(got), 1, "FP shape NaN");
    else if (__builtin_isinf(want))
        VT_EQ(fp_bits(got), fp_bits(want), "FP shape infinity");
    else
        VT_EQ(__builtin_fabsf(got - want) <= 0.00001f * (1.0f + __builtin_fabsf(want)),
              1,
              "FP shape tolerance");
}

static void softmax_reference(const float *a, float *out, size_t n)
{
    if (!n)
        return;
    float max = a[0], sum = 0;
    for (size_t i = 1; i < n; i++)
        if (a[i] > max)
            max = a[i];
    for (size_t i = 0; i < n; i++) {
        float x = a[i] - max;
        float y = 1.0f / 720.0f;
        y = __builtin_fmaf(y, x, 1.0f / 120.0f);
        y = __builtin_fmaf(y, x, 1.0f / 24.0f);
        y = __builtin_fmaf(y, x, 1.0f / 6.0f);
        y = __builtin_fmaf(y, x, 0.5f);
        y = __builtin_fmaf(y, x, 1.0f);
        y = __builtin_fmaf(y, x, 1.0f);
        out[i] = y;
        sum += y;
    }
    float inverse = 1.0f / sum;
    for (size_t i = 0; i < n; i++)
        out[i] *= inverse;
}

static void check_fp_shapes(void)
{
    static float a[65], got[67], want[65];
    static const size_t lengths[] = {0, 1, 3, 17, 63, 64, 65};
    static const uint32_t values[] = {
        0x4b800000,
        0xcb800000,
        0x3f800001,
        0xbf800001,
        0x00000001,
        0x80000001,
        0x00800000,
        0x80800000,
        0x3f000001,
        0xbf000001,
        0x00000000,
        0x80000000,
        0x7fc00001,
        0x7f800001,
        0x7f800000,
        0xff800000,
    };
    /* Cover every tail at RNE, the measured n64 shape at every rounding mode,
     * and separate exceptional/subnormal cases without duplicating the matrix. */
    for (unsigned scenario = 0; scenario < 7; scenario++) {
        unsigned mode = scenario < 5 ? scenario : 0;
        __asm__ volatile("csrw frm, %0" ::"r"(mode) : "memory");
        for (size_t i = 0; i < 64; i++) {
            af[i] = fp_value(values[(i + mode) % (scenario == 5 ? 16 : 12)]);
            bf[i] = fp_value(values[(i * 3 + mode) % (scenario == 5 ? 16 : 12)]);
        }
        gemm_s();
        memcpy(want, output.f32, 64 * sizeof(float));
        gemm_f32_tile4(af, bf, got);
        for (size_t i = 0; i < 64; i++)
            VT_EQ(fp_bits(got[i]), fp_bits(want[i]), "tiled GEMM k order");

        for (size_t j = 0; j < sizeof lengths / sizeof lengths[0]; j++) {
            size_t n = lengths[j];
            if ((scenario > 0 && scenario < 5 && n != N) || (scenario == 5 && n != 17) ||
                (scenario == 6 && n != 65))
                continue;
            for (size_t i = 0; i < n; i++) {
                if (scenario == 6)
                    a[i] = fp_value((i & 1 ? 0x80000000 : 0) | (uint32_t) (i + 1));
                else
                    a[i] = (float) ((int) (i % 9) - 4) / 8.0f + fp_value(0x33000001);
            }
            if (scenario == 5 && n > 1)
                a[n / 2] = fp_value(0x7fc00001);
            softmax_reference(a, want, n);
            got[0] = got[n + 1] = fp_value(0xdeadbeef);
            if (n == N)
                softmax_f32_group16_n64(a, got + 1);
            else
                softmax_f32_group16(a, got + 1, n);
            VT_EQ(fp_bits(got[0]), 0xdeadbeef, "FP shape leading guard");
            VT_EQ(fp_bits(got[n + 1]), 0xdeadbeef, "FP shape tail guard");
            for (size_t i = 0; i < n; i++)
                fp_close(got[i + 1], want[i]);
        }
    }
    __asm__ volatile("csrw fcsr, zero" ::: "memory");
}

unsigned bench_fp_shapes(void)
{
    /* Use precisely the existing scalar functions and the same dyadic inputs.
     * A separate executable preserves every original method's image layout. */
    for (size_t i = 0; i < N * 8; i++) {
        af[i] = (float) ((int) (i % 9) - 4) / 8;
        bf[i] = (float) ((int) (i % 7) - 3) / 8;
    }
    bench_pair("gemm_f32_8x8x8_tile4", gemm_s, gemm_tile4_v, &output, 64 * 4, 0);
    for (size_t i = 0; i < N; i++)
        af[i] -= 2.0f;
    bench_pair(
        "softmax_poly6_f32_n64_group16", softmax_s, softmax_group16_v, &output, N * 4, 0.00001f);
    check_fp_shapes();
    vt_puts("FP shape checks=");
    vt_dec(vt_checks);
    vt_puts("\r\n");
    return bench_failures() + vt_failures;
}
#endif

__asm__(".globl vperf_a8\n.set vperf_a8, a8\n"
        ".globl vperf_b8\n.set vperf_b8, b8\n"
        ".globl vperf_a16\n.set vperf_a16, a16\n"
        ".globl vperf_b16\n.set vperf_b16, b16\n"
        ".globl vperf_a32\n.set vperf_a32, a32\n"
        ".globl vperf_b32\n.set vperf_b32, b32\n"
        ".globl vperf_a64\n.set vperf_a64, a64\n"
        ".globl vperf_b64\n.set vperf_b64, b64\n"
        ".globl vperf_af\n.set vperf_af, af\n"
        ".globl vperf_bf\n.set vperf_bf, bf\n"
        ".globl vperf_ad\n.set vperf_ad, ad\n"
        ".globl vperf_bd\n.set vperf_bd, bd\n"
        ".globl vperf_text\n.set vperf_text, text\n"
        ".globl vperf_equal_text\n.set vperf_equal_text, equal_text\n"
        ".globl vperf_output\n.set vperf_output, output\n"
        ".globl vperf_length\n.set vperf_length, length\n"
        ".globl vperf_ah\n.set vperf_ah, ah\n"
        ".globl vperf_bh\n.set vperf_bh, bh\n"
        ".globl vperf_add_s\n.set vperf_add_s, add_s\n"
        ".globl vperf_compare_s\n.set vperf_compare_s, compare_s\n"
        ".globl vperf_copy_s\n.set vperf_copy_s, copy_s\n"
        ".globl vperf_copy_v\n.set vperf_copy_v, copy_v\n"
        ".globl vperf_copy_word_s\n.set vperf_copy_word_s, copy_word_s\n"
        ".globl vperf_daxpy_s\n.set vperf_daxpy_s, daxpy_s\n"
        ".globl vperf_dot_f32_fma_s\n.set vperf_dot_f32_fma_s, dot_f32_fma_s\n"
        ".globl vperf_dot_f32_ord_s\n.set vperf_dot_f32_ord_s, dot_f32_ord_s\n"
        ".globl vperf_dot_f64_fma_s\n.set vperf_dot_f64_fma_s, dot_f64_fma_s\n"
        ".globl vperf_dot_f64_ord_s\n.set vperf_dot_f64_ord_s, dot_f64_ord_s\n"
        ".globl vperf_dot_half_s\n.set vperf_dot_half_s, dot_half_s\n"
        ".globl vperf_dot_halfwide_s\n.set vperf_dot_halfwide_s, dot_halfwide_s\n"
        ".globl vperf_dot_i16_s\n.set vperf_dot_i16_s, dot_i16_s\n"
        ".globl vperf_dot_i32_s\n.set vperf_dot_i32_s, dot_i32_s\n"
        ".globl vperf_dot_i64_s\n.set vperf_dot_i64_s, dot_i64_s\n"
        ".globl vperf_dot_i8_s\n.set vperf_dot_i8_s, dot_i8_s\n"
        ".globl vperf_dot_su8_s\n.set vperf_dot_su8_s, dot_su8_s\n"
        ".globl vperf_dot_u8_s\n.set vperf_dot_u8_s, dot_u8_s\n"
        ".globl vperf_gemm_s\n.set vperf_gemm_s, gemm_s\n"
        ".globl vperf_gemv_s\n.set vperf_gemv_s, gemv_s\n"
        ".globl vperf_layernorm_s\n.set vperf_layernorm_s, layernorm_s\n"
        ".globl vperf_mac_i16_s\n.set vperf_mac_i16_s, mac_i16_s\n"
        ".globl vperf_mac_i32_s\n.set vperf_mac_i32_s, mac_i32_s\n"
        ".globl vperf_mac_i64_s\n.set vperf_mac_i64_s, mac_i64_s\n"
        ".globl vperf_mac_i8_s\n.set vperf_mac_i8_s, mac_i8_s\n"
        ".globl vperf_max_s\n.set vperf_max_s, max_s\n"
        ".globl vperf_move_s\n.set vperf_move_s, move_s\n"
        ".globl vperf_move_v\n.set vperf_move_v, move_v\n"
        ".globl vperf_popcount_s\n.set vperf_popcount_s, popcount_s\n"
        ".globl vperf_saxpy_s\n.set vperf_saxpy_s, saxpy_s\n"
        ".globl vperf_set_s\n.set vperf_set_s, set_s\n"
        ".globl vperf_set_v\n.set vperf_set_v, set_v\n"
        ".globl vperf_softmax_s\n.set vperf_softmax_s, softmax_s\n"
        ".globl vperf_strchr_s\n.set vperf_strchr_s, strchr_s\n"
        ".globl vperf_strcpy_s\n.set vperf_strcpy_s, strcpy_s\n"
        ".globl vperf_stride_s\n.set vperf_stride_s, stride_s\n"
        ".globl vperf_strlen_s\n.set vperf_strlen_s, strlen_s\n"
        ".globl vperf_sum_s\n.set vperf_sum_s, sum_s\n");

#ifdef VSTR_STABLE_LAYOUT
/* Keep the original callbacks in their existing slots. */
__asm__(".weak sum_v, max_v, set_v, stride_v, mac_i16_v\n"
        ".globl sum_v_layout, max_v_layout, set_v_layout, stride_v_layout, mac_i16_v_layout\n"
        ".set sum_v_layout, sum_v\n"
        ".set max_v_layout, max_v\n"
        ".set set_v_layout, set_v\n"
        ".set stride_v_layout, stride_v\n"
        ".set mac_i16_v_layout, mac_i16_v\n");
__asm__(".weak daxpy_v, layernorm_v, copy_m1_v, copy_m8_v, popcount_v\n"
        ".globl daxpy_v_layout, layernorm_v_layout, copy_m1_v_layout\n"
        ".globl copy_m8_v_layout, popcount_v_layout\n"
        ".set daxpy_v_layout, daxpy_v\n"
        ".set layernorm_v_layout, layernorm_v\n"
        ".set copy_m1_v_layout, copy_m1_v\n"
        ".set copy_m8_v_layout, copy_m8_v\n"
        ".set popcount_v_layout, popcount_v\n");
#endif
