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

// The producer's read/write union includes its destinations, and it allocates
// only an admissible owner. Each reserve requires fewer than 63 pending
// writes before the edge, including when a write returns on that edge.
// Returns name live owners. Writes consume a reservation. Finish may
// coincide with the last reserve and prevents subsequent reservations.
// Events otherwise vary independently and reset can recur.
module vec_fp_contexts_formal (
    input logic i_clk,
    i_rst,
    i_allocate,
    i_overlap,
    input logic [31:0] i_rw_mask,
    i_wr_mask,
    input logic i_query_overlap,
    input logic [31:0] i_query_rw_mask,
    i_query_wr_mask,
    input logic [1:0] i_forward,
    input logic [4:0] i_forward_addr,
    input logic [31:0] o_forward_mask,
    input logic o_forward_hit,
    input logic o_ready,
    o_allocate_id,
    o_busy,
    input logic [31:0] o_wr_mask,
    input logic [31:0] o_rw_mask,
    input logic i_reserve,
    i_reserve_id,
    i_write,
    i_write_id,
    input logic i_finish,
    i_finish_id,
    i_flags_valid,
    i_flags_id,
    input logic [4:0] i_flags,
    input logic o_done,
    o_done_id,
    o_flags_valid,
    input logic [4:0] o_flags,
    input logic [1:0] valid_q,
    finished_q,
    overlap_q,
    input logic head_q,
    tail_q,
    input logic [31:0] rw_q[2],
    wr_q[2],
    input logic [5:0] pending_q[2],
    input logic [4:0] flags_q[2]
);
  logic past_valid = 1'b0;
  logic [1:0] live, finished, overlapping;
  logic [1:0] chained;
  logic first_id, next_id;
  logic [1:0] count;
  logic [31:0] reads_writes[2], writes[2];
  // One extra bit makes a wrap of the production reservation counter visible.
  logic [6:0] balance[2];
  // Observe the complete run-up to the last available credit.
  logic [62:0] reservations_q = '0;
  always_ff @(posedge i_clk) begin
    reservations_q <= {
      reservations_q[61:0], !i_rst && i_reserve && i_reserve_id == first_id && !i_write
    };
  end
  logic [4:0] exceptions[2];
  logic expected_done, expected_id, expected_flags_valid;
  logic [4:0] expected_flags;
  logic conflict, serial_owner, ready, retire, retiring;
  logic [31:0] write_union, rw_union, forwarded;
  always_comb begin
    conflict = 1'b0;
    serial_owner = 1'b0;
    write_union = '0;
    forwarded = '0;
    rw_union = '0;
    for (int k = 0; k < 2; k++) begin
      if (live[k]) begin
        write_union |= writes[k];
        rw_union |= reads_writes[k];
      end
      if (live[k] && !(retiring && first_id == 1'(k))) begin
        if (i_forward[k] && finished[k] && overlapping[k]) forwarded |= writes[k];
        else conflict |= |(i_query_rw_mask & writes[k]) || |(i_query_wr_mask & reads_writes[k]);
        serial_owner |= !overlapping[k];
      end
    end
  end
  assign ready = (count < 2 || retiring) && !conflict &&
      (count == 2'(retiring) || (i_query_overlap && !serial_owner));
  assign retiring = retire && finished[first_id];
  assign retire = count != 0 && (finished[first_id] ||
      (i_finish && i_finish_id == first_id)) &&
      (balance[first_id] == 0 ||
       (balance[first_id] == 1 && i_write && i_write_id == first_id)) &&
      (finished[first_id] || !(i_reserve && i_reserve_id == first_id));

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid) assume (i_rst);
    if (past_valid) begin
      p_admission : assert (o_ready == ready && o_allocate_id == next_id);
      p_ownership : assert (valid_q == live && head_q == first_id && tail_q == next_id);
      p_mask : assert (o_busy == (count != 0) && o_wr_mask == write_union && o_rw_mask == rw_union);
      p_forward_mask : assert (o_forward_mask == forwarded);
      p_forward_hit : assert (o_forward_hit == o_forward_mask[i_forward_addr]);
      p_count : assert (count == 2'({1'b0, live[0]} + {1'b0, live[1]}));
      p_head_live : assert (count == 0 || live[first_id]);
      p_tail_free : assert (live[next_id] == (count == 2));
      p_ring : assert ((first_id == next_id) == (count != 1));
      p_order : assert (o_done == expected_done);
      p_flag_valid : assert (o_flags_valid == expected_flags_valid);
      if (expected_done) begin
        p_completion : assert (o_done_id == expected_id && o_flags == expected_flags);
      end
      if (&live) begin
        p_hazard_exclusion :
        assert ((((reads_writes[0] & writes[1]) |
            (writes[0] & reads_writes[1]) | (writes[0] & writes[1])) == 0 ||
            (chained[!first_id] && finished[first_id])) && &overlapping);
      end
      if ($past(i_rst)) begin
        p_reset :
        assert (!o_busy && !o_done && !o_flags_valid && o_wr_mask == 0 && o_rw_mask == 0 &&
            o_allocate_id == 0 && !valid_q && !head_q && !tail_q);
      end
    end
    if (!i_rst) begin
      assume ((i_wr_mask & ~i_rw_mask) == 0);
      if (i_allocate) begin
        assume (ready);
        if (count != 0)
          assume (i_query_rw_mask == i_rw_mask && i_query_wr_mask == i_wr_mask &&
              i_query_overlap == i_overlap);
      end
      // The caller must leave room for a reservation even when a
      // write returns on the same edge. Check the real counter too.
      if (i_reserve)
        assume (live[i_reserve_id] && !finished[i_reserve_id] && balance[i_reserve_id] < 63);
      if (i_write) assume (live[i_write_id] && balance[i_write_id] != 0);
      if (i_finish) assume (live[i_finish_id] && !finished[i_finish_id]);
      if (i_flags_valid) assume (live[i_flags_id]);
    end
    if (i_rst) begin
      live <= '0;
      count <= '0;
      first_id <= 1'b0;
      next_id <= 1'b0;
      expected_done <= 1'b0;
      expected_flags_valid <= 1'b0;
    end else begin
      count <= count + 2'(i_allocate) - 2'(retire);
      expected_done <= retire;
      expected_flags_valid <= retire && |(exceptions[first_id] |
          ((i_flags_valid && i_flags_id == first_id) ? i_flags : 5'd0));
      if (retire) begin
        live[first_id] <= 1'b0;
        first_id <= !first_id;
        expected_id <= first_id;
        expected_flags <= exceptions[first_id] |
            ((i_flags_valid && i_flags_id == first_id) ? i_flags : 5'd0);
      end
      if (i_allocate) begin
        live[next_id] <= 1'b1;
        next_id <= !next_id;
        chained[next_id] <= live[first_id ^ retire] && i_forward[first_id ^ retire] &&
            finished[first_id ^ retire] && overlapping[first_id ^ retire];
      end
      for (int k = 0; k < 2; k++) begin
        if (i_allocate && next_id == 1'(k)) begin
          reads_writes[k] <= i_rw_mask;
          writes[k] <= i_wr_mask;
          overlapping[k] <= i_overlap;
          finished[k] <= 1'b0;
          balance[k] <= '0;
          exceptions[k] <= '0;
        end else begin
          balance[k] <= balance[k] + 7'(i_reserve && i_reserve_id == 1'(k)) -
              7'(i_write && i_write_id == 1'(k));
          if (i_finish && i_finish_id == 1'(k)) finished[k] <= 1'b1;
          if (i_flags_valid && i_flags_id == 1'(k)) exceptions[k] <= exceptions[k] | i_flags;
        end
      end
    end
    if (past_valid) begin
      c_overlap : cover (!i_rst && &live && |writes[0] && |writes[1]);
      c_raw :
      cover (!i_rst && o_busy && !o_ready && i_query_wr_mask == 0 &&
          |(i_query_rw_mask & write_union));
      c_war :
      cover (!i_rst && o_busy && !o_ready && !(|(i_query_rw_mask & write_union)) &&
          ((live[0] && |(i_query_wr_mask & reads_writes[0])) ||
          (live[1] && |(i_query_wr_mask & reads_writes[1]))));
      c_waw : cover (!i_rst && o_busy && !o_ready && |(i_query_wr_mask & write_union));
      c_held_younger : cover (!i_rst && &live && finished[!first_id] && balance[first_id] != 0);
      c_replace : cover (!i_rst && retire && i_allocate);
      c_balance : cover (!i_rst && i_reserve && i_write && i_reserve_id == i_write_id);
      c_cross_owner : cover (!i_rst && i_reserve && i_write && i_reserve_id != i_write_id);
      c_last_flags :
      cover (!i_rst && retire && i_finish && i_finish_id == first_id &&
          i_flags_valid && i_flags_id == first_id && |i_flags);
      c_reset_live : cover (i_rst && &live && balance[0] != 0 && balance[1] != 0);
      c_forward : cover (!i_rst && i_allocate && |(i_rw_mask & forwarded));
      // Return one credit to the same owner after reaching the limit.
      c_full_balance :
      cover (!i_rst && live[first_id] && first_id == $past(
          first_id
      ) && balance[first_id] == 62 && pending_q[first_id] == 62 && $past(
          &reservations_q && !i_rst && live[first_id] &&
                   balance[first_id] == 63 && pending_q[first_id] == 63 &&
                   i_write && i_write_id == first_id
      ));
      c_last_write : cover (!i_rst && retire && balance[first_id] == 1 && i_write);
      c_recycle : cover (!i_rst && &live && retire && i_allocate);
    end
  end
  for (genvar k = 0; k < 2; k++) begin : g_owner
    always_ff @(posedge i_clk) begin
      if (past_valid && live[k]) begin
        p_pending : assert ({1'b0, pending_q[k]} == balance[k] && balance[k] <= 63);
        p_owner_data :
        assert (rw_q[k] == reads_writes[k] && wr_q[k] == writes[k] &&
            finished_q[k] == finished[k] && overlap_q[k] == overlapping[k] &&
            flags_q[k] == exceptions[k] && (writes[k] & ~reads_writes[k]) == 0);
      end
    end
  end
endmodule

bind vec_fp_contexts vec_fp_contexts_formal properties (.*);
