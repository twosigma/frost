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

#include "fp_shapes.h"
#include <riscv_vector.h>
#include <stdint.h>

/* Five coefficient groups, x and y use 28 registers at m4. Reduction seeds
 * use m1 registers. Initialize constants at the maximum logical strip size;
 * shortening a tail cannot overwrite a later strip's constants. */
#define SOFTMAX(NAME, M, CAP)                                                                      \
    static inline __attribute__((always_inline)) void NAME(const float *a, float *out, size_t n)   \
    {                                                                                              \
        if (!n)                                                                                    \
            return;                                                                                \
        size_t full = __riscv_vsetvl_e32##M(CAP);                                                  \
        vfloat32m1_t max = __riscv_vfmv_v_f_f32m1(a[0], 1);                                        \
        for (size_t i = 1, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            max = __riscv_vfredmax_vs_f32##M##_f32m1(__riscv_vle32_v_f32##M(a + i, vl), max, vl);  \
        }                                                                                          \
        float m = __riscv_vfmv_f_s_f32m1_f32(max);                                                 \
        vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);                                           \
        vfloat32##M##_t c120 = __riscv_vfmv_v_f_f32##M(1.0f / 120.0f, full);                       \
        vfloat32##M##_t c24 = __riscv_vfmv_v_f_f32##M(1.0f / 24.0f, full);                         \
        vfloat32##M##_t c6 = __riscv_vfmv_v_f_f32##M(1.0f / 6.0f, full);                           \
        vfloat32##M##_t half = __riscv_vfmv_v_f_f32##M(0.5f, full);                                \
        vfloat32##M##_t one = __riscv_vfmv_v_f_f32##M(1.0f, full);                                 \
        for (size_t i = 0, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            vfloat32##M##_t x = __riscv_vfsub_vf_f32##M(__riscv_vle32_v_f32##M(a + i, vl), m, vl); \
            vfloat32##M##_t y = __riscv_vfmv_v_f_f32##M(1.0f / 720.0f, vl);                        \
            y = __riscv_vfmadd_vv_f32##M(y, x, c120, vl);                                          \
            y = __riscv_vfmadd_vv_f32##M(y, x, c24, vl);                                           \
            y = __riscv_vfmadd_vv_f32##M(y, x, c6, vl);                                            \
            y = __riscv_vfmadd_vv_f32##M(y, x, half, vl);                                          \
            y = __riscv_vfmadd_vv_f32##M(y, x, one, vl);                                           \
            y = __riscv_vfmadd_vv_f32##M(y, x, one, vl);                                           \
            __riscv_vse32_v_f32##M(out + i, y, vl);                                                \
            sum = __riscv_vfredusum_vs_f32##M##_f32m1(y, sum, vl);                                 \
        }                                                                                          \
        float inverse = 1.0f / __riscv_vfmv_f_s_f32m1_f32(sum);                                    \
        for (size_t i = 0, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            __riscv_vse32_v_f32##M(                                                                \
                out + i,                                                                           \
                __riscv_vfmul_vf_f32##M(__riscv_vle32_v_f32##M(out + i, vl), inverse, vl),         \
                vl);                                                                               \
        }                                                                                          \
    }

