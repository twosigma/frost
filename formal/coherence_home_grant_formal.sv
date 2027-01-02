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

// Check successful private-data grant classes at the production home boundary.
module coherence_home_grant_formal #(
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned WAYS = 1,
    parameter int unsigned FILLS = 2,
    parameter int unsigned PREFETCH_RESERVE = FILLS / 4,
    parameter bit ULTRA = 1'b0,
    parameter int unsigned PREFETCH_SLOTS = 0,
    parameter bit FAST_TAG_LAUNCH = 1'b0,
    parameter bit COVER_MODE = 1'b0
) (
    input logic i_clk,
    input logic [2:0] i_case,
    input logic [2:0] i_endpoint,
    input logic i_rst,
    input logic i_stop,
    input logic i_d_valid,
    input logic [32+coherence_pkg::ChDBits-1:0] i_d,
    input logic i_p_ready,
    input logic i_r_valid,
    input logic [32+coherence_pkg::ChRBits-1:0] i_r,
    input logic i_w_valid,
    input logic [32+coherence_pkg::ChWBits-1:0] i_w,
    input logic i_wa_ready,
    input logic i_g_ready,
    input logic i_c_valid,
    input logic [32+coherence_pkg::ChCBits-1:0] i_c,
    input logic i_u_ready,
    input logic i_mem_ready,
    input logic i_mem_valid,
    input logic [4:0] i_mem_id,
    input logic i_mem_error,
    input logic [LINE_BYTES*8-1:0] i_mem_data
`ifdef FROST_RVY
    , input logic [LINE_BYTES/16-1:0] i_mem_ctag = '0
`endif
);
  `FROST_COHERENCE_TYPES(32)
  logic [LINE_BYTES/16-1:0] home_mem_req_ctag, home_mem_resp_ctag;
`ifdef FROST_RVY
  assign home_mem_resp_ctag = (i_mem_error || i_mem_id[4]) ? '0 : i_mem_ctag;
