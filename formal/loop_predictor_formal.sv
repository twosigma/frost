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
 * Formal harness for loop_predictor (64-entry 2-way post-flop tagged loop
 * predictor). Proves exact next-state training transitions (including idle
 * non-write preservation), post-flop lookup override selection across both
 * banks and halfwords, HALFWORD_KEY consistency, capture-low hold invariance,
 * confidence saturation, exceeded-trip reset, self-healing on false-exit and
 * lagged-exit mispredictions, body-direction flip on iter-0 opposite outcomes,
 * and age-based 2-way eviction.
 */
module loop_predictor_formal #(
    parameter bit HALFWORD_KEY = 1'b1,
    parameter bit FREE_INIT    = 1'b0
) (
    input logic            i_clk,
    input logic            i_lookup_capture_q,
    input logic [1:0][3:0] i_lookup_set,
    input logic [1:0][8:0] i_lookup_tag,
    input logic            i_train_valid,
    input logic            i_train_bank,
    input logic [3:0]      i_train_set,
    input logic [8:0]      i_train_tag,
    input logic            i_train_taken,
    input logic            i_train_mispredicted
);

  localparam int unsigned SetBits = 4;
  localparam int unsigned TagBits = 9;
  localparam int unsigned IterBits = 10;
  localparam int unsigned ConfBits = 3;
  localparam int unsigned ConfThresh = 2;
  localparam int unsigned MinTrip = 4;
  localparam int unsigned BodyMargin = 1;
  localparam int unsigned AgeBits = 2;

  localparam logic [IterBits-1:0] IterMax = '1;
  localparam logic [ConfBits-1:0] ConfMax = '1;
  localparam logic [AgeBits-1:0] AgeMax = '1;

  typedef struct packed {
    logic                valid;
    logic                ready;
    logic                ov_en;
    logic                pred_taken;
    logic                body_ok;
    logic [TagBits-1:0]  tag;
    logic [IterBits-1:0] trip;
    logic [IterBits-1:0] cur;
    logic [ConfBits-1:0] conf;
    logic [AgeBits-1:0]  age;
    logic                dir;
  } entry_t;
  localparam int unsigned EntryBits  = $bits(entry_t);
  localparam int unsigned SetRowBits = 2 * EntryBits;

  logic [1:0] o_ov_valid_lo;
  logic [1:0] o_ov_taken_lo;
  logic [1:0] o_ov_valid_hi;
  logic [1:0] o_ov_taken_hi;

  loop_predictor #(
      .HALFWORD_KEY(HALFWORD_KEY)
  ) dut (
      .i_clk,
      .i_lookup_capture_q,
      .i_lookup_set,
      .i_lookup_tag,
      .o_override_valid_lower(o_ov_valid_lo),
      .o_override_taken_lower(o_ov_taken_lo),
      .o_override_valid_upper(o_ov_valid_hi),
      .o_override_taken_upper(o_ov_taken_hi),
      .i_train_valid,
      .i_train_bank,
      .i_train_set,
      .i_train_tag,
      .i_train_taken,
      .i_train_mispredicted
  );

  logic f_past_valid = 1'b0;
  logic f_past_valid2 = 1'b0;
  logic [1:0] f_prev_ov_valid_lo_q;
  logic [1:0] f_prev_ov_taken_lo_q;
  logic [1:0] f_prev_ov_valid_hi_q;
  logic [1:0] f_prev_ov_taken_hi_q;

  logic [1:0] f_exp_we_q;
  logic [SetBits-1:0] f_exp_wset_q;
  logic [SetRowBits-1:0] f_exp_wrow_q;
  logic [1:0] f_prev_we_q;
  logic [SetBits-1:0] f_prev_wset_q;
  logic [SetRowBits-1:0] f_prev_wrow_q;

  logic f_cov_conf_sat_q;
  logic f_cov_exceed_reset_q;
  logic f_cov_false_exit_heal_q;
  logic f_cov_lag_exit_heal_q;
  logic f_cov_dir_flip_q;
  logic f_cov_age_evict_q;
  logic f_cov_learned_exit_ov_q;
  logic f_cov_safe_body_ov_q;
  logic f_cov_learned_exit_ov_q2;
  logic f_cov_safe_body_ov_q2;
  logic f_cov_wbank_q;
  logic [SetBits-1:0] f_cov_wset_q;
  logic [TagBits-1:0] f_cov_wtag_q;
  logic f_cov_wbank_q2;
  logic [SetBits-1:0] f_cov_wset_q2;
  logic [TagBits-1:0] f_cov_wtag_q2;

  // Combinational reference for lookup matching (both banks & both halfwords).
  logic [1:0] f_live_valid_lo;
  logic [1:0] f_live_taken_lo;
  logic [1:0] f_live_valid_hi;
  logic [1:0] f_live_taken_hi;
  logic [1:0] f_exp_valid_lo;
  logic [1:0] f_exp_taken_lo;
  logic [1:0] f_exp_valid_hi;
  logic [1:0] f_exp_taken_hi;

  logic [SetRowBits-1:0] f_lk_row0;
  logic [SetRowBits-1:0] f_lk_row1;
  entry_t f_lk_b0_w0, f_lk_b0_w1, f_lk_b1_w0, f_lk_b1_w1;
  entry_t f_lk_w0, f_lk_w1;
  logic f_lk_h0_lo, f_lk_h1_lo, f_lk_h0_hi, f_lk_h1_hi;
  logic [TagBits-1:0] f_lk_tag_lo, f_lk_tag_hi;

  assign f_lk_row0 = dut.gen_bank[0].set_ram[i_lookup_set[0]];
  assign f_lk_row1 = dut.gen_bank[1].set_ram[i_lookup_set[1]];
  assign {f_lk_b0_w1, f_lk_b0_w0} = f_lk_row0;
  assign {f_lk_b1_w1, f_lk_b1_w0} = f_lk_row1;

  always_comb begin
    f_live_valid_lo = '0;
    f_live_taken_lo = '0;
    f_live_valid_hi = '0;
    f_live_taken_hi = '0;
    f_lk_w0         = '0;
    f_lk_w1         = '0;
    f_lk_tag_lo     = '0;
    f_lk_tag_hi     = '0;
    f_lk_h0_lo      = 1'b0;
    f_lk_h1_lo      = 1'b0;
    f_lk_h0_hi      = 1'b0;
    f_lk_h1_hi      = 1'b0;
    for (int b = 0; b < 2; b++) begin
      f_lk_w0            = (b == 0) ? f_lk_b0_w0 : f_lk_b1_w0;
      f_lk_w1            = (b == 0) ? f_lk_b0_w1 : f_lk_b1_w1;
      f_lk_tag_lo        = i_lookup_tag[b];
      f_lk_tag_hi        = HALFWORD_KEY ? (i_lookup_tag[b] ^ TagBits'(1)) : i_lookup_tag[b];
      f_lk_h0_lo         = f_lk_w0.valid && f_lk_w0.ov_en && (f_lk_w0.tag == f_lk_tag_lo);
      f_lk_h1_lo         = f_lk_w1.valid && f_lk_w1.ov_en && (f_lk_w1.tag == f_lk_tag_lo);
      f_lk_h0_hi         = f_lk_w0.valid && f_lk_w0.ov_en && (f_lk_w0.tag == f_lk_tag_hi);
      f_lk_h1_hi         = f_lk_w1.valid && f_lk_w1.ov_en && (f_lk_w1.tag == f_lk_tag_hi);
      f_live_valid_lo[b] = f_lk_h0_lo || f_lk_h1_lo;
      f_live_taken_lo[b] = f_lk_h0_lo ? f_lk_w0.pred_taken : f_lk_w1.pred_taken;
      f_live_valid_hi[b] = f_lk_h0_hi || f_lk_h1_hi;
      f_live_taken_hi[b] = f_lk_h0_hi ? f_lk_w0.pred_taken : f_lk_w1.pred_taken;
    end
    f_exp_valid_lo = i_lookup_capture_q ? f_live_valid_lo : f_prev_ov_valid_lo_q;
    f_exp_taken_lo = i_lookup_capture_q ? f_live_taken_lo : f_prev_ov_taken_lo_q;
    f_exp_valid_hi = i_lookup_capture_q ? f_live_valid_hi : f_prev_ov_valid_hi_q;
    f_exp_taken_hi = i_lookup_capture_q ? f_live_taken_hi : f_prev_ov_taken_hi_q;
  end

  // Combinational reference for commit training on the addressed set
  // (including 1-cycle write-through bypass from dut.write_*_q).
  logic f_tr_bypass;
  logic [SetRowBits-1:0] f_tr_row_cur;
  entry_t f_tr_w0, f_tr_w1;
  entry_t f_tr_next_w0, f_tr_next_w1;
  entry_t f_tr_e, f_tr_en, f_tr_fresh;
  logic f_tr_m0, f_tr_m1, f_tr_hit, f_tr_hit_way, f_tr_was_ready, f_tr_safe_body;
  logic f_tr_will_write;
  logic f_ev_conf_sat;
  logic f_ev_exceed_reset;
  logic f_ev_false_exit_heal;
  logic f_ev_lag_exit_heal;
  logic f_ev_dir_flip;
  logic f_ev_age_evict;
  logic f_ev_learned_exit_ov;
  logic f_ev_safe_body_ov;

  assign f_tr_bypass = (i_train_bank ? dut.write_we_q[1] : dut.write_we_q[0]) &&
                       (dut.write_set_q == i_train_set);
  assign f_tr_row_cur = f_tr_bypass ? dut.write_row_q :
                        (i_train_bank ? dut.gen_bank[1].set_ram[i_train_set] :
                                        dut.gen_bank[0].set_ram[i_train_set]);
  assign {f_tr_w1, f_tr_w0} = f_tr_row_cur;

  always_comb begin
    f_tr_m0 = f_tr_w0.valid && (f_tr_w0.tag == i_train_tag);
    f_tr_m1 = f_tr_w1.valid && (f_tr_w1.tag == i_train_tag);
    f_tr_hit = f_tr_m0 || f_tr_m1;
    f_tr_hit_way = f_tr_m0 ? 1'b0 : 1'b1;
    f_tr_e = f_tr_hit_way ? f_tr_w1 : f_tr_w0;
    f_tr_en = f_tr_e;
    f_tr_fresh = '0;
    f_tr_was_ready = f_tr_e.valid && (f_tr_e.conf >= ConfBits'(ConfThresh)) &&
        (f_tr_e.trip >= IterBits'(MinTrip));
    f_tr_safe_body = 1'b0;

    f_tr_next_w0 = f_tr_w0;
    f_tr_next_w1 = f_tr_w1;
    f_tr_will_write = 1'b0;
    f_ev_conf_sat = 1'b0;
    f_ev_exceed_reset = 1'b0;
    f_ev_false_exit_heal = 1'b0;
    f_ev_lag_exit_heal = 1'b0;
    f_ev_dir_flip = 1'b0;
    f_ev_age_evict = 1'b0;
    f_ev_learned_exit_ov = 1'b0;
    f_ev_safe_body_ov = 1'b0;

    if (i_train_valid) begin
      if (f_tr_hit) begin
        if (i_train_taken == f_tr_e.dir) begin
          f_tr_en.cur = (f_tr_e.cur != IterMax) ? (f_tr_e.cur + IterBits'(1)) : IterMax;
          if (f_tr_was_ready && i_train_mispredicted) begin
            f_tr_en.conf = '0;
            if (f_tr_e.age != '0) f_tr_en.age = f_tr_e.age - AgeBits'(1);
            f_ev_false_exit_heal = 1'b1;
          end else if ((f_tr_e.trip != '0) && (f_tr_en.cur > f_tr_e.trip)) begin
            f_tr_en.conf = '0;
            f_tr_en.trip = '0;
            if (f_tr_e.age != '0) f_tr_en.age = f_tr_e.age - AgeBits'(1);
            f_ev_exceed_reset = 1'b1;
          end
        end else begin
          if (f_tr_e.cur == '0) begin
            f_tr_en.dir     = i_train_taken;
            f_tr_en.cur     = IterBits'(1);
            f_tr_en.conf    = '0;
            f_tr_en.trip    = '0;
            f_tr_en.body_ok = 1'b1;
            if (f_tr_e.age != '0) f_tr_en.age = f_tr_e.age - AgeBits'(1);
            f_ev_dir_flip = 1'b1;
          end else if (f_tr_e.cur == IterMax) begin
            f_tr_en.conf = '0;
            f_tr_en.trip = '0;
            f_tr_en.cur  = '0;
          end else if ((f_tr_e.trip != '0) && (f_tr_e.cur == f_tr_e.trip)) begin
            if (f_tr_was_ready) begin
              if (i_train_mispredicted) begin
                f_tr_en.body_ok = 1'b0;
                f_tr_en.conf = (f_tr_e.conf >= ConfBits'(2)) ? (f_tr_e.conf - ConfBits'(2)) : '0;
                f_ev_lag_exit_heal = 1'b1;
              end else begin
                if (f_tr_e.conf == ConfMax) f_ev_conf_sat = 1'b1;
                f_tr_en.conf = (f_tr_e.conf == ConfMax) ? ConfMax : (f_tr_e.conf + ConfBits'(1));
                f_tr_en.age  = AgeMax;
              end
            end else if (i_train_mispredicted) begin
              f_tr_en.conf = (f_tr_e.conf == ConfMax) ? ConfMax : (f_tr_e.conf + ConfBits'(1));
              f_tr_en.age  = AgeMax;
            end
            f_tr_en.cur = '0;
          end else if (f_tr_e.conf == '0) begin
            if (i_train_mispredicted) begin
              f_tr_en.trip    = f_tr_e.cur;
              f_tr_en.conf    = ConfBits'(1);
              f_tr_en.body_ok = 1'b1;
              f_tr_en.age     = AgeMax;
            end
            f_tr_en.cur = '0;
          end else begin
            f_tr_en.trip    = f_tr_e.cur;
            f_tr_en.conf    = '0;
            f_tr_en.body_ok = 1'b1;
            if (f_tr_e.age != '0) f_tr_en.age = f_tr_e.age - AgeBits'(1);
            f_tr_en.cur = '0;
          end
        end
        f_tr_en.ready = f_tr_en.valid && (f_tr_en.conf >= ConfBits'(ConfThresh)) &&
            (f_tr_en.trip >= IterBits'(MinTrip));
        f_tr_safe_body = f_tr_en.body_ok &&
            (({1'b0, f_tr_en.cur} + (IterBits + 1)'(BodyMargin)) < {1'b0, f_tr_en.trip});
        f_tr_en.ov_en = f_tr_en.ready && ((f_tr_en.cur == f_tr_en.trip) || f_tr_safe_body);
        f_tr_en.pred_taken = (f_tr_en.cur == f_tr_en.trip) ? !f_tr_en.dir : f_tr_en.dir;
        if (f_tr_en.ov_en && (f_tr_en.cur == f_tr_en.trip)) f_ev_learned_exit_ov = 1'b1;
        if (f_tr_en.ov_en && (f_tr_en.cur != f_tr_en.trip)) f_ev_safe_body_ov = 1'b1;
        if (f_tr_hit_way) f_tr_next_w1 = f_tr_en;
        else f_tr_next_w0 = f_tr_en;
        f_tr_will_write = 1'b1;
      end else if (i_train_mispredicted) begin
        f_tr_will_write       = 1'b1;
        f_tr_fresh.valid      = 1'b1;
        f_tr_fresh.ready      = 1'b0;
        f_tr_fresh.ov_en      = 1'b0;
        f_tr_fresh.pred_taken = !i_train_taken;
        f_tr_fresh.body_ok    = 1'b1;
        f_tr_fresh.tag        = i_train_tag;
        f_tr_fresh.trip       = '0;
        f_tr_fresh.cur        = '0;
        f_tr_fresh.conf       = '0;
        f_tr_fresh.age        = AgeMax;
        f_tr_fresh.dir        = !i_train_taken;
        if (!f_tr_w0.valid) begin
          f_tr_next_w0 = f_tr_fresh;
        end else if (!f_tr_w1.valid) begin
          f_tr_next_w1 = f_tr_fresh;
        end else if (f_tr_w0.age == '0) begin
          f_tr_next_w0   = f_tr_fresh;
          f_ev_age_evict = 1'b1;
        end else if (f_tr_w1.age == '0) begin
          f_tr_next_w1   = f_tr_fresh;
          f_ev_age_evict = 1'b1;
        end else begin
          f_tr_next_w0.age = f_tr_w0.age - AgeBits'(1);
          f_tr_next_w1.age = f_tr_w1.age - AgeBits'(1);
        end
      end
    end
  end

  logic [SetRowBits-1:0] f_ram_at_prev_w0;
  logic [SetRowBits-1:0] f_ram_at_prev_w1;
  assign f_ram_at_prev_w0 = dut.gen_bank[0].set_ram[f_prev_wset_q];
  assign f_ram_at_prev_w1 = dut.gen_bank[1].set_ram[f_prev_wset_q];

  always_ff @(posedge i_clk) begin
    f_past_valid             <= 1'b1;
    f_past_valid2            <= f_past_valid;
    f_prev_ov_valid_lo_q     <= o_ov_valid_lo;
    f_prev_ov_taken_lo_q     <= o_ov_taken_lo;
    f_prev_ov_valid_hi_q     <= o_ov_valid_hi;
    f_prev_ov_taken_hi_q     <= o_ov_taken_hi;
    f_exp_we_q               <= {f_tr_will_write && i_train_bank, f_tr_will_write && !i_train_bank};
    f_exp_wset_q             <= i_train_set;
    f_exp_wrow_q             <= {f_tr_next_w1, f_tr_next_w0};
    f_prev_we_q              <= dut.write_we_q;
    f_prev_wset_q            <= dut.write_set_q;
    f_prev_wrow_q            <= dut.write_row_q;
    f_cov_conf_sat_q         <= f_ev_conf_sat;
    f_cov_exceed_reset_q     <= f_ev_exceed_reset;
    f_cov_false_exit_heal_q  <= f_ev_false_exit_heal;
    f_cov_lag_exit_heal_q    <= f_ev_lag_exit_heal;
    f_cov_dir_flip_q         <= f_ev_dir_flip;
    f_cov_age_evict_q        <= f_ev_age_evict;
    f_cov_learned_exit_ov_q  <= f_ev_learned_exit_ov;
    f_cov_safe_body_ov_q     <= f_ev_safe_body_ov;
    f_cov_learned_exit_ov_q2 <= f_cov_learned_exit_ov_q;
    f_cov_safe_body_ov_q2    <= f_cov_safe_body_ov_q;
    f_cov_wbank_q            <= i_train_bank;
    f_cov_wset_q             <= i_train_set;
    f_cov_wtag_q             <= i_train_tag;
    f_cov_wbank_q2           <= f_cov_wbank_q;
    f_cov_wset_q2            <= f_cov_wset_q;
    f_cov_wtag_q2            <= f_cov_wtag_q;
  end

  always_comb begin
    if (!HALFWORD_KEY) begin
      p_word_mode_upper_matches_lower :
      assert ((o_ov_valid_hi == o_ov_valid_lo) && (o_ov_taken_hi == o_ov_taken_lo));
    end
    if (f_past_valid) begin
      p_write_stage_exact :
      assert ((dut.write_we_q == f_exp_we_q) &&
              (!(|f_exp_we_q) ||
               ((dut.write_set_q == f_exp_wset_q) && (dut.write_row_q == f_exp_wrow_q))));
      p_ram_land_exact :
      assert ((!f_prev_we_q[0] || (f_ram_at_prev_w0 == f_prev_wrow_q)) &&
              (!f_prev_we_q[1] || (f_ram_at_prev_w1 == f_prev_wrow_q)));
      p_ov_lower_exact :
      assert ((o_ov_valid_lo == f_exp_valid_lo) &&
              ((o_ov_taken_lo & o_ov_valid_lo) == (f_exp_taken_lo & f_exp_valid_lo)));
      p_ov_upper_exact :
      assert ((o_ov_valid_hi == f_exp_valid_hi) &&
              ((o_ov_taken_hi & o_ov_valid_hi) == (f_exp_taken_hi & f_exp_valid_hi)));
      p_capture_hold_exact :
      assert (i_lookup_capture_q ||
              ((o_ov_valid_lo == f_prev_ov_valid_lo_q) &&
               (o_ov_taken_lo == f_prev_ov_taken_lo_q) &&
               (o_ov_valid_hi == f_prev_ov_valid_hi_q) &&
               (o_ov_taken_hi == f_prev_ov_taken_hi_q)));

      c_learn_and_exit_override :
      cover (f_past_valid2 && f_cov_learned_exit_ov_q2 && i_lookup_capture_q && !f_cov_wbank_q2 &&
             (i_lookup_set[0] == f_cov_wset_q2) && (i_lookup_tag[0] == f_cov_wtag_q2) &&
             o_ov_valid_lo[0]);
      c_safe_body_override :
      cover (f_past_valid2 && f_cov_safe_body_ov_q2 && i_lookup_capture_q && !f_cov_wbank_q2 &&
             (i_lookup_set[0] == f_cov_wset_q2) && (i_lookup_tag[0] == f_cov_wtag_q2) &&
             o_ov_valid_lo[0]);
      c_exceeded_trip_reset : cover (f_cov_exceed_reset_q);
      c_false_exit_heal : cover (f_cov_false_exit_heal_q);
      c_lag_exit_heal : cover (f_cov_lag_exit_heal_q);
      c_dir_flip_iter0 : cover (f_cov_dir_flip_q);
      c_age_evict : cover (f_cov_age_evict_q);
      c_capture_low_hold : cover (!i_lookup_capture_q && o_ov_valid_lo[0]);
      if (FREE_INIT) begin
        c_conf_sat : cover (f_cov_conf_sat_q);
        if (HALFWORD_KEY) begin
          c_halfword_opposite :
          cover (i_lookup_capture_q && o_ov_valid_lo[0] && o_ov_valid_hi[0] &&
                 (o_ov_taken_lo[0] != o_ov_taken_hi[0]));
        end
      end
    end
  end

endmodule : loop_predictor_formal
