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

// =============================================================================
// sq_early_addr_pipeline
// =============================================================================
// Compute early store addresses for both dispatch slots. Register each ready
// base and immediate, then add them in the next cycle for timing.
//
// A store whose base is not ready becomes the slot's repair candidate. Its
// base reaches it in one of two ways:
//
// - Own answer. Dispatch asks the ROB about the base, and the answer arrives
//   on the slot's own done-repair channel (1 for slot 1, 4 for slot 2) in the
//   cycle after dispatch. When it reports the base done, the match and the
//   store's ROB tag and immediate are registered beside the channel's base,
//   and the next cycle adds them like a ready store's base and immediate:
//   the address reaches the SQ two cycles after dispatch. Replacing the
//   candidate in the meantime does not cancel it.
// - Live CDB. Otherwise the candidate watches both registered CDB lanes. A
//   match adds the lane's value to the immediate and latches the address,
//   with the store's ROB tag, into the hold register, which sends it on the
//   next cycle the slot's SQ port is free.
//
// Each slot's SQ port takes a fresh (ready-base) address first, then the
// hold, then an own-answer address; an own-answer address that finds the
// port taken moves to the hold when it is free. A newer unready store
// replaces the candidate; the old store gets its address from its own answer,
// or else at MEM_RS issue. Issue cancels a candidate or hold with that ROB
// tag before the tag can be reused: the store cannot commit until issue
// supplies its data. Any flush clears every stage.
// =============================================================================
module sq_early_addr_pipeline (
    input logic i_clk,
    input logic i_rst_n,

    // Flush controls
    input logic i_flush_all,
    input logic i_flush_en,

    // Live CDB lanes (the wrapper's registered copies). A candidate's base
    // can complete any number of cycles after dispatch.
    input riscv_pkg::cdb_broadcast_t i_cdb,
    input riscv_pkg::cdb_broadcast_t i_cdb_2,

    // MEM_RS issue of an SQ-bound op: cancels the candidate or hold with that
    // ROB tag, since the issue delivers the store's address to the SQ
    // (i_addr_update).
    input logic i_mem_rs_issue_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_mem_rs_issue_rob_tag,

    // Each slot's own done-repair channel (1: slot 1's first source, 4: slot
    // 2's first source, a store's base): valid, queried tag, and value, one
    // cycle after the dispatch that registered the query.
    input logic i_done_repair_valid_1,
    input logic i_done_repair_valid_4,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_1,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_4,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_1,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_4,

    // Dispatch packets + SQ alloc requests / full status
    input riscv_pkg::rs_dispatch_t i_mem_rs_dispatch,
    input riscv_pkg::rs_dispatch_t i_mem_rs_dispatch_2,
    input riscv_pkg::sq_alloc_req_t i_sq_alloc_req,
    input riscv_pkg::sq_alloc_req_t i_sq_alloc_req_2,
    input logic i_sq_full,
    input logic i_sq_full_for_2,
    // Data translation: the store queue's address copies below are zero
    // while it is active, when the SQ takes the MMU's physical address.
    input logic i_translation_active,

    // Early-address update packets to the store queue
    output riscv_pkg::sq_addr_update_t o_sq_early_addr_update,
    output riscv_pkg::sq_addr_update_t o_sq_early_addr_update_2,
    // Payload enables. Every source is a register, so each equals its
    // packet's valid.
    output logic o_sq_early_addr_capture_valid,
    output logic o_sq_early_addr_capture_valid_2,
    // The store queue's copies of the two packets' address and MMIO flag,
    // from their own take terms: the packets' fields without translation,
    // zero with it. Two explicit address copies per slot serve the lower and
    // upper halves of the store queue. The packets themselves feed the MMU
    // and its delay line.
    output logic [1:0][riscv_pkg::XLEN-1:0] o_sq_early_sq_address,
    output logic [1:0][riscv_pkg::XLEN-1:0] o_sq_early_sq_address_hi,
    output logic [1:0] o_sq_early_sq_is_mmio
);

  // ---------------------------------------------------------------------------
  // Input aliases with the wrapper's signal names.
  // ---------------------------------------------------------------------------
  wire o_sq_full = i_sq_full;
  wire o_sq_full_for_2 = i_sq_full_for_2;
  riscv_pkg::rs_dispatch_t mem_rs_dispatch;
  riscv_pkg::rs_dispatch_t mem_rs_dispatch_2;
  riscv_pkg::sq_alloc_req_t sq_alloc_req;
  riscv_pkg::sq_alloc_req_t sq_alloc_req_2;
  assign mem_rs_dispatch   = i_mem_rs_dispatch;
  assign mem_rs_dispatch_2 = i_mem_rs_dispatch_2;
  assign sq_alloc_req      = i_sq_alloc_req;
  assign sq_alloc_req_2    = i_sq_alloc_req_2;

  // ===========================================================================
  // Pipelined early store address: register dispatch base+imm, compute next cycle
  // ===========================================================================
  // Each slot has an independent pipeline and SQ update port. The two ROB tags
  // differ, so simultaneous updates cannot write the same SQ entry.
  logic sq_early_addr_valid_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_rob_tag_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_base_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_imm_q;
  logic sq_early_addr_repair_valid_q;
  logic sq_early_addr_repair_new_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_src1_tag_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_imm_q;

  // Slot-2 mirror
  logic sq_early_addr_valid_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_rob_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_base_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_imm_2_q;
  logic sq_early_addr_repair_valid_2_q;
  logic sq_early_addr_repair_new_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_rob_tag_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_src1_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_imm_2_q;

  // Live CDB matches. Lane 0 wins when both lanes carry the tag. Both slots
  // may match one broadcast when stores share a source tag; each adds its own
  // immediate to that base.
  logic sq_early_addr_repair_match;
  logic sq_early_addr_repair_fire;
  (* keep = "true" *) logic [1:0] sq_early_addr_repair_cond;
  assign sq_early_addr_repair_cond[0] = i_cdb.valid &&
      (sq_early_addr_repair_src1_tag_q == i_cdb.tag);
  assign sq_early_addr_repair_cond[1] = i_cdb_2.valid &&
      (sq_early_addr_repair_src1_tag_q == i_cdb_2.tag);
  assign sq_early_addr_repair_match = |sq_early_addr_repair_cond;
  assign sq_early_addr_repair_fire = sq_early_addr_repair_valid_q &&
                                     sq_early_addr_repair_match &&
                                     !i_flush_all && !i_flush_en;

  logic sq_early_addr_repair_match_2;
  logic sq_early_addr_repair_fire_2;
  (* keep = "true" *) logic [1:0] sq_early_addr_repair_cond_2;
  assign sq_early_addr_repair_cond_2[0] = i_cdb.valid &&
      (sq_early_addr_repair_src1_tag_2_q == i_cdb.tag);
  assign sq_early_addr_repair_cond_2[1] = i_cdb_2.valid &&
      (sq_early_addr_repair_src1_tag_2_q == i_cdb_2.tag);
  assign sq_early_addr_repair_match_2 = |sq_early_addr_repair_cond_2;
  assign sq_early_addr_repair_fire_2 = sq_early_addr_repair_valid_2_q &&
                                       sq_early_addr_repair_match_2 &&
                                       !i_flush_all && !i_flush_en;

  // Slot-2 alloc-accepted gate, the room check of store_queue.sv's
  // slot2_alloc_en:
  //   slot2 alloc fires iff i_alloc_2.valid && (slot1_alloc_en ? !full_for_2 : !full)
  //   where slot1_alloc_en = i_alloc.valid && !full.
  // Recheck room so an early address cannot target an allocation the SQ refused.
  logic slot2_sq_alloc_accepted;
  assign slot2_sq_alloc_accepted = sq_alloc_req_2.valid &&
                                   ((sq_alloc_req.valid && !o_sq_full) ?
                                    !o_sq_full_for_2 : !o_sq_full);

  logic slot1_new_ready_store, slot1_new_unready_store;
  logic slot2_new_ready_store, slot2_new_unready_store;
  assign slot1_new_ready_store   = sq_alloc_req.valid && !o_sq_full && mem_rs_dispatch.src1_ready;
  assign slot1_new_unready_store = sq_alloc_req.valid && !o_sq_full && !mem_rs_dispatch.src1_ready;
  assign slot2_new_ready_store   = slot2_sq_alloc_accepted && mem_rs_dispatch_2.src1_ready;
  assign slot2_new_unready_store = slot2_sq_alloc_accepted && !mem_rs_dispatch_2.src1_ready;

  // ---------------------------------------------------------------------------
  // Own-answer stage. A candidate loaded on the previous edge is the store
  // whose base query the slot's own channel answers this cycle. When the
  // answer reports its base done, register the match with the store's ROB
  // tag and immediate; the channel's base is registered on the same edge.
  // The registered match emits on the next cycle; that sum then has only
  // registers as operands, as a fresh update's has. A newer unready store
  // may replace the candidate on this edge without cancelling the answer.
  // A live match on this cycle cannot occur together with a done answer for
  // the same tag (the ROB records the broadcast's done bit on its edge), but
  // it is excluded anyway, as is MEM_RS issue of the store.
  // ---------------------------------------------------------------------------
  logic sq_early_addr_own_match_q, sq_early_addr_own_match_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_own_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_own_rob_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_own_imm_q, sq_early_addr_own_imm_2_q;
  logic [riscv_pkg::XLEN-1:0] done_repair_base_1_q, done_repair_base_4_q;

  logic slot1_mem_rs_issue_kill, slot2_mem_rs_issue_kill;
  assign slot1_mem_rs_issue_kill = i_mem_rs_issue_valid &&
                                   (i_mem_rs_issue_rob_tag == sq_early_addr_repair_rob_tag_q);
  assign slot2_mem_rs_issue_kill = i_mem_rs_issue_valid &&
                                   (i_mem_rs_issue_rob_tag == sq_early_addr_repair_rob_tag_2_q);

  logic slot1_own_answer, slot2_own_answer;
  assign slot1_own_answer = sq_early_addr_repair_valid_q && sq_early_addr_repair_new_q &&
      i_done_repair_valid_1 && (i_bypass_tag_1 == sq_early_addr_repair_src1_tag_q) &&
      !sq_early_addr_repair_fire && !slot1_mem_rs_issue_kill;
  assign slot2_own_answer = sq_early_addr_repair_valid_2_q && sq_early_addr_repair_new_2_q &&
      i_done_repair_valid_4 && (i_bypass_tag_4 == sq_early_addr_repair_src1_tag_2_q) &&
      !sq_early_addr_repair_fire_2 && !slot2_mem_rs_issue_kill;

  // ---------------------------------------------------------------------------
  // SQ port use. A fresh update lives for one cycle only, so it always wins.
  // The hold sends next. An own-answer address takes a free port in its one
  // cycle, or else moves to the hold when the hold is free; with neither it is
  // dropped and the store gets its address at MEM_RS issue.
  // ---------------------------------------------------------------------------
  logic sq_early_addr_repair_ready_q, sq_early_addr_repair_ready_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_hold_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_hold_rob_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_addr_hold_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_addr_hold_2_q;

  logic slot1_port_taken_by_fresh, slot2_port_taken_by_fresh;
  assign slot1_port_taken_by_fresh = sq_early_addr_valid_q;
  assign slot2_port_taken_by_fresh = sq_early_addr_valid_2_q;

  // The hold is free when it is empty or sends this cycle. An own-answer
  // address is blocked when the fresh update or the hold takes the port.
  logic slot1_hold_free, slot2_hold_free;
  logic slot1_own_blocked, slot2_own_blocked;
  assign slot1_hold_free = !sq_early_addr_repair_ready_q || !slot1_port_taken_by_fresh;
  assign slot2_hold_free = !sq_early_addr_repair_ready_2_q || !slot2_port_taken_by_fresh;
  assign slot1_own_blocked = sq_early_addr_own_match_q &&
      (slot1_port_taken_by_fresh || sq_early_addr_repair_ready_q);
  assign slot2_own_blocked = sq_early_addr_own_match_2_q &&
      (slot2_port_taken_by_fresh || sq_early_addr_repair_ready_2_q);

  // MEM_RS issue cancels a blocked own-answer address or a waiting hold.
  logic slot1_own_issue_kill, slot2_own_issue_kill;
  logic slot1_hold_issue_kill, slot2_hold_issue_kill;
  assign slot1_own_issue_kill = i_mem_rs_issue_valid &&
                                (i_mem_rs_issue_rob_tag == sq_early_addr_own_rob_tag_q);
  assign slot2_own_issue_kill = i_mem_rs_issue_valid &&
                                (i_mem_rs_issue_rob_tag == sq_early_addr_own_rob_tag_2_q);
  assign slot1_hold_issue_kill = i_mem_rs_issue_valid &&
                                 (i_mem_rs_issue_rob_tag == sq_early_addr_hold_rob_tag_q);
  assign slot2_hold_issue_kill = i_mem_rs_issue_valid &&
                                 (i_mem_rs_issue_rob_tag == sq_early_addr_hold_rob_tag_2_q);

  // Hold loads: a blocked own-answer address (the older store) wins over a
  // live match on the same edge. A live match always consumes the candidate,
  // so a candidate never waits on a broadcast it has already seen.
  logic slot1_hold_take_own, slot2_hold_take_own;
  logic slot1_hold_take_live, slot2_hold_take_live;
  assign slot1_hold_take_own = slot1_hold_free && slot1_own_blocked && !slot1_own_issue_kill;
  assign slot2_hold_take_own = slot2_hold_free && slot2_own_blocked && !slot2_own_issue_kill;
  assign slot1_hold_take_live = slot1_hold_free && !slot1_own_blocked &&
      sq_early_addr_repair_fire && !slot1_mem_rs_issue_kill;
  assign slot2_hold_take_live = slot2_hold_free && !slot2_own_blocked &&
      sq_early_addr_repair_fire_2 && !slot2_mem_rs_issue_kill;

  // The own-answer stage names the candidate while no newer store replaced
  // it, so a done answer also retires the candidate.
  logic slot1_own_retires_candidate, slot2_own_retires_candidate;
  assign slot1_own_retires_candidate = sq_early_addr_own_match_q && !sq_early_addr_repair_new_q;
  assign slot2_own_retires_candidate = sq_early_addr_own_match_2_q &&
                                       !sq_early_addr_repair_new_2_q;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) begin
      sq_early_addr_valid_q <= 1'b0;
      sq_early_addr_repair_valid_q <= 1'b0;
      sq_early_addr_repair_new_q <= 1'b0;
      sq_early_addr_repair_ready_q <= 1'b0;
      sq_early_addr_own_match_q <= 1'b0;
      sq_early_addr_valid_2_q <= 1'b0;
      sq_early_addr_repair_valid_2_q <= 1'b0;
      sq_early_addr_repair_new_2_q <= 1'b0;
      sq_early_addr_repair_ready_2_q <= 1'b0;
      sq_early_addr_own_match_2_q <= 1'b0;
    end else begin
      sq_early_addr_valid_q <= slot1_new_ready_store;
      sq_early_addr_rob_tag_q <= mem_rs_dispatch.rob_tag;
      sq_early_addr_base_q <= mem_rs_dispatch.src1_value[riscv_pkg::XLEN-1:0];
      sq_early_addr_imm_q <= mem_rs_dispatch.imm;

      // A newer unready store replaces the candidate. MEM_RS issue must beat
      // a simultaneous match because it already delivers the address.
      sq_early_addr_repair_new_q <= slot1_new_unready_store;
      if (slot1_new_unready_store) begin
        sq_early_addr_repair_valid_q <= 1'b1;
        sq_early_addr_repair_rob_tag_q <= mem_rs_dispatch.rob_tag;
        sq_early_addr_repair_src1_tag_q <= mem_rs_dispatch.src1_tag;
        sq_early_addr_repair_imm_q <= mem_rs_dispatch.imm;
      end else if (slot1_mem_rs_issue_kill || sq_early_addr_repair_fire ||
                   slot1_own_retires_candidate) begin
        sq_early_addr_repair_valid_q <= 1'b0;
      end
      sq_early_addr_own_match_q <= slot1_own_answer;
      sq_early_addr_repair_ready_q <= slot1_hold_take_own || slot1_hold_take_live ||
          (!slot1_hold_free && !slot1_hold_issue_kill);

      // Slot-2: same structure.
      sq_early_addr_valid_2_q <= slot2_new_ready_store;
      sq_early_addr_rob_tag_2_q <= mem_rs_dispatch_2.rob_tag;
      sq_early_addr_base_2_q <= mem_rs_dispatch_2.src1_value[riscv_pkg::XLEN-1:0];
      sq_early_addr_imm_2_q <= mem_rs_dispatch_2.imm;

      sq_early_addr_repair_new_2_q <= slot2_new_unready_store;
      if (slot2_new_unready_store) begin
        sq_early_addr_repair_valid_2_q <= 1'b1;
        sq_early_addr_repair_rob_tag_2_q <= mem_rs_dispatch_2.rob_tag;
        sq_early_addr_repair_src1_tag_2_q <= mem_rs_dispatch_2.src1_tag;
        sq_early_addr_repair_imm_2_q <= mem_rs_dispatch_2.imm;
      end else if (slot2_mem_rs_issue_kill || sq_early_addr_repair_fire_2 ||
                   slot2_own_retires_candidate) begin
        sq_early_addr_repair_valid_2_q <= 1'b0;
      end
      sq_early_addr_own_match_2_q <= slot2_own_answer;
      sq_early_addr_repair_ready_2_q <= slot2_hold_take_own || slot2_hold_take_live ||
          (!slot2_hold_free && !slot2_hold_issue_kill);
    end
  end

  // Payload registers of the own-answer stage: the candidate's ROB tag and
  // immediate and the own channel's base, loaded on every edge. Only a
  // registered match reads them.
  //
  // Each packet's ROB tag is also a register: on every edge it loads the tag
  // of the source that takes the port on the next cycle (a fresh update, else
  // the hold, else the own-answer stage), so the store queue's tag compare
  // starts from a single register. Only a valid packet reads it.
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_packet_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_packet_rob_tag_2_q;
  always_ff @(posedge i_clk) begin
    sq_early_addr_own_rob_tag_q <= sq_early_addr_repair_rob_tag_q;
    sq_early_addr_own_imm_q <= sq_early_addr_repair_imm_q;
    sq_early_addr_own_rob_tag_2_q <= sq_early_addr_repair_rob_tag_2_q;
    sq_early_addr_own_imm_2_q <= sq_early_addr_repair_imm_2_q;
    done_repair_base_1_q <= i_bypass_value_1[riscv_pkg::XLEN-1:0];
    done_repair_base_4_q <= i_bypass_value_4[riscv_pkg::XLEN-1:0];
    sq_early_addr_packet_rob_tag_q <= slot1_new_ready_store ? mem_rs_dispatch.rob_tag :
        (!slot1_hold_free && !slot1_hold_issue_kill) ? sq_early_addr_hold_rob_tag_q :
        slot1_hold_take_own ? sq_early_addr_own_rob_tag_q : sq_early_addr_repair_rob_tag_q;
    sq_early_addr_packet_rob_tag_2_q <= slot2_new_ready_store ? mem_rs_dispatch_2.rob_tag :
        (!slot2_hold_free && !slot2_hold_issue_kill) ? sq_early_addr_hold_rob_tag_2_q :
        slot2_hold_take_own ? sq_early_addr_own_rob_tag_2_q : sq_early_addr_repair_rob_tag_2_q;
  end

  // The device-quadrant test of a sum a + b, given its low half's 33-bit sum.
  // With the FROST map the sum is in the quadrant when its bits above 31 are
  // zero and bits 31:30 are 01. Sum bit k above 32 is zero exactly when
  // a[k] ^ b[k] equals the carry an all-zero upper half implies,
  // a[k-1] | b[k-1], and bit 32 when a[32] ^ b[32] equals the low half's carry
  // out, so only bits 31:30 and that carry wait for the low half's add.
  function automatic logic sum_device_quadrant(input logic [riscv_pkg::XLEN-1:0] a,
                                               input logic [riscv_pkg::XLEN-1:0] b,
                                               input logic [32:0] low);
    sum_device_quadrant = riscv_pkg::PmaUsesFrostMap ?
        ((&(~(a[riscv_pkg::XLEN-1:33] ^ b[riscv_pkg::XLEN-1:33] ^
              (a[riscv_pkg::XLEN-2:32] | b[riscv_pkg::XLEN-2:32])))) &&
         !(a[32] ^ b[32] ^ low[32]) && (low[31:30] == 2'b01)) :
        riscv_pkg::pma_device_quadrant(a + b);
  endfunction
  // An address sum from its low half's sum and the carry into the upper half.
  localparam int unsigned UpperSumBits = riscv_pkg::XLEN - 32;
  function automatic logic [riscv_pkg::XLEN-1:0] sum_from_low(input logic [riscv_pkg::XLEN-1:0] a,
                                                              input logic [riscv_pkg::XLEN-1:0] b,
                                                              input logic [32:0] low);
    sum_from_low = {
      a[riscv_pkg::XLEN-1:32] + b[riscv_pkg::XLEN-1:32] + UpperSumBits'(low[32]), low[31:0]
    };
  endfunction

  // Keep full XLEN address sums. Out-of-map stores fault at MEM_RS issue or
  // data translation, so their SQ entries never drain.
  logic [riscv_pkg::XLEN-1:0] sq_early_effective_addr;
  logic [riscv_pkg::XLEN-1:0] sq_early_effective_addr_2;
  wire [32:0] sq_early_effective_low =
      {1'b0, sq_early_addr_base_q[31:0]} + {1'b0, sq_early_addr_imm_q[31:0]};
  wire [32:0] sq_early_effective_low_2 =
      {1'b0, sq_early_addr_base_2_q[31:0]} + {1'b0, sq_early_addr_imm_2_q[31:0]};
  assign sq_early_effective_addr = sum_from_low(
      sq_early_addr_base_q, sq_early_addr_imm_q, sq_early_effective_low
  );
  assign sq_early_effective_addr_2 = sum_from_low(
      sq_early_addr_base_2_q, sq_early_addr_imm_2_q, sq_early_effective_low_2
  );
  wire [1:0] sq_early_effective_mmio = {
    sum_device_quadrant(sq_early_addr_base_2_q, sq_early_addr_imm_2_q, sq_early_effective_low_2),
    sum_device_quadrant(sq_early_addr_base_q, sq_early_addr_imm_q, sq_early_effective_low)
  };

  // Own-answer sums: the own channel's registered base plus the registered
  // immediate, with the device flag beside the adder, as for a fresh update.
  logic [1:0][riscv_pkg::XLEN-1:0] own_addresses;
  logic [1:0] own_is_mmio;
  wire [32:0] own_low = {1'b0, done_repair_base_1_q[31:0]} +
      {1'b0, sq_early_addr_own_imm_q[31:0]};
  wire [32:0] own_low_2 = {1'b0, done_repair_base_4_q[31:0]} +
      {1'b0, sq_early_addr_own_imm_2_q[31:0]};
  assign own_addresses[0] = sum_from_low(done_repair_base_1_q, sq_early_addr_own_imm_q, own_low);
  assign own_addresses[1] = sum_from_low(
      done_repair_base_4_q, sq_early_addr_own_imm_2_q, own_low_2
  );
  assign own_is_mmio[0] = sum_device_quadrant(
      done_repair_base_1_q, sq_early_addr_own_imm_q, own_low
  );
  assign own_is_mmio[1] = sum_device_quadrant(
      done_repair_base_4_q, sq_early_addr_own_imm_2_q, own_low_2
  );
`ifdef SQ_REPAIR_MMIO_LOCAL_PROOF
  always_comb begin
    p_own_mmio_exact : assert (own_is_mmio[0] == riscv_pkg::pma_device_quadrant(own_addresses[0]));
    p_own_mmio_2_exact :
    assert (own_is_mmio[1] == riscv_pkg::pma_device_quadrant(own_addresses[1]));
  end
`endif

  // Live repair sums: the matching lane's value plus the candidate's
  // immediate, selected before the add (lane 0 first) and registered in the
  // hold. With no match, lane 1's value is added; the sum is then unused.
  logic [1:0][riscv_pkg::XLEN-1:0] live_bases;
  logic [1:0][riscv_pkg::XLEN-1:0] live_addresses;
  assign live_bases[0] = sq_early_addr_repair_cond[0] ? i_cdb.value[riscv_pkg::XLEN-1:0] :
      i_cdb_2.value[riscv_pkg::XLEN-1:0];
  assign live_bases[1] = sq_early_addr_repair_cond_2[0] ? i_cdb.value[riscv_pkg::XLEN-1:0] :
      i_cdb_2.value[riscv_pkg::XLEN-1:0];
  wire [32:0] live_low = {1'b0, live_bases[0][31:0]} + {1'b0, sq_early_addr_repair_imm_q[31:0]};
  wire [32:0] live_low_2 = {1'b0, live_bases[1][31:0]} +
      {1'b0, sq_early_addr_repair_imm_2_q[31:0]};
  assign live_addresses[0] = sum_from_low(live_bases[0], sq_early_addr_repair_imm_q, live_low);
  assign live_addresses[1] = sum_from_low(live_bases[1], sq_early_addr_repair_imm_2_q, live_low_2);

  // Hold loads. The address and ROB tag load on every edge on which the hold
  // is free, and keep while it waits: the enable and select read registers
  // only. Other loads stay hidden because only repair_ready reads them.
  always_ff @(posedge i_clk) begin
    if (slot1_hold_free) begin
      sq_early_addr_repair_addr_hold_q <= slot1_own_blocked ? own_addresses[0] :
          live_addresses[0];
      sq_early_addr_hold_rob_tag_q <= slot1_own_blocked ? sq_early_addr_own_rob_tag_q :
          sq_early_addr_repair_rob_tag_q;
    end
    if (slot2_hold_free) begin
      sq_early_addr_repair_addr_hold_2_q <= slot2_own_blocked ? own_addresses[1] :
          live_addresses[1];
      sq_early_addr_hold_rob_tag_2_q <= slot2_own_blocked ? sq_early_addr_own_rob_tag_2_q :
          sq_early_addr_repair_rob_tag_2_q;
    end
  end

`ifndef SYNTHESIS
  // Reference registers load only on an accepted hold. The hold registers
  // must match them whenever repair_ready permits a read.
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
  logic [riscv_pkg::XLEN-1:0] f_ref_hold_q, f_ref_hold_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_ref_hold_tag_q, f_ref_hold_tag_2_q;
  always_ff @(posedge i_clk) begin
    if (i_rst_n && !i_flush_all && !i_flush_en) begin
      if (slot1_hold_take_own || slot1_hold_take_live) begin
        f_ref_hold_q <= slot1_hold_take_own ? own_addresses[0] : live_addresses[0];
        f_ref_hold_tag_q <= slot1_hold_take_own ? sq_early_addr_own_rob_tag_q :
            sq_early_addr_repair_rob_tag_q;
      end
      if (slot2_hold_take_own || slot2_hold_take_live) begin
        f_ref_hold_2_q <= slot2_hold_take_own ? own_addresses[1] : live_addresses[1];
        f_ref_hold_tag_2_q <= slot2_hold_take_own ? sq_early_addr_own_rob_tag_2_q :
            sq_early_addr_repair_rob_tag_2_q;
      end
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_q) begin
      p_repair_hold_load_exact :
      assert ({sq_early_addr_repair_addr_hold_q, sq_early_addr_hold_rob_tag_q} ==
              {f_ref_hold_q, f_ref_hold_tag_q});
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_2_q) begin
      p_repair_hold_load_2_exact :
      assert ({sq_early_addr_repair_addr_hold_2_q, sq_early_addr_hold_rob_tag_2_q} ==
              {f_ref_hold_2_q, f_ref_hold_tag_2_q});
    end
  end

  // The registered own-answer match equals the comparison of the registered
  // channel with the store that was a new candidate on the previous cycle.
  logic f_own_store_q, f_own_store_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_own_src1_tag_q, f_own_src1_tag_2_q;
  logic f_own_valid_q, f_own_valid_4_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_own_tag_q, f_own_tag_4_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) begin
      f_own_store_q   <= 1'b0;
      f_own_store_2_q <= 1'b0;
    end else begin
      f_own_store_q <= sq_early_addr_repair_valid_q && sq_early_addr_repair_new_q &&
          !sq_early_addr_repair_fire && !slot1_mem_rs_issue_kill;
      f_own_store_2_q <= sq_early_addr_repair_valid_2_q && sq_early_addr_repair_new_2_q &&
          !sq_early_addr_repair_fire_2 && !slot2_mem_rs_issue_kill;
    end
    f_own_src1_tag_q <= sq_early_addr_repair_src1_tag_q;
    f_own_src1_tag_2_q <= sq_early_addr_repair_src1_tag_2_q;
    f_own_valid_q <= i_done_repair_valid_1;
    f_own_valid_4_q <= i_done_repair_valid_4;
    f_own_tag_q <= i_bypass_tag_1;
    f_own_tag_4_q <= i_bypass_tag_4;
    if (reset_seen_q && i_rst_n) begin
      p_own_match_exact :
      assert (sq_early_addr_own_match_q ==
              (f_own_store_q && f_own_valid_q && (f_own_tag_q == f_own_src1_tag_q)));
      p_own_match_2_exact :
      assert (sq_early_addr_own_match_2_q ==
              (f_own_store_2_q && f_own_valid_4_q && (f_own_tag_4_q == f_own_src1_tag_2_q)));
    end
  end
`endif

  // Packet arbitration, by the priority stated in the header: fresh, then
  // hold, then the own-answer address.
  riscv_pkg::sq_addr_update_t sq_early_addr_update;
  always_comb begin
    sq_early_addr_update = '0;
    if (sq_early_addr_valid_q) begin
      sq_early_addr_update.valid   = 1'b1;
      sq_early_addr_update.rob_tag = sq_early_addr_rob_tag_q;
      sq_early_addr_update.address = sq_early_effective_addr;
      // MMIO is only the zero-extended 01 quadrant; upper DDR can share its low bits.
      sq_early_addr_update.is_mmio = riscv_pkg::pma_device_quadrant(sq_early_effective_addr);
    end else if (sq_early_addr_repair_ready_q) begin
      sq_early_addr_update.valid   = 1'b1;
      sq_early_addr_update.rob_tag = sq_early_addr_hold_rob_tag_q;
      sq_early_addr_update.address = sq_early_addr_repair_addr_hold_q;
      sq_early_addr_update.is_mmio =
          riscv_pkg::pma_device_quadrant(sq_early_addr_repair_addr_hold_q);
    end else if (sq_early_addr_own_match_q) begin
      sq_early_addr_update.valid   = 1'b1;
      sq_early_addr_update.rob_tag = sq_early_addr_own_rob_tag_q;
      sq_early_addr_update.address = own_addresses[0];
      sq_early_addr_update.is_mmio = riscv_pkg::pma_device_quadrant(own_addresses[0]);
    end
  end

  // Slot-2 packet: same arbitration.
  riscv_pkg::sq_addr_update_t sq_early_addr_update_2;
  always_comb begin
    sq_early_addr_update_2 = '0;
    if (sq_early_addr_valid_2_q) begin
      sq_early_addr_update_2.valid   = 1'b1;
      sq_early_addr_update_2.rob_tag = sq_early_addr_rob_tag_2_q;
      sq_early_addr_update_2.address = sq_early_effective_addr_2;
      sq_early_addr_update_2.is_mmio = riscv_pkg::pma_device_quadrant(sq_early_effective_addr_2);
    end else if (sq_early_addr_repair_ready_2_q) begin
      sq_early_addr_update_2.valid = 1'b1;
      sq_early_addr_update_2.rob_tag = sq_early_addr_hold_rob_tag_2_q;
      sq_early_addr_update_2.address = sq_early_addr_repair_addr_hold_2_q;
      sq_early_addr_update_2.is_mmio =
          riscv_pkg::pma_device_quadrant(sq_early_addr_repair_addr_hold_2_q);
    end else if (sq_early_addr_own_match_2_q) begin
      sq_early_addr_update_2.valid   = 1'b1;
      sq_early_addr_update_2.rob_tag = sq_early_addr_own_rob_tag_2_q;
      sq_early_addr_update_2.address = own_addresses[1];
      sq_early_addr_update_2.is_mmio = riscv_pkg::pma_device_quadrant(own_addresses[1]);
    end
  end

  // Output selection between the fresh sum, the registered hold, and the
  // own-answer sum, with registered take terms. Two explicit address copies
  // per slot serve the lower and upper halves of the store queue.
  wire [1:0] address_fresh = {sq_early_addr_valid_2_q, sq_early_addr_valid_q};
  wire [1:0] address_held = {sq_early_addr_repair_ready_2_q, sq_early_addr_repair_ready_q};
  wire [1:0] address_own = {sq_early_addr_own_match_2_q, sq_early_addr_own_match_q};
  wire [1:0] address_waiting = {sq_early_addr_repair_valid_2_q, sq_early_addr_repair_valid_q};
  wire [1:0][1:0] repair_conditions = {sq_early_addr_repair_cond_2, sq_early_addr_repair_cond};
  wire [1:0][riscv_pkg::XLEN-1:0] address_fresh_data = {
    sq_early_effective_addr_2, sq_early_effective_addr
  };
  wire [1:0][riscv_pkg::XLEN-1:0] address_held_data = {
    sq_early_addr_repair_addr_hold_2_q, sq_early_addr_repair_addr_hold_q
  };
  logic [1:0][riscv_pkg::XLEN-1:0] address_final;
  logic [1:0] mmio_final;
  for (genvar slot = 0; slot < 2; slot++) begin : gen_live_address_final
    wire held_mmio = riscv_pkg::pma_device_quadrant(address_held_data[slot]);
    assign address_final[slot] = address_fresh[slot] ? address_fresh_data[slot] :
        address_held[slot] ? address_held_data[slot] :
        address_own[slot] ? own_addresses[slot] : '0;
    assign mmio_final[slot] = address_fresh[slot] ? sq_early_effective_mmio[slot] :
        address_held[slot] ? held_mmio : address_own[slot] ? own_is_mmio[slot] : 1'b0;
    (* keep = "true", dont_touch = "true" *)logic [2:0] sq_take_lo;
    (* keep = "true", dont_touch = "true" *)logic [2:0] sq_take_hi;
    assign sq_take_lo[0] = address_fresh[slot] && !i_translation_active;
    assign sq_take_lo[1] = !address_fresh[slot] && address_held[slot] && !i_translation_active;
    assign sq_take_lo[2] = !address_fresh[slot] && !address_held[slot] && address_own[slot] &&
        !i_translation_active;
    assign sq_take_hi[0] = address_fresh[slot] && !i_translation_active;
    assign sq_take_hi[1] = !address_fresh[slot] && address_held[slot] && !i_translation_active;
    assign sq_take_hi[2] = !address_fresh[slot] && !address_held[slot] && address_own[slot] &&
        !i_translation_active;
    assign o_sq_early_sq_is_mmio[slot] =
        (sq_early_effective_mmio[slot] && sq_take_lo[0]) || (held_mmio && sq_take_lo[1]) ||
        (own_is_mmio[slot] && sq_take_lo[2]);
    assign o_sq_early_sq_address[slot] =
        (address_fresh_data[slot] & {riscv_pkg::XLEN{sq_take_lo[0]}}) |
        (address_held_data[slot] & {riscv_pkg::XLEN{sq_take_lo[1]}}) |
        (own_addresses[slot] & {riscv_pkg::XLEN{sq_take_lo[2]}});
    assign o_sq_early_sq_address_hi[slot] =
        (address_fresh_data[slot] & {riscv_pkg::XLEN{sq_take_hi[0]}}) |
        (address_held_data[slot] & {riscv_pkg::XLEN{sq_take_hi[1]}}) |
        (own_addresses[slot] & {riscv_pkg::XLEN{sq_take_hi[2]}});
`ifndef SYNTHESIS
`ifdef FORMAL
    always_comb begin
`else
    always @(posedge i_clk) begin
`endif
      if (reset_seen_q && !$isunknown(
              {i_translation_active, address_final[slot], mmio_final[slot]}
          )) begin
        p_sq_copy_exact :
        assert ({o_sq_early_sq_address[slot], o_sq_early_sq_address_hi[slot],
                 o_sq_early_sq_is_mmio[slot]} ==
            (i_translation_active ? '0 : {address_final[slot], address_final[slot],
                                          mmio_final[slot]}));
      end
    end
`endif
  end
`ifdef SQ_EARLY_SQ_COPY_PROOF
  // The store queue's copies, for any register state: each equals the packet's
  // field without translation and zero with it, and the store queue's packet as
  // tomasulo_wrapper forms it (copy OR the MMU's, masked by translation) equals
  // the translation select of the MMU's and the pipeline's packets.
  (* anyseq *) logic [1:0][riscv_pkg::XLEN-1:0] f_mmu_pa;
  (* anyseq *) logic [1:0] f_mmu_is_mmio;
  for (genvar slot = 0; slot < 2; slot++) begin : gen_sq_copy_proof
    wire riscv_pkg::sq_addr_update_t packet =
        slot == 0 ? o_sq_early_addr_update : o_sq_early_addr_update_2;
    always_comb begin
      assert ({o_sq_early_sq_address[slot], o_sq_early_sq_is_mmio[slot]} ==
          (i_translation_active ? '0 : {packet.address, packet.is_mmio}));
      assert (o_sq_early_sq_address_hi[slot] == (i_translation_active ? '0 : packet.address));
      assert ((o_sq_early_sq_address[slot] |
          (f_mmu_pa[slot] & {riscv_pkg::XLEN{i_translation_active}})) ==
          (i_translation_active ? f_mmu_pa[slot] : packet.address));
      assert ((o_sq_early_sq_address_hi[slot] |
          (f_mmu_pa[slot] & {riscv_pkg::XLEN{i_translation_active}})) ==
          (i_translation_active ? f_mmu_pa[slot] : packet.address));
      assert ((o_sq_early_sq_is_mmio[slot] | (f_mmu_is_mmio[slot] & i_translation_active)) ==
          (i_translation_active ? f_mmu_is_mmio[slot] : packet.is_mmio));
    end
  end
`endif
`ifdef SQ_EARLY_SQ_COPY_COVER
  logic f_reset_seen_q = 1'b0;
  logic f_translation_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) f_reset_seen_q <= 1'b1;
    f_translation_q <= i_translation_active;
  end
  for (genvar slot = 0; slot < 2; slot++) begin : gen_sq_copy_cover
    always @(posedge i_clk) begin
      if (f_reset_seen_q) begin
        cover (i_rst_n && address_fresh[slot] && !f_translation_q && i_translation_active);
        cover (i_rst_n && address_fresh[slot] && f_translation_q && !i_translation_active);
        cover (i_rst_n && address_waiting[slot] && (|repair_conditions[slot]) && i_flush_all);
        cover (i_rst_n && address_waiting[slot] && (|repair_conditions[slot]) && i_flush_en);
        cover (i_rst_n && address_held[slot] && (f_translation_q != i_translation_active));
        cover (i_rst_n && !address_fresh[slot] && !address_held[slot] && address_own[slot] &&
               (f_translation_q != i_translation_active));
        cover (i_rst_n && mmio_final[slot] && !i_translation_active);
        cover (!i_rst_n && (f_translation_q != i_translation_active));
      end
    end
  end
`endif
  // The packets take the registered tags; the arbitration above checks them.
  always_comb begin
    o_sq_early_addr_update = sq_early_addr_update;
    o_sq_early_addr_update.rob_tag = sq_early_addr_packet_rob_tag_q;
    o_sq_early_addr_update.address = address_final[0];
    o_sq_early_addr_update.is_mmio = mmio_final[0];
    o_sq_early_addr_update_2 = sq_early_addr_update_2;
    o_sq_early_addr_update_2.rob_tag = sq_early_addr_packet_rob_tag_2_q;
    o_sq_early_addr_update_2.address = address_final[1];
    o_sq_early_addr_update_2.is_mmio = mmio_final[1];
  end
`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (reset_seen_q && i_rst_n && sq_early_addr_update.valid) begin
      p_packet_tag_exact : assert (sq_early_addr_packet_rob_tag_q == sq_early_addr_update.rob_tag);
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_update_2.valid) begin
      p_packet_tag_2_exact :
      assert (sq_early_addr_packet_rob_tag_2_q == sq_early_addr_update_2.rob_tag);
    end
  end
`endif
`ifdef SQ_LIVE_LAST_LOCAL_PROOF
  always_comb begin
    p_slot1_mmio_exact : assert (mmio_final[0] == sq_early_addr_update.is_mmio);
    p_slot2_mmio_exact : assert (mmio_final[1] == sq_early_addr_update_2.is_mmio);
    p_slot1_address_exact : assert (address_final[0] == sq_early_addr_update.address);
    p_slot2_address_exact : assert (address_final[1] == sq_early_addr_update_2.address);
  end
`endif
  assign o_sq_early_addr_capture_valid = sq_early_addr_valid_q || sq_early_addr_repair_ready_q ||
      sq_early_addr_own_match_q;
  assign o_sq_early_addr_capture_valid_2 = sq_early_addr_valid_2_q ||
      sq_early_addr_repair_ready_2_q || sq_early_addr_own_match_2_q;

`ifndef SYNTHESIS
  // Check each live sum against a serial lane-priority reference for known
  // inputs: lane 0, then lane 1, plus the candidate's immediate.
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_base_reference;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_base_2_reference;
  always_comb begin
    if (sq_early_addr_repair_cond[0])
      sq_early_addr_repair_base_reference = i_cdb.value[riscv_pkg::XLEN-1:0];
    else sq_early_addr_repair_base_reference = i_cdb_2.value[riscv_pkg::XLEN-1:0];
    if (sq_early_addr_repair_cond_2[0])
      sq_early_addr_repair_base_2_reference = i_cdb.value[riscv_pkg::XLEN-1:0];
    else sq_early_addr_repair_base_2_reference = i_cdb_2.value[riscv_pkg::XLEN-1:0];

`ifndef FORMAL
  end
  // The hold checks capture these shared references on the same edge.
  always @(posedge i_clk) begin
`endif
    if (!$isunknown(sq_early_addr_repair_cond) && sq_early_addr_repair_fire) begin
      p_repair_priority_exact :
      assert (live_addresses[0] ===
              riscv_pkg::XLEN'(sq_early_addr_repair_base_reference + sq_early_addr_repair_imm_q));
    end
    if (!$isunknown(sq_early_addr_repair_cond_2) && sq_early_addr_repair_fire_2) begin
      p_repair_priority_2_exact :
      assert (live_addresses[1] === riscv_pkg::XLEN'(sq_early_addr_repair_base_2_reference +
                                                      sq_early_addr_repair_imm_2_q));
    end
  end

  // A held address is the reference sum captured on the accepting edge: an
  // own-answer channel base or a live lane's value plus the store's
  // immediate.
  logic [riscv_pkg::XLEN-1:0] f_hold_sum, f_hold_sum_2;
  always @(posedge i_clk) begin
    if (i_rst_n && (slot1_hold_take_own || slot1_hold_take_live))
      f_hold_sum <= slot1_hold_take_own ?
          riscv_pkg::XLEN'(done_repair_base_1_q + sq_early_addr_own_imm_q) :
          riscv_pkg::XLEN'(sq_early_addr_repair_base_reference + sq_early_addr_repair_imm_q);
    if (i_rst_n && (slot2_hold_take_own || slot2_hold_take_live))
      f_hold_sum_2 <= slot2_hold_take_own ?
          riscv_pkg::XLEN'(done_repair_base_4_q + sq_early_addr_own_imm_2_q) :
          riscv_pkg::XLEN'(sq_early_addr_repair_base_2_reference + sq_early_addr_repair_imm_2_q);
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_q) begin
      p_repair_hold_exact : assert (sq_early_addr_repair_addr_hold_q == f_hold_sum);
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_2_q) begin
      p_repair_hold_2_exact : assert (sq_early_addr_repair_addr_hold_2_q == f_hold_sum_2);
    end
  end
`endif

endmodule
