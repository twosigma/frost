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

module coherence_cluster_test_harness #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned TAG_BITS = 7,
    // L1D request endpoints.
    parameter int unsigned L1D_MISSES = 1,
    parameter int unsigned L1D_CACHE_BYTES = 1024,
    parameter int unsigned L1D_WAYS = 4,
    // Ordered L1D store records. The power-of-two ring supports 2, 4 or 8.
    parameter int unsigned L1D_STORE_RECORDS = 8,
    parameter int unsigned HOME_CACHE_BYTES = 512,
    parameter int unsigned HOME_WAYS = 4,
    parameter int unsigned HOME_COMPLETIONS = coherence_pkg::completion_count(1),
    parameter int unsigned HOME_RESULTS = 8,
    parameter int unsigned HOME_FILLS = 8,
    parameter int unsigned HOME_NUM_WB = 4,
    parameter int unsigned HOME_PREFETCH_SLOTS = coherence_pkg::PrefetchIds,
    // Leave one of the home's demand completions to each identity of the
    // hart's demand link (the L1D endpoints and the Zicbom requester): the D
    // fast path admits the line client's and the agent's requests only while
    // they hold fewer than the rest (coherence_d_fast_path
    // OTHER_COMPLETIONS). The bounded formal compositions with reduced homes
    // turn it off; nothing then keeps a completion for the head store.
    parameter bit HART_COMPLETION_RESERVE = 1'b1,
    parameter bit L1D_STREAM_PREFETCH = 1'b0,
    // Register stages between the L1D and the home, as cpu_top's
    // MEMORY_LINK_STAGES places them. With stages, the grant, put-ack and
    // release holds delay the home's side, because the L1D side of those
    // links takes every message.
    parameter int unsigned LINK_STAGES = 0,
    // 0 builds the L1D without full-line stores, for comparisons.
    parameter bit L1D_FULL_LINE = 1'b1,
    // Direct tag launch in the coherent home (coherence_home FAST_TAG_LAUNCH).
    parameter bit HOME_FAST_TAG_LAUNCH = 1'b0
) (
`ifdef SNAPSHOT_EDGE
    output logic o_store_write,
`endif
`ifdef STORE_LINK_HISTORY
    output logic o_store_d,
    o_store_u,
    o_wa_stalled,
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
    output logic o_read_error,
    input logic [7:0] i_write_mask,
    input logic [63:0] i_write_data,
    input logic i_write_atomic,
    input logic i_write_sc,
    input logic i_write_zero = 1'b0,
    input logic i_write_more = 1'b0,
    input logic i_next_same = 1'b0,
    input logic [TAG_BITS-1:0] i_write_tag,
    output logic o_write_done,
    output logic o_write_inflight,
    output logic o_store_ready,
    output logic o_pending_store,
    output logic o_sc_write_pending,
    output logic o_atomic_live,
    output logic [7:0] o_block_valid,
    output logic [7:0][ADDR_WIDTH-1:0] o_block_addr,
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
    output logic [ADDR_WIDTH-1:0] o_cut_address,
    output logic o_cut_inval_valid,
    input logic i_cut_inval_done,
    output logic o_cut_release,
    // Stall write ingress before an optional link accepts the offer.
    input logic i_hold_write = 1'b0,
    input logic i_hold_grant,
    input logic i_hold_wa,
    input logic i_hold_release,
    // Zicbom requester (coherence_cmo_agent), as in coherent_hart_cache.
    input logic i_cmo_valid = 1'b0,
    output logic o_cmo_ready,
    input logic [1:0] i_cmo_kind = 2'd0,
    input logic [ADDR_WIDTH-1:0] i_cmo_addr = '0,
    output logic o_cmo_done,
    input logic i_agent_valid,
    output logic o_agent_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] i_agent_d,
    output logic o_agent_g_valid,
    input logic i_agent_g_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChGBits-1:0] o_agent_g,
    input logic i_agent_c_valid,
    output logic o_agent_c_ready,
    input logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] i_agent_c,
    output logic o_agent_u_valid,
    input logic i_agent_u_ready,
    output logic [ADDR_WIDTH+coherence_pkg::ChUBits-1:0] o_agent_u,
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
    output cache_perf_pkg::cache_instance_perf_events_t o_l1d_perf,
    output cache_perf_pkg::cache_instance_perf_events_t o_l2_perf,
    output cache_perf_pkg::cache_write_perf_events_t o_l2_write_perf,
    output logic [L1D_MISSES-1:0] o_live_stores,
    output logic [1:0] o_held_puts,
    output logic o_load_grant,
`ifdef COHERENCE_SNAPSHOT_PROOF
    output logic o_probe_taken,
    output logic [1:0] o_probe_opcode,
    output logic o_reply_taken,
    output logic [1:0] o_reply_state,
    output logic o_reply_data_valid,
    output logic [255:0] o_reply_data,
    output logic o_getm_taken,
`endif
    output logic o_fatal,
    output logic [ADDR_WIDTH-1:0] o_fatal_addr,
    // The hart's line client (source 0, class 3), crossing LINK_STAGES as
    // cpu_top places it.
    input logic i_line_req_valid,
    output logic o_line_req_ready,
    input logic i_line_req_write,
    input logic [ADDR_WIDTH-1:0] i_line_req_addr,
    input logic [255:0] i_line_req_data,
    input logic [31:0] i_line_req_mask,
    input logic [3:0] i_line_req_id,
    output logic o_line_resp_valid,
    output logic [3:0] o_line_resp_id,
    output logic [255:0] o_line_resp_data,
    output logic o_line_resp_error,
    // Client side of the D link, before any register stages.
    output logic o_line_d_valid,
    output logic o_line_d_ready
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  coh_d_t home_d;
  logic [L1D_MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] hart_d;
  logic [L1D_MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChCBits-1:0] hart_c;
  coh_p_t probe;
  coh_r_t reply;
  coh_w_t put;
  coh_wa_t ack;
  coh_g_t grant;
  coh_c_t home_c;
  coh_u_t release_message;
  logic [L1D_MISSES-1:0] hart_d_valid, hart_d_ready, hart_c_valid, hart_c_ready;
  logic home_d_valid, home_d_ready, home_fast_valid, home_fast_ready;
  coh_d_t home_fast_d;
  // The home's D admissions, from either of its ports, and the admitted
  // header.
  wire home_d_taken = (home_d_valid && home_d_ready) || (home_fast_valid && home_fast_ready);
  coh_d_t home_d_taken_d;
  assign home_d_taken_d = home_fast_valid ? home_fast_d : home_d;
  logic p_valid, p_ready, r_valid, r_ready, w_valid, w_ready, wa_valid, wa_ready;
  logic g_valid, g_ready, hart_g_ready, home_c_valid, home_c_ready;
  logic u_valid, u_ready, hart_u_ready;
  // The L1D's side of each channel; equal to the home's side without stages.
  coh_p_t l1d_probe;
  coh_r_t l1d_reply;
  logic [coherence_pkg::HomeResults-1:0][ADDR_WIDTH:0] l1d_reply_key;
  logic [HOME_RESULTS-1:0][ADDR_WIDTH:0] reply_key;
  for (genvar engine = 0; engine < HOME_RESULTS; engine++) begin : gen_reply_key
    if (LINK_STAGES == 0 && engine < coherence_pkg::HomeResults) begin : gen_direct
      assign reply_key[engine] = l1d_reply_key[engine];
    end else begin : gen_packet
      assign reply_key[engine] = {reply.tid, reply.addr[ADDR_WIDTH-1:5]};
    end
  end
  coh_w_t  l1d_put;
  coh_wa_t l1d_ack;
  coh_g_t  l1d_grant;
  coh_u_t  l1d_release;
  logic l1d_p_valid, l1d_p_ready, l1d_r_valid, l1d_r_ready, l1d_w_valid, l1d_w_ready;
  logic l1d_wa_valid, l1d_wa_ready, l1d_g_valid, l1d_g_ready, l1d_u_valid, l1d_u_ready;
  logic [L1D_MISSES-1:0] l1d_d_valid, l1d_d_ready, l1d_c_valid, l1d_c_ready;
  logic [L1D_MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChDBits-1:0] l1d_d;
  logic [L1D_MISSES-1:0][ADDR_WIDTH+coherence_pkg::ChCBits-1:0] l1d_c;
  logic hart_fatal, home_fatal;
  logic [1:0] accepted_puts_q;
  // The line client's channels: line_* on its side, home_line_* on the home's.
  coh_d_t line_d, home_line_d;
  coh_c_t line_c, home_line_c;
  coh_g_t line_g;
  coh_u_t line_u;
  logic home_line_d_valid, home_line_d_ready;
  logic line_c_valid, line_c_ready, home_line_c_valid, home_line_c_ready;
  logic line_g_valid, line_g_ready, line_u_valid, line_u_ready;
  // Hart class 3: the line client's IDs, then the Zicbom requester's.
  wire grant_line = grant.q.src == 0 && grant.q.port_class == 3 &&
      int'(grant.q.id) < coherence_pkg::HartLineIds;
  wire release_line = release_message.q.src == 0 && release_message.q.port_class == 3 &&
      int'(release_message.q.id) < coherence_pkg::HartLineIds;
  logic cmo_d_valid, cmo_d_ready, cmo_g_ready, cmo_c_valid, cmo_c_ready, cmo_u_ready;
  logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] cmo_d;
  logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] cmo_c;
  wire grant_cmo = grant.q.src == 0 && grant.q.port_class == 3 &&
      int'(grant.q.id) == coherence_pkg::CmoId;
  wire release_cmo = release_message.q.src == 0 && release_message.q.port_class == 3 &&
      int'(release_message.q.id) == coherence_pkg::CmoId;
  logic [ADDR_WIDTH-1:0] hart_fatal_addr, home_fatal_addr;
  assign o_fatal = hart_fatal || home_fatal;
  assign o_fatal_addr = hart_fatal ? hart_fatal_addr : home_fatal_addr;
  // Each borrowed lookahead store can have a reader seated in its home fill
  // until the head store completes, so the home needs one fill per borrowed
  // store plus one for the head store.
  // Reduced progress tests can have fewer fills than the core. Limit
  // borrowing there so the head has the same guarantee at any depth.
  if (HOME_FILLS == 0) begin : gen_invalid_fills
    initial $fatal(1, "coherence_cluster_test_harness: at least one home fill is required");
  end
  // A request ordered behind a borrowed store, like the store's granted
  // acquisition, keeps its home completion until the head store completes.
  // Each identity holds one completion at most, so with one of the demand
  // completions left to each identity of the hart's demand link, a hart
  // demand, the head store's among them, always finds one; the line client
  // and the agent share the rest. A prefetch partition needs a completion
  // for each prefetch identity for the same reason.
  localparam int unsigned HartLinkIds = L1D_MISSES + 1;
  localparam int unsigned HomeDemandCompletions = HOME_COMPLETIONS - HOME_PREFETCH_SLOTS;
  localparam int unsigned OtherCompletions = HART_COMPLETION_RESERVE &&
      HOME_COMPLETIONS > HOME_PREFETCH_SLOTS + HartLinkIds ?
      HOME_COMPLETIONS - HOME_PREFETCH_SLOTS - HartLinkIds : 0;
  if (HART_COMPLETION_RESERVE && (OtherCompletions == 0 ||
      (HOME_PREFETCH_SLOTS != 0 && HOME_PREFETCH_SLOTS < coherence_pkg::PrefetchIds)))
  begin : gen_invalid_completions
    initial
      $fatal(
          1,
          "coherence_cluster_test_harness: home demand completions must exceed the hart link's identities"
      );
  end
`ifdef COHERENCE_SNAPSHOT_PROOF
  assign o_probe_taken = p_valid && p_ready;
  assign o_probe_opcode = probe.opcode;
  assign o_reply_taken = r_valid && r_ready;
  assign o_reply_state = reply.state;
  assign o_reply_data_valid = reply.data_valid;
  assign o_reply_data = reply.data;
  assign o_getm_taken = home_d_taken && coherence_pkg::is_getm(home_d_taken_d.opcode);
`endif
  assign o_held_puts = accepted_puts_q | (w_valid ? (2'b01 << put.put_id) : 2'b00);
  assign o_load_grant = g_valid && g_ready && grant.q.src == 0 &&
      grant.opcode == coherence_pkg::GrantS;
  always_ff @(posedge i_clk) begin
    if (i_rst) accepted_puts_q <= '0;
    else begin
      if (w_valid && w_ready) accepted_puts_q[put.put_id] <= 1'b1;
      if (wa_valid && wa_ready && !i_hold_wa) accepted_puts_q[ack.put_id] <= 1'b0;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_live_stores <= '0;
    else begin
      for (int ep = 0; ep < L1D_MISSES; ep++) begin
        if (home_d_taken && home_d_taken_d.q.src == 0 && coherence_pkg::is_getm(
                home_d_taken_d.opcode
            ) && home_d_taken_d.q.id == 4'(ep))
          o_live_stores[ep] <= 1'b1;
        if (u_valid && u_ready && release_message.q.src == 0 && release_message.q.id == 4'(ep))
          o_live_stores[ep] <= 1'b0;
      end
    end
  end
  // Records beyond the L1D's own count read as idle.
  logic [L1D_STORE_RECORDS-1:0] hart_block_valid;
  logic [L1D_STORE_RECORDS-1:0][ADDR_WIDTH-1:0] hart_block_addr;
  assign o_block_valid = 8'(hart_block_valid);
  assign o_block_addr  = (8 * ADDR_WIDTH)'(hart_block_addr);
  if (L1D_STORE_RECORDS != 2 && L1D_STORE_RECORDS != 4 &&
      L1D_STORE_RECORDS != 8) begin : gen_invalid_records
    initial $fatal(1, "coherence_cluster_test_harness: L1D_STORE_RECORDS must be 2, 4 or 8");
  end
  coherence_l1d #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .CACHE_BYTES(L1D_CACHE_BYTES),
      .WAYS(L1D_WAYS),
      .TAG_BITS(TAG_BITS),
      .MISSES(L1D_MISSES),
      .STORE_BORROW_LIMIT(HOME_FILLS - 1),
      .STORE_RECORDS(L1D_STORE_RECORDS),
      .HOME_CACHE_BYTES(HOME_CACHE_BYTES),
      .HOME_WAYS(HOME_WAYS),
      .HOME_LINE_BYTES(LINE_BYTES),
      .STREAM_PREFETCH(L1D_STREAM_PREFETCH),
      .WITHDRAW_ABSORBED_W(LINK_STAGES != 0),
      .FULL_LINE(L1D_FULL_LINE)
  ) hart (
`ifdef SNAPSHOT_EDGE
      .o_store_write,
`endif
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_fatal_stop || o_fatal),
      .i_read_valid(i_read_valid),
      .i_read_id(i_read_id),
      .i_read_kind(i_read_kind),
      .i_read_size(i_read_size),
      .i_read_tag(i_read_tag),
      .i_address(i_address),
      .o_read_valid(o_read_valid),
      .i_read_ready(i_read_ready),
      .o_read_id(o_read_id),
      .o_read_data(o_read_data),
      .o_read_error(o_read_error),
      .i_write_mask(i_write_mask),
      .i_write_data(i_write_data),
      .i_write_atomic(i_write_atomic),
      .i_write_sc(i_write_sc),
      .i_write_zero(i_write_zero),
      .i_write_more(i_write_more),
      .i_next_same(i_next_same),
      .i_write_tag(i_write_tag),
      .o_write_done(o_write_done),
      .o_write_inflight(o_write_inflight),
      .o_store_ready(o_store_ready),
      .o_twin_push(),
      .o_twin_push_addr(),
      .o_pending_store(o_pending_store),
      .o_sc_write_pending(o_sc_write_pending),
      .o_atomic_live(o_atomic_live),
      .o_block_valid(hart_block_valid),
      .o_block_addr(hart_block_addr),
      .o_block_word_mask(),
      .i_atomic_protected(i_atomic_protected),
      .i_sc_valid(i_sc_valid),
      .o_sc_ready(o_sc_ready),
      .i_sc_address(i_sc_address),
      .i_sc_size(i_sc_size),
      .i_sc_tag(i_sc_tag),
      .i_sc_commit(i_sc_commit),
      .o_sc_result_valid(o_sc_result_valid),
      .i_sc_result_ready(i_sc_result_ready),
      .o_sc_success(o_sc_success),
      .o_sc_error(o_sc_error),
      .o_sc_write_done(o_sc_write_done),
      .o_sc_write_tag(o_sc_write_tag),
      .i_reservation_valid(i_reservation_valid),
      .i_reservation_addr(i_reservation_addr),
      .i_reservation_size(i_reservation_size),
      .i_maint_valid(i_maint_valid),
      .i_maint_line(i_maint_line),
      .i_maint_address(i_maint_address),
      .o_maint_done(o_maint_done),
      .o_cut_hold(o_cut_hold),
      .o_cut_admit_valid(o_cut_admit_valid),
      .i_cut_admit_ready(i_cut_admit_ready),
      .o_cut_address(o_cut_address),
      .o_cut_capture_address(),
      .o_cut_inval_valid(o_cut_inval_valid),
      .i_cut_inval_done(i_cut_inval_done),
      .o_cut_release(o_cut_release),
      .o_d_valid(l1d_d_valid),
      .i_d_ready(l1d_d_ready),
      .o_d(l1d_d),
      .i_p_valid(l1d_p_valid),
      .o_p_ready(l1d_p_ready),
      .i_p(l1d_probe),
      .o_r_valid(l1d_r_valid),
      .i_r_ready(l1d_r_ready),
      .o_r(l1d_reply),
      .o_r_key(l1d_reply_key),
      .o_w_valid(l1d_w_valid),
      .i_w_ready(l1d_w_ready),
      .o_w(l1d_put),
      .i_wa_valid(l1d_wa_valid),
      .o_wa_ready(l1d_wa_ready),
      .i_wa(l1d_ack),
      .i_g_valid(l1d_g_valid),
      .o_g_ready(l1d_g_ready),
      .i_g(l1d_grant),
      .o_c_valid(l1d_c_valid),
      .i_c_ready(l1d_c_ready),
      .o_c(l1d_c),
      .i_u_valid(l1d_u_valid),
      .o_u_ready(l1d_u_ready),
      .i_u(l1d_release),
      .o_probe_filter_events(),
      .o_perf_events(o_l1d_perf),
      .o_fatal(hart_fatal),
      .o_fatal_addr(hart_fatal_addr),
      // RVY: the harness answers 64-bit reads; the capability read's upper half and
      // tag have no reader here.
      .o_read_hi(),
      .o_read_ctag()
  );
  if (LINK_STAGES == 0) begin : gen_direct
    // The L1D's endpoints meet the home's arbiters directly.
    assign hart_d_valid = l1d_d_valid;
    assign l1d_d_ready = hart_d_ready;
    assign hart_d = l1d_d;
    assign hart_c_valid = l1d_c_valid;
    assign l1d_c_ready = hart_c_ready;
    assign hart_c = l1d_c;
    assign l1d_p_valid = p_valid;
    assign p_ready = l1d_p_ready;
    assign l1d_probe = probe;
`ifdef SNAPSHOT_RHOLD
    logic delayed;
    wire  pause = l1d_r_valid && !delayed;
    assign r_valid = l1d_r_valid && !pause;
    assign l1d_r_ready = r_ready && !pause;
    always_ff @(posedge i_clk) begin
      if (i_rst) delayed <= 0;
      else begin
        if (pause) delayed <= 1;
        if (!$past(i_rst)) begin
          if ($past(l1d_r_valid && !l1d_r_ready))
            assert (l1d_r_valid && l1d_reply == $past(l1d_reply));
          c_held_reply :
          cover ($past(
              pause && l1d_reply.data_valid && |accepted_puts_q
          ) && r_valid && r_ready && reply.data_valid);
        end
      end
    end
`else
    assign r_valid = l1d_r_valid;
    assign l1d_r_ready = r_ready;
`endif
    assign reply = l1d_reply;
    assign w_valid = l1d_w_valid && !i_hold_write;
    assign l1d_w_ready = w_ready && !i_hold_write;
    assign put = l1d_put;
    assign l1d_wa_valid = wa_valid && !i_hold_wa;
    assign wa_ready = l1d_wa_ready;
    assign l1d_ack = ack;
    assign l1d_g_valid = g_valid && grant.q.src == 0 && !grant_line && !grant_cmo && !i_hold_grant;
    assign hart_g_ready = l1d_g_ready;
    assign l1d_grant = grant;
    assign l1d_u_valid = u_valid && release_message.q.src == 0 && !release_line &&
        !release_cmo && !i_hold_release;
    assign hart_u_ready = l1d_u_ready;
    assign l1d_release = release_message;
  end else begin : gen_links
    // As in cpu_top: the L1D's demands and completions merge on its side,
    // then cross one credit link each; the home's arbiters see a single hart
    // port at index 0 and nothing at the others.
    logic d_valid, d_ready, c_valid, c_ready, link_d_valid, link_c_valid;
    logic link_g_valid, link_u_valid, link_wa_valid;
    logic [ADDR_WIDTH+coherence_pkg::ChDBits-1:0] d_payload, linked_d;
    logic [ADDR_WIDTH+coherence_pkg::ChCBits-1:0] c_payload, linked_c;
    coherence_d_arbiter #(
        .WIDTH(ADDR_WIDTH + coherence_pkg::ChDBits),
        .PORTS(L1D_MISSES)
    ) l1d_demands (
        .i_clk,
        .i_rst,
        .i_valid(l1d_d_valid),
        .o_ready(l1d_d_ready),
        .i_payload(l1d_d),
        .o_valid(d_valid),
        .o_selected(),
        .i_ready(d_ready),
        .o_payload(d_payload)
    );
    coherence_d_arbiter #(
        .WIDTH(ADDR_WIDTH + coherence_pkg::ChCBits),
        .PORTS(L1D_MISSES),
        .HOLD_VALID(1)
    ) l1d_completions (
        .i_clk,
        .i_rst,
        .i_valid(l1d_c_valid),
        .o_ready(l1d_c_ready),
        .i_payload(l1d_c),
        .o_valid(c_valid),
        .o_selected(),
        .i_ready(c_ready),
        .o_payload(c_payload)
    );
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChDBits),
        .STAGES(LINK_STAGES),
        .KIND  (1)
    ) link_d (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (d_valid),
        .o_ready  (d_ready),
        .i_payload(d_payload),
        .o_valid  (link_d_valid),
        .i_ready  (hart_d_ready[0]),
        .o_payload(linked_d)
    );
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChCBits),
        .STAGES(LINK_STAGES),
        .KIND  (1)
    ) link_c (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (c_valid),
        .o_ready  (c_ready),
        .i_payload(c_payload),
        .o_valid  (link_c_valid),
        .i_ready  (hart_c_ready[0]),
        .o_payload(linked_c)
    );
    always_comb begin
      hart_d_valid = '0;
      hart_d = '0;
      hart_c_valid = '0;
      hart_c = '0;
      hart_d_valid[0] = link_d_valid;
      hart_d[0] = linked_d;
      hart_c_valid[0] = link_c_valid;
      hart_c[0] = linked_c;
    end
    coherence_link #(
        .WIDTH(ADDR_WIDTH + coherence_pkg::ChPBits),
        .STAGES(LINK_STAGES),
        .KIND(1),
        .CREDITS(1)
    ) link_p (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (p_valid),
        .o_ready  (p_ready),
        .i_payload(probe),
        .o_valid  (l1d_p_valid),
        .i_ready  (l1d_p_ready),
        .o_payload(l1d_probe)
    );
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChRBits),
        .STAGES(LINK_STAGES),
        .KIND  (0)
    ) link_r (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (l1d_r_valid),
        .o_ready  (l1d_r_ready),
        .i_payload(l1d_reply),
        .o_valid  (r_valid),
        .i_ready  (r_ready),
        .o_payload(reply)
    );
    logic write_ingress_ready;
    assign l1d_w_ready = write_ingress_ready && !i_hold_write;
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChWBits),
        .STAGES(LINK_STAGES),
        .KIND  (2)
    ) link_w (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (l1d_w_valid && !i_hold_write),
        .o_ready  (write_ingress_ready),
        .i_payload(l1d_put),
        .o_valid  (w_valid),
        .i_ready  (w_ready),
        .o_payload(put)
    );
    // The holds stall the home's side; the links' L1D side takes every
    // message they present.
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChWaBits),
        .STAGES(LINK_STAGES),
        .KIND  (0)
    ) link_wa (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (wa_valid && !i_hold_wa),
        .o_ready  (),
        .i_payload(ack),
        .o_valid  (link_wa_valid),
        .i_ready  (l1d_wa_ready),
        .o_payload(l1d_ack)
    );
    assign l1d_wa_valid = link_wa_valid;
    assign wa_ready = 1'b1;
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChGBits),
        .STAGES(LINK_STAGES),
        .KIND  (0)
    ) link_g (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (g_valid && grant.q.src == 0 && !grant_line && !grant_cmo && !i_hold_grant),
        .o_ready  (),
        .i_payload(grant),
        .o_valid  (link_g_valid),
        .i_ready  (l1d_g_ready),
        .o_payload(l1d_grant)
    );
    assign l1d_g_valid  = link_g_valid;
    assign hart_g_ready = 1'b1;
    coherence_link #(
        .WIDTH (ADDR_WIDTH + coherence_pkg::ChUBits),
        .STAGES(LINK_STAGES),
        .KIND  (0)
    ) link_u (
        .i_clk,
        .i_rst,
        .i_stopped(o_fatal),
        .i_valid  (u_valid && release_message.q.src == 0 && !release_line && !release_cmo &&
            !i_hold_release),
        .o_ready(),
        .i_payload(release_message),
        .o_valid(link_u_valid),
        .i_ready(l1d_u_ready),
        .o_payload(l1d_release)
    );
    assign l1d_u_valid  = link_u_valid;
    assign hart_u_ready = 1'b1;
  end
  coherence_dma_ingress #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .SOURCE(2'd0),
      .PORT_CLASS(2'd3),
      .SLOTS(coherence_pkg::HartLineIds)
  ) line_client (
      .i_clk,
      .i_rst,
      .i_fatal_stop(i_fatal_stop || o_fatal),
      .i_req_valid(i_line_req_valid),
      .o_req_ready(o_line_req_ready),
      .i_req_write(i_line_req_write),
      .i_req_addr(i_line_req_addr),
      .i_req_data(i_line_req_data),
      .i_req_mask(i_line_req_mask),
      .i_req_id(i_line_req_id),
      .i_req_non_alloc(1'b0),
      .o_resp_valid(o_line_resp_valid),
      .o_resp_data(o_line_resp_data),
      .o_resp_id(o_line_resp_id),
      .o_resp_error(o_line_resp_error),
      .o_d_valid(o_line_d_valid),
      .i_d_ready(o_line_d_ready),
      .o_d(line_d),
      .i_g_valid(line_g_valid),
      .o_g_ready(line_g_ready),
      .i_g(line_g),
      .o_c_valid(line_c_valid),
      .i_c_ready(line_c_ready),
      .o_c(line_c),
      .i_u_valid(line_u_valid),
      .o_u_ready(line_u_ready),
      .i_u(line_u),
      // RVY: no test reads the line client's response tags.
      .o_resp_ctag()
  );
  coherence_link #(
      .WIDTH (ADDR_WIDTH + coherence_pkg::ChDBits),
      .STAGES(LINK_STAGES),
      .KIND  (1)
  ) link_line_d (
      .i_clk,
      .i_rst,
      .i_stopped(o_fatal),
      .i_valid  (o_line_d_valid),
      .o_ready  (o_line_d_ready),
      .i_payload(line_d),
      .o_valid  (home_line_d_valid),
      .i_ready  (home_line_d_ready),
      .o_payload(home_line_d)
  );
  coherence_link #(
      .WIDTH (ADDR_WIDTH + coherence_pkg::ChCBits),
      .STAGES(LINK_STAGES),
      .KIND  (1)
  ) link_line_c (
      .i_clk,
      .i_rst,
      .i_stopped(o_fatal),
      .i_valid  (line_c_valid),
      .o_ready  (line_c_ready),
      .i_payload(line_c),
      .o_valid  (home_line_c_valid),
      .i_ready  (home_line_c_ready),
      .o_payload(home_line_c)
  );
  coherence_link #(
      .WIDTH (ADDR_WIDTH + coherence_pkg::ChGBits),
      .STAGES(LINK_STAGES),
      .KIND  (0)
  ) link_line_g (
      .i_clk,
      .i_rst,
      .i_stopped(o_fatal),
      .i_valid  (g_valid && grant_line),
      .o_ready  (),
      .i_payload(grant),
      .o_valid  (line_g_valid),
      .i_ready  (line_g_ready),
      .o_payload(line_g)
  );
  coherence_link #(
      .WIDTH (ADDR_WIDTH + coherence_pkg::ChUBits),
      .STAGES(LINK_STAGES),
      .KIND  (0)
  ) link_line_u (
      .i_clk,
      .i_rst,
      .i_stopped(o_fatal),
      .i_valid  (u_valid && release_line),
      .o_ready  (),
      .i_payload(release_message),
      .o_valid  (line_u_valid),
      .i_ready  (line_u_ready),
      .o_payload(line_u)
  );
