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

// verilog_syntax: parse-as-module-body

// Standalone one-frame lockstep induction proving gold_vec_int_exec ==
// vec_int_exec (KIND == 5, STREAM_ISSUE == 0) at VLEN = 128, 256, 512.
// Discharges the u_int_exec executor-boundary abstraction in engine*_prove:
// - Drives independent i_rdata on gold vs dut before age 2, proving
//   u_int_exec never samples registered VRF data earlier than two cycles
//   after instruction acceptance.
// - Proves cycle-by-cycle equality of all 10 u_int_exec outputs (o_idle,
//   o_stream_ready, o_final_read, o_finishing, o_sat, o_we every cycle;
//   o_raddr whenever !o_idle; o_waddr/o_wbe/o_wdata whenever o_we) plus
//   the idle-output invariants (o_idle -> !o_stream_ready && !o_final_read &&
//   !o_finishing && !o_sat && !o_we).
// - Discharges u_mask via vec_mask_bit_equiv_v{128,256,512}_prove after
//   asserting exact launch domain (mask_scan || iota || id_op, SEW64,
//   VK_SBF..VK_ID, zero upper bits) and input equality; unmodified identical
//   leaves (u_mul, u_red, u_fixed, u_div) share completed payloads under
//   checked launch input equality.

localparam int IntLanes = VLEN / 64;
localparam int IntLaneBits = $clog2(IntLanes);

// ---------------------------------------------------------------------------
// 1. Leaf & combinational congruence contract wires (connect -nomap in .sby)
// ---------------------------------------------------------------------------
wire int_mul_ret_eq = gold.mul_ovalid && dut.mul_ovalid;
wire int_mask_ret_eq = gold.mask_valid && dut.mask_valid;
wire int_red_ret_eq = gold.red_valid && dut.red_valid;
wire int_fix_ret_eq = gold.fixed_valid && dut.fixed_valid;
wire int_div_ret_eq = gold.div_valid && dut.div_valid;

(* keep *) wire [191:0] int_mul_gold = eng_mul_val;
(* keep *) wire [191:0] int_mul_dut = int_mul_ret_eq ? eng_mul_val : eng_mul_other;
(* keep *) wire [63:0] int_mask_gold = misc_value[63:0];
(* keep *) wire [63:0] int_mask_dut = int_mask_ret_eq ? misc_value[63:0] : div_value[63:0];
(* keep *) wire [63:0] int_red_gold = estimate_value[63:0];
(* keep *) wire [63:0] int_red_dut = int_red_ret_eq ? estimate_value[63:0] : f2i_value[63:0];
(* keep *) wire [64:0] int_fix_gold = i2f_value[64:0];
(* keep *) wire [64:0] int_fix_dut = int_fix_ret_eq ? i2f_value[64:0] : half_value[64:0];
(* keep *) wire [63:0] int_div_gold = fd_value[63:0];
(* keep *) wire [63:0] int_div_dut = int_div_ret_eq ? fd_value[63:0] : eng_div_other;

// Pure combinational congruence wires on identical RTL expressions.
// Each wire is equal on gold/dut ONLY when both are in the active state
// where its inputs are explicitly asserted equal below.
wire int_ml_eq = (gold.state == 5'd29) && (dut.state == 5'd29);
(* keep *) wire [63:0] int_ml_merged_gold = eng_cl_val;
(* keep *) wire [63:0] int_ml_merged_dut = int_ml_eq ? eng_cl_val : eng_cl_other;

wire int_beat_eq = (gold.gm_read_q[1] || gold.red_read_q[1]) &&
                   (dut.gm_read_q[1] || dut.red_read_q[1]);
(* keep *) wire [2:0][63:0] int_beat_gold = eng_beat_val;
(* keep *) wire [2:0][63:0] int_beat_dut = int_beat_eq ? eng_beat_val : eng_beat_other;
(* keep *) wire [127:0] int_wadd_gold = eng_wadd_val;
(* keep *) wire [127:0] int_wadd_dut = int_beat_eq ? eng_wadd_val : eng_wadd_other;
(* keep *) wire [7:0] int_ract_gold = eng_aes_val[55:48];
(* keep *) wire [7:0] int_ract_dut = int_beat_eq ? eng_aes_val[55:48] : eng_aes_other[55:48];

