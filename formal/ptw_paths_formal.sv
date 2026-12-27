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

// Traverse four root regions and sixteen distinct level-1 regions. Reuse
// the high slots, replace both slot zeros, then invalidate both arrays.
// The walker gets one reply on the cycle after each accepted line read.
module ptw_paths_formal (
    input logic i_clk
);
  import riscv_pkg::*;
  logic reset = 1'b1;
  logic [4:0] completed = '0;
  logic dropped = 1'b0;
  logic [Sv39VpnBits-1:0] vpn;
  logic [8:0] root, middle;
  logic [4:0] region;
  logic [PhysAddrBits-1:0] addr;
  logic [255:0] line_q;
  logic [255:0] line;
  logic reply_valid = 1'b0;
  logic reading, returned, ready;
  ptw_resp_t result;
  wire discard = completed == 19 && !dropped;
  always_comb begin
    region = completed == 16 ? 15 : completed >= 17 ? 16 : completed;
    root = region < 4 ? 9'(region) : region == 16 ? 4 : 3;
    middle = 9'(region);
    vpn = {root, middle, 9'b0};
    // Build the same four words for each physical line on every visit.
    for (int word = 0; word < 4; word++) begin
      logic [63:0] slot, page;
      slot = 64'({addr[11:5], 2'(word)});
      page = 64'(addr) >> 12;
      if (page == 64'h80000) line[64*word+:64] = ((64'h80010 + slot) << 10) | 64'h1;
      else if (page < 64'h80080)
        line[64*word+:64] = ((64'h80080 + slot) << 10) | (slot[0] ? 64'h21 : 64'h1);
      else line[64*word+:64] = ((64'h80300 + page - 64'h80080) << 10) | 64'h43;
    end
  end

  ptw #(
      .PWC_L1_ENTRIES  (16),
      .PWC_ROOT_ENTRIES(4)
  ) dut (
      .i_clk,
      .i_rst(reset),
      .i_root_ppn(PtePpnBits'(32'h80000)),
      .i_pbmte(1'b0),
      .i_req_valid(!reset && !discard && completed < 20),
      .o_req_ready(ready),
      .i_req_vpn(vpn),
      .i_discard(discard),
      .o_busy(),
      .o_resp_valid(returned),
      .o_resp(result),
      .o_line_req_valid(reading),
      .i_line_req_ready(1'b1),
      .o_line_req_addr(addr),
      .o_line_req_id(),
      .i_line_resp_valid(reply_valid),
      .i_line_resp_error(1'b0),
      .i_line_resp_id('0),
      .i_line_resp_rdata(line_q)
  );
  logic good = 1'b1;
  always_ff @(posedge i_clk) begin
    reset <= 1'b0;
    reply_valid <= !reset && reading;
    line_q <= line;
    if (discard) dropped <= 1'b1;
    if (!reset && returned) begin
      completed <= completed + 1'b1;
      if (result.fault_kind != DFAULT_NONE || result.vpn != vpn ||
          result.ppn != PtePpnBits'(32'h80300) + PtePpnBits'(region) ||
          result.perm_g != region[0])
        good <= 1'b0;
    end
    c_rewalk : cover (completed == 20 && good && dropped && ready);
  end
endmodule
