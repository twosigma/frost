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

/*
 * Path history and saved lookups for the tagged direction predictor
 * (if_stage/branch_prediction/tage_predictor.sv).
 *
 * Path history. Every taken control-flow instruction shifts the low two
 * word-address bits of its target, PC[3:2], into a 64-bit history. The
 * lookup history follows the fetch stream: fetch_pc_decoupled registers which
 * arm loaded the fetch PC, and the next cycle
 *   - a predicted-taken arm (slot 1 or slot 2) pushes the new fetch PC's
 *     bits, since the fetch PC now holds the target;
 *   - a redirect arm restores the history: a trap, xRET, or
 *     FENCE-class flush, and a misprediction recovered at commit, take the
 *     retirement history (everything older has retired, the recovered
 *     instruction included); a misprediction recovered early takes the
 *     branch's saved lookup history and pushes the new fetch PC if the branch
 *     was taken; a PD redirect does the same with the PD branch's lookup
 *     history and its new direction. Reset clears the history at its flop.
 * The lookup history is the registered history with that event applied.
 * F1 resteers leave the path history unchanged. This can retain bits from
 * a rejected target or from an earlier prediction of a retried branch.
 *
 * The retirement history applies the same pushes for retired taken
 * control-flow instructions, from the registered commit bus. The indirect
 * target predictor hashes this path history.
 *
 * Direction history (the tagged direction predictor's). Each conditional
 * branch shifts in its final predicted direction and each jump its predicted
 * target's bit 2, when PD
 * passes its packet to ID; the push is applied to the lookup the cycle after
 * (registered), so a lookup sees every packet PD passed up to two fetches
 * before it. Early recovery restores the branch's saved PD-time direction
 * history and shifts in its bit (a conditional branch's outcome, a JALR's
 * target bit 2); a trap, xRET, FENCE-class flush, or a
 * misprediction recovered at commit takes the retired direction history
 * (each retired branch's outcome and each jump's target bit 2), with the
 * same registered arms as the path history. A PD redirect needs no restore:
 * the redirecting branch was pushed with its new direction, and nothing
 * younger was passed.
 *
 * Saved lookups. When PD passes a packet with a conditional branch or a JALR
 * to ID, the instruction's lookup goes to the next entry of a circular
 * buffer: for a branch, whether the tagged lookup covered its word, the bank,
 * the indices, tags, matches, provider direction and alternate direction. A
 * non-return JALR can save the indirect predictor's lookup (indices, tags,
 * matches). Every entry saves both prediction histories, including returns
 * that have no indirect predictor lookup. A JAL takes an entry that keeps only
 * its histories, for its early recovery from allocation, and never trains.
 * Dispatch gives the instruction the same index from a pointer of its own
 * and records it by ROB tag. Early recovery reads both histories from that
 * entry. Retirement trains the tagged predictor for a covered conditional
 * branch or the indirect predictor for a covered non-return JALR, one
 * instruction per cycle, holding deferred slot-2 branches (up to two deep with
 * DUAL_HOLD set, draining oldest first) for a cycle in which slot 1 does not
 * train. A newer slot-2 branch replaces the tail hold entry on overflow, and
 * reusing an entry's FTQ slot drops it. Both speculative pointers rewind past
 * the recovered branch
 * on early recovery. A full flush loads both from the pre-edge commit pointer.
 * When commit-time recovery retires the owner at that pointer, the commit
 * pointer advances and any training read samples the retiring row on the
 * same edge. The first new lookup reuses that row.
 */
