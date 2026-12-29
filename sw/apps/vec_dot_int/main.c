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
 * Integer dot products at 8, 16, 32 and 64 bits (dot_rvv.S): widening
 * multiply with widening reduction (int8, uint8, mixed-sign int8, int16,
 * int32), wrapping 64-bit multiply, and per-lane multiply-accumulate with
 * a tail-undisturbed vsetvli at every element width. Compared with scalar
 * loops over vector lengths that cover empty, single-element, partial-strip,
 * exact-strip and multi-strip inputs, with extreme-value operands. Grouped
 * variants check m2/m4/m8 boundaries and independent accumulators as well.
 * Single calls to the benchmark's widening i32 dot start with seeded
 * accumulator lanes and a specified VL.
 */

#include "dot_variants.h"
#include "vec_test.h"
#include <stddef.h>
#include <stdint.h>
#include <string.h>

int64_t dot_i8(const int8_t *a, const int8_t *b, size_t n);
int64_t dot_u8(const uint8_t *a, const uint8_t *b, size_t n);
int64_t dot_su8(const int8_t *a, const uint8_t *b, size_t n);
int64_t dot_i16(const int16_t *a, const int16_t *b, size_t n);
int64_t dot_i32(const int32_t *a, const int32_t *b, size_t n);
int64_t dot_i64(const int64_t *a, const int64_t *b, size_t n);
int64_t dot_i8_vmacc(const int8_t *a, const int8_t *b, size_t n);
int64_t dot_i16_vmacc(const int16_t *a, const int16_t *b, size_t n);
int64_t dot_i32_vmacc(const int32_t *a, const int32_t *b, size_t n);
int64_t dot_i64_vmacc(const int64_t *a, const int64_t *b, size_t n);
int64_t
dot_i32_vwmacc_seeded(const int32_t *a, const int32_t *b, size_t n, size_t vl, const uint64_t *acc);

#define MAXN 2200
static uint64_t seed = 0xfeedfacecafebeefull;
static union {
    int8_t i8[MAXN];
    int16_t i16[MAXN];
    int32_t i32[MAXN];
    int64_t i64[MAXN];
    uint8_t u8[MAXN];
} a, b;

static unsigned long sizes[40];
static unsigned size_count;

static void check_vwmacc(size_t n, size_t vl, const uint64_t *acc, const char *what)
{
    uint64_t want = 0;
    for (size_t i = 0; i < n; i++)
        want += (uint64_t) ((int64_t) a.i32[i] * b.i32[i]);
    uint64_t got = (uint64_t) dot_i32_vwmacc_seeded(a.i32, b.i32, n, vl, acc);
    if (got != want) {
        vt_puts("n=");
        vt_dec(n);
        vt_puts(" entry_vl=");
        vt_dec(vl);
        vt_puts(" ");
    }
    VT_EQ(got, want, what);
}

static void test_vwmacc(size_t lanes)
{
    uint64_t acc[lanes];
    const size_t count = lanes > 32 ? 2 * lanes : 64;
    const size_t lengths[] = {0, 1, lanes - 1, lanes, lanes + 1, (2 * lanes) - 1, 64};
    const size_t entry_vls[] = {0, 1, lanes};

    /* Isolate a stale lane on full strips, then a live lane above a one-element tail. */
    memset(a.i32, 0, count * sizeof(int32_t));
    memset(b.i32, 0, count * sizeof(int32_t));
    memset(acc, 0, sizeof acc);
    acc[1] = 1;
    check_vwmacc(64, 1, acc, "vwmacc dirty entry");
    acc[1] = 0;
    a.i32[1] = b.i32[1] = 1;
    check_vwmacc(lanes + 1, lanes, acc, "vwmacc short tail");

    memset(acc, 0xa5, sizeof acc);
    for (size_t i = 0; i < count; i++) {
        a.i32[i] = (i % 2) ? (int) i - 100000 : (int) i + 70000;
        b.i32[i] = (i % 4) >= 2 ? (int) i + 120000 : (int) i - 90000;
    }
    for (size_t i = 0; i < sizeof lengths / sizeof lengths[0]; i++)
        for (size_t j = 0; j < sizeof entry_vls / sizeof entry_vls[0]; j++)
            check_vwmacc(lengths[i], entry_vls[j], acc, "vwmacc signed");
}

static void init_sizes(unsigned long bytes)
{
    sizes[size_count++] = 0;
    sizes[size_count++] = 1;
    sizes[size_count++] = 7;
    sizes[size_count++] = 1000;
    /* Every e8..e64/m2..m8 boundary, including a tail after three strips. */
    for (size_t lanes = bytes / 8; lanes <= 8 * bytes; lanes *= 2) {
        sizes[size_count++] = lanes - 1;
        sizes[size_count++] = lanes;
        sizes[size_count++] = lanes + 1;
        sizes[size_count++] = 3 * lanes + 5;
    }
}

