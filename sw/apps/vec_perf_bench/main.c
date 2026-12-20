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

/**
 * Vector engine probes followed by the paired application suite.
 * See README.md for inputs, scalar baselines, and the measurement contract.
 *
 * Measures and self-checks:
 *  - vadd.vv at e32 vl=4 with LMUL m1, m4, m8
 *  - independent vs dependent vadd.vv at e32 m1 vl=4
 *  - vadd.vv overlapped with an independent vle32.v
 *  - 4-element vwmacc.vv, vwmul.vv, vmacc.vv, vredsum.vs (e32 m1 and e64 m2)
 *  - vmv.x.s when backend is idle and behind an independent multi-group vadd
 *  - 64-element i32 dot product (scalar, vwmacc, vwmul+vredsum, vmacc)
 *  - 256-byte memcpy at m1 (RVV vs scalar) for reference
 */

#include "bench.h"
#include "vec_test.h"

/* kernels.S writes the scalar at offset 0 and the active lanes at offset 8. */
struct probe_result {
    uint64_t scalar;
    union {
        uint32_t lanes[32];
        uint64_t wide[4];
    };
};

typedef uint64_t probe_fn(unsigned iters, struct probe_result *out);
probe_fn bench_vadd_m1_vl4, bench_vadd_m4_vl4, bench_vadd_m8_vl4;
probe_fn bench_vadd_indep, bench_vadd_dep;
probe_fn bench_vwmacc_vl4, bench_vwmul_vl4, bench_vmacc_vl4;
probe_fn bench_vredsum_vl4, bench_vredsum_e64_vl4;
probe_fn bench_vmv_xs_idle, bench_vmv_xs_behind_vec;
uint64_t bench_vadd_vmu_overlap(unsigned iters, const int32_t *src, struct probe_result *out);

int64_t dot_i32_scalar_asm(const int32_t *a, const int32_t *b, size_t n);
int64_t dot_i32_rvv_vwmacc(const int32_t *a, const int32_t *b, size_t n);
int64_t dot_i32_rvv_vwmul(const int32_t *a, const int32_t *b, size_t n);
int32_t dot_i32_rvv_vmacc(const int32_t *a, const int32_t *b, size_t n);

void memcpy_m1_rvv(void *dst, const void *src, size_t n);
void memcpy_scalar_asm(void *dst, const void *src, size_t n);

#define DOT_N 64
#define COPY_N 256

static int32_t dot_a[DOT_N] __attribute__((aligned(64)));
static int32_t dot_b[DOT_N] __attribute__((aligned(64)));
static uint8_t copy_src[COPY_N] __attribute__((aligned(64)));
static uint8_t copy_dst[COPY_N] __attribute__((aligned(64)));
static uint8_t copy_ref[COPY_N] __attribute__((aligned(64)));

static inline uint64_t rdcycle(void)
{
    uint64_t c;
    __asm__ volatile("csrr %0, cycle" : "=r"(c)::"memory");
    return c;
}

static void print_x10(uint64_t num, uint64_t den)
{
    uint64_t tenths = (num * 10 + den / 2) / den;
    vt_dec(tenths / 10);
    vt_putc('.');
    vt_dec(tenths % 10);
}

static void report_op(const char *name, uint64_t cyc_short, uint64_t cyc_long, uint64_t delta_ops)
{
    uint64_t delta = cyc_long - cyc_short;
    vt_puts("BENCH ");
    vt_puts(name);
    vt_puts(": ");
    print_x10(delta, delta_ops);
    vt_puts(" cyc/op (delta=");
    vt_dec(delta);
    vt_puts("/");
    vt_dec(delta_ops);
    vt_puts(" raw=");
    vt_dec(cyc_short);
    vt_puts(")\r\n");
}

static void report_kernel(const char *name, uint64_t cyc, uint64_t units, const char *unit_name)
{
    vt_puts("BENCH ");
    vt_puts(name);
    vt_puts(": ");
    vt_dec(cyc);
    vt_puts(" cyc (");
    print_x10(cyc, units);
    vt_puts(" cyc/");
    vt_puts(unit_name);
    vt_puts(")\r\n");
}

static uint64_t overlap(unsigned iters, struct probe_result *out)
{
    return bench_vadd_vmu_overlap(iters, dot_a, out);
}

