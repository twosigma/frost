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

/* Self-check one 48-feature head and the surrounding vector operations.
 * Every output is checked against scalar arithmetic before <<PASS>>. */

#include "bench.h"
#include "decode.h"
#include "vec_test.h"

enum { N = 19, STRIDE = 53, WIDTH = 48, DIM = 67 };

static float key[N * STRIDE], q[WIDTH], p[N];
static _Float16 half_key[N * STRIDE];

/* Return the interior so either end can be checked after a vector store. */
static float *guarded(float *storage, size_t n)
{
    storage[0] = -1234;
    storage[n + 1] = 5678;
    return storage + 1;
}

static void check_guards(const float *x, size_t n)
{
    VT_TRUE(x[-1] == -1234, "leading guard");
    VT_TRUE(x[n] == 5678, "trailing guard");
}

static void attention(int mode)
{
    const int single = mode == 2;
    const int rounded = mode == 1;
    float a[N + 2], b[WIDTH + 2];
    float *scores = guarded(a, N), *sum = guarded(b, WIDTH);
    if (single) {
        scores32(scores, key, STRIDE, q, N);
        values32(sum, key, STRIDE, p, N);
    } else {
        scores16(scores, half_key, STRIDE, q, N, rounded);
        values16(sum, half_key, STRIDE, p, N, rounded);
    }
    for (int row = 0; row < N; ++row) {
        double ref = 0;
        for (int j = 0; j < WIDTH; ++j) {
            double k = single ? key[row * STRIDE + j] : (float) half_key[row * STRIDE + j];
            ref += k * (rounded ? (float) (_Float16) q[j] : q[j]);
        }
        VT_TRUE(__builtin_fabs(scores[row] - ref) < 0.00001, "key dot");
    }
    for (int j = 0; j < WIDTH; ++j) {
        double ref = 0;
        for (int row = 0; row < N; ++row) {
            double v = single ? key[row * STRIDE + j] : (float) half_key[row * STRIDE + j];
            ref += v * (rounded ? (float) (_Float16) p[row] : p[row]);
        }
        VT_TRUE(__builtin_fabs(sum[j] - ref) < 0.00001, "value sum");
    }
    check_guards(scores, N);
    check_guards(sum, WIDTH);
}

static uint32_t bits(float x)
{
    uint32_t word;
    __builtin_memcpy(&word, &x, sizeof(word));
    return word;
}

/* Compare against the original tree and ordered value sum. Include a
 * short group, an exact group, a remainder and an empty prefix. */
static void compare_half(void)
{
    float reference[WIDTH], guarded_out[WIDTH + 2];
    static const size_t lengths[] = {0, 3, 4, 7, 8, 16, 18, N};
    for (unsigned i = 0; i < sizeof(lengths) / sizeof(lengths[0]); ++i) {
        size_t n = lengths[i];
        float *out = guarded(guarded_out, n);
        VT_CSR_WRITE(fflags, 8);
        scores16(reference, half_key, STRIDE, q, n, 0);
        unsigned long flags = VT_CSR_READ(fflags);
        VT_CSR_WRITE(fflags, 8);
        scores16_grouped(out, half_key, STRIDE, q, n, 0);
        VT_EQ(VT_CSR_READ(fflags), flags, "score flags");
        check_guards(out, n);
        for (size_t j = 0; j < n; ++j)
            VT_EQ(bits(out[j]), bits(reference[j]), "grouped score");

        out = guarded(guarded_out, WIDTH);
        VT_CSR_WRITE(fflags, 8);
        values16(reference, half_key, STRIDE, p, n, 0);
        flags = VT_CSR_READ(fflags);
        VT_CSR_WRITE(fflags, 8);
        values16_paired(out, half_key, STRIDE, p, n, 0);
        VT_EQ(VT_CSR_READ(fflags), flags, "value flags");
        check_guards(out, WIDTH);
        for (size_t j = 0; j < WIDTH; ++j)
            VT_EQ(bits(out[j]), bits(reference[j]), "paired value");
    }

    /* Widening with +0 must keep the signs of negative zero inputs.
     * Use positive query entries so every partial product is -0. */
    float ones[WIDTH], out[8];
    _Float16 negative[8 * WIDTH];
    for (int j = 0; j < WIDTH; ++j)
        ones[j] = 1;
    for (int j = 0; j < 8 * WIDTH; ++j)
        negative[j] = -0.0f;
    scores16_grouped(out, negative, WIDTH, ones, 8, 0);
    for (int j = 0; j < 8; ++j)
        VT_EQ(bits(out[j]), 0x80000000u, "negative zero");
}

