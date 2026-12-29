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

// Only rows 0 and 7 are ready after the fill. Refill both while 7 is staged.
// On the kill path, load 10 goes to row 6 alongside branch 11 (outside
// this station). Load 12 takes row 7 on the next cycle. After recovery,
// tags 12 and 13 are available again. The other paths use four pairs.
logic [4:0] cycle = 0;
(* anyconst *) logic kill, immediate;
wire replace_now = !kill && immediate;
wire wake_replacement = !kill && !immediate && cycle == 11;
wire filling = cycle >= 1 && cycle <= 4;
wire refill = cycle == 8 || (kill && cycle == 11);
localparam logic [4:0] BranchTag = 5'd11;
wire last_load = kill && cycle == 5;
wire [4:0] first_tag = filling ? 5'(2 * cycle + 2) : cycle == 8 ? (kill ? 5'd13 : 5'd12) : 5'd12;
wire [4:0] replacement_tag = kill ? 5'd14 : 5'd13;
function automatic riscv_pkg::rs_dispatch_t packet(input logic [4:0] tag, input logic ready,
                                                   input logic fresh);
  riscv_pkg::rs_dispatch_t pkt;
  begin
    pkt = '0;
    pkt.valid = 1;
    pkt.rs_type = riscv_pkg::RS_MEM;
    pkt.op = riscv_pkg::LOAD;
    pkt.mem_needs_lq = 1;
    pkt.mem_size = riscv_pkg::MEM_SIZE_DOUBLE;
    pkt.mem_signed = tag[0];
    pkt.rob_tag = tag;
    pkt.imm = 64'(tag) * 8;
    pkt.use_imm = 1;
    pkt.src1_tag = 1;
    pkt.src1_ready = ready;
    pkt.src2_ready = 1;
    pkt.src1_value = (fresh ? 64'h80002000 : 64'h80001000) + 64'(tag) * 8;
    pkt.src2_value = 64'h9000 + 64'(tag);
    packet = pkt;
  end
endfunction
riscv_pkg::rs_dispatch_t a, b, held;
always_comb begin
  a = packet(first_tag, cycle == 1 || last_load, cycle == 11);
  // The original packet can retire with or without simultaneous refill.
  // A delayed replacement depends on an older producer until the next edge.
  b = packet(first_tag + 1'b1, cycle == 4 || cycle == 11 || (refill && replace_now), cycle == 11);
  if (cycle == 8) b.src1_tag = 2;
  a.valid = filling || last_load || refill;
  b.valid = a.valid && !last_load && !(kill && cycle == 4);
  assume (i_rst_n == (cycle != 0));
  assume (!i_flush_all && i_flush_en == (kill && cycle == 10));
  assume (i_rob_head_tag == 0 && i_flush_tag == BranchTag);
  assume (i_dispatch == a && i_dispatch_2 == b && i_intent_1 == a.valid);
  assume (i_cdb.valid == wake_replacement && !i_cdb_2.valid &&
      i_issue_cdb_valid == wake_replacement && !i_issue_cdb_2_valid);
  if (wake_replacement) assume (i_cdb.tag == 2 && i_issue_cdb_tag == 2 && !i_cdb.exception);
  assume (!i_repair_valid_1 && !i_repair_valid_2 && !i_repair_valid_3 &&
          !i_repair_valid_4 && !i_repair_valid_5 && !i_repair_valid_6);
  assume (i_b2b_lane_valid == 0 && i_b2b_lane_admitted == 0);
  assume (i_fu_ready == (cycle == 6 || cycle == 7 || (cycle == 10 && !kill) || cycle >= 12));
end
logic [7:0] history;
always_ff @(posedge i_clk) begin
  cycle <= cycle + 1'b1;
  if (!i_rst_n) history <= 0;
  else begin
    if (kill) begin
      p_branch_tag_reserved :
      assert ((!i_dispatch.valid || i_dispatch.rob_tag != BranchTag) &&
              (!i_dispatch_2.valid || i_dispatch_2.rob_tag != BranchTag));
    end
    if (last_load) begin
      p_last_slot : assert (!full && full_for_2 && free_idx == 7);
      held <= a;
    end
    if (b.valid) begin
      p_two_slots : assert (!full_for_2 && free_idx != alloc_idx_2);
      if (refill) p_refill : assert (free_idx == 0 && alloc_idx_2 == 7);
    end
    if (!kill && cycle == 4) held <= b;
    if (cycle == 1) begin
      history[0] <= !any_ready;
      c_zero : cover (!any_ready);
    end
    if (cycle == 6) begin
      history[1] <= history[0] && &rs_valid && entry_ready_unranked == 8'h81 &&
          issue_fire && issue_idx == 0;
      c_both :
      cover (history[0] && &rs_valid && entry_ready_unranked == 8'h81 &&
          issue_fire && issue_idx == 0);
    end
    if (cycle == 7) begin
      history[2] <= history[1] && entry_ready_unranked == 8'h80 && issue_fire && issue_idx == 7;
      c_last : cover (history[1] && entry_ready_unranked == 8'h80 && issue_fire && issue_idx == 7);
    end
    if (cycle >= 8 && cycle <= 10) begin
      p_held :
      assert (stage2_valid && stage2_rob_tag == held.rob_tag &&
          stage2_op == held.op && stage2_imm == held.imm && stage2_use_imm == held.use_imm &&
          stage2_mem_size == held.mem_size && stage2_mem_signed == held.mem_signed &&
          stage2_mem_needs_lq && !stage2_mem_needs_sq && !stage2_is_fp_mem &&
          o_issue.src1_value == held.src1_value && o_issue.src2_value == held.src2_value);
    end
    if (cycle == 9) begin
      history[3] <= history[2] && rs_valid[7] && rs_rob_tag[7] == replacement_tag && stage2_valid;
      c_rewrite :
      cover (history[2] && rs_valid[7] && rs_rob_tag[7] == replacement_tag && stage2_valid);
    end
    if (cycle == 10) begin
      history[4] <= history[3] && (kill ? stage2_should_flush : stage2_accept);
      c_kill : cover (history[3] && stage2_should_flush);
      c_accept : cover (history[3] && stage2_accept);
    end
    if (cycle == 10 && replace_now) begin
      p_same_edge : assert (stage2_accept && issue_fire && issue_idx == 7 && rs_rob_tag[7] == 13);
      c_same_edge : cover (history[3] && stage2_accept && issue_fire && issue_idx == 7);
    end
    if (cycle == 11 && replace_now)
      p_replaced : assert (stage2_valid && stage2_rob_tag == 13 && !rs_valid[7]);
    if (cycle == 11 && !replace_now) begin
      p_retired : assert (!stage2_valid && (kill ? !rs_valid[7] : rs_valid[7]));
      if (kill) held <= b;
    end
    if (cycle == 12 && !replace_now) begin
      p_new_issue : assert (issue_fire && issue_idx == 7 && rs_rob_tag[7] == 13);
      c_after_kill : cover (history[4] && kill && issue_fire && issue_idx == 7);
      c_after_accept : cover (history[4] && !kill && issue_fire && issue_idx == 7);
    end
  end
end
