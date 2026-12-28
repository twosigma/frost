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
 * Scalar half-precision arithmetic: Zfh and the half forms of Zfa.
 *
 * Each instruction takes its rounding mode from frm. The 64-bit register it
 * writes and the flags it raises are compared with
 *
 *   1. literal values for ties, overflow, tininess, exact zeros, NaNs, integer
 *      saturation and operands without a valid NaN box, and
 *   2. double-precision arithmetic on special and pseudorandom operands.
 *
 * The third part runs half, single and double operations back to back with
 * dependencies between them, and compares every result and the flags with the
 * same operations separated by serializing CSR reads.
 *
 * ZFH_ROUNDS sets the number of operand triples per rounding mode in part 2.
 */

#include <stdint.h>

#include "uart.h"

#ifndef ZFH_ROUNDS
#define ZFH_ROUNDS 8
#endif

enum { NX = 1, UF = 2, OF = 4, DZ = 8, NV = 16 };
enum { RNE, RTZ, RDN, RUP, RMM, MODES };

#define H(bits) (0xFFFFFFFFFFFF0000ul | (bits))
#define ONE H(0x3C00)
#define NAN_H 0x7E00u

/* Operations with three, two and one FP operand, then an integer operand. */
#define FUSED(X)                                                                                   \
    X(FMADD, "fmadd", "ft0, ft1, ft2, ft3")                                                        \
    X(FMSUB, "fmsub", "ft0, ft1, ft2, ft3")                                                        \
    X(FNMSUB, "fnmsub", "ft0, ft1, ft2, ft3")                                                      \
    X(FNMADD, "fnmadd", "ft0, ft1, ft2, ft3")
#define ARITHMETIC(X)                                                                              \
    X(FADD, "fadd", "ft0, ft1, ft2")                                                               \
    X(FSUB, "fsub", "ft0, ft1, ft2")                                                               \
    X(FMUL, "fmul", "ft0, ft1, ft2")                                                               \
    X(FDIV, "fdiv", "ft0, ft1, ft2")
#define SELECT(X)                                                                                  \
    X(FMIN, "fmin", "ft0, ft1, ft2")                                                               \
    X(FMAX, "fmax", "ft0, ft1, ft2")                                                               \
    X(FMINM, "fminm", "ft0, ft1, ft2")                                                             \
    X(FMAXM, "fmaxm", "ft0, ft1, ft2")
#define SIGN(X)                                                                                    \
    X(FSGNJ, "fsgnj", "ft0, ft1, ft2")                                                             \
    X(FSGNJN, "fsgnjn", "ft0, ft1, ft2")                                                           \
    X(FSGNJX, "fsgnjx", "ft0, ft1, ft2")
#define COMPARE(X)                                                                                 \
    X(FEQ, "feq", "%0, ft1, ft2")                                                                  \
    X(FLT, "flt", "%0, ft1, ft2")                                                                  \
    X(FLE, "fle", "%0, ft1, ft2")                                                                  \
    X(FLTQ, "fltq", "%0, ft1, ft2")                                                                \
    X(FLEQ, "fleq", "%0, ft1, ft2")
#define ROOT(X) X(FSQRT, "fsqrt", "ft0, ft1")
#define INTEGRAL(X)                                                                                \
    X(FROUND, "fround", "ft0, ft1")                                                                \
    X(FROUNDNX, "froundnx", "ft0, ft1")
#define TO_INTEGER(X)                                                                              \
    X(FCVT_W_H, "fcvt.w", "%0, ft1")                                                               \
    X(FCVT_WU_H, "fcvt.wu", "%0, ft1")                                                             \
    X(FCVT_L_H, "fcvt.l", "%0, ft1")                                                               \
    X(FCVT_LU_H, "fcvt.lu", "%0, ft1")
#define CLASSIFY(X) X(FCLASS, "fclass", "%0, ft1")
#define FROM_WORD(X)                                                                               \
    X(FCVT_H_W, "w", "ft0, %2")                                                                    \
    X(FCVT_H_WU, "wu", "ft0, %2")
#define FROM_LONG(X)                                                                               \
    X(FCVT_H_L, "l", "ft0, %2")                                                                    \
    X(FCVT_H_LU, "lu", "ft0, %2")

