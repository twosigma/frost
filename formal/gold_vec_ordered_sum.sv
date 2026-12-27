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

// One sequential reduction step. Width codes are log2(bytes); i_dw is FP32
// or FP64 and i_aw is either i_dw or one size smaller. Widths remain fixed
// from the cycle before a request until its result returns, so their
// comparison is registered. Widening uses the existing exact conversion,
// preserving its signaling-NaN flag alongside the addition's flags.
module gold_vec_ordered_sum (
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
  logic [63:0] acc_q[9];
  logic [ 2:0] rm_q [9];
  always_ff @(posedge i_clk) begin
    acc_q[0] <= i_acc;
    rm_q[0]  <= i_rm;
    for (int k = 1; k < 9; k++) begin
      acc_q[k] <= acc_q[k-1];
      rm_q[k]  <= rm_q[k-1];
    end
  end
  logic [1:0] result_valid;
  logic [1:0][63:0] result;
  logic [1:0][4:0] flags;
  logic widening;
  always_ff @(posedge i_clk) widening <= i_aw != i_dw;
  for (genvar d = 2; d <= 3; d++) begin : g_format
    localparam int DW = 8 << d;
    localparam int SW = DW / 2;
    localparam int DE = d == 2 ? 8 : 11;
    localparam int SE = d == 2 ? 5 : 8;
    localparam int Stages = d == 2 ? 4 : 5;
    logic cv_valid;
    logic [DW-1:0] cv_result, add_result;
    logic [4:0] cv_flags, add_flags;
    logic [Stages-1:0] invalid_q;
    vec_f2f #(
        .SEXP (SE),
        .SFRAC(SW - SE - 1),
        .DEXP (DE),
        .DFRAC(DW - DE - 1)
    ) u_widen (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid && i_dw == 2'(d) && widening),
        .i_rm(3'd0),
        .i_a(i_a[SW-1:0]),
        .o_valid(cv_valid),
        .o_result(cv_result),
        .o_flags(cv_flags)
    );
    gold_vec_ordered_add #(
        .EXP (DE),
        .FRAC(DW - DE - 1)
    ) u_add (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(cv_valid || (i_valid && i_dw == 2'(d) && !widening)),
        .i_rm(widening ? rm_q[8] : i_rm),
        .i_a(widening ? cv_result : i_a[DW-1:0]),
        .i_b(widening ? acc_q[8][DW-1:0] : i_acc[DW-1:0]),
        .o_valid(result_valid[d-2]),
        .o_result(add_result),
        .o_flags(add_flags)
    );
    always_ff @(posedge i_clk) begin
      invalid_q <= {invalid_q[Stages-2:0], cv_valid && cv_flags[4]};
    end
    assign result[d-2] = 64'(add_result);
    assign flags[d-2]  = add_flags | {invalid_q[Stages-1], 4'b0};
  end
  assign o_valid  = |result_valid;
  assign o_result = i_dw == 3 ? result[1] : result[0];
  assign o_flags  = i_dw == 3 ? flags[1] : flags[0];
`ifndef SYNTHESIS
  // From the first reset (registers start arbitrary in random-start simulation).
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (sim_reset_seen_q && !i_rst && i_valid) assert (widening == (i_aw != i_dw));
  end
`endif
endmodule