wire int_bbe_eq = gold.gm_valid_q[0] && dut.gm_valid_q[0];
(* keep *) wire [15:0] int_bbe_gold = eng_aes_val[71:56];
(* keep *) wire [15:0] int_bbe_dut = int_bbe_eq ? eng_aes_val[71:56] : eng_aes_other[71:56];

wire int_gmwb_eq = gold.gm_valid_q[6] && dut.gm_valid_q[6];
(* keep *) wire [VLEN-1:0] int_gmwdata_gold = eng_int_wdata;
(* keep *) wire [VLEN-1:0] int_gmwdata_dut = int_gmwb_eq ? eng_int_wdata : eng_int_wdata_other;
(* keep *) wire [VLEN/8-1:0] int_gmwbe_gold = eng_int_wbe;
(* keep *) wire [VLEN/8-1:0] int_gmwbe_dut = int_gmwb_eq ? eng_int_wbe : eng_int_wbe_other;

wire int_abyte_eq = (gold.state inside {5'd8, 5'd13}) && (dut.state inside {5'd8, 5'd13});
(* keep *) wire [15:0] int_abyte_gold = eng_aes_val[15:0];
(* keep *) wire [15:0] int_abyte_dut = int_abyte_eq ? eng_aes_val[15:0] : eng_aes_other[15:0];

wire int_bbyte_eq = (gold.state == 5'd8) && (dut.state == 5'd8);
(* keep *) wire [15:0] int_bbyte_gold = eng_aes_val[31:16];
(* keep *) wire [15:0] int_bbyte_dut = int_bbyte_eq ? eng_aes_val[31:16] : eng_aes_other[31:16];

wire int_dbyte_eq = (gold.state inside {5'd8, 5'd19}) && (dut.state inside {5'd8, 5'd19});
(* keep *) wire [15:0] int_dbyte_gold = eng_aes_val[47:32];
(* keep *) wire [15:0] int_dbyte_dut = int_dbyte_eq ? eng_aes_val[47:32] : eng_aes_other[47:32];

// ---------------------------------------------------------------------------
// 2. Auxiliary ghost trackers (reset-initialized, zero assumptions)
// ---------------------------------------------------------------------------
logic int_stream_seen;

always @(posedge i_clk) begin
  if (i_rst) begin
    int_stream_seen <= 1'b0;
  end else if (gold.accept) begin
    int_stream_seen <= 1'b0;
  end else if ((gold.gm_read_q[1] || gold.red_read_q[1]) && gold.ex_q.first) begin
    int_stream_seen <= 1'b1;
  end
end

// ---------------------------------------------------------------------------
// 3. One-frame lockstep and leaf/boundary assertions
// ---------------------------------------------------------------------------
wire [4:0] ist = gold.state;
wire [6:0] g_mul_v = {
  gold.u_mul.o_valid,
  gold.u_mul.s2_valid,
  gold.u_mul.pv[2],
  gold.u_mul.pv[1],
  gold.u_mul.pv[0],
  gold.u_mul.sa_valid,
  gold.u_mul.s0_valid
};
wire [6:0] d_mul_v = {
  dut.u_mul.o_valid,
  dut.u_mul.s2_valid,
  dut.u_mul.pv[2],
  dut.u_mul.pv[1],
  dut.u_mul.pv[0],
  dut.u_mul.sa_valid,
  dut.u_mul.s0_valid
};
wire [5:0] g_red_v = {
  gold.u_red.o_valid,
  gold.u_red.s3_valid,
  gold.u_red.s2_valid,
  gold.u_red.s1_valid,
  gold.u_red.se_valid,
  gold.u_red.s0_valid
};
wire [5:0] d_red_v = {
  dut.u_red.o_valid,
  dut.u_red.s3_valid,
  dut.u_red.s2_valid,
  dut.u_red.s1_valid,
  dut.u_red.se_valid,
  dut.u_red.s0_valid
};
wire [4:0] g_fix_v = {
  gold.u_fixed.o_valid, gold.u_fixed.v3, gold.u_fixed.v2, gold.u_fixed.v1, gold.u_fixed.v0
};
wire [4:0] d_fix_v = {
  dut.u_fixed.o_valid, dut.u_fixed.v3, dut.u_fixed.v2, dut.u_fixed.v1, dut.u_fixed.v0
};
wire [2:0] g_msk_v = {gold.u_mask.o_valid, gold.u_mask.s1_valid, gold.u_mask.s0_valid};
wire [2:0] d_msk_v = {dut.u_mask.o_valid, dut.u_mask.s1_valid, dut.u_mask.s0_valid};

