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
 * Streaming vector memory benchmark.
 *
 * Copies of 256 and 4096 bytes at m1 (one register, and two registers per
 * iteration), m4 and m8, and i32 add strips (two loads, an add and a store)
 * of 64 and 1024 elements, each against a scalar loop, in cached DDR. Each
 * kernel runs once to warm the cache and is then timed. Check both results
 * with scalar loads and reset the destination between calls. The UART
 * observer verifies the selected width and all fourteen timing records.
 */

#include "vec_test.h"

void memcpy_m1_rvv(void *dst, const void *src, size_t n);
void memcpy_m1x2_rvv(void *dst, const void *src, size_t n);
void memcpy_m4_rvv(void *dst, const void *src, size_t n);
void memcpy_m8_rvv(void *dst, const void *src, size_t n);
void memcpy_scalar_asm(void *dst, const void *src, size_t n);
void add_i32_rvv(int32_t *c, const int32_t *a, const int32_t *b, size_t n);
void add_i32_scalar_asm(int32_t *c, const int32_t *a, const int32_t *b, size_t n);

#define COPY_LONG 4096
#define ADD_LONG 1024

static uint8_t copy_src[COPY_LONG] __attribute__((aligned(64)));
static uint8_t copy_dst[COPY_LONG] __attribute__((aligned(64)));
static int32_t add_a[ADD_LONG] __attribute__((aligned(64)));
static int32_t add_b[ADD_LONG] __attribute__((aligned(64)));
static int32_t add_c[ADD_LONG] __attribute__((aligned(64)));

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

static void report(const char *name, size_t size, uint64_t cyc, uint64_t units, const char *unit)
{
    vt_puts("BENCH ");
    vt_puts(name);
    vt_puts("_");
    vt_dec(size);
    vt_puts(": ");
    vt_dec(cyc);
    vt_puts(" cyc (");
    print_x10(cyc, units);
    vt_puts(" cyc/");
    vt_puts(unit);
    vt_puts(")\r\n");
}

typedef void (*copy_fn)(void *, const void *, size_t);

static void time_copy(const char *name, copy_fn fn, size_t n)
{
    for (size_t i = 0; i < n; i++)
        copy_dst[i] = (uint8_t) ~copy_src[i];
    fn(copy_dst, copy_src, n);
    VT_EQ(memcmp(copy_dst, copy_src, n), 0, "warm copy");
    for (size_t i = 0; i < n; i++)
        copy_dst[i] = (uint8_t) ~copy_src[i];
    uint64_t c0 = rdcycle();
    fn(copy_dst, copy_src, n);
    uint64_t c1 = rdcycle();
    VT_TRUE(c1 > c0, "positive copy cycles");
    VT_EQ(memcmp(copy_dst, copy_src, n), 0, name);
    report(name, n, c1 - c0, n / 16, "16B");
}

typedef void (*add_fn)(int32_t *, const int32_t *, const int32_t *, size_t);

static int32_t expected_sum(size_t i)
{
    return (int32_t) ((uint32_t) add_a[i] + (uint32_t) add_b[i]);
}

static void time_add(const char *name, add_fn fn, size_t n)
{
    for (size_t i = 0; i < n; i++)
        add_c[i] = ~expected_sum(i);
    fn(add_c, add_a, add_b, n);
    for (size_t i = 0; i < n; i++) {
        VT_EQ(add_c[i], expected_sum(i), "warm add");
        add_c[i] = ~expected_sum(i);
    }
    uint64_t c0 = rdcycle();
    fn(add_c, add_a, add_b, n);
    uint64_t c1 = rdcycle();
    VT_TRUE(c1 > c0, "positive add cycles");
    for (size_t i = 0; i < n; i++)
        VT_EQ(add_c[i], expected_sum(i), name);
    report(name, n, c1 - c0, n, "elem");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();

    unsigned long vlen = vt_vlenb() * 8;
    vt_puts("vec_stream_bench VLEN=");
    vt_dec(vlen);
    vt_puts("\r\n");

    uint64_t seed = 0x2468ace013579bdfull;
    for (size_t i = 0; i < COPY_LONG; i++)
        copy_src[i] = (uint8_t) (vt_rand(&seed) & 0xFFu);
    for (size_t i = 0; i < ADD_LONG; i++) {
        add_a[i] = (int32_t) vt_rand(&seed);
        add_b[i] = (int32_t) vt_rand(&seed);
    }

    static const size_t copy_sizes[] = {256, COPY_LONG};
    for (unsigned s = 0; s < 2; s++) {
        size_t n = copy_sizes[s];
        time_copy("memcpy_scalar", memcpy_scalar_asm, n);
        time_copy("memcpy_m1_rvv", memcpy_m1_rvv, n);
        time_copy("memcpy_m1x2_rvv", memcpy_m1x2_rvv, n);
        time_copy("memcpy_m4_rvv", memcpy_m4_rvv, n);
        time_copy("memcpy_m8_rvv", memcpy_m8_rvv, n);
    }
    static const size_t add_sizes[] = {64, ADD_LONG};
    for (unsigned s = 0; s < 2; s++) {
        size_t n = add_sizes[s];
        time_add("add_i32_scalar", add_i32_scalar_asm, n);
        time_add("add_i32_rvv", add_i32_rvv, n);
    }

    VT_EQ(vt_trap_count, 0, "unexpected stream trap");
    return vt_finish("vec_stream_bench");
}
