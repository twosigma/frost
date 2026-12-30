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
 * FPU Compliance Test
 *
 * Checks subnormals, fused multiply-add, rounding, conversions and exception flags.
 * Prints <<PASS>> on success or <<FAIL>> on any mismatch.
 */

#include "ptr_asm.h"
#include "uart.h"
#include <stdint.h>

#define FP_POS_ZERO 0x00000000u
#define FP_NEG_ZERO 0x80000000u
#define FP_POS_ONE 0x3f800000u
#define FP_NEG_ONE 0xbf800000u
#define FP_POS_TWO 0x40000000u
#define FP_POS_HALF 0x3f000000u
#define FP_POS_FOUR 0x40800000u
#define FP_POS_ONE_HALF 0x3fc00000u
#define FP_NEG_ONE_HALF 0xbfc00000u
#define FP_POS_INF 0x7f800000u
#define FP_QNAN 0x7fc00000u
#define FP_SNAN 0x7f800001u
#define FP_MAX_FINITE 0x7f7fffffu
#define FP_TINY_POSITIVE 0x33800000u /* 2^-24 */

#define FP_MIN_NORMAL 0x00800000u
#define FP_MAX_SUBNORMAL 0x007fffffu
#define FP_MIN_SUBNORMAL 0x00000001u
#define FP_SUBNORMAL_TWO 0x00000002u
#define FP_SUBNORMAL_HALF_MIN_NORMAL 0x00400000u

#define DP_POS_ZERO 0x0000000000000000ull
#define DP_NEG_ZERO 0x8000000000000000ull
#define DP_POS_ONE 0x3ff0000000000000ull
#define DP_NEG_ONE 0xbff0000000000000ull
#define DP_POS_TWO 0x4000000000000000ull
#define DP_POS_HALF 0x3fe0000000000000ull
#define DP_POS_FOUR 0x4010000000000000ull
#define DP_POS_ONE_HALF 0x3ff8000000000000ull
#define DP_NEG_ONE_HALF 0xbff8000000000000ull
#define DP_POS_INF 0x7ff0000000000000ull
#define DP_QNAN 0x7ff8000000000000ull
#define DP_SNAN 0x7ff0000000000001ull
#define DP_MAX_FINITE 0x7fefffffffffffffull
#define DP_TINY_POSITIVE 0x3ca0000000000000ull /* 2^-53 */

#define DP_MIN_NORMAL 0x0010000000000000ull
#define DP_MAX_SUBNORMAL 0x000fffffffffffffull
#define DP_MIN_SUBNORMAL 0x0000000000000001ull
#define DP_SUBNORMAL_TWO 0x0000000000000002ull
#define DP_SUBNORMAL_HALF_MIN_NORMAL 0x0008000000000000ull

static volatile uint32_t scratch[2];
static volatile uint64_t scratch64[2] __attribute__((aligned(8)));
static uint32_t tests_passed;
static uint32_t tests_failed;

static void test_u32(const char *name, uint64_t got, uint32_t expected)
{
    uint64_t extended = (uint64_t) (int64_t) (int32_t) expected;
    if (got == extended) {
        tests_passed++;
        uart_printf("\n[PASS] %s", name);
        return;
    }
    tests_failed++;
    uart_printf("\n[FAIL] %s: got 0x%016lx expected 0x%016lx", name, got, extended);
}

static void test_xlen(const char *name, int64_t got, int64_t expected)
{
    if (got == expected) {
        tests_passed++;
        uart_printf("\n[PASS] %s", name);
        return;
    }
    tests_failed++;
    uart_printf("\n[FAIL] %s: got %ld expected %ld", name, (long) got, (long) expected);
}

static void test_u64(const char *name, uint64_t got, uint64_t expected)
{
    if (got == expected) {
        tests_passed++;
        uart_printf("\n[PASS] %s", name);
        return;
    }
    tests_failed++;
    uart_printf("\n[FAIL] %s: got 0x%08x%08x expected 0x%08x%08x",
                name,
                (unsigned) (got >> 32),
                (unsigned) got,
                (unsigned) (expected >> 32),
                (unsigned) expected);
}

