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
 * Coupled if_stage + cached fetch_provider testbench.
 *
 * Wires the production decoupled if_stage (with its real fetch_pc_decoupled,
 * fetch_parcel_queue, fast/backing BTB, RAS, TAGE/ITTAGE, and Sv39 immu) to
 * the production 32-byte cached fetch_provider with victim store, matching
 * frost_hart.sv. Scalar control, PTW, and line-port pins let directed cocotb
 * tests drive exact translation-miss, eviction, BTB-training, and line-return
 * schedules while checking emitted packets and provider/IF width contracts.
 */
module if_fetch_provider_tb #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned LINE_BYTES = 32,
    parameter int unsigned LINE_ID_BITS = 4,
    parameter int unsigned VICTIM_LINES = 6,
    parameter bit DIRECT_LOOKUP = 1'b0,
    parameter bit CACHED_PROVIDER = 1'b1,
    parameter int unsigned FAST_BTB_INDEX_BITS = 8
) (
    input logic i_clk,
    input logic i_rst,
    input logic [XLEN-1:0] i_boot_addr,
    input logic i_disable_branch_prediction,
    input logic i_stall,

    // Redirects and flushes
    input logic            i_trap_taken,
    input logic            i_mret_taken,
    input logic [XLEN-1:0] i_trap_target,
    input logic            i_branch_taken,
    input logic [XLEN-1:0] i_branch_target,
    input logic            i_pd_redirect,
    input logic            i_pd_redirect_taken,
    input logic [XLEN-1:0] i_pd_redirect_target,
    input logic            i_pd_redirect_ras_push,
    input logic            i_pd_redirect_ras_pop,
    input logic            i_fence_i_flush,
    input logic [XLEN-1:0] i_fence_i_target,
    input logic            i_btb_invalidate,

    // BTB training port
    input logic            i_btb_update,
    input logic [XLEN-1:0] i_btb_update_pc,
    input logic [XLEN-1:0] i_btb_update_target,
    input logic            i_btb_update_taken,
    input logic            i_btb_update_compressed,
    input logic            i_btb_update_call,
    input logic            i_btb_update_return,
    input logic            i_btb_update_jump,

    // Sv39 translation & PTW responder port
    input  logic                              i_fetch_translation_active,
    input  logic                              i_fetch_priv_u,
    input  logic [   riscv_pkg::AsidBits-1:0] i_fetch_asid,
    input  logic                              i_tlb_invalidate,
    output logic                              o_walk_req_valid,
    input  logic                              i_walk_req_ready,
    output logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input  logic                              i_walk_resp_valid,
    input  logic [                       1:0] i_walk_resp_fault_kind,
    input  logic [riscv_pkg::Sv39VpnBits-1:0] i_walk_resp_vpn,
    input  logic [ riscv_pkg::PtePpnBits-1:0] i_walk_resp_ppn,
    input  logic [                       1:0] i_walk_resp_level,
    input  logic                              i_walk_resp_perm_r,
    input  logic                              i_walk_resp_perm_w,
    input  logic                              i_walk_resp_perm_x,
    input  logic                              i_walk_resp_perm_u,
    input  logic                              i_walk_resp_perm_d,
    input  logic                              i_walk_resp_perm_g,
    input  logic [                       1:0] i_walk_resp_pbmt,

    // L1I line port
    output logic                               o_line_req_valid,
    input  logic                               i_line_req_ready,
    output logic [riscv_pkg::PhysAddrBits-1:0] o_line_req_addr,
    output logic [           LINE_ID_BITS-1:0] o_line_req_id,
    input  logic                               i_line_resp_valid,
    input  logic                               i_line_resp_error,
    input  logic [           LINE_ID_BITS-1:0] i_line_resp_id,
    input  logic [           LINE_BYTES*8-1:0] i_line_resp_rdata,

    // Observation pins for IF <-> provider contract and emitted packets
    output logic [XLEN-1:0] o_pc,
    output logic            o_fetch_pa_valid,
    output logic            o_fetch_need_word1,
    output logic            o_fetch_redirect,
    output logic            o_fetch_cached_retarget,
    output logic            o_fetch_xret_retarget,
    output logic            o_instr_valid,
    output logic            o_instr_word1_ready,
    output logic            o_served_fault0,
    output logic            o_served_fault1,
    output logic [XLEN-3:0] o_served_word,

    output logic            o_s1_valid,
    output logic [XLEN-1:0] o_s1_pc,
    output logic [    31:0] o_s1_instr,
    output logic            o_s1_fault,
    output logic            o_s1_fault_page,
    output logic            o_s1_btb_taken,
    output logic            o_s2_valid,
    output logic [XLEN-1:0] o_s2_pc,
    output logic [    31:0] o_s2_instr,
    output logic            o_s2_fault,
    output logic            o_s2_fault_page,
    output logic            o_s2_btb_taken
);

  riscv_pkg::pipeline_ctrl_t pipeline_ctrl;
  riscv_pkg::trap_ctrl_t trap_ctrl;
  riscv_pkg::from_ex_comb_t from_ex_comb;
  riscv_pkg::ptw_resp_t walk_resp;
  riscv_pkg::tlb_flush_t tlb_flush;
  riscv_pkg::from_if_to_pd_t from_if_to_pd;
  riscv_pkg::from_if_to_pd_t from_if_to_pd_2;

  logic stall_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) stall_q <= 1'b0;
    else stall_q <= pipeline_ctrl.stall;
  end

  always_comb begin
    trap_ctrl = '0;
    trap_ctrl.trap_taken = i_trap_taken;
    trap_ctrl.mret_taken = i_mret_taken;
    trap_ctrl.trap_target = i_trap_target;

    from_ex_comb = '0;
    from_ex_comb.branch_taken = i_branch_taken;
    from_ex_comb.branch_target_address = i_branch_target;
    from_ex_comb.btb_update = i_btb_update;
    from_ex_comb.btb_update_pc = i_btb_update_pc;
    from_ex_comb.btb_update_target = i_btb_update_target;
    from_ex_comb.btb_update_taken = i_btb_update_taken;
    from_ex_comb.btb_update_compressed = i_btb_update_compressed;
    from_ex_comb.btb_update_call = i_btb_update_call;
    from_ex_comb.btb_update_return = i_btb_update_return;
    from_ex_comb.btb_update_jump = i_btb_update_jump;

    pipeline_ctrl = '0;
    pipeline_ctrl.reset = i_rst;
    pipeline_ctrl.flush = i_fence_i_flush || i_branch_taken || i_trap_taken || i_mret_taken;
    pipeline_ctrl.trap_taken_registered = i_trap_taken;
    pipeline_ctrl.mret_taken_registered = i_mret_taken;
    pipeline_ctrl.stall = i_stall && !i_rst && !pipeline_ctrl.flush;
    pipeline_ctrl.stall_registered = stall_q;

    walk_resp = '0;
    walk_resp.fault_kind = riscv_pkg::data_fault_kind_e'(i_walk_resp_fault_kind);
    walk_resp.vpn = i_walk_resp_vpn;
    walk_resp.ppn = i_walk_resp_ppn;
    walk_resp.level = i_walk_resp_level;
    walk_resp.perm_r = i_walk_resp_perm_r;
    walk_resp.perm_w = i_walk_resp_perm_w;
    walk_resp.perm_x = i_walk_resp_perm_x;
    walk_resp.perm_u = i_walk_resp_perm_u;
    walk_resp.perm_d = i_walk_resp_perm_d;
    walk_resp.perm_g = i_walk_resp_perm_g;
    walk_resp.pbmt = i_walk_resp_pbmt;

    tlb_flush = '0;
    tlb_flush.en = i_tlb_invalidate;
  end

  logic [XLEN-1:0] pc;
  logic fetch_replay_consume;
  logic fetch_need_word1;
  logic [riscv_pkg::PhysAddrBits-1:0] fetch_pa0, fetch_pa1;
  logic fetch_pa_valid;
  logic fetch_fault0, fetch_fault0_page, fetch_fault1, fetch_fault1_page;
  logic fetch_line_after_ok;
  logic fetch_redirect, fetch_cached_retarget, fetch_xret_retarget;

  logic [63:0] fp_instr;
  logic [riscv_pkg::ImemFetchSidebandWidth-1:0] fp_sideband;
  logic [7:0] fp_metadata_by_parity;
  logic [3:0] fp_pairability_by_parity;
  logic [1:0] fp_slot2_valid_by_parity;
  logic fp_bank_sel;
  logic [XLEN-3:0] fp_served_word, fp_served_last, fp_served_prev;
  logic fp_served_prev_valid;
  logic fp_fault0, fp_fault0_page, fp_fault1, fp_fault1_page;
  logic fp_word1_ready, fp_valid;

  logic [7:0] fp_pc_metadata;
  assign fp_pc_metadata = {
    fp_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableNativeHi],
    fp_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableCompressedHi],
    fp_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedHi],
    fp_sideband[riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedLo],
    fp_sideband[riscv_pkg::ImemSbPairableNativeHi],
    fp_sideband[riscv_pkg::ImemSbPairableCompressedHi],
    fp_sideband[riscv_pkg::ImemSbIsCompressedHi],
    fp_sideband[riscv_pkg::ImemSbIsCompressedLo]
  };

  if_stage #(
      .XLEN(XLEN),
      .FAST_BTB_INDEX_BITS(FAST_BTB_INDEX_BITS)
  ) u_if (
      .i_clk,
      .i_boot_addr,
      .i_from_ex_comb(from_ex_comb),
      .i_btb_early_update_active(1'b0),
      .i_btb_early_update_pc('0),
      .i_btb_early_update_taken(1'b0),
      .i_btb_late_update_pc(i_btb_update_pc),
      .i_btb_late_update_taken(i_btb_update_taken),
      .i_instr(fp_instr),
      .i_instr_low_by_parity('0),
      .i_instr_high(fp_instr),
      .i_instr_window_high(1'b1),
      .i_instr_sideband(fp_sideband),
      .i_instr_pc_metadata(fp_pc_metadata),
      .i_instr_pc_metadata_by_provider_parity({fp_metadata_by_parity, 8'h0}),
      .i_pc_pairability_by_provider_parity({fp_pairability_by_parity, 4'h0}),
      .i_slot2_start_valid_lo_by_provider_parity({fp_slot2_valid_by_parity, 2'h0}),
      .i_instr_pc_metadata_served_high(1'b1),
      .i_instr_bank_sel_r(fp_bank_sel),
      .i_served_word_low('0),
      .i_served_last_word_low('0),
      .i_served_prev_word_low('0),
      .i_served_prev_word_valid_low(1'b0),
      .i_served_word_high(fp_served_word),
      .i_served_last_word_high(fp_served_last),
      .i_served_prev_word_high(fp_served_prev),
      .i_served_prev_word_valid_high(fp_served_prev_valid),
      .i_instr_word1_ready(fp_word1_ready),
      .i_instr_valid(fp_valid),
      .i_instr_fault0(fp_fault0),
      .i_instr_fault0_page(fp_fault0_page),
      .i_instr_fault1(fp_fault1),
      .i_instr_fault1_page(fp_fault1_page),
      .i_served_high(1'b1),
      .i_pipeline_ctrl(pipeline_ctrl),
      .i_trap_ctrl(trap_ctrl),
      .i_frontend_state_flush(pipeline_ctrl.flush),
      .i_flush_all(i_fence_i_flush || i_trap_taken || i_mret_taken),
      .i_fence_i_flush(i_fence_i_flush),
      .i_fence_i_target(i_fence_i_target),
      .i_btb_invalidate(i_btb_invalidate),
      .i_debug_mode(1'b0),
      .i_disable_branch_prediction(i_disable_branch_prediction),
      .i_fetch_trap_hold(1'b0),
      .i_dir_update_valid(1'b0),
      .i_dir_update_idx('0),
      .i_dir_update_taken(1'b0),
      .i_pd_redirect(i_pd_redirect),
      .i_pd_redirect_taken(i_pd_redirect_taken),
      .i_pd_redirect_target(i_pd_redirect_target),
      .i_pd_redirect_ras_push(i_pd_redirect_ras_push),
      .i_pd_redirect_ras_pop(i_pd_redirect_ras_pop),
      .i_pd_redirect_ras_link('0),
      .i_pd_backing_refresh(1'b0),
      .i_pd_backing_refresh_pc('0),
      .i_pd_accept(1'b0),
      .i_pd_redirect_slot2(1'b0),
      .i_pd_q_cond_branch('0),
      .o_tage_base_taken(),
      .o_pc(pc),
      .o_fetch_replay_consume(fetch_replay_consume),
      .o_fetch_live_claim(),
      .o_f1_owner_wait(),
      .o_fetch_need_word1(fetch_need_word1),
      .o_fetch_pa0(fetch_pa0),
`ifdef FROST_RVY
      .o_fetch_pa0_cached(),
`endif
      .o_fetch_pa1(fetch_pa1),
      .o_fetch_split_hint(),
      .o_fetch_pa_valid(fetch_pa_valid),
      .o_fetch_fault0(fetch_fault0),
      .o_fetch_fault0_page(fetch_fault0_page),
      .o_fetch_fault1(fetch_fault1),
      .o_fetch_fault1_page(fetch_fault1_page),
      .o_fetch_line_after_ok(fetch_line_after_ok),
      .o_fetch_redirect(fetch_redirect),
      .o_fetch_cached_retarget(fetch_cached_retarget),
      .o_fetch_xret_retarget(fetch_xret_retarget),
      .o_fetch_pa_hold(),
      .o_fetch_pa_hold_copy(),
      .i_fetch_translation_active(i_fetch_translation_active),
      .i_fetch_priv_u(i_fetch_priv_u),
      .i_fetch_asid(i_fetch_asid),
      .i_tlb_invalidate(i_tlb_invalidate),
      .i_tlb_flush(tlb_flush),
      .o_walk_req_valid(o_walk_req_valid),
      .i_walk_req_ready(i_walk_req_ready),
      .o_walk_vpn(o_walk_vpn),
      .i_walk_resp_valid(i_walk_resp_valid),
      .i_walk_resp(walk_resp),
      .o_from_if_to_pd(from_if_to_pd),
      .o_from_if_to_pd_2(from_if_to_pd_2),
      .o_backing_hit(),
      .o_backing_compressed(),
      .o_backing_return(),
      .o_backing_target(),
      .o_backing_slot2_return_by_size(),
      .o_backing_slot2_target_by_size(),
      .o_slot1_has_control_flow(),
      .o_slot1_is_indirect(),
      .o_width_events(),
      .i_tage_hist('0),
      .i_itt_hist('0),
      .i_tage_train_valid(1'b0),
      .i_tage_train_lookup('0),
      .i_tage_train_bank(1'b0),
      .i_tage_train_alt_taken(1'b0),
      .i_tage_train_taken(1'b0),
      .i_tage_train_mispredicted(1'b0),
      .o_tage_hist_push(),
      .o_tage_hist_restore_arm(),
      .o_tage_fetch_path_bits(),
      .o_tage_slot_valid(),
      .o_tage_slot_lookup(),
      .o_tage_slot_lookup_2(),
      .o_tage_lookup_hist(),
      .i_itt_train_valid(1'b0),
      .i_itt_train_lookup('0),
      .i_itt_train_bank(1'b0),
      .i_itt_train_target('0),
      .i_itt_train_mispredicted(1'b0),
      .o_itt_slot_lookup(),
      .o_itt_slot_lookup_2(),
      .o_itt_hit(),
      .o_itt_target()
  );

  fetch_provider #(
      .LINE_BYTES(LINE_BYTES),
      .LINE_ID_BITS(LINE_ID_BITS),
      .VICTIM_LINES(VICTIM_LINES),
      .DIRECT_LOOKUP(DIRECT_LOOKUP),
      .ENABLE_RESPONSE_ERRORS(1'b1),
      .CACHED_PROVIDER(CACHED_PROVIDER)
  ) u_fp (
      .i_clk,
      .i_rst,
      .i_pc(pc),
      .i_pa0(fetch_pa0),
      .i_pa1(fetch_pa1),
      .i_pa_valid(fetch_pa_valid),
      .i_need_word1(fetch_need_word1),
      .i_fault0(fetch_fault0),
      .i_fault0_page(fetch_fault0_page),
      .i_fault1(fetch_fault1),
      .i_fault1_page(fetch_fault1_page),
      .i_line_after_ok(fetch_line_after_ok),
      .i_retarget(fetch_cached_retarget),
      .i_xret_retarget(fetch_xret_retarget),
      .i_fetch_replay_consume(fetch_replay_consume),
      .i_pipeline_stall(1'b0),
      .o_instr(fp_instr),
      .o_instr_sideband(fp_sideband),
      .o_pc_metadata_by_parity(fp_metadata_by_parity),
      .o_pc_pairability_by_parity(fp_pairability_by_parity),
      .o_slot2_start_valid_lo_by_parity(fp_slot2_valid_by_parity),
      .o_instr_bank_sel_r(fp_bank_sel),
      .o_served_word(fp_served_word),
      .o_served_last_word(fp_served_last),
      .o_served_prev_word(fp_served_prev),
      .o_served_prev_word_valid(fp_served_prev_valid),
      .o_served_fault0(fp_fault0),
      .o_served_fault0_page(fp_fault0_page),
      .o_served_fault1(fp_fault1),
      .o_served_fault1_page(fp_fault1_page),
      .o_instr_word1_ready(fp_word1_ready),
      .o_instr_valid(fp_valid),
      .o_instr_valid_next(),
      .i_l1i_miss_outstanding(1'b0),
      .o_perf_miss_stall(),
      .o_line_req_valid(o_line_req_valid),
      .i_line_req_ready(i_line_req_ready),
      .o_line_req_write(),
      .o_line_req_addr(o_line_req_addr),
      .o_line_req_wdata(),
      .o_line_req_wstrb(),
      .o_line_req_id(o_line_req_id),
      .i_line_resp_valid(i_line_resp_valid),
      .i_line_resp_error(i_line_resp_error),
      .i_line_resp_id(i_line_resp_id),
      .i_line_resp_rdata(i_line_resp_rdata),
      .i_invalidate(i_fence_i_flush)
  );

  assign o_pc                    = pc;
  assign o_fetch_pa_valid        = fetch_pa_valid;
  assign o_fetch_need_word1      = fetch_need_word1;
  assign o_fetch_redirect        = fetch_redirect;
  assign o_fetch_cached_retarget = fetch_cached_retarget;
  assign o_fetch_xret_retarget   = fetch_xret_retarget;
  assign o_instr_valid           = fp_valid;
  assign o_instr_word1_ready     = fp_word1_ready;
  assign o_served_fault0         = fp_fault0;
  assign o_served_fault1         = fp_fault1;
  assign o_served_word           = fp_served_word;

  assign o_s1_valid              = !from_if_to_pd.sel_nop;
  assign o_s1_pc                 = from_if_to_pd.program_counter;
  assign o_s1_instr              = from_if_to_pd.effective_instr;
  assign o_s1_fault              = from_if_to_pd.fetch_fault;
  assign o_s1_fault_page         = from_if_to_pd.fetch_fault_page;
  assign o_s1_btb_taken          = from_if_to_pd.btb_predicted_taken;
  assign o_s2_valid              = !from_if_to_pd_2.sel_nop;
  assign o_s2_pc                 = from_if_to_pd_2.program_counter;
  assign o_s2_instr              = from_if_to_pd_2.effective_instr;
  assign o_s2_fault              = from_if_to_pd_2.fetch_fault;
  assign o_s2_fault_page         = from_if_to_pd_2.fetch_fault_page;
  assign o_s2_btb_taken          = from_if_to_pd_2.btb_predicted_taken;

endmodule : if_fetch_provider_tb
