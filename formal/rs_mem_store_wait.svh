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

// The wait of a ready FP store in MEM_RS, in tomasulo_wrapper with its own
// back-to-back guard, INT_RS lanes and station parameters.
//
// The store waits from its first cycle with both operands resident until it
// is selected into the issue stage. Every flush ends the count, and a store
// that survives a partial flush starts another. Each lost issue removes one
// other row for good, and only a dispatch adds one. Everything dispatched
// during the wait is younger and stays in the ROB until the store retires,
// which leaves room for at most ReorderBufferDepth - 1 instructions.
localparam int unsigned WaitRows = riscv_pkg::MemRsDepth;
localparam int unsigned WaitRobOthers = riscv_pkg::ReorderBufferDepth - 1;
localparam int unsigned WaitBound = WaitRobOthers + (WaitRows - 1);
// The longest run of waiting cycles in which the issue port is not ready, and
// the cycles from the first waiting cycle to the selection, both included.
localparam int unsigned WaitStall = 4;
localparam int unsigned WaitCycles = (WaitBound + 1) * (WaitStall + 1);

// The watched row, sampled in reset, and the ROB room when a wait starts.
(* anyseq *) logic [$clog2(WaitRows)-1:0] wait_row_free;
(* anyseq *) logic [5:0] wait_room;
logic [$clog2(WaitRows)-1:0] wait_row;
wire wait_flush = speculative_flush_all || speculative_flush_en;
wire wait_ready = u_mem_rs.rs_valid[wait_row] && u_mem_rs.rs_src1_ready[wait_row] &&
    u_mem_rs.rs_src2_ready[wait_row] && u_mem_rs.gen_fp_store_track.fp_store_q[wait_row];
wire waiting = wait_ready && !wait_flush;
wire wait_grant = u_mem_rs.issue_fire;
wire wait_won = wait_grant && u_mem_rs.issue_idx == wait_row;
wire wait_lost = wait_grant && !wait_won;
wire [1:0] wait_alloc = 2'(u_mem_rs.dispatch_fire) + 2'(u_mem_rs.dispatch_fire_2);
wire [3:0] wait_others = 4'($countones(u_mem_rs.rs_valid & ~(WaitRows'(1) << wait_row)));

logic wait_started = 1'b0;
logic wait_armed_q;
logic [5:0] wait_lost_q, wait_room_q;
logic [7:0] wait_stall_q, wait_hold_q, wait_age_q;
wire [5:0] wait_lost_now = wait_armed_q ? wait_lost_q : '0;
wire [5:0] wait_room_now = wait_armed_q ? wait_room_q : wait_room;
wire [7:0] wait_stall_now = wait_armed_q ? wait_stall_q : '0;
wire [7:0] wait_age_now = wait_armed_q ? wait_age_q : '0;
always_ff @(posedge i_clk) begin
  wait_started <= 1'b1;
  if (!i_rst_n) begin
    wait_row     <= wait_row_free;
    wait_armed_q <= 1'b0;
    wait_lost_q  <= '0;
    wait_room_q  <= '0;
    wait_stall_q <= '0;
    wait_hold_q  <= '0;
    wait_age_q   <= '0;
  end else begin
    wait_armed_q <= waiting && !wait_won;
    wait_hold_q  <= (waiting && !mem_rs_fu_ready) ? wait_hold_q + 1'b1 : '0;
    if (waiting) begin
      wait_lost_q  <= wait_lost_now + 6'(wait_lost);
      wait_room_q  <= wait_room_now - 6'(wait_alloc);
      wait_stall_q <= wait_grant ? '0 : wait_stall_now + 1'b1;
      wait_age_q   <= wait_age_now + 1'b1;
    end
  end
end

