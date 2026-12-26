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

// Standalone one-frame inductive equivalence proving gold_vec_int_exec vs
// vec_int_exec (KIND == 5, STREAM_ISSUE == 0) at VLEN = 128, 256, 512.
// Discharges the u_int_exec executor-boundary abstraction in engine*_prove:
// - Drives independent i_rdata on gold vs dut before age 2, proving
//   u_int_exec never samples registered VRF data earlier than two cycles
//   after instruction acceptance (for both non-reductions and reductions).
// - For all non-reduction integer operations (and empty reductions), proves
//   exact cycle-by-cycle equality of all 10 u_int_exec outputs (o_idle,
//   o_stream_ready, o_final_read, o_finishing, o_sat, o_we every cycle;
//   o_raddr whenever !o_idle; o_waddr/o_wbe/o_wdata whenever o_we) plus
//   idle-output invariants.
// - For nonempty integer reductions (where dut intentionally uses 128/256-bit
//   wide beats and SEW-aware early exit), proves transactional equivalence at
//   gold's and dut's respective return times (dut completes <= gold, single
//   writeback with matching o_waddr/o_wbe/o_wdata, o_sat==0, legal o_raddr,
//   exact active-element bitmask over [vstart, vl) & v0, idle-output
//   invariants) AND proves stage-by-stage inductive arithmetic equivalence of
//   dut.u_red (LANES=2 at VLEN 128; LANES=4 at VLEN 256/512) against an
//   independent RVV 1.0 reference across all 10 reduction ops and 4 SEWs.
// - Discharges u_mask via vec_mask_bit_equiv_v{128,256,512}_prove after
//   asserting exact launch domain and input equality; unmodified identical
//   leaves (u_mul, u_fixed, u_div) share completed payloads under checked
//   launch input equality.

localparam int IntLanes = VLEN / 64;
localparam int IntLaneBits = $clog2(IntLanes);
localparam int IntRedLanes = (IntLanes >= 4) ? 4 : IntLanes;
localparam int IntRedActW = 8 * IntRedLanes;
localparam int IntRedShiftBase = (IntRedLanes == 4) ? 5 : 4;
localparam int IntRedRegShift = (VLEN == 512) ? 1 : 0;
localparam int IntMaskBits = $clog2(VLEN);

// ---------------------------------------------------------------------------
// 0. Independent RVV 1.0 reduction reference functions (no shared RTL helpers)
// ---------------------------------------------------------------------------
function automatic logic ref_red_signed(input vec_pkg::red_op_e op);
  ref_red_signed = (op == vec_pkg::VR_MIN || op == vec_pkg::VR_MAX || op == vec_pkg::VR_WSUM);
endfunction

function automatic logic [63:0] ref_red_comb64(input vec_pkg::red_op_e op, input logic a_act,
                                               input logic [63:0] a, input logic b_act,
                                               input logic [63:0] b);
  if (!a_act) ref_red_comb64 = b;
  else if (!b_act) ref_red_comb64 = a;
  else begin
    case (op)
      vec_pkg::VR_AND:  ref_red_comb64 = a & b;
      vec_pkg::VR_OR:   ref_red_comb64 = a | b;
      vec_pkg::VR_XOR:  ref_red_comb64 = a ^ b;
      vec_pkg::VR_MINU: ref_red_comb64 = (a < b) ? a : b;
      vec_pkg::VR_MIN:  ref_red_comb64 = ($signed(a) < $signed(b)) ? a : b;
      vec_pkg::VR_MAXU: ref_red_comb64 = (a > b) ? a : b;
      vec_pkg::VR_MAX:  ref_red_comb64 = ($signed(a) > $signed(b)) ? a : b;
      default:          ref_red_comb64 = a + b;
    endcase
  end
endfunction

function automatic logic [63:0] ref_red_ext_elem(input logic [63:0] w, input vec_pkg::sew_e sew,
                                                 input logic sgn);
  case (sew)
    vec_pkg::SEW8:  ref_red_ext_elem = sgn ? 64'($signed(w[7:0])) : 64'(w[7:0]);
    vec_pkg::SEW16: ref_red_ext_elem = sgn ? 64'($signed(w[15:0])) : 64'(w[15:0]);
    vec_pkg::SEW32: ref_red_ext_elem = sgn ? 64'($signed(w[31:0])) : 64'(w[31:0]);
    default:        ref_red_ext_elem = w;
  endcase
endfunction

function automatic logic [63:0] ref_red_ext_init(
    input logic [63:0] init_w, input vec_pkg::red_op_e op, input vec_pkg::sew_e sew);
  vec_pkg::sew_e w;
  w = (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM) ?
      ((sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1)) : sew;
  ref_red_ext_init = ref_red_ext_elem(init_w, w, ref_red_signed(op));
endfunction

function automatic logic [63:0] ref_red_cut64(input logic [63:0] acc, input vec_pkg::red_op_e op,
                                              input vec_pkg::sew_e sew);
  vec_pkg::sew_e w;
  w = (op == vec_pkg::VR_WSUMU || op == vec_pkg::VR_WSUM) ?
      ((sew == vec_pkg::SEW64) ? vec_pkg::SEW64 : vec_pkg::sew_e'(sew + 2'd1)) : sew;
  case (w)
    vec_pkg::SEW8:  ref_red_cut64 = 64'(acc[7:0]);
    vec_pkg::SEW16: ref_red_cut64 = 64'(acc[15:0]);
    vec_pkg::SEW32: ref_red_cut64 = 64'(acc[31:0]);
    default:        ref_red_cut64 = acc;
  endcase
endfunction

function automatic logic [9:0] ref_red_comb10(input vec_pkg::red_op_e op, input logic a_act,
                                              input logic [9:0] a, input logic b_act,
                                              input logic [9:0] b);
  if (!a_act) ref_red_comb10 = b;
  else if (!b_act) ref_red_comb10 = a;
  else begin
    case (op)
      vec_pkg::VR_AND:  ref_red_comb10 = a & b;
      vec_pkg::VR_OR:   ref_red_comb10 = a | b;
      vec_pkg::VR_XOR:  ref_red_comb10 = a ^ b;
      vec_pkg::VR_MINU: ref_red_comb10 = (a < b) ? a : b;
      vec_pkg::VR_MIN:  ref_red_comb10 = ($signed(a) < $signed(b)) ? a : b;
      vec_pkg::VR_MAXU: ref_red_comb10 = (a > b) ? a : b;
      vec_pkg::VR_MAX:  ref_red_comb10 = ($signed(a) > $signed(b)) ? a : b;
      default:          ref_red_comb10 = a + b;
    endcase
  end
endfunction

