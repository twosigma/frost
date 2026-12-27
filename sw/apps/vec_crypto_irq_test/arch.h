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

#ifdef ARCH_VLEN

/* The group checks and interrupt sweep use the operands seeded in main.c.
 * Preserve complete results in low BRAM for the independent cocotb models.
 * Each record covers at least a SHA-512 element group and a whole register. */
#define ARCH_E64 VT_VTYPE(VT_E64, SHA_LMUL, 0)
#define ARCH_E32 VT_VTYPE(VT_E32, VT_M1, 0)
#define ARCH_RECORDS 16
#define ARCH_WORDS (ARCH_VLEN == 512 ? 8 : 4)
volatile struct {
    uint64_t misa, vlenb, vlmax[4], traps, bodies;
    uint64_t results[ARCH_RECORDS][ARCH_WORDS];
} vec_arch_signature;

static void arch_record(unsigned long address)
{
    unsigned long i = vec_arch_signature.bodies;
    VT_TRUE(i < ARCH_RECORDS, "signature space");
    if (i < ARCH_RECORDS) {
        for (unsigned w = 0; w < ARCH_WORDS; w++)
            vec_arch_signature.results[i][w] = IMG(address)[w];
        vec_arch_signature.bodies = i + 1;
    }
}

static void arch_config(unsigned vl, unsigned vt)
{
    VT_EQ(setvl(vl, vt), vl, "configured vl");
    VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(vt), "configured vtype");
    VT_EQ(VT_CSR_READ(vl), vl, "vl readback");
}

static void arch_flags(void)
{
    VT_EQ(VT_CSR_READ(vstart), 0, "vstart cleared");
    VT_EQ(VT_CSR_READ(vcsr), 5, "vxrm and vxsat preserved");
    VT_EQ(VT_CSR_READ(fcsr), 0x15, "floating point flags preserved");
}

static void arch_trap(unsigned long pc, uint32_t word, unsigned start)
{
    VT_EQ(vt_trap_count, 1, "one SHA trap");
    VT_EQ(vt_trap_cause, 2, "illegal SHA group");
    VT_EQ(vt_trap_tval, word, "SHA trap instruction");
    VT_EQ(vt_trap_epc, pc, "SHA trap PC");
    VT_EQ(vt_trap_vstart, start, "SHA trap vstart");
    vec_arch_signature.traps += vt_trap_count;
    vt_trap_clear();
    store_registers(IMG_RESULT);
    for (unsigned w = 0; w < g_words; w++)
        VT_EQ(IMG(IMG_RESULT)[w], IMG(IMG_STATE)[w], "SHA trap preserves destination");
}

#define ARCH_TRAP(word, vl, vt, start)                                                             \
    do {                                                                                           \
        unsigned long pc;                                                                          \
        load_registers();                                                                          \
        arch_config(vl, vt);                                                                       \
        VT_EQ(vt_trap_count, 0, "legal SHA setup");                                                \
        __asm__ volatile("lla %0, 1f\ncsrw vstart, %1\n1: .word %2"                                \
                         : "=&r"(pc)                                                               \
                         : "r"((unsigned long) (start)), "i"(word)                                 \
                         : "memory");                                                              \
        arch_trap(pc, word, start);                                                                \
        arch_flags();                                                                              \
    } while (0)

/* Eight words hold two element groups. Select the smallest LMUL that fits
 * that image, then restart on the second element group. */
#if ARCH_VLEN == 128
#define ARCH_TRANSFER "0x31" /* four whole registers */
#define ARCH_RESTART_LMUL VT_M4
#elif ARCH_VLEN == 256
#define ARCH_TRANSFER "0x11" /* two whole registers */
#define ARCH_RESTART_LMUL VT_M2
#elif ARCH_VLEN == 512
#define ARCH_TRANSFER "0x01" /* one whole register */
#define ARCH_RESTART_LMUL VT_M1
#else
#error ARCH_VLEN must be 128, 256 or 512
#endif

static inline __attribute__((always_inline)) void arch_restart(uint32_t word)
{
    __asm__ volatile(".insn r 0x07, 0, " ARCH_TRANSFER ", x8, %0, x8" ::"r"(IMG_KEY) : "memory");
    __asm__ volatile(".insn r 0x07, 0, " ARCH_TRANSFER ", x16, %0, x8" ::"r"(IMG_STATE) : "memory");
    __asm__ volatile(".insn r 0x07, 0, " ARCH_TRANSFER ", x24, %0, x8" ::"r"(IMG_V24) : "memory");
    arch_config(8, VT_VTYPE(VT_E64, ARCH_RESTART_LMUL, 0));
    VT_CSR_WRITE(vstart, 4);
    __asm__ volatile(".word %0" ::"i"(word) : "memory");
    arch_flags();
    __asm__ volatile(".insn r 0x27, 0, " ARCH_TRANSFER ", x16, %0, x8" ::"r"(IMG_RESULT)
                     : "memory");
    for (unsigned w = 0; w < 4; w++)
        VT_EQ(IMG(IMG_RESULT)[w], IMG(IMG_STATE)[w], "restart preserves first group");
    arch_record(ARCH_VLEN == 512 ? IMG_RESULT : IMG_RESULT + 32);
}

