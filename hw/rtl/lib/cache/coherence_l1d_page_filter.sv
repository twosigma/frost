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

// Counting page filter for the L1D probe fast path (see the cache README,
// Probe page filter). Each bucket counts the valid L1D tags of every sector
// in the 4 KiB pages that hash to it.
//
// The counts follow the tag RAM's own write port. The array reports each tag
// write; a shadow keeps every way's validity and bucket, one block RAM per
// way. The tag write reads its set in every way; one
// registered stage then takes the replaced way's entry (forwarded when the
// previous edge wrote that way), writes the new one, increments the new
// bucket and decrements the old, all on the same edge, so the counts and the
// shadow never disagree. The two counter arrays hold increments and
// decrements modulo 2**COUNT_BITS: a bucket's count is their difference,
// which is exact modulo 2**COUNT_BITS. An increment that would make a count
// reach 2**COUNT_BITS sets the bucket's sticky saturation flag. The flags
// clear only on reset or when no tag is valid, no tag write is in flight and
// no entry is live, when every count is exactly zero.
//
// A query names an address. Its bucket is clear when its count is zero, it
// has not saturated, no registered tag write to it is in flight and no live
// in-flight entry (request endpoint, store record or write-back slot) has a
// page in it. The caller uses the result only at its own serialization point,
// in a flip-flop's input, and only in a cycle with no tag write on the port
// (the L1D answers from Idle, which updates no tag), so the port's write
// logic never reaches the answer.
module coherence_l1d_page_filter #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned SETS = 1024,
    parameter int unsigned WAYS = 4,
    parameter int unsigned OFFSET_BITS = 5,
    parameter int unsigned BUCKET_BITS = 8,
    parameter int unsigned COUNT_BITS = 8,
    parameter int unsigned ENTRIES = 1,
    // Simulation only: the array's bulk clear also clears the filter.
    parameter int unsigned SIM_FAST_INIT = 0,
    localparam int unsigned PageLow = 12,
    localparam int unsigned PageBits = ADDR_WIDTH - PageLow,
    localparam int unsigned SetBits = SETS > 1 ? $clog2(SETS) : 1,
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned Buckets = 1 << BUCKET_BITS,
    localparam int unsigned TotalBits = $clog2(SETS * WAYS + 1)
) (
    input logic i_clk,
    input logic i_rst,
    // The array's reset walk clears every way of i_init_set while i_init is
    // set; i_init_bulk clears every set at once (simulation only).
    input logic i_init,
    input logic i_init_bulk,
    input logic [SetBits-1:0] i_init_set,
    // One way's tag write outside the walk: its address and new validity.
    input logic i_tag_write,
    input logic [WayBits-1:0] i_tag_way,
    input logic [ADDR_WIDTH-1:0] i_tag_addr,
    input logic i_tag_valid,
    input logic [ENTRIES-1:0] i_live,
    input logic [ENTRIES-1:0][PageBits-1:0] i_live_page,
    input logic [ADDR_WIDTH-1:0] i_query_addr,
    output logic o_query_clear,
    output logic o_ready
);
  if (SETS < Buckets) begin : gen_invalid_buckets
    // The reset walk clears one counter per set.
    initial $fatal(1, "coherence_l1d_page_filter: SETS must be at least 2**BUCKET_BITS");
  end
  if (ADDR_WIDTH <= PageLow + 1 || OFFSET_BITS + SetBits > ADDR_WIDTH) begin : gen_invalid_addr
    initial $fatal(1, "coherence_l1d_page_filter: address too narrow");
  end

  // XOR fold of the page number: each aligned block of 2**BUCKET_BITS pages
  // takes every bucket once, though not in page order.
  function automatic logic [BUCKET_BITS-1:0] bucket_of(input logic [PageBits-1:0] page);
    logic [BUCKET_BITS-1:0] value;
    value = '0;
    for (int i = 0; i < int'(PageBits); i++) value[i%BUCKET_BITS] ^= page[i];
    bucket_of = value;
  endfunction

  // The registered tag write.
  logic ev_valid_q, ev_new_valid_q;
  logic [WayBits-1:0] ev_way_q;
  logic [SetBits-1:0] ev_set_q;
  logic [BUCKET_BITS-1:0] ev_bucket_q;
  logic ready_q;
  logic [Buckets-1:0] sat_q;
  logic [TotalBits-1:0] total_q;

  // Shadow entries {valid, bucket}: one row of WAYS entries per set, read on
  // the tag write's cycle. The last edge's write is kept for forwarding.
  localparam int unsigned EntryBits = BUCKET_BITS + 1;
  logic [WAYS-1:0][EntryBits-1:0] shadow_rdata_q;
  logic fw_valid_q;
  logic [SetBits-1:0] fw_set_q;
  logic [WayBits-1:0] fw_way_q;
  logic [EntryBits-1:0] fw_entry_q;
  logic [BUCKET_BITS:0] old_entry;
  logic old_valid;
  logic [BUCKET_BITS-1:0] old_bucket;
  // Counter arrays, read without a clock.
  logic [COUNT_BITS-1:0] inc_mem[Buckets];
  logic [COUNT_BITS-1:0] dec_mem[Buckets];
  logic inc_en, dec_en, sat_set, sat_clear;
`ifdef PAGE_FILTER_PROOF
  logic [BUCKET_BITS:0] f_shadow_flat[SETS][WAYS];
`endif
  logic [BUCKET_BITS-1:0] clear_index;

  assign old_entry = fw_valid_q && fw_set_q == ev_set_q && fw_way_q == ev_way_q ? fw_entry_q :
      shadow_rdata_q[ev_way_q];
  assign old_valid = old_entry[BUCKET_BITS];
  assign old_bucket = old_entry[BUCKET_BITS-1:0];
  assign inc_en = ev_valid_q && ev_new_valid_q;
  assign dec_en = ev_valid_q && old_valid;
  // The new count of ev_bucket_q would reach 2**COUNT_BITS.
  assign sat_set = inc_en && !(dec_en && old_bucket == ev_bucket_q) &&
      COUNT_BITS'(inc_mem[ev_bucket_q] - dec_mem[ev_bucket_q]) == '1;
  assign sat_clear = ready_q && total_q == '0 && !ev_valid_q && !(|i_live);
  assign clear_index = i_init_set[BUCKET_BITS-1:0];

  // One block RAM per way: the reset walk clears a set in every way, a tag
  // write's event writes one way. A read returns the entry as it was before
  // the same edge's write.
  // The RAM has no reset; as for the tag RAM, reset gates the walk's writes.
  wire shadow_init = i_init && !i_rst;
  logic [SetBits-1:0] shadow_waddr, shadow_raddr;
  logic [EntryBits-1:0] shadow_wentry;
  assign shadow_waddr  = shadow_init ? i_init_set : ev_set_q;
  assign shadow_raddr  = i_tag_addr[OFFSET_BITS+:SetBits];
  assign shadow_wentry = shadow_init ? '0 : {ev_new_valid_q, ev_bucket_q};
  for (genvar way = 0; way < WAYS; way++) begin : gen_shadow
    (* ram_style = "block" *) logic [EntryBits-1:0] mem[SETS];
    logic [EntryBits-1:0] rdata_q;
    wire we = shadow_init || (ev_valid_q && ev_way_q == WayBits'(way));
    always_ff @(posedge i_clk) begin
      if (we) mem[shadow_waddr] <= shadow_wentry;
      rdata_q <= mem[shadow_raddr];
`ifndef SYNTHESIS
      if (SIM_FAST_INIT != 0 && i_init_bulk && !i_rst)
        for (int set = 0; set < int'(SETS); set++) mem[set] <= '0;
`endif
    end
    assign shadow_rdata_q[way] = rdata_q;
`ifdef PAGE_FILTER_PROOF
    for (genvar set = 0; set < SETS; set++) begin : gen_f_set
      assign f_shadow_flat[set][way] = mem[set];
    end
`endif
  end
  always_ff @(posedge i_clk) begin
    fw_valid_q <= ev_valid_q && !shadow_init;
    fw_set_q   <= ev_set_q;
    fw_way_q   <= ev_way_q;
    fw_entry_q <= {ev_new_valid_q, ev_bucket_q};
  end

  always_ff @(posedge i_clk) begin
    if (i_init && !i_rst) begin
      inc_mem[clear_index] <= '0;
      dec_mem[clear_index] <= '0;
    end else begin
      if (inc_en) inc_mem[ev_bucket_q] <= inc_mem[ev_bucket_q] + 1'b1;
      if (dec_en) dec_mem[old_bucket] <= dec_mem[old_bucket] + 1'b1;
    end
`ifndef SYNTHESIS
    if (SIM_FAST_INIT != 0 && i_init_bulk && !i_rst)
      for (int index = 0; index < int'(Buckets); index++) begin
        inc_mem[index] <= '0;
        dec_mem[index] <= '0;
      end
`endif
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ev_valid_q <= 1'b0;
      ev_new_valid_q <= 1'b0;
      ev_way_q <= '0;
      ev_set_q <= '0;
      ev_bucket_q <= '0;
      ready_q <= 1'b0;
      sat_q <= '0;
      total_q <= '0;
    end else begin
      ev_valid_q <= i_tag_write && !i_init;
      ev_new_valid_q <= i_tag_valid;
      ev_way_q <= i_tag_way;
      ev_set_q <= i_tag_addr[OFFSET_BITS+:SetBits];
      ev_bucket_q <= bucket_of(i_tag_addr[ADDR_WIDTH-1:PageLow]);
      if (i_init) begin
        ready_q <= 1'b0;
        sat_q   <= '0;
        total_q <= '0;
      end else begin
        ready_q <= 1'b1;
        if (sat_clear) sat_q <= '0;
        else if (sat_set) sat_q[ev_bucket_q] <= 1'b1;
        total_q <= total_q + TotalBits'(inc_en) - TotalBits'(dec_en);
      end
    end
  end

  // The query.
  logic [BUCKET_BITS-1:0] query_bucket;
  logic [ENTRIES-1:0] live_hit;
  logic query_count_zero, query_pending;
  assign query_bucket = bucket_of(i_query_addr[ADDR_WIDTH-1:PageLow]);
  for (genvar entry = 0; entry < ENTRIES; entry++) begin : gen_live
    assign live_hit[entry] = i_live[entry] && bucket_of(i_live_page[entry]) == query_bucket;
  end
  assign query_count_zero = inc_mem[query_bucket] == dec_mem[query_bucket];
  assign query_pending = ev_valid_q && ev_new_valid_q && ev_bucket_q == query_bucket;
  assign o_query_clear = ready_q && query_count_zero && !sat_q[query_bucket] && !query_pending &&
      !(|live_hit);
  assign o_ready = ready_q;

`ifdef PAGE_FILTER_PROOF
  // Inclusion proof, with a reference copy of the tag RAM's validity and
  // pages written by the same port. The harness makes the reset walk as the
  // array does: i_init from reset through SETS consecutive sets from zero.
  logic f_ref_valid[SETS][WAYS];
  logic [PageBits-1:0] f_ref_page[SETS][WAYS];
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    for (int set = 0; set < int'(SETS); set++)
    for (int way = 0; way < int'(WAYS); way++) begin
      if (i_init && !i_rst && i_init_set == SetBits'(set)) f_ref_valid[set][way] <= 1'b0;
      else if (i_tag_write && !i_init && !i_rst &&
               i_tag_addr[OFFSET_BITS+:SetBits] == SetBits'(set) &&
               i_tag_way == WayBits'(way)) begin
        f_ref_valid[set][way] <= i_tag_valid;
        f_ref_page[set][way]  <= i_tag_addr[ADDR_WIDTH-1:PageLow];
      end
    end
  end
  // Per-bucket tag counts of the shadow and of the reference.
  logic [TotalBits-1:0] f_shadow_count[Buckets];
  logic [TotalBits-1:0] f_ref_count[Buckets];
  logic [TotalBits-1:0] f_shadow_total;
  always_comb begin
    f_shadow_total = '0;
    for (int set = 0; set < int'(SETS); set++)
    for (int way = 0; way < int'(WAYS); way++)
    f_shadow_total = f_shadow_total + TotalBits'(f_shadow_flat[set][way][BUCKET_BITS]);
    for (int b = 0; b < int'(Buckets); b++) begin
      f_shadow_count[b] = '0;
      f_ref_count[b] = '0;
      for (int set = 0; set < int'(SETS); set++)
      for (int way = 0; way < int'(WAYS); way++) begin
        f_shadow_count[b] = f_shadow_count[b] + TotalBits'(f_shadow_flat[set][way][BUCKET_BITS] &&
            f_shadow_flat[set][way][BUCKET_BITS-1:0] == BUCKET_BITS'(b));
        f_ref_count[b] = f_ref_count[b] +
            TotalBits'(f_ref_valid[set][way] && bucket_of(f_ref_page[set][way]) == BUCKET_BITS'(b));
      end
    end
  end

  always_comb begin
    if (f_past_valid && !i_rst && i_init) begin
      // The walk: every set below i_init_set is clear, every counter below
      // it is zero, and nothing is counted or in flight.
      p_walk_idle : assert (!ev_valid_q && !ready_q && sat_q == '0 && total_q == '0);
      for (int set = 0; set < int'(SETS); set++)
      if (SetBits'(set) < i_init_set)
        for (int way = 0; way < int'(WAYS); way++)
        assert (!f_shadow_flat[set][way][BUCKET_BITS] && !f_ref_valid[set][way]);
      for (int b = 0; b < int'(Buckets); b++)
      if (SetBits'(b) < i_init_set) assert (inc_mem[b] == '0 && dec_mem[b] == '0);
    end
    if (f_past_valid && !i_rst && !i_init && !ready_q) begin
      // The cycle after the walk: everything is clear.
      p_post_walk : assert (!ev_valid_q && sat_q == '0 && total_q == '0);
      for (int set = 0; set < int'(SETS); set++)
      for (int way = 0; way < int'(WAYS); way++) assert (!f_shadow_flat[set][way][BUCKET_BITS]);
      for (int b = 0; b < int'(Buckets); b++) assert (inc_mem[b] == dec_mem[b]);
    end
    if (f_past_valid && !i_rst && !i_init) begin
      // The shadow equals the reference, except the way the registered
      // write updates on the next edge, which the reference already holds.
      for (int set = 0; set < int'(SETS); set++)
      for (int way = 0; way < int'(WAYS); way++) begin
        if (ev_valid_q && ev_set_q == SetBits'(set) && ev_way_q == WayBits'(way)) begin
          assert (f_ref_valid[set][way] == ev_new_valid_q);
          if (ev_new_valid_q) assert (bucket_of(f_ref_page[set][way]) == ev_bucket_q);
        end else begin
          assert (f_shadow_flat[set][way][BUCKET_BITS] == f_ref_valid[set][way]);
          if (f_ref_valid[set][way])
            assert (f_shadow_flat[set][way][BUCKET_BITS-1:0] == bucket_of(f_ref_page[set][way]));
        end
      end
      // The replaced way's entry is the shadow's, forwarded or read.
      if (ev_valid_q) p_old_entry : assert (old_entry == f_shadow_flat[ev_set_q][ev_way_q]);
      p_total : assert (total_q == f_shadow_total);
      for (int b = 0; b < int'(Buckets); b++) begin
        // Exact modulo 2**COUNT_BITS, saturated or not.
        assert (COUNT_BITS'(inc_mem[b] - dec_mem[b]) == COUNT_BITS'(f_shadow_count[b]));
        // Below saturation the count is exact (compared at full width: a small
        // array's counts may never reach the modulus).
        if (!sat_q[b]) assert (int'(f_shadow_count[b]) < (1 << COUNT_BITS));
        // Inclusion: a zero, unsaturated count with no write in flight to the
        // bucket means no valid tag of any page in the bucket.
        if (inc_mem[b] == dec_mem[b] && !sat_q[b] &&
            !(ev_valid_q && ev_new_valid_q && ev_bucket_q == BUCKET_BITS'(b)))
          assert (f_ref_count[b] == '0);
      end
      // A decrement names a bucket holding the replaced valid tag: no underflow.
      if (dec_en) p_no_underflow : assert (f_shadow_count[old_bucket] != '0);
    end
    // A clear query: no valid tag and no live entry in the query's bucket.
    if (f_past_valid && !i_rst && o_query_clear) begin
      p_query_inclusion : assert (f_ref_count[query_bucket] == '0);
      for (int entry = 0; entry < int'(ENTRIES); entry++)
      if (i_live[entry]) assert (bucket_of(i_live_page[entry]) != query_bucket);
    end
  end
  // Saturation is sticky: it clears only on reset, in the walk, or when no
  // tag is valid and nothing is in flight.
  always_comb
    if (f_past_valid && !i_rst) begin
      c_query_clear : cover (o_query_clear && total_q != '0);
      c_sat_set : cover (sat_set);
      c_sat_clear : cover (sat_clear && sat_q != '0);
      c_replace : cover (inc_en && dec_en && old_bucket != ev_bucket_q);
    end
  always_ff @(posedge i_clk)
    if (f_past_valid && $past(!i_rst) && !i_rst) begin
      for (int b = 0; b < int'(Buckets); b++)
      if ($past(sat_q[b]) && !sat_q[b]) assert ($past(i_init) || $past(sat_clear));
      if ($past(sat_clear)) p_sat_clear_empty : assert ($past(f_shadow_total) == '0);
    end
`endif
endmodule
