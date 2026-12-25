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

// Save the return-stack state from each packet until its ROB entry is
// released, and maintain an architectural return stack updated in program
// order on retirement. A full flush discards the ROB head and all younger
// instructions: when a live head precedes all discarded operations, its
// dispatch snapshot is restored; when the ROB is empty or a trap squashes a
// simultaneously committing head, the retired return stack is restored instead.
// In both cases a full flush overrides any freed-checkpoint restore carried on
// i_recovery and clears push/pop replay.
module ras_flush_checkpoint #(
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned RasDepth = riscv_pkg::RasDepth,
    localparam int unsigned RasPtrBits = riscv_pkg::RasPtrBits,
    localparam int unsigned SnapshotBits = riscv_pkg::XLEN + 2 * RasPtrBits + 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic [1:0] i_allocate,
    input logic [1:0][TagBits-1:0] i_alloc_tag,
    input logic [1:0][SnapshotBits-1:0] i_snapshot,
    input logic [1:0] i_commit_valid,
    input logic [1:0] i_commit_push,
    input logic [1:0] i_commit_pop,
    input logic [1:0][riscv_pkg::XLEN-1:0] i_commit_link,
    input logic i_flush_all,
    input logic i_restore_head,
    input logic [TagBits-1:0] i_head_tag,
    input riscv_pkg::from_ex_comb_t i_recovery,
    output riscv_pkg::from_ex_comb_t o_recovery
);
  logic [1:0][SnapshotBits-1:0] head_snapshot;
  // Adjacent allocations write opposite banks. A live head has a snapshot
  // from its most recent allocation, including when a tag wraps to zero.
  for (genvar bank = 0; bank < 2; bank++) begin : gen_bank
    logic write_first, write_second;
    assign write_first  = i_allocate[0] && i_alloc_tag[0][0] == 1'(bank);
    assign write_second = i_allocate[1] && i_alloc_tag[1][0] == 1'(bank);
    sdp_dist_ram #(
        .ADDR_WIDTH(TagBits - 1),
        .DATA_WIDTH(SnapshotBits)
    ) u_snapshot (
        .i_clk,
        .i_write_enable(write_first || write_second),
        .i_write_address(write_first ? i_alloc_tag[0][TagBits-1:1] : i_alloc_tag[1][TagBits-1:1]),
        .i_read_address(i_head_tag[TagBits-1:1]),
        .i_write_data(write_first ? i_snapshot[0] : i_snapshot[1]),
        .o_read_data(head_snapshot[bank])
    );
  end

  // Architectural return stack updated in program order on retirement (slot 0
  // then slot 1), matching return_address_stack's push, pop, and swap rules.
  logic [RasPtrBits-1:0] ret_tos;
  logic [RasPtrBits:0] ret_valid_count;
  logic [1:0] ret_push_req;
  logic [1:0] ret_pop_req;
  assign ret_push_req = i_commit_valid & i_commit_push;
  assign ret_pop_req  = i_commit_valid & i_commit_pop;

  logic c0_swap, c0_push, c0_pop;
  logic [RasPtrBits-1:0] tos_after_0;
  logic [  RasPtrBits:0] cnt_after_0;
  assign c0_swap = ret_push_req[0] && ret_pop_req[0] && (ret_valid_count != '0);
  assign c0_push = ret_push_req[0] && !ret_pop_req[0];
  assign c0_pop  = ret_pop_req[0] && !ret_push_req[0] && (ret_valid_count != '0);
  always_comb begin
    tos_after_0 = ret_tos;
    cnt_after_0 = ret_valid_count;
    if (c0_push) begin
      tos_after_0 = ret_tos + RasPtrBits'(1);
      cnt_after_0 = (ret_valid_count != RasDepth[RasPtrBits:0]) ?
          ret_valid_count + (RasPtrBits + 1)'(1) : ret_valid_count;
    end else if (c0_pop) begin
      tos_after_0 = ret_tos - RasPtrBits'(1);
      cnt_after_0 = ret_valid_count - (RasPtrBits + 1)'(1);
    end
  end

  logic c1_swap, c1_push, c1_pop;
  logic [RasPtrBits-1:0] tos_after_1;
  logic [  RasPtrBits:0] cnt_after_1;
  assign c1_swap = ret_push_req[1] && ret_pop_req[1] && (cnt_after_0 != '0);
  assign c1_push = ret_push_req[1] && !ret_pop_req[1];
  assign c1_pop  = ret_pop_req[1] && !ret_push_req[1] && (cnt_after_0 != '0);
  always_comb begin
    tos_after_1 = tos_after_0;
    cnt_after_1 = cnt_after_0;
    if (c1_push) begin
      tos_after_1 = tos_after_0 + RasPtrBits'(1);
      cnt_after_1 = (cnt_after_0 != RasDepth[RasPtrBits:0]) ?
          cnt_after_0 + (RasPtrBits + 1)'(1) : cnt_after_0;
    end else if (c1_pop) begin
      tos_after_1 = tos_after_0 - RasPtrBits'(1);
      cnt_after_1 = cnt_after_0 - (RasPtrBits + 1)'(1);
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ret_tos         <= '0;
      ret_valid_count <= '0;
    end else begin
      ret_tos         <= tos_after_1;
      ret_valid_count <= cnt_after_1;
    end
  end

  // Two parity-interleaved banks hold the retired stack entries. When both
  // commit slots write in the same cycle, either their targets are adjacent
  // (opposite banks, both write) or identical (push+swap or swap+swap, where
  // slot 1 supersedes slot 0).
  localparam int unsigned RetBankAddrBits = RasPtrBits - 1;
  logic w0_en, w1_en;
  assign w0_en = c0_push || c0_swap;
  assign w1_en = c1_push || c1_swap;

  logic [1:0][riscv_pkg::XLEN-1:0] ret_bank_rd;
  for (genvar bank = 0; bank < 2; bank++) begin : gen_ret_bank
    logic w0_here, w1_here;
    assign w0_here = w0_en && (tos_after_0[0] == 1'(bank));
    assign w1_here = w1_en && (tos_after_1[0] == 1'(bank));
    sdp_dist_ram #(
        .ADDR_WIDTH(RetBankAddrBits),
        .DATA_WIDTH(riscv_pkg::XLEN)
    ) u_ret_stack (
        .i_clk,
        .i_write_enable(w0_here || w1_here),
        .i_write_address(w1_here ? tos_after_1[RasPtrBits-1:1] : tos_after_0[RasPtrBits-1:1]),
        .i_read_address(ret_tos[RasPtrBits-1:1]),
        .i_write_data(w1_here ? i_commit_link[1] : i_commit_link[0]),
        .o_read_data(ret_bank_rd[bank])
    );
  end

  logic [riscv_pkg::XLEN-1:0] ret_top;
  logic [SnapshotBits-1:0] retired_snapshot;
  logic [SnapshotBits-1:0] flush_snapshot;
  assign ret_top = (ret_valid_count != '0) ? ret_bank_rd[ret_tos[0]] : '0;
  assign retired_snapshot = {ret_tos, ret_valid_count, ret_top};
  assign flush_snapshot = i_restore_head ? head_snapshot[i_head_tag[0]] : retired_snapshot;

  always_comb begin
    o_recovery = i_recovery;
    if (i_flush_all) begin
      o_recovery.ras_misprediction = 1'b1;
      {o_recovery.ras_restore_tos, o_recovery.ras_restore_valid_count,
       o_recovery.ras_restore_top} = flush_snapshot;
      o_recovery.ras_pop_after_restore = 1'b0;
      o_recovery.ras_push_after_restore = 1'b0;
    end
  end
endmodule : ras_flush_checkpoint