#define NAME(op, insn, operands) op,
enum {
    FUSED(NAME) ARITHMETIC(NAME) SELECT(NAME) SIGN(NAME) COMPARE(NAME) ROOT(NAME) INTEGRAL(NAME)
        TO_INTEGER(NAME) CLASSIFY(NAME) FROM_WORD(NAME) FROM_LONG(NAME) OPERATIONS
};
#undef NAME
#define NAME(op, insn, operands) #op,
static const char *const names[OPERATIONS] = {
    FUSED(NAME) ARITHMETIC(NAME) SELECT(NAME) SIGN(NAME) COMPARE(NAME) ROOT(NAME) INTEGRAL(NAME)
        TO_INTEGER(NAME) CLASSIFY(NAME) FROM_WORD(NAME) FROM_LONG(NAME)};
#undef NAME

typedef struct {
    uint64_t value;
    uint64_t flags;
} outcome_t;

typedef struct {
    uint8_t operation;
    uint8_t mode;
    uint64_t a, b, c;
    uint64_t value;
    uint8_t flags;
} literal_t;

static const literal_t literals[] = {
    {FADD, RNE, H(0x3C00), H(0x1000), 0, H(0x3C00), NX},
    {FADD, RTZ, H(0x3C00), H(0x1000), 0, H(0x3C00), NX},
    {FADD, RDN, H(0x3C00), H(0x1000), 0, H(0x3C00), NX},
    {FADD, RUP, H(0x3C00), H(0x1000), 0, H(0x3C01), NX},
    {FADD, RMM, H(0x3C00), H(0x1000), 0, H(0x3C01), NX},
    {FADD, RNE, H(0x7BFF), H(0x4C00), 0, H(0x7C00), OF | NX},
    {FADD, RTZ, H(0x7BFF), H(0x4C00), 0, H(0x7BFF), NX},
    {FADD, RDN, H(0x7BFF), H(0x4C00), 0, H(0x7BFF), NX},
    {FADD, RUP, H(0x7BFF), H(0x4C00), 0, H(0x7C00), OF | NX},
    {FADD, RMM, H(0x7BFF), H(0x4C00), 0, H(0x7C00), OF | NX},
    {FADD, RNE, H(0x3C00), H(0xBC00), 0, H(0x0000), 0},
    {FADD, RDN, H(0x3C00), H(0xBC00), 0, H(0x8000), 0},
    {FADD, RNE, H(0x7C00), H(0xFC00), 0, H(0x7E00), NV},
    {FADD, RNE, H(0x7C01), H(0x3C00), 0, H(0x7E00), NV},
    {FADD, RNE, H(0xFE01), H(0x3C00), 0, H(0x7E00), 0},
    {FADD, RNE, H(0x03FF), H(0x0001), 0, H(0x0400), 0},
    {FSUB, RNE, H(0x0400), H(0x0001), 0, H(0x03FF), 0},
    {FSUB, RNE, H(0x8000), H(0x0000), 0, H(0x8000), 0},
    {FSUB, RUP, H(0xFBFF), H(0x5000), 0, H(0xFBFF), OF | NX},
    {FSUB, RDN, H(0xFBFF), H(0x5000), 0, H(0xFC00), OF | NX},
    {FMUL, RNE, H(0x0400), H(0x3BFF), 0, H(0x0400), UF | NX},
    {FMUL, RNE, H(0x0401), H(0x3BFE), 0, H(0x0400), NX},
    {FMUL, RTZ, H(0x0401), H(0x3BFE), 0, H(0x03FF), UF | NX},
    {FMUL, RNE, H(0x8001), H(0x3800), 0, H(0x8000), UF | NX},
    {FMUL, RTZ, H(0x8001), H(0x3800), 0, H(0x8000), UF | NX},
    {FMUL, RDN, H(0x8001), H(0x3800), 0, H(0x8001), UF | NX},
    {FMUL, RUP, H(0x8001), H(0x3800), 0, H(0x8000), UF | NX},
    {FMUL, RMM, H(0x8001), H(0x3800), 0, H(0x8001), UF | NX},
    {FMUL, RNE, H(0x7BFF), H(0x7BFF), 0, H(0x7C00), OF | NX},
    {FMUL, RNE, H(0x7C00), H(0x0000), 0, H(0x7E00), NV},
    {FDIV, RNE, H(0x3C00), H(0x4200), 0, H(0x3555), NX},
    {FDIV, RTZ, H(0x3C00), H(0x4200), 0, H(0x3555), NX},
    {FDIV, RDN, H(0x3C00), H(0x4200), 0, H(0x3555), NX},
    {FDIV, RUP, H(0x3C00), H(0x4200), 0, H(0x3556), NX},
    {FDIV, RMM, H(0x3C00), H(0x4200), 0, H(0x3555), NX},
    {FDIV, RNE, H(0xBC00), H(0x0000), 0, H(0xFC00), DZ},
    {FDIV, RNE, H(0x0000), H(0x0000), 0, H(0x7E00), NV},
    {FDIV, RNE, H(0x7C00), H(0x7C00), 0, H(0x7E00), NV},
    {FDIV, RNE, H(0x0001), H(0x4000), 0, H(0x0000), UF | NX},
    {FDIV, RNE, H(0x0001), H(0x0001), 0, H(0x3C00), 0},
    {FDIV, RNE, H(0x7BFF), H(0x0001), 0, H(0x7C00), OF | NX},
    {FSQRT, RNE, H(0x4000), 0, 0, H(0x3DA8), NX},
    {FSQRT, RUP, H(0x4000), 0, 0, H(0x3DA9), NX},
    {FSQRT, RNE, H(0x0001), 0, 0, H(0x0C00), 0},
    {FSQRT, RNE, H(0x8000), 0, 0, H(0x8000), 0},
    {FSQRT, RNE, H(0xBC00), 0, 0, H(0x7E00), NV},
    {FMSUB, RNE, H(0x3C01), H(0x3C01), H(0x3C02), H(0x0010), 0},
    {FMADD, RNE, H(0x7C00), H(0x0000), H(0x7E00), H(0x7E00), NV},
    {FNMSUB, RNE, H(0x3C01), H(0x3C01), H(0x3C02), H(0x8010), 0},
    {FNMADD, RNE, H(0x3C00), H(0x3C00), H(0xBC00), H(0x0000), 0},
    {FNMADD, RDN, H(0x3C00), H(0x3C00), H(0xBC00), H(0x8000), 0},
    {FMADD, RNE, H(0x7BFF), H(0x4000), H(0xFBFF), H(0x7BFF), 0},
    {FMADD, RUP, H(0x3C00), H(0x3C00), H(0x0001), H(0x3C01), NX},
    {FMIN, RNE, H(0x0000), H(0x8000), 0, H(0x8000), 0},
    {FMAX, RNE, H(0x8000), H(0x0000), 0, H(0x0000), 0},
    {FMIN, RNE, H(0x7E00), H(0x3C00), 0, H(0x3C00), 0},
    {FMAX, RNE, H(0x7C01), H(0x3C00), 0, H(0x3C00), NV},
    {FMAX, RNE, H(0x7E00), H(0xFE01), 0, H(0x7E00), 0},
    {FMINM, RNE, H(0x0000), H(0x8000), 0, H(0x8000), 0},
    {FMAXM, RNE, H(0x8000), H(0x0000), 0, H(0x0000), 0},
    {FMINM, RNE, H(0x7E00), H(0x3C00), 0, H(0x7E00), 0},
    {FMAXM, RNE, H(0x7C01), H(0x3C00), 0, H(0x7E00), NV},
    {FEQ, RNE, H(0x0000), H(0x8000), 0, 1, 0},
    {FEQ, RNE, H(0x7E00), H(0x7E00), 0, 0, 0},
    {FEQ, RNE, H(0x7C01), H(0x3C00), 0, 0, NV},
    {FLT, RNE, H(0x8001), H(0x0000), 0, 1, 0},
    {FLT, RNE, H(0x7E00), H(0x3C00), 0, 0, NV},
    {FLE, RNE, H(0x0000), H(0x8000), 0, 1, 0},
    {FLE, RNE, H(0x3C00), H(0x7E00), 0, 0, NV},
    {FLTQ, RNE, H(0x7E00), H(0x3C00), 0, 0, 0},
    {FLEQ, RNE, H(0x3C00), H(0x3C00), 0, 1, 0},
    {FLEQ, RNE, H(0x7C01), H(0x3C00), 0, 0, NV},
    {FSGNJ, RNE, H(0x3C00), H(0x8000), 0, H(0xBC00), 0},
    {FSGNJN, RNE, H(0x7C01), H(0x0000), 0, H(0xFC01), 0},
    {FSGNJX, RNE, H(0xBC00), H(0x8000), 0, H(0x3C00), 0},
    {FCLASS, RNE, H(0xFC00), 0, 0, 1, 0},
    {FCLASS, RNE, H(0xBC00), 0, 0, 2, 0},
    {FCLASS, RNE, H(0x8001), 0, 0, 4, 0},
    {FCLASS, RNE, H(0x8000), 0, 0, 8, 0},
    {FCLASS, RNE, H(0x0000), 0, 0, 0x10, 0},
    {FCLASS, RNE, H(0x03FF), 0, 0, 0x20, 0},
    {FCLASS, RNE, H(0x0400), 0, 0, 0x40, 0},
    {FCLASS, RNE, H(0x7C00), 0, 0, 0x80, 0},
    {FCLASS, RNE, H(0x7C01), 0, 0, 0x100, 0},
    {FCLASS, RNE, H(0x7E00), 0, 0, 0x200, 0},
    {FCVT_W_H, RNE, H(0x4100), 0, 0, 2, NX},
    {FCVT_W_H, RMM, H(0x4100), 0, 0, 3, NX},
    {FCVT_W_H, RNE, H(0xFC00), 0, 0, 0xFFFFFFFF80000000, NV},
    {FCVT_W_H, RNE, H(0x7E00), 0, 0, 0x7FFFFFFF, NV},
    {FCVT_WU_H, RNE, H(0xB800), 0, 0, 0, NX},
    {FCVT_WU_H, RDN, H(0xB800), 0, 0, 0, NV},
    {FCVT_WU_H, RNE, H(0x7C00), 0, 0, 0xFFFFFFFFFFFFFFFF, NV},
    {FCVT_L_H, RNE, H(0xFBFF), 0, 0, 0xFFFFFFFFFFFF0020, 0},
    {FCVT_L_H, RNE, H(0x7C00), 0, 0, 0x7FFFFFFFFFFFFFFF, NV},
    {FCVT_LU_H, RNE, H(0xBC00), 0, 0, 0, NV},
    {FCVT_LU_H, RNE, H(0x7E00), 0, 0, 0xFFFFFFFFFFFFFFFF, NV},
    {FCVT_LU_H, RNE, H(0x7BFF), 0, 0, 0xFFE0, 0},
    {FCVT_H_W, RNE, 0xFFEF, 0, 0, H(0x7BFF), NX},
    {FCVT_H_W, RNE, 0xFFF0, 0, 0, H(0x7C00), OF | NX},
    {FCVT_H_W, RTZ, 0x80000000, 0, 0, H(0xFBFF), OF | NX},
    {FCVT_H_WU, RNE, 0xFFFFFFFF00000001, 0, 0, H(0x3C00), 0},
    {FCVT_H_WU, RTZ, 0xFFFFFFFF, 0, 0, H(0x7BFF), OF | NX},
    {FCVT_H_L, RNE, 0xFFFFFFFFFFFFF7FF, 0, 0, H(0xE800), NX},
    {FCVT_H_L, RDN, 0xFFFFFFFFFFFFF7FF, 0, 0, H(0xE801), NX},
    {FCVT_H_LU, RNE, 0xFFFFFFFFFFFFFFFF, 0, 0, H(0x7C00), OF | NX},
    {FROUND, RNE, H(0xC100), 0, 0, H(0xC000), 0},
    {FROUND, RTZ, H(0xC100), 0, 0, H(0xC000), 0},
    {FROUND, RDN, H(0xC100), 0, 0, H(0xC200), 0},
    {FROUND, RUP, H(0xC100), 0, 0, H(0xC000), 0},
    {FROUND, RMM, H(0xC100), 0, 0, H(0xC200), 0},
    {FROUND, RNE, H(0xB400), 0, 0, H(0x8000), 0},
    {FROUNDNX, RNE, H(0x3E00), 0, 0, H(0x4000), NX},
    {FROUNDNX, RNE, H(0x67FF), 0, 0, H(0x67FF), 0},
    {FROUND, RNE, H(0x7C01), 0, 0, H(0x7E00), NV},
    {FROUNDNX, RUP, H(0x0001), 0, 0, H(0x3C00), NX},
    {FADD, RNE, 0xFFFFFFFF3F800000, H(0x3C00), 0, H(0x7E00), 0},
    {FMUL, RNE, H(0x3C00), 0x3FF0000000000000, 0, H(0x7E00), 0},
    {FMADD, RNE, H(0x3C00), H(0x3C00), 0xFFFFFFFFFFFE3C00, H(0x7E00), 0},
    {FDIV, RNE, 0xFFFFFFFFFFFE3C00, H(0x3C00), 0, H(0x7E00), 0},
    {FSQRT, RNE, 0xFFFFFFFF3F800000, 0, 0, H(0x7E00), 0},
    {FMIN, RNE, 0xFFFFFFFFFFFE3C00, H(0x3C00), 0, H(0x3C00), 0},
    {FSGNJ, RNE, 0xFFFFFFFFFFFE3C00, H(0x8000), 0, H(0xFE00), 0},
    {FSGNJX, RNE, H(0xBC00), 0xFFFFFFFFFFFE3C00, 0, H(0xBC00), 0},
    {FEQ, RNE, 0xFFFFFFFFFFFE3C00, 0xFFFFFFFFFFFE3C00, 0, 0, 0},
    {FLT, RNE, 0xFFFFFFFFFFFE3C00, H(0x3C00), 0, 0, NV},
    {FCLASS, RNE, 0x3FF0000000000000, 0, 0, 0x200, 0},
    {FCVT_W_H, RNE, 0xFFFFFFFFFFFE3C00, 0, 0, 0x7FFFFFFF, NV},
    {FROUND, RNE, 0xFFFFFFFFFFFE3C00, 0, 0, H(0x7E00), 0},
};

