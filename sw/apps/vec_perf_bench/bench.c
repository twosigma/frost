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
static uint8_t reference[4096] __attribute__((aligned(64)));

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

static __attribute__((noinline)) uint64_t measure(bench_fn fn, unsigned id)
{
    /* Both sides warm once, then measure completed work including the drain.
     * Keep one compiled boundary so caller register pressure cannot bias a side.
     * No console, reference copying or correctness check is inside the interval. */
    fn();
    drain();
    marker(id);
    uint64_t begin = cycles();
    fn();
    drain();
    uint64_t end = cycles();
    marker(0);
    return end - begin;
}

static void record_pair(const char *kind,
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
    uint64_t sc = measure(scalar, 2 * id);
    memcpy(reference, output, bytes);
    /* Poison the destination so a missing vector write is observable. */
    memset(output, 0xa5, bytes);
    uint64_t vc = measure(vector, 2 * id + 1);
    int correct = 1;
    if (tolerance == 0.0f) {
        correct = memcmp(output, reference, bytes) == 0;
    } else {
        const float *got = output;
        const float *want = (const float *) reference;
        for (size_t i = 0; i < bytes / sizeof(float); i++) {
            float error = __builtin_fabsf(got[i] - want[i]);
            correct &= error <= tolerance * (1.0f + __builtin_fabsf(want[i]));
        }
    }
    failures += !correct;
    vt_puts(kind);
    vt_putc(' ');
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
    vt_puts(correct ? " OK\r\n" : " FAIL\r\n");
}

void bench_pair(
    const char *name, bench_fn scalar, bench_fn vector, void *output, size_t bytes, float tolerance)
{
    record_pair("PAIR", name, scalar, vector, output, bytes, tolerance);
}

void bench_variant(
    const char *name, bench_fn scalar, bench_fn vector, void *output, size_t bytes, float tolerance)
{
    record_pair("VARIANT", name, scalar, vector, output, bytes, tolerance);
}

unsigned bench_failures(void)
{
    return failures;
}
