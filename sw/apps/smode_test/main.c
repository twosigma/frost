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
 * Supervisor privilege tests across M, S and U modes.
 *
 * The M handler records mcause and MPP, then returns to an mscratch
 * continuation. The S handler records scause, sepc, stval and SPP, then
 * either ecalls to M (cause 9) or clears STIE/SSIE and resumes with SRET.
 * Case R checks the trap state and destination for absent trigger and context CSRs.
 * Case V uses a separate S handler to model signal delivery, sigreturn
 * and restart at the original U-mode ecall, with timer interrupts near SRET.
 */

#include <stdint.h>

#include "ptr_asm.h"
#include "trap.h"

/* ---- UART ---- */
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

/* ---- trap state shared with the naked handlers ---- */
static volatile unsigned long g_cause;   /* M handler: mcause */
static volatile uint32_t g_from_priv;    /* M handler: mstatus.MPP */
static volatile unsigned long g_s_cause; /* S handler: scause */
static volatile unsigned long g_s_epc;   /* S handler: sepc */
static volatile unsigned long g_s_tval;  /* S handler: stval */
static volatile uint32_t g_s_spp;        /* S handler: sstatus.SPP */
static volatile uint32_t g_s_resume;     /* S handler mode: 1 = clear
                                          * sie.STIE/SSIE and SRET-resume;
                                          * 0 = ecall out to M */
static volatile uint32_t g_s_trap_seen;  /* set by the S handler */

#define LREG "ld"
#define SREG "sd"

/*
 * Naked M-mode trap handler. Records mcause and the trapping privilege once
 * per case, sets mtimecmp's high word to all ones so a timer interrupt cannot
 * refire, clears the injected supervisor pending bits (SSIP, STIP, SEIP), and
 * returns to M-mode at the continuation stashed in mscratch. The handler
 * clobbers t0-t3.
 */
__attribute__((naked, aligned(4))) static void m_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "PTR_LA_DATA t1, g_cause\n" LREG " t2, 0(t1)\n"
                     "li   t3, -1\n" /* only the FIRST trap of each case records */
                     "bne  t2, t3, 2f\n" SREG " t0, 0(t1)\n"
                     "csrr t0, mstatus\n"
                     "srli t0, t0, 11\n"
                     "andi t0, t0, 0x3\n" /* mstatus.MPP */
                     "PTR_LA_DATA t1, g_from_priv\n"
                     "sw   t0, 0(t1)\n"
                     "2:\n"
                     "PTR_LI t1, t0, 0x4000001C\n" /* MTIMECMP_HI: ack any timer */
                     "li   t0, -1\n"
                     "sw   t0, 0(t1)\n"
                     "li   t0, 0x222\n" /* drop injected SSIP/STIP/SEIP */
                     "csrc mip, t0\n"
                     "csrr t0, mscratch\n" /* M-mode continuation */
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n" /* MPP = M */
                     "csrs mstatus, t0\n"
                     "mret\n");
}

/*
 * Naked S-mode trap handler. Records scause/sepc/stval/SPP once per case,
 * then takes one of two exits. With g_s_resume set, as in the interrupt
 * cases, it clears sie.STIE and sie.SSIE so the source cannot refire and SRETs back to
 * the S body. Otherwise it ecalls out to M, ending the case with cause 9.
 */
__attribute__((naked, aligned(4))) static void s_trap_handler(void)
{
    __asm__ volatile("csrr t0, scause\n"
                     "PTR_LA_DATA t1, g_s_cause\n" LREG " t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n" SREG " t0, 0(t1)\n"
                     "csrr t0, sepc\n"
                     "PTR_LA_DATA t1, g_s_epc\n" SREG " t0, 0(t1)\n"
                     "csrr t0, stval\n"
                     "PTR_LA_DATA t1, g_s_tval\n" SREG " t0, 0(t1)\n"
                     "csrr t0, sstatus\n"
                     "srli t0, t0, 8\n"
                     "andi t0, t0, 0x1\n" /* sstatus.SPP */
                     "PTR_LA_DATA t1, g_s_spp\n"
                     "sw   t0, 0(t1)\n"
                     "li   t0, 1\n"
                     "PTR_LA_DATA t1, g_s_trap_seen\n"
                     "sw   t0, 0(t1)\n"
                     "2:\n"
                     "PTR_LA_DATA t1, g_s_resume\n"
                     "lw   t0, 0(t1)\n"
                     "beqz t0, 3f\n"
                     "li   t0, 0x22\n" /* sie.STIE|sie.SSIE: prevent refire */
                     "csrc sie, t0\n"
                     "sret\n" /* resume the S body at sepc */
                     "3:\n"
                     "ecall\n" /* end the case: cause 9 at M */
                     "j    .\n");
}

/* ---- Case V state: the S "kernel" side of a signal delivery + restart. ---- */
static volatile unsigned long
    g_v_state; /* 0: syscall, 1: sigreturn, 2: restarted syscall, 3: done */
/* The signal handler saves a0-a7, the interrupted syscall's sepc, and the
 * caller's ra in assembly. */
static volatile unsigned long g_v_frame[8] __attribute__((used));
static volatile uintptr_t g_v_frame_pc __attribute__((used));
static volatile uintptr_t g_v_frame_ra __attribute__((used));
static volatile unsigned long
    g_v_arm_delta; /* V2: stimecmp = time + delta at the sigreturn SRET (0 = off) */
static volatile unsigned long g_v_irq_epc;   /* V2: sepc of the last S timer interrupt entry */
static volatile unsigned long g_v_irq_count; /* V2: S timer interrupt entries */
static volatile unsigned long
    g_v_irq_bad; /* V2: interrupt entries whose sepc was outside the U code */
static volatile unsigned long g_v_epc[4];   /* sepc seen at each S entry */
static volatile unsigned long g_v_a7[4];    /* a7 seen at each S entry */
static volatile unsigned long g_v_a0[4];    /* a0 seen at each S entry */
static volatile unsigned long g_v_cause[4]; /* scause seen at each S entry */

__attribute__((naked, aligned(4), used)) static void u_v_body(void);
__attribute__((naked, aligned(4), used)) static void u_v_handler(void);
__attribute__((naked, aligned(4), used)) static void u_v_tramp(void);
extern const char u_v_syscall_pc[], u_v_done_pc[], u_v_tramp_pc[];

/* Case V uses t0-t3 as scratch. Save and restore a0-a7 by hand to model
 * the kernel's signal frame; these registers stay live between traps. */
