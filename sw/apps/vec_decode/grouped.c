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

/* Read one complete key per load. Widening subtraction of +0 is exact for
 * finite halves, including -0, and uses the widening arithmetic lanes. Split
 * the result into three consecutive 16-element operands. Each score uses
 * one multiply, two fused operations and four adjacent-pair additions.
 * Keep equal stages of independent rows together. */
#define VECTOR_REGISTERS                                                                           \
    "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8", "v9", "v10", "v11", "v12", "v13", "v14", \
        "v15", "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23", "v24", "v25", "v26", "v27", \
        "v28", "v29", "v30", "v31"

/* Reduce v8-v15 to four or eight scores, preserving the pair order. Each
 * narrowing shift takes the low or high half of adjacent FP32 pairs. */
#define FOLD(dst, hi, src)                                                                         \
    "vnsrl.wi " dst "," src ",0\n\t"                                                               \
    "vnsrl.wx " hi "," src ",%[shift]\n\t"                                                         \
    "vfadd.vv " dst "," dst "," hi "\n\t"

// Keep each assembly operation on a separate line.
// clang-format off
#define REDUCE                                                                                     \
    "vsetvli zero,%[span],e32,m4,ta,ma\n\t"                                                        \
    FOLD("v16", "v20", "v8")                                                                       \
    "vsetvli zero,%[middle],e32,m2,ta,ma\n\t"                                                      \
    FOLD("v8", "v10", "v16")                                                                       \
    "vsetvli zero,%[small],e32,m1,ta,ma\n\t"                                                       \
    FOLD("v16", "v17", "v8")                                                                       \
    "vsetvli zero,%[last],e32,mf2,ta,ma\n\t"                                                       \
    FOLD("v8", "v9", "v16")                                                                        \
    "vse32.v v8,(%[out])\n\t"

#define KEY_ARGS(count)                                                                            \
    : [out] "+&r" (out), [row] "+&r" (k), [left] "+&r" (bulk)                                      \
    : [query] "r" (q), [stride] "r" (stride * sizeof *k), [width] "r" (48), [shift] "r" (32),      \
      [span] "r" (8 * count), [middle] "r" (4 * count), [small] "r" (2 * count),                   \
      [last] "r" (count)                                                                           \
    : "ft0", VECTOR_REGISTERS, "memory"

#define READ_KEY(dst)                                                                              \
    "vle16.v " dst ",(%[row])\n\t"                                                                 \
    "add %[row],%[row],%[stride]\n\t"

static inline void keys256(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t bulk)
{
    /* v0-v5 hold Q. Each 48-half row fills three registers of an m4
     * group. Row 3 widens from the upper half of its m8 destination. */
    __asm__ volatile(
        "fmv.h.x ft0,zero\n\t"
        "vsetvli zero,%[width],e32,m8,ta,ma\n\t"
        "vle32.v v0,(%[query])\n\t"
        "1:\n\t"
        "vsetvli zero,%[width],e16,m4,ta,ma\n\t"
        READ_KEY("v8")
        READ_KEY("v12")
        "vfwsub.vf v16,v8,ft0\n\t"
        "vfwsub.vf v24,v12,ft0\n\t"
        READ_KEY("v12")
        "vsetivli zero,16,e32,m2,ta,ma\n\t"
        "vfmul.vv v8,v16,v0\n\t"
        "vfmul.vv v10,v24,v0\n\t"
        "vfmacc.vv v8,v2,v18\n\t"
        "vfmacc.vv v10,v2,v26\n\t"
        "vfmacc.vv v8,v4,v20\n\t"
        "vfmacc.vv v10,v4,v28\n\t"
        "vsetvli zero,%[width],e16,m4,ta,ma\n\t"
        READ_KEY("v20")
        "vfwsub.vf v24,v12,ft0\n\t"
        "vfwsub.vf v16,v20,ft0\n\t"
        "vsetivli zero,16,e32,m2,ta,ma\n\t"
        "vfmul.vv v12,v24,v0\n\t"
        "vfmul.vv v14,v16,v0\n\t"
        "vfmacc.vv v12,v2,v26\n\t"
        "vfmacc.vv v14,v2,v18\n\t"
        "vfmacc.vv v12,v4,v28\n\t"
        "vfmacc.vv v14,v4,v20\n\t"
        REDUCE
        "addi %[out],%[out],16\n\t"
        "addi %[left],%[left],-4\n\t"
        "bnez %[left],1b\n\t"
        KEY_ARGS(4));
}

/* At 512, all four widening results fit at once. The accumulator
 * destination for each row is a single register of the fold input. */