#define LAYERNORM(NAME, M, CAP)                                                                    \
    static inline __attribute__((always_inline)) void NAME(const float *a, float *out, size_t n)   \
    {                                                                                              \
        if (!n)                                                                                    \
            return;                                                                                \
        size_t full = __riscv_vsetvl_e32##M(CAP);                                                  \
        vfloat32m1_t sum = __riscv_vfmv_v_f_f32m1(0, 1);                                           \
        for (size_t i = 0, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            sum = __riscv_vfredusum_vs_f32##M##_f32m1(__riscv_vle32_v_f32##M(a + i, vl), sum, vl); \
        }                                                                                          \
        float mean = __riscv_vfmv_f_s_f32m1_f32(sum) / n;                                          \
        sum = __riscv_vfmv_v_f_f32m1(0, 1);                                                        \
        for (size_t i = 0, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            vfloat32##M##_t x =                                                                    \
                __riscv_vfsub_vf_f32##M(__riscv_vle32_v_f32##M(a + i, vl), mean, vl);              \
            sum = __riscv_vfredusum_vs_f32##M##_f32m1(__riscv_vfmul_vv_f32##M(x, x, vl), sum, vl); \
        }                                                                                          \
        float inverse = 1.0f / __builtin_sqrtf(__riscv_vfmv_f_s_f32m1_f32(sum) / n + 0.00001f);    \
        vfloat32##M##_t bias = __riscv_vfmv_v_f_f32##M(0.125f, full);                              \
        for (size_t i = 0, vl; i < n; i += vl) {                                                   \
            size_t left = (CAP) == (size_t) -1 ? n - i : (n - i < full ? n - i : full);            \
            vl = __riscv_vsetvl_e32##M(left);                                                      \
            vfloat32##M##_t x =                                                                    \
                __riscv_vfsub_vf_f32##M(__riscv_vle32_v_f32##M(a + i, vl), mean, vl);              \
            x = __riscv_vfmul_vf_f32##M(x, inverse, vl);                                           \
            x = __riscv_vfmadd_vf_f32##M(x, 0.75f, bias, vl);                                      \
            __riscv_vse32_v_f32##M(out + i, x, vl);                                                \
        }                                                                                          \
    }

SOFTMAX(softmax_hoist_impl, m1, (size_t) -1)
SOFTMAX(softmax_group16_m1, m1, 16)
SOFTMAX(softmax_group16_m2, m2, 16)
SOFTMAX(softmax_group16_m4, m4, 16)
LAYERNORM(layernorm_hoist_impl, m1, (size_t) -1)
LAYERNORM(layernorm_group16_m1, m1, 16)
LAYERNORM(layernorm_group16_m2, m2, 16)
LAYERNORM(layernorm_group16_m4, m4, 16)

void softmax_f32_hoist(const float *a, float *out, size_t n)
{
    softmax_hoist_impl(a, out, n);
}
void softmax_f32_hoist_n64(const float *a, float *out)
{
    softmax_hoist_impl(a, out, 64);
}
void softmax_f32_group16(const float *a, float *out, size_t n)
{
    size_t bytes;
    __asm__("csrr %0, vlenb" : "=r"(bytes));
    if (bytes == 16)
        softmax_group16_m4(a, out, n);
    else if (bytes == 32)
        softmax_group16_m2(a, out, n);
    else
        softmax_group16_m1(a, out, n);
}
void softmax_f32_group16_n64(const float *a, float *out)
{
    size_t bytes;
    __asm__("csrr %0, vlenb" : "=r"(bytes));
    if (bytes == 16)
        softmax_group16_m4(a, out, 64);
    else if (bytes == 32)
        softmax_group16_m2(a, out, 64);
    else
        softmax_group16_m1(a, out, 64);
}
void layernorm_f32_hoist(const float *a, float *out, size_t n)
{
    layernorm_hoist_impl(a, out, n);
}
void layernorm_f32_hoist_n64(const float *a, float *out)
{
    layernorm_hoist_impl(a, out, 64);
}
void layernorm_f32_group16(const float *a, float *out, size_t n)
{
    size_t bytes;
    __asm__("csrr %0, vlenb" : "=r"(bytes));
    if (bytes == 16)
        layernorm_group16_m4(a, out, n);
    else if (bytes == 32)
        layernorm_group16_m2(a, out, n);
    else
        layernorm_group16_m1(a, out, n);
}
void layernorm_f32_group16_n64(const float *a, float *out)
{
    size_t bytes;
    __asm__("csrr %0, vlenb" : "=r"(bytes));
    if (bytes == 16)
        layernorm_group16_m4(a, out, 64);
    else if (bytes == 32)
        layernorm_group16_m2(a, out, 64);
    else
        layernorm_group16_m1(a, out, 64);
}
