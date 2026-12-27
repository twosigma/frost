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
 * A is v0..v7, B is v8..v15 and the accumulator starts at v16. */
#include "../vec_common/vec_test.h"
#include "mmio.h"

#ifndef VEC_VLEN
#error Supply the target VEC_VLEN
#endif

/* A standalone image exercises both units. A managed build specifies the
 * implemented subset by defining the corresponding macros to one. */
#if !defined(FROST_VECTOR_ZVVM_INT) && !defined(FROST_VECTOR_ZVVM_BF16)
#define FROST_VECTOR_ZVVM_INT 1
#define FROST_VECTOR_ZVVM_BF16 1
#endif

enum { M = VEC_VLEN / 32, WORDS = 32 * M, MTIE = 128, MIE = 8 };
static _Alignas(64) uint32_t image[WORDS], result[WORDS], expected[M * M];
static unsigned cases;
__attribute__((used)) static volatile unsigned long ticks, in_window, bad_irq;

/* Chain synchronous exceptions to the common illegal-instruction handler.
 * The timer handler disarms the compare and retries exactly at mepc. It
 * never changes vstart, the format bits or any vector register. */
__asm__(".pushsection .text.matrix_test,\"ax\"\n"
        ".balign 4\n"
        "timer_entry:\n"
        "csrw sscratch, t0\n"
        "csrr t0, mcause\n"
        "bltz t0, 1f\n"
        "csrr t0, sscratch\n"
        "j vt_trap_entry\n"
        "1: addi sp, sp, -16\n"
        "sd t1, 0(sp)\n"
        "sd t2, 8(sp)\n"
        "li t1, 0x40000018\n" /* MTIMECMP_LO */
        "li t2, -1\n"
        "sw t2, 4(t1)\n"
        "sw t2, 0(t1)\n"
        "slli t0, t0, 1\n"
        "addi t0, t0, -14\n"
        "beqz t0, 2f\n"
        "la t1, bad_irq\n"
        "sd t0, 0(t1)\n"
        "2: la t1, ticks\n"
        "ld t2, 0(t1)\n"
        "addi t2, t2, 1\n"
        "sd t2, 0(t1)\n"
        "csrr t0, mepc\n"
        "la t1, run_tile\n"
        "bltu t0, t1, 3f\n"
        "la t1, tile_end\n"
        "bgeu t0, t1, 3f\n"
        "la t1, in_window\n"
        "ld t2, 0(t1)\n"
        "addi t2, t2, 1\n"
        "sd t2, 0(t1)\n"
        "3: ld t1, 0(sp)\n"
        "ld t2, 8(sp)\n"
        "addi sp, sp, 16\n"
        "csrr t0, sscratch\n"
        "mret\n"
        ".option push\n"
        ".option arch, +v\n"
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
extern unsigned long run_tile(const uint32_t *src,
                              uint32_t *dst,
                              unsigned long vl,
                              unsigned long vtype,
                              const char *op,
                              unsigned long start,
                              unsigned long step);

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

static int small(unsigned x)
{
    return (int) (x % 11) - 5;
}

static void prepare(unsigned width, unsigned fmt, unsigned group)
{
    uint64_t seed = 0x4729871ul + 113 * fmt + 13 * group + width;
    for (unsigned i = 0; i < WORDS; ++i) {
        uint32_t x = vt_rand(&seed);
        if (width == 0) {
            x = i < 16 * M ? (bits(small(2 * i)) >> 16) | bits(small(2 * i + 1))
                           : bits(small(i));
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
            int exact = small(16 * M + c);
            for (unsigned k = 0; k < group; ++k) {
                unsigned a = k * M + i;
                unsigned b = (8 + k) * M + j;
                if (width == 0) {
                    exact += small(2 * a) * small(2 * b) + small(2 * a + 1) * small(2 * b + 1);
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

static void check(const char *op, unsigned fmt, unsigned log, unsigned cols, unsigned start)
{
    const unsigned vl = cols << log;
    const unsigned long type = VT_VTYPE(VT_E32, log, 0) | ((unsigned long) (fmt & 1) << 58)
                               | ((unsigned long) (fmt >> 1) << 57);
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
        if (start) {
            VT_EQ(vt_trap_epc, op, "illegal matrix PC");
            VT_EQ(vt_trap_cause, 2, "nonzero vstart is illegal");
            VT_EQ(vt_trap_vstart, start, "vstart at exception");
        }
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
}

int main(void)
{
    vt_enable_vector();
    VT_EQ(vt_vlenb(), VEC_VLEN / 8, "configured VLEN");
    if (vt_failures)
        return vt_finish("vec_matrix_test");
    vt_trap_install();
    VT_CSR_WRITE(mtvec, (unsigned long) timer_entry);
    MTIMECMP_HI = ~0u;
    MTIMECMP_LO = ~0u;
    VT_CSR_WRITE(mie, MTIE);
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
