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
module vec_fp_due_formal #(
    parameter int unsigned LANES = 4,
    parameter int unsigned RollBits = 3
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic o_ready,
    input logic accept_instruction,
    input logic idle_port_q,
    input logic bc_port_q,
    input logic pair_request,
    input logic pair_request_ref,
    input logic pre_q,
    input logic pre2_q,
    input logic snap_q,
    input logic second_read,
    input logic snapshot,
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
    input logic [RollBits-1:0] pair_d,
    input logic [RollBits-1:0] last_pair_q,
    input logic stream_step,
    input logic roll_cross,
    input logic roll_miss,
    input logic roll_cancel,
    input logic roll_retry_q,
    input logic address,
    input logic capture,
    input logic tag_valid,
    input logic [2:0] group_q,
    input logic [RollBits-1:0] pair_q,
    input logic due_d,
    input logic narrow,
    input logic roll_shape,
    input logic strides_match,
    input logic [4:0] src,
    input logic [4:0] dst,
    input logic [2:0] last_word,
    input logic rows_fit,
    input logic request_next,
    input logic [2:0] word_idx,
    input logic [4:0] src_row,
    input logic [4:0] dst_row
);
  // Two FP lanes at VLEN 512 need at least four beats even for FP64.
  localparam bit LongRowsOnly = LANES == 2 && RollBits == 4;
  logic past = 1'b0;
  always_ff @(posedge i_clk) past <= 1'b1;
  logic [RollBits-1:0] due_pair;
  logic position_next;
  assign due_pair = (last_pair_q == '0) ? '0 : (last_pair_q - 1'b1);
  assign position_next = roll_d && stream_next && group_d < last_group_q && pair_d == due_pair;
  always_ff @(posedge i_clk) begin
    if (past) begin
      p_retry :
      assert (roll_retry_q == $past(
          !i_rst && !accept_instruction && !address && (roll_retry_q || roll_cancel)
      ));
      if ($past(!i_rst && roll_retry_q && address)) begin
        p_restart :
        assert (roll_q && !pair_q && tag_valid && word_idx == group_q && group_q == $past(
            group_q
        ) + 3'd1);
      end
    end
  end
  if (LANES == 4) begin : gen_narrow_read_ahead
    // A narrow BF16 group takes a whole source row and half a destination
    // row. Check both registered addresses independently of the response.
    always_ff @(posedge i_clk) begin
      if (past && $past(past && !i_rst && narrow && roll_q && request_next)) begin
        p_narrow_source : assert (src_row == $past(src_row) + 5'd1);
        p_narrow_dest : assert (dst_row == $past(dst_row) + 5'($past(word_idx[0])));
      end
    end
    always_comb begin
      if (past && narrow && pre_q) begin
        p_narrow_decode : assert (roll_shape);
        p_narrow_fit :
        assert (rows_fit == (6'(src) + 6'(last_word) < 32 && 6'(dst) + 6'(last_word[2:1]) < 32));
      end
      c_narrow : cover (past && !i_rst && narrow && roll_q && roll_cross && word_idx == 2);
    end
  end else begin : gen_two_lanes
    // With two lanes even the widest group has at least two beats.
    // General read-ahead never takes a narrowing conversion.
    always_comb begin
      if (past) begin
        // ADDRESS can restart the same group shape after a cancelled read.
        p_two_lane_pairs : assert (!(roll_q || roll_retry_q) || last_pair_q != '0);
        p_no_narrow_roll : assert (!(narrow && (roll_q || roll_retry_q)));
      end
    end
  end
  always_comb begin
    if (!past) assume (i_rst);
    // vec_unit issues only into a ready executor.
    assume (!i_valid || o_ready);
    if (past) begin
      p_idle : assert (idle_port_q == idle);
      p_broadcast : assert (bc_port_q == broadcast);
      // Check the next port request against the actual state transition.
      // A scalar insert can leave PRE even when the grant is denied.
      p_pair_request : assert (pair_request == pair_request_ref);
      p_prepare : assert (pre_q == prepare);
      p_second : assert (pre2_q == second_read);
      p_snapshot : assert (snap_q == snapshot);
      p_extract : assert (extract_q == extract);
      p_stream : assert (issue_q == stream);
      p_roll_not_sum : assert (!((roll_q || roll_retry_q) && sum_q));
      // PRE seeds the first address. Each subsequent read must have
      // another source group even if the last response was stalled.
      if (roll_q && request_next) begin
        p_read_bound : assert (word_idx < last_group_q);
      end
      p_strides : assert (!roll_shape || strides_match);
      if (!i_rst) begin
        p_due : assert (due_d == position_next);
        c_accept_in_broadcast : cover (accept_instruction && broadcast);
        c_step : cover (due_d && stream_step && !roll_cross);
        c_hold : cover (due_d && issue_q && !stream_step);
        c_miss : cover (roll_miss);
        if (LongRowsOnly) begin
          // The response can wait through a stall. No earlier request
          // can overwrite it, so there is no short-row cancellation.
          c_first_read : cover (snapshot && request_next);
          c_long_cross : cover (roll_cross && !due_d);
          c_advance : cover (issue_q && stream_step && request_next && group_q != 0);
          c_final : cover (roll_cross && group_d == last_group_q);
        end else begin
          c_enter : cover (due_d && !issue_q);
          c_cross : cover (due_d && roll_cross);
          c_cancel : cover (roll_cancel);
          c_restart : cover (roll_q && capture && request_next && group_q != 0);
        end
      end
    end
  end
endmodule

bind vec_fp_exec vec_fp_due_formal #(
    .LANES(LANES),
    .RollBits(RollBits)
) due_position_check (
    .i_clk,
    .i_rst,
    .i_valid,
    .o_ready,
    .accept_instruction,
    .idle_port_q,
    .bc_port_q,
    .pair_request(o_rd_req_next),
    .pair_request_ref(dot_pair_d && (state_d == PRE || state_d == READ)),
    .pre_q,
    .pre2_q,
    .snap_q,
    .second_read(state == PRE2),
    .snapshot(state == SNAP),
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
    .roll_retry_q,
    .address(state == ADDRESS),
    .capture(state == CAPTURE),
    .tag_valid(addr_tag_q.valid),
    .group_q,
    .pair_q,
    .due_d,
    .narrow(sew_q == 1 && riscv_pkg::vector_bf16_narrow(insn_q)),
    .roll_shape,
    .strides_match(
        widest_d == (narrowing_d ? aw_d : dw_d) &&
        (narrowing_d || aw_d == dw_d) == (aw_d == widest_d) &&
        narrowing_d == (dw_d < widest_d) &&
        (!use_b_d || wide_d == (bw_d < widest_d))
    ),
    .src(vs2),
    .dst(vd),
    .last_word(last_group[2:0]),
    .rows_fit,
    .request_next,
    .word_idx(addr_tag_q.word_idx),
    .src_row(o_raddr[0]),
    .dst_row(o_raddr[2])
);
