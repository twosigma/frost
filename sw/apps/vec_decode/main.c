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

static float key[N * STRIDE], q[WIDTH], p[N], scores[N + 1], sum[WIDTH + 1];
static _Float16 half_key[N * STRIDE];

static void attention(int mode)
{
    const int single = mode == 2;
    const int rounded = mode == 1;
    scores[N] = sum[WIDTH] = 1000;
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
    VT_TRUE(scores[N] == 1000 && sum[WIDTH] == 1000, "attention guard");
}

static void softmax(void)
{
    float x[DIM];
    double ref[DIM], total = 0;
    for (int j = 0; j < DIM; ++j) {
        /* exp(-j/8) for a permuted row. The recurrence is independent
         * of the range reduction and polynomial in the vector kernel. */
        int power = j * 13 % DIM;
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
    for (int i = 0; i < DIM; ++i) {
        VT_TRUE(__builtin_fabs(x[i] - ref[i] / total) < 1e-6, "probability");
        if (ref[i] == 0)
            VT_TRUE(x[i] == 0, "zero probability");
        x[i] = -__builtin_inff();
    }
    VT_EQ(normalize_scores(x, DIM, 1), 0, "fully masked");
    VT_EQ(normalize_scores(x, 0, 1), 0, "empty row");
    /* Three lanes remain in the last chunk. A lone finite maximum
     * earlier in the row must survive both the max and sum updates. */
    x[15] = -40;
    VT_EQ(normalize_scores(x, DIM, 1), 1, "partial maximum");
    for (int j = 0; j < DIM; ++j) {
        VT_TRUE(x[j] == (j == 15 ? 1 : 0), "partial sum");
        x[j] = -__builtin_inff();
    }

    /* A normal result near the lower cutoff and the first zero below it. */
    x[0] = 0;
    x[1] = -87;
    x[2] = -87.125f;
    VT_EQ(normalize_scores(x, 3, 1), 1, "cutoff row");
    VT_TRUE(x[0] == 1 && x[1] > 1.6458e-38f && x[1] < 1.6459e-38f && x[2] == 0, "cutoff");
    x[0] = x[1] = x[2] = -__builtin_inff();
    x[17] = x[64] = 5;
    VT_EQ(sample_greedy(x, DIM), 17, "first maximum");
    x[66] = 6;
    VT_EQ(sample_greedy(x, DIM), 66, "tail maximum");
}

static void norm(int rms)
{
    float x[DIM], gain[DIM], bias[DIM];
    double sum_sq = 0;
    double mean = rms ? 0 : 1;
    for (int j = 0; j < DIM; ++j) {
        x[j] = j - 32;
        gain[j] = 1 + j * 0.125f;
        bias[j] = j * -0.25f;
        sum_sq += (x[j] - mean) * (x[j] - mean);
    }
    normalize_layer(x, gain, rms ? NULL : bias, DIM, 0.125f, rms);
    double root;
    __asm__("fsqrt.d %0, %1" : "=f"(root) : "f"(sum_sq / DIM + 0.125));
    for (int j = 0; j < DIM; ++j) {
        double ref = (j - 32 - mean) / root * gain[j] + (rms ? 0 : bias[j]);
        VT_TRUE(__builtin_fabs(x[j] - ref) < 0.000005, "normalization");
    }
}

static void rotary(void)
{
    float x[2 * DIM], c[DIM], s[DIM];
    for (int j = 0; j < DIM; ++j) {
        c[j] = j & 1 ? 0 : -1;
        s[j] = j & 1 ? 1 : 0;
        x[2 * j] = j;
        x[2 * j + 1] = 2 * j + 1;
    }
    rotate_pairs(x, c, s, DIM);
    for (int j = 0; j < DIM; ++j) {
        VT_TRUE(x[2 * j] == j * c[j] - (2 * j + 1) * s[j], "rotary even");
        VT_TRUE(x[2 * j + 1] == j * s[j] + (2 * j + 1) * c[j], "rotary odd");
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
    else
        scores16(row, k, 288, query, 128, mode);
    unsigned long a = stamp(query);
    int ok = normalize_scores(row, 128, 0.125f);
    unsigned long b = stamp(query);
    if (mode == 2)
        values32(out, v, 288, row, 128);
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
    softmax();
    norm(0);
    norm(1);
    rotary();

    vt_puts("HEAD mode repeat keys softmax values total\r\n");
    for (int mode = 0; mode < 3; mode++) {
        measure(mode, 0);
        measure(mode, 1);
    }
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    return vt_finish("vec_decode");
}
