/*
 * Copyright (c) 2026 John Goodacre.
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

/*
 * Profiling events on the HPM counters (cpu_ooo/perf/README.md, "Profiling
 * events on the HPM counters").
 *
 * With PERF_COUNTERS=1, mhpmevent3..9 select seven profiling events by code
 * 0x100 + index, and each HPM delta over a region must match the profiling
 * counter's snapshot delta over the same region within a few cycles (the
 * windows open and close on adjacent CSR instructions). mhpmevent10 selects
 * event 0 with MINH set and must stay zero in M-mode. Non-selectable codes
 * (an occupancy sum, an index past the last counter) read back zero.
 *
 * With PERF_COUNTERS=0, the codes read back zero, nothing traps, and the
 * counters stay zero.
 */

#include <stdint.h>

#include "tomasulo_profile.h"

#define MINH (1ul << 62)
#define PERF_BASE 0x100ul
#define HPM_MASK 0x7F8ul /* mcountinhibit HPM3..10 */
#define NUM_CMP 7
/* Windows differ by the CSR instructions at their ends and the HPM
 * counters' extra routing register. */
#define TOLERANCE 64u

#define csr_read_num(num)                                                                          \
    ({                                                                                             \
        unsigned long v_;                                                                          \
        __asm__ volatile("csrr %0, " #num : "=r"(v_));                                             \
        v_;                                                                                        \
    })
#define csr_write_num(num, val)                                                                    \
    do {                                                                                           \
        unsigned long v_ = (val);                                                                  \
        __asm__ volatile("csrw " #num ", %0" : : "r"(v_));                                         \
    } while (0)

/* Profiling indices on counters 3..9: dispatch fire, dispatch stall,
 * front-end bubble, ROB empty, ROB head wait, LQ memory reads, L2 accesses. */
static const unsigned g_events[NUM_CMP] = {0, 1, 2, 18, 42, 66, 114};

static int g_ok = 1;

static void check(const char *name, unsigned long got, unsigned long want)
{
    int ok = (got == want);
    if (!ok)
        g_ok = 0;
    uart_printf("%s %s: got=%lx want=%lx\n", ok ? "[PASS]" : "[FAIL]", name, got, want);
}

static void write_event(unsigned n, unsigned long v)
{
    switch (n) {
        case 3:
            csr_write_num(0x323, v);
            break;
        case 4:
            csr_write_num(0x324, v);
            break;
        case 5:
            csr_write_num(0x325, v);
            break;
        case 6:
            csr_write_num(0x326, v);
            break;
        case 7:
            csr_write_num(0x327, v);
            break;
        case 8:
            csr_write_num(0x328, v);
            break;
        case 9:
            csr_write_num(0x329, v);
            break;
        default:
            csr_write_num(0x32A, v);
            break;
    }
}

static unsigned long read_event(unsigned n)
{
    switch (n) {
        case 3:
            return csr_read_num(0x323);
        case 4:
            return csr_read_num(0x324);
        case 5:
            return csr_read_num(0x325);
        case 6:
            return csr_read_num(0x326);
        case 7:
            return csr_read_num(0x327);
        case 8:
            return csr_read_num(0x328);
        case 9:
            return csr_read_num(0x329);
        default:
            return csr_read_num(0x32A);
    }
}

static unsigned long read_counter(unsigned n)
{
    switch (n) {
        case 3:
            return csr_read_num(0xB03);
        case 4:
            return csr_read_num(0xB04);
        case 5:
            return csr_read_num(0xB05);
        case 6:
            return csr_read_num(0xB06);
        case 7:
            return csr_read_num(0xB07);
        case 8:
            return csr_read_num(0xB08);
        case 9:
            return csr_read_num(0xB09);
        default:
            return csr_read_num(0xB0A);
    }
}

static void zero_counters(void)
{
    csr_write_num(0xB03, 0);
    csr_write_num(0xB04, 0);
    csr_write_num(0xB05, 0);
    csr_write_num(0xB06, 0);
    csr_write_num(0xB07, 0);
    csr_write_num(0xB08, 0);
    csr_write_num(0xB09, 0);
    csr_write_num(0xB0A, 0);
}

static uint64_t read_perf(unsigned idx)
{
    csr_write_imm(CSR_MPERFSEL, idx);
    return tomasulo_profile_read_selected_counter64();
}

/* Cached DDR, 16 MiB in: above the program's .ddr_* sections and inside the
 * simulation's DDR model, so the region misses the L1D and reaches the L2. */
#define g_buf ((volatile uint64_t *) 0x81000000ul)

/* Loads, stores, branches and a dependent chain, so every event moves. */
static uint64_t __attribute__((noinline)) workload(void)
{
    uint64_t acc = 1;
    for (unsigned rep = 0; rep < 8; rep++) {
        for (unsigned i = 0; i < 512; i++) {
            uint64_t v = g_buf[(i * 37u) & 511u];
            if (v & 1)
                acc = acc * 3 + v;
            else
                acc ^= v + i;
            g_buf[i] = acc;
        }
    }
    return acc;
}

int main(void)
{
    uint32_t count = (uint32_t) csr_read_imm(CSR_MPERFCOUNT);
    uint64_t start[NUM_CMP], stop[NUM_CMP];
    unsigned long hpm[8];

    uart_printf("hpm_perf_event_test\n");
    if (count != 0)
        uart_printf("Profiling counters: %u\n", (unsigned) count);
    else
        uart_printf("Profiling counters: absent\n");


    csr_write_num(0x320, HPM_MASK);
    /* Readback: a selectable code holds; others select zero. */
    write_event(3, PERF_BASE + 67); /* ROB occupancy sum: not selectable */
    check("sum code reads zero", read_event(3), 0);
    write_event(3, PERF_BASE + 141); /* past the last counter */
    check("index 141 reads zero", read_event(3), 0);
    write_event(3, PERF_BASE + 110); /* L1D access: adds up to 3 */
    check("L1D access code reads zero", read_event(3), 0);
    write_event(3, 3); /* fixed event still selectable */
    check("fixed event reads back", read_event(3), 3);

    for (unsigned k = 0; k < NUM_CMP; k++)
        write_event(3 + k, PERF_BASE + g_events[k]);
    write_event(10, MINH | PERF_BASE);
    for (unsigned k = 0; k < NUM_CMP; k++)
        check("code reads back", read_event(3 + k), count ? PERF_BASE + g_events[k] : 0);
    check("MINH code reads back", read_event(10), count ? (MINH | PERF_BASE) : MINH);
    zero_counters();

    /* Open both windows on adjacent CSR instructions. */
    csr_write_num(0x320, 0);
    csr_write_imm(CSR_MPERFCTL, 1U);
    for (unsigned k = 0; k < NUM_CMP; k++)
        start[k] = read_perf(g_events[k]);
    uint64_t acc = workload();
    csr_write_imm(CSR_MPERFCTL, 1U);
    csr_write_num(0x320, HPM_MASK);
    for (unsigned k = 0; k < NUM_CMP; k++)
        stop[k] = read_perf(g_events[k]);
    for (unsigned n = 3; n <= 10; n++)
        hpm[n - 3] = read_counter(n);
    uart_printf("workload acc=%lx\n", (unsigned long) acc);

    for (unsigned k = 0; k < NUM_CMP; k++) {
        uint64_t perf = stop[k] - start[k];
        uint64_t got = hpm[k];
        uint64_t diff = got > perf ? got - perf : perf - got;
        int ok = count ? (diff <= TOLERANCE) : (got == 0 && perf == 0);
        if (!ok)
            g_ok = 0;
        uart_printf("%s mhpmcounter%u event %u: hpm=%lu mperf=%lu\n",
                    ok ? "[PASS]" : "[FAIL]",
                    3 + k,
                    g_events[k],
                    (unsigned long) got,
                    (unsigned long) perf);
    }
    if (count) {
        /* The region must exercise the comparison, not match on zero. */
        check("dispatch fire counted", hpm[0] > 4000, 1);
        check("ROB head wait counted", hpm[4] > 100, 1);
        check("LQ reads counted", hpm[5] > 10, 1);
        check("L2 accesses counted", hpm[6] > 16, 1);
    }
    check("MINH counter stays zero in M", hpm[7], 0);

    write_event(3, 0);
    write_event(4, 0);
    write_event(5, 0);
    write_event(6, 0);
    write_event(7, 0);
    write_event(8, 0);
    write_event(9, 0);
    write_event(10, 0);
    csr_write_num(0x320, 0);

    uart_printf(g_ok ? "\n<<PASS>>\n" : "\n<<FAIL>>\n");
    for (;;) {
    }
    return 0;
}
