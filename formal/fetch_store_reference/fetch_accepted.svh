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
// Choose any word in any row. Every stored bit is covered, without
// having to compare all banks together. The choice never controls the provider.
logic started = 0;
always @(posedge i_clk) begin
  started <= 1;
  if (!started) a_reset : assume (i_rst);
end
if (SplitBanks) begin : gen_adjacent
  // The page offsets of adjacent words wrap together. At a line
  // crossing only the parity bit is needed, even on a new page.
  always @(posedge i_clk) begin
    if (&i_pa0[OffsetBits-1:2]) a_adjacent : assume (i_pa1[OffsetBits] != i_pa0[OffsetBits]);
  end
end
wire [1:0] copies_ok;
wire row_ok, read_ok;
for (genvar p = 0; p < 2; p++) begin : gen_copies
  assign copies_ok[p] = grp_busy_q[p] == {SlotGroups{fill_busy_q[p]}} &&
      grp_discard_q[p] == {SlotGroups{fill_discard_q[p]}};
end
// The reference pair can only come from a successful fill on this row.
// Its validity starts clear, independently of all unreset payload.
(* anyconst *) logic [DirectIndexBits+WordSelBits-1:0] location;
wire [DirectIndexBits-1:0] row = location[DirectIndexBits-1:0];
wire [WordSelBits-1:0] word_number = location[DirectIndexBits+:WordSelBits];
logic ref_valid;
logic [31:0] ref_data;
logic [SbWidth-1:0] ref_sb;
wire [31:0] raw_word = i_line_resp_rdata[word_number*32+:32];
wire [SbWidth-1:0] expected = riscv_pkg::imem_make_sideband(raw_word);
always_ff @(posedge i_clk) begin
  if (i_rst || invalidate) ref_valid <= 0;
  else if (direct_fill && fill_line_q[resp_slot][DirectIndexBits-1:0] == row) begin
    ref_valid <= 1;
    ref_data <= raw_word;
    ref_sb <= expected;
  end
end
// The payload word and the line row are both arbitrary constants. Match
// one complete data/sideband pair and its independently selected read.
wire [DirectIndexBits-1:0] rd = word_number == 0 && word0_pos[0] ? direct_idx1 : direct_idx0;
wire [31:0] data = direct_word(int'(word_number), row);
wire [SbWidth-1:0] sb = direct_sideband(int'(word_number), row);
assign row_ok = {sb, data} == {ref_sb, ref_data};
assign read_ok = rd != row ||
    {direct_bank_sb[word_number*SbWidth+:SbWidth],
     direct_bank_data[word_number*32+:32]} == {sb, data};
// The parent uses a single port selected by the response ID. Check
// every word enable even for rows that are not currently valid.
wire publish = direct_fill && !i_invalidate;
always @(posedge i_clk) begin
  if (started) begin
    p_write_select :
    assert (direct_install == {SlotGroups{publish}} &&
            (!SplitBanks ||
             (half_install[0] == {WordsPerLine{publish && !resp_slot}} &&
              half_install[1] == {WordsPerLine{publish && resp_slot}})));
    p_fill_copies :
    assert (&copies_ok && (!SplitBanks ||
      (!cand_line_q[0][0] && cand_line_q[1][0] &&
       (!fill_busy_q[0] || !fill_line_q[0][0]) && (!fill_busy_q[1] || fill_line_q[1][0]))));
    p_row : assert (vs_valid_q[row] == ref_valid && (!ref_valid || row_ok));
    p_read : assert (read_ok);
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
