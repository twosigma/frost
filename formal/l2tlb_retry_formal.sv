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

// Drive three fills into the last set of the production TLB. After one
// complete ASID scan, demand both preserved translations, then retry the
// evicted one. Count the actual walk handshakes and returned data. This
// directed witness supplies no premises to the independent induction.
module l2tlb_retry_formal (
    input logic i_clk
);
  import riscv_pkg::*;
  localparam int unsigned Sets = 512;
  localparam int unsigned Ready = 10 + 2 + Sets;
  localparam logic [Sv39VpnBits-1:0] Target = Sets - 1;
  localparam logic [Sv39VpnBits-1:0] Shared = 2 * Sets - 1;
  localparam logic [Sv39VpnBits-1:0] Other = 3 * Sets - 1;

  logic [9:0] tick = '0;
  logic good = 1'b1;
  logic [Sv39VpnBits-1:0] vpn, walker_vpn;
  logic [AsidBits-1:0] asid;
  logic request, ready, walk, returned, fill;
  tlb_flush_t flush;
  ptw_resp_t reply, response;

  always_comb begin
    flush = '0;
    flush.en = tick == 10;
    flush.use_asid = 1'b1;
    flush.asid = 1;
    request = tick == 1 || tick == 4 || tick == 7 ||
        tick == Ready || tick == Ready + 2 || tick == Ready + 4;
    fill = tick == 3 || tick == 6 || tick == 9;
    vpn = Target;
    asid = 1;
    if ((tick >= 4 && tick <= 6) || tick == Ready) begin
      vpn = Shared;
      if (tick == Ready) asid = 2;
    end
    if ((tick >= 7 && tick <= 9) || tick == Ready + 2) begin
      vpn  = Other;
      asid = 2;
    end
    reply = '0;
    reply.vpn = vpn;
    reply.ppn = PtePpnBits'(tick);
    reply.perm_g = tick == 6;
    reply.perm_r = 1'b1;
    reply.fault_kind = DFAULT_NONE;
  end

  l2tlb #(
      .SETS(Sets),
      .WAYS(4),
      .SP_ENTRIES(32)
  ) dut (
      .i_clk,
      .i_rst(tick == 0),
      .i_asid(asid),
      .i_flush(flush),
      .i_discard(flush.en),
      .i_req_valid(request),
      .o_req_ready(ready),
      .i_req_vpn(vpn),
      .i_spec_valid(1'b0),
      .i_spec_vpn('0),
      .o_resp_valid(returned),
      .o_resp(response),
      .o_ptw_req_valid(walk),
      .i_ptw_req_ready(1'b1),
      .o_ptw_req_vpn(walker_vpn),
      .i_ptw_resp_valid(fill),
      .i_ptw_resp(reply)
  );

  always @(posedge i_clk) begin
    tick <= tick + 1'b1;
    if (request && !ready) good <= 1'b0;
    if (tick > 10 && tick < Ready && ready) good <= 1'b0;
    if (tick == 2 || tick == 5 || tick == 8) begin
      if (!(walk && walker_vpn == vpn)) good <= 1'b0;
    end else if (tick > 0 && tick < Ready + 5 && walk) good <= 1'b0;
    if (fill && !returned) good <= 1'b0;
    if (tick == Ready + 2 &&
        !(returned && response.vpn == Shared && response.perm_g && response.ppn == 6))
      good <= 1'b0;
    if (tick == Ready + 4 &&
        !(returned && response.vpn == Other && !response.perm_g && response.ppn == 9))
      good <= 1'b0;
    c_retry : cover (tick == Ready + 5 && good && walk && walker_vpn == Target && !returned);
  end
endmodule
