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

// Four destination registers of one FP instruction that shares write port 0
// with a packed dot. Each 64-bit beat enters its own bank of a small LUT RAM.
// Beats arrive in element order, so bank 3 completes a register. Complete
// registers leave whole and in order, one on each granted clock. One
// instruction writes at most four registers and the next cannot start before
// they have left, so the queue cannot overflow and applies no back-pressure.
// REG_OUT=1 registers the output data and adds one clock to each register.
module vec_fp_pair_queue #(
    parameter bit REG_OUT = 1'b0
) (
    input  logic         i_clk,
    input  logic         i_rst,
    // A sharing instruction is accepted. The queue is empty on that edge.
    input  logic         i_clear,
    input  logic         i_beat,
    input  logic [  1:0] i_beat_reg,
    input  logic [  1:0] i_beat_bank,
    input  logic [ 63:0] i_beat_data,
    // Port 0 is free. o_pop marks the clock that writes the register.
    input  logic         i_grant,
    output logic         o_valid,
    output logic [255:0] o_data,
    output logic         o_pop
);
  // Registers completed and registers released.
  logic [2:0] done_q, head_q;
  logic [255:0] ram_data;
  for (genvar b = 0; b < 4; b++) begin : g_bank
    (* ram_style = "distributed" *) logic [63:0] mem[4];
    always_ff @(posedge i_clk) begin
      if (i_beat && i_beat_bank == 2'(b)) mem[i_beat_reg] <= i_beat_data;
    end
    assign ram_data[64*b+:64] = mem[head_q[1:0]];
  end

  logic complete;
  assign complete = head_q != done_q;
  assign o_pop = o_valid && i_grant;
  if (REG_OUT) begin : g_registered
    logic out_valid_q, load;
    logic [255:0] out_q;
    assign load = complete && (!out_valid_q || o_pop);
    always_ff @(posedge i_clk) begin
      if (i_rst || i_clear) begin
        out_valid_q <= 1'b0;
        head_q <= '0;
      end else begin
        if (load) out_valid_q <= 1'b1;
        else if (o_pop) out_valid_q <= 1'b0;
        if (load) head_q <= head_q + 3'd1;
      end
      if (load) out_q <= ram_data;
    end
    assign o_valid = out_valid_q;
    assign o_data  = out_q;
  end else begin : g_direct
    always_ff @(posedge i_clk) begin
      if (i_rst || i_clear) head_q <= '0;
      else if (o_pop) head_q <= head_q + 3'd1;
    end
    assign o_valid = complete;
    assign o_data  = ram_data;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_clear) done_q <= '0;
    else if (i_beat && i_beat_bank == 2'd3) done_q <= done_q + 3'd1;
  end

`ifndef SYNTHESIS
  logic sim_reset_seen_q;
  initial sim_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (sim_reset_seen_q && !i_rst) begin
      p_queue_range : assert (done_q <= 3'd4 && head_q <= done_q);
      if (i_beat) p_beat_order : assert (!i_clear && done_q < 3'd4 && i_beat_reg == done_q[1:0]);
      if (i_clear) p_clear_empty : assert (head_q == done_q && !o_valid);
    end
  end
`endif
endmodule
