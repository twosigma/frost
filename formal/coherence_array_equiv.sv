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

// coherence_array and coherence_array_reference take the same inputs and
// must produce the same outputs on every cycle. Inputs are arbitrary except
// that an insertion names the way of the last lookup response, as the L1D
// asserts for every grant installation (p_insert_lookup_way). With DATA_BYTE
// set, response data is compared in that byte lane, in rows written since
// the first reset (the data RAMs have no initial contents); every lane has
// the same logic, so a lane keeps only its own data in the proof. With
// HIT_PORT, arbitrary hit-port reads run beside the lookups; with one way,
// whose replacement state is empty, they change no output of the lookups.
module coherence_array_equiv #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned CACHE_BYTES = 64,
    parameter int unsigned WAYS = 1,
    parameter bit BIMODAL_INSERT = 1'b0,
    parameter bit ULTRA = 1'b0,
    // The compared byte lane of the response data, or -1 for none.
    parameter int DATA_BYTE = -1,
    parameter bit HIT_PORT = 1'b0,
    localparam int unsigned LineBytes = 32,
    localparam int unsigned WayBits = WAYS > 1 ? $clog2(WAYS) : 1,
    localparam int unsigned Sets = CACHE_BYTES / (LineBytes * WAYS),
    localparam int unsigned SetBits = $clog2(Sets),
    localparam int unsigned Rows = Sets * WAYS
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_req_valid,
    input logic [ADDR_WIDTH-1:0] i_req_addr,
    input logic [WAYS-1:0] i_req_exclude,
    input logic i_req_visit,
    input logic [WayBits-1:0] i_req_way,
    input logic i_req_skip_data_on_hit,
    input logic i_req_no_bank,
    input logic i_req_data_if_modified,
    input logic i_req_data_if_hit,
    input logic i_req_data_if_victim_modified,
    input logic i_req_no_touch,
    input logic i_resp_ready,
    input logic i_update_valid,
    input logic [ADDR_WIDTH-1:0] i_update_addr,
    input logic [WayBits-1:0] i_update_way,
    input logic [1:0] i_update_state,
    input logic i_update_insert,
    input logic i_update_touch,
    input logic [LineBytes-1:0] i_update_mask,
    input logic [8*LineBytes-1:0] i_update_data,
    input logic i_hp_valid,
    input logic [ADDR_WIDTH-1:0] i_hp_addr
);
  logic f_past_valid = 1'b0;
  logic init_done[2], req_ready[2], update_ready[2], resp_valid[2], resp_hit[2];
  logic resp_available[2], resp_data_valid[2];
  logic impl_no_bank;
