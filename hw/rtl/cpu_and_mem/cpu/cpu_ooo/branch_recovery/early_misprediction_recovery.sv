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
 * Early misprediction recovery.
 *
 * When branch_resolution flags a checkpointed conditional-branch or JALR
 * misprediction, this two-phase FSM starts recovery in the cycle after the
 * branch resolves instead of waiting for the branch to reach the ROB head:
 *   cycle N   : capture the mispredicting branch's redirect/BTB/checkpoint data;
 *   cycle N+1 : early_mispredict_active -> front-end redirect + RAT restore,
 *               with dispatch and issue held (o_backend_recovery_hold, which
 *               also carries a sampled fatal stop);
 *   cycle N+2 : early_backend_recovery_pending -> backend partial flush.
 * A JALR (indirect jump, indirect call or return) recovers here too when
 * riscv_pkg::EarlyJalrRecovery is set: its redirect is its resolved target,
 * and the payload keeps its call, return and JALR bits for the BTB, RAS and
 * history repair. The RAT keeps a call's own link-register mapping across the
 * restore (register_alias_table). The wide payload registers capture on an
 * issue-local superset of the fire condition, but only the checkpoint-qualified
 * misprediction launches a recovery, and only one recovery runs at a time.
 *
 * A mispredicted JAL (riscv_pkg::EarlyJalRecovery) is known at allocation:
 * no BTB prediction, or a BTB target other than its decoded one. Dispatch
 * loads it into a staging register (cycle D). From D + 1 it launches
 * through the same pending/active/backend phases as a branch in any cycle
 * when no checkpointed branch or JALR issues (that one owns the payload
 * registers), without waiting for older unresolved checkpoints to resolve.
 * Its checkpoint sits after all older branches, partial flush reclaims only
 * younger checkpoints, and an older branch that mispredicts during the
 * two-cycle recovery window falls back to commit-time recovery. It waits
 * while only payload ownership blocks it, and is dropped to commit-time
 * recovery when another recovery, a flush or the JAL's own commit-time
 * recovery starts. A JAL at the ROB head never launches: it is done at
 * allocation, so it can retire and recover at commit in the same cycle, and
 * the early launch would only race that. Its redirect is its target, and the
 * payload carries its call bit for the RAS replay.
 */

