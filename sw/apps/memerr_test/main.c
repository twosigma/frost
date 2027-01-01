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
 * Memory error unit test, for simulation: error responses from the DDR model
 * and ECC reports from the bench reach the unit's registers and its interrupt,
 * APLIC source 5.
 *
 * The registry entry passes +axi_rd_error_addr and +axi_wr_error_addr, so the
 * DDR model answers SLVERR to every read of RD_ERROR_LINE and every write of
 * WR_ERROR_LINE. A write reaches DDR only when the L2 evicts the line, so the
 * test writes the line, drains the store with fence.i, and then orders eight
 * reads to lines that share its L2 set. Home eviction probes dirty L1D data before
 * writing DDR. Two loads of the same line must each fault precisely and leave the
 * destination intact. Two more run with the unit's interrupt enabled, which
 * preempts them until the handler masks it. The final writeback error must stop
 * the CPU with a sticky fatal indication. The bench plays the X3's ECC reader
 * (test_real_program.py, EccReportDriver). It holds i_ecc_present high and, once
 * IRQ_EN enables both ECC kinds, reports the corrected and uncorrectable errors
 * and polls this program expects.
 */

#include <stdint.h>

#include "aplic.h"
#include "cache_evict.h"
#include "csr.h"
#include "memory_error.h"
#include "memory_error_load_trap.h"
#include "trap.h"

/* Region offsets 16 MiB and 32 MiB, matching the registry's plusargs. */
#define RD_ERROR_LINE 0x81000000ul
#define WR_ERROR_LINE 0x82000000ul
#define L2_TAG_STRIDE (2ul << 20) /* Select a distinct physical tag. */
#define EVICT_LINES 8

/* What EccReportDriver reports. */
#define BENCH_CE_TOTAL 5u
#define BENCH_CE_ADDR 0x80001240ul
#define BENCH_UE_ADDR 0x87654300ul
#define BENCH_POLLS 4u

#define AXI_RESP_SLVERR 2u
#define CLEAR_ONLY_ROUNDS 8u
#define WAIT_LOOPS 200000

static void uart_puts(const char *s)
{
    while (*s)
        UART_TX = (uint8_t) *s++;
}

static void uart_hex(unsigned long v)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = (int) (sizeof(unsigned long) * 8) - 4; i >= 0; i -= 4)
        UART_TX = (uint8_t) hex[(v >> i) & 0xF];
}

static int g_ok = 1;

static void check(const char *name, unsigned long got, unsigned long want)
{
    uart_puts(got == want ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" got=");
    uart_hex(got);
    uart_puts(" want=");
    uart_hex(want);
    uart_puts("\r\n");
    if (got != want)
        g_ok = 0;
}

/* A repeated case prints only what fails, as output dominates the run time. */
static void expect(const char *name, unsigned long got, unsigned long want)
{
    if (got != want)
        check(name, got, want);
}

/* ---- Interrupt: claim, note and clear the unit's status ---- */
static volatile uint32_t g_irq_count;
static volatile uint32_t g_status_seen;
static volatile uint32_t g_other_claims;
static volatile uint32_t g_expected_read_fault;
static volatile uint32_t g_read_faults;
static volatile unsigned long g_read_pc;
#define LD_SENTINEL 0x13579bdful

/* The kinds an access can raise on the way to its own fault. The others
 * report corrected data, which lets the access complete. */
#define FAULT_KINDS                                                                                \
    (MEMORY_ERROR_UE | MEMORY_ERROR_AXI_RD | MEMORY_ERROR_AXI_WR | MEMORY_ERROR_UE_ADDR_NEW)
/* Interrupts that preempted the armed load, and how many of the next ones
 * clear STATUS without masking its kinds. */
static volatile uint32_t g_restarts;
static volatile uint32_t g_clear_only;
#define RESTART_LIMIT 64u
#ifdef FROST_TEST_FATAL_STOP_IRQ
#define EXTERNAL_IRQ_SOURCE 2u
static volatile uint32_t g_test_irqs;
#endif

static void read_new_addresses(uint32_t status)
{
    if (status & MEMORY_ERROR_CE_ADDR_NEW)
        (void) memory_error_read64(MEMORY_ERROR_CE_ADDR);
    if (status & MEMORY_ERROR_UE_ADDR_NEW)
        (void) memory_error_read64(MEMORY_ERROR_UE_ADDR);
}

/* Access the registers as the Linux driver's interrupt handler does
 * (linux/frost-memerr/frost_memerr.c), in its order. */
