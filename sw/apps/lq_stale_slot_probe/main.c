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

/*
 * lq_stale_slot_probe: a cached load must complete with its own data across
 * two partial flushes and ROB-tag reuse.
 *
 * The load queue tracks up to four cached responses. A partial flush marks a
 * killed response's slot with cs_drop. The slot stays busy until its
 * response drains, but the queue entry is freed immediately. A later load
 * can reuse that entry while the slot records the killed load's ROB tag.
 * A second flush must ignore this stale tag: clearing the live entry's
 * issued bit could launch it twice, letting its second response complete
 * the next load allocated there.
 *
 * iter.S creates two branch recoveries around a marker load N and ten
 * following loads P. The hazard needs rnd bit 0 set (arm Y correct) and both
 * branches mispredicted. A P result of -1 identifies N's second response.
 * The live-slot identity assertion detects the cleared issued bit on the
 * cycle after the flush. The data check needs an allocation between N's
 * coalesced, back-to-back responses, so it catches fewer failures.
 *
 * prepare_pool writes and evicts all pool signatures and -1 marker lines;
 * no prior DRAM contents are required. Each probed line is loaded at most
 * once. Recording each block's line 0 also checks that initialization held.
 */

#include "cache_evict.h"
#include "uart.h"
#include <stdint.h>

#ifndef STALE_ITERS
#define STALE_ITERS 512u
#endif

/* Cached DDR inside the 64 MiB simulation model: 2 MiB of 4 KiB pool
 * blocks, L2 aliases, marker lines with their aliases, and result records.
 * L2_ALIAS follows CACHE_L2_BYTES (FROST_L2_CACHE_BYTES at build time), with
 * an explicit -DL2_ALIAS override available. Both supported capacities use
 * four ways. A 4 MiB L2 starts the pool 32 MiB lower so every region fits.
 * At 2 MiB the alias regions start at 0x83200000 and 0x83400000, the markers
 * at 0x83600000 (alias regions through 0x83A00000) and results at 0x83C00000.
 * Each alias keeps its selected tag and adjusts its index for the L2 hash. */
#ifndef L2_ALIAS
#define L2_ALIAS (1ul * CACHE_L2_BYTES)
#endif
#define POOL_BASE (L2_ALIAS > 0x200000ul ? 0x81000000ul : 0x83000000ul)
#define L2_WAYS 4u
#define L2_WAY_BYTES (L2_ALIAS / L2_WAYS)
/* The 2 MiB pool contributes four lines per set at 2 MiB, two at 4 MiB.
 * Supply eight distinct conflicting lines in either configuration. */
#define L2_ALIAS_PASSES (L2_ALIAS > 0x200000ul ? 4u : 2u)
#define MARK_BASE (POOL_BASE + (L2_ALIAS_PASSES + 1ul) * L2_ALIAS)
#define OUT_BASE (MARK_BASE + (L2_ALIAS_PASSES + 1ul) * L2_ALIAS)
#define NPROBE 11u /* N and P1..P10 */
#define SEED 0x9E3779B97F4A7C15ul

void lq_stale_run(unsigned long iters,
                  unsigned long pool,
                  unsigned long markers,
                  unsigned long *out,
                  unsigned long seed);

/* Offsets loaded inside a block: line 0, A1..A3, A4..A8, P set 1, P set 2. */
static const unsigned short probed_off[] = {
    0,    64,   128,  192,  256,  320,  384,  448,  512,  1024, 1088, 1152, 1216, 1280, 1344,
    1408, 1472, 1536, 1600, 2048, 2112, 2176, 2240, 2304, 2368, 2432, 2496, 2560, 2624,
};
#define NPROBED (sizeof(probed_off) / sizeof(probed_off[0]))

static inline unsigned long sig(unsigned long blk, unsigned long off)
{
    return 0x5000000000000000ul | (blk << 16) | off;
}

static inline unsigned long xorshift(unsigned long *s)
{
    unsigned long x = *s;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    *s = x;
    return x;
}

static inline void sd64(unsigned long addr, unsigned long v)
{
    *(volatile unsigned long *) addr = v;
}

static inline unsigned long ld64(unsigned long addr)
{
    return *(volatile unsigned long *) addr;
}

/* Write every probed line's signature and the -1 markers, then push them
 * out of both cache levels. The alias sweeps replace L1D lines and cause
 * the home to evict their inclusive copies. Home eviction probes both
 * private sectors and merges dirty replies before writing the victim to DDR.
 * At 2 MiB, each probed line's L2 set holds four probed lines; at 4 MiB,
 * it holds two. Two or four passes respectively over their L2 aliases
 * produce eight distinct misses per set, exceeding the seven needed to
 * evict every prior line from a four-way tree-PLRU set. A marker's set may
 * hold no probed line,
 * so each marker also reads the lines 1 to 2 * L2_WAYS - 1 L2 ways above it
 * (one of them pass 1's alias): with the passes, at least 2 * L2_WAYS - 1
 * misses in its set. The passes also sweep the L1D, which is much smaller
 * than they are. */
