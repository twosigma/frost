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
 * Two-bank direct-mapped branch target buffer for decoupled 64-bit fetch
 * windows: 256 entries by default, split into even (PC[2]=0) and odd (PC[2]=1)
 * word banks of 128 entries each. BTB_INDEX_BITS = 9 doubles both, so words
 * 2 KiB apart share an entry instead of words 1 KiB apart.
 *
 * A single lookup inspects both adjacent words W = i_pc[XLEN-1:2] and W+1 in
 * parallel: the odd bank reads i_pc[BTB_INDEX_BITS+1:3] and the even bank
 * reads the caller's precomputed even-word row index i_pc_even_idx, avoiding
 * an incrementer on the lookup address path. Tags include PC[1] so lower and
 * upper halfwords never alias. Hits in W require tag_hw >= i_pc[1]; hits in
 * W+1 are suppressed at the wrap boundary where (W+1) enters a new tag block,
 * allowing both words to compare against i_pc's upper tag bits and reconstruct
 * their target's upper region from i_pc.
 *
 * Word W has priority over W+1 when both predict taken. A predicted-taken
 * non-compressed entry at W+1's upper halfword (position 3) flags o_is_span.
 * IF steps to W+2 for the upper halfword and steers to the predicted target
 * on the tail request's launch, or on acceptance of a collapsed response.
 *
 * Training updates one bank per cycle using parallel early and late counter
 * read-modify-write paths, using two-bit saturating-counter update
 * rules and a target region check. Only taken updates allocate new entries.
 * When the target stays in the branch's 2^PhysAddrBits-byte region (4 GiB at
 * default width), a not-taken update steps a matching entry's counter down
 * and leaves another branch's entry untouched on a tag miss. Any update,
 * taken or not taken, whose target lies in another region clears the indexed
 * row's valid bit without comparing the tag, which can evict an aliasing
 * branch. A late update with
 * i_late_update_keep_count installs an entry without strengthening it: a
 * matching entry that predicts taken keeps its counter, and any other entry is
 * written weakly taken. Reset or i_invalidate_all clears all valid bits
 * synchronously.
 *
 * A tagged global-history direction override table (2 banks x 2^(BIM_BITS-2)
 * entries; 512 entries by default, 6-bit tag + halfword + 2-bit saturating
 * counter) indexes beside the fast BTB using locally registered 24-bit folded
 * global direction history. Entries allocate weakly on TAGE-qualified PD
 * direction redirects, update matching entries on PD accept through a
 * two-stage bypassed pipeline, and override conditional (non-jump) BTB
 * direction only when strongly confident (2'b11 or 2'b00). Reset or
 * i_invalidate_all sweeps both banks to invalid while suppressing overrides
 * and training writes.
 */
