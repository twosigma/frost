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

#ifndef TRAP_H
#define TRAP_H

#include "csr.h"
#include "mmio.h"
#ifdef __CHERI_PURE_CAPABILITY__
#include "ptr_asm.h"
#endif
#include <stdint.h>

/**
 * Machine-mode trap handling for RISC-V: interrupt enable/disable, trap
 * handler setup, the WFI/ECALL/EBREAK instructions, and the machine timer.
 *
 * FROST implements Machine (M), Supervisor (S), and User (U) privilege
 * modes. A trap taken in M-mode saves its return address in mepc and its
 * cause in mcause, using mtvec to select its entry address.
 * medeleg/mideleg can delegate S/U traps to S-mode.
 *
 * Usage:
 *   // Set up trap handler
 *   set_trap_handler(&my_trap_handler);
 *
 *   // Enable timer interrupt
 *   enable_timer_interrupt();
 *   set_timer_cmp(rdmtime() + 1000000);  // 1M mtime ticks from now
 *
 *   // Enable global interrupts
 *   enable_interrupts();
 *
 *   // Wait for interrupt (low-power idle)
 *   wfi();
 */

/* Timer register macros (MTIME_LO, MTIME_HI, MTIMECMP_LO, MTIMECMP_HI, MSIP)
 * are provided by mmio.h */

/* ========================================================================== */
/* Privileged instructions                                                    */
/* ========================================================================== */

/**
 * WFI - Wait For Interrupt
 *
 * Wait until an interrupt is pending, including a masked interrupt.
 * Interrupt enables control trap entry, not wake-up. An interrupt already
 * pending at WFI wakes the processor without waiting for a new source.
 */
static inline __attribute__((always_inline)) void wfi(void)
{
    __asm__ volatile("wfi" ::: "memory");
}

/**
 * ECALL - Environment Call
 *
 * Generates a synchronous exception (mcause = 8 from U-mode, 9 from S-mode,
 * 11 from M-mode). Used for system calls in OS environments.
 */
static inline __attribute__((always_inline)) void ecall(void)
{
    __asm__ volatile("ecall" ::: "memory");
}

/**
 * EBREAK - Breakpoint
 *
 * Raises a breakpoint exception (mcause = 3), or enters Debug Mode when
 * the current privilege's dcsr.ebreak bit is set.
 */
static inline __attribute__((always_inline)) void ebreak(void)
{
    __asm__ volatile("ebreak" ::: "memory");
}

/* ========================================================================== */
/* Interrupt control                                                          */
/* ========================================================================== */

/**
 * Enable global interrupts (set mstatus.MIE)
 */
static inline __attribute__((always_inline)) void enable_interrupts(void)
{
    csr_set(mstatus, MSTATUS_MIE);
}

/**
 * Disable global interrupts (clear mstatus.MIE)
 *
 * Returns the previous mstatus value so it can be restored later.
 */
static inline __attribute__((always_inline)) unsigned long disable_interrupts(void)
{
    unsigned long prev;
    __asm__ volatile("csrrci %0, mstatus, 8" : "=r"(prev) : : "memory");
    return prev;
}

/**
 * Restore interrupt state from a previous disable_interrupts() call
 */
static inline __attribute__((always_inline)) void restore_interrupts(unsigned long mstatus_val)
{
    if (mstatus_val & MSTATUS_MIE) {
        csr_set(mstatus, MSTATUS_MIE);
    } else {
        csr_clear(mstatus, MSTATUS_MIE);
    }
}

/**
 * Enable machine timer interrupt
 */
static inline __attribute__((always_inline)) void enable_timer_interrupt(void)
{
    csr_set(mie, MIE_MTIE);
}

/**
 * Disable machine timer interrupt
 */
static inline __attribute__((always_inline)) void disable_timer_interrupt(void)
{
    csr_clear(mie, MIE_MTIE);
}

