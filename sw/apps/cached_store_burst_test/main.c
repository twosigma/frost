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


#include <stdint.h>

#include "csr.h"
#include "uart.h"

#define cells ((volatile uint64_t *) (uintptr_t) 0x81080000)
#define CELLS_PER_PAGE (4096 / sizeof(uint64_t))

static volatile uint64_t traps, bad_trap;
extern const char burst_ecall[];

__attribute__((interrupt("machine"), aligned(4))) static void store_trap(void)
{
    uintptr_t pc = csr_read(mepc);
    if (csr_read(mcause) != EXC_ECALL_M || pc != (uintptr_t) burst_ecall)
        bad_trap = 1;
    traps++;
    csr_write(mepc, pc + 4);
}

/* Each burst has a different low byte. Tag the destination in the next byte
 * and the iteration in the top byte, outside the subword stores. */
static uint64_t merged_word(uint64_t v)
{
    return v | ((v & 0xff) << 8) | ((v & 0xffff) << 16);
}

static int mismatch(uint64_t first, uint64_t v, uint64_t last)
{
    int fail = cells[0] != first;
    fail |= cells[1] != (v | 0x100);
    fail |= cells[4] != (v | 0x400);
    fail |= cells[5] != (last | 0x500);
    return fail;
}

/* Keep a single labelled ECALL and its two-word fetch window on the burst's
 * line. The last store needs ownership of a fresh line each time. */
__attribute__((noipa)) static void trap_burst(volatile uint64_t *cold, uint64_t v)
{
    __asm__ volatile(".balign 32\n"
                     "sd %[v], 0(%[p])\n"
                     "sd %[b], 8(%[p])\n"
                     "sd %[c], 32(%[p])\n"
                     "sd %[d], 40(%[p])\n"
                     "sd %[e], 0(%[cold])\n"
                     "burst_ecall: ecall\n"
                     :
                     : [p] "r"(cells),
                       [cold] "r"(cold),
                       [v] "r"(v),
                       [b] "r"(v | 0x100),
                       [c] "r"(v | 0x400),
                       [d] "r"(v | 0x500),
                       [e] "r"(v | 0x600)
                     : "memory");
}

int main(void)
{
    csr_write(mtvec, (uintptr_t) store_trap);
    traps = bad_trap = 0;
    for (unsigned i = 0; i < 64; i++)
        cells[i] = i;
    __asm__ volatile("fence rw, rw" ::: "memory");
    int fail = 0;
    for (unsigned i = 0; i < 64; i++)
        fail |= cells[i] != i;
    for (uint64_t i = 1; i <= 16; i++) {
        uint64_t v = (i << 56) | (i - 1) * 8 | 1;
        uint64_t merged;
        __asm__ volatile("sd %[v], 0(%[p])\n"
                         "sb %[v], 1(%[p])\n"
                         "sh %[v], 2(%[p])\n"
                         "ld %[r], 0(%[p])\n"
                         : [r] "=r"(merged)
                         : [p] "r"(cells), [v] "r"(v)
                         : "memory");
        fail |= merged != merged_word(v);
        /* FENCE.I drains stores to both sectors. */
        v++;
        __asm__ volatile(
            "sd %[v], 0(%[p])\n"
            "sd %[b], 8(%[p])\n"
            "sd %[c], 32(%[p])\n"
            "sd %[d], 40(%[p])\n"
            "sb %[v], 1(%[p])\n"
            "sh %[v], 2(%[p])\n"
            "fence.i\n"
            :
            : [p] "r"(cells), [v] "r"(v), [b] "r"(v | 0x100), [c] "r"(v | 0x400), [d] "r"(v | 0x500)
            : "memory");
        fail |= mismatch(merged_word(v), v, v);

        volatile uint64_t *cold = cells + i * CELLS_PER_PAGE;
        uint64_t ecall_word = ++v;
        trap_burst(cold, v);
        fail |= traps != i;
        fail |= mismatch(v, v, v);
        fail |= *cold != (v | 0x600);

        /* A successful SC changes the LR value. Neither atomic burst
         * rewrites the fourth word of the ECALL burst. */
        v++;
        uint64_t old, status, replacement = v | 0x800;
        __asm__ volatile("sd %[v], 0(%[p])\n"
                         "sd %[b], 8(%[p])\n"
                         "sd %[c], 32(%[p])\n"
                         "lr.d %[old], (%[p])\n"
                         "sc.d %[status], %[new], (%[p])\n"
                         : [old] "=&r"(old), [status] "=&r"(status)
                         : [p] "r"(cells),
                           [v] "r"(v),
                           [b] "r"(v | 0x100),
                           [c] "r"(v | 0x400),
                           [new] "r"(replacement)
                         : "memory");
        fail |= old != v || status != 0;
        fail |= mismatch(replacement, v, ecall_word);

        v++;
        __asm__ volatile("sd %[v], 0(%[p])\n"
                         "sd %[b], 8(%[p])\n"
                         "sd %[c], 32(%[p])\n"
                         "amoadd.d %[old], %[v], (%[p])\n"
                         : [old] "=&r"(old)
                         : [p] "r"(cells), [v] "r"(v), [b] "r"(v | 0x100), [c] "r"(v | 0x400)
                         : "memory");
        fail |= old != v;
        fail |= mismatch(2 * v, v, ecall_word);
    }
    fail |= traps != 16 || bad_trap;
    uart_puts(fail ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
    return 0;
}
