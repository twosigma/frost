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

// Both schedules start at reset, resolve a conditional branch at cycle 21
// and keep older work through early recovery and the following partial flush.
module rob_wrap_formal #(
    parameter bit Successors = 1'b0
) (
    input logic i_clk,
    input logic i_wrap,
    input logic i_straddle,
    input logic i_swap,
    input logic [62:0] i_target,
    input logic [63:0] i_data
);
  logic [5:0] cycle = '0;
  logic wrap, straddle;
  logic [63:0] target, data;
  always_ff @(posedge i_clk) begin
    cycle <= cycle + 1'b1;
    if (cycle == 0) begin
      wrap <= i_wrap;
      straddle <= Successors && !i_wrap && i_straddle;
      target <= {i_target, 1'b0};
      data <= i_data;
    end
  end
  wire [4:0] branch_tag = wrap ? 5'd0 : straddle ? 5'd30 : 5'd31;
  wire [4:0] reuse_tag = branch_tag + 1'b1;
  wire branch_alloc = cycle == (Successors ? 17 : wrap ? 19 : 18);
  riscv_pkg::reorder_buffer_alloc_req_t first, second;
  riscv_pkg::reorder_buffer_cdb_write_t result, result2;
  riscv_pkg::reorder_buffer_branch_update_t update;
  riscv_pkg::reorder_buffer_alloc_resp_t alloc, alloc2;
  riscv_pkg::reorder_buffer_commit_t commit, commit2;
  logic [31:0] live, done;
  logic [63:0] bypass, bypass2;
  logic [5:0] count;
  logic [4:0] head;

  always_comb begin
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
      .i_bypass_tag_1(reuse_tag),
      .i_bypass_tag_2(reuse_tag + 1'b1),
      .o_bypass_value_1(bypass),
      .o_bypass_value_2(bypass2),
      .i_bypass_tag_3('0),
      .i_bypass_tag_4('0),
      .i_bypass_tag_5('0),
      .i_bypass_tag_6('0),
      .o_commit_comb(commit),
      .o_commit_comb_2(commit2),
      .o_count(count),
      .o_head_tag(head),
      .o_entry_valid(live),
      .o_entry_done(done)
  );

  always @(posedge i_clk) begin
    if (first.alloc_valid) p_slot1 : assert (alloc.alloc_ready);
    if (second.alloc_valid) p_slot2 : assert (alloc2.alloc_ready);
  end

  if (!Successors) begin : gen_pair
    wire [31:0] survivors = wrap ? 32'he0000001 : 32'he0000000;
    always_comb begin
      first = '0;
      first.alloc_valid = (cycle >= 1 && cycle <= 15) ||
          (cycle >= 17 && cycle <= 20) || cycle == 24;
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

      first.is_branch = branch_alloc;
      first.branch_target = target;
    end

    logic recovered, retired;
    always @(posedge i_clk) begin
      if (cycle == 0) begin
        recovered <= 0;
        retired   <= 0;
      end else begin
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
  end else begin : gen_successors
    // Retire 0..26. Leave 27 waiting so the two older broadcasts at 28
    // and 29 and all twelve redirected results have to survive in storage.
    wire [63:0] branch_pc = wrap ? 128 : straddle ? 120 : 124;
    wire redirect = cycle >= 24 && cycle <= 29;
    wire [4:0] offset = 5'((cycle - 24) << 1);
    always_comb begin
      first = '0;
      second = '0;
      first.alloc_valid = (cycle >= 1 && cycle <= 15) || (cycle == 16 && !straddle) ||
          (cycle >= 17 && cycle <= 19) || redirect;
      second.alloc_valid = (cycle >= 1 && cycle <= 15) || (cycle == 16 && wrap) ||
          cycle == 18 || cycle == 19 || redirect;
      first.pc = 64'(cycle - 1'b1) << 3;
      if (branch_alloc) first.pc = branch_pc;
      if (cycle == 18 || cycle == 19) first.pc = branch_pc + (cycle == 18 ? 4 : 12);
      if (redirect) first.pc = target + (64'(offset) << 2);
      first.link_addr = first.pc + 4;
      first.is_branch = branch_alloc;
      first.branch_target = target;
      first.dest_valid = redirect;
      first.dest_reg = offset + 1'b1;
      second.pc = first.link_addr;
      second.link_addr = second.pc + 4;
      second.dest_valid = redirect;
      second.dest_reg = offset + 5'd2;
    end

    // Distinguish the redirected results from the first trip around the
    // ring and from the complemented wrong-path values. Either lane can
    // carry each broadcast, independently at every edge.
    wire [63:0] payload = cycle >= 27 && cycle <= 32 ? data ^ 64'd32 : data;
    riscv_pkg::reorder_buffer_cdb_write_t a, b;
    always_comb begin
      a = '0;
      b = '0;
      a.valid = cycle >= 3 && cycle <= 16;
      b.valid = cycle >= 3 && cycle <= 15;
      a.tag = 5'((cycle - 3) << 1);
      b.tag = a.tag + 1'b1;
      if (cycle == 22 || cycle == 23) begin
        // An older result beside a younger one on each recovery edge.
        a.valid = 1;
        a.tag   = cycle == 22 ? 28 : 29;
        b.valid = 1;
        b.tag   = reuse_tag + (cycle == 22 ? 5'd2 : 5'd3);
      end
      if (cycle == 24) begin
        // Both stale results collide with reallocation. One reports a
        // fault. Neither tag receives a broadcast in its LVT drain cycle.
        a.valid = 1;
        a.tag = reuse_tag;
        a.exception = 1;
        a.exc_cause = riscv_pkg::exc_cause_t'(riscv_pkg::ExcIllegalInstr);
        b.valid = 1;
        b.tag = reuse_tag + 1'b1;
      end
      if (cycle == 25) begin
        a.valid = !straddle;
        a.tag   = 30;
        b.valid = wrap;
        b.tag   = 31;
      end
      if (cycle >= 27 && cycle <= 32) begin
        // Complete pairs 1..5 before pair 0. All are at least two
        // cycles past allocation, including the last pair at 29.
        a.valid = 1;
        a.tag   = cycle == 32 ? reuse_tag : reuse_tag + 5'((cycle - 26) << 1);
        b.valid = 1;
        b.tag   = a.tag + 1'b1;
      end
      if (cycle == 33) begin
        a.valid = 1;
        a.tag   = 27;
      end
      a.value = (cycle == 24 ? ~data : payload) ^ 64'(a.tag);
      b.value = (cycle >= 22 && cycle <= 24 ? ~data : payload) ^ 64'(b.tag);
      result  = i_swap ? b : a;
      result2 = i_swap ? a : b;
    end

    // Count architectural instructions from zero. A recovered branch
    // changes the next PC, but its tag is followed by the next ring index.
    wire  [5:0] cut = wrap ? 32 : straddle ? 30 : 31;
    wire  [5:0] kept = cut - 27 + 1;
    wire  [5:0] total = cut + 1 + 12;
    logic [5:0] retired;
    function automatic logic matches_commit(input riscv_pkg::reorder_buffer_commit_t item,
                                            input logic [5:0] index);
      logic [63:0] pc;
      pc = index <= cut ? 64'(index) * 4 : target + 64'(index - cut - 1'b1) * 4;
      if (item.tag != index[4:0] || item.pc != pc || item.exception) return 0;
      if (index == cut)
        return item.is_branch && item.has_checkpoint && item.early_recovered &&
            item.misprediction && item.branch_taken && item.redirect_pc == target;
      return !item.is_branch && !item.early_recovered && item.dest_valid == (index > cut) &&
          (index <= cut || item.dest_reg == 5'(index - cut)) &&
          item.value == (data ^ 64'(index[4:0]) ^ (index > cut ? 64'd32 : 64'd0));
    endfunction

    function automatic logic [31:0] pair_mask(input logic [4:0] tag);
      return (32'd1 << tag) | (32'd1 << (tag + 1'b1));
    endfunction

    wire [31:0] survivors = wrap ? 32'hf8000001 : straddle ? 32'h78000000 : 32'hf8000000;
    wire [31:0] reclaimed = pair_mask(reuse_tag);
    wire [31:0] killed = reclaimed | pair_mask(reuse_tag + 5'd2);
    logic [31:0] allocated, completed, drain;
    wire [31:0] broadcasts = (result.valid ? 32'd1 << result.tag : '0) |
        (result2.valid ? 32'd1 << result2.tag : '0);
    wire [31:0] dispatched = (first.alloc_valid ? 32'd1 << alloc.alloc_tag : '0) |
        (second.alloc_valid ? 32'd1 << alloc2.alloc_tag : '0);

    // Record the actual recovery, both colliding writes, the wait for a
    // fresh completion and retirement of that pair before witnessing drain.
    wire [31:0] early_writes = (32'd1 << 28) | (32'd1 << (reuse_tag + 5'd2));
    wire [31:0] flush_writes = (32'd1 << 29) | (32'd1 << (reuse_tag + 5'd3));
    logic early, cut_seen, collision, waiting, woken, recovered, redirected;
    wire finished = redirected && retired == total && live == '0 && count == 0 &&
        target != branch_pc + 4;
    always @(posedge i_clk) begin
      if (cycle == 0) begin
        retired <= 0;
        drain <= '0;
        allocated <= '0;
        completed <= '0;
        early <= 0;
        cut_seen <= 0;
        collision <= 0;
        waiting <= 0;
        woken <= 0;
        recovered <= 0;
        redirected <= 0;
      end else begin
        drain <= dispatched;
        p_drain_window : assert ((broadcasts & drain) == 0);
        p_distinct : assert (!result.valid || !result2.valid || result.tag != result2.tag);
        p_head : assert (head == retired[4:0]);
        if (commit.valid) p_first : assert (matches_commit(commit, retired));
        if (commit2.valid)
          p_second : assert (commit.valid && matches_commit(commit2, retired + 1'b1));
        retired <= retired + 6'(commit.valid) + 6'(commit2.valid);

        if (cycle == 22)
          early <= broadcasts == early_writes && (live & early_writes) == early_writes &&
              (done & early_writes) == 0;
        if (cycle == 23) begin
          p_before : assert (head == 27 && live == (survivors | killed) && count == kept + 4);
          p_early : assert (done[28] && done[reuse_tag+5'd2] && done[branch_tag]);
          cut_seen <= early && head == 27 && live == (survivors | killed) &&
              (done & early_writes) == early_writes && broadcasts == flush_writes;
        end
        if (cycle == 24) begin
          p_survive : assert (head == 27 && live == survivors && count == kept);
          p_older : assert (done[28] && done[29] && done[branch_tag]);
          collision <= cut_seen && live == survivors && done[29] && dispatched == reclaimed &&
              broadcasts == reclaimed && (result.exception || result2.exception);
        end
        if (redirect) begin
          p_allocate :
          assert (first.alloc_valid && second.alloc_valid &&
              alloc.alloc_tag == reuse_tag + offset &&
              alloc2.alloc_tag == reuse_tag + offset + 1'b1 &&
              (dispatched & live) == 0);
          allocated <= allocated | dispatched;
        end
        // Count only writes to allocated successors. The two
        // stale writes on the allocation edge must leave the pair clean.
        if (cycle >= 24 && cycle <= 33) begin
          p_window : assert (live == (survivors | allocated) && head == 27);
          p_wakeup : assert ((done & allocated) == completed);
          completed <= completed | (broadcasts & allocated);
        end
        if (cycle >= 25 && cycle <= 32) p_clean : assert (bypass == 0 && bypass2 == 0);
        if (cycle == 32)
          waiting <= collision && (live & reclaimed) == reclaimed && (done & reclaimed) == 0 &&
              broadcasts == reclaimed && !result.exception && !result2.exception;
        if (cycle == 33) begin
          p_ready : assert (completed == allocated && count == kept + 12);
          woken <= waiting && (done & reclaimed) == reclaimed && completed == allocated;
        end
        if (commit.valid && retired == cut)
          recovered <= commit.tag == branch_tag && commit.is_branch && commit.has_checkpoint &&
              commit.early_recovered && commit.redirect_pc == target;
        if (retired > cut && retired < total) begin
          p_retire_pair :
          assert (commit.valid && commit2.valid && done[commit.tag] && done[commit2.tag]);
          if (retired == cut + 1)
            redirected <= recovered && woken && commit.valid && commit2.valid &&
                commit.tag == reuse_tag &&
                commit2.tag == reuse_tag + 1'b1 && commit.pc == target && commit2.pc == target + 4;
        end
        if (cycle == 43) begin
          p_drained : assert (redirected && retired == total && live == 0 && count == 0);
          c_pair_across_wrap : cover (finished && branch_tag == 30);
          c_before_wrap : cover (finished && branch_tag == 31);
          c_after_wrap : cover (finished && branch_tag == 0);
        end
      end
    end
  end
endmodule
