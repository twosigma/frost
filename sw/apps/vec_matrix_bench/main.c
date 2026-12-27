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

/* 8x128 times 128x8, prepacked for each kernel. Timed calls include all
 * loads, a zero accumulator and the final 8x8 store. Small integral BF16
 * inputs keep both accumulation orders exact. */
#include "vec_test.h"

enum { N = 8, K = 128 };
typedef void kernel(const void *, const void *, uint32_t *);
extern kernel mm4, mm8, mmbf, dot_vx, dot_vv, bf_vf, bf_vv;

#define DDR __attribute__((section(".ddr_bss"), aligned(64)))
/* The largest images are the replicated BF16 vector-vector operands. */
static DDR uint32_t left[N * N * K / 2], right[N * N * K / 2], product[N * N];
static int8_t rows[N][K], cols[N][K];
static uint32_t expected[N * N];

static uint32_t fp32(int value)
{
    union {
        float f;
        uint32_t u;
    } bits = {.f = (float) value};
    return bits.u;
}

static void reference(int bits)
{
    uint64_t seed = 0x8b3a9fe2f8c42271ULL;
    unsigned range = bits == 8 ? 256 : 16;
    for (int i = 0; i < N; i++) {
        for (int k = 0; k < K; k++) {
            rows[i][k] = (int) (vt_rand(&seed) % range) - (int) range / 2;
            cols[i][k] = (int) (vt_rand(&seed) % range) - (int) range / 2;
        }
    }
    for (int j = 0; j < N; j++) {
        for (int i = 0; i < N; i++) {
            int acc = 0;
            for (int k = 0; k < K; k++)
                acc += rows[i][k] * cols[j][k];
            expected[j * N + i] = bits == 16 ? fp32(acc) : (uint32_t) acc;
        }
    }
}

/* One 32-bit word per row of A and per column of B at each K step.
 * Give the packed dots sign-extended bytes even for the int4 input. */
static uint32_t pack(const int8_t *x, int bits)
{
    uint32_t word = 0;
    for (int i = 0; i < 32 / bits; i++) {
        uint32_t field = bits == 16 ? fp32(x[i]) >> 16 : x[i] & ((1u << bits) - 1);
        word |= field << (i * bits);
    }
    return word;
}

static void flush(const uint32_t *data, int words)
{
    for (int i = 0; i < words; i += 16)
        __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2" : : "r"(data + i) : "memory");
}

static uint64_t cycles(void)
{
    uint64_t now;
    __asm__ volatile("fence rw,rw\nrdcycle %0\nfence rw,rw" : "=r"(now) : : "memory");
    return now;
}

static void measure(const char *name, kernel *fn, int words)
{
    fn(left, right, product);
    for (int stream = 0; stream < 2; stream++) {
        /* Poison every result to detect a partial store. Keep output hot. */
        for (int i = 0; i < N * N; i++)
            product[i] = ~expected[i];
        if (stream) {
            __asm__ volatile("fence rw,rw" ::: "memory");
            flush(left, words);
            flush(right, words);
        }
        VT_CSR_WRITE(fflags, 0);
        uint64_t start = cycles();
        fn(left, right, product);
        uint64_t elapsed = cycles() - start;
        VT_EQ(vt_trap_count, 0, "unexpected trap");
        VT_EQ(VT_CSR_READ(fflags), 0, "exact arithmetic");
        VT_EQ(VT_CSR_READ(vstart), 0, "restart");
        for (int i = 0; i < N * N; i++)
            VT_EQ(product[i], expected[i], "matrix product");
        vt_puts(name);
        vt_puts(stream ? " DDR " : " warm ");
        vt_dec(elapsed);
        vt_puts(" cycles\r\n");
    }
}

static void run(int bits)
{
    reference(bits);
    int n = 0;
    for (int k = 0; k < K; k += 32 / bits) {
        for (int i = 0; i < N; i++) {
            left[n] = pack(&rows[i][k], bits);
            right[n++] = pack(&cols[i][k], bits);
        }
    }
    vt_puts(bits == 4 ? "int4\r\n" : bits == 8 ? "int8\r\n" : "bf16\r\n");
    measure("Zvvm", bits == 4 ? mm4 : bits == 8 ? mm8 : mmbf, n);

    int step = bits == 16 ? 1 : 4;
    for (int repeat = 1; repeat <= N; repeat *= N) {
        /* Broadcast one scalar per column or replicate both input vectors
         * in advance to cover every output lane with a single .vv. */
        n = 0;
        for (int k = 0; k < K; k += step) {
            for (int j = 0; j < repeat; j++) {
                for (int i = 0; i < N; i++) {
                    int col = repeat == 1 ? i : j;
                    if (step == 1) {
                        int shift = 16 * (n & 1);
                        left[n / 2] = (shift ? left[n / 2] : 0) | (fp32(rows[i][k]) >> 16) << shift;
                        right[n / 2] = (shift ? right[n / 2] : 0) | (fp32(cols[col][k]) >> 16)
                                                                        << shift;
                    } else {
                        left[n] = pack(&rows[i][k], 8);
                        right[n] = pack(&cols[col][k], 8);
                    }
                    n++;
                }
            }
        }
        if (step == 1)
            measure(repeat == 1 ? "bf.vf" : "bf.vv", repeat == 1 ? bf_vf : bf_vv, n / 2);
        else
            measure(repeat == 1 ? "dot.vx" : "dot.vv", repeat == 1 ? dot_vx : dot_vv, n);
    }
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb(), 32, "VLEN");
    run(4);
    run(8);
    run(16);
    return vt_finish("vec_matrix_bench");
}
