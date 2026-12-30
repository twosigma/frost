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
 * Directed CSR test.
 *
 * Check interrupt-enable writes and the counter controls used by OpenSBI's
 * SBI PMU and Sstc setup. mcountinhibit implements CY, IR and HPM3..10; writable
 * counter aliases must preserve all 64 bits.
 * Pure reads must not suppress counter increments. Writes to minstret
 * replace the writing instruction's increment; write intent comes from the
 * rs1/uimm encoding, even when a nonzero rs1 names a register containing zero.
 *
 * The UART helpers are inline here rather than taken from lib/src/uart.c, so
 * that a fault in the library cannot mask or cause a failure on the CSR path
 * under test.
 *
 * The test also builds as RVY pure-capability code. There a pointer is a
 * capability, so the UART pointer is derived through pointer.h rather than
 * cast from its address.
 */

#include <stdint.h>

#include "pointer.h"

#define UART_BASE 0x40000000
#ifdef __CHERI_PURE_CAPABILITY__
#define uart ((volatile uint8_t *) frost_mmio(UART_BASE, 1))
#else
volatile uint8_t *uart = (volatile uint8_t *) UART_BASE;
#endif

static inline void uart_putc(char c)
{
    *uart = c;
}

static inline void uart_puts(const char *s)
{
    while (*s)
        uart_putc(*s++);
}

static inline void uart_hex(uint32_t val)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = 28; i >= 0; i -= 4) {
        uart_putc(hex[(val >> i) & 0xF]);
    }
}

static inline void uart_hex64(uint64_t val)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = 60; i >= 0; i -= 4) {
        uart_putc(hex[(val >> i) & 0xF]);
    }
}

static int g_failed;

/* Report one named check; any failure makes the run end with <<FAIL>>. */
static void check(const char *name, int ok)
{
    uart_puts(ok ? "  ok   " : "  FAIL ");
    uart_puts(name);
    uart_puts("\r\n");
    if (!ok)
        g_failed = 1;
}

/* CSR helpers by numeric address (the toolchain names mcountinhibit, but the
 * numeric form keeps the test independent of assembler spellings). */
