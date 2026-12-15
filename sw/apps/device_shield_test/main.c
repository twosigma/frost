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
 * Device accesses behind cached stores, during and after the L2's reset sweep.
 *
 * With SIM_FAST_MAINT=0, the hardware's reset timing, the L2 clears one set
 * per cycle after reset (8192 sets for the default 2 MiB, 4-way L2) while
 * the program already runs from low BRAM. Stores to cached DDR wait in the
 * L1D store buffer until the sweep ends. A device store behind such stores
 * raises the device interrupt shield at the ROB head and waits several
 * thousand cycles for them before it launches; a device read behind a
 * second batch waits for their misses. The simulation's shield check counts
 * these waits toward its drain budget and counts cycles with the drain empty
 * toward its service budget of 4096 qualifying samples.
 *
 * A machine timer interrupt comes due during the store's wait. Interrupts
 * wait for older stores to drain with or without the shield, so it is taken
 * after they drain, once. The cached data must read back intact.
 *
 * Last, with interrupts off, device stores back to back for well over 4096
 * cycles keep the shield up from one store to the next. The shield check
 * counts each access on its own, so each store stays within the service budget.
 *
 * With STALL_EXTERNAL_WINDOW defined, the device store goes to the external
 * AXI4-Lite window instead (EXT_AXIL_WINDOW=1), which the bench never
 * answers. Once the stores ahead of it drain, the shield stays up with
 * nothing left to wait for, and the shield check must stop the simulation
 * when it exceeds the service budget (the device_shield_stall_probe negative
 * probe, run by tests/test_frost_signal_visibility.py).
 */

#include <stdint.h>

#include "mmio.h"
#include "trap.h"
#include "uart.h"

#define LINE_DWORDS 8u
/* Each batch fits the L1D store buffer's four sector records, so the stores
 * leave the store queue and the device store reaches its drain cursor while
 * they wait for the sweep. */
#define LINES 3u
/* mtime counts core cycles. The device store reaches the ROB head a few
 * hundred cycles after the timer is armed, and the sweep lasts about 8000,
 * so the interrupt comes due under the shield. */
#define ARM_DELAY 3000u
#define EXT_WINDOW (*(volatile uint32_t *) 0x40024000u)

__attribute__((section(".ddr_data"),
               aligned(64))) static volatile uint64_t g_lines[2u * LINES * LINE_DWORDS];
/* From low BRAM, PC-relative addressing cannot reach DDR; load its address. */
static volatile uint64_t *volatile g_lines_p = &g_lines[0];

static volatile uint32_t g_taken;
static volatile unsigned long g_cause;

__attribute__((interrupt("machine"), aligned(4))) static void mtrap(void)
{
    unsigned long cause;
    __asm__ volatile("csrr %0, mcause" : "=r"(cause));
    g_cause = cause;
    g_taken = g_taken + 1u;
    MTIMECMP_HI = 0xFFFFFFFFu; /* disarm */
}

/* One dword in each of LINES lines, so each store misses the L1D. */
static void store_lines(unsigned first, uint64_t seed)
{
    for (unsigned i = first; i < first + LINES; i++)
        g_lines_p[i * LINE_DWORDS] = seed ^ (0x9e3779b97f4a7c15ull * (i + 1u));
}

static unsigned check_lines(unsigned first, uint64_t seed)
{
    unsigned bad = 0;
    for (unsigned i = first; i < first + LINES; i++)
        if (g_lines_p[i * LINE_DWORDS] != (seed ^ (0x9e3779b97f4a7c15ull * (i + 1u))))
            bad++;
    return bad;
}

int main(void)
{
    set_trap_handler(&mtrap);
    g_taken = 0u;
    MTIMECMP_HI = 0xFFFFFFFFu;
    MTIMECMP_LO = MTIME_LO + ARM_DELAY;
    MTIMECMP_HI = MTIME_HI;
    enable_timer_interrupt();
    enable_interrupts();

    /* A device store behind cached stores that wait for the sweep. */
    store_lines(0u, 0x5a5a5a5a5a5a5a5aull);
#ifdef STALL_EXTERNAL_WINDOW
    EXT_WINDOW = 1u;
    uart_puts("\r\nthe external window store completed\r\n<<FAIL>>\r\n");
    for (;;) {
    }
#else
    MSIP = 1u;
#endif
    uint32_t msip = MSIP;
    MSIP = 0u;

    /* A device read behind cached stores, after the sweep. */
    store_lines(LINES, 0xa5a5a5a5a5a5a5a5ull);
    uint32_t now = MTIME_LO;
    (void) now;

    for (unsigned i = 0; i < 20000u && g_taken == 0u; i++) {
    }
    disable_interrupts();
    disable_timer_interrupt();

    /* Device stores back to back, with interrupts off. */
    register volatile uint32_t *msip_p __asm__("a1") = &MSIP;
    __asm__ volatile(".rept 1024\n"
                     "  sw zero, 0(a1)\n"
                     ".endr\n"
                     :
                     : "r"(msip_p)
                     : "memory");

    unsigned bad =
        check_lines(0u, 0x5a5a5a5a5a5a5a5aull) + check_lines(LINES, 0xa5a5a5a5a5a5a5a5ull);
    uart_printf("\r\ntaken=%u cause=0x%lx msip=%u bad_lines=%u\r\n",
                (unsigned) g_taken,
                (unsigned long) g_cause,
                (unsigned) (msip & 1u),
                bad);
    if (g_taken == 1u && g_cause == ((1ul << 63) | 7u) && (msip & 1u) == 1u && bad == 0u)
        uart_puts("<<PASS>>\r\n");
    else
        uart_puts("<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
