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

/* Indirect CSR legality, write intent, aliases and major-interrupt priority. */
#include "imsic.h"
#include "pointer.h"
#include "ptr_asm.h"
#include "trap.h"
#include "uart.h"

static volatile unsigned long illegal_count, illegal_pc, unexpected_count;
static volatile unsigned long ecall_count, ecall_pc, ecall_cause;
static unsigned long expected_illegals, expected_ecalls;
#define POISON 0xbadc0ffee1234567ul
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
        "PTR_FRAME -4\n PTR_SAVE t0, 0, sp\n PTR_SAVE t1, 1, sp\n PTR_SAVE t2, 2, sp\n"
        "csrr t0, mcause\n li t1, 2\n bne t0, t1, 2f\n"
        "PTR_LA_DATA t1, illegal_count\n ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "csrr t0, mepc\n PTR_LA_DATA t1, illegal_pc\n sd t0, 0(t1)\n PTR_ADDI t0, t0, 4\n"
        "csrw mepc, t0\n j 4f\n"
        "2: li t1, 8\n beq t0, t1, 3f\n li t1, 9\n beq t0, t1, 3f\n"
        "PTR_LA_DATA t1, unexpected_count\n ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "3: PTR_LA_DATA t1, ecall_cause\n sd t0, 0(t1)\n csrr t0, mepc\n"
        "PTR_LA_DATA t1, ecall_pc\n sd t0, 0(t1)\n PTR_LA_DATA t1, ecall_count\n"
        "ld t2, 0(t1)\n addi t2, t2, 1\n sd t2, 0(t1)\n"
        "csrr t0, mscratch\n csrw mepc, t0\n li t0, 0x1800\n csrs mstatus, t0\n"
        "4: PTR_RESTORE t0, 0, sp\n PTR_RESTORE t1, 1, sp\n PTR_RESTORE t2, 2, sp\n"
        "PTR_FRAME 4\n mret\n");
}

/* Check one instruction per transition. A second fault cannot compensate for
 * a missed one, and even a correct cause must be attributed to this PC. */
static void fault_result(unsigned long before, unsigned long pc, int fault, unsigned long rd)
{
    expected_illegals += fault;
    check("fault count", illegal_count - before, fault);
    if (fault) {
        check("fault PC", illegal_pc, pc);
        check("fault preserves rd", rd, POISON);
    }
}

typedef void (*probe_t)(void);
static void at_priv(probe_t fn, unsigned long mpp, int fault)
{
    unsigned long before = illegal_count, calls = ecall_count, rd = POISON;
    __asm__ volatile("PTR_LA t0, 1f\n csrw mscratch, t0\n li t0, 0x1888\n csrc mstatus, t0\n"
                     "csrs mstatus, %2\n csrw mepc, %1\n mv t0, %0\n mret\n 1: mv %0, t0\n"
                     : "+r"(rd)
                     : PTR_ASM_REG(frost_code_here(fn)), "r"(mpp)
                     : "t0", "t1", "t2", "memory");
    fault_result(before, (unsigned long) fn, fault, rd);
    expected_ecalls++;
    check("ECALL count", ecall_count - calls, 1);
    check("ECALL privilege", ecall_cause, mpp ? 9 : 8);
    check("ECALL PC", ecall_pc, (unsigned long) fn + 4);
}

