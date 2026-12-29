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

/*
 * Memory-bound kernels on cold cached-DDR regions.
 *
 * Each kernel starts outside the L1D and L2. Seed the input lines and
 * flush them before timing. Each kernel prints its cycles and instructions
 * with the cache-counter deltas of its region (zero without PERF_COUNTERS),
 * the L2's write costs among them.
 * The program itself runs from BRAM. The kernels:
 *   - seq_read: every word of 1 MiB, in order;
 *   - stride_read: one word in each 32-byte L1 line of 1 MiB;
 *   - streams_read: four interleaved sequential streams of 32 KiB;
 *   - streams_aliased_read: the same four streams 2 MiB apart, sharing one
 *     L1D set and the same unhashed L2 index at either supported capacity
 *     (2 or 4 MiB); the coherent L2 hash spreads these streams across sets;
 *   - random_read: independent single-word loads, spread over 4 MiB;
 *   - record_read: two words, 32 bytes apart, of random 64-byte records;
 *   - chase: loads whose addresses depend on the previous load's value;
 *   - copy: 256 KiB, every word;
 *   - write: 256 KiB, every word.
 * DDR_BENCH_SHIFT divides the sizes and counts by a power of two for
 * simulation. Check all results outside the profiling windows.
 * Two additional rows, seq_read_shift16 and record_read_shift16, repeat
 * seq_read and record_read on the same re-flushed regions so layout
 * sensitivity is visible without moving the original rows or code addresses.
 * With default optimization, each repeated hot loop starts 16 bytes away
 * from its original entry modulo 32.
 */

#include <stdint.h>

#include "tomasulo_profile.h"
#include "uart.h"

#ifndef DDR_BENCH_SHIFT
#define DDR_BENCH_SHIFT 0
#endif

/* Copy and write share one 2 MiB-aligned window. The copy's
 * destination starts 576 KiB past its source, so each step's source and
 * destination lines share a set of the 4-way L1D (32 KiB ways) and use
 * different L2 sets, and in each set of the L2 (512 KiB ways) the three
 * regions take at most one way each. */
#define CACHED_BASE 0x80000000u
#define MIB (1u << 20)
#define SEQ_READ_BASE (CACHED_BASE + 8u * MIB)
#define STRIDE_BASE (CACHED_BASE + 12u * MIB)
#define STREAMS_BASE (CACHED_BASE + 16u * MIB)
#define RANDOM_BASE (CACHED_BASE + 20u * MIB)
#define RECORD_BASE (CACHED_BASE + 24u * MIB)
#define CHASE_BASE (CACHED_BASE + 28u * MIB)
#define ALIASED_BASE (CACHED_BASE + 40u * MIB)
#define ALIASED_STRIDE (2u * MIB)
#define COPY_SRC_BASE (CACHED_BASE + 32u * MIB)
#define COPY_DST_BASE (CACHED_BASE + 32u * MIB + 576u * 1024u)
#define WRITE_BASE (CACHED_BASE + 33u * MIB)

#define SEQ_READ_BYTES ((1u << 20) >> DDR_BENCH_SHIFT)
#define STREAM_BYTES ((32u << 10) >> DDR_BENCH_SHIFT)
#define RANDOM_READS (4096u >> DDR_BENCH_SHIFT)
#define RECORD_READS (4096u >> DDR_BENCH_SHIFT)
#define CHASE_HOPS (2048u >> DDR_BENCH_SHIFT)
#define COPY_BYTES ((256u << 10) >> DDR_BENCH_SHIFT)
#define WRITE_BYTES ((256u << 10) >> DDR_BENCH_SHIFT)
#define RANDOM_SPAN_WORDS (512u << 10)  /* 4 MiB of 8-byte words */
#define RANDOM_SPAN_RECORDS (64u << 10) /* 4 MiB of 64-byte records */

