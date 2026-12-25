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
 * PMA access-fault tests. Invalid physical addresses, including any with
 * bits above the configured physical width set, must fault with exact mepc
 * and mtval rather than alias.
 *
 * Physical map:
 *   [0, 128 KiB) BRAM and the configured DDR aperture support fetch,
 *   loads, stores and atomics. BRAM [128 KiB, 256 KiB) supports loads, stores
 *   and atomics, but no fetch.
 *   MMIO [0x4000_0000, 0x4003_1000), APLIC [0x4400_0000, 0x4440_0000)
 *   and IMSIC [0x4800_0000, 0x4820_0000) support loads and stores.
 * Offsets inside those windows that name no register do not fault: loads
 * return zero and stores change nothing.
 *
 * The M-mode handler records the first trap and returns to the continuation
 * in mscratch. An ecall after each data-access trigger records cause 11 if
 * the access does not fault. JALR triggers leave that fallback behind.
 */

#include <stdint.h>

#include "dma_engine.h"
#include "imsic.h"
#include "trap.h"

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 30
#endif
#define DDR_LIMIT (0x80000000ul + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES))
/* riscv_pkg::PhysAddrBits. At 2 GiB the Svpbmt alias above DDR adds a bit. */
#if FROST_DDR_CAPACITY_LOG2_BYTES == 31
#define PHYS_BITS 33
#elif FROST_DDR_CAPACITY_LOG2_BYTES < 31
#define PHYS_BITS 32
#else
#define PHYS_BITS (FROST_DDR_CAPACITY_LOG2_BYTES + 1)
#endif

static void uart_putc(char c)
{
    UART_TX = (uint8_t) c;
}

static void uart_puts(const char *s)
{
    while (*s)
        uart_putc(*s++);
}

static void uart_hex(unsigned long v)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = (int) (sizeof(unsigned long) * 8) - 4; i >= 0; i -= 4)
        uart_putc(hex[(v >> i) & 0xF]);
}

static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;

#define LREG "ld"
#define SREG "sd"

/* M-mode bounce handler: record mcause/mepc/mtval once per case, return to
 * the mscratch continuation in M-mode. */
__attribute__((naked, aligned(4))) static void pma_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n" LREG " t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n" SREG " t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n" SREG " t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n" SREG " t0, 0(t1)\n"
                     "2:\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

/* Run one trigger: reset the records, point the continuation past the
 * trigger, execute it. The ecall after the trigger is the no-fault fallback
 * (cause 11 from M). Label 2 is the expected fault site, or the ecall
 * for a successful data case. Keep its address clear of all inputs and
 * handler clobbers. */
#define RUN_CASE(body_asm, ...)                                                                    \
    do {                                                                                           \
        g_cause = ~0ul;                                                                            \
        g_epc = ~0ul;                                                                              \
        g_tval = ~0ul;                                                                             \
        __asm__ volatile("la   t0, 1f\n"                                                           \
                         "csrw mscratch, t0\n la %[pc], 2f\n" body_asm "\n"                        \
                         "2: ecall\n"                                                              \
                         "1:\n"                                                                    \
                         : [pc] "=&r"(pc)                                                          \
                         : __VA_ARGS__                                                             \
                         : "t0", "t1", "t2", "t3", "memory");                                      \
    } while (0)

static int
report3(const char *name, unsigned long want_cause, unsigned long want_epc, unsigned long want_tval)
{
    int ok = (g_cause == want_cause) && (g_tval == want_tval) && (g_epc == want_epc);
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" cause=");
    uart_hex(g_cause);
    uart_puts(" epc=");
    uart_hex(g_epc);
    uart_puts(" tval=");
    uart_hex(g_tval);
    uart_puts("\r\n");
    return ok;
}

static int check_value(const char *name, unsigned long got, unsigned long want)
{
    int ok = (got == want);
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" got=");
    uart_hex(got);
    uart_puts(" want=");
    uart_hex(want);
    uart_puts("\r\n");
    return ok;
}