module tage_history #(
    parameter int unsigned HIST_BITS = riscv_pkg::TageHistBits,
    parameter int unsigned PATH_BITS = riscv_pkg::TagePathBits,
    parameter int unsigned FTQ_IDX_BITS = riscv_pkg::TageFtqIdxBits,
    parameter int unsigned DIR_BITS = riscv_pkg::TageDirHistBits,
    parameter int unsigned TAGE_TABLES = riscv_pkg::TageTables,
    parameter int unsigned TAGE_INDEX_BITS = riscv_pkg::TageIndexBits,
    // Per-table direction history lengths (shortest to longest).
    parameter int unsigned HIST1 = riscv_pkg::TageHist1Bits,
    parameter int unsigned HIST2 = riscv_pkg::TageHist2Bits,
    parameter int unsigned HIST3 = riscv_pkg::TageHist3Bits,
    parameter int unsigned HIST4 = riscv_pkg::TageHist4Bits,
    // JALs take history-only entries for their early recovery from
    // allocation (riscv_pkg::EarlyJalRecovery).
    parameter bit JAL_ENTRIES = riscv_pkg::EarlyJalRecovery,
    // Hold up to two deferred slot-2 trainings in an oldest-first FIFO.
    parameter bit DUAL_HOLD = 1'b1
) (
    input logic i_clk,
    input logic i_rst,

    // Fetch-side events registered in fetch_pc_decoupled, and the fetch PC's
    // [3:2] for a push.
    input  logic                 i_hist_push,
    input  logic [          4:1] i_hist_restore_arm,
    input  logic [PATH_BITS-1:0] i_fetch_pc_path_bits,
    output logic [HIST_BITS-1:0] o_lookup_hist,

    // PD passes a packet to ID (the PD-to-ID register loads a real packet).
    // Lookup metadata is sampled on the i_pd_accept edge; the per-slot decode
    // and direction flags (i_pd_q_*) arrive the following cycle from PD's
    // registered packet. Bit s of each per-slot vector is slot s + 1.
    input  logic                                                           i_pd_accept,
    input  logic                    [            1:0]                      i_tage_slot_valid,
    input  riscv_pkg::tage_lookup_t                                        i_tage_slot_lookup,
    input  riscv_pkg::tage_lookup_t                                        i_tage_slot_lookup_2,
    input  logic                    [            1:0]                      i_tage_slot_bank,
    // The BTB and bimodal direction each slot's branch had before PD.
    input  logic                    [            1:0]                      i_base_taken,
    input  logic                    [  HIST_BITS-1:0]                      i_tage_lookup_hist,
    input  riscv_pkg::itt_lookup_t                                         i_itt_slot_lookup,
    input  riscv_pkg::itt_lookup_t                                         i_itt_slot_lookup_2,
    // Registered-packet decode and direction-history bits from PD, valid the
    // cycle after i_pd_accept (when pd_accept_q is asserted).
    input  logic                    [            1:0]                      i_pd_q_cond_branch,
    input  logic                    [            1:0]                      i_pd_q_jalr,
    input  logic                    [            1:0]                      i_pd_q_itt_eligible,
    input  logic                    [            1:0]                      i_pd_q_cf,
    input  logic                    [            1:0]                      i_pd_q_pred_taken,
    // The direction history and its incrementally folded per-table indices
    // for the tagged predictor's lookup.
    output logic                    [   DIR_BITS-1:0]                      o_lookup_dir_hist,
    output logic                    [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] o_lookup_dir_fold,

    // The PD redirect's direction, sampled in its redirect cycle.
    input logic i_pd_redirect_taken,

    // Early recovery in its redirect cycle: the branch's ROB tag and outcome.
    input logic                                        i_early_active,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_early_tag,
    input logic                                        i_early_taken,
    // Its direction-history bit: the outcome, or a jump's target bit 2.
    input logic                                        i_early_dir_bit,
    // A flush of every in-flight instruction: a trap, xRET, or FENCE-class
    // flush, or a misprediction recovered at commit.
    input logic                                        i_flush_full,

    // Dispatch supplies each slot's ROB tag and conditional-branch and JALR
    // flags. At most one slot owns an FTQ entry. The allocation strobes
    // follow one cycle later.
    input logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_alloc_tag,
    input logic [1:0]                                       i_alloc_cond_branch,
    input logic [1:0]                                       i_alloc_jalr,
    input logic [1:0]                                       i_alloc_jal,
    input logic [1:0]                                       i_alloc_q,

    // Registered commit bus, per slot.
    input logic [1:0]                                       i_commit_valid,
    input logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] i_commit_tag,
    input logic [1:0]                                       i_commit_cond_branch,
    input logic [1:0]                                       i_commit_taken_cf,
    input logic [1:0]                                       i_commit_taken,
    input logic [1:0]                                       i_commit_mispredicted,
    input logic [1:0][                       PATH_BITS-1:0] i_commit_target_bits,
    input logic [1:0]                                       i_commit_jalr,
    input logic [1:0]                                       i_commit_jal,
    input logic [1:0]                                       i_commit_cf,
    input logic [1:0][         riscv_pkg::PhysAddrBits-2:0] i_commit_target,

    // Training port (tage_predictor).
    output logic                    o_train_valid,
    output riscv_pkg::tage_lookup_t o_train_lookup,
    output logic                    o_train_bank,
    output logic                    o_train_alt_taken,
    output logic                    o_train_taken,
    output logic                    o_train_mispredicted,

    // Indirect target training port (ittage_predictor).
    output logic                                                 o_itt_train_valid,
    output riscv_pkg::itt_lookup_t                               o_itt_train_lookup,
    output logic                                                 o_itt_train_bank,
    output logic                   [riscv_pkg::PhysAddrBits-2:0] o_itt_train_target,
    output logic                                                 o_itt_train_mispredicted
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif

  if (HIST1 == 0 || HIST1 > HIST2 || HIST2 > HIST3 || HIST3 > HIST4 ||
      HIST4 > DIR_BITS) begin : gen_bad_history
    $error("tage_history: requires 1 <= HIST1 <= HIST2 <= HIST3 <= HIST4 <= DIR_BITS");
  end

  localparam int unsigned RobDepth = riscv_pkg::ReorderBufferDepth;

  typedef struct packed {
    logic                    lookup_valid;
    logic                    bank;
    riscv_pkg::tage_lookup_t lookup;
    logic                    alt_taken;
    logic [HIST_BITS-1:0]    hist;
    logic                    is_jalr;
    logic                    itt_valid;
    riscv_pkg::itt_lookup_t  itt_lookup;
    logic [DIR_BITS-1:0]     dir_hist;
  } ftq_entry_t;
  localparam int unsigned FtqEntryBits = 5 + riscv_pkg::TageLookupBits + HIST_BITS +
      riscv_pkg::IttLookupBits + DIR_BITS;

  function automatic logic [DIR_BITS-1:0] push_dir(input logic [DIR_BITS-1:0] hist,
                                                   input logic bit_in);
    push_dir = {hist[DIR_BITS-2:0], bit_in};
  endfunction

  function automatic int unsigned table_hist_bits(input int unsigned t);
    case (t)
      0: table_hist_bits = HIST1;
      1: table_hist_bits = HIST2;
      2: table_hist_bits = HIST3;
      default: table_hist_bits = HIST4;
    endcase
  endfunction

  function automatic logic [TAGE_INDEX_BITS-1:0] fold_dir_table(input logic [DIR_BITS-1:0] hist,
                                                                input int unsigned hist_len);
    fold_dir_table = '0;
    for (int b = 0; b < DIR_BITS; b++) begin
      if (b < int'(hist_len))
        fold_dir_table[b%TAGE_INDEX_BITS] = fold_dir_table[b%TAGE_INDEX_BITS] ^ hist[b];
    end
  endfunction

  function automatic logic [TAGE_INDEX_BITS-1:0] push_dir_fold(
      input logic [TAGE_INDEX_BITS-1:0] fold_in, input logic out_bit, input logic in_bit,
      input int unsigned hist_len);
    logic [TAGE_INDEX_BITS-1:0] rotated;
    rotated = {fold_in[TAGE_INDEX_BITS-2:0], fold_in[TAGE_INDEX_BITS-1]};
    rotated[0] = rotated[0] ^ in_bit;
    rotated[hist_len%TAGE_INDEX_BITS] = rotated[hist_len%TAGE_INDEX_BITS] ^ out_bit;
    push_dir_fold = rotated;
  endfunction

  function automatic logic [HIST_BITS-1:0] push(input logic [HIST_BITS-1:0] hist,
                                                input logic [PATH_BITS-1:0] bits);
    push = {hist[HIST_BITS-PATH_BITS-1:0], bits};
  endfunction

  // ===========================================================================
  // Retirement history
  // ===========================================================================
  logic [HIST_BITS-1:0] retired_hist;
  logic [HIST_BITS-1:0] retired_hist_after_slot1;
  assign retired_hist_after_slot1 = (i_commit_valid[0] && i_commit_taken_cf[0]) ? push(
      retired_hist, i_commit_target_bits[0]
  ) : retired_hist;
  always_ff @(posedge i_clk) begin
    if (i_rst) retired_hist <= '0;
    else if (i_commit_valid[1] && i_commit_taken_cf[1])
      retired_hist <= push(retired_hist_after_slot1, i_commit_target_bits[1]);
    else retired_hist <= retired_hist_after_slot1;
  end

  // ===========================================================================
  // Saved lookups
  // ===========================================================================
  logic [FTQ_IDX_BITS-1:0] ftq_write_ptr;
  logic [FTQ_IDX_BITS-1:0] ftq_commit_ptr;
  logic [FTQ_IDX_BITS-1:0] ftq_idx_by_tag[RobDepth];

  // PD's accepted packet lookup metadata is registered on i_pd_accept. The
  // next cycle, PD's registered-packet decode flags (i_pd_q_*) select the
  // branch/JALR entry to write at the write pointer and advance the pointer.
  logic pd_accept_q;
  logic [1:0] pd_slot_valid_q;
  logic [1:0] pd_slot_bank_q;
  logic [1:0] pd_base_taken_q;
  riscv_pkg::tage_lookup_t pd_lookup_q;
  riscv_pkg::tage_lookup_t pd_lookup_2_q;
  logic [HIST_BITS-1:0] pd_lookup_hist_q;
  logic [DIR_BITS-1:0] dir_hist_q;  // speculative direction history (below)
  riscv_pkg::itt_lookup_t pd_itt_lookup_q;
  riscv_pkg::itt_lookup_t pd_itt_lookup_2_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) pd_accept_q <= 1'b0;
    else pd_accept_q <= i_pd_accept;
    if (i_pd_accept) begin
      pd_itt_lookup_q   <= i_itt_slot_lookup;
      pd_itt_lookup_2_q <= i_itt_slot_lookup_2;
      pd_slot_valid_q   <= i_tage_slot_valid;
      pd_slot_bank_q    <= i_tage_slot_bank;
      pd_base_taken_q   <= i_base_taken;
      pd_lookup_q       <= i_tage_slot_lookup;
      pd_lookup_2_q     <= i_tage_slot_lookup_2;
      pd_lookup_hist_q  <= i_tage_lookup_hist;
    end
  end

  logic [1:0] pd_itt_valid;
  logic [1:0] pd_q_jal;
  logic pd_entry_pending;
  logic pd_branch_slot;
  riscv_pkg::tage_lookup_t pd_branch_lookup;
  ftq_entry_t pd_entry;
  assign pd_itt_valid = pd_slot_valid_q & i_pd_q_itt_eligible & ~pd_q_jal;
  // A real JAL is a registered jump that is not a JALR (at most one per
  // packet, never with a conditional branch or a JALR).
  assign pd_q_jal = JAL_ENTRIES ? (i_pd_q_cf & ~i_pd_q_cond_branch & ~i_pd_q_jalr) : 2'b00;
  assign pd_entry_pending = pd_accept_q &&
      (i_pd_q_cond_branch[0] || i_pd_q_cond_branch[1] || i_pd_q_jalr[0] || i_pd_q_jalr[1] ||
       pd_q_jal[0] || pd_q_jal[1]);
  assign pd_branch_slot = !(i_pd_q_cond_branch[0] || i_pd_q_jalr[0] || pd_q_jal[0]);
  assign pd_branch_lookup = pd_branch_slot ? pd_lookup_2_q : pd_lookup_q;
  always_comb begin
    pd_entry = '0;
    // A JAL's entry holds only its histories: it never trains.
    pd_entry.lookup_valid = pd_slot_valid_q[pd_branch_slot] && !pd_q_jal[pd_branch_slot];
    pd_entry.bank = pd_slot_bank_q[pd_branch_slot];
    pd_entry.lookup = pd_branch_lookup;
    pd_entry.alt_taken = pd_branch_lookup.alt_tagged ? pd_branch_lookup.alt_tagged_taken :
                                                       pd_base_taken_q[pd_branch_slot];
    pd_entry.hist = pd_lookup_hist_q;
    pd_entry.is_jalr = i_pd_q_jalr[pd_branch_slot];
    pd_entry.itt_valid = pd_itt_valid[pd_branch_slot];
    pd_entry.itt_lookup = pd_branch_slot ? pd_itt_lookup_2_q : pd_itt_lookup_q;
    pd_entry.dir_hist = dir_hist_q;
  end

  logic [FtqEntryBits-1:0] ftq_read_early_raw;
  logic [FtqEntryBits-1:0] ftq_read_train_raw;
  logic [FTQ_IDX_BITS-1:0] early_ftq_idx;
  logic [FTQ_IDX_BITS-1:0] train_read_idx;
  assign early_ftq_idx = ftq_idx_by_tag[i_early_tag];
  sdp_dist_ram #(
      .ADDR_WIDTH(FTQ_IDX_BITS),
      .DATA_WIDTH(FtqEntryBits)
  ) u_ftq_early (
      .i_clk,
      .i_write_enable(pd_entry_pending),
      .i_write_address(ftq_write_ptr),
      .i_read_address(early_ftq_idx),
      .i_write_data(pd_entry),
      .o_read_data(ftq_read_early_raw)
  );
  sdp_dist_ram #(
      .ADDR_WIDTH(FTQ_IDX_BITS),
      .DATA_WIDTH(FtqEntryBits)
  ) u_ftq_train (
      .i_clk,
      .i_write_enable(pd_entry_pending),
      .i_write_address(ftq_write_ptr),
      .i_read_address(train_read_idx),
      .i_write_data(pd_entry),
      .o_read_data(ftq_read_train_raw)
  );

  // Dispatch gives each conditional branch or JALR the next index from its
  // own pointer and records it by ROB tag. PD and dispatch see the same owners
  // in the same order, and every flush that drops branches between them
  // rewinds both pointers to the same entry (below). Dispatch's data is
  // registered and acts the next cycle with the registered allocation, which
  // keeps the dispatch decision out of this logic; the first read of a tag,
  // its early recovery, comes two or more cycles after dispatch.
  logic [FTQ_IDX_BITS-1:0] ftq_dispatch_ptr;
  logic [1:0] alloc_jal;
  assign alloc_jal = JAL_ENTRIES ? i_alloc_jal : 2'b00;
  logic [1:0] alloc_cond_branch_q;
  logic [1:0][riscv_pkg::ReorderBufferTagWidth-1:0] alloc_tag_q;
  logic alloc_branch;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] alloc_branch_tag;
  always_ff @(posedge i_clk) begin
    // A JALR or a JAL takes an entry like a conditional branch.
    alloc_cond_branch_q <= i_alloc_cond_branch | i_alloc_jalr | alloc_jal;
    alloc_tag_q         <= i_alloc_tag;
  end
  assign alloc_branch = (i_alloc_q[0] && alloc_cond_branch_q[0]) ||
                        (i_alloc_q[1] && alloc_cond_branch_q[1]);
  assign alloc_branch_tag = (i_alloc_q[0] && alloc_cond_branch_q[0]) ? alloc_tag_q[0] :
                                                                       alloc_tag_q[1];
  always_ff @(posedge i_clk) begin
    if (alloc_branch) ftq_idx_by_tag[alloc_branch_tag] <= ftq_dispatch_ptr;
  end
