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

#include "perf_capture.h"

volatile uint64_t capture_sink;
uint32_t capture_counter_count;

__attribute__((noipa)) void pair_window_begin(void)
{
    __asm__ volatile("" ::: "memory");
}

__attribute__((noipa)) void pair_window_end(void)
{
    __asm__ volatile("" ::: "memory");
}

int capture_init(void)
{
    csr_write_imm(0x320, 0);
    csr_write_imm(0x323, 3);
    csr_write_imm(0x324, 4);
    csr_write_imm(0x325, 21);
    csr_write_imm(0x326, 20);
    csr_write_imm(0x327, 7);
    csr_write_imm(0x328, 8);
    capture_counter_count = csr_read_imm(CSR_MPERFCOUNT);
    _Static_assert(TOMASULO_PROFILE_COUNTER_COUNT <= CAPTURE_MAX_COUNTERS,
                   "capture buffer too small");
    if (capture_counter_count != TOMASULO_PROFILE_COUNTER_COUNT) {
        uart_printf("<<FAIL>> expected %u counters, got %u\n",
                    TOMASULO_PROFILE_COUNTER_COUNT,
                    capture_counter_count);
        return 0;
    }
    uart_printf("CAPTURE pc_count=%u framing=2\n", capture_counter_count);
    return 1;
}

/* The legacy block has no preceding bank. Read it before the tight
 * instruction/HPM/cache window; its deltas remain setup-inclusive diagnostics. */
void capture_prepare(capture_result_t *r)
{
    capture_quiesce();
    r->dma_lines = r->dma_busy_end = r->refused_starts = 0;
    r->isr_cycles = 0;
    csr_write_imm(CSR_MPERFCTL, 1);
    for (uint32_t i = 0; i < capture_counter_count && i < TOMASULO_PROFILE_LEGACY_COUNTER_COUNT;
         ++i) {
        csr_write_imm(CSR_MPERFSEL, i);
        r->pc[i] = tomasulo_profile_read_selected_counter64();
    }
}

void capture_begin(capture_result_t *r)
{
    /* Refresh the cache baseline after legacy readout and DMA setup. No
     * counter array is read between this snapshot and the kernel. */
    csr_write_imm(CSR_MPERFCTL, 1);
    r->instret = rdinstret64();
    r->hpm[0] = csr_read_imm(0xB03);
    r->hpm[1] = csr_read_imm(0xB04);
    r->hpm[2] = csr_read_imm(0xB05);
    r->hpm[3] = csr_read_imm(0xB06);
    r->hpm[4] = csr_read_imm(0xB07);
    r->hpm[5] = csr_read_imm(0xB08);
}

void capture_end_sample(capture_result_t *r)
{
    r->instret = rdinstret64() - r->instret;
    r->hpm[0] = csr_read_imm(0xB03) - r->hpm[0];
    r->hpm[1] = csr_read_imm(0xB04) - r->hpm[1];
    r->hpm[2] = csr_read_imm(0xB05) - r->hpm[2];
    r->hpm[3] = csr_read_imm(0xB06) - r->hpm[3];
    r->hpm[4] = csr_read_imm(0xB07) - r->hpm[4];
    r->hpm[5] = csr_read_imm(0xB08) - r->hpm[5];
    csr_write_imm(CSR_MPERFCTL, 1);
}

void capture_end_read(capture_result_t *r)
{
    for (unsigned i = 0; i < capture_counter_count; ++i) {
        csr_write_imm(CSR_MPERFSEL, i);
        uint64_t end = tomasulo_profile_read_selected_counter64();
        r->pc[i] = i < TOMASULO_PROFILE_LEGACY_COUNTER_COUNT ? end - r->pc[i] : end;
    }
    csr_write_imm(CSR_MPERFCTL, 2);
    for (unsigned i = TOMASULO_PROFILE_LEGACY_COUNTER_COUNT; i < capture_counter_count; ++i) {
        csr_write_imm(CSR_MPERFSEL, i);
        r->pc[i] -= tomasulo_profile_read_selected_counter64();
    }
    csr_write_imm(CSR_MPERFCTL, 0);
}

void capture_end(capture_result_t *r)
{
    capture_end_sample(r);
    capture_end_read(r);
}

__attribute__((noipa)) void capture_quiescent(void)
{
    __asm__ volatile("" ::: "memory");
}

void capture_quiesce(void)
{
    /* FENCE drains the hart's stores, not the home's asynchronous writebacks.
     * Require unchanged outstanding-slot integrals across a quiet interval.
     * Include fills so a delayed fill cannot allocate a WB just after exit. */
    __asm__ volatile("fence rw,rw" ::: "memory");
    const unsigned selectors[] = {TOMASULO_PERF_L1D_MISS_CYCLES_SUM,
                                  TOMASULO_PERF_L2_MISS_CYCLES_SUM,
                                  TOMASULO_PERF_L2_WB_VALID_CYCLES_SUM};
    uint64_t previous[3], current[3];
    uint64_t timeout = rdcycle64();
    unsigned quiet = 0;
    for (;;) {
        csr_write_imm(CSR_MPERFCTL, 1);
        for (unsigned i = 0; i < 3; ++i) {
            csr_write_imm(CSR_MPERFSEL, selectors[i]);
            current[i] = tomasulo_profile_read_selected_counter64();
        }
        if (quiet && current[0] == previous[0] && current[1] == previous[1] &&
            current[2] == previous[2])
            break;
        for (unsigned i = 0; i < 3; ++i)
            previous[i] = current[i];
        quiet = 1;
        uint64_t start = rdcycle64();
        while (rdcycle64() - start < 256) {
        }
        if (rdcycle64() - timeout > (UINT64_C(1) << 24)) {
            uart_printf("<<FAIL>> memory-service drain timeout\n");
            for (;;) {
            }
        }
    }
    capture_quiescent();
}

