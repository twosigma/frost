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

// Concrete end-to-end integer reduction equivalence proof for
// gold_vec_int_exec (LANES=1, SIDE=0) vs vec_int_exec (LANES=2 at VLEN=128;
// LANES=4 at VLEN=256/512, SIDE=1) with STREAM_ISSUE=0, plus joint reachability
// covers (SIDE=2).
//
// Discharges the u_red.o_acc payload cut in vec_fp_lane_dead_ff_equiv
// (int_exec{128,256,512}_prove) over the exact same legal integer reduction
// input domain:
// - Both schedules check the addresses for the same immutable architectural
//   VRF snapshot. The VLEN=512 DUT induction proves the stronger property
//   for arbitrary two-cycle source returns, including that snapshot. The
//   other tasks read the snapshot indexed by registered o_raddr. Both sides
//   see independent noise before age 2 and on unused ports. Only the DUT
//   sees noise in place of matching seed and mask returns after the first
//   beat and in place of matching odd high-half returns at VLEN=512. These
//   cases check the saved mask0_q and regs_q[0] snapshot.
// - Keeps gold.beat_a, gold.red_act_in, gold.u_red, dut.red_word_in,
//   dut.red_act_in, dut.u_red, gold.o_wdata, and dut.o_wdata completely
//   concrete and uncut.
// - Independently tracks the seed, active elements, per-stage tree reductions,
//   selected early-exit stage, running accumulator, and truncated result
//   directly from the architectural returns without reading intermediate
//   DUT or gold pipeline registers.
// - Proves:
//   (1) SIDE=1: Uncut registered dut.u_red.o_acc and dut.o_wdata (plus enabled
//       destination bytes, o_waddr, o_wbe) equal the independent RVV 1.0
//       wide-beat reduction of the architectural VRF snapshot, with all
//       trailing sub-lanes past gold's final beat inactive and all unused
//       early-exit upper slots inactive.
//   (2) SIDE=0: Uncut registered gold.u_red.o_acc and gold.o_wdata (plus
//       enabled destination bytes, o_waddr, o_wbe) equal the independent RVV
//       1.0 64-bit-beat reduction of the exact same architectural VRF snapshot,
//       and ref_red_comb64 is strictly associative across bitwise/min/max ops
//       (with modular 64-bit addition associative in Z/2^64Z), so both
//       schedules evaluate the identical RVV 1.0 reduction.
//   (3) SIDE=2: Joint cover traces instantiate both gold and dut over the same
//       VRF snapshot and witness matching concrete writebacks for each SEW,
//       masking and widening. Separate DUT goals reach a multi-beat write,
//       an all-masked beat and the VLEN=512 high half.
module vec_int_red_equiv_formal #(
    parameter int VLEN = 128,
    parameter int SIDE = 1,  // 0=gold prove, 1=dut prove, 2=joint cover
    parameter bit COVER_MODE = 0,
    // Match vec_int_exec.MUL_LANES independently of the reduction width.
    localparam int unsigned MulLanes = (VLEN == 512) ? vec_pkg::MulLanes512 : VLEN / 64,
    localparam int unsigned WideMulLanes = MulLanes / 2
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic [31:0] i_insn,
    input logic [1:0] i_sew,
    input logic [2:0] i_lmul,
    input logic [15:0] i_vl,
    input logic [15:0] i_vstart,
    input logic [63:0] i_scalar,
    input logic [1:0] i_vxrm,
    input logic [7:0][VLEN-1:0] in_vrf_src,
    input logic [63:0] in_vrf_seed,
    input logic [VLEN-1:0] in_vrf_mask,
    input logic [3:0][VLEN-1:0] gold_noise,
    input logic [3:0][VLEN-1:0] dut_noise,
    input logic [2:0] arb_act,
    input logic [63:0] arb_a,
    input logic [63:0] arb_b,
    input logic [63:0] arb_c,
    input logic [191:0] dead_mul_g,
    input logic [MulLanes-1:0][63:0] dead_mul_d,
    input logic [MulLanes-1:0][127:0] dead_mul_wide_d,
    input logic [MulLanes-1:0][63:0] dead_scaled_d,
    input logic [MulLanes-1:0][7:0] dead_overflow_d,
    input logic [63:0] dead_mask_g,
    input logic [63:0] dead_mask_d,
    input logic [64:0] dead_fix_g,
    input logic [MulLanes*64-1:0] dead_fx_result_d,
    input logic [MulLanes*8-1:0] dead_fx_sat_d,
    input logic [MulLanes*8-1:0] dead_fx_be_d,
    input logic [63:0] dead_div_g,
    input logic [3:0][63:0] dead_div_d,
    input logic [63:0] dead_ml_g,
    input logic [63:0] dead_ml_d,
    input logic [127:0] dead_bc_g,
    input logic [MulLanes-1:0][63:0] dead_beat_a_d,
    input logic [MulLanes-1:0][63:0] dead_beat_b_d,
    input logic [MulLanes-1:0][63:0] dead_beat_c_d,
    input logic [127:0] dead_wadd_g,
    input logic [WideMulLanes*128-1:0] dead_wadd_d,
    input logic [VLEN-1:0] dead_gmwdata_g,
    input logic [VLEN-1:0] dead_gmwdata_d,
    input logic [VLEN/8-1:0] dead_gmwbe_g,
    input logic [VLEN/8-1:0] dead_gmwbe_d,
    input logic [63:0] dead_misc_g,
    input logic [MulLanes*8-1:0] dead_mul_act_d,
    input logic [MulLanes*8-1:0] dead_beat_be_d
);

  localparam int Bytes = VLEN / 8;
  localparam int Lanes = VLEN / 64;
  localparam int LaneBits = $clog2(Lanes);
  localparam int RedLanes = (Lanes >= 4) ? 4 : Lanes;
  localparam int RedLaneBits = $clog2(RedLanes);
  localparam int RedActW = 8 * RedLanes;
  localparam int RedShiftBase = $clog2(RedActW);
  localparam int RedRegShift = (VLEN == 512) ? 1 : 0;
  localparam int MaxGoldBeats = 8 * Lanes;
  localparam int MaxDutBeats = (VLEN == 512) ? 16 : 8;
  localparam int MaskBits = $clog2(VLEN);
  localparam bit HasGold = (SIDE != 1);
  localparam bit HasDut = (SIDE != 0);

  // -------------------------------------------------------------------------
  // 0. Independent RVV 1.0 reduction reference functions (shared across sides)
  // -------------------------------------------------------------------------
  function automatic logic ref_red_signed(input vec_pkg::red_op_e op);
    ref_red_signed = (op == vec_pkg::VR_MIN || op == vec_pkg::VR_MAX || op == vec_pkg::VR_WSUM);
  endfunction

  function automatic logic [63:0] ref_red_comb64(input vec_pkg::red_op_e op, input logic a_act,
                                                 input logic [63:0] a, input logic b_act,
                                                 input logic [63:0] b);
    logic sgn, want_max, lt, take_b;
    logic [63:0] ak, bk;
    sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
    want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
    ak = {a[63] ^ sgn, a[62:0]};
    bk = {b[63] ^ sgn, b[62:0]};
    lt = ak < bk;
    take_b = want_max ? lt : !lt;
    if (!a_act) ref_red_comb64 = b;
    else if (!b_act) ref_red_comb64 = a;
    else begin
      case (op)
        vec_pkg::VR_AND: ref_red_comb64 = a & b;
        vec_pkg::VR_OR: ref_red_comb64 = a | b;
        vec_pkg::VR_XOR: ref_red_comb64 = a ^ b;
        vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
        ref_red_comb64 = take_b ? b : a;
        default: ref_red_comb64 = a + b;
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

  function automatic logic [2:0] ref_red_stages(input logic [1:0] sew);
    if (RedLanes == 2) begin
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

  // Architectural 8-bit active mask for 64-bit lane index `beat64`.
  function automatic logic [7:0] ref_lane_act8(input logic [6:0] beat64, input logic [1:0] sew,
                                               input logic [15:0] vl, input logic [15:0] vstart,
                                               input logic vm, input logic [VLEN-1:0] mask);
    logic [15:0] base, e;
    base = 16'(beat64) << (3'd3 - {1'b0, sew});
    for (int k = 0; k < 8; k++) begin
      e = base + 16'(k);
      ref_lane_act8[k] = (k < (8 >> sew)) && (e < vl) && (e >= vstart) &&
          (vm || mask[e[MaskBits-1:0]]);
    end
  endfunction

  // Architectural 64-bit word for 64-bit lane index `beat64`.
  function automatic logic [63:0] ref_lane_word64(input logic [6:0] beat64,
                                                  input logic [7:0][VLEN-1:0] vrf_src);
    logic [2:0] reg_i;
    logic [LaneBits-1:0] lane_i;
    reg_i = beat64[LaneBits+:3];
    lane_i = beat64[LaneBits-1:0];
    ref_lane_word64 = vrf_src[reg_i][64*int'(lane_i)+:64];
  endfunction

  // -------------------------------------------------------------------------
  // 1. Legal integer reduction input domain (matches KIND == 5 exactly)
  // -------------------------------------------------------------------------
  logic seen = 1'b0;
  wire [8:0] vt = {4'd0, i_sew, i_lmul};
  wire [15:0] max_vl = i_lmul[2] ? (16'(Bytes) >> (3'(-i_lmul) + 4'(i_sew))) :
                       ((16'(Bytes) << i_lmul) >> i_sew);
  wire illegal = riscv_pkg::vector_arith_illegal(vt, i_insn, VLEN, i_vl, i_vstart);
  wire is_reduce = ((i_insn[14:12] == 3'd2) && (i_insn[31:26] < 6'd8)) ||
                   ((i_insn[14:12] == 3'd0) &&
                    (i_insn[31:26] == 6'h30 || i_insn[31:26] == 6'h31));

  // -------------------------------------------------------------------------
  // 2. Common immutable architectural VRF snapshot and transaction metadata
  // -------------------------------------------------------------------------
  logic [1:0] int_age_q;
  logic [7:0][VLEN-1:0] vrf_src_q;
  logic [63:0] vrf_seed_q;
  logic [VLEN-1:0] vrf_mask_q;

  logic red_txn_q;
  logic [31:0] red_insn_q;
  logic [1:0] red_sew_q;
  logic [2:0] red_lmul_q;
  logic [15:0] red_vl_q, red_vstart_q;
  logic [4:0] red_vd_exp_q, red_vs1_exp_q, red_vs2_exp_q;
  logic [Bytes-1:0] red_be_exp_q;
  logic red_wide_exp_q;
  vec_pkg::red_op_e red_op_exp_q;
  logic [63:0] red_seed_ext_q;

  // Shared control hooks driven by the active master side (gold for SIDE=0/2, dut for SIDE=1).
  logic master_idle, master_accept, master_pre_launch, master_done;
  logic [31:0] master_insn_q;
  logic [ 1:0] master_sew_q;
  logic [ 2:0] master_lmul_q;
  logic [15:0] master_vl_q, master_vstart_q;
  logic [4:0] master_vd_q, master_vs1_q, master_vs2_q;
  logic master_wide_q;
  vec_pkg::red_op_e master_op_q;

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1'b1;

    if (!i_rst && i_valid) begin
      assume (master_idle);
      assume (i_lmul != 3'd4 && max_vl != 16'd0 && i_vl <= max_vl && !illegal);
      assume (i_insn[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(i_insn) && is_reduce);
    end

    if (i_rst) begin
      int_age_q <= 2'd0;
      vrf_src_q <= '0;
      vrf_seed_q <= 64'd0;
      vrf_mask_q <= '0;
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
      red_seed_ext_q <= 64'd0;
    end else begin
      if (master_idle) int_age_q <= 2'd0;
      else if (int_age_q != 2'd2) int_age_q <= int_age_q + 2'd1;

      if (master_accept) begin
        vrf_src_q  <= in_vrf_src;
        vrf_seed_q <= in_vrf_seed;
        vrf_mask_q <= in_vrf_mask;
      end

      if (master_pre_launch) begin
        red_txn_q <= 1'b1;
        red_insn_q <= master_insn_q;
        red_sew_q <= master_sew_q;
        red_lmul_q <= master_lmul_q;
        red_vl_q <= master_vl_q;
        red_vstart_q <= master_vstart_q;
        red_vd_exp_q <= master_vd_q;
        red_vs1_exp_q <= master_vs1_q;
        red_vs2_exp_q <= master_vs2_q;
        red_be_exp_q <= Bytes'((8'd1 << (4'd1 << (master_sew_q + 2'(master_wide_q)))) - 8'd1);
        red_wide_exp_q <= master_wide_q;
        red_op_exp_q <= master_op_q;
        red_seed_ext_q <= ref_red_ext_init(vrf_seed_q, master_op_q, vec_pkg::sew_e'(master_sew_q));
      end else if (red_txn_q && master_done) begin
        red_txn_q <= 1'b0;
      end
    end
  end

  // -------------------------------------------------------------------------
  // 3. GOLD (LANES=1) concrete instance + independent reference (SIDE=0 or 2)
  // -------------------------------------------------------------------------
  if (HasGold) begin : g_gold
    logic [3:0][4:0] gold_raddr_d1_q, gold_raddr_d2_q;
    wire [4:0] g_off = gold_raddr_d2_q[0] - red_vs2_exp_q;
    logic [3:0][VLEN-1:0] gold_rdata;
    always_comb begin
      gold_rdata = gold_noise;
      if (red_txn_q && int_age_q == 2'd2) begin
        if (g_off < 5'd8) gold_rdata[0] = vrf_src_q[g_off[2:0]];
        if (gold_raddr_d2_q[1] == red_vs1_exp_q)
          gold_rdata[1] = {gold_noise[1][VLEN-1:64], vrf_seed_q};
        if (gold_raddr_d2_q[3] == 5'd0) gold_rdata[3] = vrf_mask_q;
      end
    end

    gold_vec_int_exec #(
        .VLEN(VLEN),
        .STREAM_ISSUE(1'b0)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_insn,
        .i_sew,
        .i_lmul,
        .i_vl,
        .i_vstart,
        .i_scalar,
        .i_vxrm,
        .i_rdata(gold_rdata)
    );

    assign master_idle       = gold.o_idle;
    assign master_accept     = gold.accept;
    assign master_pre_launch = (gold.state == 5'd1) && gold.reduce_op && gold.body;
    assign master_done       = (gold.state == 5'd0) && gold.we_q;
    assign master_insn_q     = gold.insn_q;
    assign master_sew_q      = gold.sew_q;
    assign master_lmul_q     = gold.lmul_q;
    assign master_vl_q       = gold.vl_q;
    assign master_vstart_q   = gold.vstart_q;
    assign master_vd_q       = gold.raddr_q[2];
    assign master_vs1_q      = gold.raddr_q[1];
    assign master_vs2_q      = gold.raddr_q[0];
    assign master_wide_q     = gold.wide_reduce;
    assign master_op_q       = gold.rd.red_op;

    logic [6:0] gold_r1_beat_q, gold_ex_beat_q;
    logic ref_g_ingested_q;
    logic [6:0] ref_g_last_beat_q;
    logic [4:0] ref_g_v_q, ref_g_first_q, ref_g_last_q;
    logic [63:0] ref_g_s0_word_q;
    logic [7:0] ref_g_s0_act_q;
    logic [7:0] ref_g_se_act_q;
    logic [7:0][63:0] ref_g_se_val_q;
    logic [3:0] ref_g_s1_act_q;
    logic [3:0][63:0] ref_g_s1_val_q;
    logic [1:0] ref_g_s2_act_q;
    logic [1:0][63:0] ref_g_s2_val_q;
    logic ref_g_s3_act_q;
    logic [63:0] ref_g_s3_val_q;
    logic ref_g_acc_valid_q, ref_g_o_valid_q, ref_g_o_last_q;
    logic [63:0] ref_g_acc_q, ref_g_o_acc_q, ref_g_final_cut_q;

    wire [63:0] g_in_word = ref_lane_word64(gold_ex_beat_q, vrf_src_q);
    wire [7:0] g_in_act8 = ref_lane_act8(
        gold_ex_beat_q, red_sew_q, red_vl_q, red_vstart_q, red_insn_q[25], vrf_mask_q
    );

    logic [7:0] g_se_act_next;
    logic [7:0][63:0] g_se_val_next;
    logic [3:0] g_s1_act_next;
    logic [3:0][63:0] g_s1_val_next;
    logic [1:0] g_s2_act_next;
    logic [1:0][63:0] g_s2_val_next;
    logic g_s3_act_next;
    logic [63:0] g_s3_val_next;
    always_comb begin
      logic sgn;
      sgn = ref_red_signed(red_op_exp_q);
      g_se_act_next = 8'd0;
      g_se_val_next = '0;
      case (red_sew_q)
        2'd0: begin
          for (int k = 0; k < 8; k++) begin
            g_se_act_next[k] = ref_g_s0_act_q[k];
            g_se_val_next[k] =
                ref_red_ext_elem({56'd0, ref_g_s0_word_q[8*k+:8]}, vec_pkg::SEW8, sgn);
          end
        end
        2'd1: begin
          for (int k = 0; k < 4; k++) begin
            g_se_act_next[k] = ref_g_s0_act_q[k];
            g_se_val_next[k] =
                ref_red_ext_elem({48'd0, ref_g_s0_word_q[16*k+:16]}, vec_pkg::SEW16, sgn);
          end
        end
        2'd2: begin
          for (int k = 0; k < 2; k++) begin
            g_se_act_next[k] = ref_g_s0_act_q[k];
            g_se_val_next[k] =
                ref_red_ext_elem({32'd0, ref_g_s0_word_q[32*k+:32]}, vec_pkg::SEW32, sgn);
          end
        end
        default: begin
          g_se_act_next[0] = ref_g_s0_act_q[0];
          g_se_val_next[0] = ref_g_s0_word_q;
        end
      endcase
      for (int i = 0; i < 4; i++) begin
        g_s1_act_next[i] = ref_g_se_act_q[2*i] || ref_g_se_act_q[2*i+1];
        g_s1_val_next[i] = ref_red_comb64(
          red_op_exp_q,
          ref_g_se_act_q[2*i],
          ref_g_se_val_q[2*i],
          ref_g_se_act_q[2*i+1],
          ref_g_se_val_q[2*i+1]
        );
      end
      for (int i = 0; i < 2; i++) begin
        g_s2_act_next[i] = ref_g_s1_act_q[2*i] || ref_g_s1_act_q[2*i+1];
        g_s2_val_next[i] = ref_red_comb64(
          red_op_exp_q,
          ref_g_s1_act_q[2*i],
          ref_g_s1_val_q[2*i],
          ref_g_s1_act_q[2*i+1],
          ref_g_s1_val_q[2*i+1]
        );
      end
      g_s3_act_next = ref_g_s2_act_q[0] || ref_g_s2_act_q[1];
      g_s3_val_next = ref_red_comb64(red_op_exp_q, ref_g_s2_act_q[0], ref_g_s2_val_q[0],
                                     ref_g_s2_act_q[1], ref_g_s2_val_q[1]);
    end

    logic [63:0] ref_g_acc_next_comb;
    always_comb begin
      logic [63:0] acc_in;
      acc_in = ref_g_first_q[4] ? red_seed_ext_q : ref_g_acc_q;
      ref_g_acc_next_comb =
          ref_red_comb64(red_op_exp_q, 1'b1, acc_in, ref_g_s3_act_q, ref_g_s3_val_q);
    end

    // Associativity of ref_red_comb64 across bitwise and min/max ops
    // (modular 64-bit addition is associative in Z/2^64Z).
    wire [63:0] assoc_ab = ref_red_comb64(red_op_exp_q, arb_act[0], arb_a, arb_act[1], arb_b);
    wire [63:0] assoc_lhs = ref_red_comb64(
        red_op_exp_q, arb_act[0] || arb_act[1], assoc_ab, arb_act[2], arb_c
    );
    wire [63:0] assoc_bc = ref_red_comb64(red_op_exp_q, arb_act[1], arb_b, arb_act[2], arb_c);
    wire [63:0] assoc_rhs = ref_red_comb64(
        red_op_exp_q, arb_act[0], arb_a, arb_act[1] || arb_act[2], assoc_bc
    );

    always @(posedge i_clk) begin
      if (i_rst) begin
        gold_raddr_d1_q <= '0;
        gold_raddr_d2_q <= '0;
        gold_r1_beat_q <= 7'd0;
        gold_ex_beat_q <= 7'd0;
        ref_g_ingested_q <= 1'b0;
        ref_g_last_beat_q <= 7'd0;
        ref_g_v_q <= 5'd0;
        ref_g_first_q <= 5'd0;
        ref_g_last_q <= 5'd0;
        ref_g_s0_word_q <= 64'd0;
        ref_g_s0_act_q <= 8'd0;
        ref_g_se_act_q <= 8'd0;
        ref_g_se_val_q <= '0;
        ref_g_s1_act_q <= 4'd0;
        ref_g_s1_val_q <= '0;
        ref_g_s2_act_q <= 2'd0;
        ref_g_s2_val_q <= '0;
        ref_g_s3_act_q <= 1'b0;
        ref_g_s3_val_q <= 64'd0;
        ref_g_acc_valid_q <= 1'b0;
        ref_g_o_valid_q <= 1'b0;
        ref_g_o_last_q <= 1'b0;
        ref_g_acc_q <= 64'd0;
        ref_g_o_acc_q <= 64'd0;
        ref_g_final_cut_q <= 64'd0;
      end else begin
        gold_raddr_d1_q <= gold.o_raddr;
        gold_raddr_d2_q <= gold_raddr_d1_q;
        gold_r1_beat_q  <= gold.rd_beat_q;
        gold_ex_beat_q  <= gold_r1_beat_q;
        if (master_pre_launch) begin
          ref_g_ingested_q  <= 1'b0;
          ref_g_last_beat_q <= 7'd0;
          ref_g_v_q         <= 5'd0;
          ref_g_first_q     <= 5'd0;
          ref_g_last_q      <= 5'd0;
          ref_g_acc_valid_q <= 1'b0;
          ref_g_o_valid_q   <= 1'b0;
          ref_g_o_last_q    <= 1'b0;
        end else if (red_txn_q) begin
          ref_g_v_q[0] <= gold.red_read_q[1];
          ref_g_first_q[0] <= gold.red_read_q[1] && (gold_ex_beat_q == 7'd0);
          ref_g_last_q[0] <= gold.red_read_q[1] && (gold_ex_beat_q == gold.rd_last_q);
          ref_g_s0_word_q <= g_in_word;
          ref_g_s0_act_q <= g_in_act8;
          for (int k = 1; k < 5; k++) begin
            ref_g_v_q[k] <= ref_g_v_q[k-1];
            ref_g_first_q[k] <= ref_g_first_q[k-1];
            ref_g_last_q[k] <= ref_g_last_q[k-1];
          end
          ref_g_se_act_q <= g_se_act_next;
          ref_g_se_val_q <= g_se_val_next;
          ref_g_s1_act_q <= g_s1_act_next;
          ref_g_s1_val_q <= g_s1_val_next;
          ref_g_s2_act_q <= g_s2_act_next;
          ref_g_s2_val_q <= g_s2_val_next;
          ref_g_s3_act_q <= g_s3_act_next;
          ref_g_s3_val_q <= g_s3_val_next;
          if (gold.red_read_q[1]) begin
            ref_g_ingested_q  <= 1'b1;
            ref_g_last_beat_q <= gold_ex_beat_q;
          end
          ref_g_o_valid_q <= ref_g_v_q[4];
          ref_g_o_last_q  <= ref_g_v_q[4] && ref_g_last_q[4];
          if (ref_g_v_q[4]) begin
            ref_g_acc_valid_q <= 1'b1;
            ref_g_acc_q <= ref_g_acc_next_comb;
            ref_g_o_acc_q <= ref_red_cut64(
                ref_g_acc_next_comb, red_op_exp_q, vec_pkg::sew_e'(red_sew_q)
            );
          end
          if (ref_g_o_last_q) ref_g_final_cut_q <= ref_g_o_acc_q;
          if (gold.state == 5'd0 && gold.we_q) begin
            ref_g_ingested_q  <= 1'b0;
            ref_g_acc_valid_q <= 1'b0;
            ref_g_o_valid_q   <= 1'b0;
            ref_g_o_last_q    <= 1'b0;
          end
        end
      end
    end

    wire [6:0] g_mul_v = {
      gold.u_mul.o_valid,
      gold.u_mul.s2_valid,
      gold.u_mul.pv[2],
      gold.u_mul.pv[1],
      gold.u_mul.pv[0],
      gold.u_mul.sa_valid,
      gold.u_mul.s0_valid
    };
    wire [5:0] g_red_v = {
      gold.u_red.o_valid,
      gold.u_red.gen_l1.s3_valid,
      gold.u_red.gen_l1.s2_valid,
      gold.u_red.gen_l1.s1_valid,
      gold.u_red.gen_l1.se_valid,
      gold.u_red.gen_l1.s0_valid
    };
    wire [4:0] g_fix_v = {
      gold.u_fixed.o_valid, gold.u_fixed.v3, gold.u_fixed.v2, gold.u_fixed.v1, gold.u_fixed.v0
    };
    wire [2:0] g_msk_v = {gold.u_mask.o_valid, gold.u_mask.s1_valid, gold.u_mask.s0_valid};

    always_comb begin
      logic sgn;
      logic [7:0][63:0] se_v;
      logic [3:0][63:0] s1_v;
      logic [1:0][63:0] s2_v;
      sgn  = ref_red_signed(red_op_exp_q);
      se_v = '0;
      s1_v = '0;
      s2_v = '0;
      if (seen) begin
        assert (gold.gm_read_q == 2'd0 && gold.gm_valid_q == 7'd0);
        assert (g_mul_v == 7'd0 && g_msk_v == 3'd0 && g_fix_v == 5'd0);
        assert (!gold.u_div.busy_q && !gold.u_div.o_valid);
        assert (!gold.mul_lane_valid && !gold.u_mask.i_valid &&
                !gold.u_fixed.i_valid && !gold.u_div.i_valid && !gold.o_sat);
        assert (int_age_q <= 2'd2);
        if (gold.state == 5'd1) assert (int_age_q == 2'd0);
        if (!gold.o_idle && int_age_q == 2'd0) assert (gold.state == 5'd1);
        if (!gold.o_idle && int_age_q == 2'd1)
          assert ((gold.state inside {5'd27, 5'd28}) && !gold.red_read_q[1]);

        if (!red_txn_q) begin
          assert (gold.state inside {5'd0, 5'd1});
          assert (!gold.we_q && !ref_g_ingested_q);
          assert (ref_g_v_q == 5'd0 && !ref_g_o_valid_q && !ref_g_o_last_q && !ref_g_acc_valid_q);
          assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 &&
                  gold.final_read_q == 9'd0 && g_red_v == 6'd0);
          if (gold.state == 5'd1) begin
            assert (gold.insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(gold.insn_q));
            assert (gold.reduce_op && !gold.grp_mul_op);
            assert (gold.lmul_q != 3'd4 && !(gold.wide_reduce && gold.sew_q == 2'd3));
            assert (gold.vl_q <= (16'(VLEN) >> gold.sew_q));
            assert (gold.rd_first_q && gold.rd_beat_q == 7'd0 && gold.raddr_q[3] == 5'd0);
            if (gold.body) assert (gold.rd_red && gold.last_beat < 7'(MaxGoldBeats));
          end
        end else begin
          assert (int_age_q >= 2'd1 && !gold.o_idle);
          if (!i_rst) assert (!gold.accept);
          if (|arb_act && red_op_exp_q != vec_pkg::VR_SUM &&
              red_op_exp_q != vec_pkg::VR_WSUMU && red_op_exp_q != vec_pkg::VR_WSUM)
            assert (assoc_lhs == assoc_rhs);
          assert (red_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(red_insn_q));
          assert (red_lmul_q != 3'd4 && !(red_wide_exp_q && red_sew_q == 2'd3));
          assert (red_vl_q != 16'd0 && red_vl_q <= (16'(VLEN) >> red_sew_q) &&
                  red_vstart_q < red_vl_q);
          assert (red_be_exp_q ==
                  Bytes'((8'd1 << (4'd1 << (red_sew_q + 2'(red_wide_exp_q)))) - 8'd1));
          assert (red_seed_ext_q == ref_red_ext_init(
              vrf_seed_q, red_op_exp_q, vec_pkg::sew_e'(red_sew_q)
          ));
          assert (gold.reduce_op && gold.wide_reduce == red_wide_exp_q);
          assert (gold.insn_q == red_insn_q && gold.sew_q == red_sew_q &&
                  gold.lmul_q == red_lmul_q && gold.vl_q == red_vl_q &&
                  gold.vstart_q == red_vstart_q && gold.rd.red_op == red_op_exp_q);
          assert (gold.raddr_q[1] == red_vs1_exp_q && gold.raddr_q[2] == red_vd_exp_q &&
                  gold.raddr_q[3] == 5'd0);
          assert (gold.rd_last_q == 7'((red_vl_q - 16'd1) >> (3 - red_sew_q)));
          assert (gold.rd_last_q < 7'(MaxGoldBeats));

          assert (gold.state inside {5'd0, 5'd27, 5'd28});
          if (gold.state == 5'd27) begin
            assert (!gold.we_q && gold.final_read_q == 9'd0 && gold.red_last_sr_q == 6'd0);
            assert (gold.rd_beat_q >= 7'd1 && gold.rd_beat_q <= gold.rd_last_q && !gold.rd_first_q);
            assert (gold.raddr_q[0] == red_vs2_exp_q + 5'(gold.rd_beat_q >> LaneBits));
            assert (gold.red_read_q[0] && (gold_r1_beat_q + 7'd1 == gold.rd_beat_q) &&
                    !gold.r1_q.last);
            if (gold.red_read_q[1])
              assert ((gold_ex_beat_q + 7'd1 == gold_r1_beat_q) && !gold.ex_q.last);
          end else if (gold.state == 5'd28) begin
            assert (!gold.we_q && $onehot(gold.final_read_q[7:0]) && !gold.final_read_q[8]);
            if (gold.final_read_q[0]) begin
              assert (gold.red_read_q[0] && gold_r1_beat_q == gold.rd_last_q && gold.r1_q.last);
              if (gold.red_read_q[1])
                assert ((gold_ex_beat_q + 7'd1 == gold_r1_beat_q) && !gold.ex_q.last);
              assert (gold.red_last_sr_q == 6'd0);
            end else if (gold.final_read_q[1]) begin
              assert (gold.red_read_q == 2'b10 && gold_ex_beat_q == gold.rd_last_q &&
                      gold.ex_q.last && gold.red_last_sr_q == 6'd0);
            end else begin
              assert (gold.red_read_q == 2'b00);
              for (int k = 0; k < 6; k++) begin
                if (gold.final_read_q[k+2]) begin
                  assert (gold.red_last_sr_q == (6'd1 << k) && g_red_v[k]);
                  for (int j = 0; j < k; j++) assert (!g_red_v[j]);
                  assert (gold.red_vd_q[k] == red_vd_exp_q &&
                          gold.red_be_q[k] == red_be_exp_q[7:0]);
                end
              end
            end
          end else begin
            // Uncut gold writeback check against independent reference.
            assert (gold.we_q && gold.final_read_q == 9'h100);
            assert (gold.red_read_q == 2'd0 && gold.red_last_sr_q == 6'd0 && g_red_v == 6'd0);
            assert (ref_g_ingested_q && ref_g_last_beat_q == gold.rd_last_q);
            assert (gold.o_waddr == red_vd_exp_q && gold.o_wbe == red_be_exp_q);
            assert (gold.o_wdata == VLEN'(ref_g_final_cut_q));
            for (int b = 0; b < Bytes; b++) begin
              if (gold.o_wbe[b]) assert (gold.o_wdata[8*b+:8] == ref_g_final_cut_q[8*b+:8]);
            end
          end

          if (gold.red_read_q[0]) begin
            assert (gold_r1_beat_q <= gold.rd_last_q);
            assert (gold_raddr_d1_q[0] == red_vs2_exp_q + 5'(gold_r1_beat_q >> LaneBits));
            assert (gold_raddr_d1_q[1] == red_vs1_exp_q && gold_raddr_d1_q[3] == 5'd0);
            assert (gold.r1_q.first == (gold_r1_beat_q == 7'd0));
            assert (gold.r1_q.last == (gold_r1_beat_q == gold.rd_last_q));
            assert (gold.r1_q.lane == gold_r1_beat_q[LaneBits-1:0]);
            assert (gold.r1_q.base == (16'(gold_r1_beat_q) << (3 - red_sew_q)));
            assert (gold.r1_q.vd == red_vd_exp_q && gold.r1_q.sew == red_sew_q &&
                    gold.r1_q.wide == red_wide_exp_q && gold.r1_q.vm == red_insn_q[25] &&
                    gold.r1_q.vl == red_vl_q && gold.r1_q.start == red_vstart_q &&
                    gold.r1_q.red_op == red_op_exp_q);
          end
          if (gold.red_read_q[1]) begin
            assert (int_age_q == 2'd2 && gold_ex_beat_q <= gold.rd_last_q);
            assert (gold_raddr_d2_q[0] == red_vs2_exp_q + 5'(gold_ex_beat_q >> LaneBits));
            assert (gold_raddr_d2_q[1] == red_vs1_exp_q && gold_raddr_d2_q[3] == 5'd0);
            assert (gold.u_red.i_word == g_in_word && gold.u_red.i_act == g_in_act8);
            if (gold.ex_q.first) assert (gold.u_red.i_init == vrf_seed_q);
            assert (gold.ex_q.first == (gold_ex_beat_q == 7'd0));
            assert (gold.ex_q.last == (gold_ex_beat_q == gold.rd_last_q));
            assert (gold.ex_q.lane == gold_ex_beat_q[LaneBits-1:0]);
            assert (gold.ex_q.base == (16'(gold_ex_beat_q) << (3 - red_sew_q)));
            assert (gold.ex_q.vd == red_vd_exp_q && gold.ex_q.sew == red_sew_q &&
                    gold.ex_q.wide == red_wide_exp_q && gold.ex_q.vm == red_insn_q[25] &&
                    gold.ex_q.vl == red_vl_q && gold.ex_q.start == red_vstart_q &&
                    gold.ex_q.red_op == red_op_exp_q);
          end

          if (!ref_g_ingested_q) begin
            if (gold.red_read_q[1])
              assert (gold_ex_beat_q == 7'd0);
              else assert (gold.red_read_q == 2'b01 && gold_r1_beat_q == 7'd0);
            assert (ref_g_v_q == 5'd0 && !ref_g_o_valid_q && !ref_g_o_last_q && !ref_g_acc_valid_q);
          end else begin
            assert (!gold.red_read_q[0] || gold.red_read_q[1]);
            assert (ref_g_last_beat_q <= gold.rd_last_q);
            assert (gold.mask0_q == vrf_mask_q);
            assert (gold.regs_q[0] == vrf_src_q[ref_g_last_beat_q[LaneBits+:3]]);
            if (gold.red_read_q[1])
              assert (gold_ex_beat_q == ref_g_last_beat_q + 7'd1);
              else assert (ref_g_last_beat_q == gold.rd_last_q);
          end

          assert (ref_g_v_q == g_red_v[4:0] && ref_g_o_valid_q == g_red_v[5] &&
                  ref_g_o_last_q == gold.red_last_sr_q[5]);
          if (ref_g_o_last_q) assert (ref_g_o_valid_q && ref_g_acc_valid_q);
          if (gold.red_read_q[1] && gold_ex_beat_q != 7'd0) assert (ref_g_v_q[0]);
          for (int k = 0; k < 5; k++) begin
            assert (ref_g_last_q[k] == gold.red_last_sr_q[k]);
            if (ref_g_last_q[k]) assert (ref_g_v_q[k]);
            if (ref_g_v_q[k] && !ref_g_first_q[k]) begin
              if (k < 4)
                assert (ref_g_v_q[k+1]);
                else assert (ref_g_acc_valid_q);
            end
          end

          // Per-node coupling of uncut gold.u_red (gen_l1) to independent ref.
          if (ref_g_v_q[0]) begin
            assert (gold.u_red.gen_l1.s0_first == ref_g_first_q[0] &&
                    gold.u_red.gen_l1.s0_op == red_op_exp_q &&
                    gold.u_red.gen_l1.s0_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_g_first_q[0]) assert (gold.u_red.gen_l1.s0_init == vrf_seed_q);
            assert (gold.u_red.gen_l1.s0_word == ref_g_s0_word_q &&
                    gold.u_red.gen_l1.s0_act == ref_g_s0_act_q);
          end
          if (ref_g_v_q[1]) begin
            assert (gold.u_red.gen_l1.se_first == ref_g_first_q[1] &&
                    gold.u_red.gen_l1.se_op == red_op_exp_q &&
                    gold.u_red.gen_l1.se_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_g_first_q[1]) assert (gold.u_red.gen_l1.se_init == red_seed_ext_q);
            assert (gold.u_red.gen_l1.se_act == ref_g_se_act_q);
            se_v[0] = gold.u_red.gen_l1.se_e0;
            se_v[1] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e1)) : 64'(gold.u_red.gen_l1.se_e1);
            se_v[2] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e2)) : 64'(gold.u_red.gen_l1.se_e2);
            se_v[3] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e3)) : 64'(gold.u_red.gen_l1.se_e3);
            se_v[4] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e4)) : 64'(gold.u_red.gen_l1.se_e4);
            se_v[5] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e5)) : 64'(gold.u_red.gen_l1.se_e5);
            se_v[6] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e6)) : 64'(gold.u_red.gen_l1.se_e6);
            se_v[7] = sgn ? 64'($signed(gold.u_red.gen_l1.se_e7)) : 64'(gold.u_red.gen_l1.se_e7);
            for (int k = 0; k < 8; k++) begin
              if (ref_g_se_act_q[k]) assert (se_v[k] == ref_g_se_val_q[k]);
            end
          end
          if (ref_g_v_q[2]) begin
            assert (gold.u_red.gen_l1.s1_first == ref_g_first_q[2] &&
                    gold.u_red.gen_l1.s1_op == red_op_exp_q &&
                    gold.u_red.gen_l1.s1_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_g_first_q[2]) assert (gold.u_red.gen_l1.s1_init == red_seed_ext_q);
            assert (gold.u_red.gen_l1.s1_act == ref_g_s1_act_q);
            s1_v[0] = gold.u_red.gen_l1.s1_l0;
            s1_v[1] = sgn ? 64'($signed(gold.u_red.gen_l1.s1_l1)) : 64'(gold.u_red.gen_l1.s1_l1);
            s1_v[2] = sgn ? 64'($signed(gold.u_red.gen_l1.s1_l2)) : 64'(gold.u_red.gen_l1.s1_l2);
            s1_v[3] = sgn ? 64'($signed(gold.u_red.gen_l1.s1_l3)) : 64'(gold.u_red.gen_l1.s1_l3);
            for (int k = 0; k < 4; k++) begin
              if (ref_g_s1_act_q[k]) assert (s1_v[k] == ref_g_s1_val_q[k]);
            end
          end
          if (ref_g_v_q[3]) begin
            assert (gold.u_red.gen_l1.s2_first == ref_g_first_q[3] &&
                    gold.u_red.gen_l1.s2_op == red_op_exp_q &&
                    gold.u_red.gen_l1.s2_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_g_first_q[3]) assert (gold.u_red.gen_l1.s2_init == red_seed_ext_q);
            assert (gold.u_red.gen_l1.s2_act == ref_g_s2_act_q);
            s2_v[0] = gold.u_red.gen_l1.s2_l0;
            s2_v[1] = sgn ? 64'($signed(gold.u_red.gen_l1.s2_l1)) : 64'(gold.u_red.gen_l1.s2_l1);
            for (int k = 0; k < 2; k++) begin
              if (ref_g_s2_act_q[k]) assert (s2_v[k] == ref_g_s2_val_q[k]);
            end
          end
          if (ref_g_v_q[4]) begin
            assert (gold.u_red.gen_l1.s3_first == ref_g_first_q[4] &&
                    gold.u_red.gen_l1.s3_op == red_op_exp_q &&
                    gold.u_red.gen_l1.s3_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_g_first_q[4]) assert (gold.u_red.gen_l1.s3_init == red_seed_ext_q);
            assert (gold.u_red.gen_l1.s3_act == ref_g_s3_act_q);
            if (ref_g_s3_act_q) assert (gold.u_red.gen_l1.s3_word == ref_g_s3_val_q);
          end
          if (ref_g_acc_valid_q) assert (gold.u_red.gen_l1.acc_q == ref_g_acc_q);
          if (ref_g_o_valid_q) assert (gold.u_red.o_acc == ref_g_o_acc_q);
        end
      end
    end
  end

  // -------------------------------------------------------------------------
  // 4. DUT (LANES=2/4) concrete instance + independent reference (SIDE=1 or 2)
  // -------------------------------------------------------------------------
  if (HasDut) begin : g_dut
    logic [3:0][4:0] dut_raddr_d1_q, dut_raddr_d2_q;
    localparam bit FreeSource = SIDE == 1 && VLEN == 512;
    wire [4:0] d_off = dut_raddr_d2_q[0] - red_vs2_exp_q;
    logic [3:0][VLEN-1:0] dut_rdata;
    always_comb begin
      dut_rdata = dut_noise;
      if (red_txn_q && int_age_q == 2'd2) begin
        // On VLEN=512 odd beats (lane[0]==1), force noise on dut_rdata[0] so the
        // proof verifies dut uses its saved regs_q[0] high half rather than i_rdata[0].
        // On non-first beats, force noise on ports 1 and 3 so the proof verifies
        // dut only samples seed/mask on beat 0 and reuses saved mask0_q thereafter.
        if (!FreeSource && d_off < 5'd8 &&
            !(RedRegShift != 0 && dut.red_read_q[1] && dut.ex_q.lane[0]))
          dut_rdata[0] = vrf_src_q[d_off[2:0]];
        if (dut_raddr_d2_q[1] == red_vs1_exp_q && dut.red_read_q[1] && dut.ex_q.first)
          dut_rdata[1] = {dut_noise[1][VLEN-1:64], vrf_seed_q};
        if (dut_raddr_d2_q[3] == 5'd0 && dut.red_read_q[1] && dut.ex_q.first)
          dut_rdata[3] = vrf_mask_q;
      end
    end

    vec_int_exec #(
        .VLEN(VLEN),
        .STREAM_ISSUE(1'b0)
    ) dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_insn,
        .i_sew,
        .i_lmul,
        .i_vl,
        .i_vstart,
        .i_scalar,
        .i_vxrm,
        .i_rdata(dut_rdata)
    );

    if (SIDE == 1) begin : g_dut_master
      assign master_idle       = dut.o_idle;
      assign master_accept     = dut.accept;
      assign master_pre_launch = (dut.state == 6'd1) && dut.reduce_op && dut.body;
      assign master_done       = (dut.state == 6'd0) && dut.we_q;
      assign master_insn_q     = dut.insn_q;
      assign master_sew_q      = dut.sew_q;
      assign master_lmul_q     = dut.lmul_q;
      assign master_vl_q       = dut.vl_q;
      assign master_vstart_q   = dut.vstart_q;
      assign master_vd_q       = dut.raddr_q[2];
      assign master_vs1_q      = dut.raddr_q[1];
      assign master_vs2_q      = dut.raddr_q[0];
      assign master_wide_q     = dut.wide_reduce;
      assign master_op_q       = dut.rd.red_op;
    end

    logic [6:0] dut_r1_beat_q, dut_ex_beat_q;
    // The address, ordering, two-cycle delay and half below are assertions.
    // Let the response vary on every edge. Save the entire even response
    // in the reference and use its top half on the odd beat. In particular
    // the data on the live port during that odd beat is independent.
    logic [VLEN-1:0] ref_source_q;
    always @(posedge i_clk)
      if (dut.red_read_q[1] && !dut_ex_beat_q[0])
        ref_source_q <= dut_noise[0];
    logic ref_d_ingested_q;
    logic [6:0] ref_d_last_beat_q;
    logic [4:0] ref_d_v_q, ref_d_first_q, ref_d_last_q;
    logic [15:0] ref_d_se_act_q;
    logic [15:0][63:0] ref_d_se_val_q;
    logic [7:0] ref_d_s1_act_q;
    logic [7:0][63:0] ref_d_s1_val_q;
    logic [3:0] ref_d_s2_act_q;
    logic [3:0][63:0] ref_d_s2_val_q;
    logic [1:0] ref_d_s3_act_q;
    logic [1:0][63:0] ref_d_s3_val_q;
    logic ref_d_s4_act_q;
    logic [63:0] ref_d_s4_val_q;
    logic ref_d_acc_valid_q, ref_d_o_valid_q, ref_d_o_last_q;
    logic [63:0] ref_d_acc_q, ref_d_o_acc_q, ref_d_final_cut_q;
    logic red_dut_wrote_q;
    logic [4:0] red_dut_waddr_q;
    logic [Bytes-1:0] red_dut_wbe_q;
    logic [VLEN-1:0] red_dut_wdata_q;

    wire [2:0] d_stages_cur = ref_red_stages(red_sew_q);
    wire [6:0] gold_rd_last_exp = 7'((red_vl_q - 16'd1) >> (3 - red_sew_q));

    // Width-matched reference combine helpers for LANES=4 narrow upper-tree
    // stages; coupled to 64-bit ref_red_comb64 by universal widening lemmas below.
    function automatic logic [9:0] ref_red_comb10(input vec_pkg::red_op_e op, input logic a_act,
                                                  input logic [9:0] a, input logic b_act,
                                                  input logic [9:0] b);
      logic sgn, want_max, lt, take_b;
      logic [9:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[9] ^ sgn, a[8:0]};
      bk = {b[9] ^ sgn, b[8:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb10 = b;
      else if (!b_act) ref_red_comb10 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb10 = a & b;
          vec_pkg::VR_OR: ref_red_comb10 = a | b;
          vec_pkg::VR_XOR: ref_red_comb10 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb10 = take_b ? b : a;
          default: ref_red_comb10 = a + b;
        endcase
      end
    endfunction

    function automatic logic [16:0] ref_red_comb17(input vec_pkg::red_op_e op, input logic a_act,
                                                   input logic [16:0] a, input logic b_act,
                                                   input logic [16:0] b);
      logic sgn, want_max, lt, take_b;
      logic [16:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[16] ^ sgn, a[15:0]};
      bk = {b[16] ^ sgn, b[15:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb17 = b;
      else if (!b_act) ref_red_comb17 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb17 = a & b;
          vec_pkg::VR_OR: ref_red_comb17 = a | b;
          vec_pkg::VR_XOR: ref_red_comb17 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb17 = take_b ? b : a;
          default: ref_red_comb17 = a + b;
        endcase
      end
    endfunction

    function automatic logic [17:0] ref_red_comb18(input vec_pkg::red_op_e op, input logic a_act,
                                                   input logic [17:0] a, input logic b_act,
                                                   input logic [17:0] b);
      logic sgn, want_max, lt, take_b;
      logic [17:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[17] ^ sgn, a[16:0]};
      bk = {b[17] ^ sgn, b[16:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb18 = b;
      else if (!b_act) ref_red_comb18 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb18 = a & b;
          vec_pkg::VR_OR: ref_red_comb18 = a | b;
          vec_pkg::VR_XOR: ref_red_comb18 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb18 = take_b ? b : a;
          default: ref_red_comb18 = a + b;
        endcase
      end
    endfunction

    function automatic logic [18:0] ref_red_comb19(input vec_pkg::red_op_e op, input logic a_act,
                                                   input logic [18:0] a, input logic b_act,
                                                   input logic [18:0] b);
      logic sgn, want_max, lt, take_b;
      logic [18:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[18] ^ sgn, a[17:0]};
      bk = {b[18] ^ sgn, b[17:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb19 = b;
      else if (!b_act) ref_red_comb19 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb19 = a & b;
          vec_pkg::VR_OR: ref_red_comb19 = a | b;
          vec_pkg::VR_XOR: ref_red_comb19 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb19 = take_b ? b : a;
          default: ref_red_comb19 = a + b;
        endcase
      end
    endfunction

    function automatic logic [32:0] ref_red_comb33(input vec_pkg::red_op_e op, input logic a_act,
                                                   input logic [32:0] a, input logic b_act,
                                                   input logic [32:0] b);
      logic sgn, want_max, lt, take_b;
      logic [32:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[32] ^ sgn, a[31:0]};
      bk = {b[32] ^ sgn, b[31:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb33 = b;
      else if (!b_act) ref_red_comb33 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb33 = a & b;
          vec_pkg::VR_OR: ref_red_comb33 = a | b;
          vec_pkg::VR_XOR: ref_red_comb33 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb33 = take_b ? b : a;
          default: ref_red_comb33 = a + b;
        endcase
      end
    endfunction

    function automatic logic [33:0] ref_red_comb34(input vec_pkg::red_op_e op, input logic a_act,
                                                   input logic [33:0] a, input logic b_act,
                                                   input logic [33:0] b);
      logic sgn, want_max, lt, take_b;
      logic [33:0] ak, bk;
      sgn = (op == vec_pkg::VR_MIN) || (op == vec_pkg::VR_MAX);
      want_max = (op == vec_pkg::VR_MAXU) || (op == vec_pkg::VR_MAX);
      ak = {a[33] ^ sgn, a[32:0]};
      bk = {b[33] ^ sgn, b[32:0]};
      lt = ak < bk;
      take_b = want_max ? lt : !lt;
      if (!a_act) ref_red_comb34 = b;
      else if (!b_act) ref_red_comb34 = a;
      else begin
        case (op)
          vec_pkg::VR_AND: ref_red_comb34 = a & b;
          vec_pkg::VR_OR: ref_red_comb34 = a | b;
          vec_pkg::VR_XOR: ref_red_comb34 = a ^ b;
          vec_pkg::VR_MINU, vec_pkg::VR_MIN, vec_pkg::VR_MAXU, vec_pkg::VR_MAX:
          ref_red_comb34 = take_b ? b : a;
          default: ref_red_comb34 = a + b;
        endcase
      end
    endfunction

    logic [RedLanes-1:0][63:0] w64;
    logic [RedLanes-1:0][7:0] d_in_lane_act8;
    logic [RedActW-1:0] d_in_act;
    logic [15:0] d_in_se_act;
    logic [15:0][63:0] d_in_se_val;
    always_comb begin
      logic sgn, b0_a, b1_a;
      logic [9:0] b0_10, b1_10, r10;
      sgn = ref_red_signed(red_op_exp_q);
      b0_a = 1'b0;
      b1_a = 1'b0;
      b0_10 = 10'd0;
      b1_10 = 10'd0;
      r10 = 10'd0;
      d_in_act = '0;
      d_in_se_act = 16'd0;
      d_in_se_val = '0;
      for (int l = 0; l < RedLanes; l++) begin
        logic [6:0] b64;
        b64 = (dut_ex_beat_q << RedLaneBits) | 7'(l);
        if (FreeSource)
          w64[l] =
              dut_ex_beat_q[0] ? ref_source_q[VLEN-64*RedLanes+64*l+:64] : dut_noise[0][64*l+:64];
        else w64[l] = ref_lane_word64(b64, vrf_src_q);
        d_in_lane_act8[l] =
            ref_lane_act8(b64, red_sew_q, red_vl_q, red_vstart_q, red_insn_q[25], vrf_mask_q);
        d_in_act |= RedActW'(d_in_lane_act8[l]) << ((8 * l) >> red_sew_q);
      end
      if (RedLanes == 2) begin
        case (red_sew_q)
          2'd0: begin
            for (int l = 0; l < 2; l++) begin
              for (int k = 0; k < 8; k++) begin
                d_in_se_act[8*l+k] = d_in_lane_act8[l][k];
                d_in_se_val[8*l+k] = ref_red_ext_elem({56'd0, w64[l][8*k+:8]}, vec_pkg::SEW8, sgn);
              end
            end
          end
          2'd1: begin
            for (int l = 0; l < 2; l++) begin
              for (int k = 0; k < 4; k++) begin
                d_in_se_act[4*l+k] = d_in_lane_act8[l][k];
                d_in_se_val[4*l+k] =
                    ref_red_ext_elem({48'd0, w64[l][16*k+:16]}, vec_pkg::SEW16, sgn);
              end
            end
          end
          2'd2: begin
            for (int l = 0; l < 2; l++) begin
              for (int k = 0; k < 2; k++) begin
                d_in_se_act[2*l+k] = d_in_lane_act8[l][k];
                d_in_se_val[2*l+k] =
                    ref_red_ext_elem({32'd0, w64[l][32*k+:32]}, vec_pkg::SEW32, sgn);
              end
            end
          end
          default: begin
            for (int l = 0; l < 2; l++) begin
              d_in_se_act[l] = d_in_lane_act8[l][0];
              d_in_se_val[l] = w64[l];
            end
          end
        endcase
      end else begin
        case (red_sew_q)
          2'd0: begin
            for (int l = 0; l < 4; l++) begin
              for (int k = 0; k < 4; k++) begin
                b0_a = d_in_lane_act8[l][2*k];
                b1_a = d_in_lane_act8[l][2*k+1];
                b0_10 = sgn ? 10'($signed(w64[l][16*k+:8])) : 10'(w64[l][16*k+:8]);
                b1_10 = sgn ? 10'($signed(w64[l][16*k+8+:8])) : 10'(w64[l][16*k+8+:8]);
                r10 = ref_red_comb10(red_op_exp_q, b0_a, b0_10, b1_a, b1_10);
                d_in_se_act[4*l+k] = b0_a || b1_a;
                d_in_se_val[4*l+k] = sgn ? 64'($signed(r10)) : 64'(r10);
              end
            end
          end
          2'd1: begin
            for (int l = 0; l < 4; l++) begin
              for (int k = 0; k < 4; k++) begin
                d_in_se_act[4*l+k] = d_in_lane_act8[l][k];
                d_in_se_val[4*l+k] =
                    ref_red_ext_elem({48'd0, w64[l][16*k+:16]}, vec_pkg::SEW16, sgn);
              end
            end
          end
          2'd2: begin
            for (int l = 0; l < 4; l++) begin
              for (int k = 0; k < 2; k++) begin
                d_in_se_act[2*l+k] = d_in_lane_act8[l][k];
                d_in_se_val[2*l+k] =
                    ref_red_ext_elem({32'd0, w64[l][32*k+:32]}, vec_pkg::SEW32, sgn);
              end
            end
          end
          default: begin
            for (int l = 0; l < 4; l++) begin
              d_in_se_act[l] = d_in_lane_act8[l][0];
              d_in_se_val[l] = w64[l];
            end
          end
        endcase
      end
    end

    logic [7:0] d_s1_act_next;
    logic [7:0][63:0] d_s1_val_next;
    logic [3:0] d_s2_act_next;
    logic [3:0][63:0] d_s2_val_next;
    logic [1:0] d_s3_act_next;
    logic [1:0][63:0] d_s3_val_next;
    logic d_s4_act_next;
    logic [63:0] d_s4_val_next;
    always_comb begin
      logic sgn;
      sgn = ref_red_signed(red_op_exp_q);
      if (RedLanes == 2) begin
        for (int i = 0; i < 8; i++) begin
          d_s1_act_next[i] = ref_d_se_act_q[2*i] || ref_d_se_act_q[2*i+1];
          d_s1_val_next[i] = ref_red_comb64(
            red_op_exp_q,
            ref_d_se_act_q[2*i],
            ref_d_se_val_q[2*i],
            ref_d_se_act_q[2*i+1],
            ref_d_se_val_q[2*i+1]
          );
        end
        for (int i = 0; i < 4; i++) begin
          d_s2_act_next[i] = ref_d_s1_act_q[2*i] || ref_d_s1_act_q[2*i+1];
          d_s2_val_next[i] = ref_red_comb64(
            red_op_exp_q,
            ref_d_s1_act_q[2*i],
            ref_d_s1_val_q[2*i],
            ref_d_s1_act_q[2*i+1],
            ref_d_s1_val_q[2*i+1]
          );
        end
        for (int i = 0; i < 2; i++) begin
          d_s3_act_next[i] = ref_d_s2_act_q[2*i] || ref_d_s2_act_q[2*i+1];
          d_s3_val_next[i] = ref_red_comb64(
            red_op_exp_q,
            ref_d_s2_act_q[2*i],
            ref_d_s2_val_q[2*i],
            ref_d_s2_act_q[2*i+1],
            ref_d_s2_val_q[2*i+1]
          );
        end
        d_s4_act_next = ref_d_s3_act_q[0] || ref_d_s3_act_q[1];
        d_s4_val_next = ref_red_comb64(red_op_exp_q, ref_d_s3_act_q[0], ref_d_s3_val_q[0],
                                       ref_d_s3_act_q[1], ref_d_s3_val_q[1]);
      end else begin
        for (int i = 0; i < 8; i++) d_s1_act_next[i] = ref_d_se_act_q[2*i] || ref_d_se_act_q[2*i+1];
        for (int i = 0; i < 2; i++) begin
          d_s1_val_next[i] = ref_red_comb64(
            red_op_exp_q,
            ref_d_se_act_q[2*i],
            ref_d_se_val_q[2*i],
            ref_d_se_act_q[2*i+1],
            ref_d_se_val_q[2*i+1]
          );
        end
        for (int i = 2; i < 4; i++) begin
          logic [32:0] a33, b33, r33;
          a33 = sgn ? 33'($signed(ref_d_se_val_q[2*i][31:0])) : 33'(ref_d_se_val_q[2*i][31:0]);
          b33 = sgn ? 33'($signed(ref_d_se_val_q[2*i+1][31:0])) : 33'(ref_d_se_val_q[2*i+1][31:0]);
          r33 = ref_red_comb33(red_op_exp_q, ref_d_se_act_q[2*i], a33, ref_d_se_act_q[2*i+1], b33);
          d_s1_val_next[i] = sgn ? 64'($signed(r33)) : 64'(r33);
        end
        for (int i = 4; i < 8; i++) begin
          logic [16:0] a17, b17, r17;
          a17 = sgn ? 17'($signed(ref_d_se_val_q[2*i][15:0])) : 17'(ref_d_se_val_q[2*i][15:0]);
          b17 = sgn ? 17'($signed(ref_d_se_val_q[2*i+1][15:0])) : 17'(ref_d_se_val_q[2*i+1][15:0]);
          r17 = ref_red_comb17(red_op_exp_q, ref_d_se_act_q[2*i], a17, ref_d_se_act_q[2*i+1], b17);
          d_s1_val_next[i] = sgn ? 64'($signed(r17)) : 64'(r17);
        end

        for (int i = 0; i < 4; i++) d_s2_act_next[i] = ref_d_s1_act_q[2*i] || ref_d_s1_act_q[2*i+1];
        d_s2_val_next[0] = ref_red_comb64(red_op_exp_q, ref_d_s1_act_q[0], ref_d_s1_val_q[0],
                                          ref_d_s1_act_q[1], ref_d_s1_val_q[1]);
        begin
          logic [33:0] a34, b34, r34;
          a34 = sgn ? 34'($signed(ref_d_s1_val_q[2][32:0])) : 34'(ref_d_s1_val_q[2][32:0]);
          b34 = sgn ? 34'($signed(ref_d_s1_val_q[3][32:0])) : 34'(ref_d_s1_val_q[3][32:0]);
          r34 = ref_red_comb34(red_op_exp_q, ref_d_s1_act_q[2], a34, ref_d_s1_act_q[3], b34);
          d_s2_val_next[1] = sgn ? 64'($signed(r34)) : 64'(r34);
        end
        for (int i = 2; i < 4; i++) begin
          logic [17:0] a18, b18, r18;
          a18 = sgn ? 18'($signed(ref_d_s1_val_q[2*i][16:0])) : 18'(ref_d_s1_val_q[2*i][16:0]);
          b18 = sgn ? 18'($signed(ref_d_s1_val_q[2*i+1][16:0])) : 18'(ref_d_s1_val_q[2*i+1][16:0]);
          r18 = ref_red_comb18(red_op_exp_q, ref_d_s1_act_q[2*i], a18, ref_d_s1_act_q[2*i+1], b18);
          d_s2_val_next[i] = sgn ? 64'($signed(r18)) : 64'(r18);
        end

        d_s3_act_next[0] = ref_d_s2_act_q[0] || ref_d_s2_act_q[1];
        d_s3_act_next[1] = ref_d_s2_act_q[2] || ref_d_s2_act_q[3];
        begin
          logic [63:0] s2_l1_64;
          logic [18:0] a19, b19, r19;
          s2_l1_64 = sgn ? 64'($signed(ref_d_s2_val_q[1][33:0])) : 64'(ref_d_s2_val_q[1][33:0]);
          d_s3_val_next[0] = ref_red_comb64(red_op_exp_q, ref_d_s2_act_q[0], ref_d_s2_val_q[0],
                                            ref_d_s2_act_q[1], s2_l1_64);
          a19 = sgn ? 19'($signed(ref_d_s2_val_q[2][17:0])) : 19'(ref_d_s2_val_q[2][17:0]);
          b19 = sgn ? 19'($signed(ref_d_s2_val_q[3][17:0])) : 19'(ref_d_s2_val_q[3][17:0]);
          r19 = ref_red_comb19(red_op_exp_q, ref_d_s2_act_q[2], a19, ref_d_s2_act_q[3], b19);
          d_s3_val_next[1] = sgn ? 64'($signed(r19)) : 64'(r19);
        end

        d_s4_act_next = ref_d_s3_act_q[0] || ref_d_s3_act_q[1];
        begin
          logic [63:0] s3_l1_64;
          s3_l1_64 = sgn ? 64'($signed(ref_d_s3_val_q[1][18:0])) : 64'(ref_d_s3_val_q[1][18:0]);
          d_s4_val_next = ref_red_comb64(red_op_exp_q, ref_d_s3_act_q[0], ref_d_s3_val_q[0],
                                         ref_d_s3_act_q[1], s3_l1_64);
        end
      end
    end

    logic ref_d_exit_v, ref_d_exit_first, ref_d_exit_last, ref_d_exit_act;
    logic [63:0] ref_d_exit_val, ref_d_acc_next_comb;
    always_comb begin
      logic [63:0] acc_in;
      case (d_stages_cur)
        3'd3: begin
          ref_d_exit_v     = ref_d_v_q[1];
          ref_d_exit_first = ref_d_first_q[1];
          ref_d_exit_last  = ref_d_last_q[1];
          ref_d_exit_act   = ref_d_s1_act_q[0];
          ref_d_exit_val   = ref_d_s1_val_q[0];
        end
        3'd4: begin
          ref_d_exit_v     = ref_d_v_q[2];
          ref_d_exit_first = ref_d_first_q[2];
          ref_d_exit_last  = ref_d_last_q[2];
          ref_d_exit_act   = ref_d_s2_act_q[0];
          ref_d_exit_val   = ref_d_s2_val_q[0];
        end
        3'd5: begin
          ref_d_exit_v     = ref_d_v_q[3];
          ref_d_exit_first = ref_d_first_q[3];
          ref_d_exit_last  = ref_d_last_q[3];
          ref_d_exit_act   = ref_d_s3_act_q[0];
          ref_d_exit_val   = ref_d_s3_val_q[0];
        end
        default: begin
          ref_d_exit_v     = ref_d_v_q[4];
          ref_d_exit_first = ref_d_first_q[4];
          ref_d_exit_last  = ref_d_last_q[4];
          ref_d_exit_act   = ref_d_s4_act_q;
          ref_d_exit_val   = ref_d_s4_val_q;
        end
      endcase
      acc_in = ref_d_exit_first ? red_seed_ext_q : ref_d_acc_q;
      ref_d_acc_next_comb =
          ref_red_comb64(red_op_exp_q, 1'b1, acc_in, ref_d_exit_act, ref_d_exit_val);
    end

    always @(posedge i_clk) begin
      if (i_rst) begin
        dut_raddr_d1_q <= '0;
        dut_raddr_d2_q <= '0;
        dut_r1_beat_q <= 7'd0;
        dut_ex_beat_q <= 7'd0;
        ref_d_ingested_q <= 1'b0;
        ref_d_last_beat_q <= 7'd0;
        ref_d_v_q <= 5'd0;
        ref_d_first_q <= 5'd0;
        ref_d_last_q <= 5'd0;
        ref_d_se_act_q <= 16'd0;
        ref_d_se_val_q <= '0;
        ref_d_s1_act_q <= 8'd0;
        ref_d_s1_val_q <= '0;
        ref_d_s2_act_q <= 4'd0;
        ref_d_s2_val_q <= '0;
        ref_d_s3_act_q <= 2'd0;
        ref_d_s3_val_q <= '0;
        ref_d_s4_act_q <= 1'b0;
        ref_d_s4_val_q <= 64'd0;
        ref_d_acc_valid_q <= 1'b0;
        ref_d_o_valid_q <= 1'b0;
        ref_d_o_last_q <= 1'b0;
        ref_d_acc_q <= 64'd0;
        ref_d_o_acc_q <= 64'd0;
        ref_d_final_cut_q <= 64'd0;
        red_dut_wrote_q <= 1'b0;
        red_dut_waddr_q <= 5'd0;
        red_dut_wbe_q <= '0;
        red_dut_wdata_q <= '0;
      end else begin
        dut_raddr_d1_q <= dut.o_raddr;
        dut_raddr_d2_q <= dut_raddr_d1_q;
        dut_r1_beat_q  <= dut.rd_beat_q;
        dut_ex_beat_q  <= dut_r1_beat_q;
        if (master_pre_launch) begin
          ref_d_ingested_q  <= 1'b0;
          ref_d_last_beat_q <= 7'd0;
          ref_d_v_q         <= 5'd0;
          ref_d_first_q     <= 5'd0;
          ref_d_last_q      <= 5'd0;
          ref_d_acc_valid_q <= 1'b0;
          ref_d_o_valid_q   <= 1'b0;
          ref_d_o_last_q    <= 1'b0;
          red_dut_wrote_q   <= 1'b0;
          red_dut_waddr_q   <= 5'd0;
          red_dut_wbe_q     <= '0;
          red_dut_wdata_q   <= '0;
        end else if (red_txn_q) begin
          ref_d_v_q[0] <= dut.red_read_q[1];
          ref_d_first_q[0] <= dut.red_read_q[1] && (dut_ex_beat_q == 7'd0);
          ref_d_last_q[0] <= dut.red_read_q[1] && (dut_ex_beat_q == dut.rd_last_q);
          ref_d_se_act_q <= d_in_se_act;
          ref_d_se_val_q <= d_in_se_val;

          ref_d_v_q[1] <= ref_d_v_q[0];
          ref_d_first_q[1] <= ref_d_first_q[0];
          ref_d_last_q[1] <= ref_d_last_q[0];
          ref_d_s1_act_q <= d_s1_act_next;
          ref_d_s1_val_q <= d_s1_val_next;

          ref_d_v_q[2] <= ref_d_v_q[1] && (d_stages_cur > 3'd3);
          ref_d_first_q[2] <= ref_d_first_q[1];
          ref_d_last_q[2] <= ref_d_last_q[1] && (d_stages_cur > 3'd3);
          ref_d_s2_act_q <= d_s2_act_next;
          ref_d_s2_val_q <= d_s2_val_next;

          ref_d_v_q[3] <= ref_d_v_q[2] && (d_stages_cur > 3'd4);
          ref_d_first_q[3] <= ref_d_first_q[2];
          ref_d_last_q[3] <= ref_d_last_q[2] && (d_stages_cur > 3'd4);
          ref_d_s3_act_q <= d_s3_act_next;
          ref_d_s3_val_q <= d_s3_val_next;

          ref_d_v_q[4] <= ref_d_v_q[3] && (d_stages_cur > 3'd5);
          ref_d_first_q[4] <= ref_d_first_q[3];
          ref_d_last_q[4] <= ref_d_last_q[3] && (d_stages_cur > 3'd5);
          ref_d_s4_act_q <= d_s4_act_next;
          ref_d_s4_val_q <= d_s4_val_next;

          if (dut.red_read_q[1]) begin
            ref_d_ingested_q  <= 1'b1;
            ref_d_last_beat_q <= dut_ex_beat_q;
          end
          ref_d_o_valid_q <= ref_d_exit_v;
          ref_d_o_last_q  <= ref_d_exit_v && ref_d_exit_last;
          if (ref_d_exit_v) begin
            ref_d_acc_valid_q <= 1'b1;
            ref_d_acc_q <= ref_d_acc_next_comb;
            ref_d_o_acc_q <= ref_red_cut64(
                ref_d_acc_next_comb, red_op_exp_q, vec_pkg::sew_e'(red_sew_q)
            );
          end
          if (ref_d_o_last_q) ref_d_final_cut_q <= ref_d_o_acc_q;

          if (dut.we_q) begin
            red_dut_wrote_q <= 1'b1;
            red_dut_waddr_q <= dut.waddr_q;
            red_dut_wbe_q   <= dut.wbe_q;
            red_dut_wdata_q <= dut.wdata_q;
          end
          if (master_done) begin
            red_dut_wrote_q   <= 1'b0;
            ref_d_ingested_q  <= 1'b0;
            ref_d_acc_valid_q <= 1'b0;
            ref_d_o_valid_q   <= 1'b0;
            ref_d_o_last_q    <= 1'b0;
          end
        end
      end
    end

    wire [6:0] d_mul_v = {
      dut.u_mul.o_valid,
      dut.u_mul.s2_valid,
      dut.u_mul.pv[2],
      dut.u_mul.pv[1],
      dut.u_mul.pv[0],
      dut.u_mul.sa_valid,
      dut.u_mul.s0_valid
    };
    logic [5:0] d_red_v;
    if (RedLanes == 2) begin : g_dred_v2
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
    wire [2:0] d_msk_v = {dut.u_mask.o_valid, dut.u_mask.s1_valid, dut.u_mask.s0_valid};

    always_comb begin
      logic [2:0] d_stages;
      d_stages = 3'd0;
      if (seen) begin
        assert (dut.gm_read_q == 2'd0 && dut.gm_valid_q == 7'd0 && dut.mul_rem_q == 4'd0);
        assert (d_mul_v == 7'd0 && d_msk_v == 3'd0);
        assert (!dut.u_div.busy_q && !dut.u_div.o_valid);
        assert (!dut.mul_lane_valid && !dut.u_mask.i_valid && !dut.u_div.i_valid && !dut.o_sat);
        assert (!dut.fx_read && !dut.fx_valid_q && !(|dut.fx_pipe_q));
        // The idle output has its own register, which must follow the state.
        assert (dut.idle_q == (dut.state == 6'd0 && !dut.we_q));
        if (SIDE == 1) begin
          assert (int_age_q <= 2'd2);
          if (dut.state == 6'd1) assert (int_age_q == 2'd0);
          if (!dut.o_idle && int_age_q == 2'd0) assert (dut.state == 6'd1);
          if (!dut.o_idle && int_age_q == 2'd1)
            assert ((dut.state inside {6'd27, 6'd28}) && !dut.red_read_q[1]);
        end

        if (!red_txn_q) begin
          assert (dut.state inside {6'd0, 6'd1});
          assert (!dut.we_q && !red_dut_wrote_q && !ref_d_ingested_q);
          assert (ref_d_v_q == 5'd0 && !ref_d_o_valid_q && !ref_d_o_last_q && !ref_d_acc_valid_q);
          assert (dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 && $onehot0(
              dut.final_read_q
          ) && dut.final_read_q[5:0] == 6'd0 && d_red_v == 6'd0 && dut.red_rem_q == 4'd0);
          if (dut.state == 6'd1) begin
            assert (dut.final_read_q == 9'd0);
            assert (dut.insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(dut.insn_q));
            assert (dut.reduce_op && !dut.grp_mul_op);
            assert (dut.lmul_q != 3'd4 && !(dut.wide_reduce && dut.sew_q == 2'd3));
            assert (dut.vl_q <= (16'(VLEN) >> dut.sew_q));
            assert (dut.rd_first_q && dut.rd_beat_q == 7'd0 && dut.raddr_q[3] == 5'd0);
            if (dut.body) begin
              assert (!dut.red_stall && dut.rd_red);
              assert (dut.last_beat < 7'(MaxDutBeats));
              assert (dut.red_stages_cur == ref_red_stages(dut.sew_q));
            end
          end
        end else begin
          d_stages = d_stages_cur;
          assert (int_age_q >= 2'd1);
          if (!i_rst) assert (!dut.accept);
          assert (red_insn_q[6:0] == 7'h57 && riscv_pkg::vector_int_exec_ok(red_insn_q));
          assert (red_lmul_q != 3'd4 && !(red_wide_exp_q && red_sew_q == 2'd3));
          assert (red_vl_q != 16'd0 && red_vl_q <= (16'(VLEN) >> red_sew_q) &&
                  red_vstart_q < red_vl_q);
          assert (red_be_exp_q ==
                  Bytes'((8'd1 << (4'd1 << (red_sew_q + 2'(red_wide_exp_q)))) - 8'd1));
          assert (red_seed_ext_q == ref_red_ext_init(
              vrf_seed_q, red_op_exp_q, vec_pkg::sew_e'(red_sew_q)
          ));
          assert (dut.reduce_op && dut.wide_reduce == red_wide_exp_q);
          assert (dut.insn_q == red_insn_q && dut.sew_q == red_sew_q &&
                  dut.lmul_q == red_lmul_q && dut.vl_q == red_vl_q &&
                  dut.vstart_q == red_vstart_q && dut.red_stages_q == d_stages &&
                  dut.rd.red_op == red_op_exp_q);
          assert (dut.raddr_q[1] == red_vs1_exp_q && dut.raddr_q[2] == red_vd_exp_q &&
                  dut.raddr_q[3] == 5'd0);
          assert (dut.rd_last_q == 7'((red_vl_q - 16'd1) >> (RedShiftBase - red_sew_q)));
          assert (dut.rd_last_q < 7'(MaxDutBeats) &&
                  (gold_rd_last_exp >> RedLaneBits) == dut.rd_last_q);

          assert (dut.state inside {6'd0, 6'd27, 6'd28});
          if (dut.state == 6'd27) begin
            assert (!dut.we_q && !red_dut_wrote_q);
            assert (dut.final_read_q == 9'd0 && dut.red_last_sr_q == 6'd0);
            assert (dut.red_rem_q == {1'b0, d_stages} + 4'd1);
            assert (dut.rd_beat_q >= 7'd1 && dut.rd_beat_q <= dut.rd_last_q && !dut.rd_first_q);
            assert (dut.raddr_q[0] == red_vs2_exp_q + 5'(dut.rd_beat_q >> RedRegShift));
            assert (dut.red_read_q[0] && (dut_r1_beat_q + 7'd1 == dut.rd_beat_q) && !dut.r1_q.last);
            if (dut.red_read_q[1])
              assert ((dut_ex_beat_q + 7'd1 == dut_r1_beat_q) && !dut.ex_q.last);
          end else if (dut.state == 6'd28) begin
            assert (!dut.we_q && !red_dut_wrote_q);
            assert ($onehot(
                dut.final_read_q
            ) && (dut.final_read_q >> ({1'b0, d_stages} + 4'd2)) == 9'd0);
            for (int k = 0; k < 8; k++) begin
              if (dut.final_read_q[k])
                assert (dut.red_rem_q ==
                        (k < int'(d_stages) + 1 ? 4'(int'(d_stages) + 1 - k) : 4'd0));
            end
            if (dut.final_read_q[0]) begin
              assert (dut.red_read_q[0] && dut_r1_beat_q == dut.rd_last_q && dut.r1_q.last);
              if (dut.red_read_q[1])
                assert ((dut_ex_beat_q + 7'd1 == dut_r1_beat_q) && !dut.ex_q.last);
              assert (dut.red_last_sr_q == 6'd0);
            end else if (dut.final_read_q[1]) begin
              assert (dut.red_read_q == 2'b10 && dut_ex_beat_q == dut.rd_last_q &&
                      dut.ex_q.last && dut.red_last_sr_q == 6'd0);
            end else begin
              assert (dut.red_read_q == 2'b00);
              for (int k = 0; k < 6; k++) begin
                if (k < int'(d_stages) && dut.final_read_q[k+2]) begin
                  assert (dut.red_last_sr_q == (6'd1 << (int'(d_stages) - 1 - k)));
                  for (int s = 0; s < 6; s++) begin
                    if (s == int'(d_stages) - 1 - k) begin
                      assert (dut.red_vd_q[s] == red_vd_exp_q);
                      assert (dut.red_be_q[s] == red_be_exp_q[7:0]);
                    end
                  end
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
            // Uncut DUT writeback check against independent reference.
            assert (dut.red_read_q == 2'd0 && dut.red_last_sr_q == 6'd0 &&
                    d_red_v == 6'd0 && dut.red_rem_q == 4'd0);
            assert (ref_d_ingested_q && ref_d_last_beat_q == dut.rd_last_q);
            if (SIDE == 1) begin
              assert (dut.we_q && !red_dut_wrote_q);
              assert (dut.final_read_q == (9'd1 << ({1'b0, d_stages} + 4'd2)));
              assert (dut.o_waddr == red_vd_exp_q && dut.o_wbe == red_be_exp_q);
              assert (dut.o_wdata == VLEN'(ref_d_final_cut_q));
              assert (dut.o_wbe[Bytes-1:8] == '0);
              for (int b = 0; b < 8; b++) begin
                if (dut.o_wbe[b]) assert (dut.o_wdata[8*b+:8] == ref_d_final_cut_q[8*b+:8]);
              end
            end else if (dut.we_q) begin
              assert (!red_dut_wrote_q);
              assert (dut.final_read_q == (9'd1 << ({1'b0, d_stages} + 4'd2)));
              assert (dut.o_waddr == red_vd_exp_q && dut.o_wbe == red_be_exp_q);
              assert (dut.o_wdata == VLEN'(ref_d_final_cut_q));
            end else begin
              assert (red_dut_wrote_q);
              assert (red_dut_waddr_q == red_vd_exp_q && red_dut_wbe_q == red_be_exp_q &&
                      red_dut_wdata_q == VLEN'(ref_d_final_cut_q));
            end
          end

          if (dut.red_read_q[0]) begin
            assert (dut_r1_beat_q <= dut.rd_last_q);
            assert (dut_raddr_d1_q[0] == red_vs2_exp_q + 5'(dut_r1_beat_q >> RedRegShift));
            assert (dut_raddr_d1_q[1] == red_vs1_exp_q && dut_raddr_d1_q[3] == 5'd0);
            assert (dut.r1_q.first == (dut_r1_beat_q == 7'd0));
            assert (dut.r1_q.last == (dut_r1_beat_q == dut.rd_last_q));
            assert (dut.r1_q.lane == ((RedRegShift == 0) ? '0 : LaneBits'(dut_r1_beat_q[0])));
            assert (dut.r1_q.base == (16'(dut_r1_beat_q) << (RedShiftBase - red_sew_q)));
            assert (dut.r1_q.vd == red_vd_exp_q && dut.r1_q.sew == red_sew_q &&
                    dut.r1_q.wide == red_wide_exp_q && dut.r1_q.vm == red_insn_q[25] &&
                    dut.r1_q.vl == red_vl_q && dut.r1_q.start == red_vstart_q &&
                    dut.r1_q.red_op == red_op_exp_q);
          end
          if (dut.red_read_q[1]) begin
            assert (int_age_q == 2'd2 && dut_ex_beat_q <= dut.rd_last_q);
            assert (dut_raddr_d2_q[0] == red_vs2_exp_q + 5'(dut_ex_beat_q >> RedRegShift));
            assert (dut_raddr_d2_q[1] == red_vs1_exp_q && dut_raddr_d2_q[3] == 5'd0);
            // Check every word at the reducer pin, including masked bytes.
            // At VLEN 512 the high half comes from the saved even return.
            if (VLEN == 512) assert (dut.red_upper == dut_ex_beat_q[0]);
            assert (dut.u_red.i_word == w64 && dut.u_red.i_act == d_in_act);
            if (dut.ex_q.first) assert (dut.u_red.i_init == vrf_seed_q);
            assert (dut.ex_q.first == (dut_ex_beat_q == 7'd0));
            assert (dut.ex_q.last == (dut_ex_beat_q == dut.rd_last_q));
            assert (dut.ex_q.lane == ((RedRegShift == 0) ? '0 : LaneBits'(dut_ex_beat_q[0])));
            assert (dut.ex_q.base == (16'(dut_ex_beat_q) << (RedShiftBase - red_sew_q)));
            assert (dut.ex_q.vd == red_vd_exp_q && dut.ex_q.sew == red_sew_q &&
                    dut.ex_q.wide == red_wide_exp_q && dut.ex_q.vm == red_insn_q[25] &&
                    dut.ex_q.vl == red_vl_q && dut.ex_q.start == red_vstart_q &&
                    dut.ex_q.red_op == red_op_exp_q);
            // Trailing sub-lanes past gold's last 64-bit beat are unconditionally inactive.
            if (dut_ex_beat_q == dut.rd_last_q) begin
              for (int l = 0; l < RedLanes; l++) begin
                if (((dut_ex_beat_q << RedLaneBits) | 7'(l)) > gold_rd_last_exp)
                  assert (d_in_lane_act8[l] == 8'd0);
              end
            end
          end

          if (!ref_d_ingested_q) begin
            if (dut.red_read_q[1])
              assert (dut_ex_beat_q == 7'd0);
              else assert (dut.red_read_q == 2'b01 && dut_r1_beat_q == 7'd0);
            assert (ref_d_v_q == 5'd0 && !ref_d_o_valid_q && !ref_d_o_last_q && !ref_d_acc_valid_q);
          end else begin
            assert (!dut.red_read_q[0] || dut.red_read_q[1]);
            assert (ref_d_last_beat_q <= dut.rd_last_q);
            assert (dut.mask0_q == vrf_mask_q);
            if (FreeSource) begin
              assert (dut.regs_q[0] == ref_source_q);
            end else if (RedRegShift != 0)
              assert (dut.regs_q[0] == vrf_src_q[ref_d_last_beat_q[RedRegShift+:3]]);
            if (dut.red_read_q[1])
              assert (dut_ex_beat_q == ref_d_last_beat_q + 7'd1);
              else assert (ref_d_last_beat_q == dut.rd_last_q);
          end

          assert (ref_d_v_q == d_red_v[4:0] && ref_d_o_valid_q == d_red_v[5] &&
                  ref_d_o_last_q == dut.red_last_sr_q[0]);
          if (ref_d_o_last_q) assert (ref_d_o_valid_q && ref_d_acc_valid_q);
          if (dut.red_read_q[1] && dut_ex_beat_q != 7'd0) assert (ref_d_v_q[0]);
          if (ref_d_v_q[0]) begin
            if (RedLanes == 2) begin
              if (red_sew_q == 2'd3)
                assert (ref_d_se_act_q[15:2] == 14'd0);
                else if (red_sew_q == 2'd2)
                  assert (ref_d_se_act_q[15:4] == 12'd0);
                  else if (red_sew_q == 2'd1) assert (ref_d_se_act_q[15:8] == 8'd0);
            end else begin
              if (red_sew_q == 2'd3)
                assert (ref_d_se_act_q[15:4] == 12'd0);
                else if (red_sew_q == 2'd2) assert (ref_d_se_act_q[15:8] == 8'd0);
            end
          end
          if (ref_d_v_q[1]) begin
            if (RedLanes == 2) begin
              if (red_sew_q == 2'd3)
                assert (ref_d_s1_act_q[7:1] == 7'd0);
                else if (red_sew_q == 2'd2)
                  assert (ref_d_s1_act_q[7:2] == 6'd0);
                  else if (red_sew_q == 2'd1) assert (ref_d_s1_act_q[7:4] == 4'd0);
            end else begin
              if (red_sew_q == 2'd3)
                assert (ref_d_s1_act_q[7:2] == 6'd0);
                else if (red_sew_q == 2'd2) assert (ref_d_s1_act_q[7:4] == 4'd0);
            end
          end
          if (ref_d_v_q[2]) begin
            if (RedLanes == 2) begin
              if (red_sew_q == 2'd2)
                assert (ref_d_s2_act_q[3:1] == 3'd0);
                else if (red_sew_q == 2'd1) assert (ref_d_s2_act_q[3:2] == 2'd0);
            end else begin
              if (red_sew_q == 2'd3)
                assert (ref_d_s2_act_q[3:1] == 3'd0);
                else if (red_sew_q == 2'd2) assert (ref_d_s2_act_q[3:2] == 2'd0);
            end
          end
          if (ref_d_v_q[3]) begin
            if (RedLanes == 2 && red_sew_q == 2'd1) assert (!ref_d_s3_act_q[1]);
            if (RedLanes == 4 && red_sew_q == 2'd2) assert (!ref_d_s3_act_q[1]);
          end
          for (int k = 0; k < 5; k++) begin
            if (k >= int'(d_stages) - 1) begin
              assert (!ref_d_v_q[k] && !ref_d_last_q[k]);
            end else begin
              assert (ref_d_last_q[k] == dut.red_last_sr_q[int'(d_stages)-1-k]);
              if (ref_d_last_q[k]) assert (ref_d_v_q[k]);
              if (ref_d_v_q[k] && !ref_d_first_q[k]) begin
                if (k < int'(d_stages) - 2)
                  assert (ref_d_v_q[k+1]);
                  else assert (ref_d_acc_valid_q);
              end
            end
          end
        end
      end
    end

    // Per-node coupling of uncut dut.u_red (gen_l2/gen_l4) to independent ref.
    if (RedLanes == 2) begin : g_dut_red_l2
      always_comb begin
        logic sgn;
        logic [15:0][63:0] se_v;
        logic [7:0][63:0] s1_v;
        logic [3:0][63:0] s2_v;
        logic [1:0][63:0] s3_v;
        sgn  = ref_red_signed(red_op_exp_q);
        se_v = '0;
        s1_v = '0;
        s2_v = '0;
        s3_v = '0;
        if (seen && red_txn_q) begin
          assert ($onehot0(
              {
                dut.u_red.gen_l2.tap_s1,
                dut.u_red.gen_l2.tap_s2,
                dut.u_red.gen_l2.tap_s3,
                dut.u_red.gen_l2.tap_s4
              }
          ));
          if (ref_d_v_q[0]) begin
            assert (dut.u_red.gen_l2.se_first == ref_d_first_q[0] &&
                    dut.u_red.gen_l2.se_op == red_op_exp_q &&
                    dut.u_red.gen_l2.se_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[0]) assert (dut.u_red.gen_l2.se_init == red_seed_ext_q);
            assert (dut.u_red.gen_l2.se_act == ref_d_se_act_q);
            se_v[0]  = dut.u_red.gen_l2.se_e0;
            se_v[1]  = dut.u_red.gen_l2.se_e1;
            se_v[2]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e2)) : 64'(dut.u_red.gen_l2.se_e2);
            se_v[3]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e3)) : 64'(dut.u_red.gen_l2.se_e3);
            se_v[4]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e4)) : 64'(dut.u_red.gen_l2.se_e4);
            se_v[5]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e5)) : 64'(dut.u_red.gen_l2.se_e5);
            se_v[6]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e6)) : 64'(dut.u_red.gen_l2.se_e6);
            se_v[7]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e7)) : 64'(dut.u_red.gen_l2.se_e7);
            se_v[8]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e8)) : 64'(dut.u_red.gen_l2.se_e8);
            se_v[9]  = sgn ? 64'($signed(dut.u_red.gen_l2.se_e9)) : 64'(dut.u_red.gen_l2.se_e9);
            se_v[10] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e10)) : 64'(dut.u_red.gen_l2.se_e10);
            se_v[11] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e11)) : 64'(dut.u_red.gen_l2.se_e11);
            se_v[12] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e12)) : 64'(dut.u_red.gen_l2.se_e12);
            se_v[13] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e13)) : 64'(dut.u_red.gen_l2.se_e13);
            se_v[14] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e14)) : 64'(dut.u_red.gen_l2.se_e14);
            se_v[15] = sgn ? 64'($signed(dut.u_red.gen_l2.se_e15)) : 64'(dut.u_red.gen_l2.se_e15);
            for (int k = 0; k < 16; k++) begin
              if (ref_d_se_act_q[k]) assert (se_v[k] == ref_d_se_val_q[k]);
            end
          end
          if (ref_d_v_q[1]) begin
            assert (dut.u_red.gen_l2.s1_first == ref_d_first_q[1] &&
                    dut.u_red.gen_l2.s1_op == red_op_exp_q &&
                    dut.u_red.gen_l2.s1_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[1]) assert (dut.u_red.gen_l2.s1_init == red_seed_ext_q);
            assert (dut.u_red.gen_l2.s1_act == ref_d_s1_act_q);
            s1_v[0] = dut.u_red.gen_l2.s1_l0;
            s1_v[1] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l1)) : 64'(dut.u_red.gen_l2.s1_l1);
            s1_v[2] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l2)) : 64'(dut.u_red.gen_l2.s1_l2);
            s1_v[3] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l3)) : 64'(dut.u_red.gen_l2.s1_l3);
            s1_v[4] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l4)) : 64'(dut.u_red.gen_l2.s1_l4);
            s1_v[5] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l5)) : 64'(dut.u_red.gen_l2.s1_l5);
            s1_v[6] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l6)) : 64'(dut.u_red.gen_l2.s1_l6);
            s1_v[7] = sgn ? 64'($signed(dut.u_red.gen_l2.s1_l7)) : 64'(dut.u_red.gen_l2.s1_l7);
            for (int k = 0; k < 8; k++) begin
              if (ref_d_s1_act_q[k]) assert (s1_v[k] == ref_d_s1_val_q[k]);
            end
          end
          if (ref_d_v_q[2]) begin
            assert (dut.u_red.gen_l2.s2_first == ref_d_first_q[2] &&
                    dut.u_red.gen_l2.s2_op == red_op_exp_q &&
                    dut.u_red.gen_l2.s2_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[2]) assert (dut.u_red.gen_l2.s2_init == red_seed_ext_q);
            assert (dut.u_red.gen_l2.s2_act == ref_d_s2_act_q);
            s2_v[0] = dut.u_red.gen_l2.s2_l0;
            s2_v[1] = sgn ? 64'($signed(dut.u_red.gen_l2.s2_l1)) : 64'(dut.u_red.gen_l2.s2_l1);
            s2_v[2] = sgn ? 64'($signed(dut.u_red.gen_l2.s2_l2)) : 64'(dut.u_red.gen_l2.s2_l2);
            s2_v[3] = sgn ? 64'($signed(dut.u_red.gen_l2.s2_l3)) : 64'(dut.u_red.gen_l2.s2_l3);
            for (int k = 0; k < 4; k++) begin
              if (ref_d_s2_act_q[k]) assert (s2_v[k] == ref_d_s2_val_q[k]);
            end
          end
          if (ref_d_v_q[3]) begin
            assert (dut.u_red.gen_l2.s3_first == ref_d_first_q[3] &&
                    dut.u_red.gen_l2.s3_op == red_op_exp_q &&
                    dut.u_red.gen_l2.s3_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[3]) assert (dut.u_red.gen_l2.s3_init == red_seed_ext_q);
            assert (dut.u_red.gen_l2.s3_act == ref_d_s3_act_q);
            s3_v[0] = dut.u_red.gen_l2.s3_l0;
            s3_v[1] = sgn ? 64'($signed(dut.u_red.gen_l2.s3_l1)) : 64'(dut.u_red.gen_l2.s3_l1);
            for (int k = 0; k < 2; k++) begin
              if (ref_d_s3_act_q[k]) assert (s3_v[k] == ref_d_s3_val_q[k]);
            end
          end
          if (ref_d_v_q[4]) begin
            assert (dut.u_red.gen_l2.s4_first == ref_d_first_q[4] &&
                    dut.u_red.gen_l2.s4_op == red_op_exp_q &&
                    dut.u_red.gen_l2.s4_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[4]) assert (dut.u_red.gen_l2.s4_init == red_seed_ext_q);
            assert (dut.u_red.gen_l2.s4_act == ref_d_s4_act_q);
            if (ref_d_s4_act_q) assert (dut.u_red.gen_l2.s4_word == ref_d_s4_val_q);
          end
          if (ref_d_acc_valid_q) assert (dut.u_red.gen_l2.acc_q == ref_d_acc_q);
          if (ref_d_o_valid_q) assert (dut.u_red.o_acc == ref_d_o_acc_q);
        end
      end
    end else begin : g_dut_red_l4
      always_comb begin
        logic sgn;
        logic [9:0] w10_a, w10_b, w10_r;
        logic [16:0] w17_a, w17_b, w17_r;
        logic [17:0] w18_a, w18_b, w18_r;
        logic [18:0] w19_a, w19_b, w19_r;
        logic [32:0] w33_a, w33_b, w33_r;
        logic [33:0] w34_a, w34_b, w34_r;
        sgn   = ref_red_signed(red_op_exp_q);
        w10_a = sgn ? 10'($signed(arb_a[7:0])) : 10'(arb_a[7:0]);
        w10_b = sgn ? 10'($signed(arb_b[7:0])) : 10'(arb_b[7:0]);
        w10_r = ref_red_comb10(red_op_exp_q, arb_act[0], w10_a, arb_act[1], w10_b);
        w17_a = sgn ? 17'($signed(arb_a[15:0])) : 17'(arb_a[15:0]);
        w17_b = sgn ? 17'($signed(arb_b[15:0])) : 17'(arb_b[15:0]);
        w17_r = ref_red_comb17(red_op_exp_q, arb_act[0], w17_a, arb_act[1], w17_b);
        w18_a = sgn ? 18'($signed(arb_a[16:0])) : 18'(arb_a[16:0]);
        w18_b = sgn ? 18'($signed(arb_b[16:0])) : 18'(arb_b[16:0]);
        w18_r = ref_red_comb18(red_op_exp_q, arb_act[0], w18_a, arb_act[1], w18_b);
        w19_a = sgn ? 19'($signed(arb_a[17:0])) : 19'(arb_a[17:0]);
        w19_b = sgn ? 19'($signed(arb_b[17:0])) : 19'(arb_b[17:0]);
        w19_r = ref_red_comb19(red_op_exp_q, arb_act[0], w19_a, arb_act[1], w19_b);
        w33_a = sgn ? 33'($signed(arb_a[31:0])) : 33'(arb_a[31:0]);
        w33_b = sgn ? 33'($signed(arb_b[31:0])) : 33'(arb_b[31:0]);
        w33_r = ref_red_comb33(red_op_exp_q, arb_act[0], w33_a, arb_act[1], w33_b);
        w34_a = sgn ? 34'($signed(arb_a[32:0])) : 34'(arb_a[32:0]);
        w34_b = sgn ? 34'($signed(arb_b[32:0])) : 34'(arb_b[32:0]);
        w34_r = ref_red_comb34(red_op_exp_q, arb_act[0], w34_a, arb_act[1], w34_b);
        if (seen && red_txn_q) begin
          // Universal VLEN-independent width-widening equivalence lemmas linking
          // every narrow reference stage combine directly to 64-bit ref_red_comb64
          // (discharged once at VLEN=256 for all ops and arbitrary operands).
          if (VLEN == 256 && (arb_act[0] || arb_act[1])) begin
            assert ((sgn ? 64'($signed(
                w10_r
            )) : 64'(w10_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[7:0]
                )) : 64'(arb_a[7:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[7:0])) : 64'(arb_b[7:0])
            ));
            assert ((sgn ? 64'($signed(
                w17_r
            )) : 64'(w17_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[15:0]
                )) : 64'(arb_a[15:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[15:0])) : 64'(arb_b[15:0])
            ));
            assert ((sgn ? 64'($signed(
                w18_r
            )) : 64'(w18_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[16:0]
                )) : 64'(arb_a[16:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[16:0])) : 64'(arb_b[16:0])
            ));
            assert ((sgn ? 64'($signed(
                w19_r
            )) : 64'(w19_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[17:0]
                )) : 64'(arb_a[17:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[17:0])) : 64'(arb_b[17:0])
            ));
            assert ((sgn ? 64'($signed(
                w33_r
            )) : 64'(w33_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[31:0]
                )) : 64'(arb_a[31:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[31:0])) : 64'(arb_b[31:0])
            ));
            assert ((sgn ? 64'($signed(
                w34_r
            )) : 64'(w34_r)) == ref_red_comb64(
                red_op_exp_q,
                arb_act[0],
                sgn ? 64'($signed(
                    arb_a[32:0]
                )) : 64'(arb_a[32:0]),
                arb_act[1],
                sgn ? 64'($signed(
                    arb_b[32:0])) : 64'(arb_b[32:0])
            ));
          end
          assert ($onehot0(
              {dut.u_red.gen_l4.tap_s2, dut.u_red.gen_l4.tap_s3, dut.u_red.gen_l4.tap_s4}
          ));
          if (ref_d_v_q[0]) begin
            assert (dut.u_red.gen_l4.se_first == ref_d_first_q[0] &&
                    dut.u_red.gen_l4.se_op == red_op_exp_q &&
                    dut.u_red.gen_l4.se_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[0]) assert (dut.u_red.gen_l4.se_init == red_seed_ext_q);
            assert (dut.u_red.gen_l4.se_act == ref_d_se_act_q);
            if (ref_d_se_act_q[0]) assert (dut.u_red.gen_l4.se_e0 == ref_d_se_val_q[0]);
            if (ref_d_se_act_q[1]) assert (dut.u_red.gen_l4.se_e1 == ref_d_se_val_q[1]);
            if (ref_d_se_act_q[2]) assert (dut.u_red.gen_l4.se_e2 == ref_d_se_val_q[2]);
            if (ref_d_se_act_q[3]) assert (dut.u_red.gen_l4.se_e3 == ref_d_se_val_q[3]);
            if (ref_d_se_act_q[4]) assert (dut.u_red.gen_l4.se_e4 == ref_d_se_val_q[4][31:0]);
            if (ref_d_se_act_q[5]) assert (dut.u_red.gen_l4.se_e5 == ref_d_se_val_q[5][31:0]);
            if (ref_d_se_act_q[6]) assert (dut.u_red.gen_l4.se_e6 == ref_d_se_val_q[6][31:0]);
            if (ref_d_se_act_q[7]) assert (dut.u_red.gen_l4.se_e7 == ref_d_se_val_q[7][31:0]);
            if (ref_d_se_act_q[8]) assert (dut.u_red.gen_l4.se_e8 == ref_d_se_val_q[8][15:0]);
            if (ref_d_se_act_q[9]) assert (dut.u_red.gen_l4.se_e9 == ref_d_se_val_q[9][15:0]);
            if (ref_d_se_act_q[10]) assert (dut.u_red.gen_l4.se_e10 == ref_d_se_val_q[10][15:0]);
            if (ref_d_se_act_q[11]) assert (dut.u_red.gen_l4.se_e11 == ref_d_se_val_q[11][15:0]);
            if (ref_d_se_act_q[12]) assert (dut.u_red.gen_l4.se_e12 == ref_d_se_val_q[12][15:0]);
            if (ref_d_se_act_q[13]) assert (dut.u_red.gen_l4.se_e13 == ref_d_se_val_q[13][15:0]);
            if (ref_d_se_act_q[14]) assert (dut.u_red.gen_l4.se_e14 == ref_d_se_val_q[14][15:0]);
            if (ref_d_se_act_q[15]) assert (dut.u_red.gen_l4.se_e15 == ref_d_se_val_q[15][15:0]);
          end
          if (ref_d_v_q[1]) begin
            assert (dut.u_red.gen_l4.s1_first == ref_d_first_q[1] &&
                    dut.u_red.gen_l4.s1_op == red_op_exp_q &&
                    dut.u_red.gen_l4.s1_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[1]) assert (dut.u_red.gen_l4.s1_init == red_seed_ext_q);
            assert (dut.u_red.gen_l4.s1_act == ref_d_s1_act_q);
            if (ref_d_s1_act_q[0]) assert (dut.u_red.gen_l4.s1_l0 == ref_d_s1_val_q[0]);
            if (ref_d_s1_act_q[1]) assert (dut.u_red.gen_l4.s1_l1 == ref_d_s1_val_q[1]);
            if (ref_d_s1_act_q[2]) assert (dut.u_red.gen_l4.s1_l2 == ref_d_s1_val_q[2][32:0]);
            if (ref_d_s1_act_q[3]) assert (dut.u_red.gen_l4.s1_l3 == ref_d_s1_val_q[3][32:0]);
            if (ref_d_s1_act_q[4]) assert (dut.u_red.gen_l4.s1_l4 == ref_d_s1_val_q[4][16:0]);
            if (ref_d_s1_act_q[5]) assert (dut.u_red.gen_l4.s1_l5 == ref_d_s1_val_q[5][16:0]);
            if (ref_d_s1_act_q[6]) assert (dut.u_red.gen_l4.s1_l6 == ref_d_s1_val_q[6][16:0]);
            if (ref_d_s1_act_q[7]) assert (dut.u_red.gen_l4.s1_l7 == ref_d_s1_val_q[7][16:0]);
          end
          if (ref_d_v_q[2]) begin
            assert (dut.u_red.gen_l4.s2_first == ref_d_first_q[2] &&
                    dut.u_red.gen_l4.s2_op == red_op_exp_q &&
                    dut.u_red.gen_l4.s2_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[2]) assert (dut.u_red.gen_l4.s2_init == red_seed_ext_q);
            assert (dut.u_red.gen_l4.s2_act == ref_d_s2_act_q);
            if (ref_d_s2_act_q[0]) assert (dut.u_red.gen_l4.s2_l0 == ref_d_s2_val_q[0]);
            if (ref_d_s2_act_q[1]) assert (dut.u_red.gen_l4.s2_l1 == ref_d_s2_val_q[1][33:0]);
            if (ref_d_s2_act_q[2]) assert (dut.u_red.gen_l4.s2_l2 == ref_d_s2_val_q[2][17:0]);
            if (ref_d_s2_act_q[3]) assert (dut.u_red.gen_l4.s2_l3 == ref_d_s2_val_q[3][17:0]);
          end
          if (ref_d_v_q[3]) begin
            assert (dut.u_red.gen_l4.s3_first == ref_d_first_q[3] &&
                    dut.u_red.gen_l4.s3_op == red_op_exp_q &&
                    dut.u_red.gen_l4.s3_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[3]) assert (dut.u_red.gen_l4.s3_init == red_seed_ext_q);
            assert (dut.u_red.gen_l4.s3_act == ref_d_s3_act_q);
            if (ref_d_s3_act_q[0]) assert (dut.u_red.gen_l4.s3_l0 == ref_d_s3_val_q[0]);
            if (ref_d_s3_act_q[1]) assert (dut.u_red.gen_l4.s3_l1 == ref_d_s3_val_q[1][18:0]);
          end
          if (ref_d_v_q[4]) begin
            assert (dut.u_red.gen_l4.s4_first == ref_d_first_q[4] &&
                    dut.u_red.gen_l4.s4_op == red_op_exp_q &&
                    dut.u_red.gen_l4.s4_sew == vec_pkg::sew_e'(red_sew_q));
            if (ref_d_first_q[4]) assert (dut.u_red.gen_l4.s4_init == red_seed_ext_q);
            assert (dut.u_red.gen_l4.s4_act == ref_d_s4_act_q);
            if (ref_d_s4_act_q) assert (dut.u_red.gen_l4.s4_word == ref_d_s4_val_q);
          end
          if (ref_d_acc_valid_q) assert (dut.u_red.gen_l4.acc_q == ref_d_acc_q);
          if (ref_d_o_valid_q) assert (dut.u_red.o_acc == ref_d_o_acc_q);
        end
      end
    end
  end

  // -------------------------------------------------------------------------
  // 5. Reachability covers (verified non-vacuous; SIDE=2 witnesses joint match)
  // -------------------------------------------------------------------------
  if (SIDE == 2) begin : g_joint_covers
    wire [VLEN-1:0] eff_d_wdata = g_dut.red_dut_wrote_q ? g_dut.red_dut_wdata_q : g_dut.dut.o_wdata;
    always @(posedge i_clk) begin
      if (seen && !i_rst) begin
        // Match the writes for each SEW, masking and widening.
        cover (red_txn_q && g_gold.gold.we_q && red_sew_q == 2'd0 &&
               g_gold.gold.o_wdata == eff_d_wdata && g_gold.gold.o_wdata != '0);
        cover (red_txn_q && g_gold.gold.we_q && red_sew_q == 2'd1 &&
               g_gold.gold.o_wdata == eff_d_wdata && g_gold.gold.o_wdata != '0);
        cover (red_txn_q && g_gold.gold.we_q && red_sew_q == 2'd2 &&
               g_gold.gold.o_wdata == eff_d_wdata && g_gold.gold.o_wdata != '0);
        cover (red_txn_q && g_gold.gold.we_q && red_sew_q == 2'd3 &&
               g_gold.gold.o_wdata == eff_d_wdata && g_gold.gold.o_wdata != '0);
        cover (red_txn_q && g_gold.gold.we_q && !red_insn_q[25] &&
               g_gold.gold.o_wdata == eff_d_wdata);
        cover (red_txn_q && g_gold.gold.we_q && red_wide_exp_q &&
               g_gold.gold.o_wdata == eff_d_wdata);
        // Reach the remaining scenarios on the DUT.
        cover (red_txn_q && g_dut.dut.we_q && g_dut.dut.rd_last_q >= 7'd1);
        cover (red_txn_q && g_dut.dut.red_read_q[1] && g_dut.d_in_se_act == 16'd0);
        if (RedRegShift != 0)
          cover (red_txn_q && g_dut.dut.red_read_q[1] && g_dut.dut.ex_q.lane[0]);
      end
    end
  end else begin : g_side_cover
    always @(posedge i_clk) begin
      if (seen && !i_rst) cover (red_txn_q && master_done);
    end
  end

endmodule
