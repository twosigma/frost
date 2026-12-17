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

module wfi_commit_guard_formal (
    input logic i_clk,
    input logic i_rst,

    input logic i_legal_head_wfi,
    input logic i_head_stored_ready,
    input logic i_slot1_ready,
    input logic i_unrelated_commit_hold,
    input logic i_csr_commit_fire,
    input logic i_trap_mret_commit_hold_q,
    input logic i_trap_pending,
    input logic i_mret_start,
    input logic i_trap_drain_wait,
    input logic i_coherent_head_protected,
    input logic i_int_take_armed,
    input logic i_head_is_amo,
    input logic i_atomic_retire_hold_q,
    input logic i_atomic_head,
    input logic i_prior_commit,
    input logic i_atomic_start_hold,
    input logic i_amo_at_head_shield_q,
    input logic i_atomic_live_shield_q,
    input logic i_coherent_atomic_active,
    input logic i_trap_amo_shield,
    input logic i_device_read_shield_q,
    input logic i_uncached_store_pending,
    input logic i_lq_device_request_pending,
    input logic i_device_start_hold,
    input logic i_router_flush_all,
    input logic i_step_done_set,
    input logic i_step_done_q,
    input logic i_step_armed_q,
    input logic i_coherent_retire_hold,
    input logic i_fatal_stop,
    input logic i_jal_mispredict_retired,
    input logic i_commit_recovery,
    input logic i_full_flush,

    input logic        i_debug_allows_seed,
    input logic        i_higher_arm_d,
    input logic        i_wfi_resume_seed,
    input logic        i_wfi_arm_q,
    input logic        i_past_wfi_q,
    input logic        i_wake_consumed,
    input logic        i_store_commit,
    input logic [63:0] i_rob_trap_pc,
    input logic [63:0] i_interrupt_resume_pc,

    input logic i_valid_wfi_head,
    input logic i_slot1_retires,
    input logic i_serializer_ready,
    input logic i_waiting,
    input logic i_wake,
    input logic i_wake_saved,
    input logic i_retire_permit,
    input logic i_partial_flush,
    input logic i_full_flush_request,
    input logic i_commit_redirect,
    input logic i_early_redirect,
    input logic i_early_recovery_hold,
    input logic i_early_flush_request
);
  logic reset_seen = 1'b0;
  logic hold_from_trap_mret_q = 1'b0;
  logic hold_from_step_q = 1'b0;
  logic hold_from_drain_q = 1'b0;
  logic hold_from_atomic_q = 1'b0;

  typedef enum logic [1:0] {
    RetirementOpen,
    RetirementRecovery,
    RetirementFullFlush
  } retirement_window_t;
  retirement_window_t reference_window;

  // An accepted flush or redirect owns the next retirement window. A
  // full flush also discards a commit redirect received during that window.
  always_ff @(posedge i_clk) begin
    if (i_rst) reference_window <= RetirementOpen;
    else if (i_full_flush_request) reference_window <= RetirementFullFlush;
    else if (i_early_flush_request) reference_window <= RetirementRecovery;
    else if (i_commit_redirect && reference_window != RetirementFullFlush)
      reference_window <= RetirementRecovery;
    else reference_window <= RetirementOpen;
  end

  // Track the four registered causes of the hold. Only an atomic that
  // actually retired under an armed take can hold its successor here.
  always_ff @(posedge i_clk) begin
    if (i_rst || i_full_flush) begin
      hold_from_trap_mret_q <= 1'b0;
      hold_from_step_q      <= 1'b0;
      hold_from_drain_q     <= 1'b0;
      hold_from_atomic_q    <= 1'b0;
    end else begin
      hold_from_trap_mret_q <= i_trap_pending || i_mret_start;
      hold_from_step_q      <= i_step_done_set || i_step_done_q;
      hold_from_drain_q     <= i_trap_drain_wait && !i_coherent_head_protected;
      if (!i_int_take_armed) hold_from_atomic_q <= 1'b0;
      else if (i_slot1_retires && i_head_is_amo) hold_from_atomic_q <= 1'b1;
    end
  end

  // The early redirect closes retirement in its own cycle, before the
  // registered backend flush takes over.
  wire registered_window_open = reference_window == RetirementOpen;
  wire reference_open = registered_window_open && !i_early_redirect;
  wire flush_pending = i_commit_recovery || i_full_flush || i_partial_flush;
  wire early_recovery_idle = !i_early_recovery_hold && !i_early_flush_request;
  wire early_backend_flush = i_partial_flush && !i_commit_recovery && !i_full_flush;
  wire jal_redirect = i_commit_redirect && i_jal_mispredict_retired;
  wire wfi_otherwise_ready = i_legal_head_wfi && i_head_stored_ready && i_serializer_ready &&
      !i_unrelated_commit_hold;
  // Retirement holds that preserve a waiting legal WFI at the ROB head:
  // interrupt/store drain wait, younger-branch early recovery/flush, post-SC
  // coherence retirement hold, and fatal stop. A drain behind a store
  // allows seeding. A drain behind a woken WFI preserves its successor PC.
  wire wfi_preserved_hold = hold_from_drain_q || i_early_recovery_hold || early_backend_flush ||
      i_coherent_retire_hold || i_fatal_stop;

  always_ff @(posedge i_clk) begin
    if (reset_seen && !i_rst) begin
      p_retirement_reference_matches_pending_flush :
      assert (reference_open == !(flush_pending || i_early_recovery_hold));

      if (i_valid_wfi_head && !reference_open)
        p_retirement_no_wfi_during_flush : assert (!i_slot1_retires);

      // A partial flush preserves the waiting head. Check every blocked
      // cycle, including a fresh pulse and an arbitrarily long saved wake.
      if ($past(
              !i_rst && i_waiting && (i_wake || i_wake_saved) && !i_retire_permit && !i_full_flush
          ))
        p_retirement_wake_retained : assert (i_waiting && i_wake_saved && i_serializer_ready);
      if ($past(i_rst || i_full_flush || i_retire_permit || !i_waiting))
        p_retirement_no_stale_wake : assert (!i_wake_saved);
      c_retirement_saved_wake_commits :
      cover (i_waiting && i_wake_saved && !i_wake && i_slot1_retires && $past(early_backend_flush));

      // A complete WFI can receive its wake in any closed window.
      if (!reference_open && wfi_otherwise_ready) begin
        if (early_recovery_idle) begin
          c_retirement_wfi_in_commit_recovery :
          cover (i_commit_recovery && i_partial_flush && !i_full_flush && $past(jal_redirect));
          c_retirement_wfi_in_early_flush :
          cover (i_partial_flush && !i_commit_recovery && !i_full_flush);
          c_retirement_wfi_in_full_flush : cover (i_full_flush && !i_commit_recovery);
        end
        c_retirement_wfi_in_early_redirect :
        cover (registered_window_open && i_early_recovery_hold && !flush_pending);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) reset_seen <= 1'b1;

    // The registered drain hold bridges a retiring WFI and the armed take.
    // Check both outcomes at the actual wrapper and trap unit inputs.
    if (reset_seen && !$past(i_rst)) begin
      if ($past(
              i_atomic_head && (i_prior_commit || !i_amo_at_head_shield_q)
          ) && ($past(
              i_int_take_armed
          ) || $past(
              !i_rst && i_trap_drain_wait, 2
          )))
        p_wfi_interrupt_blocks_new_atomic : assert (i_atomic_start_hold && !i_amo_at_head_shield_q);
      if ($past(i_atomic_head && !i_prior_commit && i_amo_at_head_shield_q))
        p_wfi_admitted_atomic_stays_protected :
        assert (!i_atomic_start_hold && i_amo_at_head_shield_q);
      c_wfi_armed_before_atomic :
      cover ($past(
          reset_seen && !i_rst && i_valid_wfi_head && i_slot1_retires && i_trap_drain_wait, 2
      ) && $past(
          i_atomic_head && hold_from_drain_q && !i_int_take_armed
      ) && i_int_take_armed && i_atomic_start_hold && !i_trap_amo_shield);
      // A deferred atomic holds SC/LR/AMO issue via atomic_start_hold_q. It
      // must not acquire or retain the store-side device interrupt shield
      // across a clear or commit-releasing shield boundary, or interrupt entry
      // and uncached SC completion would wait on each other indefinitely.
      if (!i_rst && i_atomic_start_hold && $past(
              reset_seen && !i_rst && !i_lq_device_request_pending &&
              (!i_device_read_shield_q || i_prior_commit)
          )) begin
        p_wfi_no_deferred_store_shield :
        assert (!i_device_read_shield_q && !i_amo_at_head_shield_q && !i_atomic_live_shield_q);
        c_wfi_precise_gap :
        cover (i_int_take_armed && !i_trap_amo_shield && !i_device_read_shield_q && $past(
            !i_router_flush_all && i_atomic_head && i_uncached_store_pending &&
            hold_from_drain_q && !i_int_take_armed && i_prior_commit && !i_step_done_q
        ));
      end
      // An already-admitted atomic (amo_at_head_shield_q held without a prior
      // commit) must not be blocked from acquiring or retaining its store-side
      // device shield when an interrupt drains or arms.
      if (!i_rst && $past(
              reset_seen && !i_rst && !i_router_flush_all && i_atomic_head && !i_prior_commit &&
              i_amo_at_head_shield_q && !i_step_done_q &&
              (i_device_read_shield_q || (i_uncached_store_pending && !i_device_start_hold))
          )) begin
        p_wfi_admitted_atomic_keeps_device_shield :
        assert (i_device_read_shield_q && !i_atomic_start_hold);
        c_wfi_admitted_store_shield_under_irq :
        cover (i_int_take_armed && i_device_read_shield_q && !i_atomic_start_hold && $past(
            !i_lq_device_request_pending && i_uncached_store_pending &&
            !i_device_read_shield_q && (hold_from_drain_q || i_int_take_armed)
        ));
      end
    end
    if (i_coherent_atomic_active)
      p_wfi_coherent_ownership_shields_entry : assert (i_trap_amo_shield);

    // Inductive invariants on cpu_ooo's real hold and single-step registers.
    if (reset_seen) begin
      p_wfi_hold_decomp :
      assert (i_atomic_retire_hold_q == hold_from_atomic_q &&
              i_trap_mret_commit_hold_q ==
              (hold_from_trap_mret_q || hold_from_step_q || hold_from_drain_q ||
               hold_from_atomic_q));
      p_wfi_step_done_implies_armed : assert (!i_step_done_q || i_step_armed_q);
      p_wfi_step_hold_implies_armed_or_flush :
      assert (!hold_from_step_q || i_step_armed_q || i_full_flush);

      // Higher-priority resume arms (trap/xRET, slot-2, slot-1 commit) always
      // suppress the WFI arm on the next cycle.
      if ($past(i_higher_arm_d)) p_wfi_higher_arm_blocks_wfi_arm : assert (!i_wfi_arm_q);
    end

    // The mux selects a registered arm. Use the ROB gate from the edge that
    // captured this arm and its head: outside holds that intentionally preserve
    // a waiting head WFI, slot 1 was ready; unconditionally, the seeded head
    // was a legal non-discarded WFI and interrupt_resume_pc carries its PC+4.
    // A WFI exposed behind an atomic's pending take has never waited, so
    // the atomic hold excludes it even when wfi_preserved_hold is set.
    if (reset_seen && i_wfi_arm_q) begin
      if (!$past(wfi_preserved_hold)) p_wfi_arm_passes_slot1_gate : assert ($past(i_slot1_ready));
      p_wfi_arm_legal_not_discarded :
      assert ($past(
          i_legal_head_wfi && !i_full_flush && !i_commit_recovery && i_debug_allows_seed &&
          !i_higher_arm_d && !hold_from_atomic_q
      ));
      p_wfi_arm_saves_successor : assert (i_interrupt_resume_pc == $past(i_rob_trap_pc) + 64'd4);
    end

    if (reset_seen && !i_rst) begin
      // The connected driver checks the standalone contracts on their real sources.
`ifdef FVTRI_049
      a_csr_serializes_wfi : assert (!(i_csr_commit_fire && i_legal_head_wfi));
      a_trap_mret_owns_head :
      assert (!((i_trap_pending || i_mret_start || hold_from_trap_mret_q) && i_legal_head_wfi));
      if (i_legal_head_wfi) a_wfi_complete : assert (i_head_stored_ready);
`else
      // Surrounding contracts of blackboxed dispatch/commit_actions/trap_unit:
      // 1. CSR dispatch serialization prevents a following WFI from occupying
      //    the ROB head during csr_commit_fire.
      a_csr_serializes_wfi : assume (!(i_csr_commit_fire && i_legal_head_wfi));
      // 2. An exceptional head or xRET stays pinned at the ROB head until
      //    flush_all discards younger entries, so trap_pending, mret_start, and
      //    their registered hold never coincide with a legal head WFI.
      a_trap_mret_owns_head :
      assume (!((i_trap_pending || i_mret_start || hold_from_trap_mret_q) && i_legal_head_wfi));
      // 3. A legal WFI completes at allocation and has no held result. The
      //    serializer can still wait for an interrupt.
      if (i_legal_head_wfi) a_wfi_complete : assume (i_head_stored_ready);
`endif

      // Illegal, flushed, commit-recovering, or debug/stepped heads never seed.
      if (!i_legal_head_wfi || i_full_flush || i_commit_recovery || !i_debug_allows_seed)
        p_wfi_discarded_or_illegal_no_seed : assert (!i_wfi_resume_seed);
      if ($past(i_slot1_retires)) p_wfi_new_head_no_seed_history : assert (!i_past_wfi_q);
      // The retiring instruction owns the interrupt boundary for the entire
      // drain. Distinguish WFI retirement from an ordinary store commit.
      p_wfi_wake_consumed :
      assert (i_wake_consumed == (hold_from_drain_q && $past(
          i_wake_consumed || (i_slot1_retires && i_valid_wfi_head)
      )));
      if (i_wake_consumed)
        p_wfi_held_head_cannot_start_seed : assert (!i_wfi_resume_seed && !i_past_wfi_q);
      if (i_legal_head_wfi && i_debug_allows_seed && !i_full_flush && !i_commit_recovery &&
          hold_from_drain_q && $past(
              i_store_commit && !i_valid_wfi_head
          )) begin
        p_wfi_store_drain_seeds : assert (i_wfi_resume_seed);
        c_wfi_store_drain_seeds : cover (i_wfi_resume_seed);
      end
      c_wfi_successor_held :
      cover (i_legal_head_wfi && hold_from_drain_q && !i_wfi_resume_seed && $past(
          i_legal_head_wfi && i_slot1_retires
      ));

      c_wfi_arm : cover (i_wfi_arm_q);
      // Cover each blocked head with the higher-priority arms idle.
      if (i_legal_head_wfi && i_debug_allows_seed && !i_higher_arm_d && !i_slot1_ready) begin
        c_wfi_head_in_commit_recovery :
        cover (i_commit_recovery && !i_full_flush && $past(i_jal_mispredict_retired));
        c_wfi_head_in_full_flush : cover (i_full_flush && !i_commit_recovery);
      end
      // Witness preserved-WFI holds that intentionally allow seeding while
      // blocking retirement, plus free CSR commits, illegal WFI, and step hold.
      c_wfi_arm_during_drain_hold :
      cover (i_wfi_arm_q && $past(hold_from_drain_q) && !$past(i_slot1_ready));
      c_wfi_arm_during_early_recovery :
      cover (i_wfi_arm_q && $past(i_early_recovery_hold) && !$past(i_slot1_ready));
      c_wfi_arm_during_early_flush :
      cover (i_wfi_arm_q && $past(early_backend_flush) && !$past(i_slot1_ready));
      // With no higher-priority arm, the atomic hold still blocks the raw
      // WFI seed even when the drain would allow a waiting WFI to seed.
      c_wfi_atomic_hold_blocks_seed_during_drain :
      cover (!i_wfi_arm_q && $past(
          reset_seen && !i_rst && i_wfi_resume_seed && !i_higher_arm_d &&
          hold_from_atomic_q && hold_from_drain_q
      ));
      c_wfi_csr_commit_fire_active : cover (i_csr_commit_fire);
      c_wfi_illegal_head_no_seed :
      cover (i_valid_wfi_head && !i_legal_head_wfi && !i_wfi_resume_seed);
      c_wfi_step_hold_blocks_seed :
      cover (i_legal_head_wfi && hold_from_step_q && !i_wfi_resume_seed);
    end
  end
`ifdef FVTRI_049
  logic csr_prev, ret_seen;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      csr_prev <= 0;
      ret_seen <= 0;
    end else begin
      if (i_csr_commit_fire) csr_prev <= 1;
      else if (i_slot1_retires || i_full_flush) csr_prev <= 0;
      if (i_mret_start) ret_seen <= 1;
      else if (i_legal_head_wfi) ret_seen <= 0;
      if (reset_seen && i_legal_head_wfi) begin
        c_csr_then_wait : cover (csr_prev && i_wfi_resume_seed);
        c_return_then_wait : cover (ret_seen && !i_trap_mret_commit_hold_q && i_wfi_resume_seed);
        c_priority : cover (i_wfi_resume_seed && i_higher_arm_d);
      end
    end
  end
`endif

endmodule

bind cpu_ooo wfi_commit_guard_formal wfi_guard (
    .i_clk(i_clk),
    .i_rst(rst_self),
    .i_legal_head_wfi(head_valid && rob_head_is_wfi && rob_trap_cause == '0),
    .i_head_stored_ready(u_tomasulo.u_rob.head_stored_ready),
    .i_slot1_ready(u_tomasulo.u_rob.commit_ready_early),
    .i_unrelated_commit_hold(i_fatal_stop || csr_commit_fire || trap_mret_commit_hold_q ||
                            coherent_retire_hold || vec_commit_hold),
    .i_csr_commit_fire(csr_commit_fire),
    .i_trap_mret_commit_hold_q(trap_mret_commit_hold_q),
    .i_trap_pending(trap_pending),
    .i_mret_start(mret_start),
    .i_trap_drain_wait(trap_drain_wait),
    .i_coherent_head_protected(coherent_head_protected),
    .i_int_take_armed(int_take_armed),
    .i_head_is_amo(rob_head_is_amo),
    .i_atomic_retire_hold_q(atomic_retire_hold_q),
    .i_atomic_head(head_valid && rob_head_is_amo),
    .i_prior_commit(rob_commit_valid),
    .i_atomic_start_hold(u_tomasulo.i_atomic_start_hold),
    .i_amo_at_head_shield_q(amo_at_head_shield_q),
    .i_atomic_live_shield_q(atomic_live_shield_q),
    .i_coherent_atomic_active(coherent_atomic_active),
    .i_trap_amo_shield(trap_amo_shield),
    .i_device_read_shield_q(device_read_shield_q),
    .i_uncached_store_pending(uncached_store_pending),
    .i_lq_device_request_pending(lq_device_request_pending),
    .i_device_start_hold(device_start_hold),
    .i_router_flush_all(lq_router_flush_all),
    .i_step_done_set(step_done_set),
    .i_step_done_q(step_done_q),
    .i_step_armed_q(step_armed_q),
    .i_coherent_retire_hold(coherent_retire_hold),
    .i_fatal_stop(i_fatal_stop),
    .i_jal_mispredict_retired(rob_commit_misprediction_raw && rob_commit_comb.is_jal &&
                              !rob_commit_comb.is_wfi),
    .i_commit_recovery(mispredict_recovery_pending),
    .i_full_flush(flush_all),
    .i_debug_allows_seed(!csr_debug_mode && !step_armed_q),
    .i_higher_arm_d(trap_or_xret_taken || rob_commit_2_valid_raw || rob_commit_valid_raw),
    .i_wfi_resume_seed(wfi_resume_seed),
    .i_past_wfi_q(resume_pc_past_wfi_q),
    .i_wake_consumed(wfi_wake_consumed_q),
    .i_store_commit(rob_commit_valid_raw && rob_commit_comb.is_store),
    // Use the registered selects in interrupt_resume_pc's priority order.
    .i_wfi_arm_q(resume_wfi_q && !(resume_take_q || resume_commit_2_q || resume_commit_q)),
    .i_rob_trap_pc(rob_trap_pc),
    .i_interrupt_resume_pc(interrupt_resume_pc),
    .i_valid_wfi_head(head_valid && rob_head_is_wfi),
    .i_slot1_retires(rob_commit_valid_raw),
    .i_serializer_ready(!u_tomasulo.u_rob.commit_stall_for_retire),
    .i_waiting(u_tomasulo.u_rob.serial_state == riscv_pkg::SERIAL_WFI_WAIT),
    .i_wake(u_tomasulo.u_rob.i_interrupt_pending),
    .i_wake_saved(u_tomasulo.u_rob.rob_serializer_inst.wfi_wake_q),
    .i_retire_permit(u_tomasulo.u_rob.rob_serializer_inst.retire_permit),
    .i_partial_flush(flush_en),
    .i_full_flush_request(trap_taken || xret_taken || fence_class_flush_event),
    .i_commit_redirect(misprediction_flush_controller_inst.commit_is_misprediction),
    .i_early_redirect(early_mispredict_active),
    .i_early_recovery_hold(u_tomasulo.u_rob.i_early_recovery_en),
    .i_early_flush_request(early_backend_recovery_pending_next)
);
