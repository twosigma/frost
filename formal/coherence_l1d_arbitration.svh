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
