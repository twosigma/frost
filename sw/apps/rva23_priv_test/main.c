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

/* RVA23 audit routes T6/T8: Sstvecd, Sstvala, Ssu64xl and Sscounterenw.
 * Every comparison is exact except the free-running time counter's value.
 * Failed comparisons print their operands before the final failure marker. */
#include <stdint.h>

#include "trap.h"
#include "uart.h"

#define ENABLES 0x7fful /* CY, TM, IR, HPM3..10; HPM11..31 are zero-only. */
#define IRQ_SSIP ((1ul << 63) | 1ul)
#define UXL_MASK (3ul << 32)

static volatile unsigned long g_cause, g_tval, g_epc, g_value;
static volatile unsigned long g_scause, g_stval, g_sepc, g_entry;

__attribute__((naked, aligned(4))) static void m_handler(void)
{
    __asm__ volatile("csrr t0, mcause\nla t1, g_cause\nsd t0, 0(t1)\n"
                     "csrr t0, mtval\nla t1, g_tval\nsd t0, 0(t1)\n"
                     "csrr t0, mepc\nla t1, g_epc\nsd t0, 0(t1)\n"
                     "la t1, g_value\nsd a0, 0(t1)\n"
                     "csrr t0, mscratch\ncsrw mepc, t0\n"
                     "li t0, 0x1800\ncsrs mstatus, t0\nmret\n");
}

/* BASE is 4 mod 64, exercising the minimum Direct alignment. Slot one
 * distinguishes a vectored SSIP from a Direct interrupt or an exception. */
extern char s_vectors[];
__asm__(".text\n.balign 64\n.word 0x13\n.global s_vectors\ns_vectors:\n"
        ".option push\n.option norvc\nj 1f\nj 2f\n"
        "1: li a4, 0\nj 3f\n2: li a4, 1\n"
        "3: la t1, g_entry\nsd a4, 0(t1)\n"
        "csrr t0, scause\nla t1, g_scause\nsd t0, 0(t1)\n"
        "csrr t0, stval\nla t1, g_stval\nsd t0, 0(t1)\n"
        "csrr t0, sepc\nla t1, g_sepc\nsd t0, 0(t1)\n"
        "csrw sie, zero\ncsrci sip, 2\necall\nj .\n.option pop\n");

#define BODY(name, insn)                                                                           \
    extern char name[];                                                                            \
    __asm__(".text\n.balign 4\n.global " #name "\n" #name ":\n.option push\n.option norvc\n" insn  \
            "\necall\nj .\n.option pop\n");

BODY(b_stvec, "csrw stvec, a0\ncsrr a0, stvec")
BODY(b_uxl, "csrw sstatus, a0\ncsrr a0, sstatus")
BODY(b_enables, "csrw scounteren, a0\ncsrr a0, scounteren")
BODY(b_u64, "li a0, 0x1234567887654321\nli a1, 0x100000000\nadd a0, a0, a1")
BODY(b_illegal, ".word 0xfedcba8b")
BODY(b_compressed, ".half 0x001c\n.half 0xffff")
BODY(b_ecall, "ecall")
BODY(b_ebreak, "ebreak")
BODY(b_cebreak, ".half 0x9002\n.half 0xffff")
BODY(b_lr, "lr.d a0, (a0)")
BODY(b_amo, "amoadd.d a0, a1, (a0)")
BODY(b_wait, "li t2, 1024\n1: addi t2, t2, -1\nbnez t2, 1b")

#define COUNTER(n) BODY(counter_##n, "csrr a0, " #n)
COUNTER(0xc00)
COUNTER(0xc01)
COUNTER(0xc02)
COUNTER(0xc03)
COUNTER(0xc04)
COUNTER(0xc05)
COUNTER(0xc06)
COUNTER(0xc07)
COUNTER(0xc08)
COUNTER(0xc09)
COUNTER(0xc0a)
static const void *const counters[] = {counter_0xc00,
                                       counter_0xc01,
                                       counter_0xc02,
                                       counter_0xc03,
                                       counter_0xc04,
                                       counter_0xc05,
                                       counter_0xc06,
                                       counter_0xc07,
                                       counter_0xc08,
                                       counter_0xc09,
                                       counter_0xc0a};

