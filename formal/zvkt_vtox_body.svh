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
  function automatic logic [3:0] aligned_group_parts(
      input logic [4:0] reg_idx, input logic [4:0] base, input logic [1:0] log2_n);
    aligned_group_parts[3] = reg_idx[4:3] == base[4:3];
    aligned_group_parts[2] = (&log2_n) || (reg_idx[2] == base[2]);
    aligned_group_parts[1] = log2_n[1] || (reg_idx[1] == base[1]);
    aligned_group_parts[0] = (|log2_n) || (reg_idx[0] == base[0]);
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
  // A granted result releases its tag on this edge. The next pending tag
  // can enter the operand check at the same edge; it still passes every
  // older-write, configuration and read-port check before reading the VRF.
  // Resolve local completion priority and the pending-tag checks in parallel
  // with the shared CDB arbiter. Only the output arm needs its late grant.
  (* keep = "true" *) logic ov_result_selected, ov_idle_admit, ov_grant_admit;
  wire ov_next_ready = !i_rob_empty && !flush_spec_d1_q && !i_flush_en && (|ov_pend_q);
  assign ov_result_selected = ov_complete.valid && !vhead_complete.valid &&
      !vtox_only_complete.valid;
  assign ov_idle_admit = (ov_state_q == OV_IDLE) && ov_next_ready;
  assign ov_grant_admit = ov_result_selected && ov_next_ready;
  assign ov_accept = ov_idle_admit || (i_grant && ov_grant_admit);

  // Older-ROB hazard check for the selected tag (pure flop inputs, aligned
  // power-of-two register-group membership without subtractors). Entry j is
  // older when it lies in the circular interval [head_tag_q, ov_tag_q): each
  // constant index is compared with both tags, and one shared bit says
  // whether the interval wraps, so no age subtraction sits on this path.
  logic ov_no_wrap;
  // Each entry's block is kept as its own net. Without that, synthesis merged
  // the blocks and the descriptor-launch term into one chain ahead of the read
  // enable.
  (* keep = "true" *) logic [RobDepth-1:0] ov_rob_blk;
  // Bound the reduction to groups of four before joining the groups. Keep
  // these boundaries so the read-retention decision uses a balanced tree.
  localparam int OvHazardGroups = (RobDepth + 3) / 4;
  (* keep = "true" *) logic [OvHazardGroups-1:0] ov_rob_group;
  // Compare each prefix independently; the group size only masks low bits.
  (* keep = "true" *) logic [RobDepth-1:0][3:0] ov_match_parts;
  assign ov_no_wrap = (head_tag_q <= ov_tag_q);
  always_comb begin
    for (int j = 0; j < RobDepth; j++) begin
      logic j_from_head, j_before_ov, j_older;
      logic hit_vs2, hit_v0, hit_vl;
      j_from_head = (TagW'(j) >= head_tag_q);
      j_before_ov = (TagW'(j) < ov_tag_q);
      j_older = ov_no_wrap ? (j_from_head && j_before_ov) : (j_from_head || j_before_ov);
      ov_match_parts[j] = aligned_group_parts(ov_vs2, rob_vd_q[j], rob_wlog2_q[j]);
      if (VLEN == 512 && ZvvmComputeEnabled && rob_half_q[j])
        ov_match_parts[j][3] = ov_vs2[4] == rob_vd_q[j][4];
      hit_vs2 = rob_vload_q[j] || (rob_vwrite_q[j] && (&ov_match_parts[j]));
      hit_v0 = ov_masked && (rob_vload_q[j] || rob_wr_v0_q[j]);
      hit_vl = ov_is_mask_red && rob_vl_chg_q[j];
      ov_rob_blk[j] = j_older && (hit_vs2 || hit_v0 || hit_vl);
    end
  end
  for (genvar g = 0; g < OvHazardGroups; g++) begin : gen_ov_rob_group
    localparam int GroupSize = ((RobDepth - 4 * g) < 4) ? (RobDepth - 4 * g) : 4;
    assign ov_rob_group[g] = |ov_rob_blk[4*g+:GroupSize];
  end

  // Registered committed-backend write mask (VIQ + engine + VMU); any new
  // write entering on the commit, cpush_q or VIQ-push cycle stalls via the
  // 1-bit flags so backend_wr_mask_q never misses a live write.
  logic [31:0] backend_wr_mask_live, backend_wr_mask_q;
  logic backend_vload_live, backend_push_d1_q, backend_vload_d1_q;
  assign backend_wr_mask_live = viq_all_wr_mask | arith_res_wr | vmu_load_mask;
  assign backend_vload_live = (desc_launch_valid && !desc_launch_is_store) ||
      (vmem_desc_valid_q && !vmem_desc_is_store_q) ||
      (vmem_tail_valid_q && !vmem_tail_q.is_store);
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

  // Give ROB groups, backend flags and VL changes equal reduction depth.
  // Kept groups of four prevent serial folding into the read control.
  localparam int OvHazardTerms = OvHazardGroups + 8;
  localparam int OvHazardJoinGroups = (OvHazardTerms + 3) / 4;
  (* keep = "true" *) logic [OvHazardTerms-1:0] ov_hazard_terms;
  (* keep = "true" *) logic [OvHazardJoinGroups-1:0] ov_hazard_group;
  (* keep = "true" *) logic ov_hazard;
  assign ov_hazard_terms[OvHazardGroups-1:0] = ov_rob_group;
  assign ov_hazard_terms[OvHazardGroups+0] = varith_commit_only;
  assign ov_hazard_terms[OvHazardGroups+1] = cpush_valid_q;
  assign ov_hazard_terms[OvHazardGroups+2] = backend_push_d1_q;
  assign ov_hazard_terms[OvHazardGroups+3] = backend_vload_live;
  assign ov_hazard_terms[OvHazardGroups+4] = backend_vload_d1_q;
  assign ov_hazard_terms[OvHazardGroups+5] = backend_wr_mask_q[ov_vs2];
  assign ov_hazard_terms[OvHazardGroups+6] = ov_masked && backend_wr_mask_q[0];
  assign ov_hazard_terms[OvHazardGroups+7] = ov_is_mask_red &&
      (i_vcfg_commit_valid || o_vl_trim_valid || i_csr_wb_pending);
  for (genvar g = 0; g < OvHazardJoinGroups; g++) begin : gen_ov_hazard_group
    localparam int GroupSize = ((OvHazardTerms - 4 * g) < 4) ? (OvHazardTerms - 4 * g) : 4;
    assign ov_hazard_group[g] = |ov_hazard_terms[4*g+:GroupSize];
  end
  assign ov_hazard = |ov_hazard_group;

  // Full speculative flushes (i_flush_spec) are already suppressed at the CDB
  // arbiter via i_kill and take effect here on flush_spec_d1_q. A partial
  // flush pauses off-head writeback for that cycle. The local age comparison
  // removes younger work at the edge; an older result remains available for
  // the next grant, so its age decision does not enter CDB selection.
  logic ov_partial_killed, ov_port4_busy, ov_xr_en;
  assign ov_partial_killed = (ov_state_q != OV_IDLE) && i_flush_en && is_younger(
      ov_tag_q, i_flush_tag, head_tag_q
  );
  // Reserve the read port while waiting for an operand or the VMU to drain,
  // so releasing that hazard does not add an arbitration cycle. Ownership
  // alone performs no read; hazards and serialized busy/claim checks still
  // gate ov_xr_en, and retired VMU gathering retains the higher priority.
  assign ov_port4_req = !flush_spec_d1_q && !ov_partial_killed &&
      ((((ov_state_q == OV_IDLE) || (ov_state_q == OV_OUT)) && (|ov_pend_q)) ||
       (ov_state_q == OV_CHK) || (ov_state_q == OV_RD0));
  assign ov_port4_busy = !port4_grant[0] || vmu_busy_q || vhead_port_claim_q;
  vec_vrf_read_arbiter u_port4_arbiter (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_request({vmu_xr_req, vhead_vrf_read_req, ov_port4_req}),
      .i_read({vmu_xr_en, vhead_vrf_read_en, ov_xr_en}),
      .o_grant(port4_grant)
  );
  assign ov_xr_en = !ov_port4_busy && !flush_spec_d1_q && !ov_partial_killed &&
      (((ov_state_q == OV_CHK) && !ov_hazard) || (ov_state_q == OV_RD0));
  assign xr_addr = port4_grant[2] ? vmu_xr_addr :
                   port4_grant[1] ? vhead_vrf_read_addr :
                   (ov_state_q == OV_RD0) ? 5'd0 : ov_vs2;

  assign ov_done = ov_result_selected && i_grant;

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

  // Only the output state waits for a grant. Compute its successor
  // from the pending tags while the bus chooses a producer. A flush
  // that kills this tag still clears it without a grant.
  wire  ov_cancel = flush_spec_d1_q || ov_partial_killed;
  (* keep = "true" *)logic ov_local_update;
  assign ov_local_update = ov_cancel || (ov_state_q != OV_OUT);
  wire ov_update = ov_local_update || ov_done;
  ov_state_e ov_next;
  always_comb begin
    unique case (ov_state_q)
      OV_IDLE, OV_OUT: ov_next = ov_next_ready ? OV_CHK : OV_IDLE;
      OV_CHK: begin
        if (ov_hazard || ov_port4_busy) ov_next = OV_CHK;
        else if (!ov_is_mask_red) ov_next = OV_CAP_MV;
        else if (ov_masked) ov_next = OV_RD0;
        else ov_next = OV_ST1;
      end
      OV_CAP_MV, OV_REDUCE: ov_next = OV_OUT;
      OV_RD0: ov_next = ov_port4_busy ? OV_RD0 : OV_ST1;
      OV_ST1: ov_next = OV_ST2;
      OV_ST2: ov_next = OV_REDUCE;
      default: ov_next = OV_IDLE;
    endcase
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ov_state_q  <= OV_IDLE;
      ov_s2_cap_q <= 1'b0;
    end else begin
      if (ov_update) ov_state_q <= ov_cancel ? OV_IDLE : ov_next;
      if (ov_cancel) ov_s2_cap_q <= 1'b0;
      else if (ov_state_q == OV_CHK && !ov_hazard && !ov_port4_busy) ov_s2_cap_q <= 1'b0;
      else if (ov_state_q == OV_RD0) ov_s2_cap_q <= 1'b1;
    end
  end

  // Off-head datapath registers. A granted output may capture the next tag;
  // the retiring result retains its old tag and value through that edge.
  always_ff @(posedge i_clk) begin
    if ((ov_state_q == OV_IDLE) || ov_done) begin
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

  always_comb begin
    ov_complete       = '0;
    ov_complete.valid = (ov_state_q == OV_OUT) && !flush_spec_d1_q && !i_flush_en;
    ov_complete.tag   = ov_tag_q;
    ov_complete.value = riscv_pkg::ValW'(ov_res_q);
  end

// verilog_format: on