static uint32_t drain_status(void)
{
    uint32_t status = memory_error_read32(MEMORY_ERROR_STATUS);

    if (g_clear_only) {
        g_clear_only--;
    } else {
        uint32_t enabled = memory_error_read32(MEMORY_ERROR_IRQ_EN);

        status &= enabled;
        if (status & FAULT_KINDS)
            memory_error_write32(MEMORY_ERROR_IRQ_EN, enabled & ~FAULT_KINDS);
    }
    read_new_addresses(status);
    memory_error_write32(MEMORY_ERROR_STATUS, status); /* drops the level */
    read_new_addresses(status);
    (void) memory_error_read32(MEMORY_ERROR_STATUS);
    (void) memory_error_read32(MEMORY_ERROR_CE_COUNT);
    (void) memory_error_read32(MEMORY_ERROR_UE_COUNT);
    (void) memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS);
    (void) memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS);
    (void) memory_error_read32(MEMORY_ERROR_AXI_ERR);
    return status;
}

static __attribute__((noreturn)) void trap_fail(unsigned long cause, unsigned long saved_t2)
{
    uart_puts("[FAIL] trap mcause=");
    uart_hex(cause);
    uart_puts(" mepc=");
    uart_hex(csr_read(mepc));
    uart_puts(" mtval=");
    uart_hex(csr_read(mtval));
    uart_puts(" t2=");
    uart_hex(saved_t2);
    uart_puts(" expected pc=");
    uart_hex(g_read_pc);
    uart_puts(" armed=");
    uart_hex(g_expected_read_fault);
    uart_puts(" faults=");
    uart_hex(g_read_faults);
    uart_puts(" restarts=");
    uart_hex(g_restarts);
    uart_puts(" errors=");
    uart_hex(memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS));
    uart_puts(" status=");
    uart_hex(memory_error_read32(MEMORY_ERROR_STATUS));
    uart_puts("\r\n<<FAIL>>\r\n");
    for (;;) {
    }
}

__attribute__((noinline, used)) void memerr_irq_c(unsigned long saved_t2)
{
    unsigned long cause = csr_read(mcause);
    if (!(cause >> 63)) {
        /* Never advance an unrelated instruction. The LD must leave its
         * register intact and produce a fresh AXI error on each attempt. */
        if (cause == MEMORY_ERROR_LOAD_ACCESS_FAULT && g_expected_read_fault &&
            csr_read(mepc) == g_read_pc && csr_read(mtval) == RD_ERROR_LINE &&
            saved_t2 == LD_SENTINEL &&
            memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS) == g_read_faults + g_restarts + 1 &&
            (memory_error_read32(MEMORY_ERROR_STATUS) & MEMORY_ERROR_AXI_RD) &&
            memory_error_skip_faulting_ld(cause, &g_expected_read_fault, &g_read_faults, NULL))
            return;
        trap_fail(cause, saved_t2);
    }
#ifdef FROST_TEST_FATAL_STOP_IRQ
    if (cause == (MCAUSE_INTERRUPT_BIT | 7ul) || cause == (MCAUSE_INTERRUPT_BIT | 3ul)) {
        g_test_irqs++;
        return;
    }
#endif
    uint32_t claim = aplic_claim_machine();
    if (claim == MEMORY_ERROR_APLIC_SOURCE) {
        if (g_expected_read_fault) {
            /* This returns to the load it preempted, which starts again. */
            g_restarts++;
            if (csr_read(mepc) != g_read_pc || saved_t2 != LD_SENTINEL ||
                g_restarts > RESTART_LIMIT)
                trap_fail(cause, saved_t2);
        }
        g_status_seen |= drain_status();
        g_irq_count++;
#ifdef FROST_TEST_FATAL_STOP_IRQ
    } else if (claim == EXTERNAL_IRQ_SOURCE) {
        g_test_irqs++;
#endif
    } else {
        g_other_claims++;
    }
}

__attribute__((naked, aligned(4))) static void memerr_irq_entry(void)
{
    __asm__ volatile("addi sp, sp, -128\n"
                     "sd ra, 0(sp)\n sd t0, 8(sp)\n sd t1, 16(sp)\n sd t2, 24(sp)\n"
                     "sd a0, 32(sp)\n sd a1, 40(sp)\n sd a2, 48(sp)\n sd a3, 56(sp)\n"
                     "sd a4, 64(sp)\n sd a5, 72(sp)\n sd a6, 80(sp)\n sd a7, 88(sp)\n"
                     "sd t3, 96(sp)\n sd t4, 104(sp)\n sd t5, 112(sp)\n sd t6, 120(sp)\n"
                     "mv a0, t2\n"
                     "call memerr_irq_c\n"
                     "ld ra, 0(sp)\n ld t0, 8(sp)\n ld t1, 16(sp)\n ld t2, 24(sp)\n"
                     "ld a0, 32(sp)\n ld a1, 40(sp)\n ld a2, 48(sp)\n ld a3, 56(sp)\n"
                     "ld a4, 64(sp)\n ld a5, 72(sp)\n ld a6, 80(sp)\n ld a7, 88(sp)\n"
                     "ld t3, 96(sp)\n ld t4, 104(sp)\n ld t5, 112(sp)\n ld t6, 120(sp)\n"
                     "addi sp, sp, 128\n"
                     "mret\n");
}

