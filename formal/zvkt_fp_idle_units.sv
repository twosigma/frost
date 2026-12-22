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

// Idle stand-ins for the FP lanes and the ordered-sum adder in the FP slide
// cover tasks of zvkt_exec. A slide launches neither: the slide proofs, which
// use the real units, check that both lanes stay empty, so the real units
// never return a result along a slide trace. The executor reads lane readiness
// only to launch stream beats and results and flags only with valid, so these
// constant outputs leave every slide trace unchanged while the cover search
// carries no arithmetic.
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
  assign o_pmu_normalize = 1'b0;
  assign o_ready = 1'b1;
  assign o_ready_next = 1'b1;
  assign o_valid = 1'b0;
  assign o_latency = '0;
  assign o_result = '0;
  assign o_flags = '0;
endmodule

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
  assign o_valid  = 1'b0;
  assign o_result = '0;
  assign o_flags  = '0;
endmodule