/* FLI.H constants in index order. */
static const uint16_t fli_table[32] = {
    0xBC00, 0x0400, 0x0100, 0x0200, 0x1C00, 0x2000, 0x2C00, 0x3000, 0x3400, 0x3500, 0x3600,
    0x3700, 0x3800, 0x3900, 0x3A00, 0x3B00, 0x3C00, 0x3D00, 0x3E00, 0x3F00, 0x4000, 0x4100,
    0x4200, 0x4400, 0x4800, 0x4C00, 0x5800, 0x5C00, 0x7800, 0x7C00, 0x7C00, 0x7E00,
};

static const uint16_t specials[] = {
    0x0000,
    0x8000,
    0x0001,
    0x83FF,
    0x0400,
    0x8400,
    0x3BFF,
    0x3C00,
    0xBC01,
    0x7BFF,
    0xFBFF,
    0x7C00,
    0xFC00,
    0x7E00,
    0x7C01,
    0x1400,
    0x4D00,
    0xB800,
};

static unsigned int failures;

static void set_frm(uint64_t mode)
{
    __asm__ volatile("fsrm %0" : : "r"(mode));
}

/* Load the operands, clear the flags, run one instruction and read both. */
#define EXECUTE(setup, insn, read)                                                                 \
    __asm__ volatile(setup insn "\n" read "\n frflags %1"                                          \
                     : "=&r"(r.value), "=&r"(r.flags)                                              \
                     : "r"(a), "r"(b), "r"(c)                                                      \
                     : "ft0", "ft1", "ft2", "ft3")
