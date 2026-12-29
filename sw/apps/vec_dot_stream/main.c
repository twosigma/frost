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

/* Compare one scale array per 32-row tile with one for the entire matrix.
 * Compare separate calls with one call on two or four packed inputs.
 * Each weight copy starts cold. */
#include "cases.h"
#include "vec_test.h"

#define GUARD 16
#define MARKER 0x7fc00001u
#define MASK 0x7f8ul
#define COUNTERS(OP) OP(3) OP(4) OP(5) OP(6) OP(7) OP(8) OP(9) OP(10)

static inline void stop(void)
{
    __asm__ volatile("csrs mcountinhibit, %0\n\tnop" : : "r"(MASK) : "memory");
}

static inline void drain(const void *p)
{
    __asm__ volatile("vsetivli zero, 0, e8, m1, ta, ma\n\t"
                     "vle8.v v0, (%0)\n\tfence rw, rw\n\tnop\n\tnop\n\tnop\n\tnop"
                     :
                     : "r"(p)
                     : "v0", "memory");
}

static void tile512(int k, float *out, size_t bs, const void *w, const void *x, int nr, int nc)
{
    const uint8_t *tile = w;
    for (int i = 0; i < nc; i += Q4_TILE, tile += (size_t) k * 18)
        mv4_512(k, out + i, bs, tile, x, nr, Q4_TILE);
}

/* Separate four interleaved inputs once per matrix. Prepare the byte
 * order each existing kernel expects, then reuse it across tiles. */
static void separate(int k, float *out, size_t bs, const void *w, const void *x, int nr, int nc)
{
    _Alignas(64) uint8_t row[MAX_COLUMNS / Q4_BLOCK * Q4_ACTIVATION_BYTES];
    int wide = vt_vlenb() == 64;
    q4_gemv_fn *run = wide ? tile512 : dot4_split;
    for (int i = 0; i < nr; ++i) {
        const uint8_t *src = x;
        for (int b = 0; b < k / Q4_BLOCK; ++b, src += 136) {
            int scale = wide ? k + 2 * b : 34 * b;
            uint8_t *dst = row + (wide ? 32 * b : 34 * b + 2);
            __builtin_memcpy(row + scale, src + 2 * i, 2);
            for (int j = 0; j < Q4_BLOCK; j += 4)
                __builtin_memcpy(dst + j, src + 8 + 4 * (j + i), 4);
        }
        run(k, out + i * bs, bs, w, row, 1, nc);
    }
}

/* Conventional Q8_0 rows need no conversion on the narrow path. */
static void twice(int k, float *out, size_t bs, const void *w, const void *x, int nr, int nc)
{
    const uint8_t *row = x;
    _Alignas(64) uint8_t words[MAX_COLUMNS / Q4_BLOCK * Q4_ACTIVATION_BYTES];
    for (int i = 0; i < nr; ++i, row += k / Q4_BLOCK * Q4_ACTIVATION_BYTES) {
        if (vt_vlenb() == 32) {
            dot4_split(k, out + i * bs, bs, w, row, 1, nc);
        } else {
            for (int b = 0; b < k / Q4_BLOCK; ++b) {
                const uint8_t *p = row + Q4_ACTIVATION_BYTES * b;
                __builtin_memcpy(words + k + 2 * b, p, 2);
                __builtin_memcpy(words + Q4_BLOCK * b, p + 2, Q4_BLOCK);
            }
            tile512(k, out + i * bs, bs, w, words, 1, nc);
        }
    }
}

static void grouped(int k, float *out, size_t bs, const void *w, const void *x, int nr, int nc)
{
    const uint8_t *tile = w;
    for (int i = 0; i < nc; i += Q4_TILE, tile += (size_t) k * 18)
        dot4_group(k, out + i, bs, tile, x, nr, Q4_TILE);
}

static void number(unsigned long n)
{
    vt_putc(' ');
    vt_dec(n);
}

