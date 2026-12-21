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

// A CPU rewrites a byte after the first DMA snapshot's R transfers. Its G
// waits for the second installation. The subsequent reads and masked DMA
// write all use the same address through the production L1D and home.
module coherence_snapshot_formal #(
    parameter bit COVER_LINE_STOP = 0,
    parameter bit FREE_SCHEDULE   = 1'b0
) (
    input logic i_clk,
    input logic i_prime_conflict,
    input logic [7:0] i_conflict_byte,
    input logic [7:0] i_dma_write_byte,
    input logic i_mem_req_ready,
    input logic i_agent_u_ready,
    input logic i_cut_admit_ready,
    input logic i_cut_inval_done,
    input logic i_hold_wa,
    input logic i_grant_ready_en,
    input logic i_store_go,
    input logic i_agent_go,
    input logic i_mem_go,
    input logic i_mem_order_low
);
  localparam int unsigned AddrWidth = 32;
  `FROST_COHERENCE_TYPES(AddrWidth)
  localparam logic [31:0] Address  = 32'h80000000;
  localparam logic [31:0] Conflict = 32'h80000040;
  localparam logic [ 8:0] AgentKey = {2'd2, 2'd3, 4'd9, 1'b0};
  typedef enum logic [2:0] {
    WaitStores,
    Demand,
    Grant,
    Complete,
    Release,
    Finished
  } phase_t;
  phase_t phase_q;
  logic past_q = 0;
  wire rst = !past_q;
  logic [8:0] cycle_q;
  (* anyconst *) logic [7:0] first_byte, second_byte;
  logic [2:0] transaction_q;
  logic [1:0] sent_q, done_q;
  logic probe_seen_q, reply_seen_q, cut_seen_q, getm_seen_q;
  logic first_held_q, store_offer_q;
  logic [5:0] tid_q;
  logic ready, done, pending, fatal;
  logic agent_ready, agent_g_valid, agent_c_ready, agent_u_valid;
  logic mem_valid, mem_write;
  logic [4:0] mem_id;
  logic probe_taken, reply_taken, reply_has_data, getm_taken, cut_valid;
  logic [1:0] probe_opcode, reply_state;
  logic [255:0] reply_image;
  logic [1:0] held_puts;
  coh_d_t agent_request;
  coh_g_t agent_grant;
  coh_c_t agent_completion;
  coh_u_t agent_release;

  // Free-schedule controls (inactive when FREE_SCHEDULE == 0).
  logic conflict_primed_q, conflict_sent_q;
  logic [ 1:0] getm_count_q;
  logic [31:0] mem_pending_q;
  logic [ 1:0] mem_delay_q;
  logic mem_req_stall_q, agent_u_stall_q, cut_admit_stall_q, cut_inval_stall_q;
  logic [6:0] wa_hold_cnt_q;
  logic mem_delayed_seen_q, backpressure_seen_q, wb_probe_seen_q;
  logic response_valid;
  logic [4:0] response_id;
  logic response_valid_q;
  logic [4:0] response_id_q;
  logic mem_req_ready, agent_u_ready, cut_admit_ready, cut_inval_done, hold_wa;
  logic grant_ready_en, store_go, agent_go;
  logic prime_conflict;
  logic [7:0] conflict_byte, dma_write_byte;
  logic agent_offer_q;
  if (FREE_SCHEDULE) begin : gen_free_inputs
    // Unrestricted per-cycle primary inputs for timing, backpressure, WA hold,
    // and memory response ordering in safety verification. Scenario constants
    // are latched on the reset cycle so they remain stable across transactions.
    logic prime_conflict_q;
    logic [7:0] conflict_byte_q, dma_write_byte_q;
    always_ff @(posedge i_clk) begin
      if (rst) begin
        prime_conflict_q <= i_prime_conflict;
        conflict_byte_q  <= i_conflict_byte;
        dma_write_byte_q <= i_dma_write_byte;
      end
    end
    assign prime_conflict = prime_conflict_q;
    assign conflict_byte = conflict_byte_q;
    assign dma_write_byte = dma_write_byte_q;
    assign mem_req_ready = i_mem_req_ready;
    assign agent_u_ready = i_agent_u_ready;
    assign cut_admit_ready = i_cut_admit_ready;
    assign cut_inval_done = i_cut_inval_done;
    assign hold_wa = i_hold_wa;
    assign grant_ready_en = i_grant_ready_en;
    assign store_go = i_store_go;
    assign agent_go = i_agent_go;
    always_comb begin
      response_id = 5'd0;
      if (i_mem_order_low) begin
        for (int id = 31; id >= 0; id--) if (mem_pending_q[id]) response_id = 5'(id);
      end else begin
        for (int id = 0; id < 32; id++) if (mem_pending_q[id]) response_id = 5'(id);
      end
      response_valid = |mem_pending_q && i_mem_go;
    end
  end else begin : gen_fixed_inputs
    assign prime_conflict = 1'b0;
    assign conflict_byte = 8'h5a;
    assign dma_write_byte = 8'ha5;
    assign mem_req_ready = 1'b1;
    assign agent_u_ready = 1'b1;
    assign cut_admit_ready = 1'b1;
    assign cut_inval_done = 1'b1;
    assign hold_wa = 1'b0;
    assign grant_ready_en = 1'b1;
    assign store_go = 1'b1;
    assign agent_go = 1'b1;
    assign response_valid = response_valid_q;
    assign response_id = response_id_q;
  end

  wire doing_conflict = FREE_SCHEDULE && prime_conflict && !conflict_primed_q;
  wire store = !rst && store_offer_q;
  wire [7:0] write_mask = {7'd0, store};
  wire [31:0] store_addr = doing_conflict ? Conflict : Address;
  wire [63:0] write_data = {
    56'd0, doing_conflict ? conflict_byte : (sent_q == 0 ? first_byte : second_byte)
  };
  wire installed_second = sent_q == 2 && done_q == 2 && !pending;
  wire agent_valid = FREE_SCHEDULE ? agent_offer_q : (phase_q == Demand);
`ifdef SNAPSHOT_EDGE
  logic first_r, wr;
  wire r0 = transaction_q == 0 && reply_taken;
  always_ff @(posedge i_clk)
    if (rst) first_r <= 0;
    else if (r0) first_r <= 1;
  wire grant_ready = grant_ready_en && phase_q == Grant;
  wire rewrite_ready = first_r || r0;
  wire agent_allowed = transaction_q != 1 || installed_second;
  wire g0 = transaction_q == 0 && agent_g_valid && grant_ready;
  wire w2 = first_r && sent_q == 2 && wr;
  logic [3:0] race;
  always_ff @(posedge i_clk) begin
    if (rst) race <= 0;
    else if (!$past(rst)) begin
      race <= race | {g0 && !first_held_q, $past(g0) && w2, g0 && w2, g0 && $past(w2)};
      if (phase_q == Finished && first_byte != second_byte) begin
        c_immediate : cover (race[3]);
        c_before : cover (race[2]);
        c_on : cover (race[1]);
        c_after : cover (race[0]);
      end
    end
  end
