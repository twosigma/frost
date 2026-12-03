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

void capture_init(void)
{
    csr_write_imm(0x320, 0);
    csr_write_imm(0x323, 3);
    csr_write_imm(0x324, 4);
    csr_write_imm(0x325, 21);
    csr_write_imm(0x326, 20);
    csr_write_imm(0x327, 7);
    csr_write_imm(0x328, 8);
    capture_counter_count = csr_read_imm(CSR_MPERFCOUNT);
    if (capture_counter_count > CAPTURE_MAX_COUNTERS) {
        uart_printf("<<FAIL>> counter count exceeds select space\n");
        for (;;) {
        }
    }
    uart_printf("CAPTURE pc_count=%u\n", capture_counter_count);
}

static void counters(uint64_t *pc, uint64_t *hpm, uint64_t *instret)
{
    csr_write_imm(CSR_MPERFCTL, 1);
    *instret = rdinstret64();
    hpm[0] = csr_read_imm(0xB03);
    hpm[1] = csr_read_imm(0xB04);
    hpm[2] = csr_read_imm(0xB05);
    hpm[3] = csr_read_imm(0xB06);
    hpm[4] = csr_read_imm(0xB07);
    hpm[5] = csr_read_imm(0xB08);
    for (uint32_t i = 0; i < capture_counter_count; ++i) {
        csr_write_imm(CSR_MPERFSEL, i);
        pc[i] = tomasulo_profile_read_selected_counter64();
    }
}

void capture_begin(capture_result_t *r)
{
    r->dma_lines = r->dma_busy_end = r->refused_starts = 0;
    r->isr_cycles = 0;
    counters(r->pc, r->hpm, &r->instret);
}

void capture_end_sample(capture_result_t *r)
{
    csr_write_imm(CSR_MPERFCTL, 1);
    r->instret = rdinstret64() - r->instret;
    r->hpm[0] = csr_read_imm(0xB03) - r->hpm[0];
    r->hpm[1] = csr_read_imm(0xB04) - r->hpm[1];
    r->hpm[2] = csr_read_imm(0xB05) - r->hpm[2];
    r->hpm[3] = csr_read_imm(0xB06) - r->hpm[3];
    r->hpm[4] = csr_read_imm(0xB07) - r->hpm[4];
    r->hpm[5] = csr_read_imm(0xB08) - r->hpm[5];
}

void capture_end_read(capture_result_t *r)
{
    for (unsigned i = 0; i < capture_counter_count; ++i) {
        csr_write_imm(CSR_MPERFSEL, i);
        r->pc[i] = tomasulo_profile_read_selected_counter64() - r->pc[i];
    }
}

void capture_end(capture_result_t *r)
{
    capture_end_sample(r);
    capture_end_read(r);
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
    for (uint32_t i = 0; i < words; i += 4) {
        a += p[i];
        b += p[i + 1];
        c += p[i + 2];
        d += p[i + 3];
    }
    return a + b + c + d;
}

__attribute__((noipa)) uint64_t capture_stride(volatile uint64_t *p,
                                               uint32_t bytes,
                                               uint32_t stride)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    unsigned step = stride / 8;
    for (uint32_t i = 0; i < bytes / 8; i += 4 * step) {
        a += p[i];
        b += p[i + step];
        c += p[i + 2 * step];
        d += p[i + 3 * step];
    }
    return a + b + c + d;
}

__attribute__((noipa)) void
capture_copy(volatile uint64_t *dst, volatile uint64_t *src, uint32_t words)
{
    for (uint32_t i = 0; i < words; i += 4) {
        uint64_t a = src[i], b = src[i + 1], c = src[i + 2], d = src[i + 3];
        dst[i] = a;
        dst[i + 1] = b;
        dst[i + 2] = c;
        dst[i + 3] = d;
    }
}

__attribute__((noipa)) void capture_write(volatile uint64_t *p, uint32_t words)
{
    for (uint32_t i = 0; i < words; i += 4) {
        p[i] = i;
        p[i + 1] = i;
        p[i + 2] = i;
        p[i + 3] = i;
    }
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
    volatile uint64_t *p = (volatile uint64_t *) base;
    for (unsigned i = 0; i < bytes / 8; ++i)
        p[i] = (base + 8 * i) ^ CAPTURE_PATTERN;
}

unsigned capture_check(uintptr_t dst, uintptr_t src, uint32_t bytes, unsigned copy)
{
    volatile uint64_t *p = (volatile uint64_t *) dst;
    for (unsigned i = 0; i < bytes / 8; ++i) {
        uint64_t expected = copy ? ((src + 8 * i) ^ CAPTURE_PATTERN) : (i & ~3u);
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
    __asm__ volatile("fence rw,rw" ::: "memory");
}
