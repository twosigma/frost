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
 * The tagged predictor's training write-back (tage_predictor.sv). A provider
 * whose entry in the training copy does not hold the branch has that entry
 * written back as read. The reference write enable below is the one without
 * the write-back: (provider && owned) || alt_upd || allocate || usefulness
 * decrement.
 *
 * Inputs are free. The watched entry is any bank and index (the same for every
 * table), and the properties hold for each table's entry there.
 *
 * EQUAL_START = 1: the watched entry's two copies are equal at the start.
 *   - The copies stay equal: every write goes to both.
 *   - Every reference write is made, with the same data (one data net feeds
 *     both).
 *   - Where only the write-back writes the watched entry, it writes the value
 *     both copies hold, so the next contents of both copies equal the next
 *     contents under the reference write enable.
 *   - A training whose saved lookup names the table as provider writes the
 *     provider's entry.
 *   - The training read, which the next cycle's training registers take, equals
 *     the read under the reference write enable (its write-through compares
 *     the write enable).
 * Together: while the copies are equal, every table entry follows the same
 * next-state function as with the reference write enable, and so do the
 * training registers; the write data, the lookup path and every other
 * register are unchanged logic, so the predictor's state and outputs match
 * the predictor without the write-back cycle for cycle.
 *
 * EQUAL_START = 0: the watched entry's copies differ at the start. Once the
 * predictor writes the entry, its copies are equal. The table contents and
 * the training registers are arbitrary when the first write can come, so a
 * short bounded check covers that write from every state; equal copies then
 * stay equal by the EQUAL_START = 1 proof.
 */
