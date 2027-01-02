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

// Values of the production controllers' encoded state observations.
localparam int L1dIdle=0, L1dLookup=1, L1dLookupWait=2, L1dAcquire=3, L1dFreeze=4, L1dUpdate=5,
    L1dUpdateWait=6, L1dProbeAbsorb=7, L1dProbeReply=8, L1dLocalCheck=9, L1dLocalReadReady=10,
    L1dLocalWaitWrite=11, L1dLocalMerge=12, L1dLocalRelease=13, L1dLocalFail=14;
localparam int L1dReadOp=0, L1dStoreOp=1, L1dGrantOp=2, L1dProbeOp=3, L1dMaintOp=4,
    L1dAtomicWriteOp=5, L1dSCOp=6, L1dPrefetchOp=7, L1dLookaheadOp=8, L1dTwinOp=9;
localparam int EngineFree=0, EngineLookup=1, EngineService=2, EngineUpdate=3,
    EngineUpdateWait=4, EngineResult=5, EngineFatal=6;
localparam int EngineProbeDone = 0, EngineProbeOffer = 1, EngineProbeWait = 2, EngineProbeAck = 3;

// Prove the array's phase and countdown bounds before using ownership
// induction. Arbitrary initial countdowns must not keep an answered shadow
// lookup alive while its former read slot is allocated again.
always_ff @(posedge i_clk)
  if (!rst) begin
    p_env_array_phase : assert (hart.array.phase_q <= 5);
    if (hart.array.phase_q == 2)
      p_env_array_tag_count :
      assert (hart.array.count_q >= 1 && hart.array.count_q <= hart.array.TAG_READ_LATENCY);
    if (hart.array.phase_q == 3)
      p_env_array_data_count :
      assert (hart.array.count_q >= 1 && hart.array.count_q <= hart.array.DATA_READ_LATENCY);
    if (hart.array.phase_q == 5)
      p_env_array_write_count :
      assert (hart.array.count_q >= 1 && hart.array.count_q <= hart.array.DATA_WRITE_LATENCY + 1);
    p_env_array_response :
    assert (hart.array.resp_valid_q ==
        (hart.array.phase_q == 4 ||
         (hart.array.phase_q == 3 && hart.array.early_reply)));
    p_env_controller_phase : assert (hart.phase_q <= L1dLocalFail);
    p_env_active_stop : assert (hart.active || hart.i_fatal_stop || hart.o_fatal);
    if (hart.active) begin
      // A probe update changes tag state only; Freeze retains the lookup mask.
      if (hart.operation_q == L1dProbeOp &&
          (hart.phase_q == L1dFreeze || hart.phase_q == L1dUpdate))
        p_env_probe_tag_update : assert (hart.update_mask_q == '0);
      if (hart.PrefetchPort && hart.phase_q == L1dLookup)
        p_env_prefetch_no_lookup : assert (hart.operation_q != L1dPrefetchOp);
      if (hart.phase_q == L1dIdle || hart.phase_q == L1dLookup ||
          hart.phase_q == L1dProbeReply || hart.phase_q == L1dAcquire || hart.prefetch_fast)
        p_env_array_idle_relation :
        assert (
            (hart.array.phase_q == 0 || hart.array.phase_q == 1 ||
             hart.array.phase_q == 5) && !hart.array_valid && !hart.next_lookup);
      if (hart.phase_q == L1dLookupWait && !hart.prefetch_fast &&
          !(hart.o_fatal && hart.operation_q == L1dAtomicWriteOp))
        p_env_array_lookup_relation :
        assert (hart.array.phase_q >= 2 && hart.array.phase_q <= 4 && !hart.next_lookup);
      if (hart.phase_q == L1dUpdateWait)
        p_env_array_update_relation :
        assert ((hart.next_grant_q ? hart.array.phase_q == 2 :
            (hart.array.phase_q == 1 || hart.array.phase_q == 5)) &&
            !hart.array_valid &&
            (!hart.Overlap || hart.operation_q == L1dMaintOp || hart.update_done ||
             (hart.array.phase_q == 1 && !hart.update_ready)) &&
            (!hart.next_lookup ||
             (hart.update_done &&
              $onehot(
            {hart.next_grant_q, hart.next_store_q, hart.next_read_q}
        ))));
      if (hart.phase_q == L1dFreeze || hart.phase_q == L1dUpdate ||
          hart.phase_q == L1dLocalCheck || hart.phase_q == L1dLocalReadReady ||
          hart.phase_q == L1dLocalWaitWrite || hart.phase_q == L1dLocalMerge ||
          hart.phase_q == L1dLocalFail || hart.phase_q == L1dLocalRelease ||
          hart.phase_q == L1dProbeAbsorb)
        p_env_array_local_relation :
        assert (hart.array.phase_q == 1 && !hart.array_valid && !hart.next_lookup);
    end
  end

always_ff @(posedge i_clk)
  if (!rst) begin
    p_env_mem : assert (mem_pend_q == foundation.home.f_memory_pending_q);
    p_env_array : assert (hart.array_addr[4:0] == 0);
    p_env_freeze : assert (hart.freeze_addr_q[4:0] == 0);
  end
for (genvar wb = 0; wb < 2; wb++) begin : gen_env_wb
  coh_w_t packet;
  assign packet = hart.wb[wb];
  always_ff @(posedge i_clk)
    if (!rst)
      p_env_wb : assert (packet.addr[4:0] == 0 && packet.hart == 0 && packet.epoch == 0);
end

wire sc_wait = hart.live[0] && hart.acquisition_q.opcode==coherence_pkg::StoreConditional &&
    !hart.atomic_granted_q;
coh_r_t reply;
assign reply = l1d_r;
always_ff @(posedge i_clk)
  if (!rst) begin
    if (sc_wait) begin
      p_sc_other_idle : assert (hart.live[7:1] == 0);
      p_sc_no_store : assert (!hart.pending_q && !hart.store_push);
    end
  end
for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
  always_ff @(posedge i_clk)
    if (!rst) begin
      if (sc_wait && l1d_r_valid && hart.probe_q.opcode==coherence_pkg::ProbeRead &&
          hart.probe_q.addr==hart.acquisition_q.addr && hart.wb_live[wb] &&
          hart.wb_addr[wb]==reply.addr)
        p_sc_reply_wb : assert (reply.absorbed && reply.put_id == 1'(wb));
      if (l1d_g_valid && hart.ep_g_ready[0] && !home_g.error &&
          home_g.opcode==coherence_pkg::GrantM &&
          hart.acquisition_q.opcode==coherence_pkg::StoreConditional)
        p_sc_grant_wb : assert (!(hart.wb_live[wb] && hart.wb_addr[wb][31:5] == home_g.addr[31:5]));
    end
end
coh_d_t ep_demand[8];
for (genvar ep = 0; ep < 8; ep++) begin : gen_sc_endpoint
  assign ep_demand[ep] = l1d_d[ep];
  always_ff @(posedge i_clk)
    if (!rst && l1d_g_valid && hart.ep_g_ready[ep] && !home_g.error) begin
      if (ep != 0)
        p_route_l1d_grant_class :
        assert(home_g.opcode==(hart.ep_store[ep] ? coherence_pkg::GrantM : coherence_pkg::GrantS) ||
          (hart.ep_store[ep] && hart.f_ep_zero_q[ep] && home_g.opcode==coherence_pkg::GrantMZero));
        else if (hart.acquisition_q.opcode == coherence_pkg::GetMZero)
          p_route_l1d_zero_class :
          assert(home_g.opcode==coherence_pkg::GrantM || home_g.opcode==coherence_pkg::GrantMZero);
          else if (hart.acquisition_q.opcode==coherence_pkg::GetM ||
              hart.acquisition_q.opcode==coherence_pkg::Atomic)
            p_route_l1d_modified_class :
            assert (home_g.opcode == coherence_pkg::GrantM);
            else if (hart.acquisition_q.opcode == coherence_pkg::StoreConditional)
              p_route_l1d_sc_class :
              assert(home_g.opcode==coherence_pkg::GrantM ||
                  home_g.opcode==coherence_pkg::GrantFail);
              else p_route_l1d_shared_class : assert (home_g.opcode == coherence_pkg::GrantS);
    end
  always_ff @(posedge i_clk)
    if (!rst && l1d_g_valid && hart.ep_g_ready[ep] && !home_g.error)
      p_route_grant_class : assert (foundation.allowed(ep_demand[ep].opcode, home_g.opcode));
  always_ff @(posedge i_clk)
    if (!rst && hart.live[ep]) begin
      p_route_zero_class :
      assert (hart.f_ep_zero_q[ep] == (ep_demand[ep].opcode == coherence_pkg::GetMZero));
      p_route_identity : assert (ep_demand[ep].q == {2'b0, 2'b0, 4'(ep), 1'b0});
      if (ep == 0)
        p_route_zero_opcode :
        assert(ep_demand[ep].opcode==coherence_pkg::GetS ||
            ep_demand[ep].opcode==coherence_pkg::LoadReserved ||
          ep_demand[ep].opcode==coherence_pkg::GetM ||
              ep_demand[ep].opcode==coherence_pkg::GetMZero ||
          ep_demand[ep].opcode==coherence_pkg::Atomic ||
              ep_demand[ep].opcode==coherence_pkg::StoreConditional);
      if (ep != 0) begin
        p_route_store_class :
        assert (hart.ep_store[ep] == coherence_pkg::is_getm(ep_demand[ep].opcode));
        p_route_nonzero_opcode :
        assert(ep_demand[ep].opcode==coherence_pkg::GetS ||
            ep_demand[ep].opcode==coherence_pkg::GetM ||
            ep_demand[ep].opcode==coherence_pkg::GetMZero);
      end
    end
end
always_ff @(posedge i_clk)
  if (!rst) begin
    p_route_dma_phase : assert (dma_phase_q <= DmaWaitU);
    if (dma_phase_q != DmaIdle)
      p_route_dma_packet :
      assert(dma_d_q.q==DmaKey && (dma_d_q.opcode==coherence_pkg::DMARead ||
          dma_d_q.opcode==coherence_pkg::DMAWrite));
    if (d_arbiter.selected_q && d_arbiter.selected_port_q == 8 && !fatal)
      p_route_darb_dma : assert (dma_d_valid && home_d == dma_d_q);
    if (hart.live[0])
      p_route_owner_meta :
      assert(ep_demand[0] == hart.acquisition_q && hart.acquisition_sc_q ==
          (hart.acquisition_q.opcode==coherence_pkg::StoreConditional));
    if (hart.phase_q == L1dAcquire && hart.operation_q == L1dSCOp)
      p_sc_acquire_drain : assert (hart.live == 0);
    p_route_darb_mask :
    assert(d_arbiter.selected_port_q<9 && d_arbiter.next_q<9 && d_arbiter.selected_ports_q ==
        (d_arbiter.selected_q ? 9'b000000001<<d_arbiter.selected_port_q : 9'b0));
    if (c_arbiter.selected_q && c_arbiter.selected_port_q < 8) begin
      p_route_carb_sender : assert (l1d_c_valid[c_arbiter.selected_port_q]);
      p_route_carb_packet : assert (home_c == l1d_c[c_arbiter.selected_port_q]);
    end
    p_route_darb_later : assert (d_arbiter.later_q == (9'h1ff << d_arbiter.next_q));
    if (d_arbiter.selected_q && d_arbiter.selected_port_q < 8) begin
      p_route_darb_sender : assert (l1d_d_valid[d_arbiter.selected_port_q]);
      p_route_darb_packet : assert (home_d == l1d_d[d_arbiter.selected_port_q]);
    end
  end
for (genvar slot = 0; slot < 3; slot++) begin : gen_sc_home_owner
  coh_d_t request;
  assign request = foundation.home.completions.work[slot];
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.completions.live[slot]) begin
      p_route_home_class :
      assert((request.q.src==0 && request.q.port_class==0 && request.q.id<8 && !request.q.epoch)
          || request.q==DmaKey);
      if (request.q.src == 0) begin
        p_route_home_owner : assert (hart.live[request.q.id]);
        p_route_home_packet :
        assert(ep_demand[request.q.id].q==request.q &&
            ep_demand[request.q.id].opcode==request.opcode &&
            ep_demand[request.q.id].addr==request.addr);
      end
    end
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_sc_service
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    wire successful = foundation.home.engine_opcode[engine]==coherence_pkg::StoreConditional &&
        !foundation.home.gen_engine[engine].service.error_q &&
        !foundation.home.gen_engine[engine].service.failed_q;
    wire complete = ((foundation.home.gen_engine[engine].service.phase_q==EngineService &&
        foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeDone) ||
        (foundation.home.gen_engine[engine].service.phase_q>=EngineUpdate &&
        foundation.home.gen_engine[engine].service.phase_q<=EngineResult)) &&
        !foundation.home.f_engine_done[engine];
    always_ff @(posedge i_clk)
      if (!rst && successful && complete)
        p_sc_engine_clean :
        assert(!(hart.wb_live[wb] &&
            hart.wb_addr[wb][31:5]==foundation.home.engine_addr[engine][31:5]));
  end
end
for (genvar slot = 0; slot < 3; slot++) begin : gen_sc_buffer
  coh_d_t request;
  coh_g_t buffered;
  assign request = foundation.home.completions.work[slot];
  assign buffered = foundation.home.completions.buffer_q[
      foundation.home.completions.buffer_index_q[slot]];
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    always_ff @(posedge i_clk)
      if (!rst && foundation.home.completions.result_valid_q[slot] &&
          request.opcode==coherence_pkg::StoreConditional && !buffered.error &&
          buffered.opcode==coherence_pkg::GrantM)
        p_sc_buffer_clean :
        assert (!(hart.wb_live[wb] && hart.wb_addr[wb][31:5] == request.addr[31:5]));
  end
end
always_ff @(posedge i_clk)
  if (!rst && l1d_r_valid && hart.probe_q.opcode == coherence_pkg::CheckSC)
    p_sc_check_reply :
    assert (reply.opcode == coherence_pkg::CheckAck && !reply.absorbed && !reply.data_valid);
logic [2:0] home_owner[8];
coh_g_t captured_grant[8];
for (genvar ep = 0; ep < 8; ep++) begin : gen_route_return
  coh_c_t captured_completion;
  assign captured_completion = hart.gen_request[ep].request.completion_q;
  assign captured_grant[ep]  = hart.gen_request[ep].request.grant_q;
  for (genvar slot = 0; slot < 3; slot++) begin : gen_home
    coh_d_t request;
    assign request = foundation.home.completions.work[slot];
    assign home_owner[ep][slot]=foundation.home.completions.live[slot] &&
        request.q==ep_demand[ep].q && request.opcode==ep_demand[ep].opcode &&
        request.addr==ep_demand[ep].addr;
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      p_route_owner_unique : assert ($onehot0(home_owner[ep]));
      if (hart.f_ep_phase[ep][1]) p_route_sender_free : assert (home_owner[ep] == 0);
      if (|hart.f_ep_phase[ep][6:2]) p_route_endpoint_home : assert (|home_owner[ep]);
      if (|hart.f_ep_phase[ep][6:5])
        p_route_completion_identity :
        assert(captured_completion.q==ep_demand[ep].q &&
          captured_completion.addr==ep_demand[ep].addr &&
              captured_completion.tid==captured_grant[ep].tid);
      if (|hart.f_ep_phase[ep][6:3]) begin
        if (!captured_grant[ep].error)
          p_route_captured_class :
          assert (foundation.allowed(ep_demand[ep].opcode, captured_grant[ep].opcode));
        p_route_grant_identity :
        assert(captured_grant[ep].q==ep_demand[ep].q &&
            captured_grant[ep].addr==ep_demand[ep].addr);
        p_route_grant_owner :
        assert (captured_grant[ep].tid < 3 && home_owner[ep][captured_grant[ep].tid]);
        if (!captured_grant[ep].error && captured_grant[ep].opcode==coherence_pkg::GrantM &&
            (ep_demand[ep].opcode==coherence_pkg::Atomic ||
            ep_demand[ep].opcode==coherence_pkg::StoreConditional))
          p_route_grant_observed : assert (foundation.serial_granted_q[captured_grant[ep].tid]);
      end
    end
end
always_ff @(posedge i_clk)
  if (!rst) begin
    if (hart.atomic_granted_q && !hart.atomic_local_q)
      p_route_atomic_grant :
      assert (!captured_grant[0].error && captured_grant[0].opcode == coherence_pkg::GrantM);
    if (hart.probe_valid_q && hart.probe_q.opcode == coherence_pkg::CheckSC)
      p_route_check_probe :
      assert(hart.probe_q.tid<3 && home_owner[0][hart.probe_q.tid] &&
          ep_demand[0].opcode==coherence_pkg::StoreConditional);
    if (hart.atomic_q && !hart.atomic_local_q && hart.atomic_sc_q && hart.sc_checked_q)
      p_route_checked_owner :
      assert(hart.sc_tid_q<3 && home_owner[0][hart.sc_tid_q] &&
          foundation.serial_checked_q[hart.sc_tid_q]);
    if (l1d_p_valid)
      p_route_probe_format : assert (hart.probe_in.addr[4:0] == 0 && hart.probe_in.epoch == 0);
    if (l1d_p_valid && hart.atomic_q && !hart.atomic_local_q && hart.atomic_granted_q)
      p_sc_atomic_probe : assert (hart.probe_in.addr != hart.acquisition_q.addr);
    if (l1d_p_valid && hart.probe_in.opcode==coherence_pkg::ProbeRead && hart.atomic_q &&
        !hart.atomic_local_q && hart.atomic_sc_q && hart.sc_checked_q &&
        hart.probe_in.addr==hart.acquisition_q.addr)
      p_sc_checked_identity : assert (hart.probe_in.tid == hart.sc_tid_q);
  end
logic [1:0] engine_probe_owner;
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_probe
  assign
      engine_probe_owner[engine]=foundation.home.gen_engine[engine].service.phase_q==EngineService
      && foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeWait &&
      foundation.home.gen_engine[engine].service.probe_q==hart.probe_q;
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
always_ff @(posedge i_clk)
  if (!rst) begin
    if ((hart.probe_valid_q || hart.pf_reply_q) && hart.probe_q.tid < 3)
      p_route_probe_owner : assert (|engine_probe_owner);
    // R carries a held probe's reply or a probe page filter answer (pf_reply_q),
    // which holds no probe: a clean ProbeAck to a snapshot or read, whose first
    // cycle is the Lookup that skips the array (pf_fast_q).
    if (l1d_r_valid || hart.pf_reply_q || (hart.active && hart.pf_skip_q))
      p_route_reply_identity :
      assert(l1d_r_valid && (hart.probe_valid_q != hart.pf_reply_q) &&
          reply.tid==hart.probe_q.tid && reply.addr==hart.probe_q.addr &&
          (!hart.pf_reply_q || (reply.opcode==coherence_pkg::ProbeAck &&
           reply.state==coherence_pkg::Invalid && !reply.data_valid && !reply.absorbed &&
           (hart.probe_q.opcode==coherence_pkg::ProbeSnapshot ||
            hart.probe_q.opcode==coherence_pkg::ProbeRead))) &&
          (!hart.pf_skip_q || (hart.pf_reply_q && hart.phase_q==L1dLookup &&
           hart.operation_q==L1dProbeOp)));
    if (l1d_r_valid) begin
      p_route_reply_opcode :
      assert((hart.probe_q.opcode==coherence_pkg::CheckSC &&
          reply.opcode==coherence_pkg::CheckAck) || (hart.probe_q.opcode!=coherence_pkg::CheckSC
          && (reply.opcode==coherence_pkg::ProbeAck ||
          reply.opcode==coherence_pkg::ProbeData)));
    end
  end
always_ff @(posedge i_clk)
  if (!rst) begin
    if (hart.store_pop && hart.store_count == 1)
      p_sc_pop_twin_ready : assert (!hart.store_twin_pending);
    p_sc_store_ring :
    assert(hart.store_count<=L1dStoreRecords &&
        hart.f_store_next==L1dStoreIdxBits'(hart.store_head_index+
            L1dStoreIdxBits'(hart.store_count)));
    if (hart.phase_q == L1dFreeze)
      p_route_freeze_operation :
      assert(hart.operation_q==L1dGrantOp || hart.operation_q==L1dMaintOp ||
          hart.operation_q==L1dTwinOp);
    if (hart.store_twin_pending) p_sc_twin_pending_count : assert (hart.store_count != 0);
    if (hart.atomic_q && !hart.atomic_local_q && hart.atomic_granted_q)
      p_route_atomic_endpoint :
      assert((|hart.f_ep_phase[0][6:3]) &&
        (ep_demand[0].opcode==coherence_pkg::Atomic ||
            ep_demand[0].opcode==coherence_pkg::StoreConditional) &&
        hart.acquisition_q.addr=={hart.atomic_addr_q[31:5],5'b0});
    // The probe page filter's Lookup cycle, with its answer on R, is no lookup.
    if (hart.active && hart.operation_q==L1dProbeOp && !(hart.pf_fast_q && hart.pf_reply_q &&
        !hart.probe_valid_q && hart.phase_q==L1dLookup) &&
        (hart.phase_q==L1dLookup || hart.phase_q==L1dLookupWait || hart.phase_q==L1dUpdate ||
            hart.phase_q==L1dProbeAbsorb || hart.phase_q==L1dProbeReply))
      p_route_probe_operation :
      assert(hart.probe_valid_q && !l1d_r_valid &&
        (hart.phase_q==L1dProbeReply || hart.probe_q.opcode!=coherence_pkg::CheckSC) &&
        hart.reply_q.tid==hart.probe_q.tid && hart.reply_q.addr==hart.probe_q.addr);
    if (hart.active && hart.operation_q==L1dProbeOp &&
        (hart.phase_q==L1dUpdate || hart.phase_q==L1dProbeAbsorb || hart.phase_q==L1dProbeReply))
      p_route_probe_response :
      assert(hart.probe_q.opcode==coherence_pkg::CheckSC ?
        (hart.reply_q.opcode==coherence_pkg::CheckAck && !hart.reply_q.data_valid &&
            !hart.reply_q.absorbed) :
        (hart.reply_q.opcode==coherence_pkg::ProbeAck ||
            hart.reply_q.opcode==coherence_pkg::ProbeData));
    if (hart.phase_q == L1dProbeAbsorb || hart.phase_q == L1dProbeReply)
      p_route_probe_phase : assert (hart.operation_q == L1dProbeOp);
  end
for (genvar engine = 0; engine < 2; engine++) begin : gen_sc_ack
  coh_wa_t ack_packet;
  assign ack_packet = foundation.home.gen_engine[engine].service.ack_q;
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    always_ff @(posedge i_clk)
      if (!rst &&
          foundation.home.engine_opcode[engine]==coherence_pkg::StoreConditional &&
          foundation.home.gen_engine[engine].service.phase_q==EngineService &&
          foundation.home.gen_engine[engine].service.probe_phase_q==EngineProbeAck &&
          hart.wb_live[wb] && hart.wb_addr[wb][31:5]==foundation.home.engine_addr[engine][31:5])
        p_sc_ack_wb :
        assert(ack_packet.absorbed && ack_packet.put_id==1'(wb) &&
          ack_packet.addr==hart.wb_addr[wb] && !ack_packet.error && ack_packet.epoch==0);
  end
end

always_ff @(posedge i_clk)
  if (!rst && foundation.home.array_response)
    p_route_home_array_format : assert (foundation.home.array_addr[5:0] == 0);
for (genvar fill = 0; fill < 2; fill++) begin : gen_route_home_fill
  always_ff @(posedge i_clk)
    if (!rst)
      p_route_old_line_format : assert (foundation.home.fill_old_addr_q[fill][5:0] == 0);
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_home_probe
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.gen_engine[engine].service.phase_q == EngineService)
      p_route_probe_epoch : assert (foundation.home.gen_engine[engine].service.probe_q.epoch == 0);
end
always_ff @(posedge i_clk)
  if (!rst) begin
    if (hart.atomic_q && hart.atomic_written_q)
      p_route_written_granted : assert (hart.atomic_granted_q);
    if (hart.live[0] && (hart.acquisition_q.opcode==coherence_pkg::Atomic ||
        hart.acquisition_q.opcode==coherence_pkg::StoreConditional))
      p_route_atomic_request :
      assert(hart.atomic_q && !hart.atomic_local_q &&
        hart.acquisition_q.addr=={hart.atomic_addr_q[31:5],5'b0});
    if (hart.operation_q==L1dGrantOp && (hart.phase_q==L1dLookup || hart.phase_q==L1dLookupWait
        || hart.phase_q==L1dFreeze ||
        hart.phase_q==L1dUpdate || hart.phase_q==L1dUpdateWait))
      p_route_install_grant :
      assert(!hart.grant_q.error && hart.grant_q.opcode!=coherence_pkg::GrantFail &&
        hart.grant_q.q==captured_grant[hart.grant_ep_q].q &&
        hart.grant_q.tid==captured_grant[hart.grant_ep_q].tid &&
        hart.grant_q.addr==captured_grant[hart.grant_ep_q].addr &&
        hart.grant_q.opcode==captured_grant[hart.grant_ep_q].opcode &&
        hart.grant_q.error==captured_grant[hart.grant_ep_q].error);
  end

always_ff @(posedge i_clk)
  if (!rst) begin
    p_route_run_active : assert (!foundation.home.run || hart.active);
    // Compare every physical copy even on idle, stalled and stopped cycles.
    // The first reset edge clears both the packet and all of its keys.
    p_route_reply_keys :
    assert (l1d_r_key == {coherence_pkg::HomeResults{reply.tid, reply.addr[AddrWidth-1:5]}});
    p_route_reply_format :
    assert(reply.hart==0 && reply.epoch==0 && reply.put_epoch==0 && !reply.error &&
        reply.addr[4:0]==0);
    if (hart.probe_valid_q || hart.pf_reply_q)
      p_route_captured_probe_format :
      assert (hart.probe_q.epoch == 0 && hart.probe_q.addr[4:0] == 0);
  end
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_engine_packet
  coh_d_t packet, request;
  assign packet  = foundation.home.gen_engine[engine].service.request_q;
  assign request = foundation.home.completions.work[foundation.home.engine_tid[engine]];
  always_ff @(posedge i_clk)
    if (!rst && !foundation.home.engine_idle[engine] && !foundation.home.f_engine_done[engine])
      p_route_engine_packet :
      assert(foundation.home.completions.live[foundation.home.engine_tid[engine]] &&
          packet.q==request.q && packet.opcode==request.opcode && packet.addr==request.addr);
end

always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q==L1dAcquire && hart.operation_q==L1dReadOp &&
      hart.selected_kind_q==2)
    p_route_amo_acquire_address : assert (hart.atomic_addr_q == hart.lookup_addr_q);
always_ff @(posedge i_clk)
  if (!rst && hart.path_req_q)
    p_route_path_request :
    assert (hart.rd_valid_q[hart.path_id_q] && hart.rd_kind_q[hart.path_id_q] == 0);
for (genvar slot = 0; slot < 8; slot++) begin : gen_route_read_kind
  always_ff @(posedge i_clk) if (!rst) p_route_read_kind : assert (hart.rd_kind_q[slot] <= 2);
end
// path_prove proves the read-slot facts that keep p_route_path_request
// inductive; the prove stage assumes them.
`include "coherence_l1d_path_facts.svh"

always_ff @(posedge i_clk)
  if (!rst && hart.probe_valid_q && hart.probe_q.opcode == coherence_pkg::CheckSC)
    p_route_check_observed : assert (foundation.serial_checked_q[hart.probe_q.tid]);

always_ff @(posedge i_clk)
  if (!rst && hart.fail_owner_q)
    p_route_failed_read_flag : assert (hart.fail_clear_q);

// The array's tag phase lasts one cycle; data and initialization waits use at
// most two. Keep arbitrary induction states inside those counter ranges.
always_ff @(posedge i_clk)
  if (!rst)
    p_route_array_count :
    assert(hart.array.count_q<=2 && (hart.array.phase_q!=2 || hart.array.count_q==1) &&
        ((hart.array.phase_q!=3 && hart.array.phase_q!=5) || hart.array.count_q!=0));
always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q == L1dAcquire && hart.operation_q == L1dSCOp)
    p_route_sc_acquire_address : assert (hart.atomic_addr_q == hart.lookup_addr_q);

// Home acknowledgements contain no error result. A put's fatal state therefore
// cannot be entered in this composition, including while the CPU is stopping.
coh_wa_t route_ack;
assign route_ack = home_wa;
always_ff @(posedge i_clk)
  if (!rst) begin
    if (l1d_wa_valid) p_route_ack_error : assert (!route_ack.error);
    p_route_wb_not_fatal : assert (hart.wb_fatal == 0);
  end
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_engine_ack
  coh_wa_t packet;
  assign packet = foundation.home.gen_engine[engine].service.ack_q;
  always_ff @(posedge i_clk) if (!rst) p_route_ack_error : assert (!packet.error);
end
for (genvar fill = 0; fill < 2; fill++) begin : gen_route_fill_ack
  coh_wa_t packet;
  assign packet = foundation.home.fill_ack_q[fill];
  always_ff @(posedge i_clk) if (!rst) p_route_ack_error : assert (!packet.error);
end

// A captured probe remembers the frozen sector it found. An absorbed reply
// carries that put's owner until the home returns its keyed acknowledgement.
for (genvar wb = 0; wb < 2; wb++) begin : gen_sc_put_owner
  coh_w_t packet, frozen;
  logic [1:0] engine_owner, fill_owner;
  assign packet = foundation.home.put_q[wb];
  assign frozen = hart.wb[wb];
  always_ff @(posedge i_clk)
    if (!rst) begin
      if (hart.wb_live[wb])
        p_sc_put_id :
        assert (frozen.put_id == 1'(wb) && hart.gen_put[wb].put.ack_addr_q == frozen.addr);
      if (hart.gen_put[wb].put.phase_q == 1 && hart.gen_put[wb].put.absorbed_q) begin
        p_sc_absorbed_owner :
        assert(((hart.phase_q==L1dProbeReply || l1d_r_valid) && reply.absorbed &&
            reply.put_id==1'(wb) && reply.addr==hart.wb_addr[wb]) ||
            (|engine_owner) || (|fill_owner));
        p_sc_absorbed_not_sent : assert (!hart.gen_put[wb].put.i_w_ready);
      end
      if (foundation.home.put_busy_q[wb])
        p_sc_home_put_owner :
        assert(hart.wb_live[wb] && hart.gen_put[wb].put.phase_q==2 &&
            packet.addr==hart.wb_addr[wb] && packet.put_id==1'(wb) &&
            !packet.hart && !packet.epoch);
      if (hart.gen_put[wb].put.phase_q == 2)
        p_sc_accepted_put_owner :
        assert (foundation.home.put_busy_q[wb] && packet.addr == hart.wb_addr[wb]);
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
  if (!rst && hart.active && hart.phase_q == L1dAcquire &&
      hart.operation_q == L1dReadOp && hart.selected_kind_q != 2)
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

`ifdef L1D_HOME_ZERO_AUX
// Split the GetMZero acquire assertion into its record shape and one
// upper-sector conflict check for each possible selected slot. The
// lookup task uses these facts at the same sample as the original check.

wire lookup_zero_acquire = !rst && hart.active && hart.phase_q == L1dAcquire &&
    (hart.operation_q == L1dStoreOp || hart.operation_q == L1dLookaheadOp) &&
    hart.zero_acquire_q && hart.HOME_LINE_BYTES == 64;
wire [L1dStoreIdxBits-1:0] lookup_following_record = hart.store_selected_q + 1'b1;

always_ff @(posedge i_clk)
  if (lookup_zero_acquire)
    p_lookup_zero_shape :
    assert (hart.store_valid[hart.store_selected_q] &&
        !hart.store_twin[hart.store_selected_q] && !hart.store_addr[hart.store_selected_q][5] &&
        hart.store_valid[lookup_following_record] && hart.store_upper[lookup_following_record] &&
        ((hart.store_zero[hart.store_selected_q] && hart.store_twin[lookup_following_record]) ||
         hart.pair_acquire_q));

for (genvar slot = 0; slot < L1dStoreRecords; slot++) begin : gen_lookup_zero_conflict
  always_ff @(posedge i_clk)
    if (lookup_zero_acquire && hart.store_selected_q == L1dStoreIdxBits'(slot))
      p_lookup_zero_conflict : assert (!hart.zero_sibling_conflict_q[slot]);
end
`endif

`ifdef FROST_RVY
// RVY: check the connected capability-tag ports on both the L1D read output
// and the home memory request port, and cover non-zero tag transport on each.
logic rvy_past_q = 1'b0;
always_ff @(posedge i_clk) begin
  rvy_past_q <= 1'b1;
  if (!rst) begin
    if (hart_read_valid && hart_read_error) p_rvy_read_error_no_ctag : assert (!hart_read_ctag);
    if (rvy_past_q && !$past(rst) && $past(hart_read_valid && !i_read_ready))
      p_rvy_read_cap_stable :
      assert (hart_read_valid && hart_read_ctag == $past(
          hart_read_ctag
      ) && hart_read_hi == $past(
          hart_read_hi
      ));
    if (rvy_past_q && !$past(rst) && $past(!hart_read_valid || i_read_ready) && hart_read_valid)
      p_rvy_read_cap_source :
      assert ({hart_read_ctag, hart_read_hi} == ($past(
          hart.rd_response
      ) ? $past(
          hart.rd_cap_q[hart.rd_result]
      ) : $past(
          hart.bypass_cap
      )));
    if (mem_req_valid && !mem_req_write)
      p_rvy_mem_req_read_ctag_zero : assert (mem_req_ctag == 4'd0);
    if (mem_req_valid && mem_req_write)
      p_rvy_mem_req_write_ctag_wb :
      assert (mem_req_ctag == foundation.home.wb_held_ctag_q[mem_req_id[0]]);
    c_rvy_read_ctag_set :
    cover (hart_read_valid && !hart_read_error && hart_read_ctag && hart_read_hi != 64'd0);
    c_rvy_mem_write_ctag_set : cover (mem_req_valid && mem_req_write && (|mem_req_ctag));
  end
end
`endif
