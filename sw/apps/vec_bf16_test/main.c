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

// Exercise the public encodings with a baseline assembler. No BF16 compiler flags.
#include "../vec_common/vec_test.h"

#ifndef FROST_ZFBFMIN
#define FROST_ZFBFMIN 1
#endif
#ifndef FROST_VECTOR_ZVFBFMIN
#define FROST_VECTOR_ZVFBFMIN 1
#endif
#ifndef FROST_VECTOR_ZVFBFWMA
#define FROST_VECTOR_ZVFBFWMA 1
#endif
#ifndef FROST_VECTOR_ZVFH
#define FROST_VECTOR_ZVFH 1
#endif
#ifndef BF_VECTOR
#define BF_VECTOR 1
#endif
#define S FROST_ZFBFMIN
#define C FROST_VECTOR_ZVFBFMIN
#define A FROST_VECTOR_ZVFBFWMA

#define ISSUE(word, trap, start)                                                                   \
    do {                                                                                           \
        uintptr_t pc;                                                                              \
        __asm__ volatile("lla %0, 1f\n1: .word %1" : "=r"(pc) : "i"(word) : "memory", "ft1");      \
        VT_EQ(vt_trap_count, (trap), "trap count");                                                \
        if (trap) {                                                                                \
            VT_EQ(vt_trap_cause, 2, "illegal");                                                    \
            VT_EQ(vt_trap_epc, pc, "epc");                                                         \
            VT_EQ(vt_trap_tval, (uint32_t) (word), "zero extended tval");                          \
            VT_EQ(vt_trap_vstart, (start), "start at trap");                                       \
        }                                                                                          \
        vt_trap_clear();                                                                           \
    } while (0)

#define SCALAR(word, src, illegal, value, delta)                                                   \
    do {                                                                                           \
        uint64_t got;                                                                              \
        VT_CSR_WRITE(fflags, 8);                                                                   \
        __asm__ volatile("fmv.d.x ft1, zero\nfmv.d.x ft2, %0"                                      \
                         :                                                                         \
                         : "r"((uint64_t) (src))                                                   \
                         : "ft1", "ft2");                                                          \
        ISSUE(word, illegal, BF_VECTOR ? 0ul : ~0ul);                                              \
        __asm__ volatile("fmv.x.d %0, ft1" : "=r"(got));                                           \
        VT_EQ(got, (illegal) ? 0 : (value), "scalar result");                                      \
        VT_EQ(VT_CSR_READ(fflags), 8 | ((illegal) ? 0 : (delta)), "scalar flags");                 \
    } while (0)

static void scalar_cases(void)
{
    for (unsigned rm = 0; rm < 8; ++rm) {
        VT_CSR_WRITE(frm, rm);
        SCALAR(0x448100d3, 0xffffffff3f808000ul, !S, 0xffffffffffff3f80ul, 1);
        SCALAR(0x406100d3, 0xffffffffffff3f80ul, !S, 0xffffffff3f800000ul, 0);
        SCALAR(0x406170d3, 0xffffffffffff7f81ul, !S || rm > 4, 0xffffffff7fc00000ul, 16);
        SCALAR(0x448170d3,
               0xffffffff3f808000ul,
               !S || rm > 4,
               (rm == 4 || rm == 3) ? 0xffffffffffff3f81ul : 0xffffffffffff3f80ul,
               1);
        VT_EQ(VT_CSR_READ(frm), rm, "scalar mode");
    }
    VT_CSR_WRITE(frm, 0);
    SCALAR(0x448150d3, 0xffffffff3f808000ul, 1, 0, 0);
    SCALAR(0x406160d3, 0xffffffffffff7f81ul, 1, 0, 0);
    SCALAR(0x448100d3, 0xfffffffe7f800001ul, !S, 0xffffffffffff7fc0ul, 0);
    SCALAR(0x406100d3, 0xfffffffffffe7f81ul, !S, 0xffffffff7fc00000ul, 0);
    SCALAR(0x448100d3, 0xffffffff007f8000ul, !S, 0xffffffffffff0080ul, 3);
    SCALAR(0x448100d3, 0xffffffff007fc000ul, !S, 0xffffffffffff0080ul, 1);
    uint64_t bits;
    __asm__ volatile("fmv.h.x ft0, %1\nfmv.x.h %0, ft0" : "=r"(bits) : "r"(0xff81ul) : "ft0");
    VT_EQ(bits, 0xffffffffffffff81ul, "raw half payload");
}

