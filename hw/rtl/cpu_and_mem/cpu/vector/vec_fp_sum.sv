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

// One FP16, FP32 or FP64 sum reduction, run beside the two lanes. The executor
// opens the unit, hands over the source elements two at a time in index order
// and is then free for its next instruction. Beats wait in a queue for the
// adder; one that finds the queue empty goes straight to the operand register.
//
// Ordered reductions (i_unordered == 0) add each active element strictly in
// index order to the running sum. Unordered reductions (i_unordered == 1)
// pipeline 1 add/cycle across all stages of the dedicated adder using a
// bounded 2-slot partial-accumulator pool seeded with i_seed (never injecting
// synthetic +0.0) and a pipelined exact widener for vfwredusum, collapsing
// remaining partials on drain until one value remains. An inactive element is
// skipped: the sum, its rounding and its flags are those of the active
// elements alone, and the seed returns unchanged with zero flags when there
// are none.
module vec_fp_sum #(
    // Beats the queue holds, a power of two.
    parameter int unsigned DEPTH = 32
) (
    input logic i_clk,
    i_rst,
    // Open a sum while o_free. These controls hold until i_take. On the i_open
    // cycle (when o_ready is low), i_last selects unordered (1) vs ordered (0)
    // reduction so the locked module interface stays unchanged.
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
    // the last addition's result, or a clock after it for an ordered widening
    // addition.
    output logic o_done,
    input logic i_take,
    output logic o_owner,
    output logic [4:0] o_vd,
    output logic o_double,
    output logic [63:0] o_result,
    output logic [4:0] o_flags,
    // The ordered adder, which this unit alone uses. Its width and rounding
    // mode hold from the opening of a sum until the sum's last result. For an
    // ordered widening launch through its result, the operands hold and
    // nothing else launches. Unordered reductions widen active elements before
    // pairing, so every unordered launch is same-width at i_dw.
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

  logic busy_q, first_q, last_q, drained_q, unordered_q;
  assign o_free   = !busy_q;
  assign o_double = o_add_dw == 2'd3;

  // Ordered mode adds a_q to the running sum (b_q or returning i_add_result).
  // hold_q marks an ordered widening addition in flight, which still reads a_q
  // and b_q. Unordered mode widens active narrow elements through u_widen and
  // greedily pairs incoming elements with a 2-slot pool (b_q, acc1_q), keeping
  // all stages of vec_ordered_add full at 1 add/cycle with zero synthetic zeros.
  logic a_valid_q, b_valid_q, wide_q, hold_q, ord_add, add_done;
  logic [63:0] a_q, b_q, acc1_q;
  logic [4:0] flags_q;
  logic [1:0] acc_cnt_q, u_cnt_next;
  logic [3:0] in_flight_q;
  logic widen_s1_q, widen_s2_q, widen_inv, widen_inv_q;
  logic [63:0] widen_out, widen_data_q;
  logic u_x_valid, u_x_inv, u_add, ord_done, u_done;
  logic [63:0] u_x_data;

  vec_f2f_widen u_widen (
      .i_clk(i_clk),
      .i_double(o_add_dw == 2'd3),
      .i_a(a_q[31:0]),
      .o_result(widen_out),
      .o_invalid(widen_inv)
  );

  assign ord_add = a_valid_q && (b_valid_q || i_add_valid) && !hold_q;
  assign u_x_valid = wide_q ? widen_s2_q : a_valid_q;
  assign u_x_data = wide_q ? widen_data_q : a_q;
  assign u_x_inv = unordered_q && wide_q && widen_s2_q && widen_inv_q;
  assign u_add = (acc_cnt_q == 2'd2) || (u_x_valid && acc_cnt_q == 2'd1);
  assign u_cnt_next = acc_cnt_q + 2'(u_x_valid) + 2'(i_add_valid) - (u_add ? 2'd2 : 2'd0);

  assign o_add = unordered_q ? u_add : ord_add;
  assign o_add_a = unordered_q ? (u_x_valid ? u_x_data : acc1_q) : a_q;
  assign o_add_b = (unordered_q || b_valid_q) ? b_q : i_add_result;
  assign add_done = (ord_add && !wide_q) || (hold_q && i_add_valid);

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
  assign window_free = unordered_q ? 1'b1 : (!a_valid_q || add_done);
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
      unordered_q <= 1'b0;
      o_ready <= 1'b0;
      count_q <= '0;
      a_valid_q <= 1'b0;
      b_valid_q <= 1'b0;
      hold_q <= 1'b0;
      widen_s1_q <= 1'b0;
      widen_s2_q <= 1'b0;
      acc_cnt_q <= 2'd0;
      in_flight_q <= 4'd0;
    end else begin
      if (i_open) begin
        busy_q <= 1'b1;
        unordered_q <= i_last;
      end else if (i_take) begin
        busy_q <= 1'b0;
      end
      // Beats are taken from the clock after the opening one to the last.
      o_ready <= (i_open || (busy_q && !last_q && !(push && i_last))) &&
          count_d != (PtrBits + 1)'(DEPTH);
      count_q <= count_d;
      if (window_free) a_valid_q <= queued && found;
      widen_s1_q <= !i_open && unordered_q && wide_q && a_valid_q;
      widen_s2_q <= !i_open && widen_s1_q;
      // A result with no element waiting rests in b_q, and so does the sum of
      // an ordered widening addition in flight.
      if (i_open || i_take) begin
        b_valid_q <= 1'b0;
        acc_cnt_q <= 2'd0;
      end else if (unordered_q) begin
        acc_cnt_q <= seed_load ? 2'd1 : u_cnt_next;
      end else begin
        b_valid_q <= seed_load || ((b_valid_q || i_add_valid) && !(ord_add && !wide_q));
      end
      hold_q <= (!unordered_q && ord_add && wide_q) || (hold_q && !i_add_valid);
      case ({
        o_add, i_add_valid
      })
        2'b10:   in_flight_q <= in_flight_q + 4'd1;
        2'b01:   in_flight_q <= in_flight_q - 4'd1;
        default: ;
      endcase
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_open) begin
      o_add_aw <= i_last ? i_dw : i_aw;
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
      if (i_add_valid || u_x_inv)
        flags_q <= flags_q | (i_add_valid ? i_add_flags : 5'd0) | {u_x_inv, 4'b0};
    end
    if (push) begin
      data_q[wr_q]   <= i_data;
      active_q[wr_q] <= i_active;
    end
    if (window_free) a_q <= second ? head[1] : head[0];
    if (widen_s1_q) begin
      widen_data_q <= widen_out;
      widen_inv_q  <= widen_inv;
    end
    if (unordered_q) begin
      if (seed_load) b_q <= i_seed;
      else if (acc_cnt_q == 2'd0 && u_x_valid) b_q <= u_x_data;
      else if (acc_cnt_q == 2'd2 && u_x_valid) b_q <= acc1_q;
      else if (i_add_valid && (acc_cnt_q == 2'd0 || u_add)) b_q <= i_add_result;
      if (i_add_valid && u_cnt_next == 2'd2) acc1_q <= i_add_result;
    end else if (!b_valid_q || add_done) begin
      // Without b_valid_q the value is unused, so only a valid one has to hold.
      b_q <= seed_load ? i_seed : i_add_result;
    end
  end

  // With no element left, the single remaining sum is the result.
  assign ord_done = busy_q && drained_q && !a_valid_q && (b_valid_q || i_add_valid);
  assign u_done = busy_q && drained_q && !a_valid_q && !widen_s1_q && !widen_s2_q &&
      ((acc_cnt_q == 2'd1 && in_flight_q == 4'd0) ||
       (acc_cnt_q == 2'd0 && in_flight_q == 4'd1 && i_add_valid));
  assign o_done = unordered_q ? u_done : ord_done;
  assign o_result = (unordered_q ? (acc_cnt_q != 2'd0) : b_valid_q) ? b_q : i_add_result;
  assign o_flags = flags_q | (i_add_valid ? i_add_flags : 5'd0);

`ifndef SYNTHESIS
  initial assert (DEPTH == 1 << PtrBits);
  // Checks start at the first reset: registers are arbitrary before it in
  // random-start simulation.
  logic sim_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    if (sim_reset_seen_q && !i_rst) begin
      p_open : assert (!(i_open && busy_q));
      p_take : assert (!i_take || o_done);
      p_beat : assert (!i_beat || busy_q);
      p_count : assert (count_q <= (PtrBits + 1)'(DEPTH));
      p_ordered : assert (unordered_q || in_flight_q <= 4'd1);
      p_acc_cnt : assert (acc_cnt_q <= 2'd2);
      p_done : assert (!o_done || (in_flight_q == 4'(i_add_valid) && count_q == 0));
      p_free :
      assert (busy_q || (in_flight_q == 0 && !a_valid_q && !b_valid_q &&
                         acc_cnt_q == 0 && !widen_s1_q && !widen_s2_q));
      p_result : assert (!i_add_valid || in_flight_q != 0);
      p_hold : assert (hold_q == (!unordered_q && wide_q && in_flight_q != 0));
    end
  end
`endif
endmodule
