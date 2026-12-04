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
 * Cached-DDR tier test. Low-BRAM code accesses the 1 GiB region at 0x8000_0000
 * through volatile absolute pointers, checking address routing and the
 * write-back hierarchy.
 *
 * The test also builds as RVY pure-capability code. There a pointer is a
 * capability, so the region's pointer is derived through pointer.h rather
 * than cast from its address.
 */

#include <stdint.h>

#include "pointer.h"
#include "uart.h"

#define CACHED_BASE 0x80000000u
#define TEST_WINDOW 0x00800000u /* exercise the first 8 MiB of the region */

/* Word offsets (in 32-bit words) covering low, two mid points, and far. The
 * low case starts at the second 32-byte line, since ddr_preload fills the
 * first. The mid cases share the low line's L1D set; their L2 sets depend
 * on the address hash. The sweep below exercises L1D replacement. */
#define OFF_LOW (32u / 4u)
#define OFF_LOW2 (OFF_LOW + 1u)
#define OFF_MID_A (OFF_LOW + 0x00040000u / 4u) /* 256 KiB past OFF_LOW (beyond L1) */
#define OFF_MID_B (OFF_LOW + 0x00400000u / 4u) /* 4 MiB past OFF_LOW (beyond L2) */
#define OFF_TOP ((TEST_WINDOW - 16u) / 4u)     /* near the window top */

#ifdef __CHERI_PURE_CAPABILITY__
#define ddr ((volatile uint32_t *) frost_ptr(CACHED_BASE, TEST_WINDOW))
#else
static volatile uint32_t *const ddr = (volatile uint32_t *) CACHED_BASE;
#endif

/* Preloaded through sw_ddr.mem in simulation or sw_ddr.txt over JTAG. This
 * checks linker placement, image delivery, and cache fill from initialized DDR.
 * volatile makes every check a DDR load; without it GCC folds the comparisons
 * against this initializer and drops the array. It is the program's only DDR
 * data, so it fills the region's first line, which no store in this program
 * touches: a rerun after reset does not reload memory. */
__attribute__((section(".ddr_rodata"))) static const volatile uint32_t ddr_preload[8] = {
    0x0DD41001u,
    0x0DD41002u,
    0x0DD41003u,
    0x0DD41004u,
    0xFEEDFACEu,
    0xCAFED00Du,
    0x5EED5EEDu,
    0x0DD41008u,
};

/* Canary in low BRAM: catches a cached store that incorrectly aliases into
 * the BRAM (cached byte address truncates into the low range). */
static volatile uint32_t bram_canary = 0xC0FFEE11u;

struct word_case {
    uint32_t off;
    uint32_t val;
};

static const struct word_case word_cases[] = {
    {OFF_LOW, 0xDEADBEEFu},
    {OFF_LOW2, 0x12345678u},
    {OFF_MID_A, 0xA5A5A5A5u},
    {OFF_MID_B, 0x5A5A5A5Au},
    {OFF_TOP, 0xCAFEF00Du},
};

#define NUM_WORD_CASES (sizeof(word_cases) / sizeof(word_cases[0]))

static int lane_error(const char *op, unsigned offset, uint64_t got, uint64_t want)
{
    if (got == want)
        return 0;
    uart_printf("%s +%u want=0x%016lx got=0x%016lx FAIL\n", op, offset, want, got);
    return 1;
}

/* Check both halves after every byte write, including the partial overwrite. */
static int check_strobes(void)
{
    _Static_assert((OFF_MID_A & 1u) == 0, "the sibling words must share a doubleword");
    volatile uint32_t *const words = &ddr[OFF_MID_A];
    volatile uint8_t *const bytes = (volatile uint8_t *) words;
    volatile uint16_t *const halves = (volatile uint16_t *) words;
    volatile uint64_t *const dw = (volatile uint64_t *) words;
    int errors = 0;

    /* Phase 2. Each byte starts with a different nonzero value. */
    words[0] = 0xCAFEBABEu;
    words[1] = 0x88776655u;
    static const uint32_t after_byte[] = {
        0x88776611u, 0x88772211u, 0x88332211u, 0x44332211u, 0x44AA2211u};
    for (unsigned i = 0; i < 5; i++) {
        unsigned off = i == 4 ? 6 : 4 + i;
        bytes[off] = i == 4 ? 0xAAu : 0x11u * (i + 1);
        errors += lane_error("sb sibling", off, words[0], 0xCAFEBABEu);
        errors += lane_error("sb word", off, words[1], after_byte[i]);
    }

    /* Phase 2b. Check all 64 bits after each halfword store. */
    uint64_t want = 0x0123456789ABCDEFul;
    *dw = want;
    for (unsigned i = 0; i < 4; i++) {
        uint16_t value = 0xA0B0u + i;
        halves[i] = value;
        unsigned shift = 16 * i;
        want = (want & ~(0xFFFFul << shift)) | ((uint64_t) value << shift);
        errors += lane_error("sh", 2 * i, *dw, want);
    }

    /* One sd must update every lane and leave both neighbors intact. */
    dw[-1] = 0x1122334455667788ul;
    dw[1] = 0x8877665544332211ul;
    const uint64_t pattern = 0xFEDCBA9876543210ul;
    *dw = pattern;
    for (unsigned i = 0; i < 2; i++) {
        int64_t got = ((volatile int32_t *) words)[i];
        errors += lane_error("sd/lw", 4 * i, got, (int32_t) (pattern >> (32 * i)));
    }
    for (unsigned i = 0; i < 4; i++)
        errors += lane_error("sd/lhu", 2 * i, halves[i], (uint16_t) (pattern >> (16 * i)));
    for (unsigned i = 0; i < 8; i++)
        errors += lane_error("sd/lbu", i, bytes[i], (uint8_t) (pattern >> (8 * i)));
    errors += lane_error("sd preceding neighbor", 0, dw[-1], 0x1122334455667788ul);
    errors += lane_error("sd following neighbor", 0, dw[1], 0x8877665544332211ul);
    if (!errors)
        uart_printf("BYTE, HALF and DWORD strobes OK\n");
    return errors;
}

