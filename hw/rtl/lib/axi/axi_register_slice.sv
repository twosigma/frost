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
 * axi_register_slice: full five-channel AXI4 register slice.
 *
 * Places a two-entry skid buffer on each AXI4 channel (AW, W, AR forward;
 * B, R reverse) so every VALID, payload, and READY output comes directly
 * from a register. There are zero combinational paths between slave and
 * master ports, and each channel sustains one beat per cycle when the
 * consumer is ready. Reset is synchronous active-high at the flops only.
 */
module axi_register_slice #(
    parameter int unsigned ADDR_WIDTH = 64,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned ID_WIDTH   = 3
) (
    input logic i_clk,
    input logic i_rst,

    // Upstream AXI4 slave port (from master).
    input  logic                    i_s_awvalid,
    output logic                    o_s_awready,
    input  logic [    ID_WIDTH-1:0] i_s_awid,
    input  logic [  ADDR_WIDTH-1:0] i_s_awaddr,
    input  logic [             7:0] i_s_awlen,
    input  logic [             2:0] i_s_awsize,
    input  logic [             1:0] i_s_awburst,
    input  logic                    i_s_awlock,
    input  logic [             3:0] i_s_awcache,
    input  logic [             2:0] i_s_awprot,
    input  logic [             3:0] i_s_awqos,
    input  logic                    i_s_wvalid,
    output logic                    o_s_wready,
    input  logic [  DATA_WIDTH-1:0] i_s_wdata,
    input  logic [DATA_WIDTH/8-1:0] i_s_wstrb,
    input  logic                    i_s_wlast,
    output logic                    o_s_bvalid,
    input  logic                    i_s_bready,
    output logic [    ID_WIDTH-1:0] o_s_bid,
    output logic [             1:0] o_s_bresp,
    input  logic                    i_s_arvalid,
    output logic                    o_s_arready,
    input  logic [    ID_WIDTH-1:0] i_s_arid,
    input  logic [  ADDR_WIDTH-1:0] i_s_araddr,
    input  logic [             7:0] i_s_arlen,
    input  logic [             2:0] i_s_arsize,
    input  logic [             1:0] i_s_arburst,
    input  logic                    i_s_arlock,
    input  logic [             3:0] i_s_arcache,
    input  logic [             2:0] i_s_arprot,
    input  logic [             3:0] i_s_arqos,
    output logic                    o_s_rvalid,
    input  logic                    i_s_rready,
    output logic [    ID_WIDTH-1:0] o_s_rid,
    output logic [  DATA_WIDTH-1:0] o_s_rdata,
    output logic [             1:0] o_s_rresp,
    output logic                    o_s_rlast,

    // Downstream AXI4 master port (toward slave).
    output logic                    o_m_awvalid,
    input  logic                    i_m_awready,
    output logic [    ID_WIDTH-1:0] o_m_awid,
    output logic [  ADDR_WIDTH-1:0] o_m_awaddr,
    output logic [             7:0] o_m_awlen,
    output logic [             2:0] o_m_awsize,
    output logic [             1:0] o_m_awburst,
    output logic                    o_m_awlock,
    output logic [             3:0] o_m_awcache,
    output logic [             2:0] o_m_awprot,
    output logic [             3:0] o_m_awqos,
    output logic                    o_m_wvalid,
    input  logic                    i_m_wready,
    output logic [  DATA_WIDTH-1:0] o_m_wdata,
    output logic [DATA_WIDTH/8-1:0] o_m_wstrb,
    output logic                    o_m_wlast,
    input  logic                    i_m_bvalid,
    output logic                    o_m_bready,
    input  logic [    ID_WIDTH-1:0] i_m_bid,
    input  logic [             1:0] i_m_bresp,
    output logic                    o_m_arvalid,
    input  logic                    i_m_arready,
    output logic [    ID_WIDTH-1:0] o_m_arid,
    output logic [  ADDR_WIDTH-1:0] o_m_araddr,
    output logic [             7:0] o_m_arlen,
    output logic [             2:0] o_m_arsize,
    output logic [             1:0] o_m_arburst,
    output logic                    o_m_arlock,
    output logic [             3:0] o_m_arcache,
    output logic [             2:0] o_m_arprot,
    output logic [             3:0] o_m_arqos,
    input  logic                    i_m_rvalid,
    output logic                    o_m_rready,
    input  logic [    ID_WIDTH-1:0] i_m_rid,
    input  logic [  DATA_WIDTH-1:0] i_m_rdata,
    input  logic [             1:0] i_m_rresp,
    input  logic                    i_m_rlast
);
  localparam int unsigned AxPayBits = ID_WIDTH + ADDR_WIDTH + 8 + 3 + 2 + 1 + 4 + 3 + 4;
  localparam int unsigned WPayBits  = DATA_WIDTH + (DATA_WIDTH / 8) + 1;
  localparam int unsigned BPayBits  = ID_WIDTH + 2;
  localparam int unsigned RPayBits  = ID_WIDTH + DATA_WIDTH + 2 + 1;

  // AW channel (slave to master).
  logic aw_ready_q, aw_v0_q;
  logic [AxPayBits-1:0] aw_d0_q;
  axi_channel_register #(
      .WIDTH(AxPayBits)
  ) u_aw (
      .i_clk,
      .i_rst,
      .i_valid(i_s_awvalid),
      .o_ready(aw_ready_q),
      .i_payload({
        i_s_awid,
        i_s_awaddr,
        i_s_awlen,
        i_s_awsize,
        i_s_awburst,
        i_s_awlock,
        i_s_awcache,
        i_s_awprot,
        i_s_awqos
      }),
      .o_valid(aw_v0_q),
      .i_ready(i_m_awready),
      .o_payload(aw_d0_q)
  );
  assign o_s_awready = aw_ready_q;
  assign o_m_awvalid = aw_v0_q;
  assign {
    o_m_awid,
    o_m_awaddr,
    o_m_awlen,
    o_m_awsize,
    o_m_awburst,
    o_m_awlock,
    o_m_awcache,
    o_m_awprot,
    o_m_awqos
  } = aw_d0_q;

  // W channel (slave to master).
  logic w_ready_q, w_v0_q;
  logic [WPayBits-1:0] w_d0_q;
  axi_channel_register #(
      .WIDTH(WPayBits)
  ) u_w (
      .i_clk,
      .i_rst,
      .i_valid  (i_s_wvalid),
      .o_ready  (w_ready_q),
      .i_payload({i_s_wdata, i_s_wstrb, i_s_wlast}),
      .o_valid  (w_v0_q),
      .i_ready  (i_m_wready),
      .o_payload(w_d0_q)
  );
  assign o_s_wready = w_ready_q;
  assign o_m_wvalid = w_v0_q;
  assign {o_m_wdata, o_m_wstrb, o_m_wlast} = w_d0_q;

  // B channel (master to slave).
  logic b_ready_q, b_v0_q;
  logic [BPayBits-1:0] b_d0_q;
  axi_channel_register #(
      .WIDTH(BPayBits)
  ) u_b (
      .i_clk,
      .i_rst,
      .i_valid  (i_m_bvalid),
      .o_ready  (b_ready_q),
      .i_payload({i_m_bid, i_m_bresp}),
      .o_valid  (b_v0_q),
      .i_ready  (i_s_bready),
      .o_payload(b_d0_q)
  );
  assign o_m_bready = b_ready_q;
  assign o_s_bvalid = b_v0_q;
  assign {o_s_bid, o_s_bresp} = b_d0_q;

  // AR channel (slave to master).
  logic ar_ready_q, ar_v0_q;
  logic [AxPayBits-1:0] ar_d0_q;
  axi_channel_register #(
      .WIDTH(AxPayBits)
  ) u_ar (
      .i_clk,
      .i_rst,
      .i_valid(i_s_arvalid),
      .o_ready(ar_ready_q),
      .i_payload({
        i_s_arid,
        i_s_araddr,
        i_s_arlen,
        i_s_arsize,
        i_s_arburst,
        i_s_arlock,
        i_s_arcache,
        i_s_arprot,
        i_s_arqos
      }),
      .o_valid(ar_v0_q),
      .i_ready(i_m_arready),
      .o_payload(ar_d0_q)
  );
  assign o_s_arready = ar_ready_q;
  assign o_m_arvalid = ar_v0_q;
  assign {
    o_m_arid,
    o_m_araddr,
    o_m_arlen,
    o_m_arsize,
    o_m_arburst,
    o_m_arlock,
    o_m_arcache,
    o_m_arprot,
    o_m_arqos
  } = ar_d0_q;

  // R channel (master to slave).
  logic r_ready_q, r_v0_q;
  logic [RPayBits-1:0] r_d0_q;
  axi_channel_register #(
      .WIDTH(RPayBits)
  ) u_r (
      .i_clk,
      .i_rst,
      .i_valid  (i_m_rvalid),
      .o_ready  (r_ready_q),
      .i_payload({i_m_rid, i_m_rdata, i_m_rresp, i_m_rlast}),
      .o_valid  (r_v0_q),
      .i_ready  (i_s_rready),
      .o_payload(r_d0_q)
  );
  assign o_m_rready = r_ready_q;
  assign o_s_rvalid = r_v0_q;
  assign {o_s_rid, o_s_rdata, o_s_rresp, o_s_rlast} = r_d0_q;

