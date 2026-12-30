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

/* Jumps to addresses that are not valid for Sv39 (riscv-cheri 19.3.1, 19.3.2). */
#include <stdint.h>

#include "csr.h"
#include "trap.h"
#include "uart.h"

struct job {
    uint64_t pcc_base, pcc_len, entry, pcc_int, tgt_base, tgt_len, tgt_addr, tgt_plain, satp, mpp;
};
struct res {
    uint64_t cause, tval, epc, epc_tag, link, link_tag, link_type;
};
volatile struct res result;
uint64_t save_area[8];
extern void go(const struct job *j);
extern void inva_trap(void);

#define T (1ul << 38) /* the first invalid address */
#define ALL (1ul << 39)
#define LOW 0x81180000ul
#define TOPPA 0x81400000ul /* backs the end of the lower half: T - x is TOPPA - x */
#define PT_ROOT 0x81000000ul
#define PT_L1 0x81001000ul
#define SV39 ((8ul << 60) | (PT_ROOT >> 12))
#define LEAF(pa) ((((unsigned long) (pa)) >> 12 << 10) | 0xcf)
#define MPP_S 0x800ul
#define MPP_M 0x1800ul
#define JALR_RA_S2 0x000900e7u
#define JAL_RA_20 0x020000efu
#define BEQ_30 0x02000863u
#define CSRW_SEPC_S2 0x14191073u
#define SRET 0x10200073u
#define NOP 0x00000013u
#define EBREAK 0x00100073u
#define C_NOP 0x0001u
#define C_J_10 0xa801u

enum { NOLINK, CAPLINK, INTLINK };
static int bad;

static void put16(unsigned long pa, unsigned v)
{
    *(volatile uint16_t *) pa = (uint16_t) v;
}
static void put32(unsigned long pa, unsigned v)
{
    put16(pa, v & 0xffff);
    put16(pa + 2, v >> 16);
}
static void code(unsigned long pa, unsigned a, unsigned b)
{
    put32(pa, a);
    put32(pa + 4, b);
    put32(pa + 8, EBREAK);
    put32(pa + 12, EBREAK);
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
}

/* Run each case five times and change a nonzero register target on the fourth pass. */
static void run(const char *name,
                struct job j,
                uint64_t cause,
                uint64_t tval,
                uint64_t epc,
                uint64_t tag,
                int link)
{
    int ok = 1;
    for (int pass = 0; pass < 5; pass++) {
        uint64_t d = (pass == 3 && j.tgt_addr) ? 0x1000 : 0;
        struct job k = j;
        k.tgt_addr += d;
        uint64_t want_link = link == NOLINK ? 0 : j.entry + 4;
        csr_set(mstatus, 0x100); /* SPP = S, for the SRET cases */
        go(&k);
        if (result.cause != cause || result.tval != (tval ? tval + d : 0) ||
            result.epc != epc + d || result.epc_tag != tag || result.link != want_link ||
            result.link_tag != (link == CAPLINK) || result.link_type != (link == CAPLINK)) {
            ok = 0;
            uart_printf(
                "  pass %d: cause=%lx tval=%lx epc=%lx tag=%lx link=%lx ltag=%lx ltype=%lx\r\n",
                pass,
                result.cause,
                result.tval,
                result.epc,
                result.epc_tag,
                result.link,
                result.link_tag,
                result.link_type);
        }
    }
    uart_printf("%s %s\r\n", ok ? "[PASS]" : "[FAIL]", name);
    bad += !ok;
}

/* PCC length, entry, PCC integer mode, target length, target address, target integer. */
#define JOB(pl, en, pi, tl, ta, tp)                                                                \
    (struct job)                                                                                   \
    {                                                                                              \
        0, pl, en, pi, 0, tl, ta, tp, SV39, MPP_S                                                  \
    }
#define INF 0
#define BAD (T + 0x1000)