#define FOUR_ROWS(a, b, c, d)                                                                      \
    "vsetvli zero,%[width],e16,m2,ta,ma\n\t"                                                       \
    READ_KEY("v4")                                                                                 \
    READ_KEY("v6")                                                                                 \
    "vfwsub.vf v16,v4,ft0\n\t"                                                                     \
    "vfwsub.vf v20,v6,ft0\n\t"                                                                     \
    READ_KEY("v4")                                                                                 \
    READ_KEY("v6")                                                                                 \
    "vfwsub.vf v24,v4,ft0\n\t"                                                                     \
    "vfwsub.vf v28,v6,ft0\n\t"                                                                     \
    "vsetivli zero,16,e32,m1,ta,ma\n\t"                                                            \
    "vfmul.vv " a ",v16,v0\n\t"                                                                    \
    "vfmul.vv " b ",v20,v0\n\t"                                                                    \
    "vfmul.vv " c ",v24,v0\n\t"                                                                    \
    "vfmul.vv " d ",v28,v0\n\t"                                                                    \
    "vfmacc.vv " a ",v1,v17\n\t"                                                                   \
    "vfmacc.vv " b ",v1,v21\n\t"                                                                   \
    "vfmacc.vv " c ",v1,v25\n\t"                                                                   \
    "vfmacc.vv " d ",v1,v29\n\t"                                                                   \
    "vfmacc.vv " a ",v2,v18\n\t"                                                                   \
    "vfmacc.vv " b ",v2,v22\n\t"                                                                   \
    "vfmacc.vv " c ",v2,v26\n\t"                                                                   \
    "vfmacc.vv " d ",v2,v30\n\t"

static inline void keys512(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t bulk)
{
    __asm__ volatile(
        "fmv.h.x ft0,zero\n\t"
        "vsetvli zero,%[width],e32,m4,ta,ma\n\t"
        "vle32.v v0,(%[query])\n\t"
        "1:\n\t"
        FOUR_ROWS("v8", "v9", "v10", "v11")
        FOUR_ROWS("v12", "v13", "v14", "v15")
        REDUCE
        "addi %[out],%[out],32\n\t"
        "addi %[left],%[left],-8\n\t"
        "bnez %[left],1b\n\t"
        KEY_ARGS(8));
}
// clang-format on

void scores16_grouped(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t n, int round_input)
{
    const int wide = __riscv_vlenb() == 64;
    const size_t group = wide ? 8 : 4;
    size_t bulk = round_input ? 0 : n / group * group;
    if (bulk) {
        if (wide)
            keys512(out, k, stride, q, bulk);
        else
            keys256(out, k, stride, q, bulk);
    }
    if (bulk < n)
        scores16(out + bulk, k + bulk * stride, stride, q, n - bulk, round_input);
}

/* Keep one ordered FP32 accumulation per feature. Pair the loads and
 * independent widening operations without redistributing the sum. */
#define TWO_VALUES(narrow, wide)                                                                   \
    __asm__ volatile("fmv.h.x ft0,zero\n\t"                                                        \
                     "vsetvli zero,%[width],e32," wide ",ta,ma\n\t"                                \
                     "vmv.v.i v8,0\n\t"                                                            \
                     "1:\n\t"                                                                      \
                     "vsetvli zero,zero,e16," narrow ",ta,ma\n\t"                                  \
                     "vle16.v v0,(%[row])\n\t"                                                     \
                     "add %[row],%[row],%[stride]\n\t"                                             \
                     "vle16.v v4,(%[row])\n\t"                                                     \
                     "add %[row],%[row],%[stride]\n\t"                                             \
                     "flw ft1,0(%[p])\n\t"                                                         \
                     "flw ft2,4(%[p])\n\t"                                                         \
                     "addi %[p],%[p],8\n\t"                                                        \
                     "vfwsub.vf v16,v0,ft0\n\t"                                                    \
                     "vfwsub.vf v24,v4,ft0\n\t"                                                    \
                     "vsetvli zero,zero,e32," wide ",ta,ma\n\t"                                    \
                     "vfmacc.vf v8,ft1,v16\n\t"                                                    \
                     "vfmacc.vf v8,ft2,v24\n\t"                                                    \
                     "addi %[left],%[left],-2\n\t"                                                 \
                     "bnez %[left],1b\n\t"                                                         \
                     "vse32.v v8,(%[out])\n\t"                                                     \
                     : [row] "+&r"(v), [p] "+&r"(p), [left] "+&r"(n)                               \
                     : [out] "r"(out), [stride] "r"(stride * sizeof *v), [width] "r"(48)           \
                     : "ft0", "ft1", "ft2", VECTOR_REGISTERS, "memory")

void values16_paired(
    float *out, const _Float16 *v, size_t stride, const float *p, size_t n, int round_input)
{
    if (round_input || !n || (n & 1)) {
        values16(out, v, stride, p, n, round_input);
        return;
    }
    if (__riscv_vlenb() == 64)
        TWO_VALUES("m2", "m4");
    else
        TWO_VALUES("m4", "m8");
}
