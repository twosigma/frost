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

    /* Restart-capable scalar insertion clears vstart when it retires, even
     * when its engine execution waits behind the divide. */
    __asm__ volatile(
        LONG_DIV CFG(0) "csrwi vstart, 1\n" WORD(OPV(0x10, 0, 0, 6, 3)) "csrr %0, vstart"
        : "=r"(got)
        :
        : "t0", "memory");
    check("vstart after queued scalar insertion", got, 0);
    __asm__ volatile(LONG_DIV ".insn i 0x57, 7, t0, %1, 0\ncsrr %0, vl"
                     : "=r"(got)
                     : "r"(5ul)
                     : "t0", "memory");
    check("vl after configuration behind queued divide", got, 5);
    __asm__ volatile(LONG_DIV CFG(16) "csrr %0, vtype" : "=r"(got) : : "t0", "memory");
    check("vtype after configuration behind queued divide", got, 16);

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
    __asm__ volatile("csrr %0, mstatus" : "=r"(got));
    check("status survives independent CSR accesses", got & STATUS_MASK, STATUS_MASK);
    if (checks != 14)
        failures++;
    uart_printf("vector CSR ordering: %u checks, %u failures\r\n%s\r\n",
                checks,
                failures,
                failures ? "<<FAIL>>" : "<<PASS>>");
    return failures != 0;
}
