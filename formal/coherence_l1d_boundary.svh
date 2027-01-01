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

// verilog_syntax: parse-as-module-body

`ifdef L1D_ACQUIRE_PROOF
// A slot resets to an ordinary read and only accepts a valid read kind.
// Induction can otherwise start with the reserved fourth encoding.
logic f_acquire_kinds_legal;
always_comb begin
  f_acquire_kinds_legal = 1'b1;
  for (int slot = 0; slot < 8; slot++) f_acquire_kinds_legal &= rd_kind_q[slot] <= ReadAMO;
end
always_ff @(posedge i_clk) if (!i_rst) p_acquire_kinds_legal : assert (f_acquire_kinds_legal);

// The look-ahead launch requires a free load endpoint and excludes an
// atomic. The controller cannot start an atomic while that lookup waits.
always_ff @(posedge i_clk)
  if (!i_rst && active && operation_q == LookaheadOp &&
      (phase_q == Lookup || phase_q == LookupWait))
    p_acquire_lookahead : assert (!atomic_q);
`ifdef L1D_PHASE_PROOF
// A clean maintenance visit can skip the write pipe. Otherwise the
// retiring actions still describe the selected operation. Endpoint zero
// cannot install before receiving a grant, and prefetch is disabled.
always_ff @(posedge i_clk)
  if (!i_rst) begin
    if (active && phase_q == UpdateWait && (operation_q != MaintOp || update_done))
      p_phase_actions : assert (retiring == write_actions);
    if (active && operation_q == AtomicWriteOp &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Update || phase_q == UpdateWait))
      p_phase_write : assert (atomic_write_q);
    if (|f_ep_phase[0][3:1]) p_phase_install_zero : assert (!installed_q[0]);
    p_phase_no_prefetch : assert (ld_prefetch_q == '0);
    if (atomic_write_q && atomic_sc_q) p_phase_committed : assert (sc_committed_q);
    if (local_turn_q) p_phase_turn : assert (phase_q == Idle && !probe_valid_q && !o_r_valid);
  end
`define L1D_CHECK_CONTROL
`endif
`elsif STREAM_UNBOUNDED_PROOF
`define L1D_CHECK_CONTROL
`else
// Exercise the triggers in the original CPU contract, including the two
// arms of p_atomic_store_exclusive separately. The last goal deliberately
// tests whether a producer violation can ever reach that assertion.
logic [7:0] f_retired_ids_q;
logic f_local_grant_wait_q;
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    f_retired_ids_q <= 0;
    f_local_grant_wait_q <= 0;
  end else if (f_past_valid && active) begin
    if (o_read_valid && i_read_ready) f_retired_ids_q[o_read_id] <= 1;
    if (i_read_valid) f_retired_ids_q[i_read_id] <= 0;
    f_local_grant_wait_q <= atomic_q && atomic_local_q && atomic_sc_q &&
        atomic_granted_q && !atomic_written_q && !(|i_write_mask);
    c_boundary_id_reused : cover (i_read_valid && f_retired_ids_q[i_read_id]);
    c_boundary_sc_accept : cover (i_sc_valid && o_sc_ready);
    c_boundary_local_check : cover (phase_q == LocalCheck);
    c_boundary_delayed_sc :
    cover (f_local_grant_wait_q && |i_write_mask && i_write_atomic && i_write_sc && atomic_local_q);
    c_boundary_probe_checked :
    cover (i_p_valid && o_p_ready &&
        probe_in.opcode == coherence_pkg::ProbeRead && atomic_q && !atomic_local_q &&
        atomic_sc_q && sc_checked_q && probe_in.addr == acquisition_q.addr);
    c_boundary_sc_store_pressure : cover (i_sc_valid && o_sc_ready && store_push);
  end
end
`endif

`ifdef L1D_CHECK_CONTROL
`undef L1D_CHECK_CONTROL
// Both the stream control and three-endpoint phase tasks prove these
// seventeen invariants together with their goals.
wire f_probe_service = phase_q == Lookup || phase_q == LookupWait ||
    phase_q == Update || phase_q == ProbeAbsorb || phase_q == ProbeReply;

always_comb begin
  p_stream_ctrl_active : assert (i_rst || active || i_fatal_stop || o_fatal);
  if (f_past_valid) begin
    // A full probe owns the controller through the reply handshake. A
    // filter reply may overlap local work after the discarded fast lookup.
    if (o_r_valid && !pf_reply_q) p_stream_ctrl_full : assert (probe_valid_q && phase_q == Idle);
    if (pf_reply_q)
      p_stream_ctrl_filter :
      assert (o_r_valid && !probe_valid_q && probe_q.opcode != coherence_pkg::ProbeInvalidate);
    // A stopped controller may retain the canceled lookup after R drains.
    if (pf_skip_q)
      p_stream_ctrl_fast :
      assert ((!active || pf_reply_q) && phase_q == Lookup && operation_q == ProbeOp);
    if (probe_valid_q)
      p_stream_ctrl_probe : assert (phase_q == Idle || (operation_q == ProbeOp && f_probe_service));
    if (active && operation_q == ProbeOp && f_probe_service)
      p_stream_ctrl_lookup : assert (probe_valid_q || pf_fast_q);
    if (active && (phase_q == ProbeAbsorb || phase_q == ProbeReply))
      p_stream_ctrl_reply : assert (probe_valid_q && operation_q == ProbeOp);
    if (probe_valid_q && probe_q.opcode == coherence_pkg::ProbeInvalidate &&
        (phase_q == Update || phase_q == ProbeAbsorb || phase_q == ProbeReply))
      p_stream_ctrl_invalidate : assert (reply_q.state == coherence_pkg::Invalid);
    if (active && phase_q == Freeze)
      p_stream_ctrl_freeze : assert (operation_q == GrantOp || operation_q == MaintOp);

    // Endpoint zero carries the local atomic or store transaction. Its
    // acquisition class must agree with the retiring grant metadata.
    if (operation_q == GrantOp && phase_q != Idle && grant_prefetch_q)
      p_stream_ctrl_prefetch : assert (grant_ep_q != 0);
    if (active && operation_q == GrantOp && grant_ep_q == 0 &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
         phase_q == Update || phase_q == UpdateWait))
      p_stream_ctrl_store : assert (grant_store_q == acquisition_store_q);
    if (phase_q == LocalReadReady) p_stream_ctrl_read : assert (operation_q == ReadOp);
    if (phase_q == LocalCheck)
      p_stream_ctrl_check : assert (operation_q == ReadOp || operation_q == SCOp);
    if (request_live && acquisition_q.opcode == coherence_pkg::StoreConditional) begin
      p_stream_ctrl_sc : assert (acquisition_sc_q && !acquisition_store_q);
      if (written_q) p_stream_ctrl_written : assert (atomic_written_q);
    end
    if (operation_q == SCOp && (phase_q == Lookup || phase_q == LookupWait ||
        phase_q == LocalCheck || phase_q == Acquire))
      p_stream_ctrl_acquire : assert (atomic_q && atomic_sc_q && !request_live);
    if (phase_q == LocalRelease && atomic_granted_q)
      p_stream_ctrl_release : assert (atomic_written_q);
  end
