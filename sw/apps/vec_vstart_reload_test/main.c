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


/* A completed vector memory instruction clears vstart for following arithmetic.
 * A wrong-path load cannot clear it across a branch misprediction. */
#include "../vec_common/vec_test.h"
#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

#define BUFFER 0x83000000ul
#define CONFIG_REG ".insn r 0x57, 7, 0x40, x0, a2, a3\n"
#define CONFIG_IMM ".word 0x0c067057\n" /* vsetvli x0,a2,e8,m1,ta,ma */
#define LOAD ".word 0x02058087\n"       /* vle8.v v1,(a1) */
#define LOAD_MASK ".word 0x00058087\n"  /* vle8.v v1,(a1),v0.t */
#define STORE ".word 0x020580a7\n"      /* vse8.v v1,(a1) */
#define STORE_MASK ".word 0x000580a7\n" /* vse8.v v1,(a1),v0.t */
#define START "csrw vstart,a4\n"
#define ADD ".word 0x02320157\n" /* vadd.vv v2,v3,v4 */
#define NOP ".word 0x00000013\n"

static unsigned long result_element(void)
{
    register unsigned long value __asm__("a0");
    __asm__ volatile(".word 0x42202557" : "=r"(value) : : "memory");
    return value;
}

/* Store the complete active result, including lanes above the restart
 * index. A missing dump must not inherit bytes from the preceding trial. */
static void check_result(unsigned n, unsigned expected, unsigned traps, const char *label)
{
    volatile uint8_t bytes[16];
    for (unsigned i = 0; i < n; i++)
        bytes[i] = 0xa5;
    __asm__ volatile(".insn r 0x27, 0, 1, x2, %0, x0" : : "r"(bytes) : "memory"); /* vse8.v */
    VT_EQ(vt_trap_count, traps, "destination readback trap count");
    for (unsigned i = 0; i < n; i++)
        VT_EQ(bytes[i], expected, label);
}

#define RUN(label, body, restart)                                                                  \
    do {                                                                                           \
        register unsigned long avl __asm__("a2") = 16;                                             \
        register unsigned long vtr __asm__("a3") = 0xc0;                                           \
        register unsigned long start __asm__("a4") = (restart);                                    \
        register unsigned long address __asm__("a1") = BUFFER;                                     \
        vt_trap_clear();                                                                           \
        __asm__ volatile(CONFIG_REG : : "r"(avl), "r"(vtr) : "memory");                            \
        VT_CSR_WRITE(vstart, 0);                                                                   \
        __asm__ volatile(".word 0x5e06b157" ::: "memory"); /* vmv.v.i v2,13 */                     \
        __asm__ volatile(".option push\n.option norvc\n" body ".option pop\n"                      \
                         :                                                                         \
                         : "r"(avl), "r"(vtr), "r"(start), "r"(address)                            \
                         : "memory");                                                              \
        VT_EQ(vt_trap_count, 0, label " trap count");                                              \
        VT_EQ(vt_trap_tval, 0, label " trap instruction");                                         \
        VT_EQ(vt_trap_vstart, 0, label " architectural restart at trap");                          \
        VT_EQ(VT_CSR_READ(vstart), 0, label " vstart after arithmetic");                           \
        VT_EQ(result_element(), 3, label " arithmetic result");                                    \
        VT_EQ(VT_CSR_READ(vl), 16, label " vl preserved");                                         \
        check_result(16, 3, 0, label " arithmetic lane");                                          \
    } while (0)

/* A taken branch is preceded by eight fall-through trials at the same PC.
 * The pointer chain delays resolution while the fall-through path can
 * allocate its vector state changes. */