/* Local indices into the cache-counter block (TOMASULO_PERF_L1I_ACCESS + n). */
#define L1D_MISS 6u
#define L2_ACCESS 8u
#define L2_MISS 10u
#define L2_WRITEBACK 11u
#define L2_MISS_CYCLES 14u
#define L2_FULL_STALL 19u
#define L2_CONFLICT_STALL 21u
#define L2_OVERLAP 23u
#define L2_WRITE_FILL 24u
#define L2_WRITE_FILL_CYCLES 25u
#define L2_WRITE_READ_WAIT 26u
#define L2_WRITE_READ_WAIT_CYCLES 27u

static tomasulo_profile_snapshot_t snap_start;
static tomasulo_profile_snapshot_t snap_end;
static uint64_t cache_start[TOMASULO_PROFILE_CACHE_COUNTER_COUNT];
static uint64_t cache_end[TOMASULO_PROFILE_CACHE_COUNTER_COUNT];

static uint64_t cache_delta(uint32_t local_index)
{
    return cache_end[local_index] - cache_start[local_index];
}

static void begin_region(void)
{
    tomasulo_profile_bind_cache_counters(&snap_start, cache_start);
    tomasulo_profile_bind_cache_counters(&snap_end, cache_end);
    tomasulo_profile_take_snapshot(&snap_start);
}

/* The cycle reads in main bracket only the kernel call. The instruction and
 * profiling-counter windows run between snapshots and also include the first
 * snapshot's zero/read loop and the surrounding timer/result bookkeeping.
 * Both snapshots and the deferred cache-counter reads stay outside the cycle
 * interval; no other region or UART output falls between the snapshots. */
static void end_region(const char *name, uint64_t kernel_cycles)
{
    tomasulo_profile_take_snapshot(&snap_end);
    tomasulo_profile_read_cache_pair(&snap_start, &snap_end);
    uart_printf("KERNEL %s cycles=%lu instret=%lu l1d_miss=%lu l2_access=%lu l2_miss=%lu "
                "l2_wb=%lu l2_miss_cycles=%lu l2_overlap=%lu l2_full_stall=%lu "
                "l2_conflict_stall=%lu l2_write_fill=%lu l2_write_fill_cycles=%lu "
                "l2_write_read_wait=%lu l2_write_read_wait_cycles=%lu\n",
                name,
                (unsigned long) kernel_cycles,
                (unsigned long) (snap_end.instret - snap_start.instret),
                (unsigned long) cache_delta(L1D_MISS),
                (unsigned long) cache_delta(L2_ACCESS),
                (unsigned long) cache_delta(L2_MISS),
                (unsigned long) cache_delta(L2_WRITEBACK),
                (unsigned long) cache_delta(L2_MISS_CYCLES),
                (unsigned long) cache_delta(L2_OVERLAP),
                (unsigned long) cache_delta(L2_FULL_STALL),
                (unsigned long) cache_delta(L2_CONFLICT_STALL),
                (unsigned long) cache_delta(L2_WRITE_FILL),
                (unsigned long) cache_delta(L2_WRITE_FILL_CYCLES),
                (unsigned long) cache_delta(L2_WRITE_READ_WAIT),
                (unsigned long) cache_delta(L2_WRITE_READ_WAIT_CYCLES));
}

static inline uint32_t xorshift32(uint32_t x)
{
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    return x;
}

/* The read kernels return a checksum. noipa compiles each kernel once,
 * without constants from its callers, so its code
 * does not change when a call is added or removed: a constant-specialized
 * clone of streams_read grew by 26 bytes, and its loop by 10% in retired
 * instructions, when the aliased streams kernel became its second caller. */

__attribute__((noipa)) static uint64_t seq_read(volatile uint64_t *p, uint32_t words)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    for (uint32_t i = 0; i < words; i += 4) {
        a += p[i];
        b += p[i + 1];
        c += p[i + 2];
        d += p[i + 3];
    }
    return a + b + c + d;
}

__attribute__((noipa)) static uint64_t stride_read(volatile uint64_t *p, uint32_t lines)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    for (uint32_t i = 0; i < lines; i += 4) {
        a += p[(i + 0) * 4u];
        b += p[(i + 1) * 4u];
        c += p[(i + 2) * 4u];
        d += p[(i + 3) * 4u];
    }
    return a + b + c + d;
}

