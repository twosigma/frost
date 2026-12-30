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

/* State-enable masks, reset, per-register privilege gates and AIA selection. */
#include "imsic.h"
#include "trap.h"
#include "uart.h"

static volatile unsigned long illegal_count, unexpected_count, bad_tval, values[7];
static unsigned int checks, failures;
static void check(const char *name, unsigned long got, unsigned long want)
{
    checks++;
    if (got != want) {
        failures++;
        uart_printf("[FAIL] %s: got=%lx want=%lx\n", name, got, want);
    }
}

/* Illegal CSR instructions are four bytes. ECALL returns a privilege probe
 * to its M-mode continuation. All probes preserve the rest of the registers. */
__attribute__((naked, aligned(4))) static void handler(void)
{
    __asm__ volatile(
        "addi sp, sp, -32\n sd t0, 0(sp)\n sd t1, 8(sp)\n sd t2, 16(sp)\n"
        "csrr t0, mcause\n li t1, 2\n bne t0, t1, 2f\n"
        "la t1, illegal_count\n ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "csrr t0, mepc\n lhu t1, 0(t0)\n lhu t2, 2(t0)\n slli t2, t2, 16\n or t1, t1, t2\n csrr "
        "t2, mtval\n beq t1, t2, 5f\n"
        "la t1, bad_tval\n ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "5: addi t0, t0, 4\n csrw mepc, t0\n j 4f\n"
        "2: li t1, 8\n beq t0, t1, 3f\n li t1, 9\n beq t0, t1, 3f\n li t1, 11\n beq t0, t1, 3f\n"
        "la t1, unexpected_count\n ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "3: csrr t0, mscratch\n csrw mepc, t0\n li t0, 0x1800\n csrs mstatus, t0\n"
        "4: ld t0, 0(sp)\n ld t1, 8(sp)\n ld t2, 16(sp)\n addi sp, sp, 32\n mret\n");
}
static void at_priv(void (*fn)(void), unsigned long mpp)
{
    __asm__ volatile("la t0, 1f\n csrw mscratch, t0\n li t0, 0x1888\n csrc mstatus, t0\n"
                     "csrs mstatus, %1\n csrw mepc, %0\n mret\n 1:\n"
                     :
                     : "r"(fn), "r"(mpp)
                     : "t0", "t1", "t2", "memory");
}
/* Nine accesses: three pure reads and all six write-intending Zicsr forms. */
#define PROBE(name, address)                                                                       \
    __attribute__((naked)) static void name(void)                                                  \
    {                                                                                              \
        __asm__ volatile(".option push\n .option norvc\n li t1, -1\n"                              \
                         "la t2, values\n csrr t0, " #address "\n sd t0, 0(t2)\n"                  \
                         "csrrw t0, " #address ", t1\n sd t0, 8(t2)\n"                             \
                         "csrrs t0, " #address ", t1\n sd t0, 16(t2)\n"                            \
                         "csrrc t0, " #address ", t1\n sd t0, 24(t2)\n"                            \
                         "csrrwi t0, " #address ", 31\n sd t0, 32(t2)\n"                           \
                         "csrrsi t0, " #address ", 31\n sd t0, 40(t2)\n"                           \
                         "csrrci t0, " #address ", 31\n sd t0, 48(t2)\n"                           \
                         "csrrs zero, " #address ", zero\n"                                        \
                         "csrrc zero, " #address ", zero\n ecall\n .option pop\n");                \
    }

PROBE(m0, 0x30c)
PROBE(m1, 0x30d)
PROBE(m2, 0x30e)
PROBE(m3, 0x30f)
PROBE(s0, 0x10c)
PROBE(s1, 0x10d)
PROBE(s2, 0x10e)
PROBE(s3, 0x10f)
PROBE(absent0, 0x60c)
PROBE(absent1, 0x60d)
PROBE(absent2, 0x60e)
PROBE(absent3, 0x60f)
PROBE(absent4, 0x61c)
PROBE(absent5, 0x61d)
PROBE(absent6, 0x61e)
PROBE(absent7, 0x61f)
PROBE(absent8, 0x31c)
PROBE(absent9, 0x31d)
PROBE(absent10, 0x31e)
PROBE(absent11, 0x31f)
PROBE(env, 0x10a)
PROBE(sel, 0x150)
PROBE(ireg, 0x151)
PROBE(topei, 0x15c)
PROBE(topi, 0xdb0)

__attribute__((naked)) static void fp_access(void)
{
    __asm__ volatile("la t2, values\n csrr t0, fcsr\n sd t0, 0(t2)\n ecall\n");
}

#define SE (1ul << 63)
#define ENV (1ul << 62)
#define CSRIND (1ul << 60)
#define AIA (1ul << 59)
#define IMSIC (1ul << 58)
#define MASK (SE | ENV | CSRIND | AIA | IMSIC | TIDC)

#define WARL(reg, mask)                                                                            \
    do {                                                                                           \
        check("reset " #reg, csr_read(reg), 0);                                                    \
        for (unsigned int b = 0; b < 64; b++) {                                                    \
            unsigned long bit = 1ul << b;                                                          \
            csr_write(reg, ~0ul);                                                                  \
            check("ones " #reg, csr_read(reg), mask);                                              \
            csr_clear(reg, bit);                                                                   \
            check("clear " #reg, csr_read(reg), (mask) & ~bit);                                    \
            csr_write(reg, 0ul);                                                                   \
            csr_set(reg, bit);                                                                     \
            check("set " #reg, csr_read(reg), (mask) & bit);                                       \
        }                                                                                          \
        csr_write(reg, 0ul);                                                                       \
    } while (0)

static void probe(void (*fn)(void), unsigned long mode, unsigned long traps)
{
    unsigned long before = illegal_count;
    at_priv(fn, mode);
    check("CSR access traps", illegal_count - before, traps);
}

static void enable(unsigned long value)
{
    csr_write(0x30c, value);
    csr_write(0x30d, value & SE);
    csr_write(0x30e, value & SE);
    csr_write(0x30f, value & SE);
}

int main(void)
{
    const unsigned long TIDC = (csr_read(misa) & (1ul << 24)) ? 8ul : 0ul;
    csr_write(mie, 0ul);
    csr_write(mtvec, (unsigned long) handler);
    csr_write(medeleg, 0ul);
    csr_write(mideleg, 0ul);
    WARL(0x30c, MASK);
    WARL(0x30d, SE);
    WARL(0x30e, SE);
    WARL(0x30f, SE);
    WARL(0x10c, 0ul);
    if (TIDC) {
        csr_write(0x30c, TIDC);
        WARL(0x10c, TIDC);
        csr_write(0x30c, 0ul);
    }
    WARL(0x10d, 0ul);
    WARL(0x10e, 0ul);
    WARL(0x10f, 0ul);
    void (*const machines[])(void) = {m0, m1, m2, m3};
    void (*const supervisors[])(void) = {s0, s1, s2, s3};
    void (*const absent[])(void) = {absent0,
                                    absent1,
                                    absent2,
                                    absent3,
                                    absent4,
                                    absent5,
                                    absent6,
                                    absent7,
                                    absent8,
                                    absent9,
                                    absent10,
                                    absent11};
    const unsigned long modes[] = {0x1800, 0x800, 0};
    for (unsigned int mode = 0; mode < 3; mode++) {
        for (unsigned int enabled = 0; enabled < 2; enabled++) {
            for (unsigned int i = 0; i < 4; i++) {
                enable(enabled ? ~0ul : 0ul);
                probe(machines[i], modes[mode], mode ? 9 : 0);
                enable(enabled ? ~0ul : 0ul);
                probe(supervisors[i], modes[mode], mode == 2 || (mode == 1 && !enabled) ? 9 : 0);
                if (mode == 0 || (mode == 1 && enabled))
                    for (unsigned int n = 0; n < 7; n++) {
                        unsigned long want =
                            (i == 0 && enabled && (n == 2 || n == 3 || n == 5 || n == 6)) ? TIDC
                                                                                          : 0ul;
                        check("S stateen value", values[n], want);
                    }
            }
            for (unsigned int i = 0; i < sizeof(absent) / sizeof(absent[0]); i++)
                probe(absent[i], modes[mode], 9);
        }
    }
    /* SE1..3 act independently of SE0, and SE0 does not gate senvcfg. */
    for (unsigned int i = 0; i < 4; i++) {
        enable(0);
        switch (i) {
            case 0:
                csr_write(0x30c, SE);
                break;
            case 1:
                csr_write(0x30d, SE);
                break;
            case 2:
                csr_write(0x30e, SE);
                break;
            default:
                csr_write(0x30f, SE);
                break;
        }
        for (unsigned int j = 0; j < 4; j++)
            probe(supervisors[j], 0x800, i == j ? 0 : 9);
    }
    /* Cross every ENVCFG/CSRIND/AIA/IMSIC combination at all privileges. */
    for (unsigned int bits = 0; bits < 16; bits++) {
        unsigned long gates = ((bits & 8) ? ENV : 0) | ((bits & 4) ? CSRIND : 0) |
                              ((bits & 2) ? AIA : 0) | ((bits & 1) ? IMSIC : 0);
        csr_write(0x30c, gates);
        for (unsigned int mode = 0; mode < 3; mode++) {
            int user = mode == 2, supervisor = mode == 1;
            csr_write(0x10a, 0ul);
            probe(env, modes[mode], user || (supervisor && !(bits & 8)) ? 9 : 0);
            if (user || (supervisor && !(bits & 8)))
                check("denied envcfg preserves state", csr_read(0x10a), 0);
            csr_write(0x150, 0x70ul);
            probe(sel, modes[mode], user || (supervisor && !(bits & 4)) ? 9 : 0);
            if (user || (supervisor && !(bits & 4)))
                check("denied select preserves state", csr_read(0x150), 0x70);
            probe(topi, modes[mode], user || (supervisor && !(bits & 2)) ? 9 : 6);
            const unsigned int selectors[] = {
                0x30, 0x3e, 0x70, 0x72, 0x80, 0xc0, 0x31, 0x81, 0x100};
            for (unsigned int n = 0; n < sizeof(selectors) / sizeof(selectors[0]); n++) {
                unsigned int selection = selectors[n];
                csr_write(0x150, selection);
                int invalid = n >= 6;
                int gate = !(bits & 4) || (selection < 0x40 ? !(bits & 2) : !(bits & 1));
                probe(ireg, modes[mode], user || invalid || (supervisor && gate) ? 9 : 0);
            }
            imsic_write(1, IMSIC_EIE0, 0x8);
            imsic_write(1, IMSIC_EIP0, 0x8);
            int blocked = user || (supervisor && !(bits & 1));
            probe(topei, modes[mode], blocked ? 9 : 0);
            check("denied claim preserves pending", imsic_read(1, IMSIC_EIP0), blocked ? 8 : 0);
            imsic_write(1, IMSIC_EIP0, 0);
            imsic_write(1, IMSIC_EIE0, 0);
        }
    }
    /* State gates leave base FP/counter access intact. FCSR is zero-only
     * because misa.F is set; FP access remains controlled by mstatus.FS. */
    enable(0);
    for (unsigned int mode = 1; mode < 3; mode++) {
        values[0] = ~0ul;
        probe(fp_access, modes[mode], 0);
        check("FP access with all stateen clear", values[0], 0);
    }
    check("unexpected traps", unexpected_count, 0);
    check("illegal instruction mtval", bad_tval, 0);
    /* The next reset run must clear every writable machine bit. */
    enable(~0ul);
    uart_printf("State-enable checks: %u passed, %u failed\n", checks - failures, failures);
    uart_puts(failures ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
}
