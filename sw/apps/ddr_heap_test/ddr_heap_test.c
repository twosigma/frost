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
 * Cached-DDR heap capacity test. Allocates and verifies chunks large enough for
 * CoreMark-PRO loops (~6 MiB) and zip (~3.3 MiB).
 *
 * Check both complete ranges against the cached window and the linked heap.
 * Write one rotating sentinel per 4 KiB plus the final word in each block.
 * Check the whole first set both before and after filling the second block.
 */

#include <stddef.h>
#include <stdint.h>

#include "memory.h"
#include "uart.h"

#define CACHED_BASE 0x80000000u
#define CACHED_END 0xC0000000u /* CACHED_BASE + 1 GiB */

#define BIG_BYTES (8u * 1024u * 1024u) /* 8 MiB primary allocation */
#define SECOND_BYTES (1024u * 1024u)   /* 1 MiB secondary allocation */
#define STRIDE_WORDS 1024u             /* verify one word per 4 KiB */

/* Absolute pointers can span the distance from low BRAM to DDR. */
extern char _heap_start, _heap_end;
static char *volatile heap_start = &_heap_start;
static char *volatile heap_end = &_heap_end;

static int in_ddr(const volatile uint32_t *p, size_t bytes)
{
    uintptr_t a = (uintptr_t) p;
    uintptr_t end = (uintptr_t) heap_end;
    return a >= CACHED_BASE && a < CACHED_END && bytes <= CACHED_END - a &&
           a >= (uintptr_t) heap_start && a < end && bytes <= end - a;
}

/* An odd step visits all 1024 offsets twice in 8 MiB. Neither block's
 * last page selects its boundary word. */
static uint32_t sentinel(uint32_t page)
{
    return page * STRIDE_WORDS + (page * 17u) % STRIDE_WORDS;
}

static void fill(volatile uint32_t *p, uint32_t words, uint32_t tag, uint32_t last)
{
    for (uint32_t page = 0; page < words / STRIDE_WORDS; page++) {
        uint32_t i = sentinel(page);
        p[i] = tag ^ i;
    }
    p[words - 1] = last;
}

static int verify(const volatile uint32_t *p, uint32_t words, uint32_t tag, uint32_t last)
{
    for (uint32_t page = 0; page <= words / STRIDE_WORDS; page++) {
        int boundary = page == words / STRIDE_WORDS;
        uint32_t i = boundary ? words - 1 : sentinel(page);
        uint32_t want = boundary ? last : tag ^ i;
        uint32_t got = p[i];
        if (got != want) {
            uart_printf("verify base=%lx word=%u want=%08x got=%08x FAIL\n",
                        (unsigned long) p,
                        i,
                        want,
                        got);
            return 0;
        }
    }
    return 1;
}

int main(void)
{
    int failures = 0;

    uart_printf("DDR heap (malloc) capacity test\n");
    uart_printf("===============================\n");

    /* --- 1: large allocation, must come from the cached region. ----------- */
    volatile uint32_t *p = (volatile uint32_t *) malloc(BIG_BYTES);
    const uint32_t nwords = BIG_BYTES / 4u;

    if (p == NULL) {
        uart_printf("malloc(%lu) returned NULL FAIL\n", (unsigned long) BIG_BYTES);
        failures++;
    } else if (!in_ddr(p, BIG_BYTES)) {
        uart_printf("malloc(%lu) = 0x%08lx NOT in cached region FAIL\n",
                    (unsigned long) BIG_BYTES,
                    (unsigned long) p);
        failures++;
    } else {
        uart_printf(
            "malloc(%lu) = 0x%08lx (DDR) OK\n", (unsigned long) BIG_BYTES, (unsigned long) p);

        fill(p, nwords, 0xA5000000u, 0xDEADBEEFu);
        if (!verify(p, nwords, 0xA5000000u, 0xDEADBEEFu))
            failures++;
        else
            uart_printf("sparse verify across %lu MiB OK (last=0x%08lx)\n",
                        (unsigned long) (BIG_BYTES / (1024u * 1024u)),
                        (unsigned long) p[nwords - 1u]);
    }

    /* --- 2: second allocation in the region, non-overlapping, first intact. */
    volatile uint32_t *q = (volatile uint32_t *) malloc(SECOND_BYTES);
    const uint32_t qwords = SECOND_BYTES / 4u;

    if (!in_ddr(p, BIG_BYTES) || !in_ddr(q, SECOND_BYTES)) {
        uart_printf("second malloc(%lu) FAIL (q=0x%08lx)\n",
                    (unsigned long) SECOND_BYTES,
                    (unsigned long) q);
        failures++;
    } else if ((uintptr_t) q < (uintptr_t) p + BIG_BYTES) {
        uart_printf("second malloc 0x%08lx overlaps first [0x%08lx,+%lu) FAIL\n",
                    (unsigned long) q,
                    (unsigned long) p,
                    (unsigned long) BIG_BYTES);
        failures++;
    } else {
        fill(q, qwords, 0x11223344u, 0x55667788u);
        if (!verify(q, qwords, 0x11223344u, 0x55667788u)) {
            uart_printf("second alloc readback FAIL\n");
            failures++;
        } else {
            uart_printf("second malloc(%lu) = 0x%08lx (DDR, non-overlapping) OK\n",
                        (unsigned long) SECOND_BYTES,
                        (unsigned long) q);
        }
        /* First allocation must be undisturbed by the second's writes. */
        if (!verify(p, nwords, 0xA5000000u, 0xDEADBEEFu)) {
            uart_printf("first alloc corrupted by second FAIL\n");
            failures++;
        }
    }

    if (failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("%d check(s) failed\n", failures);
        uart_printf("<<FAIL>>\n");
    }

    for (;;) {
    }
}
