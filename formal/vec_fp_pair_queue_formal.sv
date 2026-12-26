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

// Deferred FP register writes. Sixteen beats arrive in element order with
// arbitrary gaps, and arbitrary clocks are granted. One arbitrary beat is
// followed from its bank to the register that leaves the queue.
module vec_fp_pair_queue_formal #(
    parameter bit REG_OUT = 1'b0,
    parameter int unsigned LANES = 2
) (
    input logic i_clk,
    input logic i_reset,
    input logic i_clear_raw,
    input logic i_beat_raw,
    input logic i_wide_raw,
    input logic i_grant,
    input logic [32*LANES-1:0] i_data,
    input logic [3:0] i_watch
);
  logic past = 1'b0;
  wire rst = !past || i_reset;
  // 64-bit banks delivered and registers written since the last clear.
  logic [4:0] beats_q;
  logic [2:0] pops_q;
  logic [3:0] watch_q;
  logic [63:0] want_q;
  logic complete_d1_q, wide_q;
  wire [2:0] complete = beats_q[4:2];
  wire clear = !rst && i_clear_raw && beats_q[1:0] == 0 && pops_q == complete;
  wire beat = !rst && !clear && i_beat_raw && beats_q < 5'd16;
  wire wide = (LANES == 4) && wide_q;
  wire [1:0] last_bank = wide ? 2'd2 : 2'd3;
  logic valid, pop;
  logic [255:0] data;
  vec_fp_pair_queue #(
      .REG_OUT(REG_OUT),
      .LANES  (LANES)
  ) dut (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_clear(clear),
      .i_beat(beat),
      .i_beat_reg(beats_q[3:2]),
      .i_beat_bank(beats_q[1:0]),
      .i_beat_data(i_data),
      .i_grant(i_grant),
      .o_valid(valid),
      .o_data(data),
      .o_pop(pop),
      .i_beat_wide(wide)
  );
  logic [63:0] stored;
  always_comb begin
    case (watch_q[1:0])
      2'd0: stored = dut.g_bank[0].mem[watch_q[3:2]];
      2'd1: stored = dut.g_bank[1].mem[watch_q[3:2]];
      2'd2: stored = dut.g_bank[2].mem[watch_q[3:2]];
      default: stored = dut.g_bank[3].mem[watch_q[3:2]];
    endcase
  end
  wire watched_stored = beats_q > 5'(watch_q);
  always_ff @(posedge i_clk) begin
    past <= 1'b1;
    if (rst) watch_q <= i_watch;
    if (rst || clear) begin
      beats_q <= '0;
      pops_q <= '0;
      complete_d1_q <= 1'b0;
      wide_q <= (LANES == 4) ? i_wide_raw : 1'b0;
    end else begin
      if (beat) beats_q <= beats_q + (wide ? 5'd2 : 5'd1);
      if (pop) pops_q <= pops_q + 3'd1;
      complete_d1_q <= pops_q + 3'(pop) < complete;
    end
    if (LANES == 4) begin
      if (beat && (wide ? (beats_q[3:1] == watch_q[3:1]) : (beats_q[3:0] == watch_q)))
        want_q <= (wide && watch_q[0]) ? i_data[32*LANES-1:32*LANES-64] : i_data[63:0];
    end else begin
      if (beat && beats_q[3:0] == watch_q) want_q <= i_data[63:0];
    end
    if (past) begin
      p_range :
      assert (pops_q <= complete && complete <= 3'd4 && beats_q <= 5'd16 &&
              (!wide || beats_q[0] == 1'b0));
      p_count : assert (dut.done_q == complete);
      p_head : assert (dut.head_q == pops_q + 3'(REG_OUT && valid));
      p_stored : assert (!watched_stored || stored == want_q);
      // Only a complete register is offered, and it leaves on a grant.
      p_complete : assert (!valid || pops_q < complete);
      p_pop : assert (pop == (valid && i_grant));
      // The register appears at once, or one clock later with REG_OUT.
      p_offered : assert (valid || !(REG_OUT ? complete_d1_q : pops_q < complete));
      if (valid && pops_q[1:0] == watch_q[3:2])
        p_data : assert (data[64*watch_q[1:0]+:64] == want_q);
      c_three : cover (complete - pops_q == 3'd3);
      c_four : cover (complete - pops_q == 3'd4);
      c_same_edge : cover (pop && beat && beats_q[1:0] == last_bank);
      c_prompt : cover (pop && $past(beat && beats_q[1:0] == last_bank, REG_OUT ? 2 : 1));
      c_drained : cover (pops_q == 3'd4 && clear);
      if (LANES == 4) begin
        c_wide_drained : cover (wide && pops_q == 3'd4 && clear);
        c_narrow_drained : cover (!wide && pops_q == 3'd4 && clear);
      end
    end
  end
endmodule
