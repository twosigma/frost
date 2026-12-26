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

// While an FP instruction reads ahead, the operand registers load the next group
// on the step before the last pair of the current one. vec_fp_exec registers that
// position a clock early from due_d, which reads only registers and the step.
// Bound to vec_fp_exec, this shows that due_d equals the position computed from
// the next state, group and pair, for every instruction, stall and reset. The
// other checks relate the phase registers that due_d reads to the state.
module vec_fp_due_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic o_ready,
    input logic accept_instruction,
    input logic idle_port_q,
    input logic bc_port_q,
    input logic pre_q,
    input logic extract_q,
    input logic issue_q,
    input logic idle,
    input logic broadcast,
    input logic prepare,
    input logic extract,
    input logic stream,
    input logic stream_next,
    input logic roll_d,
    input logic roll_q,
    input logic sum_q,
    input logic [2:0] group_d,
    input logic [2:0] last_group_q,
    input logic [2:0] pair_d,
    input logic [2:0] last_pair_q,
    input logic stream_step,
    input logic roll_cross,
    input logic roll_miss,
    input logic roll_cancel,
    input logic due_d
);
  logic past = 1'b0;
  always_ff @(posedge i_clk) past <= 1'b1;
  logic [2:0] due_pair;
  logic position_next;
  assign due_pair = (last_pair_q == 3'd0) ? 3'd0 : (last_pair_q - 3'd1);
  assign position_next = roll_d && stream_next && group_d < last_group_q && pair_d == due_pair;
  always_comb begin
    if (!past) assume (i_rst);
    // vec_unit issues only into a ready executor.
    assume (!i_valid || o_ready);
    if (past) begin
      p_idle : assert (idle_port_q == idle);
      p_broadcast : assert (bc_port_q == broadcast);
      p_prepare : assert (pre_q == prepare);
      p_extract : assert (extract_q == extract);
      p_stream : assert (issue_q == stream);
      p_roll_not_sum : assert (!(roll_q && sum_q));
      if (!i_rst) begin
        p_due : assert (due_d == position_next);
        c_accept_in_broadcast : cover (accept_instruction && broadcast);
        c_enter : cover (due_d && !issue_q);
        c_step : cover (due_d && stream_step && !roll_cross);
        c_hold : cover (due_d && issue_q && !stream_step);
        c_cross : cover (due_d && roll_cross);
        c_miss : cover (roll_miss);
        c_cancel : cover (roll_cancel);
      end
    end
  end
endmodule

bind vec_fp_exec vec_fp_due_formal due_position_check (
    .i_clk,
    .i_rst,
    .i_valid,
    .o_ready,
    .accept_instruction,
    .idle_port_q,
    .bc_port_q,
    .pre_q,
    .extract_q,
    .issue_q,
    .idle(state == IDLE),
    .broadcast(state == BCAST_FORMAT),
    .prepare(state == PRE),
    .extract(state == EXTRACT),
    .stream(state == STREAM && !sum_q),
    .stream_next(state_d == STREAM),
    .roll_d,
    .roll_q,
    .sum_q,
    .group_d,
    .last_group_q,
    .pair_d,
    .last_pair_q,
    .stream_step,
    .roll_cross,
    .roll_miss,
    .roll_cancel,
    .due_d
);
