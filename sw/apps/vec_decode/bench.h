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

#ifndef VEC_DECODE_BENCH_H
#define VEC_DECODE_BENCH_H

/* One head at a time in a six-head context. The FP32 query and expected
 * vector have 48 entries each. The key and value rows have stride 288. */
struct head_case {
    const void *key, *value;
    const float *query, *expected;
};
extern const struct head_case inputs[4];
extern float *const workspace;

#endif
