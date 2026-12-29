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

// Compose the actual queue with its producer and instruction-class function.
// Control and instruction bits remain free throughout stalls, wraps and flushes.
module decoded_exception_classes #(
    parameter bit VECTOR = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_flush,
    input logic i_stall,
    input logic i_stall_late,
    input logic i_pop,
    input riscv_pkg::from_id_to_ex_t i_next
);
  riscv_pkg::from_id_to_ex_t producer_q, producer_next, packet;
  logic shadow;
  logic full, valid;
  logic armed_q = 1'b0;
  assign producer_next = ((i_stall || i_stall_late) && !i_flush) ? producer_q : i_next;
  always_ff @(posedge i_clk) begin
    producer_q <= producer_next;
    armed_q <= 1'b1;
    if (!armed_q) assume (i_rst);
    if (armed_q && !i_rst && valid)
      assert (shadow == riscv_pkg::vector_restart_forbidden(packet, VECTOR, 256));
    cover (armed_q && full && i_pop);
    cover (armed_q && valid && i_flush);
    cover (armed_q && valid && shadow);
  end
  decoded_bundle_queue #(
      .DEPTH(4),
      .WIDTH($bits(producer_q)),
      .SHADOW_WIDTH(1),
      .SPLIT_SHADOW_STALL(1'b1)
  ) queue (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_flush(i_flush),
      .i_advance(!(i_stall || i_stall_late) || i_flush),
      .i_valid(producer_q.is_real),
      .i_packet(producer_q),
      .i_shadow(riscv_pkg::vector_restart_forbidden(producer_q, VECTOR, 256)),
      .i_shadow_next(riscv_pkg::vector_restart_forbidden(producer_next, VECTOR, 256)),
      .i_shadow_next_go(riscv_pkg::vector_restart_forbidden(i_next, VECTOR, 256)),
      .i_shadow_next_hold(riscv_pkg::vector_restart_forbidden(producer_q, VECTOR, 256)),
      .i_stall_early(i_stall),
      .i_stall_late(i_stall_late),
      .i_stall_flush(i_flush),
      .i_indirect(1'b0),
      .i_pop(i_pop),
      .o_full(full),
      .o_valid(valid),
      .o_packet(packet),
      .o_shadow(shadow),
      .o_shadow_next(),
      .o_indirect_pending()
  );
endmodule
