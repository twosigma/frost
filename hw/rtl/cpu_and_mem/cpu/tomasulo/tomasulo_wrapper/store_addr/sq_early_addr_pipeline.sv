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
// Each slot retains one unready-base store for repair. Captured done-repair
// channels cover bases already done at dispatch; live CDB lanes cover later
// completions. A match selects the winning base, adds the immediate with one
// adder per slot, and latches the repaired address into the hold register,
// sending it to the SQ on the next free-port cycle.
//
// A newer unready store replaces the slot's candidate, even on a cycle when
// the candidate matches; the old store gets its address at MEM_RS issue,
// unless it was the candidate for one cycle only. Such a displaced store's own
// done-repair answer has not arrived yet, and when its base was done at
// dispatch, that answer gives its address through the slot's displaced hold
// register. Issue cancels a matching candidate or hold before its ROB tag can
// be reused: the store cannot commit until issue supplies its data. Any flush
// clears them all.
// =============================================================================
module sq_early_addr_pipeline (
    input logic i_clk,
    input logic i_rst_n,

    // Flush controls
    input logic i_flush_all,
    input logic i_flush_en,

    // Live CDB lanes (the wrapper's registered copies). A candidate's base
    // can complete any number of cycles after dispatch, but the done-repair
    // channels below answer only the just-dispatched bundle's queries.
    input riscv_pkg::cdb_broadcast_t i_cdb,
    input riscv_pkg::cdb_broadcast_t i_cdb_2,

    // MEM_RS issue of an SQ-bound op: cancels the candidate with that ROB tag,
    // since the issue delivers the store's address to the SQ (i_addr_update).
    input logic i_mem_rs_issue_valid,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_mem_rs_issue_rob_tag,

    // Done-repair channels (1-3: slot-1 sources, 4-6: slot-2 sources): valid,
    // queried tag, and value
    input logic i_done_repair_valid_1,
    input logic i_done_repair_valid_2,
    input logic i_done_repair_valid_3,
    input logic i_done_repair_valid_4,
    input logic i_done_repair_valid_5,
    input logic i_done_repair_valid_6,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_1,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_2,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_3,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_4,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_5,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_bypass_tag_6,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_1,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_2,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_3,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_4,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_5,
    input logic [riscv_pkg::FLEN-1:0] i_bypass_value_6,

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
    // Payload-only enables. A waiting repair candidate may refresh its
    // still-hidden SQ address before its source matches; packet.valid alone
    // sets sq_addr_valid.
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
  // Input aliases with the wrapper's signal names (i_clk, i_rst_n, i_flush_*,
  // and i_bypass_tag_* already match).
  // ---------------------------------------------------------------------------
  wire done_repair_valid_1 = i_done_repair_valid_1;
  wire done_repair_valid_2 = i_done_repair_valid_2;
  wire done_repair_valid_3 = i_done_repair_valid_3;
  wire done_repair_valid_4 = i_done_repair_valid_4;
  wire done_repair_valid_5 = i_done_repair_valid_5;
  wire done_repair_valid_6 = i_done_repair_valid_6;
  wire [riscv_pkg::FLEN-1:0] bypass_value_1 = i_bypass_value_1;
  wire [riscv_pkg::FLEN-1:0] bypass_value_2 = i_bypass_value_2;
  wire [riscv_pkg::FLEN-1:0] bypass_value_3 = i_bypass_value_3;
  wire [riscv_pkg::FLEN-1:0] bypass_value_4 = i_bypass_value_4;
  wire [riscv_pkg::FLEN-1:0] bypass_value_5 = i_bypass_value_5;
  wire [riscv_pkg::FLEN-1:0] bypass_value_6 = i_bypass_value_6;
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
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_src1_tag_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_imm_q;

  // Slot-2 mirror
  logic sq_early_addr_valid_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_rob_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_base_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_imm_2_q;
  logic sq_early_addr_repair_valid_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_rob_tag_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_repair_src1_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_imm_2_q;

  // -------------------------------------------------------------------------
  // Capture done-repair channels for timing. An already-done base repairs at
  // dispatch+2; live CDB snooping covers completions during or after that gap.
  // Capture tags with valid bits to keep each value paired with its query. A
  // stale tag cannot alias a new candidate because ROB tags cannot be reused
  // within two cycles. Any flush clears both captured valids and candidates.
  // -------------------------------------------------------------------------
  logic done_repair_valid_1_q, done_repair_valid_2_q, done_repair_valid_3_q;
  logic done_repair_valid_4_q, done_repair_valid_5_q, done_repair_valid_6_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] done_repair_tag_1_q, done_repair_tag_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] done_repair_tag_3_q, done_repair_tag_4_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] done_repair_tag_5_q, done_repair_tag_6_q;
  logic [riscv_pkg::XLEN-1:0] done_repair_base_1_q, done_repair_base_2_q, done_repair_base_3_q;
  logic [riscv_pkg::XLEN-1:0] done_repair_base_4_q, done_repair_base_5_q, done_repair_base_6_q;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) begin
      done_repair_valid_1_q <= 1'b0;
      done_repair_valid_2_q <= 1'b0;
      done_repair_valid_3_q <= 1'b0;
      done_repair_valid_4_q <= 1'b0;
      done_repair_valid_5_q <= 1'b0;
      done_repair_valid_6_q <= 1'b0;
    end else begin
      done_repair_valid_1_q <= done_repair_valid_1;
      done_repair_valid_2_q <= done_repair_valid_2;
      done_repair_valid_3_q <= done_repair_valid_3;
      done_repair_valid_4_q <= done_repair_valid_4;
      done_repair_valid_5_q <= done_repair_valid_5;
      done_repair_valid_6_q <= done_repair_valid_6;
    end
    done_repair_tag_1_q  <= i_bypass_tag_1;
    done_repair_tag_2_q  <= i_bypass_tag_2;
    done_repair_tag_3_q  <= i_bypass_tag_3;
    done_repair_tag_4_q  <= i_bypass_tag_4;
    done_repair_tag_5_q  <= i_bypass_tag_5;
    done_repair_tag_6_q  <= i_bypass_tag_6;
    done_repair_base_1_q <= bypass_value_1[riscv_pkg::XLEN-1:0];
    done_repair_base_2_q <= bypass_value_2[riscv_pkg::XLEN-1:0];
    done_repair_base_3_q <= bypass_value_3[riscv_pkg::XLEN-1:0];
    done_repair_base_4_q <= bypass_value_4[riscv_pkg::XLEN-1:0];
    done_repair_base_5_q <= bypass_value_5[riscv_pkg::XLEN-1:0];
    done_repair_base_6_q <= bypass_value_6[riscv_pkg::XLEN-1:0];
  end

  // Repaired addresses, selected by the match trees (see the adders below).
  logic [riscv_pkg::XLEN-1:0] sq_early_repair_effective_addr;
  logic [riscv_pkg::XLEN-1:0] sq_early_repair_effective_addr_2;
  logic sq_early_addr_repair_match;
  logic sq_early_addr_repair_fire;
  // Preserve per-channel tag matches for timing.
  (* keep = "true" *) logic [7:0] sq_early_addr_repair_cond;
  logic [3:0] sq_early_addr_repair_pair_match;
  logic [1:0] sq_early_addr_repair_half_match;
  always_comb begin
    // The left child wins each tree level: channels 1-6, then i_cdb, then
    // i_cdb_2. A candidate may legally match the preceding dispatch bundle
    // when both use the same source tag. The same tree selects the address.
    sq_early_addr_repair_cond[0] = done_repair_valid_1_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_1_q);
    sq_early_addr_repair_cond[1] = done_repair_valid_2_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_2_q);
    sq_early_addr_repair_cond[2] = done_repair_valid_3_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_3_q);
    sq_early_addr_repair_cond[3] = done_repair_valid_4_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_4_q);
    sq_early_addr_repair_cond[4] = done_repair_valid_5_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_5_q);
    sq_early_addr_repair_cond[5] = done_repair_valid_6_q &&
        (sq_early_addr_repair_src1_tag_q == done_repair_tag_6_q);
    sq_early_addr_repair_cond[6] = i_cdb.valid && (sq_early_addr_repair_src1_tag_q == i_cdb.tag);
    sq_early_addr_repair_cond[7] = i_cdb_2.valid &&
        (sq_early_addr_repair_src1_tag_q == i_cdb_2.tag);

    sq_early_addr_repair_pair_match[0] = |sq_early_addr_repair_cond[1:0];
    sq_early_addr_repair_pair_match[1] = |sq_early_addr_repair_cond[3:2];
    sq_early_addr_repair_pair_match[2] = |sq_early_addr_repair_cond[5:4];
    sq_early_addr_repair_pair_match[3] = |sq_early_addr_repair_cond[7:6];
    sq_early_addr_repair_half_match[0] = |sq_early_addr_repair_pair_match[1:0];
    sq_early_addr_repair_half_match[1] = |sq_early_addr_repair_pair_match[3:2];
    sq_early_addr_repair_match = |sq_early_addr_repair_half_match;
  end

  assign sq_early_addr_repair_fire = sq_early_addr_repair_valid_q &&
                                     sq_early_addr_repair_match &&
                                     !i_flush_all && !i_flush_en;

  // Both slots may match one broadcast when stores share a source tag. Each
  // adds its own immediate to that base.
  logic sq_early_addr_repair_match_2;
  logic sq_early_addr_repair_fire_2;
  (* keep = "true" *) logic [7:0] sq_early_addr_repair_cond_2;
  logic [3:0] sq_early_addr_repair_pair_match_2;
  logic [1:0] sq_early_addr_repair_half_match_2;
  always_comb begin
    sq_early_addr_repair_cond_2[0] = done_repair_valid_1_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_1_q);
    sq_early_addr_repair_cond_2[1] = done_repair_valid_2_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_2_q);
    sq_early_addr_repair_cond_2[2] = done_repair_valid_3_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_3_q);
    sq_early_addr_repair_cond_2[3] = done_repair_valid_4_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_4_q);
    sq_early_addr_repair_cond_2[4] = done_repair_valid_5_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_5_q);
    sq_early_addr_repair_cond_2[5] = done_repair_valid_6_q &&
        (sq_early_addr_repair_src1_tag_2_q == done_repair_tag_6_q);
    sq_early_addr_repair_cond_2[6] = i_cdb.valid &&
        (sq_early_addr_repair_src1_tag_2_q == i_cdb.tag);
    sq_early_addr_repair_cond_2[7] = i_cdb_2.valid &&
        (sq_early_addr_repair_src1_tag_2_q == i_cdb_2.tag);

    sq_early_addr_repair_pair_match_2[0] = |sq_early_addr_repair_cond_2[1:0];
    sq_early_addr_repair_pair_match_2[1] = |sq_early_addr_repair_cond_2[3:2];
    sq_early_addr_repair_pair_match_2[2] = |sq_early_addr_repair_cond_2[5:4];
    sq_early_addr_repair_pair_match_2[3] = |sq_early_addr_repair_cond_2[7:6];
    sq_early_addr_repair_half_match_2[0] = |sq_early_addr_repair_pair_match_2[1:0];
    sq_early_addr_repair_half_match_2[1] = |sq_early_addr_repair_pair_match_2[3:2];
    sq_early_addr_repair_match_2 = |sq_early_addr_repair_half_match_2;
  end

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

  // Repair hold state. Every matched candidate latches its repaired address
  // into these registers and sends it on the next cycle when the slot's SQ
  // update port is not taken by a fresh (ready-base) update. Keeping repair
  // registered removes the eight-source repair mux and adder tree from the
  // store-queue address path. The candidate's immediate cannot change while it
  // is held: only a newer unready store writes it, and that store evicts the
  // held candidate on the same edge.
  //
  // Hold addresses are read only while repair_ready is set. Load on every edge
  // while it is clear, including the edge that sets it, then hold while set.
  // Other writes remain hidden. This makes the payload enable depend only on
  // registered repair_ready.
  logic sq_early_addr_repair_ready_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_addr_hold_q;
  logic sq_early_addr_repair_ready_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_addr_hold_2_q;

  // Displaced repair. A store that is the candidate for one cycle and is then
  // replaced has not seen its own done-repair answer: the answer to the
  // query dispatch registers for its base arrives one cycle later on the
  // slot's first channel (1 for slot 1, 4 for slot 2). The displaced register
  // keeps the store for that cycle. When the answer reports the base done
  // and carries the store's source tag, one adder per slot adds the
  // immediate, and the address, device flag and ROB tag latch into the
  // displaced hold register. It sends them on a cycle when neither a fresh
  // update nor the repair hold takes the slot's SQ port. Like the hold
  // registers above, it loads on every edge on which it is free and is read
  // only while displaced_ready is set.
  logic sq_early_addr_repair_new_q, sq_early_addr_repair_new_2_q;
  logic sq_early_addr_displaced_valid_q, sq_early_addr_displaced_valid_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_rob_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_rob_tag_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_src1_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_src1_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_displaced_imm_q, sq_early_addr_displaced_imm_2_q;
  logic sq_early_addr_displaced_ready_q, sq_early_addr_displaced_ready_2_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_hold_tag_q;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] sq_early_addr_displaced_hold_tag_2_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_displaced_addr_hold_q;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_displaced_addr_hold_2_q;
  logic sq_early_addr_displaced_mmio_hold_q, sq_early_addr_displaced_mmio_hold_2_q;

  logic slot1_new_ready_store, slot1_new_unready_store;
  logic slot2_new_ready_store, slot2_new_unready_store;
  assign slot1_new_ready_store   = sq_alloc_req.valid && !o_sq_full && mem_rs_dispatch.src1_ready;
  assign slot1_new_unready_store = sq_alloc_req.valid && !o_sq_full && !mem_rs_dispatch.src1_ready;
  assign slot2_new_ready_store   = slot2_sq_alloc_accepted && mem_rs_dispatch_2.src1_ready;
  assign slot2_new_unready_store = slot2_sq_alloc_accepted && !mem_rs_dispatch_2.src1_ready;

  // A fresh update takes the slot's SQ port in its single emission cycle.
  logic slot1_port_taken_by_fresh, slot2_port_taken_by_fresh;
  assign slot1_port_taken_by_fresh = sq_early_addr_valid_q;
  assign slot2_port_taken_by_fresh = sq_early_addr_valid_2_q;

  logic slot1_mem_rs_issue_kill, slot2_mem_rs_issue_kill;
  assign slot1_mem_rs_issue_kill = i_mem_rs_issue_valid &&
                                   (i_mem_rs_issue_rob_tag == sq_early_addr_repair_rob_tag_q);
  assign slot2_mem_rs_issue_kill = i_mem_rs_issue_valid &&
                                   (i_mem_rs_issue_rob_tag == sq_early_addr_repair_rob_tag_2_q);

  // A candidate loaded on the previous edge is displaced when a newer unready
  // store replaces it, unless MEM_RS issues it on this edge.
  logic slot1_displace, slot2_displace;
  assign slot1_displace = slot1_new_unready_store && sq_early_addr_repair_valid_q &&
                          sq_early_addr_repair_new_q && !slot1_mem_rs_issue_kill;
  assign slot2_displace = slot2_new_unready_store && sq_early_addr_repair_valid_2_q &&
                          sq_early_addr_repair_new_2_q && !slot2_mem_rs_issue_kill;

  // The displaced store's answer matches when the base is done and the
  // channel carries the store's source tag. MEM_RS issue of the store on the
  // same edge wins, as it does for a candidate.
  logic slot1_displaced_issue_kill, slot2_displaced_issue_kill;
  logic slot1_displaced_match, slot2_displaced_match;
  assign slot1_displaced_issue_kill = i_mem_rs_issue_valid &&
      (i_mem_rs_issue_rob_tag == sq_early_addr_displaced_rob_tag_q);
  assign slot2_displaced_issue_kill = i_mem_rs_issue_valid &&
      (i_mem_rs_issue_rob_tag == sq_early_addr_displaced_rob_tag_2_q);
  assign slot1_displaced_match = sq_early_addr_displaced_valid_q && done_repair_valid_1_q &&
      (done_repair_tag_1_q == sq_early_addr_displaced_src1_tag_q) &&
      !slot1_displaced_issue_kill && !i_flush_all && !i_flush_en;
  assign slot2_displaced_match = sq_early_addr_displaced_valid_2_q && done_repair_valid_4_q &&
      (done_repair_tag_4_q == sq_early_addr_displaced_src1_tag_2_q) &&
      !slot2_displaced_issue_kill && !i_flush_all && !i_flush_en;

  // The displaced hold emits when the port carries neither a fresh update nor
  // the repair hold, and is free when it is empty or emits this cycle. MEM_RS
  // issue of its store cancels it.
  logic slot1_displaced_emit, slot2_displaced_emit;
  logic slot1_displaced_free, slot2_displaced_free;
  logic slot1_displaced_accept, slot2_displaced_accept;
  logic slot1_displaced_hold_kill, slot2_displaced_hold_kill;
  assign slot1_displaced_emit = sq_early_addr_displaced_ready_q && !slot1_port_taken_by_fresh &&
                                !sq_early_addr_repair_ready_q;
  assign slot2_displaced_emit = sq_early_addr_displaced_ready_2_q &&
                                !slot2_port_taken_by_fresh && !sq_early_addr_repair_ready_2_q;
  assign slot1_displaced_free = !sq_early_addr_displaced_ready_q || slot1_displaced_emit;
  assign slot2_displaced_free = !sq_early_addr_displaced_ready_2_q || slot2_displaced_emit;
  assign slot1_displaced_accept = slot1_displaced_match && slot1_displaced_free;
  assign slot2_displaced_accept = slot2_displaced_match && slot2_displaced_free;
  assign slot1_displaced_hold_kill = i_mem_rs_issue_valid &&
      (i_mem_rs_issue_rob_tag == sq_early_addr_displaced_hold_tag_q);
  assign slot2_displaced_hold_kill = i_mem_rs_issue_valid &&
      (i_mem_rs_issue_rob_tag == sq_early_addr_displaced_hold_tag_2_q);

  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush_all || i_flush_en) begin
      sq_early_addr_valid_q <= 1'b0;
      sq_early_addr_repair_valid_q <= 1'b0;
      sq_early_addr_repair_ready_q <= 1'b0;
      sq_early_addr_repair_new_q <= 1'b0;
      sq_early_addr_displaced_valid_q <= 1'b0;
      sq_early_addr_displaced_ready_q <= 1'b0;
      sq_early_addr_valid_2_q <= 1'b0;
      sq_early_addr_repair_valid_2_q <= 1'b0;
      sq_early_addr_repair_ready_2_q <= 1'b0;
      sq_early_addr_repair_new_2_q <= 1'b0;
      sq_early_addr_displaced_valid_2_q <= 1'b0;
      sq_early_addr_displaced_ready_2_q <= 1'b0;
    end else begin
      sq_early_addr_repair_new_q <= slot1_new_unready_store;
      sq_early_addr_displaced_valid_q <= slot1_displace;
      sq_early_addr_displaced_ready_q <= slot1_displaced_accept ||
          (!slot1_displaced_free && !slot1_displaced_hold_kill);
      sq_early_addr_repair_new_2_q <= slot2_new_unready_store;
      sq_early_addr_displaced_valid_2_q <= slot2_displace;
      sq_early_addr_displaced_ready_2_q <= slot2_displaced_accept ||
          (!slot2_displaced_free && !slot2_displaced_hold_kill);

      sq_early_addr_valid_q <= slot1_new_ready_store;
      sq_early_addr_rob_tag_q <= mem_rs_dispatch.rob_tag;
      sq_early_addr_base_q <= mem_rs_dispatch.src1_value[riscv_pkg::XLEN-1:0];
      sq_early_addr_imm_q <= mem_rs_dispatch.imm;

      // A newer unready store replaces the candidate, which either emits this
      // cycle or falls back to MEM_RS. MEM_RS issue must beat a simultaneous
      // match because it already delivers the address.
      if (slot1_new_unready_store) begin
        sq_early_addr_repair_valid_q <= 1'b1;
        sq_early_addr_repair_ready_q <= 1'b0;
        sq_early_addr_repair_rob_tag_q <= mem_rs_dispatch.rob_tag;
        sq_early_addr_repair_src1_tag_q <= mem_rs_dispatch.src1_tag;
        sq_early_addr_repair_imm_q <= mem_rs_dispatch.imm;
      end else if (slot1_mem_rs_issue_kill) begin
        sq_early_addr_repair_valid_q <= 1'b0;
        sq_early_addr_repair_ready_q <= 1'b0;
      end else begin
        if (sq_early_addr_repair_fire) begin
          sq_early_addr_repair_valid_q <= 1'b0;
          sq_early_addr_repair_ready_q <= 1'b1;
        end else if (sq_early_addr_repair_ready_q && !slot1_port_taken_by_fresh) begin
          sq_early_addr_repair_ready_q <= 1'b0;
        end
      end

      // Slot-2: same structure.
      sq_early_addr_valid_2_q <= slot2_new_ready_store;
      sq_early_addr_rob_tag_2_q <= mem_rs_dispatch_2.rob_tag;
      sq_early_addr_base_2_q <= mem_rs_dispatch_2.src1_value[riscv_pkg::XLEN-1:0];
      sq_early_addr_imm_2_q <= mem_rs_dispatch_2.imm;

      if (slot2_new_unready_store) begin
        sq_early_addr_repair_valid_2_q <= 1'b1;
        sq_early_addr_repair_ready_2_q <= 1'b0;
        sq_early_addr_repair_rob_tag_2_q <= mem_rs_dispatch_2.rob_tag;
        sq_early_addr_repair_src1_tag_2_q <= mem_rs_dispatch_2.src1_tag;
        sq_early_addr_repair_imm_2_q <= mem_rs_dispatch_2.imm;
      end else if (slot2_mem_rs_issue_kill) begin
        sq_early_addr_repair_valid_2_q <= 1'b0;
        sq_early_addr_repair_ready_2_q <= 1'b0;
      end else begin
        if (sq_early_addr_repair_fire_2) begin
          sq_early_addr_repair_valid_2_q <= 1'b0;
          sq_early_addr_repair_ready_2_q <= 1'b1;
        end else if (sq_early_addr_repair_ready_2_q && !slot2_port_taken_by_fresh) begin
          sq_early_addr_repair_ready_2_q <= 1'b0;
        end
      end
    end
  end

  // Address hold loads (see the repair hold state note above).
  always_ff @(posedge i_clk) begin
    if (!sq_early_addr_repair_ready_q)
      sq_early_addr_repair_addr_hold_q <= sq_early_repair_effective_addr;
    if (!sq_early_addr_repair_ready_2_q)
      sq_early_addr_repair_addr_hold_2_q <= sq_early_repair_effective_addr_2;
  end