module early_misprediction_recovery #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,

    input riscv_pkg::reorder_buffer_branch_update_t i_branch_update,
    input riscv_pkg::rs_issue_t i_rs_issue_int,
    input logic i_is_jalr_issue,
    input logic i_branch_taken_resolved,
    input logic [XLEN-1:0] i_branch_target_resolved,
    input logic i_fence_i_flush,
    // Same-cycle copy of the native FENCE.I/SFENCE.VMA pulse, for fanout.
    // Translation-CSR recovery uses i_fence_i_flush only. That shared pulse
    // suppresses fire and cancels pending backend recovery.
    input logic i_active_fence_i_flush,
    input logic i_mispredict_recovery_pending,
    input logic i_flush_all,
    input logic i_flush_for_trap,
    input logic i_flush_for_mret,
    input logic i_trap_taken_reg,
    input logic i_mret_taken_reg,

    // A mispredicted JAL allocated this cycle (dispatch fire), and its
    // payload. i_jal_capture is a superset of i_jal_launch that does not
    // depend on the dispatch fire; it loads the staging payload.
    input logic                                        i_jal_launch,
    // Retained compatibility port for live unresolved branch/JALR checkpoints
    // (sunk unused; staged JAL recovery does not wait on older checkpoints).
    input logic [       riscv_pkg::NumCheckpoints-1:0] i_checkpoint_unresolved,
    // The ROB head tag (registered).
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_head_tag,
    input logic                                        i_jal_capture,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_jal_tag,
    input logic [    riscv_pkg::CheckpointIdWidth-1:0] i_jal_checkpoint_id,
    input logic [                            XLEN-1:0] i_jal_pc,
    input logic [                            XLEN-1:0] i_jal_target,
    input logic                                        i_jal_is_compressed,
    input logic                                        i_jal_is_call,

    output logic                                        o_early_mispredict_active,
    output logic                                        o_early_mispredict_pending,
    // Capture request (a resolved branch or JALR, or a staged JAL) before the
    // synchronous reset and full-flush veto.
    output logic                                        o_early_mispredict_fire,
    output logic                                        o_early_backend_recovery_pending,
    // Next state of o_early_backend_recovery_pending, for the flush
    // controller's registered flush_en.
    output logic                                        o_early_backend_recovery_pending_next,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_early_backend_flush_tag,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_early_mispredict_tag,
    output logic [                            XLEN-1:0] o_early_mispredict_redirect_pc,
    output logic [    riscv_pkg::CheckpointIdWidth-1:0] o_early_mispredict_checkpoint_id,
    output logic                                        o_early_mispredict_is_compressed,
    output logic [                            XLEN-1:0] o_early_mispredict_pc,
    output logic [                            XLEN-1:0] o_early_mispredict_branch_target,
    output logic                                        o_early_mispredict_branch_taken,
    // The recovering instruction is a JALR, and its return stack class.
    output logic                                        o_early_mispredict_is_jalr,
    output logic                                        o_early_mispredict_is_call,
    output logic                                        o_early_mispredict_is_return,
    // The recovering instruction is a JAL launched from allocation.
    output logic                                        o_early_mispredict_is_jal,
    output logic                                        o_early_recovery_en,
    output logic [riscv_pkg::ReorderBufferTagWidth-1:0] o_early_recovery_tag,
    output logic                                        o_early_backend_recovery_hold,
    output logic                                        o_backend_recovery_hold,
    // Per-station register copies of o_backend_recovery_hold for the dispatch
    // router (INT_RS, MUL_RS, MEM_RS, FP_RS): same D, same cycle.
    // verilog_format: off
    output logic [3:0]                                  o_station_backend_recovery_hold
    // verilog_format: on
);

  // Port aliases.
  riscv_pkg::reorder_buffer_branch_update_t branch_update;
  riscv_pkg::rs_issue_t rs_issue_int;
  logic is_jalr_issue;
  logic branch_taken_resolved;
  logic [XLEN-1:0] branch_target_resolved;
  logic fence_i_flush;
  logic active_fence_i_flush;
  logic mispredict_recovery_pending;
  logic flush_all;
  logic flush_for_trap;
  logic flush_for_mret;
  logic trap_taken_reg;
  logic mret_taken_reg;
  assign branch_update               = i_branch_update;
  assign rs_issue_int                = i_rs_issue_int;
  assign is_jalr_issue               = i_is_jalr_issue;
  assign branch_taken_resolved       = i_branch_taken_resolved;
  assign branch_target_resolved      = i_branch_target_resolved;
  assign fence_i_flush               = i_fence_i_flush;
  assign active_fence_i_flush        = i_active_fence_i_flush;
  assign mispredict_recovery_pending = i_mispredict_recovery_pending;
  assign flush_all                   = i_flush_all;
  assign flush_for_trap              = i_flush_for_trap;
  assign flush_for_mret              = i_flush_for_mret;
  assign trap_taken_reg              = i_trap_taken_reg;
  assign mret_taken_reg              = i_mret_taken_reg;

  (* max_fanout = 32 *) logic early_mispredict_capture;
  logic early_mispredict_payload_capture;
  logic early_mispredict_fire;
  // Fanout caps allow replication of recovery controls and tags.
  (* max_fanout = 32 *) logic early_mispredict_pending;
  (* max_fanout = 64 *) logic early_mispredict_active;
  (* max_fanout = 48 *) logic early_backend_recovery_pending;
  (* max_fanout = 48 *) logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_backend_flush_tag;

  // Captured data from the mispredicting branch
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_mispredict_tag;
  logic [XLEN-1:0] early_mispredict_redirect_pc;
  logic [riscv_pkg::CheckpointIdWidth-1:0] early_mispredict_checkpoint_id;
  logic early_mispredict_is_compressed;
  logic [XLEN-1:0] early_mispredict_pc;
  logic [XLEN-1:0] early_mispredict_branch_target;
  logic early_mispredict_branch_taken;
  logic early_mispredict_is_jalr;
  logic early_mispredict_is_call;
  logic early_mispredict_is_return;
  logic early_mispredict_is_jal;

  // Conditional branches, and JALRs when EarlyJalrRecovery is set, recover at
  // execute. For a conditional branch the direct form below equals the
  // direction-or-target mismatch in branch_update.mispredicted; a JALR takes
  // the full flag (its computed target against the predicted one).
  logic branch_mispredicted_direct;
  logic jalr_admitted;
  logic issue_mispredicted;
  assign branch_mispredicted_direct = branch_update.valid && (branch_taken_resolved ?
      !(rs_issue_int.predicted_taken && rs_issue_int.predicted_target_ok) :
      rs_issue_int.predicted_taken);
  assign jalr_admitted = riscv_pkg::EarlyJalrRecovery || !rs_issue_int.is_jalr;
  assign issue_mispredicted = rs_issue_int.is_jalr ?
      (riscv_pkg::EarlyJalrRecovery && branch_update.mispredicted) : branch_mispredicted_direct;
  assign early_mispredict_capture = issue_mispredicted && !early_mispredict_pending &&
                                    !early_backend_recovery_pending;
  // Capture checkpointed conditional-branch and JALR payloads while recovery
  // can launch. This includes every fire on the same edge. Extra captures are
  // inert because only early_mispredict_pending exposes the payload.
  // A checkpointed branch or admitted JALR at stage 2, from registered issue
  // fields only: it owns the payload registers this cycle and blocks a JAL.
  logic branch_issue_owns_payload;
  assign branch_issue_owns_payload =
      rs_issue_int.valid && rs_issue_int.is_branch_class && rs_issue_int.has_checkpoint &&
      !rs_issue_int.is_jal && jalr_admitted;
  assign early_mispredict_payload_capture = branch_issue_owns_payload &&
      !early_mispredict_pending && !early_backend_recovery_pending;
  assign early_mispredict_fire = early_mispredict_capture &&
                                  rs_issue_int.has_checkpoint && jalr_admitted &&
                                  !fence_i_flush && !mispredict_recovery_pending;

  // ---------------------------------------------------------------------------
  // Mispredicted JAL staging (EarlyJalRecovery)
  // ---------------------------------------------------------------------------
  // Dispatch's fire reaches only jal_q_valid; the payload loads on the
  // fire-independent capture superset while the stage is empty. Every input of
  // jal_fire is a register output, so the launch adds no dispatch-decision
  // term to early_mispredict_pending. A newer JAL never replaces a staged one:
  // the staged JAL is mispredicted, so every younger instruction is on its
  // wrong path.
  logic jal_q_valid;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] jal_q_tag;
  logic [riscv_pkg::CheckpointIdWidth-1:0] jal_q_checkpoint_id;
  logic [XLEN-1:0] jal_q_pc;
  logic [XLEN-1:0] jal_q_target;
  logic jal_q_is_compressed;
  logic jal_q_is_call;
  // Older unresolved checkpoints do not block staged JAL recovery: the JAL's
  // checkpoint sits after all older branches, partial flush reclaims only
  // younger checkpoints, and an older branch that mispredicts during the
  // two-cycle recovery window falls back to commit-time recovery. Retain
  // i_checkpoint_unresolved on the module boundary without gating jal_fire.
  /* verilator lint_off UNUSEDSIGNAL */
  logic unused_checkpoint_unresolved;
  /* verilator lint_on UNUSEDSIGNAL */
  assign unused_checkpoint_unresolved = &{1'b0, i_checkpoint_unresolved};
  logic jal_stage_kill;
  logic jal_stage_load_block;
  logic jal_fire;
  logic early_launch;
  assign jal_stage_kill = early_mispredict_pending || early_backend_recovery_pending ||
                          mispredict_recovery_pending || fence_i_flush ||
                          trap_taken_reg || mret_taken_reg;
  assign jal_stage_load_block = early_mispredict_pending || early_backend_recovery_pending ||
                                mispredict_recovery_pending || flush_all;
  assign jal_fire = riscv_pkg::EarlyJalRecovery && jal_q_valid && !jal_stage_kill &&
                    !branch_issue_owns_payload && (jal_q_tag != i_head_tag);
  assign early_launch = early_mispredict_fire || jal_fire;

  always_ff @(posedge i_clk) begin
    if (i_rst || flush_all || !riscv_pkg::EarlyJalRecovery) jal_q_valid <= 1'b0;
    else if (jal_q_valid) jal_q_valid <= !(jal_fire || jal_stage_kill);
    else jal_q_valid <= i_jal_launch && !jal_stage_load_block;
  end
  always_ff @(posedge i_clk) begin
    if (i_jal_capture && !jal_q_valid) begin
      jal_q_tag           <= i_jal_tag;
      jal_q_checkpoint_id <= i_jal_checkpoint_id;
      jal_q_pc            <= i_jal_pc;
      jal_q_target        <= i_jal_target;
      jal_q_is_compressed <= i_jal_is_compressed;
      jal_q_is_call       <= i_jal_is_call;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || flush_all) early_mispredict_pending <= 1'b0;
    else early_mispredict_pending <= early_launch;
  end

  // The wrapper samples fatal stop on the same edge as early recovery.
  // A flush cancels early recovery; it does not cancel a fatal hold.
  logic backend_recovery_hold_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) backend_recovery_hold_q <= 1'b0;
    else backend_recovery_hold_q <= i_fatal_stop || (!flush_all && early_launch);
  end
  // One copy per station for the dispatch router. Keep and
  // equivalent_register_removal hold them apart from backend_recovery_hold_q.
  (* keep = "true", equivalent_register_removal = "no" *)
  logic [3:0] station_backend_recovery_hold_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) station_backend_recovery_hold_q <= '0;
    else station_backend_recovery_hold_q <= {4{i_fatal_stop || (!flush_all && early_launch)}};
  end
  assign o_station_backend_recovery_hold = station_backend_recovery_hold_q;
