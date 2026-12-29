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
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(type), "fault setup vtype");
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

#define VF_WORD(funct6, vd)                                                                        \
    (((funct6) << 26) | (1u << 25) | (8 << 20) | (10 << 15) | (5 << 12) | ((vd) << 7) | 0x57)
#define VFWMACC VF_WORD(0x3cu, 16)
#define VFSLIDE1UP VF_WORD(0x0eu, 16)
#define VMFGT(vd) VF_WORD(0x1du, vd)
#define E16_M4 0x0a
#define E16_M8 0x0b
#define E32_M1 0x10
#define E32_M2 0x11
#define VILL (1ul << 63)

static volatile uint64_t *const queued_result = (volatile uint64_t *) 0x83000000ul;

static void seed_queue_operands(void)
{
    unsigned long vlmax;
    __asm__ volatile(".insn i 0x57, 7, %0, zero, 3\n" /* e8,m8,VLMAX */
                     ".insn r 0x57, 4, 0x2f, x0, %1, x0\n"
                     ".insn r 0x57, 4, 0x2f, x8, %2, x0\n"
                     ".insn r 0x57, 4, 0x2f, x16, %3, x0\n"
                     ".insn r 0x57, 4, 0x2f, x24, %4, x0"
                     : "=&r"(vlmax)
                     : "r"(128ul), "r"(0x55ul), "r"(0x2aul), "r"(2ul)
                     : "memory");
    VT_EQ(vlmax, VEC_VLEN, "seed all bytes in each m8 group");
    VT_CSR_WRITE(fflags, 8);
    vt_trap_clear();
}

