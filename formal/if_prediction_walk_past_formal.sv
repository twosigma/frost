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
 * Formal integration harness for decoupled if_stage's false-BTB resteer,
 * packet-contract, and PC-continuity rules. Runs the real if_stage,
 * fetch_pc_decoupled, fetch_parcel_queue, backing_btb, and return_address_stack
 * together. Fast-BTB, direction-predictor, TAGE/ITTAGE, and IMMU lookup tables
 * are replaced by unconstrained lookup stubs below so arbitrary hits, targets,
 * and translation/fault responses are explored without array warm-up. With
 * IF_TAGE_START_PROOF the TAGE stub answers every lookup of one freely chosen
 * word alike, so the proof can follow that word's lookup into both slots.
 *
 * Instruction windows are arbitrary 64-bit fetches for both providers; their
 * predecode sidebands, provider-parity replicas, and served-window word tags
 * follow the exact structural wiring of frost_hart. Redirects and pipeline
 * stall/flush follow ooo_pipeline_control's structural relations.
 */
module if_prediction_walk_past_formal (
    input logic i_clk
);

  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned FetchLineBytes = 32;

  // anyconst-free-input-ok: the boot address is read only at reset
  (* anyconst *) logic [XLEN-2:0] boot_addr_hw;
  (* anyseq *) logic i_reset;
  (* anyseq *) logic raw_stall;
  (* anyseq *) logic raw_trap_taken;
  (* anyseq *) logic raw_mret_taken;
  (* anyseq *) logic [XLEN-2:0] raw_trap_target_hw;
  (* anyseq *) logic raw_fence_i_flush;
  (* anyseq *) logic [XLEN-2:0] raw_fence_i_target_hw;
  (* anyseq *) logic raw_branch_taken;
  (* anyseq *) logic raw_update_taken;
  (* anyseq *) logic raw_update_jump;
  (* anyseq *) logic raw_update_call;
  (* anyseq *) logic raw_update_return;
  (* anyseq *) logic [XLEN-2:0] raw_branch_target_hw;
  (* anyseq *) logic raw_pd_redirect;
  (* anyseq *) logic raw_pd_redirect_taken;
  (* anyseq *) logic [XLEN-2:0] raw_pd_redirect_target_hw;
`ifdef IF_FETCH_WIDTH_PROOF
  `define IF_FREE_PD_RAS
`endif
`ifdef IF_ENTRY_PROTECT_COVER
  `define IF_FREE_PD_RAS
`endif
`ifdef IF_FREE_PD_RAS
  (* anyseq *) logic raw_pd_redirect_ras_push;
  (* anyseq *) logic raw_pd_redirect_ras_pop;
  (* anyseq *) logic [XLEN-2:0] raw_pd_redirect_ras_link_hw;
`endif
  (* anyseq *) logic i_btb_invalidate;
  (* anyseq *) logic i_disable_branch_prediction;
  (* anyseq *) logic i_fetch_trap_hold;
  (* anyseq *) logic i_fetch_translation_active;
  (* anyseq *) logic i_fetch_priv_u;
  (* anyseq *) logic [riscv_pkg::AsidBits-1:0] i_fetch_asid;
  (* anyseq *) logic [1:0][63:0] fetch_instr;
  (* anyseq *) logic [1:0] fetch_bank;
  (* anyseq *) logic [1:0][XLEN-3:0] served_word;
  (* anyseq *) logic provider_q;
  (* anyseq *) logic raw_instr_valid;
  (* anyseq *) logic i_instr_word1_ready;
  (* anyseq *) logic i_instr_fault0;
  (* anyseq *) logic i_instr_fault0_page;
  (* anyseq *) logic i_instr_fault1;
  (* anyseq *) logic i_instr_fault1_page;

  logic f_init_reset_q = 1'b0;
  always_ff @(posedge i_clk) begin
    f_init_reset_q <= 1'b1;
`ifndef PREDICTOR_FETCH_CONTRACT
    if (!f_init_reset_q) assume (i_reset);
`endif
  end

  logic stall_q = 1'b0;
  logic pd_redirect_r = 1'b0;
  logic pd_redirect_taken_r = 1'b0;
  logic [XLEN-1:0] pd_redirect_target_r = '0;
`ifdef IF_FREE_PD_RAS
  logic pd_redirect_ras_push_r = 1'b0;
  logic pd_redirect_ras_pop_r = 1'b0;
  logic [XLEN-1:0] pd_redirect_ras_link_r = '0;
`endif
  logic i_instr_valid;
  riscv_pkg::pipeline_ctrl_t pipeline_ctrl;
  riscv_pkg::trap_ctrl_t trap_ctrl;
  riscv_pkg::from_ex_comb_t from_ex_comb;
  logic flush_all;
  logic fence_i_flush;
  logic [XLEN-1:0] fence_i_target;
  logic pd_redirect;
  logic pd_redirect_taken;
  logic [XLEN-1:0] pd_redirect_target;
  riscv_pkg::from_if_to_pd_t from_if_to_pd;
  riscv_pkg::from_if_to_pd_t from_if_to_pd_2;

  assign fence_i_flush  = raw_fence_i_flush && !i_reset;
  assign fence_i_target = {raw_fence_i_target_hw, 1'b0};

  // Decoupled fetch_provider receives constant-zero stall from cpu_ooo, so
  // valid windows from either provider may arrive on any cycle, including
  // immediately after a pipeline stall.
  assign i_instr_valid  = raw_instr_valid;

  always_comb begin
    trap_ctrl = '0;
    trap_ctrl.trap_taken = raw_trap_taken && !i_reset;
    trap_ctrl.mret_taken = raw_mret_taken && !raw_trap_taken && !i_reset;
    trap_ctrl.trap_target = {raw_trap_target_hw, 1'b0};

    from_ex_comb = '0;
    from_ex_comb.branch_taken = raw_branch_taken && !i_reset;
    from_ex_comb.btb_update_taken = raw_update_taken;
    from_ex_comb.btb_update_jump = raw_update_jump;
    from_ex_comb.btb_update_call = raw_update_call;
    from_ex_comb.btb_update_return = raw_update_return;
    from_ex_comb.branch_target_address = {raw_branch_target_hw, 1'b0};

    flush_all = trap_ctrl.trap_taken || trap_ctrl.mret_taken || fence_i_flush;

    pipeline_ctrl = '0;
    pipeline_ctrl.reset = i_reset;
    pipeline_ctrl.flush = flush_all || from_ex_comb.branch_taken;
    pipeline_ctrl.stall = raw_stall && !i_reset && !pipeline_ctrl.flush;
    pipeline_ctrl.stall_registered = stall_q;
    pipeline_ctrl.trap_taken_registered = trap_ctrl.trap_taken;
    pipeline_ctrl.mret_taken_registered = trap_ctrl.mret_taken;
  end

  // pd_stage registers its redirect outputs with enable !pipeline_ctrl.stall,
  // clearing on reset or flush and never firing two unstalled cycles in a row
  // or from a bubble packet (pd_stage.sv:656, 797-828).
  always_ff @(posedge i_clk) begin
    if (i_reset) begin
      stall_q <= 1'b0;
      pd_redirect_r <= 1'b0;
      pd_redirect_taken_r <= 1'b0;
      pd_redirect_target_r <= '0;
`ifdef IF_FREE_PD_RAS
      pd_redirect_ras_push_r <= 1'b0;
      pd_redirect_ras_pop_r  <= 1'b0;
      pd_redirect_ras_link_r <= '0;
`endif
    end else begin
      stall_q <= pipeline_ctrl.stall;
      if (pipeline_ctrl.flush) begin
        pd_redirect_r <= 1'b0;
      end else if (!pipeline_ctrl.stall) begin
        pd_redirect_r <= raw_pd_redirect && !pd_redirect_r && !from_if_to_pd.sel_nop;
        pd_redirect_taken_r <= raw_pd_redirect_taken;
        pd_redirect_target_r <= {raw_pd_redirect_target_hw, 1'b0};
`ifdef IF_FREE_PD_RAS
        pd_redirect_ras_push_r <= raw_pd_redirect_ras_push;
        pd_redirect_ras_pop_r  <= raw_pd_redirect_ras_pop;
        pd_redirect_ras_link_r <= {raw_pd_redirect_ras_link_hw, 1'b0};
`endif
      end
    end
  end

  assign pd_redirect = pd_redirect_r;
  assign pd_redirect_taken = pd_redirect_taken_r;
  assign pd_redirect_target = pd_redirect_target_r;
`ifdef IF_FREE_PD_RAS
  logic pd_redirect_ras_push;
  logic pd_redirect_ras_pop;
  logic [XLEN-1:0] pd_redirect_ras_link;
  assign pd_redirect_ras_push = pd_redirect_ras_push_r;
  assign pd_redirect_ras_pop  = pd_redirect_ras_pop_r;
  assign pd_redirect_ras_link = pd_redirect_ras_link_r;
`endif

  // Canonical sideband and parity replicas (matching frost_hart.sv).
  logic [1:0][riscv_pkg::ImemFetchSidebandWidth-1:0] fetch_sideband;
  logic [1:0][7:0] meta_canon;
  logic [1:0][7:0] fetch_metadata;
  logic [1:0][3:0] fetch_pairability;
  logic [1:0][1:0] fetch_slot2_valid;

  for (genvar p = 0; p < 2; p++) begin : gen_provider_sideband
    assign fetch_sideband[p] = {
      riscv_pkg::imem_make_sideband(fetch_instr[p][63:32]),
      riscv_pkg::imem_make_sideband(fetch_instr[p][31:0])
    };
    assign meta_canon[p] = {
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableNativeHi],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableCompressedHi],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedHi],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbIsCompressedLo],
      fetch_sideband[p][riscv_pkg::ImemSbPairableNativeHi],
      fetch_sideband[p][riscv_pkg::ImemSbPairableCompressedHi],
      fetch_sideband[p][riscv_pkg::ImemSbIsCompressedHi],
      fetch_sideband[p][riscv_pkg::ImemSbIsCompressedLo]
    };
    assign fetch_metadata[p] = fetch_bank[p] ? {meta_canon[p][3:0], meta_canon[p][7:4]} :
                                               meta_canon[p];
    assign fetch_slot2_valid[p] = fetch_bank[p] ? {
      fetch_sideband[p][riscv_pkg::ImemSbSlot2StartValidLo],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbSlot2StartValidLo]
    } : {
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbSlot2StartValidLo],
      fetch_sideband[p][riscv_pkg::ImemSbSlot2StartValidLo]
    };
    assign fetch_pairability[p] = fetch_bank[p] ? {
      fetch_sideband[p][riscv_pkg::ImemSbPairableNativeLo],
      fetch_sideband[p][riscv_pkg::ImemSbEvenLocalPairValid],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableNativeLo],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbEvenLocalPairValid]
    } : {
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbPairableNativeLo],
      fetch_sideband[p][riscv_pkg::ImemSidebandWidth+riscv_pkg::ImemSbEvenLocalPairValid],
      fetch_sideband[p][riscv_pkg::ImemSbPairableNativeLo],
      fetch_sideband[p][riscv_pkg::ImemSbEvenLocalPairValid]
    };
  end

  logic [63:0] bram_instr_by_parity;
  assign bram_instr_by_parity = fetch_bank[0] ? {fetch_instr[0][31:0], fetch_instr[0][63:32]} :
                                                fetch_instr[0];

  logic [4:1] restore_arm;
  logic [1:0] backing_hit, backing_return, backing_return_by_size;
  logic [1:0][riscv_pkg::PhysAddrBits-2:0] backing_target, backing_target_by_size;
  logic [XLEN-1:0] if_pc;
  logic fetch_replay_consume;
  logic fetch_need_word1;
  logic fetch_pa_valid;
  logic fetch_fault0;
  logic fetch_redirect;
  logic fetch_cached_retarget;
  logic tage_hist_push;