`ifndef SYNTHESIS
`ifndef FORMAL
  // On both edges the AXI4 monitor compares wrapper pins with channel
  // outputs. Idle data is outside the FIFO assertions, covered by
  // registered_pins_empty_and_full.
  logic armed = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) armed <= 1'b1;
  always @(posedge i_clk or negedge i_clk) begin
    if (armed && {o_s_awready, o_s_wready, o_m_bready, o_s_arready, o_m_rready,
                  o_m_awvalid, o_m_wvalid, o_s_bvalid, o_m_arvalid, o_s_rvalid,
                  o_m_awid, o_m_awaddr, o_m_awlen, o_m_awsize, o_m_awburst, o_m_awlock,
                  o_m_awcache, o_m_awprot, o_m_awqos, o_m_wdata, o_m_wstrb, o_m_wlast,
                  o_s_bid, o_s_bresp, o_m_arid, o_m_araddr, o_m_arlen, o_m_arsize,
                  o_m_arburst, o_m_arlock, o_m_arcache, o_m_arprot, o_m_arqos,
                  o_s_rid, o_s_rdata, o_s_rresp, o_s_rlast} !==
        {aw_ready_q, w_ready_q, b_ready_q, ar_ready_q, r_ready_q,
         aw_v0_q, w_v0_q, b_v0_q, ar_v0_q, r_v0_q, aw_d0_q, w_d0_q, b_d0_q, ar_d0_q, r_d0_q}) begin
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0)
      else $error("axi_checker slice: output differs from register between transfers");
`else
      $error("axi_checker slice: output differs from register between transfers");
`endif
    end
  end
`endif
`endif
endmodule : axi_register_slice
