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

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    vt_puts("vec_decode VLEN=");
    vt_dec(vt_vlenb() * 8);
    vt_puts("\r\n");
    if (vt_vlenb() < 32) {
        vt_puts("Requires VLEN >= 256\r\n<<FAIL>>\r\n");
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
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    return vt_finish("vec_decode");
}
