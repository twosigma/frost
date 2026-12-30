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

// The BRAM loader against the SoC bus: the CPU's AXI master, soc_top with its
// low BRAM, and xilinx_bram_loader wired as in xilinx_frost_subsystem. The
// test issues the CPU's writes and withholds the DDR write channels' READY.
// Unused SoC outputs and optional inputs stay open.
/* verilator lint_off PINMISSING */
module bram_ownership_harness (
    input logic i_clk,
    input logic i_clk_div4,
    input logic i_rst_n,

    // Requests to the CPU's AXI master
    input  logic         i_req_valid,
    output logic         o_req_ready,
    input  logic         i_req_write,
    input  logic [ 31:0] i_req_addr,
    input  logic [  2:0] i_req_size,
    input  logic [511:0] i_req_wdata,
    input  logic [ 63:0] i_req_wstrb,
    input  logic [  5:0] i_req_id,
    output logic         o_resp_valid,
    output logic [  5:0] o_resp_id,
    output logic [511:0] o_resp_rdata,
    output logic         o_store_waiting,

    // DDR write channels
    output logic o_ddr_awvalid,
    input  logic i_ddr_awready,
    output logic o_ddr_wvalid,
    input  logic i_ddr_wready,
`ifdef FROST_RVY
    input  logic i_stall_b,
    output logic o_ddr_load_enable,
`endif

    // Both BRAM ports
    output logic        o_soc_rst,
    output logic        o_port_a_en,
    output logic [ 3:0] o_port_a_we,
    output logic [17:0] o_port_a_addr,
    output logic [ 7:0] o_port_b_we,
    output logic [31:0] o_port_b_addr
);
  logic programming_reset_n, image_load_reset_n;
  logic [31:0] port_a_wrdata;
