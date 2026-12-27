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

/**
 * DMA coherence torture using hw/rtl/cpu_and_mem/dma_test_engine.sv.
 *
 * CPU and DMA accesses must preserve dirty data and coherent cached copies.
 * The unfenced message-passing case relies on replay: a data load that
 * executes before an older status load must not retire stale data after that
 * status reports completion. Fenced message passing checks explicit ordering.
 * The atomics case races LR/SC loops, AMOs and evictions of dirty lines
 * against engine writes to the same lines.
 * Directed store cases check local loads during an independent store miss
 * and alternating stores on both sides of replacement and a coherent fill.
 *
 * Buffers use fixed cached-DDR addresses in both memory tiers. Each case
 * checks data or completion behavior and contributes to <<PASS>> or <<FAIL>>.
 * A second pass repeats copy, byte-masked fill, message-passing, AMO, abort
 * and stress cases with DMA_ENGINE_MODE_BURST, so each line moves as a
 * four-beat AXI burst. Their names carry a _burst suffix.
 */
#include <stdint.h>

#include "aplic.h"
#include "csr.h"
#include "dma_engine.h"
#include "trap.h"
#include "uart.h"

#ifndef MCAUSE_INTERRUPT_BIT
#define MCAUSE_INTERRUPT_BIT (1ul << 63)
#endif
#ifndef INT_MEI
#define INT_MEI 11ul
#endif

#define LINE_BYTES 32u
#define LINE_WORDS (LINE_BYTES / 4u)

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 30
#endif

/* Scale iterations with EXTRA_CFLAGS=-DDMA_TORTURE_SCALE=<n>. */
#ifndef DMA_TORTURE_SCALE
#define DMA_TORTURE_SCALE 1u
#endif
#define CORR_ROUNDS (12u * DMA_TORTURE_SCALE)
#define MP_ROUNDS (24u * DMA_TORTURE_SCALE)
#define AMO_ROUNDS (16u * DMA_TORTURE_SCALE)
#define STRESS_ROUNDS (20u * DMA_TORTURE_SCALE)
#define ATOMIC_ROUNDS (64u * DMA_TORTURE_SCALE)

/* Buffers in cached DDR at fixed absolute addresses (16 MiB into the
 * region, above every image), line aligned. Absolute pointers, like
 * ddr_test's, because medany code in low BRAM cannot reach addresses this far
 * into DDR with PC-relative addressing; the app initializes every buffer it
 * uses. */
#define BUF_WORDS 256u /* 1 KiB: 32 lines */
#define DDR_SCRATCH 0x81000000u
static volatile uint32_t *const g_src = (volatile uint32_t *) (DDR_SCRATCH + 0x0000u);
static volatile uint32_t *const g_dst = (volatile uint32_t *) (DDR_SCRATCH + 0x1000u);
static volatile uint32_t *const g_line = (volatile uint32_t *) (DDR_SCRATCH + 0x2000u);
static volatile uint32_t *const g_mp = (volatile uint32_t *) (DDR_SCRATCH + 0x2100u);
static volatile uint32_t *const g_amo = (volatile uint32_t *) (DDR_SCRATCH + 0x2200u);
static volatile uint32_t *const g_stress = (volatile uint32_t *) (DDR_SCRATCH + 0x3000u);

/* The atomics case uses ATOMIC_BLOCKS 4 KiB blocks. In each, the engine fills
 * 8 to 15 lines that end in words 0..5 of the block's target line (line 32),
 * then writes a status word in line 64; the CPU owns the target's words 6 and
 * 7. Lines a multiple of the L1D size from the target share its L1D set, and
 * the three lines a quarter of that apart share it in the 4-way L1D. */
#define ATOMIC_BLOCKS 4u
#define ATOMIC_BASE (DDR_SCRATCH + 0x8000u)
#define EVICT_LINES 8u
#define L1D_BYTES (128u * 1024u)
static volatile uint32_t *atomic_target(uint32_t b)
{
    return (volatile uint32_t *) (uintptr_t) (ATOMIC_BASE + b * 0x1000u + 32u * LINE_BYTES);
}
static volatile uint32_t *atomic_status(uint32_t b)
{
    return (volatile uint32_t *) (uintptr_t) (ATOMIC_BASE + b * 0x1000u + 64u * LINE_BYTES);
}
static volatile uint32_t *evict_line(volatile uint32_t *line, uint32_t k)
{
    return (volatile uint32_t *) ((uintptr_t) line + k * L1D_BYTES);
}
static volatile uint32_t *way_line(volatile uint32_t *line, uint32_t j)
{
    return (volatile uint32_t *) ((uintptr_t) line + j * (L1D_BYTES / 4u));
}

static uint32_t g_failures;
/* Mode bits added to every transfer: DMA_ENGINE_MODE_BURST in the second pass. */
static uint32_t g_mode_extra;
volatile uint32_t g_irq_count;
volatile uint32_t g_irq_status;
volatile uint32_t g_irq_data;
volatile uint32_t g_spurious;

static uint32_t pa(volatile void *p)
{
    return (uint32_t) (uintptr_t) p;
}

static void check(const char *name, int ok)
{
    const char *pass = g_mode_extra ? "_burst" : "";
    if (ok) {
        uart_printf("%s%s OK\n", name, pass);
    } else {
        uart_printf("%s%s FAIL\n", name, pass);
        g_failures++;
    }
}

