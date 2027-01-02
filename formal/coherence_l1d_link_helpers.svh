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
localparam int L1dIdle=0, L1dLookup=1, L1dLookupWait=2, L1dAcquire=3, L1dFreeze=4, L1dUpdate=5,
    L1dUpdateWait=6, L1dProbeAbsorb=7, L1dProbeReply=8, L1dLocalCheck=9, L1dLocalReadReady=10,
    L1dLocalWaitWrite=11, L1dLocalMerge=12, L1dLocalRelease=13, L1dLocalFail=14;
localparam int L1dReadOp=0, L1dStoreOp=1, L1dGrantOp=2, L1dProbeOp=3, L1dMaintOp=4,
    L1dAtomicWriteOp=5, L1dSCOp=6, L1dPrefetchOp=7, L1dLookaheadOp=8, L1dTwinOp=9;
localparam int EngineFree=0, EngineLookup=1, EngineService=2, EngineUpdate=3,
    EngineUpdateWait=4, EngineResult=5, EngineFatal=6;
localparam int EngineProbeDone = 0, EngineProbeOffer = 1, EngineProbeWait = 2, EngineProbeAck = 3;

// SC lookup and acquisition keep the owner selected at CPU acceptance.
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dSCOp &&
      (hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait ||
       hart.phase_q == L1dAcquire || hart.phase_q == L1dLocalCheck))
    begin
    p_route_sc_operation_owner : assert (hart.atomic_q && hart.atomic_sc_q);
    p_route_sc_operation_free : assert (!hart.live[0]);
  end

// Speculative read lookup starts only while the atomic owner is idle.
always_ff @(posedge i_clk)
  if (!rst && (hart.operation_q == L1dLookaheadOp || hart.operation_q == L1dPrefetchOp) &&
      (hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait || hart.phase_q == L1dAcquire))
    p_route_speculative_atomic_idle : assert (!hart.atomic_q);

// #747 lets a head store wait in Acquire without write-back credit. Its
// sector must stay free of live endpoints throughout that wait, including
// cycles without an acquisition handshake.
logic [L1dMisses-1:0] store_acquire_same_sector;
for (genvar ep = 0; ep < L1dMisses; ep++) begin : gen_go_store_acquire
  assign store_acquire_same_sector[ep] = hart.live[ep] &&
      ep_demand[ep].addr[AddrWidth-1:5] == hart.pending_addr_q[AddrWidth-1:5];
end
always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q == L1dAcquire && hart.operation_q == L1dStoreOp)
    p_go_store_acquire_owners : assert (!(|store_acquire_same_sector));

