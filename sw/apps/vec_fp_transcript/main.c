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

/* Only the explicit assembly touches vector registers. VL=9 keeps the same
 * masked operations at each width. */
#define VECTOR(code) ".option push\n.option arch, +v\n" code "\n.option pop\n"
#define ADD "vfadd.vv v16, v8, v12, v0.t\n"
#define MUL "vfmul.vv v20, v12, v12, v0.t\n"
#define MAC "vfmacc.vv v16, v20, v12, v0.t\n"

static uint32_t a[32], b[32], old[32], result[32];
static const uint32_t mask = 0x1a5;
static unsigned elements, lmul;

static void initialize(void)
{
    unsigned long vtype = VT_VTYPE(VT_E32, lmul, 0);
    __asm__ volatile(
        VECTOR("vsetvl zero, %4, %5\n"
               "vle32.v v8, (%0)\n"
               "vle32.v v12, (%1)\n"
               "vle32.v v16, (%2)\n"
               "vle32.v v20, (%2)\n"
               "li t0, 9\n"
               "vsetvl zero, t0, %5\n"
               "vlm.v v0, (%3)")
        :
        : "r"(a), "r"(b), "r"(old), "r"(&mask), "r"((unsigned long) elements), "r"(vtype)
        : "t0", "memory");
}

static void record(unsigned ordinal, unsigned dest, unsigned status)
{
    unsigned long fcsr = VT_CSR_READ(fcsr);
    unsigned long start = VT_CSR_READ(vstart);
    VT_EQ(fcsr, status, "accrued flags and rounding mode");
    VT_EQ(start, 0, "restart index");
    VT_EQ(VT_CSR_READ(vl), 9, "active length");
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
    vt_puts("FP ");
    vt_putc('0' + ordinal);
    vt_putc(' ');
    vt_hex(fcsr);
    vt_putc(' ');
    vt_hex(start);
    for (unsigned i = 0; i < elements; ++i) {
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
    unsigned long vlenb = vt_vlenb();
    int supported = vlenb == 16 || vlenb == 32 || vlenb == 64;
    VT_TRUE(supported, "supported vlenb");
    if (!supported)
        return vt_finish("vec_fp_transcript");
    lmul = vlenb == 16 ? VT_M4 : VT_M2;
    elements = (vlenb << lmul) / sizeof(*a);
    for (unsigned i = 0; i < elements; ++i) {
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
