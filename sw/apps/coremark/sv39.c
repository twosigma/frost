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

#include "uart.h"

#include <stdint.h>

/* One leaf table covers the first 2 MiB of DDR. The port also uses the
 * first page of the UART window. All other root entries stay invalid. */
#define PAGE_SIZE 4096UL
#define ENTRIES 512
#define DDR_BASE 0x80000000UL
#define UART_BASE 0x40000000UL
#define PTE_V 1UL
#define PTE_RWXUAD 0xDEUL

typedef uint64_t page_table[ENTRIES];
static _Alignas(PAGE_SIZE) page_table root, ddr_middle, ddr_pages, uart_middle, uart_page;

/* With translation off this page reads as zero. With translation on it
 * aliases the root page table, so user mode can check a known entry. */
static _Alignas(PAGE_SIZE) volatile page_table probe;

extern char _stack_top[];
extern void __real_main(void);

static uint64_t entry(uintptr_t address)
{
    return (address >> 12 << 10) | PTE_V;
}

/* No trap resumes. Machine mode can use the same physical stack and UART
 * even when the fault is in the translation of one of those addresses. */
static __attribute__((aligned(4), noreturn)) void trap(void)
{
    unsigned long cause, pc, value;
    __asm__ volatile("csrr %0, mcause" : "=r"(cause));
    __asm__ volatile("csrr %0, mepc" : "=r"(pc));
    __asm__ volatile("csrr %0, mtval" : "=r"(value));
    uart_printf("\nSv39 trap mcause=%lx mepc=%lx mtval=%lx\n<<FAIL>>\n", cause, pc, value);
    for (;;) {
    }
}

static __attribute__((noreturn)) void run_user(void)
{
    if (probe[DDR_BASE >> 30] != entry((uintptr_t) ddr_middle)) {
        uart_puts("Sv39 translation check failed\n<<FAIL>>\n");
        for (;;) {
        }
    }
    __real_main();
    for (;;) {
    }
}

/* crt0 calls this entry through --wrap=main after clearing BSS. */
void __wrap_main(void)
{
    __asm__ volatile("csrw mtvec, %0" : : "r"(trap));
    uintptr_t top = (uintptr_t) _stack_top;
    if (top <= DDR_BASE || top > DDR_BASE + ENTRIES * PAGE_SIZE) {
        uart_puts("Stack outside Sv39 DDR map\n<<FAIL>>\n");
        for (;;) {
        }
    }

    root[DDR_BASE >> 30] = entry((uintptr_t) ddr_middle);
    ddr_middle[0] = entry((uintptr_t) ddr_pages);
    for (unsigned i = 0; i < ENTRIES; ++i)
        ddr_pages[i] = entry(DDR_BASE + i * PAGE_SIZE) | PTE_RWXUAD;

    ddr_pages[((uintptr_t) probe - DDR_BASE) / PAGE_SIZE] =
        entry((uintptr_t) root) | 0x52; /* R U A */

    root[UART_BASE >> 30] = entry((uintptr_t) uart_middle);
    uart_middle[0] = entry((uintptr_t) uart_page);
    uart_page[0] = entry(UART_BASE) | 0xD6; /* R W U A D */

    /* Permit rdcycle in U mode. Clear MPP and enable floating point. */
    uint64_t satp = (8UL << 60) | ((uintptr_t) root >> 12);
    __asm__ volatile("csrw medeleg, zero\n"
                     "csrw mideleg, zero\n"
                     "csrwi mcounteren, 1\n"
                     "csrwi scounteren, 1\n"
                     "csrc mstatus, %0\n"
                     "csrs mstatus, %1\n"
                     "csrw mepc, %2\n"
                     "fence rw, rw\n"
                     "csrw satp, %3\n"
                     "sfence.vma\n"
                     "mret"
                     :
                     : "r"(0x1800UL), "r"(0x6000UL), "r"(run_user), "r"(satp)
                     : "memory");
    __builtin_unreachable();
}