#define STORE_GROUP(reg)                                                                           \
    __asm__ volatile(".insn r 0x27, 0, 0x71, x" #reg ", %0, x8" : : "r"(queued_result) : "memory")

static void check_group(uint64_t word, const char *description)
{
    for (unsigned i = 0; i < VEC_VLEN / 8; i++)
        VT_EQ(queued_result[i], word, description);
}

static void check_queued_divides(void)
{
    STORE_GROUP(0);
    VT_EQ(queued_result[0], 0x4040404040400101ull, "first two bytes were divided seven times");
    VT_EQ(queued_result[1], 0x4040404040404040ull, "remaining active bytes were divided once");
    for (unsigned i = 2; i < VEC_VLEN / 8; i++)
        VT_EQ(queued_result[i], 0x8080808080808080ull, "older divides preserve tail bytes");
}

/* The 16-element e8,m8 divide runs while six two-element e8,m8 divides can
 * occupy the queue. fdiv uses static rounding even with a reserved frm.
 * The FS Off case clears FS after fdiv because fdiv requires FS enabled. */
#define QUEUED_VF(word, cfg, len, restart, disabled)                                               \
    do {                                                                                           \
        unsigned long scalar, gated_status;                                                        \
        __asm__ volatile("fmv.w.x ft0, %[input]\nfmv.w.x fa0, zero\n"                              \
                         ".insn i 0x57, 7, zero, x16, -1021\n" /* e8,m8,vl=16 */                   \
                         ".insn r 0x57, 2, 0x41, x0, x24, x0\n"                                    \
                         ".insn i 0x57, 7, zero, x2, -1021\n" /* e8,m8,vl=2 */                     \
                         ".rept 6\n.insn r 0x57, 2, 0x41, x0, x24, x0\n.endr\n"                    \
                         ".insn r 0x57, 7, 0x40, zero, %[avl], %[type]\n"                          \
                         "csrw vstart, %[start]\n"                                                 \
                         "lla %[pc], 1f\nli t0, %[off]\n"                                          \
                         ".if %[off] == 0x600\ncsrc mstatus, t0\n.endif\n"                         \
                         "fdiv.s fa0, ft0, ft0, rne\n"                                             \
                         ".if %[off] == 0x6000\ncsrc mstatus, t0\n.endif\n"                        \
                         "1: .word %[insn]\n"                                                      \
                         "csrr %[status], mstatus\n"                                               \
                         ".if %[off]\ncsrs mstatus, t0\n.endif\n"                                  \
                         "fmv.x.w %[scalar], fa0"                                                  \
                         : [pc] "=&r"(pc), [status] "=&r"(gated_status), [scalar] "=r"(scalar)     \
                         : [avl] "r"((unsigned long) (len)),                                       \
                           [type] "r"((unsigned long) (cfg)),                                      \
                           [start] "r"((unsigned long) (restart)),                                 \
                           [input] "r"(0x3fb00000ul),                                              \
                           [off] "i"(disabled),                                                    \
                           [insn] "i"(word)                                                        \
                         : "t0", "ft0", "fa0", "memory");                                          \
        VT_EQ(gated_status & (disabled), 0, "requested state was Off at the consumer");            \
        VT_EQ(scalar, 0x3f800000, "older fdiv produced +1.0");                                     \
        VT_EQ(VT_CSR_READ(fflags), 8, "queued scalar and vector case preserves fflags");           \
    } while (0)

#define QUEUED_VF_ILLEGAL(name, word, cfg, len, restart, rounding, disabled)                       \
    do {                                                                                           \
        unsigned long pc;                                                                          \
        seed_queue_operands();                                                                     \
        VT_CSR_WRITE(frm, rounding);                                                               \
        QUEUED_VF(word, cfg, len, restart, disabled);                                              \
        VT_EQ(vt_trap_count, 1, name);                                                             \
        VT_EQ(vt_trap_cause, 2, "queued .vf illegal-instruction cause");                           \
        VT_EQ(vt_trap_epc, pc, "queued .vf faulting address");                                     \
        VT_EQ(vt_trap_tval, word, "queued .vf faulting word");                                     \
        if ((disabled) == VT_MSTATUS_VS) {                                                         \
            VT_EQ(VT_CSR_READ(vstart), restart, "vstart preserved across VS Off fault");           \
        } else {                                                                                   \
            VT_EQ(vt_trap_vstart, restart, "queued .vf preserves vstart at trap entry");           \
        }                                                                                          \
        check_queued_divides();                                                                    \
        STORE_GROUP(8);                                                                            \
        check_group(0x5555555555555555ull, "fault preserves v8 through v15");                      \
        STORE_GROUP(16);                                                                           \
        check_group(0x2a2a2a2a2a2a2a2aull, "fault preserves v16 through v23");                     \
        STORE_GROUP(24);                                                                           \
        check_group(0x0202020202020202ull, "fault preserves v24 through v31");                     \
    } while (0)

static void seed_fp_pair(unsigned long first, unsigned long second)
{
    __asm__ volatile(".insn i 0x57, 7, zero, x2, -1008\n" /* e32,m1,vl=2 */
                     ".insn r 0x57, 4, 0x2f, x8, %0, x0\n"
                     ".insn r 0x57, 6, 0x1f, x8, %1, x8" /* vslide1down.vx */
                     :
                     : "r"(first), "r"(second)
                     : "memory");
}

static void queued_fp_scalar_faults(void)
{
    QUEUED_VF_ILLEGAL("widened group exceeds m8", VFWMACC, E16_M8, 4, 0, 0, 0);
    QUEUED_VF_ILLEGAL("widening FP with VS Off", VFWMACC, E16_M4, 4, 0, 0, VT_MSTATUS_VS);
    QUEUED_VF_ILLEGAL("widening FP with FS Off", VFWMACC, E16_M4, 4, 0, 0, VT_MSTATUS_FS);
    QUEUED_VF_ILLEGAL("widening FP with frm=5", VFWMACC, E16_M4, 4, 0, 5, 0);
    QUEUED_VF_ILLEGAL("widening FP with frm=6", VFWMACC, E16_M4, 4, 0, 6, 0);
    QUEUED_VF_ILLEGAL("widening FP with frm=7", VFWMACC, E16_M4, 4, 0, 7, 0);
    QUEUED_VF_ILLEGAL("widening FP with vstart=1", VFWMACC, E16_M4, 4, 1, 0, 0);
    QUEUED_VF_ILLEGAL("widening FP with vstart above vl", VFWMACC, E16_M4, 4, 5, 0, 0);
    QUEUED_VF_ILLEGAL("widening FP with nonzero vstart at vl=0", VFWMACC, E16_M4, 0, 1, 0, 0);
    QUEUED_VF_ILLEGAL("FP slide with vstart=1", VFSLIDE1UP, E32_M1, 4, 1, 0, 0);
    QUEUED_VF_ILLEGAL(
        "FP compare overlaps the upper source register", VMFGT(9), E32_M2, 2, 0, 0, 0);
    QUEUED_VF_ILLEGAL("FP compare overlaps at vl=0", VMFGT(9), E32_M2, 0, 0, 0, 0);
    QUEUED_VF_ILLEGAL("widening FP under vill", VFWMACC, VILL, 4, 0, 0, 0);

    unsigned long pc;
    seed_queue_operands();
    seed_fp_pair(0x40000000ul, 0x40400000ul); /* +2.0, +3.0 */
    QUEUED_VF(VFSLIDE1UP, E32_M1, 2, 0, 0);
    VT_EQ(vt_trap_count, 0, "legal queued slide retires at vstart=0");
    check_queued_divides();
    STORE_GROUP(16);
    VT_EQ(queued_result[0], 0x400000003f800000ull, "slide inserts the fdiv bits");

    seed_queue_operands();
    seed_fp_pair(0x3f800000ul, 0x40000000ul); /* +1.0, +2.0 */
    QUEUED_VF(VMFGT(8), E32_M2, 2, 0, 0);
    VT_EQ(vt_trap_count, 0, "queued compare permits overlap with the low source register");
    check_queued_divides();
    STORE_GROUP(8);
    VT_EQ(queued_result[0] & 3, 0b10, "compare uses the fdiv scalar on both elements");
}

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
    ILLEGAL(0x4e829857u, 16, 0, 5); /* vfrec7.v v16,v8 uses frm on overflow. */
    VT_CSR_WRITE(frm, 0);

    VT_EQ(fault_cases, 16, "all fault cases executed");
    VT_EQ(vt_checks, 131, "all setup and trap checks executed");
    queued_fp_scalar_faults();
    return vt_finish("vec_alloc_fault_test");
}
