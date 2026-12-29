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

/* Zvvm matrix arithmetic. Compare the entire register file, including
 * sources and tail columns, with a scalar product. Repeat with MTIE set.
 * Also check illegal encodings, BF16 rounding modes, FP flags, adjacent CSR
 * ordering, and mid-sequence timer context save, overwrite and restore.
 * A is v0..v7, B is v8..v15 and the accumulator starts at v16. */
#include "../vec_common/vec_test.h"
#include "mmio.h"
#include <stdint.h>

#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

#ifndef MATRIX_TEST_SEED
#define MATRIX_TEST_SEED 0x4729871ull
#endif

/* A standalone image exercises both units. A managed build specifies the
 * implemented subset by defining the corresponding macros to one. */
#if !defined(FROST_VECTOR_ZVVM_INT) && !defined(FROST_VECTOR_ZVVM_BF16)
#define FROST_VECTOR_ZVVM_INT 1
#define FROST_VECTOR_ZVVM_BF16 1
#endif

#if !FROST_VECTOR_ZVVM_INT && !FROST_VECTOR_ZVVM_BF16
#error "vec_matrix_test requires FROST_VECTOR_ZVVM_INT or FROST_VECTOR_ZVVM_BF16"
#endif

#if FROST_VECTOR_ZVVM_BF16
#define CLOBBER_MX_INSN ".insn r 0x57, 1, 0x2b, x16, x0, x8\n"
#else
#define CLOBBER_MX_INSN ".insn r 0x57, 0, 0x75, x16, x0, x8\n"
#endif

enum { M = VEC_VLEN / 32, WORDS = 32 * M, MTIE = 128, MIE = 8, CLOBBER_REPS = 12 };
static _Alignas(64) uint32_t image[WORDS], result[WORDS], expected[M * M];
__attribute__((used)) static _Alignas(64) uint32_t irq_ctx[WORDS];
__attribute__((used)) static uint64_t irq_gprs[12];
static unsigned cases;
__attribute__((used)) static volatile unsigned long ticks, in_window, bad_irq, clobber_ctx,
    clobber_mid_hits;

/* Chain synchronous exceptions to the common illegal-instruction handler.
 * When clobber_ctx is zero, the timer handler disarms the compare and retries
 * at mepc without modifying vector/FP state. When clobber_ctx is nonzero, it
 * counts interrupts whose saved PC lies strictly between the first and last
 * multiply of run_clobber_seq, saves all 32 vector registers plus vl, vtype,
 * vstart, fcsr and vcsr, overwrites all of them (using legal vsetvl/vsetvli
 * at full VLMAX = 8*M, flipping bs and both altfmt bits), and restores them
 * before mret. */
__asm__(".pushsection .text.matrix_test,\"ax\"\n"
        ".option push\n"
        ".option arch, +v\n"
        ".balign 4\n"
        "timer_entry:\n"
        "csrw sscratch, t0\n"
        "csrr t0, mcause\n"
        "bltz t0, 1f\n"
        "csrr t0, sscratch\n"
        "j vt_trap_entry\n"
        "1: la t0, irq_gprs\n"
        "sd t1, 0(t0)\n"
        "sd t2, 8(t0)\n"
        "li t1, 0x40000018\n" /* MTIMECMP_LO */
        "li t2, -1\n"
        "sw t2, 4(t1)\n"
        "sw t2, 0(t1)\n"
        "csrr t1, mcause\n"
        "slli t1, t1, 1\n"
        "addi t1, t1, -14\n"
        "beqz t1, 2f\n"
        "la t2, bad_irq\n"
        "sd t1, 0(t2)\n"
        "2: la t1, ticks\n"
        "ld t2, 0(t1)\n"
        "addi t2, t2, 1\n"
        "sd t2, 0(t1)\n"
        "csrr t1, mepc\n"
        "la t2, run_tile\n"
        "bltu t1, t2, 3f\n"
        "la t2, tile_end\n"
        "bgeu t1, t2, 3f\n"
        "la t1, in_window\n"
        "ld t2, 0(t1)\n"
        "addi t2, t2, 1\n"
        "sd t2, 0(t1)\n"
        "3: la t1, clobber_ctx\n"
        "ld t1, 0(t1)\n"
        "beqz t1, 4f\n"
        "csrr t1, mepc\n"
        "la t2, clobber_mid_start\n"
        "bltu t1, t2, 30f\n"
        "la t2, clobber_last_mx\n"
        "bgeu t1, t2, 30f\n"
        "la t1, clobber_mid_hits\n"
        "ld t2, 0(t1)\n"
        "addi t2, t2, 1\n"
        "sd t2, 0(t1)\n"
        "30: sd t3, 16(t0)\n"
        "sd t4, 24(t0)\n"
        "sd t5, 32(t0)\n"
        "sd a0, 40(t0)\n"
        "sd a1, 48(t0)\n"
        "sd a2, 56(t0)\n"
        "sd a3, 64(t0)\n"
        "sd a4, 72(t0)\n"
        "csrr t1, vstart\n"
        "csrr t2, vl\n"
        "csrr t3, vtype\n"
        "csrr t4, fcsr\n"
        "csrr a4, vcsr\n"
        "csrw vstart, zero\n"
        "csrr t5, vlenb\n"
        "slli t5, t5, 3\n"
        "la a0, irq_ctx\n"
        "vs8r.v v0, (a0)\n"
        "add a0, a0, t5\n"
        "vs8r.v v8, (a0)\n"
        "add a0, a0, t5\n"
        "vs8r.v v16, (a0)\n"
        "add a0, a0, t5\n"
        "vs8r.v v24, (a0)\n"
        "li a1, 0x00000000000000c3\n" /* bs=0, altfmt_A=0, altfmt_B=0, ta, ma, e8, m8 */
        "vsetvl a2, zero, a1\n"
        "vsetvli a2, zero, e32, m8, ta, ma\n"
        "li a3, 0xdeadbeef\n"
        "vmv.v.x v0, a3\n"
        "vmv.v.x v8, a3\n"
        "vmv.v.x v16, a3\n"
        "vmv.v.x v24, a3\n"
        "li a1, 0x75\n" /* frm=3 (RUP), fflags=0x15 */
        "csrw fcsr, a1\n"
        "li a1, 0x2\n" /* vxrm=1 (RNE), vxsat=0 */
        "csrw vcsr, a1\n"
        "li a1, 5\n"
        "csrw vstart, a1\n"
        "csrw vstart, zero\n"
        "la a0, irq_ctx\n"
        "vl8re8.v v0, (a0)\n"
        "add a0, a0, t5\n"
        "vl8re8.v v8, (a0)\n"
        "add a0, a0, t5\n"
        "vl8re8.v v16, (a0)\n"
        "add a0, a0, t5\n"
        "vl8re8.v v24, (a0)\n"
        "vsetvl zero, t2, t3\n"
        "csrw fcsr, t4\n"
        "csrw vcsr, a4\n"
        "csrw vstart, t1\n"
        "ld t3, 16(t0)\n"
        "ld t4, 24(t0)\n"
        "ld t5, 32(t0)\n"
        "ld a0, 40(t0)\n"
        "ld a1, 48(t0)\n"
        "ld a2, 56(t0)\n"
        "ld a3, 64(t0)\n"
        "ld a4, 72(t0)\n"
        "4: ld t1, 0(t0)\n"
        "ld t2, 8(t0)\n"
        "csrr t0, sscratch\n"
        "mret\n"
        ".balign 4\n"
        "run_clobber_seq:\n"
        "clobber_first_mx:\n" CLOBBER_MX_INSN "clobber_mid_start:\n" CLOBBER_MX_INSN CLOBBER_MX_INSN
            CLOBBER_MX_INSN CLOBBER_MX_INSN CLOBBER_MX_INSN CLOBBER_MX_INSN CLOBBER_MX_INSN
                CLOBBER_MX_INSN CLOBBER_MX_INSN CLOBBER_MX_INSN "clobber_last_mx:\n" CLOBBER_MX_INSN
        "ret\n"
        ".balign 4\n"
        "load_all_regs:\n"
        "vl8re8.v v0, (a0)\n"
        "add a0, a0, a1\n"
        "vl8re8.v v8, (a0)\n"
        "add a0, a0, a1\n"
        "vl8re8.v v16, (a0)\n"
        "add a0, a0, a1\n"
        "vl8re8.v v24, (a0)\n"
        "ret\n"
        ".balign 4\n"
        "store_all_regs:\n"
        "vs8r.v v0, (a0)\n"
        "add a0, a0, a1\n"
        "vs8r.v v8, (a0)\n"
        "add a0, a0, a1\n"
        "vs8r.v v16, (a0)\n"
        "add a0, a0, a1\n"
        "vs8r.v v24, (a0)\n"
        "ret\n"
        ".balign 4\n"
        "run_tile:\n"
        "vsetvl t0, a2, a3\n"
        "vl8re8.v v0, (a0)\n"
        "add a0, a0, a6\n"
        "vl8re8.v v8, (a0)\n"
        "add a0, a0, a6\n"
        "vl8re8.v v16, (a0)\n"
        "add a0, a0, a6\n"
        "vl8re8.v v24, (a0)\n"
        "csrw vstart, a5\n"
        "jalr t1, a4, 0\n"
        "csrr a0, vstart\n"
        "csrw vstart, zero\n"
        "vs8r.v v0, (a1)\n"
        "add a1, a1, a6\n"
        "vs8r.v v8, (a1)\n"
        "add a1, a1, a6\n"
        "vs8r.v v16, (a1)\n"
        "add a1, a1, a6\n"
        "vs8r.v v24, (a1)\n"
        "ret\n"
        "i4: .insn r 0x57, 0, 0x77, x16, x0, x8\n"
        "jr t1\n"
        "i8: .insn r 0x57, 0, 0x75, x16, x0, x8\n"
        "jr t1\n"
        "i16: .insn r 0x57, 0, 0x73, x16, x0, x8\n"
        "jr t1\n"
        "bf: .insn r 0x57, 1, 0x2b, x16, x0, x8\n"
        "jr t1\n"
        "tile_end:\n"
        ".option pop\n"
        ".popsection\n");