`else
  assign home_mem_resp_ctag = '0;
`endif
  coh_r_t reply_in;
  assign reply_in = i_r;
  coherence_home #(
      .NUM_WB(2),
      .COMPLETIONS(3),
      .RESULTS(2),
      .FILLS(FILLS),
      .PREFETCH_RESERVE(PREFETCH_RESERVE),
      .LINE_BYTES(LINE_BYTES),
      .CACHE_BYTES(2 * LINE_BYTES * WAYS),
      .WAYS(WAYS),
      .ULTRA(ULTRA),
      .PREFETCH_SLOTS(PREFETCH_SLOTS),
      .FAST_TAG_LAUNCH(FAST_TAG_LAUNCH)
  ) home (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(i_stop),
      .i_d_valid(i_d_valid),
      .i_d(i_d),
      .i_fast_valid(1'b0),
      .o_fast_ready(),
      .i_fast_d('0),
      .o_d_ready(),
      .o_p_valid(),
      .i_p_ready(i_p_ready),
      .o_p(),
      .i_r_valid(i_r_valid),
      .i_r(i_r),
      .i_r_key({2{reply_in.tid, reply_in.addr[31:5]}}),
      .o_r_ready(),
      .i_w_valid(i_w_valid),
      .i_w(i_w),
      .o_w_ready(),
      .o_wa_valid(),
      .i_wa_ready(i_wa_ready),
      .o_wa(),
      .o_g_valid(),
      .i_g_ready(i_g_ready),
      .o_g(),
      .i_c_valid(i_c_valid),
      .i_c(i_c),
      .o_c_ready(),
      .o_u_valid(),
      .i_u_ready(i_u_ready),
      .o_u(),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(),
      .i_mem_req_ready(i_mem_ready),
      .o_mem_req_write(),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(),
      .i_mem_resp_valid(i_mem_valid),
      .i_mem_resp_id(i_mem_id),
      .i_mem_resp_data(i_mem_data),
      .i_mem_resp_error(i_mem_error),
      .o_mem_req_ctag(home_mem_req_ctag),
      .i_mem_resp_ctag(home_mem_resp_ctag),
      .o_perf_events(),
      .o_write_perf_events(),
      .o_fatal(),
      .o_fatal_addr()
  );

  function automatic logic allowed(input logic [3:0] request_opcode,
                                   input logic [2:0] grant_opcode);
    case (request_opcode)
      coherence_pkg::GetS, coherence_pkg::LoadReserved:
      return grant_opcode == coherence_pkg::GrantS;
      coherence_pkg::GetM, coherence_pkg::Atomic: return grant_opcode == coherence_pkg::GrantM;
      coherence_pkg::GetMZero:
      return grant_opcode == coherence_pkg::GrantM ||
            (LINE_BYTES == 64 && grant_opcode == coherence_pkg::GrantMZero);
      coherence_pkg::StoreConditional:
      return grant_opcode == coherence_pkg::GrantM || grant_opcode == coherence_pkg::GrantFail;
      default: return 1'b1;
    endcase
  endfunction

  coh_p_t outgoing_probe;
  assign outgoing_probe = home.o_p;

  for (genvar slot = 0; slot < 3; slot++) begin : gen_contract_slot
    // Reset and dispatch allocate only the three physical result buffers.
    always_ff @(posedge i_clk)
      if (!i_rst)
        p_interface_buffer_range : assert (int'(home.completions.buffer_index_q[slot]) < 3);
    coh_d_t request;
    coh_g_t buffered;
    assign request  = home.completions.work[slot];
    assign buffered = home.completions.buffer_q[home.completions.buffer_index_q[slot]];
    always_ff @(posedge i_clk)
      if (!i_rst && home.completions.result_valid_q[slot] && !buffered.error)
        p_contract_buffer : assert (allowed(request.opcode, buffered.opcode));
  end
  // The separately checked interface excludes unused buffer and way codes.
  // Completion selectors remain joint with the grant-class checks.
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      if (home.array.o_resp_valid)
        p_interface_resp_way : assert (int'(home.array.o_resp_way) < WAYS);
      if (home.read_arbiter.selected_q)
        p_interface_read_way : assert (int'(home.row_request.way) < WAYS);
      if (home.update_arbiter.selected_q)
        p_interface_update_way : assert (int'(home.update_request.way) < WAYS);
      p_joint_grant_next : assert (int'(home.completions.grant_next_q) < 3);
      if (home.completions.grant_selected_q) begin
        p_joint_grant_slot : assert (int'(home.completions.grant_slot_q) < 3);
        p_joint_grant_buffer : assert (int'(home.completions.grant_buffer_q) < 3);
      end
      if (home.completions.work_selected_q)
        p_joint_work_slot : assert (int'(home.completions.work_slot_q) < 3);
    end
  for (genvar index = 0; index < 2; index++) begin : gen_interface_way
    always_ff @(posedge i_clk)
      if (!i_rst) begin
        p_interface_engine_way : assert (int'(home.engine_way[index]) < WAYS);
        p_interface_put_way : assert (int'(home.put_way_q[index]) < WAYS);
        p_interface_fill_way : assert (int'(home.fill_way_q[index]) < WAYS);
      end
  end
  logic sc_check_seen_q, sc_probe_seen_q;
  logic [5:0] sc_check_tid_q;
  always_ff @(posedge i_clk)
    if (i_rst) begin
      sc_check_seen_q <= 0;
      sc_probe_seen_q <= 0;
      sc_check_tid_q  <= 0;
    end else if (home.o_p_valid && i_p_ready) begin
      if (outgoing_probe.opcode == coherence_pkg::CheckSC) begin
        sc_check_seen_q <= 1;
        sc_check_tid_q  <= outgoing_probe.tid;
      end
      if (sc_check_seen_q && outgoing_probe.opcode == coherence_pkg::ProbeRead &&
          outgoing_probe.tid == sc_check_tid_q)
        sc_probe_seen_q <= 1;
    end
  coh_g_t result, grant_packet;
  coh_d_t granting_request;
  assign result = home.result;
  assign grant_packet = home.o_g;
  assign granting_request = home.completions.work[home.completions.grant_slot_q];
  always_ff @(posedge i_clk)
    if (!i_rst) begin
      if (home.run && home.result_valid && !result.error)
        p_contract_result : assert (allowed(home.waiting_opcode[result.tid], result.opcode));
      if (home.o_g_valid && !grant_packet.error) begin
        p_contract_grant : assert (allowed(granting_request.opcode, grant_packet.opcode));
        c_contract_load : cover (granting_request.opcode == coherence_pkg::GetS);
        c_contract_lr : cover (granting_request.opcode == coherence_pkg::LoadReserved);
        c_contract_amo : cover (granting_request.opcode == coherence_pkg::Atomic);
        c_contract_sc :
        cover (granting_request.opcode == coherence_pkg::StoreConditional &&
            grant_packet.opcode == coherence_pkg::GrantM && sc_probe_seen_q);
        c_contract_zero : cover (granting_request.opcode == coherence_pkg::GetMZero);
      end
    end
`ifdef FROST_RVY
  logic rvy_home_past_q = 1'b0;
  always_ff @(posedge i_clk) begin
    rvy_home_past_q <= 1'b1;
    if (!i_rst) begin
      if (!home.o_mem_req_write)
        p_rvy_mem_read_ctag_zero : assert (home_mem_req_ctag == '0);
      if (rvy_home_past_q && !$past(i_rst) && $past(home.o_mem_req_valid && !i_mem_ready))
        p_rvy_mem_req_ctag_stable : assert (home_mem_req_ctag == $past(home_mem_req_ctag));
      if (home.o_g_valid && grant_packet.q.src == 2'd2)
        p_rvy_dma_grant_ctag_zero : assert (`FROST_COH_CTAG_OF(grant_packet) == 2'b00);
    end
  end
`endif
`ifdef HOME_SERIAL_PROOF
  `include "coherence_home_serial_properties.svh"
`endif
  if (COVER_MODE) begin : gen_witness
    logic [2:0] request_case;
    logic reset_seen_q = 0;
`ifdef HOME_SERIAL_PROOF
    logic [1:0] sent_q;
`else
    logic sent_q;
`endif
    logic reply_valid_q, completion_valid_q, memory_valid_q;
    logic [4:0] memory_id_q;
    coh_d_t demand;
    coh_r_t reply_q;
    coh_c_t completion_q;
    coh_p_t probe;
    assign probe = home.o_p;
    always_comb begin
      demand = '0;
      demand.size = 3;
      case (request_case)
        0: demand.opcode = coherence_pkg::GetS;
        1: demand.opcode = coherence_pkg::LoadReserved;
        2: demand.opcode = coherence_pkg::Atomic;
        3: demand.opcode = coherence_pkg::StoreConditional;
        default: demand.opcode = coherence_pkg::GetMZero;
      endcase
`ifdef HOME_SERIAL_PROOF
      demand.q.id = {1'b0, serial_endpoint ^ (sent_q == 0 ? 3'd0 : 3'd1)};
      if (sent_q != 0) demand.opcode = coherence_pkg::Atomic;
`endif
    end
    always_ff @(posedge i_clk) begin
      reset_seen_q <= 1;
      assume (i_rst == !reset_seen_q);
      assume (request_case <= 4);
      assume (!i_stop && !i_w_valid && i_wa_ready && i_u_ready && i_mem_ready && !i_mem_error);
`ifdef HOME_SERIAL_PROOF
      assume (i_d_valid == (sent_q < 2 && !i_rst) && i_d == demand);
`else
      assume (i_d_valid == (!sent_q && !i_rst) && i_d == demand);
`endif
      assume (i_p_ready == !reply_valid_q && i_r_valid == reply_valid_q && i_r == reply_q);
      assume (i_g_ready == !completion_valid_q && i_c_valid == completion_valid_q &&
          i_c == completion_q);
      assume (i_mem_valid == memory_valid_q && i_mem_id == memory_id_q);
      if (i_rst) begin
        request_case <= i_case;
        sent_q <= 0;
        reply_valid_q <= 0;
        completion_valid_q <= 0;
        memory_valid_q <= 0;
        memory_id_q <= 0;
        reply_q <= '0;
        completion_q <= '0;
      end else begin
`ifdef HOME_SERIAL_PROOF
        if (i_d_valid && home.o_d_ready) sent_q <= sent_q + 1'b1;
`else
        if (i_d_valid && home.o_d_ready) sent_q <= 1;
`endif
        if (home.o_p_valid && i_p_ready) begin
          reply_valid_q <= 1;
          reply_q <= '0;
          reply_q.opcode <= probe.opcode == coherence_pkg::CheckSC ?
              coherence_pkg::CheckAck : coherence_pkg::ProbeAck;
          reply_q.tid <= probe.tid;
          reply_q.addr <= probe.addr;
          reply_q.sc_valid <= probe.opcode == coherence_pkg::CheckSC;
          reply_q.clear <= 1;
        end else if (i_r_valid && home.o_r_ready) reply_valid_q <= 0;
        if (home.o_g_valid && i_g_ready) begin
          completion_valid_q <= 1;
          completion_q <= '0;
          completion_q.q <= grant_packet.q;
          completion_q.tid <= grant_packet.tid;
          completion_q.addr <= grant_packet.addr;
          completion_q.status <= coherence_pkg::Consumed;
          completion_q.write_done <= 1;
        end else if (i_c_valid && home.o_c_ready) completion_valid_q <= 0;
        memory_valid_q <= home.o_mem_req_valid && i_mem_ready;
        if (home.o_mem_req_valid && i_mem_ready) memory_id_q <= home.o_mem_req_id;
      end
    end
  end
endmodule
