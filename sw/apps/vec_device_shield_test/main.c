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
 * A device access and a timer interrupt behind a full vector issue queue.
 * The timer can become pending after the device read shield clears.
 *
 * A VLMAX divide at e8/m8 runs while six dependent divides fill the vector
 * issue queue. The FIFO access and the scalar interrupt handler must both
 * retire before the first divide finishes. A four-byte branch immediately
 * after the access gives the handler a precise resume PC.
 *
 * Phase 1 does this with a device store (a FIFO0 push) and phase 2 with a
 * device read (a FIFO0 pop). FIFO0's contents show that each access happened
 * exactly once, and every element of the divides' result is checked.
 */

#include <stdint.h>

#include "mmio.h"
#include "trap.h"
#include "uart.h"

/* OP-V encodings: funct6, vm, vs2, field 19:15, funct3, vd */
#define OPV(f6, vm, vs2, f15, f3, vd)                                                              \
    ((((f6) << 26) | ((vm) << 25) | ((vs2) << 20) | ((f15) << 15) | ((f3) << 12) | ((vd) << 7) |   \
      0x57))
#define S_(x) #x
#define S(x) S_(x)
/* vdivu.vv v24, vs2, v16 */
#define VDIVU_V24(vs2) OPV(0x20, 1, vs2, 16, 2, 24)
/* Unit-stride vle8.v vd, (a0) and vse8.v vs3, (a0) */
#define VLE8_A0(vd) (0x02000007u | (10u << 15) | ((vd) << 7))
#define VSE8_A0(vs3) (0x02000027u | (10u << 15) | ((vs3) << 7))

#define MSTATUS_VS (3ul << 9)
#define CAUSE_MTI ((1ul << 63) | 7ul)
/* Allow the hot queue-fill and FIFO sequence to retire before MTIP.
 * At VLEN >= 128 the divider dispatches at least 128 elements, one per
 * cycle at most, after the timer write. */
#define ARM_DELAY 112
#define SPIN_LIMIT 200000u
/* An e8/m8 register group holds VLEN bytes; VLEN is at most 512. */
#define MAX_ELEMS 512u

static uint8_t g_dividend[MAX_ELEMS];
static uint8_t g_divisor[MAX_ELEMS];
static uint8_t g_quotient[MAX_ELEMS];

static volatile uint32_t g_taken;
static volatile unsigned long g_cause;
static volatile unsigned long g_mepc;
static unsigned g_failures;

/* The interruptible loops after the device store and the device read. */
extern char vds_store_next[];
extern char vds_load_next[];
extern char vds_warmup_ecall[];

__attribute__((interrupt("machine"), aligned(4))) static void mtrap(void)
{
    unsigned long cause, epc;
    __asm__ volatile("csrr %0, mcause" : "=r"(cause));
    __asm__ volatile("csrr %0, mepc" : "=r"(epc));
    if (cause == 11ul && epc == (unsigned long) vds_warmup_ecall) {
        __asm__ volatile("csrw mepc, %0" : : "r"(epc + 4ul));
        return;
    }
    if (epc == (unsigned long) vds_store_next || epc == (unsigned long) vds_load_next)
        __asm__ volatile("csrw mepc, %0" : : "r"(epc + 4ul));
    g_cause = cause;
    g_mepc = epc;
    g_taken = g_taken + 1u;
    MTIMECMP_HI = 0xFFFFFFFFu; /* disarm */
    if ((long) cause >= 0) {
        uart_printf("unexpected exception cause=%lu mepc=0x%lx\r\n<<FAIL>>\r\n", cause, epc);
        for (;;) {
        }
    }
}

static void check(const char *what, unsigned long got, unsigned long want)
{
    if (got != want) {
        g_failures++;
        uart_printf("FAIL %s: got 0x%lx want 0x%lx\r\n", what, got, want);
    }
}

static unsigned long setvl_e8m8(void)
{
    unsigned long vl;
    __asm__ volatile(".insn i 0x57, 7, %0, x0, 3" /* vsetvli vl, x0, e8, m8, tu, mu */
                     : "=r"(vl)
                     :
                     : "memory");
    return vl;
}

static void load_operands(void)
{
    register uint8_t *a0 __asm__("a0") = g_dividend;
    __asm__ volatile(".word " S(VLE8_A0(8))::"r"(a0) : "memory");
    a0 = g_divisor;
    __asm__ volatile(".word " S(VLE8_A0(16))::"r"(a0) : "memory");
}

/* Waits for every divide: the store reads their destination group. */
static void store_quotient(void)
{
    register uint8_t *a0 __asm__("a0") = g_quotient;
    __asm__ volatile(".word " S(VSE8_A0(24))::"r"(a0) : "memory");
}

__attribute__((noinline)) static void prepare_timer(void)
{
    /* Drain operand loads and fetch the trap entry before starting the
     * timed section. The warm-up exception leaves the IRQ record alone. */
    __asm__ volatile("fence iorw, iorw\n"
                     "vds_warmup_ecall: ecall"
                     :
                     :
                     : "memory");
    g_taken = 0u;
    g_cause = 0ul;
    g_mepc = 0ul;
    MTIMECMP_HI = 0xFFFFFFFFu;
    enable_timer_interrupt();
    enable_interrupts();
}

static void wait_for_interrupt(void)
{
    for (unsigned i = 0; i < SPIN_LIMIT && g_taken == 0u; i++) {
    }
    disable_interrupts();
    disable_timer_interrupt();
}

/* The first divide reads v8. Each queued divide reads its predecessor's
 * quotient from v24. With tu, the e8/mf8 divides preserve the other bytes. */
