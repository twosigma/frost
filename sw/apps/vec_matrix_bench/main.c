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

#include "panels.h"
#include "vec_test.h"

enum { GUARD = 16, MAX_WORDS = 32 * 8 };
static _Alignas(64) uint32_t output[MAX_WORDS + 2 * GUARD];

static void warm_l2(const uint8_t *p, size_t n)
{
    /* The vector line client fills L2 without installing scalar L1D lines. */
    while (n) {
        size_t vl;
        __asm__ volatile("vsetvli %0,%1,e8,m8,ta,ma\nvle8.v v0,(%2)"
                         : "=&r"(vl)
                         : "r"(n), "r"(p)
                         : "memory");
        p += vl;
        n -= vl;
    }
}

static void warm_l1(const uint8_t *p, size_t n)
{
    /* Touch one byte per scalar sector after the first pass has filled it. */
    for (int pass = 0; pass < 2; ++pass) {
        for (size_t i = 0; i < n; i += 32)
            (void) *(const volatile uint8_t *) (p + i);
    }
}

/* The vector line client leaves C out of the scalar cache. Check the
 * poison through that same client before the kernel can overwrite it. */
static void poison_vector(uint32_t *c, const uint32_t *expected, size_t words)
{
    for (size_t i = 0; i < words;) {
        size_t vl;
        __asm__ volatile("vsetvli %0,%1,e32,m8,ta,ma\n"
                         "vle32.v v8,(%2)\nvnot.v v8,v8\nvse32.v v8,(%3)"
                         : "=&r"(vl)
                         : "r"(words - i), "r"(expected + i), "r"(c + i)
                         : "memory");
        i += vl;
    }

    size_t errors = 0;
    for (size_t i = 0; i < words;) {
        size_t vl, wrong;
        __asm__ volatile("vsetvli %0,%2,e32,m8,ta,ma\n"
                         "vle32.v v8,(%3)\nvle32.v v16,(%4)\n"
                         "vxor.vv v8,v8,v16\nvmsne.vi v0,v8,-1\nvcpop.m %1,v0"
                         : "=&r"(vl), "=r"(wrong)
                         : "r"(words - i), "r"(expected + i), "r"(c + i)
                         : "memory");
        errors += wrong;
        i += vl;
    }
    VT_EQ(errors, 0, "vector poison");
}

static __attribute__((noinline)) uint64_t measure(const struct panel *job,
                                                  const uint8_t *a,
                                                  bool scalar)
{
    const unsigned words = job->rows * 8;
    const uint8_t *b = a + job->left;
    const uint8_t *end = b + job->right;
    uint32_t *c = output + GUARD;
    for (unsigned i = 0; i < GUARD; ++i)
        output[i] = c[words + i] = 0x5a35caff;
    if (scalar) {
        for (unsigned i = 0; i < words; ++i)
            c[i] = ~job->expected[i];
    } else {
        poison_vector(c, job->expected, words);
    }

    VT_CSR_WRITE(fflags, 0);
    VT_CSR_WRITE(mhpmcounter9, 0);
    __asm__ volatile("fence rw,rw\ncsrc mcountinhibit,%0" : : "r"(1UL << 9) : "memory");
    job->run(a, b, c, job->stride, b, end);
    /* Drain the vector stores before stopping the elapsed cycle counter. */
    __asm__ volatile("vsetivli zero,0,e8,m1,ta,ma\nvle8.v v0,(%0)\nfence rw,rw\n"
                     "csrs mcountinhibit,%1\nnop"
                     :
                     : "r"(c), "r"(1UL << 9)
                     : "memory");
    uint64_t elapsed = VT_CSR_READ(mhpmcounter9);
    VT_EQ(vt_trap_count, 0, "unexpected trap");
    VT_EQ(VT_CSR_READ(fflags), 0, "exact arithmetic");
    VT_EQ(VT_CSR_READ(vstart), 0, "restart");
    for (unsigned i = 0; i < words; ++i)
        VT_EQ(c[i], job->expected[i], "matrix product");
    for (unsigned i = 0; i < GUARD; ++i) {
        VT_EQ(output[i], 0x5a35caff, "before product");
        VT_EQ(c[words + i], 0x5a35caff, "after product");
    }
    return elapsed;
}

/* Use the same call, drain and checks with event 9 disabled. The 8-row
 * byte loop needs four 256-byte banks to take its full back edge.
 * Replicated BF16 needs eight copies of each row and column. */
static void prime(const struct panel *job)
{
    static const _Alignas(4096) uint8_t zero[4096];
    static const uint32_t expected[MAX_WORDS];
    struct panel sample = *job;
    sample.stride = job->right != 8 * job->stride ? 16 : (job->rows == 8 ? 128 : 64);
    sample.left = job->left / job->stride * sample.stride;
    sample.right = job->right / job->stride * sample.stride;
    sample.expected = expected;
    VT_EQ(measure(&sample, zero, false), 0, "disabled timer");
    if (job->scalar_control)
        VT_EQ(measure(&sample, zero, true), 0, "disabled timer");
}

static void report(const struct panel *job, const char *tier, const uint8_t *a, bool scalar)
{
    uint64_t elapsed = measure(job, a, scalar);
    vt_puts(job->name);
    vt_puts(tier);
    vt_dec(elapsed);
    vt_puts(" cycles\r\n");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb(), VEC_VLEN / 8, "VLEN");
    __asm__ volatile("csrs mcountinhibit,%0" : : "r"(1UL << 9) : "memory");
    VT_CSR_WRITE(mhpmevent9, 0);
    for (const struct panel *p = panels; p->run; ++p)
        prime(p);

    VT_CSR_WRITE(mhpmevent9, 9);
    for (const struct panel *p = panels; p->run; ++p) {
        size_t n = p->left + p->right;
        /* Cover speculative line reads beyond the last scalar load.
         * Each panel pair has at least 4 KiB of private padding. */
        warm_l2(p->warm, n + 1024);
        if (p->cold) {
            report(p, " L2 ", p->warm, false);
        }
        warm_l1(p->warm, n);
        report(p, " L1 ", p->warm, false);
        if (p->cold)
            report(p, " DDR ", p->cold, false);
    }
    /* Keep the scalar-output control out of the streaming sequence. */
    for (const struct panel *p = panels; p->run; ++p) {
        if (p->scalar_control) {
            size_t n = p->left + p->right;
            warm_l2(p->warm, n + 1024);
            warm_l1(p->warm, n);
            report(p, " L1-scalar ", p->warm, true);
        }
    }
    return vt_finish("vec_matrix_bench");
}
