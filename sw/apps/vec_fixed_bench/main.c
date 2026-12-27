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

/* Each timed region issues two identical instructions. The scalar
 * move orders the ending counter sample after the last vector result. */
#include "../vec_common/vec_test.h"

enum operation {
    SMUL,
    SMUL_X,
    AADD,
    AADDU,
    ASUB,
    ASUBU,
    SSRL,
    SSRA,
    CLIP,
    CLIPU,
    SADD,
    SADDU,
    SSUB,
    SSUBU,
    MUL,
    RED,
    SLIDE
};
static const char *const names[] = {"vsmul.vv",
                                    "vsmul.vx",
                                    "vaadd",
                                    "vaaddu",
                                    "vasub",
                                    "vasubu",
                                    "vssrl",
                                    "vssra",
                                    "vnclip",
                                    "vnclipu",
                                    "vsadd",
                                    "vsaddu",
                                    "vssub",
                                    "vssubu",
                                    "vmul",
                                    "vredsum",
                                    "vslidedown"};
typedef __int128 wide;
static uint64_t result[32] __attribute__((aligned(64)));

static wide extend(uint64_t x, unsigned w, int sign)
{
    x &= UINT64_MAX >> (64 - w);
    return sign && (x >> (w - 1)) ? (wide) x - ((wide) 1 << w) : x;
}

static uint64_t reference(
    enum operation op, uint64_t a, uint64_t b, unsigned w, unsigned rm, unsigned vl, unsigned *sat)
{
    int clip = op == CLIP || op == CLIPU;
    int sign = op == AADD || op == ASUB || op == SSRA || op == CLIP || op == SADD || op == SSUB ||
               op == SMUL || op == SMUL_X;
    unsigned aw = clip ? 2 * w : w;
    wide x = extend(a, aw, sign);
    wide y = extend(b, w, sign);
    unsigned shift = 0;
    if (op == MUL)
        return (uint64_t) x * (uint64_t) y;
    if (op == RED)
        return y + x * vl;
    if (op == SLIDE)
        return x;
    if (op == SMUL || op == SMUL_X) {
        x *= y;
        shift = w - 1;
    } else if (clip || op == SSRL || op == SSRA) {
        shift = y & (aw - 1);
    } else {
        x += (op == ASUB || op == ASUBU || op == SSUB || op == SSUBU) ? -y : y;
        shift = op < SADD;
    }
    if (shift) {
        wide rem = x & (((wide) 1 << shift) - 1);
        wide half = (wide) 1 << (shift - 1);
        x >>= shift;
        if (rm == 0)
            x += rem >= half;
        if (rm == 1)
            x += rem > half || (rem == half && (x & 1));
        if (rm == 3 && rem)
            x |= 1;
    }
    if (clip || op <= SMUL_X || op >= SADD) {
        wide lo = sign ? -((wide) 1 << (w - 1)) : 0;
        wide hi = ((wide) 1 << (w - sign)) - 1;
        *sat |= x < lo || x > hi;
        x = x < lo ? lo : x > hi ? hi : x;
    }
    return x;
}

#define TIME(which, insn)                                                                          \
    case which:                                                                                    \
        __asm__ volatile("rdcycle %0\n.rept 2\n" insn "\n.endr\n"                                  \
                         "vmv.x.s %1,v24\ncsrr %2, vxsat\nrdcycle %1"                              \
                         : "=&r"(start), "=r"(end), "=r"(flags)                                    \
                         : "r"(b)                                                                  \
                         : "memory");                                                              \
        break

static uint64_t measure(enum operation op, unsigned w, unsigned rm)
{
    unsigned long start, end, flags, vl;
    unsigned vt = (w == 8 ? 0 : w == 16 ? 1 : 2) + 8 * (__builtin_ctz(w) - 3);
    uint64_t sign = (uint64_t) 1 << (w - 1);
    uint64_t a = rm == 0 ? sign : 0xae45d8113191bbcdULL;
    uint64_t b = rm == 0 ? sign : rm == 1 ? 3 : 0x9e3779b97f4a7c15ULL;
    unsigned src_vt = vt;
    if (op == CLIP || op == CLIPU)
        src_vt += 9; /* 2*SEW, twice the LMUL */
    __asm__ volatile("vsetvl %0,zero,%1\nvmv.v.x v8,%2\n"
                     "vsetvl %0,zero,%3\nvmv.v.x v16,%4"
                     : "=&r"(vl)
                     : "r"(src_vt), "r"(a), "r"(vt), "r"(b)
                     : "memory");
    VT_CSR_WRITE(vcsr, rm << 1);
    switch (op) {
        TIME(SMUL, "vsmul.vv v24,v8,v16");
        TIME(SMUL_X, "vsmul.vx v24,v8,%3");
        TIME(AADD, "vaadd.vv v24,v8,v16");
        TIME(AADDU, "vaaddu.vv v24,v8,v16");
        TIME(ASUB, "vasub.vv v24,v8,v16");
        TIME(ASUBU, "vasubu.vv v24,v8,v16");
        TIME(SSRL, "vssrl.vv v24,v8,v16");
        TIME(SSRA, "vssra.vv v24,v8,v16");
        TIME(CLIP, "vnclip.wv v24,v8,v16");
        TIME(CLIPU, "vnclipu.wv v24,v8,v16");
        TIME(SADD, "vsadd.vv v24,v8,v16");
        TIME(SADDU, "vsaddu.vv v24,v8,v16");
        TIME(SSUB, "vssub.vv v24,v8,v16");
        TIME(SSUBU, "vssubu.vv v24,v8,v16");
        TIME(MUL, "vmul.vv v24,v8,v16");
        TIME(RED, "vredsum.vs v24,v8,v16");
        TIME(SLIDE, "vslidedown.vi v24,v8,1");
        default:
            return 0;
    }
    __asm__ volatile("vs4r.v v24,(%0)" : : "r"(result) : "memory");
    unsigned sat = 0;
    uint64_t mask = UINT64_MAX >> (64 - w);
    uint64_t want = reference(op, a, b, w, rm, vl, &sat) & mask;
    VT_EQ(flags, sat, "vxsat");
    if (op == RED) {
        VT_EQ(result[0] & mask, want, names[op]);
    } else {
        unsigned words = vl * w / 64;
        for (unsigned n = w; n < 64; n *= 2)
            want |= want << n;
        uint64_t mismatch = 0;
        for (unsigned i = 0; i < words; i++) {
            uint64_t expected = want;
            if (op == SLIDE && i + 1 == words)
                expected &= ~(mask << (64 - w));
            mismatch |= result[i] ^ expected;
        }
        VT_EQ(mismatch, 0, names[op]);
    }
    return end - start;
}

int main(void)
{
    vt_enable_vector();
    vt_puts("op sew cycles\n");
    for (unsigned op = 0; op <= SLIDE; op++) {
        for (unsigned w = 8; w <= 64; w *= 2) {
            if (w == 64 && (op == CLIP || op == CLIPU))
                continue;
            uint64_t cycles = 0;
            for (unsigned rm = 0; rm < (op < SADD ? 4 : 1); rm++)
                cycles += measure(op, w, rm);
            vt_puts(names[op]);
            vt_putc(' ');
            vt_dec(w);
            vt_putc(' ');
            vt_dec(cycles);
            vt_puts("\n");
        }
    }
    return vt_finish("vec_fixed_bench");
}
