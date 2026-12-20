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

// The leaf receives redundant registered signals from the CPU. Keep each
// producer obligation in one place, then check it on the connected inputs.
module flush_inputs (
    input logic i_clk,
    input logic i_rst,
    input logic i_trap_taken,
    input logic i_mret_taken,
    input logic i_fence_class_flush_event,
    input logic trap_taken_reg,
    input logic mret_taken_reg,
    input logic fence_i_flush,
    input logic flush_for_trap,
    input logic flush_for_mret,
    input logic active_fence_i_flush,
    input logic early_mispredict_active,
    input logic early_mispredict_pending,
    input logic early_backend_recovery_pending,
    input logic i_early_backend_recovery_pending_next,
    input logic mispredict_recovery_pending,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_backend_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_mispredict_tag
);
  logic seen = 0;
  logic [2:0] pulses;
  logic backend;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag;
  wire pulse_match = {trap_taken_reg, mret_taken_reg, fence_i_flush} == pulses;
  wire aliases = {flush_for_trap, flush_for_mret} == {trap_taken_reg, mret_taken_reg};
  wire active = early_mispredict_active == (early_mispredict_pending &&
      !mispredict_recovery_pending && !trap_taken_reg && !mret_taken_reg && !active_fence_i_flush);
  wire next_match = i_early_backend_recovery_pending_next ==
      (early_mispredict_active && !(flush_for_trap || flush_for_mret || fence_i_flush));
  always @(posedge i_clk) begin
    seen <= 1;
    pulses <= i_rst ? 3'b0 : {i_trap_taken, i_mret_taken, i_fence_class_flush_event};
    backend <= !i_rst && i_early_backend_recovery_pending_next;
    tag <= early_mispredict_tag;
`ifndef CONNECTED_RECOVERY
    if (!seen) a_reset : assume (i_rst);
`endif
    if (seen && !i_rst) begin
`ifdef CONNECTED_RECOVERY
      p_pulses : assert (pulse_match);
      p_aliases : assert (aliases);
      p_active : assert (active);
      p_next : assert (next_match);
      p_backend : assert (early_backend_recovery_pending == backend);
      if (early_backend_recovery_pending) p_tag : assert (early_backend_flush_tag == tag);
`else
      a_pulses : assume (pulse_match);
      a_aliases : assume (aliases);
      a_active : assume (active);
      a_next : assume (next_match);
      a_backend : assume (early_backend_recovery_pending == backend);
      if (early_backend_recovery_pending) a_tag : assume (early_backend_flush_tag == tag);
