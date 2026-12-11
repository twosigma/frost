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

// A symbolic beat observes allocation invalidation, return identity, stored
// data and direct forwarding independently of every other beat and owner.
module vec_fp_forward_formal #(
    parameter int unsigned VLEN = 256,
    parameter int unsigned LANES = 2,
    localparam int unsigned Beats = VLEN / (32 * LANES),
    localparam int unsigned BeatBits = Beats > 1 ? $clog2(Beats) : 1
) (
    input logic i_clk,
    i_rst,
    i_allocate,
    i_allocate_id,
    i_return,
    i_return_id,
    input logic [BeatBits-1:0] i_return_beat,
    input logic [LANES-1:0][63:0] i_data,
    input logic i_read_id,
    input logic [BeatBits-1:0] i_read_beat,
    input logic o_ready,
    input logic [LANES-1:0][63:0] o_data,
    input logic [Beats-1:0] valid_q[2],
    input logic [LANES-1:0][63:0] data_q[2][Beats]
);
  logic owner;
  logic [BeatBits-1:0] beat;
  logic past_valid = 1'b0;
  logic saved;
  logic [LANES-1:0][63:0] expected;
  logic observing, matching_return;
  assign observing = i_read_id == owner && i_read_beat == beat;
  assign matching_return = i_return && i_return_id == owner && i_return_beat == beat;
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) assume (i_rst);
    // These unconstrained watch selectors describe one fixed location. State
    // the stability contract explicitly for the elaborated proof frontend.
    if (past_valid) assume ($stable({owner, beat}));
    assume (int'(beat) < Beats && int'(i_read_beat) < Beats && int'(i_return_beat) < Beats);
    if (!i_rst) assume (!(i_return && i_allocate && i_return_id == i_allocate_id));
    // Keep the history relation available to induction even when the public
    // read port observes another location for arbitrarily many cycles.
    if (past_valid) begin
      p_valid_history : assert (valid_q[owner][beat] == saved);
      if (saved) begin
        p_data_history : assert (data_q[owner][beat] == expected);
      end
    end
    if (past_valid && observing) begin
      p_ready : assert (o_ready == (saved || matching_return));
      if (matching_return) begin
        p_return : assert (o_data == i_data);
      end else if (saved) begin
        p_saved : assert (o_data == expected);
      end
    end
    if (i_rst || (i_allocate && i_allocate_id == owner)) saved <= 1'b0;
    else if (matching_return) begin
      saved <= 1'b1;
      expected <= i_data;
    end
    if (past_valid && !i_rst) begin
      c_direct : cover (observing && matching_return && !saved);
      c_stored : cover (observing && saved && !i_return);
      c_other_owner : cover (observing && saved && i_return && i_return_id != owner);
      c_replace : cover (saved && i_allocate && i_allocate_id == owner);
      c_concurrent : cover (i_allocate && matching_return);
      c_reset : cover ($past(i_rst) && observing && !o_ready);
    end
  end
endmodule
bind vec_fp_forward vec_fp_forward_formal #(
    .VLEN (VLEN),
    .LANES(LANES)
) properties (.*);
