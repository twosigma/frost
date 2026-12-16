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

// Three adjacent demand misses confirm an ascending stream of 32-byte sectors.
// Each stream's cursor stays within eight sectors and within its 4 KiB page.
module coherence_read_stream #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned STREAMS = 4,
    localparam int unsigned StreamBits = STREAMS > 1 ? $clog2(STREAMS) : 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_cancel,
    input logic i_demand_valid,
    input logic i_demand_miss,
    input logic [ADDR_WIDTH-1:0] i_demand_addr,
    // A hit from a second source, compared separately, advances a confirmed
    // stream in a cycle without a demand.
    input logic i_hit_valid = 1'b0,
    input logic [ADDR_WIDTH-1:0] i_hit_addr = '0,
    input logic i_consume,
    output logic o_valid,
    output logic [ADDR_WIDTH-1:0] o_addr,
    output logic [StreamBits-1:0] o_stream_id,
    output logic o_confirmed,
    output logic [STREAMS-1:0] o_confirmed_vec,
    output logic [ADDR_WIDTH-1:0] o_frontier,
    output logic [STREAMS-1:0][ADDR_WIDTH-1:0] o_frontier_vec,
    output logic o_replace,
    output logic [StreamBits-1:0] o_replace_id,
    output logic [STREAMS-1:0] o_hit_step_vec,
    output logic o_hit_step
);
  logic [STREAMS-1:0] seeded_q, pair_seen_q, confirmed_q;
  logic [STREAMS-1:0][ADDR_WIDTH-13:0] page_q;
  logic [STREAMS-1:0][6:0] frontier_q;
  logic [STREAMS-1:0][7:0] cursor_q;
  logic [StreamBits-1:0] emit_rr_q;
  // Tree pseudo-LRU state for four streams; generalized round-robin otherwise.
  logic [2:0] plru_q;
  logic [StreamBits-1:0] victim_rr_q, plru_victim;
  logic [STREAMS-1:0] same_sector, adjacent, hit_adjacent;
  logic [STREAMS-1:0] stream_valid;
  logic demand_same_any, demand_adj_any;
  logic demand_adj_hit, hit_adj_hit, free_found;
  logic [StreamBits-1:0] demand_adj_idx, demand_same_idx, hit_adj_idx, free_idx;
  logic [StreamBits-1:0] replace_idx, emit_idx;
  logic touch_valid;
  logic [StreamBits-1:0] touch_idx;

  if (STREAMS == 4) begin : gen_plru
    assign plru_victim = StreamBits'({plru_q[0], plru_q[0] ? plru_q[2] : plru_q[1]});
    always_ff @(posedge i_clk) begin
      if (i_rst || i_cancel) begin
        plru_q <= '0;
      end else if (touch_valid) begin
        plru_q[0] <= !touch_idx[1];
        if (!touch_idx[1]) plru_q[1] <= !touch_idx[0];
        else plru_q[2] <= !touch_idx[0];
      end
    end
  end else begin : gen_no_plru
    assign plru_victim = victim_rr_q;
    always_ff @(posedge i_clk) begin
      if (i_rst || i_cancel) plru_q <= '0;
    end
  end

  for (genvar s = 0; s < STREAMS; s++) begin : gen_match
    assign same_sector[s] = seeded_q[s] && i_demand_addr[ADDR_WIDTH-1:12] == page_q[s] &&
        i_demand_addr[11:5] == frontier_q[s];
    assign adjacent[s] = seeded_q[s] && i_demand_addr[ADDR_WIDTH-1:12] == page_q[s] &&
        {1'b0, i_demand_addr[11:5]} == {1'b0, frontier_q[s]} + 8'd1;
    assign hit_adjacent[s] = seeded_q[s] && i_hit_addr[ADDR_WIDTH-1:12] == page_q[s] &&
        {1'b0, i_hit_addr[11:5]} == {1'b0, frontier_q[s]} + 8'd1;
    assign stream_valid[s] = confirmed_q[s] && !cursor_q[s][7] &&
        cursor_q[s] > {1'b0, frontier_q[s]} && cursor_q[s] <= {1'b0, frontier_q[s]} + 8'd8;
    assign o_frontier_vec[s] = {page_q[s], frontier_q[s], 5'b0};
  end

  assign demand_same_any = |same_sector;
  assign demand_adj_any = |adjacent;
  assign o_replace = i_demand_valid && i_demand_miss && !demand_same_any && !demand_adj_any;

  always_comb begin
    demand_same_idx = '0;
    for (int s = STREAMS - 1; s >= 0; s--) if (same_sector[s]) demand_same_idx = StreamBits'(s);

    demand_adj_hit = 1'b0;
    demand_adj_idx = '0;
    for (int s = STREAMS - 1; s >= 0; s--)
    if (adjacent[s] && (confirmed_q[s] || i_demand_miss)) begin
      demand_adj_hit = 1'b1;
      demand_adj_idx = StreamBits'(s);
    end

    hit_adj_hit = 1'b0;
    hit_adj_idx = '0;
    for (int s = STREAMS - 1; s >= 0; s--)
    if (confirmed_q[s] && hit_adjacent[s]) begin
      hit_adj_hit = 1'b1;
      hit_adj_idx = StreamBits'(s);
    end

    free_found = 1'b0;
    free_idx   = '0;
    for (int s = STREAMS - 1; s >= 0; s--)
    if (!seeded_q[s]) begin
      free_found = 1'b1;
      free_idx   = StreamBits'(s);
    end

    if (STREAMS == 1) begin
      replace_idx = '0;
    end else if (free_found) begin
      replace_idx = free_idx;
    end else begin
      replace_idx = plru_victim;
    end

    if (STREAMS == 1) begin
      o_valid  = stream_valid[0];
      emit_idx = '0;
    end else begin
      o_valid  = 1'b0;
      emit_idx = emit_rr_q;
      for (int offset = STREAMS - 1; offset >= 0; offset--) begin
        if (stream_valid[StreamBits'(emit_rr_q+StreamBits'(offset))]) begin
          o_valid  = 1'b1;
          emit_idx = StreamBits'(emit_rr_q + StreamBits'(offset));
        end
      end
    end
  end

  assign o_hit_step = |o_hit_step_vec;
  assign o_replace_id = replace_idx;
  assign o_stream_id = emit_idx;
  assign o_confirmed = |confirmed_q;
  assign o_confirmed_vec = confirmed_q;
  assign o_frontier = STREAMS == 1 ? {page_q[0], frontier_q[0], 5'b0} :
      {page_q[emit_idx], frontier_q[emit_idx], 5'b0};
  assign o_addr = STREAMS == 1 ? {page_q[0], cursor_q[0][6:0], 5'b0} :
      {page_q[emit_idx], cursor_q[emit_idx][6:0], 5'b0};

  // The demand report and its miss arrive late, so each stream's stepped cursor
  // is formed for each step source from its registered address, and the report
  // selects last. When consume_this fires, confirmed_q[s] is set and
  // cursor_q[s] > frontier_q[s], so cursor_q[s] + 1 is strictly greater than
  // frontier_q[s] + 1 (any adjacent demand or hit), avoiding a serial
  // emit_idx -> cursor_consumed -> compare chain.
  logic [STREAMS-1:0] advance_slot, hit_advance_slot, step_slot;
  logic [STREAMS-1:0][7:0] cursor_next;
  for (genvar s = 0; s < STREAMS; s++) begin : gen_cursor
    logic [7:0] cursor_plus1, cursor_demand_step, cursor_hit_step;
    wire consume_this = i_consume && o_valid && emit_idx == StreamBits'(s);
    assign advance_slot[s] = i_demand_valid && demand_adj_hit && demand_adj_idx == StreamBits'(s);
    assign o_hit_step_vec[s] = i_hit_valid && hit_adj_hit && hit_adj_idx == StreamBits'(s);
    assign hit_advance_slot[s] = o_hit_step_vec[s] && !i_demand_valid;
    assign step_slot[s] = advance_slot[s] || hit_advance_slot[s];
    always_comb begin
      cursor_plus1 = cursor_q[s] + 8'd1;
      cursor_demand_step = (!confirmed_q[s] || cursor_q[s] <= {1'b0, i_demand_addr[11:5]}) ?
          {1'b0, i_demand_addr[11:5]} + 8'd1 : cursor_q[s];
      cursor_hit_step = (!confirmed_q[s] || cursor_q[s] <= {1'b0, i_hit_addr[11:5]}) ?
          {1'b0, i_hit_addr[11:5]} + 8'd1 : cursor_q[s];
      cursor_next[s] = consume_this ? cursor_plus1 :
          advance_slot[s] ? cursor_demand_step :
          hit_advance_slot[s] ? cursor_hit_step : cursor_q[s];
    end

    always_ff @(posedge i_clk) begin
      if (i_rst || i_cancel) begin
        seeded_q[s] <= 1'b0;
        pair_seen_q[s] <= 1'b0;
        confirmed_q[s] <= 1'b0;
        page_q[s] <= '0;
        frontier_q[s] <= '0;
        cursor_q[s] <= '0;
      end else if (o_replace && replace_idx == StreamBits'(s)) begin
        seeded_q[s] <= 1'b1;
        pair_seen_q[s] <= 1'b0;
        confirmed_q[s] <= 1'b0;
        page_q[s] <= i_demand_addr[ADDR_WIDTH-1:12];
        frontier_q[s] <= i_demand_addr[11:5];
        cursor_q[s] <= {1'b0, i_demand_addr[11:5]} + 8'd1;
      end else begin
        cursor_q[s] <= cursor_next[s];
        if (step_slot[s]) begin
          confirmed_q[s] <= confirmed_q[s] || pair_seen_q[s];
          pair_seen_q[s] <= 1'b1;
          frontier_q[s]  <= advance_slot[s] ? i_demand_addr[11:5] : i_hit_addr[11:5];
        end
      end
    end
  end

  always_comb begin
    touch_valid = 1'b0;
    touch_idx   = '0;
    if (o_replace) begin
      touch_valid = 1'b1;
      touch_idx   = replace_idx;
    end else if (i_demand_valid && demand_adj_hit) begin
      touch_valid = 1'b1;
      touch_idx   = demand_adj_idx;
    end else if (i_demand_valid && demand_same_any) begin
      touch_valid = 1'b1;
      touch_idx   = demand_same_idx;
    end else if (i_hit_valid && !i_demand_valid && hit_adj_hit) begin
      touch_valid = 1'b1;
      touch_idx   = hit_adj_idx;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst || i_cancel) begin
      emit_rr_q   <= '0;
      victim_rr_q <= '0;
    end else if (STREAMS > 1) begin
      if (i_consume && o_valid) emit_rr_q <= emit_idx + StreamBits'(1);
      if (o_replace) victim_rr_q <= replace_idx + StreamBits'(1);
    end
  end

`ifdef FORMAL
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (f_past_valid) begin
      if (o_valid) begin
        assert (o_confirmed && o_confirmed_vec[o_stream_id]);
        assert (o_frontier == o_frontier_vec[o_stream_id]);
        assert (o_addr[ADDR_WIDTH-1:12] == o_frontier[ADDR_WIDTH-1:12]);
        assert (o_addr > o_frontier && o_addr - o_frontier <= ADDR_WIDTH'(256));
        assert (o_addr[4:0] == 0);
      end
      if ($past(i_rst || i_cancel)) begin
        assert (seeded_q == '0 && pair_seen_q == '0 && confirmed_q == '0 &&
            !o_valid && !o_confirmed);
      end
      cover (o_valid && i_consume && |advance_slot);
      cover (|hit_advance_slot);
      cover (confirmed_q[0] && cursor_q[0] == 128);
      if (STREAMS >= 4) cover (&confirmed_q);
    end
  end

  for (genvar s = 0; s < STREAMS; s++) begin : gen_formal_slot
    wire [ADDR_WIDTH-1:0] f_frontier_s = o_frontier_vec[s];
    wire [7:0] f_cursor_s = cursor_q[s];
    always_ff @(posedge i_clk) begin
      if (f_past_valid) begin
        assert (!confirmed_q[s] || pair_seen_q[s]);
        assert (!pair_seen_q[s] || seeded_q[s]);
        if (!$past(i_rst || i_cancel)) begin
          if ($past(o_replace && replace_idx == StreamBits'(s))) begin
            assert (seeded_q[s] && !pair_seen_q[s] && !confirmed_q[s]);
            assert (f_frontier_s == {$past(i_demand_addr[ADDR_WIDTH-1:5]), 5'b0});
          end else begin
            if (confirmed_q[s] && !$past(confirmed_q[s]))
              assert ($past(advance_slot[s] && i_demand_miss && seeded_q[s] && pair_seen_q[s]));
            if ($past(step_slot[s])) begin
              assert (f_frontier_s == {$past(
                  advance_slot[s] ? i_demand_addr[ADDR_WIDTH-1:5] : i_hit_addr[ADDR_WIDTH-1:5]
              ), 5'b0});
              assert (pair_seen_q[s]);
              assert (confirmed_q[s] == $past(confirmed_q[s] || pair_seen_q[s]));
            end else begin
              assert (f_frontier_s == $past(f_frontier_s));
              assert (pair_seen_q[s] == $past(
                  pair_seen_q[s]
              ) && confirmed_q[s] == $past(
                  confirmed_q[s]
              ));
            end
            if (!$past(step_slot[s] || (i_consume && o_valid && emit_idx == StreamBits'(s))))
              assert (f_cursor_s == $past(f_cursor_s));
            if ($past(i_consume && o_valid && emit_idx == StreamBits'(s)) && !$past(step_slot[s]))
              assert (f_cursor_s == $past(f_cursor_s) + 8'd1);
          end
        end
      end
    end
  end
`endif
endmodule