#define LOAD "fmv.d.x ft1, %2\n fmv.d.x ft2, %3\n fmv.d.x ft3, %4\n fsflags zero\n"
#define READ_FP "fmv.x.d %0, ft0"

#define HALF_FP(op, insn, operands)                                                                \
    case op:                                                                                       \
        EXECUTE(LOAD, insn ".h " operands, READ_FP);                                               \
        return r;
#define HALF_INTEGER(op, insn, operands)                                                           \
    case op:                                                                                       \
        EXECUTE(LOAD, insn ".h " operands, "");                                                    \
        return r;
#define HALF_FROM(op, insn, operands)                                                              \
    case op:                                                                                       \
        EXECUTE(LOAD, "fcvt.h." insn " " operands, READ_FP);                                       \
        return r;

static outcome_t run(int operation, uint64_t a, uint64_t b, uint64_t c)
{
    outcome_t r = {0, 0};
    switch (operation) {
        FUSED(HALF_FP)
        ARITHMETIC(HALF_FP)
        SELECT(HALF_FP)
        SIGN(HALF_FP)
        COMPARE(HALF_INTEGER)
        ROOT(HALF_FP)
        INTEGRAL(HALF_FP)
        TO_INTEGER(HALF_INTEGER)
        CLASSIFY(HALF_INTEGER)
        FROM_WORD(HALF_FROM)
        FROM_LONG(HALF_FROM)
    }
    return r;
}

