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

/* Fill the fetch queue at the end of a page whose next page is in the other
 * memory tier.
 *
 * S-mode code runs from the last word of one 4 KiB page into the next. One page
 * is in low BRAM and the other in cached DDR, so two fetch providers supply the
 * last window's two words. In every iteration dependent divides hold the back
 * end, a run of adds fills the queue, and a predicted branch goes to the page's
 * last word or two words before it. The number of adds moves the point at which
 * the full queue stops fetch across the page end.
 *
 * The page tables stay fixed, interrupts stay off and only the final ecall
 * traps, so nothing restarts fetch if it stops for good. */
#include <stdint.h>

#include "csr.h"
#include "trap.h"
#include "uart.h"

#define ADDS_MIN 28u
#define ADDS_MAX 33u
#define ITERATIONS 4ul

#define BRAM_TAIL_PA 0x00010000ul
#define BRAM_HEAD_PA 0x00014000ul
#define DDR_TAIL_PA 0x80022000ul
#define DDR_HEAD_PA 0x80024000ul
#define DDR_START_PA 0x80026000ul
#define PT_ROOT 0x80030000ul
#define PT_L1 0x80031000ul
#define PT_L0 0x80032000ul

/* Each direction has a tail page followed by a head page. */
#define TAIL_VA(direction) (0x40000000ul + (direction) * 0x2000ul)
#define START_VA 0x40004000ul
#define ECALL_OFFSET 0x102cul

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_X (1ul << 3)
#define PTE_A (1ul << 6)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define CODE_PAGE(pa) (PTE_PPN(pa) | PTE_V | PTE_R | PTE_X | PTE_A)
#define SATP_SV39 (8ul << 60)

extern const uint32_t start_code[], start_code_end[];
extern const uint32_t tail_code[], last_word_run_end[], early_word_run_end[];
extern const uint32_t head_code[], head_code_end[];

static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tail_adds;
static volatile unsigned long g_last_words;
static volatile unsigned long g_head_adds;

__attribute__((naked, aligned(4))) static void fetch_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n"
                     "sd   t0, 0(t1)\n"
                     "la   t1, g_tail_adds\n"
                     "sd   t5, 0(t1)\n"
                     "la   t1, g_last_words\n"
                     "sd   t6, 0(t1)\n"
                     "la   t1, g_head_adds\n"
                     "sd   a3, 0(t1)\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

static void run_supervisor(unsigned long entry_va)
{
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tail_adds = ~0ul;
    g_last_words = ~0ul;
    g_head_adds = ~0ul;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n"
                     "li   t0, 0x800\n"
                     "csrs mstatus, t0\n"
                     "csrw mepc, %0\n"
                     "mv   a0, %1\n"
                     "mv   a2, %0\n"
                     "li   a1, %2\n"
                     "li   t2, 1\n"
                     "slli t2, t2, 62\n"
                     "addi t2, t2, -1\n"
                     "li   t4, 1\n"
                     "li   t5, 0\n"
                     "li   t6, 0\n"
                     "li   a3, 0\n"
                     "mret\n"
                     "1:\n"
                     :
                     : "r"(START_VA), "r"(entry_va), "i"(ITERATIONS)
                     : "t0", "t1", "t2", "t3", "t4", "t5", "t6", "a0", "a1", "a2", "a3", "memory");
}

/* Run the loop with `adds` adds before the branch that ends at run_end. The
 * branch skips all but extra_adds of the adds that follow it. */
static int
run_case(unsigned long tail_va, const uint32_t *run_end, unsigned adds, unsigned extra_adds)
{
    unsigned long branch_va = tail_va + ((unsigned long) run_end & 0xffful) - 4ul;

    run_supervisor(branch_va - 4ul * adds);
    return g_cause == 9ul && g_epc == tail_va + ECALL_OFFSET &&
           g_tail_adds == (adds + extra_adds) * ITERATIONS && g_last_words == ITERATIONS &&
           g_head_adds == 8ul * ITERATIONS;
}

static void copy_code(unsigned long to, const uint32_t *from, const uint32_t *end)
{
    volatile uint32_t *word = (volatile uint32_t *) to;

    while (from != end) {
        *word++ = *from++;
    }
}

int main(void)
{
    static const char *const names[2] = {"BRAM to DDR", "DDR to BRAM"};
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    volatile unsigned long *l0 = (volatile unsigned long *) PT_L0;
    unsigned wrong = 0;

    set_trap_handler(&fetch_trap_handler);
    csr_write(medeleg, 0);

    for (unsigned i = 0; i < 512; ++i) {
        root[i] = 0;
        l1[i] = 0;
        l0[i] = 0;
    }
    copy_code(DDR_TAIL_PA + 0xc00ul, tail_code, tail_code + 256);
    copy_code(DDR_HEAD_PA, head_code, head_code_end);
    copy_code(DDR_START_PA, start_code, start_code_end);

    root[1] = PTE_PPN(PT_L1) | PTE_V;
    l1[0] = PTE_PPN(PT_L0) | PTE_V;
    l0[0] = CODE_PAGE(BRAM_TAIL_PA);
    l0[1] = CODE_PAGE(DDR_HEAD_PA);
    l0[2] = CODE_PAGE(DDR_TAIL_PA);
    l0[3] = CODE_PAGE(BRAM_HEAD_PA);
    l0[4] = CODE_PAGE(DDR_START_PA);

    __asm__ volatile("fence rw,rw\nfence.i\nsfence.vma" ::: "memory");
    __asm__ volatile("csrw satp, %0\nsfence.vma" : : "r"(SATP_SV39 | (PT_ROOT >> 12)) : "memory");

    for (unsigned direction = 0; direction < 2; ++direction) {
        for (unsigned adds = ADDS_MIN; adds <= ADDS_MAX; ++adds) {
            wrong += !run_case(TAIL_VA(direction), last_word_run_end, adds, 0);
            wrong += !run_case(TAIL_VA(direction), early_word_run_end, adds, 2);
        }
        uart_printf("%s: %u wrong\n", names[direction], wrong);
    }

    __asm__ volatile("csrw satp, zero\nsfence.vma" ::: "memory");
    uart_printf(wrong ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
}
