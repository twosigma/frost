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

/* CSR observations immediately after retired, queued vector work. */
#include "../vec_common/vec_vtype.h"
#include "uart.h"
#include <stdint.h>

#define STR_(x) #x
#define STR(x) STR_(x)
#define OPV(f6, vs2, vs1, f3, vd)                                                                  \
    (((f6) << 26) | (1 << 25) | ((vs2) << 20) | ((vs1) << 15) | ((f3) << 12) | ((vd) << 7) | 0x57)
#define WORD(x) ".word " STR(x) "\n"
#define CFG(vt) ".insn i 0x57, 7, t0, x0, " STR(vt) "\n"
#define LONG_DIV CFG(3) WORD(OPV(0x20, 8, 16, 2, 24))
#define SAT CFG(0) WORD(OPV(0x20, 1, 1, 0, 3))
#define FP_DIV CFG(16) WORD(OPV(0x20, 1, 2, 1, 3))
#define DRAIN WORD(OPV(0x10, 3, 0, 2, 6)) /* vmv.x.s t1, v3; no FP or VS dirty write. */
#define STATE_MASK ((3ul << 13) | (3ul << 9))
#define CLEAN_STATE ((2ul << 13) | (2ul << 9))
#define STATUS_MASK ((1ul << 63) | (3ul << 13) | (3ul << 9))
static unsigned checks, failures;

static void check(const char *name, unsigned long got, unsigned long expected)
{
    checks++;
    if (got != expected) {
        failures++;
        uart_printf("FAIL %s: got %lx expected %lx\r\n", name, got, expected);
    }
}

static void operands(unsigned long bits)
{
    register unsigned long a0 __asm__("a0") = bits;
    __asm__ volatile(CFG(16) WORD(OPV(0x17, 0, 10, 4, 1)) WORD(OPV(0x17, 0, 0, 3, 2))
                     :
                     : "r"(a0)
                     : "t0", "memory");
}

#define SAT_LAST WORD(OPV(0x20, 8, 1, 3, 16)) /* vsaddu.vi v16, v8, 1 */
static volatile unsigned long ecall_cause, ecall_vxsat;

__attribute__((naked, aligned(4))) static void capture_ecall_vxsat(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "lla t1, ecall_cause\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, vxsat\n"
                     "lla t1, ecall_vxsat\n"
                     "sd t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "addi t0, t0, 4\n"
                     "csrw mepc, t0\n"
                     "mret");
}

static void last_element_saturation(void)
{
    unsigned long sat, csr, saved_mtvec;
    /* Slide 255 into the final byte of an otherwise all-ones m8 group.
     * The older divide and vsaddu have distinct destinations. */
    __asm__ volatile(CFG(3) WORD(OPV(0x17, 0, 1, 3, 8)) "li t1, 255\n" WORD(OPV(0x0f, 8, 6, 6, 8))
                     :
                     :
                     : "t0", "t1", "memory");
    __asm__ volatile("csrwi vcsr, 4\n" LONG_DIV SAT_LAST "csrr %0, vxsat\ncsrr %1, vcsr"
                     : "=r"(sat), "=r"(csr)
                     :
                     : "t0", "memory");
    check("last VLMAX element sets vxsat", sat, 1);
    check("last VLMAX element sets vcsr.vxsat with vxrm preserved", csr, 5);
    __asm__ volatile("csrwi vcsr, 0\n" LONG_DIV SAT_LAST "csrrci %0, vcsr, 1\ncsrr %1, vcsr"
                     : "=r"(sat), "=r"(csr)
                     :
                     : "t0", "memory");
    check("vcsr clear returns the last element's saturation", sat, 1);
    check("vcsr reads zero after clearing saturation", csr, 0);

    __asm__ volatile("csrrw %0, mtvec, %1\n"
                     "csrwi vxsat, 0\n" LONG_DIV SAT_LAST "ecall"
                     : "=&r"(saved_mtvec)
                     : "r"(capture_ecall_vxsat)
                     : "t0", "t1", "memory");
    __asm__ volatile("csrw mtvec, %0" : : "r"(saved_mtvec) : "memory");
    check("ecall enters the saturation handler", ecall_cause, 11);
    check("ecall handler sees the last element's saturation", ecall_vxsat, 1);

    /* Counter 4 records retired branch mispredictions. Train one branch PC
     * to fall through to vsaddu, then take it and check that it mispredicted. */
    __asm__ volatile("csrwi mhpmevent4, 4\ncsrci mcountinhibit, 16" ::: "memory");
#pragma GCC unroll 1
    for (unsigned i = 0; i < 9; i++) {
        const unsigned long one = 0x3ff0000000000000ul;
        unsigned long before, after;
        __asm__ volatile("csrwi vxsat, 0\ncsrr %[before], mhpmcounter4\n"
                         "fmv.d.x ft0, %[input]\nfmv.d.x ft1, %[one]\nfdiv.d ft0, ft0, ft1\n"
                         "fmv.x.d t1, ft0\nbnez t1, 1f\n" SAT_LAST
                         "1: csrr %[sat], vxsat\ncsrr %[after], mhpmcounter4"
                         : [sat] "=r"(sat), [before] "=&r"(before), [after] "=r"(after)
                         : [input] "r"(i == 8 ? one : 0), [one] "r"(one)
                         : "ft0", "ft1", "t1", "memory");
        check(i == 8 ? "wrong-path last-element saturation is discarded"
                     : "fall-through last-element saturation",
              sat,
              i == 8 ? 0 : 1);
        if (i == 8)
            check("the branch over the last-element add mispredicted", after - before, 1);
    }
}

