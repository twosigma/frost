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

// Apply the same replacement and lookup contract to both walk-cache banks.
// A walk at or above this level must have missed this bank. The key stays
// absent until the registered write lands, which preserves unique tags.
module ptw_banks_formal #(
    parameter int unsigned Entries = 16,
    parameter int unsigned KeyBits = 18,
    parameter int unsigned Level = 1,
    localparam int unsigned IndexBits = $clog2(Entries),
    localparam int unsigned PageBits = riscv_pkg::PhysAddrBits - 12
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_discard,
    input logic lookup,
    input logic walking,
    input logic issue,
    input logic poison,
    input logic descend,
    input logic bypass,
    input logic [1:0] level,
    input logic [KeyBits-1:0] key,
    input logic [riscv_pkg::PtePpnBits-1:0] ptr,
    input logic inherited,
    input logic requesting,
    input logic [IndexBits-1:0] victim,
    input logic [Entries-1:0] valid,
    input logic [Entries-1:0] write_en,
    input logic [KeyBits-1:0] tag[Entries],
    input logic [PageBits-1:0] ppn[Entries],
    input logic [Entries-1:0] global_bits,
    input logic hit
);
  logic started = 1'b0;
  wire use_bank = lookup && !bypass && !poison && !i_discard;
  wire [Entries-1:0] selected = Entries'(descend && level == Level) << victim;
  logic [Entries-1:0] match;
  // Unique ownership for an arbitrary tag avoids a quadratic comparison
  // of all entry pairs. The tag does not constrain the walk or the table.
  (* anyseq *) logic [KeyBits-1:0] arbitrary_key;
  logic [KeyBits-1:0] watched;
  always @(posedge i_clk) if (!started) watched <= arbitrary_key;
  logic [Entries-1:0] owners;
  for (genvar e = 0; e < Entries; e++) begin : g_entry
    assign match[e]  = valid[e] && tag[e] == key;
    assign owners[e] = valid[e] && tag[e] == watched;
    always @(posedge i_clk) begin
      if (started && !$past(i_rst)) begin
        if ($past(write_en[e]))
          p_record :
          assert ({tag[e], ppn[e], global_bits[e]} == $past({key, ptr[PageBits-1:0], inherited}));
          else if (valid[e]) p_keep : assert ($stable({tag[e], ppn[e], global_bits[e]}));
        if ($past(use_bank && key == watched && match[e]))
          p_lookup :
          assert (issue && requesting && level == Level - 1 && ptr == riscv_pkg::PtePpnBits'($past(
              ppn[e]
          )) && inherited == $past(
              global_bits[e]
          ));
      end
    end
  end
  always @(posedge i_clk) begin
    started <= 1'b1;
    if (!started && Level == 1) assume (i_rst);
    if (started) begin
`ifdef PWC_SEQUENCE
      c_wrap : cover ($past(!i_rst && !i_discard && &victim && |write_en) && victim == 0);
      c_replace : cover (!i_discard && write_en[0] && valid[0] && &valid);
      c_last : cover (use_bank && match[Entries-1]);
      c_drop : cover ($past(!i_rst && i_discard && &valid) && valid == 0);
      if (Level == 2) c_both : cover (lookup && hit && bypass && !poison && !i_discard);
`endif
      p_distinct : assert ($onehot0(owners));
      p_hit : assert (hit == (|match));
      if (walking && !poison && level >= Level) p_missed : assert (!hit);
      if (|write_en) p_pending : assert (issue && level == Level - 1 && !hit);
      if ($past(i_rst)) begin
        p_reset : assert (victim == 0 && write_en == 0 && valid == 0);
      end else begin
        p_select : assert (write_en == $past(selected));
        p_pointer : assert (victim == $past(victim) + IndexBits'($past(|write_en)));
        p_valid : assert (valid == ($past(i_discard) ? '0 : $past(valid | write_en)));
        if ($past(use_bank && !hit && Level == 2))
          p_root : assert (issue && level == 2 && $stable(ptr) && !inherited);
      end
      if (lookup) p_begin : assert (level == 2 && !inherited);
      if (walking) p_level : assert (level <= 2);
    end
  end
endmodule

bind ptw ptw_banks_formal #(
    .Entries(PwcL1N),
    .KeyBits(18),
    .Level  (1)
) l1_contract (
    .i_clk,
    .i_rst,
    .i_discard,
    .lookup(state_q == PTW_PWC),
    .walking(state_q == PTW_ISSUE || state_q == PTW_WAIT || state_q == PTW_DECODE),
    .issue(state_q == PTW_ISSUE),
    .poison(discard_q),
    .descend(pwc_descend),
    .bypass(1'b0),
    .level(level_q),
    .key(vpn_q[26:9]),
    .ptr(ptr_ppn_q),
    .inherited(g_acc_q),
    .requesting(o_line_req_valid),
    .victim(pwc_l1_repl_q),
    .valid(pwc_l1_valid_q),
    .write_en(pwc_l1_sel_q),
    .tag(pwc_l1_tag_q),
    .ppn(pwc_l1_ppn_q),
    .global_bits(pwc_l1_g_q),
    .hit(pwc_l1_hit)
);

bind ptw ptw_banks_formal #(
    .Entries(PwcRootN),
    .KeyBits(9),
    .Level  (2)
) root_contract (
    .i_clk,
    .i_rst,
    .i_discard,
    .lookup(state_q == PTW_PWC),
    .walking(state_q == PTW_ISSUE || state_q == PTW_WAIT || state_q == PTW_DECODE),
    .issue(state_q == PTW_ISSUE),
    .poison(discard_q),
    .descend(pwc_descend),
    .bypass(pwc_l1_hit),
    .level(level_q),
    .key(vpn_q[26:18]),
    .ptr(ptr_ppn_q),
    .inherited(g_acc_q),
    .requesting(o_line_req_valid),
    .victim(pwc_root_repl_q),
    .valid(pwc_root_valid_q),
    .write_en(pwc_root_sel_q),
    .tag(pwc_root_tag_q),
    .ppn(pwc_root_ppn_q),
    .global_bits(pwc_root_g_q),
    .hit(pwc_root_hit)
);
