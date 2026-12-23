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

// Primary-input witness wrapper for coherence_sc_wa_overlap's cover task. It
// drives only the input ports of coherence_sc_wa_general_formal. It reads two of
// that harness's handshakes to pace the script and forces no internal net, so
// every witness is also a trace of the model that the bmc task proves.
//
// Four stores fill the target's L1D set, and a fifth evicts the target into a
// put slot. The SC follows. A DMA read of the target line is still open, and the
// home cannot accept a put of that line until the read completes. i_delay sets
// how long after the SC that is. If the home accepts the put before the SC's
// probe arrives, the put blocks the SC's decision until it is acknowledged.
// Otherwise the probe absorbs the put. A second DMA read follows and waits on
// stalled memory. Without that stall the task does not reach the ordinary
// goals. The solver chooses the delay, and its range has room on both sides of
// the race, so a small change in latency does not break the script.
module coherence_sc_wa_overlap_cover (
    input logic i_clk,
    input logic i_slot,
    input logic [2:0] i_delay
);
  logic chosen_q = 1'b0;
  logic slot_q;
  logic [2:0] delay_q;
  logic [2:0] stores_q = 3'd0;
  // Cycles since the SC was accepted, or zero before that. It saturates.
  logic [4:0] age_q = 5'd0;
  always_ff @(posedge i_clk) begin
    chosen_q <= 1'b1;
    if (!chosen_q) {slot_q, delay_q} <= {i_slot, i_delay};
    if (dut.ordinary_store_ok) stores_q <= stores_q + 3'd1;
    if ((dut.sc_fire || age_q != 5'd0) && age_q != 5'd31) age_q <= age_q + 5'd1;
  end
  wire sc_accepted = age_q != 5'd0;
  // Four zero lines own both sets. A scalar store to the fifth line evicts only
  // its lower sector, into put slot 0. A zero store evicts both sectors, and
  // the upper one takes put slot 1.
  wire filling = stores_q < 3'd4;
  wire [8:0] target = {3'b000, slot_q, 5'b00000};

  coherence_sc_wa_general_formal dut (
      .i_clk(i_clk),
      .i_cpu_addr({stores_q, 6'b000000}),
      .i_read_req(1'b0),
      .i_read_id(3'd0),
      .i_read_kind(2'd0),
      .i_read_size(3'd3),
      .i_read_ready(1'b1),
      .i_store_req(chosen_q && stores_q < 3'd5),
      .i_store_mask(8'hff),
      .i_write_zero_req(filling || slot_q),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_atomic_write_req(1'b1),
      .i_atomic_write_mask(8'hff),
      .i_atomic_protected_extra(1'b1),
      .i_sc_req(stores_q == 3'd5),
      .i_sc_addr(target),
      .i_sc_size(3'd3),
      .i_sc_commit_req(1'b1),
      .i_sc_result_ready(1'b1),
      .i_res_valid(1'b1),
      .i_res_addr(target),
      .i_res_size(3'd3),
      .i_maint_req(1'b0),
      .i_maint_line(1'b0),
      .i_maint_addr(9'h000),
      .i_cut_admit_ready(1'b1),
      .i_cut_admit_clean(1'b1),
      .i_cut_inval_done(1'b1),
      .i_dma_req(chosen_q),
      .i_dma_write(1'b0),
      .i_dma_sector(sc_accepted ? 4'he : target[8:5]),
      .i_dma_g_ready(1'b1),
      .i_dma_c_valid(age_q >= 5'd4 + {2'b00, delay_q}),
      .i_dma_u_ready(1'b1),
      .i_mem_req_ready(!sc_accepted),
      .i_mem_resp_go(1'b1),
      .i_mem_resp_rot(5'd0),
      .i_mem_resp_error(1'b0)
  );
endmodule