#ifndef VDS_LONG_DIVIDES
#define VDS_LONG_DIVIDES 1
#endif
#if VDS_LONG_DIVIDES == 7
#define SHORT_CONFIG ""
#else
#define SHORT_CONFIG ".insn i 0x57, 7, t0, x0, 5\n"
#endif
#define THREE_DIVIDES ".rept 3\n.word " S(VDIVU_V24(24)) "\n.endr\n"

/* The entry jump fetches the second 32-byte instruction line before rdtime
 * starts the window. The branch there runs twice: first to the timer setup,
 * then through the last three divides and the FIFO access. The compare
 * store writes both halves, so the deadline also works across a low-word wrap. */
// clang-format off
#define FIFO_WINDOW(access, next, insn)                                       \
    ".option push\n.option norvc\n"                                           \
    "li t1, 0\n"                                                              \
    "j 2f\n"                                                                  \
    "1: li t1, 1\n"                                                           \
    ".balign 32\n"                                                            \
    "rdtime t0\n"                                                             \
    "addi t0, t0, " S(ARM_DELAY) "\n"                                         \
    "sd t0, 0(%[compare])\n"                                                  \
    ".word " S(VDIVU_V24(8)) "\n"                                             \
    SHORT_CONFIG THREE_DIVIDES                                                \
    ".balign 32\n"                                                            \
    "2: beqz t1, 1b\n"                                                        \
    THREE_DIVIDES                                                             \
    #access ": " insn "\n"                                                    \
    ".globl " #next "\n"                                                      \
    #next ": j " #next "\n"                                                   \
    ".option pop\n"
// clang-format on

__attribute__((noinline)) static void divides_then_store(uint32_t value)
{
    register volatile void *a1 __asm__("a1") = &FIFO0;
    register uint32_t a2 __asm__("a2") = value;
    __asm__ volatile(FIFO_WINDOW(vds_store_access, vds_store_next, "sw a2, 0(a1)")
                     :
                     : "r"(a1), "r"(a2), [compare] "r"(&MTIMECMP_LO)
                     : "t0", "t1", "memory");
}

__attribute__((noinline)) static uint32_t divides_then_load(void)
{
    register volatile void *a1 __asm__("a1") = &FIFO0;
    register uint32_t a2 __asm__("a2");
    __asm__ volatile(FIFO_WINDOW(vds_load_access, vds_load_next, "lw a2, 0(a1)")
                     : "=r"(a2)
                     : "r"(a1), [compare] "r"(&MTIMECMP_LO)
                     : "t0", "t1", "memory");
    return a2;
}

static void check_quotient(unsigned long vl, const char *phase)
{
    setvl_e8m8();
    store_quotient();
    unsigned bad = 0;
    for (unsigned long i = 0; i < vl; i++) {
        unsigned want = g_dividend[i] / g_divisor[i];
        if (VDS_LONG_DIVIDES == 7 || i < vl / 64)
            for (unsigned j = 0; j < 6; j++)
                want /= g_divisor[i];
        if (g_quotient[i] != want)
            bad++;
    }
    if (bad != 0u) {
        g_failures++;
        uart_printf("FAIL %s: %u wrong quotient elements of %lu\r\n", phase, bad, vl);
    }
}

int main(void)
{
    set_trap_handler(&mtrap);
    __asm__ volatile("csrs mstatus, %0" : : "r"(MSTATUS_VS));
    while (FIFO0 != 0u) {
    }

    uint64_t seed = 0x9e3779b97f4a7c15ull;
    for (unsigned i = 0; i < MAX_ELEMS; i++) {
        seed = seed * 6364136223846793005ull + 1442695040888963407ull;
        g_dividend[i] = (uint8_t) (seed >> 56);
        g_divisor[i] = (uint8_t) (1u + ((seed >> 40) % 255u));
    }
    /* Byte zero distinguishes every step, from 255 / 2 through 255 / 128. */
    g_dividend[0] = 255;
    g_divisor[0] = 2;
#ifndef VEC_VLEN
    unsigned long vlenb;
    __asm__ volatile("csrr %0, 0xC22" : "=r"(vlenb));
    unsigned long vl = vlenb * 8;
#else
    unsigned long vl = VEC_VLEN;
#endif
    if (!vl || vl > MAX_ELEMS) {
        uart_puts("invalid VLEN\r\n<<FAIL>>\r\n");
        for (;;) {
        }
    }
    check("store phase vl", setvl_e8m8(), vl);
    load_operands();

    /* Phase 1: a device store waits behind the divides. */
    prepare_timer();
    divides_then_store(0xA1u);
    wait_for_interrupt();
    check("store phase interrupts taken", g_taken, 1u);
    check("store phase mcause", g_cause, CAUSE_MTI);
    check("store phase mepc", g_mepc, (unsigned long) vds_store_next);
    check("store phase FIFO0 first pop", FIFO0, 0xA1u);
    check("store phase FIFO0 second pop", FIFO0, 0u);
    check_quotient(vl, "store phase");

    /* Phase 2: a device read waits behind the divides. */
    FIFO0 = 0xB1u;
    FIFO0 = 0xB2u;
    check("load phase vl", setvl_e8m8(), vl);
    load_operands();
    prepare_timer();
    uint32_t popped = divides_then_load();
    wait_for_interrupt();
    check("load phase interrupts taken", g_taken, 1u);
    check("load phase mcause", g_cause, CAUSE_MTI);
    check("load phase mepc", g_mepc, (unsigned long) vds_load_next);
    check("load phase popped value", popped, 0xB1u);
    check("load phase FIFO0 next pop", FIFO0, 0xB2u);
    check("load phase FIFO0 last pop", FIFO0, 0u);
    check_quotient(vl, "load phase");

    uart_printf("\r\nvl=%lu failures=%u\r\n", vl, g_failures);
    uart_puts(g_failures == 0u ? "<<PASS>>\r\n" : "<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
