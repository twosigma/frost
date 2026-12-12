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

`ifndef SYNTHESIS
`ifndef FORMAL
module axi_mux_checker #(
    parameter int unsigned NUM_PORTS = 2,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned UP_ID_WIDTH = 4,
    parameter int unsigned W_DEPTH = 4,
    localparam int unsigned PortBits = (NUM_PORTS > 1) ? $clog2(NUM_PORTS) : 1,
    localparam int unsigned DownIdWidth = UP_ID_WIDTH + PortBits
) (
    input logic                                      i_clk,
    input logic                                      i_rst,
    input logic [   NUM_PORTS-1:0]                   i_up_awvalid,
    input logic [   NUM_PORTS-1:0]                   o_up_awready,
    input logic [   NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] i_up_awid,
    input logic [   NUM_PORTS-1:0][             7:0] i_up_awlen,
    input logic [   NUM_PORTS-1:0]                   i_up_wvalid,
    input logic [   NUM_PORTS-1:0]                   o_up_wready,
    input logic [   NUM_PORTS-1:0][  DATA_WIDTH-1:0] i_up_wdata,
    input logic [   NUM_PORTS-1:0][DATA_WIDTH/8-1:0] i_up_wstrb,
    input logic [   NUM_PORTS-1:0]                   i_up_wlast,
    input logic [   NUM_PORTS-1:0]                   o_up_bvalid,
    input logic [   NUM_PORTS-1:0]                   i_up_bready,
    input logic [   NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] o_up_bid,
    input logic [   NUM_PORTS-1:0][             1:0] o_up_bresp,
    input logic [   NUM_PORTS-1:0]                   i_up_arvalid,
    input logic [   NUM_PORTS-1:0]                   o_up_arready,
    input logic [   NUM_PORTS-1:0]                   o_up_rvalid,
    input logic [   NUM_PORTS-1:0]                   i_up_rready,
    input logic [   NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] o_up_rid,
    input logic [   NUM_PORTS-1:0][  DATA_WIDTH-1:0] o_up_rdata,
    input logic [   NUM_PORTS-1:0][             1:0] o_up_rresp,
    input logic [   NUM_PORTS-1:0]                   o_up_rlast,
    input logic                                      o_dn_awvalid,
    input logic                                      i_dn_awready,
    input logic [ DownIdWidth-1:0]                   o_dn_awid,
    input logic [             7:0]                   o_dn_awlen,
    input logic                                      o_dn_wvalid,
    input logic                                      i_dn_wready,
    input logic [  DATA_WIDTH-1:0]                   o_dn_wdata,
    input logic [DATA_WIDTH/8-1:0]                   o_dn_wstrb,
    input logic                                      o_dn_wlast,
    input logic                                      i_dn_bvalid,
    input logic                                      o_dn_bready,
    input logic [ DownIdWidth-1:0]                   i_dn_bid,
    input logic [             1:0]                   i_dn_bresp,
    input logic                                      o_dn_arvalid,
    input logic                                      i_dn_arready,
    input logic [ DownIdWidth-1:0]                   o_dn_arid,
    input logic                                      i_dn_rvalid,
    input logic                                      o_dn_rready,
    input logic [ DownIdWidth-1:0]                   i_dn_rid,
    input logic [  DATA_WIDTH-1:0]                   i_dn_rdata,
    input logic [             1:0]                   i_dn_rresp,
    input logic                                      i_dn_rlast
);
  // Reconstruct the skid contents from handshakes alone. The reference
  // must not use the mux's selected port, beat counter or reservation RAM.
  typedef logic [PortBits-1:0] port_t;
  logic armed = 1'b0;
  logic [NUM_PORTS-1:0] have_aw, have_w, have_ar;
  logic [NUM_PORTS-1:0][UP_ID_WIDTH+7:0] aw;
  logic [NUM_PORTS-1:0][DATA_WIDTH+DATA_WIDTH/8:0] w;
  logic [PortBits+7:0] owners[$];
  logic held_aw;
  logic [7:0] beat;
  logic have_b, have_r;
  logic [DownIdWidth+1:0] b;
  logic [DownIdWidth+DATA_WIDTH+2:0] r;

  task automatic violation(input string message);
`ifdef FROST_SIM_ASSERTIONS
    assert (1'b0)
    else $error("axi_checker mux: %s", message);
`else
    $error("axi_checker mux: %s", message);