#define ARCH_GROUP(word, vt)                                                                       \
    do {                                                                                           \
        load_registers();                                                                          \
        arch_config(4, vt);                                                                        \
        __asm__ volatile(".word %0" ::"i"(word) : "memory");                                       \
        arch_flags();                                                                              \
        store_registers(IMG_RESULT);                                                               \
        arch_record(IMG_RESULT);                                                                   \
    } while (0)

#define ARCH_SHA(f)                                                                                \
    do {                                                                                           \
        ARCH_TRAP(VSHA2(f), 3, ARCH_E64, 0);                                                       \
        ARCH_TRAP(VSHA2(f), 4, ARCH_E64, 1);                                                       \
        ARCH_TRAP(OPV(f, 1, 16, 24, 2, 16) | 0x20u, 4, ARCH_E64, 0);                               \
        ARCH_TRAP(OPV(f, 1, 8, 16, 2, 16) | 0x20u, 4, ARCH_E64, 0);                                \
        if (ARCH_VLEN == 128)                                                                      \
            ARCH_TRAP(VSHA2(f), 0, VT_VTYPE(VT_E64, VT_M1, 0), 0);                                 \
        load_registers();                                                                          \
        arch_config(4, ARCH_E64);                                                                  \
        VT_CSR_WRITE(vstart, 4);                                                                   \
        __asm__ volatile(".word %0" ::"i"(VSHA2(f)) : "memory");                                   \
        arch_flags();                                                                              \
        store_registers(IMG_RESULT);                                                               \
        for (unsigned w = 0; w < g_words; w++)                                                     \
            VT_EQ(IMG(IMG_RESULT)[w], IMG(IMG_STATE)[w], "empty SHA restart");                     \
        arch_restart(VSHA2(f));                                                                    \
    } while (0)

static void arch_cases(void)
{
    vt_trap_install();
    vec_arch_signature.misa = VT_CSR_READ(misa);
    vec_arch_signature.vlenb = vt_vlenb();
    for (unsigned sew = VT_E8; sew <= VT_E64; sew++) {
        unsigned vt = VT_VTYPE(sew, VT_M1, 0);
        unsigned long vl = setvl(~0ul, vt);
        vec_arch_signature.vlmax[sew] = vl;
        VT_EQ(VT_CSR_READ(vl), vl, "VLMAX readback");
        VT_EQ(VT_CSR_READ(vtype), vt_expected_vtype(vt), "VLMAX vtype");
    }
    VT_CSR_WRITE(vcsr, 5);
    VT_CSR_WRITE(fcsr, 0x15);
    ARCH_GROUP(OPV(0x28, 1, 8, 2, 2, 16) | 0x20u, ARCH_E32); /* vaesem.vv */
    ARCH_GROUP(VSHA2(0x2d), ARCH_E32);
    ARCH_GROUP(VSHA2(0x2e), ARCH_E32);
    ARCH_GROUP(VSHA2(0x2f), ARCH_E32);
    ARCH_GROUP(OPV(1, 1, 8, 24, 0, 16), ARCH_E64);    /* vandn.vv */
    ARCH_GROUP(OPV(0x14, 1, 8, 24, 0, 16), ARCH_E64); /* vror.vv */
    ARCH_GROUP(VCLMUL_VV, ARCH_E64);
    ARCH_GROUP(OPV(13, 1, 8, 24, 2, 16), ARCH_E64);           /* vclmulh.vv */
    ARCH_GROUP(OPV(0x2c, 1, 8, 24, 2, 16) | 0x20u, ARCH_E32); /* vghsh.vv */
    ARCH_GROUP(OPV(0x28, 1, 8, 17, 2, 16) | 0x20u, ARCH_E32); /* vgmul.vv */
    ARCH_SHA(0x2d);
    ARCH_SHA(0x2e);
    ARCH_SHA(0x2f);
    VT_EQ(vt_trap_count, 0, "all legal vector cases completed");
    VT_CSR_WRITE(vcsr, 0);
    VT_CSR_WRITE(fcsr, 0);
}

#endif /* ARCH_VLEN */