extern char timer_entry[], i4[], i8[], i16[], bf[];
extern void run_clobber_seq(void);
extern void load_all_regs(const uint32_t *src, unsigned long step);
extern void store_all_regs(uint32_t *dst, unsigned long step);
extern unsigned long run_tile(const uint32_t *src,
                              uint32_t *dst,
                              unsigned long vl,
                              unsigned long vtype,
                              const char *op,
                              unsigned long start,
                              unsigned long step);

/* A compressed return can leave the next instruction only halfword aligned. */
static void check_illegal(const char *op, unsigned start)
{
    unsigned long word = 0;
    for (unsigned i = 0; i < 4; ++i)
        word |= (unsigned long) (unsigned char) op[i] << (8 * i);
    VT_EQ(vt_trap_epc, op, "illegal matrix PC");
    VT_EQ(vt_trap_cause, 2, "illegal matrix cause");
    VT_EQ(vt_trap_tval, word, "illegal matrix instruction bits");
    VT_EQ(vt_trap_vstart, start, "vstart at exception");
}

/* Isolate one invalid field at a time with e32,m2 and vstart zero.
 * Preserve a sticky DZ flag across the fault and check every VRF byte. */
static void reserved(const char *op, unsigned fmt, unsigned frm, unsigned vl)
{
    const unsigned long type = VT_VTYPE(VT_E32, VT_M2, 0) | ((unsigned long) (fmt & 1) << 58) |
                               ((unsigned long) (fmt >> 1) << 57);
    unsigned long saved = VT_CSR_READ(fcsr);
    unsigned long expected_fcsr = (frm << 5) | 8u;
    ++cases;
    vt_trap_clear();
    for (unsigned i = 0; i < WORDS; ++i)
        result[i] = ~image[i];
    VT_CSR_WRITE(fcsr, expected_fcsr);
    unsigned long final = run_tile(image, result, vl, type, op, 0, VEC_VLEN);
    unsigned long after = VT_CSR_READ(fcsr);
    VT_CSR_WRITE(fcsr, saved);
    VT_EQ(vt_trap_count, 1, "reserved matrix trap count");
    check_illegal(op, 0);
    VT_EQ(final, 0, "reserved matrix final vstart");
    VT_EQ(VT_CSR_READ(vl), vl, "reserved matrix vl");
    VT_EQ(VT_CSR_READ(vtype), (1ul << 60) | type, "reserved matrix vtype");
    VT_EQ(after, expected_fcsr, "reserved matrix fcsr");
    for (unsigned i = 0; i < WORDS; ++i)
        VT_EQ(result[i], image[i], "reserved matrix register image");
}

static void arm(unsigned delay)
{
    uint32_t hi, lo;
    do {
        hi = MTIME_HI;
        lo = MTIME_LO;
    } while (hi != MTIME_HI);
    MTIMECMP_HI = ~0u;
    MTIMECMP_LO = lo + delay;
    MTIMECMP_HI = hi + (lo + delay < lo);
    __asm__ volatile("csrs mstatus, %0" : : "r"(MIE) : "memory");
}

static inline uint64_t mk_vtype(uint64_t lam, uint64_t bs, uint64_t aa, uint64_t ab, uint64_t low)
{
    return (lam << 60) | (bs << 59) | (aa << 58) | (ab << 57) | (low & 0xFFul);
}

static inline uint64_t set_vtype_vl(uint64_t vl, uint64_t vt)
{
    uint64_t out;
    __asm__ volatile(".option push\n.option arch, +v\n"
                     "vsetvl %0, %1, %2\n"
                     ".option pop\n"
                     : "=r"(out)
                     : "r"(vl), "r"(vt)
                     : "memory");
    return out;
}

