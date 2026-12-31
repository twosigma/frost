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

// Bounded service of a finite mixed burst on the production controller.
// The probe inputs are connected to controller wires after flattening.
module coherence_l1d_progress_formal #(
    parameter bit COVER_PROFILE = 1'b0
) (
    input logic i_clk,
    input logic [7:0] watch_valid,
    input logic [7:0] watch_miss,
    input logic [3:0] watch_live,
    input logic [3:0] watch_store,
    input logic [3:0] watch_done,
    input logic watch_borrowed,
    input logic watch_waiting,
    input logic watch_look_available,
    input logic watch_read_waiting,
    input logic watch_store_turn,
    input logic watch_grant_hold,
    input logic watch_grant_valid,
    input logic watch_head_ready,
    input logic watch_priority_block,
    input logic [3:0] watch_phase,
    input logic [3:0] watch_operation
);
  localparam int FairCycles = 4;
  localparam int LoadBound  = 100;
  localparam int StoreBound = 64;
  `FROST_COHERENCE_TYPES(32)
  logic reset_q = 1'b1;
  logic [7:0] cycle_q = 0;
  always_ff @(posedge i_clk) begin
    reset_q <= 1'b0;
    if (cycle_q != 255) cycle_q <= cycle_q + 1'b1;
  end
  wire rst = reset_q;
  wire store_offer = !rst && cycle_q >= 2 && cycle_q <= 5;
  wire read_offer = !rst && cycle_q >= 6 && cycle_q <= 9;
  wire [31:0] cpu_addr = store_offer ? 32'h80000000 + (32'(cycle_q) - 2) * 128 :
      32'h80001000 + (32'(cycle_q) - 6) * 128;
  logic store_ready, read_valid, read_error, fatal;
  logic [2:0] read_id;
  logic [3:0] d_valid, c_valid;
  logic [3:0] d_ready, c_ready;
  logic read_ready, w_ready;
  (* anyseq *) logic [3:0] free_d_ready, free_c_ready;
  (* anyseq *) logic free_read_ready, free_w_ready;
  logic [3:0][343:0] d_bits;
  logic [3:0][49:0] c_bits;
  coh_g_t grant;
  coh_u_t release_packet;
  coh_w_t writeback;
  coh_wa_t ack;
  logic g_ready, u_ready, w_valid, wa_ready;
  logic [3:0] grant_pending_q, release_pending_q;
  logic [3:0][343:0] saved_d_q;
  logic [3:0][ 49:0] saved_c_q;
  logic g_offer, u_offer, wa_offer;
  logic [1:0] g_pick, u_pick;
  logic wa_pick;
  (* anyseq *) logic free_g_offer, free_u_offer, free_wa_offer;
  (* anyseq *) logic [1:0] free_g_pick, free_u_pick;
  (* anyseq *) logic free_wa_pick;
  wire g_valid = g_offer && grant_pending_q[g_pick];
  wire u_valid = u_offer && release_pending_q[u_pick];
  logic [1:0] ack_pending_q;
  logic [1:0][291:0] saved_w_q;
  wire wa_valid = wa_offer && ack_pending_q[wa_pick];
  coh_d_t selected_d;
  coh_c_t selected_c;
  coh_w_t selected_w;
  assign selected_d = saved_d_q[g_pick];
  assign selected_c = saved_c_q[u_pick];
  assign selected_w = saved_w_q[wa_pick];
  always_comb begin
    grant = '0;
    grant.q = selected_d.q;
    grant.addr = selected_d.addr;
    grant.tid = {4'd0, g_pick};
    grant.opcode = selected_d.opcode == coherence_pkg::GetS ?
        coherence_pkg::GrantS : coherence_pkg::GrantM;
    release_packet = '0;
    release_packet.q = selected_c.q;
    release_packet.addr = selected_c.addr;
    release_packet.tid = selected_c.tid;
    ack = '0;
    ack.hart = selected_w.hart;
    ack.put_id = selected_w.put_id;
    ack.epoch = selected_w.epoch;
    ack.addr = selected_w.addr;
  end
`ifdef L1D_REPLY_OPPORTUNITIES
  // A previously offered packet still owns this port. Other packets have
  // no arbitration opportunity until the cycle after that packet transfers.
  logic g_held_q, u_held_q, wa_held_q;
  always_ff @(posedge i_clk) begin
    g_held_q <= !rst && g_valid && !g_ready;
    u_held_q <= !rst && u_valid && !u_ready;
    wa_held_q <= !rst && wa_valid && !wa_ready;
  end
