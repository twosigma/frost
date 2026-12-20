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
 * cbo.zero writes its 64-byte block as two 32-byte records in the L1D's
 * store buffer; the upper record (the twin) waits for a free record while
 * the buffer is full. Until it is recorded, no load of either sector may
 * reach the L1D. Here three cold stores fill the buffer ahead of the
 * cbo.zero, and a load of the upper sector follows it after a delay that
 * sweeps the twin's wait, so the load is staged, and probes the store
 * queue, while the twin waits. Check the timed load, the entire block,
 * its two neighbors and all three stores. The L1D's assertions check the
 * order in assertion builds.
 */

#include <stdint.h>

#include "uart.h"

#define PATTERN 0x5A5A3C3CF00F4321ul
#define GUARD_LO 0xCAFEBABE11223344ul
#define GUARD_HI 0xFEEDFACE55667788ul
#define STORE_PAT 0x89ABCDEF01234567ul
/* Untouched cached DDR, apart from the program's own sections. */
#define BLOCKS 0x83000000ul
#define STORES 0x83400000ul
#define CASES 24

static int check(unsigned long k, const char *what, int index, uint64_t got, uint64_t want)
{
    if (got == want)
        return 1;
    uart_printf(
        "[FAIL] case %lu: %s[%d] read %016lx, expected %016lx\n", k, what, index, got, want);
    return 0;
}

int main(void)
{
    int ok = 1;
    for (unsigned long k = 0; k < CASES; k++) {
        volatile uint64_t *block = (volatile uint64_t *) (BLOCKS + k * 0x1000ul);
        volatile uint64_t *sptr = (volatile uint64_t *) (STORES + k * 0x1000ul);
        unsigned long iters = 4 + 4 * k;
        uint64_t got;
        block[-1] = GUARD_LO;
        block[8] = GUARD_HI;
        for (int j = 0; j < 8; j++)
            block[j] = PATTERN ^ j;
        /* Leave known data behind even on a reset rerun, then evict the
         * seeded lines so the three stores still start cold. */
        for (int j = 0; j < 3; j++)
            sptr[8 * j] = 0x1111222233334444ul;
        __asm__ volatile("fence rw, rw" ::: "memory");
        for (int j = 0; j < 3; j++)
            __asm__ volatile(".insn i 0x0F, 2, x0, %0, 2"
                             :
                             : "r"(&sptr[8 * j])
                             : "memory"); /* cbo.flush */

        /* Prepare all operands before the fence. Keep the stores and zero adjacent. */
        uint64_t v0 = STORE_PAT + k * 3;
        uint64_t v1 = v0 + 1;
        uint64_t v2 = v0 + 2;
        __asm__ volatile(
            "fence rw, rw\n"
            "ld t0, 32(%[b])\n"
            "fence rw, rw\n"
            "sd %[v0], 0(%[s])\n"
            "sd %[v1], 64(%[s])\n"
            "sd %[v2], 128(%[s])\n"
            ".insn i 0x0F, 2, x0, %[b], 4\n" /* cbo.zero (%[b]) */
            "mv t1, %[n]\n"
            "1: addi t1, t1, -1\n"
            "bnez t1, 1b\n"
            "ld %[g], 32(%[b])\n"
            : [g] "=&r"(got)
            :
            [b] "r"(block), [s] "r"(sptr), [n] "r"(iters), [v0] "r"(v0), [v1] "r"(v1), [v2] "r"(v2)
            : "t0", "t1", "memory");
        ok &= check(k, "timed load", 4, got, 0);
        for (int j = 0; j < 8; j++)
            ok &= check(k, "block", j, block[j], 0);
        ok &= check(k, "block", -1, block[-1], GUARD_LO);
        ok &= check(k, "block", 8, block[8], GUARD_HI);
        for (int j = 0; j < 3; j++)
            ok &= check(k, "store", 8 * j, sptr[8 * j], STORE_PAT + k * 3 + j);
    }
    uart_puts(ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
}
