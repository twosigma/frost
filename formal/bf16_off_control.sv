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

// Exercise the registered two-lane executor independently of the
// reference scheduler. Drop only the iterative opcodes that the frozen
// reference cannot accept. The safety model even permits offers while
// busy. The two witnesses observe a real launch and a returning beat.
module bf16_off_control (
    input logic i_clk,
    i_rst,
    offer,
    i_prepare,
    i_overlap,
    input logic [31:0] i_insn,
    i_rw_mask,
    i_wr_mask,
    input logic [1:0] i_sew,
    input logic [15:0] i_vl,
    i_vstart,
    input logic [63:0] i_scalar,
    input logic [2:0] i_frm,
    input logic [3:0][255:0] i_rdata,
    input logic i_next_a,
    i_next_b,
    input logic [31:0] i_next_a_rw_mask,
    i_next_a_wr_mask,
    i_next_b_rw_mask,
    i_next_b_wr_mask
);
  logic past_valid = 1'b0;
  wire iterative = (i_insn[31:26] inside {6'h20, 6'h21}) ||
      (i_insn[31:26] == 6'h13 && i_insn[19:15] == 0);
  wire i_valid = offer && !iterative;
  vec_fp_exec #(
      .LANES(2),
      .VRF_REG_DATA(1),
      .REGISTERED_HAZARD(1)
  ) dut (
      .o_ready(),
      .o_wr_mask(),
      .o_rw_mask(),
      .o_idle(),
      .o_flags_valid(),
      .o_flags(),
      .o_raddr(),
      .o_we(),
      .o_waddr(),
      .o_wdata(),
      .o_wbe(),
      .o_pmu_fp(),
      .o_pmu_refill(),
      .o_pmu_conflict(),
      .o_rd_req_next(),
      .o_rd_done(),
      .*
  );
  always_comb if (!past_valid) assume (i_rst);
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (past_valid && !i_rst) begin
      c_push : cover (dut.stream_launch && dut.tag_count_q == 0);
      c_pop : cover (dut.stream_result && dut.tag_count_q > 1);
    end
  end
  `include "bf16_tag_checks.svh"
endmodule
