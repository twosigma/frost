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

// Independent completions pin their L2 ways through Release. A fill overlaps
// victim recalls. Detached dirty blocks own their addresses until B.
module coherence_home #(
    // Build this module's reset leaves (the reset-leaf block below); 0 keeps one reset net.
    parameter bit RESET_LEAVES = 1'b0,
    // With RESET_LEAVES: the leaves also set asynchronously while i_rst is high.
    parameter bit RESET_ASYNC_SET = 1'b0,
    parameter int unsigned ADDR_WIDTH = 32,
    parameter bit PERF_COUNTERS = 1'b0,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned CACHE_BYTES = 2 * 1024 * 1024,
    parameter int unsigned WAYS = 4,
    parameter int unsigned NUM_WB = 4,
    parameter int unsigned COMPLETIONS = coherence_pkg::completion_count(1),
    parameter int unsigned RESULTS = coherence_pkg::HomeResults,
    parameter int unsigned FILLS = 8,
    // Fills a prefetch leaves free for demand misses: a prefetch allocates a
    // fill only while more than PREFETCH_RESERVE fills are free.
    parameter int unsigned PREFETCH_RESERVE = FILLS / 4,
    // Completion slots kept for prefetch requests (coherence_home_completions
    // PREFETCH_SLOTS); zero shares every slot.
    parameter int unsigned PREFETCH_SLOTS = coherence_pkg::PrefetchIds,
    parameter bit ULTRA = 1'b1,
    // An engine lookup that needs data reads its set's ways beside the tag read
    // (coherence_home_array, UltraRAM only); 0 reads the hit row after the
    // decision.
    parameter bit PARALLEL_READ = 1'b1,
    // Select an unblocked non-prefetch demand into the idle work register on
    // admission and launch its tag lookup directly into an idle array.
    parameter bit FAST_TAG_LAUNCH = 1'b0,
    parameter int unsigned SIM_FAST_MAINT = 0,
    // i_d's wdata and mask fields arrive on the cycle after acceptance, one
    // cycle behind its header (coherence_home_completions D_DATA_LATE).
    parameter bit D_DATA_LATE = 1'b0,
    // A second D port admits a demand on the cycle its requester presents it,
    // on registered eligibility (coherence_home_completions FAST_D). It needs
    // D_DATA_LATE.
    parameter bit FAST_D = 1'b0,
    // RVY: lines carry one capability tag for each 16-byte granule. The
    // memory port then moves a line's tags beside its data. It must equal
    // coherence_pkg::Rvy, which sizes the channel payloads.
    parameter bit RVY = coherence_pkg::Rvy,
    // RVY: a data grant to a DMA requester (source 2) or to a hart's line
    // client (class 3) carries the line's tags. 0, the default and FROST's
    // setting, gives them tag 0, as for fetch and page-table walk grants,
    // which never carry a tag.
    parameter bit DMA_READ_TAGS = 1'b0,
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned WbBits = NUM_WB > 1 ? $clog2(NUM_WB) : 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_d_valid,
    output logic o_d_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_d,
    // The fast D port (FAST_D): o_fast_ready reads registers only, and a
    // request presented while it is set is admitted. Tie i_fast_valid low
    // without FAST_D.
    input logic i_fast_valid,
    output logic o_fast_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_fast_d,
    output logic o_p_valid,
    input logic i_p_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChPBits-1:0] o_p,
    input logic i_r_valid,
    output logic o_r_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChRBits-1:0] i_r,
    // Each key is {R transaction ID, R sector address} on this same edge.
    input logic [RESULTS-1:0][ADDR_WIDTH:0] i_r_key,
    input logic i_w_valid,
    output logic o_w_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChWBits-1:0] i_w,
    output logic o_wa_valid,
    input logic i_wa_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChWaBits-1:0] o_wa,
    output logic o_g_valid,
    input logic i_g_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] o_g,
    input logic i_c_valid,
    output logic o_c_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] i_c,
    output logic o_u_valid,
    input logic i_u_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChUBits-1:0] o_u,
    // Registered advice for loading new predictions. The previous cycle
    // had more than PREFETCH_RESERVE free fills and, in a multi-slot home,
    // at least two free write-back slots.
    output logic o_prefetch_room,
    // A registered copy of D acceptance: a strobe on the cycle after it, with
    // the accepted request's opcode, identity and address.
    output logic o_accepted,
    output logic [3:0] o_accepted_opcode,
    output logic [8:0] o_accepted_q,
    output logic [ADDR_WIDTH-1:0] o_accepted_addr,
    output logic o_mem_req_valid,
    input logic i_mem_req_ready,
    output logic o_mem_req_write,
    output logic [ADDR_WIDTH-1:0] o_mem_req_addr,
    output logic [8*LINE_BYTES-1:0] o_mem_req_data,
    output logic [LINE_BYTES-1:0] o_mem_req_mask,
    output logic [4:0] o_mem_req_id,
    input logic i_mem_resp_valid,
    input logic [4:0] i_mem_resp_id,
    input logic [8*LINE_BYTES-1:0] i_mem_resp_data,
    input logic i_mem_resp_error,
    // RVY: the tags of a line at the memory port, bit g for the granule at
    // bytes 16g to 16g+15 of the line. o_mem_req_ctag accompanies a
    // write-back (o_mem_req_valid with o_mem_req_write) and is stable with
    // the request's data until i_mem_req_ready; the clearing rule has been
    // applied above this port, so the tags are simply those of the written
    // line. i_mem_resp_ctag accompanies a fill's response (i_mem_resp_valid
    // for a read id) in its one cycle, and must be zero with
    // i_mem_resp_error and with a write's response.
    output logic [LINE_BYTES/16-1:0] o_mem_req_ctag,
    input logic [LINE_BYTES/16-1:0] i_mem_resp_ctag = '0,
    output cache_perf_pkg::cache_instance_perf_events_t o_perf_events,
    output cache_perf_pkg::cache_write_perf_events_t o_write_perf_events,
    output logic o_fatal,
    output logic [ADDR_WIDTH-1:0] o_fatal_addr
);
  // Reset leaves (RESET_LEAVES). With RESET_LEAVES each child below and this module's own registers take a
  // register of their own from i_rst, so every replica Vivado makes of a leaf drives loads of one child; a single
  // copy with max_fanout lets synthesis group its loads by netlist order across children placed far apart. With
  // cpu_top's RESET_NEXT, i_rst here runs one edge ahead of cpu_top's i_rst and every leaf equals cpu_top's i_rst;
  // without it, i_rst is cpu_top's registered copy and every consumer of the CPU reset sees the same depth, two
  // registers after cpu_top's i_rst. A child that builds its own leaves takes i_rst itself.
  localparam int unsigned RstLeafSelf = 0;
  localparam int unsigned RstLeafCompletions = 1;
  localparam int unsigned RstLeafService = RstLeafCompletions + 1;
  localparam int unsigned RstLeafTagArbiter = RstLeafService + RESULTS;
  localparam int unsigned RstLeafReadArbiter = RstLeafTagArbiter + 1;
  localparam int unsigned RstLeafUpdateArbiter = RstLeafReadArbiter + 1;
  localparam int unsigned RstLeafProbeArbiter = RstLeafUpdateArbiter + 1;
  localparam int unsigned RstLeafAckArbiter = RstLeafProbeArbiter + 1;
  localparam int unsigned RstLeafArray = RstLeafAckArbiter + 1;
  localparam int unsigned RstLeafCount = RstLeafArray + 1;
  logic [RstLeafCount-1:0] rst_leaf;
  if (RESET_LEAVES) begin : g_rst_leaves
    /* verilator lint_off PROCASSINIT */
    (* equivalent_register_removal = "no", shreg_extract = "no" *)
    logic [RstLeafCount-1:0] rst_leaf_q = '1;
    /* verilator lint_on PROCASSINIT */
    if (RESET_ASYNC_SET) begin : g_set
      // i_rst asserts without a clock edge (cpu_top RESET_ASYNC); the leaves follow it at once.
      /* verilator lint_off SYNCASYNCNET */
      always_ff @(posedge i_clk or posedge i_rst)
        if (i_rst) rst_leaf_q <= '1;
        else rst_leaf_q <= '0;
      /* verilator lint_on SYNCASYNCNET */
    end else begin : g_load
      always_ff @(posedge i_clk) rst_leaf_q <= {RstLeafCount{i_rst}};
    end
    assign rst_leaf = rst_leaf_q;
  end else begin : g_rst_direct
    // RESET_LEAVES off: every leaf is the reset itself, as before.
    assign rst_leaf = {RstLeafCount{i_rst}};
  end
  wire rst_self = rst_leaf[RstLeafSelf];
`ifndef SYNTHESIS
  // Registers power up arbitrary and the reset can reach this module a few
  // cycles after the first edge, so the simulation checks begin at the first
  // reset.
`ifdef FORMAL
  // Formal tasks start from a reset or from an induction state; the checks
  // apply in both.
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (rst_self) sim_reset_seen_q <= 1'b1;
`endif
`endif
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  if (RVY != coherence_pkg::Rvy) begin : gen_rvy_mismatch
    initial $fatal(1, "coherence_home: RVY must equal FROST_RVY");
  end
  localparam int unsigned OffsetBits = $clog2(LINE_BYTES);
  localparam int unsigned Sets = CACHE_BYTES / (LINE_BYTES * WAYS);
  localparam int unsigned SetBits = $clog2(Sets);
  `FROST_COHERENCE_L2_INDEX(ADDR_WIDTH, OffsetBits, SetBits, $clog2(WAYS))
  localparam int unsigned CompletionBits = COMPLETIONS > 1 ? $clog2(COMPLETIONS) : 1;
  localparam int unsigned ResultBits = RESULTS > 1 ? $clog2(RESULTS) : 1;
  // The completion table's result buffers: the engines' and the forward
  // buffer, index RESULTS.
  localparam int unsigned BufferBits = $clog2(RESULTS + 1);
  localparam int unsigned FillBits = FILLS > 1 ? $clog2(FILLS) : 1;
  localparam int unsigned Puts = 2;
  localparam int unsigned Clients = RESULTS + FILLS + Puts;
  localparam int unsigned TokenBits = $clog2(Clients);
  localparam int unsigned TagPacketBits = TokenBits + ADDR_WIDTH;
  localparam int unsigned ReadPacketBits = TagPacketBits + WayBits;
  // RVY: the tags of a line, one per 16-byte granule.
  localparam int unsigned LineTags = LINE_BYTES / 16;
  localparam int unsigned UpdatePacketBits = ReadPacketBits + 4 + 9 * LINE_BYTES +
      (coherence_pkg::Rvy ? LineTags : 0);
  localparam int unsigned TagBits = ADDR_WIDTH - SetBits - OffsetBits;
  localparam logic [5:0] FillTid = 6'(coherence_pkg::fill_base(1));
  localparam logic [5:0] PutTid = 6'(coherence_pkg::put_base(1, FILLS));
  typedef struct packed {
    logic [TokenBits-1:0]  token;
    logic [ADDR_WIDTH-1:0] addr;
  } tag_packet_t;
  typedef struct packed {
    logic [TokenBits-1:0] token;
    logic [WayBits-1:0] way;
    logic [ADDR_WIDTH-1:0] addr;
  } read_packet_t;
  typedef struct packed {
    logic [TokenBits-1:0] token;
    logic [WayBits-1:0] way;
    logic [ADDR_WIDTH-1:0] addr;
    logic tag_write;
    logic [1:0] state;
    logic has_data;  // |mask, formed before the update arbiter registers it
    logic [LINE_BYTES-1:0] mask;
    logic [8*LINE_BYTES-1:0] data;
    // RVY: the line's tags; the array writes a granule's tag exactly when
    // mask writes a byte of it.
    `FROST_COH_RVY_ONLY(logic [LINE_BYTES/16-1:0] ctag;)
  } update_packet_t;
  typedef enum logic [3:0] {
    FillFree,
    FillRecall,
    FillDetach,
    FillInvalidate,
    FillInvalidateWait,
    FillMemory,
    FillInstall,
    FillInstallWait,
    FillReady,
    FillFatal,
    // A Zicbom request's fill (fill_cmo_q): FillCmo waits for its line's
    // write to memory to receive B, FillCmoGrant offers the GrantAck forward
    // and frees the fill when the completion table accepts it.
    FillCmo,
    FillCmoGrant
  } fill_phase_t;
  typedef enum logic [2:0] {
    RecallOffer,
    RecallWait,
    RecallAck,
    RecallDone
  } recall_phase_t;
  typedef enum logic [2:0] {
    PutFree,
    PutLookup,
    PutDecision,
    PutUpdate,
    PutUpdateWait,
    PutAck,
    PutFatal
  } put_phase_t;
  // The fill phase keeps its next-state logic on the D input; mapping part
  // of it onto the flops' reset pin lengthened the tag-to-phase path.
  (* extract_reset = "no" *) fill_phase_t fill_phase_q[FILLS];
  // Registered phase flags for the tag decision. They change only where their
  // decoded phase value changes, so the decision reads one flop per owner and
  // the flags' inputs stay shallow.
  logic [FILLS-1:0] fill_live_q, fill_blocking_q;
  logic [Puts-1:0] put_busy_q;
  recall_phase_t recall_phase_q[FILLS];
  // Keep phase holds in the data input, so the transition-event reduction
  // does not also become a clock-enable path.
  (* extract_enable = "no" *) put_phase_t put_phase_q[Puts];
  (* max_fanout = 64 *) logic run;
  logic fatal_event, work_valid, work_error;
  logic [ADDR_WIDTH-1:0] work_addr_out;
  logic work_prefetch, work_cmo, work_no_spec;
  logic array_init_done, direct_tag_valid, direct_ready, direct_not_ready;
  logic array_req_valid, array_req_spec;
  logic [ADDR_WIDTH-1:0] array_req_addr;
  logic [ TokenBits-1:0] array_req_token;
`ifndef SYNTHESIS
  logic f_array_busy_q, f_other_tag_valid, f_direct_array_ready;
  logic put_busy;
`endif
  coh_d_t work, engine_work;
  logic work_repinned;
  logic [5:0] work_tid;
  logic [ResultBits-1:0] work_buffer;
  logic [BufferBits-1:0] image_index;
  logic [RESULTS:0] image_select;
  logic [255:0] image_data;
  logic [COMPLETIONS-1:0] waiting, park, wake, wake_error;
  logic [COMPLETIONS-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] waiting_request;
  logic [COMPLETIONS-1:0][ADDR_WIDTH-1:0] waiting_addr;
  logic [COMPLETIONS-1:0][3:0] waiting_opcode;
  logic retry_valid, retry_park, pin_valid;
  logic [5:0] decision_tid;
  logic [WAYS-1:0] completion_exclude, array_exclude;
  logic [WAYS-1:0] streaming_exclude;
  (* keep = "true" *) logic [WAYS-1:0] owner_exclude;
  logic put_issued;
  coh_w_t incoming_put, selected_put_q;
  logic put_selected_q, put_key_match, put_blocked;
  coh_r_t reply;
  logic [RESULTS-1:0] engine_idle, engine_lookup_pending, engine_lookup, engine_work_target;
  logic [RESULTS-1:0] engine_read;
  logic [RESULTS-1:0] engine_r_ready;
  logic [RESULTS-1:0] engine_update;
  logic [RESULTS-1:0] engine_result, engine_result_ready, engine_fatal;
  logic [RESULTS-1:0][ADDR_WIDTH-1:0] engine_addr, engine_lookup_addr;
  logic [RESULTS-1:0][5:0] engine_tid;
  logic [RESULTS-1:0][3:0] engine_opcode;
  logic [RESULTS-1:0] engine_maintenance, engine_counted_q;
  logic [RESULTS-1:0] engine_non_alloc;
  logic work_counted;
  logic [RESULTS-1:0][WayBits-1:0] engine_way;
  logic [RESULTS-1:0][255:0] engine_image;
  logic [RESULTS-1:0][ADDR_WIDTH+coherence_pkg::ChGBits-1:0] engine_result_payload;
  logic [RESULTS-1:0][LINE_BYTES-1:0] engine_update_mask;
  logic [RESULTS-1:0][8*LINE_BYTES-1:0] engine_update_data;
  logic [Clients-1:0] tag_valid, tag_ready, read_valid, read_ready;
  // The tag arbiter's held selection.
  logic [Clients-1:0] tag_selected;
  logic [Clients-1:0] update_valid, update_ready, probe_valid, probe_ready;
  // The update arbiter's selected client, whose acceptance waits only on the
  // array's readiness.
  logic [Clients-1:0] update_selected;
  logic [Clients-1:0] ack_valid, ack_ready;
  logic [Clients-1:0][TagPacketBits-1:0] tag_payload;
  logic [Clients-1:0][ReadPacketBits-1:0] read_payload;
  logic [Clients-1:0][UpdatePacketBits-1:0] update_payload;
  logic [Clients-1:0][ADDR_WIDTH+coherence_pkg::ChPBits-1:0] probe_payload;
  logic [Clients-1:0][ADDR_WIDTH+coherence_pkg::ChWaBits-1:0] ack_payload;
  tag_packet_t tag_request;
  read_packet_t row_request;
  update_packet_t update_request;
  logic tag_request_valid, tag_request_ready, row_request_valid, row_request_ready;
  logic update_request_valid, update_request_ready;
  logic probe_out_valid, ack_out_valid, result_valid, result_ready;
  logic [RESULTS-1:0] result_selected, result_match;
  logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] result_bits;
  logic result_take;
  logic [ADDR_WIDTH+29:0] probe_out;
  logic [ADDR_WIDTH+10:0] ack_out;
  coh_g_t result;
  logic array_response, array_hit, array_available, array_claim;
  // Parallel reads: an engine lookup that needs data asks for one
  // (lookup_spec / array_req_spec), the response reports it in flight
  // (array_spec), and the engine whose resident decision needs data takes it
  // (engine_take_spec).
  logic lookup_spec, array_spec;
  logic [RESULTS-1:0] engine_take_spec;
  logic [TokenBits-1:0] array_token, array_data_token, array_updated_token, array_query_token;
  logic [(1 << TokenBits)-1:0] array_token_onehot;
  logic [ADDR_WIDTH-1:0] array_query, array_addr;
  logic [WayBits-1:0] array_way;
  logic [WAYS-1:0][TagBits-1:0] array_tags;
  logic [ADDR_WIDTH-1:0] held_put_next, work_addr;
  logic [NUM_WB-1:0] wb_block_q, wb_set_q;
  (* keep = "true" *) logic [NUM_WB-1:0] wb_blocks, wb_victims;
  logic [NUM_WB-1:0][WAYS-1:0] wb_tag_q;
  logic [FILLS-1:0] fill_block_q, fill_old_block_q, fill_set_q;
  (* keep = "true" *) logic [FILLS-1:0] fill_blocks, fill_victims;
  logic [Puts-1:0] put_sector_q, put_set_q, put_accepted_q;
  (* keep = "true" *) logic [Puts-1:0] put_blocks, put_victims;
  logic [Puts-1:0][WAYS-1:0] put_tag_q;
  logic held_put_sector_q, held_put_set_q;
  logic [WAYS-1:0] held_put_tag_q;
  logic [RESULTS-1:0] engine_set_q, engine_accepted_q;
  (* keep = "true" *) logic [RESULTS-1:0] engine_victims;
  logic [RESULTS-1:0][WAYS-1:0] engine_tag_q;
  logic work_set_q;
  logic [WAYS-1:0] work_tag_q;
  logic put_query_q, put_victim_q, put_owner_q, fill_allocated_q, victim_allocated_q;
  logic [1:0] array_state;
  logic array_data_valid, array_updated;
  // The array's data valid for each token, registered (o_read_valid_onehot):
  // an engine's data valid is one flop.
  logic [(1<<TokenBits)-1:0] array_data_valid_onehot;
  logic [8*LINE_BYTES-1:0] array_data;
  // RVY tag state, unused without RVY: the row's tags, each engine's update
  // tags and image sector tags, the grant image's tags, each fill's image
  // tags, the forward buffer's tags, each write-back slot's tags and the
  // memory request's tags.
  logic [LineTags-1:0] array_ctag;
  logic [RESULTS-1:0][LineTags-1:0] engine_update_ctag;
  logic [RESULTS-1:0][1:0] engine_image_ctag;
  logic [1:0] image_ctag, forward_ctag, forward_ctag_q;
  logic [FILLS-1:0][LineTags-1:0] fill_ctag_q;
  logic [NUM_WB-1:0][LineTags-1:0] wb_ctag_q, wb_held_ctag_q;
  logic [1:0] wb_reply_ctag_q;
  logic [LineTags-1:0] memory_ctag_out;
  logic decision_engine, decision_put;
  (* keep = "true" *) logic decision_blocked, victim_blocked;
  logic hit_pre, decision_hit, decision_join, decision_retry;
  (* keep = "true" *) logic decision_fill;
  logic [FillBits-1:0] fill_free_index;
  logic [FILLS-1:0] join_fill;
  logic decision_reader;
  logic fill_free, wb_free;
  logic [WbBits-1:0] wb_free_index;
  logic [ADDR_WIDTH-1:0] decision_addr;
  logic [3:0] decision_opcode;
  logic [FILLS-1:0][ADDR_WIDTH-1:0] fill_addr_q, fill_old_addr_q;
  logic [FILLS-1:0][WayBits-1:0] fill_way_q;
  logic [FILLS-1:0][WbBits-1:0] fill_wb_q;
  // A zero allocation clears the image as data; it is not a reset event.
  (* extract_reset = "no" *) logic [FILLS-1:0][8*LINE_BYTES-1:0] fill_image_q;
  // A zero fill clears its image on the edge after its allocation, from
  // zero_clear_q, so the allocation decision reaches one flop per fill
  // rather than the image's 8 * LINE_BYTES next states; no reader looks at
  // the image in that cycle (see the assertions).
  logic [FILLS-1:0] zero_clear_q;
  logic [FILLS-1:0] fill_victim_q, fill_sent_q, fill_error_q;
  // Keep allocation's functional clear in the data path, separate from reset.
  (* extract_reset = "no" *)logic [FILLS-1:0] fill_done_q;
  // A successful fill has woken its waiters. Set on the first FillInstallWait
  // cycle and cleared on allocation.
  logic [FILLS-1:0] fill_woken_q;
  logic [FILLS-1:0] fill_read_sent_q, fill_read_done_q, fill_sector_q;
  logic [FILLS-1:0] fill_dirty_q, fill_r_ready, fill_prefetch_q;
  // Prefetch decisions. The tag port serves one lookup at a time, so flags
  // captured with a lookup's token when the port accepts it belong to the
  // decision in progress: lookup_prefetch_q, the lookup is a prefetch's;
  // lookup_fill_q, that prefetch may allocate a fill (no non-prefetch
  // request for its block was live before its dispatch). Only decisions
  // allocate fills and write-back slots, and none falls between a lookup's
  // acceptance and its response, so the room flags registered from the
  // live flags are exact at the decision but for slots freed meanwhile.
  logic lookup_prefetch_q, lookup_fill_q, prefetch_fill_q, prefetch_room_q, wb_two_free_q;
  logic [RESULTS-1:0] engine_prefetch_q, engine_no_spec_q, engine_nofill_q;
  // Zicbom (cbo.clean, cbo.flush, cbo.inval on one line; see the cache
  // README, Zicbom write-back). lookup_cmo_q: the lookup in progress is a
  // CMO's, captured with its token as lookup_prefetch_q is. A CMO never takes
  // the hit path: hit or miss, its decision allocates a fill control aimed at
  // its own line (fill_cmo_q), which recalls every L1D sector of the line
  // (ProbeRead to clean, ProbeInvalidate to flush or invalidate), reads a
  // resident row into a write-back slot, freezes the slot for a dirty line
  // (clean, flush), invalidates a resident tag, waits for the slot's B and
  // then forwards GrantAck to the parked request. This is the home's per-line
  // maintenance operation type; fill_cmo_hit_q records a resident line,
  // fill_cmo_clean_q and fill_cmo_inval_q the kind, and fill_cmo_wb_q a
  // write of the line to memory awaiting B.
  logic lookup_cmo_q;
  logic [RESULTS-1:0] engine_cmo_q;
  logic [FILLS-1:0] fill_cmo_q, fill_cmo_hit_q, fill_cmo_clean_q, fill_cmo_inval_q, fill_cmo_wb_q;
  logic work_nofill, array_two_available;
  logic [FILLS-1:0][LINE_BYTES/32-1:0] fill_dirty_sectors_q;
  logic [COMPLETIONS-1:0] fill_seats_q[FILLS], fill_add_seats[FILLS];
  // A reading decision can join a fill: join_live (the decision's late part:
  // a running array response for a reader) and join_ready[fill] (the fill's
  // registered part). The seats a fill takes are formed for both values of
  // join_live, fill_add_live and fill_add_idle, and join_live selects last.
  (* keep = "true" *) logic join_live;
  logic [FILLS-1:0] join_ready;
  logic [COMPLETIONS-1:0] fill_add_live[FILLS], fill_add_idle[FILLS];
  logic [COMPLETIONS-1:0] fill_eligible[FILLS];
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
  // The seats each fill takes in the reference form: one selection given
  // whether the fill joins.
  logic [COMPLETIONS-1:0] f_add_reference[FILLS];
