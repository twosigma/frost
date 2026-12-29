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

// Shared-B unsigned 27x18 DSP packing proof for vec_matrix_bf16_pair (t0..t3).
// Proves zero borrow (dsp*_p_q[17:16] == 0, [44:34] == 0), exact 16-bit
// unsigned products for both lo and hi rows simultaneously across all 96-bit
// inputs, and exact product-pair special metadata by unbounded k-induction
// with zero assumptions.
module zvvm_bf16_dsp_formal (
    input logic        i_clk,
    input logic [31:0] i_a_lo,
    input logic [31:0] i_a_hi,
    input logic [31:0] i_b
);
  logic [31:0] s_lo, s_hi;
  logic [4:0] fl_lo, fl_hi;

  vec_matrix_bf16_pair dut (
      .i_clk  (i_clk),
      .i_a_lo (i_a_lo),
      .i_a_hi (i_a_hi),
      .i_b    (i_b),
      .o_s_lo (s_lo),
      .o_s_hi (s_hi),
      .o_fl_lo(fl_lo),
      .o_fl_hi(fl_hi)
  );

  logic [2:0] v_q = 3'd0;
  logic [31:0] a_lo_q[3];
  logic [31:0] a_hi_q[3];
  logic [31:0] b_q[3];

  always @(posedge i_clk) begin
    v_q       <= {v_q[1:0], 1'b1};
    a_lo_q[0] <= i_a_lo;
    a_hi_q[0] <= i_a_hi;
    b_q[0]    <= i_b;
    for (int s = 1; s < 3; s++) begin
      a_lo_q[s] <= a_lo_q[s-1];
      a_hi_q[s] <= a_hi_q[s-1];
      b_q[s]    <= b_q[s-1];
    end
  end

  function automatic logic [7:0] ref_mag(input logic [15:0] x);
    return (x[14:7] == 8'd0) ? {1'b0, x[6:0]} : {1'b1, x[6:0]};
  endfunction

  function automatic logic ref_is_zero(input logic [15:0] x);
    return (x[14:0] == 15'd0);
  endfunction

  function automatic logic ref_is_inf(input logic [15:0] x);
    return (x[14:7] == 8'hFF) && (x[6:0] == 7'd0);
  endfunction

  function automatic logic ref_is_nan(input logic [15:0] x);
    return (x[14:7] == 8'hFF) && (x[6:0] != 7'd0);
  endfunction

  function automatic logic ref_is_snan(input logic [15:0] x);
    return ref_is_nan(x) && !x[6];
  endfunction

  // The product of zero and infinity is invalid. A NaN operand
  // also rules out a zero product, for either sign of the zero.
  function automatic logic ref_prod_zero(input logic [15:0] a, input logic [15:0] b);
    return (ref_is_zero(a) && (b[14:7] != 8'hff)) || (ref_is_zero(b) && (a[14:7] != 8'hff));
  endfunction

  function automatic logic signed [9:0] ref_prod_exp(input logic [15:0] a, input logic [15:0] b);
    logic [7:0] ea, eb;
    ea = (a[14:7] == 8'd0) ? 8'd1 : a[14:7];
    eb = (b[14:7] == 8'd0) ? 8'd1 : b[14:7];
    return $signed({2'b00, ea}) + $signed({2'b00, eb}) - 10'sd268;
  endfunction

  function automatic logic [3:0] ref_pair_spec(input logic [15:0] a0, input logic [15:0] b0,
                                               input logic [15:0] a1, input logic [15:0] b1);
    logic inv0, inv1, nan0, nan1, inf0, inf1, s0, s1;
    logic inv, is_nan, is_inf, inf_sign;
    s0 = a0[15] ^ b0[15];
    s1 = a1[15] ^ b1[15];
    inv0 = ref_is_snan(a0) || ref_is_snan(b0) || (ref_is_inf(a0) && ref_is_zero(b0)) ||
        (ref_is_zero(a0) && ref_is_inf(b0));
    inv1 = ref_is_snan(a1) || ref_is_snan(b1) || (ref_is_inf(a1) && ref_is_zero(b1)) ||
        (ref_is_zero(a1) && ref_is_inf(b1));
    nan0 = ref_is_nan(a0) || ref_is_nan(b0) || inv0;
    nan1 = ref_is_nan(a1) || ref_is_nan(b1) || inv1;
    inf0 = !nan0 && (ref_is_inf(a0) || ref_is_inf(b0));
    inf1 = !nan1 && (ref_is_inf(a1) || ref_is_inf(b1));
    inv = inv0 || inv1 || (inf0 && inf1 && (s0 != s1));
    is_nan = inv || nan0 || nan1;
    is_inf = !is_nan && (inf0 || inf1);
    inf_sign = inf0 ? s0 : s1;
    return {inv, is_nan, is_inf, inf_sign};
  endfunction

  wire [15:0] a0_lo = a_lo_q[2][15:0];
  wire [15:0] a1_lo = a_lo_q[2][31:16];
  wire [15:0] a0_hi = a_hi_q[2][15:0];
  wire [15:0] a1_hi = a_hi_q[2][31:16];
  wire [15:0] b0 = b_q[2][15:0];
  wire [15:0] b1 = b_q[2][31:16];

  wire [15:0] exp_p0_lo = 16'(ref_mag(a0_lo)) * 16'(ref_mag(b0));
  wire [15:0] exp_p1_lo = 16'(ref_mag(a1_lo)) * 16'(ref_mag(b1));
  wire [15:0] exp_p0_hi = 16'(ref_mag(a0_hi)) * 16'(ref_mag(b0));
  wire [15:0] exp_p1_hi = 16'(ref_mag(a1_hi)) * 16'(ref_mag(b1));

  wire [ 3:0] exp_spec_lo = ref_pair_spec(a0_lo, b0, a1_lo, b1);
  wire [ 3:0] exp_spec_hi = ref_pair_spec(a0_hi, b0, a1_hi, b1);

  always_comb begin
    if (v_q[2]) begin
      p_dsp0_no_borrow : assert ((dut.dsp0_p_q[17:16] == 2'b00) && (dut.dsp0_p_q[44:34] == 11'd0));
      p_dsp1_no_borrow : assert ((dut.dsp1_p_q[17:16] == 2'b00) && (dut.dsp1_p_q[44:34] == 11'd0));
      p_prod_lo_exact :
      assert ((dut.dsp0_p_q[15:0] == exp_p0_lo) && (dut.dsp1_p_q[15:0] == exp_p1_lo));
      p_prod_hi_exact :
      assert ((dut.dsp0_p_q[33:18] == exp_p0_hi) && (dut.dsp1_p_q[33:18] == exp_p1_hi));
      p_sign_lo_exact :
      assert ((dut.gen_lane[0].t3_s0_q == (a0_lo[15] ^ b0[15])) &&
              (dut.gen_lane[0].t3_s1_q == (a1_lo[15] ^ b1[15])));
      p_sign_hi_exact :
      assert ((dut.gen_lane[1].t3_s0_q == (a0_hi[15] ^ b0[15])) &&
              (dut.gen_lane[1].t3_s1_q == (a1_hi[15] ^ b1[15])));
      p_zero_lo_exact :
      assert ((dut.gen_lane[0].t3_z0_q == ref_prod_zero(
          a0_lo, b0
      )) && (dut.gen_lane[0].t3_z1_q == ref_prod_zero(
          a1_lo, b1
      )));
      p_zero_hi_exact :
      assert ((dut.gen_lane[1].t3_z0_q == ref_prod_zero(
          a0_hi, b0
      )) && (dut.gen_lane[1].t3_z1_q == ref_prod_zero(
          a1_hi, b1
      )));
      p_spec_lo_exact :
      assert (({dut.gen_lane[0].t3_spec_q.inv, dut.gen_lane[0].t3_spec_q.is_nan,
                dut.gen_lane[0].t3_spec_q.is_inf, dut.gen_lane[0].t3_spec_q.inf_sign}) ==
              exp_spec_lo);
      p_spec_hi_exact :
      assert (({dut.gen_lane[1].t3_spec_q.inv, dut.gen_lane[1].t3_spec_q.is_nan,
                dut.gen_lane[1].t3_spec_q.is_inf, dut.gen_lane[1].t3_spec_q.inf_sign}) ==
              exp_spec_hi);
      p_exp_lo_exact :
      assert ((dut.gen_lane[0].t3_e0_q == ref_prod_exp(
          a0_lo, b0
      )) && (dut.gen_lane[0].t3_e1_q == ref_prod_exp(
          a1_lo, b1
      )));
      p_exp_hi_exact :
      assert ((dut.gen_lane[1].t3_e0_q == ref_prod_exp(
          a0_hi, b0
      )) && (dut.gen_lane[1].t3_e1_q == ref_prod_exp(
          a1_hi, b1
      )));

      c_max_both_rows :
      cover ((exp_p0_lo == 16'd65025) && (exp_p0_hi == 16'd65025) && (exp_p1_lo == 16'd65025) &&
             (exp_p1_hi == 16'd65025));
      c_zero_times_inf : cover (exp_spec_lo[3] && ref_is_zero(a0_lo) && ref_is_inf(b0));
      c_inf_minus_inf : cover (exp_spec_hi[3] && ref_is_inf(a0_hi) && ref_is_inf(a1_hi));
      c_snan_and_qnan : cover (exp_spec_lo[3] && ref_is_snan(a0_lo) && ref_is_nan(a1_lo));
    end
  end
endmodule

// Post-DSP (t3 -> t8) RTO two-product sum equivalence proof for
// vec_matrix_bf16_pair (lo or hi row) against an independent 58-bit exact
// floor-plus-remainder RTO oracle with zero assumptions. Composes directly
// with zvvm_bf16_dsp_formal (which proves t0 -> t3 exact 16-bit products,
// signs, exponents, zero flags and special metadata across all 96-bit inputs).
module zvvm_bf16_equiv #(
    parameter bit CHECK_HI = 1'b0
) (
    input logic        i_clk,
    input logic [31:0] i_a,
    input logic [31:0] i_b
);
  logic [31:0] s_lo, s_hi;
  logic [4:0] fl_lo, fl_hi;

  vec_matrix_bf16_pair dut (
      .i_clk  (i_clk),
      .i_a_lo (CHECK_HI ? 32'd0 : i_a),
      .i_a_hi (CHECK_HI ? i_a : 32'd0),
      .i_b    (i_b),
      .o_s_lo (s_lo),
      .o_s_hi (s_hi),
      .o_fl_lo(fl_lo),
      .o_fl_hi(fl_hi)
  );

  // Sample t3 DSP/metadata outputs directly from dut so k-induction at depth 5
  // proves t3 -> t8 over every valid product pair without duplicating the DSP
  // multipliers (already proved by zvvm_bf16_dsp_formal).
  wire [15:0] t3_p0 = CHECK_HI ? dut.prod0_vec[1] : dut.prod0_vec[0];
  wire [15:0] t3_p1 = CHECK_HI ? dut.prod1_vec[1] : dut.prod1_vec[0];
  wire t3_s0 = CHECK_HI ? dut.gen_lane[1].t3_s0_q : dut.gen_lane[0].t3_s0_q;
  wire t3_s1 = CHECK_HI ? dut.gen_lane[1].t3_s1_q : dut.gen_lane[0].t3_s1_q;
  wire signed [9:0] t3_e0 = CHECK_HI ? dut.gen_lane[1].t3_e0_q : dut.gen_lane[0].t3_e0_q;
  wire signed [9:0] t3_e1 = CHECK_HI ? dut.gen_lane[1].t3_e1_q : dut.gen_lane[0].t3_e1_q;
  wire t3_z0 = CHECK_HI ? dut.gen_lane[1].t3_z0_q : dut.gen_lane[0].t3_z0_q;
  wire t3_z1 = CHECK_HI ? dut.gen_lane[1].t3_z1_q : dut.gen_lane[0].t3_z1_q;
  wire t3_inv = CHECK_HI ? dut.gen_lane[1].t3_spec_q.inv : dut.gen_lane[0].t3_spec_q.inv;
  wire t3_is_nan = CHECK_HI ? dut.gen_lane[1].t3_spec_q.is_nan : dut.gen_lane[0].t3_spec_q.is_nan;
  wire t3_is_inf = CHECK_HI ? dut.gen_lane[1].t3_spec_q.is_inf : dut.gen_lane[0].t3_spec_q.is_inf;
  wire t3_inf_sign =
      CHECK_HI ? dut.gen_lane[1].t3_spec_q.inf_sign : dut.gen_lane[0].t3_spec_q.inf_sign;

  // Reachable BF16 product-pair domain invariant established by t0 -> t3:
  // each finite product has e in [-266, 240], p in [0, 65025], z == (p == 0),
  // and if nonzero either at least one factor is normal (p >= 128) or both are
  // subnormal (e == -266).
  wire p0_in_range = (t3_e0 >= -10'sd266) && (t3_e0 <= 10'sd240) &&
                     (t3_z0 == (t3_p0 == 16'd0)) && (t3_p0 <= 16'd65025) &&
                     (t3_z0 || (t3_p0 >= 16'd128) || (t3_e0 == -10'sd266));
  wire p1_in_range = (t3_e1 >= -10'sd266) && (t3_e1 <= 10'sd240) &&
                     (t3_z1 == (t3_p1 == 16'd0)) && (t3_p1 <= 16'd65025) &&
                     (t3_z1 || (t3_p1 >= 16'd128) || (t3_e1 == -10'sd266));
  wire ok_t3 = t3_is_nan || t3_is_inf || (p0_in_range && p1_in_range);

  // Independent 58-bit exact floor + nonzero-remainder RTO reference oracle.
  // Represents |p0*2^e0 + p1*2^e1| = (mag + theta) * 2^base_e where 0 <= theta < 1
  // and theta > 0 iff rem_gt0, with no guard-bit sticky-jam approximation.
  function automatic logic [36:0] oracle_rto_t3(
      input logic [15:0] p0, input logic [15:0] p1, input logic signed [9:0] e0,
      input logic signed [9:0] e1, input logic s0, input logic s1, input logic z0, input logic z1,
      input logic inv, input logic is_nan, input logic is_inf, input logic inf_sign);
    logic big_s, sm_s, sign, rem_gt0, tail_nz, sub;
    logic signed [9:0] big_e, sm_e, base_e, lead, q_bit;
    logic signed [10:0] delta, sh;
    logic [15:0] big_p, sm_p;
    logic [57:0] big_sc, sm_val, sm_sc, mag, lost_mask;
    logic [5:0] lead_bit;
    logic [23:0] sig_raw, sig_rto;
    logic dropped, inexact;
    logic [ 7:0] exp_field;
    logic [31:0] bits;
    logic [ 4:0] fl;

    if (is_nan) begin
      return {inv, 4'b0000, 32'h7FC0_0000};
    end else if (is_inf) begin
      return {5'b00000, inf_sign, 8'hFF, 23'd0};
    end else if (z0 && z1) begin
      return {5'b00000, 32'h0000_0000};
    end

    if (z0) begin
      sign    = s1;
      mag     = {42'd0, p1};
      base_e  = e1;
      rem_gt0 = 1'b0;
    end else if (z1) begin
      sign    = s0;
      mag     = {42'd0, p0};
      base_e  = e0;
      rem_gt0 = 1'b0;
    end else begin
      if (e1 > e0) begin
        big_s = s1;
        big_e = e1;
        big_p = p1;
        sm_s  = s0;
        sm_e  = e0;
        sm_p  = p0;
      end else begin
        big_s = s0;
        big_e = e0;
        big_p = p0;
        sm_s  = s1;
        sm_e  = e1;
        sm_p  = p1;
      end
      delta  = $signed({big_e[9], big_e}) - $signed({sm_e[9], sm_e});
      base_e = big_e - 10'sd41;
      big_sc = {1'b0, big_p, 41'd0};
      sm_val = {1'b0, sm_p, 41'd0};
      if (delta >= 11'sd57) begin
        sm_sc   = 58'd0;
        tail_nz = 1'b1;
      end else begin
        logic [5:0] delta_u;
        delta_u   = delta[5:0];
        sm_sc     = sm_val >> delta_u;
        lost_mask = 58'd0;
        for (int m = 0; m < 58; m++) lost_mask[m] = (delta_u > 6'(m));
        tail_nz = |(sm_val & lost_mask);
      end
      sub = big_s ^ sm_s;
      if (!sub) begin
        sign    = big_s;
        mag     = big_sc + sm_sc;
        rem_gt0 = tail_nz;
      end else if (tail_nz) begin
        sign    = big_s;
        mag     = big_sc - sm_sc - 58'd1;
        rem_gt0 = 1'b1;
      end else if (big_sc == sm_sc) begin
        return {5'b00000, 32'h0000_0000};
      end else if (big_sc > sm_sc) begin
        sign    = big_s;
        mag     = big_sc - sm_sc;
        rem_gt0 = 1'b0;
      end else begin
        sign    = sm_s;
        mag     = sm_sc - big_sc;
        rem_gt0 = 1'b0;
      end
    end

    lead_bit = 6'd0;
    for (int b = 0; b < 58; b++) begin
      if (mag[b]) lead_bit = 6'(b);
    end
    lead = base_e + $signed({4'b0000, lead_bit});
    if (lead > 10'sd127) begin
      return {5'b00101, sign, 31'h7F7F_FFFF};
    end

    q_bit = (lead < -10'sd126) ? -10'sd149 : (lead - 10'sd23);
    sh    = $signed({q_bit[9], q_bit}) - $signed({base_e[9], base_e});
    if (sh <= 11'sd0) begin
      logic [4:0] lsh;
      lsh     = 5'(-sh);
      sig_raw = mag[23:0] << lsh;
      dropped = 1'b0;
    end else if (sh >= 11'sd58) begin
      sig_raw = 24'd0;
      dropped = 1'b1;
    end else begin
      logic [5:0] sh_u;
      sh_u      = sh[5:0];
      sig_raw   = 24'(mag >> sh_u);
      lost_mask = 58'd0;
      for (int m = 0; m < 58; m++) lost_mask[m] = (sh_u > 6'(m));
      dropped = |(mag & lost_mask);
    end
    inexact   = dropped || rem_gt0;
    sig_rto   = sig_raw | {23'd0, inexact};
    exp_field = sig_rto[23] ? (lead[7:0] + 8'd127) : 8'd0;
    bits      = {sign, exp_field, sig_rto[22:0]};
    fl        = {3'b000, (inexact && (lead < -10'sd126)), inexact};
    return {fl, bits};
  endfunction

  logic [4:0] ok_q = 5'd0;
  logic [36:0] ref_pipe_q[5];
  logic [7:0] cov_v_q = 8'd0;
  logic [31:0] a_pipe_q[8];
  logic [31:0] b_pipe_q[8];

  wire [36:0] ref_t3 = oracle_rto_t3(
      t3_p0,
      t3_p1,
      t3_e0,
      t3_e1,
      t3_s0,
      t3_s1,
      t3_z0,
      t3_z1,
      t3_inv,
      t3_is_nan,
      t3_is_inf,
      t3_inf_sign
  );

  always @(posedge i_clk) begin
    ok_q          <= {ok_q[3:0], ok_t3};
    ref_pipe_q[0] <= ref_t3;
    for (int s = 1; s < 5; s++) ref_pipe_q[s] <= ref_pipe_q[s-1];

    cov_v_q     <= {cov_v_q[6:0], 1'b1};
    a_pipe_q[0] <= i_a;
    b_pipe_q[0] <= i_b;
    for (int s = 1; s < 8; s++) begin
      a_pipe_q[s] <= a_pipe_q[s-1];
      b_pipe_q[s] <= b_pipe_q[s-1];
    end
  end

  wire [31:0] dut_s = CHECK_HI ? s_hi : s_lo;
  wire [ 4:0] dut_fl = CHECK_HI ? fl_hi : fl_lo;
  wire [31:0] ref_s = ref_pipe_q[4][31:0];
  wire [ 4:0] ref_fl = ref_pipe_q[4][36:32];

  always_comb begin
    // The t3 domain must hold for every issued pair after the multiplier
    // fills. Check the comparison enable at t8 as well as the result.
    if (cov_v_q[2]) p_t3_domain : assert (ok_t3);
    if (cov_v_q[7]) p_t8_valid : assert (ok_q[4]);
    if (ok_q[4]) begin
      p_s_exact : assert (dut_s == ref_s);
      p_fl_exact : assert (dut_fl == ref_fl);
    end
    if (cov_v_q[7]) begin
      // Reachability covers for tight guard-bit, zero-loses, overflow, subnormal, and specials.
      c_tight_17g_a :
      cover ((a_pipe_q[7] == {16'h4B00, 16'h7F00}) && (b_pipe_q[7] == {16'h1914, 16'h8001}) &&
             (dut_s == 32'hBC7F_FFFF) && (dut_fl == 5'b00001));
      c_tight_17g_b :
      cover ((a_pipe_q[7] == {16'hB881, 16'h7F00}) && (b_pipe_q[7] == {16'h3800, 16'h0001}) &&
             (dut_s == 32'h3C7F_FFFD) && (dut_fl == 5'b00001));
      c_tight_17g_c :
      cover ((a_pipe_q[7] == {16'h3F81, 16'h0001}) && (b_pipe_q[7] == {16'hB1E7, 16'h7F00}) &&
             (dut_s == 32'h3C7F_FFF9) && (dut_fl == 5'b00001));
      c_zero_loses :
      cover ((a_pipe_q[7] == {16'h1F80, 16'h7F00}) && (b_pipe_q[7] == {16'hAEA5, 16'h8000}) &&
             (dut_s == 32'h8EA5_0000) && (dut_fl == 5'b00000));
      c_ovf_rto :
      cover ((a_pipe_q[7] == {16'h3F80, 16'h5F80}) && (b_pipe_q[7] == {16'h3F80, 16'h5F80}) &&
             (dut_s == 32'h7F7F_FFFF) && (dut_fl == 5'b00101));
      c_sub_uf_nx :
      cover ((a_pipe_q[7] == {16'h0000, 16'h0001}) && (b_pipe_q[7] == {16'h0000, 16'h0001}) &&
             (dut_s == 32'h0000_0001) && (dut_fl == 5'b00011));
      c_exact_cancel :
      cover ((a_pipe_q[7] == {16'hBF80, 16'h3F80}) && (b_pipe_q[7] == {16'h4000, 16'h4000}) &&
             (dut_s == 32'h0000_0000) && (dut_fl == 5'b00000));
      c_zero_inf_nv :
      cover ((a_pipe_q[7] == {16'h3F80, 16'h0000}) && (b_pipe_q[7] == {16'h3F80, 16'h7F80}) &&
             (dut_s == 32'h7FC0_0000) && (dut_fl == 5'b10000));
      c_inf_sub_nv :
      cover ((a_pipe_q[7] == {16'hFF80, 16'h7F80}) && (b_pipe_q[7] == {16'h3F80, 16'h3F80}) &&
             (dut_s == 32'h7FC0_0000) && (dut_fl == 5'b10000));
    end
  end
endmodule

// Check the sequencer, VRF protocol, destination group and flags at VLEN
// 128 and 256. Each mode explores m1 and m2 through N=Rows and m4 through
// N=2, both destination bases, every column and row, and all five rounding
// modes. Mode 0 checks exact addressing with separate or aliased sources.
// Mode 1 includes rounding, signed zero, overflow and subnormals. Mode 2
// checks late invalid operations after a NaN, including an extra VLEN 256
// m4, N=3 case with shared operands and a signaling NaN. Mode 3 isolates
// tail signaling NaNs. CHECK_* partitions select subsets of these cases.
module zvvm_bf16_exec_formal #(
    parameter int unsigned VLEN          = 256,
    parameter int          CHECK_MODE    = -1,
    parameter int          CHECK_LMUL    = -1,
    parameter int          CHECK_SAME_AB = -1
) (
    input logic        i_clk,
    input logic [15:0] i_case,
    input logic [ 2:0] i_chk_col,
    input logic [ 2:0] i_chk_row
);
  localparam int unsigned Rows = VLEN / 32;
  localparam int unsigned Bf16Lanes = Rows / 2;
  localparam int unsigned Bytes = VLEN / 8;
  localparam int unsigned HalfBytes = Bytes / 2;
  localparam int unsigned RowBits = $clog2(Rows);
  localparam logic [Bytes-1:0] LoHalfBe = {{HalfBytes{1'b0}}, {HalfBytes{1'b1}}};
  localparam logic [Bytes-1:0] HiHalfBe = {{HalfBytes{1'b1}}, {HalfBytes{1'b0}}};
  localparam logic [5:0] CheckCycle = (VLEN == 128) ? 6'd43 :
      (CHECK_LMUL == 0) ? 6'd34 :
      ((CHECK_LMUL == 2) && ((CHECK_MODE == 0) || (CHECK_MODE == 3))) ? 6'd43 : 6'd50;

  logic [5:0] cycle = 6'd0;
  logic [1:0] mode_q, lmul_code_q;
  logic [2:0] frm_raw_q;
  logic [3:0] n_sel_q;
  logic same_ab_raw_q, vd_zero_q;
  logic [RowBits-1:0] chk_col_q, chk_row_q;

  logic [1:0] mode_eff, lmul_eff;
  logic [2:0] frm_eff;
  logic [3:0] n_eff;
  wire select_alias = (CHECK_SAME_AB >= 0) ? 1'(CHECK_SAME_AB) : same_ab_raw_q;
  logic same_ab_eff, late_snan_alias;
  logic [4:0] vd_base, vs1_base, vs2_base;
  logic [5:0] passes, two_n, pass_len, done_cycle;

  always_comb begin
    mode_eff = (CHECK_MODE >= 0) ? 2'(CHECK_MODE) : mode_q;
    lmul_eff = (CHECK_LMUL >= 0) ? 2'(CHECK_LMUL) : ((lmul_code_q == 2'd3) ? 2'd0 : lmul_code_q);
    frm_eff = (frm_raw_q > 3'd4) ? 3'd0 : frm_raw_q;
    // At VLEN 256 the mode 2 partition checks at cycle 50. Four passes
    // over three columns finish at cycle 44, after the VLEN 128 check.
    late_snan_alias = (VLEN == 256) && (mode_eff == 2'd2) && (lmul_eff == 2'd2) &&
        select_alias && (n_sel_q == 4'd3);
    same_ab_eff = (mode_eff == 2'd0) ? select_alias : late_snan_alias;

    if (late_snan_alias) begin
      n_eff = 4'd3;
    end else if (lmul_eff == 2'd2) begin
      n_eff = (n_sel_q > 4'd2) ? 4'd2 : n_sel_q;
    end else begin
      n_eff = (n_sel_q > 4'(Rows)) ? 4'(Rows) : n_sel_q;
    end

    vd_base  = vd_zero_q ? 5'd0 : 5'd16;
    vs1_base = 5'd8;
    vs2_base = same_ab_eff ? 5'd8 : 5'd12;

    passes   = 6'd1 << lmul_eff;
    two_n    = {1'b0, n_eff, 1'b0};
    pass_len = (two_n < 6'd7) ? 6'd7 : two_n;
    if (n_eff == 4'd0) done_cycle = 6'd3;
    else done_cycle = 6'd17 + (passes - 6'd1) * pass_len + two_n;
  end

  wire [15:0] vl_eff = 16'(n_eff) << lmul_eff;
  wire [31:0] insn = {6'b010101, 1'b1, vs2_base, vs1_base, 3'b001, vd_base, 7'b1010111};

  function automatic logic [31:0] u10_to_fp32(input logic [9:0] v);
    logic [ 3:0] msb;
    logic [ 7:0] exp;
    logic [23:0] shifted;
    if (v == 10'd0) return 32'h0000_0000;
    msb = 4'd0;
    for (int b = 0; b < 10; b++) begin
      if (v[b]) msb = 4'(b);
    end
    exp     = 8'd127 + {4'd0, msb};
    shifted = {14'd0, v} << (5'd23 - {1'b0, msb});
    return {1'b0, exp, shifted[22:0]};
  endfunction

  function automatic logic [15:0] u3_to_bf16(input logic [2:0] v);
    logic [31:0] f32;
    f32 = u10_to_fp32({7'd0, v});
    return f32[31:16];
  endfunction

  // Mode 0/3 small exact positive integer helpers (sums stay exact in FP32, 0 flags).
  function automatic logic [2:0] m0_elem0(input int regno, input int row);
    return 3'd1 + 3'((regno * 3 + row) % 7);
  endfunction

  function automatic logic [2:0] m0_elem1(input int regno, input int row);
    return 3'd1 + 3'((regno * 5 + row * 2 + 1) % 7);
  endfunction

  function automatic logic [4:0] m0_c_init(input int col, input int row, input logic vdz);
    return 5'd1 + 5'((col * 7 + row * 3 + (vdz ? 2 : 0)) % 31);
  endfunction

  // Mode 1 operands (4x4 periodic across rows/cols).
  function automatic logic [31:0] m1_a_word(input int step, input int rm);
    if (step == 0) begin
      case (rm)
        0: return {16'h3E3D, 16'h41C3};
        1: return {16'h8000, 16'h8000};
        2: return {16'hB881, 16'h7F00};
        default: return {16'h3F80, 16'h5F80};
      endcase
    end else begin
      case (rm)
        0: return {16'h0000, 16'h0000};
        1: return {16'h8000, 16'h8000};
        2: return {16'h0001, 16'h0001};
        default: return {16'h3F80, 16'h3F80};
      endcase
    end
  endfunction

  function automatic logic [31:0] m1_b_word(input int step, input int cm);
    if (step == 0) begin
      case (cm)
        0: return {16'h3B01, 16'h4030};
        1: return {16'h3800, 16'h0001};
        2: return {16'hAEA5, 16'h8000};
        default: return {16'h3F80, 16'h5F80};
      endcase
    end else begin
      if (cm == 0) return {16'h0001, 16'h0001};
      else return {16'h3F80, 16'h3F80};
    end
  endfunction

  function automatic logic [31:0] m1_c_word(input int cm, input int rm);
    case (rm)
      0: return 32'hBE5F_EB97;
      1: return 32'h8000_0000;
      2: return (cm == 2) ? 32'h0000_0000 : 32'h3C80_0000;
      default: return (cm == 0) ? 32'hBF80_0000 : 32'h3F80_0000;
    endcase
  endfunction

  // Mode 1 exact {flags[4:0], fp32[31:0]} reference table from verif/models/zvvm_ref.py.
  function automatic logic [36:0] m1_expected(input logic [1:0] lm, input logic [1:0] cm,
                                              input logic [1:0] rm, input logic [2:0] frm);
    case ({
      lm, cm, rm, frm
    })
      {2'd0, 2'd0, 2'd0, 3'd0} : return {5'h01, 32'h4285a039};
      {2'd0, 2'd0, 2'd0, 3'd1} : return {5'h01, 32'h4285a039};
      {2'd0, 2'd0, 2'd0, 3'd2} : return {5'h01, 32'h4285a039};
      {2'd0, 2'd0, 2'd0, 3'd3} : return {5'h01, 32'h4285a03a};
      {2'd0, 2'd0, 2'd0, 3'd4} : return {5'h01, 32'h4285a039};
      {2'd0, 2'd0, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd0, 2'd0, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd0, 2'd0, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd0, 2'd0, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd0, 2'd0, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd0, 2'd0, 2'd2, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd0, 2'd2, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd0, 2'd2, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd0, 2'd2, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd0, 2'd0, 2'd2, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd0, 2'd3, 3'd0} : return {5'h01, 32'h60300001};
      {2'd0, 2'd0, 2'd3, 3'd1} : return {5'h01, 32'h60300000};
      {2'd0, 2'd0, 2'd3, 3'd2} : return {5'h01, 32'h60300000};
      {2'd0, 2'd0, 2'd3, 3'd3} : return {5'h01, 32'h60300001};
      {2'd0, 2'd0, 2'd3, 3'd4} : return {5'h01, 32'h60300001};
      {2'd0, 2'd1, 2'd0, 3'd0} : return {5'h01, 32'hbe5fea1d};
      {2'd0, 2'd1, 2'd0, 3'd1} : return {5'h01, 32'hbe5fea1c};
      {2'd0, 2'd1, 2'd0, 3'd2} : return {5'h01, 32'hbe5fea1d};
      {2'd0, 2'd1, 2'd0, 3'd3} : return {5'h01, 32'hbe5fea1c};
      {2'd0, 2'd1, 2'd0, 3'd4} : return {5'h01, 32'hbe5fea1d};
      {2'd0, 2'd1, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd0, 2'd1, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd0, 2'd1, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd0, 2'd1, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd0, 2'd1, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd0, 2'd1, 2'd2, 3'd0} : return {5'h01, 32'h3cfffffe};
      {2'd0, 2'd1, 2'd2, 3'd1} : return {5'h01, 32'h3cfffffe};
      {2'd0, 2'd1, 2'd2, 3'd2} : return {5'h01, 32'h3cfffffe};
      {2'd0, 2'd1, 2'd2, 3'd3} : return {5'h01, 32'h3cffffff};
      {2'd0, 2'd1, 2'd2, 3'd4} : return {5'h01, 32'h3cffffff};
      {2'd0, 2'd1, 2'd3, 3'd0} : return {5'h01, 32'h3f800100};
      {2'd0, 2'd1, 2'd3, 3'd1} : return {5'h01, 32'h3f800100};
      {2'd0, 2'd1, 2'd3, 3'd2} : return {5'h01, 32'h3f800100};
      {2'd0, 2'd1, 2'd3, 3'd3} : return {5'h01, 32'h3f800101};
      {2'd0, 2'd1, 2'd3, 3'd4} : return {5'h01, 32'h3f800100};
      {2'd0, 2'd2, 2'd0, 3'd0} : return {5'h01, 32'hbe5feb97};
      {2'd0, 2'd2, 2'd0, 3'd1} : return {5'h01, 32'hbe5feb97};
      {2'd0, 2'd2, 2'd0, 3'd2} : return {5'h01, 32'hbe5feb98};
      {2'd0, 2'd2, 2'd0, 3'd3} : return {5'h01, 32'hbe5feb97};
      {2'd0, 2'd2, 2'd0, 3'd4} : return {5'h01, 32'hbe5feb97};
      {2'd0, 2'd2, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd0, 2'd2, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd0, 2'd2, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd0, 2'd2, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd0, 2'd2, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd0, 2'd2, 2'd2, 3'd0} : return {5'h00, 32'h27a64a00};
      {2'd0, 2'd2, 2'd2, 3'd1} : return {5'h00, 32'h27a64a00};
      {2'd0, 2'd2, 2'd2, 3'd2} : return {5'h00, 32'h27a64a00};
      {2'd0, 2'd2, 2'd2, 3'd3} : return {5'h00, 32'h27a64a00};
      {2'd0, 2'd2, 2'd2, 3'd4} : return {5'h00, 32'h27a64a00};
      {2'd0, 2'd2, 2'd3, 3'd0} : return {5'h01, 32'h3f800000};
      {2'd0, 2'd2, 2'd3, 3'd1} : return {5'h01, 32'h3f7fffff};
      {2'd0, 2'd2, 2'd3, 3'd2} : return {5'h01, 32'h3f7fffff};
      {2'd0, 2'd2, 2'd3, 3'd3} : return {5'h01, 32'h3f800000};
      {2'd0, 2'd2, 2'd3, 3'd4} : return {5'h01, 32'h3f800000};
      {2'd0, 2'd3, 2'd0, 3'd0} : return {5'h01, 32'h61c30001};
      {2'd0, 2'd3, 2'd0, 3'd1} : return {5'h01, 32'h61c30000};
      {2'd0, 2'd3, 2'd0, 3'd2} : return {5'h01, 32'h61c30000};
      {2'd0, 2'd3, 2'd0, 3'd3} : return {5'h01, 32'h61c30001};
      {2'd0, 2'd3, 2'd0, 3'd4} : return {5'h01, 32'h61c30001};
      {2'd0, 2'd3, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd0, 2'd3, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd0, 2'd3, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd0, 2'd3, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd0, 2'd3, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd0, 2'd3, 2'd2, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd2, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd2, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd2, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd0, 2'd3, 2'd2, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd3, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd3, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd3, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd0, 2'd3, 2'd3, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd0, 2'd3, 2'd3, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd0, 2'd0, 3'd0} : return {5'h01, 32'h4285a039};
      {2'd1, 2'd0, 2'd0, 3'd1} : return {5'h01, 32'h4285a039};
      {2'd1, 2'd0, 2'd0, 3'd2} : return {5'h01, 32'h4285a039};
      {2'd1, 2'd0, 2'd0, 3'd3} : return {5'h01, 32'h4285a03a};
      {2'd1, 2'd0, 2'd0, 3'd4} : return {5'h01, 32'h4285a039};
      {2'd1, 2'd0, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd1, 2'd0, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd1, 2'd0, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd1, 2'd0, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd1, 2'd0, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd1, 2'd0, 2'd2, 3'd0} : return {5'h07, 32'h7f7fffff};
      {2'd1, 2'd0, 2'd2, 3'd1} : return {5'h07, 32'h7f7fffff};
      {2'd1, 2'd0, 2'd2, 3'd2} : return {5'h07, 32'h7f7fffff};
      {2'd1, 2'd0, 2'd2, 3'd3} : return {5'h07, 32'h7f800000};
      {2'd1, 2'd0, 2'd2, 3'd4} : return {5'h07, 32'h7f7fffff};
      {2'd1, 2'd0, 2'd3, 3'd0} : return {5'h01, 32'h60300001};
      {2'd1, 2'd0, 2'd3, 3'd1} : return {5'h01, 32'h60300000};
      {2'd1, 2'd0, 2'd3, 3'd2} : return {5'h01, 32'h60300000};
      {2'd1, 2'd0, 2'd3, 3'd3} : return {5'h01, 32'h60300002};
      {2'd1, 2'd0, 2'd3, 3'd4} : return {5'h01, 32'h60300001};
      {2'd1, 2'd1, 2'd0, 3'd0} : return {5'h01, 32'hbe5fea1d};
      {2'd1, 2'd1, 2'd0, 3'd1} : return {5'h01, 32'hbe5fea1c};
      {2'd1, 2'd1, 2'd0, 3'd2} : return {5'h01, 32'hbe5fea1d};
      {2'd1, 2'd1, 2'd0, 3'd3} : return {5'h01, 32'hbe5fea1c};
      {2'd1, 2'd1, 2'd0, 3'd4} : return {5'h01, 32'hbe5fea1d};
      {2'd1, 2'd1, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd1, 2'd1, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd1, 2'd1, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd1, 2'd1, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd1, 2'd1, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd1, 2'd1, 2'd2, 3'd0} : return {5'h01, 32'h3cfffffe};
      {2'd1, 2'd1, 2'd2, 3'd1} : return {5'h01, 32'h3cfffffe};
      {2'd1, 2'd1, 2'd2, 3'd2} : return {5'h01, 32'h3cfffffe};
      {2'd1, 2'd1, 2'd2, 3'd3} : return {5'h01, 32'h3d000000};
      {2'd1, 2'd1, 2'd2, 3'd4} : return {5'h01, 32'h3cffffff};
      {2'd1, 2'd1, 2'd3, 3'd0} : return {5'h01, 32'h40400080};
      {2'd1, 2'd1, 2'd3, 3'd1} : return {5'h01, 32'h40400080};
      {2'd1, 2'd1, 2'd3, 3'd2} : return {5'h01, 32'h40400080};
      {2'd1, 2'd1, 2'd3, 3'd3} : return {5'h01, 32'h40400081};
      {2'd1, 2'd1, 2'd3, 3'd4} : return {5'h01, 32'h40400080};
      {2'd1, 2'd2, 2'd0, 3'd0} : return {5'h01, 32'hbe5feb97};
      {2'd1, 2'd2, 2'd0, 3'd1} : return {5'h01, 32'hbe5feb97};
      {2'd1, 2'd2, 2'd0, 3'd2} : return {5'h01, 32'hbe5feb98};
      {2'd1, 2'd2, 2'd0, 3'd3} : return {5'h01, 32'hbe5feb97};
      {2'd1, 2'd2, 2'd0, 3'd4} : return {5'h01, 32'hbe5feb97};
      {2'd1, 2'd2, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd1, 2'd2, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd1, 2'd2, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd1, 2'd2, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd1, 2'd2, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd1, 2'd2, 2'd2, 3'd0} : return {5'h01, 32'h27a64a00};
      {2'd1, 2'd2, 2'd2, 3'd1} : return {5'h01, 32'h27a64a00};
      {2'd1, 2'd2, 2'd2, 3'd2} : return {5'h01, 32'h27a64a00};
      {2'd1, 2'd2, 2'd2, 3'd3} : return {5'h01, 32'h27a64a01};
      {2'd1, 2'd2, 2'd2, 3'd4} : return {5'h01, 32'h27a64a00};
      {2'd1, 2'd2, 2'd3, 3'd0} : return {5'h01, 32'h40400000};
      {2'd1, 2'd2, 2'd3, 3'd1} : return {5'h01, 32'h403fffff};
      {2'd1, 2'd2, 2'd3, 3'd2} : return {5'h01, 32'h403fffff};
      {2'd1, 2'd2, 2'd3, 3'd3} : return {5'h01, 32'h40400000};
      {2'd1, 2'd2, 2'd3, 3'd4} : return {5'h01, 32'h40400000};
      {2'd1, 2'd3, 2'd0, 3'd0} : return {5'h01, 32'h61c30001};
      {2'd1, 2'd3, 2'd0, 3'd1} : return {5'h01, 32'h61c30000};
      {2'd1, 2'd3, 2'd0, 3'd2} : return {5'h01, 32'h61c30000};
      {2'd1, 2'd3, 2'd0, 3'd3} : return {5'h01, 32'h61c30001};
      {2'd1, 2'd3, 2'd0, 3'd4} : return {5'h01, 32'h61c30001};
      {2'd1, 2'd3, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd1, 2'd3, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd1, 2'd3, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd1, 2'd3, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd1, 2'd3, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd1, 2'd3, 2'd2, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd2, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd2, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd2, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd1, 2'd3, 2'd2, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd3, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd3, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd3, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd1, 2'd3, 2'd3, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd1, 2'd3, 2'd3, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd0, 2'd0, 3'd0} : return {5'h01, 32'h4285a039};
      {2'd2, 2'd0, 2'd0, 3'd1} : return {5'h01, 32'h4285a039};
      {2'd2, 2'd0, 2'd0, 3'd2} : return {5'h01, 32'h4285a039};
      {2'd2, 2'd0, 2'd0, 3'd3} : return {5'h01, 32'h4285a03a};
      {2'd2, 2'd0, 2'd0, 3'd4} : return {5'h01, 32'h4285a039};
      {2'd2, 2'd0, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd2, 2'd0, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd2, 2'd0, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd2, 2'd0, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd2, 2'd0, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd2, 2'd0, 2'd2, 3'd0} : return {5'h07, 32'h7f7fffff};
      {2'd2, 2'd0, 2'd2, 3'd1} : return {5'h07, 32'h7f7fffff};
      {2'd2, 2'd0, 2'd2, 3'd2} : return {5'h07, 32'h7f7fffff};
      {2'd2, 2'd0, 2'd2, 3'd3} : return {5'h07, 32'h7f800000};
      {2'd2, 2'd0, 2'd2, 3'd4} : return {5'h07, 32'h7f7fffff};
      {2'd2, 2'd0, 2'd3, 3'd0} : return {5'h01, 32'h60300001};
      {2'd2, 2'd0, 2'd3, 3'd1} : return {5'h01, 32'h60300000};
      {2'd2, 2'd0, 2'd3, 3'd2} : return {5'h01, 32'h60300000};
      {2'd2, 2'd0, 2'd3, 3'd3} : return {5'h01, 32'h60300004};
      {2'd2, 2'd0, 2'd3, 3'd4} : return {5'h01, 32'h60300001};
      {2'd2, 2'd1, 2'd0, 3'd0} : return {5'h01, 32'hbe5fea1d};
      {2'd2, 2'd1, 2'd0, 3'd1} : return {5'h01, 32'hbe5fea1c};
      {2'd2, 2'd1, 2'd0, 3'd2} : return {5'h01, 32'hbe5fea1d};
      {2'd2, 2'd1, 2'd0, 3'd3} : return {5'h01, 32'hbe5fea1c};
      {2'd2, 2'd1, 2'd0, 3'd4} : return {5'h01, 32'hbe5fea1d};
      {2'd2, 2'd1, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd2, 2'd1, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd2, 2'd1, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd2, 2'd1, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd2, 2'd1, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd2, 2'd1, 2'd2, 3'd0} : return {5'h01, 32'h3cfffffe};
      {2'd2, 2'd1, 2'd2, 3'd1} : return {5'h01, 32'h3cfffffe};
      {2'd2, 2'd1, 2'd2, 3'd2} : return {5'h01, 32'h3cfffffe};
      {2'd2, 2'd1, 2'd2, 3'd3} : return {5'h01, 32'h3d000002};
      {2'd2, 2'd1, 2'd2, 3'd4} : return {5'h01, 32'h3cffffff};
      {2'd2, 2'd1, 2'd3, 3'd0} : return {5'h01, 32'h40e00040};
      {2'd2, 2'd1, 2'd3, 3'd1} : return {5'h01, 32'h40e00040};
      {2'd2, 2'd1, 2'd3, 3'd2} : return {5'h01, 32'h40e00040};
      {2'd2, 2'd1, 2'd3, 3'd3} : return {5'h01, 32'h40e00041};
      {2'd2, 2'd1, 2'd3, 3'd4} : return {5'h01, 32'h40e00040};
      {2'd2, 2'd2, 2'd0, 3'd0} : return {5'h01, 32'hbe5feb97};
      {2'd2, 2'd2, 2'd0, 3'd1} : return {5'h01, 32'hbe5feb97};
      {2'd2, 2'd2, 2'd0, 3'd2} : return {5'h01, 32'hbe5feb98};
      {2'd2, 2'd2, 2'd0, 3'd3} : return {5'h01, 32'hbe5feb97};
      {2'd2, 2'd2, 2'd0, 3'd4} : return {5'h01, 32'hbe5feb97};
      {2'd2, 2'd2, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd2, 2'd2, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd2, 2'd2, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd2, 2'd2, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd2, 2'd2, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd2, 2'd2, 2'd2, 3'd0} : return {5'h01, 32'h27a64a00};
      {2'd2, 2'd2, 2'd2, 3'd1} : return {5'h01, 32'h27a64a00};
      {2'd2, 2'd2, 2'd2, 3'd2} : return {5'h01, 32'h27a64a00};
      {2'd2, 2'd2, 2'd2, 3'd3} : return {5'h01, 32'h27a64a03};
      {2'd2, 2'd2, 2'd2, 3'd4} : return {5'h01, 32'h27a64a00};
      {2'd2, 2'd2, 2'd3, 3'd0} : return {5'h01, 32'h40e00000};
      {2'd2, 2'd2, 2'd3, 3'd1} : return {5'h01, 32'h40dfffff};
      {2'd2, 2'd2, 2'd3, 3'd2} : return {5'h01, 32'h40dfffff};
      {2'd2, 2'd2, 2'd3, 3'd3} : return {5'h01, 32'h40e00000};
      {2'd2, 2'd2, 2'd3, 3'd4} : return {5'h01, 32'h40e00000};
      {2'd2, 2'd3, 2'd0, 3'd0} : return {5'h01, 32'h61c30001};
      {2'd2, 2'd3, 2'd0, 3'd1} : return {5'h01, 32'h61c30000};
      {2'd2, 2'd3, 2'd0, 3'd2} : return {5'h01, 32'h61c30000};
      {2'd2, 2'd3, 2'd0, 3'd3} : return {5'h01, 32'h61c30001};
      {2'd2, 2'd3, 2'd0, 3'd4} : return {5'h01, 32'h61c30001};
      {2'd2, 2'd3, 2'd1, 3'd0} : return {5'h00, 32'h00000000};
      {2'd2, 2'd3, 2'd1, 3'd1} : return {5'h00, 32'h00000000};
      {2'd2, 2'd3, 2'd1, 3'd2} : return {5'h00, 32'h80000000};
      {2'd2, 2'd3, 2'd1, 3'd3} : return {5'h00, 32'h00000000};
      {2'd2, 2'd3, 2'd1, 3'd4} : return {5'h00, 32'h00000000};
      {2'd2, 2'd3, 2'd2, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd2, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd2, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd2, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd2, 2'd3, 2'd2, 3'd4} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd3, 3'd0} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd3, 3'd1} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd3, 3'd2} : return {5'h05, 32'h7f7fffff};
      {2'd2, 2'd3, 2'd3, 3'd3} : return {5'h05, 32'h7f800000};
      {2'd2, 2'd3, 2'd3, 3'd4} : return {5'h05, 32'h7f7fffff};
      default: return 37'd0;
    endcase
  endfunction

  function automatic logic [31:0] init_ab_word(input logic [1:0] md, input int idx, input int row,
                                               input logic [3:0] neff);
    int step;
    if ((md == 2'd0) || (md == 2'd3)) begin
      if ((md == 2'd3) && (idx >= 12) && (idx < 16) && (row >= int'(neff))) begin
        return {16'h7F81, 16'h3F80};  // tail column sNaN in B
      end
      return {u3_to_bf16(m0_elem1(idx, row)), u3_to_bf16(m0_elem0(idx, row))};
    end else if (md == 2'd1) begin
      if (idx >= 12 && idx < 16) begin
        step = idx - 12;
        return m1_b_word(step, row & 3);
      end else begin
        step = idx - 8;
        return m1_a_word(step, row & 3);
      end
    end else begin
      // Mode 2: NaN no-early-exit + late 0*inf at step >= 1 on row 0.
      if (idx >= 12 && idx < 16) begin
        step = idx - 12;
        return (step == 0) ? {16'h3F80, 16'h3F80} : {16'h3F80, 16'h7F80};
      end else begin
        step = idx - 8;
        if ((step >= 1) && (row == 0)) return {16'h3F80, 16'h0000};
        else return {16'h3F80, 16'h3F80};
      end
    end
  endfunction

  function automatic logic [31:0] init_c_word(input logic [1:0] md, input int col, input int row,
                                              input logic vdz, input logic [3:0] neff);
    logic [31:0] c0, c1;
    c0 = u10_to_fp32({5'd0, m0_c_init(col, row, 1'b0)});
    c1 = u10_to_fp32({5'd0, m0_c_init(col, row, 1'b1)});
    if (md == 2'd0) begin
      return vdz ? c1 : c0;
    end else if (md == 2'd1) begin
      return m1_c_word(col & 3, row & 3);
    end else if (md == 2'd2) begin
      return (row == 0) ? 32'h7FC0_0000 : 32'h3F80_0000;
    end else begin
      return (col >= int'(neff)) ? 32'h7F80_0001 : (vdz ? c1 : c0);
    end
  endfunction

  function automatic logic [VLEN-1:0] init_ab_reg(input logic [1:0] md, input int idx,
                                                  input logic [3:0] neff);
    logic [VLEN-1:0] v;
    for (int r = 0; r < Rows; r++) v[32*r+:32] = init_ab_word(md, idx, r, neff);
    return v;
  endfunction

  function automatic logic [VLEN-1:0] init_c_reg(input logic [1:0] md, input int col,
                                                 input logic vdz, input logic [3:0] neff);
    logic [VLEN-1:0] v;
    for (int r = 0; r < Rows; r++) v[32*r+:32] = init_c_word(md, col, r, vdz, neff);
    return v;
  endfunction

  function automatic logic [31:0] m0_sum_fp32(input int col, input int row, input int steps,
                                              input int b_base, input logic vdz);
    logic [9:0] acc_int;
    acc_int = {5'd0, m0_c_init(col, row, vdz)};
    for (int s = 0; s < 4; s++) begin
      if (s < steps) begin
        acc_int = acc_int + 10'(m0_elem0(8 + s, row)) * 10'(m0_elem0(b_base + s, col)) +
            10'(m0_elem1(8 + s, row)) * 10'(m0_elem1(b_base + s, col));
      end
    end
    return u10_to_fp32(acc_int);
  endfunction

  function automatic logic [4:0] expected_flags();
    logic [ 4:0] fl;
    logic [36:0] m1_val;
    if (n_eff == 4'd0) return 5'd0;
    if ((mode_eff == 2'd0) || (mode_eff == 2'd3)) return 5'd0;
    if (mode_eff == 2'd2) return (lmul_eff == 2'd0) ? 5'b00000 : 5'b10000;
    fl = 5'd0;
    for (int c = 0; c < 4; c++) begin
      if (c < int'(n_eff)) begin
        for (int r = 0; r < 4; r++) begin
          m1_val = m1_expected(lmul_eff, 2'(c), 2'(r), frm_eff);
          fl |= m1_val[36:32];
        end
      end
    end
    return fl;
  endfunction

  logic [VLEN-1:0] c_q[Rows];
  logic [3:0][VLEN-1:0] rpipe_q, rdata_q;
  logic idle, we, flags_valid;
  logic [3:0][4:0] raddr;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  logic [Bytes-1:0] wbe;
  logic [4:0] flags;

  vec_matrix_exec #(
      .VLEN   (VLEN),
      .INT_EN (1'b0),
      .BF16_EN(1'b1)
  ) dut (
      .i_clk        (i_clk),
      .i_rst        (cycle == 6'd0),
      .i_valid      (cycle == 6'd1),
      .i_insn       (insn),
      .i_lmul       ({1'b0, lmul_eff}),
      .i_vl         (vl_eff),
      .i_altfmt     (2'b11),
      .i_frm        (frm_eff),
      .o_idle       (idle),
      .o_raddr      (raddr),
      .i_rdata      (rdata_q),
      .o_we         (we),
      .o_waddr      (waddr),
      .o_wdata      (wdata),
      .o_wbe        (wbe),
      .o_flags_valid(flags_valid),
      .o_flags      (flags)
  );

  // Track C read history across CBf16Interval = 7 (6-stage shift register).
  logic [5:0] c_rd_v_q, c_rd_h_q;
  logic [5:0][4:0] c_rd_a_q;
  logic flags_seen_q;
  logic [4:0] captured_flags_q;

  // Pre-evaluate constant A/B/C tables at elaboration so BTOR sees pure
  // constants rather than runtime modulo/conversion trees.
  logic [VLEN-1:0] ab_reg_tbl[8];
  for (genvar gidx = 0; gidx < 8; gidx++) begin : gen_ab_reg
    localparam logic [VLEN-1:0] RegM0 = init_ab_reg(2'd0, 8 + gidx, 4'd0);
    localparam logic [VLEN-1:0] RegM1 = init_ab_reg(2'd1, 8 + gidx, 4'd0);
    localparam logic [VLEN-1:0] RegM2 = init_ab_reg(2'd2, 8 + gidx, 4'd0);
    always_comb begin
      if (mode_eff == 2'd0) ab_reg_tbl[gidx] = RegM0;
      else if (mode_eff == 2'd1) ab_reg_tbl[gidx] = RegM1;
      else if (mode_eff == 2'd2) begin
        ab_reg_tbl[gidx] = RegM2;
        // The last shared register supplies both A row 0 and B column 0.
        if (late_snan_alias && (gidx == 3)) ab_reg_tbl[gidx][15:0] = 16'h7F81;
      end else begin
        ab_reg_tbl[gidx] = RegM0;
        if (gidx >= 4) begin
          for (int r = 0; r < Rows; r++) begin
            if (r >= int'(n_eff)) ab_reg_tbl[gidx][32*r+:32] = {16'h7F81, 16'h3F80};
          end
        end
      end
    end
  end

  logic [31:0] exp_tbl[Rows][Rows];
  logic [VLEN-1:0] init_c_tbl[Rows];
  wire [1:0] init_mode = (CHECK_MODE >= 0) ? 2'(CHECK_MODE) : i_case[12:11];
  wire [1:0] init_lmul_raw = (CHECK_LMUL >= 0) ? 2'(CHECK_LMUL) : i_case[10:9];
  wire [1:0] init_lmul_eff = (init_lmul_raw == 2'd3) ? 2'd0 : init_lmul_raw;
  wire [3:0] init_n_raw = i_case[5:2];
  wire [3:0] init_n_eff = (init_lmul_eff == 2'd2) ?
      ((init_n_raw > 4'd2) ? 4'd2 : init_n_raw) :
      ((init_n_raw > 4'(Rows)) ? 4'(Rows) : init_n_raw);

  for (genvar gc = 0; gc < Rows; gc++) begin : gen_exp_c
    for (genvar gr = 0; gr < Rows; gr++) begin : gen_exp_r
      localparam logic [31:0] CInit0 = u10_to_fp32({5'd0, m0_c_init(gc, gr, 1'b0)});
      localparam logic [31:0] CInit1 = u10_to_fp32({5'd0, m0_c_init(gc, gr, 1'b1)});
      localparam logic [31:0] M1C = m1_c_word(gc & 3, gr & 3);
      localparam logic [31:0] M2C = (gr == 0) ? 32'h7FC0_0000 : 32'h3F80_0000;
      localparam logic [31:0] M0S0V0L0 = m0_sum_fp32(gc, gr, 1, 12, 1'b0);
      localparam logic [31:0] M0S0V0L1 = m0_sum_fp32(gc, gr, 2, 12, 1'b0);
      localparam logic [31:0] M0S0V0L2 = m0_sum_fp32(gc, gr, 4, 12, 1'b0);
      localparam logic [31:0] M0S0V1L0 = m0_sum_fp32(gc, gr, 1, 12, 1'b1);
      localparam logic [31:0] M0S0V1L1 = m0_sum_fp32(gc, gr, 2, 12, 1'b1);
      localparam logic [31:0] M0S0V1L2 = m0_sum_fp32(gc, gr, 4, 12, 1'b1);
      localparam logic [31:0] M0S1V0L0 = m0_sum_fp32(gc, gr, 1, 8, 1'b0);
      localparam logic [31:0] M0S1V0L1 = m0_sum_fp32(gc, gr, 2, 8, 1'b0);
      localparam logic [31:0] M0S1V0L2 = m0_sum_fp32(gc, gr, 4, 8, 1'b0);
      localparam logic [31:0] M0S1V1L0 = m0_sum_fp32(gc, gr, 1, 8, 1'b1);
      localparam logic [31:0] M0S1V1L1 = m0_sum_fp32(gc, gr, 2, 8, 1'b1);
      localparam logic [31:0] M0S1V1L2 = m0_sum_fp32(gc, gr, 4, 8, 1'b1);

      always_comb begin
        logic [36:0] m1_val;
        m1_val = m1_expected(lmul_eff, 2'(gc & 3), 2'(gr & 3), frm_eff);

        if (init_mode == 2'd0) init_c_tbl[gc][32*gr+:32] = i_case[0] ? CInit1 : CInit0;
        else if (init_mode == 2'd1) init_c_tbl[gc][32*gr+:32] = M1C;
        else if (init_mode == 2'd2) init_c_tbl[gc][32*gr+:32] = M2C;
        else begin
          init_c_tbl[gc][32*gr+:32] =
              (gc >= int'(init_n_eff)) ? 32'h7F80_0001 : (i_case[0] ? CInit1 : CInit0);
        end

        if (gc >= int'(n_eff)) begin
          if (mode_eff == 2'd0) exp_tbl[gc][gr] = vd_zero_q ? CInit1 : CInit0;
          else if (mode_eff == 2'd1) exp_tbl[gc][gr] = M1C;
          else if (mode_eff == 2'd2) exp_tbl[gc][gr] = M2C;
          else exp_tbl[gc][gr] = 32'h7F80_0001;
        end else if ((mode_eff == 2'd0) || (mode_eff == 2'd3)) begin
          if (same_ab_eff) begin
            if (vd_zero_q) begin
              case (lmul_eff)
                2'd0:    exp_tbl[gc][gr] = M0S1V1L0;
                2'd1:    exp_tbl[gc][gr] = M0S1V1L1;
                default: exp_tbl[gc][gr] = M0S1V1L2;
              endcase
            end else begin
              case (lmul_eff)
                2'd0:    exp_tbl[gc][gr] = M0S1V0L0;
                2'd1:    exp_tbl[gc][gr] = M0S1V0L1;
                default: exp_tbl[gc][gr] = M0S1V0L2;
              endcase
            end
          end else begin
            if (vd_zero_q) begin
              case (lmul_eff)
                2'd0:    exp_tbl[gc][gr] = M0S0V1L0;
                2'd1:    exp_tbl[gc][gr] = M0S0V1L1;
                default: exp_tbl[gc][gr] = M0S0V1L2;
              endcase
            end else begin
              case (lmul_eff)
                2'd0:    exp_tbl[gc][gr] = M0S0V0L0;
                2'd1:    exp_tbl[gc][gr] = M0S0V0L1;
                default: exp_tbl[gc][gr] = M0S0V0L2;
              endcase
            end
          end
        end else if (mode_eff == 2'd1) begin
          exp_tbl[gc][gr] = m1_val[31:0];
        end else begin
          // Away from the exceptional row and column both operands are
          // 1.0, so C starts at 1 and gains four pairs of 1 * 1.
          if ((gr == 0) || (late_snan_alias && (gc == 0))) exp_tbl[gc][gr] = 32'h7FC0_0000;
          else if (late_snan_alias) exp_tbl[gc][gr] = 32'h4110_0000;
          else exp_tbl[gc][gr] = (lmul_eff == 2'd0) ? 32'h4040_0000 : 32'h7F80_0000;
        end
      end
    end
  end

  wire c_rd_now = dut.gen_bf16_exec.v_q[6];
  wire c_rd_half = dut.gen_bf16_exec.half_q[6];
  wire [31:0] chk_actual = c_q[chk_col_q][32*chk_row_q+:32];
  wire [31:0] chk_expected = exp_tbl[chk_col_q][chk_row_q];
  wire [4:0] exp_flags = expected_flags();

  function automatic logic [VLEN-1:0] read_vrf(input logic [4:0] idx);
    if ((idx >= vd_base) && (idx < vd_base + 5'(Rows))) return c_q[idx-vd_base];
    else if ((idx >= 5'd8) && (idx < 5'd16)) return ab_reg_tbl[idx[2:0]];
    else return '0;
  endfunction

  always @(posedge i_clk) begin
    cycle <= cycle + 6'd1;
    if (cycle == 6'd0) begin
      {mode_q, lmul_code_q, frm_raw_q, n_sel_q, same_ab_raw_q, vd_zero_q} <= i_case[12:0];
      chk_col_q <= i_chk_col[RowBits-1:0];
      chk_row_q <= i_chk_row[RowBits-1:0];
      for (int col = 0; col < Rows; col++) begin
        c_q[col] <= init_c_tbl[col];
      end
      rpipe_q          <= '0;
      rdata_q          <= '0;
      c_rd_v_q         <= '0;
      c_rd_h_q         <= '0;
      c_rd_a_q         <= '0;
      flags_seen_q     <= 1'b0;
      captured_flags_q <= 5'd0;
    end else begin
      for (int p = 0; p < 3; p++) begin
        rpipe_q[p] <= read_vrf(raddr[p]);
        rdata_q[p] <= rpipe_q[p];
      end
      rpipe_q[3] <= '0;
      rdata_q[3] <= '0;
      if (we && (waddr >= vd_base) && (waddr < vd_base + 5'(Rows))) begin
        for (int b = 0; b < Bytes; b++) begin
          if (wbe[b]) c_q[waddr-vd_base][8*b+:8] <= wdata[8*b+:8];
        end
      end
      c_rd_v_q <= {c_rd_v_q[4:0], c_rd_now};
      c_rd_h_q <= {c_rd_h_q[4:0], c_rd_half};
      c_rd_a_q <= {c_rd_a_q[4:0], raddr[2]};
      if (flags_valid) begin
        flags_seen_q     <= 1'b1;
        captured_flags_q <= captured_flags_q | flags;
      end
    end
  end

  always_comb begin
    if (cycle >= 6'd1) begin
      // Half-column C RAW interval >= 7 cycles and exact t6 -> t12 distance.
      p_bf16_c_interval :
      assert (!c_rd_now ||
              (!((c_rd_v_q[0] && (c_rd_a_q[0] == raddr[2]) && (c_rd_h_q[0] == c_rd_half)) ||
                 (c_rd_v_q[1] && (c_rd_a_q[1] == raddr[2]) && (c_rd_h_q[1] == c_rd_half)) ||
                 (c_rd_v_q[2] && (c_rd_a_q[2] == raddr[2]) && (c_rd_h_q[2] == c_rd_half)) ||
                 (c_rd_v_q[3] && (c_rd_a_q[3] == raddr[2]) && (c_rd_h_q[3] == c_rd_half)) ||
                 (c_rd_v_q[4] && (c_rd_a_q[4] == raddr[2]) && (c_rd_h_q[4] == c_rd_half)) ||
                 (c_rd_v_q[5] && (c_rd_a_q[5] == raddr[2]) && (c_rd_h_q[5] == c_rd_half)))));
      p_bf16_c_distance :
      assert ((we == c_rd_v_q[5]) &&
              (!we || ((waddr == c_rd_a_q[5]) && (wbe == (c_rd_h_q[5] ? HiHalfBe : LoHalfBe)))));
      p_bf16_valid_match :
      assert (dut.gen_bf16_exec.add_valid_t12 == {Bf16Lanes{dut.gen_bf16_exec.v_q[12]}});

      if (we) begin
        p_wbe_disjoint : assert ((wbe == LoHalfBe) || (wbe == HiHalfBe));
        p_waddr_bounds : assert ((waddr >= vd_base) && (waddr < vd_base + 5'(n_eff)));
      end else begin
        p_wbe_zero : assert (wbe == '0);
      end

      if (n_eff == 4'd0) begin
        p_vl0_quiet : assert (!we && !flags_valid && (flags == 5'd0));
      end

      // Flags pulse only on t13 (done_cycle - 1) while !idle, and only if nonzero.
      if ((n_eff != 4'd0) && (exp_flags != 5'd0) && (cycle == (done_cycle - 6'd1))) begin
        p_flags_t13_pulse : assert (flags_valid && !idle && (flags == exp_flags));
      end else begin
        p_flags_quiet_other : assert (!flags_valid && (flags == 5'd0));
      end

      if ((cycle >= 6'd2) && (cycle < done_cycle)) begin
        p_busy : assert (!idle);
      end
      if (cycle == done_cycle) begin
        p_idle_done : assert (idle);
      end
      if (cycle > done_cycle) begin
        p_post_done : assert (idle && !we && !flags_valid);
      end

      // Final VRF and accumulated fflags check at CheckCycle, paired with
      // explicit covers under the exact same sampling condition.
      if (cycle == CheckCycle) begin
        p_complete_at_check : assert (cycle >= done_cycle);
        p_vrf_exact : assert (chk_actual == chk_expected);
        p_flags_exact :
        assert ((flags_seen_q == (exp_flags != 5'd0)) && (captured_flags_q == exp_flags));

        c_chk_exact_full :
        cover ((mode_eff == 2'd0) && (n_eff == 4'(Rows)) && (lmul_eff == 2'd1) && !same_ab_eff);
        c_chk_same_ab :
        cover ((mode_eff == 2'd0) && same_ab_eff && (n_eff == 4'd3) && (lmul_eff == 2'd1));
        c_chk_vd0 :
        cover ((mode_eff == 2'd0) && vd_zero_q && (n_eff == 4'd2) && (lmul_eff == 2'd0));
        c_chk_rm_rdn :
        cover ((mode_eff == 2'd1) && (frm_eff == 3'd2) && (n_eff == 4'd4) && (lmul_eff == 2'd1));
        c_chk_rm_rup :
        cover ((mode_eff == 2'd1) && (frm_eff == 3'd3) && (n_eff == 4'd1) && (lmul_eff == 2'd0));
        c_chk_nan_late : cover ((mode_eff == 2'd2) && (lmul_eff == 2'd1) && (n_eff == 4'd1));
        c_chk_tail_snan :
        cover ((mode_eff == 2'd3) && (n_eff == 4'(Rows - 1)) && (lmul_eff == 2'd0));
        c_chk_vl0 : cover (n_eff == 4'd0);
        if (VLEN == 256) begin
          c_chk_lmul4_alias_nan :
          cover ((mode_eff == 2'd2) && (lmul_eff == 2'd2) && (vl_eff == 16'd12) &&
                 (vd_base == 5'd16) && (vs1_base == vs2_base) && (captured_flags_q == 5'b10000));
        end
        c_chk_lmul4 : cover ((mode_eff == 2'd1) && (lmul_eff == 2'd2) && (n_eff == 4'd2));
      end
    end
  end
endmodule

// Dual-enabled (INT_EN=1, BF16_EN=1) mutual-exclusion and flag-isolation proof
// across arbitrary back-to-back integer and BF16 matrix instructions.
module zvvm_mx_dual_formal (
    input logic              i_clk,
    input logic              i_go,
    input logic [1:0]        i_op,
    input logic [1:0]        i_altfmt,
    input logic [2:0]        i_frm,
    input logic              i_lmul_bit,
    input logic [1:0]        i_n_cols,
    input logic [3:0][127:0] i_rdata
);
  localparam int unsigned VLEN = 128;
  localparam int unsigned Bytes = VLEN / 8;
  localparam logic [Bytes-1:0] LoHalfBe = 16'h00FF;
  localparam logic [Bytes-1:0] HiHalfBe = 16'hFF00;

  logic started = 1'b0;
  logic [1:0] seen_q = 2'b00;  // bit 0: saw int_we, bit 1: saw bf16 flags_valid

  logic [31:0] insn;
  always_comb begin
    case (i_op)
      2'd0:    insn = {6'b111001, 1'b1, 5'd12, 5'd8, 3'b000, 5'd0, 7'b1010111};
      2'd1:    insn = {6'b111010, 1'b1, 5'd12, 5'd8, 3'b000, 5'd0, 7'b1010111};
      2'd2:    insn = {6'b111011, 1'b1, 5'd12, 5'd8, 3'b000, 5'd0, 7'b1010111};
      default: insn = {6'b010101, 1'b1, 5'd12, 5'd8, 3'b001, 5'd0, 7'b1010111};
    endcase
  end

  logic idle, we, flags_valid;
  logic [3:0][4:0] raddr;
  logic [4:0] waddr;
  logic [VLEN-1:0] wdata;
  logic [Bytes-1:0] wbe;
  logic [4:0] flags;

  wire issue = started && idle && i_go;
  wire [15:0] vl = 16'(i_n_cols) << i_lmul_bit;
  wire [2:0] frm = (i_frm > 3'd4) ? 3'd0 : i_frm;

  vec_matrix_exec #(
      .VLEN   (VLEN),
      .INT_EN (1'b1),
      .BF16_EN(1'b1)
  ) dut (
      .i_clk        (i_clk),
      .i_rst        (!started),
      .i_valid      (issue),
      .i_insn       (insn),
      .i_lmul       ({2'b00, i_lmul_bit}),
      .i_vl         (vl),
      .i_altfmt     (i_altfmt),
      .i_frm        (frm),
      .o_idle       (idle),
      .o_raddr      (raddr),
      .i_rdata      (i_rdata),
      .o_we         (we),
      .o_waddr      (waddr),
      .o_wdata      (wdata),
      .o_wbe        (wbe),
      .o_flags_valid(flags_valid),
      .o_flags      (flags)
  );

  always @(posedge i_clk) begin
    started <= 1'b1;
    if (started) begin
      if (dut.int_we) seen_q[0] <= 1'b1;
      if (flags_valid) seen_q[1] <= 1'b1;
    end
  end

  always_comb begin
    if (started) begin
      p_sub_mutex : assert (!(!dut.int_idle && !dut.bf16_idle));
      p_we_mutex : assert (!(dut.int_we && dut.bf16_we));
      p_flags_exclusive : assert (dut.int_idle || (!flags_valid && (flags == 5'd0)));
      p_flags_nonzero : assert (!flags_valid || (|flags));
      p_wbe_mode : assert (!we || (dut.int_we ? (&wbe) : ((wbe == LoHalfBe) || (wbe == HiHalfBe))));

      c_int_then_bf16_flags : cover (seen_q[0] && flags_valid);
      c_bf16_then_int : cover (seen_q[1] && dut.int_we);
      c_bf16_lo_be : cover (we && (wbe == LoHalfBe));
      c_bf16_hi_be : cover (we && (wbe == HiHalfBe));
    end
  end
endmodule
