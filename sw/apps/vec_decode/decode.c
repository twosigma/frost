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

#include "decode.h"
#include <riscv_vector.h>

/* Fold four 16-lane subtotals together. Each stage reinterprets two
 * neighbors as one 64-bit word and adds its low and high floats. The
 * four results stay independent through the final vector store. */
#define PAIRS(src, dst, x, n)                                                                      \
    __riscv_vfadd_vv_f32##dst(                                                                     \
        __riscv_vreinterpret_v_u32##dst##_f32##dst(                                                \
            __riscv_vnsrl_wx_u32##dst(__riscv_vreinterpret_v_u32##src##_u64##src(                  \
                                          __riscv_vreinterpret_v_f32##src##_u32##src(x)),          \
                                      0,                                                           \
                                      n)),                                                         \
        __riscv_vreinterpret_v_u32##dst##_f32##dst(                                                \
            __riscv_vnsrl_wx_u32##dst(__riscv_vreinterpret_v_u32##src##_u64##src(                  \
                                          __riscv_vreinterpret_v_f32##src##_u32##src(x)),          \
                                      32,                                                          \
                                      n)),                                                         \
        n)

static inline void
finish(float *out, size_t count, vfloat32m2_t a, vfloat32m2_t b, vfloat32m2_t c, vfloat32m2_t d)
{
    vfloat32m8_t v = __riscv_vundefined_f32m8();
    if (__riscv_vlenb() == 32) {
        v = __riscv_vset_v_f32m2_f32m8(v, 0, a);
        v = __riscv_vset_v_f32m2_f32m8(v, 1, b);
        v = __riscv_vset_v_f32m2_f32m8(v, 2, c);
        v = __riscv_vset_v_f32m2_f32m8(v, 3, d);
    } else {
        /* Each partial occupies the first register of a pair at VLEN 512.
         * Concatenate those registers before reducing 64 adjacent lanes. */
        vfloat32m4_t packed = __riscv_vundefined_f32m4();
        packed = __riscv_vset_v_f32m1_f32m4(packed, 0, __riscv_vget_v_f32m2_f32m1(a, 0));
        packed = __riscv_vset_v_f32m1_f32m4(packed, 1, __riscv_vget_v_f32m2_f32m1(b, 0));
        packed = __riscv_vset_v_f32m1_f32m4(packed, 2, __riscv_vget_v_f32m2_f32m1(c, 0));
        packed = __riscv_vset_v_f32m1_f32m4(packed, 3, __riscv_vget_v_f32m2_f32m1(d, 0));
        v = __riscv_vlmul_ext_v_f32m4_f32m8(packed);
    }
    vfloat32m4_t p = PAIRS(m8, m4, v, 32);
    vfloat32m2_t q = PAIRS(m4, m2, p, 16);
    vfloat32m1_t r = PAIRS(m2, m1, q, 8);
    __riscv_vse32_v_f32mf2(out, PAIRS(m1, mf2, r, 4), count);
}

static inline vfloat32m2_t load16(const _Float16 *row)
{
    return __riscv_vfwcvt_f_f_v_f32m2(__riscv_vle16_v_f16m1(row, 16), 16);
}

static inline vfloat32m2_t
dot16(const _Float16 *row, vfloat32m2_t a, vfloat32m2_t b, vfloat32m2_t c)
{
    vfloat32m2_t sum = __riscv_vfmul_vv_f32m2(load16(row), a, 16);
    sum = __riscv_vfmacc_vv_f32m2(sum, load16(row + 16), b, 16);
    return __riscv_vfmacc_vv_f32m2(sum, load16(row + 32), c, 16);
}

static inline vfloat32m2_t
rounded(const _Float16 *row, vfloat16m1_t a, vfloat16m1_t b, vfloat16m1_t c)
{
    vfloat32m2_t sum = __riscv_vfwmul_vv_f32m2(__riscv_vle16_v_f16m1(row, 16), a, 16);
    sum = __riscv_vfwmacc_vv_f32m2(sum, __riscv_vle16_v_f16m1(row + 16, 16), b, 16);
    return __riscv_vfwmacc_vv_f32m2(sum, __riscv_vle16_v_f16m1(row + 32, 16), c, 16);
}

static inline vfloat32m2_t dot32(const float *row, vfloat32m2_t a, vfloat32m2_t b, vfloat32m2_t c)
{
    vfloat32m2_t sum = __riscv_vfmul_vv_f32m2(__riscv_vle32_v_f32m2(row, 16), a, 16);
    sum = __riscv_vfmacc_vv_f32m2(sum, __riscv_vle32_v_f32m2(row + 16, 16), b, 16);
    return __riscv_vfmacc_vv_f32m2(sum, __riscv_vle32_v_f32m2(row + 32, 16), c, 16);
}

/* Duplicate the final valid row only in the unobserved lanes of a tail. */
#define KEY(i) (k + (base + ((i) < count ? (i) : count - 1)) * stride)
#define SCORES(fn, a, b, c)                                                                        \
    for (size_t base = 0; base < n; base += 4) {                                                   \
        size_t count = n - base < 4 ? n - base : 4;                                                \
        finish(out + base,                                                                         \
               count,                                                                              \
               fn(KEY(0), a, b, c),                                                                \
               fn(KEY(1), a, b, c),                                                                \
               fn(KEY(2), a, b, c),                                                                \
               fn(KEY(3), a, b, c));                                                               \
    }