static void check_vl_vtype(uint64_t want_vl, uint64_t want_vt, const char *name)
{
    uint64_t got = set_vtype_vl(want_vl, want_vt);
    VT_EQ(got, want_vl, name);
    VT_EQ(VT_CSR_READ(vl), want_vl, name);
    VT_EQ(VT_CSR_READ(vtype), want_vt, name);
}

static inline void set_mstatus_fs(uint64_t fs_val)
{
    uint64_t m = VT_CSR_READ(mstatus);
    m = (m & ~VT_MSTATUS_FS) | ((fs_val & 3ul) << 13);
    VT_CSR_WRITE(mstatus, m);
}

static inline void set_mstatus_vs(uint64_t vs_val)
{
    uint64_t m = VT_CSR_READ(mstatus);
    m = (m & ~VT_MSTATUS_VS) | ((vs_val & 3ul) << 9);
    VT_CSR_WRITE(mstatus, m);
}

#if FROST_VECTOR_ZVVM_BF16
static inline uint64_t get_mstatus_fs(void)
{
    return (VT_CSR_READ(mstatus) >> 13) & 3ul;
}
#endif

static void check_illegal_insn(void (*fn)(void), uint32_t want_insn, const char *name)
{
    vt_trap_clear();
    fn();
    VT_EQ(vt_trap_count, 1, name);
    VT_EQ(vt_trap_cause, 2, name);
    VT_EQ(vt_trap_tval, want_insn, name);
}

#define DEF_INSN_FN(name, word)                                                                    \
    static __attribute__((noinline)) void fn_##name(void)                                          \
    {                                                                                              \
        __asm__ volatile(".word " #word "\n" : : : "memory");                                      \
    }                                                                                              \
    static const uint32_t W_##name __attribute__((unused)) = (word);

/* FROST rejects the four unsupported opcodes and five reserved or unsupported
 * vm=0 encodings, which include microscaling forms. Check both vs1=v0 and
 * otherwise valid nonzero-source (vs1=v2, vs2=v8) encodings. */
DEF_INSN_FN(vmmacc, 0xe2800857u)
DEF_INSN_FN(vfmmacc, 0x52801857u)
DEF_INSN_FN(vfqmmacc, 0x5a801857u)
DEF_INSN_FN(vf8wmmacc, 0x5e801857u)
DEF_INSN_FN(vmmacc_mx, 0xe0800857u)
DEF_INSN_FN(vwmmacc_mx, 0xe4800857u)
DEF_INSN_FN(vqmmacc_mx, 0xe8800857u)
DEF_INSN_FN(v8wmmacc_mx, 0xec800857u)
DEF_INSN_FN(vfwmmacc_mx, 0x54801857u)
DEF_INSN_FN(vmmacc_mx_nz, 0xe0810857u)
DEF_INSN_FN(vwmmacc_mx_nz, 0xe4810857u)
DEF_INSN_FN(vqmmacc_mx_nz, 0xe8810857u)
DEF_INSN_FN(v8wmmacc_mx_nz, 0xec810857u)
DEF_INSN_FN(vfwmmacc_mx_nz, 0x54811857u)
/* Legal encodings (vd=v16, vs1=v0 or v2, vs2=v8). */
#if FROST_VECTOR_ZVVM_INT
DEF_INSN_FN(vwmmacc, 0xe6800857u)
DEF_INSN_FN(vqmmacc, 0xea800857u)
DEF_INSN_FN(vqmmacc_nz, 0xea810857u)
DEF_INSN_FN(v8wmmacc, 0xee800857u)
DEF_INSN_FN(vqmmacc_vd2, 0xea000157u)
#if VEC_VLEN >= 256
DEF_INSN_FN(vqmmacc_vd4, 0xea000257u)
#endif
#if VEC_VLEN == 512
DEF_INSN_FN(vqmmacc_vd8, 0xea000457u)
#endif
DEF_INSN_FN(vqmmacc_ov1, 0xea880857u)
#endif
#if FROST_VECTOR_ZVVM_BF16
DEF_INSN_FN(vfwmmacc, 0x56801857u)
DEF_INSN_FN(vfwmmacc_nz, 0x56811857u)
DEF_INSN_FN(vfwmmacc_vd2, 0x56001157u)
#if VEC_VLEN >= 256
DEF_INSN_FN(vfwmmacc_vd4, 0x56001257u)
#endif
#if VEC_VLEN == 512
DEF_INSN_FN(vfwmmacc_vd8, 0x56001457u)
#endif
DEF_INSN_FN(vfwmmacc_ov2, 0x57001857u)
#endif

#if FROST_VECTOR_ZVVM_BF16
static void broadcast_vreg(int reg_id, uint32_t word)
{
    set_vtype_vl(M, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0)));
    switch (reg_id) {
        case 0:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.v.x v0, %0\n.option pop"
                             :
                             : "r"(word));
            break;
        case 8:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.v.x v8, %0\n.option pop"
                             :
                             : "r"(word));
            break;
        case 16:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.v.x v16, %0\n.option pop"
                             :
                             : "r"(word));
            break;
        case 17:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.v.x v17, %0\n.option pop"
                             :
                             : "r"(word));
            break;
        default:
            break;
    }
}

static uint32_t read_vreg_elem0(int reg_id)
{
    uint64_t val = 0;
    set_vtype_vl(M, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0)));
    switch (reg_id) {
        case 16:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.x.s %0, v16\n.option pop"
                             : "=r"(val));
            break;
        case 17:
            __asm__ volatile(".option push\n.option arch,+v\nvmv.x.s %0, v17\n.option pop"
                             : "=r"(val));
            break;
        default:
            break;
    }
    return (uint32_t) val;
}
#endif

static void check_isa_traps(void)
{
    check_vl_vtype(M, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0)), "traps_init_vt");
    VT_CSR_WRITE(vstart, 0);
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(fflags, 0);

    /* FROST rejects the four unsupported opcodes and five reserved or
     * unsupported vm=0 encodings, which include microscaling forms. */
    check_illegal_insn(fn_vmmacc, W_vmmacc, "vmmacc");
    check_illegal_insn(fn_vfmmacc, W_vfmmacc, "vfmmacc");
    check_illegal_insn(fn_vfqmmacc, W_vfqmmacc, "vfqmmacc");
    check_illegal_insn(fn_vf8wmmacc, W_vf8wmmacc, "vf8wmmacc");
    check_illegal_insn(fn_vmmacc_mx, W_vmmacc_mx, "vmmacc_mx");
    check_illegal_insn(fn_vwmmacc_mx, W_vwmmacc_mx, "vwmmacc_mx");
    check_illegal_insn(fn_vqmmacc_mx, W_vqmmacc_mx, "vqmmacc_mx");
    check_illegal_insn(fn_v8wmmacc_mx, W_v8wmmacc_mx, "v8wmmacc_mx");
    check_illegal_insn(fn_vfwmmacc_mx, W_vfwmmacc_mx, "vfwmmacc_mx");

    /* Isolate vm=0 decode with nonzero sources (vs1=v2, vs2=v8) and signed
     * inputs (altfmt=00) for integer forms, plus BF16 (altfmt=11) for BF16. */
    check_vl_vtype(M, mk_vtype(1, 0, 0, 0, VT_VTYPE(VT_E32, VT_M1, 0)), "mx_signed_vt");
    check_illegal_insn(fn_vmmacc_mx_nz, W_vmmacc_mx_nz, "vmmacc_mx_nz");
    check_illegal_insn(fn_vwmmacc_mx_nz, W_vwmmacc_mx_nz, "vwmmacc_mx_nz");
    check_illegal_insn(fn_vqmmacc_mx_nz, W_vqmmacc_mx_nz, "vqmmacc_mx_nz");
    check_illegal_insn(fn_v8wmmacc_mx_nz, W_v8wmmacc_mx_nz, "v8wmmacc_mx_nz");