static void softmax(void)
{
    float storage[DIM + 2];
    float *x = guarded(storage, DIM);
    double ref[DIM], total = 0;
    for (int j = 0; j < DIM; ++j) {
        /* The maximum at 47 arrives after the first chunk at both widths.
         * Compute exp(-power/8) independently of the vector polynomial. */
        int power = (j + 20) * 13 % DIM;
        x[j] = 1200 - power * 0.25f;
        ref[j] = 1;
        for (int i = 0; i < power; ++i)
            ref[j] *= 0.8824969025845954;
        if (j == 4 || j == 65) {
            x[j] = j == 4 ? -__builtin_inff() : -1000;
            ref[j] = 0;
        }
        total += ref[j];
    }
    VT_EQ(normalize_scores(x, DIM, 0.5f), 1, "active row");
    check_guards(x, DIM);
    for (int i = 0; i < DIM; ++i) {
        VT_TRUE(__builtin_fabs(x[i] - ref[i] / total) < 1e-6, "probability");
        if (ref[i] == 0)
            VT_TRUE(x[i] == 0, "zero probability");
        x[i] = -__builtin_inff();
    }
    VT_EQ(normalize_scores(x, DIM, 1), 0, "fully masked");
    check_guards(x, DIM);
    VT_EQ(normalize_scores(x, 0, 1), 0, "empty row");
    VT_TRUE(x[0] == -__builtin_inff(), "empty guard");
    check_guards(x, DIM);
    /* If the first chunk is masked, a later chunk can still make
     * the row active. The normalized result is exactly one. */
    x[47] = -40;
    VT_EQ(normalize_scores(x, DIM, 1), 1, "late maximum");
    check_guards(x, DIM);
    for (int j = 0; j < DIM; ++j) {
        VT_TRUE(x[j] == (j == 47 ? 1 : 0), "late probability");
        x[j] = -__builtin_inff();
    }
    /* Three lanes remain in the last chunk. A lone finite maximum
     * earlier in the row must survive both the max and sum updates. */
    x[15] = -40;
    VT_EQ(normalize_scores(x, DIM, 1), 1, "partial maximum");
    check_guards(x, DIM);
    for (int j = 0; j < DIM; ++j) {
        VT_TRUE(x[j] == (j == 15 ? 1 : 0), "partial sum");
        x[j] = -__builtin_inff();
    }

    /* A normal result near the lower cutoff and the first zero below it. */
    x[0] = 0;
    x[1] = -87;
    x[2] = -87.125f;
    x[3] = 5678;
    VT_EQ(normalize_scores(x, 3, 1), 1, "cutoff row");
    VT_TRUE(x[0] == 1 && x[1] > 1.6458e-38f && x[1] < 1.6459e-38f && x[2] == 0, "cutoff");
    check_guards(x, 3);
    x[0] = x[1] = x[2] = x[3] = -__builtin_inff();
    x[17] = x[64] = 5;
    VT_EQ(sample_greedy(x, DIM), 17, "first maximum");
    x[66] = 6;
    VT_EQ(sample_greedy(x, DIM), 66, "tail maximum");
}

static void norm(int rms)
{
    float storage[DIM + 2], gain[DIM], bias[DIM];
    float *x = guarded(storage, DIM);
    double sum_sq = 0;
    double mean = rms ? 0 : 1;
    for (int j = 0; j < DIM; ++j) {
        x[j] = j - 32;
        gain[j] = 1 + j * 0.125f;
        bias[j] = j * -0.25f;
        sum_sq += (x[j] - mean) * (x[j] - mean);
    }
    normalize_layer(x, gain, rms ? NULL : bias, DIM, 0.125f, rms);
    check_guards(x, DIM);
    double root;
    __asm__("fsqrt.d %0, %1" : "=f"(root) : "f"(sum_sq / DIM + 0.125));
    for (int j = 0; j < DIM; ++j) {
        double ref = (j - 32 - mean) / root * gain[j] + (rms ? 0 : bias[j]);
        VT_TRUE(__builtin_fabs(x[j] - ref) < 0.000005, "normalization");
    }
}

