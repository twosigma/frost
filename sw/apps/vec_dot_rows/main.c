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

/* Each 64-bit multiply lane processes two e32 elements per beat.
 * Use an ordinary multiply to determine the dot capacity independently
 * of the kernels under test. At VLEN 512 either lane count is supported. */
static unsigned dot_slots(int vlen)
{
    VT_CSR_WRITE(mhpmcounter3, 0);
    __asm__ volatile("csrc mcountinhibit, %0\n\t"
                     "vsetivli zero, 16, e32, m2, ta, ma\n\t"
                     "vmv.v.i v8, 1\n\t"
                     "vmul.vv v10, v8, v8"
                     :
                     : "r"(INHIBIT)
                     : "v8", "v9", "v10", "v11", "memory");
    drain(output);
    stop();
    unsigned long beats = VT_CSR_READ(mhpmcounter3);
    VT_TRUE(beats == 2 || (vlen == 512 && beats == 1), "multiply width");
    return beats == 1 ? 16 : 8;
}

static void measure(const struct row_case *job, const uint8_t *w, const char *tier, unsigned slots)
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
    /* A short prefix fits in one beat. The tall panels have 32
     * destinations per dot. Each destination consumes four bytes. */
    int wide = job->fn == wide4 || job->fn == wide8;
    unsigned beats = wide ? k : k / 4;
    if (!wide && r == ROWS)
        beats *= ROWS / slots;
    if (job->fn == fold4 || job->fn == fold8) {
        /* Each eight-block group fills whole beats. Round the tail
         * separately for the two Q4 dots or the single Q8 dot. */
        unsigned dots = job->fn == fold4 ? 2 : 1;
        unsigned blocks_per_beat = slots * dots / 8;
        unsigned blocks = k / 32;
        beats = r * dots * ((blocks + blocks_per_beat - 1) / blocks_per_beat);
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
    const unsigned slots = dot_slots(vlen);
    vt_puts("ROW fn bits K rows tier mul dot prefetch demand fp port cycles starve\r\n");
    for (unsigned i = 0; i < count; ++i) {
        const struct row_case *job = jobs + i;
        if (job->vlen && job->vlen != vlen)
            continue;
        size_t bytes = job->rows * (job->k / 32) * (4 * job->bits + 2);
        measure(job, job->cold, "DDR", slots);
        warm_l2(job->hot, bytes);
        measure(job, job->hot, "L2", slots);
        warm_l1(job->hot, bytes);
        measure(job, job->hot, "L1", slots);
    }
    return vt_finish("vec_dot_rows");
}
