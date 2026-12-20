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
module vec_f2i_multi (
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
  // Reject out-of-range exponents while they are still signed and full
  // width. A tiny nonzero operand contributes sticky even when no bits shift.
  logic [4:0] valid_q;
  logic [1:0] fmt_q[5], iw_q[5];
  logic [2:0] rm_q[3];
  logic [4:0] signed_q;
  logic [63:0] raw;
  vec_fp_format_pkg::operand_t a;
  vec_fp_format_pkg::exp_t e, imax;
  logic tiny, big, special;
  assign a = vec_fp_format_pkg::decode_fp(fmt_q[0], raw);
  assign e = vec_fp_format_pkg::exponent(a, fmt_q[0]);
  assign imax = (15'sd8 << iw_q[0]) - 15'sd1;
  assign tiny = e < -15'sd1;
  assign special = a.infinite || a.nan;
  assign big = !special && e > imax;

  logic [52:0] sig;
  logic [ 6:0] amount;
  logic discard, xsticky, sticky_q;
  logic [116:0] fixed_q;
  logic [ 63:0] integer_q;
  logic inc_q, nx_q, nx;
  logic [64:0] rounded;
  logic [4:1] sign_q, nan_q, invalid_q;
  wire sticky = sticky_q || |fixed_q[51:0];
  wire [64:0] upper = 65'd1 << (7'd8 << iw_q[4]);
  wire [64:0] limit = upper >> 1;
  wire [63:0] mask = 64'(upper - 1'b1);
  wire fits = signed_q[4] ? (sign_q[4] ? rounded <= limit : rounded < limit) :
                            (sign_q[4] ? rounded == 0 : rounded < upper);
  wire negative = sign_q[4] && !nan_q[4];
  wire [63:0] saturated = signed_q[4] ? (negative ? limit[63:0] : limit[63:0]-1'b1) :
                                        (negative ? '0 : mask);
  always_ff @(posedge i_clk) begin
    valid_q <= i_rst ? '0 : {valid_q[3:0], i_valid};
    o_valid <= !i_rst && valid_q[4];
    raw <= i_a;
    fmt_q[0] <= i_fmt;
    iw_q[0] <= i_iw;
    signed_q <= {signed_q[3:0], i_signed};
    rm_q[0] <= i_rm;
    for (int k = 1; k < 5; k++) begin
      fmt_q[k] <= fmt_q[k-1];
      iw_q[k]  <= iw_q[k-1];
      if (k < 3) rm_q[k] <= rm_q[k-1];
    end
    o_fmt <= fmt_q[4];
    o_iw <= iw_q[4];
    sign_q <= {sign_q[3:1], a.sign};
    nan_q <= {nan_q[3:1], a.nan};
    invalid_q <= {invalid_q[3:1], special || big};
    sig <= a.sig;
    amount <= tiny || big || special ? 7'd0 : 7'(e + 15'sd1);
    discard <= tiny || big || special;
    xsticky <= tiny && |a.sig;
    fixed_q <= discard ? '0 : 117'(sig) << amount;
    sticky_q <= xsticky;
    integer_q <= fixed_q[116:53];
    inc_q <= vec_fp_format_pkg::increment(rm_q[2], sign_q[2], fixed_q[53], fixed_q[52], sticky);
    nx_q <= fixed_q[52] || sticky;
    rounded <= {1'b0, integer_q} + 65'(inc_q);
    nx <= nx_q;
    if (invalid_q[4] || !fits) begin
      o_flags  <= 5'b10000;
      o_result <= saturated;
    end else begin
      o_flags  <= 5'(nx);
      o_result <= (sign_q[4] ? -rounded[63:0] : rounded[63:0]) & mask;
    end
  end
endmodule