// Dispatch checks room for the whole bundle, and slot 1's intent covers its
// admission. The ROB has room for the instructions that follow the store. The
// issue port comes back within WaitStall waiting cycles.
always_comb begin
  if (!wait_started) assume (!i_rst_n);
  if (i_rst_n && !wait_flush) begin
    if (mem_rs_dispatch.valid || mem_rs_dispatch_2.valid)
      a_wait_row_1 : assume (o_mem_rs_count < WaitRows);
    if (mem_rs_dispatch.valid && mem_rs_dispatch_2.valid)
      a_wait_row_2 : assume (o_mem_rs_count < WaitRows - 1);
    if (mem_rs_dispatch.valid) a_wait_intent_1 : assume (u_mem_rs.i_intent_1);
    if (mem_rs_dispatch_2.valid)
      a_wait_intent_2 : assume (u_mem_rs.i_intent_1 == mem_rs_dispatch.valid);
  end
  a_wait_room : assume (wait_room <= 6'(WaitRobOthers));
  if (i_rst_n && waiting) begin
    a_wait_younger : assume (6'(wait_alloc) <= wait_room_now);
    if (wait_hold_q == 8'(WaitStall)) a_wait_port_returns : assume (mem_rs_fu_ready);
  end
end

wire [7:0] wait_ledger = 8'(wait_lost_q) + 8'(wait_others) + 8'(wait_room_q);
always_comb begin
  if (wait_started) begin
    i_wait_count : assert (o_mem_rs_count == $countones(u_mem_rs.rs_valid));
    i_wait_hold : assert (wait_hold_q <= 8'(WaitStall));
    if (wait_armed_q) begin
      i_wait_sticky : assert (wait_ready);
      i_wait_ledger : assert (wait_ledger <= 8'(WaitBound));
      i_wait_stall : assert (wait_stall_q <= wait_hold_q);
      i_wait_cycles : assert (wait_age_q <= 8'(wait_lost_q) * 8'(WaitStall + 1) + wait_stall_q);
      p_wait_lost : assert (wait_lost_q <= 6'(WaitBound));
    end
    if (waiting) begin
      // FP work closes admission while the store waits beside another row.
      if (!fp_all_idle && wait_others != 0) p_wait_guard : assert (!int_b2b_allow_next);
      // A ready port always issues, and after WaitBound losses, or in the last
      // cycle of the bound, the store wins.
      if (mem_rs_fu_ready && u_mem_rs.can_issue_to_stage2) p_wait_port : assert (wait_grant);
      if (wait_lost_now == 6'(WaitBound) && wait_grant) p_wait_bound : assert (wait_won);
      if (i_rst_n && wait_age_now == 8'(WaitCycles - 1)) p_wait_cycles : assert (wait_won);
    end
  end
end

// FP work overlaps the waiting store, then stops, and the whole cooldown
// passes before the store is selected. Loads dispatched during the wait into
// lower rows, and woken by an admitted lane after the guard reopens, are
// selected ahead of it.
wire wait_lane_win = wait_lost && (u_mem_rs.issue_src1_b2b_0 || u_mem_rs.issue_src1_b2b_1);
logic wait_closed_q, wait_reopened_q, wait_passed_q, wait_steady_q;
logic [WaitRows-1:0] wait_young_q;
always_ff @(posedge i_clk) begin
  if (!i_rst_n || !waiting || wait_won) begin
    wait_closed_q   <= 1'b0;
    wait_reopened_q <= 1'b0;
    wait_passed_q   <= 1'b0;
    wait_steady_q   <= 1'b1;
    wait_young_q    <= '0;
  end else begin
    wait_closed_q <= wait_closed_q || fp_mem_contention;
    if (wait_closed_q && int_b2b_allow_q) begin
      wait_reopened_q <= 1'b1;
      if (wait_lane_win && wait_young_q[u_mem_rs.issue_idx]) wait_passed_q <= 1'b1;
    end
    // Every cycle of the wait so far went to another row.
    wait_steady_q <= wait_steady_q && wait_lost;
    if (wait_lost) wait_young_q[u_mem_rs.issue_idx] <= 1'b0;
    if (u_mem_rs.dispatch_fire)
      wait_young_q[u_mem_rs.free_idx] <= mem_rs_dispatch.mem_needs_lq &&
          !mem_rs_dispatch.mem_needs_sq;
    if (u_mem_rs.dispatch_fire_2)
      wait_young_q[u_mem_rs.alloc_idx_2] <= mem_rs_dispatch_2.mem_needs_lq &&
          !mem_rs_dispatch_2.mem_needs_sq;
  end
end
always_comb begin
  if (wait_started && i_rst_n) begin
    c_wait_reopened : cover (waiting && wait_reopened_q);
    c_wait_passed : cover (wait_passed_q && wait_won);
    c_wait_steady : cover (wait_passed_q && wait_steady_q && wait_won);
  end
end
