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

// Count the reset edge as cycle zero. The driver below uses no assumed
// issue, tag, timing or credit contracts.
logic [5:0] step = 0;
always_ff @(posedge i_clk) begin
  step <= step + 1'b1;
  if (i_rst_n) begin
    c_reuse_start : cover (step == 1 && start);
    c_reuse_full : cover (step == 18 && f_occupancy == 16 && o_pipe_busy);
    c_reuse_div : cover (step == 20 && d_done && o_pipe_busy);
    c_reuse_wrap : cover (step == 25 && fifo_count == 16 && fifo_rd_ptr == fifo_wr_ptr);
    c_reuse_issue : cover (step == 30 && pipe_in && fifo_pop && fifo_head_flushed);
    c_reuse_send : cover (step == 44 && o_pipe_complete.valid && i_pipe_accepted);
    if (step >= 18 && step <= 26) p_busy : assert (o_pipe_busy);
    if (step == 27) p_free : assert (!o_pipe_busy);
    p_single_done : assert (o_fu_complete.valid == (step == 20));
    if (step == 20)
      p_div :
      assert (d_done && o_fu_complete.tag == 0 &&
          o_fu_complete.value == 64'h4002aaaaaaaaaaab && o_fu_complete.fp_flags == 5'b00001);
    if (step == 25)
      p_full_wrap :
      assert (fifo_count == 16 && fifo_rd_ptr == fifo_wr_ptr && o_pipe_complete.valid && !fifo_pop);
    if (step >= 26 && step <= 41)
      p_drain : assert (fifo_head_flushed && fifo_pop && !o_pipe_complete.valid);
    if (step == 36) p_wake : assert (o_fwd_wake_valid && o_fwd_wake_tag == 2);
    if (step == 37) p_value : assert (fifo_push && o_fwd_value == 64'h4014000000000000);
    if (step >= 42 && step <= 44)
      p_replacement :
      assert (o_pipe_complete.valid && o_pipe_complete.tag == 2 &&
          o_pipe_complete.value == 64'h4014000000000000 && o_pipe_complete.fp_flags == 0 &&
          fifo_pop == (step == 44));
    if (step == 45) p_empty : assert (fifo_count == 0 && !o_pipe_complete.valid);
    if (trk_valid[6]) p_data_alignment : assert (pipe_valid_unused);
  end
end