static void run(unsigned long mode, const void *pc, unsigned long arg)
{
    register unsigned long a0 __asm__("a0") = arg;
    g_cause = g_tval = g_epc = g_value = ~0ul;
    g_scause = g_stval = g_sepc = g_entry = ~0ul;
    __asm__ volatile("la t0, 1f\ncsrw mscratch, t0\n"
                     "li t0, 0x1800\ncsrc mstatus, t0\n"
                     "slli t0, %1, 11\ncsrs mstatus, t0\ncsrw mepc, %2\nmret\n1:\n"
                     : "+r"(a0)
                     : "r"(mode), "r"(pc)
                     : "t0", "t1", "t2", "a1", "a4", "memory");
}

static int equal(const char *name, unsigned long got, unsigned long want)
{
    if (got == want)
        return 1;
    uart_printf("[FAIL] %s got=%lx want=%lx\r\n", name, got, want);
    return 0;
}

static int stvec_test(void)
{
    int ok = 1;
    for (unsigned bit = 2; bit < 64; bit++) {
        for (unsigned invert = 0; invert < 2; invert++) {
            unsigned long base = ((1ul << bit) ^ (invert ? ~0ul : 0ul)) & ~3ul;
            for (unsigned mode = 0; mode < 2; mode++) {
                unsigned long value = base | mode;
                csr_write(stvec, value);
                ok &= equal("M stvec BASE/MODE", csr_read(stvec), value);
                run(1, b_stvec, value);
                ok &= equal("S stvec write legal", g_cause, 9);
                ok &= equal("S stvec BASE/MODE", g_value, value);
                ok &= equal("stvec shared view", csr_read(stvec), value);
            }
        }
    }
    uart_puts(ok ? "[PASS] Sstvecd BASE bits 63:2, Direct/Vectored\r\n" : "");
    csr_write(stvec, (unsigned long) s_vectors);
    return ok;
}

static int uxl_test(void)
{
    int ok = 1;
    unsigned long saved = csr_read(mstatus);
    for (unsigned uxl = 0; uxl < 4; uxl++) {
        csr_write(mstatus, (saved & ~UXL_MASK) | ((unsigned long) uxl << 32));
        ok &= equal("mstatus UXL", (csr_read(mstatus) >> 32) & 3, 2);
        run(1, b_uxl, (csr_read(sstatus) & ~UXL_MASK) | ((unsigned long) uxl << 32));
        ok &= equal("S sstatus write legal", g_cause, 9);
        ok &= equal("sstatus UXL", (g_value >> 32) & 3, 2);
        run(0, b_u64, 0);
        ok &= equal("U RV64 ecall", g_cause, 8);
        ok &= equal("U RV64 add", g_value, 0x1234567987654321ul);
    }
    csr_write(mstatus, saved);
    uart_puts(ok ? "[PASS] Ssu64xl UXL writes 0/1/2/3 and U RV64 arithmetic\r\n" : "");
    return ok;
}