#define CFG_AVL4(vt) WORD((3 << 30) | ((vt) << 20) | (4 << 15) | (7 << 12) | 0x57)
#define SLIDE_DOWN_FP32 WORD(OPV(0x0f, 4, 6, 6, 4))             /* vslide1down.vx v4, v4, t1 */
#define NARROW_MASKED WORD(OPV(0x12, 4, 20, 1, 3) & ~(1 << 25)) /* vfncvt.f.f.w v3, v4, v0.t */

static void last_active_narrow_flags(void)
{
    /* FP32 values at indices 1 and 3 are halfway between FP16 values.
     * Index 1 is always masked, while index 3 is the last active element
     * in the second trial. The other inputs are exactly representable. */
    __asm__ volatile(CFG_AVL4(17) /* e32, m2 */
                     "mv t1, %0\n"
                     ".insn r 0x57, 4, 0x2f, x4, t1, x0\n" /* vmv.v.x v4, t1 */
                     "mv t1, %1\n" SLIDE_DOWN_FP32 "mv t1, %0\n" SLIDE_DOWN_FP32
                     "mv t1, %1\n" SLIDE_DOWN_FP32
                     :
                     : "r"(0x3f800000ul), "r"(0x3f801000ul)
                     : "t1", "memory");
    for (unsigned last_active = 0; last_active < 2; last_active++) {
        unsigned long old, cleared;
        const unsigned long mask = last_active ? 0xd : 0x5;
        __asm__ volatile(CFG_AVL4(8) "mv t1, %2\n"
                                     ".insn r 0x57, 6, 0x21, x0, t1, x0\n" /* vmv.s.x v0, t1 */
                                     "csrwi frm, 0\ncsrwi fflags, 8\n" LONG_DIV CFG_AVL4(8)
                                         NARROW_MASKED "csrrw %0, fflags, zero\ncsrr %1, fflags"
                         : "=r"(old), "=r"(cleared)
                         : "r"(mask)
                         : "t0", "t1", "memory");
        check(last_active ? "last active narrowing merges NX with seed"
                          : "masked inexact inputs leave only the seed",
              old,
              last_active ? 9 : 8);
        check("fflags reads zero after the swap", cleared, 0);
    }
}

