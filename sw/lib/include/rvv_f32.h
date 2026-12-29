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

#ifndef FROST_RVV_F32_H
#define FROST_RVV_F32_H

#include <stddef.h>

/* RV64V with Zba and the hard-float ABI. Enable FP and vector state
 * before calling. Each array holds n naturally aligned floats. Calls
 * honor the current rounding mode, accrue exception flags and may
 * change vl, vtype and caller-saved vector registers.
 *
 * Both reductions start at +0 and add in increasing index order.
 * The dot product rounds every product separately. */
float rvv_dot_f32(const float *x, const float *y, size_t n);
float rvv_sum_f32(const float *x, size_t n);

/* Set out[i] to the single-rounding result of scale * x[i] + y[i].
 * The output may equal either input or both. Other overlap between
 * the output and an input is unsupported. */
void rvv_axpy_f32(float *out, const float *x, const float *y, size_t n, float scale);

#endif
