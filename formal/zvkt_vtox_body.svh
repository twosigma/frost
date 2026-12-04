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

// verilog_syntax: parse-as-module-body
// Source projection checked by test_zvkt_vtox_projection.py.
// verilog_format: off
  function automatic logic reg_in_aligned_group(input logic [4:0] reg_idx, input logic [4:0] base,
                                                input logic [1:0] log2_n);
    unique case (log2_n)
      2'd0: reg_in_aligned_group = (reg_idx == base);
      2'd1: reg_in_aligned_group = (reg_idx[4:1] == base[4:1]);
      2'd2: reg_in_aligned_group = (reg_idx[4:2] == base[4:2]);
      default: reg_in_aligned_group = (reg_idx[4:3] == base[4:3]);
    endcase
  endfunction

  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    // Tags on the same side of the head retain numeric order. Crossing the
    // wrap boundary reverses that order; equal tags are never younger.
    is_younger = (entry_tag > flush_tag) ^ (entry_tag < head) ^ (flush_tag < head);
  endfunction

  localparam int unsigned Blocks = VLEN / 64;
  typedef enum logic [2:0] {
    OV_IDLE,
    OV_CHK,     // check older-ROB and backend hazards; speculatively read vs2
    OV_CAP_MV,  // format vmv.x.s / vfmv.f.s from xr_data
    OV_RD0,     // capture vs2 and read v0 for masked vcpop.m / vfirst.m
    OV_ST1,     // capture active mask
    OV_ST2,     // capture per-block counts and first indices
    OV_REDUCE,  // combine blocks for vcpop.m and vfirst.m
    OV_OUT      // presented on CDB slot 6 until granted
  } ov_state_e;
  ov_state_e ov_state_q;
  logic [4:0] ov_vs2_q;
  logic ov_is_fp_mv_q, ov_is_mask_red_q, ov_is_first_q, ov_masked_q;
  logic [ 1:0] ov_sew_q;
  logic [15:0] ov_vl_q;
  logic [VLEN-1:0] ov_s2_q, ov_active_q;
  logic ov_s2_cap_q;
  logic [Blocks-1:0][6:0] ov_blk_cnt_q;
  logic [Blocks-1:0][5:0] ov_blk_first_q;
  logic [Blocks-1:0] ov_blk_any_q;
  logic [63:0] ov_res_q;

  logic [4:0] ov_vs2;
  logic ov_is_fp_mv, ov_is_mask_red, ov_is_first, ov_masked;
  assign ov_vs2         = ov_vs2_q;
  assign ov_is_fp_mv    = ov_is_fp_mv_q;
  assign ov_is_mask_red = ov_is_mask_red_q;
  assign ov_is_first    = ov_is_first_q;
  assign ov_masked      = ov_masked_q;

  // Pick the oldest pending VTOX/VTOF tag in circular ROB order.
  logic [2*RobDepth-1:0] ov_pend_dbl;
  logic [  RobDepth-1:0] ov_pend_rot;
  logic [      TagW-1:0] ov_pick_dist;
  assign ov_pend_dbl = {ov_pend_q, ov_pend_q};
  assign ov_pend_rot = ov_pend_dbl[{1'b0, head_tag_q}+:RobDepth];
  always_comb begin
    ov_pick_dist = '0;
    for (int d = RobDepth - 1; d >= 0; d--) begin
      if (ov_pend_rot[d]) ov_pick_dist = TagW'(d);
    end
  end
  assign ov_pick_tag = head_tag_q + ov_pick_dist;
  assign ov_accept = (ov_state_q == OV_IDLE) && !i_rob_empty &&
      !flush_spec_d1_q && !i_flush_en && (|ov_pend_q);

  // Older-ROB hazard check for the selected tag (pure flop inputs, aligned
  // power-of-two register-group membership without subtractors).
  logic [TagW-1:0] ov_age;
  logic [RobDepth-1:0] ov_rob_blk;
  logic ov_older_rob_hazard;
  assign ov_age = ov_tag_q - head_tag_q;
  always_comb begin
    for (int j = 0; j < RobDepth; j++) begin
      logic [TagW-1:0] j_age;
      logic j_older;
      logic hit_vs2, hit_v0, hit_vl;
      j_age = TagW'(j) - head_tag_q;
      j_older = (j_age < ov_age);
      hit_vs2 = rob_vload_q[j] ||
          (rob_vwrite_q[j] && reg_in_aligned_group(ov_vs2, rob_vd_q[j], rob_wlog2_q[j]));
      hit_v0 = ov_masked && (rob_vload_q[j] || rob_wr_v0_q[j]);
      hit_vl = ov_is_mask_red && rob_vl_chg_q[j];
      ov_rob_blk[j] = j_older && (hit_vs2 || hit_v0 || hit_vl);
    end
    ov_older_rob_hazard = |ov_rob_blk;
  end

  // Registered committed-backend write mask (VIQ + engine + VMU); any new
  // write entering on the commit, cpush_q or VIQ-push cycle stalls via the
  // 1-bit flags so backend_wr_mask_q never misses a live write.
  logic [31:0] backend_wr_mask_live, backend_wr_mask_q;
  logic backend_vload_live, backend_push_d1_q, backend_vload_d1_q;
  assign backend_wr_mask_live = viq_all_wr_mask | eng_wr_mask |
      (non_grp_busy_q ? non_grp_wr_mask_q : 32'd0) | vmu_wr_mask_q;
  assign backend_vload_live = (desc_launch_valid && !desc_launch_is_store) ||
      (vmem_desc_valid_q && !vmem_desc_is_store_q);
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      backend_wr_mask_q  <= 32'd0;
      backend_push_d1_q  <= 1'b0;
      backend_vload_d1_q <= 1'b0;
    end else begin
      backend_wr_mask_q  <= backend_wr_mask_live;
      backend_push_d1_q  <= push;
      backend_vload_d1_q <= backend_vload_live;
    end
  end

  logic ov_backend_hazard, ov_vl_hazard, ov_hazard;
  assign ov_backend_hazard = varith_commit_only || cpush_valid_q || backend_push_d1_q ||
      backend_vload_live || backend_vload_d1_q || backend_wr_mask_q[ov_vs2] ||
      (ov_masked && backend_wr_mask_q[0]);
  assign ov_vl_hazard = ov_is_mask_red &&
      (i_vcfg_commit_valid || o_vl_trim_valid || i_csr_wb_pending);
  assign ov_hazard = ov_older_rob_hazard || ov_backend_hazard || ov_vl_hazard;

  // Full speculative flushes (i_flush_spec) are already suppressed at the CDB
  // arbiter via i_kill and take effect here on flush_spec_d1_q; partial
  // flushes use local head_tag_q (exact for any live uncommitted ov_tag_q and
  // early-recovery i_flush_tag) so neither i_flush_spec nor i_head_tag enters
  // the CDB arbiter or ov_state_q paths.
  logic ov_partial_killed, ov_port4_busy, ov_xr_en;
  assign ov_partial_killed = (ov_state_q != OV_IDLE) && i_flush_en && is_younger(
      ov_tag_q, i_flush_tag, head_tag_q
  );
  assign ov_port4_busy = vmu_busy_q || vhead_port_claim_q;
  assign ov_xr_en = !ov_port4_busy && !flush_spec_d1_q && !ov_partial_killed &&
      (((ov_state_q == OV_CHK) && !ov_hazard) || (ov_state_q == OV_RD0));
  assign xr_addr = vmu_busy_q         ? vmu_xr_addr :
                   vhead_port_claim_q ? vhead_vrf_read_addr :
                   (ov_state_q == OV_RD0) ? 5'd0 : ov_vs2;

  assign ov_done = ov_complete.valid && i_grant &&
      !vhead_complete.valid && !vtox_only_complete.valid;

  assign o_idle = vec_backend_idle && (xs == X_IDLE) &&
      ((ov_state_q == OV_IDLE) || flush_spec_d1_q) && !o_vmem_head_shield;

  // Per-64-bit counts and first set bits of the active mask for vcpop.m/vfirst.m.
  logic [Blocks-1:0][6:0] ov_blk_cnt;
  logic [Blocks-1:0][5:0] ov_blk_first;
  logic [Blocks-1:0] ov_blk_any;
  always_comb begin
    for (int b = 0; b < Blocks; b++) begin
      ov_blk_first[b] = 6'd63;
      for (int j = 63; j >= 0; j--) if (ov_active_q[64*b+j]) ov_blk_first[b] = 6'(j);
      ov_blk_cnt[b] = 7'($countones(ov_active_q[64*b+:64]));
      ov_blk_any[b] = |ov_active_q[64*b+:64];
    end
  end

  logic [VLEN-1:0] ov_body;
  always_comb for (int k = 0; k < VLEN; k++) ov_body[k] = 16'(k) < ov_vl_q;

  logic [63:0] ov_mv_res, ov_red_res;
  always_comb begin
    if (ov_is_fp_mv) begin
      case (ov_sew_q)
        2'd1:    ov_mv_res = {48'hffff_ffff_ffff, xr_data[15:0]};
        2'd2:    ov_mv_res = {32'hffff_ffff, xr_data[31:0]};
        default: ov_mv_res = xr_data[63:0];
      endcase
    end else begin
      unique case (ov_sew_q)
        2'd0:    ov_mv_res = {{56{xr_data[7]}}, xr_data[7:0]};
        2'd1:    ov_mv_res = {{48{xr_data[15]}}, xr_data[15:0]};
        2'd2:    ov_mv_res = {{32{xr_data[31]}}, xr_data[31:0]};
        default: ov_mv_res = xr_data[63:0];
      endcase
    end
  end

  always_comb begin
    logic [15:0] cnt;
    logic [63:0] first;
    logic found;
    cnt   = '0;
    first = '1;
    found = 1'b0;
    for (int b = 0; b < Blocks; b++) begin
      cnt = cnt + 16'(ov_blk_cnt_q[b]);
      if (!found && ov_blk_any_q[b]) begin
        first = 64'(64 * b) + 64'(ov_blk_first_q[b]);
        found = 1'b1;
      end
    end
    ov_red_res = ov_is_first ? first : 64'(cnt);
  end

  // Off-head control state (4 flops driven by i_rst, flush_spec_d1_q, partial flush).
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ov_state_q  <= OV_IDLE;
      ov_s2_cap_q <= 1'b0;
    end else if (flush_spec_d1_q || ov_partial_killed) begin
      ov_state_q  <= OV_IDLE;
      ov_s2_cap_q <= 1'b0;
    end else begin
      unique case (ov_state_q)
        OV_IDLE: begin
          if (ov_accept) ov_state_q <= OV_CHK;
        end
        OV_CHK: begin
          if (!ov_hazard && !ov_port4_busy) begin
            ov_s2_cap_q <= 1'b0;
            if (!ov_is_mask_red) ov_state_q <= OV_CAP_MV;
            else if (ov_masked) ov_state_q <= OV_RD0;
            else ov_state_q <= OV_ST1;
          end
        end
        OV_CAP_MV: ov_state_q <= OV_OUT;
        OV_RD0: begin
          if (!ov_s2_cap_q) ov_s2_cap_q <= 1'b1;
          if (!ov_port4_busy) ov_state_q <= OV_ST1;
        end
        OV_ST1: ov_state_q <= OV_ST2;
        OV_ST2: ov_state_q <= OV_REDUCE;
        OV_REDUCE: ov_state_q <= OV_OUT;
        OV_OUT: if (ov_done) ov_state_q <= OV_IDLE;
        default: ov_state_q <= OV_IDLE;
      endcase
    end
  end

  // Off-head datapath registers (state-only enables; no reset or kill fanout).
  always_ff @(posedge i_clk) begin
    if (ov_state_q == OV_IDLE) begin
      ov_tag_q <= ov_pick_tag;
      {ov_sew_q, ov_vs2_q, ov_is_fp_mv_q, ov_is_mask_red_q,
       ov_is_first_q, ov_masked_q} <= vtox_meta_q[ov_pick_tag];
    end
    if (ov_state_q == OV_CHK) ov_vl_q <= i_vl;
    if ((ov_state_q == OV_RD0) && !ov_s2_cap_q) ov_s2_q <= xr_data;
    if (ov_state_q == OV_ST1) ov_active_q <= (ov_masked ? (ov_s2_q & xr_data) : xr_data) & ov_body;
    if (ov_state_q == OV_ST2) begin
      ov_blk_cnt_q   <= ov_blk_cnt;
      ov_blk_first_q <= ov_blk_first;
      ov_blk_any_q   <= ov_blk_any;
    end
    if (ov_state_q == OV_CAP_MV) ov_res_q <= ov_mv_res;
    else if (ov_state_q == OV_REDUCE) ov_res_q <= ov_red_res;
  end

  // Pause all off-head returns during a partial flush. Younger work is removed
  // at the edge; an older result remains in OV_OUT for the following grant.
  always_comb begin
    ov_complete       = '0;
    ov_complete.valid = (ov_state_q == OV_OUT) && !flush_spec_d1_q && !i_flush_en;
    ov_complete.tag   = ov_tag_q;
    ov_complete.value = riscv_pkg::FLEN'(ov_res_q);
  end

// verilog_format: on
