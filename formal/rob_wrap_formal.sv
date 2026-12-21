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

// Start at reset and retire 29 ordinary results before a cut at tag 31
// or tag 0. Both cases keep older work and reuse the first two killed tags.
module rob_wrap_formal (
    input logic i_clk,
    input logic i_wrap,
    input logic [62:0] i_target
);
  logic [5:0] cycle = '0;
  logic wrap;
  logic [63:0] target;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    if (cycle == 0) begin
      wrap   <= i_wrap;
      target <= {i_target, 1'b0};
    end
  end
  wire [4:0] branch_tag = wrap ? 5'd0 : 5'd31;
  wire [4:0] reuse_tag = branch_tag + 1'b1;
  wire branch_alloc = cycle == (wrap ? 19 : 18);
  wire [31:0] survivors = wrap ? 32'he0000001 : 32'he0000000;
  riscv_pkg::reorder_buffer_alloc_req_t first, second;
  riscv_pkg::reorder_buffer_cdb_write_t result, result2;
  riscv_pkg::reorder_buffer_branch_update_t update;
  riscv_pkg::reorder_buffer_alloc_resp_t alloc, alloc2;
  riscv_pkg::reorder_buffer_commit_t commit, commit2;
  logic [31:0] live;
  logic [ 5:0] count;
  logic [ 4:0] head;

  always_comb begin
    first = '0;
    first.alloc_valid = (cycle >= 1 && cycle <= 15) || (cycle >= 17 && cycle <= 20) || cycle == 24;
    first.pc = 64'(cycle - 1'b1) << 3;
    case (cycle)
      17: first.pc = 116;
      18: first.pc = 124;
      19: first.pc = 128;
      20: first.pc = wrap ? 132 : 136;
      24: first.pc = target;
      default: ;
    endcase
    first.link_addr = first.pc + 4;
    first.is_branch = branch_alloc;
    first.branch_target = target;
    second = '0;
    second.alloc_valid = (cycle >= 1 && cycle <= 14) || cycle == 17 ||
        (cycle == 19 && !wrap) || (cycle == 20 && wrap) || cycle == 24;
    second.pc = first.link_addr;
    second.link_addr = second.pc + 4;

    result = '0;
    result.valid = (cycle >= 2 && cycle <= 16) || cycle == 25 || (cycle == 26 && wrap) ||
        cycle == 29;
    result.tag = 5'((cycle - 2) << 1);
    if (cycle == 25) result.tag = 29;
    if (cycle == 26) result.tag = 31;
    if (cycle == 29) result.tag = reuse_tag;
    result2 = '0;
    result2.valid = (cycle >= 2 && cycle <= 15) || cycle == 25 || cycle == 29;
    result2.tag = result.tag + 1'b1;

    update = '0;
    update.valid = cycle == 21;
    update.tag = branch_tag;
    update.mispredicted = 1'b1;
    update.taken = 1'b1;
    update.target = target;
  end

  reorder_buffer dut (
      .i_clk,
      .i_rst_n(cycle != 0),
      .i_alloc_req(first),
      .i_alloc_req_2(second),
      .o_alloc_resp(alloc),
      .o_alloc_resp_2(alloc2),
      .i_cdb_write(result),
      .i_cdb_write_2(result2),
      .i_cdb_match_tag(result.tag),
      .i_cdb_match_tag_2(result2.tag),
      .i_branch_update(update),
      .i_checkpoint_valid(branch_alloc),
      .i_checkpoint_id('0),
      .i_early_recovery_en(cycle == 22),
      .i_early_recovery_tag(branch_tag),
      .i_flush_en(cycle == 23),
      .i_flush_tag(branch_tag),
      .i_flush_all(1'b0),
      .i_flush_after_head_commit(1'b0),
      .i_widen_commit_ok(1'b1),
      .i_commit_hold(1'b0),
      .i_result_held('0),
      .i_replay_set_mask('0),
      .i_store_complete_valid(1'b0),
      .i_store_complete_tag('0),
      .i_sq_committed_empty(1'b1),
      .i_fence_i_sync_done(1'b0),
      .i_csr_done(1'b0),
      .i_trap_taken(1'b0),
      .i_mret_done(1'b0),
      .i_mepc('0),
      .i_sepc('0),
      .i_dpc('0),
      .i_interrupt_pending(1'b0),
      .i_priv(2'b11),
      .i_counter_blocked('0),
      .i_stimecmp_blocked(1'b0),
      .i_sret_illegal(1'b0),
      .i_sfence_illegal(1'b0),
      .i_wfi_illegal(1'b0),
      .i_priv_is_u(1'b0),
      .i_debug_mode(1'b0),
      .i_mcounteren('0),
      .i_mstatus_fs_off(1'b0),
      .i_frm('0),
      .i_sfence_cap_valid(1'b0),
      .i_sfence_cap_tag('0),
      .i_sfence_cap_data('0),
      .i_bypass_tag_1('0),
      .i_bypass_tag_2('0),
      .i_bypass_tag_3('0),
      .i_bypass_tag_4('0),
      .i_bypass_tag_5('0),
      .i_bypass_tag_6('0),
      .o_commit_comb(commit),
      .o_commit_comb_2(commit2),
      .o_count(count),
      .o_head_tag(head),
      .o_entry_valid(live)
  );

  logic recovered, retired;
  always @(posedge i_clk) begin
    if (cycle == 0) begin
      recovered <= 0;
      retired   <= 0;
    end else begin
      if (first.alloc_valid) p_slot1 : assert (alloc.alloc_ready);
      if (second.alloc_valid) p_slot2 : assert (alloc2.alloc_ready);
      if (cycle == 23) p_before : assert (head == 29 && live == 32'he0000007 && count == 6);
      if (cycle == 24) begin
        p_survive : assert (head == 29 && live == survivors && count == (wrap ? 4 : 3));
        p_reuse : assert (alloc.alloc_tag == reuse_tag && alloc2.alloc_tag == reuse_tag + 1'b1);
      end
      if (cycle >= 25 && commit.valid && commit.tag == branch_tag) begin
        p_branch : assert (commit.is_branch && commit.has_checkpoint && commit.early_recovered);
        recovered <= 1;
      end
      if (cycle >= 25 && commit.valid && commit.tag == reuse_tag) begin
        p_redirect : assert (recovered && commit.pc == target);
        p_pair :
        assert (commit2.valid && commit2.tag == reuse_tag + 1'b1 && commit2.pc == target + 4);
        retired <= 1;
      end
      if (cycle == 32) begin
        p_drained : assert (retired && count == 0 && live == '0);
        c_cut_before_wrap : cover (!wrap && recovered && retired && target != 128);
        c_cut_after_wrap : cover (wrap && recovered && retired && target != 132);
      end
    end
  end
endmodule
