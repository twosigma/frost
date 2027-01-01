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

`ifdef SHADOW_LOOKUP_PROOF
// On the one-way stream instance the shadow request and the hit port
// see the same tag. The pipeline may still have its hit in stage three.
wire [FArrEntryBits-1:0] f_shadow_entry =
    f_arr_tags[lookup_addr_q[5+:FArrSetBits]*FArrEntryBits+:FArrEntryBits];
wire f_shadow_match = f_shadow_entry[FArrTagBits+:2] != 2'b00 &&
    f_shadow_entry[FArrTagBits-1:0] == lookup_addr_q[ADDR_WIDTH-1:5+FArrSetBits];
always_ff @(posedge i_clk)
  if (!i_rst && active && operation_q == ReadOp && shadow_q &&
      (phase_q == LookupWait || (phase_q == Lookup && !first_lookup))) begin
    p_shadow_match : assert (shadow_path_hit == f_shadow_match);
    if (phase_q == LookupWait && array_valid)
      p_shadow_retired : assert (path_hit_q == shadow_path_hit);
  end
always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    if (s2_valid_q || s3_valid_q || s4_valid_q || (shadow_q && operation_q == ReadOp &&
        (phase_q == Lookup || phase_q == LookupWait)))
      p_shadow_init : assert (f_go_init_done);
    if (path_req_q) p_shadow_request : assert (path_addr_q == rd_addr_q[path_id_q]);
    if (s2_valid_q) p_shadow_slot : assert (s2_line_q == rd_addr_q[s2_slot_q][ADDR_WIDTH-1:5]);
    if (s3_valid_q) p_shadow_third : assert (s3_line_q == rd_addr_q[s3_slot_q][ADDR_WIDTH-1:5]);
  end
// Only endpoints 1 and above can start a prefetch.
always_ff @(posedge i_clk) if (!i_rst) p_shadow_zero : assert (!ld_prefetch_q[0]);
wire [MISSES-1:1] f_shadow_released;
for (genvar ep = 1; ep < MISSES; ep++) begin : gen_shadow_release
  assign f_shadow_released[ep] = |f_ep_phase[ep][6:5];
end
always_ff @(posedge i_clk)
  if (!i_rst)
    p_shadow_release : assert (!(|(f_shadow_released & ~installed_q[MISSES-1:1])));
`endif

