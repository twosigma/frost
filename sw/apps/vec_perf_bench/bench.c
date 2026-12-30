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
#define VT_TRAP_EXTERN


#include "bench.h"
#include "vec_test.h"

static unsigned pair_id;
static unsigned failures;
static union {
    uint8_t bytes[4096];
    float f32[1024];
} reference __attribute__((aligned(64)));

struct comparison {
    void *output;
    size_t bytes;
    float tolerance;
    int correct;
};

static inline uint64_t cycles(void)
{
    uint64_t value;
    __asm__ volatile("csrr %0, cycle" : "=r"(value)::"memory");
    return value;
}

static inline void marker(unsigned value)
{
    __asm__ volatile("csrw sscratch, %0" ::"r"((unsigned long) value) : "memory");
}

static inline void drain(void)
{
    __asm__ volatile("fence rw,rw" ::: "memory");
}

/* A missing byte cannot match its complement. For tolerant comparisons a
 * missing float must fail even when the expected value is close to zero. */
static void poison(const struct comparison *row)
{
    uint8_t *dest = row->output;
    if (row->tolerance)
        memset(dest, 0xff, row->bytes);
    else
        for (size_t i = 0; i < row->bytes; i++)
            dest[i] = (uint8_t) ~reference.bytes[i];
}

static int matches(const struct comparison *row, unsigned vector)
{
    if (!vector || row->tolerance == 0.0f)
        return memcmp(row->output, reference.bytes, row->bytes) == 0;
    const float *got = row->output;
    for (size_t i = 0; i < row->bytes / sizeof(float); i++) {
        float want = reference.f32[i];
        float error = __builtin_fabsf(got[i] - want);
        if (!(error <= row->tolerance * (1.0f + __builtin_fabsf(want))))
            return 0;
    }
    return 1;
}

static __attribute__((noinline)) uint64_t measure(bench_fn fn, unsigned id, struct comparison *row)
{
    /* Run iteration 0 untimed at the shared indirect call site to warm caches
     * and target prediction and gauge kernel length. Scale additional
     * untimed warmups for short kernels so 128-bit branch history comes from
     * the kernel itself, then take the minimum of timed repetitions. */
    uint64_t best = ~0ULL;
    unsigned warmups = 2U;
    unsigned total = 3U;

    for (unsigned i = 0; i < total; i++) {
        /* Keep the warm-up calls back to back. Only the timed calls need
         * a fresh destination, prepared identically on both sides. */
        if (i >= warmups)
            poison(row);
        uint32_t cold = (uint32_t) (i - warmups) >> 31;
        unsigned active = (cold - 1U) & id;
        drain();
        marker(active);
        uint64_t begin = cycles();
        fn();
        drain();
        uint64_t end = cycles();
        marker(0);
        uint64_t elapsed = end - begin;
        if (i == 0) {
            /* Freeze the first scalar warm-up for all timed comparisons. */
            if (!(id & 1))
                memcpy(reference.bytes, row->output, row->bytes);
            warmups = elapsed < 128U    ? 24U
                      : elapsed < 256U  ? 12U
                      : elapsed < 512U  ? 6U
                      : elapsed < 1024U ? 3U
                      : elapsed < 2048U ? 2U
                                        : 1U;
            unsigned samples = elapsed < 1024U ? 2U : 1U;
            total = warmups + samples;
        } else if (i >= warmups) {
            /* A later good sample must never hide an earlier failure. */
            if (!matches(row, id & 1) || end <= begin)
                row->correct = 0;
            else if (elapsed < best)
                best = elapsed;
        }
    }
    return best;
}

static inline __attribute__((always_inline)) void report(const char *kind,
                                                         const char *name,
                                                         unsigned id,
                                                         const struct comparison *row,
                                                         uint64_t sc,
                                                         uint64_t vc)
{
    failures += !row->correct;
    vt_puts(kind);
    vt_puts(name);
    vt_puts(" vlen=");
    vt_dec(vt_vlenb() * 8);
    vt_puts(" scalar=");
    vt_dec(sc);
    vt_puts(" vector=");
    vt_dec(vc);
    vt_puts(" ratio=");
    uint64_t milli = (vc * 1000 + sc / 2) / sc;
    vt_dec(milli / 1000);
    vt_putc('.');
    vt_putc((char) ('0' + milli / 100 % 10));
    vt_putc((char) ('0' + milli / 10 % 10));
    vt_putc((char) ('0' + milli % 10));
    vt_puts(" id=");
    vt_dec(id);
    vt_puts(row->correct ? " OK\r\n" : " FAIL\r\n");
}

static void compare(const char *kind,
                    const char *name,
                    bench_fn scalar,
                    bench_fn vector,
                    void *output,
                    size_t bytes,
                    float tolerance)
{
    unsigned id = ++pair_id;
    if (!bytes || bytes > sizeof reference) {
        failures++;
        return;
    }
    struct comparison row;
    row.output = output;
    row.bytes = bytes;
    row.tolerance = tolerance;
    row.correct = 1;
    memset(output, 0xa5, bytes);
    uint64_t sc = measure(scalar, 2 * id, &row);
    poison(&row);
    uint64_t vc = measure(vector, 2 * id + 1, &row);
    report(kind, name, id, &row, sc, vc);
}

unsigned bench_failures(void)
{
    return failures;
}

void bench_pair(
    const char *name, bench_fn scalar, bench_fn vector, void *output, size_t bytes, float tolerance)
{
    compare("PAIR ", name, scalar, vector, output, bytes, tolerance);
}

void bench_variant(
    const char *name, bench_fn scalar, bench_fn vector, void *output, size_t bytes, float tolerance)
{
    compare("VARIANT ", name, scalar, vector, output, bytes, tolerance);
}

#ifdef VPERF_STABLE_LAYOUT
struct copy_cycles {
    uint64_t scalar;
    uint64_t vector;
};

/* Keep the loop state out of the caller's comparison record. A larger
 * caller frame can evict input words from L0 during sample preparation. */
static __attribute__((noinline, section(".vcopy.compare"))) struct copy_cycles measure_placements(
    unsigned id, const bench_fn *scalar, const bench_fn *vector, struct comparison *row)
{
    /* Comparing sums tests the means without rounding away small differences.
     * Each placement gets its own warm-ups, reference, poison and checks. */
    uint64_t sc = 0;
    uint64_t vc = 0;
    for (unsigned i = 0; i < COPY_PLACEMENTS; i++) {
        if (((uintptr_t) scalar[i] & 63) != (64 / COPY_PLACEMENTS) * i ||
            ((uintptr_t) vector[i] & 63) != (64 / COPY_PLACEMENTS) * i)
            row->correct = 0;
        memset(row->output, 0xa5, row->bytes);
        sc += measure(scalar[i], 2 * id, row);
        poison(row);
        vc += measure(vector[i], 2 * id + 1, row);
    }
    return (struct copy_cycles){sc, vc};
}

__attribute__((section(".vcopy.compare"))) void bench_copy_pair(const char *name,
                                                                const bench_fn *scalar,
                                                                const bench_fn *vector,
                                                                void *output,
                                                                size_t bytes,
                                                                float tolerance)
{
    unsigned id = ++pair_id;
    if (bytes != 256 || tolerance != 0) {
        failures++;
        return;
    }
    struct comparison row = {.output = output, .bytes = 256, .correct = 1};
    struct copy_cycles sum = measure_placements(id, scalar, vector, &row);
    report("PAIR ", name, id, &row, sum.scalar, sum.vector);
}
#endif
