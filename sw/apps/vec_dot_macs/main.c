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

/* Useful signed byte products per elapsed cycle for a 32-row weight matrix.
 * The build computes scalar answers before packing the matrices for DDR.
 * Every timed call has to write every expected FP32 word. */

#include "kernels.h"
#include "vec_test.h"

#define GUARD 16
#define MARKER 0x7fc00001u
static uint32_t results[GUARD + MAX_INPUTS * ROWS + GUARD]
    __attribute__((section(".ddr_bss"), aligned(64)));
static uint32_t *volatile const output = results + GUARD;

static void direct(row_dot_fn *dot, int size, int n, float *s, const void *w, const void *x)
{
    for (unsigned i = 0; i < ROWS; i++) {
        const uint8_t *row = (const uint8_t *) w + i * (n / Q4_BLOCK) * size;
        dot(n, s + i, 0, row, 0, x, 0, 1);
    }
}

void direct4(int n, float *s, size_t bs, const void *w, const void *x, int nr, int nc)
{
    (void) bs;
    (void) nr;
    (void) nc;
    direct(ggml_vec_dot_q4_0_q8_0, 18, n, s, w, x);
}

void direct8(int n, float *s, size_t bs, const void *w, const void *x, int nr, int nc)
{
    (void) bs;
    (void) nr;
    (void) nc;
    direct(ggml_vec_dot_q8_0_q8_0, 34, n, s, w, x);
}

/* A scalar read allocates in L1D. A vector read uses the coherent L2
 * client, even when a scalar copy of the line is present in L1D. */
static void warm_l1(const uint8_t *p, size_t bytes)
{
    for (size_t i = 0; i < bytes; i += 32)
        (void) *(const volatile uint8_t *) (p + i);
}

static void warm_l2(const uint8_t *p, size_t bytes)
{
    while (bytes) {
        size_t vl;
        __asm__ volatile("vsetvli %0, %1, e8, m8, ta, ma\n\t"
                         "vle8.v v8, (%2)"
                         : "=&r"(vl)
                         : "r"(bytes), "r"(p)
                         : "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15", "memory");
        p += vl;
        bytes -= vl;
    }
}

static inline void drain(const void *p)
{
    __asm__ volatile("vsetivli zero, 0, e8, m1, ta, ma\n\t"
                     "vle8.v v0, (%0)\n\tfence rw, rw\n\tnop\n\tnop\n\tnop\n\tnop"
                     :
                     : "r"(p)
                     : "v0", "memory");
}

#define INHIBIT 0x7f8ul
#define COUNTERS(OP) OP(3) OP(4) OP(5) OP(6) OP(7) OP(8) OP(9) OP(10)

static inline void stop(void)
{
    __asm__ volatile("csrs mcountinhibit, %0\n\tnop" : : "r"(INHIBIT) : "memory");
}

static void setup(void)
{
    stop();
    VT_CSR_WRITE(mhpmevent3, 0x22);  /* Multiply beats, including dot */
    VT_CSR_WRITE(mhpmevent4, 0x23);  /* Dot beats */
    VT_CSR_WRITE(mhpmevent5, 21);    /* Prefetch reads from DDR */
    VT_CSR_WRITE(mhpmevent6, 20);    /* Demand reads from DDR */
    VT_CSR_WRITE(mhpmevent7, 0x24);  /* FP beats */
    VT_CSR_WRITE(mhpmevent8, 0x2a);  /* Port and issue conflicts */
    VT_CSR_WRITE(mhpmevent9, 9);     /* Cycles */
    VT_CSR_WRITE(mhpmevent10, 0x2c); /* VMU starvation */
}

static void measure(const struct fixture *job, const uint8_t *w, const char *tier)
{
    uint32_t *out = output;
    const int n = job->columns;
    const int inputs = job->inputs;
    const uint8_t *x = job->activation;
    q4_gemv_fn *run = job->run;
    const unsigned macs = ROWS * n * inputs;
    unsigned long hpm[11];

    for (int i = -GUARD; i < inputs * ROWS + GUARD; i++)
        out[i] = MARKER;
    warm_l1(x, inputs * (n / Q4_BLOCK) * Q4_ACTIVATION_BYTES);
    drain(x);
#define ZERO(i) VT_CSR_WRITE(mhpmcounter##i, 0);
    COUNTERS(ZERO)
#undef ZERO
    __asm__ volatile("csrc mcountinhibit, %0" : : "r"(INHIBIT) : "memory");
    run(n, (float *) out, ROWS, w, x, inputs, ROWS);
    drain(x);
    stop();
#define READ(i) hpm[i] = VT_CSR_READ(mhpmcounter##i);
    COUNTERS(READ)
#undef READ

    for (int i = 0; i < inputs * ROWS; i++)
        VT_EQ(out[i], job->expected[i], "FP32 result");
    for (int i = 0; i < GUARD; i++) {
        VT_EQ(out[-1 - i], MARKER, "before output");
        VT_EQ(out[inputs * ROWS + i], MARKER, "after output");
    }
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    VT_TRUE(hpm[9] > 0, "elapsed cycles");
    const int packed = run != direct4 && run != direct8 && run != ggml_gemv_q4_0_16x1_q8_0 &&
                       run != ggml_gemv_q8_0_16x1_q8_0;
    /* direct4 and the two repacked kernels widen only 16 bytes.
     * direct8 widens 32. Packed dots fill the destination group.
     * Infer the width once, on a call that can use all eight lanes. */
    static unsigned lanes;
    const unsigned per_lane = packed ? 8 : 4;
    const int full = packed || run == direct8;
    if (!lanes && full)
        lanes = vt_vlenb() == 64 && hpm[3] == macs / (8 * per_lane) ? 8 : 4;
    const unsigned active = full ? lanes * per_lane : 16;
    VT_EQ(hpm[3], macs / active, "product beats for active length");
    VT_EQ(hpm[4], packed ? hpm[3] : 0, "packed dot beats");

    vt_puts("MAC ");
    vt_puts(job->name);
    vt_puts(" Q");
    vt_dec(job->bits);
    vt_putc(' ');
    vt_dec(n);
    vt_putc(' ');
    vt_dec(inputs);
    vt_putc(' ');
    vt_puts(tier);
    vt_putc(' ');
    vt_dec(macs);
    for (unsigned i = 3; i <= 10; i++) {
        vt_putc(' ');
        vt_dec(hpm[i]);
    }
    vt_putc(' ');
    vt_dec((1000ul * macs + hpm[9] / 2) / hpm[9]);
    vt_puts("\r\n");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    const int vlen = vt_vlenb() * 8;
    vt_puts("vec_dot_macs VLEN=");
    vt_dec(vlen);
    vt_puts(" rows=32\r\n");
    if (vlen != 256 && vlen != 512) {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    setup();
    vt_puts("MAC kernel format K inputs weights useful mul dot prefetch demand fp port cycles "
            "starve milliMAC/cyc\r\n");
    for (unsigned i = 0; i < case_count; i++) {
        const struct fixture *job = cases + i;
        if (job->vlen && job->vlen != vlen)
            continue;
        const size_t bytes = ROWS * (job->columns / Q4_BLOCK) * (4 * job->bits + 2);
        /* Separate identical copies keep scalar scale reads in the first
         * call from warming the L1D for the L2 measurement. */
        measure(job, job->cold, "DDR");
        warm_l2(job->hot, bytes);
        measure(job, job->hot, "L2");
        warm_l1(job->hot, bytes);
        measure(job, job->hot, "L1");
    }
    return vt_finish("vec_dot_macs");
}