#if FROST_VECTOR_ZVVM_INT
    vt_trap_clear();
    fn_vqmmacc_nz();
    VT_EQ(vt_trap_count, 0, "vm1_nz_signed_vqmmacc_ok");
#endif
    check_vl_vtype(M, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0)), "mx_bf16_vt");
    check_illegal_insn(fn_vfwmmacc_mx_nz, W_vfwmmacc_mx_nz, "vfwmmacc_mx_nz");
#if FROST_VECTOR_ZVVM_BF16
    vt_trap_clear();
    fn_vfwmmacc_nz();
    VT_EQ(vt_trap_count, 0, "vm1_nz_bf16_vfwmmacc_ok");
#endif

    /* mstatus.FS = Off traps BF16 matrix ops but allows integer matrix ops. */
    set_mstatus_fs(0);
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "fs_off_vfwmmacc");
#endif
#if FROST_VECTOR_ZVVM_INT
    vt_trap_clear();
    fn_vqmmacc();
    VT_EQ(vt_trap_count, 0, "fs_off_vqmmacc_ok");
#endif
    set_mstatus_fs(3);

    /* mstatus.VS = Off traps every enabled matrix op. */
    set_mstatus_vs(0);
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vwmmacc, W_vwmmacc, "vs_off_vwmmacc");
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "vs_off_vqmmacc");
    check_illegal_insn(fn_v8wmmacc, W_v8wmmacc, "vs_off_v8wmmacc");
#endif
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "vs_off_vfwmmacc");
#endif
    set_mstatus_vs(3);

    /* Reserved frm in {5, 6, 7} traps BF16 but allows integer matrix ops. */
    for (uint64_t bad_rm = 5; bad_rm <= 7; bad_rm++) {
        VT_CSR_WRITE(frm, bad_rm);
#if FROST_VECTOR_ZVVM_BF16
        check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "bad_frm_vfwmmacc");
#endif
#if FROST_VECTOR_ZVVM_INT
        vt_trap_clear();
        fn_vqmmacc();
        VT_EQ(vt_trap_count, 0, "bad_frm_vqmmacc_ok");
#endif
    }
    VT_CSR_WRITE(frm, 0);

#if FROST_VECTOR_ZVVM_BF16
    /* altfmt != 11 traps vfwmmacc.vv even when vl == 0. */
    for (uint64_t a = 0; a < 3; a++) {
        set_vtype_vl(0, mk_vtype(1, 0, (a >> 1) & 1, a & 1, VT_VTYPE(VT_E32, VT_M1, 0)));
        check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "altfmt_vl0_vfwmmacc");
    }
#endif

    /* Nonzero vstart, vd misalignment and vd overlap trap even when vl == 0. */
    check_vl_vtype(0, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0)), "vl0_traps_vt");
#if FROST_VECTOR_ZVVM_INT
    VT_CSR_WRITE(vstart, 1);
    check_illegal_insn(fn_vwmmacc, W_vwmmacc, "vstart_vl0_vw");
    VT_EQ(vt_trap_vstart, 1, "vstart_kept_vw");
    VT_CSR_WRITE(vstart, 1);
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "vstart_vl0_vq");
    VT_EQ(vt_trap_vstart, 1, "vstart_kept_vq");
    VT_CSR_WRITE(vstart, 1);
    check_illegal_insn(fn_v8wmmacc, W_v8wmmacc, "vstart_vl0_v8");
    VT_EQ(vt_trap_vstart, 1, "vstart_kept_v8");
    VT_CSR_WRITE(vstart, 0);
    check_illegal_insn(fn_vqmmacc_vd2, W_vqmmacc_vd2, "vd2_misalign_vl0");
#if VEC_VLEN >= 256
    check_illegal_insn(fn_vqmmacc_vd4, W_vqmmacc_vd4, "vd4_misalign_vl0");
#endif
#if VEC_VLEN == 512
    check_illegal_insn(fn_vqmmacc_vd8, W_vqmmacc_vd8, "vd8_misalign_vl0");
#endif
    check_illegal_insn(fn_vqmmacc_ov1, W_vqmmacc_ov1, "vd_ov1_vl0");
#endif
#if FROST_VECTOR_ZVVM_BF16
    VT_CSR_WRITE(vstart, 1);
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "vstart_vl0_vf");
    VT_EQ(vt_trap_vstart, 1, "vstart_kept_vf");
    VT_CSR_WRITE(vstart, 0);
    check_illegal_insn(fn_vfwmmacc_vd2, W_vfwmmacc_vd2, "bf_vd2_misalign_vl0");
#if VEC_VLEN >= 256
    check_illegal_insn(fn_vfwmmacc_vd4, W_vfwmmacc_vd4, "bf_vd4_misalign_vl0");
#endif
#if VEC_VLEN == 512
    check_illegal_insn(fn_vfwmmacc_vd8, W_vfwmmacc_vd8, "bf_vd8_misalign_vl0");
#endif
    check_illegal_insn(fn_vfwmmacc_ov2, W_vfwmmacc_ov2, "vd_ov2_vl0");
#endif

    /* vl % LMUL != 0, SEW != 32, fractional LMUL and vill == 1 must trap. */
    set_vtype_vl(3, mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M4, 0)));
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vwmmacc, W_vwmmacc, "vl_mod_vw");
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "vl_mod_vq");
    check_illegal_insn(fn_v8wmmacc, W_v8wmmacc, "vl_mod_v8");
#endif
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "vl_mod_vf");
#endif

    set_vtype_vl(4, mk_vtype(0, 0, 1, 1, VT_VTYPE(VT_E8, VT_M1, 0)));
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "sew8_vq");
#endif
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "sew8_vf");
#endif
    set_vtype_vl(2, mk_vtype(0, 0, 1, 1, VT_VTYPE(VT_E16, VT_M1, 0)));
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "sew16_vq");
#endif
    set_vtype_vl(1, mk_vtype(0, 0, 1, 1, VT_VTYPE(VT_E64, VT_M1, 0)));
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "sew64_vq");
#endif
    set_vtype_vl(1, mk_vtype(0, 0, 1, 1, VT_VTYPE(VT_E32, VT_MF2, 0)));
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "mf2_vq");
#endif
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "mf2_vf");
#endif
    set_vtype_vl(1, (1ul << 10));
    VT_TRUE((VT_CSR_READ(vtype) >> 63) == 1, "vill_set");
