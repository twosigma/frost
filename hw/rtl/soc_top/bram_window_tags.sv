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
 *    Copyright (c) 2026 John Goodacre.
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
 * bram_window_tags: capability tags of the uncached BRAM window.
 *
 * One tag bit per 16-byte granule of the window, beside the data BRAM and on
 * the clock of its CPU port. An RVY build keeps a tag for every granule of
 * the window so that code running from it can hold capabilities in its data
 * and on its stack.
 *
 * Storage. The tags are packed ROW_TAGS to a row of one RAM with one write
 * port and one synchronous read port, so that a sweep of every tag takes
 * MEM_SIZE_BYTES / 16 / ROW_TAGS cycles. A tag is changed by reading its row
 * in one cycle and writing the row back in the next. A read made in the
 * cycle of the write before it takes that write's row from a bypass, so
 * consecutive changes of one row do not lose each other.
 *
 * Port X is the local bus. A cycle that writes any byte of a granule writes
 * the granule's tag: i_x_set for the final cycle of a complete 16-byte
 * capability store that carries a set tag, 0 for every other write. A cycle
 * that reads the tag for a capability load has it on o_x_rtag in the next
 * cycle, as the data BRAM has its data. A tag port X writes is in the RAM
 * one cycle after the write's cycle; port X is never used in more than two
 * cycles running, and never to read in the cycle after it wrote.
 *
 * A capability store is two write cycles, one for each dword of the granule.
 * The first is marked with i_x_first and, like every other write, leaves the
 * tag clear. The final cycle sets the tag only as the second of that pair:
 * the first cycle was a port X write of the same granule, and since it no
 * write of either port and no sweep has touched the granule and port X has
 * written nothing else. So a tag is never set over bytes that some other
 * writer changed between the two halves.
 *
 * Port Y clears. Its user holds i_y_clear with the granule on every cycle in
 * which another writer of the data BRAM, one that never carries a tag,
 * writes or is about to write a byte of that granule. The clear takes the
 * RAM in the first cycle that port X leaves free and is remembered until
 * then.
 *
 * While port Y names a granule, or a clear of it is remembered, Y wins it:
 * X's write of that granule is not done and X's read of it returns 0.
 *
 * Reset. Every tag is cleared by a sweep over the rows. The sweep runs when
 * reset ends and again for each request on i_clear_req, a four-phase
 * handshake with o_clear_done: done rises when a sweep that began after the
 * request has ended and falls when the request does. While reset is held no
 * sweep runs and o_sweeping is low, so a write that the CPU presented before
 * its reset reaches the data BRAM during the reset, before a loader that waits
 * for the CPU to be in reset writes an image there. Neither port changes or
 * reads a tag from the reset to the end of the sweep that follows it: no tag
 * can be left by such a write. During a sweep X writes nothing
 * and reads 0. The requester raises the request once every bus transaction
 * of the CPU's previous reset epoch has completed and lets none of the new
 * epoch out until done, so no tag is carried across a CPU reset. With
 * separate CPU and SoC clocks a request from before the reset can still be
 * high for a few cycles after it, and fall without an answer. The sweep that
 * follows the reset then counts as a request's, and answers a new request
 * that rises during it. That sweep began after every earlier transaction,
 * and port X writes nothing during it, so done still means no tag is left.
 */