end
`endif

`ifdef WRITE_OVERLAP_PROOF
// The local ownership model leaves update_ready free, even during a write.
// Count from acceptance, independently of the array's completion signal.
wire f_write_accept = active && array_update_phase && update_ready;
logic f_write_masked_q, f_write_due_q;
// Probes bypass UpdateWait. Maintenance can enter it without a write.
wire f_retire_accept = f_write_accept && operation_q != ProbeOp && operation_q != MaintOp;
wire f_retire_wait = phase_q == UpdateWait && operation_q != MaintOp;
logic f_retire_first_q, f_retire_due_q;
wire f_retire_grant = operation_q == GrantOp;
wire f_retire_load = f_retire_grant && grant_ep_q != '0 && !selected_grant_store;
wire f_retire_store = operation_q == StoreOp || (f_retire_grant && selected_grant_store);
// Account for independent clears in the same cycle as a load installation.
wire [7:0] f_release_mask = ep_release[0] && !ep_store[0] && !acquisition_sc_q ?
    8'd1 << acquisition_read_q : '0;
wire [7:0] f_failure_mask = fail_owner_q ? 8'd1 << fail_clear_slot_q : '0;
wire [7:0] f_install_mask = f_retire_due_q && f_retire_load ? 8'd1 << fill_read_slot : '0;
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    f_write_masked_q <= 1'b0;
    f_write_due_q <= 1'b0;
    f_retire_first_q <= 1'b0;
    f_retire_due_q <= 1'b0;
  end else begin
    f_write_masked_q <= f_write_accept && |update_mask_q;
    f_write_due_q <= f_write_masked_q || (f_write_accept && !(|update_mask_q));
    f_retire_first_q <= f_retire_accept && |update_mask_q;
    f_retire_due_q <= f_retire_first_q || (f_retire_accept && !(|update_mask_q));
    p_retire_completion : assert (update_done == f_write_due_q);
    c_retire_tag :
    cover (update_done && !update_ready && $past(
        !i_rst && f_write_accept && operation_q == ProbeOp && !(|update_mask_q)
    ));
    if (f_past_valid && $past(
            !i_rst && active && f_retire_wait && operation_q == AtomicWriteOp && atomic_local_q
        ))
      p_retire_atomic :
      assert (atomic_done_q == $past(
          f_retire_due_q
      ) && phase_q == ($past(
          f_retire_due_q
      ) ? LocalRelease : UpdateWait));
    if (active) begin
      // Rule out an unused endpoint, a speculative grant or a twin in
      // the induction state, including a stalled lookup or write offer.
      if (f_retire_grant && (phase_q == Lookup || phase_q == LookupWait ||
          phase_q == Freeze || phase_q == Update || phase_q == UpdateWait))
        p_retire_endpoint : assert (int'(grant_ep_q) < MISSES && !grant_prefetch_q);
      if (phase_q == Freeze || phase_q == Update || phase_q == UpdateWait)
        p_retire_operation :
        assert (f_retire_grant || operation_q == StoreOp ||
            operation_q == AtomicWriteOp || operation_q == MaintOp ||
            (phase_q == Update && operation_q == ProbeOp));
      p_retire_wait : assert (f_retire_wait == (f_retire_first_q || f_retire_due_q));
      if (f_retire_wait) begin
        p_retire_owner : assert (retiring == write_actions);
        p_retire_commit :
        assert (update_done == f_retire_due_q &&
            update_complete == f_retire_due_q && write_commit == f_retire_due_q);
        p_retire_pop : assert (store_pop == (f_retire_due_q && f_retire_store));
        p_retire_install :
        assert (grant_install == (f_retire_due_q && f_retire_grant) &&
            ep_install == (grant_install ? EpSlots'(1) << grant_ep_q : '0));
        p_retire_clear :
        assert (rd_owner_clear == (f_release_mask | f_failure_mask | f_install_mask));
      end
      if (next_lookup)
        p_retire_handoff :
        assert (f_retire_due_q && $onehot(
            {next_grant_q, next_store_q, next_read_q}
        ) && (!next_grant_q || !f_retire_grant || next_grant_ep_q != grant_ep_q));

      // A high ready in the first wait cycle cannot retire the operation.
      // A low ready at completion cannot delay it or redirect its effects.
      if (f_retire_due_q && !update_ready && $past(
              f_retire_first_q && update_ready && !update_done && !write_commit
          )) begin
        c_retire_grant :
        cover (next_grant_q && f_retire_load && grant_install &&
            ep_install[grant_ep_q] && !ep_install[next_grant_ep_q] &&
            rd_owner_clear[fill_read_slot]);
        c_retire_atomic : cover (operation_q == AtomicWriteOp && atomic_local_q && write_commit);
        c_retire_read : cover (next_read_q && store_pop);
        c_retire_store : cover (next_store_q && f_retire_load && grant_install && !store_pop);
      end
    end
  end
end

`ifdef L1D_RETIRE_COVER
// Offer a pair of loads, a store and a load in either order, a local
// atomic or a probe. The array cutpoints and grant arrival times stay free.
(* anyconst *) logic [2:0] f_traffic;
(* anyconst *) logic [4:0] f_second;
logic [4:0] f_age = 0;
wire f_pair = f_traffic == 0;
wire f_store_first = f_traffic == 1;
wire f_store_last = f_traffic == 2;
wire f_amo = f_traffic == 3;
wire f_probe = f_traffic == 4;
wire f_first_offer = f_age == 4;
wire f_second_offer = f_age == f_second && f_age > 4;
wire f_offer_load = (f_first_offer && (f_pair || f_store_last || f_amo)) ||
    (f_second_offer && (f_pair || f_store_first));
wire f_offer_store = (f_first_offer && f_store_first) || (f_second_offer && f_store_last) ||
    (f_amo && atomic_granted_q && !atomic_written_q && !atomic_write_q);
always_ff @(posedge i_clk) begin
  f_age <= f_age + 1'b1;
  assume (i_rst == !f_past_valid);
  assume (!i_fatal_stop && !i_maint_valid && !i_sc_valid && !i_sc_commit);
  assume (!i_u_valid && !i_wa_valid && i_d_ready == '1 && i_c_ready == 0);
  assume (i_p_valid == (f_first_offer && f_probe));
  assume (i_address == (f_first_offer || f_amo ? 32'h80000000 : 32'h80001020));
  assume (i_read_valid == f_offer_load && i_read_id == 3'(!f_first_offer));
  assume (i_read_kind == (f_amo ? ReadAMO : ReadLoad) && i_read_size == 3 && i_read_tag == 0);
  assume (i_atomic_protected == f_amo && i_write_atomic == f_amo && !i_write_sc);
  assume (i_write_mask == (f_offer_store ? 8'hff : 0) && i_write_tag == 0);
  assume (!i_write_more && !i_next_same);
end
`endif
`endif