`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (reset_seen_q && !i_rst && alloc_branch) begin
      p_early_read_after_index_write : assert (!i_early_active || alloc_branch_tag != i_early_tag);
      p_commit_read_after_index_write :
      assert (!(i_commit_valid[0] && alloc_branch_tag == i_commit_tag[0]) &&
              !(i_commit_valid[1] && alloc_branch_tag == i_commit_tag[1]));
    end
    // PD and dispatch each see at most one entry owner (conditional branch,
    // JALR or JAL) per packet, so both pointers advance by at most one.
    if (reset_seen_q && !i_rst) begin
      if (pd_accept_q)
        p_pd_one_entry_owner :
        assert ($countones({i_pd_q_cond_branch, i_pd_q_jalr, pd_q_jal}) <= 1);
      p_alloc_one_entry_owner : assert ($countones(alloc_cond_branch_q & i_alloc_q) <= 1);
    end
  end
`endif

  // The youngest retired entry owner's entry and every older one are free.
  // Branches and JALRs train (commit_branch); a JAL only frees its entry.
  logic [1:0] commit_branch;
  logic [1:0] commit_entry;
  logic [1:0] commit_jal;
  logic [1:0][FTQ_IDX_BITS-1:0] commit_ftq_idx;
  assign commit_branch[0]  = i_commit_valid[0] && (i_commit_cond_branch[0] || i_commit_jalr[0]);
  assign commit_branch[1]  = i_commit_valid[1] && (i_commit_cond_branch[1] || i_commit_jalr[1]);
  assign commit_jal        = JAL_ENTRIES ? (i_commit_valid & i_commit_jal) : 2'b00;
  assign commit_entry      = commit_branch | commit_jal;
  assign commit_ftq_idx[0] = ftq_idx_by_tag[i_commit_tag[0]];
  assign commit_ftq_idx[1] = ftq_idx_by_tag[i_commit_tag[1]];
  always_ff @(posedge i_clk) begin
    if (i_rst) ftq_commit_ptr <= '0;
    else if (commit_entry[1]) ftq_commit_ptr <= commit_ftq_idx[1] + 1'b1;
    else if (commit_entry[0]) ftq_commit_ptr <= commit_ftq_idx[0] + 1'b1;
  end

  // A rewind also flushes the packet or dispatch whose advance is pending,
  // so it drops that advance. A full flush removes every in-flight branch, so
  // it wins over a simultaneous early recovery.
  always_ff @(posedge i_clk) begin
    if (i_rst) ftq_write_ptr <= '0;
    else if (i_flush_full) ftq_write_ptr <= ftq_commit_ptr;
    else if (i_early_active) ftq_write_ptr <= early_ftq_idx + 1'b1;
    else if (pd_entry_pending) ftq_write_ptr <= ftq_write_ptr + 1'b1;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) ftq_dispatch_ptr <= '0;
    else if (i_flush_full) ftq_dispatch_ptr <= ftq_commit_ptr;
    else if (i_early_active) ftq_dispatch_ptr <= early_ftq_idx + 1'b1;
    else if (alloc_branch) ftq_dispatch_ptr <= ftq_dispatch_ptr + 1'b1;
  end

  // ===========================================================================
  // Lookup history
  // ===========================================================================
  // Restore sources sampled in the redirect cycle, used the cycle after it
  // with the registered arm.
  logic [HIST_BITS-1:0] hist_q;
  logic [HIST_BITS-1:0] pd_hist_q;
  logic pd_taken_q;
  logic [HIST_BITS-1:0] early_hist_q;
  logic [DIR_BITS-1:0] early_dir_hist_q;
  logic [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] early_dir_fold_q;
  logic early_q;
  logic early_taken_q;
  logic early_dir_bit_q;
  ftq_entry_t ftq_read_early;
  assign ftq_read_early = ftq_read_early_raw;
  always_ff @(posedge i_clk) begin
    pd_hist_q        <= pd_lookup_hist_q;
    pd_taken_q       <= i_pd_redirect_taken;
    early_hist_q     <= ftq_read_early.hist;
    early_dir_hist_q <= ftq_read_early.dir_hist;
    for (int t = 0; t < TAGE_TABLES; t++)
    early_dir_fold_q[t] <= fold_dir_table(ftq_read_early.dir_hist, table_hist_bits(t));
    early_q         <= i_early_active;
    early_taken_q   <= i_early_taken;
    early_dir_bit_q <= i_early_dir_bit;
  end

  // Arms, highest priority first: 1 trap or xRET, 2 FENCE-class flush,
  // 3 misprediction recovery, 4 PD redirect. At most one is set.
  logic [HIST_BITS-1:0] restore_base;
  logic restore_push;
  always_comb begin
    restore_base = hist_q;
    restore_push = i_hist_push;
    if (i_hist_restore_arm[1] || i_hist_restore_arm[2]) begin
      restore_base = retired_hist;
      restore_push = 1'b0;
    end else if (i_hist_restore_arm[3]) begin
      restore_base = early_q ? early_hist_q : retired_hist;
      restore_push = early_q && early_taken_q;
    end else if (i_hist_restore_arm[4]) begin
      restore_base = pd_hist_q;
      restore_push = pd_taken_q;
    end
  end
  assign o_lookup_hist = restore_push ? push(restore_base, i_fetch_pc_path_bits) : restore_base;
  always_ff @(posedge i_clk) begin
    if (i_rst) hist_q <= '0;
    else hist_q <= o_lookup_hist;
  end

  // ===========================================================================
  // Direction history and incremental folded table indices
  // ===========================================================================
  // Retired: each retired conditional branch's outcome and each jump's
  // target bit 2, slot 1 then slot 2. Both the full history and the four
  // folded table indices derive from one per-slot event description.
  logic [DIR_BITS-1:0] retired_dir_hist;
  logic [DIR_BITS-1:0] retired_dir_after_slot1;
  logic [DIR_BITS-1:0] retired_dir_next;
  logic [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] retired_dir_fold_q;
  logic [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] retired_dir_fold_after_slot1;
  logic [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] retired_dir_fold_next;
  logic [1:0] retired_dir_push;
  logic [1:0] retired_dir_bit;
  assign retired_dir_push[0] = i_commit_valid[0] && i_commit_cf[0];
  assign retired_dir_push[1] = i_commit_valid[1] && i_commit_cf[1];
  assign retired_dir_bit[0] = i_commit_cond_branch[0] ? i_commit_taken[0] :
                                                         i_commit_target_bits[0][0];
  assign retired_dir_bit[1] = i_commit_cond_branch[1] ? i_commit_taken[1] :
                                                         i_commit_target_bits[1][0];
  assign retired_dir_after_slot1 = retired_dir_push[0] ? push_dir(
      retired_dir_hist, retired_dir_bit[0]
  ) : retired_dir_hist;
  assign retired_dir_next = retired_dir_push[1] ? push_dir(
      retired_dir_after_slot1, retired_dir_bit[1]
  ) : retired_dir_after_slot1;
  for (genvar t = 0; t < TAGE_TABLES; t++) begin : gen_retired_fold
    localparam int unsigned HistLen = table_hist_bits(t);
    assign retired_dir_fold_after_slot1[t] = retired_dir_push[0] ? push_dir_fold(
        retired_dir_fold_q[t], retired_dir_hist[HistLen-1], retired_dir_bit[0], HistLen
    ) : retired_dir_fold_q[t];
    assign retired_dir_fold_next[t] = retired_dir_push[1] ? push_dir_fold(
        retired_dir_fold_after_slot1[t],
        retired_dir_after_slot1[HistLen-1],
        retired_dir_bit[1],
        HistLen
    ) : retired_dir_fold_after_slot1[t];
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      retired_dir_hist   <= '0;
      retired_dir_fold_q <= '0;
    end else begin
      retired_dir_hist   <= retired_dir_next;
      retired_dir_fold_q <= retired_dir_fold_next;
    end
  end

  // Speculative: describe the cycle's single direction-history event once
  // (base history selector, push enable, pushed bit) and derive both the full
  // direction history and all four folded table indices from that event.
  typedef enum logic [1:0] {
    DirBaseSpec    = 2'd0,
    DirBaseRetired = 2'd1,
    DirBaseEarly   = 2'd2
  } dir_base_sel_e;

  logic pd_dir_push;
  logic pd_dir_bit;
  dir_base_sel_e dir_event_base;
  logic dir_event_push;
  logic dir_event_bit;
  logic [DIR_BITS-1:0] dir_base_hist;
  logic [TAGE_TABLES-1:0][TAGE_INDEX_BITS-1:0] dir_fold_q;

  assign pd_dir_push = pd_accept_q && (i_pd_q_cf[0] || i_pd_q_cf[1]);
  assign pd_dir_bit  = i_pd_q_cf[0] ? i_pd_q_pred_taken[0] : i_pd_q_pred_taken[1];
  always_comb begin
    dir_event_base = DirBaseSpec;
    dir_event_push = pd_dir_push;
    dir_event_bit  = pd_dir_bit;
    if (i_hist_restore_arm[1] || i_hist_restore_arm[2]) begin
      dir_event_base = DirBaseRetired;
      dir_event_push = 1'b0;
    end else if (i_hist_restore_arm[3]) begin
      dir_event_base = early_q ? DirBaseEarly : DirBaseRetired;
      dir_event_push = early_q;
      dir_event_bit  = early_dir_bit_q;
    end
  end

  always_comb begin
    case (dir_event_base)
      DirBaseRetired: dir_base_hist = retired_dir_hist;
      DirBaseEarly:   dir_base_hist = early_dir_hist_q;
      default:        dir_base_hist = dir_hist_q;
    endcase
  end
  assign o_lookup_dir_hist = dir_event_push ? push_dir(
      dir_base_hist, dir_event_bit
  ) : dir_base_hist;

  for (genvar t = 0; t < TAGE_TABLES; t++) begin : gen_dir_fold
    localparam int unsigned HistLen = table_hist_bits(t);
    logic [TAGE_INDEX_BITS-1:0] base_fold;
    always_comb begin
      case (dir_event_base)
        DirBaseRetired: base_fold = retired_dir_fold_q[t];
        DirBaseEarly:   base_fold = early_dir_fold_q[t];
        default:        base_fold = dir_fold_q[t];
      endcase
    end
    assign o_lookup_dir_fold[t] = dir_event_push ? push_dir_fold(
        base_fold, dir_base_hist[HistLen-1], dir_event_bit, HistLen
    ) : base_fold;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      dir_hist_q <= '0;
      dir_fold_q <= '0;
    end else begin
      dir_hist_q <= o_lookup_dir_hist;
      dir_fold_q <= o_lookup_dir_fold;
    end
  end