module bram_window_tags #(
    parameter int unsigned MEM_SIZE_BYTES = 2 ** 18,
    // Tags in a row of the RAM: a power of two, and at least two rows.
    parameter int unsigned ROW_TAGS = 64,
    localparam int unsigned Granules = MEM_SIZE_BYTES / 16,
    localparam int unsigned GranBits = $clog2(Granules),
    localparam int unsigned ColBits = $clog2(ROW_TAGS),
    localparam int unsigned Rows = Granules / ROW_TAGS,
    localparam int unsigned RowBits = GranBits - ColBits
) (
    input logic i_clk,
    input logic i_rst,

    input logic i_x_write,
    // With i_x_write: the first of a capability store's two cycles.
    input logic i_x_first,
    input logic i_x_set,
    input logic i_x_read,
    input logic [GranBits-1:0] i_x_granule,
    output logic o_x_rtag,

    input logic i_y_clear,
    input logic [GranBits-1:0] i_y_granule,

    input  logic i_clear_req,
    output logic o_clear_done,
    // A sweep is running; the local bus accepts nothing.
    output logic o_sweeping
);

  if (MEM_SIZE_BYTES < 32 || (MEM_SIZE_BYTES & (MEM_SIZE_BYTES - 1)) != 0 ||
      ROW_TAGS < 2 || (ROW_TAGS & (ROW_TAGS - 1)) != 0 || Granules < 2 * ROW_TAGS)
  begin : gen_bad_size
    initial $fatal(1, "bram_window_tags: sizes must be powers of two, with at least two rows");
  end

  // for_req: the running sweep began on a request.
  logic sweeping_q, done_q, for_req_q;
  logic [RowBits-1:0] sweep_q;
  assign o_sweeping = sweeping_q;
  // The sweep that follows reset has not begun: the ports are as in a sweep.
  logic owed_q;
  wire  no_tags = sweeping_q || owed_q;
  assign o_clear_done = done_q;

  // A clear of port Y that has not had the RAM yet.
  logic y_pend_q;
  logic [GranBits-1:0] y_pend_gran_q;

  // Port Y wins a granule from port X, and a sweep wins them all.
  logic x_write, collide;
  assign collide = no_tags || (i_y_clear && i_y_granule == i_x_granule) ||
      (y_pend_q && y_pend_gran_q == i_x_granule);
  assign x_write = i_x_write && !collide;

  // The open pair: the granule whose first capability store cycle port X has
  // written and nothing has disturbed since.
  logic pair_q;
  logic [GranBits-1:0] pair_row_q;
  logic x_set;
  assign x_set = i_x_set && pair_q && pair_row_q == i_x_granule;
  always_ff @(posedge i_clk) begin
    if (i_rst || no_tags) pair_q <= 1'b0;
    else if (i_x_write) pair_q <= i_x_first && !collide;
    else if (i_y_clear && i_y_granule == pair_row_q) pair_q <= 1'b0;
    if (i_x_write) pair_row_q <= i_x_granule;
  end

  // The RAM's one access a cycle: port X when it writes or reads, else the
  // remembered clear, else port Y's clear. Port Y's clear needs the RAM once
  // for each time its user names a granule: y_taken_q says this naming has
  // had the RAM or is remembered. A sweep clears every tag, so a naming met
  // by one needs nothing.
  logic x_slot, y_slot, y_need, y_direct, y_latch, y_lost;
  logic y_seen_q, y_taken_q;
  logic [GranBits-1:0] y_seen_gran_q, a_gran;
  wire y_new = i_y_clear && !(y_seen_q && y_seen_gran_q == i_y_granule);
  assign x_slot   = x_write || i_x_read;
  assign y_need   = i_y_clear && !no_tags && (y_new || !y_taken_q);
  assign y_slot   = !no_tags && !x_slot && (y_pend_q || y_need);
  assign y_direct = y_slot && !y_pend_q;
  assign y_latch  = y_need && !y_direct && (!y_pend_q || y_slot);
  assign a_gran   = x_slot ? i_x_granule : y_pend_q ? y_pend_gran_q : i_y_granule;
  // The user's side of the rule: it names a granule until the clear is
  // taken. Port X is busy two cycles running at most and the remembered
  // clear is served in the first free one, so three cycles are enough.
  assign y_lost   = y_seen_q && !y_taken_q && (!i_y_clear || i_y_granule != y_seen_gran_q);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      y_seen_q  <= 1'b0;
      y_taken_q <= 1'b0;
    end else begin
      y_seen_q  <= i_y_clear;
      y_taken_q <= i_y_clear && (no_tags || y_direct || y_latch || (!y_new && y_taken_q));
    end
    y_seen_gran_q <= i_y_granule;
    if (i_rst || no_tags) begin
      y_pend_q <= 1'b0;
    end else if (y_latch) begin
      y_pend_q <= 1'b1;
      y_pend_gran_q <= i_y_granule;
    end else if (y_slot && y_pend_q) begin
      y_pend_q <= 1'b0;
    end
  end

  // The second cycle of a change: the row read, with the bit replaced.
  logic b_write_q, b_val_q;
  logic [GranBits-1:0] b_gran_q;
  logic byp_q;
  logic [RowBits-1:0] byp_row_q;
  logic [ROW_TAGS-1:0] byp_data_q, ram_rdata, row_now, row_new;
  logic ram_we;
  logic [RowBits-1:0] ram_waddr;
  logic [ROW_TAGS-1:0] ram_wdata;
  wire [RowBits-1:0] b_row = b_gran_q[GranBits-1:ColBits];
  wire [ColBits-1:0] b_col = b_gran_q[ColBits-1:0];
  assign row_now = (byp_q && byp_row_q == b_row) ? byp_data_q : ram_rdata;
  always_comb begin
    row_new = row_now;
    row_new[b_col] = b_val_q;
  end
  assign ram_we = sweeping_q || b_write_q;
  assign ram_waddr = sweeping_q ? sweep_q : b_row;
  assign ram_wdata = sweeping_q ? '0 : row_new;

  (* ram_style = "block" *) logic [ROW_TAGS-1:0] tags[Rows];
  always_ff @(posedge i_clk) begin
    if (ram_we) tags[ram_waddr] <= ram_wdata;
    ram_rdata <= tags[a_gran[GranBits-1:ColBits]];
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      b_write_q <= 1'b0;
      byp_q <= 1'b0;
    end else begin
      // A change that a sweep overtakes is dropped: the sweep clears its row.
      b_write_q <= !no_tags && (x_write || y_slot);
      byp_q <= !no_tags && b_write_q;
    end
    b_val_q <= x_write && x_set;
    b_gran_q <= a_gran;
    byp_row_q <= b_row;
    byp_data_q <= row_new;
  end

  // A read in a cycle that port Y takes the granule, or that writes, returns 0.
  logic x_zero_q;
  always_ff @(posedge i_clk) x_zero_q <= i_rst || collide || !i_x_read || i_x_write;
  assign o_x_rtag = row_now[b_col] && !x_zero_q;

  always_ff @(posedge i_clk) begin
    owed_q <= i_rst;
    if (i_rst) begin
      sweeping_q <= 1'b0;
      done_q <= 1'b0;
      for_req_q <= 1'b0;
    end else if (owed_q) begin
      sweeping_q <= 1'b1;
      sweep_q <= '0;
      for_req_q <= i_clear_req;
    end else if (sweeping_q && i_clear_req && !for_req_q) begin
      // A request met by the sweep that follows reset: that sweep starts
      // again as the request's, so done still follows a whole sweep that
      // began after the request.
      sweep_q   <= '0;
      for_req_q <= 1'b1;
    end else if (sweeping_q) begin
      sweep_q <= sweep_q + 1'b1;
      if (&sweep_q) begin
        sweeping_q <= 1'b0;
        for_req_q <= 1'b0;
        done_q <= for_req_q && i_clear_req;
      end
    end else if (i_clear_req && !done_q) begin
      sweeping_q <= 1'b1;
      sweep_q <= '0;
      for_req_q <= 1'b1;
    end else if (!i_clear_req) begin
      done_q <= 1'b0;
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  // The two things the store needs of its user. A clear of port Y is never
  // lost behind another, and port X does not read in the cycle after it
  // wrote (the read would miss nothing, but the tag output is the row of
  // one access).
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
  always @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      p_y_clear_not_lost : assert (!y_lost);
      p_x_not_both : assert (!(i_x_write && i_x_read));
    end
  end
