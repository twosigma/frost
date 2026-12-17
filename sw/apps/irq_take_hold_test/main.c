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

#include <stdbool.h>
#include <stdint.h>

#include "trap.h"
#include "uart.h"

#define TAKE_LIMIT 500u
#define STORE_LOOP_DELAY 2000u
#define FIRST_OFFSET 32u
#define OFFSETS 384u
#define INITIAL_WORD UINT64_C(0x12345678fffffff0)
#define GUARD_WORD UINT64_C(0xfedcba9876543210)

struct test_words {
    uint64_t counter;
    uint64_t guard;
};

struct sc_result {
    uint64_t old;
    uint64_t status;
};

extern volatile struct test_words irq_uncached_words;
extern struct sc_result irq_lrsc_increment(volatile uint64_t *word);
extern const char irq_probe_sc[];
extern void irq_store_loop(volatile uint32_t *reg);
extern void irq_store_nop_loop(volatile uint32_t *reg);
extern void irq_store_pair_loop(volatile uint32_t *reg);
extern void irq_store_exit(void);

static volatile struct {
    uint64_t time;
    uintptr_t pc;
    uint64_t word;
    unsigned count;
} trap;
static const volatile uint64_t *volatile observe_word;
static volatile bool exit_store_loop;

static _Noreturn void finish(bool pass)
{
    uart_puts(pass ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;)
        wfi();
}

static _Noreturn void unexpected_trap(void)
{
    uart_printf("[FAIL] mcause=%lx mepc=%lx mtval=%lx\n",
                csr_read(mcause),
                csr_read(mepc),
                csr_read(mtval));
    finish(false);
}

__attribute__((interrupt("machine"), aligned(4))) static void timer_handler(void)
{
    if (csr_read(mcause) != (MCAUSE_INTERRUPT_BIT | INT_MTI)) {
        csr_write(mie, 0);
        csr_write(mepc, (uintptr_t) unexpected_trap);
        return;
    }

    trap.time = rdmtime();
    uintptr_t pc = csr_read(mepc);
    trap.pc = pc;
    MTIMECMP_HI = UINT32_MAX;
    const volatile uint64_t *word = observe_word;
    if (word)
        trap.word = *word;
    if (exit_store_loop) {
        /* The return stub needs the loop caller's return address. */
        bool in_loop = pc >= (uintptr_t) irq_store_loop && pc < (uintptr_t) irq_store_exit;
        csr_write(mepc, (uintptr_t) (in_loop ? irq_store_exit : unexpected_trap));
    }
    trap.count++;
}

static bool check_take(uint64_t deadline)
{
    uint64_t elapsed = trap.time - deadline;
    if (trap.count == 1 && elapsed <= TAKE_LIMIT)
        return true;

    uart_printf("[FAIL] timer traps=%u elapsed=%lu pc=%lx\n", trap.count, elapsed, trap.pc);
    return false;
}

static bool check_device_stores(void)
{
    void (*const loops[])(volatile uint32_t *) = {
        irq_store_loop,
        irq_store_nop_loop,
        irq_store_pair_loop,
    };

    exit_store_loop = true;
    for (unsigned i = 0; i < sizeof(loops) / sizeof(loops[0]); i++) {
        trap.count = 0;
        uint64_t deadline = rdmtime() + STORE_LOOP_DELAY;
        set_timer_cmp(deadline);
        loops[i](&MSIP);
        if (!check_take(deadline))
            return false;
    }
    exit_store_loop = false;
    return true;
}

static bool check_cached_control(void)
{
    /* The scalar startup keeps the stack in read-cached on-chip BRAM in
     * both link configurations. The aligned access fills or hits L0. */
    _Alignas(32) volatile struct test_words words = {INITIAL_WORD, GUARD_WORD};
    uint64_t warm = words.counter;
    struct sc_result result = irq_lrsc_increment(&words.counter);
    uint64_t after_sc = words.counter;
    uint64_t amo_old;
    __asm__ volatile("amoadd.d %0, %2, (%1)"
                     : "=r"(amo_old)
                     : "r"(&words.counter), "r"(UINT64_C(1))
                     : "memory");
    if (warm != INITIAL_WORD || result.old != INITIAL_WORD || result.status != 0 ||
        after_sc != INITIAL_WORD + 1 || amo_old != INITIAL_WORD + 1 ||
        words.counter != INITIAL_WORD + 2 || words.guard != GUARD_WORD) {
        uart_puts("[FAIL] cached BRAM LR/SC or AMO result\n");
        return false;
    }
    uart_puts("cached BRAM LR/SC and AMO passed\n");
    return true;
}

static bool check_uncached_sc(void)
{
    volatile struct test_words *const words = &irq_uncached_words;
    uint64_t max_latency = 0;
    unsigned sc_interrupts = 0;
    words->counter = INITIAL_WORD;
    words->guard = GUARD_WORD;
    observe_word = &words->counter;

    /* Move the timer deadline one tick at a time past LR, ADDI and SC.
     * Require MEPC at the SC itself, with the old word visible in the
     * handler and a failed SC when execution resumes at that instruction. */
    for (unsigned offset = FIRST_OFFSET; offset < FIRST_OFFSET + OFFSETS; offset++) {
        const uint64_t old = INITIAL_WORD + (offset - FIRST_OFFSET);
        trap.count = 0;
        trap.time = 0;
        uint64_t start = rdmtime();
        uint64_t deadline = start + offset;
        set_timer_cmp(deadline);
        struct sc_result result = irq_lrsc_increment(&words->counter);
        while (!trap.count && rdmtime() - start <= offset + TAKE_LIMIT) {
        }
        if (!check_take(deadline))
            return false;

        uint64_t elapsed = trap.time - deadline;
        if (elapsed > max_latency)
            max_latency = elapsed;
        bool at_sc = trap.pc == (uintptr_t) irq_probe_sc;
        uint64_t updated = old + (result.status == 0);
        if (result.old != old || words->counter != updated || words->guard != GUARD_WORD ||
            (at_sc && (result.status == 0 || trap.word != old))) {
            uart_printf(
                "[FAIL] uncached SC offset=%u pc=%lx LR=%lx SC=%lu word=%lx trap word=%lx\n",
                offset,
                trap.pc,
                result.old,
                result.status,
                words->counter,
                trap.word);
            return false;
        }
        if (at_sc)
            sc_interrupts++;

        if (result.status != 0) {
            /* Interrupt entry clears FROST's LR reservation. Start a fresh
             * pair and require exactly one increment after the failed SC. */
            struct sc_result retry = irq_lrsc_increment(&words->counter);
            if (retry.status != 0 || retry.old != old || words->counter != old + 1 ||
                words->guard != GUARD_WORD || trap.count != 1) {
                uart_printf("[FAIL] uncached LR/SC retry at offset %u\n", offset);
                return false;
            }
        }
    }

    uart_printf("uncached SC timer traps at SC=%u max=%lu ticks\n", sc_interrupts, max_latency);
    if (sc_interrupts == 0) {
        uart_puts("[FAIL] timer never took at the uncached SC\n");
        return false;
    }
    return true;
}

int main(void)
{
    uart_puts("\n=== timer interrupts during precise stores ===\n");
    csr_write(mie, 0);
    set_trap_handler(timer_handler);
    if (!check_cached_control())
        finish(false);

    set_timer_cmp(UINT64_MAX);
    enable_timer_interrupt();
    enable_interrupts();
    bool pass = check_device_stores() && check_uncached_sc();
    disable_interrupts();
    disable_timer_interrupt();
    finish(pass);
}
