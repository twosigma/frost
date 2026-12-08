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

// Complete 614 installations from the production seed, then insert a new
// row at the first sampled promotion and read its replacement bit back.
module coherence_array_reset_promote (
    input logic i_clk
);
  logic [12:0] cycle_q = 0;
  always_ff @(posedge i_clk) if (!(&cycle_q)) cycle_q <= cycle_q + 1'b1;
  wire prefix_request = cycle_q >= 13'd8 && cycle_q <= 13'd4912 && cycle_q[2:0] == 0;
  wire prefix_insert = cycle_q >= 13'd14 && cycle_q <= 13'd4918 && cycle_q[2:0] == 6;
  wire final_read = cycle_q == 13'd4934;
  (* anyconst *) logic [7:0] data_byte;
  coherence_array_equiv #(
      .CACHE_BYTES(256),
      .WAYS(4),
      .BIMODAL_INSERT(1'b1),
      .DATA_BYTE(0)
  ) dut (
      .i_clk(i_clk),
      .i_rst(cycle_q == 0),
      .i_req_valid(prefix_request || cycle_q == 13'd4920 || final_read),
      .i_req_addr(cycle_q >= 13'd4920 ? 32'h80000040 : 32'h80000000),
      .i_req_exclude('0),
      .i_req_visit(1'b0),
      .i_req_way('0),
      .i_req_skip_data_on_hit(!final_read),
      .i_req_no_bank(!final_read),
      .i_req_data_if_modified(1'b0),
      .i_req_data_if_hit(final_read),
      .i_req_data_if_victim_modified(1'b0),
      .i_req_no_touch(1'b1),
      .i_resp_ready(1'b1),
      .i_update_valid(prefix_insert || cycle_q == 13'd4926),
      .i_update_addr(cycle_q == 13'd4926 ? 32'h80000040 : 32'h80000000),
      .i_update_way(cycle_q == 13'd4926 ? 2'd1 : 2'd0),
      .i_update_state(2'b11),
      .i_update_insert(1'b1),
      .i_update_touch(1'b0),
      .i_update_mask(cycle_q == 13'd4926 ? 32'h1 : 32'h0),
      .i_update_data({248'd0, data_byte}),
      .i_hp_valid(1'b0),
      .i_hp_addr('0)
  );
endmodule
