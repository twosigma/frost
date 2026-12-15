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

// Observe the complete board-facing bus before the behavioral endpoint
// discards AxSIZE, AxBURST and WLAST. The arbiter also carries partial writes.
module ddr_line_monitor #(
    parameter int unsigned LINE_BYTES = 64,
    parameter int unsigned ADDR_BITS = 32,
    parameter int unsigned ID_BITS = 5,
    parameter bit FULL_WRITES = 1'b1
) (
    input logic i_clk,
    input logic i_axi_rst,
    input logic o_axi_awvalid,
    input logic i_axi_awready,
    input logic [ID_BITS-1:0] o_axi_awid,
    input logic [ADDR_BITS-1:0] o_axi_awaddr,
    input logic [7:0] o_axi_awlen,
    input logic [2:0] o_axi_awsize,
    input logic [1:0] o_axi_awburst,
    input logic [3:0] o_axi_awcache,
    input logic o_axi_arvalid,
    input logic i_axi_arready,
    input logic [ID_BITS-1:0] o_axi_arid,
    input logic [ADDR_BITS-1:0] o_axi_araddr,
    input logic [7:0] o_axi_arlen,
    input logic [2:0] o_axi_arsize,
    input logic [1:0] o_axi_arburst,
    input logic [3:0] o_axi_arcache,
    input logic o_axi_wvalid,
    input logic i_axi_wready,
    input logic [LINE_BYTES*8-1:0] o_axi_wdata,
    input logic [LINE_BYTES-1:0] o_axi_wstrb,
    input logic o_axi_wlast
);
  localparam int unsigned OffsetBits  = $clog2(LINE_BYTES);
  localparam int unsigned AddressBits = ID_BITS + ADDR_BITS + 8 + 3 + 2 + 4;
  wire [AddressBits-1:0] aw = {
    o_axi_awid, o_axi_awaddr, o_axi_awlen, o_axi_awsize, o_axi_awburst, o_axi_awcache
  };
  wire [AddressBits-1:0] ar = {
    o_axi_arid, o_axi_araddr, o_axi_arlen, o_axi_arsize, o_axi_arburst, o_axi_arcache
  };
  wire [LINE_BYTES*9:0] w = {o_axi_wdata, o_axi_wstrb, o_axi_wlast};
  logic [AddressBits-1:0] aw_q, ar_q;
  logic [LINE_BYTES*9:0] w_q;
  logic aw_stall_q, ar_stall_q, w_stall_q;
  logic reset_seen_q = 1'b0;

  always_ff @(posedge i_clk) begin
    if (i_axi_rst) begin
      reset_seen_q <= 1'b1;
      aw_stall_q <= 1'b0;
      ar_stall_q <= 1'b0;
      w_stall_q <= 1'b0;
    end else if (reset_seen_q) begin
      if (aw_stall_q && (!o_axi_awvalid || aw !== aw_q))
        $error("DDR AW withdrawn or changed while stalled (old %h, new %h)", aw_q, aw);
      if (ar_stall_q && (!o_axi_arvalid || ar !== ar_q))
        $error("DDR AR withdrawn or changed while stalled (old %h, new %h)", ar_q, ar);
      if (w_stall_q && (!o_axi_wvalid || w !== w_q))
        $error("DDR W withdrawn or changed while stalled (old %h, new %h)", w_q, w);

      aw_stall_q <= o_axi_awvalid && !i_axi_awready;
      ar_stall_q <= o_axi_arvalid && !i_axi_arready;
      w_stall_q  <= o_axi_wvalid && !i_axi_wready;
      if (o_axi_awvalid) aw_q <= aw;
      if (o_axi_arvalid) ar_q <= ar;
      if (o_axi_wvalid) w_q <= w;

      if (o_axi_awvalid && (o_axi_awaddr[OffsetBits-1:0] != 0 || o_axi_awlen != 0 ||
          o_axi_awsize != 3'(OffsetBits) || o_axi_awburst != 2'b01))
        $error(
            "DDR AW expected aligned %0d-byte INCR: id %0d addr %h len %0d size %0d burst %0d",
            LINE_BYTES,
            o_axi_awid,
            o_axi_awaddr,
            o_axi_awlen,
            o_axi_awsize,
            o_axi_awburst
        );
      if (o_axi_arvalid && (o_axi_araddr[OffsetBits-1:0] != 0 || o_axi_arlen != 0 ||
          o_axi_arsize != 3'(OffsetBits) || o_axi_arburst != 2'b01))
        $error(
            "DDR AR expected aligned %0d-byte INCR: id %0d addr %h len %0d size %0d burst %0d",
            LINE_BYTES,
            o_axi_arid,
            o_axi_araddr,
            o_axi_arlen,
            o_axi_arsize,
            o_axi_arburst
        );
      if (o_axi_wvalid && !o_axi_wlast) $error("DDR W without WLAST");
      if (o_axi_wvalid && FULL_WRITES && !(&o_axi_wstrb))
        $error("DDR partial L2 writeback: WSTRB %h", o_axi_wstrb);
    end
  end
endmodule : ddr_line_monitor

`ifdef FROST_DDR_SOC
// soc_axi_slave's board port has no AxCACHE. It uses the fabric clock
// and fabric reset even when the CPU clock is asynchronous.
bind soc_top ddr_line_monitor #(
    .LINE_BYTES(L2_LINE_BYTES),
    .ADDR_BITS(riscv_pkg::DdrAxiAddrBits),
    .ID_BITS(DdrAxiIdBits)
) ddr_profile (
    .i_clk(i_clk),
    .i_axi_rst(soc_axi_rst),
    .o_axi_awvalid(axi_awvalid),
    .i_axi_awready(axi_awready),
    .o_axi_awid(axi_awid),
    .o_axi_awaddr(axi_awaddr),
    .o_axi_awlen(axi_awlen),
    .o_axi_awsize(axi_awsize),
    .o_axi_awburst(axi_awburst),
    .o_axi_awcache('0),
    .o_axi_arvalid(axi_arvalid),
    .i_axi_arready(axi_arready),
    .o_axi_arid(axi_arid),
    .o_axi_araddr(axi_araddr),
    .o_axi_arlen(axi_arlen),
    .o_axi_arsize(axi_arsize),
    .o_axi_arburst(axi_arburst),
    .o_axi_arcache('0),
    .o_axi_wvalid(axi_wvalid),
    .i_axi_wready(axi_wready),
    .o_axi_wdata(axi_wdata),
    .o_axi_wstrb(axi_wstrb),
    .o_axi_wlast(axi_wlast)
);
`else
// Cache and arbiter harnesses and the simulation-only RVFI platform.
bind line_port_axi_bridge ddr_line_monitor #(
    .LINE_BYTES(LINE_BYTES),
    .ADDR_BITS(AXI_ADDR_WIDTH),
`ifdef FROST_DDR_PARTIAL
    .FULL_WRITES(1'b0),
`endif
    .ID_BITS(AXI_ID_BITS)
) ddr_profile (.*);
`endif
