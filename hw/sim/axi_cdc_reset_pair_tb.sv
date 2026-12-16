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

// Unit-test wiring for the crossing driven by a real paired reset.
module axi_cdc_reset_pair_tb #(
    parameter int unsigned ADDR_WIDTH = 64,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned ID_WIDTH = 4,
    parameter int unsigned USER_WIDTH = 1,
    parameter int unsigned DEPTH = 4
) (
    input logic i_src_clk,
    output logic o_src_rst,
    input logic i_dst_clk,
    output logic o_dst_rst,
    input logic i_arst,
    input logic i_src_awvalid,
    output logic o_src_awready,
    input logic [ID_WIDTH-1:0] i_src_awid,
    input logic [ADDR_WIDTH-1:0] i_src_awaddr,
    input logic [8-1:0] i_src_awlen,
    input logic [3-1:0] i_src_awsize,
    input logic [2-1:0] i_src_awburst,
    input logic i_src_awlock,
    input logic [4-1:0] i_src_awcache,
    input logic [3-1:0] i_src_awprot,
    input logic [4-1:0] i_src_awqos,
    input logic [4-1:0] i_src_awregion,
    input logic [USER_WIDTH-1:0] i_src_awuser,
    input logic i_src_wvalid,
    output logic o_src_wready,
    input logic [DATA_WIDTH-1:0] i_src_wdata,
    input logic [DATA_WIDTH/8-1:0] i_src_wstrb,
    input logic i_src_wlast,
    input logic [USER_WIDTH-1:0] i_src_wuser,
    output logic o_src_bvalid,
    input logic i_src_bready,
    output logic [ID_WIDTH-1:0] o_src_bid,
    output logic [2-1:0] o_src_bresp,
    output logic [USER_WIDTH-1:0] o_src_buser,
    input logic i_src_arvalid,
    output logic o_src_arready,
    input logic [ID_WIDTH-1:0] i_src_arid,
    input logic [ADDR_WIDTH-1:0] i_src_araddr,
    input logic [8-1:0] i_src_arlen,
    input logic [3-1:0] i_src_arsize,
    input logic [2-1:0] i_src_arburst,
    input logic i_src_arlock,
    input logic [4-1:0] i_src_arcache,
    input logic [3-1:0] i_src_arprot,
    input logic [4-1:0] i_src_arqos,
    input logic [4-1:0] i_src_arregion,
    input logic [USER_WIDTH-1:0] i_src_aruser,
    output logic o_src_rvalid,
    input logic i_src_rready,
    output logic [ID_WIDTH-1:0] o_src_rid,
    output logic [DATA_WIDTH-1:0] o_src_rdata,
    output logic [2-1:0] o_src_rresp,
    output logic o_src_rlast,
    output logic [USER_WIDTH-1:0] o_src_ruser,
    output logic o_dst_awvalid,
    input logic i_dst_awready,
    output logic [ID_WIDTH-1:0] o_dst_awid,
    output logic [ADDR_WIDTH-1:0] o_dst_awaddr,
    output logic [8-1:0] o_dst_awlen,
    output logic [3-1:0] o_dst_awsize,
    output logic [2-1:0] o_dst_awburst,
    output logic o_dst_awlock,
    output logic [4-1:0] o_dst_awcache,
    output logic [3-1:0] o_dst_awprot,
    output logic [4-1:0] o_dst_awqos,
    output logic [4-1:0] o_dst_awregion,
    output logic [USER_WIDTH-1:0] o_dst_awuser,
    output logic o_dst_wvalid,
    input logic i_dst_wready,
    output logic [DATA_WIDTH-1:0] o_dst_wdata,
    output logic [DATA_WIDTH/8-1:0] o_dst_wstrb,
    output logic o_dst_wlast,
    output logic [USER_WIDTH-1:0] o_dst_wuser,
    input logic i_dst_bvalid,
    output logic o_dst_bready,
    input logic [ID_WIDTH-1:0] i_dst_bid,
    input logic [2-1:0] i_dst_bresp,
    input logic [USER_WIDTH-1:0] i_dst_buser,
    output logic o_dst_arvalid,
    input logic i_dst_arready,
    output logic [ID_WIDTH-1:0] o_dst_arid,
    output logic [ADDR_WIDTH-1:0] o_dst_araddr,
    output logic [8-1:0] o_dst_arlen,
    output logic [3-1:0] o_dst_arsize,
    output logic [2-1:0] o_dst_arburst,
    output logic o_dst_arlock,
    output logic [4-1:0] o_dst_arcache,
    output logic [3-1:0] o_dst_arprot,
    output logic [4-1:0] o_dst_arqos,
    output logic [4-1:0] o_dst_arregion,
    output logic [USER_WIDTH-1:0] o_dst_aruser,
    input logic i_dst_rvalid,
    output logic o_dst_rready,
    input logic [ID_WIDTH-1:0] i_dst_rid,
    input logic [DATA_WIDTH-1:0] i_dst_rdata,
    input logic [2-1:0] i_dst_rresp,
    input logic i_dst_rlast,
    input logic [USER_WIDTH-1:0] i_dst_ruser
);
  cdc_reset_pair resets (
      .i_arst,
      .i_a_clk(i_src_clk),
      .i_b_clk(i_dst_clk),
      .o_a_rst(o_src_rst),
      .o_b_rst(o_dst_rst),
      .o_a_rst_next(),
      .o_b_rst_next()
  );

  axi_cdc #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .DATA_WIDTH(DATA_WIDTH),
      .ID_WIDTH(ID_WIDTH),
      .USER_WIDTH(USER_WIDTH),
      .DEPTH(DEPTH)
  ) crossing (
      .i_src_rst(o_src_rst),
      .i_dst_rst(o_dst_rst),
      .*
  );
endmodule
