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
 * Debug-module target program. A debuggee with known landmarks:
 *
 *   - phase M: an M-mode loop that bumps `counter` and calls `bp_target`
 *     (target.S: a 32-bit instruction followed by two c.nop, the software
 *     breakpoint and single-step site) until the debugger writes flag = 1;
 *   - phase U: drops to U-mode (target.S `u_loop`: bump `counter`, ecall
 *     every 64th iteration, repeat, so a halt lands in U-mode far more often
 *     than in the handler). The M-mode ecall handler counts the ecalls, and
 *     once the debugger has written flag = 2 it prints the pass marker and
 *     parks in a wfi loop (the halt-during-WFI site).
 *
 * The benches find `counter`, `flag`, `table`, `ecall_count` and the target.S
 * labels through the ELF symbol table. Nothing here depends on the debugger
 * except the two flag writes, so the program also runs without one: it prints
 * the start banner and then spins in phase M forever.
 *
 * A debugger borrowing registers from the capability executable must
 * restore their tags and metadata as well as their addresses. The M-mode
 * loop can hold pointers to both flag and counter across a halt.
 */

#include <stdint.h>

#include "csr.h"
#include "ptr_asm.h"
#include "trap.h"
#include "uart.h"

/* target.S */
extern void trap_entry(void);
extern void bp_target(void);
extern void u_loop(void);
extern void park_forever(void) __attribute__((noreturn));

volatile uint64_t counter = 0;
volatile uint64_t flag = 0;
volatile uint64_t ecall_count = 0;
volatile uint64_t table[8] = {0x1000000000000001ULL,
                              0x1000000000000002ULL,
                              0x1000000000000003ULL,
                              0x1000000000000004ULL,
                              0x1000000000000005ULL,
                              0x1000000000000006ULL,
                              0x1000000000000007ULL,
                              0x1000000000000008ULL};

/* Called from trap_entry (target.S) with a0 = mcause, a1 = mepc; returns the
 * mepc to resume at. Only ecall from U (8) and M (11) are expected; anything
 * else is a test failure. */
void *trap_dispatch(uint64_t mcause, void *mepc)
{
    if (mcause == 8 || mcause == 11) {
        ecall_count++;
        if (flag == 2) {
            uart_puts("debug_target: <<PASS>>\n");
            park_forever();
        }
        return (char *) mepc + 4;
    }
    uart_printf("debug_target: unexpected trap mcause=%lx mepc=%lx\n",
                (unsigned long) mcause,
                (unsigned long) (uintptr_t) mepc);
    uart_puts("<<FAIL>>\n");
    park_forever();
    return mepc;
}

int main(void)
{
    set_trap_handler(trap_entry);
    /* A volatile read keeps `table` referenced (gc-sections would otherwise
     * drop the section only the debugger reads). */
    counter = table[0] & 0;
    uart_puts("debug_target: start\n");

    /* Phase M: loop until the debugger asks for phase U. */
    while (flag != 1) {
        counter++;
        bp_target();
    }
    uart_puts("debug_target: phase U\n");

    /* Phase U: mret into the user-mode loop (MPP = U); never returns. */
    uint64_t mstatus = csr_read(mstatus);
    mstatus &= ~(3ULL << 11); /* MPP = U */
    csr_write(mstatus, mstatus);
    csr_write_ptr(mepc, frost_code_here(u_loop));
    __asm__ volatile("mret");
    park_forever();
    return 0;
}
