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
wire sc_wait = hart.live[0] && hart.acquisition_q.opcode==coherence_pkg::StoreConditional &&
    !hart.atomic_granted_q;
coh_g_t received_grant;
assign received_grant = l1d_g;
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
          hart.probe_q.addr==hart.acquisition_q.addr && hart.wb_live[wb] && hart.wb_addr[wb]==
          reply.addr)
        p_sc_reply_wb : assert (reply.absorbed && reply.put_id == 1'(wb));
      if (l1d_g_valid && hart.ep_g_ready[0] && !received_grant.error && received_grant.opcode==
          coherence_pkg::GrantM && hart.acquisition_q.opcode==coherence_pkg::StoreConditional)
        p_sc_grant_wb :
        assert (!(hart.wb_live[wb] && hart.wb_addr[wb][31:5] == received_grant.addr[31:5]));
    end
end
coh_d_t ep_demand[8];
for (genvar ep = 0; ep < 8; ep++) begin : gen_sc_endpoint
  assign ep_demand[ep] = l1d_d[ep];
  always_ff @(posedge i_clk)
    if (!rst && l1d_g_valid && hart.ep_g_ready[ep] && !received_grant.error) begin
      if (ep != 0)
        p_route_l1d_grant_class :
        assert(received_grant.opcode==(hart.ep_store[ep] ? coherence_pkg::GrantM :
            coherence_pkg::GrantS) ||
          (hart.ep_store[ep] && hart.f_ep_zero_q[ep] && received_grant.opcode==
              coherence_pkg::GrantMZero));
        else if (hart.acquisition_q.opcode == coherence_pkg::GetMZero)
          p_route_l1d_zero_class :
          assert(received_grant.opcode==coherence_pkg::GrantM || received_grant.opcode==
              coherence_pkg::GrantMZero);
          else if (hart.acquisition_q.opcode==coherence_pkg::GetM || hart.acquisition_q.opcode==
              coherence_pkg::Atomic)
            p_route_l1d_modified_class :
            assert (received_grant.opcode == coherence_pkg::GrantM);
            else if (hart.acquisition_q.opcode == coherence_pkg::StoreConditional)
              p_route_l1d_sc_class :
              assert(received_grant.opcode==coherence_pkg::GrantM || received_grant.opcode==
                  coherence_pkg::GrantFail);
              else
                p_route_l1d_shared_class : assert (received_grant.opcode == coherence_pkg::GrantS);
    end
  always_ff @(posedge i_clk)
    if (!rst && l1d_g_valid && hart.ep_g_ready[ep] && !received_grant.error)
      p_route_grant_class :
      assert (foundation.allowed(ep_demand[ep].opcode, received_grant.opcode));
  always_ff @(posedge i_clk)
    if (!rst && hart.live[ep]) begin
      p_route_zero_class :
      assert (hart.f_ep_zero_q[ep] == (ep_demand[ep].opcode == coherence_pkg::GetMZero));
      p_route_identity : assert (ep_demand[ep].q == {2'b0, 2'b0, 4'(ep), 1'b0});
      if (ep == 0)
        p_route_zero_opcode :
        assert(ep_demand[ep].opcode==coherence_pkg::GetS || ep_demand[ep].opcode==
            coherence_pkg::LoadReserved ||
          ep_demand[ep].opcode==coherence_pkg::GetM || ep_demand[ep].opcode==
              coherence_pkg::GetMZero ||
          ep_demand[ep].opcode==coherence_pkg::Atomic || ep_demand[ep].opcode==
              coherence_pkg::StoreConditional);
      if (ep != 0) begin
        p_route_store_class :
        assert (hart.ep_store[ep] == coherence_pkg::is_getm(ep_demand[ep].opcode));
        p_route_nonzero_opcode :
        assert(ep_demand[ep].opcode==coherence_pkg::GetS || ep_demand[ep].opcode==
            coherence_pkg::GetM || ep_demand[ep].opcode==coherence_pkg::GetMZero);
      end
    end
end
always_ff @(posedge i_clk)
  if (!rst) begin
    p_route_dma_phase : assert (dma_phase_q <= DmaWaitU);
    if (dma_phase_q != DmaIdle)
      p_route_dma_packet :
      assert(dma_d_q.q==DmaKey && (dma_d_q.opcode==coherence_pkg::DMARead || dma_d_q.opcode==
          coherence_pkg::DMAWrite));
    if (dma_phase_q == DmaHoldC || dma_phase_q == DmaSendC || dma_phase_q == DmaWaitU)
      p_route_dma_completion_key : assert (dma_c_q.q == DmaKey);
    if (d_arbiter.selected_q && d_arbiter.selected_port_q == 1 && !fatal)
      p_route_darb_dma : assert (dma_d_valid && home_d == dma_d_q);
    if (hart.live[0])
      p_route_owner_meta :
      assert(ep_demand[0] == hart.acquisition_q && hart.acquisition_sc_q ==
          (hart.acquisition_q.opcode==coherence_pkg::StoreConditional));
    if (hart.phase_q == 3 && hart.operation_q == 6) p_sc_acquire_drain : assert (hart.live == 0);
    p_route_darb_mask :
    assert(d_arbiter.selected_port_q<2 && d_arbiter.next_q<2 && d_arbiter.selected_ports_q ==
        (d_arbiter.selected_q ? 2'd1<<d_arbiter.selected_port_q : 2'b0));
    if (c_arbiter.selected_q && c_arbiter.selected_port_q == 0) begin
      p_route_carb_sender : assert (linked_c_valid);
      p_route_carb_packet : assert (home_c == linked_c);
    end
    if (c_arbiter.selected_q && c_arbiter.selected_port_q == 1) begin
      p_route_carb_dma_owner : assert (dma_phase_q == DmaSendC);
      p_route_carb_dma_packet : assert (home_c == dma_c_q);
    end
    p_route_darb_later : assert (d_arbiter.later_q == (2'b11 << d_arbiter.next_q));
    if (d_arbiter.selected_q && d_arbiter.selected_port_q == 0) begin
      p_route_darb_sender : assert (linked_d_valid);
      p_route_darb_packet : assert (home_d == linked_d);
    end
  end
for (genvar slot = 0; slot < 3; slot++) begin : gen_sc_home_owner
  coh_d_t request;
  assign request = foundation.home.completions.work[slot];
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.completions.live[slot]) begin
      p_route_home_class :
      assert((request.q.src==0 && request.q.port_class==0 && request.q.id<8 &&
          !request.q.epoch) || request.q==DmaKey);
      if (request.q.src == 0) begin
        p_route_home_owner : assert (hart.live[request.q.id]);
        p_route_home_packet :
        assert(ep_demand[request.q.id].q==request.q && ep_demand[request.q.id].opcode==
            request.opcode && ep_demand[request.q.id].addr==request.addr);
      end
    end
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_sc_service
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    wire successful = foundation.home.engine_opcode[engine]==coherence_pkg::StoreConditional &&
        !foundation.home.gen_engine[engine].service.error_q &&
        !foundation.home.gen_engine[engine].service.failed_q;
    wire complete = ((foundation.home.gen_engine[engine].service.phase_q==2 &&
        foundation.home.gen_engine[engine].service.probe_phase_q==0) ||
        (foundation.home.gen_engine[engine].service.phase_q>=3 &&
        foundation.home.gen_engine[engine].service.phase_q<=5)) &&
        !foundation.home.f_engine_done[engine];
    always_ff @(posedge i_clk)
      if (!rst && successful && complete)
        p_sc_engine_clean :
        assert(wa_inflight[wb] || !(hart.wb_live[wb] && hart.wb_addr[wb][31:5]==
            foundation.home.engine_addr[engine][31:5]));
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
      if (!rst && foundation.home.completions.result_valid_q[slot] && request.opcode==
          coherence_pkg::StoreConditional && !buffered.error && buffered.opcode==
          coherence_pkg::GrantM)
        p_sc_buffer_clean :
        assert(wa_inflight[wb] || !(hart.wb_live[wb] && hart.wb_addr[wb][31:5]==
            request.addr[31:5]));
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
    // An idle endpoint's old demand need not contain its fixed identity.
    // Ownership follows the endpoint key, including before its first request.
    assign home_owner[ep][slot] = foundation.home.completions.live[slot] &&
        request.q == {2'b0, 2'b0, 4'(ep), 1'b0} &&
        request.opcode == ep_demand[ep].opcode && request.addr == ep_demand[ep].addr;
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      p_route_owner_unique : assert ($onehot0(home_owner[ep]));
      if (|home_owner[ep]) p_route_owner_live : assert (hart.live[ep]);
      if (hart.f_ep_phase[ep][1]) p_route_sender_free : assert (home_owner[ep] == 0);
      if (|hart.f_ep_phase[ep][6:2])
        p_route_endpoint_home : assert ((|home_owner[ep]) || d_inflight[ep] || u_inflight[ep]);
      if (|hart.f_ep_phase[ep][6:5])
        p_route_completion_identity :
        assert(captured_completion.q==ep_demand[ep].q &&
          captured_completion.addr==ep_demand[ep].addr && captured_completion.tid==
              captured_grant[ep].tid);
      if (|hart.f_ep_phase[ep][6:3]) begin
        if (!captured_grant[ep].error)
          p_route_captured_class :
          assert (foundation.allowed(ep_demand[ep].opcode, captured_grant[ep].opcode));
        p_route_grant_identity :
        assert(captured_grant[ep].q==ep_demand[ep].q && captured_grant[ep].addr==
            ep_demand[ep].addr);
        p_route_grant_owner :
        assert(captured_grant[ep].tid<3 && (home_owner[ep][captured_grant[ep].tid] ||
            u_inflight[ep]));
        if (!captured_grant[ep].error && captured_grant[ep].opcode==coherence_pkg::GrantM &&
            (ep_demand[ep].opcode==coherence_pkg::Atomic || ep_demand[ep].opcode==
            coherence_pkg::StoreConditional))
          p_route_grant_observed :
          assert (foundation.serial_granted_q[captured_grant[ep].tid] || u_inflight[ep]);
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
      assert(hart.probe_q.tid<3 && home_owner[0][hart.probe_q.tid] && ep_demand[0].opcode==
          coherence_pkg::StoreConditional);
    if (hart.atomic_q && !hart.atomic_local_q && hart.atomic_sc_q && hart.sc_checked_q)
      p_route_checked_owner :
      assert(hart.sc_tid_q<3 && ((home_owner[0][hart.sc_tid_q] &&
          foundation.serial_checked_q[hart.sc_tid_q]) || u_inflight[0]));
    if (l1d_p_valid)
      p_route_probe_format : assert (hart.probe_in.addr[4:0] == 0 && hart.probe_in.epoch == 0);
    if (l1d_p_valid && hart.atomic_q && !hart.atomic_local_q && hart.atomic_granted_q)
      p_sc_atomic_probe : assert (hart.probe_in.addr != hart.acquisition_q.addr);
    if (l1d_p_valid && hart.probe_in.opcode==coherence_pkg::ProbeRead && hart.atomic_q &&
        !hart.atomic_local_q && hart.atomic_sc_q && hart.sc_checked_q && hart.probe_in.addr==
        hart.acquisition_q.addr)
      p_sc_checked_identity : assert (hart.probe_in.tid == hart.sc_tid_q);
  end
logic [1:0] engine_probe_owner, captured_fill_owner;
for (genvar fill = 0; fill < 2; fill++) begin : gen_route_captured_fill
  assign captured_fill_owner[fill]=foundation.home.fill_phase_q[fill]==1 &&
      foundation.home.recall_phase_q[fill]==1 && foundation.home.fill_probe[fill]==hart.probe_q;
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_route_probe
  assign engine_probe_owner[engine]=foundation.home.gen_engine[engine].service.phase_q==2 &&
      foundation.home.gen_engine[engine].service.probe_phase_q==2 &&
      foundation.home.gen_engine[engine].service.probe_q==hart.probe_q;
end
always_ff @(posedge i_clk)
  if (!rst) begin
    // A probe page filter answer (pf_reply_q) keeps its captured probe in probe_q.
    if (hart.probe_valid_q || hart.pf_reply_q)
      p_route_probe_owner : assert ((|engine_probe_owner) || (|captured_fill_owner));
    // R carries a held probe's reply or a probe page filter answer (pf_reply_q),
    // which holds no probe: a clean ProbeAck to a snapshot or read, whose first
    // cycle is the Lookup (1) of a probe (3) that skips the array (pf_fast_q).
    if (l1d_r_valid || hart.pf_reply_q || (hart.active && hart.pf_skip_q))
      p_route_reply_identity :
      assert(l1d_r_valid && (hart.probe_valid_q != hart.pf_reply_q) &&
          reply.tid==hart.probe_q.tid && reply.addr==hart.probe_q.addr &&
          (!hart.pf_reply_q || (reply.opcode==coherence_pkg::ProbeAck &&
           reply.state==coherence_pkg::Invalid && !reply.data_valid && !reply.absorbed &&
           (hart.probe_q.opcode==coherence_pkg::ProbeSnapshot ||
            hart.probe_q.opcode==coherence_pkg::ProbeRead))) &&
          (!hart.pf_skip_q || (hart.pf_reply_q && hart.phase_q==1 && hart.operation_q==3)));
    if (l1d_r_valid) begin
      p_route_reply_opcode :
      assert((hart.probe_q.opcode==coherence_pkg::CheckSC && reply.opcode==
          coherence_pkg::CheckAck) || (hart.probe_q.opcode!=coherence_pkg::CheckSC &&
          (reply.opcode==coherence_pkg::ProbeAck || reply.opcode==coherence_pkg::ProbeData)));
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
    if (hart.phase_q == 4)
      p_route_freeze_operation :
      assert (hart.operation_q == 2 || hart.operation_q == 4 || hart.operation_q == 9);
    if (hart.store_twin_pending) p_sc_twin_pending_count : assert (hart.store_count != 0);
    if (hart.atomic_q && !hart.atomic_local_q && hart.atomic_granted_q)
      p_route_atomic_endpoint :
      assert((|hart.f_ep_phase[0][6:3]) &&
        (ep_demand[0].opcode==coherence_pkg::Atomic || ep_demand[0].opcode==
            coherence_pkg::StoreConditional) &&
        hart.acquisition_q.addr=={hart.atomic_addr_q[31:5],5'b0});
    // The probe page filter's Lookup cycle, with its answer on R, is no lookup.
    if (hart.active && hart.operation_q==3 && !(hart.pf_fast_q && hart.pf_reply_q &&
        !hart.probe_valid_q && hart.phase_q==1) &&
        (hart.phase_q==1 || hart.phase_q==2 || hart.phase_q==5 || hart.phase_q==7 ||
            hart.phase_q==8))
      p_route_probe_operation :
      assert(hart.probe_valid_q && !l1d_r_valid &&
        (hart.phase_q==8 || hart.probe_q.opcode!=coherence_pkg::CheckSC) &&
        hart.reply_q.tid==hart.probe_q.tid && hart.reply_q.addr==hart.probe_q.addr);
    if (hart.active && hart.operation_q==3 &&
        (hart.phase_q==5 || hart.phase_q==7 || hart.phase_q==8))
      p_route_probe_response :
      assert(hart.probe_q.opcode==coherence_pkg::CheckSC ?
        (hart.reply_q.opcode==coherence_pkg::CheckAck && !hart.reply_q.data_valid &&
            !hart.reply_q.absorbed) :
        (hart.reply_q.opcode==coherence_pkg::ProbeAck || hart.reply_q.opcode==
            coherence_pkg::ProbeData));
    if (hart.phase_q == 7 || hart.phase_q == 8)
      p_route_probe_phase : assert (hart.operation_q == 3);
  end
for (genvar engine = 0; engine < 2; engine++) begin : gen_sc_ack
  coh_wa_t ack_packet;
  assign ack_packet = foundation.home.gen_engine[engine].service.ack_q;
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    always_ff @(posedge i_clk)
      if (!rst &&
          foundation.home.engine_opcode[engine]==coherence_pkg::StoreConditional &&
          foundation.home.gen_engine[engine].service.phase_q==2 &&
          foundation.home.gen_engine[engine].service.probe_phase_q==3 &&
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
    if (!rst && foundation.home.gen_engine[engine].service.phase_q == 2)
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
    if (hart.operation_q==2 && (hart.phase_q==1 || hart.phase_q==2 || hart.phase_q==4 ||
        hart.phase_q==5 || hart.phase_q==6))
      p_route_install_grant :
      assert(!hart.grant_q.error && hart.grant_q.opcode!=coherence_pkg::GrantFail &&
        hart.grant_q.q==captured_grant[hart.grant_ep_q].q &&
        hart.grant_q.tid==captured_grant[hart.grant_ep_q].tid &&
        hart.grant_q.addr==captured_grant[hart.grant_ep_q].addr &&
        hart.grant_q.opcode==captured_grant[hart.grant_ep_q].opcode &&
        hart.grant_q.error==captured_grant[hart.grant_ep_q].error);
  end
`include "coherence_l1d_link_channels.svh"
`include "coherence_l1d_link_writeback.svh"

always_ff @(posedge i_clk)
  if (!rst) begin
    p_route_run_active : assert (!foundation.home.run || hart.active);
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
      assert(foundation.home.completions.live[foundation.home.engine_tid[engine]] && packet.q==
          request.q && packet.opcode==request.opcode && packet.addr==request.addr);
end

always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q==3 && hart.operation_q==0 && hart.selected_kind_q==2)
    p_route_amo_acquire_address : assert (hart.atomic_addr_q == hart.lookup_addr_q);
always_ff @(posedge i_clk)
  if (!rst && hart.path_req_q)
    p_route_path_request :
    assert (hart.rd_valid_q[hart.path_id_q] && hart.rd_kind_q[hart.path_id_q] == 0);
for (genvar slot = 0; slot < 8; slot++) begin : gen_route_read_kind
  always_ff @(posedge i_clk) if (!rst) p_route_read_kind : assert (hart.rd_kind_q[slot] <= 2);
end
always_ff @(posedge i_clk)
  if (!rst && hart.probe_valid_q && hart.probe_q.opcode == coherence_pkg::CheckSC)
    p_route_check_observed : assert (foundation.serial_checked_q[hart.probe_q.tid]);

always_ff @(posedge i_clk)
  if (!rst && hart.fail_owner_q)
    p_route_failed_read_flag : assert (hart.fail_clear_q);

always_ff @(posedge i_clk)
  if (!rst && hart.active && hart.phase_q == 3 && hart.operation_q == 6)
    p_route_sc_acquire_address : assert (hart.atomic_addr_q == hart.lookup_addr_q);

always_ff @(posedge i_clk)
  if (!rst)
    p_route_array_count :
    assert(hart.array.count_q<=2 &&
          (hart.array.phase_q!=2 || hart.array.count_q==1) &&
          ((hart.array.phase_q!=3 && hart.array.phase_q!=5) || hart.array.count_q!=0));
// Home acknowledgements contain no error result. A put's fatal state therefore
// cannot be entered in this composition, including while the CPU is stopping.
coh_wa_t route_ack;
assign route_ack = l1d_wa;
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
`include "coherence_l1d_link_helpers.svh"

// Only the joint stage needs these two induction hypotheses.
`ifdef GRANT_LINE_RECORDS_PROOF
`ifndef GRANT_LINE_OWNED_PROOF
// The home selects a ready result buffer or accepts a result directly
// into both registers. In either case the buffer holds the grant opcode
// until transfer, including during a fatal stop.
if (LINK_STAGES == 1) begin : gen_sc_selected
  coh_g_t buffered;
  assign buffered = foundation.home.completions.buffer_q[
      foundation.home.completions.grant_buffer_q];
  always_ff @(posedge i_clk)
    if (!rst && foundation.home.completions.grant_selected_q)
      p_sc_selected_opcode : assert (foundation.home.completions.grant_q.opcode == buffered.opcode);
end

// A retiring write can start the prepared read without passing through
// Lookup. Its store conflict check uses the slot while the array takes
// the saved address. The slot must still hold that sector.
if (LINK_STAGES == 1) begin : gen_read_handoff
  always_ff @(posedge i_clk)
    if (!rst && hart.active && hart.overlap_read)
      p_route_read_slot_sector :
      assert (hart.rd_valid_q[hart.prepared_slot_q] &&
              hart.prepared_read_addr_q[31:5] == hart.rd_addr_q[hart.prepared_slot_q][31:5]);
end
`endif
`endif
