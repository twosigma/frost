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
 * Dynamic rounding mode directed test. An FP instruction whose rm field is
 * DYN (111) reads frm, and frm values 5 to 7 are reserved: FROST raises
 * illegal-instruction with mcause 2, mepc at the instruction and mtval the
 * instruction's bits (Sstvala).
 * Each illegal case starts with both clear and nonzero fflags. The destination
 * and flags must remain unchanged. Halfway cases distinguish dynamic RMM
 * from RNE. Static rounding modes
 * and instructions without an rm field ignore frm.
 *
 * A trapping instruction still executes on its FP unit first: frm 5 and 6
 * reach the unit unchanged; frm 7 becomes RNE. Square root and divide test
 * both paths. The int-to-float conversions read x0 (rs1 = 0).
 *
 * Every half-precision instruction with an rm field runs through all eight
 * dynamic and both reserved static modes.
 *
 * The mtvec handler records the first trap's mcause, mepc and mtval and
 * returns to the continuation in mscratch. An ecall follows the instruction
 * under test, so an instruction that does not trap records cause 11.
 */

#include <stdint.h>

#include "trap.h"

static void uart_putc(char c)
{
    while ((UART_TX_STATUS & 1u) == 0) {
    }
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

static volatile unsigned long g_traps;
static unsigned long expected_traps;
static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
/* Written by the asm in RUN_FP; read back after it. */
volatile unsigned long g_insn_pc;
volatile unsigned long g_ecall_pc;
volatile unsigned long g_initial_flags;
volatile unsigned long g_ft0;
volatile unsigned long g_t4;
volatile unsigned long g_fflags;

/* M-mode bounce handler: record mcause/mepc/mtval once per case, return to
 * the mscratch continuation in M-mode. */
__attribute__((naked, aligned(4))) static void fp_trap_handler(void)
{
    __asm__ volatile("la   t1, g_traps\n"
                     "ld   t2, 0(t1)\n"
                     "addi t2, t2, 1\n"
                     "sd   t2, 0(t1)\n"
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

/* Raw bit patterns. Single-precision operands are NaN-boxed. */
#define ONE_S 0xFFFFFFFF3F800000ul
#define ONE_S_UP 0xFFFFFFFF3F800001ul   /* 1.0f + 1 ulp */
#define TINY_S 0xFFFFFFFF30800000ul     /* 2^-30 */
#define HALF_ULP_S 0xFFFFFFFF33800000ul /* 2^-24 */
#define NEG_TWO_HALF_S 0xFFFFFFFFC0200000ul
#define ZERO_S 0xFFFFFFFF00000000ul
#define TWO_HALF_S 0xFFFFFFFF40200000ul /* 2.5f */
#define ONE_D 0x3FF0000000000000ul
#define TWO_D 0x4000000000000000ul
#define HALF(bits) (0xFFFFFFFFFFFF0000ul | (bits))
#define ONE_H HALF(0x3C00)
#define ONE_H_UP HALF(0x3C01)   /* 1.0 + 1 ulp */
#define HALF_ULP_H HALF(0x1000) /* 2^-11 */
#define FOUR_H HALF(0x4400)
#define SENTINEL 0x0123456789ABCDEFul
#define FFLAGS_NX 0x1ul

/* OF is distinct from both NX (addition/conversion) and DZ (division). */
#define FFLAGS_OF 0x4ul
#define FRM_RNE 0ul
#define FRM_RUP 3ul
#define FRM_RMM 4ul

/* Run one case: set frm, seed fflags, load ft1 = a, ft2 = ft3 = b, seed ft0
 * and t4 with sentinels, record the address of the instruction under test,
 * run it, then fall into the ecall. Both paths reach label 1, which records
 * ft0, t4 and fflags and restores frm to RNE. The handler clobbers t0-t3. */
#define RUN_FP_SEEDED(frm, insn_asm, a, b, flags)                                                  \
    do {                                                                                           \
        expected_traps++;                                                                          \
        g_cause = ~0ul;                                                                            \
        g_epc = ~0ul;                                                                              \
        g_tval = ~0ul;                                                                             \
        __asm__ volatile("la   t0, 1f\n"                                                           \
                         "csrw mscratch, t0\n"                                                     \
                         "fsrm %0\n"                                                               \
                         "fsflags %4\n"                                                            \
                         "frflags t1\n"                                                            \
                         "la   t0, g_initial_flags\n"                                              \
                         "sd   t1, 0(t0)\n"                                                        \
                         "fmv.d.x ft0, %3\n"                                                       \
                         "fmv.d.x ft1, %1\n"                                                       \
                         "fmv.d.x ft2, %2\n"                                                       \
                         "fmv.d.x ft3, %2\n"                                                       \
                         "mv   t4, %3\n"                                                           \
                         "la   t0, g_ecall_pc\n"                                                   \
                         "la   t1, 3f\n"                                                           \
                         "sd   t1, 0(t0)\n"                                                        \
                         "la   t0, g_insn_pc\n"                                                    \
                         "la   t1, 2f\n"                                                           \
                         "sd   t1, 0(t0)\n"                                                        \
                         "2:\n" insn_asm "\n"                                                      \
                         "3: ecall\n"                                                              \
                         "1:\n"                                                                    \
                         "la   t0, g_ft0\n"                                                        \
                         "fsd  ft0, 0(t0)\n"                                                       \
                         "la   t0, g_t4\n"                                                         \
                         "sd   t4, 0(t0)\n"                                                        \
                         "frflags t1\n"                                                            \
                         "la   t0, g_fflags\n"                                                     \
                         "sd   t1, 0(t0)\n"                                                        \
                         "fsrmi 0\n"                                                               \
                         :                                                                         \
                         : "r"(frm), "r"(a), "r"(b), "r"(SENTINEL), "r"(flags)                     \
                         : "t0", "t1", "t2", "t3", "t4", "ft0", "ft1", "ft2", "ft3", "memory");    \
    } while (0)

#define RUN_FP(frm, insn_asm, a, b) RUN_FP_SEEDED(frm, insn_asm, a, b, 0ul)

static void report_values(void)
{
    uart_puts(" traps=");
    uart_hex(g_traps);
    uart_puts(" initial_flags=");
    uart_hex(g_initial_flags);
    uart_puts(" cause=");
    uart_hex(g_cause);
    uart_puts(" epc=");
    uart_hex(g_epc);
    uart_puts(" tval=");
    uart_hex(g_tval);
    uart_puts(" ft0=");
    uart_hex(g_ft0);
    uart_puts(" t4=");
    uart_hex(g_t4);
    uart_puts(" fflags=");
    uart_hex(g_fflags);
    uart_puts("\r\n");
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

/* Print only failures while set. */
static int quiet;

/* The instruction trapped as illegal, at its own PC, and wrote nothing. */
static int expect_illegal(const char *name, unsigned long flags)
{
    int ok = (g_traps == expected_traps) && (g_initial_flags == flags) && (g_cause == 2u) &&
             (g_epc == g_insn_pc) && (g_tval == insn_bits_at(g_insn_pc)) && (g_ft0 == SENTINEL) &&
             (g_t4 == SENTINEL) && (g_fflags == flags);
    if (ok && (quiet || flags != 0))
        return ok;
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    if (!ok)
        report_values();
    else
        uart_puts("\r\n");
    return ok;
}

/* The instruction ran (only the ecall trapped) with the given results. */
static int expect_ran(const char *name,
                      unsigned long want_ft0,
                      unsigned long want_t4,
                      unsigned long want_fflags)
{
    int ok = (g_traps == expected_traps) && (g_initial_flags == 0) && (g_cause == 11u) &&
             (g_epc == g_ecall_pc) && (g_ft0 == want_ft0) && (g_t4 == want_t4) &&
             (g_fflags == want_fflags);
    if (ok && quiet)
        return ok;
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    if (!ok)
        report_values();
    else
        uart_puts("\r\n");
    return ok;
}

#define CHECK_ILLEGAL(name, frm, insn_asm, a, b)                                                   \
    do {                                                                                           \
        for (unsigned long flags_ = 0; flags_ <= FFLAGS_OF; flags_ += FFLAGS_OF) {                 \
            RUN_FP_SEEDED(frm, insn_asm, a, b, flags_);                                            \
            all_ok &= expect_illegal(name, flags_);                                                \
        }                                                                                          \
    } while (0)

/* All rm values of one instruction, spelled head rm tail, with a result that
 * is exact in every mode. Exact conversions also decode their rm field. Static
 * modes ignore frm. */
#define ALL_RM(name, head, tail, a, b, want_ft0, want_t4)                                          \
    do {                                                                                           \
        for (unsigned long mode = 5; mode <= 7; mode++)                                            \
            CHECK_ILLEGAL(name " reserved dynamic mode", mode, head "7" tail, a, b);               \
        CHECK_ILLEGAL(name " reserved static mode 5", 0ul, head "5" tail, a, b);                   \
        CHECK_ILLEGAL(name " reserved static mode 6", 0ul, head "6" tail, a, b);                   \
        RUN_FP(7ul, head "0" tail, a, b);                                                          \
        all_ok &= expect_ran(name " static mode ignores frm", want_ft0, want_t4, 0ul);             \
        for (unsigned long mode = 0; mode <= 4; mode++) {                                          \
            RUN_FP(mode, head "7" tail, a, b);                                                     \
            all_ok &= expect_ran(name " legal dynamic mode", want_ft0, want_t4, 0ul);              \
        }                                                                                          \
    } while (0)

#define EXTENSION_RM(name, funct7, rs2, source, result)                                            \
    ALL_RM(                                                                                        \
        name, ".insn r 0x53, ", ", " #funct7 ", ft0, ft1, " #rs2, source, ONE_S, result, SENTINEL)

/* Half-precision forms with ft1 = 4 and ft2 = ft3 = 1: OP-FP writing ft0,
 * OP-FP writing t4 (an exact 4), and the fused forms by major opcode. */
#define HALF_RM(name, funct7, rs1, rs2, result)                                                    \
    ALL_RM(name,                                                                                   \
           ".insn r 0x53, ",                                                                       \
           ", " #funct7 ", ft0, " #rs1 ", " #rs2,                                                  \
           FOUR_H,                                                                                 \
           ONE_H,                                                                                  \
           HALF(result),                                                                           \
           SENTINEL)
#define HALF_TO_INT_RM(name, rs2)                                                                  \
    ALL_RM(name, ".insn r 0x53, ", ", 0x62, t4, ft1, " #rs2, FOUR_H, ONE_H, SENTINEL, 4ul)
#define HALF_FUSED_RM(name, opcode, result)                                                        \
    ALL_RM(name,                                                                                   \
           ".insn r4 " #opcode ", ",                                                               \
           ", 2, ft0, ft1, ft2, ft3",                                                              \
           FOUR_H,                                                                                 \
           ONE_H,                                                                                  \
           HALF(result),                                                                           \
           SENTINEL)
/* Instructions without an rm field run with a reserved frm. */
#define HALF_NO_RM(insn, want_ft0, want_t4)                                                        \
    do {                                                                                           \
        RUN_FP(7ul, insn, FOUR_H, ONE_H);                                                          \
        all_ok &= expect_ran(insn " ignores frm", want_ft0, want_t4, 0ul);                         \
    } while (0)

int main(void)
{
    int all_ok = 1;

    uart_puts("\r\n=== Dynamic rounding mode with reserved frm test ===\r\n");
    set_trap_handler(&fp_trap_handler);

    CHECK_ILLEGAL("A1 frm=5 fadd.s dyn", 5ul, "fadd.s ft0, ft1, ft2, dyn", ONE_S, TINY_S);

    CHECK_ILLEGAL("A2 frm=6 fadd.s dyn", 6ul, "fadd.s ft0, ft1, ft2, dyn", ONE_S, TINY_S);

    CHECK_ILLEGAL("A3 frm=7 fadd.s dyn", 7ul, "fadd.s ft0, ft1, ft2, dyn", ONE_S, TINY_S);

    CHECK_ILLEGAL("B frm=6 fmul.d dyn", 6ul, "fmul.d ft0, ft1, ft2, dyn", ONE_D, TWO_D);

    CHECK_ILLEGAL("C1 frm=7 fsqrt.s dyn", 7ul, "fsqrt.s ft0, ft1, dyn", ONE_S, ONE_S);

    CHECK_ILLEGAL("C2 frm=6 fsqrt.s dyn", 6ul, "fsqrt.s ft0, ft1, dyn", ONE_S, ONE_S);

    CHECK_ILLEGAL("D frm=5 fmadd.s dyn", 5ul, "fmadd.s ft0, ft1, ft2, ft3, dyn", ONE_S, ONE_S);

    CHECK_ILLEGAL("E frm=6 fcvt.w.s dyn", 6ul, "fcvt.w.s t4, ft1, dyn", TWO_HALF_S, ONE_S);

    CHECK_ILLEGAL("F1 frm=7 fdiv.s dyn by zero", 7ul, "fdiv.s ft0, ft1, ft2, dyn", ONE_S, ZERO_S);

    CHECK_ILLEGAL("F2 frm=5 fdiv.s dyn by zero", 5ul, "fdiv.s ft0, ft1, ft2, dyn", ONE_S, ZERO_S);

    /* FCVT.D.S (funct7 0100001, rs2 0) with rm = DYN. The widening
     * conversion is exact, but its rm field still decodes as usual. */
    CHECK_ILLEGAL("K frm=5 fcvt.d.s dyn", 5ul, ".insn r 0x53, 7, 0x21, ft0, ft1, f0", ONE_S, ONE_S);

    CHECK_ILLEGAL("L frm=6 fcvt.s.w dyn", 6ul, "fcvt.s.w ft0, zero, dyn", ONE_S, ONE_S);

    RUN_FP(5ul, "fadd.s ft0, ft1, ft2, rne", ONE_S, TINY_S);
    all_ok &= expect_ran("G1 frm=5 fadd.s rne", ONE_S, SENTINEL, FFLAGS_NX);

    RUN_FP(7ul, "fadd.s ft0, ft1, ft2, rup", ONE_S, TINY_S);
    all_ok &= expect_ran("G2 frm=7 fadd.s rup", ONE_S_UP, SENTINEL, FFLAGS_NX);

    RUN_FP(7ul,
           "fsgnj.s ft0, ft1, ft2\n"
           "feq.s t4, ft1, ft2\n"
           "fmin.s ft0, ft0, ft1",
           ONE_S,
           TINY_S);
    all_ok &= expect_ran("H frm=7 fsgnj.s/feq.s/fmin.s", ONE_S, 0u, 0u);

    RUN_FP(FRM_RUP, "fadd.s ft0, ft1, ft2, dyn", ONE_S, TINY_S);
    all_ok &= expect_ran("I frm=RUP fadd.s dyn", ONE_S_UP, SENTINEL, FFLAGS_NX);

    RUN_FP(FRM_RMM, "fadd.s ft0, ft1, ft2, dyn", ONE_S, TINY_S);
    all_ok &= expect_ran("J frm=RMM fadd.s dyn", ONE_S, SENTINEL, FFLAGS_NX);

    RUN_FP(FRM_RUP, "fcvt.w.s t4, ft1, dyn", TWO_HALF_S, ONE_S);
    all_ok &= expect_ran("M frm=RUP fcvt.w.s dyn", SENTINEL, 3u, FFLAGS_NX);

    /* The neighbor closer to zero is even in all three ties. RMM moves away from zero. */
    RUN_FP(FRM_RNE, "fadd.s ft0, ft1, ft2, dyn", ONE_S, HALF_ULP_S);
    all_ok &= expect_ran("RNE add halfway", ONE_S, SENTINEL, FFLAGS_NX);
    RUN_FP(FRM_RMM, "fadd.s ft0, ft1, ft2, dyn", ONE_S, HALF_ULP_S);
    all_ok &= expect_ran("RMM add halfway", ONE_S_UP, SENTINEL, FFLAGS_NX);
    RUN_FP(FRM_RNE, "fcvt.w.s t4, ft1, dyn", TWO_HALF_S, ONE_S);
    all_ok &= expect_ran("RNE +2.5", SENTINEL, 2ul, FFLAGS_NX);
    RUN_FP(FRM_RMM, "fcvt.w.s t4, ft1, dyn", TWO_HALF_S, ONE_S);
    all_ok &= expect_ran("RMM +2.5", SENTINEL, 3ul, FFLAGS_NX);
    RUN_FP(FRM_RNE, "fcvt.w.s t4, ft1, dyn", NEG_TWO_HALF_S, ONE_S);
    all_ok &= expect_ran("RNE -2.5", SENTINEL, -2ul, FFLAGS_NX);
    RUN_FP(FRM_RMM, "fcvt.w.s t4, ft1, dyn", NEG_TWO_HALF_S, ONE_S);
    all_ok &= expect_ran("RMM -2.5", SENTINEL, -3ul, FFLAGS_NX);

    /* Conversions between formats and Zfa integral rounding all carry rm. */
    EXTENSION_RM("FCVT.S.H", 0x20, f2, 0xFFFFFFFFFFFF3C00ul, ONE_S);
    EXTENSION_RM("FCVT.D.H", 0x21, f2, 0xFFFFFFFFFFFF3C00ul, ONE_D);
    EXTENSION_RM("FCVT.H.S", 0x22, f0, ONE_S, 0xFFFFFFFFFFFF3C00ul);
    EXTENSION_RM("FCVT.H.D", 0x22, f1, ONE_D, 0xFFFFFFFFFFFF3C00ul);
    EXTENSION_RM("FROUND.S", 0x20, f4, ONE_S, ONE_S);
    EXTENSION_RM("FROUNDNX.S", 0x20, f5, ONE_S, ONE_S);
    EXTENSION_RM("FROUND.D", 0x21, f4, ONE_D, ONE_D);
    EXTENSION_RM("FROUNDNX.D", 0x21, f5, ONE_D, ONE_D);

    /* Report the half forms as one line, plus one for each failure. */
    int before_half = all_ok;
    all_ok = 1;
    quiet = 1;
    HALF_RM("FADD.H", 0x02, ft1, ft2, 0x4500);
    HALF_RM("FSUB.H", 0x06, ft1, ft2, 0x4200);
    HALF_RM("FMUL.H", 0x0a, ft1, ft2, 0x4400);
    HALF_RM("FDIV.H", 0x0e, ft1, ft2, 0x4400);
    HALF_RM("FSQRT.H", 0x2e, ft1, f0, 0x4000);
    HALF_RM("FROUND.H", 0x22, ft1, f4, 0x4400);
    HALF_RM("FROUNDNX.H", 0x22, ft1, f5, 0x4400);
    HALF_RM("FCVT.H.W", 0x6a, x0, x0, 0x0000);
    HALF_RM("FCVT.H.WU", 0x6a, x0, x1, 0x0000);
    HALF_RM("FCVT.H.L", 0x6a, x0, x2, 0x0000);
    HALF_RM("FCVT.H.LU", 0x6a, x0, x3, 0x0000);
    HALF_TO_INT_RM("FCVT.W.H", x0);
    HALF_TO_INT_RM("FCVT.WU.H", x1);
    HALF_TO_INT_RM("FCVT.L.H", x2);
    HALF_TO_INT_RM("FCVT.LU.H", x3);
    HALF_FUSED_RM("FMADD.H", 0x43, 0x4500);
    HALF_FUSED_RM("FMSUB.H", 0x47, 0x4200);
    HALF_FUSED_RM("FNMSUB.H", 0x4b, 0xC200);
    HALF_FUSED_RM("FNMADD.H", 0x4f, 0xC500);

    /* 1 + 2^-11 lies halfway between 1.0, whose last bit is even, and its
     * successor. */
    for (unsigned long mode = 0; mode <= 4; mode++) {
        RUN_FP(mode, "fadd.h ft0, ft1, ft2, dyn", ONE_H, HALF_ULP_H);
        all_ok &= expect_ran("FADD.H halfway",
                             mode == FRM_RUP || mode == FRM_RMM ? ONE_H_UP : ONE_H,
                             SENTINEL,
                             FFLAGS_NX);
    }
    HALF_NO_RM("fli.h ft0, 1.0", ONE_H, SENTINEL);
    HALF_NO_RM("fsgnj.h ft0, ft1, ft2", FOUR_H, SENTINEL);
    HALF_NO_RM("fsgnjn.h ft0, ft1, ft2", HALF(0xC400), SENTINEL);
    HALF_NO_RM("fsgnjx.h ft0, ft1, ft2", FOUR_H, SENTINEL);
    HALF_NO_RM("fmin.h ft0, ft1, ft2", ONE_H, SENTINEL);
    HALF_NO_RM("fmax.h ft0, ft1, ft2", FOUR_H, SENTINEL);
    HALF_NO_RM("fminm.h ft0, ft1, ft2", ONE_H, SENTINEL);
    HALF_NO_RM("fmaxm.h ft0, ft1, ft2", FOUR_H, SENTINEL);
    HALF_NO_RM("feq.h t4, ft1, ft2", SENTINEL, 0ul);
    HALF_NO_RM("flt.h t4, ft2, ft1", SENTINEL, 1ul);
    HALF_NO_RM("fle.h t4, ft2, ft1", SENTINEL, 1ul);
    HALF_NO_RM("fltq.h t4, ft2, ft1", SENTINEL, 1ul);
    HALF_NO_RM("fleq.h t4, ft1, ft2", SENTINEL, 0ul);
    HALF_NO_RM("fclass.h t4, ft1", SENTINEL, 0x40ul);

    /* Reserved neighbors of the half encodings. */
    CHECK_ILLEGAL("FSQRT.H reserved rs2", 0ul, ".4byte 0x5c108053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCVT.H.H reserved", 0ul, ".4byte 0x44208053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCVT.H.Q unsupported", 0ul, ".4byte 0x44308053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FROUND.H reserved rs2", 0ul, ".4byte 0x44608053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCVT.W.H reserved rs2", 0ul, ".4byte 0xc4408ed3", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCVTMOD.W.H reserved", 0ul, ".4byte 0xc4809ed3", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCVT.H.W reserved rs2", 0ul, ".4byte 0xd4400053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FSGNJ.H reserved funct3", 0ul, ".4byte 0x2420b053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FMIN.H reserved funct3", 0ul, ".4byte 0x2c20c053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FEQ.H reserved funct3", 0ul, ".4byte 0xa420bed3", ONE_H, ONE_H);
    CHECK_ILLEGAL("FCLASS.H reserved rs2", 0ul, ".4byte 0xe4109ed3", ONE_H, ONE_H);
    CHECK_ILLEGAL("FLI.H reserved funct3", 0ul, ".4byte 0xf4109053", ONE_H, ONE_H);
    CHECK_ILLEGAL("FLI.H reserved rs2", 0ul, ".4byte 0xf4208053", ONE_H, ONE_H);
    quiet = 0;
    uart_puts(all_ok ? "[PASS]" : "[FAIL]");
    uart_puts(" half-precision rounding modes and encodings\r\n");
    all_ok &= before_half;

    /* FCVTMOD accepts only RTZ, regardless of frm. */
    CHECK_ILLEGAL("FCVTMOD reserved rm 0", 0ul, ".insn r 0x53, 0, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 2", 0ul, ".insn r 0x53, 2, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 3", 0ul, ".insn r 0x53, 3, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 4", 0ul, ".insn r 0x53, 4, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 5", 0ul, ".insn r 0x53, 5, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 6", 0ul, ".insn r 0x53, 6, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    CHECK_ILLEGAL("FCVTMOD reserved rm 7", 0ul, ".insn r 0x53, 7, 0x61, t4, ft1, f8", ONE_D, ONE_D);
    RUN_FP(7ul, "fcvtmod.w.d t4, ft1, rtz", ONE_D, ONE_D);
    all_ok &= expect_ran("FCVTMOD ignores frm", SENTINEL, 1ul, 0ul);
    RUN_FP(7ul, "fli.s ft0, 1.0", ONE_S, ONE_S);
    all_ok &= expect_ran("fli.s ignores frm", ONE_S, SENTINEL, 0ul);
    RUN_FP(7ul, "fminm.s ft0, ft1, ft2", ONE_S, ONE_S);
    all_ok &= expect_ran("fminm.s ignores frm", ONE_S, SENTINEL, 0ul);
    RUN_FP(7ul, "fmaxm.s ft0, ft1, ft2", ONE_S, ONE_S);
    all_ok &= expect_ran("fmaxm.s ignores frm", ONE_S, SENTINEL, 0ul);
    RUN_FP(7ul, "fleq.s t4, ft1, ft2", ONE_S, ONE_S);
    all_ok &= expect_ran("fleq.s ignores frm", SENTINEL, 1ul, 0ul);
    RUN_FP(7ul, "fltq.s t4, ft1, ft2", ONE_S, ONE_S);
    all_ok &= expect_ran("fltq.s ignores frm", SENTINEL, 0ul, 0ul);
    RUN_FP(7ul, "fli.d ft0, 1.0", ONE_D, ONE_D);
    all_ok &= expect_ran("fli.d ignores frm", ONE_D, SENTINEL, 0ul);
    RUN_FP(7ul, "fminm.d ft0, ft1, ft2", ONE_D, ONE_D);
    all_ok &= expect_ran("fminm.d ignores frm", ONE_D, SENTINEL, 0ul);
    RUN_FP(7ul, "fmaxm.d ft0, ft1, ft2", ONE_D, ONE_D);
    all_ok &= expect_ran("fmaxm.d ignores frm", ONE_D, SENTINEL, 0ul);
    RUN_FP(7ul, "fleq.d t4, ft1, ft2", ONE_D, ONE_D);
    all_ok &= expect_ran("fleq.d ignores frm", SENTINEL, 1ul, 0ul);
    RUN_FP(7ul, "fltq.d t4, ft1, ft2", ONE_D, ONE_D);
    all_ok &= expect_ran("fltq.d ignores frm", SENTINEL, 0ul, 0ul);

    /* RV32 double moves and Q forms are not implemented. */
    CHECK_ILLEGAL("FMVH.X.D unsupported", 0ul, ".4byte 0xe2108ed3", ONE_D, ONE_D);
    CHECK_ILLEGAL("FMVP.D.X unsupported", 0ul, ".4byte 0xb2208053", ONE_D, ONE_D);
    CHECK_ILLEGAL("FMVH.X.Q unsupported", 0ul, ".4byte 0xe6108ed3", ONE_D, ONE_D);
    CHECK_ILLEGAL("FMVP.Q.X unsupported", 0ul, ".4byte 0xb6208053", ONE_D, ONE_D);

    uart_puts(all_ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
