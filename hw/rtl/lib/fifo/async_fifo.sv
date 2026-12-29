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
 * async_fifo: valid/ready FIFO between unrelated clocks.
 *
 * Gray-coded pointers cross through two-flop synchronizers (cdc_sync).
 * Storage is sdp_block_ram_dc, whose registered read feeds a two-entry skid
 * buffer. Reads issue only when the skid has room for the response one cycle
 * later. The head stays stable while i_ready is low. Words stay in order,
 * with none duplicated or skipped.
 *
 * A registered Gray decode adds one write-clock cycle to free-space credit
 * return. The synchronized read pointer never understates occupancy, so
 * o_ready cannot allow overflow. READY_MARGIN reserves unused entries:
 * pushes stop when RAM holds DEPTH - READY_MARGIN words.
 *
 * With DYNAMIC_LIMIT = 1, i_limit (write clock domain, clamped to DEPTH)
 * lowers that cap to i_limit - READY_MARGIN words; i_limit = DEPTH gives the
 * fixed-limit behavior. A change takes effect one write clock later.
 * Queued words can exceed a reduced cap. The writer waits for synchronized
 * occupancy to fall below it. With DYNAMIC_LIMIT = 0 the port is ignored.
 *
 * Resets are per side and synchronous in their domain. The write reset clears
 * the write pointer, the read-pointer synchronizer, and its decode; the read
 * reset clears the read pointer, the write-pointer synchronizer, the skid,
 * and any read in flight, so no old word can reappear. Both sides must be
 * reset for one overlapping window with no traffic, which the NIC's reset
 * controller sequences (a side that leaves reset first sees both pointers at
 * zero: empty).
 */
