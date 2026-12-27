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

// Model of the JTAG-to-AXI bridge generated for xilinx_bram_loader.
// It resets synchronously, so an offer outlives
// a reset that arrives while the clock is stopped.
/* verilator lint_off SYNCASYNCNET */
/* verilator lint_off UNUSEDSIGNAL */
module jtag_axi_0 (
    input  logic        aclk,
    input  logic        aresetn,
    output logic [31:0] m_axi_awaddr,
    output logic [ 2:0] m_axi_awprot,
    output logic        m_axi_awvalid,
    input  logic        m_axi_awready,
    output logic [31:0] m_axi_wdata,
    output logic [ 3:0] m_axi_wstrb,
    output logic        m_axi_wvalid,
    input  logic        m_axi_wready,
    input  logic [ 1:0] m_axi_bresp,
    input  logic        m_axi_bvalid,
    output logic        m_axi_bready,
    output logic [31:0] m_axi_araddr,
    output logic [ 2:0] m_axi_arprot,
    output logic        m_axi_arvalid,
    input  logic        m_axi_arready,
    input  logic [31:0] m_axi_rdata,
    input  logic [ 1:0] m_axi_rresp,
    input  logic        m_axi_rvalid,
    output logic        m_axi_rready
);
  // Cocotb holds send_aw or send_w for one clock to offer that channel, and
  // stall_b for as long as a write response has to wait. Reads use the same
  // one-clock offer convention, and stall_r holds the read response.
  logic send_aw = 1'b0, send_w = 1'b0, stall_b = 1'b0;
  logic send_ar = 1'b0, stall_r = 1'b0;
  logic [31:0] address = '0, data = '0;
  logic [3:0] strobes = '1;
  logic awvalid = 1'b0, wvalid = 1'b0, arvalid = 1'b0;
  logic [31:0] awaddr = '0, wdata = '0, araddr = '0;
  logic [3:0] wstrb = '1;
  int unsigned responses = 0;
  int unsigned read_responses = 0;
  always_ff @(posedge aclk) begin
    if (!aresetn) begin
      awvalid <= 1'b0;
      wvalid  <= 1'b0;
      arvalid <= 1'b0;
    end else begin
      if (m_axi_awready) awvalid <= 1'b0;
      if (m_axi_wready) wvalid <= 1'b0;
      if (m_axi_arready) arvalid <= 1'b0;
      if (send_aw) begin
        awvalid <= 1'b1;
        awaddr  <= address;
      end
      if (send_w) begin
        wvalid <= 1'b1;
        wdata  <= data;
        wstrb  <= strobes;
      end
      if (send_ar) begin
        arvalid <= 1'b1;
        araddr  <= address;
      end
      if (m_axi_bvalid && m_axi_bready) responses <= responses + 1;
      if (m_axi_rvalid && m_axi_rready) read_responses <= read_responses + 1;
    end
  end
  assign m_axi_awaddr  = awaddr;
  assign m_axi_awprot  = '0;
  assign m_axi_awvalid = awvalid;
  assign m_axi_wdata   = wdata;
  assign m_axi_wstrb   = wstrb;
  assign m_axi_wvalid  = wvalid;
  assign m_axi_bready  = !stall_b;
  assign m_axi_araddr  = araddr;
  assign m_axi_arprot  = '0;
  assign m_axi_arvalid = arvalid;
  assign m_axi_rready  = !stall_r;
endmodule