/* Bound synchronous BUSY polling even if the engine never completes. */
static uint32_t wait_for_engine(void)
{
    const uint32_t poll_limit = 200000u;
    uint32_t status = dma_engine_status();
    for (uint32_t polls = 1; (status & DMA_ENGINE_STATUS_BUSY) && polls < poll_limit; polls++)
        status = dma_engine_status();
    if (status & DMA_ENGINE_STATUS_BUSY) {
        disable_interrupts();
        uart_printf("DMA still busy after %u polls: status=%x\n", poll_limit, status);
        uart_puts("<<FAIL>>\n");
        for (;;) {
            __asm__ volatile("wfi");
        }
    }
    return status;
}

static uint32_t run_engine(uint32_t src,
                           uint32_t dst,
                           uint32_t len,
                           uint32_t mode,
                           uint32_t pattern,
                           uint32_t status_addr,
                           uint32_t status_value)
{
    dma_engine_setup(src, dst, len, mode | g_mode_extra, pattern, status_addr, status_value);
    dma_engine_start();
    return wait_for_engine();
}

static void start_engine(uint32_t src,
                         uint32_t dst,
                         uint32_t len,
                         uint32_t mode,
                         uint32_t pattern,
                         uint32_t status_addr,
                         uint32_t status_value)
{
    dma_engine_setup(src, dst, len, mode | g_mode_extra, pattern, status_addr, status_value);
    dma_engine_start();
}

static void test_fill_byte_masks(void)
{
    static const struct {
        uint32_t offset;
        uint32_t length;
    } cases[] = {
        {12u, 3u * LINE_BYTES},      /* unaligned line, whole words */
        {13u, 3u * LINE_BYTES},      /* byte start, word-multiple length */
        {12u, 2u * LINE_BYTES + 7u}, /* word start, byte length */
        {29u, 2u * LINE_BYTES + 6u}, /* byte start and length */
        {31u, 2u * LINE_BYTES + 1u}, /* exclusive end on a line boundary */
    };
    const uint32_t pattern = 0x96ef34f8u;
    const volatile uint8_t *const bytes = (const volatile uint8_t *) g_dst;
    const uint32_t window = 6u * LINE_BYTES;
    int ok = 1;
    for (unsigned i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
        for (uint32_t w = 0; w < window / 4u; w++)
            g_dst[w] = 0xa7a7a7a7u;
        uint32_t first = LINE_BYTES + cases[i].offset;
        uint32_t end = first + cases[i].length;
        uint32_t status =
            run_engine(0, pa(g_dst) + first, cases[i].length, DMA_ENGINE_MODE_FILL, pattern, 0, 0);
        uint32_t lines = dma_engine_read(DMA_ENGINE_LINES);
        __asm__ volatile("fence i, rw" ::: "memory");
        dma_engine_ack();
        if ((status & (DMA_ENGINE_STATUS_DONE | DMA_ENGINE_STATUS_ERROR)) !=
                DMA_ENGINE_STATUS_DONE ||
            lines != (end - 1u) / LINE_BYTES - first / LINE_BYTES + 1u) {
            uart_printf("fill byte masks case=%u status=%x lines=%u\n", i, status, lines);
            ok = 0;
        }
        for (uint32_t b = 0; b < window; b++) {
            uint8_t want = 0xa7u;
            if (b >= first && b < end) {
                uint32_t word = pattern + (b / 4u - first / 4u);
                want = (uint8_t) (word >> (8u * (b % 4u)));
            }
            uint8_t got = bytes[b];
            if (got != want) {
                uart_printf("fill byte masks case=%u byte=%u got=%x want=%x\n",
                            i,
                            b,
                            (unsigned) got,
                            (unsigned) want);
                ok = 0;
                break;
            }
        }
    }
    check("fill_byte_masks", ok);
}

static void test_local_store_install(void)
{
    volatile uint32_t *const cold = (volatile uint32_t *) (DDR_SCRATCH + 0x5000u);
    volatile uint64_t *const hot = (volatile uint64_t *) (DDR_SCRATCH + 0x5040u);
    const uint64_t guard = 0x751d9fc400000000ull;
    int ok = 1;
    *hot = guard;
    hot[1] = ~guard;
    *cold = 0;
    for (unsigned round = 1; round <= 12; round++) {
        /* Drop the cold line and bring the separate hot dword into L0. A
         * word store to the hot line changes only its low half. Dependent
         * loads sample that word while the cold store needs ownership. */
        __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2\n"
                         "fence rw, rw"
                         :
                         : "r"(cold)
                         : "memory");
        (void) *hot;
        uint32_t word = 0xc12e0000u | (round << 4);
        uint32_t cold_word = 0x8d4e0000u | round;
        uint64_t first, hit, forward, addr;
        __asm__ volatile(
            "sw %[cv], 0(%[cold])\n"
            "sw %[v], 0(%[hot])\n"
            "ld %[first], 0(%[hot])\n"
            "andi %[addr], %[first], 8\n"
            "add %[addr], %[addr], %[hot]\n"
            "ld %[hit], 0(%[addr])\n"
            "andi %[addr], %[hit], 8\n"
            "add %[addr], %[addr], %[hot]\n"
            "ld %[hit], 0(%[addr])\n"
            "addi %[addr], %[hit], 1\n"
            "sw %[addr], 0(%[hot])\n"
            "lwu %[fwd], 0(%[hot])"
            : [first] "=&r"(first), [hit] "=&r"(hit), [fwd] "=&r"(forward), [addr] "=&r"(addr)
            : [cold] "r"(cold), [hot] "r"(hot), [cv] "r"(cold_word), [v] "r"(word)
            : "memory");
        __asm__ volatile("fence rw, rw" ::: "memory");
        uint64_t expected = guard | word;
        uint32_t installed = *cold;
        uint64_t local = *hot;
        if (first != expected || hit != expected || forward != word + 1u ||
            installed != cold_word || local != expected + 1u) {
            uart_printf("local store install round=%u cold=%x/%x hot=%lx/%lx\n",
                        round,
                        installed,
                        cold_word,
                        local,
                        expected + 1u);
            uart_printf(
                "  first=%lx hit=%lx forward=%lx want=%lx\n", first, hit, forward, expected);
            ok = 0;
            break;
        }
    }
    check("local_store_install", ok);
}

