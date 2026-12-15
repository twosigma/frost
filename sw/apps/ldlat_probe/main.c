/*
 *    Copyright (c) 2026 John Goodacre.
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
 * Load-to-use latency probe. Each chain is a ring of dependent 8-byte loads,
 * timed over unrolled groups of eight after a warm pass. Layouts:
 *   spread: one node per page, at page offset (i * 64) & 0xfc0 (distinct
 *           L1D sets and L0 slots);
 *   same:   one node per page, all at page offset 0x100;
 *   random: every 64-byte line of the pages, in a random cycle (as the
 *           armcompare chase.c over 16 KiB).
 * Bare chains use the physical layout with translation off; Sv39 chains map
 * DVA page i to DATA page i with 4 KiB leaves and load through MPRV (MPP=S).
 * Check the final link and its successor against the constructed order.
 * Require the full instruction count and at least one cycle per two instructions.
 * LDLAT_LIMITS also enforces the cycle ceilings.
 */
#include "uart.h"
#include <stdint.h>

#define ROOT 0x82000000ul
#define DATA 0x81000000ul
#define DVA 0x10000000ul
#define SV39 (8ul << 60)
#define RW 0xc7ul

struct result {
    unsigned long last, next, retired;
};
extern unsigned long ld_chain(unsigned long start,
                              unsigned long warm,
                              unsigned long groups,
                              unsigned long id,
                              unsigned long sv39,
                              struct result *result);
struct timing {
    unsigned long cycles, retired;
};
extern struct timing add_chain(unsigned long, unsigned long);
static int failures;

enum { SPREAD, SAME, RANDOM };
static const char *const layout_name[] = {"spread", "same", "random"};

static unsigned long pte(unsigned long pa, unsigned long flags)
{
    return ((pa >> 12) << 10) | flags;
}

static void map_pages(unsigned pages)
{
    volatile unsigned long *l2 = (void *) ROOT;
    volatile unsigned long *l1 = (void *) (ROOT + 4096);
    volatile unsigned long *l0 = (void *) (ROOT + 8192);
    for (unsigned i = 0; i < 512; i++) {
        l2[i] = 0;
        l1[i] = 0;
        l0[i] = 0;
    }
    l2[0] = pte(ROOT + 4096, 1);
    l1[DVA >> 21] = pte(ROOT + 8192, 1);
    for (unsigned i = 0; i < pages; i++)
        l0[i] = pte(DATA + i * 4096ul, RW);
    unsigned long s = SV39 | (ROOT >> 12);
    __asm__ volatile("fence rw,rw; csrw satp, %0; sfence.vma" : : "r"(s) : "memory");
}

static unsigned long rng = 0x9E3779B97F4A7C15ul;
static unsigned long rnd(void)
{
    rng ^= rng << 13;
    rng ^= rng >> 7;
    rng ^= rng << 17;
    return rng;
}

static unsigned short order[1024];

static unsigned long node_offset(unsigned layout, unsigned i)
{
    if (layout == RANDOM)
        return i * 64ul;
    if (layout == SPREAD)
        return i * 4096ul + ((i * 64ul) & 0xfc0);
    return i * 4096ul + 0x100;
}

/* Builds the ring at DATA with pointers into the chosen address space and
 * returns the first node's offset from the base. */
static unsigned long build(unsigned layout, unsigned pages, unsigned long base, unsigned *nodes)
{
    unsigned n = layout == RANDOM ? pages * 64 : pages;
    for (unsigned i = 0; i < n; i++)
        order[i] = (unsigned short) i;
    if (layout == RANDOM) {
        for (unsigned i = n - 1; i > 0; i--) {
            unsigned j = (unsigned) (rnd() % (i + 1));
            unsigned short t = order[i];
            order[i] = order[j];
            order[j] = t;
        }
    }
    for (unsigned i = 0; i < n; i++) {
        unsigned long oa = node_offset(layout, order[i]);
        unsigned long ob = node_offset(layout, order[(i + 1) % n]);
        *(volatile unsigned long *) (DATA + oa) = base + ob;
    }
    __asm__ volatile("fence rw,rw" ::: "memory");
    *nodes = n;
    return node_offset(layout, order[0]);
}

