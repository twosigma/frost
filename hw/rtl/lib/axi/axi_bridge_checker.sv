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
module axi_bridge_checker #(
    parameter int unsigned ADDR_WIDTH = 64,
    parameter int unsigned DATA_WIDTH = 256,
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned ID_WIDTH = 5,
    parameter int unsigned LINE_ADDR_WIDTH = 32,
    parameter int unsigned LINE_ID_BITS = 3,
    parameter logic [63:0] REGION_BASE = 64'h8000_0000,
    parameter logic [63:0] REGION_BYTES = 64'h4000_0000
) (
    input logic                       i_clk,
    input logic                       i_rst,
    input logic                       i_axi_awvalid,
    input logic                       o_axi_awready,
    input logic [       ID_WIDTH-1:0] i_axi_awid,
    input logic [     ADDR_WIDTH-1:0] i_axi_awaddr,
    input logic [                7:0] i_axi_awlen,
    input logic [                2:0] i_axi_awsize,
    input logic [                1:0] i_axi_awburst,
    input logic                       i_axi_wvalid,
    input logic                       o_axi_wready,
    input logic [     DATA_WIDTH-1:0] i_axi_wdata,
    input logic [   DATA_WIDTH/8-1:0] i_axi_wstrb,
    input logic                       o_axi_bvalid,
    input logic                       i_axi_bready,
    input logic [       ID_WIDTH-1:0] o_axi_bid,
    input logic [                1:0] o_axi_bresp,
    input logic                       i_axi_arvalid,
    input logic                       o_axi_arready,
    input logic [       ID_WIDTH-1:0] i_axi_arid,
    input logic [     ADDR_WIDTH-1:0] i_axi_araddr,
    input logic [                7:0] i_axi_arlen,
    input logic [                2:0] i_axi_arsize,
    input logic [                1:0] i_axi_arburst,
    input logic                       o_axi_rvalid,
    input logic                       i_axi_rready,
    input logic [       ID_WIDTH-1:0] o_axi_rid,
    input logic [     DATA_WIDTH-1:0] o_axi_rdata,
    input logic [                1:0] o_axi_rresp,
    input logic                       o_axi_rlast,
    input logic                       o_line_req_valid,
    input logic                       i_line_req_ready,
    input logic                       o_line_req_write,
    input logic [LINE_ADDR_WIDTH-1:0] o_line_req_addr,
    input logic [   8*LINE_BYTES-1:0] o_line_req_wdata,
    input logic [     LINE_BYTES-1:0] o_line_req_wstrb,
    input logic [   LINE_ID_BITS-1:0] o_line_req_id,
    input logic                       i_line_resp_valid,
    input logic [   LINE_ID_BITS-1:0] i_line_resp_id,
    input logic [   8*LINE_BYTES-1:0] i_line_resp_rdata,
    input logic                       i_line_resp_error
);
  // Bridge contract, separate from generic AXI rules. Compare both
  // interfaces, including in the bridge's own clock domain after a CDC.
  localparam int unsigned BusBytes = DATA_WIDTH / 8;
  localparam int unsigned LineOffsetMask = LINE_BYTES - 1;
  typedef logic [LINE_ADDR_WIDTH-1:0] line_addr_t;
  typedef struct packed {
    logic [ID_WIDTH-1:0] id;
    logic [ADDR_WIDTH-1:0] start;
    logic [7:0] len;
    logic [2:0] size;
    logic [1:0] burst;
  } burst_t;
  typedef struct packed {
    line_addr_t addr;
    logic [LINE_BYTES*8-1:0] data;
    logic [LINE_BYTES-1:0] strb;
    logic [LINE_ID_BITS-1:0] tag;
    logic [1:0] status;
    logic sent, done, last;
  } segment_t;

  burst_t aw[$], ar[$];
  segment_t writes[$], reads[$], assembly;
  int unsigned w_beat, r_beat;
  logic armed = 1'b0;

  // Only a closed memory bench can assume the absence of CPU stores.
  // In that mode the backing model orders reads and writes at line issue.
  int check_memory;
  segment_t memory[line_addr_t];
  initial begin
    if (!$value$plusargs("axi_check_memory=%d", check_memory)) check_memory = 0;
  end

  task automatic violation(input string message);
`ifdef FROST_SIM_ASSERTIONS
    assert (1'b0)
    else $error("axi_checker bridge: %s", message);
`else
    $error("axi_checker bridge: %s", message);