// Endpoint ownership lasts through installation. C and U may follow an
// installation that has already made the sector Modified.
logic [MISSES-1:0] f_go_pending;
logic [MISSES-1:0] f_go_zero;
logic [ADDR_WIDTH-6:0] f_go_sector[MISSES];
logic [MISSES-1:0] f_go_distinct, f_go_pending_ok, f_go_acquire_ok;
logic [FArrEntryBits-1:0] f_go_entry;
logic [ADDR_WIDTH-6:0] f_go_resident;
logic f_go_modified, f_go_release_modified;
logic f_go_acquire_owners, f_go_compared_owners;
logic f_go_store_acquire_owners;
logic f_go_hint_ok, f_go_hint_reply, f_go_hint_read;
logic f_go_prefetch_absent, f_go_sc_absent, f_go_local_absent;
logic   f_go_copies;
logic   f_go_read_kinds;
logic   f_go_store_sample;
coh_d_t f_go_install_request;
assign f_go_install_request = o_d[grant_ep_q];
for (genvar ep = 0; ep < MISSES; ep++) begin : gen_grant_owner
  coh_d_t request;
  assign request = o_d[ep];
  assign f_go_sector[ep] = request.addr[ADDR_WIDTH-1:5];
  assign f_go_zero[ep] = HOME_LINE_BYTES == 64 && request.opcode == coherence_pkg::GetMZero;
  assign f_go_pending[ep] = live[ep] &&
      ((|f_ep_phase[ep][3:1]) || (next_grant_q && next_grant_ep_q == EpBits'(ep)) ||
       (operation_q == GrantOp && grant_ep_q == EpBits'(ep) &&
        (phase_q == Lookup || phase_q == LookupWait || phase_q == Freeze ||
         phase_q == Update)));
end
always_comb begin
  f_go_distinct = '1;
  f_go_pending_ok = '1;
  f_go_acquire_ok = '1;
  f_go_entry = '0;
  f_go_resident = '0;
  f_go_modified = 1'b0;
  f_go_release_modified = 1'b0;
  f_go_acquire_owners = 1'b1;
  f_go_store_acquire_owners = 1'b1;
  f_go_compared_owners = 1'b1;
  f_go_hint_ok = 1'b1;
  f_go_hint_reply = 1'b1;
  f_go_hint_read = 1'b1;
  f_go_prefetch_absent = 1'b1;
  f_go_sc_absent = 1'b1;
  f_go_local_absent = 1'b1;
  f_go_copies = 1'b1;
  f_go_read_kinds = 1'b1;
  f_go_store_sample = 1'b1;
  for (int slot = 0; slot < 8; slot++)
  if (rd_valid_q[slot] && rd_kind_q[slot] > ReadAMO) f_go_read_kinds = 1'b0;
  for (int ep = 0; ep < MISSES; ep++) begin
    if (live[ep] && f_go_sector[ep] == pending_addr_q[ADDR_WIDTH-1:5])
      f_go_store_acquire_owners = 1'b0;
    if (ep == 0 && live[ep] && operation_q == StoreOp &&
        (phase_q == LookupWait || phase_q == Acquire) &&
        f_go_sector[ep] == pending_addr_q[ADDR_WIDTH-1:5] && !ep0_store_conflict_q)
      f_go_store_sample = 1'b0;
    if (ep != 0 && live[ep] && operation_q == StoreOp &&
        (phase_q == LookupWait || phase_q == Acquire) &&
        f_go_sector[ep] == pending_addr_q[ADDR_WIDTH-1:5] && !store_same_line_q)
      f_go_store_sample = 1'b0;
    if (live[ep] && |(ep_request_valid & ep_request_ready) &&
        f_go_sector[ep] == acquisition.addr[ADDR_WIDTH-1:5])
      f_go_acquire_owners = 1'b0;
    if (live[ep] && (operation_q == ReadOp || operation_q == LookaheadOp) &&
        (phase_q == LookupWait || phase_q == LocalCheck || phase_q == Acquire) &&
        // The sampled bit describes owners live before the last edge.
        // A direct GetS also owns its sector on the reply edge.
        (same_line_q[ep] || (direct_sent_q && acq_ep_q == EpBits'(ep))) !=
        (f_go_sector[ep][ADDR_WIDTH-6:1] == lookup_addr_q[ADDR_WIDTH-1:6] &&
         (f_go_sector[ep][0] == lookup_addr_q[5] || f_go_zero[ep])))
      f_go_compared_owners = 1'b0;
    for (int other = ep + 1; other < MISSES; other++)
    if (live[ep] && live[other] && f_go_sector[ep] == f_go_sector[other]) f_go_distinct[ep] = 1'b0;
    for (int way = 0; way < WAYS; way++) begin
      for (int set_i = 0; set_i < FArrSets; set_i++) begin
        f_go_entry = f_arr_tags[(way*FArrSets+set_i)*FArrEntryBits+:FArrEntryBits];
        if ((f_arr_phase != 4'd0 || set_i < int'(f_arr_init_set)) &&
            f_go_entry != f_go_copy_tags[(way*FArrSets+set_i)*FArrEntryBits+:FArrEntryBits])
          f_go_copies = 1'b0;
        f_go_modified = f_go_entry[FArrTagBits+:2] == 2'b11 &&
            (f_arr_phase != 4'd0 || set_i < int'(f_arr_init_set));
        f_go_resident = {f_go_entry[FArrTagBits-1:0], FArrSetBits'(set_i)};
        // Even a clean resident sector must veto an early acquisition.
        if (direct_get && f_go_entry[FArrTagBits+:2] != 0 &&
            f_go_resident == acquisition.addr[ADDR_WIDTH-1:5])
          f_go_acquire_ok[ep] = 1'b0;
        if (f_go_modified) begin
          if (ep == 0 && live[ep] && |f_ep_phase[ep][6:5] && f_go_resident == f_go_sector[ep])
            f_go_release_modified = 1'b1;
          if (f_go_pending[ep] && !ep_store[ep] && f_go_resident == f_go_sector[ep])
            f_go_pending_ok[ep] = 1'b0;
          if (phase_q == Acquire &&
              operation_q != StoreOp && operation_q != LookaheadOp &&
              f_go_resident == acquisition.addr[ADDR_WIDTH-1:5])
            f_go_acquire_ok[ep] = 1'b0;
          if (f_go_resident == hint_addr_q[ADDR_WIDTH-1:5]) begin
            if (hint_valid_q && hint_known_q && hint_absent_q) f_go_hint_ok = 1'b0;
            if (hint_port3_q && !path_hit) f_go_hint_reply = 1'b0;
          end
          if (prefetch_fast && f_go_resident == lookup_addr_q[ADDR_WIDTH-1:5])
            f_go_prefetch_absent = 1'b0;
          if (atomic_q && atomic_sc_q && sc_home_q && !atomic_granted_q &&
              !(operation_q == GrantOp && grant_ep_q == 0 && phase_q == UpdateWait) &&
              f_go_resident == atomic_addr_q[ADDR_WIDTH-1:5])
            f_go_sc_absent = 1'b0;
          if (phase_q == LocalCheck && !local_hit_q &&
              f_go_resident == lookup_addr_q[ADDR_WIDTH-1:5])
            f_go_local_absent = 1'b0;
        end
        if (direct_shadow && lookup_addr_q[5+:FArrSetBits] == FArrSetBits'(set_i) &&
            f_go_copy_rdata[way*FArrEntryBits+:FArrEntryBits] != f_go_entry)
          f_go_copies = 1'b0;
        if (hint_port2_q && hint_addr_q[5+:FArrSetBits] == FArrSetBits'(set_i) &&
            f_go_copy_rdata[way*FArrEntryBits+:FArrEntryBits] != f_go_entry)
          f_go_hint_read = 1'b0;
      end
    end
  end
end
// While a write is pending the array can be idle for reads but must
// refuse a second write. Keep the installed grant out of the store
// continuation and its successor on a distinct, unpopped head.
wire f_go_retiring = retiring.op == operation_q && retiring.pop == write_actions.pop &&
    (operation_q != GrantOp ||
     (retiring.ep == grant_ep_q && retiring.store == selected_grant_store)) &&
    (!Overlap || update_done || (f_arr_phase == 4'd1 && !update_ready));
wire f_go_successor = phase_q == UpdateWait && update_done && $onehot(
    {next_grant_q, next_store_q, next_read_q}
) && (!next_store_q || (!retiring.pop && lookup_addr_q == pending_addr_q));

always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    p_go_distinct : assert (&f_go_distinct);
    p_go_pending :
    assert (&f_go_pending_ok &&
        (phase_q != UpdateWait || operation_q == MaintOp || f_go_retiring) &&
        (!overlap_grant || grant_valid) && (!next_lookup || f_go_successor));
    p_go_acquire : assert (&f_go_acquire_ok);
    p_go_acquire_owners : assert (f_go_acquire_owners);
    // #747 lets a head store wait in Acquire without write-back credit.
    // Its lookup address and sector exclusion must hold through that wait,
    // even without an acquisition handshake.
    if (phase_q == Acquire && operation_q == StoreOp)
      p_go_store_acquire_owners :
      assert (f_go_store_acquire_owners &&
          lookup_addr_q[ADDR_WIDTH-1:5] == pending_addr_q[ADDR_WIDTH-1:5]);
    p_go_compared_owners : assert (f_go_compared_owners);
    p_go_copies :
    assert (f_go_copies &&
        (!direct_shadow || (f_go_hp2_valid &&
         f_go_hp2_addr[ADDR_WIDTH-1:5] == lookup_addr_q[ADDR_WIDTH-1:5])));
    p_go_array_init : assert (!f_go_init_done || f_arr_phase != 4'd0);
    p_go_read_kinds : assert (f_go_read_kinds);
    p_go_store_sample : assert (f_go_store_sample);
    p_go_hint_known : assert (f_go_hint_ok);
    p_go_hint_reply : assert (f_go_hint_reply);
    p_go_hint_read : assert (f_go_hint_read);
    p_go_prefetch_absent : assert (f_go_prefetch_absent);
    p_go_sc_absent : assert (f_go_sc_absent);
    p_go_local_absent : assert (f_go_local_absent);
    if (hint_port2_q)
      p_go_hint_capture :
      assert (f_go_hp2_valid && f_go_hp2_addr[ADDR_WIDTH-1:5] == hint_addr_q[ADDR_WIDTH-1:5]);
    if (phase_q == Acquire && operation_q == ReadOp && selected_kind_q != ReadAMO)
      p_go_read_acquire : assert (!same_line);
    if (phase_q == Acquire && operation_q == ReadOp)
      p_go_read_kind : assert (selected_kind_q == rd_kind_q[selected_read_q]);
    if (phase_q == Acquire && operation_q == ReadOp && selected_kind_q == ReadAMO)
      p_go_amo_lookup : assert (lookup_addr_q[ADDR_WIDTH-1:5] == atomic_addr_q[ADDR_WIDTH-1:5]);
    if (phase_q == Acquire && operation_q == LookaheadOp)
      p_go_lookahead_acquire : assert (!same_line);
    if (operation_q == SCOp && (phase_q == Lookup || phase_q == LookupWait ||
        phase_q == LocalCheck || phase_q == Acquire))
      p_go_sc_lookup : assert (lookup_addr_q[ADDR_WIDTH-1:5] == atomic_addr_q[ADDR_WIDTH-1:5]);
    if (live[0] && (acquisition_sc_q || acquisition_q.opcode == coherence_pkg::Atomic))
      p_go_atomic_address :
      assert (acquisition_q.addr[ADDR_WIDTH-1:5] == atomic_addr_q[ADDR_WIDTH-1:5]);
  end

always_ff @(posedge i_clk)
  if (!i_rst && active) begin
    if (phase_q == UpdateWait && operation_q == GrantOp && !selected_grant_store) begin
      c_go_load : cover (f_go_install_request.opcode == coherence_pkg::GetS && !grant_prefetch_q);
      c_go_lr : cover (f_go_install_request.opcode == coherence_pkg::LoadReserved);
      c_go_amo : cover (f_go_install_request.opcode == coherence_pkg::Atomic);
      c_go_sc : cover (f_go_install_request.opcode == coherence_pkg::StoreConditional);
      c_go_prefetch : cover (grant_prefetch_q);
    end
    c_go_modified_release : cover (atomic_granted_q && atomic_written_q && f_go_release_modified);
  end

`ifdef GRANT_INSTALL_COVER
`include "coherence_l1d_grant_schedule.svh"
`endif