function automatic logic [63:0] ref_l4_s0_elem(input vec_pkg::red_op_e op, input vec_pkg::sew_e sew,
                                               input logic [255:0] word, input logic [31:0] act,
                                               input int k);
  logic sgn;
  logic [9:0] p10;
  sgn = ref_red_signed(op);
  p10 = 10'd0;
  case (sew)
    vec_pkg::SEW8: begin
      p10 = ref_red_comb10(
          op,
          act[2*k],
          sgn ? 10'($signed(
              word[16*k+:8]
          )) : 10'(word[16*k+:8]),
          act[2*k+1],
          sgn ? 10'($signed(
              word[16*k+8+:8])) : 10'(word[16*k+8+:8])
      );
      ref_l4_s0_elem = sgn ? 64'($signed(p10)) : 64'(p10);
    end
    vec_pkg::SEW16: begin
      ref_l4_s0_elem = ref_red_ext_elem({48'd0, word[16*k+:16]}, vec_pkg::SEW16, sgn);
    end
    vec_pkg::SEW32: begin
      ref_l4_s0_elem = (k < 8) ? ref_red_ext_elem({32'd0, word[32*k+:32]}, vec_pkg::SEW32, sgn) :
          64'd0;
    end
    default: begin
      ref_l4_s0_elem = (k < 4) ? word[64*k+:64] : 64'd0;
    end
  endcase
endfunction

function automatic logic [2:0] ref_red_stages(input logic [1:0] sew);
  if (IntRedLanes == 2) begin
    case (sew)
      2'd3:    ref_red_stages = 3'd3;
      2'd2:    ref_red_stages = 3'd4;
      2'd1:    ref_red_stages = 3'd5;
      default: ref_red_stages = 3'd6;
    endcase
  end else begin
    case (sew)
      2'd3:    ref_red_stages = 3'd4;
      2'd2:    ref_red_stages = 3'd5;
      default: ref_red_stages = 3'd6;
    endcase
  end
endfunction

// ---------------------------------------------------------------------------
// 1. Auxiliary ghost trackers (reset-initialized, zero assumptions)
// ---------------------------------------------------------------------------
logic int_stream_seen;
logic red_txn_q;
logic [31:0] red_insn_q;
logic [1:0] red_sew_q;
logic [2:0] red_lmul_q;
logic [15:0] red_vl_q, red_vstart_q;
logic [4:0] red_vd_exp_q, red_vs1_exp_q, red_vs2_exp_q;
logic [Bytes-1:0] red_be_exp_q;
logic red_wide_exp_q;
vec_pkg::red_op_e red_op_exp_q;
logic [63:0] red_txn_val_q;
logic red_dut_wrote_q;
logic [4:0] red_dut_waddr_q;
logic [Bytes-1:0] red_dut_wbe_q;
logic [63:0] red_dut_wdata_q;
logic [6:0] red_r1_beat_q, red_ex_beat_q;

wire red_pre_launch = (gold.state == 5'd1) && gold.reduce_op && gold.body;
wire red_mode = red_pre_launch || red_txn_q;

always @(posedge i_clk) begin
  if (i_rst) begin
    int_stream_seen <= 1'b0;
    red_txn_q <= 1'b0;
    red_insn_q <= 32'd0;
    red_sew_q <= 2'd0;
    red_lmul_q <= 3'd0;
    red_vl_q <= 16'd0;
    red_vstart_q <= 16'd0;
    red_vd_exp_q <= 5'd0;
    red_vs1_exp_q <= 5'd0;
    red_vs2_exp_q <= 5'd0;
    red_be_exp_q <= '0;
    red_wide_exp_q <= 1'b0;
    red_op_exp_q <= vec_pkg::VR_SUM;
    red_txn_val_q <= 64'd0;
    red_dut_wrote_q <= 1'b0;
    red_dut_waddr_q <= 5'd0;
    red_dut_wbe_q <= '0;
    red_dut_wdata_q <= '0;
    red_r1_beat_q <= 7'd0;
    red_ex_beat_q <= 7'd0;
  end else begin
    if (gold.accept) begin
      int_stream_seen <= 1'b0;
    end else if (gold.gm_read_q[1] && gold.ex_q.first) begin
      int_stream_seen <= 1'b1;
    end

    red_r1_beat_q <= dut.rd_beat_q;
    red_ex_beat_q <= red_r1_beat_q;

    if (red_pre_launch) begin
      red_txn_q <= 1'b1;
      red_insn_q <= gold.insn_q;
      red_sew_q <= gold.sew_q;
      red_lmul_q <= gold.lmul_q;
      red_vl_q <= gold.vl_q;
      red_vstart_q <= gold.vstart_q;
      red_vd_exp_q <= gold.raddr_q[2];
      red_vs1_exp_q <= gold.raddr_q[1];
      red_vs2_exp_q <= gold.raddr_q[0];
      red_be_exp_q <= Bytes'((8'd1 << (4'd1 << (gold.sew_q + 2'(gold.wide_reduce)))) - 8'd1);
      red_wide_exp_q <= gold.wide_reduce;
      red_op_exp_q <= gold.rd.red_op;
      red_txn_val_q <= eng_cl_val;
      red_dut_wrote_q <= 1'b0;
      red_dut_waddr_q <= 5'd0;
      red_dut_wbe_q <= '0;
      red_dut_wdata_q <= '0;
    end else if (red_txn_q) begin
      if (dut.we_q) begin
        red_dut_wrote_q <= 1'b1;
        red_dut_waddr_q <= dut.waddr_q;
        red_dut_wbe_q   <= dut.wbe_q;
        red_dut_wdata_q <= dut.wdata_q[63:0];
      end
      if (gold.state == 5'd0 && gold.we_q) begin
        red_txn_q <= 1'b0;
        red_dut_wrote_q <= 1'b0;
      end
    end
  end
end

// ---------------------------------------------------------------------------
// 2. Leaf & combinational congruence contract wires (connect -nomap in .sby)
// ---------------------------------------------------------------------------
wire int_mul_ret_eq = gold.mul_ovalid && dut.mul_ovalid;
wire int_mask_ret_eq = gold.mask_valid && dut.mask_valid;
wire int_fix_ret_eq = gold.fixed_valid && dut.fixed_valid;
wire int_div_ret_eq = gold.div_valid && dut.div_valid;

(* keep *) wire [191:0] int_mul_gold = eng_mul_val;
(* keep *) wire [191:0] int_mul_dut = int_mul_ret_eq ? eng_mul_val : eng_mul_other;
(* keep *) wire [63:0] int_mask_gold = misc_value[63:0];
(* keep *) wire [63:0] int_mask_dut = int_mask_ret_eq ? misc_value[63:0] : div_value[63:0];
// Share red_txn_val_q ONLY on gold's and dut's respective final reduction
// return edges during an active reduction transaction; otherwise independent.
// The concrete dut.u_red datapath (se -> s1 -> s2 -> s3 -> s4 -> acc_cut) is
// simultaneously proved stage-by-stage against the RVV 1.0 reference below.
(* keep *)
wire [63:0] int_red_gold =
    (red_txn_q && gold.red_valid && gold.red_last_sr_q[5]) ? red_txn_val_q : estimate_value[63:0];
(* keep *) wire [63:0] int_red_dut =
    (red_txn_q && dut.red_valid && dut.red_last_sr_q[0]) ? red_txn_val_q : f2i_value[63:0];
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

// Multiply stream beat extraction and 8-bit product activity cut (gold.red_act_in
// vs dut.mul_act_in). dut.red_act_in (16/32-bit) remains completely concrete.
wire int_mul_beat_eq = gold.gm_read_q[1] && dut.gm_read_q[1];
(* keep *) wire [2:0][63:0] int_beat_gold = eng_beat_val;
(* keep *) wire [2:0][63:0] int_beat_dut = int_mul_beat_eq ? eng_beat_val : eng_beat_other;
(* keep *) wire [127:0] int_wadd_gold = eng_wadd_val;
(* keep *) wire [127:0] int_wadd_dut = int_mul_beat_eq ? eng_wadd_val : eng_wadd_other;
(* keep *) wire [7:0] int_ract_gold = eng_aes_val[55:48];
(* keep *) wire [7:0] int_ract_dut = int_mul_beat_eq ? eng_aes_val[55:48] : eng_aes_other[55:48];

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
// 3. Leaf pipeline valid vectors (generate-scoped for u_red)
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
  gold.u_red.gen_l1.s3_valid,
  gold.u_red.gen_l1.s2_valid,
  gold.u_red.gen_l1.s1_valid,
  gold.u_red.gen_l1.se_valid,
  gold.u_red.gen_l1.s0_valid
};
logic [5:0] d_red_v;
if (IntRedLanes == 2) begin : g_dred_v2
  assign d_red_v = {
    dut.u_red.o_valid,
    dut.u_red.gen_l2.s4_valid,
    dut.u_red.gen_l2.s3_valid,
    dut.u_red.gen_l2.s2_valid,
    dut.u_red.gen_l2.s1_valid,
    dut.u_red.gen_l2.se_valid
  };
end else begin : g_dred_v4
  assign d_red_v = {
    dut.u_red.o_valid,
    dut.u_red.gen_l4.s4_valid,
    dut.u_red.gen_l4.s3_valid,
    dut.u_red.gen_l4.s2_valid,
    dut.u_red.gen_l4.s1_valid,
    dut.u_red.gen_l4.se_valid
  };
end
wire [4:0] g_fix_v = {
  gold.u_fixed.o_valid, gold.u_fixed.v3, gold.u_fixed.v2, gold.u_fixed.v1, gold.u_fixed.v0
};
wire [4:0] d_fix_v = {
  dut.u_fixed.o_valid, dut.u_fixed.v3, dut.u_fixed.v2, dut.u_fixed.v1, dut.u_fixed.v0
};
wire [2:0] g_msk_v = {gold.u_mask.o_valid, gold.u_mask.s1_valid, gold.u_mask.s0_valid};
wire [2:0] d_msk_v = {dut.u_mask.o_valid, dut.u_mask.s1_valid, dut.u_mask.s0_valid};

// Exact remaining cycles until final_read_q shifts out to 0 during red_txn_q.
logic [7:0] g_red_rem_end, d_red_rem_end;
always_comb begin
  g_red_rem_end = 8'd0;
  if (gold.state == 5'd27) begin
    g_red_rem_end = 8'(gold.rd_last_q - gold.rd_beat_q) + 8'd10;
  end else begin
    for (int k = 0; k < 9; k++) begin
      if (gold.final_read_q[k]) g_red_rem_end = 8'(9 - k);
    end
  end

  d_red_rem_end = 8'd0;
  if (dut.state == 5'd27) begin
    d_red_rem_end = 8'(dut.rd_last_q - dut.rd_beat_q) + 8'd10;
  end else begin
    for (int k = 0; k < 9; k++) begin
      if (dut.final_read_q[k]) d_red_rem_end = 8'(9 - k);
    end
  end
end

// ---------------------------------------------------------------------------
// 4. One-frame inductive assertions (lockstep non-reduction + transactional red)
// ---------------------------------------------------------------------------
always_comb begin
  logic [2:0] d_stages;
  logic [15:0] e_idx;
  logic exp_act;
  logic [4:0] eff_waddr;
  logic [Bytes-1:0] eff_wbe;
  logic [VLEN-1:0] eff_wdata;
  d_stages  = 3'd0;
  e_idx     = 16'd0;
  exp_act   = 1'b0;
  eff_waddr = 5'd0;
  eff_wbe   = '0;
  eff_wdata = '0;
  if (seen) begin
    // Age-2 registered VRF sampling invariants (matches engine_prove contract).
    assert (int_age_q <= 2'd2);
    if (ist == 5'd1) assert (int_age_q == 2'd0);
    if (ist == 5'd2) assert (int_age_q == 2'd1);
    if (!gold.o_idle && int_age_q == 2'd0) assert (ist == 5'd1);
    if (!gold.o_idle && int_age_q == 2'd1)
      assert ((ist inside {5'd2, 5'd24, 5'd25, 5'd27, 5'd28}) &&
              !gold.gm_read_q[1] && !gold.red_read_q[1] &&
              !dut.gm_read_q[1] && !dut.red_read_q[1]);
    if (ist != 5'd20) assert (!gold.o_sat && !dut.o_sat);

    // Idle-output invariants hold unconditionally on BOTH gold and dut.
    if (gold.o_idle)
      assert (!gold.o_stream_ready && !gold.o_final_read && !gold.o_finishing &&
              !gold.o_sat && !gold.o_we);
    if (dut.o_idle)
      assert (!dut.o_stream_ready && !dut.o_final_read && !dut.o_finishing &&
              !dut.o_sat && !dut.o_we);

    if (!red_txn_q) begin
      // ---------------------------------------------------------------------
      // 4a. Non-reductions, empty reductions, IDLE, and PRE (before divergence)
      // ---------------------------------------------------------------------
      assert (!red_dut_wrote_q);
      assert (ist <= 5'd21 || (ist inside {5'd24, 5'd25, 5'd29}));
      assert (dut.state == ist);
      assert ({gold.we_q, gold.o_sat, gold.gm_read_q, gold.red_read_q,
               gold.gm_valid_q, gold.red_last_sr_q, gold.final_read_q} ==
              {dut.we_q, dut.o_sat, dut.gm_read_q, dut.red_read_q,
               dut.gm_valid_q, dut.red_last_sr_q, dut.final_read_q});
      assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0);
      assert (g_red_v == 6'd0 && d_red_v == 6'd0);
      assert (dut.red_rem_q == 4'd0);
      assert (g_mul_v == d_mul_v);
      assert (g_fix_v == d_fix_v);
      assert (g_msk_v == d_msk_v);
      assert ({gold.u_div.busy_q, gold.u_div.o_valid} == {dut.u_div.busy_q, dut.u_div.o_valid});
      assert (gold.u_div.state_q <= 3'd4 && gold.u_div.state_q == dut.u_div.state_q);
      if (gold.u_div.state_q == 3'd1) begin
        assert ({gold.u_div.dividend_mag_q, gold.u_div.d1_q} ==
                {dut.u_div.dividend_mag_q, dut.u_div.d1_q});
      end else if (gold.u_div.state_q == 3'd2) begin
        assert ({gold.u_div.pow2_q, gold.u_div.steps_left_q} ==
                {dut.u_div.pow2_q, dut.u_div.steps_left_q});
      end else if (gold.u_div.state_q == 3'd3) begin
        assert (gold.u_div.steps_left_q == dut.u_div.steps_left_q);
      end

      // mul_rem_q inductive relation in STREAM_ISSUE=0 (always 0 by IDLE/PRE;
      // also 0 on the first cycle of GM_LAUNCH after an offset_start PRE).
      if (ist == 5'd24) begin
        assert (dut.mul_rem_q == (dut.gm_read_q[0] ? 4'd8 : 4'd0));
      end else if (ist == 5'd25) begin
        for (int k = 0; k < 9; k++) begin
          if (dut.final_read_q[k]) assert (dut.mul_rem_q == (k < 8 ? 4'(8 - k) : 4'd0));
        end
      end else begin
        assert (dut.mul_rem_q == 4'd0);
      end

      // Executor boundary output lockstep (all 10 outputs identical on !red_mode;
      // on red_pre_launch, only o_final_read may legitimately differ).
      assert ({gold.o_idle, gold.o_stream_ready, gold.o_finishing, gold.o_sat, gold.o_we} ==
              {dut.o_idle, dut.o_stream_ready, dut.o_finishing, dut.o_sat, dut.o_we});
      if (!red_pre_launch) assert (gold.o_final_read == dut.o_final_read);
      if (!gold.o_idle) assert (gold.o_raddr == dut.o_raddr);
      if (gold.we_q) begin
        assert ({gold.waddr_q, gold.wbe_q, gold.wdata_q} == {dut.waddr_q, dut.wbe_q, dut.wdata_q});
      end

      // Stream and leaf occupancy invariants across all non-reduction states.
      if (!(ist inside {5'd24, 5'd25})) begin
        assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
      end
      if (ist != 5'd25) begin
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
          if (red_pre_launch) begin
            assert (!dut.red_stall && gold.rd_red && dut.rd_red);
            assert (dut.last_beat <= gold.last_beat);
            assert (gold.last_beat <= 7'd63 && dut.last_beat <= 7'd31);
            assert (dut.red_stages_cur == ref_red_stages(dut.sew_q));
            assert (gold.rd.red_op == dut.rd.red_op);
            assert (gold.wide_reduce == dut.wide_reduce);
            assert (gold.raddr_q[3] == 5'd0);
          end
        end else begin
          assert (!gold.reduce_op && !dut.reduce_op);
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

        // Multiply stream pipeline tags and beat operands.
        if (gold.gm_read_q[0]) assert (gold.r1_q == dut.r1_q);
        if (gold.gm_read_q[1]) begin
          assert (gold.ex_q == dut.ex_q);
          assert (gold.operands == dut.operands);
          assert ((gold.ex_q.first ? gold.i_rdata[3] : gold.mask0_q) ==
                  (dut.ex_q.first ? dut.i_rdata[3] : dut.mask0_q));
        end
        if (ist inside {5'd24, 5'd25}) begin
          if (int_stream_seen) begin
            assert (gold.mask0_q == dut.mask0_q && gold.regs_q == dut.regs_q);
          end else begin
            if (gold.gm_read_q[1])
              assert (gold.ex_q.first && gold.ex_q.lane == 0);
              else if (gold.gm_read_q[0])
                assert (gold.r1_q.first && gold.r1_q.lane == 0);
                else if (gold.rd_mul)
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

      // Leaf launch pin checks on !red_txn_q (u_red must be inactive).
      assert (!gold.u_red.i_valid && !dut.u_red.i_valid);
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
    end else begin
      // ---------------------------------------------------------------------
      // 4b. Active nonempty integer reduction transaction (red_txn_q == 1)
      // ---------------------------------------------------------------------
      d_stages = ref_red_stages(red_sew_q);

      assert (int_age_q >= 2'd1);
      assert (!gold.o_idle);
      if (!i_rst) assert (!gold.accept && !dut.accept);
      assert (!gold.o_sat && !dut.o_sat);
      assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
      assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 && dut.mul_rem_q == 4'd0);
      assert (g_mul_v == 7'd0 && d_mul_v == 7'd0);
      assert (g_msk_v == 3'd0 && d_msk_v == 3'd0);
      assert (g_fix_v == 5'd0 && d_fix_v == 5'd0);
      assert (!gold.u_div.busy_q && !gold.u_div.o_valid && !dut.u_div.busy_q && !dut.u_div.o_valid);
      assert (!gold.mul_lane_valid && !dut.mul_lane_valid);
      assert (!gold.u_mask.i_valid && !dut.u_mask.i_valid);
      assert (!gold.u_fixed.i_valid && !dut.u_fixed.i_valid);
      assert (!gold.u_div.i_valid && !dut.u_div.i_valid);

      // Immutable transaction configuration invariants on both gold and dut.
      assert (red_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(red_insn_q));
      assert (red_vl_q != 16'd0 && red_vl_q <= 16'(VLEN) && red_vstart_q < red_vl_q);
      assert (red_be_exp_q == Bytes'((8'd1 << (4'd1 << (red_sew_q + 2'(red_wide_exp_q)))) - 8'd1));
      assert (gold.reduce_op && dut.reduce_op);
      assert (gold.wide_reduce == red_wide_exp_q && dut.wide_reduce == red_wide_exp_q);
      assert (gold.insn_q == red_insn_q && dut.insn_q == red_insn_q);
      assert (gold.sew_q == red_sew_q && dut.sew_q == red_sew_q);
      assert (gold.lmul_q == red_lmul_q && dut.lmul_q == red_lmul_q);
      assert (gold.vl_q == red_vl_q && dut.vl_q == red_vl_q);
      assert (gold.vstart_q == red_vstart_q && dut.vstart_q == red_vstart_q);
      assert (dut.red_stages_q == d_stages);
      assert (gold.rd.red_op == red_op_exp_q && dut.rd.red_op == red_op_exp_q);
      assert (gold.raddr_q[1] == red_vs1_exp_q && dut.raddr_q[1] == red_vs1_exp_q);
      assert (gold.raddr_q[2] == red_vd_exp_q && dut.raddr_q[2] == red_vd_exp_q);
      assert (gold.raddr_q[3] == 5'd0 && dut.raddr_q[3] == 5'd0);

      // Gold reduction state invariants.
      assert (ist inside {5'd0, 5'd27, 5'd28});
      assert (gold.rd_last_q == 7'((red_vl_q - 16'd1) >> (3 - red_sew_q)));
      if (ist == 5'd27) begin
        assert (!gold.we_q && gold.final_read_q == 9'd0 && gold.red_last_sr_q == 6'd0);
        assert (gold.rd_beat_q >= 7'd1 && gold.rd_beat_q <= gold.rd_last_q);
        assert (gold.red_read_q[0] && !gold.r1_q.last);
        if (gold.red_read_q[1]) assert (!gold.ex_q.last);
      end else if (ist == 5'd28) begin
        assert (!gold.we_q && $onehot(gold.final_read_q[7:0]) && !gold.final_read_q[8]);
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
              assert (gold.red_vd_q[k] == red_vd_exp_q);
              assert (gold.red_be_q[k] == red_be_exp_q[7:0]);
            end
          end
        end
      end else begin
        // ist == IDLE during red_txn_q: gold's writeback cycle!
        assert (gold.we_q && gold.final_read_q == 9'h100);
        assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 && g_red_v == 6'd0);
        assert (gold.waddr_q == red_vd_exp_q && gold.wbe_q == red_be_exp_q &&
                gold.wdata_q == VLEN'(red_txn_val_q));
      end
      if (gold.red_read_q[0]) begin
        assert (gold.r1_q.vd == red_vd_exp_q && gold.r1_q.sew == red_sew_q &&
                gold.r1_q.wide == red_wide_exp_q);
      end
      if (gold.red_read_q[1]) begin
        assert (gold.ex_q.vd == red_vd_exp_q && gold.ex_q.sew == red_sew_q &&
                gold.ex_q.wide == red_wide_exp_q);
      end

      // DUT wide reduction state, timing, addressing, and active-mask invariants.
      assert (dut.state inside {5'd0, 5'd27, 5'd28});
      assert (dut.rd_last_q == 7'((red_vl_q - 16'd1) >> (IntRedShiftBase - red_sew_q)));
      assert (g_red_rem_end >= 8'd1 && d_red_rem_end <= g_red_rem_end);

      if (dut.state == 5'd27) begin
        assert (!dut.we_q && !red_dut_wrote_q);
        assert (dut.final_read_q == 9'd0 && dut.red_last_sr_q == 6'd0);
        assert (dut.red_rem_q == {1'b0, d_stages} + 4'd1);
        assert (dut.rd_beat_q >= 7'd1 && dut.rd_beat_q <= dut.rd_last_q);
        assert (!dut.rd_first_q);
        assert (dut.raddr_q[0] == red_vs2_exp_q + 5'(dut.rd_beat_q >> IntRedRegShift));
        assert (dut.red_read_q[0] && (red_r1_beat_q + 7'd1 == dut.rd_beat_q) && !dut.r1_q.last);
        if (dut.red_read_q[1]) begin
          assert ((red_ex_beat_q + 7'd1 == red_r1_beat_q) && !dut.ex_q.last);
        end
      end else if (dut.state == 5'd28) begin
        assert (!dut.we_q && !red_dut_wrote_q);
        assert ($onehot(
            dut.final_read_q
        ) && (dut.final_read_q >> ({1'b0, d_stages} + 4'd2)) == 9'd0);
        for (int k = 0; k < 8; k++) begin
          if (dut.final_read_q[k])
            assert (dut.red_rem_q == (k < int'(d_stages) + 1 ? 4'(int'(d_stages) + 1 - k) : 4'd0));
        end
        if (dut.final_read_q[0]) begin
          assert (dut.red_read_q[0] && red_r1_beat_q == dut.rd_last_q && dut.r1_q.last);
          if (dut.red_read_q[1]) assert (!dut.ex_q.last);
          assert (dut.red_last_sr_q == 6'd0);
        end else if (dut.final_read_q[1]) begin
          assert (dut.red_read_q == 2'b10 && red_ex_beat_q == dut.rd_last_q && dut.ex_q.last);
          assert (dut.red_last_sr_q == 6'd0);
        end else begin
          assert (dut.red_read_q == 2'b00);
          for (int k = 0; k < 6; k++) begin
            if (k < int'(d_stages) && dut.final_read_q[k+2]) begin
              assert (dut.red_last_sr_q == (6'd1 << (int'(d_stages) - 1 - k)));
              assert (dut.red_vd_q[int'(d_stages)-1-k] == red_vd_exp_q);
              assert (dut.red_be_q[int'(d_stages)-1-k] == red_be_exp_q[7:0]);
              if (k < int'(d_stages) - 1) begin
                assert (d_red_v[k]);
                for (int j = 0; j < k; j++) assert (!d_red_v[j]);
              end else begin
                assert (d_red_v == 6'b100000);
              end
            end
          end
        end
      end else begin
        // dut.state == IDLE during red_txn_q
        assert (dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 && d_red_v == 6'd0);
        assert (dut.red_rem_q == 4'd0);
        if (dut.we_q) begin
          assert (!red_dut_wrote_q);
          assert (dut.final_read_q == (9'd1 << ({1'b0, d_stages} + 4'd2)));
          assert (dut.waddr_q == red_vd_exp_q && dut.wbe_q == red_be_exp_q &&
                  dut.wdata_q == VLEN'(red_txn_val_q));
        end else begin
          assert (red_dut_wrote_q);
          assert (red_dut_waddr_q == red_vd_exp_q && red_dut_wbe_q == red_be_exp_q &&
                  red_dut_wdata_q == red_txn_val_q);
          assert ($onehot0(dut.final_read_q));
          for (int k = 0; k < 9; k++) begin
            if (k < int'(d_stages) + 3) assert (!dut.final_read_q[k]);
          end
        end
      end

      // DUT reduction beat metadata & concrete active-mask verification.
      if (dut.red_read_q[0]) begin
        assert (red_r1_beat_q <= dut.rd_last_q);
        assert (dut.r1_q.first == (red_r1_beat_q == 7'd0));
        assert (dut.r1_q.last == (red_r1_beat_q == dut.rd_last_q));
        assert (dut.r1_q.lane == ((IntRedRegShift == 0) ? '0 : IntLaneBits'(red_r1_beat_q[0])));
        assert (dut.r1_q.base == (16'(red_r1_beat_q) << (IntRedShiftBase - red_sew_q)));
        assert (dut.r1_q.vd == red_vd_exp_q && dut.r1_q.sew == red_sew_q &&
                dut.r1_q.wide == red_wide_exp_q && dut.r1_q.vm == red_insn_q[25] &&
                dut.r1_q.vl == red_vl_q && dut.r1_q.start == red_vstart_q &&
                dut.r1_q.red_op == red_op_exp_q);
      end
      if (dut.red_read_q[1]) begin
        assert (int_age_q == 2'd2);
        assert (red_ex_beat_q <= dut.rd_last_q);
        assert (dut.ex_q.first == (red_ex_beat_q == 7'd0));
        assert (dut.ex_q.last == (red_ex_beat_q == dut.rd_last_q));
        assert (dut.ex_q.lane == ((IntRedRegShift == 0) ? '0 : IntLaneBits'(red_ex_beat_q[0])));
        assert (dut.ex_q.base == (16'(red_ex_beat_q) << (IntRedShiftBase - red_sew_q)));
        if (dut.ex_q.last) begin
          assert (dut.ex_q.base < red_vl_q &&
                  (dut.ex_q.base + (16'(IntRedActW) >> red_sew_q)) >= red_vl_q);
        end
        assert (dut.ex_q.vd == red_vd_exp_q && dut.ex_q.sew == red_sew_q &&
                dut.ex_q.wide == red_wide_exp_q && dut.ex_q.vm == red_insn_q[25] &&
                dut.ex_q.vl == red_vl_q && dut.ex_q.start == red_vstart_q &&
                dut.ex_q.red_op == red_op_exp_q);
        assert (dut.u_red.i_valid && dut.u_red.i_first == dut.ex_q.first &&
                dut.u_red.i_op == red_op_exp_q &&
                dut.u_red.i_sew == vec_pkg::sew_e'(red_sew_q) &&
                dut.u_red.i_init == dut.i_rdata[1][63:0]);
        assert (dut.u_red.i_word ==
                ((IntRedRegShift == 0) ? dut.i_rdata[0][64*IntRedLanes-1:0] :
                 (dut.ex_q.lane[0] ? dut.regs_q[0][VLEN-1-:64*IntRedLanes] :
                  dut.i_rdata[0][64*IntRedLanes-1:0])));
        for (int k = 0; k < IntRedActW; k++) begin
          e_idx = dut.ex_q.base + 16'(k);
          exp_act = (k < (IntRedActW >> red_sew_q)) && (e_idx < red_vl_q) &&
              (e_idx >= red_vstart_q) &&
              (red_insn_q[25] ||
               (dut.ex_q.first ? dut.i_rdata[3][e_idx[IntMaskBits-1:0]] :
                dut.mask0_q[e_idx[IntMaskBits-1:0]]));
          assert (dut.u_red.i_act[k] == exp_act);
        end
      end

      // End-of-transaction architectural equality check when gold writes back.
      if (gold.we_q) begin
        assert (red_dut_wrote_q || dut.we_q);
        eff_waddr = red_dut_wrote_q ? red_dut_waddr_q : dut.waddr_q;
        eff_wbe   = red_dut_wrote_q ? red_dut_wbe_q : dut.wbe_q;
        eff_wdata = red_dut_wrote_q ? VLEN'(red_dut_wdata_q) : dut.wdata_q;
        assert (gold.waddr_q == eff_waddr);
        assert (gold.wbe_q == eff_wbe);
        assert (gold.wdata_q == eff_wdata);
      end
    end
  end
end

// ---------------------------------------------------------------------------
// 5. Stage-by-stage inductive arithmetic equivalence of dut.u_red (LANES=2/4)
//    against the independent RVV 1.0 reference (all 10 ops, all 4 SEWs).
// ---------------------------------------------------------------------------
if (IntRedLanes == 2) begin : g_red_arith_l2
  always_comb begin
    logic s0, sg1, sg2, sg3, sg4;
    logic [63:0] exp1, exp2, exp3, exp_acc;
    vec_pkg::red_op_e op1, op2, op3;
    s0      = 1'b0;
    sg1     = 1'b0;
    sg2     = 1'b0;
    sg3     = 1'b0;
    sg4     = 1'b0;
    exp1    = 64'd0;
    exp2    = 64'd0;
    exp3    = 64'd0;
    exp_acc = 64'd0;
    op1     = vec_pkg::VR_SUM;
    op2     = vec_pkg::VR_SUM;
    op3     = vec_pkg::VR_SUM;
    if (seen && red_txn_q) begin
      // Internal stage config & early-exit suppression invariants.
      if (dut.u_red.gen_l2.se_valid) begin
        assert (dut.u_red.gen_l2.se_op == red_op_exp_q &&
                dut.u_red.gen_l2.se_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s1_valid) begin
        assert (dut.u_red.gen_l2.s1_op == red_op_exp_q &&
                dut.u_red.gen_l2.s1_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s2_valid) begin
        assert (red_sew_q != 2'd3);
        assert (dut.u_red.gen_l2.s2_op == red_op_exp_q &&
                dut.u_red.gen_l2.s2_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s3_valid) begin
        assert (red_sew_q < 2'd2);
        assert (dut.u_red.gen_l2.s3_op == red_op_exp_q &&
                dut.u_red.gen_l2.s3_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l2.s4_valid) begin
        assert (red_sew_q == 2'd0);
        assert (dut.u_red.gen_l2.s4_op == red_op_exp_q &&
                dut.u_red.gen_l2.s4_sew == vec_pkg::sew_e'(red_sew_q));
      end

      // Stage 0 (extraction from 128-bit i_word).
      if (dut.u_red.i_valid) begin
        s0 = ref_red_signed(dut.u_red.i_op);
        assert (dut.u_red.gen_l2.init_ext == ref_red_ext_init(
            dut.u_red.i_init, dut.u_red.i_op, dut.u_red.i_sew
        ));
        for (int k = 0; k < 16; k++) begin
          assert (dut.u_red.gen_l2.e_act_d[k] ==
                  ((k < (16 >> dut.u_red.i_sew)) && dut.u_red.i_act[k]));
        end
        if (dut.u_red.gen_l2.e_act_d[0])
          assert (dut.u_red.gen_l2.e0_d == ref_red_ext_elem(
              dut.u_red.i_word[63:0], dut.u_red.i_sew, s0
          ));
        if (dut.u_red.gen_l2.e_act_d[1]) begin
          case (dut.u_red.i_sew)
            vec_pkg::SEW8:
            exp1 = ref_red_ext_elem({56'd0, dut.u_red.i_word[15:8]}, vec_pkg::SEW8, s0);
            vec_pkg::SEW16:
            exp1 = ref_red_ext_elem({48'd0, dut.u_red.i_word[31:16]}, vec_pkg::SEW16, s0);
            vec_pkg::SEW32:
            exp1 = ref_red_ext_elem({32'd0, dut.u_red.i_word[63:32]}, vec_pkg::SEW32, s0);
            default: exp1 = dut.u_red.i_word[127:64];
          endcase
          assert (dut.u_red.gen_l2.e1_d == exp1);
        end
        if (dut.u_red.gen_l2.e_act_d[2]) begin
          exp2 = (dut.u_red.i_sew == vec_pkg::SEW8) ?
              ref_red_ext_elem({56'd0, dut.u_red.i_word[23:16]}, vec_pkg::SEW8, s0) :
              (dut.u_red.i_sew == vec_pkg::SEW16) ?
              ref_red_ext_elem({48'd0, dut.u_red.i_word[47:32]}, vec_pkg::SEW16, s0) :
              ref_red_ext_elem({32'd0, dut.u_red.i_word[95:64]}, vec_pkg::SEW32, s0);
          assert ((s0 ? 64'($signed(dut.u_red.gen_l2.e2_d)) : 64'(dut.u_red.gen_l2.e2_d)) == exp2);
        end
        if (dut.u_red.gen_l2.e_act_d[3]) begin
          exp3 = (dut.u_red.i_sew == vec_pkg::SEW8) ?
              ref_red_ext_elem({56'd0, dut.u_red.i_word[31:24]}, vec_pkg::SEW8, s0) :
              (dut.u_red.i_sew == vec_pkg::SEW16) ?
              ref_red_ext_elem({48'd0, dut.u_red.i_word[63:48]}, vec_pkg::SEW16, s0) :
              ref_red_ext_elem({32'd0, dut.u_red.i_word[127:96]}, vec_pkg::SEW32, s0);
          assert ((s0 ? 64'($signed(dut.u_red.gen_l2.e3_d)) : 64'(dut.u_red.gen_l2.e3_d)) == exp3);
        end
        if (dut.u_red.gen_l2.e_act_d[4])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e4_d
          )) : 64'(dut.u_red.gen_l2.e4_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[39:32]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[79:64]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[5])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e5_d
          )) : 64'(dut.u_red.gen_l2.e5_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[47:40]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[95:80]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[6])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e6_d
          )) : 64'(dut.u_red.gen_l2.e6_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[55:48]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[111:96]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[7])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l2.e7_d
          )) : 64'(dut.u_red.gen_l2.e7_d)) ==
              ((dut.u_red.i_sew == vec_pkg::SEW8) ? ref_red_ext_elem(
              {56'd0, dut.u_red.i_word[63:56]}, vec_pkg::SEW8, s0
          ) : ref_red_ext_elem(
              {48'd0, dut.u_red.i_word[127:112]}, vec_pkg::SEW16, s0
          )));
        if (dut.u_red.gen_l2.e_act_d[8]) assert (dut.u_red.gen_l2.e8_d == dut.u_red.i_word[71:64]);
        if (dut.u_red.gen_l2.e_act_d[9]) assert (dut.u_red.gen_l2.e9_d == dut.u_red.i_word[79:72]);
        if (dut.u_red.gen_l2.e_act_d[10])
          assert (dut.u_red.gen_l2.e10_d == dut.u_red.i_word[87:80]);
        if (dut.u_red.gen_l2.e_act_d[11])
          assert (dut.u_red.gen_l2.e11_d == dut.u_red.i_word[95:88]);
        if (dut.u_red.gen_l2.e_act_d[12])
          assert (dut.u_red.gen_l2.e12_d == dut.u_red.i_word[103:96]);
        if (dut.u_red.gen_l2.e_act_d[13])
          assert (dut.u_red.gen_l2.e13_d == dut.u_red.i_word[111:104]);
        if (dut.u_red.gen_l2.e_act_d[14])
          assert (dut.u_red.gen_l2.e14_d == dut.u_red.i_word[119:112]);
        if (dut.u_red.gen_l2.e_act_d[15])
          assert (dut.u_red.gen_l2.e15_d == dut.u_red.i_word[127:120]);
      end

      // Level 1 (16 -> 8).
      if (dut.u_red.gen_l2.se_valid) begin
        sg1 = ref_red_signed(dut.u_red.gen_l2.se_op);
        op1 = dut.u_red.gen_l2.se_op;
        if (dut.u_red.gen_l2.se_act[0] || dut.u_red.gen_l2.se_act[1])
          assert (dut.u_red.gen_l2.s1_l0_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[0],
              dut.u_red.gen_l2.se_e0,
              dut.u_red.gen_l2.se_act[1],
              dut.u_red.gen_l2.se_e1
          ));
        if (dut.u_red.gen_l2.se_act[2] || dut.u_red.gen_l2.se_act[3])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l1_d
          )) : 64'(dut.u_red.gen_l2.s1_l1_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[2],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e2
              )) : 64'(dut.u_red.gen_l2.se_e2),
              dut.u_red.gen_l2.se_act[3],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e3)) : 64'(dut.u_red.gen_l2.se_e3)
          ));
        if (dut.u_red.gen_l2.se_act[4] || dut.u_red.gen_l2.se_act[5])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l2_d
          )) : 64'(dut.u_red.gen_l2.s1_l2_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[4],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e4
              )) : 64'(dut.u_red.gen_l2.se_e4),
              dut.u_red.gen_l2.se_act[5],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e5)) : 64'(dut.u_red.gen_l2.se_e5)
          ));
        if (dut.u_red.gen_l2.se_act[6] || dut.u_red.gen_l2.se_act[7])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l3_d
          )) : 64'(dut.u_red.gen_l2.s1_l3_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[6],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e6
              )) : 64'(dut.u_red.gen_l2.se_e6),
              dut.u_red.gen_l2.se_act[7],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e7)) : 64'(dut.u_red.gen_l2.se_e7)
          ));
        if (dut.u_red.gen_l2.se_act[8] || dut.u_red.gen_l2.se_act[9])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l4_d
          )) : 64'(dut.u_red.gen_l2.s1_l4_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[8],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e8
              )) : 64'(dut.u_red.gen_l2.se_e8),
              dut.u_red.gen_l2.se_act[9],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e9)) : 64'(dut.u_red.gen_l2.se_e9)
          ));
        if (dut.u_red.gen_l2.se_act[10] || dut.u_red.gen_l2.se_act[11])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l5_d
          )) : 64'(dut.u_red.gen_l2.s1_l5_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[10],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e10
              )) : 64'(dut.u_red.gen_l2.se_e10),
              dut.u_red.gen_l2.se_act[11],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e11)) : 64'(dut.u_red.gen_l2.se_e11)
          ));
        if (dut.u_red.gen_l2.se_act[12] || dut.u_red.gen_l2.se_act[13])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l6_d
          )) : 64'(dut.u_red.gen_l2.s1_l6_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[12],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e12
              )) : 64'(dut.u_red.gen_l2.se_e12),
              dut.u_red.gen_l2.se_act[13],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e13)) : 64'(dut.u_red.gen_l2.se_e13)
          ));
        if (dut.u_red.gen_l2.se_act[14] || dut.u_red.gen_l2.se_act[15])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l2.s1_l7_d
          )) : 64'(dut.u_red.gen_l2.s1_l7_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l2.se_act[14],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e14
              )) : 64'(dut.u_red.gen_l2.se_e14),
              dut.u_red.gen_l2.se_act[15],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l2.se_e15)) : 64'(dut.u_red.gen_l2.se_e15)
          ));
      end

      // Level 2 (8 -> 4).
      if (dut.u_red.gen_l2.s1_valid && dut.u_red.gen_l2.s1_sew != vec_pkg::SEW64) begin
        sg2 = ref_red_signed(dut.u_red.gen_l2.s1_op);
        op2 = dut.u_red.gen_l2.s1_op;
        if (dut.u_red.gen_l2.s1_act[0] || dut.u_red.gen_l2.s1_act[1])
          assert (dut.u_red.gen_l2.s2_l0_d == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[0],
              dut.u_red.gen_l2.s1_l0,
              dut.u_red.gen_l2.s1_act[1],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l1)) : 64'(dut.u_red.gen_l2.s1_l1)
          ));
        if (dut.u_red.gen_l2.s1_act[2] || dut.u_red.gen_l2.s1_act[3])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l1_d
          )) : 64'(dut.u_red.gen_l2.s2_l1_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[2],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l2
              )) : 64'(dut.u_red.gen_l2.s1_l2),
              dut.u_red.gen_l2.s1_act[3],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l3)) : 64'(dut.u_red.gen_l2.s1_l3)
          ));
        if (dut.u_red.gen_l2.s1_act[4] || dut.u_red.gen_l2.s1_act[5])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l2_d
          )) : 64'(dut.u_red.gen_l2.s2_l2_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[4],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l4
              )) : 64'(dut.u_red.gen_l2.s1_l4),
              dut.u_red.gen_l2.s1_act[5],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l5)) : 64'(dut.u_red.gen_l2.s1_l5)
          ));
        if (dut.u_red.gen_l2.s1_act[6] || dut.u_red.gen_l2.s1_act[7])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l2.s2_l3_d
          )) : 64'(dut.u_red.gen_l2.s2_l3_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l2.s1_act[6],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l6
              )) : 64'(dut.u_red.gen_l2.s1_l6),
              dut.u_red.gen_l2.s1_act[7],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l2.s1_l7)) : 64'(dut.u_red.gen_l2.s1_l7)
          ));
      end

      // Level 3 (4 -> 2).
      if (dut.u_red.gen_l2.s2_valid && dut.u_red.gen_l2.s2_sew < vec_pkg::SEW32) begin
        sg3 = ref_red_signed(dut.u_red.gen_l2.s2_op);
        op3 = dut.u_red.gen_l2.s2_op;
        if (dut.u_red.gen_l2.s2_act[0] || dut.u_red.gen_l2.s2_act[1])
          assert (dut.u_red.gen_l2.s3_l0_d == ref_red_comb64(
              op3,
              dut.u_red.gen_l2.s2_act[0],
              dut.u_red.gen_l2.s2_l0,
              dut.u_red.gen_l2.s2_act[1],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l1)) : 64'(dut.u_red.gen_l2.s2_l1)
          ));
        if (dut.u_red.gen_l2.s2_act[2] || dut.u_red.gen_l2.s2_act[3])
          assert ((sg3 ? 64'($signed(
              dut.u_red.gen_l2.s3_l1_d
          )) : 64'(dut.u_red.gen_l2.s3_l1_d)) == ref_red_comb64(
              op3,
              dut.u_red.gen_l2.s2_act[2],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l2
              )) : 64'(dut.u_red.gen_l2.s2_l2),
              dut.u_red.gen_l2.s2_act[3],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l2.s2_l3)) : 64'(dut.u_red.gen_l2.s2_l3)
          ));
      end

      // Level 4 (2 -> 1).
      if (dut.u_red.gen_l2.s3_valid && dut.u_red.gen_l2.s3_sew == vec_pkg::SEW8) begin
        sg4 = ref_red_signed(dut.u_red.gen_l2.s3_op);
        if (dut.u_red.gen_l2.s3_act[0] || dut.u_red.gen_l2.s3_act[1])
          assert (dut.u_red.gen_l2.s4_word_d == ref_red_comb64(
              dut.u_red.gen_l2.s3_op,
              dut.u_red.gen_l2.s3_act[0],
              dut.u_red.gen_l2.s3_l0,
              dut.u_red.gen_l2.s3_act[1],
              sg4 ? 64'($signed(
                  dut.u_red.gen_l2.s3_l1)) : 64'(dut.u_red.gen_l2.s3_l1)
          ));
      end

      // Early-exit merge and accumulator.
      assert ($onehot0(
          {
            dut.u_red.gen_l2.tap_s1,
            dut.u_red.gen_l2.tap_s2,
            dut.u_red.gen_l2.tap_s3,
            dut.u_red.gen_l2.tap_s4
          }
      ));
      if (dut.u_red.gen_l2.fin_valid) begin
        exp_acc = ref_red_comb64(
          dut.u_red.gen_l2.fin_op,
          1'b1,
          dut.u_red.gen_l2.fin_first ? dut.u_red.gen_l2.fin_init : dut.u_red.gen_l2.acc_q,
          dut.u_red.gen_l2.fin_act,
          dut.u_red.gen_l2.fin_word
        );
        assert (dut.u_red.gen_l2.acc_next == exp_acc);
        assert (dut.u_red.gen_l2.acc_cut == ref_red_cut64(
            exp_acc, dut.u_red.gen_l2.fin_op, dut.u_red.gen_l2.fin_sew
        ));
      end
    end
  end
