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

/*
 * axil_register_slice: full five-channel AXI4-Lite register slice.
 *
 * Places a two-entry skid buffer on each AXI4-Lite channel (AW, W, AR
 * forward; B, R reverse) so every VALID, payload, and READY output comes
 * directly from a register. There are zero combinational paths between
 * slave and master ports, and each channel sustains one beat per cycle
 * when the consumer is ready. Reset is synchronous active-high at the
 * flops only.
 */
module axil_register_slice #(
    parameter int unsigned ADDR_WIDTH = 14,
    parameter int unsigned DATA_WIDTH = 64
) (
    input logic i_clk,
    input logic i_rst,

    // Upstream AXI4-Lite slave port (from master).
    input  logic                    i_s_awvalid,
    output logic                    o_s_awready,
    input  logic [  ADDR_WIDTH-1:0] i_s_awaddr,
    input  logic [             2:0] i_s_awprot,
    input  logic                    i_s_wvalid,
    output logic                    o_s_wready,
    input  logic [  DATA_WIDTH-1:0] i_s_wdata,
    input  logic [DATA_WIDTH/8-1:0] i_s_wstrb,
    output logic                    o_s_bvalid,
    input  logic                    i_s_bready,
    output logic [             1:0] o_s_bresp,
    input  logic                    i_s_arvalid,
    output logic                    o_s_arready,
    input  logic [  ADDR_WIDTH-1:0] i_s_araddr,
    input  logic [             2:0] i_s_arprot,
    output logic                    o_s_rvalid,
    input  logic                    i_s_rready,
    output logic [  DATA_WIDTH-1:0] o_s_rdata,
    output logic [             1:0] o_s_rresp,

    // Downstream AXI4-Lite master port (toward slave).
    output logic                    o_m_awvalid,
    input  logic                    i_m_awready,
    output logic [  ADDR_WIDTH-1:0] o_m_awaddr,
    output logic [             2:0] o_m_awprot,
    output logic                    o_m_wvalid,
    input  logic                    i_m_wready,
    output logic [  DATA_WIDTH-1:0] o_m_wdata,
    output logic [DATA_WIDTH/8-1:0] o_m_wstrb,
    input  logic                    i_m_bvalid,
    output logic                    o_m_bready,
    input  logic [             1:0] i_m_bresp,
    output logic                    o_m_arvalid,
    input  logic                    i_m_arready,
    output logic [  ADDR_WIDTH-1:0] o_m_araddr,
    output logic [             2:0] o_m_arprot,
    input  logic                    i_m_rvalid,
    output logic                    o_m_rready,
    input  logic [  DATA_WIDTH-1:0] i_m_rdata,
    input  logic [             1:0] i_m_rresp
);
  localparam int unsigned AxPayBits = ADDR_WIDTH + 3;
  localparam int unsigned WPayBits  = DATA_WIDTH + (DATA_WIDTH / 8);
  localparam int unsigned RPayBits  = DATA_WIDTH + 2;

  // AW channel (slave to master).
  axi_channel_register #(
      .WIDTH(AxPayBits)
  ) u_aw (
      .i_clk,
      .i_rst,
      .i_valid  (i_s_awvalid),
      .o_ready  (o_s_awready),
      .i_payload({i_s_awaddr, i_s_awprot}),
      .o_valid  (o_m_awvalid),
      .i_ready  (i_m_awready),
      .o_payload({o_m_awaddr, o_m_awprot})
  );

  // W channel (slave to master).
  axi_channel_register #(
      .WIDTH(WPayBits)
  ) u_w (
      .i_clk,
      .i_rst,
      .i_valid  (i_s_wvalid),
      .o_ready  (o_s_wready),
      .i_payload({i_s_wdata, i_s_wstrb}),
      .o_valid  (o_m_wvalid),
      .i_ready  (i_m_wready),
      .o_payload({o_m_wdata, o_m_wstrb})
  );

  // B channel (master to slave).
  axi_channel_register #(
      .WIDTH(2)
  ) u_b (
      .i_clk,
      .i_rst,
      .i_valid  (i_m_bvalid),
      .o_ready  (o_m_bready),
      .i_payload(i_m_bresp),
      .o_valid  (o_s_bvalid),
      .i_ready  (i_s_bready),
      .o_payload(o_s_bresp)
  );

  // AR channel (slave to master).
  axi_channel_register #(
      .WIDTH(AxPayBits)
  ) u_ar (
      .i_clk,
      .i_rst,
      .i_valid  (i_s_arvalid),
      .o_ready  (o_s_arready),
      .i_payload({i_s_araddr, i_s_arprot}),
      .o_valid  (o_m_arvalid),
      .i_ready  (i_m_arready),
      .o_payload({o_m_araddr, o_m_arprot})
  );

  // R channel (master to slave).
  axi_channel_register #(
      .WIDTH(RPayBits)
  ) u_r (
      .i_clk,
      .i_rst,
      .i_valid  (i_m_rvalid),
      .o_ready  (o_m_rready),
      .i_payload({i_m_rdata, i_m_rresp}),
      .o_valid  (o_s_rvalid),
      .i_ready  (i_s_rready),
      .o_payload({o_s_rdata, o_s_rresp})
  );

endmodule : axil_register_slice
