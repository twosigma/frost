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
// Check the production redirect and flush controllers with arbitrary issue
// traffic, commit events, reset, and checkpoint ownership.
module early_redirect_completion_formal #(
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_trap,
    input logic i_xret,
    input logic i_native_fence,
    input logic i_translation_flush,
    input logic i_commit_miss,
    input logic [1:0] i_correct_commit,
    input logic [riscv_pkg::NumCheckpoints-1:0] i_checkpoint_in_use,
    input logic [riscv_pkg::NumCheckpoints-1:0] i_checkpoint_younger_than_flush,
    input logic [riscv_pkg::NumCheckpoints-1:0][TagBits-1:0] i_checkpoint_owner_tag,
    input logic i_fatal_stop,
    input logic i_is_jalr,
    input logic i_taken,
    input logic [riscv_pkg::XLEN-1:0] i_target,
    input logic [TagBits-1:0] i_head,
    input riscv_pkg::rs_issue_t i_issue,
    input riscv_pkg::reorder_buffer_branch_update_t i_update,
    input riscv_pkg::reorder_buffer_commit_t i_commit,
    input riscv_pkg::reorder_buffer_commit_t i_commit_2,
    input logic [riscv_pkg::XLEN-1:0] i_fence_i_target_pc,
    // A mispredicted JAL staged at allocation (riscv_pkg::EarlyJalRecovery).
    input logic i_jal_launch,
    input logic i_jal_capture,
    input logic [riscv_pkg::NumCheckpoints-1:0] i_checkpoint_unresolved,
    input logic [TagBits-1:0] i_jal_tag,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_jal_checkpoint_id,
    input logic [riscv_pkg::XLEN-1:0] i_jal_pc,
    input logic [riscv_pkg::XLEN-1:0] i_jal_target,
    input logic i_jal_is_compressed,
    input logic i_jal_is_call
);
  logic trap_q, xret_q, fence_q, native_fence_q;
  logic early_active, early_pending, early_fire, backend, backend_next;
  logic full_flush, commit_pending, partial_flush, fetch_flush, after_head, jalr, jal;
  logic [TagBits-1:0] early_tag, backend_tag, flush_tag;
  logic [riscv_pkg::CheckpointIdWidth-1:0] checkpoint;
  logic ckpt_restore, ckpt_free, ckpt_free_2;
  logic [riscv_pkg::CheckpointIdWidth-1:0] ckpt_restore_id, ckpt_free_id, ckpt_free_id_2;
  logic [riscv_pkg::NumCheckpoints-1:0] ckpt_flush_free_mask;

  always_ff @(posedge i_clk) begin
    trap_q <= !i_rst && i_trap;
    xret_q <= !i_rst && i_xret;
    fence_q <= !i_rst && (i_native_fence || i_translation_flush);
    native_fence_q <= !i_rst && i_native_fence;
  end

  early_misprediction_recovery recovery (
      .i_clk,
      .i_rst,
      .i_fatal_stop,
      .i_branch_update(i_update),
      .i_rs_issue_int(i_issue),
      .i_is_jalr_issue(i_is_jalr),
      .i_branch_taken_resolved(i_taken),
      .i_branch_target_resolved(i_target),
      .i_fence_i_flush(fence_q),
      .i_active_fence_i_flush(native_fence_q),
      .i_mispredict_recovery_pending(commit_pending),
      .i_flush_all(full_flush),
      .i_flush_for_trap(trap_q),
      .i_flush_for_mret(xret_q),
      .i_trap_taken_reg(trap_q),
      .i_mret_taken_reg(xret_q),
      .i_jal_launch,
      .i_checkpoint_unresolved,
      .i_head_tag(i_head),
      .i_jal_capture,
      .i_jal_tag,
      .i_jal_checkpoint_id,
      .i_jal_pc,
      .i_jal_target,
      .i_jal_is_compressed,
      .i_jal_is_call,
      .o_early_mispredict_active(early_active),
      .o_early_mispredict_pending(early_pending),
      .o_early_mispredict_fire(early_fire),
      .o_early_backend_recovery_pending(backend),
      .o_early_backend_recovery_pending_next(backend_next),
      .o_early_backend_flush_tag(backend_tag),
      .o_early_mispredict_tag(early_tag),
      .o_early_mispredict_checkpoint_id(checkpoint),
      .o_early_mispredict_is_jalr(jalr),
      .o_early_mispredict_is_jal(jal)
  );

  misprediction_flush_controller flush_control (
      .i_clk,
      .i_rst,
      .i_rob_commit_misprediction_raw(i_commit_miss),
      .i_rob_commit_correct_branch_raw(i_correct_commit[0]),
      .i_rob_commit_comb(i_commit),
      .i_rob_commit_correct_branch_2_raw(i_correct_commit[1]),
      .i_rob_commit_comb_2(i_commit_2),
      .i_early_mispredict_active(early_active),
      .i_early_mispredict_pending(early_pending),
      .i_early_mispredict_fire(early_fire),
      .i_early_backend_recovery_pending(backend),
      .i_early_backend_recovery_pending_next(backend_next),
      .i_head_tag(i_head),
      .i_early_mispredict_tag(early_tag),
      .i_early_backend_flush_tag(backend_tag),
      .i_early_mispredict_checkpoint_id(checkpoint),
      .i_trap_taken_reg(trap_q),
      .i_mret_taken_reg(xret_q),
      .i_flush_for_trap(trap_q),
      .i_flush_for_mret(xret_q),
      .i_fence_i_flush(fence_q),
      .i_active_fence_i_flush(native_fence_q),
      .i_trap_taken(i_trap),
      .i_mret_taken(i_xret),
      .i_fence_class_flush_event(i_native_fence || i_translation_flush),
      .i_fence_i_target_pc,
      .i_checkpoint_in_use,
      .i_checkpoint_owner_tag,
      .i_checkpoint_younger_than_flush,
      .o_mispredict_recovery_pending(commit_pending),
      .o_fetch_flush(fetch_flush),
      .o_flush_en(partial_flush),
      .o_flush_tag(flush_tag),
      .o_flush_all(full_flush),
      .o_commit_recovery_flush_after_head(after_head),
      .o_checkpoint_restore(ckpt_restore),
      .o_checkpoint_restore_id(ckpt_restore_id),
      .o_checkpoint_flush_free_mask(ckpt_flush_free_mask),
      .o_checkpoint_free(ckpt_free),
      .o_checkpoint_free_id(ckpt_free_id),
      .o_checkpoint_free_2(ckpt_free_2),
      .o_checkpoint_free_id_2(ckpt_free_id_2)
  );

  // Passive observer for staged cold-JAL launches while older branch
  // checkpoints remain unresolved and live: tracks D+2 suppression to commit
  // recovery and D+4 early recovery of an older branch without adding
  // assumptions.
  logic [riscv_pkg::NumCheckpoints-1:0] f_jal_older_mask_q;
  logic [riscv_pkg::NumCheckpoints-1:0][TagBits-1:0] f_owner_q;
  logic [riscv_pkg::NumCheckpoints-1:0] f_older, f_live, f_same_owner;
  for (genvar k = 0; k < riscv_pkg::NumCheckpoints; k++) begin : gen_jal_owner
    assign f_older[k] = (i_checkpoint_owner_tag[k] - i_head) < (recovery.jal_q_tag - i_head);
    assign f_live[k] = i_checkpoint_in_use[k] && !ckpt_flush_free_mask[k] &&
        !(ckpt_free && ckpt_free_id == k) && !(ckpt_free_2 && ckpt_free_id_2 == k);
    assign f_same_owner[k] = f_live[k] && (i_checkpoint_owner_tag[k] == f_owner_q[k]);
  end
  logic [TagBits-1:0] f_jal_tag_q;
  logic [riscv_pkg::CheckpointIdWidth-1:0] f_jal_ckpt_q;
  logic f_jal_active_q;
  logic f_jal_d2_miss_q, f_jal_d2_miss_d3_q;
  logic [riscv_pkg::CheckpointIdWidth-1:0] f_d2_older_id_q;
  logic [TagBits-1:0] f_d2_older_tag_q;
  logic f_jal_done_d3_q;
  logic f_d4_commit_older_q, f_d4_early_older_q;
  logic [riscv_pkg::CheckpointIdWidth-1:0] f_d4_older_id_q;
  logic [TagBits-1:0] f_d4_older_tag_q;

  // A checkpoint number alone can refer to a younger branch. Keep the
  // original owner through issue, the update and any commit fallback.
  wire f_issue_older_owner = i_issue.has_checkpoint &&
      (i_issue.checkpoint_id < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints)) &&
      f_jal_older_mask_q[i_issue.checkpoint_id] && f_same_owner[i_issue.checkpoint_id] &&
      (i_issue.rob_tag == f_owner_q[i_issue.checkpoint_id]) &&
      (i_update.tag == f_owner_q[i_issue.checkpoint_id]);
  wire f_d2_older_mispredict = early_active && jal && !full_flush && i_issue.valid &&
      i_issue.is_branch_class && !i_issue.is_jal && f_issue_older_owner &&
      i_update.valid && i_update.mispredicted && (i_update.tag != early_tag) &&
      !i_checkpoint_younger_than_flush[i_issue.checkpoint_id];
  wire f_d3_jal_backend = backend && partial_flush && !full_flush && !after_head && f_jal_active_q;
  wire f_d4_commit_older = f_jal_done_d3_q && f_jal_d2_miss_d3_q && !full_flush &&
      i_commit_miss && i_commit.has_checkpoint && (i_commit.checkpoint_id == f_d2_older_id_q) &&
      (i_commit.tag == f_d2_older_tag_q) && f_jal_older_mask_q[f_d2_older_id_q] &&
      f_same_owner[f_d2_older_id_q];
  wire f_d4_early_older = f_jal_done_d3_q && !full_flush && early_fire && !recovery.jal_fire &&
      f_issue_older_owner && (i_update.tag != f_jal_tag_q);

  // A full flush in the redirect cycle already selects an older target.
  // An accepted redirect remembers its own tag until the next edge.
  logic reset_seen = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      reset_seen          <= 1'b1;
      f_jal_older_mask_q  <= '0;
      f_jal_tag_q         <= '0;
      f_jal_ckpt_q        <= '0;
      f_jal_active_q      <= 1'b0;
      f_jal_d2_miss_q     <= 1'b0;
      f_jal_d2_miss_d3_q  <= 1'b0;
      f_d2_older_id_q     <= '0;
      f_d2_older_tag_q    <= '0;
      f_jal_done_d3_q     <= 1'b0;
      f_d4_commit_older_q <= 1'b0;
      f_d4_early_older_q  <= 1'b0;
      f_d4_older_id_q     <= '0;
      f_d4_older_tag_q    <= '0;
    end else begin
      if (recovery.jal_fire) begin
        f_owner_q <= i_checkpoint_owner_tag;
        f_jal_older_mask_q <= f_older & f_live & i_checkpoint_unresolved &
            ~(riscv_pkg::NumCheckpoints'(1) << recovery.jal_q_checkpoint_id);
        f_jal_tag_q <= recovery.jal_q_tag;
        f_jal_ckpt_q <= recovery.jal_q_checkpoint_id;
      end else begin
        // Once a checkpoint leaves or changes owners it cannot rejoin this witness.
        f_jal_older_mask_q <= f_jal_older_mask_q & f_same_owner &
            ~(f_d3_jal_backend ? i_checkpoint_younger_than_flush : '0);
      end
      f_jal_active_q  <= early_active && jal && !full_flush;
      f_jal_d2_miss_q <= f_d2_older_mispredict;
      if (f_d2_older_mispredict) begin
        f_d2_older_id_q  <= i_issue.checkpoint_id;
        f_d2_older_tag_q <= i_update.tag;
      end
      f_jal_done_d3_q     <= f_d3_jal_backend;
      f_jal_d2_miss_d3_q  <= f_d3_jal_backend && f_jal_d2_miss_q;
      f_d4_commit_older_q <= f_d4_commit_older;
      f_d4_early_older_q  <= f_d4_early_older;
      if (f_d4_early_older) begin
        f_d4_older_id_q  <= i_issue.checkpoint_id;
        f_d4_older_tag_q <= i_update.tag;
      end
    end

    if (reset_seen && !i_rst && (early_pending || backend)) begin
      p_no_launch_during_recovery : assert (!early_fire);
    end
    if (reset_seen && !i_rst && early_active && !full_flush) begin
      p_redirect_flushes_fetch : assert (fetch_flush);
    end
    if (reset_seen && !i_rst && $past(!i_rst && early_active && !full_flush)) begin
      p_redirect_completes :
      assert (full_flush || (partial_flush && flush_tag == $past(early_tag)));
      if ($past(jal) && !full_flush && !after_head) begin
        p_jal_free_keeps_older_checkpoints :
        assert (ckpt_free && ckpt_free_id == $past(checkpoint));
      end
      c_jalr_partial : cover ($past(jalr) && !full_flush && partial_flush && !after_head);
      c_branch_partial :
      cover (!$past(jalr) && !$past(jal) && !full_flush && partial_flush && !after_head);
      c_jal_partial : cover ($past(jal) && !full_flush && partial_flush && !after_head);
      c_jal_with_older_live :
      cover (f_d3_jal_backend &&
             (|(f_jal_older_mask_q & f_same_owner & ~i_checkpoint_younger_than_flush)) &&
             ckpt_free && ckpt_free_id == f_jal_ckpt_q);
      c_older_commit : cover (after_head && !full_flush && $past(i_head != early_tag));
      c_trap : cover (full_flush && trap_q);
      c_xret : cover (full_flush && xret_q);
      c_native_fence : cover (full_flush && native_fence_q);
      c_translation : cover (full_flush && fence_q && !native_fence_q);
    end
    if (reset_seen && !i_rst && !full_flush && $past(
            !i_rst && backend && partial_flush && !full_flush && !after_head
        )) begin
      p_early_flush_mask_younger_only :
      assert (ckpt_flush_free_mask == $past(i_checkpoint_younger_than_flush));
    end
    if (reset_seen && !i_rst) begin
      c_older_d2_commit_fallback :
      cover (f_d4_commit_older_q && !full_flush && commit_pending && after_head && partial_flush &&
             flush_tag == f_d2_older_tag_q && ckpt_restore && ckpt_restore_id == f_d2_older_id_q);
      c_older_d4_early_recovery :
      cover (f_d4_early_older_q && !full_flush && early_active && !jal &&
             early_tag == f_d4_older_tag_q && checkpoint == f_d4_older_id_q && ckpt_restore &&
             ckpt_restore_id == f_d4_older_id_q);
    end
  end
endmodule
