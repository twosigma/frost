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

`ifndef L0_STORE_BOUNDARY_PROOF
/*
 * Load queue. Each load, LR and AMO holds an entry from dispatch until its
 * result enters cdb_stage, the one-entry register in front of the MEM CDB
 * adapter (advanced by i_result_accepted). Completed and flushed entries
 * leave holes that allocation reuses, so ring order is not age order: age
 * comes from ROB tags, and the ROB-head load has issue priority. Ordinary
 * loads issue out of order once older read fences and the SQ allow. Device
 * loads, LRs and AMOs leave only from the ROB head, and the data-memory
 * router holds a device read until every committed store has drained.
 */

module load_queue #(
    parameter bit CACHE_NORMAL_MEMORY = 1'b0,
    parameter int unsigned DEPTH = riscv_pkg::LqDepth,  // 8
    parameter bit ENABLE_L0_FAST_PATH = 1'b1,
    parameter bit PREISSUE_CANDIDATES = 1'b0,
    parameter int unsigned PREISSUE_SEL_WIDTH = 2,
    // With PREISSUE_CANDIDATES, select matches from MEM_RS ready vectors and
    // entry tags, or the direct MMU tag. This equals comparing candidate tags.
    parameter bit PREISSUE_READY_PICK = 1'b0,
    // The provider has already reduced each candidate to at most one winner.
    parameter bit PREISSUE_READY_ONEHOT = 1'b0,
    parameter int unsigned PREISSUE_RS_DEPTH = riscv_pkg::MemRsDepth,
    parameter int unsigned L0_CACHE_DEPTH = riscv_pkg::LqL0Depth,
    // The L0 index is hashed (lq_l0_cache); the LQ registers each port's
    // three low index bits beside its address. The store port's low index
    // bits come from i_cache_invalidate_index_lo (the SQ registers them) with
    // L0_STORE_INDEX_IN, else from the selected store address here.
    parameter bit L0_STORE_INDEX_IN = 1'b0,
    // The L0 writes a store one cycle after its launch, from a registered
    // tag verdict (lq_l0_cache STORE_DEFER).
    parameter bit L0_STORE_DEFER = 1'b0,
    parameter bit PREPARE_LOAD_WHILE_BUSY = riscv_pkg::PrepareLoadWhileBusy,
    parameter bit ENABLE_SQ_FORWARD_FAST_PATH = 1'b0,
    parameter bit MEM_RESPONSE_ERRORS = 1'b0,
    // The legacy local-BRAM path permits L0 caching. An AXI uncached region
    // must bypass L0 as well as the line caches.
    parameter bit CACHE_UNCACHED_DATA = 1'b1,
    parameter bit CACHED_TIER_EN = 1'b1,
    // Loads in [CACHED_BASE, CACHED_BASE+CACHED_SIZE_BYTES) have variable
    // latency. Each uses a cs_* slot whose ID tags the request and response.
    // AMOs launch only at ROB head and block younger loads until their write
    // completes, so cached AMOs need no extra exclusivity. BRAM/device responses
    // share the fast_* tracker. The legacy local-memory path responds one
    // cycle after acceptance; the AXI path holds bus-busy through its response.
    // Device requests first wait in the router's pending register, which
    // blocks later handoffs through i_mem_bus_busy.
    parameter longint unsigned CACHED_BASE = riscv_pkg::DdrBase,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes,
    // With the coherent L1D's holder protocol (a record takes its line from
    // the store pushed the cycle before; holder zero changes only when an
    // atomic starts or ends), register each entry's same-sector match.
    parameter bit REGISTERED_SECTOR_MATCH = 1'b0,
    // The producer gates i_cache_store_strb by PMA and store class (tomasulo_wrapper).
    parameter bit STORE_STRB_PMA_CHECKED = 1'b0,
    // An ordinary cached load that misses the L0 reads memory in the cycle
    // it probes the SQ, before the verdict (load queue README, "Launch
    // during the probe"). The verdict then keeps the read, or drops its
    // response and completes the load by forwarding or relaunches it.
    parameter bit PROBE_LAUNCH = 1'b0,
    // 1: accept vector low-BRAM store invalidations on L0 port 2 and the
    // reservation register.
    parameter bit VECTOR = 1'b0
) (
    input logic i_coherent_cut_hold = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_coherent_cut_addr = '0,
    // The cut's address in the hold's first cycle (the L1D's probe capture):
    // the probe channel's address, which i_coherent_cut_addr equals then.
    input logic [riscv_pkg::XLEN-1:0] i_coherent_cut_capture_addr = '0,
    input logic [7:0] i_coherent_block_valid = '0,
    input logic [7:0][7:0] i_coherent_block_word_mask = '1,
    input logic [7:0][riscv_pkg::XLEN-1:0] i_coherent_block_addr = '0,
    // The L1D's write port as it pushes a store into the store buffer, and
    // whether an atomic owns holder zero.
    input logic i_coherent_store_push = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_coherent_store_push_addr = '0,
    input logic i_coherent_atomic_live = 1'b0,
    input logic i_coherent_atomic_protected = 1'b0,
    output logic o_coherent_arm_valid,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_arm_tag,
    output logic [1:0] o_coherent_read_kind,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_read_tag,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coherent_write_tag,
    output logic [2:0] o_reservation_size,
    input logic i_clk,
    input logic i_rst_n,

    // =========================================================================
    // Allocation (from Dispatch, parallel with MEM_RS dispatch)
    // =========================================================================
    input  riscv_pkg::lq_alloc_req_t i_alloc,
    // Slot 2 may allocate alone; each slot has its own mem_needs_lq.
    input  riscv_pkg::lq_alloc_req_t i_alloc_2,
    // RVY: the slot's allocation is a capability load (LY), LR.Y or
    // AMOSWAP.Y. The entry is a doubleword load, LR or AMOSWAP at the
    // granule's address in every other respect.
    input  logic                     i_alloc_cap = 1'b0,
    input  logic                     i_alloc_cap_2 = 1'b0,
    output logic                     o_full,
    // Asserted when fewer than two entries fit; dispatch gates slot 2 separately.
    output logic                     o_full_for_2,
    // Conservative dispatch status counts current requests, even if a partial
    // flush rejects them, but credits frees and partial flushes a cycle later.
    // It never advertises more room than o_full and o_full_for_2.
    output logic                     o_dispatch_full,
    output logic                     o_dispatch_full_for_2,

    // =========================================================================
    // Address Update (from MEM_RS issue path: base + imm, pre-computed)
    // =========================================================================
    input riscv_pkg::lq_addr_update_t i_addr_update,
    // Only a translated IO leaf sets this bit. Physical devices are decoded
    // by address in the router. NC still uses i_addr_update.is_mmio.
    input logic i_addr_update_pbmt_io = 1'b0,
    // RVY, with i_addr_update: the load rules of the capability that
    // authorises a capability load (used only by an LY, LR.Y or AMOSWAP.Y
    // entry), and an AMOSWAP.Y's {tag to store, high dword} of cs2 beside
    // its low dword in amo_rs2 (used only by an AMOSWAP.Y entry).
    input riscv_pkg::yauth_t i_addr_update_yauth = '0,
    input logic [riscv_pkg::XLEN:0] i_addr_update_store_hi_tag = '0,
    // The vector memory table (idle: every entry dead), for range-ordering
    // holds: an entry does not issue while an older live vector memory
    // instruction overlaps it or has an unknown range (vec_hold_rows)
    input riscv_pkg::vmt_view_t i_vmt = '0,

    // MEM_RS look-ahead one cycle before i_addr_update, used to register the
    // address CAM match for timing.
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_rob_tag,
    input logic [(1 << PREISSUE_SEL_WIDTH)*riscv_pkg::ReorderBufferTagWidth-1:0]
        i_pre_issue_rob_tags,
    input logic [PREISSUE_SEL_WIDTH-1:0] i_pre_issue_sel,
    input logic i_pre_issue_needs_lq,
    // PREISSUE_READY_PICK: candidate c's MEM_RS ready vector at
    // [c*PREISSUE_RS_DEPTH +: PREISSUE_RS_DEPTH] and MEM_RS entry e's ROB tag
    // at [e*ReorderBufferTagWidth +: ReorderBufferTagWidth]. Candidate c's
    // tag is the tag of the lowest set bit's entry, or of entry 0 when no bit
    // is set. While i_pre_issue_direct is high every candidate's tag is
    // i_pre_issue_direct_tag instead (the data MMU under translation or
    // the held MEM_RS stage-2 tag without translation). Unused otherwise.
    input logic [(1 << PREISSUE_SEL_WIDTH)*PREISSUE_RS_DEPTH-1:0] i_pre_issue_ready,
    input logic [PREISSUE_RS_DEPTH*riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_entry_tags,
    input logic i_pre_issue_direct,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_direct_tag,

    // =========================================================================
    // Store Queue Disambiguation (combinational handshake)
    // =========================================================================
    output logic o_sq_check_valid,
    // Forwarding capture omits the flush gates for timing. Consumers require
    // sq_check_phase2, which resets on full flush and clears when partial
    // flush kills the staged load (load queue README, "Forwarding results
    // captured on a flush cycle").
    output logic o_sq_check_capture_valid,
    // Profiling qualifier for the registered result of the staged load.
    output logic o_sq_check_result_ready,
    output logic [riscv_pkg::XLEN-1:0] o_sq_check_addr,
    // Identical registered address copies, one per SQ CAM quarter, for fanout.
    // Preserve them through synthesis.
    output logic [riscv_pkg::XLEN-1:0] o_sq_check_addr_b,
    output logic [riscv_pkg::XLEN-1:0] o_sq_check_addr_c,
    output logic [riscv_pkg::XLEN-1:0] o_sq_check_addr_d,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_sq_check_rob_tag,
    output riscv_pkg::mem_size_e o_sq_check_size,
    // RVY: the probing load is a capability load: it reads the whole 16-byte
    // granule at o_sq_check_addr.
    output logic o_sq_check_cap,
    input logic i_sq_all_older_addrs_known,
    input riscv_pkg::sq_forward_result_t i_sq_forward,

    // =========================================================================
    // Memory Interface (to data memory bus)
    // =========================================================================
    output logic                                                     o_mem_read_en,
    output logic                                                     o_mem_addr_valid,
    output logic                 [              riscv_pkg::XLEN-1:0] o_mem_read_addr,
    output riscv_pkg::mem_size_e                                     o_mem_read_size,
    // RVY: the launching load is a capability load.
    output logic                                                     o_mem_read_cap,
    // Cached-tier slot of the launching load (don't-care for the fast tier):
    // up to riscv_pkg::CachedLoadSlots cached loads are in flight at once and
    // their responses come back tagged with it.
    output logic                 [riscv_pkg::CachedLoadSlotBits-1:0] o_mem_read_id,
    // The launching load is an LR or an AMO: the cached tier gives it a line
    // request of its own, never one shared with other loads of the line.
    output logic                                                     o_mem_read_no_merge,
    // The launching load reads a device, the DDR alias, or an NC or IO page
    // of low BRAM, so its uncached transfer carries Device attributes.
    output logic                                                     o_mem_read_is_mmio,
    // Aligned MemDataBits beat identified by the configured physical address
    // bits above bit 2 (hw/rtl/README.md, "Data-tier bus contract");
    // consumers extract by addr[2:0].
    input  logic                 [       riscv_pkg::MemDataBits-1:0] i_mem_read_data,
    // RVY, with i_mem_read_data: the other dword of the read dword's 16-byte
    // granule and the granule's capability tag. Read only for an LY entry,
    // whose address is the granule's.
    input  logic                 [              riscv_pkg::XLEN-1:0] i_mem_read_hi = '0,
    input  logic                                                     i_mem_read_ctag = 1'b0,
    input  logic                                                     i_mem_read_valid,
    input  logic                                                     i_mem_read_error = 1'b0,
    // Response tracker: a tagged cached slot or the single fast-tier request.
    input  logic                                                     i_mem_read_is_cached,
    input  logic                 [riscv_pkg::CachedLoadSlotBits-1:0] i_mem_read_id,
    input  logic                                                     i_mem_bus_busy,
    // The router's pending bit, separate from the composite i_mem_bus_busy.
    // On a full flush it marks a request the router cancels before accepting
    // it, so the LQ owes no response for that request.
    input  logic                                                     i_mem_request_pending,
    // The router is holding a cached response behind the fast tier's beat
    // this cycle: registered into the cached launch hold so the next launch
    // is skipped and the response gets the port (bounded wait).
    input  logic                                                     i_cached_resp_held,

    // =========================================================================
    // CDB Result (to fu_cdb_adapter, FU_MEM slot)
    // =========================================================================
    output riscv_pkg::fu_complete_t o_fu_complete,
    // The staged result is a bus-response access fault (cause 5, or 7 for an
    // AMO). Its value is zero: the entry holds only the physical address, and
    // the wrapper supplies the virtual address for xtval. Meaningful with
    // o_fu_complete.valid.
    output logic o_fu_complete_bus_error,
    // Registered CDB-stage occupancy without o_fu_complete's partial-flush
    // qualification. It observes a final staged result (tag/value/exception
    // in o_fu_complete) that recovery may still discard this cycle.
    output logic o_fu_complete_staged,
    // o_fu_complete.tag after the next edge, for lane tags registered ahead of
    // the early-load merge.
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_fu_complete_tag_next,
    // Its two parts: whether the CDB stage takes a result on the next edge,
    // and that result's tag. Without a take the tag stays o_fu_complete.tag.
    // A consumer can apply the late take last.
    output logic o_fu_complete_tag_fire,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_fu_complete_tag_fired,
    // Unused input retained for Vivado mapping stability. Removing it and its
    // wrapper driver requires synthesis and optimization timing validation.
    input logic i_adapter_result_pending,  // unused (back-pressure comes from i_result_accepted)
    input logic i_result_accepted,  // staged result advanced toward adapter

    // =========================================================================
    // ROB Head Tag (MMIO: must be at head to issue)
    // =========================================================================
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    // Oldest live FENCE with a predecessor and a read or input successor.
    input logic i_read_fence_valid = 1'b0,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_read_fence_tag = '0,

    // =========================================================================
    // Reservation Register (LR/SC support)
    // =========================================================================
    output logic                       o_reservation_valid,
    output logic [riscv_pkg::XLEN-1:0] o_reservation_addr,
    input  logic                       i_sc_clear_reservation,
    input  logic                       i_reservation_snoop_invalidate,

    // =========================================================================
    // SQ empty / committed-empty (for issue gating)
    // =========================================================================
    input logic i_sq_empty,
    // Stores for the per-load shortcut past the SQ probe. A live slot without
    // a single known beat is a wildcard, including block CMOs. The write
    // buffer supplies the beats it holds as two sets, and a veto while it
    // holds a zero block (store_wbuf o_exclude_*). Without a buffer tie all
    // three low. Left open, the veto keeps the shortcut off.
    input logic [riscv_pkg::SqDepth-1:0] i_sq_exclude_live = '0,
    input logic [riscv_pkg::SqDepth-1:0] i_sq_exclude_single = '0,
    input logic [riscv_pkg::SqDepth*6-1:0] i_sq_exclude_key = '0,
    input logic [15:0] i_wbuf_present_a = '0,
    input logic [15:0] i_wbuf_present_b = '0,
    input logic i_wbuf_block = 1'b1,
    // The write buffer holds or absorbs a byte of o_sq_check_addr's dword. A
    // cached read launched in the same cycle must not fill the L0.
    input logic i_wbuf_fill_veto = 1'b0,
`ifdef WBUF_FILL_VETO_PROOF
    // Whether a buffer entry (bit 0) or the write being absorbed (bit 1) has a
    // byte of the dword on the memory port.
    input logic [1:0] i_f_held_beat,
`endif
    input logic i_sq_committed_empty,
    input logic i_trap_misaligned_accesses,

    // =========================================================================
    // AMO Memory Write Interface
    // =========================================================================
    output logic                              o_amo_mem_write_en,
    output logic [       riscv_pkg::XLEN-1:0] o_amo_mem_write_addr,
    // Word-sized AMO result replicated across the beat ({2{result}}); the
    // router derives the word-lane strobes from o_amo_mem_write_addr[2].
    output logic [riscv_pkg::MemDataBits-1:0] o_amo_mem_write_data,
    output logic                              o_amo_mem_write_is_dword,
    // Cached-tier flag captured and gated with o_amo_mem_write_addr for router
    // timing. PMA excludes device AMOs, so it selects cached memory or BRAM.
    output logic                              o_amo_mem_write_is_cached,
    // RVY, with the AMO write: it is an AMOSWAP.Y's, one write of the aligned
    // 16-byte granule: o_amo_mem_write_data's dword is its low dword,
    // o_amo_mem_write_hi its high dword and o_amo_mem_write_ctag the tag to
    // store. Zero without RVY and for every other AMO.
    output logic                              o_amo_mem_write_cap,
    output logic [       riscv_pkg::XLEN-1:0] o_amo_mem_write_hi,
    output logic                              o_amo_mem_write_ctag,
    input  logic                              i_amo_mem_write_done,
    input  logic                              i_amo_mem_write_error = 1'b0,

    // =========================================================================
    // Flush
    // =========================================================================
    input logic                                        i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic                                        i_flush_all,
    // A trap, xRET, or FENCE-class flush. i_flush_all is this or commit-time
    // misprediction recovery, and only this cancels the LR reservation.
    input logic                                        i_full_flush,
    input logic                                        i_early_recovery_flush,

    // =========================================================================
    // L0 Cache Invalidation (from SQ store-write launch)
    // =========================================================================
    input logic i_cache_invalidate_valid,
    input logic [riscv_pkg::XLEN-1:0] i_cache_invalidate_addr,
    // The drain selects its address in place of the SQ address above.
    // Valid, block, strobes, data and index already describe the winner.
    input logic i_cache_drain = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_cache_drain_addr = '0,
    // L0 index bits [2:0] of the selected address (L0_STORE_INDEX_IN).
    input logic [2:0] i_cache_invalidate_index_lo = '0,
    // With i_cache_invalidate_valid: a cached cbo.zero, which writes the whole
    // 64-byte block at the address.
    input logic i_cache_invalidate_block = 1'b0,
    // RVY, with i_cache_invalidate_block: the write is a capability store,
    // which pulses the block but has no twin record as a cbo.zero has.
    input logic i_cache_invalidate_cap = 1'b0,
    input logic [63:0] i_cache_store_data = '0,
    input logic [7:0] i_cache_store_strb = '0,
    input logic i_l0_hit_allowed = 1'b0,
    // First cycle of a rejected Normal SC completion. Invalidate on the next cycle.
    input logic i_sc_fault_valid = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_sc_fault_addr = '0,
    // Vector low-BRAM store invalidation (VECTOR=1): shares L0 port 2 and
    // reservation invalidation with AMOs; both serialize at the ROB head.
    input logic i_vec_inval_valid = 1'b0,
    input logic [riscv_pkg::XLEN-1:0] i_vec_inval_addr = '0,
    // =========================================================================
    // DMA coherence (from the wrapper's lq_coherence_port)
    // =========================================================================
    // Line invalidation for an admitted DMA write, applied on this edge: drop
    // the L0's dword copies of the line, mark in-flight loads of it
    // not-to-fill and in-flight LRs reservation-suppressed, clear a matching
    // reservation.
    input logic i_coh_inval_valid,
    input logic [riscv_pkg::XLEN-1:0] i_coh_inval_addr,
    // Admitted lines: an AMO or LR staged on one of them does not launch
    // until the line is released. i_coh_admit_pulse holds every staged AMO/LR
    // launch while an admission answer is presented and for a cycle after it
    // fires, until the registered line compare catches up.
    input logic [riscv_pkg::DmaCoherenceLocks-1:0] i_coh_block_valid,
    input logic [riscv_pkg::DmaCoherenceLocks-1:0][riscv_pkg::XLEN-1:0] i_coh_block_addr,
    input logic i_coh_admit_pulse,
    // Admission query: an AMO or LR on this line is staged, in flight, or
    // in its write phase, so the line cannot be admitted yet.
    input logic [riscv_pkg::XLEN-1:0] i_coh_query_addr,
    output logic o_coh_query_busy,
    // The CPU may hold the query line: an L0 entry at one of its dword
    // indices, a cached slot on it, or a reservation on it. An in-flight AMO
    // or LR holds a cached slot; the CPU invalidation changes nothing for
    // one that is only staged.
    output logic o_coh_query_held,
    // Memory observation: a cached-region load hit the L0, forwarded from the
    // SQ, or launched this cycle (the validation table's write; AMOs
    // excluded).
    output logic o_coh_observe_valid,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_coh_observe_rob_tag,
    output logic [riscv_pkg::XLEN-1:0] o_coh_observe_addr,

    // =========================================================================
    // Status
    // =========================================================================
    output logic                       o_empty,
    output logic                       o_dispatch_empty,
    output logic [$clog2(DEPTH+1)-1:0] o_count,
    output logic [$clog2(DEPTH+1)-1:0] o_dispatch_count,

    // =========================================================================
    // L0 Cache Profile Pulses (one cycle each, for perf counters)
    // =========================================================================
    output logic o_l0_hit,  // L0 cache fast-path completion
    output logic o_l0_fill,  // L0 cache fill from memory response
    output logic o_mem_outstanding,  // LQ has a memory response in flight

    // Split HEAD_WAIT_LOAD_NO_OUTSTANDING by the entry matching i_rob_head_tag.
    // The wrapper counts these mutually exclusive indicators only when
    // head_wait_mem_load && !o_mem_outstanding.
    output logic o_head_load_addr_pending,  // matches head_tag, addr not yet computed
    output logic o_head_load_sq_disambig,   // ready, blocked on SQ disambig
    output logic o_head_load_bus_blocked,   // ready, blocked on bus / arbitration / pipeline
    output logic o_head_load_cdb_wait,      // data ready in LQ, waiting to enter cdb_stage
    output logic o_head_load_post_lq,       // LQ entry already freed, CDB pipeline to ROB

    // =========================================================================
    // Bus-blocked sub-bucket diagnostics
    // =========================================================================
    // Partition o_head_load_bus_blocked in priority order. With the same external
    // head_wait_mem_load && !o_mem_outstanding gate, their sum equals the parent.
    output logic o_head_load_bb_bus_busy,  // i_mem_bus_busy = 1
    // A staged load is ready to launch and the memory port is busy (the
    // post-commit write buffer yields the port to loads on this hint).
    output logic o_mem_launch_blocked,
    output logic o_head_load_bb_sq_wait,  // staged and waiting for an SQ probe result
    output logic o_head_load_bb_staging,  // catch-all (pre-sq_check capture, drop-pending, etc.)
    // Staging catch-all sub-decomposition (partitions o_head_load_bb_staging):
    output logic o_head_load_bbs_other_in_staging,  // sq_check busy with a DIFFERENT load
    output logic o_head_load_bbs_launch_gated,  // head staged, phase2 armed, not complete
`ifdef FV041
    output logic fv_pre, fv_launch, fv_verdict, fv_keep, fv_hold, fv_new_match,
    output logic [riscv_pkg::CachedLoadSlots-1:0] fv_live,
`endif
    output logic o_head_load_bbs_capture_gap  // staging free; head not captured yet
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  logic staged_payload_seen_q;
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  wire sim_reset_seen_q = reset_seen_q;
`endif
`endif

  // ===========================================================================
  // Local Parameters
  // ===========================================================================
  localparam int unsigned ReorderBufferTagWidth = riscv_pkg::ReorderBufferTagWidth;
  // L0 index bits [2:0] of an address (lq_l0_cache l0_index).
  localparam int unsigned L0IndexWidth = $clog2(L0_CACHE_DEPTH);
  // From an address's bits [5:3] and its three lowest L0 tag bits.
  function automatic logic [2:0] l0_index_lo(input logic [2:0] dword, input logic [2:0] tag_lo);
    l0_index_lo = dword ^ tag_lo;
  endfunction
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned ValW = riscv_pkg::ValW;
  localparam int unsigned IdxWidth = $clog2(DEPTH);
  localparam int unsigned PtrWidth = IdxWidth + 1;
  localparam int unsigned CountWidth = $clog2(DEPTH + 1);
  // Keep this literal for Yosys, which does not parse $bits(package::enum)
  // reliably. mem_size_e is logic [1:0].
  localparam int unsigned MemSizeWidth = 2;

  // The eighteen W/D opcodes reduce to nine semantic AMO operations stored
  // per entry. INVALID returns the old value for malformed input.
  typedef enum logic [3:0] {
    AMO_KIND_SWAP    = 4'd0,
    AMO_KIND_ADD     = 4'd1,
    AMO_KIND_XOR     = 4'd2,
    AMO_KIND_AND     = 4'd3,
    AMO_KIND_OR      = 4'd4,
    AMO_KIND_MIN     = 4'd5,
    AMO_KIND_MAX     = 4'd6,
    AMO_KIND_MINU    = 4'd7,
    AMO_KIND_MAXU    = 4'd8,
    AMO_KIND_INVALID = 4'd15
  } amo_kind_e;

  // ===========================================================================
  // Helper Functions
  // ===========================================================================

  // Order tags relative to head: tags below head follow tags at or above it.
  // Within each range, numeric order holds. Comparisons implement the order
  // of unsigned extended subtraction.
  function automatic logic is_younger(input logic [ReorderBufferTagWidth-1:0] entry_tag,
                                      input logic [ReorderBufferTagWidth-1:0] flush_tag,
                                      input logic [ReorderBufferTagWidth-1:0] head);
    is_younger = (entry_tag > flush_tag) ^ ((entry_tag < head) ^ (flush_tag < head));
  endfunction

  // Compare live ROB tags relative to the allocation bundle's saved head.
  function automatic logic is_older_than(input logic [ReorderBufferTagWidth-1:0] source_tag,
                                         input logic [ReorderBufferTagWidth-1:0] dest_tag,
                                         input logic [ReorderBufferTagWidth-1:0] head);
    logic [ReorderBufferTagWidth:0] source_age;
    logic [ReorderBufferTagWidth:0] dest_age;
    begin
      source_age = {1'b0, source_tag} - {1'b0, head};
      dest_age = {1'b0, dest_tag} - {1'b0, head};
      is_older_than = source_age < dest_age;
    end
  endfunction

  function automatic logic is_load_misaligned(input riscv_pkg::mem_size_e size,
                                              input logic [XLEN-1:0] addr);
    unique case (size)
      riscv_pkg::MEM_SIZE_HALF:   is_load_misaligned = addr[0];
      riscv_pkg::MEM_SIZE_WORD:   is_load_misaligned = |addr[1:0];
      riscv_pkg::MEM_SIZE_DOUBLE: is_load_misaligned = |addr[2:0];
      default:                    is_load_misaligned = 1'b0;
    endcase
  endfunction

  // Exception cause for a staged-entry fault completion (the misalign
  // bypass). Priority: a translation fault parked on the entry, then a
  // recomputed PMA access fault (access outranks misalignment), then bare
  // misalignment. An AMO's cause is always the store/AMO-family one,
  // misalignment included (cause 6, matching Spike and the privileged spec);
  // LR stays load-family.
  function automatic riscv_pkg::exc_cause_t lq_bypass_cause(
      input riscv_pkg::data_fault_kind_e parked, input logic pma_fault, input logic is_amo);
    unique case (parked)
      riscv_pkg::DFAULT_MISALIGN:
      lq_bypass_cause = riscv_pkg::exc_cause_t'(
          is_amo ? riscv_pkg::ExcStoreAddrMisalign[riscv_pkg::ExcCauseWidth-1:0] :
              riscv_pkg::ExcLoadAddrMisalign[riscv_pkg::ExcCauseWidth-1:0]);
      riscv_pkg::DFAULT_PAGE:
      lq_bypass_cause = riscv_pkg::exc_cause_t'(
          is_amo ? riscv_pkg::ExcStorePageFault[riscv_pkg::ExcCauseWidth-1:0] :
              riscv_pkg::ExcLoadPageFault[riscv_pkg::ExcCauseWidth-1:0]);
      riscv_pkg::DFAULT_ACCESS:
      lq_bypass_cause = riscv_pkg::exc_cause_t'(
          is_amo ? riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0] :
              riscv_pkg::ExcLoadAccessFault[riscv_pkg::ExcCauseWidth-1:0]);
      default:
      lq_bypass_cause = pma_fault ?
          riscv_pkg::exc_cause_t'(
          is_amo ? riscv_pkg::ExcStoreAccessFault[riscv_pkg::ExcCauseWidth-1:0] :
              riscv_pkg::ExcLoadAccessFault[riscv_pkg::ExcCauseWidth-1:0]) :
          riscv_pkg::exc_cause_t'(
          is_amo ? riscv_pkg::ExcStoreAddrMisalign[riscv_pkg::ExcCauseWidth-1:0] :
              riscv_pkg::ExcLoadAddrMisalign[riscv_pkg::ExcCauseWidth-1:0]);
    endcase
  endfunction

  function automatic logic is_cached_addr(input logic [XLEN-1:0] addr);
    logic [XLEN-1:0] cached_base;
    logic [XLEN-1:0] cached_limit;
    begin
      // XLEN'() casts, not [XLEN-1:0] part-selects: the parameters are
      // 32-bit ints, so a 64-bit part-select would be out of range.
      cached_base = XLEN'(CACHED_BASE);
      cached_limit = XLEN'(CACHED_BASE) + XLEN'(CACHED_SIZE_BYTES);
      is_cached_addr = (addr >= cached_base) && (addr < cached_limit);
    end
  endfunction

  function automatic amo_kind_e encode_amo_kind(input riscv_pkg::instr_op_e op);
    case (op)
      riscv_pkg::AMOSWAP: encode_amo_kind = AMO_KIND_SWAP;
      riscv_pkg::AMOADD:  encode_amo_kind = AMO_KIND_ADD;
      riscv_pkg::AMOXOR:  encode_amo_kind = AMO_KIND_XOR;
      riscv_pkg::AMOAND:  encode_amo_kind = AMO_KIND_AND;
      riscv_pkg::AMOOR:   encode_amo_kind = AMO_KIND_OR;
      riscv_pkg::AMOMIN:  encode_amo_kind = AMO_KIND_MIN;
      riscv_pkg::AMOMAX:  encode_amo_kind = AMO_KIND_MAX;
      riscv_pkg::AMOMINU: encode_amo_kind = AMO_KIND_MINU;
      riscv_pkg::AMOMAXU: encode_amo_kind = AMO_KIND_MAXU;
      default:            encode_amo_kind = AMO_KIND_INVALID;
    endcase
  endfunction

  // ===========================================================================
  // Storage: sparse queue with FF-based control plus LUTRAM payloads
  // ===========================================================================

  // Ring search cursor: tail_ptr starts the free-entry search. Only its low
  // IdxWidth bits are used; full and empty come from lq_valid.
  logic [PtrWidth-1:0] tail_ptr;
  // Per-entry 1-bit flags (packed vectors for bulk operations)
  logic [DEPTH-1:0] lq_valid;
  // The memory issue launch as the LQ's own logic reads it; o_mem_read_en
  // drives the same value to the router. fast_capture is a launch into the
  // fast snapshot.
  logic mem_read_en, fast_capture;
  logic [DEPTH-1:0] lq_is_fp;
  // RVY capability loads (driven in gen_rvy_cap; zero without RVY): the
  // staged or responding entry is an LY. The two sources supply register
  // values with the load permissions already applied.
  logic staged_is_cap, issued_is_cap;
  // RVY: the entry is an LY, LR.Y or AMOSWAP.Y, from its allocation.
  logic [DEPTH-1:0] lq_is_cap;
  // RVY: staged_is_cap from a register beside the staging registers.
  logic sq_check_is_cap_q;
  logic [ValW-1:0] resp_cap_value, fwd_cap_value;
  // RVY capability atomics (gen_rvy_cap; zero without RVY): the AMO in the
  // write machine is an AMOSWAP.Y, its register result, and the write
  // pulse that also invalidates the L0 copy of the granule's high dword.
  logic amo_is_cap_q;
  logic [ValW-1:0] amo_cap_old_value;
  logic amo_cap_cache_inv;
  logic [DEPTH-1:0] lq_addr_valid;
  logic [DEPTH-1:0] lq_sign_ext;
  logic [DEPTH-1:0] lq_is_mmio;
  logic [DEPTH-1:0] lq_pbmt_io;
  logic [DEPTH-1:0] lq_issued;
  logic [DEPTH-1:0] lq_data_valid;
  // Transport faults complete through the ordinary staged CDB path. A bad
  // beat must not fill L0, establish a reservation, or start an AMO write.
  logic [DEPTH-1:0] lq_response_error;
  logic mem_response_error;
  assign mem_response_error = MEM_RESPONSE_ERRORS && i_mem_read_error;
  logic [DEPTH-1:0] lq_forwarded;
  logic [DEPTH-1:0] lq_is_lr;
  logic [DEPTH-1:0] lq_is_amo;

  // Per-entry multi-bit fields
  // Translation-stage fault kind: parked by the addr update
  // for an op the data MMU refused; the entry's address is then the VA
  // (xtval) and the staged check completes it through the misalign bypass
  // with the kind-derived cause. DFAULT_NONE for every untranslated entry.
  riscv_pkg::data_fault_kind_e lq_fault_kind[DEPTH];
  logic [ReorderBufferTagWidth-1:0] lq_rob_tag[DEPTH];
  // Distinct allocation indices allow two writes to the per-entry FF array.
  (* ram_style = "registers" *)
  amo_kind_e lq_amo_kind[DEPTH];
  (* ram_style = "registers" *)
  logic [MemSizeWidth-1:0] lq_size[DEPTH];
  logic [MemSizeWidth-1:0] lq_size_issue_cdb_rd;
  logic [XLEN-1:0] lq_address_issue_mem_rd;
  logic [XLEN-1:0] lq_amo_rs2_rd;
  logic [IdxWidth-1:0] amo_entry_idx;
  logic full;
  logic full_for_2;

  // alloc_target and alloc_target_2 are the first two free slots from tail.
  // A lone slot-2 request uses alloc_target.
  logic [PtrWidth-1:0] alloc_target_2;
  logic slot1_alloc_en;
  logic slot2_alloc_en;
  logic dispatch_slot1_reserve;
  logic dispatch_slot2_reserve;
  logic [IdxWidth-1:0] slot2_alloc_idx;
  logic [DEPTH-1:0] first_target_oh;
  logic [DEPTH-1:0] second_target_oh;
  // Precompute room-qualified allocation targets, then gate with dispatch
  // valids for timing.
  (* keep = "true", max_fanout = 16 *)
  logic [DEPTH-1:0] first_room_oh;
  (* keep = "true", max_fanout = 16 *)
  logic [DEPTH-1:0] second_room_oh;
  // Preserve per-entry steering for timing.
  (* keep = "true", max_fanout = 16 *)
  logic [DEPTH-1:0] slot1_alloc_oh;
  (* keep = "true", max_fanout = 16 *)
  logic [DEPTH-1:0] slot2_alloc_oh;
  // Either slot allocates entry i: the control/payload write enable.
  (* keep = "true", max_fanout = 16 *)
  logic [DEPTH-1:0] alloc_oh;

  // Delay AMO-kind writes one edge for timing. A new entry must receive an
  // address and pass SQ staging before launching, so the payload arrives
  // before use. Registered accepted-request bits qualify these writes.
  logic [1:0] amo_kind_alloc_present_q;
  logic [1:0][IdxWidth-1:0] amo_kind_alloc_idx_q;
  amo_kind_e amo_kind_alloc_data_q[2];

  // Row i records unfinished AMOs older than entry i (see dependency masks
  // below). A killed row can remain high for its first invalid cycle, but
  // clears before reuse. Register each row's reduction for issue selection.
  logic [DEPTH-1:0] older_amo_dep_q[DEPTH];
  logic [DEPTH-1:0] older_amo_dep_d[DEPTH];
  logic [DEPTH-1:0] older_amo_block_q;
  // Register AMO, vector and read fence holds together before issue.
  logic [DEPTH-1:0] issue_block_q;
  logic [DEPTH-1:0] vec_hold_d;
  logic [DEPTH-1:0] fence_hold_d;
  logic [DEPTH-1:0] older_amo_block_d;
  logic [DEPTH-1:0] pending_amo_phys;
  logic [DEPTH-1:0] dep_done_oh;
  logic [DEPTH-1:0] dep_live_src;
  logic [DEPTH-1:0] dep_replaced_oh;
  logic [DEPTH-1:0] dep_new_amo_src;
  logic [DEPTH-1:0] dep_identity_valid_q;
  logic [ReorderBufferTagWidth-1:0] dep_head_q;

  // Reservation state (LR/SC)
  logic reservation_valid;
  logic reservation_held_q, reservation_set_q, reservation_clear_q;
  logic [XLEN-1:0] reservation_addr;
  logic [2:0] reservation_size;
  assign reservation_valid = (reservation_held_q || reservation_set_q) && !reservation_clear_q;
  assign o_reservation_valid = reservation_valid;
  assign o_reservation_addr  = reservation_addr;
  assign o_reservation_size  = reservation_size;

  // AMO FSM
  typedef enum logic [1:0] {
    AMO_IDLE,
    AMO_WRITE_ACTIVE,
    AMO_COMPUTE
  } amo_state_e;
  amo_state_e                              amo_state;
  amo_kind_e                               amo_kind_q;
  logic                                    amo_compute_owner_killed;
  logic                                    amo_compute_commit;
  logic                                    amo_response_capture;
  logic                                    amo_response_is_minmax;
  logic       [    XLEN-1:0]               amo_old_value;
  logic       [    XLEN-1:0]               amo_write_addr_q;
  // Tier flag of amo_write_addr_q, captured beside it (see the port note).
  logic                                    amo_write_is_cached_q;
  logic       [    XLEN-1:0]               amo_write_data_q;
  logic       [    XLEN-1:0]               amo_minmax_rs2_q;
  logic                                    amo_is_d_q;
  logic                                    amo_is_minmax_q;
  // Capture independent .D and .W unsigned relations for timing.
  // Encoding is {equal, old_less_than_rs2}: GT=00, LT=01, EQ=10.
  (* keep = "true", equivalent_register_removal = "no" *)
  logic       [         1:0]               amo_minmax_relation_d_q;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic       [         1:0]               amo_minmax_relation_w_q;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic                                    amo_minmax_is_unsigned_q;
  (* keep = "true", equivalent_register_removal = "no" *)
  logic                                    amo_minmax_is_max_q;
  logic       [         1:0]               amo_minmax_selected_relation;
  logic                                    amo_minmax_old_sign;
  logic                                    amo_minmax_rs2_sign;
  logic                                    amo_minmax_select_old_active;
  logic       [    XLEN-1:0]               amo_write_value;

  // ===========================================================================
  // lq_data LUTRAM: ValW-wide single-beat payloads
  // ===========================================================================
  // lq_data payload is only read at issue_cdb_idx (CDB broadcast).
  // Writes come from two independent sources that can overlap:
  //   Port 0 (mem resp): memory response (dedicated)
  //   Port 1 (local):    cache hit / SQ forward / AMO write completion
  // Capability loads store the register value. Scalar DOUBLE loads store
  // the full aligned beat. Other loads store the extracted integer (or,
  // for FLW, the addressed raw word) zero-extended into ValW. NaN-boxing
  // happens at CDB broadcast.

  // Forward declaration (used as LUTRAM read address)
  logic       [IdxWidth-1:0]               issue_cdb_idx;

  logic       [    ValW-1:0]               lq_data_rd;  // LUTRAM async read at issue_cdb_idx

  // Write port signals
  logic       [         1:0]               lq_data_we;
  logic       [         1:0][IdxWidth-1:0] lq_data_wr_addr;
  logic       [         1:0][    ValW-1:0] lq_data_wd;

  mwp_dist_ram #(
      .ADDR_WIDTH(IdxWidth),
      .DATA_WIDTH(ValW),
      .NUM_WRITE_PORTS(2)
  ) u_lq_data (
      .i_clk,
      .i_write_enable (lq_data_we),
      .i_write_address(lq_data_wr_addr),
      .i_write_data   (lq_data_wd),
      .i_read_address (issue_cdb_idx),
      .o_read_data    (lq_data_rd)
  );

  // ===========================================================================
  // Internal Signals
  // ===========================================================================

  logic empty;
  logic [CountWidth-1:0] count;
  // Limit fanout to dispatch and front-end stall logic.
  (* max_fanout = 32 *) logic dispatch_full_q;
  (* max_fanout = 32 *) logic dispatch_full_for_2_q;
  logic [CountWidth-1:0] dispatch_count_next;

  // Issue selection
  logic issue_cdb_found;  // Phase A: entry with data_valid
  // issue_cdb_idx declared above (before LUTRAM instances)
  logic issue_mem_found;  // Phase B: entry ready for memory
  logic [IdxWidth-1:0] issue_mem_idx;
  logic [IdxWidth-1:0] issue_mem_stored_idx;
  logic issue_mem_from_update;
  logic [XLEN-1:0] issue_mem_addr;
  logic issue_cdb_fire;
  logic cdb_stage_slot_available;
  logic cdb_stage_result_flushed;
  riscv_pkg::fu_complete_t issue_cdb_result;
  logic cdb_stage_valid;
  // Keep zero causes on D rather than inferring synchronous reset, for timing.
  (* extract_reset = "no" *) riscv_pkg::fu_complete_t cdb_stage_data;
  // The staged result is a bus-response fault (o_fu_complete_bus_error).
  logic cdb_stage_bus_error_q;
  // Hold a candidate stable while the SQ resolves it. Stage the next load
  // while a read is outstanding so it can launch when memory becomes available.
  logic sq_check_pending;
  // Identical copies of sq_check_pending for the address-copy enables,
  // with the same reset and next state. Preserve separate flops for fanout.
  (* dont_touch = "true" *) logic [2:0] sq_check_pending_copy;
  logic [IdxWidth-1:0] sq_check_idx;
  logic [ReorderBufferTagWidth-1:0] sq_check_rob_tag_q;
  // The primary address feeds local LQ logic and one SQ CAM quarter.
  // Allow replication for fanout; all address copies load on the same edge.
  (* max_fanout = 16 *) logic [XLEN-1:0] sq_check_addr_q;
  // Address copies that load with the primary, for SQ fanout. They hold the
  // configured physical address bits above bit 2; the outputs zero bits
  // above PhysAddrBits, and the SQ reads the byte offset from the primary.
  localparam int unsigned SqCheckCopyMsb = riscv_pkg::PhysAddrBits - 1;
  (* dont_touch = "true", keep = "true", max_fanout = 8 *)
  logic [SqCheckCopyMsb:3] sq_check_addr_q_b;
  (* dont_touch = "true", keep = "true", max_fanout = 8 *)
  logic [SqCheckCopyMsb:3] sq_check_addr_q_c;
  (* dont_touch = "true", keep = "true", max_fanout = 8 *)
  logic [SqCheckCopyMsb:3] sq_check_addr_q_d;
  riscv_pkg::mem_size_e sq_check_size_q;
  logic sq_check_is_fp_q;
  logic sq_check_sign_ext_q;
  logic sq_check_is_mmio_q;
  logic sq_check_pbmt_io_q;
  logic sq_check_is_lr_q;
  logic sq_check_is_amo_q;
  // Base-type copy of the staged data_fault_kind_e (bit-addressable for the
  // FDRE branch); compared against the enum encodings via cast.
  logic [1:0] sq_check_fault_kind_q;
  // No older store can overlap this load (empty at capture or excluded).
  logic sq_check_no_older_store_q;
  logic [DEPTH-1:0] sq_check_in_flight_mask;
  logic [DEPTH-1:0] sq_check_in_flight_mask_next;
  logic sq_check_capture;
  logic sq_check_replace;
  logic sq_check_entry_valid;
  logic sq_check_entry_issueable;
  logic sq_check_phase2;
  logic [XLEN-1:0] sq_check_addr_next;
  riscv_pkg::mem_size_e sq_check_size_next;
  logic sq_check_is_lr_next;
  logic sq_check_is_amo_next;
  logic sq_check_is_mmio_next;
  logic [1:0] sq_check_fault_kind_next;
  // PROBE_LAUNCH: the staged load may launch during its probe (see below).
  logic probe_launch_ok;
  logic cache_lookup_hit, resp_bypass_ok, sq_check_cacheable;
  logic cache_lookup_valid, cache_lookup_match;

  // The fast_* tracker owns the single uncached response. The legacy local
  // path returns one cycle after router acceptance and permits consecutive
  // BRAM loads. With AXI, bus-busy holds later handoffs through completion.
  // Cached requests hold cs_* slots until response. issued_idx selects the
  // answering cached slot or fast tracker. A simultaneous legacy launch
  // overrides response clearing of mem_outstanding.
  logic mem_outstanding;  // fast tier: a BRAM/MMIO response is owed
  logic [IdxWidth-1:0] issued_idx;  // Entry for this cycle's response
  // Capture fast-tier attributes at launch and hold them until response.
  // Each cached slot holds its own snapshot. The issued_* mux selects the
  // answering slot's snapshot for cached responses, otherwise the fast one.
  logic [IdxWidth-1:0] fast_idx;
  logic [XLEN-1:0] fast_addr;
  logic [MemSizeWidth-1:0] fast_size;
  logic fast_is_fp;
  logic fast_is_lr;
  logic fast_is_amo;
  logic fast_is_mmio;
  logic fast_sign_ext;
  logic [ReorderBufferTagWidth-1:0] fast_rob_tag;
  amo_kind_e fast_amo_kind;
  logic [XLEN-1:0] fast_amo_rs2;
  logic [XLEN-1:0] launch_mem_issue_addr;
  // Remember a committed store that overtook a delayed read. That old reply
  // can complete its load, but cannot replace the newer L0 bytes.
  logic fast_line_invalidated;
  // A block invalidation (cached cbo.zero, cbo.flush, cbo.inval) covers the
  // whole 64-byte block, as for the cached slots below.
  wire [XLEN-1:0] cache_invalidate_addr =
      i_cache_drain ? i_cache_drain_addr : i_cache_invalidate_addr;

  // The drain select also drives the router write port. Keep it out of
  // both wide comparisons feeding the L0 fill enables. A block operation
  // ignores the low dword bits for either source.
  function automatic logic store_overlap(input logic [XLEN-1:3] store_addr,
                                         input logic [XLEN-1:3] load_addr);
    store_overlap = store_addr[XLEN-1:6] == load_addr[XLEN-1:6] &&
        (i_cache_invalidate_block || store_addr[5:3] == load_addr[5:3]);
  endfunction
  (* keep = "true" *) logic fast_sq_match, fast_drain_match;
  assign fast_sq_match = store_overlap(i_cache_invalidate_addr[XLEN-1:3], fast_addr[XLEN-1:3]);
  assign fast_drain_match = store_overlap(i_cache_drain_addr[XLEN-1:3], fast_addr[XLEN-1:3]);
  wire fast_line_invalidate_now = i_cache_invalidate_valid &&
      (i_cache_drain ? fast_drain_match : fast_sq_match);
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) fast_line_invalidated <= 1'b0;
    else if (fast_capture)
      fast_line_invalidated <= i_cache_invalidate_valid &&
          (cache_invalidate_addr[XLEN-1:6] == launch_mem_issue_addr[XLEN-1:6]) &&
          (i_cache_invalidate_block ||
           cache_invalidate_addr[5:3] == launch_mem_issue_addr[5:3]);
    else if (mem_outstanding && fast_line_invalidate_now) fast_line_invalidated <= 1'b1;
  end

  localparam int unsigned CachedSlots = riscv_pkg::CachedLoadSlots;
  localparam int unsigned CachedSlotBits = riscv_pkg::CachedLoadSlotBits;
  logic [CachedSlots-1:0] cs_valid;  // Slot tracks an outstanding cached load
  logic [CachedSlots-1:0] cs_drop;  // its response is to be drained (flushed)
  // PROBE_LAUNCH: the slot's read launched during its load's probe, and the
  // verdict arrives this cycle. Its response is drained if it arrives now.
  logic [CachedSlots-1:0] cs_spec, cs_spec_r;
  logic probe_launched_r, probe_launched_q;
  // PROBE_LAUNCH (load queue README, "Launch during the probe"). The launch
  // during the probe, without and with the bus and L0-hit terms, and whether
  // the staged load keeps the stage on that edge. probe_launched_q marks the
  // verdict cycle that follows; the verdict keeps the read (probe_keep) or
  // drops it, and then the load is no longer issued (probe_unissue).
  (* keep = "true" *) logic probe_launch_permitted;
  (* keep = "true" *) logic probe_launch_fire;
  (* keep = "true" *) logic launch_mem_issue_fast;
  logic probe_launch_kept;
  logic probe_settle, probe_keep, probe_resp_now;
  (* keep = "true" *) logic probe_unissue;
  // Without PROBE_LAUNCH, cs_spec and probe_launched_q are constant zero.
  assign cs_spec = PROBE_LAUNCH ? cs_spec_r : '0;
  logic [CachedSlots-1:0] cs_inval;  // Store or DMA invalidated the in-flight line
  // Leave per-slot storage to inference. Vivado maps response-only reads
  // (size, amo_kind, amo_rs2) to LUTRAM, reducing launch fanout.
  logic [IdxWidth-1:0] cs_idx[CachedSlots];
  logic [XLEN-1:0] cs_addr[CachedSlots];
  logic [MemSizeWidth-1:0] cs_size[CachedSlots];
  logic [CachedSlots-1:0] cs_is_fp;
  logic [CachedSlots-1:0] cs_is_lr;
  logic [CachedSlots-1:0] cs_is_amo;
  logic [CachedSlots-1:0] cs_sign_ext;
  logic [ReorderBufferTagWidth-1:0] cs_rob_tag[CachedSlots];
  amo_kind_e cs_amo_kind[CachedSlots];
  logic [XLEN-1:0] cs_amo_rs2[CachedSlots];
  logic cached_launch_hold_q;  // registered: every slot busy, or a cached response held
  logic cs_any_q;  // some cached load in flight (registered; diagnostics only)

  // Snapshot selected for this cycle's response.
  logic resp_from_slot;
  logic [CachedSlotBits-1:0] resp_slot;
  logic resp_outstanding;  // A tracker still awaits this response
  logic resp_drop;  // ... but it was flushed: drain it
  logic [XLEN-1:0] issued_addr;
  // L0 index bits [2:0] beside each address register that reaches the L0.
  // Each low index bit drives the valid tree and every bank's tag and data RAMs.
  (* max_fanout = 32 *) logic [2:0] sq_check_l0_lo_q;
  logic [2:0] fast_l0_lo, issued_l0_lo, amo_l0_lo_q;
  logic [2:0] cs_l0_lo[CachedSlots];
  logic [MemSizeWidth-1:0] issued_size;
  logic issued_is_fp;
  logic issued_is_lr;
  logic issued_is_amo;
  logic issued_is_mmio;
  logic issued_is_cached;
  logic issued_sign_ext;
  logic [ReorderBufferTagWidth-1:0] issued_rob_tag;
  amo_kind_e issued_amo_kind;
  logic [XLEN-1:0] issued_amo_rs2;
  logic drop_mem_response_pending;  // fast tier: drop the next owed response after flush
  logic issued_cached_line_invalidated;
  logic issued_cached_line_invalidate_now;
  logic [CachedSlots-1:0] cs_inval_now;

  // Load unit wires
  logic [XLEN-1:0] lu_data_out;

  // Response acceptance/drain control
  logic flush_all_entries;
  logic issued_entry_flushed;
  logic full_flush_response_drain;
  logic accept_mem_response;
  logic drop_mem_response_now;

  // Entry freeing
  logic free_entry_en;
  logic [IdxWidth-1:0] free_entry_idx;

  // Free-entry search target for the sparse valid-bit queue.
  logic [PtrWidth-1:0] alloc_target;
  logic lq_addr_update_we;
  logic [IdxWidth-1:0] lq_addr_update_idx;

  // Keep lq_size in FFs for SQ-check timing.
  assign lq_size_issue_cdb_rd = lq_size[issue_cdb_idx];

  // lq_address and lq_amo_rs2 are only written once the address CAM resolves.
  // Valid bits stay in FFs; stale RAM contents are don't-care until addr_valid.
  logic [4:0] coherent_stored_class, coherent_update_class;
`ifdef FORMAL
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
  logic [DEPTH*(riscv_pkg::PhysAddrBits-5)-1:0] f_addr_store_sector_flat;
  logic [DEPTH-1:0] f_addr_store_high_zero;
`endif
`endif
  if (1'b1) begin : gen_coherent_address_store
    coherent_lq_address_store #(
        .ADDR_WIDTH(IdxWidth),
        .CACHED_BASE(CACHED_BASE),
        .CACHED_SIZE_BYTES(CACHED_SIZE_BYTES)
    ) address_store (
        .i_clk,
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_sim_rst(!i_rst_n),
`endif
`endif
        .i_write_enable(lq_addr_update_we),
        .i_write_address(lq_addr_update_idx),
        .i_write_data(i_addr_update.address),
        .i_read_address(issue_mem_stored_idx),
        .o_read_data(lq_address_issue_mem_rd),
        .o_read_class(coherent_stored_class),
        .o_write_class(coherent_update_class)
`ifdef FORMAL
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
        ,
        .o_f_payload_sector_flat(f_addr_store_sector_flat),
        .o_f_payload_high_zero(f_addr_store_high_zero)
`endif
`endif
    );
  end


  sdp_dist_ram #(
      .ADDR_WIDTH(IdxWidth),
      .DATA_WIDTH(XLEN)
  ) u_lq_amo_rs2 (
      .i_clk,
      .i_write_enable (lq_addr_update_we),
      .i_write_address(lq_addr_update_idx),
      .i_write_data   (i_addr_update.amo_rs2),
      // Capture the operand at launch, after the required SQ-check phase has
      // given the address-update write a full edge to become resident.
      .i_read_address (sq_check_idx),
      .o_read_data    (lq_amo_rs2_rd)
  );

  // ===========================================================================
  // AMO ALU (consumed at the memory-response register boundary)
  // ===========================================================================
  // MIN/MAX captures raw comparison relations, then selects between held
  // operands in the write phase. It writes the cycle after the response.
  // Other operations use these functions during AMO_COMPUTE.
  function automatic logic [XLEN-1:0] amo_non_minmax_compute(
      input amo_kind_e kind, input logic [XLEN-1:0] old_val, input logic [XLEN-1:0] rs2);
    case (kind)
      AMO_KIND_SWAP: amo_non_minmax_compute = rs2;
      AMO_KIND_ADD:  amo_non_minmax_compute = old_val + rs2;
      AMO_KIND_XOR:  amo_non_minmax_compute = old_val ^ rs2;
      AMO_KIND_AND:  amo_non_minmax_compute = old_val & rs2;
      AMO_KIND_OR:   amo_non_minmax_compute = old_val | rs2;
      default:       amo_non_minmax_compute = old_val;
    endcase
  endfunction

  // Word-width AMO ALU for the non-MIN/MAX .W forms. At XLEN=64 the
  // arithmetic remains a 32-bit operation regardless of register width.
  function automatic logic [31:0] amo_non_minmax_compute32(
      input amo_kind_e kind, input logic [31:0] old_val, input logic [31:0] rs2);
    case (kind)
      AMO_KIND_SWAP: amo_non_minmax_compute32 = rs2;
      AMO_KIND_ADD:  amo_non_minmax_compute32 = old_val + rs2;
      AMO_KIND_XOR:  amo_non_minmax_compute32 = old_val ^ rs2;
      AMO_KIND_AND:  amo_non_minmax_compute32 = old_val & rs2;
      AMO_KIND_OR:   amo_non_minmax_compute32 = old_val | rs2;
      default:       amo_non_minmax_compute32 = old_val;
    endcase
  endfunction

  function automatic logic is_amo_minmax_kind(input amo_kind_e kind);
    case (kind)
      AMO_KIND_MIN, AMO_KIND_MAX, AMO_KIND_MINU, AMO_KIND_MAXU: is_amo_minmax_kind = 1'b1;
      default:                                                  is_amo_minmax_kind = 1'b0;
    endcase
  endfunction

`ifdef FORMAL
  // Strict-comparison reference functions for the registered relation proof.
  // These do not participate in the synthesized response datapath.
  function automatic logic amo_minmax_select_old(
      input amo_kind_e kind, input logic [XLEN-1:0] old_val, input logic [XLEN-1:0] rs2);
    case (kind)
      AMO_KIND_MIN:  amo_minmax_select_old = ($signed(old_val) < $signed(rs2));
      AMO_KIND_MAX:  amo_minmax_select_old = ($signed(old_val) > $signed(rs2));
      AMO_KIND_MINU: amo_minmax_select_old = (old_val < rs2);
      AMO_KIND_MAXU: amo_minmax_select_old = (old_val > rs2);
      default:       amo_minmax_select_old = 1'b0;
    endcase
  endfunction

  // The .W reference compares exactly the low word, including signedness.
  // rs2[63:32] is architecturally irrelevant, and the returned word's sign
  // extension is an rd semantic rather than a widening of the memory operation.
  function automatic logic amo_minmax_select_old32(
      input amo_kind_e kind, input logic [31:0] old_val, input logic [31:0] rs2);
    case (kind)
      AMO_KIND_MIN:  amo_minmax_select_old32 = ($signed(old_val) < $signed(rs2));
      AMO_KIND_MAX:  amo_minmax_select_old32 = ($signed(old_val) > $signed(rs2));
      AMO_KIND_MINU: amo_minmax_select_old32 = (old_val < rs2);
      AMO_KIND_MAXU: amo_minmax_select_old32 = (old_val > rs2);
      default:       amo_minmax_select_old32 = 1'b0;
    endcase
  endfunction
`endif

  // AMO cache invalidation: invalidate L0 cache when AMO write completes
  logic amo_cache_inv;
  assign amo_cache_inv = (amo_state == AMO_WRITE_ACTIVE) && i_amo_mem_write_done;
  // Dword granule: the response beat fills a full L0 dword line, so a store
  // landing in either word of an in-flight dword must suppress that fill.
  // One comparator per cached slot; the fast tier never fills from a line a
  // store could touch (its response lands the cycle after launch).
  always_comb begin
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      cs_inval_now[sl] = cs_valid[sl] && i_cache_invalidate_valid &&
          (cache_invalidate_addr[XLEN-1:6] == cs_addr[sl][XLEN-1:6]) &&
          (i_cache_invalidate_block ||
           cache_invalidate_addr[5:3] == cs_addr[sl][5:3]);
    end
  end

  // Compare DMA invalidations with cached slots and the reservation by 32-byte
  // line. Register holds for staged AMO/LR requests; their second-cycle launch
  // rule gives the comparison time to complete.
  localparam int unsigned CohLineLsb = riscv_pkg::DmaCoherenceLineLsb;
  logic [CachedSlots-1:0] cs_coh_inval_now;
  logic [CachedSlots-1:0] cs_lr_suppress;  // in-flight LR: set no reservation
  logic coh_launch_hold_q;
  logic coh_hold_valid_q;  // Hold matches the staged entry
  logic coh_staged_amo_lr;
  logic coh_block_hit;
  logic coh_reservation_inval;
  logic issued_lr_suppressed;
  assign coh_staged_amo_lr = sq_check_pending && (sq_check_is_amo_q || sq_check_is_lr_q);
  // The cut's line compare per cached slot. The hold's first cycle is the
  // L1D's probe capture, and its line is the probe channel's address
  // (i_coherent_cut_capture_addr). The hold then stays high on the same line
  // until the cut is done, and no cached slot launches or takes an address
  // under it (launch_permitted), so later cycles use the first cycle's
  // compare, registered. A cut's hold always falls before the next one rises.
  // cut_eq_q loads on every cycle outside a hold and is read only under one.
  logic cut_hold_q;
  logic [CachedSlots-1:0] cut_eq_capture, cut_eq_q, cs_cut_now;
  wire cut_first = i_coherent_cut_hold && !cut_hold_q;
  wire cut_later = i_coherent_cut_hold && cut_hold_q;
  always_comb begin
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      cut_eq_capture[sl] =
          i_coherent_cut_capture_addr[XLEN-1:CohLineLsb] == cs_addr[sl][XLEN-1:CohLineLsb];
      cs_cut_now[sl] = (cut_first && cut_eq_capture[sl]) || (cut_later && cut_eq_q[sl]);
    end
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) cut_hold_q <= 1'b0;
    else cut_hold_q <= i_coherent_cut_hold;
  end
  always_ff @(posedge i_clk) begin
    if (!cut_hold_q) cut_eq_q <= cut_eq_capture;
  end
`ifndef SYNTHESIS
  // The registered cut compare equals the live compare on every live slot.
  logic cut_compare_exact;
  always_comb begin
    cut_compare_exact = 1'b1;
    for (int sl = 0; sl < int'(CachedSlots); sl++)
      if (cs_valid[sl] && i_coherent_cut_hold && cs_cut_now[sl] !=
          (i_coherent_cut_addr[XLEN-1:CohLineLsb] == cs_addr[sl][XLEN-1:CohLineLsb]))
        cut_compare_exact = 1'b0;
  end
`ifndef FORMAL
  always @(posedge i_clk)
    if (sim_reset_seen_q && i_rst_n) p_cut_compare_exact : assert (cut_compare_exact);
`endif
`endif
`ifdef FORMAL
`ifdef F_LQ_CUT_CONTRACT
  // The L1D's cut contract: the capture address is the cut's line in the
  // hold's first cycle, and the line holds for the rest of the hold.
  logic [XLEN-1:0] f_cut_addr_q;
  always_ff @(posedge i_clk) f_cut_addr_q <= i_coherent_cut_addr;
  always_comb begin
    if (cut_first)
      assume (i_coherent_cut_capture_addr[XLEN-1:CohLineLsb] ==
          i_coherent_cut_addr[XLEN-1:CohLineLsb]);
    if (cut_later)
      assume (i_coherent_cut_addr[XLEN-1:CohLineLsb] == f_cut_addr_q[XLEN-1:CohLineLsb]);
  end
`endif
`ifdef F_LQ_CUT_REGISTER_PROOF
  // From reset, under the contract, the registered compare is exact on every
  // later cycle, in reset or not (reset only clears cut_hold_q).
  logic f_cut_past = 1'b0;
  always_ff @(posedge i_clk) f_cut_past <= 1'b1;
  always_comb if (f_cut_past) p_cut_compare_exact : assert (cut_compare_exact);
`elsif COHERENT_LQ_LOCAL_PROOF
  // The free-state local proofs take the registered compare's invariant,
  // which bmc_cut in load_queue.sby proves from reset.
  always_comb assume (cut_compare_exact);
`endif
`endif
  always_comb begin
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      cs_coh_inval_now[sl] = cs_valid[sl] &&
          ((i_coh_inval_valid &&
            i_coh_inval_addr[XLEN-1:CohLineLsb] == cs_addr[sl][XLEN-1:CohLineLsb]) ||
           cs_cut_now[sl]);
    end
    coh_block_hit = 1'b0;
    for (int k = 0; k < int'(riscv_pkg::DmaCoherenceLocks); k++) begin
      if (i_coh_block_valid[k] &&
          (i_coh_block_addr[k][XLEN-1:CohLineLsb] == sq_check_addr_q[XLEN-1:CohLineLsb])) begin
        coh_block_hit = 1'b1;
      end
    end
    o_coh_query_busy = coh_staged_amo_lr &&
        (sq_check_addr_q[XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb]);
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      if (cs_valid[sl] && (cs_is_amo[sl] || cs_is_lr[sl]) &&
          (cs_addr[sl][XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb])) begin
        o_coh_query_busy = 1'b1;
      end
    end
    if (((amo_state == AMO_COMPUTE) || (amo_state == AMO_WRITE_ACTIVE)) &&
        (amo_write_addr_q[XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb])) begin
      o_coh_query_busy = 1'b1;
    end
  end
  logic l0_query_line_valid;
  always_comb begin
    o_coh_query_held = l0_query_line_valid || (reservation_valid &&
        reservation_addr[XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb]);
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      if (cs_valid[sl] &&
          (cs_addr[sl][XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb]))
        o_coh_query_held = 1'b1;
    end
  end
  assign coh_reservation_inval = i_coh_inval_valid && reservation_valid &&
      (i_coh_inval_addr[XLEN-1:CohLineLsb] == reservation_addr[XLEN-1:CohLineLsb]);
  // Capture the fault and hashed index together, ahead of the port 2 tag read.
  // The SC still owns the ROB head. A flush must not cancel this clear since
  // L0 survives the redirect. Reset clears all L0 entries. With a second Normal
  // writer, a qualifying read fence, `LR.aq`, `LR.aqrl` or `SC.aqrl` at the
  // ROB head also clears them.
  wire vec_inval = VECTOR && i_vec_inval_valid;
  wire sc_fault = CACHE_NORMAL_MEMORY && MEM_RESPONSE_ERRORS && i_sc_fault_valid;
  logic sc_inval_q;
  logic [XLEN-1:0] sc_inval_addr_q;
  logic [2:0] sc_l0_lo_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) sc_inval_q <= 1'b0;
    else sc_inval_q <= sc_fault;
    sc_inval_addr_q <= i_sc_fault_addr;
    sc_l0_lo_q <= l0_index_lo(i_sc_fault_addr[5:3], i_sc_fault_addr[(3+L0IndexWidth)+:3]);
  end
  wire [XLEN-1:0] amo_vec_addr = vec_inval ? i_vec_inval_addr : amo_write_addr_q;
  wire l0_inval2_valid = amo_cache_inv || vec_inval || sc_inval_q;
  wire [XLEN-1:0] l0_inval2_addr = sc_inval_q ? sc_inval_addr_q : amo_vec_addr;
  wire [2:0] l0_inval2_index_lo = sc_inval_q ? sc_l0_lo_q :
      vec_inval ? l0_index_lo(i_vec_inval_addr[5:3], i_vec_inval_addr[(3+L0IndexWidth)+:3]) :
      amo_l0_lo_q;
  // SC already snooped at launch. Its rollback never supplies a snoop address.
  logic amo_reservation_inval;
  assign amo_reservation_inval = (amo_cache_inv || vec_inval) && reservation_valid &&
      amo_vec_addr[XLEN-1:5] == reservation_addr[XLEN-1:5];
  logic reservation_clear;
  assign reservation_clear = i_sc_clear_reservation || i_reservation_snoop_invalidate ||
      coh_reservation_inval || amo_reservation_inval ||
      (mem_read_en && sq_check_is_lr_q);
  // Set and clear events are captured separately from the held reservation.
  // Their registered values publish the result on the response edge, with
  // clear taking priority. Commit-time misprediction recovery preserves it:
  // an LR launches at the ROB head and retires before the recovered branch.
  logic reservation_set;
  assign reservation_set = accept_mem_response && !mem_response_error &&
      issued_is_lr && !issued_is_amo && !issued_lr_suppressed;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      reservation_held_q <= 1'b0;
      reservation_set_q <= 1'b0;
      reservation_clear_q <= 1'b0;
    end else begin
      reservation_held_q <= reservation_valid;
      reservation_set_q <= reservation_set;
      reservation_clear_q <= reservation_clear || (i_flush_all && i_full_flush);
    end
  end
  // The hold is a registered compare of the staged atomic's line against the
  // mirror. A newly captured or replaced atomic has no compare of its own
  // yet, so it waits one cycle before its first launch (coh_hold_valid_q);
  // that closes the window in which an atomic staged on the admission
  // decision edge could launch ahead of the port's holds.
  logic [3:0] coherent_stage_take;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      coh_launch_hold_q <= 1'b0;
      coh_hold_valid_q  <= 1'b0;
    end else begin
      coh_launch_hold_q <= coh_staged_amo_lr && coh_block_hit;
      coh_hold_valid_q <= coh_staged_amo_lr &&
          !(coherent_stage_take[0]);
    end
  end

  // The response slot's store, DMA and cut compares, formed once on the
  // slot's address (selected by the response id, ahead of the late compare
  // inputs) rather than selected from the per-slot compares.
  logic [XLEN-1:0] resp_cs_addr;
  logic resp_inval_now, resp_coh_inval_now;
  assign resp_cs_addr = cs_addr[resp_slot];
  (* keep = "true" *) logic resp_sq_match, resp_drain_match;
  assign resp_sq_match = store_overlap(i_cache_invalidate_addr[XLEN-1:3], resp_cs_addr[XLEN-1:3]);
  assign resp_drain_match = store_overlap(i_cache_drain_addr[XLEN-1:3], resp_cs_addr[XLEN-1:3]);
  assign resp_inval_now = cs_valid[resp_slot] && i_cache_invalidate_valid &&
      (i_cache_drain ? resp_drain_match : resp_sq_match);
  assign resp_coh_inval_now = cs_valid[resp_slot] &&
      ((i_coh_inval_valid &&
        i_coh_inval_addr[XLEN-1:CohLineLsb] == resp_cs_addr[XLEN-1:CohLineLsb]) ||
       (cut_first &&
        i_coherent_cut_capture_addr[XLEN-1:CohLineLsb] == resp_cs_addr[XLEN-1:CohLineLsb]) ||
       (cut_later && cut_eq_q[resp_slot]));
`ifndef SYNTHESIS
  wire resp_compare_exact = resp_inval_now == cs_inval_now[resp_slot] &&
      resp_coh_inval_now == cs_coh_inval_now[resp_slot];
`ifndef FORMAL
  always @(posedge i_clk) if (sim_reset_seen_q) p_resp_compare_exact : assert (resp_compare_exact);
`elsif F_LQ_CUT_REGISTER_PROOF
  always_comb p_resp_compare_exact : assert (resp_compare_exact);
`endif
`endif

  // Select this cycle's response tracker.
  assign resp_from_slot = i_mem_read_valid && i_mem_read_is_cached;
  assign resp_slot = i_mem_read_id;
  assign resp_outstanding = resp_from_slot ? cs_valid[resp_slot] : mem_outstanding;
  assign resp_drop = resp_from_slot ? (cs_drop[resp_slot] || cs_spec[resp_slot]) :
      drop_mem_response_pending;
  assign issued_idx = resp_from_slot ? cs_idx[resp_slot] : fast_idx;
  assign issued_addr = resp_from_slot ? cs_addr[resp_slot] : fast_addr;
  assign issued_l0_lo = resp_from_slot ? cs_l0_lo[resp_slot] : fast_l0_lo;
  assign issued_size = resp_from_slot ? cs_size[resp_slot] : fast_size;
  assign issued_is_fp = resp_from_slot ? cs_is_fp[resp_slot] : fast_is_fp;
  assign issued_is_lr = resp_from_slot ? cs_is_lr[resp_slot] : fast_is_lr;
  assign issued_is_amo = resp_from_slot ? cs_is_amo[resp_slot] : fast_is_amo;
  assign issued_is_mmio = resp_from_slot ? 1'b0 : fast_is_mmio;
  assign issued_is_cached = resp_from_slot;
  assign issued_sign_ext = resp_from_slot ? cs_sign_ext[resp_slot] : fast_sign_ext;
  assign issued_rob_tag = resp_from_slot ? cs_rob_tag[resp_slot] : fast_rob_tag;
  assign issued_amo_kind = resp_from_slot ? cs_amo_kind[resp_slot] : fast_amo_kind;
  assign issued_amo_rs2 = resp_from_slot ? cs_amo_rs2[resp_slot] : fast_amo_rs2;
  assign issued_cached_line_invalidated = resp_from_slot && cs_inval[resp_slot];
  assign issued_cached_line_invalidate_now =
      resp_from_slot && (resp_inval_now || resp_coh_inval_now);
  // Including the invalidation applied this very cycle: an LR whose response
  // lands on that edge would otherwise set its reservation while the clear
  // below only sees reservations that already exist.
  assign issued_lr_suppressed =
      resp_from_slot && (cs_lr_suppress[resp_slot] || resp_coh_inval_now);

  // ===========================================================================
  // Count, Full, Empty
  // ===========================================================================
  // Local occupancy counts lq_valid for immediate reuse of sparse holes.
  // Dispatch status includes allocation requests but credits frees and partial
  // flushes a cycle later, conservatively simplifying timing.
  always_comb begin
    count = '0;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      count = count + CountWidth'(lq_valid[i]);
    end
  end

  // Group free entries to detect room for one or two without a full popcount
  // on allocation controls. The exact count remains available for status.
  localparam int FreeGroups = (DEPTH + 3) / 4;
  (* keep = "true" *) logic [FreeGroups-1:0] group_has_free, group_has_two_free;
  logic [FreeGroups-1:0] two_free_groups;
  for (genvar group = 0; group < FreeGroups; group++) begin : gen_capacity_group
    logic [3:0] free_bits;
    for (genvar lane = 0; lane < 4; lane++) begin : gen_lane
      if (4 * group + lane < DEPTH) assign free_bits[lane] = !lq_valid[4*group+lane];
      else assign free_bits[lane] = 1'b0;
    end
    assign group_has_free[group] = |free_bits;
    assign group_has_two_free[group] =
        (free_bits[0] && (|free_bits[3:1])) ||
        (free_bits[1] && (|free_bits[3:2])) || (free_bits[2] && free_bits[3]);
    if (group == 0) assign two_free_groups[group] = 1'b0;
    else assign two_free_groups[group] = group_has_free[group] && (|group_has_free[group-1:0]);
  end
  assign full = &lq_valid;
  assign full_for_2 = !(|group_has_two_free) && !(|two_free_groups);
`ifdef F_LQ_CAPACITY_PROOF
  always_comb begin
    assert (full == (count == CountWidth'(DEPTH)));
    assert (full_for_2 == ((count == CountWidth'(DEPTH)) || (count == CountWidth'(DEPTH - 1))));
  end
`endif
  assign empty = (count == CountWidth'(0));

  assign o_full = full;
  assign o_full_for_2 = full_for_2;
  assign o_dispatch_full = dispatch_full_q;
  assign o_dispatch_full_for_2 = dispatch_full_for_2_q;
  assign o_empty = empty;
  assign o_dispatch_empty = empty;
  assign o_count = count;
  assign o_dispatch_count = count;

  // Slot 1 takes the first free entry. Slot 2 takes the second when paired,
  // or the first when alone. Reject requests during either flush, matching
  // the ROB. Dispatch can still present requests before the front-end kill
  // arrives; accepting one would create an entry for an unallocated ROB tag.
  logic alloc_flush_ok;
  assign alloc_flush_ok = !i_flush_all && !i_flush_en;
  // full implies full_for_2: a refused slot-1 request leaves no room for
  // slot 2. Request valids can therefore select the room terms directly.
  logic alloc_room_1;
  logic alloc_room_2;
  assign alloc_room_1 = alloc_flush_ok && !full;
  assign alloc_room_2 = alloc_flush_ok && !full_for_2;
  assign slot1_alloc_en = i_alloc.valid && alloc_room_1;
  assign slot2_alloc_en = i_alloc_2.valid && (i_alloc.valid ? alloc_room_2 : alloc_room_1);
  assign slot2_alloc_idx = slot1_alloc_en ? alloc_target_2[IdxWidth-1:0]
                                          : alloc_target[IdxWidth-1:0];

  // Reserve room from raw requests for timing. Flush may reject a reserved
  // allocation, causing one conservative stall cycle. Capacity gates bound
  // the prediction at DEPTH.
  assign dispatch_slot1_reserve = i_alloc.valid && !full;
  assign dispatch_slot2_reserve = i_alloc_2.valid && (dispatch_slot1_reserve ? !full_for_2 : !full);

  always_comb begin
    dispatch_count_next = count + CountWidth'(dispatch_slot1_reserve) +
                          CountWidth'(dispatch_slot2_reserve);
  end

  // Precompute occupancy comparisons before request selection for timing.
  // A request reserves one entry if it fits; a pair reserves two, one, or
  // none, as room allows. dispatch_count_next is the reference count.
  logic count_is_depth_m1;
  logic count_is_depth_m2;
  logic count_is_depth_m3;
  logic dispatch_any_request;
  logic dispatch_pair_request;
  logic dispatch_full_next;
  logic dispatch_full_for_2_next;
  assign count_is_depth_m1 = (count == CountWidth'(DEPTH - 1));
  assign count_is_depth_m2 = (count == CountWidth'(DEPTH - 2));
  assign count_is_depth_m3 = (DEPTH >= 3) && (count == CountWidth'(DEPTH - 3));
  assign dispatch_any_request = i_alloc.valid || i_alloc_2.valid;
  assign dispatch_pair_request = i_alloc.valid && i_alloc_2.valid;
  assign dispatch_full_next = full || (dispatch_any_request && count_is_depth_m1) ||
                              (dispatch_pair_request && count_is_depth_m2);
  assign dispatch_full_for_2_next = full || count_is_depth_m1 ||
                                    (dispatch_any_request && count_is_depth_m2) ||
                                    (dispatch_pair_request && count_is_depth_m3);

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      dispatch_full_q <= 1'b0;
      dispatch_full_for_2_q <= 1'b0;
    end else begin
      dispatch_full_q <= dispatch_full_next;
      dispatch_full_for_2_q <= dispatch_full_for_2_next;
    end
  end

  // ---------------------------------------------------------------------------
  // Address-update CAM: current-cycle entry writes and a registered
  // pre-match for same-cycle issue bypass.
  //
  // Register the CAM match from MEM_RS look-ahead at T-1. At issue cycle T,
  // qualify it with issue valid and combine it with stored lq_addr_valid.
  // ---------------------------------------------------------------------------

  // Select the last matching entry before the address-update valid arrives.
  // Entry flags and payloads retain the encoded write index. Staged copies
  // prepare the winning write match before candidate-source selection.
  logic [DEPTH-1:0] lq_addr_update_raw_match;
  (* keep = "true" *) wire [DEPTH-1:0] lq_addr_update_priority_match;
  always_comb begin
    for (int unsigned i = 0; i < DEPTH; i++) begin
      lq_addr_update_raw_match[i] = lq_valid[i] && !lq_addr_valid[i] &&
          lq_rob_tag[i] == i_addr_update.rob_tag;
    end
  end
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_addr_update_priority
    if (entry == DEPTH - 1) begin : gen_last
      assign lq_addr_update_priority_match[entry] = lq_addr_update_raw_match[entry];
    end else begin : gen_other
      assign lq_addr_update_priority_match[entry] = lq_addr_update_raw_match[entry] &&
          !(|lq_addr_update_raw_match[DEPTH-1:entry+1]);
    end
  end

  // Encode the winning CAM hit independently of issue permission. Every
  // consumer gates the index with we, including the vector sector enables.
  assign lq_addr_update_we = i_addr_update.valid && (|lq_addr_update_raw_match);
  always_comb begin
    lq_addr_update_idx = '0;
    for (int unsigned i = 0; i < DEPTH; i++)
      lq_addr_update_idx |= {IdxWidth{lq_addr_update_priority_match[i]}} & IdxWidth'(i);
  end

`ifdef F_LQ_RESPONSE_BYPASS_PROOF
  // Check the write even with duplicate tags and no assumptions about issue.
  always_comb begin
    logic write;
    logic [IdxWidth-1:0] index;
    write = 1'b0;
    index = '0;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (i_addr_update.valid && lq_addr_update_raw_match[i]) begin
        write = 1'b1;
        index = IdxWidth'(i);
      end
    end
    p_address_write_exact :
    assert (lq_addr_update_we == write && (!write || lq_addr_update_idx == index));
  end
`endif

  // Register tag matches and issue-valid separately for timing. Their shared
  // edge and reset/flush make the post-register AND equal a qualified match.
  // KEEP asks synthesis to combine the last candidate selection and the valid
  // bit in one lookup table.
  logic [DEPTH-1:0] addr_update_pre_match;
  logic [DEPTH-1:0] addr_update_pre_match_tags_q;
  logic addr_update_pre_issue_valid_q;
  (* keep = "true" *) logic [DEPTH-1:0] addr_update_pre_match_q;
`ifdef FORMAL
  // PREISSUE_READY_PICK reference tags: the direct tag, or the tag of each
  // candidate's lowest ready MEM_RS entry (entry 0 when none is ready).
  localparam int FNumCandidates = 1 << PREISSUE_SEL_WIDTH;
  logic [ReorderBufferTagWidth-1:0] f_pick_tag[FNumCandidates];
  always_comb begin
    for (int c = 0; c < FNumCandidates; c++) begin
      f_pick_tag[c] = i_pre_issue_entry_tags[0+:ReorderBufferTagWidth];
      for (int rs_entry = PREISSUE_RS_DEPTH - 1; rs_entry >= 0; rs_entry--) begin
        if (i_pre_issue_ready[c*PREISSUE_RS_DEPTH+rs_entry]) begin
          f_pick_tag[c] =
              i_pre_issue_entry_tags[rs_entry*ReorderBufferTagWidth +: ReorderBufferTagWidth];
        end
      end
      if (i_pre_issue_direct) f_pick_tag[c] = i_pre_issue_direct_tag;
    end
  end
`endif

  always_comb begin
    for (int unsigned i = 0; i < DEPTH; i++) begin
      addr_update_pre_match[i] = lq_valid[i] &&
                                 !lq_addr_valid[i] &&
                                 (lq_rob_tag[i] == i_pre_issue_rob_tag);
    end
  end

  if (PREISSUE_CANDIDATES) begin : gen_pre_match_candidates
    localparam int NumCandidates = 1 << PREISSUE_SEL_WIDTH;
    logic [DEPTH-1:0] candidate_match[NumCandidates];
    logic [PREISSUE_SEL_WIDTH-1:0] select_q;
    if (PREISSUE_READY_PICK) begin : gen_ready_pick
      // Compare LQ tags with each MEM_RS tag before selection for timing. Picking
      // the lowest ready entry's match equals comparing with its tag. With no
      // ready entry, both paths select entry 0.
      (* keep = "true" *) logic [PREISSUE_RS_DEPTH-1:0] pre_tag_eq[DEPTH];
      logic [DEPTH-1:0] pre_live, pre_direct_match;
      for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry_compare
        assign pre_live[entry] = lq_valid[entry] && !lq_addr_valid[entry];
        assign pre_direct_match[entry] = pre_live[entry] &&
            (lq_rob_tag[entry] == i_pre_issue_direct_tag);
        for (genvar rs_entry = 0; rs_entry < PREISSUE_RS_DEPTH; rs_entry++) begin : gen_rs_entry
          assign pre_tag_eq[entry][rs_entry] = lq_rob_tag[entry] ==
              i_pre_issue_entry_tags[rs_entry*ReorderBufferTagWidth +: ReorderBufferTagWidth];
        end
      end
      for (genvar candidate = 0; candidate < NumCandidates; candidate++) begin : gen_candidate
        wire [PREISSUE_RS_DEPTH-1:0] ready =
            i_pre_issue_ready[candidate*PREISSUE_RS_DEPTH +: PREISSUE_RS_DEPTH];
        logic [DEPTH-1:0] picked;
        if (PREISSUE_READY_ONEHOT) begin : gen_pick_onehot
          for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
            assign picked[entry] = (|(pre_tag_eq[entry] & ready)) ||
                (!(|ready) && pre_tag_eq[entry][0]);
          end
`ifndef SYNTHESIS
          always @(posedge i_clk) begin
            if (reset_seen_q && i_rst_n) p_preissue_onehot : assert ($onehot0(ready));
          end
`endif
        end else if (PREISSUE_RS_DEPTH == 8) begin : gen_pick8
          // Prefer the lowest ready entry in the low half, then the high half.
          // With none ready, use entry 0.
          wire any_low = |ready[3:0];
          for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
            wire [7:0] eq = pre_tag_eq[entry];
            wire pick23 = ready[2] ? eq[2] : (ready[3] && eq[3]);
            wire pick_low = ready[0] ? eq[0] : ready[1] ? eq[1] : pick23;
            wire pick67 = ready[6] ? eq[6] : ready[7] ? eq[7] : eq[0];
            wire pick_high = ready[4] ? eq[4] : ready[5] ? eq[5] : pick67;
            assign picked[entry] = any_low ? pick_low : pick_high;
          end
        end else begin : gen_pick
          always_comb begin
            for (int entry = 0; entry < DEPTH; entry++) begin
              picked[entry] = pre_tag_eq[entry][0];
              for (int rs_entry = PREISSUE_RS_DEPTH - 1; rs_entry >= 0; rs_entry--) begin
                if (ready[rs_entry]) picked[entry] = pre_tag_eq[entry][rs_entry];
              end
            end
          end
        end
        assign candidate_match[candidate] = i_pre_issue_direct ? pre_direct_match :
            (pre_live & picked);
      end
`ifndef SYNTHESIS
      always @(posedge i_clk) begin
        if (reset_seen_q && i_rst_n && i_pre_issue_needs_lq) begin
          assert (candidate_match[i_pre_issue_sel] == addr_update_pre_match);
        end
      end
`endif
`ifdef FORMAL
`ifdef F_LQ_PREMATCH_COFACTORS
      // Every candidate's match equals the CAM of its reference tag.
      for (genvar f_c = 0; f_c < NumCandidates; f_c++) begin : gen_f_pick
        for (genvar f_entry = 0; f_entry < DEPTH; f_entry++) begin : gen_f_entry
          always_comb begin
            assert (candidate_match[f_c][f_entry] == (lq_valid[f_entry] &&
                !lq_addr_valid[f_entry] && (lq_rob_tag[f_entry] == f_pick_tag[f_c])));
          end
        end
      end
`endif
`ifdef F_LQ_PREMATCH_PAIR
      // Composed with MEM_RS and the wrapper's translation mux: identical to
      // the CAM of the candidate tags those drive.
      for (genvar f_c = 0; f_c < NumCandidates; f_c++) begin : gen_f_pair
        for (genvar f_entry = 0; f_entry < DEPTH; f_entry++) begin : gen_f_entry
          always_comb begin
            assert (candidate_match[f_c][f_entry] == (lq_valid[f_entry] &&
                !lq_addr_valid[f_entry] && (lq_rob_tag[f_entry] ==
                i_pre_issue_rob_tags[f_c*ReorderBufferTagWidth +: ReorderBufferTagWidth])));
          end
        end
      end
`endif
`endif
    end else begin : gen_tag_compare
      for (genvar candidate = 0; candidate < NumCandidates; candidate++) begin : gen_candidate
        for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
          assign candidate_match[candidate][entry] = lq_valid[entry] &&
              !lq_addr_valid[entry] &&
              (lq_rob_tag[entry] == i_pre_issue_rob_tags[
                  candidate*ReorderBufferTagWidth +: ReorderBufferTagWidth]);
        end
      end
    end
    always_ff @(posedge i_clk) begin
      select_q <= i_pre_issue_sel;
    end
    // Capture all candidate matches with their selector before selecting
    // the output. Reset and full flush zero every captured match.
    if (1'b1) begin : gen_coherent_candidate_select
      wire [DEPTH*NumCandidates-1:0] candidates_flat;
      for (genvar candidate = 0; candidate < NumCandidates; candidate++) begin : gen_flat
        assign candidates_flat[candidate*DEPTH+:DEPTH] = candidate_match[candidate];
      end
      coherent_lq_candidate_select #(
          .WIDTH(DEPTH),
          .SELECT_WIDTH(PREISSUE_SEL_WIDTH)
      ) candidate_select (
          .i_clk,
          .i_rst_n,
          .i_flush_all,
          .i_select(i_pre_issue_sel),
          .i_candidates(candidates_flat),
          .o_selected(addr_update_pre_match_tags_q)
      );
    end
`ifndef SYNTHESIS
    always @(posedge i_clk) begin
      if (reset_seen_q && i_rst_n && i_pre_issue_needs_lq) begin
        assert (i_pre_issue_rob_tag ==
                i_pre_issue_rob_tags[i_pre_issue_sel*ReorderBufferTagWidth +:
                                    ReorderBufferTagWidth]);
      end
    end
`endif
  end else begin : gen_pre_match_direct
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush_all) addr_update_pre_match_tags_q <= '0;
      else addr_update_pre_match_tags_q <= addr_update_pre_match;
    end
  end
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) addr_update_pre_issue_valid_q <= 1'b0;
    else addr_update_pre_issue_valid_q <= i_pre_issue_needs_lq;
  end
  assign addr_update_pre_match_q = addr_update_pre_match_tags_q &
      {DEPTH{addr_update_pre_issue_valid_q}};

`ifdef FORMAL
`ifndef F_LQ_RAM_PAYLOAD_PROOF
`ifndef F_LQ_PORT1_AMO_PROOF
  // Compare against an unsplit qualified match for arbitrary tag, valid,
  // reset, and full-flush inputs, including illegal issue sequences.
  logic [DEPTH-1:0] f_pre_match_unsplit_q;
  logic f_pre_match_initialized = 1'b0;
`ifdef F_LQ_PREMATCH_COFACTORS
  logic [ReorderBufferTagWidth-1:0] f_selected_tag;
  logic [DEPTH-1:0] f_pre_match_direct;
  if (PREISSUE_READY_PICK) begin : gen_f_selected_pick
    assign f_selected_tag = f_pick_tag[i_pre_issue_sel];
  end else begin : gen_f_selected_tag
    assign f_selected_tag =
        i_pre_issue_rob_tags[i_pre_issue_sel*ReorderBufferTagWidth +: ReorderBufferTagWidth];
  end
  for (genvar f_entry = 0; f_entry < DEPTH; f_entry++) begin : gen_f_pre_match
    assign f_pre_match_direct[f_entry] = lq_valid[f_entry] && !lq_addr_valid[f_entry] &&
        (lq_rob_tag[f_entry] == f_selected_tag);
  end
`else
  wire [DEPTH-1:0] f_pre_match_direct = addr_update_pre_match;
`endif
  always @(posedge i_clk) begin
    f_pre_match_initialized <= 1'b1;
    if (!i_rst_n || i_flush_all) f_pre_match_unsplit_q <= '0;
    else f_pre_match_unsplit_q <= f_pre_match_direct & {DEPTH{i_pre_issue_needs_lq}};
    if (f_pre_match_initialized) assert (addr_update_pre_match_q == f_pre_match_unsplit_q);
  end
`endif  // F_LQ_PORT1_AMO_PROOF
`endif  // F_LQ_RAM_PAYLOAD_PROOF
`endif

  // Register ROB-head matching. Age-ordered selection and the dedicated head
  // path ensure the ROB head evicts a younger staged load waiting on an
  // uncommitted store (load queue README, "Age-ordered replacement and
  // ROB-head priority"). A new head matches one cycle later. A stale match
  // can name only a freed or flushed entry, masked by lq_valid, because a load
  // frees its LQ entry before retiring. sq_check_entry_issueable checks the
  // live ROB head for MMIO, LR, and AMO.
  logic [DEPTH-1:0] rob_head_match_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      rob_head_match_q <= '0;
    end else begin
      for (int unsigned i = 0; i < DEPTH; i++) begin
        rob_head_match_q[i] <= lq_valid[i] && (lq_rob_tag[i] == i_rob_head_tag);
      end
    end
  end

  // Register ROB-head-relative age per entry for oldest-ready issue selection.
  // A newly allocated entry cannot be eligible on its first valid cycle
  // (p_replaced_dep_address_not_stored / _not_pre_matched), so updating from
  // lq_rob_tag is ready before the entry can enter any scan and keeps
  // allocation out of the age path.
  logic [DEPTH-1:0][ReorderBufferTagWidth-1:0] lq_entry_age_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      lq_entry_age_q <= '0;
    end else begin
      for (int unsigned i = 0; i < DEPTH; i++) begin
        lq_entry_age_q[i] <= lq_rob_tag[i] - i_rob_head_tag;
      end
    end
  end

  // Qualify the registered address pre-match with current issue valid.
  logic [DEPTH-1:0] entry_addr_valid_now;
  always_comb begin
    for (int unsigned i = 0; i < DEPTH; i++) begin
      entry_addr_valid_now[i] = lq_addr_valid[i] ||
                                (addr_update_pre_match_q[i] && i_addr_update.valid);
    end
  end

  // ===========================================================================
  // Issue selection (lq_issue_selector.sv). issue_cdb_idx is the read
  // address of the lq_data LUTRAM, which lives in this module.
  // ===========================================================================
  localparam int unsigned ScanPosWidth = ReorderBufferTagWidth + IdxWidth;
  logic [DEPTH-1:0] merged_scan_onehot;
  logic stored_scan_found;
  logic [IdxWidth-1:0] stored_scan_idx;
  logic [ScanPosWidth-1:0] stored_scan_pos;
  logic [DEPTH-1:0] stored_scan_onehot;
  logic [ReorderBufferTagWidth-1:0] stored_scan_rob_tag;

  logic update_scan_found;
  logic [IdxWidth-1:0] update_scan_idx;
  logic [ScanPosWidth-1:0] update_scan_pos;
  logic [DEPTH-1:0] update_scan_onehot;
  logic [ReorderBufferTagWidth-1:0] update_scan_rob_tag;
  logic head_mem_stored_found;
  logic [IdxWidth-1:0] head_mem_stored_idx;
  logic [DEPTH-1:0] head_mem_stored_onehot;
  logic [ReorderBufferTagWidth-1:0] head_mem_stored_rob_tag;
  logic head_mem_update_found;
  logic [IdxWidth-1:0] head_mem_update_idx;
  logic [DEPTH-1:0] head_mem_update_onehot;
  logic [ReorderBufferTagWidth-1:0] head_mem_update_rob_tag;
  logic [DEPTH*ReorderBufferTagWidth-1:0] lq_rob_tag_flat;
  logic [DEPTH*ReorderBufferTagWidth-1:0] lq_entry_age_flat;

  for (genvar g_lq_tag = 0; g_lq_tag < DEPTH; g_lq_tag++) begin : gen_lq_rob_tag_flat
    assign lq_rob_tag_flat[g_lq_tag*ReorderBufferTagWidth +: ReorderBufferTagWidth] =
        lq_rob_tag[g_lq_tag];
    assign lq_entry_age_flat[g_lq_tag*ReorderBufferTagWidth +: ReorderBufferTagWidth] =
        lq_entry_age_q[g_lq_tag];
  end

  logic [DEPTH-1:0] coherent_parked_q;
  logic coherent_local_hold, coherent_sector_hold, coherent_holder_changed;
  logic coherent_park_hold;
  logic coherent_address_fault;
  logic coherent_staged_misaligned;
  logic coherent_staged_at_head;
  logic [1:0] coherent_probe_choice, coherent_issue_choice;
  logic [1:0] coherent_issue_by_drain, coherent_eligible_by_drain;
  logic coherent_release_protected;
`ifndef SYNTHESIS
  logic [1:0][1:0] coherent_release_by_drain_empty;
  logic coherent_release_eligible;
  logic [1:0] coherent_forward_unblocked_empty;
`endif
  logic coherent_forward_unblocked;
  logic coherent_probe_ok, coherent_issue_ok, coherent_forward_ok;
  if (1'b1) begin : gen_coherent_park
    logic [7:0] holder_valid_q;
    logic [8*XLEN-1:0] holder_addr_q;
    assign coherent_holder_changed = holder_valid_q != i_coherent_block_valid ||
        holder_addr_q != i_coherent_block_addr;
    always_ff @(posedge i_clk) begin
      holder_valid_q <= i_coherent_block_valid;
      holder_addr_q  <= i_coherent_block_addr;
      if (!i_rst_n || i_flush_all || coherent_holder_changed) coherent_parked_q <= '0;
      else begin
        coherent_parked_q <= coherent_parked_q & lq_valid & ~dep_replaced_oh;
        if (sq_check_pending && coherent_park_hold) coherent_parked_q[sq_check_idx] <= 1'b1;
      end
    end
  end

  // Declared before the selector: Vivado binds a port connection to a later
  // module-level declaration as a separate, undriven implicit net.
  logic [DEPTH-1:0] staged_younger_than_entry;
  // The selector's replacement inputs for each drain choice (see the
  // replacement terms after sq_check_replace).
  localparam int unsigned ReplaceGroups = (DEPTH + 2) / 3;
  wire [1:0][ReplaceGroups-1:0] coherent_merged_older, coherent_stored_older;
  wire [1:0] coherent_head_found, coherent_head_stored_found;
  // The staged load's age against the ROB-head entry, compared directly from
  // that entry's tag so it is as early as the per-entry comparisons.
  logic [ReorderBufferTagWidth-1:0] rob_head_entry_tag;
  always_comb begin
    rob_head_entry_tag = '0;
    for (int i = 0; i < DEPTH; i++)
      rob_head_entry_tag |= lq_rob_tag[i] & {ReorderBufferTagWidth{rob_head_match_q[i]}};
  end
  wire staged_younger_than_head = is_younger(sq_check_rob_tag_q, rob_head_entry_tag,
                                             i_rob_head_tag);

  if (1'b1) begin : gen_coherent_issue_selector
    coherent_lq_issue_selector #(
        .DEPTH(DEPTH)
    ) selector (
        .i_clk,
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_sim_rst(!i_rst_n),
`endif
`endif
        .lq_valid(lq_valid),
        .lq_addr_valid(lq_addr_valid),
        .lq_is_mmio(lq_is_mmio),
        .lq_issued(lq_issued),
        .lq_data_valid(lq_data_valid),
        .lq_is_lr(lq_is_lr),
        .lq_is_amo(lq_is_amo),
        .sq_check_in_flight_mask(sq_check_in_flight_mask | coherent_parked_q),
        .addr_update_pre_match_q(addr_update_pre_match_q),
        .rob_head_match_q(rob_head_match_q),
        .lq_rob_tag_flat(lq_rob_tag_flat),
        .i_entry_age_flat(lq_entry_age_flat),
        .blocked_by_amo_phys_q(issue_block_q),
        .i_sq_committed_empty(i_sq_committed_empty),
        .i_staged_younger(staged_younger_than_entry),
        .i_staged_younger_head(staged_younger_than_head),
        .o_merged_older(coherent_merged_older),
        .o_stored_older(coherent_stored_older),
        .o_head_found(coherent_head_found),
        .o_head_stored_found(coherent_head_stored_found),
        .o_issue_cdb_found(issue_cdb_found),
        .o_issue_cdb_idx(issue_cdb_idx),
        .o_merged_scan_onehot(merged_scan_onehot),
        .o_stored_scan_found(stored_scan_found),
        .o_stored_scan_idx(stored_scan_idx),
        .o_stored_scan_pos(stored_scan_pos),
        .o_stored_scan_onehot(stored_scan_onehot),
        .o_stored_scan_rob_tag(stored_scan_rob_tag),
        .o_update_scan_found(update_scan_found),
        .o_update_scan_idx(update_scan_idx),
        .o_update_scan_pos(update_scan_pos),
        .o_update_scan_onehot(update_scan_onehot),
        .o_update_scan_rob_tag(update_scan_rob_tag),
        .o_head_mem_stored_found(head_mem_stored_found),
        .o_head_mem_stored_idx(head_mem_stored_idx),
        .o_head_mem_stored_onehot(head_mem_stored_onehot),
        .o_head_mem_stored_rob_tag(head_mem_stored_rob_tag),
        .o_head_mem_update_found(head_mem_update_found),
        .o_head_mem_update_idx(head_mem_update_idx),
        .o_head_mem_update_onehot(head_mem_update_onehot),
        .o_head_mem_update_rob_tag(head_mem_update_rob_tag)
    );
  end

  // ===========================================================================
  // Head-load sub-bucket diagnostics
  // ===========================================================================
  // Describe the entry matching ROB head. Perf counters apply
  // head_wait_mem_load && !o_mem_outstanding.
  logic head_entry_found;
  logic [IdxWidth-1:0] head_entry_idx;
  always_comb begin
    head_entry_found = 1'b0;
    head_entry_idx   = '0;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (!head_entry_found && lq_valid[i] && (lq_rob_tag[i] == i_rob_head_tag)) begin
        head_entry_found = 1'b1;
        head_entry_idx   = IdxWidth'(i);
      end
    end
  end

  logic head_entry_addr_valid;
  logic head_entry_issued;
  logic head_entry_data_valid;
  assign head_entry_addr_valid = head_entry_found && entry_addr_valid_now[head_entry_idx];
  assign head_entry_issued     = head_entry_found && lq_issued[head_entry_idx];
  assign head_entry_data_valid = head_entry_found && lq_data_valid[head_entry_idx];

  // A new staged load can inherit the previous probe's registered result.
  // Phase 2 identifies the current load and can stay armed across a pause in
  // captures. Track the SQ's capture enable to distinguish a missing result
  // from one that reports an unknown older address.
  logic sq_check_captured_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) sq_check_captured_q <= 1'b0;
    else sq_check_captured_q <= o_sq_check_capture_valid;
  end
  assign o_sq_check_result_ready = sq_check_phase2 && sq_check_captured_q;

  logic head_sq_disambig_blocker;
  assign head_sq_disambig_blocker = sq_check_pending &&
                                    (sq_check_rob_tag_q == i_rob_head_tag) &&
                                    o_sq_check_valid && o_sq_check_result_ready &&
                                    !i_sq_all_older_addrs_known;

  logic head_sq_disambig_hit;
  assign head_sq_disambig_hit  = head_entry_found && head_entry_addr_valid &&
                                 !head_entry_data_valid && !head_entry_issued &&
                                 head_sq_disambig_blocker;

  assign o_head_load_addr_pending = head_entry_found && !head_entry_addr_valid;
  assign o_head_load_sq_disambig = head_sq_disambig_hit;
  // "bus blocked" = address is resolved and the data isn't ready yet, but the
  // blocker is not an SQ disambig.  Covers bus-busy stalls, pre-sq_check
  // staging cycles, and drop-response edge cases.
  assign o_head_load_bus_blocked  = head_entry_found && head_entry_addr_valid &&
                                    !head_entry_data_valid && !head_sq_disambig_hit;
  assign o_head_load_cdb_wait = head_entry_found && head_entry_data_valid;
  // "post-LQ" means the head's LQ entry has freed but the ROB still waits
  // for completion through cdb_stage, the MEM adapter, and CDB arbitration.
  assign o_head_load_post_lq = !head_entry_found;

  // -------------------------------------------------------------------------
  // Bus-blocked sub-bucket classification
  // -------------------------------------------------------------------------
  // Priority-ordered, so the three terms partition head_entry_bb_base:
  //   1. bus_busy: i_mem_bus_busy
  //   2. sq_wait:  the staged entry is waiting for its first SQ result or for
  //                a fresh result on a resumed probe.
  //   3. staging:  everything else (one-cycle addr_valid -> sq_check_capture
  //                delay, drop_mem_response_pending, and so on)
  // A launched plain load owes a response until its data is valid (checked in
  // simulation below), so the counters' !o_mem_outstanding gate already
  // excludes a launched head load. Every AMO still in the LQ is younger than
  // a load at the ROB head and cannot hold it up.

  logic head_entry_bb_base;
  assign head_entry_bb_base = head_entry_found && head_entry_addr_valid &&
                              !head_entry_data_valid && !head_sq_disambig_hit;

  logic head_entry_in_sq_wait;
  assign head_entry_in_sq_wait = sq_check_pending &&
                                 (sq_check_idx == head_entry_idx) &&
                                 (!sq_check_phase2 ||
                                  (o_sq_check_valid && !o_sq_check_result_ready));

  assign o_head_load_bb_bus_busy = head_entry_bb_base && i_mem_bus_busy;
  assign o_head_load_bb_sq_wait = head_entry_bb_base && !i_mem_bus_busy && head_entry_in_sq_wait;
  assign o_head_load_bb_staging = head_entry_bb_base && !i_mem_bus_busy && !head_entry_in_sq_wait;

  // Staging sub-decomposition (priority-ordered, mutually exclusive; the three
  // terms partition o_head_load_bb_staging exactly):
  //   other_in_staging: the single sq_check staging register is occupied by
  //                     a different load (the serialization cost of one
  //                     staging pipe);
  //   launch_gated:     the head load is staged with phase2 armed and has not
  //                     completed: the cycle it launches, hits the L0 or
  //                     forwards, and any cycle its launch is gated
  //                     (drop-response window, sq_can_issue qualifiers,
  //                     other launch gates);
  //   capture_gap:      staging free: the head load has not been captured
  //                     yet (selector / capture-recycle bubble).
  logic head_bbs_base;
  assign head_bbs_base = o_head_load_bb_staging;
  assign o_head_load_bbs_other_in_staging = head_bbs_base && sq_check_pending &&
                                            (sq_check_idx != head_entry_idx);
  assign o_head_load_bbs_launch_gated = head_bbs_base && sq_check_pending &&
                                        (sq_check_idx == head_entry_idx) && sq_check_phase2;
  assign o_head_load_bbs_capture_gap = head_bbs_base && !sq_check_pending;

  // Select the Phase B tag alongside the index for timing.
  logic [ReorderBufferTagWidth-1:0] issue_mem_rob_tag;

  logic [IdxWidth-1:0] stored_issue_idx;
  logic [ReorderBufferTagWidth-1:0] stored_issue_rob_tag;
  logic [ReorderBufferTagWidth-1:0] update_issue_rob_tag;
  logic [DEPTH-1:0] issue_mem_onehot;
  logic update_scan_older_than_stored_scan;
  logic update_scan_issueable;
  logic update_scan_wins;

  // An arriving MMIO address may stage before ROB head. sq_check_is_mmio_q
  // blocks its SQ probe and memory issue until it reaches head.
  assign update_scan_issueable = update_scan_found;
  if (1'b1) begin : gen_coherent_scan_order
    // The merged scan picks the oldest entry in the union. If its winner
    // isn't the stored winner, it must be the update winner. If the same
    // entry wins both scans, use its stored address. At depth eight, three
    // groups of pairs fit in one LUT with both head flags and update valid.
    localparam int unsigned Groups = (DEPTH + 2) / 3;
    (* keep = "true" *) wire [Groups-1:0] update_groups;
    for (genvar g = 0; g < Groups; g++) begin : gen_group
      localparam int unsigned Base = 3 * g;
      localparam int unsigned Bits = DEPTH - Base < 3 ? DEPTH - Base : 3;
      assign update_groups[g] = |(merged_scan_onehot[Base+:Bits] & ~stored_scan_onehot[Base+:Bits]);
    end
    assign update_scan_older_than_stored_scan = |update_groups;
  end
`ifndef SYNTHESIS
  if (1'b1) begin : gen_coherent_scan_checks
    wire [DEPTH-1:0] reference_mem_onehot = head_mem_stored_found ? head_mem_stored_onehot :
        (i_addr_update.valid && head_mem_update_found) ? head_mem_update_onehot :
        update_scan_wins ? update_scan_onehot : stored_scan_found ? stored_scan_onehot : '0;
    wire [IdxWidth-1:0] reference_mem_idx = head_mem_stored_found ? head_mem_stored_idx :
        (i_addr_update.valid && head_mem_update_found) ? head_mem_update_idx :
        update_scan_wins ? update_scan_idx : stored_scan_found ? stored_scan_idx : '0;
    wire [ReorderBufferTagWidth-1:0] reference_mem_tag;
    assign reference_mem_tag = head_mem_stored_found ? stored_issue_rob_tag :
        (i_addr_update.valid && head_mem_update_found) ? update_issue_rob_tag :
        update_scan_wins ? update_scan_rob_tag : stored_scan_found ? stored_scan_rob_tag : '0;
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_issue_mask_exact : assert (issue_mem_onehot == reference_mem_onehot);
      p_issue_idx_exact : assert (issue_mem_idx == reference_mem_idx);
      p_issue_tag_exact : assert (issue_mem_rob_tag == reference_mem_tag);
      p_scan_order_exact : assert (update_scan_older_than_stored_scan ==
          (update_scan_issueable && (!stored_scan_found || (update_scan_pos < stored_scan_pos))));
      p_issue_found_exact : assert (issue_mem_found ==
          (head_mem_stored_found || (i_addr_update.valid && head_mem_update_found) ||
           update_scan_wins || stored_scan_found));
    end
  end
`endif
  assign update_scan_wins = i_addr_update.valid && update_scan_older_than_stored_scan;

  wire [DEPTH-1:0] coherent_age_mask =
      i_addr_update.valid ? merged_scan_onehot : stored_scan_onehot;
  logic [IdxWidth-1:0] coherent_age_idx;
  logic [ReorderBufferTagWidth-1:0] coherent_age_tag;
  always_comb begin
    coherent_age_idx = '0;
    coherent_age_tag = '0;
    for (int entry = 0; entry < DEPTH; entry++) begin
      coherent_age_idx |= {IdxWidth{coherent_age_mask[entry]}} & IdxWidth'(entry);
      coherent_age_tag |= {ReorderBufferTagWidth{coherent_age_mask[entry]}} & lq_rob_tag[entry];
    end
  end

  // Phase B: prefer an eligible ROB-head load, then age order. Select stored
  // and arriving-address candidates separately for address RAM timing.
  always_comb begin
    stored_issue_idx      = head_mem_stored_found ? head_mem_stored_idx : stored_scan_idx;
    stored_issue_rob_tag  = head_mem_stored_found ? head_mem_stored_rob_tag : stored_scan_rob_tag;

    update_issue_rob_tag  = head_mem_update_found ? head_mem_update_rob_tag : update_scan_rob_tag;

    issue_mem_found       = 1'b0;
    issue_mem_idx         = '0;
    issue_mem_stored_idx  = stored_issue_idx;
    issue_mem_from_update = 1'b0;
    issue_mem_rob_tag     = '0;
    issue_mem_onehot      = '0;

    if (head_mem_stored_found) begin
      issue_mem_found   = 1'b1;
      issue_mem_idx     = head_mem_stored_idx;
      issue_mem_rob_tag = stored_issue_rob_tag;
      // Preserve the selector's one-hot identity for timing.
      issue_mem_onehot  = head_mem_stored_onehot;
    end else if (i_addr_update.valid && head_mem_update_found) begin
      issue_mem_found       = 1'b1;
      issue_mem_idx         = head_mem_update_idx;
      issue_mem_from_update = 1'b1;
      issue_mem_rob_tag     = update_issue_rob_tag;
      issue_mem_onehot      = head_mem_update_onehot;
    end else if (update_scan_wins) begin
      issue_mem_found       = 1'b1;
      issue_mem_idx         = update_scan_idx;
      issue_mem_from_update = 1'b1;
      issue_mem_rob_tag     = update_scan_rob_tag;
      issue_mem_onehot      = update_scan_onehot;
    end else if (stored_scan_found) begin
      issue_mem_found   = 1'b1;
      issue_mem_idx     = stored_scan_idx;
      issue_mem_rob_tag = stored_scan_rob_tag;
      issue_mem_onehot  = stored_scan_onehot;
    end
    begin
      issue_mem_found = head_mem_stored_found || stored_scan_found ||
          (i_addr_update.valid && (head_mem_update_found || update_scan_found));
      issue_mem_onehot = head_mem_stored_found ? head_mem_stored_onehot :
          (i_addr_update.valid && head_mem_update_found) ? head_mem_update_onehot :
          i_addr_update.valid ? merged_scan_onehot : stored_scan_onehot;
      issue_mem_idx = head_mem_stored_found ? head_mem_stored_idx :
          (i_addr_update.valid && head_mem_update_found) ? head_mem_update_idx : coherent_age_idx;
      issue_mem_rob_tag = head_mem_stored_found ? head_mem_stored_rob_tag :
          (i_addr_update.valid && head_mem_update_found) ?
              head_mem_update_rob_tag : coherent_age_tag;
    end
  end

  // ===========================================================================
  // SQ Disambiguation Interface (combinational)
  // ===========================================================================

  assign sq_check_entry_valid = sq_check_pending;
  assign o_mem_addr_valid = sq_check_entry_valid;

  // MMIO loads may probe the SQ once they reach the ROB head, even while an
  // older committed store is still draining. The probe and LQ-to-router
  // handoff are side-effect-free; the router parks the request until
  // i_sq_committed_empty permits the irreversible device read.
  //
  // An AMO or LR leaves only at the ROB head once no committed store is left
  // to write. A store older than an LR, to the other word of its dword, does
  // not overlap the LR, so without the wait it could write after the LR's
  // response, and its write-launch snoop would cancel the reservation.
  (* keep = "true" *) logic sector_hold_lo, sector_hold_hi;
  assign coherent_local_hold = i_coherent_cut_hold || coherent_park_hold;
  // Address faults complete without arming atomic ownership.
  logic sq_check_fault_eligible;
  assign sq_check_fault_eligible = sq_check_entry_valid &&
      (!(sq_check_is_lr_q || sq_check_is_amo_q)
       || (sq_check_rob_tag_q == i_rob_head_tag && i_sq_committed_empty)) &&
      (!sq_check_is_mmio_q || (sq_check_rob_tag_q == i_rob_head_tag)) &&
      !coh_launch_hold_q && !(coh_staged_amo_lr && (i_coh_admit_pulse || !coh_hold_valid_q)) &&
      !(coherent_local_hold);
  logic sq_check_is_cached_region;
  assign sq_check_entry_issueable = sq_check_fault_eligible &&
      !(sq_check_is_amo_q && sq_check_is_cached_region &&
        !i_coherent_atomic_protected);

  // Check the addressed word in every matching holder. LR, AMO and MMIO
  // already block on a sector hit. Separately check both words together,
  // then qualify each group of four pair hits with the staged load size.
  // The size comparison stays out of the per-holder logic. Both checks
  // use live masks so a store combine can still block the load.
  (* keep = "true" *) wire sector_only;
  // RVY: a capability load reads its whole 16-byte granule and its tag, so
  // any buffered store in its sector holds it, as for LR and AMO.
  assign sector_only = sq_check_is_lr_q || sq_check_is_amo_q || sq_check_is_mmio_q ||
      (riscv_pkg::RVY && sq_check_is_cap_q);
  wire use_pair = sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE;
  (* keep = "true" *) wire misaligned_hold_lo;
  assign misaligned_hold_lo = coherent_staged_misaligned && |i_coherent_block_valid[3:0];
  (* keep = "true" *) wire misaligned_hold_hi;
  assign misaligned_hold_hi = coherent_staged_misaligned && |i_coherent_block_valid[7:4];
  logic [7:0] holder_match;
  (* keep = "true" *) logic [7:0] sector_hits, mask_lo, mask_hi, holder_word, holder_pair;
  for (genvar h = 0; h < 8; h++) begin : gen_holder_overlap
    wire [7:0] hmask = i_coherent_block_word_mask[h];
    wire [3:0] hmask_even = {hmask[6], hmask[4], hmask[2], hmask[0]};
    wire [3:0] hmask_odd = {hmask[7], hmask[5], hmask[3], hmask[1]};
    assign sector_hits[h] = i_coherent_block_valid[h] && holder_match[h];
    assign mask_lo[h] = hmask_even[sq_check_addr_q[4:3]];
    assign mask_hi[h] = hmask_odd[sq_check_addr_q[4:3]];
    assign holder_word[h] = sector_hits[h] &&
        (sector_only || (sq_check_addr_q[2] ? mask_hi[h] : mask_lo[h]));
    assign holder_pair[h] = sector_hits[h] && (mask_lo[h] || mask_hi[h]);
  end
  // L0 installs a full dword. A bypass may return an old neighboring word,
  // so suppress the fill for any same-sector bypass, even if the holder
  // drains before the response. The load itself still completes normally.
  wire fill_conflict = |sector_hits;
  logic atomic_edge_hold;
  // A doubleword also waits for a conflict on its neighboring word.
  assign sector_hold_lo = (|holder_word[3:0]) || (use_pair && (|holder_pair[3:0])) ||
      misaligned_hold_lo || atomic_edge_hold;
  assign sector_hold_hi = (|holder_word[7:4]) || (use_pair && (|holder_pair[7:4])) ||
      misaligned_hold_hi;
  assign coherent_sector_hold = sector_hold_lo || sector_hold_hi;
  // Registered same-sector matches (REGISTERED_SECTOR_MATCH): each entry's
  // sector above the 32-byte offset and below PhysAddrBits.
  localparam int unsigned SectorMsb = riscv_pkg::PhysAddrBits - 1;
  localparam int unsigned SectorBits = SectorMsb - 4;
  logic [DEPTH-1:0][SectorBits-1:0] entry_sector;
  logic [DEPTH-1:0] entry_high_zero;
  logic [DEPTH-1:0][7:0] entry_holder_match_q;
  logic [DEPTH-1:0] entry_push_match_q;
  // Each entry's next registered matches, and the staged load's own copy of
  // its entry's matches, registered beside sq_check_idx from the next matches
  // of the index it takes (formed below the staging capture), so the hold
  // reads registers instead of a select by the index.
  logic [DEPTH-1:0][7:0] entry_holder_match_d;
  logic [DEPTH-1:0] entry_push_match_d;
  // Stored and updated matches meet only at the staged-copy selectors.
  logic [DEPTH-1:0][8:0] staged_stored_matches;
  logic [8:0] staged_updated_match;
  logic [7:0] staged_holder_match_q;
  logic staged_push_match_q;
  logic [7:0] holder_valid_prev_q;
  logic push_prev_q, atomic_prev_q;
  if (REGISTERED_SECTOR_MATCH) begin : gen_registered_sector_match
    // Each entry's sector and its match against every holder are registered,
    // from the entry's next address and the holders' current addresses, so
    // the staged load's hold reads registers by its index. A record that turns
    // valid as a store is pushed takes the pushed line, which is matched
    // instead; holder zero holds every staged load in the cycle an atomic
    // starts or ends.
    // The address update's own comparisons, shared by the entries. The write
    // enable, which follows the update's flush qualification, arrives late, so
    // it only selects between these and each entry's stored comparisons.
    wire update_high_zero = i_addr_update.address[XLEN-1:SectorMsb+1] == '0;
    wire [SectorBits-1:0] update_sector = i_addr_update.address[SectorMsb:5];
    logic [7:0] update_holder_match;
    always_comb
      for (int holder = 0; holder < 8; holder++)
        update_holder_match[holder] = update_high_zero &&
            i_coherent_block_addr[holder][XLEN-1:SectorMsb+1] == '0 &&
            update_sector == i_coherent_block_addr[holder][SectorMsb:5];
    wire update_push_match = update_high_zero &&
        update_sector == i_coherent_store_push_addr[SectorMsb:5];
    assign staged_updated_match = {update_push_match, update_holder_match};
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      logic [SectorBits-1:0] sector_q;
      logic high_zero_q;
      logic [7:0] holder_match_q, stored_holder_match;
      logic push_match_q;
      wire write = lq_addr_update_we && lq_addr_update_idx == IdxWidth'(entry);
      always_comb
        for (int holder = 0; holder < 8; holder++)
          stored_holder_match[holder] = high_zero_q &&
              i_coherent_block_addr[holder][XLEN-1:SectorMsb+1] == '0 &&
              sector_q == i_coherent_block_addr[holder][SectorMsb:5];
      wire stored_push_match = high_zero_q && sector_q == i_coherent_store_push_addr[SectorMsb:5];
      always_ff @(posedge i_clk) begin
        if (write) begin
          sector_q <= update_sector;
          high_zero_q <= update_high_zero;
        end
        holder_match_q <= entry_holder_match_d[entry];
        // The push itself arrives late; the hold applies it from push_prev_q.
        push_match_q <= entry_push_match_d[entry];
      end
      assign staged_stored_matches[entry] = {stored_push_match, stored_holder_match};
      assign entry_holder_match_d[entry] = write ? update_holder_match : stored_holder_match;
      assign entry_push_match_d[entry] = write ? update_push_match : stored_push_match;
      assign entry_sector[entry] = sector_q;
      assign entry_high_zero[entry] = high_zero_q;
      assign entry_holder_match_q[entry] = holder_match_q;
      assign entry_push_match_q[entry] = push_match_q;
    end
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        holder_valid_prev_q <= '0;
        push_prev_q <= 1'b0;
        atomic_prev_q <= 1'b0;
      end else begin
        holder_valid_prev_q <= i_coherent_block_valid;
        push_prev_q <= i_coherent_store_push;
        atomic_prev_q <= i_coherent_atomic_live;
      end
    end
    wire atomic_edge = i_coherent_atomic_live != atomic_prev_q;
    for (genvar h = 0; h < 8; h++) begin : gen_holder_match
      assign holder_match[h] = (push_prev_q && !holder_valid_prev_q[h]) ?
          staged_push_match_q : staged_holder_match_q[h];
    end
    assign atomic_edge_hold = i_coherent_block_valid[0] && atomic_edge;
`ifdef FORMAL
`ifndef SYNTHESIS
    // Mirror the L1D holder-update protocol for standalone REGISTERED_SECTOR_MATCH
    // proofs: physical addresses stay within PhysAddrBits, an active holder keeps
    // its sector, and a newly active non-atomic holder takes the previous cycle's
    // pushed sector.
    logic [8*XLEN-1:0] f_holder_addr_prev_q;
    logic [XLEN-1:0] f_push_addr_prev_q;
    always_ff @(posedge i_clk) begin
      f_holder_addr_prev_q <= i_coherent_block_addr;
      f_push_addr_prev_q   <= i_coherent_store_push_addr;
    end
    always_comb begin
      if (i_rst_n) begin
        assume (i_coherent_store_push_addr[XLEN-1:SectorMsb+1] == '0);
        for (int h = 0; h < 8; h++) begin
          assume (i_coherent_block_addr[h][XLEN-1:SectorMsb+1] == '0);
          if (i_coherent_block_valid[h] && !((h == 0) && atomic_edge)) begin
            if (holder_valid_prev_q[h])
              assume (i_coherent_block_addr[h][SectorMsb:5] ==
                      f_holder_addr_prev_q[h*XLEN+5+:SectorBits]);
            else
              assume (push_prev_q &&
                      (i_coherent_block_addr[h][SectorMsb:5] == f_push_addr_prev_q[SectorMsb:5]));
          end
        end
      end
    end
`endif
`endif
    // The registered match is exact for a staged load under the L1D's
    // holders, apart from the cycle an atomic starts or ends, where it holds
    // instead. Simulation and formal reads check it; a composed proof that
    // reads this file for synthesis defines LQ_SECTOR_MATCH_PROOF to keep it.
    // Simulation checks start after local reset, because a random-start run
    // begins with arbitrary entry and staging registers.
`ifdef LQ_SECTOR_MATCH_PROOF
`define LQ_SECTOR_MATCH_CHECKS
`elsif SYNTHESIS
`else
`define LQ_SECTOR_MATCH_CHECKS
`endif
`ifdef LQ_SECTOR_MATCH_CHECKS
    // Independent decode from the staged address and size. Include either
    // word of an aligned doubleword and every holder for a split access.
    logic reference_sector_hold, reference_fill_conflict;
    always_comb begin
      reference_sector_hold = is_load_misaligned(sq_check_size_q, sq_check_addr_q) &&
          |i_coherent_block_valid;
      reference_fill_conflict = 1'b0;
      for (int h = 0; h < 8; h++) begin
        if (i_coherent_block_valid[h] &&
            sq_check_addr_q[XLEN-1:5] == i_coherent_block_addr[h][XLEN-1:5]) begin
          reference_fill_conflict = 1'b1;
          reference_sector_hold |= sq_check_is_lr_q || sq_check_is_amo_q || sq_check_is_mmio_q ||
              (riscv_pkg::RVY && staged_is_cap) ||
              i_coherent_block_word_mask[h][sq_check_addr_q[4:2]] ||
              (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE &&
               i_coherent_block_word_mask[h][{sq_check_addr_q[4:3], 1'b1}]);
        end
      end
    end
`ifdef FORMAL
`ifdef COHERENT_LQ_LOCAL_PROOF
    // Pure reset history (independent of data values): after the first
    // hardware reset edge (reset_seen_q), every entry's registered holder/push
    // matches, entry sector/high bits, and staged address are inductively
    // proved against address_store under COHERENT_LQ_REG_SECTOR_PROOF.
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
    // Pick any requested byte and any holder. The store-buffer proof
    // ties the selected word bit to the actual four byte enables. Derive
    // the byte address independently of both load_words and alignment.
    (* anyconst *) logic [2:0] f_load_byte, f_store_holder;
    wire [XLEN-1:0] f_byte_addr = sq_check_addr_q + XLEN'(f_load_byte);
    wire f_byte_overlap = {1'b0, f_load_byte} < (4'd1 << sq_check_size_q) &&
        i_coherent_block_valid[f_store_holder] &&
        f_byte_addr[XLEN-1:5] == i_coherent_block_addr[f_store_holder][XLEN-1:5] &&
        i_coherent_block_word_mask[f_store_holder][f_byte_addr[4:2]];
    always_comb begin
      if (reset_seen_q && i_rst_n && sq_check_entry_valid && f_byte_overlap)
        p_any_byte_held : assert (coherent_sector_hold);
    end
    // Mirror the MEM_RS pre-issue look-ahead, unique ROB-tag, and memory-
    // response contracts from the standalone load_queue environment (its
    // structural constraints, in the formal section below) so registered-
    // sector address correspondence closes inductively without any
    // data-dependent enable flag.
    logic [ReorderBufferTagWidth-1:0] f_reg_pre_tag_q;
    logic f_reg_pre_needs_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush_all) begin
        f_reg_pre_tag_q   <= '0;
        f_reg_pre_needs_q <= 1'b0;
      end else begin
        f_reg_pre_tag_q   <= i_pre_issue_rob_tag;
        f_reg_pre_needs_q <= i_pre_issue_needs_lq;
      end
    end
    always_comb begin
      if (i_rst_n) begin
        if (i_addr_update.valid) begin
          assume (f_reg_pre_needs_q);
          assume (i_addr_update.rob_tag == f_reg_pre_tag_q);
        end
        if (i_pre_issue_needs_lq) begin
          if (i_addr_update.valid) assume (i_pre_issue_rob_tag != i_addr_update.rob_tag);
          if (slot1_alloc_en) assume (i_pre_issue_rob_tag != i_alloc.rob_tag);
          if (slot2_alloc_en) assume (i_pre_issue_rob_tag != i_alloc_2.rob_tag);
        end
        for (int i = 0; i < DEPTH; i++) begin
          if (slot1_alloc_en) assume (!lq_valid[i] || (lq_rob_tag[i] != i_alloc.rob_tag));
          if (slot2_alloc_en) assume (!lq_valid[i] || (lq_rob_tag[i] != i_alloc_2.rob_tag));
          for (int j = i + 1; j < DEPTH; j++) begin
            assume (!lq_valid[i] || !lq_valid[j] || (lq_rob_tag[i] != lq_rob_tag[j]));
          end
        end
        if (i_alloc.valid && i_alloc_2.valid) assume (i_alloc.rob_tag != i_alloc_2.rob_tag);
        assume (!i_sq_forward.can_forward || i_sq_forward.match);
        if (i_mem_read_valid) begin
          if (i_mem_read_is_cached) assume (cs_valid[i_mem_read_id]);
          else assume (mem_outstanding || drop_mem_response_pending);
        end
        // An AMO enters AMO_WRITE_ACTIVE only after launching at the ROB head;
        // partial branch flushes never squash the non-speculative ROB head.
        if (amo_state == AMO_WRITE_ACTIVE && lq_valid[amo_entry_idx]) begin
          assume (!(i_flush_en && (flush_all_entries ||
                    is_younger(lq_rob_tag[amo_entry_idx], i_flush_tag, i_rob_head_tag))));
        end
      end
    end
`endif
    logic f_reg_sec_entries_ok;
    always_comb begin
      f_reg_sec_entries_ok = 1'b1;
      if (reset_seen_q) begin
        f_reg_sec_entries_ok &= (staged_holder_match_q == entry_holder_match_q[sq_check_idx]) &&
            (staged_push_match_q == entry_push_match_q[sq_check_idx]);
      end
      for (int e = 0; e < DEPTH; e++) begin
        if (reset_seen_q) begin
          for (int h = 0; h < 8; h++) begin
            f_reg_sec_entries_ok &= (entry_holder_match_q[e][h] ==
                (entry_high_zero[e] &&
                 (f_holder_addr_prev_q[h*XLEN+SectorMsb+1+:XLEN-SectorMsb-1] == '0) &&
                 (entry_sector[e] == f_holder_addr_prev_q[h*XLEN+5+:SectorBits])));
          end
          f_reg_sec_entries_ok &= (entry_push_match_q[e] ==
              (entry_high_zero[e] && (entry_sector[e] == f_push_addr_prev_q[SectorMsb:5])));
        end
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
        if (reset_seen_q && i_rst_n && lq_valid[e] && lq_addr_valid[e]) begin
          f_reg_sec_entries_ok &=
              (entry_sector[e] == f_addr_store_sector_flat[e*SectorBits+:SectorBits]) &&
              (entry_high_zero[e] == f_addr_store_high_zero[e]);
        end
        if (reset_seen_q && i_rst_n && lq_valid[e] && addr_update_pre_match_q[e]) begin
          f_reg_sec_entries_ok &=
              !lq_addr_valid[e] && f_reg_pre_needs_q && (lq_rob_tag[e] == f_reg_pre_tag_q);
        end
`endif
      end
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
      if (reset_seen_q && i_rst_n) begin
        f_reg_sec_entries_ok &= (sq_check_pending_copy == {3{sq_check_pending}});
        f_reg_sec_entries_ok &= (sq_check_in_flight_mask ==
            (sq_check_pending ? (DEPTH'(1) << sq_check_idx) : '0));
        f_reg_sec_entries_ok &= $onehot0(rob_head_match_q);
        f_reg_sec_entries_ok &= (!(&cs_valid) || cached_launch_hold_q);
        f_reg_sec_entries_ok &= ((amo_state == AMO_IDLE) || (amo_state == AMO_COMPUTE) ||
            (amo_state == AMO_WRITE_ACTIVE));
      end
      if (reset_seen_q && i_rst_n && sq_check_entry_valid) begin
        f_reg_sec_entries_ok &= lq_valid[sq_check_idx] && lq_addr_valid[sq_check_idx] &&
            (sq_check_rob_tag_q == lq_rob_tag[sq_check_idx]) &&
            (sq_check_is_cached_region == is_cached_addr(sq_check_addr_q)) &&
            (coherent_staged_misaligned == is_load_misaligned(sq_check_size_q, sq_check_addr_q)) &&
            !lq_data_valid[sq_check_idx] &&
            (probe_launched_q ? (lq_issued[sq_check_idx] && !sq_check_is_amo_q)
                              : !lq_issued[sq_check_idx]);
      end
      if (reset_seen_q && i_rst_n && mem_outstanding) begin
        f_reg_sec_entries_ok &= lq_valid[fast_idx] && lq_issued[fast_idx] &&
            !lq_data_valid[fast_idx] && (fast_rob_tag == lq_rob_tag[fast_idx]) &&
            (!sq_check_entry_valid || (fast_idx != sq_check_idx));
      end
      if (reset_seen_q && i_rst_n && (amo_state != AMO_IDLE)) begin
        f_reg_sec_entries_ok &= lq_valid[amo_entry_idx] && lq_issued[amo_entry_idx] &&
            !lq_data_valid[amo_entry_idx] &&
            (!sq_check_entry_valid || (amo_entry_idx != sq_check_idx)) &&
            (!mem_outstanding || (amo_entry_idx != fast_idx));
      end
      if (reset_seen_q && i_rst_n) begin
        for (int sl = 0; sl < int'(CachedSlots); sl++) begin
          if (cs_valid[sl] && !cs_drop[sl]) begin
            f_reg_sec_entries_ok &= lq_valid[cs_idx[sl]] && lq_issued[cs_idx[sl]] &&
                !lq_data_valid[cs_idx[sl]] && (cs_rob_tag[sl] == lq_rob_tag[cs_idx[sl]]) &&
                (!mem_outstanding || (cs_idx[sl] != fast_idx)) &&
                ((amo_state == AMO_IDLE) || (cs_idx[sl] != amo_entry_idx)) &&
                (!sq_check_entry_valid || (cs_idx[sl] != sq_check_idx) ||
                 (probe_launched_q && cs_spec[sl]));
            for (int sl2 = sl + 1; sl2 < int'(CachedSlots); sl2++) begin
              if (cs_valid[sl2] && !cs_drop[sl2]) begin
                f_reg_sec_entries_ok &= (cs_idx[sl] != cs_idx[sl2]);
              end
            end
          end
          if (cs_spec[sl]) begin
            f_reg_sec_entries_ok &= probe_launched_q && cs_valid[sl] && !cs_drop[sl] &&
                (cs_idx[sl] == sq_check_idx);
          end
        end
        if (probe_launched_q) begin
          f_reg_sec_entries_ok &= sq_check_entry_valid && sq_check_phase2 &&
              lq_valid[sq_check_idx] && lq_issued[sq_check_idx] && $onehot(cs_spec);
        end
      end
`endif
    end
    always_comb begin
      p_reg_sec_entries_exact : assert (f_reg_sec_entries_ok);
    end
    wire sector_reset_seen_q = reset_seen_q;
`else
    wire sector_reset_seen_q = 1'b1;
`endif
    always_comb
`else
    logic sector_reset_seen_q = 1'b0;
    always_ff @(posedge i_clk) if (!i_rst_n) sector_reset_seen_q <= 1'b1;
    always @(posedge i_clk)
`endif
    if (sector_reset_seen_q && i_rst_n && sq_check_entry_valid) begin
      p_sector_entry_address :
      assert (entry_sector[sq_check_idx] == sq_check_addr_q[SectorMsb:5] &&
              entry_high_zero[sq_check_idx] == (sq_check_addr_q[XLEN-1:SectorMsb+1] == '0));
      p_staged_sector_copy :
      assert (staged_holder_match_q == entry_holder_match_q[sq_check_idx] &&
              staged_push_match_q == entry_push_match_q[sq_check_idx]);
      p_sector_hold_covers : assert (coherent_sector_hold || !reference_sector_hold);
      if (!atomic_edge)
        p_sector_hold_exact : assert (coherent_sector_hold == reference_sector_hold &&
            fill_conflict == reference_fill_conflict);
    end
`ifdef FORMAL
`ifdef COHERENT_LQ_LOCAL_PROOF
    always_ff @(posedge i_clk) begin
      if (reset_seen_q && sector_reset_seen_q && i_rst_n && sq_check_entry_valid) begin
`ifdef LQ_HOLDER_WITNESS
        // An outgoing holder and a different incoming holder in one edge.
        c_witness_turnover :
        cover (!atomic_edge && push_prev_q && |(holder_valid_prev_q & ~i_coherent_block_valid) &&
               |(~holder_valid_prev_q & i_coherent_block_valid));
`endif
        c_lq_reg_sector_hold : cover (coherent_sector_hold && !atomic_edge);
        c_lq_reg_sector_atomic_edge : cover (atomic_edge);
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
        c_word_bypass :
        cover (!coherent_sector_hold && sector_hits[7] && |i_coherent_block_word_mask[7]);
`endif
      end
    end
`endif
`endif
`undef LQ_SECTOR_MATCH_CHECKS
`endif
  end else begin : gen_combinational_sector_match
    for (genvar h = 0; h < 8; h++) begin : gen_holder_match
      assign holder_match[h] = sq_check_addr_q[XLEN-1:5] == i_coherent_block_addr[h][XLEN-1:5];
    end
    assign atomic_edge_hold = 1'b0;
    assign entry_holder_match_d = '0;
    assign entry_push_match_d = '0;
    assign staged_stored_matches = '0;
    assign staged_updated_match = '0;
    logic unused_holder_protocol;
    assign unused_holder_protocol = ^{i_coherent_store_push_addr[4:0],
                                      i_coherent_atomic_live};
  end
  logic sq_check_pma_ok;
  // Address faults are independent of the cut and same-sector holds.
  assign coherent_address_fault =
      riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) != riscv_pkg::DFAULT_NONE ||
      !sq_check_pma_ok ||
      (i_trap_misaligned_accesses && coherent_staged_misaligned);
  // Only this hart pushes these records. The checked L0 strobes identify
  // a plain cached write on the push edge. A zero (including its twin),
  // atomic or unclassified push disables the shortcut until the set empties.
  // A combine is a push too. No slot age, pointer or byte data is needed.
  if (CACHED_TIER_EN && CACHE_NORMAL_MEMORY && STORE_STRB_PMA_CHECKED) begin : gen_local_store
    if (riscv_pkg::MemDataBits != 64 || riscv_pkg::MemStrbBits != 8)
      $error("Recheck local store coverage for wider memory operands");
    logic ordinary_q;
    wire plain_push = i_cache_invalidate_valid && !i_cache_invalidate_block &&
        |i_cache_store_strb && !i_coherent_cut_hold;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_coherent_atomic_live) ordinary_q <= 1'b0;
      else if (i_coherent_store_push)
        ordinary_q <= plain_push && (ordinary_q || !(|i_coherent_block_valid));
      else if (!(|i_coherent_block_valid)) ordinary_q <= 1'b0;
    end

    // Keep probing. Only phase 2 may consume a complete forward or
    // unmasked L0 hit. The unmodified sector hold still vetoes every read.
`ifdef FROST_RVY
    // The atomic write acknowledgement depends on the store drain.
    // Check every other reason for blocking a local result in parallel.
    (* keep = "true" *) wire local_before_amo;
    assign local_before_amo = ordinary_q && !i_coherent_atomic_live && sq_check_is_cached_region &&
        !coherent_staged_misaligned && !sector_only && !coherent_address_fault &&
        !i_coh_admit_pulse && !(|i_coh_block_valid) && !i_coh_inval_valid &&
        !vec_inval && !sc_inval_q && !(i_cache_invalidate_valid && i_cache_invalidate_block);
    assign coherent_park_hold = coherent_sector_hold && (!local_before_amo || amo_cache_inv);
`ifdef COHERENT_LQ_PARKED_PROOF
    wire local_ok = ordinary_q && !i_coherent_atomic_live && sq_check_is_cached_region &&
        !coherent_staged_misaligned && !sector_only && !coherent_address_fault &&
        !i_coh_admit_pulse && !(|i_coh_block_valid) && !i_coh_inval_valid &&
        !l0_inval2_valid && !(i_cache_invalidate_valid && i_cache_invalidate_block);
    always_comb
      p_parked_fault_sector_exact :
      assert (coherent_park_hold == (coherent_sector_hold && !local_ok));
`endif
`else
    wire local_ok = ordinary_q && !i_coherent_atomic_live && sq_check_is_cached_region &&
        !coherent_staged_misaligned && !sector_only && !coherent_address_fault &&
        !i_coh_admit_pulse && !(|i_coh_block_valid) && !i_coh_inval_valid &&
        !l0_inval2_valid && !(i_cache_invalidate_valid && i_cache_invalidate_block);
    assign coherent_park_hold = coherent_sector_hold && !local_ok;
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
    always @(posedge i_clk) if (sim_reset_seen_q && i_rst_n && sq_check_entry_valid &&
        coherent_sector_hold && !coherent_local_hold)
      p_store_qualified : assert (ordinary_q);
`endif
`endif
  end else begin : gen_park_all
    assign coherent_park_hold = coherent_sector_hold;
  end
  assign coherent_staged_at_head = sq_check_rob_tag_q == i_rob_head_tag;
  assign o_coherent_arm_valid = sq_check_entry_valid && sq_check_is_amo_q &&
      sq_check_is_cached_region && sq_check_rob_tag_q == i_rob_head_tag && i_sq_committed_empty &&
      !coherent_address_fault && !i_flush_all && !i_flush_en;
  assign o_coherent_arm_tag = sq_check_rob_tag_q;
  // Only PBMT=IO changes the replay policy for RAM. The shared MMIO bit
  // keeps both NC and IO uncached and head-only, and leaves with the request
  // to select its transfer attributes. The IO bit travels with the request
  // metadata and never gates issue, cache lookup or forwarding.
  assign o_coherent_read_kind = sq_check_pbmt_io_q ? riscv_pkg::LqReadDevice :
      sq_check_is_amo_q ? riscv_pkg::LqReadAmo :
      sq_check_is_lr_q ? riscv_pkg::LqReadLr : riscv_pkg::LqReadLoad;
  assign o_mem_read_is_mmio = sq_check_is_mmio_q;
  assign o_coherent_read_tag = sq_check_rob_tag_q;
  assign o_coherent_write_tag = lq_rob_tag[amo_entry_idx];

  // A departing staged load permits same-cycle capture of its replacement.
  // Keep this predicate aligned with sq_check_stage_clears below.
  logic sq_check_will_clear;
  logic cache_hit_fast_path;
  wire  l0_lookup_busy = i_mem_bus_busy && !i_l0_hit_allowed;
  logic sq_do_forward;
  logic launch_mem_issue;
  logic older_amo_write_pending;
  logic sq_check_misaligned;
  logic misalign_bypass_fire;
  // PMA faults use the staged fault path and block hits, forwarding, and
  // launches regardless of i_trap_misaligned_accesses. Access faults outrank
  // misalignment (either priority is allowed by the privileged spec). AMOs
  // use store/AMO causes. The atomic map excludes device addresses for LR/AMO.
  logic sq_check_pma_fault;
  // A parked translation fault outranks PMA and alignment checks: the saved
  // address is a VA for xtval. Use the saved kind to select its cause.
  logic sq_check_parked_fault;
  assign sq_check_parked_fault = sq_check_fault_eligible &&
      (riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) != riscv_pkg::DFAULT_NONE);
  logic coherent_staged_normal;
  logic issue_mem_uses_addr_update;
  logic [IdxWidth-1:0] update_issue_payload_idx;
  (* max_fanout = 32 *) logic sq_check_payload_en;
  // Give each address copy its own enable for fanout. Separate, identical
  // sq_check_pending_copy flops keep these enables distinct while preserving
  // capture/replace behavior.
  (* max_fanout = 32 *) logic sq_check_payload_en_b;
  (* max_fanout = 32 *) logic sq_check_payload_en_c;
  (* max_fanout = 32 *) logic sq_check_payload_en_d;
  if (1'b1) begin : gen_coherent_staged_class
    logic pma_ok_q, cached_q, misaligned_q, normal_q, pbmt_alias_q;
    // Classify each row before the two payload indices arrive.
    (* keep = "true" *) wire [DEPTH-1:0] atomic_by_entry;
    assign atomic_by_entry = lq_is_amo | lq_is_lr;
    wire stored_atomic = atomic_by_entry[issue_mem_stored_idx];
    (* keep = "true" *) wire update_atomic;
    assign update_atomic = atomic_by_entry[update_issue_payload_idx];
    (* keep = "true" *) wire stored_permission;
    assign stored_permission =
        stored_atomic ? coherent_stored_class[2] : coherent_stored_class[1];
    // The arriving address's range checks come last. Atomic permission is
    // memory permission, the uncached or cached-DDR range, and data permission
    // adds the device range (pma_atomic_ok, pma_data_ok), so the three kept
    // checks meet the early source select and atomic flag in one term.
    (* keep = "true" *) wire update_uncached_ok;
    assign update_uncached_ok = (riscv_pkg::PmaUncachedBytes != 0) &&
        ((i_addr_update.address - riscv_pkg::PmaUncachedBase) <= riscv_pkg::PmaUncachedBytes - 1);
    (* keep = "true" *) wire update_cached_ok;
    assign update_cached_ok = riscv_pkg::pma_cached_ok(i_addr_update.address);
    (* keep = "true" *) wire update_device_ok;
    assign update_device_ok = riscv_pkg::pma_device_ok(i_addr_update.address);
    (* keep = "true" *) wire selected_permission;
    assign selected_permission = issue_mem_uses_addr_update ?
        (update_uncached_ok || update_cached_ok || (!update_atomic && update_device_ok)) :
        stored_permission;
    wire [4:0] selected_class = issue_mem_uses_addr_update ?
        coherent_update_class : coherent_stored_class;
    (* keep = "true" *) wire stored_misaligned;
    assign stored_misaligned = is_load_misaligned(
        riscv_pkg::mem_size_e'(lq_size[issue_mem_stored_idx]), lq_address_issue_mem_rd);
    // The arriving address is common to every row. Check each size in
    // parallel with the scan so its late index selects just one bit.
    (* keep = "true" *) wire [DEPTH-1:0] update_misaligned_by_entry;
    for (genvar e = 0; e < DEPTH; e++) begin : gen_update_alignment
      assign update_misaligned_by_entry[e] = is_load_misaligned(
          riscv_pkg::mem_size_e'(lq_size[e]), i_addr_update.address);
    end
    wire update_misaligned = update_misaligned_by_entry[update_issue_payload_idx];
    wire selected_misaligned = issue_mem_uses_addr_update ?
        update_misaligned : stored_misaligned;
    always_ff @(posedge i_clk) begin
      if (sq_check_payload_en) begin
        pma_ok_q <= selected_permission;
        cached_q <= selected_class[0];
        normal_q <= selected_class[3];
        misaligned_q <= selected_misaligned;
        pbmt_alias_q <= selected_class[4];
      end
    end
    // PROBE_LAUNCH: the staged load may read memory during its probe when it
    // is an aligned, non-faulting ordinary load to cached memory. Every term
    // is already registered in the stage.
    assign probe_launch_ok = CACHED_TIER_EN && PROBE_LAUNCH && cached_q && pma_ok_q &&
        !misaligned_q && !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q &&
        (riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) == riscv_pkg::DFAULT_NONE);
    // Svpbmt: the uncached alias of DDR is outside the PMA map, so an
    // untranslated access there faults; the data MMU sends an NC or IO access
    // there only as an MMIO load, which this check then accepts (atomics
    // there keep their access fault).
    wire alias_ok = pbmt_alias_q && sq_check_is_mmio_q && !(sq_check_is_amo_q || sq_check_is_lr_q);
    // Reject missing DDR before an SQ forward or an L0 hit can satisfy
    // the load without ever reaching the memory port.
    assign sq_check_pma_ok = CACHED_TIER_EN ? (pma_ok_q || alias_ok) : (pma_ok_q && !cached_q);
    assign sq_check_is_cached_region = cached_q;
    assign coherent_staged_misaligned = misaligned_q;
    assign coherent_staged_normal = normal_q;
`ifndef SYNTHESIS
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_stage_class_choice_exact : assert (selected_permission ==
          ((sq_check_is_amo_next || sq_check_is_lr_next) ? selected_class[2] : selected_class[1]));
      p_update_range_split_exact : assert (
          (update_uncached_ok || update_cached_ok) == coherent_update_class[2] &&
          (update_uncached_ok || update_cached_ok || update_device_ok) == coherent_update_class[1]);
      p_stage_alignment_choice_exact : assert (selected_misaligned ==
          is_load_misaligned(sq_check_size_next, sq_check_addr_next));
    end
    logic payload_seen = 1'b0;
    logic pending_payload_seen = 1'b0;
    logic reset_seen = 1'b0;
    assign staged_payload_seen_q = payload_seen;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        reset_seen <= 1'b1;
        pending_payload_seen <= 1'b0;
      end else if (sq_check_payload_en) pending_payload_seen <= 1'b1;
      if (sq_check_payload_en) payload_seen <= 1'b1;
      if (reset_seen && i_rst_n && sq_check_pending)
        p_staged_payload_seen : assert (pending_payload_seen);
      if (sim_reset_seen_q && payload_seen) begin
        p_staged_pma_exact : assert (pma_ok_q ==
            ((sq_check_is_amo_q || sq_check_is_lr_q) ?
             riscv_pkg::pma_atomic_ok(sq_check_addr_q) : riscv_pkg::pma_data_ok(sq_check_addr_q)));
        p_staged_pbmt_alias_exact :
        assert (pbmt_alias_q == riscv_pkg::pma_pbmt_alias_ok(sq_check_addr_q));
        p_staged_cached_exact : assert (cached_q == is_cached_addr(sq_check_addr_q));
        p_staged_normal_exact : assert (normal_q ==
            riscv_pkg::pma_writethrough_ok(sq_check_addr_q));
        p_staged_cacheable_exact : assert (sq_check_cacheable ==
            (CACHE_UNCACHED_DATA || is_cached_addr(sq_check_addr_q) ||
             (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(sq_check_addr_q))));
        p_staged_misaligned_exact : assert (misaligned_q ==
            is_load_misaligned(sq_check_size_q, sq_check_addr_q));
      end
    end
`endif
  end
  assign sq_check_pma_fault = !sq_check_parked_fault &&
      sq_check_fault_eligible && !sq_check_pma_ok;
  // Precompute staged fault qualification ahead of the late coherence holds so
  // i_coherent_cut_hold crosses a single gate into sq_check_misaligned and
  // u_result_valid_prepare.
  (* keep = "true" *) logic sq_check_fault_pre_hold;
  assign sq_check_fault_pre_hold = sq_check_entry_valid &&
      (!(sq_check_is_lr_q || sq_check_is_amo_q)
       || (sq_check_rob_tag_q == i_rob_head_tag && i_sq_committed_empty)) &&
      (!sq_check_is_mmio_q || (sq_check_rob_tag_q == i_rob_head_tag)) &&
      !coh_launch_hold_q && !(coh_staged_amo_lr && (i_coh_admit_pulse || !coh_hold_valid_q)) &&
      coherent_address_fault;
  assign sq_check_misaligned = sq_check_fault_pre_hold &&
      !i_coherent_cut_hold && !coherent_sector_hold;
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk) if (sim_reset_seen_q) begin
`endif
    p_sq_check_misaligned_exact : assert (sq_check_misaligned ==
        (sq_check_parked_fault || sq_check_pma_fault ||
         (i_trap_misaligned_accesses && sq_check_fault_eligible && coherent_staged_misaligned)));
  end
`endif
  // older_amo_write_pending releases the staged entry: a load fenced behind
  // an older AMO that has not written would otherwise hold staging until the
  // AMO's write completes.  Released entries stay valid and unissued and
  // re-enter the scan after the AMO completes; once the AMO itself is
  // eligible it is at the ROB head, so head priority selects it.
  assign sq_check_will_clear = sq_check_pending &&
      (!sq_check_entry_valid || cache_hit_fast_path || sq_do_forward ||
       launch_mem_issue || probe_settle || misalign_bypass_fire || older_amo_write_pending ||
       coherent_park_hold);

  // Stored MMIO at ROB head is eligible in both scans; head priority wins.
  // The router enforces committed-store drain before device acceptance.
  //
  // Full flush needs no capture veto: it clears every LQ valid and SQ-check
  // control bit on the edge, hiding any payload write. Partial flush must veto
  // capture because it preserves older entries and their staged controls.
  logic sq_check_gate_early;
  // Preparing an address has no externally visible effect. SQ probe/capture,
  // L0 hits and memory handoff retain their independent bus-ownership gates.
  assign sq_check_gate_early = !drop_mem_response_pending &&
      (PREPARE_LOAD_WHILE_BUSY || !i_mem_bus_busy) && !i_flush_en;

  assign sq_check_capture = (!sq_check_pending || sq_check_will_clear) &&
      issue_mem_found && sq_check_gate_early;

  // Compare the staged tag with each entry before selection for timing.
  // issue_mem_onehot selects exactly one age result, or zero when no
  // candidate exists.
  always_comb begin
    for (int i = 0; i < DEPTH; i++) begin
      staged_younger_than_entry[i] = is_younger(sq_check_rob_tag_q, lq_rob_tag[i], i_rob_head_tag);
    end
  end
  logic staged_younger_than_candidate;
  assign staged_younger_than_candidate = |(staged_younger_than_entry & issue_mem_onehot);
`ifndef SYNTHESIS
  // The selector reads the head entry's staged age from this direct
  // comparison; the head match is at most one-hot.
  always @(posedge i_clk)
    if (reset_seen_q && i_rst_n && |rob_head_match_q)
      assert (staged_younger_than_head == |(staged_younger_than_entry & rob_head_match_q));
`endif

  // Precompute replacement with and without an address update for timing.
  // The first entry in the union is the earlier scan winner. Preserve head
  // priority, then select with address valid. A zero winner means no candidate;
  // sq_check_entry_valid equals sq_check_pending.
  logic replace_stored_head, replace_update_head, replace_stored_scan, replace_merged_scan;
  logic replace_without_update, replace_with_update;
  assign replace_stored_head = |(staged_younger_than_entry & head_mem_stored_onehot);
  assign replace_update_head = |(staged_younger_than_entry & head_mem_update_onehot);
  assign replace_stored_scan = |(staged_younger_than_entry & stored_scan_onehot);
  assign replace_merged_scan = |(staged_younger_than_entry & merged_scan_onehot);
  assign replace_without_update = head_mem_stored_found ? replace_stored_head : replace_stored_scan;
  assign replace_with_update = head_mem_stored_found ? replace_stored_head :
      (head_mem_update_found ? replace_update_head : replace_merged_scan);
  assign sq_check_replace = sq_check_pending && sq_check_gate_early &&
      (i_addr_update.valid ? replace_with_update : replace_without_update);
  wire coherent_stage_replace;
  // Replacement takes the head age when a head entry is a candidate and the
  // scan winner's age groups otherwise. Each drain state has a choice
  // with the new address and one without it. Keep the age groups within
  // two gates of the capture decision in the eight-entry queue.
  if (1'b1) begin : gen_coherent_replace_gate
    (* keep = "true" *) wire replace_allowed;
    assign replace_allowed = sq_check_pending && sq_check_gate_early;
`ifdef FROST_RVY
    // The authority check can hold the address update. Choose head or
    // scan for each case first, so the update selects only the final
    // result. Three groups, the head test, head age and drain state fit
    // in one LUT per case in the eight-entry queue. KEEP asks synthesis to
    // treat drain state as one input.
    (* keep = "true" *) wire [1:0] drain_state;
    (* keep = "true" *) wire [1:0] with_update, without_update;
    for (genvar drained = 0; drained < 2; drained++) begin : gen_drained
      assign drain_state[drained] = i_sq_committed_empty == 1'(drained);
      assign with_update[drained] = drain_state[drained] &&
          (coherent_head_found[drained] ? staged_younger_than_head :
           |coherent_merged_older[drained]);
      assign without_update[drained] = drain_state[drained] &&
          (coherent_head_stored_found[drained] ? staged_younger_than_head :
           |coherent_stored_older[drained]);
    end
    (* keep = "true" *) wire stage_replace;
    assign stage_replace = replace_allowed &&
        (i_addr_update.valid ? (|with_update) : (|without_update));
`ifdef COHERENT_LQ_PARKED_PROOF
    // Compare against the selector's choice for the live drain state.
    wire head = i_addr_update.valid ? coherent_head_found[i_sq_committed_empty] :
        coherent_head_stored_found[i_sq_committed_empty];
    wire older = i_addr_update.valid ? |coherent_merged_older[i_sq_committed_empty] :
        |coherent_stored_older[i_sq_committed_empty];
    always_comb
      p_parked_fault_replace_exact :
      assert (stage_replace == (sq_check_pending && sq_check_gate_early &&
          (head ? staged_younger_than_head : older)));
`endif
`else
    (* keep = "true" *) wire [1:0] scan_with_en, scan_without_en;
    (* keep = "true" *) wire [1:0] scan_with_term, scan_without_term;
    (* keep = "true" *) wire head_term;
    for (genvar drained = 0; drained < 2; drained++) begin : gen_drained
      assign scan_with_en[drained] = replace_allowed && i_addr_update.valid &&
          (i_sq_committed_empty == 1'(drained)) && !coherent_head_found[drained];
      assign scan_without_en[drained] = replace_allowed && !i_addr_update.valid &&
          (i_sq_committed_empty == 1'(drained)) && !coherent_head_stored_found[drained];
      assign scan_with_term[drained] =
          scan_with_en[drained] && (|coherent_merged_older[drained]);
      assign scan_without_term[drained] =
          scan_without_en[drained] && (|coherent_stored_older[drained]);
    end
    assign head_term = replace_allowed && staged_younger_than_head && (i_addr_update.valid ?
        coherent_head_found[i_sq_committed_empty] :
        coherent_head_stored_found[i_sq_committed_empty]);
    (* keep = "true" *) wire stage_replace;
    assign stage_replace =
        (|scan_with_term) || (|scan_without_term) || head_term;
`endif
    assign coherent_stage_replace = stage_replace;
  end
  wire [3:0] coherent_pending = {sq_check_pending_copy, sq_check_pending};
  logic coherent_stage_clear;
  wire [3:0][1:0] coherent_take_code;
  wire [1:0] coherent_clear_code;
  wire coherent_fault_take, coherent_fault_clear;
  if (1'b1) begin : gen_coherent_capture_choices
    // Encode held, miss and hit outcomes before the final capture choices.
    lq_capture_prepare #(
        .ENABLE_L0_FAST_PATH(ENABLE_L0_FAST_PATH),
        .ENABLE_SQ_FORWARD_FAST_PATH(ENABLE_SQ_FORWARD_FAST_PATH)
    ) u_prepare (
        .i_pending(coherent_pending),
        .i_phase2(sq_check_phase2),
        .i_no_older_store(sq_check_no_older_store_q),
        .i_is_lr(sq_check_is_lr_q),
        .i_is_amo(sq_check_is_amo_q),
        .i_is_mmio(sq_check_is_mmio_q),
        .i_cacheable(sq_check_cacheable),
        .i_at_head(coherent_staged_at_head),
        .i_admit(i_coh_admit_pulse),
        .i_hold_valid(coh_hold_valid_q),
        .i_sq_empty,
        .i_sq_committed_empty,
        .i_all_older_known(i_sq_all_older_addrs_known),
        .i_forward_match(i_sq_forward.match),
        .i_can_forward(i_sq_forward.can_forward),
        // A probe read can settle without a port unless a holder killed
        // it. Under a store, only a forward or permitted hit releases.
        .i_mem_busy(i_mem_bus_busy && (!probe_launched_q || coherent_sector_hold)),
        .i_l0_allowed(i_l0_hit_allowed),
        .i_cached_hold((cached_launch_hold_q && !probe_launched_q) || coherent_sector_hold),
        .i_flush_all,
        .i_flush_en,
        .i_address_fault(coherent_address_fault),
        .i_protected(coherent_release_protected),
        .i_cut_hold(i_coherent_cut_hold),
        .i_sector_hold(coherent_park_hold),
        .i_older_amo(older_amo_write_pending),
        .i_cdb_available(cdb_stage_slot_available),
        .i_issue_cdb_fire(issue_cdb_fire),
        .i_gate(sq_check_gate_early),
        .i_found(issue_mem_found),
        .o_take_code(coherent_take_code),
        .o_clear_code(coherent_clear_code),
        .o_fault_take(coherent_fault_take),
        .o_fault_clear(coherent_fault_clear)
    );
`ifdef FROST_RVY
    // A fault never uses the local store shortcut. The result bus
    // already checks the unrelaxed sector hold and all other permissions.
    // Reuse that decision so a drain cannot delay a fault's release.
    wire fault_take = sq_check_gate_early && issue_mem_found && misalign_bypass_fire;
`ifdef COHERENT_LQ_PARKED_PROOF
    always_comb
      p_parked_fault_take_exact :
      assert (fault_take == (coherent_fault_take && !resp_bypass_ok && !coh_launch_hold_q));
`endif
`endif
    for (genvar copy_index = 0; copy_index < 4; copy_index++) begin : gen_take
      lq_capture_select u_select (
          .i_code(coherent_take_code[copy_index]),
`ifdef FROST_RVY
          .i_fault(fault_take),
`else
          .i_fault(coherent_fault_take && !resp_bypass_ok && !coh_launch_hold_q),
`endif
          .i_hit(cache_lookup_hit),
          .i_hold(coh_launch_hold_q),
          .i_replace(coherent_stage_replace),
          .o_choice(coherent_stage_take[copy_index])
      );
    end
    lq_capture_select u_clear (
        .i_code(coherent_clear_code),
`ifdef FROST_RVY
        .i_fault(misalign_bypass_fire),
`else
        .i_fault(coherent_fault_clear && !resp_bypass_ok && !coh_launch_hold_q),
`endif
        .i_hit(cache_lookup_hit),
        .i_hold(coh_launch_hold_q),
        .i_replace(1'b0),
        .o_choice(coherent_stage_clear)
    );
  end

  // The selector's head term relies on the head match being at most one-hot,
  // so these equalities are checked where it is. Formal proves the one-hot
  // match (p_rob_head_match_onehot) and simulation checks it every cycle, so
  // no multi-hot cycle passes unchecked.
`ifndef SYNTHESIS
`ifndef FORMAL
  always @(posedge i_clk)
    if (reset_seen_q && i_rst_n)
      p_rob_head_match_onehot_sim : assert ($onehot0(rob_head_match_q));
`endif
`endif
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  if (sim_reset_seen_q && $onehot0(rob_head_match_q)) begin
    p_stage_replace_exact : assert (coherent_stage_replace ==
        (sq_check_pending && sq_check_gate_early &&
         (|(staged_younger_than_entry & issue_mem_onehot))));
  end
`endif
  for (genvar copy_index = 0; copy_index < 4; copy_index++) begin : gen_coherent_stage_take
`ifndef SYNTHESIS
    wire [DEPTH-1:0] permitted =
        {DEPTH{!coherent_pending[copy_index] || sq_check_will_clear}} |
        (staged_younger_than_entry & {DEPTH{sq_check_pending}});
    wire stored_head = |(permitted & head_mem_stored_onehot);
    wire update_head = |(permitted & head_mem_update_onehot);
    wire stored_scan = |(permitted & stored_scan_onehot);
    wire merged_scan = |(permitted & merged_scan_onehot);
    wire without_update = head_mem_stored_found ? stored_head : stored_scan;
    wire with_update = head_mem_stored_found ? stored_head :
        head_mem_update_found ? update_head : merged_scan;
    wire reference_take = sq_check_gate_early &&
        (i_addr_update.valid ? with_update : without_update);
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q && $onehot0(rob_head_match_q)) begin
      assert (coherent_stage_take[copy_index] == reference_take);
    end
`endif
  end
`ifdef F_LQ_MERGED_REPLACE_LOCAL_PROOF
  always_comb
    assert (sq_check_replace ==
      (sq_check_pending && issue_mem_found && sq_check_gate_early &&
       (!sq_check_entry_valid || staged_younger_than_candidate)));
`endif

  // Drive registered check payloads even when invalid; the SQ's capture enable
  // qualifies use. The four address outputs keep the configured physical
  // address bits and are identical while a probe is staged. This is safe
  // because faulting loads never probe. SQ addresses remain full width, so
  // out-of-map stores cannot match. The _b/_c/_d copies supply bits
  // [SqCheckCopyMsb:3] and the primary supplies the byte offset, which the
  // SQ reads only from o_sq_check_addr.
  assign o_sq_check_addr_b = XLEN'({sq_check_addr_q_b, sq_check_addr_q[2:0]});
  assign o_sq_check_addr_c = XLEN'({sq_check_addr_q_c, sq_check_addr_q[2:0]});
  assign o_sq_check_addr_d = XLEN'({sq_check_addr_q_d, sq_check_addr_q[2:0]});

  always_comb begin
    o_sq_check_valid   = 1'b0;
    o_sq_check_addr    = riscv_pkg::canonical_paddr(sq_check_addr_q);  // see the _b/_c/_d note
    o_sq_check_rob_tag = sq_check_rob_tag_q;
    o_sq_check_size    = sq_check_size_q;

    if (!i_flush_all && !i_flush_en && !drop_mem_response_pending &&
        !l0_lookup_busy && sq_check_entry_issueable && !sq_check_misaligned &&
        !(sq_check_no_older_store_q || i_sq_empty)) begin
      o_sq_check_valid = 1'b1;
    end

    // Capture omits the flush gates for timing. Consumers require
    // sq_check_phase2, which does not survive a flush of the staged load.
    o_sq_check_capture_valid = 1'b0;
    if (!drop_mem_response_pending &&
        !l0_lookup_busy && sq_check_entry_issueable &&
        !sq_check_misaligned &&
        !(sq_check_no_older_store_q || i_sq_empty)) begin
      o_sq_check_capture_valid = 1'b1;
    end
    begin
      o_sq_check_valid = coherent_probe_ok && !coherent_local_hold &&
          !i_flush_all && !i_flush_en && !drop_mem_response_pending;
      o_sq_check_capture_valid = coherent_probe_ok && !coherent_local_hold &&
          !drop_mem_response_pending;
    end
  end

  // ===========================================================================
  // Memory Issue Logic (combinational)
  // ===========================================================================
  // For either a read or an L0 hit, phase 2 of the SQ check must prove
  // no older store can overlap, either at capture or with every address
  // known and no match. If an older store overlaps, the load waits
  // and probes again, unless sq_do_forward lets it take its data from the
  // newest overlapping store (which requires that store to cover the whole
  // load).

  logic sq_can_issue;
  logic stage_mem_issue;
  logic [IdxWidth-1:0] launch_mem_issue_idx;
  riscv_pkg::mem_size_e launch_mem_issue_size;
  logic [XLEN-1:0] stage_mem_issue_addr;
  riscv_pkg::mem_size_e stage_mem_issue_size;
  logic sq_no_older_store;
  assign sq_no_older_store = sq_check_no_older_store_q || i_sq_empty;

  // SQ disambiguation cannot see AMO writes, vector memory accesses or
  // read fences. Select the staged entry's registered block bit in 3-entry
  // groups so the reduction settles in two LUT levels. Program-order
  // allocation prevents an older dependency appearing after staging.
  localparam int unsigned OlderAmoGroups = (DEPTH + 2) / 3;
  (* keep = "true" *) logic [OlderAmoGroups-1:0] older_amo_group;
  for (genvar g = 0; g < OlderAmoGroups; g++) begin : gen_older_amo_group
    localparam int unsigned Base = 3 * g;
    localparam int unsigned Bits = (DEPTH - Base >= 3) ? 3 : (DEPTH - Base);
    assign older_amo_group[g] = |(issue_block_q[Base+:Bits] & sq_check_in_flight_mask[Base+:Bits]);
  end
  assign older_amo_write_pending = |older_amo_group;

  // A staged head AMO with the committed queue empty cannot have older SQ
  // stores at all (committed == older-than-head; everything uncommitted is
  // younger), so it need not wait for younger stores' addresses to resolve.
  logic sq_head_amo_clear;
  assign sq_head_amo_clear = sq_check_is_amo_q &&
      (sq_check_rob_tag_q == i_rob_head_tag) && i_sq_committed_empty;

  if (1'b1) begin : gen_coherent_issue_gate
    (* keep = "true" *) logic probe_ok, issue_ok;
    wire ordinary_eligible =
        !sq_check_is_lr_q && !sq_check_is_amo_q && !coh_launch_hold_q;
    (* keep = "true" *) wire ordinary_issue;
    assign ordinary_issue = ordinary_eligible && sq_check_phase2 &&
        !coherent_address_fault &&
        (sq_no_older_store || (i_sq_all_older_addrs_known && !i_sq_forward.match));
    (* keep = "true" *) wire head_drained_eligible;
    assign head_drained_eligible = !coh_launch_hold_q &&
        !(coh_staged_amo_lr && (i_coh_admit_pulse || !coh_hold_valid_q));
    (* keep = "true" *) wire head_drained_issue;
    assign head_drained_issue = head_drained_eligible && sq_check_phase2 &&
        !coherent_address_fault &&
        (sq_no_older_store || sq_check_is_amo_q ||
         (i_sq_all_older_addrs_known && !i_sq_forward.match));
    assign coherent_release_protected =
        !sq_check_is_amo_q || !sq_check_is_cached_region || i_coherent_atomic_protected;
`ifndef SYNTHESIS
    (* keep = "true" *) wire head_release_eligible;
    assign head_release_eligible = !coh_launch_hold_q &&
        !((sq_check_is_amo_q || sq_check_is_lr_q) && (i_coh_admit_pulse || !coh_hold_valid_q));
    assign coherent_release_eligible = coherent_staged_at_head ?
        (i_sq_committed_empty ? head_release_eligible : ordinary_eligible) :
        (ordinary_eligible && !sq_check_is_mmio_q);
    for (genvar empty_case = 0; empty_case < 2; empty_case++) begin : gen_empty_issue
      localparam bit Empty = empty_case != 0;
      (* keep = "true" *) wire ordinary;
      assign ordinary = ordinary_eligible &&
          (sq_check_no_older_store_q || Empty ||
           (i_sq_all_older_addrs_known && !i_sq_forward.match));
      (* keep = "true" *) wire head_drained;
      assign head_drained = head_release_eligible &&
          (sq_check_no_older_store_q || Empty || sq_check_is_amo_q ||
           (i_sq_all_older_addrs_known && !i_sq_forward.match));
      for (genvar drain_case = 0; drain_case < 2; drain_case++) begin : gen_drain
        (* keep = "true" *) wire [1:0] by_head;
        assign by_head = {
          (drain_case != 0 ? head_drained : ordinary), ordinary && !sq_check_is_mmio_q
        };
        assign coherent_release_by_drain_empty[empty_case][drain_case] =
            by_head[coherent_staged_at_head];
      end
    end
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_empty_issue_exact : assert (!sq_check_pending ||
          (coherent_release_by_drain_empty[i_sq_empty] &
           {2{sq_check_phase2 && !coherent_address_fault && coherent_release_protected}}) ==
          coherent_issue_by_drain);
      p_release_eligible_exact : assert (!sq_check_pending ||
          (coherent_release_eligible && coherent_release_protected) ==
          coherent_eligible_by_drain[i_sq_committed_empty]);
    end
`endif
    for (genvar drain_case = 0; drain_case < 2; drain_case++) begin : gen_coherent_drain_choice
      localparam bit Drained = drain_case != 0;
      (* keep = "true" *) logic [1:0] eligible_choice, issue_choice;
      for (genvar head_case = 0; head_case < 2; head_case++) begin : gen_head_choice
        localparam bit AtHead = head_case != 0;
        assign eligible_choice[head_case] = AtHead ?
            (Drained ? head_drained_eligible : ordinary_eligible) :
            (ordinary_eligible && !sq_check_is_mmio_q);
        assign issue_choice[head_case] = AtHead ?
            (Drained ? head_drained_issue : ordinary_issue) :
            (ordinary_issue && !sq_check_is_mmio_q);
`ifndef SYNTHESIS
        wire reference_eligible =
            (!(sq_check_is_lr_q || sq_check_is_amo_q) || (AtHead && Drained)) &&
            (!sq_check_is_mmio_q || AtHead) && !coh_launch_hold_q &&
            !(coh_staged_amo_lr && (i_coh_admit_pulse || !coh_hold_valid_q)) &&
            !(sq_check_is_amo_q && sq_check_is_cached_region && !i_coherent_atomic_protected);
`ifdef FORMAL
        always_comb
`else
        always @(posedge i_clk)
`endif
        if (sim_reset_seen_q) begin
          assert ((eligible_choice[head_case] && coherent_release_protected) == reference_eligible);
          assert ((issue_choice[head_case] && coherent_release_protected) ==
              (sq_check_phase2 && reference_eligible && !coherent_address_fault &&
               (sq_no_older_store || (sq_check_is_amo_q && AtHead && Drained) ||
                (i_sq_all_older_addrs_known && !i_sq_forward.match))));
        end
`endif
      end
      assign coherent_eligible_by_drain[drain_case] =
          coherent_release_protected && eligible_choice[coherent_staged_at_head];
      assign coherent_issue_by_drain[drain_case] =
          coherent_release_protected && issue_choice[coherent_staged_at_head];
    end
    for (genvar head_case = 0; head_case < 2; head_case++) begin : gen_coherent_head_choice
      localparam bit AtHead = head_case != 0;
      logic eligible;
      (* keep = "true" *) logic eligible_without_valid, probe;
      // The issue terms after the SQ-dependent choice merge into one function.
      logic issue, issue_unblocked;
      assign eligible_without_valid = AtHead ?
          (i_sq_committed_empty ? head_drained_eligible : ordinary_eligible) :
          (ordinary_eligible && !sq_check_is_mmio_q);
      assign eligible = sq_check_entry_valid && eligible_without_valid;
      assign probe = eligible && !coherent_address_fault &&
          !l0_lookup_busy && !(sq_check_no_older_store_q || i_sq_empty);
      assign issue_unblocked = AtHead ?
          (i_sq_committed_empty ? head_drained_issue : ordinary_issue) :
          (ordinary_issue && !sq_check_is_mmio_q);
      assign coherent_probe_choice[head_case] = probe;
      assign issue = issue_unblocked && sq_check_entry_valid && !older_amo_write_pending;
      assign coherent_issue_choice[head_case] = issue;
    end
    assign issue_ok = coherent_staged_at_head ?
        coherent_issue_choice[1] : coherent_issue_choice[0];
    assign probe_ok = coherent_staged_at_head ?
        coherent_probe_choice[1] : coherent_probe_choice[0];
    assign coherent_probe_ok = coherent_release_protected && probe_ok;
    assign coherent_issue_ok = coherent_release_protected && issue_ok;
    assign sq_can_issue = coherent_issue_ok && !coherent_local_hold;
`ifndef SYNTHESIS
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_issue_permission_exact : assert (sq_can_issue ==
          (sq_check_phase2 && sq_check_entry_issueable && !coherent_address_fault &&
           !older_amo_write_pending &&
           (sq_no_older_store || sq_head_amo_clear ||
            (i_sq_all_older_addrs_known && !i_sq_forward.match))));
      p_probe_permission_exact : assert ((coherent_probe_ok && !coherent_local_hold) ==
          (sq_check_entry_issueable && !coherent_address_fault && !l0_lookup_busy &&
           !(sq_check_no_older_store_q || i_sq_empty)));
    end
`endif
  end
  // Forwarding also requires all older addresses known: an unresolved store
  // could overlap the load and be newer than the selected store, making its
  // data stale. Address-known and forwarding results come from the same scan.
  if (1'b1) begin : gen_coherent_forward_gate
    (* keep = "true" *) logic forward_unblocked, forward_ok;
    assign forward_unblocked = ENABLE_SQ_FORWARD_FAST_PATH && sq_check_phase2 &&
        !coh_launch_hold_q && !coherent_address_fault && !sq_no_older_store &&
        i_sq_all_older_addrs_known &&
        i_sq_forward.can_forward && !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q;
    assign forward_ok = forward_unblocked && sq_check_entry_valid && !older_amo_write_pending;
`ifndef SYNTHESIS
    assign coherent_forward_unblocked_empty[0] = ENABLE_SQ_FORWARD_FAST_PATH &&
        !coh_launch_hold_q &&
        !sq_check_no_older_store_q && i_sq_all_older_addrs_known &&
        i_sq_forward.can_forward && !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q;
    assign coherent_forward_unblocked_empty[1] = 1'b0;
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_empty_forward_exact : assert (
          (sq_check_phase2 && !coherent_address_fault &&
           coherent_forward_unblocked_empty[i_sq_empty]) == forward_unblocked);
    end
`endif
    assign coherent_forward_unblocked = forward_unblocked;
    assign coherent_forward_ok = forward_ok;
    assign sq_do_forward = coherent_forward_ok && !coherent_local_hold;
  end
`ifndef SYNTHESIS
  if (1'b1) begin : gen_coherent_gate_checks
`ifdef FORMAL
    always_comb if (sim_reset_seen_q) begin
`else
    always @(posedge i_clk) if (sim_reset_seen_q) begin
`endif
      p_issue_gate_exact : assert (sq_can_issue ==
          (sq_check_phase2 && sq_check_entry_issueable && !sq_check_misaligned &&
           !older_amo_write_pending &&
           (sq_no_older_store || sq_head_amo_clear ||
            (i_sq_all_older_addrs_known && !i_sq_forward.match))));
      p_forward_gate_exact : assert (sq_do_forward ==
          (ENABLE_SQ_FORWARD_FAST_PATH && sq_check_phase2 && sq_check_entry_issueable &&
           !sq_no_older_store && !sq_check_misaligned &&
           !older_amo_write_pending && i_sq_all_older_addrs_known && i_sq_forward.can_forward &&
           !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q));
      p_probe_gate_exact : assert (o_sq_check_valid ==
          (!i_flush_all && !i_flush_en && !drop_mem_response_pending && !l0_lookup_busy &&
           sq_check_entry_issueable && !sq_check_misaligned &&
           !(sq_check_no_older_store_q || i_sq_empty)));
      p_probe_capture_gate_exact : assert (o_sq_check_capture_valid ==
          (!drop_mem_response_pending && !l0_lookup_busy && sq_check_entry_issueable &&
           !sq_check_misaligned && !(sq_check_no_older_store_q || i_sq_empty)));
    end
  end
`endif


  assign flush_all_entries = i_flush_en && !i_early_recovery_flush &&
      (i_flush_tag == (i_rob_head_tag - ReorderBufferTagWidth'(1)));

`ifdef F_LQ_TAG_ORDER_PROOF
  logic [ReorderBufferTagWidth:0] f_entry_age, f_flush_age;
  assign f_entry_age = {1'b0, i_pre_issue_rob_tag} - {1'b0, i_rob_head_tag};
  assign f_flush_age = {1'b0, i_flush_tag} - {1'b0, i_rob_head_tag};
  always_comb begin
    assert (is_younger(
        i_pre_issue_rob_tag, i_flush_tag, i_rob_head_tag
    ) == (f_entry_age > f_flush_age));
    assert ((i_flush_tag == (i_rob_head_tag - ReorderBufferTagWidth'(1))) ==
            (i_rob_head_tag == (i_flush_tag + ReorderBufferTagWidth'(1))));
  end
`endif

  // A killed load's response must drain before its tracker is reused, even
  // though its LQ entry may be reused sooner. Full-flush responses cannot
  // complete loads or fill L0. Partial flush drains the answering killed slot
  // immediately and marks other killed slots for later drain.
  //
  // Never age-check a slot already marked cs_drop: its index may name a new
  // load. Clearing that load's lq_issued could launch it twice and let its
  // second response complete a later occupant. The stale slot's saved tag no
  // longer belongs to the live ROB window.
  logic [CachedSlots-1:0] cs_flushed;
  always_comb begin
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      cs_flushed[sl] = i_flush_en && cs_valid[sl] && !cs_drop[sl] && lq_valid[cs_idx[sl]] &&
          (flush_all_entries || is_younger(cs_rob_tag[sl], i_flush_tag, i_rob_head_tag));
    end
  end
  // Check fast-tier flush age from its own snapshot; a concurrent cached
  // response selects different issued_* fields.
  logic fast_entry_flushed;
  assign fast_entry_flushed = i_flush_en && mem_outstanding && lq_valid[fast_idx] &&
      (flush_all_entries || is_younger(
      fast_rob_tag, i_flush_tag, i_rob_head_tag
  ));
  // Use the responding tracker for accept/drop; check other cached slots
  // separately.
  assign issued_entry_flushed = resp_from_slot ? cs_flushed[resp_slot] : fast_entry_flushed;
  assign full_flush_response_drain = i_flush_all && i_mem_read_valid && resp_outstanding;
  assign accept_mem_response = i_mem_read_valid && resp_outstanding &&
                               !i_flush_all && !resp_drop &&
                               !issued_entry_flushed && lq_valid[issued_idx];
  assign drop_mem_response_now = i_mem_read_valid &&
                                 (full_flush_response_drain ||
                                  resp_drop || issued_entry_flushed ||
                                  (resp_outstanding && !lq_valid[issued_idx]));

  // COMPUTE has released the response slot. Check the retained LQ index for
  // recovery before writing; a live entry cannot be reallocated.
  assign amo_compute_owner_killed = !lq_valid[amo_entry_idx] ||
      (i_flush_en && (flush_all_entries || is_younger(
      lq_rob_tag[amo_entry_idx], i_flush_tag, i_rob_head_tag
  )));
  assign amo_compute_commit = (amo_state == AMO_COMPUTE) && !i_flush_all &&
      !amo_compute_owner_killed;

  logic fast_resp_now;
  assign fast_resp_now = i_mem_read_valid && !i_mem_read_is_cached;

  // ===========================================================================
  // Load Unit Instance (byte/halfword extraction + sign extension)
  // ===========================================================================
  // Driven by the entry that is receiving memory response data.

  logic lu_is_byte;
  logic lu_is_half;
  logic lu_is_unsigned;
  logic [XLEN-1:0] lu_addr;
  logic [riscv_pkg::MemDataBits-1:0] lu_raw_data;

  load_unit u_load_unit (
      .i_is_load_byte           (lu_is_byte),
      .i_is_load_halfword       (lu_is_half),
      .i_is_load_unsigned       (lu_is_unsigned),
      .i_data_memory_address    (lu_addr),
      .i_data_memory_read_data  (lu_raw_data),
      .o_data_loaded_from_memory(lu_data_out)
  );

  // ===========================================================================
  // L0 Cache Instance
  // ===========================================================================
  logic [riscv_pkg::MemDataBits-1:0] cache_lookup_data;
  logic                              cache_fill_response_valid;
  logic                              cache_fill_valid;
  logic                              cache_fill_write;
  // The fill's RAM write enable without this cycle's store, cut and DMA
  // compares, and those compares on their own as the fill's kill (formed with
  // the fill permission below).
  (* keep = "true" *) logic          cache_fill_pre, cache_fill_cut;
  logic [                  XLEN-1:0] cache_fill_addr;
  logic [riscv_pkg::MemDataBits-1:0] cache_fill_data;
`else
  // The store boundary harness checks the direct SQ configuration.
  wire [63:0] cache_invalidate_addr = i_cache_invalidate_addr;
`endif
  wire [7:0] cache_store_strb = CACHE_NORMAL_MEMORY &&
      (STORE_STRB_PMA_CHECKED || riscv_pkg::pma_writethrough_ok(cache_invalidate_addr)) ?
      i_cache_store_strb : 8'b0;

`ifdef F_LQ_MERGED_REPLACE_LOCAL_PROOF
  // The replacement proof removes the cache. Keep its hit equation at
  // the queue boundary so the two arbitrary lookup bits agree with hit.
  assign cache_lookup_hit = cache_lookup_valid && cache_lookup_match;
`endif
`ifdef L0_STORE_BOUNDARY_PROOF
  l0_store_observation observe (
`else
`ifdef WBUF_FILL_VETO_PROOF
  logic f_l0_fill_write;
`endif
  lq_l0_cache #(
      .DEPTH(L0_CACHE_DEPTH),
      .XLEN(XLEN),
      .PRE_INDEX(1'b1),
      .STORE_DEFER(L0_STORE_DEFER)
  ) u_l0_cache (
      .i_clk  (i_clk),
      .i_rst_n(i_rst_n),

      // sq_can_issue qualifies hits, so stale lookup addresses are harmless.
      .i_lookup_addr(sq_check_addr_q),
`ifdef F_LQ_MERGED_REPLACE_LOCAL_PROOF
      .o_lookup_hit (),
`else
      .o_lookup_hit (cache_lookup_hit),
`endif
      .o_lookup_valid(cache_lookup_valid),
      .o_lookup_match(cache_lookup_match),
      .o_lookup_data(cache_lookup_data),

      // Fill: on memory response
      .i_fill_valid(cache_fill_write),
      .i_fill_write(cache_fill_pre),
      .i_fill_kill (cache_fill_cut),
      .i_fill_addr (cache_fill_addr),
      .i_fill_data (cache_fill_data),

      // AMOSWAP.Y clears the whole block to cover both dwords. Only
      // the block decoder needs its address. Keep the store tag RAM
      // addressed by the SQ even while an AMO is completing.
`ifdef FROST_RVY
      .i_swap_block(amo_cap_cache_inv),
      .i_swap_addr(amo_write_addr_q),
`endif
`endif
      .i_invalidate_valid(i_cache_invalidate_valid),
      .i_invalidate_addr(cache_invalidate_addr),
      .i_invalidate_block(i_cache_invalidate_block),
      .i_store_data(i_cache_store_data),
      .i_store_strb(cache_store_strb),

`ifdef L0_STORE_BOUNDARY_PROOF
      .o_port_valid, .o_port_addr, .o_port_block, .o_port_data, .o_port_strb
  );
`else
      .i_invalidate2_valid(l0_inval2_valid),
      .i_invalidate2_addr(l0_inval2_addr),

      // SQ writes suppress same-cycle hits. Port 2 clears on the edge.
      // The trap squashes younger hits up to and including the delayed SC clear.
      .i_lookup_invalidate_valid(i_cache_invalidate_valid),
      .i_lookup_invalidate_addr (cache_invalidate_addr),
      .i_lookup_invalidate_block(i_cache_invalidate_block),
      // RVY: a capability load never hits (the hit is used in several
      // places; it is refused once, here).
      .i_lookup_cap(staged_is_cap),

      // A second BRAM port bypasses the store and DMA snoops. Clear L0
      // while the fence owns the ROB head, after all older reads and
      // before any younger read can consume a hit. Pipeline flushes alone
      // still preserve the cache.
      .i_query_line_addr(i_coh_query_addr),
      .o_query_line_valid(l0_query_line_valid),
      .i_flush_all(CACHE_NORMAL_MEMORY && i_read_fence_valid &&
                   i_read_fence_tag == i_rob_head_tag),
`ifdef WBUF_FILL_VETO_PROOF
      .o_f_fill_write(f_l0_fill_write),
`endif

      // Line invalidate: a DMA write to the line (lq_coherence_port).
      .i_invalidate_line_valid(i_coh_inval_valid),
      .i_invalidate_line_addr (i_coh_inval_addr),

      // Registered index bits [2:0] beside each address.
      .i_lookup_index_lo(sq_check_l0_lo_q),
      .i_fill_index_lo(issued_l0_lo),
      .i_invalidate_index_lo(L0_STORE_INDEX_IN ? i_cache_invalidate_index_lo : l0_index_lo(
          cache_invalidate_addr[5:3], cache_invalidate_addr[(3+L0IndexWidth)+:3])),
      .i_invalidate2_index_lo(l0_inval2_index_lo)
  );

  // The SC owns the head through both edges. Fills and DMA have independent
  // ports and may coincide. Port 2 kills a matching fill and DMA only clears.
`ifndef SYNTHESIS
`ifndef FORMAL
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !(i_cache_invalidate_valid && amo_cache_inv))
  else $error("BUG: SQ and AMO cache invalidation fired simultaneously");
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !((sc_fault || sc_inval_q) && (amo_cache_inv || vec_inval || i_cache_invalidate_valid)))
  else $error("BUG: rejected SC collided with another L0 invalidation");
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      sc_inval_q |-> !sc_fault)
  else $error("BUG: repeated rejected SC completion");
`endif
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  always @(posedge i_clk) if (sim_reset_seen_q && i_rst_n && coherent_sector_hold) begin
    p_store_no_read : assert (!o_mem_read_en && !probe_keep && !launch_mem_issue);
    if (cache_hit_fast_path || sq_do_forward) begin
      p_store_local_class : assert (sq_check_phase2 && !i_coherent_cut_hold &&
          !i_coherent_atomic_live && !i_coh_admit_pulse && !(|i_coh_block_valid) &&
          !i_coh_inval_valid && !l0_inval2_valid && !coherent_address_fault &&
          !(i_cache_invalidate_valid && i_cache_invalidate_block) &&
          !sq_check_is_lr_q && !sq_check_is_amo_q && !sq_check_is_mmio_q &&
          is_cached_addr(sq_check_addr_q) &&
          !is_load_misaligned(sq_check_size_q, sq_check_addr_q));
      p_store_local_source : assert (sq_do_forward ?
          (!cache_hit_fast_path && i_sq_all_older_addrs_known && i_sq_forward.match &&
           i_sq_forward.can_forward) :
          (cache_lookup_hit && !l0_lookup_busy && (sq_no_older_store ||
           (i_sq_all_older_addrs_known && !i_sq_forward.match))));
    end
  end
`endif
`endif

  // Use an L0 hit after SQ disambiguation for ordinary loads. The wrapper may
  // permit an unrelated hit during a buffered Normal store or older Normal read.
  // An older same-dword store blocks it if it holds a byte the load reads, or while
  // it writes the L0. AMOs, precise writes and pending Device handoffs block it too.
  assign sq_check_cacheable = CACHE_UNCACHED_DATA || sq_check_is_cached_region ||
      (CACHE_NORMAL_MEMORY && coherent_staged_normal);
  // The non-head issue choice already requires an ordinary load, for
  // which neither a head match nor atomic protection changes permission.
  wire cache_hit_eligible = ENABLE_L0_FAST_PATH && sq_check_cacheable &&
      !i_flush_all && !i_flush_en && !l0_lookup_busy && coherent_issue_choice[0] &&
      !coherent_local_hold;
  assign cache_hit_fast_path = cache_hit_eligible && cache_lookup_hit;

  assign stage_mem_issue_addr = sq_check_addr_q;

  // A load that launched during its probe does not launch again.
  // Only local completion can use the relaxed permission above.
  assign stage_mem_issue = !i_flush_en && !i_flush_all && coherent_issue_ok &&
      !i_coherent_cut_hold && !coherent_sector_hold && !cache_hit_fast_path && !probe_launched_q;
  assign stage_mem_issue_size = sq_check_size_q;

  // The legacy fixed-latency BRAM profile permits a launch each cycle without
  // a !mem_outstanding gate. The AXI profile uses bus-busy to keep ownership
  // through uncached completion. In both profiles it also prevents collisions
  // with writes and the router's pending device request.
  //
  // Launch uses the staged payload directly; stalls keep sq_check_pending
  // armed until launch. Both flush gates are required: a full flush alone
  // can squash a head MMIO load, whose device read cannot be undone.
  //
  // cached_launch_hold_q blocks all launches when cached slots are full or
  // for one cycle after a cached response loses the port to a fast beat. This
  // prevents fast loads from starving cached responses. AMOs launch at head
  // and fence younger loads until write completion.
  //
  // On full flush, a router-pending request is canceled without a response.
  // Release its cached slot if applicable. Accepted fast and cached requests
  // retain trackers until their responses drain.
  assign launch_mem_issue = !i_flush_en && !i_flush_all && !i_mem_bus_busy && stage_mem_issue &&
      !cached_launch_hold_q;
  assign o_mem_launch_blocked = stage_mem_issue && i_mem_bus_busy;
  // The memory issue port carries the same launch with the L0 hit selecting
  // between values prepared without it, so the hit reaches the router
  // through one LUT. The hit value adds only the fast path's own conditions,
  // since the miss value already holds the flush and issue terms. The LQ's
  // own launch (mem_read_en) and its snapshot captures take the hit last the
  // same way; other internal consumers keep launch_mem_issue.
  // A cached cbo.zero allocates its lower sector before its twin. Phase 2
  // waits for the SQ to see the twin, but a probe can precede that verdict.
  // Block probe launches on every block invalidation and from the lower
  // record's push through the matching twin push, inclusive.
  logic probe_zero_hold;
  if (PROBE_LAUNCH) begin : gen_probe_zero_hold
    logic twin_wait_q;
    logic [XLEN-1:6] twin_block_q;
    wire zero_push = i_cache_invalidate_valid && i_cache_invalidate_block &&
        !(riscv_pkg::RVY && i_cache_invalidate_cap) &&
        i_coherent_store_push && !i_coherent_store_push_addr[5] &&
        i_coherent_store_push_addr[XLEN-1:6] == cache_invalidate_addr[XLEN-1:6];
    wire twin_push = i_coherent_store_push && i_coherent_store_push_addr[5] &&
        i_coherent_store_push_addr[XLEN-1:6] == twin_block_q;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) twin_wait_q <= 1'b0;
      else if (zero_push) twin_wait_q <= 1'b1;
      else if (twin_push) twin_wait_q <= 1'b0;
      if (zero_push) twin_block_q <= cache_invalidate_addr[XLEN-1:6];
    end
    assign probe_zero_hold = twin_wait_q || (i_cache_invalidate_valid && i_cache_invalidate_block);
  end else begin : gen_no_probe_zero_hold
    assign probe_zero_hold = 1'b0;
  end
  (* keep = "true" *) logic launch_if_miss, launch_if_hit;
  (* keep = "true" *) logic launch_permitted, launch_hit_blocks;
  if (1'b1) begin : gen_coherent_launch_gate
    // Bus availability qualifies the port after committed-store selection.
    (* keep = "true" *) logic [1:0] launch_choice;
    for (genvar drain_case = 0; drain_case < 2; drain_case++) begin : gen_drain_choice
      assign launch_choice[drain_case] = !i_flush_en && !i_flush_all &&
          coherent_issue_by_drain[drain_case] && !cached_launch_hold_q &&
          sq_check_entry_valid && !older_amo_write_pending && !probe_launched_q;
    end
    assign launch_permitted = !i_coherent_cut_hold && !sector_hold_lo && !sector_hold_hi &&
        launch_choice[i_sq_committed_empty];
    assign launch_hit_blocks = ENABLE_L0_FAST_PATH && sq_check_cacheable &&
        !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q;
    assign launch_if_miss = 1'b0;
    assign launch_if_hit = 1'b0;
    // The launch during the probe: the probe fires this cycle (its class
    // terms come from the registered stage class in probe_launch_ok), and the
    // launch resources are free. Apply the late coherence holds at the final
    // gate so i_coherent_cut_hold stays shallow.
    (* keep = "true" *) logic probe_launch_pre_hold;
    assign probe_launch_pre_hold = PROBE_LAUNCH && probe_launch_ok && sq_check_pending &&
        !sq_check_phase2 && !sq_check_no_older_store_q && !i_sq_empty &&
        !i_flush_en && !i_flush_all && !drop_mem_response_pending &&
        !older_amo_write_pending && !cached_launch_hold_q &&
        !coh_launch_hold_q && !probe_zero_hold;
    assign probe_launch_permitted = probe_launch_pre_hold &&
        !i_coherent_cut_hold && !sector_hold_lo && !sector_hold_hi;
`ifdef FV041
    assign fv_pre = probe_launch_pre_hold && !i_mem_bus_busy && !i_coherent_cut_hold &&
        !(cache_lookup_hit && launch_hit_blocks);
`endif
    assign o_mem_read_en = !i_mem_bus_busy && (launch_permitted || probe_launch_permitted) &&
        !(cache_lookup_hit && launch_hit_blocks);
  end
  assign launch_mem_issue_fast = !i_mem_bus_busy && launch_permitted &&
      !(cache_lookup_hit && launch_hit_blocks);
  assign probe_launch_fire = !i_mem_bus_busy && probe_launch_permitted &&
      !(cache_lookup_hit && launch_hit_blocks);
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk) if (sim_reset_seen_q) begin
`endif
    p_mem_read_en_exact : assert (o_mem_read_en == (launch_mem_issue || probe_launch_fire));
    p_launch_hit_last_exact : assert (mem_read_en == (launch_mem_issue || probe_launch_fire));
    p_launch_mem_issue_fast_exact : assert (launch_mem_issue_fast == launch_mem_issue);
`ifndef F_LQ_PREMATCH_ONLY
    // The launch during the probe is a probe cycle of a cached ordinary
    // load with no address fault, never a phase-2 launch.
    if (i_rst_n && probe_launch_fire) begin
      p_probe_launch_probes : assert (o_sq_check_valid && !sq_check_phase2 &&
          !launch_mem_issue && sq_check_is_cached_region && launch_hit_blocks &&
          !coherent_address_fault && !sq_check_is_mmio_q && !sq_check_is_lr_q &&
          !sq_check_is_amo_q && is_cached_addr(launch_mem_issue_addr));
      p_probe_launch_kept_exact : assert (coherent_stage_take[0] == coherent_stage_replace);
    end
`elsif COHERENT_LQ_PROBE_PROOF
    // Locally inductive PROBE_LAUNCH checks for COHERENT_LQ_LOCAL_PROOF.
    if (i_rst_n && probe_launch_fire) begin
      p_probe_launch_class_local : assert (!sq_check_phase2 && !launch_mem_issue &&
          sq_check_is_cached_region && launch_hit_blocks && !coherent_address_fault &&
          !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q &&
          (!staged_payload_seen_q || is_cached_addr(launch_mem_issue_addr)));
      p_probe_launch_kept_exact : assert (coherent_stage_take[0] == coherent_stage_replace);
    end
`endif
  end
`endif
  // The probe cycle's capture can only replace the staged load (it has no
  // phase-2 release, hold or fault), so stage capture equals
  // coherent_stage_replace directly without crossing u_prepare or the
  // high-fanout capture-select net. Otherwise the next cycle is the verdict:
  // a clean probe settles the load, which keeps its read unless it completes
  // from the L0 or its response arrives in that same cycle (drained, since
  // its slot is still marked cs_spec); every other verdict drops the read and
  // the load is no longer issued, so it completes by forwarding or launches
  // again.
  assign probe_launch_kept = probe_launch_fire && !coherent_stage_replace;
  assign probe_launched_q = PROBE_LAUNCH && probe_launched_r;
  assign probe_resp_now = resp_from_slot && cs_spec[resp_slot];
  // In the verdict cycle, the staged load is an ordinary cached non-faulting
  // load in phase 2, so the keep/unissue decision checks the SQ verdict,
  // holds and L0 hit directly rather than crossing gen_coherent_issue_gate.
  (* keep = "true" *) logic probe_verdict_early;
  (* keep = "true" *) logic probe_verdict_sq_clear;
  (* keep = "true" *) logic probe_verdict_pre_hold;
  (* keep = "true" *) logic probe_verdict_settle;
  assign probe_verdict_early = probe_launched_q && sq_check_pending && sq_check_phase2 &&
      probe_launch_ok && !coh_launch_hold_q && !i_flush_en && !i_flush_all;
  assign probe_verdict_sq_clear = sq_check_no_older_store_q || i_sq_empty ||
      (i_sq_all_older_addrs_known && !i_sq_forward.match);
  assign probe_verdict_pre_hold = probe_verdict_early && probe_verdict_sq_clear &&
      !older_amo_write_pending;
  assign probe_verdict_settle = probe_verdict_pre_hold &&
      !i_coherent_cut_hold && !sector_hold_lo && !sector_hold_hi;
  assign probe_settle = probe_launched_q && coherent_issue_ok && !i_coherent_cut_hold &&
      !coherent_sector_hold && !i_flush_en && !i_flush_all;
  assign probe_keep = probe_verdict_settle &&
      !(ENABLE_L0_FAST_PATH && !l0_lookup_busy && cache_lookup_hit) && !probe_resp_now;
  assign probe_unissue = probe_launched_q && !probe_keep;
`ifndef SYNTHESIS
`ifndef F_LQ_PREMATCH_ONLY
  // In the verdict cycle the load still holds the stage in phase 2, issued,
  // and exactly one live slot, marked cs_spec, names it.
  logic [CachedSlots-1:0] probe_slot_names_stage;
  always_comb
    for (int sl = 0; sl < int'(CachedSlots); sl++)
      probe_slot_names_stage[sl] = cs_valid[sl] && !cs_drop[sl] &&
          cs_idx[sl] == sq_check_idx && cs_rob_tag[sl] == sq_check_rob_tag_q;
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  if (sim_reset_seen_q && i_rst_n) begin
    if (probe_launched_q) begin
      p_probe_verdict_state : assert (PROBE_LAUNCH && $onehot(cs_spec) &&
          (cs_spec & ~probe_slot_names_stage) == '0 && sq_check_pending && sq_check_phase2 &&
          lq_valid[sq_check_idx] && lq_issued[sq_check_idx] && probe_launch_ok);
      p_probe_verdict_settle_exact : assert (probe_verdict_settle == probe_settle);
      p_probe_keep_exact : assert (probe_keep ==
          (probe_settle && !cache_hit_fast_path && !probe_resp_now));
    end else p_probe_spec_only_in_verdict : assert (cs_spec == '0);
  end
`elsif COHERENT_LQ_PROBE_PROOF
  always_comb if (sim_reset_seen_q && i_rst_n && probe_launched_q && sq_check_pending &&
                  sq_check_phase2 && sq_check_entry_valid && probe_launch_ok) begin
    p_probe_verdict_settle_local : assert (probe_verdict_settle == probe_settle);
    p_probe_keep_local : assert (probe_keep ==
        (probe_settle && !cache_hit_fast_path && !probe_resp_now));
  end
`endif
`endif
  assign launch_mem_issue_idx  = sq_check_idx;
  assign launch_mem_issue_addr = stage_mem_issue_addr;
  assign launch_mem_issue_size = stage_mem_issue_size;

  // Decode the staged address for slot allocation, snapshots, and DMA
  // observation. This decode does not gate launch.
  logic launching_is_cached;
  assign launching_is_cached = is_cached_addr(launch_mem_issue_addr);

  // DMA coherence: the memory observation of the staged load, for the
  // validation table. A cached L0 hit, a store-queue forward (the load binds
  // to a store's value, which a DMA write to the line may precede in
  // coherence order) or a cached launch, never an AMO (its window is
  // protected by admission instead). The forward is reported even in a
  // partial flush cycle: a load older than the flush point keeps its
  // forwarded value and must stay validated, while the port drops the
  // observation of a load the same-cycle flush kills.
  assign o_coh_observe_valid = (cache_hit_fast_path || sq_do_forward ||
                                (mem_read_en && launching_is_cached && !sq_check_is_amo_q)) &&
      is_cached_addr(
      sq_check_addr_q
  );
  assign o_coh_observe_rob_tag = sq_check_rob_tag_q;
  assign o_coh_observe_addr = sq_check_addr_q;

  // Cached slot allocation: the lowest free slot (a slot freed by this
  // cycle's response is not reused until next cycle).
  logic [CachedSlotBits-1:0] cs_alloc_idx;
  logic [CachedSlots-1:0] cs_valid_next;
  // The most recent launch, the only request the router can still be
  // holding unaccepted (its pending bit blocks every later launch through
  // i_mem_bus_busy). A full flush cancels such a request inside the router,
  // so its cached slot is freed outright rather than left waiting for a
  // response that will never come.
  logic last_launch_cached_q;
  logic [CachedSlotBits-1:0] last_launch_slot_q;
  logic [CachedSlots-1:0] cs_router_canceled;
  always_ff @(posedge i_clk) begin
    if (mem_read_en) begin
      last_launch_cached_q <= launching_is_cached;
      last_launch_slot_q   <= cs_alloc_idx;
    end
  end
  assign cs_router_canceled = (i_flush_all && i_mem_request_pending && last_launch_cached_q) ?
      (CachedSlots'(1) << last_launch_slot_q) : '0;
  // Lowest free cached slot as a one-hot mask from registered cs_valid.
  // Metadata registers are dead while a slot is invalid, so pre-capturing into
  // the lowest free slot whenever a load is staged decouples their clock
  // enables from the late launch and L0-hit cones without touching valid slots.
  logic [CachedSlots-1:0] cs_alloc_free_oh;
  always_comb begin
    cs_alloc_idx = '0;
    for (int sl = int'(CachedSlots) - 1; sl >= 0; sl--) begin
      if (!cs_valid[sl]) cs_alloc_idx = CachedSlotBits'(sl);
    end
  end
  for (genvar sl = 0; sl < CachedSlots; sl++) begin : gen_cs_alloc_free_oh
    if (sl == 0) begin : gen_slot0
      assign cs_alloc_free_oh[0] = !cs_valid[0];
    end else begin : gen_slotn
      assign cs_alloc_free_oh[sl] = !cs_valid[sl] && (&cs_valid[sl-1:0]);
    end
  end
  // Launch captures into the fast snapshot or a cached slot take the L0 hit
  // last: each enable is prepared without it, and a hit the fast path takes
  // cancels it.
  (* keep = "true" *) logic fast_capture_without_hit;
  (* keep = "true" *) logic [CachedSlots-1:0] cs_capture_without_hit;
  (* keep = "true" *) logic [CachedSlots-1:0] cs_capture;
  assign fast_capture_without_hit = !i_mem_bus_busy &&
      launch_permitted && !launching_is_cached;
  assign fast_capture = fast_capture_without_hit && !(cache_lookup_hit && launch_hit_blocks);
  for (genvar sl = 0; sl < CachedSlots; sl++) begin : gen_cs_capture
    assign cs_capture_without_hit[sl] = !i_mem_bus_busy &&
        (launch_permitted || probe_launch_permitted) &&
        launching_is_cached && cs_alloc_idx == CachedSlotBits'(sl);
    assign cs_capture[sl] = cs_capture_without_hit[sl] &&
        !(cache_lookup_hit && launch_hit_blocks);
  end
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk) if (sim_reset_seen_q) begin
`endif
    if (i_rst_n && (!PROBE_LAUNCH || staged_payload_seen_q))
      p_fast_capture_exact : assert (fast_capture == (mem_read_en && !launching_is_cached));
    p_cs_capture_exact : assert (cs_capture == ({CachedSlots{mem_read_en && launching_is_cached}} &
        (CachedSlots'(1) << cs_alloc_idx)));
`ifndef F_LQ_PREMATCH_ONLY
`ifndef LQ_AMO_COMPUTE_LOCAL_PROOF
    if (i_rst_n && |cs_capture)
      p_cs_metadata_capture_covers :
      assert ((cs_capture & ~(cs_alloc_free_oh & {CachedSlots{sq_check_pending}})) == '0);
`endif
`endif
  end
`endif
  always_comb begin
    cs_valid_next = cs_valid;
    if (i_mem_read_valid && i_mem_read_is_cached) cs_valid_next[resp_slot] = 1'b0;
    cs_valid_next = cs_valid_next | cs_capture;
    if (i_flush_all) begin
      cs_valid_next = cs_valid & ~(resp_from_slot ? (CachedSlots'(1) << resp_slot) : '0) &
          ~cs_router_canceled;
    end
  end

  // Precompute slot occupancy with and without a launch, then select for timing.
  logic [CachedSlots-1:0] cs_after_response, cs_if_launch;
  (* keep = "true" *) logic [CachedSlots-1:0] cs_if_flush;
  (* keep = "true" *) logic cached_hold_if_launch, cached_hold_if_idle;
  logic cached_launch_hold_next;
  assign cs_after_response = cs_valid &
      ~((i_mem_read_valid && i_mem_read_is_cached) ? (CachedSlots'(1) << resp_slot) : '0);
  assign cs_if_launch = cs_after_response | (CachedSlots'(1) << cs_alloc_idx);
  assign cs_if_flush = cs_valid &
      ~(resp_from_slot ? (CachedSlots'(1) << resp_slot) : '0) & ~cs_router_canceled;
  assign cached_hold_if_launch = (&cs_if_launch) || i_cached_resp_held;
  assign cached_hold_if_idle = (&cs_after_response) || i_cached_resp_held;
  assign cached_launch_hold_next = i_flush_all ? ((&cs_if_flush) || i_cached_resp_held) :
      ((mem_read_en && launching_is_cached) ? cached_hold_if_launch : cached_hold_if_idle);
`ifdef F_LQ_CACHED_HOLD_PROOF
  always_comb assert (cached_launch_hold_next == ((&cs_valid_next) || i_cached_resp_held));
`endif

  // Memory issue port: driven straight from the launch terms (no second-deep
  // staging register, see above).
  always_comb begin
    mem_read_en = !i_mem_bus_busy && (launch_permitted || probe_launch_permitted) &&
        !(cache_lookup_hit && launch_hit_blocks);
    o_mem_read_addr = launch_mem_issue_addr;
    o_mem_read_size = launch_mem_issue_size;
    o_mem_read_id = cs_alloc_idx;
    o_mem_read_no_merge = sq_check_is_lr_q || sq_check_is_amo_q;
  end

  // Load unit for cache hit path: feed cache data through load unit
  // for byte/half extraction.
  logic [XLEN-1:0] lu_cache_out;
  logic lu_cache_is_byte;
  logic lu_cache_is_half;
  logic lu_cache_is_unsigned;

  load_unit u_cache_load_unit (
      .i_is_load_byte           (lu_cache_is_byte),
      .i_is_load_halfword       (lu_cache_is_half),
      .i_is_load_unsigned       (lu_cache_is_unsigned),
      .i_data_memory_address    (sq_check_addr_q),
      .i_data_memory_read_data  (cache_lookup_data),
      .o_data_loaded_from_memory(lu_cache_out)
  );

  always_comb begin
    lu_cache_is_byte = (sq_check_size_q == riscv_pkg::MEM_SIZE_BYTE);
    lu_cache_is_half = (sq_check_size_q == riscv_pkg::MEM_SIZE_HALF);
    lu_cache_is_unsigned = !sq_check_sign_ext_q;
  end

  // SQ-forward extraction: i_sq_forward.data carries the aligned-dword memory
  // image at the load's dword (the fwd unit shifts store data to its byte
  // lanes), so integer loads extract from it exactly like a memory beat.  The
  // flags/address are shared with u_cache_load_unit: same staged load, and
  // the forward and cache-hit paths are mutually exclusive by construction.
  logic [XLEN-1:0] lu_fwd_out;
  load_unit u_fwd_load_unit (
      .i_is_load_byte           (lu_cache_is_byte),
      .i_is_load_halfword       (lu_cache_is_half),
      .i_is_load_unsigned       (lu_cache_is_unsigned),
      .i_data_memory_address    (sq_check_addr_q),
      .i_data_memory_read_data  (i_sq_forward.data[riscv_pkg::MemDataBits-1:0]),
      .o_data_loaded_from_memory(lu_fwd_out)
  );

  // ===========================================================================
  // lq_data LUTRAM Write Logic (combinational)
  // ===========================================================================

  // A payload needs to equal the architectural write only when its port fires.
  // Keep response acceptance and SQ age/issue guards on the write enables,
  // rather than using them to zero every address and data bit while idle.
  localparam int unsigned PayloadGroupWidth = 32;
  localparam int unsigned PayloadGroups = (ValW + PayloadGroupWidth - 1) / PayloadGroupWidth;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic ram_cache_payload_ready;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true" *)
`endif
  logic [PayloadGroups-1:0] ram_cache_payload_select;
  logic [ValW-1:0] ram_sq_payload, cache_payload, forward_payload;
  // sq_head_amo_clear implies sq_check_is_amo_q, which excludes both
  // cache and forward writes. Its ROB-head comparison is not a data select.
  assign ram_cache_payload_ready = ENABLE_L0_FAST_PATH &&
      sq_check_cacheable && !i_flush_all && !i_flush_en && !l0_lookup_busy && cache_lookup_match &&
      (sq_no_older_store || (i_sq_all_older_addrs_known && !i_sq_forward.match));
  assign cache_payload = (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE) ?
      ValW'(cache_lookup_data) : ValW'(lu_cache_out);
  assign forward_payload = (riscv_pkg::RVY && staged_is_cap) ? fwd_cap_value :
      ((sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE) ?
       ValW'(i_sq_forward.data[riscv_pkg::MemDataBits-1:0]) : ValW'(lu_fwd_out));
  // Each group makes the last selection when the indexed valid bit arrives.
  for (genvar g = 0; g < PayloadGroups; g++) begin : gen_result_payload
    localparam int unsigned First = g * PayloadGroupWidth;
    localparam int unsigned Width = (ValW - First < PayloadGroupWidth) ?
        ValW - First : PayloadGroupWidth;
    assign ram_cache_payload_select[g] = cache_lookup_valid && ram_cache_payload_ready;
    assign ram_sq_payload[First+:Width] = ram_cache_payload_select[g] ?
        cache_payload[First+:Width] : forward_payload[First+:Width];
  end

  // Apply the L0 hit after the other write permissions. Reset clears every
  // valid bit, so a write in a reset cycle reaches no live entry.
  // The head AMO excludes both L0 hits and SQ forwards throughout its
  // write. With RVY, preselect the wide result and address as soon as
  // the write is active. Only the enable needs the acknowledgement.
  wire amo_data_wr_fire = (amo_state == AMO_WRITE_ACTIVE) && i_amo_mem_write_done;
`ifdef FROST_RVY
  wire amo_port_select = amo_state == AMO_WRITE_ACTIVE;
`endif
  (* keep = "true" *) wire ram_hit_write_eligible;
  assign ram_hit_write_eligible = cache_hit_eligible && cache_lookup_match;
  (* keep = "true" *) wire ram_non_hit_write;
  assign ram_non_hit_write = !i_flush_all && (sq_do_forward || amo_data_wr_fire);

  always_comb begin
    lq_data_we[0] = !i_flush_all && accept_mem_response && !issued_is_amo;
    lq_data_wr_addr[0] = issued_idx;
    lq_data_wd[0] = (riscv_pkg::RVY && issued_is_cap) ? resp_cap_value :
        (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_DOUBLE) ?
        ValW'(i_mem_read_data) : ValW'(lu_data_out);

    lq_data_we[1] = ram_non_hit_write || (ram_hit_write_eligible && cache_lookup_valid);
`ifdef FROST_RVY
    lq_data_wr_addr[1] = amo_port_select ? amo_entry_idx : sq_check_idx;
    // AMOSWAP.Y keeps the filtered read result until the write finishes.
    lq_data_wd[1] = amo_port_select ?
        (amo_is_cap_q ? amo_cap_old_value : ValW'(amo_old_value)) :
        ram_sq_payload;
`else
    lq_data_wr_addr[1] = amo_data_wr_fire ? amo_entry_idx : sq_check_idx;
    lq_data_wd[1] = amo_data_wr_fire ? ValW'(amo_old_value) : ram_sq_payload;
`endif
  end
`ifndef SYNTHESIS
`ifndef FORMAL
`ifdef FROST_RVY
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !((amo_state == AMO_WRITE_ACTIVE) && (cache_hit_fast_path || sq_do_forward)))
  else $error("LQ: active AMO write coincided with L0 hit or SQ forward on port 1");
`else
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      !(amo_data_wr_fire && (cache_hit_fast_path || sq_do_forward)))
  else $error("LQ: AMO write completion collided with L0 hit or SQ forward on port 1");
`endif
`endif
`endif

`ifdef F_LQ_RAM_PAYLOAD_PROOF
  logic [1:0] f_ram_we;
  logic [1:0][IdxWidth-1:0] f_ram_addr;
  logic [1:0][ValW-1:0] f_ram_data;
  always_comb begin
    f_ram_we   = '0;
    f_ram_addr = '0;
    f_ram_data = '0;

    // ---------------------------------------------------------------
    // Port 0: memory response, independent of simultaneous local completions.
    // ---------------------------------------------------------------
    if (!i_flush_all && accept_mem_response) begin
      f_ram_addr[0] = issued_idx;
      if (issued_is_amo) begin
        // AMO read: don't write data yet (port 1 handles after AMO write)
      end else if (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_DOUBLE) begin
        // FLD/RV64 LD: the full aligned beat in one write
        f_ram_we[0]   = 1'b1;
        f_ram_data[0] = ValW'(i_mem_read_data);
      end else begin
        // LR / FLW / INT: extracted result (FLW's word arm is its addressed
        // raw word), zero-extended into ValW
        f_ram_we[0]   = 1'b1;
        f_ram_data[0] = ValW'(lu_data_out);
      end
    end

    // ---------------------------------------------------------------
    // Port 1: L0 hit, SQ forward, or AMO write completion.
    // AMO serialization blocks younger hits and forwards until write completion.
    // Forwarding requires a matching store. A hit requires a proven miss
    // or no match. Thus the three sources cannot collide.
    // ---------------------------------------------------------------
    if (!i_flush_all) begin
      if (amo_state == AMO_WRITE_ACTIVE && i_amo_mem_write_done) begin
        f_ram_we[1]   = 1'b1;
        f_ram_addr[1] = amo_entry_idx;
        f_ram_data[1] = ValW'(amo_old_value);
      end else if (cache_hit_fast_path) begin
        f_ram_we[1] = 1'b1;
        f_ram_addr[1] = sq_check_idx;
        // FLD takes the full cached dword line; FLW/INT extract from it
        // (FLW's word arm is its addressed raw word).
        f_ram_data[1]      = (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE)
            ? ValW'(cache_lookup_data) : ValW'(lu_cache_out);
      end else if (sq_do_forward) begin
        f_ram_we[1] = 1'b1;
        f_ram_addr[1] = sq_check_idx;
        // FLD takes the forwarded dword image raw; FLW/INT extract their
        // addressed word/half/byte from the image beat.
        f_ram_data[1]      = (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE)
            ? ValW'(i_sq_forward.data[riscv_pkg::MemDataBits-1:0]) : ValW'(lu_fwd_out);
      end
    end
  end

  always_comb begin
    assert (!cache_hit_fast_path || !sq_head_amo_clear);
    cover (lq_data_we[0]);
    cover (lq_data_we[1] && cache_hit_fast_path);
    cover (lq_data_we[1] && !cache_hit_fast_path && sq_do_forward);
    cover (lq_data_we[1] && !cache_hit_fast_path && !sq_do_forward);
    for (int port_idx = 0; port_idx < 2; port_idx++) begin
      assert (lq_data_we[port_idx] == f_ram_we[port_idx]);
      assert (!lq_data_we[port_idx] ||
              (lq_data_wr_addr[port_idx] == f_ram_addr[port_idx] &&
               lq_data_wd[port_idx] == f_ram_data[port_idx]));
    end
  end
`endif

  // An ordinary response coincident with the partial flush that kills its
  // load may still fill persistent L0: recovery does not change memory. Keep
  // age checks out of fill qualification for timing.
  //
  // Never fill on full flush or from a previously drop-marked response. MMIO,
  // LR, AMO, and cached responses invalidated by a store or DMA also cannot
  // fill. Use the launch-time issued_addr snapshot.
  logic coherent_response_bypass;
  if (1'b1) begin : gen_coherent_response_qualification
    (* keep = "true" *) logic [CachedSlots-1:0] slot_live, slot_bypass;
    (* keep = "true" *) logic fast_live, fast_bypass;
    for (genvar slot = 0; slot < CachedSlots; slot++) begin : gen_slot
      assign slot_live[slot] = cs_valid[slot] && !cs_drop[slot] && !cs_spec[slot] &&
          lq_valid[cs_idx[slot]];
      assign slot_bypass[slot] = slot_live[slot] && !cs_is_amo[slot];
    end
    assign fast_live = mem_outstanding && !drop_mem_response_pending && lq_valid[fast_idx];
    assign fast_bypass = fast_live && !fast_is_amo;
    assign cache_fill_response_valid = i_mem_read_valid && !i_flush_all &&
        (i_mem_read_is_cached ? slot_live[resp_slot] : fast_live);
    assign coherent_response_bypass = i_mem_read_valid && !mem_response_error &&
        (i_mem_read_is_cached ? slot_bypass[resp_slot] : fast_bypass);
`ifndef SYNTHESIS
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_response_live_exact : assert (cache_fill_response_valid ==
          (i_mem_read_valid && resp_outstanding && !i_flush_all && !resp_drop &&
           lq_valid[issued_idx]));
      p_response_bypass_select_exact : assert (coherent_response_bypass ==
          (i_mem_read_valid && resp_outstanding && !resp_drop && lq_valid[issued_idx] &&
           !issued_is_amo && !mem_response_error));
    end
`endif
  end
  // Only the uncached response needs Normal-PMA qualification. Classify
  // its retained address before the late cached/uncached response select,
  // rather than putting that select ahead of the full-width range checks.
  wire cache_fill_memory_type_ok = CACHE_UNCACHED_DATA || issued_is_cached ||
      (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
      fast_addr
  ) && !fast_line_invalidated && !fast_line_invalidate_now);
  // Per-source fill qualification supplies the L0 RAM write enables and
  // coherent valid bits. The default valid-bit path uses cache_fill_valid.
  logic cache_fill_if_slot, cache_fill_if_fast;
  // Each source's fill permission without the kill's compares.
  (* keep = "true" *) logic cache_fill_pre_slot, cache_fill_pre_fast;
  if (1'b1) begin : gen_coherent_fill_slot_permission
    // Prepare permission and invalidation independently for every slot;
    // the response id selects their single-bit results.
    (* keep = "true" *) logic [CachedSlots-1:0] slot_permission;
    for (genvar slot = 0; slot < CachedSlots; slot++) begin : gen_slot
      assign slot_permission[slot] = cs_valid[slot] && !cs_drop[slot] && !cs_spec[slot] &&
          lq_valid[cs_idx[slot]] && !cs_is_lr[slot] && !cs_is_amo[slot] && !cs_inval[slot];
    end
    assign cache_fill_pre_slot = !i_flush_all && slot_permission[resp_slot];
    assign cache_fill_if_slot = cache_fill_pre_slot && !resp_inval_now && !resp_coh_inval_now;
    // The response slot's invalidation compares, including whole zero blocks.
    // The L0 applies the kill at its write enables' last gate.
    assign cache_fill_cut = i_mem_read_is_cached ? (resp_inval_now || resp_coh_inval_now) :
        (!CACHE_UNCACHED_DATA && fast_line_invalidate_now);
    assign cache_fill_pre = i_mem_read_valid && !mem_response_error &&
        (i_mem_read_is_cached ? cache_fill_pre_slot : cache_fill_pre_fast);
`ifndef SYNTHESIS
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q) begin
      p_fill_slot_select_exact : assert (cache_fill_if_slot ==
          (cs_valid[resp_slot] && !i_flush_all && !cs_drop[resp_slot] && !cs_spec[resp_slot] &&
           lq_valid[cs_idx[resp_slot]] && !cs_is_lr[resp_slot] && !cs_is_amo[resp_slot] &&
           !(cs_inval[resp_slot] || cs_inval_now[resp_slot] || cs_coh_inval_now[resp_slot])));
    end
`endif
  end
  assign cache_fill_pre_fast = mem_outstanding && !i_flush_all && !drop_mem_response_pending &&
      lq_valid[fast_idx] && !fast_is_mmio && !fast_is_lr && !fast_is_amo &&
      (CACHE_UNCACHED_DATA || (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
      fast_addr
  ) && !fast_line_invalidated));
  // The undivided fast-path permission, for the checks below.
  assign cache_fill_if_fast = mem_outstanding && !i_flush_all && !drop_mem_response_pending &&
      lq_valid[fast_idx] && !fast_is_mmio && !fast_is_lr && !fast_is_amo &&
      (CACHE_UNCACHED_DATA || (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
      fast_addr
  ) && !fast_line_invalidated && !fast_line_invalidate_now));
  assign cache_fill_write = cache_fill_pre && !cache_fill_cut;
  assign cache_fill_valid = cache_fill_response_valid && cache_fill_memory_type_ok &&
      !mem_response_error &&
      !issued_is_mmio && !issued_is_lr && !issued_is_amo &&
      !(issued_is_cached && (issued_cached_line_invalidated || issued_cached_line_invalidate_now));
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb if (sim_reset_seen_q) begin
`else
  always @(posedge i_clk) if (sim_reset_seen_q) begin
`endif
    p_cache_fill_write_exact : assert (cache_fill_write == cache_fill_valid);
    p_cache_fill_split_exact : assert (cache_fill_write == (i_mem_read_valid &&
        !mem_response_error && (i_mem_read_is_cached ? cache_fill_if_slot : cache_fill_if_fast)));
  end
`endif
`ifdef F_LQ_NORMAL_FILL_POLICY_PROOF
  always_comb begin
    p_fill_policy_matches_selected_address :
    assert (cache_fill_memory_type_ok ==
        (CACHE_UNCACHED_DATA || issued_is_cached ||
         (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
        issued_addr
    ) && !fast_line_invalidated && !fast_line_invalidate_now)));
  end
`endif
  assign cache_fill_addr = issued_addr;
  assign cache_fill_data = i_mem_read_data;

  // L0 cache profile pulses (one cycle when the event fires)
  assign o_l0_hit = cache_hit_fast_path;
  assign o_l0_fill = cache_fill_valid;
  // Exposed for diagnostics: the wrapper partitions head wait cycles into
  // "load in flight" vs "load stuck on something else" with it.
  assign o_mem_outstanding = mem_outstanding || cs_any_q;

  // Capture AMO operands, address, and operation on response. Ordinary AMOs
  // spend one cycle in COMPUTE before writing. MIN/MAX captures .D and .W
  // unsigned relations and mode bits, then writes in the next cycle. Width
  // and signedness select from registered state.
  assign amo_minmax_selected_relation =
      amo_is_d_q ? amo_minmax_relation_d_q : amo_minmax_relation_w_q;
  assign amo_minmax_old_sign = amo_is_d_q ? amo_old_value[XLEN-1] : amo_old_value[31];
  assign amo_minmax_rs2_sign = amo_is_d_q ? amo_minmax_rs2_q[XLEN-1] : amo_minmax_rs2_q[31];

  // Signed values with different signs are ordered by the old operand's sign.
  // Otherwise unsigned ordering applies. For MAX, relation 00 alone is GT;
  // including the equality bit prevents !LT from selecting old on a tie.
  assign amo_minmax_select_old_active =
      (!amo_minmax_is_unsigned_q && (amo_minmax_old_sign != amo_minmax_rs2_sign)) ?
      (amo_minmax_old_sign ^ amo_minmax_is_max_q) :
      (amo_minmax_is_max_q ? ~|amo_minmax_selected_relation :
       amo_minmax_selected_relation[0]);

  always_comb begin
    amo_write_value = amo_write_data_q;
    if (amo_is_minmax_q) begin
      amo_write_value = amo_minmax_select_old_active ? amo_old_value : amo_minmax_rs2_q;
    end

    o_amo_mem_write_en        = 1'b0;
    o_amo_mem_write_addr      = '0;
    o_amo_mem_write_data      = '0;
    o_amo_mem_write_is_dword  = 1'b0;
    o_amo_mem_write_is_cached = 1'b0;

    if (amo_state == AMO_WRITE_ACTIVE) begin
      o_amo_mem_write_en = 1'b1;
      o_amo_mem_write_addr = amo_write_addr_q;
      // .W: word result replicated across the beat; the router's word-lane
      // strobes (from addr[2] + the is_dword flag) select the addressed half.
      // .D: the full doubleword with full-beat strobes.
      o_amo_mem_write_data = amo_is_d_q ? riscv_pkg::MemDataBits'(amo_write_value) :
          {(riscv_pkg::MemDataBits / 32) {amo_write_value[31:0]}};
      o_amo_mem_write_is_dword = amo_is_d_q;
      // Gated like the address: idle presents zero, active presents the
      // decode of the held address (the router qualifies every use with en).
      o_amo_mem_write_is_cached = amo_write_is_cached_q;
    end
  end

  // Drive load unit inputs from the entry awaiting response (memory path)
  always_comb begin
    // Use issued_* controls without response qualification for timing.
    // Consumers qualify extracted results with their write/capture enables.
    lu_is_byte     = (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_BYTE);
    lu_is_half     = (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_HALF);
    lu_is_unsigned = !issued_sign_ext;
    lu_addr        = issued_addr;
    lu_raw_data    = i_mem_read_data;
  end

  // ===========================================================================
  // CDB Broadcast Logic
  // ===========================================================================
  // Bits 31:16 of a NaN-boxed FP load below double width: the loaded bits for
  // FLW, all ones for FLH (Zfhmin), whose halfword the load unit zero-extends.
  function automatic logic [15:0] fp_box_upper16(input logic [1:0] size,
                                                 input logic [15:0] loaded);
    fp_box_upper16 = (riscv_pkg::mem_size_e'(size) == riscv_pkg::MEM_SIZE_HALF) ? 16'hFFFF : loaded;
  endfunction

  // Register the Phase A result before the MEM adapter for timing.

  // Qualify valid and capture enable, leaving invalid payloads unspecified.
  always_comb begin
    issue_cdb_result = '0;
    issue_cdb_result.valid = issue_cdb_found && !i_flush_en;
    issue_cdb_result.tag = lq_rob_tag[issue_cdb_idx];

    if (MEM_RESPONSE_ERRORS && lq_response_error[issue_cdb_idx]) begin
      issue_cdb_result.exception = 1'b1;
      issue_cdb_result.exc_cause = riscv_pkg::exc_cause_t'(
          lq_is_amo[issue_cdb_idx] ? riscv_pkg::ExcStoreAccessFault :
                                   riscv_pkg::ExcLoadAccessFault);
      // The value stays zero; see o_fu_complete_bus_error.
      issue_cdb_result.value = '0;
    end else if (riscv_pkg::mem_size_e'(lq_size_issue_cdb_rd) == riscv_pkg::MEM_SIZE_DOUBLE) begin
      // FLD/RV64 LD: the beat from the LUTRAM, written zero-extended to ValW
      issue_cdb_result.value = lq_data_rd;
    end else if (lq_is_fp[issue_cdb_idx]) begin
      // FLW: NaN-box the stored 32-bit word; FLH: the stored halfword
      issue_cdb_result.value = ValW'({
        32'hFFFF_FFFF,
        fp_box_upper16(lq_size_issue_cdb_rd, lq_data_rd[31:16]),
        lq_data_rd[15:0]
      });
    end else begin
      // INT load: stored value is already zero-extended into ValW
      issue_cdb_result.value = lq_data_rd;
    end
  end

  assign cdb_stage_result_flushed = i_flush_en && cdb_stage_valid &&
      (flush_all_entries || is_younger(
      cdb_stage_data.tag, i_flush_tag, i_rob_head_tag
  ));
  assign cdb_stage_slot_available = !cdb_stage_valid || i_result_accepted;
  assign issue_cdb_fire = issue_cdb_result.valid && cdb_stage_slot_available;

  // The wrapper's CDB arbiter suppresses full-flush broadcasts.
  // Invalid payloads do not require full-flush qualification.
  always_comb begin
    o_fu_complete       = cdb_stage_data;
    o_fu_complete.valid = cdb_stage_valid && !i_flush_en;
  end
  assign o_fu_complete_staged = cdb_stage_valid;
  assign o_fu_complete_bus_error = cdb_stage_bus_error_q;

  // ===========================================================================
  // Completion Fast-Path Bypass
  // ===========================================================================
  // Complete directly into an available cdb_stage when Phase A is idle.
  // Responses, hits, and forwards otherwise use the data-valid path; faults
  // wait in staging. Nonfaulting AMOs complete through data RAM after writing.
  // All load sizes, including LD, FLD, and LR.D, can bypass.
  logic resp_bypass_fire;
  logic cache_hit_bypass_fire;
  logic bypass_fire;
  logic [IdxWidth-1:0] bypass_idx;
  logic [ReorderBufferTagWidth-1:0] bypass_tag;
  logic [ValW-1:0] bypass_value;
  logic [ValW-1:0] resp_bypass_value;
  logic [ValW-1:0] cache_hit_bypass_value;

  // A bypass cannot fire during a partial flush. Its response predicate
  // therefore does not need the age-dependent issued_entry_flushed term,
  // which itself implies i_flush_en. Full-flush, stale-response and live-tracker
  // checks remain in cache_fill_response_valid, exactly as in acceptance.
  if (1'b1) begin : gen_coherent_response_bypass
    assign resp_bypass_ok = !i_flush_all && coherent_response_bypass;
  end

  assign resp_bypass_fire = cdb_stage_slot_available && !issue_cdb_fire &&
                            resp_bypass_ok && !i_flush_en;

`ifdef F_LQ_RESPONSE_BYPASS_PROOF
  always_comb begin
    p_cached_store_compare : assert (resp_inval_now == cs_inval_now[resp_slot]);
    p_fast_store_compare : assert (fast_line_invalidate_now ==
        (i_cache_invalidate_valid && cache_invalidate_addr[XLEN-1:6] == fast_addr[XLEN-1:6] &&
         (i_cache_invalidate_block || cache_invalidate_addr[5:3] == fast_addr[5:3])));
    p_response_bypass_flush_factoring :
    assert (resp_bypass_fire ==
        (cdb_stage_slot_available && !issue_cdb_fire && accept_mem_response &&
         !issued_is_amo && !mem_response_error && !i_flush_en));
  end
`endif

  assign misalign_bypass_fire = cdb_stage_slot_available && !issue_cdb_fire &&
                                !resp_bypass_fire && sq_check_misaligned && !i_flush_en;

  // Payload selects omit grant and flush terms implied by the capture enable.
  // A bypass capture requires an available stage, no Phase-A result, and no
  // partial flush. Full flush clears cdb_stage_valid on the capture edge, so
  // response data selection may omit it too. Outside capture, data is unused.
  // State transitions still use fully qualified fires.
  logic resp_bypass_data_sel;
  logic misalign_bypass_data_sel;
  if (1'b1) begin : gen_coherent_response_data_select
    assign resp_bypass_data_sel = coherent_response_bypass;
  end
  if (1'b1) begin : gen_coherent_bypass_payload
    assign misalign_bypass_data_sel = !resp_bypass_data_sel && coherent_address_fault;
  end

  // cache_hit_fast_path is already flush-gated at its own assign.
  (* keep = "true" *) logic cache_hit_bypass_eligible;
  assign cache_hit_bypass_eligible = cdb_stage_slot_available && !issue_cdb_fire &&
      !resp_bypass_fire && !misalign_bypass_fire && cache_hit_eligible;
  assign cache_hit_bypass_fire = cache_lookup_hit && cache_hit_bypass_eligible;

  // Forward directly into cdb_stage, including FLD's full beat. Forwarding
  // and an L0 hit are exclusive: forwarding needs an older store and a
  // forwardable match, while an L0 hit needs a proven or probed miss.
  // Partial flush disables bypass; surviving entries use the data-valid path.
  logic fwd_bypass_fire;
  assign fwd_bypass_fire = cdb_stage_slot_available && !issue_cdb_fire &&
                           !resp_bypass_fire && !misalign_bypass_fire &&
                           sq_do_forward && !i_flush_en;

  // Any eligible source can fill an available stage when Phase A is idle.
  wire completion_ready = cdb_stage_slot_available && !i_flush_en;
  wire bypass_source;
  lq_bypass_source u_bypass_source (
      .i_flush_all(i_flush_all),
      .i_response(coherent_response_bypass),
      .i_fault(sq_check_misaligned),
      .i_forward(sq_do_forward),
      .i_hit(cache_hit_fast_path),
      .o_source(bypass_source)
  );
  assign bypass_fire = completion_ready && !issue_cdb_found && bypass_source;

  // Mirror issue_cdb_result formatting, but sourced from the response-side
  // signals (lu_data_out / lu_cache_out / image beat) instead of the LUTRAM.
  always_comb begin
    if (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_DOUBLE) begin
      // LD / FLD / LR.D: preserve all 64 response bits, including FP payloads.
      // RVY: an LY takes the whole granule and its tag.
      resp_bypass_value = (riscv_pkg::RVY && issued_is_cap) ? resp_cap_value :
          ValW'(i_mem_read_data);
    end else if (issued_is_fp) begin
      // FLW: NaN-box the addressed raw word (lu_data_out's word arm); FLH:
      // the addressed halfword
      resp_bypass_value = ValW'({
        32'hFFFF_FFFF, fp_box_upper16(issued_size, lu_data_out[31:16]), lu_data_out[15:0]
      });
    end else begin
      // INT / LR: load_unit already selected the lane and extension
      resp_bypass_value = ValW'(lu_data_out);
    end
  end

  always_comb begin
    if (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE) begin
      // FLD from L0: the full cached dword line
      cache_hit_bypass_value = ValW'(cache_lookup_data);
    end else if (sq_check_is_fp_q) begin
      // FLW/FLH from L0: NaN-box the addressed word or half of the cached beat
      cache_hit_bypass_value = ValW'({
        32'hFFFF_FFFF, fp_box_upper16(sq_check_size_q, lu_cache_out[31:16]), lu_cache_out[15:0]
      });
    end else begin
      // INT from L0: cache-path load_unit already did byte/half extract
      cache_hit_bypass_value = ValW'(lu_cache_out);
    end
  end

  // Forward-bypass payload: mirrors the forward write-port formatting.
  logic [ValW-1:0] fwd_bypass_value;
  always_comb begin
    if (sq_check_size_q == riscv_pkg::MEM_SIZE_DOUBLE) begin
      // FLD from FSD, LD from SD: the 64-bit memory image from the SQ. The
      // forwarded word is ValW wide; a scalar load takes the memory width.
      // RVY: an LY forwards only from an SY of its granule and takes the
      // granule and its stored tag.
      fwd_bypass_value = (riscv_pkg::RVY && staged_is_cap) ? fwd_cap_value :
          ValW'(i_sq_forward.data[riscv_pkg::MemDataBits-1:0]);
    end else if (sq_check_is_fp_q) begin
      // FLW/FLH: NaN-box the addressed word or half of the forwarded image
      fwd_bypass_value = ValW'({
        32'hFFFF_FFFF, fp_box_upper16(sq_check_size_q, lu_fwd_out[31:16]), lu_fwd_out[15:0]
      });
    end else begin
      // INT: fwd-path load_unit already did byte/half extract + extension
      fwd_bypass_value = ValW'(lu_fwd_out);
    end
  end

  // Payload D-mux selects use the reduced data-select forms (see the comment
  // above): identical to the fire-based selects whenever a capture happens,
  // don't-care otherwise.
  assign bypass_idx = resp_bypass_data_sel ? issued_idx : sq_check_idx;
  assign bypass_tag = resp_bypass_data_sel ? issued_rob_tag : sq_check_rob_tag_q;
  // The early issue tags need only the capture decision. A queued
  // completion takes priority but also fires, so it need not mask the
  // other sources. Prepare tag match, permission and availability while
  // the L0 reads its valid bit. Only that bit reaches the last gate.
  (* keep = "true" *) logic tag_fire_without_hit, tag_hit_ready;
  assign tag_fire_without_hit = completion_ready &&
      (issue_cdb_found || resp_bypass_ok || sq_check_misaligned || sq_do_forward);
  assign tag_hit_ready = completion_ready && cache_hit_eligible && cache_lookup_match;
  // Separate the issue tag selects from the queue's payload enables.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true" *)
`endif
  logic issue_tag_capture;
`ifdef FROST_XILINX_PRIMS
  (* keep = "true", dont_touch = "true" *)
`endif
  logic cdb_stage_capture;
  assign issue_tag_capture = tag_fire_without_hit || (cache_lookup_valid && tag_hit_ready);
  assign cdb_stage_capture = tag_fire_without_hit || (cache_lookup_valid && tag_hit_ready);
  assign o_fu_complete_tag_fire = issue_tag_capture;
`ifdef F_LQ_RESPONSE_BYPASS_PROOF
  always_comb begin
    p_tag_capture_exact :
    assert ({o_fu_complete_tag_fire, cdb_stage_capture} == {2{issue_cdb_fire || bypass_fire}});
  end
`endif
  assign o_fu_complete_tag_fired = issue_cdb_found ? issue_cdb_result.tag : bypass_tag;
  assign o_fu_complete_tag_next = o_fu_complete_tag_fire ? o_fu_complete_tag_fired :
      cdb_stage_data.tag;
  // A faulting load (misaligned, outside the physical map, or with a parked
  // translation fault) raises an exception instead of producing a register
  // result, so its CDB value slot is free to carry the faulting address.
  // The ROB forwards this as the trap value (xtval) at trap entry.
  // sq_do_forward is fully qualified at its own assign and disjoint from
  // cache_hit_fast_path, so it distinguishes the two sq_check-sourced arms.
  assign bypass_value =
      misalign_bypass_data_sel ? {{(ValW - XLEN) {1'b0}}, sq_check_addr_q} :
      resp_bypass_data_sel ? resp_bypass_value :
      sq_do_forward ? fwd_bypass_value :
      cache_hit_bypass_value;

  // Prepare the independent fault/cache arm before selecting late response
  // and forwarding data. Preserve priority: issue > response > fault > forward/cache.
  (* keep = "true" *) logic [ValW-1:0] cdb_value_other;
  (* keep = "true" *) logic cdb_value_select_response;
  (* keep = "true" *) logic cdb_value_select_forward;
  logic [ValW-1:0] cdb_value_next;
  assign cdb_value_other = issue_cdb_found ? issue_cdb_result.value :
      coherent_address_fault ? {{(ValW - XLEN) {1'b0}}, sq_check_addr_q} :
      cache_hit_bypass_value;
  assign cdb_value_select_response = !issue_cdb_found && resp_bypass_data_sel;
  assign cdb_value_select_forward = !issue_cdb_found &&
      !coherent_address_fault && coherent_forward_ok;
`ifdef FROST_XILINX_PRIMS
  for (genvar value_bit = 0; value_bit < ValW; value_bit++) begin : gen_cdb_value
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'hf0f0ccaa)
    ) u_select (
        .I0(cdb_value_other[value_bit]),
        .I1(fwd_bypass_value[value_bit]),
        .I2(resp_bypass_value[value_bit]),
        .I3(cdb_value_select_forward),
        .I4(cdb_value_select_response),
        .O (cdb_value_next[value_bit])
    );
  end
`else
  assign cdb_value_next = cdb_value_select_response ? resp_bypass_value :
      cdb_value_select_forward ? fwd_bypass_value : cdb_value_other;
`endif

`ifndef SYNTHESIS
  if (1'b1) begin : gen_coherent_bypass_payload_check
    always_ff @(posedge i_clk) if (sim_reset_seen_q) begin
      if (issue_cdb_fire || bypass_fire) begin
        p_coherent_cdb_value_exact : assert (cdb_value_next ==
            (issue_cdb_found ? issue_cdb_result.value :
             (!resp_bypass_data_sel && sq_check_misaligned) ?
             {{(ValW - XLEN) {1'b0}}, sq_check_addr_q} :
             resp_bypass_data_sel ? resp_bypass_value :
             sq_do_forward ? fwd_bypass_value : cache_hit_bypass_value));
        if (!issue_cdb_found) begin
          p_coherent_cdb_fault_exact : assert (misalign_bypass_data_sel ==
              (!resp_bypass_data_sel && sq_check_misaligned));
          if (misalign_bypass_data_sel) begin
            p_coherent_cdb_cause_exact : assert (
                lq_bypass_cause(riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q),
                    !sq_check_pma_ok, sq_check_is_amo_q) ==
                lq_bypass_cause(riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q),
                    sq_check_pma_fault, sq_check_is_amo_q));
          end
        end
      end
    end
  end
`endif
`ifdef F_LQ_RESPONSE_FINAL_PROOF
`ifdef F_LQ_RAM_PAYLOAD_PROOF
  // Independent little-endian reference for every aligned integer load.
  // Shift the beat first, then extend the selected low field. Check both
  // bypass values and the corresponding RAM write payloads.
  function automatic logic [riscv_pkg::FLEN-1:0] f_int_load(
      input logic [63:0] beat, input logic [2:0] offset, input riscv_pkg::mem_size_e size,
      input logic sign_ext);
    logic [63:0] lane;
    lane = beat >> {offset, 3'b000};
    case (size)
      riscv_pkg::MEM_SIZE_BYTE: f_int_load = {{56{sign_ext && lane[7]}}, lane[7:0]};
      riscv_pkg::MEM_SIZE_HALF: f_int_load = {{48{sign_ext && lane[15]}}, lane[15:0]};
      riscv_pkg::MEM_SIZE_WORD: f_int_load = {{32{sign_ext && lane[31]}}, lane[31:0]};
      default: f_int_load = lane;
    endcase
  endfunction

  wire [riscv_pkg::FLEN-1:0] f_hit_value = f_int_load(
      cache_lookup_data, sq_check_addr_q[2:0], sq_check_size_q, sq_check_sign_ext_q);
  wire [riscv_pkg::FLEN-1:0] f_read_value = f_int_load(i_mem_read_data, issued_addr[2:0],
      riscv_pkg::mem_size_e'(issued_size), issued_sign_ext);
  always_comb begin
    if (!sq_check_is_fp_q && !is_load_misaligned(sq_check_size_q, sq_check_addr_q))
      p_hit_extension : assert (cache_hit_bypass_value == f_hit_value &&
          (!(|ram_cache_payload_select) || ram_sq_payload == f_hit_value));
    if (!issued_is_fp && !is_load_misaligned(riscv_pkg::mem_size_e'(issued_size), issued_addr))
      p_read_extension : assert (resp_bypass_value == f_read_value &&
          lq_data_wd[0] == f_read_value);
  end
`endif
  always_comb begin
    if (issue_cdb_fire || bypass_fire)
    p_response_final_mux_exact :
    assert (cdb_value_next == (issue_cdb_found ? issue_cdb_result.value : bypass_value));
  end
`endif

  // Free the entry when cdb_stage captures its result. Bypass frees it without
  // an intervening data_valid cycle.
  assign free_entry_en  = issue_cdb_fire || bypass_fire;
  assign free_entry_idx = issue_cdb_fire ? issue_cdb_idx : bypass_idx;

  logic [DEPTH-1:0] coherent_free_entry;
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_coherent_free_entry
    wire issue_match = issue_cdb_idx == IdxWidth'(entry);
    wire response_match = issued_idx == IdxWidth'(entry);
    wire staged_match = sq_check_idx == IdxWidth'(entry);
    wire bypass_match = resp_bypass_data_sel ? response_match : staged_match;
    lq_entry_release u_release (
        .i_ready(completion_ready),
        .i_issue_found(issue_cdb_found),
        .i_issue_match(issue_match),
        .i_bypass_match(bypass_match),
        .i_bypass_source(bypass_source),
        .o_release(coherent_free_entry[entry])
    );
  end
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  if (sim_reset_seen_q) begin
`ifndef FORMAL
    p_cdb_capture_exact : assert (cdb_stage_capture == (issue_cdb_fire || bypass_fire));
`endif
    p_free_mask_exact : assert (coherent_free_entry ==
        (free_entry_en ? (DEPTH'(1) << free_entry_idx) : '0));
  end
`endif

  // ===========================================================================
  // Allocation Search
  // ===========================================================================
  // Reuse holes by searching from tail_ptr. Rotate the free mask, merge the
  // first two free offsets in a balanced tree, then add them back to tail.
  logic [DEPTH-1:0] lq_free_mask;
  logic [DEPTH-1:0] lq_free_rotated;
  logic [IdxWidth-1:0] lq_first_free_offset;
  logic lq_first_free_found;

  assign lq_free_mask = ~lq_valid;

  always_comb begin
    for (int unsigned i = 0; i < DEPTH; i++) begin
      lq_free_rotated[i] = lq_free_mask[(32'(i)+32'(tail_ptr[IdxWidth-1:0]))%DEPTH];
    end
  end

  // Heap layout: root [0], children of node n at [2*n+1]/[2*n+2], and padded
  // leaves at [AllocTreeLeaves-1 .. 2*AllocTreeLeaves-2]. A merge takes the
  // left subtree's first two entries when available, otherwise fills from the
  // right subtree. This preserves ascending tail-relative order exactly in
  // ceil(log2(DEPTH)) merge levels.
  localparam int unsigned AllocTreeLeaves = 1 << $clog2(DEPTH);
  localparam int unsigned AllocTreeNodes  = 2 * AllocTreeLeaves - 1;
  logic [AllocTreeNodes-1:0] lq_free_tree_any;
  logic [AllocTreeNodes-1:0] lq_free_tree_second_found;
  logic [      IdxWidth-1:0] lq_free_tree_first_idx    [AllocTreeNodes];
  logic [      IdxWidth-1:0] lq_free_tree_second_idx   [AllocTreeNodes];
  logic [      IdxWidth-1:0] lq_second_free_offset;
  logic                      lq_second_free_found;

  for (genvar leaf = 0; leaf < AllocTreeLeaves; leaf++) begin : gen_lq_free_leaf
    localparam int unsigned LeafNode = AllocTreeLeaves - 1 + leaf;
    if (leaf < DEPTH) begin : gen_real_leaf
      assign lq_free_tree_any[LeafNode] = lq_free_rotated[leaf];
      assign lq_free_tree_first_idx[LeafNode] = lq_free_rotated[leaf] ? IdxWidth'(leaf) : '0;
    end else begin : gen_padding_leaf
      assign lq_free_tree_any[LeafNode] = 1'b0;
      assign lq_free_tree_first_idx[LeafNode] = '0;
    end
    assign lq_free_tree_second_found[LeafNode] = 1'b0;
    assign lq_free_tree_second_idx[LeafNode]   = '0;
  end

  for (genvar node = 0; node < AllocTreeLeaves - 1; node++) begin : gen_lq_free_merge
    localparam int unsigned LeftNode  = 2 * node + 1;
    localparam int unsigned RightNode = 2 * node + 2;

    assign lq_free_tree_any[node] = lq_free_tree_any[LeftNode] || lq_free_tree_any[RightNode];
    assign lq_free_tree_first_idx[node] =
        lq_free_tree_any[LeftNode] ? lq_free_tree_first_idx[LeftNode] :
        lq_free_tree_first_idx[RightNode];
    assign lq_free_tree_second_found[node] =
        lq_free_tree_second_found[LeftNode] ||
        (lq_free_tree_any[LeftNode] && lq_free_tree_any[RightNode]) ||
        lq_free_tree_second_found[RightNode];
    assign lq_free_tree_second_idx[node] =
        lq_free_tree_second_found[LeftNode] ? lq_free_tree_second_idx[LeftNode] :
        lq_free_tree_any[LeftNode] ? lq_free_tree_first_idx[RightNode] :
        lq_free_tree_second_idx[RightNode];
  end

  assign lq_first_free_found   = lq_free_tree_any[0];
  assign lq_first_free_offset  = lq_free_tree_first_idx[0];
  assign lq_second_free_found  = lq_free_tree_second_found[0];
  assign lq_second_free_offset = lq_free_tree_second_idx[0];

`ifndef SYNTHESIS
  // Compare both tree outputs with a serial scan for any free-mask pattern.
  logic [IdxWidth-1:0] lq_first_free_offset_reference;
  logic [IdxWidth-1:0] lq_second_free_offset_reference;
  logic lq_first_free_found_reference;
  logic lq_second_free_found_reference;
  always_comb begin
    lq_first_free_offset_reference  = '0;
    lq_first_free_found_reference   = 1'b0;
    lq_second_free_offset_reference = '0;
    lq_second_free_found_reference  = 1'b0;
    for (int i = 0; i < DEPTH; i++) begin
      if (lq_free_rotated[i]) begin
        if (!lq_first_free_found_reference) begin
          lq_first_free_offset_reference = IdxWidth'(i);
          lq_first_free_found_reference  = 1'b1;
        end else if (!lq_second_free_found_reference) begin
          lq_second_free_offset_reference = IdxWidth'(i);
          lq_second_free_found_reference  = 1'b1;
        end
      end
    end

  end

  // Sample on the clock edge to avoid intermediate delta-cycle tree values.
  always_ff @(posedge i_clk) if (sim_reset_seen_q) begin
    // Proofs have no unknown bits, so they check these in every state.
`ifndef FORMAL
    if (!$isunknown(lq_free_rotated))
`endif
    begin
      p_lq_first_free_tree_found_exact :
      assert (lq_first_free_found == lq_first_free_found_reference);
      p_lq_second_free_tree_found_exact :
      assert (lq_second_free_found == lq_second_free_found_reference);
      if (lq_first_free_found_reference) begin
        p_lq_first_free_tree_offset_exact :
        assert (lq_first_free_offset == lq_first_free_offset_reference);
      end
      if (lq_second_free_found_reference) begin
        p_lq_second_free_tree_offset_exact :
        assert (lq_second_free_offset == lq_second_free_offset_reference);
      end
    end
  end
`endif

  assign alloc_target   = tail_ptr + PtrWidth'({1'b0, lq_first_free_offset});
  assign alloc_target_2 = tail_ptr + PtrWidth'({1'b0, lq_second_free_offset});

  // Precompute allocation masks for each search origin, then select with the
  // cursor for timing. The tree supplies binary indices. Masks exist only
  // when enough free entries exist, so they include room qualification.
  function automatic logic [DEPTH-1:0] cyclic_before_mask(input int start, input int stop);
    cyclic_before_mask = '0;
    for (int step = 0; step < DEPTH; step++) begin
      if (step < ((stop + DEPTH - start) % DEPTH)) cyclic_before_mask[(start+step)%DEPTH] = 1'b1;
    end
  endfunction
  (* keep = "true" *) logic [DEPTH-1:0][DEPTH-1:0] first_free_by_start, second_free_by_start;
  for (genvar start = 0; start < DEPTH; start++) begin : gen_alloc_origin
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      localparam logic [DEPTH-1:0] BeforeMask = cyclic_before_mask(start, entry);
      logic [DEPTH-1:0] one_free_terms;
      for (genvar lower = 0; lower < DEPTH; lower++) begin : gen_lower
        if (BeforeMask[lower]) begin : gen_preceding
          assign one_free_terms[lower] = !lq_valid[lower] &&
              (&(lq_valid | ~BeforeMask | (DEPTH'(1) << lower)));
        end else begin : gen_other
          assign one_free_terms[lower] = 1'b0;
        end
      end
      assign first_free_by_start[start][entry]  = !lq_valid[entry] && (&(lq_valid | ~BeforeMask));
      assign second_free_by_start[start][entry] = !lq_valid[entry] && (|one_free_terms);
    end
  end

  // One-hot decodes of the tree search: the reference the parallel masks are
  // checked against. Only the masks below drive the allocation pulses.
  always_comb begin
    first_target_oh                                = '0;
    second_target_oh                               = '0;
    first_target_oh[alloc_target[IdxWidth-1:0]]    = 1'b1;
    second_target_oh[alloc_target_2[IdxWidth-1:0]] = 1'b1;
  end
  assign first_room_oh  = first_free_by_start[tail_ptr[IdxWidth-1:0]] & {DEPTH{alloc_flush_ok}};
  assign second_room_oh = second_free_by_start[tail_ptr[IdxWidth-1:0]] & {DEPTH{alloc_flush_ok}};
`ifdef F_LQ_ALLOC_MASK_PROOF
  always_comb begin
    p_first_room_exact : assert (first_room_oh == (first_target_oh & {DEPTH{alloc_room_1}}));
    p_second_room_exact : assert (second_room_oh == (second_target_oh & {DEPTH{alloc_room_2}}));
  end
`endif
  assign slot1_alloc_oh = first_room_oh & {DEPTH{i_alloc.valid}};
  assign slot2_alloc_oh = i_alloc.valid ? (second_room_oh & {DEPTH{i_alloc_2.valid}})
                                        : (first_room_oh & {DEPTH{i_alloc_2.valid}});
  assign alloc_oh = (first_room_oh & {DEPTH{i_alloc.valid || i_alloc_2.valid}}) |
                    (second_room_oh & {DEPTH{i_alloc.valid && i_alloc_2.valid}});

`ifndef SYNTHESIS
  // Enable-then-steer reference for the expanded pulses above: the slot-2
  // enable chooses its room behind the slot-1 enable, and the slot-2 pulse is
  // steered by that enable.  Simulation and formal compare both forms.
  logic slot2_alloc_en_reference;
  logic [DEPTH-1:0] slot2_alloc_oh_reference;
  assign slot2_alloc_en_reference = i_alloc_2.valid && alloc_flush_ok &&
                                    (slot1_alloc_en ? !full_for_2 : !full);
  assign slot2_alloc_oh_reference = (slot1_alloc_en ? second_target_oh : first_target_oh) &
                                    {DEPTH{slot2_alloc_en_reference}};
`endif

  // Update control flops each cycle for timing. sq_check_pending qualifies
  // sideband state; completion clears it and the next capture replaces the
  // stale sideband values.
  logic sq_check_pending_next;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) sq_check_pending_copy <= '0;
    else sq_check_pending_copy <= {3{sq_check_pending_next}};
  end
`ifndef SYNTHESIS
  // The copies share next state; sequential checks start after local reset.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) reset_seen_q <= 1'b1;
    if (reset_seen_q) begin
`ifndef FORMAL
      if ($past(!i_rst_n || i_flush_all))
        p_sq_exclusion_match_cleared : assert (addr_update_pre_match_q == '0);
`endif
      p_sq_check_pending_copies_match : assert (sq_check_pending_copy == {3{sq_check_pending}});
      p_sq_check_payload_en_copies_match :
      assert ({sq_check_payload_en_b, sq_check_payload_en_c, sq_check_payload_en_d} ==
              {3{sq_check_payload_en}});
    end
  end
`endif
  logic sq_check_no_older_store_next, sq_check_phase2_next;
  logic sq_check_flushed;
  assign sq_check_flushed = i_flush_en && sq_check_pending && (flush_all_entries || is_younger(
      sq_check_rob_tag_q, i_flush_tag, i_rob_head_tag
  ));

  // Capture requires !i_flush_en. A full flush can still capture payload
  // but resets all control bits. Keep their next-state paths independent.
  logic sq_check_stage_clears;
  assign sq_check_stage_clears = sq_check_pending &&
      (!sq_check_entry_valid || cache_hit_fast_path || sq_do_forward ||
       launch_mem_issue || probe_settle || misalign_bypass_fire || older_amo_write_pending);

  logic sq_exclude_hit;
  logic [DEPTH-1:0] stored_clear_q;
  // Only initialize the two existing staged bits. In particular the late
  // take still selects prepared data and the empty-SQ indication elsewhere
  // retains its original meaning (including the write buffer).
  wire sq_capture_clear;
  if (CACHE_NORMAL_MEMORY) begin : gen_sq_exclusion
    // Prepare the beat exclusions one edge early. Qualify each pre-match
    // alongside the key lookup, without waiting for the issue winner. The
    // two size bits encode log2(bytes), giving masks 000, 001, 011 and 111.
    // RVY: a capability load reads its whole granule, two keys, so it is
    // no plain load and always probes.
    wire [DEPTH-1:0] plain_load = ~(lq_is_fp | lq_is_amo | lq_is_lr |
                                    (riscv_pkg::RVY ? lq_is_cap : '0));
    logic [DEPTH-1:0] aligned_match;
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_aligned_match
      wire [MemSizeWidth-1:0] size = lq_size[entry];
      wire [2:0] align_mask = {&size, size[1], |size};
      assign aligned_match[entry] = addr_update_pre_match_q[entry] &&
          !(|(i_addr_update.address[2:0] & align_mask));
    end
    logic sq_exclude_clear, wbuf_clear;
    lq_sq_exclusion #(
        .DEPTH(DEPTH)
    ) u_exclusion (
        .i_clk,
        .i_rst_n,
        .i_flush_all,
        .i_live(lq_valid),
        .i_plain_load(plain_load),
        .i_sq_live(i_sq_exclude_live),
        .i_sq_single(i_sq_exclude_single),
        .i_sq_key(i_sq_exclude_key),
        .i_match(aligned_match),
        .i_key(i_addr_update.address[8:3]),
        .o_clear(sq_exclude_clear),
        .i_wbuf_present_a,
        .i_wbuf_present_b,
        .i_wbuf_block,
        .o_wbuf_clear(wbuf_clear)
    );
    // Both queues and the buffer use physical addresses. Sv39 preserves every
    // key bit [8:3], so aliases of a beat always match both groups.
    wire cached_load = CACHED_TIER_EN && coherent_update_class[0] &&
        riscv_pkg::pma_cached_ok(i_addr_update.address);
    // Alignment is part of the pre-match. Join the beat's miss in the SQ and
    // in the write buffer to the region checks. The region and fault may
    // arrive in either order. Keep the refusal separate for both capture
    // and storage. A refused address never earns an exclusion.
    (* keep = "true" *) wire update_prechecked, update_refused;
    assign update_prechecked = sq_exclude_clear && wbuf_clear && !i_addr_update.is_mmio &&
        (coherent_update_class[3] || cached_load);
    assign update_refused = i_addr_update.fault_kind != riscv_pkg::DFAULT_NONE;
    wire update_clear = update_prechecked && !update_refused;
    (* keep = "true" *) wire [DEPTH-1:0] stored_clear_set;
    assign stored_clear_set = addr_update_pre_match_q &
        {DEPTH{i_addr_update.valid && update_prechecked}};

    // A negative stays true for the life of this load. No later dispatch
    // creates an older store. An older store that enters the write buffer
    // later was in the SQ at this comparison with a known, different beat, and
    // it keeps that beat, so capture does not look at the buffer again. Save
    // the result if the address waits in the queue.
    always_ff @(posedge i_clk) begin
      for (int e = 0; e < DEPTH; e++) begin
        if (!i_rst_n || i_flush_all || !lq_valid[e]) stored_clear_q[e] <= 1'b0;
        else if (!lq_addr_valid[e])
          stored_clear_q[e] <= stored_clear_set[e] && !update_refused;
      end
    end
    // Require a negative for *every* possible winner. Counting even a
    // blocked competitor can only fall back to the normal probe. Neither
    // the late winner nor the live committed-drain decision feeds this test.
    wire [DEPTH-1:0] stored_waiting = lq_valid & lq_addr_valid & ~lq_issued & ~lq_data_valid &
        ~sq_check_in_flight_mask;
    (* keep = "true" *) wire stored_candidates_clear;
    assign stored_candidates_clear = !(|(stored_waiting & ~stored_clear_q));
    assign sq_exclude_hit = stored_candidates_clear && (!i_addr_update.valid || update_clear);
    // Decide the cases independent of the new address first. Either late
    // result can then block the update in the same gate as the stage take.
    (* keep = "true" *) wire clear_without_update;
    assign clear_without_update = i_sq_empty || (stored_candidates_clear && !i_addr_update.valid);
    assign sq_capture_clear = clear_without_update ||
        (stored_candidates_clear && update_prechecked && !update_refused);
`ifdef FROST_RVY
`ifdef COHERENT_LQ_PARKED_PROOF
    // Check the live choice and the value each entry saves for a later pick
    // against the incoming fault and beat. Both take the refusal in their own
    // last gate, so compare the drivers themselves: the staged bits' input now
    // and the saved bits after the edge that loads them.
    wire blocked = i_addr_update.fault_kind != riscv_pkg::DFAULT_NONE ||
        i_addr_update.is_mmio || !(coherent_update_class[3] || cached_load) ||
        !sq_exclude_clear || !wbuf_clear;
    wire choice_blocked = |(stored_waiting & ~stored_clear_q) || (i_addr_update.valid && blocked);
    logic f_saved_valid = 1'b0;
    logic [DEPTH-1:0] f_saved_clear;
    always_ff @(posedge i_clk) begin
      f_saved_valid <= 1'b1;
      for (int e = 0; e < DEPTH; e++) begin
        if (!i_rst_n || i_flush_all || !lq_valid[e]) f_saved_clear[e] <= 1'b0;
        else if (lq_addr_valid[e]) f_saved_clear[e] <= stored_clear_q[e];
        else f_saved_clear[e] <= i_addr_update.valid && addr_update_pre_match_q[e] && !blocked;
      end
    end
    always_comb
      p_parked_fault_exclusion_exact :
      assert (update_clear == !blocked && sq_exclude_hit == !choice_blocked &&
          sq_capture_clear == (i_sq_empty || !choice_blocked) &&
          (!f_saved_valid || stored_clear_q == f_saved_clear));
`endif
`endif
  end else begin : gen_no_sq_exclusion
    assign sq_exclude_hit = 1'b0;
    assign stored_clear_q = '0;
    assign sq_capture_clear = i_sq_empty;
  end

  if (1'b1) begin : gen_coherent_stage_control
    wire take = coherent_stage_take[0];
    wire stage_clear = coherent_stage_clear;
    wire probe = coherent_probe_ok && !coherent_local_hold && !i_flush_all && !i_flush_en &&
        !drop_mem_response_pending;
`ifdef FROST_RVY
    // Form both phase choices before the clear arrives. A replacement
    // starts in phase two only if its own exclusion check succeeded.
    (* keep = "true" *) wire pending_live, phase_live, phase_advance;
    assign pending_live = sq_check_pending && !sq_check_flushed;
    assign phase_live = sq_check_phase2 && !sq_check_flushed;
    assign phase_advance = !sq_check_flushed && ((sq_check_pending && i_sq_empty) || probe);
    assign sq_check_pending_next = take || (pending_live && !stage_clear);
    assign sq_check_no_older_store_next = take ? sq_capture_clear :
        sq_check_no_older_store_q && !sq_check_flushed;
    assign sq_check_phase2_next = take ? sq_capture_clear :
        phase_live || (phase_advance && !stage_clear);
`ifdef COHERENT_LQ_PARKED_PROOF
    always_comb begin
      p_parked_fault_pending_exact :
      assert (sq_check_pending_next ==
          (take || (sq_check_pending && !sq_check_flushed && !stage_clear)));
      p_parked_fault_phase_exact :
      assert (sq_check_phase2_next == (take ? sq_capture_clear :
          !sq_check_flushed && (sq_check_phase2 ||
          (!stage_clear && ((sq_check_pending && i_sq_empty) || probe)))));
    end
`endif
`else
    (* keep = "true" *) logic pending_hold, no_older_hold, phase2_hold;
    assign pending_hold = sq_check_pending && !sq_check_flushed && !stage_clear;
    assign no_older_hold = sq_check_no_older_store_q && !sq_check_flushed;
    assign phase2_hold = !sq_check_flushed &&
        (sq_check_phase2 ||
         (!stage_clear && ((sq_check_pending && i_sq_empty) || probe)));
    assign sq_check_pending_next = take || pending_hold;
    assign sq_check_no_older_store_next = take ? sq_capture_clear : no_older_hold;
    assign sq_check_phase2_next = take ? sq_capture_clear : phase2_hold;
`endif
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_inflight
      lq_inflight_select u_select (
          .i_current(sq_check_in_flight_mask[entry]),
          .i_issue(issue_mem_onehot[entry]),
          .i_take(take),
          .i_clear(stage_clear),
          .i_flushed(sq_check_flushed),
          .o_next(sq_check_in_flight_mask_next[entry])
      );
    end

`ifndef SYNTHESIS
    logic reference_pending, reference_no_older, reference_phase2, reference_clear;
    logic [DEPTH-1:0] reference_mask;
    always_comb begin
      reference_pending = sq_check_capture || sq_check_replace ||
          (sq_check_pending && !sq_check_flushed && !sq_check_stage_clears);
      reference_clear = i_sq_empty || sq_exclude_hit;
      reference_no_older = ((sq_check_capture || sq_check_replace) && reference_clear) ||
          (sq_check_no_older_store_q && !sq_check_flushed &&
           !(sq_check_capture || sq_check_replace));
      reference_phase2 = ((sq_check_capture || sq_check_replace) && reference_clear) ||
          (!(sq_check_capture || sq_check_replace) && !sq_check_flushed &&
           (sq_check_phase2 ||
            (!sq_check_stage_clears &&
             ((sq_check_pending && i_sq_empty) || o_sq_check_valid))));
      for (int i = 0; i < DEPTH; i++) begin
        reference_mask[i] = ((sq_check_capture || sq_check_replace) && issue_mem_onehot[i]) ||
            (sq_check_in_flight_mask[i] && !sq_check_flushed && !sq_check_stage_clears &&
             !(sq_check_capture || sq_check_replace));
      end
    end
`ifdef FORMAL
    always_comb
`else
    always @(posedge i_clk)
`endif
    if (sim_reset_seen_q && $onehot0(rob_head_match_q)) begin
      p_stage_state_exact : assert (
          {sq_check_pending_next, sq_check_no_older_store_next,
           sq_check_phase2_next, sq_check_in_flight_mask_next} ==
          {reference_pending, reference_no_older, reference_phase2, reference_mask});
    end
`endif
  end

  // ===========================================================================
  // Sequential Logic
  // ===========================================================================

`ifdef FROST_XILINX_PRIMS
  // Tie CE high for control-flop timing.
  FDRE #(
      .INIT(1'b0)
  ) sq_check_pending_ff (
      .C (i_clk),
      .CE(1'b1),
      .D (sq_check_pending_next),
      .Q (sq_check_pending),
      .R (!i_rst_n || i_flush_all)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_no_older_store_ff (
      .C (i_clk),
      .CE(1'b1),
      .D (sq_check_no_older_store_next),
      .Q (sq_check_no_older_store_q),
      .R (!i_rst_n || i_flush_all)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_phase2_ff (
      .C (i_clk),
      .CE(1'b1),
      .D (sq_check_phase2_next),
      .Q (sq_check_phase2),
      .R (!i_rst_n || i_flush_all)
  );

  for (
      genvar g_sq_check_mask = 0; g_sq_check_mask < DEPTH; g_sq_check_mask++
  ) begin : gen_sq_check_in_flight_mask_ff
    FDRE #(
        .INIT(1'b0)
    ) sq_check_in_flight_mask_ff (
        .C (i_clk),
        .CE(1'b1),
        .D (sq_check_in_flight_mask_next[g_sq_check_mask]),
        .Q (sq_check_in_flight_mask[g_sq_check_mask]),
        .R (!i_rst_n || i_flush_all)
    );
  end

`else
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      sq_check_pending          <= 1'b0;
      sq_check_no_older_store_q <= 1'b0;
      sq_check_phase2           <= 1'b0;
      sq_check_in_flight_mask   <= '0;
    end else begin
      sq_check_pending          <= sq_check_pending_next;
      sq_check_no_older_store_q <= sq_check_no_older_store_next;
      sq_check_phase2           <= sq_check_phase2_next;
      sq_check_in_flight_mask   <= sq_check_in_flight_mask_next;
    end
  end
`endif

  // ===========================================================================
  // Range-ordering holds against the vector memory table. NC/IO addresses
  // can alias a cached PPN, so they wait for every older live entry. The
  // address update's sectors use each entry's own size, so the update's
  // entry index reaches them only through the write enable.
  // ===========================================================================
  logic [DEPTH*2-1:0] lq_size_flat;
  for (genvar g_lq_size = 0; g_lq_size < DEPTH; g_lq_size++) begin : gen_lq_size_flat
    assign lq_size_flat[2*g_lq_size+:2] = 2'(lq_size[g_lq_size]);
  end

  vec_hold_rows #(
      .DEPTH(DEPTH)
  ) u_vec_hold (
      .i_clk      (i_clk),
      .i_rst      (!i_rst_n),
      .i_valid    (lq_valid),
      .i_tag_flat (lq_rob_tag_flat),
      .i_atomic   (lq_is_amo | lq_is_lr | lq_is_mmio),
      .i_head_tag (i_rob_head_tag),
      .i_upd_valid(lq_addr_update_we),
      .i_upd_idx  (lq_addr_update_idx),
      .i_upd_addr (i_addr_update.address),
      .i_size_flat(lq_size_flat),
      .i_vmt      (i_vmt),
      .o_hold_d   (vec_hold_d)
  );

  // An address can arrive in the first valid cycle. Even if it stages
  // immediately, the registered block is present for its first SQ check.
  // Use ROB age so a fence in either dispatch lane holds only younger
  // loads, including across wrap. A newly staged held load gives up the
  // stage just like a load behind an AMO.
  for (genvar i = 0; i < DEPTH; i++) begin : gen_read_fence_hold
    assign fence_hold_d[i] = lq_valid[i] && i_read_fence_valid &&
        is_younger(lq_rob_tag[i], i_read_fence_tag, i_rob_head_tag);
  end

  // ===========================================================================
  // Older-AMO dependency masks
  // ===========================================================================
  // Each row records unfinished AMOs older than its LQ entry. Only allocation
  // introduces dependencies; AMO write completion clears its column on that
  // edge. Free and partial flush clear lq_valid first. The following invalid
  // cycle clears the dead row and column before reuse, so blocking cannot end
  // early. A one-cycle valid mirror detects each new entry and uses its saved
  // allocation-time ROB head for age comparison.
  always_comb begin
    for (int unsigned j = 0; j < DEPTH; j++) begin
      pending_amo_phys[j] = lq_valid[j] && lq_is_amo[j] && !lq_data_valid[j];
      dep_done_oh[j] = (amo_state == AMO_WRITE_ACTIVE) && i_amo_mem_write_done &&
                       (amo_entry_idx == IdxWidth'(j));
      dep_live_src[j] = pending_amo_phys[j] && !dep_done_oh[j];
    end

    // Allocation uses the pre-edge valid mask and is flush-gated. Every reused
    // slot therefore has a full invalid cycle and a detectable 0-to-1 transition,
    // including dual allocations.
    dep_replaced_oh = lq_valid & ~dep_identity_valid_q;
    dep_new_amo_src = dep_replaced_oh & pending_amo_phys;

    for (int unsigned i = 0; i < DEPTH; i++) begin
      older_amo_dep_d[i] = '0;

      // A newly-live generation rebuilds its destination row from current
      // source identities. Comparing tags (rather than assuming physical or
      // request order) preserves sparse and dual-allocation behavior.
      if (!lq_valid[i]) begin
        older_amo_dep_d[i] = '0;
      end else if (dep_replaced_oh[i]) begin
        for (int unsigned j = 0; j < DEPTH; j++) begin
          older_amo_dep_d[i][j] = dep_live_src[j] &&
              is_older_than(lq_rob_tag[j], lq_rob_tag[i], dep_head_q);
        end
      end else begin
        for (int unsigned j = 0; j < DEPTH; j++) begin
          older_amo_dep_d[i][j] =
              (older_amo_dep_q[i][j] && dep_live_src[j] && !dep_replaced_oh[j]) ||
              (dep_new_amo_src[j] && dep_live_src[j] &&
               is_older_than(lq_rob_tag[j], lq_rob_tag[i], dep_head_q));
        end
      end

      older_amo_block_d[i] = |older_amo_dep_d[i];
    end
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      dep_identity_valid_q <= '0;
      dep_head_q <= '0;
      older_amo_block_q <= '0;
      issue_block_q <= '0;
      for (int unsigned i = 0; i < DEPTH; i++) begin
        older_amo_dep_q[i] <= '0;
      end
    end else begin
      older_amo_block_q <= older_amo_block_d;
      issue_block_q <= older_amo_block_d | vec_hold_d | fence_hold_d;
      for (int unsigned i = 0; i < DEPTH; i++) begin
        older_amo_dep_q[i] <= older_amo_dep_d[i];
      end
      // Both are pre-edge snapshots. After an allocation edge, lq_valid
      // contains the new generation while this mirror still contains zero,
      // and dep_head_q contains that allocation edge's age origin.
      dep_identity_valid_q <= lq_valid;
      dep_head_q <= i_rob_head_tag;
    end
  end


  // Partial flush qualifies each valid bit before completion clears it. Each
  // next valid bit joins the surviving bit, the entry's release and its
  // allocation in one term: the release, late from an L0 hit, and the
  // allocation, late from dispatch, each pass one gate.
  (* keep = "true" *) wire [DEPTH-1:0] lq_valid_unflushed;
  (* keep = "true" *) wire [DEPTH-1:0] lq_valid_next;
  for (genvar i = 0; i < DEPTH; i++) begin : gen_lq_valid_next
    assign lq_valid_unflushed[i] = lq_valid[i] && !(i_flush_en &&
        (flush_all_entries || is_younger(lq_rob_tag[i], i_flush_tag, i_rob_head_tag)));
    assign lq_valid_next[i] = alloc_oh[i] || (lq_valid_unflushed[i] && !coherent_free_entry[i]);
  end

  // Select local completion and the accepted reply in parallel.
  // Only allocation can suppress either result at the entry.
  logic [3:0][DEPTH-1:0] lq_data_valid_choices;
  logic [1:0][DEPTH-1:0] lq_response_eligible;
  wire [DEPTH-1:0] lq_data_valid_next;
  lq_result_valid_prepare #(
      .DEPTH(DEPTH)
  ) u_result_valid_prepare (
      .i_flush_all(i_flush_all),
      .i_flush_en(i_flush_en),
      .i_valid(lq_data_valid),
      .i_cdb_valid(cdb_stage_valid),
      .i_result_accepted(i_result_accepted),
      .i_issue_cdb_found(issue_cdb_found),
      .i_misaligned(sq_check_misaligned),
      .i_forward(sq_do_forward),
      .i_check_idx(sq_check_idx),
      .i_hit_eligible(cache_hit_eligible),
      .i_response_error(mem_response_error),
      .i_issued_amo(issued_is_amo),
      .i_issued_idx(issued_idx),
      .i_amo_done(amo_state == AMO_WRITE_ACTIVE && i_amo_mem_write_done),
      .i_amo_idx(amo_entry_idx),
      .o_choices(lq_data_valid_choices),
      .o_response_eligible(lq_response_eligible)
  );
  for (genvar i = 0; i < DEPTH; i++) begin : gen_lq_data_valid
    logic local_complete, reply_complete;
    lq_result_valid_select u_select (
        .i_choices({lq_data_valid_choices[3][i], lq_data_valid_choices[2][i],
                    lq_data_valid_choices[1][i], lq_data_valid_choices[0][i]}),
        .i_hit(cache_lookup_hit),
        .i_response(coherent_response_bypass),
        .o_completed(local_complete)
    );
    lq_result_valid_response u_response (
        .i_local(1'b0),
        .i_eligible({lq_response_eligible[1][i], lq_response_eligible[0][i]}),
        .i_response(coherent_response_bypass),
        .i_accept(accept_mem_response),
        .o_completed(reply_complete)
    );
`ifdef FROST_XILINX_PRIMS
    // Both completions share the final allocation check. Keep the other
    // entry flags on their separate allocation gates.
    (* dont_touch = "true" *) LUT6 #(
        .INIT(64'h033333FF022222AA)
    ) u_late_data_valid (
        .I0(reply_complete),
        .I1(first_room_oh[i]),
        .I2(second_room_oh[i]),
        .I3(i_alloc.valid),
        .I4(i_alloc_2.valid),
        .I5(local_complete),
        .O(lq_data_valid_next[i])
    );
`else
    lq_result_valid_allocate u_allocate (
        .i_completed(local_complete || reply_complete),
        .i_first_room(first_room_oh[i]),
        .i_second_room(second_room_oh[i]),
        .i_alloc(i_alloc.valid),
        .i_alloc_2(i_alloc_2.valid),
        .o_valid(lq_data_valid_next[i])
    );
`endif
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) lq_data_valid[i] <= 1'b0;
      else lq_data_valid[i] <= lq_data_valid_next[i];
    end
  end

  // Address-valid, issued, response-error and forwarded flags. A new
  // generation's allocation clears them last: each flag's kept value meets
  // the late allocation valids and the early room masks in one gate on the D
  // pin, rather than through a shared allocation mask on the reset pin.
  // A later update to the same entry wins, as in program order: an issue
  // over a partial flush's clear, an AMO write's result over a response error.
  if (1'b1) begin : gen_lq_flags
    logic [DEPTH-1:0] addr_valid_kept, issued_kept, response_error_kept, forwarded_kept;
    logic [DEPTH-1:0] issued_flush_kept_comb;
    (* keep = "true" *) logic [DEPTH-1:0] issued_flush_kept;
    (* keep = "true" *) logic [DEPTH-1:0] sq_check_idx_oh;
    for (genvar i = 0; i < DEPTH; i++) begin : gen_sq_check_idx_oh
      assign sq_check_idx_oh[i] = (sq_check_idx == IdxWidth'(i));
    end
    assign issued_flush_kept = issued_flush_kept_comb;
    always_comb begin
      for (int i = 0; i < DEPTH; i++) begin
        addr_valid_kept[i] = lq_addr_valid[i] ||
            (lq_addr_update_we && lq_addr_update_idx == IdxWidth'(i));
        forwarded_kept[i] = lq_forwarded[i] || (sq_do_forward && sq_check_idx == IdxWidth'(i));
        issued_flush_kept_comb[i] = lq_issued[i];
        if (i_flush_en && fast_entry_flushed && fast_idx == IdxWidth'(i))
          issued_flush_kept_comb[i] = 1'b0;
        for (int sl = 0; sl < int'(CachedSlots); sl++) begin
          if (i_flush_en && cs_flushed[sl] &&
              !(resp_from_slot && (resp_slot == CachedSlotBits'(sl))) &&
              cs_idx[sl] == IdxWidth'(i))
            issued_flush_kept_comb[i] = 1'b0;
        end
        // Stage launch/unissue meets the flush-kept flag in one 6-input cell
        // before allocation clears it in u_issued. A read launched during the
        // probe of a load that loses the stage on that edge is dropped at
        // once; the load stays unissued.
        issued_kept[i] = sq_check_idx_oh[i] ?
            ((launch_mem_issue_fast || (probe_launch_fire && !coherent_stage_replace)) ? 1'b1 :
             (probe_unissue ? 1'b0 : issued_flush_kept[i])) :
            issued_flush_kept[i];
        response_error_kept[i] = lq_response_error[i] || (!drop_mem_response_now &&
            accept_mem_response && mem_response_error && issued_idx == IdxWidth'(i));
        if (amo_state == AMO_WRITE_ACTIVE && i_amo_mem_write_done && amo_entry_idx == IdxWidth'(i))
          response_error_kept[i] = MEM_RESPONSE_ERRORS && i_amo_mem_write_error;
      end
    end
    for (genvar i = 0; i < DEPTH; i++) begin : gen_entry
      wire addr_valid_next, issued_next, response_error_next, forwarded_next;
      lq_result_valid_allocate u_addr_valid (
          .i_completed(addr_valid_kept[i]),
          .i_first_room(first_room_oh[i]),
          .i_second_room(second_room_oh[i]),
          .i_alloc(i_alloc.valid),
          .i_alloc_2(i_alloc_2.valid),
          .o_valid(addr_valid_next)
      );
      lq_result_valid_allocate u_issued (
          .i_completed(issued_kept[i]),
          .i_first_room(first_room_oh[i]),
          .i_second_room(second_room_oh[i]),
          .i_alloc(i_alloc.valid),
          .i_alloc_2(i_alloc_2.valid),
          .o_valid(issued_next)
      );
      lq_result_valid_allocate u_response_error (
          .i_completed(response_error_kept[i]),
          .i_first_room(first_room_oh[i]),
          .i_second_room(second_room_oh[i]),
          .i_alloc(i_alloc.valid),
          .i_alloc_2(i_alloc_2.valid),
          .o_valid(response_error_next)
      );
      lq_result_valid_allocate u_forwarded (
          .i_completed(forwarded_kept[i]),
          .i_first_room(first_room_oh[i]),
          .i_second_room(second_room_oh[i]),
          .i_alloc(i_alloc.valid),
          .i_alloc_2(i_alloc_2.valid),
          .o_valid(forwarded_next)
      );
      always_ff @(posedge i_clk) begin
        if (!i_rst_n || i_flush_all) begin
          lq_addr_valid[i]     <= 1'b0;
          lq_issued[i]         <= 1'b0;
          lq_response_error[i] <= 1'b0;
          lq_forwarded[i]      <= 1'b0;
        end else begin
          lq_addr_valid[i]     <= addr_valid_next;
          lq_issued[i]         <= issued_next;
          lq_response_error[i] <= response_error_next;
          lq_forwarded[i]      <= forwarded_next;
        end
      end
    end
  end


  // Prepare cs_drop without the current-cycle cached launch override so the
  // launch-drop update meets coherent_stage_replace in a single cell.
  logic [CachedSlots-1:0] cs_drop_no_launch_comb;
  (* keep = "true" *) logic [CachedSlots-1:0] cs_drop_no_launch;
  assign cs_drop_no_launch = cs_drop_no_launch_comb;
  always_comb begin
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      cs_drop_no_launch_comb[sl] = cs_drop[sl];
      if (i_flush_en && cs_flushed[sl] &&
          !(resp_from_slot && (resp_slot == CachedSlotBits'(sl)))) begin
        cs_drop_no_launch_comb[sl] = 1'b1;
      end
      if (probe_unissue && cs_spec[sl]) begin
        cs_drop_no_launch_comb[sl] = 1'b1;
      end
      if (resp_from_slot && (resp_slot == CachedSlotBits'(sl))) begin
        cs_drop_no_launch_comb[sl] = 1'b0;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      tail_ptr                  <= '0;
      lq_valid                  <= '0;
      mem_outstanding           <= 1'b0;
      drop_mem_response_pending <= 1'b0;
      cs_valid                  <= '0;
      cs_drop                   <= '0;
      cs_spec_r                 <= '0;
      probe_launched_r          <= 1'b0;
      cached_launch_hold_q      <= 1'b0;
      cs_any_q                  <= 1'b0;
      amo_state                 <= AMO_IDLE;
    end else if (i_flush_all) begin
      // Full flush: reset control signals
      tail_ptr <= '0;
      lq_valid <= '0;
      mem_outstanding <= 1'b0;
      // On full flush, retain response debt for accepted fast requests unless
      // this edge drains it. Router-pending requests are unaccepted and canceled.
      // Use the separate pending bit: composite busy also includes unrelated
      // write and recovery blockers.
      drop_mem_response_pending <=
          (drop_mem_response_pending || (mem_outstanding && !i_mem_request_pending)) &&
          !fast_resp_now;
      // Keep cached slots until their responses drain. cs_valid_next frees the
      // answering slot and any unaccepted request canceled by the router.
      cs_valid <= cs_valid_next;
      cs_drop <= cs_if_flush;
      cs_spec_r <= '0;
      probe_launched_r <= 1'b0;
      cached_launch_hold_q <= cached_launch_hold_next;
      cs_any_q <= |cs_valid_next;
      amo_state <= AMO_IDLE;
    end else begin
      // -----------------------------------------------------------------
      // Partial flush: invalidate entries younger than flush_tag
      // -----------------------------------------------------------------
      if (i_flush_en) begin
        // lq_valid_next clears the flushed entries' valid bits.
        // If the outstanding fast-tier load was flushed, drop the next memory
        // response so the recycled slot cannot see stale data.
        if (fast_entry_flushed) begin
          mem_outstanding <= 1'b0;
          if (!fast_resp_now) begin
            drop_mem_response_pending <= 1'b1;
          end
        end
        // Cached slots killed by the flush are marked in cs_drop_no_launch;
        // the slot answering now is drained by drop_mem_response_now below.
        // No current-cycle allocation can advance the search cursor. It may
        // still consume the prior bundle's registered generation pulse below;
        // either origin reuses reclaimed holes because the free search is
        // driven by the updated valid mask.
      end

      // tail_ptr is only a search origin. Advance it after detecting the prior
      // bundle's allocations for timing. Back-to-back searches skip those entries
      // because they are already valid; occupancy and age do not depend on tail.
      if (|dep_replaced_oh) begin
        tail_ptr <= tail_ptr + PtrWidth'(1);
      end

      // Address updates, forwards, issue and response errors set the
      // per-entry flags in flag_kept below.

      // -----------------------------------------------------------------
      // Memory Response: capture data from memory bus
      // -----------------------------------------------------------------
      // Drain responses for flushed entries. Keep this before launch handling so
      // a simultaneous fast launch overrides response clearing of mem_outstanding.
      if (drop_mem_response_now) begin
        if (!resp_from_slot) begin
          mem_outstanding <= 1'b0;
          drop_mem_response_pending <= 1'b0;
        end
      end else if (accept_mem_response) begin
        if (!resp_from_slot) mem_outstanding <= 1'b0;
        if (!mem_response_error && issued_is_amo) begin
          // MIN/MAX writes the next cycle; ordinary AMOs first use COMPUTE. The IDLE
          // guard prevents an overlapping response from replacing an active AMO.
          if (amo_response_capture)
            amo_state <= amo_response_is_minmax ? AMO_WRITE_ACTIVE : AMO_COMPUTE;
        end
      end

      // PROBE_LAUNCH: update verdict tracking and cached slot drop/spec bits.
      probe_launched_r <= probe_launch_kept;
      for (int sl = 0; sl < int'(CachedSlots); sl++) begin
        cs_drop[sl] <= cs_capture[sl] ? (probe_launch_permitted && coherent_stage_replace) :
                                        cs_drop_no_launch[sl];
        cs_spec_r[sl] <= cs_capture[sl] && probe_launch_permitted && !coherent_stage_replace;
      end

      // A cached response, accepted or drained, frees its slot.
      if (resp_from_slot) begin
        cs_valid[resp_slot] <= 1'b0;
      end

      // -----------------------------------------------------------------
      // Memory Issue: mark entry as issued, track for response routing
      // -----------------------------------------------------------------
      // Launch follows response handling so a simultaneous fast launch leaves
      // mem_outstanding set and installs the next snapshot. An accepted
      // response and a launch use distinct LQ entries; a dropped response may
      // name an index already reused, and its branch leaves that entry alone.
      // Cached launches use separate slots.
      if (mem_read_en) begin
        if (launching_is_cached) begin
          cs_valid[cs_alloc_idx] <= 1'b1;
        end else begin
          mem_outstanding <= 1'b1;
        end
      end
      // Launch hold: every slot busy, or the router holding a cached response
      // behind a fast beat (one skipped launch opens the response port).
      cached_launch_hold_q <= cached_launch_hold_next;
      cs_any_q             <= |cs_valid_next;

      // -----------------------------------------------------------------
      // Compute from response-captured operands. A killed AMO can cancel before
      // launch; ignore write_done until AMO_WRITE_ACTIVE.
      // -----------------------------------------------------------------
      if (amo_state == AMO_COMPUTE) begin
        amo_state <= amo_compute_owner_killed ? AMO_IDLE : AMO_WRITE_ACTIVE;
      end

      // -----------------------------------------------------------------
      // AMO Write Completion: latch old value as result, invalidate cache
      // -----------------------------------------------------------------
      if (amo_state == AMO_WRITE_ACTIVE && i_amo_mem_write_done) begin
        amo_state <= AMO_IDLE;
      end

      // -----------------------------------------------------------------
      // Entry Freeing + Head Advancement
      // -----------------------------------------------------------------
      // lq_valid_next clears the freed entries' valid bits.

      // -----------------------------------------------------------------
      // Allocation: initialize a new physical generation (control signals
      // only; data payloads use dedicated no-reset always_ff blocks).
      // -----------------------------------------------------------------
      // Initialize after old-entry updates so allocation has final priority.
      // Legal allocations cannot overlap a completing entry, and the two slot
      // vectors are disjoint.
      // lq_valid_next, and flag_kept below, apply the allocations.
      lq_valid <= lq_valid_next;

    end  // !flush_all
  end

  // ===========================================================================
  // Data-Payload Sequential Logic
  // ===========================================================================
  // Reset valid/control state to hide unreset payloads. The staged AMO-kind
  // write resets only its request-valid bits; indices and data remain unreset.

  // -----------------------------------------------------------------
  // Per-entry data: allocation writes
  // -----------------------------------------------------------------
  // The merged pulse enables writes; slot 1's pulse selects its payload.
  // Any other allocated entry uses slot 2's payload.
  always_ff @(posedge i_clk) begin
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (alloc_oh[i]) begin
        lq_rob_tag[i]  <= slot1_alloc_oh[i] ? i_alloc.rob_tag : i_alloc_2.rob_tag;
        lq_size[i]     <= slot1_alloc_oh[i] ? i_alloc.size : i_alloc_2.size;
        lq_is_fp[i]    <= slot1_alloc_oh[i] ? i_alloc.is_fp : i_alloc_2.is_fp;
        lq_sign_ext[i] <= slot1_alloc_oh[i] ? i_alloc.sign_ext : i_alloc_2.sign_ext;
        lq_is_lr[i]    <= slot1_alloc_oh[i] ? i_alloc.is_lr : i_alloc_2.is_lr;
        lq_is_amo[i]   <= slot1_alloc_oh[i] ? i_alloc.is_amo : i_alloc_2.is_amo;
      end
    end
  end

  // -----------------------------------------------------------------
  // RVY capability loads (LY)
  // -----------------------------------------------------------------
  // An LY entry is a doubleword load of its granule's low dword with one
  // more bit, lq_is_cap. Its value is the granule as memory holds it,
  // {tag, high dword, low dword}, from the two sources a capability load
  // has: the memory response (resp_cap_value) and a forwarded capability
  // store (fwd_cap_value). It never takes an L0 hit: the L0 cache holds
  // single dwords and refuses its lookup (i_lookup_cap).
  // Apply the load rules from the address update at each source, before
  // either bypass or RAM write. The sources can coincide for different
  // entries, so each uses its own authority. The CDB picker sees complete
  // register values. A fault bypass carries only the address, and a bus
  // error returns the same scalar zero as for an ordinary load.
  if (riscv_pkg::RVY) begin : gen_rvy_cap
    riscv_pkg::yauth_t lq_yauth[DEPTH];
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      always_ff @(posedge i_clk) begin
        if (alloc_oh[entry])
          lq_is_cap[entry] <= slot1_alloc_oh[entry] ? i_alloc_cap : i_alloc_cap_2;
      end
    end
    always_ff @(posedge i_clk) begin
      if (lq_addr_update_we) lq_yauth[lq_addr_update_idx] <= i_addr_update_yauth;
    end
    assign staged_is_cap = lq_is_cap[sq_check_idx];
    always_ff @(posedge i_clk)
      if (sq_check_payload_en) sq_check_is_cap_q <= lq_is_cap[issue_mem_idx];
    // The staged load is the one that probes the store queue and launches.
    assign o_sq_check_cap = staged_is_cap;
    assign o_mem_read_cap = staged_is_cap;
    assign issued_is_cap = lq_is_cap[issued_idx];
    assign resp_cap_value = ValW'(riscv_pkg::yload_value(
        {i_mem_read_ctag, i_mem_read_hi, i_mem_read_data}, lq_yauth[issued_idx]
    ));
    assign fwd_cap_value = ValW'(riscv_pkg::yload_value(
        i_sq_forward.data[riscv_pkg::YMemW-1:0], lq_yauth[sq_check_idx]
    ));

    // LR.Y is an LR entry with lq_is_cap: it reads its granule as an LY does
    // (the response's other dword and tag, at lq_data_wd[0]) and reserves the
    // granule's address with the doubleword size, so the SC.Y that pairs
    // with it, an SC entry at the same address, matches it in the L1D.
    //
    // AMOSWAP.Y is an AMOSWAP entry with lq_is_cap. With its address update
    // it keeps cs2's {tag to store, high dword} (cs2's low dword is its
    // amo_rs2); the tag was decided at issue, so a page's loaded-tag clear,
    // which reaches only the load rules, leaves it alone. When its read
    // returns, the machine takes the granule it read, {tag, high dword, low
    // dword}, as its result and writes cs2's granule back as one atomic write
    // of 16 bytes with the tag (o_amo_mem_write_cap). Its completion
    // invalidates the L0 copy of the granule's high dword too
    // (amo_cap_cache_inv).
    logic [XLEN:0] lq_store_hi_tag[DEPTH];
    logic [XLEN:0] amo_store_hi_tag_q;
    logic [riscv_pkg::YValW-1:XLEN] amo_old_hi_q;
    always_ff @(posedge i_clk) begin
      if (lq_addr_update_we) lq_store_hi_tag[lq_addr_update_idx] <= i_addr_update_store_hi_tag;
      if (amo_response_capture) begin
        amo_is_cap_q <= issued_is_cap;
        amo_old_hi_q <= resp_cap_value[riscv_pkg::YValW-1:XLEN];
        amo_store_hi_tag_q <= lq_store_hi_tag[issued_idx];
      end
    end
    assign amo_cap_old_value = ValW'({amo_old_hi_q, amo_old_value});
    assign amo_cap_cache_inv = amo_cache_inv && amo_is_cap_q;
    assign o_amo_mem_write_cap = (amo_state == AMO_WRITE_ACTIVE) && amo_is_cap_q;
    assign o_amo_mem_write_hi = o_amo_mem_write_cap ? amo_store_hi_tag_q[XLEN-1:0] : '0;
    assign o_amo_mem_write_ctag = o_amo_mem_write_cap && amo_store_hi_tag_q[XLEN];
`ifndef SYNTHESIS
`ifndef FORMAL
    // Mirror the raw granule until capture and apply the load rules at
    // that point as a check on both the stored and bypassed results.
    typedef logic [riscv_pkg::YMemW-1:0] granule_t;
    granule_t raw_result[DEPTH];
    wire [IdxWidth-1:0] capture_idx = issue_cdb_found ? issue_cdb_idx : bypass_idx;
    wire capture_exception =
        issue_cdb_found ? issue_cdb_result.exception : misalign_bypass_data_sel;
    wire granule_t response_raw = {i_mem_read_ctag, i_mem_read_hi, i_mem_read_data};
    wire granule_t forward_raw = i_sq_forward.data[riscv_pkg::YMemW-1:0];
    wire granule_t capture_raw = issue_cdb_found ? raw_result[issue_cdb_idx] :
        resp_bypass_data_sel ? response_raw : forward_raw;
    always_ff @(posedge i_clk) begin
      if (accept_mem_response && issued_is_cap) raw_result[issued_idx] <= response_raw;
      if (sq_do_forward && staged_is_cap) raw_result[sq_check_idx] <= forward_raw;
      if (sim_reset_seen_q && i_rst_n && (issue_cdb_fire || bypass_fire)) begin
        if (lq_is_cap[capture_idx] && !capture_exception) begin
          p_cap_load_result :
          assert (cdb_value_next == riscv_pkg::yload_value(capture_raw, lq_yauth[capture_idx]));
        end else begin
          p_rvy_scalar_load_value : assert (riscv_pkg::val_is_scalar(cdb_value_next));
        end
      end
    end

    // A capability load (LY, LR.Y, the read of an AMOSWAP.Y) is a
    // doubleword access at a 16-byte boundary, and its result is never an
    // L0 hit. The only capability AMO is AMOSWAP.Y, a swap of the whole
    // granule in cached memory. The L1D lets a load pass a buffered store to
    // other words, judged for the load's eight bytes alone, so a capability
    // load reads cached memory only with no buffered store in its sector.
    logic [7:0] cap_sector_store;
    for (genvar h = 0; h < 8; h++) begin : gen_cap_sector_store
      assign cap_sector_store[h] = i_coherent_block_valid[h] &&
          i_coherent_block_addr[h][XLEN-1:5] == launch_mem_issue_addr[XLEN-1:5];
    end
    always_ff @(posedge i_clk) begin
      if (i_rst_n && mem_read_en && staged_is_cap) begin
        p_rvy_cap_load_shape :
        assert (launch_mem_issue_size == riscv_pkg::MEM_SIZE_DOUBLE &&
                launch_mem_issue_addr[3:0] == '0);
      end
      if (i_rst_n && mem_read_en && staged_is_cap && launching_is_cached)
        p_rvy_cap_load_no_buffered_store : assert (cap_sector_store == '0);
      if (i_rst_n && cache_hit_fast_path) p_rvy_cap_load_no_l0_hit : assert (!staged_is_cap);
      if (i_rst_n && o_amo_mem_write_cap) begin
        p_rvy_cap_amo_shape :
        assert (amo_is_d_q && !amo_is_minmax_q && (amo_kind_q == AMO_KIND_SWAP) &&
                (amo_write_addr_q[3:0] == '0) && amo_write_is_cached_q);
      end
    end
`endif
`endif
  end else begin : gen_no_rvy_cap
    assign lq_is_cap = '0;
    assign staged_is_cap = 1'b0;
    assign sq_check_is_cap_q = 1'b0;
    assign o_sq_check_cap = 1'b0;
    assign o_mem_read_cap = 1'b0;
    assign issued_is_cap = 1'b0;
    assign resp_cap_value = '0;
    assign fwd_cap_value = '0;
    assign amo_is_cap_q = 1'b0;
    assign amo_cap_old_value = '0;
    assign amo_cap_cache_inv = 1'b0;
    assign o_amo_mem_write_cap = 1'b0;
    assign o_amo_mem_write_hi = '0;
    assign o_amo_mem_write_ctag = 1'b0;
  end

  // -----------------------------------------------------------------
  // Per-entry compact AMO kind: one-cycle staged allocation writes
  // -----------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      // A full flush invalidates every entry, so any pending data-only write
      // can be discarded. Partial flushes still drain: writing stale payload
      // behind a killed entry is harmless, while a retained entry needs it.
      amo_kind_alloc_present_q <= '0;
    end else begin
      // dep_replaced_oh identifies exactly the physical generations allocated
      // on the prior edge. The accepted-request bits distinguish a real staged
      // write from an unaccepted candidate whose index may alias that generation.
      if (amo_kind_alloc_present_q[0] && dep_replaced_oh[amo_kind_alloc_idx_q[0]]) begin
        lq_amo_kind[amo_kind_alloc_idx_q[0]] <= amo_kind_alloc_data_q[0];
      end
      if (amo_kind_alloc_present_q[1] && dep_replaced_oh[amo_kind_alloc_idx_q[1]]) begin
        lq_amo_kind[amo_kind_alloc_idx_q[1]] <= amo_kind_alloc_data_q[1];
      end

      // Capture candidate payload every cycle, but only accepted allocations
      // may drain it. This matters when a rejected slot-2 candidate aliases an
      // accepted slot-1 target because only one physical entry is free.
      // For non-AMOs encode_amo_kind stores INVALID behind lq_is_amo == 0.
      amo_kind_alloc_present_q[0] <= slot1_alloc_en;
      amo_kind_alloc_present_q[1] <= slot2_alloc_en;
      amo_kind_alloc_idx_q[0]     <= alloc_target[IdxWidth-1:0];
      amo_kind_alloc_idx_q[1]     <= slot2_alloc_idx;
      amo_kind_alloc_data_q[0]    <= encode_amo_kind(i_alloc.amo_op);
      amo_kind_alloc_data_q[1]    <= encode_amo_kind(i_alloc_2.amo_op);
    end
  end

  // -----------------------------------------------------------------
  // Per-entry data: address update writes
  // -----------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (lq_addr_update_we) begin
      lq_is_mmio[lq_addr_update_idx] <= i_addr_update.is_mmio;
      lq_pbmt_io[lq_addr_update_idx] <= i_addr_update_pbmt_io;
      lq_fault_kind[lq_addr_update_idx] <= i_addr_update.fault_kind;
    end
  end

  // -----------------------------------------------------------------
  // Internal data: SQ check candidate index
  // -----------------------------------------------------------------
  logic [MemSizeWidth-1:0] issue_mem_size_bits;
  logic issue_mem_is_fp;
  logic issue_mem_sign_ext;
  logic issue_mem_is_mmio;
  logic issue_mem_pbmt_io;
  logic issue_mem_is_lr;
  logic issue_mem_is_amo;
  riscv_pkg::data_fault_kind_e issue_mem_fault_kind;
  logic [IdxWidth-1:0] sq_check_idx_next;
  logic [ReorderBufferTagWidth-1:0] sq_check_rob_tag_next;
  logic sq_check_is_fp_next;
  logic sq_check_sign_ext_next;
  assign sq_check_payload_en = coherent_stage_take[0];
  // sq_check_capture with the pending bit taken from one copy.
  function automatic logic sq_check_capture_on(input logic pending);
    sq_check_capture_on = (!pending || sq_check_will_clear) && issue_mem_found &&
        sq_check_gate_early;
  endfunction
  assign sq_check_payload_en_b = coherent_stage_take[1];
  assign sq_check_payload_en_c = coherent_stage_take[2];
  assign sq_check_payload_en_d = coherent_stage_take[3];
  assign issue_mem_uses_addr_update = issue_mem_from_update;
  assign issue_mem_addr = issue_mem_uses_addr_update ? i_addr_update.address
                                                     : lq_address_issue_mem_rd;
  assign update_issue_payload_idx = head_mem_update_found ? head_mem_update_idx : update_scan_idx;
  assign issue_mem_size_bits = issue_mem_from_update ? lq_size[update_issue_payload_idx]
                                                     : lq_size[issue_mem_stored_idx];
  assign issue_mem_is_fp = issue_mem_from_update ? lq_is_fp[update_issue_payload_idx]
                                                 : lq_is_fp[issue_mem_stored_idx];
  assign issue_mem_sign_ext = issue_mem_from_update ? lq_sign_ext[update_issue_payload_idx]
                                                    : lq_sign_ext[issue_mem_stored_idx];
  assign issue_mem_is_mmio = issue_mem_from_update ? i_addr_update.is_mmio
                                                   : lq_is_mmio[issue_mem_stored_idx];
  assign issue_mem_pbmt_io = issue_mem_from_update ? i_addr_update_pbmt_io
                                                   : lq_pbmt_io[issue_mem_stored_idx];
  assign issue_mem_is_lr = issue_mem_from_update ? lq_is_lr[update_issue_payload_idx]
                                                 : lq_is_lr[issue_mem_stored_idx];
  assign issue_mem_is_amo = issue_mem_from_update ? lq_is_amo[update_issue_payload_idx]
                                                  : lq_is_amo[issue_mem_stored_idx];
  assign issue_mem_fault_kind = issue_mem_from_update ? i_addr_update.fault_kind
                                                      : lq_fault_kind[issue_mem_stored_idx];

`ifndef SYNTHESIS
`ifndef F_LQ_PREMATCH_ONLY
  // The whole-queue contract supplies unique live tags and a matching
  // look-ahead for each arriving address. Local free-state proofs do not.
  if (CACHE_NORMAL_MEMORY) begin : gen_check_exclusion
    // Check the actual payload mux against the final age pick. The last
    // byte's carry is an independent check that no second beat is needed.
    wire [IdxWidth-1:0] payload_idx = issue_mem_from_update ?
        update_issue_payload_idx : issue_mem_stored_idx;
    wire [3:0] last_byte = {1'b0, issue_mem_addr[2:0]} +
        ((4'd1 << issue_mem_size_bits) - 4'd1);
`ifdef FORMAL
    // Track a possible writer of an arbitrary byte, independently of the
    // filter and the saved result. A store older than a load is live on
    // its first cycle. It cannot disappear and return, or change a known
    // beat. A wildcard keeps every byte possible. Ignore page numbers so
    // the check includes all virtual aliases and all physical pages.
    (* anyconst *) logic [$clog2(riscv_pkg::SqDepth)-1:0] watch_slot;
    (* anyconst *) logic [11:0] watch_byte;
    logic [DEPTH-1:0] may_write_q;
    wire may_write = i_sq_exclude_live[watch_slot] &&
        (!i_sq_exclude_single[watch_slot] ||
         i_sq_exclude_key[watch_slot*6+:6] == watch_byte[8:3]);
    always_ff @(posedge i_clk) begin
      for (int e = 0; e < DEPTH; e++) begin
        if (!i_rst_n || i_flush_all || !lq_valid[e]) may_write_q[e] <= 1'b1;
        else may_write_q[e] <= may_write_q[e] && may_write;
      end
    end
    // The buffer's view of the byte counts in the cycle the address arrives.
    // A store that enters the buffer later was in the SQ until then.
    logic [DEPTH-1:0] buffered_q;
    wire buffered = i_wbuf_block || (i_wbuf_present_a[watch_byte[6:3]] &&
        i_wbuf_present_b[{watch_byte[8:7], watch_byte[5:4]}]);
    always_ff @(posedge i_clk)
      for (int e = 0; e < DEPTH; e++) if (!lq_addr_valid[e]) buffered_q[e] <= buffered;
    wire arrival_buffered = issue_mem_from_update ? buffered : buffered_q[issue_mem_idx];
    wire [11:0] distance_bytes = watch_byte - issue_mem_addr[11:0];
`endif
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && i_rst_n && !i_flush_all &&
          sq_check_payload_en && sq_exclude_hit) begin
        p_sq_exclude_exact_candidate :
        assert ((issue_mem_from_update ? issue_mem_onehot == addr_update_pre_match_q :
                 stored_clear_q[issue_mem_idx]) &&
                payload_idx == issue_mem_idx &&
                issue_mem_size_bits == lq_size[issue_mem_idx] &&
                issue_mem_sign_ext == lq_sign_ext[issue_mem_idx] &&
                !is_load_misaligned(sq_check_size_next, issue_mem_addr) && !last_byte[3] &&
                !issue_mem_is_fp && !issue_mem_is_lr && !issue_mem_is_amo && !issue_mem_is_mmio &&
                issue_mem_fault_kind == riscv_pkg::DFAULT_NONE &&
                (riscv_pkg::pma_writethrough_ok(issue_mem_addr) ||
                 (CACHED_TIER_EN && is_cached_addr(issue_mem_addr) &&
                  riscv_pkg::pma_cached_ok(issue_mem_addr))));
`ifdef FORMAL
        p_sq_exclude_disjoint_byte :
        assert ((!may_write_q[issue_mem_idx] && !arrival_buffered) ||
                distance_bytes >= (12'd1 << issue_mem_size_bits));
        cover_exclude_arriving : cover (!i_sq_empty && |i_sq_exclude_live && issue_mem_from_update);
        cover_exclude_waiting : cover (!i_sq_empty && |i_sq_exclude_live && !issue_mem_from_update);
`endif
      end
    end
  end
`endif
`endif

  // The L0 lookup's index bits [2:0], hashed from the candidate address in
  // the address register's own cycle (with the address mux, in one LUT).
  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en)
      sq_check_l0_lo_q <= l0_index_lo(
          sq_check_addr_next[5:3], sq_check_addr_next[(3+L0IndexWidth)+:3]
      );
  end
`ifndef SYNTHESIS
  // Starts clear, so a check needs a capture from this run (prove tasks begin
  // from an arbitrary state with no reset assumed).
  logic sq_check_l0_seen_q = 1'b0;
  always_ff @(posedge i_clk)
    if (!i_rst_n) sq_check_l0_seen_q <= 1'b0;
    else if (sq_check_payload_en) sq_check_l0_seen_q <= 1'b1;
  always @(posedge i_clk)
    if (sim_reset_seen_q && i_rst_n && sq_check_l0_seen_q)
      p_sq_check_l0_lo_exact :
      assert (sq_check_l0_lo_q ==
              l0_index_lo(sq_check_addr_q[5:3], sq_check_addr_q[(3+L0IndexWidth)+:3]));
`endif

  // Use CE for capture/replace and drive D from the candidate for timing.
  assign sq_check_idx_next = issue_mem_idx;
  assign sq_check_rob_tag_next = issue_mem_rob_tag;
  assign sq_check_addr_next = issue_mem_addr;
  assign sq_check_size_next = riscv_pkg::mem_size_e'(issue_mem_size_bits);
  assign sq_check_is_fp_next = issue_mem_is_fp;
  assign sq_check_sign_ext_next = issue_mem_sign_ext;
  assign sq_check_is_mmio_next = issue_mem_is_mmio;
  assign sq_check_is_lr_next = issue_mem_is_lr;
  assign sq_check_is_amo_next = issue_mem_is_amo;
  assign sq_check_fault_kind_next = 2'(issue_mem_fault_kind);

`ifdef FROST_XILINX_PRIMS
  for (genvar g_sq_idx = 0; g_sq_idx < IdxWidth; g_sq_idx++) begin : gen_sq_check_idx_ff
    FDRE #(
        .INIT(1'b0)
    ) sq_check_idx_ff (
        .C (i_clk),
        .CE(sq_check_payload_en),
        .D (sq_check_idx_next[g_sq_idx]),
        .Q (sq_check_idx[g_sq_idx]),
        .R (1'b0)
    );
  end

  for (
      genvar g_sq_tag = 0; g_sq_tag < ReorderBufferTagWidth; g_sq_tag++
  ) begin : gen_sq_check_tag_ff
    FDRE #(
        .INIT(1'b0)
    ) sq_check_tag_ff (
        .C (i_clk),
        .CE(sq_check_payload_en),
        .D (sq_check_rob_tag_next[g_sq_tag]),
        .Q (sq_check_rob_tag_q[g_sq_tag]),
        .R (1'b0)
    );
  end

  // Use always_ff for sq_check_addr_q so Vivado can replicate it for fanout.
  // Explicit FDRE instances prevent that replication.
  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en) sq_check_addr_q <= sq_check_addr_next;
  end

  // Address copies share data and equivalent enables. Preserve them for fanout.
  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en_b) sq_check_addr_q_b <= sq_check_addr_next[SqCheckCopyMsb:3];
  end

  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en_c) sq_check_addr_q_c <= sq_check_addr_next[SqCheckCopyMsb:3];
  end

  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en_d) sq_check_addr_q_d <= sq_check_addr_next[SqCheckCopyMsb:3];
  end

  for (genvar g_sq_size = 0; g_sq_size < MemSizeWidth; g_sq_size++) begin : gen_sq_check_size_ff
    FDRE #(
        .INIT(1'b0)
    ) sq_check_size_ff (
        .C (i_clk),
        .CE(sq_check_payload_en),
        .D (sq_check_size_next[g_sq_size]),
        .Q (sq_check_size_q[g_sq_size]),
        .R (1'b0)
    );
  end

  FDRE #(
      .INIT(1'b0)
  ) sq_check_is_fp_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (sq_check_is_fp_next),
      .Q (sq_check_is_fp_q),
      .R (1'b0)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_sign_ext_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (sq_check_sign_ext_next),
      .Q (sq_check_sign_ext_q),
      .R (1'b0)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_is_mmio_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (sq_check_is_mmio_next),
      .Q (sq_check_is_mmio_q),
      .R (1'b0)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_pbmt_io_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (issue_mem_pbmt_io),
      .Q (sq_check_pbmt_io_q),
      .R (1'b0)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_is_lr_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (sq_check_is_lr_next),
      .Q (sq_check_is_lr_q),
      .R (1'b0)
  );

  FDRE #(
      .INIT(1'b0)
  ) sq_check_is_amo_ff (
      .C (i_clk),
      .CE(sq_check_payload_en),
      .D (sq_check_is_amo_next),
      .Q (sq_check_is_amo_q),
      .R (1'b0)
  );

  for (genvar g_sq_fk = 0; g_sq_fk < 2; g_sq_fk++) begin : gen_sq_check_fault_kind_ff
    FDRE #(
        .INIT(1'b0)
    ) sq_check_fault_kind_ff (
        .C (i_clk),
        .CE(sq_check_payload_en),
        .D (sq_check_fault_kind_next[g_sq_fk]),
        .Q (sq_check_fault_kind_q[g_sq_fk]),
        .R (1'b0)
    );
  end
`else
  always_ff @(posedge i_clk) begin
    if (sq_check_payload_en) sq_check_addr_q <= sq_check_addr_next;
    if (sq_check_payload_en_b) sq_check_addr_q_b <= sq_check_addr_next[SqCheckCopyMsb:3];
    if (sq_check_payload_en_c) sq_check_addr_q_c <= sq_check_addr_next[SqCheckCopyMsb:3];
    if (sq_check_payload_en_d) sq_check_addr_q_d <= sq_check_addr_next[SqCheckCopyMsb:3];
    if (sq_check_payload_en) begin
      sq_check_idx          <= sq_check_idx_next;
      sq_check_rob_tag_q    <= sq_check_rob_tag_next;
      sq_check_size_q       <= sq_check_size_next;
      sq_check_is_fp_q      <= sq_check_is_fp_next;
      sq_check_sign_ext_q   <= sq_check_sign_ext_next;
      sq_check_is_mmio_q    <= sq_check_is_mmio_next;
      sq_check_pbmt_io_q    <= issue_mem_pbmt_io;
      sq_check_is_lr_q      <= sq_check_is_lr_next;
      sq_check_is_amo_q     <= sq_check_is_amo_next;
      sq_check_fault_kind_q <= sq_check_fault_kind_next;
    end
  end
`endif

  // The staged load's registered sector matches (REGISTERED_SECTOR_MATCH):
  // the next matches of the entry sq_check_idx holds after this edge. Prepare
  // head and ring data independently of the candidate-source controls. Both
  // selectors give stored/update heads the same index, even with repeated tags.
  // Ring masks select at most one entry; an empty ring encodes index zero.
  // The shared update match and capture take then select the result. They equal
  // entry_holder_match_q and entry_push_match_q at sq_check_idx.
  (* keep = "true" *) wire staged_held_write_index;
  assign staged_held_write_index = lq_addr_update_idx == sq_check_idx;
  (* keep = "true" *) wire staged_held_write;
  assign staged_held_write = lq_addr_update_we && staged_held_write_index;
  wire staged_head_write = lq_addr_update_priority_match[head_mem_stored_idx];
  wire staged_ring_write;
  lq_match_gather #(
      .DEPTH(DEPTH)
  ) u_staged_ring_write (
      .i_select(merged_scan_onehot),
      .i_values(lq_addr_update_priority_match),
      .o_match(staged_ring_write)
  );
  wire [8:0] staged_stored_ring, staged_merged_ring, staged_taken_stored;
  wire staged_taken_write;
  lq_staged_candidate_select #(
      .WIDTH(9)
  ) u_staged_candidate (
      .i_head_data(staged_stored_matches[head_mem_stored_idx]),
      .i_stored_data(staged_stored_ring),
      .i_merged_data(staged_merged_ring),
      .i_head_stored(head_mem_stored_found),
      .i_head_update(head_mem_update_found),
      .i_update_valid(i_addr_update.valid),
      .i_head_write(staged_head_write),
      .i_merged_write(staged_ring_write),
      .o_stored_match(staged_taken_stored),
      .o_write_match(staged_taken_write)
  );
  wire [8:0] staged_match_next;
  for (genvar m = 0; m < 9; m++) begin : gen_staged_match_next
    wire [DEPTH-1:0] values;
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      assign values[entry] = staged_stored_matches[entry][m];
    end
    lq_match_gather #(
        .DEPTH(DEPTH)
    ) u_stored_ring (
        .i_select(stored_scan_onehot),
        .i_values(values),
        .o_match(staged_stored_ring[m])
    );
    lq_match_gather #(
        .DEPTH(DEPTH)
    ) u_merged_ring (
        .i_select(merged_scan_onehot),
        .i_values(values),
        .o_match(staged_merged_ring[m])
    );
    lq_staged_match_select u_select (
        .i_held_stored(staged_stored_matches[sq_check_idx][m]),
        .i_taken_stored(staged_taken_stored[m]),
        .i_held_write(staged_held_write),
        .i_taken_write(staged_taken_write),
        .i_updated(staged_updated_match[m]),
        .i_take(sq_check_payload_en),
        .o_match(staged_match_next[m])
    );
  end
  always_ff @(posedge i_clk) begin
    staged_holder_match_q <= staged_match_next[7:0];
    staged_push_match_q <= staged_match_next[8];
  end
`ifdef LQ_SECTOR_COPY_PROOF
  // Local proof (lq_sector_copy.sby): from any state, after one edge the
  // copies equal the selected entry for arbitrary take and raw address matches;
  // candidate/index and entry/staged match producers remain connected.
  logic f_copy_past_valid = 1'b0;
  always @(posedge i_clk) begin
    f_copy_past_valid <= 1'b1;
    if (f_copy_past_valid)
      p_staged_sector_copy_local :
      assert (staged_holder_match_q == entry_holder_match_q[sq_check_idx] &&
              staged_push_match_q == entry_push_match_q[sq_check_idx]);
  end
`endif

  // -----------------------------------------------------------------
  // Internal data: issued entry tracker + flat snapshot
  // -----------------------------------------------------------------
  // Response handling reads stable launch snapshots rather than entry arrays.
  // Invalidation and LR-suppression bits accumulate hits until slot relaunch,
  // which seeds invalidation from same-sector store conflicts (already buffered
  // holders, a store pushed on the launch edge, or a same-edge L0 invalidation)
  // and from the write buffer's bytes of the dword, and clears LR suppression.
  // The buffer can drain and free its entry before the response. The seed
  // holds until then, so the beat cannot fill the L0 with old bytes.
  wire launch_push_conflict = i_coherent_store_push &&
      (i_coherent_store_push_addr[XLEN-1:5] == sq_check_addr_q[XLEN-1:5]);
  wire launch_store_inval = i_cache_invalidate_valid &&
      (cache_invalidate_addr[XLEN-1:6] == sq_check_addr_q[XLEN-1:6]) &&
      (i_cache_invalidate_block ||
       cache_invalidate_addr[5:3] == sq_check_addr_q[5:3]);
  wire launch_fill_conflict = fill_conflict || launch_push_conflict || launch_store_inval ||
      i_wbuf_fill_veto;
  logic [CachedSlots-1:0] cs_inval_next, cs_lr_suppress_next;
  for (genvar sl = 0; sl < CachedSlots; sl++) begin : gen_cached_inval
    wire launch_slot = cs_capture[sl];
    assign cs_inval_next[sl] = launch_slot ? launch_fill_conflict :
        (cs_inval[sl] || cs_inval_now[sl] || cs_coh_inval_now[sl]);
    assign cs_lr_suppress_next[sl] = !launch_slot &&
        (cs_lr_suppress[sl] || (cs_coh_inval_now[sl] && cs_is_lr[sl]));
`ifdef FROST_XILINX_PRIMS
    FDRE #(
        .INIT(1'b0)
    ) cs_inval_ff (
        .C (i_clk),
        .CE(1'b1),
        .R (!i_rst_n),
        .D (cs_inval_next[sl]),
        .Q (cs_inval[sl])
    );
    FDRE #(
        .INIT(1'b0)
    ) cs_lr_suppress_ff (
        .C (i_clk),
        .CE(1'b1),
        .R (!i_rst_n),
        .D (cs_lr_suppress_next[sl]),
        .Q (cs_lr_suppress[sl])
    );
`else
    always_ff @(posedge i_clk) begin
      if (!i_rst_n) begin
        cs_inval[sl] <= 1'b0;
        cs_lr_suppress[sl] <= 1'b0;
      end else begin
        cs_inval[sl] <= cs_inval_next[sl];
        cs_lr_suppress[sl] <= cs_lr_suppress_next[sl];
      end
    end
`endif
`ifdef F_LQ_CACHED_FLAGS_PROOF
    logic f_inval_next, f_lr_next;
    always_comb begin
      f_inval_next = cs_inval[sl];
      f_lr_next = cs_lr_suppress[sl];
      if (mem_read_en && launching_is_cached && (cs_alloc_idx == CachedSlotBits'(sl))) begin
        f_inval_next = fill_conflict ||
            (i_coherent_store_push &&
             i_coherent_store_push_addr[XLEN-1:5] == sq_check_addr_q[XLEN-1:5]) ||
            (i_cache_invalidate_valid &&
             cache_invalidate_addr[XLEN-1:6] == sq_check_addr_q[XLEN-1:6] &&
             (i_cache_invalidate_block ||
              cache_invalidate_addr[5:3] == sq_check_addr_q[5:3])) ||
            i_wbuf_fill_veto;
        f_lr_next = 1'b0;
      end else begin
        if (cs_inval_now[sl] || cs_coh_inval_now[sl]) f_inval_next = 1'b1;
        if (cs_coh_inval_now[sl] && cs_is_lr[sl]) f_lr_next = 1'b1;
      end
      assert (cs_inval_next[sl] == f_inval_next);
      assert (cs_lr_suppress_next[sl] == f_lr_next);
    end
`endif
  end
`ifdef WBUF_FILL_VETO_PROOF
  // A cached read launched while the write buffer holds or absorbs a byte of
  // its dword never fills the L0 (formal/tomasulo_wbuf_fill.sby).
  // i_f_held_beat is the buffer's own answer at the address of the read.
  // Follow one slot from a launch to its response or its next launch. The
  // entry can drain and free in between.
  (* anyconst *) logic [CachedSlotBits-1:0] f_slot;
  logic f_run_q = 1'b0;
  logic f_live_q, f_held_q, f_entry_q, f_drained_q;
  logic [XLEN-1:3] f_dword_q;
  wire f_launch = o_mem_read_en && is_cached_addr(o_mem_read_addr) && o_mem_read_id == f_slot;
  wire f_response = i_mem_read_valid && i_mem_read_is_cached && i_mem_read_id == f_slot;
  always_ff @(posedge i_clk) begin
    f_run_q <= 1'b1;
    f_drained_q <= i_rst_n && (f_drained_q || i_cache_drain);
    if (!i_rst_n) begin
      f_live_q <= 1'b0;
      f_held_q <= 1'b0;
    end else if (f_launch) begin
      f_live_q <= 1'b1;
      f_held_q <= |i_f_held_beat;
      f_dword_q <= o_mem_read_addr[XLEN-1:3];
      // Launched with its probe beside an entry and no absorbed write, so the
      // buffer's verdict on this read covers the same entry.
      f_entry_q <= i_f_held_beat == 2'b01 && probe_launch_fire;
    end else begin
      // A full flush can cancel a read the router has not accepted.
      if (f_response || !cs_valid_next[f_slot]) f_live_q <= 1'b0;
      if (f_response) f_held_q <= 1'b0;
    end
  end
  always_comb begin
    if (!f_run_q) f_fill_reset : assume (!i_rst_n);
    // The staged address class, which load_queue.sby proves
    // (p_staged_pma_exact and p_staged_pbmt_alias_exact).
    if (sq_check_pending) begin
      f_fill_staged_pma :
      assume (gen_coherent_staged_class.pma_ok_q ==
              ((sq_check_is_amo_q || sq_check_is_lr_q) ?
               riscv_pkg::pma_atomic_ok(sq_check_addr_q) :
               riscv_pkg::pma_data_ok(sq_check_addr_q)));
      f_fill_staged_alias :
      assume (gen_coherent_staged_class.pbmt_alias_q ==
              riscv_pkg::pma_pbmt_alias_ok(sq_check_addr_q));
    end
    if (f_run_q && i_rst_n) begin
      // At the response, whatever the buffer has done since the launch.
      if (f_held_q && f_response) begin
        p_fill_edge : assert (!cache_fill_write);
        p_fill_edge_ram : assert (!f_l0_fill_write);
      end
      // The state that carries the launch to the response.
      p_fill_seed_held : assert (!f_held_q || cs_inval[f_slot]);
      p_fill_slot_dword :
      assert (!f_live_q || (cs_valid[f_slot] && cs_addr[f_slot][XLEN-1:3] == f_dword_q));
      p_fill_slots_full : assert (!(&cs_valid) || cached_launch_hold_q);
      // The checked dword, the read address and the saved slot address agree
      // on every cached launch, whether or not the check is captured.
      if (|cs_capture) begin
        p_fill_launch_slot : assert (cs_capture == (CachedSlots'(1) << o_mem_read_id));
        p_fill_launch_dword :
        assert (o_sq_check_addr[XLEN-1:3] == o_mem_read_addr[XLEN-1:3]);
        p_fill_launch_saved : assert (cs_alloc_free_oh[o_mem_read_id] && sq_check_pending);
        p_fill_launch_reference : assert (i_wbuf_fill_veto == |i_f_held_beat);
      end
      // The buffer holds only cached bytes and the uncached snapshot takes
      // only uncached launches, so its fill needs no veto.
      p_fast_launch_unbuffered :
      assert (!(fast_capture && (i_wbuf_fill_veto || |i_f_held_beat)));
      // A load of an entry's other bytes keeps its probe launch and takes the
      // beat while the entry has not drained. Another takes it when the buffer
      // held no byte the cycle before (sets empty, veto low). Neither fills.
      c_fill_beside_entry :
      cover (f_held_q && f_entry_q && f_response && coherent_response_bypass &&
             !f_drained_q && !i_cache_drain && |i_wbuf_present_a);
      c_fill_after_free :
      cover (f_held_q && f_entry_q && f_response && coherent_response_bypass &&
             !i_wbuf_block && i_wbuf_present_a == '0);
      // Without the buffer's bytes both fill paths write the L0.
      c_fill_allowed : cover (f_live_q && !f_held_q && f_response && f_l0_fill_write);
      c_fill_uncached : cover (cache_fill_write && !i_mem_read_is_cached);
    end
  end
`endif
`ifdef FORMAL
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
  // Any same-sector buffered store, same-edge store push, or same-edge L0
  // invalidation on a cached slot allocation must seed cs_inval_next so the
  // full-dword response cannot refill L0 with stale neighboring bytes.
  (* anyconst *) logic [2:0] f_fill_holder;
  wire f_same_sector_launch_conflict =
      (i_coherent_block_valid[f_fill_holder] &&
       sq_check_addr_q[XLEN-1:5] == i_coherent_block_addr[f_fill_holder][XLEN-1:5]) ||
      (i_coherent_store_push &&
       i_coherent_store_push_addr[XLEN-1:5] == sq_check_addr_q[XLEN-1:5]) ||
      (i_cache_invalidate_valid &&
       cache_invalidate_addr[XLEN-1:6] == sq_check_addr_q[XLEN-1:6] &&
       (i_cache_invalidate_block ||
        cache_invalidate_addr[5:3] == sq_check_addr_q[5:3]));
  always_comb begin
    if (reset_seen_q && i_rst_n && (|cs_capture) && f_same_sector_launch_conflict)
      p_same_sector_launch_inval : assert (cs_inval_next[cs_alloc_idx]);
  end
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && (|cs_capture) && i_coherent_store_push &&
        i_coherent_store_push_addr[XLEN-1:5] == sq_check_addr_q[XLEN-1:5])
      c_push_on_launch_inval : cover (cs_inval_next[cs_alloc_idx]);
  end
`endif
`endif

  // AMOs cannot hit L0. Omit its lookup from the AMO snapshot enable for timing;
  // amo_launch equals mem_read_en && sq_check_is_amo_q.
  logic amo_launch;
  assign amo_launch = sq_check_is_amo_q && !i_flush_en && !i_flush_all && !i_mem_bus_busy &&
                      sq_can_issue && !cached_launch_hold_q;

  always_ff @(posedge i_clk) begin
    // Snapshot every request handed to the router: a fast-tier (BRAM/MMIO)
    // launch into the single fast snapshot, a cached launch into its slot.
    // An MMIO handoff keeps the fast snapshot to itself: the router's pending
    // bit, part of the wrapper's i_mem_bus_busy, blocks every later launch
    // through the router's accept cycle.
    if (fast_capture) begin
      fast_idx      <= launch_mem_issue_idx;
      fast_addr     <= launch_mem_issue_addr;
      fast_l0_lo    <= sq_check_l0_lo_q;
      fast_size     <= launch_mem_issue_size;
      fast_is_fp    <= sq_check_is_fp_q;
      fast_is_lr    <= sq_check_is_lr_q;
      fast_is_amo   <= sq_check_is_amo_q;
      fast_is_mmio  <= sq_check_is_mmio_q;
      fast_sign_ext <= sq_check_sign_ext_q;
      fast_rob_tag  <= sq_check_rob_tag_q;
    end
    if (amo_launch && !launching_is_cached) begin
      fast_amo_kind <= lq_amo_kind[launch_mem_issue_idx];
      fast_amo_rs2  <= lq_amo_rs2_rd;
    end
    for (int sl = 0; sl < CachedSlots; sl++) begin
      if (cs_alloc_free_oh[sl] && sq_check_pending) begin
        cs_idx[sl]      <= launch_mem_issue_idx;
        cs_addr[sl]     <= launch_mem_issue_addr;
        cs_l0_lo[sl]    <= sq_check_l0_lo_q;
        cs_size[sl]     <= launch_mem_issue_size;
        cs_is_fp[sl]    <= sq_check_is_fp_q;
        cs_is_lr[sl]    <= sq_check_is_lr_q;
        cs_is_amo[sl]   <= sq_check_is_amo_q;
        cs_sign_ext[sl] <= sq_check_sign_ext_q;
        cs_rob_tag[sl]  <= sq_check_rob_tag_q;
      end
    end
    if (amo_launch && launching_is_cached) begin
      cs_amo_kind[cs_alloc_idx] <= lq_amo_kind[launch_mem_issue_idx];
      cs_amo_rs2[cs_alloc_idx]  <= lq_amo_rs2_rd;
    end
  end
`ifndef SYNTHESIS
  // Checked out of reset: the staging registers start arbitrary.
`ifdef FORMAL
  always_comb if (sim_reset_seen_q && i_rst_n && (!PROBE_LAUNCH || staged_payload_seen_q)) begin
`else
  always @(posedge i_clk)
    if (sim_reset_seen_q && i_rst_n && (!PROBE_LAUNCH || staged_payload_seen_q)) begin
`endif
`ifndef FORMAL
    if (!$isunknown({amo_launch, mem_read_en, sq_check_is_amo_q}))
`endif
    begin
      p_amo_launch_is_the_amo_launch : assert (amo_launch == (mem_read_en && sq_check_is_amo_q));
    end
  end
`endif

  // -----------------------------------------------------------------
  // Internal data: registered AMO write payload and completion identity.
  // AMO operation and rs2 come from launch snapshots. With simultaneous
  // response and launch, nonblocking assignments consume the responding
  // request's snapshot before installing the next one.
  // -----------------------------------------------------------------
  // AMO operand width: .W forms select the addressed word of the response
  // beat by addr[2] and compute at 32 bits (the rd old value sign-extends at
  // XLEN=64, the RV64A semantic); .D forms use the full beat (XLEN=64 only,
  // enforced by decode).
  logic [XLEN-1:0] amo_beat_word;
  assign amo_beat_word = XLEN'(i_mem_read_data[issued_addr[2]*32+:32]);
  logic issued_amo_is_d;
  assign issued_amo_is_d = (riscv_pkg::mem_size_e'(issued_size) == riscv_pkg::MEM_SIZE_DOUBLE);
  logic [XLEN-1:0] amo_old_word_sext;
  assign amo_old_word_sext = {{(XLEN - 32) {amo_beat_word[31]}}, amo_beat_word[31:0]};
  logic [XLEN-1:0] amo_response_old_value;
  logic [XLEN-1:0] amo_compute_result;
  logic [1:0] amo_response_minmax_relation_d;
  logic [1:0] amo_response_minmax_relation_w;
  logic amo_response_minmax_is_unsigned;
  logic amo_response_minmax_is_max;
  // AMO ordering permits responses only in IDLE. Guard capture locally so
  // even an invalid overlap cannot overwrite a stalled write's payload.
  assign amo_response_capture = accept_mem_response && !mem_response_error &&
      issued_is_amo && (amo_state == AMO_IDLE);
  assign amo_response_old_value = issued_amo_is_d ? XLEN'(i_mem_read_data) : amo_old_word_sext;
  // Reuse the old-value and rs2 capture registers for normal arithmetic.
  // .W's architectural old-value sign extension does not affect its low32
  // result; .W computes with the 32-bit function and zero-extends.
  assign amo_compute_result = amo_is_d_q ? amo_non_minmax_compute(
      amo_kind_q, amo_old_value, amo_minmax_rs2_q
  ) : XLEN'(amo_non_minmax_compute32(
      amo_kind_q, amo_old_value[31:0], amo_minmax_rs2_q[31:0]
  ));
  assign amo_response_is_minmax = is_amo_minmax_kind(issued_amo_kind);
  // Capture raw relations independently for timing, before width or mode selection.
  assign amo_response_minmax_relation_d[1] = (XLEN'(i_mem_read_data) == issued_amo_rs2);
  assign amo_response_minmax_relation_d[0] = (XLEN'(i_mem_read_data) < issued_amo_rs2);
  // .W compares both beat words before selecting with issued_addr[2], for timing.
  logic [1:0] amo_response_minmax_relation_w_lo;
  logic [1:0] amo_response_minmax_relation_w_hi;
  assign amo_response_minmax_relation_w_lo[1] = (i_mem_read_data[31:0] == issued_amo_rs2[31:0]);
  assign amo_response_minmax_relation_w_lo[0] = (i_mem_read_data[31:0] < issued_amo_rs2[31:0]);
  assign amo_response_minmax_relation_w_hi[1] = (i_mem_read_data[63:32] == issued_amo_rs2[31:0]);
  assign amo_response_minmax_relation_w_hi[0] = (i_mem_read_data[63:32] < issued_amo_rs2[31:0]);
  assign amo_response_minmax_relation_w = issued_addr[2] ? amo_response_minmax_relation_w_hi :
                                                           amo_response_minmax_relation_w_lo;
`ifndef SYNTHESIS
  // The selected relation equals comparing the addressed word itself.
  always_ff @(posedge i_clk) if (sim_reset_seen_q) begin
    if (amo_response_capture
`ifndef FORMAL
        && !$isunknown({i_mem_read_data, issued_amo_rs2[31:0], issued_addr[2]})
`endif
        ) begin
      p_amo_relation_w_select_exact :
      assert (amo_response_minmax_relation_w ==
              {amo_beat_word[31:0] == issued_amo_rs2[31:0],
               amo_beat_word[31:0] < issued_amo_rs2[31:0]});
    end
  end
`endif
  assign amo_response_minmax_is_unsigned =
      (issued_amo_kind == AMO_KIND_MINU) || (issued_amo_kind == AMO_KIND_MAXU);
  assign amo_response_minmax_is_max =
      (issued_amo_kind == AMO_KIND_MAX) || (issued_amo_kind == AMO_KIND_MAXU);

  always_ff @(posedge i_clk) begin
    if (amo_response_capture) begin
      amo_old_value <= amo_response_old_value;
      amo_entry_idx <= issued_idx;
      amo_write_addr_q <= issued_addr;
      amo_l0_lo_q <= issued_l0_lo;
      // Same source, same edge, same enable as the address: the flag is its
      // decode for as long as it is held (the write-active hold included).
      amo_write_is_cached_q <= is_cached_addr(issued_addr);
      amo_kind_q <= issued_amo_kind;
      amo_minmax_rs2_q <= issued_amo_rs2;
      amo_is_d_q <= issued_amo_is_d;
      amo_is_minmax_q <= amo_response_is_minmax;
      amo_minmax_relation_d_q <= amo_response_minmax_relation_d;
      amo_minmax_relation_w_q <= amo_response_minmax_relation_w;
      amo_minmax_is_unsigned_q <= amo_response_minmax_is_unsigned;
      amo_minmax_is_max_q <= amo_response_minmax_is_max;
    end
    // A killed COMPUTE may write hidden data. Reset/recovery cancels control,
    // and each later ordinary AMO replaces the data before ACTIVE. Omit flush
    // and age gates from the payload enable for timing.
    if (amo_state == AMO_COMPUTE) amo_write_data_q <= amo_compute_result;
  end

  // -----------------------------------------------------------------
  // Internal data: reservation address
  // -----------------------------------------------------------------
  always_ff @(posedge i_clk) begin
    if (accept_mem_response && issued_is_lr && !mem_response_error) begin
      reservation_addr <= issued_addr;
    end
  end

  if (1'b1) begin : gen_coherent_reservation_size
    always_ff @(posedge i_clk) begin
      if (accept_mem_response && issued_is_lr && !mem_response_error)
        reservation_size <= 3'(issued_size);
    end
  end

  // Queued results and bypasses share one capture decision. A held
  // completion remains valid until it transfers or is flushed.
  (* keep = "true" *) wire cdb_stage_hold;
  assign cdb_stage_hold = !cdb_stage_slot_available && !cdb_stage_result_flushed;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      cdb_stage_valid <= 1'b0;
    end else begin
      cdb_stage_valid <= cdb_stage_hold || cdb_stage_capture;
    end
  end

  wire [riscv_pkg::ExcCauseWidth-1:0] coherent_cdb_cause_next;
  if (1'b1) begin : gen_coherent_cdb_cause
    (* keep = "true" *) riscv_pkg::exc_cause_t cause;
    always_comb begin
      cause = !misalign_bypass_data_sel ? riscv_pkg::exc_cause_t'('0) :
          lq_bypass_cause(riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q),
              !sq_check_pma_ok, sq_check_is_amo_q);
      if (issue_cdb_found) cause = issue_cdb_result.exc_cause;
    end
    assign coherent_cdb_cause_next = cause;
`ifndef SYNTHESIS
    riscv_pkg::exc_cause_t reference_cause;
    logic reference_seen = 1'b0;
    always_ff @(posedge i_clk) begin
      if (issue_cdb_fire || bypass_fire) begin
        reference_seen <= 1'b1;
        if (issue_cdb_found) reference_cause <= issue_cdb_result.exc_cause;
        else reference_cause <= !misalign_bypass_data_sel ? riscv_pkg::exc_cause_t'('0) :
            lq_bypass_cause(riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q),
                !sq_check_pma_ok, sq_check_is_amo_q);
      end
      if (sim_reset_seen_q && reference_seen) begin
        p_cdb_cause_capture_exact : assert (cdb_stage_data.exc_cause === reference_cause);
      end
    end
`endif
  end

  // Capture implies an available slot and no partial flush, so issue_cdb_found
  // equals issue_cdb_fire. The reduced bypass selects are likewise equivalent
  // under capture; omit flush and grant from payload selection for timing.
  always_ff @(posedge i_clk) begin
    // cdb_stage_data.value is only read while cdb_stage_valid is set; updating
    // it whenever the stage can accept a new result decouples its clock enables
    // from the late bypass-fire cone while preserving any held valid value.
    if (cdb_stage_slot_available) begin
      cdb_stage_data.value <= cdb_value_next;
    end
    if (cdb_stage_capture) begin
      cdb_stage_data.exc_cause <= coherent_cdb_cause_next;
      if (issue_cdb_found) begin
        cdb_stage_data.tag       <= issue_cdb_result.tag;
        cdb_stage_data.exception <= issue_cdb_result.exception;
        cdb_stage_data.fp_flags  <= issue_cdb_result.fp_flags;
        cdb_stage_bus_error_q    <= MEM_RESPONSE_ERRORS && lq_response_error[issue_cdb_idx];
      end else begin
        cdb_stage_bus_error_q <= 1'b0;
        cdb_stage_data.tag <= bypass_tag;
        cdb_stage_data.exception <= misalign_bypass_data_sel;
        // Parked MISALIGN/PAGE/ACCESS select load causes 4/13/5 or AMO causes 6/15/7
        // (Spike and the privileged spec). Otherwise PMA access faults outrank
        // misalignment; see lq_bypass_cause.
        cdb_stage_data.fp_flags <= '0;
      end
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // Check Phase A against the oldest valid, data-ready entry by registered age.
  logic sim_issue_cdb_found_ref;
  logic [IdxWidth-1:0] sim_issue_cdb_idx_ref;
  logic [ReorderBufferTagWidth-1:0] sim_issue_cdb_age_ref;
  always_comb begin
    sim_issue_cdb_found_ref = 1'b0;
    sim_issue_cdb_idx_ref   = '0;
    sim_issue_cdb_age_ref   = '0;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (lq_valid[i] && lq_data_valid[i] &&
          (!sim_issue_cdb_found_ref || (lq_entry_age_q[i] < sim_issue_cdb_age_ref))) begin
        sim_issue_cdb_found_ref = 1'b1;
        sim_issue_cdb_idx_ref   = IdxWidth'(i);
        sim_issue_cdb_age_ref   = lq_entry_age_q[i];
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && !$isunknown({lq_valid, lq_data_valid, lq_entry_age_q})) begin
      p_issue_cdb_physical_select_exact :
      assert (issue_cdb_found == sim_issue_cdb_found_ref && issue_cdb_idx == sim_issue_cdb_idx_ref);
    end
  end

  // Permanent age-order and oldest-eligible selection checks. Every mature
  // valid entry's registered age must match (lq_rob_tag - dep_head_q) and
  // order mature pairs identically to is_younger; no entry may be eligible in
  // its first valid cycle; and Phase A/B must pick the oldest eligible entry.
  logic [DEPTH-1:0] sim_age_mature;
  logic [DEPTH-1:0] sim_age_in_flight;
  logic [DEPTH-1:0] sim_age_mem_stored_elig;
  logic [DEPTH-1:0] sim_age_mem_update_elig;
  logic [DEPTH-1:0] sim_age_mem_elig;
  logic [DEPTH-1:0] sim_age_cdb_elig;
  logic [ReorderBufferTagWidth-1:0] sim_age_head_adv;
  logic sim_age_first_cycle_elig;
  logic sim_age_matches_dep_head;
  logic sim_age_pair_order_dep;
  logic sim_age_live_head_ok;
  logic sim_age_pair_order_live;
  logic sim_age_mem_oldest_ok;
  logic sim_age_cdb_oldest_ok;
  always_comb begin
    sim_age_mature = lq_valid & dep_identity_valid_q;
    sim_age_in_flight = sq_check_in_flight_mask | coherent_parked_q;
    sim_age_head_adv = i_rob_head_tag - dep_head_q;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      sim_age_mem_stored_elig[i] =
          lq_valid[i] && lq_addr_valid[i] && !lq_issued[i] && !lq_data_valid[i] &&
          !sim_age_in_flight[i] && !issue_block_q[i] &&
          (!lq_is_mmio[i] || rob_head_match_q[i]) &&
          (!(lq_is_lr[i] || lq_is_amo[i]) || (rob_head_match_q[i] && i_sq_committed_empty));
      sim_age_mem_update_elig[i] =
          i_addr_update.valid && lq_valid[i] && addr_update_pre_match_q[i] &&
          !lq_issued[i] && !lq_data_valid[i] && !sim_age_in_flight[i] && !issue_block_q[i] &&
          (!(lq_is_lr[i] || lq_is_amo[i]) || (rob_head_match_q[i] && i_sq_committed_empty));
      sim_age_cdb_elig[i] = lq_valid[i] && lq_data_valid[i];
    end
    sim_age_mem_elig = sim_age_mem_stored_elig | sim_age_mem_update_elig;
    sim_age_first_cycle_elig = |((sim_age_mem_elig | sim_age_cdb_elig) & dep_replaced_oh);

    sim_age_matches_dep_head = 1'b1;
    sim_age_live_head_ok = 1'b1;
    sim_age_pair_order_dep = 1'b1;
    sim_age_pair_order_live = 1'b1;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (sim_age_mature[i]) begin
        if (lq_entry_age_q[i] != ReorderBufferTagWidth'(lq_rob_tag[i] - dep_head_q))
          sim_age_matches_dep_head = 1'b0;
        if (sim_age_head_adv > ReorderBufferTagWidth'(lq_rob_tag[i] - dep_head_q))
          sim_age_live_head_ok = 1'b0;
      end
    end
    for (int unsigned i = 0; i < DEPTH; i++) begin
      for (int unsigned j = i + 1; j < DEPTH; j++) begin
        if (sim_age_mature[i] && sim_age_mature[j] && (lq_rob_tag[i] != lq_rob_tag[j])) begin
          if ((lq_entry_age_q[i] < lq_entry_age_q[j]) !=
              is_younger(lq_rob_tag[j], lq_rob_tag[i], dep_head_q))
            sim_age_pair_order_dep = 1'b0;
          if (sim_age_live_head_ok &&
              ((lq_entry_age_q[i] < lq_entry_age_q[j]) !=
               is_younger(lq_rob_tag[j], lq_rob_tag[i], i_rob_head_tag)))
            sim_age_pair_order_live = 1'b0;
        end
      end
    end

    sim_age_mem_oldest_ok = (issue_mem_found == (|sim_age_mem_elig));
    if (issue_mem_found) begin
      if (!sim_age_mem_elig[issue_mem_idx] ||
          (issue_mem_onehot != (DEPTH'(1) << issue_mem_idx)) ||
          (issue_mem_rob_tag != lq_rob_tag[issue_mem_idx]))
        sim_age_mem_oldest_ok = 1'b0;
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (sim_age_mem_elig[j] && (IdxWidth'(j) != issue_mem_idx) &&
            (lq_rob_tag[j] != lq_rob_tag[issue_mem_idx])) begin
          if (rob_head_match_q[j] && !rob_head_match_q[issue_mem_idx])
            sim_age_mem_oldest_ok = 1'b0;
          if (!rob_head_match_q[issue_mem_idx] &&
              is_younger(lq_rob_tag[issue_mem_idx], lq_rob_tag[j], dep_head_q))
            sim_age_mem_oldest_ok = 1'b0;
          if (sim_age_live_head_ok && !rob_head_match_q[issue_mem_idx] &&
              is_younger(lq_rob_tag[issue_mem_idx], lq_rob_tag[j], i_rob_head_tag))
            sim_age_mem_oldest_ok = 1'b0;
        end
      end
    end

    sim_age_cdb_oldest_ok = (issue_cdb_found == (|sim_age_cdb_elig));
    if (issue_cdb_found) begin
      if (!sim_age_cdb_elig[issue_cdb_idx]) sim_age_cdb_oldest_ok = 1'b0;
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (sim_age_cdb_elig[j] && (IdxWidth'(j) != issue_cdb_idx) &&
            (lq_rob_tag[j] != lq_rob_tag[issue_cdb_idx])) begin
          if (is_younger(lq_rob_tag[issue_cdb_idx], lq_rob_tag[j], dep_head_q))
            sim_age_cdb_oldest_ok = 1'b0;
          if (sim_age_live_head_ok &&
              is_younger(lq_rob_tag[issue_cdb_idx], lq_rob_tag[j], i_rob_head_tag))
            sim_age_cdb_oldest_ok = 1'b0;
        end
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n &&
        !$isunknown({lq_valid, dep_identity_valid_q, lq_addr_valid, lq_issued, lq_data_valid,
                     addr_update_pre_match_q, rob_head_match_q, issue_block_q,
                     sq_check_in_flight_mask, coherent_parked_q, i_addr_update.valid,
                     i_sq_committed_empty, dep_head_q, i_rob_head_tag, lq_entry_age_q})) begin
      p_sim_no_first_cycle_eligible : assert (!sim_age_first_cycle_elig);
      p_sim_mature_age_matches_dep_head : assert (sim_age_matches_dep_head);
      p_sim_mature_pair_age_order_dep : assert (sim_age_pair_order_dep);
      p_sim_mature_pair_age_order_live : assert (sim_age_pair_order_live);
      p_sim_issue_mem_oldest_eligible : assert (sim_age_mem_oldest_ok);
      p_sim_issue_cdb_oldest_eligible : assert (sim_age_cdb_oldest_ok);
    end
  end
`endif
`endif

  // ===========================================================================
  // Simulation Assertions
  // ===========================================================================
`ifndef SYNTHESIS
`ifndef FORMAL
  // Entries named by the fast tracker or a live cached slot.
  logic [DEPTH-1:0] sim_resp_owned;
  always_comb begin
    sim_resp_owned = '0;
    if (mem_outstanding) sim_resp_owned[fast_idx] = 1'b1;
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      if (cs_valid[sl] && !cs_drop[sl]) sim_resp_owned[cs_idx[sl]] = 1'b1;
    end
  end

  always @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n) begin
      if (i_alloc.valid && full) $warning("LQ: allocation attempted when full");
      if (sq_check_pending &&
          ((sq_check_addr_q[SqCheckCopyMsb:3] !== sq_check_addr_q_b) ||
           (sq_check_addr_q[SqCheckCopyMsb:3] !== sq_check_addr_q_c) ||
           (sq_check_addr_q[SqCheckCopyMsb:3] !== sq_check_addr_q_d)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: phase-identical SQ address anchors diverged");
      // Flush-cycle requests are legal; allocation gates reject them like the ROB.
      if (i_alloc_2.valid && i_alloc.valid && full_for_2)
        $warning("LQ: slot-2 alloc offered with full_for_2 set and slot-1 valid");
      if (i_alloc_2.valid && !i_alloc.valid && full)
        $warning("LQ: slot-2 alloc attempted alone when full");
      if (i_flush_all && accept_mem_response)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: accepted memory response during full flush");
      if (i_flush_all && cache_fill_valid)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: filled L0 cache during full flush");
      // Never full-flush an active AMO write: memory could change after its
      // instruction is squashed, then trap recovery could execute it again. The
      // trap unit's AMO interrupt shield prevents this. COMPUTE may cancel
      // because it has not launched a write (load queue README, "AMO sequence").
      if (i_flush_all && (amo_state == AMO_WRITE_ACTIVE || o_amo_mem_write_en))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: full flush while an AMO memory write is in flight (orphaned write)");
      // Only one AMO may await computation or write completion. AMO_IDLE capture
      // gating also protects the payload against invalid overlapping responses.
      if (accept_mem_response && issued_is_amo && (amo_state != AMO_IDLE))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: overlapping AMO response arrived while an owner was active");
      // Each live cached slot must name its launched entry: valid, issued, and
      // holding the saved ROB tag. Live slots and new launches cannot share an
      // entry. A response must complete only its initiating load. Never recheck a
      // drop-marked slot's stale tag against later flushes; see cs_flushed.
      for (int sl = 0; sl < int'(CachedSlots); sl++) begin
        if (cs_valid[sl] && !cs_drop[sl] &&
            !(lq_valid[cs_idx[sl]] && lq_issued[cs_idx[sl]] &&
              (lq_rob_tag[cs_idx[sl]] == cs_rob_tag[sl])))
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error(
              "LQ: live cached slot %0d (tag %0d) names entry %0d (valid %0d issued %0d tag %0d)",
              sl,
              cs_rob_tag[sl],
              cs_idx[sl],
              lq_valid[cs_idx[sl]],
              lq_issued[cs_idx[sl]],
              lq_rob_tag[cs_idx[sl]]
          );
        for (int sl2 = sl + 1; sl2 < int'(CachedSlots); sl2++) begin
          if (cs_valid[sl] && !cs_drop[sl] && cs_valid[sl2] && !cs_drop[sl2] &&
              (cs_idx[sl] == cs_idx[sl2]))
`ifdef FROST_SIM_ASSERTIONS
            assert (1'b0) else
`endif
            $error("LQ: live cached slots %0d and %0d both name entry %0d", sl, sl2, cs_idx[sl]);
        end
        if (mem_read_en && cs_valid[sl] && !cs_drop[sl] && (cs_idx[sl] == launch_mem_issue_idx))
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error(
              "LQ: launch of entry %0d while live cached slot %0d still names it",
              launch_mem_issue_idx,
              sl
          );
      end
      if (mem_read_en &&
          !(lq_valid[launch_mem_issue_idx] && !lq_issued[launch_mem_issue_idx] &&
            (lq_rob_tag[launch_mem_issue_idx] == sq_check_rob_tag_q)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "LQ: launch of entry %0d (valid %0d issued %0d tag %0d) from a staged copy tagged %0d",
            launch_mem_issue_idx,
            lq_valid[launch_mem_issue_idx],
            lq_issued[launch_mem_issue_idx],
            lq_rob_tag[launch_mem_issue_idx],
            sq_check_rob_tag_q
        );
      if (accept_mem_response && resp_from_slot &&
          (cs_rob_tag[resp_slot] != lq_rob_tag[issued_idx]))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "LQ: cached response of slot %0d (tag %0d) accepted by entry %0d holding tag %0d",
            resp_slot,
            cs_rob_tag[resp_slot],
            issued_idx,
            lq_rob_tag[issued_idx]
        );
      if (accept_mem_response && !resp_from_slot && (fast_rob_tag != lq_rob_tag[fast_idx]))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "LQ: fast-tier response (tag %0d) accepted by entry %0d holding tag %0d",
            fast_rob_tag,
            fast_idx,
            lq_rob_tag[fast_idx]
        );
      // Until a launched ordinary load has data, a fast tracker or live cached
      // slot must name it. A new fast launch replaces the snapshot only when the
      // prior response arrives, one cycle after acceptance. Head-load counters
      // rely on this timing.
      for (int unsigned i = 0; i < DEPTH; i++) begin
        if (lq_valid[i] && lq_issued[i] && !lq_data_valid[i] && !lq_is_amo[i] && !sim_resp_owned[i])
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error(
              "LQ: launched load in entry %0d (tag %0d) owes a response but has no owner",
              i,
              lq_rob_tag[i]
          );
      end
      // Slot-1 and slot-2 must never target the same physical entry.
      if (slot1_alloc_en && slot2_alloc_en && (alloc_target[IdxWidth-1:0] == slot2_alloc_idx))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: slot-1 and slot-2 alloc collide on entry %0d", alloc_target[IdxWidth-1:0]);
      if (!$onehot0(slot1_alloc_oh) || !$onehot0(slot2_alloc_oh))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: allocation steering is not onehot-or-zero");
      if ((|slot1_alloc_oh) != slot1_alloc_en || (|slot2_alloc_oh) != slot2_alloc_en)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: allocation steering lost or invented an accepted request");
      if (|(slot1_alloc_oh & slot2_alloc_oh))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: slot-1 and slot-2 onehot allocation pulses overlap");
      if (slot2_alloc_en != slot2_alloc_en_reference)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: expanded slot-2 allocation enable differs from the reference");
      if (slot2_alloc_oh != slot2_alloc_oh_reference)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: expanded slot-2 allocation pulses differ from the reference");
      if (alloc_oh != (slot1_alloc_oh | slot2_alloc_oh))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: merged allocation pulses differ from the slot pulses");
      if (dispatch_full_next != (dispatch_count_next == CountWidth'(DEPTH)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: expanded dispatch-full prediction differs from the count reference");
      if (dispatch_full_for_2_next != (dispatch_count_next >= CountWidth'(DEPTH - 1)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: expanded dispatch-full-for-2 prediction differs from the count reference");
      if (accept_mem_response && dep_replaced_oh[issued_idx])
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: memory response collided with a new physical generation");
      // COMPUTE retains only amo_entry_idx after releasing its response slot.
      // Reallocation could make its validity check pass for another instruction.
      // A live slot cannot be reallocated; check that invariant here.
      if ((amo_state == AMO_COMPUTE) && dep_replaced_oh[amo_entry_idx])
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: AMO compute owner's entry %0d was reallocated under it", amo_entry_idx);
      // The compact-kind write must have drained before launch snapshots it.
      // This is guaranteed by the intervening address/SQ-check staging edge.
      if (mem_read_en && sq_check_is_amo_q) begin
        if (amo_kind_alloc_present_q[0] &&
            dep_replaced_oh[amo_kind_alloc_idx_q[0]] &&
            (amo_kind_alloc_idx_q[0] == launch_mem_issue_idx))
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error("LQ: slot-1 AMO-kind write had not drained before launch");
        if (amo_kind_alloc_present_q[1] &&
            dep_replaced_oh[amo_kind_alloc_idx_q[1]] &&
            (amo_kind_alloc_idx_q[1] == launch_mem_issue_idx))
`ifdef FROST_SIM_ASSERTIONS
          assert (1'b0) else
`endif
          $error("LQ: slot-2 AMO-kind write had not drained before launch");
      end
      if (amo_state == AMO_WRITE_ACTIVE && amo_is_minmax_q &&
          (amo_minmax_selected_relation === 2'b11))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: active AMO MIN/MAX has an impossible {equal, less-than} relation");
      if (amo_state == AMO_WRITE_ACTIVE && amo_is_minmax_q &&
          amo_minmax_selected_relation[1] && amo_minmax_select_old_active)
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: active AMO MIN/MAX selected old on equality");
      if (amo_state == AMO_WRITE_ACTIVE && amo_is_minmax_q &&
          (amo_write_value !==
           (amo_minmax_select_old_active ? amo_old_value : amo_minmax_rs2_q)))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("LQ: active AMO MIN/MAX write no longer matches its captured relation");
    end
  end

  // A memory-side stall must not alter any part of the active write request.
  // This also catches an accidental dependency on the newer issued_* snapshot
  // while another response/launch sequence is being prepared.
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n || i_flush_all)
      (amo_state == AMO_WRITE_ACTIVE && !i_amo_mem_write_done) |=> (
          i_amo_mem_write_done ||
          ($stable(
      amo_old_value
  ) && $stable(
      amo_write_addr_q
  ) && $stable(
      amo_write_data_q
  ) && $stable(
      amo_minmax_rs2_q
  ) && $stable(
      amo_kind_q
  ) && $stable(
      amo_is_d_q
  ) && $stable(
      amo_is_minmax_q
  ) && $stable(
      amo_minmax_relation_d_q
  ) && $stable(
      amo_minmax_relation_w_q
  ) && $stable(
      amo_minmax_is_unsigned_q
  ) && $stable(
      amo_minmax_is_max_q
  ) && $stable(
      amo_minmax_select_old_active
  ) && $stable(
      o_amo_mem_write_en
  ) && $stable(
      o_amo_mem_write_addr
  ) && $stable(
      o_amo_mem_write_data
  ) && $stable(
      o_amo_mem_write_is_dword
  ) && $stable(
      o_amo_mem_write_is_cached
  ))))
  else $error("LQ: AMO write payload changed while memory withheld write_done");

  // The registered tier flag is, on every write-active cycle, the decode of
  // the address presented beside it. Idle forces it low with the address; the
  // check is enable-qualified so a cached region that starts at address zero
  // cannot trip it.
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      o_amo_mem_write_en |-> (o_amo_mem_write_is_cached == is_cached_addr(
      o_amo_mem_write_addr
  )))
  else $error("LQ: AMO write tier flag disagrees with the presented address");

  // The staged PMA check faults an AMO outside BRAM and the cached tier, so
  // no AMO write reaches a device.
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      o_amo_mem_write_en |-> riscv_pkg::pma_atomic_ok(
      o_amo_mem_write_addr
  ))
  else $error("LQ: AMO write outside the atomic PMA map");

  // MIN/MAX keep next-cycle write activation; normal AMOs spend exactly one
  // intervening COMPUTE cycle with no write, completion, or dependency release.
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n || i_flush_all)
      (amo_response_capture && amo_response_is_minmax)
      |=> (amo_state == AMO_WRITE_ACTIVE && o_amo_mem_write_en))
  else $error("LQ: MIN/MAX response-to-write latency changed");
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n || i_flush_all)
      (amo_response_capture && !amo_response_is_minmax)
      |=> (amo_state == AMO_COMPUTE && !o_amo_mem_write_en))
  else $error("LQ: normal AMO did not capture before computing");
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n || i_flush_all)
      amo_compute_commit |=> (amo_state == AMO_WRITE_ACTIVE &&
                             amo_write_data_q == $past(
      amo_compute_result
  )))
  else $error("LQ: normal AMO compute/result boundary changed");
  assert property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n || i_flush_all)
      (amo_state == AMO_COMPUTE && amo_compute_owner_killed) |=> (amo_state == AMO_IDLE))
  else $error("LQ: killed AMO compute owner failed to return to IDLE");
`endif
`endif

  // ===========================================================================
  // Formal Verification
  // ===========================================================================
`ifdef FORMAL
`ifndef F_LQ_PREMATCH_ONLY
`ifdef LQ_AMO_COMPUTE_LOCAL_PROOF
  // Check AMO transitions with unrestricted inputs, including unreachable
  // state combinations. Properties start at response or compute boundaries.
  reg [1:0] f_amo_past_valid = 2'b00;
  always @(posedge i_clk) f_amo_past_valid <= {f_amo_past_valid[0], 1'b1};
  wire f_amo_response_tier = is_cached_addr(issued_addr);
  wire [XLEN-1:0] f_amo_response_result = issued_amo_is_d ? amo_non_minmax_compute(
      issued_amo_kind, XLEN'(i_mem_read_data), issued_amo_rs2
  ) : XLEN'(amo_non_minmax_compute32(
      issued_amo_kind, amo_beat_word[31:0], issued_amo_rs2[31:0]
  ));

  always @(posedge i_clk) begin
    if (amo_state == AMO_COMPUTE) begin
      p_local_no_compute_write : assert (!o_amo_mem_write_en);
      p_local_no_compute_invalidate : assert (!amo_cache_inv);
      p_local_no_compute_done : assert (dep_done_oh == '0);
      p_local_no_compute_overwrite : assert (!amo_response_capture);
    end
    if ((amo_state == AMO_COMPUTE || amo_state == AMO_WRITE_ACTIVE) &&
        amo_write_addr_q[XLEN-1:CohLineLsb] == i_coh_query_addr[XLEN-1:CohLineLsb]) begin
      p_local_retained_line_busy : assert (o_coh_query_busy);
    end
    if (f_amo_past_valid[0]) begin
      if ($past(!i_rst_n || i_flush_all)) begin
        p_local_reset_kill : assert (amo_state == AMO_IDLE && !o_amo_mem_write_en);
      end
      if ($past(amo_state == AMO_COMPUTE)) begin
        // Dead payload capture is intentional even on reset/recovery.
        p_local_compute_payload : assert (amo_write_data_q == $past(amo_compute_result));
      end
      if ($past(i_rst_n && !i_flush_all)) begin
        if ($past(amo_response_capture)) begin
          p_local_capture_old : assert (amo_old_value == $past(amo_response_old_value));
          p_local_capture_rs2 : assert (amo_minmax_rs2_q == $past(issued_amo_rs2));
          p_local_capture_kind : assert (amo_kind_q == $past(issued_amo_kind));
          p_local_capture_width : assert (amo_is_d_q == $past(issued_amo_is_d));
          p_local_capture_addr : assert (amo_write_addr_q == $past(issued_addr));
          p_local_capture_tier : assert (amo_write_is_cached_q == $past(f_amo_response_tier));
          p_local_capture_index : assert (amo_entry_idx == $past(issued_idx));
          p_local_capture_mode : assert (amo_is_minmax_q == $past(amo_response_is_minmax));
          if ($past(amo_response_is_minmax)) begin
            p_local_minmax_latency : assert (amo_state == AMO_WRITE_ACTIVE && o_amo_mem_write_en);
          end else begin
            p_local_normal_latency : assert (amo_state == AMO_COMPUTE && !o_amo_mem_write_en);
          end
        end
        if ($past(amo_state == AMO_COMPUTE)) begin
          p_local_compute_owner_hold :
          assert ({amo_old_value, amo_minmax_rs2_q,
              amo_kind_q, amo_is_d_q, amo_is_minmax_q, amo_write_addr_q,
               amo_write_is_cached_q, amo_entry_idx} ==
              $past(
              {amo_old_value, amo_minmax_rs2_q, amo_kind_q, amo_is_d_q,
              amo_is_minmax_q, amo_write_addr_q,
               amo_write_is_cached_q, amo_entry_idx}
          ));
          if ($past(amo_compute_owner_killed)) begin
            p_local_compute_kill : assert (amo_state == AMO_IDLE && !o_amo_mem_write_en);
          end else begin
            p_local_compute_activate : assert (amo_state == AMO_WRITE_ACTIVE && o_amo_mem_write_en);
          end
        end
        if ($past(amo_state == AMO_WRITE_ACTIVE && !i_amo_mem_write_done)) begin
          p_local_active_hold :
          assert (amo_state == AMO_WRITE_ACTIVE &&
              {amo_old_value, amo_write_data_q, amo_minmax_rs2_q, amo_kind_q,
               amo_is_d_q, amo_is_minmax_q, amo_write_addr_q,
               amo_write_is_cached_q, amo_entry_idx,
               amo_minmax_relation_d_q, amo_minmax_relation_w_q,
               amo_minmax_is_unsigned_q, amo_minmax_is_max_q} ==
              $past(
              {amo_old_value, amo_write_data_q, amo_minmax_rs2_q, amo_kind_q,
               amo_is_d_q, amo_is_minmax_q, amo_write_addr_q,
               amo_write_is_cached_q, amo_entry_idx,
               amo_minmax_relation_d_q, amo_minmax_relation_w_q,
               amo_minmax_is_unsigned_q, amo_minmax_is_max_q}
          ));
        end
      end
    end
    if (f_amo_past_valid[1] && $past(
            amo_response_capture && !amo_response_is_minmax, 2
        ) && $past(
            amo_compute_commit
        )) begin
      p_local_original_result : assert (amo_write_data_q == $past(f_amo_response_result, 2));
      cover_local_normal_active : cover (amo_state == AMO_WRITE_ACTIVE && o_amo_mem_write_en);
    end
  end
`else
  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  logic [DEPTH-1:0] f_lq_valid_q;
  logic             f_rst_n_q;
  logic             f_dispatch_exact_q;
  always @(posedge i_clk) begin
    f_lq_valid_q       <= lq_valid;
    f_rst_n_q          <= i_rst_n;
    f_dispatch_exact_q <= !free_entry_en && !i_flush_en && !i_flush_all;
  end

  logic [ReorderBufferTagWidth-1:0] f_pre_issue_rob_tag_q;
  logic                             f_pre_issue_needs_lq_q;
  always @(posedge i_clk) begin
    f_pre_issue_rob_tag_q  <= i_pre_issue_rob_tag;
    f_pre_issue_needs_lq_q <= i_pre_issue_needs_lq;
  end

  always @(posedge i_clk) begin
    if (f_past_valid) assume (i_rst_n);
  end

  if (PREISSUE_CANDIDATES) begin : gen_formal_preissue_contract
    always_comb begin
      if (i_rst_n && i_pre_issue_needs_lq) begin
`ifdef LQ_IDENTITY_WITNESS
        a_preissue_candidate_tag :
`endif
        assume (i_pre_issue_rob_tag ==
            i_pre_issue_rob_tags[i_pre_issue_sel*ReorderBufferTagWidth +: ReorderBufferTagWidth]);
        // MEM_RS and DMMU S1->S2 advance a tag out of pre-issue when it
        // delivers i_addr_update, so the same ROB tag never pre-issues on the
        // cycle its address update arrives.
        if (i_addr_update.valid) assume (i_pre_issue_rob_tag != i_addr_update.rob_tag);
      end
    end
    if (PREISSUE_READY_PICK) begin : gen_formal_ready_pick_contract
      wire [PREISSUE_RS_DEPTH-1:0] f_sel_ready =
          i_pre_issue_ready[i_pre_issue_sel*PREISSUE_RS_DEPTH +: PREISSUE_RS_DEPTH];
      logic [ReorderBufferTagWidth-1:0] f_sel_pick_tag;
      always_comb begin
        f_sel_pick_tag = i_pre_issue_entry_tags[0 +: ReorderBufferTagWidth];
        for (int rs_entry = PREISSUE_RS_DEPTH - 1; rs_entry >= 0; rs_entry--) begin
          if (f_sel_ready[rs_entry])
            f_sel_pick_tag = i_pre_issue_entry_tags[rs_entry*ReorderBufferTagWidth +:
                                                    ReorderBufferTagWidth];
        end
        if (i_rst_n && i_pre_issue_needs_lq) begin
          assume (i_pre_issue_rob_tag ==
              (i_pre_issue_direct ? i_pre_issue_direct_tag : f_sel_pick_tag));
        end
      end
    end
  end

  // Every SQ quarter must see the same address for a live staged probe.
  always_comb begin
    if (i_rst_n && sq_check_pending) begin
      p_sq_check_addr_b_phase_identity : assert (o_sq_check_addr_b == o_sq_check_addr);
      p_sq_check_addr_c_phase_identity : assert (o_sq_check_addr_c == o_sq_check_addr);
      p_sq_check_addr_d_phase_identity : assert (o_sq_check_addr_d == o_sq_check_addr);
    end
  end

  // -------------------------------------------------------------------------
  // Structural constraints (assumes)
  // -------------------------------------------------------------------------

  // Flush-cycle requests are legal but must not allocate, matching the ROB.
  always_comb begin
    if (i_rst_n && (i_flush_all || i_flush_en)) begin
      p_no_alloc_during_flush : assert (!slot1_alloc_en && !slot2_alloc_en);
    end
  end

  // The compact AMO-kind FF array has independent slot-1/slot-2 indexed
  // writes. A dual allocation must preserve the queue allocator's
  // distinct-address contract so neither write can overwrite the other.
  always_comb begin
    if (i_rst_n && slot1_alloc_en && slot2_alloc_en) begin
      p_alloc_ports_distinct : assert (alloc_target[IdxWidth-1:0] != slot2_alloc_idx);
    end
    if (i_rst_n) begin
      p_slot1_dispatch_reservation_covers_alloc :
      assert (!slot1_alloc_en || dispatch_slot1_reserve);
      p_slot2_dispatch_reservation_covers_alloc :
      assert (!slot2_alloc_en || dispatch_slot2_reserve);
      p_dispatch_reservation_bounded : assert (dispatch_count_next <= CountWidth'(DEPTH));
      p_slot1_alloc_onehot0 : assert ($onehot0(slot1_alloc_oh));
      p_slot2_alloc_onehot0 : assert ($onehot0(slot2_alloc_oh));
      p_slot1_alloc_preserved : assert ((|slot1_alloc_oh) == slot1_alloc_en);
      p_slot2_alloc_preserved : assert ((|slot2_alloc_oh) == slot2_alloc_en);
      p_alloc_onehots_disjoint : assert (!(|(slot1_alloc_oh & slot2_alloc_oh)));
      p_alloc_oh_is_slot_union : assert (alloc_oh == (slot1_alloc_oh | slot2_alloc_oh));
      p_dispatch_full_next_reference :
      assert (dispatch_full_next == (dispatch_count_next == CountWidth'(DEPTH)));
      p_dispatch_full_for_2_next_reference :
      assert (dispatch_full_for_2_next == (dispatch_count_next >= CountWidth'(DEPTH - 1)));
`ifndef SYNTHESIS
      // The enable-then-steer references are declared outside synthesis.
      p_slot2_alloc_en_reference : assert (slot2_alloc_en == slot2_alloc_en_reference);
      p_slot2_alloc_oh_reference : assert (slot2_alloc_oh == slot2_alloc_oh_reference);
`endif
      if (free_entry_en && lq_valid[free_entry_idx]) begin
        p_freed_entry_not_slot1_alloc_target : assert (!slot1_alloc_oh[free_entry_idx]);
        p_freed_entry_not_slot2_alloc_target : assert (!slot2_alloc_oh[free_entry_idx]);
      end
    end
  end

  // The compact operation payload must be resident before an AMO launch
  // snapshots it. Even an address update in the first cycle after allocation
  // only captures SQ-check; phase-2 and launch occur later.
  always_comb begin
    if (i_rst_n && mem_read_en && sq_check_is_amo_q) begin
      p_amo_kind_slot1_write_drained :
      assert (!amo_kind_alloc_present_q[0] ||
              !dep_replaced_oh[amo_kind_alloc_idx_q[0]] ||
              (amo_kind_alloc_idx_q[0] != launch_mem_issue_idx));
      p_amo_kind_slot2_write_drained :
      assert (!amo_kind_alloc_present_q[1] ||
              !dep_replaced_oh[amo_kind_alloc_idx_q[1]] ||
              (amo_kind_alloc_idx_q[1] != launch_mem_issue_idx));
    end
  end

  // Generation initialization and an old generation's response must never
  // target the same physical entry on one edge.
  always_comb begin
    if (i_rst_n && accept_mem_response) begin
      p_response_not_new_generation : assert (!dep_replaced_oh[issued_idx]);
    end
  end

  // Dispatch allocates only while the registered flags it reads show room:
  // slot 1 against o_dispatch_full, slot 2 against o_dispatch_full_for_2 when
  // slot 1 also allocates. dispatch_admission proves this of dispatch
  // (p_lq_alloc_has_room, p_lq_alloc_2_has_room); the wrapper and router only
  // pass the packets on or drop them. The exact-occupancy rules follow from
  // p_dispatch_full_never_understates and its for-2 twin below.
  always_comb begin
    if (dispatch_full_q) assume (!i_alloc.valid);
    if (i_alloc.valid && dispatch_full_for_2_q) assume (!i_alloc_2.valid);
    if (!i_alloc.valid && dispatch_full_q) assume (!i_alloc_2.valid);
  end

  // Address updates may overlap flush. The CAM reads pre-edge validity, so a
  // killed entry may receive a payload write. Full flush clears control state;
  // partial flush clears killed entries' validity. Those writes stay hidden.

  // The registered address-update pre-match is driven by MEM_RS look-ahead one
  // cycle before the matching address update arrives.
  always_comb begin
    if (i_rst_n && i_addr_update.valid) begin
      assume (f_pre_issue_needs_lq_q);
      assume (i_addr_update.rob_tag == f_pre_issue_rob_tag_q);
    end
  end

  // The ROB allocates a unique tag per in-flight instruction, so two live LQ
  // entries cannot have the same producer tag.
  always_comb begin
    if (i_rst_n) begin
      for (int i = 0; i < DEPTH; i++) begin
        for (int j = i + 1; j < DEPTH; j++) begin
          assume (!lq_valid[i] || !lq_valid[j] || (lq_rob_tag[i] != lq_rob_tag[j]));
        end
      end
    end
  end

  // The ROB tag uniqueness assumption extends to slot-2 alloc.
  always_comb begin
    if (i_rst_n && i_alloc.valid && i_alloc_2.valid) begin
      assume (i_alloc.rob_tag != i_alloc_2.rob_tag);
    end
  end

  // A fast-tier response belongs either to the live outstanding read or to
  // the armed stale-response drain. A partial flush moves a killed request
  // from mem_outstanding to drop_mem_response_pending, so allowing the latter
  // case is necessary for formal to explore the late-drain behavior.
  // A cached response names a slot that was launched and not yet answered
  // (live or drop-marked): the router never answers a slot it canceled.
  // The SQ reports a forwardable store only as the winning match
  // (sq_forwarding_unit), which the forwarding tasks rely on.
  always_comb assume (!i_sq_forward.can_forward || i_sq_forward.match);
  always_comb begin
    if (i_mem_read_valid) begin
      if (i_mem_read_is_cached)
        assume (cs_valid[i_mem_read_id]);
        else assume (mem_outstanding || drop_mem_response_pending);
    end
  end

  // -------------------------------------------------------------------------
  // Combinational assertions
  // -------------------------------------------------------------------------

  // Capture raw .D/.W unsigned relations before width or mode selection for
  // timing. Explicit equality lets MAX distinguish GT from EQ afterward.
  always_comb begin
    if (i_rst_n && accept_mem_response && issued_is_amo) begin
      p_amo_relation_d_exact :
      assert (amo_response_minmax_relation_d == {
        XLEN'(i_mem_read_data) == issued_amo_rs2,
        XLEN'(i_mem_read_data) < issued_amo_rs2
      });
      p_amo_relation_w_exact :
      assert (amo_response_minmax_relation_w == {
        amo_beat_word[31:0] == issued_amo_rs2[31:0],
        amo_beat_word[31:0] < issued_amo_rs2[31:0]
      });
      p_amo_relation_d_legal : assert (amo_response_minmax_relation_d != 2'b11);
      p_amo_relation_w_legal : assert (amo_response_minmax_relation_w != 2'b11);

      case (issued_amo_kind)
        AMO_KIND_MIN: begin
          p_amo_min_is_minmax : assert (amo_response_is_minmax);
          p_amo_min_is_signed : assert (!amo_response_minmax_is_unsigned);
          p_amo_min_is_min : assert (!amo_response_minmax_is_max);
        end
        AMO_KIND_MAX: begin
          p_amo_max_is_minmax : assert (amo_response_is_minmax);
          p_amo_max_is_signed : assert (!amo_response_minmax_is_unsigned);
          p_amo_max_is_max : assert (amo_response_minmax_is_max);
        end
        AMO_KIND_MINU: begin
          p_amo_minu_is_minmax : assert (amo_response_is_minmax);
          p_amo_minu_is_unsigned : assert (amo_response_minmax_is_unsigned);
          p_amo_minu_is_min : assert (!amo_response_minmax_is_max);
        end
        AMO_KIND_MAXU: begin
          p_amo_maxu_is_minmax : assert (amo_response_is_minmax);
          p_amo_maxu_is_unsigned : assert (amo_response_minmax_is_unsigned);
          p_amo_maxu_is_max : assert (amo_response_minmax_is_max);
        end
        default: begin
          p_amo_non_minmax_identity : assert (!amo_response_is_minmax);
          p_amo_non_minmax_not_unsigned : assert (!amo_response_minmax_is_unsigned);
          p_amo_non_minmax_not_max : assert (!amo_response_minmax_is_max);
        end
      endcase
    end
  end

  // Once active, MIN/MAX derives the exact old-vs-rs2 selection only from
  // registered relations, mode, width, and operands. The reference functions
  // above use strict comparisons, so equality selects rs2 for both MIN and
  // MAX.
  always_comb begin
    if (i_rst_n && (amo_state == AMO_WRITE_ACTIVE)) begin
      p_amo_write_enabled : assert (o_amo_mem_write_en);
      if (amo_is_minmax_q) begin
        p_amo_active_relation_legal : assert (amo_minmax_selected_relation != 2'b11);
        if (amo_minmax_selected_relation[1]) begin
          p_amo_equality_selects_rs2 : assert (!amo_minmax_select_old_active);
        end
        unique case ({
          amo_minmax_is_unsigned_q, amo_minmax_is_max_q
        })
          2'b00: begin
            if (amo_is_d_q) begin
              p_amo_min_d_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old(
                  AMO_KIND_MIN, amo_old_value, amo_minmax_rs2_q
              ));
            end else begin
              p_amo_min_w_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old32(
                  AMO_KIND_MIN, amo_old_value[31:0], amo_minmax_rs2_q[31:0]
              ));
            end
          end
          2'b01: begin
            if (amo_is_d_q) begin
              p_amo_max_d_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old(
                  AMO_KIND_MAX, amo_old_value, amo_minmax_rs2_q
              ));
            end else begin
              p_amo_max_w_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old32(
                  AMO_KIND_MAX, amo_old_value[31:0], amo_minmax_rs2_q[31:0]
              ));
            end
          end
          2'b10: begin
            if (amo_is_d_q) begin
              p_amo_minu_d_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old(
                  AMO_KIND_MINU, amo_old_value, amo_minmax_rs2_q
              ));
            end else begin
              p_amo_minu_w_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old32(
                  AMO_KIND_MINU, amo_old_value[31:0], amo_minmax_rs2_q[31:0]
              ));
            end
          end
          2'b11: begin
            if (amo_is_d_q) begin
              p_amo_maxu_d_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old(
                  AMO_KIND_MAXU, amo_old_value, amo_minmax_rs2_q
              ));
            end else begin
              p_amo_maxu_w_selection :
              assert (amo_minmax_select_old_active == amo_minmax_select_old32(
                  AMO_KIND_MAXU, amo_old_value[31:0], amo_minmax_rs2_q[31:0]
              ));
            end
          end
        endcase
        p_amo_minmax_write_mux :
        assert (amo_write_value ==
                (amo_minmax_select_old_active ? amo_old_value : amo_minmax_rs2_q));
        if (amo_is_d_q) begin
          p_amo_minmax_write_data_d :
          assert (o_amo_mem_write_data == riscv_pkg::MemDataBits'(amo_write_value));
        end else begin
          p_amo_minmax_write_data_w :
          assert (o_amo_mem_write_data == {(riscv_pkg::MemDataBits / 32) {amo_write_value[31:0]}});
        end
      end else begin
        p_amo_normal_write_payload : assert (amo_write_value == amo_write_data_q);
      end
    end
  end

  // full and empty are mutually exclusive
  always_comb begin
    if (i_rst_n) begin
      p_full_empty_mutex : assert (!(o_full && o_empty));
    end
  end

  // The registered dispatch flags may lag frees and partial flushes, but
  // they must never advertise more capacity than the exact valid mask.
  // The reset-history guard excludes only the unconstrained initial state.
  always_comb begin
    if (f_past_valid && i_rst_n && f_rst_n_q) begin
      p_dispatch_full_never_understates : assert (!full || dispatch_full_q);
      p_dispatch_full_for_2_never_understates : assert (!full_for_2 || dispatch_full_for_2_q);
      if (f_dispatch_exact_q) begin
        p_dispatch_full_exact_without_clear : assert (dispatch_full_q == full);
        p_dispatch_full_for_2_exact_without_clear : assert (dispatch_full_for_2_q == full_for_2);
      end
    end
  end

  // Unique live ROB tags make the registered head identity at most one-hot.
  always_comb begin
    if (i_rst_n) begin
      p_rob_head_match_onehot : assert ($onehot0(rob_head_match_q));
    end
  end

  // Aggregate the row-wise invariants before asserting them: Yosys flattens
  // procedural assertion labels inside loops, whereas each aggregate below
  // becomes one stable formal cell independent of DEPTH.
  logic f_older_amo_blocks_match_rows;
  logic f_invalid_dep_state_drained;
  always_comb begin
    f_older_amo_blocks_match_rows = 1'b1;
    f_invalid_dep_state_drained   = 1'b1;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      f_older_amo_blocks_match_rows &= older_amo_block_q[i] == (|older_amo_dep_q[i]);
      if (!f_lq_valid_q[i]) begin
        f_invalid_dep_state_drained &= (older_amo_dep_q[i] == '0) && !older_amo_block_q[i];
      end
      f_invalid_dep_state_drained &= (older_amo_dep_q[i] & ~f_lq_valid_q) == '0;
    end
  end

  // The direct selector bits remain exact row reductions, including during
  // the one invalid cleanup cycle permitted after a partial flush.
  always_comb begin
    if (i_rst_n) begin
      p_older_amo_blocks_match_rows : assert (f_older_amo_blocks_match_rows);
    end
  end

  // An invalid pre-edge identity cannot carry dependency state across this
  // edge. This permits the first stale-high cycle after a partial flush (the
  // pre-edge identity was still valid), but proves both destination rows and
  // source columns drain during the complete invalid gap before reuse.
  always_comb begin
    if (f_past_valid && i_rst_n && f_rst_n_q) begin
      p_invalid_dep_state_drained : assert (f_invalid_dep_state_drained);
      p_replaced_dep_address_not_stored : assert ((dep_replaced_oh & lq_addr_valid) == '0);
      p_replaced_dep_address_not_pre_matched :
      assert ((dep_replaced_oh & addr_update_pre_match_q) == '0);
      p_replaced_dep_not_issued : assert ((dep_replaced_oh & lq_issued) == '0);
      p_replaced_dep_has_no_data : assert ((dep_replaced_oh & lq_data_valid) == '0);
      p_replaced_dep_not_in_sq_check : assert ((dep_replaced_oh & sq_check_in_flight_mask) == '0);
    end
  end

  // Whenever a stored MMIO entry is eligible at the ROB head, the dedicated
  // head path must dominate its redundant normal-scan admission and every
  // other candidate presented to the sq_check staging controller.
  always_comb begin
    if (i_rst_n && (|(head_mem_stored_onehot & lq_is_mmio))) begin
      p_head_mmio_priority_wins :
      assert (
          head_mem_stored_found && issue_mem_found && !issue_mem_from_update &&
          (issue_mem_onehot == head_mem_stored_onehot) &&
          (issue_mem_idx == head_mem_stored_idx));
    end
  end

`ifdef F_LQ_AGE_ORDER_PROOF
  // Permanent age-order and oldest-eligible selection proofs (checked by the
  // dedicated load_queue:bmc_age_order task so the main BMCs stay within their
  // solver budgets). Every mature valid entry's registered age equals
  // (lq_rob_tag - dep_head_q), mature pairs compare identically under
  // lq_entry_age_q and is_younger, no entry is eligible on its first valid
  // cycle, and Phase A/B pick the oldest eligible entry (including live
  // i_rob_head_tag order whenever the head stays within the mature ROB window).
  logic [DEPTH-1:0] f_age_mature;
  logic [DEPTH-1:0] f_age_in_flight;
  logic [DEPTH-1:0] f_age_mem_stored_elig;
  logic [DEPTH-1:0] f_age_mem_update_elig;
  logic [DEPTH-1:0] f_age_mem_elig;
  logic [DEPTH-1:0] f_age_cdb_elig;
  logic [ReorderBufferTagWidth-1:0] f_age_head_adv;
  logic f_age_first_cycle_elig;
  logic f_age_matches_dep_head;
  logic f_age_live_head_ok;
  logic f_age_pair_order_dep;
  logic f_age_pair_order_live;
  logic f_age_mem_oldest_ok;
  logic f_age_cdb_oldest_ok;
  always_comb begin
    f_age_mature = lq_valid & dep_identity_valid_q;
    f_age_in_flight = sq_check_in_flight_mask | coherent_parked_q;
    f_age_head_adv = i_rob_head_tag - dep_head_q;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      f_age_mem_stored_elig[i] =
          lq_valid[i] && lq_addr_valid[i] && !lq_issued[i] && !lq_data_valid[i] &&
          !f_age_in_flight[i] && !issue_block_q[i] &&
          (!lq_is_mmio[i] || rob_head_match_q[i]) &&
          (!(lq_is_lr[i] || lq_is_amo[i]) || (rob_head_match_q[i] && i_sq_committed_empty));
      f_age_mem_update_elig[i] =
          i_addr_update.valid && lq_valid[i] && addr_update_pre_match_q[i] &&
          !lq_issued[i] && !lq_data_valid[i] && !f_age_in_flight[i] && !issue_block_q[i] &&
          (!(lq_is_lr[i] || lq_is_amo[i]) || (rob_head_match_q[i] && i_sq_committed_empty));
      f_age_cdb_elig[i] = lq_valid[i] && lq_data_valid[i];
    end
    f_age_mem_elig = f_age_mem_stored_elig | f_age_mem_update_elig;
    f_age_first_cycle_elig = |((f_age_mem_elig | f_age_cdb_elig) & dep_replaced_oh);

    f_age_matches_dep_head = 1'b1;
    f_age_live_head_ok = 1'b1;
    f_age_pair_order_dep = 1'b1;
    f_age_pair_order_live = 1'b1;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (f_age_mature[i]) begin
        if (lq_entry_age_q[i] != ReorderBufferTagWidth'(lq_rob_tag[i] - dep_head_q))
          f_age_matches_dep_head = 1'b0;
        if (f_age_head_adv > ReorderBufferTagWidth'(lq_rob_tag[i] - dep_head_q))
          f_age_live_head_ok = 1'b0;
      end
    end
    for (int unsigned i = 0; i < DEPTH; i++) begin
      for (int unsigned j = i + 1; j < DEPTH; j++) begin
        if (f_age_mature[i] && f_age_mature[j] && (lq_rob_tag[i] != lq_rob_tag[j])) begin
          if ((lq_entry_age_q[i] < lq_entry_age_q[j]) !=
              is_younger(lq_rob_tag[j], lq_rob_tag[i], dep_head_q))
            f_age_pair_order_dep = 1'b0;
          if (f_age_live_head_ok &&
              ((lq_entry_age_q[i] < lq_entry_age_q[j]) !=
               is_younger(lq_rob_tag[j], lq_rob_tag[i], i_rob_head_tag)))
            f_age_pair_order_live = 1'b0;
        end
      end
    end

    f_age_mem_oldest_ok = (issue_mem_found == (|f_age_mem_elig));
    if (issue_mem_found) begin
      if (!f_age_mem_elig[issue_mem_idx] ||
          (issue_mem_onehot != (DEPTH'(1) << issue_mem_idx)) ||
          (issue_mem_rob_tag != lq_rob_tag[issue_mem_idx]))
        f_age_mem_oldest_ok = 1'b0;
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (f_age_mem_elig[j] && (IdxWidth'(j) != issue_mem_idx) &&
            (lq_rob_tag[j] != lq_rob_tag[issue_mem_idx])) begin
          if (rob_head_match_q[j] && !rob_head_match_q[issue_mem_idx])
            f_age_mem_oldest_ok = 1'b0;
          if (!rob_head_match_q[issue_mem_idx] &&
              is_younger(lq_rob_tag[issue_mem_idx], lq_rob_tag[j], dep_head_q))
            f_age_mem_oldest_ok = 1'b0;
          if (f_age_live_head_ok && !rob_head_match_q[issue_mem_idx] &&
              is_younger(lq_rob_tag[issue_mem_idx], lq_rob_tag[j], i_rob_head_tag))
            f_age_mem_oldest_ok = 1'b0;
        end
      end
    end

    f_age_cdb_oldest_ok = (issue_cdb_found == (|f_age_cdb_elig));
    if (issue_cdb_found) begin
      if (!f_age_cdb_elig[issue_cdb_idx]) f_age_cdb_oldest_ok = 1'b0;
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (f_age_cdb_elig[j] && (IdxWidth'(j) != issue_cdb_idx) &&
            (lq_rob_tag[j] != lq_rob_tag[issue_cdb_idx])) begin
          if (is_younger(lq_rob_tag[issue_cdb_idx], lq_rob_tag[j], dep_head_q))
            f_age_cdb_oldest_ok = 1'b0;
          if (f_age_live_head_ok &&
              is_younger(lq_rob_tag[issue_cdb_idx], lq_rob_tag[j], i_rob_head_tag))
            f_age_cdb_oldest_ok = 1'b0;
        end
      end
    end
  end

  always_comb begin
    if (f_past_valid && i_rst_n && f_rst_n_q) begin
      p_age_no_first_cycle_eligible : assert (!f_age_first_cycle_elig);
      p_age_mature_matches_dep_head : assert (f_age_matches_dep_head);
      p_age_mature_pair_order_dep : assert (f_age_pair_order_dep);
      p_age_mature_pair_order_live : assert (f_age_pair_order_live);
      p_age_issue_mem_oldest_eligible : assert (f_age_mem_oldest_ok);
      p_age_issue_cdb_oldest_eligible : assert (f_age_cdb_oldest_ok);
    end
  end
`endif  // F_LQ_AGE_ORDER_PROOF

  // o_count matches an independent popcount of lq_valid
  logic [CountWidth-1:0] f_valid_count;
  always_comb begin
    f_valid_count = '0;
    for (int i = 0; i < DEPTH; i++) begin
      f_valid_count = f_valid_count + {{(CountWidth - 1) {1'b0}}, lq_valid[i]};
    end
  end

  always_comb begin
    if (i_rst_n) begin
      p_count_consistent : assert (o_count == f_valid_count);
    end
  end

  // If all entries are valid, the buffer must report full.
  always_comb begin
    if (i_rst_n) begin
      p_all_valid_implies_full : assert (f_valid_count < CountWidth'(DEPTH) || o_full);
    end
  end

  // Memory launch uses the staged address, whose validity is sq_check_pending.
  always_comb begin
    if (i_rst_n && mem_read_en) begin
      p_no_mem_issue_without_addr : assert (sq_check_entry_valid && sq_check_entry_issueable);
    end
  end

  // No memory issue for already-issued entries
  always_comb begin
    if (i_rst_n && mem_read_en) begin
      p_no_mem_issue_when_issued : assert (!lq_issued[launch_mem_issue_idx]);
    end
  end

  // MMIO entries only issue when rob_tag == i_rob_head_tag
  always_comb begin
    if (i_rst_n && o_sq_check_valid && sq_check_is_mmio_q) begin
      p_mmio_only_at_head : assert (sq_check_rob_tag_q == i_rob_head_tag);
    end
  end

  // Only the ROB head may hand off MMIO on either launch path.
  always_comb begin
    if (i_rst_n && (launch_mem_issue || probe_launch_fire) && sq_check_is_mmio_q) begin
      p_mmio_handoff_only_when_head : assert (sq_check_rob_tag_q == i_rob_head_tag);
    end
  end

  // A cached launch requires a free slot. AMOs capture the responding slot's
  // snapshot and fence younger loads through older_amo_block. The ROB must
  // have retired all older loads before an AMO reaches head; an unconstrained
  // i_rob_head_tag cannot establish that guarantee here.
  always_comb begin
    if (i_rst_n && cached_launch_hold_q) begin
      p_launch_hold_blocks_mem_handoff : assert (!mem_read_en);
    end
    if (i_rst_n && mem_read_en && launching_is_cached) begin
      p_cached_handoff_takes_free_slot : assert (!cs_valid[cs_alloc_idx]);
    end
  end

  // A misalignment can complete before drain because it performs no device
  // access, but it retains the ordinary non-speculative MMIO head rule.
  always_comb begin
    if (i_rst_n && misalign_bypass_fire && sq_check_is_mmio_q) begin
      p_mmio_misalign_only_at_head : assert (sq_check_rob_tag_q == i_rob_head_tag);
    end
  end

  // SQ probing cannot accidentally complete an MMIO load through either
  // data-side bypass; only its router handoff may complete it.
  always_comb begin
    if (i_rst_n && sq_check_is_mmio_q) begin
      p_mmio_has_no_cache_or_forward_bypass : assert (!cache_hit_fast_path && !sq_do_forward);
    end
  end

  // SQ check valid implies a staged request is present on check ports.
  always_comb begin
    if (i_rst_n && o_sq_check_valid) begin
      p_sq_check_valid_has_addr : assert (sq_check_entry_valid);
    end
  end

  // Captured completion tag matches the selected valid entry's rob_tag
  always_comb begin
    if (i_rst_n && issue_cdb_fire) begin
      p_fu_complete_tag_matches : assert (issue_cdb_result.tag == lq_rob_tag[issue_cdb_idx]);
    end
  end

  // Captured completion requires the selected entry to have data_valid
  always_comb begin
    if (i_rst_n && issue_cdb_fire) begin
      p_fu_complete_needs_data : assert (lq_data_valid[issue_cdb_idx]);
    end
  end

  // Result acceptance is a downstream handshake: the wrapper/adapter may only
  // consume a staged result that the LQ is presenting.
  always_comb begin
    if (i_rst_n && !o_fu_complete.valid) begin
      a_result_accept_needs_valid : assume (!i_result_accepted);
    end
  end

  // No allocation request reaches a full queue: dispatch reads only the
  // registered flags, so this fails if those flags ever show room the queue
  // does not have.
  always_comb begin
    if (i_rst_n && full) begin
      p_no_alloc_when_full : assert (!i_alloc.valid);
    end
    if (i_rst_n && (i_alloc.valid ? full_for_2 : full)) begin
      p_no_alloc_2_when_full : assert (!i_alloc_2.valid);
    end
  end

  // Cache-hit fast path must always have SQ disambiguation confirmed
  always_comb begin
    if (i_rst_n && cache_hit_fast_path) begin
      p_cache_hit_needs_sq : assert (sq_can_issue && (sq_no_older_store || !i_sq_forward.match));
    end
  end

  // Full-flush-cycle responses are drains only. They must not perform any
  // architectural or persistent-cache side effect.
  always_comb begin
    if (i_rst_n && i_flush_all) begin
      p_no_accept_during_full_flush : assert (!accept_mem_response);
      p_no_l0_fill_during_full_flush : assert (!cache_fill_valid);
    end
  end

  // A response may fill persistent L0 during the partial flush that kills its
  // load, but must not complete the killed entry.
  always_comb begin
    if (i_rst_n && issued_entry_flushed && cache_fill_response_valid &&
        (CACHE_UNCACHED_DATA || issued_is_cached ||
         (CACHE_NORMAL_MEMORY && riscv_pkg::pma_writethrough_ok(
            issued_addr
        ) && !fast_line_invalidated && !fast_line_invalidate_now)) && !mem_response_error &&
            !issued_is_mmio && !issued_is_lr && !issued_is_amo &&
            !(issued_is_cached &&
              (issued_cached_line_invalidated || issued_cached_line_invalidate_now))) begin
      p_partial_flush_response_fills_l0 : assert (cache_fill_valid);
      p_partial_flush_fill_not_accepted : assert (!accept_mem_response);
      p_partial_flush_fill_is_drained : assert (drop_mem_response_now);
      p_partial_flush_fill_skips_lq_data_write : assert (!lq_data_we[0]);
    end
  end

  // The partial-flush kill above is the only condition removed from the
  // response-accept predicate. Every other L0 fill must still be an
  // architecturally accepted LQ response.
  always_comb begin
    if (i_rst_n && cache_fill_valid) begin
      p_fill_diverges_from_accept_only_for_kill :
      assert (issued_entry_flushed || accept_mem_response);
    end
  end

  // A drop-marked response must not change LQ or persistent-cache state.
  // The fast drop flag applies only to fast responses; cached slots have
  // their own flags.
  always_comb begin
    if (i_rst_n && drop_mem_response_pending && !resp_from_slot) begin
      p_pending_drain_not_accepted : assert (!accept_mem_response);
      p_pending_drain_does_not_fill_l0 : assert (!cache_fill_valid);
    end
    if (i_rst_n && resp_from_slot && cs_drop[resp_slot]) begin
      p_slot_drain_not_accepted : assert (!accept_mem_response);
      p_slot_drain_does_not_fill_l0 : assert (!cache_fill_valid);
    end
    // PROBE_LAUNCH: the response of a read launched during the probe and
    // dropped by its verdict, or arriving in the verdict cycle, reaches
    // neither the LQ data, the CDB stage (and so no wakeup) nor the L0.
    if (i_rst_n && resp_from_slot && (cs_drop[resp_slot] || cs_spec[resp_slot])) begin
      p_dropped_response_not_accepted : assert (!accept_mem_response);
      p_dropped_response_no_data : assert (!lq_data_we[0]);
      p_dropped_response_no_cdb : assert (!coherent_response_bypass && !resp_bypass_fire);
      p_dropped_response_no_l0 : assert (!cache_fill_pre && !cache_fill_write);
    end
  end

  // PROBE_LAUNCH: each verdict's effect on the next cycle.
  logic [CachedSlotBits-1:0] f_probe_slot;
  always_comb begin
    f_probe_slot = '0;
    for (int sl = 0; sl < int'(CachedSlots); sl++)
      if (cs_spec[sl]) f_probe_slot = CachedSlotBits'(sl);
  end
  // A load whose read was dropped by a blocking verdict while it stays
  // staged, for the relaunch cover.
  logic f_probe_blocked_q;
  logic [ReorderBufferTagWidth-1:0] f_probe_blocked_tag_q;
  always @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) f_probe_blocked_q <= 1'b0;
    else if (probe_unissue && !probe_settle && !sq_do_forward && !cache_hit_fast_path) begin
      f_probe_blocked_q <= 1'b1;
      f_probe_blocked_tag_q <= sq_check_rob_tag_q;
    end
    if (f_past_valid && i_rst_n && $past(i_rst_n && !i_flush_all)) begin
      if ($past(probe_keep)) begin
        p_probe_keep_keeps_read : assert (cs_valid[$past(f_probe_slot)] &&
            !cs_drop[$past(f_probe_slot)] && !cs_spec[$past(f_probe_slot)] &&
            lq_issued[$past(sq_check_idx)]);
      end
      if ($past(probe_unissue)) begin
        p_probe_drop_drains_read : assert (!cs_valid[$past(f_probe_slot)] ||
            cs_drop[$past(f_probe_slot)]);
        p_probe_drop_unissues : assert (!lq_valid[$past(sq_check_idx)] ||
            !lq_issued[$past(sq_check_idx)]);
      end
      if ($past(probe_launch_fire && !probe_launch_kept)) begin
        p_probe_replaced_drains_read : assert (cs_drop[$past(cs_alloc_idx)] &&
            !lq_issued[$past(sq_check_idx)] && !probe_launched_q);
      end
    end
  end
  // The covers exist only with PROBE_LAUNCH, so the other cover tasks
  // carry no unreachable ones.
  if (PROBE_LAUNCH) begin : gen_f_probe_launch_covers
    always @(posedge i_clk) begin
      if (i_rst_n) begin
        // Early launch, then forward; early launch, then keep; a replaced
        // stage; a response in the verdict cycle; early launch, block, then
        // the relaunch; a store accepted on the launch edge, to the load's
        // dword and pushed into the L1D.
        cover_probe_launch_forward : cover (probe_launched_q && sq_do_forward);
        cover_probe_launch_keep : cover (probe_keep);
        cover_probe_launch_replaced : cover (probe_launch_fire && !probe_launch_kept);
        cover_probe_launch_verdict_response : cover (probe_resp_now);
        cover_probe_launch_relaunch :
        cover (f_probe_blocked_q && launch_mem_issue &&
               sq_check_rob_tag_q == f_probe_blocked_tag_q);
        cover_probe_launch_store_edge :
        cover (probe_launch_kept && i_cache_invalidate_valid &&
               cache_invalidate_addr[XLEN-1:3] == sq_check_addr_q[XLEN-1:3]);
        cover_probe_launch_store_push : cover (probe_launch_kept && i_coherent_store_push);
      end
    end
  end
  if (PROBE_LAUNCH) begin : gen_f_probe_zero_twin
    // Direct check of the cbo.zero pending-twin hold: a conservative global
    // hold on probe-cycle launches from a lower-sector cbo.zero push until
    // its upper-sector twin push, surviving flushes, plus any block
    // invalidation cycle. Note that f_zero_push and f_twin_push mirror the
    // hold's detection interface; the independent check of the L1D contract
    // is p_zero_pending_twin_no_read_req in coherence_l1d.sv.
    logic f_zero_twin_pending_q;
    logic f_zero_twin_flushed_q;
    logic f_zero_twin_released_q;
    logic [XLEN-1:6] f_zero_twin_block_q;
    wire f_zero_push = i_cache_invalidate_valid && i_cache_invalidate_block &&
        i_coherent_store_push && !i_coherent_store_push_addr[5] &&
        i_coherent_store_push_addr[XLEN-1:6] == cache_invalidate_addr[XLEN-1:6];
    wire f_twin_push = i_coherent_store_push && i_coherent_store_push_addr[5] &&
        i_coherent_store_push_addr[XLEN-1:6] == f_zero_twin_block_q;
    // Every probe-launch enabler except probe_zero_hold, so the blocker
    // covers require probe_zero_hold itself to be what stops the launch.
    wire f_launch_but_zero_hold = probe_launch_ok && sq_check_pending &&
        !sq_check_phase2 && !sq_check_no_older_store_q && !i_sq_empty &&
        !i_coherent_cut_hold && !coherent_sector_hold && !i_flush_en && !i_flush_all &&
        !drop_mem_response_pending && !older_amo_write_pending && !cached_launch_hold_q &&
        !coh_launch_hold_q && !i_mem_bus_busy && !(cache_lookup_hit && launch_hit_blocks);
    wire f_block_inval = i_cache_invalidate_valid && i_cache_invalidate_block;

    always @(posedge i_clk) begin
      if (!i_rst_n) begin
        f_zero_twin_pending_q  <= 1'b0;
        f_zero_twin_flushed_q  <= 1'b0;
        f_zero_twin_released_q <= 1'b0;
        f_zero_twin_block_q    <= '0;
      end else begin
        if (f_zero_push) begin
          f_zero_twin_pending_q  <= 1'b1;
          f_zero_twin_flushed_q  <= 1'b0;
          f_zero_twin_released_q <= 1'b0;
          f_zero_twin_block_q    <= cache_invalidate_addr[XLEN-1:6];
        end else if (f_twin_push && f_zero_twin_pending_q) begin
          f_zero_twin_pending_q  <= 1'b0;
          f_zero_twin_flushed_q  <= 1'b0;
          f_zero_twin_released_q <= 1'b1;
        end else if (f_zero_twin_pending_q && (i_flush_en || i_flush_all)) begin
          f_zero_twin_flushed_q  <= 1'b1;
        end
        if (f_block_inval)
          p_probe_block_inval_no_launch : assert (!probe_launch_fire);
        if (f_zero_twin_pending_q)
          p_probe_zero_twin_no_launch : assert (!probe_launch_fire);
        cover_probe_zero_twin_held :
        cover (f_zero_twin_pending_q && !f_block_inval &&
               f_launch_but_zero_hold && !probe_launch_fire);
        cover_probe_zero_twin_held_after_flush :
        cover (f_zero_twin_pending_q && f_zero_twin_flushed_q && !f_block_inval &&
               f_launch_but_zero_hold && !probe_launch_fire);
        cover_probe_block_inval_held :
        cover (f_block_inval && !f_zero_twin_pending_q &&
               f_launch_but_zero_hold && !probe_launch_fire);
        cover_probe_zero_twin_release_launch :
        cover (f_zero_twin_released_q && probe_launch_fire);
      end
    end
  end

  // -------------------------------------------------------------------------
  // Sequential assertions
  // -------------------------------------------------------------------------

  always @(posedge i_clk) begin
    if (f_past_valid && i_rst_n && $past(i_rst_n)) begin

      // Leave competing requests free. Even on a flush the registered clear
      // owns port 2, and the reservation snoop follows only a live AMO/vector.
      if (MEM_RESPONSE_ERRORS && CACHE_NORMAL_MEMORY) begin
        p_sc_fault_delay : assert (sc_inval_q == $past(i_sc_fault_valid));
        if ($past(i_sc_fault_valid)) begin
          p_sc_fault_port : assert (l0_inval2_valid && l0_inval2_addr == $past(i_sc_fault_addr) &&
              l0_inval2_index_lo == ($past(i_sc_fault_addr[5:3]) ^
                                     $past(i_sc_fault_addr[(3+L0IndexWidth)+:3])));
        end
        p_sc_reservation_source : assert (amo_reservation_inval == (reservation_valid &&
            (vec_inval ? i_vec_inval_addr[XLEN-1:5] == reservation_addr[XLEN-1:5] :
             amo_cache_inv && amo_write_addr_q[XLEN-1:5] == reservation_addr[XLEN-1:5])));
        if ($past(sc_inval_q) && sq_check_entry_valid &&
            sq_check_addr_q[XLEN-1:3] == $past(sc_inval_addr_q[XLEN-1:3]))
          p_sc_fault_misses : assert (!cache_lookup_hit);
      end

      // A cached launch reserves its slot and captures its snapshot together.
      // Only its response normally releases the slot.
      if ($past(mem_read_en && launching_is_cached)) begin
        p_cached_handoff_sets_slot : assert (cs_valid[$past(cs_alloc_idx)]);
      end
      if ($past(
              (accept_mem_response || drop_mem_response_now) && resp_from_slot
          ) && !$past(
              mem_read_en && launching_is_cached && (cs_alloc_idx == resp_slot)
          )) begin
        p_cached_response_frees_slot : assert (!cs_valid[$past(resp_slot)]);
      end

      // Response capture retains the LQ index and operands. Ordinary arithmetic
      // uses one COMPUTE cycle; MIN/MAX activates writing in the next cycle.
      if ($past(amo_response_capture)) begin
        p_amo_old_capture : assert (amo_old_value == $past(amo_response_old_value));
        p_amo_entry_capture : assert (amo_entry_idx == $past(issued_idx));
        p_amo_addr_capture : assert (amo_write_addr_q == $past(issued_addr));
        p_amo_operation_capture : assert (amo_kind_q == $past(issued_amo_kind));
        p_amo_rs2_capture : assert (amo_minmax_rs2_q == $past(issued_amo_rs2));
        p_amo_width_capture : assert (amo_is_d_q == $past(issued_amo_is_d));
        p_amo_kind_capture : assert (amo_is_minmax_q == $past(amo_response_is_minmax));
        p_amo_relation_d_capture :
        assert (amo_minmax_relation_d_q == $past(amo_response_minmax_relation_d));
        p_amo_relation_w_capture :
        assert (amo_minmax_relation_w_q == $past(amo_response_minmax_relation_w));
        p_amo_unsigned_mode_capture :
        assert (amo_minmax_is_unsigned_q == $past(amo_response_minmax_is_unsigned));
        p_amo_max_mode_capture : assert (amo_minmax_is_max_q == $past(amo_response_minmax_is_max));
        if ($past(amo_state == AMO_IDLE) && !i_flush_all) begin
          if ($past(amo_response_is_minmax)) begin
            p_amo_minmax_enters_write_active :
            assert ((amo_state == AMO_WRITE_ACTIVE) && o_amo_mem_write_en);
          end else begin
            p_amo_normal_enters_compute :
            assert ((amo_state == AMO_COMPUTE) && !o_amo_mem_write_en);
          end
        end
      end

      if ($past(amo_compute_commit) && !i_flush_all) begin
        p_amo_compute_enters_write_active : assert (amo_state == AMO_WRITE_ACTIVE);
        p_amo_compute_result_capture : assert (amo_write_data_q == $past(amo_compute_result));
      end
      if ($past(amo_state == AMO_COMPUTE && amo_compute_owner_killed && !i_flush_all)) begin
        p_amo_compute_kill_cancels : assert (amo_state == AMO_IDLE);
      end

      // write_done is the sole normal release from AMO_WRITE_ACTIVE. With it
      // withheld, both the request and every source register remain bit-stable.
      if ($past(
              amo_state == AMO_WRITE_ACTIVE && !i_amo_mem_write_done && !i_flush_all
          ) && !i_amo_mem_write_done && !i_flush_all) begin
        p_amo_stall_remains_active : assert (amo_state == AMO_WRITE_ACTIVE);
        p_amo_stall_old_stable : assert (amo_old_value == $past(amo_old_value));
        p_amo_stall_addr_stable : assert (amo_write_addr_q == $past(amo_write_addr_q));
        p_amo_stall_normal_result_stable : assert (amo_write_data_q == $past(amo_write_data_q));
        p_amo_stall_rs2_stable : assert (amo_minmax_rs2_q == $past(amo_minmax_rs2_q));
        p_amo_stall_operation_stable : assert (amo_kind_q == $past(amo_kind_q));
        p_amo_stall_width_stable : assert (amo_is_d_q == $past(amo_is_d_q));
        p_amo_stall_kind_stable : assert (amo_is_minmax_q == $past(amo_is_minmax_q));
        p_amo_stall_relation_d_stable :
        assert (amo_minmax_relation_d_q == $past(amo_minmax_relation_d_q));
        p_amo_stall_relation_w_stable :
        assert (amo_minmax_relation_w_q == $past(amo_minmax_relation_w_q));
        p_amo_stall_unsigned_mode_stable :
        assert (amo_minmax_is_unsigned_q == $past(amo_minmax_is_unsigned_q));
        p_amo_stall_max_mode_stable : assert (amo_minmax_is_max_q == $past(amo_minmax_is_max_q));
        p_amo_stall_selection_stable :
        assert (amo_minmax_select_old_active == $past(amo_minmax_select_old_active));
        p_amo_stall_write_en_stable : assert (o_amo_mem_write_en == $past(o_amo_mem_write_en));
        p_amo_stall_write_addr_stable :
        assert (o_amo_mem_write_addr == $past(o_amo_mem_write_addr));
        p_amo_stall_write_data_stable :
        assert (o_amo_mem_write_data == $past(o_amo_mem_write_data));
        p_amo_stall_write_width_stable :
        assert (o_amo_mem_write_is_dword == $past(o_amo_mem_write_is_dword));
        p_amo_stall_write_tier_stable :
        assert (o_amo_mem_write_is_cached == $past(o_amo_mem_write_is_cached));
      end

      // The registered tier flag never disagrees with the presented address
      // while the write is active: it captures from issued_addr on the same
      // edge, under the same enable, and is gated by the same state as
      // o_amo_mem_write_addr (idle forces it low). The staged PMA check keeps
      // every AMO write inside BRAM and the cached tier.
      if (o_amo_mem_write_en) begin
        p_amo_write_tier_flags_match_addr :
        assert (o_amo_mem_write_is_cached == is_cached_addr(o_amo_mem_write_addr));
        p_amo_write_atomic_map : assert (riscv_pkg::pma_atomic_ok(o_amo_mem_write_addr));
      end
      if (!o_amo_mem_write_en) begin
        p_amo_write_tier_flags_idle_low : assert (!o_amo_mem_write_is_cached);
      end

      // Allocation writes a valid entry at the target the free search chose.
      // A flush on either cycle is excluded: a full flush resets the pointers
      // and a partial flush invalidates entries.
      if ($past(
              i_alloc.valid
          ) && !$past(
              full
          ) && !$past(
              i_flush_all
          ) && !$past(
              i_flush_en
          ) && !i_flush_all && !i_flush_en) begin
        p_alloc_advances_tail : assert (lq_valid[$past(alloc_target[IdxWidth-1:0])]);
      end

      // flush_all empties LQ
      if ($past(i_flush_all)) begin
        p_flush_all_empties : assert (o_empty && o_count == '0);
        // The fast tier's pending drop is cleared only by the fast tier's own
        // response on the flush edge; a cached slot's response that cycle is
        // unrelated.
        p_flush_all_response_debt_equivalent :
        assert (drop_mem_response_pending == (($past(
            drop_mem_response_pending
        ) || ($past(
            mem_outstanding
        ) && !$past(
            i_mem_request_pending
        ))) && !$past(
            fast_resp_now
        )));
      end
      if ($past(
              i_flush_all && mem_outstanding && i_mem_request_pending &&
                !drop_mem_response_pending && !i_mem_read_valid
          )) begin
        p_flush_canceled_router_pending_has_no_response_debt : assert (!drop_mem_response_pending);
      end
      if ($past(
              i_flush_all && mem_outstanding && !i_mem_request_pending && !i_mem_read_valid
          )) begin
        p_flush_accepted_read_keeps_response_debt : assert (drop_mem_response_pending);
      end
      // A cached slot whose request the router still held (and canceled) is
      // freed by the full flush; every other live slot stays, drop-marked.
      if ($past(i_flush_all && i_mem_request_pending && last_launch_cached_q)) begin
        p_flush_canceled_cached_slot_freed : assert (!cs_valid[$past(last_launch_slot_q)]);
      end
      if ($past(i_flush_all)) begin
        p_flush_all_drops_every_live_slot : assert (cs_drop == cs_valid);
      end
    end

    // Reset properties
    if (f_past_valid && i_rst_n && !$past(i_rst_n)) begin
      p_reset_empty : assert (o_empty);
      p_reset_count_zero : assert (o_count == '0);
      p_reset_clears_data_valid : assert (lq_data_valid == '0);
    end
  end

  // -------------------------------------------------------------------------
  // Cover properties
  // -------------------------------------------------------------------------
  logic f_cov_live_head_ok;
  logic f_cov_mem_younger_lower_slot;
  logic f_cov_cdb_younger_lower_slot;
  always_comb begin
    logic [ReorderBufferTagWidth-1:0] cov_head_adv;
    logic [DEPTH-1:0] cov_in_flight;
    cov_head_adv = i_rob_head_tag - dep_head_q;
    cov_in_flight = sq_check_in_flight_mask | coherent_parked_q;
    f_cov_live_head_ok = 1'b1;
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (lq_valid[i] && dep_identity_valid_q[i] &&
          (cov_head_adv > ReorderBufferTagWidth'(lq_rob_tag[i] - dep_head_q)))
        f_cov_live_head_ok = 1'b0;
    end
    f_cov_mem_younger_lower_slot = 1'b0;
    if (issue_mem_found) begin
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (lq_valid[j] &&
            (lq_addr_valid[j] || (i_addr_update.valid && addr_update_pre_match_q[j])) &&
            !lq_issued[j] && !lq_data_valid[j] && !cov_in_flight[j] && !issue_block_q[j] &&
            (!lq_is_mmio[j] ||
             (i_addr_update.valid && addr_update_pre_match_q[j]) || rob_head_match_q[j]) &&
            (!(lq_is_lr[j] || lq_is_amo[j]) || (rob_head_match_q[j] && i_sq_committed_empty)) &&
            (IdxWidth'(j) < issue_mem_idx) && (lq_rob_tag[j] != lq_rob_tag[issue_mem_idx]) &&
            is_younger(lq_rob_tag[j], lq_rob_tag[issue_mem_idx], dep_head_q))
          f_cov_mem_younger_lower_slot = 1'b1;
      end
    end
    f_cov_cdb_younger_lower_slot = 1'b0;
    if (issue_cdb_found) begin
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (lq_valid[j] && lq_data_valid[j] &&
            (IdxWidth'(j) < issue_cdb_idx) && (lq_rob_tag[j] != lq_rob_tag[issue_cdb_idx]) &&
            is_younger(lq_rob_tag[j], lq_rob_tag[issue_cdb_idx], dep_head_q))
          f_cov_cdb_younger_lower_slot = 1'b1;
      end
    end
  end

  logic f_normal_amo_done_q;
  logic [ReorderBufferTagWidth-1:0] f_normal_amo_tag_q;
  logic f_normal_amo_cdb_seen_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      f_normal_amo_done_q <= 1'b0;
      f_normal_amo_tag_q <= '0;
      f_normal_amo_cdb_seen_q <= 1'b0;
    end else if ((amo_state == AMO_WRITE_ACTIVE) && !amo_is_minmax_q && i_amo_mem_write_done) begin
      f_normal_amo_done_q <= 1'b1;
      f_normal_amo_tag_q <= lq_rob_tag[amo_entry_idx];
      f_normal_amo_cdb_seen_q <= 1'b0;
    end else if (f_normal_amo_done_q && o_fu_complete.valid &&
                 (o_fu_complete.tag == f_normal_amo_tag_q)) begin
      f_normal_amo_done_q <= 1'b0;
      f_normal_amo_cdb_seen_q <= 1'b1;
    end
  end

  always @(posedge i_clk) begin
    if (i_rst_n) begin
      cover_alloc : cover (i_alloc.valid && !full);
      cover_addr_update : cover (i_addr_update.valid);
      cover_mem_issue : cover (mem_read_en);
      cover_cdb_broadcast : cover (o_fu_complete.valid);
      if (ENABLE_SQ_FORWARD_FAST_PATH) begin
        cover_sq_forward : cover (sq_do_forward);
      end
      cover_full : cover (full);
      cover_flush_nonempty : cover (i_flush_en && |lq_valid);
      cover_flush_cancels_router_pending :
      cover (i_flush_all && mem_outstanding && i_mem_request_pending);
      cover (i_flush_all && i_mem_request_pending && last_launch_cached_q &&
             cs_valid[last_launch_slot_q]);
      cover_flush_keeps_accepted_response_debt :
      cover (i_flush_all && mem_outstanding && !i_mem_request_pending && !i_mem_read_valid);

      // Cover a partial flush that kills an outstanding load. Stop before the
      // response arrives to limit solver complexity.
      cover_stale_drain : cover (issued_entry_flushed);

      cover_partial_flush_reclaims : cover ($past(i_flush_en) && i_alloc.valid && !full);

      // L0 cache hit fast path delivers data without memory issue
      cover_cache_hit : cover (cache_hit_fast_path);

      // L0 cache fill on memory response
      cover_cache_fill : cover (cache_fill_valid);

      // Exercise split response relations, exact equality, and a held write.
      cover_amo_minmax_response : cover (amo_response_capture && amo_response_is_minmax);
      cover_amo_minmax_equal_w :
      cover (amo_response_capture && amo_response_is_minmax && !issued_amo_is_d &&
             amo_response_minmax_relation_w[1]);
      cover_amo_minmax_equal_d :
      cover (amo_response_capture && amo_response_is_minmax && issued_amo_is_d &&
             amo_response_minmax_relation_d[1]);
      cover_amo_minmax_stall :
      cover ((amo_state == AMO_WRITE_ACTIVE) && amo_is_minmax_q && !i_amo_mem_write_done);

      // Cover non-head oldest-eligible memory selection and oldest CDB
      // selection beating a younger lower-index slot, plus a non-head older
      // load evicting a younger staged load.
      cover_oldest_higher_slot_selected :
      cover (f_past_valid && f_rst_n_q && f_cov_live_head_ok &&
             issue_mem_found && !rob_head_match_q[issue_mem_idx] &&
             f_cov_mem_younger_lower_slot);
      cover_cdb_oldest_higher_slot_selected :
      cover (f_past_valid && f_rst_n_q && f_cov_live_head_ok &&
             issue_cdb_found && f_cov_cdb_younger_lower_slot);
      cover_nonhead_load_evicts_staged_load :
      cover (f_past_valid && f_rst_n_q && sq_check_replace &&
             !(head_mem_stored_found || (i_addr_update.valid && head_mem_update_found)));
      // Cached-slot exhaustion hold, independent of external i_cached_resp_held, and
      // full normal-AMO write-to-CDB completion inside the BMC bound.
      cover_cached_slots_full_hold :
      cover (&cs_valid && cached_launch_hold_q && !i_cached_resp_held && !mem_read_en);
      cover_normal_amo_write_done :
      cover ((amo_state == AMO_WRITE_ACTIVE) && !amo_is_minmax_q && i_amo_mem_write_done);
      cover_normal_amo_cdb_complete :
      cover (f_normal_amo_done_q && o_fu_complete.valid &&
             (o_fu_complete.tag == f_normal_amo_tag_q));
      cover_normal_amo_younger_unblock :
      cover ((f_normal_amo_done_q || f_normal_amo_cdb_seen_q) && mem_read_en &&
             (sq_check_rob_tag_q != f_normal_amo_tag_q));
      if (MEM_RESPONSE_ERRORS && CACHE_NORMAL_MEMORY && !CACHE_UNCACHED_DATA) begin
        cover_sc_fault_with_fill_and_dma :
        cover (sc_inval_q && cache_fill_write && i_coh_inval_valid &&
               sc_inval_addr_q[XLEN-1:3] == cache_fill_addr[XLEN-1:3]);
        cover_core_config_bus_err_and_normal_l0 :
        cover ((accept_mem_response && mem_response_error) ||
               (cache_fill_valid && !issued_is_cached));
        cover_core_config_bus_err : cover (accept_mem_response && mem_response_error);
        cover_core_config_normal_l0_fill : cover (cache_fill_valid && !issued_is_cached);
      end
      if (VECTOR) begin
        cover_core_config_vec_inval :
        cover (i_vec_inval_valid && !amo_cache_inv && reservation_valid && amo_reservation_inval);
      end
      if (REGISTERED_SECTOR_MATCH) begin
        cover_core_config_reg_sector_hold : cover (sq_check_entry_valid && coherent_sector_hold);
      end
    end
  end

`endif  // LQ_AMO_COMPUTE_LOCAL_PROOF
`endif  // F_LQ_PREMATCH_ONLY
`ifdef F_LQ_PORT1_AMO_PROOF
  // Unbounded proof of port-1 AMO/L0-hit/SQ-forward exclusivity under the
  // ROB's in-order allocation, in-order retirement, and early-recovery flush
  // contract.
  localparam int unsigned FRobDepth = 1 << ReorderBufferTagWidth;
  localparam int unsigned FRobCountW = ReorderBufferTagWidth + 1;

  initial assume (!i_rst_n);

  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  always @(posedge i_clk) begin
    if (f_past_valid) assume (i_rst_n);
  end

  // Ghost ROB window [f_rob_head_q, f_rob_head_q + f_rob_count_q).
  (* anyconst *) logic [ReorderBufferTagWidth-1:0] f_rob_start;
  logic [ReorderBufferTagWidth-1:0] f_rob_head_q;
  logic [FRobCountW-1:0] f_rob_count_q;
  logic f_dep_head_valid_q;
  logic [1:0] f_dep_head_retire_q;

  (* anyseq *) logic [1:0] f_rob_retire_n;
  (* anyseq *) logic [1:0] f_rob_alloc_n;

  wire [ReorderBufferTagWidth-1:0] f_rob_tail =
      f_rob_head_q + f_rob_count_q[ReorderBufferTagWidth-1:0];
  wire [ReorderBufferTagWidth-1:0] f_flush_age = i_flush_tag - f_rob_head_q;

  logic [ReorderBufferTagWidth-1:0] f_pre_issue_rob_tag_q;
  logic f_pre_issue_needs_lq_q;
  always @(posedge i_clk) begin
    f_pre_issue_rob_tag_q  <= i_pre_issue_rob_tag;
    f_pre_issue_needs_lq_q <= i_pre_issue_needs_lq;
  end

  // Cover trackers: a port-1 AMO write while a younger load waits on the
  // older-AMO fence, followed without a full flush by a port-1 SQ forward,
  // plus a port-1 L0 cache hit under the same ROB contract.
  logic f_amo_wr_with_younger_seen_q;
  wire f_younger_load_blocked = |(lq_valid & ~lq_is_amo & lq_addr_valid & older_amo_block_q);
  wire f_amo_wr_port1_fire = amo_data_wr_fire && !i_flush_all && lq_data_we[1];

  always @(posedge i_clk) begin
    if (!i_rst_n) begin
      f_rob_head_q                 <= f_rob_start;
      f_rob_count_q                <= '0;
      f_dep_head_valid_q           <= 1'b0;
      f_dep_head_retire_q          <= 2'd0;
      f_amo_wr_with_younger_seen_q <= 1'b0;
    end else if (i_flush_all) begin
      f_rob_head_q                 <= '0;
      f_rob_count_q                <= '0;
      f_dep_head_valid_q           <= 1'b0;
      f_dep_head_retire_q          <= 2'd0;
      f_amo_wr_with_younger_seen_q <= 1'b0;
    end else if (i_flush_en) begin
      f_rob_head_q        <= f_rob_head_q;
      f_rob_count_q       <= {1'b0, f_flush_age} + FRobCountW'(1);
      f_dep_head_valid_q  <= 1'b1;
      f_dep_head_retire_q <= 2'd0;
      if (f_amo_wr_port1_fire && f_younger_load_blocked) f_amo_wr_with_younger_seen_q <= 1'b1;
    end else begin
      f_rob_head_q        <= f_rob_head_q + ReorderBufferTagWidth'(f_rob_retire_n);
      f_rob_count_q       <= f_rob_count_q - FRobCountW'(f_rob_retire_n) +
                             FRobCountW'(f_rob_alloc_n);
      f_dep_head_valid_q  <= 1'b1;
      f_dep_head_retire_q <= f_rob_retire_n;
      if (f_amo_wr_port1_fire && f_younger_load_blocked) f_amo_wr_with_younger_seen_q <= 1'b1;
    end
  end

  // Environment assumptions (ROB ordering + standard LQ input contracts).
  always_comb begin
    if (i_rst_n) begin
      assume (i_rob_head_tag == f_rob_head_q);
      // Partial flush on load_queue is early misprediction recovery (wrapper).
      if (i_flush_en && !i_flush_all) begin
        assume (i_early_recovery_flush);
        assume ({1'b0, f_flush_age} < f_rob_count_q);
      end
      if (!i_flush_all && !i_flush_en) begin
        assume (f_rob_retire_n <= 2'd2);
        assume (f_rob_alloc_n <= 2'd2);
        assume (FRobCountW'(f_rob_retire_n) <= f_rob_count_q);
        assume ((f_rob_count_q + FRobCountW'(f_rob_alloc_n)) <= FRobCountW'(FRobDepth));
        for (int unsigned i = 0; i < DEPTH; i++) begin
          if (lq_valid[i]) begin
            assume ({1'b0, ReorderBufferTagWidth'(lq_rob_tag[i] - f_rob_head_q)} >=
                    FRobCountW'(f_rob_retire_n));
          end
        end
        if (slot1_alloc_en) begin
          assume (f_rob_alloc_n >= 2'd1);
          assume (i_alloc.rob_tag == f_rob_tail);
        end
        if (slot2_alloc_en) begin
          assume (f_rob_alloc_n == 2'd2);
          assume (i_alloc_2.rob_tag == (f_rob_tail + ReorderBufferTagWidth'(1)));
        end
      end
      if (i_addr_update.valid) begin
        assume (f_pre_issue_needs_lq_q);
        assume (i_addr_update.rob_tag == f_pre_issue_rob_tag_q);
      end
      assume (!i_sq_forward.can_forward || i_sq_forward.match);
      if (i_mem_read_valid) begin
        if (i_mem_read_is_cached) assume (cs_valid[i_mem_read_id]);
        else assume (mem_outstanding || drop_mem_response_pending);
      end
      if (!o_fu_complete.valid) assume (!i_result_accepted);
    end
  end

  // Aggregated inductive invariants (single-cell checks independent of DEPTH).
  logic f_port1_rob_invariants;
  logic f_port1_dep_invariants;
  logic f_port1_stage_invariants;
  logic f_port1_amo_tracker_invariants;
  always_comb begin
    f_port1_rob_invariants =
        (f_rob_count_q <= FRobCountW'(FRobDepth)) &&
        ((f_rob_count_q + FRobCountW'(f_dep_head_retire_q)) <= FRobCountW'(FRobDepth)) &&
        (!f_dep_head_valid_q ? (lq_valid == '0) :
         ((dep_head_q + ReorderBufferTagWidth'(f_dep_head_retire_q)) == f_rob_head_q)) &&
        $onehot0(rob_head_match_q);
    for (int unsigned i = 0; i < DEPTH; i++) begin
      if (lq_valid[i]) begin
        f_port1_rob_invariants &=
            ({1'b0, ReorderBufferTagWidth'(lq_rob_tag[i] - f_rob_head_q)} < f_rob_count_q);
      end
      for (int unsigned j = i + 1; j < DEPTH; j++) begin
        if (lq_valid[i] && lq_valid[j]) begin
          f_port1_rob_invariants &= (lq_rob_tag[i] != lq_rob_tag[j]);
        end
      end
    end

    f_port1_dep_invariants =
        ((dep_replaced_oh & sq_check_in_flight_mask) == '0) &&
        ((dep_replaced_oh & lq_issued) == '0) &&
        ((dep_replaced_oh & lq_data_valid) == '0) &&
        ((dep_replaced_oh & lq_addr_valid) == '0) &&
        ((dep_replaced_oh & addr_update_pre_match_q) == '0) &&
        (f_dep_head_valid_q || (addr_update_pre_match_q == '0));
    for (int unsigned i = 0; i < DEPTH; i++) begin
      f_port1_dep_invariants &= (older_amo_block_q[i] == (|older_amo_dep_q[i])) &&
          (!older_amo_block_q[i] || issue_block_q[i]);
      if (lq_valid[i] && !lq_addr_valid[i] && dep_identity_valid_q[i] && f_dep_head_valid_q) begin
        f_port1_dep_invariants &= (addr_update_pre_match_q[i] ==
            (f_pre_issue_needs_lq_q && (lq_rob_tag[i] == f_pre_issue_rob_tag_q)));
      end
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (lq_valid[i] && lq_valid[j] && dep_identity_valid_q[i] && dep_identity_valid_q[j] &&
            lq_is_amo[j] && !lq_data_valid[j] &&
            is_older_than(lq_rob_tag[j], lq_rob_tag[i], f_rob_head_q)) begin
          f_port1_dep_invariants &= older_amo_dep_q[i][j];
        end
      end
    end

    f_port1_stage_invariants =
        (sq_check_pending_copy == {3{sq_check_pending}}) &&
        (sq_check_in_flight_mask == (sq_check_pending ? (DEPTH'(1) << sq_check_idx) : '0)) &&
        (sq_check_pending || !probe_launched_q);
    if (sq_check_pending) begin
      f_port1_stage_invariants &=
          lq_valid[sq_check_idx] && !lq_data_valid[sq_check_idx] &&
          dep_identity_valid_q[sq_check_idx] &&
          (lq_is_amo[sq_check_idx] == sq_check_is_amo_q) &&
          (lq_rob_tag[sq_check_idx] == sq_check_rob_tag_q) &&
          (sq_check_is_cached_region == is_cached_addr(sq_check_addr_q)) &&
          (lq_issued[sq_check_idx] == probe_launched_q) &&
          (!probe_launched_q || !sq_check_is_amo_q);
    end

    f_port1_amo_tracker_invariants =
        ((amo_state == AMO_IDLE) || (amo_state == AMO_WRITE_ACTIVE) ||
         (amo_state == AMO_COMPUTE)) &&
        (!(&cs_valid) || cached_launch_hold_q) &&
        (probe_launched_q ? $onehot(cs_spec) : (cs_spec == '0));
    if (amo_state != AMO_IDLE) begin
      f_port1_amo_tracker_invariants &=
          lq_valid[amo_entry_idx] && lq_is_amo[amo_entry_idx] &&
          !lq_data_valid[amo_entry_idx] && lq_issued[amo_entry_idx] &&
          dep_identity_valid_q[amo_entry_idx] &&
          (lq_rob_tag[amo_entry_idx] == f_rob_head_q);
    end
    if (mem_outstanding) begin
      f_port1_amo_tracker_invariants &=
          lq_valid[fast_idx] && lq_issued[fast_idx] && !lq_data_valid[fast_idx] &&
          dep_identity_valid_q[fast_idx] &&
          (lq_is_amo[fast_idx] == fast_is_amo) &&
          (lq_rob_tag[fast_idx] == fast_rob_tag) &&
          (!fast_is_amo || ((fast_rob_tag == f_rob_head_q) && (amo_state == AMO_IDLE))) &&
          ((amo_state == AMO_IDLE) || (fast_idx != amo_entry_idx)) &&
          !(sq_check_pending && (sq_check_idx == fast_idx));
    end
    for (int sl = 0; sl < int'(CachedSlots); sl++) begin
      if (cs_spec[sl]) begin
        f_port1_amo_tracker_invariants &=
            cs_valid[sl] && !cs_drop[sl] && !cs_is_amo[sl] &&
            probe_launched_q && sq_check_pending && (cs_idx[sl] == sq_check_idx);
      end
      if (cs_valid[sl] && !cs_drop[sl]) begin
        f_port1_amo_tracker_invariants &=
            lq_valid[cs_idx[sl]] && lq_issued[cs_idx[sl]] && !lq_data_valid[cs_idx[sl]] &&
            dep_identity_valid_q[cs_idx[sl]] &&
            (lq_is_amo[cs_idx[sl]] == cs_is_amo[sl]) &&
            (lq_rob_tag[cs_idx[sl]] == cs_rob_tag[sl]) &&
            (!cs_is_amo[sl] ||
             (!cs_spec[sl] && (cs_rob_tag[sl] == f_rob_head_q) && (amo_state == AMO_IDLE))) &&
            ((amo_state == AMO_IDLE) || (cs_idx[sl] != amo_entry_idx)) &&
            (cs_spec[sl] || !(sq_check_pending && (sq_check_idx == cs_idx[sl]))) &&
            (!mem_outstanding || (cs_idx[sl] != fast_idx));
      end
      for (int sl2 = sl + 1; sl2 < int'(CachedSlots); sl2++) begin
        if (cs_valid[sl] && !cs_drop[sl] && cs_valid[sl2] && !cs_drop[sl2]) begin
          f_port1_amo_tracker_invariants &= (cs_idx[sl] != cs_idx[sl2]);
        end
      end
    end
  end

  always_comb begin
    if (i_rst_n) begin
      p_amo_port1_exclusive :
      assert (!((amo_state == AMO_WRITE_ACTIVE) && (cache_hit_fast_path || sq_do_forward)));
      p_amo_port1_rob_invariants : assert (f_port1_rob_invariants);
      p_amo_port1_dep_invariants : assert (f_port1_dep_invariants);
      p_amo_port1_stage_invariants : assert (f_port1_stage_invariants);
      p_amo_port1_tracker_invariants : assert (f_port1_amo_tracker_invariants);
    end
  end

  always_comb begin
    if (i_rst_n) begin
      cover_amo_port1_wr_with_younger_load :
      cover (f_amo_wr_port1_fire && f_younger_load_blocked);
      cover_amo_port1_then_sq_forward :
      cover (f_amo_wr_with_younger_seen_q && sq_do_forward && !i_flush_all && lq_data_we[1]);
      cover_amo_port1_l0_hit :
      cover (cache_hit_fast_path && !i_flush_all && lq_data_we[1]);
    end
  end
`endif  // F_LQ_PORT1_AMO_PROOF
`ifdef WRAPPER_MEMORY_BOUNDARY
  `include "load_queue_boundary.svh"
`endif
`ifdef F_LQ_CACHED_SLOTS_PROOF
  // Unbounded proof that cached-slot exhaustion arms cached_launch_hold_q,
  // blocking memory handoff and ensuring every cached handoff claims a free
  // slot at arbitrary depth.
  initial assume (!i_rst_n);

  always_comb begin
    if (i_rst_n) begin
      p_cached_slots_full_sets_hold : assert (!(&cs_valid) || cached_launch_hold_q);
      if (cached_launch_hold_q) begin
        p_cached_slots_hold_blocks_handoff : assert (!mem_read_en);
      end
      if (mem_read_en && launching_is_cached) begin
        p_cached_slots_handoff_free : assert (!cs_valid[cs_alloc_idx]);
      end
    end
  end
`endif  // F_LQ_CACHED_SLOTS_PROOF
`endif  // FORMAL

`ifndef SYNTHESIS
`ifdef FROST_COVERAGE
  // ===========================================================================
  // Cover points for simulation coverage (tests/README.md)
  // ===========================================================================
  // A DMA write to the reserved line cancels the LR reservation.
  cover_dma_write_clears_reservation :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n) coh_reservation_inval);
  // A DMA write to the line of an LR in flight: the LR sets no reservation.
  cover_dma_write_hits_lr_in_flight :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      |(cs_coh_inval_now & cs_is_lr));
  // A DMA write to the line of a cached load in flight: its data must not fill the L0.
  cover_dma_write_hits_load_in_flight :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      |(cs_coh_inval_now & ~cs_is_lr & ~cs_is_amo));
  // The ROB-head load takes the staging register from a younger staged load.
  cover_head_load_evicts_staged_load :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      sq_check_replace &&
      (head_mem_stored_found || (i_addr_update.valid && head_mem_update_found)));
  // An older non-head load takes the staging register from a younger staged load.
  cover_nonhead_load_evicts_staged_load :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      sq_check_replace &&
      !(head_mem_stored_found || (i_addr_update.valid && head_mem_update_found)));
  // An older non-head eligible load at a higher physical index beats a younger
  // lower-index load in memory issue, and Phase A picks an older data-ready
  // load at a higher physical index over a younger lower-index one.
  logic cov_younger_lower_slot_elig;
  logic cov_cdb_younger_lower_slot_elig;
  always_comb begin
    cov_younger_lower_slot_elig = 1'b0;
    if (issue_mem_found) begin
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (lq_valid[j] &&
            (lq_addr_valid[j] || (i_addr_update.valid && addr_update_pre_match_q[j])) &&
            !lq_issued[j] && !lq_data_valid[j] &&
            !sq_check_in_flight_mask[j] && !coherent_parked_q[j] && !issue_block_q[j] &&
            (!lq_is_mmio[j] ||
             (i_addr_update.valid && addr_update_pre_match_q[j]) || rob_head_match_q[j]) &&
            (!(lq_is_lr[j] || lq_is_amo[j]) || (rob_head_match_q[j] && i_sq_committed_empty)) &&
            (IdxWidth'(j) < issue_mem_idx) &&
            is_younger(lq_rob_tag[j], lq_rob_tag[issue_mem_idx], i_rob_head_tag))
          cov_younger_lower_slot_elig = 1'b1;
      end
    end
    cov_cdb_younger_lower_slot_elig = 1'b0;
    if (issue_cdb_found) begin
      for (int unsigned j = 0; j < DEPTH; j++) begin
        if (lq_valid[j] && lq_data_valid[j] && (IdxWidth'(j) < issue_cdb_idx) &&
            is_younger(lq_rob_tag[j], lq_rob_tag[issue_cdb_idx], i_rob_head_tag))
          cov_cdb_younger_lower_slot_elig = 1'b1;
      end
    end
  end
  cover_oldest_higher_slot_selected :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      issue_mem_found && !rob_head_match_q[issue_mem_idx] && cov_younger_lower_slot_elig);
  cover_cdb_oldest_higher_slot_selected :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      issue_cdb_found && cov_cdb_younger_lower_slot_elig);
  // A staged load gives up the staging register to an older AMO that has not written.
  cover_staged_load_yields_to_amo :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      sq_check_pending && sq_check_entry_valid && older_amo_write_pending);
  // A load overlaps an older store that cannot forward to it, so it waits.
  cover_load_waits_for_unforwardable_store :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      sq_check_phase2 && sq_check_entry_issueable && !sq_check_misaligned &&
      !sq_no_older_store && i_sq_all_older_addrs_known && i_sq_forward.match &&
      !(ENABLE_SQ_FORWARD_FAST_PATH && i_sq_forward.can_forward) &&
      !sq_check_is_mmio_q && !sq_check_is_lr_q && !sq_check_is_amo_q);
  // Every cached-load slot is busy, so no load launches.
  cover_cached_load_slots_full :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n) &cs_valid);
  // The response of a flushed cached load arrives and is drained.
  cover_flushed_cached_load_drained :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n)
      resp_from_slot && cs_drop[resp_slot]);
  // The router holds a cached response behind a low-BRAM or device response.
  cover_cached_response_held :
  cover property (@(posedge i_clk) disable iff (!reset_seen_q || !i_rst_n) i_cached_resp_held);
`endif
`endif

`ifdef COHERENT_LQ_PARKED_PROOF
  // Checked alone (formal/lq_parked_fault.sby), without the design's own
  // exactness checks.
  logic f_parked_past = 1'b0;
  always_ff @(posedge i_clk) begin
    f_parked_past <= 1'b1;
`ifdef FROST_RVY
    p_parked_fault_clear_exact :
    assert (misalign_bypass_fire ==
            (coherent_fault_clear && !resp_bypass_ok && !coh_launch_hold_q));
`endif
    // A staged access whose address carries a parked fault (a translation
    // fault, or with RVY its authority's refusal) reads nothing while it is
    // staged: no launch, no probe launch, no L0 hit, no store forward, no
    // atomic arm. It completes only with its exception, so no value of it
    // reaches a dependent.
    if (sq_check_entry_valid &&
        (riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) != riscv_pkg::DFAULT_NONE))
      p_parked_fault_reads_nothing : assert (
          !mem_read_en && !cache_hit_fast_path && !sq_do_forward && !o_coherent_arm_valid);
    // (A full flush discards the capture.)
    if (f_parked_past && $past(
            i_rst_n && misalign_bypass_fire && !i_flush_all &&
            (riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) != riscv_pkg::DFAULT_NONE)))
      p_parked_fault_completes_with_exception : assert (cdb_stage_data.exception);
  end
`endif

`ifdef COHERENT_LQ_LOCAL_PROOF
  logic [1:0] f_coherent_past = '0;
  always_ff @(posedge i_clk) begin
    f_coherent_past <= {f_coherent_past[0], 1'b1};
    assert ((!coherent_sector_hold || !mem_read_en) &&
            (!coherent_local_hold || !(mem_read_en || cache_hit_fast_path || sq_do_forward)));
    if (i_coherent_cut_hold && resp_from_slot && cs_valid[resp_slot] &&
        i_coherent_cut_addr[XLEN-1:CohLineLsb] == cs_addr[resp_slot][XLEN-1:CohLineLsb]) begin
      assert (!cache_fill_if_slot);
      assert (issued_lr_suppressed);
    end
    if (mem_read_en && sq_check_is_amo_q && sq_check_is_cached_region)
      assert (i_coherent_atomic_protected);
    if (o_coherent_arm_valid) begin
      p_atomic_arm_checks_address : assert (
          riscv_pkg::data_fault_kind_e'(sq_check_fault_kind_q) == riscv_pkg::DFAULT_NONE &&
          sq_check_pma_ok && !(i_trap_misaligned_accesses && coherent_staged_misaligned));
      p_atomic_arm_owns_head : assert (
          sq_check_entry_valid && sq_check_rob_tag_q == i_rob_head_tag && i_sq_committed_empty);
    end
    if (sq_check_fault_eligible && coherent_address_fault && cdb_stage_slot_available &&
        !issue_cdb_fire && !resp_bypass_fire && !i_flush_en)
      p_address_fault_progress : assert (misalign_bypass_fire);
    if (misalign_bypass_fire)
      p_address_fault_has_no_memory_effect : assert (
          !mem_read_en && !cache_hit_fast_path && !sq_do_forward);
    if (f_coherent_past[1] && $past(!i_rst_n || i_flush_all || coherent_holder_changed))
      assert (coherent_parked_q == '0);
    if (f_coherent_past[1] && !$past(i_rst_n))
      p_reservation_reset : assert (!reservation_valid);
    if (f_coherent_past[1] && i_rst_n && $past(i_rst_n)) begin
      p_reservation_transition : assert (reservation_valid == $past(
          (reservation_valid || (accept_mem_response && !mem_response_error &&
           issued_is_lr && !issued_is_amo && !issued_lr_suppressed)) &&
          !reservation_clear && !(i_flush_all && i_full_flush)));
      if ($past(reservation_clear || (i_flush_all && i_full_flush)))
        p_reservation_clear_priority : assert (!reservation_valid);
      if ($past(i_flush_all && !i_full_flush && !reservation_clear))
        p_reservation_recovery_keeps : assert (reservation_valid == $past(reservation_valid));
      if (!$past(reservation_valid) && reservation_valid)
        p_reservation_set_response : assert ($past(
            accept_mem_response && !mem_response_error && issued_is_lr &&
            !issued_is_amo && !issued_lr_suppressed
        ));
    end
    // Reachability witnesses for COHERENT_LQ_LOCAL_PROOF after reset.
    if (reset_seen_q && f_coherent_past[1] && i_rst_n) begin
`ifdef LQ_HOLDER_WITNESS
      c_witness_update_preissue :
      cover (i_addr_update.valid && i_pre_issue_needs_lq &&
             i_addr_update.rob_tag != i_pre_issue_rob_tag &&
             (|addr_update_pre_match_q) && (|addr_update_pre_match));
      c_witness_priority_change :
      cover (i_addr_update.valid && !replace_without_update && sq_check_replace);
      c_witness_partial_flush :
      cover (i_flush_en && !flush_all_entries && $onehot(lq_valid_next) &&
             $onehot(lq_valid & ~lq_valid_unflushed) && $onehot(lq_valid_unflushed));
`endif
      c_lq_coherent_local_hold : cover (coherent_local_hold);
      c_lq_coherent_cut_slot_match :
      cover (i_coherent_cut_hold && resp_from_slot && cs_valid[resp_slot] &&
             i_coherent_cut_addr[XLEN-1:CohLineLsb] == cs_addr[resp_slot][XLEN-1:CohLineLsb]);
      c_lq_coherent_amo_and_arm :
      cover ($past(i_rst_n) && (o_coherent_arm_valid ||
                                (mem_read_en && sq_check_is_amo_q && sq_check_is_cached_region)));
      c_lq_coherent_arm_valid : cover (o_coherent_arm_valid);
      c_lq_coherent_amo_launch :
      cover (mem_read_en && sq_check_is_amo_q && sq_check_is_cached_region);
      c_lq_address_fault_progress :
      cover (sq_check_fault_eligible && coherent_address_fault && cdb_stage_slot_available &&
             !issue_cdb_fire && !resp_bypass_fire && !i_flush_en);
      c_lq_reservation_set : cover ($past(i_rst_n) && !$past(reservation_valid) &&
                                    reservation_valid);
      c_lq_reservation_recovery_keeps :
      cover ($past(i_rst_n && i_flush_all && !i_full_flush && !reservation_clear &&
                   reservation_valid));
      if (PROBE_LAUNCH) begin
        c_lq_probe_launch_fire : cover (probe_launch_fire);
        c_lq_probe_verdict_keep : cover (probe_launched_q && probe_keep);
      end
    end
  end
`endif


`ifdef FV041
  assign fv_launch = probe_launch_kept;
  assign fv_verdict = probe_launched_q;
  assign fv_keep = probe_keep;
  assign fv_hold = coherent_sector_hold;
  assign fv_new_match = push_prev_q && staged_push_match_q &&
      (|(i_coherent_block_valid & ~holder_valid_prev_q));
  for (genvar sl = 0; sl < CachedSlots; sl++) begin : g_fv041_slot
    assign fv_live[sl] = cs_valid[sl] && !cs_drop[sl] && !cs_spec[sl] &&
        cs_addr[sl] == 64'h8000_0000 && cs_rob_tag[sl] == 2 &&
        lq_valid[cs_idx[sl]] && lq_issued[cs_idx[sl]] && lq_rob_tag[cs_idx[sl]] == 2;
  end
`endif

endmodule : load_queue

// Dispatch allocates both queues in order. On a load's first live cycle
// every older store still pending is in the live SQ (including a paired
// store and either commit in transit). Count even a paired younger store.
// Slots cannot be reallocated until an invalid cycle. Intersecting with
// live slots therefore only removes dependencies, including after recovery.
// An invalid load row rearms every column before reuse. No tag-age scan,
// commit comparison, allocation enable or speculative drain credit is needed.
// The address and dependency samples have no reset. The caller must drive
// i_match to zero after reset or a full flush to ignore the previous sample.
//
// Every store in the write buffer is older than every load, so the buffer
// supplies one pair of sets for all loads instead of a column per load. A
// store keeps its SQ slot until the buffer's sets or veto name its beat.
module lq_sq_exclusion #(
    parameter int unsigned DEPTH = riscv_pkg::LqDepth,
    parameter int unsigned STORES = riscv_pkg::SqDepth
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_flush_all,
    input logic [DEPTH-1:0] i_live,
    input logic [DEPTH-1:0] i_plain_load,
    input logic [STORES-1:0] i_sq_live,
    input logic [STORES-1:0] i_sq_single,
    input logic [STORES*6-1:0] i_sq_key,
    input logic [DEPTH-1:0] i_match,
    input logic [5:0] i_key,
    output logic o_clear,
    input logic [15:0] i_wbuf_present_a,
    input logic [15:0] i_wbuf_present_b,
    input logic i_wbuf_block,
    output logic o_wbuf_clear
);
  // Sample a store key once for all loads. A beat match needs both
  // [6:3] and {8:7,5:4}. Compare the common bits [5:4] once. Unknown
  // and multi-beat stores match every load in both groups.
  logic [DEPTH-1:0] eligible_q;
  always_ff @(posedge i_clk) eligible_q <= i_live & i_plain_load;

  // Pad to whole pairs in each half. A padded slot never matches.
  localparam int unsigned Pairs = 2 * ((STORES + 3) / 4);
  localparam int unsigned Split = Pairs / 2;
  logic [2*Pairs-1:0] mid, outer_a, outer_b;
  for (genvar slot = 0; slot < 2*Pairs; slot++) begin : gen_slot
    if (slot < STORES) begin : gen_key
      logic [5:0] key_q;
      logic single_q;
      always_ff @(posedge i_clk) begin
        key_q <= i_sq_key[slot*6+:6];
        single_q <= i_sq_single[slot];
      end
      assign mid[slot] = !single_q || key_q[2:1] == i_key[2:1];
      assign outer_a[slot] = !single_q || {key_q[3], key_q[0]} == {i_key[3], i_key[0]};
      assign outer_b[slot] = !single_q || key_q[5:4] == i_key[5:4];
    end else begin : gen_pad
      assign mid[slot] = 1'b0;
      assign outer_a[slot] = 1'b0;
      assign outer_b[slot] = 1'b0;
    end
  end
`ifdef F_LQ_SQ_EXCLUSION_PROOF
  // Track an arbitrary pair from the first live edge until either slot
  // goes invalid. No assumption about allocation order, issue, the address
  // sequence or the other slots is needed for this sampled-state lemma.
  (* anyconst *) logic [$clog2(DEPTH)-1:0] f_load;
  (* anyconst *) logic [$clog2(STORES)-1:0] f_store;
  logic f_started = 1'b0;
  logic f_live, f_watched, f_plain_load, f_single;
  logic [5:0] f_key;
  logic [DEPTH-1:0] f_column;

  // Independent Sv39 translations, including aliases. No relation between
  // either VPN and either PPN is required. A wildcard can resolve anywhere.
  (* anyconst *) logic [38:0] f_load_va, f_store_va;
  (* anyconst *) logic [43:0] f_load_ppn, f_store_ppn;
  (* anyconst *) logic [1:0] f_load_size, f_store_size;
  wire [55:0] f_load_pa = {f_load_ppn, f_load_va[11:0]};
  wire [55:0] f_store_pa = {f_store_ppn, f_store_va[11:0]};
  wire [55:0] f_load_last = f_load_pa + ((56'd1 << f_load_size) - 1'b1);
  wire [55:0] f_store_last = f_store_pa + ((56'd1 << f_store_size) - 1'b1);
  wire f_load_matches = i_key == f_load_pa[8:3] && f_load_pa[55:3] == f_load_last[55:3];
  wire f_addresses_match = f_load_matches &&
      (!f_single || (f_key == f_store_pa[8:3] && f_store_pa[55:3] == f_store_last[55:3]));
  wire f_alias = f_load_ppn == f_store_ppn && f_load_va[38:12] != f_store_va[38:12];

  // An arbitrary dword of an arbitrary buffer entry, stored through a
  // translation of its own. store_wbuf_exclusion proves that both sets name
  // every dword held that the SQ no longer names, or the veto is high. The veto
  // holds for a zero block, so any of its dwords can be the one watched.
  (* anyconst *) logic [38:0] f_buffer_va;
  (* anyconst *) logic [43:0] f_buffer_ppn;
  wire [55:0] f_buffer_pa = {f_buffer_ppn, f_buffer_va[11:3], 3'b000};
  wire [55:0] f_buffer_last = f_buffer_pa + 56'd7;
  wire [50:0] f_buffer_sector = f_buffer_pa[55:5];
  wire [1:0] f_buffer_dword = f_buffer_pa[4:3];
  wire f_buffer_named = i_wbuf_present_a[{f_buffer_sector[1:0], f_buffer_dword}] &&
      i_wbuf_present_b[{f_buffer_sector[3:2], f_buffer_sector[0], f_buffer_dword[1]}];
  wire f_buffer_alias = f_load_ppn == f_buffer_ppn && f_load_va[38:12] != f_buffer_va[38:12];
`endif

  // Each pair compares six inputs. Reduce the two halves separately
  // so alignment joins the address test at the last reduction per row.
  logic [2*DEPTH-1:0] first, last;
  for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_load
    logic [STORES-1:0] older_q, test_q;
`ifdef F_LQ_SQ_EXCLUSION_PROOF
    assign f_column[entry] = older_q[f_store];
`endif
    wire [STORES-1:0] older = older_q & i_sq_live;
    always_ff @(posedge i_clk) begin
      if (!i_rst_n || i_flush_all || !i_live[entry]) older_q <= '1;
      else older_q <= older;
      // Snapshot before rearming the dependency history. This row
      // travels with the store keys and load eligibility sampled here.
      test_q <= older;
    end
    wire [2*Pairs-1:0] row = (2*Pairs)'(test_q);
    logic [Pairs-1:0] hit_a, hit_b;
    for (genvar s = 0; s < Pairs; s++) begin : gen_pair
      lq_sq_hit_pair pair (
          .i_test(row[2*s+:2]),
          .i_mid(mid[2*s+:2]),
          .i_a(outer_a[2*s+:2]),
          .i_b(outer_b[2*s+:2]),
          .o_hit_a(hit_a[s]),
          .o_hit_b(hit_b[s])
      );
    end
    lq_sq_first_half #(
        .COUNT(Split)
    ) first_half (
        .i_match(i_match[entry]),
        .i_eligible(eligible_q[entry]),
        .i_hits_a(hit_a[Split-1:0]),
        .i_hits_b(hit_b[Split-1:0]),
        .o_first_a(first[2*entry]),
        .o_first_b(first[2*entry+1])
    );
    assign last[2*entry] = !(|hit_a[Pairs-1:Split]);
    assign last[2*entry+1] = !(|hit_b[Pairs-1:Split]);
  end

  // A miss in either group proves disjointness. Different stores
  // matching the two groups must still send the load to the full probe.
  localparam int unsigned Groups = (2 * DEPTH + 2) / 3;
  wire [3*Groups-1:0] low = (3*Groups)'(first);
  wire [3*Groups-1:0] high = (3*Groups)'(last);
  logic [Groups-1:0] any_clear;
  for (genvar g = 0; g < Groups; g++) begin : gen_or
    lq_sq_clear_group clear_group (
        .i_low(low[3*g+:3]),
        .i_high(high[3*g+:3]),
        .o_clear(any_clear[g])
    );
  end
  assign o_clear = |any_clear;

  // The same test against the buffered beats. The caller needs both misses.
  assign o_wbuf_clear = !i_wbuf_block &&
      (!i_wbuf_present_a[i_key[3:0]] || !i_wbuf_present_b[{i_key[5:4], i_key[2:1]}]);

`ifdef F_LQ_SQ_EXCLUSION_PROOF
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      f_started <= 1'b1;
      f_live <= 1'b0;
      f_watched <= 1'b0;
    end else begin
      f_live <= i_live[f_load];
      f_watched <= i_live[f_load] && i_sq_live[f_store] && (!f_live || f_watched);
    end
    f_plain_load <= i_plain_load[f_load];
    f_single <= i_sq_single[f_store];
    f_key <= i_sq_key[f_store*6+:6];
  end
  always_comb begin
    if (f_started) begin
      p_watch_lifetime : assert (f_column[f_load] == (!f_live || f_watched));
      if (f_live && i_match == (DEPTH'(1) << f_load) && f_watched && f_addresses_match) begin
        p_no_byte_overlap :
        assert (!o_clear || (f_load_last < f_store_pa || f_store_last < f_load_pa));
        cover_alias_hazard :
        cover (f_alias && f_plain_load && f_single && riscv_pkg::pma_cached_ok(64'(f_load_pa)) &&
               f_load_pa == f_store_pa && !o_clear);
        cover_alias_miss : cover (f_alias && riscv_pkg::pma_cached_ok(64'(f_load_pa)) && o_clear);
      end
      if (f_live && i_match == (DEPTH'(1) << f_load) && f_load_matches &&
          (i_wbuf_block || f_buffer_named)) begin
        p_no_buffer_overlap :
        assert (!o_wbuf_clear || (f_load_last < f_buffer_pa || f_buffer_last < f_load_pa));
        // Two pages of one frame, and two frames at one page offset. The SQ
        // allows the load and the sets alone send it to the check.
        cover_buffer_alias_hazard :
        cover (f_buffer_alias && f_load_pa[55:3] == f_buffer_pa[55:3] && !i_wbuf_block &&
               riscv_pkg::pma_cached_ok(64'(f_load_pa)) && o_clear && !o_wbuf_clear);
        cover_buffer_offset_collision :
        cover (f_load_ppn != f_buffer_ppn && f_load_pa[11:3] == f_buffer_pa[11:3] &&
               !i_wbuf_block && o_clear && !o_wbuf_clear);
        // The load skips the check beside a buffered store.
        cover_buffer_disjoint : cover (o_clear && o_wbuf_clear);
      end
      if (f_live && i_match == (DEPTH'(1) << f_load) && o_clear) begin
        p_clear_plain_load : assert (f_plain_load);
        p_clear_disjoint : assert (!f_watched || (f_single && f_key != i_key));
        cover_disjoint : cover (f_watched);
        cover_reuse : cover (!f_watched && i_sq_live[f_store] && !i_sq_single[f_store]);
      end
    end
  end
`endif
endmodule

// Three candidate misses per LUT leave one final reduction for eight loads.
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
module lq_sq_clear_group (
    input  logic [2:0] i_low,
    input  logic [2:0] i_high,
    output logic o_clear
);
  assign o_clear = |(i_low & i_high);
endmodule

// Two columns per group fit a single six-input LUT. Keep the two shared
// key bits in the preceding comparison when flattening the load queue.
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
module lq_sq_hit_pair (
    input  logic [1:0] i_test,
    input  logic [1:0] i_mid,
    input  logic [1:0] i_a,
    input  logic [1:0] i_b,
    output logic o_hit_a,
    output logic o_hit_b
);
  assign o_hit_a = |(i_test & i_mid & i_a);
  assign o_hit_b = |(i_test & i_mid & i_b);
endmodule

// An aligned match meets four paired store results in a single LUT.
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
module lq_sq_first_half #(
    parameter int unsigned COUNT = 4
) (
    input  logic i_match,
    input  logic i_eligible,
    input  logic [COUNT-1:0] i_hits_a,
    input  logic [COUNT-1:0] i_hits_b,
    output logic o_first_a,
    output logic o_first_b
);
  assign o_first_a = i_match && i_eligible && !(|i_hits_a);
  assign o_first_b = i_match && i_eligible && !(|i_hits_b);
endmodule

// Two-bit release classes exclude the launch-hold, L0-hit and fault selections.
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
module lq_capture_prepare #(
    parameter bit ENABLE_L0_FAST_PATH = 1'b1,
    parameter bit ENABLE_SQ_FORWARD_FAST_PATH = 1'b0
) (
    input logic [3:0] i_pending,
    input logic i_phase2,
    input logic i_no_older_store,
    input logic i_is_lr,
    input logic i_is_amo,
    input logic i_is_mmio,
    input logic i_cacheable,
    input logic i_at_head,
    input logic i_admit,
    input logic i_hold_valid,
    input logic i_sq_empty,
    input logic i_sq_committed_empty,
    input logic i_all_older_known,
    input logic i_forward_match,
    input logic i_can_forward,
    input logic i_mem_busy,
    input logic i_l0_allowed,
    input logic i_cached_hold,
    input logic i_flush_all,
    input logic i_flush_en,
    input logic i_address_fault,
    input logic i_protected,
    input logic i_cut_hold,
    input logic i_sector_hold,
    input logic i_older_amo,
    input logic i_cdb_available,
    input logic i_issue_cdb_fire,
    input logic i_gate,
    input logic i_found,
    output logic [3:0][1:0] o_take_code,
    output logic [1:0] o_clear_code,
    output logic o_fault_take,
    output logic o_fault_clear
);
  wire [2:0][3:0] take_basis;
  wire [2:0] clear_basis;
  wire ordinary = !i_is_lr && !i_is_amo;
  wire head_eligible = !((i_is_lr || i_is_amo) && (i_admit || !i_hold_valid));
  wire eligible = i_at_head ? (i_sq_committed_empty ? head_eligible : ordinary) :
      (ordinary && !i_is_mmio);
  wire store_clear = i_no_older_store || i_sq_empty ||
      (i_at_head && i_sq_committed_empty && i_is_amo) ||
      (i_all_older_known && !i_forward_match);
  wire forward_clear = ENABLE_SQ_FORWARD_FAST_PATH &&
      !i_no_older_store && !i_sq_empty && i_all_older_known && i_can_forward &&
      !i_is_mmio && ordinary;
  wire fault_release = !i_cut_hold && !i_sector_hold &&
      eligible && i_address_fault && !i_flush_en && i_cdb_available && !i_issue_cdb_fire;
  for (genvar hit = 0; hit < 2; hit++) begin : gen_hit
    wire memory_clear = eligible && store_clear && !i_flush_all && !i_flush_en &&
        ((!i_mem_busy && !i_cached_hold) ||
         (ENABLE_L0_FAST_PATH && hit != 0 && i_cacheable &&
          (!i_mem_busy || i_l0_allowed) && !i_is_mmio && ordinary));
    wire release_ready = i_phase2 && !i_address_fault && i_protected && !i_cut_hold &&
        (memory_clear || forward_clear);
    wire release_take = release_ready || i_sector_hold || i_older_amo;
    wire release_clear = (!i_sector_hold && release_ready) || i_older_amo;
    for (genvar copy_index = 0; copy_index < 4; copy_index++) begin : gen_take
      assign take_basis[hit][copy_index] = i_gate && i_found &&
          (!i_pending[copy_index] || (i_pending[0] && release_take));
    end
    assign clear_basis[hit] = i_pending[0] && release_clear;
  end
  for (genvar copy_index = 0; copy_index < 4; copy_index++) begin : gen_held
    assign take_basis[2][copy_index] = i_gate && i_found &&
        (!i_pending[copy_index] || (i_pending[0] && (i_sector_hold || i_older_amo)));
  end
  assign clear_basis[2] = i_pending[0] && i_older_amo;
  // Held implies miss, and miss implies hit, for each pending copy.
  for (genvar copy_index = 0; copy_index < 4; copy_index++) begin : gen_encode
    assign o_take_code[copy_index] = {take_basis[0][copy_index],
        take_basis[2][copy_index] ||
        (take_basis[1][copy_index] && !take_basis[0][copy_index])};
  end
  assign o_clear_code = {clear_basis[0], clear_basis[2] ||
      (clear_basis[1] && !clear_basis[0])};
  assign o_fault_take = i_gate && i_found && i_pending[0] && fault_release;
  assign o_fault_clear = i_pending[0] && fault_release;
endmodule

// The release class, qualified fault and replacement meet at the final LUT.
module lq_capture_select (
    input logic [1:0] i_code,
    input logic i_hit,
    input logic i_hold,
    input logic i_fault,
    input logic i_replace,
    output logic o_choice
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT6 #(
      .INIT(64'hFFFFFFFFFFFF88EC)
  ) u_late_capture (
      .I0(i_code[0]),
      .I1(i_code[1]),
      .I2(i_hit),
      .I3(i_hold),
      .I4(i_fault),
      .I5(i_replace),
      .O(o_choice)
  );
`else
  assign o_choice = i_replace || i_fault ||
      (i_code[1] ? (!i_hold || i_code[0]) : (i_code[0] && !i_hold && i_hit));
`endif
endmodule

// Capture overrides clear and partial flush at each in-flight mask bit.
module lq_inflight_select (
    input logic i_current,
    input logic i_issue,
    input logic i_take,
    input logic i_clear,
    input logic i_flushed,
    output logic o_next
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'hC0C0C0CA)
  ) u_late_inflight (
      .I0(i_current),
      .I1(i_issue),
      .I2(i_take),
      .I3(i_clear),
      .I4(i_flushed),
      .O(o_next)
  );
`else
  assign o_next = i_take ? i_issue : (i_current && !i_clear && !i_flushed);
`endif
endmodule

// Local completion outcomes and response eligibility precede acceptance.
`ifdef FROST_XILINX_PRIMS
(* keep_hierarchy = "yes" *)
`endif
module lq_result_valid_prepare #(
    parameter int unsigned DEPTH = 8,
    localparam int unsigned IdxWidth = $clog2(DEPTH)
) (
    input logic i_flush_all,
    input logic i_flush_en,
    input logic [DEPTH-1:0] i_valid,
    input logic i_cdb_valid,
    input logic i_result_accepted,
    input logic i_issue_cdb_found,
    input logic i_misaligned,
    input logic i_forward,
    input logic [IdxWidth-1:0] i_check_idx,
    input logic i_hit_eligible,
    input logic i_response_error,
    input logic i_issued_amo,
    input logic [IdxWidth-1:0] i_issued_idx,
    input logic i_amo_done,
    input logic [IdxWidth-1:0] i_amo_idx,
    output logic [3:0][DEPTH-1:0] o_choices,
    output logic [1:0][DEPTH-1:0] o_response_eligible
);
  wire available = !i_cdb_valid || i_result_accepted;
  wire issue_fire = i_issue_cdb_found && !i_flush_en && available;
  for (genvar response = 0; response < 2; response++) begin : gen_response
    wire response_fire = available && !issue_fire && !i_flush_all &&
        (response != 0) && !i_flush_en;
    wire misalign_fire = available && !issue_fire && !response_fire &&
        i_misaligned && !i_flush_en;
    wire forward_fire = available && !issue_fire && !response_fire &&
        !misalign_fire && i_forward && !i_flush_en;
    wire hit_waits = (i_cdb_valid && !i_result_accepted) ||
        i_issue_cdb_found || (response != 0);
    for (genvar entry = 0; entry < DEPTH; entry++) begin : gen_entry
      wire non_hit = !i_flush_all &&
          (i_valid[entry] ||
           (i_forward && !forward_fire && i_check_idx == IdxWidth'(entry)) ||
           (i_amo_done && i_amo_idx == IdxWidth'(entry)));
      wire hit = i_hit_eligible && i_check_idx == IdxWidth'(entry) && hit_waits;
      assign o_choices[2*response][entry] = non_hit;
      assign o_choices[2*response+1][entry] = non_hit || hit;
      assign o_response_eligible[response][entry] = !i_flush_all &&
          i_issued_idx == IdxWidth'(entry) &&
          (i_response_error || (!i_issued_amo && !response_fire));
    end
  end
endmodule

// Select a prepared completion with the response and L0-hit decisions.
module lq_result_valid_select (
    input logic [3:0] i_choices,
    input logic i_hit,
    input logic i_response,
    output logic o_completed
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT6 #(
      .INIT(64'hFF00F0F0CCCCAAAA)
  ) u_late_completion (
      .I0(i_choices[0]),
      .I1(i_choices[1]),
      .I2(i_choices[2]),
      .I3(i_choices[3]),
      .I4(i_hit),
      .I5(i_response),
      .O(o_completed)
  );
`else
  assign o_completed = i_response ? (i_hit ? i_choices[3] : i_choices[2]) :
      (i_hit ? i_choices[1] : i_choices[0]);
`endif
endmodule

// A response qualifies after entry selection and acceptance. The data-valid
// path ties i_local low and merges local completion at the allocation check.
module lq_result_valid_response (
    input logic i_local,
    input logic [1:0] i_eligible,
    input logic i_response,
    input logic i_accept,
    output logic o_completed
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'hFAEEAAAA)
  ) u_late_response (
      .I0(i_local),
      .I1(i_eligible[0]),
      .I2(i_eligible[1]),
      .I3(i_response),
      .I4(i_accept),
      .O(o_completed)
  );
`else
  assign o_completed = i_local ||
      (i_accept && (i_response ? i_eligible[1] : i_eligible[0]));
`endif
endmodule

// Allocation clears the first free entry for either valid, and the second
// free entry when both valids are asserted.
module lq_result_valid_allocate (
    input logic i_completed,
    input logic i_first_room,
    input logic i_second_room,
    input logic i_alloc,
    input logic i_alloc_2,
    output logic o_valid
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'h022222AA)
  ) u_late_allocation (
      .I0(i_completed),
      .I1(i_first_room),
      .I2(i_second_room),
      .I3(i_alloc),
      .I4(i_alloc_2),
      .O(o_valid)
  );
`else
  assign o_valid = i_completed &&
      !((i_first_room && (i_alloc || i_alloc_2)) ||
        (i_second_room && i_alloc && i_alloc_2));
`endif
endmodule


// Combine bypass eligibility independently of payload priority.
module lq_bypass_source (
    input logic i_flush_all,
    input logic i_response,
    input logic i_fault,
    input logic i_forward,
    input logic i_hit,
    output logic o_source
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'hFFFFFFF4)
  ) u_bypass_source (
      .I0(i_flush_all),
      .I1(i_response),
      .I2(i_fault),
      .I3(i_forward),
      .I4(i_hit),
      .O(o_source)
  );
`else
  assign o_source = (!i_flush_all && i_response) || i_fault || i_forward || i_hit;
`endif
endmodule


// Release the selected entry on a qualified completion edge.
module lq_entry_release (
    input logic i_ready,
    input logic i_issue_found,
    input logic i_issue_match,
    input logic i_bypass_match,
    input logic i_bypass_source,
    output logic o_release
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'hA2808080)
  ) u_entry_release (
      .I0(i_ready),
      .I1(i_issue_found),
      .I2(i_issue_match),
      .I3(i_bypass_match),
      .I4(i_bypass_source),
      .O(o_release)
  );
`else
  assign o_release = i_ready &&
      (i_issue_found ? i_issue_match : (i_bypass_source && i_bypass_match));
`endif
endmodule

module lq_staged_match_select (
    input logic i_held_stored,
    input logic i_taken_stored,
    input logic i_held_write,
    input logic i_taken_write,
    input logic i_updated,
    input logic i_take,
    output logic o_match
);
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT6 #(
      .INIT(64'hFFCC00CCFAFA0A0A)
  ) u_staged_match_select (
      .I0(i_held_stored),
      .I1(i_taken_stored),
      .I2(i_held_write),
      .I3(i_taken_write),
      .I4(i_updated),
      .I5(i_take),
      .O(o_match)
  );
`else
  assign o_match = i_take ? (i_taken_write ? i_updated : i_taken_stored) :
      (i_held_write ? i_updated : i_held_stored);
`endif
endmodule

module lq_match_gather #(
    parameter int unsigned DEPTH = 8,
    localparam int unsigned Groups = (DEPTH + 2) / 3
) (
    input logic [DEPTH-1:0] i_select,
    input logic [DEPTH-1:0] i_values,
    output logic o_match
);
  (* keep = "true" *) wire [Groups-1:0] groups;
  (* keep = "true" *) wire found;
  assign found = |i_select;
  for (genvar group = 0; group < Groups; group++) begin : gen_group
    localparam int unsigned Base = 3 * group;
    localparam int unsigned Width = (DEPTH - Base >= 3) ? 3 : DEPTH - Base;
    assign groups[group] = |(i_select[Base+:Width] & i_values[Base+:Width]);
  end
  assign o_match = found ? (|groups) : i_values[0];
endmodule

module lq_staged_candidate_select #(
    parameter int unsigned WIDTH = 1
) (
    input logic [WIDTH-1:0] i_head_data,
    input logic [WIDTH-1:0] i_stored_data,
    input logic [WIDTH-1:0] i_merged_data,
    input logic i_head_stored,
    input logic i_head_update,
    input logic i_update_valid,
    input logic i_head_write,
    input logic i_merged_write,
    output logic [WIDTH-1:0] o_stored_match,
    output logic o_write_match
);
  for (genvar bit_index = 0; bit_index < WIDTH; bit_index++) begin : gen_bit
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *) LUT6 #(
        .INIT(64'hAAAAAAF0AACCAACC)
    ) u_candidate_data (
        .I0(i_head_data[bit_index]),
        .I1(i_stored_data[bit_index]),
        .I2(i_merged_data[bit_index]),
        .I3(i_head_stored),
        .I4(i_head_update),
        .I5(i_update_valid),
        .O (o_stored_match[bit_index])
    );
`else
    assign o_stored_match[bit_index] = i_head_stored ? i_head_data[bit_index] :
        i_update_valid ? (i_head_update ? i_head_data[bit_index] : i_merged_data[bit_index]) :
        i_stored_data[bit_index];
`endif
  end
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *) LUT5 #(
      .INIT(32'hAAAC0000)
  ) u_candidate_write (
      .I0(i_head_write),
      .I1(i_merged_write),
      .I2(i_head_stored),
      .I3(i_head_update),
      .I4(i_update_valid),
      .O (o_write_match)
  );
`else
  assign o_write_match = i_update_valid &&
      ((i_head_stored || i_head_update) ? i_head_write : i_merged_write);
`endif
endmodule
`endif
