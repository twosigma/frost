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
// The real lane has the timing that bf16_lane_stub gives it: it accepts a BF16
// conversion or a multiply-add on single-precision operands in every clock, in
// any mix, and returns each one nine clocks later unless a reset intervenes.
module bf16_lane_timing (
    input logic clk,
    rst,
    launch,
    mac,
    input logic [3:0] op,
    input logic [1:0] aw,
    bw,
    dw,
    input logic [2:0] rm,
    input logic is_signed,
    neg_prod,
    neg_add,
    input logic [63:0] a,
    b,
    c
);
  logic past_valid = 0;
  logic [8:0] launched_q;
  logic ready, ready_next, valid;
  logic [4:0] latency;
  vec_fp_lane #(
      .EXECUTOR_ONLY(1'b1)
  ) dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_valid(launch),
      .i_kind(mac ? 3'd0 : 3'd7),
      .i_op(op),
      .i_aw(mac ? 2'd2 : aw),
      .i_bw(mac ? 2'd2 : bw),
      .i_dw(mac ? 2'd2 : dw),
      .i_rm(rm),
      .i_signed(is_signed),
      .i_neg_prod(neg_prod),
      .i_neg_add(neg_add),
      .i_a(a),
      .i_b(b),
      .i_c(c),
      .o_ready(ready),
      .o_ready_next(ready_next),
      .o_valid(valid),
      .o_latency(latency)
  );
  always_ff @(posedge clk) begin
    past_valid <= 1;
    if (!past_valid) assume (rst);
    launched_q <= rst ? '0 : {launched_q[7:0], launch};
    if (past_valid) begin
      p_ready : assert (ready && ready_next && latency == 9);
      p_returns : assert (valid == launched_q[8]);
      c_every_clock : cover (&launched_q && valid);
      c_mixed : cover (&launched_q && $past(mac && ready) && !rst && launch && ready && !mac);
    end
  end
endmodule
