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

// Idle through the production LFSR prefix, then miss, insert without a touch,
// and read the inserted row. Both arrays start with their unmodified reset.
module coherence_array_reset_promote (
    input logic i_clk
);
  logic [9:0] cycle_q = 0;
  always_ff @(posedge i_clk) if (!(&cycle_q)) cycle_q <= cycle_q + 1'b1;
  (* anyconst *) logic [7:0] data_byte;
  coherence_array_equiv #(
      .CACHE_BYTES(256),
      .WAYS(4),
      .BIMODAL_INSERT(1'b1),
      .DATA_BYTE(0)
  ) dut (
      .i_clk(i_clk),
      .i_rst(cycle_q == 0),
      .i_req_valid(cycle_q == 600 || cycle_q == 620),
      .i_req_addr(32'h80000000),
      .i_req_exclude('0),
      .i_req_visit(1'b0),
      .i_req_way('0),
      .i_req_skip_data_on_hit(1'b0),
      .i_req_no_bank(1'b0),
      .i_req_data_if_modified(1'b0),
      .i_req_data_if_hit(1'b1),
      .i_req_data_if_victim_modified(1'b0),
      .i_req_no_touch(1'b1),
      .i_resp_ready(1'b1),
      .i_update_valid(cycle_q == 615),
      .i_update_addr(32'h80000000),
      .i_update_way(2'd0),
      .i_update_state(2'b11),
      .i_update_insert(1'b1),
      .i_update_touch(1'b0),
      .i_update_mask(32'h1),
      .i_update_data({248'd0, data_byte}),
      .i_hp_valid(1'b0),
      .i_hp_addr('0)
  );
endmodule
