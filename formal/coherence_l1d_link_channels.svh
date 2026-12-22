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
if (LINK_STAGES == 0) begin : gen_route_wires
  assign d_inflight  = '0;
  assign c_inflight  = '0;
  assign g_inflight  = '0;
  assign u_inflight  = '0;
  assign wa_inflight = '0;
end else begin : gen_route_links
  localparam int Credits = 2 * LINK_STAGES + 1;
  `include "coherence_l1d_link_ring.svh"
  logic [7:0][LINK_STAGES-1:0] g_owner, u_owner;
  logic [1:0][LINK_STAGES-1:0] wa_owner;
  logic [1:0][2*LINK_STAGES:0] engine_probe_locations, fill_probe_locations;
  logic [Credits-1:0] d_buffer_live, c_buffer_live;
  coh_d_t d_pipe[LINK_STAGES], d_buffer[Credits], d_view, d_merged;
  coh_c_t c_pipe[LINK_STAGES], c_buffer[Credits], c_view, c_merged;
  coh_c_t private_completion[8];
  assign d_view   = linked_d;
  assign c_view   = linked_c;
  assign d_merged = merged_d;
  assign c_merged = merged_c;
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_request_pipe
    assign d_pipe[stage] = link_d.gen_credit.payload_q[stage*(AddrWidth+312)+:(AddrWidth+312)];
    assign c_pipe[stage] = link_c.gen_credit.payload_q[stage*(AddrWidth+18)+:(AddrWidth+18)];
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (link_d.gen_credit.valid_q[stage])
          p_route_d_pipe_header :
          assert(d_pipe[stage].q.src==0 &&
          d_pipe[stage].q.port_class==0 && d_pipe[stage].q.id<8 && !d_pipe[stage].q.epoch);
        if (link_c.gen_credit.valid_q[stage])
          p_route_c_pipe_header :
          assert(c_pipe[stage].q.src==0 &&
          c_pipe[stage].q.port_class==0 && c_pipe[stage].q.id<8 && !c_pipe[stage].q.epoch);
      end
  end
  // An occupied FIFO position is at an age below count from the head. Each
  // position and pipe stage carries the still-live private endpoint's packet.
  for (genvar index = 0; index < Credits; index++) begin : gen_request_buffer
    assign d_buffer[index] = link_d.gen_credit.buffer_q[index*(AddrWidth+312)+:(AddrWidth+312)];
    assign c_buffer[index] = link_c.gen_credit.buffer_q[index*(AddrWidth+18)+:(AddrWidth+18)];
    assign d_buffer_live[index] = ring_position_live(
        link_d.gen_credit.head_q, link_d.gen_credit.count_q, index
    );
    assign c_buffer_live[index] = ring_position_live(
        link_c.gen_credit.head_q, link_c.gen_credit.count_q, index
    );
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (d_buffer_live[index])
          p_route_d_buffer_header :
          assert(d_buffer[index].q.src==0 &&
          d_buffer[index].q.port_class==0 && d_buffer[index].q.id<8 && !d_buffer[index].q.epoch);
        if (c_buffer_live[index])
          p_route_c_buffer_header :
          assert(c_buffer[index].q.src==0 &&
          c_buffer[index].q.port_class==0 && c_buffer[index].q.id<8 && !c_buffer[index].q.epoch);
      end
  end
  always_ff @(posedge i_clk)
    if (!rst) begin
      if (link_d.gen_credit.reset_q)
        p_route_d_reset :
        assert(link_d.gen_credit.credits_q==0 &&
          link_d.gen_credit.valid_q==0 && link_d.gen_credit.return_q==0 &&
          link_d.gen_credit.count_q==0 && link_d.gen_credit.head_q==0 &&
          link_d.gen_credit.tail_q==0);
      if (link_c.gen_credit.reset_q)
        p_route_c_reset :
        assert(link_c.gen_credit.credits_q==0 &&
          link_c.gen_credit.valid_q==0 && link_c.gen_credit.return_q==0 &&
          link_c.gen_credit.count_q==0 && link_c.gen_credit.head_q==0 &&
          link_c.gen_credit.tail_q==0);
      p_route_d_ring :
      assert(link_d.gen_credit.head_q<Credits &&
        link_d.gen_credit.tail_q<Credits &&
        link_d.gen_credit.tail_q ==
        ring_tail(
          link_d.gen_credit.head_q, link_d.gen_credit.count_q
      ));
      p_route_c_ring :
      assert(link_c.gen_credit.head_q<Credits &&
        link_c.gen_credit.tail_q<Credits &&
        link_c.gen_credit.tail_q ==
        ring_tail(
          link_c.gen_credit.head_q, link_c.gen_credit.count_q
      ));
      // Private endpoints keep SendD/SendC even after fatal stop. A held
      // selection therefore keeps both its sender and its captured packet.
      if (l1d_demands.selected_q)
        p_route_local_d_owner :
        assert (l1d_d_valid[l1d_demands.selected_port_q] &&
          merged_d == l1d_d[l1d_demands.selected_port_q]);
      if (l1d_completions.selected_q)
        p_route_local_c_owner :
        assert (l1d_c_valid[l1d_completions.selected_port_q] &&
          merged_c == l1d_c[l1d_completions.selected_port_q]);
      if (merged_d_valid)
        p_route_merged_d :
        assert(d_merged.q.id<8 &&
          d_merged==ep_demand[d_merged.q.id] && hart.f_ep_phase[d_merged.q.id][1]);
      if (merged_c_valid)
        p_route_merged_c :
        assert(c_merged.q.id<8 &&
          c_merged==private_completion[c_merged.q.id] && hart.f_ep_phase[c_merged.q.id][5]);
      if (linked_d_valid)
        p_route_d_view :
        assert(d_view.q.id<8 && d_view==ep_demand[d_view.q.id] &&
          hart.f_ep_phase[d_view.q.id][2]);
      if (linked_c_valid)
        p_route_c_view :
        assert(c_view.q.id<8 &&
          c_view==private_completion[c_view.q.id] && hart.f_ep_phase[c_view.q.id][6]);
    end
  for (genvar ep = 0; ep < 8; ep++) begin : gen_endpoint
    logic [LINK_STAGES-1:0] d_owner, c_owner;
    logic [Credits-1:0] d_buffer_owner, c_buffer_owner;
    wire [31:0] d_occ = $countones(d_owner) + $countones(d_buffer_owner);
    wire [31:0] c_occ = $countones(c_owner) + $countones(c_buffer_owner);
    coh_c_t completion;
    assign completion = hart.gen_request[ep].request.completion_q;
    assign private_completion[ep] = completion;
    if (LINK_STAGES >= 2) begin : gen_completion_key
      always_ff @(posedge i_clk)
        if (!rst && (|hart.f_ep_phase[ep][6:5]))
          p_route_completion_key : assert (completion.q == {2'b0, 2'b0, 4'(ep), 1'b0});
    end
    assign d_inflight[ep] = d_occ != 0;
    assign c_inflight[ep] = c_occ != 0;
    assign g_inflight[ep] = |g_owner[ep];
    assign u_inflight[ep] = |u_owner[ep];
    for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_pipe
      coh_g_t grant_packet;
      coh_u_t release_packet;
      assign d_owner[stage] = link_d.gen_credit.valid_q[stage] && d_pipe[stage].q.id == 4'(ep);
      assign c_owner[stage] = link_c.gen_credit.valid_q[stage] && c_pipe[stage].q.id == 4'(ep);
      assign grant_packet = link_g.gen_always.payload_q[stage*(AddrWidth+275)+:(AddrWidth+275)];
      assign release_packet = link_u.gen_always.payload_q[stage*(AddrWidth+15)+:(AddrWidth+15)];
      assign g_owner[ep][stage] = link_g.gen_always.valid_q[stage] && grant_packet.q.id == 4'(ep);
      assign u_owner[ep][stage] = link_u.gen_always.valid_q[stage] && release_packet.q.id == 4'(ep);
      always_ff @(posedge i_clk)
        if (!rst) begin
          if (d_owner[stage]) p_route_d_pipe : assert (d_pipe[stage] == ep_demand[ep]);
          if (c_owner[stage]) p_route_c_pipe : assert (c_pipe[stage] == completion);
        end
    end
    for (genvar index = 0; index < Credits; index++) begin : gen_buffer
      assign d_buffer_owner[index] = d_buffer_live[index] && d_buffer[index].q.id == 4'(ep);
      assign c_buffer_owner[index] = c_buffer_live[index] && c_buffer[index].q.id == 4'(ep);
      always_ff @(posedge i_clk)
        if (!rst) begin
          if (d_buffer_owner[index]) p_route_d_buffer : assert (d_buffer[index] == ep_demand[ep]);
          if (c_buffer_owner[index]) p_route_c_buffer : assert (c_buffer[index] == completion);
        end
    end
    for (genvar slot = 0; slot < 3; slot++) begin : gen_home_completion
      always_ff @(posedge i_clk)
        if (!rst && home_owner[ep][slot]) begin
          if (foundation.home.completions.gen_endpoint[slot].endpoint.phase_q == 1)
            p_route_home_waiting :
            assert (hart.f_ep_phase[ep][2] && !g_inflight[ep] && !c_inflight[ep]);
          if (foundation.home.completions.gen_endpoint[slot].endpoint.phase_q >= 2)
            p_route_home_granted : assert (g_inflight[ep] || (|hart.f_ep_phase[ep][6:3]));
          if (foundation.home.completions.gen_endpoint[slot].endpoint.phase_q >= 3)
            p_route_home_completed :
            assert(hart.f_ep_phase[ep][6] && !c_inflight[ep] &&
              captured_grant[ep].tid==6'(slot));
        end
    end
    always_ff @(posedge i_clk)
      if (!rst) begin
        p_route_link_d_count : assert (d_occ <= 1);
        p_route_link_c_count : assert (c_occ <= 1);
        p_route_link_g_count : assert ($onehot0(g_owner[ep]));
        p_route_link_u_count : assert ($onehot0(u_owner[ep]));
        if (d_inflight[ep]) p_route_d_phase : assert (hart.f_ep_phase[ep][2]);
        if (c_inflight[ep]) p_route_c_phase : assert (hart.f_ep_phase[ep][6]);
        p_route_link_owner :
        assert ($countones(
            home_owner[ep]
        ) + d_occ + 32'(u_inflight[ep]) == 32'(|hart.f_ep_phase[ep][6:2]));
        if (u_inflight[ep]) p_route_u_phase : assert (hart.f_ep_phase[ep][6] && !c_inflight[ep]);
        if (c_inflight[ep]) p_route_c_home : assert (|home_owner[ep]);
      end
  end
  for (genvar wb = 0; wb < 2; wb++) begin : gen_wb
    assign wa_inflight[wb] = |wa_owner[wb];
    for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_ack
      coh_wa_t ack_packet;
      assign ack_packet = link_wa.gen_always.payload_q[stage*(AddrWidth+11)+:(AddrWidth+11)];
      assign wa_owner[wb][stage] = link_wa.gen_always.valid_q[stage] && ack_packet.put_id == 1'(wb);
      always_ff @(posedge i_clk)
        if (!rst && wa_owner[wb][stage])
          p_sc_wa_owner :
          assert(hart.wb_live[wb] && hart.wb_addr[wb]==ack_packet.addr && ack_packet.hart==0 &&
              ack_packet.epoch==0 && !ack_packet.error);
    end
    always_ff @(posedge i_clk) if (!rst) p_sc_wa_unique : assert ($onehot0(wa_owner[wb]));
  end
  // Each home probe has one location from its launch through its reply.
  // A reply cannot release its home owner while the probe is still in P.
  for (genvar owner = 0; owner < 2; owner++) begin : gen_probe_location
    // The hart holds a probe, or its probe page filter answer (pf_reply_q).
    assign engine_probe_locations[owner][2*LINK_STAGES] =
        (hart.probe_valid_q || hart.pf_reply_q) && engine_probe_owner[owner];
    assign fill_probe_locations[owner][2*LINK_STAGES] =
        (hart.probe_valid_q || hart.pf_reply_q) && captured_fill_owner[owner];
    always_ff @(posedge i_clk)
      if (!rst) begin
        p_route_engine_probe_unique : assert ($onehot0(engine_probe_locations[owner]));
        p_route_fill_probe_unique : assert ($onehot0(fill_probe_locations[owner]));
      end
  end
  for (genvar stage = 0; stage < LINK_STAGES; stage++) begin : gen_pipe
    coh_g_t grant_packet;
    coh_u_t release_packet;
    coh_p_t probe_packet;
    coh_r_t reply_packet;
    assign grant_packet   = link_g.gen_always.payload_q[stage*(AddrWidth+275)+:(AddrWidth+275)];
    assign release_packet = link_u.gen_always.payload_q[stage*(AddrWidth+15)+:(AddrWidth+15)];
    assign probe_packet   = link_p.gen_credit_one.payload_q[stage*(AddrWidth+30)+:(AddrWidth+30)];
    assign reply_packet   = link_r.gen_always.payload_q[stage*(AddrWidth+275)+:(AddrWidth+275)];
    logic [1:0] probe_owner, reply_owner, fill_probe_owner, fill_reply_owner;
    for (genvar engine = 0; engine < 2; engine++) begin : gen_engine
      assign probe_owner[engine]=foundation.home.gen_engine[engine].service.phase_q==2 &&
        foundation.home.gen_engine[engine].service.probe_phase_q==2 &&
        foundation.home.gen_engine[engine].service.probe_q==probe_packet;
      assign engine_probe_locations[engine][stage] =
          link_p.gen_credit_one.valid_q[stage] && probe_owner[engine];
      assign engine_probe_locations[engine][LINK_STAGES+stage] =
          link_r.gen_always.valid_q[stage] && reply_owner[engine];
      assign reply_owner[engine]=foundation.home.gen_engine[engine].service.phase_q==2 &&
        foundation.home.gen_engine[engine].service.probe_phase_q==2 &&
        foundation.home.gen_engine[engine].service.probe_q.tid==reply_packet.tid &&
        foundation.home.gen_engine[engine].service.probe_q.addr==reply_packet.addr &&
        ((foundation.home.gen_engine[engine].service.probe_q.opcode==coherence_pkg::CheckSC &&
            reply_packet.opcode==coherence_pkg::CheckAck && !reply_packet.absorbed &&
            !reply_packet.data_valid) ||
         (foundation.home.gen_engine[engine].service.probe_q.opcode!=coherence_pkg::CheckSC &&
             (reply_packet.opcode==coherence_pkg::ProbeAck || reply_packet.opcode==
             coherence_pkg::ProbeData)));
    end
    for (genvar fill = 0; fill < 2; fill++) begin : gen_fill
      coh_p_t fill_packet;
      assign fill_packet = foundation.home.fill_probe[fill];
      assign fill_probe_owner[fill]=foundation.home.fill_phase_q[fill]==1 &&
          foundation.home.recall_phase_q[fill]==1 && fill_packet==probe_packet;
      assign fill_probe_locations[fill][stage] =
          link_p.gen_credit_one.valid_q[stage] && fill_probe_owner[fill];
      assign fill_probe_locations[fill][LINK_STAGES+stage] =
          link_r.gen_always.valid_q[stage] && fill_reply_owner[fill];
      assign fill_reply_owner[fill]=foundation.home.fill_phase_q[fill]==1 &&
          foundation.home.recall_phase_q[fill]==1 &&
        reply_packet.tid==fill_packet.tid && reply_packet.addr==fill_packet.addr &&
        (reply_packet.opcode==coherence_pkg::ProbeAck || reply_packet.opcode==
            coherence_pkg::ProbeData);
    end
    wire later_u = stage == LINK_STAGES - 1 ? 1'b0 : |(u_owner[0] >> (stage + 1));
    always_ff @(posedge i_clk)
      if (!rst) begin
        if (link_g.gen_always.valid_q[stage]) begin
          p_route_g_opcode : assert (grant_packet.opcode <= coherence_pkg::GrantMZero);
          p_route_g_packet :
          assert(grant_packet.q.src==0 && grant_packet.q.port_class==0 && grant_packet.q.id<8 &&
              !grant_packet.q.epoch && grant_packet.tid<3);
          p_route_g_owner :
          assert(hart.f_ep_phase[grant_packet.q.id][2] &&
              home_owner[grant_packet.q.id][grant_packet.tid] && grant_packet.addr==
              ep_demand[grant_packet.q.id].addr);
          if (!grant_packet.error)
            p_route_g_class :
            assert (foundation.allowed(ep_demand[grant_packet.q.id].opcode, grant_packet.opcode));
          if (!grant_packet.error && grant_packet.opcode==coherence_pkg::GrantM &&
            (ep_demand[grant_packet.q.id].opcode==coherence_pkg::Atomic ||
             ep_demand[grant_packet.q.id].opcode==coherence_pkg::StoreConditional))
            p_route_g_observed : assert (foundation.serial_granted_q[grant_packet.tid]);
        end
        if (link_u.gen_always.valid_q[stage])
          p_route_u_packet :
          assert(release_packet.q.src==0 && release_packet.q.port_class==0 &&
              release_packet.q.id<8 && !release_packet.q.epoch &&
          release_packet.tid==captured_grant[release_packet.q.id].tid && release_packet.addr==
              ep_demand[release_packet.q.id].addr);
        if (link_p.gen_credit_one.valid_q[stage]) begin
          p_route_p_format : assert (probe_packet.addr[4:0] == 0 && probe_packet.epoch == 0);
          p_route_p_owner : assert ((|probe_owner) || (|fill_probe_owner));
          if (probe_packet.opcode == coherence_pkg::CheckSC)
            p_route_check_observed_pipe : assert (foundation.serial_checked_q[probe_packet.tid]);
          if (hart.atomic_q && !hart.atomic_local_q && hart.atomic_granted_q &&
              probe_packet.addr==hart.acquisition_q.addr)
            p_route_p_atomic_order : assert (later_u);
          if (probe_packet.opcode==coherence_pkg::ProbeRead && hart.atomic_q &&
              !hart.atomic_local_q && hart.atomic_sc_q && hart.sc_checked_q &&
              probe_packet.addr==hart.acquisition_q.addr && probe_packet.tid!=hart.sc_tid_q)
            p_route_p_checked_order : assert (later_u);
        end
        if (link_r.gen_always.valid_q[stage]) begin
          // Every live reply register retains the source's error and alignment fields.
          p_route_r_format : assert (!reply_packet.error && reply_packet.addr[4:0] == 0);
          p_route_r_header :
          assert (!reply_packet.hart && !reply_packet.epoch && !reply_packet.put_epoch);
          p_route_r_owner : assert ((|reply_owner) || (|fill_reply_owner));
        end
      end
    for (genvar wb = 0; wb < 2; wb++) begin : gen_sc
      // A read reply for an SC retains the frozen put it absorbed while it
      // travels to the home. The home cannot acknowledge that put earlier.
      for (genvar engine = 0; engine < 2; engine++) begin : gen_reply
        always_ff @(posedge i_clk)
          if (!rst && link_r.gen_always.valid_q[stage] && reply_owner[engine] &&
              foundation.home.engine_opcode[engine] == coherence_pkg::StoreConditional &&
              foundation.home.gen_engine[engine].service.probe_q.opcode ==
              coherence_pkg::ProbeRead && hart.wb_live[wb] &&
              hart.wb_addr[wb][31:5] == reply_packet.addr[31:5])
            p_sc_r_wb : assert (reply_packet.absorbed && reply_packet.put_id == 1'(wb));
      end
      always_ff @(posedge i_clk)
        if (!rst && link_g.gen_always.valid_q[stage] &&
          !grant_packet.error && grant_packet.opcode==coherence_pkg::GrantM &&
              grant_packet.q.id==0 &&
          hart.acquisition_q.opcode==coherence_pkg::StoreConditional && hart.wb_live[wb] &&
              hart.wb_addr[wb][31:5]==grant_packet.addr[31:5])
          p_sc_g_ack_order : assert (|(wa_owner[wb] >> (stage + 1)));
    end
  end
end

coh_p_t root_probe;
assign root_probe = home_p;
always_ff @(posedge i_clk)
  if (!rst && home_p_valid)
    p_route_home_probe_format : assert (root_probe.addr[4:0] == 0 && !root_probe.epoch);
