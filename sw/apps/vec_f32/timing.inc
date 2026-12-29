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

// Compare two warmed calls with the same fence and cycle counter reads.
static inline uint64_t stamp(void)
{
    uint64_t t;
    __asm__ volatile("fence rw,rw\nrdcycle %0" : "=r"(t)::"memory");
    return t;
}

static void print_pair(const char *name, size_t n, uint64_t s, uint64_t v)
{
    vt_puts("F32 ");
    vt_puts(name);
    vt_puts(" n=");
    vt_dec(n);
    vt_puts(" scalar=");
    vt_dec(s);
    vt_puts(" rvv=");
    vt_dec(v);
    vt_puts("\n");
}

static void time_calls(void)
{
    const unsigned sizes[] = {8, 16, 24, 32, 64, 128, 256, 512};
    init(first, second, MAX_N, 0);
    for (unsigned i = 0; i < COUNT(sizes); ++i) {
        size_t n = sizes[i];
        scalar_sum(first, n);
        uint64_t t = stamp();
        float s = scalar_sum(first, n);
        uint64_t sc = stamp() - t;
        rvv_sum_f32(first, n);
        t = stamp();
        float v = rvv_sum_f32(first, n);
        uint64_t vc = stamp() - t;
        VT_EQ(bits(s), bits(v), "timed sum");
        print_pair("sum", n, sc, vc);

        scalar_dot(first, second, n);
        t = stamp();
        s = scalar_dot(first, second, n);
        sc = stamp() - t;
        rvv_dot_f32(first, second, n);
        t = stamp();
        v = rvv_dot_f32(first, second, n);
        vc = stamp() - t;
        VT_EQ(bits(s), bits(v), "timed dot");
        print_pair("dot", n, sc, vc);

        scalar_axpy(expected, first, second, n, 0.75f);
        t = stamp();
        scalar_axpy(expected, first, second, n, 0.75f);
        sc = stamp() - t;
        rvv_axpy_f32(actual, first, second, n, 0.75f);
        t = stamp();
        rvv_axpy_f32(actual, first, second, n, 0.75f);
        vc = stamp() - t;
        size_t j = 0;
        while (j < n && bits(expected[j]) == bits(actual[j]))
            j++;
        VT_EQ(j, n, "timed outputs");
        print_pair("axpy", n, sc, vc);
    }
}
