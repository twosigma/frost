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

// Bounded wait of a ready row in the memory station, and its FP-store flag.
//
// The station has the parameters of tomasulo_wrapper.u_mem_rs, with
// TRACK_FP_STORE on. The back-to-back lanes and their admission, both CDB
// lanes, repair, the issue port and both flushes are free inputs, so every
// result holds for any behavior of the wrapper's back-to-back guard.
//
// A row waits from its first cycle with both operands resident until it is
// selected into the issue stage. A source that only matches a lane or a
// broadcast does not start the wait. Every flush ends the interval, and a row
// that survives a partial flush starts another. Each lost issue removes one
// other row for good, and only a dispatch adds one. Every instruction
// dispatched while the row waits is younger and stays in the ROB until the
// row's own instruction retires, which leaves room for at most
// ReorderBufferDepth - 1 of them; rob_occupancy proves that limit.
//
// rs_mem_progress.sby gives each task only the assumptions its checks need:
//   prove_tags    dispatch rules and fresh tags
//   prove_wait    dispatch rules and the ROB room
//   prove_cycles  as prove_wait, and the issue port returns within STALL_MAX
//   cover         all of them, and no reuse of a followed store's tag
module rs_mem_progress_formal #(
    // prove_cycles only: the longest run of waiting cycles in which the issue
    // port is not ready.
    parameter int unsigned STALL_MAX = 4
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_b2b_allow,
    input logic i_b2b_allow_next,
    input riscv_pkg::rs_dispatch_t i_dispatch,
    input riscv_pkg::rs_dispatch_t i_dispatch_2,
    input logic i_intent_1,
    input riscv_pkg::cdb_broadcast_t i_cdb,
    input riscv_pkg::cdb_broadcast_t i_cdb_2,
    input logic i_issue_cdb_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_tag,
    input logic i_issue_cdb_2_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_2_tag,
    input logic [0:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_tag_bank,
    input logic [0:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_issue_cdb_2_tag_bank,
    input logic i_repair_valid_1,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_1,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_1,
    input logic i_repair_valid_2,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_2,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_2,
    input logic i_repair_valid_3,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_3,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_3,
    input logic i_repair_valid_4,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_4,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_4,
    input logic i_repair_valid_5,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_5,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_5,
    input logic i_repair_valid_6,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_repair_tag_6,
    input logic [riscv_pkg::ValW-1:0] i_repair_value_6,
    input logic i_fu_ready,
    input logic i_divider_busy,
    input logic i_fwd_wake_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_fwd_wake_tag,
    input logic [riscv_pkg::FLEN-1:0] i_fwd_value,
    input logic [riscv_pkg::ValW-1:0] i_b2b_value,
    input logic [riscv_pkg::ValW-1:0] i_b2b_value_2,
    input logic [1:0] i_b2b_lane_valid,
    input logic [1:0] i_b2b_lane_admitted,
    input logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_b2b_lane_tag,
    input logic i_fu_ready_2,
    input logic [2:0] i_pre_issue_raw_valid,
    input logic [3*riscv_pkg::ReorderBufferTagWidth-1:0] i_pre_issue_raw_tags,
    input logic i_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag,
    input logic i_flush_all,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_head_query_tag,
    // The watched row, sampled in reset, and the ROB room when a wait starts.
    input logic [$clog2(riscv_pkg::MemRsDepth)-1:0] i_watch_row,
    input logic [5:0] i_room
);

  localparam int unsigned Depth = riscv_pkg::MemRsDepth;
  localparam int unsigned RowWidth = $clog2(Depth);
  localparam int unsigned TagWidth = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned RobDepth = riscv_pkg::ReorderBufferDepth;
  localparam bit Early = riscv_pkg::EarlyLoadWakeup;
  // Other instructions the ROB can hold beside the waiting one, and the most
  // issues a waiting row can lose: those, and every other resident row.
  localparam int unsigned RobOthers = RobDepth - 1;
  localparam int unsigned Bound = RobOthers + (Depth - 1);
  // Cycles from the first waiting cycle to the selection into the issue stage,
  // both included.
  localparam int unsigned CycleBound = (Bound + 1) * (STALL_MAX + 1);

  logic full, full_for_2;
  logic has_fp_store;
  riscv_pkg::rs_issue_t issue;
  // The progress monitor observes the issue packet. Terminate the
  // station's two additional issue outputs at the wildcard connection.
  logic [5:0] o_issue_shift_amount;
  logic o_mem_bounds_pending;

  // Keep these parameters with tomasulo_wrapper.u_mem_rs.
  reservation_station #(
      .DEPTH(Depth),
      .ONEHOT_INDEX_ISSUE(1'b1),
      .PREISSUE_VALID_COFACTOR(Early),
      .PREISSUE_RAW_WAKEUP(1'b1),
      .PREISSUE_READY_EXPORT(Early),
      .HAS_SRC3(1'b0),
      .DISPATCH_REPAIR_BYPASS(1'b0),
      .ISSUE_REPAIR_BYPASS(1'b0),
      .ALLOC_INDEXED_REPAIR(1'b1),
      .SPECULATIVE_DATA_WRITES(1'b1),
      .BROADCAST_FREE_SOURCE_VALUES(1'b1),
      .FORMAL_STANDALONE_ENV(1'b0),
      .TRUST_DISPATCH_VALID(1'b1),
      .B2B_WAKEUP(1'b1),
      .B2B_REGISTER_ADMISSION(1'b1),
      .B2B_EXTERNAL_LANES(1'b1),
      .TRACK_FP_STORE(1'b1)
  ) u_rs (
      .o_full(full),
      .o_full_for_2(full_for_2),
      .o_issue(issue),
      .o_b2b_lane_valid(),
      .o_b2b_lane_admitted(),
      .o_b2b_lane_tag(),
      .o_issue_writes_cdb_hint(),
      .o_branch_predicate_tag(),
      .o_issue_is_jalr(),
      .o_issue_staged(),
      .o_issue_2(),
      .o_issue_2_staged(),
      .o_issue_writes_cdb_hint_2(),
      .o_issue_shift_amount_2(),
      .o_next_issue_valid(),
      .o_next_issue_is_sc(),
      .o_next_issue_needs_lq(),
      .o_pre_issue_rob_tag(),
      .o_pre_issue_rob_tags(),
      .o_pre_issue_sel(),
      .o_pre_issue_ready(),
      .o_pre_issue_entry_tags(),
      .o_pre_issue_needs_lq(),
      .o_empty(),
      .o_count(),
      .o_has_fp_store(has_fp_store),
      .o_head_query_in_rs(),
      .o_head_query_rs_ready(),
      .o_head_query_in_stage2(),
      .o_perf_two_ready_one_issued(),
      .*
  );

  logic started = 1'b0;
  logic [RowWidth-1:0] row_q;
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!i_rst_n) row_q <= i_watch_row;
  end

  // --- Wait of the watched row ---
  wire flush = i_flush_all || i_flush_en;
  wire ready = u_rs.rs_valid[row_q] && u_rs.rs_src1_ready[row_q] && u_rs.rs_src2_ready[row_q];
  wire waiting = ready && !flush;
  wire grant = u_rs.issue_fire;
  wire grant_row = grant && u_rs.issue_idx == row_q;
  wire lost = grant && !grant_row;
  wire [1:0] alloc = 2'(u_rs.dispatch_fire) + 2'(u_rs.dispatch_fire_2);
  wire [3:0] others = 4'($countones(u_rs.rs_valid & ~(Depth'(1) << row_q)));

  logic armed_q;
  logic [5:0] lost_q, room_q;
  logic [7:0] stall_q, hold_q, age_q;
  wire [5:0] lost_now = armed_q ? lost_q : '0;
  wire [5:0] room_now = armed_q ? room_q : i_room;
  wire [7:0] stall_now = armed_q ? stall_q : '0;
  wire [7:0] age_now = armed_q ? age_q : '0;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      armed_q <= 1'b0;
      lost_q  <= '0;
      room_q  <= '0;
      stall_q <= '0;
      hold_q  <= '0;
      age_q   <= '0;
    end else begin
      armed_q <= waiting && !grant_row;
      hold_q  <= (waiting && !i_fu_ready) ? hold_q + 1'b1 : '0;
      if (waiting) begin
        lost_q  <= lost_now + 6'(lost);
        room_q  <= room_now - 6'(alloc);
        stall_q <= grant ? '0 : stall_now + 1'b1;
        age_q   <= age_now + 1'b1;
      end
    end
  end

  // --- FP stores by ROB tag ---
  // Follows accepted dispatches, issues and flushes by tag alone. It uses
  // neither the station's allocation indices nor its class bits.
  function automatic logic younger(input logic [TagWidth-1:0] tag);
    logic [TagWidth:0] age, flush_age;
    age = {1'b0, tag} - {1'b0, i_rob_head_tag};
    flush_age = {1'b0, i_flush_tag} - {1'b0, i_rob_head_tag};
    younger = age > flush_age;
  endfunction
  wire [TagWidth-1:0] issue_tag = u_rs.rs_rob_tag[u_rs.issue_idx];
  logic [RobDepth-1:0] resident_q, fp_store_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all) begin
      resident_q <= '0;
      fp_store_q <= '0;
    end else if (i_flush_en) begin
      for (int tag = 0; tag < RobDepth; tag++) begin
        if (younger(TagWidth'(tag))) begin
          resident_q[tag] <= 1'b0;
          fp_store_q[tag] <= 1'b0;
        end
      end
    end else begin
      if (grant) begin
        resident_q[issue_tag] <= 1'b0;
        fp_store_q[issue_tag] <= 1'b0;
      end
      if (i_dispatch.valid) begin
        resident_q[i_dispatch.rob_tag] <= 1'b1;
        fp_store_q[i_dispatch.rob_tag] <= i_dispatch.is_fp_mem && i_dispatch.mem_needs_sq;
      end
      if (i_dispatch_2.valid) begin
        resident_q[i_dispatch_2.rob_tag] <= 1'b1;
        fp_store_q[i_dispatch_2.rob_tag] <= i_dispatch_2.is_fp_mem && i_dispatch_2.mem_needs_sq;
      end
    end
  end

  // The selected packet, by the tag of the row it came from. It leaves the
  // issue stage when the port accepts it or a flush removes it.
  logic staged_q;
  logic [TagWidth-1:0] stage_tag_q;
  always_ff @(posedge i_clk) begin
    if (grant) stage_tag_q <= issue_tag;
    if (!i_rst_n || i_flush_all) staged_q <= 1'b0;
    else if (grant) staged_q <= 1'b1;
    else if (issue.valid || (i_flush_en && younger(stage_tag_q))) staged_q <= 1'b0;
  end

  // --- Environment ---
  // Dispatch checks room for the whole bundle, and slot 1's intent covers its
  // admission. The ROB gives each dispatch a tag that is not live. It has room
  // for the instructions that follow the waiting one. The issue port comes
  // back within STALL_MAX waiting cycles. A dispatch on a flush edge allocates
  // nothing and is unconstrained.
  always_comb begin
    if (!started) assume (!i_rst_n);
    if (i_rst_n && !flush) begin
      if (i_dispatch.valid || i_dispatch_2.valid) a_room_1 : assume (u_rs.count < Depth);
      if (i_dispatch.valid && i_dispatch_2.valid) a_room_2 : assume (u_rs.count < Depth - 1);
      if (i_dispatch.valid) a_intent_1 : assume (i_intent_1);
      if (i_dispatch_2.valid) a_intent_2 : assume (i_intent_1 == i_dispatch.valid);
      if (i_dispatch.valid) a_tag_1 : assume (!resident_q[i_dispatch.rob_tag]);
      if (i_dispatch_2.valid) a_tag_2 : assume (!resident_q[i_dispatch_2.rob_tag]);
      if (i_dispatch.valid && i_dispatch_2.valid)
        a_tag_pair : assume (i_dispatch.rob_tag != i_dispatch_2.rob_tag);
    end
    a_rob_room : assume (i_room <= 6'(RobOthers));
    if (i_rst_n && waiting) begin
      a_rob_others : assume (6'(alloc) <= room_now);
      if (hold_q == 8'(STALL_MAX)) a_port_returns : assume (i_fu_ready);
    end
  end

  // --- Checks ---
  wire [7:0] ledger = 8'(lost_q) + 8'(others) + 8'(room_q);
  always_comb begin
    if (started) begin
      i_count : assert (u_rs.count == $countones(u_rs.rs_valid));
      // Dispatch admission reads these flags, which bounds the occupancy.
      p_full : assert (full == (u_rs.count == Depth));
      p_full_for_2 : assert (full_for_2 == (u_rs.count >= Depth - 1));
      if (armed_q) begin
        i_sticky : assert (ready);
        i_ledger : assert (ledger <= 8'(Bound));
        i_stall : assert (stall_q <= hold_q);
        i_cycles : assert (age_q <= 8'(lost_q) * 8'(STALL_MAX + 1) + stall_q);
        p_stall : assert (stall_q <= 8'(STALL_MAX));
        p_bound_count : assert (lost_q <= 6'(Bound));
      end
      i_hold : assert (hold_q <= 8'(STALL_MAX));
      if (waiting) begin
        // A loss takes a lower resident row, and a ready port always issues.
        if (lost) p_select : assert (u_rs.issue_idx < row_q && u_rs.rs_valid[u_rs.issue_idx]);
        if (i_fu_ready && u_rs.can_issue_to_stage2) p_port : assert (grant);
        // After Bound losses, or in the last cycle of the bound, it wins.
        if (lost_now == 6'(Bound) && grant) p_bound : assert (grant_row);
        if (i_rst_n && age_now == 8'(CycleBound - 1)) p_cycles : assert (grant_row);
      end
    end
  end

  logic [Depth-1:0][RobDepth-1:0] row_tag;
  logic [RobDepth-1:0] tags;
  always_comb begin
    tags = '0;
    for (int row = 0; row < Depth; row++) begin
      row_tag[row] = u_rs.rs_valid[row] ? (RobDepth'(1) << u_rs.rs_rob_tag[row]) : '0;
      tags |= row_tag[row];
    end
  end
  for (genvar row = 0; row < Depth; row++) begin : gen_row_checks
    wire [TagWidth-1:0] tag = u_rs.rs_rob_tag[row];
    wire [Depth-1:0] same_tag;
    for (genvar other = 0; other < Depth; other++) begin : gen_other
      wire resident = other != row && u_rs.rs_valid[other];
      assign same_tag[other] = resident && u_rs.rs_rob_tag[other] == tag;
    end
    always_comb begin
      if (started && u_rs.rs_valid[row]) begin
        i_unique : assert (same_tag == '0);
        i_row_class : assert (u_rs.gen_fp_store_track.fp_store_q[row] == fp_store_q[tag]);
      end
    end
  end
  always_comb begin
    if (started) begin
      i_resident : assert (resident_q == tags);
      i_store_resident : assert ((fp_store_q & ~resident_q) == '0);
      p_class : assert (has_fp_store == |fp_store_q);
      // A selection takes the tag out, so a dispatched operation is selected at
      // most once. Its packet then stays, under that tag, until the port accepts
      // it once or a flush removes it.
      if (grant) p_issue_once : assert (resident_q[issue_tag]);
      p_stage_held : assert (u_rs.stage2_valid == staged_q);
      if (staged_q) p_stage_tag : assert (issue.rob_tag == stage_tag_q);
      p_accept_once : assert (issue.valid == (staged_q && i_fu_ready));
    end
  end

  // --- Reachability ---
  wire [Depth-1:0] lane_woken =
      u_rs.src1_b2b_0 | u_rs.src1_b2b_1 | u_rs.src2_b2b_0 | u_rs.src2_b2b_1;
  logic spared_q;
  always_ff @(posedge i_clk) begin
    // A partial flush removed another row and left the waiting one.
    if (!i_rst_n) spared_q <= 1'b0;
    else
      spared_q <= ready && !grant_row && (spared_q || (i_flush_en && !i_flush_all &&
          u_rs.rs_valid_hold[row_q] && u_rs.rs_valid_hold != u_rs.rs_valid));
  end

  // One FP store, followed by its tag from the dispatch that puts it in the
  // last row to the first acceptance of its issue-stage packet. While it waits
  // in that row, loads that are younger in the ROB and carry other tags take
  // rows below it, are selected before it and leave. The watch ends early on a
  // flush, on a move of the ROB head (which stays in place so that tag ages
  // compare), if the store leaves its row before two such loads have passed it,
  // or if the issue stage stops holding its packet before accepting it.
  function automatic logic is_load(input riscv_pkg::rs_dispatch_t packet);
    is_load = packet.valid && packet.mem_needs_lq && !packet.mem_needs_sq;
  endfunction
  function automatic logic is_fp_store(input riscv_pkg::rs_dispatch_t packet);
    is_fp_store = packet.valid && packet.is_fp_mem && packet.mem_needs_sq && !packet.mem_needs_lq;
  endfunction
  localparam logic [RowWidth-1:0] LastRow = RowWidth'(Depth - 1);
  wire last_row_store_1 = is_fp_store(i_dispatch) && u_rs.dispatch_fire && u_rs.free_idx == LastRow;
  wire last_row_store_2 = is_fp_store(
      i_dispatch_2
  ) && u_rs.dispatch_fire_2 && u_rs.alloc_idx_2 == LastRow;
  logic follow_q, taken_q, held_q;
  logic [TagWidth-1:0] store_tag_q, head_q;
  logic [RobDepth-1:0] young_load_q;
  logic [1:0] passed_q;
  wire [TagWidth-1:0] store_age = store_tag_q - head_q;
  wire store_resident = u_rs.rs_valid[row_q] && u_rs.rs_rob_tag[row_q] == store_tag_q;
  wire store_waits = follow_q && !taken_q && waiting && store_resident;
  wire store_taken = store_waits && grant_row && issue_tag == store_tag_q;
  wire store_staged = taken_q && u_rs.stage2_valid && u_rs.stage2_rob_tag == store_tag_q;
  wire watch_over = taken_q ? !store_staged || u_rs.stage2_accept :
      follow_q && (!store_resident || (store_taken && passed_q < 2));
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || flush || (follow_q && i_rob_head_tag != head_q) || watch_over) begin
      follow_q     <= 1'b0;
      taken_q      <= 1'b0;
      held_q       <= 1'b0;
      passed_q     <= '0;
      young_load_q <= '0;
    end else begin
      if (!follow_q && row_q == LastRow && (last_row_store_1 || last_row_store_2)) begin
        follow_q    <= 1'b1;
        store_tag_q <= last_row_store_1 ? i_dispatch.rob_tag : i_dispatch_2.rob_tag;
        head_q      <= i_rob_head_tag;
      end
      // Row numbers come from the station, so a load counts as a replacement
      // only below the store, and only once the store is ready and has lost.
      if (store_waits && lost_now != 0) begin
        if (is_load(
                i_dispatch
            ) && int'(u_rs.free_idx) < Depth - 1 &&
                TagWidth'(i_dispatch.rob_tag - head_q) > store_age)
          young_load_q[i_dispatch.rob_tag] <= 1'b1;
        if (is_load(
                i_dispatch_2
            ) && int'(u_rs.alloc_idx_2) < Depth - 1 &&
                TagWidth'(i_dispatch_2.rob_tag - head_q) > store_age)
          young_load_q[i_dispatch_2.rob_tag] <= 1'b1;
      end
      if (store_waits && lost && young_load_q[issue_tag]) begin
        young_load_q[issue_tag] <= 1'b0;
        if (passed_q != '1) passed_q <= passed_q + 1'b1;
      end
      if (store_taken && passed_q >= 2) taken_q <= 1'b1;
      // Staged and not accepted, or the watch would be over.
      held_q <= store_staged;
    end
  end
  // The cover task only: no dispatch takes the followed store's tag while it
  // is followed, so each sight of that tag is that store.
  always_comb begin
    if (i_rst_n && !flush && follow_q) begin
      a_watched_tag :
      assume (!(i_dispatch.valid && i_dispatch.rob_tag == store_tag_q) &&
              !(i_dispatch_2.valid && i_dispatch_2.rob_tag == store_tag_q));
    end
  end
  always_comb begin
    if (started && i_rst_n) begin
      c_last_row_lost_three : cover (row_q == RowWidth'(Depth - 1) && armed_q && lost_q == 3);
      c_lost_to_lane_wake :
      cover (waiting && lost && |i_b2b_lane_admitted && lane_woken[u_rs.issue_idx]);
      c_spared_then_issued : cover (spared_q && grant_row);
      c_issued_first : cover (waiting && lost_now == 0 && grant_row);
      // Two younger loads pass the store from reused rows. It is then
      // selected, held in the issue stage and accepted under its own tag.
      c_store_passed_held_accepted : cover (held_q && store_staged && u_rs.stage2_accept);
    end
  end
endmodule
