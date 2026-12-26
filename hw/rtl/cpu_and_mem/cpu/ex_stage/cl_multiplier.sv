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

// Carry-less multiplier. CLMUL, CLMULH, and CLMULR select slices
// of a full polynomial product. Three shifted AND rows fit in
// one six-input function. Six triples make a group and four groups cover
// all 64 rows. TWO_STAGE registers the groups before the final XOR.
// The result register samples every cycle regardless of data and validity.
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
  logic [71:0][127:0] rows;
  (* keep = "true" *)logic [23:0][127:0] triples;
  (* keep = "true" *)logic [ 3:0][127:0] partial;
  logic [ 3:0][127:0] aligned;
  logic reverse, high;
  (* keep = "true" *) logic [127:0] reduced;

  // Zero padding keeps every group the same shape.
  assign rows[71:64] = '0;
  for (genvar r = 0; r < 64; r++) begin : gen_row
    assign rows[r] = ({64'b0, i_operand_a} << r) & {128{i_operand_b[r]}};
  end
  for (genvar t = 0; t < 24; t++) begin : gen_triple
    assign triples[t] = rows[3*t] ^ rows[3*t+1] ^ rows[3*t+2];
  end
  for (genvar g = 0; g < 4; g++) begin : gen_partial
    assign partial[g] = (triples[6*g] ^ triples[6*g+1]) ^ (triples[6*g+2] ^ triples[6*g+3]) ^
        (triples[6*g+4] ^ triples[6*g+5]);
  end

  if (TWO_STAGE) begin : gen_two_stage
    logic [1:0] valid_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) valid_q <= '0;
      else valid_q <= {valid_q[0], i_valid_input};
      reverse <= i_reverse;
      high <= i_high;
      aligned <= partial;
    end
    assign o_valid_output = valid_q[1];
  end else begin : gen_one_stage
    logic valid_q;
    always_ff @(posedge i_clk) begin
      if (i_rst) valid_q <= 1'b0;
      else valid_q <= i_valid_input;
    end
    assign reverse = i_reverse;
    assign high = i_high;
    assign aligned = partial;
    assign o_valid_output = valid_q;
  end

  assign reduced = (aligned[0] ^ aligned[1]) ^ (aligned[2] ^ aligned[3]);
  always_ff @(posedge i_clk)
    o_result <= reverse ? (high ? reduced[127:64] : reduced[126:63]) : reduced[63:0];
endmodule : cl_multiplier
