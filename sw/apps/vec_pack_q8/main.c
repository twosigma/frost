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
#include "pack.h"
#include "vec_test.h"

#define MARK 0xa5
#define COUNTERS ((1ul << 9) | (3ul << 4))

/* Truncate and inspect the fraction independently of RVV rounding.
 * Adding 0.5 before truncation would misclassify the word below 0.5. */
static int nearest(float a)
{
    float magnitude = __builtin_fabsf(a);
    int value = (int) magnitude;
    if (magnitude - (float) value >= 0.5f)
        ++value;
    return a < 0 ? -value : value;
}

static void scalar(const float *x, void *out, int64_t k)
{
    uint8_t *dst = out;
    for (int b = 0; b < k; b += 32, dst += 136) {
        for (int row = 0; row < 4; ++row) {
            const float *p = x + row * k + b;
            float peak = 0;
            for (int j = 0; j < 32; ++j) {
                float m = __builtin_fabsf(p[j]);
                if (m > peak)
                    peak = m;
            }
            float scale = peak / 127;
            float inv = scale ? 1 / scale : 0;
            _Float16 h = (_Float16) scale;
            __builtin_memcpy(dst + 2 * row, &h, sizeof(h));
            for (int j = 0; j < 32; ++j)
                dst[8 + 16 * (j / 4) + 4 * row + j % 4] = (uint8_t) nearest(p[j] * inv);
        }
    }
}

static void prepare(int k)
{
    for (int row = 0; row < 4; ++row) {
        for (int i = 0; i < k; ++i) {
            const int column = i % 32;
            float a;
            if (k == 32) {
                /* Unit scale. Include both neighbours of a halfway value. */
                a = column == 31 ? 127 : (float) (column * 4 + row) + 0.5f;
                if (column == 1)
                    a = 0x1.fffffep-2f;
                if (column == 2)
                    a = 0x1.000002p-1f;
            } else if (k == 64) {
                /* Signed zeros and an exact subnormal half scale. */
                a = i < 32 ? 0 : (column == 31 ? 127 : column + row) * 0x1p-20f;
            } else {
                a = (float) ((i * 379 + row * 467 + i * row * 19) % 1531 - 765) * 0x1p-6f;
            }
            input[row * k + i] = (row + i) % 2 ? -a : a;
        }
    }
}

typedef void pack_fn(const float *, void *, int64_t);

static void number(unsigned long n)
{
    vt_putc(' ');
    vt_dec(n);
}

static unsigned long measure(int k, pack_fn *run, uint8_t *dst)
{
    const unsigned long mask = COUNTERS;
    for (int i = 0; i < 136 * (k / 32) + 2 * GUARD; ++i)
        dst[i] = MARK;
    for (int i = 0; i < 4 * k; i += 8)
        (void) *(volatile float *) (input + i);
    VT_CSR_WRITE(fcsr, 8); /* Preserve a pre-existing divide-by-zero flag. */
    VT_CSR_WRITE(mhpmcounter9, 0);
    VT_CSR_WRITE(mhpmcounter4, 0);
    VT_CSR_WRITE(mhpmcounter5, 0);
    __asm__ volatile("csrc mcountinhibit, %0" : : "r"(mask) : "memory");
    run(input, dst + GUARD, k);
    __asm__ volatile("fence rw, rw\n\tcsrs mcountinhibit, %0\n\tnop" : : "r"(mask) : "memory");
    unsigned long flags = VT_CSR_READ(fcsr);
    unsigned long clocks = VT_CSR_READ(mhpmcounter9);
    unsigned long fp = VT_CSR_READ(mhpmcounter4);
    unsigned long port = VT_CSR_READ(mhpmcounter5);
    VT_TRUE(clocks > 0, "elapsed cycles");
    VT_EQ(flags, k == 64 ? 8 : 9, "rounding mode and sticky flags");
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    vt_puts(run == scalar ? "Q8 scalar" : "Q8 vector");
    number(k);
    number(clocks);
    number(fp);
    number(port);
    vt_puts("\r\n");
    return flags;
}

static __attribute__((noinline)) int compare(void)
{
    vt_puts("vec_pack_q8 VLEN=");
    vt_dec(8 * vt_vlenb());
    vt_puts("\r\n");
    if (vt_vlenb() != 32 && vt_vlenb() != 64) {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    __asm__ volatile("csrs mcountinhibit, %0" : : "r"(COUNTERS) : "memory");
    VT_CSR_WRITE(mhpmevent9, 9);
    VT_CSR_WRITE(mhpmevent4, 0x24);
    VT_CSR_WRITE(mhpmevent5, 0x2a);
    vt_puts("Q8 method K cycles fp port\r\n");
    static const int lengths[] = {32, 64, 288, CAPACITY};
    for (unsigned p = 0; p < sizeof(lengths) / sizeof(lengths[0]); ++p) {
        int k = lengths[p];
        int n = 136 * (k / 32);
        prepare(k);
        unsigned long flags = measure(k, scalar, reference);
        VT_EQ(measure(k, pack_q8x4, buffer), flags, "flags");
        for (int i = 0; i < n + 2 * GUARD; ++i) {
            if (i < GUARD || i >= n + GUARD) {
                VT_EQ(reference[i], MARK, "scalar guard");
                VT_EQ(buffer[i], MARK, "vector guard");
            } else {
                VT_EQ(buffer[i], reference[i], "packed byte");
            }
        }
    }
    return vt_finish("vec_pack_q8");
}

int main(void)
{
    /* Enable FP and vector state before entering a function that may
     * spill an FP register or read vlenb in its prologue. */
    vt_enable_vector();
    vt_trap_install();
    return compare();
}
