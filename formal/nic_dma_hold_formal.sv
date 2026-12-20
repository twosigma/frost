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

// Look for an uninterrupted same-line conflict after both descriptor
// replies. The history is a cover predicate only. No input is driven.
module nic_dma_hold_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_stop,
    input logic stop_d,
    input logic i_dma_resp_valid,
    input logic [1:0] i_req_valid,
    input logic [1:0] o_req_ready,
    input logic [1:0] f_buf_valid,
    input logic f_buf_ambig,
    input logic [1:0] f_exact_conflict_q,
    input logic [1:0][6:0] f_exact_hold_cnt,
    input logic [1:0][3:0] f_eng_outstanding,
    input logic [1:0] pending,
    input logic [2:0] fv92_step
);
  wire live = !i_rst && !i_stop && !stop_d && !f_buf_ambig && fv92_step == 5;
  for (genvar e = 0; e < 2; e++) begin : gen_engine
    localparam int Peer = 1 - e;
    logic [63:0] held = '0;
    wire conflict = live && f_buf_valid[e] && !f_buf_valid[Peer] && f_exact_conflict_q[e];
    always @(posedge i_clk) begin
      held <= {held[62:0], conflict && !i_dma_resp_valid && i_req_valid == 0};
      c_peer_blocked :
      cover (&held && conflict && f_exact_hold_cnt[e] == 64 && i_req_valid[Peer] &&
             !o_req_ready[Peer] && f_eng_outstanding[Peer] < 6 && !pending[Peer]);
    end
  end
endmodule

bind nic_dma_front_formal nic_dma_hold_formal hold_checks (
    .pending(dut.err_pending_q),
    .*
);