module fetch_btb_2w #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned BTB_INDEX_BITS = 8,  // 256 total entries (128 per bank)
    parameter int unsigned BIM_BITS = riscv_pkg::BpDirIdxBits
) (
    input logic i_clk,
    input logic i_rst,

    // F0 dual-word lookup
    input logic [XLEN-1:0] i_pc,
    // Precomputed even-bank index: i_pc[BTB_INDEX_BITS+1:3] + i_pc[2].
    input logic [BTB_INDEX_BITS-2:0] i_pc_even_idx,
    // Parallel tier-check and RAS target inputs evaluated alongside tag compare.
    input logic i_fetch_translation_active,
    input logic i_pc_is_cached,
    input logic i_ras_nonempty,
    input logic i_ras_top_is_cached,
    input logic [XLEN-1:0] i_ras_top,
    input logic i_ras_page_cross,  // &i_ras_top[11:2]
    input logic [BIM_BITS-3:0] i_ras_even_dir_idx,
    // Precomputed even-word 256-entry direction index: i_pc[BIM_BITS:3] + i_pc[2].
    input logic [BIM_BITS-3:0] i_pc_even_dir_idx = '0,
    // Speculative global direction history (24 newest bits from tage_history)
    // registered locally into folded index/tag flops for zero-depth F0 lookup.
    input logic [23:0] i_ghr_hist_lo = '0,
    output logic [BIM_BITS-3:0] o_ghr_idx_fold,
    output logic [5:0] o_ghr_tag_fold,

    // PD-stage training port for the tagged F0 GHR direction override table.
    input logic                i_ghr_train_valid = 1'b0,
    input logic [BIM_BITS+6:1] i_ghr_train_pc = '0,
    input logic [BIM_BITS-3:0] i_ghr_train_idx_fold = '0,
    input logic [         5:0] i_ghr_train_tag_fold = '0,
    input logic                i_ghr_train_taken = 1'b0,
    input logic                i_ghr_train_alloc = 1'b0,

    // Winning predicted-taken result across words W and W+1 (W has priority)
    output logic                o_taken,
    output logic                o_taken_steer,          // o_taken && !o_is_span
    output logic [         1:0] o_taken_pos,            // {word_in_win, halfword}: 0..3
    output logic [    XLEN-1:0] o_target,
    output logic                o_target_page_cross,    // &o_target[11:2]
    output logic [BIM_BITS-3:0] o_target_even_dir_idx,
    output logic                o_compressed,
    output logic                o_is_call,
    output logic                o_is_return,
    output logic                o_is_call_raw,          // bank-selected, unqualified by o_taken
    output logic                o_is_return_raw,        // bank-selected, unqualified by o_taken
    output logic                o_is_jump,
    output logic                o_strong,
    // PC-only prediction for the TAGE alternate, independent of steering.
    output logic                o_base_taken,
    output logic [         1:0] o_base_pos,
    output logic                o_base_compressed,
    output logic                o_target_halfword,      // stored target bit 1 (halfword-aligned)
    output logic                o_is_span,              // 32-bit branch at W+1 hi half (pos 3)
    output logic                o_need_word1,           // non-spanning hit requiring W+1
    output logic                o_target_is_cached,
    output logic                o_w0_hit,
    output logic                o_w1_hit,
    output logic                o_w0_taken,
    output logic                o_w0_sel,
    output logic [    XLEN-1:0] o_w1_target,
    output logic [BIM_BITS-3:0] o_w1_even_dir_idx,
    output logic                o_w1_is_call,
    output logic                o_w1_is_return,
    output logic                o_w1_is_jump,
    output logic                o_w1_strong,
    output logic                o_w0_link_inc,
    output logic                o_w1_link_inc,
    output logic                o_w0_link_hw,
    output logic                o_w1_link_hw,

    // Selected training update (at most one per cycle)
    input logic            i_update,
    input logic [XLEN-1:0] i_update_pc,
    input logic [XLEN-1:0] i_update_target,
    input logic            i_update_taken,
    input logic            i_update_compressed,
    input logic            i_update_call,
    input logic            i_update_return,
    input logic            i_update_jump = 1'b0,

    // Parallel early/late counter RMW candidates
    input logic            i_early_update_active,
    input logic [XLEN-1:0] i_early_update_pc,
    input logic            i_early_update_taken,
    input logic [XLEN-1:0] i_late_update_pc,
    input logic            i_late_update_taken,
    // The late update installs a correct return or JAL. An entry that predicts
    // taken keeps its counter, because a strong jump means repeated recovery.
    input logic            i_late_update_keep_count = 1'b0,

    // Invalidate every entry (wins over same-cycle update)
    input logic i_invalidate_all
);

  localparam int unsigned BankIndexBits = BTB_INDEX_BITS - 1;
  localparam int unsigned BankEntries = 1 << BankIndexBits;
  localparam int unsigned EvenDirBits = BIM_BITS - 2;
  localparam int unsigned UpperTagBits = XLEN - BTB_INDEX_BITS - 2;  // PC[63:10] by default
  localparam int unsigned TagBits = UpperTagBits + 1;  // {upper, PC[1]}
  localparam int unsigned TargetBits = riscv_pkg::PhysAddrBits;
  // {jump, target[TargetBits-1:1], target_even_dir_idx, target_is_cached, comp, call, ret}
  localparam int unsigned PayloadBits = (TargetBits - 1) + EvenDirBits + 5;

  localparam logic [1:0] StronglyNotTaken = 2'b00;
  localparam logic [1:0] WeaklyNotTaken = 2'b01;
  localparam logic [1:0] WeaklyTaken = 2'b10;
  localparam logic [1:0] StronglyTaken = 2'b11;

  // Tagged F0 GHR direction override table (2 banks x 256 entries, 6-bit tag
  // + halfword bit + 2-bit saturating counter = 10 bits/entry). Overrides
  // conditional BTB entries on a tag hit; allocates only on PD direction
  // redirects and updates matching entries at PD accept.
  localparam int unsigned GhrHistBits = 24;
  localparam int unsigned GhrTagBits = 6;
  localparam int unsigned GhrEntryBits = 1 + 1 + GhrTagBits + 2;

  typedef struct packed {
    logic                  valid;
    logic                  hw;
    logic [GhrTagBits-1:0] tag;
    logic [1:0]            ctr;
  } ghr_entry_t;

  function automatic logic [EvenDirBits-1:0] fold_ghr_idx(input logic [GhrHistBits-1:0] hist);
    fold_ghr_idx = '0;
    for (int b = 0; b < GhrHistBits; b++) begin
      fold_ghr_idx[b%EvenDirBits] = fold_ghr_idx[b%EvenDirBits] ^ hist[b];
    end
  endfunction

  function automatic logic [GhrTagBits-1:0] fold_ghr_tag(input logic [GhrHistBits-1:0] hist);
    logic [GhrTagBits-1:0] f6;
    logic [GhrTagBits-2:0] f5;
    f6 = '0;
    f5 = '0;
    for (int b = 0; b < GhrHistBits; b++) begin
      f6[b%GhrTagBits]     = f6[b%GhrTagBits] ^ hist[b];
      f5[b%(GhrTagBits-1)] = f5[b%(GhrTagBits-1)] ^ hist[b];
    end
    fold_ghr_tag = f6 ^ {f5, 1'b0};
  endfunction

  function automatic logic [1:0] sat_update_2b(input logic [1:0] c, input logic taken);
    if (taken) sat_update_2b = (c == StronglyTaken) ? StronglyTaken : (c + 2'b01);
    else sat_update_2b = (c == StronglyNotTaken) ? StronglyNotTaken : (c - 2'b01);
  endfunction

  (* max_fanout = 32 *) logic [EvenDirBits-1:0] ghr_idx_fold_q;
  (* max_fanout = 32 *) logic [GhrTagBits-1:0] ghr_tag_fold_q;
  logic ghr_scrub_active_q;
  logic [EvenDirBits-1:0] ghr_scrub_idx_q;
  logic ghr_s1_valid_q;
  logic ghr_s1_bank_q;
  logic [EvenDirBits-1:0] ghr_s1_idx_q;
  logic ghr_s1_hw_q;
  logic [GhrTagBits-1:0] ghr_s1_tag_q;
  logic ghr_s1_taken_q;
  logic ghr_s1_alloc_q;
  logic [1:0] ghr_s2_we_q;
  logic [EvenDirBits-1:0] ghr_s2_idx_q;
  logic [GhrEntryBits-1:0] ghr_s2_entry_q;
  logic [1:0] ghr_ram_we;
  logic [EvenDirBits-1:0] ghr_ram_waddr;
  logic [GhrEntryBits-1:0] ghr_ram_wdata;

  assign o_ghr_idx_fold = ghr_idx_fold_q;
  assign o_ghr_tag_fold = ghr_tag_fold_q;
  assign ghr_ram_we     = ghr_scrub_active_q ? 2'b11 : ghr_s2_we_q;
  assign ghr_ram_waddr  = ghr_scrub_active_q ? ghr_scrub_idx_q : ghr_s2_idx_q;
  assign ghr_ram_wdata  = ghr_scrub_active_q ? '0 : ghr_s2_entry_q;

  // F0 lookup addresses and expected tags for the two word banks.
  // Keep lookup indices, expected tags, and RAM read outputs as explicit
  // boundaries so synthesis packs each stage into one LUT level.
  logic [EvenDirBits-1:0] ghr_bank_row[2];
  (* keep = "true" *) logic [EvenDirBits-1:0] ghr_lookup_idx[2];
  (* keep = "true" *) logic [GhrTagBits-1:0] ghr_exp_tag[2];
  (* keep = "true" *) logic [GhrEntryBits-1:0] ghr_rd_lookup[2];
  logic [GhrEntryBits-1:0] ghr_rd_upd[2];

  assign ghr_bank_row[0] = i_pc_even_dir_idx;
  assign ghr_bank_row[1] = i_pc[BIM_BITS:3];
  for (genvar b = 0; b < 2; b++) begin : gen_ghr_bank
    assign ghr_lookup_idx[b] = ghr_bank_row[b] ^ ghr_idx_fold_q;
    assign ghr_exp_tag[b] =
        i_pc[BIM_BITS+GhrTagBits:BIM_BITS+1] ^ GhrTagBits'(ghr_bank_row[b]) ^ ghr_tag_fold_q;

    sdp_dist_ram #(
        .ADDR_WIDTH(EvenDirBits),
        .DATA_WIDTH(GhrEntryBits)
    ) u_ghr_lookup (
        .i_clk,
        .i_write_enable(ghr_ram_we[b]),
        .i_write_address(ghr_ram_waddr),
        .i_write_data(ghr_ram_wdata),
        .i_read_address(ghr_lookup_idx[b]),
        .o_read_data(ghr_rd_lookup[b])
    );

    sdp_dist_ram #(
        .ADDR_WIDTH(EvenDirBits),
        .DATA_WIDTH(GhrEntryBits)
    ) u_ghr_upd (
        .i_clk,
        .i_write_enable(ghr_ram_we[b]),
        .i_write_address(ghr_ram_waddr),
        .i_write_data(ghr_ram_wdata),
        .i_read_address(ghr_s1_idx_q),
        .o_read_data(ghr_rd_upd[b])
    );
  end

  // Two-stage pipelined training for the tagged F0 GHR override table.
  logic [EvenDirBits-1:0] ghr_train_row;
  logic [EvenDirBits-1:0] ghr_train_idx_comb;
  logic [ GhrTagBits-1:0] ghr_train_tag_comb;
  assign ghr_train_row = i_ghr_train_pc[BIM_BITS:3];
  assign ghr_train_idx_comb = ghr_train_row ^ i_ghr_train_idx_fold;
  assign ghr_train_tag_comb =
      i_ghr_train_pc[BIM_BITS+GhrTagBits:BIM_BITS+1] ^ GhrTagBits'(ghr_train_row) ^
      i_ghr_train_tag_fold;

  ghr_entry_t ghr_s1_cur;
  logic ghr_s1_bypass;
  logic ghr_s1_hit;
  logic ghr_s1_do_write;
  ghr_entry_t ghr_s1_next;
  assign ghr_s1_bypass = ghr_s2_we_q[ghr_s1_bank_q] && (ghr_s2_idx_q == ghr_s1_idx_q);
  assign ghr_s1_cur = ghr_s1_bypass ? ghr_s2_entry_q :
      (ghr_s1_bank_q ? ghr_rd_upd[1] : ghr_rd_upd[0]);
  assign ghr_s1_hit = ghr_s1_cur.valid && (ghr_s1_cur.hw == ghr_s1_hw_q) &&
      (ghr_s1_cur.tag == ghr_s1_tag_q);
  assign ghr_s1_do_write = ghr_s1_valid_q && (ghr_s1_hit || ghr_s1_alloc_q);
  always_comb begin
    ghr_s1_next.valid = 1'b1;
    ghr_s1_next.hw = ghr_s1_hw_q;
    ghr_s1_next.tag = ghr_s1_tag_q;
    ghr_s1_next.ctr = ghr_s1_hit ? sat_update_2b(ghr_s1_cur.ctr, ghr_s1_taken_q) :
        (ghr_s1_taken_q ? WeaklyTaken : WeaklyNotTaken);
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ghr_idx_fold_q     <= '0;
      ghr_tag_fold_q     <= '0;
      ghr_scrub_active_q <= 1'b1;
      ghr_scrub_idx_q    <= '0;
      ghr_s1_valid_q     <= 1'b0;
      ghr_s2_we_q        <= 2'b00;
    end else begin
      ghr_idx_fold_q <= fold_ghr_idx(i_ghr_hist_lo);
      ghr_tag_fold_q <= fold_ghr_tag(i_ghr_hist_lo);
      if (i_invalidate_all) begin
        ghr_scrub_active_q <= 1'b1;
        ghr_scrub_idx_q    <= '0;
        ghr_s1_valid_q     <= 1'b0;
        ghr_s2_we_q        <= 2'b00;
      end else if (ghr_scrub_active_q) begin
        if (&ghr_scrub_idx_q) ghr_scrub_active_q <= 1'b0;
        ghr_scrub_idx_q <= ghr_scrub_idx_q + EvenDirBits'(1);
        ghr_s1_valid_q  <= 1'b0;
        ghr_s2_we_q     <= 2'b00;
      end else begin
        ghr_s1_valid_q <= i_ghr_train_valid;
        ghr_s2_we_q[0] <= ghr_s1_do_write && !ghr_s1_bank_q;
        ghr_s2_we_q[1] <= ghr_s1_do_write && ghr_s1_bank_q;
      end
    end
    ghr_s1_bank_q  <= i_ghr_train_pc[2];
    ghr_s1_idx_q   <= ghr_train_idx_comb;
    ghr_s1_hw_q    <= i_ghr_train_pc[1];
    ghr_s1_tag_q   <= ghr_train_tag_comb;
    ghr_s1_taken_q <= i_ghr_train_taken;
    ghr_s1_alloc_q <= i_ghr_train_alloc;
    ghr_s2_idx_q   <= ghr_s1_idx_q;
    ghr_s2_entry_q <= ghr_s1_next;
  end

  // Per-bank valid bits in FFs for single-cycle reset and invalidation.
  logic btb_valid[2][BankEntries];

  // Lookup indices and upper tag
  logic [BankIndexBits-1:0] bank_lookup_idx[2];
  logic [UpperTagBits-1:0] lookup_upper_tag;
  assign bank_lookup_idx[0] = i_pc_even_idx;
  assign bank_lookup_idx[1] = i_pc[BTB_INDEX_BITS+1:3];
  assign lookup_upper_tag   = i_pc[XLEN-1:BTB_INDEX_BITS+2];

  // Update indices, banks, and tags
  logic update_bank;
  logic [BankIndexBits-1:0] update_idx;
  logic [TagBits-1:0] update_tag;
  assign update_bank = i_update_pc[2];
  assign update_idx  = i_update_pc[BTB_INDEX_BITS+1:3];
  assign update_tag  = {i_update_pc[XLEN-1:BTB_INDEX_BITS+2], i_update_pc[1]};

  logic early_bank;
  logic [BankIndexBits-1:0] early_idx;
  logic [TagBits-1:0] early_tag;
  assign early_bank = i_early_update_pc[2];
  assign early_idx  = i_early_update_pc[BTB_INDEX_BITS+1:3];
  assign early_tag  = {i_early_update_pc[XLEN-1:BTB_INDEX_BITS+2], i_early_update_pc[1]};

  logic late_bank;
  logic [BankIndexBits-1:0] late_idx;
  logic [TagBits-1:0] late_tag;
  assign late_bank = i_late_update_pc[2];
  assign late_idx  = i_late_update_pc[BTB_INDEX_BITS+1:3];
  assign late_tag  = {i_late_update_pc[XLEN-1:BTB_INDEX_BITS+2], i_late_update_pc[1]};

  logic update_region_ok;
  logic [PayloadBits-1:0] update_payload;
  assign update_region_ok = i_update_target[XLEN-1:TargetBits] == i_update_pc[XLEN-1:TargetBits];

  // Counter next-state wires (declared before RAM instances)
  logic [1:0] next_counter;
  logic [1:0] early_next_counter;
  (* keep = "true" *) logic [1:0] late_next_counter;

  logic update_target_is_cached;
  logic [EvenDirBits-1:0] update_target_even_dir_idx;
  assign update_target_is_cached = riscv_pkg::pma_cached_ok(i_update_target);
  assign update_target_even_dir_idx =
      i_update_target[BIM_BITS:3] + EvenDirBits'(i_update_target[2]);

  assign update_payload = {
    i_update_jump,
    i_update_target[TargetBits-1:1],
    update_target_even_dir_idx,
    update_target_is_cached,
    i_update_compressed,
    i_update_call,
    i_update_return
  };

  // Per-bank RAM read outputs
  logic [TagBits-1:0] bank_tag_lookup[2];
  logic [TagBits-1:0] bank_tag_late[2];
  logic [TagBits-1:0] bank_tag_early[2];
  logic [PayloadBits-1:0] bank_payload_lookup[2];
  logic [1:0] bank_counter_lookup[2];
  logic [1:0] bank_counter_late[2];
  logic [1:0] bank_counter_early[2];

  for (genvar b = 0; b < 2; b++) begin : gen_bank
    logic bank_we;
    logic bank_tag_payload_we;
    assign bank_we = i_update && (update_bank == 1'(b));
    // Allocate or rewrite tag and payload only on taken updates. A not-taken
    // hit already matches the stored tag and payload, and a same-region
    // not-taken miss leaves the resident entry intact (an out-of-region
    // update still clears btb_valid at the indexed row without tag compare).
    assign bank_tag_payload_we = bank_we && i_update_taken;

    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(TagBits)
    ) u_tag_lookup (
        .i_clk,
        .i_write_enable(bank_tag_payload_we),
        .i_write_address(update_idx),
        .i_write_data(update_tag),
        .i_read_address(bank_lookup_idx[b]),
        .o_read_data(bank_tag_lookup[b])
    );

    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(TagBits)
    ) u_tag_late (
        .i_clk,
        .i_write_enable(bank_tag_payload_we),
        .i_write_address(update_idx),
        .i_write_data(update_tag),
        .i_read_address(late_idx),
        .o_read_data(bank_tag_late[b])
    );

    (* dont_touch = "yes" *)
    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(TagBits)
    ) u_tag_early (
        .i_clk,
        .i_write_enable(bank_tag_payload_we),
        .i_write_address(update_idx),
        .i_write_data(update_tag),
        .i_read_address(early_idx),
        .o_read_data(bank_tag_early[b])
    );

    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(PayloadBits)
    ) u_payload_lookup (
        .i_clk,
        .i_write_enable(bank_tag_payload_we),
        .i_write_address(update_idx),
        .i_write_data(update_payload),
        .i_read_address(bank_lookup_idx[b]),
        .o_read_data(bank_payload_lookup[b])
    );

    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(2)
    ) u_counter_lookup (
        .i_clk,
        .i_write_enable(bank_we),
        .i_write_address(update_idx),
        .i_write_data(next_counter),
        .i_read_address(bank_lookup_idx[b]),
        .o_read_data(bank_counter_lookup[b])
    );

    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(2)
    ) u_counter_late (
        .i_clk,
        .i_write_enable(bank_we),
        .i_write_address(update_idx),
        .i_write_data(next_counter),
        .i_read_address(late_idx),
        .o_read_data(bank_counter_late[b])
    );

    (* dont_touch = "yes" *)
    sdp_dist_ram #(
        .ADDR_WIDTH(BankIndexBits),
        .DATA_WIDTH(2)
    ) u_counter_early (
        .i_clk,
        .i_write_enable(bank_we),
        .i_write_address(update_idx),
        .i_write_data(next_counter),
        .i_read_address(early_idx),
        .o_read_data(bank_counter_early[b])
    );
  end

  // ===========================================================================
  // Combinational Dual-Word Lookup
  // ===========================================================================
  // Compare each bank's upper tag in 3-bit groups (6 inputs per leaf) reduced
  // in a balanced two-level tree to keep lookup depth shallow.
  localparam int unsigned TagCompareChunkBits = 3;
  localparam int unsigned UpperCompareChunks =
      (UpperTagBits + TagCompareChunkBits - 1) / TagCompareChunkBits;
  localparam int unsigned UpperReduceGroupBits = 6;
  localparam int unsigned UpperReduceGroups =
      (UpperCompareChunks + UpperReduceGroupBits - 1) / UpperReduceGroupBits;
  (* keep = "true" *)logic [1:0][UpperCompareChunks-1:0] bank_upper_eq_l1;
  (* keep = "true" *)logic [1:0][ UpperReduceGroups-1:0] bank_upper_eq_l2;
  for (genvar b = 0; b < 2; b++) begin : gen_bank_cmp
    for (genvar chunk = 0; chunk < UpperCompareChunks; chunk++) begin : gen_chunk
      localparam int unsigned FirstBit = chunk * TagCompareChunkBits;
      localparam int unsigned ChunkWidth =
          (UpperTagBits - FirstBit < TagCompareChunkBits) ?
          (UpperTagBits - FirstBit) : TagCompareChunkBits;
      assign bank_upper_eq_l1[b][chunk] =
          bank_tag_lookup[b][1+FirstBit+:ChunkWidth] == lookup_upper_tag[FirstBit+:ChunkWidth];
    end
    for (genvar grp = 0; grp < UpperReduceGroups; grp++) begin : gen_grp
      localparam int unsigned FirstChunk = grp * UpperReduceGroupBits;
      localparam int unsigned GroupWidth =
          (UpperCompareChunks - FirstChunk < UpperReduceGroupBits) ?
          (UpperCompareChunks - FirstChunk) : UpperReduceGroupBits;
      assign bank_upper_eq_l2[b][grp] = &bank_upper_eq_l1[b][FirstChunk+:GroupWidth];
    end
  end

  (* keep = "true" *) logic [1:0] bank_valid_lookup;
  logic [1:0] bank_hw_lookup;
  logic [1:0] bank_is_ret;
  logic [1:0] bank_is_call;
  logic [1:0] bank_is_comp;
  logic [1:0] bank_tgt_cached;
  logic [1:0] bank_tgt_halfword;
  logic [1:0] bank_use_ras;
  logic [1:0] bank_eff_cached;
  (* keep = "true" *) logic [1:0] bank_same_tier;
  logic [1:0] bank_w0_elig;
  logic [1:0] bank_is_span;
  logic [XLEN-1:0] bank_eff_target[2];
  logic [1:0] bank_eff_page_cross;
  logic [EvenDirBits-1:0] bank_eff_even_dir[2];

  for (genvar b = 0; b < 2; b++) begin : gen_bank_meta
    assign bank_valid_lookup[b] = btb_valid[b][bank_lookup_idx[b]];
    assign bank_hw_lookup[b] = bank_tag_lookup[b][0];
    assign bank_is_ret[b] = bank_payload_lookup[b][0];
    assign bank_is_call[b] = bank_payload_lookup[b][1];
    assign bank_is_comp[b] = bank_payload_lookup[b][2];
    assign bank_tgt_cached[b] = bank_payload_lookup[b][3];
    // Read stored target[1] directly from payload RAM so conditional entry
    // policy stays off the RAS target mux.
    assign bank_tgt_halfword[b] = bank_payload_lookup[b][4+EvenDirBits];
    assign bank_use_ras[b] = bank_is_ret[b] && i_ras_nonempty;
    assign bank_eff_cached[b] = bank_use_ras[b] ? i_ras_top_is_cached : bank_tgt_cached[b];
    // Evaluate tier match directly from its 6 scalar inputs in one LUT6 rather
    // than routing through high-fanout bank_use_ras[b].
    assign bank_same_tier[b]    = i_fetch_translation_active ||
        (((bank_is_ret[b] && i_ras_nonempty) ? i_ras_top_is_cached : bank_tgt_cached[b]) ==
         i_pc_is_cached);
    assign bank_w0_elig[b] = !i_pc[1] || bank_hw_lookup[b];
    assign bank_is_span[b] = bank_hw_lookup[b] && !bank_is_comp[b];
    assign bank_eff_target[b]   = bank_use_ras[b] ?
        i_ras_top :
        {i_pc[XLEN-1:TargetBits], bank_payload_lookup[b][PayloadBits-2:4+EvenDirBits], 1'b0};
    assign bank_eff_even_dir[b] = bank_use_ras[b] ?
        i_ras_even_dir_idx : bank_payload_lookup[b][4+:EvenDirBits];
    // The page-end test of bank_eff_target[b], in parallel with the tag
    // compare: the stored target's bits 11:2 sit just above its bit 1.
    assign bank_eff_page_cross[b] = bank_use_ras[b] ?
        i_ras_page_cross : (&bank_payload_lookup[b][4+EvenDirBits+1+:10]);
  end

  // Check W0's tag, direction and halfword in parallel with the valid read.
  // With both results kept per bank, the raw bank select needs just PC[2],
  // two valid bits and two matches. A tier mismatch still blocks W1.
  (* keep = "true" *)logic [1:0] bank_w0_match;

  // Leave the tier and span checks free to fold into the tag reduction.
  logic [1:0] bank_meta_ok;
  logic [1:0] bank_meta_w0_ok;
  logic [1:0] bank_meta_w0_span_ok;
  logic [1:0] bank_meta_w1_steer_ok;
  logic [1:0] bank_meta_w1_span_ok;
  logic [1:0] bank_w0_raw_taken;
  logic [1:0] bank_w0_taken;
  logic [1:0] bank_w0_span_taken;
  logic [1:0] bank_w1_taken;
  logic [1:0] bank_w1_steer;
  logic [1:0] bank_w1_span_taken;
  (* keep = "true" *)logic [1:0] bank_dir_taken;
  for (genvar b = 0; b < 2; b++) begin : gen_bank_taken
    ghr_entry_t ghr_e;
    logic bank_is_jump_b;
    (* keep = "true" *) logic ghr_eq_lo;
    (* keep = "true" *) logic ghr_eq_hi;
    (* keep = "true" *) logic ghr_meta_ok;
    assign ghr_e = ghr_rd_lookup[b];
    assign bank_is_jump_b = bank_payload_lookup[b][PayloadBits-1];
    assign ghr_eq_lo = (ghr_e.tag[2:0] == ghr_exp_tag[b][2:0]);
    assign ghr_eq_hi = (ghr_e.tag[5:3] == ghr_exp_tag[b][5:3]);
    assign ghr_meta_ok =
        !ghr_scrub_active_q && !bank_is_jump_b && ghr_e.valid && (ghr_e.hw == bank_hw_lookup[b]);
    // Override only on strong (2-sample confirmed) entries so transient or
    // cold single-event redirects stay neutral until confirmed by PD.
    assign bank_dir_taken[b] =
        (ghr_meta_ok && ghr_eq_lo && ghr_eq_hi && (ghr_e.ctr[1] == ghr_e.ctr[0])) ?
        ghr_e.ctr[1] : bank_counter_lookup[b][1];

    assign bank_w0_match[b] = (&bank_upper_eq_l2[b]) && bank_dir_taken[b] && bank_w0_elig[b];
    assign bank_meta_ok[b] = bank_valid_lookup[b] && bank_dir_taken[b] && bank_same_tier[b];
    assign bank_meta_w0_ok[b] =
        bank_valid_lookup[b] && bank_dir_taken[b] && bank_same_tier[b] && bank_w0_elig[b];
    assign bank_meta_w0_span_ok[b] =
        bank_valid_lookup[b] && bank_dir_taken[b] && bank_same_tier[b] && bank_is_span[b];
    assign bank_meta_w1_steer_ok[b] =
        bank_valid_lookup[b] && bank_dir_taken[b] && bank_same_tier[b] && !bank_is_span[b];
    assign bank_meta_w1_span_ok[b] =
        bank_valid_lookup[b] && bank_dir_taken[b] && bank_same_tier[b] && bank_is_span[b];

    assign bank_w0_raw_taken[b] = bank_valid_lookup[b] && bank_w0_match[b];
    assign bank_w0_taken[b] = (&bank_upper_eq_l2[b]) && bank_meta_w0_ok[b];
    assign bank_w0_span_taken[b] = (&bank_upper_eq_l2[b]) && bank_meta_w0_span_ok[b];
    assign bank_w1_taken[b] = (&bank_upper_eq_l2[b]) && bank_meta_ok[b];
    assign bank_w1_steer[b] = (&bank_upper_eq_l2[b]) && bank_meta_w1_steer_ok[b];
    assign bank_w1_span_taken[b] = (&bank_upper_eq_l2[b]) && bank_meta_w1_span_ok[b];
  end

  logic w0_is_odd;
  logic w1_wraps_block;
  assign w0_is_odd      = i_pc[2];
  assign w1_wraps_block = &i_pc[BTB_INDEX_BITS+1:2];

  // W hit must lie at or after the entry halfword i_pc[1].
  // W+1 hit is suppressed when W+1 wraps into the next tag block.
  logic w0_hit;
  logic w1_hit;
  (* keep = "true", max_fanout = 24 *)logic w0_raw_taken;
  (* keep = "true", max_fanout = 24 *)logic w0_taken;
  (* keep = "true" *)logic w0_span_taken;
  (* keep = "true" *)logic w1_taken_cand;
  (* keep = "true" *)logic w1_steer_cand;
  (* keep = "true" *)logic w1_span_cand;
  logic w1_taken;
  logic w0_hw;
  logic w1_hw;
  logic w0_comp;
  logic w1_comp;
  assign w0_hw = w0_is_odd ? bank_hw_lookup[1] : bank_hw_lookup[0];
  assign w1_hw = w0_is_odd ? bank_hw_lookup[0] : bank_hw_lookup[1];
  assign w0_comp = w0_is_odd ? bank_is_comp[1] : bank_is_comp[0];
  assign w1_comp = w0_is_odd ? bank_is_comp[0] : bank_is_comp[1];

  assign w0_hit = (w0_is_odd ? (bank_valid_lookup[1] && (&bank_upper_eq_l2[1])) :
                               (bank_valid_lookup[0] && (&bank_upper_eq_l2[0]))) &&
                  (!i_pc[1] || w0_hw);
  assign w1_hit = (w0_is_odd ? (bank_valid_lookup[0] && (&bank_upper_eq_l2[0])) :
                               (bank_valid_lookup[1] && (&bank_upper_eq_l2[1]))) &&
                  !w1_wraps_block;

  assign w0_raw_taken = w0_is_odd ? bank_w0_raw_taken[1] : bank_w0_raw_taken[0];
  assign w0_taken = w0_is_odd ? bank_w0_taken[1] : bank_w0_taken[0];
  assign w0_span_taken = w0_is_odd ? bank_w0_span_taken[1] : bank_w0_span_taken[0];
  assign w1_taken_cand = (w0_is_odd ? bank_w1_taken[0] : bank_w1_taken[1]) && !w1_wraps_block;
  assign w1_steer_cand = (w0_is_odd ? bank_w1_steer[0] : bank_w1_steer[1]) && !w1_wraps_block;
  assign w1_span_cand = (w0_is_odd ? bank_w1_span_taken[0] : bank_w1_span_taken[1]) &&
      !w1_wraps_block;
  // W0 keeps strict priority even if W0 crosses tiers (w0_raw_taken blocks W1).
  assign w1_taken = !w0_raw_taken && w1_taken_cand;

  // When o_taken is high, W0 wins iff w0_raw_taken is high (a tier-failing W0
  // blocks W1 via !w0_raw_taken), so bank selection needs only bank_w0_raw_taken
  // and stays free of the late RAS tier check.
  (* keep = "true", max_fanout = 24 *) logic sel_bank1;
  assign sel_bank1 = w0_is_odd ? bank_w0_raw_taken[1] : !bank_w0_raw_taken[0];
  assign o_is_call_raw = sel_bank1 ? bank_is_call[1] : bank_is_call[0];
  assign o_is_return_raw = sel_bank1 ? bank_is_ret[1] : bank_is_ret[0];
  assign o_is_jump = bank_payload_lookup[sel_bank1][PayloadBits-1];
  assign o_strong = &bank_counter_lookup[sel_bank1];
  // The PC-only winner observes the same hit, wrap and tier rules. A
  // taken W0 blocks W1 even if W0 subsequently fails tier or F1 validation.
  logic base_w0;
  logic base_w1;
  assign base_w0 = w0_hit && bank_counter_lookup[w0_is_odd][1];
  assign base_w1 = w1_hit && bank_counter_lookup[!w0_is_odd][1];
  assign o_base_taken = base_w0 ? bank_same_tier[w0_is_odd] :
      (base_w1 && bank_same_tier[!w0_is_odd]);
  assign o_base_pos = {!base_w0, base_w0 ? w0_hw : w1_hw};
  assign o_base_compressed = base_w0 ? w0_comp : w1_comp;

  assign o_target_halfword = sel_bank1 ? bank_tgt_halfword[1] : bank_tgt_halfword[0];

  assign o_w0_hit = w0_hit;
  assign o_w1_hit = w1_hit;
  assign o_w0_taken = w0_taken;
  assign o_w0_sel = w0_raw_taken;
  assign o_w1_target = w0_is_odd ? bank_eff_target[0] : bank_eff_target[1];
  assign o_w1_even_dir_idx = w0_is_odd ? bank_eff_even_dir[0] : bank_eff_even_dir[1];
  assign o_w1_is_call = w0_is_odd ? bank_is_call[0] : bank_is_call[1];
  assign o_w1_is_return = w0_is_odd ? bank_is_ret[0] : bank_is_ret[1];
  assign o_w1_is_jump =
      w0_is_odd ? bank_payload_lookup[0][PayloadBits-1] : bank_payload_lookup[1][PayloadBits-1];
  assign o_w1_strong = w0_is_odd ? (&bank_counter_lookup[0]) : (&bank_counter_lookup[1]);
  assign o_w0_link_inc = w0_hw || !w0_comp;
  assign o_w1_link_inc = w1_hw || !w1_comp;
  assign o_w0_link_hw = w0_hw ^ w0_comp;
  assign o_w1_link_hw = w1_hw ^ w1_comp;
  assign o_taken = w0_taken || w1_taken;
  assign o_taken_steer = w0_taken || (!w0_raw_taken && w1_steer_cand);
  assign o_taken_pos = {!w0_raw_taken, sel_bank1 ? bank_hw_lookup[1] : bank_hw_lookup[0]};
  assign o_target = sel_bank1 ? bank_eff_target[1] : bank_eff_target[0];
  assign o_target_page_cross = sel_bank1 ? bank_eff_page_cross[1] : bank_eff_page_cross[0];
  assign o_target_even_dir_idx = sel_bank1 ? bank_eff_even_dir[1] : bank_eff_even_dir[0];
  assign o_target_is_cached = sel_bank1 ? bank_eff_cached[1] : bank_eff_cached[0];
  assign o_compressed = sel_bank1 ? bank_is_comp[1] : bank_is_comp[0];
  assign o_is_call = o_taken && o_is_call_raw;
  assign o_is_return = o_taken && o_is_return_raw;
  assign o_is_span = !w0_raw_taken && w1_span_cand;
  assign o_need_word1 = w0_span_taken || (!w0_raw_taken && w1_steer_cand);

  // ===========================================================================
  // Parallel Early/Late Counter RMW
  // ===========================================================================
  localparam int unsigned FullTagChunks = (TagBits + TagCompareChunkBits - 1) / TagCompareChunkBits;
  logic [TagBits-1:0] early_tag_rd;
  logic [TagBits-1:0] late_tag_rd;
  logic [1:0] early_cnt_rd;
  logic [1:0] late_cnt_rd;
  assign early_tag_rd = early_bank ? bank_tag_early[1] : bank_tag_early[0];
  assign late_tag_rd  = late_bank ? bank_tag_late[1] : bank_tag_late[0];
  assign early_cnt_rd = early_bank ? bank_counter_early[1] : bank_counter_early[0];
  assign late_cnt_rd  = late_bank ? bank_counter_late[1] : bank_counter_late[0];

  (* keep = "true" *) logic [1:0][FullTagChunks-1:0] update_tag_eq_chunks;
  for (genvar chunk = 0; chunk < FullTagChunks; chunk++) begin : gen_upd_cmp
    localparam int unsigned FirstBit = chunk * TagCompareChunkBits;
    localparam int unsigned ChunkWidth =
        (TagBits - FirstBit < TagCompareChunkBits) ?
        (TagBits - FirstBit) : TagCompareChunkBits;
    assign update_tag_eq_chunks[0][chunk] =
        early_tag_rd[FirstBit+:ChunkWidth] == early_tag[FirstBit+:ChunkWidth];
    assign update_tag_eq_chunks[1][chunk] =
        late_tag_rd[FirstBit+:ChunkWidth] == late_tag[FirstBit+:ChunkWidth];
  end

  logic early_tag_matches;
  logic late_tag_matches;
  assign early_tag_matches = btb_valid[early_bank][early_idx] && (&update_tag_eq_chunks[0]);
  assign late_tag_matches  = btb_valid[late_bank][late_idx] && (&update_tag_eq_chunks[1]);

  always_comb begin
    if (!early_tag_matches) begin
      // Keep the resident counter on a not-taken miss so a same-region entry is
      // preserved (out-of-region updates clear btb_valid unconditionally).
      early_next_counter = i_early_update_taken ? WeaklyTaken : early_cnt_rd;
    end else if (i_early_update_taken) begin
      early_next_counter = (early_cnt_rd == StronglyTaken) ? StronglyTaken : (early_cnt_rd + 2'b01);
    end else begin
      early_next_counter =
          (early_cnt_rd == StronglyNotTaken) ? StronglyNotTaken : (early_cnt_rd - 2'b01);
    end
  end

  always_comb begin
    if (!late_tag_matches) begin
      late_next_counter = i_late_update_taken ? WeaklyTaken : late_cnt_rd;
    end else if (i_late_update_keep_count) begin
      late_next_counter = late_cnt_rd[1] ?
          late_cnt_rd : (i_late_update_taken ? WeaklyTaken : WeaklyNotTaken);
    end else if (i_late_update_taken) begin
      late_next_counter = (late_cnt_rd == StronglyTaken) ? StronglyTaken : (late_cnt_rd + 2'b01);
    end else begin
      late_next_counter =
          (late_cnt_rd == StronglyNotTaken) ? StronglyNotTaken : (late_cnt_rd - 2'b01);
    end
  end

  assign next_counter = i_early_update_active ? early_next_counter : late_next_counter;

  // Synchronous valid array update / clear
  always_ff @(posedge i_clk) begin
    if (i_rst || i_invalidate_all) begin
      for (int b = 0; b < 2; b++) begin
        for (int i = 0; i < BankEntries; i++) begin
          btb_valid[b][i] <= 1'b0;
        end
      end
    end else if (i_update && (i_update_taken || !update_region_ok)) begin
      btb_valid[update_bank][update_idx] <= update_region_ok;
    end
  end

`ifndef SYNTHESIS
  localparam int unsigned GhrBankEntries = 1 << EvenDirBits;
  logic reset_seen_q = 1'b0;
  logic prev_rst_q = 1'b1;
  logic [EvenDirBits-1:0] prev_ghr_idx_fold_q = '0;
  logic [GhrTagBits-1:0] prev_ghr_tag_fold_q = '0;
  logic ref_valid[2][BankEntries];
  logic [TagBits-1:0] ref_tag[2][BankEntries];
  logic [1:0] ref_cnt[2][BankEntries];
  logic [1:0] ref_next_cnt;
  logic ref_match;
  logic ref_keep;
  ghr_entry_t ref_ghr[2][GhrBankEntries];

  assign ref_match = ref_valid[update_bank][update_idx] &&
      (ref_tag[update_bank][update_idx] == update_tag);
  assign ref_keep = i_late_update_keep_count && !i_early_update_active;
  always_comb begin
    if (!ref_match) begin
      ref_next_cnt = i_update_taken ? WeaklyTaken : ref_cnt[update_bank][update_idx];
    end else if (ref_keep) begin
      ref_next_cnt = ref_cnt[update_bank][update_idx][1] ?
          ref_cnt[update_bank][update_idx] : (i_update_taken ? WeaklyTaken : WeaklyNotTaken);
    end else if (i_update_taken) begin
      ref_next_cnt = (ref_cnt[update_bank][update_idx] == StronglyTaken) ?
          StronglyTaken : (ref_cnt[update_bank][update_idx] + 2'b01);
    end else begin
      ref_next_cnt = (ref_cnt[update_bank][update_idx] == StronglyNotTaken) ?
          StronglyNotTaken : (ref_cnt[update_bank][update_idx] - 2'b01);
    end
  end

  initial begin
    if (GhrEntryBits != $bits(ghr_entry_t))
      $error("fetch_btb_2w: GhrEntryBits does not match ghr_entry_t");
    for (int b = 0; b < 2; b++) begin
      for (int i = 0; i < BankEntries; i++) begin
        ref_valid[b][i] = 1'b0;
        ref_tag[b][i]   = '0;
        ref_cnt[b][i]   = '0;
      end
      for (int i = 0; i < GhrBankEntries; i++) begin
        ref_ghr[b][i] = '0;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    prev_rst_q <= i_rst;
    prev_ghr_idx_fold_q <= fold_ghr_idx(i_ghr_hist_lo);
    prev_ghr_tag_fold_q <= fold_ghr_tag(i_ghr_hist_lo);
    if (i_rst) begin
      reset_seen_q <= 1'b1;
      for (int b = 0; b < 2; b++) begin
        for (int i = 0; i < BankEntries; i++) ref_valid[b][i] <= 1'b0;
        for (int i = 0; i < GhrBankEntries; i++) ref_ghr[b][i] <= '0;
      end
    end else if (i_invalidate_all) begin
      for (int b = 0; b < 2; b++) begin
        for (int i = 0; i < BankEntries; i++) ref_valid[b][i] <= 1'b0;
        for (int i = 0; i < GhrBankEntries; i++) ref_ghr[b][i] <= '0;
      end
    end else begin
      if (i_update && (i_update_taken || !update_region_ok)) begin
        ref_valid[update_bank][update_idx] <= update_region_ok;
      end
      if (!ghr_scrub_active_q) begin
        if (ghr_s2_we_q[0]) ref_ghr[0][ghr_s2_idx_q] <= ghr_s2_entry_q;
        if (ghr_s2_we_q[1]) ref_ghr[1][ghr_s2_idx_q] <= ghr_s2_entry_q;
      end
    end
    if (i_update && i_update_taken) begin
      ref_tag[update_bank][update_idx] <= update_tag;
    end
    if (i_update && (i_update_taken || ref_valid[update_bank][update_idx])) begin
      ref_cnt[update_bank][update_idx] <= ref_next_cnt;
    end

    if (reset_seen_q && !i_rst) begin
      if (!$isunknown({i_pc, i_pc_even_idx})) begin
        p_even_idx_matches_pc :
        assert (i_pc_even_idx == (i_pc[BTB_INDEX_BITS+1:3] + BankIndexBits'(i_pc[2])));
      end
      if (!$isunknown({i_pc, i_pc_even_dir_idx})) begin
        p_even_dir_idx_matches_pc :
        assert (i_pc_even_dir_idx == (i_pc[BIM_BITS:3] + EvenDirBits'(i_pc[2])));
      end
      if (!prev_rst_q && !$isunknown(
              {ghr_idx_fold_q, ghr_tag_fold_q, prev_ghr_idx_fold_q, prev_ghr_tag_fold_q}
          )) begin
        p_ghr_fold_matches_prev_hist :
        assert ((ghr_idx_fold_q == prev_ghr_idx_fold_q) && (ghr_tag_fold_q == prev_ghr_tag_fold_q));
      end
      if (ghr_scrub_active_q && !$isunknown({ghr_s1_valid_q, ghr_s2_we_q})) begin
        p_ghr_scrub_blocks_train_pipe : assert (!ghr_s1_valid_q && (ghr_s2_we_q == 2'b00));
      end
      if (!ghr_scrub_active_q && ghr_s1_valid_q && !$isunknown(
              {ghr_s1_bank_q, ghr_s1_idx_q, ghr_s1_cur, ghr_s2_we_q, ghr_s2_idx_q, ghr_s2_entry_q}
          )) begin
        p_ghr_train_bypass_matches_ref :
        assert (ghr_s1_cur == ((ghr_s2_we_q[ghr_s1_bank_q] && (ghr_s2_idx_q == ghr_s1_idx_q)) ?
                               ghr_entry_t'(ghr_s2_entry_q) :
                               ref_ghr[ghr_s1_bank_q][ghr_s1_idx_q]));
      end
      if (i_update && !$isunknown(i_update_target[0])) begin
        p_update_target_halfword_aligned : assert (!i_update_target[0]);
      end
      if (i_update && (i_update_taken || ref_valid[update_bank][update_idx]) && !$isunknown(
              {update_bank, update_idx, next_counter, ref_next_cnt}
          )) begin
        p_selected_counter_matches_ref : assert (next_counter == ref_next_cnt);
      end
      if (i_update && !i_update_taken && !ref_match && !$isunknown(
              {i_early_update_active, next_counter, early_cnt_rd, late_cnt_rd}
          )) begin
        p_not_taken_miss_preserves_counter :
        assert (next_counter == (i_early_update_active ? early_cnt_rd : late_cnt_rd));
      end
      if (!$isunknown({o_taken, o_is_span, o_taken_pos, o_compressed, o_need_word1})) begin
        p_need_word1_matches_taken :
        assert (o_need_word1 == (o_taken && !o_is_span &&
                                 (o_taken_pos[1] || (o_taken_pos == 2'd1 && !o_compressed))));
      end
      if (!$isunknown({o_taken, o_is_return, o_target_halfword, o_target[1]})) begin
        p_target_halfword_matches_target :
        assert (!(o_taken && !o_is_return) || (o_target_halfword == o_target[1]));
      end
      if (!$isunknown({i_ras_top, i_ras_page_cross})) begin
        p_ras_page_cross_input : assert (i_ras_page_cross == (&i_ras_top[11:2]));
      end
      if (!$isunknown({o_target, o_target_page_cross})) begin
        p_target_page_cross_exact : assert (o_target_page_cross == (&o_target[11:2]));
      end
    end
  end
`endif

endmodule : fetch_btb_2w
