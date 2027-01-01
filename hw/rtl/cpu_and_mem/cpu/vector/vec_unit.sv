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
  The vector unit:
    - Per-ROB-tag instruction word, write-range metadata and class flags
      (is_varith_q, head_xs_q, ov_pend_q, is_vmem_q) plus the allocated VMT
      index of each vector memory op.
    - An 8-entry queue (VIQ) filled when a vector arithmetic entry retires,
      feeding vec_engine with pipelined group ALU issue and
      register-independent overlap with vec_vmu.
    - Off-head vector-to-scalar execution (VTOX: vmv.x.s, vcpop.m, vfirst.m;
      VTOF: vfmv.f.s, NaN-boxed) completing on CDB slot 6 once older in-flight
      vector writes to vs2 (and v0 if masked) and older vl updates have
      drained, without waiting for the ROB head or the whole backend to drain.
    - Optional head scalar-FP operand service for standalone callers; cpu_ooo
      supplies OPFVF operands through FP_RS and the commit value instead. OP-VE
      element-group alignment checks of architectural vl and vstart.
    - Head-executed legality and translation for vector loads and stores
      (vec_head_mmu) completing on CDB slot 6, paired with the sector memory
      engine (vec_vmu) on the hart's coherence line client, which runs a span
      after retirement and strided, indexed or segment elements one at a
      time at the head. With STRIDE_SPAN = 1, an unmasked load of aligned
      words eight bytes apart inside one page is a span too.
