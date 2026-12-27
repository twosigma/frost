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

// Single-DSP end-to-end equivalence for vec_matrix_exec's 27x18 signed pre-add
// packing, borrow bit extraction, int16 17x17 reuse, and int4 two-pass flow.
// Follows the feed-forward pipeline proof pattern of vec_dot_lane_formal:
// isolating k=0 (with unused lanes 0) lets elaboration fold inactive DSPs while
// proving exact wdata output across all four {altfmt_B, altfmt_A} signedness
// modes by unbounded k-induction (depth 7) with zero assumptions.
module zvvm_int_lane_formal #(
    // 0: vqmmacc.vv (int8), 1: vwmmacc.vv (int16), 2: v8wmmacc.vv (int4)
    parameter int unsigned OP_MODE = 0
) (
    input logic        i_clk,
    input logic        i_rst,
    input logic        i_valid,
    input logic [ 1:0] i_altfmt,
    input logic [15:0] i_a_lo,
    input logic [15:0] i_a_hi,
    input logic [15:0] i_b,
    input logic [ 3:0] i_a_lo_hi4,
    input logic [ 3:0] i_a_hi_hi4,
    input logic [ 3:0] i_b_hi4,
    input logic [63:0] i_c_pair
);
  localparam int unsigned VLEN = 128;
  localparam int unsigned Bytes = VLEN / 8;
  localparam bit IsI4 = (OP_MODE == 2);
  localparam logic [5:0] Funct6 = (OP_MODE == 1) ? 6'b111001 :
      (OP_MODE == 2) ? 6'b111011 : 6'b111010;
  localparam logic [31:0] Insn = {Funct6, 1'b1, 5'd2, 5'd1, 3'b000, 5'd4, 7'b1010111};

  logic started = 1'b0;
  wire rst = !started || i_rst;

  // Pack active k=0 element(s) into A/B inputs; unused lanes remain 0 so only
  // the single active DSP pair path is live in the proof cone.
  logic [63:0] a_pair_reg;
  logic [31:0] b_col_reg;
  always_comb begin
    if (OP_MODE == 1) begin
      a_pair_reg = {16'd0, i_a_hi, 16'd0, i_a_lo};
      b_col_reg  = {16'd0, i_b};
    end else if (OP_MODE == 2) begin
      a_pair_reg = {12'd0, i_a_hi_hi4, 12'd0, i_a_hi[3:0], 12'd0, i_a_lo_hi4, 12'd0, i_a_lo[3:0]};
      b_col_reg  = {12'd0, i_b_hi4, 12'd0, i_b[3:0]};
    end else begin
      a_pair_reg = {24'd0, i_a_hi[7:0], 24'd0, i_a_lo[7:0]};
      b_col_reg  = {24'd0, i_b[7:0]};
    end
  end

  wire [3:0][127:0] rdata_wide = {
    128'd0, {64'd0, i_c_pair}, {64'd0, a_pair_reg}, {96'd0, b_col_reg}
  };

  logic idle, we, flags_valid;
  logic [3:0][4:0] raddr;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  logic [Bytes-1:0] wbe;
  logic [4:0] flags;

  vec_matrix_exec #(
      .VLEN   (VLEN),
      .INT_EN (1'b1),
      .BF16_EN(1'b0)
  ) dut (
      .i_clk        (i_clk),
      .i_rst        (rst),
      .i_valid      (i_valid),
      .i_insn       (Insn),
      .i_lmul       (3'd0),
      .i_vl         (16'd1),
      .i_altfmt     (i_altfmt),
      .i_frm        (3'd0),
      .o_idle       (idle),
      .o_raddr      (raddr),
      .i_rdata      (rdata_wide),
      .o_we         (we),
      .o_waddr      (waddr),
      .o_wdata      (wdata),
      .o_wbe        (wbe),
      .o_flags_valid(flags_valid),
      .o_flags      (flags)
  );

  function automatic logic [31:0] ref_prod(input logic [15:0] aw, input logic [15:0] bw,
                                           input logic sa, input logic sb);
    if (OP_MODE == 1) begin
      logic signed [16:0] ax, bx;
      ax = $signed({sa && aw[15], aw});
      bx = $signed({sb && bw[15], bw});
      return 32'(34'(ax) * 34'(bx));
    end else if (OP_MODE == 2) begin
      logic signed [4:0] ax, bx;
      ax = $signed({sa && aw[3], aw[3:0]});
      bx = $signed({sb && bw[3], bw[3:0]});
      return 32'(10'(ax) * 10'(bx));
    end else begin
      logic signed [8:0] ax, bx;
      ax = $signed({sa && aw[7], aw[7:0]});
      bx = $signed({sb && bw[7], bw[7:0]});
      return 32'(18'(ax) * 18'(bx));
    end
  endfunction

  // Sample the active t0 operands and control bits directly; track through the
  // exact 7-stage feed-forward DSP + reduction + C-accumulate latency (t0..t7).
  wire dut_sa = dut.gen_int_exec.signed_a_q;
  wire dut_sb = dut.gen_int_exec.signed_b_q;
  wire dut_half = dut.gen_int_exec.half_q;
  wire t0_ok = (dut.gen_int_exec.is_i16_q == (OP_MODE == 1)) &&
               (dut.gen_int_exec.is_i4_q == (OP_MODE == 2)) &&
               (dut.gen_int_exec.slot_q[1:0] == 2'd0);
  wire t4_ok = (dut.gen_int_exec.is_i16_q == (OP_MODE == 1));

  wire [15:0] a_lo_eff = (IsI4 && dut_half) ? {12'd0, i_a_lo_hi4} : i_a_lo;
  wire [15:0] a_hi_eff = (IsI4 && dut_half) ? {12'd0, i_a_hi_hi4} : i_a_hi;
  wire [15:0] b_eff = (IsI4 && dut_half) ? {12'd0, i_b_hi4} : i_b;

  wire [31:0] ref_lo_t0 = ref_prod(a_lo_eff, b_eff, dut_sa, dut_sb);
  wire [31:0] ref_hi_t0 = ref_prod(a_hi_eff, b_eff, dut_sa, dut_sb);

  logic [5:0] ok_q;
  logic [31:0] dot_lo_q[6];
  logic [31:0] dot_hi_q[6];
  logic [1:0] altfmt_q[7];
  logic [6:0] hi_bits_q, neg_borrow_q, half_pipe_q;
  logic ok_wdata_q;
  logic [63:0] exp_wdata_q;

  always @(posedge i_clk) begin
    started <= 1'b1;

    if (rst) begin
      ok_q       <= '0;
      ok_wdata_q <= 1'b0;
    end else begin
      ok_q[0]    <= t0_ok;
      ok_q[1]    <= ok_q[0];
      ok_q[2]    <= ok_q[1];
      ok_q[3]    <= ok_q[2];
      ok_q[4]    <= ok_q[3] && t4_ok;
      ok_q[5]    <= ok_q[4];
      ok_wdata_q <= ok_q[5];
    end

    dot_lo_q[0] <= ref_lo_t0;
    dot_hi_q[0] <= ref_hi_t0;
    for (int s = 1; s < 6; s++) begin
      dot_lo_q[s] <= dot_lo_q[s-1];
      dot_hi_q[s] <= dot_hi_q[s-1];
    end
    exp_wdata_q <= {i_c_pair[63:32] + dot_hi_q[5], i_c_pair[31:0] + dot_lo_q[5]};

    altfmt_q[0] <= {!dut_sb, !dut_sa};
    for (int s = 1; s < 7; s++) altfmt_q[s] <= altfmt_q[s-1];
    hi_bits_q <= {hi_bits_q[5:0], a_lo_eff[3] && b_eff[3]};
    neg_borrow_q <= {
      neg_borrow_q[5:0],
      dut_sa && dut_sb && ((OP_MODE == 2) ?
          (a_lo_eff[3] && !b_eff[3] && (b_eff[3:0] != 4'd0)) :
          (a_lo_eff[7] && !b_eff[7] && (b_eff[7:0] != 8'd0)))
    };
    half_pipe_q <= {half_pipe_q[5:0], dut_half};
  end

  always_comb begin
    if (started) begin
      p_no_flags : assert (!flags_valid && (flags == 5'd0));
      if (ok_q[5]) begin
        p_dot_exact :
        assert ((dut.gen_int_exec.gen_pair[0].dot_even_q == dot_lo_q[5]) &&
                (dut.gen_int_exec.gen_pair[0].dot_odd_q == dot_hi_q[5]));
      end
      if (ok_wdata_q) begin
        p_wdata_exact : assert (wdata[63:0] == exp_wdata_q);
        c_ss : cover (we && (altfmt_q[6] == 2'b00) && hi_bits_q[6]);
        c_us : cover (we && (altfmt_q[6] == 2'b01) && hi_bits_q[6]);
        c_su : cover (we && (altfmt_q[6] == 2'b10) && hi_bits_q[6]);
        c_uu : cover (we && (altfmt_q[6] == 2'b11) && hi_bits_q[6]);
        c_neg_borrow : cover (we && neg_borrow_q[6]);
        if (IsI4) begin
          c_i4_hi : cover (we && (altfmt_q[6] == 2'b01) && half_pipe_q[6] && hi_bits_q[6]);
        end
      end
    end
  end
endmodule

// Combinational proof of the 4-DSP carry-folded borrow correction
// and t4..t6 pair reduction across all 4 simultaneous products for both packed
// int8/int4 (any values in [-32640, +65025]) and int16 (any 32-bit products).
module zvvm_int_equiv (
    input logic               i_is_i16,
    input logic        [31:0] i_c_even,
    input logic        [31:0] i_c_odd,
    input logic signed [17:0] i_lo_prod[4],
    input logic signed [17:0] i_hi_prod[4],
    input logic        [31:0] i_p16    [4]
);
  // Constrain packed products to the exact int8/int4 product range [-32640, 65025].
  always_comb begin
    for (int k = 0; k < 4; k++) begin
      assume (i_lo_prod[k] >= -18'sd32640 && i_lo_prod[k] <= 18'sd65025);
      assume (i_hi_prod[k] >= -18'sd32640 && i_hi_prod[k] <= 18'sd65025);
    end
  end

  // Build exact DSP48E2 P[35:0] words as produced by (hi<<18 + lo) or int16.
  logic [3:0][35:0] dsp_p;
  for (genvar k = 0; k < 4; k++) begin : gen_pack
    logic signed [17:0] hi_raw;
    assign hi_raw   = i_hi_prod[k] - $signed({17'd0, i_lo_prod[k][17]});
    assign dsp_p[k] = i_is_i16 ? {4'd0, i_p16[k]} : {hi_raw, i_lo_prod[k]};
  end

  // Connect both stages of the production reduction without registers.
  logic [31:0] pair0_even, pair1_odd;
  logic [18:0] pair1_even, pair0_odd;
  logic [1:0] corr_odd;
  logic [31:0] dot_even, dot_odd, c_even_next, c_odd_next;

  vec_matrix_int_reduce u_reduce (
      .i_is_i16(i_is_i16),
      .i_prod(dsp_p),
      .o_pair0_even(pair0_even),
      .o_pair1_even(pair1_even),
      .o_pair0_odd(pair0_odd),
      .o_pair1_odd(pair1_odd),
      .o_corr_odd(corr_odd),
      .i_pair0_even(pair0_even),
      .i_pair1_even(pair1_even),
      .i_pair0_odd(pair0_odd),
      .i_pair1_odd(pair1_odd),
      .i_corr_odd(corr_odd),
      .o_dot_even(dot_even),
      .o_dot_odd(dot_odd)
  );

  assign c_even_next = i_c_even + dot_even;
  assign c_odd_next  = i_c_odd + dot_odd;

  // Direct mathematical reference.
  logic [31:0] ref_even, ref_odd;
  always_comb begin
    if (i_is_i16) begin
      ref_even = i_c_even + i_p16[0] + i_p16[1];
      ref_odd  = i_c_odd + i_p16[2] + i_p16[3];
    end else begin
      ref_even = i_c_even + 32'(i_lo_prod[0]) + 32'(i_lo_prod[1]) +
                 32'(i_lo_prod[2]) + 32'(i_lo_prod[3]);
      ref_odd  = i_c_odd + 32'(i_hi_prod[0]) + 32'(i_hi_prod[1]) +
                 32'(i_hi_prod[2]) + 32'(i_hi_prod[3]);
    end
    p_even_exact : assert (c_even_next == ref_even);
    p_odd_exact : assert (c_odd_next == ref_odd);
    c_all_borrows :
    cover (!i_is_i16 && i_lo_prod[0][17] && i_lo_prod[1][17] &&
           i_lo_prod[2][17] && i_lo_prod[3][17]);
    c_max_pos :
    cover (!i_is_i16 && (i_hi_prod[0] == 18'sd65025) && (i_hi_prod[1] == 18'sd65025) &&
           (i_hi_prod[2] == 18'sd65025) && (i_hi_prod[3] == 18'sd65025));
    c_min_neg :
    cover (!i_is_i16 && (i_lo_prod[0] == -18'sd32640) && (i_lo_prod[1] == -18'sd32640) &&
           (i_hi_prod[0] == -18'sd32640) && (i_hi_prod[1] == -18'sd32640));
    c_i16_wrap : cover (i_is_i16 && (&i_c_even) && (&i_p16[0]) && (&i_p16[2]));
    c_corr2 : cover (!i_is_i16 && (corr_odd == 2'd2));
  end
endmodule

// Bounded sequencer proof for every selected C word at VLEN 128 or 256.
// The other C rows are independent arbitrary values on every read. A and
// B use bijective compact signed/unsigned register words
// ({8'h01, 8'h02, 8'h81, 8'h82} per byte, 256 strictly distinct (regno, row)
// pairs) while exploring opcode, altfmt, LMUL, N (including VL=0 and partial
// tails), and vs1==vs2 aliasing symbolically. Setting CHECK_PAIR >= 0 pins the
// checked row pair (rows 2*CHECK_PAIR and 2*CHECK_PAIR+1) so VLEN=256 BMC can
// partition exhaustively across all four independent DSP pairs (p0..p3).
module zvvm_int_exec_formal #(
    parameter int unsigned VLEN       = 256,
    parameter int          CHECK_PAIR = -1
) (
    input logic            i_clk,
    input logic [    15:0] i_case,
    input logic [     2:0] i_chk_col,
    input logic [     2:0] i_chk_row,
    input logic [VLEN-1:0] i_other_c
);
  localparam int unsigned Rows = VLEN / 32;
  localparam int unsigned Bytes = VLEN / 8;
  localparam int unsigned RowBits = $clog2(Rows);
  localparam bit HasPairPin = (CHECK_PAIR >= 0);
  localparam logic [RowBits-1:0] PairBaseRow = HasPairPin ? RowBits'(CHECK_PAIR * 2) : '0;

  logic [5:0] cycle = 6'd0;
  logic [1:0] op_q, altfmt_q, lmul_code_q;
  logic [3:0] n_sel_q;
  logic same_ab_q, vd_zero_q;
  logic [RowBits-1:0] chk_col_q, chk_row_q;
  wire [RowBits-1:0] init_row = HasPairPin
      ? (PairBaseRow | {{(RowBits - 1) {1'b0}}, i_chk_row[0]})
      : i_chk_row[RowBits-1:0];
  wire [RowBits-1:0] chk_row_eff = HasPairPin
      ? (PairBaseRow | {{(RowBits - 1) {1'b0}}, chk_row_q[0]})
      : chk_row_q;

  logic [5:0] funct6;
  logic is_i16, is_i4;
  logic [1:0] lmul_eff;
  logic [3:0] n_eff;
  logic [4:0] vd_base, vs1_base, vs2_base;
  logic [5:0] passes, pass_len, done_cycle;

  always_comb begin
    case (op_q)
      2'd0:    funct6 = 6'b111001;  // vwmmacc.vv (int16)
      2'd1:    funct6 = 6'b111010;  // vqmmacc.vv (int8)
      default: funct6 = 6'b111011;  // v8wmmacc.vv (int4)
    endcase
    is_i16 = (funct6 == 6'b111001);
    is_i4  = (funct6 == 6'b111011);

    if (VLEN == 128) begin
      lmul_eff = (lmul_code_q == 2'd3) ? 2'd0 :
                 (is_i4 && (lmul_code_q == 2'd2)) ? 2'd1 : lmul_code_q;
      n_eff = (n_sel_q > 4'd4) ? 4'd4 : n_sel_q;
    end else begin
      if (is_i4) begin
        lmul_eff = (lmul_code_q == 2'd1) ? 2'd1 : 2'd0;
        n_eff    = (lmul_eff == 2'd1) ? ((n_sel_q > 4'd4) ? 4'd4 : n_sel_q) :
                                        ((n_sel_q > 4'd8) ? 4'd8 : n_sel_q);
      end else begin
        lmul_eff = (lmul_code_q == 2'd3) ? 2'd0 : lmul_code_q;
        n_eff    = (lmul_eff == 2'd2) ? ((n_sel_q > 4'd4) ? 4'd4 : n_sel_q) :
                                        ((n_sel_q > 4'd8) ? 4'd8 : n_sel_q);
      end
    end

    vd_base  = vd_zero_q ? 5'd0 : 5'd16;
    vs1_base = 5'd8;
    vs2_base = same_ab_q ? 5'd8 : 5'd12;

    passes   = (6'd1 << lmul_eff) << (is_i4 ? 1 : 0);
    pass_len = (n_eff < 4'd4) ? 6'd4 : {2'd0, n_eff};
    if (n_eff == 4'd0) done_cycle = 6'd3;
    else done_cycle = 6'd11 + (passes - 6'd1) * pass_len + {2'd0, n_eff};
  end

  wire [15:0] vl_eff = 16'(n_eff) << lmul_eff;
  wire [31:0] insn = {funct6, 1'b1, vs2_base, vs1_base, 3'b000, vd_base, 7'b1010111};

  // Compact bijective signed/unsigned register words: every byte is
  // {id[2*b+1], 5'b00000, id[2*b], !id[2*b]} in {8'h01 (+1), 8'h02 (+2),
  // 8'h81 (-127 / +129), 8'h82 (-126 / +130)}, where id is an invertible linear
  // map of {regno[4:0], row[2:0]} (all 256 (regno, row) pairs strictly distinct).
  // All four bytes (int8), both halfwords (int16: 16'h0101..8282), and both int4
  // halves (nibbles 4'h1/2/0/8) exercise positive and negative operands, packed
  // bit-17 borrow, and all four {altfmt_B, altfmt_A} signedness modes at VLEN=128
  // and VLEN=256, while 20 fixed-zero bits per word keep 27x18 multiplier cones
  // compact for 30-cycle bounded full-executor BMC (arbitrary full-width operands
  // are proved unboundedly in zvvm_int_lane_{i16,i8,i4}_prove and
  // zvvm_int_reduce_prove).
  function automatic logic [31:0] init_word(input int regno, input int row);
    logic [7:0] raw, id;
    logic [31:0] w;
    raw = {5'(regno), 3'(row)};
    id = {
      raw[7] ^ raw[3] ^ raw[0],
      raw[6] ^ raw[4] ^ raw[1],
      raw[5] ^ raw[2],
      raw[4],
      raw[3],
      raw[2],
      raw[1],
      raw[0]
    } ^ 8'h5a;
    for (int b = 0; b < 4; b++) begin
      w[8*b+:8] = {id[2*b+1], 5'b00000, id[2*b], !id[2*b]};
    end
    return w;
  endfunction

  function automatic logic [VLEN-1:0] init_reg(input int regno);
    logic [VLEN-1:0] v;
    for (int r = 0; r < Rows; r++) v[32*r+:32] = init_word(regno, r);
    return v;
  endfunction

  function automatic logic [31:0] pass_dot(input logic [1:0] p_idx);
    logic [31:0] acc, aw, bw;
    logic sa, sb;
    logic [4:0] reg_a, reg_b;
    logic half_sel;
    sa = !altfmt_q[0];
    sb = !altfmt_q[1];
    reg_a = vs1_base + (is_i4 ? {4'd0, p_idx[1]} : {3'd0, p_idx});
    reg_b = vs2_base + (is_i4 ? {4'd0, p_idx[1]} : {3'd0, p_idx});
    half_sel = p_idx[0];
    aw = init_word(int'(reg_a), int'(chk_row_eff));
    bw = init_word(int'(reg_b), int'(chk_col_q));
    acc = 32'd0;
    if (is_i16) begin
      for (int k = 0; k < 2; k++) begin
        logic signed [16:0] ax, bx;
        ax  = $signed({sa && aw[16*k+15], aw[16*k+:16]});
        bx  = $signed({sb && bw[16*k+15], bw[16*k+:16]});
        acc = acc + 32'(34'(ax) * 34'(bx));
      end
    end else if (is_i4) begin
      for (int k = 0; k < 4; k++) begin
        logic signed [4:0] ax, bx;
        logic [3:0] an, bn;
        an  = half_sel ? aw[16+4*k+:4] : aw[4*k+:4];
        bn  = half_sel ? bw[16+4*k+:4] : bw[4*k+:4];
        ax  = $signed({sa && an[3], an});
        bx  = $signed({sb && bn[3], bn});
        acc = acc + 32'(10'(ax) * 10'(bx));
      end
    end else begin
      for (int k = 0; k < 4; k++) begin
        logic signed [8:0] ax, bx;
        ax  = $signed({sa && aw[8*k+7], aw[8*k+:8]});
        bx  = $signed({sb && bw[8*k+7], bw[8*k+:8]});
        acc = acc + 32'(18'(ax) * 18'(bx));
      end
    end
    return acc;
  endfunction

  logic [31:0] c_chk_q, rpipe_c_q, rdata_c_q;
  logic [1:0][VLEN-1:0] rpipe_ab_q, rdata_ab_q;
  // Track the two read stages and byte writes of the watched cell only.
  // Repeating that word in other rows would hide a crossed C input.
  logic [VLEN-1:0] c_column;
  for (genvar r = 0; r < Rows; r++) begin : gen_c_row
    assign c_column[32*r+:32] = (chk_row_eff == RowBits'(r)) ? rdata_c_q : i_other_c[32*r+:32];
  end
  wire [3:0][VLEN-1:0] rdata_bus = {{VLEN{1'b0}}, c_column, rdata_ab_q[1], rdata_ab_q[0]};
  logic idle, we, flags_valid;
  logic [3:0][4:0] raddr;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  logic [Bytes-1:0] wbe;
  logic [4:0] flags;

  vec_matrix_exec #(
      .VLEN   (VLEN),
      .INT_EN (1'b1),
      .BF16_EN(1'b0)
  ) dut (
      .i_clk        (i_clk),
      .i_rst        (cycle == 6'd0),
      .i_valid      (cycle == 6'd1),
      .i_insn       (insn),
      .i_lmul       ({1'b0, lmul_eff}),
      .i_vl         (vl_eff),
      .i_altfmt     (altfmt_q),
      .i_frm        (3'd0),
      .o_idle       (idle),
      .o_raddr      (raddr),
      .i_rdata      (rdata_bus),
      .o_we         (we),
      .o_waddr      (waddr),
      .o_wdata      (wdata),
      .o_wbe        (wbe),
      .o_flags_valid(flags_valid),
      .o_flags      (flags)
  );

  logic [2:0] c_rd_v_q;
  logic [2:0][4:0] c_rd_a_q;
  logic [2:0] wr_pass_q;
  logic [31:0] ref_c_q;
  wire c_rd_now = dut.gen_int_exec.t4_valid_q;

  // Universal quantification over all (col, row) via unconstrained free indices.
  // A single pass_dot instance accumulates ref_c_q across cycles 1..4 (independently
  // of dut writes) and checks each individual pass write during cycles 11..26.
  wire ref_phase = (cycle >= 6'd1) && (cycle <= 6'd4);
  wire [1:0] dot_p_sel = ref_phase ? (cycle[1:0] - 2'd1) : wr_pass_q[1:0];
  wire [31:0] dot_val = pass_dot(dot_p_sel);
  wire [31:0] chk_init = init_word(int'(vd_base) + int'(chk_col_q), int'(chk_row_eff));

  always @(posedge i_clk) begin
    cycle <= cycle + 6'd1;
    if (cycle == 6'd0) begin
      {op_q, altfmt_q, lmul_code_q, n_sel_q, same_ab_q, vd_zero_q} <= i_case[11:0];
      chk_col_q <= i_chk_col[RowBits-1:0];
      chk_row_q <= init_row;
      c_chk_q <= init_word(
          int'(i_case[0] ? 5'd0 : 5'd16) + int'(i_chk_col[RowBits-1:0]), int'(init_row)
      );
      ref_c_q <= init_word(
          int'(i_case[0] ? 5'd0 : 5'd16) + int'(i_chk_col[RowBits-1:0]), int'(init_row)
      );
      rpipe_ab_q <= '0;
      rdata_ab_q <= '0;
      rpipe_c_q <= 32'd0;
      rdata_c_q <= 32'd0;
      c_rd_v_q <= '0;
      c_rd_a_q <= '0;
      wr_pass_q <= 3'd0;
    end else begin
      rpipe_ab_q[0] <= init_reg(int'(raddr[0]));
      rpipe_ab_q[1] <= init_reg(int'(raddr[1]));
      rdata_ab_q <= rpipe_ab_q;
      rpipe_c_q <= (raddr[2] == (vd_base + 5'(chk_col_q))) ? c_chk_q : 32'h5a5a_a5a5;
      rdata_c_q <= rpipe_c_q;

      if (ref_phase && (4'(chk_col_q) < n_eff) && ({4'd0, dot_p_sel} < passes)) begin
        ref_c_q <= ref_c_q + dot_val;
      end

      if (we && (waddr == (vd_base + 5'(chk_col_q)))) begin
        p_write_pass_bounds : assert ({3'd0, wr_pass_q} < passes);
        p_write_exact : assert (wdata[32*chk_row_eff+:32] == (c_chk_q + dot_val));
        wr_pass_q <= wr_pass_q + 3'd1;
        for (int b = 0; b < 4; b++) begin
          if (wbe[4*chk_row_eff+b]) c_chk_q[8*b+:8] <= wdata[32*chk_row_eff+8*b+:8];
        end
      end

      c_rd_v_q <= {c_rd_v_q[1:0], c_rd_now};
      c_rd_a_q <= {c_rd_a_q[1:0], raddr[2]};

      p_no_flags : assert (!flags_valid && (flags == 5'd0));
      p_ab_no_c_alias :
      assert (!dut.gen_int_exec.ab_read_en ||
              (((raddr[0] < vd_base) || (raddr[0] >= vd_base + 5'(Rows))) &&
               ((raddr[1] < vd_base) || (raddr[1] >= vd_base + 5'(Rows)))));
      p_c_interval :
      assert (!c_rd_now || !((c_rd_v_q[0] && (c_rd_a_q[0] == raddr[2])) ||
                             (c_rd_v_q[1] && (c_rd_a_q[1] == raddr[2])) ||
                             (c_rd_v_q[2] && (c_rd_a_q[2] == raddr[2]))));
      p_c_distance : assert ((we == c_rd_v_q[2]) && (!we || (waddr == c_rd_a_q[2])));
      if (we) begin
        p_wbe_full : assert (&wbe);
        p_waddr_bounds : assert ((waddr >= vd_base) && (waddr < vd_base + 5'(n_eff)));
      end
      if (n_eff == 4'd0) begin
        p_vl0_quiet : assert (!we);
      end
      if ((cycle >= 6'd2) && (cycle < done_cycle)) begin
        p_busy : assert (!idle);
      end
      if (cycle == done_cycle) begin
        p_idle_done : assert (idle);
        c_vl0 : cover (n_eff == 4'd0);
        c_n1_lmul2 : cover ((n_eff == 4'd1) && (lmul_eff == 2'd1) && !is_i4);
        c_full_tile : cover ((n_eff == 4'(Rows)) && !is_i16 && !is_i4);
        c_tail_preserved : cover ((n_eff == 4'(Rows - 1)) && (lmul_eff == 2'd0));
        c_same_ab : cover (same_ab_q && (n_eff == 4'd3) && (lmul_eff == 2'd1));
        c_vd0 : cover (vd_zero_q && (n_eff == 4'd2) && is_i16);
        c_i4_multi : cover (is_i4 && (n_eff == 4'd4) && (lmul_eff == 2'd1));
        c_lmul4 : cover (!is_i4 && (lmul_eff == 2'd2) && (n_eff == 4'd4));
      end
      if (cycle > done_cycle) begin
        p_post_done : assert (idle && !we);
      end
      if (cycle == 6'd28) begin
        p_pass_count : assert ({3'd0, wr_pass_q} == ((4'(chk_col_q) < n_eff) ? passes : 6'd0));
        p_vrf_exact : assert (c_chk_q == ref_c_q);
        c_vrf_exact_checked :
        cover ((done_cycle == 6'd27) && (4'(chk_col_q) < n_eff) &&
               (c_chk_q == ref_c_q) && (c_chk_q != chk_init));
      end
    end
  end
endmodule
