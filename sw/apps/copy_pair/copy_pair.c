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

/* Victim-state pairs, steady streams, dependent chases and isolated DMA windows. */
#include "dma_engine.h"
#include "perf_capture.h"
#include "trap.h"

#ifndef COPY_PAIR_SHIFT
#define COPY_PAIR_SHIFT 0
#endif
#ifndef COPY_PAIR_KERNELS
#define COPY_PAIR_KERNELS 0x1ff
#endif
#ifndef COPY_PAIR_DMA_LEN_SHIFT
#define COPY_PAIR_DMA_LEN_SHIFT 0
#endif
_Static_assert(COPY_PAIR_SHIFT >= 0 && COPY_PAIR_SHIFT <= 3, "capture scale must be 0..3");
_Static_assert(COPY_PAIR_DMA_LEN_SHIFT >= 0 && COPY_PAIR_DMA_LEN_SHIFT <= 3,
               "DMA region is 128 MiB");
#define SIZE(n) ((n) >> COPY_PAIR_SHIFT)
#define ADDR(n) capture_address(n, COPY_PAIR_SHIFT)
#define ENABLE(bit) (COPY_PAIR_KERNELS & (1u << (bit)))
#define PERIODIC_CYCLES 131072u
#define PERIODIC_LINES 64u
#define PERIODIC_BYTES (PERIODIC_LINES * 32u)

static volatile uint64_t isr_cycles;
static volatile uint32_t refused_starts, completed_lines, trap_failure, periodic_started;
#if COPY_PAIR_KERNELS & (1u << 7)
static uint64_t next_tick;
static volatile uint32_t interrupt_count;
static uint32_t observed_interrupts;
static uint64_t first_deadline, duty_cycles;
static int64_t clock_offset_low, clock_offset_high;
static struct {
    uint64_t cycles;
    uint32_t interrupts, clock_ok;
} duty_result[2];
#endif
static capture_result_t result[2];
static unsigned failures;

enum { Copy, Write, Read, Chase, Stride16, Stride32 };

#if COPY_PAIR_KERNELS & (1u << 7)
__attribute__((noreturn, noipa, used)) static void copy_pair_trap_failure(void)
{
    uart_printf("<<FAIL>> trap=%lx\n", (unsigned long) csr_read_imm(0x342));
    for (;;) {
    }
}

__attribute__((interrupt("machine"), aligned(4))) static void timer_handler(void)
{
    uint64_t start = rdcycle64();
    uint64_t cause = csr_read_imm(0x342);
    if (cause != (UINT64_C(1) << 63 | 7)) {
        /* This path cannot return, so it needs no interrupted caller state.
         * An ordinary C call here makes every tick save the FP call registers. */
        __asm__ volatile("j copy_pair_trap_failure" ::: "memory");
        __builtin_unreachable();
    }
    uint64_t previous_tick = next_tick;
    next_tick = previous_tick + PERIODIC_CYCLES;
    if ((next_tick >> 32) == (previous_tick >> 32))
        /* Same high word and increasing low word: one atomic word store
         * advances the compare. Use the full sequence on low-word rollover. */
        MTIMECMP_LO = (uint32_t) next_tick;
    else
        set_timer_cmp(next_tick);
    uint32_t status = dma_engine_status();
    if (status & DMA_ENGINE_STATUS_ERROR) {
        trap_failure = 1;
        set_timer_cmp(UINT64_MAX);
    } else if (status & DMA_ENGINE_STATUS_BUSY)
        ++refused_starts;
    else {
        if (periodic_started)
            /* Successful, idle bursts contain PERIODIC_LINES lines.
             * The final (possibly partial) burst is read from LINES at exit. */
            completed_lines += PERIODIC_LINES;
        periodic_started = 1;
        /* START clears DONE and ERROR. IRQ retains its level until ACK or
         * completion. Check ERROR above before START clears it, then ACK
         * explicitly when draining the final burst. */
        dma_engine_start();
    }
    isr_cycles += rdcycle64() - start;
    ++interrupt_count;
}

/* A checkpoint executes in the interrupted context after MRET. Its interval
 * starts no later than the timer deadline, so it includes pending entry,
 * save/restore and return recovery, plus ordinary work before this checkpoint.
 * A new interrupt during collection is left for the next checkpoint. */
static inline __attribute__((always_inline)) void periodic_observe(void)
{
    uint32_t completed = interrupt_count;
    if (completed != observed_interrupts) {
        uint64_t end = rdcycle64();
        do {
            uint64_t deadline = first_deadline + (uint64_t) observed_interrupts * PERIODIC_CYCLES;
            if (end < deadline)
                trap_failure = 1;
            else
                duty_cycles += end - deadline;
            ++observed_interrupts;
        } while (observed_interrupts != completed);
    }
}

