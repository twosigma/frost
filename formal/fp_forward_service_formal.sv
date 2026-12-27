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

// Track a surviving fast or FMA offer through the result FIFO, a one-entry
// adapter without grant refill, arbitration at slot 6, and registered CDBs.
// At either tail a surviving offer goes directly into the FIFO. While queued,
// services_q + ahead_q + adapter_pending <= 16. A held word needs at most
// one more opportunity. The witnesses reach 17 on each path. These are
// service opportunities in this model, not a bound on elapsed cycles.
module fp_forward_service_formal (
    input logic clk
);
  localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int Depth = 16;
  localparam int PtrWidth = $clog2(Depth);
  localparam int PipeDepth = riscv_pkg::FpPipeDepth;
  localparam int FastDepth = 2;
  localparam int ServiceLimit = 2 * (Depth + 1) + 2;
  typedef logic [TagWidth-1:0] tag_t;

`ifdef FP_SERVICE_SEQUENCE
  logic launch, launch_fast, choose, full, raw_partial;
  tag_t issue_tag, boundary, head;
  riscv_pkg::fu_complete_t in0, in1, in2, in3, in4, in5, in6, in7;
`else
  (* anyseq *) logic launch, launch_fast, choose, full, raw_partial;
  (* anyseq *) tag_t issue_tag, boundary, head;
  (* anyseq *) riscv_pkg::fu_complete_t in0, in1, in2, in3, in4, in5, in6, in7;
