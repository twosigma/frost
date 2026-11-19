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

/* Arena allocator and heap allocation tests. */

#include "memory.h"
#include "string.h"
#include "uart.h"
#include <stdint.h>

/* Force a gap before small data. The BRAM startup copy must retain it. */
static volatile uint32_t data_words[3] __attribute__((section(".data.startup"))) = {1, 2, 3};
static volatile uint64_t small_word __attribute__((section(".sdata.startup"), aligned(16))) =
    UINT64_C(0x123456789abcdef0);

static uint32_t tests_passed = 0;
static uint32_t tests_failed = 0;

static void check(const char *name, int condition)
{
    if (condition) {
        tests_passed++;
        uart_printf("  PASS: %s\n", name);
    } else {
        tests_failed++;
        uart_printf("  FAIL: %s\n", name);
    }
}

static void test_arena_alloc(void)
{
    uart_printf("\n=== arena_alloc ===\n");

    arena_t arena = arena_alloc(1024);

    check("arena created", arena.start != 0);
    check("arena position zero", arena.pos == 0);
    check("arena capacity correct", arena.capacity == 1024);
}

static void test_arena_push(void)
{
    uart_printf("\n=== arena_push ===\n");

    arena_t arena = arena_alloc(256);

    /* arena_push aligns each allocation to 2*sizeof(void*) bytes (16 on
     * LP64), so a push may first need padding. */
    size_t granule = 2 * sizeof(void *);

    void *p1 = arena_push(&arena, 16);
    check("first alloc non-null", p1 != 0);
    check("first alloc at start", p1 == arena.start);
    check("position after first", arena.pos == 16);

    size_t second_at = (16u + granule - 1u) & ~(granule - 1u);
    void *p2 = arena_push(&arena, 8);
    check("second alloc non-null", p2 != 0);
    check("second alloc after first", (uintptr_t) p2 == (uintptr_t) p1 + second_at);
    check("position after second", arena.pos == second_at + 8u);

    size_t third_at = (second_at + 8u + granule - 1u) & ~(granule - 1u);
    void *p3 = arena_push(&arena, 32);
    check("third alloc non-null", p3 != 0);
    check("position after third", arena.pos == third_at + 32u);

    check("p1 aligned to 8", ((uintptr_t) p1 % 8) == 0);
    check("p2 aligned to 8", ((uintptr_t) p2 % 8) == 0);
    check("p3 aligned to 8", ((uintptr_t) p3 % 8) == 0);
}

static void test_arena_push_zero(void)
{
    uart_printf("\n=== arena_push_zero ===\n");

    arena_t arena = arena_alloc(256);

    char *p = arena_push_zero(&arena, 16);
    check("alloc non-null", p != 0);
    check("position correct", arena.pos == 16);

    int all_zero = 1;
    for (int i = 0; i < 16; i++) {
        if (p[i] != 0) {
            all_zero = 0;
            break;
        }
    }
    check("memory zeroed", all_zero);

    char *p2 = arena_push_zero(&arena, 64);
    check("large alloc non-null", p2 != 0);

    all_zero = 1;
    for (int i = 0; i < 64; i++) {
        if (p2[i] != 0) {
            all_zero = 0;
            break;
        }
    }
    check("large block zeroed", all_zero);
}

static void test_arena_push_align(void)
{
    uart_printf("\n=== arena_push_align ===\n");

    arena_t arena = arena_alloc(256);

    char *p1 = arena_push_align(&arena, 8, 16);
    check("16-align non-null", p1 != 0);
    check("16-align correct", ((uintptr_t) p1 % 16) == 0);

    char *p2 = arena_push_align(&arena, 8, 32);
    check("32-align non-null", p2 != 0);
    check("32-align correct", ((uintptr_t) p2 % 32) == 0);

    char *p3 = arena_push_align(&arena, 8, 4);
    check("4-align non-null", p3 != 0);
    check("4-align correct", ((uintptr_t) p3 % 4) == 0);

    uint32_t position = arena.pos;
    check("zero alignment rejected", arena_push_align(&arena, 8, 0) == NULL);
    check("non-power-of-two rejected", arena_push_align(&arena, 8, 3) == NULL);
    check("invalid alignment preserves position", arena.pos == position);
    check("out-of-space rejected", arena_push_align(&arena, 256, 8) == NULL);
    check("out-of-space preserves position", arena.pos == position);
}

static void test_arena_pop(void)
{
    uart_printf("\n=== arena_pop ===\n");

    arena_t arena = arena_alloc(256);

    arena_push(&arena, 32);
    arena_push(&arena, 16);
    check("position after pushes", arena.pos == 48);

    arena_pop(&arena, 16);
    check("position after pop 16", arena.pos == 32);

    arena_pop(&arena, 16);
    check("position after pop 32", arena.pos == 16);

    arena_pop(&arena, 16);
    check("position after pop all", arena.pos == 0);
}

