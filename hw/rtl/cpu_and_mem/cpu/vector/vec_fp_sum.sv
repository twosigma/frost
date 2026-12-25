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

// One FP32 or FP64 sum reduction, run beside the two lanes. The executor opens
// the unit, hands over the source elements two at a time in index order and is
// then free for its next instruction. Beats wait in a queue for the adder; one
// that finds the queue empty goes straight to the adder's operand register.
//
// Each active element is added to the running sum, which goes from the adder's
// output register straight back to its input. An inactive element is skipped:
// the sum, its rounding and its flags are those of the active elements alone,
// and the seed returns unchanged when there are none.
//
// The adder reads a same-width addition's operands as it launches, so the next
// addition launches in the clock that returns the result. It reads a widening
// one's operands and controls until that clock. The unit holds them, takes the
// result into b_q and launches the next addition a clock later.
module vec_fp_sum #(
    // Beats the queue holds, a power of two.
    parameter int unsigned DEPTH = 32
) (
    input logic i_clk,
    i_rst,
    // Open a sum while o_free. These controls hold until i_take.
    input logic i_open,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_owner,
    input logic [4:0] i_vd,
    output logic o_free,
    // A beat transfers while o_ready. The first one, at least a clock after
    // i_open, carries the seed.
    input logic i_beat,
    i_last,
    input logic [1:0] i_active,
    input logic [1:0][63:0] i_data,
    input logic [63:0] i_seed,
    output logic o_ready,
    // The result and its flags hold from o_done until i_take. o_done rises with
    // the last addition's result, or a clock after it for a widening addition.
    output logic o_done,
    input logic i_take,
    output logic o_owner,
    output logic [4:0] o_vd,
    output logic o_double,
    output logic [63:0] o_result,
    output logic [4:0] o_flags,
    // The ordered adder, which this unit alone uses. Its width and rounding
    // mode hold from the opening of a sum until the sum's last result. From a
    // widening launch through its result, the operands hold and nothing else
    // launches.
    output logic o_add,
    output logic [1:0] o_add_aw,
    o_add_dw,
    output logic [2:0] o_add_rm,
    output logic [63:0] o_add_a,
    o_add_b,
    input logic i_add_valid,
    input logic [63:0] i_add_result,
    input logic [4:0] i_add_flags
);
  localparam int unsigned PtrBits = $clog2(DEPTH);
  typedef logic [PtrBits-1:0] ptr_t;

  logic busy_q, first_q, last_q, drained_q;
  assign o_free   = !busy_q;
  assign o_double = o_add_dw == 2'd3;

  // The next addition is a_q plus the running sum. With b_valid_q clear, that
  // sum is the next result, taken from the adder's output register. hold_q
  // marks a widening addition in flight, which still reads a_q and b_q. The
  // adder is done with them at add_done.
  logic a_valid_q, b_valid_q, wide_q, hold_q, add_done;
  logic [63:0] a_q, b_q;
  logic [4:0] flags_q;
  assign o_add = a_valid_q && (b_valid_q || i_add_valid) && !hold_q;
  assign o_add_a = a_q;
  assign o_add_b = b_valid_q ? b_q : i_add_result;
  assign add_done = (o_add && !wide_q) || (hold_q && i_add_valid);

  // Source beats
  logic [1:0][63:0] data_q[DEPTH];
  logic [1:0] active_q[DEPTH];
  ptr_t wr_q, rd_q;
  logic [PtrBits:0] count_q, count_d;
  logic push, pop, window_free, held, queued, second_q, second, found;
  logic [1:0][63:0] head;
  logic [1:0] head_active;
  assign push = i_beat && o_ready;
  assign held = count_q != 0;
  assign queued = held || push;
  assign head = held ? data_q[rd_q] : i_data;
  assign head_active = held ? active_q[rd_q] : i_active;
  assign window_free = !a_valid_q || add_done;
  // A beat can take two turns. Its first turn takes element 0 unless that is
  // inactive.
  assign second = second_q || !head_active[0];
  assign found = second ? head_active[1] : 1'b1;
  assign pop = queued && window_free && (second || !head_active[1]);
  assign count_d = count_q + (PtrBits + 1)'(push) - (PtrBits + 1)'(pop);

  // The seed starts the running sum as the first beat arrives.
  logic seed_load;
  assign seed_load = push && first_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      busy_q <= 1'b0;
      o_ready <= 1'b0;
      count_q <= '0;
      a_valid_q <= 1'b0;
      b_valid_q <= 1'b0;
      hold_q <= 1'b0;
    end else begin
      if (i_open) busy_q <= 1'b1;
      else if (i_take) busy_q <= 1'b0;
      // Beats are taken from the clock after the opening one to the last.
      o_ready <= (i_open || (busy_q && !last_q && !(push && i_last))) &&
          count_d != (PtrBits + 1)'(DEPTH);
      count_q <= count_d;
      if (window_free) a_valid_q <= queued && found;
      // A result with no element waiting rests in b_q, and so does the sum of a
      // widening addition in flight.
      if (i_open || i_take) b_valid_q <= 1'b0;
      else b_valid_q <= seed_load || ((b_valid_q || i_add_valid) && !(o_add && !wide_q));
      hold_q <= (o_add && wide_q) || (hold_q && !i_add_valid);
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_open) begin
      o_add_aw <= i_aw;
      o_add_dw <= i_dw;
      o_add_rm <= i_rm;
      wide_q <= i_aw != i_dw;
      o_owner <= i_owner;
      o_vd <= i_vd;
      first_q <= 1'b1;
      last_q <= 1'b0;
      drained_q <= 1'b0;
      second_q <= 1'b0;
      flags_q <= '0;
      wr_q <= '0;
      rd_q <= '0;
    end else begin
      if (push) begin
        first_q <= 1'b0;
        if (i_last) last_q <= 1'b1;
        wr_q <= wr_q + 1'b1;
      end
      if (pop) rd_q <= rd_q + 1'b1;
      if (pop && count_d == 0 && (last_q || (push && i_last))) drained_q <= 1'b1;
      if (queued && window_free) second_q <= !second && head_active[1];
      if (i_add_valid) flags_q <= flags_q | i_add_flags;
    end
    if (push) begin
      data_q[wr_q]   <= i_data;
      active_q[wr_q] <= i_active;
    end
    if (window_free) a_q <= second ? head[1] : head[0];
    // Without b_valid_q the value is unused, so only a valid one has to hold.
    if (!b_valid_q || add_done) b_q <= seed_load ? i_seed : i_add_result;
  end

  // With no element left, the running sum is the result.
  assign o_done   = busy_q && drained_q && !a_valid_q && (b_valid_q || i_add_valid);
  assign o_result = o_add_b;
  assign o_flags  = flags_q | (i_add_valid ? i_add_flags : 5'd0);

`ifndef SYNTHESIS
  initial assert (DEPTH == 1 << PtrBits);
  // Checks start at the first reset: registers are arbitrary before it in
  // random-start simulation.
  logic sim_reset_seen_q = 1'b0;
  logic [1:0] in_flight_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (i_rst) in_flight_q <= '0;
    else in_flight_q <= in_flight_q + 2'(o_add) - 2'(i_add_valid);
    if (sim_reset_seen_q && !i_rst) begin
      p_open : assert (!(i_open && busy_q));
      p_take : assert (!i_take || o_done);
      p_beat : assert (!i_beat || busy_q);
      p_count : assert (count_q <= (PtrBits + 1)'(DEPTH));
      p_ordered : assert (in_flight_q <= 1);
      p_done : assert (!o_done || (in_flight_q == 2'(i_add_valid) && count_q == 0));
      p_free : assert (busy_q || (in_flight_q == 0 && !a_valid_q && !b_valid_q));
      p_result : assert (!i_add_valid || in_flight_q != 0);
      p_hold : assert (hold_q == (wide_q && in_flight_q != 0));
    end
  end
`endif
endmodule
