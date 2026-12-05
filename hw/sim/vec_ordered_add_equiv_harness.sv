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

// Expose both add paths at their own fixed latencies to the differential test.
module vec_ordered_add_equiv_harness #(
    parameter int unsigned EXP = 8,
    parameter int unsigned FRAC = 23,
    localparam int unsigned W = 1 + EXP + FRAC
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_rm,
    input logic [W-1:0] i_a,
    i_b,
    output logic o_valid,
    o_reference_valid,
    output logic [W-1:0] o_result,
    o_reference_result,
    output logic [4:0] o_flags,
    o_reference_flags
);
  vec_ordered_add #(
      .EXP (EXP),
      .FRAC(FRAC)
  ) u_dut (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(i_valid),
      .i_rm(i_rm),
      .i_a(i_a),
      .i_b(i_b),
      .o_valid(o_valid),
      .o_result(o_result),
      .o_flags(o_flags)
  );
  vec_fma #(
      .EXP (EXP),
      .FRAC(FRAC)
  ) u_reference (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(i_valid),
      .i_rm(i_rm),
      .i_op(2'd2),
      .i_neg_prod(1'b0),
      .i_neg_add(1'b0),
      .i_a(i_a),
      .i_b({W{1'b0}}),
      .i_c(i_b),
      .o_valid(o_reference_valid),
      .o_result(o_reference_result),
      .o_flags(o_reference_flags)
  );
endmodule
