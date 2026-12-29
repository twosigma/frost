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
 * Second code placements of ddr_bench's seq_read and record_read loops,
 * compiled after ddr_bench.c so every original kernel keeps its address.
 * With default optimization, each repeated hot loop starts 16 bytes away
 * from its original entry modulo 32.
 */

#include <stdint.h>

#define RANDOM_SPAN_RECORDS (64u << 10) /* 4 MiB of 64-byte records */

static inline uint32_t xorshift32(uint32_t x)
{
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    return x;
}

/* In the optimized build, seq_read's loop starts at 0x1c mod 32 (0x0c
 * prologue); aligning entry to 0x00 mod 32 shifts the loop by 16 bytes
 * modulo 32 (to 0x0c mod 32). */
__attribute__((noipa, aligned(32))) uint64_t seq_read_shift16(volatile uint64_t *p, uint32_t words)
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

/* In the optimized build, record_read's loop starts at 0x10 mod 32 (0xa6
 * prologue); starting at 0x1a mod 32 (13 compressed nops after a 32-byte
 * boundary) shifts the loop by 16 bytes modulo 32 (to 0x00 mod 32). */
__asm__(".pushsection .text.record_read_shift16,\"ax\",@progbits\n"
        ".balign 32\n"
        ".rept 13\n"
        ".half 0x0001\n"
        ".endr\n"
        ".popsection\n");
__attribute__((noipa)) uint64_t record_read_shift16(volatile uint64_t *p, uint32_t reads)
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
