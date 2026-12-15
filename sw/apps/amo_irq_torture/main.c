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
 * Sweep machine-timer interrupts across cached-DDR AMO bursts and count every
 * atomic side effect.
 *
 * An interrupt flush must not orphan an AMO's launched write (see "AMO
 * sequence" in hw/rtl/cpu_and_mem/cpu/tomasulo/load_queue/README.md). An
 * orphaned write either lands before mepc re-executes the AMO, applying it
 * twice, or collides with a later cached-tier store and wedges the queue.
 *
 * Each iteration arms mtimecmp=now+K, with K swept across the burst, then runs
 * amoadd.w +1 over counters forced out of L1 by an eviction stream. Check
 * every counter and padding word. Cocotb also checks the old values and
 * observes timer interrupts deferred by unfinished AMOs at the ROB head.
 */

#include <stdint.h>

#include "csr.h"
#include "trap.h"
#include "uart.h"

/* Trap entry and exit mirror the Linux kernel's rv64 path: a pt_regs-layout
 * frame of 8-byte slots, full-width saves, and a dummy sc.d that clears any
 * reservation. XB is a string so gas evaluates the "n*" XB "(sp)" offsets. */
#define XS "sd  "
#define XL "ld  "
#define XSC "sc.d"
#define XB "8"
typedef uint64_t frame_word_t;

#define CLINT_MTIMECMP_LO (*(volatile uint32_t *) 0x40014000u)
#define CLINT_MTIMECMP_HI (*(volatile uint32_t *) 0x40014004u)
#define CLINT_MTIME_LO (*(volatile uint32_t *) 0x4001BFF8u)
#define CLINT_MTIME_HI (*(volatile uint32_t *) 0x4001BFFCu)

#define DDR_STACK_SIZE 4096u

/* One counter per 32-byte line. A 256 KiB eviction stream keeps AMOs missing
 * the 128 KiB L1D. */
#define COUNTERS 2048u
#define COUNTER_STRIDE_WORDS 8u   /* one counter per 32 B line */
#define EVICT_WORDS (64u * 1024u) /* 256 KiB */
#define EVICT_TOUCH_STRIDE 8u

/* Override for simulation with EXTRA_CFLAGS=-DAMO_TORTURE_ITERS=... Keep
 * SIM_TIMER_SPEEDUP at 1, the RTL default, so the K sweep lands inside the
 * burst. */
#ifndef AMO_TORTURE_ITERS
#define AMO_TORTURE_ITERS 24000u
#endif
#define ITERS ((uint32_t) AMO_TORTURE_ITERS)
#define BURST_AMOS 64u
/* Cycle offsets spanning the burst; mtime runs at the hardware core clock. */
#define K_MIN 64u
#define K_SPAN 8192u
#define K_STEP 37u /* Sweep the timer offset in 37-cycle steps. */

volatile uint32_t g_ticks;
volatile uint32_t g_spurious;

static volatile uint32_t g_counters[COUNTERS * COUNTER_STRIDE_WORDS] __attribute__((aligned(32)));
static uint32_t g_evict[EVICT_WORDS] __attribute__((aligned(32)));
static uint8_t g_ddr_stack[DDR_STACK_SIZE] __attribute__((aligned(16)));

static uint64_t clint_rdmtime(void)
{
    uint32_t hi, lo, hi2;
    do {
        hi = CLINT_MTIME_HI;
        lo = CLINT_MTIME_LO;
        hi2 = CLINT_MTIME_HI;
    } while (hi != hi2);
    return ((uint64_t) hi << 32) | lo;
}

/* Write hi=-1, lo, hi to avoid a premature interrupt while mtime remains
 * below the intermediate compare value. */
static void clint_set_timer_cmp(uint64_t cmp)
{
    CLINT_MTIMECMP_HI = 0xFFFFFFFFu;
    CLINT_MTIMECMP_LO = (uint32_t) cmp;
    CLINT_MTIMECMP_HI = (uint32_t) (cmp >> 32);
}

__attribute__((noinline, used)) void amo_irq_c(frame_word_t *frame)
{
    frame_word_t cause = frame[34];

    if (cause == (MCAUSE_INTERRUPT_BIT | INT_MTI)) {
        g_ticks = g_ticks + 1u;
        clint_set_timer_cmp(0xFFFFFFFFFFFFFFFFull); /* disarm until next iter */
    } else {
        g_spurious = g_spurious + 1u;
    }
}