`endif
  logic [1:0] fill_seat_count_q[FILLS], fill_add_count[FILLS];
  // fill_primary_q[fill] holds the seat of the request that allocated the
  // fill. GetS, LoadReserved and GetM may receive their sector when the
  // install begins. A Zicbom primary receives GrantAck after its recall and
  // any write response. fill_primary_upper_q selects its sector on 64-byte
  // lines. fill_forward_q marks a primary ready to offer its grant.
  logic [COMPLETIONS-1:0] fill_primary_q[FILLS];
  logic [FILLS-1:0] fill_primary_upper_q, fill_forward_q;
  // The primary's G without data, recorded at allocation: its q, its tid
  // and whether it is a GetM, so a forward reads only fill registers.
  logic [8:0] fill_primary_ident_q[FILLS];
  logic [5:0] fill_primary_tid_q[FILLS];
  logic [FILLS-1:0] fill_primary_getm_q;
  // A zero fill serves a GetMZero miss: it starts with its memory read done
  // and its image clears on the next edge, so it reads no memory, and it installs Modified, since
  // only the L2 holds the zeros of the sector its primary does not own.
  logic [FILLS-1:0] fill_zero_q, fill_zero_alloc;
  // The forward on offer: a fill that may forward, its primary's slot, its
  // way and the sector. forward_data_q holds the accepted forward's sector
  // until the forward buffer's G.
  logic forward_valid, forward_ready, forward_accept;
  logic [FILLS-1:0] forward_pick, forward_pick_q, forward_later_q;
  // A fill entering FillInstall or FillCmoGrant with a primary may forward
  // from the next cycle. Both uses of this signal require the home to run.
  logic [FILLS-1:0] fill_forward_set;
  // fill_forward_set split by its late term: forward_install_done[fill]
  // marks a completed read entering FillInstall or a CMO entering
  // FillCmoGrant. forward_install_candidate[fill] may enter FillInstall on
  // this cycle's successful memory response. At most one fill is a candidate.
  logic [FILLS-1:0] forward_install_done, forward_install_candidate;
  logic forward_response_good;
  logic [COMPLETIONS-1:0] forward_slots;
  logic [WayBits-1:0] forward_way;
  coh_g_t forward_result;
  logic [255:0] forward_data, forward_data_q;
  logic [FILLS-1:0] fill_wake;
  logic [FILLS-1:0][ADDR_WIDTH+coherence_pkg::ChPBits-1:0] fill_probe;
  // Held packets are stored as plain vectors and read through typed views.
  logic [ADDR_WIDTH+coherence_pkg::ChWaBits-1:0] fill_ack_q[FILLS];
  logic [NUM_WB-1:0] wb_valid_q, wb_frozen_q, wb_sent_q;
  logic [ADDR_WIDTH-1:0] wb_addr_q[NUM_WB];
  // The latest reply and its destination complete the current image.
  // A frozen slot has no pending reply, so memory reads the held copy.
  logic [255:0] wb_reply_q;
  logic wb_reply_run_q;
  logic [NUM_WB-1:0][LINE_BYTES/32-1:0] wb_take_reply_q;
  logic [8*LINE_BYTES-1:0] wb_held_q[NUM_WB];
  logic [8*LINE_BYTES-1:0] wb_data_q[NUM_WB];
  logic [ADDR_WIDTH+coherence_pkg::ChWBits-1:0] put_q[Puts];
  logic [Puts-1:0] put_maintenance;
  logic [Puts-1:0][ADDR_WIDTH-1:0] put_addr;
  logic [Puts-1:0][WayBits-1:0] put_way_q;
  logic [FILLS+NUM_WB-1:0] memory_valid, memory_ready;
  localparam int unsigned MemoryBits = 1 + ADDR_WIDTH + 8 * LINE_BYTES + 5;
  logic [FILLS+NUM_WB-1:0][MemoryBits-1:0] memory_payload;
  logic memory_out_valid;
  logic [MemoryBits-1:0] memory_out;
`ifdef HOME_CAPTURE_LOCAL_PROOF
  logic f_capture_reset_seen_q = 1'b0;
  logic [FILLS-1:0] f_capture_install, f_capture_invalidate;
  logic [FILLS-1:0] f_capture_decode_install, f_capture_decode_invalidate;
`endif
  logic perf_lookup, perf_maintenance;
  logic [FILLS-1:0] fill_write_q, filling, write_filling;
  localparam int unsigned MemorySources = FILLS + NUM_WB;
  localparam int unsigned MemorySelectBits = $clog2(MemorySources);
  logic [MemorySelectBits-1:0] memory_next_q, memory_pick, memory_first;
  logic memory_found, memory_after;
`ifdef COHERENCE_HOME_CONTROL
  logic [(1<<TokenBits)-1:0] f_tag_owner, f_read_owner, f_update_owner;
  logic [(1<<TokenBits)-1:0][ADDR_WIDTH-1:0] f_tag_address;
  logic [RESULTS-1:0] f_engine_unpinned;
  logic [RESULTS-1:0] f_engine_pinned, f_engine_initial_error, f_engine_done;
  logic f_local_fatal, f_query_held;
  logic [COMPLETIONS-1:0] f_fill_waiting, f_fill_seated, f_fill_primary;
  always_comb begin
    f_fill_waiting = '0;
    f_fill_seated  = '0;
    f_fill_primary = '0;
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree) f_fill_primary |= fill_primary_q[fill];
    f_local_fatal = |engine_fatal;
    f_tag_address = '0;
    for (int engine = 0; engine < RESULTS; engine++) f_tag_address[engine] = engine_addr[engine];
    for (int put = 0; put < Puts; put++) f_tag_address[RESULTS+FILLS+put] = put_addr[put];
    for (int fill = 0; fill < FILLS; fill++) f_local_fatal |= fill_phase_q[fill] == FillFatal;
    for (int put = 0; put < Puts; put++) f_local_fatal |= put_phase_q[put] == PutFatal;
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillReady &&
        !(fill_phase_q[fill] == FillInstallWait && fill_woken_q[fill]))
      f_fill_waiting |= fill_seats_q[fill];
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree) f_fill_seated |= fill_seats_q[fill];
  end
  for (genvar client = Clients; client < (1 << TokenBits); client++) begin : gen_unused_owner
    assign f_tag_owner[client] = 1'b0;
    assign f_read_owner[client] = 1'b0;
    assign f_update_owner[client] = 1'b0;
  end
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_fill_owner
    assign f_tag_owner[RESULTS+fill] = 1'b0;
    assign f_read_owner[RESULTS+fill] =
        (fill_phase_q[fill] == FillRecall || fill_phase_q[fill] == FillFatal) &&
        fill_read_sent_q[fill] && !fill_read_done_q[fill];
    assign f_update_owner[RESULTS+fill] =
        fill_phase_q[fill] == FillInvalidateWait || fill_phase_q[fill] == FillInstallWait;
  end
  for (genvar put = 0; put < Puts; put++) begin : gen_put_owner
    assign f_tag_owner[RESULTS+FILLS+put] = put_phase_q[put] == PutDecision;
    assign f_read_owner[RESULTS+FILLS+put] = 1'b0;
    assign f_update_owner[RESULTS+FILLS+put] = put_phase_q[put] == PutUpdateWait;
  end
`endif

  function automatic logic [ADDR_WIDTH-1:0] request_addr(input coh_d_t packet);
    request_addr = packet.addr;
  endfunction
  function automatic logic [3:0] request_opcode(input coh_d_t packet);
    request_opcode = packet.opcode;
  endfunction
  function automatic logic [8:0] request_q(input coh_d_t packet);
    request_q = packet.q;
  endfunction
  for (genvar slot = 0; slot < COMPLETIONS; slot++) begin : gen_waiter_fields
    assign waiting_addr[slot]   = request_addr(waiting_request[slot]);
    assign waiting_opcode[slot] = request_opcode(waiting_request[slot]);
  end
  function automatic logic same_block(input logic [ADDR_WIDTH-1:0] a,
                                      input logic [ADDR_WIDTH-1:0] b);
    same_block = a[ADDR_WIDTH-1:OffsetBits] == b[ADDR_WIDTH-1:OffsetBits];
  endfunction
  function automatic logic same_sector(input logic [ADDR_WIDTH-1:0] a,
                                       input logic [ADDR_WIDTH-1:0] b);
    same_sector = a[ADDR_WIDTH-1:5] == b[ADDR_WIDTH-1:5];
  endfunction
  function automatic logic same_set(input logic [ADDR_WIDTH-1:0] a, input logic [ADDR_WIDTH-1:0] b);
    same_set = l2_set(a) == l2_set(b);
  endfunction
  function automatic logic [TagBits-1:0] block_tag(input logic [ADDR_WIDTH-1:0] addr);
    block_tag = addr[ADDR_WIDTH-1:OffsetBits+SetBits];
  endfunction
  function automatic logic read_waiter(input logic [3:0] opcode);
    read_waiter = opcode == coherence_pkg::GetS || opcode == coherence_pkg::LoadReserved ||
        opcode == coherence_pkg::ReadOnceIF || opcode == coherence_pkg::ReadOncePTW ||
        opcode == coherence_pkg::DMARead;
  endfunction
  function automatic logic no_spec_opcode(input logic [3:0] opcode);
    no_spec_opcode = opcode == coherence_pkg::Prefetch || opcode == coherence_pkg::DMAWrite ||
        coherence_pkg::is_cmo(opcode);
  endfunction
  // Reset clears the home at its flops. A stop reaches internal work and
  // outputs through this flop, so no selection or payload path starts at the
  // fatal logic. A home failure stops the home on the edge that sets o_fatal.
  // The fatal stop input stays set until reset and takes effect on the cycle
  // after it rises.
  always_comb begin
    fatal_event = work_valid && work_error && coherence_pkg::is_getm(work.opcode);
    if (i_mem_resp_valid && i_mem_resp_id[4] && i_mem_resp_error) fatal_event = 1'b1;
    for (int engine = 0; engine < RESULTS; engine++) if (engine_fatal[engine]) fatal_event = 1'b1;
    for (int put = 0; put < Puts; put++) if (put_phase_q[put] == PutFatal) fatal_event = 1'b1;
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] == FillFatal) fatal_event = 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (rst_self) run <= 1'b1;
    else run <= !i_fatal_stop && !o_fatal && !fatal_event;
  end
  assign incoming_put = i_w;
  assign reply = i_r;
`ifndef SYNTHESIS
`ifndef FORMAL
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !rst_self && i_r_valid)
      p_engine_keys : assert (i_r_key == {RESULTS{reply.tid, reply.addr[ADDR_WIDTH-1:5]}});
  end
`endif
`endif
  always_comb begin
    image_data = {256{image_select[RESULTS]}} & forward_data_q;
    for (int engine = 0; engine < RESULTS; engine++)
    image_data |= {256{image_select[engine]}} & engine_image[engine];
  end
  if (RVY) begin : gen_image_ctag
    // Loop index in the named block (no unnamed scope): the build without RVY
    // keeps its scope numbering.
    always_comb begin : image_ctag_select
      int engine;
      image_ctag = {2{image_select[RESULTS]}} & forward_ctag_q;
      for (engine = 0; engine < RESULTS; engine++)
      image_ctag |= {2{image_select[engine]}} & engine_image_ctag[engine];
    end
  end else begin : gen_no_image_ctag
    assign image_ctag = '0;
  end
  coherence_home_completions #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .LINE_BYTES(LINE_BYTES),
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(WAYS),
      .SLOTS(COMPLETIONS),
      .RESULT_SLOTS(RESULTS),
      .PREFETCH_SLOTS(PREFETCH_SLOTS),
      .FAST_TAG_LAUNCH(FAST_TAG_LAUNCH),
      .D_DATA_LATE(D_DATA_LATE),
      .FAST_D(FAST_D),
      .RESULT_BY_ENGINE(1'b1),
      .DMA_READ_TAGS(DMA_READ_TAGS)
  ) completions (
      .i_clk,
      .i_rst(rst_leaf[RstLeafCompletions]),
      .i_fatal_stop(!run),
      .i_d_valid,
      .o_d_ready,
      .i_d,
      .i_fast_valid,
      .o_fast_ready,
      .i_fast_d,
      .o_work_valid(work_valid),
      .i_work_ready(run),
      .o_work(work),
      .o_work_tid(work_tid),
      .o_work_buffer(work_buffer),
      .o_work_error(work_error),
      .o_work_counted(work_counted),
      .o_work_repinned(work_repinned),
      .o_work_nofill(work_nofill),
      .o_work_addr(work_addr_out),
      .o_work_prefetch(work_prefetch),
      .o_work_cmo(work_cmo),
      .o_work_no_spec(work_no_spec),
      .o_accepted,
      .o_accepted_opcode,
      .o_accepted_q,
      .o_accepted_addr,
      .i_count_valid(run && array_response && decision_engine),
      .i_count_tid(decision_tid),
      .o_waiting(waiting),
      .o_waiting_request(waiting_request),
      .i_park(park),
      .i_wake(wake),
      .i_wake_error(wake_error),
      .i_retry_park(retry_park),
      .o_image_index(image_index),
      .o_image_select(image_select),
      .i_image_data(image_data),
      .i_image_ctag(image_ctag),
      .i_forward_valid(forward_valid),
      .o_forward_ready(forward_ready),
      .i_forward_slots(forward_slots),
      .i_forward_way(forward_way),
      .i_forward(forward_result),
      .i_retry_valid(retry_valid),
      .i_retry_tid(decision_tid),
      .i_pin_valid(pin_valid),
      .i_pin_tid(decision_tid),
      .i_pin_way(array_way),
      .i_query_addr(array_query),
      .o_exclude(completion_exclude),
      .i_next_put_addr(held_put_next),
`ifndef SYNTHESIS
      .o_put_busy(put_busy),
`else
      .o_put_busy(),
`endif
      .o_put_issued(put_issued),
      .i_result_valid(result_valid && run),
      .o_result_ready(result_ready),
      .o_result_match(result_match),
      .i_result_take(result_take),
      .i_result(result),
      .i_engine_offer(engine_result),
      .i_result_select(result_selected),
      .i_engine_result(engine_result_payload),
      .o_g_valid,
      .i_g_ready,
      .o_g,
      .i_c_valid,
      .o_c_ready,
      .i_c,
      .o_u_valid,
      .i_u_ready,
