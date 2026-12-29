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

/* Sv39 element runs use the two adjacent leaves at the start of the map
 * built by walk_order. Each 16-bit field occupies a different sector. */
#include "vec_test.h"

#define PAGE 4096ul
#define PTE(pa) (((pa) >> 2) | 0xc7ul)
#define MAX_ELEMENTS 32

/* Enable the mnemonics here while keeping the scalar oracle and DMA driver
 * compiled for the scalar ISA. No other vector memory accesses in this phase. */
__asm__(".option arch, +v");

static __attribute__((noinline, noclone)) unsigned long run(unsigned form, unsigned long base)
{
    unsigned long pc;
    unsigned long saved = VT_CSR_READ(mstatus);
    unsigned long translated = (saved & ~0x1800ul) | 0x20800ul; /* MPRV, MPP=S */
#define PROBE(insn)                                                                                \
    __asm__ volatile("lla %0, 1f\n csrw mstatus, %1\n 1: " insn "\n csrw mstatus, %2"              \
                     : "=&r"(pc)                                                                   \
                     : "r"(translated), "r"(saved), "r"(base), "r"(-64L)                           \
                     : "memory")
#define PAIR(number, insn)                                                                         \
    case number:                                                                                   \
        PROBE(insn);                                                                               \
        break;                                                                                     \
    case number + 1:                                                                               \
        PROBE(insn ", v0.t");                                                                      \
        break
    switch (form) {
        PAIR(0, "vloxei16.v v8, (%3), v16");
        PAIR(2, "vsoxei16.v v8, (%3), v16");
        PAIR(4, "vloxseg2ei16.v v8, (%3), v16");
        PAIR(6, "vsoxseg2ei16.v v8, (%3), v16");
        PAIR(8, "vlse16.v v8, (%3), %4");
        PAIR(10, "vsse16.v v8, (%3), %4");
        PAIR(12, "vlsseg2e16.v v8, (%3), %4");
        PAIR(14, "vssseg2e16.v v8, (%3), %4");
        default:
            return 0;
    }
#undef PAIR
#undef PROBE
    return pc;
}

static int element_case(unsigned form, unsigned long va, unsigned long pa, volatile uint64_t *leaf)
{
    unsigned long n = vt_vlenb() / 2;
    unsigned long half = n / 2;
    int masked = form & 1, store = form & 2, reverse = form & 8;
    unsigned fields = (form & 4) ? 2 : 1;
    unsigned long base = va + (reverse ? PAGE + 64 * (half - 1) + 30 : 0);
    uint16_t reg[2][MAX_ELEMENTS], mem[MAX_ELEMENTS][2];
    unsigned slot[MAX_ELEMENTS];
    if (n != 8 && n != 16 && n != 32)
        return 0;

    /* The last lane of each half is masked off. Its first index is in the
     * absent page and its second would overwrite an earlier scatter. */
    __asm__ volatile("vsetvli zero, %0, e16, m1, tu, mu\n"
                     "vid.v v8\n"
                     "vand.vx v1, v8, %1\n"
                     "vmsne.vx v0, v1, %1\n"
                     "vadd.vx v9, v8, %2\n"
                     "vadd.vx v8, v8, %3\n"
                     "vmv.v.i v16, 0"
                     :
                     : "r"(n), "r"(half - 1), "r"(0x5100), "r"(0x4100));
    for (unsigned i = 0; i < n; i++) {
        reg[0][i] = 0x4100 + i;
        reg[1][i] = 0x5100 + i;
        if (reverse)
            slot[i] = n - 1 - i;
        else {
            /* The same index on opposite sides of the trap reads different
             * versions. In each half two active lanes also alias each other. */
            slot[i] = i < half ? half + ((i & 1) ? i % 4 : 0) : half - (i % 4 != 1);
            if (masked && i == half - 1)
                slot[i] = half - 1;
            unsigned long offset = PAGE + 64 * (slot[i] - half) + 30;
            __asm__ volatile("vslide1down.vx v16, v16, %0" : : "r"(offset));
        }
    }

    leaf[0] = 0;
    leaf[1] = PTE(pa + PAGE);
    unsigned long fault_pc = 0;
    for (unsigned pass = 0; pass < 2; pass++) {
        /* Repaint both pages before retry. A replayed prefix must change
         * a canary or return a different halfword in a completed lane. */
        for (unsigned i = 0; i < n; i++) {
            volatile uint16_t *p = (volatile uint16_t *) (pa + PAGE + 64 * (i - half) + 30);
            for (unsigned f = 0; f < 2; f++) {
                mem[i][f] = 0x1200 + pass * 0x2000 + 2 * i + f;
                p[f] = mem[i][f];
            }
        }
        if (pass)
            leaf[0] = PTE(pa);
        __asm__ volatile("fence rw, rw\n sfence.vma" ::: "memory");
        if (vt_trap_count != pass)
            return 0;
        if (pass)
            VT_CSR_WRITE(vstart, vt_trap_vstart);
        vt_trap_clear();
        unsigned long pc = run(form, base);
        if (!pass) {
            if (vt_trap_count != 1 || vt_trap_cause != (store ? 15u : 13u) || vt_trap_epc != pc ||
                vt_trap_tval != va + PAGE - 34 || vt_trap_vstart != half)
                return 0;
            fault_pc = pc;
        } else if (pc != fault_pc || vt_trap_count || VT_CSR_READ(vstart))
            return 0;

        for (unsigned i = pass * half; i < (pass + 1) * half; i++) {
            if (masked && (i + 1) % half == 0)
                continue;
            for (unsigned f = 0; f < fields; f++) {
                if (store)
                    mem[slot[i]][f] = reg[f][i];
                else
                    reg[f][i] = mem[slot[i]][f];
            }
        }
        for (unsigned i = 0; i < n; i++) {
            volatile uint16_t *p = (volatile uint16_t *) (pa + PAGE + 64 * (i - half) + 30);
            unsigned long a, b;
            __asm__ volatile("vslidedown.vx v10, v8, %2\n vmv.x.s %0, v10\n"
                             "vslidedown.vx v10, v9, %2\n vmv.x.s %1, v10"
                             : "=&r"(a), "=r"(b)
                             : "r"(i));
            if (a != reg[0][i] || b != reg[1][i] || p[0] != mem[i][0] || p[1] != mem[i][1])
                return 0;
        }
    }
    return 1;
}

int element_order(unsigned long root, unsigned long va, volatile uint64_t *leaf)
{
    vt_trap_install();
    VT_CSR_WRITE(satp, (8ul << 60) | (root >> 12));
    int ok = 1;
    for (unsigned path = 0; path < 2 && ok; path++) {
        unsigned long pa = path ? 0x83450000ul : 0x28000ul;
        for (unsigned form = 0; form < 16 && ok; form++) {
            ok = element_case(form, va, pa, leaf);
            if (!ok)
                uart_printf("element form %u pa %lx cause %lu tval %lx vstart %lu\n",
                            form,
                            pa,
                            vt_trap_cause,
                            vt_trap_tval,
                            vt_trap_vstart);
        }
    }
    VT_CSR_WRITE(satp, 0);
    __asm__ volatile("sfence.vma" ::: "memory");
    return ok && !vt_trap_count;
}
