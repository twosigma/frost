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
 * MRET/store-drain deadlock regression.
 *
 * An MRET at the ROB head must wait for committed stores to drain, then
 * return. o_mret_start must be able to rise in SERIAL_MRET_EXEC; a pulse
 * only on entry would leave an MRET stuck if stores were still draining.
 *
 * Cached-DDR stores keep the drain active longer than low-BRAM stores.
 * MRET follows the youngest store. Count visits to its return target and
 * check all four words. The simulator also checks the wait at the ROB head
 * and the first instruction retired after each return.
 *
 * The registry selects a small L2 and slow DDR to lengthen the drain:
 *   ./scripts/frost.py cocotb mret_drain_deadlock
 */

#include <stdint.h>

#include "trap.h"

/* Keep all four lines cold in L1D and different from the final store data.
 * Clearing a .bss buffer in crt0 would warm the lines. */
__attribute__((section(".ddr_data"), aligned(64))) static volatile uint32_t g_ddr_buf[256] = {
    [0] = 1, [16] = 1, [32] = 1, [48] = 1};
/* A link-time data relocation reaches DDR where LP64 PCREL_HI20 cannot;
 * volatile prevents -O3 from folding it back. */
static volatile uint32_t *volatile g_ddr_buf_p = &g_ddr_buf[0];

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

/*
 * No trap is expected: interrupts are disabled and accesses are legal.
 * Emit 'T' repeatedly on an unexpected trap. Naked for direct trap entry.
 */
__attribute__((naked, aligned(4))) static void trap_canary(void)
{
    __asm__ volatile("li   t0, 0x40000000\n" /* UART_TX */
                     "li   t1, 'T'\n"
                     "1:\n"
                     "sb   t1, 0(t0)\n"
                     "j    1b\n");
}

/*
 * Store to distinct cached-DDR lines, then MRET to the counter, `iters`
 * times. The test requires stores to remain draining when MRET reaches the
 * ROB head, so MRET waits with sq_committed_empty low.
 *
 * a0 is the DDR buffer base; a1 is the iteration count. Naked because MRET
 * controls the loop. Return the number of visits in a0, or UINT32_MAX on
 * fall-through. Only caller-saved temporaries are used and ra stays intact.
 */
__attribute__((naked)) static uint32_t mret_drain_loop(volatile uint32_t *ddr
                                                       __attribute__((unused)),
                                                       uint32_t iters __attribute__((unused)))
{
    __asm__ volatile(
        /* Set mepc once. Only MRET enters at drain_resume. */
        "la   t1, drain_resume\n"
        "csrw mepc, t1\n"
        "li   t2, 0x1800\n" /* mstatus.MPP = M (0b11 << 11) mask */
        "li   t0, 0\n"
        "j    1f\n" /* Initial entry must skip the return counter. */
        "drain_resume:\n"
        "addi t0, t0, 1\n"
        "1:\n"
        "beqz a1, 2f\n"
        "addi a1, a1, -1\n"
        /* MRET resets MPP to U. Restore MPP=M before the stores so MRET can
         * immediately follow the youngest store. */
        "csrs mstatus, t2\n"
        /* Use distinct 32-byte lines, 64 bytes apart. Keep the drain active
         * until MRET reaches the head without filling the store queue. */
        "sw   a1, 0(a0)\n"
        "sw   a1, 64(a0)\n"
        "sw   a1, 128(a0)\n"
        "sw   a1, 192(a0)\n"
        "drain_mret:\n"
        "mret\n"
        "li   a0, -1\n" /* Fall-through always fails, even on the last iteration. */
        "ret\n"
        "2:\n"
        "mv   a0, t0\n"
        "ret\n" ::
            : "t0", "t1", "t2", "a0", "a1", "memory");
}

int main(void)
{
    uart_puts("\r\n=== MRET drain-deadlock repro ===\r\n");

    set_trap_handler(&trap_canary);

    /* Disable interrupts to isolate the MRET/store-drain handshake. */
    (void) disable_interrupts();

    uart_puts("running MRET/drain loop...\r\n");
    volatile uint32_t *ddr = g_ddr_buf_p;
    uint32_t returns = mret_drain_loop(ddr, 16u);
    /* The countdown writes 15 through 0 to each line. */
    uint32_t store_or = ddr[0] | ddr[16] | ddr[32] | ddr[48];
    uart_puts("MRET returns=");
    uart_hex(returns);
    uart_puts(" store_or=");
    uart_hex(store_or);
    uart_puts(returns == 16u && store_or == 0 ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
