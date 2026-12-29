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

// The group sequencer, dependency masks and integer lanes are production RTL.
// The SBY script frees registered VRF read responses in each copy, including
// merge-mask data; scheduling must ignore these arbitrary independent values.
module zvkt_group_formal #(
    parameter int unsigned VLEN = 256,
    parameter int unsigned FP_LANES = (VLEN >= 256) ? 4 : 2,
    // The cover tasks read idle stand-ins for all FP lanes and the ordered-sum
    // adder (zvkt_fp_idle_units.sv); the proofs use the real units and check
    // that the idle FP executor leaves every lane empty.
    parameter bit IDLE_FP_UNITS = 1'b0
) (
    input logic i_clk
);
  (* anyseq *) logic rst, valid, xw_en;
  (* anyseq *) logic [31:0] insn;
  (* anyseq *) logic [2:0] sew, lmul;
  (* anyseq *) logic [15:0] vl, vstart;
  (* anyseq *) logic [1:0][63:0] scalar;
  (* anyseq *) logic [4:0] xr_addr, xw_addr;
  (* anyseq *) logic [VLEN/8-1:0] xw_be;
  (* anyseq *) logic [1:0][VLEN-1:0] xw_data;
  logic [1:0] idle, ready, unsupported;
  logic [1:0][31:0] wr_mask;
  logic started = 1'b0;
  logic clean_stream, active_accept, active_write, e0_different;
  logic multi_seen, seq_raw_seen, raw_mwr, raw_write, mwr_different;
  logic [4:0] raw_pipe;
  logic [2:0] different_pipe;
  logic [3:0] seq_family;
  logic [4:0][3:0] family_pipe;
  logic [3:0] accepted, completed;
  logic [15:0] vlmax;
  assign vlmax = lmul[2] ? (16'(VLEN/8) >> (4'(sew) + (4'd8 - {1'b0,lmul}))) :
      ((16'(VLEN/8) << lmul) >> sew);
  assign active_accept = valid && ready[0] && gen_copy[0].dut.d_ok &&
      !gen_copy[0].dut.d_no_body && vl <= vlmax &&
      !(gen_copy[0].dut.d_op inside {
        vec_pkg::VI_MINU, vec_pkg::VI_MIN, vec_pkg::VI_MAXU, vec_pkg::VI_MAX
      }) &&
      !riscv_pkg::vector_arith_illegal(
      {3'b0, sew, lmul}, insn, VLEN, vl, vstart
  );
  // Compare the selected operands after half selection. Register moves
  // consume port B, while arithmetic consumes vs2 on port A.
  assign e0_different = gen_copy[0].dut.e0_valid_q &&
      (gen_copy[0].dut.e0_op_q == vec_pkg::VI_MV ?
       (!gen_copy[0].dut.e0_use_scalar_q && gen_copy[0].dut.lane_b != gen_copy[1].dut.lane_b) :
       (gen_copy[0].dut.lane_a != gen_copy[1].dut.lane_a));
  assign active_write = gen_copy[0].dut.rf_we[0] && (|gen_copy[0].dut.rf_wbe[0]) &&
      ((gen_copy[0].dut.w_valid_q && !gen_copy[0].dut.w_mask_dest_q && different_pipe[2]) ||
       (gen_copy[0].dut.mwr_pending_q && mwr_different));
  // Follow the stalled sequencer entry through R1, E0, E1, E2 and W. Only
  // its own final write (or compare-mask write) can satisfy the recovery cover.
  assign raw_write = active_write &&
      ((gen_copy[0].dut.w_valid_q && !gen_copy[0].dut.w_mask_dest_q &&
        gen_copy[0].dut.w_last_q && raw_pipe[4]) ||
       (gen_copy[0].dut.mwr_pending_q && raw_mwr));
  always_comb begin
    if (!started) assume (rst);
    if (valid) assume (ready[0]);
  end
  for (genvar c = 0; c < 2; c++) begin : gen_copy
    vec_engine #(
        .VLEN(VLEN),
        .VECTOR_FP_LANES(FP_LANES),
        .SPLIT_ISSUE(1'b1)
    ) dut (
        .i_clk(i_clk),
        .i_rst(rst),
        .i_valid(valid),
        .i_int_valid(1'b0),
        .i_fp_valid(1'b0),
        .i_crypto_valid(1'b0),
        .o_int_stream_ready(),
        .o_int_final_read(),
        .o_int_finishing(),
        .o_crypto_stream_ready(),
        .o_crypto_final_read(),
        .o_idle(idle[c]),
        .o_grp_ready(ready[c]),
        .o_wr_mask(wr_mask[c]),
        .i_insn(insn),
        .i_vsew(sew),
        .i_vlmul(lmul),
        .i_vl(vl),
        .i_vstart(vstart),
        .i_rs1(scalar[c]),
        .o_unsupported(unsupported[c]),
        .i_vxrm(2'b0),
        .o_sat(),
        .i_frm(3'b0),
        .o_flags_valid(),
        .o_flags(),
        .i_xr_addr(xr_addr),
        .o_xr_data(),
        .i_xw_en(xw_en),
        .i_xw_addr(xw_addr),
        .i_xw_data(xw_data[c]),
        .i_xw_be(xw_be)
    );
  end
  // An arbitrary induction frame could hold a queued sum and count
  // a floating-point add while the group owns the engine. No sum
  // can open from reset. Prove its queue stays empty in each copy.
  for (genvar c = 0; c < 2; c++) begin : gen_peer_events
    if (vec_pkg::FpSumUnit) begin : gen_sum_empty
      always_ff @(posedge i_clk) begin
        if (started && !rst) begin
          assert (!gen_copy[c].dut.u_fp_exec.sum_new_q);
          assert (gen_copy[c].dut.u_fp_exec.sum_free);
          assert (gen_copy[c].dut.u_fp_exec.g_sum.u_sum.count_q == 0);
          assert (!gen_copy[c].dut.u_fp_exec.g_sum.u_sum.unordered_q);
          assert (!gen_copy[c].dut.u_fp_exec.g_sum.u_sum.a_valid_q);
          assert (!gen_copy[c].dut.u_fp_exec.g_sum.u_sum.b_valid_q);
          assert (gen_copy[c].dut.u_fp_exec.g_sum.u_sum.in_flight_q == 0);
        end
      end
    end
    always_ff @(posedge i_clk) begin
      if (started && !rst) begin
        assert (!gen_copy[c].dut.u_fp_exec.ordered_launch);
        assert (!gen_copy[c].dut.u_fp_exec.ordered_valid);
        assert (!gen_copy[c].dut.pmu_integer);
        assert (gen_copy[c].dut.o_pmu_beats[5:2] == 0);
      end
    end
  end
  if (!IDLE_FP_UNITS) begin : gen_fp_lanes_empty
    for (genvar c = 0; c < 2; c++) begin : gen_copy_empty
      // An older add in any format could still set the sum's B valid
      // bit. Prove the widening registers and each adder are empty.
      always_ff @(posedge i_clk) begin
        if (started && !rst) assert (gen_copy[c].dut.u_fp_exec.u_ordered_sum.widen_valid_q == 0);
      end
      for (genvar d = 1; d <= 3; d++) begin : gen_adder_empty
        always_ff @(posedge i_clk) begin
          if (started && !rst)
            assert (gen_copy[c].dut.u_fp_exec.u_ordered_sum.g_format[d].u_add.valid_q == 0);
        end
      end
      for (genvar l = 2; l < FP_LANES; l++) begin : gen_lite_empty
        always_ff @(posedge i_clk) begin
          if (started && !rst)
            assert (!gen_copy[c].dut.u_fp_exec.g_lite_lane[l].u_lane.entry_valid_q &&
                    gen_copy[c].dut.u_fp_exec.g_lite_lane[l].u_lane.select_valid_q == 0 &&
                    !gen_copy[c].dut.u_fp_exec.g_lite_lane[l].u_lane.o_valid);
        end
      end
    end
    always_ff @(posedge i_clk) begin
      if (started && !rst) begin
        assert (!gen_copy[0].dut.u_fp_exec.u_lane.entry_valid_q &&
                gen_copy[0].dut.u_fp_exec.u_lane.select_valid_q == 0 &&
                !gen_copy[0].dut.u_fp_exec.u_lane.o_valid &&
                gen_copy[0].dut.u_fp_exec.u_lane.u_div.state == 0 &&
                gen_copy[0].dut.u_fp_exec.u_lane.u_estimate.valid_q == 0 &&
                !gen_copy[0].dut.u_fp_exec.u_lane.u_estimate.o_valid);
        assert (!gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.entry_valid_q &&
                gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.select_valid_q == 0 &&
                !gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.o_valid &&
                gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.u_div.state == 0 &&
                gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.u_estimate.valid_q == 0 &&
                !gen_copy[0].dut.u_fp_exec.g_lane[1].u_lane.u_estimate.o_valid);
        assert (!gen_copy[1].dut.u_fp_exec.u_lane.entry_valid_q &&
                gen_copy[1].dut.u_fp_exec.u_lane.select_valid_q == 0 &&
                !gen_copy[1].dut.u_fp_exec.u_lane.o_valid &&
                gen_copy[1].dut.u_fp_exec.u_lane.u_div.state == 0 &&
                gen_copy[1].dut.u_fp_exec.u_lane.u_estimate.valid_q == 0 &&
                !gen_copy[1].dut.u_fp_exec.u_lane.u_estimate.o_valid);
        assert (!gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.entry_valid_q &&
                gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.select_valid_q == 0 &&
                !gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.o_valid &&
                gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.u_div.state == 0 &&
                gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.u_estimate.valid_q == 0 &&
                !gen_copy[1].dut.u_fp_exec.g_lane[1].u_lane.u_estimate.o_valid);
      end
    end
  end
  // With group-only issue no auxiliary read can enter the response
  // pipelines. Include the in-flight strobes in the idle invariant.
  for (genvar c = 0; c < 2; c++) begin : gen_int_empty
    always_ff @(posedge i_clk) begin
      if (started && !rst) begin
        assert (gen_copy[c].dut.u_int_exec.fx_pipe_q == 0);
        assert (!gen_copy[c].dut.u_int_exec.fx_valid_q);
        assert (gen_copy[c].dut.u_int_exec.gm_read_q == 0);
        assert (gen_copy[c].dut.u_int_exec.red_read_q == 0);
        assert (gen_copy[c].dut.u_int_exec.gm_valid_q == 0);
        assert (gen_copy[c].dut.u_int_exec.red_last_sr_q == 0);
      end
    end
  end
  // VSTART can skip groups. The mask slice for an issued group is
  // still aligned to the number of elements at the lane SEW.
  function automatic logic aligned(input logic [15:0] base, input logic [1:0] sew);
    return (base & ((16'(VLEN / 8) >> sew) - 1'b1)) == 0;
  endfunction

  // A group read in E0 reaches the write slot through E1 and E2.
  // Compare byte enables for the beat whose execution predicate was
  // equal. Unmasked and merge beats never require equal v0 data.
  wire merge_form = insn[6:0] == 7'h57 && insn[31:26] == 6'h17 &&
      insn[14:12] inside {3'd0,3'd3,3'd4};
  logic seq_predicate, r1_predicate, e0_predicate;
  logic [2:0] check_bytes;
  always_ff @(posedge i_clk) begin
    if (valid) seq_predicate <= !insn[25] && !merge_form;
    r1_predicate <= seq_predicate;
    e0_predicate <= r1_predicate;
    if (rst) check_bytes <= '0;
    else
      check_bytes <= {
        check_bytes[1:0],
        !e0_predicate || gen_copy[0].dut.rf_rdata_q[3] == gen_copy[1].dut.rf_rdata_q[3]
      };
  end

  // Proved control-state relation for the sequencer and its live pipeline.
  always_ff @(posedge i_clk) begin
    if (started && !rst) begin
      assert (gen_copy[0].dut.u_int_exec.state == 0);
      assert (gen_copy[0].dut.u_int_exec.we_q == 0);
      assert (gen_copy[0].dut.u_fp_exec.state == 0);
      assert (gen_copy[0].dut.u_fp_exec.o_flags_valid == 0);
      assert (gen_copy[0].dut.u_crypto_exec.state == 0);
      assert (gen_copy[0].dut.mx_idle);
      assert (gen_copy[1].dut.mx_idle);
      assert (gen_copy[1].dut.u_int_exec.state == 0);
      assert (gen_copy[1].dut.u_int_exec.we_q == 0);
      assert (gen_copy[1].dut.u_fp_exec.state == 0);
      assert (gen_copy[1].dut.u_fp_exec.o_flags_valid == 0);
      // The idle FP executor keeps no context, beat or pending write (and, in
      // the block above, no lane element), so its embedded checks and outputs
      // stay quiet.
      assert (gen_copy[0].dut.u_fp_exec.u_contexts.valid_q == 0);
      assert (gen_copy[0].dut.u_fp_exec.tag_count_q == 0);
      assert (!gen_copy[0].dut.u_fp_exec.stream_we_q &&
              !gen_copy[0].dut.u_fp_exec.broadcast_pending_q &&
              !gen_copy[0].dut.u_fp_exec.cmp_q &&
              !gen_copy[0].dut.u_fp_exec.redminmax_q &&
              !gen_copy[0].dut.u_fp_exec.mm_active_q &&
              !gen_copy[0].dut.u_fp_exec.mask_skip_q);
      assert (gen_copy[1].dut.u_fp_exec.u_contexts.valid_q == 0);
      assert (gen_copy[1].dut.u_fp_exec.tag_count_q == 0);
      assert (!gen_copy[1].dut.u_fp_exec.stream_we_q &&
              !gen_copy[1].dut.u_fp_exec.broadcast_pending_q &&
              !gen_copy[1].dut.u_fp_exec.cmp_q &&
              !gen_copy[1].dut.u_fp_exec.redminmax_q &&
              !gen_copy[1].dut.u_fp_exec.mm_active_q &&
              !gen_copy[1].dut.u_fp_exec.mask_skip_q);
      assert (gen_copy[1].dut.u_crypto_exec.state == 0);
      assert (gen_copy[0].dut.seq_valid_q == gen_copy[1].dut.seq_valid_q);
      assert (gen_copy[0].dut.seq_started_q == gen_copy[1].dut.seq_started_q);
      assert (gen_copy[0].dut.r1_valid_q == gen_copy[1].dut.r1_valid_q);
      assert (gen_copy[0].dut.e0_valid_q == gen_copy[1].dut.e0_valid_q);
      assert (gen_copy[0].dut.e1_valid_q == gen_copy[1].dut.e1_valid_q);
      assert (gen_copy[0].dut.e2_valid_q == gen_copy[1].dut.e2_valid_q);
      assert (gen_copy[0].dut.w_valid_q == gen_copy[1].dut.w_valid_q);
      assert (gen_copy[0].dut.mwr_pending_q == gen_copy[1].dut.mwr_pending_q);
      assert (gen_copy[0].dut.pipe_tail_wr_mask_q == gen_copy[1].dut.pipe_tail_wr_mask_q);
      if (gen_copy[0].dut.seq_valid_q) begin
        assert (gen_copy[0].dut.seq_masked_q == seq_predicate);
        assert (gen_copy[0].dut.seq_epr_shift_q == 3'($clog2(
            VLEN / 8
        )) - {1'b0, gen_copy[0].dut.seq_sew_q});
        assert (gen_copy[0].dut.seq_width_q == gen_copy[1].dut.seq_width_q);
        assert (gen_copy[0].dut.seq_on_last_q == gen_copy[1].dut.seq_on_last_q);
        assert (gen_copy[0].dut.seq_ok_q == gen_copy[1].dut.seq_ok_q);
        assert (gen_copy[0].dut.seq_no_body_q == gen_copy[1].dut.seq_no_body_q);
        assert (gen_copy[0].dut.seq_mask_dest_q == gen_copy[1].dut.seq_mask_dest_q);
        assert (gen_copy[0].dut.seq_unary_q == gen_copy[1].dut.seq_unary_q);
        assert (gen_copy[0].dut.seq_use_scalar_q == gen_copy[1].dut.seq_use_scalar_q);
        assert (gen_copy[0].dut.seq_masked_q == gen_copy[1].dut.seq_masked_q);
        assert (gen_copy[0].dut.seq_need_vs2_q == gen_copy[1].dut.seq_need_vs2_q);
        assert (gen_copy[0].dut.seq_need_vs1_q == gen_copy[1].dut.seq_need_vs1_q);
        assert (gen_copy[0].dut.seq_need_v0_q == gen_copy[1].dut.seq_need_v0_q);
        assert (gen_copy[0].dut.seq_op_q == gen_copy[1].dut.seq_op_q);
        assert (gen_copy[0].dut.seq_vd_q == gen_copy[1].dut.seq_vd_q);
        assert (gen_copy[0].dut.r_vs2_addr_q == gen_copy[1].dut.r_vs2_addr_q);
        assert (gen_copy[0].dut.r_vs1_addr_q == gen_copy[1].dut.r_vs1_addr_q);
        assert (gen_copy[0].dut.seq_sew_q == gen_copy[1].dut.seq_sew_q);
        assert (gen_copy[0].dut.seq_epr_shift_q == gen_copy[1].dut.seq_epr_shift_q);
        assert (gen_copy[0].dut.seq_g_q == gen_copy[1].dut.seq_g_q);
        assert (gen_copy[0].dut.seq_last_g_q == gen_copy[1].dut.seq_last_g_q);
        assert (gen_copy[0].dut.seq_vl_q == gen_copy[1].dut.seq_vl_q);
        assert (gen_copy[0].dut.seq_vstart_q == gen_copy[1].dut.seq_vstart_q);
        assert (gen_copy[0].dut.seq_wr_mask_q == gen_copy[1].dut.seq_wr_mask_q);
      end
      if (gen_copy[0].dut.r1_valid_q) begin
        assert (gen_copy[0].dut.r1_masked_q == r1_predicate);
        assert (gen_copy[0].dut.r1_width_q == gen_copy[1].dut.r1_width_q);
        assert (gen_copy[0].dut.r1_high_q == gen_copy[1].dut.r1_high_q);
        assert (gen_copy[0].dut.r1_vl_q == gen_copy[1].dut.r1_vl_q);
        assert (gen_copy[0].dut.r1_vstart_q == gen_copy[1].dut.r1_vstart_q);
        assert (gen_copy[0].dut.r1_sew_q == gen_copy[1].dut.r1_sew_q);
        assert (gen_copy[0].dut.r1_gbase_q == gen_copy[1].dut.r1_gbase_q);
        assert (aligned(gen_copy[0].dut.r1_gbase_q, gen_copy[0].dut.r1_sew_q));
        assert (gen_copy[0].dut.r1_masked_q == gen_copy[1].dut.r1_masked_q);
        assert (gen_copy[0].dut.r1_mask_dest_q == gen_copy[1].dut.r1_mask_dest_q);
        assert (gen_copy[0].dut.r1_last_q == gen_copy[1].dut.r1_last_q);
        assert (gen_copy[0].dut.r1_vd_reg_q == gen_copy[1].dut.r1_vd_reg_q);
      end
      if (gen_copy[0].dut.e0_valid_q) begin
        assert (gen_copy[0].dut.e0_masked_q == e0_predicate);
        assert (gen_copy[0].dut.e0_width_q == gen_copy[1].dut.e0_width_q);
        assert (gen_copy[0].dut.e0_high_q == gen_copy[1].dut.e0_high_q);
        assert (gen_copy[0].dut.e0_vl_q == gen_copy[1].dut.e0_vl_q);
        assert (gen_copy[0].dut.e0_vstart_q == gen_copy[1].dut.e0_vstart_q);
        assert (gen_copy[0].dut.e0_sew_q == gen_copy[1].dut.e0_sew_q);
        assert (gen_copy[0].dut.e0_gbase_q == gen_copy[1].dut.e0_gbase_q);
        assert (aligned(gen_copy[0].dut.e0_gbase_q, gen_copy[0].dut.e0_sew_q));
        assert (gen_copy[0].dut.e0_masked_q == gen_copy[1].dut.e0_masked_q);
        assert (gen_copy[0].dut.e0_mask_dest_q == gen_copy[1].dut.e0_mask_dest_q);
        assert (gen_copy[0].dut.e0_last_q == gen_copy[1].dut.e0_last_q);
        assert (gen_copy[0].dut.e0_vd_reg_q == gen_copy[1].dut.e0_vd_reg_q);
      end
      if (gen_copy[0].dut.e1_valid_q) begin
        assert (gen_copy[0].dut.e1_narrow_q == gen_copy[1].dut.e1_narrow_q);
        assert (gen_copy[0].dut.e1_high_q == gen_copy[1].dut.e1_high_q);
        assert (gen_copy[0].dut.e1_vl_q == gen_copy[1].dut.e1_vl_q);
        assert (gen_copy[0].dut.e1_vstart_q == gen_copy[1].dut.e1_vstart_q);
        assert (gen_copy[0].dut.e1_sew_q == gen_copy[1].dut.e1_sew_q);
        assert (gen_copy[0].dut.e1_gbase_q == gen_copy[1].dut.e1_gbase_q);
        assert (aligned(gen_copy[0].dut.e1_gbase_q, gen_copy[0].dut.e1_sew_q));
        assert (gen_copy[0].dut.e1_masked_q == gen_copy[1].dut.e1_masked_q);
        if (check_bytes[0] && gen_copy[0].dut.e1_masked_q)
          assert (gen_copy[0].dut.e1_gmask_q == gen_copy[1].dut.e1_gmask_q);
        assert (gen_copy[0].dut.e1_mask_dest_q == gen_copy[1].dut.e1_mask_dest_q);
        assert (gen_copy[0].dut.e1_last_q == gen_copy[1].dut.e1_last_q);
        assert (gen_copy[0].dut.e1_vd_reg_q == gen_copy[1].dut.e1_vd_reg_q);
      end
      if (gen_copy[0].dut.e2_valid_q) begin
        assert (gen_copy[0].dut.e2_narrow_q == gen_copy[1].dut.e2_narrow_q);
        assert (gen_copy[0].dut.e2_high_q == gen_copy[1].dut.e2_high_q);
        assert (gen_copy[0].dut.e2_sew_q == gen_copy[1].dut.e2_sew_q);
        if (check_bytes[1]) assert (gen_copy[0].dut.e2_act_q == gen_copy[1].dut.e2_act_q);
        assert (gen_copy[0].dut.e2_mask_dest_q == gen_copy[1].dut.e2_mask_dest_q);
        assert (gen_copy[0].dut.e2_last_q == gen_copy[1].dut.e2_last_q);
        assert (gen_copy[0].dut.e2_vd_reg_q == gen_copy[1].dut.e2_vd_reg_q);
      end
      if (gen_copy[0].dut.w_valid_q) begin
        assert (gen_copy[0].dut.w_mask_dest_q == gen_copy[1].dut.w_mask_dest_q);
        assert (gen_copy[0].dut.w_last_q == gen_copy[1].dut.w_last_q);
        assert (gen_copy[0].dut.w_vd_reg_q == gen_copy[1].dut.w_vd_reg_q);
      end
      if (gen_copy[0].dut.mwr_pending_q)
        assert (gen_copy[0].dut.mwr_vd_q == gen_copy[1].dut.mwr_vd_q);
    end
  end
  // A compare still owns its accumulator through the last W. A new
  // compare may seed it at MWR, which reads the old value on that edge.
  wire seq_cmp = gen_copy[0].dut.seq_valid_q && gen_copy[0].dut.seq_mask_dest_q;
  wire r1_cmp = gen_copy[0].dut.r1_valid_q && gen_copy[0].dut.r1_mask_dest_q;
  wire e0_cmp = gen_copy[0].dut.e0_valid_q && gen_copy[0].dut.e0_mask_dest_q;
  wire e1_cmp = gen_copy[0].dut.e1_valid_q && gen_copy[0].dut.e1_mask_dest_q;
  wire e2_cmp = gen_copy[0].dut.e2_valid_q && gen_copy[0].dut.e2_mask_dest_q;
  wire w_cmp = gen_copy[0].dut.w_valid_q && gen_copy[0].dut.w_mask_dest_q;
  wire mwr = gen_copy[0].dut.mwr_pending_q;
  wire seed = e0_cmp && gen_copy[0].dut.e0_first_q;
  wire final_e2 = e2_cmp && gen_copy[0].dut.e2_last_q;
  wire final_w = w_cmp && gen_copy[0].dut.w_last_q;
  wire [31:0] owner = (final_e2 ? 32'd1 << gen_copy[0].dut.e2_vd_reg_q : 32'd0) |
      (final_w ? 32'd1 << gen_copy[0].dut.w_vd_reg_q : 32'd0) |
      (mwr ? 32'd1 << gen_copy[0].dut.mwr_vd_q : 32'd0);
  wire [31:0] reads =
      (gen_copy[0].dut.seq_need_vs1_q ? 32'd1 << gen_copy[0].dut.r_vs1_addr_q : 32'd0) |
      (gen_copy[0].dut.seq_need_vs2_q ? 32'd1 << gen_copy[0].dut.r_vs2_addr_q : 32'd0) |
      (gen_copy[0].dut.seq_need_v0_q ? 32'd1 : 32'd0) |
      (seq_cmp ? 32'd1 << gen_copy[0].dut.seq_vd_q : 32'd0);

  // Track one arbitrary mask bit. The VRF read value and the lane's
  // comparison are arbitrary. Select a lane bit by subtracting its base.
  // Capture the index at reset so the shadow follows the same bit.
  (* anyseq *) logic [$clog2(VLEN)-1:0] watch_bit;
  logic [$clog2(VLEN)-1:0] pos;
  always_ff @(posedge i_clk) if (rst) pos <= watch_bit;
  logic check_result, bit_value;
  always_ff @(posedge i_clk) begin
    if (rst) check_result <= 1'b0;
    else if (seed) begin
      check_result <= 1'b1;
      bit_value <= gen_copy[0].dut.rf_rdata_q[2][pos];
    end else if (w_cmp && gen_copy[0].dut.w_act_sh_q[pos]) begin
      bit_value <= gen_copy[0].dut.gcmp[pos-gen_copy[0].dut.w_gbase_q];
    end
    if (started && !rst) begin
      if (seq_cmp && gen_copy[0].dut.seq_started_q)
        assert (check_result || (r1_cmp && gen_copy[0].dut.r1_first_q) || seed);
      if (r1_cmp && !gen_copy[0].dut.r1_first_q) assert (check_result || seed);
      if ((e0_cmp && !seed) || e1_cmp || e2_cmp || w_cmp || mwr) p_tracked : assert (check_result);
      if (check_result) p_acc : assert (gen_copy[0].dut.mres_q[pos] == bit_value);
      if (seq_cmp && !gen_copy[0].dut.seq_started_q) assert (!r1_cmp && !e0_cmp);
      if (r1_cmp && gen_copy[0].dut.r1_first_q) assert (!e0_cmp && !e1_cmp && !e2_cmp);
      if (seed) p_seed : assert (!e1_cmp && !e2_cmp && !w_cmp);
      if (r1_cmp && gen_copy[0].dut.r1_last_q) assert (!gen_copy[0].dut.seq_valid_q);
      if (e0_cmp && gen_copy[0].dut.e0_last_q)
        assert (!gen_copy[0].dut.seq_valid_q && !gen_copy[0].dut.r1_valid_q);
      if (e1_cmp && gen_copy[0].dut.e1_last_q)
        assert (!gen_copy[0].dut.seq_valid_q && !gen_copy[0].dut.r1_valid_q &&
                !gen_copy[0].dut.e0_valid_q);
      if (final_e2)
        assert (!gen_copy[0].dut.r1_valid_q && !gen_copy[0].dut.e0_valid_q &&
                !gen_copy[0].dut.e1_valid_q);
      if (final_w)
        assert (!gen_copy[0].dut.e0_valid_q && !gen_copy[0].dut.e1_valid_q &&
                !gen_copy[0].dut.e2_valid_q);
      p_local : assert ((owner & ~gen_copy[0].dut.pipe_tail_wr_mask_q) == 0);
      p_visible : assert ((owner & ~wr_mask[0]) == 0);
      p_reads : assert (!gen_copy[0].dut.seq_issue_fire || !(|(owner & reads)));
      if (seq_cmp || r1_cmp || e0_cmp || e1_cmp || e2_cmp || w_cmp || mwr)
        p_peer : assert (!gen_copy[0].dut.o_no_compare);
      if (mwr) begin
        p_quiet : assert (!gen_copy[0].dut.w_valid_q);
        p_port :
        assert (gen_copy[0].dut.rf_we[0] &&
                         gen_copy[0].dut.rf_waddr[0] == gen_copy[0].dut.mwr_vd_q &&
                         (&gen_copy[0].dut.rf_wbe[0]));
        p_bit : assert (gen_copy[0].dut.rf_wdata[0][pos] == bit_value);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (rst) begin
      clean_stream <= 1'b1;
      multi_seen <= 1'b0;
      seq_raw_seen <= 1'b0;
      raw_pipe <= '0;
      raw_mwr <= 1'b0;
      mwr_different <= 1'b0;
      different_pipe <= '0;
      seq_family <= '0;
      family_pipe <= '0;
      accepted <= '0;
      completed <= '0;
    end else begin
      if (valid && ready[0] && !active_accept) clean_stream <= 1'b0;
      if (active_accept && accepted < 4) accepted <= accepted + 1'b1;
      different_pipe <= {different_pipe[1:0], e0_different};
      // Tag the issuing entry even when a new one replaces it on this edge.
      if (gen_copy[0].dut.seq_accept)
        seq_family <= {
          gen_copy[0].dut.d_whole,
          gen_copy[0].dut.d_waddsub,
          gen_copy[0].dut.d_width.narrow,
          gen_copy[0].dut.d_mixed && gen_copy[0].dut.d_op == vec_pkg::VI_SLL
        };
      family_pipe <= {family_pipe[3:0], gen_copy[0].dut.seq_issue_fire ? seq_family : 4'b0};
      mwr_different <= gen_copy[0].dut.w_valid_q &&
          gen_copy[0].dut.w_mask_dest_q && gen_copy[0].dut.w_last_q && different_pipe[2];
      if (gen_copy[0].dut.seq_started_q && gen_copy[0].dut.seq_issue_fire) multi_seen <= 1'b1;
      // seq_accept may replace an entry on the same edge as its last issue;
      // the pipeline marker below uses the old entry's stall history.
      if (gen_copy[0].dut.seq_accept) seq_raw_seen <= 1'b0;
      else if (gen_copy[0].dut.seq_valid_q && gen_copy[0].dut.seq_ok_q &&
          !gen_copy[0].dut.seq_no_body_q && gen_copy[0].dut.raw_hazard)
        seq_raw_seen <= 1'b1;
      raw_pipe <= {raw_pipe[3:0], gen_copy[0].dut.seq_issue_fire && seq_raw_seen};
      raw_mwr <= gen_copy[0].dut.w_valid_q && gen_copy[0].dut.w_mask_dest_q &&
          gen_copy[0].dut.w_last_q && raw_pipe[4];
      if (active_write && (gen_copy[0].dut.mwr_pending_q || gen_copy[0].dut.w_last_q) &&
          completed < 4)
        completed <= completed + 1'b1;
    end
    if (started && !rst) begin
      assert (idle[0] == idle[1]);
      assert (ready[0] == ready[1]);
      assert (wr_mask[0] == wr_mask[1]);
      assert (unsupported[0] == unsupported[1]);
      assert (gen_copy[0].dut.o_pmu_busy == gen_copy[1].dut.o_pmu_busy);
      assert (gen_copy[0].dut.o_pmu_cmp == gen_copy[1].dut.o_pmu_cmp);
      assert (gen_copy[0].dut.o_pmu_fp_conflict == gen_copy[1].dut.o_pmu_fp_conflict);
      assert (gen_copy[0].dut.o_pmu_raw == gen_copy[1].dut.o_pmu_raw);
      assert (gen_copy[0].dut.o_pmu_iter == gen_copy[1].dut.o_pmu_iter);
      assert (gen_copy[0].dut.o_pmu_concurrent == gen_copy[1].dut.o_pmu_concurrent);
      // A valid group beat contributes to event 1 only when an
      // element is active. Match predicate data only on that beat.
      if (!gen_copy[0].dut.e2_valid_q || check_bytes[1])
        assert (gen_copy[0].dut.o_pmu_beats[1] == gen_copy[1].dut.o_pmu_beats[1]);
      assert (gen_copy[0].dut.rf_we == gen_copy[1].dut.rf_we);
      assert (gen_copy[0].dut.seq_issue_fire == gen_copy[1].dut.seq_issue_fire);
      if (gen_copy[0].dut.seq_issue_fire)
        assert (gen_copy[0].dut.rf_raddr == gen_copy[1].dut.rf_raddr);
      if (gen_copy[0].dut.rf_we[0]) begin
        assert (gen_copy[0].dut.rf_waddr[0] == gen_copy[1].dut.rf_waddr[0]);
        if (check_bytes[2] || gen_copy[0].dut.mwr_pending_q)
          assert (gen_copy[0].dut.rf_wbe[0] == gen_copy[1].dut.rf_wbe[0]);
      end
      if (clean_stream && !unsupported[0] && (!valid || active_accept)) begin
        cover (active_write && !gen_copy[0].dut.mwr_pending_q);
        cover (active_write && gen_copy[0].dut.mwr_pending_q);
        cover (active_accept && e0_different);
        cover (gen_copy[0].dut.seq_valid_q && gen_copy[0].dut.seq_ok_q &&
            !gen_copy[0].dut.seq_no_body_q && gen_copy[0].dut.raw_hazard && !ready[0]);
        cover (gen_copy[0].dut.seq_issue_fire && final_e2);
        cover (gen_copy[0].dut.seq_has_body && final_e2 && (|(owner & reads)));
        cover (mwr && seed && check_result && bit_value != gen_copy[0].dut.rf_rdata_q[2][pos]);
        cover (raw_write);
        for (int k = 0; k < 4; k++)
        cover (active_write && gen_copy[0].dut.w_last_q && family_pipe[4][k]);
        cover (multi_seen && completed != 0 && idle[0]);
        cover (accepted == 4 && completed == 4 && idle[0]);
      end
    end
  end
endmodule
