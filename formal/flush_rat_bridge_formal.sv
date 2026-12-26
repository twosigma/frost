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

// Connect cpu_ooo's checkpoint producers to the RAT. A circular ROB model
// supplies legal resolution and retirement requests. Its sequence numbers
// distinguish a live owner from a slot awaiting a delayed free.
module flush_rat_bridge_formal #(
    localparam int unsigned N = riscv_pkg::NumCheckpoints,
    localparam int unsigned IdBits = riscv_pkg::CheckpointIdWidth,
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth
) (
    input logic i_clk,
    input logic i_rst,
    input logic [TagBits-1:0] i_origin,
    input logic [1:0] i_dispatch,
    input logic [1:0][1:0] i_class,
    input logic [1:0] i_retire,
    input logic i_commit_miss,
    input logic i_resolve,
    input logic [IdBits-1:0] i_resolve_id,
    input logic i_trap,
    input logic i_xret,
    input logic i_native_fence,
    input logic i_translation_flush
);
  typedef logic [TagBits:0] seq_t;
  typedef logic [TagBits-1:0] tag_t;
  typedef logic [IdBits-1:0] id_t;
  typedef logic [N-1:0] mask_t;
  logic started = 1'b0;
  always_ff @(posedge i_clk) started <= 1'b1;
  wire rst = !started || i_rst;

  // cpu_ooo registers the trap, xRET and fence pulses alongside the
  // controller. A translation flush has no native fence on the commit bus.
  logic trap_q, xret_q, fence_q, native_q;
  always_ff @(posedge i_clk) begin
    trap_q   <= !rst && i_trap;
    xret_q   <= !rst && i_xret;
    fence_q  <= !rst && (i_native_fence || i_translation_flush);
    native_q <= !rst && i_native_fence;
  end
  wire full = trap_q || xret_q || fence_q;

  logic flush_all, flush_en, after_head, kill, dispatch_flush, pipeline_flush;
  logic early_active, early_pending, early_fire, backend, backend_next, hold_dispatch;
  logic commit_pending, restore, reclaim, free1, free2;
  tag_t early_tag, backend_tag, flush_tag;
  id_t early_id, restore_id, free_id, free_id_2;
  mask_t in_use, in_use_next, younger, free_mask;
  tag_t [N-1:0] owner;

  // Dispatch and ROB allocation. The decoded queue is empty in the
  // backend phase following the redirect. The redirect itself uses the
  // recovery hold. Commit recovery uses dispatch_flush.
  seq_t head, tail;
  wire [  TagBits:0] count = tail - head;
  wire [TagBits-1:0] head_tag = tag_t'(head);
  logic available, save, save_second, second_candidate, rob_save;
  logic [1:0] rename_valid, has_dest;
  id_t alloc_id, save_id, rob_id;
  tag_t branch_tag;
  riscv_pkg::reorder_buffer_alloc_req_t [1:0] req;
  branch_dispatch_formal producer (
      .i_clk,
      .i_rst(rst),
      .i_valid(backend ? '0 : i_dispatch),
      .i_class,
      .i_tail(tag_t'(tail)),
      .i_count(count),
      .i_flush(dispatch_flush),
      .i_hold(hold_dispatch),
      .i_kill(kill),
      .i_checkpoint_available(available),
      .i_checkpoint_alloc_id(alloc_id),
      .o_req(req),
      .o_rename(rename_valid),
      .o_has_dest(has_dest),
      .o_save(save),
      .o_id(save_id),
      .o_save_second(save_second),
      .o_second_candidate(second_candidate),
      .o_branch_tag(branch_tag),
      .o_rob_save(rob_save),
      .o_rob_id(rob_id)
  );

  // The CPU's pool shadow and widened age subtraction. The RAT receives
  // the other save strobe and ID through tomasulo_wrapper.
  always_comb begin
    if (flush_all || reclaim) in_use_next = '0;
    else begin
      in_use_next = in_use & ~free_mask;
      if (free1) in_use_next[free_id] = 1'b0;
      if (free2) in_use_next[free_id_2] = 1'b0;
      if (rob_save) in_use_next[rob_id] = 1'b1;
    end
    for (int k = 0; k < N; k++) begin
      younger[k] = in_use[k] && (({1'b0, owner[k]} - {1'b0, head_tag}) >
                                ({1'b0, flush_tag} - {1'b0, head_tag}));
    end
  end
  always_ff @(posedge i_clk) begin
    in_use <= rst ? '0 : in_use_next;
    if (rob_save) owner[rob_id] <= branch_tag;
  end

  // Reference ROB. Start empty at any rotation of the tag ring. Only
  // unrecovered branches produce checkpoint events, even when a retired
  // or squashed slot has yet to leave the pool.
  mask_t live;
  seq_t [N-1:0] branch_seq;
  logic head_branch, next_branch;
  id_t head_id, next_id;
  always_comb begin
    head_branch = 1'b0;
    next_branch = 1'b0;
    head_id = '0;
    next_id = '0;
    for (int k = 0; k < N; k++) begin
      if (live[k] && branch_seq[k] == head) begin
        head_branch = 1'b1;
        head_id = id_t'(k);
      end
      if (live[k] && branch_seq[k] == head + 1'b1) begin
        next_branch = 1'b1;
        next_id = id_t'(k);
      end
    end
  end

  logic redirect_q, backend_q, miss_q, correct_q, correct_2_q;
  id_t redirect_id_q, miss_id_q, correct_id_q, correct_id_2_q;
  seq_t redirect_seq_q;
  wire redirect = redirect_q && !miss_q && !full;
  wire idle = !(full || redirect || backend_q || miss_q);
  wire retire = idle && i_retire[0] && count != 0;
  wire miss = retire && head_branch && i_commit_miss;
  wire pair = retire && !miss && i_retire[1] && count >= 2;
  wire correct = retire && head_branch && !miss;
  wire correct_2 = pair && next_branch;
  // Permit an older head miss to overtake a simultaneous resolution.
  wire resolve = idle && i_resolve && i_resolve_id < N && live[i_resolve_id] &&
      !(retire && head_branch && head_id == i_resolve_id) &&
      !(pair && next_branch && next_id == i_resolve_id);

  always_ff @(posedge i_clk) begin
    if (rst || full) begin
      redirect_q <= 1'b0;
      backend_q <= 1'b0;
      miss_q <= 1'b0;
      correct_q <= 1'b0;
      correct_2_q <= 1'b0;
    end else begin
      redirect_q <= resolve;
      backend_q <= redirect;
      miss_q <= miss;
      correct_q <= correct;
      correct_2_q <= correct_2;
      if (resolve) begin
        redirect_id_q  <= i_resolve_id;
        redirect_seq_q <= branch_seq[i_resolve_id];
      end
      miss_id_q <= head_id;
      correct_id_q <= head_id;
      correct_id_2_q <= next_id;
    end
  end

  // Represent any qualified early launch by a taken branch with a
  // not-taken prediction. The launch source and PC payload are outside
  // the contract. The actual controller supplies both phases and the
  // held checkpoint ID, including cancellation by an older flush.
  riscv_pkg::rs_issue_t issue;
  riscv_pkg::reorder_buffer_branch_update_t update;
  riscv_pkg::reorder_buffer_commit_t commit, commit_2;
  always_comb begin
    issue = '0;
    issue.valid = resolve;
    issue.is_branch_class = resolve;
    issue.has_checkpoint = resolve;
    issue.checkpoint_id = i_resolve_id;
    update = '0;
    update.valid = resolve;
    update.mispredicted = resolve;
    update.tag = tag_t'(branch_seq[i_resolve_id]);
    commit = '0;
    commit.valid = retire;
    commit.tag = head_tag;
    commit.is_branch = head_branch;
    commit.misprediction = miss;
    commit.has_checkpoint = head_branch;
    commit.checkpoint_id = head_id;
    commit_2 = '0;
    commit_2.valid = pair;
    commit_2.tag = head_tag + 1'b1;
    commit_2.is_branch = next_branch;
    commit_2.has_checkpoint = next_branch;
    commit_2.checkpoint_id = next_id;
  end
  early_misprediction_recovery recovery (
      .i_clk,
      .i_rst(rst),
      .i_fatal_stop('0),
      .i_branch_update(update),
      .i_rs_issue_int(issue),
      .i_is_jalr_issue('0),
      .i_branch_taken_resolved(1'b1),
      .i_branch_target_resolved('0),
      .i_fence_i_flush(fence_q),
      .i_active_fence_i_flush(native_q),
      .i_mispredict_recovery_pending(commit_pending),
      .i_flush_all(flush_all),
      .i_flush_for_trap(trap_q),
      .i_flush_for_mret(xret_q),
      .i_trap_taken_reg(trap_q),
      .i_mret_taken_reg(xret_q),
      .i_jal_launch('0),
      .i_checkpoint_unresolved('0),
      .i_head_tag(head_tag),
      .i_jal_capture('0),
      .i_jal_tag('0),
      .i_jal_checkpoint_id('0),
      .i_jal_pc('0),
      .i_jal_target('0),
      .i_jal_is_compressed('0),
      .i_jal_is_call('0),
      .o_early_mispredict_active(early_active),
      .o_early_mispredict_pending(early_pending),
      .o_early_mispredict_fire(early_fire),
      .o_early_backend_recovery_pending(backend),
      .o_early_backend_recovery_pending_next(backend_next),
      .o_early_backend_flush_tag(backend_tag),
      .o_early_mispredict_tag(early_tag),
      .o_early_mispredict_checkpoint_id(early_id),
      .o_backend_recovery_hold(hold_dispatch)
  );

  misprediction_flush_controller controller (
      .i_clk,
      .i_rst(rst),
      .i_rob_commit_misprediction_raw(miss),
      .i_rob_commit_correct_branch_raw(correct),
      .i_rob_commit_comb(commit),
      .i_rob_commit_correct_branch_2_raw(correct_2),
      .i_rob_commit_comb_2(commit_2),
      .i_early_mispredict_active(early_active),
      .i_early_mispredict_pending(early_pending),
      .i_early_mispredict_fire(early_fire),
      .i_early_backend_recovery_pending(backend),
      .i_early_backend_recovery_pending_next(backend_next),
      .i_head_tag(head_tag),
      .i_early_mispredict_tag(early_tag),
      .i_early_backend_flush_tag(backend_tag),
      .i_early_mispredict_checkpoint_id(early_id),
      .i_trap_taken_reg(trap_q),
      .i_mret_taken_reg(xret_q),
      .i_flush_for_trap(trap_q),
      .i_flush_for_mret(xret_q),
      .i_fence_i_flush(fence_q),
      .i_active_fence_i_flush(native_q),
      .i_trap_taken(i_trap),
      .i_mret_taken(i_xret),
      .i_fence_class_flush_event(i_native_fence || i_translation_flush),
      .i_fence_i_target_pc('0),
      .i_checkpoint_in_use(in_use),
      .i_checkpoint_younger_than_flush(younger),
      .i_checkpoint_owner_tag(owner),
      .o_mispredict_recovery_pending(commit_pending),
      .o_flush_pipeline(pipeline_flush),
      .o_dispatch_flush(dispatch_flush),
      .o_full_flush_side_effect_kill(kill),
      .o_flush_en(flush_en),
      .o_flush_tag(flush_tag),
      .o_flush_all(flush_all),
      .o_flush_after_head(after_head),
      .o_checkpoint_restore(restore),
      .o_checkpoint_restore_id(restore_id),
      .o_checkpoint_restore_reclaim_all(reclaim),
      .o_checkpoint_flush_free_mask(free_mask),
      .o_checkpoint_free(free1),
      .o_checkpoint_free_id(free_id),
      .o_checkpoint_free_2(free2),
      .o_checkpoint_free_id_2(free_id_2)
  );

  // Only checkpoint occupancy and allocation feed back into this proof.
  // The rename and snapshot data are checked by rat_checkpoint_restore.
  register_alias_table rat (
      .i_clk,
      .i_rst_n(!rst),
      .i_int_src1_addr('0),
      .i_int_src2_addr('0),
      .i_fp_src1_addr('0),
      .i_fp_src2_addr('0),
      .i_fp_src3_addr('0),
      .i_int_src1_addr_2('0),
      .i_int_src2_addr_2('0),
      .i_fp_src1_addr_2('0),
      .i_fp_src2_addr_2('0),
      .i_fp_src3_addr_2('0),
      .i_int_regfile_data1('0),
      .i_int_regfile_data2('0),
      .i_fp_regfile_data1('0),
      .i_fp_regfile_data2('0),
      .i_fp_regfile_data3('0),
      .i_int_regfile_data1_2('0),
      .i_int_regfile_data2_2('0),
      .i_fp_regfile_data1_2('0),
      .i_fp_regfile_data2_2('0),
      .i_fp_regfile_data3_2('0),
      .i_alloc_valid(rename_valid[0]),
      .i_alloc_dest_rf(req[0].dest_rf),
      .i_alloc_dest_reg(req[0].dest_reg),
      .i_alloc_rob_tag(tag_t'(tail)),
      .i_alloc_valid_2(rename_valid[1]),
      .i_alloc_dest_rf_2(req[1].dest_rf),
      .i_alloc_dest_reg_2(req[1].dest_reg),
      .i_alloc_rob_tag_2(tag_t'(tail + 1'b1)),
      .i_commit_valid('0),
      .i_commit_dest_valid('0),
      .i_commit_dest_rf('0),
      .i_commit_dest_reg('0),
      .i_commit_tag('0),
      .i_commit_valid_2('0),
      .i_commit_dest_valid_2('0),
      .i_commit_dest_rf_2('0),
      .i_commit_dest_reg_2('0),
      .i_commit_tag_2('0),
      .i_checkpoint_save(save),
      .i_checkpoint_id(save_id),
      .i_checkpoint_branch_tag(branch_tag),
      .i_ras_tos('0),
      .i_ras_valid_count('0),
      .i_ras_top('0),
      .i_checkpoint_save_for_slot2(save_second),
      .i_alloc_fire(req[0].alloc_valid),
      .i_alloc_has_dest(has_dest[0]),
      .i_alloc_has_dest_2(has_dest[1]),
      .i_checkpoint_slot2_candidate(second_candidate),
      .i_checkpoint_restore(restore),
      .i_checkpoint_restore_id(restore_id),
      .i_checkpoint_restore_reclaim_all(reclaim),
      .i_checkpoint_flush_free_mask(free_mask),
      .i_checkpoint_free(free1),
      .i_checkpoint_free_id(free_id),
      .i_checkpoint_free_2(free2),
      .i_checkpoint_free_id_2(free_id_2),
      .i_rob_entry_valid('0),
      .i_rob_entry_epoch('0),
      .i_rob_head_tag(head_tag),
      .i_flush_all(flush_all),
      .o_checkpoint_available(available),
      .o_checkpoint_alloc_id(alloc_id)
  );

  // rat_checkpoint_restore_formal's live sequence mask and post-free
  // occupancy. Compute these without using the controller's free outputs.
  function automatic mask_t bit_for(input id_t id);
    return mask_t'(1) << id;
  endfunction
  wire release1 = !full && (backend_q || miss_q || correct_q);
  wire release2 = !full && correct_2_q;
  wire [IdBits-1:0] release_id = backend_q ? redirect_id_q : miss_q ? miss_id_q : correct_id_q;
  mask_t pool, pool_next, model_mask, young_live, raw_mask, young_used;
  always_comb begin
    pool_next = pool & ~model_mask;
    if (release1) pool_next &= ~bit_for(release_id);
    if (release2) pool_next &= ~bit_for(correct_id_2_q);
    if (save) pool_next |= bit_for(save_id);
    if (full) pool_next = '0;
    for (int k = 0; k < N; k++) begin
      young_live[k] = live[k] && (branch_seq[k] - head > redirect_seq_q - head);
      // Independently compare modulo-ROB distances for the raw mask.
      young_used[k] = pool[k] && tag_t'(owner[k] - head_tag) > tag_t'(redirect_seq_q - head);
    end
  end

  always_ff @(posedge i_clk) begin
    if (rst) begin
      head <= seq_t'(i_origin);
      tail <= seq_t'(i_origin);
    end else begin
      if (retire) head <= head + (pair ? 2 : 1);
      if (full || miss_q) tail <= head;
      else if (backend_q) tail <= redirect_seq_q + 1'b1;
      else if (req[0].alloc_valid) tail <= tail + (req[1].alloc_valid ? 2 : 1);
    end

    if (rst || full || miss_q) live <= '0;
    else begin
      if (retire && head_branch) live[head_id] <= 1'b0;
      if (pair && next_branch) live[next_id] <= 1'b0;
      if (backend_q) live <= live & ~young_live & ~bit_for(redirect_id_q);
      if (save) begin
        live[save_id] <= 1'b1;
        branch_seq[save_id] <= tail + seq_t'(save_second);
      end
    end

    pool <= rst ? '0 : pool_next;
    // At commit the controller samples the pre-free pool. The RAT model
    // samples the post-free pool. Compare the effective clears below,
    // including reuse of the individually freed ID on the mask edge.
    if (rst || full) begin
      model_mask <= '0;
      raw_mask   <= '0;
    end else begin
      model_mask <= miss_q ? pool_next : backend_q ? young_live : '0;
      raw_mask   <= miss_q ? pool : backend_q ? young_used : '0;
    end
  end

  // Check that each live branch has a unique sequence in the ROB.
  // A slot can await a registered free after its branch leaves the ROB.
  mask_t bad_owner;
  wire [N-1:0] retired = (correct_q ? bit_for(
      correct_id_q
  ) : '0) | (correct_2_q ? bit_for(
      correct_id_2_q
  ) : '0) | (miss_q ? bit_for(
      miss_id_q
  ) : '0);
  always_comb begin
    bad_owner = '0;
    for (int k = 0; k < N; k++) begin
      if (live[k]) begin
        bad_owner[k] = !pool[k] || branch_seq[k] - head >= count ||
            tag_t'(branch_seq[k]) != owner[k];
        for (int j = 0; j < k; j++) begin
          if (live[j] && branch_seq[j] == branch_seq[k]) bad_owner[k] = 1'b1;
        end
      end
    end
  end

  wire held_slot2 = controller.o_btb_s2_hold_valid ||
      controller.o_correct_branch_commit_pending_2_raw;

  always_ff @(posedge i_clk) begin
    if (!rst) begin
      p_accounted : assert (pool == (live | retired | model_mask) && !(|(retired & live)));
      p_count : assert (count <= riscv_pkg::ReorderBufferDepth);
      p_owners : assert (bad_owner == '0);
      p_full : assert (flush_all == full && kill == full);
      p_phases :
      assert (commit_pending == miss_q && backend == backend_q &&
                         !(backend && commit_pending) && after_head == miss_q);
      p_backend : assert (flush_en == (!full && (miss_q || backend_q)));
      if (flush_en) begin
        p_flush_tag : assert (flush_tag == (miss_q ? head_tag - 1'b1 : tag_t'(redirect_seq_q)));
      end
      p_early_phase :
      assert ((early_active && !full) == redirect &&
                              early_pending == redirect_q && backend_next == redirect);
      p_restore : assert (restore == (redirect || (!full && miss_q)));
      p_reclaim : assert (!reclaim);
      if (restore) begin
        p_id : assert (restore_id == (miss_q ? miss_id_q : redirect_id_q));
        p_restore_live :
        assert (restore_id < N && rat.checkpoint_valid[restore_id] && (miss_q || live[restore_id]));
        p_restore_owner :
        assert (owner[restore_id] == (miss_q ? head_tag - 1'b1 : tag_t'(redirect_seq_q)));
        p_redirect_flush : assert (pipeline_flush && !flush_all);
      end
      if (restore || flush_all || flush_en) begin
        p_block_alloc :
        assert (!save && !(|rename_valid) && !req[0].alloc_valid && !req[1].alloc_valid);
      end
      p_save_agrees :
      assert (save == rob_save && save ==
          ((req[0].alloc_valid && req[0].is_branch) ||
           (req[1].alloc_valid && req[1].is_branch)));
      p_rename : assert (rename_valid == (has_dest & {2{req[0].alloc_valid}}));
      if (save) begin
        p_save_slot :
        assert (save_id == rob_id && save_id < N && !pool[save_id] &&
                              save_second == second_candidate && req[0].alloc_valid &&
                              branch_tag == tag_t'(tail + seq_t'(save_second)));
      end
      p_free1 : assert (free1 == release1);
      p_free2 : assert (free2 == release2);
      if (free1) begin
        p_free1_owner : assert (free_id == release_id && free_id < N && pool[free_id]);
      end
      if (free2) begin
        p_free2_owner : assert (free_id_2 == correct_id_2_q && free_id_2 < N && pool[free_id_2]);
      end
      p_raw_mask : assert (free_mask == raw_mask);
      p_live_mask : assert ((free_mask & pool) == model_mask && !(|(free_mask & live)));
      p_cpu_pool : assert (in_use == pool && in_use_next == pool_next);
      p_rat_pool : assert (rat.checkpoint_valid == pool && rat.checkpoint_valid_next == pool_next);

      c_slot2 : cover (save && save_second && rename_valid[0]);
      c_fall_through : cover (save && !save_second && rename_valid[1]);
      c_early : cover (redirect && restore && !reclaim && i_dispatch[0]);
      c_early_free : cover (!full && backend && free1 && |young_live);
      c_wrap : cover (!full && backend && flush_tag < head_tag && |young_live);
      c_commit : cover (!full && miss_q && restore && free1 && |pool_next);
      c_priority : cover (redirect_q && miss_q && restore && redirect_id_q != restore_id);
      c_full_early : cover (full && redirect_q && !miss_q && !restore && |pool);
      c_full_commit : cover (full && miss_q && !restore && |pool);
      c_full_backend : cover (full && backend && !free1 && |pool);
      c_older_free : cover (redirect && restore && free1 && free_id != restore_id);
      c_dual : cover (free1 && free2 && free_id != free_id_2);
      c_held : cover (held_slot2 && !free2 && !full);
      c_early_mask : cover (|model_mask && |live && !full);
      c_reuse : cover (save && free_mask[save_id] && |model_mask && in_use_next[save_id]);
    end
  end
endmodule
