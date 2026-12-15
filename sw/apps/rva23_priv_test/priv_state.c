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

/* Observations for cocotb_tests/priv_state.py. The DDR link leaves the
 * bottom of low RAM free. Publish the length only after the final probe. */
#include <stdint.h>

#include "csr.h"
#include "imsic.h"
#include "uart.h"

#define SIGNATURE ((volatile unsigned long *) 0x18000UL)
#define SE (1UL << 63U)
#define ENV (1UL << 62U)
#define IND (1UL << 60U)
#define AIA (1UL << 59U)
#define IMSIC (1UL << 58U)
#define S_MODE (1UL << 11U)
#define SEIP (1UL << 9U)
#define MEIP (1UL << 11U)

static unsigned int length;
static void emit(unsigned long value)
{
    SIGNATURE[++length] = value;
}

static volatile unsigned long traps, cause, tval, pc, spp, exit_cause, exit_pc;
static volatile unsigned long irqs, irq_cause, irq_status, irq_top, claim;

__attribute__((noreturn)) static void unexpected(unsigned long code, unsigned long epc)
{
    uart_printf("Unexpected trap cause=%lx epc=%lx\n<<FAIL>>\n", code, epc);
    for (;;) {
    }
}

__attribute__((interrupt("machine"), aligned(4))) static void machine(void)
{
    unsigned long code = csr_read(mcause);
    if (code == (MCAUSE_INTERRUPT_BIT | 11U)) {
        irq_cause = code;
        irq_status = csr_read(mstatus) & 0x1888U;
        irq_top = csr_read(0xfb0);
        claim = imsic_claim(0);
        irqs++;
    } else if (code == 8 || code == 9) {
        exit_cause = code;
        exit_pc = csr_read(mepc);
        csr_write(mepc, csr_read(mscratch));
        csr_set(mstatus, MSTATUS_MPP);
    } else {
        unexpected(code, csr_read(mepc));
    }
}

__attribute__((interrupt("supervisor"), aligned(4))) static void supervisor(void)
{
    unsigned long code = csr_read(scause);
    if (code == (MCAUSE_INTERRUPT_BIT | 9U)) {
        irq_cause = code;
        irq_status = csr_read(sstatus) & 0x122U;
        irq_top = csr_read(0xdb0);
        claim = imsic_claim(1);
        irqs++;
    } else if (code == 2) {
        traps++;
        cause = code;
        tval = csr_read(stval);
        pc = csr_read(sepc);
        spp = (csr_read(sstatus) >> 8U) & 1U;
        csr_write(sepc, pc + 4);
    } else {
        unexpected(code, csr_read(sepc));
    }
}

/* Give the lower-mode function a normal ABI call frame. CSR probes ECALL
 * at exactly body+4. Longer S functions return to the ECALL below. */
extern unsigned long lower(unsigned long value, const void *body, unsigned long mpp);
__asm__(".text\n.balign 4\n.global lower\nlower:\n"
        "addi sp, sp, -16\nsd ra, 0(sp)\nla t0, 1f\ncsrw mscratch, t0\n"
        "li t0, 0x188a\ncsrc mstatus, t0\ncsrs mstatus, a2\n"
        "la ra, 2f\ncsrw mepc, a1\nmret\n"
        "2: ecall\nj .\n1: ld ra, 0(sp)\naddi sp, sp, 16\nret\n");