`ifdef COHERENCE_ARRAY_LANE_WITNESS
  logic hp_ready, hp_hit;
`endif
  logic [WayBits-1:0] resp_way[2];
  logic [ADDR_WIDTH-1:0] resp_addr[2];
  logic [1:0] resp_state[2];
  logic [8*LineBytes-1:0] resp_data[2];

  coherence_array #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .LINE_BYTES(LineBytes),
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(WAYS),
      .BIMODAL_INSERT(BIMODAL_INSERT),
      .ULTRA(ULTRA),
      .HIT_PORT(HIT_PORT)
  ) array (
      .i_clk,
      .i_rst,
      .o_init_done(init_done[0]),
      .i_req_valid,
      .o_req_ready(req_ready[0]),
      .i_req_addr,
      .i_req_launch(1'b0),
      .i_launch_addr('0),
      .i_req_exclude,
      .i_req_visit,
      .i_req_way,
      .i_req_skip_data_on_hit,
      .i_req_no_bank,
      .i_req_data_if_modified,
      .i_req_snapshot(1'b0),
      .i_req_data_if_hit,
      .i_req_data_if_victim_modified,
      .i_req_no_touch,
      .o_resp_no_bank(impl_no_bank),
      .o_resp_valid(resp_valid[0]),
      .i_resp_ready,
      .o_resp_hit(resp_hit[0]),
      .o_resp_available(resp_available[0]),
      .o_resp_way(resp_way[0]),
      .o_resp_addr(resp_addr[0]),
      .o_resp_state(resp_state[0]),
      .o_resp_home_current(),
      .o_resp_data_valid(resp_data_valid[0]),
      .o_resp_data(resp_data[0]),
      .i_update_valid,
      .o_update_ready(update_ready[0]),
      .o_update_done(),
      .o_tag_init(),
      .o_tag_init_set(),
      .o_tag_init_bulk(),
      .o_tag_update(),
      .i_update_addr,
      .i_update_way,
      .i_update_state,
      .i_update_home_current(1'b0),
      .i_update_insert,
      .i_update_touch,
      .i_update_mask,
      .i_update_data,
      .i_hp_valid(HIT_PORT && i_hp_valid),
      .i_hp_addr,
`ifdef COHERENCE_ARRAY_LANE_WITNESS
      .o_hp_ready(hp_ready),
      .o_hp_hit(hp_hit),
`else
      .o_hp_ready(),
      .o_hp_hit(),
`endif
      .o_hp_dword(),
      .o_hp_data()
  );

  coherence_array_reference #(
      .ADDR_WIDTH(ADDR_WIDTH),
      .LINE_BYTES(LineBytes),
      .CACHE_BYTES(CACHE_BYTES),
      .WAYS(WAYS),
      .BIMODAL_INSERT(BIMODAL_INSERT),
      .ULTRA(ULTRA)
  ) reference (
      .i_clk,
      .i_rst,
      .o_init_done(init_done[1]),
      .i_req_valid,
      .o_req_ready(req_ready[1]),
      .i_req_addr,
      .i_req_exclude,
      .i_req_visit,
      .i_req_way,
      .i_req_skip_data_on_hit,
      .i_req_no_bank,
      .i_req_data_if_modified,
      .i_req_data_if_hit,
      .i_req_data_if_victim_modified,
      .i_req_no_touch,
      .o_resp_valid(resp_valid[1]),
      .i_resp_ready,
      .o_resp_hit(resp_hit[1]),
      .o_resp_available(resp_available[1]),
      .o_resp_way(resp_way[1]),
      .o_resp_addr(resp_addr[1]),
      .o_resp_state(resp_state[1]),
      .o_resp_data_valid(resp_data_valid[1]),
      .o_resp_data(resp_data[1]),
      .i_update_valid,
      .o_update_ready(update_ready[1]),
      .i_update_addr,
      .i_update_way,
      .i_update_state,
      .i_update_insert,
      .i_update_touch,
      .i_update_mask,
      .i_update_data
  );

  // Rows whose compared byte was written since the first reset, by {way, set}.
`ifdef COHERENCE_ARRAY_SYMBOLIC_LANE
  // Keep the DATA_BYTE enable, but let the solver watch any one of 32
  // lanes for the whole trace, including the write that arms the check.
  (* anyconst *) logic [4:0] Lane;
`else
  localparam int unsigned Lane = DATA_BYTE < 0 ? 0 : DATA_BYTE;
`endif
  logic [Rows-1:0] written_q;
  logic [WayBits-1:0] lookup_way_q;
  wire [SetBits-1:0] update_set = i_update_addr[5+:SetBits];
  wire [SetBits-1:0] response_set = resp_addr[1][5+:SetBits];
  wire [$clog2(
Rows
)-1:0] response_row = WAYS > 1 ? $clog2(
      Rows
  )'({resp_way[1], response_set}) : $clog2(
      Rows
  )'(response_set);
  wire [$clog2(
Rows
)-1:0] update_row = WAYS > 1 ? $clog2(
      Rows
  )'({i_update_way, update_set}) : $clog2(
      Rows
  )'(update_set);
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) begin
      written_q <= '0;
      lookup_way_q <= '0;
    end else begin
      if (i_update_valid && update_ready[1] && i_update_mask[Lane]) written_q[update_row] <= 1'b1;
      if (resp_valid[1] && i_resp_ready) lookup_way_q <= resp_way[1];
    end
  end
  always_comb begin
    if (!f_past_valid) assume (i_rst);
    if (i_update_valid && i_update_insert) assume (i_update_way == lookup_way_q);
  end

  logic store_lookup_q;
  logic [15:0] lfsr_mirror_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      store_lookup_q <= 1'b0;
`ifdef COHERENCE_ARRAY_BIMODAL_PROMOTE
      lfsr_mirror_q <= 16'h8780;
`else
      lfsr_mirror_q <= 16'hACE1;
`endif
    end else begin
      if (i_req_valid && req_ready[1])
        store_lookup_q <= i_req_no_bank && i_req_skip_data_on_hit && !(i_req_visit ||
            i_req_data_if_hit || i_req_data_if_modified || i_req_data_if_victim_modified);
      if (i_update_valid && update_ready[1] && i_update_insert)
        lfsr_mirror_q <= {
          lfsr_mirror_q[14:0],
          lfsr_mirror_q[15] ^ lfsr_mirror_q[13] ^ lfsr_mirror_q[12] ^ lfsr_mirror_q[10]
        };
    end
  end

  wire data_mismatch = DATA_BYTE >= 0 && written_q[response_row] &&
      resp_data[0][8*Lane+:8] != resp_data[1][8*Lane+:8];
`ifdef COHERENCE_ARRAY_LANE_WITNESS
  // Require both bytes to have been written, so a difference cannot come
  // from unconstrained RAM contents. Track the last accepted update only.
  wire [4:0] neighbor = 5'(Lane) ^ 5'd1;
  logic masked_pair_q;
  logic [$clog2(Rows)-1:0] masked_row_q;
  wire held_pair = f_past_valid && !i_rst && masked_pair_q && masked_row_q == response_row &&
      resp_valid[1] && resp_hit[1] && resp_data_valid[1] && written_q[response_row] &&
      resp_valid[0] && resp_hit[0] && resp_data_valid[0] && !data_mismatch &&
      resp_addr[0] == resp_addr[1] && resp_way[0] == resp_way[1] &&
      resp_data[1][8*Lane+:8] != resp_data[1][8*neighbor+:8];
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      masked_pair_q <= 1'b0;
    end else if (i_update_valid && update_ready[1]) begin
      masked_pair_q <= !(&i_update_mask) && i_update_mask[Lane] && i_update_mask[neighbor] &&
          i_update_data[8*Lane+:8] != i_update_data[8*neighbor+:8];
      masked_row_q <= update_row;
    end
    if (held_pair && $past(
            held_pair && !i_resp_ready
        ) && $stable(
            resp_addr[1]
        ) && $stable(
            resp_data[1][8*Lane+:8]
        )) begin
      c_witness_held_pair : cover (1'b1);
      // A separate bank read is accepted during the stall and hits
      // two cycles later, when the original response is finally taken.
      c_witness_data_enabled :
      cover (DATA_BYTE >= 0 && i_resp_ready && (!HIT_PORT || (hp_hit && $past(
          held_pair && !i_resp_ready && i_hp_valid && hp_ready &&
                              i_hp_addr[5+:SetBits] != response_set,
          2
      ) && resp_addr[1] == $past(
          resp_addr[1], 2
      ) && resp_data[1][8*Lane+:8] == $past(
          resp_data[1][8*Lane+:8], 2
      ))));
    end
  end
`endif
  always_ff @(posedge i_clk) begin
    if (f_past_valid) begin
      p_equiv_ready :
      assert (init_done[0] == init_done[1] && req_ready[0] == req_ready[1] &&
          update_ready[0] == update_ready[1]);
      p_equiv_response :
      assert (resp_valid[0] == resp_valid[1] && (!store_lookup_q || impl_no_bank) &&
          resp_hit[0] == resp_hit[1] && resp_available[0] == resp_available[1] &&
          resp_way[0] == resp_way[1] && resp_addr[0] == resp_addr[1] &&
          resp_state[0] == resp_state[1] && resp_data_valid[0] == resp_data_valid[1]);
      if (resp_valid[1] && resp_data_valid[1]) p_equiv_data : assert (!data_mismatch);
      c_equiv_data_hit :
      cover (resp_valid[1] && resp_data_valid[1] && resp_hit[1] && written_q[response_row]);
      if (DATA_BYTE >= 0) begin
        c_equiv_data_hit_held :
        cover (resp_valid[1] && resp_data_valid[1] && resp_hit[1] && written_q[response_row] &&
               $past(
            resp_valid[1] && resp_data_valid[1] && !i_resp_ready
        ));
      end
      c_equiv_store_hit :
      cover (store_lookup_q && impl_no_bank && resp_valid[0] && resp_valid[1] &&
          resp_hit[1] && !resp_data_valid[0] && !resp_data_valid[1]);
      c_equiv_store_miss :
      cover (store_lookup_q && impl_no_bank && resp_valid[0] && resp_valid[1] &&
          !resp_hit[1] && !resp_data_valid[0] && !resp_data_valid[1]);
      c_equiv_insert : cover (i_update_valid && update_ready[1] && i_update_insert);
`ifdef COHERENCE_ARRAY_BIMODAL_PROMOTE
      if (BIMODAL_INSERT) begin
        c_equiv_bimodal_promote :
        cover (i_update_valid && update_ready[1] && i_update_insert &&
               (lfsr_mirror_q[6:0] == 7'd0));
      end
`endif
    end
  end
endmodule