/**
 * Enable machine software interrupt
 */
static inline __attribute__((always_inline)) void enable_software_interrupt(void)
{
    csr_set(mie, MIE_MSIE);
}

/**
 * Disable machine software interrupt
 */
static inline __attribute__((always_inline)) void disable_software_interrupt(void)
{
    csr_clear(mie, MIE_MSIE);
}

/**
 * Enable machine external interrupt
 */
static inline __attribute__((always_inline)) void enable_external_interrupt(void)
{
    csr_set(mie, MIE_MEIE);
}

/**
 * Disable machine external interrupt
 */
static inline __attribute__((always_inline)) void disable_external_interrupt(void)
{
    csr_clear(mie, MIE_MEIE);
}

/* ========================================================================== */
/* Trap handler setup                                                         */
/* ========================================================================== */

/**
 * Set the trap handler address
 *
 * Handles traps taken into M-mode. The address must be 4-byte aligned:
 * mtvec[1:0] selects the mode, and zero selects direct entry at the handler.
 *
 * @param handler  Function pointer to the trap handler
 *
 * Write the handler in assembly so it can save and restore all registers and
 * return with MRET. It may call C functions.
 */
static inline void set_trap_handler(void (*handler)(void))
{
#ifdef __CHERI_PURE_CAPABILITY__
    /* A purecap function pointer is a sealed entry capability, and a trap
     * loads mtvec into PCC as it is: write an unsealed capability for the
     * handler's address, derived from the running code's own PCC. */
    void *vec = __builtin_cheri_address_set(__builtin_cheri_program_counter_get(),
                                            __builtin_cheri_address_get(handler));
    __asm__ volatile("csrw mtvec, %0" : : "C"(vec) :);
#else
    csr_write(mtvec, (uintptr_t) handler);
#endif
}

/**
 * Read mtvec, including its low two MODE bits. In a purecap build the value is
 * the whole capability; write it back with csr_write_ptr(), as csr_write()
 * writes only an address.
 */
static inline uintptr_t get_trap_handler(void)
{
#ifdef __CHERI_PURE_CAPABILITY__
    return (uintptr_t) csr_read_ptr(mtvec);
#else
    return csr_read(mtvec);
#endif
}

/* ========================================================================== */
/* Timer functions (native memory-mapped timer registers)                     */
/* ========================================================================== */

/**
 * Read the 64-bit machine timer (mtime)
 *
 * mtime advances each cycle by SIM_TIMER_SPEEDUP (normally 1), except when
 * written. Retry if the high word changes across the low-word read to
 * avoid a torn value.
 */
static inline uint64_t rdmtime(void)
{
    uint32_t hi, lo, hi2;
    do {
        hi = MTIME_HI;
        lo = MTIME_LO;
        hi2 = MTIME_HI;
    } while (hi != hi2);
    return ((uint64_t) hi << 32) | lo;
}

/**
 * Set the timer compare value (mtimecmp)
 *
 * MTIP reflects the previous SoC cycle's mtime >= mtimecmp comparison.
 * To acknowledge it, write a new compare value greater than mtime.
 *
 * Write the high word as 0xFFFFFFFF before updating the low word and then
 * the real high word. This prevents a spurious interrupt while mtime
 * remains below the intermediate compare value.
 */
static inline void set_timer_cmp(uint64_t cmp)
{
    MTIMECMP_HI = 0xFFFFFFFF;
    MTIMECMP_LO = (uint32_t) cmp;
    MTIMECMP_HI = (uint32_t) (cmp >> 32);
}

/**
 * Trigger a software interrupt
 *
 * Set MSIP; the handler must clear it by writing 0.
 */
static inline void trigger_software_interrupt(void)
{
    MSIP = 1;
}

/**
 * Clear the software interrupt pending bit
 */
static inline void clear_software_interrupt(void)
{
    MSIP = 0;
}

#endif /* TRAP_H */
