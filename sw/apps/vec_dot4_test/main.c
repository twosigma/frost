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


/* Packed byte dot products, draft 0.7. Use the base assembler and fixed register numbers
 * so this test also builds with a toolchain unaware of the proposal. */
#include "../vec_common/vec_test.h"
#include "trap.h"

#ifndef DOT_DISABLED
#define DOT_DISABLED 0
#endif

#define OP(f, m, a, b, t, d)                                                                       \
    (((f##u) << 26) | ((m) << 25) | ((a) << 20) | ((b) << 15) | ((t) << 12) | ((d) << 7) | 0x57u)
#define VV(f, m) OP(f, m, 8, 16, 2, 24)
#define VX(f, m) OP(f, m, 8, 5, 6, 24)

static unsigned long configure(unsigned long avl, unsigned long type)
{
    unsigned long vl;
    __asm__ volatile(".insn r 0x57, 7, 0x40, %0, %1, %2"
                     : "=r"(vl)
                     : "r"(avl), "r"(type)
                     : "memory");
    return vl;
}

static void check_trap(uintptr_t pc, uint32_t word, unsigned start)
{
    VT_EQ(vt_trap_count, 1, "single exception");
    VT_EQ(vt_trap_epc, pc, "fault PC");
    VT_EQ(vt_trap_cause, 2, "illegal instruction");
    VT_EQ(vt_trap_tval, word, "fault word");
    VT_EQ(vt_trap_vstart, start, "fault restart index");
    vt_trap_clear();
}

#define ILLEGAL(word, start)                                                                       \
    do {                                                                                           \
        uintptr_t pc;                                                                              \
        VT_EQ(vt_trap_count, 0, "legal setup");                                                    \
        __asm__ volatile("lla %0, 1f\n1: .word %1" : "=r"(pc) : "i"(word) : "memory");             \
        check_trap(pc, word, start);                                                               \
    } while (0)

/* One complete LMUL8 group at the largest supported VLEN. */
enum { words = 128 };
static _Alignas(64) uint32_t x[words], y[words], old[words], result[words], mask[16];
static _Alignas(64) uint32_t sentinel[words], expected[words];
static const unsigned long scalar = 0x12345678ff00807ful;

static uint32_t accumulate(unsigned form, uint32_t a, uint32_t b, uint32_t sum)
{
    for (unsigned j = 0; j < 4; j++) {
        int u = form & 2 ? (int8_t) a : (uint8_t) a;
        int v = form & 1 ? (int8_t) b : (uint8_t) b;
        sum += (uint32_t) (u * v);
        a >>= 8;
        b >>= 8;
    }
    return sum;
}

/* No distinct unsigned/signed vv encoding. Reverse the operands of su. */
#define ISSUE(word)                                                                                \
    __asm__ volatile("mv t0, %1\n.word %0" ::"i"(word), "r"(scalar) : "t0", "memory")
#define BOTH(n, m)                                                                                 \
    case (n):                                                                                      \
        ISSUE(VV(0x28, m));                                                                        \
        break;                                                                                     \
    case (n) + 1:                                                                                  \
        ISSUE(OP(0x2a, m, 16, 8, 2, 24));                                                          \
        break;                                                                                     \
    case (n) + 2:                                                                                  \
        ISSUE(VV(0x2a, m));                                                                        \
        break;                                                                                     \
    case (n) + 3:                                                                                  \
        ISSUE(VV(0x2c, m));                                                                        \
        break;                                                                                     \
    case (n) + 4:                                                                                  \
        ISSUE(VX(0x28, m));                                                                        \
        break;                                                                                     \
    case (n) + 5:                                                                                  \
        ISSUE(VX(0x2e, m));                                                                        \
        break;                                                                                     \
    case (n) + 6:                                                                                  \
        ISSUE(VX(0x2a, m));                                                                        \
        break;                                                                                     \
    case (n) + 7:                                                                                  \
        ISSUE(VX(0x2c, m));                                                                        \
        break

static void load_sources(void)
{
    __asm__ volatile(".insn r 0x07, 0, 0x71, x8, %0, x8\n"
                     ".insn r 0x07, 0, 0x71, x16, %1, x8"
                     :
                     : "r"(x), "r"(y)
                     : "memory");
}

static void load_accumulator(const uint32_t *image)
{
    __asm__ volatile(".insn r 0x07, 0, 0x71, x24, %0, x8" : : "r"(image) : "memory");
}

static void store_accumulator(void)
{
    __asm__ volatile(".insn r 0x27, 0, 0x71, x24, %0, x8" : : "r"(result) : "memory");
}

static unsigned count_mismatches(const uint32_t *want, unsigned first, unsigned end)
{
    unsigned count = 0;
    for (unsigned i = first; i < end; ++i)
        count += result[i] != want[i];
    return count;
}

static void exercise(unsigned type, unsigned form, unsigned vl, unsigned start, unsigned total)
{
    load_accumulator(old);
    VT_EQ(configure(vl, type), vl, "configured length");
    VT_CSR_WRITE(vstart, start);
    switch (form) {
        BOTH(0, 0);
        BOTH(8, 1);
    }
    VT_EQ(VT_CSR_READ(vstart), 0, "restart cleared");
    store_accumulator();
    const uint32_t *want = start >= vl ? old : expected;
    VT_EQ(count_mismatches(want, 0, total), 0, "whole destination image");
    VT_EQ(vt_trap_count, 0, "legal dot");
}

/* Read the oracle operands from the images that preceded the write to vd.
 * The mixed-sign form signs vs2, so the two one-source aliases differ. */
static void check_overlap(unsigned vl, unsigned form, unsigned vs2, unsigned vs1, unsigned vd)
{
    if (vd == 0)
        __asm__ volatile(".insn r 0x27, 6, 0x01, x0, %0, x0" : : "r"(result) : "memory");
    else
        __asm__ volatile(".insn r 0x27, 6, 0x01, x8, %0, x0" : : "r"(result) : "memory");
    VT_EQ(vt_trap_count, 0, "legal overlap");
    unsigned mismatches = 0;
    for (unsigned i = 0; i < vl; ++i) {
        uint32_t a = vs2 == 8 ? x[i] : y[i];
        uint32_t b = form & 4 ? (uint32_t) scalar : (vs1 == 8 ? x[i] : y[i]);
        uint32_t sum = vd == 0 ? old[i] : x[i];
        mismatches += result[i] != accumulate(form, a, b, sum);
    }
    VT_EQ(mismatches, 0, "overlapping accumulator");
}

static void load_v0(void)
{
    __asm__ volatile(".insn r 0x07, 6, 0x01, x0, %0, x0" : : "r"(old) : "memory");
}

static void check_v0(unsigned vl)
{
    __asm__ volatile(".insn r 0x27, 6, 0x01, x0, %0, x0" : : "r"(result) : "memory");
    VT_EQ(vt_trap_count, 0, "read back v0");
    unsigned mismatches = 0;
    for (unsigned i = 0; i < vl; ++i)
        mismatches += result[i] != old[i];
    VT_EQ(mismatches, 0, "masked trap preserves v0 group");
}

static void overlaps(unsigned group, unsigned vl)
{
    VT_EQ(configure(~0ul, VT_VTYPE(VT_E32, group, 0)), vl, "overlap length");
    __asm__ volatile(".insn r 0x07, 6, 0x01, x16, %0, x0" : : "r"(y) : "memory");
#define ALIAS(f, form, a, b, t, d)                                                                 \
    do {                                                                                           \
        __asm__ volatile(".insn r 0x07, 6, 0x01, x8, %0, x0" : : "r"(x) : "memory");               \
        if ((d) == 0)                                                                              \
            load_v0();                                                                             \
        ISSUE(OP(f, 1, a, b, t, d));                                                               \
        check_overlap(vl, form, a, b, d);                                                          \
        if ((d) == 0) {                                                                            \
            load_v0();                                                                             \
            ILLEGAL(OP(f, 0, a, b, t, d), 0);                                                      \
            check_v0(vl);                                                                          \
        }                                                                                          \
    } while (0)
#define VV_ALIASES(f, form)                                                                        \
    ALIAS(f, form, 16, 8, 2, 8);                                                                   \
    ALIAS(f, form, 8, 16, 2, 8);                                                                   \
    ALIAS(f, form, 8, 8, 2, 8);                                                                    \
    ALIAS(f, form, 8, 16, 2, 0)
#define VX_ALIASES(f, form)                                                                        \
    ALIAS(f, form, 8, 5, 6, 8);                                                                    \
    ALIAS(f, form, 8, 5, 6, 0)
    VV_ALIASES(0x28, 0);
    VV_ALIASES(0x2a, 2);
    VV_ALIASES(0x2c, 3);
    VX_ALIASES(0x28, 4);
    VX_ALIASES(0x2e, 5);
    VX_ALIASES(0x2a, 6);
    VX_ALIASES(0x2c, 7);
#undef VX_ALIASES
#undef VV_ALIASES
#undef ALIAS
}

static volatile unsigned long irq_seen, irq_pc, irq_start;

/* Return through mret without changing mepc or vstart. */
__attribute__((interrupt("machine"), aligned(4))) static void timer_handler(void)
{
    irq_start = csr_read(vstart);
    irq_pc = csr_read(mepc);
    set_timer_cmp(UINT64_MAX);
    if (csr_read(mcause) != (MCAUSE_INTERRUPT_BIT | INT_MTI)) {
        vt_puts("unexpected dot interrupt cause\r\n<<FAIL>>\r\n");
        for (;;) {
        }
    }
    irq_seen++;
}

/* Enabling MIE just before the dot puts a pending interrupt at its exact PC. */
#define TIMED_DOT(word)                                                                            \
    __asm__ volatile("mv a0, %1\n"                                                                 \
                     "lla %0, 1f\n"                                                                \
                     "csrsi mstatus, 8\n"                                                          \
                     "1: .word %2"                                                                 \
                     : "=r"(pc)                                                                    \
                     : "r"(scalar), "i"(word)                                                      \
                     : "a0", "memory")

/* Both tests use v24..v31 as the accumulator and the same input images. */
#define DOT_VV VV(0x2c, 1)
#define DOT_VX OP(0x2e, 1, 16, 10, 6, 24)

static void timer_sweep(unsigned vl, int vx)
{
    /* Warm up with a pending MTI, then straddle the observed 95/96 tick boundary. */
    static const unsigned offsets[] = {0, 88, 92, 93, 94, 95, 96, 97, 98, 99, 100, 112};
    unsigned at = 0, after = 0;
    irq_seen = 0;
    for (unsigned i = 0; i < sizeof(offsets) / sizeof(offsets[0]); ++i) {
        load_accumulator(sentinel);
        VT_EQ(csr_read(vstart), 0, "initial dot index");
        uintptr_t pc;
        unsigned long before = irq_seen;
        set_timer_cmp(rdmtime() + offsets[i]);
        if (vx)
            TIMED_DOT(DOT_VX);
        else
            TIMED_DOT(DOT_VV);
        for (unsigned spin = 0; spin < 1024 && irq_seen == before; ++spin) {
        }
        disable_interrupts();
        set_timer_cmp(UINT64_MAX);
        VT_EQ(irq_seen, before + 1, "one timer interrupt");
        VT_EQ(irq_start, 0, "vstart on interrupt entry");
        VT_EQ(csr_read(vstart), 0, "vstart after interrupt return");
        at += irq_pc == pc;
        after += irq_pc == pc + 4;
        store_accumulator();
        VT_EQ(count_mismatches(expected, 0, vl), 0, "one accumulation per element");
    }
    vt_puts(vx ? "vx irq_seen=" : "vv irq_seen=");
    vt_dec(irq_seen);
    vt_puts(" at_dot=");
    vt_dec(at);
    vt_puts(" next_pc=");
    vt_dec(after);
    vt_puts("\r\n");
    VT_TRUE(at > 0, "interrupt at dot PC");
    VT_TRUE(after > 0, "interrupt at next PC");
}

static void resume_dot(unsigned total, int vx, unsigned vl, unsigned k)
{
    VT_EQ(configure(vl, VT_VTYPE(VT_E32, VT_M8, 0)), vl, "resume length");
    load_accumulator(sentinel);
    VT_CSR_WRITE(vstart, k);
    VT_EQ(VT_CSR_READ(vstart), k, "programmed start");
    if (vx)
        __asm__ volatile("mv a0, %0\n.word %1" : : "r"(scalar), "i"(DOT_VX) : "a0", "memory");
    else
        ISSUE(DOT_VV);
    VT_EQ(VT_CSR_READ(vstart), 0, "resume clears vstart");
    store_accumulator();
    VT_EQ(vt_trap_count, 0, "legal dot resume");
    VT_EQ(count_mismatches(sentinel, 0, k), 0, "prestart sentinels");
    VT_EQ(count_mismatches(expected, k, vl), 0, "resumed accumulation");
    VT_EQ(count_mismatches(sentinel, vl, total), 0, "tail sentinels");
}

static void check_m8(unsigned total, int vx)
{
    VT_EQ(configure(~0ul, VT_VTYPE(VT_E32, VT_M8, 0)), total, "full m8 length");
    load_sources();
    for (unsigned i = 0; i < total; ++i)
        expected[i] = vx ? accumulate(5, y[i], (uint32_t) scalar, sentinel[i])
                         : accumulate(3, x[i], y[i], sentinel[i]);

    disable_interrupts();
    set_timer_cmp(UINT64_MAX);
    set_trap_handler(timer_handler);
    enable_timer_interrupt();
    timer_sweep(total, vx);
    disable_timer_interrupt();
    vt_trap_install();

    resume_dot(total, vx, total, 1);
    resume_dot(total, vx, total, total / 8 + 1);
    resume_dot(total, vx, total, total - 1);
    /* A start at VLMAX is reserved. Shorten vl for the empty body only. */
    resume_dot(total, vx, total - 1, total - 1);
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned total = (unsigned) vt_vlenb() * 2;
    if (total > words)
        return 1;
    configure(~0ul, VT_VTYPE(VT_E32, VT_M1, 0));
    ILLEGAL(VV(0x2e, 1), 0);
    if (DOT_DISABLED) {
        ILLEGAL(VV(0x28, 1), 0);
        ILLEGAL(VV(0x2a, 0), 0);
        ILLEGAL(VV(0x2c, 1), 0);
        ILLEGAL(VX(0x28, 0), 0);
        ILLEGAL(VX(0x2a, 1), 0);
        ILLEGAL(VX(0x2c, 0), 0);
        ILLEGAL(VX(0x2e, 1), 0);
        return vt_finish("vec_dot4_test disabled");
    }
    for (unsigned sew = 0; sew < 4; sew++) {
        if (sew == VT_E32)
            continue;
        configure(~0ul, VT_VTYPE(sew, VT_M1, 0));
        ILLEGAL(VV(0x2c, 1), 0);
        ILLEGAL(VX(0x2e, 1), 0);
    }
    for (unsigned m = 4; m <= VT_MF4; m++) {
        configure(~0ul, VT_VTYPE(VT_E32, m, 0));
        VT_EQ(VT_CSR_READ(vtype) >> 63, 1, "invalid group sets vill");
        ILLEGAL(VV(0x2a, 1), 0);
    }
    configure(~0ul, VT_VTYPE(VT_E32, VT_M8, 0));
    ILLEGAL(OP(0x28, 1, 8, 16, 2, 25), 0);
    ILLEGAL(OP(0x2a, 1, 9, 16, 2, 24), 0);
    ILLEGAL(OP(0x2c, 1, 8, 17, 2, 24), 0);
    ILLEGAL(OP(0x2c, 0, 8, 16, 2, 0), 0);
    uint64_t seed = 0xe4c195fb3a17d9a8ull;
    for (unsigned i = 0; i < total; ++i) {
        x[i] = (uint32_t) vt_rand(&seed);
        y[i] = (uint32_t) vt_rand(&seed);
        sentinel[i] = 0xa5a50000u + i;
        old[i] = i % 3 ? 0xfffffff0u : 0x7ffffffeu;
    }
    for (unsigned i = 0; i < 16; i++)
        mask[i] = 0xa59bc639u;
    VT_CSR_WRITE(vxsat, 0);
    overlaps(VT_M1, total / 8);
    overlaps(VT_M4, total / 2);
    VT_EQ(VT_CSR_READ(vxsat), 0, "overlap without saturation");
    check_m8(total, 0);
    check_m8(total, 1);
    VT_EQ(VT_CSR_READ(vxsat), 0, "m8 dots without saturation");

    /* The policy sweep only writes v24..v31. Reuse the mask and source groups. */
    load_sources();
    __asm__ volatile(".insn r 0x07, 0, 0x01, x0, %0, x8" : : "r"(mask) : "memory");
    const unsigned groups[] = {VT_MF2, VT_M1, VT_M2, VT_M4, VT_M8};
    for (unsigned g = 0; g < 5; ++g) {
        unsigned type = VT_VTYPE(VT_E32, groups[g], 0);
        unsigned max = (unsigned) configure(~0ul, type);
        VT_CSR_WRITE(vstart, max);
        ILLEGAL(VV(0x2c, 1), max);
        VT_CSR_WRITE(vstart, 0);
        for (unsigned f = 0; f < 16; ++f) {
            /* Compute the full image once. The four policies preserve even
             * agnostic elements, so only the two endpoints change below. */
            for (unsigned i = 0; i < total; ++i) {
                expected[i] = old[i];
                if (i < max && ((f & 8) || ((mask[i / 32] >> (i % 32)) & 1)))
                    expected[i] = accumulate(f, x[i], (f & 4) ? (uint32_t) scalar : y[i], old[i]);
            }
            exercise(type, f, max, 0, total);
            exercise(type | VT_TA, f, 0, 0, total);
            exercise(type | VT_MA, f, max / 2, max - 1, total);
            expected[0] = old[0];
            expected[max - 1] = old[max - 1];
            for (unsigned policy = 0; policy < 4; ++policy)
                exercise(type | (policy << 6), f, max - 1, 1, total);
        }
    }
    VT_EQ(VT_CSR_READ(vxsat), 0, "wrap without saturation");
    return vt_finish("vec_dot4_test");
}
