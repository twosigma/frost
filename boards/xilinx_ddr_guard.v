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

// AXI4 interlock between the DDR JTAG master and SmartConnect. Both use
// the loader clock. Only a granted image load can touch DDR data. Status
// reads and the two ECC counter/status clears do not access memory.
// Vivado imports this Verilog module as a block design module reference.
module xilinx_ddr_guard #(
    parameter integer DDR_BITS = 30
) (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 jtag_clk CLK" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME jtag_clk, ASSOCIATED_BUSIF S_AXI:M_AXI, ASSOCIATED_RESET jtag_aresetn" *)
    input wire jtag_clk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 jtag_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME jtag_aresetn, POLARITY ACTIVE_LOW" *)
    input wire jtag_aresetn,
    input wire load_enable,
    output wire load_busy,

    // verilog_format: off
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWID" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME S_AXI, PROTOCOL AXI4, ADDR_WIDTH 32, DATA_WIDTH 32, ID_WIDTH 1" *)
    input  wire        s_axi_awid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWADDR" *)
    input  wire [31:0] s_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWLEN" *)
    input  wire [7:0]  s_axi_awlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWSIZE" *)
    input  wire [2:0]  s_axi_awsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWBURST" *)
    input  wire [1:0]  s_axi_awburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWVALID" *)
    input  wire        s_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI AWREADY" *)
    output wire        s_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WDATA" *)
    input  wire [31:0] s_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WSTRB" *)
    input  wire [3:0]  s_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WLAST" *)
    input  wire        s_axi_wlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WVALID" *)
    input  wire        s_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI WREADY" *)
    output wire        s_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BID" *)
    output wire        s_axi_bid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BRESP" *)
    output wire [1:0]  s_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BVALID" *)
    output wire        s_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI BREADY" *)
    input  wire        s_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARID" *)
    input  wire        s_axi_arid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARADDR" *)
    input  wire [31:0] s_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARLEN" *)
    input  wire [7:0]  s_axi_arlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARSIZE" *)
    input  wire [2:0]  s_axi_arsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARBURST" *)
    input  wire [1:0]  s_axi_arburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARVALID" *)
    input  wire        s_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI ARREADY" *)
    output wire        s_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RID" *)
    output wire        s_axi_rid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RDATA" *)
    output wire [31:0] s_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RRESP" *)
    output wire [1:0]  s_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RLAST" *)
    output wire        s_axi_rlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RVALID" *)
    output wire        s_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 S_AXI RREADY" *)
    input  wire        s_axi_rready,

    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWADDR" *)
    (* X_INTERFACE_PARAMETER = "XIL_INTERFACENAME M_AXI, PROTOCOL AXI4, ADDR_WIDTH 32, DATA_WIDTH 32, ID_WIDTH 0" *)
    output wire [31:0] m_axi_awaddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWLEN" *)
    output wire [7:0]  m_axi_awlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWSIZE" *)
    output wire [2:0]  m_axi_awsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWBURST" *)
    output wire [1:0]  m_axi_awburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWVALID" *)
    output wire        m_axi_awvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI AWREADY" *)
    input  wire        m_axi_awready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WDATA" *)
    output wire [31:0] m_axi_wdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WSTRB" *)
    output wire [3:0]  m_axi_wstrb,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WLAST" *)
    output wire        m_axi_wlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WVALID" *)
    output wire        m_axi_wvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI WREADY" *)
    input  wire        m_axi_wready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BRESP" *)
    input  wire [1:0]  m_axi_bresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BVALID" *)
    input  wire        m_axi_bvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI BREADY" *)
    output wire        m_axi_bready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARADDR" *)
    output wire [31:0] m_axi_araddr,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARLEN" *)
    output wire [7:0]  m_axi_arlen,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARSIZE" *)
    output wire [2:0]  m_axi_arsize,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARBURST" *)
    output wire [1:0]  m_axi_arburst,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARVALID" *)
    output wire        m_axi_arvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI ARREADY" *)
    input  wire        m_axi_arready,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RDATA" *)
    input  wire [31:0] m_axi_rdata,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RRESP" *)
    input  wire [1:0]  m_axi_rresp,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RLAST" *)
    input  wire        m_axi_rlast,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RVALID" *)
    input  wire        m_axi_rvalid,
    (* X_INTERFACE_INFO = "xilinx.com:interface:aximm:1.0 M_AXI RREADY" *)
    output wire        m_axi_rready
    // verilog_format: on
);
  // Verilog-2001 unsigned 32-bit limits (Vivado BD module reference).
  // verilog_lint: waive explicit-parameter-storage-type
  localparam [31:0] DdrBytes  = 32'd1 << DDR_BITS;
  // verilog_lint: waive explicit-parameter-storage-type
  localparam [31:0] DataLimit = DdrBytes - (DdrBytes >> 7);

  // All window boundaries are page aligned. Check the whole INCR burst
  // before forwarding its address or any write data, including for LEN=255.
  function automatic permitted;
    input [31:0] addr;
    input [7:0] len;
    input [2:0] size;
    input [1:0] burst;
    input write_access;
    input held;
    reg [12:0] page_end;
    reg ecc;
    begin
      page_end = {1'b0, addr[11:0]} + {3'b0, len, 2'b0} + 13'd4;
      ecc = (addr >= DdrBytes) && (addr < DdrBytes + 32'h8000) &&
          (!write_access || (len == 0 && (addr == DdrBytes || addr == DdrBytes + 12)));
      permitted = (addr[1:0] == 0) && (size == 2) && (burst == 1) && (page_end <= 4096) &&
          ((held && addr < DataLimit) || ecc);
    end
  endfunction

  // One outstanding burst per direction. Latch authorization on the
  // address handshake. Closing admission cannot withdraw an AXI offer.
  reg write_active, write_pass, aw_pending, data_done, write_id;
  reg read_active, read_pass, ar_pending, read_id;
  reg [31:0] awaddr, araddr;
  reg [7:0] awlen, arlen, wleft, rleft;
  assign load_busy = (write_active && write_pass && awaddr < DataLimit) ||
                     (read_active && read_pass && araddr < DataLimit);

  assign s_axi_awready = !write_active;
  assign m_axi_awvalid = aw_pending;
  assign m_axi_awaddr = awaddr;
  assign m_axi_awlen = awlen;
  assign m_axi_awsize = 3'd2;
  assign m_axi_awburst = 2'b01;

  // W can arrive before AW. Leave it at the source until the address
  // decision, then drain a rejected burst locally and return one B.
  assign s_axi_wready = write_active && !data_done && (!write_pass || m_axi_wready);
  assign m_axi_wvalid = write_active && !data_done && write_pass && s_axi_wvalid;
  assign m_axi_wdata = s_axi_wdata;
  assign m_axi_wstrb = s_axi_wstrb;
  // Derive M_AXI WLAST from the accepted burst length so a malformed
  // master flag cannot stall downstream SmartConnect.
  wire unused_wlast = s_axi_wlast;
  assign m_axi_wlast = (wleft == 0);
  assign s_axi_bvalid = write_active && data_done && (!write_pass || m_axi_bvalid);
  assign s_axi_bid = write_id;
  assign s_axi_bresp = write_pass ? m_axi_bresp : 2'b11;
  assign m_axi_bready = write_active && data_done && write_pass && s_axi_bready;

  wire allow_write = permitted(
      s_axi_awaddr, s_axi_awlen, s_axi_awsize, s_axi_awburst, 1'b1, load_enable
  );
  always @(posedge jtag_clk) begin
    if (!jtag_aresetn) begin
      write_active <= 1'b0;
      aw_pending   <= 1'b0;
    end else begin
      if (s_axi_awvalid && s_axi_awready) begin
        write_active <= 1'b1;
        write_pass <= allow_write;
        aw_pending <= allow_write;
        data_done <= 1'b0;
        write_id <= s_axi_awid;
        awaddr <= s_axi_awaddr;
        awlen <= s_axi_awlen;
        wleft <= s_axi_awlen;
      end
      if (m_axi_awvalid && m_axi_awready) aw_pending <= 1'b0;
      if (s_axi_wvalid && s_axi_wready) begin
        wleft <= wleft - 1'b1;
        data_done <= (wleft == 0);
      end
      if (s_axi_bvalid && s_axi_bready) write_active <= 1'b0;
    end
  end

  assign s_axi_arready = !read_active;
  assign m_axi_arvalid = ar_pending;
  assign m_axi_araddr = araddr;
  assign m_axi_arlen = arlen;
  assign m_axi_arsize = 3'd2;
  assign m_axi_arburst = 2'b01;
  assign s_axi_rvalid = read_active && (!read_pass || m_axi_rvalid);
  assign s_axi_rid = read_id;
  assign s_axi_rdata = read_pass ? m_axi_rdata : 32'd0;
  assign s_axi_rresp = read_pass ? m_axi_rresp : 2'b11;
  assign s_axi_rlast = read_pass ? m_axi_rlast : (rleft == 0);
  assign m_axi_rready = read_active && read_pass && s_axi_rready;

  wire allow_read = permitted(
      s_axi_araddr, s_axi_arlen, s_axi_arsize, s_axi_arburst, 1'b0, load_enable
  );
  always @(posedge jtag_clk) begin
    if (!jtag_aresetn) begin
      read_active <= 1'b0;
      ar_pending  <= 1'b0;
    end else begin
      if (s_axi_arvalid && s_axi_arready) begin
        read_active <= 1'b1;
        read_pass <= allow_read;
        ar_pending <= allow_read;
        read_id <= s_axi_arid;
        araddr <= s_axi_araddr;
        arlen <= s_axi_arlen;
        rleft <= s_axi_arlen;
      end
      if (m_axi_arvalid && m_axi_arready) ar_pending <= 1'b0;
      if (s_axi_rvalid && s_axi_rready) begin
        rleft <= rleft - 1'b1;
        if (s_axi_rlast) read_active <= 1'b0;
      end
    end
  end
endmodule
