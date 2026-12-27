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

// Check each complete valid vector, including the sets that the current
// compare must leave alone. Decode the RAM response independently of the
// kill signals and follow the command that started the scan.
module l2tlb_filter_formal #(
    parameter int unsigned Sets = 512,
    parameter int unsigned Ways = 4,
    parameter int unsigned Entries = 32,
    parameter int unsigned Width = 1,
    localparam int unsigned Bits = $clog2(Sets),
    localparam int unsigned Asid = riscv_pkg::AsidBits,
    localparam int unsigned Vpn = riscv_pkg::Sv39VpnBits,
    localparam int unsigned Field = riscv_pkg::Sv39VpnFieldBits
) (
    input logic i_clk,
    input logic i_rst,
    input riscv_pkg::tlb_flush_t i_flush,
    input riscv_pkg::tlb_flush_t command,
    input logic reading,
    input logic comparing,
    input logic scan,
    input logic speculative,
    input logic [Bits-1:0] index,
    input logic [Bits-1:0] rd_addr,
    input logic [Ways-1:0][Sets-1:0] valid,
    input logic [Width-1:0] data[Ways],
    input logic [Entries-1:0] sp_valid,
    input logic [Entries-1:0] sp_global,
    input logic [Entries-1:0] sp_giga,
    input logic [Asid-1:0] sp_asid[Entries],
    input logic [2*Field-1:0] sp_tag[Entries]
);
  logic started = 1'b0;
  logic en_q;
  wire busy = reading || comparing;
  wire start = i_flush.en && !en_q;
  wire clear = start && (busy || !(i_flush.use_va || i_flush.use_asid));

  logic [Ways-1:0][Sets-1:0] survivors;
  for (genvar w = 0; w < Ways; w++) begin : g_way
    wire global_bit = data[w][Width-1];
    wire [Asid-1:0] asid = data[w][Width-2-:Asid];
    wire [Vpn-Bits-1:0] tag = data[w][Width-2-Asid-:(Vpn-Bits)];
    wire same_asid = !command.use_asid || (!global_bit && asid == command.asid);
    wire same_page = !command.use_va || {tag, index} == command.vpn;
    assign survivors[w] = valid[w] & ~(Sets'(comparing && same_asid && same_page) << index);
  end

  logic [Entries-1:0] sp_survivors;
  for (genvar e = 0; e < Entries; e++) begin : g_superpage
    wire same_asid = !command.use_asid || (!sp_global[e] && sp_asid[e] == command.asid);
    wire same_giga = sp_tag[e][2*Field-1:Field] == command.vpn[Vpn-1:2*Field];
    wire same_mega = sp_tag[e][Field-1:0] == command.vpn[2*Field-1:Field];
    wire region = !command.use_va || (same_giga && (sp_giga[e] || same_mega));
    assign sp_survivors[e] = sp_valid[e] && !(reading && same_asid && region);
  end

  always @(posedge i_clk) begin
    started <= 1'b1;
    en_q <= !i_rst && i_flush.en;
    if (!started) assume (i_rst);
    if (started) begin
      if (busy) begin
        p_spec : assert (!speculative);
        p_command :
        assert (command.en && scan == !command.use_va &&
                            (scan ? command.use_asid : index == command.vpn[Bits-1:0]));
        if (comparing) p_address : assert (index == $past(rd_addr));
      end
      if ($past(i_rst || clear)) begin
        p_clear : assert (!busy && valid == '0 && sp_valid == '0);
      end else if ($past(busy || start)) begin
        p_ways : assert (valid == $past(survivors));
        p_superpages : assert (sp_valid == $past(sp_survivors));
        if ($past(start)) p_capture : assert (reading && command == $past(i_flush));
        if ($past(busy) && busy) p_keep_command : assert ($stable(command));
      end
    end
  end
endmodule

bind l2tlb l2tlb_filter_formal #(
    .Sets(SETS),
    .Ways(WAYS),
    .Entries(SP_ENTRIES),
    .Width(EntryBits)
) filters (
    .i_clk,
    .i_rst,
    .i_flush,
    .command(fl_q),
    .reading(state_q == S_FL_RD),
    .comparing(state_q == S_FL_CMP),
    .scan(fl_scan_q),
    .speculative(spec_valid_q),
    .index(set_q),
    .rd_addr,
    .valid(valid_q),
    .data(rd_q),
    .sp_valid(sp_valid_q),
    .sp_global(sp_g_q),
    .sp_giga(sp_giga_q),
    .sp_asid(sp_asid_q),
    .sp_tag(sp_tag_q)
);