__attribute__((noipa)) static uint64_t streams_read(volatile uint64_t *p0,
                                                    volatile uint64_t *p1,
                                                    volatile uint64_t *p2,
                                                    volatile uint64_t *p3,
                                                    uint32_t words)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    for (uint32_t i = 0; i < words; i++) {
        a += p0[i];
        b += p1[i];
        c += p2[i];
        d += p3[i];
    }
    return a + b + c + d;
}

__attribute__((noipa)) static uint64_t random_read(volatile uint64_t *p, uint32_t reads)
{
    uint64_t a = 0, b = 0;
    uint32_t x = 0x1234567u, y = 0x89abcdefu;
    for (uint32_t i = 0; i < reads; i += 2) {
        x = xorshift32(x);
        y = xorshift32(y);
        a += p[x & (RANDOM_SPAN_WORDS - 1u)];
        b += p[y & (RANDOM_SPAN_WORDS - 1u)];
    }
    return a + b;
}

/* Words 0 and 4 of a 64-byte record are in different 32-byte L1 lines of
 * one 64-byte L2 line. */
__attribute__((noipa)) static uint64_t record_read(volatile uint64_t *p, uint32_t reads)
{
    uint64_t a = 0, b = 0;
    uint32_t x = 0x2468aceu;
    for (uint32_t i = 0; i < reads; i++) {
        x = xorshift32(x);
        volatile uint64_t *record = p + (x & (RANDOM_SPAN_RECORDS - 1u)) * 8u;
        a += record[0];
        b += record[4];
    }
    return a + b;
}

/* Each address depends on the value the previous load returned, so the
 * misses cannot overlap. */
__attribute__((noipa)) static uint64_t chase(volatile uint64_t *p, uint32_t hops)
{
    uint32_t x = 0x13579bdu;
    for (uint32_t i = 0; i < hops; i++) {
        x = xorshift32(x ^ (uint32_t) p[x & (RANDOM_SPAN_WORDS - 1u)]);
    }
    return x;
}

__attribute__((noipa)) static void
copy(volatile uint64_t *dst, volatile uint64_t *src, uint32_t words)
{
    for (uint32_t i = 0; i < words; i += 4) {
        uint64_t a = src[i], b = src[i + 1], c = src[i + 2], d = src[i + 3];
        dst[i] = a;
        dst[i + 1] = b;
        dst[i + 2] = c;
        dst[i + 3] = d;
    }
}

/* Each group of four words holds the index of its first word. */
__attribute__((noipa)) static void write(volatile uint64_t *p, uint32_t words)
{
    for (uint32_t i = 0; i < words; i += 4) {
        p[i] = i;
        p[i + 1] = i;
        p[i + 2] = i;
        p[i + 3] = i;
    }
}

/* Generate expected data from addresses, independently of the loads. Flush
 * each prepared 64-byte block from both cache levels before the first snapshot. */
static uint64_t pattern(uintptr_t addr)
{
    return (addr >> 3) * 0x9e3779b97f4a7c15ul;
}

static void flush(uintptr_t addr)
{
    __asm__ volatile(".insn i 0x0F, 2, x0, %0, 2" : : "r"(addr) : "memory"); /* cbo.flush */
}

static uint64_t prepare(uintptr_t base, unsigned bytes, unsigned step)
{
    uint64_t sum = 0;
    /* All regions are powers of two, including sub-block stream sizes. */
    unsigned span = bytes < 64 ? bytes : 64;
    for (unsigned block = 0; block < bytes; block += 64) {
        for (unsigned offset = 0; offset < span; offset += step) {
            uintptr_t addr = base + block + offset;
            uint64_t value = pattern(addr);
            *(volatile uint64_t *) addr = value;
            sum += value;
        }
        flush(base + block);
    }
    return sum;
}

