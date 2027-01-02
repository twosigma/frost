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

`include "coherence_types.svh"
`include "coherence_l2_index.svh"

// The probe page filter's default mode (see PROBE_FILTER below); a build can
// define it, for example to 1 to measure the observation mode.
`ifndef FROST_L1D_PROBE_FILTER
`define FROST_L1D_PROBE_FILTER 2
`endif

// Eight CPU read slots and ordered store records share request endpoints.
// Endpoint 0 serves the head store, LR, SC and AMOs. Nonzero endpoints serve
// ordinary load misses and optional speculative GetS requests. Up to
// MaxBorrowedStores nonzero endpoints are lent to stores; every store installs
// at the head.
module coherence_l1d #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned CACHE_BYTES = 128 * 1024,
    parameter int unsigned WAYS = 4,
    parameter int unsigned TAG_BITS = 7,
    // Request endpoints. With one endpoint, endpoint 0 serves every acquisition.
    // Ordinary loads use endpoints 1 to MISSES-1; stores can borrow up to
    // MaxBorrowedStores of them when MISSES >= 3.
    parameter int unsigned MISSES = 1,
    // A reduced home must leave a fill for the head store.
    parameter int unsigned STORE_BORROW_LIMIT = 3,
    parameter int unsigned STORE_RECORDS = 8,
    parameter int unsigned STREAM_COUNT = 4,
    parameter int unsigned HOME_CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned HOME_WAYS = 4,
    parameter int unsigned HOME_LINE_BYTES = 64,
    // 0 removes the cbo.zero path: a build, or a proof task, that issues no zero writes.
    parameter bit ZERO_LINE = 1'b1,
    // 0 removes full-line stores without a fill: every store record that
    // misses acquires with GetM (see the cache README, Full-line stores).
    parameter bit FULL_LINE = 1'b1,
    parameter bit STREAM_PREFETCH = 1'b0,
    parameter int unsigned SIM_FAST_MAINT = 0,
    // An absorbed put slot stops presenting W. Set when register stages
    // separate the L1D from the home (cpu_top MEMORY_LINK_STAGES), so that
    // no delayed copy of an absorbed put can reach the home after its
    // cancellation.
    parameter bit WITHDRAW_ABSORBED_W = 1'b0,
    // The stream prefetch checks its hint's residency on the hit port's tag
    // copy, in a cycle that offers the port no load, and a PrefetchOp whose
    // hint is known absent decides its acquisition in its first controller
    // cycle, with no array lookup: a prefetch holds the controller for two
    // cycles instead of a lookup's six or seven, so it barely delays a demand
    // lookup or grant.
    parameter bit PREFETCH_PORT = 1'b1,
    // A grant that Idle accepts with the array ready starts its lookup from
    // Idle, as a probe does. An ordinary load can answer on acceptance when
    // every valid read already has an endpoint, no other demand grant waits,
    // and the response register is free. Other loads answer during lookup.
    parameter bit GRANT_LAUNCH = 1'b1,
    parameter int unsigned PATH_CONF_BITS = 6,
    // One independent lookup can start before a masked write retires.
    parameter bit WRITE_OVERLAP = 1'b1,
    // Probe page filter (see the cache README, Probe page filter): 0 removes
    // it; 1 observes, counting the probes it would answer without changing
    // any reply or timing; 2 answers a ProbeSnapshot or a victim-recall
    // ProbeRead to a page with no L1D presence on the next cycle, without an
    // array lookup and without holding off the hit path.
    parameter int unsigned PROBE_FILTER = `FROST_L1D_PROBE_FILTER,
    // Width of a filter bucket's count; a count that would reach
    // 2**PROBE_FILTER_COUNT_BITS saturates the bucket. Eight bits count one
    // fully resident 4 KiB page (128 sectors) exactly.
    parameter int unsigned PROBE_FILTER_COUNT_BITS = 8,
    // RVY: the L1D keeps a capability tag for each 16-byte granule of its
    // sectors (coherence_types.svh). It must equal coherence_pkg::Rvy.
    parameter bit RVY = coherence_pkg::Rvy,
    localparam int unsigned StoreIdxBits = $clog2(STORE_RECORDS),
    localparam int unsigned StoreCountBits = $clog2(STORE_RECORDS + 1),
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned Sets = CACHE_BYTES / (32 * WAYS),
    localparam int unsigned SetBits = $clog2(Sets)
) (

`ifdef COH_MAINT_CROSS_PROD
    output logic o_final_write,
    output logic [7:0] o_store_byte,
`endif

`ifdef SNAPSHOT_EDGE
    output logic o_store_write,
`endif
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_read_valid,
    input logic [2:0] i_read_id,
    input logic [1:0] i_read_kind,
    input logic [2:0] i_read_size,
    input logic [TAG_BITS-1:0] i_read_tag,
    input logic [ADDR_WIDTH-1:0] i_address,
    output logic o_read_valid,
    input logic i_read_ready,
    output logic [2:0] o_read_id,
    output logic [63:0] o_read_data,
    // RVY, with o_read_data: the other dword of the read dword's 16-byte
    // granule and the granule's capability tag, taken from the source the
    // data was taken from, on the same edge. A capability load reads the
    // granule's low dword, so o_read_hi is its high dword. Zero without RVY.
    output logic [63:0] o_read_hi,
    output logic o_read_ctag,
    output logic o_read_error,
    input logic [7:0] i_write_mask,
    input logic [63:0] i_write_data,
    // RVY: a capability store, one write of the aligned 16-byte granule at
    // i_address: i_write_data is its low dword, i_write_hi its high dword and
    // i_write_ctag its tag (i_write_mask all ones). Any other write clears
    // the tag of every granule it writes.
    input logic i_write_cap = 1'b0,
    input logic [63:0] i_write_hi = '0,
    input logic i_write_ctag = 1'b0,
    input logic i_write_atomic,
    input logic i_write_sc,
    // The write is a cbo.zero of the 64-byte block at i_address, one
    // operation that becomes the block's two sector records.
    input logic i_write_zero = 1'b0,
    // A buffered drain can have another dword or plain entry waiting. On the
    // direct path an unsent plain store can be speculative. This hint only
    // extends gathering. With full-line stores enabled the hint expires after
    // three idle cycles. Only i_next_same can claim combining credit.
    input logic i_write_more = 1'b0,
    // The store queue's next write is a committed scalar store to the 32-byte
    // sector of its last write, so it combines into the youngest record.
    input logic i_next_same = 1'b0,
    input logic [TAG_BITS-1:0] i_write_tag,
    output logic o_write_done,
    output logic o_write_inflight,
    output logic o_store_ready,
    // A cbo.zero twin record turns valid on the next cycle without a write of
    // its own; this pulse and address stand in for that write's push, so a
    // load queue that registers its same-sector matches from pushes sees the
    // twin as it sees every record.
    output logic o_twin_push,
    output logic [ADDR_WIDTH-1:0] o_twin_push_addr,
    output logic o_pending_store,
    output logic o_sc_write_pending,
    output logic o_atomic_live,
    output logic [STORE_RECORDS-1:0] o_block_valid,
    output logic [STORE_RECORDS-1:0][ADDR_WIDTH-1:0] o_block_addr,
    output logic [STORE_RECORDS-1:0][7:0] o_block_word_mask,
    // Protection covers request presentation as well as acceptance.
    input logic i_atomic_protected,
    input logic i_sc_valid,
    output logic o_sc_ready,
    input logic [ADDR_WIDTH-1:0] i_sc_address,
    input logic [2:0] i_sc_size,
    input logic [TAG_BITS-1:0] i_sc_tag,
    input logic i_sc_commit,
    output logic o_sc_result_valid,
    input logic i_sc_result_ready,
    output logic o_sc_success,
    output logic o_sc_error,
    output logic o_sc_write_done,
    output logic [TAG_BITS-1:0] o_sc_write_tag,
    input logic i_reservation_valid,
    input logic [ADDR_WIDTH-1:0] i_reservation_addr,
    input logic [2:0] i_reservation_size,
    input logic i_maint_valid,
    input logic i_maint_line,
    input logic [ADDR_WIDTH-1:0] i_maint_address,
    output logic o_maint_done,
    output logic o_cut_hold,
    output logic o_cut_admit_valid,
    input logic i_cut_admit_ready,
    // With i_cut_admit_ready: the CPU holds nothing for the line, so the cut
    // skips the CPU invalidation and its wait.
    input logic i_cut_admit_clean = 1'b0,
    output logic [ADDR_WIDTH-1:0] o_cut_address,
    // The probe channel's address: o_cut_address in the hold's capture cycle
    // (an invalidating capture needs !probe_valid_q), without its select.
    output logic [ADDR_WIDTH-1:0] o_cut_capture_address,
    output logic o_cut_inval_valid,
    input logic i_cut_inval_done,
    output logic o_cut_release,
    output logic [MISSES-1:0] o_d_valid,
    input logic [MISSES-1:0] i_d_ready,
    output logic [MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] o_d,
    input logic i_p_valid,
    output logic o_p_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChPBits-1:0] i_p,
    output logic o_r_valid,
    input logic i_r_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChRBits-1:0] o_r,
    output logic [coherence_pkg::HomeResults-1:0][ADDR_WIDTH:0] o_r_key,
    output logic o_w_valid,
    input logic i_w_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChWBits-1:0] o_w,
    input logic i_wa_valid,
    output logic o_wa_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChWaBits-1:0] i_wa,
    input logic i_g_valid,
    output logic o_g_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] i_g,
    output logic [MISSES-1:0] o_c_valid,
    input logic [MISSES-1:0] i_c_ready,
    output logic [MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChCBits-1:0] o_c,
    input logic i_u_valid,
    output logic o_u_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChUBits-1:0] i_u,
    output cache_perf_pkg::cache_instance_perf_events_t o_perf_events,
    // Probe page filter events (zero with PROBE_FILTER 0).
    output cache_perf_pkg::l1d_probe_filter_perf_events_t o_probe_filter_events,
`ifdef LOCAL_ATOMIC_DEPENDENCY
    output wire o_formal_local,
    output wire [3:0] o_formal_phase,
    output wire o_formal_home_write,
`endif
    output logic o_fatal,
    output logic [ADDR_WIDTH-1:0] o_fatal_addr
);
`ifdef FORMAL
  logic   f_past_valid = 1'b0;
`endif
`ifndef SYNTHESIS
  // Registers can start arbitrarily and reset can arrive after the first
  // edge. Simulation checks start only after reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) sim_reset_seen_q <= 1'b1;
`endif
`endif
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  localparam logic [1:0] ReadLoad = 0, ReadLR = 1, ReadAMO = 2;
  typedef enum logic [3:0] {
    Idle,
    Lookup,
    LookupWait,
    Acquire,
    Freeze,
    Update,
    UpdateWait,
    ProbeAbsorb,
    ProbeReply,
    LocalCheck,
    LocalReadReady,
    LocalWaitWrite,
    LocalMerge,
    LocalRelease,
    LocalFail
  } phase_t;
  typedef enum logic [2:0] {
    CutIdle,
    CutAdmit,
    CutInvalidate,
    CutWait,
    CutDone
  } cut_phase_t;
  typedef enum logic [3:0] {
    ReadOp,
    StoreOp,
    GrantOp,
    ProbeOp,
    MaintOp,
    AtomicWriteOp,
    SCOp,
    PrefetchOp,
    LookaheadOp,
    TwinOp
  } operation_t;
  // Request one-hot encoding when the tool infers a state machine. The FPGA
  // phase selectors below use the four encoded bits directly. Idle enables
  // several hundred lookup and grant flops across the per-slot answer logic,
  // so the phase bits replicate.
  (* fsm_encoding = "one_hot", max_fanout = 64 *) phase_t phase_q;
  cut_phase_t cut_phase_q;
  operation_t operation_q;
  logic active;
  logic [7:0] rd_valid_q, rd_ready_q, rd_miss_q;
  logic [ADDR_WIDTH-1:0] rd_addr_q[8];
  // Keep the late read allocation on the data path of the kind copy.
  (* extract_enable = "no" *) logic [1:0] rd_kind_q[8];
  logic [1:0] rd_buffered_kind[8];
  logic [2:0] rd_size_q[8];
  logic [TAG_BITS-1:0] rd_tag_q[8];
  localparam int unsigned ReadPayloadWidth = ADDR_WIDTH + TAG_BITS + 5;
  logic [8*ReadPayloadWidth-1:0] rd_payload_flat, rd_stored_payload_flat;
  logic [ReadPayloadWidth-1:0] rd_write_payload;
  logic [7:0] rd_write_mask;
  logic [63:0] rd_data_q[8];
  // A failed read returns zero data. Its data register clears and its status
  // sets on the cycle after the failure, from these registers, so neither
  // reads the grant selection.
  logic fail_clear_q, fail_error_q;
  logic [2:0] fail_clear_slot_q;
  logic [7:0] rd_error_q, rd_ready_next, rd_error_next, rd_valid_next, rd_miss_next, rd_complete;
  logic read_miss;
  logic read_failure, read_hit, read_fill;
  // A load endpoint answers its read once, on acceptance when eligible or
  // from grant_q in the first Lookup or LookupWait cycle. Installation follows.
  // That lookup cycle also answers every ordinary load attached to the
  // endpoint, including a speculative endpoint's attached loads.
  logic grant_answer, grant_service, grant_attached_service, grant_answered_q, grant_launch;
  logic install_read_q, install_read;
  logic [7:0] grant_attached, grant_answer_slots;
  // An ordinary load's lookup also serves the other unowned, unwaiting loads
  // of its sector: a hit answers them from the same row, and an attachment
  // attaches them to the same endpoint. The sector and hold comparisons
  // register a cycle ahead, and leave out the slots the hit path holds.
  logic [7:0] merge_sector_q, merge_slot, merge_hit_slots, merge_attach_slots;
  logic merge_blocked_q, merge_hit, merge_attach;
  logic rd_candidate, rd_response, rd_load_miss;
  logic [2:0] rd_pick, rd_result, rd_rr_q, rd_response_rr_q, selected_read_q;
  logic pending_q, pending_miss_q;
  logic store_push, store_pop, store_credit, store_ack, tail_q;
  localparam int unsigned EpBits = MISSES > 1 ? $clog2(MISSES) : 1;
  localparam int unsigned HomeOffset = $clog2(HOME_LINE_BYTES);
  localparam int unsigned HomeSets = HOME_CACHE_BYTES / (HOME_LINE_BYTES * HOME_WAYS);
  localparam int unsigned HomeSetBits = HomeSets > 1 ? $clog2(HomeSets) : 1;
  `FROST_COHERENCE_L2_INDEX(ADDR_WIDTH, HomeOffset, HomeSetBits, $clog2(HOME_WAYS))
  logic [StoreCountBits-1:0] store_count;
  logic [StoreIdxBits-1:0] store_head_index, store_next_index, store_next_alloc, store_selected_q;
  logic [STORE_RECORDS-1:0] store_valid, store_sealed, store_acquired, store_checked_q;
  logic [STORE_RECORDS-1:0][ADDR_WIDTH-1:0] store_addr;
  logic [255:0] store_head_data;
  logic [STORE_RECORDS-1:0][7:0] store_word_mask;
  logic [31:0] store_head_mask, store_read_mask;
  logic [TAG_BITS-1:0] store_head_tag;
  logic [STORE_RECORDS-1:0][5:0] store_contributors;
  logic [STORE_RECORDS-1:0][EpBits-1:0] store_ep;
  logic store_seal, store_acquire, store_head_ready;
  // cbo.zero records (see the cache README, Line-scope cbo.zero): zero
  // records, the upper twins, and the twin waiting for a record.
  logic [STORE_RECORDS-1:0] store_zero, store_twin;
  logic store_twin_pending, store_twin_alloc;
  // A GrantMZero grants both sectors of its block: the lower record installs
  // from the grant, then the twin installs as Modified zeros (TwinOp) before
  // the endpoint's Done. twin_fill_q owes that installation for endpoint
  // twin_ep_q; the twin's victim takes the write-back slot twin_wb_slot.
  logic grant_twin, twin_fill_q, twin_wb_ok, twin_wb_slot, twin_ready;
  logic [EpBits-1:0] twin_ep_q;
  logic twin_owed, twin_install;
  // Zero twins and full pairs' data twins share the twin installation.
  localparam bit TwinLine = ZERO_LINE || FULL_LINE;
  assign twin_owed = TwinLine && twin_fill_q;
  // Full-line stores (see the cache README, Full-line stores): every byte of
  // a record, or of a pair of adjacent records covering one 64-byte block, is
  // masked, so the block acquires with GetMZero and installs without a fill.
  // store_full marks a fully masked record and store_upper the upper record
  // of the block whose lower sector the record before it holds.
  logic [STORE_RECORDS-1:0] store_full, store_upper;
  // The gather window: the last write carried i_write_more and fewer than
  // three cycles have passed, the store queue's cadence for cached writes.
  // The pair window: fewer than twelve cycles have passed since the last
  // write, for a full lower record whose upper record is growing.
  logic write_more_q, gather_open, pair_open;
  logic upper_dword, upper_first_q, upper_burst_q;
  // The claim that the next write combines into the youngest record.
  logic merge_claim;
  logic [3:0] gather_gap_q;
  // Holds that keep a record open while its block may still fill: the head
  // in Idle, the next record for a continuation, and look-ahead candidates.
  logic gather_hold_head, gather_hold_next;
  logic [STORE_RECORDS-1:0] gather_grow, gather_pair_wait;
  // The selected record and the next one are a full pair, from the lookup.
  logic pair_acquire, pair_acquire_q;
  logic [StoreIdxBits-1:0] store_twin_index;
  logic [ADDR_WIDTH-1:0] store_twin_addr;
  // A record's upper sector is held by a live endpoint, a frozen PutM or an
  // older record, so its block cannot acquire with GetMZero. Registered.
  logic [STORE_RECORDS-1:0] zero_sibling_conflict, zero_sibling_conflict_q;
  // The selected record acquires with GetMZero, from the lookup's cycle.
  logic zero_acquire, zero_acquire_q;
  logic look_found, look_valid_q, look_available, look_ready, borrowed_live, look_read_turn_q;
  logic look_other_gathering, look_yield_open;
  logic look_priority_q, read_yield_look, look_retry;
  logic [StoreIdxBits-1:0] look_priority_index_q;
  logic [StoreIdxBits-1:0] look_index, look_index_q;
  logic [ADDR_WIDTH-1:0] look_addr, look_addr_q;
  logic [StoreIdxBits-1:0] look_youngest, look_penultimate;
  logic [STORE_RECORDS-1:0] look_candidate, look_other, look_oldest, look_oldest_other, look_pick;
  logic [STORE_RECORDS-1:0][STORE_RECORDS-1:0] look_older;
  logic [STORE_RECORDS-1:0] look_before_head, look_blocked;
  logic [STORE_RECORDS-1:0][STORE_RECORDS-1:0] look_pair_conflict_q;
  logic [STORE_RECORDS-1:0] look_owner_conflict, look_owner_conflict_q, look_other_row_q;
  logic look_snapshot_valid_q;
  logic [TAG_BITS-1:0] pending_tag;
  logic [ADDR_WIDTH-1:0] tail_addr;
  logic tail_wb_blocked, tail_wb_blocked_q, tail_checked_q;
  logic store_continue, atomic_done_q, read_masked_q, read_masked_defer_q;
  logic store_read_turn_q, store_read_turn_next, read_waiting_q, grant_store_turn_q;
  logic read_service_waiting, load_grant_eligible, demand_load_grant_eligible,
      store_grant_head_waiting, grant_store_turn_next;
  logic [31:0] update_mask_q;
  logic array_skip_data, array_no_bank, array_resp_no_bank, array_data_valid, array_home_current;
  logic eviction_update, array_update_phase;
`ifdef STORE_BANK_PROOF
  // Follow one arbitrary byte from the physical row capture through the
  // scratch image, until a real row or an overwrite supplies that byte.
  logic f_store_tags, f_row_tainted, f_image_tainted, f_reply_tainted;
  (* anyconst *) logic [4:0] f_store_lane;
  logic [7:0] f_array_capture, f_local_capture;
`endif
  logic [ADDR_WIDTH-1:0] pending_addr_q;
  logic [255:0] pending_data_q;
  logic [31:0] pending_mask_q;
  logic atomic_q, atomic_sc_q, atomic_granted_q, atomic_written_q;
  logic atomic_local_q, sc_home_q, local_hit_q, local_conflict_q;
  logic local_admit, local_decision, local_sc_match, lookup_wb_conflict;
  logic [2:0] atomic_read_q, read_masked_stores_q;
  // The local AMO's read slot, one-hot, written with atomic_read_q, so the
  // owned mask and the held hit do not decode it.
  logic [7:0] atomic_read_onehot_q;
  logic [7:0] rd_local_retry_q;
  logic sc_committed_q;
  logic [ADDR_WIDTH-1:0] atomic_addr_q;
  logic [2:0] atomic_size_q;
  logic [TAG_BITS-1:0] atomic_tag_q;
  logic atomic_write_q;
  logic [255:0] atomic_data_q;
  logic [31:0] atomic_mask_q;
  logic [WayBits-1:0] atomic_way_q;
  logic sc_checked_q;
  logic [5:0] sc_tid_q;
  logic maint_q, maint_turn_q, maint_eligible;
  logic maint_line_q;
  logic [ADDR_WIDTH-1:0] maint_addr_q;
  logic [SetBits-1:0] maint_set_q;
  logic [WayBits-1:0] maint_way_q;
  logic maint_last_q;
  // Replicate the DMA cut select. The load queue checks o_cut_capture_address.
  (* max_fanout = 32 *) logic probe_valid_q;
  // These select 260-bit payloads (the probe reply data and the absorbed
  // write-back), so each copy's load stays small.
  (* max_fanout = 32 *) logic probe_absorbed_q;
  (* max_fanout = 32 *) logic probe_put_q;
  logic probe_capture, probe_launch, probe_reply_eligible;
  logic probe_snapshot, probe_dirty, probe_tag_write, victim_dirty;
  logic [1:0] probe_state;
  logic local_ready, local_turn_q, probe_priority;
  // Probe page filter: the defer mode, the filter's answer at capture and
  // its Lookup cycle, and a ProbeSnapshot or ProbeRead on P.
  logic pf_defer_q, pf_take, pf_skip_q, pf_fast_q, pf_read_opcode;
  // The reply on R is the filter's. Accepted in the filter's Lookup cycle,
  // it gives local work its turn, as a full probe's reply does. Accepted
  // later, it gives the turn only if a waiting probe holds the Idle
  // selection in that cycle; otherwise local work can take Idle then.
  logic pf_reply_q;
  logic arr_tag_init, arr_tag_init_bulk, arr_tag_update;
  logic [SetBits-1:0] arr_tag_init_set;
  logic [1:0] read_probe_count_q;
  logic [ADDR_WIDTH-1:0] array_request_addr;
  coh_p_t probe_in, probe_q;
  coh_r_t  reply_q;
  localparam int unsigned Engines = coherence_pkg::HomeResults;
`ifdef FROST_XILINX_PRIMS
  (* dont_touch = "true" *)
`endif
  logic [Engines-1:0][ADDR_WIDTH:0] reply_key_q;
  coh_wa_t ack;
  logic [1:0] wb_live, wb_valid, wb_ready, wb_freeze_ready, wb_absorb_ready, wb_absorb_offer;
  logic [1:0] wb_wa_ready, wb_fatal, wb_absorbed;
  logic [1:0][ADDR_WIDTH+coherence_pkg::ChWBits-1:0] wb;
  logic [1:0][  ADDR_WIDTH-1:0] wb_addr;
  coh_w_t fatal_put, probe_put;
  assign fatal_put = wb[wb_fatal[0] ? 0 : 1];
  assign probe_put = wb[probe_put_q];
  coh_w_t freeze;
  logic wb_free, wb_free_slot, wb_match, wb_match_slot;
  logic wb_selected_q, wb_next_q, reserved_wb_q;
  // wb_select_q picks the W payload; its copies sit beside the output mux.
  (* max_fanout = 32 *) logic wb_select_q;
  logic [ADDR_WIDTH-1:0] lookup_addr_q;
  logic [255:0] image_q;
  // RVY tag state, unused without RVY: the image's tags, the frozen victim's,
  // the array row's, the head store record's, and the merged installs.
  logic [1:0] image_ctag_q, freeze_ctag_q, array_ctag, pending_ctag_q;
  logic [1:0] grant_store_ctag, atomic_ctag_merged;
  // RVY: the tags an atomic's write gives the granules it writes, held with
  // atomic_data_q: a capability atomic's (SC.Y, AMOSWAP.Y) tag on the one
  // granule it writes whole, 0 for every other atomic. The granule such a
  // write presents, {high dword, low dword}.
  logic [1:0] atomic_wtag_q;
  logic [127:0] atomic_cap_granule;
  logic [STORE_RECORDS-1:0][1:0] store_ctag;
  logic [1:0] state_q;
  logic [WayBits-1:0] way_q;
  logic [ADDR_WIDTH-1:0] update_addr_q, freeze_addr_q;
  logic [255:0] freeze_data_q;
  logic freeze_slot_q, freeze_maintenance_q;
  logic array_ready, array_valid, array_hit, array_available, update_ready;
  logic [WayBits-1:0] array_way;
  logic [ADDR_WIDTH-1:0] array_addr;
  logic [255:0] array_data;
  logic [1:0] array_state;
  logic [WAYS-1:0] exclude;
  logic request_live;
  coh_d_t acquisition_q, acquisition;
  // Endpoint k's identity carries SLOT k. live, grants and done handshakes are
  // per endpoint; endpoint 0 also keeps the SC and atomic registers.
  localparam bit Multi = MISSES > 1;
  // Per-endpoint state is padded to every index EpBits can name; unused
  // entries are idle constants.
  localparam int unsigned EpSlots = 1 << EpBits;
  logic [EpSlots-1:0] live, ep_request_ready, ep_request_valid, ep_grant_valid, ep_grant_ready;
`ifdef READ_OWNER_PROOF
  logic [6:0] f_ep_phase[EpSlots];
`endif
  logic [EpSlots-1:0] ep_done_valid, ep_write_done, ep_g_ready, ep_u_ready;
  logic [EpSlots-1:0][1:0] ep_done_status;
  logic [EpSlots-1:0][ADDR_WIDTH+coherence_pkg::ChGBits-1:0] ep_grant;
  // Preserve the final data selection instead of extracting a late enable.
  // verilog_format: off
`ifdef FROST_XILINX_PRIMS
  (* extract_enable = "no", extract_reset = "yes", dont_touch = "true" *)
`endif
  // verilog_format: on
  logic [EpBits-1:0] acq_ep_q;
  logic [EpBits-1:0] grant_ep_q, grant_pick;
  logic any_live;
  logic [EpSlots-1:0] ep_store, ld_store_q, grant_offer;
  logic [EpSlots-1:0] store_grant_head_q;
  logic [StoreIdxBits-1:0] store_grant_index;
  logic grant_is_store, selected_grant_store;
  logic [EpSlots-1:1] grant_other_first;
  (* keep = "true" *) logic grant_failure, grant_error;
  logic store_zero_alloc;
  logic [ADDR_WIDTH-1:0] block_zero_addr_q;
  logic block_zero_late;
  logic wb_reserved_q;
  // Nonzero endpoint identity and completion state, used when MISSES > 1.
  logic [ADDR_WIDTH-6:0] ld_line_q[EpSlots];
  logic [2:0] ld_read_q[EpSlots];
  logic [EpSlots-1:0] ld_done_q, installed_q, same_line_q, ld_prefetch_q;
  logic grant_prefetch_q, grant_store_q;
  logic [1:0] ld_status_q[EpSlots];
  logic same_line, store_same_line_q, load_ep_free, load_block, amo_waiting, wait_attach;
  logic load_grant_waiting, ep0_wb_ok, drain_q;
  logic load_ep_free_next, grant_install, wait_attach_live;
  logic [EpSlots-1:0] ep_release, ep_failed, ep_failed_q, ep_install, ep_wait_install, ep_accept;
  logic [3:0] retry_credit;
  logic [EpBits-1:0] same_line_ep, load_ep_index;
  logic [EpSlots-1:0] ld_granted_q, ld_pf_attached_q;
  logic [7:0] rd_wait_q, rd_wait_release_q, rd_waiting, rd_owned, rd_ep_owned, rd_miss_retry;
  logic [7:0] rd_atomic_retry_q, rd_owned_q, rd_owner_set, rd_owner_clear;
  logic fail_owner_q;
  logic [EpBits-1:0] rd_wait_ep_q[8];
  logic [2:0] fill_read_slot, failure_read_slot;
  // The selected grant as a one-hot, and each endpoint's failing-read and
  // error bits, so a failure reaches read status without the wide grant
  // multiplexer.
  logic [EpSlots-1:0] pick_onehot, ep_read_fail, ep_fail, ep_fail_error;
  logic acquisition_store_q, acquisition_sc_q;
  logic [2:0] acquisition_read_q;
  logic grant_valid, grant_ready, grant_accept, grant_read_failure, zero_grant_failed;
  logic grant_for_retry;
  logic grant_read_turn_q, grant_retry_q, grant_read_hold, grant_read_yield, load_acquire_block;
  logic atomic_sc_selected, read_selected, acquire_ready;
  logic store_credit_enter, ep0_credit_wait, ep0_credit_yield;
  logic [ADDR_WIDTH-1:0] lookup_prepared_addr;
  (* keep = "true" *) logic lookup_other_valid;
  logic grant_demand_waiter, grant_touch_q;
  coh_g_t grant, grant_q;
  logic done_q, done_ready, written_q;
  logic [1:0] done_status_q;
  logic pending_blocked;
  // The selected read's kind, registered in Lookup, so the lookup's decisions
  // in LookupWait start at a flop. A slot is not reallocated while it is
  // looked up.
  logic [1:0] selected_kind_q;
  // The hit path (see its section below the array).
  logic path_req_q, path_offer, path_ready, path_take, path_blocked, path_hit, path_attach;
  logic path_acquire_match, acquire_merge_attach;
  logic [EpSlots-1:0] path_attach_match;
  logic [EpBits-1:0] path_attach_ep;
  logic [7:0] path_attach_slots;
  logic [2:0] path_id_q;
  logic [ADDR_WIDTH-1:0] path_addr_q;
  logic s2_valid_q, s3_valid_q, s4_valid_q, store_stream_q;
  logic [2:0] s2_slot_q, s3_slot_q, s4_slot_q;
  logic [ADDR_WIDTH-1:5] s2_line_q, s3_line_q;
  logic [7:0] path_owned, path_select_owned;
  logic [63:0] path_dword, path_data;
  // RVY: the other dword and tag of path_dword's granule, with it (the
  // response bypass); path_hi and path_ctag below come with path_data.
  logic [63:0] path_dword_hi;
  logic path_dword_ctag;
  logic prev_idle_q, first_lookup, shadow_now, shadow_q, path_hit_q, shadow_path_hit, shadow_req,
      shadow_skip;
  logic demand_report, path_queue_push, path_queue_pop;
  logic [1:0] path_queue_valid_q, path_queue_valid_next;
  logic [1:0][ADDR_WIDTH-6:0] path_queue_q, path_queue_next;
  logic direct_shadow, direct_shadow_q, direct_get, direct_sent_q, f_direct_phase, load_request;
  // The update payload flops (update_addr_q, way_q, state_q, image_q and
  // update_mask_q) and grant_q (including q and tid) stay with the writer
  // through commit. The array consumes home_current, touch and NRU on the
  // write edge. Save the remaining actions there too. No endpoint can reach
  // U and change generation before its Done, and no head can move before pop.
  localparam bit Overlap = WRITE_OVERLAP && Multi && GRANT_LAUNCH;
  typedef struct packed {
    operation_t op;
    logic [EpBits-1:0] ep;
    logic [StoreIdxBits-1:0] head;
    logic [2:0] reader;
    logic store, twin, pop, release_wb, prefetch, answered;
  } retirement_t;
  retirement_t retiring, write_actions;
  logic update_done, update_complete, write_commit;
  logic overlap_window, overlap_grant, overlap_store, overlap_read;
  logic next_grant_q, next_store_q, next_read_q, next_lookup;
  logic [EpBits-1:0] next_grant_ep_q;
  logic read_lookup;
  always_comb begin
    write_actions.op = operation_q;
    write_actions.ep = operation_q == TwinOp ? twin_ep_q : grant_ep_q;
    write_actions.head = store_head_index;
    write_actions.reader = fill_read_slot;
    write_actions.store = selected_grant_store;
    write_actions.prefetch = grant_prefetch_q;
    write_actions.answered = grant_answered_q;
    write_actions.twin = grant_twin;
    write_actions.pop = operation_q == StoreOp || operation_q == TwinOp ||
        (operation_q == GrantOp && selected_grant_store);
    write_actions.release_wb = (operation_q == GrantOp && grant_ep_q == '0 && !grant_twin) ||
        (operation_q == TwinOp && twin_ep_q == '0);
  end
  if (Overlap) begin : gen_retirement
    always_ff @(posedge i_clk)
      if (active && array_update_phase && update_ready) retiring <= write_actions;
    // A clean maintenance visit skips Update altogether.
    assign update_complete = update_done || (operation_q == MaintOp && update_ready);
  end else begin : gen_serial_retirement
    assign retiring = write_actions;
    assign update_complete = update_ready;
  end
  assign write_commit = active && phase_q == UpdateWait && (Overlap ? update_done : update_ready);
  assign next_lookup = next_grant_q || next_read_q || next_store_q;
  assign read_lookup = (phase_q == Lookup && operation_q == ReadOp) || next_read_q;

  wire idle_grant_accept = grant_ready && !twin_owed;
  assign read_failure = idle_grant_accept && grant_read_failure;
  assign shadow_path_hit = path_hit_q || (s3_valid_q && path_hit && s3_slot_q == selected_read_q);
  // A shadow lookup answers nothing when the hit path or the tags hit.
  assign shadow_skip = shadow_q && (shadow_path_hit || array_hit);
  assign read_hit = active && ((phase_q == LookupWait && array_valid &&
      operation_q == ReadOp && selected_kind_q != ReadAMO && array_hit && !shadow_q) ||
      phase_q == LocalReadReady);
  assign read_miss = active && phase_q == LookupWait && array_valid &&
      operation_q == ReadOp && !(shadow_q && shadow_path_hit) &&
      (selected_kind_q == ReadAMO || !array_hit);
  // Endpoint 0's reads (LR, AMO, and loads with one endpoint) answer after
  // installation.
  assign grant_service = active && (phase_q == Lookup || phase_q == LookupWait) &&
      operation_q == GrantOp && grant_ep_q != '0 && !selected_grant_store && !grant_answered_q;
  assign grant_answer = grant_service && !grant_prefetch_q;
  // An attached load waits on its endpoint's current acquisition until
  // installation, so its sector is the grant's. LR waits keep their own
  // lookup after installation.
  for (genvar slot = 0; slot < 8; slot++) begin : gen_grant_attached
    assign grant_attached[slot] = Multi && rd_wait_q[slot] && !rd_wait_release_q[slot] &&
        rd_wait_ep_q[slot] == grant_ep_q && rd_kind_q[slot] == ReadLoad &&
        rd_valid_q[slot] && !rd_ready_q[slot];
    assign grant_answer_slots[slot] = (grant_service && grant_attached[slot]) ||
        (grant_answer && ld_read_q[grant_ep_q] == 3'(slot));
  end
  // Endpoint zero answers on completion. No later lookup can take this slot.
  always_ff @(posedge i_clk) begin
    if (i_rst) install_read_q <= 1'b0;
    else if (active && (phase_q == UpdateWait ? update_complete : update_ready))
      install_read_q <= array_update_phase && operation_q == GrantOp &&
          grant_ep_q == '0 && !selected_grant_store && !acquisition_sc_q;
  end
  assign install_read = active && update_complete && install_read_q;
  assign read_fill = grant_answer || install_read;

  // When the output register can accept and no buffered ready read waits,
  // bypass a stage-3 hit-path hit, fill answer or controller hit straight to
  // the output register and retire its slot directly in read_flags.
  logic rd_out_free, bypass_cand_path, bypass_cand_fill, bypass_cand_hit, bypass_cand_local,
      bypass_cand, bypass_path_s3, bypass_fill, bypass_hit, bypass_valid, grant_bypass_cand,
      grant_bypass, single_demand_grant, rd_all_owned;
  (* keep = "true" *) logic grant_bypass_ep_any, grant_bypass_ctx;
  (* keep = "true" *) logic [EpSlots-1:0] bypass_ep_win;
  logic [EpSlots-1:0] ep_bypass_ready, demand_grant_mask;
  logic [1:0] ep_grant_offset[EpSlots], grant_word_offset;
  logic [63:0] grant_word, bypass_data;
  logic [2:0] hit_read_slot, bypass_id_local, bypass_slot, bypass_id;
  logic [7:0] grant_bypass_clear;
  assign hit_read_slot = phase_q == LocalReadReady ? atomic_read_q : selected_read_q;
  assign rd_out_free = (!o_read_valid || i_read_ready) && !rd_response;
  assign bypass_cand_path = s3_valid_q && path_hit;
  assign bypass_cand_fill = !bypass_cand_path && read_fill;
  assign bypass_cand_hit = !bypass_cand_path && !bypass_cand_fill && read_hit;
  assign bypass_cand_local = bypass_cand_path || bypass_cand_fill || bypass_cand_hit;
  assign bypass_cand = bypass_cand_local || grant_bypass_cand;
  assign bypass_path_s3 = rd_out_free && bypass_cand_path;
  assign bypass_fill = rd_out_free && bypass_cand_fill;
  assign bypass_hit = rd_out_free && bypass_cand_hit;
  assign bypass_valid = rd_out_free && bypass_cand;
  assign bypass_id_local = bypass_cand_path ? s3_slot_q :
      bypass_cand_fill ? fill_read_slot : hit_read_slot;
  assign bypass_id = grant_bypass_cand ? bypass_slot : bypass_id_local;
  assign bypass_data = grant_bypass_cand ? grant_word : bypass_cand_path ? path_dword :
      bypass_cand_fill ? grant_q.data[64*rd_addr_q[fill_read_slot][4:3]+:64] :
      (phase_q == LocalReadReady ? image_q[64*atomic_addr_q[4:3]+:64] :
       array_data[64*rd_addr_q[selected_read_q][4:3]+:64]);
  coherence_read_flags read_flags (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
      .i_valid(rd_valid_q),
      .i_miss(rd_miss_q),
      .i_ready(rd_ready_q),
      .i_error(rd_error_q),
      .i_allocate_valid(i_read_valid),
      .i_allocate_id(i_read_id),
      .i_response_valid((!o_read_valid || i_read_ready) && (rd_response || bypass_cand_local)),
      .i_response_id(rd_response ? rd_result : bypass_id_local),
      .i_failure_valid(fail_clear_q),
      .i_failure_id(fail_clear_slot_q),
      .i_failure_error(fail_error_q),
      .i_hit_valid(read_hit && !bypass_hit),
      .i_hit_id(hit_read_slot),
      .i_fill_valid(read_fill && !bypass_fill),
      .i_fill_id(fill_read_slot),
      .i_answer_mask((grant_service ? grant_attached : 8'd0) | merge_hit_slots),
      .i_miss_valid(read_miss && !wait_attach),
      .i_path_valid(s4_valid_q),
      .i_path_id(s4_slot_q),
      .o_complete(rd_complete),
      .o_valid(rd_valid_next),
      .o_miss(rd_miss_next),
      .o_ready(rd_ready_next),
      .o_error(rd_error_next)
  );

  coherence_read_payload #(
      .WIDTH(ReadPayloadWidth)
  ) read_payload (
      .i_clk,
      .i_rst,
      .i_allocate(i_read_valid && !rd_valid_q[i_read_id]),
      .i_allocate_id(i_read_id),
      .i_payload({i_address, i_read_kind, i_read_size, i_read_tag}),
      .o_payload(rd_payload_flat),
      .o_stored_payload(rd_stored_payload_flat),
      .o_write_payload(rd_write_payload),
      .o_write_mask(rd_write_mask)
  );
  for (genvar slot = 0; slot < 8; slot++) begin : gen_unpack_read_payload
    // The buffered copy of the kind has one reader, the read-kind check below
    // (READ_KIND_PROOF), which compares rd_kind_q with it.
    assign {rd_addr_q[slot], rd_buffered_kind[slot], rd_size_q[slot], rd_tag_q[slot]} =
        rd_payload_flat[slot*ReadPayloadWidth+:ReadPayloadWidth];
    (* keep = "true" *) wire slot_open;
    assign slot_open = !rd_valid_q[slot] && i_read_id == 3'(slot);
    always_ff @(posedge i_clk) begin
      if (i_rst) rd_kind_q[slot] <= ReadLoad;
      else if (i_read_valid && slot_open) rd_kind_q[slot] <= i_read_kind;
    end
  end
`ifdef READ_KIND_PROOF
  logic f_kind_seen = 1'b0;
  logic [7:0] kind_exact;
  for (genvar slot = 0; slot < 8; slot++) begin : gen_kind_reference
    assign kind_exact[slot] = rd_kind_q[slot] == rd_buffered_kind[slot];
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) f_kind_seen <= 1'b1;
    if (f_kind_seen) p_read_kind_exact : assert (&kind_exact);
  end
`endif
  always_ff @(posedge i_clk)
    if (phase_q == Lookup || next_read_q) selected_kind_q <= rd_kind_q[selected_read_q];

  // Reset clears the controller at its flops. A fatal stop reaches the
  // controller through this flop, so no selection or capture enable starts at
  // the fatal logic. Both stop inputs stay set until reset, and a stop takes
  // effect on the cycle after it rises.
  always_ff @(posedge i_clk) begin
    if (i_rst) active <= 1'b1;
    else active <= !i_fatal_stop && !o_fatal;
  end
  assign probe_in = i_p;
  assign ack = i_wa;
  // Consecutive Modified hits can alternate between two sectors. No
  // probe, fill or eviction runs between a StoreOp and its continuation.
  // Remember the preceding hit only within that chain. On commit, the
  // successor is sealed as usual, including any simultaneous merge.
  logic store_prior_valid_q, store_reuse_q;
  logic [ADDR_WIDTH-1:5] store_prior_sector_q;
  logic [WayBits-1:0] store_prior_way_q, store_reuse_way_q;
  wire store_repeat = tail_addr[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5];
  wire store_return = store_prior_valid_q && tail_addr[ADDR_WIDTH-1:5] == store_prior_sector_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      store_prior_valid_q <= 1'b0;
      store_reuse_q <= 1'b0;
    end else begin
      if (phase_q == Idle || operation_q != StoreOp) store_prior_valid_q <= 1'b0;
      else if (store_pop) store_prior_valid_q <= store_continue;
      store_reuse_q <= store_pop && operation_q == StoreOp && store_continue &&
          !store_zero[store_next_index] && !store_twin[store_next_index] &&
          (store_repeat || store_return);
    end
    if (store_pop) begin
      store_prior_sector_q <= pending_addr_q[ADDR_WIDTH-1:5];
      store_prior_way_q <= way_q;
      store_reuse_way_q <= store_repeat ? way_q : store_prior_way_q;
    end
  end

  // The first scalar in a store record contributes a lookup decision. Each
  // combined scalar contributes a buffer hit, including during a tag event.
  // Retries, probes and maintenance do not contribute demand events.
  logic [7:0] perf_read_seen_q, perf_read_miss_q;
  logic [STORE_RECORDS-1:0] perf_store_seen_q;
  logic perf_lookup, perf_access, perf_hit, perf_sc, store_combined;
  logic [cache_perf_pkg::MissOutstandingBits-1:0] perf_outstanding;
  assign perf_lookup = (active && phase_q == LookupWait && array_valid &&
      ((operation_q == ReadOp && selected_kind_q != ReadAMO &&
        !perf_read_seen_q[selected_read_q] && !shadow_skip) ||
       (operation_q == StoreOp && !pending_miss_q && !perf_store_seen_q[store_head_index]) ||
       (operation_q == LookaheadOp && !perf_store_seen_q[store_selected_q]))) ||
      (local_decision && operation_q == ReadOp && !perf_read_seen_q[selected_read_q]);
  assign perf_sc = local_decision && operation_q == SCOp;
  assign perf_access = perf_lookup || perf_sc;
  assign perf_hit = (local_decision && local_hit_q && (perf_lookup || perf_sc)) ||
      (perf_lookup && phase_q == LookupWait && array_hit &&
       ((operation_q != StoreOp && operation_q != LookaheadOp) ||
        array_state == coherence_pkg::Modified));
  always_comb begin
    perf_outstanding = cache_perf_pkg::MissOutstandingBits'(
        pending_q && pending_miss_q && !store_acquired[store_head_index]);
    for (int record = 0; record < STORE_RECORDS; record++)
      perf_outstanding += cache_perf_pkg::MissOutstandingBits'(
          store_valid[record] && store_acquired[record]);
    for (int slot = 0; slot < 8; slot++)
      perf_outstanding += cache_perf_pkg::MissOutstandingBits'(
          rd_valid_q[slot] && !rd_ready_q[slot] && perf_read_miss_q[slot]);
    perf_outstanding += cache_perf_pkg::MissOutstandingBits'(
        atomic_q && atomic_sc_q && sc_home_q && !atomic_granted_q && !(request_live && done_q));
  end
  // A merged load counts as its own access: a hit when the lookup's row
  // answers it, a miss when it attaches. Each event is captured with its
  // slot's seen update. Allocation may then clear seen for another read;
  // the captured event belongs to the earlier read and is never masked again.
  // CPU recovery drains cache reads rather than cancelling their events.
  // Reset clears the capture and the owed counts together.
  logic [7:0] perf_merge_new, perf_merge_hit_new, perf_merge_miss_new;
  logic [7:0] perf_merge_hit_q, perf_merge_miss_q;
  logic [3:0] perf_owed_hit_q, perf_owed_miss_q, perf_merge_hits, perf_merge_misses;
  logic [3:0] perf_owed_under_q, perf_merge_under;
  cache_perf_pkg::cache_instance_perf_events_t perf_raw, perf_sample_q;
  logic perf_emit_hit, perf_emit_miss, perf_emit_under;
  assign perf_merge_new =
      (merge_hit_slots | merge_attach_slots | path_attach_slots) & ~perf_read_seen_q;
  assign perf_merge_hit_new = merge_hit_slots & ~perf_read_seen_q;
  assign perf_merge_miss_new = (merge_attach_slots | path_attach_slots) & ~perf_read_seen_q;
  always_comb begin
    perf_merge_hits = '0;
    perf_merge_misses = '0;
    for (int slot = 0; slot < 8; slot++) begin
      perf_merge_hits += 4'(perf_merge_hit_q[slot]);
      perf_merge_misses += 4'(perf_merge_miss_q[slot]);
    end
  end
  // The merge mask and outstanding count describe the same lookup. Track
  // the subset of owed hits resolved under a miss, even after it completes.
  // A lookup has priority over owed misses, then owed hits. Within hits,
  // drain the subset first. Each such pulse debits both counts.
  assign perf_merge_under = perf_sample_q.miss_outstanding != 0 ? perf_merge_hits : 4'd0;
  assign perf_emit_miss = !perf_sample_q.access && perf_owed_miss_q != 0;
  assign perf_emit_hit = !perf_sample_q.access && perf_owed_miss_q == 0 &&
      perf_owed_hit_q != 0;
  assign perf_emit_under = perf_emit_hit && perf_owed_under_q != 0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      perf_merge_hit_q <= '0;
      perf_merge_miss_q <= '0;
      perf_owed_hit_q <= '0;
      perf_owed_miss_q <= '0;
      perf_owed_under_q <= '0;
    end else begin
      perf_merge_hit_q <= perf_merge_hit_new;
      perf_merge_miss_q <= perf_merge_miss_new;
      perf_owed_hit_q <= perf_owed_hit_q + perf_merge_hits - 4'(perf_emit_hit);
      perf_owed_miss_q <= perf_owed_miss_q + perf_merge_misses - 4'(perf_emit_miss);
      perf_owed_under_q <= perf_owed_under_q + perf_merge_under - 4'(perf_emit_under);
    end
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      // Owed and captured arrivals are the unstaged recurrence one cycle
      // later: owed' = owed + captured - emitted. Its pre-debit bound remains
      // 15 for each class; arrivals being captured at this edge belong to
      // the next recurrence, not this sum.
      p_perf_owed_bound : assert (5'(perf_owed_hit_q) + 5'(perf_merge_hits) <= 5'd15 &&
          5'(perf_owed_miss_q) + 5'(perf_merge_misses) <= 5'd15 &&
          perf_owed_under_q <= perf_owed_hit_q);
    end
`endif
`endif
  // Allocation clears a slot's lookup history after its lookup update.
  for (genvar slot = 0; slot < 8; slot++) begin : gen_perf_read_flags
    wire lookup = perf_lookup && operation_q == ReadOp && selected_read_q == 3'(slot);
    (* keep = "true" *) logic [1:0] seen_choice, miss_choice;
    for (genvar allocated = 0; allocated < 2; allocated++) begin : gen_allocate_choice
      wire clear_slot = allocated != 0 && i_read_id == 3'(slot);
      assign seen_choice[allocated] = !clear_slot &&
          (perf_read_seen_q[slot] || lookup || perf_merge_new[slot]);
      assign miss_choice[allocated] = !clear_slot &&
          (lookup ? !perf_hit : perf_merge_new[slot] ?
           (merge_attach_slots[slot] || path_attach_slots[slot]) : perf_read_miss_q[slot]);
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        perf_read_seen_q[slot] <= 1'b0;
        perf_read_miss_q[slot] <= 1'b0;
      end else begin
        perf_read_seen_q[slot] <= seen_choice[i_read_valid];
        perf_read_miss_q[slot] <= miss_choice[i_read_valid];
      end
    end
  end
  // The selected head goes straight to its write without a retry.
  // A previous lookahead might already have counted its tag decision.
  wire perf_reuse = active && store_reuse_q && !perf_store_seen_q[store_head_index];
  always_comb begin
    perf_raw = '0;
    perf_raw.store_combined = store_combined;
    perf_raw.store_combined_under_miss = store_combined && perf_outstanding != 0;
    perf_raw.access = perf_access || perf_reuse;
    perf_raw.hit = perf_hit || perf_reuse;
    perf_raw.miss = perf_access && !perf_hit;
    perf_raw.miss_outstanding = perf_outstanding;
    perf_raw.hit_under_miss = (perf_hit || perf_reuse) && perf_outstanding != 0;
    perf_raw.path_hit = s3_valid_q && path_hit;
    perf_raw.path_hit_under_miss = s3_valid_q && path_hit && perf_outstanding != 0;
    perf_raw.writeback = active && phase_q == Freeze &&
          wb_freeze_ready[freeze_slot_q] && !freeze_maintenance_q;
    perf_raw.slot_full_stall = active && phase_q == LookupWait && array_valid &&
          (operation_q == StoreOp || operation_q == ReadOp) && !array_hit &&
          !(shadow_q && shadow_path_hit) &&
          (!Multi ? (request_live || !wb_free ||
           (operation_q == ReadOp && selected_kind_q != ReadAMO && atomic_q)) :
           operation_q == StoreOp ? (request_live || !ep0_wb_ok || store_same_line_q) :
           selected_kind_q == ReadLR ? (same_line || request_live || !ep0_wb_ok || load_block) :
           selected_kind_q == ReadAMO ? (any_live || !wb_free) :
           (!direct_sent_q && (same_line || !load_ep_free || load_block)));
    perf_raw.conflict_stall = active && phase_q == Idle &&
          !probe_valid_q && !probe_priority && !grant_valid && !atomic_write_q &&
          pending_q && pending_blocked;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      perf_store_seen_q <= '0;
      perf_sample_q <= '0;
    end else begin
      for (int slot = 0; slot < STORE_RECORDS; slot++)
        if (!store_valid[slot] || (store_pop && store_head_index == StoreIdxBits'(slot)))
          perf_store_seen_q[slot] <= 1'b0;
      if (perf_lookup && (operation_q == StoreOp || operation_q == LookaheadOp))
        perf_store_seen_q[store_selected_q] <= 1'b1;
      perf_sample_q <= perf_raw;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_perf_events <= '0;
    else begin
      o_perf_events <= perf_sample_q;
      o_perf_events.access <= perf_sample_q.access || perf_emit_hit || perf_emit_miss;
      o_perf_events.hit <= perf_sample_q.hit || perf_emit_hit;
      o_perf_events.miss <= perf_sample_q.miss || perf_emit_miss;
      o_perf_events.hit_under_miss <= perf_sample_q.hit_under_miss || perf_emit_under;
    end
  end
`ifdef FORMAL
`ifdef PERF_EVENT_PROOF
  // Compare the event stream and each pre-debit sum with the direct
  // serializer followed by one register. Inputs may be arbitrary events.
  cache_perf_pkg::cache_instance_perf_events_t perf_ref_q, perf_ref_delay_q;
  logic [3:0] perf_ref_hit_q, perf_ref_miss_q, perf_ref_add_hit, perf_ref_add_miss;
  logic [3:0] perf_ref_under_q, perf_ref_add_under;
  logic [4:0] perf_ref_hit_sum_q, perf_ref_miss_sum_q, perf_ref_under_sum_q;
  logic perf_ref_emit_hit, perf_ref_emit_miss;
  always_comb begin
    perf_ref_add_hit = '0;
    perf_ref_add_miss = '0;
    perf_ref_add_under = '0;
    for (int slot = 0; slot < 8; slot++) begin
      perf_ref_add_hit += 4'(perf_merge_hit_new[slot]);
      perf_ref_add_miss += 4'(perf_merge_miss_new[slot]);
      perf_ref_add_under += 4'(perf_merge_hit_new[slot] && perf_raw.miss_outstanding != 0);
    end
  end
  assign perf_ref_emit_miss = !perf_raw.access && perf_ref_miss_q != 0;
  assign perf_ref_emit_hit = !perf_raw.access && perf_ref_miss_q == 0 &&
      perf_ref_hit_q != 0;
  always_ff @(posedge i_clk) begin
    p_perf_retime_reset : assume (f_past_valid || i_rst);
    if (i_rst) begin
      perf_ref_q <= '0;
      perf_ref_delay_q <= '0;
      perf_ref_hit_q <= '0;
      perf_ref_miss_q <= '0;
      perf_ref_under_q <= '0;
      perf_ref_hit_sum_q <= '0;
      perf_ref_miss_sum_q <= '0;
      perf_ref_under_sum_q <= '0;
    end else begin
      perf_ref_q <= perf_raw;
      perf_ref_q.access <= perf_raw.access || perf_ref_emit_hit || perf_ref_emit_miss;
      perf_ref_q.hit <= perf_raw.hit || perf_ref_emit_hit;
      perf_ref_q.miss <= perf_raw.miss || perf_ref_emit_miss;
      perf_ref_q.hit_under_miss <= perf_raw.hit_under_miss ||
          (perf_ref_emit_hit && perf_ref_under_q != 0);
      perf_ref_delay_q <= perf_ref_q;
      perf_ref_hit_q <= perf_ref_hit_q + perf_ref_add_hit - 4'(perf_ref_emit_hit);
      perf_ref_miss_q <= perf_ref_miss_q + perf_ref_add_miss - 4'(perf_ref_emit_miss);
      perf_ref_under_q <= perf_ref_under_q + perf_ref_add_under -
          4'(perf_ref_emit_hit && perf_ref_under_q != 0);
      perf_ref_hit_sum_q <= 5'(perf_ref_hit_q) + 5'(perf_ref_add_hit);
      perf_ref_miss_sum_q <= 5'(perf_ref_miss_q) + 5'(perf_ref_add_miss);
      perf_ref_under_sum_q <= 5'(perf_ref_under_q) + 5'(perf_ref_add_under);
    end
    if (f_past_valid) begin
      p_perf_retime_events : assert (o_perf_events == perf_ref_delay_q);
      p_perf_retime_hit_bound : assert (5'(perf_owed_hit_q) + 5'(perf_merge_hits) ==
          perf_ref_hit_sum_q && 5'(perf_owed_under_q) + 5'(perf_merge_under) ==
          perf_ref_under_sum_q);
      p_perf_retime_miss_bound : assert (5'(perf_owed_miss_q) + 5'(perf_merge_misses) ==
          perf_ref_miss_sum_q);
      p_perf_retime_masks : assert ({perf_merge_hit_q, perf_merge_miss_q} ==
          $past(i_rst ? 16'd0 : {perf_merge_hit_new, perf_merge_miss_new}));
    end
  end
`endif
`endif
`ifdef FORMAL
  always @(posedge i_clk) begin
    if (f_past_valid) begin
      assert (o_perf_events.access == (o_perf_events.hit || o_perf_events.miss));
      assert (!(o_perf_events.hit && o_perf_events.miss));
      p_bounded_miss_outstanding :
      assert (o_perf_events.miss_outstanding <=
          cache_perf_pkg::MissOutstandingBits'(8 + STORE_RECORDS));
      if ($past(i_rst)) assert (o_perf_events == '0);
      if (o_perf_events.hit_under_miss) assert (o_perf_events.hit);
      // Only direct hits resolve in the cycle described by this occupancy sample.
      assert (o_perf_events.hit_under_miss == (o_perf_events.hit &&
          ($past(perf_emit_hit) ? $past(perf_owed_under_q) != 0 :
           o_perf_events.miss_outstanding != 0)));
      if (o_perf_events.store_combined_under_miss) begin
        assert (o_perf_events.store_combined);
        assert (o_perf_events.miss_outstanding != 0);
      end
      if (o_perf_events.path_hit_under_miss) begin
        assert (o_perf_events.path_hit);
        assert (o_perf_events.miss_outstanding != 0);
      end
    end
  end
  for (genvar slot = 0; slot < 8; slot++) begin : gen_read_flag_proof
    always @(posedge i_clk) begin
      if (f_past_valid) begin
        assert (perf_read_seen_q[slot] == $past(
            !i_rst && !(i_read_valid && i_read_id == 3'(slot)) &&
            (perf_read_seen_q[slot] || perf_merge_new[slot] ||
             (perf_lookup && operation_q == ReadOp && selected_read_q == 3'(slot)))));
        assert (perf_read_miss_q[slot] == $past(
            !i_rst && !(i_read_valid && i_read_id == 3'(slot)) &&
            ((perf_lookup && operation_q == ReadOp && selected_read_q == 3'(slot)) ?
             !perf_hit : perf_merge_new[slot] ?
             (merge_attach_slots[slot] || path_attach_slots[slot]) :
             perf_read_miss_q[slot])));
      end
    end
  end
`endif

  // Speculative ownership is confined to the highest load endpoints and
  // lasts through U. At least one load endpoint remains demand-only.
  localparam int unsigned PrefetchCount =
      MISSES >= 6 ? 4 : MISSES >= 4 ? 2 : MISSES == 3 ? 1 : 0;
  localparam int unsigned StreamCount = STREAM_COUNT;
  localparam int unsigned StreamBits = StreamCount > 1 ? $clog2(StreamCount) : 1;
  localparam bit StreamEnabled = STREAM_PREFETCH && PrefetchCount != 0;
  logic stream_valid, stream_confirmed, stream_replace, stream_consume;
  logic [StreamCount-1:0] stream_confirmed_vec, stream_hit_step_vec;
  logic [StreamBits-1:0] stream_id, stream_replace_id, hint_stream_q, lookup_stream_q;
  logic [ADDR_WIDTH-1:0] stream_addr, stream_frontier;
  logic [StreamCount-1:0][ADDR_WIDTH-1:0] stream_frontier_vec;
  logic [ADDR_WIDTH-1:0] hint_frontier, lookup_frontier;
  logic hint_valid_q, hint_checked_q, hint_eligible_q;
  logic [ADDR_WIDTH-1:0] hint_addr_q, prefetch_check_addr;
  logic prefetch_cancel, atomic_read_waiting, prefetch_busy;
  logic prefetch_conflict, hint_conflict, lookup_conflict, lookup_conflict_q;
  logic prefetch_accept, prefetch_acquire_ok, prefetch_ep_free;
  logic [MISSES+6+STORE_RECORDS:0] hint_conflicts, lookup_conflicts;
  logic hint_in_window, lookup_in_window_q;
`ifndef SYNTHESIS
  logic lookup_in_window;
`endif
  logic [EpBits-1:0] prefetch_ep_index;
  // The hint's residency check on the hit port (PREFETCH_PORT): the check in
  // its stages 2 and 3, and its result, which holds until the hint changes or
  // an array update writes the hint's set.
  localparam bit PrefetchPort = PREFETCH_PORT && StreamEnabled;
  logic hint_port_offer, hint_port_take, hint_port2_q, hint_port3_q;
  logic hint_known_q, hint_absent_q, hint_port_drop, hint_set_write;
  logic prefetch_fast;
  // LR and AMO reads waiting for completion, registered from allocation and
  // completion. A slot has no read to replace when it allocates. The flags
  // count LR and AMO reads only, so their completions leave out the hit
  // path's answers, which complete loads. A shadow lookup completes nothing,
  // as read_hit has it, whatever its slot holds by then.
  // A cycle completes at most one read by a hit and one by a fill, each in a
  // slot that registers name. The flags are computed without either, without
  // each and without both, and the late hit and fill events pick among them.
  logic amo_held, atomic_read_held;
  logic [7:0] held_amo, held_atomic, held_hit_slot, held_fill_slot;
  (* keep = "true" *) logic [3:0] amo_held_choice, atomic_read_held_choice;
  wire held_hit = active && ((phase_q == LookupWait && array_valid && operation_q == ReadOp &&
      selected_kind_q != ReadAMO && array_hit && !shadow_q) || phase_q == LocalReadReady);
  assign held_hit_slot = phase_q == LocalReadReady ? atomic_read_onehot_q : 8'd1 << selected_read_q;
  assign held_fill_slot = 8'd1 << fill_read_slot;
  always_comb begin
    for (int slot = 0; slot < 8; slot++) begin
      held_amo[slot] = rd_valid_q[slot] && !rd_ready_q[slot] &&
          !(fail_clear_q && fail_clear_slot_q == 3'(slot)) && rd_kind_q[slot] == ReadAMO;
      held_atomic[slot] = rd_valid_q[slot] && !rd_ready_q[slot] &&
          !(fail_clear_q && fail_clear_slot_q == 3'(slot)) && rd_kind_q[slot] != ReadLoad;
    end
  end
  // Indexed by {hit, fill}.
  assign amo_held_choice = {
    |(held_amo & ~held_hit_slot & ~held_fill_slot), |(held_amo & ~held_hit_slot),
    |(held_amo & ~held_fill_slot), |held_amo
  };
  assign atomic_read_held_choice = {
    |(held_atomic & ~held_hit_slot & ~held_fill_slot), |(held_atomic & ~held_hit_slot),
    |(held_atomic & ~held_fill_slot), |held_atomic
  };
  assign amo_held = amo_held_choice[{held_hit, read_fill}];
  assign atomic_read_held = atomic_read_held_choice[{held_hit, read_fill}];
  // Read validity, which settles last, selects each flag's outcome with or
  // without the allocated read.
  (* keep = "true" *) logic [1:0] amo_waiting_choice, atomic_read_waiting_choice;
  assign amo_waiting_choice = {amo_held || i_read_kind == ReadAMO, amo_held};
  assign atomic_read_waiting_choice = {
    atomic_read_held || i_read_kind != ReadLoad, atomic_read_held
  };
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      amo_waiting <= 1'b0;
      atomic_read_waiting <= 1'b0;
    end else begin
      amo_waiting <= amo_waiting_choice[i_read_valid];
      atomic_read_waiting <= atomic_read_waiting_choice[i_read_valid];
    end
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  logic amo_waiting_ref, atomic_read_waiting_ref;
  always_comb begin
    amo_waiting_ref = 1'b0;
    atomic_read_waiting_ref = 1'b0;
    for (int slot = 0; slot < 8; slot++) begin
      amo_waiting_ref |= rd_valid_q[slot] && !rd_ready_q[slot] && rd_kind_q[slot] == ReadAMO;
      atomic_read_waiting_ref |= rd_valid_q[slot] && !rd_ready_q[slot] &&
          rd_kind_q[slot] != ReadLoad;
    end
  end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      p_amo_waiting_exact : assert (amo_waiting == amo_waiting_ref);
      p_atomic_read_waiting_exact : assert (atomic_read_waiting == atomic_read_waiting_ref);
    end
`endif
`endif
  always_comb begin
    prefetch_ep_free = 1'b0;
    prefetch_ep_index = '0;
    for (int ep = 1; ep < MISSES; ep++)
      if (ep >= MISSES - PrefetchCount && !live[ep]) begin
        prefetch_ep_free = 1'b1;
        prefetch_ep_index = EpBits'(ep);
      end
  end
  assign prefetch_cancel = !StreamEnabled || !active || atomic_q || atomic_read_waiting ||
      i_sc_valid || maint_q || i_maint_valid;
  coherence_read_stream #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .STREAMS(StreamCount)
  ) read_stream (
      .i_clk,
      .i_rst,
      .i_cancel(prefetch_cancel),
      .i_demand_valid(demand_report),
      .i_demand_miss(!array_hit),
      .i_demand_addr(lookup_addr_q),
      .i_hit_valid(path_queue_valid_q[0]),
      .i_hit_addr({path_queue_q[0], 5'b0}),
      .i_consume(stream_consume),
      .o_valid(stream_valid),
      .o_addr(stream_addr),
      .o_stream_id(stream_id),
      .o_confirmed(stream_confirmed),
      .o_confirmed_vec(stream_confirmed_vec),
      .o_frontier(stream_frontier),
      .o_frontier_vec(stream_frontier_vec),
      .o_replace(stream_replace),
      .o_replace_id(stream_replace_id),
      .o_hit_step_vec(stream_hit_step_vec),
      .o_hit_step()
  );
  assign hint_frontier = StreamCount == 1 ? stream_frontier_vec[0] :
      stream_frontier_vec[hint_stream_q];
  assign lookup_frontier = StreamCount == 1 ? stream_frontier_vec[0] :
      stream_frontier_vec[lookup_stream_q];
  assign hint_in_window =
      (StreamCount == 1 ? stream_confirmed_vec[0] : stream_confirmed_vec[hint_stream_q]) &&
      hint_addr_q[ADDR_WIDTH-1:12] == hint_frontier[ADDR_WIDTH-1:12] &&
      hint_addr_q[11:5] > hint_frontier[11:5] &&
      {1'b0, hint_addr_q[11:5]} <= {1'b0, hint_frontier[11:5]} + 8'd8;
`ifndef SYNTHESIS
  assign lookup_in_window =
      (StreamCount == 1 ? stream_confirmed_vec[0] : stream_confirmed_vec[lookup_stream_q]) &&
      lookup_addr_q[ADDR_WIDTH-1:12] == lookup_frontier[ADDR_WIDTH-1:12] &&
      lookup_addr_q[11:5] > lookup_frontier[11:5] &&
      {1'b0, lookup_addr_q[11:5]} <= {1'b0, lookup_frontier[11:5]} + 8'd8;
`endif
  // Precompute the next-cycle window predicate for the active prefetch address
  // (hint_addr_q in Idle, lookup_addr_q thereafter) across both hit-advance
  // outcomes. Neither Idle nor PrefetchOp asserts demand_report, so the active
  // stream frontier advances only on its hit-step bit (by +1 sector, without
  // wrap) and lookup_in_window_q is exact in each PrefetchOp Lookup/LookupWait/Acquire.
  logic [StreamBits-1:0] win_stream;
  logic [ADDR_WIDTH-1:5] win_addr;
  logic [ADDR_WIDTH-1:0] win_frontier;
  logic [7:0] win_diff;
  logic win_confirmed, win_hit_step, win_page_ok, win_same, win_step;
  assign win_stream = (phase_q == Idle) ? hint_stream_q : lookup_stream_q;
  assign win_addr = (phase_q == Idle) ? hint_addr_q[ADDR_WIDTH-1:5] : lookup_addr_q[ADDR_WIDTH-1:5];
  assign win_frontier = StreamCount == 1 ? stream_frontier_vec[0] :
      stream_frontier_vec[win_stream];
  assign win_confirmed = StreamCount == 1 ? stream_confirmed_vec[0] :
      stream_confirmed_vec[win_stream];
  assign win_hit_step = StreamCount == 1 ? stream_hit_step_vec[0] :
      stream_hit_step_vec[win_stream];
  assign win_page_ok = win_confirmed &&
      win_addr[ADDR_WIDTH-1:12] == win_frontier[ADDR_WIDTH-1:12];
  assign win_diff = {1'b0, win_addr[11:5]} - {1'b0, win_frontier[11:5]};
  assign win_same = win_page_ok && win_diff >= 8'd1 && win_diff <= 8'd8;
  assign win_step = win_page_ok && win_diff >= 8'd2 && win_diff <= 8'd9;
  assign prefetch_busy = operation_q == PrefetchOp && phase_q != Idle;
  assign prefetch_check_addr = prefetch_busy ? lookup_addr_q : hint_addr_q;
  // The hint and selected lookup compare against live ownership independently.
  // Frozen dirty data excludes GetS even after its private tag is evicted.
  // A GetMZero endpoint still owns its upper sector after the twin
  // installation frees the store records. Keep both sectors in the live
  // endpoint comparisons even if a replacement evicts the installed twin.
  function automatic logic endpoint_matches(input int unsigned ep,
                                            input logic [ADDR_WIDTH-1:5] sector);
    coh_d_t held;
    logic [ADDR_WIDTH-1:5] owner;
    held = o_d[ep];
    owner = ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:5] : ld_line_q[ep];
    endpoint_matches = sector[ADDR_WIDTH-1:6] == owner[ADDR_WIDTH-1:6] &&
        (sector[5] == owner[5] ||
         (HOME_LINE_BYTES == 64 && held.opcode == coherence_pkg::GetMZero));
  endfunction

  assign hint_conflicts[0] = atomic_q || probe_valid_q || cut_phase_q != CutIdle;
  assign lookup_conflicts[0] = hint_conflicts[0];
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_prefetch_conflict
    assign hint_conflicts[ep+1] = live[ep] && endpoint_matches(ep, hint_addr_q[ADDR_WIDTH-1:5]);
    assign lookup_conflicts[ep+1] = live[ep] && endpoint_matches(ep, lookup_addr_q[ADDR_WIDTH-1:5]);
  end
  for (genvar slot = 0; slot < 2; slot++) begin : gen_prefetch_wb_conflict
    assign hint_conflicts[MISSES+1+slot] = wb_live[slot] &&
        wb_addr[slot][ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
    assign lookup_conflicts[MISSES+1+slot] = wb_live[slot] &&
        wb_addr[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  end
  assign hint_conflicts[MISSES+3] = pending_q &&
      pending_addr_q[ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
  assign lookup_conflicts[MISSES+3] = pending_q &&
      pending_addr_q[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  assign hint_conflicts[MISSES+4] = tail_q &&
      tail_addr[ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
  assign lookup_conflicts[MISSES+4] = tail_q &&
      tail_addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  assign hint_conflicts[MISSES+5] = i_p_valid &&
      probe_in.addr[ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
  assign lookup_conflicts[MISSES+5] = i_p_valid &&
      probe_in.addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  // Every store record's sector, and a cbo.zero twin that waits for its
  // record. Before GetMZero acquires, a look-ahead pair's upper record
  // can lie beyond the head and tail. A prefetch GetS of that sector
  // would be ordered after the GetMZero's U, and its GrantS would install the
  // L2's image over the stores that hit the Modified sector meanwhile.
  for (genvar slot = 0; slot < STORE_RECORDS; slot++) begin : gen_prefetch_record_conflict
    assign hint_conflicts[MISSES+6+slot] = store_valid[slot] &&
        store_addr[slot][ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
    assign lookup_conflicts[MISSES+6+slot] = store_valid[slot] &&
        store_addr[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  end
  assign hint_conflicts[MISSES+6+STORE_RECORDS] = store_twin_pending &&
      store_twin_addr[ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5];
  assign lookup_conflicts[MISSES+6+STORE_RECORDS] = store_twin_pending &&
      store_twin_addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  assign hint_conflict = |hint_conflicts;
  assign lookup_conflict = |lookup_conflicts;
  assign prefetch_conflict = prefetch_busy ? lookup_conflict : hint_conflict;
  // The controller reads the lookup's conflict comparison from a flop, and
  // any offered probe excludes the prefetch. Only this operation can start an
  // acquisition or a write-back while it runs, so the flop differs from the
  // comparison only for a store of the line that arrived a cycle earlier,
  // which orders like a store just after acceptance.
  // A PrefetchOp that leaves Idle straight for its decision cycle reads the
  // hint's comparison, made in Idle on the address Idle gives the lookup.
  always_ff @(posedge i_clk) begin
    lookup_conflict_q <= PrefetchPort && phase_q == Idle ? hint_conflict : lookup_conflict;
    if (i_rst || prefetch_cancel) lookup_in_window_q <= 1'b0;
    else lookup_in_window_q <= win_hit_step ? win_step : win_same;
  end
  // The detector replaces its stream only on a load lookup's report, which
  // arrives late from the array; the prefetch lookup, the hint's consumption
  // and the Idle decision never see one, so they leave the replacement out.
  assign prefetch_accept = !prefetch_cancel && lookup_in_window_q &&
      !lookup_conflict_q && !i_p_valid && !load_acquire_block;
  // The selected address and demand frontier stay fixed through Acquire.
  // Cancellation is checked on its acceptance edge.
  assign prefetch_acquire_ok = !prefetch_cancel && !lookup_conflict_q && !i_p_valid &&
      !load_acquire_block;
  assign stream_consume = !hint_valid_q && stream_valid && !prefetch_cancel;
  always_ff @(posedge i_clk) begin
    if (i_rst || prefetch_cancel ||
        (stream_replace &&
         (StreamCount == 1 ||
          (hint_valid_q ? stream_replace_id == hint_stream_q :
                          stream_replace_id == stream_id)))) begin
      hint_valid_q <= 1'b0;
      hint_checked_q <= 1'b0;
      hint_eligible_q <= 1'b0;
      hint_addr_q <= '0;
      hint_stream_q <= '0;
    end else begin
      if (stream_consume) begin
        hint_valid_q <= 1'b1;
        hint_addr_q <= stream_addr;
        hint_stream_q <= stream_id;
        hint_checked_q <= 1'b0;
      end
      if (hint_valid_q && !hint_checked_q && !prefetch_busy) begin
        hint_checked_q <= 1'b1;
        hint_eligible_q <= !hint_conflict;
      end
      if (hint_valid_q && (!hint_in_window ||
          (hint_checked_q && !hint_eligible_q) ||
          (prefetch_busy && lookup_addr_q == hint_addr_q))) hint_valid_q <= 1'b0;
      // Only the current hint can retire on its resident result. The result
      // remains registered until consumption replaces it with the next hint.
      if (PrefetchPort && hint_valid_q && hint_known_q && !hint_absent_q) hint_valid_q <= 1'b0;
    end
  end
  // The port reads the hint's set when no load is offered (the address select
  // is the stage-1 load flag, a flop). Only an array update writes tags, and
  // the port never reads a set on its write's edge, so a check whose set no
  // update has written since its read still holds. A new hint, a cancelled
  // stream or an update of its set discards the check and its result.
  assign hint_port_offer = PrefetchPort && active && hint_valid_q && !hint_known_q &&
      !hint_port2_q && !hint_port3_q && !path_req_q;
  assign hint_port_take = hint_port_offer && path_ready;
  assign hint_set_write = active && array_update_phase && update_ready &&
      update_addr_q[5+:SetBits] == hint_addr_q[5+:SetBits];
  assign hint_port_drop = prefetch_cancel || stream_replace || stream_consume || hint_set_write;
  always_ff @(posedge i_clk) begin
    if (i_rst || !PrefetchPort) begin
      hint_port2_q <= 1'b0;
      hint_port3_q <= 1'b0;
      hint_known_q <= 1'b0;
      hint_absent_q <= 1'b0;
    end else begin
      hint_port2_q <= hint_port_take && !hint_port_drop;
      hint_port3_q <= hint_port2_q && !hint_port_drop;
      if (hint_port3_q) begin
        hint_known_q <= 1'b1;
        hint_absent_q <= !path_hit;
      end
      if (hint_port_drop) hint_known_q <= 1'b0;
    end
  end
  // The PrefetchOp in its decision cycle without a lookup.
  assign prefetch_fast = PrefetchPort && phase_q == LookupWait && operation_q == PrefetchOp;

`ifndef SYNTHESIS
  logic prefetch_conflict_ref;
  logic [MISSES-1:0] prefetch_ep_zero;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_prefetch_ref_endpoint
    coh_d_t held;
    assign held = o_d[ep];
    assign prefetch_ep_zero[ep] = HOME_LINE_BYTES == 64 && held.opcode == coherence_pkg::GetMZero;
  end
  always_comb begin
    prefetch_conflict_ref = atomic_q || probe_valid_q || cut_phase_q != CutIdle;
    for (int ep = 0; ep < MISSES; ep++) begin
      prefetch_conflict_ref |= live[ep] && (prefetch_check_addr[ADDR_WIDTH-1:5] ==
          (ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:5] : ld_line_q[ep]) ||
          (prefetch_ep_zero[ep] && prefetch_check_addr[ADDR_WIDTH-1:6] ==
           (ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:6] : ld_line_q[ep][ADDR_WIDTH-6:1])));
    end
    for (int slot = 0; slot < 2; slot++)
      prefetch_conflict_ref |= wb_live[slot] &&
          wb_addr[slot][ADDR_WIDTH-1:5] == prefetch_check_addr[ADDR_WIDTH-1:5];
    prefetch_conflict_ref |= pending_q && pending_addr_q[ADDR_WIDTH-1:5] ==
        prefetch_check_addr[ADDR_WIDTH-1:5];
    prefetch_conflict_ref |= tail_q &&
        tail_addr[ADDR_WIDTH-1:5] == prefetch_check_addr[ADDR_WIDTH-1:5];
    prefetch_conflict_ref |= i_p_valid && probe_in.addr[ADDR_WIDTH-1:5] ==
        prefetch_check_addr[ADDR_WIDTH-1:5];
    for (int slot = 0; slot < STORE_RECORDS; slot++)
      prefetch_conflict_ref |= store_valid[slot] &&
          store_addr[slot][ADDR_WIDTH-1:5] == prefetch_check_addr[ADDR_WIDTH-1:5];
    prefetch_conflict_ref |= store_twin_pending &&
        store_twin_addr[ADDR_WIDTH-1:5] == prefetch_check_addr[ADDR_WIDTH-1:5];
  end
  // The records that hold the prefetch lookup's sector and are a twin or
  // acquired.
  logic [STORE_RECORDS-1:0] f_prefetch_record;
  always_comb
    for (int slot = 0; slot < STORE_RECORDS; slot++)
      f_prefetch_record[slot] = store_valid[slot] && (store_twin[slot] || store_acquired[slot]) &&
          store_addr[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && active) begin
      p_prefetch_conflict_split : assert (prefetch_conflict == prefetch_conflict_ref);
      if (hint_valid_q && !hint_checked_q && !prefetch_busy)
        p_prefetch_hint_conflict : assert (hint_conflict == prefetch_conflict_ref);
      if (operation_q == PrefetchOp &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire))
        p_bounded_lookup_in_window_q_exact : assert (lookup_in_window_q == lookup_in_window);
      if (phase_q == Acquire && operation_q == PrefetchOp) begin
        p_prefetch_acquire_pool : assert (StreamEnabled && acq_ep_q != 0 &&
            int'(acq_ep_q) >= MISSES - PrefetchCount && int'(acq_ep_q) < MISSES);
      end
      // Ownership, write-back and probe conflicts cannot begin during the
      // prefetch, so the registered comparison covers them on its acceptance.
      if (prefetch_busy && (phase_q == LookupWait || phase_q == Acquire) &&
          !lookup_conflict_q)
        p_prefetch_owner_conflict : assert (!(|lookup_conflicts[MISSES+2:0]));
      // A prefetch never acquires a sector that a twin or an acquired record
      // holds (a record that arrives after the lookup orders after the
      // prefetch, which its own acquisition then waits for).
      if (phase_q == Acquire && operation_q == PrefetchOp && prefetch_acquire_ok && acquire_ready)
        p_prefetch_not_record : assert (f_prefetch_record == '0);
    end
`endif

  // A demand installation with an attached reader gives an ordinary read
  // one turn before another load grant. Probes and atomics keep priority.
  always_comb begin
    grant_demand_waiter = 1'b0;
    for (int slot = 0; slot < 8; slot++)
      grant_demand_waiter |= rd_wait_q[slot] && !rd_wait_release_q[slot] &&
          rd_wait_ep_q[slot] == grant_ep_q;
  end
  // Bimodal insertion usually leaves a filled sector its set's next victim
  // until a hit moves it. Promote a fill with an attached read or another
  // uninstalled miss of the same set. With all ways eligible, the controller's
  // recorded history then protects that fill from the next victim selection.
  // A touch sampled on the same edge can change the array's next victim.
  // Start each installation with a clear flag on leaving Idle. The lookup
  // address and endpoint are then stable for at least two cycles before the
  // replacement write. Remember the promotion through Freeze and Update
  // even if the CPU has already reused the answered reader's slot and
  // cleared its wait bit.
  logic [EpSlots-1:0] set_ep;
  always_comb begin
    set_ep = '0;
    for (int ep = 0; ep < MISSES; ep++)
      set_ep[ep] = live[ep] && !installed_q[ep] && EpBits'(ep) != grant_ep_q &&
          lookup_addr_q[5+:SetBits] ==
          (ep == 0 ? acquisition_q.addr[5+:SetBits] : ld_line_q[ep][SetBits-1:0]);
  end
  always_ff @(posedge i_clk)
    grant_touch_q <= phase_q != Idle && !next_lookup &&
        (grant_touch_q || grant_demand_waiter || |set_ep);
  assign grant_read_hold = StreamEnabled && grant_read_turn_q &&
      grant_valid && !ep_grant_valid[0] && !local_turn_q;
  assign grant_read_yield = grant_read_hold && rd_candidate && !prefetch_cancel;
  assign load_acquire_block = StreamEnabled && grant_retry_q && grant_for_retry;
  always_ff @(posedge i_clk) begin
    if (i_rst || prefetch_cancel) grant_read_turn_q <= 1'b0;
    else begin
      if ((grant_valid && grant_ready) ||
          (active && phase_q == Idle && !probe_valid_q && !probe_priority && grant_read_hold) ||
          (active && phase_q == Lookup && operation_q == ReadOp)) grant_read_turn_q <= 1'b0;
      if (grant_install && retiring.ep != '0)
        grant_read_turn_q <= !retiring.prefetch && grant_demand_waiter;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) grant_retry_q <= 1'b0;
    else if (active && phase_q == Idle)
      grant_retry_q <= grant_read_yield && !probe_valid_q && !probe_priority;
  end

  // A grant answered on acceptance skips the later controller answer.
  always_ff @(posedge i_clk) begin
    if (i_rst) grant_answered_q <= 1'b0;
    else if (phase_q == Idle || next_lookup) grant_answered_q <= grant_bypass;
    else if (grant_service) grant_answered_q <= 1'b1;
  end

  assign maint_eligible = maint_q && !pending_q && !atomic_q && !any_live && wb_free;
  assign store_push = |i_write_mask && !atomic_q;
  assign store_pop = write_commit && retiring.pop;
  // The granted lower record's twin follows it in the buffer (the home grants
  // GrantMZero only to a GetMZero, which requires that twin: a cbo.zero
  // block's zero twin or a full pair's data twin), so a build with neither
  // has no twin to install.
  assign grant_twin = TwinLine && operation_q == GrantOp && selected_grant_store &&
      grant_q.opcode == coherence_pkg::GrantMZero && store_twin[store_next_index];
  assign store_seal = active && (overlap_store ||
      (phase_q == Idle && !probe_valid_q && !probe_priority &&
      ((grant_valid && grant_ready && grant_is_store) ||
       (!grant_valid && !atomic_write_q && store_head_ready))) ||
      (store_pop && operation_q == StoreOp && store_continue));
  assign store_acquire = active && phase_q == Acquire &&
      (operation_q == StoreOp || operation_q == LookaheadOp) && acquire_ready &&
      !ep0_credit_wait;
`ifdef SNAPSHOT_OWNER_PROOF
  logic [StoreIdxBits-1:0] f_store_next;
`endif
`ifdef GRANT_LINE_PROOF
  logic [STORE_RECORDS-1:0][31:0] f_gl_mask;
  logic f_gl_youngest_match;
`endif
  coherence_store_buffer #(
      .RECORDS(STORE_RECORDS),
      .ADDR_WIDTH(ADDR_WIDTH),
      .TAG_BITS(TAG_BITS),
      .EP_BITS(EpBits),
      .ZERO_LINE(ZERO_LINE),
      .FULL_LINE(FULL_LINE && HOME_LINE_BYTES == 64),
      .RVY(RVY)
  ) store_buffer (
      .i_clk,
      .i_rst,
      .i_push(store_push),
      .o_combined(store_combined),
      .i_addr(i_address),
      .i_data(i_write_data),
      .i_mask(i_write_mask),
      .i_zero(i_write_zero),
      .i_cap(i_write_cap),
      .i_data_hi(i_write_hi),
      .i_ctag(i_write_ctag),
      .i_tag(i_write_tag),
      .i_pop(store_pop),
      .i_seal(store_seal),
      .i_seal_index(store_pop ? store_next_index : store_head_index),
      .i_acquire(store_acquire),
      .i_acquire_index(store_selected_q),
      .i_acquire_ep(acq_ep_q),
      .i_acquire_pair(pair_acquire_q),
      .i_merge_claim(merge_claim),
      .i_head_miss(pending_q && pending_miss_q),
      .i_read_index(store_selected_q),
      .o_ready(store_credit),
      .o_done(store_ack),
      .o_count(store_count),
      .o_head(store_head_index),
      .o_next(store_next_alloc),
      .o_valid(store_valid),
      .o_sealed(store_sealed),
      .o_acquired(store_acquired),
      .o_addr(store_addr),
      .o_block_word_mask(store_word_mask),
      .o_head_data(store_head_data),
      .o_head_mask(store_head_mask),
      .o_read_mask(store_read_mask),
      .o_ctag(store_ctag),
      .o_head_tag(store_head_tag),
      .o_contributors(store_contributors),
      .o_ep(store_ep),
      .o_zero(store_zero),
      .o_twin(store_twin),
      .o_full(store_full),
      .o_upper(store_upper),
      .o_twin_pending(store_twin_pending),
      .o_twin_alloc(store_twin_alloc),
      .o_twin_index(store_twin_index),
`ifdef SNAPSHOT_OWNER_PROOF
      .o_f_next(f_store_next),
`endif
`ifdef GRANT_LINE_PROOF
      .o_f_mask(f_gl_mask),
      .o_f_youngest_match(f_gl_youngest_match),
`endif
      .o_twin_addr(store_twin_addr)
  );
  assign pending_q = store_count != 0;
  // The twin's victim takes a write-back slot that holds nothing: endpoint
  // 0's reserved slot when the twin is endpoint 0's, otherwise an unreserved one.
  always_comb begin
    twin_wb_ok = 1'b0;
    twin_wb_slot = 1'b0;
    for (int slot = 1; slot >= 0; slot--)
    if (!wb_live[slot] && (!(wb_reserved_q && reserved_wb_q == 1'(slot)) || twin_ep_q == '0)) begin
      twin_wb_ok = 1'b1;
      twin_wb_slot = 1'(slot);
    end
  end
  assign twin_ready = twin_owed && twin_wb_ok && !pending_blocked;
  assign tail_q = store_count > 1;
  assign store_next_index = store_head_index + StoreIdxBits'(1);
  // Head promotion and empty insertion capture the sector address directly.
  always_ff @(posedge i_clk) begin
    if (i_rst) pending_addr_q <= '0;
    else if (store_push && (store_count == 0 || (store_count == 1 && store_pop)))
      pending_addr_q <= {i_address[ADDR_WIDTH-1:5], 5'b0};
    else if (store_pop) pending_addr_q <= store_addr[store_next_index];
  end
`ifndef SYNTHESIS
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && pending_q)
      p_store_head_address : assert (pending_addr_q == store_addr[store_head_index]);
`endif
  assign pending_data_q = store_head_data;
  assign pending_mask_q = store_head_mask;
  assign pending_ctag_q = store_ctag[store_head_index];
  assign pending_tag = store_head_tag;
  assign tail_addr = store_addr[store_next_index];
  assign o_pending_store = pending_q;
  assign o_atomic_live = atomic_q;
  assign o_sc_write_pending = atomic_q && atomic_sc_q && atomic_granted_q && !atomic_written_q;
  // SQ launch readiness precedes its registered write by one cycle. The CPU
  // presents an atomic only after its committed stores drain, so no store
  // arrives beside SC acceptance or local atomic admission.
  assign o_store_ready = active && store_credit && !atomic_q && !maint_q && !i_maint_valid;
  assign o_twin_push = store_twin_alloc;
  assign o_twin_push_addr = store_twin_addr;
  assign o_write_inflight = store_ack || atomic_write_q;
  assign o_write_done = store_ack || atomic_done_q;
  assign o_block_word_mask = {store_word_mask[STORE_RECORDS-1:1],
                              atomic_q ? 8'hff : store_word_mask[0]};
  assign o_block_valid = atomic_q ? {{(STORE_RECORDS - 1) {1'b0}}, 1'b1} : store_valid;
  // Holder zero tracks store_addr[0] whenever no atomic owns it. Updating on
  // any push while record 0 is next and free matches coherence_store_buffer's
  // decoupled sector_q[0] write-enable without comparing the youngest sector.
  assign store_zero_alloc =
      store_next_alloc == '0 && store_count < StoreCountBits'(STORE_RECORDS);
  assign o_block_addr = {store_addr[STORE_RECORDS-1:1], block_zero_addr_q};
  // The cycles on which a record-0 allocation sets holder zero's address: no
  // atomic owns holder zero and no twin allocates record 0, or an atomic's
  // release (its U or LocalRelease) hands holder zero back to the buffer. An
  // accepted SC or an atomic's start takes holder zero instead. Only early
  // state enters here; the late push and combining terms apply last.
  assign block_zero_late = !(local_decision && operation_q != SCOp) &&
      ((active && phase_q == LocalRelease) || (!(i_sc_valid && o_sc_ready) &&
       ((i_u_valid && ep_u_ready[0] && atomic_q && !atomic_local_q) ||
        (!atomic_q && !(store_twin_alloc && store_twin_index == '0)))));
  // Gather window: open from a write that carries i_write_more until the next
  // write, or for three cycles without one.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      write_more_q <= 1'b0;
      gather_gap_q <= 4'd15;
    end else if (store_push) begin
      write_more_q <= i_write_more && !i_write_zero;
      gather_gap_q <= 4'd0;
    end else if (gather_gap_q != 4'd15) gather_gap_q <= gather_gap_q + 4'd1;
  end
  assign merge_claim = FULL_LINE && i_next_same;
  assign gather_open = FULL_LINE && write_more_q && gather_gap_q < 4'd3;
  assign pair_open = FULL_LINE && gather_gap_q < 4'd12;
  // Two consecutive full dwords at offsets 32 and 40 with combining
  // claims let Idle start the lower lookup while the upper finishes.
  // This predicts only the cadence. LookupWait checks the actual masks
  // and sibling conflicts before it can select GetMZero.
  assign upper_dword = store_push && !i_write_zero && &i_write_mask &&
      i_address[5] && i_next_same;
  always_ff @(posedge i_clk) begin
    upper_first_q <= !i_rst && upper_dword && i_address[4:3] == 2'b00;
    upper_burst_q <= !i_rst && upper_first_q && upper_dword && i_address[4:3] == 2'b01;
  end
  // A record may grow when it is the youngest, unsealed and not a zero
  // record; a full record grows no further, except that a full lower record
  // (64-byte home lines) waits for its upper record. A full lower record waits
  // for its growing youngest sibling unless Idle sees a burst. Each hold
  // needs the window, so it lasts only while the store queue keeps writing.
  always_comb
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      gather_grow[slot] = store_valid[slot] && !store_sealed[slot] && !store_zero[slot] &&
          !store_twin[slot] &&
          !(store_full[slot] && (HOME_LINE_BYTES == 32 || store_addr[slot][5]));
      gather_pair_wait[slot] = HOME_LINE_BYTES == 64 && store_valid[slot] && store_full[slot] &&
          !store_zero[slot] && !store_twin[slot] && !store_addr[slot][5] &&
          store_upper[(slot + 1) % STORE_RECORDS] &&
          !store_full[(slot + 1) % STORE_RECORDS] &&
          !store_sealed[(slot + 1) % STORE_RECORDS];
    end
  assign gather_hold_head =
      (gather_open && store_count == StoreCountBits'(1) && gather_grow[store_head_index]) ||
      (pair_open && !upper_burst_q && store_count == StoreCountBits'(2) &&
       gather_pair_wait[store_head_index]);
  assign gather_hold_next =
      (gather_open && store_count == StoreCountBits'(2) && gather_grow[store_next_index]) ||
      (pair_open && store_count == StoreCountBits'(3) && gather_pair_wait[store_next_index]);
  // A lower zero record that is the only record waits for its twin, which
  // allocates on the next cycle. A gathering head waits for its block. The
  // terms read directly from registers combine first; the gather hold,
  // endpoint 0's write-back credit and the head's write-back address
  // comparison (pending_blocked) apply in one final step.
  localparam int unsigned Borrowable = coherence_pkg::borrowed_store_limit(MISSES);
  localparam int unsigned MaxBorrowedStores =
      Borrowable < STORE_BORROW_LIMIT ? Borrowable : STORE_BORROW_LIMIT;
  logic [EpSlots-1:0] store_grant_head_next;
  logic [3:0] borrowed_kept;
  (* keep = "true" *) logic [1:0] borrowed_if_kept, borrowed_if_lent;
  logic borrowed_lend, borrowed_any_next, borrowed_full_next;
  logic borrowed_full_q, borrowed_any_q, borrowed_load_wait_q;
  logic ep0_store_conflict_q;
  logic rd_miss_waiting_next, rd_miss_waiting_q;
  logic head_store_borrow_ready, head_store_borrow;
  logic read_path_active, read_demand_candidate;
  (* keep = "true" *) logic store_head_ready_early;
  (* keep = "true" *) logic store_head_miss_free;
  assign head_store_borrow_ready = MaxBorrowedStores >= 2 && request_live && done_q &&
      load_ep_free && !borrowed_full_q && !load_block && !(look_read_turn_q && rd_miss_waiting_q) &&
      !store_same_line_q && !ep0_store_conflict_q;
  assign head_store_borrow = head_store_borrow_ready && ep0_wb_ok &&
      !load_acquire_block && !same_line;
  assign store_head_ready_early = pending_q && !look_priority_q &&
      !store_acquired[store_head_index] && !(store_read_turn_q && read_waiting_q) &&
      !(store_twin_pending && store_count == StoreCountBits'(1)) && !twin_owed;
  assign store_head_miss_free = !request_live && !store_same_line_q;
  assign store_head_ready = store_head_ready_early && !gather_hold_head &&
      (!pending_miss_q || ((store_head_miss_free || head_store_borrow_ready) && ep0_wb_ok)) &&
      !pending_blocked;
  // SC readiness from everything but the grant selection, which applies last.
  (* keep = "true" *) logic sc_ready_early;
  assign sc_ready_early = active && !atomic_q && !pending_q && !request_live &&
      !o_sc_result_valid && i_atomic_protected && phase_q == Idle &&
      !probe_valid_q && !probe_priority;
  assign o_sc_ready = sc_ready_early && !grant_valid;
  assign o_sc_write_tag = atomic_tag_q;
  assign local_ready = grant_valid || atomic_write_q || twin_ready ||
      (atomic_q && atomic_sc_q && !request_live && (!sc_home_q || (!any_live && wb_free))) ||
      store_head_ready || look_ready ||
      (rd_candidate && read_probe_count_q[1]) || maint_eligible ||
      (i_sc_valid && !atomic_q && !pending_q && !request_live &&
       !o_sc_result_valid && i_atomic_protected && !store_push);
  assign probe_priority = i_p_valid && !local_turn_q;
  assign o_p_ready = active && phase_q == Idle && !probe_valid_q && !o_r_valid && !local_turn_q;
  assign probe_capture = i_p_valid && o_p_ready;
  // In Idle, the direct address port requires an idle array and no token.
  // update_ready gives exactly that without a grant-dependent set compare.
  // In the filter's defer mode a snapshot or read launches from Lookup a
  // cycle later, unless the filter answered it (pf_fast_q).
  assign probe_launch = probe_capture && probe_in.opcode != coherence_pkg::CheckSC &&
      update_ready && !(pf_defer_q && pf_read_opcode);
  // A grant launches its lookup from Idle under the Idle priority that
  // accepts it, when it installs (no failure) and the array is ready.
  assign grant_launch = GRANT_LAUNCH && grant_valid && idle_grant_accept && !grant_failure &&
      update_ready;
  // Only Idle's launches request from Idle: a probe launch needs probe
  // priority, which excludes a grant launch, so the registered phase and the
  // probe priority select the address without the launch decisions.
  wire grant_window = Overlap && phase_q == UpdateWait && !update_done;
  logic [ADDR_WIDTH-1:0] prepared_grant_addr_q, prepared_read_addr_q;
  logic prepared_grant_q, prepared_read_q;
  logic [2:0] prepared_slot_q;
  wire [ADDR_WIDTH-1:0] direct_addr =
      (probe_priority || !GRANT_LAUNCH) ? probe_in.addr : grant.addr;
  wire [ADDR_WIDTH-1:0] registered_addr = grant_window ? prepared_grant_addr_q : lookup_addr_q;
  assign array_request_addr = phase_q == Idle ? direct_addr : registered_addr;
  // Both candidate request addresses are compared with the atomic's set, so
  // a probe launch selects a finished comparison.
  (* keep = "true" *) wire probe_atomic_set;
  assign probe_atomic_set =
      probe_in.addr[5+:SetBits] == atomic_addr_q[5+:SetBits];
  (* keep = "true" *) wire lookup_atomic_set;
  assign lookup_atomic_set =
      lookup_addr_q[5+:SetBits] == atomic_addr_q[5+:SetBits];
  assign probe_snapshot = probe_q.opcode == coherence_pkg::ProbeSnapshot;
  assign probe_dirty = array_hit && array_state == coherence_pkg::Modified &&
      !(probe_snapshot && array_home_current);
  assign probe_state = !array_hit || probe_q.opcode == coherence_pkg::ProbeInvalidate ?
      coherence_pkg::Invalid : probe_snapshot ? array_state : coherence_pkg::Shared;
  assign probe_tag_write = probe_snapshot ? probe_dirty && !probe_absorbed_q :
      array_hit && array_state != probe_state;
  assign victim_dirty = !array_hit && array_state == coherence_pkg::Modified && !array_home_current;
  (* keep = "true" *) wire grant_atomic_set;
  assign grant_atomic_set =
      grant.addr[5+:SetBits] == atomic_addr_q[5+:SetBits];
  assign probe_reply_eligible = probe_q.opcode != coherence_pkg::ProbeInvalidate ||
      cut_phase_q == CutDone;
  // Prepare the reply's set condition independently of the home's R readiness.
  // A new reply wins over acceptance of an old reply on the same edge.
  (* keep = "true" *) logic probe_reply_start;
  always_comb begin
    probe_reply_start = 1'b0;
    if (active) begin
      case (phase_q)
        LookupWait: if (array_valid && operation_q == ProbeOp) begin
          if (probe_tag_write) probe_reply_start = 1'b0;
          else if (probe_absorbed_q) probe_reply_start = 1'b0;
          else if (probe_reply_eligible) probe_reply_start = 1'b1;
        end
        Update: if (update_ready) begin
          if (operation_q != ProbeOp) probe_reply_start = 1'b0;
          else if (probe_absorbed_q) probe_reply_start = 1'b0;
          else if (probe_reply_eligible) probe_reply_start = 1'b1;
        end
        ProbeReply: if (probe_reply_eligible) probe_reply_start = 1'b1;
        default: ;
      endcase
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_r_valid <= 1'b0;
    else if (probe_reply_start || pf_take) o_r_valid <= 1'b1;
    else if (o_r_valid && i_r_ready) o_r_valid <= 1'b0;
  end
  // Prepare the offer and resident cut in parallel with the Idle decode.
  (* keep = "true" *) wire invalidate_eligible, invalidate_offer, cut_pending;
  assign invalidate_eligible = active && !probe_valid_q && !o_r_valid && !local_turn_q &&
      probe_in.opcode == coherence_pkg::ProbeInvalidate;
  assign invalidate_offer = i_p_valid && invalidate_eligible;
  assign cut_pending = cut_phase_q != CutIdle && cut_phase_q != CutDone;
  assign o_cut_hold = cut_pending || (phase_q == Idle && invalidate_offer);
  // W acceptance of the probed slot overrides its absorption claim.
  (* keep = "true" *) logic absorb_take;
  logic absorb_go;
  assign absorb_take = wb_absorb_offer[probe_put_q];
  assign absorb_go = absorb_take && !(wb_selected_q && wb_select_q == probe_put_q && i_w_ready);
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  if (sim_reset_seen_q && !i_rst) begin
    p_absorb_go_exact : assert (absorb_go == wb_absorb_ready[probe_put_q]);
    // The hold covers every invalidating capture and active cut.
    p_cut_hold_exact : assert (o_cut_hold ==
        ((i_p_valid && o_p_ready && probe_in.opcode == coherence_pkg::ProbeInvalidate) ||
         (cut_phase_q != CutIdle && cut_phase_q != CutDone)));
  end
`endif
  assign o_cut_address = probe_valid_q ? probe_q.addr : probe_in.addr;
  assign o_cut_capture_address = probe_in.addr;
  assign o_cut_admit_valid = active && (cut_phase_q == CutAdmit ||
      (probe_capture && probe_in.opcode == coherence_pkg::ProbeInvalidate));
  assign o_cut_inval_valid = active && cut_phase_q == CutInvalidate;
  always_ff @(posedge i_clk) begin
    if (i_rst) cut_phase_q <= CutIdle;
    else if (cut_phase_q == CutDone && o_r_valid && i_r_ready) cut_phase_q <= CutIdle;
    else if (active) begin
      case (cut_phase_q)
        CutIdle:
        if (i_p_valid && o_p_ready && probe_in.opcode == coherence_pkg::ProbeInvalidate)
          cut_phase_q <= CutAdmit;
        CutAdmit: if (i_cut_admit_ready) cut_phase_q <= i_cut_admit_clean ? CutDone : CutInvalidate;
        CutInvalidate: if (i_cut_inval_done) cut_phase_q <= CutWait;
        CutWait: cut_phase_q <= CutDone;
        CutDone: begin
        end
        default: cut_phase_q <= CutIdle;
      endcase
    end
  end
  assign o_r = reply_q;
  assign o_r_key = reply_key_q;
  assign grant_ready = active && phase_q == Idle && !probe_valid_q && !probe_priority &&
      !grant_read_hold;
  // An owed cbo.zero twin installs first. A grant waits in its endpoint
  // until the Idle selection has installed the twin.
  assign grant_accept = idle_grant_accept || overlap_grant;
  // Endpoint 0 is never held for a read's turn; its failure also waits for
  // an owed twin, as its handshake does.
  assign zero_grant_failed = active && phase_q == Idle && !probe_valid_q && !probe_priority &&
      !twin_owed && pick_onehot[0] && ep_fail[0] && !ep_store[0];
  // Data-class request identities 0 to 7 are legal.
  if (MISSES < 1 || MISSES > 8) begin : gen_invalid_misses
    initial $fatal(1, "coherence_l1d: MISSES must be 1 to 8");
  end
  assign request_live = live[0];
  // Every acquisition is a legal request, so an idle endpoint accepts it.
  assign acquire_ready = !live[acq_ep_q];
  // When all write-back slots are busy, a head store waits in Acquire for
  // WA so a look-ahead lookup cannot pass it. A probe, selectable grant or
  // waiting read ends the wait and the head looks up again once credit returns.
  // A free slot held for a load grant sends the head straight back to Idle.
  // Both the store and LR recheck credit at reservation. A load grant arriving
  // on an LR's lookup edge can claim the last free slot before Acquire.
  // That grant is selectable, so the LR returns to Idle and retries.
  // Home AMO and SC acquisitions already require the load endpoints to drain.
  assign store_credit_enter = !(wb_free && load_grant_waiting && |wb_live);
  assign ep0_credit_wait = active && phase_q == Acquire && acq_ep_q == '0 && !ep0_wb_ok &&
      (operation_q == StoreOp || (operation_q == ReadOp && selected_kind_q == ReadLR));
  assign ep0_credit_yield = i_p_valid || grant_valid || read_waiting_q;
  assign any_live = |live;
  assign o_g_ready = |ep_g_ready;
  assign o_u_ready = |ep_u_ready;
  assign ep_store = {ld_store_q[EpSlots-1:1], acquisition_store_q};
  assign ep_done_valid[0] = done_q;
  assign ep_done_status[0] = done_status_q;
  assign ep_write_done[0] = written_q;
`ifndef SYNTHESIS
  logic [EpSlots-1:0] request_payload_match, load_payload_held;
`endif
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_request
    coh_d_t endpoint_acquisition;
    if (ep == 0) begin : gen_atomic_payload
      assign endpoint_acquisition = acquisition;
    end else begin : gen_read_payload
      always_comb begin
        endpoint_acquisition = acquisition;
        if (operation_q != LookaheadOp && operation_q != StoreOp) begin
          endpoint_acquisition.opcode = coherence_pkg::GetS;
          endpoint_acquisition.mask = '0;
        end
      end
    end
`ifndef SYNTHESIS
    coh_d_t held_request;
    assign held_request = o_d[ep];
    assign request_payload_match[ep] = endpoint_acquisition == acquisition;
    assign load_payload_held[ep] = ep == 0 || !live[ep] ||
        ld_store_q[ep] || (held_request.opcode == coherence_pkg::GetS &&
        held_request.mask == 0);
`endif
    // Prepare the destination and stream guard before the store veto.
`ifdef FROST_XILINX_PRIMS
    (* keep = "true" *)
`endif
    wire target;
    assign target = acq_ep_q == EpBits'(ep) &&
        (!(StreamEnabled && ep >= MISSES - PrefetchCount) ||
         operation_q != PrefetchOp || prefetch_acquire_ok);
    assign ep_request_valid[ep] = target &&
        (ep == 0 ? active && phase_q == Acquire && !ep0_credit_wait : load_request);
    assign ep_grant_ready[ep] = grant_accept && pick_onehot[ep];
    if (ep > 0) begin : gen_load_done
      assign ep_done_valid[ep] = ld_done_q[ep];
      assign ep_done_status[ep] = ld_status_q[ep];
      assign ep_write_done[ep] = ld_store_q[ep] && ld_done_q[ep];
    end
    coh_g_t endpoint_grant;
    // Each endpoint already holds the request offset and read slot. Select its
    // dword offset and non-prefetch valid flag ahead of grant arbitration.
    if (ep == 0) begin : gen_no_grant_word
      assign ep_grant_offset[ep] = '0;
      assign ep_bypass_ready[ep] = 1'b0;
    end else begin : gen_grant_word
      coh_d_t held_demand;
      assign held_demand = o_d[ep];
      assign ep_grant_offset[ep] = held_demand.offset[4:3];
      assign ep_bypass_ready[ep] = !ep_store[ep] && !ld_prefetch_q[ep] && !ep_fail[ep] &&
          rd_valid_q[ld_read_q[ep]];
    end
    assign ep_grant[ep] = endpoint_grant;
    assign ep_fail[ep] = endpoint_grant.error || endpoint_grant.opcode == coherence_pkg::GrantFail;
    assign ep_fail_error[ep] = endpoint_grant.error;
`ifdef READ_OWNER_PROOF
    logic [6:0] f_endpoint_phase;
    assign f_ep_phase[ep] = f_endpoint_phase;
`endif
    coherence_request_endpoint #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .SOURCE(0),
        .PORT_CLASS(0),
        .SLOT(ep),
        .LOCAL_PHASE_UPDATES(StreamEnabled)
    ) request (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_epoch(1'b0),
        .i_request_valid(ep_request_valid[ep]),
        .o_request_ready(ep_request_ready[ep]),
        .i_request(endpoint_acquisition),
        .o_d_valid(o_d_valid[ep]),
        .i_d_ready(i_d_ready[ep]),
        .o_d(o_d[ep]),
        .i_g_valid(i_g_valid),
        .o_g_ready(ep_g_ready[ep]),
        .i_g(i_g),
        .o_grant_valid(ep_grant_valid[ep]),
        .i_grant_ready(ep_grant_ready[ep]),
        .o_grant(endpoint_grant),
        .i_done_valid(ep_done_valid[ep]),
        .o_done_ready(),
        .i_done_status(ep_done_status[ep]),
        .i_write_done(ep_write_done[ep]),
        .i_error_disposed(ep_done_status[ep] == coherence_pkg::Error),
        .o_c_valid(o_c_valid[ep]),
        .i_c_ready(i_c_ready[ep]),
        .o_c(o_c[ep]),
        .i_u_valid(i_u_valid),
        .o_u_ready(ep_u_ready[ep]),
        .i_u(i_u),
`ifdef READ_OWNER_PROOF
        .o_phase(f_endpoint_phase),
`endif
        .o_live(live[ep])
    );
  end
`ifndef SYNTHESIS
  logic [EpSlots-1:0] request_valid_ref, request_ready_ref;
  always_comb begin
    request_valid_ref = '0;
    request_ready_ref = '0;
    for (int ep = 0; ep < MISSES; ep++) begin
      request_valid_ref[ep] = active && (phase_q == Acquire || direct_get) &&
          acq_ep_q == EpBits'(ep) && (operation_q != PrefetchOp || prefetch_acquire_ok) &&
          (ep == 0 ? !ep0_credit_wait : !load_acquire_block);
      request_ready_ref[ep] = !live[ep] &&
          acquisition.q == {2'b00, 2'b00, 4'(ep), 1'b0} &&
          coherence_pkg::legal_q(acquisition.q) &&
          coherence_pkg::legal_opcode(acquisition.q, acquisition.opcode) &&
          acquisition.addr[4:0] == 0;
    end
  end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      p_request_ready_payload : assert (ep_request_ready == request_ready_ref);
      p_request_payload : assert ((ep_request_valid & ~request_payload_match) == 0);
      p_load_payload_held : assert (&load_payload_held);
      p_acquire_index : assert (int'(acq_ep_q) < MISSES);
      // A home atomic acquires only after the load endpoints drain, and they
      // stay idle while it owns endpoint 0. A local atomic excludes only its
      // sector, and an accepted SC can wait for the drain.
      p_atomic_no_load_endpoint : assert (!(atomic_q && !atomic_local_q &&
          (!atomic_sc_q || request_live || atomic_granted_q)) || !(|live[EpSlots-1:1]));
      if (active) begin
        p_request_admission : assert (ep_request_valid == request_valid_ref);
        if (phase_q == Acquire || direct_get) begin
          p_acquire_ready_exact : assert (ep_request_ready[acq_ep_q] == acquire_ready);
          if (acq_ep_q != 0) begin
            p_acquire_read_role : assert (!atomic_q &&
                ((operation_q == ReadOp && rd_valid_q[selected_read_q] &&
                  !rd_ready_q[selected_read_q] && rd_kind_q[selected_read_q] == ReadLoad) ||
                 operation_q == LookaheadOp || operation_q == StoreOp ||
                 (operation_q == PrefetchOp && StreamEnabled &&
                  int'(acq_ep_q) >= MISSES - PrefetchCount)));
            p_acquire_read_payload : assert (operation_q == LookaheadOp ||
                operation_q == StoreOp ||
                (acquisition.opcode == coherence_pkg::GetS && acquisition.mask == 0));
          end
          if (!((acq_ep_q != 0 && load_acquire_block) ||
              (operation_q == PrefetchOp && !prefetch_acquire_ok) || ep0_credit_wait))
            p_acquire_request_valid : assert (ep_request_valid[acq_ep_q]);
        end
      end
    end
`endif
  // A nonzero endpoint installs only with a free WB slot for a modified
  // victim. Endpoint 0 reserves its slot from acquisition through installation.
  for (genvar ep = MISSES; ep < EpSlots; ep++) begin : gen_unused_endpoint
`ifndef SYNTHESIS
    assign request_payload_match[ep] = 1'b1;
    assign load_payload_held[ep] = 1'b1;
`endif
    assign live[ep] = 1'b0;
    assign ep_request_ready[ep] = 1'b0;
    assign ep_request_valid[ep] = 1'b0;
    assign ep_grant_valid[ep] = 1'b0;
    assign ep_grant_ready[ep] = 1'b0;
    assign ep_grant[ep] = '0;
    assign ep_grant_offset[ep] = '0;
    assign ep_bypass_ready[ep] = 1'b0;
    assign ep_fail[ep] = 1'b0;
    assign ep_fail_error[ep] = 1'b0;
    assign ep_g_ready[ep] = 1'b0;
    assign ep_u_ready[ep] = 1'b0;
    assign ep_done_valid[ep] = 1'b0;
    assign ep_done_status[ep] = coherence_pkg::Consumed;
    assign ep_write_done[ep] = ld_store_q[ep] && ld_done_q[ep];
  end
  // Endpoint kind is stable throughout Grant. Nonzero loads need free credit.
  assign load_grant_waiting = Multi && |(ep_grant_valid[EpSlots-1:1] & ~ep_store[EpSlots-1:1]);
  // Eligibility precedes priority. A held younger store grant cannot block
  // the head's lookup or a load grant that can install.
  // The owner mask follows a pop and includes an accepted acquisition.
  assign store_grant_index = store_pop ? store_next_index : store_head_index;
  always_comb begin
    for (int ep = 0; ep < EpSlots; ep++)
      store_grant_head_next[ep] = store_valid[store_grant_index] &&
          store_acquired[store_grant_index] && store_ep[store_grant_index] == EpBits'(ep);
    if (store_acquire && store_selected_q == store_grant_index)
      store_grant_head_next = EpSlots'(1) << acq_ep_q;
  end
  // Follow the endpoint Grant flops and the next head together. A G entering
  // on a pop counts for the new head. An accepted grant leaves its endpoint.
  wire [EpSlots-1:0] grant_arriving = ep_g_ready & {EpSlots{i_g_valid}};
  wire [EpSlots-1:0] grant_pending = (ep_grant_valid & ~ep_grant_ready) | grant_arriving;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      store_grant_head_q <= '0;
      store_grant_head_waiting <= 1'b0;
    end else begin
      store_grant_head_q <= store_grant_head_next;
      store_grant_head_waiting <= |(grant_pending & ep_store & store_grant_head_next);
    end
  end
`ifndef SYNTHESIS
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst)
      p_store_grant_head_exact : assert (store_grant_head_q ==
          ((pending_q && store_acquired[store_head_index]) ?
           (EpSlots'(1) << store_ep[store_head_index]) : '0) &&
          store_grant_head_waiting == (|(ep_grant_valid & ep_store & store_grant_head_q)));
`endif
  // The demand turn sees arrivals, attachments and returned credit on the
  // edge that makes them available. Lookup admission still uses current credit.
  wire load_attaching = wait_attach && wait_attach_live && selected_kind_q == ReadLoad;
  wire release_reservation = (grant_install || twin_install) && retiring.release_wb;
  wire load_grant_credit = wb_free || (i_wa_valid && o_wa_ready && !ack.error) ||
      (release_reservation && !wb_live[reserved_wb_q]);
  always_comb begin
    load_grant_eligible = 1'b0;
    demand_load_grant_eligible = 1'b0;
    for (int ep = 0; ep < EpSlots; ep++)
      if (!ep_store[ep]) begin
        load_grant_eligible |= ep_grant_valid[ep] && (ep == 0 ? wb_reserved_q : wb_free);
        if (!ld_prefetch_q[ep] || ld_pf_attached_q[ep] || (load_attaching && same_line_q[ep]))
          demand_load_grant_eligible |= (ep_grant_valid[ep] || grant_arriving[ep]) &&
              (ep == 0 ? wb_reserved_q : load_grant_credit);
      end
  end
  // Once the head is eligible, neither a lower speculative endpoint nor a
  // second demand can pass it. Only registered flags feed each local offer.
  (* keep = "true" *) logic store_grant_open;
  // Retry and store continuation only need to know whether a grant can
  // install. Prepare both outcomes of the store turn before the shared
  // packet selection. When stores are closed only load grants qualify.
  // When open a waiting head masks nonzero loads, but never endpoint zero.
  (* keep = "true" *) wire grant_if_open;
  wire nonzero_store_offer = |(ep_grant_valid[EpSlots-1:1] & ep_store[EpSlots-1:1] &
      store_grant_head_q[EpSlots-1:1]);
  assign grant_if_open = (wb_reserved_q && ep_grant_valid[0] &&
      (!ep_store[0] || store_grant_head_q[0])) ||
      (wb_free && (nonzero_store_offer || (load_grant_waiting && !store_grant_head_waiting)));
  assign grant_for_retry = store_grant_open ? grant_if_open : load_grant_eligible;
  always_comb begin
    for (int ep = 0; ep < EpSlots; ep++) begin
      grant_offer[ep] = ep_grant_valid[ep];
      if (ep_store[ep])
        grant_offer[ep] &= store_grant_head_q[ep] && store_grant_open;
      else if (ep != 0)
        grant_offer[ep] &= !(store_grant_head_waiting && store_grant_open);
    end
  end
  coherence_grant_select #(
      .SLOTS(EpSlots)
  ) grant_select (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
      .i_offer(grant_offer),
      .i_failure(ep_read_fail),
      .i_owner_store(ep_store),
      .i_grant_failure(ep_fail),
      .i_grant_error(ep_fail_error),
      .i_zero_credit(wb_reserved_q),
      .i_other_credit(wb_free),
      .o_valid(grant_valid),
      .o_index(grant_pick),
      .o_onehot(pick_onehot),
      .o_other_first(grant_other_first),
      .o_failure(grant_read_failure),
      .o_owner_store(grant_is_store),
      .o_grant_failure(grant_failure),
      .o_grant_error(grant_error)
  );
  // While the read selector's pick is a load in hit-path stage 1 or stage 2,
  // that pick does not assert read demand for the store turn (even if another
  // read waits) so hitting loads answer on the hit path without stalling stores.
  assign read_path_active = (path_req_q && path_id_q == rd_pick) ||
      (s2_valid_q && s2_slot_q == rd_pick);
  assign read_demand_candidate = rd_candidate && !read_path_active;
  assign read_service_waiting = read_demand_candidate || load_grant_eligible;
  // The payload selection leaves out write-back credit: a selection without
  // credit is no selection, and its payload goes unread.
  coh_g_t grant_other;
  always_comb begin
    grant_other = '0;
    for (int ep = 1; ep < EpSlots; ep++)
      grant_other |= ep_grant[ep] & {(ADDR_WIDTH + coherence_pkg::ChGBits) {grant_other_first[ep]}};
    grant = pick_onehot[0] ? ep_grant[0] : grant_other;
  end
  // Answer an ordinary-load grant on acceptance when every valid read has an
  // endpoint owner and no other demand grant is queued. Use the same
  // nonzero priority as the grant packet, before credit qualification.
  assign demand_grant_mask = ep_grant_valid & ~ep_store & ~ld_prefetch_q;
  assign single_demand_grant = (demand_grant_mask & (demand_grant_mask - EpSlots'(1))) == '0;
  assign rd_all_owned = (rd_valid_q & ~rd_owned_q) == '0;
  always_comb begin
    bypass_ep_win = '0;
    bypass_slot = '0;
    grant_word_offset = '0;
    for (int ep = 1; ep < MISSES; ep++) begin
      bypass_ep_win[ep] = grant_other_first[ep] && ep_bypass_ready[ep];
      if (bypass_ep_win[ep]) begin
        bypass_slot |= ld_read_q[ep];
        grant_word_offset |= ep_grant_offset[ep];
      end
    end
  end
  assign grant_word = grant_other.data[64*grant_word_offset+:64];
  assign grant_bypass_ep_any = |bypass_ep_win;
  // Only Idle bypasses. An overlapped grant answers once in LookupWait.
  assign grant_bypass_ctx = Multi && idle_grant_accept && wb_free &&
      !(grant_offer[0] && wb_reserved_q) && rd_all_owned &&
      single_demand_grant && !rd_response && !bypass_cand_path;
  assign grant_bypass_cand = grant_bypass_ctx && grant_bypass_ep_any;
  assign grant_bypass = rd_out_free && grant_bypass_cand;
  assign grant_bypass_clear = grant_bypass ? (8'd1 << bypass_slot) : 8'd0;
  assign selected_grant_store = grant_store_q;
`ifndef SYNTHESIS
  // A load, LR, atomic or prefetch grant never installs over a Modified
  // sector: its data would replace bytes that only this L1D holds.
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && active && phase_q == LookupWait && array_valid &&
        operation_q == GrantOp && !selected_grant_store && array_hit)
`ifdef GRANT_CHECK_EP
      if (grant_ep_q == EpBits'(`GRANT_CHECK_EP))
`endif
`ifdef GRANT_CHECK_PENDING
      if (pending_q == 1'(`GRANT_CHECK_PENDING))
`endif
      p_grant_keeps_modified : assert (array_state != coherence_pkg::Modified);
`ifndef FORMAL
  // A prefetch acquires only a sector that is absent, and its endpoint holds
  // the sector until its grant installs (with PREFETCH_PORT, from the hit
  // port's check).
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && active && phase_q == LookupWait && array_valid &&
        operation_q == GrantOp && grant_prefetch_q)
      p_prefetch_grant_absent : assert (!array_hit);
`endif
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      if (grant_valid) begin
        p_grant_mux_exact : assert (grant == ep_grant[grant_pick]);
        p_grant_failure_exact : assert (grant_failure ==
            (grant.error || grant.opcode == coherence_pkg::GrantFail));
        p_grant_error_exact : assert (grant_error == grant.error);
      end
      p_grant_owner_exact : assert (grant_is_store == ep_store[grant_pick]);
      p_block_zero_exact : assert (block_zero_addr_q ==
          (atomic_q ? atomic_addr_q : store_addr[0]));
    end
`endif
  always_comb begin
    for (int ep = 0; ep < EpSlots; ep++) begin
      ep_read_fail[ep] = ep_fail[ep] && !ep_store[ep] && !ld_prefetch_q[ep] &&
          (ep != 0 || !acquisition_sc_q);
    end
    failure_read_slot = '0;
    for (int ep = 0; ep < EpSlots; ep++)
    if (pick_onehot[ep]) failure_read_slot |= ep == 0 ? acquisition_read_q : ld_read_q[ep];
  end
  assign fill_read_slot = grant_ep_q == '0 ? acquisition_read_q : ld_read_q[grant_ep_q];
  // Load endpoints. A miss on a line some live endpoint holds waits for that
  // endpoint: for its installation if it has not installed, otherwise for its
  // release. Load acquisitions pause for an AMO, SC or maintenance operation.
  // Home atomics and maintenance require every endpoint to drain.
  always_comb begin
    load_ep_index = '0;
    for (int ep = MISSES - 1; ep >= 1; ep--) if (!live[ep]) load_ep_index = EpBits'(ep);
    same_line_ep = '0;
    for (int ep = 0; ep < MISSES; ep++) if (same_line_q[ep]) same_line_ep = EpBits'(ep);
    for (int slot = 0; slot < 8; slot++) begin
      rd_miss_retry[slot] = rd_atomic_retry_q[slot] || (retry_credit[0] && (Multi ?
          rd_kind_q[slot] == ReadLoad : !(rd_kind_q[slot] == ReadAMO && rd_local_retry_q[slot])));
    end
  end
  // Load retries read their credit directly. LR and AMO retries read a flop
  // per slot, and their lookups recheck the credit before they acquire.
  always_ff @(posedge i_clk) begin
    for (int slot = 0; slot < 8; slot++) begin
      if (i_rst) rd_atomic_retry_q[slot] <= 1'b0;
      else if (rd_kind_q[slot] == ReadAMO && rd_local_retry_q[slot])
        rd_atomic_retry_q[slot] <= !request_live && !pending_q;
      else if (!Multi || rd_kind_q[slot] == ReadLoad) rd_atomic_retry_q[slot] <= 1'b0;
      else if (rd_kind_q[slot] == ReadLR) rd_atomic_retry_q[slot] <= retry_credit[1];
      else rd_atomic_retry_q[slot] <= retry_credit[2];
    end
  end
  logic [3*MISSES-1:0] read_owner_slots;
  assign read_owner_slots[0+:3] = acquisition_read_q;
  for (genvar ep = 1; ep < MISSES; ep++) begin : gen_read_owner_slot
    assign read_owner_slots[3*ep+:3] = ld_read_q[ep];
  end
  // Read ownership registers from its events, so read selection does not
  // start at the endpoints. A read owns its slot from acquisition: through U
  // on endpoint 0, and through installation or failure on the others.
  always_comb begin
    rd_owner_set = '0;
    rd_owner_clear = '0;
    if (ep_request_valid[acq_ep_q] && acquire_ready && operation_q == ReadOp &&
        (acq_ep_q != '0 || !(atomic_q && atomic_sc_q)))
      rd_owner_set[selected_read_q] = 1'b1;
    if (i_u_valid && ep_u_ready[0] && !ep_store[0] && !acquisition_sc_q)
      rd_owner_clear[acquisition_read_q] = 1'b1;
    if (fail_owner_q) rd_owner_clear[fail_clear_slot_q] = 1'b1;
    for (int ep = 1; ep < MISSES; ep++)
    if (grant_install && retiring.ep == EpBits'(ep) &&
        (Overlap ? !retiring.store && !retiring.prefetch : !ep_store[ep] && !ld_prefetch_q[ep]))
      rd_owner_clear[Overlap ? retiring.reader : ld_read_q[ep]] = 1'b1;
  end
  // A failed read on a nonzero endpoint clears a cycle later, on the edge its
  // ready flag sets.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rd_owned_q <= '0;
      fail_owner_q <= 1'b0;
    end else begin
      rd_owned_q <= (rd_owned_q & ~rd_owner_clear) | rd_owner_set;
      fail_owner_q <= read_failure && !pick_onehot[0];
    end
  end
`ifndef SYNTHESIS
  coherence_read_owners #(
      .SLOTS(MISSES)
  ) read_owners (
      .i_clk(i_clk),
      .i_live(live[MISSES-1:0]),
      .i_store(ep_store[MISSES-1:0] | ld_prefetch_q[MISSES-1:0]),
      .i_installed(installed_q[MISSES-1:0]),
      .i_zero_sc(acquisition_sc_q),
      .i_read_slot(read_owner_slots),
      .o_owned(rd_ep_owned)
  );
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) p_read_owned_exact : assert (rd_owned_q ==
        (rd_ep_owned | (fail_owner_q ? 8'd1 << fail_clear_slot_q : 8'd0)));
`endif
  // A local AMO owns its read slot until it releases its sector.
  assign rd_owned = rd_owned_q |
      ((atomic_q && atomic_local_q && !atomic_sc_q) ? atomic_read_onehot_q : 8'd0);
  assign same_line = Multi && (|same_line_q || direct_sent_q);
  // Endpoint events that a waiting read and the free-endpoint flag follow: U
  // ends an acquisition, and installation or a failed grant installs it. A
  // failed grant ends waits a cycle later, from a flop, so the waits do not
  // read the grant selection.
  assign twin_install = write_commit && retiring.op == TwinOp;
  assign grant_install = write_commit && retiring.op == GrantOp;
  always_comb begin
    ep_release = '0;
    ep_failed = '0;
    ep_install = '0;
    ep_wait_install = '0;
    ep_accept = '0;
    for (int ep = 0; ep < MISSES; ep++) begin
      ep_release[ep] = i_u_valid && ep_u_ready[ep];
      ep_failed[ep] = ep_grant_ready[ep] && ep_fail[ep] && !ep_store[ep];
      ep_install[ep] = ep_failed[ep] || (grant_install && retiring.ep == EpBits'(ep));
      ep_wait_install[ep] = ep_failed_q[ep] || (grant_install && retiring.ep == EpBits'(ep));
      ep_accept[ep] = ep_request_valid[ep] && !live[ep];
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) ep_failed_q <= '0;
    else ep_failed_q <= ep_failed;
  end
  // The flag follows the endpoints' events, so read selection and the load
  // credit do not start at the endpoints.
  always_comb begin
    load_ep_free_next = 1'b0;
    for (int ep = 1; ep < MISSES; ep++)
    if (ep_release[ep] || !(live[ep] || ep_accept[ep])) load_ep_free_next = 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) load_ep_free <= Multi;
    else load_ep_free <= load_ep_free_next;
  end
  // Track borrowed store endpoints from their events so look-ahead and head
  // borrowing read registered flags rather than scanning endpoint state.
  // Each lent endpoint can pin one home fill. The home has a separate
  // fill for the head store. Once one borrowed store is live, load
  // misses come ahead of look-ahead: a load miss does not yield its allocation
  // to look-ahead (borrowed_any_q), and look-ahead does not start while
  // borrowed_load_wait_q is set. That flag follows the read slots a cycle late:
  // it sets in the second cycle of a load miss's wait for an endpoint, so
  // look-ahead can still start in the first, and it clears a cycle after the
  // wait ends. Otherwise a loop that loads each sector before it stores to it
  // keeps its load misses ahead of its own store stream. Store streams without
  // load misses lend up to MaxBorrowedStores endpoints. A cycle lends at most one
  // idle endpoint, so the request selects between two prepared results.
  always_comb begin
    borrowed_kept = '0;
    borrowed_lend = 1'b0;
    for (int ep = 1; ep < MISSES; ep++) begin
      borrowed_kept = borrowed_kept + 4'(live[ep] && ld_store_q[ep] && !ep_release[ep]);
      borrowed_lend |= acq_ep_q == EpBits'(ep) && !live[ep] &&
          (operation_q == LookaheadOp || operation_q == StoreOp);
    end
    borrowed_if_kept = {borrowed_kept != 0, int'(borrowed_kept) >= int'(MaxBorrowedStores)};
    borrowed_if_lent = !borrowed_lend ? borrowed_if_kept :
        {1'b1, int'(borrowed_kept) + 1 >= int'(MaxBorrowedStores)};
    {borrowed_any_next, borrowed_full_next} = load_request ? borrowed_if_lent : borrowed_if_kept;
    rd_miss_waiting_next = 1'b0;
    if (MaxBorrowedStores >= 2) begin
      for (int slot = 0; slot < 8; slot++)
        if (rd_valid_q[slot] && !rd_ready_q[slot] && rd_miss_q[slot] &&
            !rd_owned_q[slot] && rd_kind_q[slot] == ReadLoad)
          rd_miss_waiting_next = 1'b1;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      borrowed_full_q <= (MaxBorrowedStores == 0);
      borrowed_any_q <= 1'b0;
      borrowed_load_wait_q <= 1'b0;
      rd_miss_waiting_q <= 1'b0;
    end else begin
      borrowed_full_q <= borrowed_full_next;
      borrowed_any_q <= MaxBorrowedStores >= 2 && borrowed_any_next;
      borrowed_load_wait_q <= rd_miss_waiting_next && borrowed_any_next;
      rd_miss_waiting_q <= rd_miss_waiting_next;
    end
  end
  // A successor's tag response is strictly after commit. A hit-port
  // attachment can coincide with commit, but only to a pre-grant endpoint.
  // An installing generation wins over a new wait, and allocation clears
  // all waits of the old slot below.
  always_comb begin
    wait_attach_live = 1'b0;
    for (int ep = 0; ep < MISSES; ep++)
      wait_attach_live |= same_line_q[ep] && live[ep] && !ep_release[ep] &&
          !(Overlap && ep_wait_install[ep]);
  end
  // A load grant waits only for a WB slot. Endpoint 0 does not take the last
  // free slot from it, so stores and LR cannot keep a load grant waiting.
  coherence_miss_credit #(
      .SLOTS(MISSES)
  ) miss_credit (
      .i_clk(i_clk),
      .i_load_grant_waiting(load_grant_waiting),
      .i_wb_live(wb_live),
      .i_wb_free(wb_free),
      .i_request_live(request_live),
      .i_any_live(any_live),
      .i_load_ep_free(load_ep_free),
      .i_atomic(atomic_q),
      .i_drain(drain_q),
      .o_zero_wb_ok(ep0_wb_ok),
      .o_retry(retry_credit)
  );
  assign load_block = Multi && (atomic_q || drain_q);
  assign wait_attach = read_miss && !direct_sent_q && selected_kind_q != ReadAMO && same_line;
  // A wait lasts while its endpoint is live, and until installation for a
  // read that attached before it. rd_wait_q holds that from the endpoint's
  // events. Read validity selects between the allocation and hold/update
  // outcomes.
  for (genvar slot = 0; slot < 8; slot++) begin : gen_read_wait_flags
    (* keep = "true" *) logic [1:0] wait_choice;
    wire wait_ended = ep_release[rd_wait_ep_q[slot]] ||
        (ep_wait_install[rd_wait_ep_q[slot]] && !rd_wait_release_q[slot]);
    for (genvar allocated = 0; allocated < 2; allocated++) begin : gen_allocate_choice
      wire clear_slot = allocated != 0 && i_read_id == 3'(slot);
      assign wait_choice[allocated] = Multi ? !clear_slot &&
          ((rd_wait_q[slot] && !wait_ended) || merge_attach_slots[slot] ||
           path_attach_slots[slot] ||
           (wait_attach && wait_attach_live && selected_read_q == 3'(slot))) : rd_wait_q[slot];
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) rd_wait_q[slot] <= 1'b0;
      else rd_wait_q[slot] <= wait_choice[i_read_valid];
    end
  end
  assign rd_waiting = rd_wait_q;
`ifndef SYNTHESIS
`ifndef FORMAL
  // The state each flag follows: a read waits from its attachment while its
  // endpoint is live, and until installation if it attached before it, or a
  // cycle past a failed grant. The control BMCs cannot afford these checks, so
  // they run in simulation.
  logic [7:0] rd_wait_ref_q, rd_wait_ref;
  logic load_ep_free_ref;
  always_comb begin
    load_ep_free_ref = 1'b0;
    for (int ep = 1; ep < MISSES; ep++) load_ep_free_ref |= !live[ep];
    for (int slot = 0; slot < 8; slot++)
    rd_wait_ref[slot] = Multi && rd_wait_ref_q[slot] && live[rd_wait_ep_q[slot]] &&
        !(installed_q[rd_wait_ep_q[slot]] && !ep_failed_q[rd_wait_ep_q[slot]] &&
          !rd_wait_release_q[slot]);
  end
  always_ff @(posedge i_clk) begin
    for (int slot = 0; slot < 8; slot++)
    if (i_rst) rd_wait_ref_q[slot] <= 1'b0;
    else rd_wait_ref_q[slot] <= !(i_read_valid && i_read_id == 3'(slot)) &&
        (rd_wait_ref[slot] || path_attach_slots[slot] ||
         (acquire_merge_attach && merge_slot[slot]) ||
         (Multi && wait_attach && (selected_read_q == 3'(slot) ||
          (wait_attach_live && selected_kind_q == ReadLoad && !merge_blocked_q &&
           merge_slot[slot]))));
    if (sim_reset_seen_q && !i_rst) begin
      p_read_wait_exact : assert (rd_wait_q == rd_wait_ref);
      p_load_ep_free_exact : assert (load_ep_free == load_ep_free_ref);
    end
  end
`endif
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ld_done_q <= '0;
      ld_store_q <= '0;
      ld_prefetch_q <= '0;
      ld_granted_q <= '0;
      ld_pf_attached_q <= '0;
      drain_q <= 1'b0;
      installed_q <= '0;
      same_line_q <= '0;
      store_same_line_q <= 1'b0;
      ep0_store_conflict_q <= 1'b0;
      rd_wait_release_q <= '0;
      for (int ep = 0; ep < EpSlots; ep++) begin
        ld_line_q[ep] <= '0;
        ld_read_q[ep] <= '0;
        ld_status_q[ep] <= coherence_pkg::Consumed;
      end
      for (int slot = 0; slot < 8; slot++) rd_wait_ep_q[slot] <= '0;
    end else if (Multi) begin
      store_same_line_q <= 1'b0;
      ep0_store_conflict_q <= live[0] &&
          (endpoint_matches(0, pending_addr_q[ADDR_WIDTH-1:5]) ||
           (ep_store[0] && (HomeSets == 1 ||
            l2_set(acquisition_q.addr) == l2_set(pending_addr_q)) &&
            acquisition_q.addr[ADDR_WIDTH-1:HomeOffset] !=
            pending_addr_q[ADDR_WIDTH-1:HomeOffset]));
      drain_q <= amo_waiting || i_sc_valid || maint_q;
      for (int ep = 0; ep < MISSES; ep++) begin
        same_line_q[ep] <= live[ep] && endpoint_matches(ep, lookup_addr_q[ADDR_WIDTH-1:5]);
        if (ep > 0 && live[ep] && (endpoint_matches(ep, pending_addr_q[ADDR_WIDTH-1:5]) ||
            (ep_store[ep] && (HomeSets == 1 ||
             l2_set({ld_line_q[ep], 5'b0}) == l2_set(pending_addr_q)) &&
             ld_line_q[ep][ADDR_WIDTH-6:HomeOffset-5] != pending_addr_q[ADDR_WIDTH-1:HomeOffset])))
          store_same_line_q <= 1'b1;
        if (ep_request_valid[ep] && !live[ep]) begin
          installed_q[ep] <= 1'b0;
          ld_granted_q[ep] <= 1'b0;
          ld_pf_attached_q[ep] <= 1'b0;
          if (ep > 0) begin
            ld_prefetch_q[ep] <= StreamEnabled && operation_q == PrefetchOp;
            ld_line_q[ep] <= lookup_addr_q[ADDR_WIDTH-1:5];
            // A speculative acceptance leaves an unrelated read slot here;
            // every use of ld_read_q tests ld_prefetch_q.
            ld_read_q[ep] <= selected_read_q;
            ld_done_q[ep] <= 1'b0;
            ld_store_q[ep] <= operation_q == LookaheadOp || operation_q == StoreOp;
            ld_status_q[ep] <= coherence_pkg::Consumed;
          end
        end
        if (ep_grant_ready[ep]) ld_granted_q[ep] <= 1'b1;
        if (load_attaching && same_line_q[ep])
          ld_pf_attached_q[ep] <= 1'b1;
        if (ep_install[ep]) installed_q[ep] <= 1'b1;
        if (ep_failed[ep] && ep > 0) begin
          ld_done_q[ep] <= 1'b1;
          ld_status_q[ep] <= ep_fail_error[ep] ? coherence_pkg::Error : coherence_pkg::Consumed;
        end
        if (((grant_install && !retiring.twin) || twin_install) &&
            retiring.ep == EpBits'(ep) && ep > 0) ld_done_q[ep] <= 1'b1;
      end
      // A merged load takes the attachment of the lookup it joins. A slot's
      // endpoint and release flag matter only while it waits.
      for (int slot = 0; slot < 8; slot++) begin
        if (wait_attach && (selected_read_q == 3'(slot) ||
            (selected_kind_q == ReadLoad && merge_slot[slot]))) begin
          rd_wait_ep_q[slot] <= same_line_ep;
          rd_wait_release_q[slot] <= installed_q[same_line_ep];
        end else if (acquire_merge_attach && merge_slot[slot]) begin
          rd_wait_ep_q[slot] <= acq_ep_q;
          rd_wait_release_q[slot] <= 1'b0;
        end else if (path_attach_slots[slot]) begin
          rd_wait_ep_q[slot] <= path_attach_ep;
          rd_wait_release_q[slot] <= 1'b0;
        end
      end
    end
  end
`ifndef SYNTHESIS
  // The answer flag remembers an acceptance-edge bypass when the grant
  // leaves Idle. Other ordinary loads answer in Lookup or LookupWait.
  logic lookup_seen_q, launch_seen_q, grant_bypassed_q;
  always_ff @(posedge i_clk) begin
    lookup_seen_q <= phase_q != Idle && !next_lookup;
    grant_bypassed_q <= !i_rst && grant_bypass;
    if (sim_reset_seen_q && !i_rst && Multi && (phase_q == Lookup || phase_q == LookupWait) &&
        !lookup_seen_q && operation_q == GrantOp)
      p_grant_answer_fresh : assert (grant_answered_q == grant_bypassed_q);
    if (sim_reset_seen_q && !i_rst && grant_launch)
      p_bounded_grant_launch_idle : assert (active && phase_q == Idle && grant_ready &&
          grant_accept && !probe_launch && !probe_capture && !probe_priority && !probe_valid_q &&
          !twin_owed && !grant_read_hold && !grant_failure && !o_sc_ready);
    // The Idle launch and an accepted successor's handoff both enter
    // LookupWait with the new owner and its own answer state.
    launch_seen_q <= !i_rst && (grant_launch || (active && next_grant_q));
    if (sim_reset_seen_q && !i_rst && launch_seen_q)
      p_bounded_grant_launch_next : assert (phase_q == LookupWait && operation_q == GrantOp);
    // A grant's replaced way is never the way a granted atomic holds in the
    // grant's set, whether the grant launched from Idle or looked up later.
    if (sim_reset_seen_q && !i_rst && active && phase_q == LookupWait && array_valid &&
        (operation_q == GrantOp || operation_q == TwinOp) && atomic_q && atomic_granted_q &&
        !array_hit && array_addr[5+:SetBits] == atomic_addr_q[5+:SetBits])
      p_bounded_grant_victim_spares_atomic : assert (array_way != atomic_way_q);
  end
`ifndef FORMAL
  // Endpoints whose current acquisition has answered its read. A load endpoint
  // answers the ordinary load it acquired for, once per acquisition; its
  // installation completes no read. The control BMCs cannot afford these
  // checks, so they run in simulation.
  logic [EpSlots-1:0] answered_q;
  always_ff @(posedge i_clk) begin
    for (int ep = 0; ep < EpSlots; ep++)
      if (i_rst || (ep_request_valid[ep] && ep_request_ready[ep])) answered_q[ep] <= 1'b0;
      else if ((grant_service && grant_ep_q == EpBits'(ep)) ||
          (grant_bypass && grant_pick == EpBits'(ep))) answered_q[ep] <= 1'b1;
    if (sim_reset_seen_q && !i_rst && Multi) begin
      if ((phase_q == Lookup || phase_q == LookupWait) && operation_q == GrantOp &&
          grant_ep_q != '0)
        p_grant_answer_flag : assert (grant_answered_q == answered_q[grant_ep_q]);
      if (grant_service) p_grant_service_once : assert (!answered_q[grant_ep_q]);
      if (grant_answer) begin
        p_grant_answer_once : assert (!answered_q[grant_ep_q]);
        p_grant_answer_read : assert (live[grant_ep_q] && !ld_prefetch_q[grant_ep_q] &&
            rd_valid_q[ld_read_q[grant_ep_q]] && !rd_ready_q[ld_read_q[grant_ep_q]] &&
            rd_kind_q[ld_read_q[grant_ep_q]] == ReadLoad);
      end
      // A speculative grant answers only attached loads, and the grant's
      // sector is its endpoint's line.
      for (int slot = 0; slot < 8; slot++)
        if (grant_answer_slots[slot])
          p_grant_answer_slot : assert (!(ld_prefetch_q[grant_ep_q] && !grant_attached[slot]) &&
              grant_q.addr[ADDR_WIDTH-1:5] == ld_line_q[grant_ep_q]);
    end
    // Read selection and the hit path's block check see only the valid
    // store records, not a cbo.zero twin still waiting for a record. While a
    // twin waits, no load or LR of either sector of its 64-byte block arrives
    // on the request port or enters the hit path: the store queue holds
    // younger reads of the block until o_write_done at twin allocation. Read
    // selection itself is not checked: the L1D has no read cancel, so a load
    // flushed from the load queue stays live here until answered and can be
    // re-selected as a lookup of the block while a younger cbo.zero's twin
    // waits.
    if (sim_reset_seen_q && !i_rst && active && store_twin_pending) begin
      if (i_read_valid && i_read_kind != ReadAMO)
        p_zero_pending_twin_no_read_req :
        assert (i_address[ADDR_WIDTH-1:6] != store_twin_addr[ADDR_WIDTH-1:6]);
      if (path_take)
        p_zero_pending_twin_no_path :
        assert (path_addr_q[ADDR_WIDTH-1:6] != store_twin_addr[ADDR_WIDTH-1:6]);
    end
  end
`endif
  // Live endpoints hold distinct lines. Home atomics drain load endpoints.
  // Local atomics exclude only their sector and endpoint 0, while holding
  // service through installation. The unbounded stream proof defines
  // STREAM_UNBOUNDED_PROOF to leave out the checks it does not close; the
  // stream BMCs check them to their depth.
`ifndef STREAM_UNBOUNDED_PROOF
  logic f_ep_distinct_ok;
  always_comb begin
    f_ep_distinct_ok = 1'b1;
    for (int ep = 0; ep < MISSES; ep++)
    for (int other = 0; other < MISSES; other++)
    if (ep < other && live[ep] && live[other])
      f_ep_distinct_ok &=
          ((ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:5] : ld_line_q[ep]) != ld_line_q[other]);
  end
`endif
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && Multi) begin
`ifndef STREAM_UNBOUNDED_PROOF
      p_bounded_ep_distinct : assert (f_ep_distinct_ok);
`endif
      for (int ep = 0; ep < MISSES; ep++) begin
        if (live[ep] && ld_prefetch_q[ep]) begin
          assert (StreamEnabled && ep >= MISSES - PrefetchCount && ep != 0);
          assert (!ep_read_fail[ep]);
        end
        if (ep_request_valid[ep] && operation_q == PrefetchOp) begin
          assert (acquisition.opcode == coherence_pkg::GetS &&
              acquisition.size == 3 && acquisition.offset == 0 && acquisition.mask == 0);
`ifndef STREAM_UNBOUNDED_PROOF
          assert (lookup_in_window && !prefetch_cancel && !lookup_conflict_q && !i_p_valid);
`endif
          assert (ep >= MISSES - PrefetchCount && ep != 0);
        end
      end
      if (grant_prefetch_q) p_prefetch_fill_isolation : assert (!read_fill);
      // Grant service reads ld_read_q only through the captured flag, which
      // matches the live endpoint's own flag.
      if (operation_q == GrantOp && phase_q != Idle && grant_ep_q != '0)
        p_grant_prefetch_flag : assert (live[grant_ep_q] &&
            grant_prefetch_q == ld_prefetch_q[grant_ep_q]);
      if (read_failure && grant_pick != '0)
        p_failure_read_demand : assert (!ld_prefetch_q[grant_pick]);
      if (operation_q == PrefetchOp) p_prefetch_lookup_isolation : assert (!read_hit && !read_miss);
      if (active && phase_q == Acquire && operation_q == PrefetchOp) begin
        p_prefetch_acquire_guard : assert (prefetch_acquire_ok ==
            (!prefetch_cancel && !lookup_conflict_q && !i_p_valid && !load_acquire_block));
        if (!prefetch_cancel)
          p_bounded_prefetch_acquire_window : assert (lookup_in_window && !stream_replace);
      end
      if (grant_read_hold) assert (!grant_ready && !read_failure && !ep_grant_valid[0]);
      if (grant_read_yield) begin
        assert (!grant_ready && !read_failure && !ep_grant_valid[0]);
        assert (!prefetch_cancel && !local_turn_q);
      end
      if (load_acquire_block) assert (ep_request_valid[EpSlots-1:1] == 0);
`ifndef STREAM_UNBOUNDED_PROOF
      if (atomic_q && atomic_granted_q)
        for (int ep = 1; ep < MISSES; ep++)
        if (atomic_local_q) assert (!live[ep] || ld_line_q[ep] != atomic_addr_q[ADDR_WIDTH-1:5]);
        else assert (!live[ep]);
`endif
      if (grant_accept && grant_valid && grant_pick != '0) assert (wb_free);
      if (active && phase_q == LookupWait && array_valid && operation_q == GrantOp &&
          grant_ep_q != '0 && !array_hit && array_state == coherence_pkg::Modified)
        p_bounded_wb_free_lookup : assert (wb_free);
    end
`endif
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    if (sim_reset_seen_q && !i_rst && grant_valid) begin
`else
  always @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && grant_valid) begin
`endif
      assert (pick_onehot == EpSlots'(1) << grant_pick);
      assert (failure_read_slot == (grant_pick == '0 ? acquisition_read_q : ld_read_q[grant_pick]));
    end
`endif

  for (genvar slot = 0; slot < 2; slot++) begin : gen_put
    coh_w_t put_message;
    assign put_message   = wb[slot];
    assign wb_addr[slot] = put_message.addr;
    coherence_put_endpoint #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .HART(0),
        .SLOT(slot)
    ) put (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_epoch(1'b0),
        .i_freeze_valid(active && phase_q == Freeze && freeze_slot_q == 1'(slot)),
        .o_freeze_ready(wb_freeze_ready[slot]),
        .i_freeze(freeze),
        .o_w_valid(wb_valid[slot]),
        .i_w_ready(wb_ready[slot]),
        .o_w(wb[slot]),
        .i_absorb_valid(active && phase_q == ProbeAbsorb && probe_put_q == 1'(slot)),
        .o_absorb_ready(wb_absorb_ready[slot]),
        .o_absorb_offer(wb_absorb_offer[slot]),
        .i_absorb_tid(probe_q.tid),
        .i_absorb_addr(probe_q.addr),
        .i_absorb_epoch(probe_q.epoch),
        .o_absorbed(wb_absorbed[slot]),
        .i_wa_valid(i_wa_valid),
        .o_wa_ready(wb_wa_ready[slot]),
        .i_wa(i_wa),
        .o_cancel_valid(),
        .o_live(wb_live[slot]),
        .o_fatal(wb_fatal[slot])
    );
    assign wb_ready[slot] = wb_selected_q && wb_select_q == 1'(slot) && i_w_ready;
  end
  assign o_w_valid = active && wb_selected_q && wb_valid[wb_select_q] &&
      !(WITHDRAW_ABSORBED_W && wb_absorbed[wb_select_q]);
  assign o_w = wb[wb_select_q];
`ifndef SYNTHESIS
`ifdef FORMAL
`ifdef PUT_SELECT_PROOF
`define FROST_L1D_PUT_SELECT_CHECK
`endif
`else
`define FROST_L1D_PUT_SELECT_CHECK
`endif
`endif
`ifdef FROST_L1D_PUT_SELECT_CHECK
  // The W selection points at a slot that is not presenting a put for at
  // most one cycle, as after that slot's cancellation on the edge that
  // selected it. The formal check runs in its own task so the other tasks' selections keep
  // their assertion counts; it starts from any state without a stale sample.
  logic wb_stale_q = 1'b0;
  always_ff @(posedge i_clk) wb_stale_q <= !i_rst && wb_selected_q && !wb_valid[wb_select_q];
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && wb_stale_q) p_put_select_clears : assert (!wb_selected_q);
`undef FROST_L1D_PUT_SELECT_CHECK
`endif
  assign o_wa_ready = |wb_wa_ready;
  assign freeze = {1'b0, freeze_slot_q, 1'b0, freeze_addr_q, freeze_data_q,
                  freeze_maintenance_q
`ifdef FROST_RVY
                  , freeze_ctag_q
`endif
                  };
  // The victim bytes and replacement image are already captured on entry to
  // Freeze. The store buffer already registers whether all bytes are masked.
  // A full store with no live read slots installs on the edge
  // that transfers the victim to its chosen write-back slot. Mixed traffic
  // retains its existing lookup opportunities. If the array cannot accept
  // that edge, the ordinary Update state completes the installation afterward.
  // The operation, endpoint kind and head full-line flag stay fixed from
  // lookup through Freeze. Capture their classification before Freeze consumes it.
  logic freeze_store_full_q;
  always_ff @(posedge i_clk)
    freeze_store_full_q <= (operation_q == TwinOp ||
        (operation_q == GrantOp && selected_grant_store)) &&
        store_full[store_head_index];
  // Prepare eligibility independently of the selected put's ready signal.
  (* keep = "true" *) wire freeze_can_fuse;
  (* keep = "true" *) wire in_update;
  assign freeze_can_fuse = phase_q == Freeze && freeze_store_full_q && rd_valid_q == '0;
  assign in_update = phase_q == Update;
  assign eviction_update = freeze_can_fuse && wb_freeze_ready[freeze_slot_q];
  assign array_update_phase = in_update || eviction_update;
`ifndef SYNTHESIS
`ifndef FORMAL
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && phase_q == Freeze)
      p_freeze_store_full : assert (freeze_store_full_q ==
          ((operation_q == TwinOp || (operation_q == GrantOp && selected_grant_store)) &&
           store_full[store_head_index]));
    if (sim_reset_seen_q && !i_rst) begin
      p_grant_bypass_exact : assert (grant_bypass_cand ==
          (Multi && grant_valid && idle_grant_accept && !pick_onehot[0] &&
           !grant_is_store && !grant_failure &&
           |(ep_bypass_ready & {grant_other_first, 1'b0}) &&
           rd_all_owned && single_demand_grant && !rd_response && !bypass_cand_path));
      if (grant_bypass)
        p_grant_bypass_local_disjoint : assert (bypass_slot == failure_read_slot &&
            !bypass_cand_local && !rd_ready_next[failure_read_slot]);
    end
  end
`endif
`endif

  // Track per-(read slot, store record) 18-bit sector matches in flip-flops
  // updated at read allocation and store-record allocation, so store-buffer
  // blocking reduces to a 2-LUT-level AND-OR over store_valid and leaves
  // coherence_read_select with only the atomic holder and two write-back slots.
  localparam int unsigned RdBlockBits = 18;
  localparam int unsigned SbBlockGroups = (STORE_RECORDS + 2) / 3;
  logic rd_store_alloc_en;
  logic [ADDR_WIDTH-6:0] rd_store_alloc_sector;
  logic [7:0][STORE_RECORDS-1:0] rd_store_match_q;
  logic [7:0] rd_store_blocked;
  assign rd_store_alloc_en =
      (store_push && store_count < StoreCountBits'(STORE_RECORDS)) || store_twin_alloc;
  assign rd_store_alloc_sector = store_twin_alloc ? store_twin_addr[ADDR_WIDTH-1:5] :
      {i_address[ADDR_WIDTH-1:6], i_address[5] && !(ZERO_LINE && i_write_zero)};
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      rd_store_match_q <= '0;
    end else begin
      for (int r = 0; r < 8; r++) begin
        for (int s = 0; s < STORE_RECORDS; s++) begin
          if (!rd_valid_q[r]) begin
            if (rd_store_alloc_en && store_next_alloc == StoreIdxBits'(s))
              rd_store_match_q[r][s] <=
                  i_address[5+:RdBlockBits] == rd_store_alloc_sector[0+:RdBlockBits];
            else
              rd_store_match_q[r][s] <=
                  i_address[5+:RdBlockBits] == store_addr[s][5+:RdBlockBits];
          end else if (rd_store_alloc_en && store_next_alloc == StoreIdxBits'(s)) begin
            rd_store_match_q[r][s] <=
                rd_addr_q[r][5+:RdBlockBits] == rd_store_alloc_sector[0+:RdBlockBits];
          end
        end
      end
    end
  end
  for (genvar read_slot = 0; read_slot < 8; read_slot++) begin : gen_rd_store_blocked
    (* keep = "true" *) wire [SbBlockGroups-1:0] sb_parts;
    for (genvar grp = 0; grp < SbBlockGroups; grp++) begin : gen_sb_grp
      localparam int unsigned Base = 3 * grp;
      wire [2:0] gm, gv;
      for (genvar lane = 0; lane < 3; lane++) begin : gen_lane
        if (Base + lane < STORE_RECORDS) begin : gen_live
          assign gm[lane] = rd_store_match_q[read_slot][Base+lane];
          assign gv[lane] = store_valid[Base+lane];
        end else begin : gen_unused
          assign gm[lane] = 1'b0;
          assign gv[lane] = 1'b0;
        end
      end
`ifdef FROST_XILINX_PRIMS
      if (Base + 2 < STORE_RECORDS) begin : gen_lut6
        (* dont_touch = "true" *) LUT6 #(.INIT(64'hfffff888f888f888)) u_sb_group (
            .I0(gm[0]), .I1(gv[0]), .I2(gm[1]), .I3(gv[1]), .I4(gm[2]), .I5(gv[2]),
            .O(sb_parts[grp])
        );
      end else if (Base + 1 < STORE_RECORDS) begin : gen_lut4
        (* dont_touch = "true" *) LUT4 #(.INIT(16'hf888)) u_sb_group (
            .I0(gm[0]), .I1(gv[0]), .I2(gm[1]), .I3(gv[1]), .O(sb_parts[grp])
        );
      end else begin : gen_lut2
        (* dont_touch = "true" *) LUT2 #(.INIT(4'h8)) u_sb_group (
            .I0(gm[0]), .I1(gv[0]), .O(sb_parts[grp])
        );
      end
`else
      assign sb_parts[grp] = |(gm & gv);
`endif
    end
`ifdef FROST_XILINX_PRIMS
    if (SbBlockGroups == 1) begin : gen_sb_or1
      assign rd_store_blocked[read_slot] = sb_parts[0];
    end else if (SbBlockGroups == 2) begin : gen_sb_or2
      (* dont_touch = "true" *) LUT2 #(.INIT(4'he)) u_sb_any (
          .I0(sb_parts[0]), .I1(sb_parts[1]), .O(rd_store_blocked[read_slot])
      );
    end else if (SbBlockGroups == 3) begin : gen_sb_or3
      (* dont_touch = "true" *) LUT3 #(.INIT(8'hfe)) u_sb_any (
          .I0(sb_parts[0]), .I1(sb_parts[1]), .I2(sb_parts[2]), .O(rd_store_blocked[read_slot])
      );
    end else begin : gen_sb_ormany
      assign rd_store_blocked[read_slot] = |sb_parts;
    end
`else
    assign rd_store_blocked[read_slot] = |sb_parts;
`endif
  end

  logic [8*ADDR_WIDTH-1:0] rd_addr_flat, rd_stored_addr_flat;
  logic [15:0] rd_kind_flat;
  logic [ADDR_WIDTH-1:0] rd_selected_addr;
  for (genvar read_slot = 0; read_slot < 8; read_slot++) begin : gen_read_payload
    assign rd_addr_flat[read_slot*ADDR_WIDTH+:ADDR_WIDTH] = rd_addr_q[read_slot];
    assign rd_stored_addr_flat[read_slot*ADDR_WIDTH+:ADDR_WIDTH] =
        rd_stored_payload_flat[read_slot*ReadPayloadWidth+ReadPayloadWidth-ADDR_WIDTH+:ADDR_WIDTH];
    assign rd_kind_flat[read_slot*2+:2] = rd_kind_q[read_slot];
  end

`ifdef L1D_FORWARD_COVER
  wire sample68;
`endif
  coherence_read_select #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .BLOCK_HOLDERS(1),
      .FORMAL_STANDALONE_ENV(1'b0)
  ) read_select (
`ifdef L1D_FORWARD_COVER
      .sample68,
`endif
      .i_clk(i_clk),
      .i_valid(rd_valid_q),
      .i_ready(rd_ready_q),
      .i_miss(rd_miss_q),
      .i_kind(rd_kind_flat),
      .i_addr(rd_addr_flat),
      .i_stored_addr(rd_stored_addr_flat),
      .i_write_addr(rd_write_payload[ReadPayloadWidth-ADDR_WIDTH+:ADDR_WIDTH]),
      .i_write_mask(rd_write_mask),
      .i_round_robin(rd_rr_q),
      .i_block_valid(atomic_q),
      .i_block_addr(atomic_addr_q),
      .i_wb_live(wb_live),
      .i_wb_addr(wb_addr),
      .i_store_blocked(rd_store_blocked),
      .i_atomic_protected(i_atomic_protected),
      .i_owned(rd_owned | path_select_owned),
      .i_waiting(rd_waiting),
      .i_miss_retry(rd_miss_retry),
      .o_found(rd_candidate),
      .o_load_miss(rd_load_miss),
      .o_index(rd_pick),
      .o_address(rd_selected_addr)
  );

  // Same-sector merging. A lookup address holds from Idle through the
  // lookup, so the comparisons sampled a cycle before a LookupWait response
  // use its address. A slot counts only if it held a read on that cycle, so a
  // read allocated since then waits for its own lookup. The hold comparison
  // follows the read selector's: a sector index that a store record, the
  // atomic or a frozen write-back holds excludes every merge. A store that
  // arrives on the sampled cycle or later reaches only reads allocated before
  // it, which need not see it.
  //
  // The hit path answers the slots it holds in stages 2 to 4, so no merge
  // takes them: the sampled comparison leaves out the slots the hit path holds
  // on the next cycle, from its stage-1 take, its stage-2 slot and its stage-3
  // hit. An initial stage-1 offer was allocated on the previous cycle, so
  // it held no read on the sampled cycle. A read lookup does not retain a
  // refused offer, so no delayed hit-path attempt can race its sampled merge.
  localparam int unsigned MergeBlockBits = 18;
  logic merge_blocked;
  logic [7:0] merge_path_next;
  always_comb begin
    merge_blocked = 1'b0;
    for (int holder = 0; holder < STORE_RECORDS; holder++)
      merge_blocked |= o_block_valid[holder] && lookup_addr_q[5+:MergeBlockBits] ==
          o_block_addr[holder][5+:MergeBlockBits];
    for (int slot = 0; slot < 2; slot++)
      merge_blocked |= wb_live[slot] &&
          lookup_addr_q[5+:MergeBlockBits] == wb_addr[slot][5+:MergeBlockBits];
  end
  assign merge_path_next = (path_take ? 8'd1 << path_id_q : 8'd0) |
      (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0) |
      (s3_valid_q && path_hit && !bypass_path_s3 ? 8'd1 << s3_slot_q : 8'd0);
  always_ff @(posedge i_clk) begin
    merge_blocked_q <= merge_blocked;
    for (int slot = 0; slot < 8; slot++)
      merge_sector_q[slot] <= rd_valid_q[slot] && !merge_path_next[slot] &&
          rd_addr_q[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  end
  for (genvar slot = 0; slot < 8; slot++) begin : gen_merge_slot
    assign merge_slot[slot] = merge_sector_q[slot] && rd_valid_q[slot] && !rd_ready_q[slot] &&
        rd_kind_q[slot] == ReadLoad && !rd_owned[slot] && !rd_wait_q[slot] &&
        selected_read_q != 3'(slot);
  end
  assign merge_hit = read_hit && phase_q == LookupWait && selected_kind_q == ReadLoad &&
      !merge_blocked_q;
  // A demand load entering Acquire on a nonzero endpoint attaches merged
  // same-sector loads on the acceptance edge (excluding grant_retry_q, where
  // load_acquire_block could defer acceptance) so they avoid a second lookup.
  assign acquire_merge_attach = Multi && active && phase_q == Acquire &&
      operation_q == ReadOp && acq_ep_q != '0 && !grant_retry_q &&
      acquire_ready && !merge_blocked_q;
  assign merge_attach = (wait_attach && wait_attach_live && selected_kind_q == ReadLoad &&
      !merge_blocked_q) || acquire_merge_attach;
  assign merge_hit_slots = merge_hit ? merge_slot : '0;
  assign merge_attach_slots = merge_attach ? merge_slot : '0;

  always_comb begin
    wb_free = 1'b0;
    wb_free_slot = 1'b0;
    wb_match = 1'b0;
    wb_match_slot = 1'b0;
    pending_blocked = 1'b0;
    tail_wb_blocked = 1'b0;
    lookup_wb_conflict = 1'b0;
    for (int slot = 1; slot >= 0; slot--) begin
      if (!wb_live[slot] && !(wb_reserved_q && reserved_wb_q == 1'(slot))) begin
        wb_free = 1'b1;
        wb_free_slot = 1'(slot);
      end
      if (wb_live[slot] && wb_addr[slot] == (probe_capture ? probe_in.addr : probe_q.addr)) begin
        wb_match = 1'b1;
        wb_match_slot = 1'(slot);
      end
      if (wb_live[slot] && wb_addr[slot][ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5])
        pending_blocked = 1'b1;
      if (wb_live[slot] && wb_addr[slot][ADDR_WIDTH-1:5] == tail_addr[ADDR_WIDTH-1:5])
        tail_wb_blocked = 1'b1;
      if (wb_live[slot] && wb_addr[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5])
        lookup_wb_conflict = 1'b1;
    end
    rd_response = 1'b0;
    rd_result   = '0;
    for (int index = 7; index >= 0; index--) begin
      if (rd_ready_q[3'(rd_response_rr_q+3'(index))]) begin
        rd_response = 1'b1;
        rd_result   = 3'(rd_response_rr_q + 3'(index));
      end
    end
    exclude = '0;
    if (atomic_q && atomic_granted_q && (phase_q != Idle ? lookup_atomic_set :
        (probe_priority || !GRANT_LAUNCH) ? probe_atomic_set : grant_atomic_set))
      exclude[atomic_way_q] = 1'b1;
    acquisition = '0;
    acquisition.q.id = 4'(acq_ep_q);
    acquisition.size = 3'd3;
    acquisition.opcode = coherence_pkg::GetS;
    acquisition.addr = {lookup_addr_q[ADDR_WIDTH-1:5], 5'b0};
    acquisition.offset = lookup_addr_q[4:0];
    if (operation_q == StoreOp || operation_q == LookaheadOp) begin
      acquisition.opcode = (TwinLine && zero_acquire_q) ? coherence_pkg::GetMZero :
          coherence_pkg::GetM;
      acquisition.mask   = store_read_mask;
    end else if (StreamEnabled && operation_q == PrefetchOp) begin
      acquisition.offset = '0;
    end else if (atomic_q && atomic_sc_q) begin
      acquisition.opcode = coherence_pkg::StoreConditional;
      acquisition.size   = atomic_size_q;
    end else begin
      acquisition.size = rd_size_q[selected_read_q];
      if (rd_kind_q[selected_read_q] == ReadLR) acquisition.opcode = coherence_pkg::LoadReserved;
      if (rd_kind_q[selected_read_q] == ReadAMO) acquisition.opcode = coherence_pkg::Atomic;
    end
  end

  // Physical record comparisons are sampled before ordered selection.
  // A conflicting home set cannot pin a younger row ahead of an older store.
  // A resident lookahead is only a scheduling hint; the head rechecks tags.
  always_comb begin
    look_owner_conflict = '0;
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      for (int ep = 0; ep < MISSES; ep++)
      if (live[ep] &&
          (endpoint_matches(ep, store_addr[slot][ADDR_WIDTH-1:5]) ||
           (ep_store[ep] && (HomeSets == 1 ||
            l2_set(store_addr[slot]) ==
            l2_set(ep == 0 ? acquisition_q.addr : {ld_line_q[ep], 5'b0})) &&
            store_addr[slot][ADDR_WIDTH-1:HomeOffset] !=
            (ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:HomeOffset] :
             ld_line_q[ep][ADDR_WIDTH-6:HomeOffset-5])))) look_owner_conflict[slot] = 1'b1;
      for (int wb_slot = 0; wb_slot < 2; wb_slot++)
      if (wb_live[wb_slot] && wb_addr[wb_slot][ADDR_WIDTH-1:5] ==
          store_addr[slot][ADDR_WIDTH-1:5]) look_owner_conflict[slot] = 1'b1;
    end
  end
  // A lower zero record's upper sector, the sector its twin zeroes, held by a
  // live endpoint, a frozen PutM or an older record. Only the controller
  // starts acquisitions and freezes victims, so the registered sample covers
  // the record's own lookup and acquisition; releases only clear it.
  always_comb begin
    zero_sibling_conflict = '0;
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      for (int ep = 0; ep < MISSES; ep++)
      if (live[ep] && {store_addr[slot][ADDR_WIDTH-1:6], 1'b1} ==
          (ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:5] : ld_line_q[ep]))
        zero_sibling_conflict[slot] = 1'b1;
      for (int wb_slot = 0; wb_slot < 2; wb_slot++)
      if (wb_live[wb_slot] && wb_addr[wb_slot][ADDR_WIDTH-1:5] ==
          {store_addr[slot][ADDR_WIDTH-1:6], 1'b1})
        zero_sibling_conflict[slot] = 1'b1;
      for (int older = 0; older < STORE_RECORDS; older++)
      if (store_valid[older] && StoreIdxBits'(StoreIdxBits'(older) - store_head_index) <
          StoreIdxBits'(StoreIdxBits'(slot) - store_head_index) &&
          store_addr[older][ADDR_WIDTH-1:5] == {store_addr[slot][ADDR_WIDTH-1:6], 1'b1})
        zero_sibling_conflict[slot] = 1'b1;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) zero_sibling_conflict_q <= '1;
    else zero_sibling_conflict_q <= zero_sibling_conflict;
  end
  // With 64-byte home lines, a lower zero record acquires with GetMZero when
  // its own twin follows it and its upper sector is free; with 32-byte lines,
  // every zero record does, since each sector is a whole home line.
  // A full pair acquires the same way: a fully masked lower record whose next
  // record is the fully masked, unacquired upper record of its block, with the
  // upper sector free. With 32-byte lines, every fully masked record does.
  // The next record's upper flag names the selected record as the lower
  // sector of the same block, and the head's flag is always clear: when the
  // buffer is full, a youngest lower record whose twin still waits never pairs
  // with an older head twin across the buffer, whatever that twin's block.
  assign pair_acquire = FULL_LINE && HOME_LINE_BYTES == 64 &&
      !store_zero[store_selected_q] && !store_twin[store_selected_q] &&
      store_full[store_selected_q] && !store_addr[store_selected_q][5] &&
      store_upper[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
      store_full[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
      !store_acquired[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
      !store_zero[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
      !zero_sibling_conflict_q[store_selected_q];
  assign zero_acquire = (store_zero[store_selected_q] &&
      (HOME_LINE_BYTES == 32 ||
       (HOME_LINE_BYTES == 64 && !store_twin[store_selected_q] &&
        store_valid[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        store_twin[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        store_upper[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        !zero_sibling_conflict_q[store_selected_q]))) || pair_acquire ||
      (FULL_LINE && HOME_LINE_BYTES == 32 && store_full[store_selected_q]);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      zero_acquire_q <= 1'b0;
      pair_acquire_q <= 1'b0;
    end else if (active && phase_q == LookupWait && array_valid &&
        (operation_q == StoreOp || operation_q == LookaheadOp)) begin
      zero_acquire_q <= zero_acquire;
      pair_acquire_q <= pair_acquire;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      look_pair_conflict_q <= '0;
      look_owner_conflict_q <= '0;
      look_other_row_q <= '0;
      look_snapshot_valid_q <= 1'b0;
    end else begin
      look_owner_conflict_q <= look_owner_conflict;
      // A write that combines into the youngest record changes no record's
      // address, so with full-line stores it keeps the sample. With 32-byte
      // home lines look-ahead can select a twin, so a twin allocation also
      // invalidates the sample; with 64-byte home lines twins are blocked.
      // An overlapped victim transfer changes the owner set before the
      // next conflict sample. The store pop clears it again before Idle.
      look_snapshot_valid_q <= !store_pop && !(active && eviction_update && update_ready) &&
          !(store_push && !(FULL_LINE && store_combined)) &&
          !(HOME_LINE_BYTES != 64 && store_twin_alloc);
      for (int slot = 0; slot < STORE_RECORDS; slot++) begin
        look_other_row_q[slot] <= store_addr[slot][ADDR_WIDTH-1:HomeOffset] !=
            pending_addr_q[ADDR_WIDTH-1:HomeOffset];
        for (int older = 0; older < STORE_RECORDS; older++)
          look_pair_conflict_q[slot][older] <=
              store_addr[slot][ADDR_WIDTH-1:5] == store_addr[older][ADDR_WIDTH-1:5] ||
              ((HomeSets == 1 || l2_set(store_addr[slot]) == l2_set(store_addr[older])) &&
               store_addr[slot][ADDR_WIDTH-1:HomeOffset] !=
               store_addr[older][ADDR_WIDTH-1:HomeOffset]);
      end
    end
  end
  // The age order wraps once at the head. Two slots compare in physical
  // order on the same side of the head and in reverse order across it.
  assign look_before_head = ~({STORE_RECORDS{1'b1}} << store_head_index);
  for (genvar slot = 0; slot < STORE_RECORDS; slot++) begin : gen_look_age
    for (genvar other = 0; other < STORE_RECORDS; other++) begin : gen_compare
      assign look_older[slot][other] = (other < slot) ^ look_before_head[other] ^
          look_before_head[slot];
    end
  end
  assign look_youngest = store_head_index + StoreIdxBits'(store_count) - StoreIdxBits'(1);
  assign look_penultimate = store_head_index + StoreIdxBits'(store_count) - StoreIdxBits'(2);
  // Resolve older conflicts in parallel with the local gather and twin checks.
  wire [STORE_RECORDS-1:0] look_older_conflict;
  for (genvar slot = 0; slot < STORE_RECORDS; slot++) begin : gen_look_conflict
    wire conflict = |(store_valid & look_older[slot] & look_pair_conflict_q[slot]);
    if (MISSES >= 3) begin : gen_lookahead
      (* keep = "true" *) wire resolved;
      assign resolved = conflict;
      assign look_older_conflict[slot] = resolved;
    end else begin : gen_direct
      assign look_older_conflict[slot] = conflict;
    end
  end
  always_comb begin
    borrowed_live = borrowed_full_q;
    look_blocked = store_acquired | store_checked_q | ~store_valid | look_owner_conflict_q;
    // With 64-byte home lines, a twin installs at the head, and a
    // lower zero record looks ahead only with GetMZero: with its own twin and
    // its upper sector free. Its twin is the next record and that record's
    // upper flag names it as its lower record: when the buffer is full, the
    // next index after a youngest lower record whose twin still waits is the
    // head, whose flag is clear.
    if (HOME_LINE_BYTES == 64)
      for (int slot = 0; slot < STORE_RECORDS; slot++)
      if (store_twin[slot] || (store_zero[slot] && (zero_sibling_conflict_q[slot] ||
          !(store_valid[(slot + 1) % STORE_RECORDS] &&
            store_twin[(slot + 1) % STORE_RECORDS] &&
            store_upper[(slot + 1) % STORE_RECORDS]))))
        look_blocked[slot] = 1'b1;
    // A gathering record, and a full lower record whose upper record is still
    // gathering, wait; so does the upper record of an unacquired full lower
    // record, which may acquire both sectors.
    if (FULL_LINE)
      for (int slot = 0; slot < STORE_RECORDS; slot++) begin
        if (gather_open &&
            StoreIdxBits'(slot) == look_youngest &&
            gather_grow[slot]) look_blocked[slot] = 1'b1;
        // The upper record can still take combining writes while the pair window
        // is open, even between back-to-back store claims at full occupancy.
        if (pair_open &&
            StoreIdxBits'(slot) == look_penultimate &&
            gather_pair_wait[slot]) look_blocked[slot] = 1'b1;
        if (HOME_LINE_BYTES == 64 && store_upper[slot] &&
            store_full[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
            !store_zero[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
            !store_acquired[(slot + STORE_RECORDS - 1) % STORE_RECORDS])
          look_blocked[slot] = 1'b1;
      end
    if (!look_snapshot_valid_q) look_blocked = '1;
    look_other_gathering = 1'b0;
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      if (look_older_conflict[slot]) look_blocked[slot] = 1'b1;
      look_candidate[slot] = !look_blocked[slot] && StoreIdxBits'(slot) != store_head_index;
      // A gathering independent row has priority over a sibling. Match the
      // two ages in the non-head window before decoding the wrapped slot.
      if (store_valid[slot] && look_other_row_q[slot] && !store_acquired[slot] &&
          !store_checked_q[slot] && !look_owner_conflict_q[slot] &&
          ((gather_open && int'(store_count) > 1 && int'(store_count) <= STORE_RECORDS &&
            StoreIdxBits'(slot) == look_youngest && gather_grow[slot]) ||
           (pair_open && int'(store_count) > 2 && int'(store_count) <= STORE_RECORDS + 1 &&
            StoreIdxBits'(slot) == look_penultimate && gather_pair_wait[slot])))
        look_other_gathering = 1'b1;
    end
    // Find each oldest eligible slot in parallel. Keep the grants one-hot
    // through the address mux so the encoded index need only feed its flop.
    look_other = look_candidate & look_other_row_q;
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      look_oldest[slot] = look_candidate[slot] && !(|(look_candidate & look_older[slot]));
      look_oldest_other[slot] = look_other[slot] && !(|(look_other & look_older[slot]));
    end
    look_found = (|look_other) || (!look_other_gathering && (|look_candidate));
    look_pick = (|look_other) ? look_oldest_other : (look_other_gathering ? '0 : look_oldest);
    look_index = '0;
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      if (look_pick[slot]) look_index |= StoreIdxBits'(slot);
    end
  end

  // Gather at most three records per part. A procedural test ignores unknown
  // picks. Any asserted pick implies look_found, even with unknown peers.
  wire [ADDR_WIDTH-1:0] look_addr_part [SbBlockGroups];
  for (genvar grp = 0; grp < SbBlockGroups; grp++) begin : gen_look_addr_part
    localparam int unsigned First = 3 * grp;
    localparam int unsigned Stop = First + 3 < STORE_RECORDS ? First + 3 : STORE_RECORDS;
    logic [ADDR_WIDTH-1:0] part;
    always_comb begin
      part = '0;
      for (int unsigned slot = First; slot < Stop; slot++) begin
        if (look_pick[slot]) part |= store_addr[slot];
      end
    end
    if (MISSES >= 3) begin : gen_lookahead
      (* keep = "true" *) wire [ADDR_WIDTH-1:0] selected;
      assign selected = part;
      assign look_addr_part[grp] = selected;
    end else begin : gen_direct
      assign look_addr_part[grp] = part;
    end
  end
  logic [ADDR_WIDTH-1:0] look_picked_addr;
  always_comb begin
    look_picked_addr = '0;
    for (int grp = 0; grp < SbBlockGroups; grp++) look_picked_addr |= look_addr_part[grp];
    // With no definite pick the selected sum is zero. Preserve the original
    // conditional merge with record zero when look_found is unknown.
    look_addr = look_found ? look_picked_addr : store_addr[0];
  end
  assign look_available = MISSES >= 3 && look_valid_q && !borrowed_live &&
      !borrowed_load_wait_q && load_ep_free &&
      !load_block && !i_sc_valid && !i_maint_valid && !amo_waiting && !twin_owed &&
      store_valid[look_index_q] && !store_acquired[look_index_q] &&
      !store_checked_q[look_index_q] && look_index_q != store_head_index;
  // A load miss yields its allocation to look-ahead only while no borrowed
  // store is live.
  assign look_yield_open = look_available && !borrowed_any_q;
`ifdef ZERO_INDEX_PROOF
  // Compare the complete blocking decision, whose zero rule names a lower
  // zero record's twin by the next record's upper flag, with the same
  // decision naming it by the twin's block address and by its index (the
  // next record is not the head). The same-block head case also needs the
  // registered sibling conflict. The full-line rules are copied unchanged.
  logic [STORE_RECORDS-1:0] f_index_blocked, f_address_blocked;
  always_comb begin
    f_index_blocked = store_acquired | store_checked_q | ~store_valid | look_owner_conflict_q;
    f_address_blocked = f_index_blocked;
    if (HOME_LINE_BYTES == 64)
      for (int slot = 0; slot < STORE_RECORDS; slot++) begin
        if (store_twin[slot] || (store_zero[slot] && (zero_sibling_conflict_q[slot] ||
            !(store_valid[(slot + 1) % STORE_RECORDS] &&
              store_twin[(slot + 1) % STORE_RECORDS] &&
              StoreIdxBits'((slot + 1) % STORE_RECORDS) != store_head_index))))
          f_index_blocked[slot] = 1'b1;
        if (store_twin[slot] || (store_zero[slot] && (zero_sibling_conflict_q[slot] ||
            !(store_valid[(slot + 1) % STORE_RECORDS] &&
              store_twin[(slot + 1) % STORE_RECORDS] &&
              store_addr[(slot + 1) % STORE_RECORDS][ADDR_WIDTH-1:6] ==
                  store_addr[slot][ADDR_WIDTH-1:6]))))
          f_address_blocked[slot] = 1'b1;
      end
    if (FULL_LINE)
      for (int slot = 0; slot < STORE_RECORDS; slot++)
      if ((gather_open &&
           StoreIdxBits'(StoreIdxBits'(slot) - store_head_index) ==
           StoreIdxBits'(store_count - StoreCountBits'(1)) &&
           gather_grow[slot]) ||
          (pair_open &&
           StoreIdxBits'(StoreIdxBits'(slot) - store_head_index) ==
           StoreIdxBits'(store_count - StoreCountBits'(2)) &&
           gather_pair_wait[slot]) ||
          (HOME_LINE_BYTES == 64 && store_upper[slot] &&
           store_full[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
           !store_zero[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
           !store_acquired[(slot + STORE_RECORDS - 1) % STORE_RECORDS])) begin
        f_index_blocked[slot] = 1'b1;
        f_address_blocked[slot] = 1'b1;
      end
    if (!look_snapshot_valid_q) begin
      f_index_blocked = '1;
      f_address_blocked = '1;
    end
    for (int slot = 0; slot < STORE_RECORDS; slot++)
      for (int older = 0; older < STORE_RECORDS; older++)
      if (store_valid[older] && StoreIdxBits'(StoreIdxBits'(older) - store_head_index) <
          StoreIdxBits'(StoreIdxBits'(slot) - store_head_index) &&
          look_pair_conflict_q[slot][older]) begin
        f_index_blocked[slot] = 1'b1;
        f_address_blocked[slot] = 1'b1;
      end
  end
  // The GetMZero choice with the same two alternative twin tests; the pair
  // and 32-byte terms are unchanged.
  logic f_index_acquire, f_address_acquire;
  assign f_index_acquire = (store_zero[store_selected_q] &&
      (HOME_LINE_BYTES == 32 ||
       (HOME_LINE_BYTES == 64 && !store_twin[store_selected_q] &&
        store_valid[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        store_twin[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        StoreIdxBits'(store_selected_q + StoreIdxBits'(1)) != store_head_index &&
        !zero_sibling_conflict_q[store_selected_q]))) || pair_acquire ||
      (FULL_LINE && HOME_LINE_BYTES == 32 && store_full[store_selected_q]);
  assign f_address_acquire = (store_zero[store_selected_q] &&
      (HOME_LINE_BYTES == 32 ||
       (HOME_LINE_BYTES == 64 && !store_twin[store_selected_q] &&
        store_valid[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        store_twin[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
        store_addr[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))][ADDR_WIDTH-1:6] ==
            store_addr[store_selected_q][ADDR_WIDTH-1:6] &&
        !zero_sibling_conflict_q[store_selected_q]))) || pair_acquire ||
      (FULL_LINE && HOME_LINE_BYTES == 32 && store_full[store_selected_q]);
  // The comparison task assumes these lemmas; the buffer task proves them
  // under its interface contract (f_upper_ok, f_twin_ok and the sampled
  // older-record conflict). A twin's predecessor is a lower zero record for a
  // zero twin and an acquired full record for a data twin.
  logic [STORE_RECORDS-1:0] f_index_upper_line, f_index_twin_pair, f_index_head_conflict;
  always_comb
    for (int slot = 0; slot < STORE_RECORDS; slot++) begin
      f_index_upper_line[slot] = !store_upper[slot] ||
          (store_valid[slot] && StoreIdxBits'(slot) != store_head_index &&
           store_valid[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
           !store_addr[(slot + STORE_RECORDS - 1) % STORE_RECORDS][5] &&
           store_addr[slot][5] &&
           store_addr[(slot + STORE_RECORDS - 1) % STORE_RECORDS][ADDR_WIDTH-1:6] ==
               store_addr[slot][ADDR_WIDTH-1:6]);
      f_index_twin_pair[slot] = !(store_valid[slot] && store_twin[slot] &&
          StoreIdxBits'(slot) != store_head_index) ||
          (store_valid[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
           !store_twin[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
           store_upper[slot] &&
           store_addr[(slot + STORE_RECORDS - 1) % STORE_RECORDS][ADDR_WIDTH-1:6] ==
               store_addr[slot][ADDR_WIDTH-1:6] &&
           (store_zero[slot] ? store_zero[(slot + STORE_RECORDS - 1) % STORE_RECORDS] :
            !store_zero[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
            store_full[(slot + STORE_RECORDS - 1) % STORE_RECORDS] &&
            store_acquired[(slot + STORE_RECORDS - 1) % STORE_RECORDS]));
      f_index_head_conflict[slot] = !(look_snapshot_valid_q && store_valid[slot] &&
          store_zero[slot] && !store_twin[slot] &&
          StoreIdxBits'((slot + 1) % STORE_RECORDS) == store_head_index &&
          store_valid[store_head_index] && store_twin[store_head_index] &&
          store_addr[store_head_index][ADDR_WIDTH-1:6] == store_addr[slot][ADDR_WIDTH-1:6]) ||
          zero_sibling_conflict_q[slot];
    end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      p_zero_index_equal : assert (look_blocked == f_index_blocked);
      p_zero_index_address : assert (look_blocked == f_address_blocked);
      // The upper-flag GetMZero choice is at least as strict as either form.
      p_zero_index_acquire : assert (!zero_acquire || (f_index_acquire && f_address_acquire));
      p_zero_index_upper_line : assert (&f_index_upper_line);
      p_zero_index_twin_pair : assert (&f_index_twin_pair);
      p_zero_index_head_conflict : assert (&f_index_head_conflict);
    end
`endif
  // While a borrowed store is live, a waiting demand read also keeps further
  // look-ahead off the controller.
  assign look_ready = look_available &&
      !(read_waiting_q && (store_read_turn_q || borrowed_any_q));
  assign look_retry = look_read_turn_q && rd_load_miss &&
      (!array_hit || array_state != coherence_pkg::Modified);
  assign read_yield_look = active && phase_q == LookupWait && array_valid &&
      operation_q == ReadOp && selected_kind_q == ReadLoad && !(shadow_q && shadow_path_hit) &&
      !array_hit && !same_line && look_yield_open && !look_read_turn_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      look_valid_q <= 1'b0;
      look_index_q <= '0;
      look_addr_q <= '0;
      look_read_turn_q <= 1'b0;
      look_priority_q <= 1'b0;
      look_priority_index_q <= '0;
      store_checked_q <= '0;
    end else begin
      look_valid_q <= look_found && !store_pop &&
          !(store_push && !(FULL_LINE && store_combined)) &&
          !(HOME_LINE_BYTES != 64 && store_twin_alloc);
      look_index_q <= look_index;
      look_addr_q <= look_addr;
      if (look_priority_q && (!store_valid[look_priority_index_q] ||
          look_priority_index_q == store_head_index || store_acquired[look_priority_index_q] ||
          store_checked_q[look_priority_index_q] || i_sc_valid || i_maint_valid ||
          amo_waiting || load_block)) look_priority_q <= 1'b0;
      for (int slot = 0; slot < STORE_RECORDS; slot++)
        if (!store_valid[slot] || (store_pop && store_head_index == StoreIdxBits'(slot)))
          store_checked_q[slot] <= 1'b0;
      if (active && phase_q == LookupWait && array_valid && operation_q == LookaheadOp) begin
        if (!look_retry) store_checked_q[store_selected_q] <= 1'b1;
        // A lookahead hit consumes no endpoint and yields the allocation turn.
        look_read_turn_q <= 1'b1;
        look_priority_q <= 1'b0;
      end
      if (direct_get || (active && phase_q == Acquire && acquire_ready && acq_ep_q != '0)) begin
        look_read_turn_q <= operation_q == LookaheadOp || operation_q == StoreOp;
        look_priority_q <= 1'b0;
      end
      // A yielded miss reserves lookahead service ahead of head-store hits.
      if (read_yield_look) begin
        look_priority_q <= 1'b1;
        look_priority_index_q <= look_index_q;
      end
    end
  end

  // Eligible read lookups and grants receive a turn between store selections.
  // Read demand is registered before store selection and continuation.
  // A continuation uses a resident tail and a comparison from the preceding
  // cycle. Freeze and probe service cannot run beside a StoreOp update.
  // Attached-load grant service answers at least one waiting ordinary load.
  assign grant_attached_service = grant_service && (|grant_attached);
  // After one demand grant the head keeps the next turn through credit gaps.
  always_comb begin
    grant_store_turn_next = grant_store_turn_q;
    if (!store_grant_head_waiting)
      grant_store_turn_next = 1'b0;
    else if (active && phase_q != Idle && operation_q == GrantOp) begin
      if (selected_grant_store) grant_store_turn_next = 1'b0;
      else if (!grant_prefetch_q || ld_pf_attached_q[grant_ep_q]) grant_store_turn_next = 1'b1;
    end else if (read_failure)
      grant_store_turn_next = 1'b1;
  end
  // A served read clears its turn even if a store also completed.
  // Resolve the next turn once, then register permission alongside it
  // so that every endpoint sees the same decision at the same edge.
  always_comb begin
    store_read_turn_next = store_read_turn_q;
    if (active && phase_q == LookupWait && array_valid &&
        (operation_q == StoreOp || operation_q == LookaheadOp))
      store_read_turn_next = 1'b1;
    if (store_pop && retiring.op == GrantOp) store_read_turn_next = 1'b1;
    if (active && (read_lookup ||
        ((phase_q == Lookup || phase_q == LookupWait) && operation_q == GrantOp &&
         !selected_grant_store && !grant_prefetch_q) ||
        (grant_attached_service && store_grant_head_waiting &&
         (load_grant_eligible || !rd_candidate))))
      store_read_turn_next = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      tail_wb_blocked_q <= 1'b0;
      store_read_turn_q <= 1'b0;
      grant_store_turn_q <= 1'b0;
      store_grant_open <= 1'b1;
      read_waiting_q <= 1'b0;
      tail_checked_q <= 1'b0;
    end else begin
      tail_wb_blocked_q <= tail_wb_blocked;
      read_waiting_q <= read_service_waiting;
      store_read_turn_q <= store_read_turn_next;
      grant_store_turn_q <= grant_store_turn_next;
      store_grant_open <= !(store_read_turn_next && read_service_waiting) &&
          !(demand_load_grant_eligible && !grant_store_turn_next);
      tail_checked_q <= tail_q && !store_pop;
    end
  end
`ifndef SYNTHESIS
`ifndef FORMAL
  // Keep the demand-only flag visible to the independent grant monitor.
  logic demand_load_grant_hold_q;
  always_ff @(posedge i_clk) begin
    demand_load_grant_hold_q <= !i_rst && demand_load_grant_eligible && !grant_store_turn_next;
    if (sim_reset_seen_q && !i_rst)
      p_store_grant_permission :
      assert (store_grant_open ==
              (!(store_read_turn_q && read_waiting_q) && !demand_load_grant_hold_q));
  end
`endif
`endif
  assign store_continue = !next_lookup && tail_q && tail_checked_q && !tail_wb_blocked_q &&
      !(store_read_turn_q && read_waiting_q) &&
      !(store_twin_pending && store_count == StoreCountBits'(2)) &&
      !i_p_valid && !probe_valid_q && !o_r_valid && !grant_for_retry &&
      !store_acquired[store_next_index] && !gather_hold_next;
  // During the first wait cycle the write owns all retirement state, but
  // the lookup port is free. Dispatch at most one independent job. A grant
  // starts its RAM read immediately. Its endpoint holds the packet until
  // the next edge, so only the winning index crosses this boundary. A CPU
  // request uses the normal registered address and launches on that edge.
  // No response, WB allocation or second store pop can precede retirement.
  // Do not pass a probe, the head's grant, a credited read or a twin.
  assign overlap_window = grant_window && active && operation_q != MaintOp &&
      (retiring.op == StoreOp || (retiring.op == GrantOp &&
       (retiring.store || retiring.ep != '0))) &&
      !retiring.twin && !twin_owed && !atomic_q && !amo_waiting && !i_sc_valid &&
      !i_p_valid && !probe_valid_q && !o_r_valid && cut_phase_q == CutIdle &&
      !i_maint_valid && !maint_q && !grant_read_turn_q &&
      !(retiring.op == GrantOp && !retiring.prefetch && grant_demand_waiter);
  assign overlap_grant = overlap_window && prepared_grant_q && wb_free && array_ready &&
      !(retiring.pop && tail_q && store_acquired[store_next_index]);
  assign overlap_store = overlap_window && !grant_valid && !retiring.pop &&
      store_head_ready && pending_addr_q[5+:SetBits] != update_addr_q[5+:SetBits];
  // Hold the selector's previous pick; an update cannot acquire a read or
  // create a WB conflict, and a push or pending twin cancels on either edge.
  // Check for a new attachment, hit-port owner or store block locally, leave
  // retries to Idle, and never steal a store continuation or prefetch turn.
  // Settle these checks independently of the incoming write mask.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic overlap_read_candidate;
  assign overlap_read_candidate = overlap_window && !grant_valid && !look_ready &&
      !(retiring.op == GrantOp && retiring.prefetch && store_read_turn_q) &&
      (retiring.pop ? (!tail_q || (store_read_turn_q && read_waiting_q)) : !store_head_ready) &&
      prepared_read_q && rd_kind_q[prepared_slot_q] == ReadLoad &&
      !rd_miss_q[prepared_slot_q] && !rd_wait_q[prepared_slot_q] &&
      !path_owned[prepared_slot_q] && !(s2_valid_q && s2_slot_q == prepared_slot_q) &&
      !(path_req_q && path_id_q == prepared_slot_q) &&
      !store_twin_pending && !rd_store_blocked[prepared_slot_q] &&
      prepared_read_addr_q[5+:SetBits] != update_addr_q[5+:SetBits];
  // The overlap window excludes an atomic. Any enabled write byte
  // therefore vetoes the read, independently of the store buffer.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  logic [1:0] write_present;
  assign write_present = {|i_write_mask[7:4], |i_write_mask[3:0]};
  assign overlap_read = overlap_read_candidate && !(|write_present);
  if (Overlap) begin : gen_successor
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        next_grant_q <= 1'b0;
        next_store_q <= 1'b0;
        next_read_q <= 1'b0;
      end else begin
        next_grant_q <= overlap_grant;
        next_store_q <= overlap_store;
        next_read_q <= overlap_read;
      end
      // Sample both candidates in parallel with the write. With no
      // arriving G, no grant of the head or endpoint zero, the selected
      // load remains first. Recheck WB credit after a possible freeze.
      prepared_grant_addr_q <= grant.addr;
      prepared_grant_q <= grant_valid && !grant_is_store && !grant_failure &&
          !ep_grant_valid[0] && !store_grant_head_waiting && !i_g_valid &&
          !(operation_q == GrantOp && ep_grant_valid[grant_ep_q]);
      prepared_read_addr_q <= rd_selected_addr;
      prepared_read_q <= rd_candidate && !store_push && !store_twin_pending;
      prepared_slot_q <= rd_pick;
      next_grant_ep_q <= grant_pick;
    end
  end else begin : gen_serial_successor
    assign prepared_grant_addr_q = '0;
    assign prepared_grant_q = 1'b0;
    assign prepared_read_addr_q = '0;
    assign prepared_read_q = 1'b0;
    assign prepared_slot_q = '0;
    assign next_grant_q = 1'b0;
    assign next_store_q = 1'b0;
    assign next_read_q = 1'b0;
    assign next_grant_ep_q = '0;
  end
  assign array_skip_data = active && (next_store_q || (phase_q == Lookup &&
      (operation_q == StoreOp || operation_q == LookaheadOp))) && !probe_launch;

  assign array_no_bank = array_skip_data &&
      (operation_q == LookaheadOp || (!store_zero[store_head_index] &&
       !store_twin[store_head_index]));

  // Classification consumes registered lookup results. A conflicting
  // endpoint or frozen sector requires a fresh lookup.
  assign local_admit = !local_conflict_q && !request_live && !pending_q &&
      !probe_valid_q && cut_phase_q == CutIdle && i_atomic_protected;
  assign local_decision = active && phase_q == LocalCheck &&
      (local_hit_q ? local_admit :
       (operation_q == SCOp || (!any_live && wb_free && !pending_q && i_atomic_protected)));
  assign local_sc_match = i_reservation_valid && i_reservation_addr == atomic_addr_q &&
      i_reservation_size == atomic_size_q;
`ifdef LOCAL_ATOMIC_DEPENDENCY
  assign o_formal_local = atomic_local_q;
  assign o_formal_phase = phase_q;
  assign o_formal_home_write = active && phase_q == LookupWait && array_valid &&
      operation_q == AtomicWriteOp && atomic_q && !atomic_sc_q && !atomic_local_q;
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      local_hit_q <= 1'b0;
      local_conflict_q <= 1'b0;
      rd_local_retry_q <= '0;
    end else begin
      if (phase_q == LookupWait && array_valid) begin
        local_hit_q <= array_hit && array_state == coherence_pkg::Modified;
        local_conflict_q <= request_live || same_line || lookup_wb_conflict ||
            pending_q || store_push;
        if (operation_q == ReadOp && selected_kind_q == ReadAMO && !(shadow_q && shadow_path_hit))
          rd_local_retry_q[selected_read_q] <= array_hit && array_state == coherence_pkg::Modified;
      end
      // A new read clears its slot's flag from the buffered write's mask, a
      // cycle before the read can reach a lookup or use its retry.
      for (int slot = 0; slot < 8; slot++) if (rd_write_mask[slot]) rd_local_retry_q[slot] <= 1'b0;
    end
  end

`ifdef SNAPSHOT_OWNER_PROOF
  localparam int unsigned FArrSets = CACHE_BYTES / (32 * WAYS);
  localparam int unsigned FArrSetBits = $clog2(FArrSets);
  localparam int unsigned FArrTagBits = ADDR_WIDTH - FArrSetBits - 5;
  localparam int unsigned FArrEntryBits = FArrTagBits + 3;
  logic [WAYS*FArrSets*FArrEntryBits-1:0] f_arr_tags;
  logic [3:0] f_arr_phase;
  logic f_arr_count_valid;
  logic [FArrSetBits-1:0] f_arr_init_set, f_arr_set;
  logic [FArrTagBits-1:0] f_arr_tag;
  logic f_arr_visit;
  logic [WayBits-1:0] f_arr_visit_way;
  logic [FArrEntryBits-1:0] f_arr_tag_rdata0;
  logic f_arr_early_reply;
  logic [WAYS-1:0] f_arr_exclude;
`endif
`ifdef GRANT_OWNER_PROOF
  logic [WAYS*FArrSets*FArrEntryBits-1:0] f_go_copy_tags;
  logic [WAYS*FArrEntryBits-1:0] f_go_copy_rdata;
  logic f_go_hp2_valid;
  logic f_go_init_done;
  logic [ADDR_WIDTH-1:0] f_go_hp2_addr;
`endif
  // RVY: a grant installing the head store record takes the record's tag
  // for each granule the record writes and the grant's tag for the rest; a
  // grant with an error carries none. An atomic's write gives each granule
  // it writes the tag held with it (atomic_wtag_q): a capability atomic's
  // tag on the whole granule it writes, 0 for any other atomic, whose write
  // is data. The write merges into the row its own lookup returns
  // (AtomicWriteOp, LookupWait) or into the held image (LocalMerge), as its
  // data does. A Modified-hit store and a twin present the record's tags and
  // the array applies them under the record's mask.
  if (RVY) begin : gen_ctag
    if (!coherence_pkg::Rvy) begin : gen_rvy_mismatch
      initial $fatal(1, "coherence_l1d: RVY needs FROST_RVY=1");
    end
    logic [1:0] grant_ctag;
    assign grant_ctag = grant_q.error ? 2'b00 : `FROST_COH_CTAG_OF(grant_q);
    logic [1:0] grant_merged;
    cache_tag_merge #(
        .LINE_BYTES(32)
    ) grant_merge (
        .i_old(grant_ctag),
        .i_wtag(pending_ctag_q),
        .i_wstrb(pending_mask_q),
        .o_touched(),
        .o_merged(grant_merged)
    );
    assign grant_store_ctag = selected_grant_store ? grant_merged : grant_ctag;
    cache_tag_merge #(
        .LINE_BYTES(32)
    ) atomic_merge (
        .i_old(phase_q == LookupWait ? array_ctag : image_ctag_q),
        .i_wtag(atomic_wtag_q),
        .i_wstrb(atomic_mask_q),
        .o_touched(),
        .o_merged(atomic_ctag_merged)
    );
    assign atomic_cap_granule = {i_write_hi, i_write_data};
    // An atomic whose line the home granted writes into the row its lookup
    // returns. The image it installs keeps that row's tag on a granule the
    // atomic does not write, and takes the atomic's tag on one it does. (An
    // SC that has lost its reservation stops the cache instead.) The local
    // path's image is checked in gen_ycap_local_proof.
`ifdef LOCAL_ATOMIC_PROOF
`define L1D_ATOMIC_ROW_TAGS
`else
`ifndef SYNTHESIS
`ifndef FORMAL
`define L1D_ATOMIC_ROW_TAGS
`endif
`endif
`endif
`ifdef L1D_ATOMIC_ROW_TAGS
    logic row_merge_q = 1'b0;
    logic [1:0] row_tags_q;
    always_ff @(posedge i_clk) begin
      row_merge_q <= !i_rst && active && phase_q == LookupWait && array_valid &&
          operation_q == AtomicWriteOp && array_hit && array_state == coherence_pkg::Modified &&
          !(atomic_sc_q && !local_sc_match);
      row_tags_q[0] <= (|atomic_mask_q[15:0]) ? atomic_wtag_q[0] : array_ctag[0];
      row_tags_q[1] <= (|atomic_mask_q[31:16]) ? atomic_wtag_q[1] : array_ctag[1];
      if (sim_reset_seen_q && !i_rst && row_merge_q)
        p_atomic_row_tags : assert (image_ctag_q == row_tags_q);
    end
`ifndef FORMAL
    // Between its grant and its write a granted atomic shares the array with
    // probes and reads only. Stores, twins, SCs, prefetches and maintenance
    // wait for it, and no other endpoint is live to be granted.
    always_ff @(posedge i_clk)
      if (sim_reset_seen_q && !i_rst && active && phase_q == LookupWait && array_valid &&
          atomic_granted_q && !atomic_written_q && !atomic_local_q)
        p_atomic_window_operations :
        assert (operation_q == ProbeOp || operation_q == ReadOp || operation_q == AtomicWriteOp);
`endif
    `undef L1D_ATOMIC_ROW_TAGS
`endif
  end else begin : gen_no_ctag
    assign grant_store_ctag = '0;
    assign atomic_ctag_merged = '0;
    assign atomic_cap_granule = '0;
  end
  // RVY: the hit path's other dword and capability tag, from the array.
  logic [63:0] path_hi;
  logic path_ctag;
  // Skip a fast Lookup. Include Idle launches and all three write successors.
  logic array_req_valid;
  assign array_req_valid =
      (active && ((phase_q == Lookup && !pf_skip_q && !store_reuse_q) ||
       next_store_q || next_read_q)) ||
      probe_launch || grant_launch || overlap_grant;
  coherence_array #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .LINE_BYTES(32),
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(WAYS),
      .BIMODAL_INSERT(1'b1),
      .SIM_FAST_MAINT(SIM_FAST_MAINT),
      .HIT_PORT(1'b1),
      .WRITE_OVERLAP(Overlap),
      .RVY(RVY)
  ) array (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .o_init_done(),
      .i_req_valid(array_req_valid),
      .o_req_ready(array_ready),
      .i_req_addr(Overlap ? registered_addr : array_request_addr),
      .i_req_launch(Overlap && phase_q == Idle),
      .i_launch_addr(direct_addr),
      .i_req_exclude(exclude),
      .i_req_visit(phase_q != Idle && operation_q == MaintOp && !maint_line_q),
      .i_req_way(maint_way_q),
      .i_req_skip_data_on_hit(array_skip_data),
      .i_req_data_if_modified(phase_q == Idle ? probe_priority || !GRANT_LAUNCH :
          operation_q == ProbeOp),
      .i_req_snapshot(phase_q == Idle ?
          probe_priority && probe_in.opcode == coherence_pkg::ProbeSnapshot : probe_snapshot),
      // A CPU read uses data only on a hit; its miss decision follows the
      // tag result. A grant needs the replaced line's data only to freeze a
      // Modified victim.
      .i_req_data_if_hit((phase_q != Idle && operation_q == ReadOp) || next_read_q),
      .i_req_data_if_victim_modified(phase_q == Idle ? GRANT_LAUNCH && !probe_priority :
          grant_window || (!next_lookup && (operation_q == GrantOp || operation_q == TwinOp))),
      // A resident hint is not a CPU access and keeps the line's age, and a
      // shadow lookup leaves the age to the hit path.
      .i_req_no_touch((StreamEnabled && phase_q != Idle && operation_q == PrefetchOp) ||
          shadow_req),
      .i_req_tags_only(shadow_req),
      .i_req_no_bank(array_no_bank),
      .o_resp_no_bank(array_resp_no_bank),
`ifdef STORE_BANK_PROOF
      .o_f_row_tainted(f_row_tainted),
      .o_f_store_tags(f_store_tags),
`endif
`ifdef SNAPSHOT_OWNER_PROOF
      .o_f_tags(f_arr_tags),
      .o_f_arr_phase(f_arr_phase),
      .o_f_count_valid(f_arr_count_valid),
      .o_f_init_set(f_arr_init_set),
      .o_f_set(f_arr_set),
      .o_f_tag(f_arr_tag),
      .o_f_visit(f_arr_visit),
      .o_f_visit_way(f_arr_visit_way),
      .o_f_tag_rdata0(f_arr_tag_rdata0),
      .o_f_early_reply(f_arr_early_reply),
      .o_f_exclude(f_arr_exclude),
`endif
`ifdef GRANT_OWNER_PROOF
      .o_f_copy_tags(f_go_copy_tags),
      .o_f_copy_rdata(f_go_copy_rdata),
      .o_f_hp2_valid(f_go_hp2_valid),
      .o_f_init_done(f_go_init_done),
      .o_f_hp2_addr(f_go_hp2_addr),
`endif
      .o_resp_valid(array_valid),
      .i_resp_ready(phase_q == LookupWait),
      .o_resp_hit(array_hit),
      .o_resp_available(array_available),
      .o_resp_way(array_way),
      .o_resp_addr(array_addr),
      .o_resp_state(array_state),
      .o_resp_home_current(array_home_current),
      .o_resp_data_valid(array_data_valid),
      .o_resp_data(array_data),
      .i_update_valid(active && array_update_phase),
      .o_update_ready(update_ready),
      .o_update_done(update_done),
      .i_update_addr(update_addr_q),
      .i_update_way(way_q),
      .i_update_state(state_q),
      .i_update_home_current(operation_q == ProbeOp && probe_snapshot),
      .i_update_insert(operation_q == GrantOp || operation_q == TwinOp),
      .i_update_touch(grant_touch_q),
      .i_update_mask(update_mask_q),
      .i_update_data(image_q),
      .i_update_ctag(RVY ? image_ctag_q : 2'b00),
      .i_hp_valid(path_offer || hint_port_offer),
      .i_hp_addr(PrefetchPort && !path_req_q ? hint_addr_q : path_addr_q),
      .i_hp_no_touch(PrefetchPort && !path_req_q),
      .o_hp_ready(path_ready),
      .o_hp_hit(path_hit),
      .o_hp_dword(path_dword),
      .o_hp_data(path_data),
      .o_resp_ctag(array_ctag),
      // RVY: the hit path's other dword and tag, valid with o_hp_data.
      .o_hp_hi(path_hi),
      .o_hp_ctag(path_ctag),
      .o_hp_dword_hi(path_dword_hi),
      .o_hp_dword_ctag(path_dword_ctag),
      .o_tag_init(arr_tag_init),
      .o_tag_init_set(arr_tag_init_set),
      .o_tag_init_bulk(arr_tag_init_bulk),
      .o_tag_update(arr_tag_update)
  );

  // Probe page filter (see the cache README, Probe page filter). The filter
  // mirrors tag validity from the array's tag writes and compares the live
  // request endpoints, store records and write-back slots with the probe's
  // page. A ProbeSnapshot, or a ProbeRead recalling a victim, whose page the
  // filter clears is answered at capture: ProbeAck, Invalid, no data, with
  // no array lookup, and probe_valid_q stays clear, so the hit path keeps
  // running. Atomics, LR reservations, maintenance, owed twins and cuts take
  // the full path, as do ProbeInvalidate and CheckSC. The filter's answer
  // reaches only flip-flop inputs. The Idle launch of a snapshot or read is
  // skipped only in defer mode, a register the previous such probe's answer
  // sets, so o_p_ready and the launch see no new logic but that bit; a
  // deferred probe the filter does not clear launches from Lookup a cycle
  // later, as one captured while the array is busy does.
  // A single-set geometry has no page bits to hash; it keeps the full path.
  localparam bit ProbeFilter = PROBE_FILTER != 0 && Sets >= 2;
  localparam bit ProbeFilterActive = PROBE_FILTER >= 2;
  localparam int unsigned FilterBucketBits = SetBits < 8 ? SetBits : 8;
  localparam int unsigned FilterEntries = MISSES + STORE_RECORDS + 2;
  logic pf_clear, pf_eligible, pf_verdict;
  logic [FilterEntries-1:0] pf_live;
  logic [FilterEntries-1:0][ADDR_WIDTH-13:0] pf_live_page;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_pf_endpoint
    assign pf_live[ep] = live[ep];
    if (ep == 0) begin : gen_zero
      assign pf_live_page[ep] = acquisition_q.addr[ADDR_WIDTH-1:12];
    end else begin : gen_load
      assign pf_live_page[ep] = ld_line_q[ep][ADDR_WIDTH-6:7];
    end
  end
  for (genvar record = 0; record < STORE_RECORDS; record++) begin : gen_pf_record
    assign pf_live[MISSES+record] = store_valid[record];
    assign pf_live_page[MISSES+record] = store_addr[record][ADDR_WIDTH-1:12];
  end
  for (genvar slot = 0; slot < 2; slot++) begin : gen_pf_put
    assign pf_live[MISSES+STORE_RECORDS+slot] = wb_live[slot];
    assign pf_live_page[MISSES+STORE_RECORDS+slot] = wb_addr[slot][ADDR_WIDTH-1:12];
  end
  if (ProbeFilter) begin : gen_page_filter
    // Vivado synthesizes the filter as its own block, so its logic stays out
    // of the controller's cones.
`ifdef FROST_VIVADO_SYNTH
    (* keep_hierarchy = "yes" *)
`endif
    coherence_l1d_page_filter #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .SETS(Sets),
        .WAYS(WAYS),
        .OFFSET_BITS(5),
        .BUCKET_BITS(FilterBucketBits),
        .COUNT_BITS(PROBE_FILTER_COUNT_BITS),
        .ENTRIES(FilterEntries),
        .SIM_FAST_INIT(SIM_FAST_MAINT)
    ) filter (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_init(arr_tag_init),
        .i_init_bulk(arr_tag_init_bulk),
        .i_init_set(arr_tag_init_set),
        .i_tag_write(arr_tag_update),
        .i_tag_way(way_q),
        .i_tag_addr(update_addr_q),
        .i_tag_valid(state_q != coherence_pkg::Invalid),
        .i_live(pf_live),
        .i_live_page(pf_live_page),
        .i_query_addr(probe_in.addr),
        .o_query_clear(pf_clear),
        .o_ready()
    );
  end else begin : gen_no_page_filter
    assign pf_clear = 1'b0;
  end
  assign pf_read_opcode = probe_in.opcode == coherence_pkg::ProbeSnapshot ||
      probe_in.opcode == coherence_pkg::ProbeRead;
  assign pf_eligible = ProbeFilter && active &&
      (probe_in.opcode == coherence_pkg::ProbeSnapshot ||
       (probe_in.opcode == coherence_pkg::ProbeRead &&
        probe_in.reason == coherence_pkg::Replace)) &&
      !atomic_q && !atomic_write_q && !maint_q && !i_maint_valid && !i_reservation_valid &&
      !twin_owed && !store_twin_pending && cut_phase_q == CutIdle;
  // A stop freezes Lookup. Keep its cancellation until the controller
  // advances, even if R has already accepted the reply.
  assign pf_fast_q = pf_skip_q && pf_reply_q;
  assign pf_verdict = pf_eligible && pf_clear;
  assign pf_take = ProbeFilterActive && probe_capture && pf_defer_q && pf_verdict;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pf_defer_q <= 1'b0;
      pf_skip_q  <= 1'b0;
      pf_reply_q <= 1'b0;
    end else begin
      if (active) pf_skip_q <= pf_take;
      if (pf_take) pf_reply_q <= 1'b1;
      else if (o_r_valid && i_r_ready) pf_reply_q <= 1'b0;
      if (probe_capture && pf_read_opcode) pf_defer_q <= ProbeFilterActive && pf_verdict;
    end
  end
  assign o_probe_filter_events.would_skip = probe_capture && pf_verdict;
  assign o_probe_filter_events.skipped = pf_take;
  assign o_probe_filter_events.forced = ProbeFilter && probe_capture && pf_read_opcode && !pf_take;
`ifndef SYNTHESIS
`ifndef FORMAL
  if (ProbeFilter) begin : gen_pf_report
    longint unsigned pf_would_skip_count, pf_skipped_count, pf_forced_count;
    always @(posedge i_clk)
      if (i_rst) begin
        pf_would_skip_count <= 0;
        pf_skipped_count <= 0;
        pf_forced_count <= 0;
      end else begin
        pf_would_skip_count <= pf_would_skip_count + longint'(o_probe_filter_events.would_skip);
        pf_skipped_count <= pf_skipped_count + longint'(o_probe_filter_events.skipped);
        pf_forced_count <= pf_forced_count + longint'(o_probe_filter_events.forced);
      end
    final
      if (pf_would_skip_count + pf_forced_count != 0)
        $display("L1D probe filter: would_skip=%0d skipped=%0d forced=%0d",
                 pf_would_skip_count, pf_skipped_count, pf_forced_count);
  end
`endif
`endif
`ifdef PROBE_FILTER_PROOF
  // A filter answer replies to a snapshot or victim-recall read only, never
  // owns the controller, and leaves the cut untouched.
  always @(posedge i_clk)
    if (!i_rst && pf_take) begin
      p_pf_opcode : assert (probe_in.opcode == coherence_pkg::ProbeSnapshot ||
          (probe_in.opcode == coherence_pkg::ProbeRead &&
           probe_in.reason == coherence_pkg::Replace));
      p_pf_no_cut : assert (!o_cut_hold && !o_cut_admit_valid && cut_phase_q == CutIdle);
      p_pf_no_launch : assert (!probe_launch && !o_r_valid && !probe_valid_q && !arr_tag_update);
      p_pf_no_match : assert (!wb_match);
    end
  // A ProbeInvalidate always takes the full path and its cut.
  always @(posedge i_clk)
    if (!i_rst && probe_capture && probe_in.opcode == coherence_pkg::ProbeInvalidate)
      p_pf_invalidate_cut : assert (!pf_take && o_cut_hold && o_cut_admit_valid);
  // The answer is the next cycle's reply, and the array sees no request then.
  always @(posedge i_clk)
    if (!i_rst && $past(!i_rst && pf_take)) begin
      p_pf_reply : assert (o_r_valid && pf_reply_q && pf_fast_q && !probe_valid_q &&
          phase_q == Lookup && reply_q.opcode == coherence_pkg::ProbeAck &&
          reply_q.state == coherence_pkg::Invalid && !reply_q.data_valid);
      p_pf_no_lookup : assert (!array_req_valid);
    end
  // Fairness: after a reply accepted while local work is ready, local work
  // gets an Idle selection that P does not hold, or is already running in the
  // controller, before another such reply is accepted. This covers a filter
  // reply that R accepts after its Lookup cycle while the next probe waits.
  logic f_pf_open, f_pf_busy, f_pf_owed, f_pf_passed_q;
  assign f_pf_open = active && phase_q == Idle && !probe_valid_q && !probe_priority;
  assign f_pf_busy = active && phase_q != Idle && operation_q != ProbeOp;
  assign f_pf_owed = active && o_r_valid && i_r_ready && local_ready && !f_pf_open && !f_pf_busy;
  always @(posedge i_clk)
    if (i_rst) f_pf_passed_q <= 1'b0;
    else if (!active || f_pf_open || f_pf_busy) f_pf_passed_q <= 1'b0;
    else if (f_pf_owed) f_pf_passed_q <= 1'b1;
  always @(posedge i_clk)
    if (!i_rst && f_pf_owed) p_pf_turn : assert (!f_pf_passed_q);
  // A stopped controller gives no turn: a stop can freeze the filter's
  // Lookup cycle, and its reply must not then start a turn outside Idle.
  always @(posedge i_clk)
    if (!i_rst && $past(!i_rst && !active)) p_pf_stop_turn : assert (!local_turn_q);
  always @(posedge i_clk)
    if (!i_rst) begin
      c_pf_take : cover (pf_take);
      c_pf_reply_accept : cover (pf_reply_q && o_r_valid && i_r_ready);
      // A filter reply accepted after its Lookup cycle while P waits.
      c_pf_late_turn : cover (pf_reply_q && !pf_fast_q && o_r_valid && i_r_ready &&
          phase_q == Idle && probe_priority && local_ready);
    end
`endif

  // Each read slot captures from one local source selection. Controller
  // answers take priority over the hit path, which takes priority over a
  // failed-read clear. Controller sources occupy distinct phases.
  logic capture_array_read;
`ifdef READ_CAPTURE_PROOF
  logic [7:0] capture_exact, attached_service_slots;
  logic capture_reset_seen_q = 1'b0;
  wire install_class_exact = install_read_q == (phase_q == UpdateWait &&
      operation_q == GrantOp && grant_ep_q == '0 && !selected_grant_store && !acquisition_sc_q);
  for (genvar slot = 0; slot < 8; slot++) begin : gen_attached_service_exact
    assign attached_service_slots[slot] = grant_service && grant_attached[slot] &&
        rd_valid_q[slot] && !rd_ready_q[slot] && rd_kind_q[slot] == ReadLoad &&
        rd_complete[slot] && grant_answer_slots[slot] &&
        (rd_ready_next[slot] || (bypass_valid && bypass_id == 3'(slot)));
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) capture_reset_seen_q <= 1'b1;
    else if (Overlap && !active && !i_fatal_stop && !o_fatal) capture_reset_seen_q <= 1'b0;
    if (capture_reset_seen_q)
      p_read_install_class : assert (install_class_exact &&
          (!Overlap || !active || phase_q != UpdateWait || operation_q == MaintOp ||
           update_done || $past(active && array_update_phase && update_ready && |update_mask_q)) &&
          (!next_grant_q || (update_done && !install_read_q && next_grant_ep_q != '0)) &&
          (!install_read_q || (retiring.op == GrantOp && retiring.ep == '0 && !retiring.store)));
  end
  always_comb
    p_read_capture_exact : assert (!install_class_exact ||
        ((&capture_exact) && (!grant_attached_service ||
         ((|attached_service_slots) && (!grant_prefetch_q || !read_fill)))));
`endif
  // RVY: each read slot's other dword and capability tag, {tag, dword},
  // captured with its data (gen_cap_capture below), and the hit path's
  // (path_hi, path_ctag, declared above the array).
  logic [64:0] rd_cap_q[8];
  if (RVY) begin : gen_cap_read
`ifdef READ_CAPTURE_PROOF
    logic [7:0] cap_capture_exact;
    // Under the same class condition as the data's (p_read_capture_exact).
    always_comb p_read_cap_capture_exact : assert (!install_class_exact || (&cap_capture_exact));
`endif
  end else begin : gen_no_cap_read
    for (genvar slot = 0; slot < 8; slot++) begin : gen_slot
      assign rd_cap_q[slot] = '0;
    end
  end
  // RVY: a read the response bypass answers (bypass_data) takes its other
  // dword and tag from the same source: the grant answering on acceptance,
  // the hit path's stage 3, the captured grant, the local atomic image or the
  // array's row.
  logic [64:0] bypass_cap;
  if (RVY) begin : gen_bypass_cap
    logic [1:0] fill_tags, accept_tags;
    logic [4:0] fill_addr, hit_addr;
    assign accept_tags = grant_other.error ? 2'b00 : `FROST_COH_CTAG_OF(grant_other);
    assign fill_tags = grant_q.error ? 2'b00 : `FROST_COH_CTAG_OF(grant_q);
    assign fill_addr = rd_addr_q[fill_read_slot][4:0];
    assign hit_addr = rd_addr_q[selected_read_q][4:0];
    assign bypass_cap = grant_bypass_cand ?
        {accept_tags[grant_word_offset[1]],
         grant_other.data[64*{grant_word_offset[1], !grant_word_offset[0]}+:64]} :
        bypass_cand_path ? {path_dword_ctag, path_dword_hi} :
        bypass_cand_fill ?
        {fill_tags[fill_addr[4]], grant_q.data[64*{fill_addr[4], !fill_addr[3]}+:64]} :
        (phase_q == LocalReadReady ?
         {image_ctag_q[atomic_addr_q[4]], image_q[64*{atomic_addr_q[4], !atomic_addr_q[3]}+:64]} :
         {array_ctag[hit_addr[4]], array_data[64*{hit_addr[4], !hit_addr[3]}+:64]});
`ifndef SYNTHESIS
`ifndef FORMAL
    // The answered dword, its other dword and its tag are one granule of one
    // source at the answered read's address. The sources are compared without
    // the selection, so a selection that gives the dword a source its
    // capability half does not have, or the reverse, matches none of them.
    localparam int unsigned AnswerSources = 5;
    logic [4:3] answer_dword;
    logic [128:0] answer_source[AnswerSources];
    logic [AnswerSources-1:0] answer_match;
    function automatic logic [128:0] sector_granule(
        input logic [255:0] data, input logic [1:0] tags, input logic [4:3] dword);
      return {tags[dword[4]], data[64*{dword[4], !dword[3]}+:64], data[64*dword+:64]};
    endfunction
    assign answer_dword = rd_addr_q[bypass_id][4:3];
    assign answer_source[0] = sector_granule(grant_other.data, accept_tags, answer_dword);
    assign answer_source[1] = {path_dword_ctag, path_dword_hi, path_dword};
    assign answer_source[2] = sector_granule(grant_q.data, fill_tags, answer_dword);
    assign answer_source[3] = sector_granule(image_q, image_ctag_q, answer_dword);
    assign answer_source[4] = sector_granule(array_data, array_ctag, answer_dword);
    for (genvar source = 0; source < AnswerSources; source++) begin : gen_answer_match
      assign answer_match[source] = {bypass_cap, bypass_data} == answer_source[source];
    end
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && !i_rst && bypass_valid)
        p_bypass_cap_source : assert (|answer_match);
    end
`endif
`endif
  end else begin : gen_no_bypass_cap
    assign bypass_cap = '0;
  end
  // The response register loads both outputs with RVY (FROST_COH_RVY_ONLY).
  if (!coherence_pkg::Rvy) begin : gen_no_cap_out
    assign o_read_hi   = '0;
    assign o_read_ctag = 1'b0;
  end
  always_comb begin
    capture_array_read = 1'b0;
    case (operation_q)
      ProbeOp, GrantOp, StoreOp, LookaheadOp, TwinOp, PrefetchOp,
          AtomicWriteOp, MaintOp, SCOp: begin
      end
      default: capture_array_read = 1'b1;
    endcase
  end
  wire capture_array_base = active && phase_q == LookupWait && array_valid &&
      capture_array_read && !shadow_q && selected_kind_q != ReadAMO && array_hit;
  for (genvar slot = 0; slot < 8; slot++) begin : gen_read_capture
    logic grant_capture, array_capture, local_capture, path_capture, fail_capture, early_valid;
    (* keep = "true" *) logic [1:0] array_capture_half;
    logic [63:0] early_data, array_word, capture_next;
    assign grant_capture = grant_answer_slots[slot] ||
        (install_read && acquisition_read_q == 3'(slot));
    assign array_capture = capture_array_base && (selected_read_q == 3'(slot) ||
        (operation_q == ReadOp && selected_kind_q == ReadLoad && !merge_blocked_q &&
         merge_slot[slot]));
    assign array_capture_half = {2{array_capture}};
    assign local_capture = active && phase_q == LocalReadReady && atomic_read_q == 3'(slot);
    assign path_capture = s4_valid_q && s4_slot_q == 3'(slot);
    assign fail_capture = fail_clear_q && fail_clear_slot_q == 3'(slot);
    assign early_valid = grant_capture || local_capture || path_capture || fail_capture;
    assign early_data = local_capture ? image_q[64*atomic_addr_q[4:3]+:64] :
        grant_capture ? grant_q.data[64*rd_addr_q[slot][4:3]+:64] :
        path_capture ? path_data : 64'd0;
    assign array_word = array_data[64*rd_addr_q[slot][4:3]+:64];
    assign capture_next[31:0] = array_capture_half[0] ? array_word[31:0] :
        (early_valid ? early_data[31:0] : rd_data_q[slot][31:0]);
    assign capture_next[63:32] = array_capture_half[1] ? array_word[63:32] :
        (early_valid ? early_data[63:32] : rd_data_q[slot][63:32]);
`ifdef STORE_BANK_PROOF
    assign f_array_capture[slot] = array_capture;
    assign f_local_capture[slot] = local_capture;
`endif
    always_ff @(posedge i_clk) begin
      if (i_rst) rd_data_q[slot] <= '0;
      else rd_data_q[slot] <= capture_next;
    end
    // RVY: the slot's other dword and tag (rd_cap_capture). Each source of
    // the data gives both from the same image: the hit path's row, the
    // grant, the array's row, or the local atomic image. A failed read
    // clears them with the data.
    if (RVY) begin : gen_cap_capture
      logic [1:0] other_dword, local_other_dword;
      logic [1:0] grant_tags;
      logic [64:0] cap_early, cap_next;
      assign other_dword = {rd_addr_q[slot][4], !rd_addr_q[slot][3]};
      assign local_other_dword = {atomic_addr_q[4], !atomic_addr_q[3]};
      assign grant_tags = grant_q.error ? 2'b00 : `FROST_COH_CTAG_OF(grant_q);
      // The data's selection (capture_next): the array's row, else the early
      // source in its order (local image, grant, hit path, failure as zero).
      assign cap_early = local_capture ?
          {image_ctag_q[atomic_addr_q[4]], image_q[64*local_other_dword+:64]} :
          grant_capture ? {grant_tags[rd_addr_q[slot][4]], grant_q.data[64*other_dword+:64]} :
          path_capture ? {path_ctag, path_hi} : 65'd0;
      assign cap_next = array_capture ?
          {array_ctag[rd_addr_q[slot][4]], array_data[64*other_dword+:64]} :
          (early_valid ? cap_early : rd_cap_q[slot]);
      always_ff @(posedge i_clk) begin
        if (i_rst) rd_cap_q[slot] <= '0;
        else rd_cap_q[slot] <= cap_next;
      end
`ifdef READ_CAPTURE_PROOF
      // The same reference as the data's, for the other dword and the tag.
      logic [64:0] reference_cap;
      always_comb begin
        reference_cap = rd_cap_q[slot];
        if (fail_clear_q && fail_clear_slot_q == 3'(slot)) reference_cap = '0;
        if (s4_valid_q && s4_slot_q == 3'(slot)) reference_cap = {path_ctag, path_hi};
        // A grant answer, in the grant's Lookup or launched LookupWait, ahead
        // of the phase case, as the data's reference has it.
        if (grant_answer_slots[slot])
          reference_cap = {grant_tags[rd_addr_q[slot][4]], grant_q.data[64*other_dword+:64]};
        if (active) begin
          case (phase_q)
            LookupWait:
            if (array_valid) begin
              case (operation_q)
                ProbeOp, GrantOp, StoreOp, LookaheadOp, TwinOp, PrefetchOp,
                    AtomicWriteOp, MaintOp, SCOp: begin
                end
                default:
                if (!(shadow_q && shadow_path_hit) && selected_kind_q != ReadAMO && array_hit &&
                    ((selected_read_q == 3'(slot) && !shadow_q) || merge_hit_slots[slot]))
                  reference_cap =
                      {array_ctag[rd_addr_q[slot][4]], array_data[64*other_dword+:64]};
              endcase
            end
            LocalReadReady:
            if (atomic_read_q == 3'(slot))
              reference_cap =
                  {image_ctag_q[atomic_addr_q[4]], image_q[64*local_other_dword+:64]};
            UpdateWait:
            if (update_complete && operation_q == GrantOp && !selected_grant_store &&
                grant_ep_q == '0 && !acquisition_sc_q && acquisition_read_q == 3'(slot))
              reference_cap = {grant_tags[rd_addr_q[slot][4]], grant_q.data[64*other_dword+:64]};
            default: begin
            end
          endcase
        end
        if (i_rst) reference_cap = '0;
        gen_cap_read.cap_capture_exact[slot] = reference_cap == (i_rst ? 65'd0 : cap_next) &&
            !(grant_answer_slots[slot] && (array_capture || local_capture));
      end
`endif
    end
`ifdef READ_CAPTURE_PROOF
    // The reference follows the controller's procedural assignment order.
    logic [63:0] reference_data;
    always_comb begin
      reference_data = rd_data_q[slot];
      if (fail_clear_q && fail_clear_slot_q == 3'(slot)) reference_data = '0;
      if (s4_valid_q && s4_slot_q == 3'(slot)) reference_data = path_data;
      // Each answered slot selects its own dword of the captured grant, in
      // the grant's Lookup or launched LookupWait, ahead of the phase case.
      if (grant_answer_slots[slot])
        reference_data = grant_q.data[64*rd_addr_q[slot][4:3]+:64];
      if (active) begin
        case (phase_q)
          LookupWait:
          if (array_valid) begin
            case (operation_q)
              ProbeOp, GrantOp, StoreOp, LookaheadOp, TwinOp, PrefetchOp,
                  AtomicWriteOp, MaintOp, SCOp: begin
              end
              default:
              if (!(shadow_q && shadow_path_hit) && selected_kind_q != ReadAMO && array_hit &&
                  ((selected_read_q == 3'(slot) && !shadow_q) || merge_hit_slots[slot]))
                reference_data = array_data[64*rd_addr_q[slot][4:3]+:64];
            endcase
          end
          LocalReadReady:
          if (atomic_read_q == 3'(slot))
            reference_data = image_q[64*atomic_addr_q[4:3]+:64];
          UpdateWait:
          if (update_complete && operation_q == GrantOp && !selected_grant_store &&
              grant_ep_q == '0 && !acquisition_sc_q && acquisition_read_q == 3'(slot))
            reference_data = grant_q.data[64*rd_addr_q[slot][4:3]+:64];
          default: begin
          end
        endcase
      end
      if (i_rst) reference_data = '0;
      // A grant answer never meets another controller capture of its slot,
      // so the one-hot select needs no further priority among them.
      capture_exact[slot] = reference_data == (i_rst ? 64'd0 : capture_next) &&
          !(grant_answer_slots[slot] && (array_capture || local_capture));
    end
`endif
  end

  // ===========================================================================
  // Hit path
  // ===========================================================================
  // A new load is offered to the array's hit port in the cycle after it
  // arrives (stage 1), from registers. The port reads a copy of the tags and
  // every way's row of the load's set on one edge, so a hit answers from one
  // image of the array: stage 2 compares the tags, stage 3 selects the dword,
  // and stage 4 completes the read's slot, whose response then leaves like
  // any other. The controller keeps every other job. A read that it selects
  // while the hit path holds it gets a shadow lookup, which reads tags only
  // and answers nothing when either lookup hits. The direct_shadow block
  // below can start GetS two cycles earlier on an ordinary load miss.
  // Retry a bank refusal from a non-read controller lookup when the next
  // cycle has no new request; a read lookup falls back to the controller so
  // delayed hit-path retries do not disturb read merges or multi-stream
  // selection. A newly allocated read always replaces the retained offer.
  always_ff @(posedge i_clk) begin
    if (i_rst) path_req_q <= 1'b0;
    else if (i_read_valid) path_req_q <= i_read_kind == ReadLoad;
    else path_req_q <= path_offer && !path_ready && phase_q == LookupWait &&
        operation_q != ReadOp;
    if (i_read_valid) begin
      path_id_q <= i_read_id;
      path_addr_q <= i_address;
    end
  end
  // Only an initial hit-port lookup may pass a disjoint partial store.
  // Sample the masks with the request. A simultaneous store or zero twin
  // may change them on that edge, so retain sector exclusion in that case
  // and on any retry. Controller reads, attachments and merges keep their
  // sector interlocks, including after a hit-port miss.
  function automatic logic blocks_load(input logic [7:0] mask, input logic [4:0] addr,
                                       input logic [2:0] size);
    case (size)
      3'd0: blocks_load = mask[addr[4:2]];
      3'd1: blocks_load = addr[0] || mask[addr[4:2]];
      3'd2: blocks_load = |addr[1:0] || mask[addr[4:2]];
      3'd3: blocks_load = |addr[2:0] || |mask[{addr[4:3], 1'b0}+:2];
      default: blocks_load = 1'b1;
    endcase
  endfunction
  logic [STORE_RECORDS-1:0] path_conflict;
  logic path_clear_q;
  for (genvar s = 0; s < STORE_RECORDS; s++) begin : gen_path_conflict
    assign path_conflict[s] = store_valid[s] &&
        i_address[5+:RdBlockBits] == store_addr[s][5+:RdBlockBits] &&
        blocks_load(store_word_mask[s], i_address[4:0], i_read_size);
  end
  // Isolate the early store-conflict check so i_read_valid enters only the
  // final LUT feeding path_clear_q.
  (* keep = "true" *) wire path_conflict_free;
  assign path_conflict_free = !store_push && !store_twin_alloc && !(|path_conflict);
  always_ff @(posedge i_clk) path_clear_q <= i_read_valid && path_conflict_free;

  // These sector holds apply to both initial and retained offers.
  // A retained offer can outlive the lower zero write. Its upper sector
  // stays blocked even before the store buffer allocates the twin.
  (* keep = "true" *) logic [3:0] path_sector_match;
  always_comb begin
    path_sector_match[0] = path_addr_q[5+:18] == atomic_addr_q[5+:18];
    for (int slot = 0; slot < 2; slot++)
      path_sector_match[1+slot] = path_addr_q[5+:18] == wb_addr[slot][5+:18];
    path_sector_match[3] = path_addr_q[5+:18] == store_twin_addr[5+:18];
    path_blocked = (rd_store_blocked[path_id_q] && !path_clear_q) ||
        |(path_sector_match & {store_twin_pending, wb_live, atomic_q});
  end
  // Stage-1 early same-line attachment: while the controller is busy
  // (phase_q != Idle, so read selection cannot launch path_id_q on the same
  // cycle), a newly arriving unblocked load whose sector already has a pending
  // pre-grant non-store endpoint (or a demand load acquiring that sector on
  // this cycle) attaches directly instead of entering the hit port or running
  // a redundant controller lookup. Speculative endpoints wait for their first
  // lookup attachment (ld_pf_attached_q) so the stream detector still sees
  // demand on the sector. As merging does, the attachment leaves out the slot
  // of the read under service: once the hit path answers a shadow lookup's
  // read, that slot can take a new read before the lookup ends.
  assign path_acquire_match = Multi && active && phase_q == Acquire &&
      operation_q == ReadOp && acq_ep_q != '0 && !grant_retry_q && acquire_ready &&
      path_addr_q[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5];
  always_comb begin
    path_attach_match = '0;
    path_attach_ep = path_acquire_match ? acq_ep_q : '0;
    if (Multi) begin
      for (int ep = 1; ep < MISSES; ep++) begin
        if (live[ep] && !ep_store[ep] && !ld_granted_q[ep] && !ep_grant_valid[ep] &&
            (!ld_prefetch_q[ep] || ld_pf_attached_q[ep]) &&
            path_addr_q[ADDR_WIDTH-1:5] == ld_line_q[ep]) begin
          path_attach_match[ep] = 1'b1;
          path_attach_ep = EpBits'(ep);
        end
      end
    end
  end
  assign path_attach = Multi && path_req_q && active && phase_q != Idle &&
      !probe_valid_q && !rd_owned[path_id_q] && !path_blocked && !rd_store_blocked[path_id_q] &&
      !(operation_q == ReadOp && path_id_q == selected_read_q) &&
      ((|path_attach_match) || path_acquire_match);
  assign path_attach_slots = path_attach ? 8'd1 << path_id_q : 8'd0;
  assign path_offer = path_req_q && active && !probe_valid_q && !rd_owned[path_id_q] &&
      !path_blocked && !path_attach;
  assign path_take = path_offer && path_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      s2_valid_q <= 1'b0;
      s3_valid_q <= 1'b0;
      s4_valid_q <= 1'b0;
      store_stream_q <= 1'b0;
    end else begin
      s2_valid_q <= path_take;
      s3_valid_q <= s2_valid_q;
      s4_valid_q <= s3_valid_q && path_hit && !bypass_path_s3;
      store_stream_q <= ((request_live && acquisition_store_q) ||
          (|(live[EpSlots-1:1] & ep_store[EpSlots-1:1]))) && |store_count[2:1];
    end
    s2_slot_q <= path_id_q;
    s2_line_q <= path_addr_q[ADDR_WIDTH-1:5];
    s3_slot_q <= s2_slot_q;
    s3_line_q <= s2_line_q;
    s4_slot_q <= s3_slot_q;
  end
  // The hit path holds a slot from its stage-3 hit until its answer.
  // Keep the hit slot decode independent of the grant response ID.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  wire [7:0] hit_slot;
  assign hit_slot = s3_valid_q ? 8'd1 << s3_slot_q : 8'd0;
  assign path_owned = (path_hit ? hit_slot : 8'd0) |
      (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0);
  // Defer early shadow lookups for an offered load and its stage-2 tag check
  // when at least four store records are occupied, a store-miss stream is
  // active (registered in store_stream_q), or a buffered store is known to
  // miss while hit-path confidence is high; dropped offers and hit-port misses
  // stay queued for ordinary selection. Otherwise, selection can overlap an
  // early shadow lookup. Mirror store-count occupancy into dedicated 1-bit
  // flops so read selection stays off store_buffer's high-fanout counter net
  // and endpoint cones.
  logic [StoreCountBits-1:0] path_store_count_next;
  (* keep = "true" *) logic path_store_nonzero_q;
  (* keep = "true" *) logic path_store_four_q;
  (* keep = "true" *) logic path_store_defer;
  assign path_store_count_next = store_count +
      StoreCountBits'((store_push && !store_combined) || store_twin_alloc) -
      StoreCountBits'(store_pop);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      path_store_nonzero_q <= 1'b0;
      path_store_four_q    <= 1'b0;
    end else begin
      path_store_nonzero_q <= path_store_count_next != '0;
      path_store_four_q    <= path_store_count_next >= StoreCountBits'(4);
    end
  end
`ifdef FROST_SIM_ASSERTIONS
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst)
      p_path_store_occ_mirror :
      assert (path_store_nonzero_q == pending_q &&
          path_store_four_q == (store_count >= StoreCountBits'(4)));
`endif
  // Track recent hit-path misses during pending store misses so deferral
  // pauses early shadow lookups while hits continue and releases them after
  // 2**(PATH_CONF_BITS-1) store-miss-coincident misses; a hit reloads all-1s.
  localparam int unsigned PathConfMsb = PATH_CONF_BITS - 1;
  logic [PATH_CONF_BITS-1:0] path_hit_conf_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) path_hit_conf_q <= '1;
    else if (s3_valid_q) begin
      if (path_hit) path_hit_conf_q <= '1;
      else if (pending_miss_q && path_hit_conf_q[PathConfMsb])
        path_hit_conf_q <= path_hit_conf_q - PATH_CONF_BITS'(1);
    end
  end
  assign path_store_defer =
      (path_store_nonzero_q && pending_miss_q && path_hit_conf_q[PathConfMsb]) ||
      path_store_four_q || store_stream_q || read_masked_defer_q;
  assign path_select_owned = path_owned | (path_store_defer ?
      ((path_req_q ? 8'd1 << path_id_q : 8'd0) |
       (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0)) : 8'd0);
  // A read's first Lookup cycle decides from the stage registers whether its
  // lookup is a shadow, since the array takes the request flags in that cycle.
  assign first_lookup = phase_q == Lookup && prev_idle_q && operation_q == ReadOp;
  assign shadow_now = first_lookup && ((s2_valid_q && s2_slot_q == selected_read_q) ||
      (s3_valid_q && path_hit && s3_slot_q == selected_read_q) ||
      (s4_valid_q && s4_slot_q == selected_read_q));
  assign shadow_req = first_lookup ? shadow_now :
      shadow_q && phase_q == Lookup && operation_q == ReadOp;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      prev_idle_q <= 1'b0;
      shadow_q <= 1'b0;
      path_hit_q <= 1'b0;
    end else begin
      prev_idle_q <= phase_q == Idle;
      if (phase_q == Idle || next_lookup) begin
        shadow_q <= 1'b0;
        path_hit_q <= 1'b0;
      end else if (first_lookup) begin
        shadow_q <= shadow_now;
        path_hit_q <= (s3_valid_q && path_hit && s3_slot_q == selected_read_q) ||
            (s4_valid_q && s4_slot_q == selected_read_q);
      end else if (shadow_q && s3_valid_q && path_hit && s3_slot_q == selected_read_q) begin
        path_hit_q <= 1'b1;
      end
    end
  end
  // Hit-path hits train the stream detector on its second input via two
  // entries, taken in cycles without a controller report; a hit finding both
  // full is dropped, which can only delay a confirmed stream's advance.
  assign demand_report = active && phase_q == LookupWait && array_valid &&
      operation_q == ReadOp && selected_kind_q == ReadLoad &&
      !perf_read_seen_q[selected_read_q] && !shadow_skip;
  assign path_queue_pop = path_queue_valid_q[0] && !demand_report;
  // A hit of the line just queued adds nothing.
  assign path_queue_push = StreamEnabled && s3_valid_q && path_hit &&
      !(path_queue_valid_q[1] ? path_queue_q[1] == s3_line_q :
        path_queue_valid_q[0] && path_queue_q[0] == s3_line_q);
  always_comb begin
    path_queue_valid_next = path_queue_valid_q;
    path_queue_next = path_queue_q;
    if (path_queue_pop) begin
      path_queue_valid_next = {1'b0, path_queue_valid_q[1]};
      path_queue_next[0] = path_queue_q[1];
    end
    if (path_queue_push) begin
      if (!path_queue_valid_next[0]) begin
        path_queue_valid_next[0] = 1'b1;
        path_queue_next[0] = s3_line_q;
      end else if (!path_queue_valid_next[1]) begin
        path_queue_valid_next[1] = 1'b1;
        path_queue_next[1] = s3_line_q;
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || prefetch_cancel) path_queue_valid_q <= '0;
    else path_queue_valid_q <= path_queue_valid_next;
    path_queue_q <= path_queue_next;
  end
`ifdef FORMAL
  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      c_path_answer : cover (s4_valid_q || bypass_path_s3);
      c_path_shadow_skip : cover (active && phase_q == LookupWait && array_valid &&
          operation_q == ReadOp && shadow_skip);
      c_path_shadow_miss : cover (active && phase_q == Acquire && shadow_q);
      c_path_block_refusal : cover (path_req_q && path_blocked);
      c_path_probe_refusal : cover (path_req_q && probe_valid_q);
      c_path_array_refusal : cover (path_offer && !path_ready);
      c_path_low_conf_shadow : cover (active && pending_miss_q && !path_hit_conf_q[PathConfMsb] &&
          shadow_now);
      c_path_conf_rearm : cover (active && pending_miss_q && s3_valid_q && path_hit &&
          !path_hit_conf_q[PathConfMsb]);
    end
  end
`endif
`ifndef SYNTHESIS
`ifndef FORMAL
  // Simulation counters for the hit path and stream-hint controller waits.
  int unsigned sim_path_offers, sim_path_takes, sim_path_hits, sim_path_refused;
  int unsigned sim_shadows, sim_shadow_skips, sim_path_queue_drops;
  int unsigned sim_hints, sim_hint_waits;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      sim_path_offers <= 0;
      sim_path_takes <= 0;
      sim_path_hits <= 0;
      sim_path_refused <= 0;
      sim_shadows <= 0;
      sim_shadow_skips <= 0;
      sim_path_queue_drops <= 0;
      sim_hints <= 0;
      sim_hint_waits <= 0;
    end else begin
      if (path_req_q) sim_path_offers <= sim_path_offers + 1;
      if (path_take) sim_path_takes <= sim_path_takes + 1;
      if (s3_valid_q && path_hit) sim_path_hits <= sim_path_hits + 1;
      if (path_offer && !path_ready) sim_path_refused <= sim_path_refused + 1;
      if (first_lookup && shadow_now) sim_shadows <= sim_shadows + 1;
      if (active && phase_q == LookupWait && array_valid && operation_q == ReadOp && shadow_skip)
        sim_shadow_skips <= sim_shadow_skips + 1;
      if (path_queue_push && path_queue_valid_q[1] && !path_queue_pop)
        sim_path_queue_drops <= sim_path_queue_drops + 1;
      if ((phase_q == Lookup || phase_q == LookupWait) && prev_idle_q && operation_q == PrefetchOp)
        sim_hints <= sim_hints + 1;
      if (operation_q == PrefetchOp && phase_q != Idle && rd_candidate)
        sim_hint_waits <= sim_hint_waits + 1;
    end
  end
  final begin
    if (sim_reset_seen_q && sim_path_offers != 0) begin
      $write("L1D hit path: offers %0d takes %0d hits %0d refused %0d shadows %0d skips %0d",
             sim_path_offers, sim_path_takes, sim_path_hits, sim_path_refused, sim_shadows,
             sim_shadow_skips);
      $display(" stream drops %0d hints %0d hint waits %0d", sim_path_queue_drops, sim_hints,
               sim_hint_waits);
    end
  end
`endif
`endif

  // Only Lookup selects a direct load. The ordinary endpoint changes
  // require Idle, LookupWait or LocalCheck, so both choices hold in
  // Lookup. Apply the adjacent read veto and grant in the final LUT.
  (* keep = "true" *) logic direct_eligible;
  wire direct_choice = active && direct_eligible;
  (* keep = "true" *) logic [EpBits-1:0] acq_ep_choice[2];
  wire [EpBits-1:0] acq_ep_next;
  wire acq_op_read = (operation_q == ReadOp) || (operation_q > TwinOp);
  wire acq_prefetch_miss = PrefetchPort ? !(array_valid && array_hit) : (array_valid && !array_hit);
  wire acq_lw_store_miss = active && (phase_q == LookupWait) && array_valid &&
      (operation_q == StoreOp) && !(array_hit && array_state == coherence_pkg::Modified);
  wire acq_lw_store_zero = acq_lw_store_miss && !request_live && !store_same_line_q &&
      store_credit_enter;
  wire acq_lw_read_miss = active && (phase_q == LookupWait) && array_valid && acq_op_read &&
      !(shadow_q && shadow_path_hit) && (selected_kind_q != ReadAMO) && !array_hit &&
      Multi && !same_line;
  wire acq_lw_read_zero = acq_lw_read_miss && (selected_kind_q == ReadLR);
  wire acq_lc_zero = active && (phase_q == LocalCheck) && local_decision &&
      !local_hit_q && (operation_q != SCOp);
  wire acq_idle_base = active && (phase_q == Idle) &&
      !(probe_capture && probe_in.opcode != coherence_pkg::CheckSC) &&
      !probe_valid_q && !probe_priority && !twin_owed && !grant_read_hold &&
      !(i_sc_valid && !atomic_q && !pending_q && !request_live &&
        !o_sc_result_valid && i_atomic_protected) && !atomic_write_q;
  for (genvar choice = 0; choice < 2; choice++) begin : gen_acq_ep_choice
    localparam bit GrantPresent = choice != 0;
    wire acquisition_block = StreamEnabled && grant_retry_q && GrantPresent;
    wire acq_lw_store_borrow = acq_lw_store_miss && head_store_borrow_ready && ep0_wb_ok &&
        !acquisition_block && !same_line;
    wire acq_set_zero = (!GrantPresent && acq_idle_base && atomic_sc_selected) ||
        acq_lw_store_zero || acq_lw_read_zero || acq_lc_zero;
    wire acq_set_load = acq_lw_store_borrow ||
        (!GrantPresent && acq_idle_base && !atomic_sc_selected && !store_head_ready &&
         look_ready) ||
        (acq_lw_read_miss && (selected_kind_q != ReadLR) && load_ep_free && !load_block &&
         !acquisition_block && !(look_yield_open && !look_read_turn_q));
    wire acq_set_prefetch = active && (phase_q == LookupWait) && (operation_q == PrefetchOp) &&
        acq_prefetch_miss && prefetch_ep_free && !prefetch_cancel && lookup_in_window_q &&
        !lookup_conflict_q && !i_p_valid && !acquisition_block &&
        (array_valid || !PrefetchPort || !store_push);
    always_comb begin
      if (acq_set_zero) acq_ep_choice[choice] = '0;
      else if (acq_set_load) acq_ep_choice[choice] = load_ep_index;
      else if (acq_set_prefetch) acq_ep_choice[choice] = prefetch_ep_index;
      else acq_ep_choice[choice] = acq_ep_q;
    end
  end
  for (genvar bit_index = 0; bit_index < EpBits; bit_index++) begin : gen_acq_ep_select
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *) LUT6 #(.INIT(64'hcacacacaff00caca)) u_select (
        .I0(acq_ep_choice[0][bit_index]), .I1(acq_ep_choice[1][bit_index]),
        .I2(grant_valid), .I3(load_ep_index[bit_index]),
        .I4(direct_choice), .I5(Multi && i_read_valid),
        .O(acq_ep_next[bit_index])
    );
`else
    assign acq_ep_next[bit_index] = direct_choice && !i_read_valid ? load_ep_index[bit_index] :
        grant_valid ? acq_ep_choice[1][bit_index] : acq_ep_choice[0][bit_index];
`endif
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) acq_ep_q <= '0;
    else acq_ep_q <= acq_ep_next;
  end

  // Idle selections shared by the controller and the lookup address.
  assign atomic_sc_selected = atomic_q && atomic_sc_q && !request_live &&
      (!sc_home_q || (!any_live && wb_free));
  assign read_selected = rd_candidate && !(maint_eligible && maint_turn_q);
  // Prepare the priority above a read before its eligibility settles. The
  // credited read turn also selects the read address when it has no candidate.
  (* keep = "true" *) wire lookup_read_turn;
  assign lookup_read_turn =
      !probe_valid_q && !probe_priority && !twin_owed && grant_read_hold;
  // A ready store head takes the lookup ahead of every source below it in
  // the Idle priority and of a read without the credited turn, so the lookup
  // address is prepared for both values of store_head_ready, which selects
  // last. The read's eligibility below is the one without a ready head; the
  // grant selection, which also gates o_sc_ready, applies last.
  (* keep = "true" *) wire lookup_read_enable_early;
  assign lookup_read_enable_early =
      !probe_valid_q && !probe_priority && !twin_owed &&
      !(i_sc_valid && sc_ready_early) && !atomic_write_q && !atomic_sc_selected &&
      !look_ready && !(maint_eligible && maint_turn_q);
  (* keep = "true" *) wire lookup_read_enable;
  assign lookup_read_enable = lookup_read_enable_early && !grant_valid;
  assign lookup_other_valid = !(lookup_read_turn || (lookup_read_enable && rd_candidate));
  // The Idle selection's phase and the operation register's next value are
  // prepared from every source except the store head's readiness and the read
  // selector's found output, which both settle late and select last. The
  // prepared values follow the Idle priority with the store head left out;
  // idle_store_turn is the head's turn, when no source above it takes the
  // cycle, and a ready head on its turn takes StoreOp. A found read takes the
  // credited turn (idle_read_credit) whatever the head, and the ordinary read
  // turn (idle_read_open: no probe, twin, grant, SC, atomic or look-ahead
  // record takes the cycle, and maintenance does not hold the turn) only
  // without a ready head. Both late signals select at the operation register's
  // input, and their Lookup phase is the controller's last assignment.
  (* keep = "true" *) wire idle_read_credit, idle_read_open;
  assign idle_read_credit = active && phase_q == Idle && lookup_read_turn && !prefetch_cancel;
  assign idle_read_open = active && phase_q == Idle && lookup_read_enable;
  (* keep = "true" *) logic idle_store_turn;
  logic [3:0] idle_phase_rest, operation_rest;
  always_comb begin
    idle_phase_rest = Idle;
    operation_rest  = operation_q;
    idle_store_turn = 1'b0;
    if (active) begin
      case (phase_q)
        Idle: begin
          if (probe_capture && probe_in.opcode != coherence_pkg::CheckSC) begin
            operation_rest  = ProbeOp;
            idle_phase_rest = probe_launch ? LookupWait : Lookup;
          end else if (probe_valid_q && !o_r_valid) begin
            operation_rest  = ProbeOp;
            idle_phase_rest = probe_q.opcode == coherence_pkg::CheckSC ? ProbeReply : Lookup;
          end else if (probe_priority || probe_valid_q) begin
            // Probe ownership excludes local selection through R acceptance.
          end else if (twin_owed) begin
            if (twin_ready) begin
              operation_rest  = TwinOp;
              idle_phase_rest = Lookup;
            end
          end else if (grant_read_hold) begin
            // Only a found read takes the credited turn.
          end else if (grant_valid && grant_ready) begin
            // A failed read completes from fail_clear_q a cycle later.
            operation_rest = GrantOp;
            if (!grant_failure) idle_phase_rest = grant_launch ? LookupWait : Lookup;
          end else if (i_sc_valid && o_sc_ready) begin
            operation_rest  = SCOp;
            idle_phase_rest = Lookup;
          end else if (atomic_write_q) begin
            operation_rest  = AtomicWriteOp;
            idle_phase_rest = Lookup;
          end else if (atomic_sc_selected) begin
            operation_rest  = SCOp;
            idle_phase_rest = sc_home_q ? Acquire : Lookup;
          end else begin
            // The store head's turn; the sources below it apply when the
            // head is not ready.
            idle_store_turn = 1'b1;
            if (look_ready) begin
              operation_rest  = LookaheadOp;
              idle_phase_rest = Lookup;
            end else if (maint_eligible) begin
              if (!maint_last_q) begin
                operation_rest  = MaintOp;
                idle_phase_rest = Lookup;
              end
            end else if (hint_valid_q && hint_checked_q && hint_eligible_q &&
                prefetch_ep_free && !prefetch_cancel && hint_in_window &&
                (!PrefetchPort || (hint_known_q && hint_absent_q))) begin
              operation_rest  = PrefetchOp;
              idle_phase_rest = PrefetchPort ? LookupWait : Lookup;
            end
          end
        end
        UpdateWait: if (next_lookup)
          operation_rest = next_grant_q ? GrantOp : next_store_q ? StoreOp : ReadOp;
        LocalMerge: if (!(atomic_sc_q && !local_sc_match)) operation_rest = AtomicWriteOp;
        default: begin
        end
      endcase
    end
  end
  // A found read on its turn takes ReadOp, whose encoding is zero; a ready
  // head on its turn takes StoreOp. Either enters Lookup.
  localparam logic [3:0] StoreCode = StoreOp;
  wire idle_read_found, idle_store_taken, idle_late_lookup;
  assign idle_read_found = rd_candidate &&
      (idle_read_credit || (idle_read_open && !store_head_ready));
  assign idle_store_taken = idle_store_turn && store_head_ready;

`ifdef L1D_FORWARD_COVER
  assign sample68 = f_past_valid && !i_rst && idle_read_found;
`endif
  assign idle_late_lookup = idle_read_found || idle_store_taken;
  wire [3:0] operation_next;
  for (genvar bit_index = 0; bit_index < 4; bit_index++) begin : gen_operation_select
`ifdef FROST_XILINX_PRIMS
    // StoreOp's bit sets which of the two functions this bit's LUT holds.
    (* dont_touch = "true" *) LUT6 #(
        .INIT(StoreCode[bit_index] ? 64'h0000e0eaeaeaeaea : 64'h0000202a2a2a2a2a)
    ) u_select (
        .I0(operation_rest[bit_index]),
        .I1(idle_store_turn),
        .I2(store_head_ready),
        .I3(idle_read_open),
        .I4(idle_read_credit),
        .I5(rd_candidate),
        .O (operation_next[bit_index])
    );
`else
    assign operation_next[bit_index] = !idle_read_found &&
        (idle_store_taken ? StoreCode[bit_index] : operation_rest[bit_index]);
`endif
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) operation_q <= ReadOp;
    else operation_q <= operation_t'(operation_next);
  end
`ifdef IDLE_SELECT_PROOF
  // The reference follows the controller's procedural assignment order: the
  // operation register's assignments, and the phase that the Idle branch
  // assigns, holding its value when no source wins.
  logic [3:0] reference_operation, reference_idle_phase;
  always_comb begin
    reference_operation  = operation_q;
    reference_idle_phase = phase_q;
    if (active) begin
      case (phase_q)
        Idle: begin
          if (probe_capture && probe_in.opcode != coherence_pkg::CheckSC) begin
            reference_operation = ProbeOp;
            reference_idle_phase = probe_launch ? LookupWait : Lookup;
          end else if (probe_valid_q && !o_r_valid) begin
            reference_operation = ProbeOp;
            if (probe_q.opcode == coherence_pkg::CheckSC) begin
              reference_idle_phase = ProbeReply;
            end else reference_idle_phase = Lookup;
          end else if (probe_priority || probe_valid_q) begin
          end else if (twin_owed) begin
            if (twin_ready) begin
              reference_operation = TwinOp;
              reference_idle_phase = Lookup;
            end
          end else if (grant_read_hold) begin
            if (grant_read_yield) begin
              reference_operation = ReadOp;
              reference_idle_phase = Lookup;
            end
          end else if (grant_valid && grant_ready) begin
            reference_operation = GrantOp;
            if (grant_failure) begin
            end else reference_idle_phase = grant_launch ? LookupWait : Lookup;
          end else if (i_sc_valid && o_sc_ready) begin
            reference_operation = SCOp;
            reference_idle_phase = Lookup;
          end else if (atomic_write_q) begin
            reference_operation = AtomicWriteOp;
            reference_idle_phase = Lookup;
          end else if (atomic_sc_selected) begin
            reference_operation = SCOp;
            reference_idle_phase = sc_home_q ? Acquire : Lookup;
          end else if (store_head_ready) begin
            reference_operation = StoreOp;
            reference_idle_phase = Lookup;
          end else if (look_ready) begin
            reference_operation = LookaheadOp;
            reference_idle_phase = Lookup;
          end else if (read_selected) begin
            reference_operation = ReadOp;
            reference_idle_phase = Lookup;
          end else if (maint_eligible) begin
            if (maint_last_q) begin
            end else begin
              reference_operation = MaintOp;
              reference_idle_phase = Lookup;
            end
          end else if (hint_valid_q && hint_checked_q && hint_eligible_q &&
              prefetch_ep_free && !prefetch_cancel && hint_in_window &&
              (!PrefetchPort || (hint_known_q && hint_absent_q))) begin
            reference_operation = PrefetchOp;
            reference_idle_phase = PrefetchPort ? LookupWait : Lookup;
          end
        end
        UpdateWait: if (next_lookup) begin
          if (next_grant_q) reference_operation = GrantOp;
          else if (next_store_q) reference_operation = StoreOp;
          else reference_operation = ReadOp;
        end
        LocalMerge: begin
          if (atomic_sc_q && !local_sc_match) begin
          end else begin
            reference_operation = AtomicWriteOp;
          end
        end
        default: begin
        end
      endcase
    end
    if (i_rst) reference_operation = ReadOp;
  end
  // Without reset, an active Idle cycle takes the prepared phase, or Lookup
  // when the controller's last assignment applies a found read or a ready
  // head; that assignment applies on no other cycle.
  logic [3:0] f_idle_phase;
  assign f_idle_phase = idle_late_lookup ? Lookup : idle_phase_rest;
  always_comb
    p_idle_select_exact :
    assert ((i_rst ? ReadOp : operation_t'(operation_next)) == reference_operation &&
        (i_rst || (active && phase_q == Idle ? f_idle_phase == reference_idle_phase :
         !idle_late_lookup)));
  // The phase register itself: after an active Idle cycle without reset it
  // holds the reference phase of that cycle.
  logic f_idle_seen_q = 1'b0;
  logic [3:0] f_idle_phase_q;
  always_ff @(posedge i_clk) begin
    f_idle_seen_q  <= !i_rst && active && phase_q == Idle;
    f_idle_phase_q <= reference_idle_phase;
    if (f_idle_seen_q) p_idle_phase_taken : assert (phase_q == f_idle_phase_q);
  end
`endif
  // The non-read address follows the controller's Idle priority. When a read
  // wins, its address replaces this value at the selection below, so its
  // eligibility need not feed this priority chain as well. The credited read
  // turn also overrides this value, so its unused branch is omitted. Both
  // values share the sources above the store head. The SC source follows the
  // grant, so it needs only the rest of its readiness.
  logic lookup_upper_valid;
  logic [ADDR_WIDTH-1:0] lookup_upper_addr;
  always_comb begin
    lookup_upper_valid = 1'b1;
    lookup_upper_addr = atomic_addr_q;
    if (probe_valid_q) lookup_upper_addr = probe_q.addr;
    else if (probe_priority) lookup_upper_addr = probe_in.addr;
    else if (twin_owed) lookup_upper_addr = pending_addr_q;
    else if (grant_valid) lookup_upper_addr = grant.addr;
    else if (i_sc_valid && sc_ready_early) lookup_upper_addr = i_sc_address;
    else if (!(atomic_write_q || atomic_sc_selected)) lookup_upper_valid = 1'b0;
    lookup_prepared_addr = hint_addr_q;
    if (lookup_upper_valid) lookup_prepared_addr = lookup_upper_addr;
    else if (look_ready) lookup_prepared_addr = look_addr_q;
    else if (maint_eligible)
      lookup_prepared_addr = maint_line_q ? maint_addr_q : ADDR_WIDTH'(maint_set_q) << 5;
  end
  (* keep = "true" *) logic [ADDR_WIDTH-1:0] lookup_head_addr, lookup_other_addr;
  assign lookup_head_addr = lookup_read_turn ? rd_selected_addr :
      (lookup_upper_valid ? lookup_upper_addr : pending_addr_q);
  assign lookup_other_addr = lookup_other_valid ? lookup_prepared_addr : rd_selected_addr;
  // Prepare the waiting controller's input separately. In Idle the late
  // head decision still selects between just the two original addresses.
  (* keep = "true" *) wire [ADDR_WIDTH-1:0] wait_addr;
  assign wait_addr = overlap_grant ? prepared_grant_addr_q :
      overlap_read ? prepared_read_addr_q : overlap_store ? pending_addr_q : tail_addr;
  wire wait_lookup = overlap_grant || overlap_read || overlap_store ||
      (phase_q == UpdateWait && operation_q == StoreOp && !next_lookup);
  always_ff @(posedge i_clk)
    if (phase_q == Idle || wait_lookup)
      lookup_addr_q <= phase_q == Idle ?
          (store_head_ready ? lookup_head_addr : lookup_other_addr) : wait_addr;

  // Lookup and grant payloads capture every Idle cycle without reset or stop.
  // An owed twin uses its own endpoint for promotion. A grant still waiting
  // in another endpoint must remain visible to the same-set comparison.
  always_ff @(posedge i_clk) begin
    if (phase_q == Idle) begin
      lookup_stream_q <= hint_stream_q;
      selected_read_q <= rd_pick;
      grant_q <= grant;
      grant_ep_q <= twin_owed ? twin_ep_q : grant_pick;
      grant_store_q <= grant_is_store;
      grant_prefetch_q <= StreamEnabled && ld_prefetch_q[grant_pick];
    end else if (overlap_read) begin
      selected_read_q <= prepared_slot_q;
    end else if (next_grant_q) begin
      grant_q <= ep_grant[next_grant_ep_q];
      grant_ep_q <= next_grant_ep_q;
      grant_store_q <= 1'b0;
      grant_prefetch_q <= StreamEnabled && ld_prefetch_q[next_grant_ep_q];
    end
  end
`ifndef SYNTHESIS
`ifdef FORMAL
`ifdef LOOKUP_SELECT_PROOF
`define FROST_L1D_LOOKUP_SELECT_CHECK
`endif
`else
`define FROST_L1D_LOOKUP_SELECT_CHECK
`endif
`endif
`ifdef FROST_L1D_LOOKUP_SELECT_CHECK
  // Reference: the head's and the SC's readiness each as one conjunction, and
  // the Idle lookup address from one priority chain that holds the head in its
  // place. The formal check runs in its own task, for any register state and
  // input, so the other tasks keep their assertion counts.
  logic f_lookup_head_ready, f_lookup_sc_ready, f_lookup_read_enable, f_lookup_other_valid;
  logic [ADDR_WIDTH-1:0] f_lookup_prepared_addr, f_lookup_addr, f_lookup_split_addr;
  always_comb begin
    f_lookup_head_ready = pending_q && !look_priority_q && !store_acquired[store_head_index] &&
        !gather_hold_head && !pending_blocked && !(store_read_turn_q && read_waiting_q) &&
        !(store_twin_pending && store_count == StoreCountBits'(1)) && !twin_owed &&
        (!pending_miss_q || ((!request_live || (MaxBorrowedStores >= 2 && done_q &&
          load_ep_free && !borrowed_full_q && !load_block &&
          !(look_read_turn_q && rd_miss_waiting_q) && !ep0_store_conflict_q)) &&
          ep0_wb_ok && !store_same_line_q));
    f_lookup_sc_ready = active && !atomic_q && !pending_q && !request_live &&
        !o_sc_result_valid && i_atomic_protected && phase_q == Idle && !grant_valid &&
        !probe_valid_q && !probe_priority;
    f_lookup_read_enable = !probe_valid_q && !probe_priority && !twin_owed && !grant_valid &&
        !(i_sc_valid && f_lookup_sc_ready) && !atomic_write_q && !atomic_sc_selected &&
        !f_lookup_head_ready && !look_ready && !(maint_eligible && maint_turn_q);
    f_lookup_other_valid = !(lookup_read_turn || (f_lookup_read_enable && rd_candidate));
    f_lookup_prepared_addr = hint_addr_q;
    if (probe_valid_q) f_lookup_prepared_addr = probe_q.addr;
    else if (probe_priority) f_lookup_prepared_addr = probe_in.addr;
    else if (twin_owed) f_lookup_prepared_addr = pending_addr_q;
    else if (grant_valid) f_lookup_prepared_addr = grant.addr;
    else if (i_sc_valid && f_lookup_sc_ready) f_lookup_prepared_addr = i_sc_address;
    else if (atomic_write_q || atomic_sc_selected) f_lookup_prepared_addr = atomic_addr_q;
    else if (f_lookup_head_ready) f_lookup_prepared_addr = pending_addr_q;
    else if (look_ready) f_lookup_prepared_addr = look_addr_q;
    else if (maint_eligible)
      f_lookup_prepared_addr = maint_line_q ? maint_addr_q : ADDR_WIDTH'(maint_set_q) << 5;
    f_lookup_addr = f_lookup_other_valid ? f_lookup_prepared_addr : rd_selected_addr;
    f_lookup_split_addr = store_head_ready ? lookup_head_addr : lookup_other_addr;
  end
`ifdef FORMAL
  always_comb begin
    p_lookup_select_head : assert (store_head_ready == f_lookup_head_ready);
    p_lookup_select_sc : assert (o_sc_ready == f_lookup_sc_ready);
    p_lookup_select_addr : assert (f_lookup_split_addr == f_lookup_addr);
  end
`else
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      p_lookup_select_head : assert (store_head_ready == f_lookup_head_ready);
      p_lookup_select_sc : assert (o_sc_ready == f_lookup_sc_ready);
      p_lookup_select_addr : assert (f_lookup_split_addr == f_lookup_addr);
    end
`endif
`undef FROST_L1D_LOOKUP_SELECT_CHECK
`endif
`ifdef FROST_XILINX_PRIMS
  // Compute credit-dependent Acquire transitions alongside the other phases.
  // The matching phase_base branches and the unselected Idle contribution
  // return Idle (zero), so the disjoint results combine before the final LUT.
  (* keep = "true" *) wire phase_store_miss, phase_read_miss, phase_acquire_hold;
  assign phase_store_miss = acq_lw_store_zero || (acq_lw_store_miss && head_store_borrow);
  // acq_lw_read_miss excludes shadows that hit, AMOs, same-line merges and
  // single-endpoint reads. The single-endpoint case uses wb_free below.
  assign phase_read_miss = acq_lw_read_miss && !load_block && (selected_kind_q == ReadLR ?
      !request_live && ep0_wb_ok : load_ep_free && !load_acquire_block &&
      !(look_yield_open && !look_read_turn_q));
  assign phase_acquire_hold = active && phase_q == Acquire &&
      (ep0_credit_wait ? !ep0_credit_yield : !acquire_ready &&
       (acq_ep_q == '0 || !load_acquire_block) &&
       (!StreamEnabled || operation_q != PrefetchOp || prefetch_acquire_ok));
  // A fast prefetch has no array response. Prepare its Acquire alongside
  // phase_base so the incoming store veto only gates the final choice.
  (* keep = "true" *) wire phase_fast_prefetch;
  assign phase_fast_prefetch = active && prefetch_fast && !array_valid &&
      prefetch_ep_free && prefetch_accept;
  // Look-ahead retry, probe absorption and late Idle Lookup select last.
  localparam logic [3:0] LookupCode = Lookup, ProbeReplyCode = ProbeReply;
  (* keep = "true" *) wire phase_look_retry_en, phase_probe_absorb_en;
  assign phase_look_retry_en = active && phase_q == LookupWait &&
      array_valid && operation_q == LookaheadOp && look_read_turn_q;
  assign phase_probe_absorb_en = active && phase_q == ProbeAbsorb;
  (* keep = "true" *) logic [3:0] phase_base;
  always_comb begin
    phase_base = phase_q;
    if (active) begin
      case (phase_q)
        Idle, Acquire: phase_base = Idle;
        Lookup:
        if (store_reuse_q) phase_base = Update;
        else if (pf_skip_q) phase_base = Idle;
        else if (array_ready) phase_base = LookupWait;
        LookupWait:
        if (array_valid) begin
          case (operation_q)
            ProbeOp: begin
              if (probe_tag_write) phase_base = Update;
              else if (probe_absorbed_q) phase_base = ProbeAbsorb;
              else if (probe_reply_eligible) phase_base = Idle;
              else phase_base = ProbeReply;
            end
            GrantOp: begin
              if (array_available) phase_base = victim_dirty ? Freeze : Update;
              else phase_base = Idle;
            end
            StoreOp: phase_base = array_hit && array_state == coherence_pkg::Modified ?
                Update : Idle;
            LookaheadOp:
            phase_base = (!array_hit || array_state != coherence_pkg::Modified) &&
                acquire_ready && !same_line ? Acquire : Idle;
            TwinOp: phase_base = victim_dirty ? Freeze : Update;
            PrefetchOp: phase_base = Idle;
            AtomicWriteOp: begin
              if (!(!array_hit || array_state != coherence_pkg::Modified ||
                  (atomic_sc_q && (!i_reservation_valid || i_reservation_addr != atomic_addr_q ||
                   i_reservation_size != atomic_size_q))))
                phase_base = Update;
            end
            MaintOp: begin
              if (array_state == coherence_pkg::Modified && (!maint_line_q || array_hit))
                phase_base = Freeze;
              else phase_base = UpdateWait;
            end
            SCOp: phase_base = LocalCheck;
            default: begin
              if (shadow_q && shadow_path_hit) phase_base = Idle;
              else if (selected_kind_q == ReadAMO) phase_base = LocalCheck;
              else if (array_hit) phase_base = Idle;
              else if (!Multi) phase_base = !request_live && wb_free && !atomic_q ? Acquire : Idle;
              else phase_base = Idle;
            end
          endcase
        end else if (prefetch_fast) phase_base = Idle;
        LocalCheck: begin
          if (local_decision) begin
            if (local_hit_q)
              phase_base = operation_q == SCOp ?
                  (local_sc_match ? LocalWaitWrite : LocalFail) : LocalReadReady;
            else if (operation_q == SCOp) phase_base = Idle;
            else phase_base = Acquire;
          end else phase_base = Idle;
        end
        LocalReadReady: phase_base = LocalWaitWrite;
        LocalWaitWrite: if (atomic_write_q) phase_base = LocalMerge;
        LocalMerge: if (!(atomic_sc_q && !local_sc_match)) phase_base = Update;
        LocalFail: if (o_sc_result_valid && i_sc_result_ready) phase_base = LocalRelease;
        LocalRelease: phase_base = Idle;
        Freeze, Update, UpdateWait: phase_base = Idle;
        ProbeAbsorb: ;
        ProbeReply: if (probe_reply_eligible) phase_base = Idle;
        default: phase_base = Idle;
      endcase
    end
  end
  // Array readiness can depend on all eight read slots via a fused eviction.
  // Form each write phase in parallel with phase_base. Only the active
  // phase contributes. Maintenance has no retiring store or local atomic.
  (* keep = "true" *) wire [3:0] phase_freeze, phase_update, phase_retire;
  wire [3:0] after_update = operation_q != ProbeOp ? UpdateWait :
      probe_absorbed_q ? ProbeAbsorb : probe_reply_eligible ? Idle : ProbeReply;
  wire [3:0] after_retire = next_lookup ? LookupWait :
      operation_q != MaintOp && retiring.op == AtomicWriteOp && atomic_local_q ?
      LocalRelease : Idle;
  assign phase_freeze = active && phase_q == Freeze ?
      (!wb_freeze_ready[freeze_slot_q] ? Freeze :
       eviction_update && update_ready ? UpdateWait : Update) : Idle;
  assign phase_update = active && phase_q == Update ?
      (update_ready ? after_update : Update) : Idle;
  assign phase_retire = active && phase_q == UpdateWait ?
      (update_complete ? after_retire : UpdateWait) : Idle;
  wire [3:0] phase_write = phase_freeze | phase_update | phase_retire;
  // A retiring store continues through phase_continue below.
  wire [3:0] phase_credit = (phase_store_miss || phase_read_miss || phase_acquire_hold ||
      (phase_fast_prefetch && !store_push)) ? Acquire : Idle;
  // Keep the grant veto outside the phase muxes. Decode the same retiring
  // operation and successor priority as the portable UpdateWait branch.
  wire phase_prefetch_miss = active && phase_q == LookupWait && array_valid &&
      operation_q == PrefetchOp && !array_hit && prefetch_ep_free && prefetch_accept;
  wire phase_continue = active && phase_q == UpdateWait && update_complete && !next_lookup &&
      operation_q != MaintOp && retiring.op == StoreOp && store_continue;
  wire [3:0] phase_choice = phase_base | phase_write | idle_phase_rest | phase_credit |
      (phase_prefetch_miss ? Acquire : Idle) | (phase_continue ? Lookup : Idle);
  wire [3:0] phase_next;
  for (genvar bit_index = 0; bit_index < 4; bit_index++) begin : gen_phase_select
    (* dont_touch = "true" *) LUT6 #(
        .INIT({{32{LookupCode[bit_index]}}, {8{ProbeReplyCode[bit_index]}}, 24'h2a2a2a})
    ) u_select (
        .I0(phase_choice[bit_index]),
        .I1(phase_look_retry_en),
        .I2(rd_load_miss),
        .I3(phase_probe_absorb_en),
        .I4(absorb_go),
        .I5(idle_late_lookup),
        .O (phase_next[bit_index])
    );
  end
`define FROST_L1D_PHASE_NEXT phase_next
`else
`define FROST_L1D_PHASE_NEXT phase_q
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      phase_q <= Idle;
      twin_fill_q <= 1'b0;
      twin_ep_q <= '0;
      rd_valid_q <= '0;
      rd_ready_q <= '0;
      rd_miss_q <= '0;
      rd_error_q <= '0;
      rd_rr_q <= '0;
      rd_response_rr_q <= '0;
      o_read_valid <= 1'b0;
      o_read_id <= '0;
      o_read_data <= '0;
      `FROST_COH_RVY_ONLY({o_read_ctag, o_read_hi} <= '0;)
      o_read_error <= 1'b0;
      pending_miss_q <= 1'b0;
      atomic_q <= 1'b0;
      atomic_local_q <= 1'b0;
      atomic_read_q <= '0;
      atomic_read_onehot_q <= 8'd1;
      sc_home_q <= 1'b0;
      atomic_sc_q <= 1'b0;
      atomic_granted_q <= 1'b0;
      atomic_written_q <= 1'b0;
      sc_committed_q <= 1'b0;
      atomic_addr_q <= '0;
      block_zero_addr_q <= '0;
      atomic_size_q <= '0;
      atomic_tag_q <= '0;
      atomic_write_q <= 1'b0;
      atomic_data_q <= '0;
      atomic_mask_q <= '0;
      `FROST_COH_RVY_ONLY(atomic_wtag_q <= '0;)
      atomic_way_q <= '0;
      sc_checked_q <= 1'b0;
      sc_tid_q <= '0;
      atomic_done_q <= 1'b0;
      o_sc_write_done <= 1'b0;
      o_sc_result_valid <= 1'b0;
      o_sc_success <= 1'b0;
      o_sc_error <= 1'b0;
      maint_q <= 1'b0;
      maint_turn_q <= 1'b0;
      maint_line_q <= 1'b0;
      maint_addr_q <= '0;
      maint_set_q <= '0;
      maint_way_q <= '0;
      maint_last_q <= 1'b0;
      o_maint_done <= 1'b0;
      probe_valid_q <= 1'b0;
      local_turn_q <= 1'b0;
      read_probe_count_q <= '0;
      probe_absorbed_q <= 1'b0;
      probe_put_q <= 1'b0;
      probe_q <= '0;
      {reply_key_q, reply_q} <= '0;
      o_cut_release <= 1'b0;
      wb_selected_q <= 1'b0;
      wb_next_q <= 1'b0;
      wb_select_q <= 1'b0;
      reserved_wb_q <= 1'b0;
      wb_reserved_q <= 1'b0;
      store_selected_q <= '0;
      `FROST_COH_RVY_ONLY(image_ctag_q <= '0;)
      `FROST_COH_RVY_ONLY(freeze_ctag_q <= '0;)
      image_q <= '0;
`ifdef STORE_BANK_PROOF
      f_image_tainted <= 1'b0;
      f_reply_tainted <= 1'b0;
`endif
      update_mask_q <= '0;
      state_q <= '0;
      way_q <= '0;
      update_addr_q <= '0;
      freeze_addr_q <= '0;
      freeze_data_q <= '0;
      freeze_slot_q <= 1'b0;
      freeze_maintenance_q <= 1'b0;
      acquisition_q <= '0;
      acquisition_store_q <= 1'b0;
      acquisition_sc_q <= 1'b0;
      acquisition_read_q <= '0;
      done_q <= 1'b0;
      written_q <= 1'b0;
      done_status_q <= coherence_pkg::Consumed;
      o_fatal <= 1'b0;
      o_fatal_addr <= '0;
      fail_clear_q <= 1'b0;
      fail_error_q <= 1'b0;
      fail_clear_slot_q <= '0;
    end else begin
      phase_q <= phase_t'(`FROST_L1D_PHASE_NEXT);
      rd_valid_q <= (rd_valid_next & ~grant_bypass_clear) |
          (i_read_valid ? (8'd1 << i_read_id) : 8'd0);
      rd_miss_q <= rd_miss_next;
      rd_ready_q <= rd_ready_next;
      rd_error_q <= rd_error_next;
      fail_clear_q <= read_failure;
      fail_error_q <= |(pick_onehot & ep_fail_error);
      fail_clear_slot_q <= failure_read_slot;
      atomic_done_q <= 1'b0;
      o_sc_write_done <= 1'b0;
      o_cut_release <= 1'b0;
      if (i_sc_commit) sc_committed_q <= 1'b1;
      // A cbo.zero twin allocates on a cycle without a write.
      if (!atomic_q && store_twin_alloc && store_twin_index == '0)
        block_zero_addr_q <= store_twin_addr;
      // A lower grant keeps the reservation through its owed twin. A frozen
      // victim can keep the slot live beyond the release of the reservation.
      if (release_reservation) wb_reserved_q <= 1'b0;
      if (o_sc_result_valid && i_sc_result_ready) o_sc_result_valid <= 1'b0;
      // The idle selector samples wb_valid before the edge, so it can pick a
      // slot that an absorbed acknowledgement cancels on the same edge. A
      // selected slot that is not presenting a put is released on the next
      // edge, so the other slot's put is presented.
      if (!wb_selected_q) begin
        if (|wb_valid) begin
          wb_selected_q <= 1'b1;
          wb_select_q   <= wb_valid[wb_next_q] ? wb_next_q : !wb_next_q;
        end
      end else if (!wb_valid[wb_select_q] || (o_w_valid && i_w_ready) ||
          (i_wa_valid && o_wa_ready && ack.absorbed && ack.put_id == wb_select_q)) begin
        wb_selected_q <= 1'b0;
        wb_next_q <= !wb_select_q;
      end
      if (|wb_fatal) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= fatal_put.addr;
      end
      if (i_u_valid && ep_u_ready[0] && atomic_q && !atomic_local_q) begin
        block_zero_addr_q <= store_addr[0];
        atomic_q <= 1'b0;
        atomic_granted_q <= 1'b0;
      end
      if (!o_read_valid || i_read_ready) begin
        o_read_valid <= rd_response || bypass_cand;
        o_read_error <= rd_response && rd_error_q[rd_result];

        if (rd_response) begin
          o_read_id <= rd_result;
          o_read_data <= rd_data_q[rd_result];
          `FROST_COH_RVY_ONLY({o_read_ctag, o_read_hi} <= rd_cap_q[rd_result];)
          rd_response_rr_q <= rd_result + 1'b1;
        end else if (bypass_cand) begin
          o_read_id <= bypass_id;
          o_read_data <= bypass_data;
          `FROST_COH_RVY_ONLY({o_read_ctag, o_read_hi} <= bypass_cap;)
        end
      end
      if (|i_write_mask) begin
        if (i_write_atomic) begin
          atomic_write_q <= 1'b1;
          atomic_data_q  <= {4{i_write_data}};
          atomic_mask_q  <= 32'(i_write_mask) << {i_address[4:3], 3'b000};
          // RVY: a capability atomic's write (SC.Y, AMOSWAP.Y) is the whole
          // aligned granule at i_address, both dwords and its tag, in the one
          // atomic step that installs any atomic's write. Every other
          // atomic's write clears the tag of each granule it writes.
          `FROST_COH_RVY_ONLY(atomic_wtag_q <= 2'(i_write_cap && i_write_ctag) << i_address[4];)
          `FROST_COH_RVY_ONLY(if (i_write_cap) atomic_data_q <= {2{atomic_cap_granule}};)
          `FROST_COH_RVY_ONLY(if (i_write_cap)
                                atomic_mask_q <= 32'hffff << (5'(i_address[4]) << 4);)
        end
      end
      if (overlap_store) store_selected_q <= store_head_index;
      if (next_read_q) begin
        maint_turn_q <= 1'b1;
        rd_rr_q <= selected_read_q + 1'b1;
      end
      if (store_pop || (store_push && !pending_q)) begin
        pending_miss_q <= 1'b0;
      end
      if (i_sc_valid && o_sc_ready) begin
        atomic_q <= 1'b1;
        atomic_local_q <= 1'b0;
        sc_home_q <= 1'b0;
        atomic_sc_q <= 1'b1;
        atomic_granted_q <= 1'b0;
        atomic_written_q <= 1'b0;
        sc_committed_q <= 1'b0;
        atomic_addr_q <= i_sc_address;
        block_zero_addr_q <= i_sc_address;
        atomic_size_q <= i_sc_size;
        atomic_tag_q <= i_sc_tag;
        sc_checked_q <= 1'b0;
      end
      if (i_p_valid && o_p_ready) begin
        // A probe the filter answers never owns the controller.
        if (!pf_take) probe_valid_q <= 1'b1;
        probe_q <= probe_in;
      end
      if (!rd_candidate || read_lookup)
        read_probe_count_q <= '0;
      else if (o_r_valid && i_r_ready && !(&read_probe_count_q))
        read_probe_count_q <= read_probe_count_q + 1'b1;
      if (phase_q == Idle && !probe_valid_q) local_turn_q <= 1'b0;
      if (o_r_valid && i_r_ready) begin
        // Ready local work takes the next Idle selection ahead of P when the
        // reply's cycle did not offer it: a full probe holds the controller
        // until its reply, the filter's Lookup cycle returns to Idle, and a
        // later filter reply finds a waiting probe holding Idle. A stopped
        // controller gives no turn: its phase no longer advances.
        local_turn_q <= active && local_ready &&
            (!pf_reply_q || pf_fast_q || (phase_q == Idle && probe_priority));
        probe_valid_q <= 1'b0;
        if (probe_q.opcode == coherence_pkg::ProbeInvalidate) o_cut_release <= 1'b1;
      end
      if (!i_maint_valid) o_maint_done <= 1'b0;
      if (i_maint_valid && !maint_q && !o_maint_done) begin
        maint_q <= 1'b1;
        maint_set_q <= '0;
        maint_way_q <= '0;
        maint_last_q <= 1'b0;
        maint_line_q <= i_maint_line;
        maint_addr_q <= i_maint_address;
      end
      // Endpoint 0's failed load or SC, from that endpoint's own grant.
      if (zero_grant_failed) begin
        done_q <= 1'b1;
        done_status_q <= ep_fail_error[0] ? coherence_pkg::Error : coherence_pkg::Consumed;
        wb_reserved_q <= 1'b0;
        if (acquisition_sc_q) begin
          o_sc_result_valid <= 1'b1;
          o_sc_success <= 1'b0;
          o_sc_error <= ep_fail_error[0];
        end
      end
      if (active) begin
        case (phase_q)
          Idle: begin
            // Follow the Idle phase priority for both R and its engine copies.
`ifndef FROST_XILINX_PRIMS
            phase_q <= phase_t'(idle_phase_rest);
`endif
            if (probe_capture && probe_in.opcode != coherence_pkg::CheckSC) begin
              reply_q <= '0;
`ifdef STORE_BANK_PROOF
              f_reply_tainted <= 1'b0;
`endif
              reply_q.tid <= probe_in.tid;
              reply_key_q <= {Engines{probe_in.tid, probe_in.addr[ADDR_WIDTH-1:5]}};
              reply_q.epoch <= probe_in.epoch;
              reply_q.addr <= probe_in.addr;
              // The filter's reply: ProbeAck, Invalid, no data (all zero).
              if (pf_take) reply_q.put_epoch <= probe_in.epoch;
              probe_absorbed_q <= wb_match;
              probe_put_q <= wb_match_slot;
            end else if (probe_valid_q && !o_r_valid) begin
              reply_q <= '0;
`ifdef STORE_BANK_PROOF
              f_reply_tainted <= 1'b0;
`endif
              reply_q.tid <= probe_q.tid;
              reply_key_q <= {Engines{probe_q.tid, probe_q.addr[ADDR_WIDTH-1:5]}};
              reply_q.epoch <= probe_q.epoch;
              reply_q.addr <= probe_q.addr;
              probe_absorbed_q <= wb_match;
              probe_put_q <= wb_match_slot;
              if (probe_q.opcode == coherence_pkg::CheckSC) begin
                reply_q.opcode <= coherence_pkg::CheckAck;
                reply_q.sc_valid <= atomic_q && atomic_sc_q && request_live &&
                    probe_q.check_q == acquisition_q.q &&
                    probe_q.addr == acquisition_q.addr && i_reservation_valid &&
                    i_reservation_addr == atomic_addr_q && i_reservation_size == atomic_size_q;
                sc_checked_q <= 1'b1;
                sc_tid_q <= probe_q.tid;
              end
            end else if (probe_priority || probe_valid_q) begin
              // Probe ownership excludes local selection through R acceptance.
            end else if (twin_owed) begin
              // A GrantMZero's twin installs before other local work, once a
              // write-back slot is free for its victim and no frozen PutM holds
              // its sector, as for any store.
            end else if (grant_read_hold) begin
              // The credited turn leaves the circular pointer in place, so a
              // read that misses and cannot acquire keeps its next turn.
              if (grant_read_yield) maint_turn_q <= 1'b1;
            end else if (grant_valid && grant_ready) begin
              if (grant_failure) begin
                if (grant_is_store) begin
                  o_fatal <= 1'b1;
                  o_fatal_addr <= grant.addr;
                end
              end
            end else if (i_sc_valid && o_sc_ready) begin
              // This selection and the next two set only the phase and the
              // operation.
            end else if (atomic_write_q) begin
            end else if (atomic_sc_selected) begin
            end else if (store_head_ready) begin
              store_selected_q <= store_head_index;
            end else if (look_ready) begin
              store_selected_q <= look_index_q;
            end else if (read_selected) begin
              maint_turn_q <= 1'b1;
              rd_rr_q <= rd_pick + 1'b1;
            end else if (maint_eligible) begin
              maint_turn_q <= 1'b0;
              if (maint_last_q) begin
                if (wb_live == 0) begin
                  maint_q <= 1'b0;
                  o_maint_done <= 1'b1;
                end
              end
            end
          end
          Lookup:
          if (store_reuse_q) begin
            // Reuse only the way. The promoted head supplies the bytes,
            // granule tags and mask for this update.
            way_q <= store_reuse_way_q;
            update_addr_q <= pending_addr_q;
            image_q <= pending_data_q;
            `FROST_COH_RVY_ONLY(image_ctag_q <= pending_ctag_q;)
            update_mask_q <= pending_mask_q;
            state_q <= coherence_pkg::Modified;
`ifdef STORE_BANK_PROOF
            f_image_tainted <= 1'b0;
`endif
`ifndef FROST_XILINX_PRIMS
            phase_q <= Update;
`endif
          end
`ifndef FROST_XILINX_PRIMS
          else if (pf_skip_q) phase_q <= Idle;
          else if (array_ready) phase_q <= LookupWait;
`endif
          LookupWait:
          if (array_valid) begin
            way_q <= array_way;
            update_addr_q <= array_addr;
            image_q <= array_data;
`ifdef STORE_BANK_PROOF
            f_image_tainted <= f_row_tainted;
`endif
            `FROST_COH_RVY_ONLY(image_ctag_q <= array_ctag;)
            state_q <= array_state;
            update_mask_q <= operation_q == ProbeOp ? '0 : '1;
            case (operation_q)
              ProbeOp: begin
                reply_q.state <= probe_state;
                reply_q.opcode <= probe_dirty || probe_absorbed_q ?
                    coherence_pkg::ProbeData : coherence_pkg::ProbeAck;
                reply_q.data_valid <= probe_dirty || probe_absorbed_q;
                reply_q.data <= probe_absorbed_q ? probe_put.data : array_data;
`ifdef STORE_BANK_PROOF
                f_reply_tainted <= !probe_absorbed_q && f_row_tainted;
`endif
                `FROST_COH_RVY_ONLY(reply_q.ctag <= probe_absorbed_q ? probe_put.ctag : array_ctag;)
                reply_q.absorbed <= probe_absorbed_q;
                reply_q.put_id <= probe_put_q;
                reply_q.put_epoch <= probe_q.epoch;
                if (probe_tag_write) begin
                  state_q <= probe_state;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Update;
`endif
                end
`ifndef FROST_XILINX_PRIMS
                else if (probe_absorbed_q) phase_q <= ProbeAbsorb;
                else if (probe_reply_eligible) phase_q <= Idle;
                else phase_q <= ProbeReply;
`endif
              end
              GrantOp: begin
                if (array_available) begin
                  update_addr_q <= grant_q.addr;
                  image_q <= grant_q.data;
`ifdef STORE_BANK_PROOF
                  f_image_tainted <= 1'b0;
`endif
                  `FROST_COH_RVY_ONLY(image_ctag_q <= grant_store_ctag;)
                  state_q <= coherence_pkg::is_grantm(grant_q.opcode) ?
                      coherence_pkg::Modified : coherence_pkg::Shared;
                  if (selected_grant_store) begin
                    for (int index = 0; index < 32; index++)
                    if (pending_mask_q[index]) image_q[8*index+:8] <= pending_data_q[8*index+:8];
                  end
                  if (victim_dirty) begin
                    freeze_slot_q <= grant_ep_q == '0 ? reserved_wb_q : wb_free_slot;
                    freeze_addr_q <= array_addr;
                    freeze_data_q <= array_data;
`ifdef STORE_BANK_PROOF
                    p_store_taint_grant_freeze : assert (!f_row_tainted);
`endif
                    `FROST_COH_RVY_ONLY(freeze_ctag_q <= array_ctag;)
                    freeze_maintenance_q <= 1'b0;
`ifndef FROST_XILINX_PRIMS
                    phase_q <= Freeze;
`endif
                  end
`ifndef FROST_XILINX_PRIMS
                  else phase_q <= Update;
`endif
                end
`ifndef FROST_XILINX_PRIMS
                else phase_q <= Idle;
`endif
              end
              StoreOp: begin
                if (array_hit && array_state == coherence_pkg::Modified) begin
                  image_q <= pending_data_q;
`ifdef STORE_BANK_PROOF
                  f_image_tainted <= 1'b0;
`endif
                  `FROST_COH_RVY_ONLY(image_ctag_q <= pending_ctag_q;)
                  update_mask_q <= pending_mask_q;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Update;
`endif
                end else begin
                  pending_miss_q <= 1'b1;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= ((!request_live && !store_same_line_q && store_credit_enter) ||
                      head_store_borrow) ? Acquire : Idle;
`endif
                end
              end
`ifndef FROST_XILINX_PRIMS
              LookaheadOp:
              phase_q <= (!array_hit || array_state != coherence_pkg::Modified) &&
                  acquire_ready && !same_line && !look_retry ? Acquire : Idle;
`endif
              // The twin installs its sector Modified with its record's bytes,
              // every byte masked (a zero twin's are the block's zeros), in its
              // resident way or in a replaced one whose Modified victim freezes
              // into a free write-back slot.
              TwinOp: begin
                update_addr_q <= pending_addr_q;
                image_q <= pending_data_q;
`ifdef STORE_BANK_PROOF
                f_image_tainted <= 1'b0;
`endif
                `FROST_COH_RVY_ONLY(image_ctag_q <= pending_ctag_q;)
                state_q <= coherence_pkg::Modified;
                if (victim_dirty) begin
                  freeze_slot_q <= twin_wb_slot;
                  freeze_addr_q <= array_addr;
                  freeze_data_q <= array_data;
`ifdef STORE_BANK_PROOF
                  p_store_taint_twin_freeze : assert (!f_row_tainted);
`endif
                  `FROST_COH_RVY_ONLY(freeze_ctag_q <= array_ctag;)
                  freeze_maintenance_q <= 1'b0;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Freeze;
`endif
                end
`ifndef FROST_XILINX_PRIMS
                else phase_q <= Update;
`endif
              end
`ifndef FROST_XILINX_PRIMS
              PrefetchOp:
              phase_q <= (!array_hit && prefetch_ep_free && prefetch_accept) ? Acquire : Idle;
`endif
              AtomicWriteOp: begin
                if (!array_hit || array_state != coherence_pkg::Modified ||
                    (atomic_sc_q && (!i_reservation_valid || i_reservation_addr != atomic_addr_q ||
                     i_reservation_size != atomic_size_q))) begin
                  o_fatal <= 1'b1;
                  o_fatal_addr <= atomic_addr_q;
                end else begin
                  for (int index = 0; index < 32; index++)
                  if (atomic_mask_q[index]) image_q[8*index+:8] <= atomic_data_q[8*index+:8];
`ifdef STORE_BANK_PROOF
                if (atomic_mask_q[f_store_lane]) f_image_tainted <= 1'b0;
`endif
                  `FROST_COH_RVY_ONLY(image_ctag_q <= atomic_ctag_merged;)
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Update;
`endif
                end
              end
              MaintOp: begin
                if (array_state == coherence_pkg::Modified && (!maint_line_q || array_hit)) begin
                  freeze_slot_q <= wb_free_slot;
                  freeze_addr_q <= array_addr;
                  freeze_data_q <= array_data;
`ifdef STORE_BANK_PROOF
                  p_store_taint_maint_freeze : assert (!f_row_tainted);
`endif
                  `FROST_COH_RVY_ONLY(freeze_ctag_q <= array_ctag;)
                  freeze_maintenance_q <= 1'b1;
                  state_q <= coherence_pkg::Shared;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Freeze;
`endif
                end
`ifndef FROST_XILINX_PRIMS
                else phase_q <= UpdateWait;
`endif
              end
`ifndef FROST_XILINX_PRIMS
              SCOp: phase_q <= LocalCheck;
`endif
              default: begin
                // A shadow lookup whose read the hit path holds answers
                // nothing and decides nothing from its kind: the hit path
                // answers, and the slot may hold a new read by now.
                if (shadow_q && shadow_path_hit) begin
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Idle;
`endif
                end else if (selected_kind_q == ReadAMO) begin
`ifndef FROST_XILINX_PRIMS
                  phase_q <= LocalCheck;
`endif
                end else if (array_hit) begin
                  // The lookup ends here. The read and the merged loads of
                  // its sector each take their own dword of the row in
                  // gen_read_capture (array_capture). A shadow lookup whose
                  // tags hit answers and merges nothing there: a later
                  // lookup does.
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Idle;
`endif
                end else if (!Multi) begin
`ifndef FROST_XILINX_PRIMS
                  phase_q <= !request_live && wb_free && !atomic_q ? Acquire : Idle;
`endif
                end else if (same_line) begin
                  // Wait for the endpoint already acquiring this line.
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Idle;
`endif
                end else if (selected_kind_q == ReadLR) begin
`ifndef FROST_XILINX_PRIMS
                  phase_q <= !request_live && ep0_wb_ok && !load_block ? Acquire : Idle;
`endif
                end else if (load_ep_free && !load_block && !load_acquire_block &&
                    !(look_yield_open && !look_read_turn_q)) begin
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Acquire;
`endif
                end else begin
                  if (read_yield_look) rd_rr_q <= selected_read_q;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= Idle;
`endif
                end
              end
            endcase
`ifndef FROST_XILINX_PRIMS
          end else if (prefetch_fast) begin
            // The hit port found the hint absent, and no update has written
            // its set since: the decision of a missing PrefetchOp lookup. Its
            // conflict sample is from Idle, so a store that pushes in this
            // cycle (a cbo.zero's twin among them) ends the prefetch here:
            // Acquire's sample, taken in this cycle, cannot see that push.
            phase_q <= prefetch_ep_free && prefetch_accept && !store_push ? Acquire : Idle;
`endif
          end
          LocalCheck: begin
            if (local_decision) begin
              if (local_hit_q) begin
                atomic_q <= 1'b1;
                atomic_local_q <= 1'b1;
                atomic_granted_q <= operation_q != SCOp || local_sc_match;
                atomic_written_q <= 1'b0;
                atomic_way_q <= way_q;
                if (operation_q == SCOp) begin
                  o_sc_result_valid <= 1'b1;
                  o_sc_success <= local_sc_match;
                  o_sc_error <= 1'b0;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= local_sc_match ? LocalWaitWrite : LocalFail;
`endif
                end else begin
                  atomic_sc_q <= 1'b0;
                  atomic_addr_q <= lookup_addr_q;
                  block_zero_addr_q <= lookup_addr_q;
                  atomic_size_q <= rd_size_q[selected_read_q];
                  atomic_tag_q <= rd_tag_q[selected_read_q];
                  atomic_read_q <= selected_read_q;
                  atomic_read_onehot_q <= 8'd1 << selected_read_q;
`ifndef FROST_XILINX_PRIMS
                  phase_q <= LocalReadReady;
`endif
                end
              end else if (operation_q == SCOp) begin
                sc_home_q <= 1'b1;
`ifndef FROST_XILINX_PRIMS
                phase_q <= Idle;
`endif
              end else begin
                atomic_q <= 1'b1;
                atomic_local_q <= 1'b0;
                atomic_sc_q <= 1'b0;
                atomic_granted_q <= 1'b0;
                atomic_written_q <= 1'b0;
                atomic_addr_q <= lookup_addr_q;
                block_zero_addr_q <= lookup_addr_q;
                atomic_size_q <= rd_size_q[selected_read_q];
                atomic_tag_q <= rd_tag_q[selected_read_q];
`ifndef FROST_XILINX_PRIMS
                phase_q <= Acquire;
`endif
              end
            end
`ifndef FROST_XILINX_PRIMS
            else phase_q <= Idle;
`endif
          end
`ifndef FROST_XILINX_PRIMS
          LocalReadReady: phase_q <= LocalWaitWrite;
          LocalWaitWrite: if (atomic_write_q) phase_q <= LocalMerge;
`endif
          LocalMerge: begin
            if (atomic_sc_q && !local_sc_match) begin
              o_fatal <= 1'b1;
              o_fatal_addr <= atomic_addr_q;
            end else begin
              for (int index = 0; index < 32; index++)
              if (atomic_mask_q[index]) image_q[8*index+:8] <= atomic_data_q[8*index+:8];
`ifdef STORE_BANK_PROOF
            if (atomic_mask_q[f_store_lane]) f_image_tainted <= 1'b0;
`endif
              `FROST_COH_RVY_ONLY(image_ctag_q <= atomic_ctag_merged;)
`ifndef FROST_XILINX_PRIMS
              phase_q <= Update;
`endif
            end
          end
`ifndef FROST_XILINX_PRIMS
          LocalFail: if (o_sc_result_valid && i_sc_result_ready) phase_q <= LocalRelease;
`endif
          LocalRelease: begin
            block_zero_addr_q <= store_addr[0];
            atomic_q <= 1'b0;
            atomic_local_q <= 1'b0;
            atomic_granted_q <= 1'b0;
`ifndef FROST_XILINX_PRIMS
            phase_q <= Idle;
`endif
          end
          Acquire:
          if (ep0_credit_wait) begin
`ifndef FROST_XILINX_PRIMS
            if (ep0_credit_yield) phase_q <= Idle;
`endif
          end else if ((acq_ep_q != '0 && load_acquire_block) ||
              (StreamEnabled && operation_q == PrefetchOp && !prefetch_acquire_ok)) begin
`ifndef FROST_XILINX_PRIMS
            phase_q <= Idle;
`endif
          end
          else if (acquire_ready) begin
            if (acq_ep_q == '0) begin
            acquisition_q <= acquisition;
            acquisition_store_q <= operation_q == StoreOp;
            acquisition_sc_q <= atomic_q && atomic_sc_q;
            acquisition_read_q <= selected_read_q;
            reserved_wb_q <= wb_free_slot;
            wb_reserved_q <= 1'b1;
            done_q <= 1'b0;
            written_q <= 1'b0;
            done_status_q <= coherence_pkg::Consumed;
            end
`ifndef FROST_XILINX_PRIMS
            phase_q <= Idle;
`endif
          end
`ifndef FROST_XILINX_PRIMS
          Freeze: if (wb_freeze_ready[freeze_slot_q])
            phase_q <= eviction_update && update_ready ? UpdateWait : Update;
          // A probe's update changes only tag state, which every later
          // lookup sees, so its reply forms on the update edge itself.
          Update:
          if (update_ready) begin
            if (operation_q != ProbeOp) phase_q <= UpdateWait;
            else if (probe_absorbed_q) phase_q <= ProbeAbsorb;
            else if (probe_reply_eligible) phase_q <= Idle;
            else phase_q <= ProbeReply;
          end
`endif
          UpdateWait:
          if (update_complete) begin
            // Maintenance may reach here without a write. All other
            // completions use the owner captured on the write handshake.
            case (operation_q == MaintOp ? MaintOp : retiring.op)
              GrantOp: begin
                // A load endpoint's read answered before installation; its
                // slot may hold a later read.
                if (retiring.store) begin
                  // A GrantMZero's Done waits for its twin.
                  if (retiring.twin) begin
                    twin_fill_q <= 1'b1;
                    twin_ep_q <= retiring.ep;
                  end else if (retiring.ep == '0) begin
                    done_q <= 1'b1;
                    written_q <= 1'b1;
                  end
                end else if (retiring.ep != '0) begin
                end else if (acquisition_sc_q) begin
                  atomic_granted_q <= 1'b1;
                  atomic_way_q <= way_q;
                  o_sc_result_valid <= 1'b1;
                  o_sc_success <= 1'b1;
                  o_sc_error <= 1'b0;
                end else begin
                  if (acquisition_q.opcode == coherence_pkg::Atomic) begin
                    atomic_granted_q <= 1'b1;
                    atomic_way_q <= way_q;
                  end else done_q <= 1'b1;
                end
`ifndef FROST_XILINX_PRIMS
                phase_q <= Idle;
`endif
              end
              StoreOp: begin
`ifndef FROST_XILINX_PRIMS
                phase_q <= store_continue ? Lookup : Idle;
`endif
                if (store_continue) store_selected_q <= store_next_index;
              end
              TwinOp: begin
                twin_fill_q <= 1'b0;
                if (retiring.ep == '0) begin
                  done_q <= 1'b1;
                  written_q <= 1'b1;
                end
`ifndef FROST_XILINX_PRIMS
                phase_q <= Idle;
`endif
              end
              AtomicWriteOp: begin
                atomic_write_q <= 1'b0;
                atomic_written_q <= 1'b1;
                atomic_done_q <= 1'b1;
                o_sc_write_done <= atomic_sc_q;
                if (!atomic_local_q) begin
                  done_q <= 1'b1;
                  written_q <= 1'b1;
                end
`ifndef FROST_XILINX_PRIMS
                phase_q <= atomic_local_q ? LocalRelease : Idle;
`endif
              end
              MaintOp: begin
                if (maint_line_q) maint_last_q <= 1'b1;
                else if (maint_way_q == WayBits'(WAYS - 1)) begin
                  maint_way_q <= '0;
                  maint_set_q <= maint_set_q + 1'b1;
                  if (&maint_set_q) maint_last_q <= 1'b1;
                end else maint_way_q <= maint_way_q + 1'b1;
`ifndef FROST_XILINX_PRIMS
                phase_q <= Idle;
`endif
              end
`ifndef FROST_XILINX_PRIMS
              default: phase_q <= Idle;
`endif
            endcase
`ifndef FROST_XILINX_PRIMS
            if (next_lookup) phase_q <= LookupWait;
`endif
          end
`ifndef FROST_XILINX_PRIMS
          // The home's W readiness selects only the exit from ProbeAbsorb.
          // An absorbed probe replies from ProbeReply one cycle later.
          ProbeAbsorb: if (absorb_go) phase_q <= ProbeReply;
          ProbeReply: if (probe_reply_eligible) phase_q <= Idle;
          default: phase_q <= Idle;
`endif
        endcase
      end
`ifndef FROST_XILINX_PRIMS
      // A read that the Idle selection finds, or a ready store head on its
      // turn, enters Lookup. Both settle last, so they select the phase after
      // every other assignment; their turns hold only on an active Idle cycle.
      if (idle_late_lookup) phase_q <= Lookup;
`endif
      // A pushed store that allocates record 0 sets holder zero's address,
      // applied last so the late push and combining terms select only the
      // final value (see block_zero_late).
      if (block_zero_late && store_push && store_zero_alloc)
        block_zero_addr_q <= {
            i_address[ADDR_WIDTH-1:6], i_address[5] && !(ZERO_LINE && i_write_zero), 5'b0
        };
    end
  end
`undef FROST_L1D_PHASE_NEXT
`ifndef SYNTHESIS
  logic [7:0] reference_ready_next, reference_error_next, reference_valid_next, reference_miss_next;
`ifndef FORMAL
  // Independent permission history from the array's accepted writes.
  // Any other tag write ends the run, including a probe downgrade.
  logic [1:0] reference_store_valid_q;
  logic [ADDR_WIDTH-1:0] reference_store_addr_q[2];
  logic [WayBits-1:0] reference_store_way_q[2];
  always_ff @(posedge i_clk) begin
    if (i_rst) reference_store_valid_q <= '0;
    else if (arr_tag_update) begin
      if (operation_q == StoreOp && state_q == coherence_pkg::Modified)
        reference_store_valid_q <= {reference_store_valid_q[0], 1'b1};
      else reference_store_valid_q <= '0;
      reference_store_addr_q[1] <= reference_store_addr_q[0];
      reference_store_way_q[1] <= reference_store_way_q[0];
      reference_store_addr_q[0] <= update_addr_q;
      reference_store_way_q[0] <= way_q;
    end
    if (sim_reset_seen_q && !i_rst && active && store_reuse_q)
      p_store_reuse_permission : assert (
          (reference_store_valid_q[0] && pending_addr_q == reference_store_addr_q[0] &&
           store_reuse_way_q == reference_store_way_q[0]) ||
          (reference_store_valid_q[1] && pending_addr_q == reference_store_addr_q[1] &&
           store_reuse_way_q == reference_store_way_q[1]));
  end
  // A slot valid on two consecutive cycles holds one read, since a slot
  // reallocates only after its response clears it, and a lookup's address
  // holds from Idle through LookupWait. So the sampled sector comparison
  // names the slots that held a read of the lookup's sector a cycle earlier,
  // less the slots the hit path holds in stages 2 to 4.
  logic [7:0] reference_valid_prev_q, reference_path;
  assign reference_path = (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0) |
      (s3_valid_q ? 8'd1 << s3_slot_q : 8'd0) | (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0);
  logic [ADDR_WIDTH-1:0] reference_addr_prev_q[8];
  always_ff @(posedge i_clk) begin
    reference_valid_prev_q <= rd_valid_q;
    reference_addr_prev_q <= rd_addr_q;
    // A read reaches LookupWait through Lookup, which holds its address.
    if (sim_reset_seen_q && !i_rst && active && phase_q == LookupWait &&
        operation_q == ReadOp) begin
      p_merge_blocked_exact : assert (merge_blocked_q == $past(merge_blocked));
      for (int slot = 0; slot < 8; slot++)
        if (rd_valid_q[slot])
          p_merge_sector_exact : assert (merge_sector_q[slot] ==
              (reference_valid_prev_q[slot] && rd_addr_q[slot] == reference_addr_prev_q[slot] &&
               !reference_path[slot] &&
               rd_addr_q[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5]));
    end
  end
`endif
  always_ff @(posedge i_clk) if (sim_reset_seen_q && !i_rst) begin
    p_grant_live : assert (!grant_valid || live[grant_pick]);
    p_grant_sc_exclusive : assert (!(grant_valid && o_sc_ready));
  end
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    reference_valid_next = rd_valid_q;
    reference_miss_next  = rd_miss_q;
    reference_ready_next = rd_ready_q;
    reference_error_next = rd_error_q;
    // A response, from a ready slot or a bypassed grant answer, ends its slot
    // ahead of the allocation, and its ready flag after every completion.
    if ((!o_read_valid || i_read_ready) && rd_response) begin
      reference_ready_next[rd_result] = 1'b0;
      reference_valid_next[rd_result] = 1'b0;
    end else if (bypass_valid) begin
      reference_ready_next[bypass_id] = 1'b0;
      reference_valid_next[bypass_id] = 1'b0;
    end
    if (i_read_valid) begin
      reference_valid_next[i_read_id] = 1'b1;
      reference_miss_next[i_read_id]  = 1'b0;
      reference_ready_next[i_read_id] = 1'b0;
      reference_error_next[i_read_id] = 1'b0;
    end
    if (fail_clear_q) begin
      reference_ready_next[fail_clear_slot_q] = 1'b1;
      reference_error_next[fail_clear_slot_q] = fail_error_q;
    end
    if (s4_valid_q) reference_ready_next[s4_slot_q] = 1'b1;
    if (active) begin
      case (phase_q)
        LookupWait:
        if (array_valid) begin
          case (operation_q)
            ProbeOp, GrantOp, StoreOp, AtomicWriteOp, MaintOp, SCOp, LookaheadOp, PrefetchOp,
            TwinOp: begin
            end
            default: begin
              if (shadow_skip) begin
              end else if (rd_kind_q[selected_read_q] != ReadAMO && array_hit) begin
                if (!bypass_hit) reference_ready_next[selected_read_q] = 1'b1;
                // A load's hit answers every unowned, unwaiting load of its
                // sector that held its read a cycle earlier.
                if (rd_kind_q[selected_read_q] == ReadLoad && !merge_blocked_q)
                  for (int slot = 0; slot < 8; slot++)
                    if (slot != int'(selected_read_q) && rd_valid_q[slot] && !rd_ready_q[slot] &&
                        rd_kind_q[slot] == ReadLoad && !rd_owned[slot] && !rd_wait_q[slot] &&
                        merge_sector_q[slot])
                      reference_ready_next[slot] = 1'b1;
              end else if (!(rd_kind_q[selected_read_q] != ReadAMO && same_line && !direct_sent_q))
                reference_miss_next[selected_read_q] = 1'b1;
            end
          endcase
        end
        LocalReadReady: if (!bypass_hit) reference_ready_next[atomic_read_q] = 1'b1;
        UpdateWait:
        if (update_complete && operation_q == GrantOp && grant_ep_q == '0 &&
            !selected_grant_store && !acquisition_sc_q && !bypass_fill)
          reference_ready_next[acquisition_read_q] = 1'b1;
        default: begin
        end
      endcase
    end
    // A load endpoint not answered on acceptance answers in its first
    // Lookup or launched LookupWait cycle.
    if (active && (phase_q == Lookup || phase_q == LookupWait) && operation_q == GrantOp &&
        grant_ep_q != '0 && !selected_grant_store && !grant_answered_q) begin
      if (!ld_prefetch_q[grant_ep_q] && !bypass_fill)
        reference_ready_next[ld_read_q[grant_ep_q]] = 1'b1;
      for (int slot = 0; slot < 8; slot++)
        if (Multi && rd_wait_q[slot] && !rd_wait_release_q[slot] &&
            rd_wait_ep_q[slot] == grant_ep_q && rd_kind_q[slot] == ReadLoad &&
            rd_valid_q[slot] && !rd_ready_q[slot])
          reference_ready_next[slot] = 1'b1;
    end
    if ((!o_read_valid || i_read_ready) && rd_response) reference_ready_next[rd_result] = 1'b0;
    else if (bypass_valid) reference_ready_next[bypass_id] = 1'b0;
    if (sim_reset_seen_q && !i_rst) p_read_status_exact :
    assert ({(rd_valid_next & ~grant_bypass_clear) | (i_read_valid ? (8'd1 << i_read_id) : 8'd0),
             rd_miss_next, rd_ready_next, rd_error_next} ==
        {reference_valid_next, reference_miss_next, reference_ready_next, reference_error_next});
  end
  logic f_path_slots_ok, f_path_other, f_rd_store_match_ok;
`ifndef STREAM_UNBOUNDED_PROOF
  logic f_store_ep_ok, f_store_acquire_ep_ok, f_store_acquire_older_ok;
  always_comb begin
    f_store_ep_ok = 1'b1;
    for (int slot = 0; slot < STORE_RECORDS; slot++)
    if (store_valid[slot] && store_acquired[slot]) begin
      f_store_ep_ok &= (live[store_ep[slot]] && ep_store[store_ep[slot]]);
      f_store_ep_ok &= (store_addr[slot][ADDR_WIDTH-1:5] ==
          (store_ep[slot] == '0 ? acquisition_q.addr[ADDR_WIDTH-1:5] :
           ld_line_q[store_ep[slot]]));
    end
    f_store_acquire_ep_ok = 1'b1;
    for (int ep = 0; ep < MISSES; ep++)
    if (live[ep])
      f_store_acquire_ep_ok &= (lookup_addr_q[ADDR_WIDTH-1:5] !=
          (ep == 0 ? acquisition_q.addr[ADDR_WIDTH-1:5] : ld_line_q[ep]));
    f_store_acquire_older_ok = 1'b1;
    for (int age = 0; age < STORE_RECORDS; age++)
    if (StoreIdxBits'(store_head_index + StoreIdxBits'(age)) == store_selected_q)
      for (int older = 0; older < age; older++) begin
        f_store_acquire_older_ok &= (lookup_addr_q[ADDR_WIDTH-1:5] !=
            store_addr[StoreIdxBits'(store_head_index + StoreIdxBits'(older))][ADDR_WIDTH-1:5]);
        f_store_acquire_older_ok &= (lookup_addr_q[ADDR_WIDTH-1:HomeOffset] ==
            store_addr[StoreIdxBits'(store_head_index + StoreIdxBits'(older))]
            [ADDR_WIDTH-1:HomeOffset] ||
            (HomeSets > 1 && l2_set(lookup_addr_q) !=
             l2_set(store_addr[StoreIdxBits'(store_head_index + StoreIdxBits'(older))])));
      end
  end
`endif
  always_comb begin
    f_rd_store_match_ok = 1'b1;
    for (int r = 0; r < 8; r++)
      if (rd_valid_q[r])
        for (int s = 0; s < STORE_RECORDS; s++)
          f_rd_store_match_ok &= (rd_store_match_q[r][s] ==
              (rd_addr_q[r][5+:RdBlockBits] == store_addr[s][5+:RdBlockBits]));
    f_path_slots_ok = 1'b1;
    if (s2_valid_q && !(rd_valid_q[s2_slot_q] && !rd_ready_q[s2_slot_q] &&
        rd_kind_q[s2_slot_q] == ReadLoad)) f_path_slots_ok = 1'b0;
    if (s3_valid_q && !(rd_valid_q[s3_slot_q] && !rd_ready_q[s3_slot_q] &&
        rd_kind_q[s3_slot_q] == ReadLoad)) f_path_slots_ok = 1'b0;
    if (s4_valid_q && !(rd_valid_q[s4_slot_q] && !rd_ready_q[s4_slot_q] &&
        rd_kind_q[s4_slot_q] == ReadLoad)) f_path_slots_ok = 1'b0;
    if (s2_valid_q && s3_valid_q && s2_slot_q == s3_slot_q) f_path_slots_ok = 1'b0;
    if (s2_valid_q && s4_valid_q && s2_slot_q == s4_slot_q) f_path_slots_ok = 1'b0;
    if (s3_valid_q && s4_valid_q && s3_slot_q == s4_slot_q) f_path_slots_ok = 1'b0;
    f_path_other = (read_hit &&
        (phase_q == LocalReadReady ? atomic_read_q : selected_read_q) == s4_slot_q) ||
        (read_miss && selected_read_q == s4_slot_q) ||
        (read_fill && fill_read_slot == s4_slot_q) ||
        (fail_clear_q && fail_clear_slot_q == s4_slot_q) ||
        grant_answer_slots[s4_slot_q] || merge_hit_slots[s4_slot_q] ||
        merge_attach_slots[s4_slot_q];
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
`ifndef FORMAL
      p_reply_keys : assert (reply_key_q == {Engines{reply_q.tid, reply_q.addr[ADDR_WIDTH-1:5]}});
      if (active && store_reuse_q) begin
        p_store_reuse_head : assert (phase_q == Lookup && operation_q == StoreOp &&
            pending_q && store_selected_q == store_head_index && store_sealed[store_head_index] &&
            !store_acquired[store_head_index] && !store_zero[store_head_index] &&
            !store_twin[store_head_index] && pending_addr_q == lookup_addr_q);
        p_store_reuse_exclusive : assert (store_read_turn_q && !array_req_valid &&
            !store_pop && !probe_valid_q && !next_lookup);
      end
`endif
      p_store_endpoint_limit : assert ($countones(live & ep_store) <= (1 + MaxBorrowedStores));
      p_borrowed_store_limit : assert (
          $countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) <= MaxBorrowedStores &&
          borrowed_full_q == ((MaxBorrowedStores == 0) ||
              ($countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) >= MaxBorrowedStores)) &&
          borrowed_any_q == (MaxBorrowedStores >= 2 &&
              |(live[EpSlots-1:1] & ep_store[EpSlots-1:1])) &&
          borrowed_load_wait_q == (rd_miss_waiting_q &&
              |(live[EpSlots-1:1] & ep_store[EpSlots-1:1])));
      if (store_pop || (active && array_update_phase &&
          (operation_q == StoreOp || (operation_q == GrantOp && selected_grant_store)))) begin
        p_store_head_valid : assert (store_valid[store_head_index] &&
            store_sealed[store_head_index]);
        p_store_probe_exclusion : assert (!probe_valid_q);
        p_store_install_address : assert (update_addr_q == pending_addr_q);
      end
      if (grant_accept && grant_valid && grant_is_store)
        p_store_grant_head : assert (store_acquired[store_head_index] &&
            store_ep[store_head_index] == grant_pick && grant.addr == pending_addr_q);
`ifndef STREAM_UNBOUNDED_PROOF
      p_bounded_store_ep : assert (f_store_ep_ok);
`endif
      if (store_acquire) begin
        p_store_acquire_once : assert (!store_acquired[store_selected_q]);
`ifndef STREAM_UNBOUNDED_PROOF
        p_bounded_store_acquire_ep : assert (f_store_acquire_ep_ok);
        p_bounded_store_acquire_older : assert (f_store_acquire_older_ok);
`endif
      end
    end
  end
  logic store_launch_ready_q;
  logic [1:0] waiting_store_selections_q;
  wire completed_store_selection = active &&
      ((phase_q == LookupWait && array_valid &&
        (operation_q == StoreOp || operation_q == LookaheadOp)) ||
       (store_pop && operation_q == GrantOp));
  wire completed_read_selection = active &&
      ((phase_q == LookupWait && array_valid && operation_q == ReadOp) ||
       (phase_q == UpdateWait && update_complete && operation_q == GrantOp &&
        !selected_grant_store));
  always_ff @(posedge i_clk) begin
    if (i_rst || !read_service_waiting || completed_read_selection)
      waiting_store_selections_q <= '0;
    else if (completed_store_selection)
      waiting_store_selections_q <= waiting_store_selections_q + 2'd1;
    if (sim_reset_seen_q && !i_rst)
      p_store_read_service_bound : assert (waiting_store_selections_q <= 2);
  end
  logic insert_lookup_valid_q;
  logic read_owed_q;
  logic [SetBits-1:0] insert_lookup_set_q;
  logic [WayBits-1:0] insert_lookup_way_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      store_launch_ready_q <= 1'b0;
      read_owed_q <= 1'b0;
      insert_lookup_valid_q <= 1'b0;
      insert_lookup_set_q <= '0;
      insert_lookup_way_q <= '0;
    end else begin
      store_launch_ready_q <= o_store_ready;
      // Read lookups and completed read grants discharge the service debt.
      if (!read_demand_candidate || read_lookup ||
          read_fill) read_owed_q <= 1'b0;
      if (store_pop && operation_q == StoreOp && read_waiting_q && read_demand_candidate &&
          !next_read_q)
        read_owed_q <= 1'b1;
      if (active && phase_q == LookupWait && array_valid) begin
        insert_lookup_valid_q <= 1'b1;
        insert_lookup_set_q <= array_addr[5+:SetBits];
        insert_lookup_way_q <= array_way;
      end
      if (active && array_update_phase && update_ready &&
          (operation_q == GrantOp || operation_q == TwinOp))
        insert_lookup_valid_q <= 1'b0;
    end
  end
  logic [ADDR_WIDTH-1:0] reference_atomic_addr_q;
  logic [2:0] reference_atomic_size_q, reference_atomic_read_q;
  logic [TAG_BITS-1:0] reference_atomic_tag_q;
  always_ff @(posedge i_clk) begin
    if (i_sc_valid && o_sc_ready) begin
      reference_atomic_addr_q <= i_sc_address;
      reference_atomic_size_q <= i_sc_size;
      reference_atomic_tag_q <= i_sc_tag;
    end
    if (local_decision && operation_q == ReadOp) begin
      reference_atomic_addr_q <= lookup_addr_q;
      reference_atomic_size_q <= rd_size_q[selected_read_q];
      reference_atomic_tag_q <= rd_tag_q[selected_read_q];
      reference_atomic_read_q <= selected_read_q;
    end
    if (sim_reset_seen_q && !i_rst) begin
      // The CPU presents one selected atomic until its ownership ends.
      if (local_decision && operation_q == ReadOp)
        p_atomic_single_owner : assert (!atomic_q);
      if (atomic_q) begin
        p_atomic_context_identity : assert ({atomic_addr_q, atomic_size_q, atomic_tag_q} ==
            {reference_atomic_addr_q, reference_atomic_size_q, reference_atomic_tag_q});
        if (atomic_local_q && !atomic_sc_q)
          p_atomic_read_identity : assert (atomic_read_q == reference_atomic_read_q);
      end
      p_atomic_read_onehot : assert (atomic_read_onehot_q == 8'd1 << atomic_read_q);
      if (stream_replace)
        p_stream_replace_report : assert (active && phase_q == LookupWait && operation_q == ReadOp);
      if (read_owed_q && read_demand_candidate && active)
        p_store_yields_read : assert (!(phase_q == Lookup && operation_q == StoreOp) &&
            !(overlap_store && !read_fill));
      if (store_pop && operation_q == StoreOp && read_waiting_q)
        p_store_yield_stops_continuation : assert (!store_continue);
      if (active && array_update_phase && update_ready &&
          (operation_q == GrantOp || operation_q == TwinOp)) begin
        p_insert_lookup_valid : assert (insert_lookup_valid_q);
        p_insert_lookup_set : assert (update_addr_q[5+:SetBits] == insert_lookup_set_q);
        p_insert_lookup_way : assert (way_q == insert_lookup_way_q);
      end
      if (i_read_valid) assert (!rd_valid_q[i_read_id]);
      if (array_skip_data) assert (!probe_launch && (next_store_q ||
          operation_q == StoreOp || operation_q == LookaheadOp));
      if (active && phase_q == LookupWait && array_valid && operation_q == ProbeOp &&
          array_hit && array_state == coherence_pkg::Modified)
        p_probe_data : assert (array_data_valid == !(probe_snapshot && array_home_current));
      if (active && phase_q == LookupWait && array_valid && operation_q == ProbeOp &&
          probe_snapshot && probe_absorbed_q)
        p_snapshot_put_owner : assert (!(array_hit && array_state == coherence_pkg::Modified));
      if (active && array_update_phase && operation_q == ProbeOp && probe_snapshot) begin
        p_snapshot_credit_image :
        assert (state_q == coherence_pkg::Modified && update_mask_q == 0 &&
            reply_q.addr == update_addr_q && reply_q.state == coherence_pkg::Modified &&
            reply_q.data_valid && !reply_q.absorbed);
        p_snapshot_credit_data : assert (reply_q.data == image_q);
      end
      // A filtered snapshot holds R without owning the controller.
      if (active && o_r_valid && probe_snapshot)
        p_snapshot_hold :
        assert (!o_p_ready && (pf_reply_q ?
            (!probe_valid_q && reply_q.opcode == coherence_pkg::ProbeAck &&
             reply_q.state == coherence_pkg::Invalid && !reply_q.data_valid && !reply_q.absorbed) :
            (probe_valid_q && !store_pop && !o_cut_hold && phase_q == Idle)));
      if (active && phase_q == LookupWait && array_valid &&
          (operation_q == GrantOp || operation_q == TwinOp) &&
          !array_hit && array_state == coherence_pkg::Modified)
        p_grant_victim_data : assert (array_data_valid == !array_home_current);
      // A shadow lookup whose read the hit path holds decides nothing from the
      // kind, and the hit path may have answered and freed the slot by then.
      if (active && phase_q == LookupWait && operation_q == ReadOp && !(shadow_q && path_hit_q))
        p_selected_kind : assert (selected_kind_q == rd_kind_q[selected_read_q]);
      // A shadow lookup reads tags only; every other read hit has its data.
      if (active && phase_q == LookupWait && array_valid && operation_q == ReadOp && array_hit &&
          !shadow_q)
        p_read_hit_data : assert (array_data_valid);
      if (active && phase_q == LookupWait && array_valid && operation_q == ReadOp && shadow_q)
        p_shadow_tags_only : assert (!array_data_valid);
      if (active && phase_q == LookupWait && array_valid && !array_data_valid) begin
        p_skipped_array_data_unused : assert (
            ((operation_q == StoreOp || operation_q == LookaheadOp) && array_resp_no_bank) ||
            ((operation_q == StoreOp || operation_q == LookaheadOp) && array_hit) ||
            (operation_q == ReadOp && (!array_hit || shadow_q)) ||
            ((operation_q == GrantOp || operation_q == TwinOp) &&
             (array_hit || array_state != coherence_pkg::Modified || array_home_current)) ||
            (operation_q == ProbeOp && (!array_hit || array_state != coherence_pkg::Modified ||
                (probe_snapshot && array_home_current))));
      end
      // The hit path holds valid, unanswered load slots, one per stage. Its
      // answer is the slot's only completion, and a lookup of a slot whose
      // hit it holds is a shadow, which agrees with it.
      p_bounded_path_slots : assert (f_path_slots_ok);
      if (s4_valid_q)
        p_bounded_path_answer_once : assert (!rd_ready_q[s4_slot_q] && !f_path_other);
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
          path_owned[selected_read_q])
        p_path_shadowed : assert (first_lookup ? shadow_now : shadow_q);
      if (active && phase_q == LookupWait && array_valid && operation_q == ReadOp && shadow_q)
        p_bounded_shadow_agreement : assert (array_hit == path_hit_q);
      if (store_pop) p_bounded_store_pop_pending : assert (pending_q && !probe_valid_q);
      if (tail_q) assert (pending_q);
      p_bounded_pending_atomic : assert (!(pending_q && atomic_q));
      p_bounded_rd_store_match : assert (f_rd_store_match_ok);
      if ((i_sc_valid && o_sc_ready) || phase_q == LocalCheck)
        p_atomic_store_exclusive : assert (!store_push);
      if (atomic_q && atomic_local_q) begin
        p_bounded_local_atomic_idle : assert (!request_live && !pending_q && !store_push);
        assert (!probe_valid_q && !o_p_ready && !o_cut_hold);
        assert (!grant_ready && !ep_request_valid[0]);
        assert (phase_q != Idle && phase_q != Lookup && phase_q != LookupWait);
        assert (i_atomic_protected);
        if (atomic_granted_q && !atomic_written_q && atomic_sc_q) assert (local_sc_match);
      end
      if (|i_write_mask) begin
        if (i_write_atomic) begin
          assert (atomic_q && atomic_granted_q && !atomic_written_q && !atomic_write_q);
          assert (i_address == atomic_addr_q && i_write_sc == atomic_sc_q);
          assert (i_write_tag == atomic_tag_q);
          if (i_write_sc) assert (sc_committed_q);
        end else begin
          // A write at capacity combines into the youngest record, under the
          // store queue's same-sector claim.
          p_bounded_store_launch : assert (active && !atomic_q &&
              (store_count < StoreCountBits'(STORE_RECORDS) || (FULL_LINE && store_combined)));
          assert (o_store_ready || store_launch_ready_q);
        end
      end
      if (o_d_valid[0] && (acquisition_q.opcode == coherence_pkg::Atomic ||
          acquisition_q.opcode == coherence_pkg::StoreConditional))
        assert (i_atomic_protected);
      if (ep_request_valid[0]) p_bounded_wb_free_request : assert (wb_free);
      if (grant_valid && grant_ready) p_bounded_grant_pick_live : assert (live[grant_pick]);
      if (i_p_valid && o_p_ready && probe_in.opcode == coherence_pkg::ProbeRead &&
          atomic_q && !atomic_local_q && atomic_sc_q && sc_checked_q &&
          probe_in.addr == acquisition_q.addr)
        assert (probe_in.tid == sc_tid_q);
      if (o_c_valid[0] && acquisition_q.opcode == coherence_pkg::StoreConditional && written_q)
        assert (atomic_written_q);
    end
  end
`endif
  // cbo.zero checks run in simulation, and in the formal tasks that drive
  // zero writes (ZERO_WRITES), so the other tasks keep their assertion sets.
`ifndef SYNTHESIS
`ifdef FORMAL
`ifdef ZERO_WRITES
`define L1D_ZERO_CHECKS
`endif
`else
`define L1D_ZERO_CHECKS
`endif
`endif
`ifdef L1D_ZERO_CHECKS
`ifndef SYNTHESIS
  // With 64-byte home lines, an endpoint holds both sectors from GetMZero
  // acceptance through Done, for a cbo.zero block and for a full pair alike.
  // Check request admission, including retries of reads that predate the zero.
  logic [EpSlots-1:0] f_zero_open_q;
  logic [MISSES-1:0] f_zero_upper_request;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_zero_held
    coh_d_t held;
    assign held = o_d[ep];
    assign f_zero_upper_request[ep] = f_zero_open_q[ep] &&
        acquisition.addr[ADDR_WIDTH-1:5] == {held.addr[ADDR_WIDTH-1:6], 1'b1};
  end
  always_ff @(posedge i_clk) begin
    for (int ep = 0; ep < MISSES; ep++) begin
      if (i_rst) begin
        f_zero_open_q[ep] <= 1'b0;
      end else begin
        if (o_c_valid[ep] && i_c_ready[ep]) f_zero_open_q[ep] <= 1'b0;
        if (ep_request_valid[ep] && ep_request_ready[ep]) begin
          f_zero_open_q[ep] <= HOME_LINE_BYTES == 64 &&
              acquisition.opcode == coherence_pkg::GetMZero;
        end
      end
    end
    if (sim_reset_seen_q && !i_rst && |(ep_request_valid & ep_request_ready))
      p_zero_no_upper_request : assert (!(|f_zero_upper_request));
`ifdef ZERO_UPPER_EP
    // One holding endpoint's case of the request exclusion, for proofs that
    // check it endpoint by endpoint: together the cases are the assertion
    // above. ZERO_UPPER_OP (one operation) or ZERO_UPPER_OP_REST (every
    // operation but read, store, look-ahead and prefetch) narrows a case to
    // the cycles with that operation in operation_q; the five parts together
    // are the endpoint's case.
`ifdef ZERO_UPPER_OP
    if (sim_reset_seen_q && !i_rst && |(ep_request_valid & ep_request_ready) &&
        operation_q == `ZERO_UPPER_OP)
      p_zero_no_upper_request_ep : assert (!f_zero_upper_request[`ZERO_UPPER_EP]);
`elsif ZERO_UPPER_OP_REST
    if (sim_reset_seen_q && !i_rst && |(ep_request_valid & ep_request_ready) &&
        operation_q != ReadOp && operation_q != StoreOp && operation_q != LookaheadOp &&
        operation_q != PrefetchOp)
      p_zero_no_upper_request_ep : assert (!f_zero_upper_request[`ZERO_UPPER_EP]);
`else
    if (sim_reset_seen_q && !i_rst && |(ep_request_valid & ep_request_ready))
      p_zero_no_upper_request_ep : assert (!f_zero_upper_request[`ZERO_UPPER_EP]);
`endif
`endif
  end
  // An upper flag names the record before it as the lower sector of the same
  // 64-byte block: both are valid and the flagged record is not the head. The
  // GetMZero and look-ahead twin tests rely on it in place of an address
  // comparison; the store buffer's own proof shows it under its interface.
  logic [STORE_RECORDS-1:0] f_upper_record_ok;
  always_comb
    for (int holder = 0; holder < STORE_RECORDS; holder++)
      f_upper_record_ok[holder] = !store_upper[holder] ||
          (store_valid[holder] && StoreIdxBits'(holder) != store_head_index &&
           store_valid[(holder + STORE_RECORDS - 1) % STORE_RECORDS] &&
           !store_addr[(holder + STORE_RECORDS - 1) % STORE_RECORDS][5] &&
           store_addr[holder][5] &&
           store_addr[(holder + STORE_RECORDS - 1) % STORE_RECORDS][ADDR_WIDTH-1:6] ==
               store_addr[holder][ADDR_WIDTH-1:6]);
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) p_zero_upper_record : assert (f_upper_record_ok == '1);
`endif
  // A sector that a cbo.zero record holds, the lower record or its twin, or
  // that a full pair holds once its lower record acquired both sectors.
  logic [STORE_RECORDS-1:0] f_zero_path_sector;
  always_comb
    for (int holder = 0; holder < STORE_RECORDS; holder++)
      f_zero_path_sector[holder] = store_valid[holder] &&
          (store_zero[holder] || store_twin[holder] ||
           (store_valid[(holder + 1) % STORE_RECORDS] &&
            store_twin[(holder + 1) % STORE_RECORDS] &&
            StoreIdxBits'((holder + 1) % STORE_RECORDS) != store_head_index)) &&
          path_addr_q[ADDR_WIDTH-1:5] == store_addr[holder][ADDR_WIDTH-1:5];
  // Every twin, zero or data, is a sealed, fully masked upper record that
  // follows its lower record, or the head once that record has installed.
  logic [STORE_RECORDS-1:0] f_twin_record_ok;
  always_comb
    for (int holder = 0; holder < STORE_RECORDS; holder++)
      f_twin_record_ok[holder] = !(store_valid[holder] && store_twin[holder]) ||
          (store_sealed[holder] && store_full[holder] &&
           (store_upper[holder] || StoreIdxBits'(holder) == store_head_index));
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      // The hit path takes no load to a sector whose zeros a cbo.zero record or
      // its owed twin has yet to install, so no load answers stale bytes there.
      if (path_take) p_zero_path_blocked : assert (f_zero_path_sector == '0);
      if (store_push && i_write_zero)
        p_zero_write_block : assert (i_address[5:0] == 0 && i_write_mask == 8'hff);
      // A GetMZero starts from a zero record or a fully masked record: no
      // byte of its sector is left for a fill. With 64-byte home lines it is a
      // lower record followed by its own same-block twin, a zero twin or the
      // fully masked, unacquired upper record of its block, never a wrapped
      // head twin, and the registered sample of its upper sector still
      // matches: no endpoint, frozen PutM or older record holds that sector.
      if (|(ep_request_valid & ~live) && acquisition.opcode == coherence_pkg::GetMZero) begin
        p_zero_acquire_record : assert ((operation_q == StoreOp || operation_q == LookaheadOp) &&
            store_valid[store_selected_q] &&
            (store_zero[store_selected_q] || (FULL_LINE && store_full[store_selected_q])));
        p_full_acquire_mask : assert (store_read_mask == '1 &&
            acquisition.mask == '1);
        if (HOME_LINE_BYTES == 64) begin
          p_zero_acquire_line : assert (!store_twin[store_selected_q] &&
              !store_addr[store_selected_q][5] &&
              StoreIdxBits'(store_selected_q + StoreIdxBits'(1)) != store_head_index &&
              store_valid[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
              store_upper[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
              store_addr[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))][ADDR_WIDTH-1:6] ==
                  store_addr[store_selected_q][ADDR_WIDTH-1:6] &&
              (store_zero[store_selected_q] ?
               store_twin[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] :
               pair_acquire_q &&
               !store_acquired[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))]) &&
              !zero_sibling_conflict[store_selected_q]);
          p_full_acquire_twin_mask :
          assert (store_full[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))]);
        end
      end
      // A full pair's upper record becomes its twin as the lower record
      // acquires, and stays sealed and fully masked.
      if (store_acquire && pair_acquire_q)
        p_full_pair_acquire : assert (FULL_LINE && HOME_LINE_BYTES == 64 && zero_acquire_q &&
            !store_zero[store_selected_q] && store_full[store_selected_q] &&
            store_upper[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] &&
            store_full[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))]);
      p_full_twin_record : assert (f_twin_record_ok == '1);
      // A store installed from a GrantMZero, the lower record of a zero block
      // or a full pair, has every byte of its sector masked: no grant byte,
      // and so no unfetched byte, survives in the installed sector.
      if (active && array_update_phase && operation_q == GrantOp && selected_grant_store &&
          grant_q.opcode == coherence_pkg::GrantMZero)
        p_full_grant_full : assert (pending_mask_q == '1 && update_mask_q == '1 &&
            image_q == pending_data_q);
      // A twin installs at the head, never through look-ahead.
      if (HOME_LINE_BYTES == 64 && store_acquire && operation_q == LookaheadOp)
        p_zero_twin_no_lookahead : assert (!store_twin[store_selected_q]);
      // A GrantMZero answers a lower record's GetMZero with 64-byte home lines
      // (a zero record or a full pair's lower record) and owes exactly that
      // record's twin, which holds no endpoint.
      if (store_pop && grant_twin) begin
        p_zero_grant_twin : assert (HOME_LINE_BYTES == 64 &&
            (store_zero[store_head_index] || (FULL_LINE && store_full[store_head_index])) &&
            !store_twin[store_head_index] && store_valid[store_next_index] &&
            store_twin[store_next_index] && !store_acquired[store_next_index]);
        if (grant_ep_q == '0)
          p_zero_grant_request : assert (acquisition_q.opcode == coherence_pkg::GetMZero);
      end
      // While the twin is owed, it is the head, its grant's endpoint is live
      // and has not sent Done, and no other operation installs it.
      if (twin_fill_q) begin
        p_zero_twin_head : assert (pending_q && store_twin[store_head_index] &&
            !store_acquired[store_head_index] && live[twin_ep_q]);
        if (twin_ep_q == '0) p_zero_twin_done0 : assert (!done_q && wb_reserved_q);
        else p_zero_twin_done : assert (!ld_done_q[twin_ep_q]);
        if (active && phase_q != Idle)
          p_zero_twin_only : assert (operation_q != StoreOp && operation_q != LookaheadOp);
      end
      if (active && phase_q != Idle && operation_q == TwinOp)
        p_zero_twin_owed : assert (twin_fill_q);
      // The prepared acquisition-endpoint update keeps the endpoint through an
      // owed twin's Idle cycles and through TwinOp, as the controller does.
      if (active && ((phase_q == Idle && twin_owed) ||
                     (phase_q != Idle && operation_q == TwinOp)))
        p_zero_twin_keeps_acquire_ep : assert (acq_ep_next == acq_ep_q);
      // Idle selects an owed twin before any grant, so no endpoint hands over
      // a grant meanwhile: an accepted grant always becomes the GrantOp.
      if (twin_owed) p_zero_twin_grant_wait : assert (ep_grant_ready == '0 && !read_failure);
      // No store is performed twice: the twin installs once, as Modified
      // bytes of its own fully masked record (a zero twin's zeros) over its
      // whole sector, at its own address.
      if (active && array_update_phase && operation_q == TwinOp)
        p_zero_twin_install : assert (update_mask_q == '1 && pending_mask_q == '1 &&
            image_q == pending_data_q && (!store_zero[store_head_index] || image_q == '0) &&
            state_q == coherence_pkg::Modified &&
            update_addr_q[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]);
      if (active && phase_q == Freeze && operation_q == TwinOp)
        p_zero_twin_victim_slot : assert (!wb_live[freeze_slot_q] &&
            !(wb_reserved_q && reserved_wb_q == freeze_slot_q && twin_ep_q != '0));
    end
`ifdef FORMAL
`ifdef ZERO_PROGRESS_COVER
`define L1D_ZERO_SCHEDULE
`endif
`ifdef ZERO_REQUEST_PROOF
`define L1D_ZERO_SCHEDULE
`endif
`ifdef L1D_ZERO_SCHEDULE
  // A scalar store makes the first zero's lower sector a Modified hit. Hold
  // its twin's grant while scalar stores to successive lines in the same page
  // retain deep credit and fill the buffer up to a lower zero awaiting its twin.
  // Only public inputs are constrained; the controller and arrays run from reset.
  (* anyconst *) logic f_wrap_same;
  logic [StoreCountBits-1:0] f_wrap_writes_q;
  logic f_wrap_first_grant_q, f_wrap_full_q, f_wrap_target_q, f_wrap_done_q;
  logic [1:0] f_wrap_installed_q;
  logic [EpBits-1:0] f_wrap_ep_q;
  logic [EpSlots-1:0] f_wrap_grants_q, f_wrap_releases_q;
  logic [EpSlots-1:0] f_wrap_grant_allow;
  logic f_wrap_write, f_wrap_g_valid, f_wrap_u_valid;
  logic [ADDR_WIDTH-1:0] f_wrap_address, f_wrap_target;
  logic [EpSlots-1:0][3:0] f_wrap_d_opcode;
  logic [EpSlots-1:0][8:0] f_wrap_d_q, f_wrap_c_q;
  logic [EpSlots-1:0][ADDR_WIDTH-1:0] f_wrap_d_addr, f_wrap_c_addr;
  logic [EpSlots-1:0][5:0] f_wrap_c_tid;
  coh_g_t f_wrap_g;
  coh_u_t f_wrap_u;
  coh_w_t f_wrap_w;
  coh_wa_t f_wrap_wa_q;
  logic f_wrap_wa_valid_q;
  assign f_wrap_w = o_w;
`ifdef ZERO_REQUEST_PROOF
  // Two loads occupy the load endpoints. A third load misses without an
  // owner before the zero arrives, as a flushed load can remain in the L1D.
  logic [1:0] f_wrap_reads_q;
  logic [7:0] f_wrap_cycle_q;
  logic f_wrap_retry_q;
  logic f_wrap_read;
  logic [ADDR_WIDTH-1:0] f_wrap_read_addr;
  assign f_wrap_read = active && f_wrap_writes_q == StoreCountBits'(2) &&
      store_count == StoreCountBits'(1) && store_twin[store_head_index] &&
      (f_wrap_reads_q == 0 || (f_wrap_reads_q == 1 && live[1]) ||
       (f_wrap_reads_q == 2 && &live[MISSES-1:0]));
  assign f_wrap_read_addr = f_wrap_reads_q == 0 ? ADDR_WIDTH'(32'h80000200) :
      f_wrap_reads_q == 1 ? ADDR_WIDTH'(32'h80000320) : f_wrap_target + ADDR_WIDTH'(32);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_wrap_reads_q <= '0;
      f_wrap_cycle_q <= '0;
      f_wrap_retry_q <= 1'b0;
    end else begin
      if (f_wrap_read) f_wrap_reads_q <= f_wrap_reads_q + 1'b1;
      if (!(&f_wrap_cycle_q)) f_wrap_cycle_q <= f_wrap_cycle_q + 1'b1;
      if (|(ep_request_valid & ep_request_ready) && acquisition.opcode == coherence_pkg::GetS &&
          acquisition.addr == f_wrap_target + ADDR_WIDTH'(32) && store_twin_pending)
        f_wrap_retry_q <= 1'b1;
      if (f_wrap_cycle_q == 240)
        p_zero_request_complete : assert (f_wrap_full_q && f_wrap_retry_q && f_wrap_done_q);
      p_zero_request_drained : cover (f_wrap_cycle_q == 240 && f_wrap_full_q &&
          f_wrap_retry_q && f_wrap_done_q);
    end
    assume (!f_wrap_same);
    assume (i_read_valid == f_wrap_read && i_read_id == 3'(f_wrap_reads_q));
    assume (i_read_kind == ReadLoad && i_read_size == 3 && i_read_tag == 0);
  end
`endif
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_wrap_packets
    coh_d_t d;
    coh_c_t c;
    assign d = o_d[ep];
    assign c = o_c[ep];
    assign f_wrap_d_opcode[ep] = d.opcode;
    assign f_wrap_d_q[ep] = d.q;
    assign f_wrap_d_addr[ep] = d.addr;
    assign f_wrap_c_q[ep] = c.q;
    assign f_wrap_c_addr[ep] = c.addr;
    assign f_wrap_c_tid[ep] = c.tid;
  end
  assign f_wrap_target = ADDR_WIDTH'(f_wrap_same ? 32'h80000000 : 32'h800001c0);
  always_comb begin
    f_wrap_address = f_wrap_writes_q <= StoreCountBits'(1) ? ADDR_WIDTH'(32'h80000000) :
        f_wrap_writes_q < StoreCountBits'(STORE_RECORDS) ?
        ADDR_WIDTH'(32'h80000000) + (ADDR_WIDTH'(f_wrap_writes_q - StoreCountBits'(1)) << 6) :
        f_wrap_target;
    f_wrap_write = active && store_launch_ready_q &&
        f_wrap_writes_q < StoreCountBits'(STORE_RECORDS + 1) &&
        (f_wrap_writes_q != StoreCountBits'(1) || (!pending_q && !any_live)) &&
        (f_wrap_writes_q != StoreCountBits'(2) ||
         (store_count == StoreCountBits'(1) && store_twin[store_head_index]));
`ifdef ZERO_REQUEST_PROOF
    if (f_wrap_writes_q == StoreCountBits'(2) &&
        !(f_wrap_reads_q == 3 && rd_miss_q[2] && !rd_owned[2]))
      f_wrap_write = 1'b0;
    if (f_wrap_read) f_wrap_address = f_wrap_read_addr;
`endif
    f_wrap_g_valid = 1'b0;
    f_wrap_g = '0;
    f_wrap_u_valid = 1'b0;
    f_wrap_u = '0;
    f_wrap_grant_allow = '1;
`ifdef ZERO_REQUEST_PROOF
    if (f_wrap_first_grant_q) f_wrap_grant_allow[0] = f_wrap_retry_q;
`endif
    for (int ep = MISSES - 1; ep >= 0; ep--) begin
      if (f_wrap_grants_q[ep] && (!f_wrap_first_grant_q || f_wrap_full_q) &&
          f_wrap_grant_allow[ep]) begin
        f_wrap_g_valid = 1'b1;
        f_wrap_g.q = f_wrap_d_q[ep];
        f_wrap_g.addr = f_wrap_d_addr[ep];
        f_wrap_g.tid = 6'(ep);
        f_wrap_g.opcode = f_wrap_d_opcode[ep] == coherence_pkg::GetMZero ?
            coherence_pkg::GrantMZero : f_wrap_d_opcode[ep] == coherence_pkg::GetS ?
            coherence_pkg::GrantS : coherence_pkg::GrantM;
      end
      if (f_wrap_releases_q[ep]) begin
        f_wrap_u_valid = 1'b1;
        f_wrap_u.q = f_wrap_c_q[ep];
        f_wrap_u.addr = f_wrap_c_addr[ep];
        f_wrap_u.tid = f_wrap_c_tid[ep];
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_wrap_writes_q <= '0;
      f_wrap_first_grant_q <= 1'b0;
      f_wrap_full_q <= 1'b0;
      f_wrap_target_q <= 1'b0;
      f_wrap_done_q <= 1'b0;
      f_wrap_installed_q <= '0;
      f_wrap_ep_q <= '0;
      f_wrap_grants_q <= '0;
      f_wrap_releases_q <= '0;
      f_wrap_wa_valid_q <= 1'b0;
      f_wrap_wa_q <= '0;
    end else begin
      f_wrap_wa_valid_q <= o_w_valid && i_w_ready;
      f_wrap_wa_q <= {f_wrap_w.hart, f_wrap_w.put_id, f_wrap_w.epoch,
          f_wrap_w.addr, 1'b0, 6'b0, 1'b0};
      if (store_push) f_wrap_writes_q <= f_wrap_writes_q + 1'b1;
      if (i_g_valid && o_g_ready) f_wrap_first_grant_q <= 1'b1;
      if (store_count == StoreCountBits'(STORE_RECORDS) && store_twin_pending &&
          store_twin[store_head_index] &&
          store_zero[StoreIdxBits'(store_head_index + StoreIdxBits'(STORE_RECORDS - 1))] &&
          !store_twin[StoreIdxBits'(store_head_index + StoreIdxBits'(STORE_RECORDS - 1))] &&
          store_twin_addr == f_wrap_target + ADDR_WIDTH'(32) &&
          store_addr[store_head_index] == ADDR_WIDTH'(32'h80000020)) f_wrap_full_q <= 1'b1;
      for (int ep = 0; ep < MISSES; ep++) begin
        if (o_d_valid[ep] && i_d_ready[ep]) begin
          f_wrap_grants_q[ep] <= 1'b1;
          if (f_wrap_full_q && f_wrap_d_opcode[ep] == coherence_pkg::GetMZero &&
              f_wrap_d_addr[ep] == f_wrap_target) begin
            f_wrap_target_q <= 1'b1;
            f_wrap_ep_q <= EpBits'(ep);
          end
        end
        if (i_g_valid && ep_g_ready[ep]) f_wrap_grants_q[ep] <= 1'b0;
        if (o_c_valid[ep] && i_c_ready[ep]) begin
          f_wrap_releases_q[ep] <= 1'b1;
          if (f_wrap_target_q && f_wrap_ep_q == EpBits'(ep) && &f_wrap_installed_q)
            f_wrap_done_q <= 1'b1;
        end
        if (i_u_valid && ep_u_ready[ep]) f_wrap_releases_q[ep] <= 1'b0;
      end
      if (f_wrap_target_q && active && array_update_phase && update_ready &&
          update_addr_q[ADDR_WIDTH-1:6] == f_wrap_target[ADDR_WIDTH-1:6] &&
          update_mask_q == '1 && image_q == '0 && state_q == coherence_pkg::Modified)
        f_wrap_installed_q[update_addr_q[5]] <= 1'b1;
    end
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
`ifndef ZERO_REQUEST_PROOF
    assume (!i_read_valid);
`endif
    assume (!i_write_atomic && !i_write_sc && !i_p_valid);
    // The schedule presents no store-queue hint or claim, so no gather window
    // or full-buffer claim stretches it; its scalar writes fill no sector, so
    // no full pair forms or holds either.
    assume (!i_write_more && !i_next_same);
    assume (i_wa_valid == f_wrap_wa_valid_q && i_wa == f_wrap_wa_q);
    assume (i_address == f_wrap_address && i_write_data == 0 && i_write_tag == 0);
    assume (i_write_mask == (f_wrap_write ? 8'hff : 0));
    assume (i_write_zero == (f_wrap_write &&
        (f_wrap_writes_q == StoreCountBits'(1) ||
         f_wrap_writes_q == StoreCountBits'(STORE_RECORDS))));
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (i_g_valid == f_wrap_g_valid && i_g == f_wrap_g);
    assume (i_u_valid == f_wrap_u_valid && i_u == f_wrap_u);
    p_zero_progress_other : cover (!i_rst && f_wrap_full_q && f_wrap_done_q && !f_wrap_same);
    p_zero_progress_same : cover (!i_rst && f_wrap_full_q && f_wrap_done_q && f_wrap_same);
  end
`undef L1D_ZERO_SCHEDULE
`endif
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_zero_cover_twin : cover (store_pop && operation_q == TwinOp);
      p_zero_cover_twin_victim : cover (active && phase_q == Freeze && operation_q == TwinOp);
      p_zero_cover_lookahead : cover (store_acquire && operation_q == LookaheadOp &&
          zero_acquire_q);
      p_zero_cover_twin_wait :
      cover (store_twin_pending && store_count == StoreCountBits'(STORE_RECORDS));
      p_zero_cover_fallback : cover (store_acquire && operation_q == StoreOp &&
          store_zero[store_selected_q] && !store_twin[store_selected_q] && !zero_acquire_q);
`ifdef FULL_WRITES
      // Full pairs: a head and a look-ahead pair acquisition, a data twin's
      // installation, and a full lower record whose partial upper record
      // leaves it to acquire with GetM.
      p_full_cover_pair : cover (store_acquire && operation_q == StoreOp && pair_acquire_q);
      p_full_cover_lookahead : cover (store_acquire && operation_q == LookaheadOp &&
          pair_acquire_q);
      p_full_cover_twin : cover (store_pop && operation_q == TwinOp &&
          !store_zero[store_head_index]);
      p_full_cover_fallback : cover (store_acquire && store_full[store_selected_q] &&
          !store_addr[store_selected_q][5] && !store_zero[store_selected_q] &&
          store_upper[StoreIdxBits'(store_selected_q + StoreIdxBits'(1))] && !zero_acquire_q);
      p_withdraw_full_cover : cover (WITHDRAW_ABSORBED_W && active && wb_selected_q &&
          wb_valid[wb_select_q] && wb_absorbed[wb_select_q] && !o_w_valid &&
          store_pop && operation_q == TwinOp && !store_zero[store_head_index]);
      // The gather and pair windows hold a record: Idle keeps a growing sole
      // head, or a full lower head whose upper record grows; a store pop
      // stops its continuation before such a next record.
      p_full_hold_cover_gather_head : cover (active && phase_q == Idle && gather_open &&
          store_count == StoreCountBits'(1) && gather_grow[store_head_index]);
      p_full_hold_cover_pair_head : cover (active && phase_q == Idle && pair_open &&
          store_count == StoreCountBits'(2) && gather_pair_wait[store_head_index]);
      p_full_hold_cover_gather_next : cover (store_pop && operation_q == StoreOp && tail_q &&
          gather_open && store_count == StoreCountBits'(2) && gather_grow[store_next_index]);
      p_full_hold_cover_pair_next : cover (store_pop && operation_q == StoreOp && tail_q &&
          pair_open && store_count == StoreCountBits'(3) && gather_pair_wait[store_next_index]);
      // The claim grants credit beside an allocating push at one below capacity,
      // and a claimed write combines into the youngest record at capacity.
      p_full_credit_cover_three : cover (store_push && !store_combined && merge_claim &&
          store_count == StoreCountBits'(STORE_RECORDS - 1) && store_credit);
      p_full_credit_cover_four :
      cover (store_push && store_combined && store_count == StoreCountBits'(STORE_RECORDS));
`endif
    end
`endif
`undef L1D_ZERO_CHECKS
`endif
  // Answer checks: simulation runs them always, and the formal answer tasks
  // define READ_ANSWER_PROOF to check them alone. Every answer completes an
  // unanswered read once, outside probe service, never while a hold that
  // preceded the read's allocation remains, and with the read's own dword of
  // the grant or row that answers it.
`ifndef SYNTHESIS
`ifdef FORMAL
`ifdef READ_ANSWER_PROOF
`define COHERENCE_L1D_ANSWER_CHECKS
`endif
`else
`define COHERENCE_L1D_ANSWER_CHECKS
`endif
`endif
`ifdef COHERENCE_L1D_ANSWER_CHECKS
  logic [7:0] f_answer_failure, f_answer_bypass, f_answer_completion, f_answer_held_q;
  logic [7:0] f_answer_check_q, f_answer_bypassed_q;
  logic [7:0] f_answer_hold_at_alloc, f_answer_hold_now;
  logic [63:0] f_answer_data_q[8];
`ifdef FROST_RVY
  // The other dword and tag of an answer, {tag, dword}, from its data's source.
  logic [64:0] f_answer_cap_q[8];
  logic [ 7:0] f_answer_bad_cap;
  function automatic logic [64:0] f_answer_cap(input logic [1:0] dword, input logic [255:0] data,
                                               input logic [1:0] tags);
    f_answer_cap = {tags[dword[1]], data[64*{dword[1], !dword[0]}+:64]};
  endfunction
`endif
  assign f_answer_failure = fail_clear_q ? 8'd1 << fail_clear_slot_q : 8'd0;
  assign f_answer_bypass = bypass_valid ? 8'd1 << bypass_id : 8'd0;
  assign f_answer_completion = (rd_complete | f_answer_bypass) & ~f_answer_failure;
  always_comb begin
    f_answer_hold_at_alloc = '0;
    f_answer_hold_now = '0;
    for (int slot = 0; slot < 8; slot++) begin
      for (int holder = 0; holder < STORE_RECORDS; holder++) begin
        f_answer_hold_at_alloc[slot] |= o_block_valid[holder] &&
            i_address[5+:MergeBlockBits] == o_block_addr[holder][5+:MergeBlockBits] &&
            (i_read_kind != ReadLoad ||
             blocks_load(o_block_word_mask[holder], i_address[4:0], i_read_size));
        f_answer_hold_now[slot] |= o_block_valid[holder] &&
            rd_addr_q[slot][5+:MergeBlockBits] == o_block_addr[holder][5+:MergeBlockBits] &&
            (rd_kind_q[slot] != ReadLoad ||
             blocks_load(o_block_word_mask[holder], rd_addr_q[slot][4:0], rd_size_q[slot]));
      end
      for (int wb_slot = 0; wb_slot < 2; wb_slot++) begin
        f_answer_hold_at_alloc[slot] |= wb_live[wb_slot] &&
            i_address[5+:MergeBlockBits] == wb_addr[wb_slot][5+:MergeBlockBits];
        f_answer_hold_now[slot] |= wb_live[wb_slot] &&
            rd_addr_q[slot][5+:MergeBlockBits] == wb_addr[wb_slot][5+:MergeBlockBits];
      end
    end
  end
  // The slots the hit path holds in stages 2 to 4, which it answers itself.
  logic [7:0] f_answer_path, f_answer_path_next_q;
  assign f_answer_path = (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0) |
      (s3_valid_q ? 8'd1 << s3_slot_q : 8'd0) | (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0);
  // Each completion source's slots: hit, fill, failure, hit path, attached
  // grant answers and merged hits. A slot takes at most one per cycle.
  logic [5:0][7:0] f_answer_src;
  logic [7:0] f_answer_multi;
  assign f_answer_src[0] = read_hit ?
      8'd1 << (phase_q == LocalReadReady ? atomic_read_q : selected_read_q) : 8'd0;
  assign f_answer_src[1] = grant_bypass ? 8'd1 << failure_read_slot :
      read_fill ? 8'd1 << fill_read_slot : 8'd0;
  assign f_answer_src[2] = f_answer_failure;
  assign f_answer_src[3] = (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0) |
      (bypass_path_s3 ? 8'd1 << s3_slot_q : 8'd0);
  assign f_answer_src[4] = grant_service ? grant_attached : 8'd0;
  assign f_answer_src[5] = merge_hit_slots;
  always_comb begin
    f_answer_multi = '0;
    for (int slot = 0; slot < 8; slot++)
      f_answer_multi[slot] = !$onehot0({f_answer_src[0][slot], f_answer_src[1][slot],
          f_answer_src[2][slot], f_answer_src[3][slot], f_answer_src[4][slot],
          f_answer_src[5][slot]});
  end
  // Per-slot violations; each check below covers all eight slots.
  logic [7:0] f_answer_bad_merge, f_answer_bad_data, f_answer_bad_grant, f_answer_lost;
  always_comb begin
    for (int slot = 0; slot < 8; slot++) begin
      f_answer_bad_merge[slot] = (merge_hit_slots[slot] || merge_attach_slots[slot]) &&
          !(rd_addr_q[slot][ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5] &&
            rd_kind_q[slot] == ReadLoad && operation_q == ReadOp &&
            selected_read_q != 3'(slot));
      f_answer_bad_data[slot] = f_answer_check_q[slot] &&
          (f_answer_bypassed_q[slot] ?
           !(o_read_valid && o_read_id == 3'(slot) && o_read_data == f_answer_data_q[slot]) :
           (rd_valid_q[slot] &&
            !(rd_ready_q[slot] && rd_data_q[slot] == f_answer_data_q[slot])));
`ifdef FROST_RVY
      f_answer_bad_cap[slot] = f_answer_check_q[slot] &&
          (f_answer_bypassed_q[slot] ?
           ({o_read_ctag, o_read_hi} != f_answer_cap_q[slot]) :
           (rd_valid_q[slot] && (rd_cap_q[slot] != f_answer_cap_q[slot])));
`endif
      f_answer_bad_grant[slot] = grant_answer_slots[slot] && !(rd_kind_q[slot] == ReadLoad &&
          rd_addr_q[slot][ADDR_WIDTH-1:5] == grant_q.addr[ADDR_WIDTH-1:5] &&
          !grant_q.error && grant_q.opcode != coherence_pkg::GrantFail) ||
          (grant_bypass && failure_read_slot == 3'(slot) &&
           !(rd_kind_q[slot] == ReadLoad &&
             rd_addr_q[slot][ADDR_WIDTH-1:5] == grant.addr[ADDR_WIDTH-1:5] &&
             !grant.error && grant.opcode != coherence_pkg::GrantFail));
      f_answer_lost[slot] = Multi && grant_install && grant_ep_q != '0 &&
          !selected_grant_store && rd_wait_q[slot] && !rd_wait_release_q[slot] &&
          rd_wait_ep_q[slot] == grant_ep_q && rd_kind_q[slot] == ReadLoad &&
          rd_valid_q[slot] && !rd_ready_q[slot];
    end
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && active) begin
      p_answer_once :
      assert (((rd_complete | f_answer_bypass) & ~(rd_valid_q & ~rd_ready_q)) == '0);
      p_answer_single_source : assert (f_answer_multi == '0);
      // The hit path's answer is ordered at its stage-2 array read, which
      // starts only outside probe service, so a probe may arrive before the
      // answer; every other completion falls outside probe service.
      p_answer_probe_order : assert ((f_answer_completion & ~f_answer_src[3]) == '0 ||
          (!probe_valid_q && cut_phase_q == CutIdle));
      p_answer_store_order : assert ((f_answer_completion & f_answer_held_q) == '0 &&
          !(path_take && f_answer_hold_now[path_id_q]));
      p_answer_merge_sector : assert (f_answer_bad_merge == '0);
      p_answer_merge_row : assert (merge_hit_slots == '0 ||
          (array_hit && array_data_valid && !shadow_q &&
           array_addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5]));
      // No grant answer or merge takes a slot the hit path holds, so each
      // slot completes once across the hit path and the answers; the merge's
      // registered exclusion names exactly the hit path's slots.
      p_answer_path_disjoint : assert (((grant_answer_slots | merge_hit_slots |
          merge_attach_slots | (grant_bypass ? 8'd1 << failure_read_slot : 8'd0)) &
          f_answer_path) == '0);
      p_answer_path_next : assert (f_answer_path_next_q == f_answer_path);
      p_answer_data : assert (f_answer_bad_data == '0);
`ifdef FROST_RVY
      p_answer_cap : assert (f_answer_bad_cap == '0);
`endif
      // A grant answers only ordinary loads of its own sector, after a
      // successful grant, and no attached load outlives the installation
      // unanswered.
      p_answer_grant_sector : assert (f_answer_bad_grant == '0);
      p_answer_attached : assert (f_answer_lost == '0);
      // Attached-load grant service transitions at least one valid, unready
      // ordinary load to ready on that edge without bypass collision, and
      // every promoted speculative grant answers at least one attached load.
      p_answer_attached_service : assert (!grant_attached_service ||
          |(rd_ready_next & ~rd_ready_q & grant_attached));
      p_answer_promoted_attached : assert (!(grant_service && grant_prefetch_q &&
          ld_pf_attached_q[grant_ep_q]) || |grant_attached);
    end
    for (int slot = 0; slot < 8; slot++) begin
      // A hold present at allocation lasts until no holder matches the read.
      if (i_rst) f_answer_held_q[slot] <= 1'b0;
      else if (i_read_valid && i_read_id == 3'(slot))
        f_answer_held_q[slot] <= f_answer_hold_at_alloc[slot];
      else if (!f_answer_hold_now[slot]) f_answer_held_q[slot] <= 1'b0;
      f_answer_check_q[slot] <= !i_rst && (grant_answer_slots[slot] || merge_hit_slots[slot] ||
          (grant_bypass && failure_read_slot == 3'(slot)));
      f_answer_bypassed_q[slot] <= !i_rst && bypass_valid && bypass_id == 3'(slot);
      f_answer_path_next_q[slot] <= !i_rst && merge_path_next[slot];
      f_answer_data_q[slot] <= grant_bypass ? grant.data[64*rd_addr_q[slot][4:3]+:64] :
          grant_answer_slots[slot] ?
          grant_q.data[64*rd_addr_q[slot][4:3]+:64] : array_data[64*rd_addr_q[slot][4:3]+:64];
`ifdef FROST_RVY
      f_answer_cap_q[slot] <= f_answer_cap(
          rd_addr_q[slot][4:3],
          grant_bypass ? grant.data : grant_answer_slots[slot] ? grant_q.data : array_data,
          grant_bypass ? grant.ctag : grant_answer_slots[slot] ? grant_q.ctag : array_ctag
      );
`endif
    end
  end
`undef COHERENCE_L1D_ANSWER_CHECKS
`endif
`ifdef FORMAL
`ifdef STORE_BANK_PROOF
  always_ff @(posedge i_clk) if (!i_rst) begin
    if (array_ready && array_req_valid) begin
      p_store_no_bank_exact : assert (array_no_bank ==
          (((next_store_q || (phase_q == Lookup && operation_q == StoreOp)) &&
            !store_zero[store_head_index] && !store_twin[store_head_index]) ||
           (phase_q == Lookup && operation_q == LookaheadOp)));
      if (array_no_bank && (operation_q == StoreOp || next_store_q))
        p_store_no_bank_sealed : assert (pending_q && store_valid[store_head_index] &&
            store_sealed[store_head_index] && array_request_addr == pending_addr_q &&
            pending_addr_q == store_addr[store_head_index]);
      if (array_no_bank && operation_q == LookaheadOp)
        p_look_no_bank_valid : assert (store_valid[store_selected_q] &&
            array_request_addr == lookup_addr_q);
    end
    if (|f_array_capture) p_store_taint_array_capture : assert (!f_row_tainted);
    if ((|f_local_capture) && f_store_lane[4:3] == atomic_addr_q[4:3])
      p_store_taint_local_capture : assert (!f_image_tainted);
    if (active && array_update_phase && update_ready && update_mask_q[f_store_lane])
      p_store_taint_update : assert (!f_image_tainted);
    if (o_r_valid && reply_q.data_valid)
      p_store_taint_probe_reply : assert (!f_reply_tainted);
    if (active && phase_q == LookupWait && array_valid && array_resp_no_bank)
      p_store_no_bank_response : assert ((operation_q == StoreOp || operation_q == LookaheadOp) &&
          !array_data_valid);
    c_store_taint_miss : cover (active && phase_q == LookupWait && array_valid &&
        array_resp_no_bank && !array_hit && f_row_tainted);
    c_store_taint_image : cover (f_image_tainted);
    c_store_probe_after_store : cover (probe_launch && operation_q == StoreOp && !array_no_bank);
    c_store_no_bank_take : cover (path_take && f_store_tags);
    c_look_no_bank_take : cover (active && operation_q == LookaheadOp && path_take && f_store_tags);
    c_look_no_bank_miss : cover (active && phase_q == LookupWait && array_valid &&
        operation_q == LookaheadOp && array_resp_no_bank && !array_hit && f_row_tainted);
    c_look_no_bank_hint_port : cover (active && operation_q == LookaheadOp &&
        hint_port_take && f_store_tags);
  end
`endif
`ifdef STORE_DATA_PROOF
  initial assert ($bits(ep_grant) == EpSlots * (ADDR_WIDTH + coherence_pkg::ChGBits));
  (* anyconst *) logic [ADDR_WIDTH-6:0] f_sector;
`ifdef STORE_BYTE_WORD
  (* anyconst *) logic [2:0] f_byte_lane;
  wire [4:0] f_byte = {2'(`STORE_BYTE_WORD), f_byte_lane};
`else
  (* anyconst *) logic [4:0] f_byte;
`endif
  logic f_byte_known_q;
  logic [7:0] f_byte_q;
  logic [ADDR_WIDTH-1:0] f_acquired_store_q;
  // Hit-path reads of the watched dword, through the stages.
  logic f_path2_q, f_path3_q, f_path4_q, f_path4_any_q, f_path4_known_q;
  logic f_path2_known_q, f_path3_known_q;
  logic [7:0] f_path2_byte_q, f_path3_byte_q, f_path4_byte_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_path2_q <= 1'b0;
      f_path3_q <= 1'b0;
      f_path4_q <= 1'b0;
      f_path4_any_q <= 1'b0;
    end else begin
      f_path2_q <= path_take && path_addr_q[ADDR_WIDTH-1:5] == f_sector &&
          path_addr_q[4:3] == f_byte[4:3];
      f_path3_q <= f_path2_q;
      f_path4_any_q <= f_path3_q && path_hit;
      f_path4_q <= f_path3_q && path_hit && f_path3_known_q;
    end
    f_path2_known_q <= f_byte_known_q;
    f_path2_byte_q <= f_byte_q;
    f_path3_known_q <= f_path2_known_q;
    f_path3_byte_q <= f_path2_byte_q;
    f_path4_known_q <= f_path3_known_q;
    f_path4_byte_q <= f_path3_byte_q;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_byte_known_q <= 1'b0;
      f_byte_q <= '0;
      f_acquired_store_q <= '0;
    end else begin
      if (active && phase_q == Acquire && operation_q == StoreOp && ep_request_ready[0])
        f_acquired_store_q <= pending_addr_q;
      // An owed twin is the head while its lower record's acquisition is still live.
      if (request_live && acquisition_store_q && !written_q && !twin_owed)
        p_store_data_1 : assert (pending_addr_q == f_acquired_store_q);
      if (active && array_update_phase && update_ready) begin
        if (operation_q == StoreOp) begin
          p_store_data_2 : assert (pending_q && !probe_valid_q);
          p_store_data_3 : assert (update_addr_q[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]);
          p_store_data_4 : assert (update_mask_q == pending_mask_q);
          if (pending_mask_q[f_byte])
            p_store_data_5 : assert (image_q[8*f_byte+:8] == pending_data_q[8*f_byte+:8]);
        end
        if (operation_q == GrantOp && selected_grant_store) begin
          p_store_data_8 : assert (pending_q && update_mask_q == '1);
          p_store_data_9 : assert (update_addr_q[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]);
          p_store_data_10 : assert (image_q[8*f_byte+:8] ==
              (pending_mask_q[f_byte] ? pending_data_q[8*f_byte+:8] : grant_q.data[8*f_byte+:8]));
        end
        if (update_addr_q[ADDR_WIDTH-1:5] == f_sector && update_mask_q[f_byte]) begin
          f_byte_known_q <= 1'b1;
          f_byte_q <= image_q[8*f_byte+:8];
        end
      end
      if (f_byte_known_q && array_valid && array_data_valid && array_hit &&
          array_addr[ADDR_WIDTH-1:5] == f_sector)
        p_store_data_6 : assert (array_data[8*f_byte+:8] == f_byte_q);
      if (f_byte_known_q && o_r_valid && reply_q.data_valid &&
          reply_q.addr[ADDR_WIDTH-1:5] == f_sector)
        p_store_data_7 : assert (reply_q.data[8*f_byte+:8] == f_byte_q);
      // A hit-path answer for the sector holds the byte as of its stage-1
      // edge, which writes nothing to its set; the line was installed by then.
      if (f_path4_q || (f_path3_q && path_hit && f_path3_known_q))
        p_store_data_path :
        assert ((!f_path4_q || path_data[8*f_byte[2:0]+:8] == f_path4_byte_q) &&
                (!(f_path3_q && path_hit && f_path3_known_q) ||
                 path_dword[8*f_byte[2:0]+:8] == f_path3_byte_q));
      if (f_path4_any_q) p_store_data_path_known : assert (f_path4_known_q);
      cover (tail_q && probe_capture && probe_in.addr[ADDR_WIDTH-1:5] == tail_addr[ADDR_WIDTH-1:5]);
      cover (tail_q && o_fatal && o_fatal_addr == acquisition_q.addr);
    end
  end
`endif
`ifdef LOCAL_ATOMIC_PROOF
  // A failed read completes a cycle after its grant. A lookup keeps its read
  // valid and unready only if that slot stays out of selection until then, so
  // the slot stays owned. The owner tasks assume this; the owned tasks prove it.
  always_ff @(posedge i_clk)
    if (!i_rst && fail_clear_q) p_local_failed_owned : assert (rd_owned_q[fail_clear_slot_q]);
  // The owner tasks also assume these facts about the atomic in service, and
  // the owned tasks prove them. An atomic's write data is pending only for a
  // granted atomic that has not written.
  always_ff @(posedge i_clk)
    if (!i_rst && atomic_write_q)
      p_local_write_pending : assert (atomic_q && atomic_granted_q && !atomic_written_q);
  // An atomic write's update runs while its data waits.
  always_ff @(posedge i_clk)
    if (!i_rst && operation_q == AtomicWriteOp &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
         phase_q == Update || phase_q == UpdateWait))
      p_local_write_op : assert (atomic_write_q);
  // A remote AMO's acquisition starts with the AMO in service.
  always_ff @(posedge i_clk)
    if (!i_rst && active && operation_q == ReadOp && phase_q == Acquire &&
        rd_kind_q[selected_read_q] == ReadAMO)
      p_local_amo_acquire : assert (atomic_q && !atomic_sc_q && !atomic_local_q && !live[0]);
  // Endpoint 0's AMO acquisition belongs to the remote AMO in service.
  always_ff @(posedge i_clk)
    if (!i_rst && live[0] && acquisition_q.opcode == coherence_pkg::Atomic)
      p_local_acquired_amo : assert (atomic_q && !atomic_sc_q && !atomic_local_q);
  // The local phases serve a local atomic.
  always_ff @(posedge i_clk)
    if (!i_rst && (phase_q == LocalReadReady || phase_q == LocalWaitWrite ||
                   phase_q == LocalMerge || phase_q == LocalRelease || phase_q == LocalFail))
      p_local_phase : assert (atomic_q && atomic_local_q);
  // A grant belongs to the atomic in service.
  always_ff @(posedge i_clk)
    if (!i_rst && atomic_granted_q) p_local_granted : assert (atomic_q);
  // Endpoint 0's SC acquisition belongs to the remote SC in service.
  always_ff @(posedge i_clk)
    if (!i_rst && live[0] && acquisition_sc_q)
      p_local_acquired_sc : assert (atomic_q && atomic_sc_q && !atomic_local_q);
`endif
  // The local owned tasks and the stream ownership task read these lemmas.
`ifdef READ_OWNER_PROOF
  // f_owner[ep] marks an endpoint that owns a read's slot, endpoint 0 through
  // U and the others until the read installs or fails, and f_owner_slot[ep]
  // names that slot. An owner's slot flag is set and owners hold distinct
  // slots, so one owner's clear leaves the others'.
  logic [MISSES-1:0] f_owner;
  logic [2:0] f_owner_slot[MISSES];
  logic f_owner_phase, f_owner_flag, f_owner_distinct, f_owner_fail, f_owner_pending;
  logic f_owner_free, f_direct_pending;
  always_comb begin
    for (int ep = 0; ep < MISSES; ep++) begin
      f_owner_slot[ep] = ep == 0 ? acquisition_read_q : ld_read_q[ep];
      f_owner[ep] = live[ep] && !ep_store[ep] &&
          (ep == 0 ? !acquisition_sc_q : !ld_prefetch_q[ep] && !installed_q[ep]);
    end
    f_owner_phase = 1'b1;
    f_owner_flag = 1'b1;
    f_owner_distinct = 1'b1;
    f_owner_fail = 1'b1;
    f_owner_pending = 1'b1;
    f_owner_free = 1'b0;
    for (int ep = 0; ep < MISSES; ep++) begin
      if (ep != 0 && !live[ep]) f_owner_free = 1'b1;
      if (!$onehot(f_ep_phase[ep])) f_owner_phase = 1'b0;
      if (f_owner[ep] && !rd_owned_q[f_owner_slot[ep]]) f_owner_flag = 1'b0;
      for (int other = ep + 1; other < MISSES; other++)
      if (f_owner[ep] && f_owner[other] && f_owner_slot[ep] == f_owner_slot[other])
        f_owner_distinct = 1'b0;
      if (fail_owner_q && f_owner[ep] && f_owner_slot[ep] == fail_clear_slot_q)
        f_owner_fail = 1'b0;
      // Phase bits 1 to 3 are SendD, WaitG and Grant: a grant is still to
      // come. An endpoint is done only after it installs or fails.
      if (ep != 0 && |f_ep_phase[ep][3:1] && installed_q[ep]) f_owner_pending = 1'b0;
      if (ep != 0 && ld_done_q[ep] && !installed_q[ep]) f_owner_pending = 1'b0;
    end
`ifdef STREAM_UNBOUNDED_PROOF
    // UpdateWait makes no write offer. With the array idle, a low update_ready
    // therefore identifies a live write_pipe_q token. A clean maintenance
    // visit skips the write and returns with update_ready already high.
    if (Overlap && active && phase_q == UpdateWait &&
        (operation_q != MaintOp || !update_ready)) begin
      if (retiring != write_actions) f_owner_pending = 1'b0;
      if (!update_done && (f_arr_phase != 4'd1 || update_ready)) f_owner_pending = 1'b0;
    end
    // A handoff takes exactly the commit cycle. The retiring reader remains
    // the only one its installation can clear. The next grant already owns
    // a different endpoint in Done, or a selected load still has no owner.
    if (overlap_grant && (!grant_valid || grant_failure || grant_is_store || grant_pick == '0))
      f_owner_pending = 1'b0;
    if (next_lookup) begin
      if (phase_q != UpdateWait || !update_done ||
          !$onehot({next_grant_q, next_store_q, next_read_q})) f_owner_pending = 1'b0;
      if (next_grant_q && (next_grant_ep_q == '0 || !f_ep_phase[next_grant_ep_q][4] ||
          ep_store[next_grant_ep_q] || installed_q[next_grant_ep_q] ||
          (retiring.op == GrantOp && retiring.ep == next_grant_ep_q))) f_owner_pending = 1'b0;
      if (active && next_read_q && (!rd_valid_q[selected_read_q] || rd_ready_q[selected_read_q] ||
          rd_owned_q[selected_read_q] || rd_wait_q[selected_read_q] ||
          rd_kind_q[selected_read_q] != ReadLoad || path_owned[selected_read_q] ||
          (s2_valid_q && s2_slot_q == selected_read_q) ||
          (path_req_q && path_id_q == selected_read_q))) f_owner_pending = 1'b0;
    end
`endif
  end
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_owned_phase : assert (f_owner_phase);
      p_owned_flag : assert (f_owner_flag);
      p_owned_distinct : assert (f_owner_distinct);
      p_owned_fail : assert (f_owner_fail);
      p_owned_pending : assert (f_owner_pending && f_direct_phase && f_direct_pending);
      p_owned_operation : assert (operation_q <= (TwinLine ? TwinOp : LookaheadOp) &&
          (StreamEnabled || operation_q != PrefetchOp));
      p_owned_free : assert (!load_ep_free || f_owner_free);
`ifdef STREAM_UNBOUNDED_PROOF
      // The controller consumes every array reply before starting later work.
      // A read cannot outlive the bounded array operation and reuse its slot.
      p_read_array_count : assert (f_arr_count_valid);
      p_read_array_reply : assert (array_valid ==
          (f_arr_phase == 4'd4 || (f_arr_phase == 4'd3 && f_arr_early_reply)));
      if (active && !(o_fatal && operation_q == AtomicWriteOp)) begin
        if (phase_q == LookupWait && !prefetch_fast)
          p_read_array_wait : assert (f_arr_phase == 4'd2 || f_arr_phase == 4'd3 ||
              f_arr_phase == 4'd4);
        else
          p_read_array_rest : assert ((next_grant_q ? f_arr_phase == 4'd2 :
              (f_arr_phase == 4'd0 || f_arr_phase == 4'd1 || f_arr_phase == 4'd5)) &&
              !array_valid);
      end
      // Grant lookup uses the captured prefetch class while the endpoint
      // retains the class of its current acquisition.
      if (operation_q == GrantOp && grant_ep_q != '0 &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait))
        p_owned_grant_prefetch : assert (grant_prefetch_q == ld_prefetch_q[grant_ep_q]);
      c_owned_grant_prefetch : cover (operation_q == GrantOp && grant_ep_q != '0 &&
          (phase_q == Lookup || phase_q == LookupWait) && grant_prefetch_q);
      // An active shadow lookup without a hit-path answer still owns its load.
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
          shadow_q && !path_hit_q)
        p_owned_shadow_kind : assert (rd_kind_q[selected_read_q] == ReadLoad &&
            (phase_q != LookupWait || selected_kind_q == ReadLoad));
      c_owned_shadow_kind : cover (active && operation_q == ReadOp &&
          phase_q == LookupWait && shadow_q && !path_hit_q);
      // A stage-1 hit-path request and a valid, unanswered stage-2 slot hold ordinary loads.
      if (path_req_q)
        p_read_path_req_load : assert (rd_kind_q[path_id_q] == ReadLoad);
      c_read_path_req_load : cover (active && path_req_q && rd_valid_q[path_id_q] &&
          !rd_ready_q[path_id_q]);
      if (s2_valid_q && rd_valid_q[s2_slot_q] && !rd_ready_q[s2_slot_q])
        p_read_path_s2_load : assert (rd_kind_q[s2_slot_q] == ReadLoad);
      c_read_path_s2_load : cover (active && s2_valid_q && rd_valid_q[s2_slot_q] &&
          !rd_ready_q[s2_slot_q]);
`endif
      // Endpoint 0's read-install flag matches UpdateWait on a non-store,
      // non-SC grant for endpoint 0.
      p_owned_install_read : assert (install_read_q == (phase_q == UpdateWait &&
          operation_q == GrantOp && grant_ep_q == '0 && !selected_grant_store &&
          !acquisition_sc_q));
      if (operation_q == LookaheadOp &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire))
        p_owned_lookahead : assert (acq_ep_q != '0);
      // An acquisition for anything but a read marks its endpoint as a store
      // or a prefetch, or is the SC on endpoint 0.
      if (active && phase_q == Acquire) begin
        p_owned_acquire : assert (operation_q == ReadOp ||
            operation_q == StoreOp ||
            (operation_q == LookaheadOp && acq_ep_q != '0) ||
            (operation_q == SCOp && atomic_q && atomic_sc_q && acq_ep_q == '0 && !request_live) ||
            (operation_q == PrefetchOp && StreamEnabled && acq_ep_q != '0));
      end
      // Phase bit 4 is Done: an installing grant's endpoint waits there.
      if (operation_q == GrantOp && grant_ep_q != '0 &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait))
        p_owned_install : assert (int'(grant_ep_q) < MISSES && f_ep_phase[grant_ep_q][4] &&
            !installed_q[grant_ep_q] && grant_store_q == ep_store[grant_ep_q]);
`ifdef LOCAL_ATOMIC_PROOF
      // A remote atomic's grant leaves endpoint 0 in its Done phase until the
      // write completes, and endpoint 0 waits there while its grant installs.
      if (atomic_granted_q && !atomic_local_q && !atomic_written_q)
        p_owned_atomic_done : assert (f_ep_phase[0][4] && !done_q);
      if (atomic_granted_q && !atomic_local_q)
        p_owned_atomic_granted : assert (|f_ep_phase[0][6:4]);
      if (operation_q == GrantOp && grant_ep_q == '0 &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait))
        p_owned_install0 : assert (f_ep_phase[0][4] && !done_q && !atomic_granted_q &&
            grant_store_q == ep_store[0]);
      // An acquisition clears endpoint 0's done flag, so its request phases
      // find it clear.
      if (|f_ep_phase[0][3:1]) p_owned_done0 : assert (!done_q);
      // A read under lookup or acquisition stays valid and unready, but the
      // hit path may answer a shadow lookup's read once it hits.
      if (active && operation_q == ReadOp &&
          (phase_q == LocalCheck || phase_q == Acquire ||
           ((phase_q == Lookup || phase_q == LookupWait) &&
            (!(first_lookup ? shadow_now : shadow_q) || (shadow_q && !path_hit_q)))))
        p_owned_read_live : assert (rd_valid_q[selected_read_q] &&
            !rd_ready_q[selected_read_q]);
`endif
      // Only a direct GetS owns a selected slot before LookupWait finishes.
      if (operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait ||
                                    phase_q == LocalCheck || phase_q == Acquire))
        p_owned_selected : assert (rd_owned_q[selected_read_q] == direct_sent_q);
      // The read selector passes over waiting slots, merging and the hit
      // path's early attachment leave out the selected one, and an attachment
      // returns the controller to Idle, so the read under lookup is not
      // waiting either.
      if (operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait ||
                                    phase_q == LocalCheck || phase_q == Acquire))
        p_owned_selected_no_wait : assert (!rd_wait_q[selected_read_q]);
      // An owned read waits on no endpoint: it acquired because it missed every
      // live line, and attachment and merging take only unowned slots. A grant
      // that answers its owner's read, launched or bypassed, so answers no
      // waiter on the same slot.
      p_owned_not_waiting : assert (!(rd_owned_q & rd_wait_q));
`ifdef STREAM_UNBOUNDED_PROOF
      // The stream tasks also state failed-read ownership directly. A read
      // lookup's read stays valid and unready,
      // so its slot is not reallocated before LookupWait ends. The hit path may
      // answer a shadow lookup's read once it hits, and holds the hit from
      // stage 4 on.
      if (fail_clear_q) p_owned_failed_read : assert (rd_owned_q[fail_clear_slot_q]);
      // As p_owned_install0 for the local tasks: endpoint 0 waits in Done
      // while its grant installs, so its read slot is not released and reused
      // before the install answers it.
      if (operation_q == GrantOp && grant_ep_q == '0 &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait))
        p_owned_stream_install0 : assert (f_ep_phase[0][4] && !done_q);
      // As p_owned_done0: an acquisition clears endpoint 0's done flag, so
      // its request phases find it clear.
      if (|f_ep_phase[0][3:1]) p_owned_stream_done0 : assert (!done_q);
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
          !(first_lookup ? shadow_now : shadow_q))
        p_owned_lookup_read : assert (rd_valid_q[selected_read_q] &&
            !rd_ready_q[selected_read_q]);
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
          shadow_q && !path_hit_q)
        p_owned_shadow_read : assert (rd_valid_q[selected_read_q] &&
            !rd_ready_q[selected_read_q]);
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
          shadow_q && s4_valid_q && s4_slot_q == selected_read_q)
        p_owned_shadow_hit : assert (path_hit_q);
`endif
    end
`endif
`ifdef LOCAL_ATOMIC_PROOF
  (* anyconst *) logic [4:0] f_local_byte;
  logic [7:0] f_local_saved_q;
  logic [ADDR_WIDTH-6:0] f_local_sector_q;
  logic f_local_seen_q = 0, f_local_written_q = 0;
  logic f_local_sector_clear, f_local_lookup_clear;
  always_comb begin
    f_local_sector_clear = 1'b1;
    f_local_lookup_clear = 1'b1;
    for (int ep = 1; ep < MISSES; ep++) begin
      f_local_sector_clear &= !live[ep] || ld_line_q[ep] != atomic_addr_q[ADDR_WIDTH-1:5];
      f_local_lookup_clear &= !live[ep] || ld_line_q[ep] != lookup_addr_q[ADDR_WIDTH-1:5];
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_local_seen_q <= 0;
      f_local_written_q <= 0;
      f_local_saved_q <= 0;
      f_local_sector_q <= 0;
    end else begin
      if (operation_q == SCOp &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == LocalCheck))
        p_local_sc_lookup: assert (lookup_addr_q == atomic_addr_q);
      if ((phase_q == LookupWait || phase_q == LocalCheck) &&
          (operation_q == SCOp || (operation_q == ReadOp &&
           rd_kind_q[selected_read_q] == ReadAMO))) begin
        p_local_lookup_stable: assert (lookup_addr_q == $past(lookup_addr_q));
        p_local_conflict_sample: assert (same_line || f_local_lookup_clear);
      end
      if (phase_q == LocalCheck && !local_conflict_q)
        p_local_admit_sector: assert (f_local_lookup_clear);
      if (local_decision && local_hit_q) begin
        f_local_seen_q <= 1;
        f_local_written_q <= 0;
        f_local_saved_q <= image_q[8*f_local_byte+:8];
        f_local_sector_q <= lookup_addr_q[ADDR_WIDTH-1:5];
      end
      if (atomic_local_q && phase_q == LocalMerge && active) begin
        if (atomic_mask_q[f_local_byte]) f_local_saved_q <= atomic_data_q[8*f_local_byte+:8];
      end
      if (atomic_local_q && atomic_done_q) f_local_written_q <= 1;
      if (atomic_local_q) begin
        p_local_active: assert (atomic_q);
        p_local_lookup_owner: assert (lookup_addr_q == atomic_addr_q);
        p_local_image: assert (image_q[8*f_local_byte+:8] == f_local_saved_q);
        p_local_exclusion: assert (!request_live && !pending_q && !store_push &&
            !probe_valid_q && !o_p_ready && !o_cut_hold && !grant_ready && !ep_request_valid[0]);
        p_local_service: assert (phase_q == LocalReadReady || phase_q == LocalWaitWrite ||
            phase_q == LocalMerge || phase_q == LocalFail || phase_q == LocalRelease ||
            ((phase_q == Update || phase_q == UpdateWait) && operation_q == AtomicWriteOp));
        p_local_protected: assert (i_atomic_protected);
        p_local_permission: assert (state_q == coherence_pkg::Modified);
        p_local_sector: assert (f_local_sector_clear);
        if (phase_q == LocalRelease && atomic_granted_q)
          p_local_release: assert (atomic_written_q && (atomic_done_q || f_local_written_q));
        if (phase_q == LocalFail)
          p_local_failure: assert (!atomic_granted_q && !atomic_write_q && !o_sc_write_pending);
        if (phase_q == LocalReadReady)
          p_local_read: assert (rd_valid_q[atomic_read_q] && !rd_ready_q[atomic_read_q]);
      end
      if (f_local_seen_q && o_r_valid && reply_q.addr[ADDR_WIDTH-1:5] == f_local_sector_q
          && reply_q.data_valid && f_local_written_q)
        p_local_probe_data: assert (reply_q.data[8*f_local_byte+:8] == f_local_saved_q);
      // A subsequent update or replacement starts a separate observation.
      if (array_update_phase && !atomic_local_q && operation_q != ProbeOp &&
          update_addr_q[ADDR_WIDTH-1:5] == f_local_sector_q) f_local_seen_q <= 0;
      p_local_probe_cover: cover (f_local_seen_q && f_local_written_q && o_r_valid);
      p_local_fail_cover: cover (atomic_local_q && phase_q == LocalFail && i_sc_result_ready);
      p_local_live_cover: cover (atomic_local_q && any_live && atomic_done_q);
      p_local_release_cover: cover (atomic_local_q && phase_q == LocalRelease && i_p_valid);
    end
  end
  // RVY: the capability tags of the local atomic's image, beside its bytes
  // above. A capability atomic (SC.Y, AMOSWAP.Y) writes one whole granule
  // and its tag in the merge; any other atomic clears the tag of each
  // granule it writes; a granule it does not write keeps its tag until the
  // image is installed, and a probe answered after the atomic sees the
  // merged tags. The interface's capability write is the whole aligned
  // granule (i_write_cap's port comment).
  if (RVY) begin : gen_ycap_local_proof
    logic [1:0] f_ycap_saved_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        f_ycap_saved_q <= '0;
      end else begin
        if (i_write_cap && (|i_write_mask))
          assume (i_write_mask == 8'hff && i_address[3:0] == '0);
        if (local_decision && local_hit_q) f_ycap_saved_q <= image_ctag_q;
        if (atomic_local_q && phase_q == LocalMerge && active) begin
          for (int g = 0; g < 2; g++)
          if (|atomic_mask_q[16*g+:16]) f_ycap_saved_q[g] <= atomic_wtag_q[g];
        end
        // An atomic's write sets a tag only on a granule it writes whole.
        if (atomic_wtag_q[0]) p_ycap_whole_granule0 : assert (&atomic_mask_q[15:0]);
        if (atomic_wtag_q[1]) p_ycap_whole_granule1 : assert (&atomic_mask_q[31:16]);
        if (atomic_local_q) p_ycap_local_image_ctag : assert (image_ctag_q == f_ycap_saved_q);
        if (f_local_seen_q && o_r_valid && reply_q.addr[ADDR_WIDTH-1:5] == f_local_sector_q &&
            reply_q.data_valid && f_local_written_q)
          p_ycap_local_probe_ctag : assert (`FROST_COH_FIELD_OF(reply_q, ctag) == f_ycap_saved_q);
        c_ycap_local_cap_merge : cover (atomic_local_q && phase_q == LocalMerge && active &&
                                        (|atomic_wtag_q));
        c_ycap_local_cap_probe : cover (f_local_seen_q && f_local_written_q && o_r_valid &&
                                        (|f_ycap_saved_q));
      end
    end
  end
`endif
`ifdef LOCAL_ATOMIC_COVER
  (* anyconst *) logic f_local_sc;
  (* anyconst *) logic f_local_reservation;
  (* anyconst *) logic [7:0] f_local_initial, f_local_replacement;
  logic [7:0] f_local_cycle_q = 0;
  logic f_local_store_q = 0, f_local_start_q = 0, f_local_probe_q = 0;
  logic f_local_offer_q = 0;
  coh_g_t f_local_grant;
  coh_u_t f_local_u;
  coh_p_t f_local_p;
  always_comb begin
    f_local_grant = '0;
    f_local_grant.q = acquisition_q.q;
    f_local_grant.addr = acquisition_q.addr;
    f_local_grant.opcode = coherence_pkg::GrantM;
    f_local_grant.data = {32{f_local_initial}};
    f_local_u = '0;
    f_local_u.q = acquisition_q.q;
    f_local_u.addr = acquisition_q.addr;
    f_local_p = '0;
    f_local_p.addr = ADDR_WIDTH'(32'h80000000);
    f_local_p.opcode = coherence_pkg::ProbeInvalidate;
  end
  wire f_local_start = f_local_store_q && !pending_q && !request_live && !f_local_start_q;
  always_ff @(posedge i_clk) begin
    f_local_cycle_q <= f_local_cycle_q + 1'b1;
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid && !i_wa_valid);
    assume (i_address == ADDR_WIDTH'(32'h80000000));
    assume (i_read_valid == (f_local_start && !f_local_sc));
    assume (i_read_kind == ReadAMO && i_read_size == 3 && i_read_tag == 0 && i_read_id == 0);
    assume (i_sc_valid == (f_local_start && f_local_sc));
    assume (i_sc_address == ADDR_WIDTH'(32'h80000000) && i_sc_size == 3 && i_sc_tag == 0);
    assume (i_reservation_valid == f_local_reservation);
    assume (i_reservation_addr == ADDR_WIDTH'(32'h80000000) && i_reservation_size == 3);
    assume (i_atomic_protected);
    assume (i_sc_commit == (atomic_sc_q && atomic_granted_q));
    assume (i_write_atomic == f_local_start_q && i_write_sc == f_local_sc);
    assume (i_write_data == {8{f_local_replacement}} && i_write_tag == 0);
    assume (i_write_mask == ((f_local_cycle_q == 4 ||
        (atomic_local_q && atomic_granted_q && !atomic_written_q && !atomic_write_q &&
         (!f_local_sc || sc_committed_q))) ? 8'hff : 0));
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (i_g_valid && i_g == f_local_grant && i_u_valid && i_u == f_local_u);
    assume (i_p_valid == (f_local_offer_q && !f_local_probe_q));
    if (atomic_local_q) f_local_offer_q <= 1;
    assume (i_p == f_local_p);
    if (probe_capture) f_local_probe_q <= 1;
    if (store_push) f_local_store_q <= 1;
    if (f_local_start) f_local_start_q <= 1;
  end
`endif
`ifdef STORE_COVER
  // Cover-only traffic schedules leave the safety environments unconstrained.
  (* anyconst *) logic [2:0] f_scenario;
  logic [7:0] f_cycle_q = 0;
  logic [3:0] f_stores_q = 0, f_installs_q = 0;
  logic f_probe_after_install_q = 0, f_reacquired_q = 0;
  logic f_store_offer_q = 0, f_probe_sent_q = 0, f_read_sent_q = 0;
  coh_g_t f_cover_grant;
  coh_u_t f_cover_release;
  coh_p_t f_cover_probe;
  always_comb begin
    f_cover_grant = '0;
    f_cover_grant.q = acquisition_q.q;
    f_cover_grant.addr = acquisition_q.addr;
    f_cover_grant.opcode = f_scenario == 5 && !acquisition_store_q ?
        coherence_pkg::GrantS : coherence_pkg::GrantM;
    f_cover_grant.error = f_scenario == 4;
    f_cover_release = '0;
    f_cover_release.q = acquisition_q.q;
    f_cover_release.addr = acquisition_q.addr;
    f_cover_probe = '0;
    f_cover_probe.addr = ADDR_WIDTH'(32'h80000000);
    f_cover_probe.opcode = f_scenario == 2 ? coherence_pkg::CheckSC :
        f_scenario == 1 ? coherence_pkg::ProbeInvalidate : coherence_pkg::ProbeRead;
    f_cover_probe.check_q = acquisition_q.q;
    f_cover_probe.size = 3'd3;
  end
  always_ff @(posedge i_clk) begin
    if (f_cycle_q != 255) f_cycle_q <= f_cycle_q + 1'b1;
    assume (f_scenario <= 5);
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid);
    assume (i_read_valid == (f_scenario == 5 && f_installs_q != 0 &&
        phase_q == Lookup && operation_q == StoreOp && !f_read_sent_q && !f_store_offer_q));
    assume (i_read_kind == ReadLoad && i_read_id == 0);
    if (i_read_valid) f_read_sent_q <= 1'b1;
    assume (i_address == ADDR_WIDTH'(i_read_valid ? 32'h80000020 : 32'h80000000));
    assume (i_write_data == 64'h123456789abcdef0 && i_write_tag == 0);
    assume (i_atomic_protected == (f_scenario == 2));
    assume (i_sc_valid == (f_scenario == 2 && f_cycle_q == 4));
    assume (i_sc_address == ADDR_WIDTH'(32'h80000000) && i_sc_size == 3 && i_sc_tag == 0);
    assume (i_reservation_valid && i_reservation_addr == ADDR_WIDTH'(32'h80000000) &&
        i_reservation_size == 3);
    assume (i_sc_commit == (atomic_q && atomic_granted_q));
    assume (i_write_atomic == (f_scenario == 2));
    assume (i_write_sc == (f_scenario == 2));
    assume (i_write_mask == (f_scenario == 2 ?
        (sc_committed_q && atomic_granted_q && !atomic_written_q && !atomic_write_q ? 8'hff : 0) :
        (f_store_offer_q ? 8'hff : 0)));
    f_store_offer_q <= f_scenario != 2 && o_store_ready &&
        (f_stores_q < 6 || (f_scenario == 5 && f_read_sent_q && f_stores_q < 8));
    if (store_push) f_stores_q <= f_stores_q + 1'b1;
    if (store_pop) f_installs_q <= f_installs_q + 1'b1;
    if (probe_capture && f_installs_q != 0) f_probe_after_install_q <= 1;
    if (f_probe_after_install_q && ep_request_valid[0] && ep_request_ready[0])
      f_reacquired_q <= 1;
    cover (store_pop && f_reacquired_q && f_probe_after_install_q);
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (i_g_valid && i_g == f_cover_grant && i_u_valid && i_u == f_cover_release);
    assume (!i_wa_valid);
    assume (i_p == f_cover_probe);
    assume (i_p_valid == (!f_probe_sent_q && ((f_scenario == 1 && f_cycle_q >= 4) ||
        (f_scenario == 2 && request_live && !atomic_granted_q) ||
        (f_scenario == 3 && pending_q && f_installs_q != 0))));
    if (probe_capture) f_probe_sent_q <= 1;
  end
`endif
`ifdef PREFETCH_HINT_COVER
  // Preload A, then miss on its three predecessors to confirm a stream.
  // The next hint B is absent and must be checked after A is discarded.
  localparam logic [ADDR_WIDTH-1:0] HintA = ADDR_WIDTH'(32'h80000060);
  localparam logic [ADDR_WIDTH-1:0] HintB = HintA + ADDR_WIDTH'(32);
  logic [2:0] f_hint_reads_q, f_hint_steps_q;
  logic [MISSES-1:0] f_hint_grants_q, f_hint_releases_q;
  logic f_hint_read, f_hint_g_valid, f_hint_u_valid;
  coh_g_t f_hint_g;
  coh_u_t f_hint_u;
  logic [MISSES-1:0][8:0] f_hint_d_q, f_hint_c_q;
  logic [MISSES-1:0][ADDR_WIDTH-1:0] f_hint_d_addr, f_hint_c_addr;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_hint_packets
    coh_d_t d;
    coh_c_t c;
    assign d = o_d[ep];
    assign c = o_c[ep];
    assign f_hint_d_q[ep] = d.q;
    assign f_hint_d_addr[ep] = d.addr;
    assign f_hint_c_q[ep] = c.q;
    assign f_hint_c_addr[ep] = c.addr;
  end
  assign f_hint_read = active && phase_q == Idle && !any_live &&
      rd_valid_q == 0 && !o_read_valid && f_hint_reads_q < 4;
  always_comb begin
    f_hint_g_valid = 1'b0;
    f_hint_u_valid = 1'b0;
    f_hint_g = '0;
    f_hint_u = '0;
    for (int ep = MISSES - 1; ep >= 0; ep--) begin
      if (f_hint_grants_q[ep]) begin
        f_hint_g_valid = 1'b1;
        f_hint_g.opcode = coherence_pkg::GrantS;
        f_hint_g.q = f_hint_d_q[ep];
        f_hint_g.tid = 6'(ep);
        f_hint_g.addr = f_hint_d_addr[ep];
      end
      if (f_hint_releases_q[ep]) begin
        f_hint_u_valid = 1'b1;
        f_hint_u.q = f_hint_c_q[ep];
        f_hint_u.tid = 6'(ep);
        f_hint_u.addr = f_hint_c_addr[ep];
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_hint_reads_q <= '0;
      f_hint_steps_q <= '0;
      f_hint_grants_q <= '0;
      f_hint_releases_q <= '0;
    end else begin
      if (i_read_valid) f_hint_reads_q <= f_hint_reads_q + 1'b1;
      for (int ep = 0; ep < MISSES; ep++) begin
        if (o_d_valid[ep] && i_d_ready[ep]) f_hint_grants_q[ep] <= 1'b1;
        if (i_g_valid && ep_g_ready[ep]) f_hint_grants_q[ep] <= 1'b0;
        if (o_c_valid[ep] && i_c_ready[ep]) f_hint_releases_q[ep] <= 1'b1;
        if (i_u_valid && ep_u_ready[ep]) f_hint_releases_q[ep] <= 1'b0;
      end
      case (f_hint_steps_q)
        0: if (hint_valid_q && hint_known_q && !hint_absent_q &&
            hint_addr_q == HintA && hint_in_window) f_hint_steps_q <= 1;
        1: if (stream_consume && stream_addr == HintB) f_hint_steps_q <= 2;
        2: if (hint_port_take && hint_addr_q == HintB) f_hint_steps_q <= 3;
        3: if (hint_valid_q && hint_known_q && hint_absent_q &&
            hint_addr_q == HintB) f_hint_steps_q <= 4;
        default: begin end
      endcase
      p_hint_resident_then_absent : cover (f_hint_steps_q == 4 &&
          phase_q == Acquire && operation_q == PrefetchOp && lookup_addr_q == HintB &&
          |(ep_request_valid & ep_request_ready));
    end
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
    assume (i_write_mask == 0 && !i_write_atomic && !i_write_sc);
    assume (!i_p_valid && !i_wa_valid);
    assume (i_read_valid == f_hint_read && i_read_id == 0 && i_read_kind == ReadLoad);
    assume (i_address == (f_hint_reads_q == 0 ? HintA :
        ADDR_WIDTH'(32'h80000000) + ADDR_WIDTH'((f_hint_reads_q - 1) * 32)));
    assume (i_read_size == 3 && i_read_tag == 0);
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (i_g_valid == f_hint_g_valid && i_g == f_hint_g);
    assume (i_u_valid == f_hint_u_valid && i_u == f_hint_u);
  end
`endif
`ifdef STREAM_COVER
  // The environment answers nothing for the first STREAM_PASSIVE_CYCLES
  // cycles and is free afterwards.
`ifndef STREAM_PASSIVE_CYCLES
`define STREAM_PASSIVE_CYCLES 127
`endif
  logic [6:0] f_stream_cycle_q = 0;
  (* anyconst *) logic [1:0] f_stream_atomic;
  logic f_stream_atomic_sent_q = 0;
  wire f_stream_admit = f_stream_atomic != 0 && !f_stream_atomic_sent_q &&
      phase_q == Acquire && operation_q == PrefetchOp &&
      |(ep_request_valid & ep_request_ready);
  always_ff @(posedge i_clk) begin
    if (f_stream_cycle_q != 127) f_stream_cycle_q <= f_stream_cycle_q + 1'b1;
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
    assume (i_write_mask == 0);
    if (f_stream_cycle_q < `STREAM_PASSIVE_CYCLES)
      assume (!i_p_valid && !i_wa_valid && !i_g_valid && !i_u_valid);
    assume (f_stream_atomic <= 2);
    if (f_stream_admit) f_stream_atomic_sent_q <= 1;
    assume (i_read_valid == (f_stream_cycle_q == 4 || f_stream_cycle_q == 5 ||
        f_stream_cycle_q == 6 || (f_stream_atomic == 0 && f_stream_cycle_q == 48) ||
        f_stream_admit));
    assume (i_read_id == (f_stream_cycle_q == 4 ? 0 : f_stream_cycle_q == 5 ? 1 :
        f_stream_cycle_q == 6 ? 2 : 3));
    assume (i_address == (f_stream_admit ? lookup_addr_q :
        ADDR_WIDTH'(32'h80000000 + (f_stream_cycle_q == 4 ? 0 :
        f_stream_cycle_q == 5 ? 32 : f_stream_cycle_q == 6 ? 64 : 96))));
    assume (i_read_kind == (f_stream_admit ? f_stream_atomic : ReadLoad));
    assume (i_read_size == 3 && i_read_tag == 0);
    if (f_stream_cycle_q < `STREAM_PASSIVE_CYCLES)
      assume (i_d_ready == 0 && i_c_ready == 0 && !i_read_ready);
  end
`endif
`ifdef STREAM_TURN_COVER
  logic [6:0] f_turn_cycle_q = 0;
  logic [1:0] f_turn_sent_q = 0;
  (* anyconst *) logic [1:0] f_turn_scenario;
  logic f_turn_store_sent_q = 0, f_turn_probe_sent_q = 0;
  logic [3:0] f_turn_reply_age_q = 0;
  wire f_turn_store = f_turn_scenario == 1 && f_turn_sent_q == 2 && !f_turn_store_sent_q;
  // The first grant answers read 2, its attached waiter, so a read the
  // environment presents once, at a cycle it chooses, can use the turn.
  (* anyseq *) logic f_turn_late_pick;
  logic f_turn_late_sent_q = 0;
  wire f_turn_late = f_turn_late_pick && !f_turn_late_sent_q && !f_turn_store &&
      f_turn_cycle_q >= 30 && f_turn_cycle_q < 100;
  coh_p_t f_turn_probe;
  coh_d_t f_turn_first_q, f_turn_second_q;
  coh_g_t f_turn_grant;
  always_comb begin
    f_turn_probe = '0;
    f_turn_probe.opcode = coherence_pkg::ProbeRead;
    f_turn_probe.addr = ADDR_WIDTH'(32'h80000800);
    f_turn_grant = '0;
    f_turn_grant.opcode = coherence_pkg::GrantS;
    f_turn_grant.q = f_turn_sent_q == 0 ? f_turn_first_q.q : f_turn_second_q.q;
    f_turn_grant.addr = f_turn_sent_q == 0 ? f_turn_first_q.addr : f_turn_second_q.addr;
    f_turn_grant.tid = f_turn_sent_q == 0 ? 1 : 2;
  end
  always_ff @(posedge i_clk) begin
    if (f_turn_cycle_q != 127) f_turn_cycle_q <= f_turn_cycle_q + 1'b1;
    if (i_g_valid && o_g_ready) f_turn_sent_q <= f_turn_sent_q + 1'b1;
    if (f_turn_store) f_turn_store_sent_q <= 1;
    if (f_turn_late) f_turn_late_sent_q <= 1;
    if (probe_capture) f_turn_probe_sent_q <= 1;
    if (o_r_valid && f_turn_reply_age_q < 12) f_turn_reply_age_q <= f_turn_reply_age_q + 1'b1;
    assume (f_turn_scenario <= 3);
    assume (i_write_atomic == 0 && i_write_mask == (f_turn_store ? 8'hff : 0));
    assume (i_p_valid == (f_turn_scenario == 2 && !f_turn_probe_sent_q &&
        grant_read_turn_q && phase_q == Idle));
    assume (i_p == f_turn_probe && i_r_ready == (f_turn_reply_age_q == 12));
    if (o_d_valid[1] && i_d_ready[1]) f_turn_first_q <= o_d[1];
    if (o_d_valid[2] && i_d_ready[2]) f_turn_second_q <= o_d[2];
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_sc_valid && !i_sc_commit);
    assume (i_maint_valid == (f_turn_scenario == 3 && grant_read_turn_q && phase_q == Idle));
    assume (!i_wa_valid && !i_u_valid);
    assume (i_read_valid == (f_turn_cycle_q == 4 || f_turn_cycle_q == 5 ||
        f_turn_cycle_q == 6 || f_turn_late));
    assume (i_read_id == (f_turn_cycle_q == 4 ? 0 : f_turn_cycle_q == 5 ? 1 :
        f_turn_cycle_q == 6 ? 2 : 3));
    assume (i_address == ADDR_WIDTH'(32'h80000000 + (f_turn_store || f_turn_cycle_q == 4 ? 0 :
        f_turn_cycle_q == 5 ? 64 : f_turn_late ? 16 : 8)));
    assume (i_read_kind == ReadLoad && i_read_size == 3 && i_read_tag == 0);
    assume (i_d_ready == '1 && i_c_ready == 0 && !i_read_ready);
    assume (i_g_valid == (f_turn_cycle_q >= 35 && f_turn_sent_q < 2));
    assume (i_g == f_turn_grant);
    p_stream_read_turn : cover (phase_q == Idle && grant_read_yield && rd_pick == 3 &&
        rd_ready_q[2]);
    p_stream_cancel_turn : cover (phase_q == Idle && grant_read_hold &&
        prefetch_cancel && rd_candidate && !probe_priority && !probe_valid_q);
    p_stream_empty_turn : cover (phase_q == Idle && grant_read_hold &&
        !prefetch_cancel && !rd_candidate && !probe_priority && !probe_valid_q);
    p_stream_probe_turn : cover (local_turn_q && grant_read_turn_q &&
        grant_valid && grant_ready && f_turn_reply_age_q == 12);
  end
`endif
`ifdef WIDE_COVER
  // Cover-only public-input scenarios exercising three borrowed store
  // endpoints, four prefetch endpoints, registered store-match read holds,
  // and a read captured on a cbo.zero twin-allocation cycle.
  (* anyconst *) logic [1:0] f_wide_scenario;
  logic [6:0] f_wide_cycle_q = 0;
  logic [2:0] f_wide_stores_q = 0;
  logic f_wide_store_offer_q = 0, f_wide_zero_offer_q = 0, f_wide_zero_sent_q = 0;
  logic f_wide_zero_just_sent_q = 0, f_wide_match_read_q = 0;
  wire f_wide_store_push_next = (f_wide_scenario == 2'd0) && o_store_ready &&
      (f_wide_stores_q + (f_wide_store_offer_q ? 3'd1 : 3'd0) < 3'd4);
  wire f_wide_zero_push_next = (f_wide_scenario == 2'd2) && o_store_ready &&
      !f_wide_zero_sent_q && !f_wide_zero_offer_q;
  wire f_wide_read_match = (f_wide_scenario == 2'd0) && f_wide_stores_q == 3'd4 &&
      !f_wide_store_offer_q && !f_wide_match_read_q;
  wire f_wide_read_prefetch = (f_wide_scenario == 2'd1) &&
      (f_wide_cycle_q == 7'd8 || f_wide_cycle_q == 7'd9 || f_wide_cycle_q == 7'd10);
  wire f_wide_read_twin = (f_wide_scenario == 2'd2) && f_wide_zero_just_sent_q;
  always_ff @(posedge i_clk) begin
    assume (i_rst == !f_past_valid);
    assume (f_wide_scenario <= 2'd2);
    assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
    assume (!i_p_valid && !i_wa_valid && !i_g_valid && !i_u_valid);
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (!i_write_atomic && !i_write_sc && !i_write_more && !i_next_same);
    assume (i_write_data == '0 && i_write_tag == '0);
    assume (i_read_kind == ReadLoad && i_read_size == 3'd3 && i_read_tag == '0);
    assume (i_write_mask == ((f_wide_store_offer_q || f_wide_zero_offer_q) ? 8'hff : 8'h00));
    assume (i_write_zero == f_wide_zero_offer_q);
    assume (i_read_valid == (f_wide_read_match || f_wide_read_prefetch || f_wide_read_twin));
    assume (i_read_id == (f_wide_read_prefetch ?
        (f_wide_cycle_q == 7'd8 ? 3'd0 : f_wide_cycle_q == 7'd9 ? 3'd1 : 3'd2) : 3'd0));
    assume (i_address == ADDR_WIDTH'(
        f_wide_store_offer_q ? (32'h80000000 + (32'(f_wide_stores_q) << 6)) :
        f_wide_zero_offer_q ? 32'h80000000 :
        f_wide_read_match ? 32'h80000000 :
        f_wide_read_twin ? 32'h80000080 :
        (32'h80000000 + (f_wide_cycle_q == 7'd8 ? 32'd0 :
            f_wide_cycle_q == 7'd9 ? 32'd32 : 32'd64))));
    if (i_rst) begin
      f_wide_cycle_q <= 7'd0;
      f_wide_stores_q <= 3'd0;
      f_wide_store_offer_q <= 1'b0;
      f_wide_zero_offer_q <= 1'b0;
      f_wide_zero_sent_q <= 1'b0;
      f_wide_zero_just_sent_q <= 1'b0;
      f_wide_match_read_q <= 1'b0;
    end else begin
      if (f_wide_cycle_q != 7'd127) f_wide_cycle_q <= f_wide_cycle_q + 1'b1;
      f_wide_store_offer_q <= f_wide_store_push_next;
      f_wide_zero_offer_q <= f_wide_zero_push_next;
      f_wide_zero_just_sent_q <= f_wide_zero_offer_q;
      if (f_wide_store_offer_q) f_wide_stores_q <= f_wide_stores_q + 1'b1;
      if (f_wide_zero_offer_q) f_wide_zero_sent_q <= 1'b1;
      if (f_wide_read_match) f_wide_match_read_q <= 1'b1;
    end
    if (f_past_valid && !i_rst) begin
      p_wide_cover_borrowed2 :
      cover ($countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) == 2);
      p_wide_cover_borrowed3 :
      cover ($countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) == 3);
      p_wide_cover_prefetch3 :
      cover ($countones(live & ld_prefetch_q) == 3);
      p_wide_cover_prefetch4 :
      cover ($countones(live & ld_prefetch_q) == 4);
      p_wide_cover_rd_store_blocked :
      cover (|(rd_valid_q & ~rd_ready_q & rd_store_blocked));
      p_wide_cover_rd_twin_alloc :
      cover (i_read_valid && store_twin_alloc);
    end
  end
`endif
  // The covers skip the first sample, taken before the reset has acted.
  if (StreamEnabled) begin : gen_stream_covers
    always_ff @(posedge i_clk) begin
      p_stream_attach : cover (f_past_valid && !i_rst && wait_attach &&
          ld_prefetch_q[same_line_ep]);
      p_stream_lr_admit : cover (f_past_valid && !i_rst && i_read_valid &&
          i_read_kind == ReadLR && phase_q == Acquire && operation_q == PrefetchOp &&
          |(ep_request_valid & ep_request_ready));
      p_stream_amo_admit : cover (f_past_valid && !i_rst && i_read_valid &&
          i_read_kind == ReadAMO && phase_q == Acquire && operation_q == PrefetchOp &&
          |(ep_request_valid & ep_request_ready));
      if (PrefetchCount >= 2)
        p_stream_two : cover (f_past_valid && !i_rst && live[MISSES-1] &&
            ld_prefetch_q[MISSES-1] && live[MISSES-2] && ld_prefetch_q[MISSES-2]);
      c_stream_head_borrow : cover (f_past_valid && !i_rst && active && phase_q == Acquire &&
          operation_q == StoreOp && acq_ep_q != '0 &&
          ep_request_valid[acq_ep_q] && ep_request_ready[acq_ep_q]);
      c_stream_two_borrowed : cover (f_past_valid && !i_rst && active &&
          $countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) >= 2);
    end
  end
  coh_g_t f_grant;
  assign f_grant = i_g;
`ifdef SNAPSHOT_OWNER_COVER
  // Cover-only scenario driver exercising StoreConditional grant ordering
  // against live writebacks and snapshot probe paths with two conflicting
  // set-0 sectors and one set-1 sector.
  (* anyconst *) logic [2:0] f_snap_scenario;
  logic [1:0] f_snap_stores_q, f_snap_installs_q;
  logic f_snap_store_offer_q, f_snap_sc_sent_q, f_snap_probe_sent_q;
  logic f_sc_wb_same_seen_q;
  logic f_sc_wb_match_ep0, f_sc_wb_match_grant, f_sc_wb_other_grant;
  coh_p_t f_snap_p;
  coh_g_t f_snap_g;
  coh_wa_t f_snap_wa;
  coh_u_t f_snap_u;
  always_comb begin
    f_sc_wb_match_ep0 = 1'b0;
    f_sc_wb_match_grant = 1'b0;
    f_sc_wb_other_grant = 1'b0;
    for (int wb_slot = 0; wb_slot < 2; wb_slot++) begin
      if (wb_live[wb_slot] &&
          wb_addr[wb_slot][ADDR_WIDTH-1:5] == acquisition_q.addr[ADDR_WIDTH-1:5])
        f_sc_wb_match_ep0 = 1'b1;
      if (wb_live[wb_slot] &&
          wb_addr[wb_slot][ADDR_WIDTH-1:5] == f_grant.addr[ADDR_WIDTH-1:5])
        f_sc_wb_match_grant = 1'b1;
      if (wb_live[wb_slot] &&
          wb_addr[wb_slot][ADDR_WIDTH-1:5] != f_grant.addr[ADDR_WIDTH-1:5])
        f_sc_wb_other_grant = 1'b1;
    end
    f_snap_p = '0;
    f_snap_p.opcode = coherence_pkg::ProbeSnapshot;
    f_snap_p.tid = 6'd2;
    f_snap_p.addr = ADDR_WIDTH'(32'h80000000);
    f_snap_p.size = 3'd3;
    f_snap_p.reason = coherence_pkg::Read;
    f_snap_g = '0;
    f_snap_g.opcode = (acquisition_q.opcode == coherence_pkg::StoreConditional &&
        f_snap_scenario == 3'd2) ? coherence_pkg::GrantFail : coherence_pkg::GrantM;
    f_snap_g.tid = 6'd1;
    f_snap_g.addr = acquisition_q.addr;
    f_snap_wa = '0;
    f_snap_wa.put_id = wb_live[0] ? 1'b0 : 1'b1;
    f_snap_wa.addr = ADDR_WIDTH'(32'h80000000);
    f_snap_u = '0;
    f_snap_u.tid = 6'd1;
    f_snap_u.addr = acquisition_q.addr;
  end
  always_ff @(posedge i_clk) begin
    assume (i_rst == !f_past_valid);
    assume (f_snap_scenario <= 3'd4);
    assume (i_address == ADDR_WIDTH'(f_snap_stores_q == 2'd0 ? 32'h80000000 : 32'h80000040));
    assume (i_sc_address == ADDR_WIDTH'(f_snap_scenario == 3'd3 ? 32'h80000020 : 32'h80000000));
    assume (i_write_mask == (f_snap_store_offer_q ? 8'hff : 8'h00));
    assume (i_write_data == '0 && i_write_tag == '0 && !i_write_more && !i_next_same);
    assume (i_sc_size == 3'd3 && i_sc_tag == '0 && i_atomic_protected);
    assume (!i_reservation_valid && i_reservation_addr == '0 && i_reservation_size == '0);
    assume (i_sc_valid == (f_snap_scenario >= 3'd2 && f_snap_installs_q == 2'd2 &&
        !live[0] && !f_snap_sc_sent_q));
    assume (i_p_valid == (!f_snap_probe_sent_q &&
        ((f_snap_scenario == 3'd0 && f_snap_installs_q == 2'd1) ||
         (f_snap_scenario == 3'd1 && |wb_live))));
    assume (i_p == f_snap_p);
    assume (i_wa_valid == (f_snap_scenario == 3'd4 && f_sc_wb_same_seen_q && |wb_live));
    assume (i_wa == f_snap_wa);
    assume (i_g_valid == !(f_snap_scenario == 3'd4 &&
        acquisition_q.opcode == coherence_pkg::StoreConditional &&
        (!f_sc_wb_same_seen_q || |wb_live)));
    assume (i_g == f_snap_g);
    assume (i_u_valid && i_u == f_snap_u);
    if (i_rst) begin
      f_snap_stores_q <= '0;
      f_snap_installs_q <= '0;
      f_snap_store_offer_q <= 1'b0;
      f_snap_sc_sent_q <= 1'b0;
      f_snap_probe_sent_q <= 1'b0;
      f_sc_wb_same_seen_q <= 1'b0;
    end else begin
      f_snap_store_offer_q <= !store_push && o_store_ready &&
          (f_snap_stores_q == 2'd0 ||
           (f_snap_scenario != 3'd0 && f_snap_stores_q == 2'd1 && f_snap_installs_q == 2'd1));
      if (store_push) f_snap_stores_q <= f_snap_stores_q + 2'd1;
      if (store_pop) f_snap_installs_q <= f_snap_installs_q + 2'd1;
      if (i_sc_valid && o_sc_ready) f_snap_sc_sent_q <= 1'b1;
      if (probe_capture) f_snap_probe_sent_q <= 1'b1;
      if (!live[0]) f_sc_wb_same_seen_q <= 1'b0;
      else if (acquisition_q.opcode == coherence_pkg::StoreConditional && f_sc_wb_match_ep0)
        f_sc_wb_same_seen_q <= 1'b1;
    end
    if (f_past_valid && !i_rst) begin
      c_sc_wb_same_fail : cover (i_g_valid && ep_g_ready[0] && !f_grant.error &&
          acquisition_q.opcode == coherence_pkg::StoreConditional &&
          f_grant.opcode == coherence_pkg::GrantFail && f_sc_wb_match_grant);
      c_sc_wb_other_grantm : cover (i_g_valid && ep_g_ready[0] && !f_grant.error &&
          acquisition_q.opcode == coherence_pkg::StoreConditional &&
          f_grant.opcode == coherence_pkg::GrantM && f_sc_wb_other_grant);
      c_sc_wb_same_wa_grantm : cover (i_g_valid && ep_g_ready[0] && !f_grant.error &&
          acquisition_q.opcode == coherence_pkg::StoreConditional &&
          f_grant.opcode == coherence_pkg::GrantM && f_sc_wb_same_seen_q);
      c_snapshot_absorbed_lookup : cover (active && phase_q == LookupWait && array_valid &&
          operation_q == ProbeOp && probe_snapshot && probe_absorbed_q);
      c_snapshot_credit_update : cover (active && array_update_phase && operation_q == ProbeOp &&
          probe_snapshot);
    end
  end
`endif
  // The last claim and the sector of the last scalar write.
  logic f_merge_claim_q, f_last_scalar_q, f_bound_cut;
  logic [ADDR_WIDTH-6:0] f_claim_sector_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_merge_claim_q <= 1'b0;
      f_last_scalar_q <= 1'b0;
    end else begin
      f_merge_claim_q <= merge_claim;
      if (store_push) f_last_scalar_q <= !i_write_zero;
    end
    if (store_push) f_claim_sector_q <= i_address[ADDR_WIDTH-1:5];
  end
  // Each endpoint's live acquisition is a GetMZero.
  logic [EpSlots-1:0] f_ep_zero_q;
  always_ff @(posedge i_clk)
    for (int ep = 0; ep < MISSES; ep++)
    if (i_rst) f_ep_zero_q[ep] <= 1'b0;
    else if (ep_request_valid[ep] && !live[ep])
      f_ep_zero_q[ep] <= TwinLine && acquisition.opcode == coherence_pkg::GetMZero &&
          (ep == 0 || operation_q == LookaheadOp || operation_q == StoreOp);
  logic [5:0] f_probe_age;
  logic [2:0] f_admit_age, f_inval_age;
  wire [ADDR_WIDTH+26:0] f_reply_signature = {
    reply_q.opcode, reply_q.tid, reply_q.epoch, reply_q.hart, reply_q.addr,
    reply_q.state, reply_q.sc_valid, reply_q.data_valid, reply_q.data[7:0],
    reply_q.absorbed, reply_q.put_id, reply_q.put_epoch, reply_q.clear, reply_q.error
  };
`ifndef STREAM_UNBOUNDED_PROOF
  logic f_store_block_addr_ok;
  always_comb begin
    f_store_block_addr_ok = !atomic_q || &o_block_word_mask[0];
    for (int holder = 0; holder < STORE_RECORDS; holder++)
      if (store_valid[holder])
        f_store_block_addr_ok &= o_block_addr[holder] == store_addr[holder] &&
            o_block_word_mask[holder] == store_word_mask[holder];
  end
`endif
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) p_formal_reset : assume (i_rst);
    // The hart's stop input stays set until reset, as cpu_top forms it.
    if (f_past_valid && !i_rst && $past(i_fatal_stop && !i_rst)) assume (i_fatal_stop);
    if (!active || !probe_valid_q || o_r_valid) f_probe_age <= '0;
    else f_probe_age <= f_probe_age + 1'b1;
    if (!active || cut_phase_q != CutAdmit) f_admit_age <= '0;
    else f_admit_age <= f_admit_age + 1'b1;
    if (!active || cut_phase_q != CutInvalidate) f_inval_age <= '0;
    else f_inval_age <= f_inval_age + 1'b1;
    if (!i_rst) begin
      if (f_bound_cut && f_admit_age >= 3) assume (i_cut_admit_ready);
      if (f_bound_cut && f_inval_age >= 4) assume (i_cut_inval_done);
      if (i_read_valid) begin
        assume (!rd_valid_q[i_read_id]);
        assume (!o_read_valid || o_read_id != i_read_id);
        assume (i_read_kind <= ReadAMO);
        if (i_read_kind == ReadAMO) begin
          assume (!pending_q && !store_push);
          assume (!atomic_q && !amo_waiting && !i_sc_valid);
        end
      end
      if (|i_write_mask) begin
        if (i_write_atomic) begin
          assume (atomic_q && atomic_granted_q && !atomic_written_q && !atomic_write_q);
          assume (i_address == atomic_addr_q && i_write_sc == atomic_sc_q);
          assume (i_write_tag == atomic_tag_q);
          if (i_write_sc) assume (sc_committed_q);
        end else begin
          assume (active && !atomic_q && !amo_waiting);
          assume (store_launch_ready_q);
          // The store queue's same-sector claim names this write's sector.
          if (f_merge_claim_q)
            assume (i_address[ADDR_WIDTH-1:5] == f_claim_sector_q && !i_write_zero);
        end
      end
      // The claim follows a scalar write: this cycle's write, or the last one
      // when none arrives. The store queue raises it on the bus cycle of the
      // first cached plain store after a cbo.zero, when the last write before
      // that cycle was the zero write, as the store buffer's proof assumes.
      if (i_next_same) assume (store_push ? !i_write_zero : f_last_scalar_q);
      // The store queue's cbo.zero write: the block base, every strobe set.
      if (i_write_zero)
        assume (i_write_mask == 8'hff && !i_write_atomic && i_address[5:0] == 0);
      // The CPU's selected context serializes AMO and SC presentation.
      if (i_sc_valid) assume (!atomic_q && !amo_waiting);
      if (i_sc_valid && o_sc_ready) assume (!store_push);
      if (i_sc_commit) assume (atomic_q && atomic_sc_q && atomic_granted_q);
      // The selected-SC contract keeps the reservation through installation.
      // CPU reservation clearing is outside this component proof.
      if (atomic_local_q && atomic_sc_q && atomic_granted_q && !atomic_written_q)
        assume (local_sc_match);
      if (atomic_q || (request_live && acquisition_q.opcode == coherence_pkg::Atomic))
        assume (i_atomic_protected);
`ifndef L1D_HOME_PROOF
      // The connected home proof checks these premises on the real channels.
      // Standalone L1D tasks retain their original interface contracts.
      if (i_p_valid) begin
        assume (probe_in.addr[4:0] == 0 && probe_in.epoch == 0);
        assume (!(atomic_q && !atomic_local_q && atomic_granted_q &&
                  probe_in.addr == acquisition_q.addr));
        if (probe_in.opcode == coherence_pkg::ProbeRead && atomic_q && !atomic_local_q &&
            atomic_sc_q && sc_checked_q &&
            probe_in.addr == acquisition_q.addr)
          assume (probe_in.tid == sc_tid_q);
      end
      // The grant opcode follows each endpoint's captured owner. A GetMZero
      // may be granted GrantMZero with 64-byte home lines.
      for (int ep = 1; ep < MISSES; ep++)
      if (i_g_valid && ep_g_ready[ep] && !f_grant.error)
        assume (f_grant.opcode == (ep_store[ep] ? coherence_pkg::GrantM : coherence_pkg::GrantS) ||
            (HOME_LINE_BYTES == 64 && ep_store[ep] && f_ep_zero_q[ep] &&
             f_grant.opcode == coherence_pkg::GrantMZero));
      if (i_g_valid && ep_g_ready[0] && !f_grant.error) begin
        if (acquisition_q.opcode == coherence_pkg::GetMZero)
          assume (f_grant.opcode == coherence_pkg::GrantM ||
              (HOME_LINE_BYTES == 64 && f_grant.opcode == coherence_pkg::GrantMZero));
        else if (acquisition_q.opcode == coherence_pkg::GetM || acquisition_q.opcode ==
            coherence_pkg::Atomic)
          assume (f_grant.opcode == coherence_pkg::GrantM);
          else if (acquisition_q.opcode == coherence_pkg::StoreConditional) begin
            assume (f_grant.opcode == coherence_pkg::GrantM || f_grant.opcode ==
                coherence_pkg::GrantFail);
            // The home completes or absorbs any live PutM of this sector before
            // delivering GrantM to a StoreConditional.
            if (f_grant.opcode == coherence_pkg::GrantM)
              for (int wb_slot = 0; wb_slot < 2; wb_slot++)
                assume (!(wb_live[wb_slot] &&
                    wb_addr[wb_slot][ADDR_WIDTH-1:5] == f_grant.addr[ADDR_WIDTH-1:5]));
          end
            else assume (f_grant.opcode == coherence_pkg::GrantS);
      end
`endif
    end
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(active && i_read_valid && i_read_kind != ReadLoad &&
          phase_q == Acquire && operation_q == PrefetchOp &&
          |(ep_request_valid & ep_request_ready))) begin
        assert (atomic_read_waiting && prefetch_cancel);
        assert (rd_valid_q[$past(i_read_id)]);
        assert (rd_kind_q[$past(i_read_id)] == $past(i_read_kind));
        p_bounded_prefetch_live : assert (|(live & ld_prefetch_q));
      end
      if ($past(active && probe_valid_q && grant_read_turn_q && !prefetch_cancel))
        assert (grant_read_turn_q);
      if (active) p_bounded_probe_age : assert (f_probe_age < 32);
      if (local_turn_q) assert (phase_q == Idle && !probe_valid_q && !o_r_valid && $past(active));
      if ($past(o_r_valid && i_r_ready))
        assert (local_turn_q == $past(active && local_ready &&
            (!pf_reply_q || pf_fast_q || (phase_q == Idle && probe_priority))));
      if ($past(local_turn_q)) assert (!local_turn_q);
      if ($past(grant_read_yield && active && phase_q == Idle &&
          !probe_valid_q && !probe_priority)) begin
        assert (phase_q == Lookup && operation_q == ReadOp);
        assert (selected_read_q == $past(rd_pick));
        p_read_turn_pointer : assert (rd_rr_q == $past(rd_rr_q));
      end
      if ($past(grant_read_hold && !grant_read_yield && active && phase_q == Idle &&
          !probe_valid_q && !probe_priority)) begin
        assert (phase_q == Idle && !grant_read_turn_q);
        assert ($stable(rd_ready_q) ||
            $past(i_read_valid || ((!o_read_valid || i_read_ready) && rd_response) ||
                  s4_valid_q));
      end
      if ($past(active && phase_q == Idle))
        assert (grant_retry_q == $past(grant_read_yield && !probe_valid_q && !probe_priority));
      else assert ($stable(grant_retry_q));
      if ($past(read_miss && grant_retry_q && grant_valid &&
          rd_kind_q[selected_read_q] == ReadLoad)) assert (phase_q == Idle);
      if ($past(prefetch_cancel)) assert (!grant_read_turn_q);
      else if ($past(active && phase_q == UpdateWait && update_complete &&
          operation_q == GrantOp && grant_ep_q != '0))
        assert (grant_read_turn_q == $past(!grant_prefetch_q && grant_demand_waiter));
      else if ($past((grant_valid && grant_ready) ||
          (active && phase_q == Idle && !probe_valid_q && !probe_priority && grant_read_hold) ||
          (active && phase_q == Lookup && operation_q == ReadOp))) assert (!grant_read_turn_q);
      else assert ($stable(grant_read_turn_q));
      if (local_turn_q && grant_valid && active) assert (grant_ready);
      if (rd_candidate && read_probe_count_q[1]) assert (local_ready);
      if ($past(local_turn_q && active && !grant_valid && atomic_write_q))
        p_bounded_atomic_write_phase : assert (phase_q == Lookup && operation_q == AtomicWriteOp);
      if ($past(active && o_r_valid && !i_r_ready) && active) begin
        assert (o_r_valid);
        p_reply_hold : assert (f_reply_signature == $past(f_reply_signature));
      end
      if (o_cut_admit_valid || o_cut_inval_valid)
        assert (probe_valid_q ? probe_q.opcode == coherence_pkg::ProbeInvalidate :
            probe_capture && probe_in.opcode == coherence_pkg::ProbeInvalidate);
      if (cut_phase_q != CutIdle)
        assert (probe_valid_q && probe_q.opcode == coherence_pkg::ProbeInvalidate);
      if (o_r_valid && probe_q.opcode == coherence_pkg::ProbeInvalidate)
        assert (cut_phase_q == CutDone);
      if ($past(active && cut_phase_q == CutWait)) assert (cut_phase_q == CutDone);
      cover (active && cut_phase_q == CutAdmit && i_cut_admit_ready && i_cut_admit_clean);
      if (o_cut_release)
        assert ($past(o_r_valid && i_r_ready && probe_q.opcode == coherence_pkg::ProbeInvalidate));
      if (o_sc_write_done) begin
        p_bounded_sc_write_done : assert (atomic_written_q && sc_committed_q);
        assert ($past(phase_q == UpdateWait && update_complete && operation_q == AtomicWriteOp));
      end
      if ($past(atomic_q && atomic_local_q) && !atomic_q) begin
        assert ($past(phase_q == LocalRelease));
        assert ($past(atomic_written_q || !atomic_granted_q));
      end
      if (atomic_local_q && $past(atomic_local_q)) begin
        p_local_addr_stable: assert (atomic_addr_q == $past(atomic_addr_q));
        p_local_tag_stable: assert (atomic_tag_q == $past(atomic_tag_q));
        p_local_size_stable: assert (atomic_size_q == $past(atomic_size_q));
        p_local_way_stable: assert (atomic_way_q == $past(atomic_way_q));
        p_local_read_stable: assert (atomic_read_q == $past(atomic_read_q));
        if ($past(phase_q != LocalMerge))
          p_local_image_stable: assert (image_q == $past(image_q));
      end
      if (o_sc_write_pending) assert (atomic_q && atomic_sc_q && !atomic_written_q);
      assert (o_block_valid == (atomic_q ? {{(STORE_RECORDS - 1) {1'b0}}, 1'b1} : store_valid));
`ifndef STREAM_UNBOUNDED_PROOF
      p_bounded_store_block_addr : assert (f_store_block_addr_ok);
`endif
      if (atomic_q) assert (o_block_addr[0] == atomic_addr_q);
      if ($past(store_pop && tail_q)) assert (o_pending_store);
      assert (store_ack == $past((store_push && !i_write_zero) || store_twin_alloc));
      cover (tail_q && pending_q);
      cover (store_pop && tail_q && store_continue);
      cover (read_owed_q && pending_q && phase_q == Lookup && operation_q == ReadOp);
      if ($past(active && grant_valid && grant_accept))
        assert ($past(overlap_grant) ? next_grant_q : operation_q == GrantOp);
      if ($past(active && phase_q == Idle) && (phase_q == Lookup || phase_q == LookupWait) &&
          operation_q == GrantOp)
        assert ($past(grant_valid && grant_accept));
      if ($past(active && phase_q == Idle) && phase_q == LookupWait && operation_q == GrantOp)
        p_bounded_grant_launched : assert ($past(grant_launch));
      if ($past(grant_launch && !i_rst))
        p_bounded_grant_launch_takes_grant :
        assert (phase_q == LookupWait && operation_q == GrantOp);
      if (active && phase_q == LookupWait && array_valid && operation_q == GrantOp)
        p_bounded_array_available : assert (array_available);
      if (o_r_valid && probe_q.opcode == coherence_pkg::ProbeInvalidate)
        assert (reply_q.state == coherence_pkg::Invalid);
      cover (o_cut_release);
      cover (o_sc_write_done);
    end
  end
`ifdef L1D_BOUNDARY_WITNESS
  `include "coherence_l1d_boundary.svh"
`endif
`ifdef FILTER_OVERLAP_PROOF
  assign f_bound_cut = 1'b0;
`elsif L1D_CUT_WAIT
  assign f_bound_cut = 1'b0;
  `include "coherence_l1d_cut_wait.svh"
`else
  assign f_bound_cut = 1'b1;
`endif
`endif
`ifdef SNAPSHOT_OWNER_PROOF
  // A one-way array still has a one-bit way port. A reused store
  // skips the tag lookup, so bound both saved ways while valid and
  // check the Modified entries in the tag array itself. Snapshot
  // and SC proofs share these checks, including SC without FORMAL.
  wire f_reuse_control = (!store_prior_valid_q ||
      (int'(store_prior_way_q) < WAYS && f_arr_phase != 4'd0)) &&
      (!store_reuse_q || (int'(store_reuse_way_q) < WAYS && phase_q == Lookup &&
       operation_q == StoreOp && f_arr_phase == 4'd1 && !next_lookup));
  wire f_reuse_tags = operation_q != StoreOp || phase_q == Idle ||
      ((!store_prior_valid_q ||
        f_arr_tags[store_prior_sector_q[5+:FArrSetBits]*FArrEntryBits+:FArrTagBits+2] ==
            {2'b11, store_prior_sector_q[ADDR_WIDTH-1:5+FArrSetBits]}) &&
       (!(store_reuse_q || phase_q == Update || phase_q == UpdateWait) ||
        f_arr_tags[pending_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrTagBits+2] ==
            {2'b11, pending_addr_q[ADDR_WIDTH-1:5+FArrSetBits]}));
`ifdef FORMAL
  // Word-level invariants for proving absorbed-PutM ownership disjointness in
  // the single-way stream geometry.
  always_ff @(posedge i_clk)
    if (!i_rst && !active) p_snap_active_sticky : assert (i_fatal_stop || o_fatal);

  logic f_inv_wb_tag_disjoint;
  logic f_inv_probe_abs_disjoint;
  logic f_inv_ep_wb_disjoint;
  logic f_inv_ep_tag_disjoint;
  logic f_inv_grant_wb_disjoint;
  logic f_inv_grant_tag_disjoint;
  logic [3:0] f_inv_op_wb_disjoint;
  logic [6:0] f_inv_ep_meta;
  logic [11:0] f_inv_arr_cons;
  logic f_inv_freeze_cons;
  logic [7:0] f_inv_store_distinct;
  logic f_inv_acq_cons;
  logic [5:0] f_inv_local_cons;
  logic [4:0] f_inv_store_buf;
  logic [7:0] f_amo_slots;
  logic [EpSlots-1:0] f_ep_store_active;
  logic f_ep_has_slot;
  logic [FArrEntryBits-1:0] f_ent;
  logic f_is_mod;
  logic [ADDR_WIDTH-6:0] f_sec;
  coh_d_t f_d0, f_d_ep;
  coh_g_t f_g_ep;
  assign f_d0 = o_d[0];
  // With full-line stores (64-byte home lines), a write that the store queue
  // claims for the youngest record's sector takes credit at a full buffer. The
  // launch flag then follows the claim, and the youngest record still accepts
  // the write. Without full pairs this term is constant false.
  localparam bit FPairLine = FULL_LINE && HOME_LINE_BYTES == 64;
  logic [StoreIdxBits-1:0] f_youngest;
  logic f_claim_credit;
  assign f_youngest = f_store_next - StoreIdxBits'(1);
  assign f_claim_credit = FPairLine && store_count == StoreCountBits'(STORE_RECORDS) &&
      f_merge_claim_q &&
      f_last_scalar_q && !store_twin_pending && !store_sealed[f_youngest] &&
      !store_zero[f_youngest] && !store_twin[f_youngest] &&
      store_contributors[f_youngest] < 6'd31;
  // Endpoint 0 keeps its write-back reservation from acquisition through its
  // grant's installation, and with twin-line stores through its owed twin.
  logic f_zero_reserve;
  assign f_zero_reserve = (|f_ep_phase[0][3:1]) ||
      (operation_q == GrantOp && grant_ep_q == '0 &&
       (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
        phase_q == Update || phase_q == UpdateWait)) ||
      (twin_owed && twin_ep_q == '0);
  always_comb begin
    f_inv_wb_tag_disjoint = 1'b1;
    f_inv_probe_abs_disjoint = 1'b1;
    f_inv_ep_wb_disjoint = 1'b1;
    f_inv_ep_tag_disjoint = 1'b1;
    f_inv_grant_wb_disjoint = 1'b1;
    f_inv_grant_tag_disjoint = 1'b1;
    f_inv_op_wb_disjoint = 4'hf;
    f_inv_ep_meta = 7'h7f;
    f_inv_arr_cons = 12'hfff;
    f_inv_freeze_cons = 1'b1;
    f_inv_store_distinct = 8'hff;
    f_inv_acq_cons = 1'b1;
    f_inv_local_cons = 6'h3f;
    f_inv_store_buf = 5'h1f;
    f_amo_slots = '0;
    f_ep_store_active = '0;
    f_ep_has_slot = 1'b0;
    f_ent = '0;
    f_is_mod = 1'b0;
    f_sec = '0;
    f_d_ep = '0;
    f_g_ep = '0;

    // Store buffer occupancy and active store-endpoint bijection.
    if (store_count > StoreCountBits'(STORE_RECORDS)) f_inv_store_buf[0] = 1'b0;
    if (store_launch_ready_q && store_count >= StoreCountBits'(STORE_RECORDS) &&
        !f_claim_credit)
      f_inv_store_buf[0] = 1'b0;
    if (f_store_next != StoreIdxBits'(store_head_index + store_count[StoreIdxBits-1:0]))
      f_inv_store_buf[0] = 1'b0;
    for (int i = 0; i < STORE_RECORDS; i++) begin
      if (store_valid[StoreIdxBits'(store_head_index + StoreIdxBits'(i))] !=
          (StoreCountBits'(i) < store_count))
        f_inv_store_buf[0] = 1'b0;
    end
    if (store_grant_head_q !=
        ((pending_q && store_acquired[store_head_index]) ?
         (EpSlots'(1) << store_ep[store_head_index]) : '0))
      f_inv_store_buf[1] = 1'b0;
    for (int ep = 0; ep < MISSES; ep++) begin
      f_ep_store_active[ep] = ep_store[ep] &&
          (|f_ep_phase[ep][3:1] || (f_ep_phase[ep][4] && !ep_done_valid[ep]));
      if (f_ep_store_active[ep]) begin
        f_ep_has_slot = 1'b0;
        for (int sl = 0; sl < STORE_RECORDS; sl++)
          if (store_valid[sl] && store_acquired[sl] && store_ep[sl] == EpBits'(ep))
            f_ep_has_slot = 1'b1;
        // An installed GrantMZero's lower record has popped; its endpoint
        // waits for the twin.
        if (!f_ep_has_slot && !(twin_owed && twin_ep_q == EpBits'(ep))) f_inv_store_buf[3] = 1'b0;
      end
    end
    for (int sl = 0; sl < STORE_RECORDS; sl++) begin
      if (store_valid[sl] && store_acquired[sl]) begin
        if (!f_ep_store_active[store_ep[sl]]) f_inv_store_buf[4] = 1'b0;
        for (int sl2 = sl + 1; sl2 < STORE_RECORDS; sl2++)
          if (store_valid[sl2] && store_acquired[sl2] && store_ep[sl2] == store_ep[sl])
            f_inv_store_buf[4] = 1'b0;
      end
    end
    if (active && (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
                   phase_q == Update || phase_q == UpdateWait || phase_q == Acquire)) begin
      if (operation_q == StoreOp &&
          !(pending_q && !store_acquired[store_head_index] && store_selected_q == store_head_index))
        f_inv_store_buf[2] = 1'b0;
      if (operation_q == LookaheadOp &&
          !(pending_q && store_valid[store_selected_q] && !store_acquired[store_selected_q] &&
            store_selected_q != store_head_index))
        f_inv_store_buf[2] = 1'b0;
      if (operation_q == GrantOp && selected_grant_store &&
          !(pending_q && store_acquired[store_head_index] &&
            store_ep[store_head_index] == grant_ep_q))
        f_inv_store_buf[2] = 1'b0;
    end
    // An owed twin takes Idle ahead of the credited read turn, which still
    // records its retry.
    if (active && grant_retry_q) begin
      if (!(phase_q == Idle || (operation_q == ReadOp &&
            (phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire)) ||
            (TwinLine && operation_q == TwinOp)))
        f_inv_store_buf[2] = 1'b0;
      if (phase_q == Lookup && operation_q == ReadOp &&
          !(first_lookup ? shadow_now : shadow_q) && rd_kind_q[selected_read_q] == ReadAMO)
        f_inv_store_buf[2] = 1'b0;
      if (phase_q == LookupWait && operation_q == ReadOp &&
          !(shadow_q && path_hit_q) && selected_kind_q == ReadAMO)
        f_inv_store_buf[2] = 1'b0;
    end

    // Request endpoint metadata and writeback reservation consistency.
    if (live[0]) begin
      if (f_d0 != acquisition_q) f_inv_ep_meta[0] = 1'b0;
      if (acquisition_store_q != coherence_pkg::is_getm(acquisition_q.opcode))
        f_inv_ep_meta[0] = 1'b0;
      if (acquisition_sc_q != (acquisition_q.opcode == coherence_pkg::StoreConditional))
        f_inv_ep_meta[0] = 1'b0;
      if (|f_ep_phase[0][6:3]) begin
        f_g_ep = ep_grant[0];
        if (f_g_ep.addr != acquisition_q.addr) f_inv_ep_meta[1] = 1'b0;
        if (!f_g_ep.error && coherence_pkg::is_grantm(f_g_ep.opcode)) begin
          if (!(acquisition_store_q || acquisition_q.opcode == coherence_pkg::Atomic ||
                acquisition_q.opcode == coherence_pkg::StoreConditional))
            f_inv_ep_meta[1] = 1'b0;
        end
      end
    end
    if (active) begin
      if (!o_fatal && wb_reserved_q != f_zero_reserve) f_inv_ep_meta[2] = 1'b0;
      if (f_zero_reserve && !wb_reserved_q) f_inv_ep_meta[2] = 1'b0;
      if (operation_q == GrantOp &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait) &&
          !(f_ep_phase[grant_ep_q][4] && !ep_done_valid[grant_ep_q]))
        f_inv_ep_meta[3] = 1'b0;
      for (int ep = 0; ep < MISSES; ep++)
        if ((|f_ep_phase[ep][3:1]) && ep_done_valid[ep]) f_inv_ep_meta[3] = 1'b0;
      if (operation_q == GrantOp &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update)) begin
        if (grant_q.error || grant_q.opcode == coherence_pkg::GrantFail) f_inv_ep_meta[6] = 1'b0;
        if (grant_ep_q == '0) begin
          if (grant_q.addr[ADDR_WIDTH-1:5] != acquisition_q.addr[ADDR_WIDTH-1:5])
            f_inv_ep_meta[6] = 1'b0;
          if (!grant_q.error && coherence_pkg::is_grantm(grant_q.opcode) &&
              !(acquisition_store_q || acquisition_q.opcode == coherence_pkg::Atomic ||
                acquisition_q.opcode == coherence_pkg::StoreConditional))
            f_inv_ep_meta[6] = 1'b0;
        end else begin
          if (grant_q.addr[ADDR_WIDTH-1:5] != ld_line_q[grant_ep_q]) f_inv_ep_meta[6] = 1'b0;
          if (!grant_q.error && coherence_pkg::is_grantm(grant_q.opcode) && !ep_store[grant_ep_q])
            f_inv_ep_meta[6] = 1'b0;
        end
      end
    end
    // The reserved slot holds a victim only from endpoint 0's grant update; a
    // GrantMZero's victim stays there while its twin is owed.
    if (wb_reserved_q && wb_live[reserved_wb_q]) begin
      if (!(phase_q == Update && operation_q == GrantOp && grant_ep_q == '0 &&
            freeze_slot_q == reserved_wb_q) &&
          !(phase_q == UpdateWait && operation_q == GrantOp && grant_ep_q == '0) &&
          !(twin_owed && twin_ep_q == '0))
        f_inv_ep_meta[4] = 1'b0;
    end
    for (int ep = 1; ep < MISSES; ep++) begin
      f_d_ep = o_d[ep];
      f_g_ep = ep_grant[ep];
      if (live[ep]) begin
        if (f_d_ep.addr[ADDR_WIDTH-1:5] != ld_line_q[ep]) f_inv_ep_meta[5] = 1'b0;
        if (|f_ep_phase[ep][6:3]) begin
          if (f_g_ep.addr[ADDR_WIDTH-1:5] != ld_line_q[ep]) f_inv_ep_meta[5] = 1'b0;
          if (!f_g_ep.error && coherence_pkg::is_grantm(f_g_ep.opcode) && !ep_store[ep])
            f_inv_ep_meta[5] = 1'b0;
        end
      end
    end

    // Store and atomic endpoint distinctness and mutual exclusion.
    if (pending_q && atomic_q) f_inv_store_distinct[0] = 1'b0;
    if (atomic_local_q && !atomic_q) f_inv_store_distinct[1] = 1'b0;
    if (atomic_granted_q && !atomic_q) f_inv_store_distinct[1] = 1'b0;
    if (atomic_read_onehot_q != (8'd1 << atomic_read_q)) f_inv_store_distinct[1] = 1'b0;
    if (atomic_q && atomic_granted_q && !atomic_local_q &&
        (|f_ep_phase[0][3:0] || |live[EpSlots-1:1]))
      f_inv_store_distinct[2] = 1'b0;
    if (atomic_q && atomic_granted_q && !atomic_local_q && !atomic_written_q &&
        !(f_ep_phase[0][4] && !done_q))
      f_inv_store_distinct[2] = 1'b0;
    if (atomic_write_q && !(atomic_q && atomic_granted_q && !atomic_written_q))
      f_inv_store_distinct[2] = 1'b0;
    if (active && operation_q == AtomicWriteOp &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Update ||
         phase_q == UpdateWait) && !atomic_write_q)
      f_inv_store_distinct[2] = 1'b0;
    if (atomic_q && atomic_local_q &&
        !(phase_q == LocalReadReady || phase_q == LocalWaitWrite || phase_q == LocalMerge ||
          phase_q == LocalFail || phase_q == LocalRelease ||
          ((phase_q == Update || phase_q == UpdateWait) && operation_q == AtomicWriteOp)))
      f_inv_store_distinct[2] = 1'b0;
    if ((phase_q == LocalReadReady || phase_q == LocalWaitWrite || phase_q == LocalMerge ||
         phase_q == LocalFail || phase_q == LocalRelease) && !(atomic_q && atomic_local_q))
      f_inv_store_distinct[2] = 1'b0;
    if (phase_q == LocalFail && (atomic_granted_q || atomic_write_q))
      f_inv_store_distinct[2] = 1'b0;
    if (phase_q == LocalRelease && (atomic_write_q || (atomic_granted_q && !atomic_written_q)))
      f_inv_store_distinct[2] = 1'b0;
    if (phase_q == LocalMerge && !atomic_write_q) f_inv_store_distinct[2] = 1'b0;
    if (operation_q == GrantOp && (phase_q == Lookup || phase_q == LookupWait ||
        phase_q == Freeze || phase_q == Update || phase_q == UpdateWait) &&
        atomic_q && atomic_granted_q)
      f_inv_store_distinct[2] = 1'b0;
    if (atomic_q && !atomic_local_q &&
        (!atomic_sc_q || live[0] || (phase_q == Acquire && operation_q == SCOp))) begin
      if (|live[EpSlots-1:1]) f_inv_store_distinct[3] = 1'b0;
    end
    if (live[0] && (acquisition_q.opcode == coherence_pkg::Atomic ||
                    acquisition_q.opcode == coherence_pkg::StoreConditional)) begin
      if (|live[EpSlots-1:1] || !atomic_q || atomic_local_q) f_inv_store_distinct[4] = 1'b0;
      if (acquisition_q.opcode == coherence_pkg::Atomic && atomic_sc_q)
        f_inv_store_distinct[4] = 1'b0;
      if (acquisition_q.opcode == coherence_pkg::StoreConditional && (!atomic_sc_q || !sc_home_q))
        f_inv_store_distinct[4] = 1'b0;
    end
    if (atomic_q && live[0] && (atomic_local_q ||
        (atomic_sc_q ? (!sc_home_q || acquisition_q.opcode != coherence_pkg::StoreConditional) :
                       acquisition_q.opcode != coherence_pkg::Atomic)))
      f_inv_store_distinct[5] = 1'b0;
    if (active && (phase_q == Lookup || phase_q == LookupWait || phase_q == LocalCheck) &&
        operation_q == SCOp) begin
      if (!atomic_q || !atomic_sc_q || atomic_local_q || sc_home_q || live[0])
        f_inv_store_distinct[5] = 1'b0;
    end
    if ($countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) > MaxBorrowedStores)
      f_inv_store_distinct[6] = 1'b0;
    for (int ep = 1; ep < MISSES; ep++) begin
      if (live[ep] && ep_store[ep]) begin
        for (int other = ep + 1; other < MISSES; other++)
          if (live[other] && ep_store[other] && ld_line_q[ep] == ld_line_q[other])
            f_inv_store_distinct[6] = 1'b0;
        if (live[0] && (acquisition_store_q || acquisition_q.opcode == coherence_pkg::Atomic ||
                        acquisition_q.opcode == coherence_pkg::StoreConditional)) begin
          if (acquisition_q.addr[ADDR_WIDTH-1:5] == ld_line_q[ep])
            f_inv_store_distinct[6] = 1'b0;
        end
      end
    end
    if (borrowed_full_q != ((MaxBorrowedStores == 0) ||
            ($countones(live[EpSlots-1:1] & ep_store[EpSlots-1:1]) >= MaxBorrowedStores)) ||
        borrowed_any_q != (MaxBorrowedStores >= 2 &&
            |(live[EpSlots-1:1] & ep_store[EpSlots-1:1])) ||
        borrowed_load_wait_q != (rd_miss_waiting_q &&
            |(live[EpSlots-1:1] & ep_store[EpSlots-1:1])))
      f_inv_store_distinct[6] = 1'b0;
    if (active && phase_q != Idle && (operation_q == StoreOp || operation_q == LookaheadOp) &&
        atomic_q)
      f_inv_store_distinct[7] = 1'b0;
    if (active && phase_q != Idle && operation_q == LookaheadOp && borrowed_live)
      f_inv_store_distinct[7] = 1'b0;

    // AMO read-slot exclusivity and hit-path kind disjointness.
    for (int sl = 0; sl < 8; sl++) begin
      f_amo_slots[sl] = rd_valid_q[sl] && !rd_ready_q[sl] && rd_kind_q[sl] == ReadAMO;
      if (f_amo_slots[sl]) begin
        if (!amo_waiting || !atomic_read_waiting) f_inv_local_cons[0] = 1'b0;
        if (atomic_q) begin
          if (atomic_sc_q) f_inv_local_cons[1] = 1'b0;
          if (atomic_local_q) begin
            if (!(phase_q == LocalReadReady && atomic_read_q == 3'(sl)))
              f_inv_local_cons[1] = 1'b0;
          end else begin
            if (!(rd_owned_q[sl] ||
                  (phase_q == Acquire && operation_q == ReadOp && selected_read_q == 3'(sl))))
              f_inv_local_cons[1] = 1'b0;
          end
        end
      end
    end
    if ($countones(f_amo_slots) > 1) f_inv_local_cons[1] = 1'b0;
    if (active && operation_q == ReadOp &&
        ((phase_q == LookupWait && selected_kind_q == ReadAMO && !(shadow_q && path_hit_q)) ||
         (phase_q == LocalCheck))) begin
      if (atomic_q || selected_kind_q != ReadAMO || rd_kind_q[selected_read_q] != ReadAMO ||
          !rd_valid_q[selected_read_q] || rd_ready_q[selected_read_q])
        f_inv_local_cons[2] = 1'b0;
    end
    if (active && operation_q == ReadOp && phase_q == Lookup &&
        !(first_lookup ? shadow_now : shadow_q) && rd_kind_q[selected_read_q] == ReadAMO) begin
      if (atomic_q) f_inv_local_cons[2] = 1'b0;
    end
    if (path_req_q && rd_valid_q[path_id_q] && !rd_ready_q[path_id_q] &&
        rd_kind_q[path_id_q] == ReadAMO)
      f_inv_local_cons[2] = 1'b0;
    if (s2_valid_q && rd_valid_q[s2_slot_q] && !rd_ready_q[s2_slot_q] &&
        rd_kind_q[s2_slot_q] == ReadAMO)
      f_inv_local_cons[2] = 1'b0;
    if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
        shadow_q && !path_hit_q && rd_kind_q[selected_read_q] == ReadAMO)
      f_inv_local_cons[2] = 1'b0;

    // Acquire preconditions.
    if (active && phase_q == Acquire) begin
      if (acq_ep_q == '0 && ((!wb_free && operation_q != StoreOp) || live[0]))
        f_inv_acq_cons = 1'b0;
      if (operation_q == StoreOp) begin
        if (atomic_q) f_inv_acq_cons = 1'b0;
        if (acq_ep_q == '0) begin
          if (request_live) f_inv_acq_cons = 1'b0;
        end else begin
          if (borrowed_full_q || live[acq_ep_q]) f_inv_acq_cons = 1'b0;
          if (live[0] && acquisition_q.addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5])
            f_inv_acq_cons = 1'b0;
        end
        f_ent = f_arr_tags[lookup_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
        if (f_ent[FArrTagBits+:2] == 2'b11 &&
            f_ent[FArrTagBits-1:0] == lookup_addr_q[ADDR_WIDTH-1:5+FArrSetBits])
          f_inv_acq_cons = 1'b0;
        for (int ep = 1; ep < MISSES; ep++)
          if (live[ep] && ep_store[ep] && ld_line_q[ep] == lookup_addr_q[ADDR_WIDTH-1:5])
            f_inv_acq_cons = 1'b0;
      end else if (operation_q == LookaheadOp) begin
        if (acq_ep_q == '0 || borrowed_live || atomic_q || live[acq_ep_q]) f_inv_acq_cons = 1'b0;
        f_ent = f_arr_tags[lookup_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
        if (f_ent[FArrTagBits+:2] == 2'b11 &&
            f_ent[FArrTagBits-1:0] == lookup_addr_q[ADDR_WIDTH-1:5+FArrSetBits])
          f_inv_acq_cons = 1'b0;
        if (live[0] && acquisition_q.addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5])
          f_inv_acq_cons = 1'b0;
        for (int ep = 1; ep < MISSES; ep++)
          if (live[ep] && ep_store[ep] && ld_line_q[ep] == lookup_addr_q[ADDR_WIDTH-1:5])
            f_inv_acq_cons = 1'b0;
      end else if (operation_q == SCOp) begin
        if (acq_ep_q != '0 || !atomic_q || !atomic_sc_q || atomic_local_q || !sc_home_q ||
            any_live)
          f_inv_acq_cons = 1'b0;
      end else if (operation_q == ReadOp && acq_ep_q == '0) begin
        if (selected_kind_q != rd_kind_q[selected_read_q]) f_inv_acq_cons = 1'b0;
        if (selected_kind_q == ReadAMO) begin
          if (!atomic_q || atomic_sc_q || atomic_local_q || any_live) f_inv_acq_cons = 1'b0;
          f_ent = f_arr_tags[lookup_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
          if (f_ent[FArrTagBits+:2] == 2'b11 &&
              f_ent[FArrTagBits-1:0] == lookup_addr_q[ADDR_WIDTH-1:5+FArrSetBits])
            f_inv_acq_cons = 1'b0;
        end else begin
          if (atomic_q && atomic_sc_q) f_inv_acq_cons = 1'b0;
        end
      end
    end

    // Local atomic and twin-line consistency.
    if (!TwinLine && (twin_fill_q || operation_q == TwinOp)) f_inv_local_cons[3] = 1'b0;
    if (active && ((phase_q == LocalCheck && local_hit_q) ||
                   phase_q == LocalReadReady || phase_q == LocalWaitWrite ||
                   phase_q == LocalMerge)) begin
      f_ent = f_arr_tags[update_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
      if (!(f_arr_phase == 4'd1 && f_ent[FArrTagBits+:2] == 2'b11 &&
            f_ent[FArrTagBits-1:0] == update_addr_q[ADDR_WIDTH-1:5+FArrSetBits]))
        f_inv_local_cons[4] = 1'b0;
    end
    if (active && phase_q == LocalCheck && !local_hit_q && operation_q == ReadOp) begin
      f_ent = f_arr_tags[lookup_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
      if (f_ent[FArrTagBits+:2] == 2'b11 &&
          f_ent[FArrTagBits-1:0] == lookup_addr_q[ADDR_WIDTH-1:5+FArrSetBits])
        f_inv_local_cons[4] = 1'b0;
    end
    if (active && (phase_q == Lookup || phase_q == LookupWait) && operation_q == StoreOp) begin
      if (lookup_addr_q[ADDR_WIDTH-1:5] != pending_addr_q[ADDR_WIDTH-1:5])
        f_inv_local_cons[5] = 1'b0;
    end

    // Controller and array phase consistency.
    if (!f_reuse_control) f_inv_arr_cons[8] = 1'b0;
    if (phase_q > LocalFail || f_arr_phase > 4'd5) f_inv_arr_cons[4] = 1'b0;
    // With the hit-port check a PrefetchOp leaves Idle only for its decision
    // cycle, which makes no lookup: the array is as Idle leaves it.
    if (active && PrefetchPort && phase_q == Lookup && operation_q == PrefetchOp)
      f_inv_arr_cons[0] = 1'b0;
    if (active && prefetch_fast &&
        ((f_arr_phase != 4'd0 && f_arr_phase != 4'd1 && f_arr_phase != 4'd5) || array_valid))
      f_inv_arr_cons[8] = 1'b0;
    if (active && phase_q == LookupWait && !prefetch_fast &&
        !(o_fatal && operation_q == AtomicWriteOp)) begin
      if (f_arr_phase == 4'd0 || f_arr_phase == 4'd1 || f_arr_phase == 4'd5)
        f_inv_arr_cons[0] = 1'b0;
      if (!f_arr_visit && {f_arr_tag, f_arr_set} != lookup_addr_q[ADDR_WIDTH-1:5])
        f_inv_arr_cons[0] = 1'b0;
      if (operation_q != MaintOp && f_arr_visit) f_inv_arr_cons[0] = 1'b0;
      if (f_arr_phase == 4'd2 &&
          f_arr_tag_rdata0 != f_arr_tags[f_arr_set*FArrEntryBits+:FArrEntryBits])
        f_inv_arr_cons[1] = 1'b0;
      if ((f_arr_phase == 4'd3 || f_arr_phase == 4'd4) && !f_arr_visit) begin
        f_ent = f_arr_tags[f_arr_set*FArrEntryBits+:FArrEntryBits];
        if (array_hit != (f_ent[FArrTagBits+:2] != 2'b00 && f_ent[FArrTagBits-1:0] == f_arr_tag))
          f_inv_arr_cons[2] = 1'b0;
        if (array_state != f_ent[FArrTagBits+:2]) f_inv_arr_cons[2] = 1'b0;
        if (array_addr[ADDR_WIDTH-1:5] != {f_ent[FArrTagBits-1:0], f_arr_set})
          f_inv_arr_cons[2] = 1'b0;
      end
      if ((f_arr_phase == 4'd3 || f_arr_phase == 4'd4) && f_arr_visit) begin
        f_ent = f_arr_tags[f_arr_set*FArrEntryBits+:FArrEntryBits];
        if (array_state != f_ent[FArrTagBits+:2]) f_inv_arr_cons[2] = 1'b0;
        if (array_addr[ADDR_WIDTH-1:5] != {f_ent[FArrTagBits-1:0], f_arr_set})
          f_inv_arr_cons[2] = 1'b0;
      end
    end
    if (active && phase_q == LookupWait && o_fatal && operation_q == AtomicWriteOp &&
        f_arr_phase == 4'd1 && array_valid)
      f_inv_arr_cons[0] = 1'b0;
    if (active && (phase_q == Freeze || phase_q == Update || phase_q == LocalCheck ||
                   phase_q == LocalReadReady || phase_q == LocalWaitWrite ||
                   phase_q == LocalMerge || phase_q == LocalFail || phase_q == LocalRelease ||
                   phase_q == ProbeAbsorb)) begin
      if (f_arr_phase != 4'd1 || array_valid) f_inv_arr_cons[3] = 1'b0;
    end
    if (active && array_update_phase && operation_q == ProbeOp && update_mask_q != '0)
      f_inv_arr_cons[3] = 1'b0;
    if (active && (phase_q == Idle || phase_q == Lookup || phase_q == ProbeReply ||
                   phase_q == Acquire)) begin
      if ((f_arr_phase != 4'd0 && f_arr_phase != 4'd1 && f_arr_phase != 4'd5) || array_valid)
        f_inv_arr_cons[8] = 1'b0;
    end
    if (active && phase_q == UpdateWait) begin
      if ((next_grant_q ? f_arr_phase != 4'd2 :
          (f_arr_phase != 4'd1 && f_arr_phase != 4'd5)) || array_valid) f_inv_arr_cons[9] = 1'b0;
      if (Overlap && operation_q == StoreOp && f_arr_phase == 4'd5) f_inv_arr_cons[9] = 1'b0;
      // The grant's tag read starts one edge before its packet transfers.
      // The read and store alternatives still need the array on this edge.
      if (next_grant_q) begin
        f_g_ep = ep_grant[next_grant_ep_q];
        if (!wb_free || f_g_ep.error || f_g_ep.opcode == coherence_pkg::GrantFail ||
            lookup_addr_q != f_g_ep.addr || f_arr_visit || f_arr_exclude != '0 ||
            {f_arr_tag, f_arr_set} != lookup_addr_q[ADDR_WIDTH-1:5] ||
            f_arr_tag_rdata0 != f_arr_tags[f_arr_set*FArrEntryBits+:FArrEntryBits])
          f_inv_arr_cons[9] = 1'b0;
      end
      if ((next_store_q || next_read_q) && !array_ready) f_inv_arr_cons[9] = 1'b0;
      if (next_store_q && (retiring.pop || !pending_q || pending_blocked ||
          store_acquired[store_head_index] || store_selected_q != store_head_index ||
          lookup_addr_q != pending_addr_q)) f_inv_store_buf[2] = 1'b0;
    end
    if (active && phase_q == LookupWait && f_arr_phase == 4'd2 && array_valid)
      f_inv_arr_cons[10] = 1'b0;
    if (active && phase_q == LookupWait && f_arr_phase == 4'd3 &&
        (array_valid != f_arr_early_reply))
      f_inv_arr_cons[11] = 1'b0;
    if (active && phase_q == LookupWait && f_arr_phase == 4'd4 && !array_valid)
      f_inv_arr_cons[11] = 1'b0;
    if (active && phase_q == LookupWait && operation_q == GrantOp) begin
      if (f_arr_phase == 4'd2 && f_arr_exclude != '0) f_inv_arr_cons[6] = 1'b0;
      if ((f_arr_phase == 4'd3 || f_arr_phase == 4'd4) && !array_available)
        f_inv_arr_cons[6] = 1'b0;
    end
    if (active && (phase_q == Lookup || phase_q == LookupWait) && operation_q == ProbeOp) begin
      if (lookup_addr_q[ADDR_WIDTH-1:5] != probe_q.addr[ADDR_WIDTH-1:5])
        f_inv_arr_cons[5] = 1'b0;
    end
    if (active && (phase_q == Lookup || phase_q == LookupWait) && operation_q == GrantOp) begin
      if (lookup_addr_q[ADDR_WIDTH-1:5] != grant_q.addr[ADDR_WIDTH-1:5])
        f_inv_arr_cons[6] = 1'b0;
      if (grant_ep_q == '0 && !wb_reserved_q) f_inv_arr_cons[6] = 1'b0;
      if (grant_ep_q != '0 && !wb_free) f_inv_arr_cons[6] = 1'b0;
    end
    if (maint_q && store_launch_ready_q) f_inv_arr_cons[7] = 1'b0;
    if (active && (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
                   phase_q == Update || phase_q == UpdateWait) && operation_q == MaintOp) begin
      if (!maint_q || pending_q || atomic_q || any_live) f_inv_arr_cons[7] = 1'b0;
      if ((phase_q == Lookup || phase_q == LookupWait) && !wb_free) f_inv_arr_cons[7] = 1'b0;
    end

    // Freeze and Update consistency.
    if (!f_reuse_tags) f_inv_freeze_cons = 1'b0;
    // A store updates the pending sector in Modified, whether the way
    // came from a tag hit or from reuse. A stalled write cannot replace
    // the saved sector with an unrelated tag.
    if (active && phase_q == Update && operation_q == StoreOp &&
        (state_q != coherence_pkg::Modified ||
         update_addr_q[ADDR_WIDTH-1:5] != pending_addr_q[ADDR_WIDTH-1:5]))
      f_inv_freeze_cons = 1'b0;
    if (int'(way_q) >= WAYS || int'(maint_way_q) >= WAYS || int'(f_arr_visit_way) >= WAYS ||
        int'(array_way) >= WAYS)
      f_inv_freeze_cons = 1'b0;
    if (active && phase_q == Freeze) begin
      if (!(operation_q == GrantOp || operation_q == MaintOp ||
            (TwinLine && operation_q == TwinOp))) f_inv_freeze_cons = 1'b0;
      if (wb_live[freeze_slot_q]) f_inv_freeze_cons = 1'b0;
      if (operation_q == GrantOp && grant_ep_q == '0) begin
        if (!wb_reserved_q || freeze_slot_q != reserved_wb_q) f_inv_freeze_cons = 1'b0;
      end else if (!(TwinLine && operation_q == TwinOp && twin_ep_q == '0)) begin
        // Endpoint 0's twin may take its own reserved slot.
        if (wb_reserved_q && freeze_slot_q == reserved_wb_q) f_inv_freeze_cons = 1'b0;
      end
      if (operation_q == MaintOp) begin
        if (!(state_q == coherence_pkg::Shared &&
              update_addr_q[ADDR_WIDTH-1:5] == freeze_addr_q[ADDR_WIDTH-1:5]))
          f_inv_freeze_cons = 1'b0;
      end else if (operation_q == GrantOp) begin
        if (!(update_addr_q[5+:FArrSetBits] == freeze_addr_q[5+:FArrSetBits] &&
              update_addr_q[ADDR_WIDTH-1:5] != freeze_addr_q[ADDR_WIDTH-1:5] &&
              update_addr_q[ADDR_WIDTH-1:5] == grant_q.addr[ADDR_WIDTH-1:5] &&
              (state_q == coherence_pkg::Modified) ==
              (!grant_q.error && coherence_pkg::is_grantm(grant_q.opcode))))
          f_inv_freeze_cons = 1'b0;
      end else if (TwinLine && operation_q == TwinOp) begin
        if (!(update_addr_q[5+:FArrSetBits] == freeze_addr_q[5+:FArrSetBits] &&
              update_addr_q[ADDR_WIDTH-1:5] != freeze_addr_q[ADDR_WIDTH-1:5] &&
              update_addr_q[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5] &&
              state_q == coherence_pkg::Modified))
          f_inv_freeze_cons = 1'b0;
      end
    end
    if (active && array_update_phase && state_q == coherence_pkg::Modified) begin
      if (operation_q == GrantOp) begin
        if (!(!grant_q.error && coherence_pkg::is_grantm(grant_q.opcode) &&
              update_addr_q[ADDR_WIDTH-1:5] == grant_q.addr[ADDR_WIDTH-1:5]))
          f_inv_freeze_cons = 1'b0;
      end else if (TwinLine && operation_q == TwinOp) begin
        // A twin installs its own sector, the store head's, as Modified.
        if (update_addr_q[ADDR_WIDTH-1:5] != pending_addr_q[ADDR_WIDTH-1:5])
          f_inv_freeze_cons = 1'b0;
      end else if (operation_q == StoreOp || operation_q == AtomicWriteOp ||
                   operation_q == ProbeOp) begin
        f_ent = f_arr_tags[update_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
        if (!(f_ent[FArrTagBits+:2] == 2'b11 &&
              f_ent[FArrTagBits-1:0] == update_addr_q[ADDR_WIDTH-1:5+FArrSetBits]))
          f_inv_freeze_cons = 1'b0;
      end else begin
        f_inv_freeze_cons = 1'b0;
      end
    end

    // Writeback, Modified-tag and ownership disjointness.
    for (int set_i = 0; set_i < FArrSets; set_i++) begin
      f_ent = f_arr_tags[set_i*FArrEntryBits+:FArrEntryBits];
      f_is_mod = (f_ent[FArrTagBits+:2] == 2'b11) &&
          (f_arr_phase != 4'd0 || set_i < int'(f_arr_init_set));
      f_sec = {f_ent[FArrTagBits-1:0], FArrSetBits'(set_i)};
      for (int s = 0; s < 2; s++) begin
        if (wb_live[s] && f_is_mod && f_sec == wb_addr[s][ADDR_WIDTH-1:5]) begin
          if (!(phase_q == Update &&
                (operation_q == GrantOp || operation_q == MaintOp ||
                 (TwinLine && operation_q == TwinOp)) &&
                freeze_slot_q == 1'(s) &&
                freeze_addr_q[ADDR_WIDTH-1:5] == f_sec &&
                (operation_q == MaintOp ?
                  (state_q == coherence_pkg::Shared && update_addr_q[ADDR_WIDTH-1:5] == f_sec) :
                  (update_addr_q[5+:FArrSetBits] == FArrSetBits'(set_i) &&
                   update_addr_q[ADDR_WIDTH-1:5] != f_sec))))
            f_inv_wb_tag_disjoint = 1'b0;
        end
      end
      if (operation_q == ProbeOp && probe_absorbed_q &&
          (phase_q == Lookup || phase_q == LookupWait) &&
          f_is_mod && f_sec == probe_q.addr[ADDR_WIDTH-1:5])
        f_inv_probe_abs_disjoint = 1'b0;
      if (live[0] && |f_ep_phase[0][3:1] &&
          (acquisition_store_q || acquisition_q.opcode == coherence_pkg::Atomic)) begin
        if (f_is_mod && f_sec == acquisition_q.addr[ADDR_WIDTH-1:5])
          f_inv_ep_tag_disjoint = 1'b0;
      end
      for (int ep = 1; ep < MISSES; ep++) begin
        if (live[ep] && ep_store[ep] && |f_ep_phase[ep][3:1]) begin
          if (f_is_mod && f_sec == ld_line_q[ep]) f_inv_ep_tag_disjoint = 1'b0;
        end
      end
      if (operation_q == GrantOp && !grant_q.error && coherence_pkg::is_grantm(grant_q.opcode) &&
          !acquisition_sc_q &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze) &&
          f_is_mod && f_sec == grant_q.addr[ADDR_WIDTH-1:5])
        f_inv_grant_tag_disjoint = 1'b0;
    end
    for (int s = 0; s < 2; s++) begin
      if (wb_live[s]) begin
        if (live[0] && |f_ep_phase[0][3:1] &&
            (acquisition_store_q || acquisition_q.opcode == coherence_pkg::Atomic) &&
            acquisition_q.addr[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_ep_wb_disjoint = 1'b0;
        f_g_ep = ep_grant[0];
        if (live[0] && f_ep_phase[0][3] && acquisition_sc_q &&
            !ep_fail[0] && coherence_pkg::is_grantm(f_g_ep.opcode) &&
            acquisition_q.addr[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_ep_wb_disjoint = 1'b0;
        for (int ep = 1; ep < MISSES; ep++) begin
          if (live[ep] && ep_store[ep] && |f_ep_phase[ep][3:1] &&
              ld_line_q[ep] == wb_addr[s][ADDR_WIDTH-1:5])
            f_inv_ep_wb_disjoint = 1'b0;
        end
        if (operation_q == GrantOp && !grant_q.error && coherence_pkg::is_grantm(grant_q.opcode) &&
            (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
             phase_q == Update) &&
            grant_q.addr[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_grant_wb_disjoint = 1'b0;
        if ((operation_q == StoreOp || operation_q == LookaheadOp ||
             (operation_q == ReadOp &&
              (phase_q == Lookup ?
               (rd_kind_q[selected_read_q] == ReadAMO && !(first_lookup ? shadow_now : shadow_q)) :
               phase_q == LookupWait ?
               (selected_kind_q == ReadAMO && !(shadow_q && path_hit_q)) :
               selected_kind_q == ReadAMO))) &&
            (phase_q == Lookup || phase_q == LookupWait || phase_q == LocalCheck ||
             phase_q == Acquire) &&
            lookup_addr_q[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_op_wb_disjoint[0] = 1'b0;
        // With 64-byte home lines a twin allocates without invalidating the
        // sample because look-ahead never selects a twin; with 32-byte home
        // lines twin allocation invalidates the sample, so twins are covered.
        if (phase_q != Update && look_snapshot_valid_q) begin
          for (int sl = 0; sl < STORE_RECORDS; sl++)
            if (store_valid[sl] && !(HOME_LINE_BYTES == 64 && store_twin[sl]) &&
                store_addr[sl][ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5] &&
                !look_owner_conflict_q[sl])
              f_inv_op_wb_disjoint[1] = 1'b0;
        end
        if (phase_q != Update && phase_q != UpdateWait && look_valid_q &&
            look_addr_q[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_op_wb_disjoint[2] = 1'b0;
        if (phase_q == UpdateWait && operation_q == StoreOp && tail_q && tail_checked_q &&
            !tail_wb_blocked_q && tail_addr[ADDR_WIDTH-1:5] == wb_addr[s][ADDR_WIDTH-1:5])
          f_inv_op_wb_disjoint[3] = 1'b0;
      end
    end
  end
  always_ff @(posedge i_clk)
    if (!i_rst && active) begin
      if (phase_q == LookupWait && array_valid && operation_q == ProbeOp && probe_absorbed_q)
        p_snapshot_absorbed_clean : assert (!(array_hit && array_state == coherence_pkg::Modified));
      p_snap_wb_tag : assert (f_inv_wb_tag_disjoint);
      p_snap_probe_abs : assert (f_inv_probe_abs_disjoint);
      p_snap_ep_wb : assert (f_inv_ep_wb_disjoint);
      p_snap_ep_tag : assert (f_inv_ep_tag_disjoint);
      p_snap_grant_wb : assert (f_inv_grant_wb_disjoint);
      p_snap_grant_tag : assert (f_inv_grant_tag_disjoint);
      p_snap_op_wb_0 : assert (f_inv_op_wb_disjoint[0]);
      p_snap_op_wb_1 : assert (f_inv_op_wb_disjoint[1]);
      p_snap_op_wb_2 : assert (f_inv_op_wb_disjoint[2]);
      p_snap_op_wb_3 : assert (f_inv_op_wb_disjoint[3]);
      p_snap_ep_meta_0 : assert (f_inv_ep_meta[0]);
      p_snap_ep_meta_1 : assert (f_inv_ep_meta[1]);
      p_snap_ep_meta_2 : assert (f_inv_ep_meta[2]);
      p_snap_ep_meta_3 : assert (f_inv_ep_meta[3]);
      p_snap_ep_meta_4 : assert (f_inv_ep_meta[4]);
      p_snap_ep_meta_5 : assert (f_inv_ep_meta[5]);
      p_snap_ep_meta_6 : assert (f_inv_ep_meta[6]);
      p_snap_arr_cons_0 : assert (f_inv_arr_cons[0]);
      p_snap_arr_cons_1 : assert (f_inv_arr_cons[1]);
      p_snap_arr_cons_2 : assert (f_inv_arr_cons[2]);
      p_snap_arr_cons_3 : assert (f_inv_arr_cons[3]);
      p_snap_arr_cons_4 : assert (f_inv_arr_cons[4]);
      p_snap_arr_cons_5 : assert (f_inv_arr_cons[5]);
      p_snap_arr_cons_6 : assert (f_inv_arr_cons[6]);
      p_snap_arr_cons_7 : assert (f_inv_arr_cons[7]);
      p_snap_arr_cons_8 : assert (f_inv_arr_cons[8]);
      p_snap_arr_cons_9 : assert (f_inv_arr_cons[9]);
      p_snap_arr_cons_10 : assert (f_inv_arr_cons[10]);
      p_snap_arr_cons_11 : assert (f_inv_arr_cons[11]);
      p_snap_freeze_cons : assert (f_inv_freeze_cons);
      p_snap_store_distinct_0 : assert (f_inv_store_distinct[0]);
      p_snap_store_distinct_1 : assert (f_inv_store_distinct[1]);
      p_snap_store_distinct_2 : assert (f_inv_store_distinct[2]);
      p_snap_store_distinct_3 : assert (f_inv_store_distinct[3]);
      p_snap_store_distinct_4 : assert (f_inv_store_distinct[4]);
      p_snap_store_distinct_5 : assert (f_inv_store_distinct[5]);
      p_snap_store_distinct_6 : assert (f_inv_store_distinct[6]);
      p_snap_store_distinct_7 : assert (f_inv_store_distinct[7]);
      p_snap_acq_cons : assert (f_inv_acq_cons);
      p_snap_local_cons_0 : assert (f_inv_local_cons[0]);
      p_snap_local_cons_1 : assert (f_inv_local_cons[1]);
      p_snap_local_cons_2 : assert (f_inv_local_cons[2]);
      p_snap_local_cons_3 : assert (f_inv_local_cons[3]);
      p_snap_local_cons_4 : assert (f_inv_local_cons[4]);
      p_snap_local_cons_5 : assert (f_inv_local_cons[5]);
      p_snap_store_buf_0 : assert (f_inv_store_buf[0]);
      p_snap_store_buf_1 : assert (f_inv_store_buf[1]);
      p_snap_store_buf_2 : assert (f_inv_store_buf[2]);
      p_snap_store_buf_3 : assert (f_inv_store_buf[3]);
      p_snap_store_buf_4 : assert (f_inv_store_buf[4]);
    end
`endif
`endif
`ifdef FORMAL
`ifdef STREAM_STORE_LIMIT_PROOF
  // Helper invariants for the unbounded borrowed-store and uninstalled-store
  // count proof: an uninstalled store on endpoint 0 belongs to the head record
  // (or its owed twin), and a head store borrowing a nonzero endpoint requires
  // endpoint 0 to be done or released.
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst) begin
      p_store_limit_ep0_head :
      assert ((!(live[0] && ep_store[0] && !done_q) || store_grant_head_q[0] ||
          (twin_owed && twin_ep_q == '0)) &&
          (!store_pop || (retiring.head == store_head_index &&
           (!store_grant_head_q[0] ||
            (retiring.op == GrantOp && retiring.store && retiring.ep == '0)))));
      p_store_limit_borrow_done :
      assert (!(active && phase_q == Acquire && operation_q == StoreOp && acq_ep_q != '0) ||
          !live[0] || done_q);
    end
`endif
`endif
`ifdef GRANT_OWNER_PROOF
`include "coherence_l1d_grant_properties.svh"
`endif
  // Bound read-path masking of another waiting load across store continuations
  // and Idle store turns: after 8 store turns with rd_candidate masked by
  // read_path_active, assert read_masked_defer_q into path_store_defer so the
  // non-active waiting slot surfaces as rd_pick until a ReadOp completes or no
  // non-deferred waiter remains.
  wire read_masked_store_step = active && read_masked_q && store_read_turn_q &&
      ((store_pop && operation_q == StoreOp && store_continue) || overlap_store ||
       (phase_q == Idle && idle_store_turn && (store_head_ready || look_ready)));
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      read_masked_q        <= 1'b0;
      read_masked_stores_q <= 3'd0;
      read_masked_defer_q  <= 1'b0;
    end else begin
      read_masked_q <= active && !read_service_waiting && rd_candidate && read_path_active;
      if (!pending_q ||
          (active && phase_q == LookupWait && array_valid &&
           operation_q == ReadOp && !read_yield_look) ||
          (read_masked_defer_q && !rd_candidate)) begin
        read_masked_stores_q <= 3'd0;
        read_masked_defer_q  <= 1'b0;
      end else if (read_masked_store_step) begin
        if (read_masked_stores_q == 3'd7) read_masked_defer_q <= 1'b1;
        else read_masked_stores_q <= read_masked_stores_q + 3'd1;
      end
    end
  end
`ifdef FORMAL
`ifdef READ_ANSWER_PROOF
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && active)
      c_answer_speculative_attached_service : cover (grant_attached_service && grant_prefetch_q);
`ifdef READ_ANSWER_COVER
  // Cover-only public-input driver: confirm a stream with three demand misses,
  // attach a fourth ordinary load to the speculative endpoint, and deliver its
  // GrantS so grant_attached_service and grant_prefetch_q coincide.
  logic [5:0] f_ans_cycle_q;
  logic f_ans_attach_sent_q;
  logic [MISSES-1:0] f_ans_grants_q, f_ans_releases_q;
  logic [MISSES-1:0][8:0] f_ans_d_q, f_ans_c_q;
  logic [MISSES-1:0][ADDR_WIDTH-1:0] f_ans_d_addr, f_ans_c_addr;
  logic f_ans_g_valid, f_ans_u_valid;
  coh_g_t f_ans_g;
  coh_u_t f_ans_u;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_ans_cover_pkts
    coh_d_t d;
    coh_c_t c;
    assign d = o_d[ep];
    assign c = o_c[ep];
    assign f_ans_d_q[ep] = d.q;
    assign f_ans_d_addr[ep] = d.addr;
    assign f_ans_c_q[ep] = c.q;
    assign f_ans_c_addr[ep] = c.addr;
  end
  wire f_ans_pf_ready = |(f_ans_grants_q & ld_prefetch_q);
  wire f_ans_attach_send = !f_ans_attach_sent_q && f_ans_pf_ready;
  always_comb begin
    f_ans_g_valid = 1'b0;
    f_ans_u_valid = 1'b0;
    f_ans_g = '0;
    f_ans_u = '0;
    for (int ep = MISSES - 1; ep >= 0; ep--) begin
      if (f_ans_grants_q[ep] && (!ld_prefetch_q[ep] || ld_pf_attached_q[ep])) begin
        f_ans_g_valid = 1'b1;
        f_ans_g.opcode = coherence_pkg::GrantS;
        f_ans_g.q = f_ans_d_q[ep];
        f_ans_g.tid = 6'(ep);
        f_ans_g.addr = f_ans_d_addr[ep];
      end
      if (f_ans_releases_q[ep]) begin
        f_ans_u_valid = 1'b1;
        f_ans_u.q = f_ans_c_q[ep];
        f_ans_u.tid = 6'(ep);
        f_ans_u.addr = f_ans_c_addr[ep];
      end
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_ans_cycle_q <= '0;
      f_ans_attach_sent_q <= 1'b0;
      f_ans_grants_q <= '0;
      f_ans_releases_q <= '0;
    end else begin
      if (f_ans_cycle_q != 6'd63) f_ans_cycle_q <= f_ans_cycle_q + 6'd1;
      if (f_ans_attach_send) f_ans_attach_sent_q <= 1'b1;
      for (int ep = 0; ep < MISSES; ep++) begin
        if (o_d_valid[ep] && i_d_ready[ep]) f_ans_grants_q[ep] <= 1'b1;
        if (i_g_valid && ep_g_ready[ep]) f_ans_grants_q[ep] <= 1'b0;
        if (o_c_valid[ep] && i_c_ready[ep]) f_ans_releases_q[ep] <= 1'b1;
        if (i_u_valid && ep_u_ready[ep]) f_ans_releases_q[ep] <= 1'b0;
      end
    end
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
    assume (i_write_mask == 0 && !i_write_atomic && !i_write_sc);
    assume (!i_p_valid && !i_wa_valid);
    assume (i_read_valid == (f_ans_cycle_q == 6'd4 || f_ans_cycle_q == 6'd5 ||
        f_ans_cycle_q == 6'd6 || f_ans_attach_send));
    assume (i_read_id == (f_ans_cycle_q == 6'd4 ? 3'd0 : f_ans_cycle_q == 6'd5 ? 3'd1 :
        f_ans_cycle_q == 6'd6 ? 3'd2 : 3'd3));
    assume (i_address == ADDR_WIDTH'(32'h80000000 + (f_ans_cycle_q == 6'd4 ? 0 :
        f_ans_cycle_q == 6'd5 ? 32 : f_ans_cycle_q == 6'd6 ? 64 : 96)));
    assume (i_read_kind == ReadLoad && i_read_size == 3 && i_read_tag == 0);
    assume (i_d_ready == '1 && i_c_ready == '1 && i_read_ready && i_r_ready && i_w_ready);
    assume (i_sc_result_ready && i_cut_admit_ready && i_cut_admit_clean && i_cut_inval_done);
    assume (i_g_valid == f_ans_g_valid && i_g == f_ans_g);
    assume (i_u_valid == f_ans_u_valid && i_u == f_ans_u);
  end
`endif
`endif
`ifdef FV040_PATH
  wire fv_rearm = active && pending_miss_q && !path_hit_conf_q[PathConfMsb] &&
      operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait) &&
      (shadow_now || shadow_q) && s3_valid_q && path_hit &&
      s3_slot_q == selected_read_q && o_read_valid && !i_read_ready;
  always_ff @(posedge i_clk) if (f_past_valid && !i_rst && !$past(i_rst)) begin
    c_fv040_rearm: cover (fv_rearm);
    if ($past(fv_rearm))
      p_fv040_buffer: assert ((&path_hit_conf_q) && s4_valid_q &&
          s4_slot_q == $past(s3_slot_q) && o_read_valid &&
          $stable({o_read_id,o_read_data,o_read_error}));
  end
`endif

`ifdef FV040_STREAM
  wire [EpSlots-1:0] fv_head = live & ep_store & store_grant_head_q;
  always_ff @(posedge i_clk) if (f_past_valid && !i_rst && !$past(i_rst) && active) begin
    c_fv040_borrow: cover (operation_q == StoreOp && store_acquire &&
        acq_ep_q != 0 && ep_request_valid[acq_ep_q] && ep_request_ready[acq_ep_q] &&
        (|wb_live));
    c_fv040_debt: cover ((&wb_live) && (|fv_head[EpSlots-1:1]) &&
        read_owed_q && read_demand_candidate && phase_q == Lookup);
    c_fv040_attach: cover (grant_attached_service && grant_prefetch_q &&
        o_read_valid && !i_read_ready);
  end
`endif

`ifdef FV040_SINGLE
  wire fv_fail = active && atomic_local_q && phase_q == LocalFail;
  wire fv_pop = store_pop && operation_q == StoreOp && tail_q && tail_checked_q &&
      !tail_wb_blocked_q && !(store_read_turn_q && read_waiting_q) &&
      !(store_twin_pending && store_count == 2) && !probe_valid_q && !o_r_valid &&
      !grant_valid && !store_acquired[store_next_index] && !gather_hold_next;
  wire fv_veto = fv_pop && i_p_valid && probe_in.opcode == coherence_pkg::ProbeInvalidate &&
      probe_in.addr[ADDR_WIDTH-1:5] == tail_addr[ADDR_WIDTH-1:5];
  wire fv_stop = fv_pop && !i_p_valid && i_fatal_stop && !o_fatal;
  wire fv_err = active && tail_q && grant_valid && grant_accept &&
      grant_is_store && grant_failure && !o_fatal;
  always_ff @(posedge i_clk) if (f_past_valid && !i_rst && !$past(i_rst)) begin
    c_fv040_fail: cover (fv_fail && o_sc_result_valid && !i_sc_result_ready);
    if (fv_fail) p_fv040_result: assert (o_sc_result_valid && !o_sc_success && !o_sc_error);
    if ($past(fv_fail && !i_sc_result_ready)) begin
      p_fv040_fail_hold: assert (atomic_local_q && phase_q == LocalFail &&
          o_sc_result_valid && !o_sc_success && !o_sc_error && !o_sc_write_pending);
      c_fv040_accept: cover (active && o_sc_result_valid && i_sc_result_ready);
    end
    if ($past(fv_fail && o_sc_result_valid && i_sc_result_ready))
      p_fv040_release: assert (phase_q == LocalRelease && !o_sc_result_valid);
    c_fv040_release: cover (active && phase_q == LocalRelease &&
        $past(fv_fail && o_sc_result_valid && i_sc_result_ready) &&
        $past(!i_rst && fv_fail && !i_sc_result_ready, 2));
    c_fv040_veto: cover (fv_veto);
    if (fv_veto) p_fv040_veto: assert (!store_continue);
    c_fv040_capture: cover ($past(fv_veto) && i_p == $past(i_p) && probe_capture);
    c_fv040_stop: cover (fv_stop);
    if (fv_stop) p_fv040_last: assert (store_continue);
    if ($past(fv_stop))
      p_fv040_stopped: assert (!active && phase_q == Lookup && operation_q == StoreOp &&
          !store_pop && !store_acquire);
    c_fv040_error: cover (fv_err);
    if ($past(fv_err))
      p_fv040_fatal: assert (o_fatal && o_fatal_addr == $past(grant.addr));
    c_fv040_snapshot: cover (active && o_r_valid && probe_snapshot &&
        reply_q.data_valid && !i_r_ready);
    c_fv040_cut: cover (active && cut_phase_q == CutAdmit &&
        $past(active && cut_phase_q == CutAdmit && !i_cut_admit_ready) &&
        i_cut_admit_ready && i_cut_admit_clean);
  end
`endif

`ifdef WINDOW_Q_PROOF
  always_ff @(posedge i_clk) p_window_q_reset : assume (f_past_valid || i_rst);
`endif
`ifdef GRANT_LINE_PROOF
`include "coherence_l1d_line_properties.svh"
`endif
`ifdef PATH_SLOTS_PROOF
  // Inductive invariants closing p_bounded_path_slots and
  // p_bounded_path_answer_once for all cycles over the array cutpoint,
  // assuming only the 31 lemmas proved by coh_l1d_local_multi_owned_prove.
  logic [7:0] f_ps_stages;
  logic f_ps_ep_valid;
  assign f_ps_stages = (s2_valid_q ? 8'd1 << s2_slot_q : 8'd0) |
      (s3_valid_q ? 8'd1 << s3_slot_q : 8'd0) |
      (s4_valid_q ? 8'd1 << s4_slot_q : 8'd0);
  always_comb begin
    f_ps_ep_valid = 1'b1;
    if (f_owner[0] && !done_q && !atomic_granted_q && (|f_ep_phase[0][4:1]) &&
        !(rd_valid_q[acquisition_read_q] && !rd_ready_q[acquisition_read_q]))
      f_ps_ep_valid = 1'b0;
    for (int ep = 1; ep < MISSES; ep++) begin
      if (f_owner[ep] && (|f_ep_phase[ep][3:1]) &&
          !(rd_valid_q[ld_read_q[ep]] && !rd_ready_q[ld_read_q[ep]]))
        f_ps_ep_valid = 1'b0;
    end
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      if (!active) p_ps_active_sticky : assert (i_fatal_stop || o_fatal);
      if (atomic_granted_q) p_ps_ag_atomic : assert (atomic_q);
      if (atomic_local_q) p_ps_local_excl : assert (!request_live && !ep_request_valid[0]);
      p_ps_ep_valid : assert (f_ps_ep_valid);
      if (fail_clear_q)
        p_ps_fail_owned : assert (rd_owned_q[fail_clear_slot_q] &&
            rd_valid_q[fail_clear_slot_q] && !rd_ready_q[fail_clear_slot_q]);
      if (path_req_q && !rd_owned_q[path_id_q]) begin
        p_ps_req_valid : assert (rd_valid_q[path_id_q] && !rd_ready_q[path_id_q] &&
            rd_kind_q[path_id_q] == ReadLoad && !rd_wait_q[path_id_q]);
        p_ps_req_distinct : assert (!f_ps_stages[path_id_q]);
        // A non-read lookup can retain a refused offer and sample its sector.
        // Only reads use the match, and Lookup refreshes it before LookupWait.
        if (operation_q == ReadOp) p_ps_req_merge : assert (!merge_sector_q[path_id_q]);
      end
      p_ps_not_owned : assert ((f_ps_stages & rd_owned_q) == '0);
      p_ps_not_wait : assert ((f_ps_stages & rd_wait_q) == '0);
      p_ps_not_merge : assert ((f_ps_stages & merge_sector_q) == '0);
      if (active && operation_q == ReadOp && (phase_q == Lookup || phase_q == LookupWait)) begin
        if (!(shadow_q && path_hit_q))
          p_ps_lu_not_req : assert (!(path_req_q && path_id_q == selected_read_q));
        if (phase_q == LookupWait && !(shadow_q && path_hit_q))
          p_ps_lw_not_s2 : assert (!(s2_valid_q && s2_slot_q == selected_read_q));
        if ((s2_valid_q && s2_slot_q == selected_read_q) || path_owned[selected_read_q])
          p_ps_shadow : assert (first_lookup ? shadow_now : shadow_q);
        if (s4_valid_q && s4_slot_q == selected_read_q)
          p_ps_s4_hit : assert (first_lookup ? shadow_now : (shadow_q && path_hit_q));
      end
      if (active && operation_q == ReadOp && (phase_q == LocalCheck || phase_q == Acquire)) begin
        p_ps_not_acq : assert (!f_ps_stages[selected_read_q] &&
            !(path_req_q && path_id_q == selected_read_q));
      end
      if (active && phase_q == LocalCheck && operation_q == ReadOp) begin
        p_ps_lcheck_kind : assert (selected_kind_q == ReadAMO &&
            !rd_owned_q[selected_read_q] && rd_kind_q[selected_read_q] == ReadAMO &&
            rd_valid_q[selected_read_q] && !rd_ready_q[selected_read_q]);
      end
      if (active && phase_q == LocalReadReady) begin
        p_ps_local_kind : assert (atomic_q && atomic_local_q && !atomic_sc_q &&
            !rd_owned_q[atomic_read_q] && rd_kind_q[atomic_read_q] == ReadAMO &&
            rd_valid_q[atomic_read_q] && !rd_ready_q[atomic_read_q]);
      end
      if (active && phase_q == LookupWait && operation_q == ReadOp &&
          !(shadow_q && path_hit_q)) begin
        p_ps_sel_kind : assert (selected_kind_q == rd_kind_q[selected_read_q]);
      end
      if (active && operation_q == GrantOp && phase_q != Idle) begin
        p_ps_grant_store : assert (grant_store_q == ep_store[grant_ep_q]);
      end
    end
  end
`endif
`endif

`ifdef L1D_REUSE_COVER
logic [2:0] owner_step68, id68;
always @(posedge i_clk) begin
  if (i_rst || !active) owner_step68 <= 0;
  else case (owner_step68)
    0: if ((&live[MISSES-1:0]) && $countones(rd_ep_owned) == MISSES &&
           rd_owned_q == rd_ep_owned && !ep_release[0]) begin
         id68 <= acquisition_read_q;
         owner_step68 <= 1;
       end
    1: if (ep_release[0] && acquisition_read_q == id68 && rd_owner_clear[id68])
         owner_step68 <= 2;
    2: if (!rd_owned_q[id68] && !rd_ep_owned[id68] &&
           i_read_valid && i_read_id == id68 && !rd_valid_q[id68])
         owner_step68 <= 3;
    3: if (rd_owner_set[id68] && acq_ep_q == 0) owner_step68 <= 4;
       else if (!rd_valid_q[id68] || rd_owner_set[id68]) owner_step68 <= 0;
    4: begin
         c_owner_reuse: cover (live[0] && acquisition_read_q == id68 &&
             rd_owned_q[id68] && rd_ep_owned[id68]);
         owner_step68 <= 0;
       end
    default: owner_step68 <= 0;
  endcase
end
`endif


`ifdef COH_MAINT_CROSS_PROD
  assign o_final_write = active && array_update_phase && update_ready &&
      operation_q == StoreOp && update_addr_q == 32'h80000000 && update_mask_q[1];
  assign o_store_byte = image_q[15:8];
`endif


`ifdef SNAPSHOT_EDGE
  assign o_store_write = active && array_update_phase && update_ready &&
      operation_q == StoreOp && update_addr_q == 32'h80000000 && update_mask_q[0];
`endif

`ifdef L1D_WIDE_READ_COVER
`include "coherence_l1d_wide_read.svh"
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  // A home AMO acquires as ReadOp with its own atomic state already set.
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !i_rst && active && phase_q == Acquire && acq_ep_q == '0 &&
        operation_q == ReadOp && selected_kind_q != ReadAMO)
      p_acquire_zero_read : assert (!atomic_q);
`endif
`endif
`ifdef WRITE_OVERLAP_PROOF
  // Give the dynamic select its packet width before $past samples it.
  coh_g_t f_tail_packet;
  assign f_tail_packet = ep_grant[next_grant_ep_q];
  // The write's reader may have answered and even been reallocated. Its
  // endpoint, generation, head and victim must stay with the old operation.
  always_ff @(posedge i_clk) if (f_past_valid && !i_rst) begin
    if ($past(i_rst)) begin
      p_tail_reset : assert (!next_lookup && !write_commit);
    end else begin
      if (active && phase_q == UpdateWait && operation_q != MaintOp) begin
        p_tail_token : assert (update_done ||
            $past(active && array_update_phase && update_ready && |update_mask_q));
        p_tail_owner : assert (retiring.op == operation_q &&
            retiring.ep == (operation_q == TwinOp ? twin_ep_q : grant_ep_q));
        if (retiring.pop) p_tail_head : assert (retiring.head == store_head_index);
        if (operation_q == GrantOp)
          p_tail_reader : assert (retiring.answered == grant_answered_q &&
              retiring.reader == fill_read_slot && retiring.store == selected_grant_store);
        p_tail_payload : assert ($stable({update_addr_q, way_q, state_q, image_q,
            update_mask_q, grant_q, reserved_wb_q}));
        p_tail_once : assert (!array_update_phase && (!store_pop || update_done) &&
            (!grant_install || update_done) && (!twin_install || update_done));
      end
      if (overlap_grant)
        p_tail_grant : assert (grant_valid && array_ready && !grant_is_store &&
            !grant_failure && grant_pick != '0 && !i_p_valid &&
            array_request_addr == grant.addr &&
            grant.addr[5+:SetBits] != update_addr_q[5+:SetBits]);
      if (overlap_read)
        p_tail_read_cancel : assert (!store_push && !store_twin_alloc &&
            !store_twin_pending && !rd_store_blocked[prepared_slot_q]);
      if (active && next_lookup) begin
        p_tail_handoff : assert (write_commit && $onehot({next_grant_q, next_store_q,
            next_read_q}) && lookup_addr_q[5+:SetBits] != update_addr_q[5+:SetBits]);
        if (!next_grant_q) p_tail_ready : assert (array_ready);
        if (next_grant_q)
          p_tail_generation : assert (f_tail_packet == $past(grant) &&
              !ep_install[next_grant_ep_q] && live[next_grant_ep_q]);
        if (next_read_q)
          p_tail_read_unblocked : assert (!$past(store_push) && !$past(store_twin_alloc) &&
              !$past(store_twin_pending) && !rd_store_blocked[selected_read_q]);
      end
      if ($past(next_lookup && active)) begin
        p_tail_started : assert (phase_q == LookupWait && !next_lookup);
        if ($past(next_grant_q))
          p_tail_selected : assert (operation_q == GrantOp && !grant_answered_q &&
              grant_ep_q == $past(next_grant_ep_q) && grant_q == $past(f_tail_packet));
      end
    end
  end
`ifdef WRITE_OVERLAP_TRACE
  // Mode 0: feed two independent loads to the real D endpoints, then return
  // both accepted requests back to back. Mode 1: return one set-0 load grant
  // while a set-1 load queues, then either let overlap_read launch or push a
  // set-1 store on the UpdateWait cycle to cancel it.
  (* anyconst *) logic f_tail_other, f_tail_cancel_mode;
  logic [5:0] f_tail_age = 0;
  logic [1:0] f_tail_seen = 0, f_tail_sent = 0;
  logic f_tail_rd2_sent = 0, f_tail_store_sent = 0;
  logic f_tail_read_eligible, f_tail_push_cancel;
  coh_d_t f_tail_d1, f_tail_d2;
  coh_g_t f_tail_g;
  assign f_tail_read_eligible = overlap_window && !grant_valid && !look_ready &&
      !(retiring.op == GrantOp && retiring.prefetch && store_read_turn_q) &&
      (retiring.pop ? (!tail_q || (store_read_turn_q && read_waiting_q)) : !store_head_ready) &&
      prepared_read_q && rd_kind_q[prepared_slot_q] == ReadLoad &&
      !rd_miss_q[prepared_slot_q] && !rd_wait_q[prepared_slot_q] &&
      !path_owned[prepared_slot_q] && !(s2_valid_q && s2_slot_q == prepared_slot_q) &&
      !(path_req_q && path_id_q == prepared_slot_q) &&
      prepared_read_addr_q[5+:SetBits] != update_addr_q[5+:SetBits];
  assign f_tail_push_cancel = f_tail_cancel_mode && f_tail_other &&
      f_tail_rd2_sent && !f_tail_store_sent && f_tail_read_eligible &&
      active && !atomic_q && !amo_waiting && store_launch_ready_q;
  always_comb begin
    f_tail_g = '0;
    f_tail_g.opcode = coherence_pkg::GrantS;
    f_tail_g.q = f_tail_sent == 0 ? f_tail_d1.q : f_tail_d2.q;
    f_tail_g.addr = f_tail_sent == 0 ? f_tail_d1.addr : f_tail_d2.addr;
    f_tail_g.tid = f_tail_sent == 0 ? 6'd11 : 6'd12;
    f_tail_g.data = {8{f_tail_g.addr}};
  end
  always_ff @(posedge i_clk) begin
    f_tail_age <= f_tail_age + 1'b1;
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_sc_valid && !i_sc_commit && !i_maint_valid);
    assume (!i_p_valid && !i_wa_valid && !i_u_valid && i_d_ready == '1 && !i_read_ready);
    assume (!i_write_atomic && !i_write_zero && !i_next_same);
    if (!f_tail_cancel_mode) begin
      assume (i_write_mask == 0);
      assume (i_read_valid == (f_tail_age == 4 || f_tail_age == 5));
      assume (i_address == (f_tail_age == 4 ? 32'h80000000 :
          (f_tail_other ? 32'h80001020 : 32'h80001000)));
      assume (i_read_kind == ReadLoad && i_read_id == 3'(f_tail_age == 5) &&
          i_read_size == 3 && i_read_tag == 0);
      assume (i_g_valid == (&f_tail_seen && f_tail_sent < 2) && i_g == f_tail_g && i_c_ready == 0);
    end else begin
      assume (i_write_mask == (f_tail_push_cancel ? 8'h01 : 8'h00));
      if (f_tail_age == 4) begin
        assume (i_read_valid && i_address == 32'h80000000 && i_read_id == 3'd0);
      end else if (f_tail_seen[0] && !f_tail_rd2_sent) begin
        assume (i_address == 32'h80000020 && i_read_id == 3'd1);
      end else begin
        assume (!i_read_valid && i_address == 32'h80000020 && i_read_id == 3'd1);
      end
      assume (i_read_kind == ReadLoad && i_read_size == 3 && i_read_tag == 0);
      assume (i_g_valid == (f_tail_seen[0] && f_tail_sent == 0) &&
          i_g == f_tail_g && i_c_ready == 0);
    end
    if (!i_rst) begin
      if (o_d_valid[1]) f_tail_d1 <= o_d[1];
      if (o_d_valid[2]) f_tail_d2 <= o_d[2];
      f_tail_seen <= f_tail_seen | o_d_valid[2:1];
      if (i_g_valid && o_g_ready) f_tail_sent <= f_tail_sent + 1'b1;
      if (f_tail_cancel_mode && f_tail_age > 4 && i_read_valid) f_tail_rd2_sent <= 1'b1;
      if (f_tail_push_cancel) f_tail_store_sent <= 1'b1;
      c_tail_concurrent : cover (!f_tail_cancel_mode && f_tail_other && grant_install &&
          next_grant_q && ep_install == 3'b010 && next_grant_ep_q == 2 && $past(overlap_grant));
      c_tail_conflict : cover (!f_tail_cancel_mode && !f_tail_other && overlap_window &&
          grant_valid && !array_ready && !grant_accept && !grant_install);
      c_tail_complete : cover (!f_tail_cancel_mode && f_tail_other && o_c_valid == 3'b110);
      c_tail_read_overlap : cover (f_tail_cancel_mode && !f_tail_other && active &&
          next_read_q && selected_read_q == 3'd1 && !rd_store_blocked[selected_read_q]);
      c_tail_read_cancel : cover (f_tail_cancel_mode && f_tail_other && active &&
          $past(f_tail_read_eligible && store_push && !overlap_read) &&
          !next_read_q && rd_store_blocked[$past(prepared_slot_q)]);
    end
  end
`endif
`endif
`ifdef FILTER_OVERLAP_PROOF
  `include "coherence_l1d_filter_overlap.svh"
`endif

  // Idle selects a read as the hit port samples tags. Lookup preselects
  // an endpoint for an S3 miss. Neither Lookup nor LookupWait can update
  // the array. Keep the owner until the array confirms it, without reissue.
  // Adjacent reads stay on the merge path. Check for earlier answers and
  // conflicts. A new store can veto the direct path alone.
`ifdef FROST_XILINX_PRIMS
  (* keep = "true" *)
`endif
  wire direct_ready, acquire_load, store_present;
  assign store_present = |i_write_mask;
  assign acquire_load = active && phase_q == Acquire && !load_acquire_block;
  assign load_request = acquire_load || direct_get;
  assign direct_eligible = Multi && first_lookup && s2_valid_q && s2_slot_q == selected_read_q &&
      s2_line_q == lookup_addr_q[ADDR_WIDTH-1:5] && load_ep_free && !load_block &&
      !pending_q && !store_push && !grant_retry_q && !i_p_valid && !i_sc_valid &&
      !maint_q && !i_maint_valid && !amo_waiting && rd_kind_q[selected_read_q] == ReadLoad &&
      !s3_valid_q && !s4_valid_q && !path_req_q;
  assign direct_shadow = direct_eligible && !i_read_valid;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      direct_shadow_q <= 1'b0;
      direct_sent_q <= 1'b0;
    end else begin
      direct_shadow_q <= active && direct_shadow && array_ready;
      if (active) direct_sent_q <= direct_get || (Multi && direct_sent_q && !array_valid);
    end
  end
  assign direct_ready = active && direct_shadow_q && !array_valid && !path_hit && !same_line &&
      !i_p_valid && !i_sc_valid && !i_maint_valid && !load_block;
  assign direct_get = direct_ready && !store_present;
`ifndef SYNTHESIS
  // Until the tag response, the early owner is the only endpoint whose
  // read can still be selected in LookupWait. Keep the allocation and the
  // sampled same-line comparison separate.
`ifdef READ_OWNER_PROOF
  assign f_direct_pending = !direct_sent_q || (f_owner[acq_ep_q] && |f_ep_phase[acq_ep_q][3:1]);
`endif
  assign f_direct_phase = (!(direct_shadow_q || direct_sent_q) ||
      (phase_q == LookupWait && operation_q == ReadOp &&
       shadow_q && !path_hit_q && selected_kind_q == ReadLoad &&
       acq_ep_q != '0 && int'(acq_ep_q) < MISSES)) &&
      (!direct_shadow_q || (s3_valid_q && s3_slot_q == selected_read_q &&
       s3_line_q == lookup_addr_q[ADDR_WIDTH-1:5] && !live[acq_ep_q] &&
       !pending_q && !grant_retry_q)) &&
      (!direct_sent_q || (live[acq_ep_q] &&
       ld_line_q[acq_ep_q] == lookup_addr_q[ADDR_WIDTH-1:5] &&
       ld_read_q[acq_ep_q] == selected_read_q && rd_owned_q[selected_read_q]));
`ifndef FORMAL
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst && active) begin
      p_direct_phase : assert (f_direct_phase);
      if (first_lookup)
        p_direct_choice : assert (acq_ep_next == (direct_shadow ? load_ep_index : acq_ep_q));
      if (direct_get)
        p_direct_admission : assert (s3_valid_q && !path_hit && !same_line &&
            !store_push && !i_p_valid && !i_sc_valid && !i_maint_valid &&
            ep_accept == (EpSlots'(1) << acq_ep_q));
      if (direct_sent_q)
        p_direct_absent : assert (array_valid && !array_hit && same_line && !(|ep_accept));
    end
  end
`endif
`endif
endmodule
