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

always_comb
  if (!rst) p_gen_token_encoding : assert (home.array_token_onehot == (8'd1 << home.array_token));

// Do not carry history across SC attempts. Match a particular outstanding
// writeback to the current SC, its acknowledgement, and its eventual grant.
// A DMA has to be accepted and remain live during the overlap.
coh_wa_t overlap_ack;
assign overlap_ack = home_wa;
wire overlap_sc = hart.live[0] && hart.acquisition_q.opcode == coherence_pkg::StoreConditional;
wire sc_waiting = hart.gen_request[0].request.wait_g_phase;
wire sc_put_block = home.array_response && home.decision_engine &&
    home.decision_opcode == coherence_pkg::StoreConditional && home.decision_blocked &&
    |home.put_blocks &&
        home.decision_addr[AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
wire overlap_dma = dma_phase_q != DmaIdle && dma_phase_q != DmaDemand;
wire delayed_link = (mem_req_valid && !i_mem_req_ready) || dma_phase_q == DmaHoldC ||
    (dma_g_hit && !dma_g_ready) || (dma_u_hit && !dma_u_ready);
for (genvar slot = 0; slot < 2; slot++) begin : gen_overlap
  logic blocked_q, put_block_q, ordinary_q, absorbed_q;
  // Follow the slot from W acceptance or probe absorption through WA.
  // This lifetime is independent of the SC attempt's cover history.
  logic accepted_q, claimed_q;
  wire take_w = hart.wb_valid[slot] && hart.wb_ready[slot] && !hart.wb_absorbed[slot];
  wire take_probe = hart.gen_put[slot].put.i_absorb_valid && hart.wb_absorb_ready[slot];
  wire take_wa = l1d_wa_valid && hart.wb_wa_ready[slot];
  always_ff @(posedge i_clk) begin
    if (rst || take_wa) begin
      accepted_q <= 1'b0;
      claimed_q  <= 1'b0;
    end else begin
      if (take_w) accepted_q <= 1'b1;
      if (take_probe) claimed_q <= 1'b1;
    end
    if (!rst) begin
      p_slot_ordinary : assert (accepted_q == (hart.gen_put[slot].put.phase_q == 2'd2));
      p_slot_absorbed : assert (claimed_q == (hart.wb_valid[slot] && hart.wb_absorbed[slot]));
      p_slot_exclusive : assert ($onehot0({take_w, take_probe, take_wa}));
      if (hart.wb_live[slot])
        p_slot_identity :
        assert (hart.gen_put[slot].put.ack_addr_q == hart.gen_put[slot].put.frozen_q.addr &&
            hart.gen_put[slot].put.frozen_q.put_id == 1'(slot) &&
            hart.wb_addr[slot][4:0] == 0 && !hart.gen_put[slot].put.frozen_q.epoch);
      if (take_wa)
        p_slot_ack :
        assert (overlap_ack.put_id == 1'(slot) && overlap_ack.addr == hart.wb_addr[slot] &&
            (overlap_ack.absorbed ? claimed_q : accepted_q));
      if (home.array_response && home.decision_engine &&
          home.decision_opcode == coherence_pkg::StoreConditional && home.put_busy_q[slot])
        p_slot_decision :
        assert (home.put_live[slot] && (!home.put_blocks[slot] ||
            (home.decision_blocked && !home.decision_hit)));
    end
  end
  wire same = hart.wb_live[slot] &&
      hart.wb_addr[slot][AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
  wire acked = l1d_wa_valid && l1d_wa_ready && !overlap_ack.error &&
      overlap_ack.put_id == slot && same &&
      overlap_ack.addr[AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
  always_ff @(posedge i_clk) begin
    if (rst || !overlap_sc) begin
      blocked_q   <= 0;
      put_block_q <= 0;
      ordinary_q  <= 0;
      absorbed_q  <= 0;
    end else begin
      // An absorbed write need not enter the ordinary home put queue.
      // For an ordinary write also require an actual blocked home decision.
      // Clear the pre-ack history before the slot can be used again.
      if (!same || acked) begin
        blocked_q   <= 0;
        put_block_q <= 0;
      end else if (sc_waiting) begin
        if (overlap_dma && delayed_link && !sc_ep0_grantm) blocked_q <= 1;
        if (sc_put_block) put_block_q <= 1;
      end
      if (acked && blocked_q) begin
        ordinary_q <= !overlap_ack.absorbed && put_block_q;
        absorbed_q <= overlap_ack.absorbed;
      end
      c_overlap_ordinary : cover (sc_ep0_grantm && ordinary_q);
      c_overlap_absorbed : cover (sc_ep0_grantm && absorbed_q);
    end
  end
end

// Controller, fill and service encodings used by the flattened monitor.
localparam logic [3:0] L1dIdle = 4'd0;
localparam logic [3:0] L1dLookup = 4'd1;
localparam logic [3:0] L1dLookupWait = 4'd2;
localparam logic [3:0] L1dAcquire = 4'd3;
localparam logic [3:0] L1dUpdate = 4'd5;
localparam logic [3:0] L1dUpdateWait = 4'd6;
localparam logic [3:0] L1dProbeAbsorb = 4'd7;
localparam logic [3:0] L1dProbeReply = 4'd8;
localparam logic [3:0] L1dLocalCheck = 4'd9;
localparam logic [3:0] L1dLocalReadReady = 4'd10;
localparam logic [3:0] L1dLocalFail = 4'd14;
localparam logic [3:0] L1dReadOp = 4'd0;
localparam logic [3:0] L1dStoreOp = 4'd1;
localparam logic [3:0] L1dProbeOp = 4'd3;
localparam logic [3:0] L1dAtomicWriteOp = 4'd5;
localparam logic [3:0] L1dSCOp = 4'd6;
localparam logic [3:0] FillFree = 4'd0;
localparam logic [3:0] FillInvalidate = 4'd3;
localparam logic [3:0] FillInstall = 4'd6;
localparam logic [3:0] FillInstallWait = 4'd7;
localparam logic [3:0] FillReady = 4'd8;
localparam logic [3:0] FillFatal = 4'd9;
localparam logic [3:0] EngLookup = 4'd1;
localparam logic [3:0] EngService = 4'd2;
localparam logic [3:0] EngUpdate = 4'd3;
localparam logic [3:0] EngUpdateWait = 4'd4;
localparam logic [3:0] EngResult = 4'd5;
localparam logic [3:0] EngFatal = 4'd6;
localparam logic [2:0] EngProbeDone = 3'd0;
localparam logic [2:0] EngProbeOffer = 3'd1;
localparam logic [2:0] EngProbeWait = 3'd2;
localparam logic [2:0] EngProbeAck = 3'd3;

// D admission binds the request to endpoint zero until its G handshake.
// An SC issues after the other endpoint drains. It reserves one free put
// slot, so a matching victim in the other slot cannot be replaced while
// the SC waits. Maintenance and installation are the only freeze sources.
coh_d_t ingress, ep_zero, ep_one;
assign ingress = home_d;
assign ep_zero = l1d_d[0];
assign ep_one  = l1d_d[1];
wire [2:0] demand_ports = d_arbiter.selected_ports_q;
wire [3:0] phase = hart.phase_q;
wire [3:0] op = hart.operation_q;
wire sending_sc = overlap_sc && (sc_waiting || l1d_d_valid[0]);
wire [1:0] same_sc = {gen_overlap[1].same, gen_overlap[0].same};
wire [3:0] work_live = home.completions.work_valid;
wire [3:0] issued = home.completions.issued_q;
wire [3:0] parked = home.completions.parked_q;
wire [2:0] buffered = home.completions.buffer_ready_q;
wire [2:0] reserved = home.completions.buffer_live_q;
wire [1:0] dispatch = home.completions.work_slot_q;
wire [1:0] grant_buffer = home.completions.grant_buffer_q;
wire [3:0] zero_owner;
wire [1:0] busy;
wire [1:0] taking;
wire [1:0] lookup;
wire [1:0] decision;
wire [1:0] engine_zero;
wire [1:0] engine_sc;
wire [1:0] tag_hold = home.tag_selected[1:0];
wire [1:0] probe_hold = home.probe_arbiter.selected_ports_q[1:0];
wire [1:0] ack_hold = home.ack_arbiter.selected_ports_q[1:0];
wire tag_busy = home.array.phase_q >= 3 && home.array.phase_q <= 5;
wire [3:0] seats[2];
coh_g_t packet[3];
coh_p_t overlap_probe;
assign overlap_probe = home_p;

always_ff @(posedge i_clk) begin
  if (!rst) begin
    p_sc_stop : assert ((home.run || fatal) && (hart.active || fatal));
    p_sc_arb : assert ($onehot0(demand_ports) && (|demand_ports) == d_arbiter.selected_q);
    p_sc_link : assert (!home.run || hart.active);
    if (sc_waiting || l1d_d_valid[0])
      p_sc_live :
      assert (hart.live[0] && !(sc_waiting && l1d_d_valid[0]) &&
          !hart.ep_grant_valid[0] && !hart.gen_request[0].request.wait_u_phase);
    if (l1d_d_valid[1]) p_sc_one : assert (hart.live[1] && ep_one.addr[4:0] == 0);
    if (demand_ports[0])
      p_sc_demand :
      assert (l1d_d_valid[0] && ingress.q == 0 && ingress.addr == ep_zero.addr &&
          ingress.opcode == ep_zero.opcode);
    if (|demand_ports[2:1])
      p_sc_other :
      assert (ingress.q != 0 && ingress.q.src != 3 &&
          (ingress.opcode <= coherence_pkg::Atomic || ingress.opcode == coherence_pkg::GetMZero ||
           ingress.opcode == coherence_pkg::DMARead || ingress.opcode == coherence_pkg::DMAWrite));
    if (dma_phase_q == DmaDemand)
      p_sc_dma :
      assert (dma_d_q.q == DmaKey &&
          (dma_d_q.opcode == coherence_pkg::DMARead || dma_d_q.opcode == coherence_pkg::DMAWrite));
    if (hart.live[1])
      p_sc_load :
      assert (ep_one.q == 9'd2 && (ep_one.opcode <= coherence_pkg::Atomic ||
          ep_one.opcode == coherence_pkg::GetMZero));
    if (hart.live[0])
      p_sc_endpoint :
      assert (ep_zero.q == 0 && ep_zero.addr[4:0] == 0 &&
          ep_zero.addr == hart.acquisition_q.addr && ep_zero.opcode == hart.acquisition_q.opcode);
    if (hart.active && phase == L1dAcquire &&
        hart.acquisition.opcode == coherence_pkg::StoreConditional)
      p_sc_issue :
      assert (op == L1dSCOp && !hart.any_live && hart.wb_free && !hart.twin_owed &&
          hart.acq_ep_q == 0 && !hart.atomic_local_q);
    p_sc_pipeline :
    assert ((!hart.pf_reply_q || l1d_r_valid) &&
        (!hart.pf_skip_q || ((!hart.active || hart.pf_reply_q) && phase == L1dLookup &&
            op == L1dProbeOp)) && (!hart.next_lookup || phase == L1dUpdateWait));
    // Only a retiring store can reuse a way for its successor. Otherwise
    // induction can start a read in Lookup and skip straight to Update.
    p_sc_store_reuse : assert (!hart.store_reuse_q || op == L1dStoreOp);
    if (hart.active && atomic_q && hart.atomic_local_q)
      p_sc_local :
      assert ((phase >= L1dLocalReadReady && phase <= L1dLocalFail) ||
          (op == L1dAtomicWriteOp && (phase == L1dUpdate || (phase == L1dUpdateWait &&
              hart.retiring.op == L1dAtomicWriteOp && !hart.next_lookup))));
    if (sending_sc && hart.active) begin
      p_sc_reservation :
      assert (atomic_q && hart.atomic_sc_q && !hart.atomic_local_q && !hart.live[1] &&
          !hart.twin_owed &&
          $onehot0(
          hart.wb_live
      ));
      p_sc_freeze :
      assert (phase == L1dIdle || ((phase == L1dLookup || phase == L1dLookupWait ||
          phase == L1dLocalCheck) && op == L1dReadOp) ||
          ((op == L1dStoreOp || op == L1dAtomicWriteOp) && (phase == L1dLookup ||
              phase == L1dLookupWait || phase == L1dUpdate ||
           (phase == L1dUpdateWait && hart.retiring.op == op && !hart.next_lookup))) ||
          (op == L1dProbeOp && (phase == L1dLookup || phase == L1dLookupWait ||
              phase == L1dUpdate || phase == L1dProbeAbsorb || phase == L1dProbeReply)));
    end
    p_sc_work : assert ($onehot0(zero_owner));
    p_sc_partition : assert (!home.completions.live[3] && !home.completions.prefetch_work_found_q);
    if (home.run)
      p_sc_select :
      assert (home.completions.work_selected_slots_q ==
        (home.completions.work_selected_q ? 4'd1 << dispatch : 4'd0));
    if (home.run && home.completions.work_selected_q)
      p_sc_dispatch :
      assert (work_live[dispatch] && !issued[dispatch] &&
          !reserved[home.work_buffer] && (|home.completions.work_parked_q) == parked[dispatch]);
    if (home.run)
      p_sc_buffers : assert (reserved == (buffered | {1'b0, busy}) && !(|(busy & buffered[1:0])));
    if (home.run)
      p_sc_tag :
      assert ($onehot0(
          home.tag_selected
      ) && (|home.tag_selected) == home.tag_request_valid &&
          (!home.tag_request_valid || home.tag_selected == (6'd1 << home.tag_request.token)));
    if (home.run)
      p_sc_probe_select :
      assert ((|home.probe_arbiter.selected_ports_q) == home.probe_arbiter.selected_q && $onehot0(
          home.probe_arbiter.selected_ports_q
      ) && (|home.probe_arbiter.selected_ports_q) == home.probe_out_valid);
    if (home.run)
      p_sc_ack_select :
      assert ((|home.ack_arbiter.selected_ports_q) == home.ack_arbiter.selected_q && $onehot0(
          home.ack_arbiter.selected_ports_q
      ) && (|home.ack_arbiter.selected_ports_q) == home.ack_out_valid);
    if (home.run)
      p_sc_opcodes :
      assert (!home.lookup_prefetch_q && !home.lookup_cmo_q &&
        !home.engine_prefetch_q && !home.engine_cmo_q);
    if (home_g_valid)
      p_sc_grant_source :
      assert (grant_buffer < 3 && buffered[grant_buffer] &&
          home.completions.grant_slot_q == home_g.tid &&
          {home_g.q,home_g.addr,home_g.tid,home_g.opcode,home_g.error} ==
          {packet[grant_buffer].q,packet[grant_buffer].addr,packet[grant_buffer].tid,
           packet[grant_buffer].opcode,packet[grant_buffer].error});
    if (home_g_valid && home_g.q == 0)
      p_sc_grant_owner : assert (sc_waiting && home_g.addr == ep_zero.addr);
    if (home.run)
      p_sc_forward :
      assert ($onehot0(
          home.forward_pick
      ) && (|home.forward_pick) == (|home.fill_forward_q) &&
          !(|(home.forward_pick & ~home.fill_forward_q)));
    if (home.run) p_sc_distinct : assert (!(|(seats[0] & seats[1])));
    if (home.run && &home.fill_blocking_q)
      p_sc_blocks : assert (home.fill_addr_q[0][31:6] != home.fill_addr_q[1][31:6]);
  end
end

for (genvar slot = 0; slot < 4; slot++) begin : gen_sc_work
  coh_d_t request;
  assign request = home.completions.work[slot];
  assign zero_owner[slot] = work_live[slot] && request.q == 0;
  always_ff @(posedge i_clk) begin
    if (!rst && (!work_live[slot] || !issued[slot]))
      p_sc_unissued : assert (!home.completions.result_valid_q[slot]);
    if (!rst && work_live[slot]) begin
      p_sc_request :
      assert (request.addr[4:0] == 0 &&
          (request.opcode <= coherence_pkg::StoreConditional ||
           request.opcode == coherence_pkg::GetMZero || request.opcode == coherence_pkg::DMARead ||
           request.opcode == coherence_pkg::DMAWrite));
      if (request.opcode == coherence_pkg::StoreConditional) p_sc_source : assert (request.q == 0);
      if (zero_owner[slot])
        p_sc_identity :
        assert (sc_waiting && request.addr == ep_zero.addr && request.opcode == ep_zero.opcode);
    end
  end
end

// A miss releases its engine on retry. A forwardable primary stays parked
// until its forward or error. Other seats cease to matter after wake.
// In particular, an SC miss retries instead of using a forwarded grant.
for (genvar f = 0; f < 2; f++) begin : gen_sc_fill
  wire [3:0] state = home.fill_phase_q[f];
  wire [3:0] primary = home.fill_primary_q[f];
  wire [5:0] tid = home.fill_primary_tid_q[f];
  wire [1:0] index = tid[1:0];
  wire [31:0] addr = home.fill_addr_q[f];
  wire may_wake = state != FillReady && !(state == FillInstallWait && home.fill_woken_q[f]);
  assign seats[f] = may_wake ? home.fill_seats_q[f] : primary;
  always_ff @(posedge i_clk) begin
    if (!rst && home.run) begin
      p_sc_fill_state :
      assert (state <= FillFatal && !home.fill_cmo_q[f] &&
          home.fill_live_q[f] == (state != FillFree) &&
          home.fill_blocking_q[f] == (state != FillFree && state != FillReady) &&
          home.gen_fill[f].fill_install_q == (state == FillInstall) &&
          home.gen_fill[f].fill_invalidate_q == (state == FillInvalidate));
      if (state == FillFree) p_sc_free : assert (home.fill_seats_q[f] == 0);
      if (mem_pend_q[f])
        p_sc_response : assert (state != FillFree && home.fill_sent_q[f] && !home.fill_done_q[f]);
      if (mem_req_valid && mem_req_id == 5'(f))
        p_sc_memory : assert (state != FillFree && !home.fill_sent_q[f]);
      if (home.fill_done_q[f]) p_sc_sent : assert (home.fill_sent_q[f]);
      if (state == FillInstall || state == FillInstallWait || state == FillReady)
        p_sc_installed : assert (home.fill_done_q[f] && !home.fill_error_q[f]);
      if (home.array_response && home.run)
        p_sc_compare : assert (home.fill_block_q[f] == (addr[31:6] == home.array_query[31:6]));
      p_sc_forwardable :
      assert (home.fill_forward_q[f] ==
          ((|primary) && (state == FillInstall || state == FillInstallWait ||
              state == FillReady)));
      if (|primary)
        p_sc_primary :
        assert (tid < 3 && primary == (4'd1 << index) &&
            home.fill_seats_q[f][index] && home.fill_primary_ident_q[f] ==
            home.completions.work_identity[index] && addr[5:0] == 0 &&
            home.fill_primary_upper_q[f] == home.waiting_addr[index][5] &&
            home.waiting_opcode[index] != coherence_pkg::StoreConditional);
    end
  end
  for (genvar s = 0; s < 4; s++) begin : gen_seat
    always_ff @(posedge i_clk)
      if (!rst && home.run && seats[f][s])
        p_sc_park :
        assert (work_live[s] && parked[s] && !issued[s] &&
            addr[31:6] == home.waiting_addr[s][31:6]);
  end
end

// A buffered result belongs to an issued slot until the G handshake.
// Engine zero and one can finish together. Either can bypass an empty
// grant register and the other remains in its own buffer.
for (genvar b = 0; b < 3; b++) begin : gen_sc_buffer
  assign packet[b] = home.completions.buffer_q[b];
  wire [1:0] index = packet[b].tid[1:0];
  always_ff @(posedge i_clk) begin
    if (!rst && buffered[b]) begin
      p_sc_buffer_owner :
      assert (packet[b].tid < 3 && work_live[index] && issued[index] &&
          home.completions.buffer_index_q[index] == 2'(b) &&
          packet[b].q == home.completions.work_identity[index] &&
          packet[b].addr == home.waiting_addr[index] &&
          packet[b].opcode <= coherence_pkg::GrantMZero);
      if (home.waiting_opcode[index] == coherence_pkg::StoreConditional)
        p_sc_buffer_excl :
        assert (b != 2 && (packet[b].error ||
            packet[b].opcode != coherence_pkg::GrantM || same_sc == 0));
    end
  end
end

for (genvar e = 0; e < 2; e++) begin : gen_sc_service
  wire [3:0] state = home.gen_engine[e].service.phase_q;
  wire [2:0] progress = home.gen_engine[e].service.probe_phase_q;
  wire [5:0] tid = home.engine_tid[e];
  wire [1:0] index = tid[1:0];
  wire [31:0] addr = home.engine_addr[e];
  coh_p_t sent;
  coh_wa_t ack;
  assign sent = home.gen_engine[e].service.probe_q;
  assign ack = home.gen_engine[e].service.ack_q;
  assign taking[e] = home.gen_engine[e].service.result_taken_q;
  assign busy[e] = !home.engine_idle[e] && !taking[e];
  assign lookup[e] = home.gen_engine[e].service.deciding;
  assign decision[e] = tag_busy && home.array_token == 3'(e);
  assign engine_zero[e] = busy[e] && home.gen_engine[e].service.request_q.q == 0;
  assign engine_sc[e] = busy[e] && home.engine_opcode[e] == coherence_pkg::StoreConditional;
  wire success = engine_sc[e] && !home.gen_engine[e].service.failed_q &&
      !home.gen_engine[e].service.error_q;
  wire read_probe = sent.opcode == coherence_pkg::ProbeRead;
  always_ff @(posedge i_clk) begin
    if (!rst && home.run) begin
      if (state == EngLookup)
        p_sc_fresh :
        assert (!home.gen_engine[e].service.failed_q &&
            !home.gen_engine[e].service.dirty_q && !home.gen_engine[e].service.error_q &&
            !home.gen_engine[e].service.quick_q);
      if (state == EngService && home.gen_engine[e].service.quick_q)
        p_sc_quick :
        assert (progress == EngProbeDone && !home.gen_engine[e].service.dirty_q &&
            home.engine_opcode[e] != coherence_pkg::DMAWrite);
      if (engine_sc[e] && state == EngService && home.gen_engine[e].service.failed_q)
        p_sc_failed : assert (progress == EngProbeDone || (progress == EngProbeAck && read_probe));
      p_sc_engine_phase : assert (state <= EngFatal && (!taking[e] || state == EngResult));
      if (home.work_valid && home.work_buffer == 1'(e))
        p_sc_dispatch_idle : assert (home.engine_idle[e]);
      if (tag_hold[e])
        p_sc_lookup : assert (home.engine_lookup_pending[e] && home.tag_request.addr == addr);
      p_sc_decision :
      assert (lookup[e] == decision[e] && (!decision[e] || home.array_query[31:6] == addr[31:6]));
      // Replies are matched with the ID in the held probe.
      if (busy[e])
        p_sc_engine_owner :
        assert (tid < 3 && work_live[index] && issued[index] &&
            (state != EngService || sent.tid == tid) &&
            home.completions.buffer_index_q[index] == 2'(e) && home.result_match[e] &&
            home.completions.buffer_owned_q[index] && !home.completions.result_valid_q[index] &&
            home.gen_engine[e].service.request_q.q == home.completions.work_identity[index] &&
            addr == home.waiting_addr[index] &&
                home.engine_opcode[e] == home.waiting_opcode[index]);
      if (engine_zero[e]) p_sc_engine_endpoint : assert (sc_waiting && addr == ep_zero.addr);
      if (engine_sc[e])
        p_sc_engine_attempt : assert (sending_sc && !home.gen_engine[e].service.quick_q);
      if (probe_hold[e])
        p_sc_probe_offer :
        assert (state == EngService && progress == EngProbeOffer && overlap_probe == sent);
      if (ack_hold[e])
        p_sc_ack_offer :
        assert (state == EngService && progress == EngProbeAck && overlap_ack == ack);
      if (success && state == EngService) begin
        p_sc_probe :
        assert (progress <= EngProbeAck && sent.addr == addr && sent.tid == tid &&
            (read_probe || (sent.opcode == coherence_pkg::CheckSC &&
             (progress == EngProbeOffer || progress == EngProbeWait))));
        if (progress == EngProbeWait) begin
          p_sc_wait :
          assert (hart.probe_valid_q && !hart.pf_reply_q && hart.probe_q == sent &&
              (l1d_r_valid ? phase == L1dIdle : (read_probe ?
               (op == L1dProbeOp && (phase == L1dLookup || phase == L1dLookupWait ||
                   phase == L1dUpdate || phase == L1dProbeAbsorb || phase == L1dProbeReply)) :
               (phase == L1dIdle || (op == L1dProbeOp && phase == L1dProbeReply)))));
          // Each engine compares its own copy of the reply key.
          if (read_probe || phase != L1dIdle || l1d_r_valid)
            p_sc_reply :
            assert (hart.reply_q.addr == addr && hart.reply_q.tid == tid &&
                l1d_r_key == {coherence_pkg::HomeResults{tid, addr[AddrWidth-1:5]}} &&
                (read_probe ? hart.reply_q.opcode != coherence_pkg::CheckAck :
                 hart.reply_q.opcode == coherence_pkg::CheckAck && !hart.reply_q.absorbed));
        end
        if (progress == EngProbeAck)
          p_sc_ack : assert (ack.absorbed && !ack.error && ack.addr == addr && ack.tid == tid);
      end
      if (success && (state == EngUpdate || state == EngUpdateWait || state == EngResult ||
          (state == EngService && progress == EngProbeDone)))
        p_sc_past_probe : assert (same_sc == 0);
      if (engine_sc[e] && home.engine_result[e] && success)
        p_sc_result_excl : assert (same_sc == 0);
    end
  end
  for (genvar s = 0; s < 2; s++) begin : gen_matching
    always_ff @(posedge i_clk)
      if (!rst && home.run && success && state == EngService && same_sc[s]) begin
        if (progress == EngProbeWait && read_probe) begin
          p_sc_absorb : assert (hart.probe_absorbed_q && hart.probe_put_q == 1'(s));
          if (l1d_r_valid || phase == L1dProbeReply || phase == L1dProbeAbsorb ||
              phase == L1dUpdate)
            p_sc_claim : assert (hart.reply_q.absorbed && hart.reply_q.put_id == 1'(s));
        end
        if (progress == EngProbeAck)
          p_sc_ack_slot :
          assert (ack.put_id == 1'(s) && (!home.ack_ready[e] ||
              (l1d_wa_valid && hart.wb_wa_ready[s] && !overlap_ack.error)));
      end
  end
end
