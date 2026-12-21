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

`include "coherence_types.svh"

// Two private reads share a cold home line: its primary forwards, while the
// upper-sector waiter takes a seat and returns through a resident engine.
module coherence_grant_routes_formal #(
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    input logic [511:0] i_image,
    input logic [1:0] i_word
);
  `FROST_COHERENCE_TYPES(32)
  localparam logic [31:0] Pair = 32'h800008c0;
  logic past_q = 0;
  wire rst = !past_q;
  logic [7:0] cycle_q;
  logic [511:0] image_q;
  logic [1:0] word_q;
  logic [511:0] cover_image;
  for (genvar byte_i = 0; byte_i < 64; byte_i++)
    assign cover_image[8*byte_i+:8] = 8'(byte_i * 19 + 7);
  wire [511:0] expected_image = COVER_MODE ? cover_image : image_q;
  wire [1:0] word_index = COVER_MODE ? 2'd0 : word_q;
  wire read_valid = cycle_q == 8 || cycle_q == 9;
  wire [2:0] read_id = cycle_q == 9 ? 3'd1 : 3'd0;
  wire [31:0] address = Pair + 32'(read_id * 32) + 32'(word_index * 8);
  logic read_response, read_error, fatal;
  logic [ 2:0] response_id;
  logic [63:0] read_data;
  logic [1:0] received_q, installed_q;
  logic seated_q, woken_q, redispatched_q, forwarded_q, resident_q;
  logic [5:0] waiter_tid_q;
  logic mem_valid, mem_write;
  logic [31:0] mem_addr;
  logic [4:0] mem_id;
  logic [31:0] memory_pending_q;
  logic memory_valid;
  logic [4:0] memory_id;
  coh_g_t result_packet, forward_packet;
  assign result_packet  = cluster.home.result;
  assign forward_packet = cluster.home.forward_result;
  always_comb begin
    memory_valid = 0;
    memory_id = 0;
    for (int id = 0; id < 32; id++)
    if (memory_pending_q[id] && seated_q) begin
      memory_valid = 1;
      memory_id = 5'(id);
    end
  end
  always_ff @(posedge i_clk) begin
    past_q <= 1;
    if (rst) begin
      cycle_q <= 0;
      image_q <= i_image;
      word_q <= i_word;
      received_q <= 0;
      installed_q <= 0;
      seated_q <= 0;
      woken_q <= 0;
      redispatched_q <= 0;
      forwarded_q <= 0;
      resident_q <= 0;
      waiter_tid_q <= 0;
      memory_pending_q <= 0;
    end else begin
      if (!(&cycle_q)) cycle_q <= cycle_q + 1'b1;
      if (read_valid) p_routes_read_credit : assert (!cluster.hart.rd_valid_q[read_id]);
      if (memory_valid) memory_pending_q[memory_id] <= 0;
      if (mem_valid) begin
        p_routes_memory_request :
        assert (!mem_write && mem_addr[31:6] == Pair[31:6] && !memory_pending_q[mem_id]);
        memory_pending_q[mem_id] <= 1;
      end
      for (int fill = 0; fill < 2; fill++)
      for (int slot = 0; slot < 2; slot++)
      if (cluster.home.fill_seats_q[fill][slot] &&
              !cluster.home.fill_primary_q[fill][slot] &&
              cluster.home.waiting_addr[slot] == Pair + 32) begin
        seated_q <= 1;
        waiter_tid_q <= 6'(slot);
      end
      if (seated_q && cluster.home.wake[waiter_tid_q]) woken_q <= 1;
      if (woken_q && cluster.home.work_valid && cluster.home.work_tid == waiter_tid_q)
        redispatched_q <= 1;
      if (cluster.home.run && cluster.home.forward_accept && forward_packet.addr == Pair)
        forwarded_q <= 1;
      if (redispatched_q && cluster.home.run && cluster.home.result_valid &&
          cluster.home.result_ready && result_packet.tid == waiter_tid_q &&
          result_packet.addr == Pair + 32)
        resident_q <= 1;
      if (read_response) begin
        p_routes_response_id : assert (response_id < 2 && !received_q[response_id]);
        p_routes_response_bytes :
        assert (!read_error && read_data ==
            expected_image[64*(int'(response_id)*4+int'(word_index))+:64]);
        received_q[response_id] <= 1;
      end
      if (cluster.hart.active && cluster.hart.phase_q == 5 &&
          cluster.hart.operation_q == 2 && cluster.hart.update_ready) begin
        p_routes_install_address : assert (cluster.hart.update_addr_q[31:6] == Pair[31:6]);
        p_routes_install_state : assert (cluster.hart.state_q == coherence_pkg::Shared);
        p_routes_install_mask : assert (cluster.hart.update_mask_q == '1);
        p_routes_install_bytes :
        assert (cluster.hart.image_q ==
            expected_image[256*int'(cluster.hart.update_addr_q[5])+:256]);
        installed_q[cluster.hart.update_addr_q[5]] <= 1;
      end
      if (cluster.hart.active && cluster.hart.phase_q == 2 && cluster.hart.array_valid &&
          cluster.hart.operation_q == 2 && !cluster.hart.selected_grant_store &&
          cluster.hart.array_hit)
        p_routes_grant_keeps_modified :
        assert (cluster.hart.array_state != coherence_pkg::Modified);
      p_routes_no_fatal : assert (!fatal);
      if (cycle_q == 180)
        p_routes_complete :
        assert (&received_q && &installed_q && seated_q && woken_q &&
            redispatched_q && forwarded_q && resident_q);
      c_routes_complete :
      cover (&received_q && &installed_q && seated_q && woken_q &&
          redispatched_q && forwarded_q && resident_q);
    end
  end

  logic line_ready;
  localparam bit CoverLineStop = COVER_MODE;
  wire start_line_stop = &received_q && &installed_q;
  `include "coherence_line_stop_cover.svh"

coherence_cluster_test_harness #(
      .LINE_BYTES(64),
      .TAG_BITS(2),
      .L1D_MISSES(8),
      .L1D_CACHE_BYTES(64),
      .L1D_WAYS(1),
      .HOME_CACHE_BYTES(512),
      .HOME_WAYS(1),
      // Four completions keep the model small, below the ten that the hart's
      // completion reserve needs with eight endpoints, so the reserve is off.
      .HOME_COMPLETIONS(4),
      .HOME_RESULTS(1),
      // Eight endpoints lend up to three lookahead stores, each of which can
      // hold a home fill until the head store completes, so the home needs
      // 1 + coherence_pkg::borrowed_store_limit(8) = 4 fills.
      .HOME_FILLS(4),
      .HOME_NUM_WB(2),
      .HOME_PREFETCH_SLOTS(0),
      .HART_COMPLETION_RESERVE(1'b0),
      .L1D_STREAM_PREFETCH(1),
      .L1D_FULL_LINE(1),
      .LINK_STAGES(0)
  ) cluster (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_cmo_valid(1'b0),
      .i_cmo_kind(2'd0),
      .i_cmo_addr(Pair),
      .o_cmo_ready(),
      .o_cmo_done(),
      .i_fatal_stop(line_stop),
      .i_read_valid(read_valid),
      .i_read_id(read_id),
      .i_read_kind(2'd0),
      .i_read_size(3'd3),
      .i_read_tag('0),
      .i_address(address),
      .o_read_valid(read_response),
      .i_read_ready(1'b1),
      .o_read_id(response_id),
      .o_read_data(read_data),
      .o_read_error(read_error),
      .i_write_mask(8'd0),
      .i_write_data(64'd0),
      .i_write_atomic(1'b0),
      .i_write_sc(1'b0),
      .i_write_zero(1'b0),
      .i_write_more(1'b0),
      .i_next_same(1'b0),
      .i_write_tag('0),
      .o_write_done(),
      .o_write_inflight(),
      .o_store_ready(),
      .o_pending_store(),
      .o_sc_write_pending(),
      .o_atomic_live(),
      .o_block_valid(),
      .o_block_addr(),
      .i_atomic_protected(1'b0),
      .i_sc_valid(1'b0),
      .o_sc_ready(),
      .i_sc_address(Pair),
      .i_sc_size(3'd3),
      .i_sc_tag('0),
      .i_sc_commit(1'b0),
      .o_sc_result_valid(),
      .i_sc_result_ready(1'b1),
      .o_sc_success(),
      .o_sc_error(),
      .o_sc_write_done(),
      .o_sc_write_tag(),
      .i_reservation_valid(1'b0),
      .i_reservation_addr(Pair),
      .i_reservation_size(3'd3),
      .i_maint_valid('0),
      .i_maint_line('0),
      .i_maint_address('0),
      .o_maint_done(),
      .o_cut_hold(),
      .o_cut_admit_valid(),
      .i_cut_admit_ready(1'b1),
      .o_cut_address(),
      .o_cut_inval_valid(),
      .i_cut_inval_done(1'b1),
      .o_cut_release(),
      .i_hold_grant(1'b0),
      .i_hold_wa(1'b0),
      .i_hold_release(1'b0),
      .i_agent_valid(1'b0),
      .o_agent_ready(),
      .i_agent_d('0),
      .o_agent_g_valid(),
      .i_agent_g_ready(1'b1),
      .o_agent_g(),
      .i_agent_c_valid(1'b0),
      .o_agent_c_ready(),
      .i_agent_c('0),
      .o_agent_u_valid(),
      .i_agent_u_ready(1'b1),
      .o_agent_u(),
      .o_mem_req_valid(mem_valid),
      .i_mem_req_ready(1'b1),
      .o_mem_req_write(mem_write),
      .o_mem_req_addr(mem_addr),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(mem_id),
      .i_mem_resp_valid(memory_valid),
      .i_mem_resp_id(memory_id),
      .i_mem_resp_data(expected_image),
      .i_mem_resp_error('0),
      .o_l1d_perf(),
      .o_l2_perf(),
      .o_l2_write_perf(),
      .o_live_stores(),
      .o_held_puts(),
      .o_load_grant(),
      .o_fatal(fatal),
      .o_fatal_addr(),
      .i_line_req_valid(stop_req_valid),
      .o_line_req_ready(line_ready),
      .i_line_req_write(1'b0),
      .i_line_req_addr(Pair),
      .i_line_req_data('0),
      .i_line_req_mask('0),
      .i_line_req_id(stop_req_valid ? stop_req_id : 4'd0),
      .o_line_d_valid(line_d_valid),
      .o_line_d_ready(line_d_ready),
      .o_line_resp_valid(),
      .o_line_resp_id(),
      .o_line_resp_data(),
      .o_line_resp_error()
  );
endmodule