static int check_store_way_lines(const volatile uint32_t *a,
                                 const volatile uint32_t *b,
                                 uint32_t va,
                                 uint32_t vb,
                                 uint32_t dma_word,
                                 unsigned round)
{
    for (uint32_t w = 0; w < LINE_WORDS; w++) {
        uint32_t want_a = w <= 4 ? va : 0x46a37cebu + w;
        if (w == 6)
            want_a = dma_word;
        uint32_t want_b = w <= 4 ? vb : 0xb079d830u + w;
        uint32_t got_a = a[w];
        uint32_t got_b = b[w];
        if (got_a != want_a || got_b != want_b) {
            uart_printf("store way round=%u word=%u a=%x/%x b=%x/%x\n",
                        round,
                        w,
                        got_a,
                        want_a,
                        got_b,
                        want_b);
            return 0;
        }
    }
    return 1;
}

static void test_store_way_reuse(void)
{
    volatile uint32_t *const a = (volatile uint32_t *) (DDR_SCRATCH + 0x6000u);
    volatile uint32_t *const b = evict_line(a, 1);
    uint32_t dma_word = 0x46a37cf1u;
    int ok = 1;
    for (uint32_t w = 0; w < LINE_WORDS; w++) {
        a[w] = 0x46a37cebu + w;
        b[w] = 0xb079d830u + w;
    }
    for (unsigned round = 1; round <= 4; round++) {
        uint32_t va = 0x1a200000u | round;
        uint32_t vb = 0x2b300000u | round;
        /* Establish Modified ownership of both lines, including after eviction. */
        a[4] = va;
        b[4] = vb;
        __asm__ volatile("fence rw, rw\n"
                         "sw %[va], 0(%[a])\n"
                         "sw %[vb], 0(%[b])\n"
                         "sw %[va], 4(%[a])\n"
                         "sw %[vb], 4(%[b])\n"
                         "sw %[va], 8(%[a])\n"
                         "sw %[vb], 8(%[b])\n"
                         "sw %[va], 12(%[a])\n"
                         "sw %[vb], 12(%[b])\n"
                         "fence rw, rw"
                         :
                         : [a] "r"(a), [b] "r"(b), [va] "r"(va), [vb] "r"(vb)
                         : "memory");
        ok = check_store_way_lines(a, b, va, vb, dma_word, round);
        if (!ok || round == 4)
            break;

        /* Dirty more congruent lines than the set can hold before DMA changes
         * one word. Check both lines' data again as they are brought back. */
        for (uint32_t k = 2; k < EVICT_LINES + 2u; k++)
            evict_line(a, k)[0] = 0xf01d0000u | (round << 8) | k;
        dma_word = 0xd4450000u | round;
        uint32_t status = run_engine(0, pa(&a[6]), 4, DMA_ENGINE_MODE_FILL, dma_word, 0, 0);
        __asm__ volatile("fence i, rw" ::: "memory");
        dma_engine_ack();
        if ((status & (DMA_ENGINE_STATUS_DONE | DMA_ENGINE_STATUS_ERROR)) !=
            DMA_ENGINE_STATUS_DONE) {
            uart_printf("store way DMA round=%u status=%x\n", round, status);
            ok = 0;
            break;
        }
        ok = check_store_way_lines(a, b, va, vb, dma_word, round);
        if (!ok)
            break;
    }
    check("store_way_reuse", ok);
}

/* No claim or ACK between these two zero-length fills. */
static void test_irq_restart(void)
{
    disable_interrupts();
    uint32_t first = run_engine(
        0, DDR_SCRATCH, 0, DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_IRQ, 0x11223344u, 0, 0);
    dma_engine_write(DMA_ENGINE_MODE, DMA_ENGINE_MODE_FILL);
    dma_engine_start();
    uint32_t second = wait_for_engine();
    uint32_t lines = dma_engine_read(DMA_ENGINE_LINES);
    dma_engine_ack();
    check("irq_restart",
          first == (DMA_ENGINE_STATUS_DONE | DMA_ENGINE_STATUS_IRQ) &&
              second == DMA_ENGINE_STATUS_DONE && lines == 0);
}

/* Use fresh cached lines on every trial, with the lower guard at DDR_SCRATCH. */
static void test_copy_order(const char *name, uint32_t src, uint32_t dst)
{
    volatile uint32_t *const data = (volatile uint32_t *) DDR_SCRATCH;
    const uint32_t copy_base = DDR_SCRATCH + LINE_BYTES;
    uint32_t expected[] = {0xDEADBEEFu,
                           0x11111111u,
                           0x22222222u,
                           0x33333333u,
                           0x44444444u,
                           0x55555555u,
                           0x66666666u,
                           0xCAFEBABEu};
    for (uint32_t i = 0; i < 8 * LINE_WORDS; i++)
        data[i] = expected[i / LINE_WORDS];
    __asm__ volatile("fence w,o" ::: "memory");
    uint32_t status = run_engine(copy_base + src * LINE_BYTES,
                                 copy_base + dst * LINE_BYTES,
                                 2 * LINE_BYTES,
                                 DMA_ENGINE_MODE_COPY,
                                 0,
                                 0,
                                 0);
    uint32_t lines = dma_engine_read(DMA_ENGINE_LINES);
    __asm__ volatile("fence i,r" ::: "memory");
    /* Each read sees the previous write, including when dst == src + 1. */
    expected[dst + 1] = expected[src + 1];
    expected[dst + 2] = expected[src + 2];
    int ok = status == DMA_ENGINE_STATUS_DONE && lines == 2;
    for (uint32_t i = 0; i < 8 * LINE_WORDS; i++)
        ok &= data[i] == expected[i / LINE_WORDS];
    dma_engine_ack();
    uart_printf("%s: dst=%x,%x status=%x lines=%u\n",
                name,
                data[(dst + 1) * LINE_WORDS],
                data[(dst + 2) * LINE_WORDS],
                status,
                lines);
    check(name, ok);
}