/* Round a double to half once in the current mode, and add earlier flags. */
static outcome_t round_half(uint64_t a, uint64_t flags)
{
    uint64_t b = 0, c = 0;
    outcome_t r;
    EXECUTE(LOAD, "fcvt.h.d ft0, ft1", READ_FP);
    r.flags |= flags;
    return r;
}

static unsigned int classify(unsigned int bits)
{
    unsigned int sign = bits >> 15, magnitude = bits & 0x7FFF;
    if (magnitude > 0x7C00)
        return magnitude & 0x200 ? 1u << 9 : 1u << 8;
    if (magnitude == 0x7C00)
        return sign ? 1u << 0 : 1u << 7;
    if (magnitude >= 0x400)
        return sign ? 1u << 1 : 1u << 6;
    if (magnitude != 0)
        return sign ? 1u << 2 : 1u << 5;
    return sign ? 1u << 3 : 1u << 4;
}

/* Widening is exact, and it raises NV for a signaling NaN. */
#define WIDEN LOAD "fcvt.d.h ft1, ft1\n fcvt.d.h ft2, ft2\n fcvt.d.h ft3, ft3\n"

/* Truncate to double and keep any lost bits as a one in the last place, so the
 * single conversion to half sees every tie and every inexact result. A zero is
 * exact, and an exact zero sum takes its sign from the current mode. */