/* In .ddr_data, so case L reaches the cached tier in both memory tiers. */
static volatile uint64_t g_ddr_word __attribute__((section(".ddr_data")));

/* The ns16550 scratch register: a read/write device register with no side
 * effects. */
#define NS16550_SCR 0x4000101Cul

/* Unserved device-quadrant addresses the N loads probe: just past the MMIO
 * window, on both sides of the APLIC and of the IMSIC, and the top of the
 * quadrant. */
static const unsigned long k_unserved_loads[] = {
    0x40031000ul,
    0x43FFFFFCul,
    0x44400000ul,
    0x47FFFFFCul,
    0x48200000ul,
    0x7FFFFFFCul,
};

/* Offsets inside the served windows with no register behind them: past the DMA
 * engine's registers, in an APLIC page outside both domains, and at offset 0
 * of the IMSIC page after hart 0's (another hart's message file, if there is
 * one; those read zero too). */
static const unsigned long k_reserved_loads[] = {
    0x40020100ul,
    0x44010000ul,
    0x48001000ul,
};

/* A case that must not fault ends on the ecall after its trigger. */
static int report_no_fault(const char *name, unsigned long want_epc)
{
    int ok = (g_cause == 11u) && (g_epc == want_epc);
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" cause=");
    uart_hex(g_cause);
    uart_puts(" epc=");
    uart_hex(g_epc);
    uart_puts("\r\n");
    return ok;
}

/* Poll hart 0's machine interrupt file until an identity is pending. */
static unsigned long wait_pending(unsigned int id)
{
    for (int i = 0; i < 1000; i++) {
        if (imsic_read(0, IMSIC_EIP0) & (1ul << id))
            return 1u;
    }
    return 0u;
}