`ifdef FORMAL
  // Both reset together and load the same D, so the first edge establishes equality.
  always_comb
    if (!$initstate) assert (station_backend_recovery_hold_q == {4{backend_recovery_hold_q}});
`endif

  assign early_mispredict_active = early_mispredict_pending &&
                                   !mispredict_recovery_pending &&
                                   !trap_taken_reg && !mret_taken_reg &&
                                   !active_fence_i_flush;

  // The backend partial flush follows the frontend redirect and RAT restore
  // by one cycle.
  logic early_backend_recovery_pending_next;
  always_comb begin
    if (flush_for_trap || flush_for_mret || fence_i_flush)
      early_backend_recovery_pending_next = 1'b0;
    else early_backend_recovery_pending_next = early_mispredict_active;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) early_backend_recovery_pending <= 1'b0;
    else early_backend_recovery_pending <= early_backend_recovery_pending_next;
  end

  // Register the tag with the delayed backend partial flush.
  always_ff @(posedge i_clk) begin
    if (early_mispredict_active) begin
      early_backend_flush_tag <= early_mispredict_tag;
    end
  end

  // Capture recovery data on the issue-local superset of the fire cycle, or
  // from the JAL stage when it launches (never both: a branch issue that owns
  // the payload blocks the JAL). The pending bit above is the only launch.
  always_ff @(posedge i_clk) begin
    if (jal_fire) begin
      early_mispredict_tag           <= jal_q_tag;
      early_mispredict_redirect_pc   <= jal_q_target;
      early_mispredict_checkpoint_id <= jal_q_checkpoint_id;
      early_mispredict_pc            <= jal_q_pc;
      early_mispredict_branch_target <= jal_q_target;
      early_mispredict_branch_taken  <= 1'b1;
      early_mispredict_is_compressed <= jal_q_is_compressed;
      early_mispredict_is_jalr       <= 1'b0;
      early_mispredict_is_call       <= jal_q_is_call;
      early_mispredict_is_return     <= 1'b0;
      early_mispredict_is_jal        <= 1'b1;
    end else if (early_mispredict_payload_capture) begin
      early_mispredict_is_jal <= 1'b0;
      early_mispredict_tag <= branch_update.tag;

      // Redirect to the taken target or fallthrough (link_addr). The INT
      // station reads pc and link_addr from its tag-indexed side RAM. A JALR
      // resolves taken, so it redirects to its computed target.
      early_mispredict_redirect_pc <= branch_taken_resolved ?
          branch_target_resolved : rs_issue_int.link_addr;

      early_mispredict_checkpoint_id <= rs_issue_int.checkpoint_id;

      // BTB update data
      early_mispredict_pc <= rs_issue_int.pc;
      early_mispredict_branch_target <= branch_target_resolved;
      early_mispredict_branch_taken <= branch_taken_resolved;
      early_mispredict_is_compressed <= rs_issue_int.is_compressed;
      early_mispredict_is_jalr <= rs_issue_int.is_jalr;
      early_mispredict_is_call <= rs_issue_int.is_call;
      early_mispredict_is_return <= rs_issue_int.is_return;
    end
  end

  // Mark the branch as early-recovered before it can commit. The delayed
  // backend flush uses a separate qualifier so speculative structures can
  // still distinguish early recovery from commit-time flush-after-head.
  logic early_recovery_en;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] early_recovery_tag;
  assign early_recovery_en  = early_mispredict_active;
  assign early_recovery_tag = early_mispredict_tag;

  // Hold dispatch, issue, and dequeue during redirect and RAT restore. The
  // following backend phase blocks stage1 issue and squashes younger RS/FU
  // effects through flush_en and early_backend_flush_tag.
  logic early_backend_recovery_hold;
  assign early_backend_recovery_hold = early_mispredict_pending;

  // --- Output wiring.
  assign o_early_mispredict_active = early_mispredict_active;
  assign o_early_mispredict_pending = early_mispredict_pending;
  // A JAL launch is a capture request too: the flush controller registers the
  // fetch flush from it.
  assign o_early_mispredict_fire = early_launch;
  assign o_early_backend_recovery_pending = early_backend_recovery_pending;
  assign o_early_backend_recovery_pending_next = early_backend_recovery_pending_next;
  assign o_early_backend_flush_tag = early_backend_flush_tag;
  assign o_early_mispredict_tag = early_mispredict_tag;
  assign o_early_mispredict_redirect_pc = early_mispredict_redirect_pc;
  assign o_early_mispredict_checkpoint_id = early_mispredict_checkpoint_id;
  assign o_early_mispredict_is_compressed = early_mispredict_is_compressed;
  assign o_early_mispredict_pc = early_mispredict_pc;
  assign o_early_mispredict_branch_target = early_mispredict_branch_target;
  assign o_early_mispredict_branch_taken = early_mispredict_branch_taken;
  assign o_early_mispredict_is_jalr = early_mispredict_is_jalr;
  assign o_early_mispredict_is_call = early_mispredict_is_call;
  assign o_early_mispredict_is_return = early_mispredict_is_return;
  assign o_early_mispredict_is_jal = early_mispredict_is_jal;
  assign o_early_recovery_en = early_recovery_en;
  assign o_early_recovery_tag = early_recovery_tag;
  assign o_early_backend_recovery_hold = early_backend_recovery_hold;
  assign o_backend_recovery_hold = backend_recovery_hold_q;

