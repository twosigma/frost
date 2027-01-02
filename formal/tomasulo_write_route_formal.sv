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

// A fence at an empty boundary can switch a short store stream to the
// direct path. Check the two paths at the actual router pins for arbitrary
// ROB behavior and SQ packets with matching registered copies. The history
// bits are for witnesses only.
module tomasulo_write_route_formal #(
    localparam int unsigned Bits = riscv_pkg::XLEN + riscv_pkg::MemDataBits +
        riscv_pkg::MemStrbBits + $bits(
        riscv_pkg::mem_size_e
    ) + riscv_pkg::ReorderBufferTagWidth + 5
) (
    input logic i_clk,
    input logic head_tags_match,
    input logic i_rst_n,
    input logic direct,
    input logic empty,
    input logic valid,
    input logic drain,
    input logic absorb,
    input logic pass,
    input logic buffer_en,
    input logic sq_en,
    input logic sq_copies_match,
    input logic gather,
    input logic port_en,
    input logic fence,
    input logic drained,
    input logic router_done,
    input logic router_error,
    input logic sq_done,
    input logic sq_error,
    input logic [Bits-1:0] sq_packet,
    input logic [Bits-1:0] port_packet,
    input logic [Bits-1:0] drain_packet
);
  logic started = 0;
  logic [2:0] stage;
  always_ff @(posedge i_clk) begin
    // The SQ is a black box here. The fill proof checks the real outputs.
    if (!started) assume (!i_rst_n);
    if (started) assume (sq_copies_match);
    // The ROB is free here. rob_occupancy proves its head tag copies.
    if (started) assume (head_tags_match);
    started <= 1;
    if (started && i_rst_n) begin
      p_empty : assert (empty == !valid);
      p_exclusive : assert (!direct || (empty && !drain));
      p_mode : assert ({absorb, pass} == {sq_en && !direct && gather, sq_en && !direct && !gather});
      p_enable : assert (port_en == (buffer_en || (direct && sq_en)));
      p_send : assert (port_en == (drain || (sq_en && !absorb)));
      if (drain) p_buffered : assert (port_packet == drain_packet);
      if (sq_en && !absorb && !drain) p_payload : assert (port_packet == sq_packet);
      if (direct) p_ack : assert ({sq_done, sq_error} == {router_done, router_error});

      c_drain_after_offer : cover (stage == 1 && drain);
      c_direct : cover (stage == 4 && direct && sq_en && gather);
      c_ack : cover (stage == 5 && direct && router_done && sq_done);
    end
    if (!i_rst_n) stage <= 0;
    else if (stage == 0 && absorb && !fence) stage <= 1;
    else if (stage == 1 && drain) stage <= 2;
    else if (stage == 2 && router_done) stage <= 3;
    else if (stage == 3 && drained && fence && !direct) stage <= 4;
    else if (stage == 4 && direct && sq_en && gather) stage <= 5;
  end
endmodule

bind tomasulo_wrapper tomasulo_write_route_formal write_route (
    .i_clk,
    .head_tags_match(head_tags == {HeadTagCopies{head_tag}}),
    .i_rst_n,
    .direct(gen_store_wbuf.direct_q),
    .empty(gen_store_wbuf.wbuf_empty),
    .valid(|gen_store_wbuf.u_wbuf.v_q),
    .drain(wbuf_drain_write),
    .absorb(gen_store_wbuf.u_wbuf.absorb),
    .pass(gen_store_wbuf.u_wbuf.pass),
    .buffer_en(gen_store_wbuf.unused_wbuf_en),
    .sq_en(sq_wr_en),
    .sq_copies_match({sq_route_en, sq_route_cached, sq_route_sector} ==
                     {sq_wr_en, sq_wr_is_cached, sq_wr_addr[riscv_pkg::XLEN-1:5]}),
    .gather(sq_wr_is_cached && !sq_wr_sc && !sq_wr_is_mmio),
    .port_en(o_sq_mem_write_en),
    .fence(gen_store_wbuf.fence),
    .drained(gen_store_wbuf.drained),
    .router_done(i_sq_mem_write_done),
    .router_error(i_sq_mem_write_error),
    .sq_done(sq_wr_done),
    .sq_error(sq_wr_error),
    .sq_packet({
      sq_wr_addr,
      sq_wr_data,
      sq_wr_byte_en,
      sq_wr_size,
      sq_wr_is_mmio,
      sq_wr_is_cached,
      sq_wr_sc,
      sq_wr_zero,
      sq_wr_more,
      sq_wr_tag
    }),
    .port_packet({
      o_sq_mem_write_addr,
      o_sq_mem_write_data,
      o_sq_mem_write_byte_en,
      o_sq_mem_write_size,
      o_sq_mem_write_is_mmio,
      o_sq_mem_write_is_cached,
      o_coherent_write_sc,
      o_coherent_write_zero,
      o_coherent_write_more,
      o_coherent_sq_write_tag
    }),
    .drain_packet({
      gen_store_wbuf.u_wbuf.dr_addr_q,
      gen_store_wbuf.u_wbuf.dr_data_q,
      gen_store_wbuf.u_wbuf.dr_strb_q,
      riscv_pkg::MEM_SIZE_DOUBLE,
      3'b010,
      gen_store_wbuf.u_wbuf.dr_zero_q,
      gen_store_wbuf.u_wbuf.dr_more_q,
      riscv_pkg::ReorderBufferTagWidth'(0)
    })
);
