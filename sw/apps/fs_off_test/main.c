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
 * F/D, Zcd, Zfh and Zfa gates and enabled reserved neighbors.
 *
 * With FS Off every scalar FP instruction raises illegal-instruction (mcause 2,
 * mtval the instruction's bits) before it touches memory: an FP load reads
 * no device register, and no address fault takes the place of the
 * illegal-instruction cause. A write to mstatus.FS applies to the next
 * instruction. Switching FS from Dirty to Off to Initial via the two
 * status registers preserves both ft0 and fcsr.
 *
 * The mtvec handler records mcause, mepc and mtval for the first trap and
 * returns to the continuation in mscratch. An ecall follows each trigger,
 * so a trigger that does not trap records cause 11. Each asm block restores
 * FS to Dirty before returning to compiled code.
 */

#include <stdint.h>

#include "csr.h"
#include "mmio.h"
#include "trap.h"
#include "uart.h"

#define UART_RX_DATA_PA 0x40000004ul
#define FIFO0_PA 0x40000008ul
#define UNMAPPED_PA 0x00100000ul /* the hole above the 256 KiB BRAM */
#define RX_BYTE 0x5A             /* what the cocotb bench sends */
#define RX_WAIT_CYCLES 200000    /* Maximum wait for the UART byte. */

static int g_ok = 1;
static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
volatile unsigned long g_extension_pc, g_trapped_t0;
static volatile uint64_t g_data[2] __attribute__((aligned(16)));

/* Trigger instructions, labeled inside the asm blocks below. */
extern char trig_a[], trig_b[], trig_c[], trig_d[], trig_e[], trig_g[], trig_h[], trig_j[];

/* M-mode bounce handler: record mcause/mepc/mtval once per case, return to
 * the mscratch continuation in M-mode. It uses no FP state. */
__attribute__((naked, aligned(4))) static void fs_trap_handler(void)
{
    __asm__ volatile("la t1, g_trapped_t0\n sd t0, 0(t1)\n"
                     "csrr t0, mcause\n"
                     "la   t1, g_cause\n"
                     "ld   t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n"
                     "sd   t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n"
                     "sd   t0, 0(t1)\n"
                     "2:\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

static void reset_records(void)
{
    g_cause = ~0ul;
    g_epc = ~0ul;
    g_tval = ~0ul;
}

/* Run a trigger with FS Off: clear FS, run it, and set FS back to Dirty at
 * the continuation. The body labels its trigger instruction (trig_*), and the
 * ecall after it is the no-trap fallback. */
#define RUN_FS_OFF_CASE(body_asm, ...)                                                             \
    do {                                                                                           \
        reset_records();                                                                           \
        __asm__ volatile("la   t0, 1f\n"                                                           \
                         "csrw mscratch, t0\n"                                                     \
                         "li   t0, 0x6000\n"                                                       \
                         "csrc mstatus, t0\n" body_asm "\n"                                        \
                         "ecall\n"                                                                 \
                         "1:\n"                                                                    \
                         "li   t0, 0x6000\n"                                                       \
                         "csrs mstatus, t0\n"                                                      \
                         :                                                                         \
                         : __VA_ARGS__                                                             \
                         : "t0", "t1", "t2", "t3", "t4", "ft0", "memory");                         \
    } while (0)

/* Print only failures while set. */
static int quiet;

static void report(const char *name, int ok)
{
    if (!ok)
        g_ok = 0;
    else if (quiet)
        return;
    uart_printf("%s %s cause=%lx epc=%lx tval=%lx\n",
                ok ? "[PASS]" : "[FAIL]",
                name,
                g_cause,
                g_epc,
                g_tval);
}

/* Sstvala: mtval holds the faulting instruction's bits, a compressed
 * instruction's 16 bits zero-extended. */
static unsigned long insn_bits_at(unsigned long pc)
{
    unsigned long lo = *(volatile unsigned short *) pc;
    if ((lo & 3u) != 3u)
        return lo;
    return lo | ((unsigned long) *(volatile unsigned short *) (pc + 2) << 16);
}

/* The trigger raised illegal-instruction at its own PC with mtval its bits. */
static int illegal_at(const char *trigger)
{
    return g_cause == 2u && g_epc == (unsigned long) trigger &&
           g_tval == insn_bits_at((unsigned long) trigger);
}

/* Every extension instruction traps with FS Off, including integer results. */
#define EXTENSION_OFF(name, insn)                                                                  \
    do {                                                                                           \
        RUN_FS_OFF_CASE("la t0, 2f\n la t1, g_extension_pc\n sd t0, 0(t1)\n 2:\n" insn,            \
                        "r"((unsigned long) &g_data[0]));                                          \
        report(name, illegal_at((const char *) g_extension_pc));                                   \
    } while (0)

/* Observe FS before any result readback can change it. */
#define EXTENSION_STATE(name, insn, a, b, dirty)                                                   \
    do {                                                                                           \
        unsigned long state;                                                                       \
        __asm__ volatile("fmv.d.x ft1, %1\n fmv.d.x ft2, %2\n fsflags zero\n"                      \
                         "li t0, 0x6000\n csrc mstatus, t0\n"                                      \
                         "li t0, 0x4000\n csrs mstatus, t0\n" insn "\n"                            \
                         "csrr %0, mstatus\n"                                                      \
                         : "=&r"(state)                                                            \
                         : "r"(a), "r"(b), "r"((unsigned long) &g_data[0])                         \
                         : "t0", "t4", "ft0", "ft1", "ft2", "memory");                             \
        report(name, ((state >> 13) & 3u) == ((dirty) ? 3u : 2u));                                 \
    } while (0)

/* A half instruction traps with FS Off. It leaves FS Dirty when it writes an FP
 * register, and an integer result does so only by raising a flag. */
#define ONE_H 0xFFFFFFFFFFFF3C00ul
#define SNAN_H 0xFFFFFFFFFFFF7C01ul
#define HALF_TO_FP(insn)                                                                           \
    do {                                                                                           \
        EXTENSION_OFF("FS Off " insn, insn);                                                       \
        EXTENSION_STATE("FS state " insn, insn, ONE_H, ONE_H, 1);                                  \
    } while (0)
#define HALF_TO_INT(insn)                                                                          \
    do {                                                                                           \
        EXTENSION_OFF("FS Off " insn, insn);                                                       \
        EXTENSION_STATE("FS clean " insn, insn, ONE_H, ONE_H, 0);                                  \
        EXTENSION_STATE("FS state " insn, insn, SNAN_H, ONE_H, 1);                                 \
    } while (0)

/* An Off unit would trap on every word. Keep FS enabled and compare
 * the actual destination and sticky flags at a known continuation. */
#define ENABLED_WORD(label, raw, expected, cause)                                                  \
    do {                                                                                           \
        unsigned long fp, flags;                                                                   \
        reset_records();                                                                           \
        __asm__ volatile(                                                                          \
            "la t0, 1f\n csrw mscratch,t0\n"                                                       \
            "la t0, 2f\n la t1,g_extension_pc\n sd t0,0(t1)\n"                                     \
            "li t0,0x6000\n csrs mstatus,t0\n"                                                     \
            "li t0,0x3ff0000000000000\n fmv.d.x ft1,t0\n"                                          \
            "li t0,0x1234\n fmv.d.x ft0,t0\n csrwi fflags,8\n"                                     \
            "2: .word " #raw "\n ecall\n"                                                          \
            "1: fmv.x.d %0,ft0\n frflags %1\n"                                                     \
            : "=&r"(fp), "=&r"(flags)::"t0", "t1", "t2", "t3", "ft0", "ft1", "memory");            \
        report(label,                                                                              \
               g_cause == (cause) && g_trapped_t0 == (expected) && fp == 0x1234 && flags == 8 &&   \
                   ((cause) == 11 ? g_epc == g_extension_pc + 4                                    \
                                  : illegal_at((const char *) g_extension_pc)));                   \
    } while (0)

/* Changing FS gates access to floating-point state without clearing it.
 * Use a NaN payload to check every bit of the register without rounding. */
static void check_fs_retention(void)
{
    const unsigned long bits = 0x7FF8ABCDEF012345ul;
    const unsigned long control = 0x95; /* RMM and flags NV, OF and NX */
    unsigned long off, initial, value, flags;
    reset_records();
    __asm__ volatile("la t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     "csrrw t5, fcsr, %5\n"
                     "fmv.d.x ft0, %4\n"
                     "csrc sstatus, t0\n"
                     "csrr %0, mstatus\n"
                     "li t0, 0x2000\n"
                     "csrs mstatus, t0\n"
                     "csrr %1, sstatus\n"
                     "csrr %3, fcsr\n"
                     "fmv.x.d %2, ft0\n"
                     "ecall\n"
                     "1: li t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     "csrw fcsr, t5\n"
                     : "=r"(off), "=r"(initial), "=r"(value), "=r"(flags)
                     : "r"(bits), "r"(control)
                     : "t0", "t1", "t2", "t3", "t4", "t5", "ft0", "memory");
    report("FS Off to Initial preserves ft0 and fcsr",
           g_cause == 11u && (off & MSTATUS_FS) == MSTATUS_FS_OFF &&
               (initial & MSTATUS_FS) == MSTATUS_FS_INITIAL && value == bits && flags == control);
}

static void check_half_forwarding(void)
{
    static const uint64_t values[] = {0x0000, 0x3c00, 0x7c01, 0x8000, 0xfe55};
    int ok = 1;
    for (unsigned int i = 0; i < sizeof(values) / sizeof(values[0]); i++) {
        for (unsigned int offset = 0; offset < sizeof(g_data); offset += 2) {
            volatile uint8_t *p = (volatile uint8_t *) g_data + offset;
            uint64_t fp, ui, back;
            int64_t si;
            uint64_t value = 0x123456789abc0000ull | values[i];
            uint64_t div_a = ~0ull - (uint64_t) (i * sizeof(g_data) + offset) * 2ull;
            uint64_t div_b = div_a - 1ull;
            /* Distinct MSB-set dividends keep both divides cold (no memo hit)
             * so each holds retirement while the younger loads read the queued
             * half store, including its unboxed NaN payload. */
            __asm__ volatile("fmv.d.x ft1, %4\n divu t4, %6, %8\n"
                             "fsh ft1, 0(%5)\n flh ft0, 0(%5)\n"
                             "lh %1, 0(%5)\n lhu %2, 0(%5)\n fmv.x.d %0, ft0\n"
                             "divu t4, %7, %8\n sh %4, 0(%5)\n"
                             "flh ft0, 0(%5)\n fmv.x.d %3, ft0"
                             : "=&r"(fp), "=&r"(si), "=&r"(ui), "=&r"(back)
                             : "r"(value), "r"(p), "r"(div_a), "r"(div_b), "r"(3ul)
                             : "t4", "ft0", "ft1", "memory");
            uint64_t boxed = 0xffffffffffff0000ull | values[i];
            ok &= fp == boxed && back == boxed && ui == values[i] && si == (int16_t) values[i];
        }
    }
    /* Nonzero positive and negative offsets verify halfword width and I/S
     * immediates end-to-end without disturbing neighbouring halfwords. */
    {
        uint64_t pos_fp = 0, neg_fp = 0;
        g_data[0] = 0xa5a5a5a5a5a5a5a5ull;
        g_data[1] = 0x5a5a5a5a5a5a5a5aull;
        __asm__ volatile("fmv.d.x ft1, %2\n fsh ft1, 6(%3)\n flh ft0, 6(%3)\n fmv.x.d %0, ft0\n"
                         "fmv.d.x ft1, %4\n fsh ft1, -2(%5)\n flh ft0, -2(%5)\n fmv.x.d %1, ft0"
                         : "=&r"(pos_fp), "=&r"(neg_fp)
                         : "r"(0xdeadbeef00003c00ull),
                           "r"((unsigned long) &g_data[0]),
                           "r"(0xcafebabe0000fe55ull),
                           "r"((unsigned long) &g_data[1] + 4ul)
                         : "ft0", "ft1", "memory");
        ok &= pos_fp == 0xffffffffffff3c00ull && neg_fp == 0xfffffffffffffe55ull &&
              g_data[0] == 0x3c00a5a5a5a5a5a5ull && g_data[1] == 0x5a5a5a5afe555a5aull;
    }
    report("half store forwarding to FP and integer loads", ok);
}

int main(void)
{
    uart_printf("\n=== FS=Off FP instruction test ===\n");
    set_trap_handler(&fs_trap_handler);

    /* A: an unmapped address must not turn the trap into an access fault. */
    RUN_FS_OFF_CASE(".globl trig_a\ntrig_a:\nfld ft0, 0(%0)", "r"(UNMAPPED_PA));
    report("A unmapped FLD", illegal_at(trig_a));

    /* B: a misaligned FSD must not turn the trap into a misaligned fault. */
    g_data[0] = 0x0123456789ABCDEFull;
    g_data[1] = 0xFEDCBA9876543210ull;
    RUN_FS_OFF_CASE(".globl trig_b\ntrig_b:\nfsd ft0, 1(%0)", "r"((unsigned long) &g_data[0]));
    report("B misaligned FSD",
           illegal_at(trig_b) && g_data[0] == 0x0123456789ABCDEFull &&
               g_data[1] == 0xFEDCBA9876543210ull);

    /* C: an FP compute instruction. */
    RUN_FS_OFF_CASE(".globl trig_c\ntrig_c:\nfadd.s ft0, ft0, ft0", "r"(0));
    report("C FADD.S", illegal_at(trig_c));

    /* D: FLW behind an integer instruction, where it can pair as slot 2. */
    RUN_FS_OFF_CASE("addi t1, zero, 7\n.globl trig_d\ntrig_d:\nflw ft0, 0(%0)",
                    "r"((unsigned long) &g_data[0]));
    report("D FLW in a pair", illegal_at(trig_d));

    /* E: a trapping FLW must not pop the FIFO. */
    FIFO0 = 0x11111111u;
    FIFO0 = 0x22222222u;
    RUN_FS_OFF_CASE(".globl trig_e\ntrig_e:\nflw ft0, 0(%0)", "r"(FIFO0_PA));
    uint32_t first = FIFO0;
    uint32_t second = FIFO0;
    uart_printf("FIFO0 after the FLW: %x %x\n", first, second);
    report("E FIFO0 FLW", illegal_at(trig_e) && first == 0x11111111u && second == 0x22222222u);

    /* F: setting FS takes effect for the very next instruction. */
    uint64_t loaded;
    g_data[0] = 0x4045000000000000ull; /* 42.0 */
    reset_records();
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x6000\n"
                     "csrc mstatus, t0\n"
                     "csrs mstatus, t0\n"
                     "fld  ft0, 0(%1)\n"
                     "ecall\n"
                     "1:\n"
                     "li   t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     "fmv.x.d %0, ft0\n"
                     : "=r"(loaded)
                     : "r"((unsigned long) &g_data[0])
                     : "t0", "t1", "t2", "t3", "t4", "ft0", "memory");
    report("F csrs FS then FLD", g_cause == 11u && loaded == 0x4045000000000000ull);

    /* G: clearing FS takes effect for the very next instruction. */
    reset_records();
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     "csrc mstatus, t0\n"
                     ".globl trig_g\n"
                     "trig_g:\n"
                     "flw  ft0, 0(%0)\n"
                     "ecall\n"
                     "1:\n"
                     "li   t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     :
                     : "r"((unsigned long) &g_data[0])
                     : "t0", "t1", "t2", "t3", "t4", "ft0", "memory");
    report("G csrc FS then FLW", illegal_at(trig_g));

    /* H: a trapping FLW must not consume a waiting UART RX byte. A bounded
     * wait makes a missing byte fail the case. */
    uint64_t wait_start = rdcycle64();
    while (!uart_rx_available() && rdcycle64() - wait_start < RX_WAIT_CYCLES) {
    }
    if (!uart_rx_available()) {
        uart_printf("[FAIL] H no UART RX byte arrived (the cocotb bench sends one)\n");
        g_ok = 0;
    } else {
        RUN_FS_OFF_CASE(".globl trig_h\ntrig_h:\nflw ft0, 0(%0)", "r"(UART_RX_DATA_PA));
        int still_there = uart_rx_available();
        int byte = still_there ? (int) (uint8_t) UART_RX_DATA : -1;
        uart_printf("UART RX after the FLW: available=%d byte=%x\n", still_there, byte);
        report("H UART RX FLW", illegal_at(trig_h) && byte == RX_BYTE);
    }

    /* I and J: FS written through sstatus takes effect for the very next
     * instruction too. I loads a value F did not, so a stale ft0 cannot pass. */
    g_data[0] = 0x4059000000000000ull; /* 100.0 */
    reset_records();
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x6000\n"
                     "csrc sstatus, t0\n"
                     "csrs sstatus, t0\n"
                     "fld  ft0, 0(%1)\n"
                     "ecall\n"
                     "1:\n"
                     "li   t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     "fmv.x.d %0, ft0\n"
                     : "=r"(loaded)
                     : "r"((unsigned long) &g_data[0])
                     : "t0", "t1", "t2", "t3", "t4", "ft0", "memory");
    report("I csrs sstatus FS then FLD", g_cause == 11u && loaded == 0x4059000000000000ull);

    reset_records();
    __asm__ volatile("la   t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x6000\n"
                     "csrs sstatus, t0\n"
                     "csrc sstatus, t0\n"
                     ".globl trig_j\n"
                     "trig_j:\n"
                     "flw  ft0, 0(%0)\n"
                     "ecall\n"
                     "1:\n"
                     "li   t0, 0x6000\n"
                     "csrs mstatus, t0\n"
                     :
                     : "r"((unsigned long) &g_data[0])
                     : "t0", "t1", "t2", "t3", "t4", "ft0", "memory");
    report("J csrc sstatus FS then FLW", illegal_at(trig_j));

    /* Zfh and Zfa use the same FS legality and retirement rules. */
    EXTENSION_OFF("FS Off FLH", "flh ft0, 0(%0)");
    EXTENSION_OFF("FS Off FSH", "fsh ft0, 1(%0)");
    EXTENSION_OFF("FS Off FMV.X.H", "fmv.x.h t4, ft1");
    EXTENSION_OFF("FS Off FMV.H.X", "fmv.h.x ft0, zero");
    EXTENSION_OFF("FS Off FCVT.S.H", "fcvt.s.h ft0, ft1");
    EXTENSION_OFF("FS Off FCVT.H.S", "fcvt.h.s ft0, ft1");
    EXTENSION_OFF("FS Off FCVT.D.H", "fcvt.d.h ft0, ft1");
    EXTENSION_OFF("FS Off FCVT.H.D", "fcvt.h.d ft0, ft1");
    EXTENSION_OFF("FS Off FLI.S", "fli.s ft0, 1.0");
    EXTENSION_OFF("FS Off FMINM.S", "fminm.s ft0, ft1, ft2");
    EXTENSION_OFF("FS Off FMAXM.S", "fmaxm.s ft0, ft1, ft2");
    EXTENSION_OFF("FS Off FROUND.S", "fround.s ft0, ft1");
    EXTENSION_OFF("FS Off FROUNDNX.S", "froundnx.s ft0, ft1");
    EXTENSION_OFF("FS Off FLEQ.S", "fleq.s t4, ft1, ft2");
    EXTENSION_OFF("FS Off FLTQ.S", "fltq.s t4, ft1, ft2");
    EXTENSION_OFF("FS Off FLI.D", "fli.d ft0, 1.0");
    EXTENSION_OFF("FS Off FMINM.D", "fminm.d ft0, ft1, ft2");
    EXTENSION_OFF("FS Off FMAXM.D", "fmaxm.d ft0, ft1, ft2");
    EXTENSION_OFF("FS Off FROUND.D", "fround.d ft0, ft1");
    EXTENSION_OFF("FS Off FROUNDNX.D", "froundnx.d ft0, ft1");
    EXTENSION_OFF("FS Off FLEQ.D", "fleq.d t4, ft1, ft2");
    EXTENSION_OFF("FS Off FLTQ.D", "fltq.d t4, ft1, ft2");
    EXTENSION_OFF("FS Off FCVTMOD.W.D", "fcvtmod.w.d t4, ft1, rtz");

    EXTENSION_STATE("FS state FLH", "flh ft0, 0(%3)", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FSH", "fsh ft1, 0(%3)", 0xFFFFFFFFFFFF3C00ul, 0ul, 0);
    EXTENSION_STATE("FS state FMV.X.H", "fmv.x.h t4, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 0);
    EXTENSION_STATE("FS state FMV.H.X", "fmv.h.x ft0, zero", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FCVT.S.H", "fcvt.s.h ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FCVT.H.S", "fcvt.h.s ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FCVT.D.H", "fcvt.d.h ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FCVT.H.D", "fcvt.h.d ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FLI.S", "fli.s ft0, 1.0", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FMINM.S", "fminm.s ft0, ft1, ft2", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FMAXM.S", "fmaxm.s ft0, ft1, ft2", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FROUND.S", "fround.s ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FROUNDNX.S", "froundnx.s ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FLEQ.S", "fleq.s t4, ft1, ft2", 0xFFFFFFFF7F800001ul, 0ul, 1);
    EXTENSION_STATE("FS state FLTQ.S", "fltq.s t4, ft1, ft2", 0xFFFFFFFF7F800001ul, 0ul, 1);
    EXTENSION_STATE("FS state FLI.D", "fli.d ft0, 1.0", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FMINM.D", "fminm.d ft0, ft1, ft2", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FMAXM.D", "fmaxm.d ft0, ft1, ft2", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FROUND.D", "fround.d ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FROUNDNX.D", "froundnx.d ft0, ft1", 0xFFFFFFFFFFFF3C00ul, 0ul, 1);
    EXTENSION_STATE("FS state FLEQ.D", "fleq.d t4, ft1, ft2", 0x7FF0000000000001ul, 0ul, 1);
    EXTENSION_STATE("FS state FLTQ.D", "fltq.d t4, ft1, ft2", 0x7FF0000000000001ul, 0ul, 1);
    EXTENSION_STATE(
        "FS state FCVTMOD.W.D", "fcvtmod.w.d t4, ft1, rtz", 0x7FF0000000000001ul, 0ul, 1);
    EXTENSION_STATE(
        "FS clean fleq.s", "fleq.s t4, ft1, ft2", 0xFFFFFFFF3F800000ul, 0xFFFFFFFF3F800000ul, 0);
    EXTENSION_STATE(
        "FS clean fltq.s", "fltq.s t4, ft1, ft2", 0xFFFFFFFF3F800000ul, 0xFFFFFFFF3F800000ul, 0);
    EXTENSION_STATE(
        "FS clean fleq.d", "fleq.d t4, ft1, ft2", 0x3FF0000000000000ul, 0x3FF0000000000000ul, 0);
    EXTENSION_STATE(
        "FS clean fltq.d", "fltq.d t4, ft1, ft2", 0x3FF0000000000000ul, 0x3FF0000000000000ul, 0);
    EXTENSION_STATE(
        "FS clean FCVTMOD.W.D", "fcvtmod.w.d t4, ft1, rtz", 0x3FF0000000000000ul, 0ul, 0);

    /* Report the half instructions as one line, plus one for each failure. */
    int before_half = g_ok;
    g_ok = 1;
    quiet = 1;
    HALF_TO_FP("fadd.h ft0, ft1, ft2");
    HALF_TO_FP("fsub.h ft0, ft1, ft2");
    HALF_TO_FP("fmul.h ft0, ft1, ft2");
    HALF_TO_FP("fdiv.h ft0, ft1, ft2");
    HALF_TO_FP("fsqrt.h ft0, ft1");
    HALF_TO_FP("fmadd.h ft0, ft1, ft2, ft1");
    HALF_TO_FP("fmsub.h ft0, ft1, ft2, ft1");
    HALF_TO_FP("fnmsub.h ft0, ft1, ft2, ft1");
    HALF_TO_FP("fnmadd.h ft0, ft1, ft2, ft1");
    HALF_TO_FP("fsgnj.h ft0, ft1, ft2");
    HALF_TO_FP("fsgnjn.h ft0, ft1, ft2");
    HALF_TO_FP("fsgnjx.h ft0, ft1, ft2");
    HALF_TO_FP("fmin.h ft0, ft1, ft2");
    HALF_TO_FP("fmax.h ft0, ft1, ft2");
    HALF_TO_FP("fminm.h ft0, ft1, ft2");
    HALF_TO_FP("fmaxm.h ft0, ft1, ft2");
    HALF_TO_FP("fround.h ft0, ft1");
    HALF_TO_FP("froundnx.h ft0, ft1");
    HALF_TO_FP("fli.h ft0, 1.0");
    HALF_TO_FP("fcvt.h.w ft0, zero");
    HALF_TO_FP("fcvt.h.wu ft0, zero");
    HALF_TO_FP("fcvt.h.l ft0, zero");
    HALF_TO_FP("fcvt.h.lu ft0, zero");
    HALF_TO_INT("feq.h t4, ft1, ft2");
    HALF_TO_INT("flt.h t4, ft1, ft2");
    HALF_TO_INT("fle.h t4, ft1, ft2");
    HALF_TO_INT("fleq.h t4, ft1, ft2");
    HALF_TO_INT("fltq.h t4, ft1, ft2");
    HALF_TO_INT("fcvt.w.h t4, ft1");
    HALF_TO_INT("fcvt.wu.h t4, ft1");
    HALF_TO_INT("fcvt.l.h t4, ft1");
    HALF_TO_INT("fcvt.lu.h t4, ft1");
    EXTENSION_OFF("FS Off fclass.h", "fclass.h t4, ft1");
    EXTENSION_STATE("FS clean fclass.h", "fclass.h t4, ft1", SNAN_H, ONE_H, 0);
    quiet = 0;
    report("half-precision instructions", g_ok);
    g_ok &= before_half;

    EXTENSION_OFF("FS Off C.FLD", ".2byte 0x2000");
    EXTENSION_OFF("FS Off C.FSD", ".2byte 0xa000");
    EXTENSION_OFF("FS Off C.FLDSP", ".2byte 0x2402");
    EXTENSION_OFF("FS Off C.FSDSP", ".2byte 0xa022");
    ENABLED_WORD("FS enabled FSQRT.H reserved rs2", 0x5c108053, 0x1234, 2);
    ENABLED_WORD("FS enabled FCLASS.H reserved rs2", 0xe41092d3, 0x1234, 2);
    ENABLED_WORD("FS enabled FCLASS.H", 0xe40092d3, 0x200, 11);
    ENABLED_WORD("FS enabled FCVTMOD RTZ", 0xc28092d3, 1, 11);
    ENABLED_WORD("FS enabled FCVTMOD rm5", 0xc280d2d3, 0x1234, 2);
    check_half_forwarding();
    check_fs_retention();

    uart_printf(g_ok ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