`include "coherence_l1d_path_facts.svh"
// The s{1,2,3}_retain_cover tasks reach the case these facts are for, under
// the CPU contracts alone: a load refused during a non-read LookupWait stays
// requested and is then taken, or a fatal stop freezes the controller while
// such a request is kept. path_kept_q marks a request kept by that rule.
logic path_kept_q;
always_ff @(posedge i_clk)
  if (rst || i_read_valid) path_kept_q <= 1'b0;
  else
    path_kept_q <= hart.path_offer && !hart.path_ready && hart.phase_q == L1dLookupWait &&
        hart.operation_q != L1dReadOp;
always_ff @(posedge i_clk)
  if (!rst) begin
    c_retain_taken : cover (path_kept_q && hart.path_take);
    c_retain_stopped : cover (path_kept_q && !hart.active);
  end

logic [1:0] fill_probe_owner;
for (genvar fill = 0; fill < 2; fill++) begin : gen_route_fill_packet
  coh_p_t  probe;
  coh_wa_t ack;
  assign probe = foundation.home.fill_probe[fill];
  assign ack = foundation.home.fill_ack_q[fill];
  assign fill_probe_owner[fill]=foundation.home.fill_phase_q[fill]==1 &&
      foundation.home.recall_phase_q[fill]==1 && probe==hart.probe_q;
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.fill_phase_q[fill]==1 &&
        foundation.home.recall_phase_q[fill]==2)
      p_route_fill_ack_packet :
      assert(ack.absorbed && !ack.hart && !ack.epoch &&
          ack.addr==probe.addr && ack.tid==probe.tid);
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_ack_packet
  coh_wa_t ack;
  assign ack = foundation.home.gen_engine[engine].service.ack_q;
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.gen_engine[engine].service.phase_q==EngineService &&
        foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeAck)
      p_route_engine_ack_packet :
      assert(ack.absorbed && !ack.hart && !ack.epoch &&
          ack.addr==foundation.home.engine_addr[engine] &&
          ack.tid==foundation.home.engine_tid[engine]);
end
// A probe page filter answer (pf_reply_q) keeps its captured probe in probe_q.
always_ff @(posedge i_clk)
  if (!rst && (hart.probe_valid_q || hart.pf_reply_q))
    p_route_captured_probe_owner : assert ((|engine_probe_owner) || (|fill_probe_owner));
if (LINK_STAGES != 0) begin : gen_sc_linked_put
  logic [1:0][LINK_STAGES-1:0] linked_reply_owners;
  // The always-ready reply link drains after fatal stop. The home keeps its
  // probe state but cannot acknowledge such a reply until reset.
  logic [1:0] stopped_reply_q;
  coh_r_t stopped_reply;
  assign stopped_reply = home_r;
  for (genvar wb = 0; wb < 2; wb++) begin : gen_stopped_reply
    always_ff @(posedge i_clk) begin
      if (rst) stopped_reply_q[wb] <= 1'b0;
      else if (home_r_valid && !home_r_ready && fatal && stopped_reply.absorbed &&
          stopped_reply.put_id == 1'(wb))
        stopped_reply_q[wb] <= 1'b1;
      if (!rst && stopped_reply_q[wb]) begin
        p_sc_stopped_reply_fatal : assert (fatal);
        p_sc_stopped_reply_owner :
        assert (hart.wb_live[wb] && hart.gen_put[wb].put.phase_q == 1 &&
            hart.gen_put[wb].put.absorbed_q);
      end
    end
  end
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_reply_pipe
    coh_r_t packet;
    assign packet = link_r.gen_always.payload_q[stage*(AddrWidth+275)+:(AddrWidth+275)];
    for (genvar wb = 0; wb < 2; wb++) begin : gen_put
      assign linked_reply_owners[wb][stage]=link_r.gen_always.valid_q[stage] &&
        packet.absorbed && packet.put_id==1'(wb) && packet.addr==hart.wb_addr[wb];
      always_ff @(posedge i_clk)
        if (!rst && link_r.gen_always.valid_q[stage] && packet.absorbed && packet.put_id == 1'(wb))
          p_sc_reply_pipe_owner :
          assert(hart.wb_live[wb] && hart.gen_put[wb].put.phase_q==1 &&
            hart.gen_put[wb].put.absorbed_q && hart.wb_addr[wb]==packet.addr &&
            hart.gen_put[wb].put.absorb_tid_q==packet.tid);
    end
  end
  // A captured probe remembers the frozen sector it found. An absorbed reply
  // carries that put's owner until the home returns its keyed acknowledgement.
  for (genvar wb = 0; wb < 2; wb++) begin : gen_sc_put_owner
    coh_w_t packet, frozen;
    logic [1:0] engine_owner, fill_owner;
    assign packet = foundation.home.put_q[wb];
    assign frozen = hart.wb[wb];
    wire local_absorbed_owner = (hart.phase_q==L1dProbeReply || l1d_r_valid) &&
      reply.absorbed && reply.put_id==1'(wb) && reply.addr==hart.wb_addr[wb];
    // The absorbed put moves from the private reply through one home ack to WA.
    // The old owner has relinquished it before the next stage can hold it.
    always_ff @(posedge i_clk)
      if (!rst)
        p_sc_link_absorbed_unique :
        assert ($onehot0(
            {
              local_absorbed_owner,
              engine_owner,
              fill_owner,
              linked_reply_owners[wb],
              stopped_reply_q[wb],
              gen_route_writeback.absorbed_ack[wb]
            }
        ));
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (hart.wb_live[wb])
          p_sc_put_id :
          assert (frozen.put_id == 1'(wb) && hart.gen_put[wb].put.ack_addr_q == frozen.addr);
        if (hart.gen_put[wb].put.phase_q == 1 && hart.gen_put[wb].put.absorbed_q) begin
          p_sc_link_absorbed_owner :
          assert(((hart.phase_q==L1dProbeReply || l1d_r_valid) && reply.absorbed &&
            reply.put_id==1'(wb) && reply.addr==hart.wb_addr[wb]) ||
            (|engine_owner) || (|fill_owner) || (|linked_reply_owners[wb]) ||
            stopped_reply_q[wb] || (|gen_route_writeback.absorbed_ack[wb]));
          p_sc_absorbed_not_sent : assert (!hart.gen_put[wb].put.i_w_ready);
        end
        if (foundation.home.put_busy_q[wb])
          p_sc_link_home_put_owner :
          assert(hart.wb_live[wb] &&
            (hart.gen_put[wb].put.phase_q==2 ||
             (gen_route_writeback.returning && hart.wb_selected_q && hart.wb_select_q==1'(wb))) &&
            packet.addr==hart.wb_addr[wb] && packet.put_id==1'(wb) &&
            !packet.hart && !packet.epoch);
        if (hart.gen_put[wb].put.phase_q == 2)
          p_sc_link_accepted_put_owner :
          assert ((foundation.home.put_busy_q[wb] && packet.addr == hart.wb_addr[wb]) ||
            (|gen_route_writeback.ordinary_ack[wb]));
        if (hart.operation_q==L1dProbeOp && (hart.phase_q==L1dLookup ||
          hart.phase_q==L1dLookupWait || hart.phase_q==L1dUpdate ||
          hart.phase_q==L1dProbeAbsorb) && hart.wb_live[wb] &&
          hart.wb_addr[wb]==hart.probe_q.addr)
          p_sc_probe_wb_match : assert (hart.probe_absorbed_q && hart.probe_put_q == 1'(wb));
        if (sc_wait && hart.phase_q==L1dProbeReply &&
          hart.probe_q.opcode==coherence_pkg::ProbeRead &&
          hart.probe_q.addr==hart.acquisition_q.addr && hart.wb_live[wb] &&
          hart.wb_addr[wb]==hart.probe_q.addr)
          p_sc_reply_pending_wb : assert (reply.absorbed && reply.put_id == 1'(wb));
        if ((hart.phase_q==L1dProbeReply || l1d_r_valid) && reply.absorbed &&
          reply.put_id==1'(wb))
          p_sc_absorbed_reply_owner :
          assert(hart.wb_live[wb] && hart.gen_put[wb].put.phase_q==1 &&
            hart.gen_put[wb].put.absorbed_q && hart.wb_addr[wb]==reply.addr &&
            hart.gen_put[wb].put.absorb_tid_q==reply.tid);
      end
    for (genvar engine = 0; engine < 2; engine++) begin : gen_engine
      coh_wa_t ack_packet;
      assign ack_packet = foundation.home.gen_engine[engine].service.ack_q;
      assign engine_owner[engine]=
        foundation.home.gen_engine[engine].service.phase_q==EngineService &&
        foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeAck &&
        ack_packet.absorbed && ack_packet.put_id==1'(wb) &&
        ack_packet.addr==hart.wb_addr[wb];
      always_ff @(posedge i_clk)
        if (!rst && !foundation.home.engine_idle[engine] &&
          !foundation.home.f_engine_done[engine] &&
          !foundation.home.gen_engine[engine].service.error_q &&
          foundation.home.gen_engine[engine].service.phase_q!=EngineLookup)
          p_sc_serviced_put_exclusion :
          assert(!(foundation.home.put_busy_q[wb] &&
            packet.addr[31:5]==foundation.home.engine_addr[engine][31:5]));
      always_ff @(posedge i_clk)
        if (!rst && foundation.home.gen_engine[engine].service.phase_q==EngineService &&
          foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeAck &&
          ack_packet.put_id==1'(wb))
          p_sc_engine_ack_owner :
          assert(hart.wb_live[wb] && hart.gen_put[wb].put.phase_q==1 &&
            hart.gen_put[wb].put.absorbed_q && hart.wb_addr[wb]==ack_packet.addr &&
            hart.gen_put[wb].put.absorb_tid_q==ack_packet.tid);
    end
    for (genvar fill = 0; fill < 2; fill++) begin : gen_fill
      coh_wa_t ack_packet;
      assign ack_packet = foundation.home.fill_ack_q[fill];
      assign fill_owner[fill]=foundation.home.fill_phase_q[fill]==1 &&
        foundation.home.recall_phase_q[fill]==2 && ack_packet.absorbed &&
        ack_packet.put_id==1'(wb) && ack_packet.addr==hart.wb_addr[wb];
      always_ff @(posedge i_clk)
        if (!rst && foundation.home.fill_phase_q[fill]==1 &&
          foundation.home.recall_phase_q[fill]==2 && ack_packet.put_id==1'(wb))
          p_sc_fill_ack_owner :
          assert(hart.wb_live[wb] && hart.gen_put[wb].put.phase_q==1 &&
            hart.gen_put[wb].put.absorbed_q && hart.wb_addr[wb]==ack_packet.addr &&
            hart.gen_put[wb].put.absorb_tid_q==ack_packet.tid);
    end
    for (genvar record = 0; record < L1dStoreRecords; record++) begin : gen_record
      always_ff @(posedge i_clk)
        if (!rst && hart.active && hart.phase_q==L1dUpdate &&
          hart.operation_q!=L1dGrantOp && hart.operation_q!=L1dMaintOp &&
          hart.operation_q!=L1dTwinOp && hart.look_snapshot_valid_q &&
          hart.store_valid[record] && !hart.store_twin[record] && hart.wb_live[wb] &&
          hart.store_addr[record][31:5]==hart.wb_addr[wb][31:5])
          p_sc_update_look_sample : assert (hart.look_owner_conflict_q[record]);
    end
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      p_sc_put_distinct :
      assert (!(hart.wb_live[0] && hart.wb_live[1] && hart.wb_addr[0] == hart.wb_addr[1]));
      if (l1d_wa_valid) p_sc_ack_taken : assert (l1d_wa_ready);
    end

  // A freeze copies the Modified victim still present in the one-way tag array.
  localparam int ScTagBits = AddrWidth - 6, ScTagEntryBits = ScTagBits + 3;
  logic [ScTagEntryBits-1:0] sc_freeze_tag;
  assign sc_freeze_tag = hart.f_arr_tags[hart.freeze_addr_q[5]*ScTagEntryBits+:ScTagEntryBits];
  always_ff @(posedge i_clk)
    if (!rst && hart.active && hart.phase_q == L1dFreeze)
      p_sc_freeze_tag :
      assert(sc_freeze_tag[ScTagBits+:2]==coherence_pkg::Modified &&
        sc_freeze_tag[ScTagBits-1:0]==hart.freeze_addr_q[31:6]);

  // Check both the live matches and the issued subset that masks W.
  // A release cannot name a completion that is still live on the following edge.
  logic [2:0] sc_put_completions;
  coh_w_t sc_selected_put;
  assign sc_selected_put = foundation.home.selected_put_q;
  for (genvar slot = 0; slot < 3; slot++) begin : gen_sc_put_conflict
    coh_d_t request;
    assign request = foundation.home.completions.work[slot];
    assign sc_put_completions[slot]=foundation.home.completions.live[slot] &&
      !foundation.home.completions.slot_prefetch[slot] &&
      request.addr[31:5]==sc_selected_put.addr[31:5];
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      p_sc_released_not_live :
      assert ((foundation.home.completions.released_q & foundation.home.completions.live) == 0);
      if (foundation.home.put_selected_q)
        p_sc_put_busy_exact :
        assert (foundation.home.put_busy == (|sc_put_completions) &&
          foundation.home.put_issued ==
          (|(sc_put_completions & foundation.home.completions.issued_q)));
    end

end

// With a valid look-ahead sample, every older record has kept its address.
// A newly allocated zero twin is youngest, so cannot be an older blocker.
logic sc_look_pair_sample;
always_comb begin
  sc_look_pair_sample = 1'b1;
  for (int slot = 0; slot < L1dStoreRecords; slot++)
  for (int older = 0; older < L1dStoreRecords; older++)
  if (hart.look_snapshot_valid_q && hart.store_valid[slot] && !hart.store_twin[slot] &&
          hart.store_valid[older] &&
          L1dStoreIdxBits'(L1dStoreIdxBits'(older)-hart.store_head_index) <
          L1dStoreIdxBits'(L1dStoreIdxBits'(slot)-hart.store_head_index) &&
          hart.look_pair_conflict_q[slot][older] !=
          ((hart.store_addr[slot][31:5] == hart.store_addr[older][31:5]) ||
           ((hart.l2_set(
          hart.store_addr[slot]
      ) == hart.l2_set(
          hart.store_addr[older]
      )) && (hart.store_addr[slot][31:6] != hart.store_addr[older][31:6]))))
    sc_look_pair_sample = 1'b0;
end
always_ff @(posedge i_clk) if (!rst) p_sc_look_pair_sample : assert (sc_look_pair_sample);

// The store ring's valid mask remains exact even after service stops.
for (genvar age = 0; age < L1dStoreRecords; age++) begin : gen_sc_store_valid
  always_ff @(posedge i_clk)
    if (!rst)
      p_sc_store_valid :
      assert (hart.store_valid[L1dStoreIdxBits'(hart.store_head_index+L1dStoreIdxBits'(age))] ==
          (L1dStoreCountBits'(age) < hart.store_count));
end

// A data probe has prepared these fields before claiming a frozen put.
// They remain held if service stops before its reply can be sent.
always_ff @(posedge i_clk)
  if (!rst && hart.operation_q == L1dProbeOp && hart.probe_q.opcode != coherence_pkg::CheckSC &&
      (hart.phase_q == L1dUpdate || hart.phase_q == L1dProbeAbsorb ||
       hart.phase_q == L1dProbeReply))
    p_sc_probe_reply_fields :
    assert (reply.absorbed == hart.probe_absorbed_q && reply.put_id == hart.probe_put_q &&
        reply.addr == hart.probe_q.addr);

// The home emits epoch zero and this hart returns its fixed identity.
always_ff @(posedge i_clk)
  if (!rst) begin
    p_route_private_probe_epoch : assert (!hart.probe_q.epoch);
    p_route_private_reply_header : assert (!reply.hart && !reply.epoch && !reply.put_epoch);
  end

// An ordinary read acquisition cannot coexist with the selected atomic.
// Remote AMO acquisition follows LocalCheck with the AMO kind held.
always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q == 3 &&
      hart.operation_q == 0 && hart.selected_kind_q != 2)
    p_route_read_acquire_exclusive : assert (!hart.atomic_q);

// An SC engine checks the reservation, then reads the sector under that owner.
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_sc_probe_kind
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.gen_engine[engine].service.phase_q == EngineService &&
        foundation.home.engine_opcode[engine] == coherence_pkg::StoreConditional)
      p_route_sc_probe_kind :
      assert(foundation.home.gen_engine[engine].service.probe_q.opcode == coherence_pkg::CheckSC ||
          foundation.home.gen_engine[engine].service.probe_q.opcode == coherence_pkg::ProbeRead);
end

// A selected put has crossed an edge with a valid offer. Its registered
// blocking checks therefore have a complete address history, even in the
// first state of an induction window.
always_ff @(posedge i_clk)
  if (!rst && foundation.home.put_selected_q) begin
    p_route_put_selection_ready : assert (foundation.home.reference_ready_q);
    p_route_put_selection_history : assert (foundation.home.held_put_exact_q);
  end

// Every private way selector names the sole way in this composition.
// These bounds also constrain maintenance visits before an array response.
always_ff @(posedge i_clk)
  if (!rst)
    p_route_private_way_bounds :
    assert (hart.way_q == 0 && hart.maint_way_q == 0 &&
        hart.f_arr_visit_way == 0 && hart.array_way == 0);

// Endpoint zero captures the same request in both packet registers.
always_ff @(posedge i_clk)
  if (!rst && hart.live[0])
    p_route_acquisition_packet : assert (ep_demand[0] == hart.acquisition_q);

// Twin installation visits the pending head's sector before freezing a victim.
always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.operation_q == L1dTwinOp &&
      (hart.phase_q == L1dLookup || hart.phase_q == L1dLookupWait))
    p_route_twin_lookup_address : assert (hart.lookup_addr_q == hart.pending_addr_q);

// The lower record has popped when its endpoint owes a twin installation.
logic [L1dStoreRecords-1:0] twin_acquired_record;
for (genvar slot = 0; slot < L1dStoreRecords; slot++) begin : gen_route_twin_record
  assign twin_acquired_record[slot] = hart.store_valid[slot] && hart.store_acquired[slot] &&
      hart.store_ep[slot] == hart.twin_ep_q;
end
always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.twin_owed)
    p_route_twin_record_free : assert (!(|twin_acquired_record));
