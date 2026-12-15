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
 * Short-MIE-window lost-interrupt test.
 *
 * An interrupt that becomes eligible at the boundary after
 * `csrsi mstatus, 8` must be taken even though the next instruction,
 * `csrci mstatus, 8`, clears MIE again.
 *
 * Hold mtip pending with mtimecmp=0 and mie.MTIE=1, then pulse mstatus.MIE for
 * one instruction. Require exactly one timer trap with MPIE set and mepc
 * pointing at the adjacent clear.
 */

#include <stdint.h>

#include "trap.h"

static volatile uint32_t g_taken;
static volatile unsigned long g_cause, g_epc, g_status;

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

/* Acknowledge the timer by setting mtimecmp_hi to its maximum. */
__attribute__((interrupt("machine"), aligned(4))) static void timer_handler(void)
{
    g_cause = csr_read(mcause);
    g_epc = csr_read(mepc);
    g_status = csr_read(mstatus);
    g_taken++;
    MTIMECMP_HI = UINT32_MAX;
}

int main(void)
{
    uart_puts("\r\n=== short-MIE-window lost-interrupt test ===\r\n");
    disable_interrupts();
    set_trap_handler(&timer_handler);
    g_taken = 0;

    /* mtimecmp = 0 keeps the machine timer permanently pending. MTIE is on
     * and mstatus.MIE stays 0, so the interrupt is pending but masked. */
    MTIMECMP_HI = 0;
    MTIMECMP_LO = 0;
    enable_timer_interrupt(); /* mie.MTIE = 1 */

    for (unsigned int i = 0; i < 256 && !(csr_read(mip) & MIP_MTIP); i++) {
    }
    if (!(csr_read(mip) & MIP_MTIP) || !(csr_read(mie) & MIE_MTIE) ||
        (csr_read(mstatus) & MSTATUS_MIE)) {
        uart_puts("[FAIL] expected a pending, masked timer\r\n<<FAIL>>\r\n");
        for (;;) {
        }
    }

    unsigned long clear_pc;
    __asm__ volatile("la %0, 1f\n"
                     "csrsi mstatus, 8\n"
                     "1: csrci mstatus, 8\n"
                     : "=r"(clear_pc)
                     :
                     : "memory");

    disable_timer_interrupt();
    uart_puts("taken=");
    uart_hex(g_taken);
    uart_puts("\r\n");
    if (g_taken == 1u && g_cause == (MCAUSE_INTERRUPT_BIT | INT_MTI) && g_epc == clear_pc &&
        (g_status & MSTATUS_MPIE)) {
        uart_puts("<<PASS>>\r\n");
    } else {
        uart_puts("[FAIL] expected one timer trap at the MIE clear with MPIE set\r\n<<FAIL>>\r\n");
    }
    for (;;) {
    }
    return 0;
}