`else
  wire grant_ready = grant_ready_en && phase_q == Grant && (transaction_q != 0 || installed_second);
  wire rewrite_ready = first_held_q;
  wire agent_allowed = 1;
`endif
  wire dma_write = transaction_q == 3;
  wire [255:0] expected = {
    240'd0,
    transaction_q == 4 ? dma_write_byte : 8'd0,
    transaction_q == 0 ? first_byte : second_byte
  };
  always_comb begin
    agent_request = '0;
    agent_request.addr = Address;
    agent_request.q = AgentKey;
    agent_request.size = 5;
    agent_request.opcode = dma_write ? coherence_pkg::DMAWrite : coherence_pkg::DMARead;
    agent_request.mask = dma_write ? 32'h2 : 0;
    agent_request.wdata = dma_write ? {240'd0, dma_write_byte, 8'd0} : 0;
    agent_completion = '0;
    agent_completion.q = AgentKey;
    agent_completion.addr = Address;
    agent_completion.tid = tid_q;
    agent_completion.status = coherence_pkg::Consumed;
  end
  always_ff @(posedge i_clk) begin
    past_q <= 1;
    if (rst) begin
      cycle_q <= 0;
      phase_q <= WaitStores;
      transaction_q <= 0;
      sent_q <= 0;
      done_q <= 0;
      probe_seen_q <= 0;
      reply_seen_q <= 0;
      cut_seen_q <= 0;
      getm_seen_q <= 0;
      getm_count_q <= 0;
      conflict_primed_q <= 0;
      conflict_sent_q <= 0;
      first_held_q <= 0;
      store_offer_q <= 0;
      response_valid_q <= 0;
      response_id_q <= 0;
      mem_pending_q <= 0;
      mem_delay_q <= 0;
      mem_req_stall_q <= 0;
      agent_u_stall_q <= 0;
      cut_admit_stall_q <= 0;
      cut_inval_stall_q <= 0;
      wa_hold_cnt_q <= 0;
      mem_delayed_seen_q <= 0;
      backpressure_seen_q <= 0;
      wb_probe_seen_q <= 0;
      agent_offer_q <= 0;
      tid_q <= 0;
    end else begin
      if (!(&cycle_q)) cycle_q <= cycle_q + 1'b1;
      mem_req_stall_q   <= !mem_req_ready;
      agent_u_stall_q   <= !agent_u_ready;
      cut_admit_stall_q <= !cut_admit_ready;
      cut_inval_stall_q <= !cut_inval_done;
      if (hold_wa && wa_hold_cnt_q < 7'd96) wa_hold_cnt_q <= wa_hold_cnt_q + 7'd1;
      if ((mem_valid && !mem_req_ready) || (agent_u_valid && !agent_u_ready) ||
          (cut_valid && !cut_inval_done))
        backpressure_seen_q <= 1'b1;
      // The CPU samples a launch credit on the preceding edge.
      if (doing_conflict) begin
        store_offer_q <= !store && ready && store_go && !conflict_sent_q &&
            (FREE_SCHEDULE || cycle_q > 6);
      end else begin
        store_offer_q <= !store && ready && store_go &&
            ((sent_q == 0 && (FREE_SCHEDULE || cycle_q > 6)) || (sent_q == 1 && rewrite_ready));
      end
      if (FREE_SCHEDULE) begin
        if (response_valid) begin
          mem_pending_q[response_id] <= 1'b0;
          mem_delay_q <= 2'd0;
        end else if (|mem_pending_q) begin
          mem_delayed_seen_q <= 1'b1;
          if (mem_delay_q < 2'd3) mem_delay_q <= mem_delay_q + 2'd1;
        end
        if (mem_valid && mem_req_ready) begin
          assert (!mem_write);
          assert (!mem_pending_q[mem_id]);
          mem_pending_q[mem_id] <= 1'b1;
        end
      end else begin
        response_valid_q <= mem_valid;
        if (mem_valid) begin
          assert (!mem_write);
          response_id_q <= mem_id;
        end
      end
      if (store) begin
        if (doing_conflict) conflict_sent_q <= 1'b1;
        else sent_q <= sent_q + 1'b1;
      end
      if (done) begin
        if (doing_conflict) conflict_primed_q <= 1'b1;
        else done_q <= done_q + 1'b1;
      end
      if (getm_taken) begin
        p_single_getm :
        assert (((FREE_SCHEDULE && prime_conflict) ? (getm_count_q < 2'd2) : !getm_seen_q) &&
            transaction_q == 0 && phase_q == WaitStores);
        if (FREE_SCHEDULE && prime_conflict) begin
          getm_count_q <= getm_count_q + 2'd1;
          if (getm_count_q == 2'd1) getm_seen_q <= 1'b1;
        end else begin
          getm_seen_q <= 1'b1;
        end
      end
      if (cut_valid) begin
        assert (dma_write);
        cut_seen_q <= 1;
      end
      if (probe_taken) begin
        assert (phase_q == Grant && !probe_seen_q);
        p_probe_kind :
        assert (probe_opcode == (dma_write ? coherence_pkg::ProbeInvalidate :
            coherence_pkg::ProbeSnapshot));
        probe_seen_q <= 1;
      end
      if (reply_taken) begin
        assert (phase_q == Grant && probe_seen_q && !reply_seen_q);
        p_reply_state :
        assert (reply_state == (transaction_q < 3 ? coherence_pkg::Modified :
            coherence_pkg::Invalid));
        p_reply_data : assert (reply_has_data == (transaction_q < 2 || dma_write));
        if (reply_has_data) p_snapshot_bytes : assert (reply_image == expected);
        reply_seen_q <= 1;
      end
      if (agent_g_valid) begin
        assert (phase_q == Grant && reply_seen_q && !agent_grant.error);
        assert (agent_grant.addr == Address && agent_grant.q == AgentKey);
        if (dma_write) begin
          assert (agent_grant.opcode == coherence_pkg::GrantAck && cut_seen_q);
        end else begin
          p_snapshot_result :
          assert (agent_grant.opcode == coherence_pkg::GrantData && agent_grant.data == expected);
        end
        if (transaction_q == 0 && !grant_ready) first_held_q <= 1;
      end
      if (!$past(rst) && $past(agent_g_valid && !grant_ready))
        p_snapshot_held : assert (agent_g_valid && agent_grant == $past(agent_grant));
      if (phase_q == WaitStores && getm_seen_q && done_q == 1 && !pending) phase_q <= Demand;
      if (agent_valid && agent_ready) begin
        agent_offer_q <= 0;
        phase_q <= Grant;
      end else if (FREE_SCHEDULE && !agent_offer_q && (phase_q == Demand) && agent_go &&
          agent_allowed) begin
        agent_offer_q <= 1;
      end
      if (agent_g_valid && grant_ready) begin
        tid_q   <= agent_grant.tid;
        phase_q <= Complete;
      end
      if (phase_q == Complete && agent_c_ready) phase_q <= Release;
      if (agent_u_valid && agent_u_ready) begin
        assert (phase_q == Release && agent_release.q == AgentKey &&
            agent_release.tid == tid_q && agent_release.addr == Address);
        phase_q <= transaction_q == 4 ? Finished : Demand;
        transaction_q <= transaction_q + 1'b1;
        probe_seen_q <= 0;
        reply_seen_q <= 0;
        cut_seen_q <= 0;
      end
      if (reply_taken && probe_opcode == coherence_pkg::ProbeSnapshot && (|held_puts))
        wb_probe_seen_q <= 1'b1;
      assert (!fatal && done_q <= sent_q);
      if (!FREE_SCHEDULE)
        p_snapshot_progress :
        assert (cycle_q < 9'd280 || (phase_q == Finished && installed_second));
      c_snapshot_versions :
      cover (phase_q == Finished && first_held_q && first_byte != second_byte);
      if (FREE_SCHEDULE) begin : gen_free_covers
        c_snapshot_probe_with_wb_live : cover (wb_probe_seen_q);
        c_snapshot_free_backpressure :
        cover (phase_q == Finished && wb_probe_seen_q && mem_delayed_seen_q &&
               backpressure_seen_q && first_held_q && (first_byte != second_byte));
      end
    end
  end

  logic line_ready;
  localparam bit CoverLineStop = COVER_LINE_STOP;
  wire start_line_stop = phase_q == Finished;
  `include "coherence_line_stop_cover.svh"

coherence_cluster_test_harness #(
      .L1D_MISSES(1),
      .L1D_CACHE_BYTES(FREE_SCHEDULE ? 64 : 256),
      .L1D_WAYS(FREE_SCHEDULE ? 1 : 4),
      .HOME_CACHE_BYTES(128),
      .HOME_WAYS(1),
      .HOME_COMPLETIONS(4),
      .HOME_RESULTS(2),
      .HOME_FILLS(1),
      .HOME_NUM_WB(2),
      .HOME_PREFETCH_SLOTS(0),
      // The reduced home runs without the hart's completion reserve.
      .HART_COMPLETION_RESERVE(1'b0)
  ) cluster (
`ifdef SNAPSHOT_EDGE
      .o_store_write(wr),
`endif

      .i_clk(i_clk),
      .i_rst(rst),
      .i_cmo_valid(1'b0),
      .i_cmo_kind(2'd1),
      .i_cmo_addr('0),
      .o_cmo_ready(),
      .o_cmo_done(),
      .i_fatal_stop(line_stop),
      .i_read_valid(1'b0),
      .i_read_id('0),
      .i_read_kind('0),
      .i_read_size(3'd3),
      .i_read_tag('0),
      .i_address(store_addr),
      .o_read_valid(),
      .i_read_ready(1'b1),
      .o_read_id(),
      .o_read_data(),
      .o_read_error(),
      .i_write_mask(write_mask),
      .i_write_data(write_data),
      .i_write_atomic('0),
      .i_write_sc('0),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag('0),
      .o_write_done(done),
      .o_write_inflight(),
      .o_store_ready(ready),
      .o_pending_store(pending),
      .o_sc_write_pending(),
      .o_atomic_live(),
      .o_block_valid(),
      .o_block_addr(),
      .i_atomic_protected('0),
      .i_sc_valid('0),
      .o_sc_ready(),
      .i_sc_address('0),
      .i_sc_size('0),
      .i_sc_tag('0),
      .i_sc_commit('0),
      .o_sc_result_valid(),
      .i_sc_result_ready(1'b1),
      .o_sc_success(),
      .o_sc_error(),
      .o_sc_write_done(),
      .o_sc_write_tag(),
      .i_reservation_valid('0),
      .i_reservation_addr('0),
      .i_reservation_size('0),
      .i_maint_valid('0),
      .i_maint_line('0),
      .i_maint_address('0),
      .o_maint_done(),
      .o_cut_hold(),
      .o_cut_admit_valid(),
      .i_cut_admit_ready(cut_admit_ready),
      .o_cut_address(),
      .o_cut_inval_valid(cut_valid),
      .i_cut_inval_done(cut_inval_done),
      .o_cut_release(),
      .i_hold_grant('0),
      .i_hold_wa(hold_wa),
      .i_hold_release(1'b0),
      .i_agent_valid(agent_valid),
      .o_agent_ready(agent_ready),
      .i_agent_d(agent_request),
      .o_agent_g_valid(agent_g_valid),
      .i_agent_g_ready(grant_ready),
      .o_agent_g(agent_grant),
      .i_agent_c_valid(phase_q == Complete),
      .o_agent_c_ready(agent_c_ready),
      .i_agent_c(agent_completion),
      .o_agent_u_valid(agent_u_valid),
      .i_agent_u_ready(agent_u_ready),
      .o_agent_u(agent_release),
      .o_mem_req_valid(mem_valid),
      .i_mem_req_ready(mem_req_ready),
      .o_mem_req_write(mem_write),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(mem_id),
      .i_mem_resp_valid(response_valid),
      .i_mem_resp_id(response_id),
      .i_mem_resp_data('0),
      .i_mem_resp_error('0),
      .o_probe_taken(probe_taken),
      .o_probe_opcode(probe_opcode),
      .o_reply_taken(reply_taken),
      .o_reply_state(reply_state),
      .o_reply_data_valid(reply_has_data),
      .o_reply_data(reply_image),
      .o_getm_taken(getm_taken),
      .o_l1d_perf(),
      .o_l2_perf(),
      .o_l2_write_perf(),
      .o_live_stores(),
      .o_held_puts(held_puts),
      .o_load_grant(),
      .o_fatal(fatal),
      .o_fatal_addr(),
      // Only cover tasks issue line reads after the normal traffic.
      .i_line_req_valid(stop_req_valid),
      .o_line_req_ready(line_ready),
      .i_line_req_write(1'b0),
      .i_line_req_addr(stop_req_valid ? Address : '0),
      .i_line_req_data('0),
      .i_line_req_mask('0),
      .i_line_req_id(stop_req_valid ? stop_req_id : 4'd0),
      .o_line_d_valid(line_d_valid),
      .o_line_d_ready(line_d_ready),
      .o_line_resp_valid(),
      .o_line_resp_id(),
      .o_line_resp_data(),
      .o_line_resp_error()
  );
`ifdef DMA_FAULT
  `include "dma_fault.svh"
`endif
endmodule

// Directed staggered-backpressure and live-PutM wrapper for coh_snapshot_free_bmc
// and coh_snapshot_free_cover. Drives only external input ports of
// coherence_snapshot_formal with FREE_SCHEDULE=1 (full per-cycle unconstrained
// BMC at depth 350 over coherence_cluster_test_harness exceeds CI solver budgets).
module coherence_snapshot_free_cover_wrapper #(
    parameter bit COVER_LINE_STOP = 0
) (
    input logic i_clk
);
  logic [8:0] cyc_q = 9'd0;
  always_ff @(posedge i_clk) if (!(&cyc_q)) cyc_q <= cyc_q + 9'd1;

  coherence_snapshot_formal #(
      .COVER_LINE_STOP(COVER_LINE_STOP),
      .FREE_SCHEDULE  (1'b1)
  ) dut (
      .i_clk(i_clk),
      .i_prime_conflict(1'b1),
      .i_conflict_byte(8'h5a),
      .i_dma_write_byte(8'ha5),
      .i_mem_req_ready(cyc_q[0]),
      .i_agent_u_ready(!cyc_q[0]),
      .i_cut_admit_ready(1'b1),
      .i_cut_inval_done(cyc_q[0]),
      .i_hold_wa(cyc_q < 9'd96),
      .i_grant_ready_en(1'b1),
      .i_store_go(1'b1),
      .i_agent_go(1'b1),
      .i_mem_go(cyc_q[1:0] == 2'd3),
      .i_mem_order_low(1'b0)
  );
endmodule