`endif

  wire  partial = raw_partial && !full;

  logic rst_n = 1'b0;
  always_ff @(posedge clk) rst_n <= 1'b1;

  logic fp_pipe_busy, wake, adapter_pending;
  tag_t wake_tag;
  riscv_pkg::fu_complete_t fp_pipe_out, adapter_to_arb;
  riscv_pkg::rs_issue_t issue;
  always_comb begin
    issue = '0;
    issue.valid = launch && !fp_pipe_busy;
    issue.rob_tag = issue_tag;
    issue.op = launch_fast ? riscv_pkg::FSGNJ_D : riscv_pkg::FMADD_D;
  end

  fp_shim #(
      .PIPELINE(1),
      .LAUNCH_SQUASH(1)
  ) u_fp_shim (
      .i_clk(clk),
      .i_rst_n(rst_n),
      .i_rs_issue(issue),
      .o_fu_complete(),
      .o_fu_busy(),
      .o_pipe_complete(fp_pipe_out),
      .i_pipe_accepted(!adapter_pending),
      .o_pipe_busy(fp_pipe_busy),
      .o_fwd_wake_valid(wake),
      .o_fwd_wake_tag(wake_tag),
      .o_fwd_value(),
      .i_flush(full),
      .i_flush_en(partial),
      .i_flush_tag(boundary),
      .i_rob_head_tag(head)
  );

  logic [riscv_pkg::NumFus-1:0] cdb_grant;
  wire pipe_grant = cdb_grant[riscv_pkg::FU_FP_DIV] && !in6.valid;

  fu_cdb_adapter #(
      .ALLOW_GRANT_REFILL(1'b0),
      .REGISTER_OUTPUT(1'b0)
  ) u_fp_pipe_adapter (
      .i_clk(clk),
      .i_rst_n(rst_n),
      .i_fu_result(fp_pipe_out),
      .i_fu_result_younger(1'b0),
      .o_fu_complete(adapter_to_arb),
      .o_held_value(),
      .i_grant(pipe_grant),
      .o_result_pending(adapter_pending),
      .o_result_full(),
      .i_flush(full),
      .i_flush_en(partial),
      .i_flush_tag(boundary),
      .i_rob_head_tag(head)
  );

  riscv_pkg::cdb_broadcast_t cdb_bus_comb, cdb_bus_2_comb;
  cdb_arbiter #(
      .FORMAL_ASSUME_VALUE_SOURCE_CONTRACT(1'b0)
  ) u_cdb_arbiter (
      .i_clk(clk),
      .i_rst_n(rst_n),
      .i_fu_complete_0(in0),
      .i_fu_complete_1(in1),
      .i_fu_complete_2(in2),
      .i_fu_complete_3(in3),
      .i_fu_complete_4(in4),
      .i_fu_complete_5(in5),
      .i_fu_complete_6(in6.valid ? in6 : adapter_to_arb),
      .i_fu_complete_7(in7),
`ifdef LIVE_SERVICE
      .i_alu_value_is_live(in0.valid),
      .i_alu_live_value(in0.value),
      .i_alu_tree_fallback_value('0),
      .i_alu2_value_is_live(in7.valid),
      .i_alu2_live_value(in7.value),
      .i_alu2_tree_fallback_value('0),
`else
      .i_alu_value_is_live(1'b0),
      .i_alu_live_value('0),
      .i_alu_tree_fallback_value(in0.value),
      .i_alu2_value_is_live(1'b0),
      .i_alu2_live_value('0),
      .i_alu2_tree_fallback_value(in7.value),
`endif
      .i_kill(full),
      .o_cdb(cdb_bus_comb),
      .o_cdb_2(cdb_bus_2_comb),
      .o_lane0_tree_fallback_value(),
      .o_lane1_tree_fallback_value(),
      .o_lane0_select_alu_live(),
      .o_lane0_select_alu2_live(),
      .o_lane1_select_alu_live(),
      .o_lane1_select_alu2_live(),
      .o_grant(cdb_grant),
      .o_grant_raw()
  );

  logic cdb_bus_valid_q, cdb_bus_2_valid_q;
  riscv_pkg::cdb_broadcast_t cdb_bus_q, cdb_bus_2_q;
  always_ff @(posedge clk) begin
    if (!rst_n) begin
      cdb_bus_valid_q   <= 1'b0;
      cdb_bus_2_valid_q <= 1'b0;
      cdb_bus_q         <= '0;
      cdb_bus_2_q       <= '0;
    end else begin
      cdb_bus_valid_q   <= cdb_bus_comb.valid;
      cdb_bus_2_valid_q <= cdb_bus_2_comb.valid;
      cdb_bus_q         <= cdb_bus_comb;
      cdb_bus_2_q       <= cdb_bus_2_comb;
    end
  end

  function automatic logic killed(input tag_t tag);
    killed = full || (partial && tag_t'(tag - head) > tag_t'(boundary - head));
  endfunction

  // Exact slot-6 service opportunity predicate from tomasulo_wrapper.sv.
  wire service = !in6.valid && $onehot0({in1.valid, in3.valid, in0.valid, in7.valid, in2.valid});

  logic tail_q, tail_fast_q, queued_q, held_q, bcast_q;
  tag_t tag_q;
  logic [PtrWidth-1:0] slot_q;
  logic [$clog2(Depth):0] ahead_q;
  logic [$clog2(ServiceLimit+1)-1:0] services_q;

`ifdef FP_SERVICE_SEQUENCE
  // Select one homogeneous stream at reset. Both pipelines can fill
  // the adapter and FIFO without a collision or any skid entries.
  (* anyseq *)logic use_fast;
  logic fast_q;
  always_ff @(posedge clk) if (!rst_n) fast_q <= use_fast;

  // Fill the adapter and all sixteen FIFO positions. Give the arbiter
  // sixteen consecutive opportunities, then make it hold the last FP word
  // for one cycle. Supply a distinct live ALU result on the final service.
  logic [5:0] cycle = '0;
  always_ff @(posedge clk) cycle <= cycle + 1'b1;
  always_comb begin
    full = 1'b0;
    raw_partial = 1'b0;
    boundary = '0;
    head = '0;
    launch = rst_n && cycle <= Depth + 1;
    launch_fast = fast_q;
    issue_tag = tag_t'(cycle);
    choose = wake_tag == tag_t'(Depth + 1);
    in0 = '0;
    in1 = '0;
    in2 = '0;
    in3 = '0;
    in4 = '0;
    in5 = '0;
    in6 = '0;
    in7 = '0;
    in1.tag = tag_t'(Depth + 2);
    in3.tag = tag_t'(Depth + 3);
    in1.valid = rst_n && !held_q && !(queued_q && services_q < Depth);
    in3.valid = in1.valid;
    in0.valid = held_q;
    in0.value = 64'h0123_4567_89ab_cdef;
  end
`endif

`ifdef LIVE_SERVICE
  // Sample the selected FIFO input before the RAM write. Retain the word
  // through any wait in the FIFO or adapter, independent of the read mux.
  logic [riscv_pkg::FLEN-1:0] word_q;
  always_ff @(posedge clk) begin
    if (tail_q) word_q <= u_fp_shim.g_pipe.fifo_wr_data[riscv_pkg::FLEN-1:0];
  end
`endif

  wire active = tail_q || queued_q || held_q || bcast_q;
  wire pick = choose && wake && !killed(wake_tag) && !active;
  wire bus0 = cdb_bus_valid_q && (cdb_bus_q.fu_type == riscv_pkg::FU_FP_DIV) &&
      (cdb_bus_q.tag == tag_q);
  wire bus1 = cdb_bus_2_valid_q && (cdb_bus_2_q.fu_type == riscv_pkg::FU_FP_DIV) &&
      (cdb_bus_2_q.tag == tag_q);

  always_ff @(posedge clk) begin
    if (!rst_n) begin
      tail_q      <= 1'b0;
      tail_fast_q <= 1'b0;
      queued_q    <= 1'b0;
      held_q      <= 1'b0;
      bcast_q     <= 1'b0;
      services_q  <= '0;
    end else if (active && (killed(tag_q) || bcast_q)) begin
      tail_q      <= 1'b0;
      tail_fast_q <= 1'b0;
      queued_q    <= 1'b0;
      held_q      <= 1'b0;
      bcast_q     <= 1'b0;
      services_q  <= '0;
    end else if (!active) begin
      tail_q <= pick;
      if (pick) begin
        tag_q       <= wake_tag;
        tail_fast_q <= u_fp_shim.g_pipe.fast_offer;
      end
      services_q <= '0;
    end else begin
      if (service) services_q <= services_q + 1'b1;
      if (tail_q) begin
        tail_q   <= 1'b0;
        queued_q <= 1'b1;
        slot_q   <= u_fp_shim.g_pipe.fifo_wr_ptr;
        ahead_q  <= u_fp_shim.g_pipe.fifo_count - u_fp_shim.g_pipe.fifo_pop;
      end else if (queued_q && u_fp_shim.g_pipe.fifo_pop) begin
        if (ahead_q == '0) begin
          queued_q <= 1'b0;
          if (pipe_grant) bcast_q <= 1'b1;
          else held_q <= 1'b1;
        end else begin
          ahead_q <= ahead_q - 1'b1;
        end
      end else if (held_q && pipe_grant) begin
        held_q  <= 1'b0;
        bcast_q <= 1'b1;
      end
    end
  end

  wire [PtrWidth-1:0] distance = slot_q - u_fp_shim.g_pipe.fifo_rd_ptr;
  wire [6:0] occupancy = 7'(u_fp_shim.g_pipe.fifo_count) + 7'(u_fp_shim.g_pipe.fast_skid_count) +
      7'($countones(
      u_fp_shim.g_pipe.trk_valid
  )) + 7'($countones(
      u_fp_shim.g_pipe.fast_trk_valid
  ));

  always @(posedge clk)
    if (rst_n) begin

