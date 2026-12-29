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
 * Formal harness for the tagged F0 global-history direction override table
 * inside fetch_btb_2w (parameterized at BTB_INDEX_BITS=2, BIM_BITS=4 so both
 * banks hold 4 GHR rows and the full reset/invalidate scrub completes within
 * bounded model checking while induction proves unbounded safety invariants).
 *
 * Proves:
 *  - Locally registered folded GHR index/tag track i_ghr_hist_lo across
 *    arbitrary speculative history updates, redirects, and flushes.
 *  - Each bank looks up its own PC row XOR the registered history fold.
 *  - Training selects the bank, row, halfword and tag derived from the
 *    branch PC and the folds saved with that lookup.
 *  - Reset and i_invalidate_all immediately arm the scrub sweep, clear
 *    in-flight training stages, and force all BTB lookups to miss.
 *  - While scrubbing, both banks write zero, training writes are suppressed,
 *    and lookup direction equals the PC-only BTB counter.
 *  - Override never creates a BTB hit on a miss, never overrides a jump entry,
 *    preserves halfword target alignment, tier checks, and word-1 semantics,
 *    keeps the PC-only winner independent of GHR state, and activates only
 *    on strongly confident (2'b11 or 2'b00) tag+halfword matches.
 *  - In BMC (starting from reset), both distributed-RAM copies and the
 *    two-stage bypassed training pipeline match an independent golden shadow
 *    model (allocating weakly only when i_ghr_train_alloc is asserted and
 *    updating matching entries via 2-bit saturating counters).
 */