#define TRUNCATE(op, setup, insn, operands)                                                        \
    case op:                                                                                       \
        EXECUTE(setup, insn " " operands ", rtz", READ_FP);                                        \
        if ((r.value << 1) == 0)                                                                   \
            EXECUTE(setup, insn " " operands, READ_FP);                                            \
        return round_half(r.value | (r.flags & NX), r.flags & (NV | DZ));
#define WIDE(op, insn, operands) TRUNCATE(op, WIDEN, insn ".d", operands)
#define LONG_FROM(op, insn, operands) TRUNCATE(op, LOAD, "fcvt.d." insn, operands)

/* The double form has the same result and flags. */
#define WORD_FROM(op, insn, operands)                                                              \
    case op:                                                                                       \
        EXECUTE(LOAD, "fcvt.d." insn " " operands, READ_FP);                                       \
        return round_half(r.value, r.flags);
#define SAME_FP(op, insn, operands)                                                                \
    case op:                                                                                       \
        EXECUTE(WIDEN, insn ".d " operands, READ_FP);                                              \
        return round_half(r.value, r.flags);
#define SAME_INTEGER(op, insn, operands)                                                           \
    case op:                                                                                       \
        EXECUTE(WIDEN, insn ".d " operands, "");                                                   \
        return r;

/* The expected outcome from double-precision arithmetic, where every half
 * operand is exact, or from the bits of the operands. */
static outcome_t expect(int operation, uint64_t a, uint64_t b, uint64_t c)
{
    unsigned int x = a >> 16 == 0xFFFFFFFFFFFFul ? a & 0xFFFF : NAN_H;
    unsigned int y = b >> 16 == 0xFFFFFFFFFFFFul ? b & 0xFFFF : NAN_H;
    outcome_t r = {0, 0};

    /* Unused operands must not raise flags when they are widened. */
    if (operation > FNMADD)
        c = ONE;
    if (operation >= FSQRT)
        b = ONE;
    switch (operation) {
        FUSED(WIDE)
        ARITHMETIC(WIDE)
        ROOT(WIDE)
        FROM_LONG(LONG_FROM)
        FROM_WORD(WORD_FROM)
        SELECT(SAME_FP)
        INTEGRAL(SAME_FP)
        COMPARE(SAME_INTEGER)
        TO_INTEGER(SAME_INTEGER)
        case FSGNJ:
            r.value = H((x & 0x7FFF) | (y & 0x8000));
            break;
        case FSGNJN:
            r.value = H((x & 0x7FFF) | (~y & 0x8000));
            break;
        case FSGNJX:
            r.value = H(x ^ (y & 0x8000));
            break;
        case FCLASS:
            r.value = classify(x);
            break;
    }
    return r;
}

static void check(int operation, int mode, uint64_t a, uint64_t b, uint64_t c, outcome_t want)
{
    outcome_t got = run(operation, a, b, c);
    if (got.value == want.value && got.flags == want.flags)
        return;
    if (failures++ < 16)
        uart_printf("[FAIL] %s mode %d %lx %lx %lx: %lx flags %lx, expected %lx flags %lx\n",
                    names[operation],
                    mode,
                    a,
                    b,
                    c,
                    got.value,
                    got.flags,
                    want.value,
                    want.flags);
}

static void check_literals(void)
{
    uint64_t constants[32];

    for (unsigned int i = 0; i < sizeof(literals) / sizeof(literals[0]); i++) {
        const literal_t *l = &literals[i];
        set_frm(l->mode);
        check(l->operation, l->mode, l->a, l->b, l->c, (outcome_t){l->value, l->flags});
    }
    __asm__ volatile("mv t0, %0\n"
                     ".set index, 0\n"
                     ".rept 32\n"
                     ".4byte 0xf4100053 | (index << 15)\n" /* fli.h ft0 */
                     "fsd ft0, 0(t0)\n"
                     "addi t0, t0, 8\n"
                     ".set index, index + 1\n"
                     ".endr"
                     :
                     : "r"(constants)
                     : "t0", "ft0", "memory");
    for (unsigned int i = 0; i < 32; i++)
        if (constants[i] != H(fli_table[i])) {
            failures++;
            uart_printf("[FAIL] FLI.H index %u: %lx\n", i, constants[i]);
        }
}

