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

/* Use the scalar application ABI on both paths. Only the explicit assembly
 * below touches vector registers. VL=9 reaches the first lane of word two. */
#define VECTOR(code) ".option push\n.option arch, +v\n" code "\n.option pop\n"
#define ADD "vfadd.vv v16, v8, v12, v0.t\n"
#define MUL "vfmul.vv v20, v12, v12, v0.t\n"
#define MAC "vfmacc.vv v16, v20, v12, v0.t\n"

static uint32_t a[16], b[16], old[16], result[16];
static const uint32_t mask = 0x1a5;

static void initialize(void)
{
    __asm__ volatile(VECTOR("vsetivli zero, 16, e32, m2, tu, mu\n"
                            "vle32.v v8, (%0)\n"
                            "vle32.v v12, (%1)\n"
                            "vle32.v v16, (%2)\n"
                            "vle32.v v20, (%2)\n"
                            "vsetivli zero, 9, e32, m2, tu, mu\n"
                            "vlm.v v0, (%3)")
                     :
                     : "r"(a), "r"(b), "r"(old), "r"(&mask)
                     : "memory");
}

static void record(unsigned ordinal, unsigned dest, unsigned status)
{
    unsigned long fcsr = VT_CSR_READ(fcsr);
    unsigned long start = VT_CSR_READ(vstart);
    VT_EQ(fcsr, status, "accrued flags and rounding mode");
    VT_EQ(start, 0, "restart index");
    VT_EQ(VT_CSR_READ(vl), 9, "active length");
    if (dest == 16) {
        __asm__ volatile(VECTOR("vs2r.v v16, (%0)") : : "r"(result) : "memory");
    } else {
        __asm__ volatile(VECTOR("vs2r.v v20, (%0)") : : "r"(result) : "memory");
    }
    vt_puts("FP ");
    vt_putc('0' + ordinal);
    vt_putc(' ');
    vt_hex(fcsr);
    vt_putc(' ');
    vt_hex(start);
    for (unsigned i = 0; i < 16; ++i) {
        unsigned expected = old[i];
        if (i < 9 && ((mask >> i) & 1)) {
            expected = dest == 20     ? 0x40800000
                       : i == 8       ? 0x7fc00000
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

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb(), 32, "vlenb");
    for (unsigned i = 0; i < 16; ++i) {
        a[i] = i == 1 || i == 8 ? 0x7f800001 : i == 3 ? 0x30800000 : 0x3f800000;
        b[i] = 0x40000000;
        old[i] = 0xa5000000 | i;
    }
    initialize();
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
    initialize();
    VT_CSR_WRITE(fcsr, 8);
    __asm__ volatile(VECTOR(ADD MUL MAC) : : : "memory");
    record(3, 16, 0x18);
    record(4, 20, 0x18);
    VT_EQ(vt_trap_count, 0, "no trap");
    return vt_finish("vec_fp_transcript");
}
