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

// Address storage includes PMA, PBMT-alias and cache classification for each slot.
module coherent_lq_address_store #(
    parameter int unsigned ADDR_WIDTH = 3,
    parameter longint unsigned CACHED_BASE = riscv_pkg::DdrBase,
    parameter longint unsigned CACHED_SIZE_BYTES = riscv_pkg::DdrCapacityBytes,
    localparam int unsigned XLEN = riscv_pkg::XLEN,
    localparam int unsigned DEPTH = 1 << ADDR_WIDTH
) (
    input logic i_clk,
`ifndef SYNTHESIS
`ifndef FORMAL
    input logic i_sim_rst,
`endif
`endif
    input logic i_write_enable,
    input logic [ADDR_WIDTH-1:0] i_write_address,
    input logic [XLEN-1:0] i_write_data,
    input logic [ADDR_WIDTH-1:0] i_read_address,
    output logic [XLEN-1:0] o_read_data,
    output logic [4:0] o_read_class,
    output logic [4:0] o_write_class
`ifdef FORMAL
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
    ,
    output logic [DEPTH*(riscv_pkg::PhysAddrBits-5)-1:0] o_f_payload_sector_flat,
    output logic [DEPTH-1:0] o_f_payload_high_zero
`endif
`endif
);
  function automatic logic [4:0] classify(input logic [XLEN-1:0] addr);
    classify = {riscv_pkg::pma_pbmt_alias_ok(addr), riscv_pkg::pma_writethrough_ok(addr),
                riscv_pkg::pma_atomic_ok(addr), riscv_pkg::pma_data_ok(addr),
                (addr >= XLEN'(CACHED_BASE)) &&
                (addr < (XLEN'(CACHED_BASE) + XLEN'(CACHED_SIZE_BYTES)))};
  endfunction
  (* ram_style = "distributed" *) logic [XLEN+4:0] payload[DEPTH];
  initial for (int i = 0; i < DEPTH; i++) payload[i] = {classify('0), {XLEN{1'b0}}};
  assign o_write_class = classify(i_write_data);
  always_ff @(posedge i_clk)
    if (i_write_enable) payload[i_write_address] <= {o_write_class, i_write_data};
  assign {o_read_class, o_read_data} = payload[i_read_address];
`ifdef FORMAL
`ifdef COHERENT_LQ_REG_SECTOR_PROOF
  for (genvar fi = 0; fi < DEPTH; fi++) begin : gen_f_payload_addr
    assign o_f_payload_sector_flat[fi*(riscv_pkg::PhysAddrBits-5)+:(riscv_pkg::PhysAddrBits-5)] =
        payload[fi][riscv_pkg::PhysAddrBits-1:5];
    assign o_f_payload_high_zero[fi] = (payload[fi][XLEN-1:riscv_pkg::PhysAddrBits] == '0);
  end
`endif
`endif
`ifndef SYNTHESIS
`ifdef FORMAL
  wire sim_reset_seen_q = 1'b1;
`else
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_sim_rst) sim_reset_seen_q <= 1'b1;
`endif
  logic [XLEN-1:0] reference[DEPTH];
  initial for (int i = 0; i < DEPTH; i++) reference[i] = '0;
  always_ff @(posedge i_clk)
    if (i_write_enable) reference[i_write_address] <= i_write_data;
`ifdef FORMAL
  always_comb
`else
  always @(posedge i_clk)
`endif
  if (sim_reset_seen_q) begin
    assert (o_read_data == reference[i_read_address]);
    assert (o_read_class == classify(o_read_data));
    for (int i = 0; i < DEPTH; i++) begin
      assert (payload[i][XLEN-1:0] == reference[i]);
      assert (payload[i][XLEN+4:XLEN] == classify(payload[i][XLEN-1:0]));
    end
  end
`endif
endmodule