#if BF_VECTOR
typedef union {
    uint64_t q[256];
    uint32_t w[512];
    uint16_t h[1024];
} image_t;
static _Alignas(64) image_t before, after, expected;
static uint64_t scalar;
static unsigned n; // 32-bit elements per register

static unsigned long configure(unsigned long vl, unsigned long type)
{
    unsigned long got;
    __asm__ volatile(".insn r 0x57, 7, 0x40, %0, %1, %2"
                     : "=r"(got)
                     : "r"(vl), "r"(type)
                     : "memory");
    return got;
}

static void prepare(unsigned type, unsigned vl, unsigned start, unsigned frm)
{
    expected = before;
    for (unsigned i = 0; i < 4; ++i) {
        uint64_t *p = before.q + i * 4 * n;
        switch (i) {
            case 0:
                __asm__ volatile(".insn r 7,0,0x71,x0,%0,x8" : : "r"(p) : "memory");
                break;
            case 1:
                __asm__ volatile(".insn r 7,0,0x71,x8,%0,x8" : : "r"(p) : "memory");
                break;
            case 2:
                __asm__ volatile(".insn r 7,0,0x71,x16,%0,x8" : : "r"(p) : "memory");
                break;
            default:
                __asm__ volatile(".insn r 7,0,0x71,x24,%0,x8" : : "r"(p) : "memory");
                break;
        }
    }
    __asm__ volatile("fmv.d.x ft0, %0" : : "r"(scalar) : "ft0");
    VT_EQ(configure(vl, type), vl, "vl");
    VT_CSR_WRITE(vcsr, 5);
    VT_CSR_WRITE(fcsr, (frm << 5) | 8);
    VT_CSR_WRITE(vstart, start);
    VT_EQ(VT_CSR_READ(vstart), start, "start readback");
}

static void verify(unsigned type, unsigned vl, unsigned frm, unsigned flags)
{
    // Take every state sample before dumping a single register.
    VT_EQ(VT_CSR_READ(vstart), 0, "cleared by success or trap handler");
    VT_EQ(VT_CSR_READ(vl), vl, "no vl change");
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(type), "no vtype change");
    VT_EQ(VT_CSR_READ(vcsr), 5, "no saturation or fixed rounding change");
    VT_EQ(VT_CSR_READ(fcsr), (frm << 5) | 8 | flags, "ordered sticky flags");
    uint64_t fs;
    __asm__ volatile("fmv.x.d %0, ft0" : "=r"(fs));
    VT_EQ(fs, scalar, "unchanged fs1");
    __asm__ volatile(
        ".insn r 0x27,0,0x71,x0,%0,x8\n"
        ".insn r 0x27,0,0x71,x8,%1,x8\n"
        ".insn r 0x27,0,0x71,x16,%2,x8\n"
        ".insn r 0x27,0,0x71,x24,%3,x8"
        :
        : "r"(after.q), "r"(after.q + 4 * n), "r"(after.q + 8 * n), "r"(after.q + 12 * n)
        : "memory");
    // Compare all 32 registers and report the first mismatching 64-bit word.
    unsigned word = 0;
    while (word < 16 * n && after.q[word] == expected.q[word])
        ++word;
    VT_EQ(word, 16 * n, "whole VRF image");
    VT_EQ(vt_trap_count, 0, "dump and CSR access");
}

#if A
static uint32_t draw(uint32_t *state)
{
    *state ^= *state << 13;
    *state ^= *state >> 17;
    *state ^= *state << 5;
    return *state;
}