int main(void)
{
    unsigned long got;
    __asm__ volatile("csrs mstatus, %0" : : "r"((3ul << 13) | (3ul << 9)));
    /* The long divide writes v24..v31; the tested operations use v1..v3. */
    __asm__ volatile(CFG(3) WORD(OPV(0x17, 0, 1, 3, 8)) WORD(OPV(0x17, 0, 1, 3, 16))
                     :
                     :
                     : "t0", "memory");
    operands(255);
    __asm__ volatile("csrw vxsat, zero\ncsrwi vxrm, 2\n" LONG_DIV SAT "csrr %0, vxsat"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("vxsat after queued saturation", got, 1);
    __asm__ volatile("csrw vxsat, zero\n" LONG_DIV SAT "csrr %0, vcsr"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("vcsr after queued saturation", got, 5);

    operands(0x3f800000ul); /* 1.0f / +0.0f sets DZ, with no other flags. */
    __asm__ volatile("csrw fcsr, zero\n" LONG_DIV FP_DIV "csrr %0, fflags"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("fflags after queued divide by zero", got, 8);
    __asm__ volatile("csrw fcsr, %1\n" LONG_DIV FP_DIV "csrr %0, fcsr"
                     : "=r"(got)
                     : "r"(2ul << 5)
                     : "t0", "memory");
    check("fcsr after queued divide by zero", got, (2ul << 5) | 8ul);

#define STATUS_CASE(csr)                                                                           \
    __asm__ volatile("csrw fcsr, zero\ncsrc mstatus, %1\ncsrs mstatus, %2\n" LONG_DIV FP_DIV       \
                     "csrr %0, " #csr                                                              \
                     : "=r"(got)                                                                   \
                     : "r"((3ul << 13) | (3ul << 9)), "r"((2ul << 13) | (2ul << 9))                \
                     : "t0", "memory");                                                            \
    check(#csr " FS/VS/SD after queued FP", got &STATUS_MASK, STATUS_MASK)
    STATUS_CASE(mstatus);
    STATUS_CASE(sstatus);

    /* A whole-register move clears vstart when it retires, even
     * when its engine execution waits behind the divide. */
    __asm__ volatile(
        LONG_DIV CFG(0) "csrwi vstart, 1\n" WORD(OPV(0x27, 1, 0, 3, 3)) "csrr %0, vstart"
        : "=r"(got)
        :
        : "t0", "memory");
    check("vstart after queued whole move", got, 0);
    __asm__ volatile(LONG_DIV ".insn i 0x57, 7, t0, %1, 0\ncsrr %0, vl"
                     : "=r"(got)
                     : "r"(5ul)
                     : "t0", "memory");
    check("vl after configuration behind queued divide", got, 5);
    __asm__ volatile(LONG_DIV CFG(16) "csrr %0, vtype" : "=r"(got) : : "t0", "memory");
    check("vtype after configuration behind queued divide", got, vt_expected_vtype(16));

    operands(255);
    __asm__ volatile("csrw vxsat, zero\n" LONG_DIV SAT "csrwi vxrm, 1\ncsrr %0, vxrm"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("vxrm while saturation is pending", got, 1);
    __asm__ volatile("csrr %0, vxsat" : "=r"(got));
    check("saturation survives independent vxrm write", got, 1);

    operands(0x3f800000ul);
    __asm__ volatile("csrw fcsr, zero\n" LONG_DIV FP_DIV "csrwi frm, 2\ncsrr %0, frm"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("frm while vector flags are pending", got, 2);
    /* Exercise independent accesses across the completion window. */
    for (unsigned i = 0; i < 8192; i++)
        __asm__ volatile("csrr t0, frm\ncsrw frm, t0\ncsrsi mstatus, 8\ncsrci mstatus, 8"
                         :
                         :
                         : "t0", "memory");
    __asm__ volatile("csrr %0, fflags" : "=r"(got));
    check("flags survive independent CSR accesses", got, 8);

    /* frm writes themselves dirty FS. Use only MIE writes for the separate
     * Clean-to-Dirty observation, so FP completion must supply the FS update. */
    __asm__ volatile("csrwi frm, 0\ncsrw fflags, zero\ncsrc mstatus, %1\n"
                     "csrs mstatus, %2\ncsrr %0, mstatus"
                     : "=r"(got)
                     : "r"(STATE_MASK), "r"(CLEAN_STATE)
                     : "memory");
    check("status starts Clean before queued FP", got & STATUS_MASK, CLEAN_STATE);
    __asm__ volatile(LONG_DIV FP_DIV : : : "t0", "memory");
    for (unsigned i = 0; i < 8192; i++)
        __asm__ volatile("csrsi mstatus, 8\ncsrci mstatus, 8" : : : "memory");
    __asm__ volatile("csrr %0, mstatus" : "=r"(got));
    check("status survives independent CSR accesses", got & STATUS_MASK, STATUS_MASK);

    /* Drain through the vector result after each clear. A dependent CSR read
     * alone could wait for a late writer and conceal an early CSR write. */
    operands(255);
    __asm__ volatile("csrw vxsat, zero\n" LONG_DIV SAT "csrw vxsat, zero\n" DRAIN "csrr %0, vxsat"
                     : "=r"(got)
                     :
                     : "t0", "t1", "memory");
    check("vxsat clear follows queued saturation", got, 0);
    __asm__ volatile(LONG_DIV SAT "csrc mstatus, %1\n" DRAIN "csrr %0, mstatus"
                     : "=r"(got)
                     : "r"(1ul << 9)
                     : "t0", "t1", "memory");
    check("VS stays Clean after queued saturation and clear", got & (3ul << 9), 2ul << 9);

    operands(0x3f800000ul);
    __asm__ volatile("csrw fflags, zero\n" LONG_DIV FP_DIV "csrw fflags, zero\n" DRAIN
                     "csrr %0, fflags"
                     : "=r"(got)
                     :
                     : "t0", "t1", "memory");
    check("fflags clear follows queued FP", got, 0);
    __asm__ volatile(LONG_DIV FP_DIV "csrc mstatus, %1\n" DRAIN "csrr %0, mstatus"
                     : "=r"(got)
                     : "r"(1ul << 13)
                     : "t0", "t1", "memory");
    check("FS stays Clean after queued FP and clear", got & (3ul << 13), 2ul << 13);

    /* Signed fractional multiply's unique saturating case: -128 * -128. */
    operands(0x80808080ul);
    __asm__ volatile("csrw vxsat, zero\n" LONG_DIV CFG(0)
                         WORD(OPV(0x27, 1, 1, 0, 3)) "csrr %0, vxsat"
                     : "=r"(got)
                     :
                     : "t0", "memory");
    check("vsmul saturation", got, 1);
    __asm__ volatile(DRAIN "mv %0, t1" : "=r"(got) : : "t1", "memory");
    check("vsmul saturated result", got, 127);

#define CLIP_CASE(bits, opcode, expected, name)                                                    \
    do {                                                                                           \
        register unsigned long a0 __asm__("a0") = (bits);                                          \
        __asm__ volatile(CFG(9) WORD(OPV(0x17, 0, 10, 4, 4)) : : "r"(a0) : "t0", "memory");        \
        __asm__ volatile("csrw vxsat, zero\n" LONG_DIV CFG(0)                                      \
                             WORD(OPV(opcode, 4, 0, 3, 3)) "csrr %0, vxsat"                        \
                         : "=r"(got)                                                               \
                         :                                                                         \
                         : "t0", "memory");                                                        \
        check(name " saturation", got, 1);                                                         \
        __asm__ volatile(DRAIN "mv %0, t1" : "=r"(got) : : "t1", "memory");                        \
        check(name " saturated result", got, (expected));                                          \
    } while (0)
    CLIP_CASE(0xfffful, 0x2e, ~0ul, "vnclipu");
    CLIP_CASE(0x7ffful, 0x2f, 127ul, "vnclip");

    /* RNU rounds 3/2 to 2; the later RDN write would instead produce 1. */
    operands(3);
    __asm__ volatile("csrwi vxrm, 0\n" LONG_DIV CFG(0)
                         WORD(OPV(0x2a, 1, 1, 3, 3)) "csrwi vxrm, 2\n" DRAIN "mv %0, t1"
                     : "=r"(got)
                     :
                     : "t0", "t1", "memory");
    check("queued vssrl uses old vxrm", got, 2);
    __asm__ volatile("csrr %0, vxrm" : "=r"(got));
    check("later vxrm write takes effect", got, 2);

    /* 1.0 + 2^-24 ties: RNE keeps 1.0, while the later RUP gives 1+2^-23. */
    operands(0x3f800000ul);
    register unsigned long a0 __asm__("a0") = 0x33800000ul;
    __asm__ volatile(CFG(16) WORD(OPV(0x17, 0, 10, 4, 2)) : : "r"(a0) : "t0", "memory");
    __asm__ volatile("csrwi frm, 0\n" LONG_DIV CFG(16)
                         WORD(OPV(0x00, 1, 2, 1, 3)) "csrwi frm, 3\n" DRAIN "mv %0, t1"
                     : "=r"(got)
                     :
                     : "t0", "t1", "memory");
    check("queued vfadd uses old frm", got, 0x3f800000ul);
    __asm__ volatile("csrr %0, frm" : "=r"(got));
    check("later frm write takes effect", got, 3);
    if (checks != 29)
        failures++;
    last_element_saturation();
    last_active_narrow_flags();
    uart_printf("vector CSR ordering: %u checks, %u failures\r\n%s\r\n",
                checks,
                failures,
                failures ? "<<FAIL>>" : "<<PASS>>");
    return failures != 0;
}
