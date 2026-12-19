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

// The selector consumes registered ages. Leave them independent of tags to
// include equal ages, invalid rows with stale metadata and every wrap point.
module lq_issue_formal;
  localparam int unsigned Depth = riscv_pkg::LqDepth;
  localparam int unsigned Tag   = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned Idx   = $clog2(Depth);
  localparam int unsigned Pos   = Tag + Idx;

  (* anyseq *) logic [Depth-1:0] valid, addressed, mmio, issued, ready, lr, amo;
  (* anyseq *) logic [Depth-1:0] staged, arriving, head, blocked;
  (* anyseq *) logic [Depth-1:0][Tag-1:0] tags, ages;
  (* anyseq *) logic drained;

  logic cdb_found, stored_found, update_found, head_stored_found, head_update_found;
  logic [Idx-1:0] cdb_idx, stored_idx, update_idx, head_stored_idx, head_update_idx;
  logic [Depth-1:0] stored, update, merged, head_stored, head_update;
  logic [Tag-1:0] stored_tag, update_tag, head_stored_tag, head_update_tag;
  logic [Pos-1:0] stored_pos, update_pos;

  lq_issue_selector dut (
      .lq_valid(valid),
      .lq_addr_valid(addressed),
      .lq_is_mmio(mmio),
      .lq_issued(issued),
      .lq_data_valid(ready),
      .lq_is_lr(lr),
      .lq_is_amo(amo),
      .sq_check_in_flight_mask(staged),
      .addr_update_pre_match_q(arriving),
      .rob_head_match_q(head),
      .blocked_by_amo_phys_q(blocked),
      .lq_rob_tag_flat(tags),
      .i_entry_age_flat(ages),
      .i_sq_committed_empty(drained),
      .o_issue_cdb_found(cdb_found),
      .o_issue_cdb_idx(cdb_idx),
      .o_merged_scan_onehot(merged),
      .o_stored_scan_found(stored_found),
      .o_stored_scan_idx(stored_idx),
      .o_stored_scan_pos(stored_pos),
      .o_stored_scan_onehot(stored),
      .o_stored_scan_rob_tag(stored_tag),
      .o_update_scan_found(update_found),
      .o_update_scan_idx(update_idx),
      .o_update_scan_pos(update_pos),
      .o_update_scan_onehot(update),
      .o_update_scan_rob_tag(update_tag),
      .o_head_mem_stored_found(head_stored_found),
      .o_head_mem_stored_idx(head_stored_idx),
      .o_head_mem_stored_onehot(head_stored),
      .o_head_mem_stored_rob_tag(head_stored_tag),
      .o_head_mem_update_found(head_update_found),
      .o_head_mem_update_idx(head_update_idx),
      .o_head_mem_update_onehot(head_update),
      .o_head_mem_update_rob_tag(head_update_tag)
  );

  // Scan linearly with a single unsigned key. Zero is a valid winning
  // position, so keep the presence bit separate from the running minimum.
  function automatic logic [Pos:0] oldest(input logic [Depth-1:0] candidates);
    logic [Pos-1:0] key;
    oldest = '0;
    for (int i = 0; i < Depth; i++) begin
      key = {ages[i], Idx'(i)};
      if (candidates[i] && (!oldest[Pos] || key < oldest[Pos-1:0])) oldest = {1'b1, key};
    end
  endfunction

  wire [Depth-1:0] waiting = valid & ~(ready | issued | staged | blocked);
  wire [Depth-1:0] ordered = ~(lr | amo) | (head & {Depth{drained}});
  // The arriving address has no stored MMIO classification yet.
  wire [Depth-1:0] known = waiting & ordered & addressed & (~mmio | head);
  wire [Depth-1:0] incoming = waiting & ordered & arriving;
  wire [Pos:0] cdb_min = oldest(valid & ready);
  wire [Pos:0] known_min = oldest(known);
  wire [Pos:0] incoming_min = oldest(incoming);
  wire [Pos:0] either_min = oldest(known | incoming);

  always_comb begin
    assert ({cdb_found, cdb_idx} == {cdb_min[Pos], cdb_min[Idx-1:0]});
    assert ({stored_found, stored_pos, stored_idx} == {known_min, known_min[Idx-1:0]});
    assert ({update_found, update_pos, update_idx} == {incoming_min, incoming_min[Idx-1:0]});
    assert (stored_tag == (known_min[Pos] ? tags[known_min[Idx-1:0]] : '0));
    assert (update_tag == (incoming_min[Pos] ? tags[incoming_min[Idx-1:0]] : '0));
    assert (head_stored == (head & known) && head_stored_found == (|(head & known)));
    assert (head_update == (head & incoming) && head_update_found == (|(head & incoming)));
    for (int i = 0; i < Depth; i++) begin
      assert (stored[i] == (known_min[Pos] && known_min[Idx-1:0] == Idx'(i)));
      assert (update[i] == (incoming_min[Pos] && incoming_min[Idx-1:0] == Idx'(i)));
      assert (merged[i] == (either_min[Pos] && either_min[Idx-1:0] == Idx'(i)));
      // Head indices and tags are consumed only on a grant. Live tags
      // are unique in the queue. No other comparison needs that contract.
      if (head == (Depth'(1) << i)) begin
        if (known[i]) assert ({head_stored_tag, head_stored_idx} == {tags[i], Idx'(i)});
        if (incoming[i]) assert ({head_update_tag, head_update_idx} == {tags[i], Idx'(i)});
      end
    end
  end

  // With ROB head at -2, tag -1 precedes tag 0 despite the numeric wrap.
  localparam int Last = Depth - 1;
  wire head_lr = head == 1 && ages[0] == 0 && lr[0] && !amo[0] && !mmio[0] && waiting[0];
  always_comb begin
    cover (head == 0 && tags[Last] == '1 && tags[0] == 0 && ages[Last] == 1 &&
           ages[0] == 2 && known[0] && known[Last] && stored[Last]);
    cover (ages[Last] == '1 && ages[0] == 0 && ready[Last] && valid[Last] &&
           cdb_found && cdb_idx == 0);
    cover (ages[Last] == ages[0] && known[Last] && known[0] && stored[0]);
    cover (ages[Last] == ages[0] && valid[Last] && ready[Last] && cdb_found && cdb_idx == 0);
    cover (!valid[0] && blocked[0] && ready[0] && addressed[0] && ages[0] == 0 &&
           stored[Last] && merged[Last] && !cdb_found);
    cover (!valid[0] && blocked[0] && !ready[0] && addressed[0] && !issued[0] &&
           !staged[0] && !mmio[0] && !lr[0] && !amo[0] && ages[0] == 0 &&
           known[Last] && stored[Last] && merged[Last]);
    cover (arriving == 2 && !addressed[1] && stored[0] && update[1] && merged[1] &&
           cdb_found && cdb_idx == Last);
    cover (arriving == 2 && stored[0] && update[1] && merged[0] && ages[0] == ages[1]);
    cover (head_lr && addressed[0] && arriving == 0 && !drained &&
           !head_stored_found && !stored[0] && !merged[0]);
    cover (head_lr && !addressed[0] && arriving == 1 && !drained &&
           !head_update_found && !update_found && !merged[0]);
    cover (head_lr && addressed[0] && arriving == 0 && drained && head_stored_found && merged[0]);
    cover (head_lr && !addressed[0] && arriving == 1 && drained && head_update_found && merged[0]);
    cover (valid == 0 && !cdb_found && !stored_found && !update_found && merged == 0);
  end
endmodule