int main(void)
{
    int all_ok = 1;
    unsigned long pc;

    uart_puts("\r\n=== PMA access-fault test ===\r\n");
    set_trap_handler(&pma_trap_handler);

    /* A: load from a wild 64-bit address. */
    unsigned long wild = DDR_LIMIT + 0x3008ul;
    RUN_CASE("mv   t1, %1\n"
             "2: ld   t2, 0(t1)",
             "r"(wild));
    all_ok &= report3("A wild-load", 5u, pc, wild);

    /* B: load from the BRAM hole. */
    unsigned long hole = 0x00100000ul;
    RUN_CASE("mv   t1, %1\n"
             "2: lw   t2, 0(t1)",
             "r"(hole));
    all_ok &= report3("B hole-load", 5u, pc, hole);

    /* C: load from above cached DDR. */
    unsigned long above = DDR_LIMIT;
    RUN_CASE("mv   t1, %1\n"
             "2: lw   t2, 0(t1)",
             "r"(above));
    all_ok &= report3("C above-ddr-load", 5u, pc, above);

    /* D: BRAM+0x1000 with a bit above the PA width set must fault with the exact
     * address in mtval, not read the alias. */
    unsigned long alias = (1ul << PHYS_BITS) | 0x1000ul;
    RUN_CASE("mv   t1, %1\n"
             "2: ld   t2, 0(t1)",
             "r"(alias));
    all_ok &= report3("D aliased-bram-load", 5u, pc, alias);

    /* E: store to a wild address. */
    unsigned long wild_st = DDR_LIMIT + 0x10ul;
    RUN_CASE("mv   t1, %1\n"
             "2: sd   t1, 0(t1)",
             "r"(wild_st));
    all_ok &= report3("E wild-store", 7u, pc, wild_st);

    /* F: AMO to the BRAM hole -> store/AMO access fault. */
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 1\n"
             "2: amoadd.w t2, t2, (t1)",
             "r"(hole));
    all_ok &= report3("F hole-amo", 7u, pc, hole);

    /* G: LR from a wild address -> load access fault. */
    RUN_CASE("mv   t1, %1\n"
             "2: lr.d t2, (t1)",
             "r"(wild));
    all_ok &= report3("G wild-lr", 5u, pc, wild);

    /* H1: an in-map misaligned load to low BRAM raises cause 4 with the
     * address. The word is on the stack, which is in low BRAM in every
     * memory layout; cached DDR performs a misaligned access in hardware when
     * the build has MISALIGNED_HW. */
    volatile uint64_t mis_word = 0;
    unsigned long mis = (unsigned long) &mis_word + 1u;
    RUN_CASE("mv   t1, %1\n"
             "2: lw   t2, 0(t1)",
             "r"(mis));
    all_ok &= report3("H1 in-map-misaligned", 4u, pc, mis);

    /* H2: misaligned and out-of-map -> the access fault wins. */
    unsigned long mis_wild = wild + 1u;
    RUN_CASE("mv   t1, %1\n"
             "2: lw   t2, 0(t1)",
             "r"(mis_wild));
    all_ok &= report3("H2 wild-misaligned", 5u, pc, mis_wild);

    /* I: JALR to a wild target: the fetch faults, and mepc and mtval are the
     * exact wild target. */
    unsigned long wild_jump = DDR_LIMIT + 0x200ul;
    RUN_CASE("mv   t1, %1\n"
             "jalr x0, t1, 0",
             "r"(wild_jump));
    all_ok &= report3("I wild-jump", 1u, wild_jump, wild_jump);

    /* J: JALR into the BRAM hole. */
    unsigned long hole_jump = 0x00200000ul;
    RUN_CASE("mv   t1, %1\n"
             "jalr x0, t1, 0",
             "r"(hole_jump));
    all_ok &= report3("J hole-jump", 1u, hole_jump, hole_jump);

    /* J2: JALR into low BRAM above the 128 KiB code region: the stack lives
     * there, but fetch does not reach it. */
    unsigned long data_jump = 0x00020000ul;
    RUN_CASE("mv   t1, %1\n"
             "jalr x0, t1, 0",
             "r"(data_jump));
    all_ok &= report3("J2 bram-data-jump", 1u, data_jump, data_jump);

    /* K: JALR into the device quadrant: no fetch from MMIO. */
    unsigned long mmio_jump = 0x40000000ul;
    RUN_CASE("mv   t1, %1\n"
             "jalr x0, t1, 0",
             "r"(mmio_jump));
    all_ok &= report3("K mmio-jump", 1u, mmio_jump, mmio_jump);

    /* L: device reads and a load/store round trip on g_ddr_word complete
     * without traps; the case ends on the ecall. */
    g_ddr_word = 0xA5A50FF012345678ull;
    RUN_CASE("li   t1, 0x40000028\n" /* UART TX status */
             "lw   t2, 0(t1)\n"
             "li   t1, 0x40030FF8\n" /* last dword of the MMIO window (NIC) */
             "ld   t2, 0(t1)\n"
             "li   t1, 0x44000004\n" /* APLIC source 1 configuration */
             "lw   t2, 0(t1)\n"
             "li   t1, 0x443FFFF8\n" /* last dword of the APLIC window */
             "ld   t2, 0(t1)\n"
             "mv   t1, %1\n"
             "ld   t2, 0(t1)\n"
             "addi t2, t2, 1\n"
             "sd   t2, 0(t1)",
             "r"((unsigned long) &g_ddr_word));
    int l_ok = (g_cause == 11u) && g_epc == pc && (g_ddr_word == 0xA5A50FF012345679ull);
    uart_puts(l_ok ? "[PASS] " : "[FAIL] ");
    uart_puts("L in-map-unchanged cause=");
    uart_hex(g_cause);
    uart_puts(" ddr=");
    uart_hex(g_ddr_word);
    uart_puts("\r\n");
    all_ok &= l_ok;

    /* L2: the stack starts at the top of low BRAM, above the code region,
     * where atomics still reach memory. The case ends on the ecall. */
    volatile uint64_t stack_word = 41u;
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 1\n"
             "amoadd.d t2, t2, (t1)",
             "r"((unsigned long) &stack_word));
    int l2_ok = (g_cause == 11u) && g_epc == pc && (stack_word == 42u) &&
                ((unsigned long) &stack_word >= 0x00020000ul);
    uart_puts(l2_ok ? "[PASS] " : "[FAIL] ");
    uart_puts("L2 bram-data-amo cause=");
    uart_hex(g_cause);
    uart_puts(" addr=");
    uart_hex((unsigned long) &stack_word);
    uart_puts(" word=");
    uart_hex(stack_word);
    uart_puts("\r\n");
    all_ok &= l2_ok;

    /* M1-M4: the device windows support no AMOs and no LR/SC, so each
     * faults before the device sees a read or a write. */
    volatile uint32_t *scr = (volatile uint32_t *) NS16550_SCR;
    *scr = 0x5Au;
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 0xA5\n"
             "2: amoswap.w t2, t2, (t1)",
             "r"(NS16550_SCR));
    all_ok &= report3("M1 device-amo", 7u, pc, NS16550_SCR);
    all_ok &= check_value("M1 scr-unchanged", *scr, 0x5Au);

    RUN_CASE("mv   t1, %1\n"
             "2: lr.w t2, (t1)",
             "r"(NS16550_SCR));
    all_ok &= report3("M2 device-lr", 5u, pc, NS16550_SCR);

    *scr = 0x5Au;
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 0x33\n"
             "2: sc.w t2, t2, (t1)",
             "r"(NS16550_SCR));
    all_ok &= report3("M3 device-sc", 7u, pc, NS16550_SCR);
    all_ok &= check_value("M3 scr-unchanged", *scr, 0x5Au);

    /* M4: the lr.w on g_ddr_word holds a reservation; the SC still faults. */
    *scr = 0x5Au;
    RUN_CASE("mv   t0, %2\n"
             "lr.w t2, (t0)\n"
             "mv   t1, %1\n"
             "li   t2, 0x33\n"
             "2: sc.w t2, t2, (t1)",
             "r"(NS16550_SCR),
             "r"((unsigned long) &g_ddr_word));
    all_ok &= report3("M4 device-sc-reserved", 7u, pc, NS16550_SCR);
    all_ok &= check_value("M4 scr-unchanged", *scr, 0x5Au);

    /* M5: an AMO to an unserved device address. The low BRAM decodes only
     * the address bits below its size, so without the fault the address
     * would reach bram_word, which is on the stack (low BRAM in both memory
     * tiers). */
    volatile uint64_t bram_word = 0x0123456789ABCDEFull;
    unsigned long unserved = 0x40100000ul + ((unsigned long) &bram_word & 0x3FFFFul);
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 1\n"
             "2: amoadd.w t2, t2, (t1)",
             "r"(unserved));
    all_ok &= report3("M5 unserved-amo", 7u, pc, unserved);
    all_ok &= check_value("M5 bram-unchanged", bram_word, 0x0123456789ABCDEFull);

    /* N1-N4: plain loads and stores to the same unserved address. */
    RUN_CASE("mv   t1, %1\n"
             "2: lw   t2, 0(t1)",
             "r"(unserved));
    all_ok &= report3("N1 unserved-lw", 5u, pc, unserved);
    RUN_CASE("mv   t1, %1\n"
             "2: ld   t2, 0(t1)",
             "r"(unserved));
    all_ok &= report3("N2 unserved-ld", 5u, pc, unserved);
    RUN_CASE("mv   t1, %1\n"
             "li   t2, -1\n"
             "2: sw   t2, 0(t1)",
             "r"(unserved));
    all_ok &= report3("N3 unserved-sw", 7u, pc, unserved);
    RUN_CASE("mv   t1, %1\n"
             "li   t2, -1\n"
             "2: sd   t2, 0(t1)",
             "r"(unserved));
    all_ok &= report3("N4 unserved-sd", 7u, pc, unserved);
    all_ok &= check_value("N4 bram-unchanged", bram_word, 0x0123456789ABCDEFull);

    /* N5: the base is in the MMIO window's last page and the immediate
     * carries the store into the first unserved page. */
    RUN_CASE("mv   t1, %1\n"
             "2: sw   t2, 8(t1)",
             "r"(0x40030FF8ul));
    all_ok &= report3("N5 store-past-mmio", 7u, pc, 0x40031000ul);

    /* N6: loads at the edges of the served windows. */
    for (unsigned i = 0; i < sizeof(k_unserved_loads) / sizeof(k_unserved_loads[0]); i++) {
        RUN_CASE("mv   t1, %1\n"
                 "2: lw   t2, 0(t1)",
                 "r"(k_unserved_loads[i]));
        all_ok &= report3("N6 unserved-edge-lw", 5u, pc, k_unserved_loads[i]);
    }

    RUN_CASE("2: sw   zero, 1(%1)", "r"(unserved));
    all_ok &= report3("N7 misaligned-unserved-sw", 7u, pc, unserved + 1);

    /* O1: reserved offsets read zero without a trap. */
    for (unsigned i = 0; i < sizeof(k_reserved_loads) / sizeof(k_reserved_loads[0]); i++) {
        volatile unsigned long got = ~0ul;
        RUN_CASE("mv   t1, %1\n"
                 "lw   t2, 0(t1)\n" SREG " t2, 0(%2)",
                 "r"(k_reserved_loads[i]),
                 "r"(&got));
        all_ok &= report_no_fault("O1 reserved-lw", pc);
        all_ok &= check_value("O1 reserved-lw-zero", got, 0u);
    }

    /* O2: without address bit 8, these two stores would reach the DMA engine's
     * CTRL and PATTERN registers. The value sets neither START nor ABORT. */
    volatile uint32_t *const dma_pattern = dma_engine_reg(DMA_ENGINE_PATTERN);
    *dma_pattern = 0x13579BDFu;
    *scr = 0x5Au;
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 0xECA86420\n"
             "sw   t2, 0(t1)\n"
             "sw   t2, 0x18(t1)",
             "r"(0x40020100ul));
    all_ok &= report_no_fault("O2 reserved-sw-dma", pc);
    all_ok &= check_value("O2 dma-pattern-unchanged", *dma_pattern, 0x13579BDFu);
    all_ok &= check_value("O2 scr-unchanged", *scr, 0x5Au);

    /* O3: without address bit 16, this store would set the root APLIC
     * domain's IE and DM bits. */
    volatile uint32_t *const domaincfg = (volatile uint32_t *) 0x44000000ul;
    uint32_t domaincfg_before = *domaincfg;
    *domaincfg = 0x104u;
    all_ok &= check_value("O3 domaincfg-ie-before", domaincfg_before & 0x100u, 0u);
    all_ok &= check_value("O3 domaincfg-ie-writable", *domaincfg & 0x100u, 0x100u);
    *domaincfg = domaincfg_before;
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 0x104\n"
             "sw   t2, 0(t1)",
             "r"(0x44010000ul));
    all_ok &= report_no_fault("O3 reserved-sw-aplic", pc);
    all_ok &= check_value("O3 domaincfg-unchanged", *domaincfg, domaincfg_before);

    /* O4: identity 5 stored to a reserved word of the IMSIC page after hart
     * 0's (word offsets other than 0 and 4 are reserved for any hart count)
     * sets nothing in hart 0's file. The later identity 6, sent the same way,
     * bounds the wait. */
    imsic_write(0, IMSIC_EIP0, 0ul);
    imsic_send(0, 0, 5u);
    all_ok &= check_value("O4 imsic-id5-arrives", wait_pending(5u), 1u);
    imsic_write(0, IMSIC_EIP0, 0ul);
    RUN_CASE("mv   t1, %1\n"
             "li   t2, 5\n"
             "sw   t2, 0(t1)",
             "r"(0x48001008ul));
    all_ok &= report_no_fault("O4 reserved-sw-imsic", pc);
    imsic_send(0, 0, 6u);
    all_ok &= check_value("O4 imsic-id6-arrives", wait_pending(6u), 1u);
    all_ok &= check_value("O4 imsic-id5-clear", imsic_read(0, IMSIC_EIP0) & (1ul << 5), 0u);
    imsic_write(0, IMSIC_EIP0, 0ul);

    uart_puts(all_ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