__attribute__((naked, aligned(4))) static void s_v_handler(void)
{
    __asm__ volatile(
        /* V2: an S timer interrupt entry records its sepc (must be a U PC in
         * u_v_body), counts, disarms stimecmp and resumes. */
        "csrr t3, scause\n"
        "bgez t3, 5f\n"
        "csrr t3, sepc\n"
        "PTR_LA_DATA t1, g_v_irq_epc\n" SREG " t3, 0(t1)\n"
        "PTR_LA t1, u_v_body\n"
        "bltu t3, t1, 4f\n"
        "PTR_LA t1, u_v_done_pc\n"
        "bgtu t3, t1, 4f\n"
        "j    6f\n"
        "4:\n"
        "PTR_LA_DATA t1, g_v_irq_bad\n" LREG " t3, 0(t1)\n"
        "addi t3, t3, 1\n" SREG " t3, 0(t1)\n"
        "6:\n"
        "PTR_LA_DATA t1, g_v_irq_count\n" LREG " t3, 0(t1)\n"
        "addi t3, t3, 1\n" SREG " t3, 0(t1)\n"
        "li   t3, -1\n"
        "csrw 0x14D, t3\n" /* stimecmp: disarm */
        "sret\n"
        "5:\n"
        /* record sepc / a7 / a0 / scause at slot g_v_state */
        "PTR_LA_DATA t1, g_v_state\n" LREG " t0, 0(t1)\n"
        "slli t2, t0, 3\n"
        "PTR_LA_DATA t1, g_v_epc\n"
        "PTR_ADD t1, t1, t2\n"
        "csrr t3, sepc\n" SREG " t3, 0(t1)\n"
        "PTR_LA_DATA t1, g_v_a7\n"
        "PTR_ADD t1, t1, t2\n" SREG " a7, 0(t1)\n"
        "PTR_LA_DATA t1, g_v_a0\n"
        "PTR_ADD t1, t1, t2\n" SREG " a0, 0(t1)\n"
        "PTR_LA_DATA t1, g_v_cause\n"
        "PTR_ADD t1, t1, t2\n"
        "csrr t3, scause\n" SREG " t3, 0(t1)\n"
        "li   t3, 1\n"
        "beq  t0, t3, 1f\n"
        "li   t3, 2\n"
        "beq  t0, t3, 2f\n"
        "li   t3, 3\n"
        "beq  t0, t3, 3f\n"
        /* state 0: the syscall is interrupted by a signal. Save a0-a7 and
         * the ecall PC, enter the U handler with ra = trampoline. */
        "PTR_LA_DATA t1, g_v_frame\n" SREG " a0, 0(t1)\n" SREG " a1, 8(t1)\n" SREG
        " a2, 16(t1)\n" SREG " a3, 24(t1)\n" SREG " a4, 32(t1)\n" SREG " a5, 40(t1)\n" SREG
        " a6, 48(t1)\n" SREG " a7, 56(t1)\n"
        "csrr t3, sepc\n"
        "PTR_LA_DATA t1, g_v_frame_pc\n PTR_STORE t3, 0(t1)\n"
        "PTR_LA_DATA t1, g_v_frame_ra\n PTR_STORE ra, 0(t1)\n"
        "PTR_LA t3, u_v_handler\n"
        "csrw sepc, t3\n"
        "PTR_LA ra, u_v_tramp\n"
        "li   t3, 1\n"
        "PTR_LA_DATA t1, g_v_state\n" SREG " t3, 0(t1)\n"
        "sret\n"
        /* state 1: rt_sigreturn from the trampoline. Restore a0-a7 and
         * SRET onto the interrupted ecall (syscall restart). A few loads
         * sit between the sepc write and the SRET, as in the kernel's
         * register-restore epilogue. */
        "1:\n"
        "PTR_LA_DATA t1, g_v_frame_pc\n PTR_LOAD t3, 0(t1)\n"
        "csrw sepc, t3\n"
        "PTR_LA_DATA t1, g_v_frame_ra\n PTR_LOAD ra, 0(t1)\n"
        "PTR_LA_DATA t1, g_v_frame\n" LREG " a0, 0(t1)\n" LREG " a1, 8(t1)\n" LREG
        " a2, 16(t1)\n" LREG " a3, 24(t1)\n" LREG " a4, 32(t1)\n" LREG " a5, 40(t1)\n" LREG
        " a6, 48(t1)\n" LREG " a7, 56(t1)\n"
        "li   t3, 2\n"
        "PTR_LA_DATA t1, g_v_state\n" SREG " t3, 0(t1)\n"
        /* V2: arm the S timer to fire `delta` cycles from now, around the
         * restarted ecall that the SRET below lands on. */
        "PTR_LA_DATA t1, g_v_arm_delta\n" LREG " t3, 0(t1)\n"
        "beqz t3, 7f\n"
        "csrr t1, time\n"
        "add  t3, t3, t1\n"
        "csrw 0x14D, t3\n"
        "7:\n"
        "sret\n"
        /* state 2: the restarted syscall. Complete it: a0 = result, resume
         * after the ecall. */
        "2:\n"
        "csrr t3, sepc\n"
        "PTR_ADDI t3, t3, 4\n"
        "csrw sepc, t3\n"
        "li   a0, 0x5555\n"
        "li   t3, 3\n"
        "PTR_LA_DATA t1, g_v_state\n" SREG " t3, 0(t1)\n"
        "sret\n"
        /* state 3 (or any later trap): end the case via M (cause 9). */
        "3:\n"
        "ecall\n"
        "j    .\n");
}

/* U side of case V. The "wait4" ecall carries distinctive registers. */
__attribute__((naked, aligned(4), used)) static void u_v_body(void)
{
    /* Global labels give the C side the exact ecall PCs (the assembler may
     * compress the surrounding instructions). */
    __asm__ volatile("li   a7, 0x104\n"
                     "li   a0, -1\n"
                     "li   a1, 0x1234\n"
                     "li   a2, 0x2\n"
                     "li   a3, 0\n"
                     ".global u_v_syscall_pc\n"
                     "u_v_syscall_pc:\n"
                     "ecall\n"       /* interrupted, then restarted */
                     "mv   a1, a0\n" /* the syscall result */
                     "li   a7, 0x105\n"
                     ".global u_v_done_pc\n"
                     "u_v_done_pc:\n"
                     "ecall\n" /* state 3: done */
                     "j    .\n");
}

__attribute__((naked, aligned(4), used)) static void u_v_handler(void)
{
    /* A handler clobbers argument registers; sigreturn must undo that. */
    __asm__ volatile("li   a7, 0x77\n"
                     "li   a0, 0x99\n"
                     "li   a2, 0x88\n"
                     "ret\n"); /* -> u_v_tramp via ra */
}

__attribute__((naked, aligned(4), used)) static void u_v_tramp(void)
{
    __asm__ volatile("li   a7, 139\n"
                     ".global u_v_tramp_pc\n"
                     "u_v_tramp_pc:\n"
                     "ecall\n"
                     ".word 0\n" /* illegal: where a stale sepc lands (vDSO shape) */
                     "j    .\n");
}

/*
 * Enter privilege `mpp` (2'b11 = M, 2'b01 = S, 2'b00 = U) at fn; the M handler returns
 * control to the instruction after the MRET. Returns mcause of the trap that
 * ended the case.
 */
