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

// Exercise the standalone restore and mismatched-commit cases at the
// same edges as the table's update assertions.
module rat_restore_cover (
    input logic clk,
    input logic rst_n,
    input logic restore,
    input logic flush_all,
    input logic reclaim_all,
    input logic any_checkpoint,
    input logic any_mapping,
    input logic mismatched_commit,
    input logic retained
);
  logic active_q = 1'b0;
  always_ff @(posedge clk) begin
    active_q <= rst_n;
    if (active_q && rst_n) begin
      // Restore has priority over the mapping clear. Check that a
      // mapping survives even though the checkpoint pool empties.
      c_restore_with_flush :
      cover ($past(
          restore && flush_all && !reclaim_all && any_checkpoint
      ) && !any_checkpoint && any_mapping);
      c_restore_reclaim :
      cover ($past(restore && reclaim_all && !flush_all && any_checkpoint) && !any_checkpoint);
      c_commit_mismatch : cover (mismatched_commit && retained);
    end
  end
endmodule

bind register_alias_table rat_restore_cover restore_goals (
    .clk(i_clk),
    .rst_n(i_rst_n),
    .restore(i_checkpoint_restore),
    .flush_all(i_flush_all),
    .reclaim_all(i_checkpoint_restore_reclaim_all),
    .any_checkpoint(|checkpoint_valid),
    .any_mapping(|int_rat_valid),
    .mismatched_commit(f_commit_int_active && f_commit_int_was_valid &&
                       !f_commit_int_tag_match && !f_commit2_int_clears_same_dest),
    .retained(int_rat_valid[f_commit_int_dest_reg])
);