static void test_arena_clear(void)
{
    uart_printf("\n=== arena_clear ===\n");

    arena_t arena = arena_alloc(256);

    arena_push(&arena, 64);
    arena_push(&arena, 32);
    check("position before clear", arena.pos == 96);

    arena_clear(&arena);
    check("position after clear", arena.pos == 0);
    check("capacity unchanged", arena.capacity == 256);
    check("start unchanged", arena.start != 0);
}

static void test_malloc(void)
{
    uart_printf("\n=== malloc ===\n");

    void *p1 = malloc(16);
    check("malloc(16) non-null", p1 != 0);
    check("malloc(16) aligned", ((uintptr_t) p1 % 8) == 0);

    void *p2 = malloc(32);
    check("malloc(32) non-null", p2 != 0);
    check("malloc(32) aligned", ((uintptr_t) p2 % 8) == 0);
    check("allocations different", p1 != p2);

    void *p3 = malloc(1);
    check("malloc(1) non-null", p3 != 0);
    check("malloc(1) aligned", ((uintptr_t) p3 % 8) == 0);

    void *p4 = malloc(0);
    check("malloc(0) returns null", p4 == 0);

    memset(p1, 0xAA, 16);
    memset(p2, 0xBB, 32);
    check("can write to p1", ((char *) p1)[0] == (char) 0xAA);
    check("can write to p2", ((char *) p2)[0] == (char) 0xBB);

    /* Rounding the request and adding metadata must not wrap. */
    check("malloc(SIZE_MAX) rejected", malloc(SIZE_MAX) == NULL);
    check("malloc near SIZE_MAX rejected", malloc(SIZE_MAX - 3U) == NULL);
}

/* Test a two-sided free-block merge. These allocations come from the fresh
 * heap because this runs before any successful free. */
static void test_malloc_coalescing(void)
{
    uart_printf("\n=== malloc coalescing ===\n");

    void *left = malloc(16);
    void *middle = malloc(16);
    void *right = malloc(16);
    void *canary = malloc(16);
    int allocated = left != NULL && middle != NULL && right != NULL && canary != NULL;
    check("coalesce blocks allocated", allocated);
    if (!allocated) {
        free(left);
        free(middle);
        free(right);
        free(canary);
        return;
    }

    memset(canary, 0x5A, 16);
    free(left);
    free(right);
    free(middle);

    /* Refill the merged region exactly: three payloads, each rounded up to
     * the granule, and two reclaimed metadata slots, or 80 bytes on LP64. */
    size_t granule = 2 * sizeof(void *);
    size_t payload = (16u + granule - 1u) & ~(granule - 1u);
    size_t size = 3u * (granule + payload) - granule;
    void *combined = malloc(size);
    check("both neighbors combined", combined == left);
    if (combined != NULL)
        memset(combined, 0xA5, size);
    int intact = 1;
    for (size_t i = 0; i < 16; i++)
        intact &= ((unsigned char *) canary)[i] == 0x5A;
    check("neighbor remains intact", intact);

    free(combined);
    free(canary);
}

static void test_free(void)
{
    uart_printf("\n=== free ===\n");

    /* The preceding test freed four adjacent 16-byte blocks. Hold two
     * blocks' worth, two payloads rounded up to the granule and one reclaimed
     * metadata slot, so p1 is the only free slot while p2 is live. */
    size_t granule = 2 * sizeof(void *);
    size_t payload = (16u + granule - 1u) & ~(granule - 1u);
    size_t pair_size = 2u * payload + granule;
    void *guard = malloc(pair_size);
    void *p1 = malloc(16);
    void *p2 = malloc(16);
    uintptr_t first = (uintptr_t) p1;
    uintptr_t second = (uintptr_t) p2;
    /* First fit carves from the high end of a free slot. */
    check("distinct live blocks",
          second != 0 && second + 16 <= first && first + 16 <= (uintptr_t) guard);

    free(p1);
    void *p3 = malloc(16);
    check("reused p1 while p2 is live", p3 != NULL && (uintptr_t) p3 == first);

    free(p2);
    free(p3);
    void *pair = malloc(pair_size);
    check("both blocks reusable together", pair != NULL && (uintptr_t) pair == second);
    free(pair);
    free(guard);
}