static int counter_test(void)
{
    int ok = 1;
    csr_write(mcountinhibit, ~0ul);
    csr_write(mcounteren, ENABLES);
    for (unsigned bit = 0; bit < 32; bit++) {
        unsigned long pattern = 1ul << bit;
        for (unsigned invert = 0; invert < 2; invert++) {
            unsigned long value = pattern ^ (invert ? ~0ul : 0ul);
            csr_write(scounteren, value);
            ok &= equal("M scounteren walking bits", csr_read(scounteren), value & ENABLES);
            run(1, b_enables, value);
            ok &= equal("S scounteren write legal", g_cause, 9);
            ok &= equal("S scounteren walking bits", g_value, value & ENABLES);
            ok &= equal("scounteren shared view", csr_read(scounteren), value & ENABLES);
        }
    }
    for (unsigned bit = 0; bit < 11; bit++) {
        const void *body = counters[bit];
        unsigned long insn = *(const uint32_t *) body;
        csr_write(mcounteren, 1ul << bit);
        csr_write(scounteren, 0);
        run(0, body, 0);
        ok &= equal("U counter disabled cause", g_cause, 2);
        ok &= equal("U counter disabled tval", g_tval, insn);
        ok &= equal("U counter disabled epc", g_epc, (unsigned long) body);
        run(1, body, 0);
        ok &= equal("S ignores scounteren", g_cause, 9);
        unsigned long value = g_value;
        run(1, b_enables, 1ul << bit);
        run(0, body, 0);
        ok &= equal("U enabled by S write", g_cause, 8);
        if (bit != 1)
            ok &= equal("U counter shadow", g_value, value);
        csr_write(mcounteren, 0);
        for (unsigned mode = 0; mode < 2; mode++) {
            run(mode, body, 0);
            ok &= equal("mcounteren dominates cause", g_cause, 2);
            ok &= equal("mcounteren dominates tval", g_tval, insn);
        }
    }
    csr_write(mcounteren, ENABLES);
    csr_write(scounteren, ENABLES);
    uart_puts(ok ? "[PASS] Sscounterenw CY/TM/IR/HPM3..10 and S/U access gates\r\n" : "");
    return ok;
}

static int trap_test(void)
{
    int ok = 1;
    static const struct {
        const void *body;
        unsigned long cause, tval;
    } cases[] = {{b_illegal, 2, 0xfedcba8b},
                 {b_compressed, 2, 0x001c},
                 {b_ecall, 8, 0},
                 {b_ebreak, 3, (unsigned long) b_ebreak},
                 {b_cebreak, 3, (unsigned long) b_cebreak},
                 {b_lr, 4, 0x81010001},
                 {b_amo, 6, 0x81010001}};
    for (unsigned vector = 0; vector < 2; vector++) {
        csr_write(stvec, (unsigned long) s_vectors | vector);
        for (unsigned i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
            csr_write(medeleg, 1ul << cases[i].cause);
            run(0, cases[i].body, 0x81010001);
            ok &= equal("delegated cause", g_scause, cases[i].cause);
            ok &= equal("delegated stval", g_stval, cases[i].tval);
            ok &= equal("delegated sepc", g_sepc, (unsigned long) cases[i].body);
            ok &= equal("synchronous entry at BASE", g_entry, 0);
            ok &= equal("S to M ecall", g_cause, 9);
            ok &= equal("S ecall mtval", g_tval, 0);
        }
        csr_write(medeleg, 0);
        csr_write(mideleg, 2);
        csr_write(sie, 2);
        csr_set(mstatus, 2);
        csr_set(mip, 2);
        run(1, b_wait, 0);
        ok &= equal("SSIP cause", g_scause, IRQ_SSIP);
        ok &= equal("SSIP stval", g_stval, 0);
        ok &= equal("SSIP Direct/Vectored entry", g_entry, vector);
        ok &= equal("SSIP handler return", g_cause, 9);
        csr_clear(mstatus, 2);
        csr_write(mideleg, 0);
    }
    uart_puts(ok ? "[PASS] Sstvala exact traps and Direct/Vectored dispatch\r\n" : "");
    return ok;
}

int main(void)
{
    uart_puts("\r\nRVA23 privileged properties (T6/T8)\r\n");
    set_trap_handler(m_handler);
    csr_write(mie, 0);
    csr_write(mideleg, 0);
    csr_write(medeleg, 0);
    csr_write(satp, 0);
    int ok = stvec_test();
    ok &= uxl_test();
    ok &= counter_test();
    ok &= trap_test();
    uart_puts(ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
}