static void memory_overlap(void)
{
    // All operands are exact ones and twos. Use bit patterns for the
    // expected sums so the scalar model cannot disturb floating-point flags.
    static const uint32_t sums[] = {0, 0x3f800000, 0x40000000, 0x40400000, 0x40800000, 0x40a00000};
    static _Alignas(64) uint16_t input[32];
    static _Alignas(64) uint32_t first[32], second[32];
    uint32_t rng = 0x58bf16;

    for (unsigned trial = 0; trial < 8; ++trial) {
        unsigned vl = 1 + draw(&rng) % (2 * n);
        unsigned start = draw(&rng) % vl;
        unsigned frm = draw(&rng) % 5;
        before.q[0] = draw(&rng);
        for (unsigned j = 0; j < 2 * n; j++) {
            before.h[8 * n + j] = draw(&rng) & 1 ? 0x3f80 : 0x4000;
            before.h[12 * n + j] = 0x3f80;
            before.w[8 * n + j] = 0x3f800000;
            input[j] = draw(&rng) & 1 ? 0x3f80 : 0x4000;
            first[j] = second[j] = UINT32_MAX;
        }
        prepare(8, vl, start, frm);
        // The load replaces a source still needed by the masked MAC.
        // Each store samples a different version of the wide destination.
        // No fence or CSR access separates the five operations.
        __asm__ volatile(".word 0xec621457\n"          /* vfwmaccbf16.vv v8,v4,v6,v0.t */
                         ".insn r 7,5,1,x4,%0,x0\n"    /* vle16.v v4 */
                         ".insn r 0x27,6,1,x8,%1,x0\n" /* vse32.v v8 */
                         ".word 0xee621457\n"          /* vfwmaccbf16.vv v8,v4,v6 */
                         ".insn r 0x27,6,1,x8,%2,x0\n" /* vse32.v v8 */
                         "fence rw,rw"
                         :
                         : "r"(input), "r"(first), "r"(second)
                         : "memory");
        for (unsigned j = 0; j < 2 * n; j++) {
            unsigned sum = 1;
            if (j >= start && ((before.q[0] >> j) & 1))
                sum += before.h[8 * n + j] == 0x3f80 ? 1 : 2;
            VT_EQ(first[j], j < vl ? sums[sum] : UINT32_MAX, "masked MAC store");
            sum += input[j] == 0x3f80 ? 1 : 2;
            VT_EQ(second[j], j < vl ? sums[sum] : UINT32_MAX, "dependent MAC store");
            if (j < vl) {
                expected.h[8 * n + j] = input[j];
                expected.w[8 * n + j] = sums[sum];
            }
        }
        verify(8, vl, frm, 0);
    }
}
#endif

