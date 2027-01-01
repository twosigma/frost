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

// DDR block-design boundary. The test drives the response ports and observes
// the request and reset pins of the same instance used by the board.
module ddr_subsys_wrapper (
    input  logic cpu_clk,
    jtag_clk,
    default_300mhz_clk0_clk_p,
    default_300mhz_clk0_clk_n,
    input  logic sys_reset,
    cpu_aresetn,
    jtag_aresetn,
`ifdef FROST_RVY
    input  logic load_enable,
    output logic load_busy,
`endif
    output logic mem_ok,
    output logic ui_reset,

    input logic S00_AXI_awvalid,
    output logic S00_AXI_awready,
    input logic [4:0] S00_AXI_awid,
    input logic [29:0] S00_AXI_awaddr,
    input logic [7:0] S00_AXI_awlen,
    input logic [2:0] S00_AXI_awsize,
    input logic [1:0] S00_AXI_awburst,
    input logic S00_AXI_wvalid,
    output logic S00_AXI_wready,
    input logic [511:0] S00_AXI_wdata,
    input logic [63:0] S00_AXI_wstrb,
    input logic S00_AXI_wlast,
    output logic S00_AXI_bvalid,
    input logic S00_AXI_bready,
    output logic [4:0] S00_AXI_bid,
    output logic [1:0] S00_AXI_bresp,
    input logic S00_AXI_arvalid,
    output logic S00_AXI_arready,
    input logic [4:0] S00_AXI_arid,
    input logic [29:0] S00_AXI_araddr,
    input logic [7:0] S00_AXI_arlen,
    input logic [2:0] S00_AXI_arsize,
    input logic [1:0] S00_AXI_arburst,
    output logic S00_AXI_rvalid,
    input logic S00_AXI_rready,
    output logic [4:0] S00_AXI_rid,
    output logic [511:0] S00_AXI_rdata,
    output logic [1:0] S00_AXI_rresp,
    output logic S00_AXI_rlast,

    input logic ECC_AXI_awvalid,
    output logic ECC_AXI_awready,
    input logic [31:0] ECC_AXI_awaddr,
    input logic [2:0] ECC_AXI_awprot,
    input logic ECC_AXI_wvalid,
    output logic ECC_AXI_wready,
    input logic [31:0] ECC_AXI_wdata,
    input logic [3:0] ECC_AXI_wstrb,
    output logic ECC_AXI_bvalid,
    input logic ECC_AXI_bready,
    output logic [1:0] ECC_AXI_bresp,
    input logic ECC_AXI_arvalid,
    output logic ECC_AXI_arready,
    input logic [31:0] ECC_AXI_araddr,
    input logic [2:0] ECC_AXI_arprot,
    output logic ECC_AXI_rvalid,
    input logic ECC_AXI_rready,
    output logic [31:0] ECC_AXI_rdata,
    output logic [1:0] ECC_AXI_rresp,

    output logic ddr4_sdram_c0_act_n,
    output logic [16:0] ddr4_sdram_c0_adr,
    output logic [1:0] ddr4_sdram_c0_ba,
    output logic ddr4_sdram_c0_bg,
    ddr4_sdram_c0_ck_c,
    ddr4_sdram_c0_ck_t,
    output logic ddr4_sdram_c0_cke,
    ddr4_sdram_c0_cs_n,
    ddr4_sdram_c0_odt,
    ddr4_sdram_c0_reset_n,
    inout wire [8:0] ddr4_sdram_c0_dm_n,
    ddr4_sdram_c0_dqs_c,
    ddr4_sdram_c0_dqs_t,
    inout wire [71:0] ddr4_sdram_c0_dq
);
  // Independent edge witnesses for the three SmartConnect clock inputs.
  // ui_clk is a free-running fixture clock, not a controller simulation.
  logic ui_clk;
  int unsigned cpu_edges = 0, jtag_edges = 0, ui_edges = 0;
  int unsigned cpu_low = 0, jtag_low = 0, ui_low = 0, loader_low = 0;
  int unsigned overlap = 0;
  always_ff @(posedge cpu_clk) begin
    cpu_edges <= cpu_edges + 1;
    if (!cpu_aresetn) cpu_low <= cpu_low + 1;
  end
  always_ff @(posedge jtag_clk) begin
    jtag_edges <= jtag_edges + 1;
    if (!cpu_aresetn) jtag_low <= jtag_low + 1;
    if (!jtag_aresetn) loader_low <= loader_low + 1;
    if (!cpu_aresetn && !jtag_aresetn) overlap <= overlap + 1;
  end
  always_ff @(posedge ui_clk) begin
    ui_edges <= ui_edges + 1;
    if (!cpu_aresetn) ui_low <= ui_low + 1;
  end

  jtag_write_model s01 (
      .clk(jtag_clk),
      .aresetn(jtag_aresetn)
  );
`ifdef FROST_RVY
  // The board's DDR guard reports a loader write until its response.
  assign load_busy = s01.busy;
`endif
endmodule