`endif
  endtask

  task automatic observe;
    port_t p;
    logic [7:0] len;
    for (int n = 0; n < int'(NUM_PORTS); n++) begin
      if (i_up_awvalid[n] && o_up_awready[n]) begin
        if (have_aw[n]) violation("AW skid overwritten");
        have_aw[n] = 1'b1;
        aw[n] = {i_up_awid[n], i_up_awlen[n]};
      end
      if (i_up_wvalid[n] && o_up_wready[n]) begin
        if (have_w[n]) violation("W skid overwritten");
        have_w[n] = 1'b1;
        w[n] = {i_up_wdata[n], i_up_wstrb[n], i_up_wlast[n]};
      end
      if (i_up_arvalid[n] && o_up_arready[n]) have_ar[n] = 1'b1;
    end

    // The mux is fall-through. A pair ready to arbitrate must be
    // presented even if the receiver waits for both VALID signals.
    if (!o_dn_awvalid && (held_aw || (owners.size() < int'(W_DEPTH) && |(have_aw & have_w))))
      violation("available AW withheld");
    if (o_dn_awvalid) begin
      p = o_dn_awid[DownIdWidth-1-:PortBits];
      if (!have_aw[p] || aw[p] !== {o_dn_awid[UP_ID_WIDTH-1:0], o_dn_awlen})
        violation($sformatf("AW source mismatch, port %0d", p));
      if (!held_aw) owners.push_back({p, o_dn_awlen});
      if (i_dn_awready) have_aw[p] = 1'b0;
    end
    held_aw = o_dn_awvalid && !i_dn_awready;

    if (owners.size() != 0) begin
      {p, len} = owners[0];
      if (have_w[p] && !o_dn_wvalid) violation($sformatf("available W withheld, port %0d", p));
      if (o_dn_wvalid) begin
        if (!have_w[p] || w[p] !== {o_dn_wdata, o_dn_wstrb, o_dn_wlast})
          violation($sformatf("W source mismatch, port %0d beat %0d", p, beat));
        if (i_dn_wready) begin
          have_w[p] = 1'b0;
          if (beat == len) begin
            owners.delete(0);
            beat = 0;
          end else beat++;
        end
      end
    end else if (o_dn_wvalid) violation("W without a reservation");

    if (|have_ar && !o_dn_arvalid) violation("available AR withheld");
    if (o_dn_arvalid && i_dn_arready) have_ar[o_dn_arid[DownIdWidth-1-:PortBits]] = 1'b0;

    // Keep the port prefix until the routing decision, including the
    // edge where a response passes through an empty skid.
    if (i_dn_bvalid && o_dn_bready) begin
      have_b = 1'b1;
      b = {i_dn_bid, i_dn_bresp};
    end
    if (have_b) begin
      p = b[DownIdWidth+1-:PortBits];
      if (o_up_bvalid !== (NUM_PORTS'(1) << p) || {p, o_up_bid[p], o_up_bresp[p]} !== b)
        violation($sformatf("B withheld or misrouted, port %0d", p));
      if (i_up_bready[p]) have_b = 1'b0;
    end else if (|o_up_bvalid) violation("unexpected B");
    if (i_dn_rvalid && o_dn_rready) begin
      have_r = 1'b1;
      r = {i_dn_rid, i_dn_rdata, i_dn_rresp, i_dn_rlast};
    end
    if (have_r) begin
      p = r[DownIdWidth+DATA_WIDTH+2-:PortBits];
      if (o_up_rvalid !== (NUM_PORTS'(1) << p) ||
          {p, o_up_rid[p], o_up_rdata[p], o_up_rresp[p], o_up_rlast[p]} !== r)
        violation($sformatf("R withheld or misrouted, port %0d", p));
      if (i_up_rready[p]) have_r = 1'b0;
    end else if (|o_up_rvalid) violation("unexpected R");
  endtask

  always @(posedge i_clk) begin
    if (i_rst) begin
      armed <= 1'b1;
      owners.delete();
      beat = 0;
      held_aw = 1'b0;
      have_aw = '0;
      have_w = '0;
      have_ar = '0;
      have_b = 1'b0;
      have_r = 1'b0;
    end else if (armed) observe();
  end
endmodule : axi_mux_checker
`endif
`endif
