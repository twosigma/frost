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

// The array and both endpoint types support at most 56 physical bits. Run
// the 64-bit read path in parallel with that controller. The extra byte
// travels through the same buffered allocation as the other 56 bits. Only
// bits 22:5 affect blocking, so the two paths must pick the same reader.
(* anyseq *) logic [7:0] wide_high;
wire [8*74-1:0] wide_payload, wide_stored;
wire [73:0] wide_write;
wire [ 7:0] wide_mask;
coherence_read_payload #(
    .WIDTH(74)
) wide_read_payload (
    .i_clk,
    .i_rst,
    .i_allocate(i_read_valid),
    .i_allocate_id(i_read_id),
    .i_payload({wide_high, i_address, i_read_kind, i_read_size, i_read_tag}),
    .o_payload(wide_payload),
    .o_stored_payload(wide_stored),
    .o_write_payload(wide_write),
    .o_write_mask(wide_mask)
);

wire [7:0][63:0] wide_addr, wide_stored_addr;
wire [3:0][63:0] wide_block;
wire [1:0][63:0] wide_wb;
for (genvar k = 0; k < 8; k++) begin : gen_wide_read
  assign wide_addr[k] = wide_payload[74*k+10+:64];
  assign wide_stored_addr[k] = wide_stored[74*k+10+:64];
end
for (genvar k = 0; k < 4; k++) begin : gen_wide_block
  assign wide_block[k] = {8'b0, o_block_addr[k]};
end
for (genvar k = 0; k < 2; k++) begin : gen_wide_wb
  assign wide_wb[k] = {8'b0, wb_addr[k]};
end
wire wide_found, wide_miss;
wire [ 2:0] wide_pick;
wire [63:0] wide_selected;
coherence_read_select #(
    .ADDR_WIDTH(64),
    .FORMAL_STANDALONE_ENV(1'b0)
) wide_read_select (
    .sample68,
    .i_clk,
    .i_valid(rd_valid_q),
    .i_ready(rd_ready_q),
    .i_miss(rd_miss_q),
    .i_kind(rd_kind_flat),
    .i_addr(wide_addr),
    .i_stored_addr(wide_stored_addr),
    .i_write_addr(wide_write[73:10]),
    .i_write_mask(wide_mask),
    .i_round_robin(rd_rr_q),
    .i_block_valid(o_block_valid),
    .i_block_addr(wide_block),
    .i_wb_live(wb_live),
    .i_wb_addr(wide_wb),
    .i_atomic_protected,
    .i_owned(rd_owned | path_select_owned),
    .i_waiting(rd_waiting),
    .i_miss_retry(rd_miss_retry),
    .o_found(wide_found),
    .o_load_miss(wide_miss),
    .o_index(wide_pick),
    .o_address(wide_selected)
);
always_ff @(posedge i_clk) begin
  if (f_past_valid && !i_rst) begin
    p_wide_select : assert ({wide_found, wide_miss} == {rd_candidate, rd_load_miss});
    if (rd_candidate)
      p_wide_reader : assert ({wide_pick, wide_selected[55:0]} == {rd_pick, rd_selected_addr});
  end
end
