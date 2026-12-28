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

/* Use m4 at VLEN 128 and m2 at wider lengths. The mask includes one
 * active element in the upper half of each group. */
#define VECTOR(code) ".option push\n.option arch, +v\n" code "\n.option pop\n"
#define ADD "vfadd.vv v16, v8, v12, v0.t\n"
#define MUL "vfmul.vv v20, v12, v12, v0.t\n"
#define MAC "vfmacc.vv v16, v20, v12, v0.t\n"

static uint32_t a[32], b[32], old[32], result[32];
static uint32_t mask;
static unsigned n, lmul;

static void initialize(unsigned vl)
{
    unsigned long vtype = VT_VTYPE(VT_E32, lmul, 0);
    __asm__ volatile(VECTOR("vsetvl zero, %4, %5\n"
                            "vle32.v v8, (%0)\n"
                            "vle32.v v12, (%1)\n"
                            "vle32.v v16, (%2)\n"
                            "vle32.v v20, (%2)\n"
                            "vsetvl zero, %6, %5\n"
                            "vlm.v v0, (%3)")
                     :
                     : "r"(a), "r"(b), "r"(old), "r"(&mask), "r"(2 * n), "r"(vtype), "r"(vl)
                     : "memory");
}

static void store_group(unsigned dest)
{
    if (lmul == VT_M4) {
        if (dest == 16) {
            __asm__ volatile(VECTOR("vs4r.v v16, (%0)") : : "r"(result) : "memory");
        } else {
            __asm__ volatile(VECTOR("vs4r.v v20, (%0)") : : "r"(result) : "memory");
        }
    } else if (dest == 16) {
        __asm__ volatile(VECTOR("vs2r.v v16, (%0)") : : "r"(result) : "memory");
    } else {
        __asm__ volatile(VECTOR("vs2r.v v20, (%0)") : : "r"(result) : "memory");
    }
}

static void record(unsigned ordinal, unsigned dest, unsigned status)
{
    unsigned long fcsr = VT_CSR_READ(fcsr);
    unsigned long start = VT_CSR_READ(vstart);
    VT_EQ(fcsr, status, "accrued flags and rounding mode");
    VT_EQ(start, 0, "restart index");
    VT_EQ(VT_CSR_READ(vl), n + 1, "active length");
    store_group(dest);
    vt_puts("FP ");
    vt_putc('0' + ordinal);
    vt_putc(' ');
    vt_hex(fcsr);
    vt_putc(' ');
    vt_hex(start);
    for (unsigned i = 0; i < 2 * n; ++i) {
        unsigned expected = old[i];
        if (i <= n && ((mask >> i) & 1)) {
            expected = dest == 20     ? 0x40800000
                       : i == n       ? 0x7fc00000
                       : ordinal == 0 ? 0x40400000
                                      : 0x41300000;
        }
        VT_EQ(result[i], expected, "complete masked group");
        if (i & 1) {
            vt_putc(' ');
            vt_hex(((uint64_t) result[i] << 32) | result[i - 1]);
        }
    }
    vt_puts("\r\n");
}

/* Randomize instructions, operands and active lanes. Keep both destination
 * groups, including their disabled and tail elements, in the transcript. */
static uint32_t random_word(void)
{
    static uint32_t seed = 0x512acc35;
    seed ^= seed << 13;
    seed ^= seed >> 17;
    seed ^= seed << 5;
    return seed;
}

static void random_program(unsigned trial)
{
    unsigned vl = n + 1 + random_word() % n;
    for (unsigned i = 0; i < 2 * n; ++i) {
        a[i] = random_word();
        b[i] = random_word();
        old[i] = random_word();
    }
    mask = random_word() | 1u | (1u << n);
    initialize(vl);
    VT_CSR_WRITE(fcsr, (trial % 5) << 5);
    for (unsigned step = 0; step < 12; ++step) {
        switch (random_word() & 7) {
            case 0:
                __asm__ volatile(VECTOR(ADD) : : : "memory");
                break;
            case 1:
                __asm__ volatile(VECTOR(MUL) : : : "memory");
                break;
            case 2:
                __asm__ volatile(VECTOR(MAC) : : : "memory");
                break;
            case 3:
                __asm__ volatile(VECTOR("vfsub.vv v20, v16, v8") : : : "memory");
                break;
            case 4:
                __asm__ volatile(VECTOR("vfmsac.vv v20, v8, v16") : : : "memory");
                break;
            case 5:
                __asm__ volatile(VECTOR("vfnmacc.vv v16, v8, v20") : : : "memory");
                break;
            case 6:
                __asm__ volatile(VECTOR("vfmin.vv v16, v20, v8, v0.t") : : : "memory");
                break;
            case 7:
                __asm__ volatile(VECTOR("vfmax.vv v20, v12, v16") : : : "memory");
                break;
        }
    }
    const unsigned long status = VT_CSR_READ(fcsr);
    const unsigned long start = VT_CSR_READ(vstart);
    VT_EQ(VT_CSR_READ(vl), vl, "active length");
    VT_EQ(start, 0, "restart index");
    VT_EQ(status >> 5, trial % 5, "rounding mode");
    vt_puts("RAND ");
    vt_dec(trial);
    vt_putc(' ');
    vt_dec(vl);
    vt_putc(' ');
    vt_hex(status);
    vt_putc(' ');
    vt_hex(start);
    for (unsigned group = 0; group < 2; ++group) {
        store_group(group ? 20 : 16);
        for (unsigned i = 1; i < 2 * n; i += 2) {
            vt_putc(' ');
            vt_hex(((uint64_t) result[i] << 32) | result[i - 1]);
        }
    }
    vt_puts("\r\n");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    unsigned long vlenb = vt_vlenb();
    int supported = vlenb == 16 || vlenb == 32 || vlenb == 64;
    VT_TRUE(supported, "supported vlenb");
    if (!supported)
        return vt_finish("vec_fp_transcript");
    lmul = vlenb == 16 ? VT_M4 : VT_M2;
    n = (vlenb << lmul) / (2 * sizeof(*a));
    mask = (1u << n) | 0xa5;
    for (unsigned i = 0; i < 2 * n; ++i) {
        a[i] = i == 1 || i == n ? 0x7f800001 : i == 3 ? 0x30800000 : 0x3f800000;
        b[i] = 0x40000000;
        old[i] = 0xa5000000 | i;
    }
    initialize(n + 1);
    VT_CSR_WRITE(fcsr, 0);
    __asm__ volatile(VECTOR(ADD) : : : "memory");
    record(0, 16, 0x10);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(VECTOR(MUL) : : : "memory");
    record(1, 20, 0);
    VT_CSR_WRITE(fflags, 0);
    __asm__ volatile(VECTOR(MAC) : : : "memory");
    record(2, 16, 0);

    /* No CSR read, store or configuration change inside this chain. */
    initialize(n + 1);
    VT_CSR_WRITE(fcsr, 8);
    __asm__ volatile(VECTOR(ADD MUL MAC) : : : "memory");
    record(3, 16, 0x18);
    record(4, 20, 0x18);
    for (unsigned trial = 0; trial < 10; ++trial)
        random_program(trial);
    VT_EQ(vt_trap_count, 0, "no trap");
    return vt_finish("vec_fp_transcript");
}
