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
 * Post-flop 64-entry 2-way tagged loop predictor (2 banks x 16 sets x 2 ways).
 *
 * Looks up history-free PC keys (extracted post-flop from TAGE Table 0's index
 * and tag) in parallel with TAGE's select_match, adding zero LUTs to
 * lookup_fresh_q. Each entry tracks a branch's body direction, learned fixed
 * trip count, committed iteration count, 3-bit confidence, 2-bit replacement
 * age, and a safe-body override qualifier.
 *
 * Training (commit): follows the same two-stage read-then-registered-write
 * pipeline with write-through bypass as tage_predictor, so distributed RAM
 * write ports are driven directly from flops, back-to-back trainings see each
 * other immediately, and a post-flop lookup captured at edge k observes all
 * trainings up through edge k-1 (matching use_alt_on_na and ScalarTage).
 *   - On a miss that mispredicts, allocates into an invalid or zero-age way
 *     (otherwise decrements both ways' age), seeding body direction = !taken.
 *   - On a hit where taken == dir, increments cur (saturating at IterMax).
 *     A misprediction while ready (false exit override) clears confidence
 *     and keeps the trip count even on overrun. Any other overrun clears
 *     both confidence and trip. Either penalty decrements age once.
 *   - On a hit where taken != dir:
 *       * If cur == 0, flips dir to taken and sets cur = 1 (self-aligning a
 *         cold first-iteration allocation to the loop's true body direction).
 *       * If cur == trip (with trip != 0), increments confidence on mispredicted
 *         exits during learning or on correct ready exits; a ready exit that
 *         still mispredicts (e.g. tight-loop in-flight lag) clears body_ok and
 *         backs off confidence by 2.
 *       * Otherwise learns trip = cur with conf = 1 on a mispredicted exit
 *         when conf == 0, or resets confidence to 0 when the trip changes.
 *   - Precomputes ready, ov_en (exit cur == trip, or safe body with
 *     body_ok && cur + BODY_MARGIN < trip), and pred_taken at write time so
 *     the post-flop lookup path uses zero wide iteration comparators.
 *
 * Halfword key: with HALFWORD_KEY set, bit 0 of the 9-bit tag distinguishes
 * lower vs upper halfwords within the same set, mirroring tage_predictor.
 */
module loop_predictor #(
    parameter int unsigned NUM_BANKS = 2,
    parameter int unsigned SET_BITS = 4,
    parameter int unsigned WAYS = 2,
    parameter int unsigned TAG_BITS = 9,
    parameter int unsigned ITER_BITS = 10,
    parameter int unsigned CONF_BITS = 3,
    parameter int unsigned CONF_THRESH = 2,
    parameter int unsigned MIN_TRIP = 4,
    parameter int unsigned BODY_MARGIN = 1,
    parameter int unsigned AGE_BITS = 2,
    parameter bit HALFWORD_KEY = 1'b1
) (
    input logic i_clk,

    // Post-flop lookup (parallel to TAGE select_match).
    input logic i_lookup_capture_q,
    input logic [NUM_BANKS-1:0][SET_BITS-1:0] i_lookup_set,
    input logic [NUM_BANKS-1:0][TAG_BITS-1:0] i_lookup_tag,
    output logic [NUM_BANKS-1:0] o_override_valid_lower,
    output logic [NUM_BANKS-1:0] o_override_taken_lower,
    output logic [NUM_BANKS-1:0] o_override_valid_upper,
    output logic [NUM_BANKS-1:0] o_override_taken_upper,

    // Commit training (from tage_predictor's i_train_* port).
    input logic                i_train_valid,
    input logic                i_train_bank,
    input logic [SET_BITS-1:0] i_train_set,
    input logic [TAG_BITS-1:0] i_train_tag,
    input logic                i_train_taken,
    input logic                i_train_mispredicted
);

  localparam int unsigned SetsPerBank = 1 << SET_BITS;
  localparam logic [ITER_BITS-1:0] IterMax = '1;
  localparam logic [ITER_BITS-1:0] MinTripVal = ITER_BITS'(MIN_TRIP);
  localparam logic [ITER_BITS:0] BodyMarginExt = (ITER_BITS + 1)'(BODY_MARGIN);
  localparam logic [CONF_BITS-1:0] ConfMax = '1;
  localparam logic [CONF_BITS-1:0] ConfThreshVal = CONF_BITS'(CONF_THRESH);
  localparam logic [AGE_BITS-1:0] AgeMax = '1;

`ifdef FROST_RANDOM_START
  localparam bit RandomStart = 1'b1;
`else
  localparam bit RandomStart = 1'b0;
`endif

  typedef struct packed {
    logic                 valid;
    logic                 ready;
    logic                 ov_en;
    logic                 pred_taken;
    logic                 body_ok;
    logic [TAG_BITS-1:0]  tag;
    logic [ITER_BITS-1:0] trip;
    logic [ITER_BITS-1:0] cur;
    logic [CONF_BITS-1:0] conf;
    logic [AGE_BITS-1:0]  age;
    logic                 dir;
  } loop_entry_t;

  // Six single-bit flags plus the tag, two iteration counts, confidence and age.
  localparam int unsigned EntryBits  = 6 + TAG_BITS + 2 * ITER_BITS + CONF_BITS + AGE_BITS;
  localparam int unsigned SetRowBits = WAYS * EntryBits;

  // ===========================================================================
  // 2-bank x 16-set x 2-way commit-trained loop table in distributed RAM
  // ===========================================================================
  logic [NUM_BANKS-1:0][     WAYS-1:0][EntryBits-1:0] lk_set_raw;
  logic [NUM_BANKS-1:0][     WAYS-1:0][EntryBits-1:0] tr_set_raw;
  logic [NUM_BANKS-1:0]                               write_we_q = RandomStart ? 'x : '0;
  logic [ SET_BITS-1:0]                               write_set_q;
  logic [     WAYS-1:0][EntryBits-1:0]                write_row_q;

  for (genvar b = 0; b < NUM_BANKS; b++) begin : gen_bank
    (* ram_style = "distributed" *) logic [SetRowBits-1:0] set_ram[SetsPerBank];

`ifdef FROST_RANDOM_START
    initial begin
      for (int row = 0; row < SetsPerBank; row++) begin
        for (int chunk = 0; chunk < (SetRowBits + 31) / 32; chunk++) begin
          set_ram[row] = (set_ram[row] << 32) | SetRowBits'($urandom);
        end
      end
    end
`else
    initial begin
      for (int row = 0; row < SetsPerBank; row++) set_ram[row] = '0;
    end
`endif

    always_ff @(posedge i_clk) begin
      if (write_we_q[b]) set_ram[write_set_q] <= write_row_q;
    end

    assign lk_set_raw[b] = set_ram[i_lookup_set[b]];
    assign tr_set_raw[b] = set_ram[i_train_set];
  end

  // ===========================================================================
  // Commit training read stage (with 1-cycle write-through bypass) + write reg
  // ===========================================================================
  // Each way computes its hit update in parallel with the tag comparison.
  // The match selects the result only after the counter and override logic.
  function automatic loop_entry_t train_hit(input loop_entry_t entry, input logic taken,
                                            input logic mispredicted);
    loop_entry_t result;
    logic was_ready, overrun, safe_body;

    result = entry;
    was_ready = entry.valid && (entry.conf >= ConfThreshVal) && (entry.trip >= MinTripVal);
    // The saturating increment exceeds a learned trip exactly when the
    // current count has reached it and the trip is below saturation.
    overrun = (entry.trip != '0) && (entry.trip != IterMax) && (entry.cur >= entry.trip);
    if (taken == entry.dir) begin
      // Loop body continues.
      if (entry.cur != IterMax) result.cur = entry.cur + ITER_BITS'(1);
      else result.cur = IterMax;

      if (was_ready && mispredicted) begin
        // False exit override: drop confidence immediately.
        result.conf = '0;
        if (entry.age != '0) result.age = entry.age - AGE_BITS'(1);
      end else if (overrun) begin
        // Exceeded learned trip count: reset confidence and trip.
        result.conf = '0;
        result.trip = '0;
        if (entry.age != '0) result.age = entry.age - AGE_BITS'(1);
      end
    end else begin
      // Opposite direction from tracked body direction.
      if (entry.cur == '0) begin
        // Consecutive opposite outcome at iter 0: flip tracked body dir.
        result.dir     = taken;
        result.cur     = ITER_BITS'(1);
        result.conf    = '0;
        result.trip    = '0;
        result.body_ok = 1'b1;
        if (entry.age != '0) result.age = entry.age - AGE_BITS'(1);
      end else if (entry.cur == IterMax) begin
        result.conf = '0;
        result.trip = '0;
        result.cur  = '0;
      end else if ((entry.trip != '0) && (entry.cur == entry.trip)) begin
        // Exact trip match.
        if (was_ready) begin
          if (mispredicted) begin
            // Ready exit still mispredicted (in-flight lag): disable body
            // override and back off confidence.
            result.body_ok = 1'b0;
            result.conf    = (entry.conf >= CONF_BITS'(2)) ? (entry.conf - CONF_BITS'(2)) : '0;
          end else begin
            result.conf = (entry.conf == ConfMax) ? ConfMax : (entry.conf + CONF_BITS'(1));
            result.age  = AgeMax;
          end
        end else if (mispredicted) begin
          // Build confidence toward override on mispredicted exits.
          result.conf = (entry.conf == ConfMax) ? ConfMax : (entry.conf + CONF_BITS'(1));
          result.age  = AgeMax;
        end
        result.cur = '0;
      end else if (entry.conf == '0) begin
        if (mispredicted) begin
          result.trip    = entry.cur;
          result.conf    = CONF_BITS'(1);
          result.body_ok = 1'b1;
          result.age     = AgeMax;
        end
        result.cur = '0;
      end else begin
        // Trip count changed while confident/learning: drop confidence.
        result.trip    = entry.cur;
        result.conf    = '0;
        result.body_ok = 1'b1;
        if (entry.age != '0) result.age = entry.age - AGE_BITS'(1);
        result.cur = '0;
      end
    end

    result.ready = result.valid && (result.conf >= ConfThreshVal) && (result.trip >= MinTripVal);
    safe_body = result.body_ok && (({1'b0, result.cur} + BodyMarginExt) < {1'b0, result.trip});
    result.ov_en = result.ready && ((result.cur == result.trip) || safe_body);
    result.pred_taken = (result.cur == result.trip) ? !result.dir : result.dir;
    train_hit = result;
  endfunction

  logic tr_bypass_hit;
  logic [WAYS-1:0][EntryBits-1:0] tr_row_read;
  // Separate structs keep field selects on the two ways unambiguous in synthesis.
  loop_entry_t tr_way0, tr_way1;
  loop_entry_t tr_next0, tr_next1;
  loop_entry_t tr_fresh;
  logic [WAYS-1:0] tr_match;
  logic tr_hit;
  logic tr_write_en;
  logic tr_alloc_done;
  logic tr_victim;
  logic [NUM_BANKS-1:0] tr_write_we;
  logic [WAYS-1:0][EntryBits-1:0] tr_write_row;

  assign tr_bypass_hit = (i_train_bank ? write_we_q[1] : write_we_q[0]) &&
                         (write_set_q == i_train_set);
  assign tr_row_read = tr_bypass_hit ? write_row_q : (i_train_bank ? tr_set_raw[1] : tr_set_raw[0]);

  always_comb begin
    tr_way0 = tr_row_read[0];
    tr_way1 = tr_row_read[1];
    tr_match[0] = tr_way0.valid && (tr_way0.tag == i_train_tag);
    tr_match[1] = tr_way1.valid && (tr_way1.tag == i_train_tag);
    tr_next0 = tr_way0;
    tr_next1 = tr_way1;
    tr_hit = |tr_match;
    tr_fresh = '0;
    tr_write_en = 1'b0;
    tr_alloc_done = 1'b0;
    tr_victim = 1'b0;

    if (tr_hit) begin
      // Way zero has priority even if both tags match.
      if (tr_match[0]) tr_next0 = train_hit(tr_way0, i_train_taken, i_train_mispredicted);
      else tr_next1 = train_hit(tr_way1, i_train_taken, i_train_mispredicted);
      tr_write_en = i_train_valid;
    end else if (i_train_valid && i_train_mispredicted) begin
      // Miss on misprediction: allocate into invalid or age-0 way, else age down.
      if (!tr_way0.valid) begin
        tr_alloc_done = 1'b1;
        tr_victim = 1'b0;
      end else if (!tr_way1.valid) begin
        tr_alloc_done = 1'b1;
        tr_victim = 1'b1;
      end else if (tr_way0.age == '0) begin
        tr_alloc_done = 1'b1;
        tr_victim = 1'b0;
      end else if (tr_way1.age == '0) begin
        tr_alloc_done = 1'b1;
        tr_victim = 1'b1;
      end

      tr_write_en = 1'b1;
      if (tr_alloc_done) begin
        tr_fresh.valid      = 1'b1;
        tr_fresh.ready      = 1'b0;
        tr_fresh.ov_en      = 1'b0;
        tr_fresh.pred_taken = !i_train_taken;
        tr_fresh.body_ok    = 1'b1;
        tr_fresh.tag        = i_train_tag;
        tr_fresh.trip       = '0;
        tr_fresh.cur        = '0;
        tr_fresh.conf       = '0;
        tr_fresh.age        = AgeMax;
        tr_fresh.dir        = !i_train_taken;
        if (tr_victim) tr_next1 = tr_fresh;
        else tr_next0 = tr_fresh;
      end else begin
        if (tr_way0.age != '0) tr_next0.age = tr_way0.age - AGE_BITS'(1);
        if (tr_way1.age != '0) tr_next1.age = tr_way1.age - AGE_BITS'(1);
      end
    end
  end

  assign tr_write_we[0]  = tr_write_en && !i_train_bank;
  assign tr_write_we[1]  = tr_write_en && i_train_bank;
  assign tr_write_row[0] = tr_next0;
  assign tr_write_row[1] = tr_next1;

  always_ff @(posedge i_clk) begin
    write_we_q  <= tr_write_we;
    write_set_q <= i_train_set;
    write_row_q <= tr_write_row;
  end

  // ===========================================================================
  // Post-flop lookup matching (zero 10-bit comparators on lookup path)
  // ===========================================================================
  logic [NUM_BANKS-1:0][1:0] ov_valid_live;
  logic [NUM_BANKS-1:0][1:0] ov_taken_live;

  for (genvar b = 0; b < NUM_BANKS; b++) begin : gen_lk_bank
    loop_entry_t e0;
    loop_entry_t e1;
    logic [1:0] hi_match;
    logic [1:0] hit_lo;
    logic [1:0] hit_hi;
    assign e0 = lk_set_raw[b][0];
    assign e1 = lk_set_raw[b][1];

    if (HALFWORD_KEY) begin : gen_lk_hw
      assign hi_match[0] =
          e0.valid && e0.ov_en && (e0.tag[TAG_BITS-1:1] == i_lookup_tag[b][TAG_BITS-1:1]);
      assign hi_match[1] =
          e1.valid && e1.ov_en && (e1.tag[TAG_BITS-1:1] == i_lookup_tag[b][TAG_BITS-1:1]);
      assign hit_lo[0] = hi_match[0] && (e0.tag[0] == i_lookup_tag[b][0]);
      assign hit_lo[1] = hi_match[1] && (e1.tag[0] == i_lookup_tag[b][0]);
      assign hit_hi[0] = hi_match[0] && (e0.tag[0] != i_lookup_tag[b][0]);
      assign hit_hi[1] = hi_match[1] && (e1.tag[0] != i_lookup_tag[b][0]);
    end else begin : gen_lk_word
      assign hi_match  = '0;
      assign hit_lo[0] = e0.valid && e0.ov_en && (e0.tag == i_lookup_tag[b]);
      assign hit_lo[1] = e1.valid && e1.ov_en && (e1.tag == i_lookup_tag[b]);
      assign hit_hi    = hit_lo;
    end

    assign ov_valid_live[b][0] = |hit_lo;
    assign ov_taken_live[b][0] = hit_lo[0] ? e0.pred_taken : e1.pred_taken;

    if (HALFWORD_KEY) begin : gen_lk_hi_mux
      assign ov_valid_live[b][1] = |hit_hi;
      assign ov_taken_live[b][1] = hit_hi[0] ? e0.pred_taken : e1.pred_taken;
    end else begin : gen_lk_hi_copy
      assign ov_valid_live[b][1] = ov_valid_live[b][0];
      assign ov_taken_live[b][1] = ov_taken_live[b][0];
    end
  end

  // Hold override outputs cleanly across i_lookup_capture == 0 cycles.
  // Inside if_stage.sv, i_lookup_capture is tied high so held flops optimize away.
  logic [NUM_BANKS-1:0][1:0] ov_valid_held_q = RandomStart ? 'x : '0;
  logic [NUM_BANKS-1:0][1:0] ov_taken_held_q = RandomStart ? 'x : '0;
  logic [NUM_BANKS-1:0][1:0] ov_valid_out;
  logic [NUM_BANKS-1:0][1:0] ov_taken_out;

  assign ov_valid_out = i_lookup_capture_q ? ov_valid_live : ov_valid_held_q;
  assign ov_taken_out = i_lookup_capture_q ? ov_taken_live : ov_taken_held_q;

  always_ff @(posedge i_clk) begin
    ov_valid_held_q <= ov_valid_out;
    ov_taken_held_q <= ov_taken_out;
  end

  for (genvar b = 0; b < NUM_BANKS; b++) begin : gen_ports
    assign o_override_valid_lower[b] = ov_valid_out[b][0];
    assign o_override_taken_lower[b] = ov_taken_out[b][0];
    assign o_override_valid_upper[b] = ov_valid_out[b][1];
    assign o_override_taken_upper[b] = ov_taken_out[b][1];
  end

`ifndef SYNTHESIS
  initial begin
    if (NUM_BANKS != 2 || WAYS != 2) $error("loop_predictor: expects NUM_BANKS==2 and WAYS==2");
    if (TAG_BITS < 2) $error("loop_predictor: TAG_BITS must be at least 2");
  end
`endif

endmodule : loop_predictor