`endif
  // Per-message deadlines include arbitration on the shared G, U and WA
  // ports. No assumption names a controller service decision.
  logic [3:0] d_age_q[4], c_age_q[4], g_age_q[4], u_age_q[4];
  logic [3:0] w_age_q, read_age_q, wa_age_q[2];
  // This profile selects a witness from the deadline model. The assertion
  // task keeps every per-cycle channel choice free.
  if (COVER_PROFILE) begin : gen_cover_profile
    logic [1:0] oldest_g, oldest_u;
    logic oldest_wa;
    always_comb begin
      oldest_g  = 0;
      oldest_u  = 0;
      oldest_wa = 0;
      for (int ep = 0; ep < 4; ep++) begin
        if (grant_pending_q[ep] && (!grant_pending_q[oldest_g] || g_age_q[ep] > g_age_q[oldest_g]))
          oldest_g = 2'(ep);
        if (release_pending_q[ep] && (!release_pending_q[oldest_u] ||
            u_age_q[ep] > u_age_q[oldest_u]))
          oldest_u = 2'(ep);
      end
      if (ack_pending_q[1] && (!ack_pending_q[0] || wa_age_q[1] > wa_age_q[0])) oldest_wa = 1;
      for (int ep = 0; ep < 4; ep++) begin
        d_ready[ep] = d_age_q[ep] == FairCycles - 1;
        c_ready[ep] = 1'b1;
      end
      read_ready = 1'b1;
      w_ready = w_age_q == FairCycles - 1;
      g_pick = oldest_g;
      u_pick = oldest_u;
      wa_pick = oldest_wa;
      g_offer = g_age_q[oldest_g] == FairCycles - 1;
      u_offer = u_age_q[oldest_u] == FairCycles - 1;
      wa_offer = wa_age_q[oldest_wa] == FairCycles - 1;
    end
  end else begin : gen_free_channels
    assign d_ready = free_d_ready;
    assign c_ready = free_c_ready;
    assign read_ready = free_read_ready;
    assign w_ready = free_w_ready;
    assign g_pick = free_g_pick;
    assign u_pick = free_u_pick;
    assign wa_pick = free_wa_pick;
    assign g_offer = free_g_offer;
    assign u_offer = free_u_offer;
    assign wa_offer = free_wa_offer;
  end
  always_ff @(posedge i_clk) begin
    if (rst) begin
      grant_pending_q <= 0;
      release_pending_q <= 0;
      ack_pending_q <= 0;
      w_age_q <= 0;
      read_age_q <= 0;
      for (int ep = 0; ep < 4; ep++) begin
        d_age_q[ep]   <= 0;
        c_age_q[ep]   <= 0;
        g_age_q[ep]   <= 0;
        u_age_q[ep]   <= 0;
        saved_d_q[ep] <= '0;
        saved_c_q[ep] <= '0;
      end
      for (int wb = 0; wb < 2; wb++) begin
        wa_age_q[wb]  <= 0;
        saved_w_q[wb] <= '0;
      end
    end else begin
      for (int ep = 0; ep < 4; ep++) begin
        d_age_q[ep] <= d_valid[ep] && !d_ready[ep] ? d_age_q[ep] + 1'b1 : 0;
        c_age_q[ep] <= c_valid[ep] && !c_ready[ep] ? c_age_q[ep] + 1'b1 : 0;
`ifdef L1D_REPLY_OPPORTUNITIES
        if (g_held_q && grant_pending_q[ep] && g_pick != 2'(ep))
          g_age_q[ep] <= g_age_q[ep];
        else
`endif
        g_age_q[ep] <= grant_pending_q[ep] && !(g_valid && g_pick == 2'(ep)) ?
            g_age_q[ep] + 1'b1 : 0;
`ifdef L1D_REPLY_OPPORTUNITIES
        if (u_held_q && release_pending_q[ep] && u_pick != 2'(ep))
          u_age_q[ep] <= u_age_q[ep];
        else
`endif
        u_age_q[ep] <= release_pending_q[ep] && !(u_valid && u_pick == 2'(ep)) ?
            u_age_q[ep] + 1'b1 : 0;
        assume (d_age_q[ep] < FairCycles && c_age_q[ep] < FairCycles);
        assume (g_age_q[ep] < FairCycles && u_age_q[ep] < FairCycles);
        if (d_valid[ep] && d_ready[ep]) begin
          grant_pending_q[ep] <= 1;
          saved_d_q[ep] <= d_bits[ep];
        end
        if (g_valid && g_ready && g_pick == 2'(ep)) grant_pending_q[ep] <= 0;
        if (c_valid[ep] && c_ready[ep]) begin
          release_pending_q[ep] <= 1;
          saved_c_q[ep] <= c_bits[ep];
        end
        if (u_valid && u_ready && u_pick == 2'(ep)) release_pending_q[ep] <= 0;
      end
      w_age_q <= w_valid && !w_ready ? w_age_q + 1'b1 : 0;
      read_age_q <= read_valid && !read_ready ? read_age_q + 1'b1 : 0;
      assume (w_age_q < FairCycles && read_age_q < FairCycles);
      for (int wb = 0; wb < 2; wb++) begin
`ifdef L1D_REPLY_OPPORTUNITIES
        if (wa_held_q && ack_pending_q[wb] && wa_pick != 1'(wb))
          wa_age_q[wb] <= wa_age_q[wb];
        else
`endif
        wa_age_q[wb] <= ack_pending_q[wb] && !(wa_valid && wa_pick == 1'(wb)) ?
            wa_age_q[wb] + 1'b1 : 0;
        assume (wa_age_q[wb] < FairCycles);
        if (w_valid && w_ready && writeback.put_id == 1'(wb)) begin
          ack_pending_q[wb] <= 1;
          saved_w_q[wb] <= writeback;
        end
        if (wa_valid && wa_ready && wa_pick == 1'(wb)) ack_pending_q[wb] <= 0;
      end
      // A selected response remains on its port through backpressure.
      if ($past(!rst && g_valid && !g_ready)) assume (g_valid && $stable(grant));
      if ($past(!rst && u_valid && !u_ready)) assume (u_valid && $stable(release_packet));
      if ($past(!rst && wa_valid && !wa_ready)) assume (wa_valid && $stable(ack));
    end
  end

`ifdef L1D_REPLY_OPPORTUNITIES
  `include "coherence_l1d_arbitration.svh"
`endif

  coherence_l1d #(
      .CACHE_BYTES(64),
      .WAYS(1),
      .TAG_BITS(2),
      .MISSES(4),
      .ZERO_LINE(0),
      .FULL_LINE(0),
      .STREAM_PREFETCH(1)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_fatal_stop(1'b0),
      .i_read_valid(read_offer),
      .i_read_id(3'(cycle_q - 6)),
      .i_read_kind(2'd0),
      .i_read_size(3'd3),
      .i_read_tag(2'd0),
      .i_address(cpu_addr),
      .o_read_valid(read_valid),
      .i_read_ready(read_ready),
      .o_read_id(read_id),
      .o_read_data(),
      .o_read_error(read_error),
      .i_write_mask(store_offer ? 8'h01 : 8'h00),
      .i_write_data(64'd0),
      .i_write_atomic(1'b0),
      .i_write_sc(1'b0),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag(2'd0),
      .o_write_done(),
      .o_write_inflight(),
      .o_store_ready(store_ready),
      .o_twin_push(),
      .o_twin_push_addr(),
      .o_pending_store(),
      .o_sc_write_pending(),
      .o_atomic_live(),
      .o_block_valid(),
      .o_block_addr(),
      .o_block_word_mask(),
      .i_atomic_protected(1'b0),
      .i_sc_valid(1'b0),
      .o_sc_ready(),
      .i_sc_address(32'd0),
      .i_sc_size(3'd0),
      .i_sc_tag(2'd0),
      .i_sc_commit(1'b0),
      .o_sc_result_valid(),
      .i_sc_result_ready(1'b1),
      .o_sc_success(),
      .o_sc_error(),
      .o_sc_write_done(),
      .o_sc_write_tag(),
      .i_reservation_valid(1'b0),
      .i_reservation_addr(32'd0),
      .i_reservation_size(3'd0),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address(32'd0),
      .o_maint_done(),
      .o_cut_hold(),
      .o_cut_admit_valid(),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b1),
      .o_cut_address(),
      .o_cut_inval_valid(),
      .i_cut_inval_done(1'b1),
      .o_cut_release(),
      .o_d_valid(d_valid),
      .i_d_ready(d_ready),
      .o_d(d_bits),
      .i_p_valid(1'b0),
      .o_p_ready(),
      .i_p(62'd0),
      .o_r_valid(),
      .i_r_ready(1'b1),
      .o_r(),
      .o_w_valid(w_valid),
      .i_w_ready(w_ready),
      .o_w(writeback),
      .i_wa_valid(wa_valid),
      .o_wa_ready(wa_ready),
      .i_wa(ack),
      .i_g_valid(g_valid),
      .o_g_ready(g_ready),
      .i_g(grant),
      .o_c_valid(c_valid),
      .i_c_ready(c_ready),
      .o_c(c_bits),
      .i_u_valid(u_valid),
      .o_u_ready(u_ready),
      .i_u(release_packet),
      .o_fatal(fatal),
      .o_fatal_addr(),
      .o_probe_filter_events(),
      .o_perf_events()
  );

  logic [7:0] load_age_q[4], store_age_q[3];
  logic [3:0] returned_q, installed_loads_q, installed_stores_q, load_wait_q;
  // This burst issues ID n exactly once, at cycle 6 + n for n in 0..3.
  // Check the full ID even on a stalled response. A repeated
  // handshake cannot set a different bit in the completion mask.
  wire read_issued = !read_id[2] && cycle_q > 8'd6 + 8'(read_id);
  logic unexpected_read_q;
  logic [2:0] store_wait_q;
  logic [3:0] load_install, store_install;
  logic [3:0][3:0] load_install_ep, store_install_ep;
  wire [3:0] load_within_bound;
  wire [2:0] store_within_bound;
  for (genvar ep = 0; ep < 4; ep++) begin : gen_completion
    coh_c_t packet;
    assign packet = c_bits[ep];
    for (genvar slot = 0; slot < 4; slot++) begin : gen_slot
      assign load_install_ep[ep][slot] = c_valid[ep] &&
          packet.addr == 32'h80001000 + 32'(slot) * 128;
      assign store_install_ep[ep][slot] = c_valid[ep] &&
          packet.addr == 32'h80000000 + 32'(slot) * 128;
    end
  end
  for (genvar slot = 0; slot < 4; slot++) begin : gen_install
    assign load_install[slot] = load_install_ep[0][slot] | load_install_ep[1][slot] |
        load_install_ep[2][slot] | load_install_ep[3][slot];
    assign store_install[slot] = store_install_ep[0][slot] | store_install_ep[1][slot] |
        store_install_ep[2][slot] | store_install_ep[3][slot];
  end
  logic borrowed_wait_seen_q, look_resumed_q;
  logic store_completed_q, look_turn_seen_q;
  logic writeback_wait_seen_q, writeback_completed_q, deadline_seen_q;
  wire look_started = watch_phase == 1 && watch_operation == 8;
  // While a borrowed store is live, a waiting read also defers lookahead.
  wire look_opportunity = watch_phase == 0 && watch_look_available &&
      !(watch_read_waiting && (watch_store_turn || watch_borrowed)) && !watch_grant_hold &&
      !watch_grant_valid && !watch_head_ready;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      returned_q <= 0;
      unexpected_read_q <= 0;
      installed_loads_q <= 0;
      installed_stores_q <= 0;
      load_wait_q <= 0;
      store_wait_q <= 0;
      borrowed_wait_seen_q <= 0;
      look_resumed_q <= 0;
      store_completed_q <= 0;
      look_turn_seen_q <= 0;
      writeback_wait_seen_q <= 0;
      writeback_completed_q <= 0;
      deadline_seen_q <= 0;
      for (int slot = 0; slot < 4; slot++) load_age_q[slot] <= 0;
      for (int ep = 0; ep < 3; ep++) store_age_q[ep] <= 0;
    end else begin
      if (read_valid && !read_issued) unexpected_read_q <= 1;
      if (read_valid && read_ready && read_issued) returned_q[read_id[1:0]] <= 1;
      installed_loads_q  <= installed_loads_q | load_install;
      installed_stores_q <= installed_stores_q | store_install;
      if (watch_borrowed && watch_waiting && watch_priority_block) begin
        borrowed_wait_seen_q <= 1;
      end
      if (borrowed_wait_seen_q && $past(!rst && look_opportunity) && look_started)
        look_resumed_q <= 1;
      if ($past(!rst && look_opportunity) && look_started) look_turn_seen_q <= 1;
      if (w_valid && w_ready && w_age_q == FairCycles - 1) writeback_wait_seen_q <= 1;
      if (writeback_wait_seen_q && wa_valid && wa_ready && wa_age_q[wa_pick] == FairCycles - 1)
        writeback_completed_q <= 1;
      for (int ep = 0; ep < 4; ep++)
      if (release_pending_q[ep] && u_age_q[ep] == FairCycles - 1 &&
            u_valid && u_ready && u_pick == 2'(ep))
        deadline_seen_q <= 1;
      for (int slot = 0; slot < 4; slot++) begin
        if (!load_wait_q[slot] && watch_valid[slot] && watch_miss[slot]) begin
          load_wait_q[slot] <= 1;
          load_age_q[slot]  <= 1;
        end else if (load_wait_q[slot] && !installed_loads_q[slot] && !load_install[slot])
          load_age_q[slot] <= load_age_q[slot] + 1'b1;
      end
      for (int ep = 1; ep < 4; ep++) begin
        if (borrowed_wait_seen_q && c_valid[ep] && store_wait_q[ep-1] &&
            store_age_q[ep-1] <= StoreBound)
          store_completed_q <= 1;
        if (!store_wait_q[ep-1] && watch_live[ep] && watch_store[ep] && !watch_done[ep]) begin
          store_wait_q[ep-1] <= 1;
          store_age_q[ep-1]  <= 1;
        end else if (c_valid[ep]) begin
          store_wait_q[ep-1] <= 0;
          store_age_q[ep-1]  <= 0;
        end else if (store_wait_q[ep-1]) store_age_q[ep-1] <= store_age_q[ep-1] + 1'b1;
      end
      if ($past(!rst && look_opportunity)) p_look_progress : assert (look_started);
      p_load_progress : assert (&load_within_bound);
      p_store_progress : assert (&store_within_bound);
      p_store_admission : assert (!store_offer || $past(store_ready));
      p_no_error : assert (!fatal && !(read_valid && (read_error || !read_issued)));
      if (cycle_q >= 156)
        p_burst_progress : assert (&installed_loads_q && &installed_stores_q && &returned_q);
      if (cycle_q >= 158) p_priority_progress : assert (!watch_priority_block);
      c_progress_witness :
      cover (borrowed_wait_seen_q && !watch_priority_block && store_completed_q && &load_wait_q &&
          look_resumed_q && look_turn_seen_q && deadline_seen_q && writeback_completed_q &&
          &installed_loads_q && &installed_stores_q &&
          &returned_q && !unexpected_read_q && !read_valid &&
          load_age_q[0] <= LoadBound && load_age_q[1] <= LoadBound &&
          load_age_q[2] <= LoadBound && load_age_q[3] <= LoadBound);
    end
  end
  for (genvar slot = 0; slot < 4; slot++) begin : gen_load_progress
    assign load_within_bound[slot] = !load_wait_q[slot] || installed_loads_q[slot] ||
        load_age_q[slot] < LoadBound || load_install[slot];
  end
  for (genvar ep = 1; ep < 4; ep++) begin : gen_store_progress
    assign store_within_bound[ep-1] = !store_wait_q[ep-1] ||
        store_age_q[ep-1] < StoreBound || c_valid[ep];
  end
endmodule
