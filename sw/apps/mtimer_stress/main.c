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
 * Machine-timer/MRET deadlock stress: frequent timer interrupts preempt an
 * M-mode loop, and the handler returns with MRET. Re-arming at
 * mtime + 512..575 sweeps timer phase across the loop and MRET. Require
 * delivery in the first and last quarters and check the loop result.
 */

#include <stdint.h>

#include "trap.h"

static void uart_putc(char c)
{
    UART_TX = (uint8_t) c;
}
static void uart_puts(const char *s)
{
    while (*s)
        uart_putc(*s++);
}
static void uart_hex(uint32_t v)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = 28; i >= 0; i -= 4)
        uart_putc(hex[(v >> i) & 0xF]);
}

volatile uint32_t g_irq;           /* timer-interrupt count (also drives the phase sweep) */
volatile uint32_t g_loop;          /* loop progress marker */
volatile uint32_t g_first, g_last; /* first nonzero and latest interrupted iteration */
static volatile uint32_t buf[64];

__attribute__((used, noreturn)) static void bad_trap(void)
{
    uart_puts("unexpected trap or MRET fall-through\r\n<<FAIL>>\r\n");
    for (;;) {
    }
}

/*
 * Re-arm for 512 + (g_irq & 0x3f) cycles, increment g_irq, and MRET. Trap entry
 * clears MIE and MRET restores it from MPIE. Only touched registers are saved.
 *
 * The period must exceed the trap round trip: a shorter one keeps the timer
 * overdue and starves main even though instructions keep retiring.
 */
__attribute__((naked, aligned(4))) static void mtimer_handler(void)
{
    __asm__ volatile("addi sp, sp, -32\n"
                     "sd   t0, 0(sp)\n"
                     "sd   t1, 8(sp)\n"
                     "sd   t2, 16(sp)\n"
                     "csrr t0, mcause\n"
                     "li   t1, 0x8000000000000007\n" /* RV64 machine timer interrupt */
                     "bne  t0, t1, bad_trap\n"
                     /* PC-relative la reaches DDR; RV64 lui sign-extends
                      * addresses in the 0x8xxx_xxxx range. */
                     "la   t0, g_irq\n"
                     "lw   t1, 0(t0)\n"
                     "andi t2, t1, 0x3f\n"
                     "addi t2, t2, 512\n" /* period = 512 + (g_irq & 0x3f) */
                     "addi t1, t1, 1\n"
                     "sw   t1, 0(t0)\n"      /* g_irq++ */
                     "li   t0, 0x40000010\n" /* MTIME_LO */
                     "lw   t1, 0(t0)\n"
                     "add  t1, t1, t2\n"
                     "li   t0, 0x40000018\n" /* MTIMECMP_LO (HI stays 0, set in main) */
                     "sw   t1, 0(t0)\n"
                     /* Ignore a tick before the loop has made progress. */
                     "lw   t1, g_loop\n"
                     "lw   t2, g_first\n"
                     "bnez t2, 1f\n"
                     "sw   t1, g_first, t0\n"
                     "1: sw t1, g_last, t0\n"
                     "ld   t0, 0(sp)\n"
                     "ld   t1, 8(sp)\n"
                     "ld   t2, 16(sp)\n"
                     "addi sp, sp, 32\n"
                     "timer_mret:\n"
                     "mret\n"
                     "j    bad_trap\n");
}

int main(void)
{
    uart_puts("\r\n=== mtimer MRET deadlock stress ===\r\n");
    set_trap_handler(&mtimer_handler);
    for (int i = 0; i < 64; i++)
        buf[i] = (uint32_t) i;

    /* The handler varies the timer period to sweep its phase. */
    MTIMECMP_HI = 0;
    MTIMECMP_LO = (uint32_t) rdmtime() + 40;
    enable_timer_interrupt(); /* mie.MTIE */
    enable_interrupts();      /* mstatus.MIE */

    /* Mix memory and ALU operations so interrupts see varied pipeline state. */
    uint32_t acc = 0;
    /* Labels let the simulator count the two retiring stores per iteration
     * even when the compiler unrolls this loop. */
    __asm__ volatile("timer_loop_begin:" ::: "memory");
    for (uint32_t i = 0; i < 20000u; i++) {
        g_loop = i;
        uint32_t k = i & 63u;
        acc += buf[k];
        acc ^= (acc << 1) | (acc >> 3);
        buf[k] = acc + i;
    }
    __asm__ volatile("timer_loop_end:" ::: "memory");

    disable_timer_interrupt();
    uint32_t loop = g_loop, irqs = g_irq, first = g_first, last = g_last;
    uart_puts("MTI loop=");
    uart_hex(loop);
    uart_puts(" irqs=");
    uart_hex(irqs);
    uart_puts(" first=");
    uart_hex(first);
    uart_puts(" last=");
    uart_hex(last);
    uart_puts(" acc=");
    uart_hex(acc);
    /* Offline reference with buf[k] = k and all arithmetic modulo 2^32. */
    int ok = irqs >= 2 && first > 0 && first < 5000 && last >= 15000 && last < 20000 &&
             loop == 19999 && acc == 0x16f3eb0au;
    uart_puts(ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
