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

/*
 * RVV kernels from ggml/src/ggml-cpu/arch/riscv/{quants.c,repack.cpp}
 * at llama.cpp 08c00f2becc85024ef5cb4d705e402bf9a65b0a0.
 * Only the vector branches are built. The local block types use _Float16
 * directly for the half loads and conversions from simd-mappings.h.
 *
 * MIT License
 *
 * Copyright (c) 2023-2026 The ggml authors
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

#include "kernels.h"
#include <riscv_vector.h>

#define QK4_0 32
#define QK8_0 32
#define GGML_RESTRICT restrict
#define GGML_CPU_FP16_TO_FP32(x) ((float) (x))
#define UNUSED(x) ((void) (x))

typedef struct {
    _Float16 d;
    uint8_t qs[16];
} block_q4_0;
typedef struct {
    _Float16 d;
    int8_t qs[32];
} block_q8_0;
typedef struct {
    _Float16 d[16];
    int8_t qs[16 * 16];
} block_q4_0x16;
typedef struct {
    _Float16 d[16];
    int8_t qs[16 * 32];
} block_q8_0x16;

void ggml_vec_dot_q4_0_q8_0(int n,
                            float *GGML_RESTRICT s,
                            size_t bs,
                            const void *GGML_RESTRICT vx,
                            size_t bx,
                            const void *GGML_RESTRICT vy,
                            size_t by,
                            int nrc)
{
    const int qk = QK8_0;
    const int nb = n / qk;

    UNUSED(nrc);
    UNUSED(bx);
    UNUSED(by);
    UNUSED(bs);

    const block_q4_0 *GGML_RESTRICT x = vx;
    const block_q8_0 *GGML_RESTRICT y = vy;

    int ib = 0;
    float sumf = 0;

    size_t vl = qk / 2;

    for (; ib < nb; ++ib) {
        vuint8m1_t tx = __riscv_vle8_v_u8m1(x[ib].qs, vl);

        vint8m1_t y0 = __riscv_vle8_v_i8m1(y[ib].qs, vl);
        vint8m1_t y1 = __riscv_vle8_v_i8m1(y[ib].qs + 16, vl);

        vuint8m1_t x_a = __riscv_vand_vx_u8m1(tx, 0x0F, vl);
        vuint8m1_t x_l = __riscv_vsrl_vx_u8m1(tx, 0x04, vl);

        vint8m1_t x_ai = __riscv_vreinterpret_v_u8m1_i8m1(x_a);
        vint8m1_t x_li = __riscv_vreinterpret_v_u8m1_i8m1(x_l);

        vint8m1_t v0 = __riscv_vsub_vx_i8m1(x_ai, 8, vl);
        vint8m1_t v1 = __riscv_vsub_vx_i8m1(x_li, 8, vl);

        vint16m2_t vec_mul1 = __riscv_vwmul_vv_i16m2(v0, y0, vl);
        vint16m2_t vec_mul2 = __riscv_vwmacc_vv_i16m2(vec_mul1, v1, y1, vl);

        vint32m1_t vec_zero = __riscv_vmv_v_x_i32m1(0, vl);
        vint32m1_t vs2 = __riscv_vwredsum_vs_i16m2_i32m1(vec_mul2, vec_zero, vl);

        int sumi = __riscv_vmv_x_s_i32m1_i32(vs2);

        sumf += sumi * GGML_CPU_FP16_TO_FP32(x[ib].d) * GGML_CPU_FP16_TO_FP32(y[ib].d);
    }

    *s = sumf;
}

void ggml_vec_dot_q8_0_q8_0(int n,
                            float *GGML_RESTRICT s,
                            size_t bs,
                            const void *GGML_RESTRICT vx,
                            size_t bx,
                            const void *GGML_RESTRICT vy,
                            size_t by,
                            int nrc)
{
    const int qk = QK8_0;
    const int nb = n / qk;

    UNUSED(nrc);
    UNUSED(bx);
    UNUSED(by);
    UNUSED(bs);

    const block_q8_0 *GGML_RESTRICT x = vx;
    const block_q8_0 *GGML_RESTRICT y = vy;

    int ib = 0;
    float sumf = 0;

    size_t vl = qk;

    for (; ib < nb; ++ib) {
        vint8m2_t bx_0 = __riscv_vle8_v_i8m2(x[ib].qs, vl);
        vint8m2_t by_0 = __riscv_vle8_v_i8m2(y[ib].qs, vl);

        vint16m4_t vw_mul = __riscv_vwmul_vv_i16m4(bx_0, by_0, vl);

        vint32m1_t v_zero = __riscv_vmv_v_x_i32m1(0, vl);
        vint32m1_t v_sum = __riscv_vwredsum_vs_i16m4_i32m1(vw_mul, v_zero, vl);

        int sumi = __riscv_vmv_x_s_i32m1_i32(v_sum);

        sumf += sumi * (GGML_CPU_FP16_TO_FP32(x[ib].d) * GGML_CPU_FP16_TO_FP32(y[ib].d));
    }

    *s = sumf;
}

void ggml_gemv_q4_0_16x1_q8_0(int n,
                              float *GGML_RESTRICT s,
                              size_t bs,
                              const void *GGML_RESTRICT vx,
                              const void *GGML_RESTRICT vy,
                              int nr,
                              int nc)
{
    const int qk = QK8_0;
    const int nb = n / qk;
    const int ncols_interleaved = 16;

    UNUSED(bs);
    UNUSED(nr);

    const block_q8_0 *a_ptr = (const block_q8_0 *) vy;
    for (int x = 0; x < nc / ncols_interleaved; x++) {
        const block_q4_0x16 *b_ptr = (const block_q4_0x16 *) vx + (x * nb);

        vfloat32m2_t sumf = __riscv_vfmv_v_f_f32m2(0.0f, 16);

        for (int l = 0; l < nb; l++) {
            vint16m1_t sumi_0_lo_16 = __riscv_vmv_v_x_i16m1(0.0f, 16);
            vint16m1_t sumi_0_hi_16 = __riscv_vmv_v_x_i16m1(0.0f, 16);

            for (int i = 0; i < QK4_0 / 2; i++) {
                const vint8mf2_t b_0_packed =
                    __riscv_vle8_v_i8mf2((const int8_t *) &b_ptr[l].qs[i * 16], 16);
                const vint8mf2_t b_0_lo =
                    __riscv_vsra_vx_i8mf2(__riscv_vsll_vx_i8mf2(b_0_packed, 4, 16), 4, 16);
                const vint8mf2_t b_0_hi = __riscv_vsra_vx_i8mf2(b_0_packed, 4, 16);

                sumi_0_lo_16 = __riscv_vwmacc_vx_i16m1(sumi_0_lo_16, a_ptr[l].qs[i], b_0_lo, 16);
                sumi_0_hi_16 =
                    __riscv_vwmacc_vx_i16m1(sumi_0_hi_16, a_ptr[l].qs[16 + i], b_0_hi, 16);
            }

            const vint32m2_t sumi = __riscv_vwadd_vv_i32m2(sumi_0_lo_16, sumi_0_hi_16, 16);

            const vfloat16m1_t b_d = __riscv_vle16_v_f16m1((const _Float16 *) b_ptr[l].d, 16);
            const vfloat32m2_t d_0 = __riscv_vfwmul_vf_f32m2(b_d, a_ptr[l].d, 16);

            sumf = __riscv_vfmacc_vv_f32m2(sumf, __riscv_vfcvt_f_x_v_f32m2(sumi, 16), d_0, 16);
        }

        __riscv_vse32_v_f32m2(s + x * 16, sumf, 16);
    }
}

void ggml_gemv_q8_0_16x1_q8_0(int n,
                              float *GGML_RESTRICT s,
                              size_t bs,
                              const void *GGML_RESTRICT vx,
                              const void *GGML_RESTRICT vy,
                              int nr,
                              int nc)
{
    const int qk = QK8_0;
    const int nb = n / qk;
    const int ncols_interleaved = 16;

    UNUSED(bs);
    UNUSED(nr);

    const block_q8_0 *a_ptr = (const block_q8_0 *) vy;
    for (int x = 0; x < nc / ncols_interleaved; x++) {
        const block_q8_0x16 *b_ptr = (const block_q8_0x16 *) vx + (x * nb);

        vfloat32m2_t sumf = __riscv_vfmv_v_f_f32m2(0.0f, 16);

        for (int l = 0; l < nb; l++) {
            vint32m2_t sumi = __riscv_vmv_v_x_i32m2(0.0f, 16);

            for (int i = 0; i < QK8_0; i++) {
                const vint8mf2_t b_0 =
                    __riscv_vle8_v_i8mf2((const int8_t *) &b_ptr[l].qs[i * 16], 16);

                sumi = __riscv_vwadd_wv_i32m2(
                    sumi, __riscv_vwmul_vx_i16m1(b_0, a_ptr[l].qs[i], 16), 16);
            }

            const vfloat16m1_t b_d = __riscv_vle16_v_f16m1((const _Float16 *) b_ptr[l].d, 16);
            const vfloat32m2_t d_0 = __riscv_vfwmul_vf_f32m2(b_d, a_ptr[l].d, 16);

            sumf = __riscv_vfmacc_vv_f32m2(sumf, __riscv_vfcvt_f_x_v_f32m2(sumi, 16), d_0, 16);
        }

        __riscv_vse32_v_f32m2(s + x * 16, sumf, 16);
    }
}