`ifdef COHERENCE_HOME_CONTROL
      .i_fill_waiting(f_fill_waiting),
      .i_fill_seated(f_fill_seated),
      .i_fill_primary(f_fill_primary),
      // An engine whose result was accepted spends one more cycle in Result
      // (o_result_done), and a stop can hold it there while its slot takes
      // its G. It has finished and owns nothing, so it is not busy here.
      .i_engine_busy(~engine_idle & ~f_engine_done),
      .i_engine_unpinned(f_engine_unpinned),
      .i_engine_pinned(f_engine_pinned),
      .i_engine_initial_error(f_engine_initial_error),
      .i_engine_tid(engine_tid),
      .i_engine_addr(engine_addr),
      .i_query_held(f_query_held),
      .i_f_engine_offer(engine_result),
      .i_f_engine_result(engine_result_payload),
`endif
      .o_u
  );

  // Sample the placement policy at dispatch, before tag selection. A new
  // way-zero hit in the set after a failed lookup lets the retry use normal
  // replacement. All completion, fill and put exclusions still apply.
  always_comb begin
    engine_work = work;
    engine_work.non_alloc = work.non_alloc && !work_repinned;
  end
  for (genvar engine = 0; engine < RESULTS; engine++) begin : gen_engine
    logic engine_lookup_ready;
    // Only the resident engines use the local copies. Fill recalls and
    // write-back continue to match the shared packet.
    coh_r_t engine_reply;
    always_comb begin
      engine_reply = reply;
      {engine_reply.tid, engine_reply.addr[ADDR_WIDTH-1:5]} = i_r_key[engine];
    end
    coherence_home_engine #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .LINE_BYTES(LINE_BYTES),
        .WAYS(WAYS),
        .RVY(RVY)
    ) service (
        .i_clk,
        .i_rst(rst_leaf[RstLeafService + engine]),
        .i_stop(!run),
        .i_work_valid(work_valid && work_buffer == ResultBits'(engine)),
        .i_work(engine_work),
        .i_tid(work_tid),
        .i_work_error(work_error),
        .o_idle(engine_idle[engine]),
        .o_lookup_pending(engine_lookup_pending[engine]),
        .o_lookup_valid(engine_lookup[engine]),
        .i_lookup_ready(engine_lookup_ready),
        .o_lookup_addr(engine_lookup_addr[engine]),
        .o_addr(engine_addr[engine]),
        .o_tid(engine_tid[engine]),
        .o_opcode(engine_opcode[engine]),
        .o_maintenance(engine_maintenance[engine]),
        .o_non_alloc(engine_non_alloc[engine]),
        .i_decision_valid(array_response && run && array_token == TokenBits'(engine)),
        .i_decision_resident(decision_hit),
        .i_decision_way(array_way),
        .i_decision_state(array_state),
        .i_decision_spec(array_spec),
        .o_take_spec(engine_take_spec[engine]),
        .o_read_valid(engine_read[engine]),
        .o_read_offer(read_valid[engine]),
        .i_read_ready(read_ready[engine]),
        .o_way(engine_way[engine]),
        .i_data_valid(array_data_valid_onehot[engine]),
        .i_data(array_data),
        .i_data_ctag(array_ctag),
        .o_p_valid(probe_valid[engine]),
        .i_p_ready(probe_ready[engine]),
        .o_p(probe_payload[engine]),
        .i_r_valid,
        .o_r_ready(engine_r_ready[engine]),
        .i_r(engine_reply),
        .o_wa_valid(ack_valid[engine]),
        .i_wa_ready(ack_ready[engine]),
        .o_wa(ack_payload[engine]),
        .o_update_valid(engine_update[engine]),
        .i_update_ready(update_ready[engine]),
        .o_update_mask(engine_update_mask[engine]),
        .o_update_data(engine_update_data[engine]),
        .o_update_ctag(engine_update_ctag[engine]),
        .i_updated(array_updated && array_updated_token == TokenBits'(engine)),
        .o_result_valid(engine_result[engine]),
        .i_result_ready(engine_result_ready[engine]),
        .o_result(engine_result_payload[engine]),
        .o_image(engine_image[engine]),
        .o_image_ctag(engine_image_ctag[engine]),
`ifdef COHERENCE_HOME_CONTROL
        .o_tag_owner(f_tag_owner[engine]),
        .o_unpinned_owner(f_engine_unpinned[engine]),
        .o_pin_owner(f_engine_pinned[engine]),
        .o_initial_error(f_engine_initial_error[engine]),
        .o_read_owner(f_read_owner[engine]),
        .o_update_owner(f_update_owner[engine]),
        .o_result_done(f_engine_done[engine]),
`endif
        .o_fatal(engine_fatal[engine])
    );
    // The engine's work is a prefetch, a no-data lookup (prefetch, DMAWrite
    // or Zicbom), a prefetch that may not allocate a fill, or a Zicbom CMO:
    // registered with the work, so the tag decision, parallel-read request
    // and victim terms read one flop per engine.
    if (FAST_TAG_LAUNCH) begin : gen_engine_fast
      wire engine_direct_lookup = direct_tag_valid && work_buffer == ResultBits'(engine);
      assign engine_lookup_ready = tag_ready[engine] || engine_direct_lookup;
      always_ff @(posedge i_clk) begin
        if (rst_self) begin
          engine_counted_q[engine]  <= 1'b0;
          engine_prefetch_q[engine] <= 1'b0;
          engine_no_spec_q[engine]  <= 1'b0;
          engine_nofill_q[engine]   <= 1'b0;
          engine_cmo_q[engine]      <= 1'b0;
        end else if (work_valid && work_buffer == ResultBits'(engine)) begin
          engine_counted_q[engine]  <= work_counted;
          engine_prefetch_q[engine] <= work_prefetch;
          engine_no_spec_q[engine]  <= work_no_spec;
          engine_nofill_q[engine]   <= work_nofill;
          engine_cmo_q[engine]      <= work_cmo;
        end
      end
      assign tag_valid[engine] = (run && engine_lookup_pending[engine]) ||
          (engine_work_target[engine] && work_valid && direct_not_ready);
      assign tag_payload[engine] = {
        TokenBits'(engine), engine_idle[engine] ? work_addr_out : engine_addr[engine]
      };
    end else begin : gen_engine_base
      assign engine_lookup_ready = tag_ready[engine];
      always_ff @(posedge i_clk) begin
        if (rst_self) begin
          engine_counted_q[engine]  <= 1'b0;
          engine_prefetch_q[engine] <= 1'b0;
          engine_no_spec_q[engine]  <= 1'b0;
          engine_nofill_q[engine]   <= 1'b0;
          engine_cmo_q[engine]      <= 1'b0;
        end else if (work_valid && work_buffer == ResultBits'(engine)) begin
          engine_counted_q[engine]  <= work_counted;
          engine_prefetch_q[engine] <= work.opcode == coherence_pkg::Prefetch;
          engine_no_spec_q[engine]  <= no_spec_opcode(work.opcode);
          engine_nofill_q[engine]   <= work_nofill;
          engine_cmo_q[engine]      <= coherence_pkg::is_cmo(work.opcode);
        end
      end
      assign tag_valid[engine]   = engine_lookup[engine];
      assign tag_payload[engine] = {TokenBits'(engine), engine_lookup_addr[engine]};
    end
    assign read_payload[engine] = {TokenBits'(engine), engine_way[engine], engine_addr[engine]};
    assign update_valid[engine] = engine_update[engine];
    assign update_payload[engine] = {
      TokenBits'(engine),
      engine_way[engine],
      engine_addr[engine],
      1'b1,
      2'(coherence_pkg::Modified),
      |engine_update_mask[engine],
      engine_update_mask[engine],
      engine_update_data[engine]
`ifdef FROST_RVY
      , engine_update_ctag[engine]
`endif
    };
  end
  // Every offering engine's result is taken on its offer cycle: the
  // engine's ready is its offer, its registered slot match (completions
  // o_result_match, set for every offering engine, which the completions
  // check against the slot table) and run, and the completions load each
  // engine's result into that engine's buffer and the result's slot state
  // from the offers directly (RESULT_BY_ENGINE). No choice among the offers
  // reaches an engine's ready or a slot's state. The presented result, which
  // an idle grant register loads on its offer's edge (a ready buffer goes
  // first), is the lowest offering engine's; the others wait in their
  // buffers, which the grant register serves in rotation. Each engine's
  // offer comes from its phase and the array's registered data valid, never
  // from its ready, and the ready loads one flop per engine
  // (result_taken_q): each engine leaves Result on the next cycle, so the
  // ready never reaches an engine's phase or write-data enables.
  assign engine_result_ready = engine_result & result_match & {RESULTS{run}};
  always_comb begin
    result_selected = '0;
    for (int engine = int'(RESULTS) - 1; engine >= 0; engine--)
    if (engine_result[engine]) result_selected = RESULTS'(1) << engine;
  end
  assign result_valid = |engine_result;
  assign result_take = |(result_selected & result_match);
  always_comb begin
    result_bits = '0;
    for (int engine = 0; engine < int'(RESULTS); engine++)
    result_bits |= {(ADDR_WIDTH + coherence_pkg::ChGBits) {result_selected[engine]}} &
        engine_result_payload[engine];
  end
  assign result = coh_g_t'(result_bits);
  coherence_d_arbiter #(
      .WIDTH(TagPacketBits),
      .PORTS(Clients),
      .HOLD_VALID(1)
  ) tag_arbiter (
      .i_clk,
      .i_rst(rst_leaf[RstLeafTagArbiter]),
      .i_valid(tag_valid),
      .o_ready(tag_ready),
      .i_payload(tag_payload),
      .o_valid(tag_request_valid),
      .o_selected(tag_selected),
      .i_ready(tag_request_ready && run),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(!run),
`endif
      .o_payload(tag_request)
  );
  coherence_d_arbiter #(
      .WIDTH(ReadPacketBits),
      .PORTS(Clients)
  ) read_arbiter (
      .i_clk,
      // A stop clears this arbiter at run time, as a reset does.
      .i_rst(rst_leaf[RstLeafReadArbiter] || !run),
      .i_valid(read_valid),
      .o_ready(read_ready),
      .i_payload(read_payload),
      .o_valid(row_request_valid),
      .o_selected(),
      .i_ready(row_request_ready && run),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(!run || f_local_fatal),
`endif
      .o_payload(row_request)
  );
  coherence_d_arbiter #(
      .WIDTH(UpdatePacketBits),
      .PORTS(Clients),
      .HOLD_VALID(1),
      // The array reads the update packet only under i_update_valid, or in
      // terms of o_update_ready, which matters only while it is set.
      .IDLE_PAYLOAD_LOAD(1)
  ) update_arbiter (
      .i_clk,
      .i_rst(rst_leaf[RstLeafUpdateArbiter]),
      .i_valid(update_valid),
      .o_ready(update_ready),
      .i_payload(update_payload),
      .o_valid(update_request_valid),
      .o_selected(update_selected),
      .i_ready(update_request_ready && run),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(!run),
`endif
      .o_payload(update_request)
  );
  coherence_d_arbiter #(
      .WIDTH(ADDR_WIDTH + coherence_pkg::ChPBits),
      .PORTS(Clients),
      .HOLD_VALID(1)
  ) probe_arbiter (
      .i_clk,
      .i_rst(rst_leaf[RstLeafProbeArbiter]),
      .i_valid(probe_valid),
      .o_ready(probe_ready),
      .i_payload(probe_payload),
      .o_valid(probe_out_valid),
      .o_selected(),
      .i_ready(i_p_ready && run),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(!run),
`endif
      .o_payload(probe_out)
  );
  coherence_d_arbiter #(
      .WIDTH(ADDR_WIDTH + coherence_pkg::ChWaBits),
      .PORTS(Clients),
      .HOLD_VALID(1)
  ) ack_arbiter (
      .i_clk,
      .i_rst(rst_leaf[RstLeafAckArbiter]),
      .i_valid(ack_valid),
      .o_ready(ack_ready),
      .i_payload(ack_payload),
      .o_valid(ack_out_valid),
      .o_selected(),
      .i_ready(i_wa_ready && run),
`ifdef COHERENCE_HOME_CONTROL
      .i_service_stop(!run),
`endif
      .o_payload(ack_out)
  );
  assign o_p_valid = run && probe_out_valid;
  assign o_p = probe_out;
  assign o_r_ready = run && (|engine_r_ready || |fill_r_ready);
  assign o_wa_valid = run && ack_out_valid;
  assign o_wa = ack_out;

  if (FAST_TAG_LAUNCH) begin : gen_fast_tag_launch
    localparam int unsigned OtherTagClients = RESULTS + Puts;
    localparam int unsigned OtherTagNodes   = (OtherTagClients + 5) / 6;
    logic array_busy_q, array_is_idle;
    logic [OtherTagClients-1:0] other_tag_terms;
    (* keep = "true" *) logic [OtherTagNodes-1:0] other_tag_nodes;
    logic other_tag_pending;
    (* keep = "true" *) logic direct_array_ready;
    (* keep = "true" *) logic direct_ready_node, direct_not_ready_node;
    (* keep = "true" *) logic [RESULTS-1:0] engine_work_target_node;
    always_ff @(posedge i_clk) begin
      if (rst_self) array_busy_q <= 1'b0;
      else if (array_req_valid && tag_request_ready) array_busy_q <= 1'b1;
      else if (array_response && run) array_busy_q <= 1'b0;
    end
    assign array_is_idle = array_init_done && !array_busy_q;
    for (genvar engine = 0; engine < RESULTS; engine++) begin : gen_other_tag_engine
      assign other_tag_terms[engine] = engine_lookup_pending[engine];
      assign engine_work_target_node[engine] = engine_idle[engine] &&
          work_buffer == ResultBits'(engine);
    end
    for (genvar put = 0; put < Puts; put++) begin : gen_other_tag_put
      assign other_tag_terms[RESULTS+put] = put_phase_q[put] == PutLookup;
    end
    for (genvar node = 0; node < OtherTagNodes; node++) begin : gen_other_tag_node
      localparam int unsigned Bits = OtherTagClients - 6 * node < 6 ?
          OtherTagClients - 6 * node : 6;
      assign other_tag_nodes[node] = |other_tag_terms[6*node+:Bits];
    end
    assign other_tag_pending = |other_tag_nodes;
    assign direct_array_ready = array_is_idle &&
        !(update_request_valid && update_request.tag_write);
    // Keep the direct-launch readiness and its complement beside work_valid so
    // direct_tag_valid and tag_valid combine with work_valid in one node
    // without passing through an engine's dispatch lookup offer.
    assign direct_ready_node = run && !work_error && !tag_request_valid &&
        !other_tag_pending && direct_array_ready;
    assign direct_not_ready_node = run && !work_error &&
        (tag_request_valid || other_tag_pending || !direct_array_ready);
    assign direct_ready = direct_ready_node;
    assign direct_not_ready = direct_not_ready_node;
    assign engine_work_target = engine_work_target_node;
    assign direct_tag_valid = work_valid && direct_ready;
    assign array_req_valid = (tag_request_valid && run) || direct_tag_valid;
    assign array_req_addr = !tag_request_valid ? work_addr_out : tag_request.addr;
    assign array_req_token = !tag_request_valid ? TokenBits'(work_buffer) : tag_request.token;
    assign array_req_spec = !tag_request_valid ? (PARALLEL_READ && !work_no_spec) : lookup_spec;
`ifndef SYNTHESIS
    assign f_array_busy_q = array_busy_q;
    assign f_other_tag_valid = other_tag_pending;
    assign f_direct_array_ready = direct_array_ready;
`endif
  end else begin : gen_no_fast_tag_launch
    assign direct_ready = 1'b0;
    assign direct_not_ready = 1'b0;
    assign engine_work_target = '0;
    assign direct_tag_valid = 1'b0;
    assign array_req_valid = tag_request_valid && run;
    assign array_req_addr = tag_request.addr;
    assign array_req_token = tag_request.token;
    assign array_req_spec = lookup_spec;
`ifndef SYNTHESIS
    assign f_array_busy_q = 1'b0;
    assign f_other_tag_valid = 1'b0;
    assign f_direct_array_ready = 1'b0;
`endif
  end

  coherence_home_array #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .LINE_BYTES(LINE_BYTES),
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(WAYS),
      .TOKEN_BITS(TokenBits),
      .ULTRA(ULTRA),
      .SIM_FAST_MAINT(SIM_FAST_MAINT),
      .RVY(RVY)
  ) array (
      .i_clk,
      .i_rst(rst_leaf[RstLeafArray]),
      .o_init_done(array_init_done),
      .i_req_valid(array_req_valid),
      .o_req_ready(tag_request_ready),
      .i_req_addr(array_req_addr),
      .i_req_token(array_req_token),
      .i_req_spec(array_req_spec),
      .o_query_addr(array_query),
      .o_query_token(array_query_token),
      .i_exclude(array_exclude),
      .o_resp_valid(array_response),
      .i_resp_ready(run),
      .i_resp_claim(array_claim),
      .o_resp_token(array_token),
      .o_resp_token_onehot(array_token_onehot),
      .o_resp_hit(array_hit),
      .o_resp_available(array_available),
      .o_resp_two_available(array_two_available),
      .o_resp_way(array_way),
      .o_resp_addr(array_addr),
      .o_resp_state(array_state),
      .o_resp_tags(array_tags),
      .o_resp_spec(array_spec),
      .i_resp_keep(|engine_take_spec),
      .i_read_valid(row_request_valid && run),
      .i_read_offer(row_request_valid),
      .o_read_ready(row_request_ready),
      .i_read_addr(row_request.addr),
      .i_read_way(row_request.way),
      .i_read_token(row_request.token),
      .o_read_valid(array_data_valid),
      .o_read_token(array_data_token),
      .o_read_valid_onehot(array_data_valid_onehot),
      .o_read_data(array_data),
      .o_read_ctag(array_ctag),
      .i_update_valid(update_request_valid && run),
      .o_update_ready(update_request_ready),
      .i_update_addr(update_request.addr),
      .i_update_way(update_request.way),
      .i_update_tag(update_request.tag_write),
      .i_update_state(update_request.state),
      .i_update_has_data(update_request.has_data),
      .i_update_mask(update_request.mask),
      .i_update_data(update_request.data),
      .i_update_ctag(`FROST_COH_FIELD_OF(update_request, ctag)),
      .i_update_token(update_request.token),
      .o_updated(array_updated),
`ifdef COHERENCE_HOME_CONTROL
      .i_tag_owner(f_tag_owner),
      .i_tag_address(f_tag_address),
      .i_read_owner(f_read_owner),
      .i_update_owner(f_update_owner),
      .o_query_held(f_query_held),
`endif
      .o_updated_token(array_updated_token)
  );

  if (FAST_TAG_LAUNCH) begin : gen_lookup_meta_fast
    always_ff @(posedge i_clk) begin
      if (rst_self) begin
        lookup_prefetch_q <= 1'b0;
        lookup_fill_q <= 1'b0;
        lookup_cmo_q <= 1'b0;
      end else begin
        if (tag_request_valid && run && tag_request_ready) begin
          lookup_prefetch_q <= int'(tag_request.token) < RESULTS &&
              engine_prefetch_q[ResultBits'(tag_request.token)];
          lookup_fill_q <= int'(tag_request.token) < RESULTS &&
              engine_prefetch_q[ResultBits'(tag_request.token)] &&
              !engine_nofill_q[ResultBits'(tag_request.token)];
          lookup_cmo_q <= int'(tag_request.token) < RESULTS &&
              engine_cmo_q[ResultBits'(tag_request.token)];
        end else if (direct_tag_valid) begin
          lookup_prefetch_q <= work_prefetch;
          lookup_fill_q <= work_prefetch && !work_nofill;
          lookup_cmo_q <= work_cmo;
        end
      end
    end
  end else begin : gen_lookup_meta_base
    always_ff @(posedge i_clk) begin
      if (rst_self) begin
        lookup_prefetch_q <= 1'b0;
        lookup_fill_q <= 1'b0;
        lookup_cmo_q <= 1'b0;
      end else begin
        if (tag_request_valid && run && tag_request_ready) begin
          lookup_prefetch_q <= int'(tag_request.token) < RESULTS &&
              engine_prefetch_q[ResultBits'(tag_request.token)];
          lookup_fill_q <= int'(tag_request.token) < RESULTS &&
              engine_prefetch_q[ResultBits'(tag_request.token)] &&
              !engine_nofill_q[ResultBits'(tag_request.token)];
          lookup_cmo_q <= int'(tag_request.token) < RESULTS &&
              engine_cmo_q[ResultBits'(tag_request.token)];
        end
      end
    end
  end
  // Both launch paths sample the same headroom. Keep the hint separate
  // from the lookup checks below. A pending offer can still hit or fill an
  // invalid way, even with a single write-back slot in the whole home.
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      prefetch_room_q <= 1'b0;
      prefetch_fill_q <= 1'b0;
      wb_two_free_q   <= 1'b0;
    end else begin
      prefetch_room_q <= $countones(~fill_live_q) > PREFETCH_RESERVE &&
          (NUM_WB < 2 || $countones(~wb_valid_q) >= 2);
      prefetch_fill_q <= lookup_fill_q && $countones(~fill_live_q) > PREFETCH_RESERVE;
      wb_two_free_q   <= $countones(~wb_valid_q) >= 2;
    end
  end
  assign o_prefetch_room = prefetch_room_q;
  // An engine lookup that needs data reads its set's ways in parallel; a
  // prefetch, DMAWrite or Zicbom lookup reads no data.
  assign lookup_spec = PARALLEL_READ && int'(tag_request.token) < RESULTS &&
      !engine_no_spec_q[ResultBits'(tag_request.token)];
  // Way exclusion uses the registered set comparisons below. The array reads
  // it in selection and response cycles, when the query has held since the
  // edge before, and no fill is allocated and no put accepted on that edge
  // for an owner that excludes a way.
  always_comb begin
    owner_exclude = '0;
    for (int fill = 0; fill < FILLS; fill++) begin
      if (fill_phase_q[fill] != FillFree && fill_set_q[fill])
        owner_exclude[fill_way_q[fill]] = 1'b1;
    end
    for (int put = 0; put < Puts; put++) begin
      if ((put_phase_q[put] == PutUpdate || put_phase_q[put] == PutUpdateWait ||
          put_phase_q[put] == PutAck) && put_set_q[put])
        owner_exclude[put_way_q[put]] = 1'b1;
    end
    streaming_exclude = '0;
    if (int'(array_query_token) < RESULTS && engine_non_alloc[ResultBits'(array_query_token)]) begin
      streaming_exclude = ~(WAYS'(1));
    end
  end
  assign array_exclude = completion_exclude | owner_exclude | streaming_exclude;
  // The response-cycle decision compares the query block and the victim block
  // with every owner's address. Those comparisons are registered from the
  // cycle before: a response follows the selection cycle, and the query, the
  // way tags and the write-back and fill addresses hold from selection
  // through the response. A put or an engine can take a new address on the
  // cycle before a response, so the comparisons with the arriving address
  // and the acceptance itself are registered as well.
  always_ff @(posedge i_clk) begin
    for (int wb = 0; wb < NUM_WB; wb++) begin
      wb_block_q[wb] <= same_block(wb_addr_q[wb], array_query);
      wb_set_q[wb]   <= same_set(wb_addr_q[wb], array_query);
      for (int way = 0; way < WAYS; way++)
      wb_tag_q[wb][way] <= block_tag(wb_addr_q[wb]) == array_tags[way];
    end
    for (int fill = 0; fill < FILLS; fill++) begin
      fill_block_q[fill] <= same_block(fill_addr_q[fill], array_query);
      fill_old_block_q[fill] <= same_block(fill_old_addr_q[fill], array_query);
      fill_set_q[fill] <= same_set(fill_addr_q[fill], array_query);
    end
    for (int put = 0; put < Puts; put++) begin
      put_sector_q[put] <= same_sector(put_addr[put], decision_addr);
      put_set_q[put] <= same_set(put_addr[put], array_query);
      for (int way = 0; way < WAYS; way++)
      put_tag_q[put][way] <= block_tag(put_addr[put]) == array_tags[way];
      put_accepted_q[put] <= i_w_valid && o_w_ready && incoming_put.put_id == 1'(put);
    end
    held_put_sector_q <= same_sector(held_put_next, decision_addr);
    held_put_set_q <= same_set(held_put_next, array_query);
    for (int way = 0; way < WAYS; way++)
    held_put_tag_q[way] <= block_tag(held_put_next) == array_tags[way];
    for (int engine = 0; engine < RESULTS; engine++) begin
      engine_set_q[engine] <= same_set(engine_addr[engine], array_query);
      for (int way = 0; way < WAYS; way++)
      engine_tag_q[engine][way] <= block_tag(engine_addr[engine]) == array_tags[way];
      engine_accepted_q[engine] <= run && work_valid && work_buffer == ResultBits'(engine);
    end
    work_set_q <= same_set(work_addr, array_query);
    for (int way = 0; way < WAYS; way++) work_tag_q[way] <= block_tag(work_addr) == array_tags[way];
  end
  // The selected put's address on the next cycle, and the selected work's.
  // An idle selection takes the incoming W's address whether or not W is
  // valid: a W that is not valid leaves no put selected on the next cycle,
  // and every use of these comparisons waits for a selected or accepted put.
  // The put selection does not wait for the stop condition either: W
  // readiness already requires the home to be active.
  assign held_put_next = put_selected_q ? selected_put_q.addr : incoming_put.addr;
  if (FAST_TAG_LAUNCH) begin : gen_work_addr_fast
    assign work_addr = work_addr_out;
  end else begin : gen_work_addr_base
    assign work_addr = request_addr(work);
  end
  // One blocking term per owner: blocks a same-sector query, victims a
  // victim block that the owner holds. The decision and the W readiness that
  // follows it are built from kept nodes, each a function of at most six kept
  // signals or registers. Each node is one LUT and every reduction is a tree,
  // so their depth does not depend on how synthesis treats nearby logic:
  //   1. way selects of the registered tag compares, owner phase decodes;
  //   2. one blocking and one victim term per owner;
  //   3. reduction nodes of at most six terms and the fill precondition;
  //   4. decision_blocked and victim_blocked;
  //   5. the decisions and the W readiness.
  (* keep = "true" *) logic work_tag_sel, held_put_tag_sel;
  (* keep = "true" *) logic [RESULTS-1:0] engine_tag_sel, engine_other;
  (* keep = "true" *) logic [NUM_WB-1:0] wb_tag_sel;
  (* keep = "true" *) logic [Puts-1:0] put_tag_sel, put_live;
  (* keep = "true" *) logic [FILLS-1:0] fill_live, fill_blocking, fill_way_match;
  (* keep = "true" *) logic decision_from_engine, wb_free_any, fill_free_any, state_allows_fill;
  // The response's hit and availability for a fill: a miss with a way
  // available, or any CMO decision (a CMO's fill targets its own line, hit or
  // miss). One kept node, so the fill precondition keeps its depth.
  (* keep = "true" *)logic hit_allows_fill;
  (* keep = "true" *)logic fill_pre;
  assign work_tag_sel = work_tag_q[array_way];
  assign held_put_tag_sel = held_put_tag_q[array_way];
  for (genvar wb = 0; wb < NUM_WB; wb++) begin : gen_wb_terms
    assign wb_tag_sel[wb] = wb_tag_q[wb][array_way];
    assign wb_blocks[wb]  = wb_valid_q[wb] && wb_block_q[wb];
    assign wb_victims[wb] = wb_valid_q[wb] && wb_set_q[wb] && wb_tag_sel[wb];
  end
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_fill_terms
    assign fill_live[fill] = fill_live_q[fill];
    assign fill_blocking[fill] = fill_blocking_q[fill];
    assign fill_way_match[fill] = fill_way_q[fill] == array_way;
    assign fill_victims[fill] = fill_live[fill] && fill_set_q[fill] && fill_way_match[fill];
    assign fill_blocks[fill] = fill_blocking[fill] &&
        (fill_block_q[fill] || (fill_victim_q[fill] && fill_old_block_q[fill]));
  end
  for (genvar put = 0; put < Puts; put++) begin : gen_put_terms
    assign put_tag_sel[put] = put_tag_q[put][array_way];
    assign put_live[put] = put_busy_q[put] && !array_token_onehot[RESULTS+FILLS+put];
    assign put_blocks[put] = put_live[put] &&
        (put_accepted_q[put] ? held_put_sector_q : put_sector_q[put]);
    assign put_victims[put] = put_live[put] && (put_accepted_q[put] ?
        held_put_set_q && held_put_tag_sel : put_set_q[put] && put_tag_sel[put]);
  end
  for (genvar engine = 0; engine < RESULTS; engine++) begin : gen_engine_terms
    assign engine_tag_sel[engine] = engine_tag_q[engine][array_way];
    // A prefetch never touches the array after its decision, so its engine
    // protects no victim.
    assign engine_other[engine] = !engine_idle[engine] && !array_token_onehot[engine] &&
        !engine_prefetch_q[engine];
    assign engine_victims[engine] = engine_other[engine] && (engine_accepted_q[engine] ?
        work_set_q && work_tag_sel : engine_set_q[engine] && engine_tag_sel[engine]);
  end
  // Four write-backs, eight fills and two Puts reduce in groups of 6, 6, 2.
  // Keep the state decode separate so the final victim LUT has six inputs
  // (three owner nodes, two engine nodes and the valid bit).
  (* keep = "true" *) logic victim_valid;
  assign victim_valid = array_state != coherence_pkg::Invalid;
  localparam int unsigned OwnerTerms  = NUM_WB + FILLS + Puts;
  localparam int unsigned OwnerNodes  = (OwnerTerms + 5) / 6;
  localparam int unsigned EngineNodes = (RESULTS + 5) / 6;
  wire [OwnerTerms-1:0] owner_blocks = {wb_blocks, fill_blocks, put_blocks};
  wire [OwnerTerms-1:0] owner_victims = {wb_victims, fill_victims, put_victims};
  (* keep = "true" *) logic [OwnerNodes-1:0] block_nodes, victim_nodes;
  (* keep = "true" *) logic [EngineNodes-1:0] engine_victim_nodes;
  for (genvar node = 0; node < OwnerNodes; node++) begin : gen_owner_nodes
    localparam int unsigned Bits = OwnerTerms - 6 * node < 6 ? OwnerTerms - 6 * node : 6;
    assign block_nodes[node]  = |owner_blocks[6*node+:Bits];
    assign victim_nodes[node] = |owner_victims[6*node+:Bits];
  end
  for (genvar node = 0; node < EngineNodes; node++) begin : gen_engine_nodes
    localparam int unsigned Bits = RESULTS - 6 * node < 6 ? RESULTS - 6 * node : 6;
    assign engine_victim_nodes[node] = |engine_victims[6*node+:Bits];
  end
  assign decision_blocked = |block_nodes;
  assign victim_blocked = |victim_nodes || (victim_valid && |engine_victim_nodes);
  // The fill precondition: an engine's miss with a fill and, for a valid
  // victim, a write-back slot available.
  assign decision_from_engine = int'(array_token) < RESULTS;
  always_comb begin
    wb_free_any = 1'b0;
    for (int wb = 0; wb < NUM_WB; wb++) wb_free_any |= !wb_valid_q[wb] && !wb_frozen_q[wb];
  end
  assign fill_free_any = !(&fill_live);
  assign hit_allows_fill = array_available && (!array_hit || lookup_cmo_q);
  // A CMO always reserves a write-back slot, for its line's image.
  assign state_allows_fill = (array_state == coherence_pkg::Invalid && !lookup_cmo_q) ||
      wb_free_any;
  // A prefetch allocates only while more than PREFETCH_RESERVE fills are
  // free, two ways of the set were available and, for a valid victim, two
  // write-back slots are free, and only if it may fill at all: it never
  // takes a reserved fill, the last available way or the last write-back
  // slot.
  (* keep = "true" *) logic prefetch_fill_ok;
  assign prefetch_fill_ok = !lookup_prefetch_q || (prefetch_fill_q && array_two_available &&
      (array_state == coherence_pkg::Invalid || wb_two_free_q));
  assign fill_pre = decision_from_engine && hit_allows_fill && fill_free_any &&
      state_allows_fill && prefetch_fill_ok;
`ifndef SYNTHESIS
  // An engine whose offer the tag arbiter holds is in Lookup with its lookup
  // unsent (the control invariant, checked in simulation too).
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !rst_self)
      for (int engine = 0; engine < RESULTS; engine++)
        if (tag_selected[engine]) assert (!engine_idle[engine] && (engine_lookup[engine] || !run));
`endif
`ifdef COHERENCE_HOME_DISPATCH_COVER
  // A dispatch-cycle offer that loses the tag arbiter to another client is
  // offered again from Lookup and wins while another client's lookup waits.
  logic [RESULTS-1:0] f_dispatch_q, f_lost_q;
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      f_dispatch_q <= '0;
      f_lost_q <= '0;
    end else begin
      for (int engine = 0; engine < RESULTS; engine++) begin
        f_dispatch_q[engine] <= engine_idle[engine] && tag_valid[engine];
        if (f_dispatch_q[engine] && !tag_selected[engine] && |tag_selected)
          f_lost_q[engine] <= 1'b1;
        if (tag_valid[engine] && tag_ready[engine]) f_lost_q[engine] <= 1'b0;
        cover (tag_valid[engine] && tag_ready[engine] && f_lost_q[engine] &&
            |(tag_valid & ~(Clients'(1) << engine)));
      end
    end
  end
`endif
  // The registered phase flags and the one-hot response token match their
  // encodings outside reset. Composed formal tasks check this even with
  // SYNTHESIS defined; simulation checks it once a reset has been seen.
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
  // The seat proof checks only its own combinational equalities.
`elsif FORMAL
  `define HOME_DECISION_CHECKS
  wire decision_reset_seen = !rst_self;
`elsif SYNTHESIS
`else
  `define HOME_DECISION_CHECKS
  logic decision_reset_seen = 1'b0;
  always_ff @(posedge i_clk) if (rst_self) decision_reset_seen <= 1'b1;
`endif
`ifdef HOME_DECISION_CHECKS
`ifdef FORMAL
  always_comb
    if (decision_reset_seen) begin
`elsif SYNTHESIS
  always_comb
    if (decision_reset_seen) begin
`else
  always @(posedge i_clk)
    if (decision_reset_seen) begin
`endif
      assert (fill_pre == (decision_engine && (!array_hit || lookup_cmo_q) && array_available &&
          fill_free && ((array_state == coherence_pkg::Invalid && !lookup_cmo_q) || wb_free) &&
          (!lookup_prefetch_q ||
          (prefetch_fill_q && array_two_available &&
           (array_state == coherence_pkg::Invalid || wb_two_free_q)))));
      for (int token = 0; token < (1 << TokenBits); token++)
      assert (array_token_onehot[token] == (int'(array_token) == token));
      for (int fill = 0; fill < FILLS; fill++) begin
        assert (fill_live_q[fill] == (fill_phase_q[fill] != FillFree));
        assert (fill_blocking_q[fill] ==
            (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillReady));
      end
      for (int put = 0; put < Puts; put++)
      assert (put_busy_q[put] == (put_phase_q[put] != PutFree));
      if (update_request_valid) assert (update_request.has_data == |update_request.mask);
    end
  `undef HOME_DECISION_CHECKS
`endif
  // The deciding request's identity, recorded with a primary's fill.
  logic [8:0] decision_q;
  always_comb begin
    decision_q = '0;
    for (int slot = 0; slot < COMPLETIONS; slot++)
    if (decision_tid == 6'(slot)) decision_q = request_q(waiting_request[slot]);
  end
  always_comb begin
    decision_reader = 1'b0;
    for (int engine = 0; engine < RESULTS; engine++)
    decision_reader |= array_token == TokenBits'(engine) && read_waiter(engine_opcode[engine]);
    decision_engine = int'(array_token) < RESULTS;
    decision_put = int'(array_token) >= RESULTS + FILLS;
    decision_addr = array_query;
    decision_tid = '0;
    decision_opcode = '0;
    if (decision_engine) begin
      if (LINE_BYTES == 64) decision_addr[5] = engine_addr[ResultBits'(array_token)][5];
      decision_tid = engine_tid[ResultBits'(array_token)];
      decision_opcode = engine_opcode[ResultBits'(array_token)];
    end
    for (int put = 0; put < Puts; put++)
    if (LINE_BYTES == 64 && array_token == TokenBits'(RESULTS + FILLS + put))
      decision_addr[5] = put_addr[put][5];
    fill_free = 1'b0;
    fill_free_index = '0;
    wb_free = 1'b0;
    wb_free_index = '0;
    for (int wb = NUM_WB - 1; wb >= 0; wb--) begin
      if (!wb_valid_q[wb] && !wb_frozen_q[wb]) begin
        wb_free = 1'b1;
        wb_free_index = WbBits'(wb);
      end
    end
    for (int fill = FILLS - 1; fill >= 0; fill--) begin
      if (fill_phase_q[fill] == FillFree) begin
        fill_free = 1'b1;
        fill_free_index = FillBits'(fill);
      end
    end
    hit_pre = array_hit && array_available && !lookup_cmo_q;
    decision_hit = hit_pre && !decision_blocked;
    decision_fill = fill_pre && !decision_blocked && !victim_blocked;
    decision_join = |join_fill;
    decision_retry = decision_engine && !decision_hit && !lookup_prefetch_q;
    // With direct launch the array also selects between two tag sources.
    // Factor out the common block check so the late victim check reaches
    // the claim without passing through the high-fanout fill decision.
    // The arbiter-only path maps better sharing both decisions directly.
    if (FAST_TAG_LAUNCH)
      array_claim = run && array_response && !decision_blocked &&
          (hit_pre || (fill_pre && !victim_blocked));
    else array_claim = run && array_response && (decision_hit || decision_fill);
    retry_valid = run && array_response && decision_retry;
    retry_park = decision_fill || decision_join;
    pin_valid = run && array_response && decision_engine && decision_hit && !lookup_prefetch_q;
  end

  // Readers can take a seat behind an ordinary predecessor. A reader
  // ordered behind a CMO leaves the fill free to release the way the CMO needs.
  // A demand fill's primary owns the first; a forward gives it up.
  assign join_live = run && array_response && decision_reader;
  // Pre-qualify waiting read candidates once across all fills so each fill's
  // per-slot eligibility combines that flag with its block match and enable in
  // one kept node ahead of the seat selector's six-input group counters.
  logic [COMPLETIONS-1:0] waiting_reader;
  for (genvar slot = 0; slot < COMPLETIONS; slot++) begin : gen_waiting_reader
    if (PREFETCH_SLOTS != 0 && slot >= COMPLETIONS - PREFETCH_SLOTS) begin : gen_prefetch_reader
      assign waiting_reader[slot] = 1'b0;
    end else begin : gen_request_reader
      (* keep = "true" *) logic reader_node;
      assign reader_node = waiting[slot] && read_waiter(waiting_opcode[slot]);
      assign waiting_reader[slot] = reader_node;
    end
  end
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_seats
    logic [COMPLETIONS-1:0] eligible;
    (* keep = "true" *) logic enabled;
    logic [1:0] count_live, count_idle;
    // A CMO's fill takes no waiter seat: readers of its line are ordered
    // behind the CMO's U and dispatch after it.
    assign enabled = run && fill_phase_q[fill] != FillFree &&
        fill_phase_q[fill] != FillReady && fill_phase_q[fill] != FillInstallWait &&
        !fill_error_q[fill] && !fill_cmo_q[fill];
    assign join_ready[fill] = fill_phase_q[fill] != FillFree &&
        fill_phase_q[fill] != FillReady && fill_phase_q[fill] != FillInstallWait &&
        !fill_error_q[fill] && !fill_cmo_q[fill] && fill_seat_count_q[fill] < 3 &&
        fill_block_q[fill];
    assign join_fill[fill] = array_response && join_ready[fill] && decision_reader;
    for (genvar slot = 0; slot < COMPLETIONS; slot++) begin : gen_eligible
      if (PREFETCH_SLOTS != 0 && slot >= COMPLETIONS - PREFETCH_SLOTS) begin : gen_prefetch_slot
        // A prefetch slot holds only Prefetches, which take no seat.
        assign eligible[slot] = 1'b0;
      end else begin : gen_request_slot
        (* keep = "true" *) logic slot_eligible;
        assign slot_eligible = enabled && waiting_reader[slot] && same_block(
            waiting_addr[slot], fill_addr_q[fill]
        );
        assign eligible[slot] = slot_eligible;
      end
    end
    // A join takes a seat. With join_live the fill joins exactly when it is
    // ready to, so the live selection reserves that seat by join_ready.
    coherence_seat_select #(
        .SLOTS(COMPLETIONS)
    ) selector (
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_clk(i_clk),
`endif
`endif
        .i_eligible(eligible),
        .i_occupied_count(fill_seat_count_q[fill]),
        .i_join(join_ready[fill]),
        .o_selected(fill_add_live[fill]),
        .o_selected_count(count_live)
    );
    coherence_seat_select #(
        .SLOTS(COMPLETIONS)
    ) idle_selector (
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_clk(i_clk),
`endif
`endif
        .i_eligible(eligible),
        .i_occupied_count(fill_seat_count_q[fill]),
        .i_join(1'b0),
        .o_selected(fill_add_idle[fill]),
        .o_selected_count(count_idle)
    );
    assign fill_eligible[fill]  = eligible;
    assign fill_add_seats[fill] = join_live ? fill_add_live[fill] : fill_add_idle[fill];
    assign fill_add_count[fill] = join_live ? count_live : count_idle;
  end
  // Parking: the seats taken for each value of join_live, joined across
  // fills in two halves before join_live selects, so the select and the last
  // join share one LUT.
  localparam int unsigned ParkLow = (FILLS + 1) / 2;
  (* keep = "true" *) logic [COMPLETIONS-1:0] park_live_low, park_live_high;
  (* keep = "true" *) logic [COMPLETIONS-1:0] park_idle_low, park_idle_high;
  always_comb begin
    park_live_low  = '0;
    park_live_high = '0;
    park_idle_low  = '0;
    park_idle_high = '0;
    for (int fill = 0; fill < FILLS; fill++) begin
      if (fill < int'(ParkLow)) begin
        park_live_low |= fill_add_live[fill];
        park_idle_low |= fill_add_idle[fill];
      end else begin
        park_live_high |= fill_add_live[fill];
        park_idle_high |= fill_add_idle[fill];
      end
    end
  end
  for (genvar slot = 0; slot < COMPLETIONS; slot++) begin : gen_park
`ifdef FROST_XILINX_PRIMS
    // I0 join_live, I1 park_live_low, I2 park_live_high, I3 park_idle_low,
    // I4 park_idle_high: I0 ? (I1 || I2) : (I3 || I4).
    (* dont_touch = "true" *)
    LUT5 #(
        .INIT(32'hFDFDFDA8)
    ) u_park (
        .I0(join_live),
        .I1(park_live_low[slot]),
        .I2(park_live_high[slot]),
        .I3(park_idle_low[slot]),
        .I4(park_idle_high[slot]),
        .O (park[slot])
    );
`else
    assign park[slot] = join_live ? park_live_low[slot] || park_live_high[slot] :
        park_idle_low[slot] || park_idle_high[slot];
`endif
  end
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
  always_comb begin
    logic [COMPLETIONS-1:0] f_park;
    f_park = '0;
    for (int fill = 0; fill < FILLS; fill++) f_park |= f_add_reference[fill];
    p_park_exact : assert (park == f_park);
  end
`endif
  always_comb begin
    wake = '0;
    wake_error = '0;
    for (int fill = 0; fill < FILLS; fill++) begin
      // A successful fill's wake leaves out a primary that waits for its
      // forward; an error wakes every seat with the error.
      if (fill_wake[fill]) begin
        wake |= fill_error_q[fill] ? fill_seats_q[fill] :
            fill_seats_q[fill] & ~fill_primary_q[fill];
        if (fill_error_q[fill]) wake_error |= fill_seats_q[fill];
      end
    end
  end

  assign put_key_match = incoming_put.hart == selected_put_q.hart &&
      incoming_put.put_id == selected_put_q.put_id && incoming_put.epoch == selected_put_q.epoch &&
      incoming_put.addr == selected_put_q.addr;
  // The selected put's block is compared with the fill and write-back blocks
  // one cycle ahead, from its next address, and the comparisons are reduced
  // before the register, so W readiness reads one registered term. A fill or
  // write-back slot that stops blocking on an edge still holds the put for
  // that cycle. The fill and write-back slot allocated on an edge take the
  // query and victim blocks, compared from the decision.
  // One term per fill and write-back slot, reduced as one vector.
  logic [FILLS+NUM_WB-1:0] put_owners;
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_put_fill_owner
    assign put_owners[fill] = fill_blocking_q[fill] && (same_block(
        fill_addr_q[fill], held_put_next
    ) || (fill_victim_q[fill] && same_block(
        fill_old_addr_q[fill], held_put_next
    )));
  end
  for (genvar wb = 0; wb < NUM_WB; wb++) begin : gen_put_wb_owner
    assign put_owners[FILLS+wb] = wb_valid_q[wb] && same_block(wb_addr_q[wb], held_put_next);
  end
  always_ff @(posedge i_clk) begin
    put_query_q  <= same_block(array_query, held_put_next);
    put_victim_q <= same_block(array_addr, held_put_next);
    put_owner_q  <= |put_owners;
    if (rst_self) begin
      fill_allocated_q   <= 1'b0;
      victim_allocated_q <= 1'b0;
    end else begin
      fill_allocated_q <= run && array_response && decision_fill;
      // A CMO's fill holds its own line, the query's block, not the
      // response's victim.
      victim_allocated_q <= run && array_response && decision_fill &&
          array_state != coherence_pkg::Invalid && !lookup_cmo_q;
    end
  end
  // The fill decision arrives last: the selected put waits on it only when
  // its block is this response's valid victim.
  (* keep = "true" *) logic put_held_blocked, put_victim_match, w_ready_early;
  assign put_victim_match = array_response && array_state != coherence_pkg::Invalid &&
      held_put_set_q && held_put_tag_sel;
  // The held put's blocking term: the registered reduction and the owners
  // allocated on the edge before, in one node, so W readiness has a fixed
  // depth at any fill count.
  assign put_held_blocked = put_owner_q || (fill_allocated_q && put_query_q) ||
      (victim_allocated_q && put_victim_q);
  assign put_blocked = put_held_blocked || (put_victim_match && decision_fill);
  // A waiting slot owns no service yet. W may even win beside dispatch:
  // the put blocks the later tag decision through WA. An issued slot masks
  // W throughout probe service, and a parked fill has its own block lock.
  assign w_ready_early = run && put_selected_q && !put_issued && !put_held_blocked &&
      !put_busy_q[selected_put_q.put_id];
  // One kept LUT of six kept signals, with decision_fill written out, so the
  // readiness reaches the L1D from a fixed depth.
  (* keep = "true" *) logic w_ready_final;
  assign w_ready_final = w_ready_early && put_key_match && !(put_victim_match && decision_fill);
  assign o_w_ready = w_ready_final;
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb
    if (sim_reset_seen_q && !rst_self)
      assert ((!put_issued || put_busy) && o_w_ready ==
          (run && put_selected_q && put_key_match && !put_issued &&
          !put_blocked && put_phase_q[selected_put_q.put_id] == PutFree));
`else
  always @(posedge i_clk)
    if (sim_reset_seen_q && !rst_self)
      assert ((!put_issued || put_busy) && o_w_ready ==
          (run && put_selected_q && put_key_match && !put_issued &&
          !put_blocked && put_phase_q[selected_put_q.put_id] == PutFree));
`endif
`endif
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      put_selected_q <= 1'b0;
      selected_put_q <= '0;
    end else begin
      if (!put_selected_q && i_w_valid) begin
        selected_put_q <= incoming_put;
        put_selected_q <= 1'b1;
      end
      if (put_selected_q && (!i_w_valid || !put_key_match || o_w_ready)) put_selected_q <= 1'b0;
    end
  end

  for (genvar put = 0; put < Puts; put++) begin : gen_put
    localparam int unsigned Client = RESULTS + FILLS + put;
    coh_w_t  packet;
    coh_wa_t ack;
    // RVY: a PutM replaces its sector's tags with the put's.
    logic [LineTags-1:0] put_ctag;
    assign packet = put_q[put];
    assign put_maintenance[put] = packet.maintenance;
    wire upper = LINE_BYTES == 64 && packet.addr[5];
    assign put_ctag = LineTags'(`FROST_COH_CTAG_OF(packet)) << (upper ? 2 : 0);
    assign put_addr[put] = packet.addr;
    assign tag_valid[Client] = run && put_phase_q[put] == PutLookup;
    assign tag_payload[Client] = {TokenBits'(Client), put_addr[put]};
    assign read_valid[Client] = 1'b0;
    assign read_payload[Client] = '0;
    assign probe_valid[Client] = 1'b0;
    assign probe_payload[Client] = '0;
    assign update_valid[Client] = run && put_phase_q[put] == PutUpdate;
    assign update_payload[Client] = {
      TokenBits'(Client),
      put_way_q[put],
      put_addr[put],
      1'b1,
      2'(coherence_pkg::Modified),
      1'b1,
      LINE_BYTES'(32'hffff_ffff) << (upper ? 32 : 0),
      (8 * LINE_BYTES)'(packet.data) << (upper ? 256 : 0)
`ifdef FROST_RVY
      , put_ctag
`endif
    };
    assign ack_valid[Client] = run && put_phase_q[put] == PutAck;
    assign ack_payload[Client] = ack;
    always_comb begin
      ack = '0;
      ack.hart = packet.hart;
      ack.put_id = packet.put_id;
      ack.epoch = packet.epoch;
      ack.addr = packet.addr;
      ack.tid = PutTid + 6'(put);
    end
    always_ff @(posedge i_clk) begin
      if (rst_self) begin
        put_phase_q[put] <= PutFree;
        put_busy_q[put] <= 1'b0;
        put_q[put] <= '0;
        put_way_q[put] <= '0;
      end else if (run) begin
        if (i_w_valid && o_w_ready && incoming_put.put_id == 1'(put)) begin
          put_q[put] <= incoming_put;
          put_busy_q[put] <= 1'b1;
          put_phase_q[put] <= PutLookup;
        end
        if (tag_valid[Client] && tag_ready[Client]) put_phase_q[put] <= PutDecision;
        // The busy flag follows every write that can leave PutFree; the tag
        // and update offers already require a busy phase.
        if (array_response && array_token_onehot[Client]) begin
          put_busy_q[put] <= 1'b1;
          if (!array_hit) put_phase_q[put] <= PutFatal;
          else if (decision_blocked) put_phase_q[put] <= PutLookup;
          else begin
            put_way_q[put]   <= array_way;
            put_phase_q[put] <= PutUpdate;
          end
        end
        if (update_valid[Client] && update_ready[Client]) put_phase_q[put] <= PutUpdateWait;
        if (array_updated && array_updated_token == TokenBits'(Client)) begin
          put_phase_q[put] <= PutAck;
          put_busy_q[put]  <= 1'b1;
        end
        if (ack_valid[Client] && ack_ready[Client]) begin
          put_phase_q[put] <= PutFree;
          put_busy_q[put]  <= 1'b0;
        end
      end
    end
  end

  // An allocation's first phase: FillMemory without a victim, else
  // FillRecall. A CMO's fill always recalls its own line.
  (* keep = "true" *) fill_phase_t fill_phase_allocated;
  assign fill_phase_allocated = array_state == coherence_pkg::Invalid && !lookup_cmo_q ?
      FillMemory : FillRecall;
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_fill
    localparam int unsigned Client = RESULTS + fill;
    localparam int unsigned ProbeAddrGroups = (ADDR_WIDTH + 7) / 8;
    coh_p_t probe;
    coh_wa_t absorbed_ack;
    // Compare byte groups in parallel before combining packet identity.
    (* keep = "true" *) wire [ProbeAddrGroups-1:0] probe_addr_equal;
    for (genvar chunk = 0; chunk < ProbeAddrGroups; chunk++) begin : gen_probe_addr_equal
      localparam int unsigned Bits = ADDR_WIDTH - 8 * chunk < 8 ? ADDR_WIDTH - 8 * chunk : 8;
      assign probe_addr_equal[chunk] = reply.addr[8*chunk+:Bits] == probe.addr[8*chunk+:Bits];
    end
    (* keep = "true" *) wire probe_identity_matches;
    assign probe_identity_matches = reply.tid == FillTid + 6'(fill) &&
        reply.epoch == 0 && reply.hart == 0 &&
        (reply.opcode == coherence_pkg::ProbeAck || reply.opcode == coherence_pkg::ProbeData);
    wire probe_matches;
`ifdef FROST_XILINX_PRIMS
    if (ProbeAddrGroups <= 5) begin : gen_probe_match_bounded
      wire [4:0] address_groups = {{(5 - ProbeAddrGroups) {1'b1}}, probe_addr_equal};
      // Apply the late address groups after the independent packet identity.
      (* dont_touch = "true" *)
      LUT6 #(
          .INIT(64'h8000000000000000)
      ) u_probe_matches (
          .I0(probe_identity_matches),
          .I1(address_groups[0]),
          .I2(address_groups[1]),
          .I3(address_groups[2]),
          .I4(address_groups[3]),
          .I5(address_groups[4]),
          .O (probe_matches)
      );
    end else begin : gen_probe_match_wide
      assign probe_matches = probe_identity_matches && (&probe_addr_equal);
    end
`else
    assign probe_matches = probe_identity_matches && (&probe_addr_equal);
`endif
    wire allocate = run && array_response && decision_fill && fill_free_index == FillBits'(fill);
    // GetS, LoadReserved and GetM can receive their sector through the
    // forward buffer. A Zicbom primary uses the same buffer for GrantAck.
    wire forwardable = !lookup_prefetch_q && (decision_opcode == coherence_pkg::GetS ||
        decision_opcode == coherence_pkg::LoadReserved || coherence_pkg::is_getm(
        decision_opcode
    ) || lookup_cmo_q);
    // Every fill that a GetMZero's decision allocates is a zero fill.
    wire zero_fill = !lookup_prefetch_q && !lookup_cmo_q &&
        decision_opcode == coherence_pkg::GetMZero;
    assign fill_zero_alloc[fill] = allocate && zero_fill;
    // The fill image: the memory response's data, or zero on the edge after
    // a zero fill's allocation (it sends no read, so no response for its
    // identity arrives), which takes priority. The clear is registered, so
    // each image bit's next state is one LUT of the clear, the response's
    // load enable, the response bit and the held bit. The response's load
    // enable replicates beside the image's next states. The image holds
    // through reset, at the flop.
    (* max_fanout = 64 *) logic image_take;
    assign image_take = i_mem_resp_valid && i_mem_resp_id == 5'(fill);
    logic [8*LINE_BYTES-1:0] image_next;
    always_ff @(posedge i_clk)
      if (rst_self) zero_clear_q[fill] <= 1'b0;
      else zero_clear_q[fill] <= fill_zero_alloc[fill];
`ifdef FROST_XILINX_PRIMS
    for (genvar bit_idx = 0; bit_idx < 8 * LINE_BYTES; bit_idx++) begin : gen_image_bit
      // I0 zero_clear_q, I1 image_take, I2 response bit, I3 held bit:
      // I0 ? 0 : (I1 ? I2 : I3).
      (* dont_touch = "true" *)
      LUT4 #(
          .INIT(16'h5140)
      ) u_image_next (
          .I0(zero_clear_q[fill]),
          .I1(image_take),
          .I2(i_mem_resp_data[bit_idx]),
          .I3(fill_image_q[fill][bit_idx]),
          .O (image_next[bit_idx])
      );
    end
`else
    assign image_next = zero_clear_q[fill] ? '0 : image_take ? i_mem_resp_data : fill_image_q[fill];
`endif
    always_ff @(posedge i_clk) if (!rst_self) fill_image_q[fill] <= image_next;
    // RVY: the image's tags follow its bytes: the response's tags (zero with
    // an error), or zero for a zero fill.
    if (RVY) begin : gen_fill_ctag
      always_ff @(posedge i_clk)
        if (!rst_self)
          fill_ctag_q[fill] <= zero_clear_q[fill] ? '0 :
              image_take ? i_mem_resp_ctag : fill_ctag_q[fill];
    end else begin : gen_no_fill_ctag
      assign fill_ctag_q[fill] = '0;
    end
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
    // The image's reference next state: the response, then the registered
    // zero clear, held through reset.
    logic [8*LINE_BYTES-1:0] f_image_next;
    always_comb begin
      f_image_next = fill_image_q[fill];
      if (!rst_self) begin
        if (i_mem_resp_valid && i_mem_resp_id == 5'(fill)) f_image_next = i_mem_resp_data;
        if (zero_clear_q[fill]) f_image_next = '0;
      end
      if (!rst_self) assert (image_next == f_image_next);
    end
`endif
    // The fill enters FillInstall on this edge.
    wire install_entry = fill_phase_q[fill] == FillMemory && (fill_done_q[fill] ?
        !fill_error_q[fill] : i_mem_resp_valid && i_mem_resp_id == 5'(fill) && !i_mem_resp_error);
    wire forwarded = forward_accept && forward_pick[fill];
    wire [COMPLETIONS-1:0] forward_seat = forwarded ? fill_primary_q[fill] : '0;
    // The waiter mask's next state, prepared for both allocation outcomes and
    // both values of join_live (the decision's late reader term), which
    // select last. Joining, retiring and failed-fill cleanup retain their
    // original priority over allocation. With join_live low no fill joins and
    // the seats taken are fill_add_idle; with it high a fill joins exactly when
    // join_ready and takes fill_add_live.
    (* keep = "true" *) logic [COMPLETIONS-1:0] seats_idle, seats_live;
    (* keep = "true" *) logic [COMPLETIONS-1:0] seats_alloc_idle, seats_alloc_live;
    logic [COMPLETIONS-1:0] seats_next;
    always_comb begin
      seats_idle = fill_seats_q[fill];
      seats_live = fill_seats_q[fill];
      seats_alloc_idle = lookup_prefetch_q ? '0 : COMPLETIONS'(1) << decision_tid;
      seats_alloc_live = seats_alloc_idle;
      if (run) begin
        seats_idle = (fill_seats_q[fill] | fill_add_idle[fill]) & ~forward_seat;
        seats_live = (fill_seats_q[fill] | fill_add_live[fill]) & ~forward_seat;
        if (join_ready[fill]) begin
          seats_live[CompletionBits'(decision_tid)] = 1'b1;
          seats_alloc_live[CompletionBits'(decision_tid)] = 1'b1;
        end
        if (fill_phase_q[fill] == FillReady && pin_valid &&
            fill_seats_q[fill][CompletionBits'(decision_tid)]) begin
          seats_idle[CompletionBits'(decision_tid)] = 1'b0;
          seats_live[CompletionBits'(decision_tid)] = 1'b0;
          seats_alloc_idle[CompletionBits'(decision_tid)] = 1'b0;
          seats_alloc_live[CompletionBits'(decision_tid)] = 1'b0;
        end
        if (fill_phase_q[fill] == FillMemory && fill_done_q[fill] && fill_error_q[fill]) begin
          seats_idle = '0;
          seats_live = '0;
          seats_alloc_idle = '0;
          seats_alloc_live = '0;
        end
      end
    end
    for (genvar slot = 0; slot < COMPLETIONS; slot++) begin : gen_seat_next
`ifdef FROST_XILINX_PRIMS
      // I0 join_live, I1 allocate, I2 seats_idle, I3 seats_live,
      // I4 seats_alloc_idle, I5 seats_alloc_live:
      // I1 ? (I0 ? I5 : I4) : (I0 ? I3 : I2).
      (* dont_touch = "true" *)
      LUT6 #(
          .INIT(64'hFEDCBA9876543210)
      ) u_seat_next (
          .I0(join_live),
          .I1(allocate),
          .I2(seats_idle[slot]),
          .I3(seats_live[slot]),
          .I4(seats_alloc_idle[slot]),
          .I5(seats_alloc_live[slot]),
          .O (seats_next[slot])
      );
`else
      assign seats_next[slot] = allocate ?
          (join_live ? seats_alloc_live[slot] : seats_alloc_idle[slot]) :
          (join_live ? seats_live[slot] : seats_idle[slot]);
`endif
    end
    always_ff @(posedge i_clk) begin
      if (rst_self) fill_seats_q[fill] <= '0;
      else fill_seats_q[fill] <= seats_next;
    end
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
    // The reference form: one seat selection given whether this fill joins,
    // then the waiter mask's update with allocation selected last.
    logic f_joining;
    logic [1:0] f_count;
    logic [COMPLETIONS-1:0] f_without, f_with;
    assign f_joining = run && array_response && join_fill[fill];
    coherence_seat_select #(
        .SLOTS(COMPLETIONS)
    ) f_selector (
`ifndef SYNTHESIS
`ifndef FORMAL
        .i_clk(i_clk),
`endif
`endif
        .i_eligible(fill_eligible[fill]),
        .i_occupied_count(fill_seat_count_q[fill]),
        .i_join(f_joining),
        .o_selected(f_add_reference[fill]),
        .o_selected_count(f_count)
    );
    always_comb begin
      f_without = fill_seats_q[fill];
      f_with = lookup_prefetch_q ? '0 : COMPLETIONS'(1) << decision_tid;
      if (run) begin
        f_without = (fill_seats_q[fill] | f_add_reference[fill]) & ~forward_seat;
        if (array_response && join_fill[fill]) begin
          f_without[CompletionBits'(decision_tid)] = 1'b1;
          f_with[CompletionBits'(decision_tid)] = 1'b1;
        end
        if (fill_phase_q[fill] == FillReady && pin_valid &&
            fill_seats_q[fill][CompletionBits'(decision_tid)]) begin
          f_without[CompletionBits'(decision_tid)] = 1'b0;
          f_with[CompletionBits'(decision_tid)] = 1'b0;
        end
        if (fill_phase_q[fill] == FillMemory && fill_done_q[fill] && fill_error_q[fill]) begin
          f_without = '0;
          f_with = '0;
        end
      end
      assert (fill_add_seats[fill] == f_add_reference[fill]);
      assert (fill_add_count[fill] == f_count);
      assert (seats_next == (allocate ? f_with : f_without));
    end
`endif
    // A CMO's fill enters FillCmoGrant on this edge: its line's write, if
    // any, has received B. It forwards from registered state, as a fill
    // installing from a completed read does.
    wire cmo_grant_entry = fill_phase_q[fill] == FillCmo && !fill_cmo_wb_q[fill];
    assign fill_forward_set[fill] = (install_entry || cmo_grant_entry) && fill_primary_q[fill] != 0;
    assign forward_install_done[fill] = ((fill_phase_q[fill] == FillMemory &&
        fill_done_q[fill] && !fill_error_q[fill]) || cmo_grant_entry) &&
        fill_primary_q[fill] != 0;
    assign forward_install_candidate[fill] = fill_phase_q[fill] == FillMemory &&
        !fill_done_q[fill] && i_mem_resp_id == 5'(fill) && fill_primary_q[fill] != 0;
    // The phase's next state forms in kept nodes beside the two late
    // decisions, which select it last: allocation, which finds the fill in
    // FillFree, and update acceptance, which finds it in FillInvalidate or
    // FillInstall. No other phase write applies in those phases.
    (* keep = "true" *) fill_phase_t fill_phase_hold, fill_phase_updated;
    (* keep = "true" *) logic fill_update_armed;
    always_comb begin
      fill_phase_hold = fill_phase_q[fill];
      if (run) begin
        if (fill_phase_q[fill] == FillReady && fill_seats_q[fill] == 0) fill_phase_hold = FillFree;
        if (i_r_valid && fill_r_ready[fill] && reply.error) fill_phase_hold = FillFatal;
        if (fill_phase_q[fill] == FillRecall && recall_phase_q[fill] == RecallDone &&
            !(LINE_BYTES == 64 && !fill_sector_q[fill]) && fill_read_done_q[fill])
          fill_phase_hold = FillDetach;
        // A CMO's fill of a line the L2 lacks has no tag to invalidate.
        if (fill_phase_q[fill] == FillDetach)
          fill_phase_hold = fill_cmo_q[fill] && !fill_cmo_hit_q[fill] ? FillCmo : FillInvalidate;
        if (fill_phase_q[fill] == FillInvalidateWait && array_updated &&
            array_updated_token == TokenBits'(Client))
          fill_phase_hold = fill_cmo_q[fill] ? FillCmo : FillMemory;
        if (cmo_grant_entry) fill_phase_hold = FillCmoGrant;
        // The completion table takes the GrantAck: the CMO's fill is done.
        if (fill_phase_q[fill] == FillCmoGrant && forwarded) fill_phase_hold = FillFree;
        if (fill_phase_q[fill] == FillMemory && fill_done_q[fill])
          fill_phase_hold = fill_error_q[fill] ? FillFree : FillInstall;
        // A successful response that arrives in FillMemory installs from
        // the next cycle, beside the image capture below. A response that
        // arrives in an earlier phase, and every error response, waits in
        // fill_done_q for the transition above.
        if (fill_phase_q[fill] == FillMemory && !fill_done_q[fill] && i_mem_resp_valid &&
            i_mem_resp_id == 5'(fill) && !i_mem_resp_error)
          fill_phase_hold = FillInstall;
        if (fill_phase_q[fill] == FillInstallWait && array_updated &&
            array_updated_token == TokenBits'(Client))
          fill_phase_hold = FillReady;
      end
    end
    assign fill_phase_updated = fill_phase_q[fill] == FillInvalidate ? FillInvalidateWait :
        FillInstallWait;
    // Registered decodes of the two update phases, written beside the phase
    // from the same next state: the update packet's address, state, mask
    // and offer read one flop each instead of a phase compare. Neither the
    // update write nor allocation enters either phase.
    (* max_fanout = 32 *) logic fill_install_q, fill_invalidate_q;
    assign fill_update_armed = run && update_selected[Client] &&
        (fill_invalidate_q || fill_install_q);
    always_ff @(posedge i_clk) begin
      if (rst_self) fill_phase_q[fill] <= FillFree;
      else if (update_request_ready && fill_update_armed) fill_phase_q[fill] <= fill_phase_updated;
      else if (allocate) fill_phase_q[fill] <= fill_phase_allocated;
      else fill_phase_q[fill] <= fill_phase_hold;
    end
    always_ff @(posedge i_clk) begin
      if (rst_self || (update_request_ready && fill_update_armed) || allocate) begin
        fill_install_q    <= 1'b0;
        fill_invalidate_q <= 1'b0;
      end else begin
        fill_install_q    <= fill_phase_hold == FillInstall;
        fill_invalidate_q <= fill_phase_hold == FillInvalidate;
      end
    end
`ifndef SYNTHESIS
    always_ff @(posedge i_clk) begin
      if (sim_reset_seen_q && !rst_self) begin
        // The flags equal their phase decodes.
        assert (fill_install_q == (fill_phase_q[fill] == FillInstall));
        assert (fill_invalidate_q == (fill_phase_q[fill] == FillInvalidate));
      end
    end
`endif
`ifdef HOME_CAPTURE_LOCAL_PROOF
    assign f_capture_install[fill] = fill_install_q;
    assign f_capture_invalidate[fill] = fill_invalidate_q;
    assign f_capture_decode_install[fill] = fill_phase_q[fill] == FillInstall;
    assign f_capture_decode_invalidate[fill] = fill_phase_q[fill] == FillInvalidate;
`endif
    assign tag_valid[Client] = 1'b0;
    assign tag_payload[Client] = '0;
    assign read_valid[Client] = fill_phase_q[fill] == FillRecall && !fill_read_sent_q[fill];
    assign read_payload[Client] = {TokenBits'(Client), fill_way_q[fill], fill_old_addr_q[fill]};
    assign probe_valid[Client] = run && fill_phase_q[fill] == FillRecall &&
        recall_phase_q[fill] == RecallOffer;
    assign probe_payload[Client] = probe;
    assign fill_probe[fill] = probe;
    assign fill_r_ready[fill] = run && fill_phase_q[fill] == FillRecall &&
        recall_phase_q[fill] == RecallWait && probe_matches;
    assign ack_valid[Client] = run && fill_phase_q[fill] == FillRecall &&
        recall_phase_q[fill] == RecallAck;
    assign ack_payload[Client] = fill_ack_q[fill];
    assign update_valid[Client] = run && (fill_invalidate_q || fill_install_q);
    // The image is gated by the install flag, so the packet holds steady
    // while the arbiter presents it (an invalidate's image may still load).
    assign update_payload[Client] = {
      TokenBits'(Client),
      fill_way_q[fill],
      fill_invalidate_q ? fill_old_addr_q[fill] : fill_addr_q[fill],
      1'b1,
      fill_invalidate_q ? 2'(coherence_pkg::Invalid) :
          fill_zero_q[fill] ? 2'(coherence_pkg::Modified) : 2'(coherence_pkg::Shared),
      fill_install_q,
      {LINE_BYTES{fill_install_q}},
      fill_image_q[fill] & {(8 * LINE_BYTES) {fill_install_q}}
`ifdef FROST_RVY
      , fill_ctag_q[fill] & {LineTags{fill_install_q}}
`endif
    };
    // A successful fill wakes its waiters once, on the first cycle after the
    // array accepts its install update. Seat admission is closed from then
    // on, so the registered seat mask names every waiter. A waiter that
    // reaches its tag decision before the install completes finds its line
    // blocked by the fill and retries without parking. A primary that waits
    // for its forward is not a waiter: it keeps its seat until the forward.
    // A failed fill wakes every seat with the error.
    assign fill_wake[fill] = run &&
        ((fill_phase_q[fill] == FillInstallWait && !fill_woken_q[fill]) ||
         (fill_phase_q[fill] == FillMemory && fill_done_q[fill] && fill_error_q[fill]));
    always_comb begin
      probe = '0;
      // A victim recall and a clean read dirty data and leave Shared copies;
      // a flush or an invalidate removes every copy, through the CPU cut.
      probe.opcode = fill_cmo_q[fill] && !fill_cmo_clean_q[fill] ?
          coherence_pkg::ProbeInvalidate : coherence_pkg::ProbeRead;
      probe.tid = FillTid + 6'(fill);
      probe.addr = fill_old_addr_q[fill] | ADDR_WIDTH'(int'(fill_sector_q[fill]) * 32);
      probe.reason = fill_cmo_q[fill] && !fill_cmo_clean_q[fill] ?
          coherence_pkg::Write : coherence_pkg::Replace;
      absorbed_ack = '0;
      absorbed_ack.hart = reply.hart;
      absorbed_ack.put_id = reply.put_id;
      absorbed_ack.epoch = reply.put_epoch;
      absorbed_ack.addr = reply.addr;
      absorbed_ack.absorbed = 1'b1;
      absorbed_ack.tid = reply.tid;
    end
    // Keep the next state of fill_read_sent_q without a row-read acceptance in
    // one node so read_ready enters in one LUT.
    (* keep = "true" *) logic fill_read_sent_hold;
    assign fill_read_sent_hold = (run && allocate) ?
        (lookup_cmo_q ? !array_hit : array_state == coherence_pkg::Invalid) :
        fill_read_sent_q[fill];
    always_ff @(posedge i_clk) begin
      if (rst_self) fill_read_sent_q[fill] <= 1'b0;
      else
        fill_read_sent_q[fill] <= fill_read_sent_hold ||
            (run && read_valid[Client] && read_ready[Client]);
    end
    always_ff @(posedge i_clk) begin
      if (rst_self) begin
        fill_live_q[fill] <= 1'b0;
        fill_blocking_q[fill] <= 1'b0;
        recall_phase_q[fill] <= RecallDone;
        fill_addr_q[fill] <= '0;
        fill_old_addr_q[fill] <= '0;
        fill_way_q[fill] <= '0;
        fill_wb_q[fill] <= '0;
        fill_sent_q[fill] <= 1'b0;
        fill_done_q[fill] <= 1'b0;
        fill_error_q[fill] <= 1'b0;
        fill_woken_q[fill] <= 1'b0;
        fill_victim_q[fill] <= 1'b0;
        fill_read_done_q[fill] <= 1'b0;
        fill_sector_q[fill] <= 1'b0;
        fill_dirty_q[fill] <= 1'b0;
        fill_dirty_sectors_q[fill] <= '0;
        fill_seat_count_q[fill] <= '0;
        fill_primary_q[fill] <= '0;
        fill_primary_upper_q[fill] <= 1'b0;
        fill_primary_ident_q[fill] <= '0;
        fill_primary_tid_q[fill] <= '0;
        fill_primary_getm_q[fill] <= 1'b0;
        fill_zero_q[fill] <= 1'b0;
        fill_forward_q[fill] <= 1'b0;
        fill_write_q[fill] <= 1'b0;
        fill_prefetch_q[fill] <= 1'b0;
        fill_ack_q[fill] <= '0;
        fill_cmo_q[fill] <= 1'b0;
        fill_cmo_hit_q[fill] <= 1'b0;
        fill_cmo_clean_q[fill] <= 1'b0;
        fill_cmo_inval_q[fill] <= 1'b0;
        fill_cmo_wb_q[fill] <= 1'b0;
      end else begin
        if (o_mem_req_valid && i_mem_req_ready && o_mem_req_id == 5'(fill))
          fill_sent_q[fill] <= 1'b1;
        if (i_mem_resp_valid && i_mem_resp_id == 5'(fill)) begin
          fill_done_q[fill]  <= 1'b1;
          fill_error_q[fill] <= i_mem_resp_error;
        end
        // A CMO's line write is answered when its slot is, stopped or not.
        if (i_mem_resp_valid && i_mem_resp_id == 5'(16 + int'(fill_wb_q[fill])) &&
            !i_mem_resp_error)
          fill_cmo_wb_q[fill] <= 1'b0;
        if (run) begin
          // A forward takes the primary's seat away on the edge it is
          // accepted, beside any seats added or released then.
          fill_seat_count_q[fill] <= fill_seat_count_q[fill] + fill_add_count[fill] - 2'(forwarded);
          if (forwarded) begin
            fill_primary_q[fill] <= '0;
            fill_forward_q[fill] <= 1'b0;
          end
          if (fill_forward_set[fill]) fill_forward_q[fill] <= 1'b1;
          if (allocate) begin
            fill_addr_q[fill] <= {decision_addr[ADDR_WIDTH-1:OffsetBits], {OffsetBits{1'b0}}};
            // A CMO's fill recalls its own line; the response's way is the
            // line's on a hit, and on a miss a way the fill excludes but
            // never reads or writes.
            fill_old_addr_q[fill] <= lookup_cmo_q ?
                {decision_addr[ADDR_WIDTH-1:OffsetBits], {OffsetBits{1'b0}}} : array_addr;
            fill_way_q[fill] <= array_way;
            fill_wb_q[fill] <= wb_free_index;
            fill_victim_q[fill] <= array_state != coherence_pkg::Invalid || lookup_cmo_q;
            // Neither a zero fill nor a CMO reads memory. A CMO's fill never
            // reaches FillMemory, so its done flag stays clear: it holds no
            // memory response.
            fill_sent_q[fill] <= zero_fill || lookup_cmo_q;
            fill_done_q[fill] <= zero_fill;
            fill_error_q[fill] <= 1'b0;
            fill_zero_q[fill] <= zero_fill;
            fill_woken_q[fill] <= 1'b0;
            fill_read_done_q[fill] <= lookup_cmo_q ? !array_hit :
                array_state == coherence_pkg::Invalid;
            fill_sector_q[fill] <= 1'b0;
            fill_dirty_q[fill] <= array_state == coherence_pkg::Modified &&
                (!lookup_cmo_q || array_hit);
            fill_cmo_q[fill] <= lookup_cmo_q;
            fill_cmo_hit_q[fill] <= lookup_cmo_q && array_hit;
            fill_cmo_clean_q[fill] <= lookup_cmo_q && decision_opcode == coherence_pkg::CleanBlock;
            fill_cmo_inval_q[fill] <= lookup_cmo_q && decision_opcode == coherence_pkg::InvalBlock;
            fill_cmo_wb_q[fill] <= 1'b0;
            fill_dirty_sectors_q[fill] <= '0;
            fill_seat_count_q[fill] <= lookup_prefetch_q ? 2'd0 : 2'd1;
            fill_primary_q[fill] <= forwardable ? COMPLETIONS'(1) << decision_tid : '0;
            fill_primary_upper_q[fill] <= LINE_BYTES == 64 && decision_addr[5];
            fill_primary_ident_q[fill] <= decision_q;
            fill_primary_tid_q[fill] <= decision_tid;
            fill_primary_getm_q[fill] <= coherence_pkg::is_getm(decision_opcode);
            fill_forward_q[fill] <= 1'b0;
            fill_prefetch_q[fill] <= lookup_prefetch_q;
            fill_write_q[fill] <= decision_opcode == coherence_pkg::DMAWrite;
          end
          if (array_response && join_fill[fill]) begin
            fill_seat_count_q[fill] <= fill_seat_count_q[fill] + fill_add_count[fill] + 1'b1 -
                2'(forwarded);
          end
          if (fill_phase_q[fill] == FillReady && pin_valid &&
              fill_seats_q[fill][CompletionBits'(decision_tid)]) begin
            fill_seat_count_q[fill] <= fill_seat_count_q[fill] - 1'b1 - 2'(forwarded);
          end
          if (fill_phase_q[fill] == FillReady && fill_seats_q[fill] == 0) fill_live_q[fill] <= 1'b0;
          if (array_data_valid && array_data_token == TokenBits'(Client))
            fill_read_done_q[fill] <= 1'b1;
          if (probe_valid[Client] && probe_ready[Client]) recall_phase_q[fill] <= RecallWait;
          if (i_r_valid && fill_r_ready[fill]) begin
            if (reply.data_valid) begin
              fill_dirty_q[fill] <= 1'b1;
              for (int sector = 0; sector < LINE_BYTES / 32; sector++)
              if ((LINE_BYTES == 64 && reply.addr[5]) == 1'(sector))
                fill_dirty_sectors_q[fill][sector] <= 1'b1;
            end
            if (!reply.error) begin
              if (reply.absorbed) begin
                fill_ack_q[fill] <= absorbed_ack;
                recall_phase_q[fill] <= RecallAck;
              end else recall_phase_q[fill] <= RecallDone;
            end
          end
          if (ack_valid[Client] && ack_ready[Client]) recall_phase_q[fill] <= RecallDone;
          if (fill_phase_q[fill] == FillRecall && recall_phase_q[fill] == RecallDone &&
              LINE_BYTES == 64 && !fill_sector_q[fill]) begin
            fill_sector_q[fill]  <= 1'b1;
            recall_phase_q[fill] <= RecallOffer;
          end
          if (fill_phase_q[fill] == FillMemory && fill_done_q[fill] && fill_error_q[fill]) begin
            fill_live_q[fill] <= 1'b0;
            fill_blocking_q[fill] <= 1'b0;
            fill_seat_count_q[fill] <= '0;
            fill_primary_q[fill] <= '0;
          end
          if (fill_phase_q[fill] == FillInstallWait) fill_woken_q[fill] <= 1'b1;
          // A CMO's dirty line leaves for memory from its write-back slot,
          // and the CMO waits for that write's B.
          if (fill_phase_q[fill] == FillDetach && fill_cmo_q[fill] && fill_dirty_q[fill] &&
              !fill_cmo_inval_q[fill])
            fill_cmo_wb_q[fill] <= 1'b1;
          if (fill_phase_q[fill] == FillCmoGrant && forwarded) begin
            fill_live_q[fill] <= 1'b0;
            fill_blocking_q[fill] <= 1'b0;
            fill_cmo_q[fill] <= 1'b0;
          end
          if (fill_phase_q[fill] == FillInstallWait && array_updated &&
              array_updated_token == TokenBits'(Client))
            fill_blocking_q[fill] <= 1'b0;
          // Allocation finds the fill free, where no update above applies, so
          // its writes come last and the late decision selects them last.
          if (allocate) begin
            fill_live_q[fill] <= 1'b1;
            fill_blocking_q[fill] <= 1'b1;
            recall_phase_q[fill] <= RecallOffer;
          end
        end
      end
    end
  end

  // Fills that may forward take turns: the first at or after the fill after
  // the last one forwarded, else the first. forward_later_q[fill] holds fill
  // > the last fill forwarded, and holds every fill after the highest one
  // forwards. The pick offers its primary's slot, its way and the primary's
  // sector of its line, all from registers. The completion table accepts
  // while its forward buffer is free; the slot then holds its grant, and the
  // sector stays in forward_data_q until that grant's G.
  function automatic logic [FILLS-1:0] forward_turn(input logic [FILLS-1:0] ready,
                                                    input logic [FILLS-1:0] later);
    forward_turn = '0;
    for (int fill = FILLS - 1; fill >= 0; fill--)
    if (|(ready & later) ? ready[fill] && later[fill] : ready[fill])
      forward_turn = FILLS'(1) << fill;
  endfunction
  function automatic logic [FILLS-1:0] forward_after(input logic [FILLS-1:0] pick);
    for (int fill = 0; fill < FILLS; fill++)
    forward_after[fill] = pick[FILLS-1] || (pick & ((FILLS'(1) << fill) - FILLS'(1))) != 0;
  endfunction
  // forward_pick_q holds the turn of the current state, formed from the
  // next state: the fills that may forward, without an accepted forward's
  // fill and with each primary entering FillInstall or FillCmoGrant, and
  // the turn past an accepted forward's fill. An allocation finds its fill free, so
  // it never clears a fill that may forward, and the late decision stays
  // out of the pick.
  // The turn forms for both outcomes of this cycle's memory response, which
  // arrives late: without it, the fills that may forward are the registered
  // ones, completed reads starting installation, and ready CMO grants. A
  // successful response also enables its candidate fill.
  // The response and acceptance select
  // among the four prepared turns last.
  assign forward_response_good = run && i_mem_resp_valid && !i_mem_resp_error;
  logic [FILLS-1:0] forward_pick_next;
  coherence_home_forward_next #(
      .FILLS(FILLS)
  ) u_forward_next (
      .i_ready_early(fill_forward_q | (run ? forward_install_done : '0)),
      .i_ready_response(run ? forward_install_candidate : '0),
      .i_response_good(forward_response_good),
      .i_later(forward_later_q),
      .i_pick(forward_pick_q),
      .i_after_pick(forward_after(forward_pick_q)),
      .i_accept(forward_accept),
      .o_pick_next(forward_pick_next)
  );
  always_ff @(posedge i_clk) begin
    if (rst_self) forward_pick_q <= '0;
    else forward_pick_q <= forward_pick_next;
  end
  assign forward_pick = forward_pick_q;
  always_comb begin
    forward_slots  = '0;
    forward_way    = '0;
    forward_data   = '0;
    forward_result = '0;
    for (int fill = 0; fill < FILLS; fill++) begin
      if (forward_pick[fill]) begin
        forward_slots |= fill_primary_q[fill];
        forward_way |= fill_way_q[fill];
        forward_data  |= 256'(fill_image_q[fill] >>
            (LINE_BYTES == 64 && fill_primary_upper_q[fill] ? 256 : 0));
        forward_result.q |= fill_primary_ident_q[fill];
        forward_result.tid |= fill_primary_tid_q[fill];
        forward_result.addr |= fill_addr_q[fill] |
            ADDR_WIDTH'(LINE_BYTES == 64 && fill_primary_upper_q[fill] ? 32 : 0);
        // With 64-byte lines a zero fill's grant tells its requester that the
        // upper sector's zeros are performed here.
        forward_result.opcode |= fill_cmo_q[fill] ? coherence_pkg::GrantAck :
            fill_zero_q[fill] ?
            (LINE_BYTES == 64 ? coherence_pkg::GrantMZero : coherence_pkg::GrantM) :
            fill_primary_getm_q[fill] ? coherence_pkg::GrantM : coherence_pkg::GrantS;
      end
    end
  end
  assign forward_valid  = run && |fill_forward_q;
  assign forward_accept = forward_valid && forward_ready;
  always_ff @(posedge i_clk) begin
    if (forward_accept) forward_data_q <= forward_data;
    if (rst_self) forward_later_q <= '1;
    else if (forward_accept) forward_later_q <= forward_after(forward_pick);
  end

  if (RVY) begin : gen_forward_ctag
    // Loop index in the named block (no unnamed scope): the build without RVY
    // keeps its scope numbering.
    always_comb begin : forward_ctag_select
      int fill;
      forward_ctag = '0;
      for (fill = 0; fill < FILLS; fill++)
      if (forward_pick[fill])
        forward_ctag |= 2'(fill_ctag_q[fill] >>
            (LINE_BYTES == 64 && fill_primary_upper_q[fill] ? 2 : 0));
    end
    always_ff @(posedge i_clk) if (forward_accept) forward_ctag_q <= forward_ctag;
  end else begin : gen_no_forward_ctag
    assign forward_ctag   = '0;
    assign forward_ctag_q = '0;
  end

  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_fill_memory
    assign memory_valid[fill]   = run && fill_phase_q[fill] != FillFree && !fill_sent_q[fill];
    assign memory_payload[fill] = {1'b0, fill_addr_q[fill], {(8 * LINE_BYTES) {1'b0}}, 5'(fill)};
  end
  for (genvar wb = 0; wb < NUM_WB; wb++) begin : gen_wb_memory
    assign memory_valid[FILLS+wb]   = run && wb_valid_q[wb] && wb_frozen_q[wb] && !wb_sent_q[wb];
    assign memory_payload[FILLS+wb] = {1'b1, wb_addr_q[wb], wb_held_q[wb], 5'(16 + wb)};
  end
  always_comb begin
    memory_pick  = '0;
    memory_first = '0;
    memory_found = 1'b0;
    memory_after = 1'b0;
    memory_ready = '0;
    for (int source_idx = MemorySources - 1; source_idx >= 0; source_idx--) begin
      if (memory_valid[source_idx]) begin
        memory_found = 1'b1;
        memory_first = MemorySelectBits'(source_idx);
        if (source_idx >= int'(memory_next_q)) begin
          memory_after = 1'b1;
          memory_pick  = MemorySelectBits'(source_idx);
        end
      end
      if (o_mem_req_valid && i_mem_req_ready &&
          o_mem_req_id == (source_idx < FILLS ? 5'(source_idx) : 5'(16+source_idx-FILLS)))
        memory_ready[source_idx] = 1'b1;
    end
    if (!memory_after) memory_pick = memory_first;
  end
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      memory_out_valid <= 1'b0;
      memory_next_q <= '0;
    end else begin
      if (o_mem_req_valid && i_mem_req_ready) memory_out_valid <= 1'b0;
      if (!memory_out_valid && run && memory_found) begin
        memory_out_valid <= 1'b1;
        if (memory_pick == MemorySelectBits'(MemorySources - 1)) memory_next_q <= '0;
        else memory_next_q <= memory_pick + 1'b1;
      end
    end
  end
  logic [NUM_WB-1:0][LINE_BYTES/32-1:0] wb_take_array, wb_take_reply;
  logic [NUM_WB-1:0][FILLS-1:0] wb_owner;
  always_comb begin
    wb_take_array = '0;
    wb_take_reply = '0;
    for (int wb = 0; wb < NUM_WB; wb++)
    for (int fill = 0; fill < FILLS; fill++) begin
      wb_owner[wb][fill] = fill_wb_q[fill] == WbBits'(wb) && wb_valid_q[wb] && !wb_frozen_q[wb];
      for (int sector = 0; sector < LINE_BYTES / 32; sector++) begin
        if (wb_owner[wb][fill] && array_data_valid &&
            array_data_token == TokenBits'(RESULTS + fill) && !fill_dirty_sectors_q[fill][sector])
          wb_take_array[wb][sector] = 1'b1;
        if (wb_owner[wb][fill] && i_r_valid && fill_r_ready[fill] && reply.data_valid &&
            (LINE_BYTES == 64 && reply.addr[5]) == 1'(sector))
          wb_take_reply[wb][sector] = 1'b1;
      end
    end
  end
  // The request payload has no reset and loads on every cycle without a
  // held request, so its enable is memory_out_valid alone rather than the
  // sources' reduction; the last such load is the presenting edge's. Every
  // reader takes it with o_mem_req_valid: the home's own sent and ready
  // terms, and downstream the memory fabric, which captures a cache
  // request only at its handshake.
  always_ff @(posedge i_clk) begin
    if (!memory_out_valid) memory_out <= memory_payload[memory_pick];
  end
  // RVY: the request's tags load with its payload: a write-back's slot tags,
  // zero for a fill's read.
  if (RVY) begin : gen_memory_ctag
    always_ff @(posedge i_clk)
      if (!memory_out_valid)
        memory_ctag_out <= int'(memory_pick) >= FILLS ?
            wb_held_ctag_q[int'(memory_pick) - FILLS] : '0;
  end else begin : gen_no_memory_ctag
    assign memory_ctag_out = '0;
  end
`ifdef HOME_CAPTURE_LOCAL_PROOF
  // The memory packet agrees with a register loaded only on admission.
  // Reset may recur at any point; comparison starts after its first edge.
  // The local proof opens the packet producer at the assignment, without
  // cutting through its aliases into the writeback registers.
  (* anyseq *) logic [FILLS+NUM_WB-1:0][MemoryBits-1:0] f_capture_payload;
  logic [MemoryBits-1:0] f_capture_memory_q;
  logic [NUM_WB-1:0][8*LINE_BYTES-1:0] f_capture_wb, f_capture_wb_next;
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      f_capture_reset_seen_q <= 1'b1;
      f_capture_memory_q <= '0;
    end else if (!memory_out_valid && run && memory_found)
      f_capture_memory_q <= memory_payload[memory_pick];
    if (f_capture_reset_seen_q)
      p_capture_wb : assert (f_capture_wb == $past(f_capture_wb_next));
    if (f_capture_reset_seen_q && !rst_self && o_mem_req_valid)
      p_capture_memory : assert (memory_out == f_capture_memory_q);
    if (f_capture_reset_seen_q && !rst_self) begin
      p_capture_install : assert (f_capture_install == f_capture_decode_install);
      p_capture_invalidate : assert (f_capture_invalidate == f_capture_decode_invalidate);
    end
  end
`endif
  // Capture the single reply once. The destination decode now ends at
  // one bit per sector. Hold both parts of the image across reset.
  always_ff @(posedge i_clk) begin
    if (!rst_self) begin
      wb_reply_q <= reply.data;
      wb_reply_run_q <= run;
      wb_take_reply_q <= wb_take_reply;
    end
  end
  if (RVY) begin : gen_wb_reply_ctag
    always_ff @(posedge i_clk) if (!rst_self) wb_reply_ctag_q <= `FROST_COH_CTAG_OF(reply);
  end else begin : gen_no_wb_reply_ctag
    assign wb_reply_ctag_q = '0;
  end
  for (genvar wb = 0; wb < NUM_WB; wb++) begin : gen_wb_capture
    for (genvar sector = 0; sector < LINE_BYTES / 32; sector++) begin : gen_sector
      wire take_array = run && wb_take_array[wb][sector];
      // An array return replaces the previous image. A reply on the
      // same edge takes priority immediately, even on a fatal recall.
      // Its bytes move into the held copy on the next edge unless a
      // newer array return replaces them.
      always_ff @(posedge i_clk) begin
        if (!rst_self)
          wb_held_q[wb][sector*256+:256] <= take_array ? array_data[sector*256+:256] :
              wb_data_q[wb][sector*256+:256];
      end
`ifdef FROST_XILINX_PRIMS
      // One copy of the reply select per 64-bit slice, so each select net
      // drives 64 of the sector's 256 reply_last LUTs.
      wire [3:0] take_reply_slice;
      for (genvar slice = 0; slice < 4; slice++) begin : gen_reply_select
        (* DONT_TOUCH = "yes" *) LUT2 #(
            .INIT(4'h8)
        ) reply_select (
            .I0(wb_reply_run_q),
            .I1(wb_take_reply_q[wb][sector]),
            .O (take_reply_slice[slice])
        );
      end
      // Native Yosys loses black-box LUT outputs wired directly to bits
      // of an unpacked array. Collect the sector on a packed wire.
      wire [255:0] reply_or_held;
      for (genvar bit_idx = 0; bit_idx < 256; bit_idx++) begin : gen_bit
        (* DONT_TOUCH = "yes" *) LUT3 #(
            .INIT(8'hca)
        ) reply_last (
            .I0(wb_held_q[wb][sector*256+bit_idx]),
            .I1(wb_reply_q[bit_idx]),
            .I2(take_reply_slice[bit_idx/64]),
            .O (reply_or_held[bit_idx])
        );
      end
      assign wb_data_q[wb][sector*256+:256] = reply_or_held;
`else
      assign wb_data_q[wb][sector*256+:256] = wb_reply_run_q && wb_take_reply_q[wb][sector] ?
          wb_reply_q : wb_held_q[wb][sector*256+:256];
`endif
`ifdef HOME_CAPTURE_LOCAL_PROOF
      // The original one-edge priority with independent, arbitrary inputs.
      wire [255:0] f_image = wb_data_q[wb][sector*256+:256];
      assign f_capture_wb[wb][sector*256+:256] = f_image;
      assign f_capture_wb_next[wb][sector*256+:256] = rst_self ? f_image :
          run && wb_take_reply[wb][sector] ? reply.data :
          run && wb_take_array[wb][sector] ? array_data[sector*256+:256] : f_image;
`endif
      // A pending dirty reply overrides the held tags of exactly the
      // sector it supplies. The frozen memory packet uses the held copy.
      if (RVY) begin : gen_wb_ctag
        always_ff @(posedge i_clk) begin
          if (!rst_self)
            wb_held_ctag_q[wb][2*sector+:2] <= take_array ? array_ctag[2*sector+:2] :
                wb_ctag_q[wb][2*sector+:2];
        end
        assign wb_ctag_q[wb][2*sector+:2] = wb_reply_run_q && wb_take_reply_q[wb][sector] ?
            wb_reply_ctag_q : wb_held_ctag_q[wb][2*sector+:2];
      end else begin : gen_no_wb_ctag
        assign wb_held_ctag_q[wb][2*sector+:2] = '0;
        assign wb_ctag_q[wb][2*sector+:2] = '0;
      end
    end
  end
  // The AXI bridge can keep running through a CPU reset.
  assign o_mem_req_valid = memory_out_valid && !rst_self;
  assign {o_mem_req_write, o_mem_req_addr, o_mem_req_data, o_mem_req_id} = memory_out;
  assign o_mem_req_ctag = memory_ctag_out & {LineTags{o_mem_req_write}};
  assign o_mem_req_mask = {LINE_BYTES{o_mem_req_write}};
  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      wb_valid_q  <= '0;
      wb_frozen_q <= '0;
      wb_sent_q   <= '0;
      for (int wb = 0; wb < NUM_WB; wb++) wb_addr_q[wb] <= '0;
    end else begin
      for (int wb = 0; wb < NUM_WB; wb++) begin
        if (o_mem_req_valid && i_mem_req_ready && o_mem_req_id == 5'(16 + wb))
          wb_sent_q[wb] <= 1'b1;
        if (i_mem_resp_valid && i_mem_resp_id == 5'(16 + wb) && !i_mem_resp_error) begin
          wb_valid_q[wb]  <= 1'b0;
          wb_frozen_q[wb] <= 1'b0;
          wb_sent_q[wb]   <= 1'b0;
        end
      end
      if (run) begin
        // A CMO reserves a slot for its own line, resident or not.
        if (array_response && decision_fill &&
            (array_state != coherence_pkg::Invalid || lookup_cmo_q)) begin
          wb_valid_q[wb_free_index] <= 1'b1;
          wb_frozen_q[wb_free_index] <= 1'b0;
          wb_sent_q[wb_free_index] <= 1'b0;
          wb_addr_q[wb_free_index]   <= lookup_cmo_q ?
              {decision_addr[ADDR_WIDTH-1:OffsetBits], {OffsetBits{1'b0}}} : array_addr;
        end
        for (int fill = 0; fill < FILLS; fill++) begin
          if (fill_phase_q[fill] == FillDetach && wb_valid_q[fill_wb_q[fill]] &&
              !wb_frozen_q[fill_wb_q[fill]]) begin
            // An invalidate discards the dirty image.
            if (fill_dirty_q[fill] && !fill_cmo_inval_q[fill]) wb_frozen_q[fill_wb_q[fill]] <= 1'b1;
            else wb_valid_q[fill_wb_q[fill]] <= 1'b0;
          end
        end
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (rst_self) begin
      o_fatal <= 1'b0;
      o_fatal_addr <= '0;
    end else begin
      for (int engine = 0; engine < RESULTS; engine++)
      if (engine_fatal[engine]) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= engine_addr[engine];
      end
      for (int put = 0; put < Puts; put++)
      if (put_phase_q[put] == PutFatal) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= put_addr[put];
      end
      for (int fill = 0; fill < FILLS; fill++)
      if (fill_phase_q[fill] == FillFatal) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= fill_old_addr_q[fill];
      end
      if (work_valid && work_error && coherence_pkg::is_getm(work.opcode)) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= work.addr;
      end
      if (i_mem_resp_valid && i_mem_resp_id[4] && i_mem_resp_error) begin
        o_fatal <= 1'b1;
        o_fatal_addr <= wb_addr_q[WbBits'(i_mem_resp_id)];
      end
    end
  end

  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_perf
    assign filling[fill] = fill_phase_q[fill] != FillFree && !fill_cmo_q[fill];
    assign write_filling[fill] = filling[fill] && fill_write_q[fill];
  end
  always_comb begin
    perf_maintenance = decision_engine ? engine_maintenance[ResultBits'(array_token)] : 1'b0;
    for (int put = 0; put < Puts; put++)
    if (array_token == TokenBits'(RESULTS + FILLS + put)) perf_maintenance = put_maintenance[put];
    perf_lookup = run && array_response && !perf_maintenance &&
        (!decision_engine || !engine_counted_q[ResultBits'(array_token)]);
  end
  always_ff @(posedge i_clk) begin
    o_perf_events <= '0;
    o_write_perf_events <= '0;
    if (!rst_self) begin
      if (PERF_COUNTERS) begin
        o_write_perf_events.wb_sent <= cache_perf_pkg::MissOutstandingBits'($countones(wb_sent_q));
        o_write_perf_events.wb_valid <=
            cache_perf_pkg::MissOutstandingBits'($countones(wb_valid_q));
        o_write_perf_events.wb_frozen <=
            cache_perf_pkg::MissOutstandingBits'($countones(wb_frozen_q));
        o_write_perf_events.wb_alloc <= run && array_response && decision_fill &&
            (array_state != coherence_pkg::Invalid || lookup_cmo_q);
        o_write_perf_events.prefetch_declined_wb <= run && array_response &&
            lookup_prefetch_q && !array_hit && !decision_blocked &&
            array_state != coherence_pkg::Invalid && !wb_two_free_q;
        o_write_perf_events.dma_accepted <= i_d_valid && o_d_ready &&
            (request_q(i_d) >> 7) == 2 &&
            (request_opcode(i_d) == coherence_pkg::DMARead ||
             request_opcode(i_d) == coherence_pkg::DMAWrite);
      end
      o_perf_events.access <= perf_lookup;
      o_perf_events.hit <= perf_lookup && array_hit;
      o_perf_events.miss <= perf_lookup && !array_hit;
      o_perf_events.miss_outstanding <= cache_perf_pkg::MissOutstandingBits'($countones(filling));
      o_write_perf_events.write_fill_outstanding <= cache_perf_pkg::MissOutstandingBits'($countones(
          write_filling
      ));
      o_perf_events.writeback <= |(memory_valid[FILLS+:NUM_WB] & memory_ready[FILLS+:NUM_WB]);
      // memory_ready decodes the buffered request's acceptance, including
      // a held read accepted after service stops. The fill keeps its kind
      // until completion; zero fills send no read.
      o_perf_events.fill <= |(memory_ready[0+:FILLS] & ~fill_prefetch_q);
      o_perf_events.fill_prefetch <= |(memory_ready[0+:FILLS] & fill_prefetch_q);
      o_perf_events.slot_full_stall <= retry_valid && !retry_park && !perf_maintenance;
      o_perf_events.conflict_stall <= run && array_response &&
          (decision_blocked || (fill_pre && victim_blocked));
      o_write_perf_events.write_fill <= run && array_response && decision_fill &&
          decision_opcode == coherence_pkg::DMAWrite;
    end
  end

  if (NUM_WB < 1 || NUM_WB > 16 || FILLS < 1 || FILLS > 16 ||
      PREFETCH_RESERVE >= FILLS) begin : gen_invalid
    initial $fatal(1, "coherence_home: invalid capacity");
  end
`ifndef SYNTHESIS
  logic reference_join;
  logic [FillBits-1:0] reference_join_index;
  always_comb begin
    reference_join = 1'b0;
    reference_join_index = '0;
    for (int fill = FILLS - 1; fill >= 0; fill--)
    if (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillReady && same_block(
            fill_addr_q[fill], decision_addr
        )) begin
      reference_join = fill_phase_q[fill] != FillInstallWait &&
          !fill_error_q[fill] && !fill_cmo_q[fill] && fill_seat_count_q[fill] < 3 &&
          decision_engine && read_waiter(decision_opcode);
      reference_join_index = FillBits'(fill);
    end
  end
  // Free fills and write-back slots counted from the phases.
  logic [ FILLS-1:0] reference_fill_free;
  logic [NUM_WB-1:0] reference_wb_free;
  logic [4:0] reference_free_fills, reference_free_wbs;
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_reference_fill_free
    assign reference_fill_free[fill] = fill_phase_q[fill] == FillFree;
  end
  assign reference_wb_free = ~wb_valid_q & ~wb_frozen_q;
  assign reference_free_fills = 5'($countones(reference_fill_free));
  assign reference_free_wbs = 5'($countones(reference_wb_free));
  // Direct comparisons that the registered response-cycle terms replace.
  logic reference_blocked, reference_victim;
  always_comb begin
    reference_blocked = 1'b0;
    reference_victim  = 1'b0;
    for (int wb = 0; wb < NUM_WB; wb++)
    if (wb_valid_q[wb]) begin
      if (same_block(wb_addr_q[wb], decision_addr)) reference_blocked = 1'b1;
      if (same_block(wb_addr_q[wb], array_addr)) reference_victim = 1'b1;
    end
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree) begin
      if (same_set(fill_addr_q[fill], array_query) && fill_way_q[fill] == array_way)
        reference_victim = 1'b1;
      if (fill_phase_q[fill] != FillReady && (same_block(
              fill_addr_q[fill], decision_addr
          ) || (fill_victim_q[fill] && same_block(
              fill_old_addr_q[fill], decision_addr
          ))))
        reference_blocked = 1'b1;
    end
    for (int put = 0; put < Puts; put++)
    if (put_phase_q[put] != PutFree && array_token != TokenBits'(RESULTS + FILLS + put)) begin
      if (same_sector(put_addr[put], decision_addr)) reference_blocked = 1'b1;
      if (same_block(put_addr[put], array_addr)) reference_victim = 1'b1;
    end
    for (int engine = 0; engine < RESULTS; engine++)
    if (array_state != coherence_pkg::Invalid && !engine_idle[engine] &&
        array_token != TokenBits'(engine) &&
        engine_opcode[engine] != coherence_pkg::Prefetch && same_block(
            engine_addr[engine], array_addr
        ))
      reference_victim = 1'b1;
  end
  logic reference_put_blocked, reference_ready_q;
  always_comb begin
    reference_put_blocked = array_response && decision_fill &&
        array_state != coherence_pkg::Invalid && same_block(array_addr, selected_put_q.addr);
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillReady && (same_block(
            fill_addr_q[fill], selected_put_q.addr
        ) || (fill_victim_q[fill] && same_block(
            fill_old_addr_q[fill], selected_put_q.addr
        ))))
      reference_put_blocked = 1'b1;
    for (int wb = 0; wb < NUM_WB; wb++)
    if (wb_valid_q[wb] && same_block(wb_addr_q[wb], selected_put_q.addr))
      reference_put_blocked = 1'b1;
  end
  // The owners that block the next cycle's put address now. W readiness
  // registers this reduction, so a hold beyond the current conflicts follows
  // a conflict of the cycle before.
  logic reference_put_owner_next, reference_put_owner_q;
  always_comb begin
    reference_put_owner_next = 1'b0;
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillReady && (same_block(
            fill_addr_q[fill], held_put_next
        ) || (fill_victim_q[fill] && same_block(
            fill_old_addr_q[fill], held_put_next
        ))))
      reference_put_owner_next = 1'b1;
    for (int wb = 0; wb < NUM_WB; wb++)
    if (wb_valid_q[wb] && same_block(wb_addr_q[wb], held_put_next)) reference_put_owner_next = 1'b1;
  end
  logic [ADDR_WIDTH-1:0] reference_held_put_q;
  // held_put_exact_q: the held address of the cycle before is this cycle's
  // selected put's, as it is whenever a put was selected or a W was valid.
  logic held_put_exact_q;
  // Each fill's success wake, recorded from the wake itself.
  logic [FILLS-1:0] reference_woken_q;
  always_ff @(posedge i_clk)
    for (int fill = 0; fill < FILLS; fill++)
      if (rst_self ||
          (run && array_response && decision_fill && fill_free_index == FillBits'(fill)))
        reference_woken_q[fill] <= 1'b0;
      else if (fill_wake[fill] && !fill_error_q[fill]) reference_woken_q[fill] <= 1'b1;
  always_ff @(posedge i_clk) begin
    reference_ready_q <= !rst_self;
    reference_held_put_q <= held_put_next;
    reference_put_owner_q <= reference_put_owner_next;
    held_put_exact_q <= put_selected_q || i_w_valid;
    // The completion table compares live sectors with held_put_next.
    if (sim_reset_seen_q && !rst_self && reference_ready_q) begin
      if (held_put_exact_q) assert (selected_put_q.addr == reference_held_put_q);
      if (put_selected_q) assert (held_put_exact_q);
    end
  end
  // At most one fill reads or recalls into a write-back slot in a cycle.
  logic [NUM_WB-1:0][FILLS-1:0] reference_wb_writers;
  always_comb begin
    for (int wb = 0; wb < NUM_WB; wb++)
    for (int fill = 0; fill < FILLS; fill++)
    reference_wb_writers[wb][fill] = wb_owner[wb][fill] &&
        ((array_data_valid && array_data_token == TokenBits'(RESULTS + fill)) ||
         (i_r_valid && fill_r_ready[fill] && reply.data_valid));
  end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !rst_self && run)
      for (int wb = 0; wb < NUM_WB; wb++) assert ($onehot0(reference_wb_writers[wb]));
  logic [WAYS-1:0] reference_exclude;
  logic exclude_matched_q;
  always_comb begin
    reference_exclude = '0;
    for (int fill = 0; fill < FILLS; fill++)
    if (fill_phase_q[fill] != FillFree && same_set(fill_addr_q[fill], array_query))
      reference_exclude[fill_way_q[fill]] = 1'b1;
    for (int put = 0; put < Puts; put++)
    if ((put_phase_q[put] == PutUpdate || put_phase_q[put] == PutUpdateWait ||
         put_phase_q[put] == PutAck) && same_set(
            put_addr[put], array_query
        ))
      reference_exclude[put_way_q[put]] = 1'b1;
  end
`ifdef COHERENCE_HOME_CONTROL
  // A parallel read that an engine takes (o_take_spec: Service with its read
  // sent and no row read) delivers the engine's data within SpecBound cycles,
  // beside the array's row-read service bounds (f_read_wait_q). Only the
  // UltraRAM array reads in parallel.
  localparam int unsigned SpecBound = 8;
  logic [RESULTS-1:0] f_spec_wait_valid_q;
  logic [3:0] f_spec_wait_q[RESULTS];
  always_ff @(posedge i_clk) begin
    if (rst_self) f_spec_wait_valid_q <= '0;
    else
      for (int engine = 0; engine < RESULTS; engine++) begin
        if (f_spec_wait_valid_q[engine]) begin
          f_spec_wait_q[engine] <= f_spec_wait_q[engine] + 1'b1;
          assert (int'(f_spec_wait_q[engine]) < SpecBound);
          assert (f_read_owner[engine]);
        end
        if (array_data_valid && array_data_token == TokenBits'(engine))
          f_spec_wait_valid_q[engine] <= 1'b0;
        if (engine_take_spec[engine]) begin
          f_spec_wait_valid_q[engine] <= 1'b1;
          f_spec_wait_q[engine] <= '0;
        end
      end
    if (!rst_self && !ULTRA) assert (f_spec_wait_valid_q == '0);
  end
  // The prefetch flags of the lookup belong to its owner from the tag port's
  // acceptance through the decision. An engine whose offer the tag arbiter
  // holds is in Lookup with its lookup not yet sent: a dispatch-cycle offer
  // is held from the cycle the engine enters Lookup.
  always_ff @(posedge i_clk)
    if (!rst_self) begin
      if (FAST_TAG_LAUNCH) begin
        assert (f_array_busy_q == |f_tag_owner);
        if (f_array_busy_q) assert (array_init_done);
      end
      for (int engine = 0; engine < RESULTS; engine++)
      if (tag_selected[engine])
        assert (!engine_idle[engine] && !f_tag_owner[engine] && (engine_lookup[engine] || !run));
      for (int engine = 0; engine < RESULTS; engine++)
      if (f_tag_owner[engine])
        assert (lookup_prefetch_q == engine_prefetch_q[engine] &&
            lookup_fill_q == (engine_prefetch_q[engine] && !engine_nofill_q[engine]) &&
            lookup_cmo_q == engine_cmo_q[engine]);
      for (int put = 0; put < Puts; put++)
      if (f_tag_owner[RESULTS+FILLS+put])
        assert (!lookup_prefetch_q && !lookup_fill_q && !lookup_cmo_q);
    end
  // While the array selects or responds, the query has held since the edge
  // before and no excluding owner changed its address on that edge.
  always_ff @(posedge i_clk)
    if (!rst_self && f_query_held) begin
      for (int fill = 0; fill < FILLS; fill++)
      if (fill_phase_q[fill] != FillFree)
        assert (fill_set_q[fill] == same_set(fill_addr_q[fill], array_query));
      for (int put = 0; put < Puts; put++)
      if (put_phase_q[put] == PutUpdate || put_phase_q[put] == PutUpdateWait ||
          put_phase_q[put] == PutAck)
        assert (put_set_q[put] == same_set(put_addr[put], array_query));
    end
`else
  // Track each engine's done cycle (coherence_home_engine result_taken_q)
  // outside COHERENCE_HOME_CONTROL so a fatal stop landing on that cycle
  // carries the same exemption as the formal check below.
  logic [RESULTS-1:0] sim_engine_done_q;
  always_ff @(posedge i_clk) begin
    if (rst_self) sim_engine_done_q <= '0;
    else if (run) sim_engine_done_q <= engine_result & engine_result_ready;
  end
`endif
  always_ff @(posedge i_clk) begin
    // Checked on each response for the response and selection cycles.
    exclude_matched_q <= array_exclude ==
        (completion_exclude | reference_exclude | streaming_exclude);
    if (sim_reset_seen_q && !rst_self && array_response && reference_ready_q) begin
      assert (exclude_matched_q);
      assert (array_exclude == (completion_exclude | reference_exclude | streaming_exclude));
    end
  end
  always_ff @(posedge i_clk)
    if (sim_reset_seen_q && !rst_self) begin
      // Every current conflict blocks W; any further hold follows a conflict
      // of the cycle before.
      if (reference_ready_q && held_put_exact_q && reference_put_blocked) assert (put_blocked);
      if (reference_ready_q && held_put_exact_q && put_blocked)
        assert (reference_put_blocked || reference_put_owner_q);
      if (array_response) begin
        if (decision_fill && decision_from_engine && engine_non_alloc[ResultBits'(array_token)])
          assert (array_way == '0);
        for (int wb = 0; wb < NUM_WB; wb++) begin
          assert (wb_blocks[wb] == (wb_valid_q[wb] && same_block(wb_addr_q[wb], decision_addr)));
          assert (wb_victims[wb] == (wb_valid_q[wb] && same_block(wb_addr_q[wb], array_addr)));
        end
        for (int fill = 0; fill < FILLS; fill++) begin
          assert (fill_block_q[fill] == same_block(fill_addr_q[fill], decision_addr));
          assert (fill_victims[fill] == (fill_phase_q[fill] != FillFree && same_set(
              fill_addr_q[fill], array_query
          ) && fill_way_q[fill] == array_way));
          assert (fill_blocks[fill] == (fill_phase_q[fill] != FillFree &&
              fill_phase_q[fill] != FillReady && (same_block(
              fill_addr_q[fill], decision_addr
          ) || (fill_victim_q[fill] && same_block(
              fill_old_addr_q[fill], decision_addr
          )))));
        end
        for (int put = 0; put < Puts; put++)
        if (put_phase_q[put] != PutFree && array_token != TokenBits'(RESULTS + FILLS + put)) begin
          assert (put_blocks[put] == same_sector(put_addr[put], decision_addr));
          assert (put_victims[put] == same_block(put_addr[put], array_addr));
        end
        for (int engine = 0; engine < RESULTS; engine++)
        if (!engine_idle[engine] && array_token != TokenBits'(engine))
          assert (engine_victims[engine] == (engine_opcode[engine] != coherence_pkg::Prefetch &&
              same_block(
              engine_addr[engine], array_addr
          )));
        if (held_put_exact_q)
          assert ((held_put_set_q && held_put_tag_q[array_way]) == same_block(
              array_addr, selected_put_q.addr
          ));
        assert (decision_blocked == reference_blocked);
        assert (victim_blocked == reference_victim);
      end
      assert (join_fill == (array_response && reference_join ?
          FILLS'(1) << reference_join_index : FILLS'(0)));
      assert ($onehot0({engine_r_ready, fill_r_ready}));
      assert ((park & wake) == 0);
      // The forward offers one fill that may forward, with its primary's
      // slot and the fill's way and line sector. The registered pick is the
      // turn of the current state.
      assert (forward_pick_q == forward_turn(fill_forward_q, forward_later_q));
      assert ($onehot0(forward_pick) && (forward_pick & ~fill_forward_q) == 0);
      assert ((forward_pick != 0) == (fill_forward_q != 0));
      assert (forward_valid == (run && fill_forward_q != 0));
      for (int fill = 0; fill < FILLS; fill++)
      if (forward_pick[fill]) begin
        assert (forward_slots == fill_primary_q[fill] && forward_way == fill_way_q[fill] &&
            forward_data == 256'(fill_image_q[fill] >>
            (LINE_BYTES == 64 && fill_primary_upper_q[fill] ? 256 : 0)));
        assert (forward_result.tid == fill_primary_tid_q[fill] && !forward_result.error &&
            forward_result.data == '0);
      end
      if (|image_select)
        assert (image_data == (int'(image_index) == RESULTS ? forward_data_q :
            engine_image[ResultBits'(image_index)]));
      if (work_valid && run) assert (engine_idle[work_buffer]);
      if (direct_tag_valid) begin
        assert (tag_request_ready);
        assert (!tag_request_valid && !f_other_tag_valid);
      end
      if (array_response && decision_engine)
        assert (same_block(array_query, engine_addr[ResultBits'(array_token)]));
      for (int engine = 0; engine < RESULTS; engine++)
      if (run) assert (engine_read[engine] == read_valid[engine]);
      if (run) assert ((row_request_valid && row_request_ready) == (|(read_valid & read_ready)));
      for (int put = 0; put < Puts; put++)
      if (array_response && array_token == TokenBits'(RESULTS + FILLS + put))
        assert (same_block(array_query, put_addr[put]));
      if (i_w_valid && o_w_ready) assert (incoming_put.hart == 0 && incoming_put.epoch == 0);
      if (i_mem_resp_valid) begin
        if (i_mem_resp_id[4]) begin
          assert (int'(i_mem_resp_id[3:0]) < NUM_WB);
          assert (wb_valid_q[WbBits'(i_mem_resp_id)] && wb_sent_q[WbBits'(i_mem_resp_id)]);
        end else begin
          assert (int'(i_mem_resp_id) < FILLS);
          assert (fill_phase_q[FillBits'(i_mem_resp_id)] != FillFree &&
            fill_sent_q[FillBits'(i_mem_resp_id)] && !fill_done_q[FillBits'(i_mem_resp_id)]);
        end
      end
      if (array_response && run && decision_fill) begin
        // A CMO's resident line may be pinned by a DMA completion between its
        // result and U; the pin only keeps the way from replacement.
        assert (!decision_blocked && !victim_blocked);
        if (!lookup_cmo_q || !array_hit) assert (!array_exclude[array_way]);
        if (array_state != coherence_pkg::Invalid || lookup_cmo_q) assert (wb_free);
      end
      // A CMO decision never takes the hit path or joins a fill.
      if (array_response && lookup_cmo_q)
        assert (decision_engine && !pin_valid && !decision_join && !lookup_prefetch_q);
      // The prefetch flags belong to the decision in progress, and a
      // prefetch decision never retries, pins, joins or parks.
      if (array_response) begin
        if (decision_engine)
          assert (lookup_prefetch_q ==
              (engine_opcode[ResultBits'(array_token)] == coherence_pkg::Prefetch) &&
              lookup_fill_q == (lookup_prefetch_q && !engine_nofill_q[ResultBits'(array_token)]) &&
              lookup_cmo_q == coherence_pkg::is_cmo(
              engine_opcode[ResultBits'(array_token)]
          ));
          else assert (!lookup_prefetch_q && !lookup_fill_q && !lookup_cmo_q);
        if (lookup_prefetch_q) assert (!retry_valid && !pin_valid && !decision_join);
      end
      // A prefetch allocates only when it may fill, more than PREFETCH_RESERVE
      // fills are free, two ways were available and, for a valid victim, two
      // write-back slots are free.
      if (array_response && run && decision_fill && lookup_prefetch_q) begin
        assert (lookup_fill_q && array_two_available);
        assert (int'(reference_free_fills) > PREFETCH_RESERVE);
        if (array_state != coherence_pkg::Invalid) assert (reference_free_wbs >= 2);
      end
      // A busy engine serves its slot's request (until its result is
      // accepted: in its last Result cycle the slot may already be gone).
      for (int engine = 0; engine < RESULTS; engine++)
      if (!engine_idle[engine]) begin
`ifdef COHERENCE_HOME_CONTROL
        if (!f_engine_done[engine])
`else
        if (!sim_engine_done_q[engine])
`endif
          assert (int'(engine_tid[engine]) < COMPLETIONS &&
              engine_opcode[engine] == waiting_opcode[CompletionBits'(engine_tid[engine])]);
        assert (engine_prefetch_q[engine] == (engine_opcode[engine] == coherence_pkg::Prefetch));
        assert (engine_no_spec_q[engine] == no_spec_opcode(engine_opcode[engine]));
        assert (engine_cmo_q[engine] == coherence_pkg::is_cmo(engine_opcode[engine]));
        if (engine_nofill_q[engine]) assert (engine_prefetch_q[engine]);
      end
      if (tag_request_valid && run) begin
        if (int'(tag_request.token) < RESULTS)
          assert (lookup_spec == (PARALLEL_READ && !no_spec_opcode(
              engine_opcode[ResultBits'(tag_request.token)]
          )));
          else assert (!lookup_spec);
      end
      if (direct_tag_valid) begin
        assert (array_req_spec == (PARALLEL_READ && !no_spec_opcode(work.opcode)));
      end
      for (int fill = 0; fill < FILLS; fill++)
      if (fill_prefetch_q[fill] && fill_phase_q[fill] != FillFree) assert (!fill_write_q[fill]);
      if (array_response && run && !array_hit && array_available)
        assert (!array_exclude[array_way]);
      for (int put = 0; put < Puts; put++) begin
        if (array_response && array_token == TokenBits'(RESULTS + FILLS + put))
          assert (put_phase_q[put] == PutDecision);
        if (array_updated && array_updated_token == TokenBits'(RESULTS + FILLS + put))
          assert (put_phase_q[put] == PutUpdateWait);
      end
      for (int fill = 0; fill < FILLS; fill++) begin
        assert ($countones(fill_seats_q[fill]) <= 3);
        assert (int'(fill_seat_count_q[fill]) == $countones(fill_seats_q[fill]));
        // A successful fill wakes its waiters exactly once: after the array
        // accepts its install update and no later than the install's
        // completion, which every FillReady fill has passed.
        assert (fill_woken_q[fill] == reference_woken_q[fill]);
        if (fill_woken_q[fill])
          assert (fill_phase_q[fill] == FillInstallWait || fill_phase_q[fill] == FillReady ||
              fill_phase_q[fill] == FillFree);
        if (fill_phase_q[fill] == FillReady) assert (fill_woken_q[fill]);
        if (fill_wake[fill]) assert (!fill_woken_q[fill]);
        // No request takes a seat while the install completes, so the wake
        // names every waiter.
        if (fill_phase_q[fill] == FillInstallWait)
          assert (fill_add_seats[fill] == 0 && !join_fill[fill]);
        // A pending primary is one seat of a demand fill: a GetS,
        // LoadReserved or GetM of the fill's block, in the recorded sector.
        // The fill may forward once it holds its line and its install has
        // begun, and a success wake never names its pending primary.
        assert ($onehot0(
            fill_primary_q[fill]
        ) && (fill_primary_q[fill] & ~fill_seats_q[fill]) == 0);
        assert (fill_forward_q[fill] == (fill_primary_q[fill] != 0 &&
            (fill_phase_q[fill] == FillInstall || fill_phase_q[fill] == FillInstallWait ||
             fill_phase_q[fill] == FillReady || fill_phase_q[fill] == FillCmoGrant)));
        // A fill's address is block aligned and a slot's is sector aligned,
        // so the fill's address and recorded sector give the primary's.
        if (fill_phase_q[fill] != FillFree) assert (fill_addr_q[fill][OffsetBits-1:0] == 0);
        if (fill_primary_q[fill] != 0) begin
          assert (fill_phase_q[fill] != FillFree && !fill_prefetch_q[fill] && !fill_write_q[fill]);
          for (int slot = 0; slot < COMPLETIONS; slot++)
          if (fill_primary_q[fill][slot]) begin
            assert (waiting_opcode[slot] == coherence_pkg::GetS ||
                waiting_opcode[slot] == coherence_pkg::LoadReserved ||
                coherence_pkg::is_getm(
                waiting_opcode[slot]
            ) || coherence_pkg::is_cmo(
                waiting_opcode[slot]
            ));
            // A CMO's fill's primary is the CMO that allocated it, of its kind.
            assert (fill_cmo_q[fill] == coherence_pkg::is_cmo(waiting_opcode[slot]));
            if (fill_cmo_q[fill])
              assert (fill_cmo_clean_q[fill] ==
                  (waiting_opcode[slot] == coherence_pkg::CleanBlock) &&
                  fill_cmo_inval_q[fill] == (waiting_opcode[slot] == coherence_pkg::InvalBlock));
            // A zero fill's primary is the GetMZero that allocated it.
            assert (fill_zero_q[fill] == (waiting_opcode[slot] == coherence_pkg::GetMZero));
            assert (same_block(waiting_addr[slot], fill_addr_q[fill]));
            if (LINE_BYTES == 64) assert (waiting_addr[slot][5] == fill_primary_upper_q[fill]);
            assert (fill_primary_ident_q[fill] == request_q(
                waiting_request[slot]
            ) && fill_primary_tid_q[fill] == 6'(slot) &&
                fill_primary_getm_q[fill] == coherence_pkg::is_getm(
                waiting_opcode[slot]
            ));
          end
        end
        if (fill_wake[fill] && !fill_error_q[fill]) assert ((wake & fill_primary_q[fill]) == 0);
        // A zero fill reads no memory: its read is done from allocation, its
        // image is zero from the next edge, and it is a demand GetMZero's fill.
        if (fill_phase_q[fill] != FillFree && fill_zero_q[fill]) begin
          assert (fill_sent_q[fill] && fill_done_q[fill] && !fill_error_q[fill]);
          assert (!fill_prefetch_q[fill] && !fill_write_q[fill] && fill_primary_getm_q[fill]);
          if (fill_phase_q[fill] != FillReady && fill_phase_q[fill] != FillInstallWait)
            assert (zero_clear_q[fill] || fill_image_q[fill] == '0);
        end
        // The zero image clears on the edge after allocation, while the fill
        // waits on memory or recalls its victim and offers no update or
        // forward; and a zero fill never takes a response.
        if (zero_clear_q[fill]) begin
          assert (fill_zero_q[fill] && !fill_forward_q[fill]);
          assert (!(i_mem_resp_valid && i_mem_resp_id == 5'(fill)));
          assert (fill_phase_q[fill] == FillMemory || fill_phase_q[fill] == FillRecall);
        end
        if (memory_valid[fill]) assert (!fill_zero_q[fill]);
        // A CMO's fill reads no memory and installs nothing; only it enters
        // FillCmo and FillCmoGrant, which it reaches with its write's B and
        // its resident tag invalidated, holding its primary's seat alone.
        if (fill_phase_q[fill] != FillFree && fill_cmo_q[fill]) begin
          assert (fill_sent_q[fill] && !fill_done_q[fill] && !fill_error_q[fill] &&
              !fill_zero_q[fill] && !fill_prefetch_q[fill] && !fill_write_q[fill]);
          assert (fill_phase_q[fill] == FillRecall || fill_phase_q[fill] == FillDetach ||
              fill_phase_q[fill] == FillInvalidate || fill_phase_q[fill] == FillInvalidateWait ||
              fill_phase_q[fill] == FillCmo || fill_phase_q[fill] == FillCmoGrant ||
              fill_phase_q[fill] == FillFatal);
          assert (fill_old_addr_q[fill] == fill_addr_q[fill] && fill_victim_q[fill]);
          assert (fill_seats_q[fill] == fill_primary_q[fill]);
          if (fill_phase_q[fill] == FillCmoGrant) assert (!fill_cmo_wb_q[fill]);
          if (!fill_cmo_hit_q[fill]) assert (fill_read_done_q[fill]);
`ifndef FORMAL
          // A line the L2 lacked has no dirty copy anywhere (every Modified
          // L1D sector has a resident L2 destination), so its recall brings
          // no data. The home's formal harness drives free replies; the
          // cluster benches check this with the L1D.
          if (!fill_cmo_hit_q[fill]) begin
            assert (!fill_dirty_q[fill]);
            if (i_r_valid && fill_r_ready[fill]) assert (!reply.data_valid);
          end
`endif
        end
        if (fill_phase_q[fill] == FillCmo || fill_phase_q[fill] == FillCmoGrant)
          assert (fill_cmo_q[fill]);
        // No lost dirty data: a clean's or a flush's dirty line is in a
        // frozen slot, written, from FillDetach until its B; an invalidate
        // never writes memory.
        if (fill_cmo_wb_q[fill]) begin
          assert (fill_cmo_q[fill] && fill_dirty_q[fill] && !fill_cmo_inval_q[fill]);
          assert (fill_phase_q[fill] == FillInvalidate ||
              fill_phase_q[fill] == FillInvalidateWait || fill_phase_q[fill] == FillCmo);
          assert (wb_valid_q[fill_wb_q[fill]] && wb_frozen_q[fill_wb_q[fill]]);
          assert (wb_addr_q[fill_wb_q[fill]] == fill_addr_q[fill]);
        end
        if (fill_cmo_q[fill] && (fill_phase_q[fill] == FillRecall ||
            fill_phase_q[fill] == FillDetach)) begin
          assert (!fill_cmo_wb_q[fill]);
          assert (wb_addr_q[fill_wb_q[fill]] == fill_addr_q[fill]);
        end
        if (fill_phase_q[fill] == FillDetach && fill_cmo_q[fill])
          assert (wb_valid_q[fill_wb_q[fill]] && !wb_frozen_q[fill_wb_q[fill]]);
        if (fill_phase_q[fill] != FillFree) assert (int'(fill_way_q[fill]) < WAYS);
        if (fill_phase_q[fill] == FillFree) assert (!fill_cmo_q[fill]);
        // A seated request's decision takes its completion pin only from a
        // ready fill, which releases the seat on the same edge; a forward
        // gives the primary its pin and releases its seat in any phase it
        // may forward in.
        if (pin_valid && fill_phase_q[fill] != FillFree &&
            fill_seats_q[fill][CompletionBits'(decision_tid)])
          assert (fill_phase_q[fill] == FillReady);
        if (array_data_valid && array_data_token == TokenBits'(RESULTS + fill)) begin
          assert (fill_phase_q[fill] == FillRecall || fill_phase_q[fill] == FillFatal);
          assert (wb_valid_q[fill_wb_q[fill]] && !wb_frozen_q[fill_wb_q[fill]]);
        end
        if (fill_phase_q[fill] == FillRecall || fill_phase_q[fill] == FillDetach)
          assert (wb_valid_q[fill_wb_q[fill]] && !wb_frozen_q[fill_wb_q[fill]]);
        for (int other = fill + 1; other < FILLS; other++)
        if (fill_phase_q[fill] != FillFree && fill_phase_q[other] != FillFree) begin
          assert (!same_block(fill_addr_q[fill], fill_addr_q[other]));
          assert (!(same_set(
              fill_addr_q[fill], fill_addr_q[other]
          ) && fill_way_q[fill] == fill_way_q[other]));
        end
      end
    end
`endif
`ifdef HOME_SEAT_NEXT_LOCAL_PROOF
`elsif FORMAL
  logic f_past_valid = 1'b0;
  logic [31:0] f_memory_pending_q;
`ifdef COHERENCE_HOME_PREFETCH_COVER
  logic [FILLS-1:0] f_prefetch_ready, f_prefetch_seated, f_prefetch_failed;
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_prefetch_cover_terms
    assign f_prefetch_ready[fill] = fill_prefetch_q[fill] && fill_phase_q[fill] == FillReady;
    assign f_prefetch_seated[fill] = fill_prefetch_q[fill] && fill_phase_q[fill] == FillMemory &&
        fill_seats_q[fill] != 0;
    assign f_prefetch_failed[fill] = fill_prefetch_q[fill] && fill_phase_q[fill] == FillMemory &&
        fill_done_q[fill] && fill_error_q[fill];
  end
`endif
  (* anyconst *) logic [OffsetBits-1:0] f_byte;
`ifdef COHERENCE_HOME_WB_PROOF
  // The last data reply leaves RecallWait. The owner still has to
  // reach RecallDone, enter FillDetach and freeze before memory can
  // select this slot. No other live fill may freeze it in the meantime.
  logic [NUM_WB-1:0] f_pending_reply;
  for (genvar wb = 0; wb < NUM_WB; wb++) begin : gen_wb_frozen_image
    assign f_pending_reply[wb] = wb_reply_run_q && (|wb_take_reply_q[wb]);
  end
  always_ff @(posedge i_clk) begin
    if (!rst_self) p_wb_no_pending : assert ((f_pending_reply & wb_frozen_q) == '0);
  end
  // The free-input write-back proof also checks the registered advice and
  // the independent allocation rule. Count occupied slots in the reference.
  if (NUM_WB == 4) begin : gen_wb4_checks
    always_ff @(posedge i_clk) begin
      if (f_past_valid && !rst_self && !$past(rst_self)) begin
        p_pf_room_tracks_wb :
        assert (o_prefetch_room == $past(
            $countones(fill_live_q) < FILLS - PREFETCH_RESERVE && $countones(wb_valid_q) <= 2
        ));
      end
      if (!rst_self) begin
        p_wb4_free :
        assert (wb_free_any == !(&wb_valid_q) && (!wb_free_any || !wb_valid_q[wb_free_index]));
        if (run && array_response && decision_fill && lookup_prefetch_q &&
            array_state != coherence_pkg::Invalid)
          p_pf_alloc_leaves_wb : assert ($countones(wb_valid_q | wb_frozen_q) <= 2);
      end
    end
  end
  // A watched byte of each fill's memory response stays in its image, and a
  // forward from that fill offers it at the same offset of the sector when
  // the byte lies in the primary's sector. This task runs on free data; the
  // control tasks keep their payloads at zero.
  logic [7:0] f_fill_byte_q[FILLS];
  always_ff @(posedge i_clk)
    for (int fill = 0; fill < FILLS; fill++) begin
      if (i_mem_resp_valid && i_mem_resp_id == 5'(fill))
        f_fill_byte_q[fill] <= i_mem_resp_data[8*f_byte+:8];
      if (run && fill_zero_alloc[fill]) f_fill_byte_q[fill] <= '0;
      if (!rst_self && fill_done_q[fill] && !zero_clear_q[fill]) begin
        assert (fill_image_q[fill][8*f_byte+:8] == f_fill_byte_q[fill]);
        if (forward_pick[fill] &&
            (LINE_BYTES != 64 || f_byte[OffsetBits-1] == fill_primary_upper_q[fill]))
          assert (forward_data[8*int'(f_byte[4:0])+:8] == f_fill_byte_q[fill]);
      end
    end
`ifdef COHERENCE_HOME_WB_COVER
  always_ff @(posedge i_clk) begin
    if (!rst_self) begin
      c_wb4_pf_alloc_with_2_wb_busy :
      cover (run && array_response && decision_fill && lookup_prefetch_q &&
             array_state == coherence_pkg::Modified && $countones(wb_sent_q) == 2);
      c_wb4_pf_room_drops_at_3 :
      cover ($countones(wb_valid_q) == 3 && !o_prefetch_room &&
             $countones(~fill_live_q) > PREFETCH_RESERVE);
      c_wb4_all_four_active : cover (&wb_valid_q && &wb_sent_q);
      c_wb_forward_nonzero_upper :
      cover (fill_done_q[0] && !zero_clear_q[0] && forward_pick[0] &&
             fill_primary_upper_q[0] && f_byte[OffsetBits-1] && f_fill_byte_q[0] != 8'h00);
      c_wb_zero_fill_done :
      cover (fill_done_q[0] && zero_clear_q[0] && f_fill_byte_q[0] == 8'h00);
    end
    if (f_past_valid && !rst_self && !$past(rst_self)) begin
      c_wb_frozen_nonzero_hold :
      cover (wb_valid_q[0] && wb_frozen_q[0] && $past(wb_frozen_q[0]) &&
             (wb_data_q[0][8*f_byte+:8] != 8'h00));
      c_wb_mem_req_stall_nonzero :
      cover ($past(o_mem_req_valid && !i_mem_req_ready) && o_mem_req_valid &&
             (o_mem_req_data[7:0] != 8'h00));
    end
  end
`endif
`endif
`ifdef COHERENCE_HOME_COVER
  logic [2:0] f_seen_q;
  always_ff @(posedge i_clk) begin
    if (rst_self) f_seen_q <= '0;
    else
      f_seen_q <= f_seen_q | {(|wb_frozen_q), (|wb_sent_q),
        (run && array_response && decision_blocked)};
  end
`endif
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
`ifdef L1D_HOME_PROOF
    // The connected L1D model discharges the standalone home contracts first.
    if (!f_past_valid) p_env_home_reset : assert (rst_self);
    if (f_past_valid && !$past(rst_self) && $past(i_fatal_stop))
      p_env_home_stop : assert (i_fatal_stop || rst_self);
`else
    if (!f_past_valid) assume (rst_self);
    if (f_past_valid && !$past(rst_self) && $past(i_fatal_stop)) assume (i_fatal_stop || rst_self);
`endif
    if (f_past_valid && !rst_self && !$past(rst_self)) begin
      p_refill_read_count :
      assert ((o_perf_events.fill || o_perf_events.fill_prefetch) == $past(
          o_mem_req_valid && i_mem_req_ready && !o_mem_req_write
      ));
      p_refill_read_kind : assert (!(o_perf_events.fill && o_perf_events.fill_prefetch));
    end
    if (!rst_self) begin
      p_stop_held : assert (run || i_fatal_stop || o_fatal);
      p_fatal_stops : assert (!(run && o_fatal));
    end
    if (!rst_self && i_w_valid)
`ifdef L1D_HOME_PROOF
      p_env_home_put :
      assert (incoming_put.hart == 0 && incoming_put.epoch == 0 && incoming_put.addr[4:0] == 0);
`else
      assume (incoming_put.hart == 0 && incoming_put.epoch == 0 && incoming_put.addr[4:0] == 0);
`endif
    if (rst_self) f_memory_pending_q <= '0;
    else begin
      if (o_mem_req_valid && i_mem_req_ready) begin
        assert (!f_memory_pending_q[o_mem_req_id]);
        f_memory_pending_q[o_mem_req_id] <= 1'b1;
      end
      if (i_mem_resp_valid) begin
`ifdef L1D_HOME_PROOF
        p_env_home_memory : assert (f_memory_pending_q[i_mem_resp_id]);
`else
        assume (f_memory_pending_q[i_mem_resp_id]);
`endif
        f_memory_pending_q[i_mem_resp_id] <= 1'b0;
      end
      for (int id = 0; id < 32; id++) begin
        if (id < FILLS) begin
          if (f_memory_pending_q[id])
            assert (fill_phase_q[id] != FillFree && fill_sent_q[id] && !fill_done_q[id]);
        end else if (id >= 16 && id < 16 + NUM_WB) begin
          if (f_memory_pending_q[id])
            assert (wb_valid_q[id-16] && wb_sent_q[id-16] && wb_frozen_q[id-16]);
        end else assert (!f_memory_pending_q[id]);
      end
    end
    if (!rst_self) begin
      assert ((wb_frozen_q & ~wb_valid_q) == 0);
      assert ((wb_sent_q & ~wb_frozen_q) == 0);
      assert ((fill_done_q & ~fill_sent_q) == 0);
`ifdef COHERENCE_HOME_CONTROL
      assert ((fill_read_done_q & ~fill_read_sent_q) == 0);
`endif
      if (o_mem_req_valid) assert (o_mem_req_write == o_mem_req_id[4]);
      if (o_mem_req_valid && o_mem_req_write) begin
        assert (int'(o_mem_req_id[3:0]) < NUM_WB);
        assert (wb_valid_q[WbBits'(o_mem_req_id)] && wb_frozen_q[WbBits'(o_mem_req_id)] &&
            !wb_sent_q[WbBits'(o_mem_req_id)]);
      end
      if (o_mem_req_valid && !o_mem_req_write) begin
        assert (int'(o_mem_req_id) < FILLS);
        assert (fill_phase_q[FillBits'(o_mem_req_id)] != FillFree &&
            !fill_sent_q[FillBits'(o_mem_req_id)] && !fill_done_q[FillBits'(o_mem_req_id)]);
      end
      for (int fill = 0; fill < FILLS; fill++) begin
        if (fill_phase_q[fill] == FillInstall || fill_phase_q[fill] == FillInstallWait ||
            fill_phase_q[fill] == FillReady)
          assert (fill_sent_q[fill] && fill_done_q[fill] && !fill_error_q[fill]);
        // A Zicbom fill reads no memory, and only it enters its own phases.
        if (fill_phase_q[fill] != FillFree && fill_cmo_q[fill]) begin
          assert (fill_sent_q[fill] && !fill_done_q[fill] && !fill_error_q[fill]);
          assert (!f_memory_pending_q[fill]);
        end
        if (fill_phase_q[fill] == FillCmo || fill_phase_q[fill] == FillCmoGrant)
          assert (fill_cmo_q[fill]);
        if (fill_phase_q[fill] == FillFree) assert (!fill_cmo_q[fill]);
        if (fill_phase_q[fill] == FillRecall || fill_phase_q[fill] == FillDetach ||
            fill_phase_q[fill] == FillFatal) begin
          assert (wb_valid_q[fill_wb_q[fill]] && !wb_frozen_q[fill_wb_q[fill]]);
          for (int other = fill + 1; other < FILLS; other++)
          if (fill_phase_q[other] == FillRecall || fill_phase_q[other] == FillDetach ||
              fill_phase_q[other] == FillFatal)
            assert (fill_wb_q[fill] != fill_wb_q[other]);
        end
      end
    end
    if (!rst_self) begin
`ifndef COHERENCE_HOME_WB_PROOF
      if (pin_valid) assert (array_hit && !decision_blocked);
      if (array_claim && !array_hit) assert (!array_exclude[array_way]);
      if (retry_valid) assert (!pin_valid);
      if (result_valid && run && result_ready) assert (int'(result.tid) < COMPLETIONS);
      for (int engine = 0; engine < RESULTS; engine++) begin
        assert (int'(engine_tid[engine]) < COMPLETIONS);
        for (int other = engine + 1; other < RESULTS; other++)
        if (!engine_idle[engine] && !engine_idle[other])
          assert (engine_tid[engine] != engine_tid[other]);
      end
      for (int fill = 0; fill < FILLS; fill++) begin
        // A demand fill keeps its primary's seat until the install begins;
        // a forward can take it away from then on.
        if (fill_phase_q[fill] != FillFree && fill_phase_q[fill] != FillInstall &&
            fill_phase_q[fill] != FillInstallWait && fill_phase_q[fill] != FillReady)
          assert (fill_seats_q[fill] != 0 || fill_prefetch_q[fill]);
        for (int slot = 0; slot < COMPLETIONS; slot++)
        if (fill_phase_q[fill] != FillFree && fill_seats_q[fill][slot])
          assert (same_block(
              fill_addr_q[fill], waiting_addr[slot]
          ) && waiting_opcode[slot] != coherence_pkg::Prefetch);
        for (int other = fill + 1; other < FILLS; other++)
        if (fill_phase_q[fill] != FillFree && fill_phase_q[other] != FillFree)
          assert ((fill_seats_q[fill] & fill_seats_q[other]) == 0);
        if (fill_wake[fill] && fill_error_q[fill])
          assert (fill_seats_q[fill] != 0 || fill_prefetch_q[fill]);
        if (fill_phase_q[fill] == FillReady) assert (fill_add_seats[fill] == 0);
      end
      assert (o_perf_events.access == (o_perf_events.hit || o_perf_events.miss));
      assert (!(o_perf_events.hit && o_perf_events.miss));
      assert (o_perf_events.miss_outstanding <= FILLS);
      assert (o_write_perf_events.write_fill_outstanding <= o_perf_events.miss_outstanding);
`endif
    end
    if (f_past_valid && !rst_self && !$past(rst_self)) begin
`ifdef COHERENCE_HOME_CONTROL
      if ($past(f_local_fatal)) assert (o_fatal);
`endif
      for (int wb = 0; wb < NUM_WB; wb++) begin
        if ($past(
                wb_frozen_q[wb]
            ) && !$past(
                i_mem_resp_valid && i_mem_resp_id == 5'(16 + wb) && !i_mem_resp_error
            )) begin
          assert (wb_valid_q[wb] && wb_frozen_q[wb]);
          assert (wb_addr_q[wb] == $past(wb_addr_q[wb]));
`ifndef COHERENCE_HOME_CONTROL
          assert (wb_data_q[wb][8*f_byte+:8] == $past(wb_data_q[wb][8*f_byte+:8]));
`endif
        end
      end
      if ($past(o_mem_req_valid && !i_mem_req_ready)) begin
        assert (o_mem_req_valid);
        assert ({o_mem_req_write, o_mem_req_addr, o_mem_req_id, o_mem_req_mask} == $past(
            {o_mem_req_write, o_mem_req_addr, o_mem_req_id, o_mem_req_mask}
        ));
`ifndef COHERENCE_HOME_CONTROL
        assert (o_mem_req_data == $past(o_mem_req_data));
`endif
      end
    end
`ifdef COHERENCE_HOME_PREFETCH_COVER
    if (!rst_self) begin
      // A prefetch's fill installs with no seat, gains a demand seat, and
      // fails. Prefetches never reach the highest fill indices (lowest-free
      // allocation and the reserve), so these cover any fill.
      cover (|f_prefetch_ready);
      cover (|f_prefetch_seated);
      cover (|f_prefetch_failed);
      // Prefetch decisions: an allocation, one held back by the fill
      // reserve, and one for a block a demand holds. The way and write-back
      // limits are exercised by the home bench and the bounded tasks.
      if (run && array_response && lookup_prefetch_q && !array_hit) begin
        cover (decision_fill);
        cover (lookup_fill_q && !prefetch_fill_q && fill_free_any);
        cover (!lookup_fill_q);
      end
    end
`endif
`ifdef COHERENCE_HOME_FILL_COVER
    // Fill phase interleavings reachable with the control harness's free
    // inputs. Fill 0 stands for each fill.
    if (f_past_valid && !rst_self && !$past(rst_self)) begin
      // A successful response in FillMemory installs from the next cycle.
      cover ($past(
          run && fill_phase_q[0] == FillMemory && !fill_done_q[0] && i_mem_resp_valid &&
          i_mem_resp_id == 5'd0 && !i_mem_resp_error
      ) && fill_phase_q[0] == FillInstall);
      // A request takes a seat on the edge the array accepts the install.
      cover (run && fill_phase_q[0] == FillInstall && update_ready[RESULTS] &&
             fill_add_seats[0] != 0);
      // Two waiters have woken while the install completes.
      cover (fill_phase_q[0] == FillInstallWait && fill_woken_q[0] && fill_seat_count_q[0] == 2'd2);
      // A primary takes its forward while its fill is in FillInstall, and a
      // forwarded G is taken while the install completes.
      cover (run && forward_accept && forward_pick[0] && fill_phase_q[0] == FillInstall);
      cover ($past(
          run && !forward_ready
      ) && run && forward_ready && fill_phase_q[0] == FillInstallWait);
    end
`endif
`ifdef COHERENCE_HOME_CMO_COVER
    // A Zicbom request's GrantAck leaves a fill that wrote its dirty line to
    // memory and received B, one that wrote nothing, and an inval of a dirty
    // line; and a CMO of a line the L2 lacks completes.
    if (!rst_self) begin
      cover (run && forward_accept && forward_pick[0] && fill_phase_q[0] == FillCmoGrant &&
             fill_dirty_q[0] && !fill_cmo_inval_q[0]);
      cover (run && forward_accept && forward_pick[0] && fill_phase_q[0] == FillCmoGrant &&
             !fill_dirty_q[0] && fill_cmo_hit_q[0]);
      cover (run && forward_accept && forward_pick[0] && fill_phase_q[0] == FillCmoGrant &&
             fill_dirty_q[0] && fill_cmo_inval_q[0]);
      cover (run && forward_accept && forward_pick[0] && fill_phase_q[0] == FillCmoGrant &&
             !fill_cmo_hit_q[0]);
    end
`endif
`ifdef COHERENCE_HOME_FAST_COVER
    // Direct tag launch fires for data-reading demands, prefetches, DMAWrites
    // and CMOs, and yields to the tag arbiter when another client or a tag
    // write holds it.
    if (!rst_self) begin
      cover (direct_tag_valid && array_req_spec);
      cover (direct_tag_valid && work_prefetch && !array_req_spec);
      cover (direct_tag_valid && work.opcode == coherence_pkg::DMAWrite && !array_req_spec);
      cover (direct_tag_valid && work_cmo && !array_req_spec);
      cover (run && work_valid && !work_error && !direct_tag_valid &&
             (tag_request_valid || f_other_tag_valid || !f_direct_array_ready));
    end
`endif
`ifdef COHERENCE_HOME_CTL_COVER
    if (!rst_self) begin
      c_ctl_put_update :
      cover (run && (put_phase_q[0] == PutUpdateWait || put_phase_q[1] == PutUpdateWait));
      c_ctl_put_ack :
      cover (run && (put_phase_q[0] == PutAck || put_phase_q[1] == PutAck));
      c_ctl_fill_wake_error :
      cover (run && ((fill_wake[0] && fill_error_q[0] && !fill_prefetch_q[0]) ||
                     (fill_wake[1] && fill_error_q[1] && !fill_prefetch_q[1])));
      c_ctl_grantmzero : cover (run && fill_zero_alloc[0]);
    end
`endif
`ifdef COHERENCE_HOME_PARTITION_COVER
    if (!rst_self) begin
      c_part_prefetch_admit : cover (run && i_d_valid && o_d_ready &&
                                     (request_opcode(i_d) == coherence_pkg::Prefetch));
      c_part_main_and_prefetch_live :
      cover (run && completions.work_valid[COMPLETIONS-1] &&
             (|completions.work_valid[COMPLETIONS-2:0]));
      c_part_fill_wake_error :
      cover (run && ((fill_wake[0] && fill_error_q[0] && !fill_prefetch_q[0]) ||
                     (fill_wake[1] && fill_error_q[1] && !fill_prefetch_q[1])));
      c_part_grantmzero : cover (run && fill_zero_alloc[0]);
    end
`endif
`ifdef COHERENCE_HOME_WAYS4_COVER
    if (!rst_self) begin
      c_prefetch_alloc_reachable :
      cover (run && array_response && decision_fill && lookup_prefetch_q && array_two_available);
      c_streaming_exclude_nonzero :
      cover (run && array_response && (streaming_exclude != '0) && decision_fill);
      c_ways4_prefetch_ready :
      cover (run && ((fill_prefetch_q[0] && fill_phase_q[0] == FillReady) ||
                     (fill_prefetch_q[1] && fill_phase_q[1] == FillReady)));
    end
`endif
`ifdef COHERENCE_HOME_BMC4_COVER
    if (!rst_self) begin
      c_control4_resident_hit_spec :
      cover (run && array_response && decision_hit && (ULTRA ? |engine_take_spec : pin_valid));
      c_control4_put_update :
      cover (run && (put_phase_q[0] == PutUpdateWait || put_phase_q[1] == PutUpdateWait));
      c_control4_fill_ready :
      cover (run && (fill_phase_q[0] == FillReady || fill_phase_q[1] == FillReady));
    end
`endif
`ifdef COHERENCE_HOME_COVER
    if (!rst_self) begin
`ifdef COHERENCE_HOME_COVER_ERROR
      cover (o_fatal && |wb_sent_q && &f_seen_q);
`else
      cover (&f_seen_q && f_past_valid && $past(!rst_self && wb_sent_q[0] && i_mem_resp_valid &&
                                                i_mem_resp_id == 16 && !i_mem_resp_error) &&
             !wb_valid_q[0]);
`endif
    end
`endif
  end
`ifdef COHERENCE_HOME_CTL_COVER
  if (LINE_BYTES == 64) begin : gen_ctl64_cover
    always_ff @(posedge i_clk)
      if (!rst_self)
        c_ctl_forward_upper_64 :
        cover (run && forward_accept && forward_pick[0] && fill_primary_upper_q[0]);
  end
`endif
`ifdef COHERENCE_HOME_BMC4_COVER
  if (ULTRA) begin : gen_bmc4_ultra_cover
    always_ff @(posedge i_clk)
      if (!rst_self) begin
        c_control4_ultra_spec_wait : cover (run && (|f_spec_wait_valid_q));
        c_control4_ultra_excl :
        cover (run && array_response && (streaming_exclude != '0) && decision_fill);
      end
  end
`endif
`endif

endmodule

// The forward turn's next state. Acceptance chooses between the turn after
// the accepted fill and the current one; a valid, good memory response adds
// its candidate fill to the fills that may forward. Each of the four turns
// forms from registered and early inputs, and the response and acceptance
// select among them last.
module coherence_home_forward_next #(
    parameter int unsigned FILLS = 8
) (
    input  logic [FILLS-1:0] i_ready_early,
    input  logic [FILLS-1:0] i_ready_response,
    input  logic             i_response_good,
    input  logic [FILLS-1:0] i_later,
    input  logic [FILLS-1:0] i_pick,
    input  logic [FILLS-1:0] i_after_pick,
    input  logic             i_accept,
    output logic [FILLS-1:0] o_pick_next
);
  logic [FILLS-1:0] held, held_response, accepted, accepted_response;
  coherence_home_forward_turn_select #(
      .FILLS(FILLS)
  ) u_held (
      .i_ready(i_ready_early),
      .i_later(i_later),
      .o_pick (held)
  );
  coherence_home_forward_turn_select #(
      .FILLS(FILLS)
  ) u_held_response (
      .i_ready(i_ready_early | i_ready_response),
      .i_later(i_later),
      .o_pick (held_response)
  );
  coherence_home_forward_turn_select #(
      .FILLS(FILLS)
  ) u_accepted (
      .i_ready(i_ready_early & ~i_pick),
      .i_later(i_after_pick),
      .o_pick (accepted)
  );
  coherence_home_forward_turn_select #(
      .FILLS(FILLS)
  ) u_accepted_response (
      .i_ready((i_ready_early | i_ready_response) & ~i_pick),
      .i_later(i_after_pick),
      .o_pick (accepted_response)
  );
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_select
`ifdef FROST_XILINX_PRIMS
    // O = accept ? (good ? accepted_response : accepted)
    //            : (good ? held_response : held)
    (* dont_touch = "true" *)
    LUT6 #(
        .INIT(64'hAAAACCCCF0F0FF00)
    ) u_next (
        .I0(accepted_response[fill]),
        .I1(accepted[fill]),
        .I2(held_response[fill]),
        .I3(held[fill]),
        .I4(i_response_good),
        .I5(i_accept),
        .O (o_pick_next[fill])
    );
`else
    assign o_pick_next[fill] = i_accept ?
        (i_response_good ? accepted_response[fill] : accepted[fill]) :
        (i_response_good ? held_response[fill] : held[fill]);
`endif
  end
endmodule

// Prefer the first ready fill in later, else the first ready fill. Each bit
// tests ready after the blockers; later need not be a suffix or one-hot.
module coherence_home_forward_turn_select #(
    parameter int unsigned FILLS = 8
) (
    input  logic [FILLS-1:0] i_ready,
    input  logic [FILLS-1:0] i_later,
    output logic [FILLS-1:0] o_pick
);
  localparam int unsigned Groups = (FILLS + 2) / 3;
  for (genvar fill = 0; fill < FILLS; fill++) begin : gen_fill
    localparam logic [FILLS-1:0] Below = (FILLS'(1) << fill) - FILLS'(1);
    localparam logic [FILLS-1:0] Above = ~(Below | (FILLS'(1) << fill));
    // Bound each blocker reduction before combining its groups. Sharing an
    // unbounded suffix reduction can otherwise serialize the ready inputs.
    (* keep = "true" *) wire [Groups-1:0] below_ready_groups;
    (* keep = "true" *) wire [Groups-1:0] below_later_groups, above_later_groups;
    for (genvar group_idx = 0; group_idx < Groups; group_idx++) begin : gen_group
      wire [2:0] ready_below, ready_above, later;
      for (genvar lane = 0; lane < 3; lane++) begin : gen_lane
        localparam int unsigned Index = 3 * group_idx + lane;
        if (Index < FILLS) begin : gen_present
          assign ready_below[lane] = i_ready[Index] && Below[Index];
          assign ready_above[lane] = i_ready[Index] && Above[Index];
          assign later[lane] = i_later[Index];
        end else begin : gen_padding
          assign ready_below[lane] = 1'b0;
          assign ready_above[lane] = 1'b0;
          assign later[lane] = 1'b0;
        end
      end
`ifdef FROST_XILINX_PRIMS
      (* dont_touch = "true" *) LUT3 #(
          .INIT(8'hfe)
      ) u_below_ready (
          .I0(ready_below[0]),
          .I1(ready_below[1]),
          .I2(ready_below[2]),
          .O (below_ready_groups[group_idx])
      );
      (* dont_touch = "true" *) LUT6 #(
          .INIT(64'hfffff888f888f888)
      ) u_below_later (
          .I0(ready_below[0]),
          .I1(later[0]),
          .I2(ready_below[1]),
          .I3(later[1]),
          .I4(ready_below[2]),
          .I5(later[2]),
          .O (below_later_groups[group_idx])
      );
      (* dont_touch = "true" *) LUT6 #(
          .INIT(64'hfffff888f888f888)
      ) u_above_later (
          .I0(ready_above[0]),
          .I1(later[0]),
          .I2(ready_above[1]),
          .I3(later[1]),
          .I4(ready_above[2]),
          .I5(later[2]),
          .O (above_later_groups[group_idx])
      );
`else
      assign below_ready_groups[group_idx] = |ready_below;
      assign below_later_groups[group_idx] = |(ready_below & later);
      assign above_later_groups[group_idx] = |(ready_above & later);
`endif
    end
    (* keep = "true" *) wire below_ready;
    assign below_ready = |below_ready_groups;
    (* keep = "true" *) wire below_later;
    assign below_later = |below_later_groups;
    (* keep = "true" *) wire above_later;
    assign above_later = |above_later_groups;
`ifdef FROST_XILINX_PRIMS
    (* dont_touch = "true" *) LUT5 #(
        .INIT(32'h22270000)
    ) u_pick (
        .I0(i_later[fill]),
        .I1(below_later),
        .I2(below_ready),
        .I3(above_later),
        .I4(i_ready[fill]),
        .O (o_pick[fill])
    );
`else
    assign o_pick[fill] = i_ready[fill] &&
        (i_later[fill] ? !below_later : (!below_ready && !above_later));
`endif
  end
endmodule