static void rotary(void)
{
    float storage[2 * DIM + 2], c[DIM], s[DIM];
    float *x = guarded(storage, 2 * DIM);
    for (int j = 0; j < DIM; ++j) {
        c[j] = j & 1 ? 0 : -1;
        s[j] = j & 1 ? 1 : 0;
        x[2 * j] = j;
        x[2 * j + 1] = 2 * j + 1;
    }
    /* Exercise both products together, including in the tail. */
    for (int j = 2; j < DIM; j += 4) {
        c[j] = 0.6f;
        s[j] = 0.8f;
    }
    rotate_pairs(x, c, s, DIM);
    check_guards(x, 2 * DIM);
    for (int j = 0; j < DIM; ++j) {
        double a = j, b = 2 * j + 1;
        /* Allow two FP32 roundings for the oblique rotations. */
        double tol = c[j] && s[j] ? 2e-7 * (a + b) : 0;
        VT_TRUE(__builtin_fabs(x[2 * j] - (a * c[j] - b * s[j])) <= tol, "rotary even");
        VT_TRUE(__builtin_fabs(x[2 * j + 1] - (a * s[j] + b * c[j])) <= tol, "rotary odd");
    }
}

/* Drain preceding vector memory operations before reading the clock. */
static inline unsigned long stamp(const float *ptr)
{
    unsigned long value;
    __asm__ volatile("vsetivli zero, 0, e8, m1, ta, ma\n\tvle8.v v0, (%1)\n\tfence rw, rw\n\t"
                     "nop\n\tnop\n\tnop\n\tnop\n\trdcycle %0"
                     : "=r"(value)
                     : "r"(ptr)
                     : "v0", "memory");
    return value;
}

static void field(unsigned long x)
{
    vt_putc(' ');
    vt_dec(x);
}

static void measure(int mode, int repeat)
{
    const struct head_case *in = inputs + mode;
    const float *query = in->query;
    const void *k = in->key, *v = in->value;
    float *row = workspace, *out = row + 128;
    for (int i = 0; i < WIDTH; i += 8)
        (void) *(const volatile float *) (query + i);
    unsigned long start = stamp(query);
    if (mode == 2)
        scores32(row, k, 288, query, 128);
    else if (mode == 3)
        scores16_grouped(row, k, 288, query, 128, 0);
    else
        scores16(row, k, 288, query, 128, mode);
    unsigned long a = stamp(query);
    int ok = normalize_scores(row, 128, 0.125f);
    unsigned long b = stamp(query);
    if (mode == 2)
        values32(out, v, 288, row, 128);
    else if (mode == 3)
        values16_paired(out, v, 288, row, 128, 0);
    else
        values16(out, v, 288, row, 128, mode);
    unsigned long end = stamp(query);

    vt_puts("HEAD");
    field(mode);
    field(repeat);
    field(a - start);
    field(b - a);
    field(end - b);
    field(end - start);
    vt_puts("\r\n");
    VT_TRUE(ok, "active head");
    VT_TRUE(start < a && a < b && b < end, "stage clocks");
    for (int j = 0; j < WIDTH; j++) {
        float tol = mode == 1 ? 0.0001f : 0.000002f;
        VT_TRUE(__builtin_fabsf(in->expected[j] - out[j]) < tol, "attention head");
    }
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    vt_puts("vec_decode VLEN=");
    vt_dec(vt_vlenb() * 8);
    vt_puts("\r\n");
    if (vt_vlenb() != 32 && vt_vlenb() != 64) {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    for (int j = 0; j < WIDTH; j++)
        q[j] = (j % 9 - 3) / 7.0f;
    for (int row = 0; row < N; ++row) {
        p[row] = (row + 1) / 190.0f;
        for (int j = 0; j < STRIDE; ++j) {
            key[row * STRIDE + j] = ((j + 3) * (row + 1) % 29 - 12) / 17.0f;
            half_key[row * STRIDE + j] = (_Float16) key[row * STRIDE + j];
        }
    }
    for (int mode = 0; mode < 3; ++mode)
        attention(mode);
    compare_half();
    softmax();
    norm(0);
    norm(1);
    rotary();

    vt_puts("HEAD mode repeat keys softmax values total\r\n");
    for (int mode = 0; mode < 4; mode++) {
        measure(mode, 0);
        measure(mode, 1);
    }
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    return vt_finish("vec_decode");
}
