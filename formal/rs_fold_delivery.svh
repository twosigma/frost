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

// Follow the same allocated row through both deferred writes. Compare the
// original bus words, independently of the DUT's lane and repair selectors.
logic pending, delivered, killed, crossed, partial;
logic [$clog2(DEPTH)-1:0] row;
logic [riscv_pkg::ValW-1:0] x, y;
logic [ReorderBufferTagWidth-1:0] saved_tag;
logic [$clog2(DEPTH)-1:0] written_row;
logic [ReorderBufferTagWidth-1:0] written_tag;
logic [riscv_pkg::ValW-1:0] written_x, written_y;
wire straight = i_dispatch_2.src1_tag == i_cdb.tag && i_dispatch_2.src2_tag == i_cdb_2.tag;
wire reverse_lanes = i_dispatch_2.src1_tag == i_cdb_2.tag && i_dispatch_2.src2_tag == i_cdb.tag;
wire match = dispatch_fire_2 && !i_flush_all && !i_flush_en && !rs_valid[alloc_idx_2] &&
    !i_dispatch_2.src1_ready && !i_dispatch_2.src2_ready &&
    !dispatch_src1_repair_match_2 && !dispatch_src2_repair_match_2 &&
    i_cdb.valid && i_cdb_2.valid && i_cdb.tag != i_cdb_2.tag &&
    i_cdb.value != i_cdb_2.value && (straight || reverse_lanes);
wire discard = i_flush_all || (i_flush_en && should_flush_entry(
    saved_tag, i_flush_tag, i_rob_head_tag
));
wire recorded = rs_valid[row] && repair_slot2_target_q[row] &&
                src1_cdb_pend[row] && src2_cdb_pend[row];
always_ff @(posedge i_clk) begin
  if (!i_rst_n) begin
    pending   <= 0;
    delivered <= 0;
  end else begin
    // Pipeline the reference too so consecutive allocations are checked.
    pending   <= match;
    delivered <= pending;
    if (match) begin
      row <= alloc_idx_2;
      saved_tag <= i_dispatch_2.rob_tag;
      crossed <= reverse_lanes;
      x <= straight ? i_cdb.value : i_cdb_2.value;
      y <= straight ? i_cdb_2.value : i_cdb.value;
    end
    if (pending) begin
      p_fold_target : assert (recorded && rs_rob_tag[row] == saved_tag);
      p_fold_words : assert (indexed_delivery_4 == x && indexed_delivery_5 == y);
      c_fold_forward : cover (recorded && !crossed && !i_flush_all && !i_flush_en);
      c_fold_crossed : cover (recorded && crossed && !i_flush_all && !i_flush_en);
      written_row <= row;
      written_tag <= saved_tag;
      written_x <= x;
      written_y <= y;
      killed <= discard;
      partial <= i_flush_en && !i_flush_all;
    end
    if (delivered) begin
      if (killed) begin
        p_fold_kill : assert (!rs_valid[written_row]);
      end else begin
        p_fold_alive : assert (rs_valid[written_row] && rs_rob_tag[written_row] == written_tag);
        p_fold_ready :
        assert (rs_src1_ready[written_row] && rs_src2_ready[written_row] &&
            !src1_cdb_pend[written_row] && !src2_cdb_pend[written_row]);
        p_fold_stored :
        assert (rs_src1_value[written_row] == written_x && rs_src2_value[written_row] == written_y);
      end
      c_fold_retained : cover (partial && !killed);
      c_fold_removed : cover (partial && killed);
    end
    c_fold_stale : cover (dispatch_fire_2 && i_flush_all && !i_flush_en);
    if ($past(i_rst_n && dispatch_fire_2 && i_flush_all && !i_flush_en))
      p_fold_clear :
      assert (rs_valid == 0 && count == 0 && repair_slot1_target_q == 0 &&
                          repair_slot2_target_q == 0);
  end
end