__attribute__((noipa)) static void
periodic_copy(volatile uint64_t *dst, volatile uint64_t *src, uint32_t words)
{
    for (uint32_t i = 0; i < words; i += 4) {
        uint64_t a = src[i], b = src[i + 1], c = src[i + 2], d = src[i + 3];
        dst[i] = a;
        dst[i + 1] = b;
        dst[i + 2] = c;
        dst[i + 3] = d;
        periodic_observe();
    }
}

__attribute__((noipa)) static uint64_t
periodic_read(volatile uint64_t *src, uint32_t words, uint32_t step)
{
    uint64_t a = 0, b = 0, c = 0, d = 0;
    for (uint32_t i = 0; i < words; i += 4 * step) {
        a += src[i];
        b += src[i + step];
        c += src[i + 2 * step];
        d += src[i + 3 * step];
        periodic_observe();
    }
    return a + b + c + d;
}

static unsigned periodic_clock_check(void)
{
    uint64_t before = rdcycle64(), time = rdtime64(), after = rdcycle64();
    /* These intervals contain the fixed cycle-minus-time offset when both
     * clocks advance once per cycle. Reject other clock ratios or rewrites. */
    return (int64_t) (before - time) <= clock_offset_high &&
           (int64_t) (after - time) >= clock_offset_low;
}
#endif

static void dma_prepare(unsigned mode)
{
    isr_cycles = refused_starts = completed_lines = periodic_started = 0;
    dma_engine_ack();
    if (mode == 1)
        dma_engine_setup(0,
                         ADDR(0x88000000u),
                         SIZE((16u << 20) << COPY_PAIR_DMA_LEN_SHIFT),
                         DMA_ENGINE_MODE_FILL,
                         0x2468ace0u,
                         0,
                         0);
    else if (mode == 2)
        dma_engine_setup(
            ADDR(0xB6000000u), ADDR(0xB7000000u), PERIODIC_BYTES, DMA_ENGINE_MODE_COPY, 0, 0, 0);
}

static void dma_begin(unsigned mode)
{
    if (mode == 1)
        dma_engine_start();
#if COPY_PAIR_KERNELS & (1u << 7)
    if (mode == 2) {
        interrupt_count = observed_interrupts = 0;
        duty_cycles = 0;
        uint64_t before = rdcycle64(), time = rdtime64(), after = rdcycle64();
        clock_offset_low = (int64_t) (before - time);
        clock_offset_high = (int64_t) (after - time);
        first_deadline = before + PERIODIC_CYCLES;
        next_tick = time + PERIODIC_CYCLES;
        set_timer_cmp(next_tick);
        csr_write_imm(0x305, (uintptr_t) timer_handler);
        __asm__ volatile("csrs mie,%0\ncsrs mstatus,%1" ::"r"(0x80), "r"(8) : "memory");
    }
#endif
}

static void dma_end(unsigned mode, capture_result_t *r)
{
    if (!mode)
        return;
    set_timer_cmp(UINT64_MAX);
    uint32_t status = dma_engine_status();
    r->dma_busy_end = !!(status & DMA_ENGINE_STATUS_BUSY);
    r->dma_lines =
        completed_lines + ((mode == 1 || periodic_started) ? dma_engine_read(DMA_ENGINE_LINES) : 0);
    r->isr_cycles = isr_cycles;
    r->refused_starts = refused_starts;
    if (status & DMA_ENGINE_STATUS_ERROR)
        ++failures;
    if (status & DMA_ENGINE_STATUS_BUSY) {
        dma_engine_write(DMA_ENGINE_CTRL, DMA_ENGINE_CTRL_ABORT);
        dma_engine_wait();
    }
    dma_engine_ack();
}

