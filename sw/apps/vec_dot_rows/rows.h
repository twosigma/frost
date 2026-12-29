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

#ifndef VEC_DOT_ROWS_H
#define VEC_DOT_ROWS_H

#include "kernels.h"

/* One group of nc = 1, 2, 4 or 8 outputs, n > 0 a multiple of 32.
 * X stores n signed bytes followed by n/32 binary16 scales. Weights
 * store all payloads then all scales. Within each block wide4/wide8
 * interleave rows by sample byte, rows4/rows8 by four-byte word.
 * Q4 bytes encode columns j (+8) and j+16 (signed high nibble).
 * Align both panels to four bytes. The output holds nc floats.
 * Use VLEN 256 or 512 for eight outputs with rows4 or rows8. */
q4_gemv_fn rows4, rows8, wide4, wide8;

/* fold4 and fold8 take 1, 2 or 4 rows at VLEN 256 or 512.
 * Within a group of up to eight consecutive blocks, weights run by
 * row then by block, including in the trailing scale array. For
 * fold4, X stores the first 16 samples of every block in the group
 * together, then the second 16 of each.
 * The Q8 input of fold8 uses the same order as rows8. */
q4_gemv_fn fold4, fold8;

struct row_case {
    const char *name;
    int bits, k, rows, vlen;
    q4_gemv_fn *fn;
    const uint8_t *cold, *hot, *x;
    const uint32_t *ref;
};
extern const struct row_case jobs[];
extern const unsigned count;

#endif