module async_fifo #(
    parameter int unsigned DATA_WIDTH = 68,
    parameter int unsigned DEPTH = 512,
    parameter int unsigned READY_MARGIN = 2,
    parameter bit DYNAMIC_LIMIT = 1'b0
) (
    // Write side.
    input  logic                   i_clk,
    input  logic                   i_rst,
    input  logic [$clog2(DEPTH):0] i_limit,
    input  logic [ DATA_WIDTH-1:0] i_data,
    input  logic                   i_valid,
    output logic                   o_ready,
    // The write side's view of the occupancy (conservative: the read pointer lags).
    output logic [$clog2(DEPTH):0] o_occupancy,
    // Read side.
    input  logic                   o_clk,
    input  logic                   o_rst,
    output logic [ DATA_WIDTH-1:0] o_data,
    output logic                   o_valid,
    input  logic                   i_ready
);
  localparam int unsigned AddrBits = $clog2(DEPTH);
  localparam int unsigned PtrBits  = AddrBits + 1;

  initial begin
    if ((1 << AddrBits) != DEPTH) $fatal(1, "async_fifo: DEPTH must be a power of two");
    if (DEPTH < 4) $fatal(1, "async_fifo: DEPTH must be >= 4");
    if (READY_MARGIN + 1 >= DEPTH) $fatal(1, "async_fifo: READY_MARGIN too large");
  end

  function automatic logic [PtrBits-1:0] bin2gray(input logic [PtrBits-1:0] b);
    bin2gray = b ^ (b >> 1);
  endfunction

  function automatic logic [PtrBits-1:0] gray2bin(input logic [PtrBits-1:0] g);
    logic [PtrBits-1:0] b;
    b[PtrBits-1] = g[PtrBits-1];
    for (int i = int'(PtrBits) - 2; i >= 0; i--) b[i] = b[i+1] ^ g[i];
    gray2bin = b;
  endfunction

  // ---- write side ------------------------------------------------------------
  logic [PtrBits-1:0] wptr_bin_q, wptr_gray_q;
  logic [PtrBits-1:0] rptr_bin_q, rptr_gray_q;
  logic [PtrBits-1:0] rptr_gray_w, rptr_bin_w;
  cdc_sync #(
      .WIDTH(PtrBits)
  ) sync_rptr (
      .i_clk  (i_clk),
      .i_rst  (i_rst),
      .i_async(rptr_gray_q),
      .o_sync (rptr_gray_w)
  );
  always_ff @(posedge i_clk) begin
    if (i_rst) rptr_bin_w <= '0;
    else rptr_bin_w <= gray2bin(rptr_gray_w);
  end
  logic [PtrBits-1:0] occupancy_w;
  assign occupancy_w = wptr_bin_q - rptr_bin_w;
  assign o_occupancy = occupancy_w;
  // The occupancy at which the writer stops.
  logic [PtrBits-1:0] stop_at;
  if (DYNAMIC_LIMIT) begin : gen_limit
    logic [PtrBits-1:0] stop_at_q;
    // No reset: the cap follows i_limit, which the caller holds valid through the reset.
    always_ff @(posedge i_clk) begin
      if (i_limit >= PtrBits'(DEPTH)) begin
        stop_at_q <= PtrBits'(DEPTH - READY_MARGIN);
      end else if (i_limit > PtrBits'(READY_MARGIN)) begin
        stop_at_q <= i_limit - PtrBits'(READY_MARGIN);
      end else begin
        stop_at_q <= '0;
      end
    end
    assign stop_at = stop_at_q;
  end else begin : gen_fixed_limit
    logic limit_unused;
    assign limit_unused = |i_limit;
    assign stop_at = PtrBits'(DEPTH - READY_MARGIN);
  end
  // The writer need not take this reset.
  assign o_ready = !i_rst && (occupancy_w < stop_at);
  logic push;
  assign push = i_valid && o_ready;
  logic [PtrBits-1:0] wptr_next;
  assign wptr_next = wptr_bin_q + 1'b1;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      wptr_bin_q  <= '0;
      wptr_gray_q <= '0;
    end else if (push) begin
      wptr_bin_q  <= wptr_next;
      wptr_gray_q <= bin2gray(wptr_next);
    end
  end

  // ---- storage -----------------------------------------------------------------
  logic [DATA_WIDTH-1:0] ram_rdata;
  sdp_block_ram_dc #(
      .ADDR_WIDTH(AddrBits),
      .DATA_WIDTH(DATA_WIDTH)
  ) storage (
      .i_write_clock  (i_clk),
      .i_read_clock   (o_clk),
      .i_write_enable (push),
      .i_write_address(wptr_bin_q[AddrBits-1:0]),
      .i_read_address (rptr_bin_q[AddrBits-1:0]),
      .i_write_data   (i_data),
      .o_read_data    (ram_rdata)
  );

  // ---- read side -------------------------------------------------------------
  logic [PtrBits-1:0] wptr_gray_r, wptr_bin_r;
  cdc_sync #(
      .WIDTH(PtrBits)
  ) sync_wptr (
      .i_clk  (o_clk),
      .i_rst  (o_rst),
      .i_async(wptr_gray_q),
      .o_sync (wptr_gray_r)
  );
  assign wptr_bin_r = gray2bin(wptr_gray_r);
  logic empty;
  assign empty = (rptr_bin_q == wptr_bin_r);

  // Output skid: entry 0 is the head (o_data), entry 1 the tail. A read
  // issued this cycle lands one cycle later (rd_issued_q), and is issued
  // only when the skid will have room for it.
  logic [1:0] skid_valid_q;
  logic [DATA_WIDTH-1:0] skid_data_q[2];
  logic rd_issued_q;
  logic [1:0] skid_count;
  assign skid_count = {1'b0, skid_valid_q[0]} + {1'b0, skid_valid_q[1]};
  logic rd_issue, pop;
  assign rd_issue = !empty && ((skid_count + {1'b0, rd_issued_q}) < 2'd2);
  assign pop = skid_valid_q[0] && i_ready;

  logic [1:0] skid_valid_n;
  logic [DATA_WIDTH-1:0] skid_data_n[2];
  always_comb begin
    skid_valid_n = skid_valid_q;
    skid_data_n  = skid_data_q;
    if (pop) begin
      skid_valid_n[0] = skid_valid_q[1];
      skid_data_n[0]  = skid_data_q[1];
      skid_valid_n[1] = 1'b0;
    end
    if (rd_issued_q) begin
      if (!skid_valid_n[0]) begin
        skid_valid_n[0] = 1'b1;
        skid_data_n[0]  = ram_rdata;
      end else begin
        skid_valid_n[1] = 1'b1;
        skid_data_n[1]  = ram_rdata;
      end
    end
  end

  logic [PtrBits-1:0] rptr_next;
  assign rptr_next = rptr_bin_q + 1'b1;
  always_ff @(posedge o_clk) begin
    if (o_rst) begin
      rptr_bin_q   <= '0;
      rptr_gray_q  <= '0;
      rd_issued_q  <= 1'b0;
      skid_valid_q <= '0;
    end else begin
      rd_issued_q  <= rd_issue;
      skid_valid_q <= skid_valid_n;
      skid_data_q  <= skid_data_n;
      if (rd_issue) begin
        rptr_bin_q  <= rptr_next;
        rptr_gray_q <= bin2gray(rptr_next);
      end
    end
  end
  assign o_valid = skid_valid_q[0];
  assign o_data  = skid_data_q[0];

`ifndef SYNTHESIS
`ifndef FORMAL
  logic read_reset_seen_q = 1'b0;
  always_ff @(posedge o_clk) if (o_rst) read_reset_seen_q <= 1'b1;

  always_ff @(posedge o_clk) begin
    if (read_reset_seen_q && !o_rst && rd_issued_q && (skid_count == 2'd2) && !pop)
`ifdef FROST_SIM_ASSERTIONS
      assert (1'b0) else
`endif
      $error("async_fifo: read arrived with no skid room");
  end
`endif
`endif
`ifdef FORMAL
  // Bounded proof under free-running unrelated clocks (sby: multiclock on).
  // Models the documented overlapping-reset contract without requiring
  // simultaneous assertion: either side may assert reset first (matching the
  // NIC's registered TX/RX reset skew). Once a reset episode begins, asserted
  // resets stay high until both overlap and both clocks have observed at least
  // one reset edge during that overlap, after which i_rst and o_rst may
  // release independently.
  logic f_init_done = 1'b0;
  logic f_prev_i_clk = 1'b0;
  logic f_prev_o_clk = 1'b0;
  logic f_prev_i_rst = 1'b0;
  logic f_prev_o_rst = 1'b0;
  logic f_in_rst_ep = 1'b1;
  logic f_w_rst_ticked = 1'b0;
  logic f_r_rst_ticked = 1'b0;
  logic f_saw_delivered = 1'b0;
  logic f_saw_runtime_rst = 1'b0;
  logic f_saw_wr_first_skew = 1'b0;
  logic f_saw_rd_first_skew = 1'b0;
  logic f_seen, f_delivered;
  wire  f_i_clk_rose = f_init_done && !f_prev_i_clk && i_clk;
  wire  f_o_clk_rose = f_init_done && !f_prev_o_clk && o_clk;
  wire  f_new_rst = f_init_done && !f_in_rst_ep &&
      ((i_rst && !f_prev_i_rst) || (o_rst && !f_prev_o_rst));
  wire  f_in_overlap = f_init_done && f_prev_i_rst && f_prev_o_rst;
  wire  f_w_tick_next = f_w_rst_ticked || (f_in_overlap && f_i_clk_rose);
  wire  f_r_tick_next = f_r_rst_ticked || (f_in_overlap && f_o_clk_rose);
  wire  f_rst_ready = f_init_done && !f_in_rst_ep && !f_new_rst;

  always @($global_clock) begin
    f_init_done  <= 1'b1;
    f_prev_i_clk <= i_clk;
    f_prev_o_clk <= o_clk;
    f_prev_i_rst <= i_rst;
    f_prev_o_rst <= o_rst;
    if (!f_init_done) begin
      f_in_rst_ep    <= 1'b1;
      f_w_rst_ticked <= 1'b0;
      f_r_rst_ticked <= 1'b0;
    end else if (f_new_rst) begin
      // Require both domains to observe a reset edge during an overlapping
      // reset window before either side may release.
      f_in_rst_ep    <= 1'b1;
      f_w_rst_ticked <= 1'b0;
      f_r_rst_ticked <= 1'b0;
    end else if (f_in_rst_ep) begin
      f_w_rst_ticked <= f_w_tick_next;
      f_r_rst_ticked <= f_r_tick_next;
      if (f_w_tick_next && f_r_tick_next) f_in_rst_ep <= 1'b0;
    end
    if (f_rst_ready && f_delivered) f_saw_delivered <= 1'b1;
    if (f_saw_delivered && f_new_rst) f_saw_runtime_rst <= 1'b1;
    if (f_saw_delivered && (f_new_rst || f_in_rst_ep) && i_rst && !o_rst)
      f_saw_wr_first_skew <= 1'b1;
    if (f_saw_delivered && (f_new_rst || f_in_rst_ep) && !i_rst && o_rst)
      f_saw_rd_first_skew <= 1'b1;
  end

  always_comb begin
    if (f_init_done && f_in_rst_ep) begin
      if (f_prev_i_rst) assume (i_rst);
      if (f_prev_o_rst) assume (o_rst);
    end
  end

  logic [PtrBits-1:0] f_occupancy;
  assign f_occupancy = wptr_bin_q - rptr_bin_q;
  // Any ceiling includes the constant setting at that ceiling. Changes
  // below it can leave earlier words above a newly lowered threshold.
  (* anyconst *) logic [PtrBits-1:0] f_limit;
  logic [PtrBits-1:0] f_sampled_limit;
  always @(posedge i_clk) f_sampled_limit <= i_limit;
  always_comb begin
    if (DYNAMIC_LIMIT) begin
      assume (f_limit > PtrBits'(READY_MARGIN) && f_limit <= PtrBits'(DEPTH));
      assume (i_limit > PtrBits'(READY_MARGIN) && i_limit <= f_limit);
    end
  end
  if (DYNAMIC_LIMIT) begin : gen_limit_check
    always_comb begin
      if (f_rst_ready)
        f_limit_respected : assert (occupancy_w <= f_limit - PtrBits'(READY_MARGIN));
    end
  end
  // Use the previous write-edge sample, including during a change.
  wire [PtrBits-1:0] f_cap = DYNAMIC_LIMIT ? f_sampled_limit : PtrBits'(DEPTH);
  always_comb begin
    if (f_rst_ready) begin
      p_limit_ready : assert (o_ready == (!i_rst && occupancy_w < f_cap - PtrBits'(READY_MARGIN)));
      // Never more words in the RAM than it holds, never a read of an
      // empty RAM (the synchronized write pointer only lags the true one).
      f_occupancy_bound : assert (f_occupancy <= PtrBits'(DEPTH));
      // Delayed credit may stall a writer, but must never overstate free
      // space or allow a write to consume the reserved ready margin.
      f_credit_is_conservative : assert (occupancy_w >= f_occupancy);
      f_ready_margin : assert (occupancy_w <= PtrBits'(DEPTH - READY_MARGIN));
      f_no_underflow : assert (!(rd_issue && (wptr_bin_q == rptr_bin_q)));
      // Gray codes always decode back to the binary pointers.
      f_wgray : assert (wptr_gray_q == bin2gray(wptr_bin_q));
      f_rgray : assert (rptr_gray_q == bin2gray(rptr_bin_q));
      // The skid never holds a tail without a head.
      f_skid_shape : assert (!(skid_valid_q[1] && !skid_valid_q[0]));
    end
  end

  // Watched word: the f_watch-th word pushed must be the f_watch-th word
  // popped, with its data intact.
  (* anyconst *) logic [PtrBits-1:0] f_watch;
  logic [PtrBits-1:0] f_pushes, f_pops;
  logic [DATA_WIDTH-1:0] f_data;
  initial begin
    f_pushes = '0;
    f_pops = '0;
    f_seen = 1'b0;
    f_delivered = 1'b0;
  end
  always @(posedge i_clk) begin
    if (i_rst) begin
      f_pushes <= '0;
      f_seen   <= 1'b0;
    end else if (push) begin
      f_pushes <= f_pushes + 1'b1;
      if (f_pushes == f_watch) begin
        f_seen <= 1'b1;
        f_data <= i_data;
      end
    end
  end
  always @(posedge o_clk) begin
    if (o_rst) begin
      f_pops      <= '0;
      f_delivered <= 1'b0;
    end else if (pop) begin
      f_pops <= f_pops + 1'b1;
      if (f_pops == f_watch) begin
        f_delivered <= 1'b1;
        if (f_rst_ready) begin
          f_watched_word_in_order : assert (f_seen);
          f_watched_word_intact : assert (o_data == f_data);
        end
      end
    end
  end
  always_comb begin
    if (f_rst_ready) begin
      f_pops_never_lead :
      assert (f_pops - f_pushes == '0 || f_pushes - f_pops <= PtrBits'(DEPTH + 2));
    end
  end
  always @(posedge i_clk) begin
    if (f_rst_ready) begin
      cover_staggered_reset_push : cover (!i_rst && o_rst && push);
      cover_full_and_stalled :
      cover (!i_rst && !o_rst && i_valid && !o_ready &&
             (!DYNAMIC_LIMIT || f_sampled_limit == PtrBits'(DEPTH)) &&
             f_occupancy == PtrBits'(DEPTH - READY_MARGIN));
    end
  end
  always @(posedge o_clk) begin
    if (f_rst_ready && !o_rst) begin
      cover_watched_delivered : cover (f_delivered);
      cover_staggered_reset_read_first : cover (i_rst && !o_rst);
      cover_wrap_watched_delivered : cover (f_delivered && (f_watch >= PtrBits'(DEPTH)));
      cover_skid_full : cover (&skid_valid_q);
      cover_runtime_reset_recovery : cover (f_saw_runtime_rst && f_delivered);
      cover_staggered_assert_wr_first : cover (f_saw_wr_first_skew && f_delivered);
      cover_staggered_assert_rd_first : cover (f_saw_rd_first_skew && f_delivered);
    end
  end
  if (DYNAMIC_LIMIT) begin : g_limit_cover
    always @(posedge i_clk) begin
      if (f_rst_ready && !i_rst && !o_rst && i_valid && !o_ready) begin
        cover_limit_and_stalled :
        cover (f_limit < PtrBits'(DEPTH) && f_sampled_limit == f_limit &&
               f_occupancy == f_limit - PtrBits'(READY_MARGIN));
        // A write at the old cap can leave more than the new allowance
        // in RAM. Refuse the next word on the first edge with that cap.
        cover_limit_lowered :
        cover ($past(f_rst_ready && !i_rst && !o_rst && push && i_limit < f_sampled_limit) &&
               i_limit == f_sampled_limit &&
               f_occupancy > f_sampled_limit - PtrBits'(READY_MARGIN));
      end
    end
  end
`endif
endmodule : async_fifo
