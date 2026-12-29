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

// mul_low_half returns the low word of a 32x32 product one cycle after it takes
// the operands. Operands and valid are free in every cycle. Reset is asserted in
// the first cycle and free after it. The data results hold for every operand
// pair and for back-to-back operations; the valid bit arrives with its result
// unless a reset clears it on the way.
//
// Comparing two 32-bit multipliers bit by bit is out of reach for a solver.
// Here every operand is written as the sum of its parts in place, so the full
// product expands by the distributive law into the three products the unit sums,
// and one that vanishes modulo 2^32. The radix is a free value assumed to be
// 2^17: Yosys turns a constant factor into a shift, which would hide the sum of
// products from the solver.
module mul_low_half_formal (
    input logic i_clk
);
  (* anyconst *) logic [31:0] radix;
  (* anyseq *) logic rst, valid;
  (* anyseq *) logic [14:0] a_high, b_high;
  (* anyseq *) logic [16:0] a_low, b_low;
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
      .i_operand_a({a_high, a_low}),
      .i_operand_b({b_high, b_low}),
      .o_product_low(product_low),
      .o_valid_output(valid_output)
  );

  // Prove the shift identity for every cross sum x, independently of the
  // products. Applying it to half_sum yields the shifted reference below.
  // Both references use all 17 low bits, including in the cross products.
  (* anyseq *) logic [31:0] x;
  logic [31:0] truncated, truncated_q;
  assign truncated = 32'(a_low) * 32'(b_low) +
      ((32'(a_low) * 32'(b_high) + 32'(a_high) * 32'(b_low)) << 17);
  logic valid_q, started = 1'b0;
  always_ff @(posedge i_clk) begin
    truncated_q <= truncated;
    valid_q <= !rst && valid;
    started <= 1'b1;
  end

  always_comb begin
    assume (radix == 32'h2_0000);
    if (!started) assume (rst);
    a_operand_a : assert (operand_a == {a_high, a_low});
    a_operand_b : assert (operand_b == {b_high, b_low});
    a_identity : assert (half_sum == product);
    a_truncate : assert (x * radix == (x << 17));
    if (started) begin
      a_valid : assert (valid_output == valid_q);
      a_product : assert (product_low == truncated_q);
    end
  end
  always_ff @(posedge i_clk)
    c_back_to_back :
    cover (started && valid_output && $past(valid_output) && product_low[31]);
endmodule : mul_low_half_formal
