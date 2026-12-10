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

#include "bench.h"
#include "fp_shapes.h"
#include "vec_test.h"

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(bench_fp_shapes(), 0, "FP software shapes");
    VT_EQ(vt_trap_count, 0, "no traps in FP software shapes");
    return vt_finish("vec_perf_bench_shapes");
}