static unsigned long run_at_priv(void (*fn)(void), unsigned long mpp)
{
    g_cause = ~0ul;
    g_from_priv = 0xFFFFFFFFu;
    /* A trap in the U-mode signal handler can reach M with ra set to the trampoline. */
    __asm__ volatile("PTR_LA t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x1800\n"
                     "csrc mstatus, t0\n" /* MPP = U */
                     "slli t1, %1, 11\n"
                     "csrs mstatus, t1\n" /* MPP |= mpp */
                     "csrw mepc, %0\n"
                     "mret\n"
                     "1:\n"
                     :
                     : PTR_ASM_REG(frost_code_here(fn)), "r"(mpp)
                     : "t0",
                       "t1",
                       "t2",
                       "t3",
                       "t4",
                       "t5",
                       "t6",
                       "a0",
                       "a1",
                       "a2",
                       "a3",
                       "a4",
                       "a5",
                       "a6",
                       "a7",
                       "ra",
                       "memory");
    return g_cause;
}

static void reset_s_record(void)
{
    g_s_cause = ~0ul;
    g_s_epc = 0;
    g_s_tval = ~0ul;
    g_s_spp = 0xFFFFFFFFu;
    g_s_trap_seen = 0;
    g_s_resume = 0;
}

/* ---- S/U bodies: naked, ending in a trap or an interrupt wait ---- */
__attribute__((naked)) static void b_ecall(void)
{
    __asm__ volatile("ecall\n j .");
}

__attribute__((naked)) static void b_spin(void)
{
    __asm__ volatile("j .");
}

__attribute__((naked)) static void b_read_sstatus_then_ecall(void)
{
    __asm__ volatile("csrr t0, sstatus\n ecall\n j .");
}

__attribute__((naked)) static void b_read_mstatus(void)
{
    /* Illegal below M (cause 2); trailing ecall is the fallback. */
    __asm__ volatile("csrr t0, mstatus\n ecall\n j .");
}

__attribute__((naked)) static void b_sret(void)
{
    /* SRET: with TSR=1 in S this is illegal, and the ecall is the fallback.
     * For the legal round-trip case the caller preloads SPP=U. */
    __asm__ volatile("sret\n ecall\n j .");
}

__attribute__((naked)) static void b_read_satp(void)
{
    __asm__ volatile("csrr t0, satp\n ecall\n j .");
}

__attribute__((naked)) static void b_sfence_vma(void)
{
    __asm__ volatile("sfence.vma\n ecall\n j .");
}

__attribute__((naked)) static void b_fence_i(void)
{
    __asm__ volatile("fence.i\n ecall\n j .");
}

__attribute__((naked)) static void b_wfi(void)
{
    __asm__ volatile("wfi\n ecall\n j .");
}

__attribute__((naked)) static void b_ebreak(void)
{
    __asm__ volatile("ebreak\n ecall\n j .");
}

__attribute__((naked)) static void b_read_cycle(void)
{
    __asm__ volatile("csrr t0, cycle\n ecall\n j .");
}

__attribute__((naked)) static void b_read_hpm3(void)
{
    /* hpmcounter3 (0xC03) requires its mcounteren bit below M mode. */
    __asm__ volatile("csrr t0, 0xC03\n ecall\n j .");
}

__attribute__((naked)) static void b_read_hpm31(void)
{
    /* hpmcounter31 (0xC1F) has mcounteren[31]=0 -> illegal below M mode. */
    __asm__ volatile("csrr t0, 0xC1F\n ecall\n j .");
}

__attribute__((naked)) static void b_read_mhpm3(void)
{
    /* mhpmcounter3 (0xB03) exists but is M-only -> illegal from S. */
    __asm__ volatile("csrr t0, 0xB03\n ecall\n j .");
}

/* S body for the delegated-interrupt resume case (L). STIP is pending on
 * entry, and a pending bit wakes WFI regardless of the enables, so the wfi
 * never blocks. The delegated STI traps to the S handler, which SRETs back
 * into this body, and the ecall ends the case. If the interrupt is never
 * taken, the case fails on g_s_trap_seen. */
__attribute__((naked)) static void b_wfi_then_ecall(void)
{
    __asm__ volatile("wfi\n ecall\n j .");
}

/* With delegated STIP pending and STIE set, csrsi makes the interrupt
 * eligible before the following csrci. The trap must squash csrci before
 * it retires, despite the registered interrupt-take delay. The handler
 * clears STIE and SRETs; csrci then re-executes. A lost interrupt leaves
 * g_s_trap_seen=0. */
__attribute__((naked)) static void b_sie_toggle_race(void)
{
    __asm__ volatile("csrsi sstatus, 0x2\n"
                     "csrci sstatus, 0x2\n"
                     "ecall\n j .");
}

/* S body for view checks (O): capture sstatus and sie into globals. */
static volatile unsigned long g_seen_sstatus;
static volatile unsigned long g_seen_sie;
__attribute__((naked)) static void b_capture_views(void)
{
    __asm__ volatile("csrr t0, sstatus\n"
                     "PTR_LA_DATA t1, g_seen_sstatus\n" SREG " t0, 0(t1)\n"
                     "csrr t0, sie\n"
                     "PTR_LA_DATA t1, g_seen_sie\n" SREG " t0, 0(t1)\n"
                     "ecall\n j .");
}

/* S body for sie/sip write-through checks (P): try to set sie.SSIE/sip.SSIP
 * from S and capture what reads back. */
static volatile unsigned long g_seen_sie_after;
static volatile unsigned long g_seen_sip_after;
__attribute__((naked)) static void b_poke_sie_sip(void)
{
    __asm__ volatile("li   t0, 0x2\n"
                     "csrs sie, t0\n"
                     "csrr t0, sie\n"
                     "PTR_LA_DATA t1, g_seen_sie_after\n" SREG " t0, 0(t1)\n"
                     "li   t0, 0x2\n"
                     "csrs sip, t0\n"
                     "csrr t0, sip\n"
                     "PTR_LA_DATA t1, g_seen_sip_after\n" SREG " t0, 0(t1)\n"
                     "li   t0, 0x2\n"
                     "csrc sip, t0\n" /* drop the self-injected SSIP again */
                     "csrc sie, t0\n"
                     "ecall\n j .");
}

/* S body for SUM/MXR round-trip through sstatus (O). */
static volatile unsigned long g_seen_sum_mxr;
__attribute__((naked)) static void b_poke_sum_mxr(void)
{
    __asm__ volatile("li   t0, 0xC0000\n" /* SUM|MXR */
                     "csrs sstatus, t0\n"
                     "csrr t1, sstatus\n"
                     "csrc sstatus, t0\n"
                     "csrr t2, sstatus\n"
                     "and  t1, t1, t0\n" /* set-phase view of SUM|MXR */
                     "and  t2, t2, t0\n" /* cleared-phase view (want 0) */
                     "or   t1, t1, t2\n"
                     "PTR_LA_DATA t3, g_seen_sum_mxr\n" SREG " t1, 0(t3)\n"
                     "ecall\n j .");
}

static int report(const char *name, unsigned long got, unsigned long want)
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

/*
 * Run M-mode CSR accesses `insns` with t1 = all ones and %0 seeded with
 * 0x5A5A, and store %0 to `out`. A trap lands in m_trap_handler, which records
 * mcause in g_cause and resumes after `insns`, so a trapped access leaves the
 * seed in `out`.
 */