`ifndef SYNTHESIS
`ifdef FORMAL
  wire check_reset_seen_q = 1'b1;
`else
  // Random-start simulation must observe reset before checking recovery state.
  logic check_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) check_reset_seen_q <= 1'b1;
`endif
  // Compare the combined hold with independently sampled fatal stop and
  // the early-only hold. The first edge establishes the register relation.
  logic backend_hold_reference_valid_q = 1'b0;
  logic fatal_hold_reference_q;
  always_ff @(posedge i_clk) begin
    backend_hold_reference_valid_q <= 1'b1;
    if (i_rst) fatal_hold_reference_q <= 1'b0;
    else fatal_hold_reference_q <= i_fatal_stop;
    if (check_reset_seen_q && backend_hold_reference_valid_q) begin
      p_backend_hold_exact :
      assert (o_backend_recovery_hold == (o_early_backend_recovery_hold || fatal_hold_reference_q));
    end
  end

  // Sample the PC and instruction length of the not-taken issue that actually
  // launched recovery. The redirect datapath reads the station's link address.
  logic check_not_taken_issue_q = 1'b0;
  logic [XLEN-1:0] check_fallthrough_q;
  always_ff @(posedge i_clk) begin
    check_not_taken_issue_q <= early_mispredict_fire && !branch_taken_resolved;
    if (early_mispredict_fire && !branch_taken_resolved) begin
      check_fallthrough_q <= rs_issue_int.pc + (rs_issue_int.is_compressed ? XLEN'(2) : XLEN'(4));
    end
  end
  logic check_redirect_inputs;
