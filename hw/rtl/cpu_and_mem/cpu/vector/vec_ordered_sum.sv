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

// One reduction step. Width codes are log2(bytes); i_dw is FP16, FP32 or FP64
// and i_aw is either i_dw or one size smaller (FP16->FP32, FP32->FP64). Widths
// remain fixed from the cycle before a request until its result returns, so
// their comparison is registered. A widening request also holds its operands
// and rounding mode through the cycle that returns its result. Its addition
// starts two cycles after the request, once the element passes through
// vec_f2f_widen and the conversion output register, and the conversion's
// signaling-NaN flag joins the addition's flags. A same-width request adds at
// once (fully pipelined at 1 op/cycle) and needs its operands for that cycle
// only.
module vec_ordered_sum (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_acc,
    output logic o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic widening;
  always_ff @(posedge i_clk) widening <= i_aw != i_dw;

  // Edges since a widening request. The source passes through vec_f2f_widen
  // and the registered conversion output before feeding the addition.
  logic [1:0] widen_valid_q;
  logic [63:0] converted, converted_q;
  logic signaling, signaling_q;
  vec_f2f_widen u_widen (
      .i_clk(i_clk),
      .i_double(i_dw == 2'd3),
      .i_a(i_a[31:0]),
      .o_result(converted),
      .o_invalid(signaling)
  );
  always_ff @(posedge i_clk) begin
    if (i_rst) widen_valid_q <= '0;
    else widen_valid_q <= {widen_valid_q[0], i_valid && widening};
    converted_q <= converted;
    signaling_q <= signaling;
  end

  logic [2:0] result_valid;
  logic [2:0][63:0] result;
  logic [2:0][4:0] flags;
  logic add_valid;
  assign add_valid = widening ? widen_valid_q[1] : i_valid;
  for (genvar d = 1; d <= 3; d++) begin : g_format
    localparam int DW = 8 << d;
    localparam int DE = d == 1 ? 5 : (d == 2 ? 8 : 11);
    localparam int Stages = d == 1 ? 3 : (d == 2 ? 4 : 5);
    logic [DW-1:0] add_result;
    logic [4:0] add_flags;
    vec_ordered_add #(
        .EXP (DE),
        .FRAC(DW - DE - 1)
    ) u_add (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(add_valid && i_dw == 2'(d)),
        .i_rm(i_rm),
        .i_a((d > 1 && widening) ? converted_q[DW-1:0] : i_a[DW-1:0]),
        .i_b(i_acc[DW-1:0]),
        .o_valid(result_valid[d-1]),
        .o_result(add_result),
        .o_flags(add_flags)
    );
    if (d > 1) begin : g_widen_invalid
      logic [Stages-1:0] invalid_q;
      always_ff @(posedge i_clk) begin
        invalid_q <= {invalid_q[Stages-2:0], widen_valid_q[1] && signaling_q};
      end
      assign flags[d-1] = add_flags | {invalid_q[Stages-1], 4'b0};
    end else begin : g_native_flags
      assign flags[d-1] = add_flags;
    end
    assign result[d-1] = 64'(add_result);
  end
  assign o_valid  = |result_valid;
  assign o_result = i_dw == 2'd3 ? result[2] : (i_dw == 2'd2 ? result[1] : result[0]);
  assign o_flags  = i_dw == 2'd3 ? flags[2] : (i_dw == 2'd2 ? flags[1] : flags[0]);
`ifndef SYNTHESIS
  // From the first reset (registers start arbitrary in random-start simulation).
  // A widening request is in flight from the cycle after it through the cycle
  // that returns its result.
  logic sim_reset_seen_q = 1'b0;
  logic sim_widening_q;
  logic [134:0] held_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (!i_rst && i_valid && widening) sim_widening_q <= 1'b1;
    else if (i_rst || o_valid) sim_widening_q <= 1'b0;
    held_q <= {i_aw, i_dw, i_rm, i_a, i_acc};
    if (sim_reset_seen_q && !i_rst) begin
      if (i_valid) assert (widening == (i_aw != i_dw));
      if (sim_widening_q) begin
        assert (!i_valid);
        assert ({i_aw, i_dw, i_rm, i_a, i_acc} == held_q);
      end
    end
  end
`endif
endmodule
