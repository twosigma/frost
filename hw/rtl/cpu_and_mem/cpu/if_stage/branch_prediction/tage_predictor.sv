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
 * Tagged direction predictor for conditional branches, after TAGE.
 * riscv_pkg::TageTables (four) tagged tables are indexed by a hash of a
 * branch's word address and the global direction history: table t hashes the
 * newest HIST1..HIST4 (default riscv_pkg::TageHist<t+1>Bits) bits of history,
 * a geometric series. An entry
 * holds a valid bit, a partial tag, a 3-bit counter whose top bit predicts
 * taken, and a 2-bit usefulness counter. The longest-history table whose tag
 * matches provides the direction, and the next shorter match is the
 * alternate. With no match there is no prediction, and the BTB and bimodal
 * directions stand.
 *
 * Each table is two banks split by word-address parity (PC[2]), so one lookup
 * reads both words of a fetch window, word(PC) and word(PC) + 1. Those hold a
 * 32-bit slot 1 and slot 2 in either window alignment.
 *
 * Lookup: in the fetch cycle each bank reads its word's entry at the hashed
 * index. The entries, the computed tags and indices, the lookup word, and the
 * history are registered, and the outputs show the newest lookup made in a
 * cycle with i_lookup_capture set. Prediction: the next cycle compares the
 * tags and selects each bank's provider from those registers.
 *
 * Halfword key: a word can hold two compressed branches. With HALFWORD_KEY
 * set, an entry belongs to an instruction start instead of a word: the tag of
 * a start in the upper halfword has bit 0 inverted in every table. Each bank
 * compares its entries with both tags and selects a provider and an alternate
 * for each halfword. The lookup outputs carry the word's own tags, which are
 * the lower halfword's. The consumer inverts bit 0 when it saves the lookup
 * of an upper start, in the tables that missed as well, so training finds and
 * allocates the entry that the start's next lookup compares.
 *
 * Training: a committed branch's saved lookup (bank, indices, tags, which
 * tables matched, the provider's direction, and the alternate direction it
 * would otherwise have had) arrives with the outcome and whether the final
 * prediction was wrong. The tables are read at the saved indices, each bank
 * keeping a separate read copy for this, and written the next cycle; a read
 * of an entry being written takes the new value, so trainings in consecutive
 * cycles see each other. The write:
 *   - The provider's counter moves toward the outcome if its tag still
 *     matches. Its usefulness counts up when the provider was right and the
 *     alternate wrong, and down in the opposite case.
 *   - With USE_ALT_ON_NA set, a 16-entry bank of 4-bit saturating signed
 *     counters (range [-8, +7], indexed by bits [3:0] of table 0's tag) tracks
 *     whether a tagged alternate outperforms owned weak, zero-usefulness
 *     providers.
 *     When the provider has zero usefulness, holds a weak counter (3 or 4),
 *     has a shorter tagged alternate, and its counter is non-negative, the
 *     prediction takes the tagged alternate's direction instead.
 *   - Training reconstructs the provider's own direction from its owned
 *     training-copy counter whenever an override could have hidden a
 *     provider/alternate disagreement, so both provider usefulness and the
 *     use_alt_on_na counter train against the provider's own direction.
 *   - With LOOP_PRED_EN set, a post-flop 64-entry 2-way tagged loop predictor
 *     (loop_predictor.sv, 2 banks x 16 sets x 2 ways) extracts a 13-bit
 *     history-free PC key (4-bit set + 9-bit tag, with bank supplying PC[2])
 *     from Table 0's index and tag. A mispredicted exit can establish a trip
 *     count when confidence is zero. A matching exit raises confidence up to
 *     its limit on a misprediction while learning or on a correct prediction
 *     once ready. A different nonzero, nonsaturated trip replaces the old
 *     count and clears nonzero confidence. An override requires a trip of at
 *     least four and confidence at or above the threshold. It overrides
 *     matched TAGE predictions at learned exit iterations (and safe body
 *     iterations). Because any
 *     TAGE-hit branch can be overridden without widening tage_lookup_t,
 *     training unconditionally reconstructs raw_prov_taken from the owned
 *     training-copy counter whenever LOOP_PRED_EN && read_prov_owned, keeping
 *     TAGE usefulness and use_alt_on_na immune to in-flight loop confidence
 *     clears or evictions.
 *   - With UPDATE_ALT_ON_WEAK set, when the provider still holds the branch,
 *     has zero usefulness, and holds a weak counter, the alternate tagged
 *     provider (if any and still owned) also moves its counter toward the
 *     outcome without changing its usefulness.
 *   - A provider whose entry in the training copy does not hold the branch has
 *     that entry written back as read. Both copies of a bank take every
 *     write, so while they hold equal contents this rewrites the value both
 *     already hold. Copies that power up with different contents can differ
 *     at an entry no training writes; the write-back gives the lookup copy
 *     the training copy's entry, so no prediction keeps coming from an entry
 *     that training does not see.
 *   - A mispredicted branch whose provider was not the longest table
 *     allocates weak entries in up to ALLOC_MAX shortest tables above its
 *     provider whose entries are not useful and do not already hold the
 *     branch. If no candidate allocates, the usefulness of every candidate
 *     above the provider counts down instead, so entries that stop being
 *     useful age out.
 * Each training writes each table at most once.
 */
module tage_predictor #(
    parameter int unsigned HIST_BITS = riscv_pkg::TageDirHistBits,
    parameter int unsigned TABLES = riscv_pkg::TageTables,
    parameter int unsigned INDEX_BITS = riscv_pkg::TageIndexBits,
    parameter int unsigned TAG_BITS = riscv_pkg::TageTagBits,
    // Per-table direction history lengths (shortest to longest).
    parameter int unsigned HIST1 = riscv_pkg::TageHist1Bits,
    parameter int unsigned HIST2 = riscv_pkg::TageHist2Bits,
    parameter int unsigned HIST3 = riscv_pkg::TageHist3Bits,
    parameter int unsigned HIST4 = riscv_pkg::TageHist4Bits,
    // The hashes read word-address bits [LOOKUP_HI:2].
    parameter int unsigned LOOKUP_HI = 2 + 2 * INDEX_BITS,
    // When set, i_lookup_fold_index supplies each table's pre-folded history
    // index instead of folding i_lookup_hist locally.
    parameter bit USE_EXTERNAL_FOLD_INDEX = 1'b0,
    // Match the two halfwords of a word separately, by tag bit 0.
    parameter bit HALFWORD_KEY = riscv_pkg::TageHalfwordKey,
    // Maximum number of longer-history tables allocated on one misprediction (0 to 4).
    parameter int unsigned ALLOC_MAX = 2,
    // When set, step an owned alternate tagged provider's counter when the
    // provider is owned, unuseful, and holds a weak counter.
    parameter bit UPDATE_ALT_ON_WEAK = 1'b1,
    // When set, override a weak, unuseful provider with its tagged alternate
    // while the saturating signed use_alt_on_na counter is non-negative.
    parameter bit USE_ALT_ON_NA = 1'b1,
    // When set, override matched TAGE predictions with a post-flop 64-entry
    // 2-way tagged loop predictor at learned fixed-trip exit iterations.
    parameter bit LOOP_PRED_EN = 1'b1
) (
    input logic i_clk,

    // Lookup (fetch cycle): the lookup PC's word-address bits.
    input logic [LOOKUP_HI:2] i_lookup_word,
    input logic [HIST_BITS-1:0] i_lookup_hist,
    input logic [TABLES-1:0][INDEX_BITS-1:0] i_lookup_fold_index = '0,
    input logic i_lookup_capture,

    // The newest captured lookup, from the cycle after its capture. Bank b
    // holds the word whose address bit 2 is b.
    output logic [LOOKUP_HI:2] o_lookup_word,  // the lookup word
    output logic [LOOKUP_HI:2] o_lookup_word_next,  // the lookup word + 1
    output logic [HIST_BITS-1:0] o_lookup_hist,
    output riscv_pkg::tage_lookup_t o_bank0,
    output riscv_pkg::tage_lookup_t o_bank1,
    // The matches of the word's upper halfword. Equal to the word's own
    // matches when HALFWORD_KEY is 0.
    output riscv_pkg::tage_match_t o_bank0_upper,
    output riscv_pkg::tage_match_t o_bank1_upper,

    // Training (commit). The saved tags are those of the branch's own start.
    input logic                    i_train_valid,
    input riscv_pkg::tage_lookup_t i_train_lookup,
    input logic                    i_train_bank,
    input logic                    i_train_alt_taken,
    input logic                    i_train_taken,
    input logic                    i_train_mispredicted
);

  if (HIST1 == 0 || HIST1 > HIST2 || HIST2 > HIST3 || HIST3 > HIST4 ||
      HIST4 > HIST_BITS) begin : gen_bad_history
    $error("tage_predictor: requires 1 <= HIST1 <= HIST2 <= HIST3 <= HIST4 <= HIST_BITS");
  end

  if (ALLOC_MAX > 4) begin : gen_bad_alloc_max
    $error("tage_predictor: ALLOC_MAX must be in 0..4");
  end

  localparam int AllocMax = int'(ALLOC_MAX);
  localparam int unsigned CtrBits = 3;
  localparam int unsigned UsefulBits = 2;
  localparam int unsigned EntryBits = 1 + TAG_BITS + CtrBits + UsefulBits;
  localparam logic [CtrBits-1:0] CtrWeakTaken = {1'b1, {(CtrBits - 1) {1'b0}}};
  localparam logic [CtrBits-1:0] CtrWeakNotTaken = {1'b0, {(CtrBits - 1) {1'b1}}};
  localparam int unsigned UseAltBits = 4;
  localparam int unsigned UseAltIdxBits = 4;
  localparam int unsigned UseAltEntries = 1 << UseAltIdxBits;
  localparam logic [UseAltBits-1:0] UseAltMax = {1'b0, {(UseAltBits - 1) {1'b1}}};
  localparam logic [UseAltBits-1:0] UseAltMin = {1'b1, {(UseAltBits - 1) {1'b0}}};
  localparam int unsigned LoopSetBits = 4;
  localparam int unsigned LoopTagBits = 9;
  localparam int unsigned LoopConfThresh = 2;

  typedef struct packed {
    logic                  valid;
    logic [TAG_BITS-1:0]   tag;
    logic [CtrBits-1:0]    ctr;
    logic [UsefulBits-1:0] useful;
  } entry_t;

  // XOR-fold the history into an index-wide, tag-wide, or one-bit-narrower
  // value.
  function automatic logic [INDEX_BITS-1:0] fold_index(input logic [HIST_BITS-1:0] hist);
    fold_index = '0;
    for (int b = 0; b < HIST_BITS; b++)
    fold_index[b%INDEX_BITS] = fold_index[b%INDEX_BITS] ^ hist[b];
  endfunction
  function automatic logic [TAG_BITS-1:0] fold_tag(input logic [HIST_BITS-1:0] hist);
    fold_tag = '0;
    for (int b = 0; b < HIST_BITS; b++) fold_tag[b%TAG_BITS] = fold_tag[b%TAG_BITS] ^ hist[b];
  endfunction
  function automatic logic [TAG_BITS-2:0] fold_tag_short(input logic [HIST_BITS-1:0] hist);
    fold_tag_short = '0;
    for (int b = 0; b < HIST_BITS; b++)
    fold_tag_short[b%(TAG_BITS-1)] = fold_tag_short[b%(TAG_BITS-1)] ^ hist[b];
  endfunction

  // Index: word bits above the bank bit, a second slice of the word address,
  // and the folded history. Tag: the word address from the bank bit up, the
  // folded history, and a second fold shifted by one for diffusion.
  function automatic logic [INDEX_BITS-1:0] hash_index(input logic [LOOKUP_HI:2] word,
                                                       input logic [HIST_BITS-1:0] hist);
    hash_index = word[3+:INDEX_BITS] ^ word[3+INDEX_BITS+:INDEX_BITS] ^ fold_index(hist);
  endfunction
  function automatic logic [TAG_BITS-1:0] hash_tag(input logic [LOOKUP_HI:2] word,
                                                   input logic [HIST_BITS-1:0] hist);
    hash_tag = word[2+:TAG_BITS] ^ fold_tag(hist) ^ {fold_tag_short(hist), 1'b0};
  endfunction

  function automatic logic [CtrBits-1:0] counter_step(input logic [CtrBits-1:0] ctr,
                                                      input logic taken);
    if (taken) counter_step = (&ctr) ? ctr : ctr + 1'b1;
    else counter_step = (ctr == '0) ? ctr : ctr - 1'b1;
  endfunction

  function automatic logic [UseAltBits-1:0] use_alt_step(input logic [UseAltBits-1:0] ctr,
                                                         input logic inc);
    if (inc) use_alt_step = (ctr == UseAltMax) ? ctr : ctr + UseAltBits'(1);
    else use_alt_step = (ctr == UseAltMin) ? ctr : ctr - UseAltBits'(1);
  endfunction

  // Extract 13 history-free PC bits (4-bit set + 9-bit tag; bank supplies PC[2])
  // from Table 0's index and tag when HIST1 == 6, INDEX_BITS >= 9, TAG_BITS >= 10.
  // Under HALFWORD_KEY=1, inverting T0[0] flips only tag[0], keeping set[3:0]
  // and tag[8:1] identical for both halfwords of a word.
  function automatic logic [LoopSetBits-1:0] loop_extract_set(input logic [INDEX_BITS-1:0] i0,
                                                              input logic [TAG_BITS-1:0] t0);
    loop_extract_set[0] = i0[0] ^ i0[1] ^ t0[1];
    loop_extract_set[1] = i0[1] ^ i0[2] ^ t0[2];
    loop_extract_set[2] = i0[2] ^ i0[3] ^ t0[3];
    loop_extract_set[3] = i0[3] ^ i0[4] ^ t0[4];
  endfunction

  function automatic logic [LoopTagBits-1:0] loop_extract_tag(input logic [INDEX_BITS-1:0] i0,
                                                              input logic [TAG_BITS-1:0] t0);
    loop_extract_tag[0] = i0[0] ^ t0[0];
    loop_extract_tag[1] = i0[4] ^ i0[5] ^ t0[5];
    loop_extract_tag[2] = i0[5] ^ t0[6];
    loop_extract_tag[3] = t0[7];
    loop_extract_tag[4] = t0[8];
    loop_extract_tag[5] = t0[9];
    loop_extract_tag[6] = i0[6];
    loop_extract_tag[7] = i0[7];
    loop_extract_tag[8] = i0[8];
  endfunction

  // ===========================================================================
  // Lookup
  // ===========================================================================
  logic [LOOKUP_HI:2] word0;  // the lookup word
  logic [LOOKUP_HI:2] word1;  // the lookup word + 1
  assign word0 = i_lookup_word;
  assign word1 = word0 + 1'b1;

  // [table][bank]
  logic [TABLES-1:0][1:0][INDEX_BITS-1:0] lookup_index;
  logic [TABLES-1:0][1:0][  TAG_BITS-1:0] lookup_tag;
  logic [TABLES-1:0][1:0][ EntryBits-1:0] lookup_entry;

  // Training is idle during reset. A power-up write can only change
  // speculative predictions; branch resolution corrects any wrong prediction.
`ifdef FROST_RANDOM_START
  localparam bit RandomStart = 1'b1;
`else
  localparam bit RandomStart = 1'b0;
`endif

  // ===========================================================================
  // Tables: per table and bank, a lookup read copy and a training read copy
  // sharing the training write.
  // ===========================================================================
  logic [TABLES-1:0][INDEX_BITS-1:0] train_read_index;
  logic [TABLES-1:0][1:0][EntryBits-1:0] train_entry;
  logic [TABLES-1:0] write_any;
  logic write_bank;
  logic [TABLES-1:0][INDEX_BITS-1:0] write_index;
  logic [TABLES-1:0][EntryBits-1:0] write_entry;
  (* max_fanout = 16, equivalent_register_removal = "no" *) logic [TABLES-1:0][1:0] write_we_q =
      RandomStart ? 'x : '0;
  (* max_fanout = 32 *) logic [TABLES-1:0][INDEX_BITS-1:0] write_index_q;
  logic [TABLES-1:0][EntryBits-1:0] write_entry_q;
  assign train_read_index = i_train_lookup.index;
  assign write_index      = write_index_q;
  assign write_entry      = write_entry_q;
  for (genvar t = 0; t < TABLES; t++) begin : gen_write_any_vec
    assign write_any[t] = |write_we_q[t];
  end

  for (genvar b = 0; b < 2; b++) begin : gen_bank
    logic [LOOKUP_HI:2] bank_word;
    assign bank_word = (word0[2] == 1'(b)) ? word0 : word1;

    for (genvar t = 0; t < TABLES; t++) begin : gen_table
      // Table t hashes only the newest HIST<t+1> bits.
      localparam int unsigned TableHist = (t == 0) ? HIST1 :
          (t == 1) ? HIST2 : (t == 2) ? HIST3 : HIST4;
      localparam logic [HIST_BITS-1:0] Mask = (TableHist >= HIST_BITS) ? '1 :
          ((HIST_BITS'(1) << TableHist) - HIST_BITS'(1));
      logic write_enable;
      logic [INDEX_BITS-1:0] folded_index;
      assign folded_index = USE_EXTERNAL_FOLD_INDEX ? i_lookup_fold_index[t] : fold_index(
          i_lookup_hist & Mask
      );
      assign lookup_index[t][b] =
          bank_word[3+:INDEX_BITS] ^ bank_word[3+INDEX_BITS+:INDEX_BITS] ^ folded_index;
      assign lookup_tag[t][b] = hash_tag(bank_word, i_lookup_hist & Mask);
      assign write_enable = write_we_q[t][b];
      sdp_dist_ram #(
          .ADDR_WIDTH(INDEX_BITS),
          .DATA_WIDTH(EntryBits)
      ) u_lookup_copy (
          .i_clk,
          .i_write_enable(write_enable),
          .i_write_address(write_index[t]),
          .i_read_address(lookup_index[t][b]),
          .i_write_data(write_entry[t]),
          .o_read_data(lookup_entry[t][b])
      );
      sdp_dist_ram #(
          .ADDR_WIDTH(INDEX_BITS),
          .DATA_WIDTH(EntryBits)
      ) u_train_copy (
          .i_clk,
          .i_write_enable(write_enable),
          .i_write_address(write_index[t]),
          .i_read_address(train_read_index[t]),
          .i_write_data(write_entry[t]),
          .o_read_data(train_entry[t][b])
      );
    end
  end

  // Register the lookup. i_lookup_capture is late, so instead of enabling
  // the registers with it, every lookup is registered and one register keeps
  // whether it was captured: the presented lookup is the fresh one after a
  // capture and otherwise the one presented the cycle before.
  localparam int unsigned LookupRegBits = 2 * (LOOKUP_HI - 1) + HIST_BITS +
      2 * TABLES * (EntryBits + INDEX_BITS + TAG_BITS);
  logic capture_q;
  logic [LookupRegBits-1:0] lookup_live;
  logic [LookupRegBits-1:0] lookup_fresh_q;
  logic [LookupRegBits-1:0] lookup_held_q;
  logic [LookupRegBits-1:0] lookup_presented;
  assign lookup_live = {word0, word1, i_lookup_hist, lookup_entry, lookup_index, lookup_tag};
  always_ff @(posedge i_clk) begin
    capture_q      <= i_lookup_capture;
    lookup_fresh_q <= lookup_live;
    lookup_held_q  <= lookup_presented;
  end
  assign lookup_presented = capture_q ? lookup_fresh_q : lookup_held_q;

  logic [TABLES-1:0][1:0][ EntryBits-1:0] lookup_entry_q;
  logic [TABLES-1:0][1:0][INDEX_BITS-1:0] lookup_index_q;
  logic [TABLES-1:0][1:0][  TAG_BITS-1:0] lookup_tag_q;
  assign {o_lookup_word, o_lookup_word_next, o_lookup_hist, lookup_entry_q, lookup_index_q,
          lookup_tag_q} = lookup_presented;

  // ===========================================================================
  // Prediction (cycle after the lookup)
  // ===========================================================================
  // The provider is the longest matching table and the alternate the next
  // shorter match; with no shorter match the consumer supplies the BTB and
  // bimodal direction as the alternate.
  logic [UseAltEntries-1:0] use_alt_allow_presented;
  logic [1:0] loop_ov_valid_lower;
  logic [1:0] loop_ov_taken_lower;
  logic [1:0] loop_ov_valid_upper;
  logic [1:0] loop_ov_taken_upper;

  function automatic riscv_pkg::tage_match_t select_match(
      input logic [TABLES-1:0] hit, input logic [TABLES-1:0] ctr_taken,
      input logic [TABLES-1:0] weak_u0, input logic use_alt_allow);
    riscv_pkg::tage_match_t result;
    logic provider_found;
    logic prov_use_alt;
    result = '0;
    result.hit = hit;
    provider_found = 1'b0;
    prov_use_alt = 1'b0;
    for (int t = TABLES - 1; t >= 0; t--) begin
      if (hit[t]) begin
        if (!provider_found) begin
          provider_found = 1'b1;
          result.taken   = ctr_taken[t];
          prov_use_alt   = weak_u0[t] && use_alt_allow;
        end else if (!result.alt_tagged) begin
          result.alt_tagged       = 1'b1;
          result.alt_tagged_taken = ctr_taken[t];
        end
      end
    end
    if (USE_ALT_ON_NA && prov_use_alt && result.alt_tagged) begin
      result.taken = result.alt_tagged_taken;
    end
    select_match = result;
  endfunction

  for (genvar b = 0; b < 2; b++) begin : gen_predict
    logic [TABLES-1:0] hit;
    // Matches of the upper halfword's tags, driven and read only with
    // HALFWORD_KEY.
    /* verilator lint_off UNUSEDSIGNAL */
    logic [TABLES-1:0] hit_upper;
    /* verilator lint_on UNUSEDSIGNAL */
    logic [TABLES-1:0] ctr_taken;
    logic [TABLES-1:0] weak_u0;
    logic [UseAltIdxBits-1:0] use_alt_idx_word;
    riscv_pkg::tage_match_t match_word;
    riscv_pkg::tage_match_t match_upper;
    riscv_pkg::tage_lookup_t result;
    for (genvar t = 0; t < TABLES; t++) begin : gen_hit
      entry_t entry;
      assign entry = lookup_entry_q[t][b];
      if (HALFWORD_KEY) begin : gen_halfword
        // Both halfwords' tags share every bit but bit 0.
        logic high_bits_match;
        assign high_bits_match = entry.valid &&
            (entry.tag[TAG_BITS-1:1] == lookup_tag_q[t][b][TAG_BITS-1:1]);
        assign hit[t] = high_bits_match && (entry.tag[0] == lookup_tag_q[t][b][0]);
        assign hit_upper[t] = high_bits_match && (entry.tag[0] != lookup_tag_q[t][b][0]);
      end else begin : gen_word
        assign hit[t] = entry.valid && (entry.tag == lookup_tag_q[t][b]);
      end
      assign ctr_taken[t] = entry.ctr[CtrBits-1];
      assign weak_u0[t] = (entry.useful == '0) &&
          ((entry.ctr == CtrWeakTaken) || (entry.ctr == CtrWeakNotTaken));
    end
    assign use_alt_idx_word = lookup_tag_q[0][b][UseAltIdxBits-1:0];
    assign match_word = select_match(
        hit, ctr_taken, weak_u0, use_alt_allow_presented[use_alt_idx_word]
    );
    // Without the key the upper halfword's matches are the word's own, so it
    // takes that selection instead of running the selector again.
    if (HALFWORD_KEY) begin : gen_upper_select
      logic [UseAltIdxBits-1:0] use_alt_idx_upper;
      assign use_alt_idx_upper = lookup_tag_q[0][b][UseAltIdxBits-1:0] ^ UseAltIdxBits'(1);
      assign match_upper = select_match(
          hit_upper, ctr_taken, weak_u0, use_alt_allow_presented[use_alt_idx_upper]
      );
    end else begin : gen_upper_word
      assign match_upper = match_word;
    end
    riscv_pkg::tage_match_t match_upper_out;
    always_comb begin
      for (int t = 0; t < TABLES; t++) begin
        result.index[t] = lookup_index_q[t][b];
        result.tag[t]   = lookup_tag_q[t][b];
      end
      result.hit = match_word.hit;
      result.taken = (LOOP_PRED_EN && (|match_word.hit) && loop_ov_valid_lower[b]) ?
                     loop_ov_taken_lower[b] : match_word.taken;
      result.alt_tagged = match_word.alt_tagged;
      result.alt_tagged_taken = match_word.alt_tagged_taken;
      match_upper_out = match_upper;
      if (HALFWORD_KEY) begin
        match_upper_out.taken = (LOOP_PRED_EN && (|match_upper.hit) && loop_ov_valid_upper[b]) ?
                                loop_ov_taken_upper[b] : match_upper.taken;
      end else begin
        match_upper_out.taken = result.taken;
      end
    end
    if (b == 0) begin : gen_out0
      assign o_bank0       = result;
      assign o_bank0_upper = match_upper_out;
    end else begin : gen_out1
      assign o_bank1       = result;
      assign o_bank1_upper = match_upper_out;
    end
  end

  // ===========================================================================
  // Training
  // ===========================================================================
  // Read stage: the branch's bank of each table at the saved indices, or the
  // entry the write stage is writing this cycle. Precompute provider, above,
  // tag ownership, and usefulness-update qualifiers here so the write stage
  // feeds the distributed RAM write ports with minimal logic.
  logic [TABLES-1:0][EntryBits-1:0] read_entry;
  logic [TABLES-1:0][EntryBits-1:0] cur;  // the saved entries
  logic [TABLES-1:0] read_provider;
  logic [TABLES-1:0] read_alt;
  logic [TABLES-1:0] read_above;
  logic [TABLES-1:0] read_owned;
  logic [TABLES-1:0] read_ctr_taken;
  logic [TABLES-1:0] read_weak_u0;
  logic read_prov_owned;
  logic read_prov_ctr_taken;
  logic read_raw_prov_taken;
  logic read_useful_update;
  logic read_useful_value;
  logic read_found;
  logic read_alt_found;
  logic read_prov_weak_u0;
  for (genvar t = 0; t < TABLES; t++) begin : gen_train_read
    entry_t read_entry_s;
    assign read_entry[t] = (write_any[t] && (write_bank == i_train_bank) &&
                            (write_index[t] == i_train_lookup.index[t])) ? write_entry[t] :
                           i_train_bank ? train_entry[t][1] : train_entry[t][0];
    assign read_entry_s = read_entry[t];
    assign read_owned[t] = read_entry_s.valid && (read_entry_s.tag == i_train_lookup.tag[t]);
    assign read_ctr_taken[t] = read_entry_s.ctr[CtrBits-1];
    assign read_weak_u0[t] = read_owned[t] && (read_entry_s.useful == '0) &&
        ((read_entry_s.ctr == CtrWeakTaken) || (read_entry_s.ctr == CtrWeakNotTaken));
  end
  always_comb begin
    read_provider       = '0;
    read_alt            = '0;
    read_above          = '0;
    read_found          = 1'b0;
    read_alt_found      = 1'b0;
    read_prov_owned     = 1'b0;
    read_prov_ctr_taken = 1'b0;
    read_prov_weak_u0   = 1'b0;
    for (int t = TABLES - 1; t >= 0; t--) begin
      if (!read_found && i_train_lookup.hit[t]) begin
        read_provider[t]    = 1'b1;
        read_found          = 1'b1;
        read_prov_owned     = read_owned[t];
        read_prov_ctr_taken = read_ctr_taken[t];
        read_prov_weak_u0   = read_weak_u0[t];
      end else if (!read_found) begin
        read_above[t] = 1'b1;
      end else if (!read_alt_found && i_train_lookup.hit[t]) begin
        read_alt[t]    = 1'b1;
        read_alt_found = 1'b1;
      end
    end
  end
  // When LOOP_PRED_EN is set, any TAGE-hit branch can be overridden post-flop
  // without widening tage_lookup_t; reconstruct the provider's own direction
  // unconditionally from its owned training-copy counter so usefulness and
  // use_alt_on_na stay immune to in-flight loop confidence clears or evictions.
  // With LOOP_PRED_EN cleared and USE_ALT_ON_NA set, reconstruct whenever an
  // alternate-tagged override could have hidden raw_prov_taken != alt_taken.
  assign read_raw_prov_taken = (read_prov_owned &&
                                (LOOP_PRED_EN ||
                                 (USE_ALT_ON_NA && i_train_lookup.alt_tagged &&
                                  (i_train_lookup.taken == i_train_alt_taken)))) ?
                               read_prov_ctr_taken : i_train_lookup.taken;
  assign read_useful_update = read_raw_prov_taken != i_train_alt_taken;
  assign read_useful_value = read_raw_prov_taken == i_train_taken;

  logic [UseAltEntries-1:0][UseAltBits-1:0] use_alt_on_na_q = RandomStart ? 'x : '0;

  if (USE_ALT_ON_NA) begin : gen_use_alt
    logic [UseAltEntries-1:0] use_alt_allow_live;
    logic [UseAltEntries-1:0] use_alt_allow_fresh_q;
    logic [UseAltEntries-1:0] use_alt_allow_held_q;
    for (genvar u = 0; u < UseAltEntries; u++) begin : gen_sign
      assign use_alt_allow_live[u] = !use_alt_on_na_q[u][UseAltBits-1];
    end
    always_ff @(posedge i_clk) begin
      use_alt_allow_fresh_q <= use_alt_allow_live;
      use_alt_allow_held_q  <= use_alt_allow_presented;
      if (i_train_valid && read_prov_weak_u0 && i_train_lookup.alt_tagged &&
          read_useful_update) begin
        use_alt_on_na_q[i_train_lookup.tag[0][UseAltIdxBits-1:0]] <= use_alt_step(
            use_alt_on_na_q[i_train_lookup.tag[0][UseAltIdxBits-1:0]], !read_useful_value);
      end
    end
    assign use_alt_allow_presented = capture_q ? use_alt_allow_fresh_q : use_alt_allow_held_q;
  end else begin : gen_no_use_alt
    assign use_alt_allow_presented = '0;
  end

  logic [1:0][LoopSetBits-1:0] loop_lk_set;
  logic [1:0][LoopTagBits-1:0] loop_lk_tag;

  if (LOOP_PRED_EN) begin : gen_loop
    logic [LoopSetBits-1:0] loop_tr_set;
    logic [LoopTagBits-1:0] loop_tr_tag;

    for (genvar b = 0; b < 2; b++) begin : gen_loop_keys
      assign loop_lk_set[b] = loop_extract_set(lookup_index_q[0][b], lookup_tag_q[0][b]);
      assign loop_lk_tag[b] = loop_extract_tag(lookup_index_q[0][b], lookup_tag_q[0][b]);
    end
    assign loop_tr_set = loop_extract_set(i_train_lookup.index[0], i_train_lookup.tag[0]);
    assign loop_tr_tag = loop_extract_tag(i_train_lookup.index[0], i_train_lookup.tag[0]);

    loop_predictor #(
        .HALFWORD_KEY(HALFWORD_KEY),
        .CONF_THRESH (LoopConfThresh)
    ) u_loop_predictor (
        .i_clk,
        .i_lookup_capture_q(capture_q),
        .i_lookup_set(loop_lk_set),
        .i_lookup_tag(loop_lk_tag),
        .o_override_valid_lower(loop_ov_valid_lower),
        .o_override_taken_lower(loop_ov_taken_lower),
        .o_override_valid_upper(loop_ov_valid_upper),
        .o_override_taken_upper(loop_ov_taken_upper),
        .i_train_valid,
        .i_train_bank,
        .i_train_set(loop_tr_set),
        .i_train_tag(loop_tr_tag),
        .i_train_taken,
        .i_train_mispredicted
    );
  end else begin : gen_no_loop
    assign loop_ov_valid_lower = '0;
    assign loop_ov_taken_lower = '0;
    assign loop_ov_valid_upper = '0;
    assign loop_ov_taken_upper = '0;
  end

  // Precompute allocation, usefulness decay, write enables, and updated entries
  // in the read stage so every distributed RAM write port is driven directly
  // from registered flops with no combinational fanout cone.
  logic [TABLES-1:0] read_useful;
  logic [TABLES-1:0] read_alt_upd;
  logic [TABLES-1:0] read_alloc;
  logic [TABLES-1:0] read_useful_down;
  logic [TABLES-1:0] read_write_any;
  logic [TABLES-1:0][1:0] read_write_we;
  logic [TABLES-1:0][EntryBits-1:0] read_write_entry;
  logic [2:0] alloc_cnt;
  for (genvar t = 0; t < TABLES; t++) begin : gen_read_useful
    entry_t read_u_s;
    assign read_u_s = read_entry[t];
    assign read_useful[t] = |read_u_s.useful;
  end
  always_comb begin
    alloc_cnt  = 3'd0;
    read_alloc = '0;
    for (int t = 0; t < TABLES; t++) begin
      if (i_train_mispredicted && read_above[t] && !read_provider[t] && !read_owned[t] &&
          !read_useful[t] && (int'(alloc_cnt) < AllocMax)) begin
        read_alloc[t] = 1'b1;
        alloc_cnt     = alloc_cnt + 3'd1;
      end
    end
    read_useful_down = '0;
    if (read_alloc == '0) begin
      for (int t = 0; t < TABLES; t++)
      read_useful_down[t] = i_train_mispredicted && read_above[t] && !read_provider[t];
    end
  end
  for (genvar t = 0; t < TABLES; t++) begin : gen_read_write
    entry_t r_entry;
    entry_t r_updated;
    assign r_entry = read_entry[t];
    assign read_alt_upd[t] = UPDATE_ALT_ON_WEAK && read_alt[t] && read_owned[t] &&
                             read_prov_weak_u0;
    always_comb begin
      r_updated = r_entry;
      if (read_provider[t]) begin
        if (read_owned[t]) begin
          r_updated.ctr = counter_step(r_entry.ctr, i_train_taken);
          if (read_useful_update) begin
            if (read_useful_value)
              r_updated.useful = (&r_entry.useful) ? r_entry.useful : r_entry.useful + 1'b1;
            else r_updated.useful = (r_entry.useful == '0) ? r_entry.useful : r_entry.useful - 1'b1;
          end
        end
      end else if (read_alt_upd[t]) begin
        r_updated.ctr = counter_step(r_entry.ctr, i_train_taken);
      end else if (read_alloc[t]) begin
        r_updated.valid  = 1'b1;
        r_updated.tag    = i_train_lookup.tag[t];
        r_updated.ctr    = i_train_taken ? CtrWeakTaken : CtrWeakNotTaken;
        r_updated.useful = '0;
      end else if (read_useful_down[t] && (r_entry.useful != '0)) begin
        r_updated.useful = r_entry.useful - 1'b1;
      end
    end
    assign read_write_entry[t] = r_updated;
    // A provider that does not own its entry writes the entry back as read.
    assign read_write_any[t] = i_train_valid && (read_provider[t] || read_alt_upd[t] ||
                                                 read_alloc[t] ||
                                                 (read_useful_down[t] && read_useful[t]));
    assign read_write_we[t][0] = read_write_any[t] && !i_train_bank;
    assign read_write_we[t][1] = read_write_any[t] && i_train_bank;
  end

  logic train_valid_q = RandomStart ? 'x : 1'b0;
  riscv_pkg::tage_lookup_t train_lookup_q;
  logic train_taken_q;
  logic train_mispredicted_q;
  logic [TABLES-1:0] provider;
  logic [TABLES-1:0] above;
  logic [TABLES-1:0] owned;  // the saved entry still holds the branch
  logic useful_update;
  logic useful_value;
  logic [TABLES-1:0] alt_upd;
  logic [TABLES-1:0] alloc;
  logic [TABLES-1:0] useful_down;
  always_ff @(posedge i_clk) begin
    train_valid_q        <= i_train_valid;
    train_lookup_q       <= i_train_lookup;
    write_bank           <= i_train_bank;
    train_taken_q        <= i_train_taken;
    train_mispredicted_q <= i_train_mispredicted;
    cur                  <= read_entry;
    provider             <= read_provider;
    above                <= read_above;
    owned                <= read_owned;
    useful_update        <= read_useful_update;
    useful_value         <= read_useful_value;
    alt_upd              <= read_alt_upd;
    alloc                <= read_alloc;
    useful_down          <= read_useful_down;
    write_we_q           <= read_write_we;
    write_index_q        <= i_train_lookup.index;
    write_entry_q        <= read_write_entry;
  end

  // Keep per-table entry alias for formal copy-convergence inspection.
  for (genvar t = 0; t < TABLES; t++) begin : gen_write
    entry_t entry;
    assign entry = cur[t];
  end

`ifndef SYNTHESIS
  initial begin
    if (EntryBits != $bits(entry_t)) $error("tage_predictor: EntryBits does not match entry_t");
    if (TABLES != 4) $error("tage_predictor: expects four tables");
    if (TAG_BITS < UseAltIdxBits) $error("tage_predictor: TAG_BITS must be at least UseAltIdxBits");
    if (LOOP_PRED_EN && (HIST1 != 6 || INDEX_BITS < 9 || TAG_BITS < 10))
      $error("tage_predictor: LOOP_PRED_EN requires HIST1==6, INDEX_BITS>=9, TAG_BITS>=10");
  end
`ifndef FORMAL
  // Defining-expression checks on registered training qualifiers (active in
  // simulation builds). The external fold-index contract is checked in
  // if_stage under its reset-seen and non-reset gate.
  logic train_qualifiers_armed_q = 1'b0;
  logic train_alt_taken_sim_q;
  logic [TABLES-1:0] ref_provider;
  logic [TABLES-1:0] ref_alt;
  logic [TABLES-1:0] ref_above;
  logic [TABLES-1:0] ref_owned;
  logic [TABLES-1:0] ref_ctr_taken;
  logic [TABLES-1:0] ref_weak_u0;
  logic [TABLES-1:0] ref_alt_upd;
  logic ref_found;
  logic ref_alt_found;
  logic ref_prov_owned;
  logic ref_prov_ctr_taken;
  logic ref_prov_weak_u0;
  logic ref_raw_prov_taken;
  always_comb begin
    ref_provider       = '0;
    ref_alt            = '0;
    ref_above          = '0;
    ref_found          = 1'b0;
    ref_alt_found      = 1'b0;
    ref_prov_owned     = 1'b0;
    ref_prov_ctr_taken = 1'b0;
    ref_prov_weak_u0   = 1'b0;
    for (int t = 0; t < TABLES; t++) begin
      entry_t cur_s;
      cur_s = cur[t];
      ref_owned[t] = cur_s.valid && (cur_s.tag == train_lookup_q.tag[t]);
      ref_ctr_taken[t] = cur_s.ctr[CtrBits-1];
      ref_weak_u0[t] = ref_owned[t] && (cur_s.useful == '0) &&
          ((cur_s.ctr == CtrWeakTaken) || (cur_s.ctr == CtrWeakNotTaken));
    end
    for (int t = TABLES - 1; t >= 0; t--) begin
      if (!ref_found && train_lookup_q.hit[t]) begin
        ref_provider[t]    = 1'b1;
        ref_found          = 1'b1;
        ref_prov_owned     = ref_owned[t];
        ref_prov_ctr_taken = ref_ctr_taken[t];
        ref_prov_weak_u0   = ref_weak_u0[t];
      end else if (!ref_found) begin
        ref_above[t] = 1'b1;
      end else if (!ref_alt_found && train_lookup_q.hit[t]) begin
        ref_alt[t]    = 1'b1;
        ref_alt_found = 1'b1;
      end
    end
    ref_raw_prov_taken = (ref_prov_owned &&
                          (LOOP_PRED_EN ||
                           (USE_ALT_ON_NA && train_lookup_q.alt_tagged &&
                            (train_lookup_q.taken == train_alt_taken_sim_q)))) ?
                         ref_prov_ctr_taken : train_lookup_q.taken;
    for (int t = 0; t < TABLES; t++) begin
      ref_alt_upd[t] = UPDATE_ALT_ON_WEAK && ref_alt[t] && ref_owned[t] && ref_prov_weak_u0;
    end
  end
  always_ff @(posedge i_clk) begin
    train_qualifiers_armed_q <= 1'b1;
    train_alt_taken_sim_q    <= i_train_alt_taken;
    if (train_qualifiers_armed_q && train_valid_q && !$isunknown(
            {
              provider,
              above,
              owned,
              alt_upd,
              alloc,
              useful_down,
              useful_update,
              useful_value,
              ref_provider,
              ref_above,
              ref_owned,
              ref_alt_upd,
              ref_raw_prov_taken,
              train_lookup_q.taken,
              train_alt_taken_sim_q,
              train_taken_q
            }
        )) begin
      p_train_provider_matches_lookup : assert (provider == ref_provider);
      p_train_above_matches_lookup : assert (above == ref_above);
      p_train_owned_matches_row : assert (owned == ref_owned);
      p_train_alt_upd_matches : assert (alt_upd == ref_alt_upd);
      p_train_alloc_cap : assert ($countones(alloc) <= ALLOC_MAX);
      p_train_write_sources_disjoint :
      assert (((provider & alt_upd) == '0) && ((provider & alloc) == '0) &&
              ((provider & useful_down) == '0) && ((alt_upd & alloc) == '0) &&
              ((alt_upd & useful_down) == '0) && ((alloc & useful_down) == '0));
      p_train_useful_update_matches :
      assert (useful_update == (ref_raw_prov_taken != train_alt_taken_sim_q));
      p_train_useful_value_matches : assert (useful_value == (ref_raw_prov_taken == train_taken_q));
    end
  end
`endif
`endif

endmodule : tage_predictor