/* ---- copy: dirty CPU data into the engine, engine data over CPU copies ---- */
static void test_copy(void)
{
    /* The CPU writes the source (dirty in the L1D) and reads the destination
     * (resident in the L1D and the L0), then the engine copies with a length
     * that leaves partial lines at both ends. */
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        g_src[i] = 0xA5000000u + i;
        g_dst[i] = 0x5A000000u + i;
    }
    uint32_t sum = 0;
    for (uint32_t i = 0; i < BUF_WORDS; i++)
        sum += g_dst[i];
    const uint32_t off = 12u; /* bytes: starts inside a line */
    const uint32_t len = 25u * LINE_BYTES + 7u;
    uint32_t status =
        run_engine(pa(g_src) + off, pa(g_dst) + off, len, DMA_ENGINE_MODE_COPY, 0, 0, 0);
    int ok = (status & DMA_ENGINE_STATUS_DONE) && !(status & DMA_ENGINE_STATUS_ERROR);
    if (!ok) {
        uart_printf("copy: status=%x lines=%u src=%x dst=%x len=%u mode=%x\n",
                    status,
                    dma_engine_read(DMA_ENGINE_LINES),
                    dma_engine_read(DMA_ENGINE_SRC),
                    dma_engine_read(DMA_ENGINE_DST),
                    dma_engine_read(DMA_ENGINE_LEN),
                    dma_engine_read(DMA_ENGINE_MODE));
    }
    volatile uint8_t *sb = (volatile uint8_t *) g_src;
    volatile uint8_t *db = (volatile uint8_t *) g_dst;
    for (uint32_t b = 0; b < BUF_WORDS * 4u; b++) {
        uint8_t want = (b >= off && b < off + len)
                           ? sb[b]
                           : (uint8_t) ((0x5A000000u + b / 4u) >> (8u * (b % 4u)));
        if (db[b] != want) {
            if (ok)
                uart_printf("copy byte %u: got %02x want %02x\n", b, db[b], want);
            ok = 0;
        }
    }
    check("copy", ok && sum != 0);
    dma_engine_ack();
}

/* ---- corr: successive loads of one address never go backwards ---- */
static void test_corr(void)
{
    g_line[0] = 0;
    uint32_t last = 0;
    int ok = 1;
    for (uint32_t r = 1; r <= CORR_ROUNDS; r++) {
        /* Fill the whole line with r + word index; word 0 carries r. */
        start_engine(0, pa(g_line), LINE_BYTES, DMA_ENGINE_MODE_FILL, r, 0, 0);
        for (uint32_t k = 0; k < 64u; k++) {
            uint32_t a = g_line[0];
            uint32_t b = g_line[0];
            if (a < last || b < a || b > r) {
                uart_printf("corr r=%u a=%u b=%u last=%u\n", r, a, b, last);
                ok = 0;
            }
            last = b;
        }
        wait_for_engine();
        dma_engine_ack();
        if (g_line[0] != r || g_line[7] != r + 7u)
            ok = 0;
        last = r;
    }
    check("corr", ok);
}

/* ---- mp: status after data, read status then data without a dependency ---- */
static void test_mp(int with_fence)
{
    volatile uint32_t *data = &g_mp[0];
    volatile uint32_t *status = &g_mp[LINE_WORDS]; /* the next line */
    *data = 0;
    *status = 0;
    int ok = 1;
    uint32_t violations = 0;
    for (uint32_t r = 1; r <= MP_ROUNDS; r++) {
        /* Engine: fill data's line with r (data = r), then status = r. */
        start_engine(0,
                     pa(data),
                     LINE_BYTES,
                     DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_STATUS,
                     r,
                     pa(status),
                     r);
        for (uint32_t k = 0; k < 96u; k++) {
            uint32_t s, d;
            if (with_fence) {
                __asm__ volatile("lw %0, 0(%2)\n"
                                 "fence r, r\n"
                                 "lw %1, 0(%3)\n"
                                 : "=&r"(s), "=&r"(d)
                                 : "r"(status), "r"(data)
                                 : "memory");
            } else {
                __asm__ volatile("lw %0, 0(%2)\n"
                                 "lw %1, 0(%3)\n"
                                 : "=&r"(s), "=&r"(d)
                                 : "r"(status), "r"(data)
                                 : "memory");
            }
            /* Seeing status r implies the data of round r or later. */
            if (d < s)
                violations++;
        }
        wait_for_engine();
        dma_engine_ack();
        if (*status != r || *data != r)
            ok = 0;
    }
    if (violations) {
        uart_printf("mp%s: %u stale data reads after a fresh status\n",
                    with_fence ? "_fence" : "",
                    violations);
        ok = 0;
    }
    check(with_fence ? "mp_fence" : "mp", ok);
}

