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

/* Exercise Sv39 instruction fetch across BRAM and DDR pages in both
 * directions, including same-page loops and same-tier controls. */
#include <stdint.h>

#include "csr.h"
#include "trap.h"
#include "uart.h"

#define DDR_CTRL0_PA 0x80022000ul
#define DDR_PAGE1_PA 0x80024000ul
#define DDR_TRAMP_PA 0x80026000ul
#define DDR_SPAN_PA 0x80028000ul
#define DDR_COMPACT_PA 0x8002a000ul
#define DDR_EXIT_PA 0x8002c000ul
#define PT_ROOT 0x80030000ul
#define PT_L1 0x80031000ul
#define PT_L0 0x80032000ul

#define SPLIT_VA 0x40000ffeul
#define BRAM_CTRL_VA 0x40002ffeul
#define DDR_CTRL_VA 0x40004ffeul
#define REVERSE_VA 0x40008ffeul
#define TRAMP_VA_BASE 0x40006000ul
#define LOOP_VA 0x4000aff4ul

extern const uint32_t span_loop[3], compact_loop[3];

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_X (1ul << 3)
#define PTE_A (1ul << 6)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)
#define SATP_SV39 (8ul << 60)

static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
static volatile unsigned long g_x1;

__attribute__((naked, aligned(4))) static void fetch_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n"
                     "sd   t0, 0(t1)\n"
                     "la   t1, g_x1\n"
                     "sd   ra, 0(t1)\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

static void run_protected(unsigned long tramp_va, unsigned long target_va)
{
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tval = ~0ul;
    g_x1 = ~0ul;
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n"
                     "li   t0, 0x800\n"
                     "csrs mstatus, t0\n"
                     "csrw mepc, %0\n"
                     "mv   a0, %1\n"
                     "li   a1, 8\n"
                     "li   ra, 0\n"
                     "mret\n"
                     "1:\n"
                     :
                     : "r"(tramp_va), "r"(target_va)
                     : "t0", "t1", "a0", "a1", "ra", "memory");
}