static void test_malloc_reuse(void)
{
    uart_printf("\n=== malloc reuse ===\n");

    void *blocks[4];
    uintptr_t addresses[4];
    for (int i = 0; i < 4; i++) {
        blocks[i] = malloc(8);
        addresses[i] = (uintptr_t) blocks[i];
        check("block allocated", blocks[i] != 0);
        for (int j = 0; j < i; j++) {
            check("live blocks disjoint",
                  addresses[i] + 8 <= addresses[j] || addresses[j] + 8 <= addresses[i]);
        }
    }

    for (int i = 0; i < 4; i++) {
        free(blocks[i]);
    }

    /* Reuse each old address once, in any order. */
    void *new_blocks[4];
    unsigned reused = 0;
    for (int i = 0; i < 4; i++) {
        new_blocks[i] = malloc(8);
        for (int j = 0; j < 4; j++) {
            if (new_blocks[i] != NULL && (uintptr_t) new_blocks[i] == addresses[j])
                reused |= 1u << j;
        }
    }
    check("all four blocks reused", reused == 0xF);

    for (int i = 0; i < 4; i++) {
        free(new_blocks[i]);
    }
}

static int pattern_intact(const unsigned char *block, size_t size)
{
    for (size_t i = 0; i < size; i++)
        if (block[i] != (unsigned char) i)
            return 0;
    return 1;
}

static void test_calloc_realloc(void)
{
    uart_printf("\n=== calloc/realloc ===\n");

    unsigned char *zeroed = calloc(8, 4);
    check("calloc allocated", zeroed != NULL);
    check("calloc overflow rejected", calloc(SIZE_MAX / 2U + 1U, 2) == NULL);
    if (zeroed == NULL)
        return;

    int all_zero = 1;
    for (int i = 0; i < 32; i++) {
        if (zeroed[i] != 0) {
            all_zero = 0;
            break;
        }
    }
    check("calloc zeroed", all_zero);

    for (int i = 0; i < 32; i++)
        zeroed[i] = (unsigned char) i;
    unsigned char *grown = realloc(zeroed, 80);
    check("realloc grow allocated", grown != NULL);
    if (grown == NULL) {
        free(zeroed);
        return;
    }
    check("realloc grow preserves data", pattern_intact(grown, 32));
    for (int i = 32; i < 80; i++)
        grown[i] = (unsigned char) i;

    void *failed = realloc(grown, SIZE_MAX);
    check("realloc overflow rejected", failed == NULL);
    if (failed != NULL) {
        free(failed);
        return;
    }
    check("failed realloc preserves original", pattern_intact(grown, 80));
    free(grown);
}

/* NOLINTNEXTLINE(bugprone-reserved-identifier) */
char *_sbrk(int incr);

/* Exhaust the heap so only a freed hole fits this growth request. realloc
 * must fall back from twice the old payload to the exact requested size.
 * Run last because this leaves the heap exhausted. */
static void test_realloc_exact_fit(void)
{
    uart_printf("\n=== realloc on a full heap ===\n");

    unsigned char *block = malloc(2048);
    unsigned char *hole = malloc(2064);
    int allocated = block != NULL && hole != NULL;
    check("full-heap blocks allocated", allocated);
    if (!allocated)
        return;
    for (int i = 0; i < 2048; i++)
        block[i] = (unsigned char) i;

    for (int step = 1 << 30; step > 0; step >>= 1) {
        while (_sbrk(step) != NULL) {
        }
    }
    check("heap exhausted", _sbrk(1) == NULL);
    arena_t too_large = arena_alloc(UINT32_MAX);
    check("oversized arena rejected", too_large.start == NULL);
    check("failed arena has zero capacity", too_large.capacity == 0);
    free(hole);

    /* Twice the old payload (4096) fits nowhere; 2064 fits the hole exactly. */
    unsigned char *grown = realloc(block, 2064);
    check("realloc falls back to the exact size", grown == hole);
    check("exact-size realloc preserves data", grown != NULL && pattern_intact(grown, 2048));
}

int main(void)
{
    uart_printf("Memory Library Test Suite\n");
    uart_printf("=========================\n");

    check("initialized data across alignment gap",
          data_words[2] == 3 && small_word == UINT64_C(0x123456789abcdef0));
    test_arena_alloc();
    test_arena_push();
    test_arena_push_zero();
    test_arena_push_align();
    test_arena_pop();
    test_arena_clear();
    test_malloc();
    test_malloc_coalescing();
    test_free();
    test_malloc_reuse();
    test_calloc_realloc();
    test_realloc_exact_fit();

    uart_printf("\n=========================\n");
    uart_printf("Results: %lu passed, %lu failed\n",
                (unsigned long) tests_passed,
                (unsigned long) tests_failed);

    if (tests_failed == 0) {
        uart_printf("ALL TESTS PASSED\n");
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("SOME TESTS FAILED\n");
        uart_printf("<<FAIL>>\n");
    }

    for (;;) {
    }
}