module tage_copy_convergence_formal #(
    parameter bit EQUAL_START = 1'b1
) (
    input logic                                                     i_clk,
    input logic                    [  riscv_pkg::TageLookupHiBit:2] i_lookup_word,
    input logic                    [riscv_pkg::TageDirHistBits-1:0] i_lookup_hist,
    input logic                                                     i_lookup_capture,
    input logic                                                     i_train_valid,
    input riscv_pkg::tage_lookup_t                                  i_train_lookup,
    input logic                                                     i_train_bank,
    input logic                                                     i_train_alt_taken,
    input logic                                                     i_train_taken,
    input logic                                                     i_train_mispredicted,
    // The watched entry: free on the first cycle, then held.
    input logic                                                     i_watch_bank,
    input logic                    [  riscv_pkg::TageIndexBits-1:0] i_watch_index
);

  localparam int unsigned IndexBits = riscv_pkg::TageIndexBits;
  localparam int unsigned Tables = riscv_pkg::TageTables;
  // {valid, tag, 3-bit counter, 2-bit usefulness}, as tage_predictor's entry_t.
  localparam int unsigned EntryBits = 1 + riscv_pkg::TageTagBits + 3 + 2;

  riscv_pkg::tage_lookup_t f_bank0;
  riscv_pkg::tage_lookup_t f_bank1;
  riscv_pkg::tage_match_t  f_bank0_upper;
  riscv_pkg::tage_match_t  f_bank1_upper;

  tage_predictor dut (
      .i_clk,
      .i_lookup_word,
      .i_lookup_hist,
      .i_lookup_capture,
      .o_lookup_word(),
      .o_lookup_word_next(),
      .o_lookup_hist(),
      .o_bank0(f_bank0),
      .o_bank1(f_bank1),
      .o_bank0_upper(f_bank0_upper),
      .o_bank1_upper(f_bank1_upper),
      .i_train_valid,
      .i_train_lookup,
      .i_train_bank,
      .i_train_alt_taken,
      .i_train_taken,
      .i_train_mispredicted
  );

  logic f_bank;
  logic [IndexBits-1:0] f_index;
  logic f_bank_q;
  logic [IndexBits-1:0] f_index_q;
  assign f_bank  = i_watch_bank;
  assign f_index = i_watch_index;
  always_ff @(posedge i_clk) begin
    f_bank_q  <= i_watch_bank;
    f_index_q <= i_watch_index;
  end

  // The watched entry of each table, in the lookup copy and the training copy,
  // the reference write enable, and whether a write lands on the watched entry.
  logic [Tables-1:0][EntryBits-1:0] f_lookup;
  logic [Tables-1:0][EntryBits-1:0] f_train;
  logic [Tables-1:0] f_reference_write;
  logic [Tables-1:0] f_provider;
  logic [Tables-1:0] f_at_watched;
  for (genvar t = 0; t < Tables; t++) begin : gen_watch
    assign f_lookup[t] = f_bank ? dut.gen_bank[1].gen_table[t].u_lookup_copy.ram[f_index] :
                                  dut.gen_bank[0].gen_table[t].u_lookup_copy.ram[f_index];
    assign f_train[t] = f_bank ? dut.gen_bank[1].gen_table[t].u_train_copy.ram[f_index] :
                                 dut.gen_bank[0].gen_table[t].u_train_copy.ram[f_index];
    assign f_reference_write[t] = dut.train_valid_q &&
        ((dut.provider[t] && dut.owned[t]) || dut.alt_upd[t] || dut.alloc[t] ||
         (dut.useful_down[t] && (dut.gen_write[t].entry.useful != '0)));
    assign f_at_watched[t] = (dut.write_bank == f_bank) && (dut.write_index[t] == f_index);
  end
  assign f_provider = dut.provider;

  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;

  always_comb begin
    if (!f_past_valid) begin
      if (EQUAL_START) begin
        assume (f_lookup == f_train);
      end else begin
        assume (f_lookup != f_train);
      end
    end else begin
      assume (f_bank == f_bank_q && f_index == f_index_q);
    end
  end

  for (genvar t = 0; t < Tables; t++) begin : gen_table
    logic write_watched;
    logic reference_write_watched;
    logic written_q = 1'b0;
    logic [IndexBits-1:0] train_read_index;
    logic [EntryBits-1:0] training_read;
    logic [EntryBits-1:0] reference_read;
    assign write_watched = dut.write_any[t] && f_at_watched[t];
    assign reference_write_watched = f_reference_write[t] && f_at_watched[t];
    always_ff @(posedge i_clk) if (write_watched) written_q <= 1'b1;
    assign train_read_index = i_train_lookup.index[t];
    assign training_read = dut.read_entry[t];
    assign reference_read = (f_reference_write[t] && (dut.write_bank == i_train_bank) &&
                             (dut.write_index[t] == train_read_index)) ? dut.write_entry[t] :
        i_train_bank ? dut.train_entry[t][1] : dut.train_entry[t][0];

    always_comb begin
      if (f_past_valid) begin
        p_write_we_matches_bank : assert (!dut.write_we_q[t][!dut.write_bank]);
        p_reference_write_kept : assert (!f_reference_write[t] || dut.write_any[t]);
        p_provider_written : assert (!(dut.train_valid_q && f_provider[t]) || dut.write_any[t]);
      end
      if (EQUAL_START) begin
        p_copies_equal : assert (f_lookup[t] == f_train[t]);
        // The training registers hold what the previous edge read, so the
        // first cycle (any register state) is excluded.
        if (f_past_valid) begin
          p_next_train_matches_reference :
          assert ((write_watched ? dut.write_entry[t] : f_train[t]) ==
                  (reference_write_watched ? dut.write_entry[t] : f_train[t]));
          p_next_lookup_matches_reference :
          assert ((write_watched ? dut.write_entry[t] : f_lookup[t]) ==
                  (reference_write_watched ? dut.write_entry[t] : f_lookup[t]));
          p_training_read_matches_reference : assert (training_read == reference_read);
          // Non-vacuity: a write-back the reference does not make, with equal copies.
          c_writeback_equal_copies : cover (write_watched && !reference_write_watched);
        end
      end else begin
        p_written_copies_equal : assert (!written_q || (f_lookup[t] == f_train[t]));
        // A lookup-only entry replaced by the write-back.
        c_writeback_converges :
        cover (write_watched && !reference_write_watched && (f_lookup[t] != f_train[t]));
      end
    end
  end

  // Dynamic use_alt_on_na selector formal properties (default USE_ALT_ON_NA=1):
  // verify saturating signed [-8, +7] counter update, post-flop override
  // condition (useful==0 && ctr in {3,4} && alt_tagged && cnt>=0), and
  // reconstructed raw_prov_taken usefulness training.
  if (EQUAL_START) begin : gen_use_alt_formal
    localparam int unsigned UseAltBits = 4;
    localparam int unsigned UseAltEntries = 16;
    localparam logic [UseAltBits-1:0] UseAltMax = 4'h7;
    localparam logic [UseAltBits-1:0] UseAltMin = 4'h8;

    logic [UseAltEntries-1:0][UseAltBits-1:0] f_ualt_prev_q;
    logic [UseAltEntries-1:0][UseAltBits-1:0] f_ualt_expect_q;
    logic f_ualt_inc_q;
    logic f_ualt_dec_q;
    logic f_ualt_sat_max_q;
    logic f_ualt_sat_min_q;
    logic f_train_prov_found;
    logic f_train_prov_owned;
    logic f_train_prov_ctr_taken;
    logic f_train_prov_weak_u0;
    logic f_train_raw_prov;
    logic f_train_useful_upd;
    logic f_train_useful_val;
    logic f_train_ualt_en;
    logic f_train_ualt_inc;
    logic [3:0] f_train_ualt_idx;
    logic [UseAltEntries-1:0][UseAltBits-1:0] f_ualt_next;
    logic [EntryBits-1:0] f_tr_row_bits;
    logic f_tr_valid;
    logic [riscv_pkg::TageTagBits-1:0] f_tr_tag;
    logic [2:0] f_tr_ctr;
    logic [1:0] f_tr_u;
    logic [UseAltBits-1:0] f_old_c;

    always_comb begin
      f_train_prov_found     = 1'b0;
      f_train_prov_owned     = 1'b0;
      f_train_prov_ctr_taken = 1'b0;
      f_train_prov_weak_u0   = 1'b0;
      f_tr_row_bits          = '0;
      f_tr_valid             = 1'b0;
      f_tr_tag               = '0;
      f_tr_ctr               = '0;
      f_tr_u                 = '0;
      for (int t = Tables - 1; t >= 0; t--) begin
        if (!f_train_prov_found && i_train_lookup.hit[t]) begin
          f_tr_row_bits = dut.read_entry[t];
          {f_tr_valid, f_tr_tag, f_tr_ctr, f_tr_u} = f_tr_row_bits;
          f_train_prov_found = 1'b1;
          f_train_prov_owned = f_tr_valid && (f_tr_tag == i_train_lookup.tag[t]);
          f_train_prov_ctr_taken = f_tr_ctr[2];
          f_train_prov_weak_u0 = f_train_prov_owned && (f_tr_u == 2'd0) &&
              ((f_tr_ctr == 3'd3) || (f_tr_ctr == 3'd4));
        end
      end
      // Under default LOOP_PRED_EN=1, any owned provider reconstructs its own
      // direction directly from its training-copy counter, independent of loop
      // RAM state.
      f_train_raw_prov = f_train_prov_owned ? f_train_prov_ctr_taken : i_train_lookup.taken;
      f_train_useful_upd = f_train_raw_prov != i_train_alt_taken;
      f_train_useful_val = f_train_raw_prov == i_train_taken;
      f_train_ualt_en = i_train_valid && f_train_prov_weak_u0 && i_train_lookup.alt_tagged &&
                        f_train_useful_upd;
      f_train_ualt_inc = !f_train_useful_val;
      f_train_ualt_idx = i_train_lookup.tag[0][3:0];
      f_old_c = dut.use_alt_on_na_q[f_train_ualt_idx];
      f_ualt_next = dut.use_alt_on_na_q;
      if (f_train_ualt_en) begin
        if (f_train_ualt_inc)
          f_ualt_next[f_train_ualt_idx] = (f_old_c == UseAltMax) ? f_old_c : f_old_c + 4'd1;
        else f_ualt_next[f_train_ualt_idx] = (f_old_c == UseAltMin) ? f_old_c : f_old_c - 4'd1;
      end
    end

    always_ff @(posedge i_clk) begin
      f_ualt_prev_q <= dut.use_alt_on_na_q;
      f_ualt_expect_q <= f_ualt_next;
      f_ualt_inc_q <= f_train_ualt_en && f_train_ualt_inc;
      f_ualt_dec_q <= f_train_ualt_en && !f_train_ualt_inc;
      f_ualt_sat_max_q <= f_train_ualt_en && f_train_ualt_inc && (f_old_c == UseAltMax);
      f_ualt_sat_min_q <= f_train_ualt_en && !f_train_ualt_inc && (f_old_c == UseAltMin);
    end

    // Reference lookup selection for both banks and both halfwords.
    logic [1:0][1:0] f_exp_taken;
    logic [1:0][1:0] f_got_taken;
    logic f_b0_overrode;
    logic f_b0_suppressed;
    logic f_b0_loop_overrode;
    logic f_lk_prov_hit, f_lk_alt_hit, f_lk_raw_tk, f_lk_alt_tk, f_lk_weak_u0;
    logic f_lk_tage_tk, f_lk_loop_v, f_lk_loop_tk;
    logic [3:0] f_lk_u_idx;
    logic [EntryBits-1:0] f_lk_row_bits;
    logic f_lk_valid;
    logic [riscv_pkg::TageTagBits-1:0] f_lk_tag, f_lk_want_tag;
    logic [2:0] f_lk_ctr;
    logic [1:0] f_lk_u;
    assign f_got_taken[0][0] = f_bank0.taken;
    assign f_got_taken[0][1] = f_bank0_upper.taken;
    assign f_got_taken[1][0] = f_bank1.taken;
    assign f_got_taken[1][1] = f_bank1_upper.taken;
    always_comb begin
      f_exp_taken        = '0;
      f_b0_overrode      = 1'b0;
      f_b0_suppressed    = 1'b0;
      f_b0_loop_overrode = 1'b0;
      f_lk_prov_hit      = 1'b0;
      f_lk_alt_hit       = 1'b0;
      f_lk_raw_tk        = 1'b0;
      f_lk_alt_tk        = 1'b0;
      f_lk_weak_u0       = 1'b0;
      f_lk_tage_tk       = 1'b0;
      f_lk_loop_v        = 1'b0;
      f_lk_loop_tk       = 1'b0;
      f_lk_u_idx         = '0;
      f_lk_row_bits      = '0;
      f_lk_valid         = 1'b0;
      f_lk_tag           = '0;
      f_lk_want_tag      = '0;
      f_lk_ctr           = '0;
      f_lk_u             = '0;
      for (int b = 0; b < 2; b++) begin
        for (int h = 0; h < 2; h++) begin
          f_lk_prov_hit = 1'b0;
          f_lk_alt_hit  = 1'b0;
          f_lk_raw_tk   = 1'b0;
          f_lk_alt_tk   = 1'b0;
          f_lk_weak_u0  = 1'b0;
          for (int t = Tables - 1; t >= 0; t--) begin
            f_lk_row_bits = dut.lookup_entry_q[t][b];
            {f_lk_valid, f_lk_tag, f_lk_ctr, f_lk_u} = f_lk_row_bits;
            f_lk_want_tag = dut.lookup_tag_q[t][b] ^ riscv_pkg::TageTagBits'(h);
            if (f_lk_valid && (f_lk_tag == f_lk_want_tag)) begin
              if (!f_lk_prov_hit) begin
                f_lk_prov_hit = 1'b1;
                f_lk_raw_tk   = f_lk_ctr[2];
                f_lk_weak_u0  = (f_lk_u == 2'd0) && ((f_lk_ctr == 3'd3) || (f_lk_ctr == 3'd4));
              end else if (!f_lk_alt_hit) begin
                f_lk_alt_hit = 1'b1;
                f_lk_alt_tk  = f_lk_ctr[2];
              end
            end
          end
          f_lk_u_idx = dut.lookup_tag_q[0][b][3:0] ^ 4'(h);
          if (f_lk_prov_hit && f_lk_weak_u0 && f_lk_alt_hit &&
              dut.use_alt_allow_presented[f_lk_u_idx]) begin
            f_lk_tage_tk = f_lk_alt_tk;
            if ((b == 0) && (h == 0) && (f_lk_alt_tk != f_lk_raw_tk)) f_b0_overrode = 1'b1;
          end else begin
            f_lk_tage_tk = f_lk_raw_tk;
            if ((b == 0) && (h == 0) && f_lk_prov_hit && f_lk_weak_u0 && f_lk_alt_hit &&
                (f_lk_alt_tk != f_lk_raw_tk) && !dut.use_alt_allow_presented[f_lk_u_idx])
              f_b0_suppressed = 1'b1;
          end
          f_lk_loop_v  = (h == 0) ? dut.loop_ov_valid_lower[b] : dut.loop_ov_valid_upper[b];
          f_lk_loop_tk = (h == 0) ? dut.loop_ov_taken_lower[b] : dut.loop_ov_taken_upper[b];
          if (f_lk_prov_hit && f_lk_loop_v) begin
            f_exp_taken[b][h] = f_lk_loop_tk;
            if ((b == 0) && (h == 0) && (f_lk_loop_tk != f_lk_tage_tk)) f_b0_loop_overrode = 1'b1;
          end else begin
            f_exp_taken[b][h] = f_lk_tage_tk;
          end
        end
      end
    end

    always_comb begin
      p_use_alt_override_exact : assert (f_got_taken == f_exp_taken);
      p_use_alt_raw_prov_training :
      assert ((dut.read_useful_update == f_train_useful_upd) &&
              (dut.read_useful_value == f_train_useful_val));
      p_loop_raw_prov_owned_independent :
      assert (!f_train_prov_owned || (dut.read_raw_prov_taken == f_train_prov_ctr_taken));
      if (f_past_valid) begin
        p_use_alt_next_exact : assert (dut.use_alt_on_na_q == f_ualt_expect_q);
        p_use_alt_sat_hold :
        assert (!(f_ualt_sat_max_q || f_ualt_sat_min_q) || (dut.use_alt_on_na_q == f_ualt_prev_q));
        c_use_alt_inc : cover (f_ualt_inc_q);
        c_use_alt_dec_suppress : cover (f_ualt_dec_q && f_b0_suppressed);
      end
      c_use_alt_override : cover (f_b0_overrode);
      c_use_alt_raw_prov_useful_up :
      cover (i_train_valid && f_train_prov_weak_u0 && i_train_lookup.alt_tagged &&
             (i_train_lookup.taken == i_train_alt_taken) &&
             f_train_useful_upd && f_train_useful_val);
      c_loop_override : cover (f_b0_loop_overrode);
      c_loop_raw_prov_useful_up :
      cover (i_train_valid && f_train_prov_owned && !i_train_lookup.alt_tagged &&
             (i_train_lookup.taken != f_train_prov_ctr_taken) &&
             f_train_useful_upd && !f_train_useful_val);
    end
  end

endmodule : tage_copy_convergence_formal