#define RUN_BRANCH(label, cfg, before, wrong_path, traps)                                          \
    do {                                                                                           \
        _Pragma("GCC unroll 1") for (unsigned trial = 0; trial < 9; trial++)                       \
        {                                                                                          \
            unsigned long pc;                                                                      \
            vt_trap_clear();                                                                       \
            register unsigned long avl __asm__("a2") = 4;                                          \
            register unsigned long start __asm__("a4") = 1;                                        \
            register unsigned long address __asm__("a1") = BUFFER;                                 \
            const unsigned long *chain = trial == 8 ? taken : fallthrough;                         \
            __asm__ volatile(                                                                      \
                cfg ".word 0x5e06b157\n" /* vmv.v.i v2,13 */                                       \
                START before "lla %[pc], 2f\n"                                                     \
                    "ld t0, 0(%[branch_data])\nld t0, 0(t0)\nld t0, 0(t0)\nld t0, 0(t0)\n"         \
                    "bnez t0, 2f\n" wrong_path                                                     \
                    "li t1, -1\n.insn r 0x57, 7, 0x40, zero, a2, t1\nj 3f\n"                       \
                    "2: " ADD "3:"                                                                 \
                : [pc] "=&r"(pc)                                                                   \
                : [branch_data] "r"(chain),                                                        \
                  [vtype_data] "r"(&saved_type),                                                   \
                  "r"(avl),                                                                        \
                  "r"(start),                                                                      \
                  "r"(address)                                                                     \
                : "a3", "t0", "t1", "memory");                                                     \
            if (trial < 8) {                                                                       \
                VT_EQ(vt_trap_count, 0, label " training trap count");                             \
                VT_EQ(VT_CSR_READ(vtype), 1ul << 63, label " fall-through sets vill");             \
            } else {                                                                               \
                VT_EQ(vt_trap_count, traps, label " target trap count");                           \
                if (traps) {                                                                       \
                    VT_EQ(vt_trap_cause, 2, label " target cause");                                \
                    VT_EQ(vt_trap_epc, pc, label " target epc");                                   \
                    VT_EQ(vt_trap_tval, 0x02320157, label " target instruction");                  \
                    VT_EQ(vt_trap_vstart, 1, label " vstart read by the trap handler");            \
                } else {                                                                           \
                    VT_EQ(VT_CSR_READ(vstart), 0, label " vstart after arithmetic");               \
                }                                                                                  \
                VT_EQ(VT_CSR_READ(vl), 4, label " recovered vl");                                  \
                VT_EQ(VT_CSR_READ(vtype), 0xc0, label " recovered vtype");                         \
                VT_EQ(result_element(), traps ? 13 : 3, label " arithmetic destination");          \
                check_result(4, traps ? 13 : 3, traps, label " recovered lane");                   \
            }                                                                                      \
        }                                                                                          \
    } while (0)

static void squashed_vstart_clear(void)
{
    unsigned long fallthrough[4], taken[4];
    unsigned long saved_type = 0xc0;
    for (unsigned i = 0; i < 3; i++) {
        fallthrough[i] = (unsigned long) &fallthrough[i + 1];
        taken[i] = (unsigned long) &taken[i + 1];
    }
    fallthrough[3] = 0;
    taken[3] = 1;

    RUN_BRANCH("immediate, surviving load", CONFIG_IMM, LOAD, "", 0);
    RUN_BRANCH("immediate, discarded load", CONFIG_IMM, "", LOAD, 1);
    RUN_BRANCH("register, surviving load", "ld a3, 0(%[vtype_data])\n" CONFIG_REG, LOAD, "", 0);
    RUN_BRANCH("register, discarded load", "ld a3, 0(%[vtype_data])\n" CONFIG_REG, "", LOAD, 1);
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb() * 8, VEC_VLEN, "configured vector length");
    for (unsigned i = 0; i < 64; i++)
        ((volatile uint8_t *) BUFFER)[i] = (uint8_t) i;
    /* Prepare operands once, outside every configuration/CSR/memory window. */
    __asm__ volatile(".word 0xcc087057\n" /* vsetivli x0,16,e8,m1,ta,ma */
                     ".word 0x5e0ab057\n" /* mixed mask bytes 0xf5 */
                     ".word 0x5e00b1d7\n" /* vmv.v.i v3,1 */
                     ".word 0x5e013257\n" /* vmv.v.i v4,2 */
                     :
                     :
                     : "memory");
    VT_CSR_WRITE(vstart, 0);
    VT_EQ(vt_trap_count, 0, "operand setup");
    for (unsigned high = 0; high < 2; high++) {
        unsigned long restart = high ? 15 : 1;
        RUN("register load", CONFIG_REG START LOAD ADD, restart);
        RUN("register masked load", CONFIG_REG START LOAD_MASK ADD, restart);
        RUN("register store", CONFIG_REG START STORE ADD, restart);
        RUN("register masked store", CONFIG_REG START STORE_MASK ADD, restart);
        RUN("immediate load", CONFIG_IMM START LOAD ADD, restart);
        RUN("immediate masked load", CONFIG_IMM START LOAD_MASK ADD, restart);
        RUN("immediate store", CONFIG_IMM START STORE ADD, restart);
        RUN("immediate masked store", CONFIG_IMM START STORE_MASK ADD, restart);
    }
    RUN("without configuration", START LOAD ADD, 1);
    RUN("delay before CSR", CONFIG_IMM NOP START LOAD ADD, 1);
    RUN("delay after CSR", CONFIG_IMM START NOP LOAD ADD, 1);
    squashed_vstart_clear();
    return vt_finish("vec_vstart_reload_test");
}