static void vector_cases(void)
{
    // Only transfer register images that fit our buffers.
    unsigned long vlenb = vt_vlenb();
    VT_EQ(vlenb == 32 || vlenb == 64, 1, "vlenb");
    if (vlenb != 32 && vlenb != 64)
        return;
    n = vlenb / 4;
    VT_EQ(configure(~0ul, 8), 2 * n, "e16,m1");
    VT_EQ(configure(~0ul, 10), 8 * n, "e16,m4");
    for (unsigned i = 0; i < 16 * n; i++)
        before.q[i] = 0x5555000000000000ul + i;
    before.q[0] = 0;
    before.w[2 * n] = 0x3f808000;
    before.h[8 * n] = 0x3f80;
    before.h[12 * n] = 0x3f80;
    before.w[8 * n] = 0x3f800000;
    scalar = 0xffffffffffff3f80ul;
    prepare(8, 1, 0, 0);
    ISSUE(0x4a2e90d7, !C, 0);
    if (C)
        expected.h[2 * n] = 0x3f80;
    verify(8, 1, 0, C);
    before.w[8 * n] = 0;
    prepare(8, 1, 0, 0);
    ISSUE(0x4a469457, !C, 0);
    if (C)
        expected.w[8 * n] = 0x3f800000;
    verify(8, 1, 0, 0);
    before.w[8 * n] = 0x3f800000;
    before.h[8 * n] = 0x4000;
    prepare(8, 1, 0, 0);
    ISSUE(0xee621457, !A, 0);
    if (A)
        expected.w[8 * n] = 0x40400000;
    verify(8, 1, 0, 0);
    prepare(8, 1, 0, 0);
    ISSUE(0xee405457, !A, 0);
    if (A)
        expected.w[8 * n] = 0x40400000;
    verify(8, 1, 0, 0);

    scalar = 0xffffffffffff7f81ul;
    for (unsigned i = 0; i < 5; ++i) {
        unsigned vl = i == 1 ? 0 : 1;
        unsigned start = i == 2;
        before.q[0] = i >= 3;
        if (i == 4)
            scalar ^= 1ul << 16;
        prepare(8, vl, start, 0);
        ISSUE(0xec405457, !A, start);
        if (A && i >= 3)
            expected.w[8 * n] = 0x7fc00000;
        verify(8, vl, 0, (A && i == 3) ? 16 : 0);
    }
    before.q[0] = 2;
    before.h[20 * n + 1] = 0x3f80;
    before.w[8 * n + 1] = 0x3f808000;
    for (unsigned i = 0; i < 3; ++i) {
        unsigned vl = i == 2 ? 0 : 3;
        unsigned start = i == 1 ? 3 : 1;
        prepare(9, vl, start, 0);
        ISSUE(0x48a69457, !C, start);
        if (C && !i)
            expected.w[8 * n + 1] = 0x3f800000;
        verify(9, vl, 0, 0);
        prepare(9, vl, start, 0);
        ISSUE(0x488e9457, !C, start);
        if (C && !i)
            expected.h[16 * n + 1] = 0x3f80;
        verify(9, vl, 0, C && !i);
    }
    // Disjoint tu,mu controls use v16 with the same inactive elements.
    before.h[32 * n + 1] = 0x3f80;
    before.w[16 * n + 1] = 0x3f808000;
    prepare(9, 3, 1, 0);
    ISSUE(0x49069457, !C, 1);
    if (C)
        expected.w[8 * n + 1] = 0x3f800000;
    verify(9, 3, 0, 0);
    prepare(9, 3, 1, 0);
    ISSUE(0x490e9457, !C, 1);
    if (C)
        expected.h[16 * n + 1] = 0x3f80;
    verify(9, 3, 0, C);
    prepare(9, 1, 0, 0);
    ISSUE(0xeea21457, 1, 0);
    ISSUE(0xee651457, 1, 0);
    ISSUE(0xeea05457, 1, 0);
    ISSUE(0xec021457, 1, 0);
    verify(9, 1, 0, 0);

    for (unsigned i = 0; i < 8 * n; ++i) {
        before.h[8 * n + i] = 0x4000;
        before.h[16 * n + i] = 0x3f80;
        before.w[16 * n + i] = 0x3f800000;
    }
    before.q[1] = 0;
    before.q[0] = 3ul << (n - 1);
    before.q[n / 8 - 1] |= 1ul << 63;
    for (unsigned policy = 0; policy < 4; ++policy) {
        unsigned type = 10 | (policy << 6);
        prepare(type, 8 * n, 0, 0);
        ISSUE(0xee821857, !A, 0);
        if (A)
            for (unsigned j = 0; j < 8 * n; ++j)
                expected.w[16 * n + j] = 0x40400000;
        verify(type, 8 * n, 0, 0);
        prepare(type, n + 1, n - 1, 0);
        ISSUE(0xec821857, !A, n - 1);
        // The two active words straddle v16 and v17.
        if (A)
            expected.w[17 * n - 1] = expected.w[17 * n] = 0x40400000;
        verify(type, n + 1, 0, 0);
    }

#if A
    // No CSR serialization between producers. The older widening FMA
    // and the direct BF16 MAC share the same single-precision pipeline.
    scalar = 0xffffffffffff3f80ul;
    for (unsigned j = 0; j < n; ++j) {
        before.h[4 * n + j] = 0x3c00;
        before.h[6 * n + j] = 0x4000;
        before.h[8 * n + j] = 0x4000;
        before.h[12 * n + j] = j == n - 1 ? 0x7f81 : 0x3f80;
        before.w[8 * n + j] = before.w[12 * n + j] = before.w[16 * n + j] = 0x3f800000;
    }
    prepare(8, n, 0, 0);
    __asm__ volatile("fmv.d.x ft2,%0\n"
#if FROST_VECTOR_ZVFH
                     ".word 0xf2311657\n" /* vfwmacc.vv v12,v2,v3 */
#endif
                     ".word 0xee621457\n" /* vfwmaccbf16.vv v8,v4,v6 */
                     ".word 0x448100d3\n" /* independent scalar inexact */
                     ".word 0xee405857"   /* vfwmaccbf16.vf v16,f0,v4 */
                     :
                     : "r"(0xffffffff3f808000ul)
                     : "memory", "ft1", "ft2");
    for (unsigned j = 0; j < n; ++j) {
        expected.w[8 * n + j] = j == n - 1 ? 0x7fc00000 : 0x40400000;
        expected.w[16 * n + j] = 0x40400000;
        if (FROST_VECTOR_ZVFH)
            expected.w[12 * n + j] = 0x40400000;
    }
    verify(8, n, 0, 17);
    VT_CSR_WRITE(fflags, 0);
    VT_EQ(VT_CSR_READ(fflags), 0, "no late flags after clear");
#endif
    // A bad configuration sets vill and vl=0 before the instruction.
    for (unsigned i = 0; i < 4; ++i) {
        unsigned long invalid = (unsigned long[]){12, 13, 40, 264}[i];
        VT_EQ(configure(1, invalid), 0, "vill length");
        VT_EQ(VT_CSR_READ(vtype), 1ul << 63, "vill");
        ISSUE(0xee621457, 1, 0);
        ISSUE(0x4a2e90d7, 1, 0);
        VT_EQ(VT_CSR_READ(vtype), 1ul << 63, "vill preserved");
    }
    for (unsigned i = 0; i < 4; i++) {
        unsigned bad = (unsigned[]){0, 16, 24, 11}[i];
        prepare(bad, 1, 0, 0);
        ISSUE(0xee621457, 1, 0);
        ISSUE(0xee405457, 1, 0);
        ISSUE(0x4a2e90d7, 1, 0);
        ISSUE(0x4a469457, 1, 0);
        if (bad == 11)
            ISSUE(0xee805857, 1, 0);
        verify(bad, 1, 0, 0);
    }
    for (unsigned rm = 5; rm < 8; ++rm) {
        prepare(8, 0, 1, rm);
        ISSUE(0x4a469457, 1, 1);
        ISSUE(0x4a2e90d7, 1, 0);
        ISSUE(0xee621457, 1, 0);
        ISSUE(0xec405457, 1, 0);
        verify(8, 0, rm, 0);
    }
    // At e16,m1 the first illegal restart is VLMAX, even with vl=0.
    // The 256-bit limit of 16 is a legal restart at VLEN 512.
    if (n == 16) {
        prepare(8, 0, 16, 0);
        ISSUE(0xee621457, !A, 16);
        verify(8, 0, 0, 0);
    }
    for (unsigned i = 0; i < 2; ++i) {
        unsigned start = i ? 255 : 2 * n;
        prepare(8, 0, start, 0);
        ISSUE(0xee621457, 1, start);
        verify(8, 0, 0, 0);
    }
    prepare(8, 1, 0, 0);
    ISSUE(0x4a2e10d7, 1, 0);
    ISSUE(0x4a2ed0d7, 1, 0);
    ISSUE(0xea621457, 1, 0);
    ISSUE(0x402010d7, 1, 0);
    VT_CSR_WRITE(mstatus, VT_CSR_READ(mstatus) & ~VT_MSTATUS_FS);
    ISSUE(0xee405457, 1, 0);
    ISSUE(0x406100d3, 1, 0);
    vt_enable_vector();
    VT_CSR_WRITE(mstatus, VT_CSR_READ(mstatus) & ~VT_MSTATUS_VS);
    ISSUE(0xee621457, 1, ~0ul);
    vt_enable_vector();
    verify(8, 1, 0, 0);
    // Binary16 controls, including the two always-present Zvfhmin conversions.
    ISSUE(0xb2621457, !FROST_VECTOR_ZVFH, 0);
    ISSUE(0xf41000d3, !FROST_VECTOR_ZVFH, 0);
    ISSUE(0x4a461457, 0, 0);
    ISSUE(0x4a2a10d7, 0, 0);
    ISSUE(0x4a2a90d7, !FROST_VECTOR_ZVFH, 0);
#if A
    memory_overlap();
#endif
}
#endif

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    scalar_cases();
#if BF_VECTOR
    vector_cases();
#else
    ISSUE(0x4a2e90d7, 1, ~0ul);
    ISSUE(0x4a469457, 1, ~0ul);
    ISSUE(0xee621457, 1, ~0ul);
    ISSUE(0xee405457, 1, ~0ul);
#endif
    // Report a capability only after checking both execution and illegal traps.
    if (!vt_failures) {
        vt_puts("BF16 ISA zfbfmin=");
        vt_dec(S);
        vt_puts(" zvfbfmin=");
        vt_dec(BF_VECTOR && C);
        vt_puts(" zvfbfwma=");
        vt_dec(BF_VECTOR && A);
        vt_puts("\r\n");
    }
    return vt_finish("vec_bf16_test");
}
