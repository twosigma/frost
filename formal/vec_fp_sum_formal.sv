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

// Proves which operands every addition of a sum gets, for any mask, any gaps
// between the beats, any rounding mode and any operand value. The adder is left
// open: it returns arbitrary values and flags a fixed time after each launch.
//
// Addition n must add the n-th active element to the result of addition n-1, or
// to the seed when n is 0. The beat to follow is chosen freely at reset, so each
// check holds for every element. The result, its flags and the number of
// additions are checked when the sum completes.
//
// The ordered adder reads a widening addition's operands and controls until the
// clock that returns its result. p_widen_launch and p_widen_hold check that, as
// vec_ordered_sum does in simulation: from the clock after a widening launch
// through the returning clock, nothing launches and the operands, widths and
// rounding mode hold their values. p_prompt checks that an addition that need
// not wait launches at once, in the returning clock for a same-width one.
module vec_fp_sum_formal #(
    parameter int unsigned DEPTH = 32
) (
    input logic i_clk,
    i_rst,
    input logic i_open,
    input logic [1:0] i_aw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_owner,
    input logic [4:0] i_vd,
    input logic i_beat,
    i_last,
    input logic [1:0] i_active,
    input logic [1:0][63:0] i_data,
    input logic [63:0] i_seed,
    input logic i_take,
    // Clocks from a launch to its result, fixed during a sum.
    input logic [3:0] i_latency,
    input logic [63:0] i_add_result,
    input logic [4:0] i_add_flags,
    // The beat to follow, taken at reset
    input logic [$clog2(DEPTH)+1:0] i_watch_beat
);
  localparam int unsigned PtrBits = $clog2(DEPTH);
  // Eight registers give up to four times the queue's beats when FP16 elements
  // are widened. Counts reach the additions of the longest sum.
  typedef logic [PtrBits+3:0] count_t;
  typedef logic [PtrBits-1:0] slot_t;

  logic free, ready, done, owner, double, launch, add_valid;
  logic [4:0] vd, result_flags;
  logic [63:0] result, a, b;
  logic [1:0] aw, dw;
  logic [2:0] rm;
  vec_fp_sum #(
      .DEPTH(DEPTH)
  ) dut (
      .i_clk,
      .i_rst,
      .i_open,
      .i_aw,
      .i_dw,
      .i_rm,
      .i_owner,
      .i_vd,
      .o_free(free),
      .i_beat,
      .i_last,
      .i_active,
      .i_data,
      .i_seed,
      .o_ready(ready),
      .o_done(done),
      .i_take,
      .o_owner(owner),
      .o_vd(vd),
      .o_double(double),
      .o_result(result),
      .o_flags(result_flags),
      .o_add(launch),
      .o_add_aw(aw),
      .o_add_dw(dw),
      .o_add_rm(rm),
      .o_add_a(a),
      .o_add_b(b),
      .i_add_valid(add_valid),
      .i_add_result,
      .i_add_flags
  );

  // The sum as its ports show it
  logic past_valid = 1'b0;
  logic open_q, last_q, any_q, owner_q;
  logic [1:0] aw_q, dw_q;
  logic [2:0] rm_q;
  logic [4:0] vd_q, flags_q;
  logic [3:0] latency_q;
  logic [63:0] seed_q, latest_q;
  count_t beats_q, actives_q, launches_q, returns_q, returned;
  count_t longest;
  // Additions in flight, by age
  logic [14:0] flight_q;
  logic push, wide;
  assign push = i_beat && ready;
  // The sum in progress widens its elements.
  assign wide = aw_q != dw_q;
  // What the adder was given in the last clock.
  logic [134:0] held_q;
  assign add_valid = |(flight_q & (15'd1 << (latency_q - 4'd1)));
  assign returned  = returns_q + count_t'(add_valid);
  assign longest   = count_t'(4 * DEPTH);

  // The selected beat
  logic [PtrBits+1:0] beat;
  logic [1:0] active_q;
  logic [1:0][63:0] value_q;
  count_t before_q;

  function automatic logic [3:0] ones(input logic [14:0] bits);
    ones = '0;
    for (int k = 0; k < 15; k++) ones += 4'(bits[k]);
  endfunction
  function automatic count_t both(input logic [1:0] bits);
    both = count_t'(bits[0]) + count_t'(bits[1]);
  endfunction

  always_ff @(posedge i_clk) held_q <= {aw, dw, rm, a, b};

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (i_rst) begin
      beat <= i_watch_beat;
      open_q <= 1'b0;
      flight_q <= '0;
    end else begin
      flight_q <= {flight_q[13:0] & ~14'(15'd1 << (latency_q - 4'd1)), launch};
      if (i_open) open_q <= 1'b1;
      else if (i_take) open_q <= 1'b0;
    end
    if (i_open) begin
      {aw_q, dw_q, rm_q, owner_q, vd_q} <= {i_aw, i_dw, i_rm, i_owner, i_vd};
      latency_q <= i_latency;
      {last_q, any_q, flags_q} <= '0;
      {beats_q, actives_q, launches_q, returns_q} <= '0;
    end else begin
      if (push) begin
        beats_q <= beats_q + 1'b1;
        actives_q <= actives_q + both(i_active);
        last_q <= i_last;
        any_q <= any_q || |i_active;
        if (beats_q == 0) seed_q <= i_seed;
        if (beats_q == count_t'(beat)) begin
          active_q <= i_active;
          before_q <= actives_q;
          value_q  <= i_data;
        end
      end
      launches_q <= launches_q + count_t'(launch);
      returns_q  <= returned;
      if (add_valid) flags_q <= flags_q | i_add_flags;
    end
    if (add_valid) latest_q <= i_add_result;
    else if (push && beats_q == 0) latest_q <= i_seed;
  end

  // The executor's side of the interface
  always_ff @(posedge i_clk) begin
    if (!past_valid) a_reset : assume (i_rst);
    if (!i_rst) begin
      a_open : assume (!i_open || (free && i_latency >= 4));
      a_beat : assume (!i_beat || open_q);
      a_length : assume (!push || i_last || beats_q != longest - 1'b1);
      a_take : assume (!i_take || done);
    end
  end

  // What the adder gets
  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst && launch) begin
      p_open : assert (open_q && beats_q != 0 && launches_q < actives_q);
      p_controls : assert (aw == aw_q && dw == dw_q && rm == rm_q);
      p_turn : assert (flight_q == 0 || (add_valid && ones(flight_q) == 1));
      p_sum : assert (b == (add_valid ? i_add_result : latest_q));
      p_element0 :
      assert (beats_q <= count_t'(beat) || !active_q[0] ||
          launches_q != before_q || a == value_q[0]);
      p_element1 :
      assert (beats_q <= count_t'(beat) || !active_q[1] ||
          launches_q != before_q + count_t'(active_q[0]) || a == value_q[1]);
    end
  end

  // What the adder of vec_ordered_sum requires of a widening addition
  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst && wide && flight_q != 0) begin
      p_widen_launch : assert (!launch);
      p_widen_hold : assert ({aw, dw, rm, a, b} == held_q);
    end
  end

  // What the executor gets
  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst) begin
      p_free : assert (free == !open_q);
      if (done) begin
        p_done : assert (open_q && last_q && !launch && returned == launches_q);
        p_count : assert (launches_q == actives_q);
        p_result : assert (result == (!any_q ? seed_q : add_valid ? i_add_result : latest_q));
        p_flags :
        assert (result_flags == (!any_q ? 5'd0 : flags_q | (add_valid ? i_add_flags : 5'd0)));
        p_target : assert (owner == owner_q && vd == vd_q && double == (dw_q == 2'd3));
      end
      // Without a beat to wait for, a sum moves on every clock or waits for
      // an addition in flight.
      p_progress :
      assert (!open_q || done || launch || flight_q != 0 || dut.pop ||
          (dut.queued && dut.window_free) || (!last_q && ready));
      p_ready : assert (!open_q || last_q || ready || dut.count_q == (PtrBits + 1)'(DEPTH));
      // A waiting element launches once nothing is in flight, and in the clock
      // that returns a same-width result.
      p_prompt : assert (!dut.a_valid_q || (flight_q != 0 && (wide || !add_valid)) || launch);
    end
  end

  // The unit's registers in terms of the counts, which makes the checks above
  // inductive. The tasks prove them in groups: n_ for the counts and the control
  // state, s_ for the number of active elements before each waiting beat, b_ for
  // upper bounds of these numbers, o_ for the elements taken so far, d_ for the
  // values, and p_ above for the ports. A waiting beat's slot is its number
  // modulo DEPTH.
  count_t pops, taken;
  slot_t head_slot, beat_slot;
  logic seen, waits;
  count_t base_q[DEPTH];
  assign pops = beats_q - count_t'(dut.count_q);
  // A held element is one that has launched.
  assign taken = launches_q + count_t'(dut.a_valid_q && !dut.hold_q);
  assign head_slot = slot_t'(pops);
  assign beat_slot = slot_t'(beat);
  assign seen = beats_q > count_t'(beat);
  assign waits = seen && pops <= count_t'(beat);
  // Active elements before each waiting beat
  always_ff @(posedge i_clk) if (push) base_q[slot_t'(beats_q)] <= actives_q;

  logic check;
  assign check = past_valid && !i_rst && open_q;

  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst) begin
      n_open :
      assert (dut.busy_q == open_q && (open_q || !(dut.a_valid_q || dut.b_valid_q || ready ||
          dut.count_q != 0 || flight_q != 0)));
      // hold_q marks a widening addition in flight, whose element stays in a_q.
      n_hold : assert (dut.hold_q == (wide && flight_q != 0));
      n_held : assert (!dut.hold_q || dut.a_valid_q);
    end
    if (check) begin
      n_controls :
      assert (aw == aw_q && dw == dw_q && rm == rm_q &&
          owner == owner_q && vd == vd_q && latency_q >= 4 && dut.wide_q == wide);
      n_beats :
      assert (dut.first_q == (beats_q == 0) && dut.last_q == last_q &&
          any_q == (actives_q != 0) && actives_q <= beats_q << 1 &&
          (!last_q || (beats_q != 0 && !ready)) &&
          (!ready || dut.count_q != (PtrBits + 1)'(DEPTH)) &&
          beats_q <= longest - count_t'(!last_q));
      n_queue :
      assert (dut.count_q <= (PtrBits + 1)'(DEPTH) && count_t'(dut.count_q) <= beats_q &&
          dut.wr_q == slot_t'(beats_q) && dut.rd_q == head_slot &&
          dut.drained_q == (last_q && dut.count_q == 0));
      n_flight :
      assert (returns_q <= launches_q && launches_q <= taken && returns_q + count_t'(ones(
          flight_q
      )) == launches_q && (flight_q >> latency_q) == 0);
      n_flags : assert (dut.flags_q == flags_q && (returns_q != 0 || flags_q == 0));
      o_beat : assert (!waits || dut.active_q[beat_slot] == active_q);
      d_value0 : assert (!waits || dut.data_q[beat_slot][0] == value_q[0]);
      d_value1 : assert (!waits || dut.data_q[beat_slot][1] == value_q[1]);
      // b_q holds the running sum whenever no addition is in flight, and through
      // a widening one.
      n_turn :
      assert (ones(flight_q) <= 1 && dut.b_valid_q == (beats_q != 0 && (flight_q == 0 || wide)));
      n_bound : assert (taken <= (pops << 1) + count_t'(dut.second_q));
      d_sum : assert (!dut.b_valid_q || dut.b_q == latest_q);
      d_seed : assert (launches_q != 0 || beats_q == 0 || latest_q == seed_q);
      n_split : assert (!dut.second_q || dut.count_q != 0);
      o_second : assert (!dut.second_q || &dut.active_q[head_slot]);
      o_taken :
      assert (taken <= actives_q &&
          taken == (dut.count_q == 0 ? actives_q : base_q[head_slot] + count_t'(dut.second_q)));
      n_window : assert (!dut.a_valid_q || beats_q != 0);
      o_before : assert (!waits || base_q[beat_slot] == before_q);
      o_past0 :
      assert (!seen || !active_q[0] || (waits && !(dut.second_q && beat_slot == head_slot)) ||
          before_q < taken);
      o_past1 : assert (!seen || waits || !active_q[1] || before_q + count_t'(active_q[0]) < taken);
      d_element0 :
      assert (!seen || !active_q[0] || !dut.a_valid_q || dut.hold_q ||
          launches_q != before_q || dut.a_q == value_q[0]);
      d_element1 :
      assert (!seen || !active_q[1] || !dut.a_valid_q || dut.hold_q ||
          launches_q != before_q + count_t'(active_q[0]) || dut.a_q == value_q[1]);
    end
  end
  logic [PtrBits:0] beat_place;
  assign beat_place = {1'b0, beat_slot - head_slot} + 1'b1;
  for (genvar s = 0; s < int'(DEPTH); s++) begin : g_slot
    logic [PtrBits:0] place;
    assign place = {1'b0, slot_t'(s) - head_slot} + 1'b1;
    always_ff @(posedge i_clk) begin
      if (check) begin
        s_chain :
        assert (place >= dut.count_q || base_q[slot_t'(s+1)] == base_q[s] + both(dut.active_q[s]));
        s_tail : assert (place != dut.count_q || actives_q == base_q[s] + both(dut.active_q[s]));
        // Every waiting beat ends before the count so far, and one that is
        // older than the selected beat ends before that beat.
        b_total : assert (place > dut.count_q || base_q[s] + both(dut.active_q[s]) <= actives_q);
        b_older :
        assert (!waits || place >= beat_place || base_q[s] + both(dut.active_q[s]) <= before_q);
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst) begin
      c_order : cover (done && beats_q == 2 && actives_q == 3);
      c_empty : cover (done && !any_q);
      c_full : cover (i_beat && !ready && open_q && !last_q);
      c_skip : cover (check && dut.pop && !(|dut.head_active));
      // A second widening addition, and a same-width one in the returning clock
      c_widen : cover (check && wide && launch && launches_q == 1);
      c_back : cover (check && !wide && launch && add_valid);
    end
    c_reset : cover (past_valid && i_rst && flight_q != 0);
  end
endmodule