static inline uint64_t fadd_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fadd.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fadd_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fadd.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fsub_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fsub.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fsub_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fsub.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fmul_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fmul.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fmul_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fmul.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fdiv_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fdiv.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fdiv_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fdiv.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fsqrt_u32(uint32_t a)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fsqrt.s ft1, ft0\n\t"
                     "fmv.x.w %0, ft1"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0", "ft1");
    return result;
}

static inline uint64_t fsqrt_u64(uint64_t a)
{
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fsqrt.d ft1, ft0\n\t"
                     "fsd ft1, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "memory");
    return scratch64[0];
}

static inline uint64_t fmadd_u32(uint32_t a, uint32_t b, uint32_t c)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fmv.w.x ft2, %3\n\t"
                     "fmadd.s ft3, ft0, ft1, ft2\n\t"
                     "fmv.x.w %0, ft3"
                     : "=r"(result)
                     : "r"(a), "r"(b), "r"(c)
                     : "ft0", "ft1", "ft2", "ft3");
    return result;
}

static inline uint64_t fmadd_u64(uint64_t a, uint64_t b, uint64_t c)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fld ft2, 0(%1)\n\t"
                     "fmadd.d ft3, ft0, ft1, ft2\n\t"
                     "fsd ft3, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0]), PTR_ASM_REG(&c)
                     : "ft0", "ft1", "ft2", "ft3", "memory");
    return scratch64[0];
}

