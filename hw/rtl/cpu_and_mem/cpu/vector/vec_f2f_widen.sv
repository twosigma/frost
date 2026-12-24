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

// Exact widening of one raw vector element, FP16 to FP32 or, with i_double,
// FP32 to FP64. It serves widening conversions, widening arithmetic and
// widening ordered sums. The destination represents every source value, so
// there is no rounding mode, and a subnormal source becomes a normal number.
// NaNs become the canonical NaN. A signaling NaN raises o_invalid, the only
// possible exception.
//
// One register separates the leading-zero count from the shift. The outputs
// follow from that register, so the caller can choose between the conversion
// and another operand ahead of its own register. An FP32 result is
// zero-extended.
module vec_f2f_widen (
    input logic i_clk,
    input logic i_double,
    input logic [31:0] i_a,
    output logic [63:0] o_result,
    output logic o_invalid
);
  // FP16 fields move to the FP32 positions, exponent zero-extended and
  // fraction left aligned, so one datapath serves both formats.
  logic [31:0] source;
  logic exp_zero, exp_max, frac_zero;
  assign source = i_double ? i_a : {i_a[15], 3'b0, i_a[14:0], 13'b0};
  assign exp_zero = source[30:23] == '0;
  assign exp_max = (&source[27:23]) && (!i_double || (&source[30:28]));
  assign frac_zero = source[22:0] == '0;

  // Distance from a subnormal's leading one to the hidden bit, else zero.
  logic [4:0] distance;
  always_comb begin
    distance = '0;
    for (int k = 0; k < 23; k++) if (exp_zero && source[k]) distance = 5'(23 - k);
  end

  logic double_q, sign_q, zero_q, special_q, nan_q;
  logic [ 7:0] exp_q;  // a subnormal's effective exponent field is one
  logic [22:0] frac_q;
  logic [ 4:0] distance_q;
  always_ff @(posedge i_clk) begin
    double_q <= i_double;
    sign_q <= source[31];
    zero_q <= exp_zero && frac_zero;
    special_q <= exp_max;
    nan_q <= exp_max && !frac_zero;
    exp_q <= {source[30:24], source[23] || exp_zero};
    frac_q <= source[22:0];
    distance_q <= distance;
  end

  // The biases differ by 1023 - 127 for FP32 and 127 - 15 for FP16.
  logic sign;
  logic [10:0] exponent;
  logic [22:0] fraction;
  always_comb begin
    sign = sign_q && !nan_q;
    exponent = 11'(exp_q) + (double_q ? 11'd896 : 11'd112) - 11'(distance_q);
    fraction = frac_q << distance_q;
    if (zero_q) exponent = '0;
    if (special_q) exponent = '1;
    if (nan_q) fraction = {1'b1, 22'b0};
  end
  assign o_result  = double_q ? {sign, exponent, fraction, 29'b0} :
      {32'b0, sign, exponent[7:0], fraction};
  assign o_invalid = nan_q && !frac_q[22];
endmodule