`ifndef SYNTHESIS
  always @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      if (!$isunknown({o_lookup_dir_hist, o_lookup_dir_fold})) begin
        for (int t = 0; t < TAGE_TABLES; t++) begin
          p_lookup_dir_fold_matches_hist :
          assert (o_lookup_dir_fold[t] == fold_dir_table(o_lookup_dir_hist, table_hist_bits(t)));
        end
      end
      if (!$isunknown({dir_hist_q, dir_fold_q})) begin
        for (int t = 0; t < TAGE_TABLES; t++) begin
          p_spec_dir_fold_matches_hist :
          assert (dir_fold_q[t] == fold_dir_table(dir_hist_q, table_hist_bits(t)));
        end
      end
      if (!$isunknown({retired_dir_hist, retired_dir_fold_q})) begin
        for (int t = 0; t < TAGE_TABLES; t++) begin
          p_retired_dir_fold_matches_hist :
          assert (retired_dir_fold_q[t] == fold_dir_table(retired_dir_hist, table_hist_bits(t)));
        end
      end
      if (!$isunknown({early_dir_hist_q, early_dir_fold_q})) begin
        for (int t = 0; t < TAGE_TABLES; t++) begin
          p_early_dir_fold_matches_hist :
          assert (early_dir_fold_q[t] == fold_dir_table(early_dir_hist_q, table_hist_bits(t)));
        end
      end
    end
  end
`endif

  // ===========================================================================
  // Training
  // ===========================================================================
  // Slot 1 trains first; deferred slot-2 branches wait in an oldest-first hold
  // FIFO (two deep with DUAL_HOLD set, one deep when cleared) for a cycle
  // without slot-1 training. Each held entry is dropped if a new branch's FTQ
  // entry overwrites its row; with DUAL_HOLD set, held2 shifts down into held
  // whenever held drains or is invalidated while held2 remains valid.
  logic held_valid;
  logic [FTQ_IDX_BITS-1:0] held_idx;
  logic held_taken;
  logic held_mispredicted;
  logic [riscv_pkg::PhysAddrBits-2:0] held_target;
  logic held2_valid;
  logic [FTQ_IDX_BITS-1:0] held2_idx;
  logic held2_taken;
  logic held2_mispredicted;
  logic [riscv_pkg::PhysAddrBits-2:0] held2_target;
  logic held_reused;
  logic held2_reused;
  logic held_keep;
  logic held2_keep;
  logic defer_slot2;
  assign held_reused = pd_entry_pending && (ftq_write_ptr == held_idx);
  assign held2_reused = pd_entry_pending && (ftq_write_ptr == held2_idx);
  assign held_keep = held_valid && commit_branch[0] && !held_reused;
  assign held2_keep = DUAL_HOLD && held2_valid && !held2_reused;
  assign defer_slot2 = commit_branch[1] && (commit_branch[0] || held_valid);
  logic train_sel_valid;
  logic [FTQ_IDX_BITS-1:0] train_sel_idx;
  logic train_sel_taken;
  logic train_sel_mispredicted;
  logic [riscv_pkg::PhysAddrBits-2:0] train_sel_target;
  always_comb begin
    train_sel_valid = 1'b0;
    train_sel_idx = commit_ftq_idx[0];
    train_sel_taken = i_commit_taken[0];
    train_sel_mispredicted = i_commit_mispredicted[0];
    train_sel_target = i_commit_target[0];
    if (commit_branch[0]) begin
      train_sel_valid = 1'b1;
    end else if (held_valid) begin
      train_sel_valid = 1'b1;
      train_sel_idx = held_idx;
      train_sel_taken = held_taken;
      train_sel_mispredicted = held_mispredicted;
      train_sel_target = held_target;
    end else if (commit_branch[1]) begin
      train_sel_valid = 1'b1;
      train_sel_idx = commit_ftq_idx[1];
      train_sel_taken = i_commit_taken[1];
      train_sel_mispredicted = i_commit_mispredicted[1];
      train_sel_target = i_commit_target[1];
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      held_valid  <= 1'b0;
      held2_valid <= 1'b0;
    end else if (!DUAL_HOLD) begin
      held2_valid <= 1'b0;
      if (defer_slot2) begin
        held_valid        <= 1'b1;
        held_idx          <= commit_ftq_idx[1];
        held_taken        <= i_commit_taken[1];
        held_mispredicted <= i_commit_mispredicted[1];
        held_target       <= i_commit_target[1];
      end else if (held_valid && !commit_branch[0]) begin
        held_valid <= 1'b0;
      end else if (held_reused) begin
        held_valid <= 1'b0;
      end
    end else begin
      if (held_keep) begin
        held_valid <= 1'b1;
      end else if (held2_keep) begin
        held_valid        <= 1'b1;
        held_idx          <= held2_idx;
        held_taken        <= held2_taken;
        held_mispredicted <= held2_mispredicted;
        held_target       <= held2_target;
      end else if (defer_slot2) begin
        held_valid        <= 1'b1;
        held_idx          <= commit_ftq_idx[1];
        held_taken        <= i_commit_taken[1];
        held_mispredicted <= i_commit_mispredicted[1];
        held_target       <= i_commit_target[1];
      end else begin
        held_valid <= 1'b0;
      end

      if (defer_slot2 && (held_keep || held2_keep)) begin
        held2_valid        <= 1'b1;
        held2_idx          <= commit_ftq_idx[1];
        held2_taken        <= i_commit_taken[1];
        held2_mispredicted <= i_commit_mispredicted[1];
        held2_target       <= i_commit_target[1];
      end else if (held_keep && held2_keep) begin
        held2_valid <= 1'b1;
      end else begin
        held2_valid <= 1'b0;
      end
    end
  end

  // Read the entry, then train the next cycle from registers.
  assign train_read_idx = train_sel_idx;
  ftq_entry_t ftq_read_train;
  assign ftq_read_train = ftq_read_train_raw;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      o_train_valid     <= 1'b0;
      o_itt_train_valid <= 1'b0;
    end else begin
      o_train_valid <= train_sel_valid && ftq_read_train.lookup_valid && !ftq_read_train.is_jalr;
      o_itt_train_valid <= train_sel_valid && ftq_read_train.itt_valid && ftq_read_train.is_jalr;
    end
    o_itt_train_lookup       <= ftq_read_train.itt_lookup;
    o_itt_train_bank         <= ftq_read_train.bank;
    o_itt_train_target       <= train_sel_target;
    o_itt_train_mispredicted <= train_sel_mispredicted;
    o_train_lookup           <= ftq_read_train.lookup;
    o_train_bank             <= ftq_read_train.bank;
    o_train_alt_taken        <= ftq_read_train.alt_taken;
    o_train_taken            <= train_sel_taken;
    o_train_mispredicted     <= train_sel_mispredicted;
  end

