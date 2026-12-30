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
 * With PERF_COUNTERS=0, misa.X is clear and all five mperf* CSRs read zero.
 * mperfsel and mperfctl ignore writes. Writes to the read-only CSRs must
 * still report the faulting PC and instruction in an illegal-instruction trap.
 * The profiling library must report no counters, while the Zicntr cycle
 * and instret counters keep counting.
 */

#include <stdint.h>

#include "csr.h"
#include "ptr_asm.h"
#include "tomasulo_profile.h"
#include "trap.h"
#include "uart.h"

static int g_ok = 1;
static volatile unsigned long g_trap_count __attribute__((used));
static volatile unsigned long g_trap_cause __attribute__((used));
static volatile unsigned long g_trap_epc __attribute__((used));
static volatile unsigned long g_trap_tval __attribute__((used));

static void check(const char *name, unsigned long got, unsigned long want)
{
    if (got != want) {
        g_ok = 0;
        uart_printf("[FAIL] %s: got=%lx want=%lx\n", name, got, want);
    }
}

/* Preserve both temporaries across the trap and skip the 32-bit CSR instruction. */
__attribute__((naked, aligned(4))) static void perf_off_trap_handler(void)
{
    __asm__ volatile(".option push\n"
                     ".option norelax\n"
                     "addi sp, sp, -16\n"
                     "sd   t0, 0(sp)\n"
                     "sd   t1, 8(sp)\n"
                     "lla  t0, g_trap_count\n"
                     "ld   t1, 0(t0)\n"
                     "addi t1, t1, 1\n"
                     "sd   t1, 0(t0)\n"
                     "csrr t1, mcause\n"
                     "lla  t0, g_trap_cause\n"
                     "sd   t1, 0(t0)\n"
                     "csrr t1, mtval\n"
                     "lla  t0, g_trap_tval\n"
                     "sd   t1, 0(t0)\n"
                     "csrr t1, mepc\n"
                     "lla  t0, g_trap_epc\n"
                     "sd   t1, 0(t0)\n"
                     "addi t1, t1, 4\n"
                     "csrw mepc, t1\n"
                     "ld   t1, 8(sp)\n"
                     "ld   t0, 0(sp)\n"
                     "addi sp, sp, 16\n"
                     "mret\n"
                     ".option pop\n");
}

