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
 * All inputs are already packed. Each weight copy starts cold. */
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

static void number(unsigned long n)
{
    vt_putc(' ');
    vt_dec(n);
}

static void measure(const struct stream_case *job, int wide, int stream)
{
    const int k = job->columns, rows = job->rows;
    const uint8_t *x = wide ? job->words : job->blocks;
    const uint8_t *w = stream ? job->stream : job->tiles;
    q4_gemv_fn *run =
        wide ? (stream ? mv4_stream_512 : tile512) : (stream ? dot4_stream : dot4_split);
    uint32_t *out = result;
    unsigned long hpm[11];
    for (int i = -GUARD; i < rows + GUARD; ++i)
        out[i] = MARKER;
    for (int i = 0; i < k / Q4_BLOCK * Q4_ACTIVATION_BYTES; i += 32)
        (void) *(const volatile uint8_t *) (x + i);
    drain(x);
    VT_CSR_WRITE(fflags, 8); /* A pre-existing divide-by-zero flag must survive. */
#define ZERO(i) VT_CSR_WRITE(mhpmcounter##i, 0);
    COUNTERS(ZERO)
#undef ZERO
    __asm__ volatile("csrc mcountinhibit, %0" : : "r"(MASK) : "memory");
    run(k, (float *) out, rows, w, x, 1, rows);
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
    VT_EQ(hpm[3], k * rows / per_beat, "multiply beats");
    VT_EQ(hpm[4], hpm[3], "dot beats");
    for (int i = -GUARD; i < rows + GUARD; ++i) {
        if (i < 0 || i >= rows)
            VT_EQ(out[i], MARKER, "guard");
        else
            VT_EQ(out[i], job->expected[i], "scaled dot");
    }
    vt_puts(stream ? "Q4 stream" : "Q4 tiles");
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
        measure(job, width == 512, 0);
        measure(job, width == 512, 1);
    }
    return vt_finish("vec_dot_stream");
}
