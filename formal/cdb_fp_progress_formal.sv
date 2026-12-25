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

// Bounded wait of a floating-point result at the input of the CDB arbiter.
//
// Every completion is a free input. A result that the arbiter passes over
// means that two results of higher priority take both lanes in that cycle.
// Each of those completes one other instruction, once. While the result waits
// without a flush, those are the other instructions in the ROB when the wait
// starts, and the ones dispatched after them before its own instruction can
// retire: at most ReorderBufferDepth - 1 of each, which rob_occupancy proves.
//
// The completion budget is an assumption about an interval without recovery
// in which the vector input to slot 6 is idle. The bound starts when the
// result is presented to the arbiter and ends at the grant: the result is
// passed over in at most WaitBound cycles. It does not cover the FP pipeline,
// its result FIFO, the adapters, the slot-6 multiplexer or competing vector
// results, so it is not the latency of an FP operation.
module cdb_fp_progress_formal (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_kill,
    input riscv_pkg::fu_complete_t i_alu,
    input riscv_pkg::fu_complete_t i_mul,
    input riscv_pkg::fu_complete_t i_div,
    input riscv_pkg::fu_complete_t i_mem,
    input riscv_pkg::fu_complete_t i_fp_add,
    input riscv_pkg::fu_complete_t i_fp_mul,
    input riscv_pkg::fu_complete_t i_fp_div,
    input riscv_pkg::fu_complete_t i_alu2,
    input logic i_alu_value_is_live,
    input logic i_alu2_value_is_live,
    // The watched unit, sampled in reset, and the other completions that can
    // still arrive when its result starts to wait.
    input logic [1:0] i_watch_unit,
    input logic [6:0] i_room
);

  localparam int unsigned NumFus = riscv_pkg::NumFus;
  localparam int unsigned RobOthers = riscv_pkg::ReorderBufferDepth - 1;
  localparam int unsigned RoomMax = 2 * RobOthers;
  localparam int unsigned WaitBound = RoomMax / 2;

  riscv_pkg::cdb_broadcast_t cdb, cdb_2;
  logic [NumFus-1:0] grant, grant_raw;
  cdb_arbiter #(
      .FORMAL_ASSUME_VALUE_SOURCE_CONTRACT(1'b0)
  ) u_arbiter (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_fu_complete_0(i_alu),
      .i_fu_complete_1(i_mul),
      .i_fu_complete_2(i_div),
      .i_fu_complete_3(i_mem),
      .i_fu_complete_4(i_fp_add),
      .i_fu_complete_5(i_fp_mul),
      .i_fu_complete_6(i_fp_div),
      .i_fu_complete_7(i_alu2),
      .i_alu_value_is_live(i_alu_value_is_live),
      .i_alu_live_value(i_alu.value),
      .i_alu_tree_fallback_value(i_alu.value),
      .i_alu2_value_is_live(i_alu2_value_is_live),
      .i_alu2_live_value(i_alu2.value),
      .i_alu2_tree_fallback_value(i_alu2.value),
      .i_kill(i_kill),
      .o_cdb(cdb),
      .o_cdb_2(cdb_2),
      .o_lane0_tree_fallback_value(),
      .o_lane1_tree_fallback_value(),
      .o_lane0_select_alu_live(),
      .o_lane0_select_alu2_live(),
      .o_lane1_select_alu_live(),
      .o_lane1_select_alu2_live(),
      .o_grant(grant),
      .o_grant_raw(grant_raw)
  );

  // Watch FP_ADD, FP_MUL or FP_DIV, in rising priority. The masks name the
  // units ahead of each, from the documented bus order.
  localparam logic [NumFus-1:0] NonFp = (NumFus'(1) << riscv_pkg::FU_MUL) |
      (NumFus'(1) << riscv_pkg::FU_MEM) | (NumFus'(1) << riscv_pkg::FU_ALU) |
      (NumFus'(1) << riscv_pkg::FU_ALU2) | (NumFus'(1) << riscv_pkg::FU_DIV);
  localparam logic [NumFus-1:0] AheadOfMul = NonFp | (NumFus'(1) << riscv_pkg::FU_FP_DIV);
  localparam logic [NumFus-1:0] AheadOfAdd = AheadOfMul | (NumFus'(1) << riscv_pkg::FU_FP_MUL);

  logic started = 1'b0;
  logic [1:0] unit_q;
  always_ff @(posedge i_clk) begin
    started <= 1'b1;
    if (!i_rst_n) unit_q <= i_watch_unit;
  end
  logic valid, granted;
  logic [NumFus-1:0] ahead;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag;
  always_comb begin
    unique case (unit_q)
      2'd0: begin
        valid   = i_fp_add.valid;
        granted = grant[riscv_pkg::FU_FP_ADD];
        ahead   = AheadOfAdd;
        tag     = i_fp_add.tag;
      end
      2'd1: begin
        valid   = i_fp_mul.valid;
        granted = grant[riscv_pkg::FU_FP_MUL];
        ahead   = AheadOfMul;
        tag     = i_fp_mul.tag;
      end
      default: begin
        valid   = i_fp_div.valid;
        granted = grant[riscv_pkg::FU_FP_DIV];
        ahead   = NonFp;
        tag     = i_fp_div.tag;
      end
    endcase
  end

  // A kill ends the wait; the units drop or resend their results after it.
  wire waiting = valid && !i_kill;
  wire [3:0] others = 4'($countones(grant & ahead));
  logic armed_q;
  logic [6:0] wait_q, room_q;
  wire [6:0] wait_now = armed_q ? wait_q : '0;
  wire [6:0] room_now = armed_q ? room_q : i_room;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      armed_q <= 1'b0;
      wait_q  <= '0;
      room_q  <= '0;
    end else begin
      armed_q <= waiting && !granted;
      if (waiting) begin
        wait_q <= wait_now + 1'b1;
        room_q <= room_now - 7'(others);
      end
    end
  end

  always_comb begin
    if (!started) assume (!i_rst_n);
    a_rob_room : assume (i_room <= 7'(RoomMax));
    if (i_rst_n && waiting) a_one_completion_each : assume (7'(others) <= room_now);
  end

  always_comb begin
    if (started) begin
      // The lemma, for any inputs: a result passed over leaves neither lane
      // to a unit behind it.
      if (waiting && !granted) begin
        p_two_ahead : assert (others == 2);
        p_both_lanes : assert (cdb.valid && cdb_2.valid && $countones(grant) == 2);
      end
      if (granted) begin
        p_delivered : assert ((cdb.valid && cdb.tag == tag) || (cdb_2.valid && cdb_2.tag == tag));
      end
      p_kill_only : assert (grant == (i_kill ? '0 : grant_raw));
      if (armed_q) begin
        i_ledger : assert (8'(wait_q) * 2 + 8'(room_q) <= 8'(RoomMax));
        p_wait : assert (wait_q <= 7'(WaitBound));
      end
      if (i_rst_n && waiting && wait_now == 7'(WaitBound)) p_bound : assert (granted);
    end
  end

  always_comb begin
    if (started && i_rst_n) begin
      c_add_waits : cover (unit_q == 0 && waiting && granted && wait_now == 3);
      c_mul_waits : cover (unit_q == 1 && waiting && granted && wait_now == 3);
      c_div_waits : cover (unit_q == 2 && waiting && granted && wait_now == 3);
      c_killed : cover (armed_q && i_kill);
    end
  end
endmodule
