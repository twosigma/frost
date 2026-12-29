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

module predictor_table_twin_side (
    input logic i_clk,
    input predictor_table_twin_pkg::inputs_t i,
    output predictor_table_twin_pkg::outputs_t o,
    output predictor_table_twin_pkg::state_t state
);

`ifdef PREDICTOR_TWIN_DIRECTION
  logic [riscv_pkg::TageTables-1:0][riscv_pkg::TageIndexBits-1:0] fold;
  for (genvar t = 0; t < riscv_pkg::TageTables; t++) begin : gen_fold
    assign fold[t] = predictor_twin_fold_pkg::history_index_with_lengths(
        i.lookup_hist, t, 12, 24, 64, 128
    );
  end
  // Both candidate configurations disable the loop predictor. The
  // comparison only needs the tables on the reference side.
`ifdef PREDICTOR_TWIN_REFERENCE
  tage_predictor dut (
`elsif PREDICTOR_TWIN_HALFWORD
  tage_predictor #(
      .HIST1(12),
      .HIST2(24),
      .HIST3(64),
      .HIST4(128),
      .USE_EXTERNAL_FOLD_INDEX(1'b1),
      .HALFWORD_KEY(1'b1),
      .ALLOC_MAX(1),
      .UPDATE_ALT_ON_WEAK(1'b0),
      .USE_ALT_ON_NA(1'b0),
      .LOOP_PRED_EN(1'b0)
  ) dut (
      .i_lookup_fold_index(fold),
      .o_bank0_upper(o.bank0_upper), .o_bank1_upper(o.bank1_upper),
`else
  // The original has one entry per word, hashes (12, 24, 64, 128) history bits,
  // allocates at most one table, does not update the alternate counter on a
  // weak provider, and does not override weak providers with use_alt_on_na.
  tage_predictor #(
      .HIST1(12),
      .HIST2(24),
      .HIST3(64),
      .HIST4(128),
      .USE_EXTERNAL_FOLD_INDEX(1'b1),
      .HALFWORD_KEY(1'b0),
      .ALLOC_MAX(1),
      .UPDATE_ALT_ON_WEAK(1'b0),
      .USE_ALT_ON_NA(1'b0),
      .LOOP_PRED_EN(1'b0)
  ) dut (
      .i_lookup_fold_index(fold), .o_bank0_upper(), .o_bank1_upper(),
`endif
      .o_lookup_word(o.lookup_word), .o_lookup_word_next(o.lookup_word_next),
      .i_train_alt_taken(i.train_alt_taken), .i_train_taken(i.train_taken),
`else
`ifdef PREDICTOR_TWIN_REFERENCE
  ittage_predictor #(.TARGET_BITS(predictor_table_twin_pkg::TargetBits)) dut (
`else
  // The original keeps a replaced entry's usefulness.
  ittage_predictor #(.IttageReplaceClearsUseful(1'b0)) dut (
`endif
      .o_hit(o.hit), .o_target(o.target), .i_train_target(i.train_target),
`endif
      .i_clk, .i_lookup_word(i.lookup_word), .i_lookup_hist(i.lookup_hist),
      .i_lookup_capture(i.lookup_capture), .i_train_valid(i.train_valid),
      .i_train_lookup(i.train_lookup), .i_train_bank(i.train_bank),
      .i_train_mispredicted(i.train_mispredicted), .o_lookup_hist(o.lookup_hist),
      .o_bank0(o.bank0), .o_bank1(o.bank1)
  );

`ifdef PREDICTOR_TWIN_HALFWORD
`ifdef PREDICTOR_TWIN_REFERENCE
  // The original has one result per word. Look its registered entries up a
  // second time for an instruction that starts in the upper halfword: every
  // tag is the word's with bit 0 inverted. A provider has no longer match and
  // an alternate has exactly one.
  predictor_table_twin_pkg::upper_t [1:0] upper;
  for (genvar b = 0; b < 2; b++) begin : gen_upper
    logic [predictor_table_twin_pkg::Tables-1:0] match, taken, provides, alternates;
    for (genvar t = 0; t < predictor_table_twin_pkg::Tables; t++) begin : gen_table
      logic valid;
      logic [predictor_table_twin_pkg::TagBits-1:0] row_tag, word_tag;
      logic [2:0] counter;
      logic [1:0] useful;
      assign {valid, row_tag, counter, useful} = dut.lookup_entry_q[t][b];
      assign word_tag = dut.lookup_tag_q[t][b];
      assign match[t] = valid && ((row_tag ^ word_tag) == 1);
      assign taken[t] = counter[2];
      assign provides[t] = match[t] && $countones(match >> (t + 1)) == 0;
      assign alternates[t] = match[t] && $countones(match >> (t + 1)) == 1;
    end
    assign upper[b].hit = match;
    assign upper[b].taken = |(provides & taken);
    assign upper[b].alt_tagged = $countones(match) > 1;
    assign upper[b].alt_tagged_taken = |(alternates & taken);
  end
  assign o.bank0_upper = upper[0];
  assign o.bank1_upper = upper[1];
`endif
`endif

  // Each physical read copy receives its own free row on every cycle. Observe
  // both sets of pins, even where the two copies share an enable or write data.
  for (genvar b = 0; b < 2; b++) begin : gen_bank
    for (genvar t = 0; t < predictor_table_twin_pkg::Tables; t++) begin : gen_table
      assign dut.gen_bank[b].gen_table[t].u_lookup_copy.twin_read = i.read_rows[t][b][0];
      assign o.write_enable[t][b][0] = dut.gen_bank[b].gen_table[t].u_lookup_copy.i_write_enable;
      assign o.read_index[t][b][0] = dut.gen_bank[b].gen_table[t].u_lookup_copy.i_read_address;
      assign o.write_index[t][b][0] = dut.gen_bank[b].gen_table[t].u_lookup_copy.i_write_address;
      assign o.write_data[t][b][0] = dut.gen_bank[b].gen_table[t].u_lookup_copy.i_write_data;
      assign dut.gen_bank[b].gen_table[t].u_train_copy.twin_read = i.read_rows[t][b][1];
      assign o.write_enable[t][b][1] = dut.gen_bank[b].gen_table[t].u_train_copy.i_write_enable;
      assign o.read_index[t][b][1] = dut.gen_bank[b].gen_table[t].u_train_copy.i_read_address;
      assign o.write_index[t][b][1] = dut.gen_bank[b].gen_table[t].u_train_copy.i_write_address;
      assign o.write_data[t][b][1] = dut.gen_bank[b].gen_table[t].u_train_copy.i_write_data;
    end
  end
  assign state.capture = dut.capture_q;
  assign state.fresh = dut.lookup_fresh_q;
  assign state.held = dut.lookup_held_q;
  assign state.current_rows = dut.cur;
  assign state.train_valid = dut.train_valid_q;
  assign state.write_bank = dut.write_bank;
  assign state.mispredicted = dut.train_mispredicted_q;
  assign state.train_lookup = dut.train_lookup_q;
  assign state.provider = dut.provider;
  assign state.above = dut.above;
  assign state.owned = dut.owned;
  for (genvar t = 0; t < predictor_table_twin_pkg::Tables; t++) begin : gen_state_write
    assign state.write_we[t][0] = dut.gen_bank[0].gen_table[t].u_lookup_copy.i_write_enable;
    assign state.write_we[t][1] = dut.gen_bank[1].gen_table[t].u_lookup_copy.i_write_enable;
    assign state.write_index[t] = dut.gen_bank[0].gen_table[t].u_lookup_copy.i_write_address;
    assign state.write_entry[t] = dut.gen_bank[0].gen_table[t].u_lookup_copy.i_write_data;
  end
`ifdef PREDICTOR_TWIN_DIRECTION
  assign state.taken = dut.train_taken_q;
  assign state.useful_update = dut.useful_update;
  assign state.useful_value = dut.useful_value;
`else
  assign state.target = dut.train_target_q;
`ifdef PREDICTOR_TWIN_REFERENCE
  for (genvar t = 0; t < predictor_table_twin_pkg::Tables; t++) begin : gen_correct
    assign state.correct[t] = dut.gen_write[t].correct;
  end
`else
  assign state.correct = dut.correct_q;
`endif
`endif
endmodule