static uint64_t next_random(void)
{
    static uint64_t state = 0x9E3779B97F4A7C15ul;
    state ^= state << 13;
    state ^= state >> 7;
    state ^= state << 17;
    return state;
}

/* A special value, a pattern that is not NaN-boxed, a neighbor of the previous
 * operand for cancellation, or any half value. */
static uint64_t random_operand(uint64_t previous)
{
    uint64_t r = next_random();
    switch (r >> 60) {
        case 0:
        case 1:
        case 2:
        case 3:
            return H(specials[(r >> 16) % (sizeof(specials) / sizeof(specials[0]))]);
        case 4:
            return r;
        case 5:
        case 6:
        case 7:
            return H(((previous ^ 0x8000 ^ ((r >> 16) & 0x8400)) + (r & 3)) & 0xFFFF);
        default:
            return H(r & 0xFFFF);
    }
}

static void check_against_double(void)
{
    uint64_t a = ONE, b, c;

    for (int mode = 0; mode < MODES; mode++) {
        set_frm(mode);
        for (int i = 0; i < ZFH_ROUNDS; i++) {
            a = random_operand(a);
            b = random_operand(a);
            c = random_operand(b);
            for (int operation = 0; operation < FCVT_H_W; operation++)
                check(operation, mode, a, b, c, expect(operation, a, b, c));
            for (int operation = FCVT_H_W; operation < OPERATIONS; operation++) {
                uint64_t r = next_random();
                r = (uint64_t) ((int64_t) r >> (r & 63));
                check(operation, mode, r, b, c, expect(operation, r, b, c));
            }
        }
    }
}

/* Results feed later operations of other formats and units. A single in a
 * register is not a boxed half, so FCLASS.H and FSGNJN.H of fa1 see a NaN. */
#define MIXED(SEPARATOR)                                                                           \
    "fadd.h fa0, ft0, ft1\n" SEPARATOR "fadd.s fa1, ft2, ft3\n" SEPARATOR                          \
    "fadd.d fa2, ft4, ft5\n" SEPARATOR "fmul.h fa3, fa0, ft1\n" SEPARATOR                          \
    "fmul.s fa4, fa1, ft3\n" SEPARATOR "fmadd.h fa5, fa0, ft1, fa3\n" SEPARATOR                    \
    "fmadd.d fa6, fa2, ft5, ft4\n" SEPARATOR "fdiv.h fa7, fa5, ft1\n" SEPARATOR                    \
    "fdiv.s ft6, fa4, ft3\n" SEPARATOR "fsqrt.h ft7, fa3\n" SEPARATOR                              \
    "fdiv.d ft8, fa6, ft5\n" SEPARATOR "fnmsub.h ft9, fa7, fa0, fa3\n" SEPARATOR                   \
    "fcvt.s.h ft10, ft7\n" SEPARATOR "fmadd.s ft11, ft10, fa1, fa4\n" SEPARATOR                    \
    "fmin.h ft0, ft9, fa7\n" SEPARATOR "fmin.s ft2, ft11, ft6\n" SEPARATOR                         \
    "fcvt.h.s ft3, ft11\n" SEPARATOR "fadd.h ft1, ft3, ft0\n" SEPARATOR                            \
    "fround.h ft4, ft1\n" SEPARATOR "feq.h t1, fa7, fa5\n" SEPARATOR                               \
    "flt.s t2, ft2, ft6\n" SEPARATOR "fcvt.l.h t3, ft4\n" SEPARATOR "fclass.h t4, fa1\n" SEPARATOR \
    "fcvt.h.l ft5, t3\n" SEPARATOR "fsgnjn.h fa1, fa1, ft1\n" SEPARATOR "fcvt.w.s t5, ft2\n"