#define PROBE(csr)                                                                                 \
    __attribute__((naked)) static void read_##csr(void)                                            \
    {                                                                                              \
        __asm__ volatile("csrr t0, " #csr "\n ecall\n");                                           \
    }
PROBE(0x350)
PROBE(0x351)
PROBE(0x35c)
PROBE(0xfb0)
PROBE(0x308)
PROBE(0x309)
PROBE(0x150)
PROBE(0x151)
PROBE(0x15c)
PROBE(0xdb0)

/* The early-clobber PC register cannot overwrite the poisoned destination. */
#define ACCESS(instruction, fault)                                                                 \
    ({                                                                                             \
        unsigned long before = illegal_count, pc, rd = POISON;                                     \
        __asm__ volatile("PTR_LA %0, 1f\n 1: " instruction : "=&r"(pc), "+r"(rd) : : "memory");    \
        fault_result(before, pc, (fault), rd);                                                     \
        rd;                                                                                        \
    })
#define READ_CSR(csr, fault) ACCESS("csrr %1, " #csr, fault)
/* Exercise the original write-only form too. Its rd=x0 suppresses the
 * implicit CSR read, so check it independently of the swap. */
#define WRITE_ZERO(csr, fault)                                                                     \
    do {                                                                                           \
        ACCESS("csrw " #csr ", x0", fault);                                                        \
        ACCESS("csrrw %1, " #csr ", x0", fault);                                                   \
    } while (0)

static int legal(unsigned int sel)
{
    return (sel >= 0x30 && sel < 0x40 && !(sel & 1)) || (sel >= 0x70 && sel < 0x80) ||
           (sel >= 0x80 && sel < 0x100 && !(sel & 1));
}
static unsigned long expected_top(unsigned long bits)
{
    const unsigned int order[] = {11, 3, 7, 9, 1, 5};
    for (unsigned int n = 0; n < 6; n++)
        if (bits & (1ul << order[n]))
            return (order[n] << 16) | 1;
    return 0;
}
static unsigned long spread(unsigned int bits)
{
    const unsigned int ids[] = {11, 3, 7, 9, 1, 5};
    unsigned long value = 0;
    for (unsigned int n = 0; n < 6; n++)
        if (bits & (1u << n))
            value |= 1ul << ids[n];
    return value;
}
int main(void)
{
    csr_write(0x30c, 0x1c00000000000000ul);
    csr_write(mie, 0ul);
    csr_write_ptr(mtvec, frost_code_here(handler));
    csr_write(medeleg, 0ul);
    csr_write(mideleg, 0ul);
    for (unsigned int level = 0; level < 2; level++) {
        check("delivery reset", imsic_read(level, IMSIC_EIDELIVERY), IMSIC_APLIC_DELIVERY);
        for (unsigned int sel = 0; sel < 512; sel++) {
            imsic_select(level, sel);
            check("select readback", level ? csr_read(0x150) : csr_read(0x350), sel);
            int fault = !legal(sel);
            unsigned long value = level ? READ_CSR(0x151, fault) : READ_CSR(0x351, fault);
            if (!fault && sel != IMSIC_EIDELIVERY)
                check("reset indirect value", value, 0);
            if (level)
                WRITE_ZERO(0x151, fault);
            else
                WRITE_ZERO(0x351, fault);
            if (level)
                at_priv(read_0x151, 0x800, fault);
        }
        imsic_select(level, ~0ul);
        check("select saturates", level ? csr_read(0x150) : csr_read(0x350), 0x1ff);
        imsic_select(level, 0x200);
        check("select above range", level ? csr_read(0x150) : csr_read(0x350), 0x1ff);
        imsic_write(level, IMSIC_EIE0, ~0ul);
        check("enable identity zero", imsic_read(level, IMSIC_EIE0), ~1ul);
        imsic_write(level, IMSIC_EIP0, 0x28);
        check("first identity", imsic_top(level), 0x30003);
        check("read does not claim", imsic_top(level), 0x30003);
        unsigned long value;
        if (level)
            __asm__ volatile("csrrc %0, 0x15c, x0" : "=r"(value));
        else
            __asm__ volatile("csrrc %0, 0x35c, x0" : "=r"(value));
        check("clear x0 read", value, 0x30003);
        check("clear x0 retains", imsic_top(level), 0x30003);
        if (level)
            __asm__ volatile("li t0, 0\n csrrs %0, 0x15c, t0" : "=r"(value) : : "t0");
        else
            __asm__ volatile("li t0, 0\n csrrs %0, 0x35c, t0" : "=r"(value) : : "t0");
        check("zero-valued register claims", value, 0x30003);
        check("next identity", imsic_top(level), 0x50005);
        check("swap claims", imsic_claim(level), 0x50005);
        check("claimed empty", imsic_top(level), 0);
        imsic_write(level, IMSIC_EIP0, 0x8);
        imsic_select(level, IMSIC_EIP0);
        if (level) {
            csr_set(0x151, 0x20ul);
            csr_clear(0x151, 0x8ul);
        } else {
            csr_set(0x351, 0x20ul);
            csr_clear(0x351, 0x8ul);
        }
        check("pending RMW", imsic_read(level, IMSIC_EIP0), 0x20);
        imsic_write(level, IMSIC_EITHRESHOLD, 5);
        check("threshold excludes equal", imsic_top(level), 0);
        imsic_write(level, IMSIC_EITHRESHOLD, 6);
        check("threshold allows lower", imsic_top(level), 0x50005);
        imsic_write(level, IMSIC_EITHRESHOLD, 0);
        imsic_write(level, IMSIC_EIDELIVERY, 1);
        for (unsigned int sel = 0x30; sel < 0x40; sel += 2) {
            imsic_write(level, sel, ~0ul);
            check("major priorities zero", imsic_read(level, sel), 0);
        }
        check("word above implementation", imsic_read(level, 0x82), 0);
        imsic_write(level, 0x82, ~0ul);
        check("unimplemented word ignores write", imsic_read(level, 0x82), 0);
    }
    /* All six major classes pending. Trap delivery stays globally disabled. */
    *(volatile uint64_t *) frost_mmio(0x40014000ul, 8) = 0;
    *(volatile uint32_t *) frost_mmio(0x40010000ul, 4) = 1;
    csr_write(mip, 0x222ul);
    for (unsigned int en = 0; en < 64; en++) {
        unsigned long enables = spread(en);
        csr_write(mie, enables);
        for (unsigned int d = 0; d < 8; d++) {
            unsigned long delegation =
                ((d & 1) ? 2ul : 0) | ((d & 2) ? 32ul : 0) | ((d & 4) ? 512ul : 0);
            csr_write(mideleg, delegation);
            check("mtopi priority", csr_read(0xfb0), expected_top(enables & ~delegation));
            check("stopi priority", csr_read(0xdb0), expected_top(enables & delegation));
        }
    }
    csr_write(mie, 0ul);
    *(volatile uint64_t *) frost_mmio(0x40014000ul, 8) = ~0ul;
    *(volatile uint32_t *) frost_mmio(0x40010000ul, 4) = 0;
    csr_write(0x308, ~0ul);
    check("mvien zero", csr_read(0x308), 0);
    csr_write(0x309, 0x222ul);
    check("mvip software bits", csr_read(0x309), 0x222);
    csr_clear(0x309, 0x200ul);
    check("mvip excludes external line", csr_read(0x309), 0x22);
    check("mip includes external line", csr_read(mip) & 0x200, 0x200);

    /* Keep the IMSIC line high. rd sees it, but an update to SSIP must
     * leave the software SEIP bit in mvip alone. */
    unsigned long old;
    __asm__ volatile("csrrc %0, mip, %1" : "=r"(old) : "r"(2ul) : "memory");
    check("CSRRC reads external SEIP", old & 0x222, 0x222);
    check("CSRRC clears SSIP only", csr_read(0x309), 0x20);
    __asm__ volatile("csrrs %0, mip, %1" : "=r"(old) : "r"(2ul) : "memory");
    check("CSRRS reads external SEIP", old & 0x222, 0x220);
    check("CSRRS sets SSIP only", csr_read(0x309), 0x22);
    csr_set(mip, 0x200ul);
    csr_clear(mip, 2ul);
    check("CSRRC preserves software SEIP", csr_read(0x309), 0x220);
    check("CSRRW returns pending bits", csr_swap(mip, 0x22ul) & 0x222, 0x220);
    check("CSRRW clears software SEIP", csr_read(0x309), 0x22);
    check("external SEIP remains pending", csr_read(mip) & 0x222, 0x222);
    csr_set(0x30a, 1ul << 63);
    check("mvip STCE masks STIP", csr_read(0x309), 2);
    csr_write(0x309, 0ul);
    csr_clear(0x30a, 1ul << 63);
    check("mvip STCE write preserves dormant STIP", csr_read(0x309), 0x20);
    csr_write(0x309, 0ul);
    WRITE_ZERO(0xfb0, 1);
    WRITE_ZERO(0xdb0, 1);
    READ_CSR(0x352, 1);
    READ_CSR(0x356, 1);
    READ_CSR(0x152, 1);
    READ_CSR(0x156, 1);
    READ_CSR(0x359, 1);
    READ_CSR(0x159, 1);
    imsic_select(0, IMSIC_EIDELIVERY);
    imsic_select(1, IMSIC_EIDELIVERY);
    const probe_t probes[] = {read_0x350,
                              read_0x351,
                              read_0x35c,
                              read_0xfb0,
                              read_0x308,
                              read_0x309,
                              read_0x150,
                              read_0x151,
                              read_0x15c,
                              read_0xdb0};
    for (unsigned i = 0; i < 10; ++i) {
        at_priv(probes[i], 0x800, i < 6);
        at_priv(probes[i], 0, 1);
    }
    check("all illegal traps accounted for", illegal_count, expected_illegals);
    check("all ECALLs accounted for", ecall_count, expected_ecalls);
    check("no unexpected traps", unexpected_count, 0);
    uart_printf("IMSIC CSR checks: %u passed, %u failed\n", checks - failures, failures);
    uart_puts(failures ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
}