/* ---- lrsc ---- */
static uint32_t sc_word(volatile uint32_t *p, uint32_t v)
{
    uint32_t fail;
    __asm__ volatile("sc.w %0, %2, (%1)" : "=&r"(fail) : "r"(p), "r"(v) : "memory");
    return fail;
}
static uint32_t lr_word(volatile uint32_t *p)
{
    uint32_t v;
    __asm__ volatile("lr.w %0, (%1)" : "=&r"(v) : "r"(p) : "memory");
    return v;
}
static void test_lrsc(void)
{
    g_line[0] = 100;
    /* No DMA: LR/SC succeeds. */
    (void) lr_word(&g_line[0]);
    uint32_t fail_plain = sc_word(&g_line[0], 101);
    /* A DMA write to the reserved line between LR and SC: SC must fail. */
    (void) lr_word(&g_line[0]);
    (void) run_engine(0, pa(g_line), LINE_BYTES, DMA_ENGINE_MODE_FILL, 200, 0, 0);
    dma_engine_ack();
    uint32_t fail_dma = sc_word(&g_line[0], 102);
    uint32_t v = g_line[0];
    /* A DMA write to another line leaves the reservation alone. */
    (void) lr_word(&g_line[0]);
    (void) run_engine(0, pa(g_mp), LINE_BYTES, DMA_ENGINE_MODE_FILL, 300, 0, 0);
    dma_engine_ack();
    uint32_t fail_other = sc_word(&g_line[0], 103);
    check("lrsc",
          fail_plain == 0 && fail_dma != 0 && v == 200 && fail_other == 0 && g_line[0] == 103);
}

/* ---- amo: increments on word 0 while the engine rewrites words 2..7 ---- */
static void test_amo(void)
{
    for (uint32_t i = 0; i < LINE_WORDS; i++)
        g_amo[i] = 0;
    int ok = 1;
    uint32_t expected = 0;
    for (uint32_t r = 1; r <= AMO_ROUNDS; r++) {
        /* Engine writes bytes [8, 32) of the line: word w (2..7) gets
         * r + (w - 2), because PATTERN counts from the word holding DST. */
        start_engine(0, pa(g_amo) + 8u, LINE_BYTES - 8u, DMA_ENGINE_MODE_FILL, r, 0, 0);
        for (uint32_t k = 0; k < 32u; k++) {
            uint32_t old;
            __asm__ volatile("amoadd.w %0, %2, (%1)"
                             : "=&r"(old)
                             : "r"(&g_amo[0]), "r"(1u)
                             : "memory");
            if (old != expected)
                ok = 0;
            expected++;
        }
        wait_for_engine();
        dma_engine_ack();
        for (uint32_t w = 2; w < LINE_WORDS; w++) {
            if (g_amo[w] != r + (w - 2u))
                ok = 0;
        }
    }
    check("amo", ok && g_amo[0] == expected);
}

/* ---- irq: the completion interrupt follows the status write ---- */
__attribute__((noinline, used)) void dma_irq_c(void)
{
    uint32_t claim = aplic_claim_machine();
    if (claim == DMA_ENGINE_APLIC_SOURCE) {
        g_irq_status = dma_engine_status();
        g_irq_data = g_mp[0];
        g_irq_count++;
        dma_engine_ack(); /* drops the level */
    } else {
        g_spurious++;
    }
}

__attribute__((naked, aligned(4))) static void dma_irq_entry(void)
{
    __asm__ volatile("addi sp, sp, -128\n"
                     "sd ra, 0(sp)\n sd t0, 8(sp)\n sd t1, 16(sp)\n sd t2, 24(sp)\n"
                     "sd a0, 32(sp)\n sd a1, 40(sp)\n sd a2, 48(sp)\n sd a3, 56(sp)\n"
                     "sd a4, 64(sp)\n sd a5, 72(sp)\n sd a6, 80(sp)\n sd a7, 88(sp)\n"
                     "sd t3, 96(sp)\n sd t4, 104(sp)\n sd t5, 112(sp)\n sd t6, 120(sp)\n"
                     "csrr t0, mcause\n"
                     "bgez t0, 1f\n"
                     "call dma_irq_c\n"
                     "j 2f\n"
                     "1:\n"
                     "la t0, g_spurious\n lw t1, 0(t0)\n addi t1, t1, 1\n sw t1, 0(t0)\n"
                     "csrr t0, mepc\n addi t0, t0, 4\n csrw mepc, t0\n"
                     "2:\n"
                     "ld ra, 0(sp)\n ld t0, 8(sp)\n ld t1, 16(sp)\n ld t2, 24(sp)\n"
                     "ld a0, 32(sp)\n ld a1, 40(sp)\n ld a2, 48(sp)\n ld a3, 56(sp)\n"
                     "ld a4, 64(sp)\n ld a5, 72(sp)\n ld a6, 80(sp)\n ld a7, 88(sp)\n"
                     "ld t3, 96(sp)\n ld t4, 104(sp)\n ld t5, 112(sp)\n ld t6, 120(sp)\n"
                     "addi sp, sp, 128\n"
                     "mret\n");
}

