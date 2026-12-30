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

#ifndef VEC_PACK_Q8_H
#define VEC_PACK_Q8_H

#include <stdint.h>

/* Pack four contiguous rows of k floats, k a positive multiple of 32.
 * The input and output must be disjoint and four-byte aligned. Requires
 * VLEN 256 or 512. Each group of 32 columns occupies 136 bytes.
 *
 *   - one FP16 scale per row
 *   - eight groups, each with four signed bytes from each row in turn
 *
 * For finite inputs the scale is max(abs(x)) / 127 in FP32. Multiply
 * by the FP32 reciprocal (zero for a zero scale) before rounding to the
 * nearest integer, with ties away from zero. Use finite reciprocals and
 * scales representable in FP16 range. Use frm = RNE for FP arithmetic.
 * The function preserves frm and accrues floating-point exceptions. */
void pack_q8x4(const float *x, void *dst, int64_t k);

#endif