`ifdef FORMAL
  // The standalone inputs can disagree about issue validity or link address.
  // Qualify the property with the issue packet that launched the redirect.
  logic check_redirect_issue_q = 1'b0;
  always_ff @(posedge i_clk) begin
    check_redirect_issue_q <= early_mispredict_fire && rs_issue_int.valid &&
        rs_issue_int.is_branch_class && !rs_issue_int.is_jal &&
        (branch_taken_resolved || rs_issue_int.link_addr == rs_issue_int.pc +
         (rs_issue_int.is_compressed ? XLEN'(2) : XLEN'(4)));
  end
  assign check_redirect_inputs = check_redirect_issue_q;
`else
  assign check_redirect_inputs = check_reset_seen_q && !$isunknown(
      {check_not_taken_issue_q, check_fallthrough_q, o_early_mispredict_redirect_pc,
       o_early_mispredict_branch_taken}
  );
`endif
  always_ff @(posedge i_clk) begin
    if (check_redirect_inputs && !i_rst && o_early_mispredict_active) begin
      p_early_not_taken_redirect_falls_through :
      assert (!check_not_taken_issue_q || (!o_early_mispredict_branch_taken &&
              o_early_mispredict_redirect_pc == check_fallthrough_q));
`ifdef EARLY_BACKEND_HOLD_PROOF
      cover_taken_redirect : cover (o_early_mispredict_branch_taken);
      cover_compressed_fallthrough :
      cover (!o_early_mispredict_branch_taken && o_early_mispredict_is_compressed);
      cover_native_fallthrough :
      cover (!o_early_mispredict_branch_taken && !o_early_mispredict_is_compressed);
