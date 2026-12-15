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
 * axi_mux: NUM_PORTS AXI4 slave ports onto one AXI4 master port.
 *
 * The downstream id is {port index, upstream id}. AW and AR arbitrate
 * round-robin per burst and hold their grant through downstream stalls.
 * An AW needs a W offer from the same port. Its first presentation reserves
 * {port, AWLEN} in a W_DEPTH-entry FIFO even if the receiver stalls AW.
 * The oldest reservation owns W for AWLEN + 1 transfers. An empty FIFO
 * bypasses the new reservation, so W can transfer with or before AW.
 *
 * One fall-through skid per incoming channel isolates READY from all inputs
 * on that interface. Arbitration sees the buffered beat or the live offer.
 * Reset is shared by both sides and sampled only on the rising edge.
 */
module axi_mux #(
    parameter int unsigned NUM_PORTS = 2,
    parameter int unsigned ADDR_WIDTH = 64,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned UP_ID_WIDTH = 4,
    parameter int unsigned W_DEPTH = 4,
    localparam int unsigned PortBits = (NUM_PORTS > 1) ? $clog2(NUM_PORTS) : 1,
    localparam int unsigned DownIdWidth = UP_ID_WIDTH + PortBits
) (
    input logic i_clk,
    input logic i_rst,

    // Upstream AXI4 slave ports, packed per port.
    input  logic [NUM_PORTS-1:0]                   i_up_awvalid,
    output logic [NUM_PORTS-1:0]                   o_up_awready,
    input  logic [NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] i_up_awid,
    input  logic [NUM_PORTS-1:0][  ADDR_WIDTH-1:0] i_up_awaddr,
    input  logic [NUM_PORTS-1:0][             7:0] i_up_awlen,
    input  logic [NUM_PORTS-1:0][             2:0] i_up_awsize,
    input  logic [NUM_PORTS-1:0][             1:0] i_up_awburst,
    input  logic [NUM_PORTS-1:0]                   i_up_awlock,
    input  logic [NUM_PORTS-1:0][             3:0] i_up_awcache,
    input  logic [NUM_PORTS-1:0][             2:0] i_up_awprot,
    input  logic [NUM_PORTS-1:0][             3:0] i_up_awqos,
    input  logic [NUM_PORTS-1:0]                   i_up_wvalid,
    output logic [NUM_PORTS-1:0]                   o_up_wready,
    input  logic [NUM_PORTS-1:0][  DATA_WIDTH-1:0] i_up_wdata,
    input  logic [NUM_PORTS-1:0][DATA_WIDTH/8-1:0] i_up_wstrb,
    input  logic [NUM_PORTS-1:0]                   i_up_wlast,
    output logic [NUM_PORTS-1:0]                   o_up_bvalid,
    input  logic [NUM_PORTS-1:0]                   i_up_bready,
    output logic [NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] o_up_bid,
    output logic [NUM_PORTS-1:0][             1:0] o_up_bresp,
    input  logic [NUM_PORTS-1:0]                   i_up_arvalid,
    output logic [NUM_PORTS-1:0]                   o_up_arready,
    input  logic [NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] i_up_arid,
    input  logic [NUM_PORTS-1:0][  ADDR_WIDTH-1:0] i_up_araddr,
    input  logic [NUM_PORTS-1:0][             7:0] i_up_arlen,
    input  logic [NUM_PORTS-1:0][             2:0] i_up_arsize,
    input  logic [NUM_PORTS-1:0][             1:0] i_up_arburst,
    input  logic [NUM_PORTS-1:0]                   i_up_arlock,
    input  logic [NUM_PORTS-1:0][             3:0] i_up_arcache,
    input  logic [NUM_PORTS-1:0][             2:0] i_up_arprot,
    input  logic [NUM_PORTS-1:0][             3:0] i_up_arqos,
    output logic [NUM_PORTS-1:0]                   o_up_rvalid,
    input  logic [NUM_PORTS-1:0]                   i_up_rready,
    output logic [NUM_PORTS-1:0][ UP_ID_WIDTH-1:0] o_up_rid,
    output logic [NUM_PORTS-1:0][  DATA_WIDTH-1:0] o_up_rdata,
    output logic [NUM_PORTS-1:0][             1:0] o_up_rresp,
    output logic [NUM_PORTS-1:0]                   o_up_rlast,

    // Downstream AXI4 master.
    output logic                    o_dn_awvalid,
    input  logic                    i_dn_awready,
    output logic [ DownIdWidth-1:0] o_dn_awid,
    output logic [  ADDR_WIDTH-1:0] o_dn_awaddr,
    output logic [             7:0] o_dn_awlen,
    output logic [             2:0] o_dn_awsize,
    output logic [             1:0] o_dn_awburst,
    output logic                    o_dn_awlock,
    output logic [             3:0] o_dn_awcache,
    output logic [             2:0] o_dn_awprot,
    output logic [             3:0] o_dn_awqos,
    output logic                    o_dn_wvalid,
    input  logic                    i_dn_wready,
    output logic [  DATA_WIDTH-1:0] o_dn_wdata,
    output logic [DATA_WIDTH/8-1:0] o_dn_wstrb,
    output logic                    o_dn_wlast,
    input  logic                    i_dn_bvalid,
    output logic                    o_dn_bready,
    input  logic [ DownIdWidth-1:0] i_dn_bid,
    input  logic [             1:0] i_dn_bresp,
    output logic                    o_dn_arvalid,
    input  logic                    i_dn_arready,
    output logic [ DownIdWidth-1:0] o_dn_arid,
    output logic [  ADDR_WIDTH-1:0] o_dn_araddr,
    output logic [             7:0] o_dn_arlen,
    output logic [             2:0] o_dn_arsize,
    output logic [             1:0] o_dn_arburst,
    output logic                    o_dn_arlock,
    output logic [             3:0] o_dn_arcache,
    output logic [             2:0] o_dn_arprot,
    output logic [             3:0] o_dn_arqos,
    input  logic                    i_dn_rvalid,
    output logic                    o_dn_rready,
    input  logic [ DownIdWidth-1:0] i_dn_rid,
    input  logic [  DATA_WIDTH-1:0] i_dn_rdata,
    input  logic [             1:0] i_dn_rresp,
    input  logic                    i_dn_rlast
);
  localparam int unsigned WBits = $clog2(W_DEPTH);
  localparam int unsigned WCountBits = $clog2(W_DEPTH + 1);

  initial begin
    if (NUM_PORTS < 1) $fatal(1, "axi_mux: NUM_PORTS must be >= 1");
    if (W_DEPTH < 2 || (W_DEPTH & (W_DEPTH - 1)) != 0)
      $fatal(1, "axi_mux: W_DEPTH must be a power of two, at least 2");
  end

  // The first requesting port at or after a round-robin pointer.
  function automatic logic [PortBits-1:0] rr_pick(input logic [NUM_PORTS-1:0] req,
                                                  input logic [PortBits-1:0] start);
    logic found;
    rr_pick = start;
    found   = 1'b0;
    for (int k = 0; k < int'(NUM_PORTS); k++) begin
      logic [PortBits-1:0] p;
      p = PortBits'((32'(start) + 32'(k)) % NUM_PORTS);
      if (!found && req[p]) begin
        rr_pick = p;
        found   = 1'b1;
      end
    end
  endfunction

  function automatic logic [PortBits-1:0] rr_next(input logic [PortBits-1:0] port);
    rr_next = (32'(port) + 1 == NUM_PORTS) ? '0 : port + 1'b1;
  endfunction

  // Keep every sideband with its owner, including when multiple ports
  // handshake on the same edge. Only the selected skid drains.
  localparam int unsigned AxPayBits = UP_ID_WIDTH + ADDR_WIDTH + 8 + 3 + 2 + 1 + 4 + 3 + 4;
  localparam int unsigned WPayBits = DATA_WIDTH + DATA_WIDTH / 8 + 1;
  logic [NUM_PORTS-1:0] aw_valid, ar_valid, w_valid;
  logic [NUM_PORTS-1:0] aw_take, ar_take, w_take;
  logic [NUM_PORTS-1:0][AxPayBits-1:0] aw_payload, ar_payload;
  logic [NUM_PORTS-1:0][WPayBits-1:0] w_payload;

  for (genvar p = 0; p < NUM_PORTS; p++) begin : gen_port
    axi_channel_skid #(.WIDTH(AxPayBits)) aw (
        .i_clk, .i_rst,
        .i_valid(i_up_awvalid[p]), .o_ready(o_up_awready[p]),
        .i_payload({i_up_awid[p], i_up_awaddr[p], i_up_awlen[p], i_up_awsize[p], i_up_awburst[p],
                    i_up_awlock[p], i_up_awcache[p], i_up_awprot[p], i_up_awqos[p]}),
        .o_valid(aw_valid[p]), .i_ready(aw_take[p]), .o_payload(aw_payload[p])
    );
    axi_channel_skid #(.WIDTH(WPayBits)) w (
        .i_clk, .i_rst,
        .i_valid(i_up_wvalid[p]), .o_ready(o_up_wready[p]),
        .i_payload({i_up_wdata[p], i_up_wstrb[p], i_up_wlast[p]}),
        .o_valid(w_valid[p]), .i_ready(w_take[p]), .o_payload(w_payload[p])
    );
    axi_channel_skid #(.WIDTH(AxPayBits)) ar (
        .i_clk, .i_rst,
        .i_valid(i_up_arvalid[p]), .o_ready(o_up_arready[p]),
        .i_payload({i_up_arid[p], i_up_araddr[p], i_up_arlen[p], i_up_arsize[p], i_up_arburst[p],
                    i_up_arlock[p], i_up_arcache[p], i_up_arprot[p], i_up_arqos[p]}),
        .o_valid(ar_valid[p]), .i_ready(ar_take[p]), .o_payload(ar_payload[p])
    );
  end

  // ---- AW -------------------------------------------------------------------------------
  logic [WCountBits-1:0] wq_count_q;
  logic [WBits-1:0] wq_head_q, wq_tail_q;
  logic [PortBits-1:0] wq_port_q[W_DEPTH];
  logic [7:0] wq_len_q[W_DEPTH];
  logic wq_room;
  assign wq_room = 32'(wq_count_q) < W_DEPTH;

  logic aw_hold_q;
  logic [PortBits-1:0] aw_sel_q, aw_rr_q, aw_sel;
  logic [NUM_PORTS-1:0] aw_cand;
  logic aw_grant, aw_fire;
  assign aw_cand = aw_valid & w_valid;
  assign aw_sel = aw_hold_q ? aw_sel_q : rr_pick(aw_cand, aw_rr_q);
  // Reserve exactly once. A held AW already has its reservation, even if
  // that filled the FIFO or every one of its W beats has since drained.
  assign aw_grant = !aw_hold_q && wq_room && (|aw_cand);
  assign o_dn_awvalid = aw_hold_q || aw_grant;
  assign {o_dn_awid, o_dn_awaddr, o_dn_awlen, o_dn_awsize, o_dn_awburst,
          o_dn_awlock, o_dn_awcache, o_dn_awprot, o_dn_awqos} = {aw_sel, aw_payload[aw_sel]};
  assign aw_fire = o_dn_awvalid && i_dn_awready;
  assign aw_take = NUM_PORTS'(aw_fire) << aw_sel;

  // ---- W --------------------------------------------------------------------------------
  logic [7:0] w_beat_q, w_len;
  logic wq_any;
  logic [PortBits-1:0] w_port;
  assign wq_any = wq_count_q != '0;
  assign w_port = wq_any ? wq_port_q[wq_head_q] : aw_sel;
  assign w_len = wq_any ? wq_len_q[wq_head_q] : o_dn_awlen;

  assign o_dn_wvalid = (wq_any || aw_grant) && w_valid[w_port];
  assign {o_dn_wdata, o_dn_wstrb, o_dn_wlast} = w_payload[w_port];
  logic w_fire, w_pop;
  assign w_fire = o_dn_wvalid && i_dn_wready;
  assign w_pop  = w_fire && (w_beat_q == w_len);
  assign w_take = NUM_PORTS'(w_fire) << w_port;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      aw_hold_q  <= 1'b0;
      aw_rr_q    <= '0;
      wq_count_q <= '0;
      wq_head_q  <= '0;
      wq_tail_q  <= '0;
      w_beat_q   <= '0;
    end else begin
      aw_hold_q <= o_dn_awvalid && !i_dn_awready;
      aw_sel_q  <= aw_sel;
      if (aw_grant) begin
        aw_rr_q              <= rr_next(aw_sel);
        wq_port_q[wq_tail_q] <= aw_sel;
        wq_len_q[wq_tail_q]  <= o_dn_awlen;
        wq_tail_q            <= wq_tail_q + 1'b1;
      end
      wq_count_q <= wq_count_q + WCountBits'(aw_grant) - WCountBits'(w_pop);
      if (w_pop) begin
        wq_head_q <= wq_head_q + 1'b1;
        w_beat_q  <= '0;
      end else if (w_fire) begin
        w_beat_q <= w_beat_q + 8'd1;
      end
    end
  end

  // ---- AR -------------------------------------------------------------------------------
  logic ar_hold_q;
  logic [PortBits-1:0] ar_sel_q, ar_rr_q, ar_sel;
  logic ar_fire;
  assign ar_sel = ar_hold_q ? ar_sel_q : rr_pick(ar_valid, ar_rr_q);
  assign o_dn_arvalid = ar_hold_q || (|ar_valid);
  assign {o_dn_arid, o_dn_araddr, o_dn_arlen, o_dn_arsize, o_dn_arburst,
          o_dn_arlock, o_dn_arcache, o_dn_arprot, o_dn_arqos} = {ar_sel, ar_payload[ar_sel]};
  assign ar_fire = o_dn_arvalid && i_dn_arready;
  assign ar_take = NUM_PORTS'(ar_fire) << ar_sel;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ar_hold_q <= 1'b0;
      ar_rr_q   <= '0;
    end else begin
      ar_hold_q <= o_dn_arvalid && !i_dn_arready;
      ar_sel_q  <= ar_sel;
      if (ar_fire) ar_rr_q <= rr_next(ar_sel);
    end
  end

  // ---- B and R: steered by the id's port bits ---------------------------------------------
  logic b_valid, r_valid, b_ready, r_ready;
  logic [PortBits-1:0] b_port, r_port;
  logic [UP_ID_WIDTH-1:0] b_id, r_id;
  logic [1:0] b_resp, r_resp;
  logic [DATA_WIDTH-1:0] r_data;
  logic r_last;
  assign b_ready = i_up_bready[b_port];
  assign r_ready = i_up_rready[r_port];
  axi_channel_skid #(.WIDTH(DownIdWidth + 2)) b (
      .i_clk, .i_rst,
      .i_valid(i_dn_bvalid), .o_ready(o_dn_bready),
      .i_payload({i_dn_bid, i_dn_bresp}),
      .o_valid(b_valid), .i_ready(b_ready),
      .o_payload({b_port, b_id, b_resp})
  );
  axi_channel_skid #(.WIDTH(DownIdWidth + DATA_WIDTH + 2 + 1)) r (
      .i_clk, .i_rst,
      .i_valid(i_dn_rvalid), .o_ready(o_dn_rready),
      .i_payload({i_dn_rid, i_dn_rdata, i_dn_rresp, i_dn_rlast}),
      .o_valid(r_valid), .i_ready(r_ready),
      .o_payload({r_port, r_id, r_data, r_resp, r_last})
  );
  always_comb begin
    for (int p = 0; p < int'(NUM_PORTS); p++) begin
      o_up_bvalid[p] = b_valid && (b_port == PortBits'(p));
      o_up_bid[p]    = b_id;
      o_up_bresp[p]  = b_resp;
      o_up_rvalid[p] = r_valid && (r_port == PortBits'(p));
      o_up_rid[p]    = r_id;
      o_up_rdata[p]  = r_data;
      o_up_rresp[p]  = r_resp;
      o_up_rlast[p]  = r_last;
    end
  end

`ifndef SYNTHESIS
  wire [PortBits-1:0] dn_b_port = i_dn_bid[DownIdWidth-1-:PortBits];
  wire [PortBits-1:0] dn_r_port = i_dn_rid[DownIdWidth-1-:PortBits];
`ifndef FORMAL
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
  always_ff @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (i_dn_bvalid && (32'(dn_b_port) >= NUM_PORTS))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_mux: B for nonexistent port %0d", dn_b_port);
      if (i_dn_rvalid && (32'(dn_r_port) >= NUM_PORTS))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error("axi_mux: R for nonexistent port %0d", dn_r_port);
      if (w_fire && (o_dn_wlast != w_pop))
`ifdef FROST_SIM_ASSERTIONS
        assert (1'b0) else
`endif
        $error(
            "axi_mux: WLAST %0d from port %0d on beat %0d of %0d",
            o_dn_wlast,
            w_port,
            w_beat_q,
            32'(w_len) + 1
        );
    end
  end
`endif
`endif

`ifdef FORMAL
  // ---------------------------------------------------------------------------
  // Formal environment and properties (formal/axi_mux.sby): AXI4 masters
  // upstream, an AXI4 slave downstream that answers only what it accepted,
  // and a reference FIFO of AW grants that every W beat must follow.
  // ---------------------------------------------------------------------------
  initial assume (i_rst);
  reg f_past_valid;
  initial f_past_valid = 1'b0;
  always @(posedge i_clk) f_past_valid <= 1'b1;

  localparam int unsigned FDepth = 2 * W_DEPTH;  // a power of two above the FIFO's depth
  localparam int unsigned FBits = $clog2(FDepth + 1);

  // The masters hold stalled offers and clear their valids on a reset edge.
  always @(posedge i_clk) begin
    for (int p = 0; p < int'(NUM_PORTS); p++) begin
      if (f_past_valid && $past(i_rst) && i_rst) begin
        assume (!i_up_awvalid[p] && !i_up_wvalid[p] && !i_up_arvalid[p]);
      end else if (f_past_valid && !i_rst && !$past(i_rst)) begin
        if ($past(i_up_awvalid[p] && !o_up_awready[p]))
          assume (i_up_awvalid[p] && $stable(
              {i_up_awid[p], i_up_awaddr[p], i_up_awlen[p], i_up_awsize[p], i_up_awburst[p]}
          ));
        if ($past(i_up_wvalid[p] && !o_up_wready[p]))
          assume (i_up_wvalid[p] && $stable({i_up_wdata[p], i_up_wstrb[p], i_up_wlast[p]}));
        if ($past(i_up_arvalid[p] && !o_up_arready[p]))
          assume (i_up_arvalid[p] && $stable(
              {i_up_arid[p], i_up_araddr[p], i_up_arlen[p], i_up_arsize[p], i_up_arburst[p]}
          ));
      end
    end
  end

  // The slave answers only the bursts it accepted, per port, and holds its
  // responses until READY.
  logic [NUM_PORTS-1:0][FBits-1:0] f_b_owed, f_r_owed;
  always @(posedge i_clk) begin
    if (i_rst) begin
      f_b_owed <= '0;
      f_r_owed <= '0;
    end else begin
      for (int p = 0; p < int'(NUM_PORTS); p++) begin
        f_b_owed[p] <= f_b_owed[p] + FBits'(aw_fire && (aw_sel == PortBits'(p))) -
            FBits'(i_dn_bvalid && o_dn_bready && (dn_b_port == PortBits'(p)));
        f_r_owed[p] <= f_r_owed[p] + FBits'(ar_fire && (ar_sel == PortBits'(p))) -
            FBits'(i_dn_rvalid && o_dn_rready && i_dn_rlast && (dn_r_port == PortBits'(p)));
`ifdef AXI_MUX_DEBT_PROOF
        // All ones represents unknown debt forever after reaching it. The
        // slave may then over-respond, but no legal acceptance is lost.
        if (&f_b_owed[p]) f_b_owed[p] <= '1;
        if (&f_r_owed[p]) f_r_owed[p] <= '1;
`endif
      end
    end
  end
  always_comb begin
    if (!f_past_valid) assume (!i_dn_bvalid && !i_dn_rvalid);
    if (i_dn_bvalid) assume ((32'(dn_b_port) < NUM_PORTS) && (f_b_owed[dn_b_port] != '0));
    if (i_dn_rvalid) assume ((32'(dn_r_port) < NUM_PORTS) && (f_r_owed[dn_r_port] != '0));
`ifndef AXI_MUX_DEBT_PROOF
    // The slave's bounded acceptance keeps the reference counters in range.
    for (int p = 0; p < int'(NUM_PORTS); p++) begin
      if (f_b_owed[p] == FBits'(FDepth)) assume (!(aw_fire && (aw_sel == PortBits'(p))));
      if (f_r_owed[p] == FBits'(FDepth)) assume (!(ar_fire && (ar_sel == PortBits'(p))));
    end
`endif
  end
  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(i_dn_bvalid && !o_dn_bready))
        assume (i_dn_bvalid && $stable({i_dn_bid, i_dn_bresp}));
      if ($past(i_dn_rvalid && !o_dn_rready))
        assume (i_dn_rvalid && $stable({i_dn_rid, i_dn_rdata, i_dn_rresp, i_dn_rlast}));
    end
  end

  // Derive first presentations solely from the downstream interface. Count
  // each stalled address once even if its last beat precedes its handshake.
  logic f_aw_pending;
  always @(posedge i_clk) begin
    if (i_rst) f_aw_pending <= 1'b0;
    else f_aw_pending <= o_dn_awvalid && !i_dn_awready;
  end
  wire f_grant = o_dn_awvalid && !f_aw_pending;
  wire [PortBits-1:0] f_aw_port = o_dn_awid[DownIdWidth-1-:PortBits];
  wire [PortBits-1:0] f_ar_port = o_dn_arid[DownIdWidth-1-:PortBits];

  // The reference FIFO also admits a simultaneous first beat on empty.
  localparam int unsigned FIdxBits = $clog2(FDepth);
  logic [PortBits-1:0] f_wq_port[FDepth];
  logic [7:0] f_wq_len[FDepth];
  logic [FIdxBits-1:0] f_wq_head, f_wq_tail, f_wq_next;
  logic [FBits-1:0] f_wq_count;
  logic [7:0] f_w_beat;
  wire [PortBits-1:0] f_owner = f_wq_count == '0 ? f_aw_port : f_wq_port[f_wq_head];
  wire [7:0] f_len = f_wq_count == '0 ? o_dn_awlen : f_wq_len[f_wq_head];
  assign f_wq_tail = f_wq_head + FIdxBits'(f_wq_count);
  assign f_wq_next = f_wq_head + 1'b1;
  always @(posedge i_clk) begin
    if (i_rst) begin
      f_wq_head  <= '0;
      f_wq_count <= '0;
      f_w_beat   <= '0;
    end else begin
      if (f_grant) begin
        f_wq_port[f_wq_tail] <= f_aw_port;
        f_wq_len[f_wq_tail]  <= o_dn_awlen;
      end
      f_wq_count <= f_wq_count + FBits'(f_grant) -
          FBits'(w_fire && (f_w_beat == f_len));
      if (w_fire) begin
        if (f_w_beat == f_len) begin
          f_w_beat  <= '0;
          f_wq_head <= f_wq_next;
        end else begin
          f_w_beat <= f_w_beat + 8'd1;
        end
      end
    end
  end

  // The reference mapped onto the mux's FIFO and grant state.
  logic [WBits-1:0] f_rtl_idx[W_DEPTH], f_rtl_tail;
  logic [FIdxBits-1:0] f_ref_idx[W_DEPTH];
  always_comb begin
    for (int j = 0; j < int'(W_DEPTH); j++) begin
      f_rtl_idx[j] = wq_head_q + WBits'(j);
      f_ref_idx[j] = f_wq_head + FIdxBits'(j);
    end
    f_rtl_tail = wq_head_q + WBits'(wq_count_q);
  end
  always_comb begin
    if (!i_rst && f_past_valid) begin
      h_wq :
      assert ((32'(f_wq_count) == 32'(wq_count_q)) && (f_w_beat == w_beat_q) &&
              (wq_tail_q == f_rtl_tail));
      for (int j = 0; j < int'(W_DEPTH); j++) begin
        // h_wq_entry
        if (32'(j) < 32'(wq_count_q))
          assert ((wq_port_q[f_rtl_idx[j]] == f_wq_port[f_ref_idx[j]]) &&
                  (wq_len_q[f_rtl_idx[j]] == f_wq_len[f_ref_idx[j]]) &&
                  (32'(wq_port_q[f_rtl_idx[j]]) < NUM_PORTS));
      end
      h_w_beat : assert ((wq_count_q != '0) ? (w_beat_q <= wq_len_q[wq_head_q]) : (w_beat_q == '0));
      h_sel_ports :
      assert ((!aw_hold_q || (32'(aw_sel_q) < NUM_PORTS)) &&
              (!ar_hold_q || (32'(ar_sel_q) < NUM_PORTS)) &&
              (32'(aw_rr_q) < NUM_PORTS) && (32'(ar_rr_q) < NUM_PORTS));
      // Each stalled grant still owns a complete address in its port's skid.
      if (aw_hold_q) h_aw_hold_valid : assert (aw_valid[aw_sel_q] && !o_up_awready[aw_sel_q]);
      if (ar_hold_q) h_ar_hold_valid : assert (ar_valid[ar_sel_q] && !o_up_arready[ar_sel_q]);
    end
  end

  always @(posedge i_clk) begin
    if (f_past_valid && $past(i_rst) && i_rst) begin
      p_quiet_in_reset :
      assert (!o_dn_awvalid && !o_dn_wvalid && !o_dn_arvalid && !(|o_up_awready) &&
                                 !(|o_up_wready) && !(|o_up_arready));
    end
  end

  always_comb begin
    if (!i_rst && f_past_valid) begin
      p_wq_bounded : assert (32'(f_wq_count) <= W_DEPTH);
      // axi_channel_skid proves each source acceptance either passes
      // through or remains buffered until its unique take below.
      if (aw_fire) begin
        p_aw_one_port : assert (aw_take == (NUM_PORTS'(1) << f_aw_port));
        p_aw_payload :
        assert (32'(f_aw_port) < NUM_PORTS && aw_valid[f_aw_port] &&
            {o_dn_awid[UP_ID_WIDTH-1:0], o_dn_awaddr, o_dn_awlen, o_dn_awsize, o_dn_awburst,
             o_dn_awlock, o_dn_awcache, o_dn_awprot, o_dn_awqos} == aw_payload[f_aw_port]);
      end else begin
        p_aw_none : assert (aw_take == '0);
      end
      if (ar_fire) begin
        p_ar_one_port : assert (ar_take == (NUM_PORTS'(1) << f_ar_port));
        p_ar_payload :
        assert (32'(f_ar_port) < NUM_PORTS && ar_valid[f_ar_port] &&
            {o_dn_arid[UP_ID_WIDTH-1:0], o_dn_araddr, o_dn_arlen, o_dn_arsize, o_dn_arburst,
             o_dn_arlock, o_dn_arcache, o_dn_arprot, o_dn_arqos} == ar_payload[f_ar_port]);
      end else begin
        p_ar_none : assert (ar_take == '0);
      end
      // W follows first AW presentations, including the empty bypass.
      if (f_grant && f_wq_count == '0) p_first_w : assert (o_dn_wvalid);
      if (o_dn_wvalid) begin
        p_w_after_grant : assert (f_wq_count != '0 || f_grant);
        p_w_from_head :
        assert (w_port == f_owner && w_valid[f_owner] && w_len == f_len &&
                {o_dn_wdata, o_dn_wstrb, o_dn_wlast} == w_payload[f_owner]);
      end
      if (w_fire) p_w_one_port : assert (w_take == (NUM_PORTS'(1) << f_owner));
      else p_w_none : assert (w_take == '0);
      // The response skids drain only on a transfer to the named port.
      for (int p = 0; p < int'(NUM_PORTS); p++) begin
        assert (o_up_bvalid[p] == (b_valid && (b_port == PortBits'(p))));
        assert (o_up_rvalid[p] == (r_valid && (r_port == PortBits'(p))));
        if (o_up_bvalid[p]) assert ({o_up_bid[p], o_up_bresp[p]} == {b_id, b_resp});
        if (o_up_rvalid[p])
          assert ({o_up_rid[p], o_up_rdata[p], o_up_rresp[p], o_up_rlast[p]} ==
                  {r_id, r_data, r_resp, r_last});
      end
      if (b_valid) p_b_ready_routed :
          assert (32'(b_port) < NUM_PORTS && b_ready == (|(o_up_bvalid & i_up_bready)));
      if (r_valid) p_r_ready_routed :
          assert (32'(r_port) < NUM_PORTS && r_ready == (|(o_up_rvalid & i_up_rready)));
    end
  end

  // As a master the mux holds its downstream VALIDs and payloads.
  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      if ($past(o_dn_awvalid && !i_dn_awready))
        p_dn_aw_held : assert (o_dn_awvalid && $stable({o_dn_awid, o_dn_awaddr, o_dn_awlen,
            o_dn_awsize, o_dn_awburst, o_dn_awlock, o_dn_awcache, o_dn_awprot, o_dn_awqos}));
      if ($past(o_dn_arvalid && !i_dn_arready))
        p_dn_ar_held : assert (o_dn_arvalid && $stable({o_dn_arid, o_dn_araddr, o_dn_arlen,
            o_dn_arsize, o_dn_arburst, o_dn_arlock, o_dn_arcache, o_dn_arprot, o_dn_arqos}));
      if ($past(o_dn_wvalid && !i_dn_wready))
        p_dn_w_held : assert (o_dn_wvalid && $stable({o_dn_wdata, o_dn_wstrb, o_dn_wlast}));
    end
  end

`ifdef AXI_MUX_DEBT_PROOF
  // At the old limit the debt is still exact. Exercise both replacement
  // and net growth, including arbitration of the highest numbered port.
  localparam logic [PortBits-1:0] LastPort = PortBits'(NUM_PORTS - 1);
  always @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      if (f_b_owed[LastPort] == FBits'(FDepth) && aw_fire && aw_sel == LastPort) begin
        c_b_replace : cover (i_dn_bvalid && o_dn_bready && dn_b_port == LastPort);
        c_slow_b : cover (i_dn_bvalid && !o_dn_bready && dn_b_port == LastPort && ar_fire);
      end
      if (f_r_owed[LastPort] == FBits'(FDepth) && ar_fire && ar_sel == LastPort) begin
        c_r_replace :
        cover (i_dn_rvalid && o_dn_rready && i_dn_rlast && dn_r_port == LastPort);
        c_held_ar_grows : cover (ar_hold_q && !i_dn_rvalid);
      end
    end
  end
`endif

  always @(posedge i_clk) begin
    c_reset_with_offers :
    cover (f_past_valid && $past(!i_rst && aw_fire) && i_rst &&
           o_dn_awvalid && o_dn_wvalid && o_dn_arvalid);
    if (!i_rst) begin
      c_two_ports_queued :
      cover ((f_wq_count >= FBits'(2)) && (f_wq_port[f_wq_head] != f_wq_port[f_wq_next]));
      c_aw_held_then_taken : cover ($past(aw_hold_q) && aw_fire);
      c_w_before_aw : cover (f_grant && !i_dn_awready && f_wq_count == '0 && w_fire);
      c_full_aw_held : cover (f_aw_pending && 32'(f_wq_count) == W_DEPTH && aw_fire);
      c_multi_beat_w : cover (w_fire && (f_w_beat != '0));
      c_b_and_r_to_ports : cover (i_dn_bvalid && i_dn_rvalid && (dn_b_port != dn_r_port));
    end
  end
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  axi_mux_checker #(
      .NUM_PORTS(NUM_PORTS),
      .DATA_WIDTH(DATA_WIDTH),
      .UP_ID_WIDTH(UP_ID_WIDTH),
      .W_DEPTH(W_DEPTH)
  ) u_check_mux (.*);
`endif
`endif
endmodule : axi_mux