#if FROST_VECTOR_ZVVM_INT
    check_illegal_insn(fn_vqmmacc, W_vqmmacc, "vill_vq");
#endif
#if FROST_VECTOR_ZVVM_BF16
    check_illegal_insn(fn_vfwmmacc, W_vfwmmacc, "vill_vf");
#endif
    vt_trap_clear();
}

#if FROST_VECTOR_ZVVM_BF16
static void check_bf16_rounding_flags_csr(void)
{
    uint64_t vt_bs0 = mk_vtype(1, 0, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0));
    uint64_t vt_bs1 = mk_vtype(1, 1, 1, 1, VT_VTYPE(VT_E32, VT_M1, 0));

    /* vl == 0, bs == 1 with sNaN operands must not trap, leave fflags clear
     * and keep mstatus.FS Clean. */
    vt_trap_clear();
    broadcast_vreg(0, 0x7F817F81u);
    broadcast_vreg(8, 0x7F817F81u);
    broadcast_vreg(16, 0x7F800001u);
    check_vl_vtype(0, vt_bs1, "vl0_bs1_vt");
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(fflags, 0);
    set_mstatus_fs(2);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "vl0_snan_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 0, "vl0_snan_fflags");
    VT_EQ(get_mstatus_fs(), 2, "vl0_snan_fs_clean");

    /* Exact flag-free op with identical inputs at both bs=0 and bs=1 and sNaN
     * in tail column v17 keeps FS Clean with zero traps. */
    for (uint64_t bs = 0; bs < 2; bs++) {
        vt_trap_clear();
        broadcast_vreg(0, 0x40003F80u);
        broadcast_vreg(8, 0x3F804000u);
        broadcast_vreg(16, 0x40400000u);
        broadcast_vreg(17, 0x7F800001u);
        check_vl_vtype(1, bs ? vt_bs1 : vt_bs0, "exact_bf16_vt");
        VT_CSR_WRITE(fflags, 0);
        set_mstatus_fs(2);
        __asm__ volatile(".word 0x56801857\n" : : : "memory");
        VT_EQ(vt_trap_count, 0, "exact_bf16_no_trap");
        VT_EQ(VT_CSR_READ(fflags), 0, "exact_bf16_fflags");
        VT_EQ(get_mstatus_fs(), 2, "exact_bf16_fs_clean");
        VT_EQ(read_vreg_elem0(16), 0x40E00000u, "exact_bf16_res");
        VT_EQ(read_vreg_elem0(17), 0x7F800001u, "exact_bf16_tail_untouched");
    }

    /* C = -0.0 + S = +0.0 across all 5 rounding modes: -0.0 only under RDN. */
    for (uint32_t rm = 0; rm < 5; rm++) {
        vt_trap_clear();
        broadcast_vreg(0, 0x80008000u);
        broadcast_vreg(8, 0x3F803F80u);
        broadcast_vreg(16, 0x80000000u);
        check_vl_vtype(1, vt_bs0, "negzero_vt");
        VT_CSR_WRITE(frm, rm);
        VT_CSR_WRITE(fflags, 0);
        __asm__ volatile(".word 0x56801857\n" : : : "memory");
        VT_EQ(vt_trap_count, 0, "negzero_no_trap");
        VT_EQ(read_vreg_elem0(16), (rm == 2) ? 0x80000000u : 0x00000000u, "negzero_rm");
        VT_EQ(VT_CSR_READ(fflags), 0, "negzero_fflags");
    }

    /* RTO-divergent + negative-tie + positive-tie across all 5 rounding modes,
     * comparing identical inputs at bs=0 and bs=1, with adjacent csrr fflags. */
    static const uint32_t want_rto[5] = {
        0x3F820202u, 0x3F820201u, 0x3F820201u, 0x3F820202u, 0x3F820202u};
    static const uint32_t want_neg[5] = {
        0xBF800000u, 0xBF800000u, 0xBF800001u, 0xBF800000u, 0xBF800001u};
    static const uint32_t want_pos[5] = {
        0x3F800000u, 0x3F800000u, 0x3F800000u, 0x3F800001u, 0x3F800001u};
    for (uint32_t rm = 0; rm < 5; rm++) {
        for (uint64_t bs = 0; bs < 2; bs++) {
            vt_trap_clear();
            broadcast_vreg(0, 0x33803F81u);
            broadcast_vreg(8, 0x3F803F81u);
            broadcast_vreg(16, 0x33800000u);
            check_vl_vtype(1, bs ? vt_bs1 : vt_bs0, "rm5_rto_vt");
            VT_CSR_WRITE(frm, rm);
            VT_CSR_WRITE(fflags, 0);
            set_mstatus_fs(2);
            uint64_t imm_fl;
            __asm__ volatile(".word 0x56801857\n"
                             "csrr %0, fflags\n"
                             : "=r"(imm_fl)
                             :
                             : "memory");
            VT_EQ(vt_trap_count, 0, "rm5_rto_no_trap");
            VT_EQ(imm_fl, 1, "rm5_imm_fflags_nx");
            VT_EQ(get_mstatus_fs(), 3, "rm5_rto_fs_dirty");
            VT_EQ(read_vreg_elem0(16), want_rto[rm], "rm5_rto_res");
        }

        vt_trap_clear();
        broadcast_vreg(0, 0x0000B380u);
        broadcast_vreg(8, 0x00003F80u);
        broadcast_vreg(16, 0xBF800000u);
        check_vl_vtype(1, vt_bs0, "rm5_neg_vt");
        VT_CSR_WRITE(frm, rm);
        VT_CSR_WRITE(fflags, 0);
        __asm__ volatile(".word 0x56801857\n" : : : "memory");
        VT_EQ(vt_trap_count, 0, "rm5_neg_no_trap");
        VT_EQ(VT_CSR_READ(fflags), 1, "rm5_neg_nx");
        VT_EQ(read_vreg_elem0(16), want_neg[rm], "rm5_neg_res");

        vt_trap_clear();
        broadcast_vreg(0, 0x00003380u);
        broadcast_vreg(8, 0x00003F80u);
        broadcast_vreg(16, 0x3F800000u);
        check_vl_vtype(1, vt_bs0, "rm5_pos_vt");
        VT_CSR_WRITE(frm, rm);
        VT_CSR_WRITE(fflags, 0);
        __asm__ volatile(".word 0x56801857\n" : : : "memory");
        VT_EQ(vt_trap_count, 0, "rm5_pos_no_trap");
        VT_EQ(VT_CSR_READ(fflags), 1, "rm5_pos_nx");
        VT_EQ(read_vreg_elem0(16), want_pos[rm], "rm5_pos_res");
    }

    /* Independent adjacent csrr mstatus directly after vfwmmacc.vv (no
     * intervening csrr fflags) must observe mstatus.FS == Dirty. Seed all C
     * columns cleanly so prior sNaN in v17 cannot raise NV. */
    vt_trap_clear();
    broadcast_vreg(0, 0x33803F81u);
    broadcast_vreg(8, 0x3F803F81u);
    set_vtype_vl(8 * M, mk_vtype(1, 1, 1, 1, VT_VTYPE(VT_E32, VT_M8, 0)));
    __asm__ volatile(".option push\n.option arch,+v\nvmv.v.x v16, %0\n"
#if VEC_VLEN == 512
                     "vmv.v.x v24, %0\n"
#endif
                     ".option pop"
                     :
                     : "r"((uint64_t) 0x33800000u)
                     : "memory");
    check_vl_vtype(M, vt_bs1, "solo_mstatus_vt");
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(fflags, 0);
    set_mstatus_fs(2);
    uint64_t solo_mstat;
    __asm__ volatile(".word 0x56801857\n"
                     "csrr %0, mstatus\n"
                     : "=r"(solo_mstat)
                     :
                     : "memory");
    VT_EQ(vt_trap_count, 0, "solo_mstatus_no_trap");
    VT_EQ((solo_mstat >> 13) & 3ul, 3, "solo_imm_fs_dirty");
    VT_EQ(VT_CSR_READ(fflags), 1, "solo_imm_fflags_nx");

    /* Seeded sticky bit (DZ = 8) must be preserved across both flag-raising
     * and flag-free exact multiplies. */
    vt_trap_clear();
    broadcast_vreg(0, 0x33803F81u);
    broadcast_vreg(8, 0x3F803F81u);
    broadcast_vreg(16, 0x33800000u);
    check_vl_vtype(1, vt_bs0, "sticky_nx_vt");
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(fflags, 8);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "sticky_nx_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 9, "sticky_dz_or_nx");

    vt_trap_clear();
    broadcast_vreg(0, 0x40003F80u);
    broadcast_vreg(8, 0x3F804000u);
    broadcast_vreg(16, 0x40400000u);
    check_vl_vtype(1, vt_bs1, "sticky_exact_vt");
    VT_CSR_WRITE(fflags, 8);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "sticky_exact_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 8, "sticky_dz_preserved");

    /* Overflow at VL=1 reading OF|NX (5) and saturated MAXF under RTZ,
     * followed by full-width overflow with adjacent csrw fflags, zero. */
    vt_trap_clear();
    broadcast_vreg(0, 0x5F805F80u);
    broadcast_vreg(8, 0x3F805F80u);
    broadcast_vreg(16, 0x00000000u);
    check_vl_vtype(1, vt_bs0, "ovf_vl1_vt");
    VT_CSR_WRITE(frm, 1);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "ovf_vl1_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 5, "ovf_vl1_of_nx");
    VT_EQ(read_vreg_elem0(16), 0x7F7FFFFFu, "ovf_vl1_maxf");

    vt_trap_clear();
    broadcast_vreg(0, 0x5F805F80u);
    broadcast_vreg(8, 0x3F805F80u);
    broadcast_vreg(16, 0x00000000u);
    check_vl_vtype(M, vt_bs0, "ovf_clear_vt");
    VT_CSR_WRITE(frm, 1);
    VT_CSR_WRITE(fflags, 0);
    uint64_t after_clear_fl;
    __asm__ volatile(".word 0x56801857\n"
                     "csrw fflags, zero\n"
                     "csrr %0, fflags\n"
                     : "=r"(after_clear_fl)
                     :
                     : "memory");
    VT_EQ(vt_trap_count, 0, "ovf_clear_no_trap");
    VT_EQ(after_clear_fl, 0, "csrw_fflags_after_vfwmmacc");
    VT_EQ(read_vreg_elem0(16), 0x7F7FFFFFu, "rto_ovf_maxf");

    /* Adjacent csrw frm, 3 (RUP) after RTZ multiply: the in-flight multiply
     * uses old RTZ, frm reads back 3, and the next multiply uses RUP. */
    vt_trap_clear();
    broadcast_vreg(0, 0x33803F81u);
    broadcast_vreg(8, 0x3F803F81u);
    broadcast_vreg(16, 0x33800000u);
    check_vl_vtype(M, vt_bs0, "csrw_frm_vt");
    VT_CSR_WRITE(frm, 1);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(".word 0x56801857\n"
                     "csrw frm, %0\n"
                     :
                     : "r"(3ul)
                     : "memory");
    VT_EQ(vt_trap_count, 0, "csrw_frm_no_trap");
    VT_EQ(VT_CSR_READ(frm), 3, "csrw_frm_readback_rup");
    VT_EQ(read_vreg_elem0(16), 0x3F820201u, "csrw_frm_inflight_rtz");
    broadcast_vreg(16, 0x33800000u);
    check_vl_vtype(1, vt_bs0, "csrw_frm_next_vt");
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "csrw_frm_next_no_trap");
    VT_EQ(read_vreg_elem0(16), 0x3F820202u, "csrw_frm_next_rup");

    /* UF|NX (3) and NV (16) flag accrual. */
    vt_trap_clear();
    broadcast_vreg(0, 0x00000001u);
    broadcast_vreg(8, 0x00000001u);
    broadcast_vreg(16, 0x00000000u);
    check_vl_vtype(1, vt_bs0, "uf_nx_vt");
    VT_CSR_WRITE(frm, 0);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "uf_nx_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 3, "uf_nx_flags");
    VT_EQ(read_vreg_elem0(16), 0x00000001u, "uf_nx_res");

    vt_trap_clear();
    broadcast_vreg(0, 0x00007F80u);
    broadcast_vreg(8, 0x00000000u);
    broadcast_vreg(16, 0x3F800000u);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(".word 0x56801857\n" : : : "memory");
    VT_EQ(vt_trap_count, 0, "nv_no_trap");
    VT_EQ(VT_CSR_READ(fflags), 16, "nv_flags");
    VT_EQ(read_vreg_elem0(16), 0x7FC00000u, "nv_cnan");
}
#endif

