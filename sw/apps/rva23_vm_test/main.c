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

/* RVA23 routes T4/T6/T7: coherent cached DDR page tables at all three levels,
 * software-managed A/D faults, exact supervisor fault values, and ordered
 * data/instruction remapping. No cache-block flush publishes the PTE edits. */
#include <stdint.h>

#include "trap.h"
#include "uart.h"

#define ROOT 0x81000000ul
#define L1A 0x81001000ul
#define L0A 0x81002000ul
#define L1B 0x81003000ul
#define L0B 0x81004000ul
#define DATA_A 0x81100000ul
#define DATA_B 0x81101000ul
#define CODE_A 0x81102000ul
#define CODE_B 0x81103000ul
#define VA_DATA 0x40001000ul
#define VA_CODE 0x40002000ul
#define U_ALIAS 0x100000000ul
#define V 0x01ul
#define R 0x02ul
#define W 0x04ul
#define X 0x08ul
#define U 0x10ul
#define A 0x40ul
#define D 0x80ul
#define PPN(pa) (((pa) >> 12) << 10)
#define TABLE(pa) ((volatile unsigned long *) (pa))
#define SIGNATURE_A 0x1234567887654321ul
#define SIGNATURE_B 0xfedcba9876543210ul

static volatile unsigned long g_cause, g_tval, g_epc, g_value;
static volatile unsigned long g_scause, g_stval, g_sepc;
static volatile unsigned long g_order[4];

__attribute__((naked, aligned(4))) static void m_handler(void)
{
    __asm__ volatile("csrr t0, mcause\nla t1, g_cause\nsd t0, 0(t1)\n"
                     "csrr t0, mtval\nla t1, g_tval\nsd t0, 0(t1)\n"
                     "csrr t0, mepc\nla t1, g_epc\nsd t0, 0(t1)\n"
                     "la t1, g_value\nsd a0, 0(t1)\n"
                     "csrr t0, mscratch\ncsrw mepc, t0\n"
                     "li t0, 0x1800\ncsrs mstatus, t0\nmret\n");
}

__attribute__((naked, aligned(4))) static void s_handler(void)
{
    __asm__ volatile("csrr t0, scause\nla t1, g_scause\nsd t0, 0(t1)\n"
                     "csrr t0, stval\nla t1, g_stval\nsd t0, 0(t1)\n"
                     "csrr t0, sepc\nla t1, g_sepc\nsd t0, 0(t1)\n"
                     "ecall\nj .\n");
}

#define BODY(name, insn)                                                                           \
    extern char name[];                                                                            \
    __asm__(".text\n.balign 4\n.global " #name "\n" #name ":\n.option push\n.option norvc\n" insn  \
            "\necall\nj .\n.option pop\n");
BODY(b_load, "ld a0, 0(a0)")
BODY(b_store, "sd a1, 0(a0)")
BODY(b_jump, "jr a0")

/* a1/a2 and a3/a4 describe the PTE stores. Only the ratified Svinval
 * sequence orders them before the subsequent implicit reads. Code pages
 * contain addi a6,zero,tag; jalr zero,0(t6), initialized before fence.i. */
BODY(b_order,
     "ld t2, 0(a0)\njalr t6, 0(a5)\n"
     "la t1, g_order\nsd t2, 0(t1)\nsd a6, 8(t1)\n"
     "sd a2, 0(a1)\nsd a4, 0(a3)\n"
     ".word 0x18000073\n" /* sfence.w.inval */
     ".word 0x16050073\n" /* sinval.vma a0,zero */
     ".word 0x16078073\n" /* sinval.vma a5,zero */
     ".word 0x18100073\n" /* sfence.inval.ir */
     "ld t2, 0(a0)\njalr t6, 0(a5)\n"
     "la t1, g_order\nsd t2, 16(t1)\nsd a6, 24(t1)")

static int equal(const char *name, unsigned long got, unsigned long want)
{
    if (got == want)
        return 1;
    uart_printf("[FAIL] %s got=%lx want=%lx\r\n", name, got, want);
    return 0;
}

static void sfence(void)
{
    __asm__ volatile("sfence.vma" ::: "memory");
}