int main(void)
{
    volatile uint64_t *root = (volatile uint64_t *) PT_ROOT;
    volatile uint64_t *l1 = (volatile uint64_t *) PT_L1;
    struct job j;

    for (int i = 0; i < 512; i++)
        root[i] = l1[i] = 0;
    root[0] = LEAF(0);
    root[1] = LEAF(0x40000000);
    root[2] = LEAF(0x80000000);
    root[255] = (PT_L1 >> 12 << 10) | 1;
    l1[511] = LEAF(TOPPA - 0x200000);
    __asm__ volatile("fence rw, rw" ::: "memory");
    set_trap_handler(&inva_trap);
    csr_set(0x30a, 1ul << 9); /* menvcfg.Y */

    code(LOW, JALR_RA_S2, EBREAK);
    run("jalr, new finite PCC", JOB(INF, LOW, 0, ALL, BAD, 0), 32, 0, BAD, 0, CAPLINK);
    run("jalr, same infinite PCC", JOB(INF, LOW, 0, INF, BAD, 0), 12, BAD, BAD, 1, CAPLINK);
    run("jalr, same finite PCC", JOB(ALL, LOW, 0, ALL, BAD, 0), 32, 0, BAD, 0, CAPLINK);
    run("jalr, new infinite PCC", JOB(ALL, LOW, 0, INF, BAD, 0), 12, BAD, BAD, 1, CAPLINK);
    run("integer jalr, finite", JOB(ALL, LOW, 1, ALL, BAD, 1), 32, 0, BAD, 0, INTLINK);
    run("integer jalr, infinite", JOB(INF, LOW, 1, ALL, BAD, 1), 12, BAD, BAD, 1, INTLINK);
    csr_clear(0x30a, 1ul << 9);
    run("Y disabled, finite", JOB(ALL, LOW, 0, ALL, BAD, 1), 32, 0, BAD, 0, INTLINK);
    run("Y disabled, infinite", JOB(INF, LOW, 0, ALL, BAD, 1), 12, BAD, BAD, 1, INTLINK);
    csr_set(0x30a, 1ul << 9);
    j = JOB(INF, LOW, 0, ALL, BAD, 0);
    j.satp = 0;
    run("S bare, new finite PCC", j, 1, BAD, BAD, 1, CAPLINK);
    j.satp = SV39;
    j.mpp = MPP_M;
    run("M, new finite PCC", j, 1, BAD, BAD, 1, CAPLINK);

    code(LOW, CSRW_SEPC_S2, SRET);
    run("sret, finite", JOB(INF, LOW, 0, ALL, BAD, 0), 32, 0, BAD, 0, NOLINK);
    run("sret, infinite", JOB(INF, LOW, 0, INF, BAD, 0), 12, BAD, BAD, 1, NOLINK);
    run("mret, finite", JOB(ALL, BAD, 0, INF, 0, 0), 32, 0, BAD, 0, NOLINK);
    run("mret, infinite", JOB(INF, BAD, 0, INF, 0, 0), 12, BAD, BAD, 1, NOLINK);

    code(TOPPA - 0x10, JAL_RA_20, EBREAK);
    run("jal, finite", JOB(ALL, T - 0x10, 0, INF, 0, 0), 32, 0, T + 0x10, 0, CAPLINK);
    run("jal, infinite", JOB(INF, T - 0x10, 0, INF, 0, 0), 12, T + 0x10, T + 0x10, 1, CAPLINK);
    code(TOPPA - 0x20, BEQ_30, EBREAK);
    run("branch, finite", JOB(ALL, T - 0x20, 0, INF, 0, 0), 32, 0, T + 0x10, 0, NOLINK);
    run("branch, infinite", JOB(INF, T - 0x20, 0, INF, 0, 0), 12, T + 0x10, T + 0x10, 1, NOLINK);

    code(TOPPA - 0x10, NOP, NOP);
    put32(TOPPA - 8, C_J_10 | (C_NOP << 16));
    put32(TOPPA - 4, NOP);
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
    run("c.j, finite", JOB(ALL, T - 8, 0, INF, 0, 0), 32, 0, T + 8, 0, NOLINK);
    run("c.j, infinite", JOB(INF, T - 8, 0, INF, 0, 0), 12, T + 8, T + 8, 1, NOLINK);
    run("fall through, finite", JOB(ALL, T - 4, 0, INF, 0, 0), 32, 0, T, 0, NOLINK);
    run("fall through, infinite", JOB(INF, T - 4, 0, INF, 0, 0), 12, T, T, 1, NOLINK);
    put16(TOPPA - 2, C_NOP);
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
    run("last parcel c.nop, finite", JOB(ALL, T - 2, 0, INF, 0, 0), 32, 0, T, 0, NOLINK);
    run("last parcel c.nop, infinite", JOB(INF, T - 2, 0, INF, 0, 0), 12, T, T, 1, NOLINK);
    put16(TOPPA - 2, NOP & 0xffff);
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
    run("straddle, finite", JOB(ALL, T - 2, 0, INF, 0, 0), 32, 0, T - 2, 1, NOLINK);
    run("straddle, infinite", JOB(INF, T - 2, 0, INF, 0, 0), 12, T, T - 2, 1, NOLINK);

    /* The end of PCC's bounds: a compressed last parcel, then half an instruction. */
    put32(LOW, C_NOP | (C_NOP << 16));
    put32(LOW + 4, C_NOP | (C_NOP << 16));
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
    j = JOB(6, LOW, 0, INF, 0, 0);
    j.pcc_base = LOW;
    run("bounds end after c.nop", j, 32, 0, LOW + 6, 1, NOLINK);
    put32(LOW + 4, NOP);
    __asm__ volatile("fence rw, rw\n fence.i" ::: "memory");
    run("bounds end inside an instruction", j, 32, 0, LOW + 4, 1, NOLINK);

    uart_printf("cases failed: %d\r\n", bad);
    uart_puts(bad ? "<<FAIL>>\r\n" : "<<PASS>>\r\n");
    for (;;)
        ;
}
