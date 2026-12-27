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

// Miss on seventeen consecutive pages to displace page zero from the
// sixteen-entry DTLB while keeping its S1 copy. Retry that page and allow
// invalidation during the final refill. Reply only to accepted walks.
module dmmu_refill_formal (
    input logic i_clk,
    input logic invalidate
);
  import riscv_pkg::*;
  logic running = 1'b0;
  logic [4:0] issued = 0;
  logic [4:0] answered = 0;
  logic stall, walk;
  logic [Sv39VpnBits-1:0] walk_vpn;
  logic [Sv39VpnBits-1:0] vpn_q;
  // Delay acceptance of the first walk to exercise a held skid packet.
  logic first = 1'b1;
  logic response_q = 1'b0;
  ptw_resp_t reply;
  wire offer = running && !stall && issued < 18;
  wire cancel = invalidate && answered == 17;
  always_comb begin
    reply = '0;
    reply.vpn = vpn_q;
    reply.ppn = PtePpnBits'(32'h80000) + PtePpnBits'(vpn_q);
    reply.fault_kind = DFAULT_NONE;
    reply.perm_r = 1'b1;
  end
  always @(posedge i_clk) begin
    running <= 1'b1;
    if (offer) issued <= issued + 1'b1;
    if (running && walk) first <= 1'b0;
    response_q <= running && walk && !first && !cancel;
    vpn_q <= walk_vpn;
    if (response_q) answered <= answered + 1'b1;
  end
  dmmu dut (
      .i_clk,
      .i_rst_n(running),
      .i_active(1'b1),
      .i_sum(1'b0),
      .i_mxr(1'b0),
      .i_eff_priv_u(1'b0),
      .i_trap_misaligned(1'b1),
      .i_tlb_invalidate(cancel),
      .i_tlb_flush('0),
      .i_asid('0),
      .i_flush_all(1'b0),
      .i_flush_en(1'b0),
      .i_flush_tag('0),
      .i_head_tag('0),
      .i_iss_valid(offer),
      .i_iss_rob_tag(ReorderBufferTagWidth'(issued)),
      .i_iss_base(issued == 17 ? '0 : XLEN'(issued) << 12),
      .i_iss_offset('0),
      .i_iss_size(MEM_SIZE_DOUBLE),
      .i_iss_needs_sq(1'b0),
      .i_iss_store_perms(1'b0),
      .i_iss_is_sc(1'b0),
      .i_iss_is_cmo(1'b0),
      .i_iss_atomic(1'b0),
      .i_iss_store_data('0),
      .i_iss_amo_rs2('0),
      .o_stall(stall),
      .i_early_valid(1'b0),
      .i_early_va('0),
      .i_early2_valid(1'b0),
      .i_early2_va('0),
      .o_walk_req_valid(walk),
      .i_walk_req_ready(!first),
      .o_walk_vpn(walk_vpn),
      .i_walk_resp_valid(response_q),
      .i_walk_resp(reply)
  );
endmodule