static void test_irq(void)
{
    g_mp[0] = 0;
    g_mp[LINE_WORDS] = 0;
    g_irq_count = 0;
    set_trap_handler(&dma_irq_entry);
    if (!aplic_enable_machine_source(DMA_ENGINE_APLIC_SOURCE)) {
        check("irq: APLIC source setup", 0);
        return;
    }
    enable_external_interrupt();
    enable_interrupts();
    start_engine(0,
                 pa(g_mp),
                 LINE_BYTES,
                 DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_STATUS | DMA_ENGINE_MODE_IRQ,
                 0x77u,
                 pa(&g_mp[LINE_WORDS]),
                 0x1234u);
    uint32_t spins = 0;
    while (g_irq_count == 0 && spins < 200000u)
        spins++;
    disable_interrupts();
    disable_external_interrupt();
    aplic_disable_machine_source(DMA_ENGINE_APLIC_SOURCE);
    int ok = g_irq_count == 1 && (g_irq_status & DMA_ENGINE_STATUS_DONE) &&
             (g_irq_status & DMA_ENGINE_STATUS_IRQ) && g_irq_data == 0x77u &&
             g_mp[LINE_WORDS] == 0x1234u && g_spurious == 0;
    if (!ok) {
        uart_printf("irq: count=%u status=%x data=%x word=%x spurious=%u\n",
                    g_irq_count,
                    g_irq_status,
                    g_irq_data,
                    g_mp[LINE_WORDS],
                    g_spurious);
    }
    check("irq", ok);
}

/* ---- abort: quiesce, then reuse the buffer ---- */
static void test_abort(void)
{
    for (uint32_t i = 0; i < BUF_WORDS; i++)
        g_dst[i] = 0;
    start_engine(0, pa(g_dst), BUF_WORDS * 4u, DMA_ENGINE_MODE_FILL, 0x9000u, 0, 0);
    dma_engine_write(DMA_ENGINE_CTRL, DMA_ENGINE_CTRL_ABORT);
    uint32_t status = wait_for_engine();
    uint32_t lines = dma_engine_read(DMA_ENGINE_LINES);
    int ok = (status & DMA_ENGINE_STATUS_ERROR) && !(status & DMA_ENGINE_STATUS_DONE) &&
             lines < BUF_WORDS / LINE_WORDS;
    dma_engine_ack();
    /* Every line the engine reported complete carries the pattern; none of
     * the others does. */
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        uint32_t want = (i < lines * LINE_WORDS) ? 0x9000u + i : 0u;
        if (g_dst[i] != want)
            ok = 0;
    }
    /* Reuse: a full fill lands everywhere. */
    status = run_engine(0, pa(g_dst), BUF_WORDS * 4u, DMA_ENGINE_MODE_FILL, 0xA000u, 0, 0);
    dma_engine_ack();
    if (!(status & DMA_ENGINE_STATUS_DONE))
        ok = 0;
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        if (g_dst[i] != 0xA000u + i)
            ok = 0;
    }
    check("abort", ok);
}

/* ---- reprogram: writes while BUSY belong to the next transfer ---- */
static void test_reprogram(void)
{
    /* Reprogram while a fill runs. It must retain its latched parameters;
     * the next transfer has length 0 and writes only the new status word. */
    for (uint32_t i = 0; i < BUF_WORDS; i++)
        g_dst[i] = 0;
    g_line[0] = 0;
    g_line[1] = 0;
    start_engine(0,
                 pa(g_dst),
                 BUF_WORDS * 4u,
                 DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_STATUS,
                 0x4000u,
                 pa(&g_line[0]),
                 0x51u);
    dma_engine_setup(
        pa(g_src), pa(g_src), 0, DMA_ENGINE_MODE_STATUS, 0xBADu, pa(&g_line[1]), 0x52u);
    uint32_t status = wait_for_engine();
    dma_engine_ack();
    int ok = (status & DMA_ENGINE_STATUS_DONE) && !(status & DMA_ENGINE_STATUS_ERROR) &&
             g_line[0] == 0x51u && g_line[1] == 0;
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        if (g_dst[i] != 0x4000u + i)
            ok = 0;
    }
    /* The rewritten registers run as programmed. */
    dma_engine_start();
    status = wait_for_engine();
    dma_engine_ack();
    ok = ok && (status & DMA_ENGINE_STATUS_DONE) && g_line[1] == 0x52u && g_line[0] == 0x51u;
    check("reprogram", ok);
}

/* ---- abort_read: an abort in a copy's read phase writes nothing ---- */
static void test_abort_read(void)
{
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        g_src[i] = 0xC0DE0000u + i;
        g_dst[i] = 0;
    }
    /* The abort lands while the engine's first source read is outstanding
     * (the START write and the ABORT write are back to back), so the read's
     * data must be dropped: no destination line may be written. With the
     * interrupt enabled the abort still raises it, with ERROR set. */
    g_irq_count = 0;
    set_trap_handler(&dma_irq_entry);
    if (!aplic_enable_machine_source(DMA_ENGINE_APLIC_SOURCE)) {
        check("abort_read: APLIC source setup", 0);
        return;
    }
    enable_external_interrupt();
    enable_interrupts();
    dma_engine_setup(pa(g_src),
                     pa(g_dst),
                     BUF_WORDS * 4u,
                     DMA_ENGINE_MODE_COPY | DMA_ENGINE_MODE_IRQ | g_mode_extra,
                     0,
                     0,
                     0);
    dma_engine_start();
    dma_engine_write(DMA_ENGINE_CTRL, DMA_ENGINE_CTRL_ABORT);
    (void) wait_for_engine(); /* the handler's ack may already have cleared the flags */
    uint32_t lines = dma_engine_read(DMA_ENGINE_LINES);
    uint32_t spins = 0;
    while (g_irq_count == 0 && spins < 200000u)
        spins++;
    disable_interrupts();
    disable_external_interrupt();
    aplic_disable_machine_source(DMA_ENGINE_APLIC_SOURCE);
    int ok = lines == 0 && g_irq_count == 1 && (g_irq_status & DMA_ENGINE_STATUS_ERROR) &&
             !(g_irq_status & DMA_ENGINE_STATUS_DONE);
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        if (g_dst[i] != 0)
            ok = 0;
    }
    if (!ok)
        uart_printf(
            "abort_read: lines=%u irqs=%u irq_status=%x\n", lines, g_irq_count, g_irq_status);
    check("abort_read", ok);
}

