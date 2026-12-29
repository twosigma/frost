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

#include "vec_test.h"

#ifndef PROBE_VLEN
#define PROBE_VLEN 256
#endif

#ifndef PROBE_LMUL
#define PROBE_LMUL 8
#endif

#ifndef PROBE_MODE
#define PROBE_MODE 0
#endif

enum {
    LINES = 4096,
    HALF_LINES = LINES / 2,
    LINE_BYTES = 64,
    STREAM_BYTES = LINES * LINE_BYTES,
    HALF_BYTES = HALF_LINES * LINE_BYTES,
    GROUP_BYTES = (PROBE_VLEN / 8) * PROBE_LMUL,
    CHASE_LOADS = 256,
    HOME_SETS = 2 * 1024 * 1024 / (LINE_BYTES * 4),
};
typedef struct {
    uintptr_t next;
    uint64_t padding[7];
} line;
_Static_assert(sizeof(line) == LINE_BYTES, "one cache line");
typedef struct {
    uintptr_t result;
    uintptr_t cycles;
} sample;

extern sample scan(const line *data, unsigned groups);
extern sample chase(const line *data, unsigned groups);
extern sample copy_dep_loop(const line *src, line *dst, unsigned pairs);
extern sample copy_indep_loop(const line *src, line *dst, unsigned pairs);
extern sample mixed_loop(const line *src, line *dst, unsigned groups);

static uintptr_t word_at(const line *base, unsigned byte_offset)
{
    unsigned line_idx = byte_offset / LINE_BYTES;
    unsigned off = byte_offset % LINE_BYTES;
    return off == 0 ? base[line_idx].next : base[line_idx].padding[off / sizeof(uint64_t) - 1];
}

int main(void)
{
    __asm__ volatile("csrci mstatus,8" ::: "memory");
    vt_enable_vector();
    vt_trap_install();
    VT_EQ(vt_vlenb(), PROBE_VLEN / 8, "VLEN");
    const line *data = (const line *) (uintptr_t) 0x80000000u;

    // Keep the tag array's reset walk outside the measurement windows.
    while (VT_CSR_READ(mcycle) < 2 * HOME_SETS) {
    }

#if PROBE_MODE == 0
    // The simulation image contains two identical tours in disjoint regions.
    sample cold = scan(data, STREAM_BYTES / (4 * GROUP_BYTES));
    sample resident = scan(data, STREAM_BYTES / (4 * GROUP_BYTES));
    sample hot_chain = chase(data, CHASE_LOADS / 16);
    sample cold_chain = chase(data + LINES, CHASE_LOADS / 16);

    uintptr_t signature = 0;
    for (unsigned off = STREAM_BYTES - 4 * GROUP_BYTES; off < STREAM_BYTES; off += GROUP_BYTES)
        signature += word_at(data, off);

    VT_EQ(cold.result, signature, "cold stream data");
    VT_EQ(resident.result, signature, "resident stream data");
    VT_EQ(hot_chain.result, (uintptr_t) data, "hot chain data");
    VT_EQ(cold_chain.result, (uintptr_t) (data + LINES), "cold chain data");
    VT_EQ(vt_trap_count, 0, "traps");
    vt_puts("VECTOR_MEMORY ");
    vt_dec(cold.cycles);
    vt_putc(' ');
    vt_dec(resident.cycles);
    vt_putc(' ');
    vt_dec(hot_chain.cycles);
    vt_putc(' ');
    vt_dec(cold_chain.cycles);
    vt_putc('\n');
#else
    line *dst = (line *) (uintptr_t) (0x80000000u + STREAM_BYTES);
#if PROBE_MODE == 1
    sample cold = copy_dep_loop(data, dst, HALF_BYTES / (2 * GROUP_BYTES));
    sample resident = copy_dep_loop(data, dst, HALF_BYTES / (2 * GROUP_BYTES));
    uintptr_t signature = word_at(data, HALF_BYTES - GROUP_BYTES);
    VT_EQ(cold.result, signature, "cold copy_dep data");
    VT_EQ(resident.result, signature, "resident copy_dep data");
    VT_EQ(dst[0].next, data[0].next, "copy_dep dst0");
    VT_EQ(dst[HALF_LINES - 1].next, data[HALF_LINES - 1].next, "copy_dep dst_last");
    VT_EQ(vt_trap_count, 0, "traps");
    vt_puts("VECTOR_STORE copy_dep ");
    vt_dec(cold.cycles);
    vt_putc(' ');
    vt_dec(resident.cycles);
    vt_putc('\n');
#elif PROBE_MODE == 2
    sample cold = copy_indep_loop(data, dst, HALF_BYTES / (2 * GROUP_BYTES));
    sample resident = copy_indep_loop(data, dst, HALF_BYTES / (2 * GROUP_BYTES));
    uintptr_t signature = word_at(data, HALF_BYTES - GROUP_BYTES);
    VT_EQ(cold.result, signature, "cold copy_indep data");
    VT_EQ(resident.result, signature, "resident copy_indep data");
    VT_EQ(dst[0].next, 9, "copy_indep dst0");
    VT_EQ(dst[HALF_LINES - 1].next, 9, "copy_indep dst_last");
    VT_EQ(vt_trap_count, 0, "traps");
    vt_puts("VECTOR_STORE copy_indep ");
    vt_dec(cold.cycles);
    vt_putc(' ');
    vt_dec(resident.cycles);
    vt_putc('\n');
#elif PROBE_MODE == 3
    sample cold = mixed_loop(data, dst, STREAM_BYTES / (2 * GROUP_BYTES));
    sample resident = mixed_loop(data, dst, STREAM_BYTES / (2 * GROUP_BYTES));
    uintptr_t signature =
        word_at(data, STREAM_BYTES - 2 * GROUP_BYTES) + word_at(data, STREAM_BYTES - GROUP_BYTES);
    VT_EQ(cold.result, signature, "cold mixed data");
    VT_EQ(resident.result, signature, "resident mixed data");
    VT_EQ(dst[0].next, 7, "mixed dst0");
    VT_EQ(dst[HALF_LINES - 1].next, 7, "mixed dst_last");
    VT_EQ(vt_trap_count, 0, "traps");
    vt_puts("VECTOR_STORE mixed ");
    vt_dec(cold.cycles);
    vt_putc(' ');
    vt_dec(resident.cycles);
    vt_putc('\n');
#else
#error "unsupported PROBE_MODE"
#endif
#endif
    return vt_finish("vector_memory");
}