*/
module vec_unit #(
    parameter int unsigned VLEN = 256,
    parameter bit CACHED_TIER_EN = 1'b1,
    // 0 keeps one command in vec_vmu at a time (comparison configuration)
    parameter bit VMU_CONCURRENT = 1'b1,
    parameter bit FP_ROLLING = vec_pkg::FpRolling,
    // Issue an eligible FP instruction beside a live packed dot
    parameter bit DOT_FP_PAIR = vec_pkg::DotFpPair,
    localparam bit Pair = DOT_FP_PAIR && (VLEN == 256 || VLEN == 512) && riscv_pkg::VectorDot4,
    // 1 lets a retired load read memory beside older vector arithmetic
    parameter bit EARLY_LOAD = vec_pkg::EarlyLoad,
    // 1 runs a stride-8 word load inside one page as a span
    parameter bit STRIDE_SPAN = vec_pkg::StrideSpan,
    // Reuse a memory context, and free a load's registers, one cycle earlier
    parameter bit FAST_TURN = vec_pkg::FastTurn,
    parameter int unsigned VECTOR_FP_LANES = (VLEN >= 256) ? 4 : 2,
    localparam int unsigned XLEN = riscv_pkg::XLEN,
    localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14,
    localparam int unsigned PhysAddrBits = riscv_pkg::PhysAddrBits
) (
    input  logic                                                 i_clk,
    input  logic                                                 i_rst,
    input  logic                                                 i_fatal_stop,
    // Slot-1 allocation
    input  logic                                                 i_alloc,
    input  logic                    [                  TagW-1:0] i_alloc_tag,
    input  logic                                                 i_alloc_is_varith,
    input  logic                                                 i_alloc_fault,
    input  logic                                                 i_alloc_is_vtox,
    input  logic                                                 i_alloc_is_vmem,
    input  logic                                                 i_alloc_is_vload,
    input  logic                                                 i_alloc_is_vcfg,
    input  logic                    [                       8:0] i_alloc_vtype,
    input  logic                    [               VmtIdxW-1:0] i_alloc_vmt_idx,
    input  logic                    [                      31:0] i_alloc_insn,
    // Slot-2 allocation (never a vector instruction): clears the flags of its tag
    input  logic                                                 i_alloc_2,
    input  logic                    [                  TagW-1:0] i_alloc_tag_2,
    // Registered commit bus (slot 1; vector ops never retire as slot 2)
    input  logic                                                 i_commit_valid,
    input  logic                    [                  TagW-1:0] i_commit_tag,
    input  logic                                                 i_commit_exception,
    input  logic                    [                      63:0] i_commit_value,
    input  logic                                                 i_vcfg_commit_valid,
    // Architectural vl, vtype ({vill, vtype[7:0]}), Zvvm input formats and vstart
    input  logic                    [                      15:0] i_vl,
    input  logic                    [                       8:0] i_vtype,
    input  logic                    [                       1:0] i_altfmt = 2'b00,
    input  logic                    [                      15:0] i_vstart,
    input  logic                    [                       1:0] i_vxrm,
    output logic                                                 o_vxsat_set,
    output logic                                                 o_vtox_commit,
    // frm for each queued instruction, and the FP exception flags of the
    // active elements, one pulse per instruction that raises any
    input  logic                    [                       2:0] i_frm,
    output logic                                                 o_fp_flags_valid,
    output logic                    [                       4:0] o_fp_flags,
    // Optional standalone OPFVF scalar service (cpu_ooo ties this request low):
    // read at the ROB head through the register files' extra read port (o_rf_read_addr)
    input  logic                                                 i_alloc_is_vfscalar,
    input  logic                    [                      63:0] i_fp_read_data,
    // ROB head & ordering inputs
    input  logic                    [                  TagW-1:0] i_head_tag,
    input  logic                                                 i_rob_empty,
    input  logic                                                 i_head_safe,
    input  logic                                                 i_flush_all,
    input  logic                                                 i_flush_spec,
    input  logic                                                 i_flush_en,
    input  logic                    [                  TagW-1:0] i_flush_tag,
    input  logic                                                 i_csr_wb_pending,
    input  logic                                                 i_sq_committed_empty,
    input  logic                                                 i_int_take_armed,
    // Register files' extra read port: the integer rs1 of VLOAD/VSTORE, or
    // the f-register scalar of an OPFVF instruction at the head
    output logic                                                 o_rf_read_en,
    output logic                    [                       4:0] o_rf_read_addr,
    input  logic                    [       riscv_pkg::ValW-1:0] i_rf_read_data,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: the pointer mode and ddc's decode for the memory head's check
    input  logic                                                 i_rvy_int_mode = 1'b0,
    input  riscv_pkg::yacc_t                                     i_rvy_ddc_acc = '0,
    input  logic                                                 i_rvy_ddc_settling = 1'b0,
`endif
    // Data-translation state & walker port
    input  logic                                                 i_translate,
    input  logic                                                 i_eff_priv_u,
    input  logic                                                 i_sum,
    input  logic                                                 i_mxr,
    input  riscv_pkg::pm_mode_t                                  i_pm_mode,
    input  logic                                                 i_tlb_invalidate,
    output logic                                                 o_walk_req_valid,
    input  logic                                                 i_walk_req_ready,
    output logic                    [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input  logic                                                 i_walk_resp_valid,
    input  riscv_pkg::ptw_resp_t                                 i_walk_resp,
    // VMT range write & completion
    output logic                                                 o_vmt_range_valid,
    output logic                    [               VmtIdxW-1:0] o_vmt_range_idx,
    output logic                    [                  SegW-1:0] o_vmt_range_seg0,
    output logic                    [                  SegW-1:0] o_vmt_range_seg1,
    output logic                    [   riscv_pkg::VmtDepth-1:0] o_vmt_done_mask,
    // Coherence line-client port (identities 2..7)
    output logic                                                 o_lc_req_valid,
    input  logic                                                 i_lc_req_ready,
    output logic                                                 o_lc_req_write,
    output logic                    [          PhysAddrBits-1:0] o_lc_req_addr,
    output logic                    [                     255:0] o_lc_req_data,
    output logic                    [                      31:0] o_lc_req_mask,
    output logic                    [                       3:0] o_lc_req_id,
    input  logic                                                 i_lc_resp_valid,
    input  logic                    [                       3:0] i_lc_resp_id,
    input  logic                    [                     255:0] i_lc_resp_data,
    input  logic                                                 i_lc_resp_error,
    // Head-executed uncached element load/store port
    input  logic                                                 i_unc_port_ready = 1'b1,
    output logic                                                 o_unc_bus_hold,
    output logic                                                 o_unc_req_valid,
    output logic                                                 o_unc_req_write,
    output logic                    [          PhysAddrBits-1:0] o_unc_req_addr,
    output riscv_pkg::mem_size_e                                 o_unc_req_size,
    // The beat's page is mapped NC or IO (vec_head_mmu)
    output logic                                                 o_unc_req_pbmt,
    output logic                    [riscv_pkg::MemDataBits-1:0] o_unc_req_wdata,
    output logic                    [riscv_pkg::MemStrbBits-1:0] o_unc_req_wstrb,
    input  logic                                                 i_unc_resp_valid = 1'b0,
    input  logic                    [riscv_pkg::MemDataBits-1:0] i_unc_resp_data = '0,
    input  logic                                                 i_unc_resp_error = 1'b0,
    // CDB slot 6 & sideband outputs
    input  logic                                                 i_grant,
    output riscv_pkg::fu_complete_t                              o_vtox_complete,
    output logic                                                 o_varith_commit,
    output logic                                                 o_vstore_commit,
    output logic                                                 o_vmem_fault_vstart_valid,
    output logic                    [                      15:0] o_vmem_fault_vstart,
    // A load wrote the VRF at the ROB head (before retiring or trapping)
    output logic                                                 o_vmem_vs_dirty,
    // A fault-only-first load retires with vl trimmed to o_vl_trim
    output logic                                                 o_vl_trim_valid,
    output logic                    [                      15:0] o_vl_trim,
    output logic                                                 o_vmem_head_shield,
    output logic                                                 o_vmem_head_fault,
    output logic                                                 o_vmu_fatal,
    output logic                    [          PhysAddrBits-1:0] o_vmu_fatal_addr,
    // Queue pressure holds only a head instruction that will enter the VIQ.
    output logic                                                 o_commit_hold,
    // Retired arithmetic may still update {fflags/FS, vxsat/VS}.
    output logic                    [                       1:0] o_csr_pending,
    // Registered observation bus. csr_file supplies event 15 locally.
    output logic                    [                      15:0] o_vec_pmu_pulse_q,
    output logic                                                 o_idle
);
  localparam logic [2:0] ZvvmEnabled = riscv_pkg::zvvm_datapaths(1'b1, VLEN);
  localparam bit ZvvmComputeEnabled = riscv_pkg::zvvm_compute_enabled(1'b1, VLEN);

  localparam int unsigned Depth = 8;
  localparam int unsigned VlenBytes = VLEN / 8;
  localparam int unsigned ByteBits = $clog2(VlenBytes);
  localparam int unsigned ClassW = ZvvmComputeEnabled ? 4 : 3;

  function automatic logic [31:0] vec_grp_mask(input logic [4:0] base, input logic [3:0] cnt);
    logic [31:0] m;
    m = 32'd0;
    for (int i = 0; i < 8; i++) if (4'(i) < cnt) m[5'(base+5'(i))] = 1'b1;
    vec_grp_mask = m;
  endfunction

  function automatic logic [31:0] vec_aligned_mask(input logic [4:0] base,
                                                   input logic [1:0] log2_n);
    unique case (log2_n)
      2'd0: vec_aligned_mask = 32'h0000_0001 << base;
      2'd1: vec_aligned_mask = 32'h0000_0003 << {base[4:1], 1'b0};
      2'd2: vec_aligned_mask = 32'h0000_000F << {base[4:2], 2'b00};
      default: vec_aligned_mask = 32'h0000_00FF << {base[4:3], 3'b000};
    endcase
  endfunction

  function automatic logic [3:0] aligned_group_parts(
      input logic [4:0] reg_idx, input logic [4:0] base, input logic [1:0] log2_n);
    aligned_group_parts[3] = reg_idx[4:3] == base[4:3];
    aligned_group_parts[2] = (&log2_n) || (reg_idx[2] == base[2]);
    aligned_group_parts[1] = log2_n[1] || (reg_idx[1] == base[1]);
    aligned_group_parts[0] = (|log2_n) || (reg_idx[0] == base[0]);
  endfunction

  // Pre-decoded register-span (2-bit log2 aligned group size) and issue-class
  // metadata for a dispatched vector arithmetic instruction under its tracked
  // vtype. At VLEN 512, is_mx extends the eight-register destination
  // code to sixteen. Keep it through commit, past the head check.
  //   {[is_mx (MSB when ZvvmComputeEnabled),] is_crypto, is_fp_exec, is_extra,
  //    rd_v0, has_vs2, vs2_log2[1:0], has_vs1, vs1_log2[1:0], wr_log2[1:0]}
  function automatic logic [8+ClassW:0] vec_arith_meta(input logic [31:0] insn,
                                                       input logic [8:0] vtype);
    logic [6:0] opc;
    logic [5:0] f6;
    logic [2:0] f3, lmul;
    logic [1:0] sew;
    logic [4:0] vs1;
    logic vm, is_opve, is_iv, is_mv, is_fp, is_whole, is_widen, is_awide, is_ei16;
    logic is_ext, is_scalar_key;
    logic is_int_red, is_fp_red, is_mask_dest, is_smove, no_vs2, has_vs1, rd_v0;
    logic is_extra, is_fp_exec, is_crypto, is_mx;
    logic [ClassW-1:0] meta_class;
    logic [1:0] p0, p1, p16, pext, pwhole;
    logic [1:0] wr_log2, vs2_log2, vs1_log2;
    opc  = insn[6:0];
    f6   = insn[31:26];
    vm   = insn[25];
    vs1  = insn[19:15];
    f3   = insn[14:12];
    sew  = vtype[4:3];
    lmul = vtype[2:0];
    unique case (lmul)
      3'b000:  {p0, p1} = {2'd0, 2'd1};
      3'b001:  {p0, p1} = {2'd1, 2'd2};
      3'b010:  {p0, p1} = {2'd2, 2'd3};
      3'b011:  {p0, p1} = {2'd3, 2'd3};
      default: {p0, p1} = {2'd0, 2'd0};
    endcase
    unique case (sew)
      2'd0:    p16 = p1;
      2'd1:    p16 = p0;
      2'd2:    p16 = (lmul == 3'b010) ? 2'd1 : (lmul == 3'b011) ? 2'd2 : 2'd0;
      default: p16 = (lmul == 3'b011) ? 2'd1 : 2'd0;
    endcase
    unique case ({
      vs1[2:1], lmul
    })
      {2'd2, 3'b011} : pext = 2'd1;
      {2'd3, 3'b010} : pext = 2'd1;
      {2'd3, 3'b011} : pext = 2'd2;
      default: pext = 2'd0;
    endcase
    unique case (vs1[2:0])
      3'd1:    pwhole = 2'd1;
      3'd3:    pwhole = 2'd2;
      3'd7:    pwhole = 2'd3;
      default: pwhole = 2'd0;
    endcase
    is_opve = (opc == riscv_pkg::OPC_OP_VE);
    is_iv = !is_opve && ((f3 == 3'd0) || (f3 == 3'd3) || (f3 == 3'd4));
    is_mv = !is_opve && ((f3 == 3'd2) || (f3 == 3'd6));
    is_fp = !is_opve && ((f3 == 3'd1) || (f3 == 3'd5));
    is_whole = !is_opve && (f3 == 3'd3) && (f6 == 6'h27);
    is_ext = !is_opve && (f3 == 3'd2) && (f6 == 6'h12) && (vs1[4:3] == 2'b00);
    is_scalar_key = is_opve && (f6 == 6'h29);
    is_widen = (is_mv && (f6 >= 6'h30)) || (is_iv && (f6 == 6'h35)) ||
        (is_fp && ((f6 >= 6'h30) || (f6 == 6'h12 && vs1[4:3] == 2'd1)));
    // Selector 29 also reserves the full FP32 group at short vl.
    is_awide = riscv_pkg::vector_bf16_narrow(insn) || (is_iv && (f6 >= 6'h2c) && (f6 <= 6'h2f)) ||
        (is_mv && (f6 >= 6'h34) && (f6 <= 6'h37)) ||
        (is_fp && ((f6 == 6'h34) || (f6 == 6'h36) || (f6 == 6'h12 && vs1[4:3] == 2'd2)));
    is_ei16 = !is_opve && (f3 == 3'd0) && (f6 == 6'h0e);
    is_int_red = (!is_opve && (f3 == 3'd2) && (f6 < 6'd8)) ||
        (!is_opve && (f3 == 3'd0) && ((f6 == 6'h30) || (f6 == 6'h31)));
    is_fp_red = !is_opve && (f3 == 3'd1) &&
        (f6 == 6'd1 || f6 == 6'd3 || f6 == 6'd5 || f6 == 6'd7 || f6 == 6'h31 || f6 == 6'h33);
    is_mask_dest = (is_iv && ((f6[5:3] == 3'b011) || (f6 == 6'h11) || (f6 == 6'h13))) ||
        (is_mv && (f3 == 3'd2) && ((f6[5:3] == 3'b011) || (f6 == 6'h14 && vs1 < 5'd16))) ||
        (is_fp && (f6 >= 6'h18) && (f6 <= 6'h1f));
    is_smove = (!is_opve && (f3 == 3'd6) && (f6 == 6'h10)) ||
        (!is_opve && (f3 == 3'd5) && (f6 == 6'h10));
    no_vs2 = is_smove || ((is_iv || is_fp) && (f6 == 6'h17) && vm) ||
        (is_mv && (f3 == 3'd2) && (f6 == 6'h14) && (vs1 == 5'd17));
    // AES encodes a suboperation or round number here, as does vgmul.
    has_vs1 = is_opve ? f6 >= 6'h2c : (f3 == 3'd0) ||
        ((f3 == 3'd1) && (f6 != 6'h12) && (f6 != 6'h13)) ||
        ((f3 == 3'd2) && (f6 != 6'h12) && (f6 != 6'h14));
    is_extra = riscv_pkg::vector_int_exec_ok(insn);
    is_fp_exec = riscv_pkg::vector_fp_ok(insn) && !(f3 == 3'd1 && f6 == 6'h10);
    is_crypto = riscv_pkg::vector_crypto_ok(insn);
    is_mx = riscv_pkg::vector_matrix_ok(insn, ZvvmEnabled[1], ZvvmEnabled[2]);
    rd_v0 = !is_opve && !vm;

    if (is_whole) wr_log2 = pwhole;
    else if (is_int_red || is_fp_red || is_mask_dest || is_smove) wr_log2 = 2'd0;
    else if (is_widen) wr_log2 = p1;
    else wr_log2 = p0;

    if (is_whole) vs2_log2 = pwhole;
    else if (is_scalar_key) vs2_log2 = 2'd0;
    else if (is_ext) vs2_log2 = pext;
    else if (is_awide) vs2_log2 = p1;
    else vs2_log2 = p0;

    if (is_ei16) vs1_log2 = p16;
    else if (is_int_red || is_fp_red) vs1_log2 = 2'd0;
    else vs1_log2 = p0;

    if (ZvvmComputeEnabled && is_mx) begin
      wr_log2    = (VLEN == 128) ? 2'd2 : 2'd3;
      vs2_log2   = p0;
      vs1_log2   = p0;
      rd_v0      = 1'b0;
      no_vs2     = 1'b0;
      has_vs1    = 1'b1;
      is_extra   = 1'b0;
      is_fp_exec = 1'b0;
      is_crypto  = 1'b0;
    end

    meta_class = '0;
    meta_class[2:0] = {is_crypto, is_fp_exec, is_extra};
    if (ZvvmComputeEnabled) meta_class[ClassW-1] = is_mx;
    vec_arith_meta = {meta_class, rd_v0, !no_vs2, vs2_log2, has_vs1, vs1_log2, wr_log2};
  endfunction

  localparam int unsigned RobDepth = riscv_pkg::ReorderBufferDepth;

  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    // Tags on the same side of the head retain numeric order. Crossing the
    // wrap boundary reverses that order; equal tags are never younger.
    is_younger = (entry_tag > flush_tag) ^ (entry_tag < head) ^ (flush_tag < head);
  endfunction

  logic [31:0] insn_q[RobDepth];
  logic [VmtIdxW-1:0] vmt_idx_by_tag_q[RobDepth];
  // Packed off-head VTOX/VTOF metadata per ROB tag (pre-decoded in alloc_q):
  //   {sew[1:0], vs2[4:0], is_fp_mv, is_mask_red, is_first, masked}
  logic [10:0] vtox_meta_q[RobDepth];
  logic [4:0] rob_vd_q[RobDepth];
  logic [1:0] rob_wlog2_q[RobDepth];
  // Dedicated off-head copy keeps rob_meta_q a single-read table.
  logic [RobDepth-1:0] rob_half_q;
  // Packed commit-time VIQ metadata per ROB tag (single read port at i_commit_tag):
  //   {vs2[4:0], vs1[4:0], class[ClassW-1:0], rd_v0, has_vs2, vs2_log2[1:0],
  //    has_vs1, vs1_log2[1:0]}
  logic [16+ClassW:0] rob_meta_q[RobDepth];
  logic [RobDepth-1:0] is_varith_q, head_xs_q, head_mx_q, is_vmem_q;
  logic [RobDepth-1:0] vtox_retire_q, ov_pend_q;
  logic [RobDepth-1:0] rob_vwrite_q, rob_vload_q, rob_wr_v0_q, rob_vl_chg_q;
  logic vtox_done, ov_done, ov_accept;
  logic [TagW-1:0] vtox_tag_q, ov_tag_q, ov_pick_tag;
  logic vhead_cdb_done, vhead_cdb_done_q;
  logic [TagW-1:0] vhead_cdb_done_tag, vhead_cdb_done_tag_q;
  logic vhead_port_claim_q;

  // Registered ROB head tag for off-head tracking and partial-flush table clears.
  logic [TagW-1:0] head_tag_q;
  logic flush_spec_d1_q;

  // One-cycle allocation pipeline for off-head tracking and VIQ metadata decode.
  logic alloc_q_valid, alloc_q_2_valid;
  logic [TagW-1:0] alloc_q_tag, alloc_q_2_tag;
  logic alloc_q_is_varith, alloc_q_is_vtox, alloc_q_is_vload, alloc_q_is_vcfg;
  logic [31:0] alloc_q_insn;
  logic [ 8:0] alloc_q_vtype;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      head_tag_q      <= '0;
      flush_spec_d1_q <= 1'b0;
      alloc_q_valid   <= 1'b0;
      alloc_q_2_valid <= 1'b0;
    end else begin
      head_tag_q      <= i_head_tag;
      flush_spec_d1_q <= i_flush_spec;
      alloc_q_valid   <= i_alloc && !i_flush_spec && !i_flush_en;
      alloc_q_2_valid <= i_alloc_2 && !i_flush_spec;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_alloc) begin
      alloc_q_tag       <= i_alloc_tag;
      alloc_q_is_varith <= i_alloc_is_varith;
      alloc_q_is_vtox   <= i_alloc_is_vtox;
      alloc_q_is_vload  <= i_alloc_is_vload;
      alloc_q_is_vcfg   <= i_alloc_is_vcfg;
      alloc_q_insn      <= i_alloc_insn;
      alloc_q_vtype     <= i_alloc_vtype;
    end
    if (i_alloc_2) alloc_q_2_tag <= i_alloc_tag_2;
  end

  logic [8+ClassW:0] alloc_meta;
  logic [ClassW-1:0] alloc_class;
  logic alloc_rd_v0, alloc_has_vs2, alloc_has_vs1, alloc_wr_v0;
  logic [1:0] alloc_vs2_log2, alloc_vs1_log2, alloc_wlog2;
  logic alloc_q_live;
  assign alloc_meta = vec_arith_meta(alloc_q_insn, alloc_q_vtype);
  assign {alloc_class, alloc_rd_v0, alloc_has_vs2, alloc_vs2_log2,
          alloc_has_vs1, alloc_vs1_log2, alloc_wlog2} = alloc_meta;
  assign alloc_wr_v0 = (alloc_q_insn[11:7] == 5'd0);
  assign alloc_q_live = alloc_q_valid && !i_flush_spec && !(i_flush_en && is_younger(
      alloc_q_tag, i_flush_tag, i_head_tag
  ));

  // Registered vhead CDB completion clear and port-4 claim so u_head_mmu
  // state never feeds is_vmem_q, ov_state_q or u_vrf LVT selects directly.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      vhead_cdb_done_q   <= 1'b0;
      vhead_port_claim_q <= 1'b0;
    end else begin
      vhead_cdb_done_q   <= vhead_cdb_done;
      vhead_port_claim_q <= !i_rob_empty && is_vmem_q[i_head_tag];
    end
  end
  always_ff @(posedge i_clk) begin
    if (vhead_cdb_done) vhead_cdb_done_tag_q <= vhead_cdb_done_tag;
  end

  // The queue consumer flag must be visible before raw retirement, one cycle
  // earlier than is_varith_q, which serves the registered commit bus. Faults
  // clear only this flag; element groups still need their head completion.
  logic [RobDepth-1:0] head_uses_viq_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) head_uses_viq_q <= '0;
    else begin
      if (i_alloc) head_uses_viq_q[i_alloc_tag] <= i_alloc_is_varith && !i_alloc_fault;
      if (i_alloc_2) head_uses_viq_q[i_alloc_tag_2] <= 1'b0;
    end
  end

  logic alloc_is_mx;
  assign alloc_is_mx = ZvvmComputeEnabled && i_alloc_is_varith && riscv_pkg::vector_matrix_ok(
      i_alloc_insn, ZvvmEnabled[1], ZvvmEnabled[2]
  );
  if (ZvvmComputeEnabled) begin : gen_head_mx
    always_ff @(posedge i_clk) begin
      if (i_rst) begin
        head_mx_q <= '0;
      end else begin
        if (vtox_done) head_mx_q[vtox_tag_q] <= 1'b0;
        if (i_alloc) head_mx_q[i_alloc_tag] <= alloc_is_mx;
        if (i_alloc_2) head_mx_q[i_alloc_tag_2] <= 1'b0;
      end
    end
  end else begin : gen_no_head_mx
    assign head_mx_q = '0;
    logic unused_altfmt;
    assign unused_altfmt = &{1'b0, i_altfmt, alloc_is_mx};
  end

  // Direct head-visible per-ROB-tag tables (unchanged from allocation cycle).
  always_ff @(posedge i_clk) begin
    if (i_alloc) begin
      insn_q[i_alloc_tag]           <= i_alloc_insn;
      vmt_idx_by_tag_q[i_alloc_tag] <= i_alloc_vmt_idx;
    end
    // Every allocation of a tag rewrites its flags, so a flag left by a
    // squashed vector instruction never describes a later one.
    if (i_rst) begin
      head_xs_q <= '0;
      is_vmem_q <= '0;
    end else begin
      if (vtox_done) head_xs_q[vtox_tag_q] <= 1'b0;
      if (vhead_cdb_done_q) is_vmem_q[vhead_cdb_done_tag_q] <= 1'b0;
      if (i_alloc) begin
        head_xs_q[i_alloc_tag] <= i_alloc_is_vfscalar ||
            (i_alloc_is_varith && (i_alloc_insn[6:0] == riscv_pkg::OPC_OP_VE)) || alloc_is_mx;
        is_vmem_q[i_alloc_tag] <= i_alloc_is_vmem;
      end
      if (i_alloc_2) begin
        head_xs_q[i_alloc_tag_2] <= 1'b0;
        is_vmem_q[i_alloc_tag_2] <= 1'b0;
      end
    end
  end

  // Pipelined commit-time and off-head metadata tables (populated one cycle
  // after allocation, before earliest registered commit).
  logic alloc_vtox_is_mask_red;
  assign alloc_vtox_is_mask_red =
      (alloc_q_insn[14:12] == 3'b010) && (alloc_q_insn[19:15] != 5'b00000);
  always_ff @(posedge i_clk) begin
    if (alloc_q_valid) begin
      vtox_meta_q[alloc_q_tag] <= {
        alloc_q_vtype[4:3],
        alloc_q_insn[24:20],
        alloc_q_insn[14:12] == 3'b001,
        alloc_vtox_is_mask_red,
        alloc_q_insn[19:15] == 5'b10001,
        alloc_vtox_is_mask_red && !alloc_q_insn[25]
      };
      rob_vd_q[alloc_q_tag] <= alloc_q_insn[11:7];
      rob_wlog2_q[alloc_q_tag] <= alloc_wlog2;
      rob_half_q[alloc_q_tag] <= VLEN == 512 && ZvvmComputeEnabled && alloc_class[ClassW-1];
      rob_meta_q[alloc_q_tag] <= {
        alloc_q_insn[24:20],
        alloc_q_insn[19:15],
        alloc_class,
        alloc_rd_v0,
        alloc_has_vs2,
        alloc_vs2_log2,
        alloc_has_vs1,
        alloc_vs1_log2
      };
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      is_varith_q   <= '0;
      vtox_retire_q <= '0;
    end else begin
      if (alloc_q_valid) begin
        is_varith_q[alloc_q_tag]   <= alloc_q_is_varith;
        vtox_retire_q[alloc_q_tag] <= alloc_q_is_vtox;
      end
      if (alloc_q_2_valid) begin
        is_varith_q[alloc_q_2_tag]   <= 1'b0;
        vtox_retire_q[alloc_q_2_tag] <= 1'b0;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ov_pend_q    <= '0;
      rob_vwrite_q <= '0;
      rob_vload_q  <= '0;
      rob_wr_v0_q  <= '0;
      rob_vl_chg_q <= '0;
    end else if (i_flush_spec) begin
      ov_pend_q    <= '0;
      rob_vwrite_q <= '0;
      rob_vload_q  <= '0;
      rob_wr_v0_q  <= '0;
      rob_vl_chg_q <= '0;
    end else begin
      if (i_flush_en) begin
        for (int t = 0; t < RobDepth; t++) begin
          if (is_younger(TagW'(t), i_flush_tag, head_tag_q)) begin
            ov_pend_q[t]    <= 1'b0;
            rob_vwrite_q[t] <= 1'b0;
            rob_vload_q[t]  <= 1'b0;
            rob_wr_v0_q[t]  <= 1'b0;
            rob_vl_chg_q[t] <= 1'b0;
          end
        end
      end
      if (ov_accept) ov_pend_q[ov_pick_tag] <= 1'b0;
      if (i_commit_valid) begin
        rob_vwrite_q[i_commit_tag] <= 1'b0;
        rob_vload_q[i_commit_tag]  <= 1'b0;
        rob_wr_v0_q[i_commit_tag]  <= 1'b0;
        rob_vl_chg_q[i_commit_tag] <= 1'b0;
      end
      if (alloc_q_live) begin
        ov_pend_q[alloc_q_tag]    <= alloc_q_is_vtox;
        rob_vwrite_q[alloc_q_tag] <= alloc_q_is_varith;
        rob_vload_q[alloc_q_tag]  <= alloc_q_is_vload;
        rob_wr_v0_q[alloc_q_tag]  <= alloc_q_is_varith && alloc_wr_v0;
        rob_vl_chg_q[alloc_q_tag] <= alloc_q_is_vcfg || alloc_q_is_vload;
      end
      if (alloc_q_2_valid) begin
        ov_pend_q[alloc_q_2_tag]    <= 1'b0;
        rob_vwrite_q[alloc_q_2_tag] <= 1'b0;
        rob_vload_q[alloc_q_2_tag]  <= 1'b0;
        rob_wr_v0_q[alloc_q_2_tag]  <= 1'b0;
        rob_vl_chg_q[alloc_q_2_tag] <= 1'b0;
      end
    end
  end

  assign o_vtox_commit = i_commit_valid && vtox_retire_q[i_commit_tag] && !i_commit_exception;

  logic varith_commit_only;
  logic vhead_retire_vload, vhead_retire_vstore;
  assign varith_commit_only = i_commit_valid && is_varith_q[i_commit_tag] && !i_commit_exception;
  assign o_varith_commit    = varith_commit_only || vhead_retire_vload;
  assign o_vstore_commit    = vhead_retire_vstore;

  // Shared VRF memory-side read & write ports on u_engine
  logic [4:0] xr_addr;
  logic [VLEN-1:0] xr_data;
  logic vmu_xr_en, vmu_xr_req, vhead_vrf_read_req;
  logic [2:0] port4_grant;
  logic ov_port4_req;
  logic [4:0] vmu_xr_addr;
  logic vhead_vrf_read_en;
  logic [4:0] vhead_vrf_read_addr;
  logic vmu_xw_en;
  logic [4:0] vmu_xw_addr;
  logic [VLEN-1:0] vmu_xw_data;
  logic [VlenBytes-1:0] vmu_xw_be;
  logic vhead_vrf_write_en;
  logic [4:0] vhead_vrf_write_addr;
  logic [VLEN-1:0] vhead_vrf_write_data;
  logic [VlenBytes-1:0] vhead_vrf_write_be;
  logic xw_en;
  logic [4:0] xw_addr;
  logic [VLEN-1:0] xw_data;
  logic [VlenBytes-1:0] xw_be;
  assign xw_en   = vmu_xw_en || vhead_vrf_write_en;
  assign xw_addr = vmu_xw_en ? vmu_xw_addr : vhead_vrf_write_addr;
  assign xw_data = vmu_xw_en ? vmu_xw_data : vhead_vrf_write_data;
  assign xw_be   = vmu_xw_en ? vmu_xw_be : vhead_vrf_write_be;

  // Descriptor queue between vec_head_mmu and vec_vmu
  logic vmem_desc_valid_q;
  logic [riscv_pkg::VmtPpnBits-1:0] vmem_desc_ppn0_q, vmem_desc_ppn1_q;
  logic [11:0] vmem_desc_page_offset_q;
  logic [15:0] vmem_desc_first_elem_q, vmem_desc_last_elem_q;
  logic [1:0] vmem_desc_eew_log2_q;
  logic vmem_desc_run_sector_q, vmem_desc_stride2_q;
  logic [VLEN-1:0] vmem_desc_active_mask_q;
  logic vmem_desc_is_store_q;
  logic [4:0] vmem_desc_vd_vs3_q;
  logic [VmtIdxW-1:0] vmem_desc_vmt_idx_q;
  logic vmem_desc_free_vmt_q;
  logic [SegW-1:0] vmem_desc_seg0_q, vmem_desc_seg1_q;
  logic vmem_tail_valid_q, vmem_desc_valid_d, vmem_tail_valid_d;
  logic head_desc_reserved;
  typedef struct packed {
    logic [riscv_pkg::VmtPpnBits-1:0] ppn0;
    logic [riscv_pkg::VmtPpnBits-1:0] ppn1;
    logic [11:0] page_offset;
    logic [15:0] first_elem;
    logic [15:0] last_elem;
    logic [1:0] eew_log2;
    logic [VLEN-1:0] active_mask;
    logic [4:0] vd_vs3;
    logic [VmtIdxW-1:0] vmt_idx;
    logic [SegW-1:0] seg0;
    logic [SegW-1:0] seg1;
  } vmem_data_t;
  typedef struct packed {
    logic is_store;
    logic run_sector;
    logic stride2;
    logic free_vmt;
    logic [31:0] mask;
  } vmem_ctrl_t;
  typedef struct packed {
    logic [riscv_pkg::VmtPpnBits-1:0] ppn0;
    logic [riscv_pkg::VmtPpnBits-1:0] ppn1;
    logic [11:0] page_offset;
    logic [15:0] first_elem;
    logic [15:0] last_elem;
    logic [1:0] eew_log2;
    logic [VLEN-1:0] active_mask;
    logic is_store;
    logic run_sector;
    logic stride2;
    logic [4:0] vd_vs3;
    logic [VmtIdxW-1:0] vmt_idx;
    logic free_vmt;
    logic [SegW-1:0] seg0;
    logic [SegW-1:0] seg1;
    logic [31:0] mask;
  } vmem_desc_t;
  vmem_data_t vmem_head_data, vmem_tail_data, desc_launch_data;
  // Plain vectors: native Yosys drops the array dimension of a variable
  // declared with a packed struct type.
  logic [$bits(vmem_head_data)-1:0] vmem_data_q[2];
  vmem_ctrl_t vmem_head_ctrl_q, vmem_tail_ctrl_q, desc_launch_ctrl;
  vmem_desc_t vmem_head_q, vmem_tail_q;
  (* max_fanout = 64 *)logic vmem_rd_q;
  logic vmem_wr;
  assign vmem_wr                 = vmem_rd_q ^ vmem_desc_valid_q ^ vmem_tail_valid_q;
  assign vmem_head_data          = vmem_data_q[vmem_rd_q];
  assign vmem_tail_data          = vmem_data_q[!vmem_rd_q];
  assign vmem_head_q.ppn0        = vmem_head_data.ppn0;
  assign vmem_head_q.ppn1        = vmem_head_data.ppn1;
  assign vmem_head_q.page_offset = vmem_head_data.page_offset;
  assign vmem_head_q.first_elem  = vmem_head_data.first_elem;
  assign vmem_head_q.last_elem   = vmem_head_data.last_elem;
  assign vmem_head_q.eew_log2    = vmem_head_data.eew_log2;
  assign vmem_head_q.active_mask = vmem_head_data.active_mask;
  assign vmem_head_q.run_sector  = vmem_head_ctrl_q.run_sector;
  assign vmem_head_q.stride2     = vmem_head_ctrl_q.stride2;
  assign vmem_head_q.is_store    = vmem_head_ctrl_q.is_store;
  assign vmem_head_q.vd_vs3      = vmem_head_data.vd_vs3;
  assign vmem_head_q.vmt_idx     = vmem_head_data.vmt_idx;
  assign vmem_head_q.free_vmt    = vmem_head_ctrl_q.free_vmt;
  assign vmem_head_q.seg0        = vmem_head_data.seg0;
  assign vmem_head_q.seg1        = vmem_head_data.seg1;
  assign vmem_head_q.mask        = vmem_head_ctrl_q.mask;
  assign vmem_tail_q.ppn0        = vmem_tail_data.ppn0;
  assign vmem_tail_q.ppn1        = vmem_tail_data.ppn1;
  assign vmem_tail_q.page_offset = vmem_tail_data.page_offset;
  assign vmem_tail_q.first_elem  = vmem_tail_data.first_elem;
  assign vmem_tail_q.last_elem   = vmem_tail_data.last_elem;
  assign vmem_tail_q.eew_log2    = vmem_tail_data.eew_log2;
  assign vmem_tail_q.active_mask = vmem_tail_data.active_mask;
  assign vmem_tail_q.run_sector  = vmem_tail_ctrl_q.run_sector;
  assign vmem_tail_q.stride2     = vmem_tail_ctrl_q.stride2;
  assign vmem_tail_q.is_store    = vmem_tail_ctrl_q.is_store;
  assign vmem_tail_q.vd_vs3      = vmem_tail_data.vd_vs3;
  assign vmem_tail_q.vmt_idx     = vmem_tail_data.vmt_idx;
  assign vmem_tail_q.free_vmt    = vmem_tail_ctrl_q.free_vmt;
  assign vmem_tail_q.seg0        = vmem_tail_data.seg0;
  assign vmem_tail_q.seg1        = vmem_tail_data.seg1;
  assign vmem_tail_q.mask        = vmem_tail_ctrl_q.mask;
  assign vmem_desc_ppn0_q        = vmem_head_q.ppn0;
  assign vmem_desc_ppn1_q        = vmem_head_q.ppn1;
  assign vmem_desc_page_offset_q = vmem_head_q.page_offset;
  assign vmem_desc_first_elem_q  = vmem_head_q.first_elem;
  assign vmem_desc_last_elem_q   = vmem_head_q.last_elem;
  assign vmem_desc_eew_log2_q    = vmem_head_q.eew_log2;
  assign vmem_desc_active_mask_q = vmem_head_q.active_mask;
  assign vmem_desc_run_sector_q  = vmem_head_q.run_sector;
  assign vmem_desc_stride2_q     = vmem_head_q.stride2;
  assign vmem_desc_is_store_q    = vmem_head_q.is_store;
  assign vmem_desc_vd_vs3_q      = vmem_head_q.vd_vs3;
  assign vmem_desc_vmt_idx_q     = vmem_head_q.vmt_idx;
  assign vmem_desc_free_vmt_q    = vmem_head_q.free_vmt;
  assign vmem_desc_seg0_q        = vmem_head_q.seg0;
  assign vmem_desc_seg1_q        = vmem_head_q.seg1;

  logic vmu_idle, vmu_idle_next, vmu_ready, vmu_done, vmu_cmd_valid;
  logic vmu_run_error, vmu_run_error_upper;
  logic vmu_store_busy;
  logic [31:0] vmu_load_mask, vmu_store_mask;
  logic [63:0] vmu_ctx_mask;
  logic [1:0] vmu_ctx_load_kept, vmu_ctx_store_kept;
  // Queued arithmetic that is older than the waiting descriptor and than
  // each context's command (EARLY_LOAD). Bit 0: some remains if nothing
  // issues on this edge. Bit 1: some remains if one instruction does.
  logic [1:0] desc_older;
  logic [1:0][1:0] ctx_older;
  // Contexts whose load may not write yet: older arithmetic needs its registers
  logic [1:0] vmu_wb_hold;
  logic vmu_accept_ctx;
  // No memory instruction waits, or the queue head is older than it
  logic arith_may_issue;
  // The waiting descriptor is a retired load: it enters without the check
  // against arithmetic reservations (EARLY_LOAD)
  logic desc_early;
  // Those reservations are not complete: arithmetic issued in the last cycle,
  // or some that is older than the descriptor is still queued
  logic desc_wait;
  logic vmu_vmt_done_valid;
  logic [VmtIdxW-1:0] vmu_vmt_done_idx;
  logic zero_vmt_done_valid;
  logic [VmtIdxW-1:0] zero_vmt_done_idx;

  // VIQ: {insn, scalar, vl, vtype, vstart, vxrm, frm} plus precomputed class
  // and register masks for pipelined issue and engine-vs-VMU overlap.
  localparam int unsigned EntryW = 32 + 64 + 16 + 9 + 16 + 2 + 3;
  logic [EntryW-1:0] viq_q[Depth];
  logic [ClassW-1:0] viq_class_q[Depth];
  logic [31:0] viq_rw_mask_q[Depth], viq_wr_mask_q[Depth];
  logic [Depth-1:0] viq_valid_q;
  logic [$clog2(Depth)-1:0] head_q, tail_q;
  logic [$clog2(Depth):0] count_q;
  logic push, pop, issued_non_grp_q;
  logic queue_pressure_q;
  assign o_commit_hold = queue_pressure_q && !i_rob_empty && head_uses_viq_q[i_head_tag];

  // Only the fixed-point saturating operations write vxsat. FP arithmetic
  // can write fflags. Configuration and rounding modes travel with each VIQ
  // entry, so later CSR writes cannot change an older instruction's inputs.
  function automatic logic [1:0] csr_effects(input logic [31:0] insn);
    logic integer_class;
    integer_class = (insn[14:12] == 3'b000) || (insn[14:12] == 3'b011) || (insn[14:12] == 3'b100);
    csr_effects[0] = (insn[6:0] == riscv_pkg::OPC_OP_V) && integer_class &&
        ((insn[31:28] == 4'h8) ||
         ((insn[31:26] == 6'h27) && (insn[14:12] != 3'b011)) ||
         (insn[31:27] == 5'b10111));
    csr_effects[1] = (insn[6:0] == riscv_pkg::OPC_OP_V) &&
        ((insn[14:12] == 3'b001) || (insn[14:12] == 3'b101));
  endfunction
  logic [1:0] viq_csr_q[Depth];
  logic viq_fp_overlap_q[Depth];
  logic push_fp_overlap;
  logic [1:0] active_csr_q;
  logic non_grp_busy_q;
  logic [31:0] non_grp_wr_mask_q, non_grp_rw_mask_q;
  logic eng_idle, eng_grp_ready, eng_fp_ready;
  logic eng_int_stream_ready, eng_int_final_read, eng_int_finishing;
  logic eng_crypto_stream_ready, eng_crypto_final_read;
  logic aux_idle, fp_idle, crypto_idle, seq_empty, group_empty, no_compare, pair_fp_ready;
  logic eng_pair_rd_done, eng_pair_starved;
  logic [31:0] eng_wr_mask, eng_rd_mask;

  // The memory unit's live commands own registers: a load's destination
  // group until its last VRF write, a store's source group until it is
  // captured (vmu_load_mask, vmu_store_mask, from its context registers).
  logic vmu_busy;
  // The memory unit's busy state a cycle ahead (its idle-after-this-edge
  // output and the command it accepts now), for the off-head read port.
  logic vmu_busy_q;

  logic [31:0] e_insn;
  logic [63:0] e_scalar;
  logic [15:0] e_vl, e_vstart;
  logic [8:0] e_vtype;
  logic [1:0] e_vxrm;
  logic [2:0] e_frm;
  logic [ClassW-1:0] e_class;
  logic e_is_extra, e_is_fp, e_is_crypto, e_is_mx, e_is_grp_alu;
  logic [31:0] e_rw_mask, e_wr_mask;
  logic [31:0] head_rw_mask_q, head_wr_mask_q, head_src_mask_q;
  logic [$clog2(Depth)-1:0] following_head;
  assign following_head = head_q + 1'b1;
  assign {e_insn, e_scalar, e_vl, e_vtype, e_vstart, e_vxrm, e_frm} = viq_q[head_q];
  assign e_class = viq_class_q[head_q];
  assign {e_is_crypto, e_is_fp, e_is_extra} = e_class[2:0];
  assign e_is_mx = ZvvmComputeEnabled ? e_class[ClassW-1] : 1'b0;
  assign e_is_grp_alu = (e_class == '0);
  assign e_rw_mask = head_rw_mask_q;
  assign e_wr_mask = head_wr_mask_q;

  logic vmu_hazard;
  assign vmu_hazard = |((e_rw_mask & vmu_load_mask) | (e_wr_mask & vmu_store_mask));

  // One-cycle commit staging register between the registered commit bus and
  // the VIQ arrays so i_commit_tag never fans out across mask expansion and
  // all eight VIQ entries in one cycle.
  logic cpush_valid_q;
  logic [EntryW-1:0] cpush_entry_q;
  logic [4:0] cpush_vd_q;
  logic [1:0] cpush_wlog2_q;
  logic [16+ClassW:0] cpush_meta_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) cpush_valid_q <= 1'b0;
    else cpush_valid_q <= varith_commit_only;
  end
  always_ff @(posedge i_clk) begin
    if (varith_commit_only) begin
      cpush_entry_q <= {
        insn_q[i_commit_tag], i_commit_value, i_vl, i_vtype, i_vstart, i_vxrm, i_frm
      };
      cpush_vd_q <= rob_vd_q[i_commit_tag];
      cpush_wlog2_q <= rob_wlog2_q[i_commit_tag];
      cpush_meta_q <= rob_meta_q[i_commit_tag];
    end
  end

  always_comb begin
    o_csr_pending = (varith_commit_only ? csr_effects(insn_q[i_commit_tag]) : 2'b00) |
        (cpush_valid_q ? csr_effects(cpush_entry_q[EntryW-1-:32]) : 2'b00) |
        (non_grp_busy_q ? active_csr_q : 2'b00);
    for (int q = 0; q < Depth; q++) begin
      if (viq_valid_q[q]) o_csr_pending |= viq_csr_q[q];
    end
  end

  logic [4:0] push_vs2, push_vs1;
  logic [ClassW-1:0] push_class;
  logic push_rd_v0, push_has_vs2, push_has_vs1;
  logic [1:0] push_vs2_log2, push_vs1_log2;
  logic [31:0] push_wr_mask, push_rd_mask;
  assign {push_vs2, push_vs1, push_class, push_rd_v0, push_has_vs2,
          push_vs2_log2, push_has_vs1, push_vs1_log2} = cpush_meta_q;
  assign push_wr_mask = (VLEN == 512 && ZvvmComputeEnabled && push_class[ClassW-1]) ?
      (cpush_vd_q[4] ? 32'hFFFF_0000 : 32'h0000_FFFF) :
      vec_aligned_mask(
      cpush_vd_q, cpush_wlog2_q
  );
  assign push_rd_mask = (push_has_vs2 ? vec_aligned_mask(
      push_vs2, push_vs2_log2
  ) : 32'd0) | (push_has_vs1 ? vec_aligned_mask(
      push_vs1, push_vs1_log2
  ) : 32'd0) | {31'd0, push_rd_v0};

  logic pop_grp, pop_non_grp_base, pop_int_exec, pop_fp_exec, pop_crypto_exec, pop_mx_exec;
  logic pop_non_grp;
  localparam int unsigned MulDrain = 10;

  // Predecode a possible stream successor at VIQ insertion. Explicit
  // sources include the scalar seed of a reduction and v0 when masked.
  // Only MACs (including packed dots) consume the old destination. Ordered byte writes alone
  // need no WAW stall.
  typedef struct packed {
    logic valid, mul, mac, late_z_mac, wide, single;
    logic [4:0] vd;
  } stream_t;
  stream_t push_stream, next_stream, active_stream_q;
  logic [$bits(push_stream)-1:0] viq_stream_q[Depth];
  logic [31:0] viq_src_mask_q[Depth];
  // Forms that can share the arithmetic ports: the packed dot, the three FP
  // forms that can join it, and the group forms that can follow it while the
  // FP instruction drains.
  typedef struct packed {logic dot, cvt, fma, scale, grp;} pair_class_t;
  pair_class_t push_pair;

  always_comb begin
    logic [31:0] insn;
    logic [15:0] vl, start;
    logic [ 8:0] vtype;
    logic [63:0] unused_scalar;
    logic [ 4:0] unused_rounding;
    logic [ 5:0] f6;
    logic [ 2:0] f3;
    logic mul, red, eligible, full32, full16, full8;
    logic [15:0] beats_m1;
    {insn, unused_scalar, vl, vtype, start, unused_rounding} = cpush_entry_q;
    f6 = insn[31:26];
    f3 = insn[14:12];
    push_fp_overlap = vec_pkg::vector_fp_overlap(insn) ||
        (vec_pkg::FpSumUnit && vec_pkg::vector_fp_sum(insn, vtype[4:3]));
    // All admitted OPM 101xxx forms read old vd, including packed dots.
    mul = (f3 == 2 || f3 == 6) && (f6[5:2] == 4'b1001 || f6[5:3] == 3'b101 || f6[5:3] == 3'b111);
    red = (f3 == 2 && f6 < 8) || (f3 == 0 && f6[5:1] == 5'b11000);
    beats_m1 = (vl - 16'd1) >> (3'd3 - {1'b0, vtype[4:3]});
    push_stream.valid = push_class[0] && (mul || red) && start == 0 && vl != 0;
    push_stream.mul = mul;
    push_stream.mac = mul && (f6[5:3] == 3'b101 || f6[5:2] == 4'b1111);
    push_stream.late_z_mac = mul &&
        (f6[5:2] == 4'b1111 || f6 == 6'h2d || f6 == 6'h2f ||
         f6 == 6'h28 || f6 == 6'h2a || f6 == 6'h2c || f6 == 6'h2e);
    push_stream.wide = f6[5:3] == 3'b111;
    push_stream.vd = insn[11:7];
    push_stream.single = beats_m1 == 0;
    // A full m4 panel uses four destination rows. A 32-result panel
    // also fits two whole rows at VLEN 512. No partial row may join.
    eligible = Pair && insn[6:0] == riscv_pkg::OPC_OP_V && insn[25] && !vtype[8] && start == 0 &&
        !riscv_pkg::vector_bf16(insn);
    full32 = (vtype[5:0] == 6'b010_010 && vl == 16'(VLEN / 8)) ||
        (VLEN == 512 && vtype[5:0] == 6'b010_001 && vl == 32);
    full16 = (vtype[5:0] == 6'b001_001 && vl == 16'(VLEN / 8)) ||
        (VLEN == 512 && vtype[5:0] == 6'b001_000 && vl == 32);
    full8 = (vtype[5:0] == 6'b000_010 && vl == 16'(VLEN / 2)) ||
        (VLEN == 512 && vtype[5:0] == 6'b000_001 && vl == 128);
    push_pair.dot = eligible && push_class == ClassW'(3'b001) && full32 && f3 == 6 &&
        (f6 == 6'h2c || f6 == 6'h2e) && push_stream.valid && push_stream.mul &&
        push_stream.late_z_mac && !push_stream.wide;
    push_pair.cvt = eligible && push_class == ClassW'(3'b010) && full32 && f3 == 1 && f6 == 6'h12 &&
        insn[19:15] == 5'd3;
    push_pair.fma = eligible && push_class == ClassW'(3'b010) && full32 && f3 == 1 && f6 == 6'h2c;
    push_pair.scale = eligible && push_class == ClassW'(3'b010) && full16 && f3 == 5 && f6 == 6'h38;
    push_pair.grp = eligible && push_class == ClassW'(3'b000) &&
        ((full8 && f3 == 3 && (f6 == 6'h09 || f6 == 6'h29)) ||
         (full32 && f3 == 4 && f6 == 6'h17 && insn[24:20] == 0));
  end

  typedef struct packed {
    logic valid, carry, wide, key, nodest;
    logic [2:0] lmul;
  } crypto_t;
  crypto_t crypto_push, crypto_next, crypto_owner_q;

  // Reserve the destinations of every draining stream through the edge
  // that writes its last beat. Starting at the last VRF address, multiply
  // takes two read stages, seven product registers and the write register,
  // reductions take at most nine cycles (varying by SEW), nonsplit crypto
  // writes at +8 (tail_wr_q[2..9]), and VLEN=128 split SHA-512 writes its
  // high half at +10 (tail_wr_q[0..9]). A new stream can replace the current
  // read reservation immediately because the VRF samples pre-edge contents.
  logic [31:0] tail_wr_q[MulDrain], tail_wr, tail_wr_non_mul;
  logic [MulDrain-1:0] tail_wr_is_mul_q;
  logic stream_read_done, crypto_read_done, crypto_owner_split;
  assign stream_read_done   = active_stream_q.valid && eng_int_final_read;
  assign crypto_read_done   = crypto_owner_q.valid && eng_crypto_final_read;
  assign crypto_owner_split = (VLEN == 128) && crypto_owner_q.wide && !crypto_owner_q.carry;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      for (int i = 0; i < MulDrain; i++) tail_wr_q[i] <= '0;
      tail_wr_is_mul_q <= '0;
    end else begin
      tail_wr_q[0] <= ((stream_read_done && active_stream_q.mul) ||
          (crypto_read_done && crypto_owner_split)) ? non_grp_wr_mask_q : '0;
      tail_wr_is_mul_q[0] <= stream_read_done && active_stream_q.mul;
      tail_wr_q[1] <= stream_read_done && !active_stream_q.mul ? non_grp_wr_mask_q : tail_wr_q[0];
      tail_wr_is_mul_q[1] <= (stream_read_done && !active_stream_q.mul) ?
          1'b0 : tail_wr_is_mul_q[0];
      tail_wr_q[2] <= (crypto_read_done && !crypto_owner_split) ? non_grp_wr_mask_q : tail_wr_q[1];
      tail_wr_is_mul_q[2] <= (crypto_read_done && !crypto_owner_split) ? 1'b0 : tail_wr_is_mul_q[1];
      for (int i = 3; i < MulDrain; i++) begin
        tail_wr_q[i] <= tail_wr_q[i-1];
        tail_wr_is_mul_q[i] <= tail_wr_is_mul_q[i-1];
      end
    end
  end
  always_comb begin
    tail_wr = '0;
    tail_wr_non_mul = '0;
    for (int i = 0; i < MulDrain; i++) begin
      tail_wr |= tail_wr_q[i];
      if (!tail_wr_is_mul_q[i]) tail_wr_non_mul |= tail_wr_q[i];
    end
  end

  // The verdict is usable only for a stationary VIQ head. The prior
  // issue interlock gives the newly installed owner a full check cycle.
  // For an in-place late-z MAC (vmacc/vnmsac/vdot4a*/vwmacc*), vec_int_exec
  // forwards old vd from the current multiplier write at distance 1 and
  // the ring at distances 2..10. Longer distances read committed VRF.
  // This exemption never applies to vmadd/vnmsub, explicit sources, the mask,
  // or draining non-multiplier writes.
  logic aligned_mac, stream_clear_q;
  assign next_stream = viq_stream_q[head_q];
  assign aligned_mac = active_stream_q.mul && next_stream.late_z_mac &&
      active_stream_q.wide == next_stream.wide && active_stream_q.vd == next_stream.vd;
  always_ff @(posedge i_clk) begin
    if (push) begin
      viq_stream_q[tail_q]   <= push_stream;
      viq_src_mask_q[tail_q] <= push_rd_mask;
    end
    if (i_rst) active_stream_q <= '0;
    else if (pop_int_exec) active_stream_q <= next_stream;
    else if (Pair ? aux_idle : eng_idle) active_stream_q <= '0;
  end
  // Keep the mask comparison independent of late FP readiness. Only
  // the final veto depends on this head actually leaving the queue.
  (* keep = "true" *) wire stream_compatible;
  // Keep single-64-bit-beat reductions directly after a product on the
  // final-write path (conservative veto using 64-bit single-beat geometry;
  // vec_int_exec's PRE interlock enforces exact spacing across wide beats
  // and variable SEW reduction latencies).
  assign stream_compatible = count_q != 0 &&
        active_stream_q.valid && next_stream.valid &&
        !(active_stream_q.mul && !next_stream.mul && next_stream.single) &&
        !(|(viq_src_mask_q[head_q] & (non_grp_wr_mask_q | tail_wr))) &&
        !(next_stream.mac &&
          (|(e_wr_mask & (next_stream.late_z_mac ? tail_wr_non_mul : tail_wr)) ||
           (!aligned_mac && |(e_wr_mask & non_grp_wr_mask_q))));
  always_ff @(posedge i_clk) begin
    stream_clear_q <= !i_rst && stream_compatible && !pop;
  end

  // A crypto stream has a fixed group size and aligned register layout.
  // Starting at zero makes every overlapping vector source traverse the
  // same physical slices as its producer, in the same order. This also
  // holds for different vl, up to the end of the shorter instruction.
  // Never apply that argument to a scalar key or a mask.
  logic [$bits(crypto_push)-1:0] viq_crypto_q[Depth];
  logic crypto_clear_q;
  always_comb begin
    logic [31:0] insn;
    logic [15:0] vl, start;
    logic [ 8:0] vtype;
    logic [63:0] unused_scalar;
    logic [ 4:0] unused_rounding;
    {insn, unused_scalar, vl, vtype, start, unused_rounding} = cpush_entry_q;
    crypto_push.carry = insn[6:0] == riscv_pkg::OPC_OP_V;
    crypto_push.wide = vtype[4:3] == 3;
    crypto_push.key = insn[31:26] == 6'h29;
    crypto_push.nodest = crypto_push.carry || (insn[31:26] == 6'h22);
    crypto_push.lmul = vtype[2:0];
    crypto_push.valid = push_class[2] && start == 0 && vl != 0 && insn[25];
  end
  assign crypto_next = viq_crypto_q[head_q];

  // The first read follows issue by one clock. Non-split beats write eight
  // clocks after their read. VLEN=128 split SHA-512 writes its low and high
  // halves eight and ten clocks after the high read, respectively.
  // The executor's bypass taps cover:
  // - read distances 2..3 for AES only;
  // - read distances 4..8 for all non-split producers (aes_align_q/gr/cr/sr,
  //   s4_align_q, o_wdata, prev_q, older_q);
  // - read distances 8..10 for VLEN=128 split SHA-512 (o_wdata, prev_q, older_q).
  // Non-destructive forms (vclmul/vclmulh and vaeskf1.vi) do not read their
  // old destination, so only explicit sources conflict. The registered verdict
  // is for the following edge. An AES slot starts at 5, already below
  // the non-split threshold of 6. The issue gap alone enforces S=2.
  // Other non-split producers start at 7 for S=4. Split SHA-512 can
  // only stream with itself and blocks left >= 2 (S=8).
  // This history gates only crypto RAWs. tail_wr independently protects
  // every draining destination against all other clients.
  // Aligned groups of equal LMUL either share their base or are
  // disjoint. Keep the producer's base and remaining hazard time.
  // Only streamable producers need this history. Empty bodies never
  // write, and other nonstreaming instructions drain before replacement.
  // A broadcast key has a separate full-register check below.
  // issued_non_grp_q leaves at least two clocks between non-split issues
  // (and split SHA-512 reads span at least four clocks), so at most four
  // producers can be live in the seven-clock window.
  // The fifth issue may replace the oldest on its last check cycle.
  // Charge each producer separately. A younger AES instruction can
  // coexist with an older GHASH or SHA producer in the same stream.
  logic crypto_aes;
  assign crypto_aes = !crypto_next.carry &&
      (e_insn[31:26] == 6'h22 || e_insn[31:26] == 6'h29 || e_insn[31:26] == 6'h2a ||
       (e_insn[31:26] == 6'h28 && e_insn[19:15] != 5'd17));
  logic [1:0] crypto_slot_q;
  logic [4:0] crypto_vd_q[4];
  logic [2:0] crypto_left_q[4];
  logic [3:0] crypto_conflict;
  always_comb begin
    for (int i = 0; i < 4; i++) begin
      logic [2:0] min_left;
      min_left = crypto_owner_split ? 3'd2 : 3'd6;
      crypto_conflict[i] =
          (crypto_next.nodest ? head_src_mask_q[crypto_vd_q[i]] : e_rw_mask[crypto_vd_q[i]]) &&
          (crypto_left_q[i] >= min_left);
    end
  end
  // Check the current head while the issue logic decides whether it
  // leaves the queue. A pop vetoes the result at the register.
  (* keep = "true" *) wire crypto_compatible;
  assign crypto_compatible = count_q != 0 &&
        crypto_owner_q.valid && crypto_next.valid &&
        crypto_owner_q.carry == crypto_next.carry &&
        crypto_owner_q.wide == crypto_next.wide &&
        crypto_owner_q.lmul == crypto_next.lmul &&
        !(|crypto_conflict) &&
        !(crypto_next.key && |(head_src_mask_q & (non_grp_wr_mask_q | tail_wr)));
  always_ff @(posedge i_clk) begin
    if (push) viq_crypto_q[tail_q] <= crypto_push;
    if (i_rst) begin
      crypto_owner_q <= '0;
      crypto_slot_q  <= '0;
      for (int i = 0; i < 4; i++) crypto_left_q[i] <= '0;
    end else begin
      if (pop_crypto_exec) begin
        crypto_owner_q <= crypto_next;
        crypto_slot_q  <= crypto_slot_q + 1'b1;
      end else if (Pair ? crypto_idle : eng_idle) crypto_owner_q <= '0;
      for (int i = 0; i < 4; i++) begin
        if (pop_crypto_exec && crypto_slot_q == 2'(i)) begin
          crypto_vd_q[i]   <= e_insn[11:7];
          crypto_left_q[i] <= crypto_next.valid ? (crypto_aes ? 3'd5 : 3'd7) : 3'd0;
        end else if (crypto_left_q[i] != 0) crypto_left_q[i] <= crypto_left_q[i] - 1'b1;
      end
    end
    crypto_clear_q <= !i_rst && crypto_compatible && !pop;
  end

  // Port sharing. A full unmasked dot that started in an empty engine, or that
  // replaced such a dot, owns the integer executor (dot_owned_q). One disjoint
  // FP instruction may join it. pair_fp_q lasts from the next clock until the
  // FP instruction has drained. Meanwhile only disjoint dots and group forms
  // issue, each on a registered verdict for a stationary head.
  logic aux_res_valid_q, dot_owned_q, pair_fp_q, allow_join_q, allow_peer_q;
  logic join_fp, solo_fp_pop, peer_int, peer_group, local_stream, fp_prepare, head_fp_pair;
  logic [31:0] pair_rw_q, pair_wr_q, int_rw, int_wr, join_hit, peer_hit;
  pair_class_t head_pair;
  assign head_fp_pair = head_pair.cvt || head_pair.fma || head_pair.scale;
  // The integer executor's reservations, with their own lifetime: an FP issue
  // neither clears nor extends them.
  assign int_rw = tail_wr | (aux_res_valid_q ? non_grp_rw_mask_q : 32'd0);
  assign int_wr = tail_wr | (aux_res_valid_q ? non_grp_wr_mask_q : 32'd0);
  assign join_hit = (e_rw_mask & int_wr) | (e_wr_mask & int_rw);
  assign peer_hit = (e_rw_mask & pair_wr_q) | (e_wr_mask & pair_rw_q);
  if (Pair) begin : gen_pair
    // Store packed words. Some readers collapse an array of structs here
    // to a single entry. The head assignment restores the packed fields.
    logic [$bits(push_pair)-1:0] viq_pair_q[Depth];
    logic stable_head, late_join, next_is_fp;
    assign head_pair = viq_pair_q[head_q];
    assign stable_head = count_q != '0 && !pop;

    // A joined instruction does not read ahead and keeps the next FP
    // instruction out until it has drained. With read-ahead enabled, a multiply
    // that joins after the dot's last read delays that instruction more than
    // waiting for the dot would. So it waits if the next instruction, queued or
    // arriving now, is an FP one. A load or another dot issues sooner behind a
    // join, and the queue does not show a waiting load, so all other cases join.
    // Late-join suppression still excludes conversions, even though unpaired
    // same-width and widening conversions read ahead when FP_ROLLING is set.
    assign next_is_fp = count_q > 1 ? viq_class_q[following_head][1] : push && push_class[1];
    assign late_join = FP_ROLLING && !head_pair.cvt && next_is_fp &&
        (eng_int_stream_ready || eng_int_finishing);

    // As with stream_compatible, keep the reservation checks independent
    // of the pop that invalidates both verdicts.
    (* keep = "true" *) wire join_compatible, peer_compatible;
    assign join_compatible = head_fp_pair && dot_owned_q && !pair_fp_q && join_hit == '0 &&
        !late_join;
    assign peer_compatible = pair_fp_q && peer_hit == '0 && !eng_pair_starved &&
        (head_pair.dot || (head_pair.grp && eng_pair_rd_done));

    always_ff @(posedge i_clk) begin
      if (push) viq_pair_q[tail_q] <= push_pair;
      if (join_fp) begin
        pair_rw_q <= e_rw_mask;
        pair_wr_q <= e_wr_mask;
      end
      if (i_rst) begin
        aux_res_valid_q <= 1'b0;
        dot_owned_q <= 1'b0;
        pair_fp_q <= 1'b0;
        allow_join_q <= 1'b0;
        allow_peer_q <= 1'b0;
      end else begin
        if (pop_int_exec || pop_crypto_exec || pop_mx_exec) aux_res_valid_q <= 1'b1;
        else if (aux_idle && crypto_idle) aux_res_valid_q <= 1'b0;
        if (pop_int_exec)
          dot_owned_q <= head_pair.dot &&
              (dot_owned_q || (aux_idle && crypto_idle && tail_wr == '0));
        else if (pop_crypto_exec || pop_mx_exec || aux_idle) dot_owned_q <= 1'b0;
        pair_fp_q <= join_fp || (pair_fp_q && !fp_idle);
        // A pop invalidates both verdicts, including when an arriving
        // instruction replaces the last entry.
        allow_join_q <= stable_head && join_compatible;
        // A group reads the shared ports, so it waits for the last FP read.
        // A register that waits too long for port 0 stops further issue.
        allow_peer_q <= stable_head && peer_compatible;
      end
    end
  end else begin : gen_no_pair
    assign head_pair = '0;
    assign aux_res_valid_q = 1'b0;
    assign dot_owned_q = 1'b0;
    assign pair_fp_q = 1'b0;
    assign allow_join_q = 1'b0;
    assign allow_peer_q = 1'b0;
    assign pair_rw_q = '0;
    assign pair_wr_q = '0;
    logic unused;
    assign unused = &{1'b0, push_pair, fp_idle, eng_pair_rd_done, eng_pair_starved, join_hit,
                      peer_hit};
  end

  // Queued instructions run beside an active VMU transfer unless they read
  // or write a load's destination registers or write a store's source
  // registers (vmu_hazard_q, from context groups gated by their report flags).
  // A checked integer stream can issue with the last older read. All
  // integer reads start after issue, so even a dependent instruction
  // can issue on the final write edge. FP uses its own context checks.
  logic fp_candidate;
  assign push = cpush_valid_q;
  // Issue reads the hazard verdict from a register: it is computed a cycle
  // ahead for the instruction that will be at the head (this one, the next
  // on a pop, or the one pushed now when the queue empties) against the
  // memory unit's masks after this edge, the command it accepts now
  // included. It equals vmu_hazard whenever the queue holds an instruction.
  // With EARLY_LOAD it leaves out a load that is younger than the head.
  logic vmu_hazard_q;
  logic waiting_group_clear_q;
  // The waiting descriptor already has its own register group. A disjoint
  // group may issue while the older descriptor waits for the memory unit.
  // A second descriptor or a reserved head keeps the queue in order.
  // Arithmetic that is older than the descriptor does not wait for it.
  logic group_memory_ready;
  assign group_memory_ready = arith_may_issue ||
      (waiting_group_clear_q && !vmem_tail_valid_q && !head_desc_reserved);
  assign local_stream = eng_int_finishing || (eng_int_stream_ready && stream_clear_q);
  assign peer_group = Pair && pair_fp_q && allow_peer_q && head_pair.grp && seq_empty &&
      no_compare && aux_idle && crypto_idle;
  assign peer_int = Pair && pair_fp_q && allow_peer_q && head_pair.dot && group_empty &&
      crypto_idle && (aux_idle || (dot_owned_q && local_stream));
  assign pop_grp = (count_q != '0) && group_memory_ready && !vmu_hazard_q &&
      !issued_non_grp_q && e_is_grp_alu && ((!pair_fp_q && eng_grp_ready) || peer_group);
  assign pop_non_grp_base = (count_q != '0) && arith_may_issue && !vmu_hazard_q &&
      !issued_non_grp_q;
  assign pop_int_exec = pop_non_grp_base && e_is_extra &&
      ((!pair_fp_q && (eng_idle || local_stream)) || peer_int);
  assign fp_candidate = (count_q != '0) && arith_may_issue && !vmu_hazard_q &&
      !issued_non_grp_q && e_is_fp && !pair_fp_q;
  assign fp_prepare = fp_candidate && (!Pair || (aux_idle && crypto_idle && group_empty));
  assign solo_fp_pop = fp_candidate && eng_fp_ready;
  assign join_fp = Pair && fp_candidate && head_fp_pair && allow_join_q && dot_owned_q &&
      !aux_idle && pair_fp_ready;
  assign pop_fp_exec = solo_fp_pop || join_fp;
  assign pop_crypto_exec = pop_non_grp_base && e_is_crypto && !pair_fp_q &&
      (eng_idle || (eng_crypto_stream_ready && crypto_clear_q));
  assign pop_mx_exec = ZvvmComputeEnabled && pop_non_grp_base && e_is_mx && !pair_fp_q && eng_idle;
  assign pop_non_grp = pop_int_exec || pop_fp_exec || pop_crypto_exec || pop_mx_exec;
  assign pop = pop_grp || pop_non_grp;
  // Select the next head's masks before the final read hazard resolves.
  // The issue decision gates the register enable only. An insertion into
  // an empty queue or a just-vacated singleton uses the arriving masks.
  logic load_head_masks, head_from_push, fp_head_from_push;
  assign load_head_masks = pop || (push && count_q == 0);
  assign head_from_push  = push && (count_q == 0 || count_q == 1);
  // Unless an FP owner shares the ports, only an FP issue can advance the head
  // with a live or newly allocated FP owner. Every other issue requires
  // fp_idle. Keep the integer group's last-read hazard out of the FP conflict
  // registers. An empty-queue push must still update them while an earlier FP
  // instruction drains. An FP owner that shares the ports holds the query at
  // its own masks until it has drained, because the head advances beneath it.
  logic [31:0] fp_query_rw, fp_query_wr;
  assign fp_head_from_push = !pair_fp_q && push && (count_q == 0 || (count_q == 1 && solo_fp_pop));
  assign fp_query_rw = pair_fp_q ? pair_rw_q : e_rw_mask;
  assign fp_query_wr = pair_fp_q ? pair_wr_q : e_wr_mask;
  always_ff @(posedge i_clk) begin
    if (load_head_masks) begin
      head_rw_mask_q <= head_from_push ? (push_rd_mask | push_wr_mask) :
          viq_rw_mask_q[following_head];
      head_wr_mask_q <= head_from_push ? push_wr_mask : viq_wr_mask_q[following_head];
      head_src_mask_q <= head_from_push ? push_rd_mask : viq_src_mask_q[following_head];
    end
  end
  always_ff @(posedge i_clk) begin
    if (push) begin
      viq_q[tail_q]            <= cpush_entry_q;
      viq_class_q[tail_q]      <= push_class;
      viq_csr_q[tail_q]        <= csr_effects(cpush_entry_q[EntryW-1-:32]);
      viq_fp_overlap_q[tail_q] <= push_fp_overlap;
      viq_rw_mask_q[tail_q]    <= push_rd_mask | push_wr_mask;
      viq_wr_mask_q[tail_q]    <= push_wr_mask;
    end
    // With port sharing an FP issue leaves the integer reservations alone.
    // The contexts in the FP executor reserve its own registers.
    if (pop_int_exec || pop_crypto_exec || pop_mx_exec || (!Pair && pop_fp_exec)) begin
      non_grp_wr_mask_q <= pop_fp_exec ? 32'd0 : e_wr_mask;
      non_grp_rw_mask_q <= pop_fp_exec ? 32'd0 : e_rw_mask;
    end else if (crypto_read_done) begin
      // Destination ownership moves atomically into tail_wr_q (2..9 non-split,
      // 0..9 for VLEN=128 split SHA-512).
      non_grp_wr_mask_q <= 32'd0;
      non_grp_rw_mask_q <= 32'd0;
    end else if (stream_read_done && !active_stream_q.mac) begin
      // Retain a MAC owner's combined reservation until replacement
      // or completion. Other streams can release their sources early.
      non_grp_rw_mask_q <= non_grp_wr_mask_q;
    end
    // Independent instructions can share an executor or its ports. Retain
    // every outstanding CSR effect until it drains, including final flags.
    if (pop_non_grp) active_csr_q <= viq_csr_q[head_q] | (eng_idle ? 2'b00 : active_csr_q);
    if (i_rst) begin
      viq_valid_q      <= '0;
      head_q           <= '0;
      tail_q           <= '0;
      count_q          <= '0;
      issued_non_grp_q <= 1'b0;
      non_grp_busy_q   <= 1'b0;
      queue_pressure_q <= 1'b0;
    end else begin
      if (pop) viq_valid_q[head_q] <= 1'b0;
      if (push) viq_valid_q[tail_q] <= 1'b1;
      if (push) tail_q <= tail_q + 1'b1;
      if (pop) head_q <= head_q + 1'b1;
      count_q <= count_q + ($clog2(Depth) + 1)'(push) - ($clog2(Depth) + 1)'(pop);
      issued_non_grp_q <= pop_non_grp;
      if (pop_non_grp) non_grp_busy_q <= 1'b1;
      else if (!issued_non_grp_q && eng_idle) non_grp_busy_q <= 1'b0;
      // Cover the registered commit bus plus the cpush_q staging register.
      queue_pressure_q <= (count_q + ($clog2(
          Depth
      ) + 1)'(push) + ($clog2(
          Depth
      ) + 1)'(varith_commit_only)) >= ($clog2(
          Depth
      ) + 1)'(Depth - 2);
    end
  end

  logic [31:0] viq_all_wr_mask;
  always_comb begin
    viq_all_wr_mask = 32'd0;
    for (int i = 0; i < Depth; i++) begin
      if (viq_valid_q[i]) viq_all_wr_mask = viq_all_wr_mask | viq_wr_mask_q[i];
    end
  end

  // Register reservations of retired vector arithmetic that has left the
  // queue. The engine exports the group pipeline's pending writes and reads
  // and the live FP context masks. The MAC owner retains its sources
  // until replacement or idle. A matrix operation retains all of A, B
  // and C until idle. Integer streams keep their writes in
  // non_grp_wr_mask_q until replacement or idle; streamable crypto moves
  // its destination ownership into tail_wr_q[2..9] (or tail_wr_q[0..9] for
  // VLEN=128 split SHA-512) on the last VRF read.
  // Older stream writes remain in tail_wr.
  // The VIQ orders its own entries, including old destination reads.
  // With vec_pkg::FpSumUnit an FP owner reserves its sources only until it has
  // read them. No younger instruction can write a source before that. Integer,
  // group and crypto instructions wait for an idle FP executor, or check the
  // saved masks of the FP owner that shares its ports. A load's descriptor
  // launches only once the queue is empty, and every older FP instruction then
  // has its owner. With EARLY_LOAD a retired load may launch earlier, but it
  // writes no register before all older instructions have issued and these
  // reservations have released its group.
  logic [31:0] arith_res_rd, arith_res_wr;
  assign arith_res_wr = eng_wr_mask |
      (Pair ? int_wr : (tail_wr | (non_grp_busy_q ? non_grp_wr_mask_q : 32'd0)));
  assign arith_res_rd = eng_rd_mask |
      (Pair ? int_rw : (tail_wr | (non_grp_busy_q ? non_grp_rw_mask_q : 32'd0)));
  // Memory checks these registered reservations before accepting a command.
  // Hold acceptance for one cycle after any issue, until the new arithmetic
  // reservations have reached these registers.
  logic [31:0] arith_res_rd_q, arith_res_wr_q;
  logic arith_pop_d1_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      arith_res_rd_q <= 32'd0;
      arith_res_wr_q <= 32'd0;
      arith_pop_d1_q <= 1'b0;
    end else begin
      arith_res_rd_q <= arith_res_rd;
      arith_res_wr_q <= arith_res_wr;
      arith_pop_d1_q <= pop;
    end
  end

  logic [5:1] pmu_beats;
  logic [3:0] pmu_busy;
  logic pmu_cmp, pmu_fp_conflict, pmu_group_raw_q, pmu_iter, pmu_concurrent;
  logic pmu_head_active, pmu_head_wait, pmu_head_run, pmu_vmu_wait;

  vec_engine #(
      .FP_ROLLING           (FP_ROLLING && (VLEN == 256 || VLEN == 512)),
      .DOT_FP_PAIR          (Pair),
      .VLEN                 (VLEN),
      .VECTOR_FP_LANES      (VECTOR_FP_LANES),
      .SPLIT_ISSUE          (1'b1),
      .FP_PREDECODED_OVERLAP(1'b1),
      .FP_REGISTERED_HAZARD (1'b1)
  ) u_engine (
      .i_clk                (i_clk),
      .i_rst                (i_rst),
      .i_valid              (pop_grp),
      .i_int_valid          (pop_int_exec),
      .i_fp_valid           (pop_fp_exec),
      .i_fp_prepare         (fp_prepare),
      .i_fp_overlap         (viq_fp_overlap_q[head_q]),
      .i_crypto_valid       (pop_crypto_exec),
      .i_mx_valid           (pop_mx_exec),
      .i_fp_join            (join_fp),
      .i_pair_fp            (pair_fp_q),
      .o_aux_idle           (aux_idle),
      .o_fp_idle            (fp_idle),
      .o_crypto_idle        (crypto_idle),
      .o_seq_empty          (seq_empty),
      .o_group_empty        (group_empty),
      .o_no_compare         (no_compare),
      .o_pair_fp_ready      (pair_fp_ready),
      .o_pair_rd_done       (eng_pair_rd_done),
      .o_pair_starved       (eng_pair_starved),
      .o_pmu_beats          (pmu_beats),
      .o_pmu_busy           (pmu_busy),
      .o_pmu_cmp            (pmu_cmp),
      .o_pmu_fp_conflict    (pmu_fp_conflict),
      .o_pmu_raw            (pmu_group_raw_q),
      .o_pmu_iter           (pmu_iter),
      .o_pmu_concurrent     (pmu_concurrent),
      .o_idle               (eng_idle),
      .o_grp_ready          (eng_grp_ready),
      .o_int_stream_ready   (eng_int_stream_ready),
      .o_int_final_read     (eng_int_final_read),
      .o_int_finishing      (eng_int_finishing),
      .o_crypto_stream_ready(eng_crypto_stream_ready),
      .o_crypto_final_read  (eng_crypto_final_read),
      .o_fp_ready           (eng_fp_ready),
      .i_fp_rw_mask         (fp_query_rw),
      .i_fp_wr_mask         (fp_query_wr),
      .i_fp_next_a          (fp_head_from_push),
      .i_fp_next_a_rw_mask  (push_rd_mask | push_wr_mask),
      .i_fp_next_a_wr_mask  (push_wr_mask),
      .i_fp_next_b          (solo_fp_pop),
      .i_fp_next_b_rw_mask  (viq_rw_mask_q[following_head]),
      .i_fp_next_b_wr_mask  (viq_wr_mask_q[following_head]),
      .o_wr_mask            (eng_wr_mask),
      .i_rd_mask            (e_rw_mask),
      .o_rd_mask            (eng_rd_mask),
      .i_insn               (e_insn),
      .i_vsew               (e_vtype[5:3]),
      .i_vlmul              (e_vtype[2:0]),
      .i_vl                 (e_vl),
      .i_vstart             (e_vstart),
      .i_rs1                (e_scalar),
      .o_unsupported        (),
      .i_vxrm               (e_vxrm),
      .o_sat                (o_vxsat_set),
      .i_frm                (e_frm),
      .o_flags_valid        (o_fp_flags_valid),
      .o_flags              (o_fp_flags),
      .i_xr_addr            (xr_addr),
      .o_xr_data            (xr_data),
      .i_xw_en              (xw_en),
      .i_xw_addr            (xw_addr),
      .i_xw_data            (xw_data),
      .i_xw_be              (xw_be)
  );

  // --------------------------------------------------------------------------
  // Head-only service (OPFVF f-register scalar read and OP-VE group bounds)
  // --------------------------------------------------------------------------
  typedef enum logic [1:0] {
    X_IDLE,
    X_WAIT,
    X_FP_RD,  // capture f-register scalar operand
    X_OUT  // presented until granted
  } xstate_e;
  xstate_e xs;
  logic [31:0] xi;
  logic [1:0] xwait_q;
  logic [63:0] xres_q;
  logic group_bounds_fault_q;
  // The f-register read of an OPFVF instruction, held from the head check to
  // the grant
  logic fp_read_q;
  logic [4:0] fp_read_addr_q;
  assign xi = insn_q[vtox_tag_q];

  logic desc_launch_valid;
  logic desc_launch_is_store;
  logic vec_backend_idle, vec_backend_idle_q;
  logic older_vec_store_busy_q;
  logic vtox_backend_ready, xs_start, group_head, group_fast;
  assign vec_backend_idle = eng_idle && (count_q == '0) && !cpush_valid_q && !issued_non_grp_q &&
                            vmu_idle && !vmem_desc_valid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) vec_backend_idle_q <= 1'b1;
    else
      vec_backend_idle_q <= eng_idle && (count_q == '0) && !cpush_valid_q && !issued_non_grp_q &&
                            vmu_idle_next && !vmem_desc_valid_q &&
                            !varith_commit_only && !desc_launch_valid;
  end
  // OP-VE checks only architectural bounds here. Its operands and all
  // writes stay behind retirement and the VIQ hazards. A preceding
  // arithmetic retirement preserves vl and clears vstart on this edge,
  // so consecutive groups can check the forwarded bounds immediately.
  // Otherwise wait for registered architectural updates as before.
  // A dispatch fault owns no VIQ slot. Keep its original drain before
  // completing the precise exception, even with a full issue queue.
  assign group_head = head_uses_viq_q[i_head_tag] &&
      ((insn_q[i_head_tag][6:0] == riscv_pkg::OPC_OP_VE) || head_mx_q[i_head_tag]);
  assign vtox_backend_ready = (vec_backend_idle_q || group_head) &&
      !o_vmem_head_shield && !i_csr_wb_pending;
  assign xs_start = !i_rob_empty && head_xs_q[i_head_tag] && i_head_safe && vtox_backend_ready;
  assign group_fast = group_head && varith_commit_only;

  // A prepared cached span may arm while older vector work executes once its
  // retirement handoff has an unreserved entry and all older arithmetic has
  // issued. The descriptor will recheck the executing instructions' register
  // reservations before entering the memory unit. With EARLY_LOAD the older
  // arithmetic may still be queued, and counts keep the two in order.
  logic span_admit_q;
  // The verdict is consumed after this edge. The last queued instruction
  // may therefore issue on the edge that grants a waiting head its credit.
  logic viq_empty_after_issue;
  assign viq_empty_after_issue = (count_q == '0) || ((count_q == 1) && pop);
  always_ff @(posedge i_clk) begin
    if (i_rst) span_admit_q <= 1'b0;
    else
      span_admit_q <= !vmem_tail_valid_d && !head_desc_reserved &&
                      (EARLY_LOAD || viq_empty_after_issue) &&
                      !cpush_valid_q && !varith_commit_only && !o_vmu_fatal && !i_fatal_stop;
  end

  // Include every store handoff through its final acknowledgement. A head
  // instruction doing unpublished preparation owns none of these stages.
  always_ff @(posedge i_clk) begin
    if (i_rst) older_vec_store_busy_q <= 1'b0;
    else
      older_vec_store_busy_q <= o_vstore_commit ||
        (desc_launch_valid && desc_launch_is_store) ||
        (vmem_desc_valid_q && vmem_desc_is_store_q) ||
        (vmem_tail_valid_q && vmem_tail_q.is_store) || vmu_store_busy;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      xs                   <= X_IDLE;
      fp_read_q            <= 1'b0;
      group_bounds_fault_q <= 1'b0;
    end else if (i_flush_all) begin
      xs                   <= X_IDLE;
      fp_read_q            <= 1'b0;
      group_bounds_fault_q <= 1'b0;
    end else begin
      unique case (xs)
        X_IDLE:
        if (xs_start) begin
          fp_read_q <= insn_q[i_head_tag][14:12] == 3'b101;
          xs <= group_fast ? X_OUT : X_WAIT;
          if (group_fast) begin
            group_bounds_fault_q <= head_mx_q[i_head_tag] ? riscv_pkg::matrix_head_illegal(
                insn_q[i_head_tag], i_vl[2:0], i_vtype[1:0], 1'b0, i_altfmt) : |i_vl[1:0];
          end
        end
        X_WAIT: begin
          if (xwait_q == 2'd1) begin
            group_bounds_fault_q <= head_mx_q[vtox_tag_q] ? riscv_pkg::matrix_head_illegal(
                xi, i_vl[2:0], i_vtype[1:0], |i_vstart, i_altfmt
            ) : riscv_pkg::vector_partial_group(
                xi[6:0], i_vl[1:0], i_vstart[1:0]
            );
            if (vtox_backend_ready && !i_rob_empty && i_head_tag == vtox_tag_q && i_head_safe) begin
              // Element groups and matrix ops need only architectural state at the head.
              xs <= ((xi[6:0] == riscv_pkg::OPC_OP_VE) || head_mx_q[vtox_tag_q]) ? X_OUT : X_FP_RD;
            end else begin
              xs        <= X_IDLE;
              fp_read_q <= 1'b0;
            end
          end
        end
        X_FP_RD: xs <= X_OUT;
        X_OUT:
        if (vtox_done) begin
          xs        <= X_IDLE;
          fp_read_q <= 1'b0;
        end
        default: xs <= X_IDLE;
      endcase
    end
  end

  // Reset-free head-service datapath flops.
  always_ff @(posedge i_clk) begin
    unique case (xs)
      X_IDLE:
      if (xs_start) begin
        vtox_tag_q     <= i_head_tag;
        fp_read_addr_q <= insn_q[i_head_tag][19:15];
        xwait_q        <= '0;
        if (group_fast)
          xres_q <= head_mx_q[i_head_tag] ? {62'b0, i_altfmt} : 64'(insn_q[i_head_tag]);
      end
      X_WAIT: begin
        xwait_q <= xwait_q + 2'd1;
        if (xwait_q == 2'd1) xres_q <= head_mx_q[vtox_tag_q] ? {62'b0, i_altfmt} : 64'(xi);
      end
      X_FP_RD: xres_q <= i_fp_read_data;
      default: ;
    endcase
  end

  riscv_pkg::fu_complete_t vtox_only_complete, vhead_complete, ov_complete;
  // Head-service OPFVF/OP-VE and head VMEM never occupy the ROB head together.
  assign vtox_done = (xs == X_OUT) && i_grant;
  always_comb begin
    vtox_only_complete           = '0;
    vtox_only_complete.valid     = (xs == X_OUT);
    vtox_only_complete.tag       = vtox_tag_q;
    vtox_only_complete.value     = riscv_pkg::ValW'(xres_q);
    vtox_only_complete.exception = group_bounds_fault_q;
    vtox_only_complete.exc_cause = riscv_pkg::exc_cause_t'(2);
  end

  // --------------------------------------------------------------------------
  // Off-head vector-to-scalar execution (vmv.x.s, vfmv.f.s, vcpop.m, vfirst.m)
  // --------------------------------------------------------------------------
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

  // --------------------------------------------------------------------------
  // Head MMU & Vector Memory Unit
  // --------------------------------------------------------------------------
  logic [riscv_pkg::VmtPpnBits-1:0] desc_launch_ppn0, desc_launch_ppn1;
  logic [11:0] desc_launch_page_offset;
  logic [15:0] desc_launch_first_elem, desc_launch_last_elem;
  logic [1:0] desc_launch_eew_log2;
  logic desc_launch_run_element, desc_launch_run_sector, desc_launch_stride2;
  logic [VLEN-1:0] desc_launch_active_mask;
  logic [4:0] desc_launch_vd_vs3;
  logic [VmtIdxW-1:0] desc_launch_vmt_idx;
  logic desc_launch_free_vmt;
  logic [SegW-1:0] desc_launch_seg0, desc_launch_seg1;

  // The head MMU's rs1 read and the OPFVF scalar read share the register
  // files' extra read port; one instruction is at the head, so they never
  // overlap.
  logic hmmu_rf_read_en;
  logic [4:0] hmmu_rf_read_addr;
  assign o_rf_read_en   = hmmu_rf_read_en || fp_read_q;
  assign o_rf_read_addr = fp_read_q ? fp_read_addr_q : hmmu_rf_read_addr;

  // An early branch redirect preserves every older instruction. With an
  // idle backend and a safe, nonempty ROB, any different live flush tag
  // is younger than the head. Keep the head's bare-mode preparation.
  // Translated requests restart as usual. Full flushes and changes of
  // context cancel preparation independently.
  logic cancel_head_prepare;
  assign cancel_head_prepare = i_flush_en &&
      !(vec_backend_idle_q && !i_translate && i_head_safe && !i_rob_empty &&
        i_flush_tag != i_head_tag);

  vec_head_mmu #(
      .VLEN          (VLEN),
      .CACHED_TIER_EN(CACHED_TIER_EN),
      .STRIDE_SPAN   (STRIDE_SPAN)
  ) u_head_mmu (
      .i_clk                    (i_clk),
      .i_rst                    (i_rst),
      .i_head_tag               (i_head_tag),
      .i_rob_empty              (i_rob_empty),
      .i_head_safe              (i_head_safe),
      .i_head_is_vmem           (is_vmem_q[i_head_tag]),
      .i_head_insn              (insn_q[i_head_tag]),
      .i_head_vmt_idx           (vmt_idx_by_tag_q[i_head_tag]),
      .i_flush_all              (i_flush_all),
      .i_fatal_stop             (i_fatal_stop),
      .i_commit_valid           (i_commit_valid),
      .i_commit_tag             (i_commit_tag),
      .i_commit_exception       (i_commit_exception),
      .i_vec_idle               (vec_backend_idle_q && (xs == X_IDLE)),
      .i_prepare_enable         (xs == X_IDLE),
      .o_desc_reserved          (head_desc_reserved),
      .o_pmu_active             (pmu_head_active),
      .o_pmu_wait               (pmu_head_wait),
      .o_pmu_run                (pmu_head_run),
      .i_span_admit             (span_admit_q),
      .i_older_vec_store_busy   (older_vec_store_busy_q),
      .i_vcfg_commit_valid      (i_vcfg_commit_valid),
      .i_vl_trim_pending        (o_vl_trim_valid),
      .i_flush_en               (cancel_head_prepare),
      .i_csr_wb_pending         (i_csr_wb_pending),
      .i_sq_committed_empty     (i_sq_committed_empty),
      .i_int_take_armed         (i_int_take_armed),
      .i_vl                     (i_vl),
      .i_vtype                  (i_vtype),
      .i_vstart                 (i_vstart),
      .o_rf_read_en             (hmmu_rf_read_en),
      .o_rf_read_addr           (hmmu_rf_read_addr),
      .i_rf_read_data           (i_rf_read_data),
`ifdef FROST_RVY_HYBRID
      .i_rvy_int_mode           (i_rvy_int_mode),
      .i_rvy_ddc_acc            (i_rvy_ddc_acc),
      .i_rvy_ddc_settling       (i_rvy_ddc_settling),
`endif
      .o_vrf_read_req           (vhead_vrf_read_req),
      .i_vrf_read_grant         (port4_grant[1]),
      .o_vrf_read_en            (vhead_vrf_read_en),
      .o_vrf_read_addr          (vhead_vrf_read_addr),
      .i_vrf_read_data          (xr_data),
      .i_translate              (i_translate),
      .i_eff_priv_u             (i_eff_priv_u),
      .i_sum                    (i_sum),
      .i_mxr                    (i_mxr),
      .i_pm_mode                (i_pm_mode),
      .i_tlb_invalidate         (i_tlb_invalidate),
      .o_walk_req_valid         (o_walk_req_valid),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (o_walk_vpn),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (o_vmt_range_valid),
      .o_vmt_range_idx          (o_vmt_range_idx),
      .o_vmt_range_seg0         (o_vmt_range_seg0),
      .o_vmt_range_seg1         (o_vmt_range_seg1),
      .o_zero_vmt_done_valid    (zero_vmt_done_valid),
      .o_zero_vmt_done_idx      (zero_vmt_done_idx),
      .i_grant                  (i_grant),
      .o_vhead_complete         (vhead_complete),
      .o_cdb_done               (vhead_cdb_done),
      .o_cdb_done_tag           (vhead_cdb_done_tag),
      .o_vmem_head_shield       (o_vmem_head_shield),
      .o_vmem_head_fault        (o_vmem_head_fault),
      .o_vmem_fault_vstart_valid(o_vmem_fault_vstart_valid),
      .o_vmem_fault_vstart      (o_vmem_fault_vstart),
      .o_retire_vload           (vhead_retire_vload),
      .o_retire_vstore          (vhead_retire_vstore),
      .o_vmem_vs_dirty          (o_vmem_vs_dirty),
      .o_vl_trim_valid          (o_vl_trim_valid),
      .o_vl_trim                (o_vl_trim),
      .o_desc_valid             (desc_launch_valid),
      .o_desc_ppn0              (desc_launch_ppn0),
      .o_desc_ppn1              (desc_launch_ppn1),
      .o_desc_page_offset       (desc_launch_page_offset),
      .o_desc_first_elem        (desc_launch_first_elem),
      .o_desc_last_elem         (desc_launch_last_elem),
      .o_desc_eew_log2          (desc_launch_eew_log2),
      .o_desc_run_element       (desc_launch_run_element),
      .o_desc_run_sector        (desc_launch_run_sector),
      .o_desc_stride2           (desc_launch_stride2),
      .o_desc_active_mask       (desc_launch_active_mask),
      .o_desc_is_store          (desc_launch_is_store),
      .o_desc_vd_vs3            (desc_launch_vd_vs3),
      .o_desc_vmt_idx           (desc_launch_vmt_idx),
      .o_desc_free_vmt_on_done  (desc_launch_free_vmt),
      .o_desc_seg0              (desc_launch_seg0),
      .o_desc_seg1              (desc_launch_seg1),
      .i_vmu_done               (vmu_done),
      .i_vmu_fatal              (o_vmu_fatal),
      .i_vmu_run_error          (vmu_run_error),
      .i_vmu_run_error_upper    (vmu_run_error_upper),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (o_unc_bus_hold),
      .o_unc_req_valid          (o_unc_req_valid),
      .o_unc_req_write          (o_unc_req_write),
      .o_unc_req_addr           (o_unc_req_addr),
      .o_unc_req_size           (o_unc_req_size),
      .o_unc_req_pbmt           (o_unc_req_pbmt),
      .o_unc_req_wdata          (o_unc_req_wdata),
      .o_unc_req_wstrb          (o_unc_req_wstrb),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (vhead_vrf_write_en),
      .o_vrf_write_addr         (vhead_vrf_write_addr),
      .o_vrf_write_data         (vhead_vrf_write_data),
      .o_vrf_write_be           (vhead_vrf_write_be)
  );

  // Two retired descriptors survive every younger mispredict/trap flush.
  // All sectors of a run element, field or load group enter alone and
  // cancel on flush. The partial first-page descriptor stays separate:
  // like a run it leaves VMT release to the head, but its errors are fatal.
  // The head reserves an entry on arm, before publishing its VMT range.
  // The descriptor's register group is formed as it enters the queue. Older
  // arithmetic may still be executing when it launches: a load waits while
  // its group is read or written there, a store while its group is written.
  // With EARLY_LOAD a retired load enters the memory unit at once, and only
  // its register write waits for older arithmetic that uses its group.
  logic [4:0] desc_first_off, desc_last_off, desc_first_r;
  logic [3:0] desc_reg_cnt;
  logic [31:0] desc_cnt_mask, desc_launch_mask, vmem_desc_mask_q;
  logic [63:0] desc_rot_mask;
  logic desc_arith_hazard;
  assign vmem_desc_mask_q = vmem_head_q.mask;
  assign desc_first_off = 5'((desc_launch_first_elem << desc_launch_eew_log2) >> ByteBits);
  assign desc_last_off = 5'((desc_launch_last_elem << desc_launch_eew_log2) >> ByteBits);
  assign desc_first_r = desc_launch_vd_vs3 + desc_first_off;
  assign desc_reg_cnt = 4'(desc_last_off - desc_first_off) + 4'd1;
  always_comb begin
    unique case (desc_reg_cnt)
      4'd0:    desc_cnt_mask = 32'h0000_0000;
      4'd1:    desc_cnt_mask = 32'h0000_0001;
      4'd2:    desc_cnt_mask = 32'h0000_0003;
      4'd3:    desc_cnt_mask = 32'h0000_0007;
      4'd4:    desc_cnt_mask = 32'h0000_000F;
      4'd5:    desc_cnt_mask = 32'h0000_001F;
      4'd6:    desc_cnt_mask = 32'h0000_003F;
      4'd7:    desc_cnt_mask = 32'h0000_007F;
      default: desc_cnt_mask = 32'h0000_00FF;
    endcase
  end
  assign desc_rot_mask = {desc_cnt_mask, desc_cnt_mask} << desc_first_r;
  assign desc_launch_mask = desc_rot_mask[63:32];
  assign desc_arith_hazard = |(vmem_desc_mask_q & (vmem_desc_is_store_q ? arith_res_wr_q :
                                                   (arith_res_rd_q | arith_res_wr_q)));
  // The memory unit takes the descriptor when it is ready for it (o_ready:
  // idle, or a free context and no conflict with its live command).
  logic vmu_accept;
  assign vmu_cmd_valid = vmem_desc_valid_q && (desc_early || !desc_arith_hazard) && !desc_wait &&
                         !i_fatal_stop && !o_vmu_fatal &&
                         !(i_flush_all && vmem_desc_run_sector_q);
`ifdef VEC_UNIT_ADMIT_QUEUE_PROOF
  // Every real acceptance dequeues a valid entry. Let this partition choose
  // any such edge; the owner partition retains the actual acceptance logic.
  (* anyseq *) logic f_admit_dequeue;
  assign vmu_accept = vmem_desc_valid_q && f_admit_dequeue;
`else
  assign vmu_accept = vmu_cmd_valid && vmu_ready;
`endif
  assign vmu_busy = !vmu_idle;

  // The next head's overlap with each context is independent of retirement.
  // Sample both on the same edge, then combine their narrow verdicts. A
  // completing context, or with FAST_TURN a load on its last register write,
  // drops its hazard on that edge, without sending the retirement decision
  // through the register-group reduction.
  logic [$clog2(Depth)-1:0] head_p1;
  assign head_p1 = head_q + 1'b1;
  // Choose the waiting and advanced verdicts independently. A singleton
  // replacement uses the arriving masks only on the advanced path.
  function automatic logic next_overlap(input logic stay, input logic advance,
                                        input logic incoming);
    if (FP_ROLLING && (VLEN == 256 || VLEN == 512)) begin
      next_overlap = pop ? ((push && count_q == 1) ? incoming : advance) :
                           ((push && count_q == 0) ? incoming : stay);
    end else begin
      next_overlap = (push && (count_q == ($clog2(Depth) + 1)'(pop))) ? incoming :
          pop ? advance : stay;
    end
  endfunction
  function automatic logic cmd_overlap(input logic [31:0] rw, input logic [31:0] wr,
                                       input logic is_store, input logic [31:0] mask);
    cmd_overlap = |((is_store ? wr : rw) & mask);
  endfunction
  logic [31:0] push_rw_mask;
  assign push_rw_mask = push_rd_mask | push_wr_mask;
  logic [1:0] hz_load_q, hz_store_q, hz_load_kept_q, hz_store_kept_q;
  logic hz_cmd_q;
  for (genvar c = 0; c < 2; c++) begin : gen_ctx_hazard
    logic load_stay, load_adv, load_push, store_stay, store_adv, store_push;
    assign load_stay  = |(e_rw_mask & vmu_ctx_mask[32*c+:32]);
    assign load_adv   = |(viq_rw_mask_q[head_p1] & vmu_ctx_mask[32*c+:32]);
    assign load_push  = |(push_rw_mask & vmu_ctx_mask[32*c+:32]);
    assign store_stay = |(e_wr_mask & vmu_ctx_mask[32*c+:32]);
    assign store_adv  = |(viq_wr_mask_q[head_p1] & vmu_ctx_mask[32*c+:32]);
    assign store_push = |(push_wr_mask & vmu_ctx_mask[32*c+:32]);
    always_ff @(posedge i_clk) begin
      hz_load_q[c] <= next_overlap(load_stay, load_adv, load_push);
      hz_store_q[c] <= next_overlap(store_stay, store_adv, store_push);
      // A head that is older than the load does not wait for it.
      hz_load_kept_q[c] <= !i_rst && vmu_ctx_load_kept[c] && !ctx_older[c][pop];
      hz_store_kept_q[c] <= !i_rst && vmu_ctx_store_kept[c];
    end
  end
  logic hz_stay_cmd, hz_adv_cmd, hz_push_cmd;
  assign hz_stay_cmd = cmd_overlap(e_rw_mask, e_wr_mask, vmem_desc_is_store_q, vmem_desc_mask_q);
  assign hz_adv_cmd = cmd_overlap(
      viq_rw_mask_q[head_p1], viq_wr_mask_q[head_p1], vmem_desc_is_store_q, vmem_desc_mask_q
  );
  assign hz_push_cmd = cmd_overlap(
      push_rw_mask, push_wr_mask, vmem_desc_is_store_q, vmem_desc_mask_q
  );
  // Retain the verdict only while neither the queued instruction nor the
  // descriptor can change. A second queued descriptor keeps priority.
  always_ff @(posedge i_clk) begin
    waiting_group_clear_q <= !i_rst && !i_fatal_stop && !o_vmu_fatal &&
        !(i_flush_all && vmem_desc_run_sector_q) && vmem_desc_valid_q && vmem_desc_free_vmt_q &&
        !vmu_accept && !vmem_tail_valid_q && count_q != '0 && !pop && !hz_stay_cmd;
  end
  always_ff @(posedge i_clk) begin
    // An instruction that arrives now is always younger than the command.
    hz_cmd_q <= !i_rst && vmu_accept && next_overlap(
        hz_stay_cmd && !desc_older[0], hz_adv_cmd && !desc_older[1], hz_push_cmd
    );
    if (i_rst) vmu_busy_q <= 1'b0;
    else vmu_busy_q <= !(vmu_idle_next && !vmu_accept);
  end
  assign vmu_hazard_q = (|(hz_load_q & hz_load_kept_q)) ||
                       (|(hz_store_q & hz_store_kept_q)) || hz_cmd_q;

  if (EARLY_LOAD) begin : gen_early_load
    // Each count holds the vector arithmetic that is older than one memory
    // instruction and has not issued. It is a thermometer code: bit i is set
    // while more than i such instructions wait, so an issue shifts it right.
    // The shift comes one edge after the issue, from arith_pop_d1_q: the
    // issue pulse arrives late and only selects the final verdicts.
    logic [Depth-1:0] older_desc_q, older_tail_q, older_desc, older_tail;
    logic [Depth-1:0] older_launch, older_next;
    logic arith_may_issue_q, desc_wait_q, desc_early_q, next_early;
    assign older_desc = older_desc_q >> arith_pop_d1_q;
    assign older_tail = older_tail_q >> arith_pop_d1_q;
    assign desc_older = older_desc[1:0];
    always_comb begin
      // Every queued instruction is older than the one that retires now. The
      // credit that armed it left no arithmetic on its way to the queue.
      for (int i = 0; i < Depth; i++) older_launch[i] = count_q > ($clog2(Depth) + 1)'(i);
      // The descriptor that heads the queue after this edge
      if (vmu_accept && vmem_tail_valid_q) begin
        older_next = older_tail;
        next_early = !vmem_tail_ctrl_q.is_store && vmem_tail_ctrl_q.free_vmt;
      end else if (!vmem_desc_valid_q || vmu_accept) begin
        older_next = older_launch;
        next_early = !desc_launch_is_store && desc_launch_free_vmt;
      end else begin
        older_next = older_desc;
        next_early = desc_early_q;
      end
    end
    assign arith_may_issue = arith_may_issue_q;
    assign desc_wait = desc_wait_q;
    assign desc_early = desc_early_q;
    always_ff @(posedge i_clk) begin
      if (i_rst || i_fatal_stop || o_vmu_fatal ||
          (i_flush_all && vmem_desc_valid_q && vmem_desc_run_sector_q)) begin
        arith_may_issue_q <= 1'b1;
        desc_wait_q <= 1'b0;
        desc_early_q <= 1'b0;
        older_desc_q <= '0;
        older_tail_q <= '0;
      end else begin
        arith_may_issue_q <= !vmem_desc_valid_d || (pop ? older_next[1] : older_next[0]);
        desc_wait_q <= !next_early && (pop || older_next[0]);
        desc_early_q <= next_early;
        older_desc_q <= older_next;
        older_tail_q <= desc_launch_valid ? older_launch : older_tail;
      end
    end
    for (genvar c = 0; c < 2; c++) begin : gen_hold
      logic [Depth-1:0] older_q, older_ctx;
      logic take, arith_meets, hold_q;
      assign take = vmu_accept && (vmu_accept_ctx == 1'(c));
      assign older_ctx = older_q >> arith_pop_d1_q;
      assign ctx_older[c] = older_ctx[1:0];
      assign arith_meets = |(vmu_ctx_mask[32*c+:32] & (arith_res_rd_q | arith_res_wr_q));
      assign vmu_wb_hold[c] = hold_q;
      always_ff @(posedge i_clk) begin
        if (i_rst) older_q <= '0;
        else older_q <= take ? older_desc : older_ctx;
        // The hold starts with the load and ends once. When the count clears,
        // arith_res_*_q already shows the registers of the last older issue,
        // and younger arithmetic never issues into a live load's registers.
        if (i_rst) hold_q <= 1'b0;
        else if (take) hold_q <= desc_early;
        else if (!older_q[0] && !arith_meets) hold_q <= 1'b0;
      end
    end
  end else begin : gen_ordered_load
    assign desc_older = '0;
    assign desc_early = 1'b0;
    assign desc_wait = arith_pop_d1_q;
    assign ctx_older = '0;
    assign vmu_wb_hold = '0;
    assign arith_may_issue = !vmem_desc_valid_q;
  end

  // Empty-queue insertion retains the original launch edge. A dequeue
  // advances the second descriptor; a simultaneous enqueue refills its slot.
  // Selecting a new descriptor always follows a VMU acceptance (or an empty
  // queue), which invalidates the VMU's registered conflict verdict.
  assign vmem_desc_valid_d = (vmem_desc_valid_q && !vmu_accept) ||
                             vmem_tail_valid_q || desc_launch_valid;
  assign vmem_tail_valid_d = (vmem_tail_valid_q && !vmu_accept) ||
      (desc_launch_valid && vmem_desc_valid_q && (!vmu_accept || vmem_tail_valid_q));
  always_ff @(posedge i_clk) begin
    if (i_rst || i_fatal_stop || o_vmu_fatal ||
        (i_flush_all && vmem_desc_valid_q && vmem_desc_run_sector_q)) begin
      vmem_desc_valid_q <= 1'b0;
      vmem_tail_valid_q <= 1'b0;
      vmem_rd_q         <= 1'b0;
    end else begin
      vmem_desc_valid_q <= vmem_desc_valid_d;
      vmem_tail_valid_q <= vmem_tail_valid_d;
      if (vmu_accept) vmem_rd_q <= !vmem_rd_q;
    end
  end

  // Reset-free two-entry storage: VMU-only routing payload stays in a
  // circular buffer so dequeue never fans out to it; hazard control fields
  // sit directly at head and tail so issue checks read them without a mux.
  assign desc_launch_data.ppn0 = desc_launch_ppn0;
  assign desc_launch_data.ppn1 = desc_launch_ppn1;
  assign desc_launch_data.page_offset = desc_launch_page_offset;
  assign desc_launch_data.first_elem = desc_launch_first_elem;
  assign desc_launch_data.last_elem = desc_launch_last_elem;
  assign desc_launch_data.eew_log2 = desc_launch_eew_log2;
  assign desc_launch_data.active_mask = desc_launch_active_mask;
  assign desc_launch_data.vd_vs3 = desc_launch_vd_vs3;
  assign desc_launch_data.vmt_idx = desc_launch_vmt_idx;
  assign desc_launch_data.seg0 = desc_launch_seg0;
  assign desc_launch_data.seg1 = desc_launch_seg1;
  assign desc_launch_ctrl.run_sector = desc_launch_run_element || desc_launch_run_sector;
  assign desc_launch_ctrl.stride2 = desc_launch_stride2;
  assign desc_launch_ctrl.is_store = desc_launch_is_store;
  assign desc_launch_ctrl.free_vmt = desc_launch_free_vmt;
  assign desc_launch_ctrl.mask = desc_launch_mask;
  always_ff @(posedge i_clk) begin
    if (desc_launch_valid && !vmem_wr) vmem_data_q[0] <= desc_launch_data;
    if (desc_launch_valid && vmem_wr) vmem_data_q[1] <= desc_launch_data;
    if (vmu_accept && vmem_tail_valid_q) vmem_head_ctrl_q <= vmem_tail_ctrl_q;
    else if (!vmem_desc_valid_q || vmu_accept) vmem_head_ctrl_q <= desc_launch_ctrl;
    if (desc_launch_valid) vmem_tail_ctrl_q <= desc_launch_ctrl;
  end

  vec_vmu #(
      .VLEN           (VLEN),
      .CONCURRENT     (VMU_CONCURRENT),
      .FAST_TURN      (FAST_TURN),
      .EARLY_LOAD     (EARLY_LOAD),
      .STRIDE_SPAN    (STRIDE_SPAN),
      .PREDECODED_MASK(1'b1)
  ) u_vmu (
      .i_clk             (i_clk),
      .i_rst             (i_rst),
      .i_fatal_stop      (i_fatal_stop),
      .i_cmd_valid       (vmu_cmd_valid),
      .i_ppn0            (vmem_desc_ppn0_q),
      .i_ppn1            (vmem_desc_ppn1_q),
      .i_page_offset     (vmem_desc_page_offset_q),
      .i_first_elem      (vmem_desc_first_elem_q),
      .i_last_elem       (vmem_desc_last_elem_q),
      .i_eew_log2        (vmem_desc_eew_log2_q),
      .i_run_sector      (vmem_desc_run_sector_q),
      .i_stride2         (vmem_desc_stride2_q),
      .i_cancel_run      (i_flush_all),
      .i_row_stride      (64'd0),
      .i_row_count       (16'd1),
      .i_active_mask     (vmem_desc_active_mask_q),
      .i_is_store        (vmem_desc_is_store_q),
      .i_vd_vs3          (vmem_desc_vd_vs3_q),
      .i_reg_mask        (vmem_desc_mask_q),
      .i_vmt_idx         (vmem_desc_vmt_idx_q),
      .i_free_vmt_on_done(vmem_desc_free_vmt_q),
      .i_wb_hold         (vmu_wb_hold),
      .o_accept_ctx      (vmu_accept_ctx),
      .i_seg0            (vmem_desc_seg0_q),
      .i_seg1            (vmem_desc_seg1_q),
      .o_ready           (vmu_ready),
      .o_pmu_wait        (pmu_vmu_wait),
      .o_idle            (vmu_idle),
      .o_idle_next       (vmu_idle_next),
      .o_done            (vmu_done),
      .o_run_error       (vmu_run_error),
      .o_run_error_upper (vmu_run_error_upper),
      .o_vmt_done_valid  (vmu_vmt_done_valid),
      .o_vmt_done_idx    (vmu_vmt_done_idx),
      .o_load_mask       (vmu_load_mask),
      .o_store_mask      (vmu_store_mask),
      .o_load_mask_kept  (),
      .o_store_mask_kept (),
      .o_ctx_mask        (vmu_ctx_mask),
      .o_ctx_load_kept   (vmu_ctx_load_kept),
      .o_ctx_store_kept  (vmu_ctx_store_kept),
      .o_store_busy      (vmu_store_busy),
      .o_xr_req          (vmu_xr_req),
      .i_xr_grant        (port4_grant[2]),
      .o_xr_en           (vmu_xr_en),
      .o_xr_addr         (vmu_xr_addr),
      .i_xr_data         (xr_data),
      .o_xw_en           (vmu_xw_en),
      .o_xw_addr         (vmu_xw_addr),
      .o_xw_data         (vmu_xw_data),
      .o_xw_be           (vmu_xw_be),
      .o_lc_req_valid    (o_lc_req_valid),
      .i_lc_req_ready    (i_lc_req_ready),
      .o_lc_req_write    (o_lc_req_write),
      .o_lc_req_addr     (o_lc_req_addr),
      .o_lc_req_data     (o_lc_req_data),
      .o_lc_req_mask     (o_lc_req_mask),
      .o_lc_req_id       (o_lc_req_id),
      .i_lc_resp_valid   (i_lc_resp_valid),
      .i_lc_resp_id      (i_lc_resp_id),
      .i_lc_resp_data    (i_lc_resp_data),
      .i_lc_resp_error   (i_lc_resp_error),
      .o_fatal           (o_vmu_fatal),
      .o_fatal_addr      (o_vmu_fatal_addr)
  );

  // Vector HPM, selectors 0x20..0x2e. None of these observations feed
  // issue, arbitration, write enables, or completion. Compare the sampled
  // queue with its registered dequeue, never with the live pop. Similarly
  // use the independent register-mask comparison for memory hazards. It
  // cannot tell which side is older, so EARLY_LOAD reads the issue verdict.
  logic [14:0] pmu_sample_q;
  logic pmu_queued_q, pmu_raw_q, pmu_port_q, pmu_memory_q, pmu_denied_q;
  logic pmu_rob_live_q;
  always_ff @(posedge i_clk) begin
    pmu_rob_live_q <= !i_rst && !i_rob_empty;
    pmu_queued_q <= count_q != 0;
    pmu_memory_q <= (EARLY_LOAD ? vmu_hazard_q : vmu_hazard) ||
        (!arith_may_issue && !(e_is_grp_alu && group_memory_ready));
    // While an FP instruction shares the ports, the context query holds that
    // instruction's own registers, so pmu_fp_conflict only reports that it is
    // live. The head waits for a result only if peer_hit finds an overlap.
    pmu_raw_q <= (e_is_extra && eng_int_stream_ready && active_stream_q.valid &&
                  next_stream.valid && !stream_clear_q) ||
        (e_is_crypto && eng_crypto_stream_ready && crypto_owner_q.valid &&
         crypto_next.valid && !crypto_clear_q) ||
        (e_is_fp && pmu_fp_conflict && (!pair_fp_q || peer_hit != '0));
    pmu_port_q <= issued_non_grp_q || (e_is_grp_alu && pmu_cmp) ||
        (|(pmu_busy & ~{e_is_crypto, e_is_fp, e_is_extra, e_is_grp_alu}));
    pmu_denied_q <= |({vmu_xr_req, vhead_vrf_read_req, ov_port4_req} & ~port4_grant);

    pmu_sample_q[0] <= !vec_backend_idle || pmu_head_active ||
        xs != X_IDLE || ov_state_q != OV_IDLE;
    pmu_sample_q[5:1] <= pmu_beats;
    pmu_sample_q[6] <= vmu_xw_en && (|vmu_xw_be);
    // Capture both handshake and type before pay_rd changes.
    pmu_sample_q[7] <= o_lc_req_valid && i_lc_req_ready && o_lc_req_write;
    pmu_sample_q[8] <= o_commit_hold || xs == X_WAIT ||
        (count_q == 0 && pmu_rob_live_q && head_uses_viq_q[head_tag_q] && !cpush_valid_q);
    pmu_sample_q[11:9] <= '0;
    pmu_sample_q[12] <= pmu_head_wait || pmu_vmu_wait;
    pmu_sample_q[13] <= pmu_head_run || pmu_iter;
    pmu_sample_q[14] <= pmu_concurrent;
  end

  // Only the three issue reasons are exclusive. Compute and memory can
  // make progress on the same edge as a stall. See docs/vector-pmu.md.
  wire  pmu_stall = pmu_queued_q && !arith_pop_d1_q;
  wire  pmu_memory = pmu_stall && pmu_memory_q;
  wire  pmu_port = !pmu_memory && (pmu_denied_q || (pmu_stall && pmu_port_q));
  wire  pmu_raw = pmu_stall && !pmu_memory && !pmu_port && (pmu_raw_q || pmu_group_raw_q);
  logic pmu_valid_q;
  always_ff @(posedge i_clk) begin
    pmu_valid_q <= !i_rst;
    if (i_rst || !pmu_valid_q) o_vec_pmu_pulse_q <= '0;
    else
      o_vec_pmu_pulse_q <= {
        1'b0, pmu_sample_q[14:12], pmu_memory, pmu_port, pmu_raw, pmu_sample_q[8:0]
      };
  end

  assign o_vtox_complete = vhead_complete.valid ? vhead_complete :
      (vtox_only_complete.valid ? vtox_only_complete : ov_complete);
  vec_vmt_completion u_vmt_completion (
      .i_head_valid(zero_vmt_done_valid),
      .i_head_idx(zero_vmt_done_idx),
      .i_mem_valid(vmu_vmt_done_valid),
      .i_mem_idx(vmu_vmt_done_idx),
      .o_done_mask(o_vmt_done_mask)
  );

`ifndef SYNTHESIS
`ifndef FORMAL
  logic x_reset_seen_q = 1'b0;
  // The vl and vstart that the head check judged for the last OP-VE. Its
  // queue entry samples the CSRs again at the registered commit, and the
  // engine trusts that second sample to be whole element groups.
  logic x_group_sampled_q;
  logic [15:0] x_group_vl_q, x_group_vstart_q;
  logic [1:0] x_group_altfmt_q;
  always @(posedge i_clk) begin
    if (i_rst) x_group_sampled_q <= 1'b0;
    else if (xs == X_IDLE && xs_start && group_fast) begin
      x_group_sampled_q <= 1'b1;
      x_group_vl_q <= i_vl;
      x_group_vstart_q <= '0;
      x_group_altfmt_q <= i_altfmt;
    end else if (xs == X_WAIT && xwait_q == 2'd1 &&
                 ((xi[6:0] == riscv_pkg::OPC_OP_VE) || head_mx_q[vtox_tag_q])) begin
      x_group_sampled_q <= 1'b1;
      x_group_vl_q <= i_vl;
      x_group_vstart_q <= i_vstart;
      x_group_altfmt_q <= i_altfmt;
    end
  end
  // Build the matrix footprints independently of the dispatch and VIQ
  // metadata. The destination holds old C as well as the final result.
  if (ZvvmComputeEnabled) begin : gen_mx_reservation_check
    logic [31:0] c_mask_q, ab_mask_q;
    always @(posedge i_clk) begin
      if (x_reset_seen_q && !i_rst && pop_mx_exec) begin
        logic [31:0] group_mask, c_mask, ab_mask;
        group_mask = (32'd1 << (1 << e_vtype[1:0])) - 1;
        c_mask = ((32'd1 << (VLEN / 32)) - 1) << e_insn[11:7];
        ab_mask = (group_mask << e_insn[19:15]) | (group_mask << e_insn[24:20]);
        p_mx_exclusive_issue : assert (eng_idle && !pair_fp_q && !join_fp);
        p_mx_footprint : assert (e_wr_mask == c_mask && e_rw_mask == (ab_mask | c_mask));
        c_mask_q  <= c_mask;
        ab_mask_q <= ab_mask;
      end
      if (x_reset_seen_q && !i_rst && u_engine.mx_busy_q) begin
        p_mx_keep_c : assert ((arith_res_wr & c_mask_q) == c_mask_q);
        p_mx_keep_ab : assert ((arith_res_rd & ab_mask_q) == ab_mask_q);
        p_mx_no_join : assert (!pair_fp_q && !dot_owned_q && !pop);
        p_mx_write_reserved : assert (!u_engine.mx_we || c_mask_q[u_engine.mx_waddr]);
      end
    end
  end
  // The registers of live loads that are older than the queue head, and of
  // those that may write now. Without EARLY_LOAD both are vmu_load_mask.
  logic [31:0] x_older_load_mask, x_writing_load_mask;
  always_comb begin
    x_older_load_mask   = '0;
    x_writing_load_mask = '0;
    for (int c = 0; c < 2; c++) begin
      if (u_vmu.ctx_load_report_q[c]) begin
        if (!ctx_older[c][0]) x_older_load_mask = x_older_load_mask | vmu_ctx_mask[32*c+:32];
        if (!vmu_wb_hold[c]) x_writing_load_mask = x_writing_load_mask | vmu_ctx_mask[32*c+:32];
      end
    end
  end
  always @(posedge i_clk) begin
    if (i_rst) x_reset_seen_q <= 1'b1;
    if (x_reset_seen_q && !i_rst) begin
      assert (!(push && count_q == ($clog2(Depth) + 1)'(Depth) && !pop))
      else $fatal(1, "vec_unit: retired arithmetic overflows the issue queue");
      assert (!o_vxsat_set || o_csr_pending[0])
      else $fatal(1, "vec_unit: saturation without a pending CSR effect");
      assert (!o_fp_flags_valid || o_csr_pending[1])
      else $fatal(1, "vec_unit: FP flags without a pending CSR effect");
      if (varith_commit_only && insn_q[i_commit_tag][6:0] == riscv_pkg::OPC_OP_VE) begin
        assert (i_vl[1:0] == 2'b00 && i_vstart[1:0] == 2'b00)
        else
          $error(
              "vec_unit: element group queued with vl %0d, vstart %0d (tag %0d)",
              i_vl,
              i_vstart,
              i_commit_tag
          );
        assert (x_group_sampled_q && i_vl == x_group_vl_q && i_vstart == x_group_vstart_q)
        else
          $error(
              "vec_unit: element group queued with vl %0d, vstart %0d; head check saw %0d, %0d",
              i_vl,
              i_vstart,
              x_group_vl_q,
              x_group_vstart_q
          );
      end
      if (varith_commit_only && ZvvmComputeEnabled && riscv_pkg::vector_matrix_ok(
              insn_q[i_commit_tag], ZvvmEnabled[1], ZvvmEnabled[2]
          )) begin
        assert (!riscv_pkg::matrix_head_illegal(
            insn_q[i_commit_tag], i_vl[2:0], i_vtype[1:0], |i_vstart, i_altfmt
        ))
        else
          $error(
              "vec_unit: matrix op queued with illegal head state vl %0d, vstart %0d, altfmt %0b",
              i_vl,
              i_vstart,
              i_altfmt
          );
        assert (x_group_sampled_q && i_vl == x_group_vl_q && i_vstart == x_group_vstart_q &&
                i_altfmt == x_group_altfmt_q && i_commit_value == {62'b0, x_group_altfmt_q})
        else
          $error(
              "vec_unit: matrix op state drifted between head check and commit (tag %0d)",
              i_commit_tag
          );
      end
      assert (!(push && (count_q == ($clog2(Depth) + 1)'(Depth))))
      else $error("vec_unit: cpush_q requested a push with VIQ already full");
      assert (!push || ((cpush_vd_q & ((5'd1 << cpush_wlog2_q) - 5'd1)) == 5'd0))
      else
        $error(
            "vec_unit: misaligned committed varith vd %0d for wr_log2 %0d",
            cpush_vd_q,
            cpush_wlog2_q
        );
      assert (!vhead_vrf_read_en || vhead_port_claim_q)
      else $error("vec_unit: vhead_vrf_read_en asserted without vhead_port_claim_q");
      assert (!vmu_xr_en || vmu_busy)
      else $error("vec_unit: vmu_xr_en asserted with the memory unit idle");
      assert (!(vmu_busy && vhead_vrf_read_en))
      else $error("vec_unit: an active memory unit and vhead_vrf_read_en overlapped on port 4");
      assert (!(xs == X_OUT && (i_rob_empty || i_head_tag != vtox_tag_q)))
      else
        $error(
            "vec_unit: head-service result presented for tag %0d, head %0d, empty %0b",
            vtox_tag_q,
            i_head_tag,
            i_rob_empty
        );
      if ($past(!i_rst && ov_state_q == OV_OUT)) begin
        if ($past(flush_spec_d1_q || ov_partial_killed)) begin
          p_offhead_cancel : assert (ov_state_q == OV_IDLE);
        end else if ($past(ov_done)) begin
          p_offhead_handoff : assert (ov_state_q == ($past(ov_next_ready) ? OV_CHK : OV_IDLE));
        end else begin
          p_offhead_hold : assert (ov_state_q == OV_OUT);
        end
      end
      assert (!(ov_complete.valid && i_rob_empty))
      else $error("vec_unit: off-head vector-to-scalar result presented on empty ROB");
      assert (!((ov_state_q != OV_IDLE) && !flush_spec_d1_q && i_flush_en) || (is_younger(
          ov_tag_q, i_flush_tag, head_tag_q
      ) == is_younger(
          ov_tag_q, i_flush_tag, i_head_tag
      )))
      else $error("vec_unit: head_tag_q disagreed with i_head_tag on off-head partial flush");
      assert (!vec_backend_idle_q || vec_backend_idle)
      else $error("vec_unit: registered backend idle disagreed with live backend idle");
      assert (!(vmu_done && vmu_idle))
      else $error("vec_unit: vmu_done and vmu_idle asserted in the same cycle");
      // The registered issue verdict and busy state match the live ones. A
      // command the memory unit accepted on the edge of a fatal response error
      // was dropped, so its registered overlap no longer matches a live owner.
      assert ((count_q == '0) || o_vmu_fatal ||
              (vmu_hazard_q == (|((e_rw_mask & x_older_load_mask) |
                                  (e_wr_mask & vmu_store_mask)))))
      else $error("vec_unit: registered memory overlap verdict disagreed with the head");
      // A retired memory instruction finds all older arithmetic in the queue.
      assert (!desc_launch_valid || !cpush_valid_q)
      else $error("vec_unit: a memory command launched before older arithmetic was queued");
      assert (vmu_busy_q == vmu_busy)
      else $error("vec_unit: registered memory unit busy state disagreed with its idle output");
      assert (!vmem_desc_valid_q || (vmem_desc_mask_q == u_vmu.cmd_decoded_mask))
      else $error("vec_unit: descriptor register group disagreed with the memory unit's");
      // Serial commands (element runs, partial launches) start in an empty unit.
      assert (!vmu_accept || vmem_desc_free_vmt_q || vmu_idle)
      else $error("vec_unit: a serial memory command launched beside another");
      assert (!(alloc_q_valid && i_commit_valid && (i_commit_tag == alloc_q_tag)))
      else $error("vec_unit: commit arrived for tag still in alloc_q (%0d)", alloc_q_tag);
      assert (!u_engine.crypto_we || arith_res_wr[u_engine.crypto_waddr]);
      assert (!(eng_crypto_final_read && (|tail_wr_q[0] || |tail_wr_q[1])));
      assert (count_q == 0 || (head_src_mask_q == viq_src_mask_q[head_q]))
      else $error("vec_unit: registered head source mask disagreed with viq_src_mask_q[head_q]");
      assert (!u_engine.aux_we || arith_res_wr[u_engine.aux_waddr])
      else $error("vec_unit: unreserved auxiliary write");
      assert (!(stream_read_done && !active_stream_q.mul && |tail_wr_q[0]))
      else $error("vec_unit: product and reduction scheduled for the same write edge");
      assert ($onehot0({pop_grp, pop_int_exec, pop_fp_exec, pop_crypto_exec, pop_mx_exec}))
      else $error("vec_unit: multiple engine issue pulses active at once");
      assert (pair_fp_q || u_engine.fp_idle ||
              (pop == pop_fp_exec && (load_head_masks && head_from_push) == fp_head_from_push))
      else $error("vec_unit: FP conflict query missed a head change with the FP unit busy");
      assert (backend_push_d1_q || backend_vload_d1_q ||
              ((backend_wr_mask_live & ~backend_wr_mask_q) == 32'd0))
      else
        $error(
            "vec_unit: live backend write mask %h not covered by registered mask %h",
            backend_wr_mask_live,
            backend_wr_mask_q
        );
      if (xs == X_OUT && xi[6:0] == riscv_pkg::OPC_OP_VE) assert (xres_q == 64'(xi));
      if (xs == X_OUT && head_mx_q[vtox_tag_q]) assert (xres_q == {62'b0, x_group_altfmt_q});
      assert (!(vhead_complete.valid && vtox_only_complete.valid));
      // Distinct owners may finish together; no completion can be dropped.
      assert (!(zero_vmt_done_valid && vmu_vmt_done_valid) ||
              zero_vmt_done_idx != vmu_vmt_done_idx);
      assert (!zero_vmt_done_valid || o_vmt_done_mask[zero_vmt_done_idx]);
      assert (!vmu_vmt_done_valid || o_vmt_done_mask[vmu_vmt_done_idx]);
      assert ($onehot0({ov_xr_en, vhead_vrf_read_en, vmu_xr_en}));
      assert ($onehot0(port4_grant));
      assert (!ov_xr_en || port4_grant[0]);
      assert (!vhead_vrf_read_en || port4_grant[1]);
      assert (!vmu_xr_en || port4_grant[2]);
      assert (!(vmu_xw_en && vhead_vrf_write_en));
      // Executing arithmetic and the memory unit never meet on a register:
      // while the memory unit owns a load's destination group, arithmetic
      // neither reads nor writes it, and while it owns a store's source
      // group, arithmetic does not write it. Each memory-side VRF access
      // stays outside the arithmetic reservations. Older arithmetic may still
      // use the registers of a load that it holds back.
      assert ((((arith_res_rd | arith_res_wr) & x_writing_load_mask) == 32'd0) &&
              ((arith_res_wr & vmu_store_mask) == 32'd0))
      else
        $error(
            "vec_unit: arithmetic reservations rd %08x wr %08x meet memory registers %08x/%08x",
            arith_res_rd,
            arith_res_wr,
            x_writing_load_mask,
            vmu_store_mask
        );
      assert (!vmu_xw_en || (!arith_res_rd[vmu_xw_addr] && !arith_res_wr[vmu_xw_addr]))
      else $error("vec_unit: memory load wrote v%0d inside an arithmetic reservation", vmu_xw_addr);
      assert (!vmu_xr_en || !arith_res_wr[vmu_xr_addr])
      else $error("vec_unit: memory store read v%0d with an arithmetic write pending", vmu_xr_addr);
      assert (!vhead_vrf_write_en ||
              (!arith_res_rd[vhead_vrf_write_addr] && !arith_res_wr[vhead_vrf_write_addr]));
      assert (!(fp_read_q && hmmu_rf_read_en));
      assert (!vmem_tail_valid_q || vmem_desc_valid_q);
      assert (!(vmem_desc_valid_q && vmem_desc_run_sector_q) || !vmem_tail_valid_q);
      assert (!(desc_launch_valid && vmem_tail_valid_q && !vmu_accept));
      assert (!head_desc_reserved || !vmem_tail_valid_q);
      assert (!desc_launch_valid || !desc_launch_free_vmt || head_desc_reserved);
    end
  end
  if (Pair) begin : gen_check_pair
    logic joined_q;
    logic [31:0] joined_rw_q, joined_wr_q;
    always_ff @(posedge i_clk) begin
      joined_q <= !i_rst && join_fp;
      joined_rw_q <= non_grp_rw_mask_q;
      joined_wr_q <= non_grp_wr_mask_q;
      if (x_reset_seen_q && !i_rst) begin
        if (pair_fp_q) begin
          p_pair_no_fp_issue :
          assert (!pop_fp_exec && !fp_prepare && !fp_head_from_push && !pop_crypto_exec &&
                  !pop_mx_exec);
          p_pair_query :
          assert (u_engine.i_fp_rw_mask == pair_rw_q && u_engine.i_fp_wr_mask == pair_wr_q);
          p_pair_peer :
          assert (!pop || (allow_peer_q && peer_hit == '0 &&
                  ((pop_grp && peer_group) || (pop_int_exec && peer_int))));
          p_pair_owner : assert (aux_idle || (dot_owned_q && aux_res_valid_q));
          p_pair_flags : assert (fp_idle || o_csr_pending[1]);
          p_pair_no_sat : assert (!o_vxsat_set && !u_engine.u_fp_exec.fast_accept);
          if (!aux_idle)
            p_pair_disjoint : assert ((int_wr & pair_rw_q) == '0 && (int_rw & pair_wr_q) == '0);
          if (pop_grp) p_pair_group_after_read : assert (eng_pair_rd_done);
        end
        if (join_fp) begin
          p_join_state :
          assert (fp_idle && u_engine.fp_ready && !aux_idle && aux_res_valid_q && dot_owned_q &&
                  crypto_idle && group_empty && head_fp_pair && join_hit == '0);
          p_join_alone : assert (!solo_fp_pop && !fp_head_from_push && !fp_prepare);
        end
        // The clock that admits an FP instruction keeps every reservation of
        // the dot it joins. The dot releases nothing before it is replaced.
        if (joined_q)
          p_join_keeps_reservation :
          assert (non_grp_wr_mask_q == joined_wr_q && non_grp_rw_mask_q == joined_rw_q);
        p_fp_write_reserved : assert (!u_engine.fp_we || arith_res_wr[u_engine.fp_waddr]);
        p_pop_memory_clear : assert (!pop || !vmu_hazard_q);
      end
    end
  end
`endif
`endif

`ifdef VEC_UNIT_ISSUE_ADMISSION_PROOF
  // The queue, its masks and the two descriptor entries are the production
  // registers. Memory and execution may apply arbitrary backpressure.
  logic f_issue_past = 1'b0;
  logic f_disjoint, f_group_ready, f_memory_ready, f_group_wait_q, f_memory_wait_q;
  assign f_disjoint = (vmem_desc_mask_q & (vmem_desc_is_store_q ? e_wr_mask : e_rw_mask)) == 0;
  assign f_group_ready = count_q != 0 && !vmem_tail_valid_q && !head_desc_reserved &&
      !vmu_hazard_q && !issued_non_grp_q && e_is_grp_alu && eng_grp_ready;
  assign f_memory_ready = vmem_desc_valid_q && vmem_desc_free_vmt_q && vmu_ready &&
      !vmem_desc_run_sector_q &&
      (desc_early || (!desc_arith_hazard && !(EARLY_LOAD && arith_may_issue))) &&
      !i_fatal_stop && !o_vmu_fatal;
  always_ff @(posedge i_clk) begin
    f_issue_past <= 1'b1;
    assume (i_rst == !f_issue_past);
    f_group_wait_q <= !i_rst && vmem_desc_valid_q && vmem_desc_free_vmt_q &&
        !vmem_tail_valid_q && count_q != 0 && !vmu_accept && !pop && f_disjoint;
    f_memory_wait_q <= !i_rst && f_memory_ready && !vmu_accept;
    if (f_issue_past && !i_rst) begin
      if ($past(
              !i_rst && (i_fatal_stop || o_vmu_fatal ||
              (i_flush_all && vmem_desc_valid_q && vmem_desc_run_sector_q))
          )) begin
        p_cancelled_verdict : assert (!waiting_group_clear_q);
        c_cancelled_verdict : cover ($past(waiting_group_clear_q) && !waiting_group_clear_q);
      end
      p_waiting_group_masks :
      assert (!waiting_group_clear_q || (vmem_desc_valid_q && vmem_desc_free_vmt_q && f_disjoint));
      p_waiting_group_order :
      assert (!(pop_grp && vmem_desc_valid_q) || (EARLY_LOAD && arith_may_issue) ||
          (vmem_desc_free_vmt_q && f_disjoint &&
          !vmem_tail_valid_q && !head_desc_reserved && !vmu_hazard_q));
      p_waiting_group_progress : assert (!(f_group_wait_q && f_group_ready) || pop_grp);
      p_waiting_memory_progress : assert (!(f_memory_wait_q && f_memory_ready) || vmu_accept);
      p_empty_on_credit :
      assert (!span_admit_q || ((EARLY_LOAD || count_q == 0) && !cpush_valid_q));
      if ($past(
              !i_rst && count_q == 1 && pop && !cpush_valid_q && !varith_commit_only &&
              !vmem_tail_valid_d && !head_desc_reserved && !o_vmu_fatal && !i_fatal_stop
          )) begin
        p_final_issue_credit : assert (span_admit_q);
        c_final_issue_credit : cover (span_admit_q);
      end
      c_waiting_load_group :
      cover (f_group_wait_q && f_group_ready && pop_grp && !vmem_desc_is_store_q && !vmu_accept);
      c_waiting_store_group :
      cover (f_group_wait_q && f_group_ready && pop_grp && vmem_desc_is_store_q && !vmu_accept);
      c_waiting_alias_blocked : cover (f_group_ready && vmem_desc_valid_q && !f_disjoint && !pop);
      c_waiting_memory_progress : cover (f_memory_wait_q && f_memory_ready && vmu_accept);
    end
  end
  // With EARLY_LOAD, count the queued arithmetic older than each memory
  // instruction from the launch, acceptance and issue pulses alone, and
  // state the order rules on these counts. Commits are free here, so the
  // rules cover only histories in which the queue never overflowed.
  if (EARLY_LOAD) begin : gen_f_order
    logic [$clog2(Depth):0] f_desc_q, f_tail_q, f_desc_n, f_tail_n, f_launch_n;
    logic [7:0] f_ctx_q, f_ctx_n;  // four bits for each context
    logic [Depth-1:0] f_desc_code, f_tail_code;
    logic [2*Depth-1:0] f_ctx_code, f_ctx_older;
    logic [1:0] f_take, f_take_q, f_take_early_q, f_early_q, f_hold_q, f_issue_q, f_may_end_q;
    logic [1:0] f_load_q, f_store_q, f_older_issued_q;
    logic f_cmd_q, f_cmd_store_q, f_verdict, f_over_q, f_fits;
    logic [63:0] f_mask_q;
    logic [31:0] f_cmd_mask_q;
    logic v_hold_contract, v_hold_early, v_hold_end;
    assign f_take = {vmu_accept && vmu_accept_ctx, vmu_accept && !vmu_accept_ctx};
    assign f_fits = !f_over_q && (count_q <= 4'(Depth));
    for (genvar c = 0; c < 2; c++) begin : gen_f_ctx
      assign f_ctx_older[Depth*c+:Depth] = gen_early_load.gen_hold[c].older_ctx;
    end
    always_comb begin
      // The queue issues in order, so an issue lowers every count above zero.
      f_desc_n = f_desc_q - 4'(pop && (f_desc_q != '0));
      f_tail_n = f_tail_q - 4'(pop && (f_tail_q != '0));
      f_launch_n = count_q - 4'(pop);
      f_verdict = f_cmd_q && (|(f_cmd_mask_q & (f_cmd_store_q ? e_wr_mask : e_rw_mask)));
      v_hold_contract = 1'b0;
      v_hold_early = 1'b0;
      v_hold_end = 1'b0;
      for (int i = 0; i < Depth; i++) begin
        f_desc_code[i] = f_desc_q > 4'(i);
        f_tail_code[i] = f_tail_q > 4'(i);
        for (int c = 0; c < 2; c++) f_ctx_code[Depth*c+i] = f_ctx_q[4*c+:4] > 4'(i);
      end
      for (int c = 0; c < 2; c++) begin
        f_ctx_n[4*c+:4] = f_ctx_q[4*c+:4] - 4'(pop && (f_ctx_q[4*c+:4] != '0));
        if (f_load_q[c] && (|(f_mask_q[32*c+:32] & e_rw_mask))) f_verdict = 1'b1;
        if (f_store_q[c] && (|(f_mask_q[32*c+:32] & e_wr_mask))) f_verdict = 1'b1;
        if (vmu_wb_hold[c] != (f_take_q[c] ? f_take_early_q[c] : (vmu_wb_hold[c] && f_hold_q[c])))
          v_hold_contract = 1'b1;
        if (f_early_q[c] && (f_ctx_q[4*c+:4] != '0) && !vmu_wb_hold[c]) v_hold_early = 1'b1;
        // A held context must release on its first eligible edge.
        if (f_hold_q[c] && !f_take_q[c] && (vmu_wb_hold[c] != !f_may_end_q[c])) v_hold_end = 1'b1;
      end
    end
    always_ff @(posedge i_clk) begin
      if (vmu_accept && vmem_tail_valid_q) f_desc_q <= f_tail_n;
      else if (!vmem_desc_valid_q || vmu_accept) f_desc_q <= f_launch_n;
      else f_desc_q <= f_desc_n;
      f_tail_q <= desc_launch_valid ? f_launch_n : f_tail_n;
      f_over_q <= !i_rst && !f_fits;
      f_take_q <= i_rst ? '0 : f_take;
      f_hold_q <= i_rst ? '0 : vmu_wb_hold;
      f_mask_q <= vmu_ctx_mask;
      f_cmd_q <= !i_rst && vmu_accept && (f_desc_n == '0);
      f_cmd_store_q <= vmem_desc_is_store_q;
      f_cmd_mask_q <= vmem_desc_mask_q;
      for (int c = 0; c < 2; c++) begin
        f_ctx_q[4*c+:4]   <= i_rst ? '0 : (f_take[c] ? f_desc_n : f_ctx_n[4*c+:4]);
        f_take_early_q[c] <= desc_early;
        // Follow one held load across an older issue and its own release.
        if (i_rst || f_take[c] || !vmu_wb_hold[c]) f_older_issued_q[c] <= 1'b0;
        else if (pop && f_ctx_q[4*c+:4] != '0) f_older_issued_q[c] <= 1'b1;
        f_early_q[c] <= !i_rst && (f_take[c] ? desc_early : f_early_q[c]);
        // An older instruction that issued on the previous edge is not in
        // the registered reservations yet.
        f_issue_q[c] <= pop && ((f_take[c] ? f_desc_q : f_ctx_q[4*c+:4]) != '0);
        f_may_end_q[c] <= (f_ctx_q[4*c+:4] == '0) && !f_issue_q[c] &&
            !(|(vmu_ctx_mask[32*c+:32] & (arith_res_rd_q | arith_res_wr_q)));
        f_load_q[c] <= !i_rst && vmu_ctx_load_kept[c] && (f_ctx_n[4*c+:4] == '0);
        f_store_q[c] <= !i_rst && vmu_ctx_store_kept[c];
      end
      if (f_issue_past && !i_rst && f_fits) begin
        p_older_counts :
        assert ((!vmem_desc_valid_q || (gen_early_load.older_desc == f_desc_code)) &&
                (!vmem_tail_valid_q || (gen_early_load.older_tail == f_tail_code)) &&
                (f_ctx_older == f_ctx_code));
        p_older_bounds :
        assert ((!vmem_desc_valid_q || (f_desc_q <= count_q)) &&
                (!vmem_tail_valid_q || ((f_desc_q <= f_tail_q) && (f_tail_q <= count_q))) &&
                (f_ctx_q[3:0] <= count_q) && (f_ctx_q[7:4] <= count_q));
        p_early_is_retired_load :
        assert (!vmem_desc_valid_q ||
                (desc_early == (!vmem_desc_is_store_q && vmem_desc_free_vmt_q)));
        // Younger arithmetic passes a waiting instruction only as before, and
        // older arithmetic never waits for it.
        p_issue_order :
        assert (!pop || !vmem_desc_valid_q || (f_desc_q != '0) ||
                (pop_grp && waiting_group_clear_q && !vmem_tail_valid_q && !head_desc_reserved));
        p_older_may_issue : assert (!vmem_desc_valid_q || (f_desc_q == '0) || arith_may_issue);
        // A store or a serial load enters after all older arithmetic, once
        // the registered reservations show it.
        p_ordered_entry :
        assert (!vmu_accept || desc_early || ((f_desc_q == '0) && !arith_pop_d1_q));
        // The hold starts as a context takes a retired load and ends once,
        // after the last older instruction gives up the load's registers.
        p_hold_contract : assert (!v_hold_contract);
        p_hold_while_older : assert (!v_hold_early);
        p_hold_end : assert (!v_hold_end);
        // The head waits for every live command that it meets, except a load
        // that is younger.
        p_issue_verdict : assert ((count_q == '0) || (vmu_hazard_q == f_verdict));
        c_load_enters_early : cover (vmu_accept && desc_early && (f_desc_q != '0));
        c_older_issues_beside_load : cover (pop && (|vmu_wb_hold) && (|f_ctx_q));
        c_hold_ends_after_issue : cover (|(f_hold_q & ~f_take_q & f_older_issued_q & ~vmu_wb_hold));
      end
    end
  end
`endif

`ifdef VEC_UNIT_PREPARE_PROOF
  // Exercise the actual head, descriptor handoff and VMU together. The
  // memory modes have no arithmetic, so the arithmetic engine is abstracted
  // as idle; its VRF read data remains arbitrary. All memory control is
  // production RTL.
  //
  // The arithmetic mode (VEC_UNIT_ARITH_PROOF) retires one vector arithmetic
  // instruction (vadd.vx through the group pipeline or vmacc.vv through an
  // auxiliary executor) and one cached vle8.v or vse8.v, in either order,
  // with registers from v8..v11 that may or may not meet. The engine is a
  // ghost: an issued instruction holds every register it names for an
  // arbitrary time and exports them as its reservations while it is busy.
  // The memory unit must never write a register that executing or older
  // unfinished arithmetic reads or writes, nor gather a register it writes.
  logic f_past_valid = 1'b0;
  logic [2:0] f_start_q;
  logic f_cdb_d1_q, f_cdb_d2_q, f_first_retired_q, f_second_retired_q;
  logic [TagW-1:0] f_tag_d1_q, f_tag_d2_q;
  logic [15:0] f_lc_pending_q;
  logic f_unc_pending_q, f_walk_pending_q;
  logic [riscv_pkg::Sv39VpnBits-1:0] f_walk_vpn_q;
  logic f_cached_write_seen_q, f_prepared_overlap_q;
  (* anyseq *) logic f_reply, f_unc_reply, f_walk_reply;
  // The trace's configuration, chosen freely in the reset cycle and fixed
  // afterwards (this frontend leaves anyconst attributes unread).
  (* anyseq *)logic [8:0] f_cfg_in;
  logic [8:0] f_cfg_q;
`ifdef VEC_UNIT_STORE_WALK_UNCACHED_PROOF
  localparam bit FStoreUncached = 1'b1;
`else
  localparam bit FStoreUncached = 1'b0;
`endif
`ifdef VEC_UNIT_STORE_WALK_SERIAL_PROOF
  localparam bit FStoreSerial = 1'b1;
`else
  localparam bit FStoreSerial = 1'b0;
`endif
`ifdef VEC_UNIT_STORE_WALK_PROOF
  localparam bit FStoreWalk = 1'b1;
  `include "vec_unit_store_walk_inputs.svh"
`else
  localparam bit FStoreWalk = 1'b0;
`endif
`ifdef VEC_UNIT_ARITH_PROOF
  localparam bit FArith = 1'b1;
`else
  localparam bit FArith = 1'b0;
`endif
  logic f_arith_first, f_arith_aux, f_mem_store;
  logic [1:0] f_a_vd, f_a_vs, f_m_vd;
  assign {f_arith_first, f_arith_aux, f_mem_store, f_a_vd, f_a_vs, f_m_vd} = f_cfg_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) f_cfg_q <= f_cfg_in;
  end
  (* anyseq *) logic f_arith_retire, f_g_done;
  logic [4:0] fa_vd, fa_vs, fm_vd;
  logic [31:0] fa_wr, fa_rw, fa_insn, fm_insn;
  logic [TagW-1:0] fa_tag;
  logic fa_alloc, fa_commit, g_busy_q, a_retired_q, a_done_q, a_pending, f_early_entry_q;
  assign fa_vd = 5'd8 + 5'(f_a_vd);
  assign fa_vs = 5'd8 + 5'(f_a_vs);
  assign fm_vd = 5'd8 + 5'(f_m_vd);
  // vadd.vx reads vs2 and writes vd; vmacc.vv reads vs1 = vs2 and vd too.
  assign fa_wr = 32'd1 << fa_vd;
  assign fa_rw = fa_wr | (32'd1 << fa_vs);
  assign fa_insn = f_arith_aux ? {6'h2d, 1'b1, fa_vs, fa_vs, 3'd2, fa_vd, 7'h57} :
                                 {6'h00, 1'b1, fa_vs, 5'd1, 3'd4, fa_vd, 7'h57};
  assign fm_insn = {12'h020, 5'd1, 3'd0, fm_vd, f_mem_store ? 7'h27 : 7'h07};
  assign fa_tag = f_arith_first ? TagW'(3) : TagW'(4);
  assign fa_alloc = FArith && (f_start_q == (f_arith_first ? 3'd1 : 3'd2));
  // The arithmetic instruction retires as the head once allocated two
  // cycles; the memory instruction retires two cycles after its completion.
  assign fa_commit = FArith && f_arith_retire && !i_rob_empty && (i_head_tag == fa_tag) &&
                     !a_retired_q && (f_start_q >= (f_arith_first ? 3'd3 : 3'd4));
  assign a_pending = a_retired_q && !a_done_q;
  always_comb begin
    assume (i_rst == !f_past_valid);
    assume (!i_fatal_stop && !i_flush_all && !i_flush_spec && !i_flush_en);
    assume (!i_csr_wb_pending && i_sq_committed_empty && !i_int_take_armed);
    assume (i_head_safe && i_head_tag == (f_first_retired_q ? TagW'(4) : TagW'(3)) &&
            i_rob_empty == f_second_retired_q);
    assume (i_alloc == (f_start_q == 1 || f_start_q == 2));
    assume (i_alloc_tag == (f_start_q == 1 ? TagW'(3) : TagW'(4)));
    assume (!i_alloc_2 && !i_alloc_is_vtox && !i_alloc_is_vcfg && !i_alloc_is_vfscalar);
    if (FArith) begin
      assume (i_alloc_is_varith == fa_alloc && i_alloc_is_vmem == !fa_alloc);
      assume (i_alloc_is_vload == (!fa_alloc && !f_mem_store));
      assume (i_alloc_insn == (fa_alloc ? fa_insn : fm_insn));
      assume (i_alloc_vmt_idx == VmtIdxW'(0));
      assume (i_commit_valid == (f_cdb_d2_q || fa_commit) && !i_commit_exception);
      assume (i_commit_tag == (fa_commit ? fa_tag : f_tag_d2_q));
      assume (i_rf_read_data == 64'h80000100);
      // The ghost engine: busy from the edge after an issue pulse until an
      // arbitrary later edge; the group pipeline exports its reservations.
      assume (eng_idle == !g_busy_q && eng_grp_ready == !g_busy_q && eng_fp_ready == !g_busy_q);
      assume (eng_wr_mask == ((g_busy_q && !f_arith_aux) ? fa_wr : 32'd0));
      assume (eng_rd_mask == ((g_busy_q && !f_arith_aux) ? fa_rw : 32'd0));
      assume (!i_translate);
    end else begin
      assume (!i_alloc_is_varith && i_alloc_is_vmem &&
              i_alloc_is_vload == !(FStoreWalk && f_start_q == 1));
      assume (i_alloc_insn == ((FStoreWalk && f_start_q == 1) ? 32'h02008427 :
                              (FStoreWalk && FStoreSerial) ? 32'h08108407 : 32'h02008407));
      assume (i_alloc_vmt_idx == (f_start_q == 1 ? VmtIdxW'(0) : VmtIdxW'(1)));
      assume (i_commit_valid == f_cdb_d2_q && i_commit_tag == f_tag_d2_q && !i_commit_exception);
      assume (i_rf_read_data == (!f_first_retired_q ? 64'h80000100 :
                                 FStoreWalk ? 64'h400100 : 64'h20100));
      assume (eng_idle && eng_grp_ready && eng_fp_ready && eng_wr_mask == 0 && eng_rd_mask == 0);
      assume (i_translate == (FStoreWalk && f_first_retired_q));
    end
    assume (i_alloc_vtype == 0 && i_vl == 1 && i_vtype == 0 && i_vstart == 0);
    assume (!i_vcfg_commit_valid && i_grant);
    assume (!i_eff_priv_u &&
            !i_sum && !i_mxr && i_pm_mode == riscv_pkg::EnvcfgPmmOff && !i_tlb_invalidate);
    assume (i_lc_resp_valid == (f_reply && f_lc_pending_q[i_lc_resp_id]));
    assume (!i_lc_resp_error && !i_unc_resp_error);
    assume (i_unc_resp_valid == (f_unc_reply && f_unc_pending_q));
    assume (i_walk_resp_valid == (f_walk_reply && f_walk_pending_q));
    assume (i_walk_resp.vpn == f_walk_vpn_q &&
            i_walk_resp.ppn == ((FStoreWalk && FStoreUncached) ? 44'h20 : 44'h80001) &&
            i_walk_resp.level == 0 && i_walk_resp.pbmt == riscv_pkg::PbmtPma &&
            i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
            i_walk_resp.perm_r && i_walk_resp.perm_w && i_walk_resp.perm_d && !i_walk_resp.perm_u);
  end
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (i_rst) begin
      f_start_q <= '0;
      f_cdb_d1_q <= 1'b0;
      f_cdb_d2_q <= 1'b0;
      f_first_retired_q <= 1'b0;
      f_second_retired_q <= 1'b0;
      f_lc_pending_q <= '0;
      f_unc_pending_q <= 1'b0;
      f_walk_pending_q <= 1'b0;
      f_cached_write_seen_q <= 1'b0;
      f_prepared_overlap_q <= 1'b0;
      g_busy_q <= 1'b0;
      a_retired_q <= 1'b0;
      a_done_q <= 1'b0;
      f_early_entry_q <= 1'b0;
    end else begin
      if (vmu_accept && desc_arith_hazard) f_early_entry_q <= 1'b1;
      if (pop) g_busy_q <= 1'b1;
      else if (g_busy_q && f_g_done) begin
        g_busy_q <= 1'b0;
        a_done_q <= 1'b1;
      end
      if (fa_commit) a_retired_q <= 1'b1;
      if (f_start_q != 3'd7) f_start_q <= f_start_q + 3'd1;
      f_cdb_d1_q <= o_vtox_complete.valid && i_grant;
      f_cdb_d2_q <= f_cdb_d1_q;
      f_tag_d1_q <= o_vtox_complete.tag;
      f_tag_d2_q <= f_tag_d1_q;
      if (i_commit_valid && i_commit_tag == 3) f_first_retired_q <= 1'b1;
      if (i_commit_valid && i_commit_tag == 4) f_second_retired_q <= 1'b1;
      if (i_lc_resp_valid) f_lc_pending_q[i_lc_resp_id] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) f_lc_pending_q[o_lc_req_id] <= 1'b1;
      if (i_unc_resp_valid) f_unc_pending_q <= 1'b0;
      if (o_unc_req_valid) f_unc_pending_q <= 1'b1;
      if (i_walk_resp_valid) f_walk_pending_q <= 1'b0;
      if (o_walk_req_valid && i_walk_req_ready) begin
        f_walk_pending_q <= 1'b1;
        f_walk_vpn_q <= o_walk_vpn;
      end
      if (vmu_xw_en) f_cached_write_seen_q <= 1'b1;
      if (u_head_mmu.preparing_q && vmu_busy) f_prepared_overlap_q <= 1'b1;
      p_write_port_exclusive : assert (!(vmu_xw_en && vhead_vrf_write_en));
      p_uncached_after_full_drain :
      assert (!o_unc_req_valid || (!vmem_desc_valid_q && vmu_idle && !vmu_xw_en));
      p_serial_launch_alone : assert (!vmu_accept || vmem_desc_free_vmt_q || vmu_idle);
      p_read_grant_exclusive : assert ($onehot0({vmu_xr_en, vhead_vrf_read_en, ov_xr_en}));
      p_read_grant_owned : assert (({vmu_xr_en, vhead_vrf_read_en, ov_xr_en} & ~port4_grant) == 0);
      if (FStoreWalk && o_walk_req_valid) begin
        p_walk_after_vector_ack :
        assert (f_first_retired_q && f_lc_pending_q == 0 && !vmu_store_busy && !vmem_desc_valid_q);
      end
      if (FArith) begin
        p_load_write_outside_arith : assert (!vmu_xw_en || !g_busy_q || !fa_rw[vmu_xw_addr]);
        p_store_read_outside_arith : assert (!vmu_xr_en || !g_busy_q || !fa_wr[vmu_xr_addr]);
        if (f_arith_first) begin
          p_older_arith_before_load : assert (!vmu_xw_en || !a_pending || !fa_rw[vmu_xw_addr]);
          p_older_arith_before_store : assert (!vmu_xr_en || !a_pending || !fa_wr[vmu_xr_addr]);
        end
        c_memory_beside_arith : cover (vmu_cmd_valid && g_busy_q);
        c_arith_beside_memory : cover (pop && !vmu_idle);
        if (EARLY_LOAD) begin
          // Older arithmetic is queued before a retired load launches, so the
          // load can count it. The load then reads memory beside arithmetic
          // that uses its registers, and writes them afterwards.
          p_older_arith_queued : assert (!desc_launch_valid || !cpush_valid_q);
          c_early_load_writes : cover (vmu_xw_en && f_early_entry_q);
        end
      end else if (!FStoreWalk) begin
        c_cached_then_uncached_write : cover (f_cached_write_seen_q && vhead_vrf_write_en);
        c_preparation_with_cached_load : cover (f_prepared_overlap_q && o_unc_req_valid);
      end else if (!FStoreUncached && !FStoreSerial) begin
        c_store_then_walk : cover (f_prepared_overlap_q && o_walk_req_valid);
        c_translated_load_after_store : cover (f_second_retired_q && vmu_xw_en);
      end
    end
  end
`endif

`ifdef VEC_UNIT_STORE_WALK_PROOF
  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      if (!FStoreUncached) begin
        c_write_port_exclusive_trigger : cover (vmu_xw_en);
      end
      if (FStoreUncached) begin
        c_uncached_after_full_drain_trigger : cover (o_unc_req_valid);
        c_write_port_head : cover (vhead_vrf_write_en);
      end
      if (FStoreSerial) begin
        c_serial_launch_alone_trigger : cover (vmu_accept && !vmem_desc_free_vmt_q);
        c_read_port_head : cover (vhead_vrf_read_en);
      end
      c_read_grant_exclusive_trigger : cover (|{vmu_xr_en, vhead_vrf_read_en, ov_xr_en});
      c_read_grant_owned_trigger : cover (|{vmu_xr_en, vhead_vrf_read_en, ov_xr_en});
      c_walk_after_vector_ack_trigger : cover (o_walk_req_valid);
`ifdef VEC_UNIT_CLIENT_WITNESS
      // This cached store and load exercise the VMU read client and can
      // see a late store response. Check the excluded competitors and
      // delays on the same input bindings.
      if ($past(!i_rst)) begin
        c_witness_vmu : cover ($past(vmu_xr_req) && port4_grant[2] && vmu_xr_en);
        c_witness_late_ack :
        cover ($past(
            f_first_retired_q && (|f_lc_pending_q) && !i_lc_resp_valid
        ) && i_lc_resp_valid && u_head_mmu.preparing_q);
        p_excluded_head :
        assert (!($past(vhead_vrf_read_req) && port4_grant[1] && vhead_vrf_read_en));
        p_excluded_move : assert (!($past(ov_port4_req) && port4_grant[0] && ov_xr_en));
        p_excluded_contention : assert ($onehot0({vmu_xr_req, vhead_vrf_read_req, ov_port4_req}));
        p_excluded_scalar_delay :
        assert (!(f_first_retired_q && u_head_mmu.preparing_q && !i_sq_committed_empty));
        p_excluded_invalidate : assert (!(f_walk_pending_q && i_tlb_invalidate));
      end
`endif
    end
  end
`endif

`ifdef VEC_UNIT_CSR_MEMORY_PROOF
  // A retired store, a disjoint load and an FP divide share the production
  // descriptor and memory paths. Only the arithmetic datapath is abstracted:
  // it accepts the actual issue pulse, stays busy for an arbitrary interval,
  // and publishes flags on its first idle cycle. Memory responses and request
  // backpressure are arbitrary, and a full flush may follow retirement.
  logic fc_past_q = 1'b0;
  logic [2:0] fc_start_q, fc_retired_q;
  logic fc_cdb_d1_q, fc_cdb_d2_q;
  logic [TagW-1:0] fc_tag_d1_q, fc_tag_d2_q;
  logic [15:0] fc_pending_q;
  logic fc_busy_q, fc_flags_q, fc_fp_retired_q, fc_flags_seen_q, fc_flush_seen_q;
  logic [31:0] fc_wr_q, fc_rw_q;
  (* anyseq *) logic fc_reply, fc_finish, fc_retire, fc_flush;
  wire fc_fp_alloc = fc_start_q == 3;
  wire fc_fp_commit = fc_retired_q == 2 && fc_start_q >= 5 && fc_retire;
  wire [31:0] fc_fp_insn = {6'h20, 1'b1, 5'd10, 5'd11, 3'd1, 5'd8, 7'h57};
  // Both memory commands are live: the posted store in a context or, once
  // captured, in the posted-store record, and the load in a context.
  wire fc_two_live = (u_vmu.ctx_live_q == 2'b11) || (u_vmu.rec_valid_q && (|u_vmu.ctx_live_q));
  always_comb begin
    assume (i_rst == !fc_past_q);
    assume (!i_fatal_stop && !i_flush_en);
    assume (i_flush_all == (fc_flush && fc_retired_q == 3));
    assume (i_flush_spec == i_flush_all);
    assume (!i_csr_wb_pending && i_sq_committed_empty && !i_int_take_armed);
    assume (i_head_safe && i_head_tag == TagW'(3 + fc_retired_q));
    assume (i_rob_empty == (fc_retired_q == 3));
    assume (i_alloc == (fc_start_q >= 1 && fc_start_q <= 3));
    assume (i_alloc_tag == TagW'(2 + fc_start_q));
    assume (!i_alloc_2 && !i_alloc_fault && !i_alloc_is_vtox);
    assume (!i_alloc_is_vcfg && !i_alloc_is_vfscalar);
    assume (i_alloc_is_varith == fc_fp_alloc && i_alloc_is_vmem == !fc_fp_alloc);
    assume (i_alloc_is_vload == (fc_start_q == 2));
    assume (i_alloc_insn == (fc_fp_alloc ? fc_fp_insn :
                            (fc_start_q == 1 ? 32'h0200e427 : 32'h0200e607)));
    assume (i_alloc_vmt_idx == (fc_start_q == 1 ? VmtIdxW'(0) : VmtIdxW'(1)));
    assume (i_commit_valid == (fc_cdb_d2_q || fc_fp_commit) && !i_commit_exception);
    assume (i_commit_tag == (fc_fp_commit ? TagW'(5) : fc_tag_d2_q));
    assume (i_rf_read_data == (fc_retired_q == 0 ? 64'h80000100 : 64'h80000200));
    assume (i_alloc_vtype == 9'h10 && i_vl == 1 && i_vtype == 9'h10 && i_vstart == 0);
    assume (!i_vcfg_commit_valid && i_grant && !i_translate);
    assume (!i_eff_priv_u && !i_sum && !i_mxr &&
            i_pm_mode == riscv_pkg::EnvcfgPmmOff && !i_tlb_invalidate);
    assume (!i_unc_resp_valid && !i_walk_resp_valid && !i_lc_resp_error);
    assume (i_lc_resp_valid == (fc_reply && fc_pending_q[i_lc_resp_id]));
    assume (eng_idle == !fc_busy_q && eng_grp_ready == !fc_busy_q && eng_fp_ready == !fc_busy_q);
    assume (eng_wr_mask == (fc_busy_q ? fc_wr_q : 32'd0));
    assume (eng_rd_mask == (fc_busy_q ? fc_rw_q : 32'd0));
    assume (o_fp_flags_valid == fc_flags_q && o_fp_flags == 5'd8 && !o_vxsat_set);
  end
  always_ff @(posedge i_clk) begin
    fc_past_q <= 1'b1;
    if (i_rst) begin
      fc_start_q <= 0;
      fc_retired_q <= 0;
      fc_cdb_d1_q <= 0;
      fc_cdb_d2_q <= 0;
      fc_pending_q <= 0;
      fc_busy_q <= 0;
      fc_wr_q <= 0;
      fc_rw_q <= 0;
      fc_flags_q <= 0;
      fc_fp_retired_q <= 0;
      fc_flags_seen_q <= 0;
      fc_flush_seen_q <= 0;
    end else begin
      if (fc_start_q < 7) fc_start_q <= fc_start_q + 1'b1;
      fc_cdb_d1_q <= o_vtox_complete.valid && i_grant;
      fc_cdb_d2_q <= fc_cdb_d1_q;
      fc_tag_d1_q <= o_vtox_complete.tag;
      fc_tag_d2_q <= fc_tag_d1_q;
      if (i_commit_valid) fc_retired_q <= fc_retired_q + 1'b1;
      if (fc_fp_commit) fc_fp_retired_q <= 1'b1;
      if (o_fp_flags_valid) fc_flags_seen_q <= 1'b1;
      if (i_flush_all) fc_flush_seen_q <= 1'b1;
      if (pop_fp_exec) begin
        fc_busy_q <= 1'b1;
        fc_wr_q   <= e_wr_mask;
        fc_rw_q   <= e_rw_mask;
      end else if (fc_finish) fc_busy_q <= 1'b0;
      fc_flags_q <= fc_busy_q && fc_finish;
      if (i_lc_resp_valid) fc_pending_q[i_lc_resp_id] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) fc_pending_q[o_lc_req_id] <= 1'b1;
      p_fp_pending_until_flags :
      assert (!(fc_fp_retired_q && !fc_flags_seen_q) || o_csr_pending[1]);
      p_flags_keep_pending : assert (!o_fp_flags_valid || o_csr_pending[1]);
      p_memory_has_no_csr_effect : assert (fc_fp_retired_q || fc_fp_commit || o_csr_pending == 0);
      p_no_saturation_effect : assert (!o_csr_pending[0]);
      p_active_fp_mask :
      assert (!fc_busy_q || (non_grp_busy_q && active_csr_q == 2'b10 &&
              arith_res_wr == (32'd1 << 8) &&
              arith_res_rd == ((32'd1 << 8) | (32'd1 << 10) | (32'd1 << 11))));
      p_posted_source_captured : assert (!pop_fp_exec || !vmu_store_mask[8]);
      c_two_context_flags : cover (o_fp_flags_valid && fc_two_live);
      c_flushed_two_context_flags : cover (fc_flush_seen_q && o_fp_flags_valid && fc_two_live);
      c_csr_released_before_memory : cover (fc_flags_seen_q && o_csr_pending == 0 && fc_two_live);
      c_all_drained : cover (fc_flags_seen_q && o_idle && o_csr_pending == 0);
    end
  end
`endif

`ifdef VEC_UNIT_ADMIT_PROOF
  // Four consecutive architectural commands use distinct table entries.
  // Independent response delays can fill both contexts and both queue slots.
  // The last two stores depend on the first two loads' register contents.
  logic f_admit_past = 1'b0;
  logic [2:0] f_alloc_count, f_retired_count, f_enqueued_count, f_issued_count;
  logic f_cdb_d1, f_cdb_d2;
  logic [TagW-1:0] f_cdb_tag_d1, f_cdb_tag_d2;
  logic [15:0] f_pending_ids;
  logic [3:0] f_owned, f_finished;
  logic f_full_flush_seen, f_partial_seen, f_config_seen;
  (* anyseq *) logic f_reply, f_flush, f_partial, f_config;
  // The head has published its range and holds its reserved entry, but has
  // not completed: a full flush may then discard it and all younger work
  // while older retired descriptors drain.
  logic f_head_done_q, f_pub_d1_q, f_armed_flushed_q, f_armed_flushed_d1_q;
  logic f_armed_settle_seen, f_armed_cdb_seen, f_armed_two_seen;
  // A store the memory unit accepted beside a live load of its registers:
  // it reads them as the load writes them, then may wait in the
  // posted-store record.
  logic f_fwd_store_q;
  logic [VmtIdxW-1:0] f_fwd_idx_q;
  (* keep *) logic f_armed_ok;
  assign f_armed_ok = head_desc_reserved && !f_head_done_q && !f_armed_flushed_q &&
                      (f_retired_count < 4);
  logic [4:0] f_alloc_reg;
  (* anyseq *) logic f_same_reg_in;
  logic f_same_reg;
`ifdef VEC_UNIT_ADMIT_CONTRACT_PROOF
  logic f_h_shape_seen;
  // Only values proved by the metadata and decode tasks are substituted.
  // The guards leave initial and unselected payloads unconstrained.
  (* anyseq *) logic [31:0] f_h_initial_is_varith_q;
  (* keep *) logic [31:0] f_h_bound_is_varith_q;
  assign f_h_bound_is_varith_q = f_admit_past ? 32'd0 : f_h_initial_is_varith_q;
  (* anyseq *)logic [31:0] f_h_initial_head_xs_q;
  (* keep *)logic [31:0] f_h_bound_head_xs_q;
  assign f_h_bound_head_xs_q = f_admit_past ? 32'd0 : f_h_initial_head_xs_q;
  (* anyseq *)logic [31:0] f_h_initial_ov_pend_q;
  (* keep *)logic [31:0] f_h_bound_ov_pend_q;
  assign f_h_bound_ov_pend_q = f_admit_past ? 32'd0 : f_h_initial_ov_pend_q;
  (* anyseq *)logic [3:0] f_h_initial_count_q;
  (* keep *)logic [3:0] f_h_bound_count_q;
  assign f_h_bound_count_q = f_admit_past ? 4'd0 : f_h_initial_count_q;
  (* anyseq *)logic [0:0] f_h_initial_cpush_valid_q;
  (* keep *)logic [0:0] f_h_bound_cpush_valid_q;
  assign f_h_bound_cpush_valid_q = f_admit_past ? 1'd0 : f_h_initial_cpush_valid_q;
  (* anyseq *)logic [1:0] f_h_initial_xs;
  (* keep *)logic [1:0] f_h_bound_xs;
  assign f_h_bound_xs = f_admit_past ? 2'(X_IDLE) : f_h_initial_xs;
  (* anyseq *)logic [2:0] f_h_initial_ov_state_q;
  (* keep *)logic [2:0] f_h_bound_ov_state_q;
  assign f_h_bound_ov_state_q = f_admit_past ? 3'(OV_IDLE) : f_h_initial_ov_state_q;
  (* anyseq *)logic [0:0] f_h_initial_issued_non_grp_q;
  (* keep *)logic [0:0] f_h_bound_issued_non_grp_q;
  assign f_h_bound_issued_non_grp_q = f_admit_past ? 1'd0 : f_h_initial_issued_non_grp_q;
  (* anyseq *)logic [0:0] f_h_initial_shape_run_q;
  (* keep *)logic [0:0] f_h_bound_shape_run_q;
  assign f_h_bound_shape_run_q = (f_h_shape_seen && !i_rst) ? 1'd0 : f_h_initial_shape_run_q;
  (* anyseq *)logic [0:0] f_h_initial_shape_zero_active_q;
  (* keep *)logic [0:0] f_h_bound_shape_zero_active_q;
  assign f_h_bound_shape_zero_active_q =
      (f_h_shape_seen && !i_rst) ? 1'd0 : f_h_initial_shape_zero_active_q;
  (* anyseq *)logic [1:0] f_h_initial_shape_eew_log2_q;
  (* keep *)logic [1:0] f_h_bound_shape_eew_log2_q;
  assign f_h_bound_shape_eew_log2_q =
      (f_h_shape_seen && !i_rst) ? 2'd0 : f_h_initial_shape_eew_log2_q;
  (* anyseq *)logic [15:0] f_h_initial_shape_first_p0_elem_q;
  (* keep *)logic [15:0] f_h_bound_shape_first_p0_elem_q;
  assign f_h_bound_shape_first_p0_elem_q =
      (f_h_shape_seen && !i_rst) ? 16'd0 : f_h_initial_shape_first_p0_elem_q;
  (* anyseq *)logic [15:0] f_h_initial_shape_last_active_elem_q;
  (* keep *)logic [15:0] f_h_bound_shape_last_active_elem_q;
  assign f_h_bound_shape_last_active_elem_q =
      (f_h_shape_seen && !i_rst) ? 16'd0 : f_h_initial_shape_last_active_elem_q;
  (* anyseq *)logic [VLEN-1:0] f_h_initial_shape_active_mask_q;
  (* keep *)logic [VLEN-1:0] f_h_bound_shape_active_mask_q;
  assign f_h_bound_shape_active_mask_q =
      (f_h_shape_seen && !i_rst) ? VLEN'(1) : f_h_initial_shape_active_mask_q;
  (* anyseq *)logic [15:0] f_h_initial_shape_vl_q;
  (* keep *)logic [15:0] f_h_bound_shape_vl_q;
  assign f_h_bound_shape_vl_q = (f_h_shape_seen && !i_rst) ? 16'd1 : f_h_initial_shape_vl_q;
  (* anyseq *)logic [8:0] f_h_initial_shape_vtype_q;
  (* keep *)logic [8:0] f_h_bound_shape_vtype_q;
  assign f_h_bound_shape_vtype_q = (f_h_shape_seen && !i_rst) ? 9'd0 : f_h_initial_shape_vtype_q;
  (* anyseq *)logic [15:0] f_h_initial_shape_vstart_q;
  (* keep *)logic [15:0] f_h_bound_shape_vstart_q;
  assign f_h_bound_shape_vstart_q = (f_h_shape_seen && !i_rst) ? 16'd0 : f_h_initial_shape_vstart_q;
  (* anyseq *) logic [31:0] f_h_unselected_insn;
  (* anyseq *) logic [VmtIdxW-1:0] f_h_unselected_idx;
  (* keep *) logic [31:0] f_h_head_insn;
  (* keep *) logic [VmtIdxW-1:0] f_h_head_idx;
  assign f_h_head_insn = (f_admit_past && is_vmem_q[i_head_tag]) ?
      {12'h020, 5'd1, 3'd0,
       (5'd8 + (f_same_reg ? 5'd0 : 5'((i_head_tag - TagW'(3)) & 1))),
       i_head_tag < TagW'(5) ? 7'h07 : 7'h27} : f_h_unselected_insn;
  assign f_h_head_idx = (f_admit_past && is_vmem_q[i_head_tag]) ?
      VmtIdxW'(i_head_tag - TagW'(3)) : f_h_unselected_idx;

  always_ff @(posedge i_clk) begin
    if (i_rst) f_h_shape_seen <= 1'b0;
    else if (u_head_mmu.f_admit_decode_write) f_h_shape_seen <= 1'b1;
    if (!i_rst && f_h_shape_seen) begin
      p_head_shape :
      assert (
          u_head_mmu.run_q == f_h_bound_shape_run_q &&
          u_head_mmu.zero_active_q == f_h_bound_shape_zero_active_q &&
          u_head_mmu.eew_log2_q == f_h_bound_shape_eew_log2_q &&
          u_head_mmu.first_p0_elem_q == f_h_bound_shape_first_p0_elem_q &&
          u_head_mmu.last_active_elem_q == f_h_bound_shape_last_active_elem_q &&
          u_head_mmu.active_mask_q == f_h_bound_shape_active_mask_q &&
          u_head_mmu.vl_q == f_h_bound_shape_vl_q &&
          u_head_mmu.vtype_q == f_h_bound_shape_vtype_q &&
          u_head_mmu.vstart_q == f_h_bound_shape_vstart_q);
    end
  end

  logic f_h_metadata_good;
  always_comb begin
    f_h_metadata_good = 1'b1;
    for (int t = 0; t < RobDepth; t++) begin
      if (is_vmem_q[t]) begin
        if (t < 3 || t > 6) f_h_metadata_good = 1'b0;
        else
          f_h_metadata_good &=
            insn_q[t] == {12'h020, 5'd1, 3'd0,
                         (5'd8 + (f_same_reg ? 5'd0 : 5'((t-3) & 1))),
                         t < 5 ? 7'h07 : 7'h27} &&
            vmt_idx_by_tag_q[t] == VmtIdxW'(t-3);
      end
    end
  end

`endif

  always_ff @(posedge i_clk) begin
    if (i_rst) f_same_reg <= f_same_reg_in;
  end
  assign f_alloc_reg = 5'd8 + (f_same_reg ? 5'd0 : 5'(f_alloc_count[0]));
`ifdef VEC_UNIT_ADMIT_COVER
  // Reach the ownership states with fixed payloads and ordered responses.
  // Response timing stays free; cancel the fourth preparation once per cause.
  // A full flush may discard an armed third or fourth instruction.
  logic [3:0] f_cover_id;
  (* anyseq *) logic f_armed_pick;
  always_comb begin
    f_cover_id = '0;
    for (int k = 15; k >= 0; k--) begin
      if (f_pending_ids[k]) f_cover_id = 4'(k);
    end
    assume (!f_same_reg_in && i_lc_req_ready && i_lc_resp_data == 0);
    assume (i_lc_resp_id == f_cover_id);
    assume (f_config == (!f_config_seen && f_retired_count == 3 &&
                         u_head_mmu.preparing_q && vmem_desc_valid_q));
    assume (f_partial == (!f_partial_seen && f_config_seen && f_retired_count == 3 &&
                          u_head_mmu.preparing_q && vmem_desc_valid_q));
    assume (f_flush == ((f_retired_count == 4 && vmem_tail_valid_q) ||
                        (f_armed_pick && f_armed_ok && f_retired_count >= 2)));
  end
`endif
  always_comb begin
    assume (i_rst == !f_admit_past);
    assume (!i_fatal_stop && !i_csr_wb_pending && i_sq_committed_empty && !i_int_take_armed);
    assume (i_alloc == (f_alloc_count < 4) && !i_alloc_2);
    assume (i_alloc_tag == TagW'(3 + f_alloc_count));
    assume (i_alloc_is_vmem && !i_alloc_is_varith && !i_alloc_is_vtox &&
            !i_alloc_is_vcfg && !i_alloc_is_vfscalar && !i_alloc_fault);
    assume (i_alloc_is_vload == !f_alloc_count[1]);
    assume (i_alloc_insn == {12'h020, 5'd1, 3'd0, f_alloc_reg, f_alloc_count[1] ? 7'h27 : 7'h07});
    assume (i_alloc_vmt_idx == VmtIdxW'(f_alloc_count) && i_alloc_vtype == 0);
    assume (i_head_safe == !i_flush_all && i_head_tag == TagW'(3 + f_retired_count) &&
            i_rob_empty == (f_retired_count == 4 || f_armed_flushed_q));
    assume (i_commit_valid == f_cdb_d2 && i_commit_tag == f_cdb_tag_d2 && !i_commit_exception);
    assume (i_vl == 1 && i_vtype == 0 && i_vstart == 0 && i_grant);
    assume (i_rf_read_data == 64'h80000100 + (64'(f_retired_count) << 5));
    assume (!i_translate && !i_eff_priv_u && !i_sum && !i_mxr &&
            i_pm_mode == riscv_pkg::EnvcfgPmmOff && !i_tlb_invalidate);
    assume (eng_idle && eng_grp_ready && eng_fp_ready && eng_wr_mask == 0 && eng_rd_mask == 0);
    assume (!i_walk_resp_valid && !i_unc_resp_valid && !i_unc_resp_error);
    assume (!i_lc_resp_error && i_lc_resp_valid == (f_reply && f_pending_ids[i_lc_resp_id]));
    // A full flush after the four retirements discards only younger work;
    // one while the head is armed discards the head and every younger
    // instruction. Partial flushes retain this head. A younger redirect
    // can preserve its preparation if the older backend has drained.
    assume (i_flush_all == (f_flush && (f_retired_count == 4 || f_armed_ok)));
    assume (i_flush_spec == i_flush_all);
    assume (i_flush_en == (f_partial && f_alloc_count == 4 &&
                          u_head_mmu.preparing_q) && i_flush_tag == 6);
    assume (i_vcfg_commit_valid == (f_config && u_head_mmu.preparing_q));
  end
  always_ff @(posedge i_clk) begin
    f_admit_past <= 1'b1;
    if (i_rst) begin
      f_alloc_count <= '0;
      f_retired_count <= '0;
      f_enqueued_count <= '0;
      f_issued_count <= '0;
      f_cdb_d1 <= 1'b0;
      f_cdb_d2 <= 1'b0;
      f_pending_ids <= '0;
      f_owned <= '0;
      f_finished <= '0;
      f_full_flush_seen <= 1'b0;
      f_partial_seen <= 1'b0;
      f_config_seen <= 1'b0;
      f_head_done_q <= 1'b0;
      f_pub_d1_q <= 1'b0;
      f_armed_flushed_q <= 1'b0;
      f_armed_flushed_d1_q <= 1'b0;
      f_armed_settle_seen <= 1'b0;
      f_armed_cdb_seen <= 1'b0;
      f_armed_two_seen <= 1'b0;
      f_fwd_store_q <= 1'b0;
    end else begin
      if (i_alloc) f_alloc_count <= f_alloc_count + 3'd1;
      if (i_commit_valid) f_retired_count <= f_retired_count + 3'd1;
      if (desc_launch_valid) f_enqueued_count <= f_enqueued_count + 3'd1;
      if (vmu_accept) begin
        f_issued_count <= f_issued_count + 3'd1;
        f_owned[vmem_desc_vmt_idx_q] <= 1'b1;
      end
      for (int k = 0; k < 4; k++) begin
        if (o_vmt_done_mask[k]) begin
          f_owned[k] <= 1'b0;
          f_finished[k] <= 1'b1;
        end
      end
      f_cdb_d1 <= o_vtox_complete.valid;
      f_cdb_d2 <= f_cdb_d1;
      f_cdb_tag_d1 <= o_vtox_complete.tag;
      f_cdb_tag_d2 <= f_cdb_tag_d1;
      if (i_lc_resp_valid) f_pending_ids[i_lc_resp_id] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) f_pending_ids[o_lc_req_id] <= 1'b1;
      if (i_flush_all && vmem_tail_valid_q) f_full_flush_seen <= 1'b1;
      if (i_flush_en && vmem_desc_valid_q) f_partial_seen <= 1'b1;
      if (i_vcfg_commit_valid && vmem_desc_valid_q) f_config_seen <= 1'b1;
      if (vhead_cdb_done) f_head_done_q <= 1'b1;
      else if (i_commit_valid) f_head_done_q <= 1'b0;
      f_pub_d1_q <= o_vmt_range_valid;
      f_armed_flushed_d1_q <= f_armed_flushed_q;
      if (i_flush_all && f_armed_ok) begin
        f_armed_flushed_q <= 1'b1;
        // The range is published in the settle cycle, the cycle before the
        // completion is offered.
        if (f_retired_count >= 2) begin
          if (f_pub_d1_q) f_armed_cdb_seen <= 1'b1;
          else f_armed_settle_seen <= 1'b1;
        end
        if (f_retired_count >= 2 && !f_finished[0] && !f_finished[1]) f_armed_two_seen <= 1'b1;
      end
      if (vmu_accept && vmem_desc_is_store_q && (|(vmem_desc_mask_q & vmu_load_mask))) begin
        f_fwd_store_q <= 1'b1;
        f_fwd_idx_q   <= vmem_desc_vmt_idx_q;
      end

`ifdef VEC_UNIT_ADMIT_CONTRACT_PROOF
      p_h_metadata :
      assert (f_h_metadata_good && (!is_vmem_q[i_head_tag] ||
          (insn_q[i_head_tag] == f_h_head_insn && vmt_idx_by_tag_q[i_head_tag] == f_h_head_idx)));
      p_h_alloc_limit : assert (f_alloc_count <= 4);
      p_h_no_nonmem :
      assert (is_varith_q == f_h_bound_is_varith_q &&
          head_xs_q == f_h_bound_head_xs_q && ov_pend_q == f_h_bound_ov_pend_q);
      p_h_idle_arithmetic :
      assert (count_q == f_h_bound_count_q &&
          cpush_valid_q == f_h_bound_cpush_valid_q && xs == f_h_bound_xs &&
          ov_state_q == f_h_bound_ov_state_q && issued_non_grp_q == f_h_bound_issued_non_grp_q);
      p_h_cdb_source :
      assert (o_vtox_complete.valid == vhead_complete.valid &&
          (!o_vtox_complete.valid || o_vtox_complete.tag == vhead_complete.tag));
`endif
`ifdef VEC_UNIT_ADMIT_ABSTRACT_PROOF
      p_retired_limit : assert (f_retired_count <= 4);
      p_enqueued_limit : assert (f_enqueued_count <= 4);
      p_issued_limit : assert (f_issued_count <= 4);
`endif
`ifdef VEC_UNIT_ADMIT_OWNER_PROOF
      p_owner_ctx0 :
      assert (!(u_vmu.ctx_live_q[0] || u_vmu.ctx_done_q[0]) ||
          (f_owned[u_vmu.ctx_vmt_idx_q[0]] && !f_finished[u_vmu.ctx_vmt_idx_q[0]]));
      p_owner_ctx1 :
      assert (!(u_vmu.ctx_live_q[1] || u_vmu.ctx_done_q[1]) ||
          (f_owned[u_vmu.ctx_vmt_idx_q[1]] && !f_finished[u_vmu.ctx_vmt_idx_q[1]]));
      // The posted-store record holds a retired store of its own entry from
      // the move until its completion; its busy flag is that state.
      p_owner_record :
      assert ((u_vmu.rec_busy_q == (u_vmu.rec_valid_q || u_vmu.rec_done_q)) &&
          (!u_vmu.rec_busy_q ||
           (f_owned[u_vmu.rec_vmt_idx_q] && !f_finished[u_vmu.rec_vmt_idx_q])));
      p_owner_distinct :
      assert ((!((u_vmu.ctx_live_q[0] || u_vmu.ctx_done_q[0]) &&
          (u_vmu.ctx_live_q[1] || u_vmu.ctx_done_q[1])) ||
          u_vmu.ctx_vmt_idx_q[0] != u_vmu.ctx_vmt_idx_q[1]) &&
          (!((u_vmu.ctx_live_q[0] || u_vmu.ctx_done_q[0]) &&
          (u_vmu.rec_valid_q || u_vmu.rec_done_q)) ||
          u_vmu.ctx_vmt_idx_q[0] != u_vmu.rec_vmt_idx_q) &&
          (!((u_vmu.ctx_live_q[1] || u_vmu.ctx_done_q[1]) &&
          (u_vmu.rec_valid_q || u_vmu.rec_done_q)) ||
          u_vmu.ctx_vmt_idx_q[1] != u_vmu.rec_vmt_idx_q));
      // A load report belongs to a live load context: a store context, which
      // the record frees without a completion, never reports a load.
      p_owner_report :
      assert ((u_vmu.ctx_load_report_q & ~(u_vmu.ctx_live_q & ~u_vmu.ctx_store_q)) == 0);
      // The issue datapath runs a live context's command, so only an issuing
      // context's store moves into the record on its capture edge.
      p_owner_issue :
      assert ((u_vmu.ctx_issuing_q & ~u_vmu.ctx_live_q) == 0 &&
          ((u_vmu.issue_state_q == 2'd0) || u_vmu.ctx_issuing_q[u_vmu.iss_ctx_q]));
      // One completion at a time: a context's or the record's.
      p_owner_exclusive :
      assert ((u_vmu.ctx_live_q & u_vmu.ctx_done_q) == 0 && $onehot0(
          u_vmu.ctx_done_q
      ) && !(u_vmu.rec_done_q && ((|u_vmu.ctx_done_q) || u_vmu.rec_valid_q)));
      p_owner_clear :
      assert (!(u_vmu.cmd_seen_q && u_vmu.cmd_clear_q && vmu_cmd_valid) || !u_vmu.cmd_conflict);
      p_owner_no_zero : assert (!zero_vmt_done_valid);
      p_owner_head_decoded : assert (f_h_shape_seen || u_head_mmu.f_admit_early_state);
      p_owner_counter_decoded :
      assert (f_h_shape_seen ||
          (f_retired_count == 0 && f_enqueued_count == 0 && f_issued_count == 0));
      p_owner_prefix : assert ((f_owned | f_finished) == 4'((5'd1 << f_issued_count) - 5'd1));
      p_owner_disjoint : assert ((f_owned & f_finished) == 0);
      p_owner_no_fatal : assert (!o_vmu_fatal && !u_head_mmu.fatal_q);
`endif
      p_queue_conservation :
      assert (f_enqueued_count - f_issued_count == 3'(vmem_desc_valid_q) + 3'(vmem_tail_valid_q));
      p_queue_prefix : assert (!vmem_tail_valid_q || vmem_desc_valid_q);
      p_reserved_credit : assert (!head_desc_reserved || !vmem_tail_valid_q);
      p_published_credit : assert (!o_vmt_range_valid || head_desc_reserved);
      p_queue_capacity : assert (!(desc_launch_valid && vmem_tail_valid_q && !vmu_accept));
      p_retired_enqueue :
      assert (!desc_launch_valid ||
          (head_desc_reserved && i_commit_valid &&
           desc_launch_vmt_idx == VmtIdxW'(f_enqueued_count)));
      p_selected_identity :
      assert (!vmem_desc_valid_q || vmem_desc_vmt_idx_q == VmtIdxW'(f_issued_count));
      p_second_identity :
      assert (!vmem_tail_valid_q || vmem_tail_q.vmt_idx == VmtIdxW'(f_issued_count + 3'd1));
      p_selected_owner_clear : assert (!vmu_accept || !u_vmu.cmd_conflict);
      p_completion_owned : assert ((o_vmt_done_mask & ~f_owned) == 0);
      p_completion_once : assert ((o_vmt_done_mask & f_finished) == 0);
      if (f_admit_past && !$past(i_rst) && $past(vmem_desc_valid_q && !vmu_accept)) begin
        p_selected_payload_stable : assert (vmem_head_q == $past(vmem_head_q));
      end
      // A flushed armed head returns its entry and leaves no completion,
      // publication or descriptor behind.
      p_armed_flush_released : assert (!f_armed_flushed_d1_q || !head_desc_reserved);
      p_armed_flush_inert :
      assert (!f_armed_flushed_q || (!vhead_complete.valid && !desc_launch_valid &&
              !o_vmt_range_valid));
      c_two_queued_two_contexts : cover (vmem_tail_valid_q && u_vmu.ctx_live_q == 2'b11);
      c_retire_enqueue_dequeue : cover (i_commit_valid && desc_launch_valid && vmu_accept);
      c_retired_flush_drains : cover (f_full_flush_seen && (&f_finished));
      c_partial_flush_resumes : cover (f_partial_seen && f_retired_count == 4);
      c_config_resumes : cover (f_config_seen && f_retired_count == 4);
      c_credit_with_two_contexts : cover (head_desc_reserved && u_vmu.ctx_live_q == 2'b11);
      c_armed_flush_settle_drains :
      cover (f_armed_settle_seen && f_finished == 4'((5'd1 << f_retired_count) - 5'd1));
      c_armed_flush_cdb_drains :
      cover (f_armed_cdb_seen && f_finished == 4'((5'd1 << f_retired_count) - 5'd1));
      // A store accepted beside its load waits in the posted-store record.
      c_forwarded_record :
      cover (f_fwd_store_q && u_vmu.rec_valid_q && (u_vmu.rec_vmt_idx_q == f_fwd_idx_q));
      c_armed_flush_behind_two :
      cover (f_armed_two_seen && f_finished == 4'((5'd1 << f_retired_count) - 5'd1));
    end
  end

  // Require agreement with real VMU handshakes through the new witnesses.
`ifdef VEC_UNIT_ADMIT_ABSTRACT_PROOF
  logic fv100_sync;
  logic [1:0] fv100_order;
  logic [3:0] fv100_a, fv100_b;
  wire fv100_req = o_lc_req_valid && i_lc_req_ready;
  wire fv100_match = vmu_accept == u_vmu.cmd_accept;
  always @(posedge i_clk) begin
    if (i_rst) begin
      fv100_sync  <= 1;
      fv100_order <= 0;
    end else begin
      fv100_sync <= fv100_sync && fv100_match;
      unique case (fv100_order)
        0:
        if (fv100_req) begin
          fv100_a <= o_lc_req_id;
          fv100_order <= 1;
        end
        1:
        if (i_lc_resp_valid && i_lc_resp_id == fv100_a) fv100_order <= 0;
        else if (fv100_req && o_lc_req_id != fv100_a && f_pending_ids[fv100_a]) begin
          fv100_b <= o_lc_req_id;
          fv100_order <= 2;
        end
        2:
        if (i_lc_resp_valid && i_lc_resp_id == fv100_a) fv100_order <= 0;
        else if (i_lc_resp_valid && i_lc_resp_id == fv100_b && f_pending_ids[fv100_a])
          fv100_order <= 3;
        3: if (i_lc_resp_valid && i_lc_resp_id == fv100_a) fv100_order <= 0;
      endcase
      if (fv100_sync && fv100_match) begin
        cover (vmu_accept && $past(
            !i_rst && vmem_desc_valid_q && !vmu_accept
        ) && vmem_head_q == $past(
            vmem_head_q
        ));
        cover (fv100_order == 3 && i_lc_resp_valid && i_lc_resp_id == fv100_a);
        cover (vmu_vmt_done_valid && f_owned[vmu_vmt_done_idx] && vmu_accept &&
               vmem_desc_vmt_idx_q != vmu_vmt_done_idx);
        cover (vmu_vmt_done_valid && f_owned[vmu_vmt_done_idx] && desc_launch_valid &&
               desc_launch_vmt_idx != vmu_vmt_done_idx);
      end
    end
  end
`endif
`endif

  // Independent whole-packet FIFO and retired-span scoreboard for the CPU.
`ifdef FV100
  localparam int FV100W = $bits(vmem_data_t) + $bits(vmem_ctrl_t);
  logic [FV100W-1:0] fv100_q0, fv100_q1;
  wire [FV100W-1:0] fv100_in = {desc_launch_data, desc_launch_ctrl};
  logic [1:0] fv100_depth;
  wire fv100_pop = u_vmu.cmd_accept;
  always @(posedge i_clk) begin
    if (i_rst || i_fatal_stop || o_vmu_fatal) fv100_depth <= 0;
    else begin
      assert (fv100_pop == vmu_accept);
      assert (vmem_desc_valid_q == (fv100_depth != 0));
      assert (vmem_tail_valid_q == (fv100_depth == 2));
      if (fv100_depth != 0) assert ({vmem_head_data, vmem_head_ctrl_q} == fv100_q0);
      if (fv100_depth == 2) assert ({vmem_tail_data, vmem_tail_ctrl_q} == fv100_q1);
      if (i_flush_all && vmem_desc_valid_q && vmem_desc_run_sector_q) begin
        assert (fv100_depth == 1 && !fv100_pop && !desc_launch_valid);
        fv100_depth <= 0;
      end else begin
        if (fv100_pop) assert (fv100_depth != 0);
        if (desc_launch_valid) assert (fv100_depth < 2 || fv100_pop);
        fv100_depth <= fv100_depth + 2'(desc_launch_valid) - 2'(fv100_pop);
        if (fv100_pop && fv100_depth == 2) fv100_q0 <= fv100_q1;
        if (desc_launch_valid) begin
          if (fv100_depth == 2'(fv100_pop)) fv100_q0 <= fv100_in;
          else fv100_q1 <= fv100_in;
        end
      end
    end
  end
  logic [riscv_pkg::VmtDepth-1:0] fv100_live;
  logic [TagW-1:0] fv100_tag;
  logic [VmtIdxW-1:0] fv100_idx;
  logic [2:0] fv100_step;
  logic fv100_hold, fv100_denied, fv100_granted;
  logic [TagW-1:0] fv100_gtag;
  logic [VmtIdxW-1:0] fv100_gidx;
  wire fv100_conflict = |(vmem_desc_mask_q &
       (arith_res_wr | (vmem_desc_is_store_q ? 32'd0 : arith_res_rd)));
  wire fv100_span = vmem_desc_valid_q && vmem_desc_free_vmt_q;
  // Live loads that are older than the queue head, and those that may write.
  // Without EARLY_LOAD both are vmu_load_mask.
  logic [31:0] fv100_older_loads, fv100_writing_loads;
  always_comb begin
    fv100_older_loads   = '0;
    fv100_writing_loads = '0;
    for (int c = 0; c < 2; c++) begin
      if (u_vmu.ctx_load_report_q[c]) begin
        if (!ctx_older[c][0]) fv100_older_loads = fv100_older_loads | vmu_ctx_mask[32*c+:32];
        if (!vmu_wb_hold[c]) fv100_writing_loads = fv100_writing_loads | vmu_ctx_mask[32*c+:32];
      end
    end
  end
  wire fv100_retire = desc_launch_valid && desc_launch_free_vmt;
  always @(posedge i_clk) begin
    if (i_rst || i_fatal_stop || o_vmu_fatal) begin
      fv100_live <= 0;
      fv100_step <= 0;
      fv100_hold <= 0;
      fv100_denied <= 0;
      fv100_granted <= 0;
    end else begin
      if (fv100_hold) assert (fv100_span && vmem_head_q == $past(vmem_head_q));
      fv100_hold <= fv100_span && !vmu_accept;
      assert (!vmem_tail_valid_q || vmem_desc_valid_q);
      assert (!(desc_launch_valid && vmem_tail_valid_q && !vmu_accept));
      assert (!(head_desc_reserved && vmem_tail_valid_q));
      if (vmu_accept) begin
        assert ((desc_early || !fv100_conflict) && !u_vmu.cmd_conflict);
        assert (vmem_desc_mask_q == u_vmu.cmd_decoded_mask);
        if (fv100_span) begin
          assert (!fv100_live[vmem_desc_vmt_idx_q]);
          fv100_live[vmem_desc_vmt_idx_q] <= 1;
        end
      end
      if (vmu_vmt_done_valid) begin
        assert (fv100_live[vmu_vmt_done_idx] && o_vmt_done_mask[vmu_vmt_done_idx]);
        fv100_live[vmu_vmt_done_idx] <= 0;
      end
      assert (!pop || !(|((e_rw_mask & fv100_older_loads) | (e_wr_mask & vmu_store_mask))));
      assert (!(|((arith_res_rd | arith_res_wr) & fv100_writing_loads)) &&
              !(|(arith_res_wr & vmu_store_mask)));
      if (zero_vmt_done_valid)
        assert (o_vmt_done_mask[zero_vmt_done_idx] && !fv100_live[zero_vmt_done_idx]);
      if (fv100_denied && !i_flush_all && i_head_safe)
        assert (head_desc_reserved && vhead_complete.valid && vhead_complete.tag == $past(
            vhead_complete.tag
        ));
      fv100_denied <= head_desc_reserved && vhead_complete.valid && !i_grant;
      if (i_flush_all) fv100_granted <= 0;
      else if (head_desc_reserved && vhead_cdb_done) begin
        assert (!fv100_granted);
        fv100_granted <= 1;
        fv100_gtag <= vhead_cdb_done_tag;
        fv100_gidx <= u_head_mmu.vmt_idx_q;
      end
      if (fv100_granted && i_commit_valid && i_commit_tag == fv100_gtag &&
          !i_commit_exception && !i_flush_all)
        assert (fv100_retire);
      if (fv100_retire) begin
        assert (fv100_granted && head_desc_reserved && i_commit_valid &&
                i_commit_tag == fv100_gtag && desc_launch_vmt_idx == fv100_gidx);
        fv100_granted <= 0;
      end
      if (i_flush_all || i_flush_en) fv100_step <= 0;
      else
        case (fv100_step)
          0:
          if (!i_sq_committed_empty && !i_rob_empty && is_vmem_q[i_head_tag]) begin
            fv100_tag  <= i_head_tag;
            fv100_idx  <= vmt_idx_by_tag_q[i_head_tag];
            fv100_step <= 1;
          end
          1:
          if (i_head_tag != fv100_tag || i_rob_empty) fv100_step <= 0;
          else if (head_desc_reserved && vhead_complete.valid && !i_grant &&
                    vhead_complete.tag == fv100_tag && i_sq_committed_empty)
            fv100_step <= 2;
          2: if (vhead_cdb_done && vhead_cdb_done_tag == fv100_tag) fv100_step <= 3;
          3:
          if (fv100_retire && desc_launch_vmt_idx == fv100_idx && i_commit_tag == fv100_tag)
            fv100_step <= 4;
          4:
          if (fv100_span && vmem_desc_vmt_idx_q == fv100_idx) begin
            if (vmu_accept) fv100_step <= 0;
            else if (fv100_conflict) fv100_step <= 5;
          end
          5: if (vmu_accept && vmem_desc_vmt_idx_q == fv100_idx) fv100_step <= 6;
          6: if (vmu_vmt_done_valid && vmu_vmt_done_idx == fv100_idx) fv100_step <= 0;
          default: fv100_step <= 0;
        endcase
      cover (fv100_denied && vhead_cdb_done);
      cover (fv100_step == 6 && vmu_vmt_done_valid && vmu_vmt_done_idx == fv100_idx);
    end
  end
`endif

endmodule
