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

// Standalone scalar (one-bit, SEW64) mask reference module; production
// vec_int_exec streams 64-bit beats through vec_mask_unit.
// Reseed at combine, including on a masked first element of a suffix.
module vec_mask_bit #(
    parameter int MAX_BITS = 256
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_first,
    input vec_pkg::mask_op_e i_op,
    input logic i_a,
    i_act,
    output logic o_valid,
    output logic [63:0] o_result
);
  localparam int CountBits = $clog2(MAX_BITS + 1);
  logic s0_valid, s1_valid, s0_first, s1_first, s0_act, s1_act, s0_x, s1_x;
  vec_pkg::mask_op_e s0_op, s1_op;
  logic [CountBits-1:0] count_q, index_q;
  logic found_q;
  wire [CountBits-1:0] count_in = s1_first ? '0 : count_q;
  wire [CountBits-1:0] index_in = s1_first ? '0 : index_q;
  wire found_in = !s1_first && found_q;
  wire scan = s1_op == vec_pkg::VK_SBF || s1_op == vec_pkg::VK_SIF || s1_op == vec_pkg::VK_SOF;

  always_ff @(posedge i_clk) begin
    s0_first <= i_first;
    s0_act <= i_act;
    s0_x <= i_act && i_a;
    s0_op <= i_op;
    s1_first <= s0_first;
    s1_act <= s0_act;
    s1_x <= s0_x;
    s1_op <= s0_op;
    if (i_rst) begin
      s0_valid <= 1'b0;
      s1_valid <= 1'b0;
      o_valid  <= 1'b0;
      count_q  <= '0;
      index_q  <= '0;
      found_q  <= 1'b0;
    end else begin
      s0_valid <= i_valid;
      s1_valid <= s0_valid;
      o_valid  <= s1_valid;
      if (s1_valid) begin
        count_q <= count_in + CountBits'(s1_op == vec_pkg::VK_IOTA && s1_x);
        index_q <= index_in + CountBits'(s1_op == vec_pkg::VK_ID);
        found_q <= found_in || (scan && s1_x);
      end
    end
    case (s1_op)
      vec_pkg::VK_SBF: o_result <= 64'(!found_in && s1_act && !s1_x);
      vec_pkg::VK_SIF: o_result <= 64'(!found_in && s1_act);
      vec_pkg::VK_SOF: o_result <= 64'(!found_in && s1_x);
      vec_pkg::VK_IOTA: o_result <= 64'(count_in);
      default: o_result <= 64'(index_in);
    endcase
  end
endmodule
