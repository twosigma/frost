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

/* Dependent row access patterns, per-hop samples and seven-load bank groups. */
#include "perf_capture.h"

#ifndef DRAM_TIMING_SHIFT
#define DRAM_TIMING_SHIFT 0
#endif
#ifndef DRAM_TIMING_KERNELS
#define DRAM_TIMING_KERNELS 0x3f
#endif
_Static_assert(DRAM_TIMING_SHIFT >= 0 && DRAM_TIMING_SHIFT <= 3, "scale must be 0..3");
#define SIZE(n) ((n) >> DRAM_TIMING_SHIFT)
#define ADDR(n) capture_address(n, DRAM_TIMING_SHIFT)
#define HOPS SIZE(16384u)
#define ROWS SIZE(2048u)
#define ENABLE(bit) (DRAM_TIMING_KERNELS & (1u << (bit)))

static uint32_t permutation[2048];
static uint32_t histogram[512];
static uint16_t deltas[4096];
static uint32_t overflows;
static unsigned failures;
static capture_result_t result;

/* Bit positions describe bytes within the cached physical window. Scaling
 * reduces row counts and relocates bases; bank/column bits never scale. */
static inline uintptr_t row_address(uintptr_t base, unsigned row, unsigned column, unsigned bank)
{
    return base + ((uintptr_t) row << 16) + ((uintptr_t) column << 9) + bank * 64u;
}

__attribute__((noipa)) static uint64_t rows_kernel(unsigned conflict)
{
    uint64_t dependency = 0;
    for (unsigned i = 0; i < HOPS; ++i) {
        unsigned row = conflict ? permutation[i % ROWS] : i / 128;
        unsigned column = conflict ? ((i % ROWS + i / ROWS) & 127) : (i & 127);
        uintptr_t address = row_address(ADDR(conflict ? 0x88000000u : 0xaf000000u), row, column, 0);
        uint64_t value = *(volatile uint64_t *) (address + dependency);
        __asm__ volatile("and %0, %0, zero" : "+r"(value));
        dependency = value;
    }
    return dependency;
}

__attribute__((noipa)) static uint32_t sampled_chase(void)
{
    volatile uint64_t *p = (volatile uint64_t *) ADDR(0x84000000u);
    uint32_t x = CAPTURE_SEED;
    for (unsigned i = 0; i < HOPS; ++i) {
        uint64_t start = rdcycle64();
        uint64_t value = p[x & (SIZE(64u << 20) / 8 - 1)];
        __asm__ volatile("and %0, %0, zero" : "+r"(value));
        x = capture_random(x ^ (uint32_t) value);
        uint64_t elapsed = rdcycle64_after(x) - start;
        ++histogram[elapsed < 511 ? elapsed : 511];
        if (elapsed > UINT16_MAX)
            ++overflows;
        if (i < 4096)
            deltas[i] = elapsed > UINT16_MAX ? UINT16_MAX : elapsed;
    }
    return x;
}

/* Seven destinations use seven 32-byte L1 sets. Every group changes the
 * row in every participating bank. Columns advance on each row-set pass,
 * keeping all lines fresh while exercising row activation in both cases. */
__attribute__((noipa)) static uint64_t banks_kernel(unsigned one_bank)
{
    uint64_t sum = 0;
    for (unsigned group = 0; group < HOPS / 7; ++group) {
        uintptr_t base = ADDR(0x82000000u);
        unsigned row = (group % SIZE(32u)) * 7;
        unsigned col = group / SIZE(32u);
        uintptr_t a[7];
        for (unsigned lane = 0; lane < 7; ++lane)
            a[lane] = row_address(base, row + lane, (col + lane) & 127, one_bank ? 0 : lane);
        uint64_t v0, v1, v2, v3, v4, v5, v6;
        __asm__ volatile(
            "ld %0,0(%7)\nld %1,0(%8)\nld %2,0(%9)\nld %3,0(%10)\n"
            "ld %4,0(%11)\nld %5,0(%12)\nld %6,0(%13)"
            : "=&r"(v0), "=&r"(v1), "=&r"(v2), "=&r"(v3), "=&r"(v4), "=&r"(v5), "=&r"(v6)
            : "r"(a[0]), "r"(a[1]), "r"(a[2]), "r"(a[3]), "r"(a[4]), "r"(a[5]), "r"(a[6])
            : "memory");
        sum += v0 + v1 + v2 + v3 + v4 + v5 + v6;
    }
    return sum;
}

static void run(const char *name, unsigned kind)
{
    capture_prime(kind == 1, DRAM_TIMING_SHIFT);
    capture_prepare(&result);
    capture_begin(&result);
    uint64_t start = rdcycle64();
    pair_window_begin();
    if (kind < 2)
        capture_sink = capture_chase((volatile uint64_t *) ADDR(kind ? 0xa4000000u : 0xa0000000u),
                                     SIZE(64u << 20) / 8,
                                     HOPS);
    else if (kind < 4)
        capture_sink = rows_kernel(kind == 3);
    else if (kind == 4)
        capture_sink = sampled_chase();
    else
        capture_sink = banks_kernel(kind == 6);
    pair_window_end();
    result.cycles = rdcycle64() - start;
    failures += !result.cycles;
    capture_end(&result);
    unsigned count = kind < 5 ? HOPS : (HOPS / 7) * 7;
    capture_print(name, count, count * 8, &result);
}

int main(void)
{
    if (!capture_init())
        return 1;
    uart_printf(
        "DRAM_TIMING shift=%u kernels=%x hops=%u\n", DRAM_TIMING_SHIFT, DRAM_TIMING_KERNELS, HOPS);
    for (unsigned i = 0; i < ROWS; ++i)
        permutation[i] = i;
    uint32_t random = CAPTURE_SEED;
    for (unsigned i = ROWS - 1; i > 0; --i) {
        random = capture_random(random);
        unsigned j = random % (i + 1), tmp = permutation[i];
        permutation[i] = permutation[j];
        permutation[j] = tmp;
    }
    if (ENABLE(0))
        run("chase_dram", 0);
    if (ENABLE(1))
        run("chase_dram_dirty", 1);
    if (ENABLE(2))
        run("row_hits", 2);
    if (ENABLE(3))
        run("row_conflicts", 3);
    if (ENABLE(4)) {
        run("refresh_samples", 4);
        uart_printf("HIST bins=512 overflow=%u values=", overflows);
        for (unsigned i = 0; i < 512; ++i)
            uart_printf("%s%u", i ? "," : "", histogram[i]);
        uart_printf("\nDELTAS count=%u values=", HOPS < 4096 ? HOPS : 4096);
        for (unsigned i = 0; i < HOPS && i < 4096; ++i)
            uart_printf("%s%u", i ? "," : "", deltas[i]);
        uart_printf("\n");
    }
    if (ENABLE(5)) {
        run("seven_banks", 5);
        run("one_bank", 6);
    }
    uart_printf(!failures && !overflows ? "<<PASS>>\n" : "<<FAIL>>\n");
    return failures || overflows;
}
