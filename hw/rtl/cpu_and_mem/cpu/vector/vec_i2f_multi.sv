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

// One accepted width pair per cycle. Tags travel with the result.
module vec_i2f_multi (
    input logic i_clk,
    i_rst,
    i_valid,
    i_signed,
    input logic [1:0] i_fmt,
    i_iw,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    output logic o_valid,
    output logic [1:0] o_fmt,
    o_iw,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [6:0] valid_q;
  logic [1:0] fmt_q[7], iw_q[7];
  logic [2:0] rm_q[7];
  logic [63:0] raw, extended, magnitude, mag2, mag3, win;
  logic signed_q;
  logic [6:1] sign_q, zero_q;
  logic [19:0] blocks;
  logic [ 5:0] lz;
  logic [6:0] e, exp5, exp6;
  logic [52:0] retained, sig5;
  logic guard, sticky, inc5, nx5, nx6;
  logic [53:0] rounded;
  logic carry;
  always_comb begin
    case (iw_q[0])
      0: extended = {{56{signed_q && raw[7]}}, raw[7:0]};
      1: extended = {{48{signed_q && raw[15]}}, raw[15:0]};
      2: extended = {{32{signed_q && raw[31]}}, raw[31:0]};
      default: extended = raw;
    endcase
    case (fmt_q[4])
      1: {retained, guard, sticky} = {42'b0, win[63:53], win[52], |win[51:0]};
      2: {retained, guard, sticky} = {29'b0, win[63:40], win[39], |win[38:0]};
      default: {retained, guard, sticky} = {win[63:11], win[10], |win[9:0]};
    endcase
    case (fmt_q[6])
      1: carry = rounded[11];
      2: carry = rounded[24];
      default: carry = rounded[53];
    endcase
  end
  wire vec_fp_format_pkg::exp_t unbiased = vec_fp_format_pkg::exp_t'(exp6);
  wire vec_fp_format_pkg::exp_t max_exp = vec_fp_format_pkg::bias(fmt_q[6]);
  always_ff @(posedge i_clk) begin
    valid_q <= i_rst ? '0 : {valid_q[5:0], i_valid};
    o_valid <= !i_rst && valid_q[6];
    raw <= i_a;
    signed_q <= i_signed;
    fmt_q[0] <= i_fmt;
    iw_q[0] <= i_iw;
    rm_q[0] <= i_rm;
    for (int k = 1; k < 7; k++) begin
      fmt_q[k] <= fmt_q[k-1];
      iw_q[k]  <= iw_q[k-1];
      rm_q[k]  <= rm_q[k-1];
    end
    o_fmt <= fmt_q[6];
    o_iw <= iw_q[6];
    sign_q <= {sign_q[5:1], signed_q && extended[63]};
    zero_q <= {zero_q[5:1], extended == 0};
    // Unsigned magnitude also represents the most negative signed integer.
    magnitude <= signed_q && extended[63] ? -extended : extended;
    blocks <= vec_fp_format_pkg::lz_blocks(magnitude);
    mag2 <= magnitude;
    lz <= vec_fp_format_pkg::lz_total(blocks);
    mag3 <= mag2;
    win <= mag3 << lz;
    e <= 7'd63 - 7'(lz);
    sig5 <= retained;
    exp5 <= e;
    inc5 <= vec_fp_format_pkg::increment(rm_q[4], sign_q[4], retained[0], guard, sticky);
    nx5 <= guard || sticky;
    rounded <= {1'b0, sig5} + 54'(inc5);
    nx6 <= nx5;
    exp6 <= exp5;
    if (zero_q[6]) begin
      o_result <= '0;
      o_flags  <= '0;
    end else if (unbiased > max_exp || (unbiased == max_exp && carry)) begin
      o_result <= vec_fp_format_pkg::overflow_fp(fmt_q[6], sign_q[6], rm_q[6]);
      o_flags  <= 5'b00101;
    end else begin
      o_result <= vec_fp_format_pkg::encode_fp(
          fmt_q[6],
          sign_q[6],
          11'(unbiased + max_exp + vec_fp_format_pkg::exp_t'(carry)),
          rounded[51:0]
      );
      o_flags <= 5'(nx6);
    end
  end
endmodule
