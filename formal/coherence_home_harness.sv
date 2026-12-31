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

// The two-slot case revisits a victim while B is delayed. The four-slot
// case keeps every B pending through the last demand eviction.
module coherence_home_harness #(
    parameter bit FAIL_B = 1'b0,
    parameter bit WB4 = 1'b0
) (
    input logic i_clk,
    input logic i_rst
);
  `FROST_COHERENCE_TYPES(32)
  logic past_valid = 1'b0;
  logic [3:0] number_q;
  logic write_stalled_q, mem_ready;
  logic live_q, d_ready, p_valid, r_valid, r_ready, g_valid, c_valid, c_ready, u_valid;
  wire offer = !live_q && number_q < (WB4 ? 10 : 3);
  coh_d_t demand;
  coh_p_t probe;
  coh_r_t reply;
  coh_g_t grant;
  coh_c_t completion;
  logic mem_valid, mem_write, read_pending, b_pending, response_valid;
  logic [4:0] mem_id, b_id, response_id, read_id;
  logic [6:0] b_age;
  logic response_error;
  always_comb begin
    demand = '0;
    demand.opcode = coherence_pkg::DMAWrite;
    demand.q.src = 2;
    demand.q.port_class = 3;
    demand.addr = number_q == 1 ? 32'd128 : 32'd0;
    demand.mask = '1;
    if (WB4) begin
      // Exercise a forwarded upper sector and a zero fill in set one.
      // In set zero, write six distinct lines to fill the four ways and
      // detach two dirty victims. A prefetch takes the third slot and a
      // demand takes the fourth. The 1 KiB stride skips the folded bit.
      demand.addr = {18'b0, number_q, 10'b0};
      demand.size = 3'd5;
      if (number_q < 2) begin
        demand.q = '0;
        demand.size = 3'd3;
        demand.mask = '0;
        demand.addr[6] = 1'b1;
        demand.addr[5] = number_q == 0;
        demand.opcode = number_q == 0 ? coherence_pkg::GetS : coherence_pkg::GetMZero;
      end else if (number_q == 8) begin
        demand.opcode = coherence_pkg::Prefetch;
        demand.q.src  = 3;
        demand.mask   = '0;
      end else demand.wdata = '1;
    end
    mem_ready = !WB4 || !mem_write || write_stalled_q;
    response_valid = read_pending || (!WB4 && b_pending && b_age == 50);
    response_id = read_pending ? read_id : b_id;
    response_error = !read_pending && FAIL_B;
  end
  coherence_home #(
      .NUM_WB(WB4 ? 4 : 2),
      .COMPLETIONS(2),
      .RESULTS(2),
      .PREFETCH_SLOTS(0),
      .FILLS(2),
      .LINE_BYTES(WB4 ? 64 : 32),
      .CACHE_BYTES(WB4 ? 512 : 64),
      .WAYS(WB4 ? 4 : 1),
      .ULTRA(0)
  ) home (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_fatal_stop(1'b0),
      .i_d_valid(offer),
      .o_d_ready(d_ready),
      .i_d(demand),
      .i_fast_valid(1'b0),
      .o_fast_ready(),
      .i_fast_d('0),
      .o_p_valid(p_valid),
      .i_p_ready(!r_valid),
      .o_p(probe),
      .i_r_valid(r_valid),
      .o_r_ready(r_ready),
      .i_r(reply),
      .i_r_key({2{reply.tid, reply.addr[31:5]}}),
      .i_w_valid(1'b0),
      .o_w_ready(),
      .i_w('0),
      .o_wa_valid(),
      .i_wa_ready(1'b1),
      .o_wa(),
      .o_g_valid(g_valid),
      .i_g_ready(1'b1),
      .o_g(grant),
      .i_c_valid(c_valid),
      .o_c_ready(c_ready),
      .i_c(completion),
      .o_u_valid(u_valid),
      .i_u_ready(1'b1),
      .o_u(),
      .o_prefetch_room(),
      .o_accepted(),
      .o_accepted_opcode(),
      .o_accepted_q(),
      .o_accepted_addr(),
      .o_mem_req_valid(mem_valid),
      .i_mem_req_ready(mem_ready),
      .o_mem_req_write(mem_write),
      .o_mem_req_addr(),
      .o_mem_req_data(),
      .o_mem_req_mask(),
      .o_mem_req_id(mem_id),
      .i_mem_resp_valid(response_valid),
      .i_mem_resp_id(response_id),
      .i_mem_resp_data({(WB4 ? 512 : 256) {WB4}}),
      .i_mem_resp_error(response_error),
      .o_fatal(),
      .o_fatal_addr()
  );
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (!past_valid)
      assume (i_rst);
      else assume (!i_rst);
    if (i_rst) begin
      number_q <= 0;
      write_stalled_q <= 0;
      live_q <= 0;
      r_valid <= 0;
      reply <= '0;
      c_valid <= 0;
      completion <= '0;
      read_pending <= 0;
      b_pending <= 0;
      b_id <= 0;
      b_age <= 0;
    end else begin
      if (offer && d_ready) live_q <= 1;
      write_stalled_q <= mem_valid && !mem_ready;
      if (u_valid) begin
        live_q   <= 0;
        number_q <= number_q + 1'b1;
      end
      if (p_valid && !r_valid) begin
        r_valid <= 1;
        reply <= '0;
        reply.tid <= probe.tid;
        reply.addr <= probe.addr;
        reply.clear <= 1;
      end
      if (r_valid && r_ready) r_valid <= 0;
      if (g_valid) begin
        c_valid <= 1;
        completion.q <= grant.q;
        completion.tid <= grant.tid;
        completion.addr <= grant.addr;
        completion.status <= coherence_pkg::Consumed;
        completion.write_done <= !WB4 || (number_q != 0 && number_q != 8);
      end
      if (c_valid && c_ready) c_valid <= 0;
      read_pending <= mem_valid && !mem_write;
      if (mem_valid && !mem_write) read_id <= mem_id;
      if (!WB4 && mem_valid && mem_write) begin
        b_pending <= 1;
        b_id <= mem_id;
        b_age <= 0;
      end else if (b_pending && b_age < 50) b_age <= b_age + 1'b1;
      if (response_valid && !read_pending) b_pending <= 0;
    end
  end
endmodule
