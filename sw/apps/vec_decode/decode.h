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

#ifndef VEC_DECODE_H
#define VEC_DECODE_H

#include <stddef.h>

/* RV64 V + Zvfh, VLEN 256 or 512. Use round-to-nearest, ties to even.
 * Arguments have natural alignment and
 * finite inputs in the ordinary range of the indicated arithmetic.
 * The head contains 48 features. Strides count samples per position,
 * at least 48. Query and probability vectors use FP32. The half paths
 * optionally round them to FP16 before widening multiplication. */
void scores16(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t n, int round_input);
void scores32(float *out, const float *k, size_t stride, const float *q, size_t n);
void values16(
    float *out, const _Float16 *v, size_t stride, const float *p, size_t n, int round_input);
void values32(float *out, const float *v, size_t stride, const float *p, size_t n);

/* Use disjoint buffers. These alternatives share whole key rows or
 * pair successive value loads while retaining the FP32 reduction order.
 * Group 4 keys at VLEN 256 or 8 at 512. Use the original score path for
 * remaining keys and the original value path for odd counts. A nonzero
 * round_input selects the original rounding path for the entire call. */
void scores16_grouped(
    float *out, const _Float16 *k, size_t stride, const float *q, size_t n, int round_input);
void values16_paired(
    float *out, const _Float16 *v, size_t stride, const float *p, size_t n, int round_input);

/* In-place softmax with a positive finite scale. Negative infinity masks
 * a score. Return zero for an empty or fully masked row, one otherwise. */
int normalize_scores(float *scores, size_t n, float scale);

/* The operations below require n > 0. The variance uses divisor n.
 * Use eps > 0. Passing rms != 0 omits mean subtraction. Bias may be NULL. */
void normalize_layer(float *x, const float *gain, const float *bias, size_t n, float eps, int rms);

/* Adjacent pairs share one precomputed cosine and sine. */
void rotate_pairs(float *x, const float *cosine, const float *sine, size_t pairs);

/* Greedy selection of the first index with the largest logit. */
size_t sample_greedy(const float *logits, size_t n);

#endif