always_comb begin
  if (seen) begin
    // Age-2 registered VRF sampling invariants (matches engine_prove contract).
    assert (int_age_q <= 2'd2);
    if (ist == 5'd1) assert (int_age_q == 2'd0);
    if (ist == 5'd2) assert (int_age_q == 2'd1);
    if (!gold.o_idle && int_age_q == 2'd0) assert (ist == 5'd1);
    if (!gold.o_idle && int_age_q == 2'd1)
      assert ((ist inside {5'd2, 5'd24, 5'd25, 5'd27, 5'd28}) &&
              !gold.gm_read_q[1] && !gold.red_read_q[1]);
    if (ist != 5'd20) assert (!gold.o_sat && !dut.o_sat);

    assert (ist <= 5'd21 || (ist inside {5'd24, 5'd25, 5'd27, 5'd28, 5'd29}));
    assert ({gold.state, gold.we_q, gold.o_sat, gold.gm_read_q, gold.red_read_q,
             gold.gm_valid_q, gold.red_last_sr_q, gold.final_read_q} ==
            {dut.state, dut.we_q, dut.o_sat, dut.gm_read_q, dut.red_read_q,
             dut.gm_valid_q, dut.red_last_sr_q, dut.final_read_q});
    assert (g_mul_v == d_mul_v);
    assert (g_red_v == d_red_v);
    assert (g_fix_v == d_fix_v);
    assert (g_msk_v == d_msk_v);
    assert ({gold.u_div.busy_q, gold.u_div.o_valid} == {dut.u_div.busy_q, dut.u_div.o_valid});
    if (gold.u_div.busy_q) begin
      assert (gold.u_div.count_q <= 7'd63);
      assert (gold.u_div.count_q == dut.u_div.count_q);
    end

    // Executor boundary output obligations discharged for engine_prove.
    assert ({gold.o_idle, gold.o_stream_ready, gold.o_final_read, gold.o_finishing,
             gold.o_sat, gold.o_we} ==
            {dut.o_idle, dut.o_stream_ready, dut.o_final_read, dut.o_finishing,
             dut.o_sat, dut.o_we});
    if (gold.o_idle)
      assert (!gold.o_stream_ready && !gold.o_final_read && !gold.o_finishing &&
              !gold.o_sat && !gold.o_we);
    if (!gold.o_idle) assert (gold.o_raddr == dut.o_raddr);
    if (gold.we_q) begin
      assert ({gold.waddr_q, gold.wbe_q, gold.wdata_q} == {dut.waddr_q, dut.wbe_q, dut.wdata_q});
    end

    // Stream and leaf occupancy invariants across all u_int_exec states.
    if (!(ist inside {5'd24, 5'd25})) begin
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
    end
    if (!(ist inside {5'd27, 5'd28})) begin
      assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 && g_red_v == 6'd0);
    end
    if (!(ist inside {5'd25, 5'd28})) begin
      if (ist == 5'd0 && gold.we_q)
        assert (gold.final_read_q[7:0] == 8'd0);
        else assert (gold.final_read_q == 9'd0);
    end
    if (ist inside {5'd24, 5'd25}) begin
      assert (g_mul_v == gold.gm_valid_q);
    end else if (ist == 5'd15 && gold.fractional) begin
      assert ($onehot(g_mul_v));
    end else begin
      assert (g_mul_v == 7'd0);
    end
    if (ist == 5'd15 && gold.mask_op_sel)
      assert ($onehot(g_msk_v));
      else assert (g_msk_v == 3'd0);
    if (ist == 5'd18 ||
        (ist == 5'd15 && !gold.simple_op && !gold.mask_op_sel &&
         !gold.reduce_op && !gold.multiply_op && !gold.divide_op))
      assert ($onehot(g_fix_v));
      else assert (g_fix_v == 5'd0);
    if (ist == 5'd15 && gold.divide_op)
      assert (gold.u_div.busy_q ^ gold.u_div.o_valid);
      else assert (!gold.u_div.busy_q && !gold.u_div.o_valid);

    // State-class & datapath lockstep when active.
    if (ist != 5'd0) begin
      assert (gold.insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(gold.insn_q));
      assert (gold.vl_q <= 16'(VLEN) && gold.limit_q <= 16'(VLEN));
      assert ({gold.insn_q, gold.sew_q, gold.lmul_q, gold.rm_q, gold.vl_q, gold.vstart_q,
               gold.idx_q, gold.out_idx_q, gold.limit_q, gold.vlmax_q, gold.scalar_q,
               gold.raddr_q} ==
              {dut.insn_q, dut.sew_q, dut.lmul_q, dut.rm_q, dut.vl_q, dut.vstart_q,
               dut.idx_q, dut.out_idx_q, dut.limit_q, dut.vlmax_q, dut.scalar_q,
               dut.raddr_q});
      if (ist == 5'd1) begin
        assert (!int_stream_seen && gold.rd_first_q && gold.rd_beat_q == 0);
        assert ({gold.rd_first_q, gold.rd_beat_q} == {dut.rd_first_q, dut.rd_beat_q});
      end else begin
        assert ({gold.mask_dest_q, gold.compress_q, gold.dw_q} ==
                {dut.mask_dest_q, dut.compress_q, dut.dw_q});
      end
      if (ist inside {5'd2, 5'd3}) assert (!gold.grp_mul_op && !gold.reduce_op);
      if (ist >= 5'd4 && ist <= 5'd21)
        assert (!gold.grp_mul_op && !gold.reduce_op && !gold.mask_logic);
      if (ist >= 5'd5 && ist <= 5'd20) assert (gold.idx_q < gold.limit_q);
      if (ist inside {5'd24, 5'd25}) begin
        assert (gold.grp_mul_op);
        assert ({gold.rd_beat_q, gold.rd_last_q, gold.rd_first_q} ==
                {dut.rd_beat_q, dut.rd_last_q, dut.rd_first_q});
        if (ist == 5'd25) begin
          assert ($onehot(gold.final_read_q));
          if (gold.final_read_q[0])
            assert (gold.gm_read_q[0]);
            else if (gold.final_read_q[1])
              assert (gold.gm_read_q == 2'b10);
              else begin
                assert (gold.gm_read_q == 2'b00);
                for (int k = 0; k < 7; k++) begin
                  if (gold.final_read_q[k+2]) begin
                    assert (gold.gm_valid_q[k]);
                    for (int j = 0; j < k; j++) assert (!gold.gm_valid_q[j]);
                  end
                end
              end
        end
      end
      if (ist inside {5'd27, 5'd28}) begin
        assert (gold.reduce_op);
        assert ({gold.rd_beat_q, gold.rd_last_q, gold.rd_first_q} ==
                {dut.rd_beat_q, dut.rd_last_q, dut.rd_first_q});
        if (ist == 5'd27) begin
          assert (gold.red_last_sr_q == 6'd0);
          if (gold.red_read_q[0]) assert (!gold.r1_q.last);
          if (gold.red_read_q[1]) assert (!gold.ex_q.last);
        end else begin
          assert ($onehot(gold.final_read_q[7:0]) && !gold.final_read_q[8]);
          if (gold.final_read_q[0]) begin
            assert (gold.red_read_q[0] && gold.r1_q.last);
            if (gold.red_read_q[1]) assert (!gold.ex_q.last);
            assert (gold.red_last_sr_q == 6'd0);
          end else if (gold.final_read_q[1]) begin
            assert (gold.red_read_q == 2'b10 && gold.ex_q.last);
            assert (gold.red_last_sr_q == 6'd0);
          end else begin
            assert (gold.red_read_q == 2'b00);
            for (int k = 0; k < 6; k++) begin
              if (gold.final_read_q[k+2]) begin
                assert (gold.red_last_sr_q == (6'd1 << k));
                assert (g_red_v[k]);
                for (int j = 0; j < k; j++) assert (!g_red_v[j]);
              end
            end
          end
        end
      end
      if (ist inside {5'd2, 5'd3, 5'd29}) begin
        assert ({gold.ml_beat_q, gold.ml_first_beat_q, gold.ml_last_beat_q,
                 gold.ml_last_bit_q, gold.ml_same_src_q} ==
                {dut.ml_beat_q, dut.ml_first_beat_q, dut.ml_last_beat_q,
                 dut.ml_last_bit_q, dut.ml_same_src_q});
      end
      if (ist == 5'd29) begin
        assert (gold.mask_logic);
        assert ({gold.mask0_q, gold.mask1_q, gold.mask2_q, gold.regs_q[2]} ==
                {dut.mask0_q, dut.mask1_q, dut.mask2_q, dut.regs_q[2]});
      end

      // Stream pipeline tags and beat operands.
      if (gold.gm_read_q[0] || gold.red_read_q[0]) assert (gold.r1_q == dut.r1_q);
      if (gold.gm_read_q[1] || gold.red_read_q[1]) begin
        assert (gold.ex_q == dut.ex_q);
        assert (gold.operands == dut.operands);
        assert ((gold.ex_q.first ? gold.i_rdata[3] : gold.mask0_q) ==
                (dut.ex_q.first ? dut.i_rdata[3] : dut.mask0_q));
      end
      if (ist inside {5'd24, 5'd25, 5'd27, 5'd28}) begin
        if (int_stream_seen) begin
          assert (gold.mask0_q == dut.mask0_q && gold.regs_q == dut.regs_q);
        end else begin
          if (gold.gm_read_q[1] || gold.red_read_q[1])
            assert (gold.ex_q.first && gold.ex_q.lane == 0);
            else if (gold.gm_read_q[0] || gold.red_read_q[0])
              assert (gold.r1_q.first && gold.r1_q.lane == 0);
              else if (gold.rd_mul || gold.rd_red)
                assert (gold.rd_first_q && gold.rd_beat_q[IntLaneBits-1:0] == 0);
        end
      end
      if (gold.gm_valid_q[0]) assert (gold.act_q == dut.act_q);
      for (int i = 0; i < 7; i++) begin
        if (gold.gm_valid_q[i]) begin
          assert (gold.gm_tag_q[i] == dut.gm_tag_q[i]);
          assert (gold.wide_addend_q[i] == dut.wide_addend_q[i]);
          if (i >= 1) assert (gold.be_q[i] == dut.be_q[i]);
        end
      end
      for (int i = 0; i < 6; i++) begin
        if (gold.red_last_sr_q[i]) begin
          assert (gold.red_vd_q[i] == dut.red_vd_q[i]);
          assert (gold.red_be_q[i] == dut.red_be_q[i]);
        end
      end

      // Element-by-element datapath lockstep.
      if (ist >= 5'd4 && ist <= 5'd21) begin
        assert ({gold.mask0_q, gold.mask1_q, gold.mask2_q} ==
                {dut.mask0_q, dut.mask1_q, dut.mask2_q});
      end
      if (ist >= 5'd5 && ist <= 5'd14) assert (gold.source_idx_q == dut.source_idx_q);
      if (ist >= 5'd8 && ist <= 5'd20) assert (gold.regs_q == dut.regs_q);
      if (ist inside {5'd8, 5'd13}) assert (gold.aw == dut.aw && gold.bw == dut.bw);
      if (ist >= 5'd9 && ist <= 5'd19) begin
        assert ({gold.a_q, gold.b_q, gold.c_q, gold.active_q, gold.sat_q} ==
                {dut.a_q, dut.b_q, dut.c_q, dut.active_q, dut.sat_q});
      end
      if (ist >= 5'd10 && ist <= 5'd19) begin
        assert ({gold.source_valid_q, gold.insert_q, gold.write_element_q} ==
                {dut.source_valid_q, dut.insert_q, dut.write_element_q});
      end
      if (ist >= 5'd16 && ist <= 5'd19) assert (gold.result_q == dut.result_q);
      if (ist inside {5'd16, 5'd17}) assert (gold.product_q == dut.product_q);
    end

    // Leaf launch pin checks (u_mask discharged by vec_mask_bit_equiv).
    assert (gold.mul_lane_valid == dut.mul_lane_valid);
    if (gold.mul_lane_valid) begin
      assert ({gold.u_mul.i_op, gold.u_mul.i_sew, gold.u_mul.i_x, gold.u_mul.i_y} ==
              {dut.u_mul.i_op, dut.u_mul.i_sew, dut.u_mul.i_x, dut.u_mul.i_y});
      if (gold.gm_read_q[1])
        assert (gold.u_mul.i_z == dut.u_mul.i_z);
        else assert (gold.u_mul.i_op == vec_pkg::VM_MULH);
    end
    assert (gold.u_mask.i_valid == dut.u_mask.i_valid);
    if (gold.u_mask.i_valid) begin
      assert (gold.mask_scan || gold.iota || gold.id_op);
      assert (gold.u_mask.i_op >= vec_pkg::VK_SBF && gold.u_mask.i_op <= vec_pkg::VK_ID);
      assert (gold.u_mask.i_sew == vec_pkg::SEW64);
      assert (gold.u_mask.i_act[63:1] == 0 && gold.u_mask.i_a[63:1] == 0 &&
              gold.u_mask.i_b[63:1] == 0);
      assert ({gold.u_mask.i_first, gold.u_mask.i_op, gold.u_mask.i_a[0], gold.u_mask.i_act[0]} ==
              {dut.u_mask.i_first, dut.u_mask.i_op, dut.u_mask.i_a, dut.u_mask.i_act});
    end
    assert (gold.u_red.i_valid == dut.u_red.i_valid);
    if (gold.u_red.i_valid) begin
      assert ({gold.u_red.i_first, gold.u_red.i_op, gold.u_red.i_sew, gold.u_red.i_word,
               gold.u_red.i_act, gold.u_red.i_init} ==
              {dut.u_red.i_first, dut.u_red.i_op, dut.u_red.i_sew, dut.u_red.i_word,
               dut.u_red.i_act, dut.u_red.i_init});
    end
    assert (gold.u_fixed.i_valid == dut.u_fixed.i_valid);
    if (gold.u_fixed.i_valid) begin
      assert ({gold.u_fixed.i_op, gold.u_fixed.i_sew, gold.u_fixed.i_aw, gold.u_fixed.i_vxrm,
               gold.u_fixed.i_a, gold.u_fixed.i_b, gold.u_fixed.i_carry} ==
              {dut.u_fixed.i_op, dut.u_fixed.i_sew, dut.u_fixed.i_aw, dut.u_fixed.i_vxrm,
               dut.u_fixed.i_a, dut.u_fixed.i_b, dut.u_fixed.i_carry});
      if (gold.u_fixed.i_op == vec_pkg::VX_SMUL)
        assert (gold.u_fixed.i_product == dut.u_fixed.i_product);
    end
    assert (gold.u_div.i_valid == dut.u_div.i_valid);
    if (gold.u_div.i_valid) begin
      assert ({gold.u_div.i_signed, gold.u_div.i_rem, gold.u_div.i_a, gold.u_div.i_b} ==
              {dut.u_div.i_signed, dut.u_div.i_rem, dut.u_div.i_a, dut.u_div.i_b});
    end
  end
end
