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

static void exercise(unsigned type, unsigned form, unsigned vl, unsigned start, unsigned total)
{
    __asm__ volatile(".insn r 0x07, 0, 0x01, x0, %0, x8\n"
                     ".insn r 0x07, 0, 0x71, x8, %1, x8\n"
                     ".insn r 0x07, 0, 0x71, x16, %2, x8\n"
                     ".insn r 0x07, 0, 0x71, x24, %3, x8" ::"r"(mask),
                     "r"(x),
                     "r"(y),
                     "r"(old)
                     : "memory");
    VT_EQ(configure(vl, type), vl, "configured length");
    VT_CSR_WRITE(vstart, start);
    switch (form) {
        BOTH(0, 0);
        BOTH(8, 1);
    }
    VT_EQ(VT_CSR_READ(vstart), 0, "restart cleared");
    __asm__ volatile(".insn r 0x27, 0, 0x71, x24, %0, x8" ::"r"(result) : "memory");
    unsigned mismatches = 0;
    for (unsigned i = 0; i < total; i++) {
        uint32_t want = old[i];
        if (i >= start && i < vl && ((form & 8) || ((mask[i / 32] >> (i % 32)) & 1)))
            want = accumulate(form, x[i], (form & 4) ? (uint32_t) scalar : y[i], want);
        /* This implementation preserves even agnostic elements. */
        mismatches += (want != result[i]);
    }
    VT_EQ(mismatches, 0, "whole destination image");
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
        old[i] = i % 3 ? 0xfffffff0u : 0x7ffffffeu;
    }
    for (unsigned i = 0; i < 16; i++)
        mask[i] = 0xa59bc639u;
    VT_CSR_WRITE(vxsat, 0);
    overlaps(VT_M1, total / 8);
    overlaps(VT_M4, total / 2);
    VT_EQ(VT_CSR_READ(vxsat), 0, "overlap without saturation");
    const unsigned groups[] = {VT_MF2, VT_M1, VT_M2, VT_M4, VT_M8};
    for (unsigned g = 0; g < 5; ++g) {
        unsigned type = VT_VTYPE(VT_E32, groups[g], 0);
        unsigned max = (unsigned) configure(~0ul, type);
        VT_CSR_WRITE(vstart, max);
        ILLEGAL(VV(0x2c, 1), max);
        VT_CSR_WRITE(vstart, 0);
        for (unsigned f = 0; f < 16; ++f) {
            exercise(type, f, max, 0, total);
            exercise(type | VT_TA, f, 0, 0, total);
            exercise(type | VT_MA, f, max / 2, max - 1, total);
            for (unsigned policy = 0; policy < 4; ++policy)
                exercise(type | (policy << 6), f, max - 1, 1, total);
        }
    }
    VT_EQ(VT_CSR_READ(vxsat), 0, "wrap without saturation");
    return vt_finish("vec_dot4_test");
}