`ifdef FROST_RVY
  logic cpu_axi_idle;
`endif
  xilinx_bram_loader loader (
      .i_clk,
      .i_clk_div4,
      .i_rst_n,
      .i_core_rst(o_soc_rst),
`ifdef FROST_RVY
      .i_ddr_write_waiting(!cpu_axi_idle || o_ddr_awvalid || o_ddr_wvalid),
      .i_ddr_load_busy(1'b0),
      .o_ddr_load_enable,
`else
      .i_ddr_write_waiting(o_ddr_awvalid || o_ddr_wvalid),
`endif
      .o_programming_rst_n(programming_reset_n),
      .o_image_load_rst_n(image_load_reset_n),
      .o_mem_en(o_port_a_en),
      .o_mem_we(o_port_a_we),
      .o_mem_addr(o_port_a_addr),
      .o_mem_wrdata(port_a_wrdata)
  );

  // As in frost.sv, an image load resets the CPU but not the DDR transport.
  logic [2:0] rst_q = '1, ddr_rst_q = '1;
  always_ff @(posedge i_clk) begin
    rst_q <= {rst_q[1:0], !(i_rst_n && image_load_reset_n && programming_reset_n)};
    ddr_rst_q <= {ddr_rst_q[1:0], !i_rst_n};
  end

  logic cpu_rst, cpu_axi_rst;
  logic awvalid, awready, wvalid, wready, wlast, bvalid, bready;
  logic arvalid, arready, rvalid, rready, rlast, awlock, arlock;
  logic [5:0] awid, bid, arid, rid;
  logic [31:0] awaddr, araddr;
  logic [7:0] awlen, arlen;
  logic [2:0] awsize, arsize, awprot, arprot;
  logic [1:0] awburst, arburst, bresp, rresp;
  logic [3:0] awcache, arcache;
  logic [511:0] wdata, rdata;
  logic [63:0] wstrb;
  cpu_axi_master #(
      .ADDR_WIDTH(32)
  ) master (
      .i_clk,
      .i_rst(cpu_rst),
      .i_axi_rst(cpu_axi_rst),
      .i_req_valid,
      .o_req_ready,
`ifdef FROST_RVY
      .o_idle(cpu_axi_idle),
`endif
      .i_req_drain(1'b0),
      .i_req_write,
      .i_req_addr,
      .i_req_size,
      .i_req_cache('0),
      .i_req_prot('0),
      .i_req_wdata,
      .i_req_wstrb,
      .i_req_id,
      .o_resp_valid,
      .i_resp_ready(1'b1),
      .o_resp_id,
      .o_resp_rdata,
      .o_axi_awvalid(awvalid),
      .i_axi_awready(awready),
      .o_axi_awid(awid),
      .o_axi_awaddr(awaddr),
      .o_axi_awlen(awlen),
      .o_axi_awsize(awsize),
      .o_axi_awburst(awburst),
      .o_axi_awlock(awlock),
      .o_axi_awcache(awcache),
      .o_axi_awprot(awprot),
      .o_axi_wvalid(wvalid),
      .i_axi_wready(wready),
      .o_axi_wdata(wdata),
      .o_axi_wstrb(wstrb),
      .o_axi_wlast(wlast),
      .i_axi_bvalid(bvalid),
      .o_axi_bready(bready),
      .i_axi_bid(bid),
      .i_axi_bresp(bresp),
      .i_axi_buser('0),
      .o_axi_arvalid(arvalid),
      .i_axi_arready(arready),
      .o_axi_arid(arid),
      .o_axi_araddr(araddr),
      .o_axi_arlen(arlen),
      .o_axi_arsize(arsize),
      .o_axi_arburst(arburst),
      .o_axi_arlock(arlock),
      .o_axi_arcache(arcache),
      .o_axi_arprot(arprot),
      .i_axi_rvalid(rvalid),
      .o_axi_rready(rready),
      .i_axi_rid(rid),
      .i_axi_rdata(rdata),
      .i_axi_rresp(rresp),
      .i_axi_rlast(rlast),
      .i_axi_ruser('0)
  );
  assign o_store_waiting = awvalid || wvalid;

  // Answer each accepted DDR write once.
  logic aw_done_q = 1'b0, w_done_q = 1'b0, ddr_bready;
  logic [4:0] ddr_awid, ddr_bid_q;
  logic ddr_bvalid;
`ifdef FROST_RVY
  assign ddr_bvalid = aw_done_q && w_done_q && !i_stall_b;
`else
  assign ddr_bvalid = aw_done_q && w_done_q;
`endif
  always_ff @(posedge i_clk) begin
    if (ddr_rst_q[2] || (ddr_bvalid && ddr_bready)) begin
      aw_done_q <= 1'b0;
      w_done_q  <= 1'b0;
    end else begin
      if (o_ddr_awvalid && i_ddr_awready) begin
        aw_done_q <= 1'b1;
        ddr_bid_q <= ddr_awid;
      end
      if (o_ddr_wvalid && i_ddr_wready) w_done_q <= 1'b1;
    end
  end

  soc_top #(
      .MEM_SIZE_BYTES(2 ** 18),
      .USE_BEHAVIORAL_DDR(0)
  ) soc (
      .i_clk,
      .i_clk_div4,
      .i_rst(rst_q[2]),
      .i_power_on_rst(ddr_rst_q[2]),
      .i_instr_mem_en(o_port_a_en),
      .i_instr_mem_we(o_port_a_we),
      .i_instr_mem_addr({14'd0, o_port_a_addr}),
      .i_instr_mem_wrdata(port_a_wrdata),
      .i_uart_tx_ready(1'b1),
      .i_uart_tx_empty(1'b1),
      .i_uart_rx_data('0),
      .i_uart_rx_break(1'b0),
      .i_uart_rx_valid(1'b0),
      .i_fifo0_rd_data('0),
      .i_fifo0_empty(1'b1),
      .i_fifo1_rd_data('0),
      .i_fifo1_empty(1'b1),
      .i_external_interrupt(1'b0),
      .i_ecc_present(1'b0),
      .i_ecc_poll(1'b0),
      .i_ecc_ce_valid(1'b0),
      .i_ecc_ce_count('0),
      .i_ecc_ce_addr_valid(1'b0),
      .i_ecc_ce_addr('0),
      .i_ecc_ue_valid(1'b0),
      .i_ecc_ue_addr_valid(1'b0),
      .i_ecc_ue_addr('0),
      .i_jtag_tck(1'b0),
      .i_jtag_tms(1'b1),
      .i_jtag_tdi(1'b0),
      .i_jtag_trst_n(1'b0),
      .i_dtm_bscan_tck(1'b0),
      .i_dtm_bscan_tdi(1'b0),
      .i_dtm_bscan_tlr(1'b1),
      .i_dtm_bscan_capture(1'b0),
      .i_dtm_bscan_shift(1'b0),
      .i_dtm_bscan_update(1'b0),
      .i_dtm_bscan_sel_dtmcs(1'b0),
      .i_dtm_bscan_sel_dmi(1'b0),
      .i_ddr_axi_rst(ddr_rst_q[2]),
      .o_ddr_axi_awvalid(o_ddr_awvalid),
      .i_ddr_axi_awready(i_ddr_awready),
      .o_ddr_axi_awid(ddr_awid),
      .o_ddr_axi_wvalid(o_ddr_wvalid),
      .i_ddr_axi_wready(i_ddr_wready),
      .i_ddr_axi_bvalid(ddr_bvalid),
      .o_ddr_axi_bready(ddr_bready),
      .i_ddr_axi_bid(ddr_bid_q),
      .i_ddr_axi_bresp('0),
      .i_ddr_axi_arready(1'b0),
      .i_ddr_axi_rvalid(1'b0),
      .i_ddr_axi_rid('0),
      .i_ddr_axi_rdata('0),
      .i_ddr_axi_rresp('0),
      .i_ddr_axi_rlast(1'b1),
      .i_nic_tx_clk(i_clk),
      .i_nic_rx_clk(i_clk),
      .i_nic_tx_clk_ok(1'b0),
      .i_nic_rx_clk_ok(1'b0),
      .i_nic_rx_raw_data('0),
      .i_nic_rx_raw_valid(1'b0),
      .i_nic_rx_signal_ok(1'b0),
      .i_nic_phy_status('0),
      .o_soc_rst,
      .o_cpu_rst(cpu_rst),
      .o_cpu_axi_rst(cpu_axi_rst),
      .i_dbg_data_we(1'b0),
      .i_dbg_data_wdata('0),
      .i_debug_mode(1'b0),
      .i_dbg_parked(1'b0),
      .i_dbg_cmd_err(1'b0),
      .i_dbg_go_taken(1'b0),
      .i_commit_valid(1'b0),
      .i_debug_irq_status('0),
      .i_debug_commit_pc('0),
      .i_debug_commit_2_pc('0),
      .i_debug_commit_valid('0),
      .i_coherent_req_ready(1'b0),
      .i_coherent_resp_valid(1'b0),
      .i_coherent_resp_id('0),
      .i_coherent_resp_rdata('0),
      .i_coherent_resp_error(1'b0),
      .i_axi_awvalid(awvalid),
      .o_axi_awready(awready),
      .i_axi_awid(awid),
      .i_axi_awaddr(awaddr),
      .i_axi_awlen(awlen),
      .i_axi_awsize(awsize),
      .i_axi_awburst(awburst),
      .i_axi_awlock(awlock),
      .i_axi_awcache(awcache),
      .i_axi_awprot(awprot),
      .i_axi_awqos('0),
      .i_axi_awregion('0),
      .i_axi_awuser('0),
      .i_axi_wvalid(wvalid),
      .o_axi_wready(wready),
      .i_axi_wdata(wdata),
      .i_axi_wstrb(wstrb),
      .i_axi_wlast(wlast),
      .i_axi_wuser('0),
      .o_axi_bvalid(bvalid),
      .i_axi_bready(bready),
      .o_axi_bid(bid),
      .o_axi_bresp(bresp),
      .i_axi_arvalid(arvalid),
      .o_axi_arready(arready),
      .i_axi_arid(arid),
      .i_axi_araddr(araddr),
      .i_axi_arlen(arlen),
      .i_axi_arsize(arsize),
      .i_axi_arburst(arburst),
      .i_axi_arlock(arlock),
      .i_axi_arcache(arcache),
      .i_axi_arprot(arprot),
      .i_axi_arqos('0),
      .i_axi_arregion('0),
      .i_axi_aruser('0),
      .o_axi_rvalid(rvalid),
      .i_axi_rready(rready),
      .o_axi_rid(rid),
      .o_axi_rdata(rdata),
      .o_axi_rresp(rresp),
      .o_axi_rlast(rlast)
  );
  assign o_port_b_we   = soc.data_memory_bram_byte_write_enable;
  assign o_port_b_addr = 32'(soc.data_memory_address);
endmodule : bram_ownership_harness
