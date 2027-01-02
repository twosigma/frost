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

// Bounded formal harness for coherence_home with FAST_D=1, D_DATA_LATE=1,
// LINE_BYTES=64, PREFETCH_SLOTS=1, COMPLETIONS=4, and RESULTS=2. An
// independent admission-edge ordering oracle checks dispatch order, fill-forward
// order, CMO waiter-seat suppression, and prefetch no-fill marking across both
// FAST_TAG_LAUNCH=1 and FAST_TAG_LAUNCH=0, alongside an independent per-engine
// result scoreboard for arbiterless multi-engine result acceptance.
module coherence_home_fast_d_order_formal #(
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned WAYS = 1,
    parameter int unsigned FILLS = 2,
    parameter int unsigned COMPLETIONS = 4,
    parameter int unsigned PREFETCH_SLOTS = 1,
    parameter bit FAST_TAG_LAUNCH = 1'b1,
    parameter bit FAST_D = 1'b1,
    localparam int unsigned OffsetBits = $clog2(LINE_BYTES),
    localparam int unsigned AddressBits = $clog2(8 * LINE_BYTES * WAYS)
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_stop,
    input logic i_d_valid,
    input logic i_fast,
    input logic [343:0] i_d,
    input logic i_p_ready,
    input logic i_r_valid,
    input logic [306:0] i_r,
    input logic i_w_valid,
    input logic [291:0] i_w,
    input logic i_wa_ready,
    input logic i_g_ready,
    input logic i_c_valid,
    input logic [49:0] i_c,
    input logic i_u_ready,
    input logic i_mem_ready,
    input logic i_mem_valid,
    input logic [4:0] i_mem_id,
    input logic i_mem_error
);
  `FROST_COHERENCE_TYPES(32)
  coh_d_t demand;
  wire fast_offer = FAST_D && i_fast;
  coh_r_t reply;
  coh_w_t put;
  coh_c_t completion;
  always_comb begin
    demand = i_d;
    demand.addr[31:AddressBits] = '0;
    demand.wdata = '0;
    reply = i_r;
    reply.addr[31:AddressBits] = '0;
    reply.data = '0;
    put = i_w;
    put.addr[31:AddressBits] = '0;
    put.data = '0;
    completion = i_c;
    completion.addr[31:AddressBits] = '0;
  end

  logic d_ready, fast_ready, g_valid, c_ready, u_valid;
  coh_g_t grant_out;
  coh_u_t release_out;

  coherence_home #(
      .NUM_WB(2),
      .COMPLETIONS(COMPLETIONS),
      .RESULTS(2),
      .PREFETCH_SLOTS(PREFETCH_SLOTS),
      .FILLS(FILLS),
      .PREFETCH_RESERVE(0),
      .LINE_BYTES(LINE_BYTES),
      .CACHE_BYTES(2 * LINE_BYTES * WAYS),
      .WAYS(WAYS),
      .ULTRA(1'b0),
      .FAST_TAG_LAUNCH(FAST_TAG_LAUNCH),
      .D_DATA_LATE(FAST_D),
      .FAST_D(FAST_D)
  ) home (
      .i_clk,
      .i_rst,
      .i_fatal_stop(i_stop),
      .i_d_valid(i_d_valid && !fast_offer),
      .o_d_ready(d_ready),
      .i_d(demand),
      .i_fast_valid(i_d_valid && fast_offer),
      .o_fast_ready(fast_ready),
      .i_fast_d(demand),
      .o_p_valid(),
      .i_p_ready,
      .o_p(),
      .i_r_valid,
      .o_r_ready(),
      .i_r(reply),
      .i_r_key({2{reply.tid, reply.addr[31:5]}}),
      .i_w_valid,
      .o_w_ready(),
      .i_w(put),
      .o_wa_valid(),
      .i_wa_ready,
      .o_wa(),
      .o_g_valid(g_valid),
      .i_g_ready,
      .o_g(grant_out),
      .i_c_valid,
      .o_c_ready(c_ready),
      .i_c(completion),
      .o_u_valid(u_valid),
      .i_u_ready,
      .o_u(release_out),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(),
      .i_mem_req_ready(i_mem_ready),
      .o_mem_req_write(),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(),
      .i_mem_resp_valid(i_mem_valid),
      .i_mem_resp_id(i_mem_id),
      .i_mem_resp_data('0),
      .i_mem_resp_error(i_mem_error),
      .o_perf_events(),
      .o_write_perf_events(),
      .o_fatal(),
      .o_fatal_addr()
  );

  // Independent admission-edge ordering oracle.
  logic f_past_valid = 1'b0;
  logic [COMPLETIONS-1:0] f_live_q;
  logic [COMPLETIONS-1:0] f_handed_q;
  logic [COMPLETIONS-1:0] f_is_pf_q;
  logic [COMPLETIONS-1:0] f_is_cmo_q;
  logic [COMPLETIONS-1:0] f_holds_line_q;
  logic [COMPLETIONS-1:0] f_after_cmo_q;
  logic [COMPLETIONS-1:0] f_pf_must_nofill_q;
  logic [31:0] f_addr_q[COMPLETIONS];
  logic [8:0] f_q_q[COMPLETIONS];
  logic [COMPLETIONS-1:0] f_must_follow_q[COMPLETIONS];

  // Independent per-engine result scoreboard.
  logic [1:0] f_eng_active_q;
  logic [1:0] f_eng_offered_q;
  logic [1:0][5:0] f_eng_tid_q;
  logic [COMPLETIONS-1:0] f_slot_result_taken_q;

  logic [3:0] f_opcode_q[COMPLETIONS];
  logic [COMPLETIONS-1:0] f_granted_q, f_completed_q;
  // Fast port contract assumptions (matching coherence_home_control_harness).
  if (FAST_D) begin : gen_fast_contract
    always_comb
      if (!i_rst && i_d_valid && fast_offer) begin
        assume (demand.q.src == 2'd0 && demand.q.epoch == 1'b0 && coherence_pkg::legal_q(
            demand.q
        ) && coherence_pkg::legal_opcode(
            demand.q, demand.opcode
        ) && demand.opcode != coherence_pkg::DMAWrite && demand.addr[4:0] == 0);
        for (int slot = 0; slot < COMPLETIONS; slot++)
        if (f_live_q[slot]) assume (f_q_q[slot] != demand.q);
      end
  end

  wire admit_d = i_d_valid && !fast_offer && d_ready;
  wire admit_fast = i_d_valid && fast_offer && fast_ready;
  wire admit_any = admit_d || admit_fast;
  // Lowest idle slot of the requester's partition, before this edge's U.
  wire admit_pf = admit_d && demand.q.src == 2'd3;
  logic [1:0] admit_slot;
  localparam int MainSlots = int'(COMPLETIONS - PREFETCH_SLOTS);
  logic admit_room;
  always_comb begin
    admit_room = 1'b0;
    admit_slot = '0;
    for (int s = 0; s < COMPLETIONS; s++) begin
      if (!admit_room && !f_live_q[s] && (admit_pf == (s >= MainSlots))) begin
        admit_slot = 2'(s);
        admit_room = 1'b1;
      end
    end
  end
  // Decode the wire opcodes independently of the home scope predicates.
  wire admit_cmo = demand.opcode inside {4'd11, 4'd12, 4'd13};
  wire admit_holds_line = admit_cmo || demand.opcode == 4'd10;

  logic [COMPLETIONS-1:0] oracle_same_block, oracle_orders, oracle_cmo_match;
  always_comb begin
    for (int s = 0; s < COMPLETIONS; s++) begin
      oracle_same_block[s] = (f_addr_q[s] >> OffsetBits) == (demand.addr >> OffsetBits);
      oracle_orders[s] = f_live_q[s] && !f_handed_q[s] && !f_is_pf_q[s] && !admit_pf &&
          oracle_same_block[s] &&
          (OffsetBits == 5 || f_addr_q[s][5] == demand.addr[5] || admit_holds_line ||
           f_holds_line_q[s]);
      oracle_cmo_match[s] = f_live_q[s] && oracle_same_block[s] && f_is_cmo_q[s];
    end
  end

  // A dispatch binds an engine to the accepted identity. Only accepted U
  // releases its slot. DMA ordering can end sooner, at its result handoff.
  wire work_fire = home.work_valid && home.run;
  wire work_buf = home.work_buffer;
  wire [1:0] work_slot = home.work_tid[1:0];
  wire [1:0] fill_idx = home.forward_result.tid[1:0];
  wire [1:0] grant_idx = grant_out.tid[1:0];
  wire [1:0] done_idx = completion.tid[1:0];
  wire [1:0] release_idx = release_out.tid[1:0];
  logic [COMPLETIONS-1:0] rel_fire, res_take, fwd_fire;
  coh_g_t offered[2];
  for (genvar e = 0; e < 2; e++) begin : gen_offer
    assign offered[e] = home.engine_result_payload[e];
  end
  always_comb begin
    res_take = '0;
    for (int e = 0; e < 2; e++) begin
      if (home.run && home.engine_result[e]) res_take[f_eng_tid_q[e][1:0]] = 1'b1;
    end
    for (int s = 0; s < COMPLETIONS; s++) begin
      rel_fire[s] = u_valid && i_u_ready && release_out.q == f_q_q[s] && f_live_q[s];
      fwd_fire[s] = home.forward_valid && home.forward_ready &&
          home.forward_result.q == f_q_q[s] && f_live_q[s];
    end
  end

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);

    if (i_rst) begin
      f_live_q <= '0;
      f_handed_q <= '0;
      f_is_pf_q <= '0;
      f_is_cmo_q <= '0;
      f_holds_line_q <= '0;
      f_after_cmo_q <= '0;
      f_pf_must_nofill_q <= '0;
      f_eng_active_q <= '0;
      f_eng_offered_q <= '0;
      f_slot_result_taken_q <= '0;
      f_granted_q <= '0;
      f_completed_q <= '0;
      for (int s = 0; s < COMPLETIONS; s++) begin
        f_opcode_q[s] <= '0;
        f_addr_q[s] <= '0;
        f_q_q[s] <= '0;
        f_must_follow_q[s] <= '0;
      end
      for (int e = 0; e < 2; e++) f_eng_tid_q[e] <= '0;
    end else begin
      for (int s = 0; s < COMPLETIONS; s++) begin
        if (g_valid && i_g_ready && grant_out.tid == 6'(s)) f_granted_q[s] <= 1'b1;
        if (i_c_valid && c_ready && completion.tid == 6'(s)) f_completed_q[s] <= 1'b1;
        if (admit_any && admit_slot == 2'(s)) begin
          f_live_q[s] <= 1'b1;
          f_handed_q[s] <= 1'b0;
          f_is_pf_q[s] <= admit_pf;
          f_is_cmo_q[s] <= admit_cmo;
          f_holds_line_q[s] <= admit_holds_line;
          f_opcode_q[s] <= demand.opcode;
          f_addr_q[s] <= demand.addr;
          f_q_q[s] <= demand.q;
          f_after_cmo_q[s] <= |oracle_cmo_match;
          f_must_follow_q[s] <= oracle_orders & ~rel_fire;
          f_pf_must_nofill_q[s] <= admit_pf && |(f_live_q & ~f_is_pf_q & oracle_same_block);
          f_slot_result_taken_q[s] <= 1'b0;
        end else begin
          if (rel_fire[s]) begin
            f_live_q[s] <= 1'b0;
            f_granted_q[s] <= 1'b0;
            f_completed_q[s] <= 1'b0;
            f_handed_q[s] <= 1'b0;
            f_must_follow_q[s] <= '0;
            f_after_cmo_q[s] <= 1'b0;
            f_pf_must_nofill_q[s] <= 1'b0;
            f_slot_result_taken_q[s] <= 1'b0;
          end else begin
            f_must_follow_q[s] <= f_must_follow_q[s] & ~f_handed_q & ~rel_fire;
            if (res_take[s] && f_q_q[s][8:7] == 2'd2) f_handed_q[s] <= 1'b1;
            if (admit_any && !admit_pf && f_live_q[s] && f_is_pf_q[s] && oracle_same_block[s])
              f_pf_must_nofill_q[s] <= 1'b1;
            if (res_take[s] || fwd_fire[s]) f_slot_result_taken_q[s] <= 1'b1;
          end
        end
      end

      for (int e = 0; e < 2; e++) begin
        if (work_fire && work_buf == 1'(e)) begin
          f_eng_active_q[e]  <= 1'b1;
          f_eng_offered_q[e] <= 1'b0;
          f_eng_tid_q[e]     <= {4'b0, work_slot};
        end
        if (home.run && home.array_response && home.decision_retry &&
            home.array_token == 3'(e)) begin
          f_eng_active_q[e]  <= 1'b0;
          f_eng_offered_q[e] <= 1'b0;
        end
        if (home.engine_result[e] && home.run) begin
          f_eng_active_q[e]  <= 1'b0;
          f_eng_offered_q[e] <= 1'b1;
        end
      end
    end

    if (f_past_valid && !i_rst) begin
      // 1. Oracle live agreement.
      p_oracle_live : assert (f_live_q == home.completions.live);

      if (admit_any) begin
        p_free : assert (admit_room);
        for (int s = 0; s < COMPLETIONS; s++) if (f_live_q[s]) assert (demand.q != f_q_q[s]);
      end
      p_releases : assert (home.completions.release_fire == rel_fire);
      p_forwards : assert (home.completions.forwarded == fwd_fire);
      p_takes : assert (home.completions.result_take_slot == res_take);
      p_no_collision : assert (!(|(res_take & fwd_fire)));
      if (home.forward_valid) begin
        p_fill_owner :
        assert (f_live_q[fill_idx] && home.forward_result.tid == 6'(fill_idx) &&
            home.forward_result.q == f_q_q[fill_idx] &&
            home.forward_result.addr == f_addr_q[fill_idx]);
      end
      if (g_valid) begin
        p_grant_owner :
        assert (f_live_q[grant_idx] && f_slot_result_taken_q[grant_idx] &&
            !f_granted_q[grant_idx] &&
            grant_out.tid == 6'(grant_idx) && grant_out.q == f_q_q[grant_idx] &&
            grant_out.addr == f_addr_q[grant_idx]);
      end
      if (i_c_valid && c_ready) begin
        p_done_owner :
        assert (f_live_q[done_idx] && f_granted_q[done_idx] && !f_completed_q[done_idx] &&
            completion.tid == 6'(done_idx) && completion.q == f_q_q[done_idx] &&
            completion.addr == f_addr_q[done_idx]);
      end
      if (u_valid) begin
        p_release_owner :
        assert (f_live_q[release_idx] && f_completed_q[release_idx] &&
            release_out.tid == 6'(release_idx) &&
            release_out.q == f_q_q[release_idx] && release_out.addr == f_addr_q[release_idx]);
      end

      // 2. Dispatch ordering and prefetch no-fill marking.
      if (work_fire) begin
        p_work_owner :
        assert (f_live_q[work_slot] && !f_eng_active_q[work_buf] &&
            !f_slot_result_taken_q[work_slot] && home.work_tid == 6'(work_slot) &&
            home.work.q == f_q_q[work_slot] && home.work.addr == f_addr_q[work_slot] &&
            home.work.opcode == f_opcode_q[work_slot]);
        p_oracle_no_reorder_dispatch : assert (f_must_follow_q[work_slot] == '0);
        if (f_is_pf_q[work_slot] && f_pf_must_nofill_q[work_slot])
          p_oracle_pf_nofill : assert (home.completions.o_work_nofill);
      end

      // 3. Fill-forward ordering.
      for (int s = 0; s < COMPLETIONS; s++) if (fwd_fire[s]) assert (f_must_follow_q[s] == '0);

      // 4. CMO waiter-seat suppression.
      for (int s = 0; s < COMPLETIONS; s++)
      if (f_after_cmo_q[s] && |f_must_follow_q[s]) assert (!home.completions.o_waiting[s]);

      // 5. Arbiterless result acceptance: no drop, double take, or slot collision.
      for (int e = 0; e < 2; e++) begin
        if (home.engine_result[e]) begin
          assert (offered[e].tid == f_eng_tid_q[e] &&
              f_live_q[f_eng_tid_q[e][1:0]] && offered[e].q == f_q_q[f_eng_tid_q[e][1:0]] &&
              offered[e].addr == f_addr_q[f_eng_tid_q[e][1:0]]);
          assert (f_eng_active_q[e] && !f_eng_offered_q[e]);
          if (home.run) assert (home.engine_result_ready[e]);
          assert (!f_slot_result_taken_q[f_eng_tid_q[e][1:0]]);
        end
      end
      if (&home.engine_result) begin
        p_res_simul_distinct_slots : assert (f_eng_tid_q[0] != f_eng_tid_q[1]);
        p_res_simul_both_taken : assert (&home.engine_result_ready);
        p_res_simul_both_bufs : assert (&home.completions.buffer_written);
        p_res_simul_two_slots : assert ($countones(res_take) == 2);
      end
      for (int s = 0; s < COMPLETIONS; s++)
      if (res_take[s] || fwd_fire[s]) assert (!f_slot_result_taken_q[s]);

      // Reachability covers for fast-D and multi-engine result paths.
      c_fast_admit : cover (admit_fast);
      if (FAST_TAG_LAUNCH) c_fast_cancel : cover (home.completions.fast_cancel);
      else c_fast_blocked_not_fast_tag : cover (|home.completions.fast_unsettled);
      c_fast_then_d_same_block :
      cover (admit_d && |home.completions.fast_check_slots &&
          |(home.completions.fast_check_slots & oracle_same_block));
      c_two_engines_offer_same_cycle : cover (&home.engine_result);
      c_fast_getmzero_cancel :
      cover (home.completions.fast_blocked &&
          home.completions.accepted_opcode_q == coherence_pkg::GetMZero);
    end
  end
endmodule