static void run(unsigned long mode,
                const void *body,
                unsigned long arg,
                unsigned long pte1,
                unsigned long value1,
                unsigned long pte2,
                unsigned long value2)
{
    register unsigned long a0 __asm__("a0") = arg;
    register unsigned long a1 __asm__("a1") = pte1;
    register unsigned long a2 __asm__("a2") = value1;
    register unsigned long a3 __asm__("a3") = pte2;
    register unsigned long a4 __asm__("a4") = value2;
    register unsigned long a5 __asm__("a5") = VA_CODE;
    unsigned long pc = (unsigned long) body + (mode == 0 ? U_ALIAS : 0);
    g_cause = g_tval = g_epc = g_value = ~0ul;
    g_scause = g_stval = g_sepc = ~0ul;
    __asm__ volatile("la t0, 1f\ncsrw mscratch, t0\n"
                     "li t0, 0x1800\ncsrc mstatus, t0\n"
                     "slli t0, %6, 11\ncsrs mstatus, t0\ncsrw mepc, %7\nmret\n1:\n"
                     : "+r"(a0), "+r"(a1), "+r"(a2), "+r"(a3), "+r"(a4), "+r"(a5)
                     : "r"(mode), "r"(pc)
                     : "t0", "t1", "t2", "t6", "a6", "memory");
}

static void tables(void)
{
    for (unsigned page = 0; page < 5; page++)
        for (unsigned i = 0; i < 512; i++)
            TABLE(ROOT + page * 4096ul)[i] = 0;
    /* S handlers use identity mappings; U bodies execute through disjoint
     * user aliases. Neither shares the test leaf or needs SUM. */
    TABLE(ROOT)[0] = V | R | W | X | A | D;
    TABLE(ROOT)[2] = PPN(0x80000000ul) | V | R | W | X | A | D;
    TABLE(ROOT)[4] = V | R | W | X | U | A | D;
    TABLE(ROOT)[6] = PPN(0x80000000ul) | V | R | W | X | U | A | D;
    TABLE(ROOT)[1] = PPN(L1A) | V;
    TABLE(L1A)[0] = PPN(L0A) | V;
    TABLE(L1B)[0] = PPN(L0B) | V;
    TABLE(DATA_A)[7] = SIGNATURE_A;
    TABLE(DATA_B)[7] = SIGNATURE_B;
    for (unsigned i = 0; i < 2; i++) {
        volatile uint32_t *code = (volatile uint32_t *) (CODE_A + 4096ul * i);
        code[0] = ((0x31u + i) << 20) | (16u << 7) | 0x13u; /* addi a6,zero,tag */
        code[1] = 0x000f8067;                               /* jalr zero,0(t6) */
        code[32] = 0x05500513;                              /* addi a0,zero,0x55 */
        code[33] = 0x00000073;                              /* ecall */
        code[34] = 0x0000006f;                              /* j . */
    }
    __asm__ volatile("fence.i" ::: "memory");
    csr_write(satp, (8ul << 60) | (17ul << 44) | (ROOT >> 12));
    sfence();
}

static int access_case(unsigned long mode,
                       unsigned op,
                       unsigned long flags,
                       unsigned long cause,
                       unsigned long address)
{
    const void *body = op == 0 ? b_load : op == 1 ? b_store : b_jump;
    unsigned long pc = (unsigned long) body + (mode == 0 ? U_ALIAS : 0);
    unsigned long pte = PPN(op == 2 ? CODE_A : DATA_A) | flags | (mode == 0 ? U : 0);
    TABLE(L0A)[1] = pte;
    TABLE(DATA_A)[7] = SIGNATURE_A;
    sfence();
    run(mode, body, address, 0x777, 0, 0, 0);
    int ok = equal("M continuation cause", g_cause, 9);
    ok &= equal("M continuation tval", g_tval, 0);
    if (cause || mode == 0) {
        ok &= equal("supervisor cause", g_scause, cause ? cause : 8);
        ok &= equal("supervisor stval", g_stval, cause ? address : 0);
        ok &= equal("supervisor sepc",
                    g_sepc,
                    cause ? (op == 2 ? address : pc) : (op == 2 ? address + 4 : pc + 4));
    } else {
        ok &= equal("no supervisor trap", g_scause, ~0ul);
        ok &= equal("S ecall epc", g_epc, op == 2 ? address + 4 : pc + 4);
    }
    if (!cause && op != 1)
        ok &= equal("successful access", g_value, op == 2 ? 0x55 : SIGNATURE_A);
    ok &= equal("store effect", TABLE(DATA_A)[7], !cause && op == 1 ? 0x777 : SIGNATURE_A);
    ok &= equal("leaf PTE unchanged", TABLE(L0A)[1], pte);
    ok &= equal("root PTE unchanged", TABLE(ROOT)[1], PPN(L1A) | V);
    ok &= equal("nonleaf PTE unchanged", TABLE(L1A)[0], PPN(L0A) | V);
    if (!ok)
        uart_printf("case mode=%lu op=%u flags=%lx address=%lx\r\n", mode, op, flags, address);
    return ok;
}