`ifndef SYNTHESIS
  // The client takes every G and U its always-taken links present.
  logic line_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) line_reset_seen_q <= 1'b1;
    if (line_reset_seen_q && !i_rst && !o_fatal && !i_fatal_stop) begin
      if (line_g_valid) p_line_g_taken : assert (line_g_ready);
      if (line_u_valid) p_line_u_taken : assert (line_u_ready);
    end
  end
`endif
  coherence_cmo_agent #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .HOME_LINE_BYTES(LINE_BYTES),
      .SOURCE(0)
  ) cmo_agent (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_fatal_stop || o_fatal),
      .i_req_valid(i_cmo_valid),
      .o_req_ready(o_cmo_ready),
      .i_req_kind(i_cmo_kind),
      .i_req_addr(i_cmo_addr),
      .o_done(o_cmo_done),
      .o_error(),
      .o_idle(),
      .o_d_valid(cmo_d_valid),
      .i_d_ready(cmo_d_ready),
      .o_d(cmo_d),
      .i_g_valid(g_valid && grant_cmo),
      .o_g_ready(cmo_g_ready),
      .i_g(grant),
      .o_c_valid(cmo_c_valid),
      .i_c_ready(cmo_c_ready),
      .o_c(cmo_c),
      .i_u_valid(u_valid && release_cmo),
      .o_u_ready(cmo_u_ready),
      .i_u(release_message)
  );
  // The hart's own D arbiter (coherent_hart_cache: the L1D misses and the
  // Zicbom requester, idle pass-through) feeds the fast path.
  localparam int unsigned OTHERS = 2;
  logic hart_fast_valid, hart_fast_ready;
  coh_d_t hart_fast;
  coherence_d_arbiter #(
      .WIDTH(ADDR_WIDTH + coherence_pkg::ChDBits),
      .PORTS(L1D_MISSES + 1),
      .BYPASS_IDLE(1)
  ) hart_arbiter (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid({cmo_d_valid, hart_d_valid}),
      .o_ready({cmo_d_ready, hart_d_ready}),
      .i_payload({cmo_d, hart_d}),
      .o_valid(hart_fast_valid),
      .o_selected(),
      .i_ready(hart_fast_ready),
      .o_payload(hart_fast)
  );
  // As in frost_cluster_memory: the hart's demands reach the home's fast
  // port while the registered arbiter of the D sources holds no selection
  // and the home reports room, and take that arbiter otherwise. The line
  // client's and the agent's offers wait while their requests hold the
  // demand completions that the hart's link leaves them.
  coherence_d_fast_path #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .OTHERS(OTHERS),
      .OTHER_COMPLETIONS(OtherCompletions),
      .PREFETCH_PARTITION(HOME_PREFETCH_SLOTS != 0)
  ) demands (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_hart_valid(hart_fast_valid),
      .o_hart_ready(hart_fast_ready),
      .i_hart(hart_fast),
      .i_hart_fast(1'b1),
      .i_valid({home_line_d_valid, i_agent_valid}),
      .o_ready({home_line_d_ready, o_agent_ready}),
      .i_payload({home_line_d, i_agent_d}),
      .o_d_valid(home_d_valid),
      .i_d_ready(home_d_ready),
      .o_d(home_d),
      .o_fast_valid(home_fast_valid),
      .i_fast_ready(home_fast_ready),
      .o_fast_d(home_fast_d),
      .i_u_taken(u_valid && u_ready),
      .i_u_q(release_message.q)
  );
`ifndef SYNTHESIS
  // With the reserve, the fast path's count is the home's live demand
  // completions held by the line client's and the agent's requests, and a
  // request presented on the home's D port finds a free completion of its
  // partition.
  function automatic logic reserve_counts(input coherence_pkg::q_t q);
    reserve_counts = q.src == 2'd2 || (q.src == 2'd3 && HOME_PREFETCH_SLOTS == 0) ||
        (q.src <= 2'd1 && q.port_class == 2'd3 && int'(q.id) < coherence_pkg::HartLineIds);
  endfunction
  if (OtherCompletions != 0) begin : gen_reserve_checks
    logic reserve_reset_seen_q = 1'b0;
    int   reserve_live;
    always_comb begin
      reserve_live = 0;
      for (int slot = 0; slot < int'(HomeDemandCompletions); slot++)
      if (home.completions.live[slot] && reserve_counts(
              coherence_pkg::q_t'(home.completions.work_identity[slot])
          ))
        reserve_live++;
    end
    always_ff @(posedge i_clk) begin
      if (i_rst) reserve_reset_seen_q <= 1'b1;
      if (reserve_reset_seen_q && !i_rst && !o_fatal && !i_fatal_stop) begin
        p_reserve_count : assert (int'(demands.gen_reserve.others_live_q) == reserve_live);
        if (home_d_valid) p_home_d_room : assert (home.completions.free_slot);
      end
    end
  end
`endif
  // The agent port carries DMA (source 2) and prefetch (source 3) traffic.
  // The home takes a source-3 G as accepted when it is presented, so the
  // agent must take it on that cycle.
  assign o_agent_g_valid = g_valid && grant.q.src >= 2;
  assign o_agent_g = grant;
  assign g_ready = grant.q.src == 3 || grant_line ? 1'b1 :
      grant.q.src == 2 ? i_agent_g_ready : grant_cmo ? cmo_g_ready : hart_g_ready && !i_hold_grant;
  assign o_agent_u_valid = u_valid && release_message.q.src >= 2;
  assign o_agent_u = release_message;
  assign u_ready = release_message.q.src >= 2 ? i_agent_u_ready :
      release_line || (release_cmo ? cmo_u_ready : hart_u_ready && !i_hold_release);
  coherence_d_arbiter #(
      .WIDTH(ADDR_WIDTH + coherence_pkg::ChCBits),
      .PORTS(L1D_MISSES + 3),
      .HOLD_VALID(1)
  ) completions (
      .i_clk,
      .i_rst,
      .i_valid({cmo_c_valid, home_line_c_valid, i_agent_c_valid, hart_c_valid}),
      .o_ready({cmo_c_ready, home_line_c_ready, o_agent_c_ready, hart_c_ready}),
      .i_payload({cmo_c, home_line_c, i_agent_c, hart_c}),
      .o_valid(home_c_valid),
      .o_selected(),
      .i_ready(home_c_ready),
      .o_payload(home_c)
  );
  coherence_home #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .CACHE_BYTES(HOME_CACHE_BYTES),
      .WAYS(HOME_WAYS),
      .COMPLETIONS(HOME_COMPLETIONS),
      .RESULTS(HOME_RESULTS),
      .FILLS(HOME_FILLS),
      .NUM_WB(HOME_NUM_WB),
      .PREFETCH_SLOTS(HOME_PREFETCH_SLOTS),
      .LINE_BYTES(LINE_BYTES),
      .FAST_TAG_LAUNCH(HOME_FAST_TAG_LAUNCH),
      .D_DATA_LATE(1'b1),
      .FAST_D(1'b1)
  ) home (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_fatal_stop || o_fatal),
      .i_d_valid(home_d_valid),
      .o_d_ready(home_d_ready),
      .i_d(home_d),
      .i_fast_valid(home_fast_valid),
      .o_fast_ready(home_fast_ready),
      .i_fast_d(home_fast_d),
      .o_p_valid(p_valid),
      .i_p_ready(p_ready),
      .o_p(probe),
      .i_r_valid(r_valid),
      .o_r_ready(r_ready),
      .i_r(reply),
      .i_r_key(reply_key),
      .i_w_valid(w_valid),
      .o_w_ready(w_ready),
      .i_w(put),
      .o_wa_valid(wa_valid),
      .i_wa_ready(wa_ready && !i_hold_wa),
      .o_wa(ack),
      .o_g_valid(g_valid),
      .i_g_ready(g_ready),
      .o_g(grant),
      .i_c_valid(home_c_valid),
      .o_c_ready(home_c_ready),
      .i_c(home_c),
      .o_u_valid(u_valid),
      .i_u_ready(u_ready),
      .o_u(release_message),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(o_mem_req_valid),
      .i_mem_req_ready(i_mem_req_ready),
      .o_mem_req_write(o_mem_req_write),
      .o_mem_req_addr(o_mem_req_addr),
      .o_mem_req_data(o_mem_req_data),
      .o_mem_req_mask(o_mem_req_mask),
      .o_mem_req_id(o_mem_req_id),
      .o_mem_req_ctag(),
      .i_mem_resp_valid(i_mem_resp_valid),
      .i_mem_resp_id(i_mem_resp_id),
      .i_mem_resp_data(i_mem_resp_data),
      .i_mem_resp_error(i_mem_resp_error),
      .o_perf_events(o_l2_perf),
      .o_write_perf_events(o_l2_write_perf),
      .o_fatal(home_fatal),
      .o_fatal_addr(home_fatal_addr)
  );

`ifdef STORE_LINK_HISTORY
  assign o_store_d = home_d_taken && home_d_taken_d.q.src == 0 && coherence_pkg::is_getm(
      home_d_taken_d.opcode
  ) && int'(home_d_taken_d.q.id) < L1D_MISSES;
  assign o_store_u = u_valid && u_ready && release_message.q.src == 0 &&
      int'(release_message.q.id) < L1D_MISSES && o_live_stores[release_message.q.id];
  always_ff @(posedge i_clk)
    if (i_rst) o_wa_stalled <= 0;
    else if (wa_valid && i_hold_wa) o_wa_stalled <= 1;
`endif

endmodule