end else begin : g_red_arith_l4
  always_comb begin
    logic s0, sg1, sg2, sg3, sg4;
    logic [15:0] exp_ea;
    logic [63:0] exp_acc;
    vec_pkg::red_op_e op0, op1, op2, op3;
    vec_pkg::sew_e sew0;
    s0      = 1'b0;
    sg1     = 1'b0;
    sg2     = 1'b0;
    sg3     = 1'b0;
    sg4     = 1'b0;
    exp_ea  = 16'd0;
    exp_acc = 64'd0;
    op0     = vec_pkg::VR_SUM;
    op1     = vec_pkg::VR_SUM;
    op2     = vec_pkg::VR_SUM;
    op3     = vec_pkg::VR_SUM;
    sew0    = vec_pkg::SEW8;
    if (seen && red_txn_q) begin
      // Internal stage config & early-exit suppression invariants.
      if (dut.u_red.gen_l4.se_valid) begin
        assert (dut.u_red.gen_l4.se_op == red_op_exp_q &&
                dut.u_red.gen_l4.se_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s1_valid) begin
        assert (dut.u_red.gen_l4.s1_op == red_op_exp_q &&
                dut.u_red.gen_l4.s1_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s2_valid) begin
        assert (dut.u_red.gen_l4.s2_op == red_op_exp_q &&
                dut.u_red.gen_l4.s2_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s3_valid) begin
        assert (red_sew_q != 2'd3);
        assert (dut.u_red.gen_l4.s3_op == red_op_exp_q &&
                dut.u_red.gen_l4.s3_sew == vec_pkg::sew_e'(red_sew_q));
      end
      if (dut.u_red.gen_l4.s4_valid) begin
        assert (red_sew_q < 2'd2);
        assert (dut.u_red.gen_l4.s4_op == red_op_exp_q &&
                dut.u_red.gen_l4.s4_sew == vec_pkg::sew_e'(red_sew_q));
      end

      // Stage 0 (extraction + SEW8 fixed byte-pair fold from 256-bit i_word).
      if (dut.u_red.i_valid) begin
        op0  = dut.u_red.i_op;
        sew0 = dut.u_red.i_sew;
        s0   = ref_red_signed(op0);
        assert (dut.u_red.gen_l4.init_ext == ref_red_ext_init(dut.u_red.i_init, op0, sew0));
        for (int k = 0; k < 16; k++) begin
          if (sew0 == vec_pkg::SEW8) exp_ea[k] = dut.u_red.i_act[2*k] || dut.u_red.i_act[2*k+1];
          else if (sew0 == vec_pkg::SEW16) exp_ea[k] = dut.u_red.i_act[k];
          else if (sew0 == vec_pkg::SEW32) exp_ea[k] = (k < 8) && dut.u_red.i_act[k];
          else exp_ea[k] = (k < 4) && dut.u_red.i_act[k];
        end
        assert (dut.u_red.gen_l4.e_act_d == exp_ea);
        if (exp_ea[0])
          assert (dut.u_red.gen_l4.e0_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 0
          ));
        if (exp_ea[1])
          assert (dut.u_red.gen_l4.e1_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 1
          ));
        if (exp_ea[2])
          assert (dut.u_red.gen_l4.e2_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 2
          ));
        if (exp_ea[3])
          assert (dut.u_red.gen_l4.e3_d == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 3
          ));
        if (exp_ea[4])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e4_d
          )) : 64'(dut.u_red.gen_l4.e4_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 4
          ));
        if (exp_ea[5])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e5_d
          )) : 64'(dut.u_red.gen_l4.e5_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 5
          ));
        if (exp_ea[6])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e6_d
          )) : 64'(dut.u_red.gen_l4.e6_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 6
          ));
        if (exp_ea[7])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e7_d
          )) : 64'(dut.u_red.gen_l4.e7_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 7
          ));
        if (exp_ea[8])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e8_d
          )) : 64'(dut.u_red.gen_l4.e8_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 8
          ));
        if (exp_ea[9])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e9_d
          )) : 64'(dut.u_red.gen_l4.e9_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 9
          ));
        if (exp_ea[10])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e10_d
          )) : 64'(dut.u_red.gen_l4.e10_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 10
          ));
        if (exp_ea[11])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e11_d
          )) : 64'(dut.u_red.gen_l4.e11_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 11
          ));
        if (exp_ea[12])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e12_d
          )) : 64'(dut.u_red.gen_l4.e12_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 12
          ));
        if (exp_ea[13])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e13_d
          )) : 64'(dut.u_red.gen_l4.e13_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 13
          ));
        if (exp_ea[14])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e14_d
          )) : 64'(dut.u_red.gen_l4.e14_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 14
          ));
        if (exp_ea[15])
          assert ((s0 ? 64'($signed(
              dut.u_red.gen_l4.e15_d
          )) : 64'(dut.u_red.gen_l4.e15_d)) == ref_l4_s0_elem(
              op0, sew0, dut.u_red.i_word, dut.u_red.i_act, 15
          ));
      end

      // Level 1 (16 -> 8).
      if (dut.u_red.gen_l4.se_valid) begin
        sg1 = ref_red_signed(dut.u_red.gen_l4.se_op);
        op1 = dut.u_red.gen_l4.se_op;
        if (dut.u_red.gen_l4.se_act[0] || dut.u_red.gen_l4.se_act[1])
          assert (dut.u_red.gen_l4.s1_l0_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[0],
              dut.u_red.gen_l4.se_e0,
              dut.u_red.gen_l4.se_act[1],
              dut.u_red.gen_l4.se_e1
          ));
        if (dut.u_red.gen_l4.se_act[2] || dut.u_red.gen_l4.se_act[3])
          assert (dut.u_red.gen_l4.s1_l1_d == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[2],
              dut.u_red.gen_l4.se_e2,
              dut.u_red.gen_l4.se_act[3],
              dut.u_red.gen_l4.se_e3
          ));
        if (dut.u_red.gen_l4.se_act[4] || dut.u_red.gen_l4.se_act[5])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l2_d
          )) : 64'(dut.u_red.gen_l4.s1_l2_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[4],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e4
              )) : 64'(dut.u_red.gen_l4.se_e4),
              dut.u_red.gen_l4.se_act[5],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e5)) : 64'(dut.u_red.gen_l4.se_e5)
          ));
        if (dut.u_red.gen_l4.se_act[6] || dut.u_red.gen_l4.se_act[7])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l3_d
          )) : 64'(dut.u_red.gen_l4.s1_l3_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[6],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e6
              )) : 64'(dut.u_red.gen_l4.se_e6),
              dut.u_red.gen_l4.se_act[7],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e7)) : 64'(dut.u_red.gen_l4.se_e7)
          ));
        if (dut.u_red.gen_l4.se_act[8] || dut.u_red.gen_l4.se_act[9])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l4_d
          )) : 64'(dut.u_red.gen_l4.s1_l4_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[8],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e8
              )) : 64'(dut.u_red.gen_l4.se_e8),
              dut.u_red.gen_l4.se_act[9],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e9)) : 64'(dut.u_red.gen_l4.se_e9)
          ));
        if (dut.u_red.gen_l4.se_act[10] || dut.u_red.gen_l4.se_act[11])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l5_d
          )) : 64'(dut.u_red.gen_l4.s1_l5_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[10],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e10
              )) : 64'(dut.u_red.gen_l4.se_e10),
              dut.u_red.gen_l4.se_act[11],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e11)) : 64'(dut.u_red.gen_l4.se_e11)
          ));
        if (dut.u_red.gen_l4.se_act[12] || dut.u_red.gen_l4.se_act[13])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l6_d
          )) : 64'(dut.u_red.gen_l4.s1_l6_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[12],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e12
              )) : 64'(dut.u_red.gen_l4.se_e12),
              dut.u_red.gen_l4.se_act[13],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e13)) : 64'(dut.u_red.gen_l4.se_e13)
          ));
        if (dut.u_red.gen_l4.se_act[14] || dut.u_red.gen_l4.se_act[15])
          assert ((sg1 ? 64'($signed(
              dut.u_red.gen_l4.s1_l7_d
          )) : 64'(dut.u_red.gen_l4.s1_l7_d)) == ref_red_comb64(
              op1,
              dut.u_red.gen_l4.se_act[14],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e14
              )) : 64'(dut.u_red.gen_l4.se_e14),
              dut.u_red.gen_l4.se_act[15],
              sg1 ? 64'($signed(
                  dut.u_red.gen_l4.se_e15)) : 64'(dut.u_red.gen_l4.se_e15)
          ));
      end

      // Level 2 (8 -> 4).
      if (dut.u_red.gen_l4.s1_valid) begin
        sg2 = ref_red_signed(dut.u_red.gen_l4.s1_op);
        op2 = dut.u_red.gen_l4.s1_op;
        if (dut.u_red.gen_l4.s1_act[0] || dut.u_red.gen_l4.s1_act[1])
          assert (dut.u_red.gen_l4.s2_l0_d == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[0],
              dut.u_red.gen_l4.s1_l0,
              dut.u_red.gen_l4.s1_act[1],
              dut.u_red.gen_l4.s1_l1
          ));
        if (dut.u_red.gen_l4.s1_act[2] || dut.u_red.gen_l4.s1_act[3])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l1_d
          )) : 64'(dut.u_red.gen_l4.s2_l1_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[2],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l2
              )) : 64'(dut.u_red.gen_l4.s1_l2),
              dut.u_red.gen_l4.s1_act[3],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l3)) : 64'(dut.u_red.gen_l4.s1_l3)
          ));
        if (dut.u_red.gen_l4.s1_act[4] || dut.u_red.gen_l4.s1_act[5])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l2_d
          )) : 64'(dut.u_red.gen_l4.s2_l2_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[4],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l4
              )) : 64'(dut.u_red.gen_l4.s1_l4),
              dut.u_red.gen_l4.s1_act[5],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l5)) : 64'(dut.u_red.gen_l4.s1_l5)
          ));
        if (dut.u_red.gen_l4.s1_act[6] || dut.u_red.gen_l4.s1_act[7])
          assert ((sg2 ? 64'($signed(
              dut.u_red.gen_l4.s2_l3_d
          )) : 64'(dut.u_red.gen_l4.s2_l3_d)) == ref_red_comb64(
              op2,
              dut.u_red.gen_l4.s1_act[6],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l6
              )) : 64'(dut.u_red.gen_l4.s1_l6),
              dut.u_red.gen_l4.s1_act[7],
              sg2 ? 64'($signed(
                  dut.u_red.gen_l4.s1_l7)) : 64'(dut.u_red.gen_l4.s1_l7)
          ));
      end

      // Level 3 (4 -> 2).
      if (dut.u_red.gen_l4.s2_valid && dut.u_red.gen_l4.s2_sew != vec_pkg::SEW64) begin
        sg3 = ref_red_signed(dut.u_red.gen_l4.s2_op);
        op3 = dut.u_red.gen_l4.s2_op;
        if (dut.u_red.gen_l4.s2_act[0] || dut.u_red.gen_l4.s2_act[1])
          assert (dut.u_red.gen_l4.s3_l0_d == ref_red_comb64(
              op3,
              dut.u_red.gen_l4.s2_act[0],
              dut.u_red.gen_l4.s2_l0,
              dut.u_red.gen_l4.s2_act[1],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l1)) : 64'(dut.u_red.gen_l4.s2_l1)
          ));
        if (dut.u_red.gen_l4.s2_act[2] || dut.u_red.gen_l4.s2_act[3])
          assert ((sg3 ? 64'($signed(
              dut.u_red.gen_l4.s3_l1_d
          )) : 64'(dut.u_red.gen_l4.s3_l1_d)) == ref_red_comb64(
              op3,
              dut.u_red.gen_l4.s2_act[2],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l2
              )) : 64'(dut.u_red.gen_l4.s2_l2),
              dut.u_red.gen_l4.s2_act[3],
              sg3 ? 64'($signed(
                  dut.u_red.gen_l4.s2_l3)) : 64'(dut.u_red.gen_l4.s2_l3)
          ));
      end

      // Level 4 (2 -> 1).
      if (dut.u_red.gen_l4.s3_valid && dut.u_red.gen_l4.s3_sew < vec_pkg::SEW32) begin
        sg4 = ref_red_signed(dut.u_red.gen_l4.s3_op);
        if (dut.u_red.gen_l4.s3_act[0] || dut.u_red.gen_l4.s3_act[1])
          assert (dut.u_red.gen_l4.s4_word_d == ref_red_comb64(
              dut.u_red.gen_l4.s3_op,
              dut.u_red.gen_l4.s3_act[0],
              dut.u_red.gen_l4.s3_l0,
              dut.u_red.gen_l4.s3_act[1],
              sg4 ? 64'($signed(
                  dut.u_red.gen_l4.s3_l1)) : 64'(dut.u_red.gen_l4.s3_l1)
          ));
      end

      // Early-exit merge and accumulator.
      assert ($onehot0(
          {dut.u_red.gen_l4.tap_s2, dut.u_red.gen_l4.tap_s3, dut.u_red.gen_l4.tap_s4}
      ));
      if (dut.u_red.gen_l4.fin_valid) begin
        exp_acc = ref_red_comb64(
          dut.u_red.gen_l4.fin_op,
          1'b1,
          dut.u_red.gen_l4.fin_first ? dut.u_red.gen_l4.fin_init : dut.u_red.gen_l4.acc_q,
          dut.u_red.gen_l4.fin_act,
          dut.u_red.gen_l4.fin_word
        );
        assert (dut.u_red.gen_l4.acc_next == exp_acc);
        assert (dut.u_red.gen_l4.acc_cut == ref_red_cut64(
            exp_acc, dut.u_red.gen_l4.fin_op, dut.u_red.gen_l4.fin_sew
        ));
      end
    end
  end
end