void scores16(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t n, int round_input)
{
    vfloat32m2_t a = __riscv_vle32_v_f32m2(q, 16);
    vfloat32m2_t b = __riscv_vle32_v_f32m2(q + 16, 16);
    vfloat32m2_t c = __riscv_vle32_v_f32m2(q + 32, 16);
    if (round_input) {
        vfloat16m1_t x = __riscv_vfncvt_f_f_w_f16m1(a, 16);
        vfloat16m1_t y = __riscv_vfncvt_f_f_w_f16m1(b, 16);
        vfloat16m1_t z = __riscv_vfncvt_f_f_w_f16m1(c, 16);
        SCORES(rounded, x, y, z)
    } else {
        SCORES(dot16, a, b, c)
    }
}

void scores32(float *out, const float *k, size_t stride, const float *q, size_t n)
{
    vfloat32m2_t a = __riscv_vle32_v_f32m2(q, 16);
    vfloat32m2_t b = __riscv_vle32_v_f32m2(q + 16, 16);
    vfloat32m2_t c = __riscv_vle32_v_f32m2(q + 32, 16);
    SCORES(dot32, a, b, c)
}

void values16(
    float *out, const _Float16 *v, size_t stride, const float *p, size_t n, int round_input)
{
    vfloat32m8_t sum = __riscv_vfmv_v_f_f32m8(0, 48);
    for (size_t i = 0; i < n; ++i) {
        vfloat16m4_t row = __riscv_vle16_v_f16m4(v + i * stride, 48);
        if (round_input)
            sum = __riscv_vfwmacc_vf_f32m8(sum, (_Float16) p[i], row, 48);
        else
            sum = __riscv_vfmacc_vf_f32m8(sum, p[i], __riscv_vfwcvt_f_f_v_f32m8(row, 48), 48);
    }
    __riscv_vse32_v_f32m8(out, sum, 48);
}

void values32(float *out, const float *v, size_t stride, const float *p, size_t n)
{
    vfloat32m8_t sum = __riscv_vfmv_v_f_f32m8(0, 48);
    for (size_t i = 0; i < n; ++i)
        sum = __riscv_vfmacc_vf_f32m8(sum, p[i], __riscv_vle32_v_f32m8(v + i * stride, 48), 48);
    __riscv_vse32_v_f32m8(out, sum, 48);
}

static inline float sum_lanes(vfloat32m2_t x, size_t n)
{
    return __riscv_vfmv_f_s_f32m1_f32(
        __riscv_vfredusum_vs_f32m2_f32m1(x, __riscv_vfmv_s_f_f32m1(0, 1), n));
}

static inline float maximum(vfloat32m2_t x, size_t n)
{
    return __riscv_vfmv_f_s_f32m1_f32(
        __riscv_vfredmax_vs_f32m2_f32m1(x, __riscv_vfmv_s_f_f32m1(-__builtin_inff(), 1), n));
}

/* Softmax only needs exp(x) for x <= 0. Reduce to the nearest multiple
 * of log(2), apply a seventh-degree Taylor polynomial to the residual
 * and restore the power of two. Drop terms below exp(-87). RNE only. */
static vfloat32m2_t exponential(vfloat32m2_t x, size_t n)
{
    vbool16_t tiny = __riscv_vmflt_vf_f32m2_b16(x, -87, n);
    x = __riscv_vfmax_vf_f32m2(x, -87, n);
    /* At 1.5 * 2^23 the FP32 spacing is one. A single fused operation
     * rounds x / log(2) to that grid. The bias is divisible by 512,
     * so only the rounded integer contributes to the low nine bits.
     * For x in [-87, 0] its value lies in [-126, 0]. */
    const float bias = 0x1.8p23f;
    vfloat32m2_t grid =
        __riscv_vfmacc_vf_f32m2(__riscv_vfmv_v_f_f32m2(bias, n), 0x1.715476p0f, x, n);
    vint32m2_t power = __riscv_vreinterpret_v_f32m2_i32m2(grid);
    vfloat32m2_t r =
        __riscv_vfnmsac_vf_f32m2(x, 0x1.62e43p-1f, __riscv_vfsub_vf_f32m2(grid, bias, n), n);
    vfloat32m2_t y = __riscv_vfmv_v_f_f32m2(1.0f / 5040, n);
    static const float coeff[] = {1.0f / 720, 1.0f / 120, 1.0f / 24, 1.0f / 6, 0.5f, 1, 1};
    for (unsigned i = 0; i < sizeof coeff / sizeof *coeff; ++i)
        y = __riscv_vfmacc_vv_f32m2(__riscv_vfmv_v_f_f32m2(coeff[i], n), y, r, n);
    vint32m2_t exp = __riscv_vsll_vx_i32m2(__riscv_vadd_vx_i32m2(power, 127, n), 23, n);
    y = __riscv_vfmul_vv_f32m2(y, __riscv_vreinterpret_v_i32m2_f32m2(exp), n);
    return __riscv_vfmerge_vfm_f32m2(y, 0, tiny, n);
}

