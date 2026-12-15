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

// Four dual allocations fill the station while the FU is blocked. The two
// outside rows alone have ready operands. Refill 0 and 7 while 7 is staged.
// The branch at tag 10 is older than both the held load and the replacement.
logic [4:0] cycle = 0;
(* anyconst *) logic kill, immediate;
wire replace_now = !kill && immediate;
wire wake_replacement = !kill && !immediate && cycle == 10;
wire filling = cycle >= 1 && cycle <= 4;
wire refill = cycle == 7 || (kill && cycle == 10);
wire [4:0] first_tag = filling ? 5'(2 * cycle + 2) : cycle == 7 ? 5'd12 : 5'd11;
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
  a = packet(first_tag, cycle == 1, cycle == 10);
  // The original packet can retire with or without simultaneous refill.
  // A delayed replacement depends on an older producer until the next edge.
  b = packet(first_tag + 1'b1, cycle == 4 || cycle == 10 || (refill && replace_now), cycle == 10);
  if (cycle == 7) b.src1_tag = 2;
  a.valid = filling || refill;
  b.valid = a.valid;
  assume (i_rst_n == (cycle != 0));
  assume (!i_flush_all && i_flush_en == (kill && cycle == 9));
  assume (i_rob_head_tag == 0 && i_flush_tag == 10);
  assume (i_dispatch == a && i_dispatch_2 == b && i_intent_1 == a.valid);
  assume (i_cdb.valid == wake_replacement && !i_cdb_2.valid &&
      i_issue_cdb_valid == wake_replacement && !i_issue_cdb_2_valid);
  if (wake_replacement) assume (i_cdb.tag == 2 && i_issue_cdb_tag == 2 && !i_cdb.exception);
  assume (!i_repair_valid_1 && !i_repair_valid_2 && !i_repair_valid_3 &&
          !i_repair_valid_4 && !i_repair_valid_5 && !i_repair_valid_6);
  assume (i_b2b_lane_valid == 0 && i_b2b_lane_admitted == 0);
  assume (i_fu_ready == (cycle == 5 || cycle == 6 || (cycle == 9 && !kill) || cycle >= 11));
end
logic [7:0] history;
always_ff @(posedge i_clk) begin
  cycle <= cycle + 1'b1;
  if (!i_rst_n) history <= 0;
  else begin
    if (a.valid) begin
      p_two_slots : assert (!full_for_2 && free_idx != alloc_idx_2);
      if (refill) p_refill : assert (free_idx == 0 && alloc_idx_2 == 7);
    end
    if (cycle == 4) held <= b;
    if (cycle == 1) begin
      history[0] <= !any_ready;
      c_zero : cover (!any_ready);
    end
    if (cycle == 5) begin
      history[1] <= history[0] && &rs_valid && entry_ready_unranked == 8'h81 &&
          issue_fire && issue_idx == 0;
      c_both :
      cover (history[0] && &rs_valid && entry_ready_unranked == 8'h81 &&
          issue_fire && issue_idx == 0);
    end
    if (cycle == 6) begin
      history[2] <= history[1] && entry_ready_unranked == 8'h80 && issue_fire && issue_idx == 7;
      c_last : cover (history[1] && entry_ready_unranked == 8'h80 && issue_fire && issue_idx == 7);
    end
    if (cycle >= 7 && cycle <= 9) begin
      p_held :
      assert (stage2_valid && stage2_rob_tag == held.rob_tag &&
          stage2_op == held.op && stage2_imm == held.imm && stage2_use_imm == held.use_imm &&
          stage2_mem_size == held.mem_size && stage2_mem_signed == held.mem_signed &&
          stage2_mem_needs_lq && !stage2_mem_needs_sq && !stage2_is_fp_mem &&
          o_issue.src1_value == held.src1_value && o_issue.src2_value == held.src2_value);
    end
    if (cycle == 8) begin
      history[3] <= history[2] && rs_valid[7] && rs_rob_tag[7] == 13 && stage2_valid;
      c_rewrite : cover (history[2] && rs_valid[7] && rs_rob_tag[7] == 13 && stage2_valid);
    end
    if (cycle == 9) begin
      history[4] <= history[3] && (kill ? stage2_should_flush : stage2_accept);
      c_kill : cover (history[3] && stage2_should_flush);
      c_accept : cover (history[3] && stage2_accept);
    end
    if (cycle == 9 && replace_now) begin
      p_same_edge : assert (stage2_accept && issue_fire && issue_idx == 7 && rs_rob_tag[7] == 13);
      c_same_edge : cover (history[3] && stage2_accept && issue_fire && issue_idx == 7);
    end
    if (cycle == 10 && replace_now)
      p_replaced : assert (stage2_valid && stage2_rob_tag == 13 && !rs_valid[7]);
    if (cycle == 10 && !replace_now) begin
      p_retired : assert (!stage2_valid && (kill ? !rs_valid[7] : rs_valid[7]));
      if (kill) held <= b;
    end
    if (cycle == 11 && !replace_now) begin
      p_new_issue : assert (issue_fire && issue_idx == 7 && rs_rob_tag[7] == (kill ? 12 : 13));
      c_after_kill : cover (history[4] && kill && issue_fire && issue_idx == 7);
      c_after_accept : cover (history[4] && !kill && issue_fire && issue_idx == 7);
    end
  end
end
