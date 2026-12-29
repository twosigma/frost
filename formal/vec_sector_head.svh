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

`ifdef VEC_SECTOR_STRIDE
localparam bit FSecStride = 1'b1;
`else
localparam bit FSecStride = 1'b0;
`endif
wire [1:0] f_sec_eew = FSecStride ? 2'd2 : 2'd0;
logic [15:0] f_sec_last;
logic [VLEN-1:0] f_sec_active;
always_comb begin
  f_sec_last   = '0;
  f_sec_active = '0;
  for (int b = 0; b < 32; b++) begin
    if (b < i_vl && i_vrf_read_data[b]) f_sec_last = 16'(b);
    if (b >= i_vstart && b < i_vl) f_sec_active[b] = i_vrf_read_data[b];
  end
end
wire config_initial = state_q == HM_IDLE || state_q == HM_FATAL;
wire config_sampled = !config_initial && state_q != HM_WAIT;
wire config_decoded = config_sampled && state_q != HM_DECODE;
wire config_stride = config_decoded && state_q != HM_STRIDE_RD && state_q != HM_STRIDE_CAP;
wire config_span = config_stride && state_q != HM_SPAN0 && state_q != HM_SPAN1;
always_ff @(posedge i_clk) begin
  if (!i_rst) begin
    p_config_metadata :
    assert (head_tag_q == 5'd3 && head_insn_q == i_head_insn && head_vmt_idx_q == VmtIdxW'(2));
    // Ordinary operations never enter the tile span or restart path.
    // Decode can still describe the previous head while idle.
    p_config_preparation :
    assert (!preparing_q && state_q != HM_PREPARED &&
          !tile_mode && !tile_span_ok && (state_q == HM_IDLE || !dec_tile) &&
          (FSecStride || (state_q != HM_STRIDE_RD && state_q != HM_STRIDE_CAP)));
    // The scalar address is registered with the candidate. A stalled wait
    // must keep the base selected until decode switches to the stride.
    p_config_admitted :
    assert (config_initial ||
          (tag_q == 5'd3 && insn_q == i_head_insn && vmt_idx_q == VmtIdxW'(2) &&
           ((state_q != HM_WAIT && state_q != HM_DECODE) || o_rf_read_addr == insn_q[19:15]) &&
           ((state_q != HM_STRIDE_RD && state_q != HM_STRIDE_CAP) ||
            o_rf_read_addr == insn_q[24:20])));
    p_config_sampled :
    assert (!config_sampled ||
          (vl_q == i_vl && vstart_q == 16'(i_vstart) &&
           vtype_q == (FSecStride ? 9'h10 : 9'h1) && translate_q &&
           !eff_priv_u_q && !sum_q && !mxr_q &&
           pm_mode_q == riscv_pkg::EnvcfgPmmOff));
    p_config_decoded :
    assert (!config_decoded ||
          (rs1_q == 64'h400ff0 && !is_store_q && !is_whole_q &&
           !is_mask_q && !vm_q && vd_vs3_q == 5'd8 &&
           eew_log2_q == f_sec_eew && evl_q == i_vl && active_mask_q == f_sec_active &&
           run_q && !idx_q && ff_q == !FSecStride && nf_q == 0 &&
           emul_regs_log2_q == (FSecStride ? 2'd0 : 2'd1) &&
           seg_last_q == (FSecStride ? 64'd3 : 64'd0) &&
           vs2_q == (FSecStride ? 5'd11 : 5'd16) && ieew_log2_q == f_sec_eew));
    p_config_stride : assert (!config_stride || stride_q == (FSecStride ? 64'd8 : 64'd1));
    p_config_span_selector : assert (!span_p1_q || state_q == HM_P1_SPAN0);
    p_config_encoder :
    assert (state_q != HM_SPAN1 ||
          (red_lo_any && red_hi_any && red_lo_elem == 16'(i_vstart) &&
           red_hi_elem == f_sec_last));
    p_config_last_active :
    assert (!config_span || (!zero_active_q && last_active_elem_q == f_sec_last));
  end
end
wire run_addressed = state_q == HM_RUN_SPLIT ||
      state_q == HM_CHECK_P0 || state_q == HM_WALK_REQ_P0 ||
      state_q == HM_WALK_WAIT_P0 || state_q == HM_WALK_EVAL_P0 ||
      state_q == HM_CHECK_P1 || state_q == HM_WALK_REQ_P1 ||
      state_q == HM_WALK_WAIT_P1 || state_q == HM_WALK_EVAL_P1 ||
      state_q == HM_RUN_ARM || state_q == HM_RUN_SETTLE ||
      state_q == HM_RUN_LAUNCH || state_q == HM_RUN_WAIT ||
      state_q == HM_RUN_UNC_RD || state_q == HM_RUN_UNC_PRE ||
      state_q == HM_RUN_UNC_WAIT || state_q == HM_RUN_UNC_WB;
wire run_split_checked = run_addressed && state_q != HM_RUN_SPLIT;
wire [63:0] run_address_ref = 64'h400ff0 + (64'(run_elem_q) << (FSecStride ? 3 : 0));
wire [63:0] run_next_ref = 64'h400ff0 + ((64'(run_last_q) + 64'd1) << (FSecStride ? 3 : 0));
wire [63:0] run_sector_next_ref = 64'h400ff0 +
      ((64'(sector_last_q) + 64'd1) << (FSecStride ? 3 : 0));
always_ff @(posedge i_clk) begin
  if (!i_rst) begin
    p_run_unused_states :
    assert (
          state_q != HM_SPAN1_ADD && state_q != HM_SPAN2 &&
          state_q != HM_P1_SPAN0 && state_q != HM_P1_SPAN1 &&
          state_q != HM_P1_SPAN1_ADD && state_q != HM_P1_SPAN1_TVAL &&
          state_q != HM_RUN_IDX && state_q != HM_RUN_IDX_CAP &&
          state_q != HM_RUN_IDX_ADD && state_q != HM_TILE_STEP &&
          state_q != HM_TILE_RESTART);
    p_run_index_bound : assert (!config_span || run_elem_q <= f_sec_last);
    p_run_address : assert (!config_span || run_addr_q == run_address_ref);
    p_run_last_bound :
    assert (!run_addressed || (run_last_q >= run_elem_q && run_last_q <= f_sec_last));
    p_run_next : assert (!run_addressed || run_next_addr_q == run_next_ref);
    p_run_sector_bound :
    assert (!run_addressed || (sector_last_q >= run_elem_q && sector_last_q <= f_sec_last));
    p_run_sector_next : assert (!run_split_checked || sector_next_addr_q == run_sector_next_ref);
    p_run_sector_selection :
    assert (!run_addressed ||
          (sector_candidate_q && sector_last_q ==
              (sector_limit < f_sec_last ? sector_limit : f_sec_last)));
    p_run_span :
    assert (!run_addressed ||
          (first_p0_elem_q == run_elem_q && first_p1_elem_q == run_elem_q &&
           va_first_q == run_address_ref &&
           va_last_end_q == run_address_ref + (FSecStride ? 64'd3 : 64'd0) &&
           !has_p0_only_elems_q && field_q == 0 && field_vd_q == 5'd8 &&
           field_off_q == {1'b0, run_address_ref[11:0]}));
    p_run_page : assert (!run_split_checked || !has_p1_q);
  end
end
wire control_run_pre = state_q == HM_RUN_ADDR || state_q == HM_RUN_SPLIT ||
      state_q == HM_CHECK_P0 || state_q == HM_WALK_REQ_P0 ||
      state_q == HM_WALK_WAIT_P0 || state_q == HM_RUN_ARM;
wire control_run_post = state_q == HM_RUN_SETTLE || state_q == HM_RUN_LAUNCH ||
      state_q == HM_RUN_WAIT;
wire control_fault = state_q == HM_FAULT_ARM || state_q == HM_FAULT_SETTLE ||
      state_q == HM_CDB_FAULT || state_q == HM_WAIT_TRAP;
logic control_walk_pending = 1'b0;
logic [26:0] control_walk_vpn, control_reuse_vpn;
always_ff @(posedge i_clk) begin
  if (!i_rst) begin
    if (reuse_lookup[0]) control_reuse_vpn <= check_va[0][38:12];
    if (o_walk_req_valid && i_walk_req_ready) begin
      control_walk_pending <= 1'b1;
      control_walk_vpn <= o_walk_vpn;
    end
    if (i_walk_resp_valid) control_walk_pending <= 1'b0;
    p_control_states :
    assert (
          state_q == HM_IDLE || state_q == HM_WAIT || state_q == HM_DECODE ||
          state_q == HM_STRIDE_RD || state_q == HM_STRIDE_CAP ||
          state_q == HM_SPAN0 || state_q == HM_SPAN1 || state_q == HM_RUN_SEEK ||
          control_run_pre || control_run_post || control_fault ||
          state_q == HM_RUN_TRIM || state_q == HM_RUN_TRIM_SETTLE || state_q == HM_CDB_OK ||
          state_q == HM_WAIT_RETIRE || state_q == HM_FATAL);
    p_control_cached :
    assert (p0_cached_q && p1_cached_q && !unc_bus_hold_q && !unc_req_q &&
          !walk_reissue_q && !xlate_stale_q);
    p_control_head_match : assert (!config_sampled || head_matches_q);
    p_control_walk_address :
    assert (
          (state_q != HM_WALK_REQ_P0 && state_q != HM_WALK_WAIT_P0) ||
          walk_vpn_q == run_address_ref[38:12]);
    p_control_walk_owner :
    assert (
          control_walk_pending == f_sec_environment_walk_pending &&
          control_walk_pending == walk_owner_pending_q &&
          (!control_walk_pending ||
           (control_walk_vpn == walk_owner_vpn_q && control_walk_vpn == i_walk_resp.vpn &&
            (state_q == HM_WALK_WAIT_P0 || state_q == HM_IDLE || state_q == HM_FATAL))));
    p_control_walk_reply :
    assert (!i_walk_resp_valid || (control_walk_pending && i_walk_resp.vpn == control_walk_vpn));
    p_control_wait_owner :
    assert (state_q != HM_WALK_WAIT_P0 || cancel_outputs ||
          (walk_owner_pending_q && walk_owner_usable_q && walk_epoch_q == prepare_epoch_q &&
           walk_owner_vpn_q == walk_vpn_q));
    p_control_reuse_frames :
    assert (
          (!reuse_valid[0] ||
           (reuse_vpn[0] == 27'h400 && reuse_frame[0] == riscv_pkg::VmtPpnBits'(20'h83000)) ||
           (reuse_vpn[0] == 27'h401 && reuse_frame[0] == riscv_pkg::VmtPpnBits'(20'h83100))) &&
          (!reuse_valid[1] ||
           (reuse_vpn[1] == 27'h400 && reuse_frame[1] == riscv_pkg::VmtPpnBits'(20'h83000)) ||
           (reuse_vpn[1] == 27'h401 && reuse_frame[1] == riscv_pkg::VmtPpnBits'(20'h83100))) &&
          (!reuse_valid[2] ||
           (reuse_vpn[2] == 27'h400 && reuse_frame[2] == riscv_pkg::VmtPpnBits'(20'h83000)) ||
           (reuse_vpn[2] == 27'h401 && reuse_frame[2] == riscv_pkg::VmtPpnBits'(20'h83100))) &&
          (!reuse_valid[3] ||
           (reuse_vpn[3] == 27'h400 && reuse_frame[3] == riscv_pkg::VmtPpnBits'(20'h83000)) ||
           (reuse_vpn[3] == 27'h401 && reuse_frame[3] == riscv_pkg::VmtPpnBits'(20'h83100))));
    p_control_reuse_reply :
    assert (!reuse_hit[0] ||
          reuse_ppn0 == (control_reuse_vpn == 27'h400 ?
                          riscv_pkg::VmtPpnBits'(20'h83000) : riscv_pkg::VmtPpnBits'(20'h83100)));
    p_control_reuse_page :
    assert (!(reuse_hit[0] && state_q == HM_CHECK_P0) ||
          control_reuse_vpn == run_address_ref[38:12]);
    p_control_page_frame :
    assert (!(state_q == HM_RUN_ARM || control_run_post) ||
          ppn0_q == (run_address_ref[38:12] == 27'h400 ?
                      riscv_pkg::VmtPpnBits'(20'h83000) : riscv_pkg::VmtPpnBits'(20'h83100)));
    p_control_sector_mode :
    assert (!control_run_post ||
          (run_sector_q && run_stride2_q == FSecStride &&
           run_last_q == sector_last_q && run_next_addr_q == sector_next_addr_q && shield_q));
    p_control_fault_index :
    assert (!control_fault ||
          (fault_vstart_en_q && fault_vstart_q == run_elem_q &&
           (fault_cause_q == page_fault_cause || fault_cause_q == access_fault_cause)));
    p_control_trim :
    assert (!config_decoded || !trim_q ||
          ((state_q == HM_RUN_TRIM_SETTLE || state_q == HM_CDB_OK || state_q == HM_WAIT_RETIRE) &&
           !FSecStride && run_elem_q != 0 && trim_vl_q == run_elem_q));
  end
end