static void run(const char *first,
                const char *second,
                unsigned kind,
                uintptr_t src,
                uintptr_t dst,
                unsigned bytes,
                unsigned dirty,
                unsigned mode)
{
    unsigned halves = second ? 2 : 1;
    capture_prime(dirty, COPY_PAIR_SHIFT);
    if (kind == Chase && !dirty && src == ADDR(0x9f000000u))
        capture_sink = capture_chase((volatile uint64_t *) src, bytes / 8, SIZE(16384));
    for (unsigned half = 0; half < halves; ++half) {
        capture_result_t *r = &result[half];
        if (mode)
            dma_prepare(mode);
        capture_prepare(r);
        dma_begin(mode);
        capture_begin(r);
        uint64_t start = rdcycle64();
        pair_window_begin();
        uintptr_t s = src + half * bytes, d = dst + half * bytes;
#if COPY_PAIR_KERNELS & (1u << 7)
        if (mode == 2) {
            if (kind == Copy)
                periodic_copy((volatile uint64_t *) d, (volatile uint64_t *) s, bytes / 8);
            else
                capture_sink = periodic_read((volatile uint64_t *) s,
                                             bytes / 8,
                                             kind == Read       ? 1
                                             : kind == Stride16 ? 2
                                                                : 4);
        } else
#endif
            if (kind == Copy)
            capture_copy((volatile uint64_t *) d, (volatile uint64_t *) s, bytes / 8);
        else if (kind == Write)
            capture_write((volatile uint64_t *) d, bytes / 8);
        else if (kind == Read)
            capture_sink = capture_read((volatile uint64_t *) s, bytes / 8);
        else if (kind == Chase)
            capture_sink = capture_chase((volatile uint64_t *) s, bytes / 8, SIZE(16384));
        else
            capture_sink =
                capture_stride((volatile uint64_t *) s, bytes, kind == Stride16 ? 16 : 32);
        pair_window_end();
        /* Mask before the final cycle read: all handler work belongs to the
         * measured interval, while status/abort/drain follows the snapshot. */
        if (mode)
            __asm__ volatile("csrc mstatus,%0\ncsrc mie,%1" ::"r"(8), "r"(0x80) : "memory");
#if COPY_PAIR_KERNELS & (1u << 7)
        if (mode == 2)
            periodic_observe();
#endif
        r->cycles = rdcycle64() - start;
        capture_end_sample(r);
#if COPY_PAIR_KERNELS & (1u << 7)
        if (mode == 2) {
            duty_result[half].cycles = duty_cycles;
            duty_result[half].interrupts = observed_interrupts;
            duty_result[half].clock_ok = periodic_clock_check();
            if (!duty_result[half].clock_ok || observed_interrupts != interrupt_count)
                ++failures;
        }
#endif
        dma_end(mode, r);
        capture_end_read(r);
        if (!r->cycles)
            ++failures;
    }
    for (unsigned half = 0; half < halves; ++half) {
        unsigned payload = kind == Chase ? SIZE(16384) : bytes;
        unsigned moved = kind == Copy       ? 2 * bytes
                         : kind == Stride16 ? bytes / 2
                         : kind == Stride32 ? bytes / 4
                                            : payload;
#if COPY_PAIR_KERNELS & (1u << 5)
        if (kind == Chase)
            moved = payload * 8;
#endif
        capture_print(half ? second : first, payload, moved, &result[half]);
#if COPY_PAIR_KERNELS & (1u << 7)
        if (mode == 2)
            uart_printf("CAPTURE_DUTY kernel=%s method=deadline_resume_v1 interrupts=%u cycles=%lu "
                        "clock_ok=%u\n",
                        half ? second : first,
                        duty_result[half].interrupts,
                        (unsigned long) duty_result[half].cycles,
                        duty_result[half].clock_ok);
#endif
        if (kind == Copy || kind == Write)
            failures += capture_check(dst + half * bytes, src + half * bytes, bytes, kind == Copy);
    }
    if (failures || trap_failure) {
        uart_printf("<<FAIL>>\n");
        for (;;) {
        }
    }
}

