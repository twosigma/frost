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
 * Cache performance events, independent of riscv_pkg. Cache controllers
 * register their events; the hierarchy carries them to the CPU.
 */
package cache_perf_pkg;

  // Width of the per-instance outstanding-miss count: enough for up to 31
  // miss-status slots, so an L2 with 16 counts all of them.
  localparam int unsigned MissOutstandingBits = 5;

  typedef struct packed {
    // Refills (pulses): fill, a demand or unclassified line read requested
    // from below; fill_prefetch, one identified as a prefetch. miss
    // also counts the misses that merge into or wait on a refill in flight,
    // so a refill count is the number of lines fetched. frost_cache counts
    // every allocation that fetches as fill, including generic L2 stream
    // prefetches, whose requests carry no prefetch tag. The coherence home
    // classifies accepted memory reads by their saved prefetch flag.
    // coherence_l1d leaves both zero.
    logic fill;
    logic fill_prefetch;
    // A scalar store accepted into a combining record contributes an access
    // and a buffer hit independently of the tag-stage event in this cycle.
    logic store_combined;
    logic store_combined_under_miss;
    // A read answered by the L1D's hit path, beside the controller, is an
    // access and a hit independently of the tag-stage event in this cycle.
    logic path_hit;
    logic path_hit_under_miss;
    // The coherence home excludes maintenance lookups from these events.
    logic access;
    logic hit;
    logic miss;
    // The L1D omits maintenance writebacks. The home counts a write accepted
    // by memory from a writeback slot while running, including a dirty
    // maintenance write.
    logic writeback;
    // Current miss occupancy. The aggregator sums unresolved logical misses
    // at L1D and occupied non-maintenance fill controls at L2.
    logic [MissOutstandingBits-1:0] miss_outstanding;
    // A hit resolved while a miss was outstanding. Deferred L1D hits carry
    // the shared lookup's classification through serialization.
    logic hit_under_miss;
    // At the coherence home, slot_full_stall counts demand retries that
    // neither allocate nor join a fill, including blocked demand hits.
    // An owner blocking the requested line or the victim of an otherwise
    // eligible fill counts as conflict_stall. A lookup can count for both.
    // For frost_cache, slot_full_stall counts an allocation with no
    // free miss-status slot, or no free writeback slot (every allocation in
    // a cache with one-cycle tags needs one; with delayed tags only a dirty
    // victim does). conflict_stall counts a request for a line in transition that
    // it can neither merge into nor wait on, a miss whose set has every way
    // owned by pending misses, or a write hit on a line still in a writeback
    // slot.
    logic slot_full_stall;
    logic conflict_stall;
  } cache_instance_perf_events_t;

  // In the component hierarchy, frost_cache reports write-fill and write-wait
  // costs for writes narrower than its line. These events exclude maintenance.
  // The default component L2 has 64-byte lines and receives L1D writebacks
  // and DMA writes of up to 32 bytes. frost_cache registers the events
  // without keep, so a build without the counters removes them.
  // The coherence home uses this bundle for DMA-write fills and optional
  // service observations. Its writeback slot observations include maintenance.
  typedef struct packed {
    // Optional service observations. Existing fields retain their bit positions.
    logic [MissOutstandingBits-1:0] wb_sent;
    logic [MissOutstandingBits-1:0] wb_valid;
    logic [MissOutstandingBits-1:0] wb_frozen;
    logic wb_alloc;
    logic prefetch_declined_wb;
    logic prefetch_pause;
    logic dma_accepted;
    // A write miss took a miss-status slot that fetches its line from the
    // level below to merge into (a pulse, with the miss).
    logic write_fill;
    // Miss-status slots held by those write misses this cycle (a level, a
    // subset of miss_outstanding).
    logic [MissOutstandingBits-1:0] write_fill_outstanding;
    // A write's tag-stage decision found a read of its line in flight: the
    // line's miss-status slot fetches for a read, or a read waits on it, so
    // the write waits (a conflict stall). The pulse marks the first such
    // decision of a wait, not the decisions that repeat it.
    logic write_read_wait;
    // The tag stage holds such a write this cycle, from a decision that
    // found the read until the write's next decision (a level).
    logic write_read_waiting;
  } cache_write_perf_events_t;

  // L1D probe page filter events (pulses; see the cache README, Probe page
  // filter). would_skip: a captured ProbeSnapshot or victim-recall ProbeRead
  // whose page the filter clears, in the observing and the active mode;
  // skipped: one the filter answers (active mode); forced: a captured
  // ProbeSnapshot or ProbeRead that takes the array lookup.
  typedef struct packed {
    logic would_skip;
    logic skipped;
    logic forced;
  } l1d_probe_filter_perf_events_t;

  typedef struct packed {
    cache_instance_perf_events_t l1i;
    cache_instance_perf_events_t l1d;
    cache_instance_perf_events_t l2;
    cache_write_perf_events_t    l2_write;
  } cache_hierarchy_perf_events_t;

  // cpu_top adds the fetch-provider stall event for the CPU.
  typedef struct packed {
    cache_hierarchy_perf_events_t hierarchy;
    logic                         l1i_fetch_miss_stall;
  } cache_perf_events_t;

endpackage : cache_perf_pkg