void capture_print(const char *name, uint32_t bytes, uint32_t moved, const capture_result_t *r)
{
    uart_printf("PAIR kernel=%s bytes=%u moved=%u cycles=%lu instret=%lu",
                name,
                bytes,
                moved,
                (unsigned long) r->cycles,
                (unsigned long) r->instret);
    for (unsigned i = 0; i < 6; ++i)
        uart_printf(" hpm%u=%lu", i + 3, (unsigned long) r->hpm[i]);
    uart_printf(" dma_lines=%u dma_busy_end=%u isr_cycles=%lu refused_starts=%u",
                r->dma_lines,
                r->dma_busy_end,
                (unsigned long) r->isr_cycles,
                r->refused_starts);
    if (capture_counter_count) {
        uart_printf(" pc=");
        for (unsigned i = 0; i < capture_counter_count; ++i)
            uart_printf("%s%lu", i ? "," : "", (unsigned long) r->pc[i]);
    }
    uart_printf("\n");
}

__attribute__((noipa)) uint64_t capture_read(volatile uint64_t *p, uint32_t words)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    uint32_t i = 0;
    for (; words - i >= 4; i += 4) {
        a += p[i];
        b += p[i + 1];
        c += p[i + 2];
        d += p[i + 3];
    }
    for (; i < words; ++i)
        a += p[i];
    return a + b + c + d;
}

__attribute__((noipa)) uint64_t capture_stride(volatile uint64_t *p,
                                               uint32_t bytes,
                                               uint32_t stride)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    if (!stride || ((bytes | stride) & 7)) {
        uart_printf("<<FAIL>> stride and range must use whole dwords, stride must be positive\n");
        return 0;
    }
    uint64_t step = stride / 8;
    uint64_t i = 0;
    for (; i + 3 * step < bytes / 8; i += 4 * step) {
        a += p[i];
        b += p[i + step];
        c += p[i + 2 * step];
        d += p[i + 3 * step];
    }
    for (; i < bytes / 8; i += step)
        a += p[i];
    return a + b + c + d;
}

__attribute__((noipa)) void
capture_copy(volatile uint64_t *dst, volatile uint64_t *src, uint32_t words)
{
    uint32_t i = 0;
    for (; words - i >= 4; i += 4) {
        uint64_t a = src[i], b = src[i + 1], c = src[i + 2], d = src[i + 3];
        dst[i] = a;
        dst[i + 1] = b;
        dst[i + 2] = c;
        dst[i + 3] = d;
    }
    for (; i < words; ++i)
        dst[i] = src[i];
}

__attribute__((noipa)) void capture_write(volatile uint64_t *p, uint32_t words)
{
    uint32_t i = 0;
    for (; words - i >= 4; i += 4) {
        uint64_t value = (uintptr_t) &p[i];
        p[i] = value;
        p[i + 1] = value;
        p[i + 2] = value;
        p[i + 3] = value;
    }
    uintptr_t tail = (uintptr_t) &p[i];
    for (; i < words; ++i)
        p[i] = tail;
}

__attribute__((noipa)) uint32_t capture_chase(volatile uint64_t *p, uint32_t words, uint32_t hops)
{
    uint32_t x = CAPTURE_SEED;
    for (uint32_t i = 0; i < hops; ++i) {
        uint64_t v = p[x & (words - 1)];
        __asm__ volatile("and %0, %0, zero" : "+r"(v));
        x = capture_random(x ^ (uint32_t) v);
    }
    return x;
}

void capture_pattern(uintptr_t base, uint32_t bytes)
{
    if (bytes & 7) {
        uart_printf("<<FAIL>> pattern requires whole dwords\n");
        return;
    }
    volatile uint64_t *p = (volatile uint64_t *) base;
    for (unsigned i = 0; i < bytes / 8; ++i)
        p[i] = (base + 8 * i) ^ CAPTURE_PATTERN;
}

unsigned capture_check(uintptr_t dst, uintptr_t src, uint32_t bytes, unsigned copy)
{
    if (bytes & 7)
        return 1;
    volatile uint64_t *p = (volatile uint64_t *) dst;
    for (unsigned i = 0; i < bytes / 8; ++i) {
        uint64_t expected = copy ? ((src + 8 * i) ^ CAPTURE_PATTERN) : dst + 8UL * (i & ~3u);
        if (p[i] != expected) {
            uart_printf("ERROR word=%u address=%lx expected=%lx actual=%lx\n",
                        i,
                        (unsigned long) (dst + 8 * i),
                        (unsigned long) expected,
                        (unsigned long) p[i]);
            return 1;
        }
    }
    return 0;
}

void capture_prime(unsigned dirty, unsigned shift)
{
    uintptr_t base = capture_address(dirty ? 0x90400000u : 0x90000000u, shift);
    unsigned words = (4u << 20) >> (shift + 3);
    if (dirty)
        capture_write((volatile uint64_t *) base, words);
    else
        capture_sink = capture_read((volatile uint64_t *) base, words);
    capture_quiesce();
}