#define M_CSR_PROBE(insns, out)                                                                    \
    do {                                                                                           \
        unsigned long v_ = 0x5A5Aul;                                                               \
        g_cause = ~0ul;                                                                            \
        __asm__ volatile("PTR_LA t0, 1f\n"                                                         \
                         "csrw mscratch, t0\n"                                                     \
                         "li   t1, -1\n" insns "\n"                                                \
                         "1:\n"                                                                    \
                         : "+r"(v_)                                                                \
                         :                                                                         \
                         : "t0", "t1", "t2", "t3", "memory");                                      \
        (out) = v_;                                                                                \
    } while (0)

#define MCAUSE_INT_BIT (1ul << 63)
#define PRIV_U 0ul
#define PRIV_S 1ul
#define PRIV_M 3ul

static const unsigned trigger_forms[] = {1, 2, 3, 5, 6, 7};
/* Sdtrig also assigns tcontrol and the four context CSRs, including the
 * old mscontext alias. Use one address list in the probes and their oracle. */
#define TRIGGER_CSRS 0x7a0, 0x7a1, 0x7a2, 0x7a3, 0x7a4, 0x7a5, 0x5a8, 0x6a8, 0x7a8, 0x7aa
#define TRIGGER_LIST(...) #__VA_ARGS__
#define TRIGGER_LIST_STR(...) TRIGGER_LIST(__VA_ARGS__)
static const unsigned trigger_csrs[] = {TRIGGER_CSRS};
#define TRIGGER_CSR_COUNT (sizeof(trigger_csrs) / sizeof(trigger_csrs[0]))
#define TRIGGER_PROBES_PER_CSR (4u * sizeof(trigger_forms) / sizeof(trigger_forms[0]))
#define TRIGGER_PROBE_COUNT (TRIGGER_CSR_COUNT * TRIGGER_PROBES_PER_CSR)

static volatile struct trigger_result {
    unsigned long count, cause, epc, tval, bank, rd;
} g_trigger_results[TRIGGER_PROBE_COUNT];
_Static_assert(sizeof(struct trigger_result) == 48, "trigger probe assembly uses 48-byte records");
static volatile unsigned long g_trigger_exit_pc;

/* a2 points to this probe's record and a3 holds its PC. Preserve the probe's
 * registers while recording the trap, then return to the instruction after it. */
#define TRIGGER_TRAP(mode, bank, exit)                                                             \
    "csrr t0, " #mode "epc\n bne t0, a3, 1f\n"                                                     \
    "ld   t1, 0(a2)\n addi t1, t1, 1\n sd t1, 0(a2)\n"                                             \
    "csrr t1, " #mode "cause\n sd t1, 8(a2)\n sd t0, 16(a2)\n"                                     \
    "csrr t1, " #mode "tval\n sd t1, 24(a2)\n"                                                     \
    "li   t1, " #bank "\n sd t1, 32(a2)\n"                                                         \
    "PTR_ADDI t0, t0, 4\n csrw " #mode "epc, t0\n " #mode "ret\n"                                  \
    "1:\n" exit

__attribute__((naked, aligned(4))) static void m_trigger_handler(void)
{
    __asm__ volatile(TRIGGER_TRAP(
        m, 3, "PTR_LA_DATA t1, g_trigger_exit_pc\n sd t0, 0(t1)\n j m_trap_handler\n"));
}

__attribute__((naked, aligned(4))) static void s_trigger_handler(void)
{
    __asm__ volatile(TRIGGER_TRAP(s, 1, "ecall\n j .\n"));
}

extern const char trigger_csr_probes[], trigger_csr_exit[];

__attribute__((naked, aligned(4))) static void b_trigger_csrs(void)
{
    /* Each two-word entry probes a CSR and returns to the loop body. The
     * whole table runs in one privilege before the ECALL back to the caller. */
    /* clang-format off */
    __asm__ volatile(
        "li   a1, -1\n"
        "PTR_LA_DATA a2, g_trigger_results\n"
        "PTR_LA a3, trigger_csr_probes\n"
        "PTR_LA a4, 2f\n"
        "1: li a0, 0x5a5a\n jr a3\n"
        ".option push\n .option norvc\n .balign 4\n"
        "trigger_csr_probes:\n"
        ".irp csr, " TRIGGER_LIST_STR(TRIGGER_CSRS) "\n"
        " .irp form, 1, 2, 3, 5, 6, 7\n"
        "  .irp rd, 0, 10\n"
        "   .irp src, 0, 11\n"
        "    .word (\\csr << 20) | (\\src << 15) | (\\form << 12) | (\\rd << 7) | 0x73\n"
        "    j 2f\n"
        "   .endr\n"
        "  .endr\n"
        " .endr\n"
        ".endr\n"
        ".option pop\n"
        "2: add a0, a0, zero\n sd a0, 40(a2)\n"
        "PTR_ADDI a2, a2, 48\n PTR_ADDI a3, a3, 8\n bne a3, a4, 1b\n"
        "trigger_csr_exit: ecall\n j .\n");
    /* clang-format on */
}

static int check_trigger_probe(unsigned index, unsigned long priv, unsigned deleg)
{
    unsigned csr = trigger_csrs[index / TRIGGER_PROBES_PER_CSR];
    unsigned slot = index % TRIGGER_PROBES_PER_CSR;
    unsigned rd = (slot & 2u) ? 10u : 0u;
    unsigned src = (slot & 1u) ? 11u : 0u;
    unsigned insn = (csr << 20) | (src << 15) | (trigger_forms[slot / 4u] << 12) | (rd << 7) | 0x73;
    unsigned long pc = (unsigned long) trigger_csr_probes + index * 8u;
    unsigned long bank = (deleg && priv != PRIV_M) ? PRIV_S : PRIV_M;
    const volatile struct trigger_result *trap = &g_trigger_results[index];
    if (trap->count == 1 && trap->cause == 2 && trap->epc == pc && trap->tval == insn &&
        trap->bank == bank && trap->rd == 0x5a5a)
        return 1;

    uart_puts("R trigger probe insn=");
    uart_hex(insn);
    uart_puts(" priv=");
    uart_hex(priv);
    uart_puts(" medeleg[2]=");
    uart_hex(deleg);
    uart_puts("\r\n");
    report("R trigger trap count", trap->count, 1);
    report("R trigger cause", trap->cause, 2);
    report("R trigger epc", trap->epc, pc);
    report("R trigger tval", trap->tval, insn);
    report("R trigger trap bank", trap->bank, bank);
    report("R trigger destination", trap->rd, 0x5a5a);
    return 0;
}