int main(void)
{
    if (!capture_init())
        return 1;
    uart_printf("COPY_PAIR shift=%u kernels=%x dma_len_shift=%u\n",
                COPY_PAIR_SHIFT,
                COPY_PAIR_KERNELS,
                COPY_PAIR_DMA_LEN_SHIFT);
    if (ENABLE(7))
        uart_printf("DMA_PERIODIC period=%u bytes=%u\n", PERIODIC_CYCLES, PERIODIC_BYTES);
    /* Initialize copy sources and poison copy and write destinations before
     * eviction. Each destination differs from the expected result. */
    if (ENABLE(0)) {
        capture_pattern(ADDR(0x91000000u), SIZE(512u << 10));
        capture_pattern(ADDR(0x92000000u), SIZE(512u << 10));
        capture_pattern(ADDR(0x93000000u), SIZE(512u << 10));
        capture_pattern(ADDR(0x94000000u), SIZE(512u << 10));
    }
    if (ENABLE(1)) {
        capture_pattern(ADDR(0x99000000u), SIZE(512u << 10));
        capture_pattern(ADDR(0x9a000000u), SIZE(512u << 10));
    }
    if (ENABLE(4))
        capture_pattern(ADDR(0x9b000000u), SIZE(8u << 20));
    if (ENABLE(3)) {
        capture_pattern(ADDR(0x95000000u), SIZE(8u << 20));
        capture_pattern(ADDR(0x96000000u), SIZE(8u << 20));
        capture_pattern(ADDR(0x97000000u), SIZE(8u << 20));
        capture_pattern(ADDR(0x98090000u) + 64, SIZE(8u << 20));
    }
    if (ENABLE(6)) {
        capture_pattern(ADDR(0xa9000000u), SIZE(8u << 20));
        capture_pattern(ADDR(0xab000000u), SIZE(8u << 20));
    }
    if (ENABLE(7)) {
        capture_pattern(ADDR(0xb0000000u), SIZE(8u << 20));
        capture_pattern(ADDR(0xb2000000u), SIZE(8u << 20));
    }
    capture_sink = capture_read((volatile uint64_t *) ADDR(0x90800000u), SIZE(4u << 20) / 8);
    if (ENABLE(0)) {
        run("copy_clean", 0, Copy, ADDR(0x91000000u), ADDR(0x93000000u), SIZE(512u << 10), 0, 0);
        run("copy_dirty", 0, Copy, ADDR(0x92000000u), ADDR(0x94000000u), SIZE(512u << 10), 1, 0);
    }
    if (ENABLE(1)) {
        run("write_clean", 0, Write, 0, ADDR(0x99000000u), SIZE(512u << 10), 0, 0);
        run("write_dirty", 0, Write, 0, ADDR(0x9a000000u), SIZE(512u << 10), 1, 0);
    }
    if (ENABLE(2)) {
        run("read_clean", 0, Read, ADDR(0x9c000000u), 0, SIZE(512u << 10), 0, 0);
        run("read_dirty", 0, Read, ADDR(0x9d000000u), 0, SIZE(512u << 10), 1, 0);
    }
    if (ENABLE(3)) {
        run("copy_steady_h1",
            "copy_steady_h2",
            Copy,
            ADDR(0x95000000u),
            ADDR(0x97000000u),
            SIZE(4u << 20),
            0,
            0);
        run("copy_offset_h1",
            "copy_offset_h2",
            Copy,
            ADDR(0x96000000u),
            ADDR(0x98090000u) + 64,
            SIZE(4u << 20),
            0,
            0);
    }
    if (ENABLE(4)) {
        run("write_steady_h1",
            "write_steady_h2",
            Write,
            0,
            ADDR(0x9b000000u),
            SIZE(4u << 20),
            0,
            0);
        run("read_steady_h1", "read_steady_h2", Read, ADDR(0x9e000000u), 0, SIZE(4u << 20), 0, 0);
    }
    if (ENABLE(5)) {
        run("chase_l2", 0, Chase, ADDR(0x9f000000u), 0, SIZE(1u << 20), 0, 0);
        run("chase_dram", 0, Chase, ADDR(0xa0000000u), 0, SIZE(64u << 20), 0, 0);
        run("chase_dram_dirty", 0, Chase, ADDR(0xa4000000u), 0, SIZE(64u << 20), 1, 0);
    }
    if (ENABLE(6)) {
        run("copy_dma_h1",
            "copy_dma_h2",
            Copy,
            ADDR(0xa9000000u),
            ADDR(0xab000000u),
            SIZE(4u << 20),
            0,
            1);
        run("read_dma_h1", "read_dma_h2", Read, ADDR(0xad000000u), 0, SIZE(4u << 20), 0, 1);
        run("stride16_dma", 0, Stride16, ADDR(0xb8000000u), 0, SIZE(4u << 20), 0, 1);
        run("stride32_dma", 0, Stride32, ADDR(0xb8000000u), 0, SIZE(4u << 20), 0, 1);
    }
    if (ENABLE(7)) {
        run("copy_dmap_h1",
            "copy_dmap_h2",
            Copy,
            ADDR(0xb0000000u),
            ADDR(0xb2000000u),
            SIZE(4u << 20),
            0,
            2);
        run("read_dmap_h1", "read_dmap_h2", Read, ADDR(0xb4000000u), 0, SIZE(4u << 20), 0, 2);
        run("stride16_dmap", 0, Stride16, ADDR(0xba000000u), 0, SIZE(4u << 20), 0, 2);
        run("stride32_dmap", 0, Stride32, ADDR(0xba000000u), 0, SIZE(4u << 20), 0, 2);
    }
    if (ENABLE(8)) {
        run("stride16", 0, Stride16, ADDR(0xbc000000u), 0, SIZE(4u << 20), 0, 0);
        run("stride32", 0, Stride32, ADDR(0xbc000000u), 0, SIZE(4u << 20), 0, 0);
    }
    uart_printf(failures || trap_failure ? "<<FAIL>>\n" : "<<PASS>>\n");
    return failures || trap_failure;
}
