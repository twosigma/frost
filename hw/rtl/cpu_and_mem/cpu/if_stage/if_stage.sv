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
 * Instruction fetch (IF), decoupled around a 16-halfword parcel queue with
 * zero-cycle empty and partial bypass.
 *
 * Fetch (F0) runs ahead of decode on o_pc: fetch_pc_decoupled advances the
 * word address by 4 bytes at a line end unless the selected entry needs a
 * complete window. Other sequential windows step by 8 bytes; prediction
 * can steer on a two-bank fast-BTB hit
 * (fetch_btb_2w) while fetch_dir_4b, backing_btb, tage_predictor,
 * ittage_predictor, and immu look up the same window in parallel.
 *
 * Validate (F1) checks the arriving window's served tag against the launched
 * request, walks the four halfwords' instruction boundaries (tracking a
 * spanning 32-bit instruction across sequential windows with f1_carry_hi_q),
 * cancels or resteers on false fast-BTB hits, and pushes 1 to 4 parcels plus
 * one window metadata record into fetch_parcel_queue.
 *
 * Drain reads up to four head parcels (bypassing directly from F1 when the
 * queue is empty or partially filled), aligns and pairs slot 1 and slot 2
 * across window boundaries, expands slot 2 from the predecode sideband,
 * computes PD redirect target sums, and advances the queue by 1 to 4 halfwords
 * when PD accepts the bundle.
 */