`endif
`endif

`ifdef FORMAL
  // One arbitrary granule against the rule: a tag is 1 only after a port X
  // write that set it, with no later write of either port to the granule
  // and no sweep since. The requester keeps its request until done, except
  // one that was high when reset ended: it may be from before the reset, and
  // fall at any time. The user never loses a clear of port Y behind another.
  (* anyconst *) logic [GranBits-1:0] f_row;
  logic f_past_valid = 1'b0;
  logic f_tag_q, f_known_q = 1'b0, f_expect_q, f_check_q;
  logic f_req_seen_q, f_swept_q;
  // A capability store ran in a reset held for two cycles or more.
  logic f_reset_write_q = 1'b0;
  // The request has been high since reset; one like it fell in this sweep.
  logic f_old_req_q = 1'b1, f_old_fell_q = 1'b0;
  // The row's own pair: its last write was the first cycle of a capability
  // store on port X.
  logic f_pair_q = 1'b0;
  wire  f_swept_now = sweeping_q && sweep_q == f_row[GranBits-1:ColBits];
  wire  f_y_now = !no_tags && i_y_clear && i_y_granule == f_row;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (f_past_valid && $past(i_clear_req && !o_clear_done && !i_rst && !f_old_req_q))
      assume (i_clear_req);
    if (i_rst) f_old_req_q <= 1'b1;
    else if (!i_clear_req) f_old_req_q <= 1'b0;
    if (i_rst || (!sweeping_q && !i_clear_req)) f_old_fell_q <= 1'b0;
    else if (f_old_req_q && !i_clear_req && $past(i_clear_req)) f_old_fell_q <= 1'b1;
    assume (!(i_x_write && i_x_read));
    assume (!y_lost);
    if (i_rst && owed_q && i_x_write && i_x_set) f_reset_write_q <= 1'b1;

    if (i_rst) begin
      f_known_q <= 1'b0;
    end else if (f_swept_now || f_y_now) begin
      f_tag_q   <= 1'b0;
      f_known_q <= 1'b1;
    end else if (i_x_write && i_x_granule == f_row && !collide) begin
      f_tag_q   <= x_set;
      f_known_q <= 1'b1;
    end
    if (i_rst || f_swept_now || f_y_now) f_pair_q <= 1'b0;
    else if (i_x_write && i_x_granule == f_row) f_pair_q <= i_x_first && !collide;
    f_check_q  <= !i_rst && i_x_read && !i_x_write && i_x_granule == f_row && f_known_q;
    f_expect_q <= f_tag_q && !collide;
    // A whole sweep since the request was first seen low-to-high.
    if (i_rst || !i_clear_req) begin
      f_req_seen_q <= 1'b0;
      f_swept_q <= 1'b0;
    end else begin
      f_req_seen_q <= 1'b1;
      if (f_req_seen_q && f_swept_now) f_swept_q <= 1'b1;
    end

    if (f_past_valid && !i_rst) begin
      // W8 and the read rule: the granule returns the last tag written, and
      // 0 when port Y takes the granule in the read's cycle.
      if (f_check_q) p_read_is_last_written : assert (o_x_rtag == f_expect_q);
      if (!f_check_q && !$past(i_x_read)) p_no_read_no_tag : assert (!o_x_rtag);
      // W1: when done rises the row has no tag. When it is high a sweep has
      // cleared the row since the request, unless a request from before the
      // reset fell in that sweep.
      if (o_clear_done && !f_old_fell_q) p_done_after_sweep : assert (f_swept_q);
      if (o_clear_done && !$past(o_clear_done)) p_done_row_clear : assert (f_known_q && !f_tag_q);
      if (sweeping_q) p_sweep_holds_port_x : assert (!x_write);
      // After a reset no row is read before the sweep has cleared it, and the
      // sweep begins in the first cycle after the reset.
      if (!f_known_q && $past(i_x_read)) p_unswept_reads_no_tag : assert (!o_x_rtag);
      if (!$past(i_rst) && $past(i_rst, 2))
        p_sweep_follows_reset : assert (sweeping_q && sweep_q == '0);
      // The pair rule: a tag is written 1 only by the cycle that follows, on
      // this granule, the first cycle of a capability store with no write of
      // either port to the granule between them; and never without i_x_set.
      if (x_write && x_set && i_x_granule == f_row) p_set_is_second_of_pair : assert (f_pair_q);
      if (pair_q && pair_row_q == f_row) p_pair_is_rows : assert (f_pair_q);
      if (!i_x_set) p_no_set_without_request : assert (!x_set);
      c_pair_set : cover (x_write && x_set && i_x_granule == f_row);
      c_pair_broken_by_y :
      cover (i_x_write && i_x_set && !x_set && !collide && $past(i_x_write && i_x_first));
      c_set_read : cover (f_check_q && o_x_rtag);
      c_cleared_by_y : cover (f_check_q && !o_x_rtag && $past(f_tag_q) && $past(i_y_clear));
      c_cleared_late : cover (f_check_q && !o_x_rtag && $past(y_slot && y_pend_q, 2));
      c_same_row_neighbour_kept :
      cover (f_check_q && o_x_rtag && $past(
          b_write_q && b_gran_q != f_row &&
          b_gran_q[GranBits-1:ColBits] == f_row[GranBits-1:ColBits]
      ));
      c_done : cover (o_clear_done && $past(!o_clear_done));
      c_write_in_reset : cover (f_reset_write_q && f_check_q);
      c_done_after_old_request :
      cover (o_clear_done && $past(!o_clear_done) && f_old_fell_q && !f_swept_q);
    end
  end
`endif

endmodule : bram_window_tags
