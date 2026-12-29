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

// Four-stage pipelined multi-format reciprocal and reciprocal-square-root
// estimate unit (FP16, FP32, FP64). Accepts one request per cycle across any
// format and returns o_valid, o_fmt, o_result and o_flags four cycles later.
module vec_fp_estimate_multi (
    input logic i_clk,
    i_rst,
    i_valid,
    i_rsqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    output logic o_pmu_normalize,
    output logic [3:0] o_ready,
    o_ready_next,
    output logic o_valid,
    output logic [1:0] o_fmt,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  localparam int EW = 15;

  // Stage 0: unpack format fields, classify special values, and count leading zeros
  // on the 53-bit left-aligned significand (bit 52 is 1 for normals, 0 for subnormals).
  vec_fp_format_pkg::operand_t a_s0;
  logic [5:0] lz_s0;
  assign a_s0  = vec_fp_format_pkg::decode_fp(i_fmt, i_a);
  assign lz_s0 = vec_fp_format_pkg::lz_total(vec_fp_format_pkg::lz_blocks({a_s0.sig, 11'b0}));

  logic [2:0] valid_q;
  logic [1:0] fmt_s0_q, fmt_s1_q, fmt_s2_q;
  logic rsqrt_s0_q, rsqrt_s1_q, rsqrt_s2_q;
  logic [2:0] rm_s0_q, rm_s1_q, rm_s2_q;
  logic sign_s0_q, sign_s1_q, sign_s2_q;
  logic nan_s0_q, nan_s1_q, nan_s2_q;
  logic snan_s0_q, snan_s1_q, snan_s2_q;
  logic inf_s0_q, inf_s1_q, inf_s2_q;
  logic zero_s0_q, zero_s1_q, zero_s2_q;
  logic [10:0] ef_s0_q;
  logic [51:0] frac_s0_q;
  logic [5:0] lz_s0_q;
  logic [6:0] sig7_s1_q;
  logic signed [EW-1:0] exp_s1_q;
  logic [6:0] estimate_s2_q;
  logic signed [EW-1:0] out_exp_s2_q;

  // Stage 1: normalize subnormal fraction by lz_s0_q (leading 1 shifts past bit 51,
  // leaving the 7 post-implicit fraction bits at [51:45]) and compute biased normalized exponent.
  logic [51:0] norm_frac_s1;
  logic [6:0] sig7_s1;
  logic signed [EW-1:0] exp_s1;
  assign norm_frac_s1 = frac_s0_q << lz_s0_q;
  assign sig7_s1 = norm_frac_s1[51:45];
  assign exp_s1 = (ef_s0_q == 11'd0) ? (15'sd1 - $signed(
      {9'b0, lz_s0_q}
  )) : $signed(
      {4'b0, ef_s0_q}
  );

  // Stage 2: RVV 1.0 128x7 table lookup and multiplier-free output exponent arithmetic.
  logic [6:0] estimate_s2;
  logic signed [EW-1:0] bias3m1_s2, bias2m1_s2, out_exp_s2;
  vec_fp_estimate_rom u_estimate (
      .i_rsqrt(rsqrt_s1_q),
      .i_rec_index(sig7_s1_q),
      .i_rsqrt_index({exp_s1_q[0], sig7_s1_q[6:1]}),
      .o_estimate(estimate_s2)
  );
  always_comb begin
    bias3m1_s2 = fmt_s1_q == 2'd1 ? 15'sd44 : fmt_s1_q == 2'd2 ? 15'sd380 : 15'sd3068;
    bias2m1_s2 = fmt_s1_q == 2'd1 ? 15'sd29 : fmt_s1_q == 2'd2 ? 15'sd253 : 15'sd2045;
    if (rsqrt_s1_q) out_exp_s2 = (bias3m1_s2 - exp_s1_q) >>> 1;
    else out_exp_s2 = bias2m1_s2 - exp_s1_q;
  end

  // Stage 3: subnormal 1/2-bit right-shift mux, overflow rounding, special cases, and pack.
  logic signed [EW-1:0] max_exp_s3;
  logic [8:0] top9_s3;
  logic [51:0] frac_s3;
  logic [63:0] result_s3;
  logic [4:0] flags_s3;
  always_comb begin
    max_exp_s3 = fmt_s2_q == 2'd1 ? 15'sd30 : fmt_s2_q == 2'd2 ? 15'sd254 : 15'sd2046;
    if (out_exp_s2_q > 15'sd0) top9_s3 = {estimate_s2_q, 2'b00};
    else if (out_exp_s2_q == 15'sd0) top9_s3 = {1'b1, estimate_s2_q, 1'b0};
    else top9_s3 = {2'b01, estimate_s2_q};
    case (fmt_s2_q)
      2'd1: frac_s3 = 52'({top9_s3, 1'b0});
      2'd2: frac_s3 = 52'({top9_s3, 14'b0});
      default: frac_s3 = {top9_s3, 43'b0};
    endcase
    result_s3 = vec_fp_format_pkg::encode_fp(
        fmt_s2_q, sign_s2_q, out_exp_s2_q <= 15'sd0 ? 11'd0 : out_exp_s2_q[10:0], frac_s3);
    flags_s3 = 5'b0;
    if (nan_s2_q || (rsqrt_s2_q && sign_s2_q && !zero_s2_q)) begin
      result_s3 = vec_fp_format_pkg::canonical(fmt_s2_q);
      flags_s3  = {snan_s2_q || !nan_s2_q, 4'b0};
    end else if (zero_s2_q) begin
      result_s3 = vec_fp_format_pkg::encode_fp(fmt_s2_q, sign_s2_q, 11'h7ff, 52'd0);
      flags_s3  = 5'b01000;
    end else if (inf_s2_q) begin
      result_s3 = vec_fp_format_pkg::encode_fp(fmt_s2_q, sign_s2_q, 11'd0, 52'd0);
    end else if (out_exp_s2_q > max_exp_s3) begin
      result_s3 = vec_fp_format_pkg::overflow_fp(fmt_s2_q, sign_s2_q, rm_s2_q);
      flags_s3  = 5'b00101;
    end
  end

  assign o_pmu_normalize = 1'b0;
  assign o_ready = 4'b1110;
  assign o_ready_next = 4'b1110;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      valid_q <= 3'b0;
      o_valid <= 1'b0;
    end else begin
      valid_q <= {valid_q[1:0], i_valid};
      o_valid <= valid_q[2];
    end

    fmt_s0_q <= i_fmt;
    rsqrt_s0_q <= i_rsqrt;
    rm_s0_q <= i_rm;
    sign_s0_q <= a_s0.sign;
    nan_s0_q <= a_s0.nan;
    snan_s0_q <= a_s0.snan;
    inf_s0_q <= a_s0.infinite;
    zero_s0_q <= a_s0.zero;
    ef_s0_q <= a_s0.ef;
    frac_s0_q <= a_s0.sig[51:0];
    lz_s0_q <= lz_s0;

    fmt_s1_q <= fmt_s0_q;
    rsqrt_s1_q <= rsqrt_s0_q;
    rm_s1_q <= rm_s0_q;
    sign_s1_q <= sign_s0_q;
    nan_s1_q <= nan_s0_q;
    snan_s1_q <= snan_s0_q;
    inf_s1_q <= inf_s0_q;
    zero_s1_q <= zero_s0_q;
    sig7_s1_q <= sig7_s1;
    exp_s1_q <= exp_s1;

    fmt_s2_q <= fmt_s1_q;
    rsqrt_s2_q <= rsqrt_s1_q;
    rm_s2_q <= rm_s1_q;
    sign_s2_q <= sign_s1_q;
    nan_s2_q <= nan_s1_q;
    snan_s2_q <= snan_s1_q;
    inf_s2_q <= inf_s1_q;
    zero_s2_q <= zero_s1_q;
    estimate_s2_q <= estimate_s2;
    out_exp_s2_q <= out_exp_s2;

    o_fmt <= fmt_s2_q;
    o_result <= result_s3;
    o_flags <= flags_s3;
  end
endmodule
