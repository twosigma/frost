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

/* Keep everything except the test accesses in BRAM. On X3 start immediately
 * after controller initialization, before any other writer uses DDR. */
#include <stdint.h>

#include "memory_error.h"
#include "timer.h"
#include "tomasulo_profile.h"
#include "trap.h"
#include "uart.h"

/* The walk reaches the last line of DDR, where an RVY design keeps its
 * capability tags. The reduced simulation fixture stays below them. */
#if defined(FROST_RVY_TAG_TABLE) && !defined(DDR_WALK_SIM)
#error ddr_walk covers all of DDR: build it for a design without RVY
#endif

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 30
#endif

#define BASE 0x80000000ul
#define LINE 64ul
#ifdef DDR_WALK_SIM
#define BYTES (256ul << 10)
/* The simulator has no board initializer. Supply its expected contents even
 * when the simulator starts RAM with random bits. No code uses this symbol. */
__attribute__((section(".ddr_rodata"), used, retain)) static const uint8_t initialized[BYTES] = {0};
#define STEP 73u /* Include both endpoints of the 512-bit beat in eight samples. */
#else
#define BYTES (1ul << FROST_DDR_CAPACITY_LOG2_BYTES)
#define STEP 1u
#endif

static void
    __attribute__((noreturn)) fail(const char *what, uintptr_t addr, uint64_t got, uint64_t want)
{
    uart_printf("DDR walk %s at %lx got=%016lx want=%016lx\n<<FAIL>>\n", what, addr, got, want);
    for (;;) {
    }
}

static void __attribute__((aligned(4), noreturn)) fault(void)
{
    fail("trap", csr_read(mtval), csr_read(mcause), 0);
}

/* Use the same comparator for a deliberately wrong top byte in BRAM and
 * for the walking-bit and tag checks. */
static __attribute__((noinline)) int matches(uint64_t got, uint64_t want)
{
    return got == want;
}

static void flush(uintptr_t addr)
{
    /* cbo.flush writes the dirty block back and invalidates it at both levels. */
    __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2" : : "r"(addr) : "memory");
}

#if FROST_DDR_CAPACITY_LOG2_BYTES == 30
/* X3 DDR4 x16 components, ROW_COLUMN_BANK (x3_ddr_bd.tcl and x3_ecc_reader):
 * byte offsets [6] group, [8:7] bank, [15:9] column[9:3], [32:16] row.
 * All eight bank/group combinations, column carry, row carry and both ends. */
static const uintptr_t edges[] = {
    0,
    0x40,
    0x80,
    0xc0,
    0x100,
    0x140,
    0x180,
    0x1c0,
    0x200,
    0xffc0,
    0x10000,
    BYTES - LINE,
};
#define EDGE_COUNT (sizeof(edges) / sizeof(edges[0]))

static inline uint64_t line_bits(const volatile uint64_t *p)
{
    return (p[0] | p[1]) | (p[2] | p[3]) | (p[4] | p[5]) | (p[6] | p[7]);
}

static void check_initialization(void)
{
    /* A high bit in the last word must survive the reduction. */
    static volatile uint64_t control[8] = {[7] = 1ul << 63};
    if (line_bits(control) != (1ul << 63))
        fail("zero control", (uintptr_t) control, line_bits(control), 1ul << 63);

    for (uintptr_t addr = BASE; addr < BASE + BYTES; addr += LINE) {
        uint64_t bits = line_bits((const volatile uint64_t *) addr);
        if (bits)
            fail("initialization", addr, bits, 0);
    }
}

/* Change just one byte of a uniform line. The checker below independently
 * constructs the expected eight 64-bit words. Offset the walking bit by line
 * so even a pair of aliased banks cannot pass the same trial. */
static void walk_bits(void)
{
    for (unsigned invert = 0; invert < 2; invert++) {
        uint64_t background = invert ? UINT64_MAX : 0;
        for (unsigned bit = 0; bit < 512; bit += STEP) {
            for (unsigned i = 0; i < EDGE_COUNT; i++) {
                uintptr_t addr = BASE + edges[i];
                volatile uint64_t *words = (volatile uint64_t *) addr;
                for (unsigned w = 0; w < 8; w++)
                    words[w] = background;
                unsigned lane = (bit + i) % 512;
                ((volatile uint8_t *) addr)[lane / 8] = (uint8_t) (background ^ (1u << (lane % 8)));
            }
            for (unsigned i = 0; i < EDGE_COUNT; i++)
                flush(BASE + edges[i]);
            __asm__ volatile("fence rw, rw" ::: "memory");

            for (unsigned i = 0; i < EDGE_COUNT; i++) {
                uintptr_t addr = BASE + edges[i];
                unsigned lane = (bit + i) % 512;
                for (unsigned w = 0; w < 8; w++) {
                    uint64_t want = background ^ (w == lane / 64 ? 1ul << (lane % 64) : 0);
                    uint64_t got = ((volatile uint64_t *) addr)[w];
                    if (!matches(got, want))
                        fail("walking bit", addr + 8 * w, got, want);
                }
            }
        }
    }
}
#elif FROST_DDR_CAPACITY_LOG2_BYTES != 31
#error "ddr_walk needs the X3 or VCU118 DDR map"
#endif

