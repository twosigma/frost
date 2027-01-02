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

// The small instance retains the data proof's protocol assumptions.
// Apply the same handshake history to the unmodified production array.
`ifndef L2TLB_CANCEL_PROOF
module l2tlb_flow #(
    localparam int unsigned VpnBits = riscv_pkg::Sv39VpnBits
) (
    input logic i_clk,
    input logic i_rst,
    input logic [riscv_pkg::AsidBits-1:0] i_asid,
    input riscv_pkg::tlb_flush_t i_flush,
    input logic i_discard,
    input logic i_req_valid,
    input logic [VpnBits-1:0] i_req_vpn,
    input logic i_spec_valid,
    input logic [VpnBits-1:0] i_spec_vpn,
    input logic i_ptw_req_ready,
    input logic i_ptw_resp_valid,
    input riscv_pkg::ptw_resp_t i_ptw_resp,
    input riscv_pkg::ptw_rvy_t i_ptw_resp_rvy
);
  logic o_req_ready, o_resp_valid, o_ptw_req_valid;
  logic [VpnBits-1:0] o_ptw_req_vpn;
  riscv_pkg::ptw_resp_t o_resp;
  riscv_pkg::ptw_rvy_t o_resp_rvy;

  l2tlb #(
      .SETS(2),
      .WAYS(2),
      .SP_ENTRIES(2)
  ) dut (
      .*
  );
  l2tlb_walk_history history (.*);
`ifdef FROST_RVY
  // When built with RVY, check at the wrapper boundary that a walker
  // pass-through carries i_ptw_resp_rvy unchanged and a cached hit never
  // raises leaf_a0 (l2tlb's internal p_resp_data and p_rvy_resp check the
  // stored capability field bit-for-bit against the watched shadow).
  logic f_rvy_started = 1'b0;
  logic f_walk_pending_q = 1'b0;
  wire  f_walk_send = o_ptw_req_valid && i_ptw_req_ready;
  wire  f_walk_pass = f_walk_pending_q && i_ptw_resp_valid;
  always_ff @(posedge i_clk) begin
    f_rvy_started <= 1'b1;
    if (i_rst) begin
      f_walk_pending_q <= 1'b0;
    end else begin
      f_walk_pending_q <= !i_discard && (f_walk_send || (f_walk_pending_q && !i_ptw_resp_valid));
      if (f_rvy_started && o_resp_valid) begin
        if (f_walk_pass)
          p_flow_rvy_passthrough :
          assert (o_resp_rvy == i_ptw_resp_rvy);
          else p_flow_rvy_hit_clean : assert (!o_resp_rvy.leaf_a0);
      end
    end
  end
`endif
endmodule : l2tlb_flow
`endif

module l2tlb_walk_history (
    input logic i_clk,
    input logic i_rst,
    input logic i_discard,
    input riscv_pkg::tlb_flush_t i_flush,
    input logic i_ptw_req_ready,
    input logic i_ptw_resp_valid,
    input logic o_ptw_req_valid,
    input logic o_req_ready,
`ifdef L2TLB_CANCEL_PROOF
    input logic in_walk,
    input logic hit_resp_valid_q,
    input logic [2:0] hit_select_q,
`endif
    input logic o_resp_valid
);
  logic pending_q, cancelled_q, silent_q;
`ifdef L2TLB_CANCEL_PROOF
  // Only initial reset and the flush/discard relationship are needed.
  logic started = 0;
  always_comb begin
    if (!started) assume (i_rst);
    if (i_flush.en) assume (i_discard);
  end
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (started) p_hit_select_copies : assert (hit_select_q == {3{hit_resp_valid_q}});
    if (started && !i_rst) p_in_walk : assert (pending_q == in_walk);
  end
`endif

  // A response on the request edge cannot complete the new walk. A
  // flush command also discards work, but can start a multi-cycle scan.
  wire send = o_ptw_req_valid && i_ptw_req_ready;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pending_q <= 1'b0;
      cancelled_q <= 1'b0;
      silent_q <= 1'b0;
    end else begin
      pending_q <= !i_discard && (send || (pending_q && !i_ptw_resp_valid));
      cancelled_q <= pending_q && i_discard && !i_flush.en;
      // The walker suppresses both ready and valid on discard.
      silent_q <= pending_q && i_discard && !i_flush.en && !i_ptw_req_ready && !i_ptw_resp_valid;
      if (cancelled_q) p_discard_wait : assert (!o_resp_valid && (i_discard || o_req_ready));
      c_silent_discard : cover (silent_q && o_req_ready && !o_resp_valid && !i_ptw_resp_valid);
    end
  end
endmodule : l2tlb_walk_history

`ifdef L2TLB_CANCEL_PROOF
bind l2tlb l2tlb_walk_history history (
    .in_walk(state_q == S_WAIT),
    .*
);
`endif
