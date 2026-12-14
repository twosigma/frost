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
 * SiFive CLINT alias directed test.
 *
 * FROST exposes a sifive,clint0-compatible window at 0x4001_0000 (msip @ +0,
 * mtimecmp @ +0x4000, mtime @ +0xBFF8) that aliases the native FROST timer
 * registers, so a stock Linux CLINT driver can deliver the timer tick. This
 * test checks the alias three ways:
 *   1. writes through the CLINT addresses are observable at the native timer
 *      addresses (same physical registers);
 *   2. two advancing CLINT mtime reads fall between native samples;
 *   3. a machine timer interrupt armed through the CLINT window fires
 *      at or after the deadline with mcause = 0x8000_0000_0000_0007.
 */

#include <stdint.h>

/* SiFive CLINT alias window. */
#define CLINT_MSIP (*(volatile uint32_t *) 0x40010000u)
#define CLINT_MTIMECMP_LO (*(volatile uint32_t *) 0x40014000u)
#define CLINT_MTIMECMP_HI (*(volatile uint32_t *) 0x40014004u)
#define CLINT_MTIME_LO (*(volatile uint32_t *) 0x4001BFF8u)
#define CLINT_MTIME_HI (*(volatile uint32_t *) 0x4001BFFCu)

/* Native FROST timer registers (the aliased physical registers). */
#define NAT_MTIMECMP_LO (*(volatile uint32_t *) 0x40000018u)
#define NAT_MTIMECMP_HI (*(volatile uint32_t *) 0x4000001Cu)
#define NAT_MSIP (*(volatile uint32_t *) 0x40000020u)
#define NAT_MTIME_LO (*(volatile uint32_t *) 0x40000010u)
#define NAT_MTIME_HI (*(volatile uint32_t *) 0x40000014u)

/* Retry if the low word wrapped between the two high reads. */
static uint64_t read_mtime(int clint)
{
    uint32_t hi, lo;
    do {
        hi = clint ? CLINT_MTIME_HI : NAT_MTIME_HI;
        lo = clint ? CLINT_MTIME_LO : NAT_MTIME_LO;
    } while (hi != (clint ? CLINT_MTIME_HI : NAT_MTIME_HI));
    return ((uint64_t) hi << 32) | lo;
}

/* Native UART for the PASS/FAIL marker. */
#define UTX (*(volatile uint32_t *) 0x40000000u)
#define UTX_ST (*(volatile uint32_t *) 0x40000028u)
static void putc_(char c)
{
    while (!(UTX_ST & 1u)) {
    }
    UTX = (uint8_t) c;
}
static void puts_(const char *s)
{
    while (*s)
        putc_(*s++);
}

static volatile unsigned long g_cause;
static volatile uint64_t g_irq_time;

/* Machine trap handler. GCC's "interrupt" attribute emits the register
 * save/restore and MRET, so mtvec can point straight at it. */
__attribute__((interrupt("machine"), aligned(4))) static void mtrap(void)
{
    g_irq_time = read_mtime(0);
    unsigned long mc;
    __asm__ volatile("csrr %0, mcause" : "=r"(mc));
    g_cause = mc;
    /* Ack: push the compare (through the CLINT alias) to max so it cannot
     * refire. */
    CLINT_MTIMECMP_HI = 0xFFFFFFFFu;
    CLINT_MTIMECMP_LO = 0xFFFFFFFFu;
}

static void put_hex_(unsigned long v, int nibbles)
{
    static const char hex[] = "0123456789ABCDEF";
    for (int i = (nibbles - 1) * 4; i >= 0; i -= 4)
        putc_(hex[(v >> i) & 0xFu]);
}

int main(void)
{
    unsigned bad = 0; /* one bit per failed check, printed on failure */

    __asm__ volatile("csrw mtvec, %0" ::"r"(&mtrap)); /* direct mode */

    /* 1a. mtimecmp written via CLINT is visible at the native address. */
    CLINT_MTIMECMP_LO = 0x12345678u;
    CLINT_MTIMECMP_HI = 0x9ABCDEF0u;
    bad |= (NAT_MTIMECMP_LO == 0x12345678u) ? 0u : (1u << 0);
    bad |= (NAT_MTIMECMP_HI == 0x9ABCDEF0u) ? 0u : (1u << 1);

    /* 1b. msip written via CLINT is visible at the native address. */
    CLINT_MSIP = 1u;
    bad |= ((NAT_MSIP & 1u) == 1u) ? 0u : (1u << 2);
    CLINT_MSIP = 0u;
    bad |= ((NAT_MSIP & 1u) == 0u) ? 0u : (1u << 3);

    /* 1c. CLINT mtime and native mtime read the same advancing counter. */
    uint64_t first = 0, sample = 0;
    for (int i = 0; i < 2; i++) {
        uint64_t before = read_mtime(0);
        sample = read_mtime(1);
        uint64_t after = read_mtime(0);
        /* Subtract before comparing so a wrap inside the interval is valid. */
        if (sample - before > after - before)
            bad |= 1u << 4;
        if (i == 0) {
            first = sample;
            for (int delay = 0; delay < 64; delay++)
                __asm__ volatile("nop");
        }
    }
    if (sample == first || sample - first >= (1ull << 63))
        bad |= 1u << 6;

    /* 2. A machine timer interrupt set up entirely through the CLINT window. */
    g_cause = 0u;
    uint64_t deadline = sample + 1000u;
    CLINT_MTIMECMP_HI = 0xFFFFFFFFu; /* block premature fire */
    CLINT_MTIMECMP_LO = (uint32_t) deadline;
    CLINT_MTIMECMP_HI = (uint32_t) (deadline >> 32);
    if (read_mtime(0) - sample >= 1000u)
        bad |= 1u << 7;                              /* deadline must still be in the future */
    __asm__ volatile("csrs mie, %0" ::"r"(0x80));    /* MTIE */
    __asm__ volatile("csrs mstatus, %0" ::"r"(0x8)); /* MIE */
    for (volatile int i = 0; i < 1000000 && g_cause == 0u; i++) {
    }
    bad |= (g_cause == ((1ul << 63) | 7u)) ? 0u : (1u << 5); /* MTI at XLEN-1 */
    if (g_irq_time - deadline >= (1ull << 63))
        bad |= 1u << 7;

    if (bad == 0u) {
        puts_("\r\n<<PASS>>\r\n");
    } else {
        puts_("\r\nbad=0x");
        put_hex_(bad, 2);
        puts_(" cause=0x");
        put_hex_(g_cause, 16);
        puts_("\r\n<<FAIL>>\r\n");
    }
    for (;;) {
    }
    return 0;
}
