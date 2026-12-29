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

module vector_memory_home_probe #(
    parameter int ADDR_WIDTH = 32,
    parameter int RESULTS = 8,
    parameter int FILLS = 8,
    parameter int TOKEN_BITS = 4
) (
    input logic clk,
    input logic rst,
    input logic lookup,
    input logic [ADDR_WIDTH-1:0] lookup_addr,
    input logic [TOKEN_BITS-1:0] lookup_token,
    input logic [ADDR_WIDTH-1:0] decision_addr,
    input logic [TOKEN_BITS-1:0] decision_token,
    input logic decision,
    input logic hit,
    input logic prefetch,
    input logic join_fill,
    input logic allocate_fill,
    input logic keep_data,
    input logic probe_request,
    input logic [ADDR_WIDTH+29:0] probe,
    input logic probe_reply,
    input logic [ADDR_WIDTH+274:0] reply,
    input logic read_turn,
    input logic data_valid,
    input logic [TOKEN_BITS-1:0] data_token,
    input logic [RESULTS-1:0][3:0] opcode,
    input logic [FILLS-1:0] fill_live,
    input logic demand,
    input logic [3:0] demand_opcode,
    input logic [8:0] demand_id,
    input logic [ADDR_WIDTH-1:0] demand_addr,
    input logic grant,
    input logic [ADDR_WIDTH+274:0] g,
    input logic release_valid,
    input logic [ADDR_WIDTH+14:0] u,
    input logic read_request,
    input logic [ADDR_WIDTH-1:0] memory_addr,
    input logic [4:0] memory_id,
    input logic memory_reply,
    input logic [4:0] reply_id
);
  `FROST_COHERENCE_TYPES(ADDR_WIDTH)
  coh_p_t probe_packet;
  coh_r_t reply_packet;
  assign probe_packet = probe;
  assign reply_packet = reply;
  coh_g_t grant_packet;
  coh_u_t release_packet;
  assign grant_packet   = g;
  assign release_packet = u;

  int fd;
  int cycle = 0;
  initial begin
    string out;
    if (!$value$plusargs("vector_probe_dir=%s", out)) $fatal(1, "missing vector_probe_dir");
    fd = $fopen({out, "/home-events.txt"}, "w");
    if (fd == 0) $fatal(1, "could not open home-events.txt");
  end
  final $fclose(fd);
  always @(posedge clk) begin
    cycle <= cycle + 1;
    if (!rst) begin
      if (lookup) $fwrite(fd, "%0d tag %x %0d\n", cycle, lookup_addr, lookup_token);
      if (decision && int'(decision_token) < RESULTS)
        $fwrite(
            fd,
            "%0d decision %x %0d %0d %0d %0d %0d %0d %0d\n",
            cycle,
            decision_addr,
            decision_token,
            opcode[int'(decision_token)],
            hit,
            prefetch,
            join_fill,
            allocate_fill,
            keep_data
        );
      if (probe_request)
        $fwrite(fd, "%0d probe %x %0d\n", cycle, probe_packet.addr, probe_packet.tid);
      if (probe_reply)
        $fwrite(fd, "%0d probe_reply %x %0d\n", cycle, reply_packet.addr, reply_packet.tid);
      if (read_turn) $fwrite(fd, "%0d row\n", cycle);
      if (data_valid) $fwrite(fd, "%0d data %0d\n", cycle, data_token);
      if (demand)
        $fwrite(fd, "%0d demand %x %0d %0d\n", cycle, demand_addr, demand_opcode, demand_id);
      if (grant)
        $fwrite(
            fd,
            "%0d grant %x %0d %0d\n",
            cycle,
            grant_packet.addr,
            grant_packet.q,
            grant_packet.opcode
        );
      if (release_valid)
        $fwrite(fd, "%0d release %x %0d\n", cycle, release_packet.addr, release_packet.q);
      if (read_request)
        $fwrite(
            fd, "%0d memory %x %0d %0d\n", cycle, memory_addr, memory_id, $countones(fill_live)
        );
      if (memory_reply) $fwrite(fd, "%0d return %0d\n", cycle, reply_id);
    end
  end
endmodule

bind coherence_home vector_memory_home_probe #(
    .ADDR_WIDTH(ADDR_WIDTH),
    .RESULTS(RESULTS),
    .FILLS(FILLS),
    .TOKEN_BITS(TokenBits)
) vector_memory_home_probe_inst (
    .clk(i_clk),
    .rst(rst_self),
    .lookup(array_req_valid && tag_request_ready),
    .lookup_addr(array_req_addr),
    .lookup_token(array_req_token),
    .decision_addr(decision_addr),
    .decision_token(array_token),
    .decision(run && array_response),
    .hit(decision_hit),
    .prefetch(lookup_prefetch_q),
    .join_fill(decision_join),
    .allocate_fill(decision_fill),
    .keep_data(|engine_take_spec),
    .probe_request(o_p_valid && i_p_ready),
    .probe(o_p),
    .probe_reply(i_r_valid && o_r_ready),
    .reply(i_r),
    .read_turn(row_request_valid && row_request_ready),
    .data_valid(array_data_valid),
    .data_token(array_data_token),
    .opcode(engine_opcode),
    .fill_live(fill_live_q),
    .demand(o_accepted),
    .demand_opcode(o_accepted_opcode),
    .demand_id(o_accepted_q),
    .demand_addr(o_accepted_addr),
    .grant(o_g_valid && i_g_ready),
    .g(o_g),
    .release_valid(o_u_valid && i_u_ready),
    .u(o_u),
    .read_request(o_mem_req_valid && i_mem_req_ready && !o_mem_req_write),
    .memory_addr(o_mem_req_addr),
    .memory_id(o_mem_req_id),
    .memory_reply(i_mem_resp_valid),
    .reply_id(i_mem_resp_id)
);

module vector_memory_probe (
    input logic clk,
    input logic rst,
    input logic command_valid,
    input logic done,
    input logic req_valid,
    input logic [riscv_pkg::PhysAddrBits-1:0] req_addr,
    input logic [3:0] req_id,
    input logic resp_valid,
    input logic [3:0] resp_id,
    input logic [1:0] contexts,
    input logic [5:0] slots,
    input logic writeback
);
  int fd;
  int cycle = 0;
  initial begin
    string out;
    if (!$value$plusargs("vector_probe_dir=%s", out)) $fatal(1, "missing vector_probe_dir");
    fd = $fopen({out, "/client-events.txt"}, "w");
    if (fd == 0) $fatal(1, "could not open client-events.txt");
  end
  final $fclose(fd);
  always @(posedge clk) begin
    cycle <= cycle + 1;
    if (!rst) begin
      if (command_valid) $fwrite(fd, "%0d command\n", cycle);
      if (done) $fwrite(fd, "%0d done\n", cycle);
      if (req_valid)
        $fwrite(
            fd,
            "%0d request %x %0d %0d %0d\n",
            cycle,
            req_addr,
            req_id,
            $countones(
                contexts
            ),
            $countones(
                slots
            )
        );
      if (resp_valid) $fwrite(fd, "%0d reply %0d\n", cycle, resp_id);
      if (writeback) $fwrite(fd, "%0d writeback\n", cycle);
    end
  end
endmodule

bind vec_vmu vector_memory_probe vector_memory_probe_inst (
    .clk(i_clk),
    .rst(i_rst),
    .command_valid(cmd_accept),
    .done(o_done),
    .req_valid(o_lc_req_valid && i_lc_req_ready),
    .req_addr(o_lc_req_addr),
    .req_id(o_lc_req_id),
    .resp_valid(i_lc_resp_valid),
    .resp_id(i_lc_resp_id),
    .contexts(ctx_live_q),
    .slots(buf_valid_q),
    .writeback(o_xw_en)
);
