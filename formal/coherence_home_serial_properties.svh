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

// Observe each accepted grant until the home hands over its release. Request
// identities are unrestricted, including every one of the eight L1D slots.
logic [2:0] serial_granted_q, serial_checked_q;
logic [2:0] serial_endpoint;
always_ff @(posedge i_clk) if (i_rst) serial_endpoint <= i_endpoint;
localparam logic [3:0] SerialService = 4'd2;
localparam logic [3:0] SerialRecall  = 4'd1;
for (genvar fill = 0; fill < 2; fill++) begin : gen_serial_fill
  always_ff @(posedge i_clk)
    if (!i_rst && home.fill_phase_q[fill] == SerialRecall)
      p_serial_recall_victim : assert (home.fill_victim_q[fill]);
end
for (genvar engine = 0; engine < 2; engine++) begin : gen_serial_engine
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      p_serial_engine_phase :
      assert (home.gen_engine[engine].service.phase_q <= 6 &&
          home.gen_engine[engine].service.probe_phase_q <= 3);
      if (!home.engine_idle[engine] && !home.f_engine_done[engine])
        p_serial_engine_unhanded : assert (!home.completions.handed_q[home.engine_tid[engine]]);
      if (home.gen_engine[engine].service.phase_q == SerialService) begin
        p_serial_probe_owner :
        assert (home.gen_engine[engine].service.probe_q.addr ==
          home.engine_addr[engine] && home.gen_engine[engine].service.probe_q.tid ==
          home.engine_tid[engine]);
        if (home.gen_engine[engine].service.probe_q.opcode == coherence_pkg::CheckSC)
          p_serial_check_class :
          assert (home.engine_opcode[engine] == coherence_pkg::StoreConditional);
      end
    end
end
for (genvar slot = 0; slot < 3; slot++) begin : gen_serial_slot
  coh_d_t request;
  coh_g_t buffered;
  assign request  = home.completions.work[slot];
  assign buffered = home.completions.buffer_q[home.completions.buffer_index_q[slot]];
  wire atomic_request = request.opcode == coherence_pkg::Atomic ||
      request.opcode == coherence_pkg::StoreConditional;
  for (genvar other = 0; other < 3; other++) begin : gen_order
    if (other != slot) begin : gen_distinct
      coh_d_t peer;
      assign peer = home.completions.work[other];
      always_ff @(posedge i_clk)
        if (!i_rst && home.completions.live[slot] && home.completions.live[other] &&
            request.q.src != 3 && peer.q.src != 3 &&
            !home.completions.handed_q[slot] && !home.completions.handed_q[other] &&
            (request.addr[31:5] == peer.addr[31:5] ||
             (request.addr[31:6] == peer.addr[31:6] &&
              (coherence_pkg::holds_line(
                request.opcode
            ) || coherence_pkg::holds_line(
                peer.opcode
            )))))
          p_serial_sector_order :
          assert (home.completions.predecessors_q[slot][other] ||
              home.completions.predecessors_q[other][slot]);
    end
  end
  for (genvar fill = 0; fill < 2; fill++) begin : gen_fill
    always_ff @(posedge i_clk)
      if (!i_rst && atomic_request && home.completions.pin_valid_q[slot] &&
          home.fill_phase_q[fill] == SerialRecall)
        p_serial_pin_recall : assert (request.addr[31:6] != home.fill_old_addr_q[fill][31:6]);
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      serial_granted_q[slot] <= 1'b0;
      serial_checked_q[slot] <= 1'b0;
    end else begin
      if (home.completions.live[slot])
        p_serial_request_legal :
        assert (coherence_pkg::legal_q(
            request.q
        ) && coherence_pkg::legal_opcode(
            request.q, request.opcode
        ) && request.q.src != 1 && request.q.epoch == 0 && request.addr[4:0] == 0);
      if (home.completions.pin_valid_q[slot])
        p_serial_pin_way : assert (int'(home.completions.way_q[slot]) < WAYS);
      if (home.completions.handed_q[slot])
        p_serial_handed_result :
        assert (home.completions.issued_q[slot] &&
            (!home.completions.buffer_owned_q[slot] || home.completions.result_valid_q[slot]));
      if (home.completions.result_valid_q[slot] && !buffered.error && atomic_request)
        p_serial_buffer_pin : assert (home.completions.pin_valid_q[slot]);
      if (home.o_g_valid && i_g_ready && grant_packet.tid == 6'(slot) &&
          !grant_packet.error && grant_packet.opcode == coherence_pkg::GrantM && atomic_request)
        serial_granted_q[slot] <= 1'b1;
      if (home.o_p_valid && i_p_ready && outgoing_probe.tid == 6'(slot) &&
          outgoing_probe.opcode == coherence_pkg::CheckSC)
        serial_checked_q[slot] <= 1'b1;
      if (home.completions.release_fire[slot]) begin
        serial_granted_q[slot] <= 1'b0;
        serial_checked_q[slot] <= 1'b0;
      end
      if (serial_granted_q[slot]) begin
        p_serial_granted_owner :
        assert (home.completions.live[slot] && atomic_request &&
            home.completions.pin_valid_q[slot] && !home.completions.buffer_owned_q[slot]);
        if (home.o_p_valid) p_serial_atomic_probe : assert (outgoing_probe.addr != request.addr);
      end
      if (serial_checked_q[slot]) begin
        p_serial_checked_owner :
        assert (home.completions.live[slot] &&
            request.opcode == coherence_pkg::StoreConditional &&
            home.completions.pin_valid_q[slot]);
        if (home.o_p_valid && outgoing_probe.opcode == coherence_pkg::ProbeRead &&
            outgoing_probe.addr == request.addr) begin
          p_serial_sc_identity : assert (outgoing_probe.tid == 6'(slot));
        end
      end
    end
  end
end
for (genvar endpoint = 0; endpoint < 8; endpoint++) begin : gen_serial_endpoint
  always_ff @(posedge i_clk)
    if (!i_rst && gen_serial_slot[0].request.q.id == 4'(endpoint)) begin
      c_serial_amo :
      cover (serial_granted_q[0] &&
          gen_serial_slot[0].request.opcode == coherence_pkg::Atomic &&
          home.completions.live[1] && home.completions.predecessors_q[1][0]);
      c_serial_sc :
      cover (serial_granted_q[0] &&
          gen_serial_slot[0].request.opcode == coherence_pkg::StoreConditional &&
          home.completions.live[1] && home.completions.predecessors_q[1][0]);
      c_serial_sc_read :
      cover (serial_checked_q[0] && home.o_p_valid && i_p_ready &&
          outgoing_probe.opcode == coherence_pkg::ProbeRead && outgoing_probe.tid == 0);
    end
end