/* Wait until a register reads want, and return what it reads. */
static uint32_t wait_reg(uint32_t offset, uint32_t want)
{
    uint32_t value = 0;
    for (int i = 0; i < WAIT_LOOPS; i++) {
        value = memory_error_read32(offset);
        if (value == want)
            break;
    }
    return value;
}

static uint32_t wait_seen(uint32_t bits)
{
    for (int i = 0; i < WAIT_LOOPS; i++) {
        if ((g_status_seen & bits) == bits)
            break;
    }
    return g_status_seen & bits;
}

/* Load the refused line and return the destination register. Read the address
 * from mscratch at the ROB head. Speculative accesses can otherwise add
 * unrelated AXI errors. */
static __attribute__((noinline)) unsigned long load_refused_line(void)
{
    unsigned long result;
    g_expected_read_fault = 1;
    __asm__ volatile(".option push\n.option norvc\n"
                     "la t1, 1f\n la t2, g_read_pc\n sd t1, 0(t2)\n"
                     "csrw mscratch, %1\n csrr t0, mscratch\n"
                     "li t2, 0x13579bdf\n"
                     "1: ld t2, 0(t0)\n mv %0, t2\n.option pop"
                     : "=r"(result)
                     : "r"(RD_ERROR_LINE)
                     : "t0", "t1", "t2", "memory");
    return result;
}

/* Load the refused line with its interrupt enabled. The unit raises the level
 * before the failed fill reaches the ROB head, and a pending interrupt is
 * taken before the load's own fault. The handler then returns to the load,
 * which is refused again. While the handler only clears STATUS, this repeats.
 * Once it has masked the kind, the load reaches its fault, and the last error
 * stays pending until the kind is enabled again. */
static void check_interrupted_load(uint32_t clear_only)
{
    uint32_t restarts = g_restarts;
    uint32_t faults = g_read_faults;
    uint32_t errors = memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS);

    g_clear_only = clear_only;
    memory_error_write32(MEMORY_ERROR_IRQ_EN, MEMORY_ERROR_AXI_RD | MEMORY_ERROR_AXI_WR);
    unsigned long result = load_refused_line();
    uint32_t irqs = g_irq_count;
    check("irq-read-restarts", g_restarts - restarts, clear_only + 1);
    expect("irq-read-access-fault", g_read_faults - faults, 1);
    expect("irq-read-destination", result, LD_SENTINEL);
    expect("irq-rd-errs", memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS) - errors, clear_only + 2);
    expect("irq-read-masked", memory_error_read32(MEMORY_ERROR_IRQ_EN), 0);
    expect("irq-read-pending", memory_error_read32(MEMORY_ERROR_STATUS), MEMORY_ERROR_AXI_RD);
    memory_error_write32(MEMORY_ERROR_IRQ_EN, MEMORY_ERROR_AXI_RD | MEMORY_ERROR_AXI_WR);
    for (int i = 0; i < WAIT_LOOPS && g_irq_count == irqs; i++) {
    }
    expect("irq-read-reported", g_irq_count - irqs, 1);
    expect("irq-read-cleared", memory_error_read32(MEMORY_ERROR_STATUS), 0);
}

