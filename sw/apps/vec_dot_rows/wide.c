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

/* Widen one product per row to i16, then add it to the i32 subtotal.
 * The pair (-128 * -128) + (-128 * -128) cannot be summed in i16. */

#include "rows.h"
#include <riscv_vector.h>

static inline void
wide(int n, float *s, const void *weights, const void *input, size_t vl, int bits)
{
    const int8_t *w = weights, *x = input;
    const _Float16 *dw = (const _Float16 *) (w + n * vl * bits / 8);
    const _Float16 *dx = (const _Float16 *) (x + n);
    vfloat32m1_t acc = __riscv_vfmv_v_f_f32m1(0, vl);
    for (int b = 0; b < n / 32; b++) {
        vint32m1_t sum = __riscv_vmv_v_x_i32m1(0, vl);
        for (int j = 0; j < 4 * bits; j++, w += vl) {
            vint8mf4_t a = __riscv_vle8_v_i8mf4(w, vl);
            if (bits == 4) {
                vint8mf4_t hi = __riscv_vsra_vx_i8mf4(a, 4, vl);
                vint16mf2_t p = __riscv_vwmul_vx_i16mf2(hi, x[j + 16], vl);
                sum = __riscv_vwadd_wv_i32m1(sum, p, vl);
                a = __riscv_vsub_vx_i8mf4(__riscv_vand_vx_i8mf4(a, 15, vl), 8, vl);
            }
            vint16mf2_t p = __riscv_vwmul_vx_i16mf2(a, x[j], vl);
            sum = __riscv_vwadd_wv_i32m1(sum, p, vl);
        }
        vfloat16mf2_t scale = __riscv_vle16_v_f16mf2(dw, vl);
        vfloat32m1_t factor = __riscv_vfwmul_vf_f32m1(scale, dx[b], vl);
        acc = __riscv_vfmacc_vv_f32m1(acc, __riscv_vfcvt_f_x_v_f32m1(sum, vl), factor, vl);
        dw += vl;
        x += 32;
    }
    __riscv_vse32_v_f32m1(s, acc, vl);
}

void wide4(int n, float *s, size_t bs, const void *w, const void *x, int nr, int nc)
{
    (void) bs;
    (void) nr;
    wide(n, s, w, x, nc, 4);
}

void wide8(int n, float *s, size_t bs, const void *w, const void *x, int nr, int nc)
{
    (void) bs;
    (void) nr;
    wide(n, s, w, x, nc, 8);
}