/* Cycles per load, in hundredths. */
static unsigned long run(unsigned layout, unsigned pages, unsigned sv39, unsigned id)
{
    unsigned n;
    unsigned long base = sv39 ? DVA : DATA;
    unsigned long first = build(layout, pages, base, &n);
    unsigned groups = 64;
    unsigned warm = 2 * n + 16;
    struct result r;
    unsigned long cycles = ld_chain(base + first, warm, groups, id, sv39, &r);
    unsigned end = (warm + groups * 8) % n;
    /* A second sample catches a self-loop even when the walk ends at node zero. */
    if (r.last != base + node_offset(layout, order[end]) ||
        r.next != base + node_offset(layout, order[(end + 1) % n])) {
        uart_printf("LDLAT bad links id=%x last=%lx next=%lx\n", id, r.last, r.next);
        failures++;
    }
    /* Eight loads and two loop instructions per group, plus three counter
     * reads between instret samples. At most two instructions retire per cycle. */
    if (r.retired != groups * 10 + 3 || cycles < groups * 10 / 2) {
        uart_printf("LDLAT invalid id=%x cycles=%lu instret=%lu\n", id, cycles, r.retired);
        failures++;
    }
    return cycles * 100 / (groups * 8);
}

static void check(const char *what, unsigned long v, unsigned long limit)
{
#ifdef LDLAT_LIMITS
    if (v > limit) {
        uart_printf("LDLAT over limit: %s %lu.%02lu above %lu.%02lu\n",
                    what,
                    v / 100,
                    v % 100,
                    limit / 100,
                    limit % 100);
        failures++;
    }
#else
    (void) what;
    (void) v;
    (void) limit;
#endif
}

/* Limits in hundredths of a cycle per load (2026-11-29 simulation: L0 hits
 * 3.01 to 3.03 with translation off and 4.01 with Sv39 at every page count;
 * L1D hits 7.01 bare and 8.01 with Sv39). */
#ifndef LIMIT_L0
#define LIMIT_L0 310 /* L0 hit, translation off */
#endif
#ifndef LIMIT_SV39
#define LIMIT_SV39 100 /* added by Sv39 translation, at every page count */
#endif
#ifndef LIMIT_L1D
#define LIMIT_L1D 910 /* L1D hit, translation off */
#endif
#ifndef L0_PAGES
#define L0_PAGES 8 /* pages that one page offset spans in the hashed 512-entry L0 */
#endif

static unsigned long limit_for(unsigned layout, unsigned pages, unsigned sv39)
{
    unsigned l1d = layout != SPREAD && pages > L0_PAGES;
    return (l1d ? LIMIT_L1D : LIMIT_L0) + (sv39 ? LIMIT_SV39 : 0);
}

int main(void)
{
    static const unsigned counts[] = {1, 2, 4, 16};
    uart_puts("LDLAT begin\n");
    struct timing add = add_chain(16, 0x7100);
    unsigned long a = add.cycles;
    if (add.retired != 16 * 34 + 3 || a < 16 * 34 / 2) {
        uart_printf("LDLAT invalid add cycles=%lu instret=%lu\n", a, add.retired);
        failures++;
    }
    uart_printf("LDLAT add cycles/add=%lu.%02lu\n", a * 100 / 512 / 100, a * 100 / 512 % 100);
    for (unsigned layout = 0; layout < 3; layout++) {
        for (unsigned sv39 = 0; sv39 < 2; sv39++) {
            for (unsigned c = 0; c < 4; c++) {
                unsigned pages = counts[c];
                /* The 16-page random ring spans 64 KiB, within the default 128 KiB
                 * L1D; its 16 pages also fit the DTLB. */
                if (sv39)
                    map_pages(16);
                else
                    __asm__ volatile("csrw satp, zero; sfence.vma" ::: "memory");
                unsigned id = 0x7000 + layout * 0x100 + sv39 * 0x80 + pages;
                unsigned long v = run(layout, pages, sv39, id);
                uart_printf("LDLAT %s %s pages=%u cycles/load=%lu.%02lu\n",
                            layout_name[layout],
                            sv39 ? "sv39" : "bare",
                            pages,
                            v / 100,
                            v % 100);
                check(layout_name[layout], v, limit_for(layout, pages, sv39));
            }
        }
    }
    __asm__ volatile("csrw satp, zero; sfence.vma" ::: "memory");
    if (failures) {
        uart_printf("<<FAIL>> %d load latency probe failures\n", failures);
        return 1;
    }
    uart_puts("LDLAT <<PASS>>\n");
    return 0;
}
