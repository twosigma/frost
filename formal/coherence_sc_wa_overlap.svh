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

// Do not carry history across SC attempts. Match a particular outstanding
// writeback to the current SC, its acknowledgement, and its eventual grant.
// A DMA has to be accepted and remain live during the overlap.
coh_wa_t overlap_ack;
assign overlap_ack = home_wa;
wire overlap_sc = hart.live[0] && hart.acquisition_q.opcode == coherence_pkg::StoreConditional;
wire sc_waiting = hart.gen_request[0].request.wait_g_phase;
wire sc_put_block = home.array_response && home.decision_engine &&
    home.decision_opcode == coherence_pkg::StoreConditional && home.decision_blocked &&
    |home.put_blocks && home.decision_addr[AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
wire overlap_dma = dma_phase_q != DmaIdle && dma_phase_q != DmaDemand;
wire delayed_link = (mem_req_valid && !i_mem_req_ready) || dma_phase_q == DmaHoldC ||
    (dma_g_hit && !dma_g_ready) || (dma_u_hit && !dma_u_ready);
for (genvar slot = 0; slot < 2; slot++) begin : gen_overlap
  logic blocked_q, put_block_q, ordinary_q, absorbed_q;
  wire same = hart.wb_live[slot] &&
      hart.wb_addr[slot][AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
  wire acked = l1d_wa_valid && l1d_wa_ready && !overlap_ack.error &&
      overlap_ack.put_id == slot && same &&
      overlap_ack.addr[AddrWidth-1:5] == hart.acquisition_q.addr[AddrWidth-1:5];
  always_ff @(posedge i_clk) begin
    if (rst || !overlap_sc) begin
      blocked_q   <= 0;
      put_block_q <= 0;
      ordinary_q  <= 0;
      absorbed_q  <= 0;
    end else begin
      // An absorbed write need not enter the ordinary home put queue.
      // For an ordinary write also require an actual blocked home decision.
      // Clear the pre-ack history before the slot can be used again.
      if (!same || acked) begin
        blocked_q   <= 0;
        put_block_q <= 0;
      end else if (sc_waiting) begin
        if (overlap_dma && delayed_link && !sc_ep0_grantm) blocked_q <= 1;
        if (sc_put_block) put_block_q <= 1;
      end
      if (acked && blocked_q) begin
        ordinary_q <= !overlap_ack.absorbed && put_block_q;
        absorbed_q <= overlap_ack.absorbed;
      end
      c_overlap_ordinary : cover (sc_ep0_grantm && ordinary_q);
      c_overlap_absorbed : cover (sc_ep0_grantm && absorbed_q);
    end
  end
end
