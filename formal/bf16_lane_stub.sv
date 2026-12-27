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
// A stand-in for vec_fp_lane in the BF16 walks. It takes a BF16 conversion or
// a multiply-add on single-precision operands in any clock and returns an
// arbitrary result nine clocks later. The bf16_lane_timing target proves that
// the real lane has this timing for every mix of the two, and the arithmetic
// targets prove its results. Any other configuration leaves the readiness and
// the latency arbitrary and must not launch.
// verilog_lint: waive module-filename
module vec_fp_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [ 8:0] launched_q;
  // Undriven, so each clock has its own value.
  logic [63:0] any_result;
  logic [ 4:0] any_flags;
  logic any_ready, any_ready_next;
  logic [4:0] any_latency;
  wire bf16 = i_kind == 3'd7 || (i_kind == 3'd0 && i_aw == 2'd2 && i_bw == 2'd2 && i_dw == 2'd2);
  always_ff @(posedge i_clk) begin
    launched_q <= i_rst ? '0 : {launched_q[7:0], i_valid};
    if (i_valid && !i_rst) p_bf16_launch : assert (bf16);
  end
  assign o_pmu_normalize = 1'b0;
  assign o_ready = bf16 || any_ready;
  assign o_ready_next = bf16 || any_ready_next;
  assign o_valid = launched_q[8];
  assign o_latency = bf16 ? 5'd9 : any_latency;
  assign o_result = any_result;
  assign o_flags = any_flags;
endmodule

// verilog_lint: waive module-filename
module vec_fp_fma_lite_lane #(
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  vec_fp_lane #(
      .EXECUTOR_ONLY(EXECUTOR_ONLY)
  ) u_impl (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_kind,
      .i_op,
      .i_aw,
      .i_bw,
      .i_dw,
      .i_rm,
      .i_signed(1'b0),
      .i_neg_prod,
      .i_neg_add,
      .i_a,
      .i_b,
      .i_c,
      .o_pmu_normalize(),
      .o_ready,
      .o_ready_next,
      .o_valid,
      .o_latency,
      .o_result,
      .o_flags
  );
endmodule