module if_stage #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter bit USE_EXTERNAL_TAGE_FOLD = 1'b0,
    // Index width of the fast BTB: 8 gives it 256 entries, 9 gives it 512.
    parameter int unsigned FAST_BTB_INDEX_BITS = 8,
    // Look up and train the tagged direction predictor per instruction start
    // instead of per word.
    parameter bit TAGE_HALFWORD_KEY = riscv_pkg::TageHalfwordKey,
    // Fetch line size at which sequential windows realign; matches the
    // providers' FETCH_LINE_BYTES.
    parameter int unsigned FETCH_LINE_BYTES = 32,
    // Retire an owed F1 window on its registered single-provider owner's
    // reply (i_instr_f1_bypass). Zero ignores that input.
    parameter bit F1_OWNER_BYPASS = 1'b0,
    // Correct returns install their fast-BTB entry at commit.
    parameter bit COLD_RETURN = riscv_pkg::ColdReturnRedirect,
    // Send slot 2's bimodal bit to PD. Zero sends 0.
    parameter bit SLOT2_BIMODAL = riscv_pkg::Slot2BimodalFallback
) (
    input logic i_clk,
    input logic [riscv_pkg::XLEN-1:0] i_boot_addr = '0,
    input riscv_pkg::from_ex_comb_t i_from_ex_comb,
    input logic i_btb_early_update_active,
    input logic [XLEN-1:0] i_btb_early_update_pc,
    input logic i_btb_early_update_taken,
    input logic [XLEN-1:0] i_btb_late_update_pc,
    input logic i_btb_late_update_taken,
    input logic [63:0] i_instr,
    input logic [63:0] i_instr_low_by_parity,
    input logic [63:0] i_instr_high,
    input logic i_instr_window_high,
    input logic [riscv_pkg::ImemFetchSidebandWidth-1:0] i_instr_sideband,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Integer Pointer Mode for the parcels this cycle's fetch
    // returns (rvy_pcc's o_fetch_int_mode), which selects the RV64C table
    // for their 16-bit expansions.
    input logic i_rvy_int_mode = 1'b0,
`endif
    input logic [7:0] i_instr_pc_metadata,
    input logic [15:0] i_instr_pc_metadata_by_provider_parity,
    input logic [7:0] i_pc_pairability_by_provider_parity,
    input logic [3:0] i_slot2_start_valid_lo_by_provider_parity,
    input logic i_instr_pc_metadata_served_high,
    input logic i_instr_bank_sel_r,
    input logic [XLEN-3:0] i_served_word_low,
    input logic [XLEN-3:0] i_served_last_word_low,
    input logic [XLEN-3:0] i_served_prev_word_low,
    input logic i_served_prev_word_valid_low,
    input logic [XLEN-3:0] i_served_word_high,
    input logic [XLEN-3:0] i_served_last_word_high,
    input logic [XLEN-3:0] i_served_prev_word_high,
    input logic i_served_prev_word_valid_high,
    // Availability or fault of word 1, registered with the selected response.
    // A complete predicted window may use word 1 only under this certificate.
    input logic i_instr_word1_ready = 1'b0,
    input logic i_instr_valid,
    // The owed F1 window's single-provider owner has its reply ready while
    // the live translation names another owner. Only F1 retirement and its
    // push take it; F0 launch keeps i_instr_valid.
    input logic i_instr_f1_bypass = 1'b0,
    input logic i_instr_fault0,
    input logic i_instr_fault0_page,
    input logic i_instr_fault1,
    input logic i_instr_fault1_page,
    input logic i_served_high,
    input riscv_pkg::pipeline_ctrl_t i_pipeline_ctrl,
    input riscv_pkg::trap_ctrl_t i_trap_ctrl,
    input logic i_frontend_state_flush,
    input logic i_flush_all,
    input logic i_fence_i_flush,
    input logic [XLEN-1:0] i_fence_i_target,
    input logic i_btb_invalidate,
    // The hart is in Debug Mode. Its fetches run program-buffer words that the
    // debug module can rewrite, so the backing BTB neither learns nor
    // refreshes there.
    input logic i_debug_mode,
    input logic i_disable_branch_prediction,
    input logic i_fetch_trap_hold = 1'b0,
    input logic i_dir_update_valid,
    input logic [riscv_pkg::BpDirIdxBits-1:0] i_dir_update_idx,
    input logic i_dir_update_taken,
    input logic i_pd_redirect,
    input logic i_pd_redirect_taken,
    input logic [XLEN-1:0] i_pd_redirect_target,
    input logic i_pd_redirect_ras_push,
    input logic i_pd_redirect_ras_pop,
    input logic [XLEN-1:0] i_pd_redirect_ras_link,
    input logic i_pd_backing_refresh,
    input logic [XLEN-1:0] i_pd_backing_refresh_pc,
    input logic i_pd_accept = 1'b0,
    input logic i_pd_redirect_slot2 = 1'b0,
    input logic [1:0] i_pd_q_cond_branch = 2'b00,
    output logic [1:0] o_tage_base_taken,
    output logic [XLEN-1:0] o_pc,
    output logic o_fetch_replay_consume,
    output logic o_fetch_live_claim,
    // An F1 window is owed and no redirect cancels it this cycle.
    output logic o_f1_owner_wait,
    output logic o_fetch_need_word1,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_fetch_pa0,
`ifdef FROST_RVY
    output logic o_fetch_pa0_cached,
`endif
    output logic [riscv_pkg::PhysAddrBits-1:0] o_fetch_pa1,
    output logic o_fetch_split_hint,  // early provider split, meaningful with PA valid
    output logic o_fetch_pa_valid,
    output logic o_fetch_fault0,
    output logic o_fetch_fault0_page,
    output logic o_fetch_fault1,
    output logic o_fetch_fault1_page,
    output logic o_fetch_line_after_ok,
    output logic o_fetch_redirect,
    output logic o_fetch_cached_retarget,
    output logic o_fetch_xret_retarget,
    output logic o_fetch_pa_hold,
    output logic [riscv_pkg::FetchPaHoldCopies-1:0] o_fetch_pa_hold_copy,
    input logic i_fetch_translation_active,
    input logic i_fetch_priv_u,
    input logic [riscv_pkg::AsidBits-1:0] i_fetch_asid,
    input logic i_tlb_invalidate,
    input riscv_pkg::tlb_flush_t i_tlb_flush,
    output logic o_walk_req_valid,
    input logic i_walk_req_ready,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input logic i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t i_walk_resp,
    output riscv_pkg::from_if_to_pd_t o_from_if_to_pd,
    output riscv_pkg::from_if_to_pd_t o_from_if_to_pd_2,
    output logic [1:0] o_backing_hit,
    output logic [1:0] o_backing_compressed,
    output logic [1:0] o_backing_return,
    output logic [1:0][riscv_pkg::PhysAddrBits-2:0] o_backing_target,
    output logic [1:0] o_backing_slot2_return_by_size,
    output logic [1:0][riscv_pkg::PhysAddrBits-2:0] o_backing_slot2_target_by_size,
    output logic o_slot1_has_control_flow,
    output logic o_slot1_is_indirect,
    output riscv_pkg::if_width_events_t o_width_events,
    input logic [riscv_pkg::TageDirHistBits-1:0] i_tage_hist,
    input logic [riscv_pkg::TageTables-1:0][riscv_pkg::TageIndexBits-1:0] i_tage_hist_fold = '0,
    input logic [riscv_pkg::TageHistBits-1:0] i_itt_hist,
    input logic i_tage_train_valid,
    input riscv_pkg::tage_lookup_t i_tage_train_lookup,
    input logic i_tage_train_bank,
    input logic i_tage_train_alt_taken,
    input logic i_tage_train_taken,
    input logic i_tage_train_mispredicted,
    output logic o_tage_hist_push,
    output logic [4:1] o_tage_hist_restore_arm,
    output logic [riscv_pkg::TagePathBits-1:0] o_tage_fetch_path_bits,
    output logic [1:0] o_tage_slot_valid,
    output riscv_pkg::tage_lookup_t o_tage_slot_lookup,
    output riscv_pkg::tage_lookup_t o_tage_slot_lookup_2,
    output logic [riscv_pkg::TageHistBits-1:0] o_tage_lookup_hist,
    input logic i_itt_train_valid,
    input riscv_pkg::itt_lookup_t i_itt_train_lookup,
    input logic i_itt_train_bank,
    input logic [riscv_pkg::IttAddrBits-2:0] i_itt_train_target,
    input logic i_itt_train_mispredicted,
    output riscv_pkg::itt_lookup_t o_itt_slot_lookup,
    output riscv_pkg::itt_lookup_t o_itt_slot_lookup_2,
    output logic [1:0] o_itt_hit,
    output logic [1:0][riscv_pkg::IttAddrBits-2:0] o_itt_target
);

  // ===========================================================================
  // Local Constants & Packed Types
  // ===========================================================================
  localparam int unsigned SbWidth = riscv_pkg::ImemSidebandWidth;
  localparam int unsigned BackingIndexBits = $clog2(
      riscv_pkg::BackingBtbEntries / riscv_pkg::BackingBtbWays
  );
  localparam int unsigned BackingTargetBits = riscv_pkg::PhysAddrBits - 1;
  localparam int unsigned IttTargetBits = riscv_pkg::IttAddrBits - 1;
  localparam int unsigned RasPtrBits = riscv_pkg::RasPtrBits;
  localparam int unsigned F0GhrIdxBits = riscv_pkg::BpDirIdxBits - 2;
  localparam int unsigned F0GhrTagBits = 6;
  localparam int unsigned F0TrainPcBits = riscv_pkg::BpDirIdxBits + F0GhrTagBits;

  // At both sizes a bank's row index fits in the even direction index, so
  // fetch_pc_decoupled takes the even row from it without another adder.
  if (FAST_BTB_INDEX_BITS != 8 && FAST_BTB_INDEX_BITS != 9) begin : gen_invalid_fast_btb
    initial $fatal(1, "if_stage: FAST_BTB_INDEX_BITS must be 8 or 9");
  end

  typedef struct packed {
    logic [15:0] parcel;
    logic allows_slot2_after;
    logic slot2_start_nonctrl;
    logic is_indirect;
    logic is_control;
    logic [1:0] rvc_source_hot;
    logic [4:0] rvc_bits24_20;
    logic [2:0] rvc_rs1_rest;
    logic [22:0] rvc_extra;
    logic [1:0] hw_in_win;  // bit 1: word_in_win (0=W, 1=W+1), bit 0: PC[1]
    logic base_taken;
    logic fault;
    logic fault_page;
    logic bp_dir_taken;
    logic btb_taken;
    logic backing_hit;
    logic backing_compressed;
    logic backing_return;
    logic [BackingTargetBits-1:0] backing_target;
  } parcel_t;

  // Explicit bit width for Yosys parameter-override compatibility (checked below).
  localparam int unsigned ParcelBits = 16 + 4 + 2 + 5 + 3 + 23 + 2 + 2 + 3 + 3 + BackingTargetBits;

  // Halfwords of a word that have their own tagged direction result. With
  // one, every instruction start uses the word's.
  localparam int unsigned TageHalves = TAGE_HALFWORD_KEY ? 2 : 1;

  // One word's tagged direction lookup: its indices, its tags and, for each
  // of those halfwords, the matches. With one halfword it has the layout of
  // riscv_pkg::tage_lookup_t.
  typedef struct packed {
    logic [riscv_pkg::TageTables-1:0][riscv_pkg::TageIndexBits-1:0] index;
    logic [riscv_pkg::TageTables-1:0][riscv_pkg::TageTagBits-1:0] tag;
    logic [TageHalves-1:0][riscv_pkg::TageTables-1:0] hit;
    logic [TageHalves-1:0] taken;
    logic [TageHalves-1:0] alt_tagged;
    logic [TageHalves-1:0] alt_tagged_taken;
  } tage_word_t;

  localparam int unsigned TageWordBits =
      riscv_pkg::TageLookupBits + (TageHalves - 1) * riscv_pkg::TageMatchBits;

  typedef struct packed {
    logic [XLEN-3:0] word0_pc;
    logic [XLEN-3:0] word1_pc;
    logic [XLEN-2:0] btb_target_hi;
    logic [RasPtrBits-1:0] ras_ckpt_tos;
    logic [RasPtrBits:0] ras_ckpt_cnt;
    logic [XLEN-1:0] ras_ckpt_top;
    logic [1:0] tage_cov;
    tage_word_t tage_w0;
    tage_word_t tage_w1;
    riscv_pkg::itt_lookup_t itt_w0;
    riscv_pkg::itt_lookup_t itt_w1;
    logic [1:0] itt_hit;
    logic [1:0][IttTargetBits-1:0] itt_target;
    logic [F0GhrIdxBits-1:0] f0_ghr_idx_fold;
    logic [F0GhrTagBits-1:0] f0_ghr_tag_fold;
    logic [riscv_pkg::TageHistBits-1:0] itt_hist;
  } meta_t;

  localparam int unsigned MetaBits = (2 * (XLEN - 2)) + (XLEN - 1) +
      RasPtrBits + (RasPtrBits + 1) + XLEN + 2 + (2 * TageWordBits) +
      (2 * riscv_pkg::IttLookupBits) + 2 + (2 * IttTargetBits) + riscv_pkg::TageHistBits +
      F0GhrIdxBits + F0GhrTagBits;

  typedef struct packed {
    logic [XLEN-1:0] pc;
    logic [riscv_pkg::BpDirIdxBits-3:0] even_dir_idx;
    // Permit word 0 alone at an unprotected or cross-tier boundary.
    // A certified jump prediction can expand this request to a complete window.
    logic short_win;
    logic btb_strong;
    logic btb_is_jump;
    // span_veto, or a short window's fast-BTB prediction into word 1.
    logic btb_veto;
    logic span_veto;
    logic span_tail;
    logic btb_taken;
    logic btb_is_span;
    logic [1:0] btb_pos;
    logic btb_comp;
    logic [XLEN-1:0] btb_target;
    logic [riscv_pkg::BpDirIdxBits-3:0] btb_even_dir_idx;
    logic btb_is_call;
    logic btb_is_return;
    logic [XLEN-1:0] btb_link;
    logic btb_link_cached;
    logic [3:0] dir_taken;
    logic [RasPtrBits-1:0] ras_ckpt_tos;
    logic [RasPtrBits:0] ras_ckpt_cnt;
    logic [XLEN-1:0] ras_ckpt_top;
    logic ras_ckpt_from_live;
    logic [F0GhrIdxBits-1:0] f0_ghr_idx_fold;
    logic [F0GhrTagBits-1:0] f0_ghr_tag_fold;
    logic base_taken;
    logic [1:0] base_pos;
    logic base_comp;
  } f1_req_t;

  typedef struct packed {
    logic [XLEN-1:0] target;
    logic [riscv_pkg::BpDirIdxBits-3:0] even_dir_idx;
    logic is_call;
    logic is_return;
    logic is_jump;
    logic counter_strong;
    logic [XLEN-1:0] link;
    logic link_cached;
  } span_btb_t;

  typedef struct packed {
    logic [riscv_pkg::TageLookupHiBit:2] tage_word;
    logic [riscv_pkg::TageLookupHiBit:2] tage_word_next;
    tage_word_t tage_bank0;
    tage_word_t tage_bank1;
    riscv_pkg::itt_lookup_t itt_bank0;
    riscv_pkg::itt_lookup_t itt_bank1;
    logic [1:0] itt_hit;
    logic [1:0][IttTargetBits-1:0] itt_target;
    logic [riscv_pkg::TageHistBits-1:0] itt_hist;
    logic [3:0] backing_hit;
    logic [3:0] backing_comp;
    logic [3:0] backing_ret;
    logic [3:0][BackingTargetBits-1:0] backing_target;
  } pred_hold_t;

  // ===========================================================================
  // Shared Control & Flush Classification
  // ===========================================================================
  logic frontend_flush;
  logic any_redirect;
  logic pqueue_flush;
  assign frontend_flush = i_pipeline_ctrl.flush || i_frontend_state_flush;
  assign any_redirect = frontend_flush || i_pd_redirect || i_trap_ctrl.trap_taken ||
      i_trap_ctrl.mret_taken || i_fence_i_flush || i_from_ex_comb.branch_taken;
  assign pqueue_flush = any_redirect;
  // F1 retirement validity: the live-owner valid, or the registered owner's
  // reply (F1_OWNER_BYPASS). Every use below is qualified by f1_req_valid_q.
  logic instr_valid_f1;
  assign instr_valid_f1 = i_instr_valid || (F1_OWNER_BYPASS && i_instr_f1_bypass);

  // ===========================================================================
  // Forward Declarations (declared before first use)
  // ===========================================================================
  logic [XLEN-1:0] pc;
  logic pc_page_cross;
  logic [riscv_pkg::TageLookupHiBit:2] pc_tage_lookup;
  logic [FAST_BTB_INDEX_BITS-2:0] pc_even_btb_idx;
  logic [riscv_pkg::BpDirIdxBits-3:0] pc_even_dir_idx;
  logic [XLEN-1:0] next_pc;
  logic [XLEN-1:0] immu_pc;
  logic pc_update_en;
  logic f0_self_loop;
  logic [riscv_pkg::PcNextArms-1:0] npc_sel;

  logic fetch_pa_valid;
  logic fetch_fault0_live;
  logic [riscv_pkg::PhysAddrBits-1:0] fetch_pa0_live;
  logic [riscv_pkg::PhysAddrBits-1:0] fetch_pa1_live;

  logic f1_req_valid_q;
  f1_req_t f1_req_q;
  (* max_fanout = 16 *) logic f1_start_off_q;
  logic span_btb_valid_q;
  span_btb_t span_btb_pending_q;
  logic f1_carry_hi_q;
  (* max_fanout = 64 *) logic f1_pred_fresh_q;
  logic collapsed_armed_q;
  logic f1_resteer_nopred_q;
  pred_hold_t f1_pred_hold_q;

  logic q_stop_fetch;
  logic f0_stop_fetch;
  logic f0_launch_raw;
  logic f0_launch;
  assign f0_stop_fetch = q_stop_fetch || i_fetch_trap_hold;
  logic f1_accept_raw;
  logic f1_accept;
  logic f1_collapsed_accept_raw;
  logic f1_collapsed_accept;
  logic f1_collapsed_btb_steer_raw;
  logic f1_collapsed_btb_steer;
  logic f1_collapsed_btb_span_raw;
  logic f1_collapsed_btb_span;
  logic f1_collapsed_span_fire_raw;
  logic f1_collapsed_span_fire;
  logic f1_tag_resteer_raw;
  logic f1_tag_resteer;
  logic f1_false_btb_raw;
  logic f1_false_btb_resteer_raw;
  logic f1_false_btb_resteer;
  logic f1_cancel_span_raw;
  logic f1_cancel_span;
  logic f1_resteer_raw;
  logic f1_resteer;
  logic f1_btb_ok;
  logic [XLEN-1:0] f1_resteer_target;
  logic f1_resteer_page_cross;
  logic f1_span_tail_fault;

  logic ras_nonempty;
  logic [XLEN-1:0] ras_top;
  logic [RasPtrBits-1:0] ras_tos;
  logic [RasPtrBits:0] ras_valid_count;
  logic f0_ras_push;
  logic f0_ras_pop;
  logic [XLEN-1:0] f0_ras_link;
  logic f0_ras_link_cached;
  logic f0_ras_push_q;
  logic f0_ras_pop_q;
  logic [XLEN-1:0] f0_ras_link_q;
  logic f0_ras_link_cached_q;
  logic [riscv_pkg::RasDepth-1:0] ras_cached_q;
  logic ras_top_cached_q;
  logic ras_below_cached_q;
  logic [RasPtrBits-1:0] ras_cached_tos_q;
  logic [RasPtrBits:0] ras_cached_cnt_q;
  logic ras_cached_ne0_q;
  logic ras_cached_gt1_q;
  logic [RasPtrBits-1:0] ras_sh_tos_next;
  logic [RasPtrBits:0] ras_sh_cnt_next;
  logic f1_ras_restore_comb;
  logic ras_restore_q;
  logic [RasPtrBits-1:0] ras_restore_tos_q;
  logic [RasPtrBits:0] ras_restore_cnt_q;
  logic [XLEN-1:0] ras_restore_top_q;
  logic ras_restore_push_q;
  logic ras_restore_pop_q;
  logic [XLEN-1:0] ras_restore_link_q;
  logic ras_restore_top_cached_q;
  logic ras_restore_link_cached_q;
  logic ras_restore_pure_pop_q;
  logic ras_restore_nonempty_q;
  logic ras_restore_uses_link_q;

  logic [RasPtrBits-1:0] pd_ras_ckpt_tos_q;
  logic [RasPtrBits:0] pd_ras_ckpt_cnt_q;
  logic [XLEN-1:0] pd_ras_ckpt_top_q;
  logic pd_ras_restore;
  logic pd_ghr_accept_q;
  logic [F0TrainPcBits:1] pd_s1_pc_lo_q;
  logic [F0TrainPcBits:1] pd_s2_pc_lo_q;
  logic [F0GhrIdxBits-1:0] pd_s1_ghr_idx_q;
  logic [F0GhrTagBits-1:0] pd_s1_ghr_tag_q;
  logic [F0GhrIdxBits-1:0] pd_s2_ghr_idx_q;
  logic [F0GhrTagBits-1:0] pd_s2_ghr_tag_q;
  logic pd_s1_tage_valid_q;
  logic pd_s1_tage_taken_q;
  logic pd_s1_bp_dir_taken_q;
  logic pd_s2_tage_valid_q;
  logic pd_s2_tage_taken_q;
  logic pd_s2_bp_dir_taken_q;
  logic [F0GhrIdxBits-1:0] f0_ghr_idx_fold;
  logic [F0GhrTagBits-1:0] f0_ghr_tag_fold;
  logic f0_ghr_cond_redir_s0;
  logic f0_ghr_cond_redir_s1;
  logic f0_ghr_slot1_live;
  logic f0_ghr_train_valid;
  logic f0_ghr_train_slot;
  logic [F0TrainPcBits:1] f0_ghr_train_pc;
  logic [F0GhrIdxBits-1:0] f0_ghr_train_idx_fold;
  logic [F0GhrTagBits-1:0] f0_ghr_train_tag_fold;
  logic f0_ghr_train_taken;
  logic f0_ghr_train_alloc;

  // ===========================================================================
  // F0: Fast-BTB (2-Bank Even/Odd) & 4-Bank Bimodal Direction Predictor
  // ===========================================================================
  // Register BTB training by one cycle for timing and hold i_btb_invalidate
  // for four cycles so pre-flush in-flight training writes cannot reinstall
  // stale entries after FENCE.I, SFENCE.VMA, satp, or Debug Mode transitions.
  // The held signal clears the fast BTB and starts the backing BTB's clear.
  logic btb_update_q;
  (* max_fanout = 64 *) logic [XLEN-1:0] btb_update_pc_q;
  logic [XLEN-1:0] btb_update_target_q;
  logic btb_update_taken_q;
  logic btb_update_compressed_q;
  logic btb_update_call_q;
  logic btb_update_return_q;
  logic btb_update_jump_q;
  // The update installs a correct return or JAL: a jump update without a recovery.
  logic btb_install_only_q;
  logic btb_early_update_active_q;
  (* max_fanout = 48 *) logic [XLEN-1:0] btb_early_update_pc_q;
  logic btb_early_update_taken_q;
  logic [XLEN-1:0] btb_late_update_pc_q;
  logic btb_late_update_taken_q;
  logic [1:0] btb_invalidate_hold_q;
  (* max_fanout = 32 *) logic btb_invalidate_active;

  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      btb_update_q              <= 1'b0;
      btb_early_update_active_q <= 1'b0;
      btb_invalidate_hold_q     <= '0;
    end else begin
      btb_update_q              <= i_from_ex_comb.btb_update;
      btb_early_update_active_q <= i_btb_early_update_active;
      if (i_btb_invalidate) btb_invalidate_hold_q <= 2'd3;
      else if (btb_invalidate_hold_q != '0) btb_invalidate_hold_q <= btb_invalidate_hold_q - 2'd1;
    end
    btb_update_pc_q          <= i_from_ex_comb.btb_update_pc;
    btb_update_target_q      <= i_from_ex_comb.btb_update_target;
    btb_update_taken_q       <= i_from_ex_comb.btb_update_taken;
    btb_update_compressed_q  <= i_from_ex_comb.btb_update_compressed;
    btb_update_call_q        <= i_from_ex_comb.btb_update_call;
    btb_update_return_q      <= i_from_ex_comb.btb_update_return;
    btb_update_jump_q        <= i_from_ex_comb.btb_update_jump;
    btb_install_only_q <= COLD_RETURN && i_from_ex_comb.btb_update_jump &&
                          !i_from_ex_comb.branch_taken;
    btb_early_update_pc_q    <= i_btb_early_update_pc;
    btb_early_update_taken_q <= i_btb_early_update_taken;
    btb_late_update_pc_q     <= i_btb_late_update_pc;
    btb_late_update_taken_q  <= i_btb_late_update_taken;
  end
  assign btb_invalidate_active = i_btb_invalidate || (btb_invalidate_hold_q != '0);

  // Mirror the RAS entries' cached-region membership in one flop per entry so
  // F0 BTB tier checking reads a single LUT instead of traversing u_ras RAM
  // and a 64-bit PMA range comparator.
  logic ras_sh_not_empty;
  logic ras_sh_pending_swap;
  logic ras_sh_pending_push;
  logic ras_sh_pending_pop;
  logic [RasPtrBits-1:0] ras_sh_below_tos;
  assign ras_sh_not_empty    = ras_cached_ne0_q;
  assign ras_sh_pending_swap = f0_ras_push_q && f0_ras_pop_q && ras_sh_not_empty;
  assign ras_sh_pending_push = f0_ras_push_q && !f0_ras_pop_q;
  assign ras_sh_pending_pop  = f0_ras_pop_q && !f0_ras_push_q && ras_sh_not_empty;
  assign ras_sh_below_tos    = ras_cached_tos_q - RasPtrBits'(1);

  logic ras_top_is_cached;
  logic pc_is_cached;
  (* keep = "true" *) logic eff_ras_nonempty;
  logic [XLEN-1:0] eff_ras_top;
  logic eff_ras_top_cached;
  logic [RasPtrBits-1:0] eff_ras_tos;
  logic [RasPtrBits:0] eff_ras_cnt;
  logic [riscv_pkg::BpDirIdxBits-3:0] ras_even_dir_idx;

  assign ras_top_is_cached = (ras_sh_pending_push || ras_sh_pending_swap) ?
      f0_ras_link_cached_q : (ras_sh_pending_pop ? ras_below_cached_q : ras_top_cached_q);

  // A naturally aligned power-of-two window has one address prefix.
  // The limit check excludes empty and wrapping ranges. RVY: cached memory
  // ends below the tag table (PmaCachedLimit), so the window is not aligned
  // when there is one.
  localparam longint unsigned DdrOffsetMask = riscv_pkg::DdrCapacityBytes - 1;
  if (XLEN == riscv_pkg::XLEN && riscv_pkg::DdrLimit > riscv_pkg::DdrBase &&
      riscv_pkg::PmaCachedLimit == riscv_pkg::DdrLimit &&
      (riscv_pkg::DdrCapacityBytes & DdrOffsetMask) == '0 &&
      (riscv_pkg::DdrBase & DdrOffsetMask) == '0) begin : gen_aligned_pc_tier
    assign pc_is_cached =
`ifndef SYNTHESIS
        // Both PMA comparisons propagate unknowns even in the offset.
        $isunknown(pc) ? 1'bx :
`endif
        (pc & ~DdrOffsetMask) == riscv_pkg::DdrBase;
  end else begin : gen_pc_tier_range
    assign pc_is_cached = riscv_pkg::pma_cached_ok(pc);
  end
`ifndef SYNTHESIS
  // RVY: the PC's tier is the PMA map's, also in and above the tag table.
  if (riscv_pkg::RVY) begin : gen_rvy_pc_tier_check
    always_ff @(posedge i_clk) begin
      if (!i_pipeline_ctrl.reset && !$isunknown(pc))
        p_rvy_pc_tier : assert (pc_is_cached == riscv_pkg::pma_cached_ok(pc));
    end
  end
`endif

  // While a registered RAS restore commits into u_ras, forward the exact
  // post-restore top, pointer, count, and cached bit for every non-pure-pop
  // restore so F0 predictions and checkpoints keep zero-cycle availability.
  // Compute eff_ras_nonempty from 6 registered flags in a single LUT6.
  assign eff_ras_nonempty = ras_restore_q ? ras_restore_nonempty_q :
      (f0_ras_push_q ? (!f0_ras_pop_q || ras_cached_ne0_q) :
                       (f0_ras_pop_q ? ras_cached_gt1_q : ras_cached_ne0_q));
  assign eff_ras_top = ras_restore_q ?
      (ras_restore_uses_link_q ? ras_restore_link_q : ras_restore_top_q) : ras_top;
  assign eff_ras_top_cached = ras_restore_q ?
      (ras_restore_uses_link_q ? ras_restore_link_cached_q : ras_restore_top_cached_q) :
      ras_top_is_cached;
  assign eff_ras_tos = ras_restore_q ? ras_sh_tos_next : ras_tos;
  assign eff_ras_cnt = ras_restore_q ? ras_sh_cnt_next : ras_valid_count;
  assign ras_even_dir_idx =
      eff_ras_top[riscv_pkg::BpDirIdxBits:3] + (riscv_pkg::BpDirIdxBits - 2)'(eff_ras_top[2]);
  logic ras_page_cross;
  assign ras_page_cross = &eff_ras_top[11:2];

  logic btb_taken_raw;
  logic btb_steer_raw;
  logic [1:0] btb_taken_pos;
  logic [XLEN-1:0] f0_btb_eff_target;
  logic f0_btb_page_cross;
  logic [riscv_pkg::BpDirIdxBits-3:0] f0_btb_even_dir_idx;
  logic btb_compressed;
  logic btb_is_call;
  logic btb_is_return;
  logic btb_is_call_raw;
  logic btb_is_return_raw;
  logic btb_strong;
  logic btb_base_taken;
  logic [1:0] btb_base_pos;
  logic btb_base_comp;
  logic btb_is_jump;
  logic btb_target_halfword;
  logic btb_is_span;
  logic btb_need_word1;
  logic btb_w0_sel;
  logic [XLEN-1:0] btb_w1_target;
  logic [riscv_pkg::BpDirIdxBits-3:0] btb_w1_even_dir_idx;
  logic btb_w1_is_call;
  logic btb_w1_is_return;
  logic btb_w1_is_jump;
  logic btb_w1_strong;
  logic btb_w0_link_inc;
  logic btb_w1_link_inc;
  logic btb_w0_link_hw;
  logic btb_w1_link_hw;

  fetch_btb_2w #(
      .XLEN(XLEN),
      .BTB_INDEX_BITS(FAST_BTB_INDEX_BITS),
      .BIM_BITS(riscv_pkg::BpDirIdxBits)
  ) u_fetch_btb_2w (
      .i_clk,
      .i_rst(i_pipeline_ctrl.reset),
      .i_pc(pc),
      .i_pc_even_idx(pc_even_btb_idx),
      .i_fetch_translation_active(i_fetch_translation_active),
      .i_pc_is_cached(pc_is_cached),
      .i_ras_nonempty(eff_ras_nonempty),
      .i_ras_top_is_cached(eff_ras_top_cached),
      .i_ras_top(eff_ras_top),
      .i_ras_page_cross(ras_page_cross),
      .i_ras_even_dir_idx(ras_even_dir_idx),
      .i_pc_even_dir_idx(pc_even_dir_idx),
      .i_ghr_hist_lo(i_tage_hist[23:0]),
      .o_ghr_idx_fold(f0_ghr_idx_fold),
      .o_ghr_tag_fold(f0_ghr_tag_fold),
      .i_ghr_train_valid(f0_ghr_train_valid),
      .i_ghr_train_pc(f0_ghr_train_pc),
      .i_ghr_train_idx_fold(f0_ghr_train_idx_fold),
      .i_ghr_train_tag_fold(f0_ghr_train_tag_fold),
      .i_ghr_train_taken(f0_ghr_train_taken),
      .i_ghr_train_alloc(f0_ghr_train_alloc),
      .o_taken(btb_taken_raw),
      .o_taken_steer(btb_steer_raw),
      .o_taken_pos(btb_taken_pos),
      .o_target(f0_btb_eff_target),
      .o_target_page_cross(f0_btb_page_cross),
      .o_target_even_dir_idx(f0_btb_even_dir_idx),
      .o_compressed(btb_compressed),
      .o_is_call(btb_is_call),
      .o_is_return(btb_is_return),
      .o_is_call_raw(btb_is_call_raw),
      .o_is_return_raw(btb_is_return_raw),
      .o_is_jump(btb_is_jump),
      .o_strong(btb_strong),
      .o_base_taken(btb_base_taken),
      .o_base_pos(btb_base_pos),
      .o_base_compressed(btb_base_comp),
      .o_target_halfword(btb_target_halfword),
      .o_is_span(btb_is_span),
      .o_need_word1(btb_need_word1),
      .o_target_is_cached(),
      .o_w0_hit(),
      .o_w1_hit(),
      .o_w0_taken(),
      .o_w0_sel(btb_w0_sel),
      .o_w1_target(btb_w1_target),
      .o_w1_even_dir_idx(btb_w1_even_dir_idx),
      .o_w1_is_call(btb_w1_is_call),
      .o_w1_is_return(btb_w1_is_return),
      .o_w1_is_jump(btb_w1_is_jump),
      .o_w1_strong(btb_w1_strong),
      .o_w0_link_inc(btb_w0_link_inc),
      .o_w1_link_inc(btb_w1_link_inc),
      .o_w0_link_hw(btb_w0_link_hw),
      .o_w1_link_hw(btb_w1_link_hw),
      .i_update(btb_update_q),
      .i_update_pc(btb_update_pc_q),
      .i_update_target(btb_update_target_q),
      .i_update_taken(btb_update_taken_q),
      .i_update_compressed(btb_update_compressed_q),
      .i_update_call(btb_update_call_q),
      .i_update_return(btb_update_return_q),
      .i_update_jump(btb_update_jump_q),
      .i_early_update_active(btb_early_update_active_q),
      .i_early_update_pc(btb_early_update_pc_q),
      .i_early_update_taken(btb_early_update_taken_q),
      .i_late_update_pc(btb_late_update_pc_q),
      .i_late_update_taken(btb_late_update_taken_q),
      .i_late_update_keep_count(btb_install_only_q),
      .i_invalidate_all(btb_invalidate_active)
  );

  logic [3:0] dir_taken_f0;
  fetch_dir_4b #(
      .XLEN(XLEN),
      .BIM_BITS(riscv_pkg::BpDirIdxBits)
  ) u_fetch_dir_4b (
      .i_clk,
      .i_rst(i_pipeline_ctrl.reset),
      .i_pc(pc),
      .i_pc_even_dir_idx(pc_even_dir_idx),
      .o_taken(dir_taken_f0),
      .i_update_valid(i_dir_update_valid),
      .i_update_idx(i_dir_update_idx),
      .i_update_taken(i_dir_update_taken)
  );

  // Qualify F0 fast-BTB prediction: block when prediction is disabled, on a
  // faulting word 0, after a tag resteer, while a pure-pop RAS restore updates
  // u_ras, or while a spanning BTB target is completing. Bare-mode tier
  // matching is already folded inside u_fetch_btb_2w.
  logic f0_span_fault_veto;
  logic f0_span_btb_fire;
  logic f0_pred_en;
  logic f0_btb_valid;
  logic pc_realign_allowed;
  // Width selection is speculative performance state. It never certifies
  // response bytes: F1 still requires the provider's word-1 certificate.
  // Remember conditional fall-through recovery until a predicted call/return
  // changes the local flow. Correct jumps do not strengthen the fast-BTB
  // counter, and the install of a correct return or JAL keeps it; a strong jump
  // therefore records repeated recovery, while a strong conditional records
  // direction confidence.
  logic path_recovery_q;
  logic call_recovery_q;
  logic return_recovery_q;
  // Track multi-cycle fetch waits (3+ cycles with an in-flight F1 request)
  // that indicate refills beyond the fetch buffer, and decay over subsequent
  // served requests so small resident loops keep complete entry windows.
  // Back-end stalls clear the detector and hold a short cooldown so
  // execution-bound loops do not arm fetch-miss realignment.
  logic [1:0] f1_wait_q;
  logic [3:0] miss_decay_q;
  logic [3:0] stall_cool_q;
  logic fetch_miss_active_q;

  logic early_pred_ret, early_pred_jump, early_pred_strong, early_target_halfword;
  assign early_pred_ret = span_btb_valid_q ? span_btb_pending_q.is_return : f1_req_q.btb_is_return;
  assign early_pred_jump = span_btb_valid_q ? span_btb_pending_q.is_jump : f1_req_q.btb_is_jump;
  assign early_pred_strong =
      span_btb_valid_q ? span_btb_pending_q.counter_strong : f1_req_q.btb_strong;
  assign early_target_halfword =
      span_btb_valid_q ? span_btb_pending_q.target[1] : f1_req_q.btb_target[1];

  // Separate early (EX/PD/spanning/collapsed) policy updates from live F0 BTB
  // steering so live BTB hits cross only one mux behind btb_steer_raw.
  logic f0_btb_policy_early;
  logic f0_btb_policy_taken;
  logic f0_ras_policy_early;
  logic f0_ras_policy_taken;
  assign f0_btb_policy_early =
      !any_redirect && !f1_resteer_raw && f0_launch_raw && !f0_span_btb_fire && f0_pred_en;
  assign f0_btb_policy_taken = f0_btb_policy_early && btb_steer_raw;
  assign f0_ras_policy_early =
      f0_btb_policy_early && !i_from_ex_comb.ras_misprediction && !f1_span_tail_fault;
  assign f0_ras_policy_taken = f0_ras_policy_early && btb_steer_raw;

  logic early_ras_push, early_ras_pop, early_pred_transfer;
  assign early_ras_push = !any_redirect && !i_from_ex_comb.ras_misprediction &&
      !f1_ras_restore_comb && !fetch_fault0_live &&
      ((f0_launch_raw && f0_span_btb_fire && span_btb_pending_q.is_call) ||
       (f1_collapsed_btb_steer && f1_req_q.btb_is_call) ||
       (f1_collapsed_span_fire && span_btb_pending_q.is_call));
  assign early_ras_pop = !any_redirect && !i_from_ex_comb.ras_misprediction &&
      !f1_ras_restore_comb && !fetch_fault0_live &&
      ((f0_launch_raw && f0_span_btb_fire && span_btb_pending_q.is_return) ||
       (f1_collapsed_btb_steer && f1_req_q.btb_is_return) ||
       (f1_collapsed_span_fire && span_btb_pending_q.is_return));
  assign early_pred_transfer = !any_redirect && !f1_resteer_raw &&
      ((f0_launch_raw && f0_span_btb_fire) ||
       (f1_collapsed_accept_raw && (f1_collapsed_span_fire_raw || f1_collapsed_btb_steer_raw)));

  (* keep = "true" *)logic call_recovery_early_d;
  (* keep = "true" *)logic return_recovery_early_d;
  logic call_recovery_f0_d;
  logic return_recovery_f0_d;
  assign call_recovery_early_d =
      (early_ras_push && !early_ras_pop) ? early_pred_strong : call_recovery_q;
  assign call_recovery_f0_d =
      (btb_is_call_raw && !btb_is_return_raw) ? btb_strong : call_recovery_q;
  assign return_recovery_early_d =
      i_from_ex_comb.branch_taken ? i_from_ex_comb.btb_update_return :
      (i_pd_redirect && !i_pipeline_ctrl.stall) ? 1'b0 :
      early_ras_pop ? early_pred_strong :
      early_pred_transfer ? 1'b0 : return_recovery_q;
  assign return_recovery_f0_d = (f0_ras_policy_early && btb_is_return_raw) ? btb_strong : 1'b0;

  always_ff @(posedge i_clk) begin
    // A branch recovery and its flush arrive together. Train from that
    // recovery; unrelated flushes discard this speculative policy state.
    if (i_pipeline_ctrl.reset || (frontend_flush && !i_from_ex_comb.branch_taken) ||
        i_trap_ctrl.trap_taken || i_trap_ctrl.mret_taken || i_fence_i_flush) begin
      path_recovery_q     <= 1'b0;
      call_recovery_q     <= 1'b0;
      return_recovery_q   <= 1'b0;
      f1_wait_q           <= 2'd0;
      miss_decay_q        <= 4'd0;
      stall_cool_q        <= 4'd0;
      fetch_miss_active_q <= 1'b0;
    end else begin
      if (i_from_ex_comb.branch_taken && !i_from_ex_comb.btb_update_jump &&
          !i_from_ex_comb.btb_update_taken)
        path_recovery_q <= 1'b1;
      else if (f0_ras_push_q || f0_ras_pop_q ||
          (i_pd_redirect && !i_pipeline_ctrl.stall &&
           (i_pd_redirect_ras_push || i_pd_redirect_ras_pop)))
        path_recovery_q <= 1'b0;
      call_recovery_q   <= f0_ras_policy_taken ? call_recovery_f0_d : call_recovery_early_d;
      return_recovery_q <= f0_btb_policy_taken ? return_recovery_f0_d : return_recovery_early_d;
      if (i_pipeline_ctrl.stall) begin
        f1_wait_q           <= 2'd0;
        miss_decay_q        <= 4'd0;
        stall_cool_q        <= 4'd15;
        fetch_miss_active_q <= 1'b0;
      end else begin
        if (|stall_cool_q) stall_cool_q <= stall_cool_q - 4'd1;
        if (f1_req_valid_q && !instr_valid_f1) begin
          if (f1_wait_q == 2'd2) begin
            if (!(|stall_cool_q)) begin
              miss_decay_q        <= 4'd11;
              fetch_miss_active_q <= 1'b1;
            end
          end else begin
            f1_wait_q <= f1_wait_q + 2'd1;
          end
        end else begin
          f1_wait_q <= 2'd0;
          if (f1_req_valid_q && instr_valid_f1 && |miss_decay_q) begin
            miss_decay_q        <= miss_decay_q - 4'd1;
            fetch_miss_active_q <= (miss_decay_q > 4'd1);
          end
        end
      end
    end
  end

  (* keep = "true" *)logic early_entry_protect;
  (* keep = "true" *)logic f0_entry_protect;
  logic ex_redirect_protect;
  logic pd_redirect_protect;
  // Use the source PC's bare PMA class as a grouping hint, including under
  // translation; this does not select the provider or certify a physical pair.
  // The uncached class keeps returns complete and protects other predicted
  // entries on stable paths without conditional fall-through recovery. The
  // cached class protects jumps, calls, and conditionals unless a
  // strongly-taken word-aligned conditional fires while recent multi-cycle
  // fetch waits are active; cached returns follow the calling path's recovery
  // state and also retain complete windows for well-predicted returns while
  // no fetch waits are active. EX call redirects to cached halfword-aligned
  // targets and cross-tier uncached-to-cached PD call redirects also retain a
  // complete first window.
  assign early_entry_protect = pc_is_cached ?
      ((early_pred_jump && !early_pred_ret) ||
       (early_pred_ret &&
        (call_recovery_q || (!early_pred_strong && !fetch_miss_active_q))) ||
       (!early_pred_jump &&
        (!early_pred_strong || early_target_halfword || !fetch_miss_active_q))) :
      (early_pred_ret || !path_recovery_q);
  assign f0_entry_protect = pc_is_cached ?
      ((btb_is_jump && !btb_is_return_raw) ||
       (btb_is_return_raw &&
        (call_recovery_q || (!btb_strong && !fetch_miss_active_q))) ||
       (!btb_is_jump &&
        (!btb_strong || btb_target_halfword || !fetch_miss_active_q))) :
      (btb_is_return_raw || !path_recovery_q);
  assign ex_redirect_protect = !i_from_ex_comb.btb_update_call ||
      i_from_ex_comb.btb_update_return ||
      (pc_is_cached && i_from_ex_comb.branch_target_address[1]);
  // Check only the physical address bits so late PD redirect targets do not
  // traverse a 64-bit upper-half reduction before o_realign_allowed.
  logic pd_redirect_target_cached;
  assign pd_redirect_target_cached = riscv_pkg::pma_cached_ok(
      XLEN'(i_pd_redirect_target[riscv_pkg::PhysAddrBits-1:0])
  );
  assign pd_redirect_protect = !i_pd_redirect_ras_push || i_pd_redirect_ras_pop ||
      (!pc_is_cached && !i_fetch_translation_active && pd_redirect_target_cached);
  logic f0_btb_steer_now;
  logic [XLEN-1:0] f0_btb_link;
  logic f0_btb_link_cached;

  // A translated pair can cross from BRAM to DDR or back at a page
  // boundary. Each provider owns only its own tier. Consume word 0 alone,
  // then fetch word 1 as the leading word on its own port. Leave a fault
  // on either word attached to the original request. Keep a stalled
  // collapsed request's width until F1 can capture another translation.
  logic immu_split_tier, f0_split_tier;
  logic immu_split_tier_early, fetch_fault0_early;
  logic f0_split_tier_early, f0_allow_prediction;
  logic f0_short_window;
  assign f0_split_tier = immu_split_tier && (!collapsed_armed_q || !f0_stop_fetch);
  assign f0_split_tier_early = immu_split_tier_early && (!collapsed_armed_q || !f0_stop_fetch);
  assign f0_short_window = (&pc[$clog2(
      FETCH_LINE_BYTES
  )-1:2]) && (pc_realign_allowed || immu_split_tier_early);

  // F0 launch, F1 payload capture and provider publication each require
  // a valid translation. Form their width and prediction inputs alongside
  // the page comparison. Keep the qualified fault on the RAS and span veto
  // paths, which also handle a saved response while F0 is invalid.
  assign f0_span_fault_veto = span_btb_valid_q && !f1_cancel_span_raw && fetch_fault0_live;
  assign f0_span_btb_fire = span_btb_valid_q && !f1_cancel_span_raw && !fetch_fault0_live;
  assign f0_allow_prediction = !i_disable_branch_prediction && !fetch_fault0_early &&
      !f1_resteer_nopred_q && !ras_restore_pure_pop_q &&
      (i_fetch_translation_active || riscv_pkg::pma_fetch_ok(
      pc
  ));
  assign f0_pred_en = f0_allow_prediction && !f0_split_tier_early &&
      (!span_btb_valid_q || f1_cancel_span_raw);
  assign f0_btb_valid = f0_pred_en && btb_taken_raw;
  // Keep same-tier protected entries complete. Request word 1 for
  // a launched non-spanning prediction beyond word 0 unless cached return
  // recovery suppresses the optional wait.
  assign o_fetch_need_word1 = !f0_split_tier_early && (&pc[$clog2(
      FETCH_LINE_BYTES
  )-1:2]) && (!pc_realign_allowed ||
              (f0_pred_en && !(pc_is_cached && return_recovery_q) && btb_need_word1));
  assign f0_btb_steer_now = f0_pred_en && btb_steer_raw;

  // Resolve the PC's lower-priority span and prediction controls without the
  // served-word comparison. With a valid F1 request and instruction, a tag
  // mismatch selects the higher-priority F1 resteer. Otherwise this cancel
  // condition equals f1_cancel_span_raw whenever the PC can use these arms.
  // Keep the original qualifiers above for request capture and RAS updates.
  logic f1_cancel_span_pc;
  logic f0_span_btb_fire_pc;
  logic f0_pred_en_pc;
  assign f1_cancel_span_pc = f1_req_valid_q && i_instr_valid &&
      !f1_req_q.span_tail && f1_req_q.btb_taken && f1_req_q.btb_is_span && !f1_btb_ok;
  // F0 launch also requires !f0_stop_fetch. Only the provider can sample
  // a new width while stopped, so the PC needs no stop or arm check here.
  assign f0_span_btb_fire_pc = span_btb_valid_q && !f1_cancel_span_pc && !fetch_fault0_early;
  assign f0_pred_en_pc = f0_allow_prediction && !immu_split_tier_early &&
      (!span_btb_valid_q || f1_cancel_span_pc);

  // Precompute word+1, word+2, and per-word candidate link addresses and
  // cached-region flags in parallel with BTB tag compare so only one 2:1 LUT3
  // mux controlled by btb_w0_taken sits on the F0 link path.
  (* keep = "true" *) logic [XLEN-3:0] pc_word_p1;
  (* keep = "true" *) logic [XLEN-3:0] pc_word_p2;
  logic pc_p1_cached;
  logic pc_p2_cached;
  logic [XLEN-3:0] w0_link_word;
  logic [XLEN-3:0] w1_link_word;
  logic w0_link_cached;
  logic w1_link_cached;
  assign pc_word_p1 = pc[XLEN-1:2] + (XLEN - 2)'(1);
  assign pc_word_p2 = pc[XLEN-1:2] + (XLEN - 2)'(2);
  assign pc_p1_cached = riscv_pkg::pma_cached_ok({pc_word_p1, 2'b00});
  assign pc_p2_cached = riscv_pkg::pma_cached_ok({pc_word_p2, 2'b00});
  assign w0_link_word = btb_w0_link_inc ? pc_word_p1 : pc[XLEN-1:2];
  assign w1_link_word = btb_w1_link_inc ? pc_word_p2 : pc_word_p1;
  assign w0_link_cached = btb_w0_link_inc ? pc_p1_cached : pc_is_cached;
  assign w1_link_cached = btb_w1_link_inc ? pc_p2_cached : pc_p1_cached;
  assign f0_btb_link = btb_w0_sel ?
      {w0_link_word, btb_w0_link_hw, 1'b0} : {w1_link_word, btb_w1_link_hw, 1'b0};
  assign f0_btb_link_cached = btb_w0_sel ? w0_link_cached : w1_link_cached;

  // ===========================================================================
  // F0: Decoupled PC Controller (instance name kept for RVFI/testbench probes)
  // ===========================================================================
  logic [riscv_pkg::BpDirIdxBits-3:0] f1_resteer_even_dir_idx;

  fetch_pc_decoupled #(
      .XLEN(XLEN),
      .BTB_INDEX_BITS(FAST_BTB_INDEX_BITS),
      .BIM_BITS(riscv_pkg::BpDirIdxBits),
      .PRECOMPUTED_RESTEER_DIR(1'b1),
      .FETCH_LINE_BYTES(FETCH_LINE_BYTES)
  ) pc_controller_inst (
      .i_clk,
      .i_boot_addr,
      .i_reset(i_pipeline_ctrl.reset),
      .i_trap_taken(i_trap_ctrl.trap_taken),
      .i_mret_taken(i_trap_ctrl.mret_taken),
      .i_trap_target(i_trap_ctrl.trap_target),
      .i_fence_i_flush(i_fence_i_flush),
      .i_fence_i_target(i_fence_i_target),
      .i_branch_taken(i_from_ex_comb.branch_taken),
      .i_branch_target(i_from_ex_comb.branch_target_address),
      .i_pd_redirect(i_pd_redirect && !i_pipeline_ctrl.stall),
      .i_pd_redirect_target(i_pd_redirect_target),
      .i_any_redirect(any_redirect),
      .i_f1_resteer(f1_resteer_raw),
      .i_f1_resteer_target(f1_resteer_target),
      .i_f1_resteer_even_dir_idx(f1_resteer_even_dir_idx),
      .i_f1_resteer_page_cross(f1_resteer_page_cross),
      .i_early_entry_protect(early_entry_protect),
      .i_f0_entry_protect(f0_entry_protect),
      .i_ex_redirect_protect(ex_redirect_protect),
      .i_pd_redirect_protect(pd_redirect_protect),
      .i_f0_launch(f0_launch_raw),
      .i_f0_split_tier(immu_split_tier_early),
      .i_force_short(f0_split_tier),
      .i_f1_collapsed_accept(f1_collapsed_accept_raw),
      .i_f0_span_btb_fire(f0_span_btb_fire_pc),
      .i_collapsed_span_btb_fire(f1_collapsed_span_fire_raw),
      .i_span_btb_target(span_btb_pending_q.target),
      .i_span_btb_even_dir_idx(span_btb_pending_q.even_dir_idx),
      .i_collapsed_btb_taken(f1_collapsed_btb_steer_raw),
      .i_collapsed_btb_target(f1_req_q.btb_target),
      .i_collapsed_btb_even_dir_idx(f1_req_q.btb_even_dir_idx),
      .i_btb_en(f0_pred_en_pc),
      .i_btb_taken(btb_steer_raw),
      .i_btb_target(f0_btb_eff_target),
      .i_btb_page_cross(f0_btb_page_cross),
      .i_btb_even_dir_idx(f0_btb_even_dir_idx),
      .o_pc(pc),
      .o_immu_pc(immu_pc),
      .o_pc_page_cross(pc_page_cross),
      .o_realign_allowed(pc_realign_allowed),
      .o_pc_tage_lookup(pc_tage_lookup),
      .o_pc_even_btb_idx(pc_even_btb_idx),
      .o_pc_even_dir_idx(pc_even_dir_idx),
      .o_next_pc(next_pc),
      .o_pc_update_en(pc_update_en),
      .o_f0_self_loop(f0_self_loop),
      .o_tage_hist_push(o_tage_hist_push),
      .o_tage_hist_restore_arm(o_tage_hist_restore_arm),
      .o_fetch_redirect(o_fetch_redirect),
      .o_fetch_cached_retarget(o_fetch_cached_retarget),
      .o_fetch_xret_retarget(o_fetch_xret_retarget),
      .o_npc_sel(npc_sel),
      .o_npc_val()
  );

  assign o_pc = pc;
  assign o_tage_fetch_path_bits = pc_tage_lookup[3:2];

  // ===========================================================================
  // Instruction MMU (decoupled from PD/ID, also selects the F0 window width)
  // ===========================================================================
  logic immu_line_after_ok;
  immu #(
      .XLEN(XLEN),
      .NUM_ENTRIES(16),
      .PA_VALID_COPIES(riscv_pkg::FetchPaHoldCopies),
      .PA_COPY_HOLD(1'b1)
  ) u_immu (
      .i_clk(i_clk),
      .i_rst(i_pipeline_ctrl.reset),
      .i_active(i_fetch_translation_active),
      .i_priv_u(i_fetch_priv_u),
      .i_tlb_invalidate(i_tlb_invalidate),
      .i_tlb_flush(i_tlb_flush),
      .i_asid(i_fetch_asid),
      .i_full_flush(i_flush_all),
      .i_pc(immu_pc),
      .i_pc_page_cross(pc_page_cross),
      .o_pa0(fetch_pa0_live),
`ifdef FROST_RVY
      .o_pa0_cached(o_fetch_pa0_cached),
`endif
      .o_pa1(fetch_pa1_live),
      .o_pa_valid(fetch_pa_valid),
      .o_split_hint(o_fetch_split_hint),
      .o_pa_valid_copy(),
      .o_fault0(fetch_fault0_live),
      .o_fault0_page(o_fetch_fault0_page),
      .o_fault1(o_fetch_fault1),
      .o_fault1_page(o_fetch_fault1_page),
      .o_split_tier(immu_split_tier),
      .o_fault0_early(fetch_fault0_early),
      .o_split_tier_early(immu_split_tier_early),
      .o_line_after_ok(immu_line_after_ok),
      .o_walk_req_valid(o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(o_walk_vpn),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_walk_resp(i_walk_resp)
  );

  assign o_fetch_pa0 = fetch_pa0_live;
  assign o_fetch_pa1 = fetch_pa1_live;
  assign o_fetch_pa_valid = fetch_pa_valid;
  assign o_fetch_fault0 = fetch_fault0_live;
  assign o_fetch_line_after_ok = immu_line_after_ok && !i_fetch_trap_hold;
  assign o_fetch_pa_hold = 1'b0;
  assign o_fetch_pa_hold_copy = '0;

  // ===========================================================================
  // Return Address Stack (speculative F0 push/pop, exact EX/PD/F1 restore)
  // ===========================================================================
  assign pd_ras_restore = i_pd_redirect && !i_pipeline_ctrl.stall && !frontend_flush &&
      !i_trap_ctrl.trap_taken && !i_trap_ctrl.mret_taken && !i_fence_i_flush &&
      !i_from_ex_comb.branch_taken && !i_from_ex_comb.ras_misprediction;

  // Resolve F1's effective RAS checkpoint (using live u_ras outputs when the
  // window launched during a pure-pop RAS restore cycle).
  logic [RasPtrBits-1:0] f1_eff_ras_ckpt_tos;
  logic [RasPtrBits:0] f1_eff_ras_ckpt_cnt;
  logic [XLEN-1:0] f1_eff_ras_ckpt_top;
  assign f1_eff_ras_ckpt_tos = f1_req_q.ras_ckpt_from_live ? ras_tos : f1_req_q.ras_ckpt_tos;
  assign f1_eff_ras_ckpt_cnt = f1_req_q.ras_ckpt_from_live ?
      ras_valid_count : f1_req_q.ras_ckpt_cnt;
  assign f1_eff_ras_ckpt_top = f1_req_q.ras_ckpt_from_live ? ras_top : f1_req_q.ras_ckpt_top;

  // Register unified EX/PD/F1 RAS restores and their precomputed cached-region
  // flags by one cycle so ROB commit, PD redirect, and F1 validation paths
  // never drive return_address_stack's RAM write ports or ras_cached_q directly.
  assign f1_ras_restore_comb = !any_redirect && !i_from_ex_comb.ras_misprediction &&
      (f1_resteer || f1_span_tail_fault);

  logic ex_ras_top_cached;
  logic ex_ras_link_cached;
  logic pd_ras_top_cached;
  logic pd_ras_link_cached;
  logic f1_ras_top_cached;
  assign ex_ras_top_cached = riscv_pkg::pma_cached_ok(i_from_ex_comb.ras_restore_top);
  assign ex_ras_link_cached = riscv_pkg::pma_cached_ok(
      i_from_ex_comb.ras_push_address_after_restore
  );
  assign pd_ras_top_cached = riscv_pkg::pma_cached_ok(pd_ras_ckpt_top_q);
  assign pd_ras_link_cached = riscv_pkg::pma_cached_ok(i_pd_redirect_ras_link);
  assign f1_ras_top_cached  = f1_req_q.ras_ckpt_from_live ?
      ras_top_is_cached : riscv_pkg::pma_cached_ok(
      f1_req_q.ras_ckpt_top
  );

  logic ras_restore_comb;
  logic [RasPtrBits-1:0] ras_restore_tos_comb;
  logic [RasPtrBits:0] ras_restore_cnt_comb;
  logic [XLEN-1:0] ras_restore_top_comb;
  logic ras_restore_push_comb;
  logic ras_restore_pop_comb;
  logic [XLEN-1:0] ras_restore_link_comb;
  logic ras_restore_top_cached_comb;
  logic ras_restore_link_cached_comb;

  always_comb begin
    // F1 restores never push, so the restore link mux needs only EX vs PD.
    ras_restore_link_comb = i_from_ex_comb.ras_misprediction ?
        i_from_ex_comb.ras_push_address_after_restore : i_pd_redirect_ras_link;
    ras_restore_link_cached_comb = i_from_ex_comb.ras_misprediction ?
        ex_ras_link_cached : pd_ras_link_cached;

    if (i_from_ex_comb.ras_misprediction) begin
      ras_restore_comb            = 1'b1;
      ras_restore_tos_comb        = i_from_ex_comb.ras_restore_tos;
      ras_restore_cnt_comb        = i_from_ex_comb.ras_restore_valid_count;
      ras_restore_top_comb        = i_from_ex_comb.ras_restore_top;
      ras_restore_push_comb       = i_from_ex_comb.ras_push_after_restore;
      ras_restore_pop_comb        = i_from_ex_comb.ras_pop_after_restore;
      ras_restore_top_cached_comb = ex_ras_top_cached;
    end else if (pd_ras_restore) begin
      ras_restore_comb            = 1'b1;
      ras_restore_tos_comb        = pd_ras_ckpt_tos_q;
      ras_restore_cnt_comb        = pd_ras_ckpt_cnt_q;
      ras_restore_top_comb        = pd_ras_ckpt_top_q;
      ras_restore_push_comb       = i_pd_redirect_ras_push;
      ras_restore_pop_comb        = i_pd_redirect_ras_pop;
      ras_restore_top_cached_comb = pd_ras_top_cached;
    end else begin
      // Default payload to F1's checkpoint so f1_ras_restore_comb drives only
      // the 1-bit restore flags and never fans out across 64-bit payload flops.
      ras_restore_comb            = f1_ras_restore_comb;
      ras_restore_tos_comb        = f1_eff_ras_ckpt_tos;
      ras_restore_cnt_comb        = f1_eff_ras_ckpt_cnt;
      ras_restore_top_comb        = f1_eff_ras_ckpt_top;
      ras_restore_push_comb       = 1'b0;
      ras_restore_pop_comb        = 1'b0;
      ras_restore_top_cached_comb = f1_ras_top_cached;
    end
  end

  // Precompute per-source post-restore emptiness and link selection before the
  // EX/PD/F1 mux so late EX checkpoint counts cross only one 3:1 LUT.
  logic ex_ras_nonempty;
  logic pd_ras_nonempty;
  logic f1_ras_nonempty;
  logic ex_ras_uses_link;
  logic pd_ras_uses_link;
  logic ras_restore_nonempty_next;
  logic ras_restore_uses_link_next;
  assign ex_ras_nonempty =
      (i_from_ex_comb.ras_push_after_restore && !i_from_ex_comb.ras_pop_after_restore) ? 1'b1 :
      (i_from_ex_comb.ras_pop_after_restore && !i_from_ex_comb.ras_push_after_restore) ?
          (i_from_ex_comb.ras_restore_valid_count > (RasPtrBits + 1)'(1)) :
          (i_from_ex_comb.ras_restore_valid_count != '0);
  assign pd_ras_nonempty =
      (i_pd_redirect_ras_push && !i_pd_redirect_ras_pop) ? 1'b1 :
      (i_pd_redirect_ras_pop && !i_pd_redirect_ras_push) ?
          (pd_ras_ckpt_cnt_q > (RasPtrBits + 1)'(1)) :
          (pd_ras_ckpt_cnt_q != '0);
  assign f1_ras_nonempty = (f1_eff_ras_ckpt_cnt != '0);
  assign ex_ras_uses_link = i_from_ex_comb.ras_push_after_restore &&
      (!i_from_ex_comb.ras_pop_after_restore || (i_from_ex_comb.ras_restore_valid_count != '0));
  assign pd_ras_uses_link = i_pd_redirect_ras_push &&
      (!i_pd_redirect_ras_pop || (pd_ras_ckpt_cnt_q != '0));
  assign ras_restore_nonempty_next = i_from_ex_comb.ras_misprediction ? ex_ras_nonempty :
      (pd_ras_restore ? pd_ras_nonempty : (f1_ras_restore_comb && f1_ras_nonempty));
  assign ras_restore_uses_link_next = i_from_ex_comb.ras_misprediction ? ex_ras_uses_link :
      (pd_ras_restore ? pd_ras_uses_link : 1'b0);

  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      ras_restore_q           <= 1'b0;
      ras_restore_pure_pop_q  <= 1'b0;
      ras_restore_nonempty_q  <= 1'b0;
      ras_restore_uses_link_q <= 1'b0;
    end else begin
      ras_restore_q           <= ras_restore_comb;
      ras_restore_pure_pop_q  <= ras_restore_comb && ras_restore_pop_comb && !ras_restore_push_comb;
      ras_restore_nonempty_q  <= ras_restore_nonempty_next;
      ras_restore_uses_link_q <= ras_restore_uses_link_next;
    end
  end

  // Restore payload flops are only consumed when ras_restore_q is asserted;
  // omit reset to keep synchronous reset off 128+ data bits.
  always_ff @(posedge i_clk) begin
    ras_restore_tos_q         <= ras_restore_tos_comb;
    ras_restore_cnt_q         <= ras_restore_cnt_comb;
    ras_restore_top_q         <= ras_restore_top_comb;
    ras_restore_push_q        <= ras_restore_push_comb;
    ras_restore_pop_q         <= ras_restore_pop_comb;
    ras_restore_link_q        <= ras_restore_link_comb;
    ras_restore_top_cached_q  <= ras_restore_top_cached_comb;
    ras_restore_link_cached_q <= ras_restore_link_cached_comb;
  end

  assign f0_ras_push = !any_redirect && !i_from_ex_comb.ras_misprediction && !f1_ras_restore_comb &&
      !fetch_fault0_live &&
      ((f0_launch && ((f0_btb_steer_now && btb_is_call_raw) ||
                      (f0_span_btb_fire && span_btb_pending_q.is_call))) ||
       (f1_collapsed_btb_steer && f1_req_q.btb_is_call) ||
       (f1_collapsed_span_fire && span_btb_pending_q.is_call));
  assign f0_ras_pop = !any_redirect && !i_from_ex_comb.ras_misprediction && !f1_ras_restore_comb &&
      !fetch_fault0_live &&
      ((f0_launch && ((f0_btb_steer_now && btb_is_return_raw) ||
                      (f0_span_btb_fire && span_btb_pending_q.is_return))) ||
       (f1_collapsed_btb_steer && f1_req_q.btb_is_return) ||
       (f1_collapsed_span_fire && span_btb_pending_q.is_return));
  // Whenever f0_ras_push fires, spanning ops are uniquely selected by
  // (span_btb_valid_q && !f1_cancel_span_raw) and collapsed-lead ops by
  // f1_collapsed_accept_raw, keeping redirects and f1_btb_ok off the 64-bit mux.
  assign f0_ras_link = (span_btb_valid_q && !f1_cancel_span_raw) ?
      span_btb_pending_q.link : (f1_collapsed_accept_raw ? f1_req_q.btb_link : f0_btb_link);
  assign f0_ras_link_cached = (span_btb_valid_q && !f1_cancel_span_raw) ?
      span_btb_pending_q.link_cached :
      (f1_collapsed_accept_raw ? f1_req_q.btb_link_cached : f0_btb_link_cached);

  // Register F0's speculative push/pop by one cycle to match return_address_stack's
  // pending-op contract: o_top/o_tos/o_valid_count reflect the prior cycle's push/pop
  // with zero-cycle bypass, stay free of this cycle's own op (giving exact pre-op
  // checkpoints and exact return targets), and avoid a combinational loop through o_top.
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      f0_ras_push_q <= 1'b0;
      f0_ras_pop_q  <= 1'b0;
    end else if (any_redirect || i_from_ex_comb.ras_misprediction || f1_ras_restore_comb) begin
      f0_ras_push_q <= 1'b0;
      f0_ras_pop_q  <= 1'b0;
    end else begin
      f0_ras_push_q <= f0_ras_push;
      f0_ras_pop_q  <= f0_ras_pop;
    end
  end

  // f0_ras_link_q is only consumed when f0_ras_push_q is asserted; omit reset.
  always_ff @(posedge i_clk) begin
    f0_ras_link_q        <= f0_ras_link;
    f0_ras_link_cached_q <= f0_ras_link_cached;
  end

  // Maintain the per-entry cached-region shadow in lockstep with u_ras purely from
  // registered F0/restore flops.
  logic [RasPtrBits:0] ras_sh_cnt_after_push;
  logic ras_sh_restore_swap_req;
  logic ras_sh_do_restore_swap;
  logic ras_sh_do_restore_push;
  logic ras_sh_do_swap;
  logic ras_sh_do_push;
  logic [RasPtrBits-1:0] ras_sh_write_base;
  logic [RasPtrBits-1:0] ras_sh_above_addr;
  logic ras_sh_link_cached;
  logic ras_sh_top_write;
  logic ras_sh_above_write;
  logic ras_sh_top_data;

  assign ras_sh_cnt_after_push = (ras_cached_cnt_q != (RasPtrBits + 1)'(riscv_pkg::RasDepth)) ?
      (ras_cached_cnt_q + (RasPtrBits + 1)'(1)) : ras_cached_cnt_q;
  assign ras_sh_restore_swap_req = ras_restore_pop_q && ras_restore_push_q;
  assign ras_sh_do_restore_swap  =
      ras_restore_q && ras_sh_restore_swap_req && (ras_restore_cnt_q != '0);
  assign ras_sh_do_restore_push = ras_restore_q && ras_restore_push_q && !ras_sh_restore_swap_req;
  assign ras_sh_do_swap = !ras_restore_q && ras_sh_pending_swap;
  assign ras_sh_do_push = !ras_restore_q && ras_sh_pending_push;
  assign ras_sh_write_base = ras_restore_q ? ras_restore_tos_q : ras_cached_tos_q;
  assign ras_sh_above_addr = ras_sh_write_base + RasPtrBits'(1);
  assign ras_sh_link_cached = ras_restore_q ? ras_restore_link_cached_q : f0_ras_link_cached_q;
  assign ras_sh_top_write = ras_restore_q || ras_sh_do_swap;
  assign ras_sh_above_write = ras_sh_do_restore_push || ras_sh_do_push;
  assign ras_sh_top_data         = (ras_sh_do_restore_swap || ras_sh_do_swap) ?
      ras_sh_link_cached : ras_restore_top_cached_q;

  always_comb begin
    ras_sh_tos_next = ras_cached_tos_q;
    ras_sh_cnt_next = ras_cached_cnt_q;
    if (ras_sh_pending_push) begin
      ras_sh_tos_next = ras_cached_tos_q + RasPtrBits'(1);
      ras_sh_cnt_next = ras_sh_cnt_after_push;
    end else if (ras_sh_pending_pop) begin
      ras_sh_tos_next = ras_cached_tos_q - RasPtrBits'(1);
      ras_sh_cnt_next = ras_cached_cnt_q - (RasPtrBits + 1)'(1);
    end
    if (ras_restore_q) begin
      if (ras_sh_restore_swap_req) begin
        ras_sh_tos_next = ras_restore_tos_q;
        ras_sh_cnt_next = ras_restore_cnt_q;
      end else if (ras_restore_pop_q && (ras_restore_cnt_q != '0)) begin
        ras_sh_tos_next = ras_restore_tos_q - RasPtrBits'(1);
        ras_sh_cnt_next = ras_restore_cnt_q - (RasPtrBits + 1)'(1);
      end else if (ras_restore_push_q) begin
        ras_sh_tos_next = ras_restore_tos_q + RasPtrBits'(1);
        ras_sh_cnt_next = (ras_restore_cnt_q != (RasPtrBits + 1)'(riscv_pkg::RasDepth)) ?
            (ras_restore_cnt_q + (RasPtrBits + 1)'(1)) : ras_restore_cnt_q;
      end else begin
        ras_sh_tos_next = ras_restore_tos_q;
        ras_sh_cnt_next = ras_restore_cnt_q;
      end
    end
  end

  logic [riscv_pkg::RasDepth-1:0] ras_cached_next;
  always_comb begin
    ras_cached_next = ras_cached_q;
    if (ras_sh_top_write) ras_cached_next[ras_sh_write_base] = ras_sh_top_data;
    if (ras_sh_above_write) ras_cached_next[ras_sh_above_addr] = ras_sh_link_cached;
  end

  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      ras_cached_q       <= '0;
      ras_top_cached_q   <= 1'b0;
      ras_below_cached_q <= 1'b0;
      ras_cached_tos_q   <= '0;
      ras_cached_cnt_q   <= '0;
      ras_cached_ne0_q   <= 1'b0;
      ras_cached_gt1_q   <= 1'b0;
    end else begin
      ras_cached_tos_q   <= ras_sh_tos_next;
      ras_cached_cnt_q   <= ras_sh_cnt_next;
      ras_cached_ne0_q   <= (ras_sh_cnt_next != '0);
      ras_cached_gt1_q   <= (ras_sh_cnt_next > (RasPtrBits + 1)'(1));
      ras_cached_q       <= ras_cached_next;
      ras_top_cached_q   <= ras_cached_next[ras_sh_tos_next];
      ras_below_cached_q <= ras_cached_next[ras_sh_tos_next-RasPtrBits'(1)];
    end
  end

  // Drive all return_address_stack write controls directly from flops.
  return_address_stack #(
      .RAS_DEPTH(riscv_pkg::RasDepth),
      .RAS_PTR_BITS(RasPtrBits)
  ) u_ras (
      .i_clk,
      .i_rst(i_pipeline_ctrl.reset),
      .i_push(f0_ras_push_q),
      .i_pop(f0_ras_pop_q),
      .i_push_address(f0_ras_link_q),
      .i_misprediction(ras_restore_q),
      .i_restore_tos(ras_restore_tos_q),
      .i_restore_valid_count(ras_restore_cnt_q),
      .i_restore_top(ras_restore_top_q),
      .i_pop_after_restore(ras_restore_pop_q),
      .i_push_after_restore(ras_restore_push_q),
      .i_push_address_after_restore(ras_restore_link_q),
      .o_nonempty(ras_nonempty),
      .o_top(ras_top),
      .o_tos(ras_tos),
      .o_valid_count(ras_valid_count)
  );

  // ===========================================================================
  // Synchronous Predictors (Backing BTB, TAGE, ITTAGE)
  // ===========================================================================
  // f1_pred_hold_q already captures live predictor outputs whenever
  // f1_pred_fresh_q is asserted and holds them across miss stalls, so tie
  // i_lookup_capture high on u_tage_predictor and u_ittage_predictor to drop
  // their redundant internal hold registers and high-fanout capture flops.
  logic [XLEN-1:0] f1_win_pc;
  assign f1_win_pc = f1_req_q.pc;

  logic [3:0] backing_win_hit_live;
  logic [3:0] backing_win_comp_live;
  logic [3:0] backing_win_ret_live;
  logic [3:0][BackingTargetBits-1:0] backing_win_target_live;

  logic backing_refresh_q;
  logic [XLEN-1:0] backing_refresh_pc_q;
  always_ff @(posedge i_clk) begin
    backing_refresh_q    <= i_pd_backing_refresh && !i_debug_mode;
    backing_refresh_pc_q <= i_pd_backing_refresh_pc;
  end

  // The backing BTB clears one set per cycle after a reset or after the last
  // cycle of a BTB invalidation. It makes no prediction until the walk ends.
  // The table's one reset input takes both, so the pipeline reset joins here.
  (* max_fanout = 32 *) logic backing_btb_clear;
  assign backing_btb_clear = i_pipeline_ctrl.reset || btb_invalidate_active;

  backing_btb #(
      .XLEN(XLEN),
      .PRECOMPARE_WIN_PC(1'b1)
  ) u_backing_btb (
      .i_clk,
      .i_reset(backing_btb_clear),
      .i_redirect(|npc_sel[5:1]),
      .i_lookup_index(pc_tage_lookup[BackingIndexBits+1:2]),
      .i_packet_pc('0),
      .i_packet_compressed(1'b0),
      .o_hit(),
      .o_compressed(),
      .o_return(),
      .o_target(),
      .o_slot2_return_by_size(),
      .o_slot2_target_by_size(),
      .i_lookup_pc(pc),
      .i_win_pc(f1_win_pc),
      .o_win_hit(backing_win_hit_live),
      .o_win_compressed(backing_win_comp_live),
      .o_win_return(backing_win_ret_live),
      .o_win_target(backing_win_target_live),
      // Only a recovery trains this table. The install of a correct return or
      // JAL must not keep renewing or writing entries here.
      .i_update(i_from_ex_comb.btb_update && i_from_ex_comb.btb_update_jump &&
                (!COLD_RETURN || i_from_ex_comb.branch_taken) && !i_debug_mode),
      .i_update_pc(i_from_ex_comb.btb_update_pc),
      .i_update_target(i_from_ex_comb.btb_update_target),
      .i_update_compressed(i_from_ex_comb.btb_update_compressed),
      .i_update_return(i_from_ex_comb.btb_update_return),
      .i_refresh(backing_refresh_q && !i_debug_mode),
      .i_refresh_pc(backing_refresh_pc_q)
  );

  logic [riscv_pkg::TageLookupHiBit:2] tage_word_live;
  logic [riscv_pkg::TageLookupHiBit:2] tage_word_next_live;
  riscv_pkg::tage_lookup_t tage_bank0_live;
  riscv_pkg::tage_lookup_t tage_bank1_live;
  riscv_pkg::tage_match_t tage_bank0_upper_live;
  riscv_pkg::tage_match_t tage_bank1_upper_live;

  tage_predictor #(
      .HIST_BITS(riscv_pkg::TageDirHistBits),
      .USE_EXTERNAL_FOLD_INDEX(USE_EXTERNAL_TAGE_FOLD),
      .HALFWORD_KEY(TAGE_HALFWORD_KEY)
  ) u_tage_predictor (
      .i_clk,
      .i_lookup_word(pc_tage_lookup),
      .i_lookup_hist(i_tage_hist),
      .i_lookup_fold_index(i_tage_hist_fold),
      .i_lookup_capture(1'b1),
      .o_lookup_word(tage_word_live),
      .o_lookup_word_next(tage_word_next_live),
      .o_lookup_hist(),
      .o_bank0(tage_bank0_live),
      .o_bank1(tage_bank1_live),
      .o_bank0_upper(tage_bank0_upper_live),
      .o_bank1_upper(tage_bank1_upper_live),
      .i_train_valid(i_tage_train_valid),
      .i_train_lookup(i_tage_train_lookup),
      .i_train_bank(i_tage_train_bank),
      .i_train_alt_taken(i_tage_train_alt_taken),
      .i_train_taken(i_tage_train_taken),
      .i_train_mispredicted(i_tage_train_mispredicted)
  );

  riscv_pkg::itt_lookup_t itt_bank0_live;
  riscv_pkg::itt_lookup_t itt_bank1_live;
  logic [1:0] itt_hit_live;
  logic [1:0][IttTargetBits-1:0] itt_target_live;
  logic [riscv_pkg::TageHistBits-1:0] itt_hist_live;

  ittage_predictor u_ittage_predictor (
      .i_clk,
      .i_lookup_word(pc_tage_lookup),
      .i_lookup_hist(i_itt_hist),
      .i_lookup_capture(1'b1),
      .o_lookup_hist(itt_hist_live),
      .o_bank0(itt_bank0_live),
      .o_bank1(itt_bank1_live),
      .o_hit(itt_hit_live),
      .o_target(itt_target_live),
      .i_train_valid(i_itt_train_valid),
      .i_train_lookup(i_itt_train_lookup),
      .i_train_bank(i_itt_train_bank),
      .i_train_target(i_itt_train_target),
      .i_train_mispredicted(i_itt_train_mispredicted)
  );

  // Collect the matches of the halfwords that have their own.
  function automatic tage_word_t tage_word_result(input riscv_pkg::tage_lookup_t word,
                                                  input riscv_pkg::tage_match_t upper);
    tage_word_t result;
    result.index = word.index;
    result.tag   = word.tag;
    for (int h = 0; h < TageHalves; h++) begin
      result.hit[h]              = (h == 0) ? word.hit : upper.hit;
      result.taken[h]            = (h == 0) ? word.taken : upper.taken;
      result.alt_tagged[h]       = (h == 0) ? word.alt_tagged : upper.alt_tagged;
      result.alt_tagged_taken[h] = (h == 0) ? word.alt_tagged_taken : upper.alt_tagged_taken;
    end
    tage_word_result = result;
  endfunction

  // Select live or miss-held synchronous predictor results.
  pred_hold_t f1_pred_live;
  pred_hold_t f1_pred;
  assign f1_pred_live.tage_word      = tage_word_live;
  assign f1_pred_live.tage_word_next = tage_word_next_live;
  assign f1_pred_live.tage_bank0     = tage_word_result(tage_bank0_live, tage_bank0_upper_live);
  assign f1_pred_live.tage_bank1     = tage_word_result(tage_bank1_live, tage_bank1_upper_live);
  assign f1_pred_live.itt_bank0      = itt_bank0_live;
  assign f1_pred_live.itt_bank1      = itt_bank1_live;
  assign f1_pred_live.itt_hit        = itt_hit_live;
  assign f1_pred_live.itt_target     = itt_target_live;
  assign f1_pred_live.itt_hist       = itt_hist_live;
  assign f1_pred_live.backing_hit    = backing_win_hit_live;
  assign f1_pred_live.backing_comp   = backing_win_comp_live;
  assign f1_pred_live.backing_ret    = backing_win_ret_live;
  assign f1_pred_live.backing_target = backing_win_target_live;

  assign f1_pred                     = f1_pred_fresh_q ? f1_pred_live : f1_pred_hold_q;

  // ===========================================================================
  // F1: Tag Check, Boundary Walk, False-BTB Validation, and Window Packing
  // ===========================================================================
  // Compare both providers' 62-bit served-word tags against f1_req_q.pc in
  // parallel 3-bit-chunk LUT trees to keep carry chains and provider_q muxing
  // off the F1 accept/resteer cone.
  localparam int unsigned ServedWordBits = XLEN - 2;
  localparam int unsigned TagChunkCount  = (ServedWordBits + 2) / 3;
  localparam int unsigned TagGroupCount  = (TagChunkCount + 5) / 6;
  (* keep = "true" *)logic [TagChunkCount-1:0] f1_tag_low_chunk;
  (* keep = "true" *)logic [TagChunkCount-1:0] f1_tag_high_chunk;
  (* keep = "true" *)logic [TagGroupCount-1:0] f1_tag_low_group;
  (* keep = "true" *)logic [TagGroupCount-1:0] f1_tag_high_group;
  for (genvar k = 0; k < TagChunkCount; k++) begin : gen_f1_tag_chunks
    localparam int unsigned W = (ServedWordBits - 3 * k < 3) ? (ServedWordBits - 3 * k) : 3;
    assign f1_tag_low_chunk[k]  = ~|(i_served_word_low[3*k+:W] ^ f1_req_q.pc[2+3*k+:W]);
    assign f1_tag_high_chunk[k] = ~|(i_served_word_high[3*k+:W] ^ f1_req_q.pc[2+3*k+:W]);
  end
  for (genvar k = 0; k < TagGroupCount; k++) begin : gen_f1_tag_groups
    localparam int unsigned W = (TagChunkCount - 6 * k < 6) ? (TagChunkCount - 6 * k) : 6;
    assign f1_tag_low_group[k]  = &f1_tag_low_chunk[6*k+:W];
    assign f1_tag_high_group[k] = &f1_tag_high_chunk[6*k+:W];
  end
  // Reduce each provider's 4-bit tag group independently of i_instr_valid,
  // then select by provider once so i_instr_valid enters at the final gate.
  // A complete boundary window also requires a certified word 1 or a word-0
  // fault; an uncertified boundary reply never accepts and falls back to F1
  // resteer or collapsed F0 launch so the provider reloads need_word1.
  logic f1_tag_match_low;
  logic f1_tag_match_high;
  logic f1_tag_match;
  logic f1_word1_ok;
  logic f1_resp_match;
  assign f1_tag_match_low = &f1_tag_low_group;
  assign f1_tag_match_high = &f1_tag_high_group;
  assign f1_tag_match = i_instr_pc_metadata_served_high ? f1_tag_match_high : f1_tag_match_low;
  assign f1_word1_ok = !(&f1_req_q.pc[$clog2(
      FETCH_LINE_BYTES
  )-1:2]) || f1_req_q.short_win || i_instr_word1_ready || i_instr_fault0;
  assign f1_resp_match = f1_tag_match && f1_word1_ok;

  assign f1_accept_raw = f1_req_valid_q && instr_valid_f1 && f1_resp_match;
  // collapsed_armed_q is only set after fetch_pa_valid was observed for this
  // PC, so keep live u_immu translation valid off the F1 accept cone.
  assign f1_collapsed_accept_raw = !f1_req_valid_q && collapsed_armed_q && !f0_stop_fetch &&
      i_instr_valid && f1_resp_match;
  assign f1_tag_resteer_raw = f1_req_valid_q && instr_valid_f1 && !f1_resp_match;

  assign f1_accept = !any_redirect && f1_accept_raw;
  assign f1_tag_resteer = !any_redirect && f1_tag_resteer_raw;
  assign f1_collapsed_accept = !any_redirect && f1_collapsed_accept_raw;

  // Extract the four halfwords and their predecode sideband fields from i_instr.
  logic [15:0] hw_raw[4];
  logic [3:0] hw_comp;
  logic [3:0] hw_allows_s2;
  logic [3:0] hw_s2_start_nonctrl;
  logic [3:0] hw_cond_branch;
  logic [3:0] hw_is_indirect;
  logic [3:0] hw_is_control;
  logic [1:0] hw_rvc_src_hot[4];
  logic [4:0] hw_rvc_b24_20[4];
  logic [2:0] hw_rvc_rs1_rest[4];
  logic [22:0] hw_rvc_extra[4];
  logic [3:0] hw_fault;
  logic [3:0] hw_fault_page;

  logic [SbWidth-1:0] sb_w0;
  logic [SbWidth-1:0] sb_w1;
  assign sb_w0 = i_instr_sideband[SbWidth-1:0];
  assign sb_w1 = i_instr_sideband[2*SbWidth-1:SbWidth];

  assign hw_raw[0] = i_instr[15:0];
  assign hw_raw[1] = i_instr[31:16];
  assign hw_raw[2] = i_instr[47:32];
  assign hw_raw[3] = i_instr[63:48];

  assign hw_comp[0] = sb_w0[riscv_pkg::ImemSbIsCompressedLo];
  assign hw_comp[1] = sb_w0[riscv_pkg::ImemSbIsCompressedHi];
  assign hw_comp[2] = sb_w1[riscv_pkg::ImemSbIsCompressedLo];
  assign hw_comp[3] = sb_w1[riscv_pkg::ImemSbIsCompressedHi];

  assign hw_allows_s2[0] = sb_w0[riscv_pkg::ImemSbAllowsSlot2AfterLo];
  assign hw_allows_s2[1] = sb_w0[riscv_pkg::ImemSbAllowsSlot2AfterHi];
  assign hw_allows_s2[2] = sb_w1[riscv_pkg::ImemSbAllowsSlot2AfterLo];
  assign hw_allows_s2[3] = sb_w1[riscv_pkg::ImemSbAllowsSlot2AfterHi];

  assign hw_s2_start_nonctrl[0] = sb_w0[riscv_pkg::ImemSbSlot2StartNonctrlLo];
  assign hw_s2_start_nonctrl[1] = sb_w0[riscv_pkg::ImemSbSlot2StartNonctrlHi];
  assign hw_s2_start_nonctrl[2] = sb_w1[riscv_pkg::ImemSbSlot2StartNonctrlLo];
  assign hw_s2_start_nonctrl[3] = sb_w1[riscv_pkg::ImemSbSlot2StartNonctrlHi];

  assign hw_cond_branch[0] = sb_w0[riscv_pkg::ImemSbCondBranchLo];
  assign hw_cond_branch[1] = sb_w0[riscv_pkg::ImemSbCondBranchHi];
  assign hw_cond_branch[2] = sb_w1[riscv_pkg::ImemSbCondBranchLo];
  assign hw_cond_branch[3] = sb_w1[riscv_pkg::ImemSbCondBranchHi];

  assign hw_is_control[0] = sb_w0[riscv_pkg::ImemSbIsControlLo];
  assign hw_is_control[1] = sb_w0[riscv_pkg::ImemSbIsControlHi];
  assign hw_is_control[2] = sb_w1[riscv_pkg::ImemSbIsControlLo];
  assign hw_is_control[3] = sb_w1[riscv_pkg::ImemSbIsControlHi];

  assign hw_is_indirect[0] = sb_w0[riscv_pkg::ImemSbIsIndirectLo];
  assign hw_is_indirect[1] = sb_w0[riscv_pkg::ImemSbIsIndirectHi];
  assign hw_is_indirect[2] = sb_w1[riscv_pkg::ImemSbIsIndirectLo];
  assign hw_is_indirect[3] = sb_w1[riscv_pkg::ImemSbIsIndirectHi];

`ifdef FROST_RVY_HYBRID
  // Zyhybrid: instruction memory holds the capability-mode table's fields
  // (riscv_pkg::imem_make_sideband). In Integer Pointer Mode the 16-bit
  // encodings are the RV64C ones (riscv-priv-integration.adoc, "16-bit RVY
  // instructions available", including Zcd). Convert the stored expansion
  // directly so the raw parcel need only drive the queue and jump checks.
  // rvc_predecode_equiv compares the result to the RV64C decoder for
  // every compressed parcel, including illegal ones. A native halfword's
  // fields do not depend on the mode. The mode changes only at a flush,
  // which empties the fetch path, and is the PCC's already in the cycle
  // after it (cpu_ooo checks it), so every parcel is expanded in the mode it
  // executes in.
  logic [1:0] hw_rvc_src_hot_cap[4];
  logic [4:0] hw_rvc_b24_20_cap[4];
  logic [2:0] hw_rvc_rs1_rest_cap[4];
  logic [22:0] hw_rvc_extra_cap[4];
  for (genvar h = 0; h < 4; h++) begin : gen_rvc_int_table
    logic [31:0] expanded;
    logic illegal;
    logic int_table;
    rvc_integer_expansion int_decompressor (
        .i_cap({
          hw_rvc_extra_cap[h][22:15], hw_rvc_b24_20_cap[h], hw_rvc_rs1_rest_cap[h][2:1],
          hw_rvc_src_hot_cap[h], hw_rvc_rs1_rest_cap[h][0], hw_rvc_extra_cap[h][14:0]
        }),
        .o_integer({illegal, expanded})
    );
    assign int_table = i_rvy_int_mode && (hw_raw[h][1:0] != 2'b11);
    // rs1 (bits [19:15]) split as the sideband holds it: bits [2:1] and the
    // rest, {rs1[4:3], rs1[0]}.
    assign hw_rvc_src_hot[h] = int_table ? expanded[17:16] : hw_rvc_src_hot_cap[h];
    assign hw_rvc_b24_20[h] = int_table ? expanded[24:20] : hw_rvc_b24_20_cap[h];
    assign hw_rvc_rs1_rest[h] = int_table ? {expanded[19:18], expanded[15]} :
                                            hw_rvc_rs1_rest_cap[h];
    assign hw_rvc_extra[h] = int_table ? {illegal, expanded[31:25], expanded[14:0]} :
                                         hw_rvc_extra_cap[h];
  end
  assign hw_rvc_src_hot_cap[0] = sb_w0[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2];
  assign hw_rvc_src_hot_cap[1] = sb_w0[riscv_pkg::ImemSbRvcSourceHotHiLsb+:2];
  assign hw_rvc_src_hot_cap[2] = sb_w1[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2];
  assign hw_rvc_src_hot_cap[3] = sb_w1[riscv_pkg::ImemSbRvcSourceHotHiLsb+:2];

  assign hw_rvc_b24_20_cap[0] = sb_w0[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5];
  assign hw_rvc_b24_20_cap[1] = sb_w0[riscv_pkg::ImemSbRvcBits24To20HiLsb+:5];
  assign hw_rvc_b24_20_cap[2] = sb_w1[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5];
  assign hw_rvc_b24_20_cap[3] = sb_w1[riscv_pkg::ImemSbRvcBits24To20HiLsb+:5];

  assign hw_rvc_rs1_rest_cap[0] = sb_w0[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3];
  assign hw_rvc_rs1_rest_cap[1] = sb_w0[riscv_pkg::ImemSbRvcRs1RestHiLsb+:3];
  assign hw_rvc_rs1_rest_cap[2] = sb_w1[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3];
  assign hw_rvc_rs1_rest_cap[3] = sb_w1[riscv_pkg::ImemSbRvcRs1RestHiLsb+:3];

  assign hw_rvc_extra_cap[0] = sb_w0[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  assign hw_rvc_extra_cap[1] = sb_w0[riscv_pkg::ImemSbRvcExtraHiLsb+:23];
  assign hw_rvc_extra_cap[2] = sb_w1[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  assign hw_rvc_extra_cap[3] = sb_w1[riscv_pkg::ImemSbRvcExtraHiLsb+:23];
`else
  assign hw_rvc_src_hot[0] = sb_w0[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2];
  assign hw_rvc_src_hot[1] = sb_w0[riscv_pkg::ImemSbRvcSourceHotHiLsb+:2];
  assign hw_rvc_src_hot[2] = sb_w1[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2];
  assign hw_rvc_src_hot[3] = sb_w1[riscv_pkg::ImemSbRvcSourceHotHiLsb+:2];

  assign hw_rvc_b24_20[0] = sb_w0[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5];
  assign hw_rvc_b24_20[1] = sb_w0[riscv_pkg::ImemSbRvcBits24To20HiLsb+:5];
  assign hw_rvc_b24_20[2] = sb_w1[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5];
  assign hw_rvc_b24_20[3] = sb_w1[riscv_pkg::ImemSbRvcBits24To20HiLsb+:5];

  assign hw_rvc_rs1_rest[0] = sb_w0[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3];
  assign hw_rvc_rs1_rest[1] = sb_w0[riscv_pkg::ImemSbRvcRs1RestHiLsb+:3];
  assign hw_rvc_rs1_rest[2] = sb_w1[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3];
  assign hw_rvc_rs1_rest[3] = sb_w1[riscv_pkg::ImemSbRvcRs1RestHiLsb+:3];

  assign hw_rvc_extra[0] = sb_w0[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  assign hw_rvc_extra[1] = sb_w0[riscv_pkg::ImemSbRvcExtraHiLsb+:23];
  assign hw_rvc_extra[2] = sb_w1[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  assign hw_rvc_extra[3] = sb_w1[riscv_pkg::ImemSbRvcExtraHiLsb+:23];
`endif

  // Propagate launch-cycle spanning-branch fault vetoes into F1 word-0 fault
  // purely from registered f1_req_q.span_veto (captured on both F0 launch and
  // collapsed-lead arming) so live u_immu faults never enter F1, the parcel
  // queue, or PD.
  logic f1_fault0_eff;
  assign f1_fault0_eff = i_instr_fault0 || f1_req_q.span_veto;
  // A launched prediction can retain its complete response when word 1 is
  // available. A collapsed response keeps the width selected for sequential
  // progress, because its PC has not yet advanced. The effective width drives
  // packing, carry, recovery and prepared queue availability together.
  logic f1_short_win;
  logic f1_full_pred;
  assign f1_full_pred = f1_req_valid_q && f1_req_q.btb_taken &&
      !f1_req_q.btb_is_span && i_instr_word1_ready;
  assign f1_short_win = f1_req_q.short_win && !f1_full_pred;
  assign hw_fault = {i_instr_fault1, i_instr_fault1, f1_fault0_eff, f1_fault0_eff};
  assign hw_fault_page = {
    i_instr_fault1_page, i_instr_fault1_page, i_instr_fault0_page, i_instr_fault0_page
  };

  // Walk instruction boundaries directly from flop-only entry state.
  // Because f1_btb_ok requires !f1_btb_fault (which guarantees word 0 did not
  // fault, and word 1 did not fault when btb_pos >= 2), boundary validity at
  // f1_btb_pos depends only on 6 inputs (f1_start_at_1, f1_btb_pos[1:0], and
  // hw_comp[2:0]) and folds into one LUT6.
  logic f1_start_off;
  logic f1_is_span_tail;
  logic f1_start_at_1;

  assign f1_start_off    = f1_start_off_q;
  assign f1_is_span_tail = f1_req_valid_q ? f1_req_q.span_tail : span_btb_valid_q;
  assign f1_start_at_1   = f1_start_off || (!f1_is_span_tail && f1_carry_hi_q);

  // Validate F0's registered fast-BTB prediction against actual instruction
  // boundaries, size, control-flow opcode class, and fetch faults. Both normal
  // F1 accepts and collapsed-lead accepts read from f1_req_q flops so F0's
  // BTB/dir/RAS/IMMU lookup never chains into F1, the parcel queue, or PD.
  logic f1_collapsed_btb_en;
  logic f1_src_btb_taken;
  logic f1_src_btb_is_span;
  logic [1:0] f1_src_btb_pos;
  logic f1_src_btb_comp;
  logic [XLEN-1:0] f1_src_btb_target;

  assign f1_collapsed_btb_en = !i_disable_branch_prediction && !btb_invalidate_active;
  assign f1_src_btb_taken   = f1_req_valid_q ?
      f1_req_q.btb_taken : (f1_req_q.btb_taken && f1_collapsed_btb_en);
  assign f1_src_btb_is_span = f1_req_q.btb_is_span;
  assign f1_src_btb_pos = f1_req_q.btb_pos;
  assign f1_src_btb_comp = f1_req_q.btb_comp;
  assign f1_src_btb_target = f1_req_q.btb_target;

  logic [1:0] f1_btb_pos;
  logic f1_btb_fault;
  (* keep = "true" *) logic f1_btb_valid_start;
  logic btb_hw_comp;
  logic f1_btb_taken_raw;
  logic f1_valid_btb_taken;
  logic f1_false_btb;

  assign f1_btb_pos = f1_src_btb_pos;
  // f1_req_q.btb_veto registers span_veto together with a short window's
  // prediction into word 1 (positions 2-3, or a 32-bit instruction at hw[1]).
  // A certified complete response removes only that width veto. Translation
  // faults and the spanning-word veto retain their original ownership.
  assign f1_btb_fault = i_instr_fault0 || f1_req_q.span_veto ||
      (f1_req_q.btb_veto && !f1_full_pred) ||
      (i_instr_fault1 && (f1_btb_pos[1] || (f1_btb_pos == 2'd1 && !hw_comp[1])));

  function automatic logic is_start(input logic [1:0] pos,
                                    input logic start_at_1, input logic [2:0] compressed);
    logic vs1_nf;
    logic vs2_nf;
    vs1_nf = start_at_1 || compressed[0];
    vs2_nf = vs1_nf ? compressed[1] : 1'b1;
    unique case (pos)
      2'd0:    is_start = !start_at_1;
      2'd1:    is_start = vs1_nf;
      2'd2:    is_start = vs2_nf;
      default: is_start = (vs1_nf && !compressed[1]) || (vs2_nf && compressed[2]);
    endcase
  endfunction

  assign f1_btb_valid_start = is_start(f1_btb_pos, f1_start_at_1, hw_comp[2:0]);

  // Validate the PC-only winner at its own position. A short request can
  // supply word 1 only for a launched, non-spanning prediction with a
  // complete response. A fault on a later span tail is checked at drain.
  logic [1:0] base_pos;
  logic base_needs_word1;
  logic base_full;
  logic f1_base_taken;
  assign base_pos = f1_req_q.base_pos;
  assign base_needs_word1 = base_pos[1] || (base_pos == 2'd1 && !f1_req_q.base_comp);
  assign base_full = !f1_req_q.short_win || (f1_req_valid_q && i_instr_word1_ready &&
      !(base_pos == 2'd3 && !f1_req_q.base_comp));
  assign f1_base_taken = f1_req_q.base_taken && (f1_req_valid_q || f1_collapsed_btb_en) &&
      !f1_is_span_tail && !f1_fault0_eff && (!base_needs_word1 || (base_full && !i_instr_fault1)) &&
      is_start(base_pos, f1_start_at_1, hw_comp[2:0]) &&
      (hw_comp[base_pos] == f1_req_q.base_comp) &&
      hw_is_control[base_pos];

  // Validate the predicted position against the same predecode as the queue.
  assign btb_hw_comp = hw_comp[f1_btb_pos];
  assign f1_btb_ok = f1_btb_valid_start && (btb_hw_comp == f1_src_btb_comp) &&
      hw_is_control[f1_btb_pos] && !f1_btb_fault;

  // Redirect-free, tag-match-free, and IMMU-free taken flag for parcel packing
  // and push count. If a spanning branch's second word faults at F0, that next
  // window carries fault=1 on hw[0], so drain clears btb_predicted_taken via
  // s1_fault_hi / s2_fault when the 32-bit instruction assembles.
  assign f1_btb_taken_raw = !f1_is_span_tail && f1_src_btb_taken && f1_btb_ok;
  assign f1_valid_btb_taken = (f1_accept || f1_collapsed_accept) && f1_btb_taken_raw;

  assign f1_false_btb_raw         =
      f1_accept_raw && !f1_req_q.span_tail && f1_req_q.btb_taken && !f1_btb_ok;
  assign f1_cancel_span_raw = f1_false_btb_raw && f1_req_q.btb_is_span;
  assign f1_false_btb_resteer_raw = f1_false_btb_raw && !f1_req_q.btb_is_span;
  assign f1_false_btb = !any_redirect && f1_false_btb_raw;
  assign f1_cancel_span = !any_redirect && f1_cancel_span_raw;
  assign f1_false_btb_resteer = !any_redirect && f1_false_btb_resteer_raw;
  assign f1_span_tail_fault = f1_accept && f1_req_q.span_tail && f1_fault0_eff;

  assign f1_collapsed_btb_steer_raw = !span_btb_valid_q &&
      f1_req_q.btb_taken && !f1_req_q.btb_is_span && f1_collapsed_btb_en && f1_btb_ok;
  assign f1_collapsed_btb_steer = f1_collapsed_accept && f1_collapsed_btb_steer_raw;
  assign f1_collapsed_btb_span_raw = f1_collapsed_accept_raw && !span_btb_valid_q &&
      f1_req_q.btb_taken && f1_req_q.btb_is_span && f1_collapsed_btb_en && f1_btb_ok;
  assign f1_collapsed_btb_span = !any_redirect && f1_collapsed_btb_span_raw;
  assign f1_collapsed_span_fire_raw = span_btb_valid_q && !i_instr_fault0 && !f1_req_q.span_veto;
  assign f1_collapsed_span_fire = f1_collapsed_accept && f1_collapsed_span_fire_raw;

  logic f1_false_btb_resteer_cond;
  assign f1_false_btb_resteer_cond =
      !f1_req_q.span_tail && f1_req_q.btb_taken && !f1_req_q.btb_is_span && !f1_btb_ok;
  assign f1_resteer_raw = f1_req_valid_q && instr_valid_f1 &&
      (!f1_resp_match || f1_false_btb_resteer_cond);
  assign f1_resteer = !any_redirect && f1_resteer_raw;
  // Recover after the bytes consumed by F1: +4 for a short response, +8
  // for a complete one, including a certified predicted window. A short
  // window's even index already names the next line's word 0.
  assign f1_resteer_target = f1_tag_resteer_raw ? f1_req_q.pc : {
    f1_req_q.pc[XLEN-1:3] + (XLEN - 3)'(1), f1_req_q.pc[2] & !f1_short_win, 2'b00
  };
  logic [riscv_pkg::BpDirIdxBits-3:0] f1_resteer_even_dir_p1;
  assign f1_resteer_even_dir_p1 =
      f1_req_q.even_dir_idx + (riscv_pkg::BpDirIdxBits - 2)'(!f1_short_win);
  assign f1_resteer_even_dir_idx = f1_tag_resteer_raw ?
      f1_req_q.even_dir_idx : f1_resteer_even_dir_p1;
  // The page-end test of f1_resteer_target, without its adder. A tag miss
  // refetches f1_req_q.pc; any other resteer steps past it. Short windows
  // have pc[3] set (fetch_pc_decoupled requires FETCH_LINE_BYTES >= 16) and
  // land on word 0 of the next line.
  assign f1_resteer_page_cross = (&f1_req_q.pc[11:4]) && f1_req_q.pc[2] &&
      (f1_req_q.pc[3] == f1_tag_resteer_raw);

  // F0 launches a new fetch when memory is valid, translation is ready, the
  // parcel queue has headroom, and no redirect, resteer, or collapsed accept
  // is taking this cycle. Express directly in terms of f1_resp_match and
  // i_instr_valid to avoid chaining through f1_resteer_raw and collapsed accept.
  assign f0_launch_raw = i_instr_valid && fetch_pa_valid && !f0_stop_fetch &&
      (f1_req_valid_q ? (f1_resp_match && !f1_false_btb_resteer_cond) :
                        !(collapsed_armed_q && f1_resp_match));
  assign f0_launch = !any_redirect && f0_launch_raw;

  // Next f1_carry_hi_q after an accepted window: set when a non-taken (or
  // spanning-taken, in case W+2 faults and drops span_tail) non-faulting
  // 32-bit instruction starts at hw[3] and extends into W+2:0. A short window
  // (word 0 only) carries from hw[1] into the next line's hw[0] instead; the
  // effective response width selects the boundary beside f1_btb_taken_raw.
  logic valid_start_hw1_native;
  logic valid_start_hw3;
  always_comb begin
    logic c0_f, c1_f, vs1_f, vs2_f;
    c0_f = hw_comp[0] || f1_fault0_eff;
    c1_f = hw_comp[1] || f1_fault0_eff;
    vs1_f = f1_start_at_1 || c0_f;
    vs2_f = vs1_f ? c1_f : 1'b1;
    valid_start_hw1_native = vs1_f && !c1_f;
    valid_start_hw3 = (vs1_f && !c1_f) || (vs2_f && hw_comp[2]);
  end

  logic f1_carry_boundary;
  assign f1_carry_boundary = f1_short_win ? valid_start_hw1_native :
      (valid_start_hw3 && !hw_comp[3] && !i_instr_fault1);
  logic f1_next_carry_hi;
  assign f1_next_carry_hi = !f1_is_span_tail && (!f1_btb_taken_raw || f1_src_btb_is_span) &&
      f1_carry_boundary;

  // Build the four candidate parcels and pack them left-aligned for the queue.
  // Use scalar packed structs rather than an unpacked array of structs so
  // Yosys resolves every field select cleanly.
  logic [3:0] f1_dir_taken;
  assign f1_dir_taken = f1_req_q.dir_taken;

  logic [3:0] q_count_ge;
  logic next_is_target_q;
  // At a target, leave an identity ADDI, ADD rd,x0,rs2 or C.MV to lead
  // a dependent load. Only the first word can start the window. ADD and
  // ADDI differ in opcode bit 5 and which source must be zero.
  (* keep = "true" *) logic move_opcode, move_funct_lo, move_funct_hi;
  (* keep = "true" *) logic move_rs1, move_rs2, native_move;
  assign move_opcode = {i_instr[6], i_instr[4:0]} == 6'b010011;
  assign move_funct_lo = {i_instr[25], i_instr[14:12]} == 4'b0;
  assign move_funct_hi = i_instr[31:26] == 6'b0;
  assign move_rs1 = |i_instr[19:15];
  assign move_rs2 = |i_instr[24:20];
  assign native_move = move_opcode && move_funct_lo && move_funct_hi &&
      (i_instr[5] ? (!move_rs1 && move_rs2) : (move_rs1 && !move_rs2));
  logic [3:0] target_move;
  for (genvar h = 0; h < 2; h++) begin : gen_target_move
    (* keep = "true" *) logic compressed_move, target_rd;
    assign compressed_move = {hw_raw[h][15:12], hw_raw[h][1:0]} == 6'b100010 &&
        hw_raw[h][6:2] != 0;
    assign target_rd = next_is_target_q && f1_start_off == 1'(h) && hw_raw[h][11:7] != 0;
    assign target_move[h] = target_rd && (compressed_move || (h == 0 && native_move));
  end
  assign target_move[3:2] = '0;

  // Match a halfword in three independent parts. The six partial
  // matches for a native return fit in a single final reduction.
  function automatic logic [2:0] match_half(input logic [15:0] raw, input logic [15:0] pattern);
    match_half = {
      raw[15:10] == pattern[15:10], raw[9:5] == pattern[9:5], raw[4:0] == pattern[4:0]
    };
  endfunction

  // Check JAL x0, C.J and C.JR ra separately from the two-halfword
  // return. A native return must fit entirely in this window.
  localparam logic [11:0] JalX0 = 12'h06f;
  (* keep = "true" *) logic [3:0] jump_encoding, native_return;
  (* keep = "true" *) logic [3:0] jump_hit, pair_veto;
  for (genvar h = 0; h < 4; h++) begin : gen_pair_jump
    logic predicted;
    (* dont_touch = "true", keep = "true" *) logic [2:0] c_jr;
    (* dont_touch = "true", keep = "true" *) logic jal_lo, jal_hi, c_j;
    assign jal_lo = hw_raw[h][5:0] == JalX0[5:0];
    assign jal_hi = hw_raw[h][11:6] == JalX0[11:6];
    assign c_j = {hw_raw[h][15:13], hw_raw[h][1:0]} == 5'b10101;
    assign c_jr = match_half(hw_raw[h], 16'h8082);
    assign jump_encoding[h] = (jal_lo && jal_hi) || c_j || (&c_jr);
    if (h == 3) begin : gen_last
      assign native_return[h] = 1'b0;
    end else begin : gen_return
      (* dont_touch = "true", keep = "true" *) logic [2:0] jalr_lo, jalr_hi;
      assign jalr_lo = match_half(hw_raw[h], 16'h8067);
      assign jalr_hi = match_half(hw_raw[h+1], 16'h0000);
      assign native_return[h] = (&jalr_lo) && (&jalr_hi);
    end
    assign predicted = f1_req_q.btb_taken && f1_req_q.btb_pos == 2'(h);
    assign jump_hit[h] = predicted && f1_req_valid_q && !f1_req_q.span_tail &&
        !f1_req_q.btb_is_span && !f1_req_q.btb_veto && !f1_req_q.span_veto &&
        f1_req_q.btb_comp == hw_comp[h] && !i_instr_fault0 && !i_instr_fault1 &&
        hw_is_control[h] && (h != 3 || hw_comp[h]) && is_start(2'(h), f1_start_at_1, hw_comp[2:0]);
    // An empty queue cannot receive a target in this push. A spanned
    // prediction has no third metadata window for the target.
    assign pair_veto[h] = predicted && (f1_req_q.btb_is_span ||
        (!q_count_ge[0] && 2'(h) == {1'b0, f1_start_off}));
  end

  function automatic parcel_t make_parcel(
      input logic [15:0] p_raw, input logic p_allows_s2, input logic p_cond_branch,
      input logic p_s2_nonctrl, input logic p_indirect, input logic p_ctrl,
      input logic [1:0] p_src_hot, input logic [4:0] p_b24_20, input logic [2:0] p_rs1_rest,
      input logic [22:0] p_extra, input logic [1:0] p_hw_idx, input logic p_fault,
      input logic p_fault_page, input logic p_dir, input logic p_btb_taken, input logic p_bk_hit,
      input logic p_bk_comp, input logic p_bk_ret, input logic [BackingTargetBits-1:0] p_bk_tgt);
    parcel_t res;
    res.parcel = p_raw;
    res.allows_slot2_after = p_allows_s2 ||
        (riscv_pkg::PairBranchFallthrough && !pair_veto[p_hw_idx] &&
         (p_cond_branch || (jump_hit[p_hw_idx] &&
                            (jump_encoding[p_hw_idx] || native_return[p_hw_idx]))));
    res.slot2_start_nonctrl = p_s2_nonctrl && !target_move[p_hw_idx];
    res.is_indirect = p_indirect;
    res.is_control = p_ctrl;
    res.rvc_source_hot = p_src_hot;
    res.rvc_bits24_20 = p_b24_20;
    res.rvc_rs1_rest = p_rs1_rest;
    res.rvc_extra = p_extra;
    res.hw_in_win = p_hw_idx;
    res.fault = p_fault;
    res.fault_page = p_fault_page;
    res.bp_dir_taken = p_dir;
    res.btb_taken = p_btb_taken;
    res.base_taken = f1_base_taken && (base_pos == p_hw_idx);
    res.backing_hit = p_bk_hit;
    res.backing_compressed = p_bk_comp;
    res.backing_return = p_bk_ret;
    res.backing_target = p_bk_tgt;
    make_parcel = res;
  endfunction

  parcel_t f1_raw_p0, f1_raw_p1, f1_raw_p2, f1_raw_p3;
  assign f1_raw_p0 = make_parcel(
      hw_raw[0],
      hw_allows_s2[0],
      hw_cond_branch[0],
      hw_s2_start_nonctrl[0],
      hw_is_indirect[0],
      hw_is_control[0],
      hw_rvc_src_hot[0],
      hw_rvc_b24_20[0],
      hw_rvc_rs1_rest[0],
      hw_rvc_extra[0],
      2'd0,
      hw_fault[0],
      hw_fault_page[0],
      f1_dir_taken[0],
      f1_btb_taken_raw && (f1_btb_pos == 2'd0),
      f1_pred.backing_hit[0],
      f1_pred.backing_comp[0],
      f1_pred.backing_ret[0],
      f1_pred.backing_target[0]
  );
  assign f1_raw_p1 = make_parcel(
      hw_raw[1],
      hw_allows_s2[1],
      hw_cond_branch[1],
      hw_s2_start_nonctrl[1],
      hw_is_indirect[1],
      hw_is_control[1],
      hw_rvc_src_hot[1],
      hw_rvc_b24_20[1],
      hw_rvc_rs1_rest[1],
      hw_rvc_extra[1],
      2'd1,
      hw_fault[1],
      hw_fault_page[1],
      f1_dir_taken[1],
      f1_btb_taken_raw && (f1_btb_pos == 2'd1),
      f1_pred.backing_hit[1],
      f1_pred.backing_comp[1],
      f1_pred.backing_ret[1],
      f1_pred.backing_target[1]
  );
  assign f1_raw_p2 = make_parcel(
      hw_raw[2],
      hw_allows_s2[2],
      hw_cond_branch[2],
      hw_s2_start_nonctrl[2],
      hw_is_indirect[2],
      hw_is_control[2],
      hw_rvc_src_hot[2],
      hw_rvc_b24_20[2],
      hw_rvc_rs1_rest[2],
      hw_rvc_extra[2],
      2'd2,
      hw_fault[2],
      hw_fault_page[2],
      f1_dir_taken[2],
      f1_btb_taken_raw && (f1_btb_pos == 2'd2),
      f1_pred.backing_hit[2],
      f1_pred.backing_comp[2],
      f1_pred.backing_ret[2],
      f1_pred.backing_target[2]
  );
  assign f1_raw_p3 = make_parcel(
      hw_raw[3],
      hw_allows_s2[3],
      hw_cond_branch[3],
      hw_s2_start_nonctrl[3],
      hw_is_indirect[3],
      hw_is_control[3],
      hw_rvc_src_hot[3],
      hw_rvc_b24_20[3],
      hw_rvc_rs1_rest[3],
      hw_rvc_extra[3],
      2'd3,
      hw_fault[3],
      hw_fault_page[3],
      f1_dir_taken[3],
      f1_btb_taken_raw && (f1_btb_pos == 2'd3),
      f1_pred.backing_hit[3],
      f1_pred.backing_comp[3],
      f1_pred.backing_ret[3],
      f1_pred.backing_target[3]
  );

  logic f1_push_valid;
  logic [2:0] f1_push_count;
  logic f1_push_taken;
  logic [3:0][ParcelBits-1:0] f1_push_parcels;
  logic [1:0] btb_end_hw;
  logic [2:0] f1_push_count_taken;
  logic [2:0] f1_push_count_notaken;
  // Pass redirect-free push valid to u_parcel_queue; u_parcel_queue resets
  // pointers and counts synchronously when i_flush (pqueue_flush) fires.
  assign f1_push_valid = f1_resp_match && (f1_req_valid_q ? instr_valid_f1 :
      (i_instr_valid && collapsed_armed_q && !f0_stop_fetch));
  // When f1_btb_taken_raw holds, f1_src_btb_comp matches hw_comp[f1_btb_pos],
  // so both candidate push counts depend only on registered F1 state.
  assign btb_end_hw = f1_src_btb_pos + (f1_src_btb_comp ? 2'd0 : 2'd1);
  assign f1_push_count_taken = {1'b0, btb_end_hw} - {2'b00, f1_start_off} + 3'd1;
  // A short window supplies word 0 only: two halfwords, or one from hw[1].
  assign f1_push_count_notaken = f1_is_span_tail ? 3'd1 :
      f1_short_win ? (f1_start_off ? 3'd1 : 3'd2) : (f1_start_off ? 3'd3 : 3'd4);
  assign f1_push_taken = f1_btb_taken_raw && !f1_src_btb_is_span;
  // This hint only narrows slot-2 admission. Retain it across holes
  // in the response stream, including a cache or translation wait.
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset || pqueue_flush) next_is_target_q <= 1'b0;
    else if (f1_push_valid) next_is_target_q <= f1_push_taken;
  end
  assign f1_push_count = f1_push_taken ? f1_push_count_taken : f1_push_count_notaken;

  // Pass unshifted raw parcels to u_parcel_queue and fold f1_start_off into
  // the queue's bank-write and bypass index muxes.
  assign f1_push_parcels[0] = f1_raw_p0;
  assign f1_push_parcels[1] = f1_raw_p1;
  assign f1_push_parcels[2] = f1_raw_p2;
  assign f1_push_parcels[3] = f1_raw_p3;

  // Build window metadata record in window-word order (w0 = W, w1 = W+1).
  meta_t f1_push_meta;
  logic f1_w0_odd;
  logic [riscv_pkg::TageLookupHiBit:2] f1_tage_w0_tag;
  logic [riscv_pkg::TageLookupHiBit:2] f1_tage_w1_tag;
  logic [1:0] f1_tage_cov;
  tage_word_t f1_tage_w0;
  tage_word_t f1_tage_w1;

  assign f1_w0_odd      = f1_win_pc[2];
  assign f1_tage_w0_tag = f1_win_pc[riscv_pkg::TageLookupHiBit:2];
  assign f1_tage_w1_tag = (riscv_pkg::TageLookupHiBit - 1)'(f1_tage_w0_tag + 1'b1);
  assign f1_tage_cov[0] = (f1_pred.tage_word == f1_tage_w0_tag);
  assign f1_tage_cov[1] = (f1_pred.tage_word_next == f1_tage_w1_tag);
  assign f1_tage_w0     = f1_w0_odd ? f1_pred.tage_bank1 : f1_pred.tage_bank0;
  assign f1_tage_w1     = f1_w0_odd ? f1_pred.tage_bank0 : f1_pred.tage_bank1;

  always_comb begin
    f1_push_meta.word0_pc = f1_win_pc[XLEN-1:2];
    f1_push_meta.word1_pc = f1_win_pc[XLEN-1:2] + (XLEN - 2)'(1);
    f1_push_meta.btb_target_hi = f1_src_btb_target[XLEN-1:1];
    f1_push_meta.ras_ckpt_tos = f1_eff_ras_ckpt_tos;
    f1_push_meta.ras_ckpt_cnt = f1_eff_ras_ckpt_cnt;
    f1_push_meta.ras_ckpt_top = f1_eff_ras_ckpt_top;
    f1_push_meta.tage_cov = f1_tage_cov;
    f1_push_meta.tage_w0 = f1_tage_w0;
    f1_push_meta.tage_w1 = f1_tage_w1;
    f1_push_meta.itt_w0 = f1_w0_odd ? f1_pred.itt_bank1 : f1_pred.itt_bank0;
    f1_push_meta.itt_w1 = f1_w0_odd ? f1_pred.itt_bank0 : f1_pred.itt_bank1;
    f1_push_meta.itt_hit[0]    =
        f1_tage_cov[0] && (f1_w0_odd ? f1_pred.itt_hit[1] : f1_pred.itt_hit[0]);
    f1_push_meta.itt_hit[1]    =
        f1_tage_cov[1] && (f1_w0_odd ? f1_pred.itt_hit[0] : f1_pred.itt_hit[1]);
    f1_push_meta.itt_target[0] = f1_w0_odd ? f1_pred.itt_target[1] : f1_pred.itt_target[0];
    f1_push_meta.itt_target[1] = f1_w0_odd ? f1_pred.itt_target[0] : f1_pred.itt_target[1];
    f1_push_meta.itt_hist = f1_pred.itt_hist;
    f1_push_meta.f0_ghr_idx_fold = f1_req_q.f0_ghr_idx_fold;
    f1_push_meta.f0_ghr_tag_fold = f1_req_q.f0_ghr_tag_fold;
  end

  // Provider claim & replay handshakes (no stall replay in decoupled front end).
  assign o_fetch_live_claim = !any_redirect && f1_push_valid && !f0_self_loop;
  assign o_fetch_replay_consume = 1'b0;

  // ===========================================================================
  // F0/F1 Pipeline State Registers
  // ===========================================================================
  // Keep wide payload registers (f1_pred_hold_q, f1_req_q, span_btb_pending_q)
  // in separate always_ff blocks with shallow enables so tag-match and redirect
  // trees never drive hundreds of clock-enable pins.
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      f1_req_valid_q      <= 1'b0;
      span_btb_valid_q    <= 1'b0;
      f1_carry_hi_q       <= 1'b0;
      f1_pred_fresh_q     <= 1'b0;
      collapsed_armed_q   <= 1'b0;
      f1_resteer_nopred_q <= 1'b0;
    end else if (any_redirect) begin
      f1_req_valid_q      <= 1'b0;
      span_btb_valid_q    <= 1'b0;
      f1_carry_hi_q       <= 1'b0;
      f1_pred_fresh_q     <= 1'b0;
      collapsed_armed_q   <= 1'b0;
      f1_resteer_nopred_q <= 1'b0;
    end else if (f1_resteer_raw) begin
      f1_req_valid_q      <= 1'b0;
      span_btb_valid_q    <= f1_tag_resteer_raw && (f1_req_q.span_tail || f1_req_q.span_veto);
      f1_pred_fresh_q     <= 1'b0;
      collapsed_armed_q   <= 1'b0;
      f1_resteer_nopred_q <= f1_tag_resteer_raw;
      if (f1_false_btb_resteer_raw) begin
        f1_carry_hi_q <= f1_next_carry_hi;
      end
    end else if (f0_launch_raw) begin
      f1_req_valid_q      <= 1'b1;
      f1_pred_fresh_q     <= 1'b1;
      collapsed_armed_q   <= 1'b0;
      f1_resteer_nopred_q <= 1'b0;
      span_btb_valid_q    <= f0_btb_valid && btb_is_span;
      if (f1_accept_raw) begin
        f1_carry_hi_q <= f1_next_carry_hi;
      end
    end else if (f1_collapsed_accept_raw) begin
      f1_req_valid_q      <= 1'b0;
      f1_pred_fresh_q     <= 1'b0;
      collapsed_armed_q   <= 1'b0;
      f1_resteer_nopred_q <= 1'b0;
      f1_carry_hi_q       <= f1_next_carry_hi;
      span_btb_valid_q    <= f1_collapsed_btb_span_raw;
    end else begin
      if (f1_accept_raw) begin
        f1_req_valid_q  <= 1'b0;
        f1_pred_fresh_q <= 1'b0;
        f1_carry_hi_q   <= f1_next_carry_hi;
        if (f1_cancel_span_raw) span_btb_valid_q <= 1'b0;
      end else if (f1_req_valid_q && !i_instr_valid) begin
        if (f1_pred_fresh_q) begin
          f1_pred_fresh_q <= 1'b0;
        end
      end else if (!f1_req_valid_q && !i_instr_valid && fetch_pa_valid && !f0_stop_fetch) begin
        collapsed_armed_q <= 1'b1;
        f1_pred_fresh_q   <= 1'b1;
      end else if (!f1_req_valid_q && i_instr_valid && f1_pred_fresh_q) begin
        f1_pred_fresh_q <= 1'b0;
      end
    end
  end

  assign o_f1_owner_wait = f1_req_valid_q && !any_redirect;

  // Capture live synchronous predictor outputs whenever f1_pred_fresh_q is
  // asserted so the hold latch is always valid if the next cycle stalls on a
  // miss. Omit synchronous reset on data-only payload flops.
  always_ff @(posedge i_clk) begin
    if (f1_pred_fresh_q) begin
      f1_pred_hold_q <= f1_pred_live;
    end
  end

  // Load F1 request payload on F0 launch or collapsed-lead arming without
  // gating on tag-match, resteer, or redirect (every non-launch cycle where
  // i_instr_valid is high clears both f1_req_valid_q and collapsed_armed_q).
  (* max_fanout = 48 *) logic f1_req_data_we;
  assign f1_req_data_we = fetch_pa_valid && !f0_stop_fetch && (i_instr_valid || !f1_req_valid_q);

  // Reset only the small control qualifiers; omit reset on wide data fields.
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      f1_start_off_q              <= 1'b0;
      f1_req_q.span_veto          <= 1'b0;
      f1_req_q.span_tail          <= 1'b0;
      f1_req_q.btb_taken          <= 1'b0;
      f1_req_q.base_taken         <= 1'b0;
      f1_req_q.btb_is_span        <= 1'b0;
      f1_req_q.btb_is_call        <= 1'b0;
      f1_req_q.btb_is_return      <= 1'b0;
      f1_req_q.ras_ckpt_from_live <= 1'b0;
      f1_req_q.btb_veto           <= 1'b0;
    end else if (f1_req_data_we) begin
      f1_start_off_q <= pc[1];
      f1_req_q.span_veto <= f0_span_fault_veto;
      f1_req_q.btb_veto <= f0_span_fault_veto || (f0_short_window &&
          (btb_taken_pos[1] || (btb_taken_pos == 2'd1 && !btb_compressed)));
      f1_req_q.span_tail <= i_instr_valid && f0_span_btb_fire;
      f1_req_q.btb_taken <= f0_btb_valid;
      f1_req_q.base_taken <= f0_pred_en && btb_base_taken;
      f1_req_q.btb_is_span <= f0_btb_valid && btb_is_span;
      f1_req_q.btb_is_call <= btb_is_call;
      f1_req_q.btb_is_return <= btb_is_return;
      f1_req_q.ras_ckpt_from_live <= ras_restore_pure_pop_q;
    end
  end

  always_ff @(posedge i_clk) begin
    if (f1_req_data_we) begin
      f1_req_q.pc               <= pc;
      f1_req_q.short_win        <= f0_short_window;
      f1_req_q.even_dir_idx     <= pc_even_dir_idx;
      f1_req_q.btb_is_jump      <= btb_is_jump;
      f1_req_q.btb_strong       <= btb_strong;
      f1_req_q.btb_pos          <= btb_taken_pos;
      f1_req_q.btb_comp         <= btb_compressed;
      f1_req_q.btb_target       <= f0_btb_eff_target;
      f1_req_q.btb_even_dir_idx <= f0_btb_even_dir_idx;
      f1_req_q.btb_link         <= f0_btb_link;
      f1_req_q.btb_link_cached  <= f0_btb_link_cached;
      f1_req_q.dir_taken        <= dir_taken_f0;
      f1_req_q.ras_ckpt_tos     <= eff_ras_tos;
      f1_req_q.ras_ckpt_cnt     <= eff_ras_cnt;
      f1_req_q.ras_ckpt_top     <= eff_ras_top;
      f1_req_q.f0_ghr_idx_fold  <= f0_ghr_idx_fold;
      f1_req_q.f0_ghr_tag_fold  <= f0_ghr_tag_fold;
      f1_req_q.base_pos         <= btb_base_pos;
      f1_req_q.base_comp        <= btb_base_comp;
    end
  end

  // Load span_btb_pending_q whenever no spanning target is currently held
  // (and no in-flight span_tail/span_veto request might still tag-resteer and
  // re-arm span_btb_valid_q), or when a held spanning target is being
  // cancelled at F1. Spanning branches always reside at position 3 (word W+1
  // upper halfword, 32-bit), so the F0 arm reads word 1 directly from
  // u_fetch_btb_2w and {pc_word_p2, 2'b10} without waiting on BTB tag compare,
  // tier check, or f0_launch.
  (* max_fanout = 48 *) logic span_btb_pending_we;
  assign span_btb_pending_we =
      (!span_btb_valid_q &&
       !(f1_req_valid_q && (f1_req_q.span_tail || f1_req_q.span_veto) && !f1_accept_raw)) ||
      f1_cancel_span_raw;

  always_ff @(posedge i_clk) begin
    if (span_btb_pending_we) begin
      if (f1_collapsed_accept_raw) begin
        span_btb_pending_q.target         <= f1_req_q.btb_target;
        span_btb_pending_q.even_dir_idx   <= f1_req_q.btb_even_dir_idx;
        span_btb_pending_q.is_call        <= f1_req_q.btb_is_call;
        span_btb_pending_q.is_return      <= f1_req_q.btb_is_return;
        span_btb_pending_q.is_jump        <= f1_req_q.btb_is_jump;
        span_btb_pending_q.counter_strong <= f1_req_q.btb_strong;
        span_btb_pending_q.link           <= f1_req_q.btb_link;
        span_btb_pending_q.link_cached    <= f1_req_q.btb_link_cached;
      end else begin
        span_btb_pending_q.target         <= btb_w1_target;
        span_btb_pending_q.even_dir_idx   <= btb_w1_even_dir_idx;
        span_btb_pending_q.is_call        <= btb_w1_is_call;
        span_btb_pending_q.is_return      <= btb_w1_is_return;
        span_btb_pending_q.is_jump        <= btb_w1_is_jump;
        span_btb_pending_q.counter_strong <= btb_w1_strong;
        span_btb_pending_q.link           <= {pc_word_p2, 2'b10};
        span_btb_pending_q.link_cached    <= pc_p2_cached;
      end
    end
  end

  // ===========================================================================
  // Parcel Queue (16 halfwords + 8 window metadata entries, 0-cycle bypass)
  // ===========================================================================
  logic [2:0] q_pop_count;
  logic [4:0] q_avail;
  logic [3:0] q_avail_ge;
  logic [3:0] q_avail_ge_drain;
  logic [3:0][ParcelBits-1:0] q_view_raw;
  logic [3:0] q_view_last;
  (* keep = "true" *) logic [3:0][4:0] q_view_ctl;
  logic [3:0][4:0] q_head_ctl;
  (* max_fanout = 40, keep = "true" *) logic [4:0] q_drain_hot_np, q_drain_hot_p;
  typedef struct packed {
    logic [4:0] drain_hot;
    logic s1_valid;
    logic s2_valid;
  } delivery_t;
  delivery_t q_delivery_np, q_delivery_p;
  logic [1:0] q_ring_last;
  logic q_count_eq1;
  logic q_count_ge2;
  logic [MetaBits-1:0] q_meta0_raw;
  logic [MetaBits-1:0] q_meta1_raw;

  fetch_parcel_queue #(
      .PARCEL_WIDTH(ParcelBits),
      .META_WIDTH(MetaBits),
      .DEPTH(16),
      .META_DEPTH(8),
      .STOP_PARCEL_THRESH(8),
      .STOP_META_THRESH(7),
      .PREPARED_DRAIN(1'b1),
      .CTL_RAW_LOW(ParcelBits - 16),
      .CTL_FAULT(BackingTargetBits + 6),
      .CTL_ALLOWS_SLOT2(ParcelBits - 17),
      .CTL_SLOT2_START(ParcelBits - 18),
      .CTL_CONTROL(ParcelBits - 20)
  ) u_parcel_queue (
      .i_clk,
      .i_rst(i_pipeline_ctrl.reset),
      .i_flush(pqueue_flush),
      .i_push_valid(f1_push_valid),
      .i_push_count(f1_push_count),
      .i_push_parcels(f1_push_parcels),
      .i_push_shift(f1_start_off),
      .i_push_meta(f1_push_meta),
      .i_pop_count(q_pop_count),
      .i_push_count_notaken(f1_push_count_notaken),
      .i_push_count_taken(f1_push_count_taken),
      .i_push_taken(f1_push_taken),
      .i_drain_hot_np(q_drain_hot_np),
      .i_drain_hot_p(q_drain_hot_p),
      .o_view_ctl(q_view_ctl),
      .o_head_ctl(q_head_ctl),
      .o_avail(q_avail),
      .o_avail_ge(q_avail_ge),
      .o_count_ge(q_count_ge),
      .o_view_parcels(q_view_raw),
      .o_view_last(q_view_last),
      .o_ring_last(q_ring_last),
      .o_count_eq1(q_count_eq1),
      .o_count_ge2(q_count_ge2),
      .o_meta0(q_meta0_raw),
      .o_meta1(q_meta1_raw),
      .o_stop_fetch(q_stop_fetch)
  );

  // Drain availability uses registered occupancy and f1_push_valid,
  // without waiting for f1_push_count. A hit supplies the entire transfer.
  // At the head of a fresh push it blocks slot 2. A predicted transfer
  // behind older instructions can lead a pair only after it is queued,
  // when the following window starts at its target. A spanning transfer
  // cannot lead a taken pair because two metadata windows are already used.
  //
  // The push class ("supplies at least n halfwords") uses the registered
  // request and response certificate: a span tail supplies 1, a short window
  // 1 (from hw[1]) or 2, and a complete window 3 or 4. A certified prediction
  // uses the complete class. Each drain_more[k] is a register-only select
  // formed beside f1_push_valid, so the late push-valid gate stays the last
  // term, as before.
  logic f1_class_one;
  logic f1_class_two;
  logic [3:1] f1_drain_more;
  assign f1_class_one = f1_is_span_tail || (f1_short_win && f1_start_off);
  assign f1_class_two = !f1_is_span_tail && f1_short_win && !f1_start_off;
  assign f1_drain_more[1] = f1_class_one ? q_count_ge[0] : 1'b1;
  assign f1_drain_more[2] = f1_class_one ? q_count_ge[1] : (f1_class_two ? q_count_ge[0] : 1'b1);
  assign f1_drain_more[3] = f1_class_one ? q_count_ge[2] :
      (f1_class_two ? q_count_ge[1] : (q_count_ge[0] || !f1_start_off));
  assign q_avail_ge_drain[0] = q_count_ge[0] || f1_push_valid;
  assign q_avail_ge_drain[1] = q_count_ge[1] || (f1_push_valid && f1_drain_more[1]);
  assign q_avail_ge_drain[2] = q_count_ge[2] || (f1_push_valid && f1_drain_more[2]);
  assign q_avail_ge_drain[3] = q_count_ge[3] || (f1_push_valid && f1_drain_more[3]);

  parcel_t view0, view1, view2, view3;
  meta_t meta0;
  meta_t meta1;
  assign view0 = q_view_raw[0];
  assign view1 = q_view_raw[1];
  assign view2 = q_view_raw[2];
  assign view3 = q_view_raw[3];
  assign meta0 = q_meta0_raw;
  assign meta1 = q_meta1_raw;

  // ===========================================================================
  // Drain: Slot 1 & Slot 2 Alignment, Pairing, Expansion, and PD Targets
  // ===========================================================================
  function automatic logic [riscv_pkg::PdTargetSplit-1:0] native_branch_imm_low(
      input logic [31:0] instr);
    native_branch_imm_low = {instr[31], instr[7], instr[30:25], instr[11:8], 1'b0};
  endfunction

  function automatic logic [riscv_pkg::PdTargetSplit-1:0] compressed_branch_imm_low(
      input logic [15:0] parcel);
    compressed_branch_imm_low = {
      {(riscv_pkg::PdTargetSplit - 9) {parcel[12]}},
      parcel[12],
      parcel[6:5],
      parcel[2],
      parcel[11:10],
      parcel[4:3],
      1'b0
    };
  endfunction

  // The tagged lookup of an instruction that starts in one halfword of a
  // word, as PD's history stage saves it and training returns it. The upper
  // halfword has bit 0 of every table's tag inverted. That includes tables
  // that missed, because a misprediction allocates in one of those. Nothing
  // later changes the tags again.
  function automatic riscv_pkg::tage_lookup_t tage_start_lookup(input tage_word_t word,
                                                                input logic half);
    riscv_pkg::tage_lookup_t result;
    result.index = word.index;
    for (int t = 0; t < riscv_pkg::TageTables; t++)
      result.tag[t] = word.tag[t] ^ riscv_pkg::TageTagBits'(half);
    result.hit              = word.hit[half];
    result.taken            = word.taken[half];
    result.alt_tagged       = word.alt_tagged[half];
    result.alt_tagged_taken = word.alt_tagged_taken[half];
    tage_start_lookup       = result;
  endfunction

  // ---- Slot 1 ----
  parcel_t s1_p;
  meta_t   s1_m;
  assign s1_p = view0;
  assign s1_m = meta0;

  logic s1_comp;
  logic s1_fault_lo;
  logic s1_fault_hi;
  logic s1_fault;
  logic s1_fault_page;
  logic s1_need_2;
  logic s1_have_bytes;
  logic s1_valid_raw;
  logic s1_valid;

  assign s1_comp       = q_view_ctl[0][3];
  assign s1_fault_lo   = q_view_ctl[0][2];
  assign s1_fault_hi   = !s1_fault_lo && !s1_comp && q_view_ctl[1][2];
  assign s1_fault      = s1_fault_lo || s1_fault_hi;
  assign s1_fault_page = s1_fault_lo ? s1_p.fault_page : view1.fault_page;
  assign s1_need_2     = !s1_fault_lo && !s1_comp;
  assign s1_have_bytes = s1_need_2 ? q_avail_ge_drain[1] : q_avail_ge_drain[0];
  assign s1_valid_raw  = f1_push_valid ? q_delivery_p.s1_valid : q_delivery_np.s1_valid;
  assign s1_valid      = !pqueue_flush && s1_valid_raw;

  logic [XLEN-1:0] s1_pc;
  logic [31:0] s1_instr;
  assign s1_pc    = {s1_p.hw_in_win[1] ? s1_m.word1_pc : s1_m.word0_pc, s1_p.hw_in_win[0], 1'b0};
  assign s1_instr = {view1.parcel, s1_p.parcel};

  logic [2:0] s1_source_hot;
  logic [4:0] s1_bits24_20;
  logic [2:0] s1_rs1_rest;
  assign s1_source_hot = s1_comp ?
      {s1_p.rvc_bits24_20[1], s1_p.rvc_source_hot} : {s1_instr[21], s1_instr[17:16]};
  assign s1_bits24_20 = s1_comp ? s1_p.rvc_bits24_20 : s1_instr[24:20];
  assign s1_rs1_rest = s1_comp ? s1_p.rvc_rs1_rest : {s1_instr[19:18], s1_instr[15]};

  logic s1_btb_taken;
  logic [XLEN-1:0] s1_btb_target;
  assign s1_btb_taken  = s1_valid && s1_p.btb_taken && !s1_fault;
  assign s1_btb_target = {s1_m.btb_target_hi, 1'b0};

  // Tagged predictions of each window's two words, per halfword.
  logic [1:0][TageHalves-1:0] meta0_tage_pv;
  logic [1:0][TageHalves-1:0] meta1_tage_pv;
  for (genvar h = 0; h < TageHalves; h++) begin : gen_tage_pv
    assign meta0_tage_pv[0][h] = meta0.tage_cov[0] && (|meta0.tage_w0.hit[h]);
    assign meta0_tage_pv[1][h] = meta0.tage_cov[1] && (|meta0.tage_w1.hit[h]);
    assign meta1_tage_pv[0][h] = meta1.tage_cov[0] && (|meta1.tage_w0.hit[h]);
    assign meta1_tage_pv[1][h] = meta1.tage_cov[1] && (|meta1.tage_w1.hit[h]);
  end

  // An instruction uses the result of the halfword it starts in, also when
  // its second parcel lies in the next word.
  logic s1_tage_half;
  logic s1_tage_cov;
  logic s1_tage_pred_valid;
  riscv_pkg::tage_lookup_t s1_tage_lookup;
  riscv_pkg::itt_lookup_t s1_itt_lookup;
  logic s1_itt_hit;
  logic [IttTargetBits-1:0] s1_itt_target;
  assign s1_tage_half = TAGE_HALFWORD_KEY && s1_p.hw_in_win[0];
  assign s1_tage_cov = s1_p.hw_in_win[1] ? s1_m.tage_cov[1] : s1_m.tage_cov[0];
  assign s1_tage_pred_valid = s1_p.hw_in_win[1] ? meta0_tage_pv[1][s1_tage_half] :
      meta0_tage_pv[0][s1_tage_half];
  assign s1_tage_lookup = tage_start_lookup(
      s1_p.hw_in_win[1] ? s1_m.tage_w1 : s1_m.tage_w0, s1_tage_half
  );
  assign s1_itt_lookup = s1_p.hw_in_win[1] ? s1_m.itt_w1 : s1_m.itt_w0;
  assign s1_itt_hit     = s1_tage_cov && !s1_fault &&
      (s1_p.hw_in_win[1] ? s1_m.itt_hit[1] : s1_m.itt_hit[0]);
  assign s1_itt_target = s1_p.hw_in_win[1] ? s1_m.itt_target[1] : s1_m.itt_target[0];

  logic [riscv_pkg::PdTargetSplit:0] s1_native_sum;
  logic [riscv_pkg::PdTargetSplit:0] s1_comp_sum;
  assign s1_native_sum = (riscv_pkg::PdTargetSplit + 1)'(s1_pc[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(native_branch_imm_low(
      s1_instr
  ));
  assign s1_comp_sum = (riscv_pkg::PdTargetSplit + 1)'(s1_pc[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(compressed_branch_imm_low(
      s1_p.parcel
  ));

  // ---- Slot 2 (precompute +2 and +4 candidates in parallel, select by s1_comp) ----
  localparam int unsigned Slot2PcSplit = 24;
  logic [Slot2PcSplit-1:0] s2_pc_p2;
  logic [Slot2PcSplit-1:0] s2_pc_p4;
  logic [XLEN-1:0] s2_pc;
  assign s2_pc_p2 = s1_pc[Slot2PcSplit-1:0] + Slot2PcSplit'(riscv_pkg::PcIncrementCompressed);
  assign s2_pc_p4 = s1_pc[Slot2PcSplit-1:0] + Slot2PcSplit'(riscv_pkg::PcIncrement32bit);
  // Both steps can enter the next 16 MiB region only from its
  // predecessor's last word. Compute that region in parallel with the low
  // alternatives. A compressed instruction crosses from the last halfword.
  logic [XLEN-1:Slot2PcSplit] s2_pc_hi_next;
  logic s2_crosses;
  assign s2_pc_hi_next = s1_pc[XLEN-1:Slot2PcSplit] + 1'b1;
  assign s2_crosses = (&s1_pc[Slot2PcSplit-1:2]) && (!s1_comp || s1_pc[1]);
  assign s2_pc = {
    s2_crosses ? s2_pc_hi_next : s1_pc[XLEN-1:Slot2PcSplit],
    s1_comp ? s2_pc_p2 : s2_pc_p4
  };

  parcel_t s2_p;
  logic [15:0] s2_hi_parcel;
  logic s2_hi_fault;
  logic s2_uses_meta1;
  meta_t s2_m;

  assign s2_p = s1_comp ? view1 : view2;
  assign s2_hi_parcel = s1_comp ? view2.parcel : view3.parcel;
  assign s2_hi_fault = s1_comp ? view2.fault : view3.fault;
  // Use ring-only last flags and occupancy: when count_q == 0 both meta0 and
  // meta1 equal i_push_meta; when count_q == 1 view0 ends window 0 so slot 2
  // always belongs to meta1; when count_q >= 2 both view0 and view1 come from
  // the ring. This keeps F1's push count off PD's slot-2 metadata mux.
  assign s2_uses_meta1 = q_count_ge2 ?
      (s1_comp ? q_ring_last[0] : (q_ring_last[0] || q_ring_last[1])) : q_count_eq1;
  assign s2_m = s2_uses_meta1 ? meta1 : meta0;

  logic s2_comp;
  logic s2_fault;
  logic s2_have_bytes;
  logic s2_valid_raw;
  (* keep = "true" *) logic s2_valid;

  assign s2_comp = s1_comp ? q_view_ctl[1][3] : q_view_ctl[2][3];
  assign s2_fault = s1_comp ? (q_view_ctl[1][2] || (!q_view_ctl[1][3] && q_view_ctl[2][2])) :
      (q_view_ctl[2][2] || (!q_view_ctl[2][3] && q_view_ctl[3][2]));

  always_comb begin
    unique case ({
      s1_comp, s2_comp
    })
      2'b11:   s2_have_bytes = q_avail_ge_drain[1];
      2'b10:   s2_have_bytes = q_avail_ge_drain[2];
      2'b01:   s2_have_bytes = q_avail_ge_drain[2];
      default: s2_have_bytes = q_avail_ge_drain[3];
    endcase
  end

  // s2_have_bytes includes all of slot 1. A control can only be
  // followed by a non-control. PD annuls it on a direction reversal.
  // Keep pqueue_flush off the raw slot-2 qualifier so queue pop counts stay
  // decoupled from redirects.
  assign s2_valid_raw = f1_push_valid ? q_delivery_p.s2_valid : q_delivery_np.s2_valid;

  // Build +2 (view1) and +4 (view2) expanded instructions and target sums in parallel.
  logic [31:0] s2_rvc_exp_p2;
  logic [31:0] s2_rvc_exp_p4;
  logic [31:0] s2_nat_p2;
  logic [31:0] s2_nat_p4;
  logic [31:0] s2_instr_p2;
  logic [31:0] s2_instr_p4;
  logic [31:0] s2_instr;

  assign s2_rvc_exp_p2 = {
    view1.rvc_extra[21:15],
    view1.rvc_bits24_20,
    view1.rvc_rs1_rest[2:1],
    view1.rvc_source_hot,
    view1.rvc_rs1_rest[0],
    view1.rvc_extra[14:0]
  };
  assign s2_rvc_exp_p4 = {
    view2.rvc_extra[21:15],
    view2.rvc_bits24_20,
    view2.rvc_rs1_rest[2:1],
    view2.rvc_source_hot,
    view2.rvc_rs1_rest[0],
    view2.rvc_extra[14:0]
  };
  assign s2_nat_p2 = {view2.parcel, view1.parcel};
  assign s2_nat_p4 = {view3.parcel, view2.parcel};
  assign s2_instr_p2 = q_view_ctl[1][3] ? s2_rvc_exp_p2 : s2_nat_p2;
  assign s2_instr_p4 = q_view_ctl[2][3] ? s2_rvc_exp_p4 : s2_nat_p4;
  assign s2_instr = s1_comp ? s2_instr_p2 : s2_instr_p4;

  logic [2:0] s2_source_hot;
  logic [4:0] s2_bits24_20;
  logic [2:0] s2_rs1_rest;
  logic s2_decomp_illegal;
  logic s2_is_cond_branch;

  assign s2_source_hot = s2_comp ?
      {s2_p.rvc_bits24_20[1], s2_p.rvc_source_hot} : {s2_instr[21], s2_instr[17:16]};
  assign s2_bits24_20 = s2_comp ? s2_p.rvc_bits24_20 : s2_instr[24:20];
  assign s2_rs1_rest = s2_comp ? s2_p.rvc_rs1_rest : {s2_instr[19:18], s2_instr[15]};
  assign s2_decomp_illegal = s2_comp && s2_p.rvc_extra[22];
  assign s2_is_cond_branch = (s2_instr[6:0] == riscv_pkg::OPC_BRANCH) && (s2_instr[14:13] != 2'b01);

  logic [riscv_pkg::PdTargetSplit:0] s2_nat_sum_p2, s2_nat_sum_p4;
  logic [riscv_pkg::PdTargetSplit:0] s2_cmp_sum_p2, s2_cmp_sum_p4;
  assign s2_nat_sum_p2 = (riscv_pkg::PdTargetSplit + 1)'(s2_pc_p2[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(native_branch_imm_low(
      s2_instr_p2
  ));
  assign s2_nat_sum_p4 = (riscv_pkg::PdTargetSplit + 1)'(s2_pc_p4[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(native_branch_imm_low(
      s2_instr_p4
  ));
  assign s2_cmp_sum_p2 = (riscv_pkg::PdTargetSplit + 1)'(s2_pc_p2[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(compressed_branch_imm_low(
      view1.parcel
  ));
  assign s2_cmp_sum_p4 = (riscv_pkg::PdTargetSplit + 1)'(s2_pc_p4[riscv_pkg::PdTargetSplit-1:0]) +
      (riscv_pkg::PdTargetSplit + 1)'(compressed_branch_imm_low(
      view2.parcel
  ));

  // Precompute slot-2 TAGE valid and direction for +2 (view1) and +4 (view2)
  // in parallel with s1_comp so s1_comp selects at the final mux before PD.
  logic s2_uses_meta1_p2;
  logic s2_uses_meta1_p4;
  logic s2_tage_half_p2;
  logic s2_tage_half_p4;
  logic [1:0][TageHalves-1:0] s2_tage_pv_p2;
  logic [1:0][TageHalves-1:0] s2_tage_pv_p4;
  logic [1:0][TageHalves-1:0] s2_tage_tk_p2;
  logic [1:0][TageHalves-1:0] s2_tage_tk_p4;
  logic s2_tage_pv_sel_p2;
  logic s2_tage_pv_sel_p4;
  logic s2_tage_tk_sel_p2;
  logic s2_tage_tk_sel_p4;
  logic s2_fault_p2;
  logic s2_fault_p4;
  logic s2_tage_valid_p2;
  logic s2_tage_valid_p4;
  assign s2_uses_meta1_p2 = q_count_ge2 ? q_ring_last[0] : q_count_eq1;
  assign s2_uses_meta1_p4 = q_count_ge2 ? (q_ring_last[0] || q_ring_last[1]) : q_count_eq1;
  assign s2_tage_half_p2 = TAGE_HALFWORD_KEY && view1.hw_in_win[0];
  assign s2_tage_half_p4 = TAGE_HALFWORD_KEY && view2.hw_in_win[0];
  assign s2_tage_pv_p2 = s2_uses_meta1_p2 ? meta1_tage_pv : meta0_tage_pv;
  assign s2_tage_pv_p4 = s2_uses_meta1_p4 ? meta1_tage_pv : meta0_tage_pv;
  assign s2_tage_tk_p2 = s2_uses_meta1_p2 ?
      {meta1.tage_w1.taken, meta1.tage_w0.taken} : {meta0.tage_w1.taken, meta0.tage_w0.taken};
  assign s2_tage_tk_p4 = s2_uses_meta1_p4 ?
      {meta1.tage_w1.taken, meta1.tage_w0.taken} : {meta0.tage_w1.taken, meta0.tage_w0.taken};
  assign s2_tage_pv_sel_p2 = view1.hw_in_win[1] ? s2_tage_pv_p2[1][s2_tage_half_p2] :
      s2_tage_pv_p2[0][s2_tage_half_p2];
  assign s2_tage_pv_sel_p4 = view2.hw_in_win[1] ? s2_tage_pv_p4[1][s2_tage_half_p4] :
      s2_tage_pv_p4[0][s2_tage_half_p4];
  assign s2_tage_tk_sel_p2 = view1.hw_in_win[1] ? s2_tage_tk_p2[1][s2_tage_half_p2] :
      s2_tage_tk_p2[0][s2_tage_half_p2];
  assign s2_tage_tk_sel_p4 = view2.hw_in_win[1] ? s2_tage_tk_p4[1][s2_tage_half_p4] :
      s2_tage_tk_p4[0][s2_tage_half_p4];
  assign s2_fault_p2 = q_view_ctl[1][2] || (!q_view_ctl[1][3] && q_view_ctl[2][2]);
  assign s2_fault_p4 = q_view_ctl[2][2] || (!q_view_ctl[2][3] && q_view_ctl[3][2]);
  assign s2_tage_valid_p2 = s2_tage_pv_sel_p2 && !s2_fault_p2;
  assign s2_tage_valid_p4 = s2_tage_pv_sel_p4 && !s2_fault_p4;

  logic s2_tage_half;
  logic s2_tage_cov;
  riscv_pkg::tage_lookup_t s2_tage_lookup;
  riscv_pkg::itt_lookup_t s2_itt_lookup;
  logic s2_itt_hit;
  logic [IttTargetBits-1:0] s2_itt_target;

  assign s2_tage_half = s1_comp ? s2_tage_half_p2 : s2_tage_half_p4;
  assign s2_tage_cov = s2_p.hw_in_win[1] ? s2_m.tage_cov[1] : s2_m.tage_cov[0];
  assign s2_tage_lookup = tage_start_lookup(
      s2_p.hw_in_win[1] ? s2_m.tage_w1 : s2_m.tage_w0, s2_tage_half
  );
  assign s2_itt_lookup = s2_p.hw_in_win[1] ? s2_m.itt_w1 : s2_m.itt_w0;
  assign s2_itt_hit     = s2_tage_cov && !s2_fault &&
      (s2_p.hw_in_win[1] ? s2_m.itt_hit[1] : s2_m.itt_hit[0]);
  assign s2_itt_target = s2_p.hw_in_win[1] ? s2_m.itt_target[1] : s2_m.itt_target[0];

  logic s2_btb_taken;
  logic [XLEN-1:0] s2_btb_target;
  assign s2_btb_taken  = s2_valid && s2_p.btb_taken;
  assign s2_btb_target = {s2_m.btb_target_hi, 1'b0};

  // Independent drain masks use only the four narrow head controls. The
  // possible second starts (+2 and +4) are classified in parallel.
  // The push candidate shares the short-window availability classes above:
  // a short reply contributes one or two halfwords, while a certified
  // complete prediction contributes three or four.
  logic [3:0] q_have_p;
  assign q_have_p[0]   = 1'b1;
  assign q_have_p[3:1] = q_count_ge[3:1] | f1_drain_more;

  // Compute all legal lengths independently of the jump and target-move
  // checks. Include each required halfword even for non-prefix availability.
  typedef struct packed {
    logic one, two, cc, cn_nc, nn, pair_c, pair_n;
  } lengths_t;
  function automatic lengths_t delivery_lengths(input logic [3:0][4:0] ctl,
                                                 input logic [3:0] have);
    lengths_t result;
    logic need_two, first_two, first_three, cn, nc;
    need_two = !ctl[0][2] && !ctl[0][3];
    first_two = have[0] && have[1] && !ctl[0][2] && !ctl[1][2];
    first_three = first_two && have[2] && !ctl[2][2];
    result.one = !need_two && have[0];
    result.two = need_two && have[1];
    result.cc = first_two && ctl[0][3] && ctl[1][3];
    cn = first_three && ctl[0][3] && !ctl[1][3];
    nc = first_three && !ctl[0][3] && ctl[2][3];
    result.nn = first_three && !ctl[0][3] && !ctl[2][3] && have[3] && !ctl[3][2];
    result.cn_nc = cn || nc;
    result.pair_c = result.cc || cn;
    result.pair_n = nc || result.nn;
    delivery_lengths = result;
  endfunction

  // The first length selects the only possible second start. Either
  // class can follow a non-control. Only a non-control can follow a control.
  function automatic logic second_start(input logic [3:0][4:0] ctl);
    logic start_p2, start_p4;
    start_p2 = ctl[1][4] ? !ctl[0][4] : ctl[1][0];
    start_p4 = ctl[2][4] ? !ctl[0][4] : ctl[2][0];
    second_start = ctl[0][3] ? start_p2 : start_p4;
  endfunction

  function automatic delivery_t prepare_delivery(input lengths_t lengths, input logic allows,
                                                 input logic second, input logic enable,
                                                 input logic trap_hold);
    delivery_t result;
    logic pair_ok;
    pair_ok = allows && second;
    result.s1_valid = !trap_hold && (lengths.one || lengths.two);
    result.s2_valid = !trap_hold && pair_ok && (lengths.pair_c || lengths.pair_n);
    result.drain_hot[0] = !enable || !result.s1_valid;
    result.drain_hot[1] = enable && lengths.one && !(pair_ok && lengths.pair_c);
    result.drain_hot[2] = enable && ((pair_ok && lengths.cc) ||
        (lengths.two && !(pair_ok && lengths.pair_n)));
    result.drain_hot[3] = enable && pair_ok && lengths.cn_nc;
    result.drain_hot[4] = enable && pair_ok && lengths.nn;
    prepare_delivery = result;
  endfunction
  (* keep = "true" *) lengths_t lengths_np, lengths_p;
  (* keep = "true" *) logic second_np, second_p, drain_enable;
  assign drain_enable = !i_pipeline_ctrl.stall && !i_fetch_trap_hold;
  assign lengths_np = delivery_lengths(q_head_ctl, q_count_ge);
  assign lengths_p = delivery_lengths(q_view_ctl, q_have_p);
  assign second_np = second_start(q_head_ctl);
  assign second_p = second_start(q_view_ctl);
  assign q_delivery_np = prepare_delivery(
      lengths_np, q_head_ctl[0][1], second_np, drain_enable, i_fetch_trap_hold
  );
  assign q_delivery_p = prepare_delivery(
      lengths_p, q_view_ctl[0][1], second_p, drain_enable, i_fetch_trap_hold
  );
  // Decide availability and annulment in parallel with transfer
  // recognition. Only the two pairing permissions remain per case.
  (* keep = "true" *) logic offer_np, offer_p;
  assign offer_np = !pqueue_flush && !i_fetch_trap_hold && !f1_push_valid &&
      (lengths_np.pair_c || lengths_np.pair_n);
  assign offer_p = !pqueue_flush && !i_fetch_trap_hold && f1_push_valid &&
      (lengths_p.pair_c || lengths_p.pair_n);
  function automatic logic permit_pair(input logic queued, input logic arriving);
    permit_pair = (queued && q_head_ctl[0][1] && second_np) ||
        (arriving && q_view_ctl[0][1] && second_p);
  endfunction
  assign s2_valid = permit_pair(offer_np, offer_p);
  assign q_drain_hot_np = q_delivery_np.drain_hot;
  assign q_drain_hot_p = q_delivery_p.drain_hot;
  // The binary observation is used by assertions, never by production updates.
  always_comb begin
    q_pop_count = '0;
    for (int p = 0; p <= 4; p++)
    q_pop_count |= 3'(p) & {3{f1_push_valid ? q_drain_hot_p[p] : q_drain_hot_np[p]}};
  end

  // ===========================================================================
  // Outputs to PD Stage & Predictor Metadata
  // ===========================================================================
  always_comb begin
    o_from_if_to_pd.program_counter = s1_pc;
    o_from_if_to_pd.raw_parcel = s1_p.parcel;
    o_from_if_to_pd.sel_nop = !s1_valid;
    o_from_if_to_pd.sel_compressed = s1_comp;
    o_from_if_to_pd.effective_instr = s1_instr;
    o_from_if_to_pd.source_hot_predecoded = s1_source_hot;
    o_from_if_to_pd.bits24_20_predecoded = s1_bits24_20;
    o_from_if_to_pd.rs1_rest_predecoded = s1_rs1_rest;
    o_from_if_to_pd.rvc_extra_predecoded = s1_p.rvc_extra;
    o_from_if_to_pd.btb_predicted_taken = s1_btb_taken;
    o_from_if_to_pd.btb_predicted_target = s1_btb_target;
    o_from_if_to_pd.ras_checkpoint_tos = s1_m.ras_ckpt_tos;
    o_from_if_to_pd.ras_checkpoint_valid_count = s1_m.ras_ckpt_cnt;
    o_from_if_to_pd.ras_checkpoint_top = s1_m.ras_ckpt_top;
    o_from_if_to_pd.bp_dir_taken = s1_p.bp_dir_taken;
    o_from_if_to_pd.bp_dir_idx = s1_pc[riscv_pkg::BpDirIdxBits:1];
    o_from_if_to_pd.tage_valid = s1_tage_pred_valid && !s1_fault;
    o_from_if_to_pd.tage_taken = s1_tage_lookup.taken;
    o_from_if_to_pd.fetch_fault = s1_fault;
    o_from_if_to_pd.fetch_fault_page = s1_fault_page;
    o_from_if_to_pd.fetch_fault_hi = s1_fault_hi;
    o_from_if_to_pd.decomp_illegal = 1'b0;
    o_from_if_to_pd.is_cond_branch = 1'b0;
    o_from_if_to_pd.pd_target_native_low = s1_native_sum[riscv_pkg::PdTargetSplit-1:0];
    o_from_if_to_pd.pd_target_native_high_select = {
      s1_instr[31], s1_native_sum[riscv_pkg::PdTargetSplit]
    };
    o_from_if_to_pd.pd_target_compressed_low = s1_comp_sum[riscv_pkg::PdTargetSplit-1:0];
    o_from_if_to_pd.pd_target_compressed_high_select = {
      s1_p.parcel[12], s1_comp_sum[riscv_pkg::PdTargetSplit]
    };
  end

  always_comb begin
    // This is always the sequential input to PD's target arithmetic.
    // PD selects the architectural PC from slot 1 on a taken pair.
    o_from_if_to_pd_2.program_counter = s2_pc;
    o_from_if_to_pd_2.raw_parcel = s2_p.parcel;
    o_from_if_to_pd_2.sel_nop = !s2_valid;
    o_from_if_to_pd_2.sel_compressed = s2_comp;
    o_from_if_to_pd_2.effective_instr = s2_instr;
    o_from_if_to_pd_2.source_hot_predecoded = s2_source_hot;
    o_from_if_to_pd_2.bits24_20_predecoded = s2_bits24_20;
    o_from_if_to_pd_2.rs1_rest_predecoded = s2_rs1_rest;
    o_from_if_to_pd_2.rvc_extra_predecoded = '0;
    o_from_if_to_pd_2.btb_predicted_taken = s2_btb_taken;
    o_from_if_to_pd_2.btb_predicted_target = s2_btb_target;
    // A paired return pops before the target window launches. Restore
    // that window's post-pop stack if the target itself traps at ROB head.
    o_from_if_to_pd_2.ras_checkpoint_tos = s2_m.ras_ckpt_tos;
    o_from_if_to_pd_2.ras_checkpoint_valid_count = s2_m.ras_ckpt_cnt;
    o_from_if_to_pd_2.ras_checkpoint_top = s2_m.ras_ckpt_top;
    o_from_if_to_pd_2.bp_dir_taken =
        SLOT2_BIMODAL && (s1_comp ? view1.bp_dir_taken : view2.bp_dir_taken);
    o_from_if_to_pd_2.bp_dir_idx = s2_pc[riscv_pkg::BpDirIdxBits:1];
    o_from_if_to_pd_2.tage_valid = s1_comp ? s2_tage_valid_p2 : s2_tage_valid_p4;
    o_from_if_to_pd_2.tage_taken = s1_comp ? s2_tage_tk_sel_p2 : s2_tage_tk_sel_p4;
    o_from_if_to_pd_2.fetch_fault = 1'b0;
    o_from_if_to_pd_2.fetch_fault_page = 1'b0;
    o_from_if_to_pd_2.fetch_fault_hi = 1'b0;
    o_from_if_to_pd_2.decomp_illegal = s2_decomp_illegal;
    o_from_if_to_pd_2.is_cond_branch = s2_is_cond_branch;
    o_from_if_to_pd_2.pd_target_native_low             = s1_comp ?
        s2_nat_sum_p2[riscv_pkg::PdTargetSplit-1:0] : s2_nat_sum_p4[riscv_pkg::PdTargetSplit-1:0];
    o_from_if_to_pd_2.pd_target_native_high_select     = s1_comp ?
        {s2_instr_p2[31], s2_nat_sum_p2[riscv_pkg::PdTargetSplit]} :
        {s2_instr_p4[31], s2_nat_sum_p4[riscv_pkg::PdTargetSplit]};
    o_from_if_to_pd_2.pd_target_compressed_low         = s1_comp ?
        s2_cmp_sum_p2[riscv_pkg::PdTargetSplit-1:0] : s2_cmp_sum_p4[riscv_pkg::PdTargetSplit-1:0];
    o_from_if_to_pd_2.pd_target_compressed_high_select = s1_comp ?
        {view1.parcel[12], s2_cmp_sum_p2[riscv_pkg::PdTargetSplit]} :
        {view2.parcel[12], s2_cmp_sum_p4[riscv_pkg::PdTargetSplit]};
  end

  // PC-only base direction for TAGE usefulness accounting so F0 GHR
  // overrides agreeing with TAGE do not mask TAGE's usefulness against the
  // PC-only predictor.
  logic s2_bp_dir_raw;
  assign s2_bp_dir_raw = s1_comp ? view1.bp_dir_taken : view2.bp_dir_taken;
  assign o_tage_base_taken[0] = (s1_valid && !s1_fault && s1_p.base_taken) || s1_p.bp_dir_taken;
  assign o_tage_base_taken[1] = (s2_valid && s2_p.base_taken) ||
      (SLOT2_BIMODAL && s2_bp_dir_raw);

  // Capture PD's accepted bundle RAS checkpoint for restoring on a PD redirect,
  // plus each slot's F0 GHR lookup fold and PD/TAGE direction signals for
  // PD-stage training of the tagged F0 direction override table. Only consumed
  // after an unstalled valid packet reaches PD; omit reset on data flops.
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) pd_ghr_accept_q <= 1'b0;
    else pd_ghr_accept_q <= i_pd_accept;
    if (!i_pipeline_ctrl.stall) begin
      pd_ras_ckpt_tos_q    <= s1_m.ras_ckpt_tos;
      pd_ras_ckpt_cnt_q    <= s1_m.ras_ckpt_cnt;
      pd_ras_ckpt_top_q    <= s1_m.ras_ckpt_top;
      pd_s1_pc_lo_q        <= s1_pc[F0TrainPcBits:1];
      pd_s2_pc_lo_q        <= s2_pc[F0TrainPcBits:1];
      pd_s1_ghr_idx_q      <= s1_m.f0_ghr_idx_fold;
      pd_s1_ghr_tag_q      <= s1_m.f0_ghr_tag_fold;
      pd_s2_ghr_idx_q      <= s2_m.f0_ghr_idx_fold;
      pd_s2_ghr_tag_q      <= s2_m.f0_ghr_tag_fold;
      pd_s1_tage_valid_q   <= o_from_if_to_pd.tage_valid;
      pd_s1_tage_taken_q   <= o_from_if_to_pd.tage_taken;
      pd_s1_bp_dir_taken_q <= o_from_if_to_pd.bp_dir_taken;
      pd_s2_tage_valid_q   <= o_from_if_to_pd_2.tage_valid;
      pd_s2_tage_taken_q   <= o_from_if_to_pd_2.tage_taken;
      pd_s2_bp_dir_taken_q <= s2_bp_dir_raw;
    end
  end

  assign f0_ghr_cond_redir_s0 = i_pd_redirect && !i_pd_redirect_slot2 &&
      i_pd_q_cond_branch[0] && pd_s1_tage_valid_q;
  assign f0_ghr_cond_redir_s1 = i_pd_redirect && i_pd_redirect_slot2 &&
      i_pd_q_cond_branch[1] && pd_s2_tage_valid_q;
  assign f0_ghr_slot1_live = i_pd_q_cond_branch[1] && !(i_pd_redirect && !i_pd_redirect_slot2);
  assign f0_ghr_train_slot = f0_ghr_cond_redir_s1 || !i_pd_q_cond_branch[0];
  assign f0_ghr_train_valid = pd_ghr_accept_q && !frontend_flush && !i_debug_mode &&
      !i_disable_branch_prediction && !btb_invalidate_active &&
      (i_pd_q_cond_branch[0] || f0_ghr_slot1_live);
  assign f0_ghr_train_pc = f0_ghr_train_slot ? pd_s2_pc_lo_q : pd_s1_pc_lo_q;
  assign f0_ghr_train_idx_fold = f0_ghr_train_slot ? pd_s2_ghr_idx_q : pd_s1_ghr_idx_q;
  assign f0_ghr_train_tag_fold = f0_ghr_train_slot ? pd_s2_ghr_tag_q : pd_s1_ghr_tag_q;
  assign f0_ghr_train_taken = f0_ghr_train_slot ?
      (pd_s2_tage_valid_q ? pd_s2_tage_taken_q : pd_s2_bp_dir_taken_q) :
      (pd_s1_tage_valid_q ? pd_s1_tage_taken_q : pd_s1_bp_dir_taken_q);
  assign f0_ghr_train_alloc = f0_ghr_cond_redir_s0 || f0_ghr_cond_redir_s1;

  // Backing BTB outputs (keep slot-2 by-size contract for PD target muxing;
  // gate slot-2 hit on staying within slot 1's physical-address region by
  // checking whether s1_pc + (2 or 4) carries out of bit PhysAddrBits-1,
  // avoiding a 64-bit carry chain and upper-bit compare behind s2_pc).
  logic s2_same_region;
  assign s2_same_region = !((&s1_pc[riscv_pkg::PhysAddrBits-1:2]) && (s1_pc[1] || !s1_comp));

  assign o_backing_hit[0] = s1_valid && !s1_fault && s1_p.backing_hit;
  assign o_backing_compressed[0] = s1_p.backing_compressed;
  assign o_backing_return[0] = s1_p.backing_return;
  assign o_backing_target[0] = s1_p.backing_target;
  assign o_backing_slot2_return_by_size[0] = view2.backing_return;
  assign o_backing_slot2_return_by_size[1] = view1.backing_return;
  assign o_backing_slot2_target_by_size[0] = view2.backing_target;
  assign o_backing_slot2_target_by_size[1] = view1.backing_target;
  // Qualify both arrival cases before applying the pairing permissions.
  // This keeps the backing hit independent of the shared slot-valid signal.
  (* keep = "true" *) logic s2_backing_match, backing_np, backing_p;
  assign s2_backing_match = s2_same_region && s2_p.backing_hit;
  assign backing_np = s2_backing_match && offer_np;
  assign backing_p = s2_backing_match && offer_p;
  assign o_backing_hit[1] = permit_pair(backing_np, backing_p);
  assign o_backing_compressed[1] = s2_p.backing_compressed;
  assign o_backing_return[1] = s1_comp ? view1.backing_return : view2.backing_return;
  assign o_backing_target[1] = s1_comp ? view1.backing_target : view2.backing_target;

  // TAGE and ITTAGE outputs
  assign o_tage_slot_valid[0] = s1_tage_cov;
  assign o_tage_slot_valid[1] = s2_tage_cov;
  assign o_tage_slot_lookup = s1_tage_lookup;
  assign o_tage_slot_lookup_2 = s2_tage_lookup;
  // The control instruction owns the lookup history across window boundaries.
  // Bubbles are ignored by PD, keeping pqueue_flush off the history bus.
  assign o_tage_lookup_hist = (s2_valid_raw && !q_view_ctl[0][4]) ? s2_m.itt_hist : s1_m.itt_hist;
  assign o_itt_slot_lookup = s1_itt_lookup;
  assign o_itt_slot_lookup_2 = s2_itt_lookup;
  assign o_itt_hit[0] = s1_itt_hit;
  assign o_itt_hit[1] = s2_itt_hit;
  assign o_itt_target[0] = s1_itt_target;
  assign o_itt_target[1] = s2_itt_target;

  // Frontend validity tracker control taps
  assign o_slot1_has_control_flow = s1_valid && s1_p.is_control;
  assign o_slot1_is_indirect = s1_p.is_indirect;

  // ===========================================================================
  // Width-Funnel Profiling Events (registered)
  // ===========================================================================
  logic width_deliver1;
  logic width_deliver2;
  logic width_slot2_killed;
  logic kill_s1_native_ctrl;
  logic kill_s1_native_serialize;
  logic kill_s1_comp_ctrl;
  logic kill_class;
  logic kill_window_limit;
  logic kill_transient;

  assign width_deliver1 = !i_pipeline_ctrl.stall && s1_valid;
  assign width_deliver2 = width_deliver1 && s2_valid;
  assign width_slot2_killed = width_deliver1 && !s2_valid;

  assign kill_s1_native_ctrl = !s1_fault && !s1_comp && s1_p.is_control;
  assign kill_s1_native_serialize = !s1_fault && !s1_comp && !s1_p.is_control &&
      !s1_p.allows_slot2_after;
  assign kill_s1_comp_ctrl = !s1_fault && s1_comp && s1_p.is_control;
  assign kill_class = !s1_fault && !s1_p.is_control && q_view_ctl[0][1] &&
      s2_have_bytes && !s2_fault && !(s2_p.slot2_start_nonctrl || s2_p.is_control);
  assign kill_window_limit = !s1_fault && !s1_p.is_control && q_view_ctl[0][1] && !s2_have_bytes;
  assign kill_transient = s1_fault ||
      (!s1_p.is_control && q_view_ctl[0][1] && s2_have_bytes && s2_fault);

  riscv_pkg::if_width_events_t width_events_q;
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      width_events_q <= '0;
    end else begin
      width_events_q.deliver1                 <= width_deliver1;
      width_events_q.deliver2                 <= width_deliver2;
      width_events_q.kill_s1_native_ctrl      <= width_slot2_killed && kill_s1_native_ctrl;
      width_events_q.kill_s1_native_serialize <= width_slot2_killed && kill_s1_native_serialize;
      width_events_q.kill_slot1_ctrl          <= width_slot2_killed && kill_s1_comp_ctrl;
      width_events_q.kill_class               <= width_slot2_killed && kill_class;
      width_events_q.kill_window_limit        <= width_slot2_killed && kill_window_limit;
      width_events_q.kill_transient           <= width_slot2_killed && kill_transient;
      width_events_q.slot2_pred_taken         <= width_deliver2 && s2_btb_taken;
    end
  end
  assign o_width_events = width_events_q;

  // Unused provider-replica inputs kept for interface stability.
  wire _unused_if = &{
    1'b0,
    i_instr_low_by_parity,
    f1_short_win,
    i_instr_high,
    i_instr_window_high,
    i_instr_pc_metadata,
    i_instr_pc_metadata_by_provider_parity,
    i_pc_pairability_by_provider_parity,
    i_slot2_start_valid_lo_by_provider_parity,
    i_instr_bank_sel_r,
    i_served_last_word_low,
    i_served_prev_word_low,
    i_served_prev_word_valid_low,
    i_served_last_word_high,
    i_served_prev_word_high,
    i_served_prev_word_valid_high,
    i_served_high,
    i_pd_redirect_taken,
    next_pc,
    pc_update_en,
    ras_nonempty,
    q_avail,
    q_avail_ge,
    q_view_last
  };

`ifdef FROST_DEBUG_FETCH_ILA
  // Fetch debug probes (optional debug probe tap): mark_debug copies for the debug
  // core; nothing here feeds the design.
  (* mark_debug = "true" *) logic [15:0] dbg_ila_if_pc;
  (* mark_debug = "true" *) logic dbg_ila_if_instr_valid;
  (* mark_debug = "true" *) logic dbg_ila_if_f0_launch;
  (* mark_debug = "true" *) logic dbg_ila_if_f1_accept;
  (* mark_debug = "true" *) logic dbg_ila_if_stop_fetch;
  (* mark_debug = "true" *) logic dbg_ila_if_flush;
  (* mark_debug = "true" *) logic dbg_ila_if_stall;
  (* mark_debug = "true" *) logic dbg_ila_if_pd_redirect;
  (* mark_debug = "true" *) logic dbg_ila_if_instr_fault0;
  (* mark_debug = "true" *) logic dbg_ila_if_instr_fault1;
  (* mark_debug = "true" *) logic [15:0] dbg_ila_if_pd_pc;
  (* mark_debug = "true" *) logic [31:0] dbg_ila_if_pd_instr;
  (* mark_debug = "true" *) logic dbg_ila_if_pd_sel_nop;
  (* mark_debug = "true" *) logic dbg_ila_if_pd_fetch_fault;
  (* mark_debug = "true" *) logic dbg_ila_if_pd_fetch_fault_hi;
  (* mark_debug = "true" *) logic [15:0] dbg_ila_if_pd2_pc;
  (* mark_debug = "true" *) logic dbg_ila_if_pd2_sel_nop;
  (* mark_debug = "true" *) logic dbg_ila_if_pd2_fetch_fault;

  assign dbg_ila_if_pc                = o_pc[15:0];
  assign dbg_ila_if_instr_valid       = i_instr_valid;
  assign dbg_ila_if_f0_launch         = f0_launch;
  assign dbg_ila_if_f1_accept         = f1_accept;
  assign dbg_ila_if_stop_fetch        = q_stop_fetch;
  assign dbg_ila_if_flush             = i_pipeline_ctrl.flush;
  assign dbg_ila_if_stall             = i_pipeline_ctrl.stall;
  assign dbg_ila_if_pd_redirect       = i_pd_redirect;
  assign dbg_ila_if_instr_fault0      = i_instr_fault0;
  assign dbg_ila_if_instr_fault1      = i_instr_fault1;
  assign dbg_ila_if_pd_pc             = o_from_if_to_pd.program_counter[15:0];
  assign dbg_ila_if_pd_instr          = o_from_if_to_pd.effective_instr;
  assign dbg_ila_if_pd_sel_nop        = o_from_if_to_pd.sel_nop;
  assign dbg_ila_if_pd_fetch_fault    = o_from_if_to_pd.fetch_fault;
  assign dbg_ila_if_pd_fetch_fault_hi = o_from_if_to_pd.fetch_fault_hi;
  assign dbg_ila_if_pd2_pc            = o_from_if_to_pd_2.program_counter[15:0];
  assign dbg_ila_if_pd2_sel_nop       = o_from_if_to_pd_2.sel_nop;
  assign dbg_ila_if_pd2_fetch_fault   = o_from_if_to_pd_2.fetch_fault;
`endif

`ifndef SYNTHESIS
  logic sim_reset_seen_q = 1'b0;
  parcel_t check_parcel;
  meta_t check_meta;

  // Simulation-only shadow trackers for independent IF-stage contract checks:
  // 1) first emitted PC after any redirect matches the redirect target;
  // 2) forwarded eff_ras_* on non-pure-pop restores equals u_ras next cycle;
  // 3) independent queue occupancy / headroom shadow against u_parcel_queue.
  logic sim_redir_has_target;
  logic [XLEN-1:0] sim_redir_target;
  logic sim_redir_expect_valid_q;
  logic [XLEN-1:0] sim_redir_expect_pc_q;

  logic [3:0] sim_f0_ras_srcs;
  logic sim_prev_ras_fwd_q;
  logic sim_prev_eff_ras_nonempty_q;
  logic [RasPtrBits-1:0] sim_prev_eff_ras_tos_q;
  logic [RasPtrBits:0] sim_prev_eff_ras_cnt_q;
  logic [XLEN-1:0] sim_prev_eff_ras_top_q;
  logic sim_prev_eff_ras_top_cached_q;

  logic [4:0] sim_q_cnt_q;
  logic [3:0] sim_m_cnt_q;
  logic [5:0] sim_q_avail;
  logic [4:0] sim_m_avail;
  logic [2:0] sim_m_pop;
  logic [XLEN-3:0] sim_served_word;
  logic [XLEN-1:0] sim_prev_pc_q;
  logic sim_prev_pred_capture_q;
  logic sim_pred_capture_comb;
  logic sim_pred_retain_comb;

  assign sim_pred_capture_comb = !any_redirect && !f1_resteer_raw && !(|npc_sel[5:1]) &&
      ((i_instr_valid && fetch_pa_valid && !f0_stop_fetch && !f1_collapsed_accept_raw) ||
       (!f1_req_valid_q && !i_instr_valid && fetch_pa_valid && !f0_stop_fetch));
  assign sim_pred_retain_comb = sim_prev_pred_capture_q && !any_redirect && !f1_resteer_raw &&
      !(|npc_sel[5:1]) && !pc_update_en && !f1_req_valid_q && collapsed_armed_q &&
      !i_instr_valid && (!fetch_pa_valid || f0_stop_fetch) && (pc == f1_req_q.pc);

  always_comb begin
    sim_redir_has_target = 1'b0;
    sim_redir_target     = '0;
    if (i_trap_ctrl.trap_taken || i_trap_ctrl.mret_taken) begin
      sim_redir_has_target = 1'b1;
      sim_redir_target     = {i_trap_ctrl.trap_target[XLEN-1:1], 1'b0};
    end else if (i_fence_i_flush) begin
      sim_redir_has_target = 1'b1;
      sim_redir_target     = {i_fence_i_target[XLEN-1:1], 1'b0};
    end else if (i_from_ex_comb.branch_taken) begin
      sim_redir_has_target = 1'b1;
      sim_redir_target     = {i_from_ex_comb.branch_target_address[XLEN-1:1], 1'b0};
    end else if (i_pd_redirect && !i_pipeline_ctrl.stall) begin
      sim_redir_has_target = 1'b1;
      sim_redir_target     = {i_pd_redirect_target[XLEN-1:1], 1'b0};
    end

    sim_f0_ras_srcs = {
      f0_launch && f0_btb_steer_now && (btb_is_call || btb_is_return),
      f0_launch && f0_span_btb_fire && (span_btb_pending_q.is_call || span_btb_pending_q.is_return),
      f1_collapsed_btb_steer && (f1_req_q.btb_is_call || f1_req_q.btb_is_return),
      f1_collapsed_span_fire && (span_btb_pending_q.is_call || span_btb_pending_q.is_return)
    };

    sim_served_word = i_served_high ? i_served_word_high : i_served_word_low;
    sim_q_avail = {1'b0, sim_q_cnt_q} + (f1_push_valid ? {3'b0, f1_push_count} : 6'd0);
    sim_m_avail = {1'b0, sim_m_cnt_q} + (f1_push_valid ? 5'd1 : 5'd0);
    sim_m_pop = 3'd0;
    for (int k = 0; k < 4; k++) begin
      if ((3'(k) < q_pop_count) && q_view_last[k]) begin
        sim_m_pop = sim_m_pop + 3'd1;
      end
    end
  end

  initial begin
    parcel_t control_probe;
    logic [5:0] projected;
    if ($bits(check_parcel) != ParcelBits)
      $fatal(
          1, "if_stage: ParcelBits (%0d) != $bits(parcel_t) (%0d)", ParcelBits, $bits(check_parcel)
      );
    if ($bits(check_meta) != MetaBits)
      $fatal(1, "if_stage: MetaBits (%0d) != $bits(meta_t) (%0d)", MetaBits, $bits(check_meta));
    // Walking zeros exercise both raw compression bits as well as each
    // named control field, detecting a future parcel-layout change.
    for (int bit_idx = 0; bit_idx < ParcelBits; bit_idx++) begin
      control_probe = parcel_t'(~(ParcelBits'(1) << bit_idx));
      projected = u_parcel_queue.project_ctl({1'b0, control_probe});
      p_control_projection_layout :
      assert (projected[5:1] == {control_probe.is_control, control_probe.parcel[1:0] != 2'b11,
          control_probe.fault, control_probe.allows_slot2_after, control_probe.slot2_start_nonctrl})
      else $fatal(1, "if_stage: queue control offsets disagree with parcel_t");
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      sim_reset_seen_q              <= 1'b1;
      sim_redir_expect_valid_q      <= 1'b0;
      sim_redir_expect_pc_q         <= '0;
      sim_prev_ras_fwd_q            <= 1'b0;
      sim_prev_eff_ras_nonempty_q   <= 1'b0;
      sim_prev_eff_ras_tos_q        <= '0;
      sim_prev_eff_ras_cnt_q        <= '0;
      sim_prev_eff_ras_top_q        <= '0;
      sim_prev_eff_ras_top_cached_q <= 1'b0;
      sim_q_cnt_q                   <= '0;
      sim_m_cnt_q                   <= '0;
      sim_prev_pc_q                 <= '0;
      sim_prev_pred_capture_q       <= 1'b0;
    end else if (sim_reset_seen_q) begin
      if (!$isunknown({o_from_if_to_pd.sel_nop, o_from_if_to_pd_2.sel_nop})) begin
        p_if_slot1_nop_implies_slot2_nop :
        assert (!o_from_if_to_pd.sel_nop || o_from_if_to_pd_2.sel_nop);
      end
      if (!$isunknown({o_from_if_to_pd.fetch_fault, o_from_if_to_pd.btb_predicted_taken})) begin
        p_if_fault_clears_slot1_taken :
        assert (!o_from_if_to_pd.fetch_fault || !o_from_if_to_pd.btb_predicted_taken);
      end
      if (!$isunknown({o_from_if_to_pd_2.fetch_fault, o_from_if_to_pd_2.btb_predicted_taken})) begin
        p_if_fault_clears_slot2_taken :
        assert (!o_from_if_to_pd_2.fetch_fault || !o_from_if_to_pd_2.btb_predicted_taken);
      end
      if (!o_from_if_to_pd.sel_nop && !$isunknown(
              {o_from_if_to_pd.program_counter, o_from_if_to_pd.sel_compressed,
               o_from_if_to_pd_2.program_counter}
          )) begin
        p_if_slot2_pc_step_exact :
        assert (o_from_if_to_pd_2.program_counter ==
                (o_from_if_to_pd.program_counter +
                 (o_from_if_to_pd.sel_compressed ? riscv_pkg::PcIncrementCompressed :
                                                   riscv_pkg::PcIncrement32bit)));
      end
      if (!$isunknown(
              {
                o_from_if_to_pd.sel_compressed,
                o_backing_return[1],
                o_backing_target[1],
                o_backing_slot2_return_by_size,
                o_backing_slot2_target_by_size
              }
          )) begin
        p_if_backing_slot2_by_size_exact :
        assert ({o_backing_return[1], o_backing_target[1]} ==
                {o_backing_slot2_return_by_size[o_from_if_to_pd.sel_compressed],
                 o_backing_slot2_target_by_size[o_from_if_to_pd.sel_compressed]});
      end
      if (!o_from_if_to_pd_2.sel_nop && !o_from_if_to_pd.fetch_fault && !$isunknown(
              {o_from_if_to_pd.sel_compressed, o_from_if_to_pd.raw_parcel,
               o_from_if_to_pd.effective_instr[6:0]}
          )) begin
        p_if_slot1_size_matches_raw_parcel :
        assert (o_from_if_to_pd.sel_compressed == (o_from_if_to_pd.raw_parcel[1:0] != 2'b11));
        p_if_single_control :
        assert (!s1_p.is_control ||
                ((riscv_pkg::imem_cond_branch(s1_p.parcel) ||
                  (s1_btb_taken &&
                   (s1_p.parcel[11:0] == 12'h06f ||
                    {s1_p.parcel[15:13], s1_p.parcel[1:0]} == 5'b10101 ||
                    s1_p.parcel == 16'h8082 || s1_instr == 32'h00008067))) &&
                 !s2_p.is_control && o_tage_lookup_hist == s1_m.itt_hist));
      end
      if (!o_from_if_to_pd_2.sel_nop && !$isunknown(
              {o_from_if_to_pd_2.sel_compressed, o_from_if_to_pd_2.raw_parcel[1:0]}
          )) begin
        if (s1_btb_taken) begin
          p_if_target_owner :
          assert (q_count_ge[0] && !s2_p.is_control && !s2_fault && s2_p.slot2_start_nonctrl);
          p_if_target_metadata :
          assert (s2_have_bytes && s2_uses_meta1 && !s2_p.hw_in_win[1]);
          p_if_target_pc :
          assert (s1_btb_target == {s2_m.word0_pc, s2_p.hw_in_win[0], 1'b0});
          p_if_target_boundary :
          assert ((s1_comp && q_ring_last[0]) || (!s1_comp && !q_ring_last[0] && q_ring_last[1]));
        end
        p_if_slot2_size_matches_raw_parcel :
        assert (o_from_if_to_pd_2.sel_compressed == (o_from_if_to_pd_2.raw_parcel[1:0] != 2'b11));
      end
      if (!$isunknown(
              {
                o_backing_hit[1],
                o_from_if_to_pd.program_counter[XLEN-1:riscv_pkg::PhysAddrBits],
                o_from_if_to_pd_2.program_counter[XLEN-1:riscv_pkg::PhysAddrBits]
              }
          )) begin
        p_if_slot2_backing_hit_same_region :
        assert (!o_backing_hit[1] ||
                (o_from_if_to_pd_2.program_counter[XLEN-1:riscv_pkg::PhysAddrBits] ==
                 o_from_if_to_pd.program_counter[XLEN-1:riscv_pkg::PhysAddrBits]));
      end
      if (!$isunknown({ras_top_cached_q, ras_below_cached_q, ras_cached_q, ras_cached_tos_q})) begin
        p_if_ras_top_below_cached_exact :
        assert ((ras_top_cached_q == ras_cached_q[ras_cached_tos_q]) &&
                (ras_below_cached_q == ras_cached_q[ras_sh_below_tos]));
      end
      if (f1_req_valid_q && !$isunknown(
              {f1_req_q.pc, f1_req_q.even_dir_idx, f1_resteer_target, f1_resteer_even_dir_idx}
          )) begin
        p_if_f1_resteer_even_dir_exact :
        assert ((f1_req_q.even_dir_idx == (f1_req_q.pc[riscv_pkg::BpDirIdxBits:3] +
                                           (riscv_pkg::BpDirIdxBits - 2)'(f1_req_q.pc[2]))) &&
                (f1_resteer_even_dir_idx ==
                 (f1_resteer_target[riscv_pkg::BpDirIdxBits:3] +
                  (riscv_pkg::BpDirIdxBits - 2)'(f1_resteer_target[2]))));
      end
      // f1_resteer_page_cross reads pc[3] in place of the short-window bit.
      if (f1_req_valid_q && !$isunknown(
              {f1_req_q.pc, f1_req_q.short_win, f1_resteer_target, f1_resteer_page_cross}
          )) begin
        p_if_f1_short_win_at_line_end :
        assert (!f1_req_q.short_win || (&f1_req_q.pc[$clog2(FETCH_LINE_BYTES)-1:2]));
        p_if_f1_resteer_page_cross_exact :
        assert (f1_resteer_page_cross == (&f1_resteer_target[11:2]));
      end
      if (f1_pred_fresh_q && !$isunknown(
              {f1_req_q.pc, sim_prev_pc_q, sim_prev_pred_capture_q}
          )) begin
        p_if_backing_win_pc_matches : assert (f1_req_q.pc == sim_prev_pc_q);
        p_if_pred_capture_matches_fresh : assert (sim_prev_pred_capture_q);
      end
      if (ras_nonempty && !$isunknown({ras_top, ras_top_is_cached})) begin
        p_if_ras_cached_shadow_exact :
        assert (ras_top_is_cached == riscv_pkg::pma_cached_ok(ras_top));
      end
      if (eff_ras_nonempty && !ras_restore_pure_pop_q && !$isunknown(
              {eff_ras_top, eff_ras_top_cached}
          )) begin
        p_if_eff_ras_cached_exact :
        assert (eff_ras_top_cached == riscv_pkg::pma_cached_ok(eff_ras_top));
      end
      if (!$isunknown({eff_ras_nonempty, ras_restore_q, ras_sh_cnt_next, ras_nonempty})) begin
        p_if_eff_ras_nonempty_exact :
        assert (eff_ras_nonempty == (ras_restore_q ? (ras_sh_cnt_next != '0) : ras_nonempty));
      end
      if (!pqueue_flush && !$isunknown({s1_have_bytes, s1_need_2, q_avail_ge})) begin
        p_if_drain_avail_s1_exact :
        assert (s1_have_bytes == (s1_need_2 ? q_avail_ge[1] : q_avail_ge[0]));
      end
      if (!pqueue_flush && !i_fetch_trap_hold && !s1_fault && q_view_ctl[0][1] &&
          !s2_fault && (s2_p.slot2_start_nonctrl || s2_p.is_control) &&
          !$isunknown(
              {s2_have_bytes, s1_comp, s2_comp, q_avail_ge}
          )) begin
        p_if_drain_avail_s2_exact :
        assert (s2_have_bytes ==
                (s1_comp ? (s2_comp ? q_avail_ge[1] : q_avail_ge[2]) :
                           (s2_comp ? q_avail_ge[2] : q_avail_ge[3])));
      end

      // 1) First emitted PC after a redirect equals the redirect target.
      if (!any_redirect && sim_redir_expect_valid_q && !o_from_if_to_pd.sel_nop && !$isunknown(
              {o_from_if_to_pd.program_counter, sim_redir_expect_pc_q}
          )) begin
        p_if_first_pc_after_redirect_matches_target :
        assert (o_from_if_to_pd.program_counter == sim_redir_expect_pc_q);
      end

      // 2) An accepted window's served-word tag matches independently of the
      //    chunked/grouped comparator tree.
      if (!pqueue_flush && f1_push_valid && !$isunknown(
              {i_instr_valid, i_instr_f1_bypass, i_served_high, i_instr_pc_metadata_served_high,
               sim_served_word,
               f1_req_q.pc, f1_push_meta.word0_pc, f1_req_valid_q, collapsed_armed_q,
               f0_stop_fetch}
          )) begin
        p_if_accepted_window_tag_matches :
        assert ((f1_req_valid_q ? instr_valid_f1 : i_instr_valid) &&
                (i_served_high == i_instr_pc_metadata_served_high) &&
                (sim_served_word == f1_req_q.pc[XLEN-1:2]) &&
                (f1_push_meta.word0_pc == sim_served_word) &&
                (f1_req_valid_q || (collapsed_armed_q && !f0_stop_fetch)));
        p_if_complete_boundary_word1_certified :
        assert (!(&f1_req_q.pc[$clog2(
            FETCH_LINE_BYTES
        )-1:2]) || f1_short_win || i_instr_word1_ready || i_instr_fault0);
      end

      // 3) A bare-mode fetch outside executable PMA carries a fetch fault at
      //    both F0 (IMMU) and the emitted slot-1 packet.
      if (!i_fetch_translation_active && fetch_pa_valid && !$isunknown(
              {pc, pc_word_p1, fetch_fault0_live, o_fetch_fault1}
          )) begin
        p_if_bare_f0_pma_bad_faults : assert (riscv_pkg::pma_fetch_ok(pc) || fetch_fault0_live);
        p_if_bare_f0_word1_pma_bad_faults :
        assert (riscv_pkg::pma_fetch_ok({pc_word_p1, 2'b00}) || o_fetch_fault1);
      end
`ifndef FROST_RVFI_DII
      // TestRIG builds (hw/sim/frost_rvfi_dii.sv) drop instruction access
      // faults on purpose when injecting DII instructions, so skip the
      // emitted-packet check there while keeping the F0 IMMU check above.
      if (!i_fetch_translation_active && !o_from_if_to_pd.sel_nop && !$isunknown(
              {o_from_if_to_pd.program_counter, o_from_if_to_pd.sel_compressed,
               o_from_if_to_pd.fetch_fault}
          )) begin
        p_if_bare_fetch_fault_matches_pma :
        assert ((riscv_pkg::pma_fetch_ok(
            o_from_if_to_pd.program_counter
        ) && (o_from_if_to_pd.sel_compressed || riscv_pkg::pma_fetch_ok(
            o_from_if_to_pd.program_counter + XLEN'(2)
        ))) || o_from_if_to_pd.fetch_fault);
      end
`endif

      // 4) At most one speculative RAS op per window, never on a fault/stall/
      //    redirect, and never colliding with a registered restore at u_ras.
      if (!$isunknown(
              {
                sim_f0_ras_srcs,
                f0_ras_push,
                f0_ras_pop,
                f0_launch,
                f1_collapsed_accept,
                f0_stop_fetch,
                fetch_fault0_live,
                any_redirect,
                i_from_ex_comb.ras_misprediction,
                f1_ras_restore_comb,
                ras_restore_q,
                f0_ras_push_q,
                f0_ras_pop_q,
                pd_ras_restore,
                i_pipeline_ctrl.stall,
                frontend_flush
              }
          )) begin
        p_if_ras_one_op_per_window :
        assert ($onehot0(
            sim_f0_ras_srcs
        ) && (!(f0_ras_push || f0_ras_pop) ||
              ((f0_launch || f1_collapsed_accept) && !f0_stop_fetch && !fetch_fault0_live &&
               !any_redirect && !i_from_ex_comb.ras_misprediction && !f1_ras_restore_comb)));
        p_if_ras_no_restore_collision :
        assert (!(ras_restore_q && (f0_ras_push_q || f0_ras_pop_q)));
        p_if_pd_ras_restore_unstalled :
        assert (!pd_ras_restore || (!i_pipeline_ctrl.stall && !frontend_flush &&
                                    !i_from_ex_comb.ras_misprediction));
      end

      // 5) Forwarded eff_ras_* on a non-pure-pop restore matches u_ras one
      //    cycle later (both u_ras stored state and live outputs when idle).
      if (sim_prev_ras_fwd_q && !$isunknown(
              {u_ras.tos, u_ras.valid_count, sim_prev_eff_ras_tos_q, sim_prev_eff_ras_cnt_q,
               sim_prev_eff_ras_nonempty_q, f0_ras_push_q, f0_ras_pop_q, ras_nonempty, ras_tos,
               ras_valid_count}
          )) begin
        p_if_eff_ras_matches_u_ras_next_cycle :
        assert ((u_ras.tos == sim_prev_eff_ras_tos_q) &&
                (u_ras.valid_count == sim_prev_eff_ras_cnt_q) &&
                ((u_ras.valid_count != '0) == sim_prev_eff_ras_nonempty_q) &&
                (!sim_prev_eff_ras_nonempty_q ||
                 (!$isunknown(
            {u_ras.stored_top, sim_prev_eff_ras_top_q}
        ) && (u_ras.stored_top == sim_prev_eff_ras_top_q))) &&
            ((f0_ras_push_q || f0_ras_pop_q) ||
             ((ras_nonempty == sim_prev_eff_ras_nonempty_q) &&
              (ras_tos == sim_prev_eff_ras_tos_q) && (ras_valid_count == sim_prev_eff_ras_cnt_q) &&
              (!sim_prev_eff_ras_nonempty_q || (!$isunknown(
            {ras_top, ras_top_is_cached, sim_prev_eff_ras_top_q, sim_prev_eff_ras_top_cached_q}
        ) && (ras_top == sim_prev_eff_ras_top_q) &&
            (ras_top_is_cached == sim_prev_eff_ras_top_cached_q))))));
      end

      // 6) if_stage-level parcel-queue headroom check (no parcel/meta
      //    overflow, pop <= avail, F0 launch respects headroom).
      if (!pqueue_flush && !$isunknown(
              {sim_q_cnt_q, sim_m_cnt_q, f1_push_valid, f1_push_count, q_pop_count, q_avail,
               sim_m_pop, f0_launch}
          )) begin
        p_if_queue_no_parcel_overflow : assert (sim_q_avail <= 6'd16);
        p_if_queue_pop_le_avail : assert ({3'b0, q_pop_count} <= sim_q_avail);
        p_if_queue_no_meta_overflow : assert (sim_m_avail <= 5'd8);
        p_if_queue_avail_matches_shadow : assert ({1'b0, q_avail} == sim_q_avail);
        p_if_f0_launch_has_headroom :
        assert (!f0_launch || ((sim_q_cnt_q <= 5'd7) && (sim_m_cnt_q <= 4'd6)));
      end

      // Advance simulation-only shadow trackers.
      if (any_redirect) begin
        sim_redir_expect_valid_q <= sim_redir_has_target;
        sim_redir_expect_pc_q    <= sim_redir_target;
      end else if (sim_redir_expect_valid_q && !o_from_if_to_pd.sel_nop &&
                   !i_pipeline_ctrl.stall) begin
        sim_redir_expect_valid_q <= 1'b0;
      end

      sim_prev_ras_fwd_q            <= ras_restore_q && !ras_restore_pure_pop_q;
      sim_prev_eff_ras_nonempty_q   <= eff_ras_nonempty;
      sim_prev_eff_ras_tos_q        <= eff_ras_tos;
      sim_prev_eff_ras_cnt_q        <= eff_ras_cnt;
      sim_prev_eff_ras_top_q        <= eff_ras_top;
      sim_prev_eff_ras_top_cached_q <= eff_ras_top_cached;

      if (pqueue_flush) begin
        sim_q_cnt_q <= '0;
        sim_m_cnt_q <= '0;
      end else begin
        sim_q_cnt_q <= 5'(sim_q_avail - {3'b0, q_pop_count});
        sim_m_cnt_q <= 4'(sim_m_avail - {2'b0, sim_m_pop});
      end
      sim_prev_pc_q           <= pc;
      sim_prev_pred_capture_q <= sim_pred_capture_comb || sim_pred_retain_comb;
    end
  end
`endif

`ifdef IF_SLOT2_PRECOMPUTE_FORMAL
  // Formal model (formal/if_slot2_precompute.sby): proves that IF's precomputed
  // slot-2 TAGE/ITTAGE lookup selection, bimodal bit, conditional-branch flag,
  // target candidates, PC step, bubble/fault pairing, and per-size backing
  // outputs match direct references across empty-bypass and queued packets. With
  // TAGE_HALFWORD_KEY set it checks slot 1's tagged lookup too.
  logic f_slot2_past_valid = 1'b0;

  // Reference for the tagged lookup saved with an instruction, table by
  // table, hit or not. An instruction in the upper halfword has its own tag
  // and its own matches when TAGE_HALFWORD_KEY is set.
  function automatic riscv_pkg::tage_lookup_t f_start_lookup(input tage_word_t word,
                                                             input logic upper);
    riscv_pkg::tage_lookup_t result;
    for (int t = 0; t < riscv_pkg::TageTables; t++) begin
      result.index[t]  = word.index[t];
      result.tag[t]    = word.tag[t];
      result.tag[t][0] = (TAGE_HALFWORD_KEY && upper) ? !word.tag[t][0] : word.tag[t][0];
      result.hit[t]    = (TAGE_HALFWORD_KEY && upper) ? word.hit[TageHalves-1][t] : word.hit[0][t];
    end
    {result.taken, result.alt_tagged, result.alt_tagged_taken} = (TAGE_HALFWORD_KEY && upper) ?
        {word.taken[TageHalves-1], word.alt_tagged[TageHalves-1],
         word.alt_tagged_taken[TageHalves-1]} :
        {word.taken[0], word.alt_tagged[0], word.alt_tagged_taken[0]};
    f_start_lookup = result;
  endfunction

  always_ff @(posedge i_clk) begin
    f_slot2_past_valid <= 1'b1;
    if (!f_slot2_past_valid) assume (i_pipeline_ctrl.reset);
  end

  // Check the actual drain function for every set of head controls and
  // available length, independently of how a queue state was reached.
  // Count parcels in program order as a reference for the four parallel cases.
  (* anyseq *) logic [3:0][4:0] f_drain_ctl;
  (* anyseq *) logic [2:0] f_drain_count;
  (* anyseq *) logic f_drain_stall, f_drain_hold;
  always_comb begin : check_delivery
    delivery_t delivery;
    logic [3:0] have;
    logic [4:0] first, second;
    logic [2:0] len1, len2, consumed;
    logic fault1, fault2, valid1, valid2;
    for (int k = 0; k < 4; k++) have[k] = f_drain_count > 3'(k);
    delivery = prepare_delivery(
        delivery_lengths(f_drain_ctl, have), f_drain_ctl[0][1], second_start(f_drain_ctl),
        !f_drain_stall && !f_drain_hold, f_drain_hold
    );
    first = f_drain_ctl[0];
    second = first[3] ? f_drain_ctl[1] : f_drain_ctl[2];
    len1 = (first[3] || first[2]) ? 3'd1 : 3'd2;
    len2 = second[3] ? 3'd1 : 3'd2;
    fault1 = first[2] || (!first[3] && f_drain_ctl[1][2]);
    fault2 = second[2] || (!second[3] && (first[3] ? f_drain_ctl[2][2] : f_drain_ctl[3][2]));
    valid1 = !f_drain_hold && f_drain_count >= len1;
    valid2 = valid1 && !fault1 && first[1] && f_drain_count >= len1 + len2 &&
        !fault2 && (second[0] || second[4]) && !(first[4] && second[4]);
    consumed = (f_drain_stall || !valid1) ? 3'd0 : len1 + (valid2 ? len2 : 3'd0);
    f_if_first_available : assert (delivery.s1_valid == valid1);
    f_if_pair_available : assert (delivery.s2_valid == valid2);
    f_if_drain_size : assert (delivery.drain_hot == (5'b00001 << consumed));
  end

  always_comb begin
    if (f_slot2_past_valid && !i_pipeline_ctrl.reset) begin
      f_if_slot1_itt_hit_exact :
      assert (o_itt_hit[0] == (o_tage_slot_valid[0] && !o_from_if_to_pd.fetch_fault &&
                               (s1_p.hw_in_win[1] ? s1_m.itt_hit[1] : s1_m.itt_hit[0])));
      f_if_slot2_itt_hit_exact :
      assert (o_itt_hit[1] == (o_tage_slot_valid[1] && !s2_fault &&
                               (s2_p.hw_in_win[1] ? s2_m.itt_hit[1] : s2_m.itt_hit[0])));
      f_if_slot1_itt_payload_exact :
      assert ({o_itt_target[0], o_itt_slot_lookup} == (s1_p.hw_in_win[1] ?
          {s1_m.itt_target[1], s1_m.itt_w1} : {s1_m.itt_target[0], s1_m.itt_w0}));
      f_if_slot2_itt_payload_exact :
      assert ({o_itt_target[1], o_itt_slot_lookup_2} == (s2_p.hw_in_win[1] ?
          {s2_m.itt_target[1], s2_m.itt_w1} : {s2_m.itt_target[0], s2_m.itt_w0}));
      if (!o_from_if_to_pd_2.sel_nop) begin
        f_if_single_control : assert (!(s1_p.is_control && s2_p.is_control));
        f_if_history_owner :
        assert (o_tage_lookup_hist == (s1_p.is_control ? s1_m.itt_hist : s2_m.itt_hist));
      end
      f_if_slot2_tage_cov_exact :
      assert (o_tage_slot_valid[1] == (s2_p.hw_in_win[1] ? s2_m.tage_cov[1] : s2_m.tage_cov[0]));
      f_if_slot2_tage_lookup_exact :
      assert (o_tage_slot_lookup_2 == f_start_lookup(
          s2_p.hw_in_win[1] ? s2_m.tage_w1 : s2_m.tage_w0, s2_p.hw_in_win[0]
      ));
      f_if_slot2_tage_valid_exact :
      assert (o_from_if_to_pd_2.tage_valid ==
              (o_tage_slot_valid[1] && (|o_tage_slot_lookup_2.hit) && !s2_fault));
      f_if_slot2_tage_taken_exact :
      assert (o_from_if_to_pd_2.tage_taken == o_tage_slot_lookup_2.taken);
      f_if_slot2_bimodal_exact :
      assert (o_from_if_to_pd_2.bp_dir_taken == (SLOT2_BIMODAL && s2_p.bp_dir_taken));
      f_if_slot2_is_cond_branch_exact :
      assert (o_from_if_to_pd_2.is_cond_branch ==
              ((o_from_if_to_pd_2.effective_instr[6:0] == riscv_pkg::OPC_BRANCH) &&
               (o_from_if_to_pd_2.effective_instr[14:13] != 2'b01)));
      if (!o_from_if_to_pd_2.sel_compressed) begin
        f_if_slot2_pd_target_native_exact :
        assert ({o_from_if_to_pd_2.pd_target_native_high_select[1],
                 o_from_if_to_pd_2.pd_target_native_high_select[0],
                 o_from_if_to_pd_2.pd_target_native_low} ==
                {o_from_if_to_pd_2.effective_instr[31],
                 (riscv_pkg::PdTargetSplit + 1)'(
                     o_from_if_to_pd_2.program_counter[riscv_pkg::PdTargetSplit-1:0] +
                     native_branch_imm_low(
            o_from_if_to_pd_2.effective_instr
        ))});
      end
      f_if_slot2_pd_target_compressed_exact :
      assert ({o_from_if_to_pd_2.pd_target_compressed_high_select[1],
               o_from_if_to_pd_2.pd_target_compressed_high_select[0],
               o_from_if_to_pd_2.pd_target_compressed_low} ==
              {o_from_if_to_pd_2.raw_parcel[12],
               (riscv_pkg::PdTargetSplit + 1)'(
                   o_from_if_to_pd_2.program_counter[riscv_pkg::PdTargetSplit-1:0] +
                   compressed_branch_imm_low(
          o_from_if_to_pd_2.raw_parcel
      ))});
      f_if_slot2_pc_step_exact :
      assert (o_from_if_to_pd_2.program_counter ==
              (o_from_if_to_pd.program_counter +
               (o_from_if_to_pd.sel_compressed ? riscv_pkg::PcIncrementCompressed :
                                                 riscv_pkg::PcIncrement32bit)));
      f_if_slot1_nop_implies_slot2_nop :
      assert (!o_from_if_to_pd.sel_nop || o_from_if_to_pd_2.sel_nop);
      f_if_slot1_fault_implies_slot2_fault_or_nop :
      assert (o_from_if_to_pd_2.sel_nop || !o_from_if_to_pd.fetch_fault ||
              o_from_if_to_pd_2.fetch_fault);
    end
  end

  if (TAGE_HALFWORD_KEY) begin : gen_f_halfword_key
    always_comb begin
      if (f_slot2_past_valid && !i_pipeline_ctrl.reset) begin
        f_if_slot1_tage_cov_exact :
        assert (o_tage_slot_valid[0] == (s1_p.hw_in_win[1] ? s1_m.tage_cov[1] : s1_m.tage_cov[0]));
        f_if_slot1_tage_lookup_exact :
        assert (o_tage_slot_lookup == f_start_lookup(
            s1_p.hw_in_win[1] ? s1_m.tage_w1 : s1_m.tage_w0, o_from_if_to_pd.program_counter[1]
        ));
        f_if_slot1_tage_valid_exact :
        assert (o_from_if_to_pd.tage_valid ==
                (o_tage_slot_valid[0] && (|o_tage_slot_lookup.hit) && !s1_fault));
        f_if_slot1_tage_taken_exact :
        assert (o_from_if_to_pd.tage_taken == o_tage_slot_lookup.taken);
      end
    end

    // Reach two compressed instructions of one word whose tagged directions
    // differ, with slot 2 a branch (a packet holds at most one control
    // instruction), a second slot in either halfword after a 4-byte slot 1, an
    // upper start that misses while its word's lower half hits, a two-window
    // pair, and an uncovered start whose tables match.
    always_ff @(posedge i_clk) begin
      if (f_slot2_past_valid && !i_pipeline_ctrl.reset && !o_from_if_to_pd.sel_nop) begin
        cover (!o_tage_slot_valid[0] && (|o_tage_slot_lookup.hit) && !o_from_if_to_pd.tage_valid);
      end
      if (f_slot2_past_valid && !i_pipeline_ctrl.reset && !o_from_if_to_pd_2.sel_nop) begin
        cover (s1_comp && s2_comp && !s1_p.hw_in_win[0] && s2_p.hw_in_win[0] &&
               o_from_if_to_pd_2.is_cond_branch && o_from_if_to_pd.tage_valid &&
               o_from_if_to_pd_2.tage_valid &&
               o_from_if_to_pd.tage_taken != o_from_if_to_pd_2.tage_taken);
        cover (!s1_comp && !s2_comp && s2_p.hw_in_win[0] && o_from_if_to_pd_2.tage_valid);
        cover (!s1_comp && s2_comp && !s2_p.hw_in_win[0] && o_from_if_to_pd_2.tage_valid);
        cover (s2_p.hw_in_win[0] && o_tage_slot_valid[1] && !o_from_if_to_pd_2.tage_valid &&
               (s2_p.hw_in_win[1] ? (|s2_m.tage_w1.hit[0]) : (|s2_m.tage_w0.hit[0])));
        cover (s2_uses_meta1 && s2_p.hw_in_win[0] && o_from_if_to_pd_2.tage_valid);
      end
    end
  end

  // Unconditional check of slot-2 per-size backing selection (no reset qualifier).
  always_comb begin
    f_if_backing_slot2_by_size_exact :
    assert ({o_backing_return[1], o_backing_target[1]} ==
            {o_backing_slot2_return_by_size[o_from_if_to_pd.sel_compressed],
             o_backing_slot2_target_by_size[o_from_if_to_pd.sel_compressed]});
  end

  always_ff @(posedge i_clk) begin
    if (f_slot2_past_valid && !i_pipeline_ctrl.reset) begin
      cover (!o_from_if_to_pd_2.sel_nop && o_itt_hit[1]);
      cover (!o_from_if_to_pd_2.sel_nop && o_from_if_to_pd.sel_compressed &&
             o_from_if_to_pd_2.sel_compressed && o_from_if_to_pd_2.is_cond_branch &&
             o_from_if_to_pd_2.tage_valid && o_from_if_to_pd_2.tage_taken);
      cover (!o_from_if_to_pd_2.sel_nop && o_from_if_to_pd.sel_compressed &&
             !o_from_if_to_pd_2.sel_compressed && o_from_if_to_pd_2.is_cond_branch &&
             o_from_if_to_pd_2.tage_valid && !o_from_if_to_pd_2.tage_taken);
      cover (!o_from_if_to_pd_2.sel_nop && !o_from_if_to_pd.sel_compressed &&
             !o_from_if_to_pd_2.sel_compressed && o_from_if_to_pd_2.is_cond_branch &&
             o_from_if_to_pd_2.tage_valid);
      cover (!o_from_if_to_pd_2.sel_nop && s2_uses_meta1);
      cover (!o_from_if_to_pd_2.sel_nop && s2_uses_meta1 && s1_p.is_control &&
             riscv_pkg::imem_cond_branch(
          s1_p.parcel
      ) && s1_m.itt_hist != s2_m.itt_hist);
      cover (!o_from_if_to_pd_2.sel_nop && i_pipeline_ctrl.stall);
    end
  end

  if (SLOT2_BIMODAL) begin : g_slot2_bimodal
    always_ff @(posedge i_clk) begin
      if (f_slot2_past_valid && !i_pipeline_ctrl.reset) begin
        c_if_slot2_bimodal_taken :
        cover (!o_from_if_to_pd_2.sel_nop && o_from_if_to_pd.sel_compressed &&
               o_from_if_to_pd_2.is_cond_branch && o_from_if_to_pd_2.bp_dir_taken);
      end
    end
  end
`endif

`ifdef IF_TAGE_START_PROOF
  // Formal model (formal/if_prediction_walk_past.sby): the predictor stub gives
  // one word a fixed lookup and every other word a free one. Whatever the
  // windows, waits, stalls and redirects in between, a covered instruction that
  // starts in that word carries the word's indices, the tags of its own
  // halfword in every table, hit or not, and that halfword's matches.
  logic f_ts_past_valid = 1'b0;
  logic f_ts_captured = 1'b0;
  logic [riscv_pkg::TageLookupHiBit:2] f_ts_word;
  riscv_pkg::tage_lookup_t f_ts_lower, f_ts_upper;
  tage_word_t f_ts_stored;
  assign f_ts_word = u_tage_predictor.f_traced_word;
  assign f_ts_lower = u_tage_predictor.f_traced;
  always_comb begin
    f_ts_upper = f_ts_lower;
    for (int t = 0; t < riscv_pkg::TageTables; t++) f_ts_upper.tag[t][0] = !f_ts_lower.tag[t][0];
    {f_ts_upper.hit, f_ts_upper.taken, f_ts_upper.alt_tagged, f_ts_upper.alt_tagged_taken} =
        u_tage_predictor.f_traced_upper;
  end
  assign f_ts_stored = tage_word_result(u_tage_predictor.f_traced, u_tage_predictor.f_traced_upper);

  // Every stored copy of that lookup is right: in the held predictor result,
  // and in each of the parcel queue's eight window records. The queue's own
  // proof shows that it delivers only records that were pushed.
  logic f_ts_hold_ok;
  logic [1:0][3:0] f_ts_record_ok;
  assign f_ts_hold_ok =
      (f1_pred_hold_q.tage_word_next ==
       (riscv_pkg::TageLookupHiBit - 1)'(f1_pred_hold_q.tage_word + 1'b1)) &&
      ((f_ts_word != f1_pred_hold_q.tage_word && f_ts_word != f1_pred_hold_q.tage_word_next) ||
       (f_ts_word[2] ? f1_pred_hold_q.tage_bank1 : f1_pred_hold_q.tage_bank0) == f_ts_stored);
  for (genvar b = 0; b < 2; b++) begin : gen_ts_bank
    for (genvar e = 0; e < 4; e++) begin : gen_ts_record
      meta_t record;
      assign record = u_parcel_queue.gen_meta_bank[b].u_meta_ram.ram[e];
      assign f_ts_record_ok[b][e] =
          (!record.tage_cov[0] || record.word0_pc[riscv_pkg::TageLookupHiBit-2:0] != f_ts_word ||
           record.tage_w0 == f_ts_stored) &&
          (!record.tage_cov[1] || record.word1_pc[riscv_pkg::TageLookupHiBit-2:0] != f_ts_word ||
           record.tage_w1 == f_ts_stored);
    end
  end

  // Each slot's start: the window word and halfword of its first parcel.
  parcel_t [1:0] f_ts_parcel;
  meta_t [1:0] f_ts_window;
  riscv_pkg::from_if_to_pd_t [1:0] f_ts_packet;
  riscv_pkg::tage_lookup_t [1:0] f_ts_saved, f_ts_want;
  logic [1:0] f_ts_fault, f_ts_start_upper, f_ts_start_traced;
  logic [1:0][XLEN-3:0] f_ts_start_word;
  assign f_ts_parcel = {s2_p, s1_p};
  assign f_ts_window = {s2_m, s1_m};
  assign f_ts_packet = {o_from_if_to_pd_2, o_from_if_to_pd};
  assign f_ts_saved  = {o_tage_slot_lookup_2, o_tage_slot_lookup};
  assign f_ts_fault  = {s2_fault, s1_fault};
  for (genvar s = 0; s < 2; s++) begin : gen_ts_slot
    assign f_ts_start_upper[s] = f_ts_parcel[s].hw_in_win[0];
    assign f_ts_start_word[s] =
        f_ts_parcel[s].hw_in_win[1] ? f_ts_window[s].word1_pc : f_ts_window[s].word0_pc;
    assign f_ts_start_traced[s] = o_tage_slot_valid[s] &&
        f_ts_start_word[s][riscv_pkg::TageLookupHiBit-2:0] == f_ts_word;
    assign f_ts_want[s] = f_ts_start_upper[s] ? f_ts_upper : f_ts_lower;
    always_comb begin
      if (f_ts_past_valid) begin
        if (f_ts_start_traced[s]) begin
          p_ts_start_lookup : assert (f_ts_saved[s] == f_ts_want[s]);
          p_ts_start_prediction :
          assert ({f_ts_packet[s].tage_valid, f_ts_packet[s].tage_taken} ==
                  {(|f_ts_want[s].hit) && !f_ts_fault[s], f_ts_want[s].taken});
        end
      end
    end

    // The start lies in each half of a word of either parity.
    always_ff @(posedge i_clk) begin
      if (f_ts_past_valid && !i_pipeline_ctrl.reset && !f_ts_packet[s].sel_nop &&
          f_ts_start_traced[s] && f_ts_packet[s].tage_valid) begin
        c_ts_lower_even : cover (!f_ts_start_upper[s] && !f_ts_word[2]);
        c_ts_lower_odd : cover (!f_ts_start_upper[s] && f_ts_word[2]);
        c_ts_upper_even : cover (f_ts_start_upper[s] && !f_ts_word[2]);
        c_ts_upper_odd : cover (f_ts_start_upper[s] && f_ts_word[2]);
      end
    end
  end

  // Storage powers up with arbitrary contents that agree with the traced
  // lookup. p_ts_hold_was_captured shows that the hold register's are never
  // used.
  always_comb begin
    if (!f_ts_past_valid) begin
      a_ts_power_up : assume (f_ts_hold_ok && (&f_ts_record_ok));
    end else begin
      p_ts_held_result : assert (f_ts_hold_ok);
      p_ts_queued_records : assert (&f_ts_record_ok);
      p_ts_hold_was_captured :
      assert (!(f1_req_valid_q || collapsed_armed_q) || f1_pred_fresh_q || f_ts_captured);
    end
  end

  always_ff @(posedge i_clk) begin
    f_ts_past_valid <= 1'b1;
    if (f1_pred_fresh_q) f_ts_captured <= 1'b1;
    if (f_ts_past_valid && !i_pipeline_ctrl.reset && !o_from_if_to_pd.sel_nop &&
        f_ts_start_traced[0]) begin
      c_ts_opposite_halves :
      cover (!o_from_if_to_pd_2.sel_nop && f_ts_start_traced[1] && f_ts_start_upper == 2'b10 &&
             o_from_if_to_pd.tage_valid && o_from_if_to_pd_2.tage_valid &&
             o_from_if_to_pd.tage_taken != o_from_if_to_pd_2.tage_taken);
      c_ts_native_spans_window :
      cover (o_from_if_to_pd.tage_valid && !s1_comp && (&s1_p.hw_in_win));
      c_ts_upper_misses :
      cover (f_ts_start_upper[0] && !s1_fault && !o_from_if_to_pd.tage_valid && (|f_ts_lower.hit));
      c_ts_held_bypass :
      cover (f_ts_start_upper[0] && o_from_if_to_pd.tage_valid && f1_push_valid &&
             !f1_pred_fresh_q && !q_count_eq1 && !q_count_ge2);
      c_ts_collapsed_bypass :
      cover (f_ts_start_upper[0] && o_from_if_to_pd.tage_valid && f1_collapsed_accept &&
             !q_count_eq1 && !q_count_ge2);
      c_ts_queued_after_stall :
      cover (f_ts_start_upper[0] && o_from_if_to_pd.tage_valid && q_count_ge2 && $past(
          i_pipeline_ctrl.stall
      ));
    end
    if (f_ts_past_valid && !i_pipeline_ctrl.reset && !o_from_if_to_pd_2.sel_nop &&
        f_ts_start_traced[1]) begin
      c_ts_partial_bypass :
      cover (q_count_eq1 && f1_push_valid && f_ts_start_upper[1] && o_from_if_to_pd_2.tage_valid);
      c_ts_second_window :
      cover (q_count_ge2 && s2_uses_meta1 && o_from_if_to_pd_2.tage_valid);
    end
  end
`endif

`ifdef IF_FAULT_RAS_VETO_PROOF
  // Formal model (formal/if_fault_ras_veto.sby): fetch-faulted IF packets never
  // carry a predicted-taken flag, faulted F0 fetches never trigger live or
  // spanning RAS ops, and spanning second-word faults restore RAS and cancel
  // pending speculative F0 RAS ops.
  logic f_fault_past_valid = 1'b0;
  logic f_prev_fault0_q;
  logic f_prev_span_tail_fault_q;
  initial assume (i_pipeline_ctrl.reset);

  always_comb begin
    p_fault_packet_clears_slot1_taken :
    assert (!o_from_if_to_pd.fetch_fault || !o_from_if_to_pd.btb_predicted_taken);
    p_fault_packet_clears_slot2_taken :
    assert (!(s2_fault || o_from_if_to_pd_2.fetch_fault) || !o_from_if_to_pd_2.btb_predicted_taken);
    p_fault_f0_vetoes_span_btb : assert (!fetch_fault0_live || !f0_span_btb_fire);
    p_fault_f0_clears_ras_op : assert (!fetch_fault0_live || (!f0_ras_push && !f0_ras_pop));
  end

  always_ff @(posedge i_clk) begin
    f_fault_past_valid <= 1'b1;
    f_prev_fault0_q <= !i_pipeline_ctrl.reset && fetch_fault0_live;
    f_prev_span_tail_fault_q <= !i_pipeline_ctrl.reset && !any_redirect &&
        !i_from_ex_comb.ras_misprediction && f1_span_tail_fault;
    if (f_fault_past_valid) begin
      p_prev_fault0_clears_ras_q : assert (!f_prev_fault0_q || (!f0_ras_push_q && !f0_ras_pop_q));
      p_prev_span_tail_fault_clears_ras_q :
      assert (!f_prev_span_tail_fault_q || (!f0_ras_push_q && !f0_ras_pop_q));
      p_span_tail_fault_restores_ras :
      assert (!f_prev_span_tail_fault_q || i_pipeline_ctrl.reset || ras_restore_q);
      cover_span_fault_veto :
      cover (!i_pipeline_ctrl.reset && f0_span_fault_veto && !f0_span_btb_fire &&
             !f0_ras_push && !f0_ras_pop);
      cover_span_tail_fault_restore :
      cover (!i_pipeline_ctrl.reset && f_prev_span_tail_fault_q && ras_restore_q);
      cover_slot1_hi_fault_clears_taken :
      cover (!i_pipeline_ctrl.reset && s1_valid && o_from_if_to_pd.fetch_fault &&
             o_from_if_to_pd.fetch_fault_hi && !o_from_if_to_pd.btb_predicted_taken);
      cover_slot2_fault_defers_to_slot1 :
      cover (!i_pipeline_ctrl.reset && s1_valid && !s1_fault && s2_fault &&
             o_from_if_to_pd_2.sel_nop);
      cover_slot2_fault_vetoes_raw_btb :
      cover (!i_pipeline_ctrl.reset && s1_valid && !s1_fault && s2_fault &&
             s2_p.btb_taken && !o_from_if_to_pd_2.btb_predicted_taken);
    end
  end
`endif

`ifdef IF_SLOT2_VETO_REDUNDANT_PROOF
  // Formal model (formal/if_fault_ras_veto.sby, prove_slot2_veto_redundant):
  // intact decoupled if_stage never pairs a faulting instruction into slot 2
  // and always forces o_from_if_to_pd_2.fetch_fault low.
  logic f_veto_past_valid = 1'b0;
  initial assume (i_pipeline_ctrl.reset);

  always_ff @(posedge i_clk) begin
    f_veto_past_valid <= 1'b1;
    if (f_veto_past_valid) begin
      p_slot2_never_faults : assert (!o_from_if_to_pd_2.fetch_fault);
      p_slot2_valid_no_fault : assert (o_from_if_to_pd_2.sel_nop || (!s1_fault && !s2_fault));
      p_slot2_btb_requires_valid :
      assert (!o_from_if_to_pd_2.btb_predicted_taken || !o_from_if_to_pd_2.sel_nop);
      p_slot2_fault_clears_btb : assert (!s2_fault || !o_from_if_to_pd_2.btb_predicted_taken);
      p_slot1_fault_kills_slot2 : assert (!s1_fault || o_from_if_to_pd_2.sel_nop);
    end
  end
`endif

`ifdef IF_FETCH_WIDTH_PROOF
  // The provider proves its registered word-1 certificate and request width
  // beside the physical pair. Check how the real queue and prediction path
  // consume that certificate, including uncertified boundary rejection,
  // faults, precomputed resteer direction indices, and a paused F1 request.
  logic f_width_past_valid = 1'b0;
  // Reconstruct the request using the tag-qualified IMMU outputs. The
  // implementation instead computes it in parallel with the tag match.
  logic f_width_pred_en;
  assign f_width_pred_en = !i_disable_branch_prediction && !fetch_fault0_live &&
      !f0_split_tier && !f1_resteer_nopred_q && !ras_restore_pure_pop_q &&
      !f0_span_btb_fire && (i_fetch_translation_active || riscv_pkg::pma_fetch_ok(
      pc
  ));
  always_ff @(posedge i_clk) begin
    f_width_past_valid <= 1'b1;
    if (f_width_past_valid && !i_pipeline_ctrl.reset) begin
      p_width_launch_controls :
      assert (!f0_launch_raw ||
          {immu_split_tier_early, f0_span_btb_fire_pc, f0_pred_en_pc} ==
          {f0_split_tier, f0_span_btb_fire, f_width_pred_en});
      p_width_invalid_arms :
      assert (fetch_pa_valid || f1_collapsed_accept_raw ||
          !(npc_sel[7] || npc_sel[8] || npc_sel[13]));
      p_width_sampled_prediction : assert (!f1_req_data_we || f0_pred_en == f_width_pred_en);
      p_width_valid_request :
      assert (!fetch_pa_valid || o_fetch_need_word1 == (!f0_split_tier && (&pc[$clog2(
          FETCH_LINE_BYTES
      )-1:2]) && (!pc_realign_allowed ||
                  (f_width_pred_en && !(pc_is_cached && return_recovery_q) && btb_need_word1))));
      if ($past(
              !i_pipeline_ctrl.reset && f1_req_data_we && (&pc[11:2]) &&
                !fetch_fault0_live && !o_fetch_fault1 &&
                (riscv_pkg::pma_cached_ok(
                  XLEN'(fetch_pa0_live)
              ) != riscv_pkg::pma_cached_ok(
                  XLEN'(fetch_pa1_live)
              ))
          )) begin
        p_width_cross_tier_short :
        assert (f1_req_q.short_win && !f1_req_q.btb_taken && !$past(o_fetch_need_word1));
      end
      if (f1_push_valid && !any_redirect) begin
        p_width_push_range : assert (f1_push_count > 0 && f1_push_count <= (f1_start_off ? 3 : 4));
        p_width_short_excludes_word1 :
        assert (!f1_short_win || f1_push_count <= (f1_start_off ? 1 : 2));
        p_width_boundary_complete_certified :
        assert (!(&f1_req_q.pc[$clog2(
            FETCH_LINE_BYTES
        )-1:2]) || f1_short_win || i_instr_word1_ready || i_instr_fault0);
      end
      if (!any_redirect && i_instr_valid && f1_tag_match && (&f1_req_q.pc[$clog2(
              FETCH_LINE_BYTES
          )-1:2]) && !f1_req_q.short_win && !i_instr_word1_ready && !i_instr_fault0) begin
        p_width_uncertified_boundary_rejected :
        assert (!f1_accept && !f1_collapsed_accept && !f1_push_valid &&
                (!f1_req_valid_q || (f1_resteer && !f0_launch &&
                                     f1_resteer_target == f1_req_q.pc)));
      end
      if (f1_accept && f1_full_pred && f1_btb_ok) begin
        p_width_valid_prediction_kept :
        assert (!f1_false_btb && !f1_resteer && !f1_ras_restore_comb);
      end
      if (f1_accept && i_instr_fault1 && (f1_btb_pos[1] || (f1_btb_pos == 1 && !hw_comp[1]))) begin
        p_width_fault_vetoes_prediction : assert (!f1_valid_btb_taken);
      end
      if (f1_false_btb_resteer && !any_redirect) begin
        p_width_recovery_address :
        assert (f1_resteer_target ==
                {f1_req_q.pc[XLEN-1:2], 2'b00} + (f1_short_win ? XLEN'(4) : XLEN'(8)));
        p_width_recovery_blocks_launch : assert (!f0_launch && !f1_valid_btb_taken);
      end
      if (f1_resteer && !any_redirect) begin
        p_width_resteer_even_dir_idx :
        assert (f1_resteer_even_dir_idx ==
                (f1_resteer_target[riscv_pkg::BpDirIdxBits:3] +
                 (riscv_pkg::BpDirIdxBits - 2)'(f1_resteer_target[2])));
      end
      if ($past(!i_pipeline_ctrl.reset && !any_redirect && f1_req_valid_q && !i_instr_valid)) begin
        p_width_pending_request_kept :
        assert ({f1_req_q.pc, f1_req_q.even_dir_idx, f1_req_q.short_win, f1_req_q.btb_taken,
                 f1_req_q.btb_pos, f1_req_q.ras_ckpt_cnt, f1_req_q.btb_is_jump,
                 f1_req_q.btb_strong} ==
                $past(
            {f1_req_q.pc, f1_req_q.even_dir_idx, f1_req_q.short_win, f1_req_q.btb_taken,
                       f1_req_q.btb_pos, f1_req_q.ras_ckpt_cnt, f1_req_q.btb_is_jump,
                 f1_req_q.btb_strong}
        ));
      end
      // Policy metadata must follow the request, including a spanning target
      // held while the next line is unavailable. Compare against the sampled
      // source rather than the current lookup, which may already name a tail.
      if ($past(f1_req_data_we)) begin
        p_width_request_kind_sampled :
        assert ({f1_req_q.btb_is_jump, f1_req_q.btb_strong} == $past({btb_is_jump, btb_strong}));
      end
      if ($past(span_btb_pending_we)) begin
        p_width_span_kind_sampled :
        assert ({span_btb_pending_q.is_jump, span_btb_pending_q.counter_strong} == $past(
            f1_collapsed_accept_raw ?
                    {f1_req_q.btb_is_jump, f1_req_q.btb_strong} :
                    {btb_w1_is_jump, btb_w1_strong}
        ));
      end else begin
        p_width_span_kind_held :
        assert ({span_btb_pending_q.is_jump, span_btb_pending_q.counter_strong} == $past(
            {span_btb_pending_q.is_jump, span_btb_pending_q.counter_strong}
        ));
      end
      cover (f1_accept && f1_req_q.short_win && f1_full_pred && f1_btb_ok &&
             f1_btb_pos == 2 && !f1_src_btb_comp);
      cover (f1_accept && f1_req_q.short_win && f1_full_pred && f1_btb_ok &&
             f1_btb_pos == 2 && f1_src_btb_comp);
      cover (f1_accept && f1_req_q.short_win && f1_full_pred && i_instr_fault1 &&
             f1_false_btb_resteer);
      cover (f1_push_valid && f1_req_q.short_win && !i_instr_word1_ready);
      cover (f1_push_valid && f1_full_pred && i_pipeline_ctrl.stall);
      c_width_uncertified_f1_resteer :
      cover (!any_redirect && f1_req_valid_q && i_instr_valid && f1_tag_match &&
             (&f1_req_q.pc[$clog2(
          FETCH_LINE_BYTES
      )-1:2]) && !f1_req_q.short_win && !i_instr_word1_ready && !i_instr_fault0 && f1_resteer);
      c_width_uncertified_collapsed_reject :
      cover (!any_redirect && !f1_req_valid_q && collapsed_armed_q && !f0_stop_fetch &&
             i_instr_valid && f1_tag_match &&
             (&f1_req_q.pc[$clog2(
          FETCH_LINE_BYTES
      )-1:2]) && !f1_req_q.short_win && !i_instr_word1_ready && !i_instr_fault0 &&
          !f1_collapsed_accept);
      c_width_resteer_even_dir_short :
      cover (f1_false_btb_resteer && !any_redirect && f1_short_win);
      c_width_resteer_even_dir_complete :
      cover (f1_false_btb_resteer && !any_redirect && !f1_short_win && (&f1_req_q.pc[$clog2(
          FETCH_LINE_BYTES
      )-1:2]));
    end
  end
`endif

`ifdef IF_WALK_PAST_PROOF
  // Formal model (formal/if_prediction_walk_past.sby): checks interior-halfword
  // false-BTB resteer, phantom suppression, and emitted PC continuity.
  logic f_wp_past_valid = 1'b0;
  logic f_wp_s1_real;
  logic f_wp_s2_real;
  logic [3:0] valid_start;
  assign valid_start[0] = !f1_start_at_1;
  assign valid_start[1] = f1_start_at_1 || (valid_start[0] && (hw_comp[0] || hw_fault[0]));
  assign valid_start[2] = (valid_start[0] && !hw_comp[0] && !hw_fault[0]) ||
      (valid_start[1] && (hw_comp[1] || hw_fault[1]));
  assign valid_start[3] = (valid_start[1] && !hw_comp[1] && !hw_fault[1]) ||
      (valid_start[2] && (hw_comp[2] || hw_fault[2]));
  assign f_wp_s1_real = !o_from_if_to_pd.sel_nop;
  assign f_wp_s2_real = !o_from_if_to_pd_2.sel_nop;

  always_comb begin
    // An interior-halfword BTB hit (not on a valid instruction boundary) or a
    // size/opcode/fault mismatch on an accepted F1 window must trigger
    // f1_false_btb_resteer and suppress btb_taken on every pushed parcel.
    // Checked from the first reset edge on: f1_btb_fault reads btb_veto where
    // the model's hw_fault reads span_veto. Reset establishes the implication
    // checked by p_wp_btb_veto_covers_span_veto.
    if (f_wp_past_valid && f1_accept && f1_src_btb_taken && !f1_is_span_tail &&
        (!valid_start[f1_src_btb_pos] ||
         (hw_comp[f1_src_btb_pos] != f1_src_btb_comp) ||
         !hw_is_control[f1_src_btb_pos] ||
         hw_fault[f1_src_btb_pos])) begin
      p_false_btb_triggers_resteer :
      assert (f1_false_btb &&
              (f1_req_q.btb_is_span ? f1_cancel_span : (f1_false_btb_resteer && f1_resteer)));
      p_false_btb_suppresses_taken : assert (!f1_valid_btb_taken);
    end
    // When a false-BTB resteer fires, F0 must not launch a new window and must
    // steer to f1_resteer_target on arm 5.
    if (!any_redirect && f1_false_btb_resteer) begin
      p_false_btb_blocks_f0_launch : assert (!f0_launch);
      p_false_btb_selects_arm5 : assert (npc_sel[5]);
    end
    // btb_veto registers span_veto or the short-window word-1 veto, so it
    // covers span_veto in every cycle after reset.
    if (f_wp_past_valid) begin
      p_wp_btb_veto_covers_span_veto : assert (!f1_req_q.span_veto || f1_req_q.btb_veto);
    end
    // A valid partner needs a live older instruction and, for a taken
    // pair, the first instruction of the target window.
    if (f_wp_past_valid && !i_pipeline_ctrl.reset) begin
      p_wp_slot2_order :
      assert (!f_wp_s2_real || (f_wp_s1_real && !o_from_if_to_pd.fetch_fault &&
              (!o_from_if_to_pd.btb_predicted_taken ||
               ((riscv_pkg::imem_cond_branch(s1_p.parcel) ||
                 s1_p.parcel[11:0] == 12'h06f ||
                 {s1_p.parcel[15:13], s1_p.parcel[1:0]} == 5'b10101 ||
                 s1_p.parcel == 16'h8082 || s1_instr == 32'h8067) && !s2_p.is_control &&
                !o_from_if_to_pd_2.btb_predicted_taken && s2_uses_meta1 &&
                q_count_ge[0] && !s2_p.hw_in_win[1] &&
                o_from_if_to_pd.btb_predicted_target ==
                    {s2_m.word0_pc, s2_p.hw_in_win[0], 1'b0}))));
      p_wp_slot2_pc_step :
      assert (!f_wp_s2_real ||
              (o_from_if_to_pd_2.program_counter ==
               o_from_if_to_pd.program_counter +
               (o_from_if_to_pd.sel_compressed ? riscv_pkg::PcIncrementCompressed :
                                                 riscv_pkg::PcIncrement32bit)));
      if (!pqueue_flush) begin
        p_wp_drain_avail_s1_exact :
        assert (s1_have_bytes == (s1_need_2 ? q_avail_ge[1] : q_avail_ge[0]));
        if (!i_fetch_trap_hold && !s1_fault && q_view_ctl[0][1] &&
            !s2_fault && (s2_p.slot2_start_nonctrl || s2_p.is_control)) begin
          p_wp_drain_avail_s2_exact :
          assert (s2_have_bytes ==
                  (s1_comp ? (s2_comp ? q_avail_ge[1] : q_avail_ge[2]) :
                             (s2_comp ? q_avail_ge[2] : q_avail_ge[3])));
        end
      end
    end
  end

`ifdef IF_CONTINUITY_PROOF
  logic f_wp_cont_valid_q = 1'b0;
  logic [XLEN-1:0] f_wp_expected_pc_q = '0;
  logic [XLEN-1:0] f_wp_s1_step;
  logic [XLEN-1:0] f_wp_s2_step;
  logic [XLEN-1:0] f_wp_bundle_next_pc;

  assign f_wp_s1_step = o_from_if_to_pd.sel_compressed ? 64'd2 : 64'd4;
  assign f_wp_s2_step = o_from_if_to_pd_2.sel_compressed ? 64'd2 : 64'd4;
  assign f_wp_bundle_next_pc =
      o_from_if_to_pd.btb_predicted_taken ?
      (o_from_if_to_pd.btb_predicted_target + (f_wp_s2_real ? f_wp_s2_step : 64'd0)) :
      (f_wp_s2_real && o_from_if_to_pd_2.btb_predicted_taken) ?
      o_from_if_to_pd_2.btb_predicted_target :
      (o_from_if_to_pd.program_counter + f_wp_s1_step + (f_wp_s2_real ? f_wp_s2_step : 64'd0));
`endif

  always_ff @(posedge i_clk) begin
    f_wp_past_valid <= 1'b1;
`ifdef IF_CONTINUITY_PROOF
    if (i_pipeline_ctrl.reset || any_redirect) begin
      f_wp_cont_valid_q <= 1'b0;
    end else begin
      if (f_wp_past_valid && f_wp_cont_valid_q && f_wp_s1_real) begin
        p_formal_emitted_pc_continuity :
        assert (o_from_if_to_pd.program_counter == f_wp_expected_pc_q);
      end
      if (!i_pipeline_ctrl.stall && f_wp_s1_real) begin
        if (o_from_if_to_pd.fetch_fault) begin
          f_wp_cont_valid_q <= 1'b0;
        end else begin
          f_wp_cont_valid_q  <= 1'b1;
          f_wp_expected_pc_q <= f_wp_bundle_next_pc;
        end
      end
    end
`else
    if (f_wp_past_valid && !i_pipeline_ctrl.reset) begin
      cover_interior_halfword_false_btb :
      cover (f1_accept && f1_src_btb_taken && !f1_is_span_tail &&
             !valid_start[f1_src_btb_pos] && f1_false_btb_resteer);
      cover_real_slot2_packet : cover (f_wp_s1_real && f_wp_s2_real);
      cover_reserved_comp_then_itt :
      cover (f_wp_s1_real && o_from_if_to_pd.sel_compressed &&
             (o_from_if_to_pd.raw_parcel[1:0] == 2'b00) && o_itt_hit[0]);
      cover_backing_region_cross :
      cover (f_wp_s2_real && !s2_same_region && s2_p.backing_hit && !o_backing_hit[1]);
    end
`endif
  end
`endif

endmodule : if_stage
