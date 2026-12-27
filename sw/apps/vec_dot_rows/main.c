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

/* Compare the useful work of one quantized row group. The run prints
 * <<PASS>> only after checking every FP32 result and guard word. */

#include "rows.h"
#include "vec_test.h"

#define GUARD 16
#define MARKER 0x7fc00001u
static uint32_t results[GUARD + ROWS + GUARD] __attribute__((section(".ddr_bss"), aligned(64)));
static uint32_t *volatile const output = results + GUARD;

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

static void measure(const struct row_case *job, const uint8_t *w, const char *tier)
{
    uint32_t *out = output;
    int k = job->k, r = job->rows;
    const uint8_t *x = job->x;
    unsigned long hpm[11];
    for (int i = -GUARD; i < ROWS + GUARD; ++i)
        out[i] = MARKER;
    warm_l1(x, k / 32 * 34);
    drain(x);
#define ZERO(i) VT_CSR_WRITE(mhpmcounter##i, 0);
    COUNTERS(ZERO)
#undef ZERO
    __asm__ volatile("csrc mcountinhibit, %0" : : "r"(INHIBIT) : "memory");
    job->fn(k, (float *) out, r, w, x, 1, r);
    drain(x);
    stop();
#define READ(i) hpm[i] = VT_CSR_READ(mhpmcounter##i);
    COUNTERS(READ)
#undef READ

    vt_puts("ROW ");
    vt_puts(job->name);
    vt_putc(' ');
    vt_dec(job->bits);
    vt_putc(' ');
    vt_dec(k);
    vt_putc(' ');
    vt_dec(r);
    vt_putc(' ');
    vt_puts(tier);
    for (int i = 3; i <= 10; i++) {
        vt_putc(' ');
        vt_dec(hpm[i]);
    }
    vt_puts("\r\n");
    for (int i = -GUARD; i < ROWS + GUARD; ++i) {
        if (i < 0 || i >= r)
            VT_EQ(out[i], MARKER, "guard");
        else
            VT_EQ(out[i], job->ref[i], "scaled dot");
    }
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    VT_TRUE(hpm[9] > 0, "elapsed cycles");
    /* Each rows4/rows8 dot or widening multiply fits in one product beat.
     * A 32-row panel takes four beats per dot on four multiply lanes. */
    int wide = job->fn == wide4 || job->fn == wide8;
    unsigned beats = wide || r == ROWS ? k : k / 4;
    if (job->fn == fold4 || job->fn == fold8) {
        /* One beat per block and row. Each of the two Q4 dots needs
         * a final half-filled beat when the block count is odd. */
        unsigned blocks = k / 32;
        beats = r * (blocks + (job->fn == fold4 && blocks % 2));
    }
    VT_EQ(hpm[3], beats, "multiply beats");
    VT_EQ(hpm[4], wide ? 0 : beats, "dot beats");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    int vlen = vt_vlenb() * 8;
    vt_puts("vec_dot_rows VLEN=");
    vt_dec(vlen);
    vt_puts("\r\n");
    if (vlen != 256 && vlen != 512) {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    setup();
    vt_puts("ROW fn bits K rows tier mul dot prefetch demand fp port cycles starve\r\n");
    for (unsigned i = 0; i < count; ++i) {
        const struct row_case *job = jobs + i;
        if (job->vlen && job->vlen != vlen)
            continue;
        size_t bytes = job->rows * (job->k / 32) * (4 * job->bits + 2);
        measure(job, job->cold, "DDR");
        warm_l2(job->hot, bytes);
        measure(job, job->hot, "L2");
        warm_l1(job->hot, bytes);
        measure(job, job->hot, "L1");
    }
    return vt_finish("vec_dot_rows");
}
