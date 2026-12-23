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

// Model of the AXI BRAM controller generated for xilinx_bram_loader.
// It resets synchronously, so an accepted half or a write strobe outlives
// a reset that arrives while the clock is stopped.
/* verilator lint_off SYNCASYNCNET */
/* verilator lint_off UNUSEDSIGNAL */
module axi_bram_ctrl_0 (
    input  logic        s_axi_aclk,
    input  logic        s_axi_aresetn,
    input  logic [18:0] s_axi_awaddr,
    input  logic [ 2:0] s_axi_awprot,
    input  logic        s_axi_awvalid,
    output logic        s_axi_awready,
    input  logic [31:0] s_axi_wdata,
    input  logic [ 3:0] s_axi_wstrb,
    input  logic        s_axi_wvalid,
    output logic        s_axi_wready,
    output logic [ 1:0] s_axi_bresp,
    output logic        s_axi_bvalid,
    input  logic        s_axi_bready,
    input  logic [18:0] s_axi_araddr,
    input  logic [ 2:0] s_axi_arprot,
    input  logic        s_axi_arvalid,
    output logic        s_axi_arready,
    output logic [31:0] s_axi_rdata,
    output logic [ 1:0] s_axi_rresp,
    output logic        s_axi_rvalid,
    input  logic        s_axi_rready,
    output logic        bram_clk_a,
    output logic        bram_en_a,
    output logic [ 3:0] bram_we_a,
    output logic [18:0] bram_addr_a,
    output logic [31:0] bram_wrdata_a,
    input  logic [31:0] bram_rddata_a
);
  // Cocotb withholds READY on either channel.
  logic stall_aw = 1'b0, stall_w = 1'b0;
  logic aw_held = 1'b0, w_held = 1'b0, bvalid = 1'b0, strobe = 1'b0;
  logic [18:0] address = '0;
  logic [31:0] data = '0;
  logic [ 3:0] enables = '0;
  always_ff @(posedge s_axi_aclk) begin
    strobe <= 1'b0;
    if (!s_axi_aresetn) begin
      aw_held <= 1'b0;
      w_held  <= 1'b0;
      bvalid  <= 1'b0;
    end else begin
      if (s_axi_awvalid && s_axi_awready) begin
        aw_held <= 1'b1;
        address <= s_axi_awaddr;
      end
      if (s_axi_wvalid && s_axi_wready) begin
        w_held  <= 1'b1;
        data    <= s_axi_wdata;
        enables <= s_axi_wstrb;
      end
      if (bvalid) begin
        if (s_axi_bready) {bvalid, aw_held, w_held} <= '0;
      end else if (aw_held && w_held) begin
        strobe <= 1'b1;
        bvalid <= 1'b1;
      end
    end
  end
  assign s_axi_awready = !aw_held && !stall_aw;
  assign s_axi_wready  = !w_held && !stall_w;
  assign s_axi_bresp   = '0;
  assign s_axi_bvalid  = bvalid;
  assign s_axi_arready = 1'b0;
  assign s_axi_rdata   = '0;
  assign s_axi_rresp   = '0;
  assign s_axi_rvalid  = 1'b0;
  assign bram_clk_a    = s_axi_aclk;
  assign bram_en_a     = strobe;
  assign bram_we_a     = strobe ? enables : '0;
  assign bram_addr_a   = address;
  assign bram_wrdata_a = data;
endmodule
