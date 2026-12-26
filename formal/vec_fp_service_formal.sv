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

// Fixed service for transport checks. Only the streaming FMA family,
// floating conversion and ordered sum are exercised by these harnesses.
// Actual launch and format select the response date, independently of
// the executor's tag queue. Results and exception bits are arbitrary.
// This model supplies no arithmetic correctness or lane readiness proof.
// The executor's lane option selects no different service here.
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
  `include "vec_fp_service_latency.svh"

  logic [MaxLatency-1:0] due;
  (* anyseq *) logic [63:0] value;
  (* anyseq *) logic [4:0] flags;
  assign o_latency = service_latency(i_kind, i_aw, i_bw, i_dw);
  assign o_pmu_normalize = 0;
  assign o_ready = 1;
  assign o_ready_next = 1;
  assign o_valid = due[0];
  assign o_result = value;
  assign o_flags = flags;
  always_ff @(posedge i_clk) begin
    if (i_rst) due <= '0;
    else due <= (due >> 1) | (MaxLatency'(i_valid) << (o_latency - 1));
  end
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

// Both service models share one source in each formal file list.
// verilog_lint: waive module-filename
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
  (* anyseq *)logic [63:0] value;
  (* anyseq *)logic [ 4:0] flags;
  logic [13:0] due;
  // Ordered add takes three, four or five clocks. An initial
  // widening conversion occupies two more.
  wire  [ 3:0] latency = (i_dw == 3 ? 5 : i_dw == 2 ? 4 : 3) + (i_aw == i_dw ? 0 : 2);
  assign o_valid  = due[0];
  assign o_result = value;
  assign o_flags  = flags;
  always_ff @(posedge i_clk) begin
    if (i_rst) due <= '0;
    else due <= (due >> 1) | (14'(i_valid) << (latency - 1));
  end
endmodule
