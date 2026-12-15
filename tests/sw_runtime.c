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

/* Run on Spike using the same HTIF entry and exit as test_libc_memcpy.py. */
#include "memory.h"
#include "perf_capture.h"

/* Supply a synthetic counter bank to the actual capture code. */
static unsigned bank;
#undef csr_read_imm
#define csr_read_imm(n) bank
#undef csr_write_imm
#define csr_write_imm(n, v) ((void) 0)
#include "../sw/lib/src/perf_capture.c"

static unsigned failures;
void uart_printf(const char *fmt, ...)
{
    if (fmt[0] == '<')
        failures++;
}

#define CHECK(condition)                                                                           \
    do {                                                                                           \
        if (!(condition))                                                                          \
            return __LINE__;                                                                       \
    } while (0)

int main(void)
{
    /* Two adjacent 2 GiB blocks must coalesce without wrapping, in either order. */
    for (unsigned reverse = 0; reverse < 2; ++reverse) {
        size_t n = 0x80000000ul - 16;
        void *a = malloc(n);
        void *b = malloc(n);
        CHECK(a && b && a != b && !malloc(1));
        free(reverse ? b : a);
        free(reverse ? a : b);
    }
    CHECK(malloc(0xc0000000ul));

    tomasulo_profile_snapshot_t start = {0}, end = {0};
    uint64_t *hi = (uint64_t *) UINT64_C(0x210000000);
    tomasulo_profile_bind_cache_counters(&start, hi);
    tomasulo_profile_bind_cache_counters(&end, hi + 64);
    hi[0] = 7;
    hi[64] = 11;
    CHECK(tomasulo_profile_delta(&start, &end, TOMASULO_PROFILE_LEGACY_COUNTER_COUNT) == 4);

    for (bank = 135; bank <= 142; ++bank) {
        CHECK(capture_init() == (bank == 141));
        CHECK(capture_counter_count == bank);
    }
    CHECK(failures == 7);
    failures = 0;
    uint64_t src[16], dst[16];
    uintptr_t base = (uintptr_t) dst;
    capture_pattern(base, sizeof(dst));
    capture_write(dst + 4, 12);
    CHECK(capture_check(base, 0, sizeof(dst), 0));
    capture_pattern(base, sizeof(dst));
    capture_write(dst, 8);
    CHECK(capture_check(base, 0, sizeof(dst), 0));
    capture_copy(dst + 8, dst, 8);
    CHECK(capture_check(base, 0, sizeof(dst), 0));
    capture_write(dst + 8, 8);
    CHECK(!capture_check(base, 0, sizeof(dst), 0));
    for (unsigned i = 0; i < 16; ++i)
        src[i] = i + 1;
    for (unsigned n = 0; n < 12; ++n) {
        dst[n] = 99;
        capture_write(dst, n);
        CHECK(!capture_check(base, 0, n * 8, 0) && dst[n] == 99);
        capture_copy(dst, src, n);
        CHECK(dst[n] == 99 && capture_read(dst, n) == n * (n + 1) / 2);
        unsigned odds = (n + 1) / 2;
        CHECK(capture_stride(src, 8 * n, 16) == odds * odds);
    }
    CHECK(!capture_stride(src, 32, 0) && !capture_stride(src, 32, 4));
    CHECK(failures == 2);
    return 0;
}
