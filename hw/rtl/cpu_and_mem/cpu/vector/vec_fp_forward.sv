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

// Rounded single-register FP32/64 beats, retained until their owner is reused.
// The consumer registers o_data before launch. A return can feed that register
// directly; an earlier beat is read from storage. Reset discards validity only.
module vec_fp_forward #(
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
    output logic o_ready,
    output logic [LANES-1:0][63:0] o_data
);
  logic [Beats-1:0] valid_q[2];
  logic [LANES-1:0][63:0] data_q[2][Beats];
  // The bypass selects an entire beat. Check availability separately
  // for each owner so a sum can reserve its write as the beat returns.
  wire same_beat = i_return_beat == i_read_beat;
  wire returning = i_return && i_return_id == i_read_id && same_beat;
  (* keep = "true" *) logic [1:0] ready;
  for (genvar k = 0; k < 2; k++) begin : gen_ready
    assign ready[k] = valid_q[k][i_read_beat] || (i_return && i_return_id == 1'(k) && same_beat);
  end
  assign o_ready = ready[i_read_id];
  assign o_data  = returning ? i_data : data_q[i_read_id][i_read_beat];
  always_ff @(posedge i_clk) begin
    for (int k = 0; k < 2; k++) begin
      if (i_rst || (i_allocate && i_allocate_id == 1'(k))) valid_q[k] <= '0;
      else if (i_return && i_return_id == 1'(k)) valid_q[k][i_return_beat] <= 1'b1;
    end
    if (i_return) data_q[i_return_id][i_return_beat] <= i_data;
  end
`ifndef SYNTHESIS
  // Checks start at the first reset: the inputs are arbitrary before it in
  // random-start simulation.
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (sim_reset_seen_q && !i_rst) begin
      if (i_return) begin
        assert (int'(i_return_beat) < Beats);
        assert (!(i_allocate && i_allocate_id == i_return_id));
      end
      assert (int'(i_read_beat) < Beats);
      // The owner and beat can be unknown before the first FP issue.
      // Only compare indexed reads when both selectors are defined.
      if ((^{i_read_id, i_read_beat}) !== 1'bx)
        p_return_ready : assert (o_ready == (returning || valid_q[i_read_id][i_read_beat]));
    end
  end
`endif
endmodule