__attribute__((naked, aligned(4))) static void amo_irq_entry(void)
{
    __asm__ volatile(
        "csrrw tp, mscratch, tp\n"
        "bnez tp, 1f\n"
        "csrr tp, mscratch\n"
        "1:\n"
        "addi sp, sp, -36*" XB "\n" XS " ra, 1*" XB "(sp)\n" XS " gp, 3*" XB "(sp)\n" XS
        " t0, 5*" XB "(sp)\n" XS " t1, 6*" XB "(sp)\n" XS " t2, 7*" XB "(sp)\n" XS " s0, 8*" XB
        "(sp)\n" XS " s1, 9*" XB "(sp)\n" XS " a0, 10*" XB "(sp)\n" XS " a1, 11*" XB "(sp)\n" XS
        " a2, 12*" XB "(sp)\n" XS " a3, 13*" XB "(sp)\n" XS " a4, 14*" XB "(sp)\n" XS " a5, 15*" XB
        "(sp)\n" XS " a6, 16*" XB "(sp)\n" XS " a7, 17*" XB "(sp)\n" XS " s2, 18*" XB "(sp)\n" XS
        " s3, 19*" XB "(sp)\n" XS " s4, 20*" XB "(sp)\n" XS " s5, 21*" XB "(sp)\n" XS " s6, 22*" XB
        "(sp)\n" XS " s7, 23*" XB "(sp)\n" XS " s8, 24*" XB "(sp)\n" XS " s9, 25*" XB "(sp)\n" XS
        " s10, 26*" XB "(sp)\n" XS " s11, 27*" XB "(sp)\n" XS " t3, 28*" XB "(sp)\n" XS
        " t4, 29*" XB "(sp)\n" XS " t5, 30*" XB "(sp)\n" XS " t6, 31*" XB "(sp)\n"
        "addi t0, sp, 36*" XB "\n" XS " t0, 2*" XB "(sp)\n"
        "csrr t0, mepc\n" XS " t0, 0*" XB "(sp)\n"
        "csrr t0, mstatus\n" XS " t0, 32*" XB "(sp)\n"
        "csrr t0, mtval\n" XS " t0, 33*" XB "(sp)\n"
        "csrr t0, mcause\n" XS " t0, 34*" XB "(sp)\n"
        "csrr t0, mscratch\n" XS " t0, 4*" XB "(sp)\n"
        "csrw mscratch, x0\n"
        "mv   a0, sp\n"
        "call amo_irq_c\n" XL " a0, 32*" XB "(sp)\n" XL " a2, 0*" XB "(sp)\n" XSC " x0, a2, 0(sp)\n"
        "csrw mstatus, a0\n"
        "csrw mepc, a2\n" XL " ra, 1*" XB "(sp)\n" XL " gp, 3*" XB "(sp)\n" XL " tp, 4*" XB
        "(sp)\n" XL " t0, 5*" XB "(sp)\n" XL " t1, 6*" XB "(sp)\n" XL " t2, 7*" XB "(sp)\n" XL
        " s0, 8*" XB "(sp)\n" XL " s1, 9*" XB "(sp)\n" XL " a0, 10*" XB "(sp)\n" XL " a1, 11*" XB
        "(sp)\n" XL " a2, 12*" XB "(sp)\n" XL " a3, 13*" XB "(sp)\n" XL " a4, 14*" XB "(sp)\n" XL
        " a5, 15*" XB "(sp)\n" XL " a6, 16*" XB "(sp)\n" XL " a7, 17*" XB "(sp)\n" XL " s2, 18*" XB
        "(sp)\n" XL " s3, 19*" XB "(sp)\n" XL " s4, 20*" XB "(sp)\n" XL " s5, 21*" XB "(sp)\n" XL
        " s6, 22*" XB "(sp)\n" XL " s7, 23*" XB "(sp)\n" XL " s8, 24*" XB "(sp)\n" XL " s9, 25*" XB
        "(sp)\n" XL " s10, 26*" XB "(sp)\n" XL " s11, 27*" XB "(sp)\n" XL " t3, 28*" XB "(sp)\n" XL
        " t4, 29*" XB "(sp)\n" XL " t5, 30*" XB "(sp)\n" XL " t6, 31*" XB "(sp)\n" XL " sp, 2*" XB
        "(sp)\n"
        "mret\n");
}