`ifdef PREDICTOR_FETCH_CONTRACT
  predictor_fetch_contract contract (
      .i_clk,
      .i_reset,
      .i_pd_redirect(pd_redirect),
      .i_restore_arm(restore_arm),
      .s1(from_if_to_pd),
      .s2(from_if_to_pd_2),
      .i_backing_hit(backing_hit),
      .i_backing_return(backing_return),
      .i_by_size_return(backing_return_by_size),
      .i_backing_target(backing_target),
      .i_by_size_target(backing_target_by_size)
  );
`endif

  if_stage #(
      .XLEN(XLEN),
`ifdef IF_TAGE_START_PROOF
      .TAGE_HALFWORD_KEY(1'b1),
`endif
      .FETCH_LINE_BYTES(FetchLineBytes)
  ) u_if_stage (
      .i_clk,
      .i_boot_addr({boot_addr_hw, 1'b0}),
      .i_from_ex_comb(from_ex_comb),
      .i_btb_early_update_active(1'b0),
      .i_btb_early_update_pc('0),
      .i_btb_early_update_taken(1'b0),
      .i_btb_late_update_pc('0),
      .i_btb_late_update_taken(1'b0),
      .i_instr(fetch_instr[provider_q]),
      .i_instr_low_by_parity(bram_instr_by_parity),
      .i_instr_high(fetch_instr[1]),
      .i_instr_window_high(provider_q),
      .i_instr_sideband(fetch_sideband[provider_q]),
      .i_instr_pc_metadata(meta_canon[provider_q]),
      .i_instr_pc_metadata_by_provider_parity({fetch_metadata[1], fetch_metadata[0]}),
      .i_pc_pairability_by_provider_parity({fetch_pairability[1], fetch_pairability[0]}),
      .i_slot2_start_valid_lo_by_provider_parity({fetch_slot2_valid[1], fetch_slot2_valid[0]}),
      .i_instr_pc_metadata_served_high(provider_q),
      .i_instr_bank_sel_r(fetch_bank[provider_q]),
      .i_served_word_low(served_word[0]),
      .i_served_last_word_low(served_word[0] + 1'b1),
      .i_served_prev_word_low(served_word[0] - 1'b1),
      .i_served_prev_word_valid_low(|served_word[0]),
      .i_served_word_high(served_word[1]),
      .i_served_last_word_high(served_word[1] + 1'b1),
      .i_served_prev_word_high(served_word[1] - 1'b1),
      .i_served_prev_word_valid_high(|served_word[1]),
      .i_instr_valid,
      .i_instr_word1_ready,
      .i_instr_fault0,
      .i_instr_fault0_page,
      .i_instr_fault1,
      .i_instr_fault1_page,
      .i_served_high(provider_q),
      .i_pipeline_ctrl(pipeline_ctrl),
      .i_trap_ctrl(trap_ctrl),
      .i_frontend_state_flush(pipeline_ctrl.flush),
      .i_flush_all(flush_all),
      .i_fence_i_flush(fence_i_flush),
      .i_fence_i_target(fence_i_target),
      .i_btb_invalidate,
      .i_debug_mode(1'b0),
      .i_disable_branch_prediction,
      .i_fetch_trap_hold,
      .i_dir_update_valid(1'b0),
      .i_dir_update_idx('0),
      .i_dir_update_taken(1'b0),
      .i_pd_redirect(pd_redirect),
      .i_pd_redirect_taken(pd_redirect_taken),
      .i_pd_redirect_target(pd_redirect_target),
`ifdef IF_FREE_PD_RAS
      .i_pd_redirect_ras_push(pd_redirect_ras_push),
      .i_pd_redirect_ras_pop(pd_redirect_ras_pop),
      .i_pd_redirect_ras_link(pd_redirect_ras_link),
`else
      .i_pd_redirect_ras_push(1'b0),
      .i_pd_redirect_ras_pop(1'b0),
      .i_pd_redirect_ras_link('0),
`endif
      .i_pd_backing_refresh(1'b0),
      .i_pd_backing_refresh_pc('0),
      .i_pd_accept(1'b0),
      .i_pd_redirect_slot2(1'b0),
      .i_pd_q_cond_branch(2'b00),
      .o_tage_base_taken(),
      .o_pc(if_pc),
      .o_fetch_replay_consume(fetch_replay_consume),
      .o_fetch_live_claim(),
      .o_fetch_need_word1(fetch_need_word1),
      .o_fetch_pa0(),
      .o_fetch_pa1(),
      .o_fetch_split_hint(),
      .o_fetch_pa_valid(fetch_pa_valid),
      .o_fetch_fault0(fetch_fault0),
      .o_fetch_fault0_page(),
      .o_fetch_fault1(),
      .o_fetch_fault1_page(),
      .o_fetch_line_after_ok(),
      .o_fetch_redirect(fetch_redirect),
      .o_fetch_cached_retarget(fetch_cached_retarget),
      .o_fetch_xret_retarget(),
      .o_fetch_pa_hold(),
      .o_fetch_pa_hold_copy(),
      .i_fetch_translation_active,
      .i_fetch_priv_u,
      .i_fetch_asid,
      .i_tlb_invalidate(1'b0),
      .i_tlb_flush('0),
      .o_walk_req_valid(),
      .i_walk_req_ready(1'b0),
      .o_walk_vpn(),
      .i_walk_resp_valid(1'b0),
      .i_walk_resp('0),
      .o_from_if_to_pd(from_if_to_pd),
      .o_from_if_to_pd_2(from_if_to_pd_2),
      .o_backing_hit(backing_hit),
      .o_backing_compressed(),
      .o_backing_return(backing_return),
      .o_backing_target(backing_target),
      .o_backing_slot2_return_by_size(backing_return_by_size),
      .o_backing_slot2_target_by_size(backing_target_by_size),
      .o_slot1_has_control_flow(),
      .o_slot1_is_indirect(),
      .o_width_events(),
      // Each predictor stub supplies independent responses. The walk-past
      // contract has no training source and does not consume the saved lookups.
      .i_itt_hist('0),
      .i_itt_train_valid(1'b0),
      .i_itt_train_lookup('0),
      .i_itt_train_bank(1'b0),
      .i_itt_train_target('0),
      .i_itt_train_mispredicted(1'b0),
      .o_itt_slot_lookup(),
      .o_itt_slot_lookup_2(),
      .o_itt_hit(),
      .o_itt_target(),
      .i_tage_hist('0),
      .i_tage_train_valid(1'b0),
      .i_tage_train_lookup('0),
      .i_tage_train_bank(1'b0),
      .i_tage_train_alt_taken(1'b0),
      .i_tage_train_taken(1'b0),
      .i_tage_train_mispredicted(1'b0),
      .o_tage_hist_push(tage_hist_push),
      .o_tage_hist_restore_arm(restore_arm),
      .o_tage_fetch_path_bits(),
      .o_tage_slot_valid(),
      .o_tage_slot_lookup(),
      .o_tage_slot_lookup_2(),
      .o_tage_lookup_hist()
  );

  // The MMU derives split-tier windows from its own registered PC.
  // Keep equality as an induction invariant even when fetch stalls.
  always_comb begin
    if (f_init_reset_q)
      p_translation_pc :
      assert ({u_if_stage.u_immu.i_pc, u_if_stage.pc_tage_lookup} ==
              {if_pc, if_pc[riscv_pkg::TageLookupHiBit:2]});
  end

`ifdef IF_FETCH_WIDTH_PROOF
  // Single-provider harness model of fetch_provider's request logic (ask_load /
  // retarget_now in fetch_provider.sv) driven directly by if_stage's output
  // ports, with zero new assumptions. Multi-provider provider_handoff is
  // omitted and provider valid is tied to i_instr_valid; safety against
  // uncertified replies is independently enforced for any provider behavior by
  // p_width_boundary_complete_certified. Whenever if_stage holds a complete
  // boundary request matching the modeled held ask without an imminent
  // retarget/reload, the modeled held-width register must already be set.
  logic [XLEN-1:0] f_prov_ask_q;
  logic [XLEN-1:0] f_prov_pc_prev_q;
  logic f_prov_accepted_prev_q;
  logic f_prov_pa_valid_q;
  logic f_prov_need_word1_q;
  logic f_prov_fault0_q;
  logic f_prov_past_valid = 1'b0;

  logic f_prov_retarget_now;
  logic f_prov_ask_load;
  assign f_prov_retarget_now =
      (!f_prov_accepted_prev_q && !fetch_replay_consume && (if_pc != f_prov_pc_prev_q)) ||
      fetch_cached_retarget ||
      (!i_instr_valid && f_prov_fault0_q && (if_pc != f_prov_ask_q));
  assign f_prov_ask_load = i_instr_valid || f_prov_retarget_now || !f_prov_pa_valid_q;

  always_ff @(posedge i_clk) begin
    f_prov_past_valid <= 1'b1;
    if (i_reset) begin
      f_prov_ask_q           <= '0;
      f_prov_pc_prev_q       <= '0;
      f_prov_accepted_prev_q <= 1'b0;
      f_prov_pa_valid_q      <= 1'b0;
      f_prov_need_word1_q    <= 1'b0;
      f_prov_fault0_q        <= 1'b0;
    end else begin
      f_prov_pc_prev_q       <= if_pc;
      f_prov_accepted_prev_q <= i_instr_valid;
      if (fence_i_flush) f_prov_pa_valid_q <= 1'b0;
      else if (f_prov_ask_load) f_prov_pa_valid_q <= fetch_pa_valid;
      if (f_prov_ask_load) begin
        f_prov_ask_q        <= if_pc;
        f_prov_need_word1_q <= fetch_need_word1;
        f_prov_fault0_q     <= fetch_fault0;
      end
    end

    if (f_prov_past_valid && !i_reset) begin
      // Every captured complete boundary request must have requested word 1
      // on the same cycle as its VA, PA and control metadata were sampled.
      if ($past(
              !i_reset && u_if_stage.f1_req_data_we
          ) && (&u_if_stage.f1_req_q.pc[4:2]) && !u_if_stage.f1_req_q.short_win) begin
        p_width_entry_boundary_need_word1 : assert ($past(fetch_need_word1));
      end
      p_width_even_dir_idx_inv :
      assert ((u_if_stage.pc_even_dir_idx ==
               (if_pc[riscv_pkg::BpDirIdxBits:3] +
                (riscv_pkg::BpDirIdxBits - 2)'(if_pc[2]))) &&
              (!u_if_stage.f1_req_valid_q ||
               (u_if_stage.f1_req_q.even_dir_idx ==
                (u_if_stage.f1_req_q.pc[riscv_pkg::BpDirIdxBits:3] +
                 (riscv_pkg::BpDirIdxBits - 2)'(u_if_stage.f1_req_q.pc[2])))) &&
              (!u_if_stage.collapsed_armed_q ||
               (u_if_stage.f1_req_q.btb_even_dir_idx ==
                (u_if_stage.f1_req_q.btb_target[riscv_pkg::BpDirIdxBits:3] +
                 (riscv_pkg::BpDirIdxBits - 2)'(u_if_stage.f1_req_q.btb_target[2])))) &&
              (!(u_if_stage.span_btb_valid_q ||
                 (u_if_stage.f1_req_valid_q &&
                  (u_if_stage.f1_req_q.span_tail || u_if_stage.f1_req_q.span_veto))) ||
               (u_if_stage.span_btb_pending_q.even_dir_idx ==
                (u_if_stage.span_btb_pending_q.target[riscv_pkg::BpDirIdxBits:3] +
                 (riscv_pkg::BpDirIdxBits - 2)'(u_if_stage.span_btb_pending_q.target[2])))));
      if (u_if_stage.f1_req_valid_q || u_if_stage.collapsed_armed_q) begin
        p_if_f1_short_win_at_line_end :
        assert (!u_if_stage.f1_req_q.short_win || (&u_if_stage.f1_req_q.pc[$clog2(
            FetchLineBytes
        )-1:2]));
        p_width_short_veto_inv :
        assert ((u_if_stage.f1_start_off_q == u_if_stage.f1_req_q.pc[1]) &&
                (!u_if_stage.f1_req_q.span_veto || u_if_stage.f1_req_q.btb_veto) &&
                (!u_if_stage.f1_req_q.btb_taken || (u_if_stage.f1_req_q.btb_pos != 2'd3) ||
                 u_if_stage.f1_req_q.btb_comp || u_if_stage.f1_req_q.btb_is_span) &&
                (!u_if_stage.f1_req_q.short_win ||
                 !(u_if_stage.f1_req_q.btb_pos[1] ||
                   ((u_if_stage.f1_req_q.btb_pos == 2'd1) && !u_if_stage.f1_req_q.btb_comp)) ||
                 u_if_stage.f1_req_q.btb_veto));
      end
      if (u_if_stage.f1_req_valid_q) begin
        p_if_f1_resteer_page_cross_exact :
        assert (u_if_stage.f1_resteer_page_cross == (&u_if_stage.f1_resteer_target[11:2]));
        p_width_inflight_prov_sync :
        assert (!fetch_cached_retarget &&
                (f_prov_accepted_prev_q || (if_pc == f_prov_pc_prev_q)) &&
                (((f_prov_ask_q == u_if_stage.f1_req_q.pc) && f_prov_pa_valid_q &&
                  (!(&u_if_stage.f1_req_q.pc[4:2]) || u_if_stage.f1_req_q.short_win ||
                   f_prov_need_word1_q)) ||
                 ((f_prov_ask_q == if_pc) && (if_pc != u_if_stage.f1_req_q.pc))));
      end
      if (u_if_stage.collapsed_armed_q) begin
        p_width_collapsed_tracks_pc :
        assert (!u_if_stage.f1_req_valid_q && (u_if_stage.f1_req_q.pc == if_pc) &&
                (u_if_stage.f1_req_q.short_win ==
                 ((&if_pc[4:2]) && u_if_stage.pc_realign_allowed)));
      end
      if (!u_if_stage.f1_req_valid_q && (&if_pc[4:2]) && !u_if_stage.pc_realign_allowed &&
          !i_instr_valid && !f_prov_retarget_now && f_prov_pa_valid_q &&
          (f_prov_ask_q == if_pc)) begin
        p_width_idle_boundary_need_word1 : assert (f_prov_need_word1_q);
      end
      if ((u_if_stage.f1_req_valid_q || u_if_stage.collapsed_armed_q) &&
          (&u_if_stage.f1_req_q.pc[4:2]) && !u_if_stage.f1_req_q.short_win &&
          !i_instr_valid && !f_prov_retarget_now && f_prov_pa_valid_q &&
          (f_prov_ask_q == u_if_stage.f1_req_q.pc)) begin
        p_width_provider_held_need_word1 : assert (f_prov_need_word1_q);
      end
      c_width_collapsed_boundary_retarget :
      cover (fetch_cached_retarget && !fetch_redirect && (&if_pc[4:2]) && fetch_need_word1 &&
             !f_prov_need_word1_q && !i_instr_valid && (f_prov_ask_q == if_pc));
      c_width_provider_held_need_word1 :
      cover ((u_if_stage.f1_req_valid_q || u_if_stage.collapsed_armed_q) &&
             (&u_if_stage.f1_req_q.pc[4:2]) && !u_if_stage.f1_req_q.short_win &&
             !i_instr_valid && !f_prov_retarget_now && f_prov_pa_valid_q &&
             (f_prov_ask_q == u_if_stage.f1_req_q.pc) && f_prov_need_word1_q);
    end
  end
`endif

`ifdef PREDICTOR_FETCH_CONTRACT
  `define FETCH_QUEUE_SOURCE_CHECKS
`endif
`ifdef FETCH_QUEUE_SOURCE_CHECKS
  // Relate the parcel bytes and their predecode sideband fields across every
  // occupied entry of the decoupled parcel queue.
  localparam int unsigned FParcelBits =
      16 + 4 + 2 + 5 + 3 + 23 + 2 + 2 + 3 + 3 + (riscv_pkg::PhysAddrBits - 1);

  function automatic logic parcel_sideband_ok(input logic [FParcelBits-1:0] raw);
    logic [15:0] hw;
    logic [riscv_pkg::ImemSidebandWidth-1:0] sb;
    logic control, permitted, can_reserve;
    begin
      hw = raw[FParcelBits-1-:16];
      sb = riscv_pkg::imem_make_sideband({16'h0, hw});
      control = hw[1:0] != 2'b11 ? riscv_pkg::imem_compressed_control(hw) :
          riscv_pkg::imem_native_control(hw[6:0]);
      // This projection sees a single parcel. The delivery check looks
      // at both halves and establishes the complete first instruction.
      permitted = riscv_pkg::PairBranchFallthrough &&
          (riscv_pkg::imem_cond_branch(hw) ||
           (raw[riscv_pkg::PhysAddrBits+2] && (hw[11:0] == 12'h06f || {hw[15:13], hw[1:0]} ==
                                               5'b10101 || hw == 16'h8082 || hw == 16'h8067)));
      can_reserve = hw[11:7] != 0 &&
          ((hw[1:0] == 2'b10 && hw[15:12] == 4'b1000 && hw[6:2] != 0) ||
           (hw[14:12] == 0 && (hw[6:0] == 7'h13 || hw[6:0] == 7'h33)));
      parcel_sideband_ok =
          (raw[FParcelBits-20] == control) &&
          (!raw[riscv_pkg::PhysAddrBits+2] || control) &&
          ((raw[FParcelBits-18] == (sb[riscv_pkg::ImemSbSlot2StartValidLo] && !control)) ||
           (!raw[FParcelBits-18] && can_reserve)) &&
          ((raw[FParcelBits-17] == sb[riscv_pkg::ImemSbAllowsSlot2AfterLo]) || permitted) &&
          (raw[FParcelBits-21-:2] == sb[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2]) &&
          (raw[FParcelBits-23-:5] == sb[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5]) &&
          (raw[FParcelBits-28-:3] == sb[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3]) &&
          (raw[FParcelBits-31-:23] == sb[riscv_pkg::ImemSbRvcExtraLoLsb+:23]);
    end
  endfunction

  // Derive slot 2's window and word independently of the ITTAGE mux.
  logic itt_second_word;
  logic itt_next_window;
  logic [1:0][riscv_pkg::IttAddrBits-2:0] itt_second_window;
  assign itt_second_word = u_if_stage.q_view_ctl[0][3] ? u_if_stage.view1.hw_in_win[1] :
                                                         u_if_stage.view2.hw_in_win[1];
  assign itt_next_window = u_if_stage.q_count_ge2 ? (u_if_stage.q_ring_last[0] ||
      (!u_if_stage.q_view_ctl[0][3] && u_if_stage.q_ring_last[1])) : u_if_stage.q_count_eq1;
  assign itt_second_window = itt_next_window ? u_if_stage.meta1.itt_target :
                                             u_if_stage.meta0.itt_target;
`ifdef PREDICTOR_FETCH_CONTRACT
  // Sidebands alone cannot establish that the upper half of a native
  // JALR is zero. Track that relation at all occupied physical entries,
  // including across bank and ring wrap. A paired return is pushed in
  // full. Its second parcel must stay in the ring as long as its first.
  // Pick a physical index on the initial reset edge and retain it.
  // The induction step must check the same slot as its hypothesis.
  // The choice affects no DUT state, input or assumption.
  (* anyseq *)logic [ 3:0] return_index;
  logic [ 3:0] watched_return;
  logic [15:0] return_ok;
  for (genvar k = 0; k < 16; k++) begin : gen_return
    localparam int Next = (k + 1) % 16;
    wire [FParcelBits:0] lo = u_if_stage.u_parcel_queue.ring_q[k%4][k/4];
    wire [FParcelBits:0] hi = u_if_stage.u_parcel_queue.ring_q[Next%4][Next/4];
    wire [3:0] distance = 4'(k) - u_if_stage.u_parcel_queue.head_q;
    wire [4:0] count = u_if_stage.u_parcel_queue.count_q;
    assign return_ok[k] = (5'(distance) >= count) || !lo[FParcelBits-17] ||
        lo[FParcelBits-1-:16] != 16'h8067 ||
        (5'(distance) + 5'd1 < count && hi[FParcelBits-1-:16] == 16'd0);
  end
`endif
  logic checked_edge = 1'b0;
`ifdef PREDICTOR_FETCH_CONTRACT
  always_ff @(posedge i_clk) begin
    if (!checked_edge) watched_return <= return_index;
  end
`endif
  logic [3:0][3:0] queue_slot_valid_q = '0;
  logic queue_source_ok;
  logic queue_sideband_ok;

  always_comb begin
    logic [3:0] q_head;
    logic [3:0] q_tail;
    logic [4:0] q_cnt;
    q_head = u_if_stage.u_parcel_queue.head_q;
    q_tail = u_if_stage.u_parcel_queue.tail_q;
    q_cnt = u_if_stage.u_parcel_queue.count_q;

    queue_source_ok = (q_cnt <= 5'd16) && (q_tail == (q_head + q_cnt[3:0])) &&
        (u_if_stage.u_parcel_queue.count_ge_q == {
           (q_cnt >= 5'd4), (q_cnt >= 5'd3), (q_cnt >= 5'd2), (q_cnt >= 5'd1)
         }) &&
        (u_if_stage.u_parcel_queue.count_eq1_q == (q_cnt == 5'd1));
    for (int b = 0; b < 4; b++) begin
      logic [1:0] wr_off;
      wr_off = 2'(b) - q_tail[1:0];
      queue_source_ok = queue_source_ok &&
          (u_if_stage.u_parcel_queue.rd_row_q[b] ==
           (q_head[3:2] + ((2'(b) < q_head[1:0]) ? 2'd1 : 2'd0))) &&
          (u_if_stage.u_parcel_queue.wr_row_q[b] ==
           (q_tail[3:2] + ((2'(b) < q_tail[1:0]) ? 2'd1 : 2'd0))) &&
          (u_if_stage.u_parcel_queue.bank_free_q[b] ==
           (5'(wr_off) < (5'd16 - q_cnt)));
    end
    queue_source_ok = queue_source_ok &&
        (u_if_stage.u_parcel_queue.q_thermo_q == ((16'h0001 << q_cnt) - 1'b1)) &&
        (u_if_stage.u_parcel_queue.q_low_oh_q == (4'b0001 << q_cnt));
    for (int b = 0; b < 4; b++) begin
      logic [2:0] occupied;
      occupied = '0;
      for (int k = 0; k < 16; k++) begin
        if (k < q_cnt && 2'(q_head + 4'(k)) == 2'(b)) occupied += 3'd1;
      end
      queue_source_ok = queue_source_ok &&
          (u_if_stage.u_parcel_queue.bank_cnt_q[b] == (5'b00001 << occupied));
    end
    for (int k = 0; k < 4; k++) begin
      logic [3:0] idx;
      logic [FParcelBits:0] entry;
      logic [5:0] control;
      idx = q_head + 4'(k);
      entry = u_if_stage.u_parcel_queue.ring_q[idx[1:0]][idx[3:2]];
      control = {
        entry[FParcelBits-20],
        entry[FParcelBits-16+:2] != 2'b11,
        entry[riscv_pkg::PhysAddrBits+5],
        entry[FParcelBits-17],
        entry[FParcelBits-18],
        entry[FParcelBits]
      };
      if (k < q_cnt)
        queue_source_ok = queue_source_ok && (u_if_stage.u_parcel_queue.head_ctl_q[k] == control);
    end
    for (int k = 0; k < 16; k++) begin
      logic [3:0] idx;
      idx = q_head + 4'(k);
      if (5'(k) < q_cnt) begin
        queue_source_ok = queue_source_ok && queue_slot_valid_q[idx[1:0]][idx[3:2]];
      end
    end

    queue_sideband_ok = 1'b1;
    for (int b = 0; b < 4; b++) begin
      for (int r = 0; r < 4; r++) begin
        if (queue_slot_valid_q[b][r]) begin
          queue_sideband_ok = queue_sideband_ok &&
              parcel_sideband_ok(u_if_stage.u_parcel_queue.ring_q[b][r][FParcelBits-1:0]);
        end
      end
    end
  end

  always @(posedge i_clk) begin
    checked_edge <= 1'b1;
    if (i_reset || u_if_stage.pqueue_flush) begin
      queue_slot_valid_q <= '0;
    end else begin
      for (int b = 0; b < 4; b++) begin
        if (u_if_stage.u_parcel_queue.bank_we[b]) begin
          queue_slot_valid_q[b][u_if_stage.u_parcel_queue.wr_row_q[b]] <= 1'b1;
        end
      end
    end
    if (checked_edge) begin
`ifdef PREDICTOR_FETCH_CONTRACT
      // Follow both full targets from arbitrary bank responses through
      // the stall register and the PC-dependent word and slot selections.
      p_itt_hold :
      assert (u_if_stage.f1_pred_hold_q.itt_target == ($past(
          u_if_stage.f1_pred_fresh_q
      ) ? $past(
          u_if_stage.u_ittage_predictor.f_target
      ) : $past(
          u_if_stage.f1_pred_hold_q.itt_target
      )));
      p_queue_returns : assert (&return_ok);
      // A launch needs fewer than eight queued parcels. A concurrent
      // response can add four. The reserved window must still fit if it
      // arrives after a stall and no instructions have drained.
      p_return_headroom :
      assert ((u_if_stage.q_stop_fetch || u_if_stage.u_parcel_queue.count_q <= 5'd7) &&
              (!u_if_stage.f1_req_valid_q || u_if_stage.u_parcel_queue.count_q <= 5'd11) &&
              u_if_stage.u_parcel_queue.count_q <= 5'd15);
      p_return_at_index :
      assert (return_ok[watched_return] && ($past(
          checked_edge
      ) ? $stable(
          watched_return
      ) : watched_return == $past(
          return_index
      )));
      p_itt_banks :
      assert ({u_if_stage.f1_push_meta.itt_target[!u_if_stage.f1_win_pc[2]],
               u_if_stage.f1_push_meta.itt_target[u_if_stage.f1_win_pc[2]]} ==
              (u_if_stage.f1_pred_fresh_q ? u_if_stage.u_ittage_predictor.f_target :
                                            u_if_stage.f1_pred_hold_q.itt_target));
      p_itt_s1 :
      assert ((u_if_stage.view0.hw_in_win[1] ||
               u_if_stage.o_itt_target[0] == u_if_stage.meta0.itt_target[0]) &&
              (!u_if_stage.view0.hw_in_win[1] ||
               u_if_stage.o_itt_target[0] == u_if_stage.meta0.itt_target[1]));
      p_itt_s2 :
      assert ((itt_second_word || u_if_stage.o_itt_target[1] == itt_second_window[0]) &&
              (!itt_second_word || u_if_stage.o_itt_target[1] == itt_second_window[1]));
`endif
      p_queue_source_on_use : assert (queue_source_ok);
      p_queue_sideband : assert (queue_sideband_ok);
      c_queued_compressed :
      cover (!from_if_to_pd.sel_nop && !from_if_to_pd.fetch_fault &&
             (u_if_stage.u_parcel_queue.count_q != '0) && (from_if_to_pd.raw_parcel[1:0] != 2'b11));
      c_bypass_compressed :
      cover (!from_if_to_pd.sel_nop && !from_if_to_pd.fetch_fault &&
             (u_if_stage.u_parcel_queue.count_q == '0) && (from_if_to_pd.raw_parcel[1:0] != 2'b11));
      c_backing_hit_near_region_boundary :
      cover (backing_hit[1] && (&from_if_to_pd.program_counter[riscv_pkg::PhysAddrBits-1:3]));
    end
  end
`endif

`ifdef IF_WALK_PAST_LEMMAS
  // Track the target of the latest accepted non-spanning taken window through
  // the next F1 request, including a collapsed lead and a retry.
  logic [XLEN-2:0] walk_previous_target_q;
  logic walk_has_request;
  assign walk_has_request = u_if_stage.f1_req_valid_q || u_if_stage.collapsed_armed_q;

  always_ff @(posedge i_clk) begin
    if (u_if_stage.f1_push_valid && u_if_stage.f1_push_taken) begin
      walk_previous_target_q <= u_if_stage.f1_push_meta.btb_target_hi;
    end
  end

  always_comb begin
    if (u_if_stage.f_wp_past_valid) begin
      p_walk_request_kind : assert (!u_if_stage.f1_req_valid_q || !u_if_stage.collapsed_armed_q);
      if (u_if_stage.collapsed_armed_q) begin
        p_walk_collapsed_pc : assert (u_if_stage.f1_win_pc == u_if_stage.pc);
      end
      if (walk_has_request) begin
        p_walk_request_offset : assert (u_if_stage.f1_start_off == u_if_stage.f1_win_pc[1]);
      end
      if (u_if_stage.f1_req_valid_q && u_if_stage.f1_req_q.btb_taken &&
          !u_if_stage.f1_req_q.btb_is_span) begin
        p_walk_inflight_target :
        assert (!u_if_stage.span_btb_valid_q &&
                u_if_stage.pc[XLEN-1:1] == u_if_stage.f1_src_btb_target[XLEN-1:1]);
      end
      if (u_if_stage.next_is_target_q) begin
        p_walk_request_target :
        assert ((walk_has_request ? u_if_stage.f1_win_pc[XLEN-1:1] :
                                    u_if_stage.pc[XLEN-1:1]) == walk_previous_target_q);
      end
      if (!i_reset && !u_if_stage.pqueue_flush && u_if_stage.next_is_target_q &&
          u_if_stage.f1_push_valid) begin
        p_walk_incoming_target :
        assert ({u_if_stage.f1_push_meta.word0_pc, u_if_stage.f1_start_off} ==
                walk_previous_target_q);
      end

      // A word-1 prediction in a short request needs a width certificate,
      // and only a native instruction in the final halfword can span.
      if (u_if_stage.f1_req_q.short_win &&
          (u_if_stage.f1_src_btb_pos[1] ||
           (u_if_stage.f1_src_btb_pos == 2'd1 && !u_if_stage.f1_src_btb_comp))) begin
        p_walk_short_veto : assert (u_if_stage.f1_req_q.btb_veto || !u_if_stage.f1_req_q.btb_taken);
      end
      if (u_if_stage.f1_req_q.btb_taken) begin
        p_walk_span_kind :
        assert (u_if_stage.f1_src_btb_is_span ==
                (u_if_stage.f1_src_btb_pos == 2'd3 && !u_if_stage.f1_src_btb_comp));
      end
      if (u_if_stage.f1_push_valid && u_if_stage.f1_push_taken) begin
        p_walk_taken_count :
        assert (u_if_stage.f1_push_count > 3'd0 &&
                u_if_stage.f1_push_count <= u_if_stage.f1_push_count_notaken);
      end
    end
  end

  // The metadata record starts with the two word PCs and the predicted
  // target. The remaining fields are the RAS checkpoint and predictor data.
  localparam int unsigned WalkTageBits = riscv_pkg::TageLookupBits +
      (riscv_pkg::TageHalfwordKey ? riscv_pkg::TageMatchBits : 0);
  localparam int unsigned WalkMetaBits =
      2 * (XLEN - 2) + (XLEN - 1) + 2 * riscv_pkg::RasPtrBits + 1 + XLEN + 2 +
      2 * WalkTageBits +
      2 * riscv_pkg::IttLookupBits + 2 + 2 * (riscv_pkg::IttAddrBits - 1) +
      riscv_pkg::TageHistBits + riscv_pkg::BpDirIdxBits - 2 + 6;

  logic [2:0] walk_meta_head, walk_meta_tail;
  logic [8:0] walk_meta_count_hot;
  logic [7:0] walk_meta_write;
  logic [7:0] walk_link_q;
  logic [7:0] walk_first_half_q;
  logic [7:0][XLEN-3:0] walk_meta_word;
  logic [7:0][XLEN-2:0] walk_meta_target;
  logic walk_bypass_next;
  assign walk_meta_head = u_if_stage.u_parcel_queue.meta_head_q;
  assign walk_meta_tail = u_if_stage.u_parcel_queue.meta_tail_q;
  assign walk_meta_count_hot = u_if_stage.u_parcel_queue.meta_count_hot_q;
  assign walk_bypass_next = walk_meta_count_hot[0] || walk_meta_count_hot[1];

  // A metadata write after a taken push links adjacent records. A write to
  // the predecessor clears its link before that physical entry can be reused.
  for (genvar m = 0; m < 8; m++) begin : gen_walk_meta
    localparam int unsigned Next = (m + 1) % 8;
    logic [WalkMetaBits-1:0] record;
    assign record = u_if_stage.u_parcel_queue.gen_meta_bank[m%2].u_meta_ram.ram[m/2];
    assign walk_meta_word[m] = record[WalkMetaBits-1-:(XLEN-2)];
    assign walk_meta_target[m] = record[WalkMetaBits-1-2*(XLEN-2)-:(XLEN-1)];
    assign walk_meta_write[m] =
        u_if_stage.u_parcel_queue.meta_we_q[m%2] && walk_meta_tail[2:1] == 2'(m/2);
    always_ff @(posedge i_clk) begin
      if (walk_meta_write[m]) walk_first_half_q[m] <= u_if_stage.f1_start_off;
      if (i_reset || u_if_stage.pqueue_flush || walk_meta_write[m]) begin
        walk_link_q[m] <= 1'b0;
      end else if (walk_meta_write[Next]) begin
        walk_link_q[m] <= u_if_stage.f1_push_valid && u_if_stage.next_is_target_q;
      end
    end
    always_comb begin
      if (u_if_stage.f_wp_past_valid && walk_link_q[m]) begin
        p_walk_link_target :
        assert (walk_meta_target[m] == {walk_meta_word[Next], walk_first_half_q[Next]});
      end
    end
  end

  // Track each parcel's physical metadata owner and whether the parcel
  // begins its window. The distance from the metadata head advances by one
  // at an end marker, including when either ring wraps.
  logic [7:0] walk_meta_taken_q;
  logic [15:0][2:0] walk_tag_q;
  logic [15:0] walk_window_first_q;
  logic [15:0] walk_window_end;
  logic [15:0] walk_parcel_half;
  logic [15:0] walk_tag_ok, walk_next_tag_ok;
  logic [7:0] walk_meta_link_ok;
  logic walk_meta_layout_ok;
  logic walk_tail_kind_ok;
  logic walk_full_port_ok;
  logic walk_all_tags_ok;
  logic walk_step_started_q = 1'b0;
  logic [3:0] walk_count_meta, walk_head_parcel, walk_tail_parcel;
  logic [4:0] walk_count_parcel;
  assign walk_count_meta   = u_if_stage.u_parcel_queue.meta_count_q;
  assign walk_head_parcel  = u_if_stage.u_parcel_queue.head_q;
  assign walk_tail_parcel  = u_if_stage.u_parcel_queue.tail_q;
  assign walk_count_parcel = u_if_stage.u_parcel_queue.count_q;

  for (genvar w = 0; w < 8; w++) begin : gen_walk_tagged_meta
    wire [2:0] position_in_meta = 3'(w) - walk_meta_head;
    always_ff @(posedge i_clk) begin
      if (walk_meta_write[w]) walk_meta_taken_q[w] <= u_if_stage.f1_push_taken;
    end
    assign walk_meta_link_ok[w] = 4'(position_in_meta) + 4'd1 >= walk_count_meta ||
        !walk_meta_taken_q[w] || walk_link_q[w];
  end

  for (genvar r = 0; r < 16; r++) begin : gen_walk_tagged_parcel
    localparam int unsigned Next = (r + 1) % 16;
    wire [1:0] write_offset = 2'(r) - walk_tail_parcel[1:0];
    wire [3:0] parcel_distance = 4'(r) - walk_head_parcel;
    wire [2:0] meta_distance = walk_tag_q[r] - walk_meta_head;
    wire [2:0] next_meta_distance = walk_tag_q[Next] - walk_meta_head;
    wire [FParcelBits:0] record = u_if_stage.u_parcel_queue.ring_q[r%4][r/4];
    wire raw_comp = record[FParcelBits-16+:2] != 2'b11;
    wire raw_taken = record[riscv_pkg::PhysAddrBits+2];
    assign walk_window_end[r]  = record[FParcelBits];
    assign walk_parcel_half[r] = record[FParcelBits-55];
    always_ff @(posedge i_clk) begin
      if (u_if_stage.u_parcel_queue.bank_we[r%4] &&
          u_if_stage.u_parcel_queue.wr_row_q[r%4] == 2'(r/4)) begin
        walk_tag_q[r] <= walk_meta_tail;
        walk_window_first_q[r] <= write_offset == 0;
      end
    end
    assign walk_tag_ok[r] = 5'(parcel_distance) >= walk_count_parcel ||
        (4'(meta_distance) < walk_count_meta &&
         (!walk_window_first_q[r] || walk_parcel_half[r] == walk_first_half_q[walk_tag_q[r]]) &&
         (!raw_taken || walk_meta_taken_q[walk_tag_q[r]] || (!raw_comp && walk_window_end[r])));
    assign walk_next_tag_ok[r] = 5'(parcel_distance) + 5'd1 >= walk_count_parcel ||
        (4'(next_meta_distance) == 4'(meta_distance) + 4'(walk_window_end[r]) &&
         walk_window_first_q[Next] == walk_window_end[r]);
  end

  assign walk_meta_layout_ok = walk_count_meta <= 4'd8 &&
      walk_meta_count_hot == (9'd1 << walk_count_meta) &&
      walk_meta_tail == walk_meta_head + walk_count_meta[2:0] &&
      (walk_count_parcel == 0) == (walk_count_meta == 0) &&
      (walk_count_parcel == 0 ||
       (walk_window_end[walk_tail_parcel - 4'd1] &&
        walk_tag_q[walk_head_parcel] == walk_meta_head &&
        walk_tag_q[walk_tail_parcel - 4'd1] == walk_meta_tail - 3'd1));
  assign walk_tail_kind_ok = walk_count_meta == 0 || !walk_meta_taken_q[walk_meta_tail - 3'd1] ||
      u_if_stage.next_is_target_q;
  assign walk_full_port_ok = !walk_meta_count_hot[8] || walk_meta_write == '0;
  assign walk_all_tags_ok = walk_meta_layout_ok && walk_tail_kind_ok && walk_full_port_ok &&
      (&walk_tag_ok) && (&walk_next_tag_ok) && (&walk_meta_link_ok);

  always_comb begin
    if (u_if_stage.f_wp_past_valid) begin
      p_walk_queue_state : assert (walk_all_tags_ok);
    end
  end

  always_ff @(posedge i_clk) begin
    walk_step_started_q <= 1'b1;
    if (walk_step_started_q && $past(i_reset || u_if_stage.pqueue_flush)) begin
      p_walk_step_reset : assert (walk_all_tags_ok);
    end
    if (walk_step_started_q && $past(u_if_stage.f_wp_past_valid && walk_all_tags_ok)) begin
      p_walk_step_layout : assert (walk_meta_layout_ok && walk_tail_kind_ok && walk_full_port_ok);
      p_walk_step_tag : assert (&walk_tag_ok);
      p_walk_step_adjacent : assert (&walk_next_tag_ok);
      p_walk_step_link : assert (&walk_meta_link_ok);
    end
  end
  logic walk_ring_boundary;
  logic [2:0] walk_arrival_end;
  assign walk_ring_boundary = u_if_stage.q_count_ge[0] && u_if_stage.s1_p.btb_taken &&
      (u_if_stage.s1_comp ? (u_if_stage.q_ring_last[0] && u_if_stage.q_avail_ge[1]) :
       (!u_if_stage.q_ring_last[0] && u_if_stage.q_ring_last[1] && u_if_stage.q_avail_ge[2]));
  assign walk_arrival_end = 3'(u_if_stage.f1_start_off) + u_if_stage.f1_push_count;

  // The queue-only ownership check uses the position and taken marker of
  // each pushed parcel. A spanning prediction leaves its native start at
  // the end of the window. A non-spanning prediction pushes its last parcel.
  for (genvar p = 0; p < 4; p++) begin : gen_walk_push
    wire [FParcelBits-1:0] raw = u_if_stage.f1_push_parcels[p];
    wire compressed = raw[FParcelBits-16+:2] != 2'b11;
    wire taken = raw[riscv_pkg::PhysAddrBits+2];
    always_comb begin
      if (u_if_stage.f_wp_past_valid && !i_reset && !u_if_stage.pqueue_flush &&
          u_if_stage.f1_push_valid && 3'(p) >= 3'(u_if_stage.f1_start_off) &&
          3'(p) < walk_arrival_end) begin
        p_walk_push_parcel :
        assert (raw[FParcelBits-54-:2] == 2'(p) &&
                (!taken || (u_if_stage.f1_push_taken ?
                  (walk_arrival_end == 3'(p + 1) + 3'(!compressed)) :
                  (p == 3 && !compressed))));
      end
    end
  end

  always_comb begin
    if (u_if_stage.f_wp_past_valid) begin
      p_walk_write_port :
      assert ((walk_meta_write == '0 || walk_meta_write == (8'd1 << walk_meta_tail)) &&
              (i_reset || u_if_stage.pqueue_flush || !u_if_stage.f1_push_valid ||
               walk_meta_write == (8'd1 << walk_meta_tail)));
      p_walk_meta_even :
      assert (u_if_stage.u_parcel_queue.meta_head_even_idx_q ==
              walk_meta_head[2:1] + 2'(walk_meta_head[0]));
      if (u_if_stage.next_is_target_q) begin
        p_walk_latest_target :
        assert (walk_meta_target[walk_meta_tail-3'd1] == walk_previous_target_q);
      end
      if (!i_reset && !u_if_stage.pqueue_flush) begin
        p_walk_pop_mask :
        assert ($onehot(u_if_stage.q_drain_hot_p) && $onehot(u_if_stage.q_drain_hot_np));
        p_walk_safe_drain :
        assert (5'(u_if_stage.q_pop_count) <=
                5'(u_if_stage.u_parcel_queue.count_q) +
                    (u_if_stage.f1_push_valid ? 5'(u_if_stage.f1_push_count) : 5'd0));
        if (u_if_stage.f1_push_valid) begin
          p_walk_push_space :
          assert (u_if_stage.f1_push_count >= 3'd1 &&
                  u_if_stage.f1_push_count <= (u_if_stage.f1_start_off ? 3'd3 : 3'd4) &&
                  u_if_stage.u_parcel_queue.count_q + 5'(u_if_stage.f1_push_count) <= 5'd16);
        end

        if (walk_ring_boundary) begin
          p_walk_boundary_owner :
          assert (!walk_meta_count_hot[0] &&
                  (walk_bypass_next ?
                   (walk_meta_head == walk_meta_tail - 3'd1 && u_if_stage.next_is_target_q &&
                    u_if_stage.f1_push_valid &&
                    u_if_stage.s2_p.hw_in_win[0] == u_if_stage.f1_start_off) :
                   (walk_link_q[walk_meta_head] &&
                    u_if_stage.s2_p.hw_in_win[0] == walk_first_half_q[walk_meta_head + 3'd1])));
        end
      end
      if (!i_reset && !from_if_to_pd_2.sel_nop && from_if_to_pd.btb_predicted_taken) begin
        p_walk_pair_geometry :
        assert (walk_ring_boundary && u_if_stage.s2_uses_meta1 && !u_if_stage.s2_p.hw_in_win[1]);
        p_walk_pair_target :
        assert (from_if_to_pd.btb_predicted_target ==
                {u_if_stage.s2_m.word0_pc, u_if_stage.s2_p.hw_in_win[0], 1'b0});
      end
    end
  end
`endif

`ifdef IF_ENTRY_PROTECT_COVER
  // Cover each new entry-width protection rule with PD RAS push/pop free,
  // constraining sibling disjuncts false so each cover witnesses the exact
  // rule and its registered effect on pc_realign_allowed on the next cycle.
  logic f_prot_past_valid = 1'b0;
  logic f_early_tgt_line_end;
  assign f_early_tgt_line_end = u_if_stage.span_btb_valid_q ?
      (&u_if_stage.span_btb_pending_q.target[4:2]) : (&u_if_stage.f1_req_q.btb_target[4:2]);

  logic f_f0_cached_weak_ret_interior_fire;
  logic f_early_cached_weak_ret_interior_fire;
  logic f_pd_cross_tier_bare_call_fire;
  logic f_pd_cached_to_cached_bare_call_fire;
  logic f_pd_cross_tier_translated_call_fire;
  logic f_pd_uncached_to_uncached_bare_call_fire;

  assign f_f0_cached_weak_ret_interior_fire =
      u_if_stage.pc_update_en && u_if_stage.pc_controller_inst.use_f0_btb &&
      u_if_stage.pc_is_cached && u_if_stage.btb_is_jump && u_if_stage.btb_is_return_raw &&
      !u_if_stage.call_recovery_q && !u_if_stage.btb_strong && !u_if_stage.fetch_miss_active_q &&
      !(&u_if_stage.f0_btb_eff_target[4:2]) && u_if_stage.f0_entry_protect;

  assign f_early_cached_weak_ret_interior_fire =
      u_if_stage.pc_update_en && !u_if_stage.pc_controller_inst.use_pd_redir &&
      !u_if_stage.pc_controller_inst.use_f0_btb && !u_if_stage.pc_controller_inst.early_recovery &&
      (u_if_stage.pc_controller_inst.span_btb_fire ||
       u_if_stage.pc_controller_inst.collapsed_taken) &&
      u_if_stage.pc_is_cached && u_if_stage.early_pred_jump && u_if_stage.early_pred_ret &&
      !u_if_stage.call_recovery_q && !u_if_stage.early_pred_strong &&
      !u_if_stage.fetch_miss_active_q && !f_early_tgt_line_end && u_if_stage.early_entry_protect;

  assign f_pd_cross_tier_bare_call_fire =
      u_if_stage.pc_update_en && u_if_stage.pc_controller_inst.use_pd_redir &&
      pd_redirect_ras_push && !pd_redirect_ras_pop &&
      !u_if_stage.pc_is_cached && !i_fetch_translation_active &&
      u_if_stage.pd_redirect_target_cached && riscv_pkg::pma_cached_ok(
      pd_redirect_target
  ) && (&pd_redirect_target[4:2]) && u_if_stage.pd_redirect_protect;

  assign f_pd_cached_to_cached_bare_call_fire =
      u_if_stage.pc_update_en && u_if_stage.pc_controller_inst.use_pd_redir &&
      pd_redirect_ras_push && !pd_redirect_ras_pop &&
      u_if_stage.pc_is_cached && !i_fetch_translation_active &&
      u_if_stage.pd_redirect_target_cached && !u_if_stage.pd_redirect_protect;

  assign f_pd_cross_tier_translated_call_fire =
      u_if_stage.pc_update_en && u_if_stage.pc_controller_inst.use_pd_redir &&
      pd_redirect_ras_push && !pd_redirect_ras_pop &&
      !u_if_stage.pc_is_cached && i_fetch_translation_active &&
      u_if_stage.pd_redirect_target_cached && !u_if_stage.pd_redirect_protect;

  assign f_pd_uncached_to_uncached_bare_call_fire =
      u_if_stage.pc_update_en && u_if_stage.pc_controller_inst.use_pd_redir &&
      pd_redirect_ras_push && !pd_redirect_ras_pop &&
      !u_if_stage.pc_is_cached && !i_fetch_translation_active &&
      !u_if_stage.pd_redirect_target_cached && !u_if_stage.pd_redirect_protect;

  always_ff @(posedge i_clk) begin
    f_prot_past_valid <= 1'b1;
    if (f_prot_past_valid && !i_reset) begin
      c_protect_f0_cached_weak_ret_interior :
      cover ($past(
          !i_reset && f_f0_cached_weak_ret_interior_fire
      ) && !u_if_stage.pc_realign_allowed);
      c_protect_early_cached_weak_ret_interior :
      cover ($past(
          !i_reset && f_early_cached_weak_ret_interior_fire
      ) && !u_if_stage.pc_realign_allowed);
      c_protect_pd_cross_tier_bare_call :
      cover ($past(
          !i_reset && f_pd_cross_tier_bare_call_fire
      ) && !u_if_stage.pc_realign_allowed && fetch_need_word1);
      c_realign_pd_cached_to_cached_bare_call :
      cover ($past(
          !i_reset && f_pd_cached_to_cached_bare_call_fire
      ) && u_if_stage.pc_realign_allowed);
      c_realign_pd_cross_tier_translated_call :
      cover ($past(
          !i_reset && f_pd_cross_tier_translated_call_fire
      ) && u_if_stage.pc_realign_allowed);
      c_realign_pd_uncached_to_uncached_bare_call :
      cover ($past(
          !i_reset && f_pd_uncached_to_uncached_bare_call_fire
      ) && u_if_stage.pc_realign_allowed);
    end
  end
`endif

  `undef IF_FREE_PD_RAS
  `undef FETCH_QUEUE_SOURCE_CHECKS
endmodule : if_prediction_walk_past_formal

module fetch_btb_2w #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned BTB_INDEX_BITS = 8,
    parameter int unsigned BIM_BITS = riscv_pkg::BpDirIdxBits
) (
    input  logic                      i_clk,
    input  logic                      i_rst,
    input  logic [          XLEN-1:0] i_pc,
    input  logic [BTB_INDEX_BITS-2:0] i_pc_even_idx,
    input  logic                      i_fetch_translation_active,
    input  logic                      i_pc_is_cached,
    input  logic                      i_ras_nonempty,
    input  logic                      i_ras_top_is_cached,
    input  logic [          XLEN-1:0] i_ras_top,
    input  logic                      i_ras_page_cross,
    input  logic [      BIM_BITS-3:0] i_ras_even_dir_idx,
    input  logic [      BIM_BITS-3:0] i_pc_even_dir_idx = '0,
    input  logic [              23:0] i_ghr_hist_lo = '0,
    output logic [      BIM_BITS-3:0] o_ghr_idx_fold,
    output logic [               5:0] o_ghr_tag_fold,
    input  logic                      i_ghr_train_valid = 1'b0,
    input  logic [      BIM_BITS+6:1] i_ghr_train_pc = '0,
    input  logic [      BIM_BITS-3:0] i_ghr_train_idx_fold = '0,
    input  logic [               5:0] i_ghr_train_tag_fold = '0,
    input  logic                      i_ghr_train_taken = 1'b0,
    input  logic                      i_ghr_train_alloc = 1'b0,
    output logic                      o_taken,
    output logic                      o_taken_steer,
    output logic [               1:0] o_taken_pos,
    output logic [          XLEN-1:0] o_target,
    output logic                      o_target_page_cross,
    output logic [      BIM_BITS-3:0] o_target_even_dir_idx,
    output logic                      o_compressed,
    output logic                      o_is_call,
    output logic                      o_is_return,
    output logic                      o_is_call_raw,
    output logic                      o_is_return_raw,
    output logic                      o_is_jump,
    output logic                      o_strong,
    output logic                      o_base_taken,
    output logic [               1:0] o_base_pos,
    output logic                      o_base_compressed,
    output logic                      o_target_halfword,
    output logic                      o_is_span,
    output logic                      o_need_word1,
    output logic                      o_target_is_cached,
    output logic                      o_w0_hit,
    output logic                      o_w1_hit,
    output logic                      o_w0_taken,
    output logic                      o_w0_sel,
    output logic [          XLEN-1:0] o_w1_target,
    output logic [      BIM_BITS-3:0] o_w1_even_dir_idx,
    output logic                      o_w1_is_call,
    output logic                      o_w1_is_return,
    output logic                      o_w1_is_jump,
    output logic                      o_w1_strong,
    output logic                      o_w0_link_inc,
    output logic                      o_w1_link_inc,
    output logic                      o_w0_link_hw,
    output logic                      o_w1_link_hw,
    input  logic                      i_update,
    input  logic [          XLEN-1:0] i_update_pc,
    input  logic [          XLEN-1:0] i_update_target,
    input  logic                      i_update_taken,
    input  logic                      i_update_compressed,
    input  logic                      i_update_call,
    input  logic                      i_update_return,
    input  logic                      i_update_jump,
    input  logic                      i_early_update_active,
    input  logic [          XLEN-1:0] i_early_update_pc,
    input  logic                      i_early_update_taken,
    input  logic [          XLEN-1:0] i_late_update_pc,
    input  logic                      i_late_update_taken,
    input  logic                      i_late_update_keep_count,
    input  logic                      i_invalidate_all
);
  (* anyseq *) logic f_taken, f_comp, f_call, f_ret, f_tgt_cached, f_w0, f_w1;
  (* anyseq *) logic [1:0] f_pos, f_base_pos;
  (* anyseq *) logic f_base_comp;
  (* anyseq *) logic f_jump, f_strong, f_base_taken, f_tgt_halfword;
  (* anyseq *) logic [BIM_BITS-3:0] f_ghr_idx_fold;
  (* anyseq *) logic [5:0] f_ghr_tag_fold;
  assign o_is_jump         = f_jump;
  assign o_strong          = f_strong;
  assign o_base_taken      = f_base_taken;
  assign o_base_pos        = f_base_pos;
  assign o_base_compressed = f_base_comp;
  assign o_target_halfword = f_tgt_halfword;
  assign o_ghr_idx_fold    = f_ghr_idx_fold;
  assign o_ghr_tag_fold    = f_ghr_tag_fold;
  (* anyseq *) logic [XLEN-2:0] f_target_hw;

  logic [XLEN-1:0] eff_target;
  logic eff_cached;
  logic same_tier;
  assign eff_target            = (f_ret && i_ras_nonempty) ? i_ras_top : {f_target_hw, 1'b0};
  assign eff_cached            = (f_ret && i_ras_nonempty) ? i_ras_top_is_cached : f_tgt_cached;
  assign same_tier             = i_fetch_translation_active || (eff_cached == i_pc_is_cached);

  assign o_taken               = f_taken && same_tier;
  assign o_is_span             = o_taken && (f_pos == 2'd3) && !f_comp;
  assign o_taken_steer         = o_taken && !o_is_span;
  assign o_taken_pos           = f_pos;
  assign o_target              = eff_target;
  assign o_target_page_cross   = &eff_target[11:2];
  assign o_target_even_dir_idx = eff_target[BIM_BITS:3] + (BIM_BITS - 2)'(eff_target[2]);
  assign o_compressed          = f_comp;
  assign o_is_call_raw         = f_call;
  assign o_is_return_raw       = f_ret;
  assign o_is_call             = o_taken && f_call;
  assign o_is_return           = o_taken && f_ret;
  assign o_need_word1          = o_taken && !o_is_span && (f_pos[1] || (f_pos == 2'd1 && !f_comp));
  assign o_target_is_cached    = eff_cached;
  assign o_w0_hit              = f_w0;
  assign o_w1_hit              = f_w1;
  assign o_w0_taken            = o_taken && !f_pos[1];
  assign o_w0_sel              = !f_pos[1];
  assign o_w1_target           = eff_target;
  assign o_w1_even_dir_idx     = eff_target[BIM_BITS:3] + (BIM_BITS - 2)'(eff_target[2]);
  assign o_w1_is_call          = f_call;
  assign o_w1_is_return        = f_ret;
  assign o_w1_is_jump          = f_jump;
  assign o_w1_strong           = f_strong;
  assign o_w0_link_inc         = f_pos[0] || !f_comp;
  assign o_w1_link_inc         = f_pos[0] || !f_comp;
  assign o_w0_link_hw          = f_pos[0] ^ f_comp;
  assign o_w1_link_hw          = f_pos[0] ^ f_comp;
endmodule : fetch_btb_2w

module fetch_dir_4b #(
    parameter int unsigned XLEN     = riscv_pkg::XLEN,
    parameter int unsigned BIM_BITS = riscv_pkg::BpDirIdxBits
) (
    input  logic                i_clk,
    input  logic                i_rst,
    input  logic [    XLEN-1:0] i_pc,
    input  logic [BIM_BITS-3:0] i_pc_even_dir_idx,
    output logic [         3:0] o_taken,
    input  logic                i_update_valid,
    input  logic [BIM_BITS-1:0] i_update_idx,
    input  logic                i_update_taken
);
  (* anyseq *) logic [3:0] f_taken;
  assign o_taken = f_taken;
endmodule : fetch_dir_4b

module return_address_stack #(
    parameter int unsigned RAS_DEPTH = 8,
    parameter int unsigned RAS_PTR_BITS = $clog2(RAS_DEPTH)
) (
    input  logic                       i_clk,
    input  logic                       i_rst,
    input  logic                       i_push,
    input  logic                       i_pop,
    input  logic [riscv_pkg::XLEN-1:0] i_push_address,
    input  logic                       i_misprediction,
    input  logic [   RAS_PTR_BITS-1:0] i_restore_tos,
    input  logic [     RAS_PTR_BITS:0] i_restore_valid_count,
    input  logic [riscv_pkg::XLEN-1:0] i_restore_top,
    input  logic                       i_pop_after_restore,
    input  logic                       i_push_after_restore,
    input  logic [riscv_pkg::XLEN-1:0] i_push_address_after_restore,
    output logic                       o_nonempty,
    output logic [riscv_pkg::XLEN-1:0] o_top,
    output logic [   RAS_PTR_BITS-1:0] o_tos,
    output logic [     RAS_PTR_BITS:0] o_valid_count
);
  (* anyseq *) logic f_nonempty;
  (* anyseq *) logic [riscv_pkg::XLEN-2:0] f_top_hw;
  (* anyseq *) logic [RAS_PTR_BITS-1:0] f_tos;
  (* anyseq *) logic [RAS_PTR_BITS:0] f_valid_count;
  assign o_nonempty = f_nonempty;
  assign o_top = {f_top_hw, 1'b0};
  assign o_tos = f_tos;
  assign o_valid_count = f_valid_count;
endmodule : return_address_stack

`ifndef PREDICTOR_FETCH_CONTRACT
module backing_btb #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned ENTRIES = riscv_pkg::BackingBtbEntries,
    parameter int unsigned WAYS = riscv_pkg::BackingBtbWays,
    parameter int unsigned TARGET_BITS = riscv_pkg::PhysAddrBits,
    parameter bit PRECOMPARE_WIN_PC = 1'b0
) (
    input  logic                                             i_clk,
    input  logic                                             i_reset,
    input  logic                                             i_redirect,
    input  logic [$clog2(ENTRIES/WAYS)-1:0]                  i_lookup_index,
    input  logic [                XLEN-1:0]                  i_packet_pc,
    input  logic                                             i_packet_compressed,
    output logic [                     1:0]                  o_hit,
    output logic [                     1:0]                  o_compressed,
    output logic [                     1:0]                  o_return,
    output logic [                     1:0][TARGET_BITS-2:0] o_target,
    output logic [                     1:0]                  o_slot2_return_by_size,
    output logic [                     1:0][TARGET_BITS-2:0] o_slot2_target_by_size,
    input  logic [                XLEN-1:0]                  i_lookup_pc = '0,
    input  logic [                XLEN-1:0]                  i_win_pc = '0,
    output logic [                     3:0]                  o_win_hit,
    output logic [                     3:0]                  o_win_compressed,
    output logic [                     3:0]                  o_win_return,
    output logic [                     3:0][TARGET_BITS-2:0] o_win_target,
    input  logic                                             i_update,
    input  logic [                XLEN-1:0]                  i_update_pc,
    input  logic [                XLEN-1:0]                  i_update_target,
    input  logic                                             i_update_compressed,
    input  logic                                             i_update_return,
    input  logic                                             i_refresh,
    input  logic [                XLEN-1:0]                  i_refresh_pc
);
  (* anyseq *) logic [1:0] f_hit, f_comp, f_ret, f_ret_by_size;
  (* anyseq *) logic [1:0][TARGET_BITS-2:0] f_target, f_target_by_size;
  (* anyseq *) logic [3:0] f_win_hit, f_win_comp, f_win_ret;
  (* anyseq *) logic [3:0][TARGET_BITS-2:0] f_win_target;
  assign o_hit = f_hit;
  assign o_compressed = f_comp;
  // Slot 2's type and target are the entries at the packet's size, as in
  // backing_btb.
  assign o_return = {f_ret_by_size[i_packet_compressed], f_ret[0]};
  assign o_target = {f_target_by_size[i_packet_compressed], f_target[0]};
  assign o_slot2_return_by_size = f_ret_by_size;
  assign o_slot2_target_by_size = f_target_by_size;
  assign o_win_hit = f_win_hit;
  assign o_win_compressed = f_win_comp;
  assign o_win_return = f_win_ret;
  assign o_win_target = f_win_target;
endmodule : backing_btb
`endif

module tage_predictor #(
    parameter int unsigned HIST_BITS = riscv_pkg::TageDirHistBits,
    parameter int unsigned TABLES = riscv_pkg::TageTables,
    parameter int unsigned INDEX_BITS = riscv_pkg::TageIndexBits,
    parameter int unsigned TAG_BITS = riscv_pkg::TageTagBits,
    parameter int unsigned LOOKUP_HI = 2 + 2 * INDEX_BITS,
    parameter bit USE_EXTERNAL_FOLD_INDEX = 1'b0,
    parameter bit HALFWORD_KEY = riscv_pkg::TageHalfwordKey
) (
    input  logic                                                    i_clk,
    input  logic                    [  LOOKUP_HI:2]                 i_lookup_word,
    input  logic                    [HIST_BITS-1:0]                 i_lookup_hist,
    input  logic                    [   TABLES-1:0][INDEX_BITS-1:0] i_lookup_fold_index = '0,
    input  logic                                                    i_lookup_capture,
    output logic                    [  LOOKUP_HI:2]                 o_lookup_word,
    output logic                    [  LOOKUP_HI:2]                 o_lookup_word_next,
    output logic                    [HIST_BITS-1:0]                 o_lookup_hist,
    output riscv_pkg::tage_lookup_t                                 o_bank0,
    output riscv_pkg::tage_lookup_t                                 o_bank1,
    output riscv_pkg::tage_match_t                                  o_bank0_upper,
    output riscv_pkg::tage_match_t                                  o_bank1_upper,
    input  logic                                                    i_train_valid,
    input  riscv_pkg::tage_lookup_t                                 i_train_lookup,
    input  logic                                                    i_train_bank,
    input  logic                                                    i_train_alt_taken,
    input  logic                                                    i_train_taken,
    input  logic                                                    i_train_mispredicted
);
  (* anyseq *) logic [HIST_BITS-1:0] f_hist;
  (* anyseq *) riscv_pkg::tage_lookup_t f_b0, f_b1;
  (* anyseq *) riscv_pkg::tage_match_t f_b0_upper, f_b1_upper;
  assign o_lookup_hist = f_hist;
`ifdef IF_TAGE_START_PROOF
  // One word of the program has a fixed lookup, returned each time the fetch
  // stage looks the word up, with separate matches for its two halfwords.
  // Every other word's lookup is free. The word and its lookup are free in the
  // first cycle and hold those values from then on.
  (* anyseq *) logic [LOOKUP_HI:2] f_any_word;
  (* anyseq *) riscv_pkg::tage_lookup_t f_any;
  (* anyseq *) riscv_pkg::tage_match_t f_any_upper;
  logic [LOOKUP_HI:2] f_traced_word, f_held_word;
  riscv_pkg::tage_lookup_t f_traced, f_held;
  riscv_pkg::tage_match_t f_traced_upper, f_held_upper;
  logic f_started = 1'b0;
  assign f_traced_word  = f_started ? f_held_word : f_any_word;
  assign f_traced       = f_started ? f_held : f_any;
  assign f_traced_upper = f_started ? f_held_upper : f_any_upper;
  always_ff @(posedge i_clk) begin
    f_started    <= 1'b1;
    f_held_word  <= f_traced_word;
    f_held       <= f_traced;
    f_held_upper <= f_traced_upper;
  end
  logic [LOOKUP_HI:2] f_word;
  logic [LOOKUP_HI:2] f_even_word, f_odd_word;
  always_ff @(posedge i_clk) if (i_lookup_capture) f_word <= i_lookup_word;
  assign f_even_word   = f_word[2] ? f_word + 1'b1 : f_word;
  assign f_odd_word    = f_word[2] ? f_word : f_word + 1'b1;
  assign o_bank0       = (f_even_word == f_traced_word) ? f_traced : f_b0;
  assign o_bank1       = (f_odd_word == f_traced_word) ? f_traced : f_b1;
  assign o_bank0_upper = (f_even_word == f_traced_word) ? f_traced_upper : f_b0_upper;
  assign o_bank1_upper = (f_odd_word == f_traced_word) ? f_traced_upper : f_b1_upper;
`else
  (* anyseq *) logic [LOOKUP_HI:2] f_word;
  assign o_bank0       = f_b0;
  assign o_bank1       = f_b1;
  assign o_bank0_upper = f_b0_upper;
  assign o_bank1_upper = f_b1_upper;
`endif
  assign o_lookup_word = f_word;
  assign o_lookup_word_next = f_word + 1'b1;
endmodule : tage_predictor

module ittage_predictor #(
    parameter int unsigned HIST_BITS = riscv_pkg::TageHistBits,
    parameter int unsigned HIST1 = riscv_pkg::IttHist1Bits,
    parameter int unsigned HIST2 = riscv_pkg::IttHist2Bits,
    parameter int unsigned HIST3 = riscv_pkg::IttHist3Bits,
    parameter int unsigned INDEX_BITS = riscv_pkg::IttIndexBits,
    parameter int unsigned TAG_BITS = riscv_pkg::IttTagBits,
    parameter int unsigned TARGET_BITS = riscv_pkg::IttAddrBits,
    parameter int unsigned LOOKUP_HI = riscv_pkg::TageLookupHiBit
) (
    input  logic                                                      i_clk,
    input  logic                   [    LOOKUP_HI:2]                  i_lookup_word,
    input  logic                   [  HIST_BITS-1:0]                  i_lookup_hist,
    input  logic                                                      i_lookup_capture,
    output logic                   [  HIST_BITS-1:0]                  o_lookup_hist,
    output riscv_pkg::itt_lookup_t                                    o_bank0,
    output riscv_pkg::itt_lookup_t                                    o_bank1,
    output logic                   [            1:0]                  o_hit,
    output logic                   [            1:0][TARGET_BITS-2:0] o_target,
    input  logic                                                      i_train_valid,
    input  riscv_pkg::itt_lookup_t                                    i_train_lookup,
    input  logic                                                      i_train_bank,
    input  logic                   [TARGET_BITS-2:0]                  i_train_target,
    input  logic                                                      i_train_mispredicted
);
  // The indirect target predictor's outputs are free: the walk-past checks
  // do not depend on its predictions.
  (* anyseq *) logic [HIST_BITS-1:0] f_hist;
  (* anyseq *) riscv_pkg::itt_lookup_t f_b0, f_b1;
  (* anyseq *) logic [1:0] f_hit;
  (* anyseq *) logic [1:0][TARGET_BITS-2:0] f_target;
  assign o_lookup_hist = f_hist;
  assign o_bank0 = f_b0;
  assign o_bank1 = f_b1;
  assign o_hit = f_hit;
  assign o_target = f_target;
endmodule : ittage_predictor

module immu #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    parameter int unsigned NUM_ENTRIES = 16,
    parameter int unsigned PA_VALID_COPIES = 1,
    parameter bit PA_COPY_HOLD = 1'b0
) (
    input  logic                                                i_clk,
    input  logic                                                i_rst,
    input  logic                                                i_active,
    input  logic                                                i_priv_u,
    input  logic                                                i_tlb_invalidate,
    input  riscv_pkg::tlb_flush_t                               i_tlb_flush,
    input  logic                  [    riscv_pkg::AsidBits-1:0] i_asid,
    input  logic                                                i_full_flush = 1'b0,
    input  logic                  [                   XLEN-1:0] i_pc,
    input  logic                                                i_pc_page_cross,
    output logic                  [riscv_pkg::PhysAddrBits-1:0] o_pa0,
    output logic                  [riscv_pkg::PhysAddrBits-1:0] o_pa1,
    output logic                                                o_split_hint,
    output logic                                                o_pa_valid,
    output logic                  [        PA_VALID_COPIES-1:0] o_pa_valid_copy,
    output logic                                                o_fault0,
    output logic                                                o_fault0_page,
    output logic                                                o_fault1,
    output logic                                                o_fault1_page,
    output logic                                                o_split_tier,
    output logic                                                o_fault0_early,
    output logic                                                o_split_tier_early,
    output logic                                                o_line_after_ok,
    output logic                                                o_walk_req_valid,
    input  logic                                                i_walk_req_ready,
    output logic                  [ riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input  logic                                                i_walk_resp_valid,
    input  riscv_pkg::ptw_resp_t                                i_walk_resp
);
  (* anyseq *) logic [riscv_pkg::PhysAddrBits-1:0] f_pa0, f_pa1;
  (* anyseq *) logic f_pa_valid, f_fault0, f_fault0_page, f_fault1, f_fault1_page, f_line_ok;
  (* anyseq *) logic f_walk_req;
  (* anyseq *) logic f_stale_fault, f_stale_split;
  (* anyseq *) logic [riscv_pkg::Sv39VpnBits-1:0] f_walk_vpn;
  assign o_pa0 = f_pa0;
  assign o_pa1 = f_pa1;
  assign o_split_hint = 1'b0;  // Unused by this single-provider harness.
  assign o_pa_valid = f_pa_valid;
  assign o_pa_valid_copy = {PA_VALID_COPIES{PA_COPY_HOLD ? !f_pa_valid : f_pa_valid}};
  assign o_fault0 = f_fault0;
  assign o_fault0_page = f_fault0_page;
  assign o_fault1 = f_fault1;
  assign o_fault1_page = f_fault1_page;
  // The real IMMU checks this relation in the page-offset proof.
  assign o_split_tier = (&i_pc[11:2]) && f_pa_valid && !f_fault0 && !f_fault1 &&
      (riscv_pkg::pma_cached_ok(
      riscv_pkg::XLEN'(f_pa0)
  ) != riscv_pkg::pma_cached_ok(
      riscv_pkg::XLEN'(f_pa1)
  ));
  // Outside a valid translation neither early candidate is constrained.
  assign o_fault0_early = f_pa_valid ? f_fault0 : f_stale_fault;
  assign o_split_tier_early = f_pa_valid ? o_split_tier : f_stale_split;
  assign o_line_after_ok = f_line_ok;
  assign o_walk_req_valid = f_walk_req;
  assign o_walk_vpn = f_walk_vpn;
endmodule : immu
