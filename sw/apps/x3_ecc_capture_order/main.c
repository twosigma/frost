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

/* UART partner of fpga/ddr_ecc/x3_ecc_capture_order.tcl. The JTAG master
 * writes whole DDR lines while this program waits in BRAM. */
#include <stdint.h>

#include "memory_error.h"
#include "timer.h"
#include "trap.h"
#include "uart.h"

/* LINE_B, the last line of DDR, is in the capability tag table of an RVY
 * design, which also refuses the injection of errors. */
#ifdef FROST_RVY_TAG_TABLE
#error X3 ECC injection needs a build for a design without RVY
#endif

#define LINE_A 0x80000040ul
#define LINE_B 0xbfffffc0ul
#define DATA 0xa55aa55aa55aa55aul

static volatile uintptr_t expected, tval;
static volatile unsigned traps;
extern char probe_ld[];

static void __attribute__((noreturn)) fail(const char *reason, unsigned long value)
{
    uart_printf("X3ECC FAIL %s %lx\n", reason, value);
    for (;;) {
    }
}

static void __attribute__((interrupt("machine"), aligned(4))) handler(void)
{
    if (csr_read(mcause) != 5 || csr_read(mepc) != (uintptr_t) probe_ld || !expected ||
        csr_read(mtval) != expected)
        fail("unexpected trap", csr_read(mepc));
    tval = csr_read(mtval);
    traps++;
    csr_write(mepc, csr_read(mepc) + 4);
}

static void invalidate(uintptr_t pa)
{
    if (pa < 0x80000000ul || pa > LINE_B || pa % 64)
        fail("line", pa);
    __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2\n fence rw,rw" : : "r"(pa) : "memory");
}

/* A single labelled 32-bit instruction makes both mepc and its successor
 * unambiguous. The host requires one precise fault for every UE probe. */
static void __attribute__((noinline, noclone)) probe(uintptr_t pa)
{
    unsigned before = traps;
    expected = pa;
    uint64_t value;
    __asm__ volatile(".option push\n .option norvc\n"
                     "probe_ld: ld %0, 0(%1)\n .option pop"
                     : "=r"(value)
                     : "r"(pa)
                     : "memory");
    expected = 0;
    if (before == traps && value != DATA)
        fail("read data", value);
}

static uint32_t polls(void)
{
    return memory_error_read32(MEMORY_ERROR_ECC_POLLS);
}

static void wait_polls(unsigned count)
{
    unsigned start = polls();
    uint64_t begin = rdcycle64();
    while (polls() - start < count)
        if (rdcycle64() - begin > FPGA_CPU_CLK_FREQ)
            fail("poll timeout", start);
    if (!(memory_error_read32(MEMORY_ERROR_CAPS) & MEMORY_ERROR_CAPS_ECC))
        fail("ECC inactive", polls());
}

/* One cold CE per poll. Check each individual publication so a later good
 * address cannot mask a torn one. A competing clear can erase a capture
 * in T. In that case the previous address must survive unchanged. */
static unsigned paced(char op, uintptr_t pa, unsigned *status)
{
    unsigned reads = 0;
    uint64_t previous = memory_error_read64(MEMORY_ERROR_CE_ADDR);
    if (op != 'N')
        uart_puts("X3ECC STREAM\n");
    wait_polls(1);
    for (;;) {
        uintptr_t line = op == 'T' ? (reads % 2 ? LINE_B : LINE_A) : pa;
        invalidate(line);
        /* The fence holds the ROB head until cbo.flush drains. Make the
         * probe address depend on the subsequent head-only MMIO read so a
         * speculative cold miss cannot count an extra CE. The two XORs
         * recover the original line address. */
        uint32_t poll = polls();
        __asm__ volatile("xor %0, %0, %1\n xor %0, %0, %1" : "+&r"(line) : "r"(poll));
        probe(line);
        reads++;
        wait_polls(1);
        unsigned flags = memory_error_read32(MEMORY_ERROR_STATUS);
        uint64_t addr = memory_error_read64(MEMORY_ERROR_CE_ADDR);
        if (flags & MEMORY_ERROR_CE_ADDR_NEW) {
            if (addr != line)
                fail("CE address", addr);
        } else if (op != 'T' || addr != previous) {
            fail("missing or changed CE address", addr);
        }
        previous = addr;
        *status |= flags;
        memory_error_write32(MEMORY_ERROR_STATUS, flags);
        if (op == 'N' ? reads == 127 : reads >= 3 && uart_rx_available()) {
            if (op != 'N' && uart_getchar() != '!')
                fail("stream stop", reads);
            return reads;
        }
        if (reads >= 60000)
            fail("stream timeout", reads);
    }
}

/* The command is one letter and exactly eight lowercase hex digits. */
static unsigned argument(void)
{
    unsigned value = 0;
    for (unsigned i = 0; i < 8; ++i) {
        unsigned c = uart_getchar();
        if (c >= '0' && c <= '9')
            value = (value << 4) + (c - '0');
        else if (c >= 'a' && c <= 'f')
            value = (value << 4) + (c - 'a' + 10);
        else
            fail("digit", c);
    }
    return value;
}

int main(void)
{
    set_trap_handler(handler);
    memory_error_write32(MEMORY_ERROR_IRQ_EN, 0);
    for (;;) {
        char op = uart_getchar();
        unsigned arg = argument();
        unsigned reads = 0, status = 0;
        uint64_t delay = 0;
        tval = traps = 0;
        wait_polls(3);
        memory_error_write32(MEMORY_ERROR_STATUS, MEMORY_ERROR_ALL);
        if (op == 'R') {
            invalidate(arg);
            wait_polls(1);
            probe(arg);
            reads = 1;
        } else if (op == 'N' || op == 'S' || op == 'T') {
            reads = paced(op, arg, &status);
        } else if (op == 'D') {
            /* Sweep the second miss across the next CE clear or count
             * rewrite. Delay is measured in CPU clocks from seeing POLLS. */
            invalidate(LINE_A);
            invalidate(LINE_B);
            wait_polls(1);
            uint64_t start = rdcycle64();
            probe(LINE_A);
            do {
                delay = rdcycle64() - start;
            } while (delay < arg);
            probe(LINE_B);
            reads = 2;
        } else if (op != 'Q') {
            fail("command", op);
        }
        wait_polls(3);
        status |= memory_error_read32(MEMORY_ERROR_STATUS);
        uart_printf("X3ECC %c %x %x %x %lx %x %x %x %x %x %x %lx %lx %x %lx\n",
                    op,
                    arg,
                    reads,
                    traps,
                    tval,
                    status,
                    memory_error_read32(MEMORY_ERROR_CE_COUNT),
                    memory_error_read32(MEMORY_ERROR_UE_COUNT),
                    memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS),
                    memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS),
                    memory_error_read32(MEMORY_ERROR_AXI_ERR),
                    memory_error_read64(MEMORY_ERROR_CE_ADDR),
                    memory_error_read64(MEMORY_ERROR_UE_ADDR),
                    polls(),
                    delay);
    }
}
