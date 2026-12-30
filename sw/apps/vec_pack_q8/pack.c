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

#include "pack.h"
#include <riscv_vector.h>

/* Four 32-value rows. Each half scale precedes the interleaved groups of
 * four samples. Use the unrounded FP32 scale for the reciprocal. */
static inline vint32m1_t group(const float *x, _Float16 *scale)
{
    vfloat32m4_t v = __riscv_vle32_v_f32m4(x, 32);
    vfloat32m1_t z = __riscv_vfmv_s_f_f32m1(0.0f, 1);
    float amax = __riscv_vfmv_f_s_f32m1_f32(
        __riscv_vfredmax_vs_f32m4_f32m1(__riscv_vfabs_v_f32m4(v, 32), z, 32));
    float d = amax / 127.0f;
    *scale = (_Float16) d;
    float inv = d ? 1.0f / d : 0.0f;
    vfloat32m4_t a = __riscv_vfmul_vf_f32m4(v, inv, 32);
    /* RMM (4) handles both signs of halfway values. */
    vint16m2_t w = __riscv_vfncvt_x_f_w_i16m2_rm(a, 4, 32);
    return __riscv_vreinterpret_v_i8m1_i32m1(__riscv_vncvt_x_x_w_i8m1(w, 32));
}

void pack_q8x4(const float *x, void *dst, int64_t k)
{
    /* Each register contains eight live words. The holes at VLEN
     * 512 stay outside all gather indices. */
    vuint32m4_t iota = __riscv_vid_v_u32m4(32);
    vuint32m4_t row = __riscv_vand_vx_u32m4(iota, 3, 32);
    vuint32m4_t base = __riscv_vsll_vx_u32m4(row, __riscv_vlenb() == 32 ? 3 : 4, 32);
    vuint32m4_t offset = __riscv_vsrl_vx_u32m4(iota, 2, 32);
    vuint32m4_t index = __riscv_vor_vv_u32m4(base, offset, 32);
    for (int64_t i = 0; i < k; i += 32) {
        _Float16 *scale = (_Float16 *) dst + i / 32 * 68;
        vint32m1_t a = group(x + i, scale);
        vint32m1_t b = group(x + i + k, scale + 1);
        vint32m1_t c = group(x + i + k * 2, scale + 2);
        vint32m1_t d = group(x + i + k * 3, scale + 3);
        vint32m4_t rows = __riscv_vlmul_ext_v_i32m1_i32m4(a);
        rows = __riscv_vset_v_i32m1_i32m4(rows, 1, b);
        rows = __riscv_vset_v_i32m1_i32m4(rows, 2, c);
        rows = __riscv_vset_v_i32m1_i32m4(rows, 3, d);
        vint32m4_t words = __riscv_vrgather_vv_i32m4(rows, index, 32);
        __riscv_vse32_v_i32m4((int32_t *) (scale + 4), words, 32);
    }
}