/* A zero source field suppresses the write for the set and clear forms. */
#define CHECK_RO_CSR_PURE_READ_OK(name, csr, op, src)                                              \
    do {                                                                                           \
        unsigned long value;                                                                       \
        __asm__ volatile(#op " %0, %1, " #src : "=r"(value) : "i"(csr) : "memory");                \
        check(name " " #op " reads zero", value, 0);                                               \
        check(name " " #op " no trap", g_trap_count, 0);                                           \
    } while (0)

/* Read the aligned instruction at the expected PC independently of mepc and mtval. */
#define CHECK_RO_CSR_WRITE_TRAPS(name, csr, op, src)                                               \
    do {                                                                                           \
        const volatile uint32_t *pc;                                                               \
        unsigned long before = g_trap_count;                                                       \
        __asm__ volatile(".balign 4\n"                                                             \
                         ".option push\n"                                                          \
                         ".option norvc\n"                                                         \
                         ".option norelax\n"                                                       \
                         "lla %0, 1f\n"                                                            \
                         "li t3, 1\n"                                                              \
                         "1: " #op " x0, %1, " #src "\n"                                           \
                         ".option pop\n"                                                           \
                         : "=&r"(pc)                                                               \
                         : "i"(csr)                                                                \
                         : "t3", "memory");                                                        \
        check(name " " #op " traps once", g_trap_count - before, 1);                               \
        check(name " " #op " mcause", g_trap_cause, EXC_ILLEGAL_INSN);                             \
        check(name " " #op " mepc", g_trap_epc, (uintptr_t) pc);                                   \
        check(name " " #op " mtval", g_trap_tval, *pc);                                            \
    } while (0)

static tomasulo_profile_snapshot_t snapshot;

int main(void)
{
    unsigned long old;
    volatile uint32_t spin = 0;

    uart_printf("perf_off_test: profiling counters absent\n");

    uintptr_t saved_mtvec = get_trap_handler();
    set_trap_handler(perf_off_trap_handler);
    unsigned long misa_x = (csr_read_imm(CSR_MISA) >> 23U) & 1UL;
    check("misa.X clear", misa_x, 0);
    check("mperfcount reads zero", csr_read_imm(CSR_MPERFCOUNT), 0);

    csr_write_imm(CSR_MPERFSEL, 7U);
    check("mperfsel ignores csrw", csr_read_imm(CSR_MPERFSEL), 0);
    __asm__ volatile("li t0, 0x55\n\tcsrrs %0, %1, t0" : "=r"(old) : "i"(CSR_MPERFSEL) : "t0");
    check("mperfsel csrrs returns zero", old, 0);
    check("mperfsel ignores csrrs", csr_read_imm(CSR_MPERFSEL), 0);

    csr_write_imm(CSR_MPERFCTL, 3U);
    check("mperfctl reads zero", csr_read_imm(CSR_MPERFCTL), 0);
    check("mperfdata reads zero", csr_read_imm(CSR_MPERFDATA), 0);
    check("mperfdatah reads zero", csr_read_imm(CSR_MPERFDATAH), 0);
    check("stub accesses raised no trap", g_trap_count, 0);

    CHECK_RO_CSR_PURE_READ_OK("mperfcount", CSR_MPERFCOUNT, csrrs, x0);
    CHECK_RO_CSR_PURE_READ_OK("mperfcount", CSR_MPERFCOUNT, csrrc, x0);
    CHECK_RO_CSR_PURE_READ_OK("mperfdata", CSR_MPERFDATA, csrrsi, 0);
    CHECK_RO_CSR_PURE_READ_OK("mperfdatah", CSR_MPERFDATAH, csrrci, 0);

    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrw, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrs, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrc, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrwi, 1);
    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrsi, 1);
    CHECK_RO_CSR_WRITE_TRAPS("mperfcount", CSR_MPERFCOUNT, csrrci, 1);

    CHECK_RO_CSR_WRITE_TRAPS("mperfdata", CSR_MPERFDATA, csrrw, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfdata", CSR_MPERFDATA, csrrs, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfdata", CSR_MPERFDATA, csrrwi, 1);

    CHECK_RO_CSR_WRITE_TRAPS("mperfdatah", CSR_MPERFDATAH, csrrw, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfdatah", CSR_MPERFDATAH, csrrc, t3);
    CHECK_RO_CSR_WRITE_TRAPS("mperfdatah", CSR_MPERFDATAH, csrrsi, 1);

    check("mperfcount still zero", csr_read_imm(CSR_MPERFCOUNT), 0);
    check("mperfdata still zero", csr_read_imm(CSR_MPERFDATA), 0);
    check("mperfdatah still zero", csr_read_imm(CSR_MPERFDATAH), 0);

    tomasulo_profile_take_snapshot(&snapshot);
    check("library sees no counters", snapshot.counter_count, 0);

    uint64_t cycles_before = rdcycle64();
    uint64_t instret_before = rdinstret64();
    for (uint32_t i = 0; i < 64U; i++)
        spin += i;
    uint64_t cycles_after = rdcycle64();
    uint64_t instret_after = rdinstret64();
    check("spin sum", spin, 63 * 64 / 2);
    check("cycle keeps counting", cycles_after > cycles_before, 1);
    check("instret keeps counting", instret_after > instret_before, 1);

    csr_write_ptr(mtvec, saved_mtvec);
    check("total traps", g_trap_count, 12);
    uart_printf("misa.X=%lu traps=%lu\n", misa_x, g_trap_count);
    uart_printf(g_ok ? "\n<<PASS>>\n" : "\n<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
