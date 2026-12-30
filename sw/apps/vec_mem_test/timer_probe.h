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

/* One comparator arm per trial. Sample the three CSRs together before
 * resuming. A second delivery must never overwrite the first record. */
#ifndef VEC_TIMER_PROBE_H
#define VEC_TIMER_PROBE_H

#include <stdint.h>

#include "csr.h"
#include "mmio.h"
#include "ptr_asm.h"
#include "trap.h"
#include "uart.h"

static volatile struct {
    unsigned long cause, epc, vstart;
    volatile uint8_t *snapshot;
    unsigned count;
} timer_event;

static inline __attribute__((always_inline)) void record_timer_event(unsigned long failure_pc)
{
    unsigned long cause = csr_read(mcause);
    unsigned long epc = csr_read(mepc);
    unsigned long start = csr_read(vstart);
    MTIMECMP_HI = 0xffffffffu;
    if (cause != (MCAUSE_INTERRUPT_BIT | INT_MTI) || timer_event.count) {
        /* A timed handler can return directly to a fatal reporter. Keeping
         * that handler a leaf avoids saving the entire caller-saved set. */
        if (failure_pc) {
            csr_write(mepc, failure_pc);
            return;
        }
        uart_printf("Unexpected timer entry cause=%lx epc=%lx vstart=%lx count=%u\n<<FAIL>>\n",
                    cause,
                    epc,
                    start,
                    timer_event.count);
        for (;;) {
        }
    }
    timer_event.cause = cause;
    timer_event.epc = epc;
    timer_event.vstart = start;
    timer_event.count = 1;
    /* Whole-register stores honor vstart. Save every byte before mret,
     * restoring the interrupted index after the snapshot. */
    csr_write(vstart, 0);
    __asm__ volatile(".insn r 0x27, 0, 0x71, x8, %0, x8"
                     :
                     : PTR_ASM_REG(timer_event.snapshot)
                     : "memory");
    csr_write(vstart, start);
}

__attribute__((interrupt("machine"), aligned(4))) static void timer_handler(void)
{
    record_timer_event(0);
}

static inline void prepare_timer(volatile uint8_t *snapshot, unsigned long vlenb)
{
    MTIMECMP_HI = 0xffffffffu;
    timer_event.count = 0;
    timer_event.cause = 0;
    timer_event.epc = 0;
    timer_event.vstart = ~0ul;
    timer_event.snapshot = snapshot;
    for (unsigned long w = 0; w < vlenb; w++)
        ((volatile uint64_t *) snapshot)[w] = 0xccccccccccccccccull;
    enable_interrupts();
}

static inline void stop_timer(void)
{
    disable_interrupts();
    MTIMECMP_HI = 0xffffffffu;
}

/* Only credit a stopped element run at this trial's labelled access.
 * A timer firing before element zero still counts towards the phase sweep. */
static inline int interrupted_run(unsigned long pc, unsigned long vl)
{
    return timer_event.count == 1 && timer_event.cause == (MCAUSE_INTERRUPT_BIT | INT_MTI) &&
           timer_event.epc == pc && timer_event.vstart > 0 && timer_event.vstart < vl;
}

#endif
