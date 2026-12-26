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

// Check each accepted 64-bit division through sign restoration. Narrow
// operands arrive sign- or zero-extended at this same boundary. Inputs
// may change while busy and reset may interrupt a transaction.
module vec_fixed_div_formal (
    input logic clk,
    input logic reset,
    input logic valid,
    input logic is_signed,
    input logic is_rem,
    input logic [63:0] a,
    b
);
  logic seen = 0;
  wire  rst = !seen || reset;
  logic [63:0] a_q, b_q;
  logic signed_q, rem_q, active_q, due_q;
  logic [63:0] quo_mag, rem_mag;
  wire signed [64:0] dividend = {signed_q && a_q[63], a_q};
  wire signed [64:0] divisor = {signed_q && b_q[63], b_q};
  wire [63:0] num = dividend < 0 ? -dividend : dividend;
  wire [63:0] den = divisor < 0 ? -divisor : divisor;
  wire neg = rem_q ? dividend < 0 : (dividend < 0) != (divisor < 0);
  wire [63:0] mag = rem_q ? rem_mag : quo_mag;
  wire [63:0] result = den == 0 && !rem_q ? '1 : neg ? -mag : mag;

  vec_div_lane dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(valid),
      .i_signed(is_signed),
      .i_rem(is_rem),
      .i_a(a),
      .i_b(b),
      .o_valid(),
      .o_result()
  );

  `define DIV dut
  `include "vec_fixed_div_steps.svh"
  `undef DIV

  wire fast = den == 0 || num < den || den == 1 || num == den;
  wire finish = (dut.state_q == DivPrep && fast) ||
      (dut.state_q == DivAlign && dut.pow2_q) || dut.state_q == DivSign;

  // The latest response follows the launch by 36 clocks. The
  // remaining work decreases on every busy edge, including ALIGN.
  logic [5:0] budget;
  logic launched;
  always @(posedge clk) begin
    seen <= 1;
    if (rst) begin
      launched <= 0;
      active_q <= 0;
      due_q <= 0;
    end else begin
      launched <= valid && !dut.busy_q;
      if (launched) assert (dut.state_q == DivPrep && !dut.o_valid);
      due_q <= finish;
      if (active_q) budget <= budget - 1;
      if (dut.state_q == DivPrep) assert (budget == 35);
      if (dut.state_q == DivAlign) assert (budget == 34);
      if (dut.state_q == DivRun) assert (budget >= left + 1 && left <= 32);
      if (dut.state_q == DivSign) assert (budget >= 1);
      if (valid && !dut.busy_q) begin
        budget <= 35;
        a_q <= a;
        b_q <= b;
        signed_q <= is_signed;
        rem_q <= is_rem;
        active_q <= 1;
      end else if (finish) active_q <= 0;
      p_busy : assert (dut.busy_q == active_q);
      p_return : assert (dut.o_valid == due_q);
      if (due_q) p_result : assert (!active_q && dut.o_result == result);
      if (active_q) begin
        p_operands : assert (dut.dividend_q == a_q && dut.dividend_mag_q == num && dut.d1_q == den);
        p_mode : assert (dut.rem_q == rem_q && dut.neg_q == neg);
      end
      if (dut.state_q != DivRun) assert (left == 0);
      if (dut.state_q == DivPrep) assert (dut.is_prep_done == fast);
      if (dut.state_q == DivAlign) begin
        assert (num > den && den >= 2);
        // A shift back to the input cannot detect ones in the vacated
        // low bits. Those would survive in the high quotient digits.
        assert (dut.align_shifted == ({64'd0, num} << dut.align_shift_q));
      end
      if (dut.state_q == DivAlign && !dut.pow2_q) assert (den >= 3);
      if (dut.state_q == DivRun) assert (den >= 3);
      c_long :
      cover (dut.o_valid && due_q && num == '1 && den == 3 && !rem_q &&
                      dut.o_result == 64'h5555_5555_5555_5555);
    end
  end
endmodule