static int ad_test(void)
{
    int ok = 1;
    for (unsigned mode = 0; mode < 2; mode++) {
        for (unsigned bits = 0; bits < 4; bits++) {
            unsigned long ad = (bits & 1 ? A : 0) | (bits & 2 ? D : 0);
            for (unsigned op = 0; op < 3; op++) {
                unsigned long cause = !(ad & A) || (op == 1 && !(ad & D)) ? (op == 0   ? 13
                                                                             : op == 1 ? 15
                                                                                       : 12)
                                                                          : 0;
                ok &= access_case(
                    mode, op, V | R | W | X | ad, cause, VA_DATA + (op == 2 ? 0x80 : 0x38));
            }
        }
        /* Permission and noncanonical faults distinguish a VA from its PA. */
        ok &= access_case(mode, 0, V | X | A | D, 13, VA_DATA + 0x38);
        ok &= access_case(mode, 1, V | R | A | D, 15, VA_DATA + 0x38);
        ok &= access_case(mode, 2, V | R | A | D, 12, VA_DATA + 0x80);
        for (unsigned op = 0; op < 3; op++)
            ok &= access_case(mode,
                              op,
                              V | R | W | X | A | D,
                              op == 0   ? 13
                              : op == 1 ? 15
                                        : 12,
                              0x4000000000ul + VA_DATA + (op == 2 ? 0x80 : 0x38));
    }
    uart_puts(ok ? "[PASS] Svade 24 A/D cases; Sstvala 12 permission/canonical cases\r\n" : "");
    return ok;
}

static int ordering_test(void)
{
    int ok = 1;
    for (unsigned level = 0; level < 3; level++) {
        for (unsigned repeat = 0; repeat < 4; repeat++) {
            TABLE(DATA_A)[7] = SIGNATURE_A;
            TABLE(L0A)[1] = PPN(DATA_A) | V | R | W | A | D;
            TABLE(L0A)[2] = PPN(CODE_A) | V | R | X | A;
            TABLE(L0B)[1] = PPN(DATA_B) | V | R | W | A | D;
            TABLE(L0B)[2] = PPN(CODE_B) | V | R | X | A;
            TABLE(ROOT)[1] = PPN(L1A) | V;
            TABLE(L1A)[0] = PPN(L0A) | V;
            sfence();
            unsigned long where = level == 2 ? ROOT + 8 : level == 1 ? L1A : L0A + 8;
            unsigned long next = level == 2   ? PPN(L1B) | V
                                 : level == 1 ? PPN(L0B) | V
                                              : TABLE(L0B)[1];
            unsigned long where_code = level == 0 ? L0A + 16 : where;
            unsigned long next_code = level == 0 ? TABLE(L0B)[2] : next;
            for (unsigned i = 0; i < 4; i++)
                g_order[i] = ~0ul;
            run(1, b_order, VA_DATA + 0x38, where, next, where_code, next_code);
            ok &= equal("ordering trap", g_cause, 9);
            ok &= equal("ordering no delegated fault", g_scause, ~0ul);
            ok &= equal("old data translation", g_order[0], SIGNATURE_A);
            ok &= equal("old instruction translation", g_order[1], 0x31);
            ok &= equal("new data translation", g_order[2], SIGNATURE_B);
            ok &= equal("new instruction translation", g_order[3], 0x32);
            ok &= equal("published PTE", *(volatile unsigned long *) where, next);
            if (!ok)
                uart_printf("ordering level=%u repeat=%u\r\n", level, repeat);
        }
    }
    uart_puts(ok ? "[PASS] Ssccptr/Svinval 12 cached PTE remaps, levels 0/1/2, DTLB/ITLB\r\n" : "");
    return ok;
}

int main(void)
{
    uart_puts("\r\nRVA23 translation properties (T4/T6/T7)\r\n");
    set_trap_handler(m_handler);
    csr_write(stvec, (unsigned long) s_handler);
    csr_write(mie, 0);
    csr_write(medeleg, (1ul << 8) | (1ul << 12) | (1ul << 13) | (1ul << 15));
    csr_clear(mstatus, (1ul << 19) | (1ul << 20)); /* MXR=0, TVM=0. */
    tables();
    int ok = ad_test();
    ok &= ordering_test();
    csr_write(satp, 0);
    sfence();
    uart_puts(ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
}
