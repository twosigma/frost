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

module vec_head_uncached_hold (
    input logic clk,
    input logic rst,
    input logic pre_launch,
    input logic settle,
    input logic p0_cached,
    input logic prepared,
    input logic prepared_state_legal,
    input logic hold_reg,
    input logic request_reg,
    input logic hold_out,
    input logic request_out
);
  logic past_valid = 1'b0;

  always @(posedge clk) begin
    past_valid <= 1'b1;
    if (!past_valid) assume (rst);
    if (past_valid) begin
      p_prelaunch_holds : assert (!pre_launch || hold_reg);
      p_settle_holds_uncached : assert (!settle || hold_reg == !p0_cached);
      p_resume_state_legal : assert (!prepared || prepared_state_legal);
      p_request_reg_holds : assert (!request_reg || hold_reg);
      p_request_holds_bus : assert (!request_out || hold_out);
      c_request_holds_bus : cover (request_out && hold_out);
    end
  end
endmodule

bind vec_head_mmu vec_head_uncached_hold hold_contract (
    .clk(i_clk),
    .rst(i_rst),
    .pre_launch(state_q == HM_RUN_UNC_RD || state_q == HM_RUN_UNC_PRE),
    .settle(state_q == HM_RUN_SETTLE),
    .p0_cached(p0_cached_q),
    .prepared(state_q == HM_PREPARED),
    .prepared_state_legal(prepared_resume_q == HM_COMMIT_ARM ||
                          prepared_resume_q == HM_PARTIAL_ARM ||
                          prepared_resume_q == HM_FAULT_ARM ||
                          prepared_resume_q == HM_RUN_SEEK),
    .hold_reg(unc_bus_hold_q),
    .request_reg(unc_req_q),
    .hold_out(o_unc_bus_hold),
    .request_out(o_unc_req_valid)
);