`endif
  endtask

  // Use the original start and ordinal, independently of the bridge's
  // running address. Return an error segment for a rejected burst.
  function automatic logic [1:0] status(input burst_t ax);
    int unsigned step, count, start;
    step  = 1 << ax.size;
    count = 32'(ax.len) + 1;
    start = 32'(ax.start[11:0]);
    if (step > BusBytes || ax.burst == 3 || (ax.burst == 0 && count > 16) ||
        (ax.burst == 1 && (start / step + count) * step > 4096) ||
        (ax.burst == 2 && (start % step != 0 || count < 2 || count > 16 ||
                           (count & (count - 1)) != 0)))
      return 2'b10;
    if (65'(ax.start) < 65'(REGION_BASE) || 65'(ax.start) >= 65'(REGION_BASE) + 65'(REGION_BYTES))
      return 2'b11;
    return 2'b00;
  endfunction

  function automatic line_addr_t address(input burst_t ax, input int unsigned beat);
    int unsigned step, span, offset;
    step   = 1 << ax.size;
    span   = step * (32'(ax.len) + 1);
    offset = 32'(ax.start[11:0]);
    if (beat != 0 && ax.burst == 1) offset = (offset / step + beat) * step;
    if (ax.burst == 2) offset = offset / span * span + (offset + beat * step) % span;
    return (line_addr_t'(ax.start) & ~line_addr_t'(4095)) | line_addr_t'(offset);
  endfunction

  function automatic line_addr_t line(input burst_t ax, input int unsigned beat);
    return address(ax, beat) & ~line_addr_t'(LineOffsetMask);
  endfunction

  function automatic logic boundary(input burst_t ax, input int unsigned beat);
    return beat == 32'(ax.len) || BusBytes == LINE_BYTES || line(ax, beat) != line(ax, beat + 1);
  endfunction

  task automatic accept_read(input burst_t ax);
    segment_t seg;
    ar.push_back(ax);
    seg = '0;
    seg.status = status(ax);
    seg.done = seg.status != 0;
    for (int unsigned beat = 0; beat <= 32'(ax.len); beat++) begin
      if (boundary(ax, beat)) begin
        seg.addr = line(ax, beat);
        seg.last = beat == 32'(ax.len);
        reads.push_back(seg);
      end
    end
  endtask

  // Only the head write not yet fully supplied can consume W. Preserve
  // the older bytes in a narrow segment unless a later strobe replaces them.
  burst_t waiting_w[$];
  task automatic accept_write;
    burst_t ax;
    int unsigned first, limit;
    if (waiting_w.size() == 0) violation("bridge took W before AW");
    else begin
      ax = waiting_w[0];
      first = 32'(address(ax, w_beat)) % LINE_BYTES;
      limit = ((first >> ax.size) + 1) << ax.size;
      for (int unsigned b = first; b < limit && b < LINE_BYTES; b++) begin
        if (i_axi_wstrb[b%BusBytes]) begin
          assembly.strb[b] = 1'b1;
          assembly.data[8*b+:8] = i_axi_wdata[8*(b%BusBytes)+:8];
        end
      end
      if (boundary(ax, w_beat)) begin
        assembly.addr   = line(ax, w_beat);
        assembly.status = status(ax);
        assembly.last   = w_beat == 32'(ax.len);
        assembly.done   = assembly.status != 0 || assembly.strb == '0;
        writes.push_back(assembly);
        assembly = '0;
      end
      if (w_beat == 32'(ax.len)) begin
        waiting_w.delete(0);
        w_beat = 0;
      end else w_beat++;
    end
  endtask

  task automatic request;
    segment_t seg, previous;
    int index;
    index = -1;
    if (o_line_req_write) begin
      for (int n = 0; n < writes.size() && index < 0; n++)
      if (!writes[n].sent && !writes[n].done) index = n;
      if (index >= 0) seg = writes[index];
    end else begin
      for (int n = 0; n < reads.size() && index < 0; n++)
      if (!reads[n].sent && !reads[n].done) index = n;
      if (index >= 0) seg = reads[index];
    end
    if (index < 0) violation("unexpected line request");
    else begin
      if (seg.addr !== o_line_req_addr)
        violation($sformatf("line address %h expected %h", o_line_req_addr, seg.addr));
      if (o_line_req_write) begin
        if (o_line_req_wstrb !== seg.strb) violation("line strobe mismatch");
        for (int b = 0; b < int'(LINE_BYTES); b++)
        if (seg.strb[b] && o_line_req_wdata[8*b+:8] !== seg.data[8*b+:8])
          violation($sformatf("line write order/data mismatch at %h byte %0d", seg.addr, b));
      end
      if (i_line_req_ready) begin
        seg.sent = 1'b1;
        seg.tag  = o_line_req_id;
        if (check_memory != 0) begin
          previous = '0;
          if (memory.exists(seg.addr) != 0) previous = memory[seg.addr];
          if (o_line_req_write) begin
            for (int b = 0; b < int'(LINE_BYTES); b++)
            if (seg.strb[b]) previous.data[8*b+:8] = seg.data[8*b+:8];
            previous.strb |= seg.strb;
            memory[seg.addr] = previous;
          end else begin
            seg.data = previous.data;
            seg.strb = previous.strb;
          end
        end
        if (o_line_req_write) writes[index] = seg;
        else reads[index] = seg;
      end
    end
  endtask

  task automatic response;
    int matches_found;
    matches_found = 0;
    for (int n = 0; n < writes.size(); n++) begin
      if (writes[n].sent && !writes[n].done && writes[n].tag == i_line_resp_id) begin
        matches_found++;
        writes[n].done = 1'b1;
        if (i_line_resp_error) writes[n].status = 2'b10;
      end
    end
    for (int n = 0; n < reads.size(); n++) begin
      if (reads[n].sent && !reads[n].done && reads[n].tag == i_line_resp_id) begin
        matches_found++;
        if (check_memory != 0 && !i_line_resp_error)
          for (int b = 0; b < int'(LINE_BYTES); b++)
          if (reads[n].strb[b] && reads[n].data[8*b+:8] !== i_line_resp_rdata[8*b+:8])
            violation($sformatf("stale line read at %h byte %0d", reads[n].addr, b));
        reads[n].done = 1'b1;
        reads[n].data = i_line_resp_rdata;
        if (i_line_resp_error) reads[n].status = 2'b10;
      end
    end
    if (matches_found != 1) violation($sformatf("unmatched line reply %h", i_line_resp_id));
  endtask

  // The bridge presents B as soon as the head burst's final W and all
  // its line replies have transferred, independently of BREADY.
  task automatic check_b;
    int count;
    logic last;
    logic [1:0] code;
    count = 0;
    code  = 0;
    last  = 1'b0;
    while (count < writes.size() && !last) begin
      if (!writes[count].done) begin
        if (o_axi_bvalid) violation("B before all line replies");
        return;
      end
      code |= writes[count].status;
      last = writes[count].last;
      count++;
    end
    if (!last || aw.size() == 0) begin
      if (o_axi_bvalid) violation("B before completed write burst");
    end else if (!o_axi_bvalid) violation("available B withheld");
    else begin
      if (o_axi_bid !== aw[0].id || o_axi_bresp !== code)
        violation(
            $sformatf(
            "B order/status id %h resp %b expected %h %b", o_axi_bid, o_axi_bresp, aw[0].id, code));
      if (i_axi_bready) begin
        aw.delete(0);
        repeat (count) writes.delete(0);
      end
    end
  endtask

  task automatic check_r;
    int unsigned word;
    logic last;
    if (reads.size() == 0 || !reads[0].done) violation("R before matching line reply");
    else begin
      word = (32'(address(ar[0], r_beat)) % LINE_BYTES) / BusBytes;
      last = r_beat == 32'(ar[0].len);
      if (o_axi_rid !== ar[0].id || o_axi_rlast !== last || o_axi_rresp !== reads[0].status)
        violation($sformatf(
                  "R order/status id %h resp %b expected %h %b",
                  o_axi_rid,
                  o_axi_rresp,
                  ar[0].id,
                  reads[0].status
                  ));
      if (o_axi_rdata !== reads[0].data[DATA_WIDTH*word+:DATA_WIDTH])
        violation($sformatf("R data mismatch id %h beat %0d", o_axi_rid, r_beat));
      if (i_axi_rready) begin
        if (boundary(ar[0], r_beat)) reads.delete(0);
        if (last) begin
          ar.delete(0);
          r_beat = 0;
        end else r_beat++;
      end
    end
  endtask

  always @(posedge i_clk) begin
    if (i_rst) begin
      armed <= 1'b1;
      aw.delete();
      ar.delete();
      waiting_w.delete();
      writes.delete();
      reads.delete();
      memory.delete();
      w_beat   = 0;
      r_beat   = 0;
      assembly = '0;
    end else if (armed) begin
      if (o_axi_bvalid || writes.size() != 0) check_b();
      if (o_axi_rvalid) check_r();
      // A returned head line is visible immediately. Rejected reads
      // have no line reply to time the internal error segment against.
      else if (reads.size() != 0 && reads[0].sent && reads[0].done)
        violation("available R withheld");
      if (i_line_resp_valid) response();
      if (o_line_req_valid) request();
      if (i_axi_wvalid && o_axi_wready) accept_write();
      if (i_axi_awvalid && o_axi_awready) begin
        aw.push_back({i_axi_awid, i_axi_awaddr, i_axi_awlen, i_axi_awsize, i_axi_awburst});
        waiting_w.push_back(aw[aw.size()-1]);
      end
      if (i_axi_arvalid && o_axi_arready)
        accept_read({i_axi_arid, i_axi_araddr, i_axi_arlen, i_axi_arsize, i_axi_arburst});
    end
  end
endmodule : axi_bridge_checker
`endif
`endif