/* Small, exactly representable BF16 integers make the unrounded scalar
 * sum independent of the order of FP32 additions. */
static uint32_t bits(int x)
{
    union {
        float f;
        uint32_t u;
    } f = {(float) x};
    return f.u;
}

static int exact_int(uint32_t x)
{
    union {
        float f;
        uint32_t u;
    } value = {.u = x};
    return (int) value.f;
}

static int small(unsigned x)
{
    return (int) (x % 11) - 5;
}

static void prepare(unsigned width, unsigned fmt, unsigned group)
{
    uint64_t seed = MATRIX_TEST_SEED + 113u * fmt + 13u * group + width;
    if (!seed)
        seed = 1;
    for (unsigned i = 0; i < WORDS; ++i) {
        uint32_t x = vt_rand(&seed);
        if (width == 0) {
            uint32_t low = bits(small(x & 0xffffu));
            x = i < 16 * M ? (low >> 16) | bits(small(x >> 16)) : low;
        }
        image[i] = x;
    }
    /* Include the largest signed product and modulo-2^32 overflow. */
    if (width) {
        image[0] = image[8 * M] = width == 4 ? 0x88888888 : width == 8 ? 0x80808080 : 0x80008000;
        image[16 * M] = 0xfffffff1;
    }
    for (unsigned j = 0; j < M; ++j) {
        for (unsigned i = 0; i < M; ++i) {
            unsigned c = j * M + i;
            uint32_t sum = image[16 * M + c];
            int exact = width ? 0 : exact_int(sum);
            for (unsigned k = 0; k < group; ++k) {
                unsigned a = k * M + i;
                unsigned b = (8 + k) * M + j;
                if (width == 0) {
                    uint32_t left = image[a], right = image[b];
                    exact += exact_int(left << 16) * exact_int(right << 16) +
                             exact_int(left & 0xffff0000u) * exact_int(right & 0xffff0000u);
                } else {
                    uint32_t mask = (1u << width) - 1;
                    uint32_t sa = fmt & 1 ? 0 : 1u << (width - 1);
                    uint32_t sb = fmt & 2 ? 0 : 1u << (width - 1);
                    for (unsigned s = 0; s < 32; s += width) {
                        uint32_t l = (image[a] >> s) & mask;
                        uint32_t r = (image[b] >> s) & mask;
                        sum += ((l ^ sa) - sa) * ((r ^ sb) - sb);
                    }
                }
            }
            expected[c] = width ? sum : bits(exact);
        }
    }
}