static uint64_t probe(const char *name, probe_fn *fn, unsigned iters, uint64_t want)
{
    struct probe_result out;
    memset(&out, 0xff, sizeof out);
    uint64_t elapsed = fn(iters, &out);
    VT_EQ(out.scalar, want, name);
    if (fn == bench_vwmacc_vl4 || fn == bench_vwmul_vl4) {
        for (unsigned i = 0; i < 4; i++)
            VT_EQ(out.wide[i], want, name);
    } else if (fn == overlap) {
        for (unsigned i = 0; i < 8; i++)
            VT_EQ(out.lanes[i], want, name);
        for (unsigned i = 0; i < 4; i++)
            VT_EQ(out.lanes[8 + i], (uint32_t) dot_a[i], "overlapped load");
    } else if (fn == bench_vmv_xs_behind_vec) {
        for (unsigned i = 0; i < 16; i++)
            VT_EQ(out.lanes[i], iters, "add behind scalar transfer");
    } else if (fn != bench_vredsum_vl4 && fn != bench_vredsum_e64_vl4 && fn != bench_vmv_xs_idle) {
        /* Reductions and the idle transfer have only a scalar result. */
        unsigned lanes = fn == bench_vadd_indep ? 32 : 4;
        for (unsigned i = 0; i < lanes; i++)
            VT_EQ(out.lanes[i], want, name);
    }
    return elapsed;
}

static void run_probe(const char *name,
                      probe_fn *fn,
                      unsigned short_iters,
                      unsigned long_iters,
                      uint64_t short_result,
                      uint64_t long_result,
                      unsigned delta_ops)
{
    probe(name, fn, short_iters, short_result);
    uint64_t t1 = probe(name, fn, short_iters, short_result);
    uint64_t t2 = probe(name, fn, long_iters, long_result);
    report_op(name, t1, t2, delta_ops);
}