#define PROBE(name, instruction)                                                                   \
    extern char name[];                                                                            \
    __asm__(".text\n.balign 4\n.global " #name "\n" #name ":\n" instruction "\necall\nj .\n");

PROBE(envcfg, "csrrw a0, 0x10a, a0")
PROBE(select_s, "csrrw a0, 0x150, a0")
PROBE(indirect_s, "csrrw a0, 0x151, a0")
PROBE(top_s, "csrr a0, 0xdb0")
PROBE(claim_s, "csrrw a0, 0x15c, a0")
PROBE(state_s0, "csrrw a0, 0x10c, a0")
PROBE(state_s1, "csrrw a0, 0x10d, a0")
PROBE(state_s2, "csrrw a0, 0x10e, a0")
PROBE(state_s3, "csrrw a0, 0x10f, a0")
PROBE(state_m0, "csrrw a0, 0x30c, a0")
PROBE(state_m1, "csrrw a0, 0x30d, a0")
PROBE(state_m2, "csrrw a0, 0x30e, a0")
PROBE(state_m3, "csrrw a0, 0x30f, a0")

static void probe(unsigned long mode, const void *body, unsigned long value)
{
    traps = cause = tval = pc = spp = exit_cause = exit_pc = 0;
    unsigned long result = lower(value, body, mode);
    emit(traps);
    emit(cause);
    emit(tval);
    emit(traps ? pc - (uintptr_t) body : 0);
    emit(spp);
    emit(exit_cause);
    emit(exit_pc - (uintptr_t) body);
    emit(result);
}

/* Seed state in M so a denied write or claim has a visible wrong effect.
 * Select 0x30 needs CSRIND+AIA, EIE0 needs CSRIND+IMSIC. */
static void gates(unsigned long mode, unsigned long bits)
{
    csr_write(0x30c, bits);
    csr_write(0x10a, 0);
    emit(csr_read(0x30c));
    probe(mode, envcfg, 1);
    emit(csr_read(0x10a));

    imsic_select(1, IMSIC_EIDELIVERY);
    probe(mode, select_s, IMSIC_EITHRESHOLD);
    emit(csr_read(0x150));

    imsic_select(1, 0x30);
    probe(mode, indirect_s, ~0UL);
    emit(csr_read(0x151));

    imsic_write(1, IMSIC_EIE0, 8);
    probe(mode, indirect_s, 0x20);
    emit(imsic_read(1, IMSIC_EIE0));

    /* Make STOPI nonzero without taking SSIP. Disable it before entering U. */
    if (mode) {
        csr_write(mie, 2);
        csr_set(mip, 2);
    }
    probe(mode, top_s, ~0UL);
    csr_write(mie, 0);
    csr_clear(mip, 2);

    imsic_write(1, IMSIC_EIE0, 8);
    imsic_write(1, IMSIC_EIP0, 8);
    probe(mode, claim_s, 0);
    emit(imsic_read(1, IMSIC_EIP0));
    imsic_write(1, IMSIC_EIP0, 0);
}

static void state_enables(void)
{
    const unsigned long settings[] = {0, ENV, IND, AIA, IMSIC, IND | AIA, IND | IMSIC, ~0UL, 0};
    imsic_write(1, IMSIC_EIDELIVERY, 0);
    for (unsigned i = 0; i < sizeof(settings) / sizeof(settings[0]); i++)
        gates(S_MODE, settings[i]);
    gates(0, ~0UL);
    /* Even full grants cannot legalize the RV64 odd EIP selector. */
    imsic_select(1, 0x81);
    probe(S_MODE, indirect_s, ~0UL);
    emit(csr_read(0x150));

    const unsigned patterns[] = {0, 1, 2, 4, 8, 15, 0};
    for (unsigned i = 0; i < sizeof(patterns) / sizeof(patterns[0]); i++) {
        unsigned bits = patterns[i];
        unsigned long grant = bits == 15 ? ~0UL : SE;
        csr_write(0x30c, bits & 1U ? grant : 0);
        csr_write(0x30d, bits & 2U ? grant : 0);
        csr_write(0x30e, bits & 4U ? grant : 0);
        csr_write(0x30f, bits & 8U ? grant : 0);
#define NESTED(n, mreg, sreg)                                                                      \
    emit(csr_read(mreg));                                                                          \
    probe(S_MODE, state_s##n, ~0UL);                                                               \
    emit(csr_read(sreg));                                                                          \
    if (bits == 15) {                                                                              \
        probe(0, state_s##n, ~0UL);                                                                \
        emit(csr_read(sreg));                                                                      \
        probe(S_MODE, state_m##n, 0);                                                              \
        emit(csr_read(mreg));                                                                      \
        probe(0, state_m##n, 0);                                                                   \
        emit(csr_read(mreg));                                                                      \
    }
        NESTED(0, 0x30c, 0x10c)
        NESTED(1, 0x30d, 0x10d)
        NESTED(2, 0x30e, 0x10e)
        NESTED(3, 0x30f, 0x10f)
#undef NESTED
    }
}

/* Leave time for a masked delivery to cause a spurious trap. Each snapshot
 * includes the cumulative count, so early, duplicate and missing claims fail. */
static void snapshot(unsigned long level)
{
    for (unsigned n = 0; n < 32; n++)
        __asm__ volatile("nop");
    emit(imsic_read(level, IMSIC_EIDELIVERY));
    emit(imsic_read(level, IMSIC_EITHRESHOLD));
    emit(imsic_read(level, IMSIC_EIE0));
    emit(imsic_read(level, IMSIC_EIP0));
    emit(level ? csr_read(0x150) : csr_read(0x350));
    emit(imsic_top(level));
    emit(level ? csr_read(sip) & SEIP : csr_read(mip) & MEIP);
    emit(level ? csr_read(sie) & SEIP : csr_read(mie) & MEIP);
    emit(level ? csr_read(sstatus) & 2U : csr_read(mstatus) & 8U);
    emit(level ? csr_read(0xdb0) : csr_read(0xfb0));
    emit(irqs);
    emit(irq_cause);
    emit(irq_status);
    emit(irq_top);
    emit(claim);
}

static void unmask(unsigned long level, unsigned expected)
{
    if (level)
        csr_set(sstatus, 2);
    else
        csr_set(mstatus, 8);
    for (unsigned n = 0; n < 2000 && irqs < expected; n++)
        __asm__ volatile("nop");
    snapshot(level);
}

static void delivery(unsigned long level)
{
    unsigned low = level ? 7 : 5;
    unsigned high = level ? 53 : 41;
    unsigned long both = (1UL << low) | (1UL << high);
    irqs = irq_cause = irq_status = irq_top = claim = 0;
    imsic_write(level, IMSIC_EIDELIVERY, 0);
    imsic_write(level, IMSIC_EIP0, 0);
    imsic_write(level, IMSIC_EIE0, both);
    imsic_write(level, IMSIC_EITHRESHOLD, 0);
    if (level) {
        csr_write(sie, SEIP);
        csr_set(sstatus, 2);
    } else {
        csr_write(mie, MEIP);
        csr_set(mstatus, 8);
    }
    imsic_send(level, 0, high);
    imsic_send(level, 0, low);
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    for (unsigned n = 0; n < 2000 && imsic_read(level, IMSIC_EIP0) != both; n++)
        __asm__ volatile("nop");
    snapshot(level);
    imsic_write(level, IMSIC_EITHRESHOLD, low);
    imsic_write(level, IMSIC_EIDELIVERY, 1);
    snapshot(level);

    if (level)
        csr_write(sie, 0);
    else
        csr_write(mie, 0);
    imsic_write(level, IMSIC_EITHRESHOLD, high);
    snapshot(level);
    if (level) {
        csr_clear(sstatus, 2);
        csr_write(sie, SEIP);
    } else {
        csr_clear(mstatus, 8);
        csr_write(mie, MEIP);
    }
    snapshot(level);
    unmask(level, 1);

    imsic_write(level, IMSIC_EIE0, 1UL << low);
    imsic_write(level, IMSIC_EITHRESHOLD, 0);
    snapshot(level);
    if (level)
        csr_clear(sstatus, 2);
    else
        csr_clear(mstatus, 8);
    imsic_write(level, IMSIC_EIE0, both);
    snapshot(level);
    unmask(level, 2);

    /* Clear a fresh pending bit through *ireg with global delivery masked. */
    if (level)
        csr_clear(sstatus, 2);
    else
        csr_clear(mstatus, 8);
    imsic_write(level, IMSIC_EIP0, 1UL << high);
    snapshot(level);
    imsic_select(level, IMSIC_EIP0);
    if (level)
        csr_clear(0x151, 1UL << high);
    else
        csr_clear(0x351, 1UL << high);
    snapshot(level);
    emit(imsic_claim(level));
    if (level)
        csr_write(sie, 0);
    else
        csr_write(mie, 0);
    imsic_write(level, IMSIC_EIE0, 0);
    imsic_write(level, IMSIC_EIDELIVERY, IMSIC_APLIC_DELIVERY);
}

/* Two 2 MiB leaves remap numeric addresses in the X3 DDR aperture. Keep
 * program text and low RAM identity mapped so S can change satp in place. */
#define ROOT 0x81000000UL
#define MIDDLE 0x81001000UL
#define DATA 0x90000038UL
#define CODE 0x90200040UL
#define OFFSET 0x10000000UL
#define WORD(addr) (*(volatile unsigned long *) (addr))
#define PPN(addr) (((addr) >> 12U) << 10U)

static void prepare_pages(void)
{
    volatile unsigned long *root = (volatile unsigned long *) ROOT;
    volatile unsigned long *middle = (volatile unsigned long *) MIDDLE;
    for (unsigned n = 0; n < 512; n++)
        root[n] = middle[n] = 0;
    root[0] = 0xcf;
    root[2] = PPN(MIDDLE) | 1U;
    middle[0] = PPN(0x80000000UL) | 0xcfU;
    middle[128] = PPN(DATA + OFFSET) | 0xc7U;
    middle[129] = PPN(CODE + OFFSET) | 0x4bU;

    WORD(DATA) = 0x1234567887654321UL;
    WORD(DATA + OFFSET) = 0xfedcba9876543210UL;
    /* addi a0,zero,tag followed by ret, with different tags in each frame. */
    WORD(CODE) = 0x0000806703100513UL;
    WORD(CODE + OFFSET) = 0x0000806705200513UL;
    __asm__ volatile("fence rw, rw\nfence.i" ::: "memory");
}

static void switch_to_bare(void)
{
    unsigned long (*fetch)(void) = (void *) CODE;
    for (unsigned n = 0; n < 2; n++) {
        csr_write(satp, (8UL << 60U) | (ROOT >> 12U));
        __asm__ volatile("sfence.vma" ::: "memory");
        emit(csr_read(satp));
        emit(WORD(DATA));
        emit(fetch());
        WORD(DATA) = 0x55550000UL + n;
        emit(WORD(DATA));
        /* No SFENCE.VMA or FENCE.I between disabling translation and the
         * same load and jump. Bare must take effect immediately. */
        __asm__ volatile("csrw satp, zero" ::: "memory");
        unsigned long data = WORD(DATA);
        unsigned long tag = fetch();
        emit(data);
        emit(tag);
        emit(csr_read(satp));
        WORD(DATA) = 0xaaaa0000UL + n;
        emit(WORD(DATA));
        emit(WORD(DATA + OFFSET));
    }
}

/* The linker wraps the startup call only for the companion build. */
extern int __real_main(void);

int __wrap_main(void)
{
    SIGNATURE[0] = 0;
    csr_write(mie, 0);
    csr_write(mtvec, (uintptr_t) machine);
    csr_write(stvec, (uintptr_t) supervisor);
    csr_write(medeleg, 1UL << 2U);
    csr_write(mideleg, 2);
    emit(csr_read(misa) & (1UL << 21U));
    csr_set(mstatus, 1UL << 9U);
    emit(csr_read(0xc22)); /* vlenb */
    csr_clear(mstatus, 3UL << 9U);
    emit(csr_read(medeleg));
    emit(csr_read(mideleg));
    emit(csr_read(0x30c));
    emit(csr_read(0x30d));
    emit(csr_read(0x30e));
    emit(csr_read(0x30f));
    state_enables();

    csr_write(medeleg, 0);
    csr_write(mideleg, 0);
    delivery(0);
    csr_write(0x30c, IND | AIA | IMSIC);
    csr_write(mideleg, SEIP);
    emit(csr_read(mideleg));
    exit_cause = 0;
    lower(1, delivery, S_MODE);
    emit(exit_cause);
    emit(csr_read(mip) & (SEIP | MEIP));

    csr_write(mideleg, 0);
    csr_write(0x30c, 0);
    csr_write(0x10a, 0);
    prepare_pages();
    exit_cause = 0;
    lower(0, switch_to_bare, S_MODE);
    emit(exit_cause);
    emit(csr_read(satp));
    emit(WORD(DATA));
    emit(WORD(DATA + OFFSET));
    SIGNATURE[0] = length;
    __asm__ volatile("fence" ::: "memory");
    uart_printf("Privilege state signature %u dwords\n", length);
    return __real_main();
}
