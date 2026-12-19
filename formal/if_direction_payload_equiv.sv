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

// Standalone check of the former fetch payload select. Both versions use
// stall_capture_reg. The active IF path stores direction bits in parcels
// and is checked separately by the if_stage bench.
module if_direction_payload_equiv (
    input logic i_clk,
    i_flush,
    i_stall,
    i_stall_registered,
    i_saved_valid,
    input logic i_sel_nop,
    i_pending,
    i_predecessor,
    i_saved_dir,
    i_live_dir
);
  logic nop_saved;
  logic initialized = 1'b0;
  logic replay, effective_nop, original_live, candidate_live;
  logic original_sc, candidate_sc;
  logic original_out, candidate_out;
  always @(posedge i_clk) begin
    initialized <= 1'b1;
    if (i_flush) nop_saved <= 1'b1;
    else if (i_stall && !i_stall_registered) nop_saved <= i_sel_nop;
    if (!initialized) assume (i_flush);
    if (initialized && !effective_nop) assert (original_out == candidate_out);
  end
  assign replay = i_stall_registered && !i_flush && i_saved_valid && !nop_saved;
  assign effective_nop = replay ? nop_saved : i_sel_nop;
  assign original_live = (i_pending && !effective_nop && i_predecessor) ? i_saved_dir : i_live_dir;
  assign candidate_live = (i_pending && i_predecessor) ? i_saved_dir : i_live_dir;
  stall_capture_reg #(
      .WIDTH(1)
  ) original_capture (
      .i_clk,
      .i_reset(1'b0),
      .i_flush,
      .i_stall,
      .i_stall_registered,
      .i_data (original_live),
      .o_data (original_sc)
  );
  stall_capture_reg #(
      .WIDTH(1)
  ) candidate_capture (
      .i_clk,
      .i_reset(1'b0),
      .i_flush,
      .i_stall,
      .i_stall_registered,
      .i_data (candidate_live),
      .o_data (candidate_sc)
  );
  assign original_out  = replay ? original_sc : original_live;
  assign candidate_out = replay ? candidate_sc : candidate_live;

  // Equivalence alone misses a common capture error. Track both data
  // values at stall entry and check the raw outputs even on a flush,
  // when replay is bypassed but the old capture is still visible.
  wire  [1:0] live = {original_live, candidate_live};
  wire  [1:0] observed = {original_sc, candidate_sc};
  logic [1:0] expected;
  always @(posedge i_clk) begin
    if (i_flush) expected <= 2'b00;
    else if (i_stall && !i_stall_registered) expected <= live;
    if (initialized) begin
      p_capture : assert (observed == (i_stall_registered ? expected : live));
      p_replay : assert (candidate_out == (replay ? expected[0] : candidate_live));
    end
  end

  // Require adjacent cycles with changing data. The registered stall
  // input stays unconstrained in every assertion.
  wire  enter_stall = i_stall && !i_stall_registered && !i_sel_nop;
  logic captured = 0;
  logic held = 0;
  logic released = 0;
  logic recaptured = 0;
  logic flushed = 0;
  logic flushed_entry = 0;
  always @(posedge i_clk) begin
    captured <= enter_stall && !i_flush && candidate_live;
    held <= captured && i_stall && replay && !candidate_live && candidate_out;
    released <= held && !i_stall && replay && !candidate_live && candidate_out;
    recaptured <= released && enter_stall && !i_flush && !candidate_live;
    flushed <= held && i_flush && i_stall && i_stall_registered && candidate_sc;
    flushed_entry <= released && enter_stall && i_flush && candidate_live;
    c_release_recapture :
    cover (recaptured && !i_stall && replay && candidate_live && !candidate_out);
    if (!i_flush && !i_stall && i_stall_registered && candidate_live && !candidate_sc) begin
      c_flush_during_hold : cover (flushed && candidate_out);
      c_flush_on_entry : cover (flushed_entry && candidate_out);
    end
  end
endmodule