static uint64_t prepare_streams(uintptr_t base, unsigned stride)
{
    uint64_t sum = 0;
    for (unsigned stream = 0; stream < 4; stream++)
        sum += prepare(base + stream * stride, STREAM_BYTES, 8);
    return sum;
}

static uint64_t prepare_sparse(void)
{
    uint64_t sum = 0;
    uint32_t state[2] = {0x1234567u, 0x89abcdefu};
    for (unsigned i = 0; i < RANDOM_READS; i++) {
        uint32_t x = xorshift32(state[i & 1]);
        state[i & 1] = x;
        uintptr_t addr = RANDOM_BASE + (x % RANDOM_SPAN_WORDS) * 8u;
        *(volatile uint64_t *) addr = pattern(addr);
        sum += pattern(addr);
        flush(addr);
    }
    return sum;
}

static uint64_t prepare_records(void)
{
    uint64_t sum = 0;
    uint32_t x = 0x2468aceu;
    for (unsigned i = 0; i < RECORD_READS; i++) {
        x = xorshift32(x);
        sum += prepare(RECORD_BASE + (x % RANDOM_SPAN_RECORDS) * 64u, 64, 32);
    }
    return sum;
}

static uint32_t prepare_chase(void)
{
    uint32_t x = 0x13579bdu;
    for (unsigned i = 0; i < CHASE_HOPS; i++) {
        uintptr_t addr = CHASE_BASE + (x % RANDOM_SPAN_WORDS) * 8u;
        *(volatile uint64_t *) addr = pattern(addr);
        x = xorshift32(x ^ (uint32_t) pattern(addr));
        flush(addr);
    }
    return x;
}

static unsigned check(const char *name, uint64_t actual, uint64_t expected)
{
    if (actual == expected)
        return 0;
    uart_printf("ERROR: %s returned %lx, expected %lx\n", name, actual, expected);
    return 1;
}

uint64_t seq_read_shift16(volatile uint64_t *p, uint32_t words);
uint64_t record_read_shift16(volatile uint64_t *p, uint32_t reads);
static void flush_region(uintptr_t base, unsigned bytes);
static void flush_records(void);

