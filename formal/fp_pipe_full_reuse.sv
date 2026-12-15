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

module fp_pipe_full_reuse (
    input logic i_clk
);
  logic [5:0] cycle = 0;
  always_ff @(posedge i_clk) cycle <= cycle + 1'b1;
  riscv_pkg::rs_issue_t issue;
  always_comb begin
    issue = '0;
    issue.valid = (cycle >= 1 && cycle <= 17) || cycle == 30;
    issue.op = cycle == 1 ? riscv_pkg::FDIV_D : riscv_pkg::FADD_D;
    issue.rob_tag = cycle == 1 ? 0 : (cycle == 17 || cycle == 30) ? 2 : 5'(cycle + 1);
    issue.src1_value = cycle == 1 ? 64'h4018000000000000 :
        cycle == 30 ? 64'h4000000000000000 : 64'h3ff0000000000000;
    issue.src2_value = cycle == 1 || cycle == 30 ? 64'h4008000000000000 : 64'h3ff0000000000000;
  end
  fp_shim #(
      .PIPELINE(1),
      .LAUNCH_SQUASH(1)
  ) dut (
      .i_clk(i_clk),
      .i_rst_n(cycle != 0),
      .i_rs_issue(issue),
      .i_pipe_accepted(cycle >= 44),
      .i_flush(1'b0),
      .i_flush_en(cycle == 25),
      .i_flush_tag(5'd1),
      .i_rob_head_tag(5'd0),
      .o_fu_complete(),
      .o_fu_busy(),
      .o_pipe_complete(),
      .o_pipe_busy(),
      .o_pipe_active(),
      .o_fwd_wake_valid(),
      .o_fwd_wake_tag(),
      .o_fwd_value()
  );
endmodule
