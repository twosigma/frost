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

// Store-record and twin lemmas for the grant proof with cbo.zero and
// full-line stores enabled (GRANT_LINE_PROOF). The record-shape lemmas restate
// the store buffer's own invariants on the outputs the controller reads.
// Ring indices are unsigned and truncate after each adjacent-slot operation.
function automatic logic [StoreIdxBits-1:0] f_gl_next(input logic [StoreIdxBits-1:0] slot);
  f_gl_next = slot + StoreIdxBits'(1'b1);
endfunction
function automatic logic [StoreIdxBits-1:0] f_gl_prev(input logic [StoreIdxBits-1:0] slot);
  f_gl_prev = slot - StoreIdxBits'(1'b1);
endfunction
// Phase classification for the array consistency proof. Freeze accepts a
// victim from a grant, maintenance or a twin; probes never enter that phase.
always_ff @(posedge i_clk)
  if (!i_rst && phase_q == Freeze)
    p_gl_freeze_op :
    assert (operation_q == GrantOp || operation_q == MaintOp ||
        (TwinLine && operation_q == TwinOp));
always_ff @(posedge i_clk)
  if (!i_rst)
    p_gl_way_range :
    assert (int'(way_q) < WAYS && int'(maint_way_q) < WAYS &&
        int'(f_arr_visit_way) < WAYS && int'(array_way) < WAYS);
