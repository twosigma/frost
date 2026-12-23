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

// verilog_syntax: parse-as-module-body

// Use the provider's formal include point to observe actual memories.
// Each bank reads one row. Any response can be watched by choosing its
// row on the first edge. The choice never controls the provider.
logic started = 0;
always @(posedge i_clk) begin
  started <= 1;
  if (!started) a_reset : assume (i_rst);
end
wire [1:0] copies_ok;
wire [WordsPerLine-1:0] row_ok, read_ok;
for (genvar p = 0; p < 2; p++) begin : gen_copies
  assign copies_ok[p] = grp_busy_q[p] == {SlotGroups{fill_busy_q[p]}} &&
      grp_discard_q[p] == {SlotGroups{fill_discard_q[p]}};
end
// The reference pair can only come from a successful fill on this row.
// Its validity starts clear, independently of all unreset payload.
(* anyconst *) logic [DirectIndexBits-1:0] row;
logic ref_valid;
logic [LineBits-1:0] ref_data;
logic [LineSbBits-1:0] ref_sb;
wire [LineSbBits-1:0] expected;
always_ff @(posedge i_clk) begin
  if (i_rst || invalidate) ref_valid <= 0;
  else if (direct_fill && fill_line_q[resp_slot][DirectIndexBits-1:0] == row) begin
    ref_valid <= 1;
    ref_data <= i_line_resp_rdata;
    ref_sb <= expected;
  end
end
for (genvar w = 0; w < WordsPerLine; w++) begin : gen_store
  wire [DirectIndexBits-1:0] rd = w == 0 && word0_pos[0] ? direct_idx1 : direct_idx0;
  wire [31:0] data = direct_data_q[w][row];
  wire [SbWidth-1:0] sb = direct_sb_q[w][row];
  assign expected[w*SbWidth+:SbWidth] = riscv_pkg::imem_make_sideband(i_line_resp_rdata[w*32+:32]);
  assign row_ok[w] = {sb, data} == {ref_sb[w*SbWidth+:SbWidth], ref_data[w*32+:32]};
  assign read_ok[w] = rd != row ||
      {direct_bank_sb[w*SbWidth+:SbWidth], direct_bank_data[w*32+:32]} == {sb, data};
end
always @(posedge i_clk) begin
  if (started) begin
    p_fill_copies : assert (&copies_ok);
    p_row : assert (vs_valid_q[row] == ref_valid && (!ref_valid || (&row_ok)));
    p_read : assert (&read_ok);
  end
  if (started && !i_rst) begin
    c_install : cover (direct_fill && !invalidate);
    c_hit : cover (o_instr_valid && owns_line0 && !o_served_fault0);
    c_wrap :
    cover (o_instr_valid && owns_line0 && (&ask_pa0_q[4:2]) &&
                    ask_pa1_q == {ask_pa0_q[riscv_pkg::PhysAddrBits-1:2] + 1'b1, 2'b00} &&
                    !o_served_fault0 && o_instr_word1_ready && !o_served_fault1);
  end
end