static inline void amo_add1(volatile uint32_t *addr)
{
    uint32_t old;
    __asm__ volatile("amoadd.w %0, %2, (%1)" : "=r"(old) : "r"(addr), "r"(1u) : "memory");
    (void) old;
}

__attribute__((noreturn, noinline, used)) void main_on_ddr_stack(void)
{
    uart_printf("\n=== amo_irq_torture: IRQ swept across cached AMO bursts ===\n");
    uart_printf("iters=%u burst=%u counters=%u k=[%u..%u/%u]\n",
                ITERS,
                BURST_AMOS,
                COUNTERS,
                K_MIN,
                K_MIN + K_SPAN,
                K_STEP);

    for (uint32_t i = 0; i < COUNTERS * COUNTER_STRIDE_WORDS; i++) {
        g_counters[i] = i % COUNTER_STRIDE_WORDS ? ~i : 0u;
    }

    set_trap_handler(&amo_irq_entry);
    disable_interrupts();
    enable_timer_interrupt();
    clint_set_timer_cmp(0xFFFFFFFFFFFFFFFFull);
    enable_interrupts();

    uint32_t k = K_MIN;
    uint32_t counter_idx = 0;
    uint32_t evict_idx = 0;

    for (uint32_t iter = 0; iter < ITERS; iter++) {
        /* Arm the interrupt to land somewhere inside this burst. */
        clint_set_timer_cmp(clint_rdmtime() + k);
        k += K_STEP;
        if (k > K_MIN + K_SPAN) {
            k = K_MIN;
        }

        for (uint32_t b = 0; b < BURST_AMOS; b++) {
            amo_add1(&g_counters[counter_idx * COUNTER_STRIDE_WORDS]);
            counter_idx = (counter_idx + 1u) % COUNTERS;
            /* Evict counter lines before reuse to make AMOs miss in L1D. */
            g_evict[evict_idx] ^= iter + b;
            g_evict[evict_idx + EVICT_TOUCH_STRIDE] ^= iter ^ b;
            evict_idx = (evict_idx + 2u * EVICT_TOUCH_STRIDE) % EVICT_WORDS;
        }

        if ((iter & 0x0FFFu) == 0u) {
            uart_printf("iter=%u ticks=%u\n", iter, g_ticks);
        }
    }

    disable_timer_interrupt();
    disable_interrupts();
    clint_set_timer_cmp(0xFFFFFFFFFFFFFFFFull);

    uint64_t sum = 0;
    uint64_t expected = (uint64_t) ITERS * BURST_AMOS;
    uint32_t bad_words = 0;
    for (uint32_t c = 0; c < COUNTERS; c++) {
        uint32_t base = c * COUNTER_STRIDE_WORDS;
        uint32_t count = g_counters[base];
        sum += count;
        bad_words += count != expected / COUNTERS + (c < expected % COUNTERS);
        for (uint32_t j = 1; j < COUNTER_STRIDE_WORDS; j++) {
            bad_words += g_counters[base + j] != ~(base + j);
        }
    }

    uart_printf("sum=%08x%08x expected=%08x%08x ticks=%u spurious=%u\n",
                (uint32_t) (sum >> 32),
                (uint32_t) sum,
                (uint32_t) (expected >> 32),
                (uint32_t) expected,
                g_ticks,
                g_spurious);

    if (sum == expected && !bad_words && g_spurious == 0u && g_ticks > 0u) {
        uart_printf("<<PASS>>\n");
    } else {
        if (bad_words) {
            uart_printf("Incorrect counter or padding words: %u\n", bad_words);
        }
        if (sum > expected) {
            uart_printf("DOUBLE-APPLIED AMOs: +%u atomic(s) applied twice "
                        "(interrupt orphaned an in-flight AMO write)\n",
                        (uint32_t) (sum - expected));
        } else if (sum < expected) {
            uart_printf("LOST AMOs: -%u atomic update(s) missing\n", (uint32_t) (expected - sum));
        }
        if (g_ticks == 0u) {
            uart_printf("NO TICKS: timer interrupt never delivered\n");
        }
        uart_printf("<<FAIL>>\n");
    }

    for (;;) {
    }
}

int main(void)
{
    uintptr_t stack_top = ((uintptr_t) &g_ddr_stack[DDR_STACK_SIZE]) & ~(uintptr_t) 0xFu;

    __asm__ volatile("mv sp, %0\n"
                     "j  main_on_ddr_stack\n"
                     :
                     : "r"(stack_top)
                     : "memory");
    __builtin_unreachable();
}