static inline uint64_t fmin_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fmin.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fmin_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fmin.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fmax_u32(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fmax.s ft2, ft0, ft1\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fmax_u64(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fmax.d ft2, ft0, ft1\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fcvt_s_w(int32_t a)
{
    uint64_t result;
    __asm__ volatile("fcvt.s.w ft0, %1\n\t"
                     "fmv.x.w %0, ft0"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline uint64_t fcvt_d_w(int32_t a)
{
    scratch64[0] = 0;
    __asm__ volatile("fcvt.d.w ft0, %1\n\t"
                     "fsd ft0, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0]), "r"(a)
                     : "ft0", "memory");
    return scratch64[0];
}

static inline int64_t fcvt_w_s(uint32_t a)
{
    int64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fcvt.w.s %0, ft0"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_d(uint64_t a)
{
    int64_t result;
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%1)\n\t"
                     "fcvt.w.d %0, ft0"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_s_rup(uint32_t a)
{
    int64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fcvt.w.s %0, ft0, rup"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_d_rup(uint64_t a)
{
    int64_t result;
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%1)\n\t"
                     "fcvt.w.d %0, ft0, rup"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_s_rdn(uint32_t a)
{
    int64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fcvt.w.s %0, ft0, rdn"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_d_rdn(uint64_t a)
{
    int64_t result;
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%1)\n\t"
                     "fcvt.w.d %0, ft0, rdn"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_s_rtz(uint32_t a)
{
    int64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fcvt.w.s %0, ft0, rtz"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_d_rtz(uint64_t a)
{
    int64_t result;
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%1)\n\t"
                     "fcvt.w.d %0, ft0, rtz"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_s_rmm(uint32_t a)
{
    int64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fcvt.w.s %0, ft0, rmm"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0");
    return result;
}

static inline int64_t fcvt_w_d_rmm(uint64_t a)
{
    int64_t result;
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%1)\n\t"
                     "fcvt.w.d %0, ft0, rmm"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0");
    return result;
}

static inline uint64_t fadd_rtz(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fadd.s ft2, ft0, ft1, rtz\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fadd_d_rtz(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fadd.d ft2, ft0, ft1, rtz\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fadd_rup(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fadd.s ft2, ft0, ft1, rup\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fadd_d_rup(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fadd.d ft2, ft0, ft1, rup\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint64_t fadd_rdn(uint32_t a, uint32_t b)
{
    uint64_t result;
    __asm__ volatile("fmv.w.x ft0, %1\n\t"
                     "fmv.w.x ft1, %2\n\t"
                     "fadd.s ft2, ft0, ft1, rdn\n\t"
                     "fmv.x.w %0, ft2"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1", "ft2");
    return result;
}

static inline uint64_t fadd_d_rdn(uint64_t a, uint64_t b)
{
    scratch64[0] = a;
    scratch64[1] = b;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fld ft1, 8(%0)\n\t"
                     "fadd.d ft2, ft0, ft1, rdn\n\t"
                     "fsd ft2, 0(%0)\n\t"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "ft1", "ft2", "memory");
    return scratch64[0];
}

static inline uint32_t flw_fsw_roundtrip(uint32_t a)
{
    uint32_t result;
    scratch[0] = a;
    __asm__ volatile("flw ft0, 0(%1)\n\t"
                     "fsw ft0, 4(%1)\n\t"
                     "fence rw, rw\n\t"
                     "lw %0, 4(%1)"
                     : "=r"(result)
                     : PTR_ASM_REG(&scratch[0])
                     : "ft0", "memory");
    return result;
}

static inline uint64_t fld_fsd_roundtrip(uint64_t a)
{
    scratch64[0] = a;
    __asm__ volatile("fld ft0, 0(%0)\n\t"
                     "fsd ft0, 8(%0)\n\t"
                     "fence rw, rw"
                     :
                     : PTR_ASM_REG(&scratch64[0])
                     : "ft0", "memory");
    return scratch64[1];
}

static inline int64_t fcvt_l_d(uint64_t a)
{
    int64_t result;
    __asm__ volatile("fmv.d.x ft0, %1\n\tfcvt.l.d %0, ft0" : "=r"(result) : "r"(a) : "ft0");
    return result;
}

static inline uint64_t fcvt_s_d(uint64_t a)
{
    uint64_t result;
    __asm__ volatile("fmv.d.x ft0, %1\n\tfcvt.s.d ft1, ft0\n\tfmv.x.w %0, ft1"
                     : "=r"(result)
                     : "r"(a)
                     : "ft0", "ft1");
    return result;
}

static inline unsigned feq_u32(uint32_t a, uint32_t b)
{
    unsigned result;
    __asm__ volatile("fmv.w.x ft0, %1\n\tfmv.w.x ft1, %2\n\tfeq.s %0, ft0, ft1"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1");
    return result;
}

static inline unsigned feq_u64(uint64_t a, uint64_t b)
{
    unsigned result;
    __asm__ volatile("fmv.d.x ft0, %1\n\tfmv.d.x ft1, %2\n\tfeq.d %0, ft0, ft1"
                     : "=r"(result)
                     : "r"(a), "r"(b)
                     : "ft0", "ft1");
    return result;
}

static unsigned flags(void)
{
    unsigned result;
    __asm__ volatile("frflags %0" : "=r"(result));
    return result;
}

static void check_flags(void)
{
    /* Observe flags before any helper calls, including the UART reports. */
#define ISOLATED(name, op, expected)                                                               \
    do {                                                                                           \
        __asm__ volatile("fsflags zero");                                                          \
        (void) (op);                                                                               \
        test_u32(name, flags(), expected);                                                         \
    } while (0)
    ISOLATED("fmul.s exact tiny", fmul_u32(FP_MIN_NORMAL, FP_POS_HALF), 0);
    ISOLATED("fdiv.s UF|NX", fdiv_u32(FP_MIN_SUBNORMAL, FP_POS_TWO), 3);
    ISOLATED("fsqrt.s NV", fsqrt_u32(FP_NEG_ONE), 16);
    ISOLATED("fadd.s OF|NX", fadd_u32(FP_MAX_FINITE, FP_MAX_FINITE), 0x05);
    ISOLATED("fmul.s OF|NX", fmul_u32(FP_MAX_FINITE, FP_POS_TWO), 0x05);
    ISOLATED("fmadd.s OF|NX", fmadd_u32(FP_MAX_FINITE, FP_POS_TWO, FP_POS_ZERO), 0x05);
    ISOLATED("fdiv.s DZ", fdiv_u32(FP_POS_ONE, FP_POS_ZERO), 0x08);
    ISOLATED("fadd.s NX", fadd_u32(FP_POS_ONE, FP_TINY_POSITIVE), 0x01);
    ISOLATED("fmadd.s NX", fmadd_u32(FP_POS_ONE, FP_POS_ONE, FP_TINY_POSITIVE), 0x01);
    ISOLATED("fadd.s exact", fadd_u32(FP_POS_ONE, FP_POS_TWO), 0);
    ISOLATED("fcvt.w.s overflow NV", fcvt_w_s(FP_MAX_FINITE), 0x10);
    ISOLATED("fcvt.w.s NX", fcvt_w_s(FP_POS_ONE_HALF), 0x01);
    ISOLATED("fadd.s sNaN NV", fadd_u32(FP_SNAN, FP_POS_ONE), 0x10);
    ISOLATED("fmul.s sNaN NV", fmul_u32(FP_SNAN, FP_POS_ONE), 0x10);
    ISOLATED("fmin.s sNaN NV", fmin_u32(FP_SNAN, FP_POS_ONE), 0x10);
    ISOLATED("feq.s sNaN NV", feq_u32(FP_SNAN, FP_POS_ONE), 0x10);
    ISOLATED("feq.s quiet NaN", feq_u32(FP_QNAN, FP_POS_ONE), 0);

    ISOLATED("fmul.d exact tiny", fmul_u64(DP_MIN_NORMAL, DP_POS_HALF), 0);
    ISOLATED("fdiv.d UF|NX", fdiv_u64(DP_MIN_SUBNORMAL, DP_POS_TWO), 3);
    ISOLATED("fsqrt.d NV", fsqrt_u64(DP_NEG_ONE), 16);
    ISOLATED("fadd.d OF|NX", fadd_u64(DP_MAX_FINITE, DP_MAX_FINITE), 0x05);
    ISOLATED("fmul.d OF|NX", fmul_u64(DP_MAX_FINITE, DP_POS_TWO), 0x05);
    ISOLATED("fmadd.d OF|NX", fmadd_u64(DP_MAX_FINITE, DP_POS_TWO, DP_POS_ZERO), 0x05);
    ISOLATED("fdiv.d DZ", fdiv_u64(DP_POS_ONE, DP_POS_ZERO), 0x08);
    ISOLATED("fadd.d NX", fadd_u64(DP_POS_ONE, DP_TINY_POSITIVE), 0x01);
    ISOLATED("fmadd.d NX", fmadd_u64(DP_POS_ONE, DP_POS_ONE, DP_TINY_POSITIVE), 0x01);
    ISOLATED("fadd.d exact", fadd_u64(DP_POS_ONE, DP_POS_TWO), 0);
    ISOLATED("fcvt.l.d overflow NV", fcvt_l_d(DP_MAX_FINITE), 0x10);
    ISOLATED("fcvt.l.d NX", fcvt_l_d(DP_POS_ONE_HALF), 0x01);
    ISOLATED("fcvt.s.d OF|NX", fcvt_s_d(DP_MAX_FINITE), 0x05);
    ISOLATED("fcvt.s.d UF|NX", fcvt_s_d(DP_MIN_NORMAL), 0x03);
    ISOLATED("fadd.d sNaN NV", fadd_u64(DP_SNAN, DP_POS_ONE), 0x10);
    ISOLATED("fmul.d sNaN NV", fmul_u64(DP_SNAN, DP_POS_ONE), 0x10);
    ISOLATED("fmin.d sNaN NV", fmin_u64(DP_SNAN, DP_POS_ONE), 0x10);
    ISOLATED("feq.d sNaN NV", feq_u64(DP_SNAN, DP_POS_ONE), 0x10);
    ISOLATED("feq.d quiet NaN", feq_u64(DP_QNAN, DP_POS_ONE), 0);
#undef ISOLATED
    __asm__ volatile("fsflags zero");
    (void) fdiv_u32(FP_MIN_SUBNORMAL, FP_POS_TWO);
    (void) fsqrt_u32(FP_NEG_ONE);
    test_u32("S accrued UF|NX|NV", flags(), 0x13);
    __asm__ volatile("fsflags zero");
    (void) fdiv_u64(DP_MIN_SUBNORMAL, DP_POS_TWO);
    (void) fsqrt_u64(DP_NEG_ONE);
    test_u32("D accrued UF|NX|NV", flags(), 0x13);

    /* Accrue across precisions, then prove exact results preserve all five flags. */
    __asm__ volatile("fsflags zero");
    (void) fdiv_u32(FP_MIN_SUBNORMAL, FP_POS_TWO);
    (void) fmul_u64(DP_MAX_FINITE, DP_POS_TWO);
    (void) fdiv_u32(FP_POS_ONE, FP_POS_ZERO);
    (void) fsqrt_u64(DP_NEG_ONE);
    unsigned accrued = flags();
    (void) fadd_u32(FP_POS_ONE, FP_POS_TWO);
    (void) fmul_u64(DP_POS_ONE, DP_POS_TWO);
    unsigned preserved = flags();
    test_u32("accrued NV|DZ|OF|UF|NX", accrued, 0x1F);
    test_u32("sticky after exact S and D", preserved, 0x1F);
}

int main(void)
{
    uart_printf("\n=== FPU Compliance Test ===\n");

    __asm__ volatile("csrw frm, zero");
    check_flags();
    __asm__ volatile("csrw fflags, zero");

    uart_printf("\n-- Load/Store --\n");
    test_u32("fsw/flw roundtrip subnormal", flw_fsw_roundtrip(FP_MIN_SUBNORMAL), FP_MIN_SUBNORMAL);

    uart_printf("\n-- Add/Sub --\n");
    test_u32(
        "fadd min_sub + min_sub", fadd_u32(FP_MIN_SUBNORMAL, FP_MIN_SUBNORMAL), FP_SUBNORMAL_TWO);
    test_u32("fadd max_sub + min_sub", fadd_u32(FP_MAX_SUBNORMAL, FP_MIN_SUBNORMAL), FP_MIN_NORMAL);
    test_u32(
        "fsub min_normal - max_sub", fsub_u32(FP_MIN_NORMAL, FP_MAX_SUBNORMAL), FP_MIN_SUBNORMAL);

    uart_printf("\n-- Multiply --\n");
    test_u32("fmul min_normal * 0.5",
             fmul_u32(FP_MIN_NORMAL, FP_POS_HALF),
             FP_SUBNORMAL_HALF_MIN_NORMAL);
    test_u32("fmul min_sub * 2.0", fmul_u32(FP_MIN_SUBNORMAL, FP_POS_TWO), FP_SUBNORMAL_TWO);

    uart_printf("\n-- Divide --\n");
    test_u32(
        "fdiv min_normal / 2.0", fdiv_u32(FP_MIN_NORMAL, FP_POS_TWO), FP_SUBNORMAL_HALF_MIN_NORMAL);
    test_u32("fdiv min_sub / 2.0", fdiv_u32(FP_MIN_SUBNORMAL, FP_POS_TWO), FP_POS_ZERO);

    uart_printf("\n-- Sqrt --\n");
    test_u32("fsqrt 4.0", fsqrt_u32(FP_POS_FOUR), FP_POS_TWO);
    test_u32("fsqrt -1 -> qNaN", fsqrt_u32(FP_NEG_ONE), FP_QNAN);

    uart_printf("\n-- Fused Multiply-Add --\n");
    /* FMA case where fused result differs from mul+add */
    test_u32("fmadd fused rounding", fmadd_u32(0xbf51b96du, 0x407985cau, 0x4077c566u), 0x3f2d69c1u);

    uart_printf("\n-- Min/Max --\n");
    test_u32("fmin +0,-0 -> -0", fmin_u32(FP_POS_ZERO, FP_NEG_ZERO), FP_NEG_ZERO);
    test_u32("fmax +0,-0 -> +0", fmax_u32(FP_POS_ZERO, FP_NEG_ZERO), FP_POS_ZERO);
    test_u32("fmin NaN,1 -> 1", fmin_u32(FP_QNAN, FP_POS_ONE), FP_POS_ONE);
    test_u32("fmax NaN,1 -> 1", fmax_u32(FP_QNAN, FP_POS_ONE), FP_POS_ONE);

    uart_printf("\n-- Conversions --\n");
    test_u32("fcvt.s.w 16777217", fcvt_s_w(16777217), 0x4b800000u);
    test_xlen("fcvt.w.s 1.5 -> 2", fcvt_w_s(FP_POS_ONE_HALF), 2);
    test_xlen("fcvt.w.s -1.5 -> -2", fcvt_w_s(FP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.s min_sub (RUP)", fcvt_w_s_rup(FP_MIN_SUBNORMAL), 1);

    uart_printf("\n-- Rounding Modes (FCVT.W.S) --\n");
    /* 1.5 with different rounding modes */
    test_xlen("fcvt.w.s 1.5 RNE -> 2", fcvt_w_s(FP_POS_ONE_HALF), 2);     /* ties to even */
    test_xlen("fcvt.w.s 1.5 RTZ -> 1", fcvt_w_s_rtz(FP_POS_ONE_HALF), 1); /* toward zero */
    test_xlen("fcvt.w.s 1.5 RDN -> 1", fcvt_w_s_rdn(FP_POS_ONE_HALF), 1); /* toward -inf */
    test_xlen("fcvt.w.s 1.5 RUP -> 2", fcvt_w_s_rup(FP_POS_ONE_HALF), 2); /* toward +inf */
    test_xlen("fcvt.w.s 1.5 RMM -> 2", fcvt_w_s_rmm(FP_POS_ONE_HALF), 2); /* ties to max mag */

    /* -1.5 with different rounding modes */
    test_xlen("fcvt.w.s -1.5 RNE -> -2", fcvt_w_s(FP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.s -1.5 RTZ -> -1", fcvt_w_s_rtz(FP_NEG_ONE_HALF), -1);
    test_xlen("fcvt.w.s -1.5 RDN -> -2", fcvt_w_s_rdn(FP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.s -1.5 RUP -> -1", fcvt_w_s_rup(FP_NEG_ONE_HALF), -1);
    test_xlen("fcvt.w.s -1.5 RMM -> -2", fcvt_w_s_rmm(FP_NEG_ONE_HALF), -2);

    /* 2.5: ties-to-even against ties-to-max-magnitude */
#define FP_POS_TWO_HALF 0x40200000u                                       /* 2.5f */
#define FP_NEG_TWO_HALF 0xc0200000u                                       /* -2.5f */
    test_xlen("fcvt.w.s 2.5 RNE -> 2", fcvt_w_s(FP_POS_TWO_HALF), 2);     /* even is 2 */
    test_xlen("fcvt.w.s 2.5 RMM -> 3", fcvt_w_s_rmm(FP_POS_TWO_HALF), 3); /* max mag is 3 */
    test_xlen("fcvt.w.s -2.5 RNE -> -2", fcvt_w_s(FP_NEG_TWO_HALF), -2);
    test_xlen("fcvt.w.s -2.5 RMM -> -3", fcvt_w_s_rmm(FP_NEG_TWO_HALF), -3);

    uart_printf("\n-- Rounding Modes (FADD.S) --\n");
    /* 1.0 + 2^-24 lies exactly halfway between 1.0 and 1.0 + ulp (ulp = 2^-23). */
    /* 1.0 + 2^-24:
     * - RNE: 1.0 (tie to even; the mantissa LSB of 1.0 is 0)
     * - RTZ: 1.0
     * - RDN: 1.0
     * - RUP: 1.0 + ulp = 0x3f800001
     */
    test_u32("fadd 1+tiny RNE -> 1", fadd_u32(FP_POS_ONE, FP_TINY_POSITIVE), FP_POS_ONE);
    test_u32("fadd 1+tiny RTZ -> 1", fadd_rtz(FP_POS_ONE, FP_TINY_POSITIVE), FP_POS_ONE);
    test_u32("fadd 1+tiny RDN -> 1", fadd_rdn(FP_POS_ONE, FP_TINY_POSITIVE), FP_POS_ONE);
    test_u32("fadd 1+tiny RUP -> 1+ulp", fadd_rup(FP_POS_ONE, FP_TINY_POSITIVE), 0x3f800001u);

    /* -1.0 - 2^-24 is the mirror image: RDN moves away from zero, RUP does not. */
    test_u32("fadd -1-tiny RDN -> -1-ulp", fadd_rdn(FP_NEG_ONE, 0xb3800000u), 0xbf800001u);
    test_u32("fadd -1-tiny RUP -> -1", fadd_rup(FP_NEG_ONE, 0xb3800000u), FP_NEG_ONE);

    uart_printf("\n=== Double-Precision Tests ===\n");

    uart_printf("\n-- Load/Store (Double) --\n");
    test_u64("fsd/fld roundtrip subnormal", fld_fsd_roundtrip(DP_MIN_SUBNORMAL), DP_MIN_SUBNORMAL);

    uart_printf("\n-- Add/Sub (Double) --\n");
    test_u64(
        "fadd min_sub + min_sub", fadd_u64(DP_MIN_SUBNORMAL, DP_MIN_SUBNORMAL), DP_SUBNORMAL_TWO);
    test_u64("fadd max_sub + min_sub", fadd_u64(DP_MAX_SUBNORMAL, DP_MIN_SUBNORMAL), DP_MIN_NORMAL);
    test_u64(
        "fsub min_normal - max_sub", fsub_u64(DP_MIN_NORMAL, DP_MAX_SUBNORMAL), DP_MIN_SUBNORMAL);

    uart_printf("\n-- Multiply (Double) --\n");
    test_u64("fmul min_normal * 0.5",
             fmul_u64(DP_MIN_NORMAL, DP_POS_HALF),
             DP_SUBNORMAL_HALF_MIN_NORMAL);
    test_u64("fmul min_sub * 2.0", fmul_u64(DP_MIN_SUBNORMAL, DP_POS_TWO), DP_SUBNORMAL_TWO);

    uart_printf("\n-- Divide (Double) --\n");
    test_u64(
        "fdiv min_normal / 2.0", fdiv_u64(DP_MIN_NORMAL, DP_POS_TWO), DP_SUBNORMAL_HALF_MIN_NORMAL);
    test_u64("fdiv min_sub / 2.0", fdiv_u64(DP_MIN_SUBNORMAL, DP_POS_TWO), DP_POS_ZERO);

    uart_printf("\n-- Sqrt (Double) --\n");
    test_u64("fsqrt 4.0", fsqrt_u64(DP_POS_FOUR), DP_POS_TWO);
    test_u64("fsqrt -1 -> qNaN", fsqrt_u64(DP_NEG_ONE), DP_QNAN);

    uart_printf("\n-- Fused Multiply-Add (Double) --\n");
    test_u64("fmadd 1.5*2+0.5",
             fmadd_u64(DP_POS_ONE_HALF, DP_POS_TWO, DP_POS_HALF),
             0x400c000000000000ull); /* 3.5 */

    uart_printf("\n-- Min/Max (Double) --\n");
    test_u64("fmin +0,-0 -> -0", fmin_u64(DP_POS_ZERO, DP_NEG_ZERO), DP_NEG_ZERO);
    test_u64("fmax +0,-0 -> +0", fmax_u64(DP_POS_ZERO, DP_NEG_ZERO), DP_POS_ZERO);
    test_u64("fmin NaN,1 -> 1", fmin_u64(DP_QNAN, DP_POS_ONE), DP_POS_ONE);
    test_u64("fmax NaN,1 -> 1", fmax_u64(DP_QNAN, DP_POS_ONE), DP_POS_ONE);

    uart_printf("\n-- Conversions (Double) --\n");
    test_u64("fcvt.d.w 16777217", fcvt_d_w(16777217), 0x4170000010000000ull);
    test_xlen("fcvt.w.d 1.5 -> 2", fcvt_w_d(DP_POS_ONE_HALF), 2);
    test_xlen("fcvt.w.d -1.5 -> -2", fcvt_w_d(DP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.d min_sub (RUP)", fcvt_w_d_rup(DP_MIN_SUBNORMAL), 1);

    uart_printf("\n-- Rounding Modes (FCVT.W.D) --\n");
    test_xlen("fcvt.w.d 1.5 RNE -> 2", fcvt_w_d(DP_POS_ONE_HALF), 2);
    test_xlen("fcvt.w.d 1.5 RTZ -> 1", fcvt_w_d_rtz(DP_POS_ONE_HALF), 1);
    test_xlen("fcvt.w.d 1.5 RDN -> 1", fcvt_w_d_rdn(DP_POS_ONE_HALF), 1);
    test_xlen("fcvt.w.d 1.5 RUP -> 2", fcvt_w_d_rup(DP_POS_ONE_HALF), 2);
    test_xlen("fcvt.w.d 1.5 RMM -> 2", fcvt_w_d_rmm(DP_POS_ONE_HALF), 2);

    test_xlen("fcvt.w.d -1.5 RNE -> -2", fcvt_w_d(DP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.d -1.5 RTZ -> -1", fcvt_w_d_rtz(DP_NEG_ONE_HALF), -1);
    test_xlen("fcvt.w.d -1.5 RDN -> -2", fcvt_w_d_rdn(DP_NEG_ONE_HALF), -2);
    test_xlen("fcvt.w.d -1.5 RUP -> -1", fcvt_w_d_rup(DP_NEG_ONE_HALF), -1);
    test_xlen("fcvt.w.d -1.5 RMM -> -2", fcvt_w_d_rmm(DP_NEG_ONE_HALF), -2);

#define DP_POS_TWO_HALF 0x4004000000000000ull /* 2.5 */
#define DP_NEG_TWO_HALF 0xc004000000000000ull /* -2.5 */
    test_xlen("fcvt.w.d 2.5 RNE -> 2", fcvt_w_d(DP_POS_TWO_HALF), 2);
    test_xlen("fcvt.w.d 2.5 RMM -> 3", fcvt_w_d_rmm(DP_POS_TWO_HALF), 3);
    test_xlen("fcvt.w.d -2.5 RNE -> -2", fcvt_w_d(DP_NEG_TWO_HALF), -2);
    test_xlen("fcvt.w.d -2.5 RMM -> -3", fcvt_w_d_rmm(DP_NEG_TWO_HALF), -3);

    uart_printf("\n-- Rounding Modes (FADD.D) --\n");
    test_u64("fadd 1+tiny RNE -> 1", fadd_u64(DP_POS_ONE, DP_TINY_POSITIVE), DP_POS_ONE);
    test_u64("fadd 1+tiny RTZ -> 1", fadd_d_rtz(DP_POS_ONE, DP_TINY_POSITIVE), DP_POS_ONE);
    test_u64("fadd 1+tiny RDN -> 1", fadd_d_rdn(DP_POS_ONE, DP_TINY_POSITIVE), DP_POS_ONE);
    test_u64("fadd 1+tiny RUP -> 1+ulp",
             fadd_d_rup(DP_POS_ONE, DP_TINY_POSITIVE),
             0x3ff0000000000001ull);

    test_u64("fadd -1-tiny RDN -> -1-ulp",
             fadd_d_rdn(DP_NEG_ONE, 0xbca0000000000000ull),
             0xbff0000000000001ull);
    test_u64("fadd -1-tiny RUP -> -1", fadd_d_rup(DP_NEG_ONE, 0xbca0000000000000ull), DP_NEG_ONE);

    uart_printf("\nResults: %lu passed, %lu failed\n",
                (unsigned long) tests_passed,
                (unsigned long) tests_failed);
    if (tests_failed == 0) {
        uart_printf("\n<<PASS>>\n");
    } else {
        uart_printf("\n<<FAIL>>\n");
    }

    for (;;)
        ;

    return 0;
}