`ifdef LIVE_SERVICE
      if (queued_q)
        p_fifo_word :
        assert (u_fp_shim.g_pipe.u_fifo_payload.ram[slot_q][riscv_pkg::FLEN-1:0] == word_q);
      if (held_q) p_held_word : assert (u_fp_pipe_adapter.held_result.value == word_q);
      if (bcast_q)
        p_bcast_word :
        assert ((bus0 && cdb_bus_q.value == word_q) || (bus1 && cdb_bus_2_q.value == word_q));
      c_fma_pair :
      cover (bcast_q && !tail_fast_q && !killed(
          tag_q
      ) && services_q == Depth + 1 && $past(
          held_q && service && in0.valid && in0.tag != tag_q && in0.value != adapter_to_arb.value
      ));
      c_fast_pair :
      cover (bcast_q && tail_fast_q && !killed(
          tag_q
      ) && services_q == Depth + 1 && $past(
          held_q && service && in0.valid && in0.tag != tag_q && in0.value != adapter_to_arb.value
      ));
      c_live_last :
      cover (held_q && !killed(
          tag_q
      ) && services_q == 16 && service && in0.valid && in0.tag != tag_q &&
          in0.value != adapter_to_arb.value);
      if (held_q && !killed(tag_q) && services_q == 16 && service && in0.valid)
        p_final_grant : assert (pipe_grant);
      if (bcast_q && services_q == 17 && $past(held_q && service && in0.valid))
        p_final_words :
        assert (bus1 && cdb_bus_2_q.value == word_q && cdb_bus_2_q.value == $past(
            adapter_to_arb.value
        ) && cdb_bus_valid_q && cdb_bus_q.tag == $past(
            in0.tag
        ) && cdb_bus_q.value == $past(
            in0.value
        ));
`endif
      p_credit : assert (occupancy <= Depth && fp_pipe_busy == (occupancy == Depth));
      p_pointers :
      assert (u_fp_shim.g_pipe.fifo_wr_ptr - u_fp_shim.g_pipe.fifo_rd_ptr ==
              PtrWidth'(u_fp_shim.g_pipe.fifo_count));
      p_phase_onehot : assert ($onehot0({tail_q, queued_q, held_q, bcast_q}));
      if (tail_q) begin
        if (!tail_fast_q)
          p_tail_progress :
          assert (u_fp_shim.g_pipe.fma_tail_live && u_fp_shim.g_pipe.fifo_push &&
                  !u_fp_shim.g_pipe.fwd_from_fast_q &&
                  u_fp_shim.g_pipe.trk_tag[PipeDepth-1] == tag_q &&
                  !u_fp_shim.g_pipe.trk_flushed[PipeDepth-1]);
        if (tail_fast_q)
          p_fast_tail_progress :
          assert (u_fp_shim.g_pipe.fast_tail_live && u_fp_shim.g_pipe.fast_direct_push &&
                  u_fp_shim.g_pipe.fifo_push && u_fp_shim.g_pipe.fwd_from_fast_q &&
                  !u_fp_shim.g_pipe.fma_tail_live && !u_fp_shim.g_pipe.fast_skid_nonempty &&
                  u_fp_shim.g_pipe.fast_trk_tag[FastDepth-1] == tag_q &&
                  !u_fp_shim.g_pipe.fast_trk_flushed[FastDepth-1]);
        p_tail_services : assert (services_q == '0);
      end
      if (queued_q) begin
        p_fifo_position : assert (ahead_q < u_fp_shim.g_pipe.fifo_count && distance == ahead_q);
        p_fifo_owned :
        assert (u_fp_shim.g_pipe.fifo_tag[slot_q] == tag_q &&
                !u_fp_shim.g_pipe.fifo_flushed[slot_q]);
        p_queued_service_budget :
        assert (int'(services_q) + int'(ahead_q) + int'(adapter_pending) <= Depth);
      end
      if (held_q) begin
        p_held_owned : assert (adapter_pending && (u_fp_pipe_adapter.held_result.tag == tag_q));
        p_held_service_budget : assert (int'(services_q) <= Depth);
      end
      if (bcast_q) begin
        p_bcast_delivers : assert (bus0 || bus1);
        p_bcast_service_budget : assert (int'(services_q) <= Depth + 1);
      end
      if (active && !killed(tag_q)) begin
        p_forward_service : assert (int'(services_q) < ServiceLimit);
      end
      c_service_full_fifo_enter :
      cover (queued_q && !killed(tag_q) && (ahead_q == 5'd15) && adapter_pending);
      c_service_held_deliver :
      cover (held_q && !killed(tag_q) && pipe_grant && (services_q == 6'd16));
      c_service_max_bcast :
      cover (bcast_q && !killed(tag_q) && (bus0 || bus1) && (services_q == 6'd17));
    end
endmodule
