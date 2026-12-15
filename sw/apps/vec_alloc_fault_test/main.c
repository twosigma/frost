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


/* Allocation exceptions must reach the trap handler through the full core. */
#include "../vec_common/vec_test.h"

#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

#define VADD 0x022180d7u   /* vadd.vv v1,v2,v3: VARITH */
#define AES 0xa6812877u    /* vaesem.vs v16,v8: VARITH_C */
#define VFADD 0x0280d857u  /* vfadd.vf v16,v8,ft1: VARITH_F */
#define VMVX 0x42102557u   /* vmv.x.s a0,v1: VTOX */
#define VCPOP 0x42182557u  /* vcpop.m a0,v1: VTOX */
#define VFIRST 0x4218a557u /* vfirst.m a0,v1: VTOX */
#define VFMVF 0x42101557u  /* vfmv.f.s fa0,v1: VTOF */

static unsigned fault_cases;

static void set_type(unsigned long type)
{
    register unsigned long avl __asm__("a0") = 4;
    register unsigned long value __asm__("t0") = type;
    __asm__ volatile(".insn r 0x57, 7, 0x40, zero, a0, t0" : : "r"(avl), "r"(value) : "memory");
}

static void prepare(unsigned long type, unsigned long start, unsigned long rounding)
{
    VT_CSR_WRITE(vstart, start);
    VT_CSR_WRITE(frm, rounding);
    VT_EQ(VT_CSR_READ(vtype), type, "fault setup vtype");
    VT_EQ(VT_CSR_READ(vstart), start, "fault setup vstart");
    VT_EQ(VT_CSR_READ(frm), rounding, "fault setup frm");
    vt_trap_clear();
}

/* The clobbers include the scalar destinations even though trapping must
 * prevent their architectural writes. The saved PC is a separate GPR. */
#define ILLEGAL(word, type, start, rounding)                                                       \
    do {                                                                                           \
        unsigned long fault_pc;                                                                    \
        prepare(type, start, rounding);                                                            \
        __asm__ volatile("lla %0, 1f\n1: .word %1"                                                 \
                         : "=&r"(fault_pc)                                                         \
                         : "i"(word)                                                               \
                         : "a0", "fa0", "memory");                                                 \
        VT_EQ(vt_trap_count, 1, "one allocation-fault trap");                                      \
        VT_EQ(vt_trap_cause, 2, "illegal-instruction cause");                                      \
        VT_EQ(vt_trap_tval, word, "faulting instruction word");                                    \
        VT_EQ(vt_trap_epc, fault_pc, "faulting instruction address");                              \
        VT_EQ(vt_trap_vstart, start, "vstart at trap entry");                                      \
        fault_cases++;                                                                             \
    } while (0)

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb() * 8, VEC_VLEN, "configured vector length");
    VT_EQ(VT_CSR_READ(vtype), 1ul << 63, "reset vtype is vill");

    /* No vsetvl precedes these. Cover RS_INT (VADD), FP_RS (VFADD) and every
     * RS_NONE vector arithmetic or scalar-result class with an allocation exception. */
    ILLEGAL(VADD, 1ul << 63, 0, 0);
    ILLEGAL(AES, 1ul << 63, 0, 0);
    ILLEGAL(VFADD, 1ul << 63, 0, 0);
    ILLEGAL(VMVX, 1ul << 63, 0, 0);
    ILLEGAL(VCPOP, 1ul << 63, 0, 0);
    ILLEGAL(VFIRST, 1ul << 63, 0, 0);
    ILLEGAL(VFMVF, 1ul << 63, 0, 0);

    set_type(16); /* e32,m1 */
    ILLEGAL(VADD, 16, 1, 0);
    ILLEGAL(VFADD, 16, 1, 0);
    ILLEGAL(VCPOP, 16, 1, 0);
    ILLEGAL(VFIRST, 16, 1, 0);

    set_type(0); /* e8,m1: FP and AES widths are reserved. */
    ILLEGAL(VFADD, 0, 0, 0);
    ILLEGAL(VFMVF, 0, 0, 0);
    ILLEGAL(AES, 0, 0, 0);

    set_type(16);
    ILLEGAL(VFADD, 16, 0, 5);
    ILLEGAL(VFMVF, 16, 0, 5);
    VT_CSR_WRITE(frm, 0);

    VT_EQ(fault_cases, 16, "all fault cases executed");
    VT_EQ(vt_checks, 131, "all setup and trap checks executed");
    return vt_finish("vec_alloc_fault_test");
}