int main(void)
{
    uart_puts("\r\n=== Memory error unit test ===\r\n");

    /* Reset state; the bench's reader is present. */
    uint32_t caps = memory_error_read32(MEMORY_ERROR_CAPS);
    check("caps-ecc", caps & MEMORY_ERROR_CAPS_ECC, MEMORY_ERROR_CAPS_ECC);
    check("caps-version", MEMORY_ERROR_CAPS_VERSION(caps), 1);
    check("status-reset", memory_error_read32(MEMORY_ERROR_STATUS), 0);
    check("ce-count-reset", memory_error_read32(MEMORY_ERROR_CE_COUNT), 0);
    check("rd-errs-reset", memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS), 0);
    check("unmapped-reads-zero", memory_error_read32(0x40u), 0);

    set_trap_handler(memerr_irq_entry);
    if (!aplic_enable_machine_source(MEMORY_ERROR_APLIC_SOURCE)) {
        uart_puts("Memory error APLIC source setup refused\r\n<<FAIL>>\r\n");
        return 1;
    }
    memory_error_write32(MEMORY_ERROR_IRQ_EN, MEMORY_ERROR_AXI_RD | MEMORY_ERROR_AXI_WR);
    enable_external_interrupt();
    /* Keep MIE clear until both access faults have been handled. The
     * DDR monitor raises its interrupt before the failed fill returns through
     * both cache levels; servicing it first restarts the failing load, which
     * check_interrupted_load tests afterwards. */

    /* Repeat without invalidation. An installed failed fill would let the
     * second load succeed or replay an error without a new DDR request. */
    for (unsigned attempt = 1; attempt <= 2; attempt++) {
        unsigned long result = load_refused_line();
        check("read-access-fault", g_read_faults, attempt);
        check("read-disarmed", g_expected_read_fault, 0);
        check("read-destination", result, LD_SENTINEL);
        check("rd-errs", memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS), attempt);
        uint32_t axi_err = memory_error_read32(MEMORY_ERROR_AXI_ERR);
        check("rd-err-write-bit", MEMORY_ERROR_AXI_ERR_WRITE(axi_err), 0);
        check("rd-err-resp", MEMORY_ERROR_AXI_ERR_RESP(axi_err), AXI_RESP_SLVERR);
    }
    enable_interrupts();
    check("rd-err-irq", wait_seen(MEMORY_ERROR_AXI_RD), MEMORY_ERROR_AXI_RD);

    check_interrupted_load(CLEAR_ONLY_ROUNDS);
    check_interrupted_load(0);
    check("wr-errs-none", memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS), 0);

    /* Enabling both ECC kinds starts the bench's reports. */
    memory_error_write32(MEMORY_ERROR_IRQ_EN, MEMORY_ERROR_ALL);
    check("ce-count", wait_reg(MEMORY_ERROR_CE_COUNT, BENCH_CE_TOTAL), BENCH_CE_TOTAL);
    check("ue-count", wait_reg(MEMORY_ERROR_UE_COUNT, 1), 1);
    check("polls", wait_reg(MEMORY_ERROR_ECC_POLLS, BENCH_POLLS), BENCH_POLLS);
    check("ce-addr", memory_error_read64(MEMORY_ERROR_CE_ADDR), BENCH_CE_ADDR);
    check("ue-addr", memory_error_read64(MEMORY_ERROR_UE_ADDR), BENCH_UE_ADDR);
    uint32_t ecc_bits =
        MEMORY_ERROR_CE | MEMORY_ERROR_UE | MEMORY_ERROR_CE_ADDR_NEW | MEMORY_ERROR_UE_ADDR_NEW;
    check("ecc-irq", wait_seen(ecc_bits), ecc_bits);

    disable_interrupts();
    memory_error_write32(MEMORY_ERROR_IRQ_EN, 0);
    memory_error_write32(MEMORY_ERROR_STATUS, MEMORY_ERROR_ALL);
    check("status-cleared", memory_error_read32(MEMORY_ERROR_STATUS), 0);
    check("other-claims", g_other_claims, 0);

#ifdef FROST_TEST_FATAL_STOP_IRQ
    /* Service a bench interrupt before the writeback error and leave the
     * machine interrupt classes enabled for the stopped-hart check. */
    if (!aplic_enable_machine_source(EXTERNAL_IRQ_SOURCE)) {
        uart_puts("External APLIC source setup refused\r\n<<FAIL>>\r\n");
        return 1;
    }
    APLIC_SOURCECFG(APLIC_M_BASE, EXTERNAL_IRQ_SOURCE) = APLIC_SOURCE_EDGE_RISE;
    enable_timer_interrupt();
    enable_software_interrupt();
    enable_interrupts();
    uart_puts("\r\n<<EXPECT_IRQ>>\r\n");
    for (int i = 0; i < WAIT_LOOPS && !g_test_irqs; i++) {
    }
    check("irq-handler", g_test_irqs, 1);
    csr_write(mcause, 0);
    csr_write(mepc, 0);
#endif

    if (!g_ok) {
        uart_puts("\r\n<<FAIL>>\r\n");
        for (;;) {
        }
    }
    /* A buffered-store writeback error cannot be a precise trap. The bench
     * checks the sticky fatal address, DDR error counter and stopped retirement
     * after this banner; software cannot report success after the fatal stop. */
    uart_puts("\r\n<<EXPECT_FATAL>>\r\n");
    *(volatile uint64_t *) WR_ERROR_LINE = 0x5A5A5A5A5A5A5A5Aul;
    __asm__ volatile("fence.i" ::: "memory");
    /* The CSR read waits for the fence to retire. Address dependencies keep
     * the eviction reads behind it and behind one another, so speculative
     * fills cannot consume the eviction sequence before the store installs. */
    unsigned long dependency;
    __asm__ volatile("csrr %0, cycle" : "=r"(dependency) : : "memory");
    for (unsigned long k = 1; k <= EVICT_LINES; k++) {
        __asm__ volatile("and %0, %1, zero" : "=r"(dependency) : "r"(dependency));
        dependency = *(
            volatile uint64_t *) (cache_l2_alias(WR_ERROR_LINE, WR_ERROR_LINE + k * L2_TAG_STRIDE) +
                                  dependency);
    }
    for (;;) {
    }
    return 0;
}
