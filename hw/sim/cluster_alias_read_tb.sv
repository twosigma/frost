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

`include "coherence_types.svh"

// Exercise the cluster's read channels through the production SoC slave.
// The bench supplies DDR data and answers the local port using BRAM data
// or a coherent ingress read. No writes are expected in this test.
module cluster_alias_read_tb (
    input logic i_clk,
    input logic i_rst,
    input logic i_data_req_valid,
    output logic o_data_req_ready,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_data_req_addr,
    output logic o_data_resp_valid,
    output logic o_data_resp_ok,
    output logic [511:0] o_data_resp_data,
    input logic i_fetch_req_valid,
    output logic o_fetch_req_ready,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_fetch_req_addr,
    input logic i_fetch_req_id,
    output logic o_fetch_resp_valid,
    output logic o_fetch_resp_id,
    output logic [255:0] o_fetch_resp_data,
    output logic o_fetch_resp_error,
    input logic i_coherent_req_valid,
    output logic o_coherent_req_ready,
    input logic [riscv_pkg::PhysAddrBits-1:0] i_coherent_req_addr,
    input logic i_coherent_req_non_alloc,
    output logic o_coherent_resp_valid,
    output logic [255:0] o_coherent_resp_rdata,
    output logic [3:0] o_coherent_resp_id,
    output logic o_coherent_resp_error,
    output logic o_axi_idle,
    output logic o_cache_fatal,

    output logic o_local_valid,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_local_addr,
    output logic o_local_error,
    input logic i_local_resp_valid,
    output logic o_local_resp_ready,
    input logic [511:0] i_local_resp_rdata,

    output logic o_ddr_axi_arvalid,
    output logic [4:0] o_ddr_axi_arid,
    output logic [riscv_pkg::DdrAxiAddrBits-1:0] o_ddr_axi_araddr,
    input logic i_ddr_axi_rvalid,
    output logic o_ddr_axi_rready,
    input logic [4:0] i_ddr_axi_rid,
    input logic [511:0] i_ddr_axi_rdata
);
  localparam int unsigned AxiUserBits = riscv_pkg::RVY ? 4 : 1;
  logic arvalid, arready, arlock;
  logic [AxiUserBits-1:0] aruser, ruser;
  logic [5:0] arid, rid;
  logic [riscv_pkg::PhysAddrBits-1:0] araddr;
  logic [7:0] arlen;
  logic [2:0] arsize, arprot;
  logic [1:0] arburst, rresp;
  logic [3:0] arcache, arqos, arregion;
  logic rvalid, rready, rlast;
  logic [511:0] rdata;

  // The uncached hart holds no L1D copy. Acknowledge each DMA probe
  // with the address and transaction identity supplied by the home.
  `FROST_COHERENCE_TYPES(riscv_pkg::PhysAddrBits)
  coh_p_t probe;
  coh_r_t reply, reply_q;
  logic probe_valid, reply_valid_q, reply_ready;
  wire probe_ready = !reply_valid_q || reply_ready;
  always_comb begin
    reply = '0;
    reply.opcode = coherence_pkg::ProbeAck;
    reply.tid = probe.tid;
    reply.epoch = probe.epoch;
    reply.addr = probe.addr;
    reply.state = coherence_pkg::Invalid;
    reply.clear = 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) reply_valid_q <= 1'b0;
    else if (probe_ready) begin
      reply_valid_q <= probe_valid;
      reply_q <= reply;
    end
  end

  frost_cluster_memory #(
      .ENABLE_COHERENCE(1'b1),
      .FETCH_BYTES(32),
      .L2_CACHE_BYTES(2048),
      .L2_NUM_MSHR(4),
      .L2_PREFETCH(0),
      .SIM_FAST_MAINT(1)
  ) cluster (
      .i_clk,
      .i_rst,
      .i_axi_rst(i_rst),
      .i_fatal_error(1'b0),
      .i_coherent_req_valid,
      .o_coherent_req_ready,
      .i_coherent_req_write(1'b0),
      .i_coherent_req_addr,
      .i_coherent_req_wdata('0),
      .i_coherent_req_wstrb('0),
      .i_coherent_req_id(4'd8),
      .i_coherent_req_non_alloc,
      .o_coherent_resp_valid,
      .o_coherent_resp_id,
      .o_coherent_resp_rdata,
      .o_coherent_resp_error,
      .i_coherent_d_valid(1'b0),
      .o_coherent_d_ready(),
      .i_coherent_d('0),
      .o_coherent_p_valid(probe_valid),
      .i_coherent_p_ready(probe_ready),
      .o_coherent_p(probe),
      .i_coherent_r_valid(reply_valid_q),
      .o_coherent_r_ready(reply_ready),
      .i_coherent_r(reply_q),
      .i_coherent_r_key({coherence_pkg::HomeResults{reply_q.tid,
          reply_q.addr[riscv_pkg::PhysAddrBits-1:5]}}),
      .i_coherent_w_valid(1'b0),
      .o_coherent_w_ready(),
      .i_coherent_w('0),
      .o_coherent_wa_valid(),
      .i_coherent_wa_ready(1'b1),
      .o_coherent_wa(),
      .o_coherent_g_valid(),
      .i_coherent_g_ready(1'b1),
      .o_coherent_g(),
      .i_coherent_c_valid(1'b0),
      .o_coherent_c_ready(),
      .i_coherent_c('0),
      .o_coherent_u_valid(),
      .i_coherent_u_ready(1'b1),
      .o_coherent_u(),
      .i_line_d_valid(1'b0),
      .o_line_d_ready(),
      .i_line_d('0),
      .o_line_g_valid(),
      .o_line_g(),
      .i_line_c_valid(1'b0),
      .o_line_c_ready(),
      .i_line_c('0),
      .o_line_u_valid(),
      .o_line_u(),
      .i_data_req_valid,
      .o_data_req_ready,
      .i_data_req_write(1'b0),
      .i_data_req_addr,
      .i_data_req_size(3'd3),
      .i_data_req_cache('0),
      .i_data_req_prot(3'b011),
      .i_data_req_wdata('0),
      .i_data_req_wstrb('0),
      .o_data_resp_valid,
      .o_data_resp_data,
      .o_data_resp_ctag(),
      .o_data_resp_status(),
      .o_data_resp_ok,
      .i_fetch_req_valid,
      .o_fetch_req_ready,
      .i_fetch_req_addr,
      .i_fetch_req_id,
      .o_fetch_resp_valid,
      .o_fetch_resp_id,
      .o_fetch_resp_data,
      .o_fetch_resp_error,
      .o_cache_fatal,
      .o_cache_fatal_addr(),
      .o_l2_perf_events(),
      .o_l2_write_perf_events(),
      .o_axi_idle,
      .o_axi_awvalid(),
      .i_axi_awready('0),
      .o_axi_awid(),
      .o_axi_awaddr(),
      .o_axi_awlen(),
      .o_axi_awsize(),
      .o_axi_awburst(),
      .o_axi_awlock(),
      .o_axi_awcache(),
      .o_axi_awprot(),
      .o_axi_awqos(),
      .o_axi_awregion(),
      .o_axi_awuser(),
      .o_axi_wvalid(),
      .i_axi_wready('0),
      .o_axi_wdata(),
      .o_axi_wstrb(),
      .o_axi_wlast(),
      .o_axi_wuser(),
      .i_axi_bvalid('0),
      .o_axi_bready(),
      .i_axi_bid('0),
      .i_axi_bresp('0),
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
      .o_axi_arqos(arqos),
      .o_axi_arregion(arregion),
      .o_axi_aruser(aruser),
      .i_axi_rvalid(rvalid),
      .o_axi_rready(rready),
      .i_axi_rid(rid),
      .i_axi_rdata(rdata),
      .i_axi_rresp(rresp),
      .i_axi_rlast(rlast),
      .i_axi_ruser(ruser),
      .o_tag_clear_req()
  );

  soc_axi_slave #(
      .USER_BITS(AxiUserBits)
  ) slave (
      .i_clk,
      .i_axi_rst(i_rst),
      .o_local_valid,
      .i_local_ready(1'b1),
      .o_local_write(),
      .o_local_addr,
      .o_local_size(),
      .o_local_prot(),
      .o_local_wdata(),
      .o_local_wstrb(),
      .o_local_wdata_hi(),
      .o_local_wstrb_hi(),
      .o_local_wtag(),
      .o_local_error,
      .o_local_fast_bram(),
      .o_local_user(),
      .i_local_resp_valid,
      .o_local_resp_ready,
      .i_local_resp_rdata,
      .i_local_resp_status('0),
      .i_axi_awvalid('0),
      .o_axi_awready(),
      .i_axi_awid('0),
      .i_axi_awaddr('0),
      .i_axi_awlen('0),
      .i_axi_awsize('0),
      .i_axi_awburst('0),
      .i_axi_awlock('0),
      .i_axi_awcache('0),
      .i_axi_awprot('0),
      .i_axi_awqos('0),
      .i_axi_awregion('0),
      .i_axi_awuser('0),
      .i_axi_wvalid('0),
      .o_axi_wready(),
      .i_axi_wdata('0),
      .i_axi_wstrb('0),
      .i_axi_wlast('0),
      .i_axi_wuser('0),
      .o_axi_bvalid(),
      .i_axi_bready('0),
      .o_axi_bid(),
      .o_axi_bresp(),
      .o_axi_buser(),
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
      .i_axi_arqos(arqos),
      .i_axi_arregion(arregion),
      .i_axi_aruser(aruser),
      .o_axi_rvalid(rvalid),
      .i_axi_rready(rready),
      .o_axi_rid(rid),
      .o_axi_rdata(rdata),
      .o_axi_rresp(rresp),
      .o_axi_rlast(rlast),
      .o_axi_ruser(ruser),
      .o_ddr_axi_awvalid(),
      .i_ddr_axi_awready('0),
      .o_ddr_axi_awid(),
      .o_ddr_axi_awaddr(),
      .o_ddr_axi_awlen(),
      .o_ddr_axi_awsize(),
      .o_ddr_axi_awburst(),
      .o_ddr_axi_wvalid(),
      .i_ddr_axi_wready('0),
      .o_ddr_axi_wdata(),
      .o_ddr_axi_wuser(),
      .o_ddr_axi_wstrb(),
      .o_ddr_axi_wlast(),
      .i_ddr_axi_bvalid('0),
      .o_ddr_axi_bready(),
      .i_ddr_axi_bid('0),
      .i_ddr_axi_bresp('0),
      .o_ddr_axi_arvalid,
      .i_ddr_axi_arready(1'b1),
      .o_ddr_axi_arid,
      .o_ddr_axi_araddr,
      .o_ddr_axi_arlen(),
      .o_ddr_axi_arsize(),
      .o_ddr_axi_arburst(),
      .i_ddr_axi_rvalid,
      .o_ddr_axi_rready,
      .i_ddr_axi_rid,
      .i_ddr_axi_rdata,
      .i_ddr_axi_rresp('0),
      .i_ddr_axi_rlast(1'b1)
  );
endmodule