`endif
    end
  end

`ifdef EARLY_BACKEND_HOLD_PROOF
  always_ff @(posedge i_clk) begin
    if (backend_hold_reference_valid_q) begin
      cover_fatal_only : cover (fatal_hold_reference_q && !early_mispredict_pending);
      cover_recovery_only : cover (!fatal_hold_reference_q && early_mispredict_pending);
      cover_fatal_and_recovery : cover (fatal_hold_reference_q && early_mispredict_pending);
      cover_flush_and_fatal : cover (flush_all && i_fatal_stop && o_backend_recovery_hold);
      cover_reset_during_hold : cover (i_rst && o_backend_recovery_hold);
    end
  end
`else
  // Compare against the full misprediction flag and qualified JALR bit.
  // A misprediction requires a valid branch update, where the raw and
  // qualified JALR bits agree.
  logic early_mispredict_fire_reference;
  assign early_mispredict_fire_reference = branch_update.mispredicted &&
                                            !early_mispredict_pending &&
                                            !early_backend_recovery_pending &&
                                            rs_issue_int.has_checkpoint &&
                                            (riscv_pkg::EarlyJalrRecovery || !is_jalr_issue) &&
                                            !fence_i_flush && !mispredict_recovery_pending;

  logic check_fire_inputs;
`ifdef FORMAL
  assign check_fire_inputs = check_reset_seen_q;
`else
  assign check_fire_inputs = check_reset_seen_q && !$isunknown(
      {branch_update.mispredicted, is_jalr_issue, rs_issue_int.is_jalr, early_mispredict_fire,
       early_mispredict_fire_reference, branch_mispredicted_direct,
       early_mispredict_payload_capture}
  );
`endif
  always_ff @(posedge i_clk) begin
    if (check_fire_inputs && !i_rst) begin
      p_qualified_jalr_matches_raw_on_mispredict :
      assert (!branch_update.mispredicted || is_jalr_issue == rs_issue_int.is_jalr);
      p_raw_jalr_fire_substitution_exact :
      assert (early_mispredict_fire == early_mispredict_fire_reference);
      // The conditional-branch form equals the flag on every non-JALR issue.
      p_branch_mispredicted_direct_exact :
      assert (rs_issue_int.is_jalr || (branch_mispredicted_direct == branch_update.mispredicted));
      p_fire_implies_payload_capture :
      assert (!early_mispredict_fire || early_mispredict_payload_capture);
      // A JAL launch and a branch payload capture never share a cycle.
      p_jal_fire_excludes_branch_capture :
      assert (!(jal_fire && (early_mispredict_payload_capture || early_mispredict_fire)));
    end
  end

  // A launched JAL recovers to its target, taken, as a non-JALR.
  always_ff @(posedge i_clk) begin
    if (check_reset_seen_q && !i_rst && o_early_mispredict_active &&
        o_early_mispredict_is_jal) begin
      p_early_jal_payload_is_taken_target :
      assert (o_early_mispredict_branch_taken && !o_early_mispredict_is_jalr &&
              !o_early_mispredict_is_return &&
              (o_early_mispredict_redirect_pc == o_early_mispredict_branch_target));
    end
  end
`endif
`endif

endmodule : early_misprediction_recovery
