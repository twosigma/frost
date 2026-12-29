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

/**
 * Floating-point dot products (dot_fp_rvv.S): float32 and float64 with an
 * ordered reduction (bit-exact against a scalar loop) and with per-lane
 * vfmacc (bit-exact against a scalar model of the lanes using fused
 * multiply-add), float16 with vfmacc and vfwmacc (Zvfh) and with
 * vfwcvt.f.f.v only (Zvfhmin). Exact small-integer half inputs check the
 * original methods; grouped half methods also use rounding-sensitive inputs
 * with an integer binary16 reference. Grouped ordered methods keep sequential
 * rounding, and grouped FMA methods have separate two-accumulator models.
 * Build with -ffp-contract=off. Define
 * VT_NO_ZVFH to skip the Zvfh kernels on a Zvfhmin-only target.
 *
 * FROST always grants min(AVL,VLMAX). Predict strip boundaries independently,
 * and check the ISA bounds, deterministic middle interval and FROST policy.
 * A fixed configuration supplies VEC_VLEN. Standalone length-agnostic builds
 * support the same three lengths with a runtime choice.
 */

#include "dot_variants.h"
#include "vec_test.h"

float dot_f32_ord(const float *a, const float *b, size_t n);
float dot_f32_fma(const float *a, const float *b, size_t n);
double dot_f64_ord(const double *a, const double *b, size_t n);
double dot_f64_fma(const double *a, const double *b, size_t n);
unsigned long dot_f16_fma(const uint16_t *a, const uint16_t *b, size_t n);
float dot_f16_fwma(const uint16_t *a, const uint16_t *b, size_t n);
float dot_f16_widen(const uint16_t *a, const uint16_t *b, size_t n);
unsigned long f32_to_f16_sum(float x);

#define MAXN 1100
static uint64_t seed = 0x0badc0ffee0ddf00ull;
static float fa[MAXN], fb[MAXN];
static double da[MAXN], db[MAXN];
static uint16_t ha[MAXN], hb[MAXN];

static uint32_t bits32(float x)
{
    uint32_t u;
    memcpy(&u, &x, 4);
    return u;
}

static uint64_t bits64(double x)
{
    uint64_t u;
    memcpy(&u, &x, 8);
    return u;
}

static uint16_t int_to_f16(int v)
{
    unsigned sign = v < 0;
    unsigned mag = (unsigned) (v < 0 ? -v : v);
    if (mag == 0)
        return 0;
    int p = 31 - __builtin_clz(mag);
    unsigned mant = p <= 10 ? (mag << (10 - p)) & 0x3ff : (mag >> (p - 10)) & 0x3ff;
    return (uint16_t) ((sign << 15) | ((unsigned) (p + 15) << 10) | mant);
}

static size_t vector_bits;