`ifdef TAGE_HISTORY_RECOVERY_PROOF
  // Retirement is a two-slot fold in program order. Keep an independent
  // reference so a restore checks every bit, including older retirements.
  logic f_past_valid = 1'b0;
  logic [HIST_BITS-1:0] f_path, f_path_next;
  logic [DIR_BITS-1:0] f_dir, f_dir_next;
  always_comb begin
    f_path_next = f_path;
    f_dir_next  = f_dir;
    for (int s = 0; s < 2; s++) begin
      if (i_commit_valid[s] && i_commit_taken_cf[s])
        f_path_next = {f_path_next[HIST_BITS-PATH_BITS-1:0], i_commit_target_bits[s]};
      if (i_commit_valid[s] && i_commit_cf[s])
        f_dir_next = {
          f_dir_next[DIR_BITS-2:0],
          i_commit_cond_branch[s] ? i_commit_taken[s] : i_commit_target_bits[s][0]
        };
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      f_path <= '0;
      f_dir  <= '0;
    end else begin
      f_path <= f_path_next;
      f_dir  <= f_dir_next;
    end
  end

  // Record the PD input independently. The direction bit enters the lookup
  // one edge after acceptance; the path on a PD redirect is the captured
  // lookup history a further edge later.
  logic [HIST_BITS-1:0] f_accepted_path, f_pd_path;
  logic f_accepted = 1'b0;
  logic f_pd_path_known = 1'b0;
  always_ff @(posedge i_clk) begin
    if (i_pd_accept) f_accepted_path <= i_tage_lookup_hist;
    if (i_rst) f_accepted <= 1'b0;
    else if (i_pd_accept) f_accepted <= 1'b1;
    f_pd_path <= f_accepted_path;
    f_pd_path_known <= f_accepted;
  end

  // Only retired instructions may train. The oldest slot takes priority
  // over a previously retired slot in the hold, then the younger slot.
  // The hold survives redirects because its instruction already retired.
  typedef struct packed {
    logic [FTQ_IDX_BITS-1:0] index;
    logic [riscv_pkg::PhysAddrBits-2:0] target;
    logic taken;
    logic missed;
  } f_training_t;
  logic [1:0] f_retiring;
  f_training_t f_retire_0, f_retire_1, f_held, f_held2, f_selected;
  logic f_defer_slot2, f_keep_held, f_keep_held2;
  logic f_expect_held_valid, f_expect_held2_valid;
  f_training_t f_expect_held, f_expect_held2;
  assign f_retiring = i_commit_valid & (i_commit_cond_branch | i_commit_jalr);
  assign f_retire_0 = {
    ftq_idx_by_tag[i_commit_tag[0]], i_commit_target[0], i_commit_taken[0], i_commit_mispredicted[0]
  };
  assign f_retire_1 = {
    ftq_idx_by_tag[i_commit_tag[1]], i_commit_target[1], i_commit_taken[1], i_commit_mispredicted[1]
  };
  assign f_held = {held_idx, held_target, held_taken, held_mispredicted};
  assign f_held2 = {held2_idx, held2_target, held2_taken, held2_mispredicted};
  assign f_selected = f_retiring[0] ? f_retire_0 : held_valid ? f_held : f_retire_1;
  assign f_defer_slot2 = f_retiring[1] && (f_retiring[0] || held_valid);
  assign f_keep_held = held_valid && f_retiring[0] &&
                       !(pd_entry_pending && (ftq_write_ptr == held_idx));
  assign f_keep_held2 = DUAL_HOLD && held2_valid &&
                        !(pd_entry_pending && (ftq_write_ptr == held2_idx));
  always_comb begin
    if (!DUAL_HOLD) begin
      f_expect_held_valid  = f_defer_slot2 || f_keep_held;
      f_expect_held        = f_defer_slot2 ? f_retire_1 : f_held;
      f_expect_held2_valid = 1'b0;
      f_expect_held2       = f_held2;
    end else begin
      f_expect_held_valid = f_keep_held || f_keep_held2 || f_defer_slot2;
      f_expect_held = f_keep_held ? f_held : f_keep_held2 ? f_held2 : f_retire_1;
      f_expect_held2_valid = (f_defer_slot2 && (f_keep_held || f_keep_held2)) ||
                             (f_keep_held && f_keep_held2);
      f_expect_held2 = (f_defer_slot2 && (f_keep_held || f_keep_held2)) ? f_retire_1 : f_held2;
    end
  end

  logic [TAGE_TABLES-1:0] f_retired_fold_ok;
  logic [TAGE_TABLES-1:0] f_early_fold_ok;
  logic [TAGE_TABLES-1:0] f_dir_fold_ok;
  logic [TAGE_TABLES-1:0] f_lookup_fold_ok;
  for (genvar t = 0; t < TAGE_TABLES; t++) begin : gen_f_fold_check
    localparam int unsigned HistLen = table_hist_bits(t);
    assign f_retired_fold_ok[t] = retired_dir_fold_q[t] == fold_dir_table(
        retired_dir_hist, HistLen
    );
    assign f_early_fold_ok[t] = early_dir_fold_q[t] == fold_dir_table(early_dir_hist_q, HistLen);
    assign f_dir_fold_ok[t] = dir_fold_q[t] == fold_dir_table(dir_hist_q, HistLen);
    assign f_lookup_fold_ok[t] = o_lookup_dir_fold[t] == fold_dir_table(o_lookup_dir_hist, HistLen);
  end

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!f_past_valid) assume (i_rst);
    if (f_past_valid) begin
      p_retired_dir_fold_exact : assert (&f_retired_fold_ok);
      p_early_dir_fold_exact : assert (&f_early_fold_ok);
      p_dir_fold_exact : assert (&f_dir_fold_ok);
      p_lookup_dir_fold_exact : assert (&f_lookup_fold_ok);
      p_hold_contains_retired_slot : assert (held_valid == $past(!i_rst && f_expect_held_valid));
      if (held_valid) begin
        p_held_training_payload : assert (f_held == $past(f_expect_held));
      end
      p_hold2_implies_hold1 : assert (!held2_valid || held_valid);
      p_hold2_contains_retired_slot : assert (held2_valid == $past(!i_rst && f_expect_held2_valid));
      if (held2_valid) begin
        p_held2_training_payload : assert (f_held2 == $past(f_expect_held2));
      end
      if ((|f_retiring) || held_valid) begin
        p_retirement_selects_its_ftq_row : assert (train_read_idx == f_selected.index);
      end
      p_only_retired_lookups_train :
      assert ({o_itt_train_valid, o_train_valid} == ($past(
          !i_rst && ((|f_retiring) || held_valid)
      ) ? $past(
          {ftq_read_train.is_jalr && ftq_read_train.itt_valid,
                 !ftq_read_train.is_jalr && ftq_read_train.lookup_valid}
      ) : 2'b00));
      if (o_train_valid || o_itt_train_valid) begin
        p_training_carries_retired_result :
        assert ({o_itt_train_target, o_train_taken, o_train_mispredicted} == $past(
            {f_selected.target, f_selected.taken, f_selected.missed}
        ) && o_itt_train_mispredicted == o_train_mispredicted);
      end
      cover (held_valid && i_flush_full && f_retiring[0] && !f_retiring[1]);
      cover (held_valid && i_early_active && !f_retiring[0] && f_retiring[1]);
      cover ($past(
          !i_rst && held_valid && !f_defer_slot2 && f_retiring[0] &&
                   pd_entry_pending && ftq_write_ptr == held_idx
      ) && !held_valid);
      c_hold2_shift_on_drain :
      cover ($past(
          !i_rst && DUAL_HOLD && held_valid && held2_valid && !f_retiring[0] &&
                   f_retiring[1] && !pd_entry_pending
      ) && held_valid && held2_valid);
      c_hold2_reused_dropped :
      cover ($past(
          !i_rst && DUAL_HOLD && held_valid && held2_valid && f_retiring[0] &&
                   !f_retiring[1] && pd_entry_pending && ftq_write_ptr == held2_idx &&
                   ftq_write_ptr != held_idx
      ) && held_valid && !held2_valid);
      c_hold1_reused_compacts_hold2 :
      cover ($past(
          !i_rst && DUAL_HOLD && held_valid && held2_valid && f_retiring[0] &&
                   !f_retiring[1] && pd_entry_pending && ftq_write_ptr == held_idx &&
                   ftq_write_ptr != held2_idx
      ) && held_valid && !held2_valid);
      p_retired_path : assert (retired_hist == f_path);
      p_retired_direction : assert (retired_dir_hist == f_dir);
      if (f_accepted) begin
        p_pd_input_snapshot : assert (f_accepted_path == pd_lookup_hist_q);
      end
      if (f_pd_path_known) begin
        p_pd_redirect_snapshot : assert (f_pd_path == pd_hist_q);
      end
      if (i_hist_restore_arm[1] || i_hist_restore_arm[2] || (i_hist_restore_arm[3] && !$past(
              i_early_active
          ))) begin
        p_full_restore : assert ({o_lookup_hist, o_lookup_dir_hist} == {f_path, f_dir});
      end else if (i_hist_restore_arm[3]) begin
        if ($past(i_early_taken)) begin
          p_early_taken_path :
          assert (o_lookup_hist == {$past(
              ftq_read_early.hist[HIST_BITS-PATH_BITS-1:0]
          ), i_fetch_pc_path_bits});
        end else begin
          p_early_not_taken_path : assert (o_lookup_hist == $past(ftq_read_early.hist));
        end
        p_early_direction :
        assert (o_lookup_dir_hist == {$past(
            ftq_read_early.dir_hist[DIR_BITS-2:0]
        ), $past(
            i_early_dir_bit
        )});
      end else begin
        if (pd_accept_q && (|i_pd_q_cf)) begin
          p_accepted_direction :
          assert (o_lookup_dir_hist == {$past(
              o_lookup_dir_hist[DIR_BITS-2:0]
          ), i_pd_q_cf[0] ? i_pd_q_pred_taken[0] : i_pd_q_pred_taken[1]});
        end else begin
          p_idle_direction :
          assert (o_lookup_dir_hist == ($past(i_rst) ? '0 : $past(o_lookup_dir_hist)));
        end
        if (i_hist_restore_arm[4]) begin
          if (f_pd_path_known) begin
            p_pd_path :
            assert (o_lookup_hist == ($past(
                i_pd_redirect_taken
            ) ? {f_pd_path[HIST_BITS-PATH_BITS-1:0], i_fetch_pc_path_bits} : f_pd_path));
          end
        end else if (i_hist_push) begin
          p_predicted_path :
          assert (o_lookup_hist == {($past(
              i_rst
          ) ? {(HIST_BITS - PATH_BITS) {1'b0}} : $past(
              o_lookup_hist[HIST_BITS-PATH_BITS-1:0]
          )), i_fetch_pc_path_bits});
        end else begin
          p_idle_path : assert (o_lookup_hist == ($past(i_rst) ? '0 : $past(o_lookup_hist)));
        end
      end
      if (pd_entry_pending) begin
        p_save_accepted_path : assert (pd_entry.hist == $past(i_tage_lookup_hist));
        p_save_prebranch_direction : assert (pd_entry.dir_hist == $past(o_lookup_dir_hist));
      end
      cover (i_hist_restore_arm == 4'b0001 && f_dir != '0 && f_path != '0);
      cover (i_hist_restore_arm == 4'b0010 && f_dir != '0 && f_path != '0);
      cover (i_hist_restore_arm == 4'b0100 && !$past(i_early_active) && f_dir != '0);
      cover (i_hist_restore_arm == 4'b0100 && $past(i_early_active && i_early_taken));
      cover (i_hist_restore_arm == 4'b0100 && $past(i_early_active && !i_early_taken));
      c_taken_with_clear_direction_bit :
      cover (i_hist_restore_arm == 4'b0100 && $past(
          i_early_active && i_early_taken && !i_early_dir_bit
      ) && !o_lookup_dir_hist[0]);
      cover (i_hist_restore_arm == 4'b1000 && f_pd_path_known && $past(i_pd_redirect_taken));
      cover ($past(i_commit_valid == 2'b11 && i_commit_cf == 2'b11) && f_dir[1:0] == 2'b10);
      cover (pd_accept_q && i_pd_q_cf == 2'b10 && o_lookup_dir_hist[0]);
    end
  end

`ifdef TAGE_JAL_HISTORY_PROOF
  // Single-entry reference carried from PD, independent of the FTQ read
  // address and payload. Recognize the input sequence passively. It must
  // allocate in the decoded slot, redirect and retire the same ROB tag,
  // then restore the retired path. No other history entry may intervene.
  logic [3:0] f_jal_step;
  logic f_jal_slot, f_jal_bit;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_jal_tag;
  logic [HIST_BITS-1:0] f_jal_path;
  logic [DIR_BITS-1:0] f_jal_dir;
  logic [PATH_BITS-1:0] f_jal_target;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_jal_step <= 1;
    else if (f_past_valid && f_jal_step != 0) begin
      f_jal_step <= 0;
      if ((!i_flush_full || f_jal_step == 8) && i_pd_accept == (f_jal_step == 1) &&
          i_early_active == (f_jal_step == 5) && (f_jal_step == 4 || i_alloc_q == 0) &&
          (f_jal_step == 7 || i_commit_valid == 0)) begin
        case (f_jal_step)
          1: begin
            f_jal_path <= i_tage_lookup_hist;
            f_jal_dir  <= o_lookup_dir_hist;
            f_jal_step <= 2;
          end
          2:
          if ($onehot(i_pd_q_cf) && i_pd_q_cond_branch == 0 && i_pd_q_jalr == 0) begin
            f_jal_slot <= i_pd_q_cf[1];
            f_jal_step <= 3;
            p_jal_write :
            assert (pd_entry_pending && pd_branch_slot == i_pd_q_cf[1] &&
                    !pd_entry.lookup_valid && !pd_entry.itt_valid);
          end
          3:
          if (i_alloc_jal == (2'b01 << f_jal_slot) &&
              i_alloc_cond_branch == 0 && i_alloc_jalr == 0) begin
            f_jal_tag  <= i_alloc_tag[f_jal_slot];
            f_jal_step <= 4;
          end
          4:
          if (i_alloc_q == (f_jal_slot ? 2'b11 : 2'b01)) begin
            f_jal_step <= 5;
            p_jal_allocate : assert (alloc_branch && alloc_branch_tag == f_jal_tag);
          end
          5:
          if (i_early_tag == f_jal_tag && i_early_taken) begin
            f_jal_bit  <= i_early_dir_bit;
            f_jal_step <= 6;
            p_jal_save :
            assert (early_ftq_idx == 0 && ftq_read_early.hist == f_jal_path &&
                    ftq_read_early.dir_hist == f_jal_dir);
          end
          6:
          if (i_hist_restore_arm == 4'b0100 && i_fetch_pc_path_bits[0] == f_jal_bit) begin
            f_jal_target <= i_fetch_pc_path_bits;
            f_jal_step   <= 7;
            p_jal_redirect :
            assert (o_lookup_hist == {f_jal_path[HIST_BITS-PATH_BITS-1:0], i_fetch_pc_path_bits} &&
                    o_lookup_dir_hist == {f_jal_dir[DIR_BITS-2:0], f_jal_bit});
          end
          7:
          if (i_commit_valid == 1 && i_commit_jal[0] && i_commit_cf[0] &&
                 i_commit_taken_cf[0] && !i_commit_jalr[0] && !i_commit_cond_branch[0] &&
                 i_commit_tag[0] == f_jal_tag && i_commit_target_bits[0] == f_jal_target)
            f_jal_step <= 8;
          8:
          if (i_hist_restore_arm == 4'b0001) begin
            p_jal_retired :
            assert (ftq_commit_ptr == 1 && !o_train_valid && !o_itt_train_valid &&
                    o_lookup_hist == HIST_BITS'(f_jal_target) &&
                    o_lookup_dir_hist == DIR_BITS'(f_jal_bit));
            c_jal_first : cover (!f_jal_slot && f_jal_bit && f_jal_path != 0);
            c_jal_second : cover (f_jal_slot && f_jal_bit && f_jal_path != 0);
          end
          default: ;
        endcase
      end
    end
  end
`endif
`endif

endmodule : tage_history