static void prepare_pool(void)
{
    for (unsigned long i = 0; i < STALE_ITERS; i++) {
        unsigned long blk = POOL_BASE + i * 4096ul;
        for (unsigned k = 0; k < NPROBED; k++)
            sd64(blk + probed_off[k], sig(i, probed_off[k]));
        sd64(MARK_BASE + i * 64ul, ~0ul);
        for (unsigned k = 0; k < 16; k++)
            sd64(OUT_BASE + i * 128ul + k * 8ul, 0x5A5A000000000000ul | k);
    }
    __asm__ volatile("fence" ::: "memory");
    __asm__ volatile("fence.i" ::: "memory");
    for (unsigned pass = 1; pass <= L2_ALIAS_PASSES; pass++) {
        unsigned long alias = pass * L2_ALIAS;
        for (unsigned long i = 0; i < STALE_ITERS; i++) {
            unsigned long blk = POOL_BASE + i * 4096ul;
            for (unsigned k = 0; k < NPROBED; k++)
                (void) ld64(cache_l2_alias(blk + probed_off[k], blk + probed_off[k] + alias));
            uintptr_t marker = MARK_BASE + i * 64ul;
            (void) ld64(cache_l2_alias(marker, marker + alias));
        }
    }
    for (unsigned way = 1; way < 2 * L2_WAYS; way++) {
        for (unsigned long i = 0; i < STALE_ITERS; i++) {
            uintptr_t marker = MARK_BASE + i * 64ul;
            (void) ld64(cache_l2_alias(marker, marker + way * L2_WAY_BYTES));
        }
    }
    __asm__ volatile("fence" ::: "memory");
}

int main(void)
{
    unsigned long arm_y = 0, fail_iters = 0, fail_values = 0, marker_bad = 0, line0_sig_bad = 0;
    unsigned long reported = 0, rng = SEED;

    uart_printf("\r\nlq_stale_slot_probe: %lu iterations, pool @%lx, markers @%lx\r\n",
                (unsigned long) STALE_ITERS,
                POOL_BASE,
                MARK_BASE);

    prepare_pool();
    lq_stale_run(STALE_ITERS, POOL_BASE, MARK_BASE, (unsigned long *) OUT_BASE, SEED);

    for (unsigned long i = 0; i < STALE_ITERS; i++) {
        unsigned long r = xorshift(&rng);
        const volatile unsigned long *out = (const volatile unsigned long *) (OUT_BASE + i * 128ul);
        unsigned long set_off = (r & 2) ? 2048ul : 1024ul;
        unsigned long bad = 0;

        if (out[11] != sig(i, 0)) {
            line0_sig_bad++;
            if (reported < 8) {
                reported++;
                uart_printf("  iter %lu: line 0 read %lx, expected its signature %lx\r\n",
                            i,
                            out[11],
                            sig(i, 0));
            }
            continue;
        }
        if (!(r & 1))
            continue; /* arm X was the correct path: nothing to check */
        arm_y++;

        if (out[0] != ~0ul) {
            marker_bad++;
            if (reported < 8) {
                reported++;
                uart_printf("  iter %lu: N read %lx, expected -1\r\n", i, out[0]);
            }
        }
        for (unsigned k = 1; k < NPROBE; k++) {
            unsigned long expect = sig(i, set_off + (k - 1) * 64ul);
            unsigned long got = out[k];
            if (got != expect) {
                bad++;
                fail_values++;
                if (reported < 8) {
                    reported++;
                    if (got == ~0ul)
                        uart_printf("  iter %lu rnd=%lx: P%u = -1 (N's data), expected %lx\r\n",
                                    i,
                                    r & 3,
                                    k,
                                    expect);
                    else if ((got >> 60) == 5)
                        uart_printf("  iter %lu rnd=%lx: P%u = %lx (block %lu offset %lu's "
                                    "line), expected %lx\r\n",
                                    i,
                                    r & 3,
                                    k,
                                    got,
                                    (got >> 16) & 0xFFFFFul,
                                    got & 0xFFFFul,
                                    expect);
                    else
                        uart_printf("  iter %lu rnd=%lx: P%u = %lx, expected %lx\r\n",
                                    i,
                                    r & 3,
                                    k,
                                    got,
                                    expect);
                }
            }
        }
        if (bad)
            fail_iters++;
    }

    uart_printf("lq_stale_slot_probe: arm-Y iterations=%lu, iterations with a wrong P=%lu, "
                "wrong P values=%lu, bad markers=%lu, bad line-0 signatures=%lu\r\n",
                arm_y,
                fail_iters,
                fail_values,
                marker_bad,
                line0_sig_bad);
    uart_printf((fail_iters == 0 && marker_bad == 0 && line0_sig_bad == 0) ? "<<PASS>>\r\n"
                                                                           : "<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