static int test_absent_trigger_csrs(void)
{
    static const unsigned privs[] = {PRIV_M, PRIV_S, PRIV_U};
    unsigned failed[TRIGGER_CSR_COUNT] = {0};
    int ok = 1;

    set_trap_handler(&m_trigger_handler);
    csr_write_ptr(stvec, frost_code_here(&s_trigger_handler));
    for (unsigned deleg = 0; deleg <= 1; deleg++) {
        csr_write(medeleg, deleg << 2);
        for (unsigned p = 0; p < sizeof(privs) / sizeof(privs[0]); p++) {
            for (unsigned i = 0; i < TRIGGER_PROBE_COUNT; i++)
                g_trigger_results[i] = (struct trigger_result){0};
            g_trigger_exit_pc = 0;
            unsigned long priv = privs[p];
            unsigned long expected_exit = priv == PRIV_M ? 11ul : 8ul + priv;
            unsigned long cause = run_at_priv(&b_trigger_csrs, priv);
            if (cause != expected_exit || g_trigger_exit_pc != (unsigned long) trigger_csr_exit ||
                g_from_priv != priv) {
                ok = 0;
                report("R trigger exit cause", cause, expected_exit);
                report("R trigger exit PC", g_trigger_exit_pc, (unsigned long) trigger_csr_exit);
                report("R trigger exit privilege", g_from_priv, priv);
            }
            for (unsigned i = 0; i < TRIGGER_PROBE_COUNT; i++)
                if (!check_trigger_probe(i, priv, deleg))
                    failed[i / TRIGGER_PROBES_PER_CSR]++;
        }
    }
    for (unsigned i = 0; i < TRIGGER_CSR_COUNT; i++) {
        uart_puts(failed[i] ? "[FAIL] R absent trigger CSR " : "[PASS] R absent trigger CSR ");
        uart_hex(trigger_csrs[i]);
        uart_puts("\r\n");
        ok &= !failed[i];
    }
    csr_write(medeleg, 0);
    csr_write_ptr(stvec, frost_code_here(&s_trap_handler));
    set_trap_handler(&m_trap_handler);
    return ok;
}