static uint64_t overlap_cycles(void)
{
    csr_write_imm(CSR_MPERFCTL, 1);
    csr_write_imm(CSR_MPERFSEL, TOMASULO_PERF_L2_MISS_OVERLAP_CYCLES);
    return tomasulo_profile_read_selected_counter64();
}

/* Each byte has its own tag. Build the little-endian reference from a
 * fixed word, independently of the byte store loop. */
static uint64_t tag(unsigned i, unsigned off)
{
    return 0xa2a3a0a1a6a7a4a5ul ^ ((64 * i + off) * 0x0101010101010101ul);
}

static void check_tagged_lines(void)
{
    /* VCU118 uses offset bit 30 to distinguish both pairs. Use RV64 addresses
     * throughout, including the last eight bytes below 4 GiB. */
    const uintptr_t addr[] = {BASE, BASE + BYTES / 2 - LINE, BASE + BYTES / 2, BASE + BYTES - LINE};
    for (unsigned i = 0; i < 4; i++) {
        volatile uint8_t *p = (volatile uint8_t *) addr[i];
        for (unsigned b = 0; b < LINE; b++)
            p[b] = (uint8_t) ((64 * i + b) ^ 0xa5);
    }
    for (unsigned i = 0; i < 4; i++)
        flush(addr[i]);
    __asm__ volatile("fence rw, rw" ::: "memory");

    uint64_t before = overlap_cycles();
    for (unsigned off = 0; off < LINE; off += 8) {
        uint64_t got[4];
        /* Four independent cold LDs before consuming any result. */
        __asm__ volatile(
            "ld %0, 0(%4)\n"
            "ld %1, 0(%5)\n"
            "ld %2, 0(%6)\n"
            "ld %3, 0(%7)"
            : "=&r"(got[0]), "=&r"(got[1]), "=&r"(got[2]), "=r"(got[3])
            : "r"(addr[0] + off), "r"(addr[1] + off), "r"(addr[2] + off), "r"(addr[3] + off)
            : "memory");
        for (unsigned i = 0; i < 4; i++) {
            uint64_t want = tag(i, off);
            if (!matches(got[i], want))
                fail("tag", addr[i] + off, got[i], want);
        }
    }
    uint64_t overlap = overlap_cycles() - before;
    unsigned count = csr_read_imm(CSR_MPERFCOUNT);
#ifdef DDR_WALK_SIM
    if (count <= TOMASULO_PERF_L2_MISS_OVERLAP_CYCLES)
        fail("missing counters", 0, count, TOMASULO_PROFILE_COUNTER_COUNT);
#endif
    if (count > TOMASULO_PERF_L2_MISS_OVERLAP_CYCLES) {
        if (!overlap)
            fail("no overlapping L2 misses", 0, overlap, 1);
        uart_printf("DDR_WALK overlap_cycles=%lu\n", overlap);
    }
}

int main(void)
{
    set_trap_handler(fault);
    static volatile uint64_t control = 0xa2a3a0a1a6a7a4a5ul;
    if (matches(control, tag(0, 0) ^ (1ul << 63)) || !matches(control, tag(0, 0)))
        fail("byte control", (uintptr_t) &control, control, tag(0, 0));
    uint64_t start = rdcycle64();
    unsigned long zero_lines = 0;
    unsigned long patterns = 0;
#if FROST_DDR_CAPACITY_LOG2_BYTES == 30
    uint32_t polls = memory_error_read32(MEMORY_ERROR_ECC_POLLS);
    check_initialization();
    uint64_t zero_cycles = rdcycle64() - start;
    zero_lines = BYTES / LINE;
    walk_bits();
    patterns = 2 * EDGE_COUNT * (511 / STEP + 1);
#endif
    check_tagged_lines();
#if FROST_DDR_CAPACITY_LOG2_BYTES == 30
    if (!(memory_error_read32(MEMORY_ERROR_CAPS) & MEMORY_ERROR_CAPS_ECC) ||
        memory_error_read32(MEMORY_ERROR_ECC_POLLS) == polls)
        fail("ECC reader", MEMORY_ERROR_BASE, 0, 1);
#endif
    if (memory_error_read32(MEMORY_ERROR_STATUS) || memory_error_read32(MEMORY_ERROR_CE_COUNT) ||
        memory_error_read32(MEMORY_ERROR_UE_COUNT) ||
        memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS) ||
        memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS))
        fail("memory error", MEMORY_ERROR_BASE, memory_error_read32(MEMORY_ERROR_STATUS), 0);
    uint64_t cycles = rdcycle64() - start;
#if FROST_DDR_CAPACITY_LOG2_BYTES == 30
    uart_printf("DDR_WALK zero_cycles=%lu\n", zero_cycles);
#endif
    uart_printf(
        "DDR_WALK bytes=%lu zero_lines=%lu patterns=%lu tags=256 cycles=%lu us=%lu\n<<PASS>>\n",
        BYTES,
        zero_lines,
        patterns,
        cycles,
        cycles * 1000000ul / FPGA_CPU_CLK_FREQ);
    for (;;) {
    }
}
