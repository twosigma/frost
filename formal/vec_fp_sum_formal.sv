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
// between the beats, any rounding mode and any operand value.
//
// In ordered mode (UNORDERED == 0), the adder is left open: it returns
// arbitrary values and flags a fixed time (3 to 15 clocks) after each launch.
// Addition n must add the n-th active element to the result of addition n-1,
// or to the seed when n is 0.
//
// In unordered mode two copies share widths, length, data, gaps and take
// but have independent masks. They must consume the same source positions
// and pair the same children, including the seed and the returning nodes.
// Each mask independently selects add, copy or empty at those nodes.
// Check the routing on arbitrary bits, including the delay of a copy, and
// use XOR on a watched bit as a separate conservation check. The physical
// same-width return times are three, four and five clocks. Adder flags are
// arbitrary. Widening data and invalid are checked from raw source fields.
module vec_fp_sum_formal #(
    parameter int unsigned DEPTH = 32,
    parameter bit UNORDERED = 1'b0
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
    i_other_mask,
    input logic [1:0][63:0] i_data,
    input logic [63:0] i_seed,
    input logic i_take,
    // Clocks from a launch to its result, fixed during a sum.
    input logic [3:0] i_latency,
    input logic [63:0] i_add_result,
    input logic [4:0] i_add_flags,
    input logic [63:0] i_peer_result,
    input logic [4:0] i_peer_flags,
    // The beat and bit position to follow, taken at reset
    input logic [$clog2(DEPTH)+1:0] i_watch_beat,
    input logic i_check_xor,
    input logic [5:0] i_watch_bit
);
  localparam int unsigned PtrBits = $clog2(DEPTH);
  // Eight registers give up to four times the queue's beats when FP16 elements
  // are widened. Counts reach the additions of the longest sum.
  typedef logic [PtrBits+3:0] count_t;
  typedef logic [PtrBits-1:0] slot_t;

  logic free, ready, done, owner, double, launch, add_valid;
  logic [4:0] vd, result_flags;
  logic [63:0] result, a, b, add_result_in;
  logic [1:0] aw, dw;
  logic [2:0] rm;
  // At open i_active[1] describes the length. Each following beat has
  // two independent mask bits. The odd tail is outside both masks.
  logic odd_q;
  logic [1:0] in_range, active;
  assign in_range = {!(UNORDERED && i_last && odd_q), 1'b1};
  assign active   = i_open ? i_active : i_active & in_range;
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
      .i_active(active),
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
      .i_add_result(add_result_in),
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
  logic [14:0] flight_q, flight_bit_q;
  logic [5:0] bit_pos_q;
  logic check_xor_q;
  logic push, wide;
  assign push = i_beat && ready;
  // The sum in progress widens its elements.
  assign wide = aw_q != dw_q;
  // What the adder was given in the last clock.
  logic [134:0] held_q;
  assign add_valid = |(flight_q & (15'd1 << (latency_q - 4'd1)));
  always_comb begin
    add_result_in = i_add_result;
    if (UNORDERED && check_xor_q) add_result_in[bit_pos_q] = flight_bit_q[latency_q-4'd1];
  end
  assign returned = returns_q + count_t'(add_valid);
  assign longest  = count_t'(4 * DEPTH);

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
      bit_pos_q <= i_watch_bit;
      check_xor_q <= i_check_xor;
      open_q <= 1'b0;
      flight_q <= '0;
    end else begin
      flight_q <= {flight_q[13:0] & ~14'(15'd1 << (latency_q - 4'd1)), launch};
      if (i_open) open_q <= 1'b1;
      else if (i_take) open_q <= 1'b0;
    end
    if (UNORDERED) begin
      flight_bit_q <= {flight_bit_q[13:0], a[bit_pos_q] ^ b[bit_pos_q]};
    end
    if (i_open) begin
      {aw_q, dw_q, rm_q, owner_q, vd_q} <= {i_aw, i_dw, i_rm, i_owner, i_vd};
      odd_q <= !i_active[1];
      latency_q <= !UNORDERED ? i_latency : (i_dw == 3 ? 5 : i_dw == 2 ? 4 : 3);
      {last_q, any_q, flags_q} <= '0;
      {beats_q, actives_q, launches_q, returns_q} <= '0;
    end else begin
      if (push) begin
        beats_q <= beats_q + 1'b1;
        actives_q <= actives_q + both(active);
        last_q <= i_last;
        any_q <= any_q || |active;
        if (beats_q == 0) seed_q <= i_seed;
        if (beats_q == count_t'(beat)) begin
          active_q <= active;
          before_q <= actives_q;
          value_q  <= i_data;
        end
      end
      launches_q <= launches_q + count_t'(launch);
      returns_q  <= returned;
      if (add_valid) flags_q <= flags_q | i_add_flags;
    end
    if (add_valid) latest_q <= add_result_in;
    else if (push && beats_q == 0) latest_q <= i_seed;
  end

  // The executor's side of the interface
  always_ff @(posedge i_clk) begin
    if (!past_valid) a_reset : assume (i_rst);
    if (!i_rst) begin
      a_open : assume (!i_open || (free && i_latency >= 3 && i_last == UNORDERED));
      a_beat : assume (!i_beat || open_q);
      a_length : assume (!push || i_last || beats_q != longest - 1'b1);
      a_take : assume (!i_take || done);
    end
  end

  count_t pops;
  slot_t head_slot, beat_slot;
  logic seen, waits;
  count_t base_q[DEPTH];
  assign pops = beats_q - count_t'(dut.count_q);
  assign head_slot = slot_t'(pops);
  assign beat_slot = slot_t'(beat);
  assign seen = beats_q > count_t'(beat);
  assign waits = seen && pops <= count_t'(beat);
  // Active elements before each waiting beat
  always_ff @(posedge i_clk) if (push) base_q[slot_t'(beats_q)] <= actives_q;

  logic check;
  assign check = past_valid && !i_rst && open_q;

  logic [PtrBits:0] beat_place;
  assign beat_place = {1'b0, beat_slot - head_slot} + 1'b1;
  for (genvar s = 0; s < int'(DEPTH); s++) begin : g_slot
    logic [PtrBits:0] place;
    assign place = {1'b0, slot_t'(s) - head_slot} + 1'b1;
    always_ff @(posedge i_clk) begin
      if (check) begin
        n_turns :
        assert (place > dut.count_q || dut.two_turns_q[s] == (UNORDERED || (&dut.active_q[s])));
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

  if (!UNORDERED) begin : g_ordered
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

    // A held element is one that has launched.
    count_t taken;
    assign taken = launches_q + count_t'(dut.a_valid_q && !dut.hold_q);

    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        n_open :
        assert (dut.busy_q == open_q && !dut.unordered_q && !dut.widen_s1_q &&
            !dut.widen_s2_q && dut.acc_cnt_q == 2'd0 &&
            (open_q || !(dut.a_valid_q || dut.b_valid_q || ready ||
            dut.count_q != 0 || flight_q != 0 || dut.in_flight_q != 4'd0)));
        // hold_q marks a widening addition in flight, whose element stays in a_q.
        n_hold : assert (dut.hold_q == (wide && flight_q != 0));
        n_held : assert (!dut.hold_q || dut.a_valid_q);
      end
      if (check) begin
        n_controls :
        assert (aw == aw_q && dw == dw_q && rm == rm_q &&
            owner == owner_q && vd == vd_q && latency_q >= 3 && dut.wide_q == wide);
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
        )) == launches_q && (flight_q >> latency_q) == 0 && dut.in_flight_q == ones(
            flight_q
        ));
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
        o_past1 :
        assert (!seen || waits || !active_q[1] || before_q + count_t'(active_q[0]) < taken);
        d_element0 :
        assert (!seen || !active_q[0] || !dut.a_valid_q || dut.hold_q ||
            launches_q != before_q || dut.a_q == value_q[0]);
        d_element1 :
        assert (!seen || !active_q[1] || !dut.a_valid_q || dut.hold_q ||
            launches_q != before_q + count_t'(active_q[0]) || dut.a_q == value_q[1]);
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
  end else begin : g_unordered
    // A second copy sees the same descriptor and beat stream. In particular
    // only the low bit of vl, carried on open, can shorten the last beat.
    // Arbitrary arithmetic payloads cannot influence position selection.
    logic other_ready, other_free, other_done, other_add, other_valid;
    logic [4:0] other_flight_q;
    logic [63:0] other_a, other_b;
    assign other_valid = open_q && other_flight_q[latency_q-1];
    always_ff @(posedge i_clk) begin
      if (i_rst || i_open) other_flight_q <= '0;
      else other_flight_q <= {other_flight_q[3:0], other_add};
    end
    vec_fp_sum #(
        .DEPTH(DEPTH)
    ) peer (
        .i_clk,
        .i_rst,
        .i_open,
        .i_aw,
        .i_dw,
        .i_rm,
        .i_owner,
        .i_vd,
        .o_free(other_free),
        .i_beat,
        .i_last,
        .i_active(i_open ? i_active : i_other_mask & in_range),
        .i_data,
        .i_seed,
        .o_ready(other_ready),
        .o_done(other_done),
        .i_take,
        .o_owner(),
        .o_vd(),
        .o_double(),
        .o_result(),
        .o_flags(),
        .o_add(other_add),
        .o_add_aw(),
        .o_add_dw(),
        .o_add_rm(),
        .o_add_a(other_a),
        .o_add_b(other_b),
        .i_add_valid(other_valid),
        .i_add_result(i_peer_result),
        .i_add_flags(i_peer_flags)
    );

    // Label a leaf by its position (1..vl), the seed by zero, and an
    // internal node by its creation number in a separate namespace.
    // The labels follow physical FIFO slots, not active element counts.
    typedef logic [PtrBits+4:0] tag_t;
    tag_t leaf_q[2], s1_q[2], s2_q[2], front_q[2], back_q[2], serial_q[2];
    tag_t ancestors_q[2][5], x_tag[2], left_tag[2], return_tag[2];
    logic [1:0] turn, upper, fresh, merge, ret, load;
    logic [1:0] used[2];
    count_t first_pos[2];
    assign turn = {peer.queued, dut.queued};
    assign upper = {peer.second, dut.second};
    assign fresh = {peer.u_x_valid, dut.u_x_valid};
    assign merge = {peer.u_add, dut.u_add};
    assign ret = {peer.returning_q.valid, dut.returning_q.valid};
    assign load = {peer.seed_load, dut.seed_load};
    assign used[0] = dut.acc_cnt_q;
    assign used[1] = peer.acc_cnt_q;
    assign first_pos[0] = (beats_q - count_t'(dut.count_q)) << 1;
    assign first_pos[1] = (beats_q - count_t'(peer.count_q)) << 1;
    // Check that the physical slots carry the payloads of those labels.
    // Model the FIFO after removing the two children, before appending a
    // return. At most one old partial or arriving leaf can be left over.
    typedef struct packed {
      logic live;
      logic [63:0] data;
    } value_t;
    value_t front[2], back[2], incoming[2], arrival[2], answer[2], read_leaf[2];
    logic [1:0] latched;
    assign front[0] = {dut.b_live_q, dut.b_q};
    assign front[1] = {peer.b_live_q, peer.b_q};
    assign back[0] = {dut.acc1_live_q, dut.acc1_q};
    assign back[1] = {peer.acc1_live_q, peer.acc1_q};
    assign incoming[0] = {dut.a_live_q, dut.a_q};
    assign incoming[1] = {peer.a_live_q, peer.a_q};
    assign latched = {peer.a_valid_q, dut.a_valid_q};
    assign arrival[0] = {dut.u_x_live, dut.u_x_data};
    assign arrival[1] = {peer.u_x_live, peer.u_x_data};
    assign answer[0] = {dut.returning_q.live, add_valid ? add_result_in : dut.returning_q.data};
    assign answer[1] = {peer.returning_q.live, other_valid ? i_peer_result : peer.returning_q.data};
    assign read_leaf[0] = {dut.head_active[dut.second_q], dut.head[dut.second_q]};
    assign read_leaf[1] = {peer.head_active[peer.second_q], peer.head[peer.second_q]};
    for (genvar m = 0; m < 2; m++) begin : g_tags
      value_t first;
      always_comb begin
        if (load[m]) first = {1'b1, i_seed};
        else if (fresh[m] && used[m] == 0) first = arrival[m];
        else if (fresh[m] && used[m] == 2) first = back[m];
        else if (!fresh[m] && used[m] == 1) first = front[m];
        else first = answer[m];
      end
      always_ff @(posedge i_clk) begin
        if (check && !$past(i_open)) begin
          p_read : assert (!latched[m] || incoming[m] == $past(read_leaf[m]));
          p_front : assert (used[m] == 0 || front[m] == $past(first));
          p_back : assert (used[m] != 2 || ($past(ret[m]) && back[m] == $past(answer[m])));
        end
      end
      assign x_tag[m] = wide ? s2_q[m] : leaf_q[m];
      assign left_tag[m] = fresh[m] ? x_tag[m] : back_q[m];
      assign return_tag[m] = ancestors_q[m][latency_q-1];
      always_ff @(posedge i_clk) begin
        if (i_open) serial_q[m] <= {1'b1, count_t'(0)};
        else if (merge[m]) serial_q[m] <= serial_q[m] + 1'b1;
        if (turn[m]) leaf_q[m] <= tag_t'(first_pos[m]) + tag_t'(upper[m]) + 1'b1;
        s1_q[m] <= leaf_q[m];
        s2_q[m] <= s1_q[m];
        ancestors_q[m][0] <= serial_q[m];
        for (int k = 1; k < 5; k++) ancestors_q[m][k] <= ancestors_q[m][k-1];
        if (load[m]) front_q[m] <= '0;
        else if (fresh[m] && used[m] == 0) front_q[m] <= x_tag[m];
        else if (fresh[m] && used[m] == 2) front_q[m] <= back_q[m];
        else if (ret[m] && (used[m] == 0 || merge[m])) front_q[m] <= return_tag[m];
        if (ret[m]) back_q[m] <= return_tag[m];
        if (i_open) begin
          {leaf_q[m], s1_q[m], s2_q[m], front_q[m], back_q[m]} <= '0;
          for (int k = 0; k < 5; k++) ancestors_q[m][k] <= '0;
        end
      end
    end

    for (genvar s = 0; s < int'(DEPTH); s++) begin : g_peer
      wire [PtrBits:0] place = {1'b0, slot_t'(s) - head_slot} + 1'b1;
      always_ff @(posedge i_clk) begin
        if (check) n_split_peer : assert (place > dut.count_q || peer.two_turns_q[s]);
      end
    end
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        n_schedule :
        assert ({free, ready, done, dut.busy_q, dut.unordered_q, dut.count_q, dut.in_flight_q,
                 dut.a_valid_q, dut.acc_cnt_q, dut.widen_s1_q, dut.widen_s2_q,
                 dut.b_valid_q, dut.hold_q, dut.returning_q.valid} ==
                {other_free, other_ready, other_done, peer.busy_q, peer.unordered_q,
                 peer.count_q, peer.in_flight_q, peer.a_valid_q, peer.acc_cnt_q,
                 peer.widen_s1_q, peer.widen_s2_q, peer.b_valid_q, peer.hold_q,
                 peer.returning_q.valid});
      end
      if (check) begin
        n_geometry :
        assert ({dut.first_q, dut.last_q, dut.drained_q, dut.odd_q, dut.wide_q, dut.o_add_dw,
                 dut.wr_q, dut.rd_q, dut.second_q} ==
                {peer.first_q, peer.last_q, peer.drained_q, peer.odd_q, peer.wide_q,
                 peer.o_add_dw, peer.wr_q, peer.rd_q, peer.second_q});
        n_route :
        assert (upper[0] == dut.second_q && turn[0] == turn[1] && upper[0] == upper[1] &&
            dut.pop == peer.pop &&
            fresh[0] == fresh[1] && load[0] == load[1] && merge[0] == merge[1]);
        n_labels :
        assert (serial_q[0] == serial_q[1] && leaf_q[0] == leaf_q[1] &&
            s1_q[0] == s1_q[1] && s2_q[0] == s2_q[1] &&
            front_q[0] == front_q[1] && back_q[0] == back_q[1]);

        p_same_children :
        assert (!merge[0] || (left_tag[0] == left_tag[1] && front_q[0] == front_q[1]));
        p_same_return : assert (!ret[0] || return_tag[0] == return_tag[1]);
      end
    end

    // Exact widening by normalizing the source in its own format. No DUT
    // exponent, shifted fraction, or invalid output enters this reference.
    function automatic logic snan(input logic [63:0] raw, input logic dbl);
      return dbl ? (&raw[30:23] && !raw[22] && |raw[21:0]) : (&raw[14:10] && !raw[9] && |raw[8:0]);
    endfunction
    function automatic logic [63:0] extend_fp(input logic [63:0] raw, input logic dbl);
      logic [10:0] exp;
      logic [23:0] sig;
      logic sign;
      sign = dbl ? raw[31] : raw[15];
      exp  = dbl ? 11'(raw[30:23]) : 11'(raw[14:10]);
      sig  = dbl ? {1'b0, raw[22:0]} : {1'b0, raw[9:0], 13'b0};
      if (exp == (dbl ? 255 : 31)) begin
        if (sig != 0) return dbl ? 64'h7ff8000000000000 : 64'h7fc00000;
        exp = '1;
      end else if (exp != 0) exp = exp + (dbl ? 896 : 112);
      else if (sig != 0) begin
        exp = dbl ? 897 : 113;
        for (int k = 0; k < 23; k++) begin
          if (!sig[23]) begin
            sig = sig << 1;
            exp = exp - 1'b1;
          end
        end
      end
      return dbl ? {sign, exp, sig[22:0], 29'b0} : {32'b0, sign, exp[7:0], sig[22:0]};
    endfunction

    count_t entered_q, a_idx, taken_u;
    logic entered_xor_q, expected_xor_q, pool_xor, flight_xor, queue_xor;
    logic [4:0] pending, pending_live, pending_add, pending_bit;
    logic a_live, s1_live, s2_live, enter;
    logic [63:0] raw1_q, raw2_q;
    logic live1_q, live2_q, invalid_q, expected_inv;
    logic input_nv_q, popped_nv_q, a_nv, pending_nv;
    logic [4:0] expected_flags;

    assign a_live = dut.a_valid_q && dut.a_live_q;
    assign s1_live = dut.widen_s1_q && dut.widen_live_s1_q;
    assign s2_live = dut.widen_s2_q && dut.widen_live_s2_q;
    assign enter = dut.u_x_valid && dut.u_x_live;
    assign a_idx = entered_q + count_t'(s1_live) + count_t'(s2_live);
    assign taken_u = a_idx + count_t'(a_live);
    assign a_nv = a_live && wide && snan(dut.a_q, dw_q == 3);
    assign expected_inv = live2_q && snan(raw2_q, dw_q == 3);
    assign expected_flags = flags_q | (add_valid ? i_add_flags : 5'd0) | {input_nv_q, 4'b0};

    for (genvar k = 0; k < 4; k++) begin : g_flight
      assign pending[k] = dut.pipe_q[k].valid;
      assign pending_live[k] = pending[k] && dut.pipe_q[k].live;
      assign pending_add[k] = pending[k] && dut.pipe_q[k].add;
      assign pending_bit[k] = dut.pipe_q[k].data[bit_pos_q];
    end
    assign pending[4] = dut.returning_q.valid;
    assign pending_live[4] = pending[4] && dut.returning_q.live;
    assign pending_add[4] = pending[4] && dut.returning_q.add;
    assign pending_bit[4] = dut.returning_q.data[bit_pos_q];
    assign pool_xor = (dut.b_live_q && dut.b_q[bit_pos_q]) ^
        (dut.acc1_live_q && dut.acc1_q[bit_pos_q]);
    assign flight_xor = ^(flight_q & flight_bit_q) ^ ^(pending_bit & pending_live & ~pending_add);

    // Per-beat prefix of independently accepted widening exceptions.
    logic prior_nv[DEPTH], beat_nv[DEPTH];
    assign pending_nv = invalid_q || expected_inv || (live1_q && snan(raw1_q, dw_q == 3));
    always_ff @(posedge i_clk) begin
      if (push) prior_nv[slot_t'(beats_q)] <= input_nv_q;
    end
    for (genvar s = 0; s < int'(DEPTH); s++) begin : g_nv
      wire [PtrBits:0] place = {1'b0, slot_t'(s) - head_slot} + 1'b1;
      assign beat_nv[s] = wide && ((dut.active_q[s][0] && snan(
          dut.data_q[s][0], dw_q == 3
      )) || (dut.active_q[s][1] && snan(
          dut.data_q[s][1], dw_q == 3
      )));
      always_ff @(posedge i_clk) begin
        if (check) begin
          s_nv_chain :
          assert (place >= dut.count_q || prior_nv[slot_t'(s+1)] == (prior_nv[s] || beat_nv[s]));
          s_nv_tail : assert (place != dut.count_q || input_nv_q == (prior_nv[s] || beat_nv[s]));
        end
      end
    end

    always_comb begin
      queue_xor = 1'b0;
      if (DEPTH <= 8) begin
        for (int s = 0; s < int'(DEPTH); s++) begin
          logic [PtrBits:0] pl;
          pl = {1'b0, slot_t'(s) - head_slot} + 1'b1;
          if (pl <= dut.count_q) begin
            if (dut.active_q[s][0] && !(dut.second_q && slot_t'(s) == head_slot))
              queue_xor ^= dut.data_q[s][0][bit_pos_q];
            if (dut.active_q[s][1]) queue_xor ^= dut.data_q[s][1][bit_pos_q];
          end
        end
      end
    end

    always_ff @(posedge i_clk) begin
      raw1_q <= dut.a_q;
      raw2_q <= raw1_q;
      if (i_rst || i_open) begin
        entered_q <= '0;
        entered_xor_q <= 1'b0;
        expected_xor_q <= 1'b0;
        live1_q <= 1'b0;
        live2_q <= 1'b0;
        invalid_q <= 1'b0;
        input_nv_q <= 1'b0;
        popped_nv_q <= 1'b0;
      end else begin
        live1_q <= a_live && wide;
        live2_q <= live1_q;
        invalid_q <= invalid_q || expected_inv;
        popped_nv_q <= popped_nv_q || a_nv;
        if (enter) entered_q <= entered_q + 1'b1;
        if (push && beats_q == 0) entered_xor_q <= i_seed[bit_pos_q];
        else if (enter) entered_xor_q <= entered_xor_q ^ dut.u_x_data[bit_pos_q];
        if (push) begin
          input_nv_q <= input_nv_q || (wide && ((active[0] && snan(
              i_data[0], dw_q == 3
          )) || (active[1] && snan(
              i_data[1], dw_q == 3
          ))));
          expected_xor_q <= expected_xor_q ^ (beats_q == 0 ? i_seed[bit_pos_q] : 1'b0) ^
                            (active[0] ? i_data[0][bit_pos_q] : 1'b0) ^
                            (active[1] ? i_data[1][bit_pos_q] : 1'b0);
        end
      end
    end

    // Count structural nodes separately from actual adds. Even an empty
    // node must return on schedule. Only live nodes carry a conserved bit.
    count_t outstanding, positions;
    assign outstanding = count_t'(dut.b_live_q) + count_t'(dut.acc1_live_q) + count_t'(ones(
        15'(pending_live)
    ));
    assign positions = (pops << 1) + count_t'(dut.second_q) - count_t'(odd_q && dut.drained_q);
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        p_free : assert (free == !open_q);
        n_open :
        assert (dut.busy_q == open_q && (!open_q || dut.unordered_q) && !dut.b_valid_q &&
            !dut.hold_q && (open_q || !(dut.a_valid_q || dut.widen_s1_q || dut.widen_s2_q ||
            dut.acc_cnt_q != 2'd0 || dut.in_flight_q != 4'd0 || ready || |pending ||
            dut.b_live_q || dut.acc1_live_q || dut.count_q != 0 || flight_q != 0)));
        if (launch) begin
          p_open : assert (open_q && beats_q != 0 && launches_q < actives_q);
          p_controls : assert (aw == dw_q && dw == dw_q && rm == rm_q);
        end
        if (done) begin
          p_done : assert (open_q && last_q && !launch && returned == launches_q);
          p_count : assert (launches_q == actives_q);
          p_nodes : assert (count_t'(serial_q[0]) == (beats_q << 1) - count_t'(odd_q));
          p_result :
          assert (!check_xor_q || (result[bit_pos_q] == entered_xor_q &&
              (DEPTH > 8 || wide || result[bit_pos_q] == expected_xor_q)));
          p_empty : assert (any_q || (result == seed_q && result_flags == 5'd0));
          p_flags : assert (result_flags == expected_flags);
          p_target : assert (owner == owner_q && vd == vd_q && double == (dw_q == 2'd3));
        end
        p_progress :
        assert (!open_q || done || merge[0] || |pending || dut.pop || dut.queued ||
            dut.a_valid_q || dut.widen_s1_q || dut.widen_s2_q || (!last_q && ready));
        p_ready : assert (!open_q || last_q || ready || dut.count_q == (PtrBits + 1)'(DEPTH));
      end
      if (check) begin
        n_controls :
        assert (aw == dw_q && dw == dw_q && rm == rm_q && dut.odd_q == odd_q &&
            owner == owner_q && vd == vd_q && dut.wide_q == wide &&
            latency_q == (dw_q == 3 ? 5 : dw_q == 2 ? 4 : 3));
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
        assert (returns_q <= launches_q && returns_q + count_t'(ones(
            flight_q
        )) == launches_q && (flight_q >> latency_q) == 0 && dut.in_flight_q == ones(
            15'(pending)
        ) && dut.acc_cnt_q <= 2'd2);
        n_calendar :
        assert (pending_add[4] == add_valid &&
            (pending[3:0] >> (latency_q-1)) == 0 &&
            pending_add[3:0] == (flight_q[3:0] & 4'((1 << (latency_q-1))-1)) &&
            (pending_add & ~pending_live) == 0);
        n_peer_calendar :
        assert ((ret[1] && peer.returning_q.add) == other_valid &&
            {peer.pipe_q[3].valid && peer.pipe_q[3].add,
             peer.pipe_q[2].valid && peer.pipe_q[2].add,
             peer.pipe_q[1].valid && peer.pipe_q[1].add,
             peer.pipe_q[0].valid && peer.pipe_q[0].add} ==
            (other_flight_q[3:0] & 4'((1 << (latency_q-1))-1)));
        n_peer_occupancy :
        assert ((!peer.b_live_q || used[1] != 0) && (!peer.acc1_live_q || used[1] == 2));
        n_occupancy :
        assert ((!dut.b_live_q || used[0] != 0) && (!dut.acc1_live_q || used[0] == 2));
        n_widen : assert (wide || (!dut.widen_s1_q && !dut.widen_s2_q));
        n_window :
        assert (beats_q != 0 || (!dut.a_valid_q && !dut.widen_s1_q && !dut.widen_s2_q &&
            dut.acc_cnt_q == 2'd0 && flight_q == 0 && pending == 0 && entered_q == 0));
        n_conserve :
        assert (entered_q <= taken_u && launches_q <= entered_q &&
            (beats_q == 0 || (outstanding >= 1 && outstanding + launches_q == 1 + entered_q)));
        n_positions :
        assert (count_t'(serial_q[0]) + count_t'(dut.acc_cnt_q) + count_t'(dut.in_flight_q) +
            count_t'(dut.a_valid_q) + count_t'(dut.widen_s1_q) + count_t'(dut.widen_s2_q) ==
            positions + count_t'(beats_q != 0));
        n_bound : assert (taken_u <= (pops << 1) + count_t'(dut.second_q));
        n_split : assert (!dut.second_q || dut.count_q != 0);
        o_second : assert (!dut.second_q || (dut.second && dut.pop && dut.two_turns));
        o_beat : assert (!waits || dut.active_q[beat_slot] == active_q);
        d_value0 : assert (!waits || dut.data_q[beat_slot][0] == value_q[0]);
        d_value1 : assert (!waits || dut.data_q[beat_slot][1] == value_q[1]);
        o_before : assert (!waits || base_q[beat_slot] == before_q);
        o_taken :
        assert (taken_u <= actives_q && taken_u == (dut.count_q == 0 ? actives_q :
            base_q[head_slot] + count_t'(dut.second_q && dut.active_q[head_slot][0])));
        o_past0 :
        assert (!seen || !active_q[0] || (waits && !(dut.second_q && beat_slot == head_slot)) ||
            before_q < taken_u);
        o_past1 :
        assert (!seen || waits || !active_q[1] || before_q + count_t'(active_q[0]) < taken_u);
        o_tail :
        assert (!odd_q || !last_q || dut.count_q == 0 || !dut.active_q[slot_t'(beats_q-1)][1]);
        d_empty_flags : assert (any_q || (flags_q == 5'd0 && !input_nv_q));
        d_window : assert (beats_q != 0 || (!entered_xor_q && !expected_xor_q));
        d_widen_inv :
        assert (live1_q == s1_live && live2_q == s2_live && dut.u_x_inv == expected_inv &&
            (!dut.widen_s1_q || dut.widen_inv == snan(
            raw1_q, dw_q == 3
        )) && (!dut.widen_s2_q || dut.widen_inv_q == snan(
            raw2_q, dw_q == 3
        )));
        d_widen_data :
        assert ((!dut.widen_s1_q || dut.widen_out == extend_fp(
            raw1_q, dw_q == 3
        )) && (!dut.widen_s2_q || dut.u_x_data == extend_fp(
            raw2_q, dw_q == 3
        )));
        d_nv_count :
        assert ((popped_nv_q || a_nv) == (dut.count_q == 0 ? input_nv_q :
            (prior_nv[head_slot] || (wide && dut.second_q && dut.active_q[head_slot][0] &&
             snan(
            dut.data_q[head_slot][0], dw_q == 3
        )))));
        d_nv_pipe : assert (popped_nv_q == pending_nv);
        d_flags : assert (dut.flags_q == (flags_q | {invalid_q, 4'b0}));
        d_element0 :
        assert (!seen || !active_q[0] || !a_live || a_idx != before_q || dut.a_q == value_q[0]);
        d_element1 :
        assert (!seen || !active_q[1] || !a_live ||
            a_idx != before_q + count_t'(active_q[0]) || dut.a_q == value_q[1]);
        d_seed :
        assert (any_q || beats_q == 0 || ((!dut.b_live_q || dut.b_q == seed_q) &&
            (!dut.acc1_live_q || dut.acc1_q == seed_q) &&
            (!pending_live[4] || dut.returning_q.data == seed_q) &&
            entered_xor_q == seed_q[bit_pos_q]));

        d_pool_sum :
        assert (!check_xor_q || beats_q == 0 || ((pool_xor ^ flight_xor) == entered_xor_q));
        d_total_sum :
        assert (DEPTH > 8 || wide || beats_q == 0 ||
            ((entered_xor_q ^ (a_live ? dut.a_q[bit_pos_q] : 1'b0) ^ queue_xor) ==
             expected_xor_q));
      end
    end

    for (genvar k = 0; k < 5; k++) begin : g_ancestor
      always_ff @(posedge i_clk) begin
        if (check) n_ancestor : assert (ancestors_q[0][k] == ancestors_q[1][k]);
      end
      if (k < 4) begin : g_stage
        always_ff @(posedge i_clk) begin
          if (past_valid && !i_rst) n_age : assert (dut.pipe_q[k].valid == peer.pipe_q[k].valid);
          if (check)
            d_seed_age : assert (any_q || !pending_live[k] || dut.pipe_q[k].data == seed_q);
        end
        if (k > 0) begin : g_delay
          always_ff @(posedge i_clk) begin
            if (check && !$past(i_open)) begin
              p_copy_age :
              assert (!pending[k] || (pending_live[k] == $past(
                  pending_live[k-1]
              ) && pending_bit[k] == $past(
                  pending_bit[k-1]
              )));
              p_peer_age :
              assert (!peer.pipe_q[k].valid || peer.pipe_q[k] == $past(peer.pipe_q[k-1]));
            end
          end
        end
      end
    end

    // Verify the labelled transitions against the actual operand and copy
    // data paths. The watched bit is arbitrary, including on every return.
    logic left, right, left_bit, right_bit, copy_bit;
    assign left = fresh[0] ? enter : dut.acc1_live_q;
    assign right = dut.b_live_q;
    assign left_bit = fresh[0] ? dut.u_x_data[bit_pos_q] : dut.acc1_q[bit_pos_q];
    assign right_bit = dut.b_q[bit_pos_q];
    assign copy_bit = left ? left_bit : right_bit;
    always_ff @(posedge i_clk) begin
      if (check) begin
        p_operands : assert (!merge[0] || (a[bit_pos_q] == left_bit && b[bit_pos_q] == right_bit));
        p_operation : assert (launch == (merge[0] && left && right));
        p_other_operation :
        assert (other_add == (merge[1] && peer.b_live_q &&
            (fresh[1] ? peer.u_x_live : peer.acc1_live_q)));
        p_other_operands :
        assert (!merge[1] || (other_b == peer.b_q &&
            other_a == (fresh[1] ? peer.u_x_data : peer.acc1_q)));
        if (!$past(i_open)) begin
          p_copy :
          assert (pending[0] == $past(
              merge[0]
          ) && (!pending[0] || (pending_live[0] == $past(
              left || right
          ) && (pending_add[0] || !pending_live[0] || pending_bit[0] == $past(
              copy_bit
          )))));
          p_other_copy :
          assert (!peer.pipe_q[0].valid || (peer.pipe_q[0].live == $past(
              peer.left_live || peer.b_live_q
          ) && peer.pipe_q[0].add == $past(
              other_add
          ) && peer.pipe_q[0].data == $past(
              peer.left_live ? other_a : other_b
          )));
          p_return : assert (!ret[0] || dut.returning_q == $past(dut.pipe_q[latency_q-2]));
          p_other_return : assert (!ret[1] || peer.returning_q == $past(peer.pipe_q[latency_q-2]));
        end
      end
    end

    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        c_u_multi : cover (done && beats_q == 3 && actives_q == 5);
        c_u_pipe : cover (check && ones(flight_q) >= 4'd3 && launch);
        c_u_pool2 : cover (check && dut.acc_cnt_q == 2'd2 && launch);
        c_u_widen :
        cover (done && wide && actives_q >= 3 && result_flags[4] &&
            input_nv_q && !(|flags_q) && !add_valid);
        c_u_empty : cover (done && !any_q);
        c_u_full : cover (i_beat && !ready && open_q && !last_q);
        c_u_copy : cover (check && merge[0] && !launch && other_add && right && !left);
        c_u_join :
        cover (done && other_done && beats_q == 2 && odd_q && actives_q == 2 &&
            dut.active_q[0] == 2'b10 && peer.active_q[0] == 2'b11 && peer.active_q[1][0]);
      end
      c_u_reset : cover (past_valid && i_rst && ones(flight_q) >= 4'd2);
    end
  end
endmodule
