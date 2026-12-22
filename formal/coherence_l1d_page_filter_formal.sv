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

// Drives the L1D probe page filter as coherence_array drives it: reset, the
// reset walk over every set from zero, then arbitrary one-way tag writes, with
// arbitrary live entries and queries. Four sets of two ways and four buckets
// of 2-bit counts: one bucket can hold more tags than its count can hold, so
// saturation is reachable, and every bucket holds four pages.
module coherence_l1d_page_filter_formal (
    input logic i_clk
);
  localparam int unsigned AddrWidth = 16;
  localparam int unsigned Sets = 4;
  localparam int unsigned Ways = 2;
  localparam int unsigned Entries = 2;
  localparam int unsigned SetBits = $clog2(Sets);
  (* anyseq *) logic tag_write, tag_valid;
  (* anyseq *) logic [0:0] tag_way;
  (* anyseq *) logic [AddrWidth-1:0] tag_addr, query_addr;
  (* anyseq *) logic [Entries-1:0] live;
  (* anyseq *) logic [Entries-1:0][AddrWidth-13:0] live_page;
  logic [2:0] cycle_q = '0;
  logic walking_q = 1'b1;
  logic [SetBits-1:0] set_q = '0;
  wire rst = cycle_q == '0;
  always_ff @(posedge i_clk) begin
    if (cycle_q != '1) cycle_q <= cycle_q + 1'b1;
    if (rst) begin
      walking_q <= 1'b1;
      set_q <= '0;
    end else if (walking_q) begin
      set_q <= set_q + 1'b1;
      if (set_q == SetBits'(Sets - 1)) walking_q <= 1'b0;
    end
  end
  // The array writes tags only outside reset and the walk.
  always_comb assume (!(tag_write && (rst || walking_q)));
  coherence_l1d_page_filter #(
      .ADDR_WIDTH(AddrWidth),
      .SETS(Sets),
      .WAYS(Ways),
      .OFFSET_BITS(5),
      .BUCKET_BITS(2),
      .COUNT_BITS(2),
      .ENTRIES(Entries),
      .SIM_FAST_INIT(0)
  ) filter (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_init(walking_q),
      .i_init_bulk(1'b0),
      .i_init_set(set_q),
      .i_tag_write(tag_write),
      .i_tag_way(tag_way),
      .i_tag_addr(tag_addr),
      .i_tag_valid(tag_valid),
      .i_live(live),
      .i_live_page(live_page),
      .i_query_addr(query_addr),
      .o_query_clear(),
      .o_ready()
  );
endmodule
