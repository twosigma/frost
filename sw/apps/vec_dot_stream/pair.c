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

#include "q4_kernels.h"
#include <riscv_vector.h>
#include <stdint.h>

void dot4_pair_tile(int, float *, size_t, const void *, const void *);

/* Take exactly two raw activations. Keep the FP16 bit patterns,
 * concatenate their 32-byte blocks in aligned storage, and place
 * the two scales directly after them. Prepare the data once for all
 * output tiles. Check lengths before writing the scratch array. */
void dot4_pair(int k, float *s, size_t bs, const void *w, const void *x, int nr, int nc)
{
    const uint8_t *weight = w;
    _Alignas(64) uint16_t blocks[768 / 32 * 34];
    if (nr != 2 || k <= 0 || k > 768 || k % 32 || nc <= 0 || nc % 32)
        __builtin_trap();
    const uint16_t *a = x;
    const uint16_t *b = a + k / 32 * 17;
    for (int i = 0; i < k / 32; ++i, a += 17, b += 17) {
        uint16_t *out = blocks + i * 34;
        vuint16m1_t ax = __riscv_vle16_v_u16m1(a + 1, 16);
        vuint16m1_t bx = __riscv_vle16_v_u16m1(b + 1, 16);
        __riscv_vse16_v_u16m1(out, ax, 16);
        __riscv_vse16_v_u16m1(out + 16, bx, 16);
        out[32] = a[0];
        out[33] = b[0];
    }
    for (int c = 0; c < nc; c += 32, weight += k * 18)
        dot4_pair_tile(k, s + c, bs, weight, blocks);
}
