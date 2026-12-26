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

  function automatic logic [6:0] vfrec7_table(input logic [6:0] index);
    case (index)
      7'd0: vfrec7_table = 7'd127;
      7'd1: vfrec7_table = 7'd125;
      7'd2: vfrec7_table = 7'd123;
      7'd3: vfrec7_table = 7'd121;
      7'd4: vfrec7_table = 7'd119;
      7'd5: vfrec7_table = 7'd117;
      7'd6: vfrec7_table = 7'd116;
      7'd7: vfrec7_table = 7'd114;
      7'd8: vfrec7_table = 7'd112;
      7'd9: vfrec7_table = 7'd110;
      7'd10: vfrec7_table = 7'd109;
      7'd11: vfrec7_table = 7'd107;
      7'd12: vfrec7_table = 7'd105;
      7'd13: vfrec7_table = 7'd104;
      7'd14: vfrec7_table = 7'd102;
      7'd15: vfrec7_table = 7'd100;
      7'd16: vfrec7_table = 7'd99;
      7'd17: vfrec7_table = 7'd97;
      7'd18: vfrec7_table = 7'd96;
      7'd19: vfrec7_table = 7'd94;
      7'd20: vfrec7_table = 7'd93;
      7'd21: vfrec7_table = 7'd91;
      7'd22: vfrec7_table = 7'd90;
      7'd23: vfrec7_table = 7'd88;
      7'd24: vfrec7_table = 7'd87;
      7'd25: vfrec7_table = 7'd85;
      7'd26: vfrec7_table = 7'd84;
      7'd27: vfrec7_table = 7'd83;
      7'd28: vfrec7_table = 7'd81;
      7'd29: vfrec7_table = 7'd80;
      7'd30: vfrec7_table = 7'd79;
      7'd31: vfrec7_table = 7'd77;
      7'd32: vfrec7_table = 7'd76;
      7'd33: vfrec7_table = 7'd75;
      7'd34: vfrec7_table = 7'd74;
      7'd35: vfrec7_table = 7'd72;
      7'd36: vfrec7_table = 7'd71;
      7'd37: vfrec7_table = 7'd70;
      7'd38: vfrec7_table = 7'd69;
      7'd39: vfrec7_table = 7'd68;
      7'd40: vfrec7_table = 7'd66;
      7'd41: vfrec7_table = 7'd65;
      7'd42: vfrec7_table = 7'd64;
      7'd43: vfrec7_table = 7'd63;
      7'd44: vfrec7_table = 7'd62;
      7'd45: vfrec7_table = 7'd61;
      7'd46: vfrec7_table = 7'd60;
      7'd47: vfrec7_table = 7'd59;
      7'd48: vfrec7_table = 7'd58;
      7'd49: vfrec7_table = 7'd57;
      7'd50: vfrec7_table = 7'd56;
      7'd51: vfrec7_table = 7'd55;
      7'd52: vfrec7_table = 7'd54;
      7'd53: vfrec7_table = 7'd53;
      7'd54: vfrec7_table = 7'd52;
      7'd55: vfrec7_table = 7'd51;
      7'd56: vfrec7_table = 7'd50;
      7'd57: vfrec7_table = 7'd49;
      7'd58: vfrec7_table = 7'd48;
      7'd59: vfrec7_table = 7'd47;
      7'd60: vfrec7_table = 7'd46;
      7'd61: vfrec7_table = 7'd45;
      7'd62: vfrec7_table = 7'd44;
      7'd63: vfrec7_table = 7'd43;
      7'd64: vfrec7_table = 7'd42;
      7'd65: vfrec7_table = 7'd41;
      7'd66: vfrec7_table = 7'd40;
      7'd67: vfrec7_table = 7'd40;
      7'd68: vfrec7_table = 7'd39;
      7'd69: vfrec7_table = 7'd38;
      7'd70: vfrec7_table = 7'd37;
      7'd71: vfrec7_table = 7'd36;
      7'd72: vfrec7_table = 7'd35;
      7'd73: vfrec7_table = 7'd35;
      7'd74: vfrec7_table = 7'd34;
      7'd75: vfrec7_table = 7'd33;
      7'd76: vfrec7_table = 7'd32;
      7'd77: vfrec7_table = 7'd31;
      7'd78: vfrec7_table = 7'd31;
      7'd79: vfrec7_table = 7'd30;
      7'd80: vfrec7_table = 7'd29;
      7'd81: vfrec7_table = 7'd28;
      7'd82: vfrec7_table = 7'd28;
      7'd83: vfrec7_table = 7'd27;
      7'd84: vfrec7_table = 7'd26;
      7'd85: vfrec7_table = 7'd25;
      7'd86: vfrec7_table = 7'd25;
      7'd87: vfrec7_table = 7'd24;
      7'd88: vfrec7_table = 7'd23;
      7'd89: vfrec7_table = 7'd23;
      7'd90: vfrec7_table = 7'd22;
      7'd91: vfrec7_table = 7'd21;
      7'd92: vfrec7_table = 7'd21;
      7'd93: vfrec7_table = 7'd20;
      7'd94: vfrec7_table = 7'd19;
      7'd95: vfrec7_table = 7'd19;
      7'd96: vfrec7_table = 7'd18;
      7'd97: vfrec7_table = 7'd17;
      7'd98: vfrec7_table = 7'd17;
      7'd99: vfrec7_table = 7'd16;
      7'd100: vfrec7_table = 7'd15;
      7'd101: vfrec7_table = 7'd15;
      7'd102: vfrec7_table = 7'd14;
      7'd103: vfrec7_table = 7'd14;
      7'd104: vfrec7_table = 7'd13;
      7'd105: vfrec7_table = 7'd12;
      7'd106: vfrec7_table = 7'd12;
      7'd107: vfrec7_table = 7'd11;
      7'd108: vfrec7_table = 7'd11;
      7'd109: vfrec7_table = 7'd10;
      7'd110: vfrec7_table = 7'd9;
      7'd111: vfrec7_table = 7'd9;
      7'd112: vfrec7_table = 7'd8;
      7'd113: vfrec7_table = 7'd8;
      7'd114: vfrec7_table = 7'd7;
      7'd115: vfrec7_table = 7'd7;
      7'd116: vfrec7_table = 7'd6;
      7'd117: vfrec7_table = 7'd5;
      7'd118: vfrec7_table = 7'd5;
      7'd119: vfrec7_table = 7'd4;
      7'd120: vfrec7_table = 7'd4;
      7'd121: vfrec7_table = 7'd3;
      7'd122: vfrec7_table = 7'd3;
      7'd123: vfrec7_table = 7'd2;
      7'd124: vfrec7_table = 7'd2;
      7'd125: vfrec7_table = 7'd1;
      7'd126: vfrec7_table = 7'd1;
      7'd127: vfrec7_table = 7'd0;
      default: vfrec7_table = '0;
    endcase
  endfunction

  function automatic logic [6:0] vfrsqrt7_table(input logic [6:0] index);
    case (index)
      7'd0: vfrsqrt7_table = 7'd52;
      7'd1: vfrsqrt7_table = 7'd51;
      7'd2: vfrsqrt7_table = 7'd50;
      7'd3: vfrsqrt7_table = 7'd48;
      7'd4: vfrsqrt7_table = 7'd47;
      7'd5: vfrsqrt7_table = 7'd46;
      7'd6: vfrsqrt7_table = 7'd44;
      7'd7: vfrsqrt7_table = 7'd43;
      7'd8: vfrsqrt7_table = 7'd42;
      7'd9: vfrsqrt7_table = 7'd41;
      7'd10: vfrsqrt7_table = 7'd40;
      7'd11: vfrsqrt7_table = 7'd39;
      7'd12: vfrsqrt7_table = 7'd38;
      7'd13: vfrsqrt7_table = 7'd36;
      7'd14: vfrsqrt7_table = 7'd35;
      7'd15: vfrsqrt7_table = 7'd34;
      7'd16: vfrsqrt7_table = 7'd33;
      7'd17: vfrsqrt7_table = 7'd32;
      7'd18: vfrsqrt7_table = 7'd31;
      7'd19: vfrsqrt7_table = 7'd30;
      7'd20: vfrsqrt7_table = 7'd30;
      7'd21: vfrsqrt7_table = 7'd29;
      7'd22: vfrsqrt7_table = 7'd28;
      7'd23: vfrsqrt7_table = 7'd27;
      7'd24: vfrsqrt7_table = 7'd26;
      7'd25: vfrsqrt7_table = 7'd25;
      7'd26: vfrsqrt7_table = 7'd24;
      7'd27: vfrsqrt7_table = 7'd23;
      7'd28: vfrsqrt7_table = 7'd23;
      7'd29: vfrsqrt7_table = 7'd22;
      7'd30: vfrsqrt7_table = 7'd21;
      7'd31: vfrsqrt7_table = 7'd20;
      7'd32: vfrsqrt7_table = 7'd19;
      7'd33: vfrsqrt7_table = 7'd19;
      7'd34: vfrsqrt7_table = 7'd18;
      7'd35: vfrsqrt7_table = 7'd17;
      7'd36: vfrsqrt7_table = 7'd16;
      7'd37: vfrsqrt7_table = 7'd16;
      7'd38: vfrsqrt7_table = 7'd15;
      7'd39: vfrsqrt7_table = 7'd14;
      7'd40: vfrsqrt7_table = 7'd14;
      7'd41: vfrsqrt7_table = 7'd13;
      7'd42: vfrsqrt7_table = 7'd12;
      7'd43: vfrsqrt7_table = 7'd12;
      7'd44: vfrsqrt7_table = 7'd11;
      7'd45: vfrsqrt7_table = 7'd10;
      7'd46: vfrsqrt7_table = 7'd10;
      7'd47: vfrsqrt7_table = 7'd9;
      7'd48: vfrsqrt7_table = 7'd9;
      7'd49: vfrsqrt7_table = 7'd8;
      7'd50: vfrsqrt7_table = 7'd7;
      7'd51: vfrsqrt7_table = 7'd7;
      7'd52: vfrsqrt7_table = 7'd6;
      7'd53: vfrsqrt7_table = 7'd6;
      7'd54: vfrsqrt7_table = 7'd5;
      7'd55: vfrsqrt7_table = 7'd4;
      7'd56: vfrsqrt7_table = 7'd4;
      7'd57: vfrsqrt7_table = 7'd3;
      7'd58: vfrsqrt7_table = 7'd3;
      7'd59: vfrsqrt7_table = 7'd2;
      7'd60: vfrsqrt7_table = 7'd2;
      7'd61: vfrsqrt7_table = 7'd1;
      7'd62: vfrsqrt7_table = 7'd1;
      7'd63: vfrsqrt7_table = 7'd0;
      7'd64: vfrsqrt7_table = 7'd127;
      7'd65: vfrsqrt7_table = 7'd125;
      7'd66: vfrsqrt7_table = 7'd123;
      7'd67: vfrsqrt7_table = 7'd121;
      7'd68: vfrsqrt7_table = 7'd119;
      7'd69: vfrsqrt7_table = 7'd118;
      7'd70: vfrsqrt7_table = 7'd116;
      7'd71: vfrsqrt7_table = 7'd114;
      7'd72: vfrsqrt7_table = 7'd113;
      7'd73: vfrsqrt7_table = 7'd111;
      7'd74: vfrsqrt7_table = 7'd109;
      7'd75: vfrsqrt7_table = 7'd108;
      7'd76: vfrsqrt7_table = 7'd106;
      7'd77: vfrsqrt7_table = 7'd105;
      7'd78: vfrsqrt7_table = 7'd103;
      7'd79: vfrsqrt7_table = 7'd102;
      7'd80: vfrsqrt7_table = 7'd100;
      7'd81: vfrsqrt7_table = 7'd99;
      7'd82: vfrsqrt7_table = 7'd97;
      7'd83: vfrsqrt7_table = 7'd96;
      7'd84: vfrsqrt7_table = 7'd95;
      7'd85: vfrsqrt7_table = 7'd93;
      7'd86: vfrsqrt7_table = 7'd92;
      7'd87: vfrsqrt7_table = 7'd91;
      7'd88: vfrsqrt7_table = 7'd90;
      7'd89: vfrsqrt7_table = 7'd88;
      7'd90: vfrsqrt7_table = 7'd87;
      7'd91: vfrsqrt7_table = 7'd86;
      7'd92: vfrsqrt7_table = 7'd85;
      7'd93: vfrsqrt7_table = 7'd84;
      7'd94: vfrsqrt7_table = 7'd83;
      7'd95: vfrsqrt7_table = 7'd82;
      7'd96: vfrsqrt7_table = 7'd80;
      7'd97: vfrsqrt7_table = 7'd79;
      7'd98: vfrsqrt7_table = 7'd78;
      7'd99: vfrsqrt7_table = 7'd77;
      7'd100: vfrsqrt7_table = 7'd76;
      7'd101: vfrsqrt7_table = 7'd75;
      7'd102: vfrsqrt7_table = 7'd74;
      7'd103: vfrsqrt7_table = 7'd73;
      7'd104: vfrsqrt7_table = 7'd72;
      7'd105: vfrsqrt7_table = 7'd71;
      7'd106: vfrsqrt7_table = 7'd70;
      7'd107: vfrsqrt7_table = 7'd70;
      7'd108: vfrsqrt7_table = 7'd69;
      7'd109: vfrsqrt7_table = 7'd68;
      7'd110: vfrsqrt7_table = 7'd67;
      7'd111: vfrsqrt7_table = 7'd66;
      7'd112: vfrsqrt7_table = 7'd65;
      7'd113: vfrsqrt7_table = 7'd64;
      7'd114: vfrsqrt7_table = 7'd63;
      7'd115: vfrsqrt7_table = 7'd63;
      7'd116: vfrsqrt7_table = 7'd62;
      7'd117: vfrsqrt7_table = 7'd61;
      7'd118: vfrsqrt7_table = 7'd60;
      7'd119: vfrsqrt7_table = 7'd59;
      7'd120: vfrsqrt7_table = 7'd59;
      7'd121: vfrsqrt7_table = 7'd58;
      7'd122: vfrsqrt7_table = 7'd57;
      7'd123: vfrsqrt7_table = 7'd56;
      7'd124: vfrsqrt7_table = 7'd56;
      7'd125: vfrsqrt7_table = 7'd55;
      7'd126: vfrsqrt7_table = 7'd54;
      7'd127: vfrsqrt7_table = 7'd53;
      default: vfrsqrt7_table = '0;
    endcase
  endfunction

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
  always_comb begin
    estimate_s2 = rsqrt_s1_q ? vfrsqrt7_table({exp_s1_q[0], sig7_s1_q[6:1]}) :
        vfrec7_table(sig7_s1_q);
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
