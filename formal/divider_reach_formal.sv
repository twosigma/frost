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

// The SBY script connects the observation ports to the divider after flattening.
// The step lemmas use the same preconditions that p_reduced and p_multiples
// check in the running state. Each implication is proved without its peers.
module divider_reach_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_start,
    input logic i_kill,
    input logic i_accept,
    input logic i_is_signed,
    input logic i_is_word,
    input logic i_is_rem,
    input logic [63:0] i_dividend,
    input logic [63:0] i_divisor,
    input logic f_past_valid,
    input logic running_q,
    input logic [63:0] d1_q,
    input logic [63:0] remainder_q,
    input logic [63:0] next_remainder,
    input logic [65:0] d3_q,
    input logic [66:0] d5_q,
    input logic [66:0] d7_q,
    input logic [67:0] d9_q,
    input logic [67:0] d11_q,
    input logic [67:0] d13_q,
    input logic [67:0] d15_q,
    input logic [15:0] select_digit,
    input logic [3:0] digit_in,
    input logic [3:0] q_digit
);
  logic o_idle, o_done;
  logic [63:0] o_result;
  divider #(.WIDTH(64)) dut (.*);

  wire multiples = d3_q == ({1'b0, d1_q, 1'b0} + {2'b0, d1_q}) &&
      d5_q == ({1'b0, d1_q, 2'b0} + {3'b0, d1_q}) &&
      d7_q == ({d1_q, 3'b0} - {3'b0, d1_q}) &&
      d9_q == ({1'b0, d1_q, 3'b0} + {4'b0, d1_q}) &&
      d11_q == ({1'b0, d1_q, 3'b0} + {3'b0, d1_q, 1'b0} + {4'b0, d1_q}) &&
      d13_q == ({1'b0, d1_q, 3'b0} + {2'b0, d1_q, 2'b0} + {4'b0, d1_q}) &&
      d15_q == ({d1_q, 4'b0} - {4'b0, d1_q});

  // Even 15 times the largest divisor plus a full remainder fits in 68 bits.
  wire valid_step = f_past_valid && !i_rst && running_q && remainder_q < d1_q && multiples;
  wire correct_step = {remainder_q, digit_in} ==
      68'(q_digit) * 68'(d1_q) + 68'(next_remainder) && next_remainder < d1_q;

  // Compare the entire select vector with each one-hot mask. At least one
  // mask must match, ruling out both missing and overlapping selections.
  wire [15:0] digit_match;
  for (genvar i = 0; i < 16; i++) begin : g_digit
    assign digit_match[i] = select_digit == (16'd1 << i);
  end
  always_comb begin
    step_select : assert (!valid_step || |digit_match);
    step_digits_0_3 : assert (!valid_step || correct_step || !(|digit_match[3:0]));
    step_digits_4_7 : assert (!valid_step || correct_step || !(|digit_match[7:4]));
    step_digits_8_11 : assert (!valid_step || correct_step || !(|digit_match[11:8]));
    step_digits_12_15 : assert (!valid_step || correct_step || !(|digit_match[15:12]));
  end
endmodule
