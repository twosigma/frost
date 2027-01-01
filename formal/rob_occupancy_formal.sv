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

// Occupancy of the reorder buffer, proved by induction from reset.
//
// Every live entry lies between the head and tail pointers, and their
// difference never exceeds ReorderBufferDepth, so an allocation never takes a
// tag that is live. No input is constrained for this: requests may arrive in
// any cycle, and a flush tag need not name a live entry.
//
// One watched entry counts the allocations accepted behind it since it was
// allocated or since the last flush. None of them can retire before it, so
// there are never more than ReorderBufferDepth - 1. rs_mem_progress assumes
// this limit for the operations dispatched behind a waiting one, and
// cdb_fp_progress uses it for both halves of its budget.
//
// With dispatch's request rules, every request is accepted. dispatch_admission
// checks the flush and pairing rules in the admission equations, and
// reorder_buffer_reach checks both full flags against the request packets.
module rob_occupancy_formal (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_request,
    input logic i_request_2,
    input logic i_accept,
    input logic i_accept_2,
    input logic i_retire,
    input logic i_retire_2,
    input logic i_flush_en,
    input logic i_flush_all,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_alloc_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_alloc_tag_2,
    input logic [riscv_pkg::ReorderBufferTagWidth:0] i_head_ptr,
    input logic i_head_tags_match,
    input logic [riscv_pkg::ReorderBufferTagWidth:0] i_tail_ptr,
    input logic [riscv_pkg::ReorderBufferDepth-1:0] i_live,
    input logic [riscv_pkg::ReorderBufferDepth-1:0] i_head_mask,
    input logic [riscv_pkg::ReorderBufferDepth-1:0] i_head_next_mask,
    input logic i_full,
    input logic i_full_for_2,
    input logic i_status_full,
    input logic i_status_full_for_2
);
  localparam int unsigned Depth = riscv_pkg::ReorderBufferDepth;
  localparam int unsigned TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned CountWidth = TagWidth + 1;

  logic started = 1'b0;
  always_ff @(posedge i_clk) started <= 1'b1;

  wire flush = i_flush_en || i_flush_all;
  wire [TagWidth-1:0] head = i_head_ptr[TagWidth-1:0];
  wire [CountWidth-1:0] occupancy = i_tail_ptr - i_head_ptr;
  wire [1:0] accepted = 2'(i_accept) + 2'(i_accept_2);

  // Position of each entry from the head, the oldest at zero.
  function automatic logic [CountWidth-1:0] position(input logic [TagWidth-1:0] tag);
    position = {1'b0, tag - head};
  endfunction
  logic [Depth-1:0] window;
  for (genvar entry = 0; entry < Depth; entry++) begin : gen_window
    assign window[entry] = position(TagWidth'(entry)) < occupancy;
  end

  // The watched entry: any tag, taken from the flush tag in reset, when
  // nothing else reads that input.
  logic [TagWidth-1:0] watch_q;
  logic [CountWidth-1:0] behind_q;
  wire watch_live = i_live[watch_q];
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) watch_q <= i_flush_tag;
    if (!i_rst_n || flush || !watch_live) behind_q <= '0;
    else behind_q <= behind_q + CountWidth'(accepted);
  end

  always_comb begin
    if (!started) assume (!i_rst_n);
    // prove_requests and cover only: dispatch asks for an entry outside a
    // flush, while the registered flag for that many entries is clear, and
    // for slot 2 only together with slot 1.
    if (i_rst_n) begin
      if (i_request) a_request : assume (!flush && !i_status_full);
      if (i_request_2) a_request_2 : assume (i_request && !i_status_full_for_2);
    end
  end

  always_comb begin
    if (started) begin
      // The occupancy bound, and what it needs to be inductive.
      p_occupancy : assert (occupancy <= CountWidth'(Depth));
      p_live_in_window : assert ((i_live & ~window) == '0);
      p_head_tags : assert (i_head_tags_match);
      i_head_onehot : assert (i_head_mask == (Depth'(1) << head));
      i_head_next_onehot : assert (i_head_next_mask == (Depth'(1) << TagWidth'(head + 1'b1)));
      // The internal flags state the occupancy.
      p_full : assert (i_full == (occupancy == CountWidth'(Depth)));
      p_full_for_2 : assert (i_full_for_2 == (occupancy >= CountWidth'(Depth - 1)));
      if (i_rst_n) begin
        // Tags are fresh, and only live entries retire.
        if (i_accept) p_fresh_tag : assert (!i_live[i_alloc_tag]);
        if (i_accept_2)
          p_fresh_tag_2 :
          assert (i_accept && !i_live[i_alloc_tag_2] && i_alloc_tag_2 != i_alloc_tag);
        p_retire_live :
        assert (occupancy >= CountWidth'(i_retire) + CountWidth'(i_retire_2) &&
                (!i_retire_2 || i_retire));
      end
      if (watch_live) begin
        i_behind : assert (CountWidth'(behind_q + position(watch_q)) < occupancy);
        p_behind : assert (behind_q <= CountWidth'(Depth - 1));
        // The room left in this cycle, in the form rs_mem_progress assumes.
        if (i_rst_n && !flush)
          p_room : assert (CountWidth'(accepted) <= CountWidth'(Depth - 1) - behind_q);
      end
    end
  end

  // With dispatch's request rules a retired tag stays free on the next
  // cycle. The registered full flags do not credit same-edge retirement.
  // This leaves time for commit to clear the coherence observation and
  // for its last replay mask to arrive before the new owner is live.
  logic [Depth-1:0] retired_tags_q, previous_tags_q;
  logic full_pair_q, pair_due_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      retired_tags_q <= '0;
      full_pair_q <= 1'b0;
      pair_due_q <= 1'b0;
    end else begin
      retired_tags_q <= ({Depth{i_retire}} & i_head_mask) |
          ({Depth{i_retire_2}} & i_head_next_mask);
      full_pair_q <= &i_live && i_retire && i_retire_2;
      pair_due_q <= full_pair_q && !flush;
    end
    previous_tags_q <= retired_tags_q;
  end

  // prove_requests only: the registered flags cover the internal ones,
  // accepted requests match the inputs and respect the reuse delay.
  always_comb begin
    if (started) begin
      i_status_covers : assert (!i_full || i_status_full);
      i_status_covers_2 : assert (!i_full_for_2 || i_status_full_for_2);
      if (i_rst_n) begin
        p_accepted : assert (i_accept == i_request && i_accept_2 == i_request_2);
        p_reuse_delay :
        assert (!(i_accept && retired_tags_q[i_alloc_tag]) &&
                !(i_accept_2 && retired_tags_q[i_alloc_tag_2]));
      end
    end
  end

  // Tag reuse behind a full ring: the watched entry retires and its tag is
  // allocated again.
  logic was_full_q, retired_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || flush) begin
      was_full_q <= 1'b0;
      retired_q  <= 1'b0;
    end else begin
      if (watch_live && behind_q == CountWidth'(Depth - 1)) was_full_q <= 1'b1;
      if (was_full_q && i_retire && head == watch_q) retired_q <= 1'b1;
    end
  end
  always_comb begin
    if (started && i_rst_n) begin
      c_room_used : cover (watch_live && behind_q == CountWidth'(Depth - 1) && &i_live);
      c_reused : cover (retired_q && watch_live && &i_live);
      // Both tags can be allocated two cycles after retiring together.
      c_pair_reused :
      cover (pair_due_q && i_accept && i_accept_2 &&
             previous_tags_q[i_alloc_tag] && previous_tags_q[i_alloc_tag_2]);
    end
  end
endmodule

bind reorder_buffer rob_occupancy_formal occupancy_check (
    .i_clk,
    .i_rst_n,
    .i_request(i_alloc_req.alloc_valid),
    .i_request_2(i_alloc_req_2.alloc_valid),
    .i_accept(alloc_en),
    .i_accept_2(alloc_en_2),
    .i_retire(commit_en),
    .i_retire_2(commit_2_fire),
    .i_flush_en,
    .i_flush_all,
    .i_flush_tag,
    .i_alloc_tag(o_alloc_resp.alloc_tag),
    .i_alloc_tag_2(o_alloc_resp_2.alloc_tag),
    .i_head_ptr(head_ptr),
    .i_head_tags_match(o_head_tag == {HEAD_TAG_COPIES{head_idx}}),
    .i_tail_ptr(tail_ptr),
    .i_live(o_entry_valid),
    .i_head_mask(head_clear_mask),
    .i_head_next_mask(head_next_clear_mask),
    .i_full(full),
    .i_full_for_2(full_for_2),
    .i_status_full(o_full),
    .i_status_full_for_2(o_full_for_2)
);
