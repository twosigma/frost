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

#ifndef VEC_PERF_FP_SHAPES_H
#define VEC_PERF_FP_SHAPES_H
#include <stddef.h>
/* Row-major matrices and disjoint input/output buffers. GEMM is 8x8x8;
 * GEMV has eight rows of n elements and preserves the original m1 lane order. */
void gemm_f32_tile4(const float *a, const float *b, float *out);
void gemv_f32_tile4(const float *a, const float *x, float *out, size_t n);
/* Empty lengths do not access buffers. Group16 selects m4/m2/m1 by VLEN.
 * The n64 entry points retain constant loop bounds for the paired samples. */
void softmax_f32_hoist(const float *a, float *out, size_t n);
void softmax_f32_group16(const float *a, float *out, size_t n);
void layernorm_f32_hoist(const float *a, float *out, size_t n);
void layernorm_f32_group16(const float *a, float *out, size_t n);
void softmax_f32_hoist_n64(const float *a, float *out);
void softmax_f32_group16_n64(const float *a, float *out);
void layernorm_f32_hoist_n64(const float *a, float *out);
void layernorm_f32_group16_n64(const float *a, float *out);
unsigned bench_fp_shapes(void);
#endif
