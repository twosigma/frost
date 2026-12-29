//    Copyright 2026 Two Sigma Open Source, LLC
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

#include "../vec_perf_bench/kernels.S"

// Seed the accumulator and reduction result, then enter the benchmark
// helper with the requested VL. No intervening call can change vector state.
    .globl  dot_i32_vwmacc_seeded
    .type   dot_i32_vwmacc_seeded, @function
dot_i32_vwmacc_seeded:
    vsetvli t0, zero, e64, m8, ta, ma
    vle64.v v16, (a4)
    vmv.s.x v31, t0
    vsetvli zero, a3, e64, m8, tu, ma
    tail    dot_i32_rvv_vwmacc
    .size   dot_i32_vwmacc_seeded, . - dot_i32_vwmacc_seeded