#define CSR_MCOUNTINHIBIT 0x320
#define CSR_MCYCLE 0xB00
#define CSR_MINSTRET 0xB02
#define CSR_CYCLE 0xC00
#define CSR_INSTRET 0xC02
#define csr_read(csr)                                                                              \
    ({                                                                                             \
        uint64_t __v;                                                                              \
        __asm volatile("csrr %0, " #csr : "=r"(__v));                                              \
        __v;                                                                                       \
    })
#define csr_write(csr, v) __asm volatile("csrw " #csr ", %0" ::"r"((uint64_t) (v)))
#define csr_set(csr, v) __asm volatile("csrs " #csr ", %0" ::"r"((uint64_t) (v)))
#define csr_clear(csr, v) __asm volatile("csrc " #csr ", %0" ::"r"((uint64_t) (v)))

/* Burn a few instructions so instret has something to count (or not). */
static void spin(void)
{
    for (volatile int i = 0; i < 16; i++)
        ;
}

/* One starting read and exactly 512 intervening instructions retire before
 * the ending sample. No compiler-generated loop control or interrupt can
 * contribute to this interval. Check each alias independently. */
#define READ_LOOP_COUNT 512
static uint64_t instret_read_loop_delta(int machine)
{
    uint64_t start, end;
#define SAMPLE(csr)                                                                                \
    __asm volatile("csrr %0, " #csr "\n.rept %c2\ncsrr t0, " #csr "\n.endr\ncsrr %1, " #csr        \
                   : "=&r"(start), "=r"(end)                                                       \
                   : "i"(READ_LOOP_COUNT)                                                          \
                   : "t0")
    if (machine)
        SAMPLE(0xB02);
    else
        SAMPLE(0xC02);
#undef SAMPLE
    return end - start;
}

/* FROST's mtime advances once per CPU clock independently of mcycle. Bracket
 * each mcycle sample with time reads to bound its sampling instant, then
 * require its elapsed ticks to fit the independent timer's interval. This
 * catches reads that accidentally write mcycle and lose ticks without
 * comparing the execution times of differently placed instruction loops. */
static void check_mcycle_reads(void)
{
    uint64_t start_lo, start, start_hi, end_lo, end, end_hi, scratch;
    __asm volatile("rdtime %0\n"
                   "csrr %1, 0xB00\n"
                   "rdtime %2\n"
                   : "=&r"(start_lo), "=&r"(start), "=&r"(start_hi));
    for (int i = 0; i < READ_LOOP_COUNT; i++)
        __asm volatile("csrr %0, 0xB00" : "=r"(scratch));
    __asm volatile("rdtime %0\n"
                   "csrr %1, 0xB00\n"
                   "rdtime %2\n"
                   : "=&r"(end_lo), "=&r"(end), "=&r"(end_hi));
    (void) scratch;

    uint64_t elapsed = end - start;
    uint64_t lower = end_lo - start_hi;
    uint64_t upper = end_hi - start_lo;
    uart_puts("  mcycle elapsed and independent time bounds: ");
    uart_hex64(elapsed);
    uart_putc(' ');
    uart_hex64(lower);
    uart_putc(' ');
    uart_hex64(upper);
    uart_puts("\r\n");
    /* Keep the observation windows narrower than the 512 deliberately
     * exercised reads, so a broad timing interval cannot hide a lost tick
     * on every read. Normal fetch latency comfortably meets this bound. */
    check("counter sampling windows resolve lost ticks", upper - lower < READ_LOOP_COUNT);
    check("mcycle reads cost no ticks", elapsed >= lower && elapsed <= upper);
}

static void counter_tests(void)
{
    uint64_t a, b, c;

    uart_puts("\r\nTest 4: mcountinhibit WARL mask is 0x7FD\r\n");
    a = csr_read(0x320);
    check("reset value is 0", a == 0);
    csr_write(0x320, 0xFFFFFFFFFFFFFFFFull);
    a = csr_read(0x320);
    uart_puts("  all-ones write reads ");
    uart_hex64(a);
    uart_puts("\r\n");
    check("CY, IR and HPM3-10 stick", a == 0x7FD);
    csr_write(0x320, 0);
    check("clears to 0", csr_read(0x320) == 0);

    uart_puts("\r\nTest 5: CY stops cycle, IR stops instret\r\n");
    csr_set(0x320, 0x1); /* CY */
    a = csr_read(0xC00);
    spin();
    b = csr_read(0xC00);
    check("cycle frozen while CY=1", a == b);
    c = csr_read(0xC02);
    spin();
    check("instret still counts while only CY=1", csr_read(0xC02) > c);
    csr_clear(0x320, 0x1);
    a = csr_read(0xC00);
    spin();
    check("cycle runs again after CY cleared", csr_read(0xC00) > a);

    csr_set(0x320, 0x4); /* IR */
    a = csr_read(0xC02);
    spin();
    b = csr_read(0xC02);
    check("instret frozen while IR=1", a == b);
    c = csr_read(0xC00);
    spin();
    check("cycle still counts while only IR=1", csr_read(0xC00) > c);
    csr_clear(0x320, 0x4);
    a = csr_read(0xC02);
    spin();
    check("instret runs again after IR cleared", csr_read(0xC02) > a);

    uart_puts("\r\nTest 6: mcycle/minstret are 64-bit writable from M-mode\r\n");
    /* Read both views back to back, before any printing, so the bounds
     * only have to cover the few cycles between two csrr instructions. */
    csr_write(0xB00, 0x8000000012345678ull); /* Linux starts counting events at 2^63 */
    a = csr_read(0xC00);
    b = csr_read(0xB00);
    uart_puts("  cycle/mcycle after the mcycle write: ");
    uart_hex64(a);
    uart_putc(' ');
    uart_hex64(b);
    uart_puts("\r\n");
    check("cycle reflects the written value",
          a >= 0x8000000012345678ull && a < 0x8000000012345678ull + 256);
    check("mcycle reads the same counter", b >= a && b < a + 256);
    csr_write(0xB02, 0x7FFFFFFFFFFFFFF0ull);
    a = csr_read(0xC02);
    spin();
    b = csr_read(0xB02);
    uart_puts("  instret/minstret after the minstret write: ");
    uart_hex64(a);
    uart_putc(' ');
    uart_hex64(b);
    uart_puts("\r\n");
    check("instret reflects the written value",
          a >= 0x7FFFFFFFFFFFFFF0ull && a < 0x7FFFFFFFFFFFFFF0ull + 8);
    check("minstret reads the same counter and advances", b > a && b < a + 512);
    /* Read-modify-write forms compose over the live counter. */
    csr_write(0xB00, 0x100);
    csr_set(0xB00, 0x8000000000000000ull);
    a = csr_read(0xB00);
    check("csrs composes over the live mcycle",
          a >= 0x8000000000000100ull && a < 0x8000000000000100ull + 256);
    csr_write(0xB00, 0);
    a = csr_read(0xC00);
    check("mcycle write of 0 restarts from 0", a < 256);

    uart_puts("\r\nTest 7: M-mode reads of mcycle/minstret are pure reads\r\n");
    check_mcycle_reads();
    c = instret_read_loop_delta(0);
    a = instret_read_loop_delta(1);
    uart_puts("  instret-loop deltas via instret/minstret: ");
    uart_hex64(c);
    uart_putc(' ');
    uart_hex64(a);
    uart_puts("\r\n");
    check("instret reads drop no retirements", c == READ_LOOP_COUNT + 1);
    check("minstret reads drop no retirements", a == READ_LOOP_COUNT + 1);

    uart_puts("\r\nTest 8: a minstret write replaces the writer's own increment\r\n");
    /* Zicsr: the value an instruction writes to minstret is the value the
     * next instruction reads. Each sequence is one asm statement, so nothing
     * runs between its instructions. */
    const uint64_t v = 0x1000;
    const uint64_t zero = 0;
    __asm volatile("csrw 0xB02, %1\n\tcsrr %0, 0xB02" : "=r"(a) : "r"(v));
    uart_puts("  csrw minstret, V; csrr minstret: ");
    uart_hex64(a);
    uart_puts("\r\n");
    check("the next instruction reads V", a == v);
    __asm volatile("csrw 0xB02, %1\n\tli t0, 0\n\tcsrr %0, 0xB02" : "=r"(a) : "r"(v) : "t0");
    check("one instruction later reads V + 1", a == v + 1);
    /* Write intent comes from the encoding: a set or clear with a nonzero
     * rs1 writes even when that register holds 0, while rs1 = x0 or
     * uimm = 0 makes a pure read, which counts itself. */
    __asm volatile("csrw 0xB02, %1\n\tcsrs 0xB02, %2\n\tcsrr %0, 0xB02"
                   : "=r"(a)
                   : "r"(v), "r"(zero));
    check("csrs with a zero register is a write", a == v);
    __asm volatile("csrw 0xB02, %1\n\tcsrc 0xB02, %2\n\tcsrr %0, 0xB02"
                   : "=r"(a)
                   : "r"(v), "r"(zero));
    check("csrc with a zero register is a write", a == v);
    __asm volatile("csrw 0xB02, %1\n\tcsrrs x0, 0xB02, x0\n\tcsrr %0, 0xB02" : "=r"(a) : "r"(v));
    check("csrrs with rs1 = x0 is a read", a == v + 1);
    __asm volatile("csrw 0xB02, %1\n\tcsrrci x0, 0xB02, 0\n\tcsrr %0, 0xB02" : "=r"(a) : "r"(v));
    check("csrrci with uimm = 0 is a read", a == v + 1);
    /* With mcountinhibit.IR set nothing counts, so a write reads back V. */
    csr_set(0x320, 0x4);
    __asm volatile("csrw 0xB02, %1\n\tcsrr %0, 0xB02" : "=r"(a) : "r"(v));
    csr_clear(0x320, 0x4);
    check("with IR set the next instruction reads V", a == v);
}

int main(void)
{
    uint32_t val;

    uart_puts("\r\n=== CSR Test ===\r\n");

    __asm volatile("csrr %0, mstatus" : "=r"(val));
    uart_puts("Initial mstatus: ");
    uart_hex(val);
    uart_puts("\r\n");

    __asm volatile("csrr %0, mie" : "=r"(val));
    uart_puts("mie: ");
    uart_hex(val);
    uart_puts("\r\n");

    __asm volatile("csrr %0, mip" : "=r"(val));
    uart_puts("mip: ");
    uart_hex(val);
    uart_puts("\r\n");

    /* Mask interrupt sources and start with MIE set to exercise both edges. */
    csr_write(mie, 0);
    check("interrupt sources masked", csr_read(mie) == 0);
    csr_set(mstatus, 0x8);
    check("initial mstatus.MIE set", (csr_read(mstatus) & 0x8) == 0x8);

    /* Test 1: write mstatus with MIE=0. */
    uart_puts("\r\nTest 1: csrw mstatus with MIE=0\r\n");
    uart_putc('A');
    __asm volatile("csrw mstatus, %0" ::"r"(0x00001800)); /* MPP=11, MIE=0 */
    uart_putc('B');
    val = csr_read(mstatus);
    check("MPP=M, MIE=0", (val & 0x1808) == 0x1800);
    uart_puts("mstatus after: ");
    uart_hex(val);
    uart_puts("\r\n");

    /* Test 2: write mstatus with MIE=1. */
    uart_puts("\r\nTest 2: csrw mstatus with MIE=1\r\n");
    uart_putc('C');
    uart_puts(" - About to set MIE=1...\r\n");

    __asm volatile("csrw mstatus, %0" ::"r"(0x00001808)); /* MPP=11, MIE=1 */

    uart_putc('D');
    val = csr_read(mstatus);
    check("MPP=M, MIE=1", (val & 0x1808) == 0x1808);
    uart_puts("mstatus after: ");
    uart_hex(val);
    uart_puts("\r\n");

    csr_clear(mstatus, 8);
    check("MIE clears after enable", !(csr_read(mstatus) & 8));

    /* Test 3: print mip after the interrupt-enable writes. */
    __asm volatile("csrr %0, mip" : "=r"(val));
    uart_puts("mip after: ");
    uart_hex(val);
    uart_puts("\r\n");

    counter_tests();

    if (g_failed) {
        uart_puts("\r\n=== CSR tests FAILED ===\r\n");
        uart_puts("<<FAIL>>\r\n");
        for (;;)
            ;
    }

    uart_puts("\r\n=== All Tests PASSED ===\r\n");
    uart_puts("<<PASS>>\r\n");

    for (;;)
        ;

    return 0;
}
