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

#ifndef DOT_MACS_KERNELS_H
#define DOT_MACS_KERNELS_H

#include "q4_kernels.h"
#include <stdint.h>

/* All cases produce 32 outputs per activation row. */
enum { ROWS = 32, MAX_INPUTS = 4 };

typedef void row_dot_fn(int, float *, size_t, const void *, size_t, const void *, size_t, int);
row_dot_fn ggml_vec_dot_q4_0_q8_0, ggml_vec_dot_q8_0_q8_0;
q4_gemv_fn ggml_gemv_q4_0_16x1_q8_0, ggml_gemv_q8_0_16x1_q8_0;
q4_gemv_fn direct4, direct8;
/* Fixed panel kernels require n > 0, n % 32 == 0 and nc == 32.
 * MV takes nr == 1. mm4 and mm8 require nr == 4 and bs == 32 floats. */
q4_gemv_fn mv4_512, mv8_256, mv8_512, mm4, mm8;

struct fixture {
    const char *name;
    int bits, columns, inputs, vlen;
    q4_gemv_fn *run;
    const uint8_t *cold, *hot, *activation;
    const uint32_t *expected;
};

extern const struct fixture cases[];
extern const unsigned case_count;

#endif