#define MIXED_RESULTS 26
#define RUN_MIXED(SEPARATOR, in, out)                                                              \
    __asm__ volatile("fld ft0, 0(%0)\n fld ft1, 8(%0)\n fld ft2, 16(%0)\n fld ft3, 24(%0)\n"       \
                     "fld ft4, 32(%0)\n fld ft5, 40(%0)\n fsflags zero\n" MIXED(                   \
                         SEPARATOR) "frflags t0\n"                                                 \
                                    "fsd fa0, 0(%1)\n fsd fa1, 8(%1)\n fsd fa2, 16(%1)\n"          \
                                    "fsd fa3, 24(%1)\n fsd fa4, 32(%1)\n fsd fa5, 40(%1)\n"        \
                                    "fsd fa6, 48(%1)\n fsd fa7, 56(%1)\n fsd ft0, 64(%1)\n"        \
                                    "fsd ft1, 72(%1)\n fsd ft2, 80(%1)\n fsd ft3, 88(%1)\n"        \
                                    "fsd ft4, 96(%1)\n fsd ft5, 104(%1)\n fsd ft6, 112(%1)\n"      \
                                    "fsd ft7, 120(%1)\n fsd ft8, 128(%1)\n fsd ft9, 136(%1)\n"     \
                                    "fsd ft10, 144(%1)\n fsd ft11, 152(%1)\n sd t0, 160(%1)\n"     \
                                    "sd t1, 168(%1)\n sd t2, 176(%1)\n sd t3, 184(%1)\n"           \
                                    "sd t4, 192(%1)\n sd t5, 200(%1)"                              \
                     :                                                                             \
                     : "r"(in), "r"(out)                                                           \
                     : "t0",                                                                       \
                       "t1",                                                                       \
                       "t2",                                                                       \
                       "t3",                                                                       \
                       "t4",                                                                       \
                       "t5",                                                                       \
                       "ft0",                                                                      \
                       "ft1",                                                                      \
                       "ft2",                                                                      \
                       "ft3",                                                                      \
                       "ft4",                                                                      \
                       "ft5",                                                                      \
                       "ft6",                                                                      \
                       "ft7",                                                                      \
                       "ft8",                                                                      \
                       "ft9",                                                                      \
                       "ft10",                                                                     \
                       "ft11",                                                                     \
                       "fa0",                                                                      \
                       "fa1",                                                                      \
                       "fa2",                                                                      \
                       "fa3",                                                                      \
                       "fa4",                                                                      \
                       "fa5",                                                                      \
                       "fa6",                                                                      \
                       "fa7",                                                                      \
                       "memory")

static void check_mixed_formats(void)
{
    /* Two half, two single and two double operands. */
    static const uint64_t inputs[][6] = {
        {H(0x3E00),
         H(0x3555),
         0xFFFFFFFF3FC00000,
         0xFFFFFFFF3DCCCCCD,
         0x3FF8000000000000,
         0x3FB999999999999A},
        {H(0x0400),
         H(0x03FF),
         0xFFFFFFFF00800000,
         0xFFFFFFFF3F7FFFFF,
         0x0010000000000000,
         0x3FEFFFFFFFFFFFFF},
        {H(0x7BFF),
         H(0x3C01),
         0xFFFFFFFF7F7FFFFF,
         0xFFFFFFFF3F800001,
         0x7FEFFFFFFFFFFFFF,
         0x3FF0000000000001},
        {H(0xC248),
         H(0x4170),
         0xFFFFFFFFC0490FDB,
         0xFFFFFFFF402DF854,
         0xC00921FB54442D18,
         0x4005BF0A8B145769},
    };
    uint64_t dense[MIXED_RESULTS], serial[MIXED_RESULTS];
    /* The saved values are boxed FP, canonical double results or small
     * integers. Distinct noncanonical NaNs identify unwritten words. */
    const uint64_t dense_poison = UINT64_C(0x7FF0000000000001);
    const uint64_t serial_poison = UINT64_C(0x7FF0000000000002);

    for (int mode = 0; mode < MODES; mode++) {
        set_frm(mode);
        for (unsigned int i = 0; i < sizeof(inputs) / sizeof(inputs[0]); i++) {
            for (int k = 0; k < MIXED_RESULTS; k++) {
                dense[k] = dense_poison;
                serial[k] = serial_poison;
            }
            RUN_MIXED("", inputs[i], dense);
            RUN_MIXED("frflags t0\n", inputs[i], serial);
            for (int k = 0; k < MIXED_RESULTS; k++) {
                int unwritten = dense[k] == dense_poison || serial[k] == serial_poison;
                if ((unwritten || dense[k] != serial[k]) && failures++ < 16)
                    uart_printf(
                        "[FAIL] mixed formats %s mode %d input %u result %d: %lx, alone %lx\n",
                        unwritten ? "unwritten result" : "mismatch",
                        mode,
                        i,
                        k,
                        dense[k],
                        serial[k]);
            }
        }
    }
}

int main(void)
{
    uart_printf("\n=== Half-precision arithmetic test ===\n");
    check_literals();
    uart_printf("literal results: %u failures\n", failures);
    check_against_double();
    uart_printf("comparison with double precision: %u failures\n", failures);
    check_mixed_formats();
    uart_printf("mixed formats: %u failures\n", failures);
    set_frm(RNE);

    uart_printf(failures == 0 ? "<<PASS>>\n" : "<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
