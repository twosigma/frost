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

// Sample the actual branch consumer. Neither the prediction comparison nor
// the link is supplied by this monitor. The station and its writers stay live.
module w3_branch_ram (
    input logic i_clk,
    input logic live,
    input riscv_pkg::rs_issue_t issue,
    input logic qualified,
    input logic killed,
    input logic taken,
    input logic [riscv_pkg::XLEN-1:0] target,
    input logic jalr,
    input riscv_pkg::reorder_buffer_branch_update_t update
);
  wire wrong_target = issue.is_jalr ? target != issue.predicted_target : !issue.predicted_target_ok;
  wire wrong = taken != issue.predicted_taken || (taken && wrong_target);
  wire direct = qualified && !issue.is_jalr && issue.predicted_taken;
  wire indirect = qualified && issue.is_jalr;
  always @(posedge i_clk)
    if (live) begin
      if (direct)
        p_direct_target_check_matches_side_ram :
        assert (issue.predicted_target_ok == (issue.imm == issue.predicted_target));
      if (indirect) begin
        p_jalr_link_matches_side_ram : assert (issue.link_addr == issue.imm);
        p_jalr_link_follows_row_pc :
        assert (issue.link_addr == issue.pc + (issue.is_compressed ?
              riscv_pkg::PcIncrementCompressed : riscv_pkg::PcIncrement32bit));
      end
      p_branch_update_qualification_exact : assert (update.valid == qualified);
      p_prediction_wrong_late_factor_exact : assert (update.mispredicted == (qualified && wrong));
      if (qualified)
        p_qualified_update_uses_raw_jump_class : assert (!issue.is_jal && jalr == issue.is_jalr);

      c_direct_hit : cover (direct && issue.predicted_target_ok);
      c_direct_miss : cover (direct && !issue.predicted_target_ok);
      c_compressed : cover (indirect && issue.is_compressed);
      c_regular : cover (indirect && !issue.is_compressed);
      c_killed : cover (issue.valid && issue.is_branch_class && !issue.is_jal && killed);
      c_bad : cover (qualified && wrong);
      c_good : cover (qualified && !wrong);
    end
endmodule

bind cpu_ooo w3_branch_ram branch_checks (
    .i_clk,
    .live(fv_started && !rst_self),
    .issue(branch_resolution_inst.i_rs_issue_int),
    .qualified(branch_resolution_inst.is_branch_update_issue),
    .killed(branch_resolution_inst.branch_issue_is_flushed),
    .taken(branch_resolution_inst.o_branch_taken_resolved),
    .target(branch_resolution_inst.o_branch_target_resolved),
    .jalr(branch_resolution_inst.o_is_jalr_issue),
    .update(branch_resolution_inst.o_branch_update)
);
