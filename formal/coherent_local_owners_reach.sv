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

`include "coherence_l1d_home_unit.sv"

// First make the line Modified. Launch a peer DMA read while the first SC
// result is stalled, then issue a second SC with a matching reservation.
// Only CPU offers and the memory responder are scheduled here. Requests,
// accepts and ownership at the coherence boundary come from the real agents.
module coherent_local_owners_reach (
    input logic i_clk
);
  logic started = 0;
  wire  rst = !started;
  always_ff @(posedge i_clk) started <= 1;
`ifdef OWNER_STABLE_BYTE
  // The L1D observer compares the same byte across edges. The raw
  // read_slang model leaves its anyconst index free to change.
  // Give only that observer its intended semantics. No channel, array,
  // reservation, or controller state is constrained here.
  always_ff @(posedge i_clk) begin
    if (started) assume ($stable(dut.hart.f_local_byte));
  end
`endif
  typedef enum logic [2:0] {
    Seed,
    FailSC,
    FailWait,
    Peer,
    PassSC,
    PassWait,
    Done
  } step_t;
  step_t step;
  logic credit, saw_blocked, saw_failure, saw_probe, saw_peer;
  logic [1:0] failed_tag;
  logic [255:0] saved;
  logic tracking;
  wire local_owner = dut.hart.atomic_local_q;
  wire sc_ready = dut.hart.o_sc_ready;
  wire idle = dut.hart_active && credit && sc_ready && !dut.hart.o_pending_store &&
      !dut.hart.o_atomic_live;
  wire seed = step == Seed && idle;
  wire sc = (step == FailSC || step == PassSC) && idle;
  wire [1:0] tag = step == FailSC ? 2'd1 : 2'd2;
  wire grant = dut.dma_g_hit && dut.dma_g_ready;
  wire probe = dut.l1d_p_valid && dut.l1d_p_ready;
  wire result_ready = step != FailWait || dut.l1d_p_valid;
  wire take_result = dut.hart.o_sc_result_valid && result_ready;
  wire commit_sc = dut.hart.atomic_q && dut.hart.atomic_sc_q && dut.hart.atomic_granted_q;
  wire write_sc = commit_sc && dut.hart.sc_committed_q && !dut.hart.atomic_written_q &&
      !dut.hart.atomic_write_q;
  wire issue_peer = step == FailWait && local_owner && dut.dma_phase_q == 0;
  wire reserve = step == PassSC || step == PassWait;

  coherence_l1d_home_formal dut (
      .i_clk,
      .i_rst(rst),
      .i_read_valid(1'b0),
      .i_read_id('0),
      .i_read_kind('0),
      .i_read_size(3'd3),
      .i_read_tag('0),
      .i_address('0),
      .i_read_ready(1'b1),
      .i_write_mask(seed || write_sc ? 8'hff : 8'h00),
      .i_write_data(seed ? 64'h15 : 64'ha6),
      .i_write_atomic(write_sc),
      .i_write_sc(write_sc),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag(dut.hart.atomic_tag_q),
      .i_atomic_protected(1'b1),
      .i_sc_valid(sc),
      .i_sc_address('0),
      .i_sc_size(3'd3),
      .i_sc_tag(tag),
      .i_sc_commit(commit_sc),
      .i_sc_result_ready(result_ready),
      .i_reservation_valid(reserve),
      .i_reservation_addr('0),
      .i_reservation_size(3'd3),
      .i_maint_valid(1'b0),
      .i_maint_line(1'b0),
      .i_maint_address('0),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b0),
      .i_cut_inval_done(1'b1),
      .i_dma_req(issue_peer),
      .i_dma_write(1'b0),
      .i_dma_mask('1),
      .i_dma_data('0),
      .i_dma_sector('0),
      .i_dma_g_ready(1'b1),
      .i_dma_c_valid(1'b1),
      .i_dma_u_ready(1'b1),
      .i_mem_req_ready(1'b1),
      .i_mem_resp_go(1'b1),
      .i_mem_resp_rot('0),
      .i_mem_resp_error(1'b0),
      .i_mem_resp_data('0),
      .i_fatal_stop(1'b0)
  );

  always_ff @(posedge i_clk) begin
    if (rst) begin
      step <= Seed;
      credit <= 0;
      saw_blocked <= 0;
      saw_failure <= 0;
      saw_probe <= 0;
      saw_peer <= 0;
      tracking <= 0;
    end else begin
      credit <= dut.hart.o_store_ready;
      case (step)
        Seed: if (seed) step <= FailSC;
        FailSC:
        if (sc && sc_ready) begin
          failed_tag <= tag;
          step <= FailWait;
        end
        FailWait:
        if (take_result) begin
          saw_failure <= tracking && !dut.hart.o_sc_success && !dut.hart.o_sc_error;
          step <= Peer;
        end
        Peer: if (saw_peer && dut.dma_phase_q == 0) step <= PassSC;
        PassSC: if (sc && sc_ready) step <= PassWait;
        PassWait: if (dut.hart.o_sc_write_done) step <= Done;
        default: ;
      endcase

      if (local_owner) begin
        p_owner_excludes : assert (!probe && !dut.hart.eviction_update && !grant);
        if (dut.l1d_p_valid && step == FailWait) saw_blocked <= 1;
      end
      if (step == FailWait || tracking) begin
        p_failed_tag : assert (dut.hart.atomic_tag_q == failed_tag);
        p_failed_no_install :
        assert (!dut.hart.atomic_write_q && !dut.hart.o_sc_write_done &&
                                      !(dut.hart.array_update_phase && dut.hart.update_ready));
      end
      if (step == FailWait) begin
        if (dut.hart.o_sc_result_valid)
          p_failed_result : assert (!dut.hart.o_sc_success && !dut.hart.o_sc_error);
        if (dut.hart.local_decision && dut.hart.local_hit_q) begin
          p_failed_seed : assert (dut.hart.image_q == 256'h15);
          saved <= dut.hart.image_q;
          tracking <= 1;
        end
      end
      if (tracking) begin
        p_failed_data : assert (dut.hart.image_q == saved && !dut.hart.atomic_written_q);
        p_failed_hold : assert (!dut.hart.atomic_granted_q && !dut.hart.o_sc_write_pending);
        if (!local_owner) tracking <= 0;
      end
      if (step == Peer && probe) saw_probe <= 1;
      if (step == Peer && grant) begin
        p_peer_byte : assert (dut.home_g.data[7:0] == 8'h15);
        saw_peer <= 1;
      end
      c_failed_then_peer_then_success :
      cover (saw_blocked && saw_failure && saw_probe && saw_peer && step == PassWait &&
             dut.hart.o_sc_write_done && dut.hart.atomic_tag_q == 2 &&
             dut.hart.image_q[7:0] == 8'ha6);
    end
  end
endmodule
