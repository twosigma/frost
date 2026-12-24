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

// mul_low_half returns the low word of a 32x32 product two cycles after it takes
// the operands. Operands and valid are free in every cycle. Reset is asserted in
// the first cycle and free after it. The data results hold for every operand
// pair and for back-to-back operations; the valid bit arrives with its result
// unless a reset clears it on the way.
//
// Comparing two 32-bit multipliers bit by bit is out of reach for a solver.
// Here every operand is written as the sum of its halves in place, so the full
// product expands by the distributive law into the three products the unit sums,
// and one that vanishes modulo 2^32. The radix is a free value assumed to be
// 2^16: Yosys turns a constant factor into a shift, which would hide the sum of
// products from the solver.
module mul_low_half_formal (
    input logic i_clk
);
  (* anyconst *) logic [31:0] radix;
  (* anyseq *) logic rst, valid;
  (* anyseq *) logic [15:0] a_high, a_low, b_high, b_low;
  logic [31:0] operand_a, operand_b, product, half_sum, product_low;
  logic valid_output;
  assign operand_a = 32'(a_high) * radix + 32'(a_low);
  assign operand_b = 32'(b_high) * radix + 32'(b_low);
  assign product = operand_a * operand_b;
  assign half_sum = 32'(a_low) * 32'(b_low) +
      (32'(a_low) * 32'(b_high) + 32'(a_high) * 32'(b_low)) * radix;

  mul_low_half dut (
      .i_clk,
      .i_rst(rst),
      .i_valid_input(valid),
      .i_operand_a(operand_a),
      .i_operand_b(operand_b),
      .o_product_low(product_low),
      .o_valid_output(valid_output)
  );

  // The values two cycles ago, and how many cycles have passed, up to two.
  logic [31:0] product_q[2], half_sum_q[2];
  logic [1:0] valid_q;
  logic [1:0] age = '0;
  always_ff @(posedge i_clk) begin
    product_q <= '{product, product_q[0]};
    half_sum_q <= '{half_sum, half_sum_q[0]};
    valid_q <= rst ? '0 : {valid_q[0], valid};
    if (age != 2'd2) age <= age + 2'd1;
  end

  always_comb begin
    assume (radix == 32'h1_0000);
    if (age == 0) assume (rst);
    a_operand_a : assert (operand_a == {a_high, a_low});
    a_operand_b : assert (operand_b == {b_high, b_low});
    a_identity : assert (half_sum == product);
    if (age != 0) a_valid : assert (valid_output == valid_q[1]);
    if (age == 2) begin
      a_half_sum : assert (product_low == half_sum_q[1]);
      a_product : assert (product_low == product_q[1]);
    end
  end
  // Back-to-back products, the second one negative as a signed word.
  always_ff @(posedge i_clk)
    c_back_to_back :
    cover (age == 2 && valid_output && $past(valid_output) && product_low[31]);
endmodule : mul_low_half_formal