/* insn (an amo*.w) on the word p points to, with old receiving the word's old
 * value. In a purecap build the word is an "A" operand, a memory operand whose
 * address is in a register, so the compiler chooses a capability register for
 * it; the integer build passes the address in an integer register. */
#ifdef __CHERI_PURE_CAPABILITY__
#define DDR_AMO(insn, old, p, value)                                                               \
    __asm__ volatile(insn " %0, %2, %1" : "=r"(old), "+A"(*(p)) : "r"(value) : "memory")
#else
#define DDR_AMO(insn, old, p, value)                                                               \
    __asm__ volatile(insn " %0, %2, (%1)" : "=r"(old) : "r"(p), "r"(value) : "memory")
#endif

int main(void)
{
    int failures = 0;

    uart_printf("Cached-region (DDR) tier test\n");
    uart_printf("=============================\n");
    uart_printf("CACHED_BASE=0x%08lx window=0x%08lx\n",
                (unsigned long) CACHED_BASE,
                (unsigned long) TEST_WINDOW);

    /* --- Phase 1: word store/load across the region. ---------------------- */
    /* Every write runs before any read, so each read is a hit or a fresh fill. */
    for (uint32_t i = 0; i < NUM_WORD_CASES; i++) {
        ddr[word_cases[i].off] = word_cases[i].val;
    }
    for (uint32_t i = 0; i < NUM_WORD_CASES; i++) {
        uint32_t got = ddr[word_cases[i].off];
        uint32_t want = word_cases[i].val;
        if (got != want) {
            uart_printf("WORD off=0x%08lx want=0x%08lx got=0x%08lx FAIL\n",
                        (unsigned long) word_cases[i].off,
                        (unsigned long) want,
                        (unsigned long) got);
            failures++;
        } else {
            uart_printf("WORD off=0x%08lx = 0x%08lx OK\n",
                        (unsigned long) word_cases[i].off,
                        (unsigned long) got);
        }
    }

    failures += check_strobes();

    /* --- Phase 3: BRAM canary must be untouched by the cached stores. ----- */
    if (bram_canary != 0xC0FFEE11u) {
        uart_printf("CANARY corrupted: 0x%08lx FAIL\n", (unsigned long) bram_canary);
        failures++;
    } else {
        uart_printf("CANARY intact OK\n");
    }

    /* --- Phase 4: re-read phase-1 low words to confirm persistence. ------- */
    if (ddr[OFF_LOW] != 0xDEADBEEFu || ddr[OFF_LOW2] != 0x12345678u) {
        uart_printf("PERSIST low words changed FAIL\n");
        failures++;
    } else {
        uart_printf("PERSIST low words OK\n");
    }

    /* --- Phase 5: tight store->load RAW to the same cached word. ----------- */
    /* Store completion must preserve same-address ordering. Vary both
     * address and value so a cached or constant value cannot hide stale data. */
    {
        const uint32_t raw_base = OFF_MID_A + 64u; /* distinct in-bounds region */
        int raw_fail = 0;
        for (uint32_t i = 0; i < 256u; i++) {
            uint32_t off = raw_base + i * 3u; /* stride varies line/word select */
            uint32_t val = 0xB0000000u ^ (i * 0x9E3779B1u);
            ddr[off] = val;
            uint32_t got = ddr[off];
            if (got != val) {
                uart_printf("RAW i=%lu off=0x%08lx want=0x%08lx got=0x%08lx FAIL\n",
                            (unsigned long) i,
                            (unsigned long) off,
                            (unsigned long) val,
                            (unsigned long) got);
                failures++;
                raw_fail = 1;
                break;
            }
        }
        if (!raw_fail) {
            uart_printf("RAW store->load (256 iters) OK\n");
        }
    }

    /* --- Phase 6: L1-set eviction sweep. ------------------------------------ */
    /* Stride by the L1 size so every address lands in the same L1 set with a
     * different tag: once the set's ways are full, each new line's miss
     * evicts a dirty line to the coherent home and later re-reads must
     * fill it back. */
    {
        const uint32_t l1_stride_words = (128u * 1024u) / 4u; /* L1_CACHE_BYTES */
        const uint32_t lines = 24u;
        int evict_fail = 0;
        for (uint32_t i = 0; i < lines; i++) {
            ddr[OFF_LOW + 7u + i * l1_stride_words] = 0xE0000000u ^ (i * 0x01010101u);
        }
        for (uint32_t i = 0; i < lines; i++) {
            uint32_t got = ddr[OFF_LOW + 7u + i * l1_stride_words];
            uint32_t want = 0xE0000000u ^ (i * 0x01010101u);
            if (got != want) {
                uart_printf("EVICT i=%lu want=0x%08lx got=0x%08lx FAIL\n",
                            (unsigned long) i,
                            (unsigned long) want,
                            (unsigned long) got);
                failures++;
                evict_fail = 1;
                break;
            }
        }
        if (!evict_fail) {
            uart_printf("EVICT sweep (%lu aliasing lines) OK\n", (unsigned long) lines);
        }
    }

    /* --- Phase 7: preloaded .ddr_rodata image readback. -------------------- */
    {
        static const uint32_t preload_want[8] = {
            0x0DD41001u,
            0x0DD41002u,
            0x0DD41003u,
            0x0DD41004u,
            0xFEEDFACEu,
            0xCAFED00Du,
            0x5EED5EEDu,
            0x0DD41008u,
        };
        int preload_fail = 0;
        for (uint32_t i = 0; i < 8u; i++) {
            if (ddr_preload[i] != preload_want[i]) {
                uart_printf("PRELOAD i=%lu want=0x%08lx got=0x%08lx FAIL\n",
                            (unsigned long) i,
                            (unsigned long) preload_want[i],
                            (unsigned long) ddr_preload[i]);
                failures++;
                preload_fail = 1;
            }
        }
        if (!preload_fail) {
            uart_printf("PRELOAD .ddr_rodata image OK\n");
        }
    }

    /* --- Phase 8: atomic read-modify-write (AMO) on cached words. --------- */
    /* Check both the old value returned by amo*.w and the word it writes.
     * The router must send the LQ's modified word as a single-cycle line write. */
    {
        const uint32_t amo_off = OFF_MID_B + 32u; /* distinct cached word */
        volatile uint32_t *p = &ddr[amo_off];
        int amo_fail = 0;
        uint32_t old;

        /* amoswap.w: seed 0xAAAA0001, swap in 0x5555BEEF. */
        *p = 0xAAAA0001u;
        DDR_AMO("amoswap.w", old, p, 0x5555BEEFu);
        if (old != 0xAAAA0001u || *p != 0x5555BEEFu) {
            uart_printf(
                "AMOSWAP old=0x%08lx mem=0x%08lx FAIL\n", (unsigned long) old, (unsigned long) *p);
            failures++;
            amo_fail = 1;
        }

        /* amoadd.w: seed 0x00000010, add 0x00000025 -> 0x00000035. */
        *p = 0x00000010u;
        DDR_AMO("amoadd.w", old, p, 0x00000025u);
        if (old != 0x00000010u || *p != 0x00000035u) {
            uart_printf(
                "AMOADD old=0x%08lx mem=0x%08lx FAIL\n", (unsigned long) old, (unsigned long) *p);
            failures++;
            amo_fail = 1;
        }

        /* amoor.w: seed 0x0F0F0000, or 0x00F000F0 -> 0x0FFF00F0. */
        *p = 0x0F0F0000u;
        DDR_AMO("amoor.w", old, p, 0x00F000F0u);
        if (old != 0x0F0F0000u || *p != 0x0FFF00F0u) {
            uart_printf(
                "AMOOR old=0x%08lx mem=0x%08lx FAIL\n", (unsigned long) old, (unsigned long) *p);
            failures++;
            amo_fail = 1;
        }

        /* amoand.w, then a fresh load to confirm the modified word reached the
         * cache/DDR rather than being forwarded store-to-load.
         * Seed 0xFFFFFFFF, and 0x12345678 -> 0x12345678. */
        *p = 0xFFFFFFFFu;
        DDR_AMO("amoand.w", old, p, 0x12345678u);
        {
            uint32_t reread = ddr[amo_off];
            if (old != 0xFFFFFFFFu || reread != 0x12345678u) {
                uart_printf("AMOAND old=0x%08lx reread=0x%08lx FAIL\n",
                            (unsigned long) old,
                            (unsigned long) reread);
                failures++;
                amo_fail = 1;
            }
        }

        if (!amo_fail) {
            uart_printf("AMO cached read-modify-write OK\n");
        }
    }

    if (failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("%d check(s) failed\n", failures);
        uart_printf("<<FAIL>>\n");
    }

    for (;;) {
    }
}