logic [STORE_RECORDS-1:0] f_gl_lower, f_gl_twin, f_gl_upper, f_gl_shape;
always_comb
  for (int slot = 0; slot < STORE_RECORDS; slot++) begin
    // A lower zero record is the youngest with its twin waiting, or its twin
    // follows it.
    f_gl_lower[slot] = !(store_valid[slot] && store_zero[slot] && !store_twin[slot]) ||
        (StoreIdxBits'(slot) == f_youngest ? store_twin_pending :
         store_valid[f_gl_next(StoreIdxBits'(slot))]
            && store_twin[f_gl_next(StoreIdxBits'(slot))] &&
         store_addr[f_gl_next(StoreIdxBits'(slot))][ADDR_WIDTH-1:6]
            == store_addr[slot][ADDR_WIDTH-1:6]);
    // A twin follows its lower record, unless that record has popped: a zero
    // twin a lower zero record, a data twin its full pair's acquired lower
    // record.
    f_gl_twin[slot] = !(store_valid[slot] && store_twin[slot]) ||
        StoreIdxBits'(slot) == store_head_index ||
        (store_valid[f_gl_prev(StoreIdxBits'(slot))]
            && !store_twin[f_gl_prev(StoreIdxBits'(slot))] &&
         store_upper[slot] &&
         store_addr[f_gl_prev(StoreIdxBits'(slot))][ADDR_WIDTH-1:6]
            == store_addr[slot][ADDR_WIDTH-1:6] &&
         (store_zero[slot] ? store_zero[f_gl_prev(StoreIdxBits'(slot))] :
          !store_zero[f_gl_prev(StoreIdxBits'(slot))]
            && store_full[f_gl_prev(StoreIdxBits'(slot))] &&
          store_acquired[f_gl_prev(StoreIdxBits'(slot))]));
    // An upper record's predecessor is valid, older, and holds the same
    // block's lower sector.
    f_gl_upper[slot] = !store_upper[slot] ||
        (store_valid[slot] && StoreIdxBits'(slot) != store_head_index &&
         store_valid[f_gl_prev(StoreIdxBits'(slot))]
            && !store_addr[f_gl_prev(StoreIdxBits'(slot))][5] &&
         store_addr[slot][5] &&
         store_addr[f_gl_prev(StoreIdxBits'(slot))][ADDR_WIDTH-1:6]
            == store_addr[slot][ADDR_WIDTH-1:6]);
    // Zero records are sealed, fully masked block sectors; a twin is an upper
    // sector, zero or a sealed full data twin; full means fully masked.
    f_gl_shape[slot] = store_addr[slot][4:0] == 0 && (!store_valid[slot] ||
        ((!store_zero[slot] || (store_sealed[slot] && f_gl_mask[slot] == '1 &&
          store_addr[slot][5] == store_twin[slot] && store_addr[slot][4:0] == 0)) &&
         (!store_twin[slot] || (store_addr[slot][5] &&
          (store_zero[slot] || (FPairLine && store_sealed[slot] && store_full[slot])) &&
          (HOME_LINE_BYTES == 32 || StoreIdxBits'(slot) == store_head_index
            || !store_acquired[slot]))) &&
         store_full[slot] == &f_gl_mask[slot]));
  end
// Read-ownership stage: facts the 8-step ownership induction proves with the
// read ownership lemmas.
always_ff @(posedge i_clk)
  if (!i_rst) begin
    // Only an owed twin runs TwinOp. Its endpoint installed the lower record
    // and waits in Done until the twin installs.
    if (phase_q != Idle && operation_q == TwinOp) p_owned_line_twin_op : assert (twin_owed);
    // A probe is the only other operation that runs while a twin is owed.
    if (twin_owed && phase_q != Idle)
      p_owned_line_twin_only :
      assert (
          (operation_q == TwinOp && (phase_q == Lookup || phase_q == LookupWait ||
           phase_q == Freeze || phase_q == Update || phase_q == UpdateWait)) ||
          (operation_q == ProbeOp && (phase_q == Lookup || phase_q == LookupWait ||
           phase_q == Update || phase_q == ProbeAbsorb || phase_q == ProbeReply)));
    if (twin_owed)
      p_owned_line_twin_ep :
      assert (int'(twin_ep_q) < MISSES && live[twin_ep_q] &&
          installed_q[twin_ep_q] && f_ep_phase[twin_ep_q][4] &&
          (twin_ep_q == '0 ? !done_q && !atomic_granted_q : !ld_done_q[twin_ep_q]));
    // Local checks serve an AMO read or an SC, and only probes absorb or
    // reply.
    if (phase_q == LocalCheck)
      p_owned_line_local_op : assert (operation_q == ReadOp || operation_q == SCOp);
    if (phase_q == ProbeAbsorb || phase_q == ProbeReply)
      p_owned_line_probe_op : assert (operation_q == ProbeOp);
  end
// Each endpoint's request sector and class. With 64-byte home lines, a
// GetMZero endpoint holds both sectors of its block from acceptance until its
// twin installs (Done); f_gl_pair_pending marks that span.
logic [MISSES-1:0] f_gl_zero_request, f_gl_pair_pending, f_gl_class;
logic [ADDR_WIDTH-6:0] f_gl_sector[MISSES];
for (genvar ep = 0; ep < MISSES; ep++) begin : gen_gl_endpoint
  coh_d_t request;
  coh_g_t response;
  assign request = o_d[ep];
  assign response = ep_grant[ep];
  assign f_gl_sector[ep] = request.addr[ADDR_WIDTH-1:5];
  assign f_gl_zero_request[ep] = request.opcode == coherence_pkg::GetMZero;
  assign f_gl_pair_pending[ep] = HOME_LINE_BYTES == 64 && live[ep] && ep_store[ep] &&
      f_gl_zero_request[ep] &&
      ((|f_ep_phase[ep][3:1]) || (f_ep_phase[ep][4] && !ep_done_valid[ep]));
  // A live endpoint's store class matches its request, its zero flag records
  // a GetMZero, and only a GetMZero receives GrantMZero.
  assign f_gl_class[ep] = !live[ep] || (ep_store[ep] == coherence_pkg::is_getm(
      request.opcode
  ) && f_ep_zero_q[ep] == f_gl_zero_request[ep] &&
      (!(|f_ep_phase[ep][6:3]) || response.error || response.opcode != coherence_pkg::GrantMZero ||
       (HOME_LINE_BYTES == 64 && f_gl_zero_request[ep])));
end
logic f_gl_pair_distinct, f_gl_pair_sample, f_gl_records, f_gl_pair_acquire;
logic f_gl_order, f_gl_path;
logic [ADDR_WIDTH-6:0] f_gl_upper_sector;
always_comb begin
  f_gl_pair_distinct = 1'b1;
  f_gl_pair_sample = 1'b1;
  f_gl_records = 1'b1;
  f_gl_pair_acquire = 1'b1;
  f_gl_order = 1'b1;
  f_gl_path = 1'b1;
  f_gl_upper_sector = '0;
  for (int ep = 0; ep < MISSES; ep++) begin
    f_gl_upper_sector = {f_gl_sector[ep][ADDR_WIDTH-6:1], 1'b1};
    // No acquisition in progress targets a pending pair's upper sector: a
    // read or a prefetch was selected while the pair's upper record blocked
    // it, and a store or look-ahead selects only records that the upper
    // record precedes.
    if (f_gl_pair_pending[ep] && lookup_addr_q[ADDR_WIDTH-1:5] == f_gl_upper_sector &&
        (((operation_q == ReadOp || operation_q == StoreOp || operation_q == LookaheadOp) &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == LocalCheck ||
           phase_q == Acquire)) ||
         (operation_q == PrefetchOp && (phase_q == LookupWait || phase_q == Acquire) &&
          !lookup_conflict_q)))
      f_gl_path = 1'b0;
  end
  // The look-ahead candidate register never names a pending pair's upper
  // sector: such a record is the twin or follows it, and both are blocked.
  if (look_valid_q)
    for (int ep = 0; ep < MISSES; ep++)
    if (f_gl_pair_pending[ep] && store_addr[look_index_q][ADDR_WIDTH-1:5] ==
          {f_gl_sector[ep][ADDR_WIDTH-6:1], 1'b1})
      f_gl_path = 1'b0;
  // A GetMZero record's upper sector is held by no record older than its twin.
  for (int slot = 0; slot < STORE_RECORDS; slot++)
  if (HOME_LINE_BYTES == 64 && store_valid[slot] && store_acquired[slot] &&
        int'(store_ep[slot]) < MISSES && f_gl_zero_request[store_ep[slot]])
    for (int other = 0; other < STORE_RECORDS; other++)
    if (store_valid[other] && StoreIdxBits'(other) != f_gl_next(StoreIdxBits'(slot)) &&
            store_addr[other][ADDR_WIDTH-1:5] == {store_addr[slot][ADDR_WIDTH-1:6], 1'b1} &&
            StoreIdxBits'(StoreIdxBits'(other) - store_head_index)
            <= StoreIdxBits'(f_gl_next(StoreIdxBits'(slot)) - store_head_index))
      f_gl_order = 1'b0;
  for (int ep = 0; ep < MISSES; ep++) begin
    // A GetMZero is accepted only while no live endpoint holds its upper
    // sector.
    if (HOME_LINE_BYTES == 64 && live[ep] && |(ep_request_valid & ep_request_ready) &&
        acquisition.opcode == coherence_pkg::GetMZero &&
        f_gl_sector[ep] == {acquisition.addr[ADDR_WIDTH-1:6], 1'b1})
      f_gl_pair_acquire = 1'b0;
    // No other live endpoint holds a pending pair's upper sector.
    for (int other = 0; other < MISSES; other++)
    if (other != ep && f_gl_pair_pending[ep] && live[other] &&
          f_gl_sector[other] == {f_gl_sector[ep][ADDR_WIDTH-6:1], 1'b1})
      f_gl_pair_distinct = 1'b0;
    // A store lookup's registered upper-sector sample still names every live
    // endpoint that holds the record's upper sector.
    if (live[ep] && (operation_q == StoreOp || operation_q == LookaheadOp) &&
        (phase_q == LookupWait || phase_q == Acquire) &&
        f_gl_sector[ep] == {store_addr[store_selected_q][ADDR_WIDTH-1:6], 1'b1} &&
        !zero_sibling_conflict_q[store_selected_q])
      f_gl_pair_sample = 1'b0;
  end
  // It also names every older record and live write-back of that sector.
  if ((operation_q == StoreOp || operation_q == LookaheadOp) &&
      (phase_q == LookupWait || phase_q == Acquire) &&
      !zero_sibling_conflict_q[store_selected_q]) begin
    for (int older = 0; older < STORE_RECORDS; older++)
    if (store_valid[older] &&
          StoreIdxBits'(StoreIdxBits'(older) - store_head_index)
            < StoreIdxBits'(store_selected_q - store_head_index) &&
          store_addr[older][ADDR_WIDTH-1:5] ==
              {store_addr[store_selected_q][ADDR_WIDTH-1:6], 1'b1})
      f_gl_pair_sample = 1'b0;
    for (int wb_slot = 0; wb_slot < 2; wb_slot++)
    if (wb_live[wb_slot] && wb_addr[wb_slot][ADDR_WIDTH-1:5] ==
          {store_addr[store_selected_q][ADDR_WIDTH-1:6], 1'b1})
      f_gl_pair_sample = 1'b0;
  end
  // An acquired record holds its endpoint's sector, and a GetMZero record's
  // twin follows it.
  for (int slot = 0; slot < STORE_RECORDS; slot++)
  if (store_valid[slot] && store_acquired[slot]) begin
    if (int'(store_ep[slot]) >= MISSES) f_gl_records = 1'b0;
    else begin
      if (store_addr[slot][ADDR_WIDTH-1:5] != f_gl_sector[store_ep[slot]]) f_gl_records = 1'b0;
      if (HOME_LINE_BYTES == 64 && f_gl_zero_request[store_ep[slot]] &&
            !(store_valid[f_gl_next(StoreIdxBits'(slot))]
            && store_twin[f_gl_next(StoreIdxBits'(slot))] &&
              store_upper[f_gl_next(StoreIdxBits'(slot))]))
        f_gl_records = 1'b0;
    end
  end
end
always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    p_snap_line_class : assert (&f_gl_class);
    p_snap_line_pair_distinct : assert (f_gl_pair_distinct);
    p_snap_line_pair_sample : assert (f_gl_pair_sample);
    p_snap_line_records : assert (f_gl_records);
    p_snap_line_pair_acquire : assert (f_gl_pair_acquire);
    p_snap_line_order : assert (f_gl_order);
    p_snap_line_path : assert (f_gl_path);
    // A grant under installation answers its endpoint's sector, and a
    // GrantMZero answers a GetMZero.
    if (operation_q == GrantOp && (phase_q == Lookup || phase_q == LookupWait ||
        phase_q == Freeze || phase_q == Update || phase_q == UpdateWait)) begin
      p_snap_line_grant_sector :
      assert (int'(grant_ep_q) < MISSES && grant_q.addr[ADDR_WIDTH-1:5] == f_gl_sector[grant_ep_q]);
      // Only an installing grant leaves Idle, and its endpoint holds it.
      p_snap_line_grant_held :
      assert (!grant_q.error &&
          grant_q.opcode != coherence_pkg::GrantFail && grant_q == ep_grant[grant_ep_q]);
      if (!grant_q.error && grant_q.opcode == coherence_pkg::GrantMZero)
        p_snap_line_grant_pair : assert (HOME_LINE_BYTES == 64 && f_gl_zero_request[grant_ep_q]);
    end
  end
// The endpoint whose GrantMZero owes the twin.
coh_d_t f_gl_twin_request;
assign f_gl_twin_request = o_d[twin_ep_q];
always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    // An owed twin is the unacquired head record. Owed twins come only from
    // GrantMZero, which the home issues only for 64-byte lines (with 32-byte
    // lines each sector acquires its own home line with GrantM, so twin_fill_q
    // stays zero). Its GetMZero endpoint holds the block's lower sector and
    // waits in Done.
    if (twin_owed)
      p_snap_line_twin_owed :
      assert (HOME_LINE_BYTES == 64 && int'(twin_ep_q) < MISSES && pending_q &&
          store_valid[store_head_index] && store_twin[store_head_index] &&
          !store_acquired[store_head_index] && live[twin_ep_q] && ep_store[twin_ep_q] &&
          f_ep_phase[twin_ep_q][4] && !ep_done_valid[twin_ep_q] &&
          f_gl_twin_request.opcode == coherence_pkg::GetMZero &&
          f_gl_twin_request.addr[ADDR_WIDTH-1:5] ==
              {store_addr[store_head_index][ADDR_WIDTH-1:6], 1'b0});
    // A store or look-ahead acquisition's GetMZero rests on the record shapes
    // its lookup sampled: they hold until the acquisition, since only the
    // controller pops, seals the head or acquires.
    if (phase_q == Acquire && (operation_q == StoreOp || operation_q == LookaheadOp)) begin
      if (pair_acquire_q)
        p_snap_line_acquire_pair :
        assert (FPairLine && zero_acquire_q &&
            store_valid[store_selected_q] && store_full[store_selected_q] &&
            !store_zero[store_selected_q] && !store_twin[store_selected_q] &&
            !store_addr[store_selected_q][5] &&
            store_upper[f_gl_next(store_selected_q)] && store_full[f_gl_next(store_selected_q)] &&
            !store_zero[f_gl_next(store_selected_q)] &&
            !store_acquired[f_gl_next(store_selected_q)]);
      if (zero_acquire_q && HOME_LINE_BYTES == 64)
        p_snap_line_acquire_zero :
        assert (store_valid[store_selected_q] &&
            !store_twin[store_selected_q] && !store_addr[store_selected_q][5] &&
            store_valid[f_gl_next(store_selected_q)] && store_upper[f_gl_next(store_selected_q)] &&
            ((store_zero[store_selected_q] && store_twin[f_gl_next(store_selected_q)]) ||
             pair_acquire_q) && !zero_sibling_conflict_q[store_selected_q]);
    end
    if ((operation_q == StoreOp || operation_q == LookaheadOp) &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire))
      p_snap_line_selected_record :
      assert (lookup_addr_q[ADDR_WIDTH-1:5] == store_addr[store_selected_q][ADDR_WIDTH-1:5]);
    // The look-ahead candidate register names a valid record and its address.
    // With 64-byte home lines it is never a twin, and look-ahead never
    // selects one: a twin installs at the head.
    if (look_valid_q)
      p_snap_line_look :
      assert (store_valid[look_index_q] &&
          look_addr_q == store_addr[look_index_q] &&
          (HOME_LINE_BYTES == 32 || !store_twin[look_index_q]));
    if (HOME_LINE_BYTES == 64 && operation_q == LookaheadOp &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Acquire))
      p_snap_line_look_twin : assert (!store_twin[store_selected_q]);
    // TwinOp looks up and installs the head's sector, which no frozen PutM
    // holds: Idle starts it only then, and its own victim is another sector.
    if (operation_q == TwinOp && (phase_q == Lookup || phase_q == LookupWait))
      p_snap_line_twin_lookup : assert (lookup_addr_q == pending_addr_q && twin_wb_ok);
    if (operation_q == TwinOp && phase_q != Idle)
      p_snap_line_twin_wb :
      assert (
          !(wb_live[0] && wb_addr[0][ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]) &&
          !(wb_live[1] && wb_addr[1][ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]));
    // The youngest record holds the last scalar write's sector.
    if (f_last_scalar_q && store_count != 0)
      p_snap_line_last_scalar : assert (store_addr[f_youngest][ADDR_WIDTH-1:5] == f_claim_sector_q);
    // A waiting twin belongs to the youngest record, its block's lower zero
    // record, and holds the store credit.
    if (store_twin_pending)
      p_snap_line_twin_pending :
      assert (!f_last_scalar_q && !store_launch_ready_q &&
          store_count != 0 && store_valid[f_youngest] && store_zero[f_youngest] &&
          !store_twin[f_youngest] && !store_addr[f_youngest][5] &&
          store_twin_addr == {store_addr[f_youngest][ADDR_WIDTH-1:6], 6'b100000});
    p_snap_line_lower : assert (&f_gl_lower);
    p_snap_line_twin : assert (&f_gl_twin);
    p_snap_line_upper : assert (&f_gl_upper);
    p_snap_line_shape : assert (&f_gl_shape);
    // Combining uses cached fields of the youngest record. Their agreement
    // with the record RAM is proved here, together with occupancy and shape.
    p_snap_line_cache : assert (f_gl_youngest_match);
  end
// The match registers remain exact during a fatal stop as well as active
// operation. Keeping that identity across the stop also closes induction.
always_ff @(posedge i_clk) if (!i_rst) p_snap_line_read_match : assert (f_rd_store_match_ok);
// Reachability of the twin-line paths these lemmas constrain, on the proof's
// own model from reset.
logic [MISSES-1:0] f_gl_other_live;
always_comb
  for (int ep = 0; ep < MISSES; ep++) begin
    f_gl_other_live[ep] = 1'b0;
    for (int other = 0; other < MISSES; other++)
    if (other != ep && live[other]) f_gl_other_live[ep] = 1'b1;
  end
always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    // A twin installs its sector.
    c_gl_twin_install : cover (phase_q == UpdateWait && operation_q == TwinOp);
    // With 32-byte home lines the upper zero record installs its own grant.
    c_gl_zero32_install :
    cover (HOME_LINE_BYTES == 32 && store_pop && operation_q == GrantOp &&
        store_zero[store_head_index] && store_twin[store_head_index]);
    // A pending pair beside another live endpoint.
    c_gl_pair_other : cover (|(f_gl_pair_pending & f_gl_other_live));
    // A non-store grant whose lookup hits its sector.
    c_gl_grant_hit :
    cover (phase_q == LookupWait && array_valid && operation_q == GrantOp &&
        !selected_grant_store && array_hit);
    c_gl_full_buffer : cover (store_count == StoreCountBits'(STORE_RECORDS));
    // The lower record occupies the last slot and its twin wraps to slot 0.
    c_gl_wrap_pair :
    cover (store_valid[STORE_RECORDS-1] && store_zero[STORE_RECORDS-1] &&
        !store_twin[STORE_RECORDS-1] && store_valid[0] && store_twin[0] && store_upper[0]);
  end

`ifdef GRANT_LINE_HISTORY
logic [7:0] trained39, held39, data_pair39;
logic cross39, zero39, allocated39, first_q39, sc_ok39;
wire train39 = phase_q == Acquire && operation_q == PrefetchOp && stream_confirmed;
wire pf39 = grant_install && !selected_grant_store && grant_prefetch_q &&
    trained39[grant_ep_q] && f_go_install_request.opcode == coherence_pkg::GetS;
wire [7:0] waiting39 = demand_grant_mask & ~ep_grant_ready & ~ep_fail & 8'hfe;
wire [7:0] blocked39 = waiting39 & {8{(&wb_live) && !wb_free}};
wire other_p39 = twin_owed && probe_capture &&
    probe_in.opcode == coherence_pkg::ProbeRead &&
    probe_in.addr[ADDR_WIDTH-1:6] != pending_addr_q[ADDR_WIDTH-1:6];
wire read39 = i_read_valid && i_read_kind == ReadLoad;
wire first39 = zero39 && allocated39 && store_push && !i_write_zero && merge_claim;

always_ff @(posedge i_clk) begin
  if (i_rst) begin
    trained39 <= 0;
    data_pair39 <= 0;
    sc_ok39 <= 0;
    held39 <= 0;
    cross39 <= 0;
    zero39 <= 0;
    allocated39 <= 0;
    first_q39 <= 0;
  end else if (active) begin
    trained39 <= (trained39 & ~(ep_release | ep_accept)) | (ep_accept & {8{train39}});
    data_pair39 <= (data_pair39 & ~(ep_release | ep_accept)) |
                   (ep_accept & {8{store_acquire && pair_acquire_q}});
    held39 <= (held39 & ~(ep_release | ep_accept)) | blocked39;
    if (i_sc_valid && o_sc_ready) sc_ok39 <= 0;
    else if (o_r_valid && i_r_ready && reply_q.opcode == coherence_pkg::CheckAck)
      sc_ok39 <= reply_q.sc_valid && !reply_q.error && reply_q.addr == acquisition_q.addr;
    if (!twin_owed || twin_install) cross39 <= 0;
    else if (other_p39 && read39) cross39 <= 1;
    if (store_push) begin
      zero39 <= i_write_zero;
      allocated39 <= 0;
    end else if (zero39 && store_twin_alloc) allocated39 <= 1;
    first_q39 <= first39;

    c39_train_pf : cover (pf39);
    if (HOME_LINE_BYTES == 64) c39_train_pair : cover (pf39 && |(f_gl_pair_pending & data_pair39));
    c39_put_hold : cover (|blocked39);
    c39_put_ack : cover ((|blocked39) && i_wa_valid && o_wa_ready && !ack.error);
    c39_put_drain : cover (grant_install && held39[grant_ep_q]);
    c39_twin_read : cover (twin_owed && read39);
    c39_twin_probe : cover (other_p39);
    c39_twin_both : cover (other_p39 && read39);
    c39_twin_done : cover (cross39 && twin_install);
    c39_scalar_first : cover (first39);
    c39_scalar_last : cover (first_q39 && f_last_scalar_q && f_merge_claim_q && store_count != 0);
    if (HOME_LINE_BYTES == 64)
      c39_scalar_merge : cover (first_q39 && f_claim_credit && store_push && store_combined);
    c39_sc_hit :
    cover (phase_q == LookupWait && array_valid && operation_q == GrantOp &&
                       grant_ep_q == 0 && acquisition_sc_q && sc_checked_q && sc_ok39 &&
                       grant_q.tid == sc_tid_q && !selected_grant_store && array_hit);

    if (phase_q == Update && update_ready && operation_q == GrantOp &&
        !selected_grant_store && grant_prefetch_q)
      p39_pf_image :
      assert (update_addr_q == grant_q.addr && update_mask_q == '1 &&
                            image_q == grant_q.data && state_q == coherence_pkg::Shared);
  end
end
`ifdef GRANT_LINE_SEQUENCE
`include "coherence_history_inputs.svh"
`endif

`ifdef GRANT_LINE_INDUCTION
// The endpoint number and image must survive intervening stalls. Prove
// these intermediate states together with the actual handoff to the array.
wire pf_phase39 = phase_q == Lookup || phase_q == LookupWait ||
    phase_q == Freeze || phase_q == Update;
always_ff @(posedge i_clk) begin
  if (!i_rst && active) begin
    p39_zero : assert (!ld_prefetch_q[0]);
    if (operation_q == GrantOp && grant_prefetch_q && pf_phase39) begin
      p39_endpoint : assert (grant_ep_q != '0);
      if (!selected_grant_store && (phase_q == Freeze || (phase_q == Update && !update_ready)))
        p39_buffered :
        assert (update_addr_q == grant_q.addr && update_mask_q == '1 &&
                image_q == grant_q.data && state_q == coherence_pkg::Shared);
    end
  end
end
`endif

for (genvar e39 = 1; e39 < MISSES; e39++) begin : g_g39_hold
  always_ff @(posedge i_clk)
    if (!i_rst && active && f_past_valid && $past(!i_rst && active && blocked39[e39]))
      assert (ep_grant_valid[e39] && $stable(ep_grant[e39]));
end
`endif

`ifdef GRANT_LINE_RECORDS_PROOF
// An overlapped load skips Lookup. Its address already belongs to the
// next read while UpdateWait still describes the retiring write. The read
// selector excluded the pending pair's upper record when it made the pick.
// Carry that exclusion across the handoff into p_snap_line_path.
logic [MISSES-1:0] f_gl_next_read_conflict;
for (genvar ep = 0; ep < MISSES; ep++) begin : gen_gl_next_read
  assign f_gl_next_read_conflict[ep] = f_gl_pair_pending[ep] &&
      lookup_addr_q[ADDR_WIDTH-1:5] == {f_gl_sector[ep][ADDR_WIDTH-6:1], 1'b1};
end
always_ff @(posedge i_clk)
  if (!i_rst && active && next_read_q)
    p_gl_next_read_clear : assert (!(|f_gl_next_read_conflict));

// Lookup latches the selected read kind. LocalCheck carries it into Acquire,
// where a waiting AMO must keep its latched kind to take the atomic path.
always_ff @(posedge i_clk)
  if (!i_rst && active && operation_q == ReadOp &&
      (phase_q == LocalCheck || phase_q == Acquire) &&
      rd_kind_q[selected_read_q] == ReadAMO)
    p_gl_amo_latched_kind : assert (selected_kind_q == ReadAMO);

// A load or LR miss enters Acquire with no live atomic. An AMO local check
// starts the atomic before entering Acquire.
always_ff @(posedge i_clk)
  if (!i_rst && active && phase_q == Acquire && operation_q == ReadOp && atomic_q)
    p_gl_read_acquire_atomic_kind : assert (rd_kind_q[selected_read_q] == ReadAMO);
`endif

`ifdef GRANT_LINE_OWNED_PROOF
// A 32-byte grant covers one sector. A queued, successful grant and a
// store grant being installed can never ask retirement to install a twin.
if (HOME_LINE_BYTES == 32) begin : gen_gl_single
  logic [MISSES-1:0] pair_grant;
  for (genvar ep = 0; ep < MISSES; ep++) begin : gen_ep
    coh_g_t packet;
    assign packet = ep_grant[ep];
    assign pair_grant[ep] = ep_grant_valid[ep] && !packet.error &&
        packet.opcode == coherence_pkg::GrantMZero;
  end
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_gl_single_queued : assert (!(|pair_grant));
      if (operation_q == GrantOp && selected_grant_store &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait))
        p_gl_single_install : assert (grant_q.opcode != coherence_pkg::GrantMZero);
    end
end else begin : gen_gl_pair
  // A GetMZero acquires only with its upper record present. The lower
  // record retains that successor until the grant retires. Once popped,
  // the upper record occupies the head until the owed twin installs.
  logic [STORE_RECORDS-1:0] paired, distinct;
  for (genvar slot = 0; slot < STORE_RECORDS; slot++) begin : gen_slot
    localparam int unsigned Next = (slot + 1) % STORE_RECORDS;
    wire acquired = store_valid[slot] && store_acquired[slot];
    assign paired[slot] = !acquired || !f_gl_zero_request[store_ep[slot]] ||
        (store_upper[Next] && store_twin[Next]);
    assign distinct[slot] = !acquired || store_ep[slot] != twin_ep_q;
  end
  always_ff @(posedge i_clk)
    if (!i_rst && active) begin
      p_gl_pair_records : assert (&paired);
      if (twin_owed)
        p_gl_pair_head : assert (pending_q && !store_acquired[store_head_index] && &distinct);
      if (operation_q == GrantOp && selected_grant_store &&
          (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
           phase_q == Update || phase_q == UpdateWait) &&
          grant_q.opcode == coherence_pkg::GrantMZero)
        p_gl_pair_install : assert (f_gl_zero_request[grant_ep_q] && grant_twin && tail_q);
    end
end
`endif
