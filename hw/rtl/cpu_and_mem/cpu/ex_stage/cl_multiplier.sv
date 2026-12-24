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

// Carry-less multiplier. Reversing both operands lets the low triangular
// product serve CLMUL, CLMULH, and CLMULR. Each group reduces eight multiplier
// bits before the final reduction and result reversal.
//
// The partial products and the result are registered. TWO_STAGE=0 registers
// the operands ahead of them and takes three cycles. TWO_STAGE=1 forms the
// partial products straight from the operand inputs and takes two.
module cl_multiplier #(
    parameter bit TWO_STAGE = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid_input,
    input logic [63:0] i_operand_a,
    input logic [63:0] i_operand_b,
    input logic i_reverse,
    input logic i_high,
    output logic [63:0] o_result,
    output logic o_valid_output
);
  logic [63:0] operand_a_sel, operand_b_sel;  // After the reversal
  logic [63:0] operand_a, operand_b;  // As the partial products read them
  logic reverse, high;  // Aligned with partial_q
  logic [63:0] partial_q[8];
  logic [63:0] reduced, reversed;

  always_comb begin
    for (int bit_idx = 0; bit_idx < 64; bit_idx++) begin
      operand_a_sel[bit_idx] = i_reverse ? i_operand_a[63-bit_idx] : i_operand_a[bit_idx];
      operand_b_sel[bit_idx] = i_reverse ? i_operand_b[63-bit_idx] : i_operand_b[bit_idx];
    end
  end

  if (TWO_STAGE) begin : gen_two_stage
    logic reverse_q, high_q;
    logic [1:0] valid_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) valid_q <= '0;
      else valid_q <= {valid_q[0], i_valid_input};
      reverse_q <= i_reverse;
      high_q <= i_high;
    end
    assign operand_a = operand_a_sel;
    assign operand_b = operand_b_sel;
    assign reverse = reverse_q;
    assign high = high_q;
    assign o_valid_output = valid_q[1];
  end else begin : gen_three_stage
    logic [63:0] operand_a_q, operand_b_q;
    logic reverse_q, high_q, reverse_qq, high_qq;
    logic [2:0] valid_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) valid_q <= '0;
      else valid_q <= {valid_q[1:0], i_valid_input};
      operand_a_q <= operand_a_sel;
      operand_b_q <= operand_b_sel;
      reverse_q <= i_reverse;
      high_q <= i_high;
      reverse_qq <= reverse_q;
      high_qq <= high_q;
    end
    assign operand_a = operand_a_q;
    assign operand_b = operand_b_q;
    assign reverse = reverse_qq;
    assign high = high_qq;
    assign o_valid_output = valid_q[2];
  end

  for (genvar group_idx = 0; group_idx < 8; group_idx++) begin : gen_partial
    logic [63:0] partial;
    always_comb begin
      partial = '0;
      for (int bit_idx = 8 * group_idx; bit_idx < 8 * (group_idx + 1); bit_idx++)
      partial ^= (operand_a << bit_idx) & {64{operand_b[bit_idx]}};
    end
    always_ff @(posedge i_clk) partial_q[group_idx] <= partial;
  end

  always_comb begin
    reduced = '0;
    for (int group_idx = 0; group_idx < 8; group_idx++) reduced ^= partial_q[group_idx];
    for (int bit_idx = 0; bit_idx < 64; bit_idx++) reversed[bit_idx] = reduced[63-bit_idx];
  end
  always_ff @(posedge i_clk)
    o_result <= reverse ? (high ? {1'b0, reversed[63:1]} : reversed) : reduced;
endmodule : cl_multiplier