static void poison_copy(uint8_t *dst)
{
    for (size_t i = 0; i < COPY_N; i++)
        dst[i] = (uint8_t) ~copy_src[i];
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();

    unsigned long vlen = vt_vlenb() * 8;
    vt_puts("vec_perf_bench VLEN=");
    vt_dec(vlen);
    vt_puts("\r\n");

    uint64_t seed = 0x123456789abcdef0ull;
    for (size_t i = 0; i < DOT_N; i++) {
        dot_a[i] = (int32_t) ((int64_t) (vt_rand(&seed) & 0xFFFFu) - 32768);
        dot_b[i] = (int32_t) ((int64_t) (vt_rand(&seed) & 0xFFFFu) - 32768);
    }
    for (size_t i = 0; i < COPY_N; i++) {
        copy_src[i] = (uint8_t) (vt_rand(&seed) & 0xFFu);
        copy_dst[i] = 0;
        copy_ref[i] = 0;
    }

    run_probe("vadd_m1_vl4", bench_vadd_m1_vl4, 1, 3, 16, 48, 32);
    run_probe("vadd_m4_vl4", bench_vadd_m4_vl4, 1, 3, 16, 48, 32);
    run_probe("vadd_m8_vl4", bench_vadd_m8_vl4, 1, 3, 16, 48, 32);
    run_probe("vadd_indep", bench_vadd_indep, 1, 3, 7, 7, 32);
    run_probe("vadd_dep", bench_vadd_dep, 1, 3, 16, 48, 32);
    run_probe("vadd_vmu_overlap", overlap, 2, 10, 5, 5, 8);
    run_probe("vwmacc_vl4", bench_vwmacc_vl4, 1, 3, 8 * 15, 24 * 15, 16);
    run_probe("vwmul_vl4", bench_vwmul_vl4, 1, 3, 21, 21, 16);
    run_probe("vmacc_vl4", bench_vmacc_vl4, 1, 3, 8 * 15, 24 * 15, 16);
    run_probe("vredsum_vl4", bench_vredsum_vl4, 1, 3, 8 * 8, 24 * 8, 16);
    run_probe("vredsum_e64_vl4", bench_vredsum_e64_vl4, 1, 3, 8 * 8, 24 * 8, 16);
    run_probe("vmv_xs_idle", bench_vmv_xs_idle, 1, 3, 8 * 5, 24 * 5, 16);
    run_probe("vmv_xs_behind_vec", bench_vmv_xs_behind_vec, 2, 10, 2 * 7, 10 * 7, 8);

    /* Sum of 64 signed products from the alternating low 16 bits of the
     * seeded sequence above, computed off target with unbounded integers. */
    const int64_t ref_dot = 8031192467LL;
    for (int w = 0; w < 8; w++)
        (void) dot_i32_scalar_asm(dot_a, dot_b, DOT_N);
    uint64_t c0 = rdcycle();
    int64_t got_sc = dot_i32_scalar_asm(dot_a, dot_b, DOT_N);
    uint64_t c1 = rdcycle();
    VT_EQ(got_sc, ref_dot, "dot_i32_scalar");
    report_kernel("dot_i32_scalar", c1 - c0, DOT_N, "elem");

    /* Start warm-ups in e64/m2 after the m4 probe. The kernel sets VLMAX
     * itself, and vec_dot_int tests other entry lengths separately. */
    __asm__ volatile("vsetvli t0, zero, e64, m2, ta, ma" ::: "t0", "memory");
    for (int w = 0; w < 8; w++)
        (void) dot_i32_rvv_vwmacc(dot_a, dot_b, DOT_N);
    c0 = rdcycle();
    int64_t got_vwmacc = dot_i32_rvv_vwmacc(dot_a, dot_b, DOT_N);
    c1 = rdcycle();
    VT_EQ(got_vwmacc, ref_dot, "dot_i32_rvv_vwmacc");
    report_kernel("dot_i32_vwmacc", c1 - c0, DOT_N, "elem");

    for (int w = 0; w < 8; w++)
        (void) dot_i32_rvv_vwmul(dot_a, dot_b, DOT_N);
    c0 = rdcycle();
    int64_t got_vwmul = dot_i32_rvv_vwmul(dot_a, dot_b, DOT_N);
    c1 = rdcycle();
    VT_EQ(got_vwmul, ref_dot, "dot_i32_rvv_vwmul");
    report_kernel("dot_i32_vwmul", c1 - c0, DOT_N, "elem");

    for (int w = 0; w < 8; w++)
        (void) dot_i32_rvv_vmacc(dot_a, dot_b, DOT_N);
    c0 = rdcycle();
    int32_t got_vmacc = dot_i32_rvv_vmacc(dot_a, dot_b, DOT_N);
    c1 = rdcycle();
    VT_EQ((uint32_t) got_vmacc, (uint32_t) ref_dot, "dot_i32_rvv_vmacc");
    report_kernel("dot_i32_vmacc", c1 - c0, DOT_N, "elem");

    /* Reference memcpy at m1 (256 bytes, warmed in L1D and branch predictor). */
    for (int w = 0; w < 8; w++)
        memcpy_scalar_asm(copy_ref, copy_src, COPY_N);
    poison_copy(copy_ref);
    c0 = rdcycle();
    memcpy_scalar_asm(copy_ref, copy_src, COPY_N);
    c1 = rdcycle();
    VT_EQ(memcmp(copy_ref, copy_src, COPY_N), 0, "memcpy_scalar");
    report_kernel("memcpy_scalar", c1 - c0, COPY_N / 16, "16B");

    for (int w = 0; w < 8; w++)
        memcpy_m1_rvv(copy_dst, copy_src, COPY_N);
    poison_copy(copy_dst);
    c0 = rdcycle();
    memcpy_m1_rvv(copy_dst, copy_src, COPY_N);
    c1 = rdcycle();
    VT_EQ(memcmp(copy_dst, copy_src, COPY_N), 0, "memcpy_m1_rvv source");
    VT_EQ(memcmp(copy_dst, copy_ref, COPY_N), 0, "memcpy_m1_rvv");
    report_kernel("memcpy_m1_rvv", c1 - c0, COPY_N / 16, "16B");

    VT_EQ(bench_workloads(), 0, "paired workload results");
    VT_EQ(bench_crypto(), 0, "crypto known answers");
    VT_EQ(bench_failures(), 0, "paired results");
    VT_EQ(vt_trap_count, 0, "no traps in performance suite");
    return vt_finish("vec_perf_bench");
}
