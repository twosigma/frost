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

// Passive AXI4 monitor. Only the clocked simulation process updates the
// reference queues. PORT identifies the interface in every diagnostic.
// MAX_PENDING_AW bounds accepted addresses still awaiting data at this
// connection (zero for an unbounded stand-alone bus). It is not an AXI limit.
// SUPPORT_EXCLUSIVE permits EXOKAY on exclusive reads and on paired writes
// with matching attributes only if the read returned EXOKAY.
// +axi_check_drain=1 requires all transfers to finish before simulation ends.
module axi_checker #(
    parameter int unsigned ADDR_WIDTH = 64,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned ID_WIDTH = 4,
    parameter int unsigned PORT = 0,
    parameter int unsigned MAX_PENDING_AW = 0,
    parameter bit SUPPORT_EXCLUSIVE = 1'b0
) (
    input logic i_clk,
    input logic i_rst,

    input logic                    i_awvalid,
    input logic                    i_awready,
    input logic [    ID_WIDTH-1:0] i_awid,
    input logic [  ADDR_WIDTH-1:0] i_awaddr,
    input logic [             7:0] i_awlen,
    input logic [             2:0] i_awsize,
    input logic [             1:0] i_awburst,
    input logic                    i_awlock,
    input logic [             3:0] i_awcache,
    input logic [             2:0] i_awprot,
    input logic [             3:0] i_awqos,
    input logic                    i_wvalid,
    input logic                    i_wready,
    input logic [  DATA_WIDTH-1:0] i_wdata,
    input logic [DATA_WIDTH/8-1:0] i_wstrb,
    input logic                    i_wlast,
    input logic                    i_bvalid,
    input logic                    i_bready,
    input logic [    ID_WIDTH-1:0] i_bid,
    input logic [             1:0] i_bresp,
    input logic                    i_arvalid,
    input logic                    i_arready,
    input logic [    ID_WIDTH-1:0] i_arid,
    input logic [  ADDR_WIDTH-1:0] i_araddr,
    input logic [             7:0] i_arlen,
    input logic [             2:0] i_arsize,
    input logic [             1:0] i_arburst,
    input logic                    i_arlock,
    input logic [             3:0] i_arcache,
    input logic [             2:0] i_arprot,
    input logic [             3:0] i_arqos,
    input logic                    i_rvalid,
    input logic                    i_rready,
    input logic [    ID_WIDTH-1:0] i_rid,
    input logic [  DATA_WIDTH-1:0] i_rdata,
    input logic [             1:0] i_rresp,
    input logic                    i_rlast
);
`ifndef SYNTHESIS
`ifndef FORMAL
  localparam int unsigned BusSize = $clog2(DATA_WIDTH / 8);
  logic reset_seen_q = 1'b0;

  // Whether an AW or AR form is legal AXI4 for this bus.
  function automatic logic legal_burst(input logic [11:0] addr, input logic [7:0] len,
                                       input logic [2:0] size, input logic [1:0] burst);
    logic [15:0] page_end;
    logic [11:0] start;
    start = addr & ~(12'((32'd1 << size) - 32'd1));
    page_end = 16'(start) + ((16'(len) + 16'd1) << size);
    legal_burst = (32'(size) <= BusSize) && (burst != 2'b11) &&
        ((burst != 2'b00) || (len <= 8'd15)) &&
        ((burst != 2'b10) ||
         (((len == 8'd1) || (len == 8'd3) || (len == 8'd7) || (len == 8'd15)) &&
          ((addr & 12'((32'd1 << size) - 32'd1)) == 12'd0))) &&
        ((burst != 2'b01) || (page_end <= 16'd4096));
  endfunction

  localparam int unsigned BusBytes = DATA_WIDTH / 8;
  typedef struct packed {
    logic [ID_WIDTH-1:0] id;
    logic [ADDR_WIDTH-1:0] addr;
    logic [7:0] len;
    logic [2:0] size;
    logic [1:0] burst;
    logic lock;
    logic [3:0] cache;
    logic [2:0] prot;
    logic [3:0] qos;
  } address_t;
  typedef struct packed {
    address_t ax;
    logic [7:0] beat;
    logic okay, exokay, failed;
  } read_t;
  typedef struct packed {
    logic [ID_WIDTH-1:0] id;
    logic exokay_allowed;
  } response_t;
  typedef struct packed {
    logic [BusBytes-1:0] strb;
    logic last;
  } beat_t;

  wire address_t aw = {
    i_awid, i_awaddr, i_awlen, i_awsize, i_awburst, i_awlock, i_awcache, i_awprot, i_awqos
  };
  wire address_t ar = {
    i_arid, i_araddr, i_arlen, i_arsize, i_arburst, i_arlock, i_arcache, i_arprot, i_arqos
  };

  function automatic void violation(input string message);
`ifdef FROST_SIM_ASSERTIONS
    assert (1'b0)
    else $error("axi_checker %0d: %s", PORT, message);
`else
    $error("axi_checker %0d: %s", PORT, message);
`endif
  endfunction

  // One history per direction, searched from the oldest matching *full*
  // ID. Unlike a table indexed by ID these queues also handle wide IDs.
  logic [$bits(read_t)-1:0] reads[$];
  logic [$bits(response_t)-1:0] replies[$];
  // Keep the exclusive read's success bit alongside its address through
  // AW and W. An OKAY read does not authorize an EXOKAY write response.
  logic [$bits(address_t):0] exclusives[$];
  logic [$bits(address_t):0] addresses[$];
  logic [$bits(beat_t)-1:0] leading_w[$];
  logic [7:0] w_beat;
  logic awaiting_aw;
  response_t waiting_reply;
  logic aw_wait_q, w_wait_q, b_wait_q, ar_wait_q, r_wait_q, reset_q;
  address_t aw_q, ar_q;
  logic [DATA_WIDTH+BusBytes:0] w_q;
  logic [ID_WIDTH+1:0] b_q;
  logic [ID_WIDTH+DATA_WIDTH+2:0] r_q;

  // A3.4. Only beat zero (or a repeated FIXED transfer) can start partway
  // through a transfer. WRAP rotates within its aligned power-of-two window.
  function automatic logic [BusBytes-1:0] lanes(input address_t ax, input logic [7:0] beat);
    int unsigned start, step, mask, low, high;
    start = 32'(ax.addr[11:0]);
    step  = 1 << ax.size;
    mask  = (32'(ax.len) + 1) * step - 1;
    low   = start;
    if (beat != 0 && ax.burst != 0) begin
      low = (start & ~(step - 1)) + 32'(beat) * step;
      if (ax.burst == 2) low = (start & ~mask) | (low & mask);
    end
    low  = low % BusBytes;
    high = low | (step - 1);
    for (int unsigned b = 0; b < BusBytes; b++) lanes[b] = b >= low && b <= high;
  endfunction

  task automatic check_data(input logic [DATA_WIDTH-1:0] data, input logic [BusBytes-1:0] active,
                            input string channel);
    for (int unsigned b = 0; b < BusBytes; b++)
      if (active[b] && $isunknown(data[b*8+:8]))
        violation($sformatf("unknown %sDATA byte %0d", channel, b));
  endtask

  // A new exclusive read replaces the monitor for that ID. A7.2.4
  // compares all implemented address attributes except QoS.
  task automatic record_address(input address_t ax, input logic write);
    address_t saved;
    read_t pending;
    logic paired, matched, success, can_exokay;
    paired = 1'b0;
    matched = 1'b0;
    can_exokay = 1'b0;
    if (ax.lock) begin
      // A7.2.2 requires completion before the first AW offer. Inspect
      // the read queue before retiring even a final R on this edge.
      if (write) begin
        for (int n = 0; n < reads.size(); n++) begin
          pending = reads[n];
          if (pending.ax.lock && pending.ax.id == ax.id)
            violation($sformatf("exclusive AW id %h before exclusive read completed", ax.id));
        end
      end
      for (int n = exclusives.size() - 1; n >= 0; n--) begin
        {success, saved} = exclusives[n];
        if (saved.id == ax.id) begin
          paired = 1'b1;
          saved.qos = ax.qos;
          matched = saved == ax;
          can_exokay = matched && success;
          exclusives.delete(n);
        end
      end
      if (write && !paired)
        $warning("axi_checker %0d: unpaired exclusive AW id %h addr %h", PORT, ax.id, ax.addr);
      else if (write && !matched)
        $warning(
            "axi_checker %0d: exclusive AW attributes differ from AR id %h addr %h",
            PORT,
            ax.id,
            ax.addr
        );
    end
    if (write) addresses.push_back({can_exokay, ax});
  endtask

  task automatic check_b;
    response_t expected;
    int index;
    index = -1;
    for (int n = 0; n < replies.size() && index < 0; n++) begin
      expected = replies[n];
      if (expected.id == i_bid) index = n;
    end
    if (index < 0) violation($sformatf("BVALID id %h without a completed AW and final W", i_bid));
    else begin
      if (i_bresp == 2'b01 && !(SUPPORT_EXCLUSIVE && expected.exokay_allowed))
        violation($sformatf("unexpected EXOKAY on B id %h", i_bid));
      if (i_bready) replies.delete(index);
    end
  endtask

  task automatic check_r;
    read_t expected, later;
    int index;
    logic last, superseded;
    index = -1;
    for (int n = 0; n < reads.size() && index < 0; n++) begin
      expected = reads[n];
      if (expected.ax.id == i_rid) index = n;
    end
    if (index < 0) violation($sformatf("RVALID id %h without a prior AR", i_rid));
    else begin
      last = expected.beat == expected.ax.len;
      if (i_rlast != last)
        violation($sformatf(
                  "RLAST %0d on beat %0d of %0d id %h",
                  i_rlast,
                  expected.beat,
                  32'(expected.ax.len) + 1,
                  i_rid
                  ));
      if (!i_rresp[1]) check_data(i_rdata, lanes(expected.ax, expected.beat), "R");
      if (i_rresp == 2'b01 && !(SUPPORT_EXCLUSIVE && expected.ax.lock))
        violation($sformatf("unexpected EXOKAY on R id %h", i_rid));
      expected.okay |= i_rresp == 2'b00;
      expected.exokay |= i_rresp == 2'b01;
      expected.failed |= i_rresp[1];
      if (expected.okay && expected.exokay)
        violation($sformatf("mixed OKAY and EXOKAY on R id %h", i_rid));
      if (i_rready) begin
        if (last) begin
          if (expected.ax.lock && !expected.failed) begin
            superseded = 1'b0;
            for (int n = index + 1; n < reads.size(); n++) begin
              later = reads[n];
              if (later.ax.lock && later.ax.id == i_rid) superseded = 1'b1;
            end
            if (!superseded) exclusives.push_back({expected.exokay, expected.ax});
          end
          reads.delete(index);
        end else begin
          expected.beat++;
          reads[index] = expected;
        end
      end
    end
  endtask

  // An AW offer already fixes the shape of its W burst. Its B is owed
  // only once *both* channels transfer. The only unaccepted address can
  // be the tail, so one flag suffices even for many leading W bursts.
  task automatic check_w(input beat_t data, input logic take);
    address_t head;
    logic last, can_exokay;
    {can_exokay, head} = addresses[0];
    last = w_beat == head.len;
    if (data.last != last)
      violation($sformatf("WLAST %0d on beat %0d of %0d", data.last, w_beat, 32'(head.len) + 1));
    if (|(data.strb & ~lanes(head, w_beat)))
      violation($sformatf(
                "WSTRB %h outside lanes %h on beat %0d of AW %h",
                data.strb,
                lanes(
                    head, w_beat
                ),
                w_beat,
                head.addr
                ));
    if (take) begin
      if (last) begin
        addresses.delete(0);
        w_beat = 0;
        awaiting_aw = addresses.size() == 0 && i_awvalid && !i_awready;
        if (awaiting_aw) waiting_reply = {head.id, can_exokay};
        else replies.push_back({head.id, can_exokay});
      end else w_beat++;
    end
  endtask

  task automatic writes;
    beat_t data;
    int pending;
    if (i_awvalid && i_awready && awaiting_aw) begin
      replies.push_back(waiting_reply);
      awaiting_aw = 1'b0;
    end
    while (addresses.size() != 0 && leading_w.size() != 0) begin
      data = leading_w.pop_front();
      check_w(data, 1'b1);
    end
    if (i_wvalid) begin
      data = {i_wstrb, i_wlast};
      if (addresses.size() != 0) check_w(data, i_wready);
      else if (i_wready) leading_w.push_back(data);
    end
    // Check post-transfer occupancy. A final W frees its slot immediately.
    pending = addresses.size() - int'(i_awvalid && !i_awready && !awaiting_aw);
    if (MAX_PENDING_AW != 0 && pending > int'(MAX_PENDING_AW))
      violation($sformatf("more than %0d AWs await W", MAX_PENDING_AW));
  endtask

  task automatic check_address(input address_t ax, input string channel);
    int unsigned span;
    if ($isunknown(ax)) violation($sformatf("unknown %s payload", channel));
    if (!legal_burst(ax.addr[11:0], ax.len, ax.size, ax.burst))
      violation($sformatf(
                "illegal %s addr %h len %0d size %0d burst %0d",
                channel,
                ax.addr,
                ax.len,
                ax.size,
                ax.burst
                ));
    if (!ax.cache[1] && |ax.cache[3:2])
      violation($sformatf("reserved %sCACHE %b", channel, ax.cache));
    span = (32'(ax.len) + 1) << ax.size;
    if (ax.lock && (ax.len > 15 || span > 128 || (span & (span - 1)) != 0 ||
                    (32'(ax.addr[11:0]) & (span - 1)) != 0))
      violation($sformatf(
                "illegal exclusive %s addr %h len %0d size %0d", channel, ax.addr, ax.len, ax.size
                ));
  endtask

  // A drain is a testbench promise that producers have finished and all
  // sinks and backing memory have made progress. AXI has no cycle timeout.
  function automatic void check_drained;
    if (addresses.size() != 0 || leading_w.size() != 0 || awaiting_aw ||
        replies.size() != 0 || reads.size() != 0 || aw_wait_q || w_wait_q ||
        ar_wait_q || b_wait_q || r_wait_q)
      violation($sformatf(
                "incomplete drain: AW %0d leading W %0d awaiting AW %b B %0d R %0d",
                addresses.size(),
                leading_w.size(),
                awaiting_aw,
                replies.size(),
                reads.size()
                ));
  endfunction
  final begin
    int enable;
    if ($value$plusargs("axi_check_drain=%d", enable) && enable != 0 && reset_seen_q)
      check_drained();
  end

  // Queue operations are intentionally ordered within this one process.
  // Check offers against old history before admitting this edge's transfers.
  always @(posedge i_clk) begin
    if (reset_seen_q && reset_q && {i_awvalid, i_wvalid, i_bvalid, i_arvalid, i_rvalid} !== 5'b0)
      violation("VALID during reset or on reset release");
    if (i_rst) begin
      reset_seen_q <= 1'b1;
      reset_q <= 1'b1;
      aw_wait_q <= 1'b0;
      w_wait_q <= 1'b0;
      b_wait_q <= 1'b0;
      ar_wait_q <= 1'b0;
      r_wait_q <= 1'b0;
      reads.delete();
      replies.delete();
      exclusives.delete();
      addresses.delete();
      leading_w.delete();
      w_beat = 0;
      awaiting_aw = 1'b0;
    end else if (reset_seen_q) begin
      reset_q <= 1'b0;
      if ((^{
                i_awvalid,
                i_awready,
                i_wvalid,
                i_wready,
                i_bvalid,
                i_bready,
                i_arvalid,
                i_arready,
                i_rvalid,
                i_rready
              } === 1'bx))
        violation("unknown VALID or READY");
      if (aw_wait_q && !(i_awvalid && aw_q === aw))
        violation("AW withdrawn or changed before AWREADY");
      if (w_wait_q && !(i_wvalid && w_q === {i_wdata, i_wstrb, i_wlast}))
        violation("W withdrawn or changed before WREADY");
      if (b_wait_q && !(i_bvalid && b_q === {i_bid, i_bresp}))
        violation("B withdrawn or changed before BREADY");
      if (ar_wait_q && !(i_arvalid && ar_q === ar))
        violation("AR withdrawn or changed before ARREADY");
      if (r_wait_q && !(i_rvalid && r_q === {i_rid, i_rdata, i_rresp, i_rlast}))
        violation("R withdrawn or changed before RREADY");
      aw_wait_q <= i_awvalid && !i_awready;
      w_wait_q  <= i_wvalid && !i_wready;
      b_wait_q  <= i_bvalid && !i_bready;
      ar_wait_q <= i_arvalid && !i_arready;
      r_wait_q  <= i_rvalid && !i_rready;
      aw_q      <= aw;
      w_q       <= {i_wdata, i_wstrb, i_wlast};
      b_q       <= {i_bid, i_bresp};
      ar_q      <= ar;
      r_q       <= {i_rid, i_rdata, i_rresp, i_rlast};

      if (i_awvalid) begin
        check_address(aw, "AW");
        if (!aw_wait_q) record_address(aw, 1'b1);
        if (i_awlock && i_awready)
          $warning("axi_checker %0d: exclusive AW performed as a normal write", PORT);
      end
      if (i_arvalid) check_address(ar, "AR");
      if (i_wvalid) begin
        if ((^{i_wstrb, i_wlast} === 1'bx)) violation("unknown WSTRB or WLAST");
        check_data(i_wdata, i_wstrb, "W");
      end
      if (i_bvalid) begin
        if ((^{i_bid, i_bresp} === 1'bx)) violation("unknown B payload");
        check_b();
      end
      if (i_rvalid) begin
        if ((^{i_rid, i_rresp, i_rlast} === 1'bx)) violation("unknown R control");
        check_r();
      end
      if (i_arvalid && i_arready) begin
        if (i_arlock) begin
          $warning("axi_checker %0d: exclusive AR performed as a normal read", PORT);
          record_address(ar, 1'b0);
        end
        reads.push_back({ar, 8'd0, 3'b000});
      end
      if (i_awvalid || i_wvalid) writes();
    end
  end
`else
  /* verilator lint_off UNUSEDSIGNAL */
  logic unused;
  /* verilator lint_on UNUSEDSIGNAL */
  assign unused = ^{i_clk, i_rst};
`endif
`else
  /* verilator lint_off UNUSEDSIGNAL */
  logic unused;
  /* verilator lint_on UNUSEDSIGNAL */
  assign unused = ^{i_clk, i_rst};
`endif

endmodule : axi_checker
