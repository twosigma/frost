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
 * Cache geometry and line eviction for test programs.
 *
 * The L1I and L2 are 4-way with tree pseudo-LRU replacement. Successful
 * fills and hits mark the accessed way most recently used. A failed refill
 * leaves its reserved way invalid and eligible for reuse after release.
 * The L1D is 4-way with 1-bit per-way NRU replacement and bimodal insertion.
 * Each way has a used bit (1 = recently used, 0 = victim candidate).
 * Victim selection picks the lowest eligible invalid way, else
 * the lowest eligible way with NRU bit 0. If no eligible way has bit 0,
 * the lowest eligible way is the victim. A miss fill into a full set
 * whose NRU bits are all 1 clears the
 * other ways to 0. A grant_touch_q promotion of way 0 also clears the others
 * if their bits are all 1. A fill sets the filled way's NRU bit to 1 only on an
 * upgrade hit, when grant_touch_q promotes it (a read is attached to its
 * miss or another miss of its set is still not installed), or when the
 * insertion LFSR's low seven bits are zero. Otherwise it installs with bit 0. A hit sets the
 * accessed way's NRU bit to 1. A program that pushes a line out of the L1D with other lines of its
 * set touches each of them with cache_touch_line, which reads the line and then hits it so every
 * touch ends with the line's NRU bit set to 1; CACHE_EVICTING_LINES lines not already cached,
 * touched that way, evict every line the set held (hw/rtl/lib/cache/README.md, "Sets and ways").
 *
 * The hit must reach the L1D. The load queue's L0 answers a repeated read of
 * the same doubleword, and a read issued before the line's fill completes
 * waits on the miss instead of hitting, so the second read takes the next
 * doubleword of the line at an address that depends on the first read's
 * value.
 */
#ifndef CACHE_EVICT_H
#define CACHE_EVICT_H

#include <stdint.h>

#define CACHE_L1D_BYTES (128u * 1024u)
#define CACHE_L1D_WAYS 4u
/* Lines this far apart share an L1D set. */
#define CACHE_L1D_WAY_BYTES (CACHE_L1D_BYTES / CACHE_L1D_WAYS)
/* The L2 capacity of the build the program runs on: 2 MiB by default; the
 * VCU118 board build uses 4 MiB (build the program with FROST_L2_CACHE_BYTES
 * set, or -DFROST_L2_CACHE_BYTES=...). */
#ifndef CACHE_L2_BYTES
#ifdef FROST_L2_CACHE_BYTES
#define CACHE_L2_BYTES FROST_L2_CACHE_BYTES
#else
#define CACHE_L2_BYTES (2u * 1024u * 1024u)
#endif
#endif
#if defined(FROST_L2_CACHE_BYTES) && CACHE_L2_BYTES != FROST_L2_CACHE_BYTES
#error "Conflicting L2 capacities"
#endif
#define CACHE_L2_WAYS 4u
/* One physical-tag increment. Construct collisions across capacity boundaries. */
#define CACHE_L2_WAY_BYTES (CACHE_L2_BYTES / CACHE_L2_WAYS)
/* Lines of a set, not already cached and each touched with
 * cache_touch_line (ending with its NRU bit set to 1), that evict any
 * previously installed line when all ways are eligible. Up to ways - 1
 * fills take invalid or 0-NRU ways
 * until all ways are 1, one fill evicts way 0 and clears the other ways to 0,
 * and up to ways - 1 more fills sweep those cleared ways. */
#define CACHE_EVICTING_LINES (2u * CACHE_L1D_WAYS - 1u)

/* Keep candidate's physical tag and byte offset, replacing its set bits so
 * it shares address's hashed L2 set. These test regions use 32-bit physical
 * addresses and 64-byte L2 lines. A caller supplies a different tag
 * within its allocated DDR region; a fixed way stride alone need not collide. */
static inline uintptr_t frost_l2_collision_addr(uintptr_t address, uintptr_t candidate)
{
    uintptr_t index_mask = CACHE_L2_WAY_BYTES - 64u;
    candidate = (candidate & ~index_mask) | (address & index_mask);
    uint32_t changed = (uint32_t) (address ^ candidate);
    for (uint32_t high = CACHE_L2_BYTES, low = CACHE_L2_WAY_BYTES / 2u; high != 0u && low >= 64u;
         high <<= 1, low >>= 1) {
        if (changed & high)
            candidate ^= low;
    }
    return candidate;
}

/* Retain the original helper name for existing eviction fixtures. */
static inline uintptr_t cache_l2_alias(uintptr_t address, uintptr_t candidate)
{
    return frost_l2_collision_addr(address, candidate);
}

/* Read the 32-byte line holding p, then hit it in the L1D, which sets its
 * way's NRU bit to 1. p is 8-byte aligned and not in the line's last
 * doubleword. Returns the sum of the two doublewords read. */
static inline uint64_t cache_touch_line(uintptr_t p)
{
    uint64_t first = *(volatile uint64_t *) p;
    uint64_t zero;
    __asm__ volatile("and %0, %1, zero" : "=r"(zero) : "r"(first));
    return first + *(volatile uint64_t *) (p + 8u + zero);
}

#endif /* CACHE_EVICT_H */