/* Operand mix: random with frequent extremes. */
static unsigned ordinary_signs;
static int64_t pick(unsigned bits, int is_signed)
{
    uint64_t r = vt_rand(&seed);
    unsigned sel = (unsigned) (r >> 60);
    uint64_t mask = bits == 64 ? ~0ull : ((1ull << bits) - 1);
    uint64_t v = vt_rand(&seed) & mask;
    if (sel == 0)
        v = is_signed ? (1ull << (bits - 1)) : mask; /* most negative / max */
    else if (sel == 1)
        v = is_signed ? ((1ull << (bits - 1)) - 1) & mask : mask;
    else if (sel == 2)
        v = mask; /* -1 or max */
    else if (bits == 64 && v != UINT64_MAX && v != (1ull << 63) && v != INT64_MAX)
        ordinary_signs |= 1u << (v >> 63);
    if (bits < 64 && is_signed && (v >> (bits - 1)) & 1)
        return (int64_t) (v | ~mask);
    return (int64_t) v;
}

static void check_i64(size_t n)
{
    uint64_t m64 = 0;
    for (size_t i = 0; i < n; i++)
        m64 += (uint64_t) a.i64[i] * (uint64_t) b.i64[i];
    VT_EQ((uint64_t) dot_i64(a.i64, b.i64, n), m64, "dot_i64");
    VT_EQ((uint64_t) dot_i64_vmacc(a.i64, b.i64, n), m64, "dot_i64_vmacc");
    VT_EQ((uint64_t) dot_i64_acc2_m8(a.i64, b.i64, n), m64, "dot_i64_acc2_m8");
    VT_EQ((uint64_t) dot_i64_acc2_m4(a.i64, b.i64, n), m64, "dot_i64_acc2_m4");
    VT_EQ((uint64_t) dot_i64_acc2_m2(a.i64, b.i64, n), m64, "dot_i64_acc2_m2");
}