/* ---- aperture ---- */
static void test_aperture(void)
{
    /* Both linker scripts keep the stack in low BRAM, outside the DMA
     * aperture. Static data would be a legal destination in the DDR tier. */
    volatile uint32_t stack_canary = 0xC0FFEE11u;
    uint32_t status = run_engine(0, pa(&stack_canary), 4u, DMA_ENGINE_MODE_FILL, 1, 0, 0);
    int ok = (status & DMA_ENGINE_STATUS_ERROR) && !(status & DMA_ENGINE_STATUS_DONE) &&
             stack_canary == 0xC0FFEE11u;
    dma_engine_ack();
    /* In legacy mode the 32-bit address ABI can express a transfer across
     * DDR_END only for 1/2 GiB capacities. The 64-bit ABI's full-range
     * rejection is covered by pa_dma_test at every capacity. */
#if FROST_DDR_CAPACITY_LOG2_BYTES <= 31
    const uint32_t end_minus_half_line =
        (uint32_t) ((0x80000000ull + (1ull << FROST_DDR_CAPACITY_LOG2_BYTES)) - 32ull);
    status = run_engine(0, end_minus_half_line, 64u, DMA_ENGINE_MODE_FILL, 1, 0, 0);
    ok = ok && (status & DMA_ENGINE_STATUS_ERROR);
    dma_engine_ack();
#endif
    check("aperture", ok);
}

/* ---- stress: disjoint words of shared lines, software model ---- */
static uint32_t xorshift(uint32_t *s)
{
    uint32_t x = *s;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    *s = x;
    return x;
}

static void test_stress(void)
{
    static uint32_t model[BUF_WORDS];
    uint32_t seed = 0x1234567u;
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        g_stress[i] = 0;
        model[i] = 0;
    }
    int ok = 1;
    for (uint32_t r = 0; r < STRESS_ROUNDS; r++) {
        /* Each round the engine fills words 2..5 of one random line (byte
         * offset 8, length 16). */
        uint32_t line = xorshift(&seed) % (BUF_WORDS / LINE_WORDS);
        uint32_t pattern = xorshift(&seed);
        start_engine(
            0, pa(&g_stress[line * LINE_WORDS]) + 8u, 16u, DMA_ENGINE_MODE_FILL, pattern, 0, 0);
        for (uint32_t w = 2; w < 6; w++)
            model[line * LINE_WORDS + w] = pattern + (w - 2u);
        /* Meanwhile the CPU stores to words 0, 1, 6, 7 of random lines and
         * reads random words, checking against the model where the engine
         * cannot be mid-write (the final comparison covers the words it is
         * filling). */
        for (uint32_t k = 0; k < 24u; k++) {
            uint32_t l2 = xorshift(&seed) % (BUF_WORDS / LINE_WORDS);
            uint32_t w =
                (xorshift(&seed) & 1u) ? (xorshift(&seed) & 1u) : 6u + (xorshift(&seed) & 1u);
            uint32_t v = xorshift(&seed);
            g_stress[l2 * LINE_WORDS + w] = v;
            model[l2 * LINE_WORDS + w] = v;
            uint32_t rl = xorshift(&seed) % (BUF_WORDS / LINE_WORDS);
            uint32_t rw = xorshift(&seed) % LINE_WORDS;
            if (rl == line && rw >= 2 && rw < 6)
                continue;
            uint32_t got = g_stress[rl * LINE_WORDS + rw];
            if (got != model[rl * LINE_WORDS + rw]) {
                if (ok)
                    uart_printf("stress r=%u line=%u w=%u got=%x want=%x\n",
                                r,
                                rl,
                                rw,
                                got,
                                model[rl * LINE_WORDS + rw]);
                ok = 0;
            }
        }
        wait_for_engine();
        dma_engine_ack();
    }
    for (uint32_t i = 0; i < BUF_WORDS; i++) {
        if (g_stress[i] != model[i]) {
            if (ok)
                uart_printf("stress final %u got=%x want=%x\n", i, g_stress[i], model[i]);
            ok = 0;
        }
    }
    check("stress", ok);
}

/* ---- atomics: LR/SC, AMOs and evictions racing engine writes ---- */
/* Increment *p with LR/SC until the SC succeeds. In the padded form, dependent
 * adds keep the SC from the ROB head for a few cycles after the LR completes,
 * a window in which a DMA write to the line can be admitted. */
static void lrsc_increment(volatile uint32_t *p, int padded)
{
    uint32_t v, fail;
    if (padded) {
        __asm__ volatile("1: lr.w %0, (%2)\n"
                         "addiw %0, %0, 1\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "addiw %0, %0, 0\n"
                         "sc.w %1, %0, (%2)\n"
                         "bnez %1, 1b\n"
                         : "=&r"(v), "=&r"(fail)
                         : "r"(p)
                         : "memory");
    } else {
        __asm__ volatile("1: lr.w %0, (%2)\n"
                         "addiw %0, %0, 1\n"
                         "sc.w %1, %0, (%2)\n"
                         "bnez %1, 1b\n"
                         : "=&r"(v), "=&r"(fail)
                         : "r"(p)
                         : "memory");
    }
}

static uint32_t amoadd_word(volatile uint32_t *p)
{
    uint32_t old;
    __asm__ volatile("amoadd.w %0, %2, (%1)" : "=&r"(old) : "r"(p), "r"(1u) : "memory");
    return old;
}

