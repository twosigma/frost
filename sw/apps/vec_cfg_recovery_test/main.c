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
#include "../vec_common/vec_test.h"

int main(void)
{
    vt_enable_vector();
    unsigned long t0, t1, consumer;
    /* The jump aligns the branch in fetch slot 2. The startup instruction
     * count and skipped padding place A and B on either side of ROB wrap in
     * the registered build. The bench masks TAGE for the branch's fetch window
     * and checks placement and fall-through. Four full-width multiplies
     * and independent ALU results occupy both CDB lanes. Writing a5 third
     * lets the wrong-path configuration reach the shim before recovery.
     */
    __asm__ volatile(".option push\n.option norvc\n"
                     "li t1, 0x55\n"
                     "li t2, 1\n"
                     "slli t3, t2, 63\n"
                     "csrw vstart, t2\n"
                     "li a6, 0x600\n"
                     "csrc mstatus, a6\n"
                     "li a6, 0x200\n"
                     "csrs mstatus, a6\n"
                     ".balign 64\n"
                     "j 1f\n.rept 3\nnop\n.endr\n1:\n"
                     "mul a4,t2,t2\nmul a4,t2,t2\n"
                     "mul a5,t2,t2\nmul a4,t2,t2\n"
                     /* vsetvli t0,x0,e16,m1,tu,mu */
                     "cfg_a: .insn i 0x57,7,t0,x0,8\n"
                     "cfg_branch: bnez a5, cfg_target\n"
                     /* Wrong path vsetvl t1,t2,t3 would set vill and clear t1. */
                     "cfg_b: .insn r 0x57,7,0x40,t1,t2,t3\n"
                     ".option rvc\n.rept 24\nc.li a4,1\n.endr\n.option norvc\n"
                     "cfg_target: addi %2,t0,1\n"
                     "mv %0,t0\nmv %1,t1\n"
                     ".option pop\n"
                     : "=&r"(t0), "=&r"(t1), "=&r"(consumer)
                     :
                     : "t0", "t1", "t2", "t3", "a4", "a5", "a6", "memory");
    unsigned long vl = VT_CSR_READ(vl);
    unsigned long vtype = VT_CSR_READ(vtype);
    unsigned long start = VT_CSR_READ(vstart);
    unsigned long status = VT_CSR_READ(mstatus);
    VT_EQ(t0, vt_vlenb() / 2, "vsetvli result");
    VT_EQ(t1, 0x55, "wrong path vsetvl");
    VT_EQ(consumer, t0 + 1, "correct path consumer");
    VT_EQ(vl, t0, "vl");
#if defined(FROST_VECTOR_ZVVM_STATE) && FROST_VECTOR_ZVVM_STATE
    VT_EQ(vtype, (2ul << 60) | 8ul, "e16,m1");
#else
    VT_EQ(vtype, 8, "e16,m1");
#endif
    VT_EQ(start, 0, "vstart");
    VT_EQ((status >> 9) & 3, 3, "VS Dirty");
    return vt_finish("vec_cfg_recovery_test");
}