static void measure(const struct stream_case *job, int wide, int candidate)
{
    const int k = job->columns, rows = job->rows, nr = job->inputs;
    const int stride = rows + 2 * GUARD;
    const uint8_t *x = wide ? job->wide : job->narrow;
    const uint8_t *w = candidate ? job->candidate : job->control;
    if (wide && nr == 1) {
        uintptr_t offset = (uintptr_t) x % Q4_WIDE_ACTIVATION_ALIGN;
        VT_EQ(offset, 0, "wide activation alignment");
        if (offset)
            return;
    }
    q4_gemv_fn *run;
    if (nr == 4)
        run = candidate ? grouped : separate;
    else if (nr == 2)
        run = candidate ? dot4_pair : twice;
    else if (wide)
        run = candidate ? mv4_stream_512 : tile512;
    else
        run = candidate ? dot4_stream : dot4_split;
    uint32_t *out = result;
    unsigned long hpm[11];
    for (int i = -GUARD; i < nr * stride - GUARD; ++i)
        out[i] = MARKER;
    for (int i = 0; i < nr * (k / Q4_BLOCK) * Q4_ACTIVATION_BYTES; i += 32)
        (void) *(const volatile uint8_t *) (x + i);
    drain(x);
    VT_CSR_WRITE(fflags, 8); /* A pre-existing divide-by-zero flag must survive. */
#define ZERO(i) VT_CSR_WRITE(mhpmcounter##i, 0);
    COUNTERS(ZERO)
#undef ZERO
    __asm__ volatile("csrc mcountinhibit, %0" : : "r"(MASK) : "memory");
    run(k, (float *) out, stride, w, x, nr, rows);
    drain(out);
    stop();
#define READ(i) hpm[i] = VT_CSR_READ(mhpmcounter##i);
    COUNTERS(READ)
#undef READ
    VT_EQ(VT_CSR_READ(fflags), job->flags | 8, "sticky flags");
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    VT_TRUE(hpm[9] > 0, "elapsed cycles");
    /* The first control is one complete block of 32 rows. Its eight
     * dots must take two or four beats each. Require the same capacity
     * in every subsequent tile and check both counters. */
    static unsigned per_beat;
    if (!per_beat) {
        VT_TRUE(hpm[3] == 32 || (wide && hpm[3] == 16), "multiply capacity");
        per_beat = hpm[3] == 16 ? 64 : 32;
    }
    VT_EQ(hpm[3], nr * k * rows / per_beat, "multiply beats");
    VT_EQ(hpm[4], hpm[3], "dot beats");
    for (int r = 0; r < nr; ++r) {
        for (int i = -GUARD; i < rows + GUARD; ++i) {
            if (i < 0 || i >= rows)
                VT_EQ(out[r * stride + i], MARKER, "guard");
            else
                VT_EQ(out[r * stride + i], job->expected[r * rows + i], "scaled dot");
        }
    }
    if (nr == 4)
        vt_puts(candidate ? "Q4 grouped" : "Q4 separate");
    else if (nr == 2)
        vt_puts(candidate ? "Q4 pair" : "Q4 twice");
    else
        vt_puts(candidate ? "Q4 stream" : "Q4 tiles");
    number(k);
    number(rows);
    for (int i = 3; i <= 10; ++i)
        number(hpm[i]);
    vt_puts("\r\n");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    const int width = 8 * vt_vlenb();
    vt_puts("vec_dot_stream VLEN=");
    vt_dec(width);
    vt_puts("\r\n");
    if (width != 256 && width != 512) {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    stop();
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(mhpmevent3, 0x22);
    VT_CSR_WRITE(mhpmevent4, 0x23);
    VT_CSR_WRITE(mhpmevent5, 21);
    VT_CSR_WRITE(mhpmevent6, 20);
    VT_CSR_WRITE(mhpmevent7, 0x24);
    VT_CSR_WRITE(mhpmevent8, 0x2a);
    VT_CSR_WRITE(mhpmevent9, 9);
    VT_CSR_WRITE(mhpmevent10, 0x2c);
    vt_puts("Q4 layout K rows mul dot prefetch demand fp port cycles starve\r\n");
    for (const struct stream_case *job = cases; job->columns; ++job) {
        if (job->columns > MAX_COLUMNS ||
            (job->inputs != 1 && job->inputs != 2 && job->inputs != 4)) {
            vt_puts("Invalid fixture\r\n<<FAIL>>\r\n");
            return 1;
        }
        measure(job, width == 512, 0);
        measure(job, width == 512, 1);
    }
    return vt_finish("vec_dot_stream");
}