int main(void)
{
    volatile uint64_t *const copy_src = (volatile uint64_t *) COPY_SRC_BASE;
    volatile uint64_t *const copy_dst = (volatile uint64_t *) COPY_DST_BASE;
    volatile uint64_t *const write_dst = (volatile uint64_t *) WRITE_BASE;
    uint32_t failures = 0;
    uint64_t start_cycles, kernel_cycles, result;

    uart_printf("DDR bench, sizes divided by %u\n", 1u << DDR_BENCH_SHIFT);
    tomasulo_profile_print_presence();

    uint64_t seq = prepare(SEQ_READ_BASE, SEQ_READ_BYTES, 8);
    uint64_t stride = prepare(STRIDE_BASE, SEQ_READ_BYTES, 32);
    uint64_t streams = prepare_streams(STREAMS_BASE, 0x8000u);
    uint64_t aliased = prepare_streams(ALIASED_BASE, ALIASED_STRIDE);
    uint64_t sparse = prepare_sparse();
    uint64_t records = prepare_records();
    uint32_t final = prepare_chase();
    /* Write the destination last so an alias also corrupts the source. */
    prepare(COPY_SRC_BASE, COPY_BYTES, 8);
    prepare(COPY_DST_BASE, COPY_BYTES, 8);
    __asm__ volatile("fence rw,rw" ::: "memory");

    begin_region();
    start_cycles = rdcycle64();
    result = seq_read((volatile uint64_t *) SEQ_READ_BASE, SEQ_READ_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("seq_read", kernel_cycles);
    failures += check("seq_read", result, seq);

    begin_region();
    start_cycles = rdcycle64();
    result = stride_read((volatile uint64_t *) STRIDE_BASE, SEQ_READ_BYTES / 32u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("stride_read", kernel_cycles);
    failures += check("stride_read", result, stride);

    begin_region();
    /* The streams sit in the four quarters of one 128 KiB-aligned window: one
     * set of the 4-way L1D (32 KiB ways) holds a line of each, and they use
     * different L2 sets. */
    start_cycles = rdcycle64();
    result = streams_read((volatile uint64_t *) STREAMS_BASE,
                          (volatile uint64_t *) (STREAMS_BASE + 0x8000u),
                          (volatile uint64_t *) (STREAMS_BASE + 0x10000u),
                          (volatile uint64_t *) (STREAMS_BASE + 0x18000u),
                          STREAM_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("streams_read", kernel_cycles);
    failures += check("streams_read", result, streams);

    begin_region();
    start_cycles = rdcycle64();
    result = streams_read((volatile uint64_t *) ALIASED_BASE,
                          (volatile uint64_t *) (ALIASED_BASE + ALIASED_STRIDE),
                          (volatile uint64_t *) (ALIASED_BASE + 2u * ALIASED_STRIDE),
                          (volatile uint64_t *) (ALIASED_BASE + 3u * ALIASED_STRIDE),
                          STREAM_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("streams_aliased_read", kernel_cycles);
    failures += check("streams_aliased_read", result, aliased);

    begin_region();
    start_cycles = rdcycle64();
    result = random_read((volatile uint64_t *) RANDOM_BASE, RANDOM_READS);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("random_read", kernel_cycles);
    failures += check("random_read", result, sparse);

    begin_region();
    start_cycles = rdcycle64();
    result = record_read((volatile uint64_t *) RECORD_BASE, RECORD_READS);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("record_read", kernel_cycles);
    failures += check("record_read", result, records);

    begin_region();
    start_cycles = rdcycle64();
    result = chase((volatile uint64_t *) CHASE_BASE, CHASE_HOPS);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("chase", kernel_cycles);
    failures += check("chase", result, final);

    begin_region();
    start_cycles = rdcycle64();
    copy(copy_dst, copy_src, COPY_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("copy", kernel_cycles);

    begin_region();
    start_cycles = rdcycle64();
    write(write_dst, WRITE_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("write", kernel_cycles);

    for (uint32_t i = 0; i < COPY_BYTES / 8u; i++) {
        uint64_t expected = pattern(COPY_SRC_BASE + 8u * i);
        if (copy_src[i] != expected || copy_dst[i] != expected) {
            uart_printf("ERROR: copy word %lu differs\n", (unsigned long) i);
            failures++;
            break;
        }
    }
    for (uint32_t i = 0; i < WRITE_BYTES / 8u; i++) {
        if (write_dst[i] != (i & ~3u)) {
            uart_printf("ERROR: write word %lu reads back wrong\n", (unsigned long) i);
            failures++;
            break;
        }
    }

    flush_region(SEQ_READ_BASE, SEQ_READ_BYTES);
    begin_region();
    start_cycles = rdcycle64();
    result = seq_read_shift16((volatile uint64_t *) SEQ_READ_BASE, SEQ_READ_BYTES / 8u);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("seq_read_shift16", kernel_cycles);
    failures += check("seq_read_shift16", result, seq);

    flush_records();
    begin_region();
    start_cycles = rdcycle64();
    result = record_read_shift16((volatile uint64_t *) RECORD_BASE, RECORD_READS);
    kernel_cycles = rdcycle64() - start_cycles;
    end_region("record_read_shift16", kernel_cycles);
    failures += check("record_read_shift16", result, records);

    if (failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("<<FAIL>>\n");
    }
    return (int) failures;
}

static void flush_region(uintptr_t base, unsigned bytes)
{
    for (unsigned block = 0; block < bytes; block += 64)
        flush(base + block);
    __asm__ volatile("fence rw,rw" ::: "memory");
}

static void flush_records(void)
{
    uint32_t x = 0x2468aceu;
    for (unsigned i = 0; i < RECORD_READS; i++) {
        x = xorshift32(x);
        flush(RECORD_BASE + (x % RANDOM_SPAN_RECORDS) * 64u);
    }
    __asm__ volatile("fence rw,rw" ::: "memory");
}
