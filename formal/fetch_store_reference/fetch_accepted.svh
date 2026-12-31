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
if (SplitBanks) begin : gen_adjacent
  // The page offsets of adjacent words wrap together. At a line
  // crossing only the parity bit is needed, even on a new page.
  always @(posedge i_clk) begin
    if (&i_pa0[OffsetBits-1:2]) a_adjacent : assume (i_pa1[OffsetBits] != i_pa0[OffsetBits]);
  end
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
// Model the transaction externally. A sent command owes one response.
// The stage takes the ID from that response and holds the engine for
// exactly one more edge. The other engine may return on the drain edge.
wire [LineAddrBits-1:0] offered = o_line_req_addr >> OffsetBits;
wire [1:0] accept = (o_line_req_valid && i_line_req_ready) ? (2'b01 << o_line_req_id[0]) : 0;
wire bus_slot = i_line_resp_id[0];
wire [1:0] returned = i_line_resp_valid ? (2'b01 << bus_slot) : 0;
logic [1:0] owed, dropped;
logic [1:0][LineAddrBits-1:0] accepted_line;
logic queued, saved_slot, saved_error, saved_drop, saved_owner;
logic [LineAddrBits-1:0] saved_line;
logic [LineBits-1:0] saved_data;
logic [LineSbBits-1:0] saved_sb;
wire [1:0] draining = queued ? (2'b01 << saved_slot) : 0;
wire [LineAddrBits-1:0] incoming = accepted_line[bus_slot];
wire owned_at_return = ask_load ?
    i_pa_valid && incoming == load_cand_line[incoming[0]] :
    ask_pa_valid_q && incoming == cand_line_q[incoming[0]];
wire keep_owner = saved_owner && !retarget_now &&
    (!ask_load || !i_pa_valid || saved_line == load_cand_line[saved_line[0]]);
wire write_line = queued && !saved_drop && !saved_error;
wire write_fault = queued && !saved_drop && saved_error && keep_owner && !i_rst && !i_invalidate;
wire [LineAddrBits-1:0] live_line = fill_line_q[bus_slot];
wire take = i_line_resp_valid && fill_busy_q[bus_slot] && fill_sent_q[bus_slot] &&
    !fill_discard_q[bus_slot] && !(ENABLE_RESPONSE_ERRORS && i_line_resp_error);
wire [LineAddrBits-1:0] install_line = RegisterReturn ? saved_line : live_line;
wire install = (RegisterReturn ? write_line : take) && install_line[DirectIndexBits-1:0] == row;
logic written = 0;
logic [LineAddrBits-1:0] ref_line;
always_ff @(posedge i_clk) begin
  if (i_rst || invalidate) ref_valid <= 0;
  else if (install) begin
    written <= 1;
    ref_valid <= 1;
    ref_line <= install_line;
    ref_data <= RegisterReturn ? saved_data : i_line_resp_rdata;
    ref_sb <= RegisterReturn ? saved_sb : expected;
  end
end

if (RegisterReturn) begin : gen_return_ref
  for (genvar p = 0; p < 2; p++) begin : gen_accepted
    always_ff @(posedge i_clk) begin
      if (accept[p]) accepted_line[p] <= offered;
      if (i_rst || draining[p]) dropped[p] <= 0;
      else if (i_invalidate && fill_busy_q[p]) dropped[p] <= 1;
      if (started && owed[p]) assert (fill_busy_q[p] && fill_line_q[p] == accepted_line[p]);
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      owed   <= 0;
      queued <= 0;
    end else begin
      // No response without a prior unmatched command. No restriction
      // on ordering between the two outstanding IDs or on stall length.
      if (i_line_resp_valid) a_owned : assume (owed[bus_slot]);
      owed   <= (owed & ~returned) | accept;
      queued <= i_line_resp_valid;
    end
    saved_slot <= bus_slot;
    saved_error <= i_line_resp_error;
    saved_line <= incoming;
    saved_drop <= dropped[bus_slot] || i_invalidate;
    saved_owner <= owned_at_return;
    saved_data <= i_line_resp_rdata;
    saved_sb <= expected;

    if (started) begin
      p_credits : assert (fill_sent_q == (owed | draining) && !(|(owed & draining)));
      p_no_reuse : assert (!(|((owed | draining) & accept)));
      p_epoch : assert (dropped == fill_discard_q);
      p_reply : assert (resp_valid == queued && resp_for_slot == draining);
      if (queued) begin
        p_lock :
        assert (fill_busy_q[saved_slot] && fill_line_q[saved_slot] == saved_line &&
                         dropped[saved_slot] == saved_drop &&
                         (!SplitBanks || saved_line[0] == saved_slot));
        p_packet :
        assert ({resp_slot, resp_error, resp_line, resp_discard,
                 resp_data, fill_sideband, resp_owned} ==
                {saved_slot, saved_error, saved_line, saved_drop,
                 saved_data, saved_sb, keep_owner});
      end
      p_fill : assert (direct_fill == write_line);
      p_error : assert (direct_err_slot_we == (write_fault ? (2'b01 << saved_line[0]) : 0));
      if ($past(write_fault))
        p_fault_tag :
        assert (slot_valid_q[$past(
            saved_line[0]
        )] && slot_error_q[$past(
            saved_line[0]
        )] && slot_line_q[$past(
            saved_line[0]
        )] == $past(
            saved_line
        ));
    end
    // This state survives reset. Its invariant holds even in the first
    // induction frame, independently of the resettable validity check.
    if (written) p_written : assert (row_ok == '1 && vs_line_q[row] == ref_line);
    c_forward :
    cover (started && !i_rst && !i_invalidate && write_line && !saved_slot &&
           i_line_resp_valid && bus_slot && !i_line_resp_error && !dropped[1]);
    c_reverse :
    cover (started && !i_rst && !i_invalidate && write_line && saved_slot &&
           i_line_resp_valid && !bus_slot && !i_line_resp_error && !dropped[0]);
    c_cancel_both :
    cover (started && !i_rst && i_invalidate && write_line &&
           i_line_resp_valid && !i_line_resp_error && !dropped[bus_slot]);
    c_kill : cover (started && write_line && i_invalidate && !i_rst);
    c_drop : cover (started && queued && saved_drop && !i_invalidate && !i_rst);
    c_reset : cover (started && write_line && i_rst);
    c_error : cover (started && write_fault);
  end
end
for (genvar w = 0; w < WordsPerLine; w++) begin : gen_store
  wire [DirectIndexBits-1:0] rd = w == 0 && word0_pos[0] ? direct_idx1 : direct_idx0;
  wire [31:0] data = direct_word(int'(w), row);
  wire [SbWidth-1:0] sb = direct_sideband(int'(w), row);
  assign expected[w*SbWidth+:SbWidth] = riscv_pkg::imem_make_sideband(i_line_resp_rdata[w*32+:32]);
  assign row_ok[w] = {sb, data} == {ref_sb[w*SbWidth+:SbWidth], ref_data[w*32+:32]};
  assign read_ok[w] = rd != row ||
      {direct_bank_sb[w*SbWidth+:SbWidth], direct_bank_data[w*32+:32]} == {sb, data};
end
// The common tag and every word must use the same accepted transaction.
// The local row addresses are locked through the write, including when
// the other engine returns on this edge. Reset masks the RAM ports.
wire publish = (RegisterReturn ? write_line : take) && !i_invalidate;
always @(posedge i_clk) begin
  if (started) begin
    p_write_select :
    assert (direct_install == {SlotGroups{publish}} &&
            (!SplitBanks ||
             (half_install[0] == {WordsPerLine{publish && !saved_slot}} &&
              half_install[1] == {WordsPerLine{publish && saved_slot}})));
    p_fill_copies :
    assert (&copies_ok && (!SplitBanks ||
      (!cand_line_q[0][0] && cand_line_q[1][0] &&
       (!fill_busy_q[0] || !fill_line_q[0][0]) && (!fill_busy_q[1] || fill_line_q[1][0]))));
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