`ifndef SYNTHESIS
  // Reference registers load only on an accepted repair. The hold registers
  // must match them whenever repair_ready permits a read.
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
  logic [riscv_pkg::XLEN-1:0] f_ref_hold_q, f_ref_hold_2_q;
  always_ff @(posedge i_clk) begin
    if (i_rst_n && !i_flush_all && !i_flush_en) begin
      if (!slot1_new_unready_store && !slot1_mem_rs_issue_kill && sq_early_addr_repair_fire)
        f_ref_hold_q <= sq_early_repair_effective_addr;
      if (!slot2_new_unready_store && !slot2_mem_rs_issue_kill && sq_early_addr_repair_fire_2)
        f_ref_hold_2_q <= sq_early_repair_effective_addr_2;
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_q) begin
      p_repair_hold_load_exact : assert (sq_early_addr_repair_addr_hold_q == f_ref_hold_q);
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_2_q) begin
      p_repair_hold_load_2_exact : assert (sq_early_addr_repair_addr_hold_2_q == f_ref_hold_2_q);
    end
  end
`endif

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

  // A held candidate drains its latched address.
  logic [riscv_pkg::XLEN-1:0] sq_early_hold_effective_addr;
  logic [riscv_pkg::XLEN-1:0] sq_early_hold_effective_addr_2;
  assign sq_early_hold_effective_addr   = sq_early_addr_repair_addr_hold_q;
  assign sq_early_hold_effective_addr_2 = sq_early_addr_repair_addr_hold_2_q;

  // Displaced repair registers (see the displaced repair note above). The
  // displaced register copies the candidate on every edge; its valid bit
  // names the edges that displace it.
  wire [32:0] sq_early_displaced_low =
      {1'b0, done_repair_base_1_q[31:0]} + {1'b0, sq_early_addr_displaced_imm_q[31:0]};
  wire [32:0] sq_early_displaced_low_2 =
      {1'b0, done_repair_base_4_q[31:0]} + {1'b0, sq_early_addr_displaced_imm_2_q[31:0]};
  always_ff @(posedge i_clk) begin
    sq_early_addr_displaced_rob_tag_q <= sq_early_addr_repair_rob_tag_q;
    sq_early_addr_displaced_src1_tag_q <= sq_early_addr_repair_src1_tag_q;
    sq_early_addr_displaced_imm_q <= sq_early_addr_repair_imm_q;
    sq_early_addr_displaced_rob_tag_2_q <= sq_early_addr_repair_rob_tag_2_q;
    sq_early_addr_displaced_src1_tag_2_q <= sq_early_addr_repair_src1_tag_2_q;
    sq_early_addr_displaced_imm_2_q <= sq_early_addr_repair_imm_2_q;
    if (slot1_displaced_free) begin
      sq_early_addr_displaced_hold_tag_q <= sq_early_addr_displaced_rob_tag_q;
      sq_early_addr_displaced_addr_hold_q <= sum_from_low(
          done_repair_base_1_q, sq_early_addr_displaced_imm_q, sq_early_displaced_low
      );
      sq_early_addr_displaced_mmio_hold_q <= sum_device_quadrant(
          done_repair_base_1_q, sq_early_addr_displaced_imm_q, sq_early_displaced_low
      );
    end
    if (slot2_displaced_free) begin
      sq_early_addr_displaced_hold_tag_2_q <= sq_early_addr_displaced_rob_tag_2_q;
      sq_early_addr_displaced_addr_hold_2_q <= sum_from_low(
          done_repair_base_4_q, sq_early_addr_displaced_imm_2_q, sq_early_displaced_low_2
      );
      sq_early_addr_displaced_mmio_hold_2_q <= sum_device_quadrant(
          done_repair_base_4_q, sq_early_addr_displaced_imm_2_q, sq_early_displaced_low_2
      );
    end
  end

  // Select the matching repair base first, then add the immediate once per
  // slot and latch into the hold register. With no match, use zero as the
  // base, giving the immediate.
  logic [7:0][riscv_pkg::XLEN-1:0] repair_bases;
  logic [1:0][riscv_pkg::XLEN-1:0] repair_immediates;
  logic [1:0][7:0] repair_conditions;
  logic [1:0][3:0] repair_pair_matches;
  logic [1:0][1:0] repair_half_matches;
  logic [1:0][3:0][riscv_pkg::XLEN-1:0] repair_pair_bases;
  logic [1:0][1:0][riscv_pkg::XLEN-1:0] repair_half_bases;
  logic [1:0][riscv_pkg::XLEN-1:0] repair_selected_bases;
  logic [1:0][riscv_pkg::XLEN-1:0] repair_addresses;
  logic [1:0] repair_is_mmio;
  assign repair_bases = {
    i_cdb_2.value[riscv_pkg::XLEN-1:0],
    i_cdb.value[riscv_pkg::XLEN-1:0],
    done_repair_base_6_q,
    done_repair_base_5_q,
    done_repair_base_4_q,
    done_repair_base_3_q,
    done_repair_base_2_q,
    done_repair_base_1_q
  };
  assign repair_immediates = {sq_early_addr_repair_imm_2_q, sq_early_addr_repair_imm_q};
  assign repair_conditions = {sq_early_addr_repair_cond_2, sq_early_addr_repair_cond};
  assign repair_pair_matches = {sq_early_addr_repair_pair_match_2, sq_early_addr_repair_pair_match};
  assign repair_half_matches = {sq_early_addr_repair_half_match_2, sq_early_addr_repair_half_match};
  for (genvar slot = 0; slot < 2; slot++) begin : gen_repair
    for (genvar pair = 0; pair < 3; pair++) begin : gen_pair
      assign repair_pair_bases[slot][pair] = repair_conditions[slot][2*pair] ?
          repair_bases[2*pair] : repair_bases[2*pair+1];
    end
    assign repair_pair_bases[slot][3] = repair_conditions[slot][6] ? repair_bases[6] :
        repair_conditions[slot][7] ? repair_bases[7] : '0;
    assign repair_half_bases[slot][0] = repair_pair_matches[slot][0] ?
        repair_pair_bases[slot][0] : repair_pair_bases[slot][1];
    assign repair_half_bases[slot][1] = repair_pair_matches[slot][2] ?
        repair_pair_bases[slot][2] : repair_pair_bases[slot][3];
    assign repair_selected_bases[slot] = repair_half_matches[slot][0] ?
        repair_half_bases[slot][0] : repair_half_bases[slot][1];
    wire [32:0] low = {1'b0, repair_selected_bases[slot][31:0]} +
        {1'b0, repair_immediates[slot][31:0]};
    assign repair_addresses[slot] = sum_from_low(
        repair_selected_bases[slot], repair_immediates[slot], low
    );
    assign repair_is_mmio[slot] = sum_device_quadrant(
        repair_selected_bases[slot], repair_immediates[slot], low
    );
  end
  assign sq_early_repair_effective_addr   = repair_addresses[0];
  assign sq_early_repair_effective_addr_2 = repair_addresses[1];
`ifdef SQ_REPAIR_MMIO_LOCAL_PROOF
  always_comb begin
    p_repair_mmio_exact :
    assert (repair_is_mmio[0] == riscv_pkg::pma_device_quadrant(sq_early_repair_effective_addr));
    p_repair_mmio_2_exact :
    assert (repair_is_mmio[1] == riscv_pkg::pma_device_quadrant(sq_early_repair_effective_addr_2));
  end
`endif

  // Port arbitration. A fresh (ready-base) update lives for one cycle only,
  // so it always wins. A repaired candidate always latches into its hold
  // register first and emits on the next cycle the port is free.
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
      sq_early_addr_update.rob_tag = sq_early_addr_repair_rob_tag_q;
      sq_early_addr_update.address = sq_early_hold_effective_addr;
      sq_early_addr_update.is_mmio = riscv_pkg::pma_device_quadrant(sq_early_hold_effective_addr);
    end else if (sq_early_addr_displaced_ready_q) begin
      sq_early_addr_update.valid   = 1'b1;
      sq_early_addr_update.rob_tag = sq_early_addr_displaced_hold_tag_q;
      sq_early_addr_update.address = sq_early_addr_displaced_addr_hold_q;
      sq_early_addr_update.is_mmio = sq_early_addr_displaced_mmio_hold_q;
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
      sq_early_addr_update_2.rob_tag = sq_early_addr_repair_rob_tag_2_q;
      sq_early_addr_update_2.address = sq_early_hold_effective_addr_2;
      sq_early_addr_update_2.is_mmio =
          riscv_pkg::pma_device_quadrant(sq_early_hold_effective_addr_2);
    end else if (sq_early_addr_displaced_ready_2_q) begin
      sq_early_addr_update_2.valid   = 1'b1;
      sq_early_addr_update_2.rob_tag = sq_early_addr_displaced_hold_tag_2_q;
      sq_early_addr_update_2.address = sq_early_addr_displaced_addr_hold_2_q;
      sq_early_addr_update_2.is_mmio = sq_early_addr_displaced_mmio_hold_2_q;
    end
  end

  // Output selection between the fresh ready-base sum and the registered
  // repair and displaced hold flops. Two explicit address copies per slot
  // serve the lower and upper halves of the store queue.
  wire [1:0] address_fresh = {sq_early_addr_valid_2_q, sq_early_addr_valid_q};
  wire [1:0] address_held = {sq_early_addr_repair_ready_2_q, sq_early_addr_repair_ready_q};
  wire [1:0] address_displaced = {
    sq_early_addr_displaced_ready_2_q, sq_early_addr_displaced_ready_q
  };
  wire [1:0] address_waiting = {sq_early_addr_repair_valid_2_q, sq_early_addr_repair_valid_q};
  wire [1:0][riscv_pkg::XLEN-1:0] address_fresh_data = {
    sq_early_effective_addr_2, sq_early_effective_addr
  };
  wire [1:0][riscv_pkg::XLEN-1:0] address_held_data = {
    sq_early_hold_effective_addr_2, sq_early_hold_effective_addr
  };
  wire [1:0][riscv_pkg::XLEN-1:0] address_displaced_data = {
    sq_early_addr_displaced_addr_hold_2_q, sq_early_addr_displaced_addr_hold_q
  };
  wire [1:0] address_displaced_mmio = {
    sq_early_addr_displaced_mmio_hold_2_q, sq_early_addr_displaced_mmio_hold_q
  };
  logic [1:0][riscv_pkg::XLEN-1:0] address_final;
  logic [1:0] mmio_final;
  for (genvar slot = 0; slot < 2; slot++) begin : gen_live_address_final
    wire held_mmio = riscv_pkg::pma_device_quadrant(address_held_data[slot]);
    assign address_final[slot] = address_fresh[slot] ? address_fresh_data[slot] :
        address_held[slot] ? address_held_data[slot] :
        address_displaced[slot] ? address_displaced_data[slot] : '0;
    assign mmio_final[slot] = address_fresh[slot] ? sq_early_effective_mmio[slot] :
        address_held[slot] ? held_mmio :
        address_displaced[slot] ? address_displaced_mmio[slot] : 1'b0;
    (* keep = "true", dont_touch = "true" *)logic [2:0] sq_take_lo;
    (* keep = "true", dont_touch = "true" *)logic [2:0] sq_take_hi;
    assign sq_take_lo[0] = address_fresh[slot] && !i_translation_active;
    assign sq_take_lo[1] = !address_fresh[slot] && address_held[slot] && !i_translation_active;
    assign sq_take_lo[2] = !address_fresh[slot] && !address_held[slot] &&
        address_displaced[slot] && !i_translation_active;
    assign sq_take_hi[0] = address_fresh[slot] && !i_translation_active;
    assign sq_take_hi[1] = !address_fresh[slot] && address_held[slot] && !i_translation_active;
    assign sq_take_hi[2] = !address_fresh[slot] && !address_held[slot] &&
        address_displaced[slot] && !i_translation_active;
    assign o_sq_early_sq_is_mmio[slot] =
        (sq_early_effective_mmio[slot] && sq_take_lo[0]) || (held_mmio && sq_take_lo[1]) ||
        (address_displaced_mmio[slot] && sq_take_lo[2]);
    assign o_sq_early_sq_address[slot] =
        (address_fresh_data[slot] & {riscv_pkg::XLEN{sq_take_lo[0]}}) |
        (address_held_data[slot] & {riscv_pkg::XLEN{sq_take_lo[1]}}) |
        (address_displaced_data[slot] & {riscv_pkg::XLEN{sq_take_lo[2]}});
    assign o_sq_early_sq_address_hi[slot] =
        (address_fresh_data[slot] & {riscv_pkg::XLEN{sq_take_hi[0]}}) |
        (address_held_data[slot] & {riscv_pkg::XLEN{sq_take_hi[1]}}) |
        (address_displaced_data[slot] & {riscv_pkg::XLEN{sq_take_hi[2]}});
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
        cover (i_rst_n && address_displaced[slot] && (f_translation_q != i_translation_active));
        cover (i_rst_n && mmio_final[slot] && !i_translation_active);
        cover (!i_rst_n && (f_translation_q != i_translation_active));
      end
    end
  end
`endif
  always_comb begin
    o_sq_early_addr_update = sq_early_addr_update;
    o_sq_early_addr_update.address = address_final[0];
    o_sq_early_addr_update.is_mmio = mmio_final[0];
    o_sq_early_addr_update_2 = sq_early_addr_update_2;
    o_sq_early_addr_update_2.address = address_final[1];
    o_sq_early_addr_update_2.is_mmio = mmio_final[1];
  end
`ifdef SQ_LIVE_LAST_LOCAL_PROOF
  always_comb begin
    p_slot1_mmio_exact : assert (mmio_final[0] == sq_early_addr_update.is_mmio);
    p_slot2_mmio_exact : assert (mmio_final[1] == sq_early_addr_update_2.is_mmio);
    p_slot1_address_exact : assert (address_final[0] == sq_early_addr_update.address);
    p_slot2_address_exact : assert (address_final[1] == sq_early_addr_update_2.address);
  end
`endif
  assign o_sq_early_addr_capture_valid = sq_early_addr_valid_q || sq_early_addr_repair_ready_q ||
      sq_early_addr_displaced_ready_q;
  assign o_sq_early_addr_capture_valid_2 = sq_early_addr_valid_2_q ||
      sq_early_addr_repair_ready_2_q || sq_early_addr_displaced_ready_2_q;

`ifndef SYNTHESIS
  // Check tree selection against a serial priority reference for known inputs.
  // The selected base defaults to zero and is added to the candidate immediate.
  logic sq_early_addr_repair_match_reference;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_base_reference;
  logic sq_early_addr_repair_match_2_reference;
  logic [riscv_pkg::XLEN-1:0] sq_early_addr_repair_base_2_reference;
  always_comb begin
    sq_early_addr_repair_match_reference = 1'b1;
    if (sq_early_addr_repair_cond[0]) sq_early_addr_repair_base_reference = done_repair_base_1_q;
    else if (sq_early_addr_repair_cond[1])
      sq_early_addr_repair_base_reference = done_repair_base_2_q;
    else if (sq_early_addr_repair_cond[2])
      sq_early_addr_repair_base_reference = done_repair_base_3_q;
    else if (sq_early_addr_repair_cond[3])
      sq_early_addr_repair_base_reference = done_repair_base_4_q;
    else if (sq_early_addr_repair_cond[4])
      sq_early_addr_repair_base_reference = done_repair_base_5_q;
    else if (sq_early_addr_repair_cond[5])
      sq_early_addr_repair_base_reference = done_repair_base_6_q;
    else if (sq_early_addr_repair_cond[6])
      sq_early_addr_repair_base_reference = i_cdb.value[riscv_pkg::XLEN-1:0];
    else if (sq_early_addr_repair_cond[7])
      sq_early_addr_repair_base_reference = i_cdb_2.value[riscv_pkg::XLEN-1:0];
    else begin
      sq_early_addr_repair_match_reference = 1'b0;
      sq_early_addr_repair_base_reference  = '0;
    end

    sq_early_addr_repair_match_2_reference = 1'b1;
    if (sq_early_addr_repair_cond_2[0])
      sq_early_addr_repair_base_2_reference = done_repair_base_1_q;
    else if (sq_early_addr_repair_cond_2[1])
      sq_early_addr_repair_base_2_reference = done_repair_base_2_q;
    else if (sq_early_addr_repair_cond_2[2])
      sq_early_addr_repair_base_2_reference = done_repair_base_3_q;
    else if (sq_early_addr_repair_cond_2[3])
      sq_early_addr_repair_base_2_reference = done_repair_base_4_q;
    else if (sq_early_addr_repair_cond_2[4])
      sq_early_addr_repair_base_2_reference = done_repair_base_5_q;
    else if (sq_early_addr_repair_cond_2[5])
      sq_early_addr_repair_base_2_reference = done_repair_base_6_q;
    else if (sq_early_addr_repair_cond_2[6])
      sq_early_addr_repair_base_2_reference = i_cdb.value[riscv_pkg::XLEN-1:0];
    else if (sq_early_addr_repair_cond_2[7])
      sq_early_addr_repair_base_2_reference = i_cdb_2.value[riscv_pkg::XLEN-1:0];
    else begin
      sq_early_addr_repair_match_2_reference = 1'b0;
      sq_early_addr_repair_base_2_reference  = '0;
    end

`ifndef FORMAL
  end
  // The hold checks capture these shared references on the same edge.
  always @(posedge i_clk) begin
`endif
    if (!$isunknown(sq_early_addr_repair_cond)) begin
      p_repair_priority_exact :
      assert (sq_early_addr_repair_match == sq_early_addr_repair_match_reference &&
              (sq_early_repair_effective_addr ===
               (sq_early_addr_repair_base_reference + sq_early_addr_repair_imm_q)));
    end
    if (!$isunknown(sq_early_addr_repair_cond_2)) begin
      p_repair_priority_2_exact :
      assert (sq_early_addr_repair_match_2 == sq_early_addr_repair_match_2_reference &&
              (sq_early_repair_effective_addr_2 ===
               (sq_early_addr_repair_base_2_reference + sq_early_addr_repair_imm_2_q)));
    end
  end

  // A held address is the reference base captured on the fire edge plus the
  // candidate's immediate, which cannot change while the candidate is held.
  logic [riscv_pkg::XLEN-1:0] f_hold_base, f_hold_base_2;
  always @(posedge i_clk) begin
    if (i_rst_n && !slot1_new_unready_store && !slot1_mem_rs_issue_kill &&
        sq_early_addr_repair_fire)
      f_hold_base <= sq_early_addr_repair_base_reference;
    if (i_rst_n && !slot2_new_unready_store && !slot2_mem_rs_issue_kill &&
        sq_early_addr_repair_fire_2)
      f_hold_base_2 <= sq_early_addr_repair_base_2_reference;
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_q) begin
      p_repair_hold_exact :
      assert (sq_early_addr_repair_addr_hold_q ==
              riscv_pkg::XLEN'(f_hold_base + sq_early_addr_repair_imm_q));
    end
    if (reset_seen_q && i_rst_n && sq_early_addr_repair_ready_2_q) begin
      p_repair_hold_2_exact :
      assert (sq_early_addr_repair_addr_hold_2_q ==
              riscv_pkg::XLEN'(f_hold_base_2 + sq_early_addr_repair_imm_2_q));
    end
  end
`endif

  // Displaced repair checks. They run in simulation, and the
  // sq_displaced_repair formal target (SQ_DISPLACED_REPAIR_PROOF) proves them
  // together with the proof-only checks below.
`ifdef SQ_DISPLACED_REPAIR_PROOF
  `define SQ_EARLY_DISPLACED_CHECKS
`elsif SYNTHESIS
`else
  `define SQ_EARLY_DISPLACED_CHECKS
`endif
`ifdef SQ_EARLY_DISPLACED_CHECKS
  logic f_displaced_reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) f_displaced_reset_seen_q <= 1'b1;

  // A displaced hold carries the store's tag and the channel's base plus its
  // immediate, captured on the accepting edge, with that sum's device flag;
  // the base came from a done answer for the store's source tag.
  logic [riscv_pkg::XLEN-1:0] f_displaced_addr, f_displaced_addr_2;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_displaced_tag, f_displaced_tag_2;
  logic f_displaced_source, f_displaced_source_2;
  wire f_displaced_mmio = riscv_pkg::pma_device_quadrant(f_displaced_addr);
  wire f_displaced_mmio_2 = riscv_pkg::pma_device_quadrant(f_displaced_addr_2);
  always @(posedge i_clk) begin
    if (i_rst_n && slot1_displaced_accept) begin
      f_displaced_addr <= riscv_pkg::XLEN'(done_repair_base_1_q + sq_early_addr_displaced_imm_q);
      f_displaced_tag <= sq_early_addr_displaced_rob_tag_q;
      f_displaced_source <= done_repair_valid_1_q &&
          done_repair_tag_1_q == sq_early_addr_displaced_src1_tag_q;
    end
    if (i_rst_n && slot2_displaced_accept) begin
      f_displaced_addr_2 <=
          riscv_pkg::XLEN'(done_repair_base_4_q + sq_early_addr_displaced_imm_2_q);
      f_displaced_tag_2 <= sq_early_addr_displaced_rob_tag_2_q;
      f_displaced_source_2 <= done_repair_valid_4_q &&
          done_repair_tag_4_q == sq_early_addr_displaced_src1_tag_2_q;
    end
    if (f_displaced_reset_seen_q && i_rst_n && sq_early_addr_displaced_ready_q) begin
      p_displaced_hold_exact :
      assert (f_displaced_source &&
              {sq_early_addr_displaced_hold_tag_q, sq_early_addr_displaced_addr_hold_q,
               sq_early_addr_displaced_mmio_hold_q} ==
              {f_displaced_tag, f_displaced_addr, f_displaced_mmio});
    end
    if (f_displaced_reset_seen_q && i_rst_n && sq_early_addr_displaced_ready_2_q) begin
      p_displaced_hold_2_exact :
      assert (f_displaced_source_2 &&
              {sq_early_addr_displaced_hold_tag_2_q, sq_early_addr_displaced_addr_hold_2_q,
               sq_early_addr_displaced_mmio_hold_2_q} ==
              {f_displaced_tag_2, f_displaced_addr_2, f_displaced_mmio_2});
    end
  end

`ifdef SQ_DISPLACED_REPAIR_PROOF
  // Proof-only checks, from any initial state and with no assumption on the
  // inputs. Index 0 is slot 1. A watched ROB tag is live from the edge that
  // allocates its store until the edge on which MEM_RS issues it, a flush or
  // a reset; no stage may hold it once it is not live, which covers the three
  // MEM_RS cancellations (of a displacement, of an accept, and of a hold).
  localparam int unsigned FTagBits = riscv_pkg::ReorderBufferTagWidth;
  (* anyconst *) logic [FTagBits-1:0] f_tag;
  wire f_flush = i_flush_all || i_flush_en;
  wire f_allocated =
      ((slot1_new_ready_store || slot1_new_unready_store) && mem_rs_dispatch.rob_tag == f_tag) ||
      ((slot2_new_ready_store || slot2_new_unready_store) && mem_rs_dispatch_2.rob_tag == f_tag);
  logic f_live_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || f_flush) f_live_q <= 1'b0;
    else if (f_allocated) f_live_q <= 1'b1;
    else if (i_mem_rs_issue_valid && i_mem_rs_issue_rob_tag == f_tag) f_live_q <= 1'b0;
  end

  wire [1:0] f_new_unready = {slot2_new_unready_store, slot1_new_unready_store};
  wire [1:0] f_fresh = {sq_early_addr_valid_2_q, sq_early_addr_valid_q};
  wire [1:0] f_candidate = {sq_early_addr_repair_valid_2_q, sq_early_addr_repair_valid_q};
  wire [1:0] f_candidate_new = {sq_early_addr_repair_new_2_q, sq_early_addr_repair_new_q};
  wire [1:0] f_repair_held = {sq_early_addr_repair_ready_2_q, sq_early_addr_repair_ready_q};
  wire [1:0] f_displaced = {sq_early_addr_displaced_valid_2_q, sq_early_addr_displaced_valid_q};
  wire [1:0] f_held = {sq_early_addr_displaced_ready_2_q, sq_early_addr_displaced_ready_q};
  wire [1:0] f_accept = {slot2_displaced_accept, slot1_displaced_accept};
  wire [1:0] f_emit = {slot2_displaced_emit, slot1_displaced_emit};
  wire [1:0] f_free = {slot2_displaced_free, slot1_displaced_free};
  wire [1:0] f_candidate_kill = {slot2_mem_rs_issue_kill, slot1_mem_rs_issue_kill};
  wire [1:0] f_displaced_kill = {slot2_displaced_issue_kill, slot1_displaced_issue_kill};
  wire [1:0] f_hold_kill = {slot2_displaced_hold_kill, slot1_displaced_hold_kill};
  wire [1:0] f_answer = {
    done_repair_valid_4_q && done_repair_tag_4_q == sq_early_addr_displaced_src1_tag_2_q,
    done_repair_valid_1_q && done_repair_tag_1_q == sq_early_addr_displaced_src1_tag_q
  };
  wire [1:0][FTagBits-1:0] f_candidate_tag = {
    sq_early_addr_repair_rob_tag_2_q, sq_early_addr_repair_rob_tag_q
  };
  wire [1:0][FTagBits-1:0] f_displaced_rob_tag = {
    sq_early_addr_displaced_rob_tag_2_q, sq_early_addr_displaced_rob_tag_q
  };
  wire [1:0][FTagBits-1:0] f_hold_tag = {
    sq_early_addr_displaced_hold_tag_2_q, sq_early_addr_displaced_hold_tag_q
  };
  wire [1:0][riscv_pkg::XLEN-1:0] f_hold_addr = {
    sq_early_addr_displaced_addr_hold_2_q, sq_early_addr_displaced_addr_hold_q
  };
  wire [1:0] f_hold_mmio = {
    sq_early_addr_displaced_mmio_hold_2_q, sq_early_addr_displaced_mmio_hold_q
  };
  wire [1:0][riscv_pkg::XLEN-1:0] f_base = {done_repair_base_4_q, done_repair_base_1_q};
  wire [1:0][riscv_pkg::XLEN-1:0] f_imm = {
    sq_early_addr_displaced_imm_2_q, sq_early_addr_displaced_imm_q
  };
  wire [1:0][32:0] f_low = {sq_early_displaced_low_2, sq_early_displaced_low};

  // The previous edge's view.
  logic f_prev_valid_q = 1'b0;
  logic f_prev_reset_q, f_prev_flush_q;
  logic [1:0] f_prev_keep_q, f_prev_accept_q;
  logic [1:0][FTagBits-1:0] f_prev_hold_tag_q;
  logic [1:0][riscv_pkg::XLEN-1:0] f_prev_hold_addr_q;
  logic [1:0] f_prev_hold_mmio_q;
  always_ff @(posedge i_clk) begin
    f_prev_valid_q <= 1'b1;
    f_prev_reset_q <= !i_rst_n;
    f_prev_flush_q <= i_rst_n && f_flush;
    f_prev_keep_q <= f_held & (f_fresh | f_repair_held) & ~f_hold_kill & {2{i_rst_n && !f_flush}};
    f_prev_accept_q <= f_accept & {2{i_rst_n}};
    f_prev_hold_tag_q <= f_hold_tag;
    f_prev_hold_addr_q <= f_hold_addr;
    f_prev_hold_mmio_q <= f_hold_mmio;
  end

  for (genvar slot = 0; slot < 2; slot++) begin : gen_displaced_proof
    wire riscv_pkg::sq_addr_update_t f_packet =
        slot == 0 ? o_sq_early_addr_update : o_sq_early_addr_update_2;
    wire f_capture = slot == 0 ? o_sq_early_addr_capture_valid : o_sq_early_addr_capture_valid_2;
    wire [riscv_pkg::XLEN-1:0] f_sum = riscv_pkg::XLEN'(f_base[slot] + f_imm[slot]);
    wire f_sum_mmio = riscv_pkg::pma_device_quadrant(f_sum);
    always_comb begin
      // The displaced adder and its device flag equal the full-width sum and
      // its classification.
      assert (sum_from_low(f_base[slot], f_imm[slot], f_low[slot]) == f_sum);
      assert (sum_device_quadrant(f_base[slot], f_imm[slot], f_low[slot]) == f_sum_mmio);
      // A hold that neither a fresh update nor the repair hold displaces from
      // the port drives the slot's packet and capture enable.
      if (f_held[slot] && !f_fresh[slot] && !f_repair_held[slot])
        assert (f_packet.valid && f_packet.rob_tag == f_hold_tag[slot] &&
                f_packet.address == f_hold_addr[slot] &&
                f_packet.is_mmio == f_hold_mmio[slot] && f_capture);
    end
    always @(posedge i_clk) begin
      if (f_prev_valid_q) begin
        // A reset or a flush clears the displaced state, including on the
        // cycle the hold emits.
        if (f_prev_reset_q || f_prev_flush_q)
          assert (!f_candidate_new[slot] && !f_displaced[slot] && !f_held[slot]);
        // A hold whose port a fresh update or the repair hold takes, and that
        // MEM_RS does not cancel, keeps its store.
        if (f_prev_keep_q[slot])
          assert (f_held[slot] && f_hold_tag[slot] == f_prev_hold_tag_q[slot] &&
                  f_hold_addr[slot] == f_prev_hold_addr_q[slot] &&
                  f_hold_mmio[slot] == f_prev_hold_mmio_q[slot]);
      end
      // The edge that displaces a store sets neither the fresh update nor the
      // repair hold, so a displaced store finds the displaced hold free.
      if (f_displaced_reset_seen_q && f_displaced[slot])
        assert (!f_fresh[slot] && !f_repair_held[slot] && f_free[slot]);
      if (f_displaced_reset_seen_q && i_rst_n) begin
        if (f_candidate[slot] && f_candidate_tag[slot] == f_tag) assert (f_live_q);
        if (f_repair_held[slot] && f_candidate_tag[slot] == f_tag) assert (f_live_q);
        if (f_displaced[slot] && f_displaced_rob_tag[slot] == f_tag) assert (f_live_q);
        if (f_held[slot] && f_hold_tag[slot] == f_tag) assert (f_live_q);
      end
      if (f_displaced_reset_seen_q) begin
        cover (i_rst_n && f_accept[slot]);
        cover (i_rst_n && f_emit[slot] && f_accept[slot]);
        cover (i_rst_n && f_accept[slot] && f_prev_accept_q[slot]);
        cover (i_rst_n && f_held[slot] && f_fresh[slot]);
        cover (i_rst_n && f_held[slot] && f_repair_held[slot] && !f_fresh[slot]);
        cover (i_rst_n && f_new_unready[slot] && f_candidate[slot] && f_candidate_new[slot] &&
               f_candidate_kill[slot]);
        cover (i_rst_n && f_displaced[slot] && f_answer[slot] && f_displaced_kill[slot]);
        cover (i_rst_n && f_held[slot] && !f_free[slot] && f_hold_kill[slot]);
        cover (i_rst_n && f_displaced[slot] && i_flush_en);
        cover (i_rst_n && f_displaced[slot] && i_flush_all);
        cover (i_rst_n && f_held[slot] && !f_free[slot] && i_flush_en);
        cover (i_rst_n && f_held[slot] && !f_free[slot] && i_flush_all);
        cover (i_rst_n && f_emit[slot] && i_flush_en);
        cover (i_rst_n && f_emit[slot] && i_flush_all);
        cover (!i_rst_n && f_held[slot]);
      end
    end
  end
`endif
  `undef SQ_EARLY_DISPLACED_CHECKS
`endif

endmodule
