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

#ifndef VEC_UTIL_BAREMETAL_H
#define VEC_UTIL_BAREMETAL_H

#include "matrix_common.h"
#include "vec_test.h"

#define PRINT uart_printf
#ifdef MATRIX_SMODE
#if MATRIX_SMODE == 0
#define ENV "B1-bare"
#elif MATRIX_SMODE == 12
#define ENV "B1-4k"
#else
#define ENV "B1-2m"
#endif
#define FILTER (1UL << 62) // MINH excludes M-mode entry and trap handling.

extern unsigned long run_supervisor(unsigned, void *, void *, uint64_t, uint64_t, uint64_t, kernel);

static void map_supervisor(void)
{
    // The linker places the entry at 0x80000000. The two 2 MiB regions
    // contain the kernel text, ECALL and data, including the streaming row.
    uintptr_t satp = 0;
#if MATRIX_SMODE != 0
    static _Alignas(4096) uint64_t root[512], mid[512];
    root[2] = ((uintptr_t) mid >> 2) | 1;
    for (unsigned i = 0; i < 2; ++i) {
        uintptr_t base = 0x80000000UL + (i << 21);
#if MATRIX_SMODE == 12
        static _Alignas(4096) uint64_t leaf[2][512];
        mid[i] = ((uintptr_t) leaf[i] >> 2) | 1;
        for (unsigned j = 0; j < 512; ++j)
            leaf[i][j] = ((base + (j << 12)) >> 2) | 0xcf;
#else
        mid[i] = (base >> 2) | 0xcf; // V R W X A D
#endif
    }
    satp = (8UL << 60) | ((uintptr_t) root >> 12);
#endif
    __asm__ volatile("fence rw, rw\n\tcsrw satp, %0\n\tsfence.vma" ::"r"(satp) : "memory");
}
#else
#define ENV "B0"
#define FILTER 0UL
#endif
#define INHIBIT 0x7f8UL
#define COUNTERS(OP) OP(3) OP(4) OP(5) OP(6) OP(7) OP(8) OP(9) OP(10)

static void stop(void)
{
    __asm__ volatile("csrs mcountinhibit, %0\n\tnop" ::"r"(INHIBIT) : "memory");
}

static void start(void)
{
    __asm__ volatile("csrc mcountinhibit, %0" ::"r"(INHIBIT) : "memory");
}

static int
measure(const unsigned *events, struct sample *out, const struct job *job, unsigned trips)
{
    stop();
#define SETUP(k)                                                                                   \
    VT_CSR_WRITE(mhpmevent##k, events[k] | FILTER);                                                \
    VT_CSR_WRITE(mhpmcounter##k, 0);
    COUNTERS(SETUP)
#undef SETUP
    start();
#ifdef MATRIX_SMODE
    unsigned long cause =
        run_supervisor(trips, data, result, job->x, job->y, job->mask, job->test->run);
#else
    invoke(job, trips);
#endif
    stop();
#ifdef MATRIX_SMODE
    if (cause != 9) {
        PRINT("Unexpected supervisor trap %lu at %lx\n", cause, VT_CSR_READ(mepc));
        return 0;
    }
#endif
#define READ(k) out->value[k] = VT_CSR_READ(mhpmcounter##k);
    COUNTERS(READ)
#undef READ
    return 1;
}

// Run on the production counter bank before timing the kernels. A full
// vector drain orders the mask writes and the zero-body case.
static void check_selectors(void)
{
    stop();
    for (unsigned code = ACTIVE; code <= CONFIG; ++code) {
#define CHECK(k)                                                                                   \
    VT_CSR_WRITE(mhpmevent##k, code);                                                              \
    VT_EQ(VT_CSR_READ(mhpmevent##k), code, "vector selector");
        COUNTERS(CHECK)
#undef CHECK
    }
    VT_CSR_WRITE(mhpmevent3, (1UL << 55) | GRP);
    VT_EQ(VT_CSR_READ(mhpmevent3), 0, "reject high selector");
    VT_CSR_WRITE(mhpmevent3, CONFIG);
    VT_CSR_WRITE(mhpmevent4, CONFIG | (1UL << 62));
    VT_CSR_WRITE(mhpmevent5, GRP);
    VT_CSR_WRITE(mhpmevent6, MUL);
    VT_CSR_WRITE(mhpmevent7, DOT);
    VT_CSR_WRITE(mhpmevent8, FP);
    VT_CSR_WRITE(mhpmevent9, CRYPTO);
#define ZERO(k) VT_CSR_WRITE(mhpmcounter##k, 0);
    COUNTERS(ZERO)
#undef ZERO
    start();
    __asm__ volatile("vsetvli t0, zero, e32, m1, tu, mu\n\t"
                     "vmv.v.i v0, 0\n\t"
                     "vadd.vv v4, v8, v16, v0.t\n\t"
                     "vmul.vv v4, v8, v16, v0.t\n\t"
                     ".insn r 0x57, 2, 0x58, x4, x16, x8\n\t"
                     "vfadd.vv v4, v8, v16, v0.t\n\t"
                     "vsetivli zero, 0, e8, m1, ta, ma\n\t"
                     "vle8.v v0, (%0)\n\tfence rw, rw\n\t"
                     "csrw vstart, zero\n\tnop\n\tnop\n\tnop\n\tnop" ::"r"(data)
                     : "t0", "memory");
    stop();
    VT_EQ(VT_CSR_READ(mhpmcounter3), 3, "two configs and vstart");
    VT_EQ(VT_CSR_READ(mhpmcounter4), 0, "MINH");
    VT_EQ(VT_CSR_READ(mhpmcounter5), 1, "only mask seed");
    VT_EQ(VT_CSR_READ(mhpmcounter6), 0, "masked product");
    VT_EQ(VT_CSR_READ(mhpmcounter7), 0, "masked dot");
    VT_EQ(VT_CSR_READ(mhpmcounter8), 0, "masked FP");
    VT_EQ(VT_CSR_READ(mhpmcounter9), 0, "no crypto");
}

static int init(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned long bytes = vt_vlenb();
    if (bytes != 32 && bytes != 64)
        return 0;
    register_words = bytes / sizeof(uint64_t);
    check_selectors();
#ifdef MATRIX_SMODE
    map_supervisor();
#ifdef MATRIX_SIM
    only = "vle32_m8_warm";
#endif
#endif
    return 1;
}

#endif
