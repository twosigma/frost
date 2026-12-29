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

#include "../../lib/include/rvv_f32.h"
#include "vec_test.h"
#include <stddef.h>
#include <stdint.h>

#define COUNT(x) (sizeof(x) / sizeof(*(x)))
#define MAX_N 513
#define ALIGNED __attribute__((aligned(64)))

static float ALIGNED first[MAX_N + 32];
static float ALIGNED second[MAX_N + 32];
static float ALIGNED expected[MAX_N + 32];
static float ALIGNED actual[MAX_N + 32];

typedef union {
    float f;
    uint32_t u;
} word;

static uint32_t bits(float v)
{
    return ((word){.f = v}).u;
}

static float value(uint32_t v)
{
    return ((word){.u = v}).f;
}

// Keep scalar reference instructions in program order relative to the
// flag reads. In particular the dot product is two rounding operations.
static float add(float a, float b)
{
    float r;
    __asm__ volatile("fadd.s %0,%1,%2" : "=f"(r) : "f"(a), "f"(b));
    return r;
}

static float mul(float a, float b)
{
    float r;
    __asm__ volatile("fmul.s %0,%1,%2" : "=f"(r) : "f"(a), "f"(b));
    return r;
}

static float fused(float a, float b, float c)
{
    float r;
    __asm__ volatile("fmadd.s %0,%1,%2,%3" : "=f"(r) : "f"(a), "f"(b), "f"(c));
    return r;
}

static __attribute__((noinline)) float scalar_dot(const float *x, const float *y, size_t n)
{
    float s = 0;
    for (size_t i = 0; i < n; i++)
        s = add(s, mul(x[i], y[i]));
    return s;
}

static __attribute__((noinline)) float scalar_sum(const float *x, size_t n)
{
    float s = 0;
    for (size_t i = 0; i < n; i++)
        s = add(s, x[i]);
    return s;
}

static __attribute__((noinline)) void
scalar_axpy(float *out, const float *x, const float *y, size_t n, float scale)
{
    for (size_t i = 0; i < n; i++)
        out[i] = fused(scale, x[i], y[i]);
}

static void init(float *x, float *y, size_t n, int special)
{
    static const uint32_t samples[] = {
        0,
        0x80000000,
        1,
        0x7fffff,
        0x800000,
        0x3f800001,
        0x7f7fffff,
        0xff800000,
        0x7f800000,
        0x7f800001,
        0x7fc00001,
        0xbf800000,
    };
    for (size_t i = 0; i < n; ++i) {
        // Use different signs and exponents so an unordered sum can disagree.
        x[i] = value(0x39800000u + ((i * 0x1847ab) & 0xfffffffu) + ((i & 1u) << 31));
        y[i] = value(0x37000000u + ((i * 0x5f7033) & 0xfffffffu) + ((i & 4u) << 29));
        if (special) {
            x[i] = value(samples[i % COUNT(samples)]);
            y[i] = value(samples[(i * 7 + 2) % COUNT(samples)]);
        }
    }
}

static void check(float *out, float *x, float *y, size_t n, unsigned mode, int special)
{
    const float scale = value(special ? 0x7f7fffff : 0xbf800001);
    // Seed the accrued divide-by-zero bit. These operations cannot set it.
    const unsigned entry = (mode << 5) | 8;
    VT_CSR_WRITE(fcsr, entry);
    float s = scalar_sum(x, n);
    unsigned f = VT_CSR_READ(fcsr);
    VT_CSR_WRITE(fcsr, entry);
    float v = rvv_sum_f32(x, n);
    VT_EQ(VT_CSR_READ(fcsr), f, "sum flags and rounding mode");
    VT_EQ(bits(v), bits(s), "ordered sum");

    VT_CSR_WRITE(fcsr, entry);
    s = scalar_dot(x, y, n);
    f = VT_CSR_READ(fcsr);
    VT_CSR_WRITE(fcsr, entry);
    v = rvv_dot_f32(x, y, n);
    VT_EQ(VT_CSR_READ(fcsr), f, "dot flags and rounding mode");
    VT_EQ(bits(v), bits(s), "ordered products");

    VT_CSR_WRITE(fcsr, entry);
    scalar_axpy(expected, x, y, n, scale);
    f = VT_CSR_READ(fcsr);
    VT_CSR_WRITE(fcsr, entry);
    rvv_axpy_f32(out, x, y, n, scale);
    VT_EQ(VT_CSR_READ(fcsr), f, "AXPY flags and rounding mode");
    size_t i = 0;
    while (i < n && bits(out[i]) == bits(expected[i]))
        ++i;
    VT_EQ(i, n, "fused outputs");
}

static void guarded(size_t n, unsigned offset, unsigned mode, int special, unsigned alias)
{
    float *x = first + 16 + offset;
    float *y = second + 16 + ((offset * 5) & 15);
    float *out = actual + 16 + ((offset * 7) & 15);
    init(x, y, n, special);
    if (alias == 1)
        out = x;
    if (alias == 2)
        out = y;
    if (alias == 3)
        out = y = x;
    out[-1] = out[n] = value(0x7f800011);
    check(out, x, y, n, mode, special);
    VT_EQ(bits(out[-1]), 0x7f800011, "lower guard");
    VT_EQ(bits(out[n]), 0x7f800011, "upper guard");
}

static void page_end(size_t n)
{
    float *last = (float *) VT_FF_END - n;
    init(last, second, n, 0);
    check(actual, last, second, n, 0, 0);
    init(first, last, n, 0);
    check(actual, first, last, n, 0, 0);
    init(first, second, n, 0);
    check(last, first, second, n, 0, 0);
}

#ifndef VT_SPIKE
#include "timing.inc"
#endif

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned old = VT_CSR_READ(fcsr);
#ifdef VT_SPIKE
    static const unsigned sizes[] = {
        0,   1,   2,   3,   4,   7,   8,   9,   15,  16,  17,  23,    24,  25,
        31,  32,  33,  47,  48,  63,  64,  65,  95,  96,  97,  127,   128, 129,
        191, 192, 193, 223, 255, 256, 257, 319, 383, 511, 512, MAX_N,
    };
    for (unsigned mode = 0; mode <= 4; mode++)
        for (unsigned i = 0; i < COUNT(sizes); i++) {
            for (unsigned off = 0; off < 16; off++)
                guarded(sizes[i], off, mode, 0, off & 3);
            guarded(sizes[i], i % 16, mode, 1, i & 3);
        }
    for (unsigned i = 0; i < COUNT(sizes); i++)
        page_end(sizes[i]);
#else
    guarded(0, 0, 0, 0, 0);
    guarded(25, 3, 1, 1, 2);
    guarded(257, 5, 0, 0, 1);
    page_end(33);
    VT_CSR_WRITE(fcsr, 0);
    time_calls();
#endif
    VT_CSR_WRITE(fcsr, old);
    VT_EQ(vt_trap_count, 0, "no invalid memory or instruction access");
    return vt_finish("vec_f32");
}