`endif
    end
  end
endmodule

bind misprediction_flush_controller flush_inputs sources (.*);

`ifndef CONNECTED_RECOVERY
// Binary counterparts of the simulation priority and copy checks. Also
// compare the pins used by the ROB and the checkpoint allocator.
module w3_flush_contract (
    input logic i_clk,
    input logic i_rst,
    input logic trap_taken_reg,
    input logic mret_taken_reg,
    input logic fence_i_flush,
    input logic early_mispredict_active,
    input logic early_backend_recovery_pending,
    input logic mispredict_recovery_pending,
    input logic i_early_mispredict_fire,
    input logic i_rob_commit_misprediction_raw,
    input logic commit_is_misprediction,
    input riscv_pkg::reorder_buffer_commit_t i_rob_commit_comb,
    input riscv_pkg::mispredict_commit_capture_t mispredict_commit_q,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_backend_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_flush_tag,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] early_mispredict_checkpoint_id,
    input logic restore_flush_all_q,
    input logic frontend_flush_all_q,
    input logic frontend_mispredict_pending_q,
    input logic o_flush_all,
    input logic o_flush_en,
    input logic o_flush_pipeline,
    input logic o_frontend_state_flush,
    input logic o_commit_recovery_flush_after_head,
    input logic o_flush_after_head,
    input logic o_checkpoint_restore,
    input logic o_checkpoint_restore_reclaim_all,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] o_checkpoint_restore_id,
    input logic [riscv_pkg::NumCheckpoints-1:0] checkpoint_in_use,
    input logic [riscv_pkg::NumCheckpoints-1:0] checkpoint_younger_than_flush,
    input logic [riscv_pkg::NumCheckpoints-1:0] o_checkpoint_flush_free_mask,
    input logic o_checkpoint_free,
    input logic o_checkpoint_free_2,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] o_checkpoint_free_id,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] o_checkpoint_free_id_2,
    input logic correct_branch_commit_checkpoint_live,
    input logic correct_branch_commit_checkpoint_live_2,
    input riscv_pkg::correct_branch_commit_capture_t correct_branch_commit_q,
    input riscv_pkg::correct_branch_commit_capture_t correct_branch_commit_q_2
);
  logic seen = 0;
  wire full = trap_taken_reg || mret_taken_reg || fence_i_flush;
  wire early = early_backend_recovery_pending;
  wire pending = mispredict_recovery_pending;
  wire commit_ck = pending && mispredict_commit_q.has_checkpoint;
  wire partial = !full && (early || pending);
  wire frontend = full || early_mispredict_active || pending;
  wire restore = !full && (early_mispredict_active || commit_ck);
  wire [riscv_pkg::ReorderBufferTagWidth-1:0] expected_tag =
      early ? early_backend_flush_tag : pending ? mispredict_commit_q.tag : '0;
  wire [riscv_pkg::CheckpointIdWidth-1:0] restore_id =
      full ? '0 : early_mispredict_active ? early_mispredict_checkpoint_id :
      mispredict_commit_q.checkpoint_id;

  always @(posedge i_clk) begin
    seen <= 1;
    if (seen && !i_rst) begin
      p_flush_all_is_the_pulse_or : assert (o_flush_all == full);
      p_flush_en_exact : assert (o_flush_en == partial);
      p_flush_tag_exact_when_enabled : assert (!partial || flush_tag == expected_tag);
      p_flush_tag_q_exact : assert (o_flush_tag == flush_tag);
      p_flush_pipeline_exact : assert (o_flush_pipeline == frontend);
      p_frontend_state_flush_exact : assert (o_frontend_state_flush == frontend);
      p_checkpoint_restore_exact : assert (o_checkpoint_restore == restore);
      if (restore || early_mispredict_active || commit_ck)
        p_checkpoint_restore_id_exact_where_observed :
        assert (o_checkpoint_restore_id == restore_id);
      p_restore_flush_copy_matches : assert (restore_flush_all_q == o_flush_all);
      p_frontend_flush_copy_matches : assert (frontend_flush_all_q == o_flush_all);
      p_frontend_mispredict_copy_matches : assert (frontend_mispredict_pending_q == pending);
      p_frontend_flush_matches_pipeline : assert (o_frontend_state_flush == o_flush_pipeline);

      if (o_flush_en) p_issued : assert (o_flush_tag == expected_tag);
      p_after :
      assert (o_commit_recovery_flush_after_head == $past(
          !i_rst && !o_flush_all && commit_is_misprediction
      ));
      p_after_copy : assert (o_flush_after_head == o_commit_recovery_flush_after_head);
      if (o_commit_recovery_flush_after_head)
        p_raw :
        assert ($past(
            !i_rst && !o_flush_all && i_rob_commit_misprediction_raw
        ) && (o_flush_en || o_flush_all));
      if (!early && !full && pending)
        p_retired_tag : assert (o_flush_en && o_flush_tag == $past(i_rob_commit_comb.tag));
      p_reclaim : assert (!o_checkpoint_restore_reclaim_all);
      p_mask :
      assert (o_checkpoint_flush_free_mask == $past(
          (i_rst || o_flush_all || !o_flush_en) ? '0 :
          (o_flush_after_head ? checkpoint_in_use : checkpoint_younger_than_flush)
      ));
      p_free :
      assert (o_checkpoint_free ==
          (!full && (early || commit_ck || correct_branch_commit_checkpoint_live)));
      if (o_checkpoint_free)
        p_free_id :
        assert (o_checkpoint_free_id == (early ? early_mispredict_checkpoint_id :
            commit_ck ? mispredict_commit_q.checkpoint_id : correct_branch_commit_q.checkpoint_id));
      p_free2 : assert (o_checkpoint_free_2 == (!full && correct_branch_commit_checkpoint_live_2));
      if (o_checkpoint_free_2)
        p_free2_id : assert (o_checkpoint_free_id_2 == correct_branch_commit_q_2.checkpoint_id);

      c_idle : cover (!frontend && !early);
      c_trap : cover (trap_taken_reg && !mret_taken_reg && !fence_i_flush);
      c_return : cover (mret_taken_reg && !trap_taken_reg && !fence_i_flush);
      c_fence : cover (fence_i_flush && !trap_taken_reg && !mret_taken_reg);
      c_priority : cover (full && commit_ck);
      c_restore : cover (!full && early_mispredict_active);
      c_backend : cover (!full && early && !pending);
      c_commit : cover (!full && !early && commit_ck);
      c_no_ck : cover (!full && !early && pending && !mispredict_commit_q.has_checkpoint);
      c_launch : cover (!full && i_early_mispredict_fire && commit_is_misprediction);
      c_both :
      cover (!full && early && pending && early_backend_flush_tag != mispredict_commit_q.tag);
      c_free : cover (!full && !early && !commit_ck && correct_branch_commit_checkpoint_live);
      c_free2 : cover (!full && correct_branch_commit_checkpoint_live_2);
      c_mask_young :
      cover ($past(
          !i_rst && !o_flush_all && o_flush_en &&
                                !o_flush_after_head && |checkpoint_younger_than_flush
      ));
      c_mask_all :
      cover ($past(
          !i_rst && !o_flush_all && o_flush_en && o_flush_after_head && |checkpoint_in_use
      ));
    end
  end
endmodule

bind misprediction_flush_controller w3_flush_contract controller_checks (.*);
`endif
