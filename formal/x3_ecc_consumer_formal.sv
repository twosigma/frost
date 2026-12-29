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

// Single outstanding Lite peer. Either write half may arrive first. Once
// both arrive, apply maintenance independently of when (or how) B returns.
module x3_ecc_consumer_formal (
    input logic clk,
    cancel,
    reset,
    arready,
    awready,
    wready,
    respond,
    input logic [1:0] resp,
    input logic inject_ce,
    inject_ue,
    clear,
    input logic [7:0] count,
    input logic [31:0] capture
);
  logic started = 0;
  wire  rst = !started || cancel;
  wire  consumer = !started || reset;
  logic ar, aw, w, rr, br, active, poll, ce, ca, ue, ua;
  logic [31:0] araddr, awaddr, data;
  logic [3:0] strb;
  logic [7:0] delta;
  logic [63:0] ce_addr, ue_addr, mmio;
  logic rd, have_aw, have_w, applied;
  logic [11:0] offset;
  logic [1:0] status;
  logic [7:0] cnt;
  wire rv = rd && respond;
  wire bv = applied && respond;
  wire [31:0] rdata = offset == 8 ? 1 : offset == 0 ? 32'(status) :
      offset == 12 ? 32'(cnt) : capture;
  wire error = resp != 2'b00;

  x3_ecc_consumer dut (
      .i_clk(clk),
      .i_rst(rst),
      .i_consumer_rst(consumer),
      .i_enable(1'b1),
      .i_wr_en(1'b0),
      .i_wr_offset('0),
      .i_wr_data('0),
      .i_rd_offset(8'h10),
      .o_rd_pair(mmio),
      .o_irq(),
      .o_awvalid(aw),
      .i_awready(awready),
      .o_awaddr(awaddr),
      .o_wvalid(w),
      .i_wready(wready),
      .o_wdata(data),
      .o_wstrb(strb),
      .i_bvalid(bv),
      .o_bready(br),
      .i_bresp(resp),
      .o_arvalid(ar),
      .i_arready(arready),
      .o_araddr(araddr),
      .i_rvalid(rv),
      .o_rready(rr),
      .i_rdata(rdata),
      .i_rresp(resp),
      .o_active(active),
      .o_poll(poll),
      .o_ce_valid(ce),
      .o_ce_count(delta),
      .o_ce_addr_valid(ca),
      .o_ce_addr(ce_addr),
      .o_ue_valid(ue),
      .o_ue_addr_valid(ua),
      .o_ue_addr(ue_addr)
  );

  always_ff @(posedge clk) begin
    started <= 1;
    if (rst) begin
      rd <= 0;
      have_aw <= 0;
      have_w <= 0;
      applied <= 0;
      status <= 0;
      cnt <= 0;
    end else begin
      status <= (clear ? 2'b0 : status) | {inject_ce, inject_ue};
      if (clear || inject_ce) cnt <= count;
      if (ar && arready) begin
        rd <= 1;
        offset <= araddr[11:0];
      end
      if (rv) rd <= 0;
      if (aw && awready) begin
        have_aw <= 1;
        offset  <= awaddr[11:0];
      end
      if (w && wready) have_w <= 1;
      if (have_aw && have_w && !applied) begin
        applied <= 1;
        if (offset == 0) status <= status & 1;
        else cnt <= 1;
      end
      if (bv) begin
        have_aw <= 0;
        have_w  <= 0;
        applied <= 0;
      end
    end
  end

  // Score successful response fields until a terminal response. No
  // assumption on response latency, reset spacing or eventual acceptance.
  logic sampled, counted, seen, high, fresh, ce_flag, ce_done, ue_done;
  logic [7:0] baseline, saved, increase;
  logic [1:0] half;
  logic [31:0] hi, lo, hi2;
  logic valid_ce, valid_ue, terminal, failed;
  wire matching = hi == hi2 && lo == capture && |hi[31:24];
  wire accept = terminal && !consumer && !rst;
  always_ff @(posedge clk) begin
    if (rst || accept) begin
      sampled <= 0;
      counted <= 0;
      high <= 0;
      fresh <= 0;
      ce_flag <= 0;
      ce_done <= 0;
      ue_done <= 0;
      valid_ce <= 0;
      valid_ue <= 0;
      half <= 0;
      terminal <= 0;
      failed <= 0;
    end else if ((rv || bv) && error) begin
      failed   <= 1;
      terminal <= 1;
    end else if (rv) begin
      case (offset)
        0: begin
          sampled <= 1;
          high <= status[0];
          fresh <= status[0] && (!seen || consumer);
          ce_flag <= status[1];
        end
        12: begin
          counted <= 1;
          saved <= cnt;
          increase <= cnt < baseline ? cnt : cnt - baseline;
          terminal <= !ce_flag && !fresh && !cnt[7];
        end
        8: ;
        default: begin
          half <= half + 1'b1;
          unique case (half)
            0: hi <= capture;
            1: lo <= capture;
            2: hi2 <= capture;
            3:
            if (offset[9]) begin
              ue_done  <= 1;
              valid_ue <= matching;
              terminal <= !saved[7];
            end else begin
              ce_done  <= 1;
              valid_ce <= matching;
            end
          endcase
        end
      endcase
    end else if (bv) terminal <= offset == 12 || (!fresh && !saved[7]);

    if (rst) baseline <= 0;
    else if (!error && offset == 12 && (rv || bv)) baseline <= bv ? 1 : cnt;
    if (rst || consumer) seen <= 0;
    else if (accept) seen <= high && (seen || fresh);

    if (started && !rst) begin
      if (!$past(rst)) begin
        if ($past(ar && !arready)) assert (ar && $stable(araddr));
        if ($past(aw && !awready)) assert (aw && $stable(awaddr));
        if ($past(w && !wready)) assert (w && $stable({data, strb}));
      end
      assert (rr && br && !(ar && (rd || have_aw || have_w)));
      assert (!(aw && (have_aw || rd)) && !(w && (have_w || rd)));
      if (aw || w) begin
        assert (sampled && counted && (!ce_flag || ce_done) && delta == increase);
        assert (strb == 15 && ((data == 2 && awaddr == 'h40000000 && ce_done) ||
            (data == 1 && awaddr == 'h4000000c && saved[7] && (!fresh || ue_done))));
      end
      if (counted) assert (delta == increase);
      if (terminal) assert (!(ar || aw || w));
      assert (poll == (accept && !failed));
      assert (ce == (accept && counted && increase != 0));
      assert (ca == (accept && valid_ce));
      assert (ue == (accept && (fresh || (failed && high && !seen))));
      assert (ua == (ue && valid_ue));
      if (failed) assert (!active);
    end
    if (started && $past(consumer)) assert (mmio == 0);
    if (started && $past(ue && !consumer && mmio[63:32] == 0)) assert (mmio[63:32] == 1);
    cover (poll && ue && ca && ua && ce && saved == 255);
    cover (accept && failed && ce && ue && !fresh);
    cover (applied && consumer && offset == 12 && cnt == 1 && !respond);
    cover (have_aw && !have_w && consumer);
    cover (have_w && !have_aw && consumer);
    cover (started && $past(terminal && consumer && !rst) && ue && mmio == 0);
    cover (poll && !ce && baseline == 1 && saved == 1);
    // A successful terminal response can be held and then cancelled
    // before it reaches the consumer. No poll pulse may escape.
    c_cancel_held :
    cover (started && $past(
        terminal && !failed && consumer && !rst
    ) && terminal && cancel && !consumer && !poll);
  end
endmodule