int main(void)
{
    volatile unsigned long *root = (volatile unsigned long *) PT_ROOT;
    volatile unsigned long *l1 = (volatile unsigned long *) PT_L1;
    volatile unsigned long *l0 = (volatile unsigned long *) PT_L0;
    volatile uint32_t *ddr_ctrl0 = (volatile uint32_t *) (DDR_CTRL0_PA + 0xffcul);
    volatile uint32_t *ddr_page1 = (volatile uint32_t *) DDR_PAGE1_PA;
    volatile uint32_t *ddr_tramp = (volatile uint32_t *) DDR_TRAMP_PA;

    set_trap_handler(&fetch_trap_handler);
    csr_write(medeleg, 0);

    for (unsigned i = 0; i < 512; ++i) {
        root[i] = 0;
        l1[i] = 0;
        l0[i] = 0;
    }

    ddr_ctrl0[0] = 0x00930001u; /* [31:16]=0x0093 at 0x80022ffe, [15:0]=c.nop */
    ddr_page1[0] = 0x00010010u; /* [15:0]=0x0010 at 0x80024000, [31:16]=c.nop */
    ddr_page1[1] = 0x00000073u; /* ecall at 0x80024004 */
    /* Separate non-call JALR x0,0(a0) trampolines clear realignment protection. */
    for (unsigned i = 0; i < 8; ++i) {
        ddr_tramp[2 * i] = 0x00050067u;
    }
    for (unsigned i = 0; i < 3; ++i) {
        ((volatile uint32_t *) (DDR_SPAN_PA + 0xff4))[i] = span_loop[i];
        ((volatile uint32_t *) (DDR_COMPACT_PA + 0xff4))[i] = compact_loop[i];
    }
    *(volatile uint32_t *) DDR_EXIT_PA = 0x00000073u; /* ecall */

    root[1] = PTE_PPN(PT_L1) | PTE_V;
    l1[0] = PTE_PPN(PT_L0) | PTE_V;
    l0[0] = PTE_PPN(0x10000ul) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[1] = PTE_PPN(DDR_PAGE1_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[2] = PTE_PPN(0x12000ul) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[3] = PTE_PPN(0x14000ul) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[4] = PTE_PPN(DDR_CTRL0_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[5] = PTE_PPN(DDR_PAGE1_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[6] = PTE_PPN(DDR_TRAMP_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[8] = l0[4];
    l0[9] = l0[3];
    l0[10] = PTE_PPN(span_loop) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[11] = PTE_PPN(DDR_EXIT_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[12] = PTE_PPN(DDR_SPAN_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[13] = PTE_PPN(0x16000ul) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[14] = PTE_PPN(compact_loop) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[15] = l0[11];
    l0[16] = PTE_PPN(DDR_COMPACT_PA) | PTE_V | PTE_R | PTE_X | PTE_A;
    l0[17] = l0[13];

    __asm__ volatile("fence rw,rw\nfence.i\nsfence.vma" ::: "memory");
    __asm__ volatile("csrw satp, %0\nsfence.vma" : : "r"(SATP_SV39 | (PT_ROOT >> 12)) : "memory");

    int ctrl_ok = 1;
    run_protected(TRAMP_VA_BASE + 0x00ul, BRAM_CTRL_VA);
    uart_printf("CTRL_BRAM cause=%lu epc=%lx tval=%lx x1=%lu\n", g_cause, g_epc, g_tval, g_x1);
    ctrl_ok &= (g_cause == 9ul) && (g_epc == BRAM_CTRL_VA + 6ul) && (g_x1 == 1ul);

    run_protected(TRAMP_VA_BASE + 0x08ul, DDR_CTRL_VA);
    uart_printf("CTRL_DDR cause=%lu epc=%lx tval=%lx x1=%lu\n", g_cause, g_epc, g_tval, g_x1);
    ctrl_ok &= (g_cause == 9ul) && (g_epc == DDR_CTRL_VA + 6ul) && (g_x1 == 1ul);

    /* Discard the controls' resident lines so each split must fetch both words. */
    __asm__ volatile("fence.i" ::: "memory");
    run_protected(TRAMP_VA_BASE + 0x10ul, SPLIT_VA);
    uart_printf(
        "SPLIT_BRAM_TO_DDR cause=%lu epc=%lx tval=%lx x1=%lu\n", g_cause, g_epc, g_tval, g_x1);
    int split_ok = (g_cause == 9ul) && (g_epc == SPLIT_VA + 6ul) && (g_x1 == 1ul);

    __asm__ volatile("fence.i" ::: "memory");
    run_protected(TRAMP_VA_BASE + 0x18ul, REVERSE_VA);
    uart_printf(
        "SPLIT_DDR_TO_BRAM cause=%lu epc=%lx tval=%lx x1=%lu\n", g_cause, g_epc, g_tval, g_x1);
    split_ok &= (g_cause == 9ul) && (g_epc == REVERSE_VA + 6ul) && (g_x1 == 1ul);

    /* One entry per loop. Keep both lines hot across all eight iterations. */
    for (unsigned i = 0; i < 4; ++i) {
        unsigned long entry = LOOP_VA + i * 0x2000ul;
        run_protected(TRAMP_VA_BASE + 0x20ul + i * 8ul, entry);
        uart_printf(
            "LOOP %lx cause=%lu epc=%lx tval=%lx x1=%lu\n", entry, g_cause, g_epc, g_tval, g_x1);
        split_ok &= (g_cause == 9ul) && (g_epc == entry + 12ul) && (g_x1 == 8ul);
    }

    __asm__ volatile("csrw satp, zero\nsfence.vma" ::: "memory");
    uart_printf((ctrl_ok && split_ok) ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
}
