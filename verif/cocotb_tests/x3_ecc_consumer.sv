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

// Exercise the reader and its actual MMIO sink on the same sampling edge.
module x3_ecc_consumer (
    input logic i_clk,
    input logic i_wr_en,
    input logic [7:0] i_wr_offset,
    input logic [31:0] i_wr_data,
    input logic [7:0] i_rd_offset,
    output logic [63:0] o_rd_pair,
    output logic o_irq,
    input logic i_rst,
    input logic i_enable,
    input logic i_consumer_rst,  // synchronous reset sampled by memory_error_unit

    output logic        o_awvalid,
    input  logic        i_awready,
    output logic [31:0] o_awaddr,
    output logic        o_wvalid,
    input  logic        i_wready,
    output logic [31:0] o_wdata,
    output logic [ 3:0] o_wstrb,
    input  logic        i_bvalid,
    output logic        o_bready,
    input  logic [ 1:0] i_bresp,
    output logic        o_arvalid,
    input  logic        i_arready,
    output logic [31:0] o_araddr,
    input  logic        i_rvalid,
    output logic        o_rready,
    input  logic [31:0] i_rdata,
    input  logic [ 1:0] i_rresp,

    output logic        o_active,
    output logic        o_poll,
    output logic        o_ce_valid,
    output logic [ 7:0] o_ce_count,
    output logic        o_ce_addr_valid,
    output logic [63:0] o_ce_addr,
    output logic        o_ue_valid,
    output logic        o_ue_addr_valid,
    output logic [63:0] o_ue_addr
);
  x3_ecc_reader #(.POLL_CYCLES(4)) reader (.*);

  memory_error_unit sink (
      .i_rst(i_consumer_rst),
      .i_ecc_present(o_active),
      .i_ecc_poll(o_poll),
      .i_ce_valid(o_ce_valid),
      .i_ce_count(o_ce_count),
      .i_ce_addr_valid(o_ce_addr_valid),
      .i_ce_addr(o_ce_addr),
      .i_ue_valid(o_ue_valid),
      .i_ue_addr_valid(o_ue_addr_valid),
      .i_ue_addr(o_ue_addr),
      .i_rd_err_valid(1'b0),
      .i_rd_err_resp('0),
      .i_rd_err_id('0),
      .i_wr_err_valid(1'b0),
      .i_wr_err_resp('0),
      .i_wr_err_id('0),
      .*
  );
endmodule