int normalize_scores(float *scores, size_t n, float scale)
{
    if (!n)
        return 0;
    /* Keep the maxima and partial sums in lanes across all chunks.
     * Preserve earlier lanes when the final chunk is shorter. */
    size_t lanes = __riscv_vsetvl_e32m2(n);
    vfloat32m2_t maxima = __riscv_vle32_v_f32m2(scores, lanes);
    for (size_t i = lanes; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t x = __riscv_vle32_v_f32m2(scores + i, vl);
        maxima = __riscv_vfmax_vv_f32m2_tu(maxima, maxima, x, vl);
        i += vl;
    }
    float max = maximum(maxima, lanes);
    if (max == -__builtin_inff())
        return 0;
    vfloat32m2_t sums = __riscv_vfmv_v_f_f32m2(0, lanes);
    for (size_t i = 0; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t z = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(scores + i, vl), max, vl);
        vfloat32m2_t e = exponential(__riscv_vfmul_vf_f32m2(z, scale, vl), vl);
        __riscv_vse32_v_f32m2(scores + i, e, vl);
        sums = __riscv_vfadd_vv_f32m2_tu(sums, sums, e, vl);
        i += vl;
    }
    float inv = 1 / sum_lanes(sums, lanes);
    for (size_t i = 0; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t x = __riscv_vle32_v_f32m2(scores + i, vl);
        __riscv_vse32_v_f32m2(scores + i, __riscv_vfmul_vf_f32m2(x, inv, vl), vl);
        i += vl;
    }
    return 1;
}

void normalize_layer(float *x, const float *gain, const float *bias, size_t n, float eps, int rms)
{
    float mean = 0;
    if (!rms) {
        for (size_t i = 0; i < n;) {
            size_t vl = __riscv_vsetvl_e32m2(n - i);
            mean += sum_lanes(__riscv_vle32_v_f32m2(x + i, vl), vl);
            i += vl;
        }
        mean /= n;
    }
    float squares = 0;
    for (size_t i = 0; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t d = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(x + i, vl), mean, vl);
        squares += sum_lanes(__riscv_vfmul_vv_f32m2(d, d, vl), vl);
        i += vl;
    }
    float scale;
    __asm__("fsqrt.s %0, %1" : "=f"(scale) : "f"(squares / n + eps));
    scale = 1 / scale;
    for (size_t i = 0; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t d = __riscv_vfsub_vf_f32m2(__riscv_vle32_v_f32m2(x + i, vl), mean, vl);
        vfloat32m2_t y = __riscv_vfmul_vv_f32m2(
            __riscv_vfmul_vf_f32m2(d, scale, vl), __riscv_vle32_v_f32m2(gain + i, vl), vl);
        if (bias)
            y = __riscv_vfadd_vv_f32m2(y, __riscv_vle32_v_f32m2(bias + i, vl), vl);
        __riscv_vse32_v_f32m2(x + i, y, vl);
        i += vl;
    }
}

void rotate_pairs(float *x, const float *cosine, const float *sine, size_t pairs)
{
    for (size_t i = 0; i < pairs;) {
        size_t vl = __riscv_vsetvl_e32m2(pairs - i);
        vfloat32m2x2_t xy = __riscv_vlseg2e32_v_f32m2x2(x + 2 * i, vl);
        vfloat32m2_t a = __riscv_vget_v_f32m2x2_f32m2(xy, 0);
        vfloat32m2_t b = __riscv_vget_v_f32m2x2_f32m2(xy, 1);
        vfloat32m2_t c = __riscv_vle32_v_f32m2(cosine + i, vl);
        vfloat32m2_t s = __riscv_vle32_v_f32m2(sine + i, vl);
        vfloat32m2_t u = __riscv_vfnmsac_vv_f32m2(__riscv_vfmul_vv_f32m2(a, c, vl), b, s, vl);
        vfloat32m2_t v = __riscv_vfmacc_vv_f32m2(__riscv_vfmul_vv_f32m2(b, c, vl), a, s, vl);
        xy = __riscv_vset_v_f32m2_f32m2x2(xy, 0, u);
        xy = __riscv_vset_v_f32m2_f32m2x2(xy, 1, v);
        __riscv_vsseg2e32_v_f32m2x2(x + 2 * i, xy, vl);
        i += vl;
    }
}

size_t sample_greedy(const float *logits, size_t n)
{
    float best = -__builtin_inff();
    size_t index = 0;
    for (size_t i = 0; i < n;) {
        size_t vl = __riscv_vsetvl_e32m2(n - i);
        vfloat32m2_t v = __riscv_vle32_v_f32m2(logits + i, vl);
        float m = maximum(v, vl);
        if (m > best) {
            best = m;
            index = i + __riscv_vfirst_m_b16(__riscv_vmfeq_vf_f32m2_b16(v, m, vl), vl);
        }
        i += vl;
    }
    return index;
}
