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


/* The first vector instruction after reset is register-form vsetvl. */
#include "../vec_common/vec_test.h"

#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

static uint64_t image[3][VEC_VLEN / 64] __attribute__((aligned(64)));

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(VT_CSR_READ(vtype), 1ul << 63, "reset vtype is vill");
    VT_EQ(vt_vlenb() * 8, VEC_VLEN, "configured vector length");
    register unsigned long avl __asm__("a0") = ~0ul;
    register unsigned long vtype __asm__("t0") = 0x18;
    register unsigned long vl __asm__("t1");
    __asm__ volatile(".option push\n.option norvc\n"
                     ".insn r 0x57, 7, 0x40, t1, a0, t0\n"
                     ".word 0x022180d7\n" /* vadd.vv v1, v2, v3 */
                     ".option pop\n"
                     : "=r"(vl)
                     : "r"(avl), "r"(vtype)
                     : "memory");
    VT_EQ(vl, VEC_VLEN / 64, "vsetvl result");
    VT_EQ(vt_trap_count, 0, "first vadd uses the new vtype");
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(0x18), "committed e64 m1");
    VT_EQ(VT_CSR_READ(vstart), 0, "arithmetic clears vstart");
    /* The source registers have arbitrary reset contents. Save them without
     * disturbing the initial vsetvl and vadd pair or depending on vl. */
    __asm__ volatile("mv t5, %0\n"
                     ".word 0x028f00a7\n" /* vs1r.v v1, (t5) */
                     "mv t5, %1\n"
                     ".word 0x028f0127\n" /* vs1r.v v2, (t5) */
                     "mv t5, %2\n"
                     ".word 0x028f01a7\n" /* vs1r.v v3, (t5) */
                     :
                     : "r"(image[0]), "r"(image[1]), "r"(image[2])
                     : "t5", "memory");
    VT_EQ(vt_trap_count, 0, "register image stores");
    for (unsigned i = 0; i < VEC_VLEN / 64; i++) {
        VT_EQ(image[0][i], image[1][i] + image[2][i], "v1 = v2 + v3 at e64");
    }
    return vt_finish("vec_vtype_handoff_test");
}
