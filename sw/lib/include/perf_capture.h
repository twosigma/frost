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

/* Shared scalar kernels and counter windows for memory-service captures. */
#ifndef PERF_CAPTURE_H
#define PERF_CAPTURE_H

#include <stdint.h>

#include "csr.h"
#include "tomasulo_profile.h"
#include "uart.h"

#define CAPTURE_MAX_COUNTERS 256u
#define CAPTURE_PATTERN UINT64_C(0x5a5a5a5a5a5a5a5a)
#define CAPTURE_SEED 0x13579bdu

typedef struct {
    uint64_t cycles, instret, hpm[6], pc[CAPTURE_MAX_COUNTERS];
    uint64_t isr_cycles;
    uint32_t dma_lines, dma_busy_end, refused_starts;
} capture_result_t;

extern volatile uint64_t capture_sink;
extern uint32_t capture_counter_count;
/* Return zero and report failure unless the complete counter bank is present. */
int capture_init(void);
void capture_prepare(capture_result_t *result);
void capture_begin(capture_result_t *result);
void capture_end(capture_result_t *result);
void capture_end_sample(capture_result_t *result);
void capture_end_read(capture_result_t *result);
void capture_print(const char *name, uint32_t bytes, uint32_t moved, const capture_result_t *r);
void pair_window_begin(void);
void pair_window_end(void);
/* Aligned dword buffers. Word counts may include a short final group.
 * Byte lengths and positive strides must be multiples of eight.
 * Writes store each group's first address in up to four consecutive words. */
uint64_t capture_read(volatile uint64_t *p, uint32_t words);
uint64_t capture_stride(volatile uint64_t *p, uint32_t bytes, uint32_t stride);
void capture_copy(volatile uint64_t *dst, volatile uint64_t *src, uint32_t words);
void capture_write(volatile uint64_t *dst, uint32_t words);
uint32_t capture_chase(volatile uint64_t *p, uint32_t words, uint32_t hops);
void capture_pattern(uintptr_t base, uint32_t bytes);
unsigned capture_check(uintptr_t dst, uintptr_t src, uint32_t bytes, unsigned copy);
void capture_prime(unsigned dirty, unsigned shift);
void capture_quiesce(void);
void capture_quiescent(void);

static inline uint32_t capture_random(uint32_t x)
{
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    return x;
}

static inline uintptr_t capture_address(uintptr_t address, unsigned shift)
{
    return UINT64_C(0x80000000) + ((address - UINT64_C(0x80000000)) >> shift);
}
#endif
