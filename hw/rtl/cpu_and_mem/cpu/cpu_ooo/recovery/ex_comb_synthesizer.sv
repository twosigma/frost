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

/*
 * Builds the from_ex_comb_t that IF uses for fetch redirects, BTB updates, and
 * RAS restores. In the out-of-order core these come from branch resolution and
 * ROB commit rather than an EX stage. Sources, in priority order: early
 * misprediction recovery, commit-time misprediction recovery, and correctly
 * predicted branch commits (slot 1, deferred slot-2 hold, then slot 2).
 *
 * Correct conditional branches train the fast BTB's direction counter. With
 * COLD_RETURN set, a correct return or JAL installs its entry without
 * strengthening the counter or writing the backing BTB, so returns that PD
 * redirected to the return stack and JALs evicted to the backing BTB are
 * predicted at fetch on later visits. Correct non-return JALRs train nothing
 * here.
 *
 * The lower-priority transaction is built without the early-recovery
 * qualifier, and a final mux gives early recovery priority. The late PC and
 * outcome outputs (o_btb_late_update_*) let the BTB compute both counter
 * read-modify-write candidates in parallel.
 */

module ex_comb_synthesizer #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    // Install the fast-BTB entry of a correctly predicted return or JAL at commit.
    parameter bit COLD_RETURN = riscv_pkg::ColdReturnRedirect
) (
`ifndef SYNTHESIS
`ifndef FORMAL
    // Sample consistency checks at the consuming edge; formal checks every valuation.
    input logic i_clk,
`endif
`endif
    // Early-misprediction recovery path.
    input logic                             i_early_mispredict_active,
    input logic [                 XLEN-1:0] i_early_mispredict_redirect_pc,
    input logic [                 XLEN-1:0] i_early_mispredict_pc,
    input logic [                 XLEN-1:0] i_early_mispredict_branch_target,
    input logic                             i_early_mispredict_branch_taken,
    input logic                             i_early_mispredict_is_compressed,
    // The early recovery is a JALR, and its return stack class.
    input logic                             i_early_mispredict_is_jalr,
    input logic                             i_early_mispredict_is_call,
    input logic                             i_early_mispredict_is_return,
    // The early recovery is a JAL launched from allocation.
    input logic                             i_early_mispredict_is_jal,
    input logic [riscv_pkg::RasPtrBits-1:0] i_restored_ras_tos,
    input logic [  riscv_pkg::RasPtrBits:0] i_restored_ras_valid_count,
    input logic [                 XLEN-1:0] i_restored_ras_top,

    // Commit-time misprediction recovery path.
    input logic                                  i_mispredict_recovery_pending,
    input riscv_pkg::mispredict_commit_capture_t i_mispredict_commit_q,

    // Correctly-predicted branch commit path (BTB update only).
    input logic                                      i_correct_branch_commit_pending,
    input riscv_pkg::correct_branch_commit_capture_t i_correct_branch_commit_q,
    // Deferred slot-2 BTB-only hold entry (older than slot-2 capture),
    // unmasked by early recovery. Served ahead of slot-2 capture whenever
    // recovery and slot-1 BTB training are idle.
    input logic                                      i_btb_s2_hold_valid,
    input logic [                          XLEN-1:0] i_btb_s2_hold_pc,
    input logic [                          XLEN-1:0] i_btb_s2_hold_branch_target,
    input logic                                      i_btb_s2_hold_branch_taken,
    input logic                                      i_btb_s2_hold_is_compressed,
    input logic                                      i_btb_s2_hold_is_call,
    input logic                                      i_btb_s2_hold_is_return,
    input logic                                      i_btb_s2_hold_is_jal,
    input logic                                      i_btb_s2_hold_is_jalr,
    // Slot-2 training capture, unmasked by early recovery. Served directly
    // when recovery, slot-1 BTB training, and the slot-2 hold are all idle.
    input logic                                      i_correct_branch_commit_pending_2_raw,
    input riscv_pkg::correct_branch_commit_capture_t i_correct_branch_commit_q_2,

    // Lower-priority BTB counter-RMW candidate.  These outputs never depend on
    // i_early_mispredict_active; the selected bus below remains the sole source
    // of actual BTB writes.
    output logic [XLEN-1:0] o_btb_late_update_pc,
    output logic            o_btb_late_update_taken,

    output riscv_pkg::from_ex_comb_t o_from_ex_comb
);

  // --- Port aliases.
  logic early_mispredict_active;
  logic [XLEN-1:0] early_mispredict_redirect_pc;
  logic [XLEN-1:0] early_mispredict_pc;
  logic [XLEN-1:0] early_mispredict_branch_target;
  logic early_mispredict_branch_taken;
  logic early_mispredict_is_compressed;
  logic [riscv_pkg::RasPtrBits-1:0] restored_ras_tos;
  logic [riscv_pkg::RasPtrBits:0] restored_ras_valid_count;
  logic [XLEN-1:0] restored_ras_top;
  logic mispredict_recovery_pending;
  riscv_pkg::mispredict_commit_capture_t mispredict_commit_q;
  logic correct_branch_commit_pending;
  riscv_pkg::correct_branch_commit_capture_t correct_branch_commit_q;
  assign early_mispredict_active        = i_early_mispredict_active;
  assign early_mispredict_redirect_pc   = i_early_mispredict_redirect_pc;
  assign early_mispredict_pc            = i_early_mispredict_pc;
  assign early_mispredict_branch_target = i_early_mispredict_branch_target;
  assign early_mispredict_branch_taken  = i_early_mispredict_branch_taken;
  assign early_mispredict_is_compressed = i_early_mispredict_is_compressed;
  assign restored_ras_tos               = i_restored_ras_tos;
  assign restored_ras_valid_count       = i_restored_ras_valid_count;
  assign restored_ras_top               = i_restored_ras_top;
  assign mispredict_recovery_pending    = i_mispredict_recovery_pending;
  assign mispredict_commit_q            = i_mispredict_commit_q;
  assign correct_branch_commit_pending  = i_correct_branch_commit_pending;
  assign correct_branch_commit_q        = i_correct_branch_commit_q;
  logic correct_branch_commit_pending_2_raw;
  riscv_pkg::correct_branch_commit_capture_t correct_branch_commit_q_2;
  assign correct_branch_commit_pending_2_raw = i_correct_branch_commit_pending_2_raw;
  assign correct_branch_commit_q_2           = i_correct_branch_commit_q_2;

  // Cap fanout of the BTB transaction muxes.
  (* max_fanout = 64 *) riscv_pkg::from_ex_comb_t late_from_ex_comb;
  (* max_fanout = 64 *) riscv_pkg::from_ex_comb_t from_ex_comb_synth;

  // The recovery of a JAL or JALR also trains the backing BTB.
  logic mispredict_commit_jump;
  assign mispredict_commit_jump = mispredict_commit_q.is_jal || mispredict_commit_q.is_jalr;
  logic early_mispredict_jump;
  assign early_mispredict_jump = i_early_mispredict_is_jalr || i_early_mispredict_is_jal;

  // BTB training demand for each correct-commit candidate (matching
  // misprediction_flush_controller's arbitration predicates).
  logic s1_is_cond, s1_is_install, s1_wants_btb;
  assign s1_is_cond = correct_branch_commit_q.is_branch && !correct_branch_commit_q.is_jal &&
      !correct_branch_commit_q.is_jalr;
  assign s1_is_install = COLD_RETURN && correct_branch_commit_q.is_branch &&
      (correct_branch_commit_q.is_return || correct_branch_commit_q.is_jal);
  assign s1_wants_btb = correct_branch_commit_pending && (s1_is_cond || s1_is_install);

  logic hold_is_cond, hold_is_install, hold_wants_btb;
  assign hold_is_cond = !i_btb_s2_hold_is_jal && !i_btb_s2_hold_is_jalr;
  assign hold_is_install = COLD_RETURN && (i_btb_s2_hold_is_return || i_btb_s2_hold_is_jal);
  assign hold_wants_btb = i_btb_s2_hold_valid && (hold_is_cond || hold_is_install);

  logic s2_is_cond, s2_is_install, s2_wants_btb;
  assign s2_is_cond = correct_branch_commit_q_2.is_branch && !correct_branch_commit_q_2.is_jal &&
      !correct_branch_commit_q_2.is_jalr;
  assign s2_is_install = COLD_RETURN && correct_branch_commit_q_2.is_branch &&
      (correct_branch_commit_q_2.is_return || correct_branch_commit_q_2.is_jal);
  assign s2_wants_btb = correct_branch_commit_pending_2_raw && (s2_is_cond || s2_is_install);

  // Build the late BTB candidate independently of early_mispredict_active.
  always_comb begin
    late_from_ex_comb = '0;

    if (mispredict_recovery_pending) begin
      // Commit-time fallback misprediction recovery.
      late_from_ex_comb.branch_taken          = 1'b1;
      late_from_ex_comb.branch_target_address = mispredict_commit_q.redirect_pc;

      if (mispredict_commit_q.is_branch) begin
        // Train conditional branches, JALs, and JALRs. A later hit on a JAL or
        // a JALR that is not a return predicts the stored target, the JALR's
        // last one. A return hit, including a coroutine swap, uses the RAS or
        // the stored target when the stack is empty. The call and return bits
        // select the stack action.
        late_from_ex_comb.btb_update            = 1'b1;
        late_from_ex_comb.btb_update_pc         = mispredict_commit_q.pc;
        late_from_ex_comb.btb_update_target     = mispredict_commit_q.branch_target;
        late_from_ex_comb.btb_update_taken      = mispredict_commit_q.branch_taken;
        late_from_ex_comb.btb_update_compressed = mispredict_commit_q.is_compressed;
        late_from_ex_comb.btb_update_call       = mispredict_commit_q.is_call;
        late_from_ex_comb.btb_update_return     = mispredict_commit_q.is_return;
        late_from_ex_comb.btb_update_jump       = mispredict_commit_jump;
      end

      if (mispredict_commit_q.has_checkpoint) begin
        late_from_ex_comb.ras_misprediction       = 1'b1;
        late_from_ex_comb.ras_restore_tos         = restored_ras_tos;
        late_from_ex_comb.ras_restore_valid_count = restored_ras_valid_count;
        late_from_ex_comb.ras_restore_top         = restored_ras_top;
        if (mispredict_commit_q.is_return && mispredict_commit_q.is_call) begin
          // Coroutine: the 2'b11 swap encoding, see riscv_pkg. IF did
          // pop-then-push, so recovery replays both halves. A plain push would
          // leave the RAS one entry deeper than the real call stack.
          late_from_ex_comb.ras_pop_after_restore = 1'b1;
          late_from_ex_comb.ras_push_after_restore = 1'b1;
          late_from_ex_comb.ras_push_address_after_restore = mispredict_commit_q.pc +
              (mispredict_commit_q.is_compressed ? 64'd2 : 64'd4);
        end else if (mispredict_commit_q.is_return) begin
          late_from_ex_comb.ras_pop_after_restore = 1'b1;
        end else if (mispredict_commit_q.is_call) begin
          late_from_ex_comb.ras_push_after_restore = 1'b1;
          late_from_ex_comb.ras_push_address_after_restore = mispredict_commit_q.pc +
              (mispredict_commit_q.is_compressed ? 64'd2 : 64'd4);
        end
      end
    end else if (s1_wants_btb) begin
      // Train correctly predicted conditional branches without a PC redirect.
      if (s1_is_cond) begin
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = correct_branch_commit_q.pc;
        late_from_ex_comb.btb_update_target = correct_branch_commit_q.branch_target;
        late_from_ex_comb.btb_update_taken = correct_branch_commit_q.branch_taken;
        late_from_ex_comb.btb_update_compressed = correct_branch_commit_q.is_compressed;
      end else begin
        // Install a correct return or JAL, so later fetches need no PD
        // redirect. branch_taken stays 0 because nothing recovers. A jump
        // update with branch_taken 0 is always an install; IF keeps the
        // entry's counter and leaves the backing BTB alone for it. A JAL is
        // never a return.
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = correct_branch_commit_q.pc;
        late_from_ex_comb.btb_update_target = correct_branch_commit_q.branch_target;
        late_from_ex_comb.btb_update_taken = 1'b1;
        late_from_ex_comb.btb_update_compressed = correct_branch_commit_q.is_compressed;
        late_from_ex_comb.btb_update_call = correct_branch_commit_q.is_call;
        late_from_ex_comb.btb_update_return = correct_branch_commit_q.is_jalr &&
                                              correct_branch_commit_q.is_return;
        late_from_ex_comb.btb_update_jump = 1'b1;
      end

    end else if (hold_wants_btb) begin
      // Oldest deferred slot-2 BTB training request, held across recovery or
      // slot-1 BTB contention.
      if (hold_is_cond) begin
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = i_btb_s2_hold_pc;
        late_from_ex_comb.btb_update_target = i_btb_s2_hold_branch_target;
        late_from_ex_comb.btb_update_taken = i_btb_s2_hold_branch_taken;
        late_from_ex_comb.btb_update_compressed = i_btb_s2_hold_is_compressed;
      end else begin
        // Install a deferred correct return or JAL from slot 2.
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = i_btb_s2_hold_pc;
        late_from_ex_comb.btb_update_target = i_btb_s2_hold_branch_target;
        late_from_ex_comb.btb_update_taken = 1'b1;
        late_from_ex_comb.btb_update_compressed = i_btb_s2_hold_is_compressed;
        late_from_ex_comb.btb_update_call = i_btb_s2_hold_is_call;
        late_from_ex_comb.btb_update_return = i_btb_s2_hold_is_jalr && i_btb_s2_hold_is_return;
        late_from_ex_comb.btb_update_jump = 1'b1;
      end

    end else if (s2_wants_btb) begin
      // Direct pass-through for slot-2 capture when recovery, slot-1 BTB
      // training, and the slot-2 hold register are all idle.
      if (s2_is_cond) begin
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = correct_branch_commit_q_2.pc;
        late_from_ex_comb.btb_update_target = correct_branch_commit_q_2.branch_target;
        late_from_ex_comb.btb_update_taken = correct_branch_commit_q_2.branch_taken;
        late_from_ex_comb.btb_update_compressed = correct_branch_commit_q_2.is_compressed;
      end else begin
        // Install a correct return or JAL from slot 2 in the same way.
        late_from_ex_comb.btb_update = 1'b1;
        late_from_ex_comb.btb_update_pc = correct_branch_commit_q_2.pc;
        late_from_ex_comb.btb_update_target = correct_branch_commit_q_2.branch_target;
        late_from_ex_comb.btb_update_taken = 1'b1;
        late_from_ex_comb.btb_update_compressed = correct_branch_commit_q_2.is_compressed;
        late_from_ex_comb.btb_update_call = correct_branch_commit_q_2.is_call;
        late_from_ex_comb.btb_update_return = correct_branch_commit_q_2.is_jalr &&
                                              correct_branch_commit_q_2.is_return;
        late_from_ex_comb.btb_update_jump = 1'b1;
      end
    end
  end

  // Final mux: early recovery overrides the complete lower-priority
  // transaction.
  always_comb begin
    from_ex_comb_synth = late_from_ex_comb;

    if (early_mispredict_active) begin
      from_ex_comb_synth = '0;
      from_ex_comb_synth.branch_taken = 1'b1;
      from_ex_comb_synth.branch_target_address = early_mispredict_redirect_pc;

      // Early recovery only handles checkpointed conditional branches, JALRs
      // and JALs, so the BTB update and RAS restore are unconditional on this
      // path. A jump trains like one recovered at commit: the jump bit for the
      // backing BTB, the call and return bits for the stack action, and the
      // restore replays its own pop, push or swap (the checkpoint holds the
      // stack from before the jump). A JAL is never a return.
      from_ex_comb_synth.btb_update = 1'b1;
      from_ex_comb_synth.btb_update_pc = early_mispredict_pc;
      from_ex_comb_synth.btb_update_target = early_mispredict_branch_target;
      from_ex_comb_synth.btb_update_taken = early_mispredict_branch_taken;
      from_ex_comb_synth.btb_update_compressed = early_mispredict_is_compressed;
      from_ex_comb_synth.btb_update_jump = early_mispredict_jump;
      from_ex_comb_synth.btb_update_call = early_mispredict_jump && i_early_mispredict_is_call;
      from_ex_comb_synth.btb_update_return       = i_early_mispredict_is_jalr &&
                                                   i_early_mispredict_is_return;

      from_ex_comb_synth.ras_misprediction = 1'b1;
      from_ex_comb_synth.ras_restore_tos = restored_ras_tos;
      from_ex_comb_synth.ras_restore_valid_count = restored_ras_valid_count;
      from_ex_comb_synth.ras_restore_top = restored_ras_top;
      if (early_mispredict_jump) begin
        from_ex_comb_synth.ras_pop_after_restore = i_early_mispredict_is_jalr &&
                                                   i_early_mispredict_is_return;
        from_ex_comb_synth.ras_push_after_restore = i_early_mispredict_is_call;
        from_ex_comb_synth.ras_push_address_after_restore = early_mispredict_pc +
            (early_mispredict_is_compressed ? 64'd2 : 64'd4);
      end
    end

    // Compute redirect fields directly for timing. Early recovery has priority.
    from_ex_comb_synth.branch_taken = early_mispredict_active || mispredict_recovery_pending;
    if (early_mispredict_active) begin
      from_ex_comb_synth.branch_target_address = early_mispredict_redirect_pc;
    end else if (mispredict_recovery_pending) begin
      from_ex_comb_synth.branch_target_address = mispredict_commit_q.redirect_pc;
    end else begin
      from_ex_comb_synth.branch_target_address = '0;
    end
  end

  assign o_btb_late_update_pc    = late_from_ex_comb.btb_update_pc;
  assign o_btb_late_update_taken = late_from_ex_comb.btb_update_taken;
  assign o_from_ex_comb = from_ex_comb_synth;

`ifndef SYNTHESIS
  // The selected bus must equal the late transaction without early recovery;
  // during early recovery, its BTB fields must match the early payload.
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (!early_mispredict_active && !$isunknown({from_ex_comb_synth, late_from_ex_comb})) begin
      p_non_early_transaction_is_late : assert (from_ex_comb_synth == late_from_ex_comb);
    end

    if (early_mispredict_active && !$isunknown(
            {from_ex_comb_synth.btb_update,
                     from_ex_comb_synth.btb_update_pc,
                     from_ex_comb_synth.btb_update_taken,
                     early_mispredict_pc,
                     early_mispredict_branch_taken}
        )) begin
      p_early_btb_update_selected : assert (from_ex_comb_synth.btb_update);
      p_early_btb_pc_selected : assert (from_ex_comb_synth.btb_update_pc == early_mispredict_pc);
      p_early_btb_outcome_selected :
      assert (from_ex_comb_synth.btb_update_taken == early_mispredict_branch_taken);
    end
  end
`endif

endmodule : ex_comb_synthesizer
