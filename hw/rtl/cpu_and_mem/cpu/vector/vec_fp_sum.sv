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

// One FP16, FP32 or FP64 sum reduction, run beside the FP lanes. The executor
// opens the unit, hands over the source elements LANES at a time in index order
// and can admit its next instruction when the FP context permits overlap.
// Same-width FP16 sums keep that context until completion. Beats wait in a
// queue for the adder. A beat that finds the queue empty goes straight to the
// operand register.
//
// On i_open, i_last selects ordered (0) or unordered (1) evaluation.
// On a data beat, i_last marks the final beat.
// Ordered sums fold the active elements into the seed in index order.
// Unordered sums feed one position per turn to a two-entry FIFO of partials.
// At most one pair forms per cycle. An arriving position pairs with the
// oldest partial, or waits if none is ready. With no arrival, two waiting
// partials pair. Results join the FIFO after that choice. The seed is the
// first partial. Each position, including a mask hole, occupies the same
// turn and return slot in every mask. A node with one live child copies
// it bit for bit. With neither, it stays empty.
module vec_fp_sum #(
    // Beats the queue holds, a power of two.
    parameter int unsigned DEPTH = 32,
    // Source elements carried per beat (2 or 4).
    parameter int unsigned LANES = 2
) (
    input logic i_clk,
    i_rst,
    // Open a sum while o_free. These controls hold until i_take. On the i_open
    // cycle (before any beat), i_last selects unordered mode and the low
    // log2(LANES) bits of i_active give the last lane index, regardless of mask.
    input logic i_open,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_owner,
    input logic [4:0] i_vd,
    output logic o_free,
    // A beat transfers while o_ready. The first one, at least a clock after
    // i_open, carries the seed. The final beat asserts i_last.
    input logic i_beat,
    i_last,
    input logic [LANES-1:0] i_active,
    input logic [LANES-1:0][63:0] i_data,
    input logic [63:0] i_seed,
    output logic o_ready,
    // The result and its flags hold from o_done until i_take. o_done rises with
    // the last unordered node (including a copy). Ordered sums also wait
    // for any trailing inactive beats and for widening operands to release.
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
  localparam int unsigned PtrBits  = $clog2(DEPTH);
  localparam int unsigned ElemBits = $clog2(LANES);
  typedef logic [PtrBits-1:0] ptr_t;
  typedef logic [ElemBits-1:0] elem_t;

  logic busy_q, first_q, last_q, drained_q, unordered_q;
  assign o_free   = !busy_q;
  assign o_double = o_add_dw == 2'd3;

  // Ordered mode adds a_q to the running sum (b_q or returning i_add_result).
  // hold_q marks an ordered widening addition in flight, which still reads a_q
  // and b_q. In unordered mode valid counts positions and live qualifies
  // their data. Only two live operands request an addition. The exact
  // widener carries both bits alongside the source.
  logic a_valid_q, b_valid_q, wide_q, hold_q, ord_add, add_done;
  logic [63:0] a_q, b_q, acc1_q;
  logic [4:0] flags_q;
  logic [1:0] acc_cnt_q, u_cnt_next;
  logic [3:0] in_flight_q;
  logic widen_s1_q, widen_s2_q, widen_inv, widen_inv_q;
  logic [63:0] widen_out, widen_data_q;
  logic u_x_valid, u_x_inv, u_add, ord_done, u_done;
  logic [63:0] u_x_data;
  elem_t last_lane_q;
  logic a_live_q, widen_live_s1_q, widen_live_s2_q, u_x_live;
  logic b_live_q, acc1_live_q, left_live, node_start, node_return;
  logic [63:0] node_result;

  // Keep each unordered H/S/D node for 3/4/5 clocks, even an empty
  // node or copy. The executor delays an unordered D add by one clock.
  // Select the delay before the last register, outside the feedback mux.
  typedef struct packed {
    logic valid;
    logic live;
    logic add;
    logic [63:0] data;
  } partial_t;
  partial_t returning_q;
  // Use plain words for indexed storage. Some readers turn an array of
  // packed structs into a single word and the field accesses into one bit.
  // The bits follow partial_t so the selected word loads returning_q directly.
  localparam int unsigned ValidBit = 66;
  localparam int unsigned LiveBit  = 65;
  localparam int unsigned AddBit   = 64;
  logic [ValidBit:0] pipe_q[4];
  always_ff @(posedge i_clk) begin
    pipe_q[0][AddBit] <= left_live && b_live_q;
    pipe_q[0][LiveBit] <= left_live || b_live_q;
    pipe_q[0][63:0] <= left_live ? o_add_a : b_q;
    for (int k = 1; k < 4; k++) begin
      pipe_q[k][AddBit] <= pipe_q[k-1][AddBit];
      pipe_q[k][LiveBit] <= pipe_q[k-1][LiveBit];
      pipe_q[k][63:0] <= pipe_q[k-1][63:0];
    end
    if (i_rst) begin
      for (int k = 0; k < 4; k++) pipe_q[k][ValidBit] <= 1'b0;
      returning_q.valid <= 1'b0;
    end else begin
      pipe_q[0][ValidBit] <= unordered_q && u_add;
      pipe_q[1][ValidBit] <= pipe_q[0][ValidBit];
      pipe_q[2][ValidBit] <= pipe_q[1][ValidBit] && o_add_dw >= 2;
      pipe_q[3][ValidBit] <= pipe_q[2][ValidBit] && o_add_dw == 3;
      case (o_add_dw)
        3: returning_q <= pipe_q[3];
        2: returning_q <= pipe_q[2];
        default: returning_q <= pipe_q[1];
      endcase
    end
  end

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
  assign u_x_live = wide_q ? widen_live_s2_q : a_live_q;
  assign u_x_inv = unordered_q && wide_q && widen_s2_q && widen_live_s2_q && widen_inv_q;
  assign left_live = u_x_valid ? u_x_live : acc1_live_q;
  assign u_add = (acc_cnt_q == 2'd2) || (u_x_valid && acc_cnt_q == 2'd1);
  assign u_cnt_next = acc_cnt_q + 2'(u_x_valid) + 2'(returning_q.valid) - (u_add ? 2'd2 : 2'd0);

  assign node_start = unordered_q ? u_add : ord_add;
  assign node_return = unordered_q ? returning_q.valid : i_add_valid;
  assign node_result = (!unordered_q || returning_q.add) ? i_add_result : returning_q.data;
  assign o_add = unordered_q ? left_live && b_live_q : ord_add;
  assign o_add_a = unordered_q ? (u_x_valid ? u_x_data : acc1_q) : a_q;
  assign o_add_b = (unordered_q || b_valid_q) ? b_q : i_add_result;
  assign add_done = (ord_add && !wide_q) || (hold_q && i_add_valid);

  // Store each beat as one flat word so Vivado infers distributed RAM.
  // The head read is asynchronous. Select a lane after reading the word.
  (* ram_style = "distributed" *) logic [64*LANES-1:0] data_q[DEPTH];
  logic [LANES-1:0] active_q[DEPTH];
  ptr_t wr_q, rd_q;
  logic [PtrBits:0] count_q, count_d;
  logic push, pop, window_free, held, queued, found, has_more;
  elem_t elem_q, pick_idx, next_idx;
  logic [LANES-1:0][63:0] head;
  logic [LANES-1:0] head_active, rem_active;
  assign push = i_beat && o_ready;
  assign held = count_q != 0;
  assign queued = held || push;
  assign head = held ? data_q[rd_q] : i_data;
  assign head_active = held ? active_q[rd_q] : i_active;
  assign window_free = unordered_q ? 1'b1 : (!a_valid_q || add_done);
  // Ordered mode selects the next two active indices. Unordered mode
  // consumes every position, including mask holes. Lane zero always exists.
  // Only a held final beat can reach a lane beyond the vector length.
  always_comb begin
    for (int i = 0; i < LANES; i++) begin
      rem_active[i] = (ElemBits'(i) >= elem_q) && head_active[i];
    end
    found = 1'b0;
    pick_idx = '0;
    has_more = 1'b0;
    next_idx = '0;
    for (int i = 0; i < LANES; i++) begin
      if (rem_active[i]) begin
        if (!found) begin
          found = 1'b1;
          pick_idx = ElemBits'(i);
        end else if (!has_more) begin
          has_more = 1'b1;
          next_idx = ElemBits'(i);
        end
      end
    end
    if (unordered_q) begin
      pick_idx = elem_q;
      next_idx = elem_q + 1'b1;
      found = !(last_q && count_q == 1 && elem_q > last_lane_q);
      has_more = !(&elem_q);
    end
  end

  // Predecode whether a beat needs another turn after its first.
  logic two_turns, two_turns_q[DEPTH], split_beat;
  assign split_beat = unordered_q || (|(i_active & (i_active - 1'b1)));
  assign two_turns = held ? two_turns_q[rd_q] : split_beat;
  assign pop = queued && window_free && !(elem_q == '0 ? two_turns : has_more);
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
          (pop || (!count_q[PtrBits] && (!push || !(&count_q[PtrBits-1:0]))));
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
        node_start, node_return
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
      last_lane_q <= elem_t'(i_active);
      first_q <= 1'b1;
      last_q <= 1'b0;
      drained_q <= 1'b0;
      elem_q <= '0;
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
      if (queued && window_free) elem_q <= has_more ? next_idx : '0;
      if (i_add_valid || u_x_inv)
        flags_q <= flags_q | (i_add_valid ? i_add_flags : 5'd0) | {u_x_inv, 4'b0};
    end
    if (push) begin
      data_q[wr_q] <= i_data;
      active_q[wr_q] <= i_active;
      two_turns_q[wr_q] <= split_beat;
    end
    if (window_free) begin
      a_q <= head[pick_idx];
      a_live_q <= head_active[pick_idx];
    end
    widen_live_s1_q <= a_live_q;
    widen_live_s2_q <= widen_live_s1_q;
    if (widen_s1_q) begin
      widen_data_q <= widen_out;
      widen_inv_q  <= widen_inv;
    end
    if (unordered_q) begin
      if (seed_load) b_q <= i_seed;
      else if (acc_cnt_q == 2'd0 && u_x_valid) b_q <= u_x_data;
      else if (acc_cnt_q == 2'd2 && u_x_valid) b_q <= acc1_q;
      else if (returning_q.valid && (acc_cnt_q == 2'd0 || u_add)) b_q <= node_result;
      if (returning_q.valid && u_cnt_next == 2'd2) acc1_q <= node_result;
    end else if (!b_valid_q || add_done) begin
      // Without b_valid_q the value is unused, so only a valid one has to hold.
      b_q <= seed_load ? i_seed : i_add_result;
    end
  end

  // Keep unused entries empty. The launch test then needs only the two
  // live bits, independently of the positional occupancy.
  always_ff @(posedge i_clk) begin
    if (i_rst || i_open || i_take) begin
      b_live_q <= 1'b0;
      acc1_live_q <= 1'b0;
    end else if (unordered_q) begin
      if (seed_load) b_live_q <= 1'b1;
      else if (acc_cnt_q == 2'd0 && u_x_valid) b_live_q <= u_x_live;
      else if (acc_cnt_q == 2'd2 && u_x_valid) b_live_q <= acc1_live_q;
      else if (acc_cnt_q == 2'd0 || u_add) b_live_q <= returning_q.valid && returning_q.live;
      acc1_live_q <= u_cnt_next == 2'd2 && returning_q.live;
    end
  end

  // With no element left, the single remaining sum is the result.
  assign ord_done = busy_q && drained_q && !a_valid_q && (b_valid_q || i_add_valid);
  assign u_done = busy_q && drained_q && !a_valid_q && !widen_s1_q && !widen_s2_q &&
      ((acc_cnt_q == 2'd1 && in_flight_q == 4'd0) ||
       (acc_cnt_q == 2'd0 && in_flight_q == 4'd1 && returning_q.valid));
  assign o_done = unordered_q ? u_done : ord_done;
  assign o_result = (unordered_q ? (acc_cnt_q != 2'd0) : b_valid_q) ? b_q : node_result;
  assign o_flags = flags_q | (i_add_valid ? i_add_flags : 5'd0);

`ifndef SYNTHESIS
  initial assert (DEPTH == 1 << PtrBits);
  initial assert (LANES == 2 || LANES == 4);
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
      p_done : assert (!o_done || (in_flight_q == 4'(node_return) && count_q == 0));
      p_free :
      assert (busy_q || (in_flight_q == 0 && !a_valid_q && !b_valid_q &&
                         acc_cnt_q == 0 && !widen_s1_q && !widen_s2_q));
      p_result : assert (i_add_valid == (node_return && (!unordered_q || returning_q.add)));
      p_add_live : assert (!i_add_valid || in_flight_q != 0);
      p_hold : assert (hold_q == (!unordered_q && wide_q && in_flight_q != 0));
    end
  end
`endif
endmodule