#if FROST_VECTOR_ZVVM_BF16
/* Report whether the accumulator and all products of element c are +0.0.
 * Only then is a zero sum +0.0 when rounding down. */
static int positive_zero_terms(unsigned c)
{
    if (image[16 * M + c])
        return 0;
    for (unsigned k = 0; k < 2; ++k) {
        uint32_t left = image[k * M + c % M];
        uint32_t right = image[(8 + k) * M + c / M];
        for (unsigned s = 0; s < 32; s += 16) {
            uint32_t l = (left >> s) & 0xffffu;
            uint32_t r = (right >> s) & 0xffffu;
            if (((l & 0x7fffu) && (r & 0x7fffu)) || ((l ^ r) & 0x8000u))
                return 0;
        }
    }
    return 1;
}
#endif

static void check_irq_context_clobber(void)
{
    uint64_t vt = mk_vtype(1, 1, 1, 1, VT_VTYPE(VT_E32, VT_M2, 0));
    const uint64_t want_fcsr = (2ul << 5) | 0x0Aul; /* frm=2 (RDN), fflags=DZ|UF */
    const uint64_t want_vcsr = (2ul << 1) | 1ul;    /* vxrm=2 (RDN), vxsat=1 */
    static _Alignas(64) uint32_t seq_want[WORDS];

    /* Build the register image and compute its expected contents after
     * 12 consecutive LMUL 2 multiplies. */
#if FROST_VECTOR_ZVVM_BF16
    prepare(0, 3, 2);
#else
    prepare(8, 3, 2);
#endif
    for (unsigned i = 0; i < WORDS; ++i)
        seq_want[i] = image[i];
    for (unsigned j = 0; j < M; ++j) {
        for (unsigned i = 0; i < M; ++i) {
            unsigned c = j * M + i;
#if FROST_VECTOR_ZVVM_BF16
            int base_v = exact_int(image[16 * M + c]);
            int total = base_v + (int) CLOBBER_REPS * (exact_int(expected[c]) - base_v);
            /* want_fcsr rounds down, where a sum that cancels gives -0.0. */
            seq_want[16 * M + c] = total || positive_zero_terms(c) ? bits(total) : 0x80000000u;
#else
            uint32_t delta = expected[c] - image[16 * M + c];
            seq_want[16 * M + c] = image[16 * M + c] + CLOBBER_REPS * delta;
#endif
        }
    }

    /* Calibrate warm-cache MTIME span of run_clobber_seq and arm() overhead. */
    vt_trap_clear();
    VT_CSR_WRITE(vstart, 0);
    load_all_regs(image, VEC_VLEN);
    check_vl_vtype(2 * M, vt, "ctx_cal_vt");
    VT_CSR_WRITE(fcsr, want_fcsr);
    VT_CSR_WRITE(vcsr, want_vcsr);
    run_clobber_seq();
    (void) VT_CSR_READ(fflags);
    uint32_t a0 = MTIME_LO;
    arm(1000000u);
    __asm__ volatile("csrc mstatus, %0" : : "r"(MIE) : "memory");
    MTIMECMP_HI = ~0u;
    uint32_t arm_ovh = MTIME_LO - a0;
    load_all_regs(image, VEC_VLEN);
    check_vl_vtype(2 * M, vt, "ctx_cal_vt2");
    uint32_t mt0 = MTIME_LO;
    run_clobber_seq();
    uint32_t mt1 = MTIME_LO;
    uint32_t span = mt1 - mt0;
    (void) VT_CSR_READ(fflags);
    VT_EQ(vt_trap_count, 0, "ctx_cal_no_trap");

    /* Bounded retry until a timer interrupt lands strictly between the first
     * and last multiply of run_clobber_seq. */
    unsigned hit = 0;
    for (unsigned attempt = 0; attempt < 16 && !hit; ++attempt) {
        vt_trap_clear();
        VT_CSR_WRITE(vstart, 0);
        load_all_regs(image, VEC_VLEN);
        check_vl_vtype(2 * M, vt, "ctx_mid_vt");
        VT_CSR_WRITE(fcsr, want_fcsr);
        VT_CSR_WRITE(vcsr, want_vcsr);
        clobber_mid_hits = 0;
        clobber_ctx = 1;
        uint32_t delay = (span >= 12u) ? ((arm_ovh / 2u) + span / 5u + (attempt * span) / 14u)
                                       : (10u + attempt * 6u);
        arm(delay);
        run_clobber_seq();
        __asm__ volatile("csrc mstatus, %0" : : "r"(MIE) : "memory");
        MTIMECMP_HI = ~0u;
        clobber_ctx = 0;

        VT_EQ(vt_trap_count, 0, "ctx_mid_no_trap");
        VT_EQ(VT_CSR_READ(vtype), vt, "ctx_vtype_preserved");
        VT_EQ(VT_CSR_READ(vl), 2 * M, "ctx_vl_preserved");
        VT_EQ(VT_CSR_READ(fcsr), want_fcsr, "ctx_fcsr_preserved");
        VT_EQ(VT_CSR_READ(vcsr), want_vcsr, "ctx_vcsr_preserved");
        VT_EQ(VT_CSR_READ(vstart), 0, "ctx_vstart_preserved");

        store_all_regs(result, VEC_VLEN);
        unsigned bad = 0;
        for (unsigned i = 0; i < WORDS; ++i) {
            if (result[i] != seq_want[i] && !bad++)
                VT_EQ(result[i], seq_want[i], "ctx_mid_full_vrf");
        }
        VT_EQ(bad, 0, "ctx_mid_vrf_mismatches");
        if (clobber_mid_hits > 0)
            hit = 1;
    }
    VT_TRUE(hit, "ctx_clobber_mid_irq_fired");

    /* Separately interrupt with nonzero vstart outside the multiply to prove
     * the handler restores nonzero vstart, fcsr, vcsr, vl, vtype and v0..v31. */
    vt_trap_clear();
    VT_CSR_WRITE(vstart, 0);
    load_all_regs(image, VEC_VLEN);
    check_vl_vtype(2 * M, vt, "ctx_vs_vt");
    VT_CSR_WRITE(fcsr, want_fcsr);
    VT_CSR_WRITE(vcsr, want_vcsr);
    VT_CSR_WRITE(vstart, 3);
    unsigned long tb = ticks;
    clobber_ctx = 1;
    arm(20u);
    for (unsigned spin = 0; spin < 20000u && ticks == tb; ++spin)
        __asm__ volatile("" ::: "memory");
    __asm__ volatile("csrc mstatus, %0" : : "r"(MIE) : "memory");
    MTIMECMP_HI = ~0u;
    clobber_ctx = 0;

    uint64_t got_vstart = VT_CSR_READ(vstart);
    VT_CSR_WRITE(vstart, 0);
    VT_TRUE(ticks > tb, "ctx_vs_irq_fired");
    VT_EQ(vt_trap_count, 0, "ctx_vs_no_trap");
    VT_EQ(got_vstart, 3, "ctx_nonzero_vstart_restored");
    VT_EQ(VT_CSR_READ(vtype), vt, "ctx_vs_vtype_preserved");
    VT_EQ(VT_CSR_READ(vl), 2 * M, "ctx_vs_vl_preserved");
    VT_EQ(VT_CSR_READ(fcsr), want_fcsr, "ctx_vs_fcsr_preserved");
    VT_EQ(VT_CSR_READ(vcsr), want_vcsr, "ctx_vs_vcsr_preserved");

    store_all_regs(result, VEC_VLEN);
    unsigned bad_vs = 0;
    for (unsigned i = 0; i < WORDS; ++i) {
        if (result[i] != image[i] && !bad_vs++)
            VT_EQ(result[i], image[i], "ctx_vs_full_vrf");
    }
    VT_EQ(bad_vs, 0, "ctx_vs_vrf_mismatches");

    VT_CSR_WRITE(fcsr, 0);
    VT_CSR_WRITE(vcsr, 0);
    VT_CSR_WRITE(vstart, 0);
}