int main(void)
{
    int all_ok = 1;
    unsigned long cause;
    unsigned long hpm_val;

    uart_puts("\r\n=== S-mode privilege test ===\r\n");
    set_trap_handler(&m_trap_handler);
    csr_write_ptr(stvec, frost_code_here(&s_trap_handler));
    csr_write(medeleg, 0);
    csr_write(mideleg, 0);
    reset_s_record();

    /* A: MRET to S; sstatus readable there; ecall-from-S -> mcause 9, MPP=S */
    cause = run_at_priv(&b_read_sstatus_then_ecall, PRIV_S);
    all_ok &= report("A ecall-from-S", cause, 9u);
    all_ok &= report("A from-priv", g_from_priv, 1u);

    /* B: undelegated ecall-from-U -> mcause 8 at M */
    cause = run_at_priv(&b_ecall, PRIV_U);
    all_ok &= report("B ecall-from-U-undelegated", cause, 8u);
    all_ok &= report("B from-priv", g_from_priv, 0u);

    /* C: delegated ecall-from-U -> S handler (scause 8, SPP=U), which ecalls
     * out (mcause 9 from S). */
    csr_write(medeleg, 1u << 8);
    reset_s_record();
    cause = run_at_priv(&b_ecall, PRIV_U);
    all_ok &= report("C mcause-after-s-handler", cause, 9u);
    all_ok &= report("C scause", g_s_cause, 8u);
    all_ok &= report("C s-spp", g_s_spp, 0u);
    all_ok &= report("C sepc", g_s_epc, (unsigned long) &b_ecall);

    /* D: SRET round-trip. Enter S at b_sret with sstatus.SPP preloaded U and
     * sepc pointing at the U ecall body; the SRET drops to U; the delegated
     * ecall lands in the S handler (scause 8) and ends via M (mcause 9). */
    reset_s_record();
    csr_clear(sstatus, 1u << 8); /* SPP = U */
    csr_write_ptr(sepc, frost_code_here(&b_ecall));
    cause = run_at_priv(&b_sret, PRIV_S);
    all_ok &= report("D sret-to-U-then-delegated-ecall", cause, 9u);
    all_ok &= report("D scause", g_s_cause, 8u);
    all_ok &= report("D s-spp", g_s_spp, 0u);

    /* V: deliver a signal, restore the saved registers on sigreturn, then
     * restart the original U ecall. A stale sepc lands on the trampoline's
     * zero word and causes an undelegated illegal-instruction trap. The
     * normal path ends with the S handler's ecall to M (cause 9). */
    {
        unsigned long v_ecall = (unsigned long) u_v_syscall_pc;
        unsigned long v_done = (unsigned long) u_v_done_pc;
        unsigned long v_tramp = (unsigned long) u_v_tramp_pc;
        int v_ok;
        for (int i = 0; i < 4; i++) {
            g_v_epc[i] = 0;
            g_v_a7[i] = 0;
            g_v_a0[i] = 0;
            g_v_cause[i] = 0;
        }
        g_v_state = 0;
        csr_write_ptr(stvec, frost_code_here(&s_v_handler));
        csr_write(medeleg, 1u << 8);
        cause = run_at_priv(&u_v_body, PRIV_U);
        csr_write_ptr(stvec, frost_code_here(&s_trap_handler));
        v_ok = (cause == 9u) && (g_v_state == 3) && (g_v_cause[0] == 8u) &&
               (g_v_epc[0] == v_ecall) && (g_v_a7[0] == 0x104ul) && (g_v_cause[1] == 8u) &&
               (g_v_epc[1] == v_tramp) && (g_v_a7[1] == 139ul) && (g_v_cause[2] == 8u) &&
               (g_v_epc[2] == v_ecall) && (g_v_a7[2] == 0x104ul) && (g_v_a0[2] == ~0ul) &&
               (g_v_cause[3] == 8u) && (g_v_epc[3] == v_done) && (g_v_a7[3] == 0x105ul) &&
               (g_v_a0[3] == 0x5555ul);
        uart_puts(v_ok ? "[PASS] " : "[FAIL] ");
        uart_puts("V sigreturn-restart mcause=");
        uart_hex(cause);
        uart_puts(" state=");
        uart_hex(g_v_state);
        uart_puts("\r\n");
        if (!v_ok) {
            for (int i = 0; i < 4; i++) {
                uart_puts("       entry ");
                uart_hex((unsigned long) i);
                uart_puts(" scause=");
                uart_hex(g_v_cause[i]);
                uart_puts(" sepc=");
                uart_hex(g_v_epc[i]);
                uart_puts(" a7=");
                uart_hex(g_v_a7[i]);
                uart_puts(" a0=");
                uart_hex(g_v_a0[i]);
                uart_puts("\r\n");
            }
            uart_puts("       want ecall=");
            uart_hex(v_ecall);
            uart_puts(" tramp-ecall=");
            uart_hex(v_tramp);
            uart_puts(" done=");
            uart_hex(v_done);
            uart_puts("\r\n");
        }
        all_ok &= v_ok;

        /* V2: the same sequence with an Sstc timer interrupt armed at the
         * sigreturn SRET, delay swept 1..48 cycles. Sstc needs
         * menvcfg.STCE, STI delegated, sie.STIE, and time readable from S. */
        {
            int v2_ok = 1;
            unsigned long v2_irqs = 0;
            unsigned long menvcfg_old = csr_read_imm(0x30A);
            unsigned long mcounteren_old = csr_read(mcounteren);
            csr_write_imm(0x30A, menvcfg_old | (1ul << 63)); /* menvcfg.STCE */
            csr_write(mideleg, (1u << 8) | (1u << 5));
            csr_set(mie, 1u << 5);        /* sie.STIE (shared storage) */
            csr_set(mcounteren, 1u << 1); /* time readable below M */
            csr_write_ptr(stvec, frost_code_here(&s_v_handler));
            for (unsigned long d = 1; d <= 48; d++) {
                int d_ok;
                for (int i = 0; i < 4; i++) {
                    g_v_epc[i] = 0;
                    g_v_a7[i] = 0;
                    g_v_a0[i] = 0;
                    g_v_cause[i] = 0;
                }
                g_v_state = 0;
                g_v_irq_epc = 0;
                g_v_irq_count = 0;
                g_v_irq_bad = 0;
                g_v_arm_delta = d;
                cause = run_at_priv(&u_v_body, PRIV_U);
                csr_write_imm(0x14D, ~0ul); /* stimecmp: disarm */
                v2_irqs += g_v_irq_count;
                d_ok = (cause == 9u) && (g_v_state == 3) && (g_v_irq_bad == 0) &&
                       (g_v_epc[2] == v_ecall) && (g_v_a7[2] == 0x104ul) && (g_v_a0[2] == ~0ul) &&
                       (g_v_epc[3] == v_done) && (g_v_a0[3] == 0x5555ul);
                if (!d_ok) {
                    uart_puts("[FAIL] V2 delta=");
                    uart_hex(d);
                    uart_puts(" mcause=");
                    uart_hex(cause);
                    uart_puts(" state=");
                    uart_hex(g_v_state);
                    uart_puts(" irqs=");
                    uart_hex(g_v_irq_count);
                    uart_puts(" irq_sepc=");
                    uart_hex(g_v_irq_epc);
                    uart_puts(" bad=");
                    uart_hex(g_v_irq_bad);
                    uart_puts(" epc2=");
                    uart_hex(g_v_epc[2]);
                    uart_puts(" epc3=");
                    uart_hex(g_v_epc[3]);
                    uart_puts("\r\n");
                }
                v2_ok &= d_ok;
            }
            g_v_arm_delta = 0;
            csr_clear(mie, 1u << 5);
            csr_write(mideleg, 0);
            /* Restore: with STCE set, mip.STIP follows stimecmp and the later
             * injected-STIP cases could not raise it. */
            csr_write_imm(0x30A, menvcfg_old);
            csr_write(mcounteren, mcounteren_old);
            csr_write_ptr(stvec, frost_code_here(&s_trap_handler));
            uart_puts(v2_ok ? "[PASS] " : "[FAIL] ");
            uart_puts("V2 sigreturn-restart-with-timer irq-entries=");
            uart_hex(v2_irqs);
            uart_puts("\r\n");
            all_ok &= v2_ok;
        }
        csr_write(medeleg, 0);
    }

    /* E: delegated illegal-from-S: M-CSR read in S with medeleg[2]=1 traps
     * to the S handler itself (scause 2, SPP=S). */
    csr_write(medeleg, 1u << 2);
    reset_s_record();
    cause = run_at_priv(&b_read_mstatus, PRIV_S);
    all_ok &= report("E delegated-illegal-from-S", cause, 9u);
    all_ok &= report("E scause", g_s_cause, 2u);
    all_ok &= report("E s-spp", g_s_spp, 1u);
    csr_write(medeleg, 0);

    /* F: TSR traps SRET in S. In M the same SRET returns to U. */
    csr_set(mstatus, 1ul << 22); /* TSR */
    reset_s_record();
    csr_clear(sstatus, 1u << 8);
    csr_write_ptr(sepc, frost_code_here(&b_ecall));
    cause = run_at_priv(&b_sret, PRIV_S);
    all_ok &= report("F tsr-traps-sret", cause, 2u);
    cause = run_at_priv(&b_sret, PRIV_M);
    all_ok &= report("F tsr-allows-sret-in-M", cause, 8u);
    csr_clear(mstatus, 1ul << 22);

    /* G: TVM traps satp reads in S; without TVM the read succeeds. */
    csr_set(mstatus, 1ul << 20); /* TVM */
    cause = run_at_priv(&b_read_satp, PRIV_S);
    all_ok &= report("G tvm-traps-satp", cause, 2u);
    cause = run_at_priv(&b_read_satp, PRIV_M);
    all_ok &= report("G tvm-allows-satp-in-M", cause, 11u);
    csr_clear(mstatus, 1ul << 20);
    cause = run_at_priv(&b_read_satp, PRIV_S);
    all_ok &= report("G satp-readable-in-S", cause, 9u);

    /* H: TVM gates SFENCE.VMA; without TVM it completes in S. */
    csr_set(mstatus, 1ul << 20);
    cause = run_at_priv(&b_sfence_vma, PRIV_S);
    all_ok &= report("H tvm-traps-sfence", cause, 2u);
    cause = run_at_priv(&b_sfence_vma, PRIV_M);
    all_ok &= report("H tvm-allows-sfence-in-M", cause, 11u);
    csr_clear(mstatus, 1ul << 20);
    cause = run_at_priv(&b_sfence_vma, PRIV_S);
    all_ok &= report("H sfence-completes-in-S", cause, 9u);

    /* I: SFENCE.VMA in U is illegal. */
    cause = run_at_priv(&b_sfence_vma, PRIV_U);
    all_ok &= report("I sfence-illegal-in-U", cause, 2u);

    /* FENCE.I completes in S and U with TVM set. */
    csr_set(mstatus, 1ul << 20);
    cause = run_at_priv(&b_fence_i, PRIV_S);
    all_ok &= report("fence.i-completes-in-S", cause, 9u);
    cause = run_at_priv(&b_fence_i, PRIV_U);
    all_ok &= report("fence.i-completes-in-U", cause, 8u);
    csr_clear(mstatus, 1ul << 20);

    /* J: WFI in U is illegal (matches the pinned Spike). */
    cause = run_at_priv(&b_wfi, PRIV_U);
    all_ok &= report("J wfi-illegal-in-U", cause, 2u);

    /* K: FROST always traps WFI with TW in S, even with a pending SSIP.
     * In M the delegated source wakes WFI without taking an interrupt. */
    csr_set(mstatus, 1ul << 21); /* TW */
    cause = run_at_priv(&b_wfi, PRIV_S);
    all_ok &= report("K tw-traps-wfi-in-S", cause, 2u);
    csr_set(mip, 1u << 1);
    cause = run_at_priv(&b_wfi, PRIV_S);
    all_ok &= report("K tw-traps-with-ssip-in-S", cause, 2u);
    csr_set(mideleg, 1u << 1);
    csr_set(mie, 1u << 1);
    csr_set(mip, 1u << 1); /* The M trap handler clears SSIP on each exit. */
    cause = run_at_priv(&b_wfi, PRIV_M);
    all_ok &= report("K tw-allows-delegated-wake-in-M", cause, 11u);
    csr_clear(mie, 1u << 1);
    csr_clear(mideleg, 1u << 1);
    csr_clear(mstatus, 1ul << 21);
    csr_set(mip, 1u << 1); /* SSIP pending (disabled: mie.SSIE=0) wakes WFI */
    cause = run_at_priv(&b_wfi, PRIV_S);
    all_ok &= report("K wfi-completes-in-S", cause, 9u);
    csr_clear(mip, 1u << 1);

    /* L: delegated supervisor timer interrupt with SRET resume. M injects
     * STIP, delegates STI, enables sie.STIE and sstatus.SIE, then enters S:
     * the S handler records scause=INT|5, clears sie.STIE, SRETs; the body's
     * wfi completes (STIP still pending) and the ecall ends the case. */
    csr_write(mideleg, 1u << 5);
    csr_set(mie, 1u << 5);     /* sie.STIE (shared storage) */
    csr_set(sstatus, 1u << 1); /* sstatus.SIE */
    csr_set(mip, 1u << 5);     /* inject STIP */
    reset_s_record();
    g_s_resume = 1;
    cause = run_at_priv(&b_wfi_then_ecall, PRIV_S);
    all_ok &= report("L delegated-sti-ends", cause, 9u);
    all_ok &= report("L scause", g_s_cause, MCAUSE_INT_BIT | 5ul);
    all_ok &= report("L s-trap-seen", g_s_trap_seen, 1u);
    g_s_resume = 0;
    csr_clear(mip, 1u << 5);
    csr_write(mideleg, 0);
    csr_clear(sstatus, 1u << 1);

    /* L2: enter with SIE=0, then set and immediately clear it. The newly
     * eligible interrupt must still be taken (see b_sie_toggle_race). */
    csr_write(mideleg, 1u << 5);
    csr_set(mie, 1u << 5);
    csr_clear(sstatus, 1u << 1);
    csr_set(mip, 1u << 5); /* STIP pending before entry */
    reset_s_record();
    g_s_resume = 1;
    cause = run_at_priv(&b_sie_toggle_race, PRIV_S);
    all_ok &= report("L2 sie-toggle-race-ends", cause, 9u);
    all_ok &= report("L2 held-tick-taken", g_s_trap_seen, 1u);
    all_ok &= report("L2 scause", g_s_cause, MCAUSE_INT_BIT | 5ul);
    g_s_resume = 0;
    csr_clear(mip, 1u << 5);
    csr_write(mideleg, 0);
    csr_clear(mie, 1u << 5);
    csr_clear(sstatus, 1u << 1);

    /* M: an undelegated SSI targets M. With MIE=1 in M-mode, injecting SSIP
     * with mie.SSIE=1 traps immediately (mcause=INT|1). The M handler clears
     * the injected bit and bounces to the continuation. */
    csr_set(mie, 1u << 1); /* mie.SSIE */
    g_cause = ~0ul;
    g_from_priv = 0xFFFFFFFFu;
    __asm__ volatile("PTR_LA t0, 1f\n"
                     "csrw mscratch, t0\n"
                     "li   t0, 0x2\n"
                     "csrs mip, t0\n"       /* inject SSIP */
                     "csrsi mstatus, 0x8\n" /* MIE = 1 */
                     /* Leave time for the registered interrupt take before MIE drops. */
                     "nop\n nop\n nop\n nop\n nop\n nop\n nop\n nop\n"
                     "nop\n nop\n nop\n nop\n nop\n nop\n nop\n nop\n"
                     "nop\n nop\n nop\n nop\n nop\n nop\n nop\n nop\n"
                     "nop\n nop\n nop\n nop\n nop\n nop\n nop\n nop\n"
                     "1:\n"
                     "csrci mstatus, 0x8\n" ::
                         : "t0", "t1", "t2", "t3", "memory");
    all_ok &= report("M undelegated-ssi-to-M", g_cause, MCAUSE_INT_BIT | 1ul);
    csr_clear(mie, 1u << 1);

    /* N: machine timer preempts S-mode with MIE=0 (M-target interrupts always
     * fire below M); from-priv records S. */
    (void) disable_interrupts();
    csr_clear(mstatus, MSTATUS_MPIE);
    enable_timer_interrupt();
    set_timer_cmp(rdmtime() + 300);
    cause = run_at_priv(&b_spin, PRIV_S);
    all_ok &= report("N mti-preempts-S", cause, MCAUSE_INT_BIT | 7ul);
    all_ok &= report("N from-priv", g_from_priv, 1u);
    disable_timer_interrupt();

    /* O: sstatus is a strict view (M fields invisible) and SUM/MXR
     * round-trip through it. The MRET in run_at_priv sets MPIE, so an M-only
     * field is nonzero while the S body reads sstatus. That MRET also sets
     * MPP to U, so the S read cannot see MPP leak. The M-mode read sets MIE,
     * MPIE and MPP = M itself, with mie cleared so MIE=1 takes no interrupt. */
    reset_s_record();
    cause = run_at_priv(&b_capture_views, PRIV_S);
    all_ok &= report("O view-case-ends", cause, 9u);
    all_ok &= report(
        "O sstatus-m-fields-zero", g_seen_sstatus & ((1ul << 3) | (1ul << 7) | (3ul << 11)), 0ul);
    {
        unsigned long saved_mstatus = csr_read(mstatus);
        unsigned long saved_mie = csr_read(mie);
        csr_write(mie, 0);
        csr_set(mstatus, MSTATUS_MIE | MSTATUS_MPP | MSTATUS_MPIE);
        unsigned long seen_from_m = csr_read(sstatus);
        csr_write(mstatus, saved_mstatus);
        csr_write(mie, saved_mie);
        all_ok &= report("O sstatus-m-fields-zero-from-M",
                         seen_from_m & ((1ul << 3) | (1ul << 7) | (3ul << 11)),
                         0ul);
    }
    reset_s_record();
    cause = run_at_priv(&b_poke_sum_mxr, PRIV_S);
    all_ok &= report("O sum-mxr-roundtrip-ends", cause, 9u);
    all_ok &= report("O sum-mxr-roundtrip", g_seen_sum_mxr, 0xC0000ul);

    /* P: sie/sip visibility follows mideleg. Undelegated: mie.SSIE=1 is
     * invisible through sie, and S cannot set sie.SSIE/sip.SSIP. Delegated:
     * both become visible and S-writable. */
    csr_write(mideleg, 0);
    csr_set(mie, 1u << 1); /* mie.SSIE=1, but not delegated */
    reset_s_record();
    cause = run_at_priv(&b_capture_views, PRIV_S);
    all_ok &= report("P undelegated-sie-invisible", g_seen_sie & 0x2ul, 0ul);
    reset_s_record();
    cause = run_at_priv(&b_poke_sie_sip, PRIV_S);
    all_ok &= report("P undelegated-sie-unwritable", g_seen_sie_after & 0x2ul, 0ul);
    all_ok &= report("P undelegated-sip-unwritable", g_seen_sip_after & 0x2ul, 0ul);
    csr_clear(mie, 1u << 1);
    csr_write(mideleg, 1u << 1); /* delegate SSI */
    reset_s_record();
    cause = run_at_priv(&b_poke_sie_sip, PRIV_S);
    all_ok &= report("P delegated-sie-writable", g_seen_sie_after & 0x2ul, 0x2ul);
    all_ok &= report("P delegated-sip-writable", g_seen_sip_after & 0x2ul, 0x2ul);
    csr_write(mideleg, 0);
    csr_clear(mie, 1u << 1); /* drop the S-side sie.SSIE write-through */

    /* Q: scounteren chain. U needs mcounteren AND scounteren; S needs
     * mcounteren only. */
    csr_write(mcounteren, 0x7u);
    csr_write(scounteren, 0x0u);
    cause = run_at_priv(&b_read_cycle, PRIV_U);
    all_ok &= report("Q u-gated-by-scounteren", cause, 2u);
    cause = run_at_priv(&b_read_cycle, PRIV_S);
    all_ok &= report("Q s-ignores-scounteren", cause, 9u);
    csr_write(scounteren, 0x7u);
    cause = run_at_priv(&b_read_cycle, PRIV_U);
    all_ok &= report("Q u-allowed-when-both", cause, 8u);
    csr_write(mcounteren, 0x0u);
    cause = run_at_priv(&b_read_cycle, PRIV_S);
    all_ok &= report("Q s-gated-by-mcounteren", cause, 2u);
    csr_write(mcounteren, 0x7u);

    /* R: unimplemented CSRs trap at every privilege. */
    M_CSR_PROBE("csrr %0, 0x747", hpm_val); /* mseccfg: no Smepmp */
    all_ok &= report("R unimpl-csr-from-M", g_cause, 2u);
    M_CSR_PROBE("csrr %0, 0xB01", hpm_val); /* below mhpmcounter3 */
    all_ok &= report("R unimpl-0xB01-from-M", g_cause, 2u);
    M_CSR_PROBE("csrr %0, 0x322", hpm_val); /* below mhpmevent3 */
    all_ok &= report("R unimpl-0x322-from-M", g_cause, 2u);
    M_CSR_PROBE("csrr %0, 0xB20", hpm_val); /* above mhpmcounter31 */
    all_ok &= report("R unimpl-0xB20-from-M", g_cause, 2u);
    M_CSR_PROBE("csrr %0, 0xC03", hpm_val); /* Implemented user alias, readable in M. */
    all_ok &= report("R hpmcounter3-from-M", g_cause, ~0ul);
    M_CSR_PROBE("csrr %0, 0xC1F", hpm_val); /* Zero-only user alias, readable in M. */
    all_ok &= report("R hpmcounter31-from-M", g_cause, ~0ul);
    all_ok &= report("R hpmcounter31-zero", hpm_val, 0);
    M_CSR_PROBE("csrw 0xC1F, t1", hpm_val); /* Read-only user alias traps on write. */
    all_ok &= report("R hpmcounter31-write-from-M", g_cause, 2u);
    M_CSR_PROBE("csrr %0, 0xC9F", hpm_val); /* hpmcounter31h: absent on RV64 */
    all_ok &= report("R unimpl-0xC9F-from-M", g_cause, 2u);
    cause = run_at_priv(&b_read_hpm31, PRIV_S);
    all_ok &= report("R hpmcounter31-from-S", cause, 2u);
    cause = run_at_priv(&b_read_hpm3, PRIV_S);
    all_ok &= report("R hpmcounter3-gated-from-S", cause, 2u);
    all_ok &= test_absent_trigger_csrs();

    /* R: counters 3..10 have storage and reset-disabled selectors. Machine
     * counters and selectors 11..31 read zero and ignore writes. An all-ones
     * mhpmevent3 write keeps only the Sscofpmf OF/MINH/SINH/UINH bits: the
     * event field is not 3, so it selects no event. */
    M_CSR_PROBE("csrr %0, 0xB03", hpm_val); /* mhpmcounter3 */
    all_ok &= report("R mhpmcounter3-read", hpm_val, 0);
    M_CSR_PROBE("csrr %0, 0xB1F", hpm_val); /* mhpmcounter31 */
    all_ok &= report("R mhpmcounter31-read", hpm_val, 0);
    M_CSR_PROBE("csrr %0, 0x323", hpm_val); /* mhpmevent3 */
    all_ok &= report("R mhpmevent3-read", hpm_val, 0);
    M_CSR_PROBE("csrr %0, 0x33F", hpm_val); /* mhpmevent31 */
    all_ok &= report("R mhpmevent31-read", hpm_val, 0);
    M_CSR_PROBE("csrw 0xB1F, t1\n csrr %0, 0xB1F", hpm_val);
    all_ok &= report("R mhpmcounter31-write-ignored", hpm_val, 0);
    M_CSR_PROBE("csrw 0x323, t1\n csrr %0, 0x323\n csrw 0x323, zero", hpm_val);
    all_ok &= report("R mhpmevent3-all-ones-warl", hpm_val, 0xF000000000000000ul);
    M_CSR_PROBE("li t2, 1\n csrw 0xB03, t2\n csrrw %0, 0xB03, zero", hpm_val);
    all_ok &= report("R mhpmcounter3-opensbi-probe", hpm_val, 1);
    cause = run_at_priv(&b_read_mhpm3, PRIV_S);
    all_ok &= report("R mhpmcounter3-from-S", cause, 2u);

    /* S: WARL masks and the MPP reserved-encoding fold. */
    csr_write(medeleg, ~0ul);
#if defined(__CHERI_PURE_CAPABILITY__) || defined(FROST_RVY_DESIGN)
    /* RVY also makes the CHERI exception causes 32 to 36 delegable. */
    all_ok &= report("S medeleg-warl", csr_read(medeleg), 0x1F0000B3FFul);
#else
    all_ok &= report("S medeleg-warl", csr_read(medeleg), 0xB3FFul);
#endif
    csr_write(medeleg, 0);
    csr_write(mideleg, ~0ul);
    all_ok &= report("S mideleg-warl", csr_read(mideleg), 0x2222ul);
    csr_write(mideleg, 0);
    csr_clear(mstatus, 3ul << 11);
    csr_set(mstatus, 2ul << 11); /* reserved MPP=2'b10 */
    all_ok &= report("S mpp-fold", (csr_read(mstatus) >> 11) & 0x3ul, 0ul);

    /* T: delegated ebreak from U: scause=3, stval = the body's address
     * (breakpoint tval = faulting PC, steered to the S side). */
    csr_write(medeleg, 1u << 3);
    reset_s_record();
    cause = run_at_priv(&b_ebreak, PRIV_U);
    all_ok &= report("T delegated-ebreak-ends", cause, 9u);
    all_ok &= report("T scause", g_s_cause, 3u);
    all_ok &= report("T stval", g_s_tval, (unsigned long) &b_ebreak);
    all_ok &= report("T sepc", g_s_epc, (unsigned long) &b_ebreak);
    csr_write(medeleg, 0);

    uart_puts(all_ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
