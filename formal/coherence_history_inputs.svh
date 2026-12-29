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

// Constructive inputs for the history covers only. Grant and release
// messages come from accepted D and C transfers. A blocked demand waits
// for the acknowledgement of a real dirty eviction.
`ifdef GRANT_LINE_TRAIN
localparam bit Train = 1;
`else
localparam bit Train = 0;
`endif
`ifdef GRANT_LINE_PUT
localparam bit Put = 1;
`else
localparam bit Put = 0;
`endif
`ifdef GRANT_LINE_SC
localparam bit Sc = 1;
`else
localparam bit Sc = 0;
`endif
localparam bit Twin = !Train && !Put && !Sc;
localparam logic [ADDR_WIDTH-1:0] Base = ADDR_WIDTH'(32'h8000_0000);

logic [3:0] writes39;
logic [1:0] reads39;
logic [MISSES-1:0] grants39, releases39;
logic sent39, checked39, replied39, probed39;
logic saved39, pending39;
(* keep *)coh_wa_t ack_data39;
coh_w_t  put39;
assign put39 = o_w;
(* keep *) wire reset39 = !f_past_valid;
(* keep *) wire read_offer39 = active && ((Train && reads39 < 3) ||
    (Sc && reads39 == 0) || (Twin && twin_owed && reads39 == 0) ||
    (Put && (&wb_live) && reads39 == 0));
(* keep *) wire write39 = active && store_launch_ready_q &&
    ((Train && HOME_LINE_BYTES == 64 && reads39 == 3 && writes39 < 8) ||
     (Twin && writes39 == 0) || (Put && writes39 < 3));
(* keep *) wire [7:0] mask39 = {8{write39}};
(* keep *) wire is_zero39 = Twin && write39;
(* keep *) wire more39 = Train && write39 && writes39 != 7;
(* keep *) wire [2:0] id39 = {1'b0, reads39};
(* keep *) wire [ADDR_WIDTH-1:0] address39 = read_offer39 ?
    Base + (Train ? ADDR_WIDTH'(reads39) << 5 : Sc ? 0 : 32'h600) :
    Base + (Train ? 32'h400 + (ADDR_WIDTH'(writes39) << 3) : (ADDR_WIDTH'(writes39) << 6));
(* keep *) wire sc_offer39 = Sc && !sent39 && replied39 && !any_live && phase_q == Idle;
(* keep *) wire probe39 = !probed39 && ((Sc && grants39[0]) || (Twin && twin_owed));
(* keep *) wire ack39 = Put && pending39 && |blocked39;

wire [MISSES-1:0] grantable39 = grants39 & ~(Train ? ep_store : '0) &
    ~(Sc && !checked39 ? MISSES'(1) : '0);
(* keep *) wire g_valid39 = |grantable39;
(* keep *) wire u_valid39 = |releases39;
(* keep *) coh_g_t payload39;
(* keep *) coh_u_t release39;
(* keep *) coh_p_t probe_data39;
coh_d_t request39, f_zero_request39;
assign f_zero_request39 = o_d[0];
coh_c_t completion39;
always_comb begin
  request39 = '0;
  completion39 = '0;
  for (int ep = MISSES - 1; ep >= 0; ep--) begin
    if (grantable39[ep]) request39 = o_d[ep];
    if (releases39[ep]) completion39 = o_c[ep];
  end
  payload39 = '0;
  payload39.q = request39.q;
  payload39.addr = request39.addr;
  payload39.opcode = request39.opcode == coherence_pkg::GetS ? coherence_pkg::GrantS :
      Twin ? coherence_pkg::GrantMZero : coherence_pkg::GrantM;
  payload39.data = {4{64'h0123456789abcdef}};
  release39 = '0;
  release39.q = completion39.q;
  release39.addr = completion39.addr;
  release39.tid = completion39.tid;
  probe_data39 = '0;
  probe_data39.opcode = Sc ? coherence_pkg::CheckSC : coherence_pkg::ProbeRead;
  probe_data39.addr = Sc ? Base : Base + 32'h800;
  probe_data39.check_q = f_zero_request39.q;
  probe_data39.size = 3;
end

always_ff @(posedge i_clk) begin
  if (i_rst) begin
    writes39 <= 0;
    reads39 <= 0;
    grants39 <= 0;
    releases39 <= 0;
    sent39 <= 0;
    checked39 <= 0;
    replied39 <= 0;
    probed39 <= 0;
    saved39 <= 0;
    pending39 <= 0;
    ack_data39 <= '0;
  end else begin
    if (store_push) writes39 <= writes39 + 1'b1;
    if (i_read_valid) reads39 <= reads39 + 1'b1;
    if (i_sc_valid && o_sc_ready) sent39 <= 1;
    if (o_read_valid && i_read_ready) replied39 <= 1;
    if (i_p_valid && o_p_ready) probed39 <= 1;
    if (o_r_valid && i_r_ready) checked39 <= 1;
    if (o_w_valid && i_w_ready && !saved39) begin
      saved39 <= 1;
      pending39 <= 1;
      ack_data39 <= {put39.hart, put39.put_id, put39.epoch, put39.addr, 1'b0, 6'b0, 1'b0};
    end
    if (i_wa_valid && o_wa_ready) pending39 <= 0;
    for (int ep = 0; ep < MISSES; ep++) begin
      if (o_d_valid[ep] && i_d_ready[ep]) grants39[ep] <= 1;
      if (i_g_valid && ep_g_ready[ep]) grants39[ep] <= 0;
      if (o_c_valid[ep] && i_c_ready[ep]) releases39[ep] <= 1;
      if (i_u_valid && ep_u_ready[ep]) releases39[ep] <= 0;
    end
  end
end