static void check(const char *op, unsigned fmt, unsigned log, unsigned cols, unsigned start)
{
    const unsigned vl = cols << log;
    const unsigned long type = VT_VTYPE(VT_E32, log, 0) | ((unsigned long) (fmt & 1) << 58) |
                               ((unsigned long) (fmt >> 1) << 57);
    for (unsigned irq = 0; irq < 2; ++irq) {
        ++cases;
        vt_trap_clear();
        for (unsigned i = 0; i < WORDS; ++i)
            result[i] = ~image[i];
        VT_CSR_WRITE(fflags, 0);
        if (irq)
            arm(64 + (cases % 8) * 32);
        unsigned long final = run_tile(image, result, vl, type, op, start, VEC_VLEN);
        __asm__ volatile("csrc mstatus, %0" : : "r"(MIE) : "memory");
        MTIMECMP_HI = ~0u;
        VT_EQ(final, 0, "final vstart");
        VT_EQ(VT_CSR_READ(vl), vl, "vl");
        VT_EQ(VT_CSR_READ(vtype), (1ul << 60) | type, "e32 lambda 1 and operand formats");
        VT_EQ(VT_CSR_READ(fflags), 0, "exact arithmetic");
        VT_EQ(vt_trap_count, start != 0, "trap count");
        if (start)
            check_illegal(op, start);
        unsigned bad = 0;
        for (unsigned i = 0; i < WORDS; ++i) {
            unsigned c = i - 16 * M;
            uint32_t want = (!start && c < cols * M) ? expected[c] : image[i];
            if (result[i] != want && !bad++) {
                vt_puts("case ");
                vt_dec(cases);
                vt_puts(" word ");
                vt_dec(i);
                vt_puts("\r\n");
                VT_EQ(result[i], want, "matrix register image");
            }
        }
        VT_EQ(bad, 0, "mismatched words");
    }
}

static void sweep(const char *op, unsigned width)
{
    unsigned long before = in_window;
    for (unsigned log = 0; log <= 3; ++log) {
        for (unsigned fmt = width ? 0 : 3; fmt < 4; ++fmt) {
            prepare(width, fmt, 1u << log);
            check(op, fmt, log, M, 0);
            check(op, fmt, log, 1 + (fmt + 2 * log) % (M - 1), 0);
        }
        check(op, 3, log, 0, 0);
        check(op, 3, log, M, 1);
    }
    VT_TRUE(in_window > before, "timer interrupted this matrix sequence");
    reserved(op, 3, 0, 1); /* One element cannot fill an m2 column. */
    if (width == 0) {
        for (unsigned fmt = 0; fmt < 3; ++fmt) {
            reserved(op, fmt, 0, 2);
            reserved(op, fmt, 0, 0);
        }
        for (unsigned frm = 5; frm <= 7; ++frm)
            reserved(op, 3, frm, 2);
    }
}

int main(void)
{
    vt_enable_vector();
    VT_EQ(vt_vlenb(), VEC_VLEN / 8, "configured VLEN");
    if (vt_failures)
        return vt_finish("vec_matrix_test");
    vt_puts("matrix seed ");
    vt_dec(MATRIX_TEST_SEED);
    vt_puts("\r\n");
    vt_trap_install();
    VT_CSR_WRITE(mtvec, (unsigned long) timer_entry);
    MTIMECMP_HI = ~0u;
    MTIMECMP_LO = ~0u;
    VT_CSR_WRITE(mie, MTIE);
    check_isa_traps();
#if FROST_VECTOR_ZVVM_BF16
    check_bf16_rounding_flags_csr();
#endif
    check_irq_context_clobber();
#if FROST_VECTOR_ZVVM_INT
    sweep(i4, 4);
    sweep(i8, 8);
    sweep(i16, 16);
#endif
#if FROST_VECTOR_ZVVM_BF16
    sweep(bf, 0);
#endif
    VT_CSR_WRITE(mie, 0);
    VT_EQ(bad_irq, 0, "unexpected interrupt");
    VT_TRUE(cases && ticks && in_window, "matrix coverage");
    vt_puts("matrix cases ");
    vt_dec(cases);
    vt_puts(" timer interrupts inside sequence ");
    vt_dec(in_window);
    vt_puts("\r\n");
    return vt_finish("vec_matrix_test");
}