static void test_atomics(void)
{
    uint32_t lrsc[ATOMIC_BLOCKS] = {0}, amo[ATOMIC_BLOCKS] = {0};
    uint32_t fill_lines[ATOMIC_BLOCKS] = {0}, fill_round[ATOMIC_BLOCKS] = {0};
    for (uint32_t b = 0; b < ATOMIC_BLOCKS; b++) {
        volatile uint32_t *t = atomic_target(b);
        for (uint32_t k = 1; k <= EVICT_LINES; k++)
            evict_line(t, k)[0] = 0xE1000000u + b * 64u + k;
        for (uint32_t w = 0; w < LINE_WORDS; w++)
            t[w] = 0;
        *atomic_status(b) = 0;
        for (uint32_t j = 1; j < 4u; j++)
            way_line(t, j)[0] = 0xD0000000u + b * 16u + j;
    }
    int ok = 1;
    uint32_t evictions = 0;
    for (uint32_t r = 1; r <= ATOMIC_ROUNDS; r++) {
        /* Until the CPU sees the status word, it races the fill with LR/SC
         * increments of the target's word 7 (tight or padded) or AMOs on word
         * 6. Or it dirties the target, waits until the engine has written a
         * line a few lines before the target, and evicts the target, so that
         * the engine's write can probe the target while its writeback is
         * pending. Data words carry the round in their upper half. */
        uint32_t b = r % ATOMIC_BLOCKS;
        uint32_t kind = (r / ATOMIC_BLOCKS) % 4u;
        uint32_t lines = 8u + r % 8u;
        volatile uint32_t *t = atomic_target(b);
        volatile uint32_t *status = atomic_status(b);
        if (kind == 3u) {
            if (amoadd_word(&t[6]) != amo[b]++)
                ok = 0;
            /* In a 4-way L1D, this leaves the target the set's next victim. */
            for (uint32_t j = 1; j < 4u; j++) {
                if (way_line(t, j)[0] != 0xD0000000u + b * 16u + j)
                    ok = 0;
            }
        }
        start_engine(0,
                     pa(t) - lines * LINE_BYTES,
                     lines * LINE_BYTES + 24u,
                     DMA_ENGINE_MODE_FILL | DMA_ENGINE_MODE_STATUS,
                     r << 16,
                     pa(status),
                     r);
        if (kind == 3u) {
            uint32_t ahead = 1u + evictions % 6u;
            volatile uint32_t *watch = t - ahead * LINE_WORDS;
            while (*watch != (r << 16) + (lines - ahead) * LINE_WORDS) {
            }
            uint32_t k = 1u + evictions % EVICT_LINES;
            if (evict_line(t, k)[0] != 0xE1000000u + b * 64u + k)
                ok = 0;
            evictions++;
        }
        while (*status != r) {
            if (kind < 2u) {
                lrsc_increment(&t[7], kind == 1u);
                lrsc[b]++;
            } else if (kind == 2u) {
                if (amoadd_word(&t[6]) != amo[b]++)
                    ok = 0;
            }
        }
        wait_for_engine();
        dma_engine_ack();
        fill_lines[b] = lines;
        fill_round[b] = r;
    }
    for (uint32_t b = 0; b < ATOMIC_BLOCKS; b++) {
        /* The last fill wrote (fill_round << 16) + i to its word i. */
        volatile uint32_t *t = atomic_target(b);
        volatile uint32_t *dst = t - fill_lines[b] * LINE_WORDS;
        for (uint32_t i = 0; i < fill_lines[b] * LINE_WORDS + 6u; i++) {
            if (dst[i] != (fill_round[b] << 16) + i) {
                if (ok)
                    uart_printf("atomics block=%u word=%u got=%x want=%x\n",
                                b,
                                i,
                                dst[i],
                                (fill_round[b] << 16) + i);
                ok = 0;
            }
        }
        if (t[6] != amo[b] || t[7] != lrsc[b] || *atomic_status(b) != fill_round[b]) {
            if (ok)
                uart_printf("atomics block=%u amo=%u/%u lrsc=%u/%u status=%u/%u\n",
                            b,
                            t[6],
                            amo[b],
                            t[7],
                            lrsc[b],
                            *atomic_status(b),
                            fill_round[b]);
            ok = 0;
        }
    }
    check("atomics", ok);
}

int main(void)
{
    uart_printf("\n=== dma_torture: DMA test engine vs the CPU caches ===\n");
    uart_printf("engine@%x src=%x dst=%x line=%x mp=%x amo=%x stress=%x\n",
                (uint32_t) DMA_ENGINE_BASE,
                pa(g_src),
                pa(g_dst),
                pa(g_line),
                pa(g_mp),
                pa(g_amo),
                pa(g_stress));
    uint32_t idle = dma_engine_status();
    check("idle", idle == 0);
    test_irq_restart();
    test_copy_order("forward", 0, 1);
    test_copy_order("disjoint", 0, 4);
    test_copy_order("reverse", 1, 0);
    test_copy();
    test_fill_byte_masks();
    test_corr();
    test_mp(0);
    test_mp(1);
    test_lrsc();
    test_amo();
    test_irq();
    test_abort();
    test_abort_read();
    test_reprogram();
    test_aperture();
    test_stress();
    test_atomics();
    test_local_store_install();
    test_store_way_reuse();
    g_mode_extra = DMA_ENGINE_MODE_BURST;
    test_copy();
    test_fill_byte_masks();
    test_mp(0);
    test_mp(1);
    test_amo();
    test_abort();
    test_abort_read();
    test_stress();
    g_mode_extra = 0;
    if (g_failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("%u failure(s)\n", g_failures);
        uart_printf("<<FAIL>>\n");
    }
    while (1) {
    }
    return 0;
}
