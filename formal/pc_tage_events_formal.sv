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

// Proves fetch_pc_decoupled's next-PC priority arms (1..13), PC load/hold
// update, registered page-end bit, registered TAGE history push/restore
// events, and registered provider retarget pulses by unbounded induction with
// zero assumptions. The harness forms the BTB target's page-end input from the
// target itself, as fetch_btb_2w does.
module pc_tage_events_formal #(
    localparam int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned BtbIndexBits = 8,
    localparam int unsigned BimBits = riscv_pkg::BpDirIdxBits,
    localparam int unsigned NPcArms = riscv_pkg::PcNextArms
) (
    input logic               i_clk,
    input logic [   XLEN-1:0] i_boot_addr,
    input logic               i_reset,
    input logic               i_trap_taken,
    input logic               i_mret_taken,
    input logic [   XLEN-1:0] i_trap_target,
    input logic               i_fence_i_flush,
    input logic [   XLEN-1:0] i_fence_i_target,
    input logic               i_branch_taken,
    input logic [   XLEN-1:0] i_branch_target,
    input logic               i_pd_redirect,
    input logic [   XLEN-1:0] i_pd_redirect_target,
    input logic               i_extra_flush,
    input logic               i_f1_resteer,
    input logic [   XLEN-1:0] i_f1_resteer_target,
    input logic               i_early_entry_protect,
    input logic               i_f0_entry_protect,
    input logic               i_ex_redirect_protect,
    input logic               i_pd_redirect_protect,
    input logic               i_f0_launch,
    input logic               i_force_short,
    input logic               i_unmatched_split,
    input logic               i_f1_collapsed_accept,
    input logic               i_f0_span_btb_fire,
    input logic               i_collapsed_span_btb_fire,
    input logic [   XLEN-1:0] i_span_btb_target,
    input logic [BimBits-3:0] i_span_btb_even_dir_idx,
    input logic               i_collapsed_btb_taken,
    input logic [   XLEN-1:0] i_collapsed_btb_target,
    input logic [BimBits-3:0] i_collapsed_btb_even_dir_idx,
    input logic               i_btb_en,
    input logic               i_btb_taken,
    input logic [   XLEN-1:0] i_btb_target,
    input logic [BimBits-3:0] i_btb_even_dir_idx
);
  logic [XLEN-1:0] o_pc, o_immu_pc;
  logic [riscv_pkg::TageLookupHiBit:2] o_pc_tage_lookup;
  logic o_pc_page_cross;
  logic o_realign_allowed;
  logic [BimBits-3:0] o_even_dir_idx;
  logic [BtbIndexBits-2:0] o_even_btb_idx;
  logic [XLEN-1:0] o_next_pc;
  logic o_pc_update_en;
  logic o_tage_hist_push;
  logic [4:1] o_tage_hist_restore_arm;
  logic o_fetch_redirect;
  logic o_fetch_cached_retarget;
  logic o_fetch_xret_retarget;
  logic [NPcArms-1:0] o_npc_sel;
  logic [NPcArms-1:0][XLEN-1:0] o_npc_val;

  logic any_redirect;
  assign any_redirect = i_extra_flush || i_trap_taken || i_mret_taken || i_fence_i_flush ||
                        i_branch_taken || i_pd_redirect;

  fetch_pc_decoupled #(
      .XLEN(XLEN),
      .BTB_INDEX_BITS(BtbIndexBits),
      .BIM_BITS(BimBits)
  ) u_dut (
      .i_clk,
      .i_boot_addr,
      .i_reset,
      .i_trap_taken,
      .i_mret_taken,
      .i_trap_target,
      .i_fence_i_flush,
      .i_fence_i_target,
      .i_branch_taken,
      .i_branch_target,
      .i_pd_redirect,
      .i_pd_redirect_target,
      .i_any_redirect(any_redirect),
      .i_f1_resteer,
      .i_f1_resteer_target,
      .i_early_entry_protect,
      .i_f0_entry_protect,
      .i_ex_redirect_protect,
      .i_pd_redirect_protect,
      .i_f0_launch,
      // The IF width proof establishes agreement on launch. Otherwise
      // allow an unrelated candidate even during a collapsed transfer.
      .i_f0_split_tier(i_f0_launch ? i_force_short : i_unmatched_split),
      .i_force_short,
      .i_f1_collapsed_accept,
      .i_f0_span_btb_fire,
      .i_collapsed_span_btb_fire,
      .i_span_btb_target,
      .i_span_btb_even_dir_idx,
      .i_collapsed_btb_taken,
      .i_collapsed_btb_target,
      .i_collapsed_btb_even_dir_idx,
      .i_btb_en,
      .i_btb_taken,
      .i_btb_target,
      .i_btb_page_cross(&i_btb_target[11:2]),
      .i_btb_even_dir_idx,
      .o_pc,
      .o_immu_pc,
      .o_pc_page_cross,
      .o_realign_allowed,
      .o_pc_tage_lookup,
      .o_pc_even_btb_idx(o_even_btb_idx),
      .o_pc_even_dir_idx(o_even_dir_idx),
      .o_next_pc,
      .o_pc_update_en,
      .o_f0_self_loop(),
      .o_tage_hist_push,
      .o_tage_hist_restore_arm,
      .o_fetch_redirect,
      .o_fetch_cached_retarget,
      .o_fetch_xret_retarget,
      .o_npc_sel,
      .o_npc_val
  );

  // Direct priority-ordered reference for next-PC arm, update enable, target,
  // and registered TAGE/retarget outputs.
  logic ref_step_raw;
  logic ref_f1_resteer;
  logic ref_step;
  logic [NPcArms-1:0] ref_sel;
  logic ref_update_en;
  logic [XLEN-1:0] ref_next_pc;

  assign ref_step_raw   = i_f0_launch || i_f1_collapsed_accept;
  assign ref_f1_resteer = !any_redirect && i_f1_resteer;
  assign ref_step       = !any_redirect && !i_f1_resteer && ref_step_raw;

  always_comb begin
    ref_sel       = '0;
    ref_update_en = 1'b1;
    ref_next_pc   = o_pc;
    if (i_trap_taken || i_mret_taken) begin
      ref_sel[1]  = 1'b1;
      ref_next_pc = i_trap_target;
    end else if (i_fence_i_flush) begin
      ref_sel[2]  = 1'b1;
      ref_next_pc = i_fence_i_target;
    end else if (i_branch_taken) begin
      ref_sel[3]  = 1'b1;
      ref_next_pc = i_branch_target;
    end else if (i_pd_redirect) begin
      ref_sel[4]  = 1'b1;
      ref_next_pc = i_pd_redirect_target;
    end else if (ref_f1_resteer) begin
      ref_sel[5]  = 1'b1;
      ref_next_pc = i_f1_resteer_target;
    end else if (!ref_step) begin
      ref_sel[6]    = 1'b1;
      ref_update_en = 1'b0;
      ref_next_pc   = o_pc;
    end else if (i_f1_collapsed_accept ? i_collapsed_span_btb_fire : i_f0_span_btb_fire) begin
      ref_sel[7]  = 1'b1;
      ref_next_pc = i_span_btb_target;
    end else if (i_f1_collapsed_accept ? i_collapsed_btb_taken : (i_btb_en && i_btb_taken)) begin
      ref_sel[8]  = 1'b1;
      ref_next_pc = i_f1_collapsed_accept ? i_collapsed_btb_target : i_btb_target;
    end else begin
      // Sequential fetch steps 8 bytes, except from the last word of a 32-byte
      // fetch line when the entry policy permits realignment or word 1
      // needs a different port. Both cases step 4 bytes to the next line.
      ref_sel[13] = 1'b1;
      ref_next_pc = ((&o_pc[4:2]) &&
                     (o_realign_allowed || (!i_f1_collapsed_accept && i_force_short))) ?
          {o_pc[XLEN-1:2] + (XLEN - 2)'(1), 2'b00} :
          {o_pc[XLEN-1:2] + (XLEN - 2)'(2), 2'b00};
    end
  end

  logic prev_valid_q = 1'b0;
  logic prev_reset_q = 1'b0;
  logic seen_reset_q = 1'b0;
  logic prev_trap_taken_q = 1'b0;
  logic prev_mret_taken_q = 1'b0;
  logic [XLEN-1:0] prev_boot_q = '0;
  logic [NPcArms-1:0] prev_sel_q = '0;
  logic prev_update_en_q = 1'b0;
  logic [XLEN-1:0] prev_next_pc_q = '0;
  logic [XLEN-1:0] prev_pc_q;
  logic prev_realign_q, prev_force_short_q;
  logic prev_early_entry_protect_q, prev_f0_entry_protect_q;
  logic prev_ex_redirect_protect_q, prev_pd_redirect_protect_q;
  logic prev_collapsed_accept_q;
  logic prev_any_redirect_q;
  logic prev_collapsed_boundary_retarget_q = 1'b0;
  logic [BimBits-3:0] prev_even_dir_q;

  always_ff @(posedge i_clk) begin
    prev_valid_q <= 1'b1;
    prev_reset_q <= i_reset;
    seen_reset_q <= seen_reset_q || i_reset;
    prev_trap_taken_q <= i_trap_taken;
    prev_mret_taken_q <= i_mret_taken;
    prev_boot_q <= i_boot_addr;
    prev_sel_q <= ref_sel;
    prev_update_en_q <= ref_update_en;
    prev_next_pc_q <= ref_next_pc;
    prev_pc_q <= o_pc;
    prev_realign_q <= o_realign_allowed;
    prev_force_short_q <= i_force_short;
    prev_early_entry_protect_q <= i_early_entry_protect;
    prev_f0_entry_protect_q <= i_f0_entry_protect;
    prev_ex_redirect_protect_q <= i_ex_redirect_protect;
    prev_pd_redirect_protect_q <= i_pd_redirect_protect;
    prev_collapsed_accept_q <= i_f1_collapsed_accept;
    prev_any_redirect_q <= any_redirect;
    prev_collapsed_boundary_retarget_q <= i_f1_collapsed_accept &&
        (o_realign_allowed || i_force_short) &&
        i_early_entry_protect && (ref_sel[7] || ref_sel[8]) && (&ref_next_pc[4:2]);
    prev_even_dir_q <= o_even_dir_idx;

    p_npc_sel_matches_ref : assert (o_npc_sel == ref_sel);
    p_update_en_matches_ref : assert (o_pc_update_en == ref_update_en);
    p_next_pc_matches_ref : assert (o_next_pc == ref_next_pc);
    // From the first reset on, the registered page-end bit equals the test of
    // the registered PC.
    if (seen_reset_q) p_translation_tracks_pc : assert (o_immu_pc == o_pc);
    if (seen_reset_q)
      p_lookup_tracks_pc : assert (o_pc_tage_lookup == o_pc[riscv_pkg::TageLookupHiBit:2]);
    if (seen_reset_q) p_page_cross_tracks_pc : assert (o_pc_page_cross == (&o_pc[11:2]));

    if (prev_valid_q) begin
      p_pc_register_matches_ref : assert (o_pc == (prev_reset_q ? prev_boot_q : prev_next_pc_q));
      p_realign_run_state :
      assert (o_realign_allowed == (prev_reset_q ? 1'b1 :
              !prev_update_en_q ? (prev_any_redirect_q || prev_force_short_q || prev_realign_q) :
              (prev_sel_q[1] || prev_sel_q[2]) ? 1'b1 :
              prev_sel_q[3] ? !prev_ex_redirect_protect_q :
              prev_sel_q[4] ? !prev_pd_redirect_protect_q :
              prev_sel_q[5] ? 1'b0 :
              prev_sel_q[7] ? !prev_early_entry_protect_q :
              prev_sel_q[8] ? !(prev_collapsed_accept_q ? prev_early_entry_protect_q :
                                                          prev_f0_entry_protect_q) :
              (prev_pc_q[4:2] >= 6) ? 1'b1 : prev_realign_q));
      if (!prev_reset_q && prev_update_en_q && prev_sel_q[13]) begin
        p_sequence_direction_index :
        assert (o_even_dir_idx == prev_even_dir_q +
                (BimBits - 2)'(!((&prev_pc_q[4:2]) &&
                 (prev_realign_q || (prev_force_short_q && !prev_collapsed_accept_q)))));
        p_sequence_btb_index : assert (o_even_btb_idx == o_even_dir_idx[BtbIndexBits-2:0]);
      end
      cover (prev_sel_q[13] && (&prev_pc_q[4:2]) && prev_realign_q);
      cover (prev_sel_q[13] && (&prev_pc_q[4:2]) && !prev_realign_q && !prev_force_short_q);
      cover (prev_sel_q[13] && (&prev_pc_q[4:2]) && !prev_realign_q &&
             prev_force_short_q && !prev_collapsed_accept_q);

      p_tage_events_match_ref :
      assert ((o_tage_hist_restore_arm == (prev_reset_q ? 4'b0 : prev_sel_q[4:1])) &&
              (o_tage_hist_push ==
               (!prev_reset_q && prev_update_en_q && (prev_sel_q[7] || prev_sel_q[8]))));
      p_retarget_pulses_match_ref :
      assert ((o_fetch_redirect == (!prev_reset_q && (|prev_sel_q[5:1]))) &&
              (o_fetch_cached_retarget ==
               (!prev_reset_q &&
                ((|prev_sel_q[5:1]) || prev_collapsed_boundary_retarget_q))) &&
              (o_fetch_xret_retarget ==
               (!prev_reset_q && prev_mret_taken_q && !prev_trap_taken_q)));

      c_restore_arm1 :
      cover (!prev_reset_q && o_tage_hist_restore_arm == 4'b0001 && o_fetch_redirect);
      c_xret_retarget :
      cover (!prev_reset_q && o_fetch_xret_retarget && o_fetch_cached_retarget && o_fetch_redirect);
      c_trap_not_xret_retarget :
      cover (!prev_reset_q && prev_trap_taken_q && o_fetch_redirect &&
             o_fetch_cached_retarget && !o_fetch_xret_retarget);
      c_restore_arm4 :
      cover (!prev_reset_q && o_tage_hist_restore_arm == 4'b1000 && o_fetch_redirect);
      c_resteer_arm5 :
      cover (!prev_reset_q && o_fetch_redirect && (o_tage_hist_restore_arm == 4'b0) &&
             !o_tage_hist_push);
      c_hold_arm6 :
      cover (!prev_reset_q && !prev_update_en_q && !o_fetch_redirect && !o_tage_hist_push &&
             (o_tage_hist_restore_arm == 4'b0));
      c_push_span_arm7 :
      cover (!prev_reset_q && prev_sel_q[7] && o_tage_hist_push && !o_fetch_redirect);
      c_push_btb_arm8 :
      cover (!prev_reset_q && prev_sel_q[8] && o_tage_hist_push && !o_fetch_redirect);
      c_seq_arm13 :
      cover (!prev_reset_q && prev_sel_q[13] && !o_tage_hist_push && !o_fetch_redirect);
      c_page_cross_seq_arm13 : cover (!prev_reset_q && prev_sel_q[13] && o_pc_page_cross);
      c_page_cross_btb_arm8 : cover (!prev_reset_q && prev_sel_q[8] && o_pc_page_cross);
      c_collapsed_boundary_retarget_arm7 :
      cover (!prev_reset_q && prev_sel_q[7] && o_fetch_cached_retarget && !o_fetch_redirect);
      c_collapsed_boundary_retarget_arm8 :
      cover (!prev_reset_q && prev_sel_q[8] && o_fetch_cached_retarget && !o_fetch_redirect);
    end
  end
endmodule