module fetch_ghr_dir_override_formal #(
    parameter bit INIT_RESET = 1'b0
) (
    input logic                       i_clk,
    input logic                       i_rst_in,
    input logic [riscv_pkg::XLEN-1:0] i_pc,
    input logic                       i_fetch_translation_active,
    input logic                       i_pc_is_cached,
    input logic                       i_ras_nonempty,
    input logic                       i_ras_top_is_cached,
    input logic [riscv_pkg::XLEN-2:0] i_ras_top_hw,
    input logic [               23:0] i_ghr_hist_lo,
    input logic                       i_ghr_train_valid,
    input logic [               10:1] i_ghr_train_pc,
    input logic [                1:0] i_ghr_train_idx_fold,
    input logic [                5:0] i_ghr_train_tag_fold,
    input logic                       i_ghr_train_taken,
    input logic                       i_ghr_train_alloc,
    input logic                       i_update,
    input logic [riscv_pkg::XLEN-1:0] i_update_pc,
    input logic [riscv_pkg::XLEN-2:0] i_update_target_hw,
    input logic                       i_update_taken,
    input logic                       i_update_compressed,
    input logic                       i_update_call,
    input logic                       i_update_return,
    input logic                       i_update_jump,
    input logic                       i_early_update_active,
    input logic [riscv_pkg::XLEN-1:0] i_early_update_pc,
    input logic                       i_early_update_taken,
    input logic [riscv_pkg::XLEN-1:0] i_late_update_pc,
    input logic                       i_late_update_taken,
    input logic                       i_late_update_keep_count,
    input logic                       i_invalidate_all
);

  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned BtbIndexBits = 2;
  localparam int unsigned BankIndexBits = BtbIndexBits - 1;
  localparam int unsigned BimBits = 4;
  localparam int unsigned EvenDirBits = BimBits - 2;  // 2 -> 4 entries/bank
  localparam int unsigned GhrEntries = 1 << EvenDirBits;
  localparam int unsigned GhrTagBits = 6;
  localparam int unsigned GhrHistBits = 24;
  localparam int unsigned TargetBits = riscv_pkg::PhysAddrBits;
  localparam int unsigned PayloadBits = (TargetBits - 1) + EvenDirBits + 5;

  typedef struct packed {
    logic                  valid;
    logic                  hw;
    logic [GhrTagBits-1:0] tag;
    logic [1:0]            ctr;
  } ref_ghr_entry_t;

  function automatic logic [EvenDirBits-1:0] ref_fold_idx(input logic [GhrHistBits-1:0] hist);
    ref_fold_idx = '0;
    for (int b = 0; b < GhrHistBits; b++) begin
      ref_fold_idx[b%EvenDirBits] = ref_fold_idx[b%EvenDirBits] ^ hist[b];
    end
  endfunction

  function automatic logic [GhrTagBits-1:0] ref_fold_tag(input logic [GhrHistBits-1:0] hist);
    logic [GhrTagBits-1:0] f6;
    logic [GhrTagBits-2:0] f5;
    f6 = '0;
    f5 = '0;
    for (int b = 0; b < GhrHistBits; b++) begin
      f6[b%GhrTagBits]     = f6[b%GhrTagBits] ^ hist[b];
      f5[b%(GhrTagBits-1)] = f5[b%(GhrTagBits-1)] ^ hist[b];
    end
    ref_fold_tag = f6 ^ {f5, 1'b0};
  endfunction

  function automatic logic [1:0] ref_sat_2b(input logic [1:0] c, input logic taken);
    if (taken) ref_sat_2b = (c == 2'b11) ? 2'b11 : (c + 2'b01);
    else ref_sat_2b = (c == 2'b00) ? 2'b00 : (c - 2'b01);
  endfunction

  logic f_past_valid = 1'b0;
  logic f_rst;
  assign f_rst = INIT_RESET ? (!f_past_valid || i_rst_in) : i_rst_in;

  logic [XLEN-1:0] ras_top;
  logic [XLEN-1:0] update_target;
  logic [BankIndexBits-1:0] pc_even_idx;
  logic [EvenDirBits-1:0] pc_even_dir_idx;
  logic [EvenDirBits-1:0] ras_even_dir_idx;
  logic ras_page_cross;

  assign ras_top = {i_ras_top_hw, 1'b0};
  assign update_target = {i_update_target_hw, 1'b0};
  assign pc_even_idx = i_pc[BtbIndexBits+1:3] + BankIndexBits'(i_pc[2]);
  assign pc_even_dir_idx = i_pc[BimBits:3] + EvenDirBits'(i_pc[2]);
  assign ras_even_dir_idx = ras_top[BimBits:3] + EvenDirBits'(ras_top[2]);
  assign ras_page_cross = &ras_top[11:2];

  logic [EvenDirBits-1:0] o_ghr_idx_fold;
  logic [GhrTagBits-1:0] o_ghr_tag_fold;
  logic o_taken;
  logic o_taken_steer;
  logic [1:0] o_taken_pos;
  logic [XLEN-1:0] o_target;
  logic o_target_page_cross;
  logic [EvenDirBits-1:0] o_target_even_dir_idx;
  logic o_compressed;
  logic o_is_call;
  logic o_is_return;
  logic o_is_call_raw;
  logic o_is_return_raw;
  logic o_is_jump;
  logic o_strong;
  logic o_base_taken;
  logic [1:0] o_base_pos;
  logic o_base_compressed;
  logic o_target_halfword;
  logic o_is_span;
  logic o_need_word1;
  logic o_target_is_cached;
  logic o_w0_hit;
  logic o_w1_hit;
  logic o_w0_taken;
  logic o_w0_sel;
  logic [XLEN-1:0] o_w1_target;
  logic [EvenDirBits-1:0] o_w1_even_dir_idx;
  logic o_w1_is_call;
  logic o_w1_is_return;
  logic o_w1_is_jump;
  logic o_w1_strong;
  logic o_w0_link_inc;
  logic o_w1_link_inc;
  logic o_w0_link_hw;
  logic o_w1_link_hw;

  fetch_btb_2w #(
      .XLEN(XLEN),
      .BTB_INDEX_BITS(BtbIndexBits),
      .BIM_BITS(BimBits)
  ) dut (
      .i_clk,
      .i_rst(f_rst),
      .i_pc,
      .i_pc_even_idx(pc_even_idx),
      .i_fetch_translation_active,
      .i_pc_is_cached,
      .i_ras_nonempty,
      .i_ras_top_is_cached,
      .i_ras_top(ras_top),
      .i_ras_page_cross(ras_page_cross),
      .i_ras_even_dir_idx(ras_even_dir_idx),
      .i_pc_even_dir_idx(pc_even_dir_idx),
      .i_ghr_hist_lo,
      .o_ghr_idx_fold,
      .o_ghr_tag_fold,
      .i_ghr_train_valid,
      .i_ghr_train_pc,
      .i_ghr_train_idx_fold,
      .i_ghr_train_tag_fold,
      .i_ghr_train_taken,
      .i_ghr_train_alloc,
      .o_taken,
      .o_taken_steer,
      .o_taken_pos,
      .o_target,
      .o_target_page_cross,
      .o_target_even_dir_idx,
      .o_compressed,
      .o_is_call,
      .o_is_return,
      .o_is_call_raw,
      .o_is_return_raw,
      .o_is_jump,
      .o_strong,
      .o_base_taken,
      .o_base_pos,
      .o_base_compressed,
      .o_target_halfword,
      .o_is_span,
      .o_need_word1,
      .o_target_is_cached,
      .o_w0_hit,
      .o_w1_hit,
      .o_w0_taken,
      .o_w0_sel,
      .o_w1_target,
      .o_w1_even_dir_idx,
      .o_w1_is_call,
      .o_w1_is_return,
      .o_w1_is_jump,
      .o_w1_strong,
      .o_w0_link_inc,
      .o_w1_link_inc,
      .o_w0_link_hw,
      .o_w1_link_hw,
      .i_update,
      .i_update_pc,
      .i_update_target(update_target),
      .i_update_taken,
      .i_update_compressed,
      .i_update_call,
      .i_update_return,
      .i_update_jump,
      .i_early_update_active,
      .i_early_update_pc,
      .i_early_update_taken,
      .i_late_update_pc,
      .i_late_update_taken,
      .i_late_update_keep_count,
      .i_invalidate_all
  );

  // Compare two arbitrary GHR states at the same PC and fast-BTB reads.
  // Induction starts with unconstrained RAMs, so equal reads are a premise
  // of the comparison, independent of the tag or direction selectors.
  if (!INIT_RESET) begin : gen_paired
    (* anyseq *) logic [23:0] other_hist;
    (* anyseq *) logic other_taken;
    logic other_base_taken;
    logic [1:0] other_base_pos;
    logic other_base_compressed;
    fetch_btb_2w #(
        .XLEN(XLEN),
        .BTB_INDEX_BITS(BtbIndexBits),
        .BIM_BITS(BimBits)
    ) other (
        .i_clk,
        .i_rst(f_rst),
        .i_pc,
        .i_pc_even_idx(pc_even_idx),
        .i_fetch_translation_active,
        .i_pc_is_cached,
        .i_ras_nonempty,
        .i_ras_top_is_cached,
        .i_ras_top(ras_top),
        .i_ras_page_cross(ras_page_cross),
        .i_ras_even_dir_idx(ras_even_dir_idx),
        .i_pc_even_dir_idx(pc_even_dir_idx),
        .i_ghr_hist_lo(other_hist),
        .o_ghr_idx_fold(),
        .o_ghr_tag_fold(),
        .i_ghr_train_valid,
        .i_ghr_train_pc,
        .i_ghr_train_idx_fold,
        .i_ghr_train_tag_fold,
        .i_ghr_train_taken(other_taken),
        .i_ghr_train_alloc,
        .o_taken(),
        .o_taken_steer(),
        .o_taken_pos(),
        .o_target(),
        .o_target_page_cross(),
        .o_target_even_dir_idx(),
        .o_compressed(),
        .o_is_call(),
        .o_is_return(),
        .o_is_call_raw(),
        .o_is_return_raw(),
        .o_is_jump(),
        .o_strong(),
        .o_base_taken(other_base_taken),
        .o_base_pos(other_base_pos),
        .o_base_compressed(other_base_compressed),
        .o_target_halfword(),
        .o_is_span(),
        .o_need_word1(),
        .o_target_is_cached(),
        .o_w0_hit(),
        .o_w1_hit(),
        .o_w0_taken(),
        .o_w0_sel(),
        .o_w1_target(),
        .o_w1_even_dir_idx(),
        .o_w1_is_call(),
        .o_w1_is_return(),
        .o_w1_is_jump(),
        .o_w1_strong(),
        .o_w0_link_inc(),
        .o_w1_link_inc(),
        .o_w0_link_hw(),
        .o_w1_link_hw(),
        .i_update,
        .i_update_pc,
        .i_update_target(update_target),
        .i_update_taken,
        .i_update_compressed,
        .i_update_call,
        .i_update_return,
        .i_update_jump,
        .i_early_update_active,
        .i_early_update_pc,
        .i_early_update_taken,
        .i_late_update_pc,
        .i_late_update_taken,
        .i_late_update_keep_count,
        .i_invalidate_all
    );

    logic [1:0] same_read;
    for (genvar b = 0; b < 2; b++) begin : gen_read
      assign same_read[b] = (dut.bank_valid_lookup[b] == other.bank_valid_lookup[b]) &&
          (dut.bank_tag_lookup[b] == other.bank_tag_lookup[b]) &&
          (dut.bank_payload_lookup[b] == other.bank_payload_lookup[b]) &&
          (dut.bank_counter_lookup[b] == other.bank_counter_lookup[b]);
    end
    always_comb begin
      p_paired_base_independent :
      assert (!(&same_read) || ({o_base_taken, o_base_pos, o_base_compressed} ==
          {other_base_taken, other_base_pos, other_base_compressed}));
    end
  end

  // Independent combinational golden model of bank_dir_taken for both banks.
  logic [1:0] ref_dir_taken;
  logic [1:0] ref_ghr_weak_match;
  logic [1:0] ref_ghr_strong_match;
  logic [1:0] ref_bank_is_jump;
  logic [1:0] ref_strong_nt;
  for (genvar b = 0; b < 2; b++) begin : gen_ref_dir
    ref_ghr_entry_t e;
    logic [EvenDirBits-1:0] row;
    logic [GhrTagBits-1:0] exp_tag;
    logic tag_hw_ok;
    assign e   = dut.ghr_rd_lookup[b];
    assign row = (b == 0) ? pc_even_dir_idx : i_pc[BimBits:3];
    always_comb begin
      p_lookup_row : assert (dut.ghr_lookup_idx[b] == (row ^ o_ghr_idx_fold));
    end
    assign exp_tag = i_pc[BimBits+GhrTagBits:BimBits+1] ^ GhrTagBits'(row) ^ o_ghr_tag_fold;
    assign ref_bank_is_jump[b] = dut.bank_payload_lookup[b][PayloadBits-1];
    assign tag_hw_ok = !dut.ghr_scrub_active_q && e.valid && (e.hw == dut.bank_hw_lookup[b]) &&
        (e.tag == exp_tag);
    assign ref_ghr_weak_match[b] = tag_hw_ok && !ref_bank_is_jump[b] && (e.ctr[1] != e.ctr[0]);
    assign ref_ghr_strong_match[b] = tag_hw_ok && (e.ctr[1] == e.ctr[0]);
    assign ref_strong_nt[b] = tag_hw_ok && e.ctr == 2'b00;
    assign ref_dir_taken[b] = (!ref_bank_is_jump[b] && ref_ghr_strong_match[b]) ?
        e.ctr[1] : dut.bank_counter_lookup[b][1];
  end

  // Disable every override in the reference calculation. A raw taken
  // first word wins before tier validation, even if the other word hits.
  logic ref_w0;
  logic ref_bank;
  logic ref_taken;
  assign ref_w0 = o_w0_hit && dut.bank_counter_lookup[i_pc[2]][1];
  assign ref_bank = ref_w0 ? i_pc[2] : !i_pc[2];
  assign ref_taken = dut.bank_same_tier[ref_bank] &&
      (ref_w0 || (o_w1_hit && dut.bank_counter_lookup[ref_bank][1]));

  // Architectural shadow model (active in INIT_RESET BMC/cover tasks) comparing
  // both distributed-RAM copies and the bypassed 2-stage training pipeline.
  ref_ghr_entry_t ram_shadow[2][GhrEntries];
  ref_ghr_entry_t arch_shadow[2][GhrEntries];
  logic prev_rst_q = 1'b1;
  logic prev_inv_q = 1'b0;
  logic [GhrHistBits-1:0] prev_hist_q = '0;
  logic [BimBits+GhrTagBits:1] prev_train_pc_q;
  logic [EvenDirBits-1:0] prev_train_idx_fold_q;
  logic [GhrTagBits-1:0] prev_train_tag_fold_q;
  logic prev_train_valid_q, prev_train_taken_q, prev_train_alloc_q;
  logic s1_ref_hit;
  ref_ghr_entry_t s1_ref_cur;
  ref_ghr_entry_t s1_ref_next;

  assign s1_ref_cur = arch_shadow[dut.ghr_s1_bank_q][dut.ghr_s1_idx_q];
  assign s1_ref_hit = s1_ref_cur.valid && (s1_ref_cur.hw == dut.ghr_s1_hw_q) &&
      (s1_ref_cur.tag == dut.ghr_s1_tag_q);
  always_comb begin
    s1_ref_next.valid = 1'b1;
    s1_ref_next.hw = dut.ghr_s1_hw_q;
    s1_ref_next.tag = dut.ghr_s1_tag_q;
    s1_ref_next.ctr = s1_ref_hit ?
        ref_sat_2b(s1_ref_cur.ctr, prev_train_taken_q) : (prev_train_taken_q ? 2'b10 : 2'b01);
  end

  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    prev_rst_q <= f_rst;
    prev_inv_q <= i_invalidate_all;
    prev_hist_q <= i_ghr_hist_lo;
    prev_train_pc_q <= i_ghr_train_pc;
    prev_train_idx_fold_q <= i_ghr_train_idx_fold;
    prev_train_tag_fold_q <= i_ghr_train_tag_fold;
    // A request on the last scrub edge is still discarded. Outcome and
    // allocation are sampled unconditionally, just like the key.
    prev_train_valid_q <= i_ghr_train_valid && !f_rst && !i_invalidate_all &&
        !dut.ghr_scrub_active_q;
    prev_train_taken_q <= i_ghr_train_taken;
    prev_train_alloc_q <= i_ghr_train_alloc;

    if (f_rst || i_invalidate_all) begin
      for (int b = 0; b < 2; b++) begin
        for (int i = 0; i < GhrEntries; i++) begin
          ram_shadow[b][i]  <= '0;
          arch_shadow[b][i] <= '0;
        end
      end
    end else if (!dut.ghr_scrub_active_q) begin
      if (dut.ghr_s2_we_q[0]) ram_shadow[0][dut.ghr_s2_idx_q] <= dut.ghr_s2_entry_q;
      if (dut.ghr_s2_we_q[1]) ram_shadow[1][dut.ghr_s2_idx_q] <= dut.ghr_s2_entry_q;
      if (prev_train_valid_q && (s1_ref_hit || prev_train_alloc_q)) begin
        arch_shadow[dut.ghr_s1_bank_q][dut.ghr_s1_idx_q] <= s1_ref_next;
      end
    end
  end

  // ===========================================================================
  // Unbounded Safety Properties (prove + bmc)
  // ===========================================================================
  always_comb begin
    // 1. Folded GHR checkpoint/restore consistency across all non-reset cycles.
    if (f_past_valid) begin
      if (prev_rst_q) begin
        p_rst_clears_ghr_fold : assert ((o_ghr_idx_fold == '0) && (o_ghr_tag_fold == '0));
      end else begin
        p_ghr_fold_tracks_hist :
        assert ((o_ghr_idx_fold == ref_fold_idx(
            prev_hist_q
        )) && (o_ghr_tag_fold == ref_fold_tag(
            prev_hist_q
        )));
      end

      // Check the captured request independently of the table updates.
      p_train_valid : assert (dut.ghr_s1_valid_q == prev_train_valid_q);
      p_train_taken : assert (dut.ghr_s1_taken_q == prev_train_taken_q);
      p_train_alloc : assert (dut.ghr_s1_alloc_q == prev_train_alloc_q);
      // Check the key before using it to address the training shadow.
      p_train_bank_hw : assert ({dut.ghr_s1_bank_q, dut.ghr_s1_hw_q} == prev_train_pc_q[2:1]);
      p_train_row :
      assert (dut.ghr_s1_idx_q == (prev_train_pc_q[BimBits:3] ^ prev_train_idx_fold_q));
      p_train_tag :
      assert (dut.ghr_s1_tag_q == (prev_train_pc_q[BimBits+GhrTagBits:BimBits+1] ^
              GhrTagBits'(prev_train_pc_q[BimBits:3]) ^ prev_train_tag_fold_q));

      // 2. Reset or i_invalidate_all arms scrub, clears pipe, and blocks hits.
      if (prev_rst_q || prev_inv_q) begin
        p_rst_or_inv_arms_scrub :
        assert (dut.ghr_scrub_active_q && (dut.ghr_scrub_idx_q == '0) && !dut.ghr_s1_valid_q &&
                (dut.ghr_s2_we_q == 2'b00) && !o_taken && !o_w0_hit && !o_w1_hit);
      end
    end

    // 3. Scrub clears both RAM banks to zero and suppresses overrides.
    p_scrub_ram_and_no_override :
    assert (!dut.ghr_scrub_active_q ||
            ((dut.ghr_ram_we == 2'b11) && (dut.ghr_ram_wdata == '0) &&
             (dut.bank_dir_taken[0] == dut.bank_counter_lookup[0][1]) &&
             (dut.bank_dir_taken[1] == dut.bank_counter_lookup[1][1])));

    // 4. Override never fabricates a hit on a BTB miss or breaks steer/span.
    p_no_override_on_btb_miss :
    assert ((!o_taken || (o_w0_hit || o_w1_hit)) && (!o_w0_taken || o_w0_hit) &&
            (o_taken_steer == (o_taken && !o_is_span)));

    // 5. Jump entries never accept a GHR direction override.
    p_no_override_on_jump :
    assert ((!ref_bank_is_jump[0] || (dut.bank_dir_taken[0] == dut.bank_counter_lookup[0][1])) &&
            (!ref_bank_is_jump[1] || (dut.bank_dir_taken[1] == dut.bank_counter_lookup[1][1])));

    // 6. Strong-only tagged override matches independent golden formula.
    p_strong_only_override_exact : assert (dut.bank_dir_taken == ref_dir_taken);

    // 7. Taken target alignment, tier match, and word-1 contract stay intact.
    p_target_tier_and_word1_safe :
    assert ((!o_taken || (!o_target[0] &&
                          (i_fetch_translation_active ||
                           (o_target_is_cached == i_pc_is_cached)))) &&
            (o_need_word1 == (o_taken && !o_is_span &&
                              (o_taken_pos[1] || (o_taken_pos == 2'd1 && !o_compressed)))));

    // 8. PC-only base direction output stays independent of GHR overrides.
    p_base_taken_is_pc_only :
    assert ((o_base_taken == ref_taken) &&
            (o_base_pos == {!ref_w0, dut.bank_hw_lookup[ref_bank]}) &&
            (o_base_compressed == dut.bank_is_comp[ref_bank]));
  end

  // ===========================================================================
  // Reset-Reachable Architectural Shadow & Bypass Proof (bmc) + Covers (cover)
  // ===========================================================================
  if (INIT_RESET) begin : gen_bmc_and_cover
    always_comb begin
      if (f_past_valid) begin
        // Training stages stay empty throughout the entire scrub sweep.
        p_bmc_scrub_blocks_train_pipe :
        assert (!dut.ghr_scrub_active_q || (!dut.ghr_s1_valid_q && (dut.ghr_s2_we_q == 2'b00)));

        // After scrub completes, both RAM copies and the 1-cycle training
        // bypass match the exact architectural shadow model.
        if (!dut.ghr_scrub_active_q) begin
          p_bmc_lookup_ram_matches_shadow :
          assert ((dut.ghr_rd_lookup[0] == ram_shadow[0][dut.ghr_lookup_idx[0]]) &&
                  (dut.ghr_rd_lookup[1] == ram_shadow[1][dut.ghr_lookup_idx[1]]));
          p_bmc_train_bypass_matches_arch :
          assert (!prev_train_valid_q || (dut.ghr_s1_cur == s1_ref_cur));
          p_bmc_no_alloc_without_alloc_flag :
          assert (!(prev_train_valid_q && !s1_ref_hit && !prev_train_alloc_q) ||
                  !dut.ghr_s1_do_write);
        end
      end
    end

    always @(posedge i_clk) begin
      if (f_past_valid && !f_rst) begin
        c_scrub_completes : cover (!dut.ghr_scrub_active_q);
        c_override_flips_nt_to_t :
        cover (!dut.ghr_scrub_active_q && o_taken && !o_base_taken && !o_is_jump);
        c_override_flips_t_to_nt :
        cover (!dut.ghr_scrub_active_q && !o_taken && o_base_taken && ref_strong_nt[ref_bank]);
        c_weak_does_not_override : cover (|ref_ghr_weak_match);
        c_train_bypass_promotes_to_strong :
        cover (!dut.ghr_scrub_active_q && dut.ghr_s1_valid_q && dut.ghr_s1_bypass &&
               dut.ghr_s1_hit && (dut.ghr_s1_next.ctr[1] == dut.ghr_s1_next.ctr[0]));
        c_jump_ignores_strong_ghr :
        cover (o_taken && o_is_jump && ref_strong_nt[dut.sel_bank1] &&
               (o_taken_pos[1] ? o_w1_hit : o_w0_hit));
        c_invalidate_rearms_scrub_after_active :
        cover (!dut.ghr_scrub_active_q && i_invalidate_all);
      end
    end
  end

endmodule : fetch_ghr_dir_override_formal