static void test_int(void)
{
    for (unsigned s = 0; s < size_count; s++) {
        size_t n = sizes[s];
        for (unsigned round = 0; round < 3; round++) {
            for (size_t i = 0; i < n; i++) {
                a.i64[i] = 0;
                b.i64[i] = 0;
            }
            /* int8 */
            for (size_t i = 0; i < n; i++) {
                a.i8[i] = (int8_t) pick(8, 1);
                b.i8[i] = (int8_t) pick(8, 1);
            }
            int32_t w32 = 0;
            for (size_t i = 0; i < n; i++)
                w32 += (int32_t) a.i8[i] * b.i8[i];
            VT_EQ(dot_i8(a.i8, b.i8, n), (int64_t) w32, "dot_i8");
            VT_EQ((int64_t) dot_i8_m4(a.i8, b.i8, n), (int64_t) w32, "dot_i8_m4");
            VT_EQ((int64_t) dot_i8_m2(a.i8, b.i8, n), (int64_t) w32, "dot_i8_m2");
            uint8_t m8 = 0;
            for (size_t i = 0; i < n; i++)
                m8 = (uint8_t) (m8 + (uint8_t) ((uint8_t) a.i8[i] * (uint8_t) b.i8[i]));
            VT_EQ((uint8_t) dot_i8_vmacc(a.i8, b.i8, n), m8, "dot_i8_vmacc");
            VT_EQ((uint8_t) dot_i8_acc2_m8(a.i8, b.i8, n), m8, "dot_i8_acc2_m8");
            VT_EQ((uint8_t) dot_i8_acc2_m4(a.i8, b.i8, n), m8, "dot_i8_acc2_m4");
            VT_EQ((uint8_t) dot_i8_acc2_m2(a.i8, b.i8, n), m8, "dot_i8_acc2_m2");
            uint32_t u32 = 0;
            for (size_t i = 0; i < n; i++)
                u32 += (uint32_t) a.u8[i] * b.u8[i];
            VT_EQ((uint32_t) dot_u8(a.u8, b.u8, n), u32, "dot_u8");
            VT_EQ((uint32_t) dot_u8_m4(a.u8, b.u8, n), (uint32_t) u32, "dot_u8_m4");
            VT_EQ((uint32_t) dot_u8_m2(a.u8, b.u8, n), (uint32_t) u32, "dot_u8_m2");
            w32 = 0;
            for (size_t i = 0; i < n; i++)
                w32 += (int32_t) a.i8[i] * (int32_t) b.u8[i];
            VT_EQ(dot_su8(a.i8, b.u8, n), (int64_t) w32, "dot_su8");
            VT_EQ((int64_t) dot_su8_m4(a.i8, b.u8, n), (int64_t) w32, "dot_su8_m4");
            VT_EQ((int64_t) dot_su8_m2(a.i8, b.u8, n), (int64_t) w32, "dot_su8_m2");

            /* int16 */
            for (size_t i = 0; i < n; i++) {
                a.i16[i] = (int16_t) pick(16, 1);
                b.i16[i] = (int16_t) pick(16, 1);
            }
            int64_t w64 = 0;
            for (size_t i = 0; i < n; i++)
                w64 += (int64_t) a.i16[i] * b.i16[i];
            VT_EQ(dot_i16(a.i16, b.i16, n), w64, "dot_i16");
            VT_EQ((int64_t) dot_i16_m4(a.i16, b.i16, n), (int64_t) w64, "dot_i16_m4");
            VT_EQ((int64_t) dot_i16_m2(a.i16, b.i16, n), (int64_t) w64, "dot_i16_m2");
            uint16_t m16 = 0;
            for (size_t i = 0; i < n; i++)
                m16 = (uint16_t) (m16 + (uint16_t) ((uint32_t) (uint16_t) a.i16[i] *
                                                    (uint32_t) (uint16_t) b.i16[i]));
            VT_EQ((uint16_t) dot_i16_vmacc(a.i16, b.i16, n), m16, "dot_i16_vmacc");
            VT_EQ((uint16_t) dot_i16_acc2_m8(a.i16, b.i16, n), m16, "dot_i16_acc2_m8");
            VT_EQ((uint16_t) dot_i16_acc2_m4(a.i16, b.i16, n), m16, "dot_i16_acc2_m4");
            VT_EQ((uint16_t) dot_i16_acc2_m2(a.i16, b.i16, n), m16, "dot_i16_acc2_m2");

            /* int32 */
            for (size_t i = 0; i < n; i++) {
                a.i32[i] = (int32_t) pick(32, 1);
                b.i32[i] = (int32_t) pick(32, 1);
            }
            w64 = 0;
            for (size_t i = 0; i < n; i++)
                w64 = (int64_t) ((uint64_t) w64 + (uint64_t) ((int64_t) a.i32[i] * b.i32[i]));
            VT_EQ(dot_i32(a.i32, b.i32, n), w64, "dot_i32");
            VT_EQ(dot_i32_wacc2_m4(a.i32, b.i32, n), w64, "dot_i32_wacc2_m4");
            VT_EQ((int64_t) dot_i32_m4(a.i32, b.i32, n), (int64_t) w64, "dot_i32_m4");
            VT_EQ(dot_i32_wacc2_m2(a.i32, b.i32, n), w64, "dot_i32_wacc2_m2");
            VT_EQ((int64_t) dot_i32_m2(a.i32, b.i32, n), (int64_t) w64, "dot_i32_m2");
            uint32_t m32 = 0;
            for (size_t i = 0; i < n; i++)
                m32 += (uint32_t) a.i32[i] * (uint32_t) b.i32[i];
            VT_EQ((uint32_t) dot_i32_vmacc(a.i32, b.i32, n), m32, "dot_i32_vmacc");
            VT_EQ((uint32_t) dot_i32_acc2_m8(a.i32, b.i32, n), m32, "dot_i32_acc2_m8");
            VT_EQ((uint32_t) dot_i32_acc2_m4(a.i32, b.i32, n), m32, "dot_i32_acc2_m4");
            VT_EQ((uint32_t) dot_i32_acc2_m2(a.i32, b.i32, n), m32, "dot_i32_acc2_m2");

            /* int64 */
            for (size_t i = 0; i < n; i++) {
                a.i64[i] = pick(64, 1);
                b.i64[i] = pick(64, 1);
            }
            check_i64(n);
        }
    }
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned long bytes = vt_vlenb();
#ifdef VEC_VLEN
    VT_EQ(bytes, VEC_VLEN / 8, "configured vlenb");
    bytes = VEC_VLEN / 8;
#endif
    if (bytes != 16 && bytes != 32 && bytes != 64) {
        VT_TRUE(0, "unsupported length");
        return vt_finish("vec_dot_int");
    }
    test_vwmacc(4 * bytes / sizeof(int32_t));
    init_sizes(bytes);
    test_int();
    /* Isolate products on both sides of each possible vector boundary
     * and in the last pair. A lost or repeated word changes the result. */
    memset(a.i64, 0, 65 * sizeof(*a.i64));
    for (size_t i = 0; i < 65; i++)
        b.i64[i] = -3;
    a.i64[15] = INT64_MIN;
    a.i64[16] = INT64_MAX;
    a.i64[31] = -17;
    a.i64[32] = 31;
    a.i64[62] = 43;
    a.i64[63] = -81;
    a.i64[64] = 23;
    check_i64(63);
    check_i64(64);
    check_i64(65);
    VT_EQ(ordinary_signs, 3, "ordinary e64 signs");
    for (unsigned bit = 56; bit < 64; ++bit) {
        a.i64[0] = (int64_t) (1ull << bit);
        b.i64[0] = (int64_t) (0x93317b05519de703ull + 2 * bit);
        check_i64(1);
    }
    VT_EQ(vt_trap_count, 0, "unexpected dot trap");
    return vt_finish("vec_dot_int");
}