static size_t query_vl(size_t n, unsigned sew, unsigned group)
{
    size_t vl;
#define GET_VL(SEW, GROUP)                                                                         \
    __asm__ volatile("vsetvli %0, %1, e" #SEW ", m" #GROUP ", tu, ma" : "=r"(vl) : "r"(n))
    if (group == 1) {
        if (sew == 32) {
            GET_VL(32, 1);
        } else {
            GET_VL(64, 1);
        }
    } else if (sew == 16) {
        if (group == 2) {
            GET_VL(16, 2);
        } else if (group == 4) {
            GET_VL(16, 4);
        } else {
            GET_VL(16, 8);
        }
    } else if (sew == 32) {
        if (group == 2) {
            GET_VL(32, 2);
        } else if (group == 4) {
            GET_VL(32, 4);
        } else {
            GET_VL(32, 8);
        }
    } else {
        if (group == 2) {
            GET_VL(64, 2);
        } else if (group == 4) {
            GET_VL(64, 4);
        } else {
            GET_VL(64, 8);
        }
    }
#undef GET_VL
    return vl;
}

static size_t group_vl(size_t n, unsigned sew, unsigned group)
{
    const size_t max = vector_bits / sew * group;
    const size_t expected = n < max ? n : max;
    const int middle = max < n && n < 2 * max;
    const size_t got = query_vl(n, sew, group);
    VT_TRUE(got >= (middle ? (n + 1) / 2 : expected) && got <= expected, "ISA strip length");
    if (middle) {
        size_t again = query_vl(n, sew, group);
        VT_EQ(again, got, "grant repeatability");
        VT_EQ(again, expected, "FROST repeat");
    }
    VT_EQ(got, expected, "FROST strip length");
    return expected;
}

static void test_f32(unsigned long n)
{
    unsigned long lanes = vector_bits / 32;
    for (unsigned long i = 0; i < n; i++) {
        fa[i] = (float) ((int) (vt_rand(&seed) % 4001) - 2000) * 0.0173f;
        fb[i] = (float) ((int) (vt_rand(&seed) % 4001) - 2000) * 0.00371f;
    }
    volatile float acc = 0.0f;
    for (unsigned long i = 0; i < n; i++) {
        volatile float p = fa[i] * fb[i];
        acc = acc + p;
    }
    VT_EQ(bits32(dot_f32_ord(fa, fb, n)), bits32(acc), "dot_f32_ord");
    float lane[64] = {0};
    for (unsigned long done = 0, vl; done < n; done += vl) {
        vl = group_vl(n - done, 32, 1);
        for (unsigned long i = 0; i < vl; i++)
            lane[i] = __builtin_fmaf(fa[done + i], fb[done + i], lane[i]);
    }
    float sum = 0.0f;
    for (unsigned long j = 0; j < lanes; j++)
        sum = sum + lane[j];
    VT_EQ(bits32(dot_f32_fma(fa, fb, n)), bits32(sum), "dot_f32_fma");
    VT_EQ(bits32(dot_f32_ord_m2(fa, fb, n)), bits32(acc), "dot_f32_ord_m2");
    VT_EQ(bits32(dot_f32_ord_m4(fa, fb, n)), bits32(acc), "dot_f32_ord_m4");
    VT_EQ(bits32(dot_f32_ord_m8(fa, fb, n)), bits32(acc), "dot_f32_ord_m8");
    for (unsigned g = 2; g <= 8; g *= 2) {
        float partial[2][128] = {{0}};
        size_t width = n ? group_vl(n, 32, g) : 0;
        unsigned which = 0;
        for (size_t done = 0; done < n; which ^= 1) {
            size_t vl = n - done < width ? group_vl(n - done, 32, g) : width;
            for (size_t j = 0; j < vl; j++)
                partial[which][j] = __builtin_fmaf(fa[done + j], fb[done + j], partial[which][j]);
            done += vl;
        }
        float expected = 0.0f;
        for (size_t j = 0; j < width; j++)
            expected = expected + (partial[0][j] + partial[1][j]);
        float got = g == 2   ? dot_f32_acc2_m2(fa, fb, n)
                    : g == 4 ? dot_f32_acc2_m4(fa, fb, n)
                             : dot_f32_acc2_m8(fa, fb, n);
        VT_EQ(bits32(got), bits32(expected), "grouped f32 independent FMA rounding");
    }
}

static void test_f64(unsigned long n)
{
    unsigned long lanes = vector_bits / 64;
    for (unsigned long i = 0; i < n; i++) {
        da[i] = (double) ((long) (vt_rand(&seed) >> 14) - (1l << 49)) * 3.1e-9;
        db[i] = (double) ((long) (vt_rand(&seed) >> 14) - (1l << 49)) * 7.7e-10;
    }
    volatile double acc = 0.0;
    for (unsigned long i = 0; i < n; i++) {
        volatile double p = da[i] * db[i];
        acc = acc + p;
    }
    VT_EQ(bits64(dot_f64_ord(da, db, n)), bits64(acc), "dot_f64_ord");
    double lane[64] = {0};
    for (unsigned long done = 0, vl; done < n; done += vl) {
        vl = group_vl(n - done, 64, 1);
        for (unsigned long i = 0; i < vl; i++)
            lane[i] = __builtin_fma(da[done + i], db[done + i], lane[i]);
    }
    double sum = 0.0;
    for (unsigned long j = 0; j < lanes; j++)
        sum = sum + lane[j];
    VT_EQ(bits64(dot_f64_fma(da, db, n)), bits64(sum), "dot_f64_fma");
    VT_EQ(bits64(dot_f64_ord_m2(da, db, n)), bits64(acc), "dot_f64_ord_m2");
    VT_EQ(bits64(dot_f64_ord_m4(da, db, n)), bits64(acc), "dot_f64_ord_m4");
    VT_EQ(bits64(dot_f64_ord_m8(da, db, n)), bits64(acc), "dot_f64_ord_m8");
    for (unsigned g = 2; g <= 8; g *= 2) {
        double partial[2][128] = {{0}};
        size_t width = n ? group_vl(n, 64, g) : 0;
        unsigned which = 0;
        for (size_t done = 0; done < n; which ^= 1) {
            size_t vl = n - done < width ? group_vl(n - done, 64, g) : width;
            for (size_t j = 0; j < vl; j++)
                partial[which][j] = __builtin_fma(da[done + j], db[done + j], partial[which][j]);
            done += vl;
        }
        double expected = 0.0;
        for (size_t j = 0; j < width; j++)
            expected = expected + (partial[0][j] + partial[1][j]);
        double got = g == 2   ? dot_f64_acc2_m2(da, db, n)
                     : g == 4 ? dot_f64_acc2_m4(da, db, n)
                              : dot_f64_acc2_m8(da, db, n);
        VT_EQ(bits64(got), bits64(expected), "grouped f64 independent FMA rounding");
    }
}

static void test_f16(unsigned long n)
{
    int sum = 0;
    for (unsigned long i = 0; i < n; i++) {
        int x = (int) (vt_rand(&seed) % 7) - 3;
        int y = (int) (vt_rand(&seed) % 7) - 3;
        ha[i] = int_to_f16(x);
        hb[i] = int_to_f16(y);
        sum += x * y;
    }
#ifndef VT_NO_ZVFH
    VT_EQ(dot_f16_fma(ha, hb, n) & 0xffff, sum == 0 ? 0 : int_to_f16(sum), "dot_f16_fma");
    VT_EQ(bits32(dot_f16_fwma(ha, hb, n)), bits32((float) sum), "dot_f16_fwma");
#endif
#ifndef VT_NO_ZVFH
    VT_EQ(dot_f16_acc2_m2(ha, hb, n) & 0xffff, int_to_f16(sum), "dot_f16_acc2_m2");
    VT_EQ(dot_f16_acc2_m4(ha, hb, n) & 0xffff, int_to_f16(sum), "dot_f16_acc2_m4");
    VT_EQ(dot_f16_acc2_m8(ha, hb, n) & 0xffff, int_to_f16(sum), "dot_f16_acc2_m8");
    VT_EQ(bits32(dot_f16_wacc2_m2(ha, hb, n)), bits32((float) sum), "dot_f16_wacc2_m2");
    VT_EQ(bits32(dot_f16_wacc2_m4(ha, hb, n)), bits32((float) sum), "dot_f16_wacc2_m4");
#endif
    VT_EQ(bits32(dot_f16_widen(ha, hb, n)), bits32((float) sum), "dot_f16_widen (Zvfhmin)");
    VT_EQ(bits32(dot_f16_convert_m2(ha, hb, n)), bits32((float) sum), "dot_f16_convert_m2");
    VT_EQ(bits32(dot_f16_convert_m4(ha, hb, n)), bits32((float) sum), "dot_f16_convert_m4");
    VT_EQ(f32_to_f16_sum((float) sum) & 0xffff, int_to_f16(sum), "vfncvt.f.f.w (Zvfhmin)");
}

#ifndef VT_NO_ZVFH
/* Each generated finite product has magnitude <= 1 and sums <= MAXN.
 * In units of 2^-24 each half is an integer. An exact product plus addend
 * in units of 2^-48 therefore fits int64_t, even at the largest sum.
 * Round once to eleven significant bits (or the subnormal quantum). */
static int64_t half_units(uint16_t bits)
{
    unsigned exp = (bits >> 10) & 31;
    int64_t units = bits & 1023;
    if (exp)
        units = (units + 1024) << (exp - 1);
    return bits >> 15 ? -units : units;
}

static uint16_t half_fma(uint16_t a, uint16_t b, uint16_t c)
{
    int64_t value = half_units(a) * half_units(b) + half_units(c) * (1ll << 24);
    if (!value)
        return 0;
    uint64_t mag = value < 0 ? -value : value;
    int shift = 63 - __builtin_clzll(mag) - 10;
    if (shift < 24)
        shift = 24;
    unsigned q = mag >> shift;
    uint64_t halfway = 1ull << (shift - 1);
    uint64_t low = mag & (2 * halfway - 1);
    q += low > halfway || (low == halfway && (q & 1));
    return (uint16_t) ((value < 0 ? 0x8000 : 0) + ((shift - 24) << 10) + q);
}

static uint16_t grouped_half(size_t n, unsigned group)
{
    return (uint16_t) (group == 2   ? dot_f16_acc2_m2(ha, hb, n)
                       : group == 4 ? dot_f16_acc2_m4(ha, hb, n)
                                    : dot_f16_acc2_m8(ha, hb, n));
}

static void test_half_grouped(size_t n, unsigned group, int broad)
{
    float wide_sum = 0;
    for (size_t i = 0; i < n; i++) {
        if (broad) {
            uint64_t x = vt_rand(&seed), y = vt_rand(&seed);
            ha[i] = (x & 0x8000) | ((x >> 16) % 0x3c00);
            hb[i] = (y & 0x8000) | ((y >> 16) % 0x3c00);
            continue;
        }
        _Float16 a = (_Float16) ((float) ((int) (vt_rand(&seed) % 33) - 16) / 8.0f);
        _Float16 b = (_Float16) ((float) ((int) (vt_rand(&seed) % 17) - 8) / 16.0f);
        wide_sum = __builtin_fmaf((float) a, (float) b, wide_sum);
        memcpy(ha + i, &a, 2);
        memcpy(hb + i, &b, 2);
    }
    uint16_t partial[2][256] = {{0}};
    size_t width = n ? group_vl(n, 16, group) : 0;
    unsigned which = 0;
    for (size_t done = 0; done < n; which ^= 1) {
        size_t vl = n - done < width ? group_vl(n - done, 16, group) : width;
        for (size_t j = 0; j < vl; j++) {
            partial[which][j] = half_fma(ha[done + j], hb[done + j], partial[which][j]);
        }
        done += vl;
    }
    uint16_t sum = 0;
    for (size_t j = 0; j < width; j++) {
        uint16_t pair = half_fma(0x3c00, partial[0][j], partial[1][j]);
        sum = half_fma(0x3c00, pair, sum);
    }
    VT_EQ(grouped_half(n, group), sum, "grouped half independent FMA rounding");
    if (broad)
        return;
    /* The quantized products and all FP32 sums are exact. This also checks
     * widening and conversion tails beyond m4 VLMAX at the widest VLEN. */
    if (group == 2) {
        VT_EQ(bits32(dot_f16_wacc2_m2(ha, hb, n)),
              bits32(wide_sum),
              "grouped half widening tails m2");
        VT_EQ(bits32(dot_f16_convert_m2(ha, hb, n)),
              bits32(wide_sum),
              "grouped half conversion tails m2");
    } else if (group == 4) {
        VT_EQ(bits32(dot_f16_wacc2_m4(ha, hb, n)),
              bits32(wide_sum),
              "grouped half widening tails m4");
        VT_EQ(bits32(dot_f16_convert_m4(ha, hb, n)),
              bits32(wide_sum),
              "grouped half conversion tails m4");
    }
}

#endif

/* Exact signatures from (1+2^-p)(1-2^-p)-1 = -2^(-2p).
 * The separately rounded ordered product instead cancels to zero. */
static void signatures(void)
{
    size_t f = vector_bits / 32, d = vector_bits / 64;
    fa[0] = da[0] = -1;
    fb[0] = db[0] = 1;
    fa[f] = 1 + 0x1p-23f;
    fb[f] = 1 - 0x1p-23f;
    da[d] = 1 + 0x1p-52;
    db[d] = 1 - 0x1p-52;
    VT_EQ(bits32(dot_f32_fma(fa, fb, f + 1)), 0xa8800000u, "f32 fused tail");
    VT_EQ(bits64(dot_f64_fma(da, db, d + 1)), 0xb970000000000000ull, "f64 fused tail");
    VT_EQ(bits32(dot_f32_ord(fa, fb, f + 1)), 0, "f32 ordered tail");
    VT_EQ(bits64(dot_f64_ord(da, db, d + 1)), 0, "f64 ordered tail");
    /* All other doubles are still zero. Exercise both banks and the
     * transition back to m1, with a nonzero product in the final strip. */
    VT_EQ(bits64(dot_f64_fma(da, db, 64)), 0xb970000000000000ull, "f64 grouped cancellation");
    da[64] = 0x1p-103;
    db[64] = 1;
    VT_EQ(bits64(dot_f64_fma(da, db, 65)), 0x3970000000000000ull, "f64 grouped tail");
    /* Force a halfway sum across the ordered strip boundary. */
    da[15] = 0x1p53;
    da[16] = 1;
    da[17] = -0x1p53;
    db[15] = db[16] = db[17] = 1;
    VT_EQ(bits64(dot_f64_ord(da, db, 64)), 0, "f64 ordered strip boundary");
    fa[0] = 0x1p24f;
    fa[1] = fb[1] = 1;
    fa[2] = -0x1p24f;
    fb[2] = 1;
    fa[f] = 3;
    fb[f] = 1;
    VT_EQ(bits32(dot_f32_ord(fa, fb, f + 1)), 0x40400000, "ordered tie then tail");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned long v = vt_vlenb();
#ifdef VEC_VLEN
    VT_EQ(v, VEC_VLEN / 8, "configured vlenb");
    v = VEC_VLEN / 8;
#endif
    if (v != 16 && v != 32 && v != 64) {
        VT_TRUE(0, "unsupported length");
        return vt_finish("vec_dot_fp");
    }
    vector_bits = 8 * v;
    _Static_assert(MAXN >= 3 * 256 + 1, "m8 tail fits input arrays");
    VT_CSR_WRITE(frm, 0);
    signatures();
    unsigned long sizes[40] = {0, 1, 5, 400};
    unsigned count = 4;
    for (size_t lanes = v / 8; lanes <= 4 * v; lanes *= 2) {
        sizes[count++] = lanes - 1;
        sizes[count++] = lanes;
        sizes[count++] = lanes + 1;
        sizes[count++] = 3 * lanes + 1;
    }
    for (unsigned i = 0; i < count; i++) {
        unsigned long n = sizes[i];
        for (unsigned round = 0; round < 3; round++) {
            test_f32(n);
            test_f64(n);
            if (n <= 100)
                test_f16(n);
        }
    }
#ifndef VT_NO_ZVFH
    for (unsigned group = 2; group <= 8; group *= 2) {
        size_t lanes = group * v / 2;
        size_t boundary[] = {0, 1, lanes - 1, lanes, lanes + 1, 3 * lanes + 1};
        for (unsigned i = 0; i < sizeof boundary / sizeof boundary[0]; i++) {
            test_half_grouped(boundary[i], group, 0);
            test_half_grouped(boundary[i], group, 1);
        }
        for (size_t i = 0; i <= 2 * lanes; ++i)
            ha[i] = hb[i] = 0;
        ha[0] = 0xbc00;
        hb[0] = 0x3c00;
        ha[2 * lanes] = 0x3c01;
        hb[2 * lanes] = 0x3bfe;
        VT_EQ(grouped_half(2 * lanes + 1, group), 0x8010, "fused half third-strip cancellation");
    }
#endif
    /* A few exact-result sanity checks on f16 conversion helpers. */
    VT_EQ(int_to_f16(1), 0x3c00, "f16 1.0");
    VT_EQ(int_to_f16(-3), 0xc200, "f16 -3.0");
    VT_EQ(int_to_f16(2048), 0x6800, "f16 2048");
    VT_EQ(vt_trap_count, 0, "no dot traps");
    return vt_finish("vec_dot_fp");
}
