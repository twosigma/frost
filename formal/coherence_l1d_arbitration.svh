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

// A packet is built exclusively from an accepted demand, completion or put.
// At the last legal opportunity, remember the *other* occupied slots. Only
// their handshake can finish a pair. No slot is reused before its handshake.
logic [3:0] g_second_q, u_second_q;
logic [1:0] wa_second_q;
logic g_pair_q, u_pair_q, wa_pair_q, at_burst_bound_q;
always_ff @(posedge i_clk) begin
  if (rst) begin
    g_second_q <= 0;
    u_second_q <= 0;
    wa_second_q <= 0;
    g_pair_q <= 0;
    u_pair_q <= 0;
    wa_pair_q <= 0;
    at_burst_bound_q <= 0;
  end else begin
    p_grant_ready : assert (!g_valid || g_ready);
    p_release_ready : assert (!u_valid || u_ready);
    p_ack_ready : assert (!wa_valid || wa_ready);
    if (g_valid && g_ready) begin
      if (g_second_q[g_pick]) g_pair_q <= 1;
      if (g_age_q[g_pick] == FairCycles - 1)
        g_second_q <= g_second_q | (grant_pending_q & ~(4'b0001 << g_pick));
    end
    if (u_valid && u_ready) begin
      if (u_second_q[u_pick]) u_pair_q <= 1;
      if (u_age_q[u_pick] == FairCycles - 1)
        u_second_q <= u_second_q | (release_pending_q & ~(4'b0001 << u_pick));
    end
    if (wa_valid && wa_ready) begin
      if (wa_second_q[wa_pick]) wa_pair_q <= 1;
      if (wa_age_q[wa_pick] == FairCycles - 1)
        wa_second_q <= wa_second_q | (ack_pending_q & ~(2'b01 << wa_pick));
    end
    if (cycle_q == 156) at_burst_bound_q <= 1;
    if (cycle_q == 158 && at_burst_bound_q) begin
      c_deadline_continuation : cover (1'b1);
      c_grant_pair : cover (g_pair_q);
      c_release_pair : cover (u_pair_q);
      c_ack_pair : cover (wa_pair_q);
    end
  end
end

`ifdef L1D_REPLY_INDUCTION
// A saved packet names an endpoint in the phase that accepts its reply.
// Keep the endpoint's own key live through each transition. No assumption
// about when any contender wins is needed for readiness.
for (genvar ep = 0; ep < 4; ep++) begin : gen_reply_owner
  coh_d_t sent_d, held_d;
  coh_c_t sent_c, held_c;
  assign sent_d = d_bits[ep];
  assign sent_c = c_bits[ep];
  assign held_d = saved_d_q[ep];
  assign held_c = saved_c_q[ep];
  wire idle = dut.gen_request[ep].request.idle_phase;
  wire wait_g = dut.gen_request[ep].request.wait_g_phase;
  wire wait_u = dut.gen_request[ep].request.wait_u_phase;
  wire granted = dut.gen_request[ep].request.grant_phase;
  wire writing = dut.gen_request[ep].request.done_phase;
  wire [5:0] held_tid = dut.gen_request[ep].request.grant_q.tid;
  always_ff @(posedge i_clk) begin
    if (!rst) begin
      p_reply_phase :
      assert ($onehot({idle, d_valid[ep], wait_g, granted, writing, c_valid[ep], wait_u}));
      if (!idle) p_reply_id : assert (sent_d.q == {4'd0, 4'(ep), 1'b0});
      if (grant_pending_q[ep])
        p_reply_d : assert (wait_g && held_d.q == sent_d.q && held_d.addr == sent_d.addr);
      if (c_valid[ep])
        p_reply_c :
        assert ({sent_c.q, sent_c.tid, sent_c.addr} == {sent_d.q, held_tid, sent_d.addr});
      if (release_pending_q[ep])
        p_reply_u :
        assert (wait_u && {held_c.q, held_c.tid, held_c.addr} == {sent_d.q, held_tid, sent_d.addr});
    end
  end
end
// No probe is offered in this burst. No ordinary W can be absorbed.
always_ff @(posedge i_clk)
  if (!rst)
    p_reply_no_probe :
    assert (!dut.probe_valid_q && !dut.probe_absorbed_q && dut.phase_q != 4'd7);  // ProbeAbsorb
for (genvar wb = 0; wb < 2; wb++) begin : gen_ack_owner
  coh_w_t saved, frozen;
  assign saved  = saved_w_q[wb];
  assign frozen = dut.gen_put[wb].put.frozen_q;
  wire [1:0] phase = dut.gen_put[wb].put.phase_q;
  always_ff @(posedge i_clk) begin
    if (!rst) begin
      // Keep the address tied even before W is accepted. Otherwise
      // the first pending acknowledgement can start with a stale key.
      p_reply_ordinary :
      assert (!dut.gen_put[wb].put.absorbed_q && dut.gen_put[wb].put.ack_addr_q == frozen.addr);
      if (phase == 2'd1)  // Present
        p_reply_slot : assert (!frozen.hart && frozen.put_id == 1'(wb));
      if (ack_pending_q[wb])  // Accepted until the reply transfers.
        p_reply_put :
        assert (phase == 2'd2 && !saved.hart && saved.put_id == 1'(wb) &&
            saved.epoch == frozen.epoch && saved.addr == frozen.addr);
    end
  end
end
`endif
