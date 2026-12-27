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


/*
  Two-row BF16-to-FP32 two-product sum pair for Zvvm 0.9.0 (Zvvbf16fp32mm).

  Computes two rows (lo, hi) sharing the same BF16 column pair (b0, b1):
    (o_s_lo, o_fl_lo) = rnd_RTO_FP32(a0_lo * b0 + a1_lo * b1)
    (o_s_hi, o_fl_hi) = rnd_RTO_FP32(a0_hi * b0 + a1_hi * b1)

  Shared-B unsigned significand packing packs both row products for each
  k in {0, 1} into one 27x18 multiplier with zero pre-adder and zero borrow
  (since 0 <= ma_lo * mb <= 65,025 < 2^16, bits [17:16] of the product are
  always 0). The exact infinite-precision two-product sum is rounded once to
  FP32 via round-to-odd (G=1, psm=0, RTO) using 17 guard bits, zero-loses
  exponent swap, and a separate alignment-loss flag so exact-width sums
  preserve NX/UF when lower bits were shifted out.

  Pure feed-forward 8-register pipeline (inputs presented at t0 -> registered
  outputs valid at t8):
    t0 -> t1: BF16 unpack and DSP A1/B1 input registers
    t1 -> t2: 27x18 multiply (DSP M reg) and parallel 10-bit exponent/specials
    t2 -> t3: DSP P reg and product-pair special merge
    t3 -> t4: 10-bit exponent compare, zero-loses swap, saturated shift (0..33)
    t4 -> t5: 33-bit right aligner, alignment-loss flag, and sticky jam bit
    t5 -> t6: parallel 34-bit add/sub, magnitude/sign select, and zero detect
    t6 -> t7: fp_pipe_lzc(34), 34-bit normalizing left shift, lead/r clamp
    t7 -> t8: 24-bit subnormal shift, round-to-odd, special/overflow pack
*/
module vec_matrix_bf16_pair (
    input  logic        i_clk,
    input  logic [31:0] i_a_lo,
    input  logic [31:0] i_a_hi,
    input  logic [31:0] i_b,
    output logic [31:0] o_s_lo,
    output logic [31:0] o_s_hi,
    output logic [ 4:0] o_fl_lo,
    output logic [ 4:0] o_fl_hi
);
  localparam logic [31:0] CanonicalNan = 32'h7FC0_0000;
  localparam logic [30:0] MaxFiniteMag = 31'h7F7F_FFFF;

  typedef struct packed {
    logic       sign;
    logic [7:0] eff_exp;
    logic       is_zero;
    logic       is_inf;
    logic       is_nan;
    logic       is_snan;
  } bf16_meta_t;

  typedef struct packed {
    logic              sign;
    logic signed [9:0] exp;
    logic              is_zero;
    logic              is_inf;
    logic              is_nan;
    logic              inv;
  } prod_meta_t;

  function automatic bf16_meta_t unpack_meta(input logic [15:0] x);
    bf16_meta_t m;
    logic [7:0] exp;
    logic [6:0] frac;
    logic is_all1;
    exp         = x[14:7];
    frac        = x[6:0];
    is_all1     = &exp;
    m.sign      = x[15];
    m.eff_exp   = (exp == 8'd0) ? 8'd1 : exp;
    m.is_zero   = (x[14:0] == 15'd0);
    m.is_inf    = is_all1 && (frac == 7'd0);
    m.is_nan    = is_all1 && (frac != 7'd0);
    m.is_snan   = m.is_nan && !frac[6];
    unpack_meta = m;
  endfunction

  function automatic logic [7:0] unpack_mag(input logic [14:0] x);
    unpack_mag = {|x[14:7], x[6:0]};
  endfunction

  function automatic prod_meta_t make_prod_meta(input bf16_meta_t a, input bf16_meta_t b);
    prod_meta_t p;
    p.sign         = a.sign ^ b.sign;
    p.exp          = $signed({2'b00, a.eff_exp}) + $signed({2'b00, b.eff_exp}) - 10'sd268;
    p.inv          = a.is_snan || b.is_snan || (a.is_inf && b.is_zero) || (a.is_zero && b.is_inf);
    p.is_nan       = a.is_nan || b.is_nan || p.inv;
    p.is_inf       = !p.is_nan && (a.is_inf || b.is_inf);
    p.is_zero      = !p.is_nan && !p.is_inf && (a.is_zero || b.is_zero);
    make_prod_meta = p;
  endfunction

  // --------------------------------------------------------------------------
  // Stage t0 -> t1: unpack 6 BF16 operands and load DSP A1/B1 registers
  // --------------------------------------------------------------------------
  bf16_meta_t a0_lo_m0, a1_lo_m0, a0_hi_m0, a1_hi_m0, b0_m0, b1_m0;
  logic [7:0] ma0_lo, ma1_lo, ma0_hi, ma1_hi, mb0, mb1;
  assign a0_lo_m0 = unpack_meta(i_a_lo[15:0]);
  assign a1_lo_m0 = unpack_meta(i_a_lo[31:16]);
  assign a0_hi_m0 = unpack_meta(i_a_hi[15:0]);
  assign a1_hi_m0 = unpack_meta(i_a_hi[31:16]);
  assign b0_m0    = unpack_meta(i_b[15:0]);
  assign b1_m0    = unpack_meta(i_b[31:16]);
  assign ma0_lo   = unpack_mag(i_a_lo[14:0]);
  assign ma1_lo   = unpack_mag(i_a_lo[30:16]);
  assign ma0_hi   = unpack_mag(i_a_hi[14:0]);
  assign ma1_hi   = unpack_mag(i_a_hi[30:16]);
  assign mb0      = unpack_mag(i_b[14:0]);
  assign mb1      = unpack_mag(i_b[30:16]);

  // Two shared-B unsigned 27x18 DSP pipelines: A1/B1 (t1) -> M (t2) -> P (t3).
  logic signed [26:0] dsp0_a1_q, dsp1_a1_q;
  logic signed [17:0] dsp0_b1_q, dsp1_b1_q;
  (* use_dsp = "yes" *)logic signed [44:0] dsp0_m_comb;
  (* use_dsp = "yes" *)logic signed [44:0] dsp1_m_comb;
  logic signed [44:0] dsp0_m_q, dsp1_m_q, dsp0_p_q, dsp1_p_q;

  assign dsp0_m_comb = dsp0_a1_q * dsp0_b1_q;
  assign dsp1_m_comb = dsp1_a1_q * dsp1_b1_q;

  bf16_meta_t t1_a0_lo_q, t1_a1_lo_q, t1_a0_hi_q, t1_a1_hi_q, t1_b0_q, t1_b1_q;
  prod_meta_t t2_p0_q[2];
  prod_meta_t t2_p1_q[2];

  always_ff @(posedge i_clk) begin
    dsp0_a1_q  <= $signed({1'b0, ma0_hi, 10'd0, ma0_lo});
    dsp0_b1_q  <= $signed({10'd0, mb0});
    dsp1_a1_q  <= $signed({1'b0, ma1_hi, 10'd0, ma1_lo});
    dsp1_b1_q  <= $signed({10'd0, mb1});
    dsp0_m_q   <= dsp0_m_comb;
    dsp1_m_q   <= dsp1_m_comb;
    dsp0_p_q   <= dsp0_m_q;
    dsp1_p_q   <= dsp1_m_q;

    t1_a0_lo_q <= a0_lo_m0;
    t1_a1_lo_q <= a1_lo_m0;
    t1_a0_hi_q <= a0_hi_m0;
    t1_a1_hi_q <= a1_hi_m0;
    t1_b0_q    <= b0_m0;
    t1_b1_q    <= b1_m0;

    t2_p0_q[0] <= make_prod_meta(t1_a0_lo_q, t1_b0_q);
    t2_p1_q[0] <= make_prod_meta(t1_a1_lo_q, t1_b1_q);
    t2_p0_q[1] <= make_prod_meta(t1_a0_hi_q, t1_b0_q);
    t2_p1_q[1] <= make_prod_meta(t1_a1_hi_q, t1_b1_q);
  end

  logic unused_dsp_bits;
  assign unused_dsp_bits = &{1'b0, dsp0_p_q[44:34], dsp0_p_q[17:16], dsp1_p_q[44:34],
                             dsp1_p_q[17:16]};

  logic [15:0] prod0_vec[2];
  logic [15:0] prod1_vec[2];
  assign prod0_vec[0] = dsp0_p_q[15:0];
  assign prod1_vec[0] = dsp1_p_q[15:0];
  assign prod0_vec[1] = dsp0_p_q[33:18];
  assign prod1_vec[1] = dsp1_p_q[33:18];

  logic [31:0] s_out_q [2];
  logic [ 4:0] fl_out_q[2];

  // --------------------------------------------------------------------------
  // Stages t2 -> t8 per row lane (0 = lo, 1 = hi)
  // --------------------------------------------------------------------------
  for (genvar lane = 0; lane < 2; lane++) begin : gen_lane
    typedef struct packed {
      logic inv;
      logic is_nan;
      logic is_inf;
      logic inf_sign;
    } spec_t;

    // Stage t2 -> t3: merge product-pair special values alongside DSP M -> P.
    spec_t t2_spec, t3_spec_q, t4_spec_q, t5_spec_q, t6_spec_q, t7_spec_q;
    logic t3_s0_q, t3_s1_q, t3_z0_q, t3_z1_q;
    logic signed [9:0] t3_e0_q, t3_e1_q;

    always_comb begin
      t2_spec.inv = t2_p0_q[lane].inv || t2_p1_q[lane].inv ||
          (t2_p0_q[lane].is_inf && t2_p1_q[lane].is_inf &&
           (t2_p0_q[lane].sign != t2_p1_q[lane].sign));
      t2_spec.is_nan = t2_spec.inv || t2_p0_q[lane].is_nan || t2_p1_q[lane].is_nan;
      t2_spec.is_inf = !t2_spec.is_nan && (t2_p0_q[lane].is_inf || t2_p1_q[lane].is_inf);
      t2_spec.inf_sign = t2_p0_q[lane].is_inf ? t2_p0_q[lane].sign : t2_p1_q[lane].sign;
    end

    // Stage t3 -> t4: zero-loses exponent swap and saturated shift distance (0..33).
    logic swap_t3;
    logic [15:0] big_p_t3, small_p_t3;
    logic big_s_t3, small_s_t3, small_z_t3;
    logic signed [9:0] big_e_t3, small_e_t3;
    logic signed [10:0] diff_t3;
    logic [5:0] d_sat_t3;

    assign swap_t3 = t3_z0_q || (!t3_z1_q && (t3_e1_q > t3_e0_q));
    assign big_p_t3 = swap_t3 ? prod1_vec[lane] : prod0_vec[lane];
    assign small_p_t3 = swap_t3 ? prod0_vec[lane] : prod1_vec[lane];
    assign big_s_t3 = swap_t3 ? t3_s1_q : t3_s0_q;
    assign small_s_t3 = swap_t3 ? t3_s0_q : t3_s1_q;
    assign big_e_t3 = swap_t3 ? t3_e1_q : t3_e0_q;
    assign small_e_t3 = swap_t3 ? t3_e0_q : t3_e1_q;
    assign small_z_t3 = swap_t3 ? t3_z0_q : t3_z1_q;
    assign diff_t3 = $signed({big_e_t3[9], big_e_t3}) - $signed({small_e_t3[9], small_e_t3});
    assign d_sat_t3 = small_z_t3 ? 6'd0 : ((diff_t3 >= 11'sd33) ? 6'd33 : diff_t3[5:0]);

    logic [15:0] t4_big_p_q, t4_small_p_q;
    logic t4_big_s_q, t4_small_s_q;
    logic signed [9:0] t4_big_e_q;
    logic [5:0] t4_d_sat_q;

    // Stage t4 -> t5: 17-guard-bit right alignment, separate loss flag, sticky jam.
    logic [15:0] lost_mask_t4;
    logic discarded_t4;
    logic [32:0] shifted_t4, kept_t4;

    always_comb begin
      for (int m = 0; m < 16; m++) lost_mask_t4[m] = (t4_d_sat_q > 6'(m + 17));
    end
    assign discarded_t4 = |(t4_small_p_q & lost_mask_t4);
    assign shifted_t4   = (t4_d_sat_q == 6'd33) ? 33'd0 : ({t4_small_p_q, 17'd0} >> t4_d_sat_q);
    assign kept_t4      = shifted_t4 | {32'd0, discarded_t4};

    logic [15:0] t5_big_p_q;
    logic [32:0] t5_kept_q;
    logic t5_big_s_q, t5_small_s_q, t5_discarded_q;
    logic signed [9:0] t5_big_e_q;

    // Stage t5 -> t6: parallel 34-bit add/sub (no serial negation) and zero detect.
    logic [32:0] x_t5;
    logic sub_t5, mag_zero_t5, sign_t5;
    logic [33:0] sum_add_t5, diff_pos_t5, diff_neg_t5, mag_t5;

    assign x_t5 = {t5_big_p_q, 17'd0};
    assign sub_t5 = t5_big_s_q ^ t5_small_s_q;
    assign sum_add_t5 = {1'b0, x_t5} + {1'b0, t5_kept_q};
    assign diff_pos_t5 = {1'b0, x_t5} - {1'b0, t5_kept_q};
    assign diff_neg_t5 = {1'b0, t5_kept_q} - {1'b0, x_t5};
    assign mag_t5 = !sub_t5 ? sum_add_t5 : (diff_pos_t5[33] ? diff_neg_t5 : diff_pos_t5);
    assign sign_t5 = (sub_t5 && diff_pos_t5[33]) ? t5_small_s_q : t5_big_s_q;
    assign mag_zero_t5 = sub_t5 ? (x_t5 == t5_kept_q) :
        ((t5_big_p_q == 16'd0) && (t5_kept_q == 33'd0));

    logic [33:0] t6_mag_q;
    logic t6_sign_q, t6_mag_zero_q, t6_discarded_q;
    logic signed [9:0] t6_big_e_q;

    // Stage t6 -> t7: balanced-tree LZC, 34-bit normalizing shift, lead and subnormal clamp.
    logic [8:0] lz_full_t6;
    logic [5:0] lz_t6;
    logic [33:0] norm_t6;
    logic signed [9:0] lead_t6, r_raw_t6;
    logic is_ovf_t6, is_tiny_t6;
    logic [4:0] r_clamp_t6;
    logic [7:0] exp_norm_t6;

    fp_pipe_lzc #(
        .WIDTH(34)
    ) u_lzc (
        .i_value(t6_mag_q),
        .o_count(lz_full_t6)
    );
    assign lz_t6       = lz_full_t6[5:0];
    assign norm_t6     = t6_mag_q << lz_t6;
    assign lead_t6     = t6_big_e_q + 10'sd16 - $signed({4'b0000, lz_t6});
    assign is_ovf_t6   = (lead_t6 > 10'sd127);
    assign is_tiny_t6  = (lead_t6 < -10'sd126);
    assign r_raw_t6    = -10'sd126 - lead_t6;
    assign r_clamp_t6  = !is_tiny_t6 ? 5'd0 : ((r_raw_t6 >= 10'sd24) ? 5'd24 : r_raw_t6[4:0]);
    assign exp_norm_t6 = lead_t6[7:0] + 8'd127;

    logic [33:0] t7_norm_q;
    logic [ 4:0] t7_r_q;
    logic [ 7:0] t7_exp_norm_q;
    logic t7_is_ovf_q, t7_is_tiny_q, t7_sign_q, t7_mag_zero_q, t7_discarded_q;

    // Stage t7 -> t8: subnormal shift, round-to-odd (zero incrementer), special/overflow pack.
    logic [23:0] hi24_t7, sub_lost_mask_t7, sig_raw_t7, sig_t7;
    logic lo10_any_t7, below_t7, inexact_t7;
    logic [ 7:0] exp_out_t7;
    logic [31:0] s_comb_t7;
    logic [ 4:0] fl_comb_t7;

    assign hi24_t7     = t7_norm_q[33:10];
    assign lo10_any_t7 = |t7_norm_q[9:0];
    always_comb begin
      for (int k = 0; k < 24; k++) sub_lost_mask_t7[k] = (t7_r_q > 5'(k));
    end
    assign sig_raw_t7 = (t7_r_q >= 5'd24) ? 24'd0 : (hi24_t7 >> t7_r_q);
    assign below_t7   = lo10_any_t7 || (|(hi24_t7 & sub_lost_mask_t7));
    assign inexact_t7 = below_t7 || t7_discarded_q;
    assign sig_t7     = sig_raw_t7 | {23'd0, inexact_t7};
    assign exp_out_t7 = sig_t7[23] ? t7_exp_norm_q : 8'd0;

    always_comb begin
      if (t7_spec_q.is_nan) begin
        s_comb_t7  = CanonicalNan;
        fl_comb_t7 = {t7_spec_q.inv, 4'b0000};
      end else if (t7_spec_q.is_inf) begin
        s_comb_t7  = {t7_spec_q.inf_sign, 8'hFF, 23'd0};
        fl_comb_t7 = 5'b00000;
      end else if (t7_mag_zero_q) begin
        s_comb_t7  = 32'h0000_0000;
        fl_comb_t7 = 5'b00000;
      end else if (t7_is_ovf_q) begin
        s_comb_t7  = {t7_sign_q, MaxFiniteMag};
        fl_comb_t7 = 5'b00101;
      end else begin
        s_comb_t7  = {t7_sign_q, exp_out_t7, sig_t7[22:0]};
        fl_comb_t7 = {3'b000, (inexact_t7 && t7_is_tiny_q), inexact_t7};
      end
    end

    always_ff @(posedge i_clk) begin
      t3_spec_q      <= t2_spec;
      t3_s0_q        <= t2_p0_q[lane].sign;
      t3_s1_q        <= t2_p1_q[lane].sign;
      t3_e0_q        <= t2_p0_q[lane].exp;
      t3_e1_q        <= t2_p1_q[lane].exp;
      t3_z0_q        <= t2_p0_q[lane].is_zero;
      t3_z1_q        <= t2_p1_q[lane].is_zero;

      t4_spec_q      <= t3_spec_q;
      t4_big_p_q     <= big_p_t3;
      t4_small_p_q   <= small_p_t3;
      t4_big_s_q     <= big_s_t3;
      t4_small_s_q   <= small_s_t3;
      t4_big_e_q     <= big_e_t3;
      t4_d_sat_q     <= d_sat_t3;

      t5_spec_q      <= t4_spec_q;
      t5_big_p_q     <= t4_big_p_q;
      t5_kept_q      <= kept_t4;
      t5_big_s_q     <= t4_big_s_q;
      t5_small_s_q   <= t4_small_s_q;
      t5_big_e_q     <= t4_big_e_q;
      t5_discarded_q <= discarded_t4;

      t6_spec_q      <= t5_spec_q;
      t6_mag_q       <= mag_t5;
      t6_sign_q      <= sign_t5;
      t6_mag_zero_q  <= mag_zero_t5;
      t6_big_e_q     <= t5_big_e_q;
      t6_discarded_q <= t5_discarded_q;

      t7_spec_q      <= t6_spec_q;
      t7_norm_q      <= norm_t6;
      t7_r_q         <= r_clamp_t6;
      t7_exp_norm_q  <= exp_norm_t6;
      t7_is_ovf_q    <= is_ovf_t6;
      t7_is_tiny_q   <= is_tiny_t6;
      t7_sign_q      <= t6_sign_q;
      t7_mag_zero_q  <= t6_mag_zero_q;
      t7_discarded_q <= t6_discarded_q;

      s_out_q[lane]  <= s_comb_t7;
      fl_out_q[lane] <= fl_comb_t7;
    end

    logic unused_lane;
    assign unused_lane = &{1'b0, lz_full_t6[8:6], r_raw_t6[9:5], lead_t6[9:8]};
  end

  assign o_s_lo  = s_out_q[0];
  assign o_s_hi  = s_out_q[1];
  assign o_fl_lo = fl_out_q[0];
  assign o_fl_hi = fl_out_q[1];
endmodule
