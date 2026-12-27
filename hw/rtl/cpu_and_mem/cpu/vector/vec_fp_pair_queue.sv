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
// with a packed dot. Each 64-bit bank of a small LUT RAM stores one 64-bit
// slice of each register. At LANES=2 (or 2-lane beats such as vfcvt.f.x.v when
// i_beat_wide is low), beats enter one bank at a time. At LANES=4 with
// i_beat_wide high, each beat writes two adjacent banks. A write to the
// final bank completes a register. Complete registers leave whole and in order, one on each granted
// clock. One instruction writes at most four registers and the next cannot
// start before they have left, so the queue cannot overflow and applies no
// back-pressure. REG_OUT=1 registers the output data and adds one clock to
// each register.
module vec_fp_pair_queue #(
    parameter bit REG_OUT = 1'b0,
    parameter int unsigned LANES = 2,
    parameter int unsigned VLEN = 256,
    localparam int unsigned Banks = VLEN / 64,
    localparam int unsigned BankBits = $clog2(Banks)
) (
    input  logic                i_clk,
    input  logic                i_rst,
    // A sharing instruction is accepted. The queue is empty on that edge.
    input  logic                i_clear,
    input  logic                i_beat,
    input  logic [         1:0] i_beat_reg,
    input  logic [BankBits-1:0] i_beat_bank,
    input  logic [32*LANES-1:0] i_beat_data,
    // Port 0 is free. o_pop marks the clock that writes the register.
    input  logic                i_grant,
    output logic                o_valid,
    output logic [    VLEN-1:0] o_data,
    output logic                o_pop,
    // High for 4-lane (128-bit) beats when LANES == 4; low for 2-lane (64-bit)
    // beats.
    input  logic                i_beat_wide = 1'b0
);
  localparam bit FourLanes = (LANES == 4);
  logic wide_beat;
  assign wide_beat = FourLanes && i_beat_wide;

  // Registers completed and registers released.
  logic [2:0] done_q, head_q;
  logic [VLEN-1:0] ram_data;
  for (genvar b = 0; b < Banks; b++) begin : g_bank
    (* ram_style = "distributed" *) logic [63:0] mem[4];
    logic write_bank;
    logic [63:0] bank_data;
    if (FourLanes && (b % 2 == 1)) begin : g_odd_wide
      assign write_bank = i_beat &&
          (wide_beat ? (i_beat_bank == BankBits'(b - 1)) : (i_beat_bank == BankBits'(b)));
      assign bank_data = wide_beat ? i_beat_data[127:64] : i_beat_data[63:0];
    end else begin : g_plain
      assign write_bank = i_beat && (i_beat_bank == BankBits'(b));
      assign bank_data  = i_beat_data[63:0];
    end
    always_ff @(posedge i_clk) begin
      if (write_bank) mem[i_beat_reg] <= bank_data;
    end
    assign ram_data[64*b+:64] = mem[head_q[1:0]];
  end

  logic beat_completes;
  assign beat_completes = i_beat && (&i_beat_bank[BankBits-1:1]) && (wide_beat != i_beat_bank[0]);
  logic [2:0] done_d;
  always_comb begin
    done_d = done_q;
    if (beat_completes) done_d = done_q + 3'd1;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst || i_clear) done_q <= '0;
    else done_q <= done_d;
  end

  assign o_pop = o_valid && i_grant;
  if (REG_OUT) begin : g_registered
    logic out_valid_q, load;
    logic [VLEN-1:0] out_q;
    assign load = (head_q != done_q) && (!out_valid_q || o_pop);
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
    // A completion can replace the last pop. Only the next counters
    // determine availability. No exit from PRE is assumed. A scalar
    // insert can skip PRE2 without affecting this comparison.
    logic [2:0] head_d;
    always_comb begin
      head_d = head_q;
      if (o_pop) head_d = head_q + 3'd1;
    end
    always_ff @(posedge i_clk) begin
      if (i_rst || i_clear) begin
        head_q  <= '0;
        o_valid <= 1'b0;
      end else begin
        head_q  <= head_d;
        o_valid <= head_d != done_d;
      end
    end
    assign o_data = ram_data;
  end

`ifndef SYNTHESIS
  initial assert (LANES == 2 || LANES == 4);
  logic sim_reset_seen_q;
  initial sim_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (sim_reset_seen_q && !i_rst) begin
      if (!REG_OUT) p_direct_valid : assert (o_valid == (head_q != done_q));
      p_queue_range : assert (done_q <= 3'd4 && head_q <= done_q);
      if (i_beat) p_beat_order : assert (!i_clear && done_q < 3'd4 && i_beat_reg == done_q[1:0]);
      if (i_beat) p_beat_wide : assert (!i_beat_wide || (LANES == 4 && i_beat_bank[0] == 1'b0));
      if (i_clear) p_clear_empty : assert (head_q == done_q && !o_valid);
    end
  end
`endif
endmodule
