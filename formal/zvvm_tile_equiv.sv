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

// Formal verification suite for the Zvvm 0.9.0 tile load/store datapath
// (Zvvmtls & Zvvmttls) in vec_head_mmu.sv with default switches:
//   1. zvvm_tile_decode_equiv: p_tile_never_ordinary across all 10 legacy
//      decode terms, VLEN 128/256/512, with and without STRIDE_SPAN.
//   2. zvvm_tile_walk_equiv: inductive comparison with the separate line
//      and element recurrences (not a closed-form multiply) at all 5 advance
//      sites, register-flat coordinate mapping, HM_TILE_RESTART freshness and
//      unpublished precondition, never-partial guarantee, linear-span bijection
//      (p_tile_span_equals_run), and vstart/trap/flush safety.
//   3. zvvm_tile_cover: reachability witnesses for reachable span-exit
//      redirects, all 5 advance sites, all 3 linear-span forms (load & store),
//      masked v0 store/load legality, split-page vmttl.v i=3 fault, LD=2^62
//      zero-test aliasing, and mid-tile interrupt + vstart restart.

// Purely combinational observer bound inside vec_head_mmu so internal enum
// comparisons and generate-block tile registers stay in vec_head_mmu scope.
module zvvm_tile_probe #(
    parameter  int unsigned LineW = 3,
    localparam int unsigned XLEN  = riscv_pkg::XLEN
) (
    input logic             st_idle,
    input logic             st_wait,
    input logic             st_decode,
    input logic             st_stride_rd,
    input logic             st_stride_cap,
    input logic             st_tile_step,
    input logic             st_tile_restart,
    input logic             st_tile_retry,
    input logic             st_partial_arm,
    input logic             st_span0,
    input logic             st_span1,
    input logic             st_span1_add,
    input logic             st_span2,
    input logic             st_p1_span0,
    input logic             st_walk_wait_p0,
    input logic             st_walk_wait_p1,
    input logic             st_commit_settle,
    input logic             st_wait_retire,
    input logic             st_prepared,
    input logic             st_fatal,
    input logic             st_pre_dec,
    input logic             st_live,
    input logic             st_stride_wait,
    input logic             st_fault_states,
    input logic             st_fault_pub,
    input logic             st_commit_states,
    input logic             st_tile_nonrun_only,
    input logic             st_tile_run_only,
    input logic             st_partial_or_idx,
    input logic             st_span_check_raw,
    input logic             st_run_seek_raw,
    input logic             st_run_addr_raw,
    input logic             st_run_post_addr_raw,
    input logic             st_run_wait,
    input logic             st_run_unc_wait,
    input logic             st_run_unc_wb,
    input logic             prepared_terminal_ok,
    input logic             prepared_is_partial,
    input logic             pre_publish_state,
    input logic [     11:0] redir_hit,
    input logic [      4:0] tile_e_q,
    input logic [LineW-1:0] tile_line_q,
    input logic [ XLEN-1:0] tile_line_addr_q,
    input logic [ XLEN-1:0] tile_elem_step_q,
    input logic [ XLEN-1:0] tile_line_step_q,
    input logic [      4:0] run_next_e_q,
    input logic [LineW-1:0] run_next_line_q,
    input logic [ XLEN-1:0] run_next_line_addr_q
);
endmodule

bind vec_head_mmu zvvm_tile_probe #(
    .LineW((VLEN == 512) ? 4 : 3)
) u_tile_probe (
    .st_idle(state_q == HM_IDLE),
    .st_wait(state_q == HM_WAIT),
    .st_decode(state_q == HM_DECODE),
    .st_stride_rd(state_q == HM_STRIDE_RD),
    .st_stride_cap(state_q == HM_STRIDE_CAP),
    .st_tile_step(state_q == HM_TILE_STEP),
    .st_tile_restart(state_q == HM_TILE_RESTART),
    .st_tile_retry(tile_span_ok && ((state_q == HM_PARTIAL_ARM) ||
                   (state_q == HM_FAULT_ARM) || (state_q == HM_RUN_SEEK))),
    .st_partial_arm(state_q == HM_PARTIAL_ARM),
    .st_span0(state_q == HM_SPAN0),
    .st_span1(state_q == HM_SPAN1),
    .st_span1_add(state_q == HM_SPAN1_ADD),
    .st_span2(state_q == HM_SPAN2),
    .st_p1_span0(state_q == HM_P1_SPAN0),
    .st_walk_wait_p0(state_q == HM_WALK_WAIT_P0),
    .st_walk_wait_p1(state_q == HM_WALK_WAIT_P1),
    .st_commit_settle(state_q == HM_COMMIT_SETTLE),
    .st_wait_retire(state_q == HM_WAIT_RETIRE),
    .st_prepared(state_q == HM_PREPARED),
    .st_fatal(state_q == HM_FATAL),
    .st_pre_dec((state_q == HM_IDLE) || (state_q == HM_WAIT) || (state_q == HM_DECODE)),
    .st_live(!((state_q == HM_IDLE) || (state_q == HM_WAIT) || (state_q == HM_DECODE)) &&
             (state_q != HM_FATAL)),
    .st_stride_wait((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP) ||
                    (state_q == HM_TILE_STEP)),
    .st_fault_states((state_q == HM_FAULT_ARM) || (state_q == HM_FAULT_SETTLE) ||
                     (state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP) ||
                     ((state_q == HM_PREPARED) && (prepared_resume_q == HM_FAULT_ARM))),
    .st_fault_pub((state_q == HM_CDB_FAULT) || (state_q == HM_WAIT_TRAP)),
    .st_commit_states((state_q == HM_COMMIT_ARM) || (state_q == HM_COMMIT_SETTLE) ||
                      (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE) ||
                      ((state_q == HM_PREPARED) && (prepared_resume_q == HM_COMMIT_ARM))),
    .st_tile_nonrun_only((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP) ||
                         (state_q == HM_TILE_STEP) || (state_q == HM_TILE_RESTART) ||
                         (state_q == HM_SPAN0) || (state_q == HM_SPAN1) ||
                         (state_q == HM_SPAN1_ADD) || (state_q == HM_SPAN2) ||
                         (state_q == HM_P1_SPAN0) || (state_q == HM_P1_SPAN1) ||
                         (state_q == HM_P1_SPAN1_ADD) || (state_q == HM_P1_SPAN1_TVAL) ||
                         (state_q == HM_COMMIT_ARM) || (state_q == HM_COMMIT_SETTLE) ||
                         ((state_q == HM_PREPARED) && (prepared_resume_q == HM_COMMIT_ARM))),
    .st_tile_run_only((state_q == HM_RUN_SEEK) ||
                      ((state_q == HM_PREPARED) && (prepared_resume_q == HM_RUN_SEEK)) ||
                      (state_q == HM_RUN_ADDR) || (state_q == HM_RUN_SPLIT) ||
                      (state_q == HM_RUN_ARM) || (state_q == HM_RUN_SETTLE) ||
                      (state_q == HM_RUN_LAUNCH) || (state_q == HM_RUN_WAIT) ||
                      (state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE) ||
                      (state_q == HM_RUN_UNC_WAIT) || (state_q == HM_RUN_UNC_WB)),
    .st_partial_or_idx((state_q == HM_PARTIAL_ARM) || (state_q == HM_PARTIAL_SETTLE) ||
                       (state_q == HM_PARTIAL_RUN) || (state_q == HM_RUN_TRIM) ||
                       (state_q == HM_RUN_TRIM_SETTLE) || (state_q == HM_RUN_IDX) ||
                       (state_q == HM_RUN_IDX_CAP) || (state_q == HM_RUN_IDX_ADD)),
    .st_span_check_raw((state_q == HM_SPAN1_ADD) || (state_q == HM_SPAN2) ||
                       (state_q == HM_P1_SPAN0) || (state_q == HM_P1_SPAN1) ||
                       (state_q == HM_P1_SPAN1_ADD) || (state_q == HM_P1_SPAN1_TVAL) ||
                       (state_q == HM_CHECK_P0) || (state_q == HM_WALK_REQ_P0) ||
                       (state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_EVAL_P0) ||
                       (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                       (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1) ||
                       (state_q == HM_COMMIT_ARM) || (state_q == HM_COMMIT_SETTLE) ||
                       (state_q == HM_CDB_OK) || (state_q == HM_WAIT_RETIRE) ||
                       ((state_q == HM_PREPARED) && (prepared_resume_q == HM_COMMIT_ARM))),
    .st_run_seek_raw((state_q == HM_RUN_SEEK) ||
                     ((state_q == HM_PREPARED) && (prepared_resume_q == HM_RUN_SEEK))),
    .st_run_addr_raw(state_q == HM_RUN_ADDR),
    .st_run_post_addr_raw((state_q == HM_RUN_SPLIT) ||
                          (state_q == HM_CHECK_P0) || (state_q == HM_WALK_REQ_P0) ||
                          (state_q == HM_WALK_WAIT_P0) || (state_q == HM_WALK_EVAL_P0) ||
                          (state_q == HM_CHECK_P1) || (state_q == HM_WALK_REQ_P1) ||
                          (state_q == HM_WALK_WAIT_P1) || (state_q == HM_WALK_EVAL_P1) ||
                          (state_q == HM_RUN_ARM) || (state_q == HM_RUN_SETTLE) ||
                          (state_q == HM_RUN_LAUNCH) || (state_q == HM_RUN_WAIT) ||
                          (state_q == HM_RUN_UNC_RD) || (state_q == HM_RUN_UNC_PRE) ||
                          (state_q == HM_RUN_UNC_WAIT) || (state_q == HM_RUN_UNC_WB)),
    .st_run_wait(state_q == HM_RUN_WAIT),
    .st_run_unc_wait(state_q == HM_RUN_UNC_WAIT),
    .st_run_unc_wb(state_q == HM_RUN_UNC_WB),
    .prepared_terminal_ok((prepared_resume_q == HM_COMMIT_ARM) ||
                          (prepared_resume_q == HM_PARTIAL_ARM) ||
                          (prepared_resume_q == HM_FAULT_ARM) ||
                          (prepared_resume_q == HM_RUN_SEEK)),
    .prepared_is_partial((state_q == HM_PREPARED) && (prepared_resume_q == HM_PARTIAL_ARM)),
    .pre_publish_state((state_q != HM_COMMIT_SETTLE) && (state_q != HM_CDB_OK) &&
                       (state_q != HM_WAIT_RETIRE) && (state_q != HM_FAULT_SETTLE) &&
                       (state_q != HM_CDB_FAULT) && (state_q != HM_WAIT_TRAP)),
    .redir_hit({
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_EVAL_P1) && !walk_reissue_q && !i_tlb_invalidate &&
          !((walk_class[1] == WK_UNCACHED) || (walk_class[1] == WK_UNCACHED_ALIAS)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_EVAL_P1) && !walk_reissue_q && !i_tlb_invalidate &&
          ((walk_class[1] == WK_UNCACHED) || (walk_class[1] == WK_UNCACHED_ALIAS)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_WAIT_P1) && walk_resp_match &&
          ((walk_eval_kind_d == WE_PAGE_FAULT) || (walk_eval_kind_d == WE_ACCESS_FAULT)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P1) && translate_q && !va_canonical[1],
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P1) && !translate_q && !bare_cached_ok[1] && !bare_uncached_ok[1],
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P1) && !translate_q && bare_uncached_ok[1],
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_EVAL_P0) && !walk_reissue_q && !i_tlb_invalidate &&
          !((walk_class[0] == WK_UNCACHED) || (walk_class[0] == WK_UNCACHED_ALIAS)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_EVAL_P0) && !walk_reissue_q && !i_tlb_invalidate &&
          ((walk_class[0] == WK_UNCACHED) || (walk_class[0] == WK_UNCACHED_ALIAS)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_WALK_WAIT_P0) && walk_resp_match &&
          ((walk_eval_kind_d == WE_PAGE_FAULT) || (walk_eval_kind_d == WE_ACCESS_FAULT)),
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P0) && translate_q && !va_canonical[0],
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P0) && !translate_q && !bare_cached_ok[0] && !bare_uncached_ok[0],
      tile_mode && tile_span_ok && !run_q && !fatal_q && !flush_q && !prepare_cancel &&
          (state_q == HM_CHECK_P0) && !translate_q && bare_uncached_ok[0]
    }),
    .tile_e_q(gen_zvvm_tile.tile_e_q),
    .tile_line_q(gen_zvvm_tile.tile_line_q),
    .tile_line_addr_q(gen_zvvm_tile.tile_line_addr_q),
    .tile_elem_step_q(gen_zvvm_tile.tile_elem_step_q),
    .tile_line_step_q(gen_zvvm_tile.tile_line_step_q),
    .run_next_e_q(gen_zvvm_tile.run_next_e_q),
    .run_next_line_q(gen_zvvm_tile.run_next_line_q),
    .run_next_line_addr_q(gen_zvvm_tile.run_next_line_addr_q)
);

// ---------------------------------------------------------------------------
// 1. Tile decode priority & legacy-term exclusion (depth-2 prove)
// ---------------------------------------------------------------------------
module zvvm_tile_decode_equiv #(
    parameter  int unsigned VLEN        = 256,
    parameter  bit          STRIDE_SPAN = 1'b0,
    localparam int unsigned XLEN        = riscv_pkg::XLEN,
    localparam int unsigned TagW        = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW     = $clog2(riscv_pkg::VmtDepth)
) (
    input logic                                              i_clk,
    input logic                                              i_rst,
    input logic                 [                  TagW-1:0] i_head_tag,
    input logic                                              i_rob_empty,
    input logic                                              i_head_safe,
    input logic                                              i_head_is_vmem,
    input logic                 [                      31:0] i_head_insn,
    input logic                 [               VmtIdxW-1:0] i_head_vmt_idx,
    input logic                                              i_flush_all,
    input logic                                              i_fatal_stop,
    input logic                                              i_commit_valid,
    input logic                 [                  TagW-1:0] i_commit_tag,
    input logic                                              i_commit_exception,
    input logic                                              i_vec_idle,
    input logic                                              i_prepare_enable,
    input logic                                              i_span_admit,
    input logic                                              i_older_vec_store_busy,
    input logic                                              i_vcfg_commit_valid,
    input logic                                              i_vl_trim_pending,
    input logic                                              i_flush_en,
    input logic                                              i_csr_wb_pending,
    input logic                                              i_sq_committed_empty,
    input logic                                              i_int_take_armed,
    input logic                 [                      15:0] i_vl,
    input logic                 [                       8:0] i_vtype,
    input logic                 [                      15:0] i_vstart,
    input logic                 [                  XLEN-1:0] i_rf_read_data,
    input logic                                              i_vrf_read_grant,
    input logic                 [                  VLEN-1:0] i_vrf_read_data,
    input logic                                              i_translate,
    input logic                                              i_eff_priv_u,
    input logic                                              i_sum,
    input logic                                              i_mxr,
    input riscv_pkg::pm_mode_t                               i_pm_mode,
    input logic                                              i_tlb_invalidate,
    input logic                                              i_walk_req_ready,
    input logic                                              i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t                              i_walk_resp,
    input logic                                              i_grant,
    input logic                                              i_vmu_done,
    input logic                                              i_vmu_fatal,
    input logic                                              i_vmu_run_error,
    input logic                                              i_vmu_run_error_upper,
    input logic                                              i_unc_port_ready,
    input logic                                              i_unc_resp_valid,
    input logic                 [riscv_pkg::MemDataBits-1:0] i_unc_resp_data,
    input logic                                              i_unc_resp_error
);
  import riscv_pkg::*;

  logic past_valid = 1'b0;
  always_ff @(posedge i_clk) past_valid <= 1'b1;

  vec_head_mmu #(
      .VLEN       (VLEN),
      .STRIDE_SPAN(STRIDE_SPAN)
  ) u_dut (
      .i_clk                    (i_clk),
      .i_rst                    (i_rst),
      .i_head_tag               (i_head_tag),
      .i_rob_empty              (i_rob_empty),
      .i_head_safe              (i_head_safe),
      .i_head_is_vmem           (i_head_is_vmem),
      .i_head_insn              (i_head_insn),
      .i_head_vmt_idx           (i_head_vmt_idx),
      .i_flush_all              (i_flush_all),
      .i_fatal_stop             (i_fatal_stop),
      .i_commit_valid           (i_commit_valid),
      .i_commit_tag             (i_commit_tag),
      .i_commit_exception       (i_commit_exception),
      .i_vec_idle               (i_vec_idle),
      .i_prepare_enable         (i_prepare_enable),
      .i_span_admit             (i_span_admit),
      .o_desc_reserved          (),
      .i_older_vec_store_busy   (i_older_vec_store_busy),
      .i_vcfg_commit_valid      (i_vcfg_commit_valid),
      .i_vl_trim_pending        (i_vl_trim_pending),
      .i_flush_en               (i_flush_en),
      .i_csr_wb_pending         (i_csr_wb_pending),
      .i_sq_committed_empty     (i_sq_committed_empty),
      .i_int_take_armed         (i_int_take_armed),
      .i_vl                     (i_vl),
      .i_vtype                  (i_vtype),
      .i_vstart                 (i_vstart),
      .o_rf_read_en             (),
      .o_rf_read_addr           (),
      .i_rf_read_data           (i_rf_read_data),
      .o_vrf_read_req           (),
      .i_vrf_read_grant         (i_vrf_read_grant),
      .o_vrf_read_en            (),
      .o_vrf_read_addr          (),
      .i_vrf_read_data          (i_vrf_read_data),
      .i_translate              (i_translate),
      .i_eff_priv_u             (i_eff_priv_u),
      .i_sum                    (i_sum),
      .i_mxr                    (i_mxr),
      .i_pm_mode                (i_pm_mode),
      .i_tlb_invalidate         (i_tlb_invalidate),
      .o_walk_req_valid         (),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (),
      .o_vmt_range_idx          (),
      .o_vmt_range_seg0         (),
      .o_vmt_range_seg1         (),
      .o_zero_vmt_done_valid    (),
      .o_zero_vmt_done_idx      (),
      .i_grant                  (i_grant),
      .o_vhead_complete         (),
      .o_cdb_done               (),
      .o_cdb_done_tag           (),
      .o_pmu_active             (),
      .o_pmu_wait               (),
      .o_pmu_run                (),
      .o_vmem_head_shield       (),
      .o_vmem_head_fault        (),
      .o_vmem_fault_vstart_valid(),
      .o_vmem_fault_vstart      (),
      .o_retire_vload           (),
      .o_retire_vstore          (),
      .o_vmem_vs_dirty          (),
      .o_vl_trim_valid          (),
      .o_vl_trim                (),
      .o_desc_valid             (),
      .o_desc_ppn0              (),
      .o_desc_ppn1              (),
      .o_desc_page_offset       (),
      .o_desc_first_elem        (),
      .o_desc_last_elem         (),
      .o_desc_eew_log2          (),
      .o_desc_run_element       (),
      .o_desc_run_sector        (),
      .o_desc_stride2           (),
      .o_desc_active_mask       (),
      .o_desc_is_store          (),
      .o_desc_vd_vs3            (),
      .o_desc_vmt_idx           (),
      .o_desc_free_vmt_on_done  (),
      .o_desc_seg0              (),
      .o_desc_seg1              (),
      .i_vmu_done               (i_vmu_done),
      .i_vmu_fatal              (i_vmu_fatal),
      .i_vmu_run_error          (i_vmu_run_error),
      .i_vmu_run_error_upper    (i_vmu_run_error_upper),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (),
      .o_unc_req_valid          (),
      .o_unc_req_write          (),
      .o_unc_req_addr           (),
      .o_unc_req_size           (),
      .o_unc_req_pbmt           (),
      .o_unc_req_wdata          (),
      .o_unc_req_wstrb          (),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (),
      .o_vrf_write_addr         (),
      .o_vrf_write_data         (),
      .o_vrf_write_be           ()
  );

  // Architectural csr_file invariant: vl <= VLMAX (0 when vill or illegal vtype).
  function automatic logic [15:0] arch_vlmax(input logic [8:0] vt);
    logic [2:0] vsew, vlmul;
    int unsigned epr;
    vsew  = vt[5:3];
    vlmul = vt[2:0];
    if (vt[8] || vsew[2] || (vlmul == 3'b100)) begin
      arch_vlmax = 16'd0;
    end else begin
      epr = (VLEN / 8) >> vsew[1:0];
      unique case (vlmul)
        3'b000:  arch_vlmax = 16'(epr);
        3'b001:  arch_vlmax = 16'(epr << 1);
        3'b010:  arch_vlmax = 16'(epr << 2);
        3'b011:  arch_vlmax = 16'(epr << 3);
        3'b111:  arch_vlmax = 16'(epr >> 1);
        3'b110:  arch_vlmax = 16'(epr >> 2);
        default: arch_vlmax = 16'(epr >> 3);
      endcase
    end
  endfunction

  always_comb begin
    if (!past_valid) assume (i_rst);
    assume (i_vl <= arch_vlmax(i_vtype));
    assert (zvvm_datapaths(1'b1, VLEN) == 3'b111);

    if (vector_tile_ok(u_dut.head_insn_q, 1'b1)) begin
      p_head_tile_flag : assert (u_dut.head_is_tile);
      p_head_no_prepare_unit : assert (!u_dut.prepare_unit);
      p_head_no_prepare_stride : assert (!u_dut.prepare_stride);
      p_head_no_cached : assert (!u_dut.cached_head);
    end

    // Instruction and tile decision are unreset and captured together.
    // Check them throughout the wait and decode states that consume them.
    if (past_valid && u_dut.u_tile_probe.st_prepared) begin
      p_prepare_resume : assert (u_dut.u_tile_probe.prepared_terminal_ok);
    end
    if (past_valid && (u_dut.u_tile_probe.st_wait || u_dut.u_tile_probe.st_decode)) begin
      p_tile_captured : assert (u_dut.dec_tile == vector_tile_ok(u_dut.insn_q, 1'b1));
    end
    if (past_valid && (u_dut.u_tile_probe.st_wait || u_dut.u_tile_probe.st_decode) &&
        vector_tile_ok(
            u_dut.insn_q, 1'b1
        )) begin
      p_tile_never_ordinary :
      assert (u_dut.dec_tile && !u_dut.dec_strided && !u_dut.dec_indexed &&
              !u_dut.dec_is_whole && !u_dut.dec_is_mask && !u_dut.dec_ff &&
              !u_dut.dec_seg && !u_dut.dec_unit_seg && !u_dut.dec_ordinary_span &&
              !u_dut.capture_span && !u_dut.use_cached_decode);
      p_tile_eew_sew : assert (u_dut.dec_eew_log2 == u_dut.dec_vsew[1:0]);
      p_tile_needs_mask : assert (u_dut.dec_needs_mask == !u_dut.dec_vm);
      p_tile_legality_match :
      assert (u_dut.dec_illegal == vector_tile_illegal(
          u_dut.vtype_q, u_dut.insn_q, VLEN, u_dut.vl_q
      ));
    end

    if (u_dut.tile_mode) begin
      p_tile_no_stride_take : assert (!u_dut.stride_span_take);
      p_tile_no_sector : assert (!u_dut.sector_stride2 && !u_dut.sector_candidate);
      if (!u_dut.run_q) p_tile_span_no_stride2 : assert (!u_dut.o_desc_stride2);
    end

    cover (!i_rst && vector_tile_ok(u_dut.insn_q, 1'b1) && (u_dut.insn_q[24:20] == 5'd0));
    cover (!i_rst && vector_tile_ok(u_dut.insn_q, 1'b1) && (u_dut.insn_q[24:20] == 5'd8));
    cover (!i_rst && vector_tile_ok(u_dut.insn_q, 1'b1) && (u_dut.insn_q[24:20] == 5'd11));
    cover (!i_rst && vector_tile_ok(u_dut.insn_q, 1'b1) && (u_dut.insn_q[24:20] == 5'd16));
    cover (!i_rst && vector_tile_ok(
        u_dut.insn_q, 1'b1
    ) && (u_dut.insn_q[26] == 1'b1) && (u_dut.insn_q[31:29] != 3'd0));
  end
endmodule

// ---------------------------------------------------------------------------
// 2. Inductive proof of TileWalk, HM_TILE_RESTART, never-partial,
//    linear-span bijection, and vstart/trap/flush safety
// ---------------------------------------------------------------------------
module zvvm_tile_walk_equiv #(
    parameter  int unsigned VLEN        = 256,
    parameter  bit          STRIDE_SPAN = 1'b1,
    localparam int unsigned XLEN        = riscv_pkg::XLEN,
    localparam int unsigned VlenBytes   = VLEN / 8,
    localparam int unsigned Log2VlenB   = $clog2(VlenBytes),
    localparam int unsigned LineW       = (VLEN == 512) ? 4 : 3,
    localparam int unsigned IndexW      = (VLEN == 512) ? 9 : 8,
    localparam int unsigned ElemIdxW    = $clog2(VLEN),
    localparam int unsigned TagW        = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW     = $clog2(riscv_pkg::VmtDepth)
) (
    input logic                                              i_clk,
    input logic                                              i_rst,
    input logic                 [                  TagW-1:0] i_head_tag,
    input logic                                              i_rob_empty,
    input logic                                              i_head_safe,
    input logic                                              i_head_is_vmem,
    input logic                 [                      31:0] i_head_insn,
    input logic                 [               VmtIdxW-1:0] i_head_vmt_idx,
    input logic                                              i_flush_all,
    input logic                                              i_fatal_stop,
    input logic                                              i_commit_valid,
    input logic                 [                  TagW-1:0] i_commit_tag,
    input logic                                              i_commit_exception,
    input logic                                              i_vec_idle,
    input logic                                              i_prepare_enable,
    input logic                                              i_span_admit,
    input logic                                              i_older_vec_store_busy,
    input logic                                              i_vcfg_commit_valid,
    input logic                                              i_vl_trim_pending,
    input logic                                              i_flush_en,
    input logic                                              i_csr_wb_pending,
    input logic                                              i_sq_committed_empty,
    input logic                                              i_int_take_armed,
    input logic                 [                      15:0] i_vl,
    input logic                 [                       8:0] i_vtype,
    input logic                 [                      15:0] i_vstart,
    input logic                 [                  XLEN-1:0] i_rf_read_data,
    input logic                                              i_vrf_read_grant,
    input logic                 [                  VLEN-1:0] i_vrf_read_data,
    input logic                                              i_translate,
    input logic                                              i_eff_priv_u,
    input logic                                              i_sum,
    input logic                                              i_mxr,
    input riscv_pkg::pm_mode_t                               i_pm_mode,
    input logic                                              i_tlb_invalidate,
    input logic                                              i_walk_req_ready,
    input logic                                              i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t                              i_walk_resp,
    input logic                                              i_grant,
    input logic                                              i_vmu_done,
    input logic                                              i_vmu_fatal,
    input logic                                              i_vmu_run_error,
    input logic                                              i_vmu_run_error_upper,
    input logic                                              i_unc_port_ready,
    input logic                                              i_unc_resp_valid,
    input logic                 [riscv_pkg::MemDataBits-1:0] i_unc_resp_data,
    input logic                                              i_unc_resp_error
);
  import riscv_pkg::*;

  logic past_valid = 1'b0;
  logic initial_state;
  initial_state u_init (.o_initial(initial_state));
  always_ff @(posedge i_clk) past_valid <= 1'b1;

  // anyconst-free-input-ok: only the combinational span check reads f_watch_i
  (* anyconst *) logic [IndexW-1:0] f_watch_i;

  vec_head_mmu #(
      .VLEN       (VLEN),
      .STRIDE_SPAN(STRIDE_SPAN)
  ) u_dut (
      .i_clk                    (i_clk),
      .i_rst                    (i_rst),
      .i_head_tag               (i_head_tag),
      .i_rob_empty              (i_rob_empty),
      .i_head_safe              (i_head_safe),
      .i_head_is_vmem           (i_head_is_vmem),
      .i_head_insn              (i_head_insn),
      .i_head_vmt_idx           (i_head_vmt_idx),
      .i_flush_all              (i_flush_all),
      .i_fatal_stop             (i_fatal_stop),
      .i_commit_valid           (i_commit_valid),
      .i_commit_tag             (i_commit_tag),
      .i_commit_exception       (i_commit_exception),
      .i_vec_idle               (i_vec_idle),
      .i_prepare_enable         (i_prepare_enable),
      .i_span_admit             (i_span_admit),
      .o_desc_reserved          (),
      .i_older_vec_store_busy   (i_older_vec_store_busy),
      .i_vcfg_commit_valid      (i_vcfg_commit_valid),
      .i_vl_trim_pending        (i_vl_trim_pending),
      .i_flush_en               (i_flush_en),
      .i_csr_wb_pending         (i_csr_wb_pending),
      .i_sq_committed_empty     (i_sq_committed_empty),
      .i_int_take_armed         (i_int_take_armed),
      .i_vl                     (i_vl),
      .i_vtype                  (i_vtype),
      .i_vstart                 (i_vstart),
      .o_rf_read_en             (),
      .o_rf_read_addr           (),
      .i_rf_read_data           (i_rf_read_data),
      .o_vrf_read_req           (),
      .i_vrf_read_grant         (i_vrf_read_grant),
      .o_vrf_read_en            (),
      .o_vrf_read_addr          (),
      .i_vrf_read_data          (i_vrf_read_data),
      .i_translate              (i_translate),
      .i_eff_priv_u             (i_eff_priv_u),
      .i_sum                    (i_sum),
      .i_mxr                    (i_mxr),
      .i_pm_mode                (i_pm_mode),
      .i_tlb_invalidate         (i_tlb_invalidate),
      .o_walk_req_valid         (),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (),
      .o_vmt_range_idx          (),
      .o_vmt_range_seg0         (),
      .o_vmt_range_seg1         (),
      .o_zero_vmt_done_valid    (),
      .o_zero_vmt_done_idx      (),
      .i_grant                  (i_grant),
      .o_vhead_complete         (),
      .o_cdb_done               (),
      .o_cdb_done_tag           (),
      .o_pmu_active             (),
      .o_pmu_wait               (),
      .o_pmu_run                (),
      .o_vmem_head_shield       (),
      .o_vmem_head_fault        (),
      .o_vmem_fault_vstart_valid(),
      .o_vmem_fault_vstart      (),
      .o_retire_vload           (),
      .o_retire_vstore          (),
      .o_vmem_vs_dirty          (),
      .o_vl_trim_valid          (),
      .o_vl_trim                (),
      .o_desc_valid             (),
      .o_desc_ppn0              (),
      .o_desc_ppn1              (),
      .o_desc_page_offset       (),
      .o_desc_first_elem        (),
      .o_desc_last_elem         (),
      .o_desc_eew_log2          (),
      .o_desc_run_element       (),
      .o_desc_run_sector        (),
      .o_desc_stride2           (),
      .o_desc_active_mask       (),
      .o_desc_is_store          (),
      .o_desc_vd_vs3            (),
      .o_desc_vmt_idx           (),
      .o_desc_free_vmt_on_done  (),
      .o_desc_seg0              (),
      .o_desc_seg1              (),
      .i_vmu_done               (i_vmu_done),
      .i_vmu_fatal              (i_vmu_fatal),
      .i_vmu_run_error          (i_vmu_run_error),
      .i_vmu_run_error_upper    (i_vmu_run_error_upper),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (),
      .o_unc_req_valid          (),
      .o_unc_req_write          (),
      .o_unc_req_addr           (),
      .o_unc_req_size           (),
      .o_unc_req_pbmt           (),
      .o_unc_req_wdata          (),
      .o_unc_req_wstrb          (),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (),
      .o_vrf_write_addr         (),
      .o_vrf_write_data         (),
      .o_vrf_write_be           ()
  );

  function automatic logic [15:0] arch_vlmax(input logic [8:0] vt);
    logic [2:0] vsew, vlmul;
    int unsigned epr;
    vsew  = vt[5:3];
    vlmul = vt[2:0];
    if (vt[8] || vsew[2] || (vlmul == 3'b100)) begin
      arch_vlmax = 16'd0;
    end else begin
      epr = (VLEN / 8) >> vsew[1:0];
      unique case (vlmul)
        3'b000:  arch_vlmax = 16'(epr);
        3'b001:  arch_vlmax = 16'(epr << 1);
        3'b010:  arch_vlmax = 16'(epr << 2);
        3'b011:  arch_vlmax = 16'(epr << 3);
        3'b111:  arch_vlmax = 16'(epr >> 1);
        3'b110:  arch_vlmax = 16'(epr >> 2);
        default: arch_vlmax = 16'(epr >> 3);
      endcase
    end
  endfunction

  logic st_legal_tile, st_stepped, st_span_check;
  logic st_run_seek, st_run_addr, st_run_post_addr, st_run_active;

  assign st_legal_tile = u_dut.tile_mode && u_dut.u_tile_probe.st_live &&
      !(u_dut.u_tile_probe.st_fault_states && !u_dut.run_q && !u_dut.u_tile_probe.st_tile_retry);
  assign st_stepped = st_legal_tile && !u_dut.u_tile_probe.st_stride_wait;
  assign st_span_check = st_stepped && !u_dut.run_q && u_dut.u_tile_probe.st_span_check_raw;
  // The first seek after an uncached span only redirects to restart.
  assign st_run_seek = st_stepped && u_dut.run_q && !u_dut.u_tile_probe.st_tile_retry &&
      u_dut.u_tile_probe.st_run_seek_raw;
  assign st_run_addr = st_stepped && u_dut.run_q && u_dut.u_tile_probe.st_run_addr_raw;
  assign st_run_post_addr = st_stepped && u_dut.run_q && u_dut.u_tile_probe.st_run_post_addr_raw;
  assign st_run_active = st_run_seek || st_run_addr || st_run_post_addr;

  // Independent algebraic TileWalk reference computed from registered tile config.
  logic [1:0] ref_lam_log2;
  logic [2:0] ref_m_log2;
  logic [2:0] ref_lam, ref_ls_log2;
  logic [5:0] ref_linesize, ref_nat_ld;
  logic [4:0] ref_m;
  logic [IndexW:0] ref_epr, ref_vlmax;
  logic [63:0] ref_eff_ld, ref_ld_bytes, ref_eew_bytes, ref_elem_step, ref_line_step;
  logic [4:0] cur_e;
  logic [LineW-1:0] cur_line;
  logic [63:0] cur_line_addr_ref, cur_addr_ref;
  logic [IndexW-1:0] cur_reg_elem_ref;
  logic [4:0] cur_e_hi, cur_e_lo;
  logic [15:0] cur_elem_ref;

  assign ref_lam_log2 = (u_dut.eew_log2_q == 2'd0) ? 2'd2 :
                        (u_dut.eew_log2_q == 2'd1) ? 2'd1 : 2'd0;
  assign ref_lam = 3'd1 << ref_lam_log2;
  assign ref_ls_log2 = {1'b0, ref_lam_log2} + {1'b0, u_dut.emul_regs_log2_q};
  assign ref_linesize = 6'd1 << ref_ls_log2;
  // Divide the number of elements in a register by the number of
  // elements per subline. For e8 and e16 this gives the same row
  // count as e32. A 64-bit element occupies a full row on its own.
  assign ref_m_log2 = 3'(Log2VlenB) - {1'b0, u_dut.eew_log2_q} - {1'b0, ref_lam_log2};
  assign ref_m = 5'd1 << ref_m_log2;
  assign ref_epr = (IndexW + 1)'(VlenBytes >> u_dut.eew_log2_q);
  assign ref_vlmax = ref_epr << u_dut.emul_regs_log2_q;
  assign ref_nat_ld = u_dut.tile_trans ? {1'b0, ref_m} : ref_linesize;
  assign ref_eff_ld = (u_dut.stride_q == 64'd0) ? {58'd0, ref_nat_ld} : u_dut.stride_q;
  assign ref_eew_bytes = 64'd1 << u_dut.eew_log2_q;
  assign ref_ld_bytes = ref_eff_ld << u_dut.eew_log2_q;
  assign ref_elem_step = u_dut.tile_trans ? ref_ld_bytes : ref_eew_bytes;
  assign ref_line_step = u_dut.tile_trans ? ref_eew_bytes : ref_ld_bytes;

  // Independent TileWalk specification recurrence (mirrors verif/models/zvvm_ref.py:TileWalk)
  // using separate line and element adders driven directly from ref_line_step / ref_elem_step,
  // proving vec_head_mmu's walk hardware and precomputed run_next_*_q match across
  // HM_TILE_RESTART and all 5 advance sites.
  logic [4:0] spec_e_q;
  logic [LineW-1:0] spec_line_q;
  logic [63:0] spec_line_addr_q, spec_addr_q;
  logic spec_eol;
  logic [4:0] spec_next_e;
  logic [LineW-1:0] spec_next_line;
  logic [63:0] spec_next_line_addr, spec_next_addr;
  logic spec_adv_seek, spec_adv_vmu, spec_adv_unc_st, spec_adv_unc_ld, spec_adv;

  assign spec_eol = ({1'b0, spec_e_q} == (ref_linesize - 6'd1));
  assign spec_next_e = spec_eol ? 5'd0 : (spec_e_q + 5'd1);
  assign spec_next_line = spec_eol ? (spec_line_q + 1'b1) : spec_line_q;
  assign spec_next_line_addr = spec_eol ? (spec_line_addr_q + ref_line_step) : spec_line_addr_q;
  assign spec_next_addr = spec_eol ? (spec_line_addr_q + ref_line_step) :
                                     (spec_addr_q + ref_elem_step);

  assign spec_adv_seek = st_run_seek && !u_dut.prepare_hold && !u_dut.midrun_mismatch_hold &&
                         !u_dut.active_mask_q[u_dut.run_elem_q[ElemIdxW-1:0]];
  assign spec_adv_vmu = st_run_post_addr && u_dut.u_tile_probe.st_run_wait && i_vmu_done &&
                        !i_vmu_run_error && (u_dut.field_q == u_dut.nf_q) &&
                        (u_dut.run_last_q != u_dut.last_active_elem_q);
  assign spec_adv_unc_st = st_run_post_addr && u_dut.u_tile_probe.st_run_unc_wait &&
                           !u_dut.unc_req_q && i_unc_resp_valid && !i_unc_resp_error &&
                           u_dut.is_store_q && (u_dut.field_q == u_dut.nf_q) &&
                           (u_dut.run_elem_q != u_dut.last_active_elem_q);
  assign spec_adv_unc_ld = st_run_post_addr && u_dut.u_tile_probe.st_run_unc_wb &&
                           (u_dut.field_q == u_dut.nf_q) &&
                           (u_dut.run_elem_q != u_dut.last_active_elem_q);
  assign spec_adv = spec_adv_seek || spec_adv_vmu || spec_adv_unc_st || spec_adv_unc_ld;

  always_ff @(posedge i_clk) begin
    if (!i_rst && !u_dut.fatal_q && !u_dut.flush_q && !u_dut.prepare_cancel) begin
      if (u_dut.u_tile_probe.st_tile_restart) begin
        spec_e_q         <= 5'd0;
        spec_line_q      <= '0;
        spec_line_addr_q <= u_dut.rs1_q;
        spec_addr_q      <= u_dut.rs1_q;
      end else if (spec_adv) begin
        spec_e_q         <= spec_next_e;
        spec_line_q      <= spec_next_line;
        spec_line_addr_q <= spec_next_line_addr;
        spec_addr_q      <= spec_next_addr;
      end
    end
  end

  assign cur_e = u_dut.u_tile_probe.tile_e_q;
  assign cur_line = u_dut.u_tile_probe.tile_line_q;
  assign cur_elem_ref = {11'd0, cur_e} + (16'(cur_line) << ref_ls_log2);
  assign cur_line_addr_ref = spec_line_addr_q;
  assign cur_addr_ref = spec_addr_q;
  assign cur_e_hi = cur_e >> ref_lam_log2;
  assign cur_e_lo = cur_e & (5'(ref_lam) - 5'd1);
  assign cur_reg_elem_ref = (IndexW'(cur_e_hi) << ({1'b0, ref_lam_log2} + ref_m_log2)) |
                            (IndexW'(cur_line) << ref_lam_log2) | IndexW'(cur_e_lo);

  // Next element (i + 1) independent reference for post-HM_RUN_ADDR verification.
  logic [4:0] nxt_e_ref;
  logic [LineW-1:0] nxt_line_ref;
  logic [63:0] nxt_line_addr_ref, nxt_addr_ref;
  assign nxt_e_ref = spec_next_e;
  assign nxt_line_ref = spec_next_line;
  assign nxt_line_addr_ref = spec_next_line_addr;
  assign nxt_addr_ref = spec_next_addr;

  // Exact small-factor unsigned products modulo 2^64 for linear-span bijection.
  function automatic logic [63:0] mul5_u64(input logic [4:0] k, input logic [63:0] x);
    mul5_u64 = (k[0] ? x : 64'd0) +
               (k[1] ? (x << 1) : 64'd0) +
               (k[2] ? (x << 2) : 64'd0) +
               (k[3] ? (x << 3) : 64'd0) +
               (k[4] ? (x << 4) : 64'd0);
  endfunction

  function automatic logic [63:0] mul4_u64(input logic [3:0] k, input logic [63:0] x);
    mul4_u64 = (k[0] ? x : 64'd0) +
               (k[1] ? (x << 1) : 64'd0) +
               (k[2] ? (x << 2) : 64'd0) +
               (k[3] ? (x << 3) : 64'd0);
  endfunction

  // Linear-span universal bijection check for symbolic element f_watch_i.
  logic [IndexW-1:0] w_line, w_e, w_e_hi, w_e_lo, w_reg_elem;
  logic [63:0] w_mem_off;
  logic [IndexW:0] span_bytes_ref;
  logic [12:0] span_page_end_ref;
  logic span_wraps_ref, shape_linear_ref;

  assign w_line = f_watch_i >> ref_ls_log2;
  assign w_e = f_watch_i & (IndexW'(ref_linesize) - 1'b1);
  assign w_e_hi = w_e >> ref_lam_log2;
  assign w_e_lo = w_e & (IndexW'(ref_lam) - 1'b1);
  assign w_reg_elem = (w_e_hi << ({1'b0, ref_lam_log2} + ref_m_log2)) |
                      (w_line << ref_lam_log2) | w_e_lo;
  assign w_mem_off = (u_dut.tile_trans ? (mul5_u64(
      w_e[4:0], ref_eff_ld
  ) + 64'(w_line)) : (mul4_u64(
      w_line[3:0], ref_eff_ld
  ) + 64'(w_e))) << u_dut.eew_log2_q;

  assign span_bytes_ref = u_dut.vl_q[IndexW:0] << u_dut.eew_log2_q;
  assign span_page_end_ref = {1'b0, u_dut.rs1_q[11:0]} + 13'(span_bytes_ref);
  assign span_wraps_ref = (&u_dut.rs1_q[47:12]) && span_page_end_ref[12];
  assign shape_linear_ref = u_dut.tile_trans
      ? ((ref_lam_log2 == 2'd0) &&
         ((u_dut.emul_regs_log2_q == 2'd0) ||
          ((ref_eff_ld == 64'(ref_m)) && (u_dut.vl_q == 16'(ref_vlmax)))))
      : ((u_dut.emul_regs_log2_q == 2'd0) && (ref_eff_ld == {61'd0, ref_lam}));

  logic active_mask_bounded;
  always_comb begin
    active_mask_bounded = 1'b1;
    for (int k = 0; k < VLEN; k++) begin
      if (u_dut.active_mask_q[k] && ((16'(k) < u_dut.vstart_q) || (16'(k) >= u_dut.vl_q))) begin
        active_mask_bounded = 1'b0;
      end
    end
  end

  logic last_active_is_max;
  always_comb begin
    last_active_is_max = (u_dut.last_active_elem_q < 16'(VLEN)) &&
                         u_dut.active_mask_q[u_dut.last_active_elem_q[ElemIdxW-1:0]];
    for (int k = 0; k < VLEN; k++) begin
      if (u_dut.active_mask_q[k] && (16'(k) > u_dut.last_active_elem_q)) begin
        last_active_is_max = 1'b0;
      end
    end
  end

  logic active_mask_unmasked_full;
  always_comb begin
    active_mask_unmasked_full = 1'b1;
    for (int k = 0; k < VLEN; k++) begin
      if (u_dut.active_mask_q[k] != (16'(k) < u_dut.vl_q)) active_mask_unmasked_full = 1'b0;
    end
  end

  logic
      inv_pre, inv_walk, inv_vl, inv_tile_mode, inv_legal, inv_stepped, inv_span, inv_run, inv_flt;
  logic inv_ok;
  always_comb begin
    inv_pre       = 1'b1;
    inv_walk      = 1'b1;
    inv_vl        = 1'b1;
    inv_tile_mode = !u_dut.tile_span_ok || u_dut.tile_mode;
    inv_legal     = 1'b1;
    inv_stepped   = 1'b1;
    inv_span      = 1'b1;
    inv_run       = 1'b1;
    inv_flt       = 1'b1;

    if (!u_dut.u_tile_probe.st_p1_span0 && !u_dut.u_tile_probe.st_idle) begin
      inv_pre &= !u_dut.span_p1_q;
    end
    if (!u_dut.u_tile_probe.st_fault_pub) begin
      inv_pre &= !u_dut.fault_pending_q;
    end
    if (u_dut.u_tile_probe.st_fatal) begin
      inv_pre &= !u_dut.tile_mode && !u_dut.tile_span_ok;
    end
    if (u_dut.u_tile_probe.st_wait || u_dut.u_tile_probe.st_decode) begin
      inv_pre &= (u_dut.dec_tile == vector_tile_ok(u_dut.insn_q, 1'b1)) && !u_dut.tile_mode &&
          !u_dut.tile_span_ok && !u_dut.shield_q && !u_dut.fault_pending_q &&
          !u_dut.run_started_q && !u_dut.unc_bus_hold_q && !u_dut.unc_req_q && !u_dut.span_p1_q &&
          (!vector_tile_ok(u_dut.insn_q, 1'b1) || !u_dut.cached_decode_q);
    end
    if (u_dut.u_tile_probe.st_prepared) begin
      inv_pre &= u_dut.u_tile_probe.prepared_terminal_ok;
    end

    if (!u_dut.u_tile_probe.st_idle && !u_dut.u_tile_probe.st_walk_wait_p0 &&
        !u_dut.u_tile_probe.st_walk_wait_p1 && !u_dut.u_tile_probe.st_fatal) begin
      inv_walk &= !u_dut.walk_owner_pending_q;
    end
    if (u_dut.walk_reissue_q) begin
      inv_walk &= !u_dut.walk_owner_pending_q;
    end

    if (!u_dut.u_tile_probe.st_idle && !u_dut.u_tile_probe.st_wait &&
        !u_dut.u_tile_probe.st_fatal) begin
      inv_vl &= (u_dut.vl_q <= arch_vlmax(u_dut.vtype_q));
    end

    if (u_dut.u_tile_probe.st_tile_step || u_dut.u_tile_probe.st_tile_restart) begin
      inv_tile_mode &= u_dut.tile_mode && (!u_dut.run_q ||
          (u_dut.u_tile_probe.st_tile_restart && u_dut.tile_span_ok));
    end
    if (u_dut.u_tile_probe.st_tile_retry ||
        (u_dut.u_tile_probe.st_tile_restart && u_dut.tile_span_ok)) begin
      inv_tile_mode &= u_dut.tile_mode && !u_dut.run_started_q && !u_dut.shield_q &&
          !u_dut.fault_pending_q && !u_dut.unc_req_q && !u_dut.unc_bus_hold_q;
    end
    if (u_dut.tile_mode) begin
      inv_tile_mode &= !u_dut.u_tile_probe.st_partial_or_idx ||
          (u_dut.u_tile_probe.st_partial_arm && u_dut.u_tile_probe.st_tile_retry);
      inv_tile_mode &= !u_dut.u_tile_probe.prepared_is_partial;
      inv_tile_mode &= !u_dut.checked_span_q && !u_dut.idx_q && !u_dut.ff_q &&
                       (u_dut.nf_q == 3'd0) && !u_dut.trim_q && !u_dut.stride_span;
      if (u_dut.u_tile_probe.st_tile_nonrun_only) begin
        inv_tile_mode &= !u_dut.run_q || (u_dut.u_tile_probe.st_tile_restart && u_dut.tile_span_ok);
      end
      if (u_dut.u_tile_probe.st_tile_run_only) begin
        inv_tile_mode &= u_dut.run_q;
      end
      if (!u_dut.run_q) begin
        inv_tile_mode &= !u_dut.run_started_q && !u_dut.unc_bus_hold_q && !u_dut.unc_req_q;
      end
      if (u_dut.u_tile_probe.pre_publish_state && !u_dut.run_q) begin
        inv_tile_mode &= !u_dut.shield_q && !u_dut.fault_pending_q;
      end
    end

    if (st_legal_tile) begin
      inv_legal &= vector_tile_ok(
          u_dut.insn_q, 1'b1
      ) && !vector_tile_illegal(
          u_dut.vtype_q, u_dut.insn_q, VLEN, u_dut.vl_q
      );
      inv_legal &= (u_dut.eew_log2_q == u_dut.vtype_q[4:3]) &&
                   (u_dut.emul_regs_log2_q == u_dut.vtype_q[1:0]) &&
                   (u_dut.tile_trans == u_dut.insn_q[26]) &&
                   (u_dut.vm_q == u_dut.insn_q[25]) &&
                   (u_dut.is_store_q == u_dut.insn_q[5]) &&
                   (u_dut.vd_vs3_q == u_dut.insn_q[11:7]) &&
                   (u_dut.seg_last_q == (ref_eew_bytes - 64'd1)) &&
                   active_mask_bounded &&
                   (!u_dut.vm_q || (u_dut.vstart_q != 16'd0) || active_mask_unmasked_full);
    end

    if (st_stepped) begin
      inv_stepped &= (u_dut.u_tile_probe.tile_elem_step_q == ref_elem_step) &&
                     (u_dut.u_tile_probe.tile_line_step_q == ref_line_step);
      if (u_dut.tile_span_ok) begin
        inv_stepped &= u_dut.vm_q && (u_dut.vstart_q == 16'd0) && (u_dut.vl_q != 16'd0) &&
                       !span_wraps_ref && shape_linear_ref &&
                       (!u_dut.run_q || u_dut.u_tile_probe.st_tile_retry ||
                        u_dut.u_tile_probe.st_tile_restart);
      end
      if (!u_dut.u_tile_probe.st_span0 && !u_dut.u_tile_probe.st_span1 &&
          !(u_dut.u_tile_probe.st_commit_states && u_dut.zero_active_q)) begin
        inv_stepped &= !u_dut.zero_active_q && last_active_is_max &&
                       (u_dut.last_active_elem_q < u_dut.vl_q);
      end
      if (u_dut.u_tile_probe.st_span1) begin
        inv_stepped &= (u_dut.red_lo_any == (|u_dut.active_mask_q));
        if (u_dut.red_lo_any) begin
          inv_stepped &= (16'(u_dut.red_lo_elem) < 16'(VLEN)) &&
                         u_dut.active_mask_q[u_dut.red_lo_elem[ElemIdxW-1:0]] &&
                         (16'(u_dut.red_hi_elem) < 16'(VLEN)) &&
                         u_dut.active_mask_q[u_dut.red_hi_elem[ElemIdxW-1:0]];
          for (int k = 0; k < VLEN; k++) begin
            if (u_dut.active_mask_q[k] && (16'(k) > 16'(u_dut.red_hi_elem))) inv_stepped = 1'b0;
            if (u_dut.active_mask_q[k] && (16'(k) < 16'(u_dut.red_lo_elem))) inv_stepped = 1'b0;
          end
        end
      end
    end

    if (st_span_check && !u_dut.zero_active_q) begin
      inv_span &= u_dut.tile_span_ok && (u_dut.first_p0_elem_q == 16'd0) &&
                  (u_dut.last_active_elem_q == (u_dut.vl_q - 16'd1));
      if (!u_dut.u_tile_probe.st_span1_add) begin
        inv_span &= (u_dut.va_first_q == pm_tval(u_dut.rs1_q, u_dut.pm_mode_q, u_dut.translate_q))
            && (u_dut.va_last_end_q == pm_tval(u_dut.rs1_q + 64'(span_bytes_ref - 1'b1),
                                               u_dut.pm_mode_q, u_dut.translate_q));
      end
      if (!u_dut.u_tile_probe.st_span1_add && !u_dut.u_tile_probe.st_span2) begin
        inv_span &= (u_dut.has_p1_q ==
                     (u_dut.va_first_q[XLEN-1:12] != u_dut.va_last_end_q[XLEN-1:12]));
      end
      if (u_dut.u_tile_probe.st_commit_settle) begin
        inv_span &= (u_dut.seg0_q == u_dut.full_seg0_d) && (u_dut.seg1_q == u_dut.full_seg1_d);
      end
    end

    if (st_run_active) begin
      inv_run &= !u_dut.run_sector_q && !u_dut.run_stride2_q && !u_dut.sector_candidate_q &&
                 (u_dut.run_elem_q <= u_dut.last_active_elem_q) &&
                 (u_dut.run_elem_q == cur_elem_ref) &&
                 ({1'b0, cur_e} < ref_linesize) && ({1'b0, cur_line} < ref_m) &&
                 (cur_e == spec_e_q) && (cur_line == spec_line_q) &&
                 (u_dut.u_tile_probe.tile_line_addr_q == cur_line_addr_ref) &&
                 (u_dut.run_addr_q == cur_addr_ref);
      if (st_run_addr || st_run_post_addr) begin
        inv_run &= u_dut.active_mask_q[u_dut.run_elem_q[ElemIdxW-1:0]];
      end
      if (st_run_post_addr) begin
        inv_run &= !u_dut.has_p0_only_elems_q &&
                   (u_dut.run_last_q == u_dut.run_elem_q) &&
                   (u_dut.first_p0_elem_q == u_dut.run_elem_q) &&
                   (u_dut.first_p1_elem_q == u_dut.run_elem_q) &&
                   (u_dut.field_q == 3'd0) &&
                   (u_dut.field_vd_q == u_dut.vd_vs3_q) &&
                   (u_dut.tile_desc_elem == cur_reg_elem_ref) &&
                   (u_dut.u_tile_probe.run_next_e_q == nxt_e_ref) &&
                   (u_dut.u_tile_probe.run_next_line_q == nxt_line_ref) &&
                   (u_dut.u_tile_probe.run_next_line_addr_q == nxt_line_addr_ref) &&
                   (u_dut.run_next_addr_q == nxt_addr_ref);
      end
    end

    if (u_dut.tile_mode && u_dut.run_q && u_dut.u_tile_probe.st_fault_states) begin
      inv_flt &= u_dut.fault_vstart_en_q && (u_dut.fault_vstart_q == u_dut.run_elem_q) &&
                 (u_dut.run_elem_q <= u_dut.last_active_elem_q) &&
                 u_dut.active_mask_q[u_dut.run_elem_q[ElemIdxW-1:0]];
    end

    inv_ok = inv_pre && inv_walk && inv_vl && inv_tile_mode &&
             inv_legal && inv_stepped && inv_span && inv_run && inv_flt;
  end

  logic prev_retry_q, prev_restart_q, prev_cancel_or_flush_q, prev_tile_cancel_src_q;
  logic [XLEN-1:0] prev_rs1_q, prev_elem_step_q, prev_line_step_q;
  logic [TagW-1:0] prev_tag_q;
  logic [31:0] prev_insn_q;
  logic [15:0] prev_vl_q, prev_vstart_q, prev_last_active_q;
  logic [8:0] prev_vtype_q;
  logic [VLEN-1:0] prev_active_mask_q;
  logic prev_tile_trans_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      prev_retry_q           <= 1'b0;
      prev_restart_q         <= 1'b0;
      prev_cancel_or_flush_q <= 1'b0;
      prev_tile_cancel_src_q <= 1'b0;
    end else begin
      prev_retry_q <= u_dut.u_tile_probe.st_tile_retry && !u_dut.fatal_q &&
                      !u_dut.flush_q && !u_dut.prepare_cancel;
      prev_restart_q <= u_dut.u_tile_probe.st_tile_restart && !u_dut.fatal_q &&
                        !u_dut.flush_q && !u_dut.prepare_cancel;
      prev_cancel_or_flush_q <= !u_dut.fatal_q && (u_dut.flush_q || u_dut.prepare_cancel);
      prev_tile_cancel_src_q <= u_dut.tile_mode &&
          (u_dut.u_tile_probe.st_tile_retry || u_dut.u_tile_probe.st_tile_step ||
           u_dut.u_tile_probe.st_tile_restart ||
           u_dut.u_tile_probe.st_prepared || u_dut.run_q);
      prev_rs1_q <= u_dut.rs1_q;
      prev_elem_step_q <= u_dut.u_tile_probe.tile_elem_step_q;
      prev_line_step_q <= u_dut.u_tile_probe.tile_line_step_q;
      prev_tag_q <= u_dut.tag_q;
      prev_insn_q <= u_dut.insn_q;
      prev_vl_q <= u_dut.vl_q;
      prev_vstart_q <= u_dut.vstart_q;
      prev_vtype_q <= u_dut.vtype_q;
      prev_active_mask_q <= u_dut.active_mask_q;
      prev_last_active_q <= u_dut.last_active_elem_q;
      prev_tile_trans_q <= u_dut.tile_trans;
    end
  end

  always_comb begin
    if (!past_valid) assume (i_rst);
    assume (i_vl <= arch_vlmax(i_vtype));

    if (initial_state) begin
      assume (inv_ok);
    end else begin
      p_inv_pre : assert (inv_pre);
      p_inv_walk : assert (inv_walk);
      p_inv_vl : assert (inv_vl);
      p_inv_tile_mode : assert (inv_tile_mode);
      p_inv_legal : assert (inv_legal);
      p_inv_stepped : assert (inv_stepped);
      p_inv_span : assert (inv_span);
      p_inv_run : assert (inv_run);
      p_inv_flt : assert (inv_flt);

      // A tile may visit PARTIAL_ARM for one cycle. It cannot raise
      // the shield, enter settle or launch the partial descriptor.
      p_tile_never_partial :
      assert (!(u_dut.tile_mode && u_dut.u_tile_probe.st_partial_or_idx) ||
              (u_dut.u_tile_probe.st_partial_arm && u_dut.u_tile_probe.st_tile_retry));
      if (prev_retry_q && !i_rst) begin
        p_tile_retry_redirect : assert (u_dut.u_tile_probe.st_tile_restart);
      end
      if (u_dut.u_tile_probe.st_tile_retry || u_dut.u_tile_probe.st_tile_restart) begin
        p_tile_unpublished :
        assert (!u_dut.o_vmt_range_valid && !u_dut.o_desc_valid && !u_dut.o_cdb_done &&
                !u_dut.o_unc_req_valid && !u_dut.o_vrf_write_en && !u_dut.shield_q &&
                !u_dut.run_started_q && !u_dut.walk_owner_pending_q &&
                !u_dut.zero_active_q && (|u_dut.active_mask_q));
      end

      if (prev_restart_q && !i_rst) begin
        p_tile_restart_fresh :
        assert (u_dut.u_tile_probe.st_run_seek_raw && u_dut.run_q && !u_dut.run_started_q &&
                (u_dut.run_elem_q == 16'd0) && (u_dut.run_addr_q == prev_rs1_q) &&
                (u_dut.u_tile_probe.tile_e_q == 5'd0) &&
                (u_dut.u_tile_probe.tile_line_q == '0) &&
                (u_dut.u_tile_probe.tile_line_addr_q == prev_rs1_q) &&
                !u_dut.tile_span_ok && !u_dut.fault_vstart_en_q && !u_dut.fault_pending_q &&
                !u_dut.sector_candidate_q && !u_dut.run_sector_q && !u_dut.run_stride2_q &&
                !u_dut.trim_q && !u_dut.idx_q && !u_dut.idx_vrf_cap_q && !u_dut.ff_q &&
                (u_dut.nf_q == 3'd0) && !u_dut.has_p1_q && !u_dut.has_p0_only_elems_q &&
                !u_dut.unc_bus_hold_q && !u_dut.walk_reissue_q && !u_dut.xlate_stale_q &&
                !u_dut.span_p1_q && !u_dut.unc_req_q && !u_dut.stride_span &&
                (u_dut.reuse_valid == 4'b0000) && (u_dut.reuse_hit == 2'b00) &&
                u_dut.tile_mode && (u_dut.tile_trans == prev_tile_trans_q) &&
                (u_dut.rs1_q == prev_rs1_q) &&
                (u_dut.u_tile_probe.tile_elem_step_q == prev_elem_step_q) &&
                (u_dut.u_tile_probe.tile_line_step_q == prev_line_step_q) &&
                (u_dut.tag_q == prev_tag_q) && (u_dut.insn_q == prev_insn_q) &&
                (u_dut.vl_q == prev_vl_q) && (u_dut.vstart_q == prev_vstart_q) &&
                (u_dut.vtype_q == prev_vtype_q) && (u_dut.active_mask_q == prev_active_mask_q) &&
                (u_dut.last_active_elem_q == prev_last_active_q));
      end

      if (st_run_post_addr) begin
        p_tile_walk_vrf_coord :
        assert ((u_dut.elem_vrf_reg == (u_dut.vd_vs3_q + cur_e_hi)) &&
                (u_dut.elem_vrf_byte ==
                 Log2VlenB'(((8'(cur_line) << ref_lam_log2) | 8'(cur_e_lo)) << u_dut.eew_log2_q)));
        p_tile_walk_desc_fields :
        assert ((u_dut.o_desc_first_elem == 16'(cur_reg_elem_ref)) &&
                (u_dut.o_desc_last_elem == 16'(cur_reg_elem_ref)) &&
                (u_dut.o_desc_active_mask == {VLEN{1'b1}}) &&
                !u_dut.o_desc_free_vmt_on_done && !u_dut.o_desc_stride2);
      end

      if (u_dut.tile_mode && !u_dut.run_q && !u_dut.zero_active_q &&
          u_dut.u_tile_probe.st_commit_settle) begin
        p_tile_span_meta :
        assert (u_dut.tile_span_ok && !u_dut.o_desc_stride2 &&
                (u_dut.o_desc_first_elem == 16'd0) &&
                (u_dut.o_desc_last_elem == (u_dut.vl_q - 16'd1)));
        if (16'(f_watch_i) < u_dut.vl_q) begin
          p_tile_span_equals_run :
          assert ((w_mem_off == (64'(w_reg_elem) << u_dut.eew_log2_q)) &&
                  ((w_mem_off + ref_eew_bytes) <= 64'(span_bytes_ref)));
        end
      end

      if (u_dut.tile_mode && u_dut.run_q) begin
        if (u_dut.o_desc_valid || u_dut.o_unc_req_valid || u_dut.o_vrf_write_en) begin
          p_tile_only_active_access :
          assert ((u_dut.run_elem_q >= u_dut.vstart_q) && (u_dut.run_elem_q < u_dut.vl_q) &&
                  u_dut.active_mask_q[u_dut.run_elem_q[ElemIdxW-1:0]]);
        end
        if (u_dut.o_vmem_fault_vstart_valid) begin
          p_tile_vstart_sequential : assert (u_dut.o_vmem_fault_vstart == u_dut.run_elem_q);
        end
      end
      if (prev_cancel_or_flush_q && prev_tile_cancel_src_q && !i_rst) begin
        p_tile_flush_cancel_clean :
        assert (u_dut.u_tile_probe.st_idle && !u_dut.tile_mode && !u_dut.tile_span_ok &&
                !u_dut.shield_q && !u_dut.run_started_q);
      end
    end

    cover (!initial_state && st_run_post_addr);
  end
endmodule

// ---------------------------------------------------------------------------
// 3. Mandatory reachability witnesses
// ---------------------------------------------------------------------------
// verilog_lint: waive module-filename
module zvvm_tile_cover #(
    parameter  int unsigned VLEN        = 256,
    parameter  bit          STRIDE_SPAN = 1'b1,
    parameter  int unsigned MODE        = 0,
    localparam int unsigned XLEN        = riscv_pkg::XLEN,
    localparam int unsigned TagW        = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW     = $clog2(riscv_pkg::VmtDepth)
) (
    input logic                                              i_clk,
    input logic                                              i_rst,
    input logic                 [                      31:0] i_head_insn,
    input logic                                              i_flush_all,
    input logic                                              i_commit_valid,
    input logic                                              i_vec_idle,
    input logic                                              i_prepare_enable,
    input logic                                              i_span_admit,
    input logic                                              i_sq_committed_empty,
    input logic                                              i_int_take_armed,
    input logic                 [                      15:0] i_vl,
    input logic                 [                       8:0] i_vtype,
    input logic                 [                      15:0] i_vstart,
    input logic                 [                  XLEN-1:0] i_rs1,
    input logic                 [                  XLEN-1:0] i_rs2,
    input logic                 [                  VLEN-1:0] i_v0_mask,
    input logic                                              i_translate,
    input logic                                              i_walk_req_ready,
    input logic                                              i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t                              i_walk_resp,
    input logic                                              i_grant,
    input logic                                              i_vmu_done,
    input logic                                              i_vmu_run_error,
    input logic                                              i_unc_port_ready,
    input logic                                              i_unc_resp_valid,
    input logic                 [riscv_pkg::MemDataBits-1:0] i_unc_resp_data,
    input logic                                              i_unc_resp_error
);
  import riscv_pkg::*;

  logic past_valid = 1'b0;
  always_ff @(posedge i_clk) past_valid <= 1'b1;

  logic [4:0] rf_addr;
  logic [XLEN-1:0] rf_rdata;
  logic walk_req_valid;
  logic [Sv39VpnBits-1:0] walk_vpn;
  logic desc_valid, unc_req_valid, vrf_write_en, cdb_done;
  logic vmem_fault_vstart_valid;
  logic [15:0] vmem_fault_vstart;
  fu_complete_t vhead_complete;

  assign rf_rdata = (rf_addr == 5'd10) ? i_rs1 : (rf_addr == 5'd11) ? i_rs2 : 64'd0;

  logic walk_pend_q;
  logic [Sv39VpnBits-1:0] walk_pend_vpn_q;
  logic vmu_busy_q, unc_busy_q, cdb_sent_q, retired_q, irq_flushed_q;
  logic [15:0] saved_vstart_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      walk_pend_q     <= 1'b0;
      walk_pend_vpn_q <= '0;
      vmu_busy_q      <= 1'b0;
      unc_busy_q      <= 1'b0;
      cdb_sent_q      <= 1'b0;
      retired_q       <= 1'b0;
      irq_flushed_q   <= 1'b0;
      saved_vstart_q  <= 16'd0;
    end else begin
      if (walk_req_valid && i_walk_req_ready) begin
        walk_pend_q     <= 1'b1;
        walk_pend_vpn_q <= walk_vpn;
      end else if (i_walk_resp_valid) begin
        walk_pend_q <= 1'b0;
      end
      if (i_flush_all) begin
        vmu_busy_q <= 1'b0;
        unc_busy_q <= 1'b0;
        cdb_sent_q <= 1'b0;
        if (vmem_fault_vstart_valid && (vmem_fault_vstart != 16'd0)) begin
          irq_flushed_q  <= 1'b1;
          saved_vstart_q <= vmem_fault_vstart;
        end
      end else begin
        if (desc_valid) vmu_busy_q <= 1'b1;
        else if (i_vmu_done) vmu_busy_q <= 1'b0;
        if (unc_req_valid) unc_busy_q <= 1'b1;
        else if (i_unc_resp_valid) unc_busy_q <= 1'b0;
        if (cdb_done) cdb_sent_q <= 1'b1;
        if (i_commit_valid) retired_q <= 1'b1;
      end
    end
  end

  vec_head_mmu #(
      .VLEN       (VLEN),
      .STRIDE_SPAN(STRIDE_SPAN)
  ) u_dut (
      .i_clk                    (i_clk),
      .i_rst                    (i_rst),
      .i_head_tag               (TagW'(3)),
      .i_rob_empty              (1'b0),
      .i_head_safe              (1'b1),
      .i_head_is_vmem           (!cdb_sent_q),
      .i_head_insn              (i_head_insn),
      .i_head_vmt_idx           (VmtIdxW'(1)),
      .i_flush_all              (i_flush_all),
      .i_fatal_stop             (1'b0),
      .i_commit_valid           (i_commit_valid),
      .i_commit_tag             (TagW'(3)),
      .i_commit_exception       (1'b0),
      .i_vec_idle               (i_vec_idle),
      .i_prepare_enable         (i_prepare_enable),
      .i_span_admit             (i_span_admit),
      .o_desc_reserved          (),
      .i_older_vec_store_busy   (1'b0),
      .i_vcfg_commit_valid      (1'b0),
      .i_vl_trim_pending        (1'b0),
      .i_flush_en               (1'b0),
      .i_csr_wb_pending         (1'b0),
      .i_sq_committed_empty     (i_sq_committed_empty),
      .i_int_take_armed         (i_int_take_armed),
      .i_vl                     (i_vl),
      .i_vtype                  (i_vtype),
      .i_vstart                 (i_vstart),
      .o_rf_read_en             (),
      .o_rf_read_addr           (rf_addr),
      .i_rf_read_data           (rf_rdata),
      .o_vrf_read_req           (),
      .i_vrf_read_grant         (1'b1),
      .o_vrf_read_en            (),
      .o_vrf_read_addr          (),
      .i_vrf_read_data          (i_v0_mask),
      .i_translate              (i_translate),
      .i_eff_priv_u             (1'b0),
      .i_sum                    (1'b0),
      .i_mxr                    (1'b0),
      .i_pm_mode                (EnvcfgPmmOff),
      .i_tlb_invalidate         (1'b0),
      .o_walk_req_valid         (walk_req_valid),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (walk_vpn),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (),
      .o_vmt_range_idx          (),
      .o_vmt_range_seg0         (),
      .o_vmt_range_seg1         (),
      .o_zero_vmt_done_valid    (),
      .o_zero_vmt_done_idx      (),
      .i_grant                  (i_grant),
      .o_vhead_complete         (vhead_complete),
      .o_cdb_done               (cdb_done),
      .o_cdb_done_tag           (),
      .o_pmu_active             (),
      .o_pmu_wait               (),
      .o_pmu_run                (),
      .o_vmem_head_shield       (),
      .o_vmem_head_fault        (),
      .o_vmem_fault_vstart_valid(vmem_fault_vstart_valid),
      .o_vmem_fault_vstart      (vmem_fault_vstart),
      .o_retire_vload           (),
      .o_retire_vstore          (),
      .o_vmem_vs_dirty          (),
      .o_vl_trim_valid          (),
      .o_vl_trim                (),
      .o_desc_valid             (desc_valid),
      .o_desc_ppn0              (),
      .o_desc_ppn1              (),
      .o_desc_page_offset       (),
      .o_desc_first_elem        (),
      .o_desc_last_elem         (),
      .o_desc_eew_log2          (),
      .o_desc_run_element       (),
      .o_desc_run_sector        (),
      .o_desc_stride2           (),
      .o_desc_active_mask       (),
      .o_desc_is_store          (),
      .o_desc_vd_vs3            (),
      .o_desc_vmt_idx           (),
      .o_desc_free_vmt_on_done  (),
      .o_desc_seg0              (),
      .o_desc_seg1              (),
      .i_vmu_done               (i_vmu_done),
      .i_vmu_fatal              (1'b0),
      .i_vmu_run_error          (i_vmu_run_error),
      .i_vmu_run_error_upper    (1'b0),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (),
      .o_unc_req_valid          (unc_req_valid),
      .o_unc_req_write          (),
      .o_unc_req_addr           (),
      .o_unc_req_size           (),
      .o_unc_req_pbmt           (),
      .o_unc_req_wdata          (),
      .o_unc_req_wstrb          (),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (vrf_write_en),
      .o_vrf_write_addr         (),
      .o_vrf_write_data         (),
      .o_vrf_write_be           ()
  );

  logic [31:0] hold_insn_q;
  logic [15:0] hold_vl_q;
  logic [ 8:0] hold_vtype_q;
  logic [XLEN-1:0] hold_rs1_q, hold_rs2_q;
  logic [VLEN-1:0] hold_v0_mask_q;
  logic hold_translate_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      hold_insn_q      <= i_head_insn;
      hold_vl_q        <= i_vl;
      hold_vtype_q     <= i_vtype;
      hold_rs1_q       <= i_rs1;
      hold_rs2_q       <= i_rs2;
      hold_v0_mask_q   <= i_v0_mask;
      hold_translate_q <= i_translate;
    end
  end

  always_comb begin
    assume (i_rst == !past_valid);
    assume (vector_tile_ok(i_head_insn, 1'b1));
    assume (i_head_insn[19:15] == 5'd10);
    assume (i_head_insn[24:20] == 5'd11);
    // Both walks and redirects must start at a reachable vector length.
    assume (i_vl <= ((16'(VLEN / 8) >> i_vtype[4:3]) << i_vtype[1:0]));
    // Keep ready/grant/idle and 1-cycle deterministic responses fixed so cover
    // search explores tile geometry/memory outcomes rather than stall schedules.
    assume (i_vec_idle && i_prepare_enable && i_span_admit && i_sq_committed_empty);
    assume (i_walk_req_ready && i_grant && i_unc_port_ready);
    assume (i_walk_resp_valid == walk_pend_q);
    assume (!walk_pend_q || (i_walk_resp.vpn == walk_pend_vpn_q));
    assume (i_vmu_done == vmu_busy_q);
    assume (!i_vmu_run_error);
    assume (i_unc_resp_valid == unc_busy_q);
    assume (i_unc_resp_data == '0);
    assume (!i_unc_resp_error);
    assume (i_commit_valid == (u_dut.u_tile_probe.st_wait_retire && !retired_q));
    assume (i_v0_mask[VLEN-1:4] == '0);
    if (past_valid) begin
      assume (i_head_insn == hold_insn_q);
      assume (i_vl == hold_vl_q);
      assume (i_vtype == hold_vtype_q);
      assume (i_rs1 == hold_rs1_q);
      assume (i_rs2 == hold_rs2_q);
      assume (i_v0_mask == hold_v0_mask_q);
      assume (i_translate == hold_translate_q);
    end
    if (MODE == 0) begin
      assume ((i_walk_resp.level == 2'd0) && i_walk_resp.perm_d && !i_walk_resp.perm_u &&
              !i_walk_resp.perm_x && !i_walk_resp.perm_g &&
              (i_walk_resp.ppn[PtePpnBits-1:22] == '0));
      assume (i_rs1[63:39] == 25'd0);
      assume ((i_rs2[63:8] == 56'd0) || (i_rs2 == 64'h4000_0000_0000_0000));
      assume ((i_vtype[8:5] == 4'd0) && !i_vtype[2]);
      assume (i_head_insn[11:7] == 5'd0);
      assume (i_vstart == 16'd0);
      assume (!i_flush_all && !i_int_take_armed);
    end else begin
      assume (!i_translate);
      assume (i_walk_resp == '0);
      assume ((i_vtype[8:5] == 4'd0) && !i_vtype[2]);
      assume ((i_vtype[4:0] == 5'b10_000) || (i_vtype[4:0] == 5'b10_010));
      assume ((i_vl == 16'd2) || (i_vl == 16'd32));
      assume (i_head_insn[31:29] == 3'd0);
      assume (i_head_insn[11:7] == 5'd8);
      assume ((i_rs1 == XLEN'(DdrBase)) || (i_rs1 == 64'h0000_0000_0002_9000) ||
              (i_rs1 == (XLEN'(DdrLimit) - 64'd96)));
      assume ((i_rs2 == 64'd0) || (i_rs2 == 64'd5) || (i_rs2 == 64'd8));
      assume (!i_int_take_armed);
      assume (!i_flush_all ||
              (!irq_flushed_q && u_dut.u_tile_probe.st_run_seek_raw &&
               vmem_fault_vstart_valid && !u_dut.shield_q && (vmem_fault_vstart == 16'd1) &&
               (i_head_insn == 32'h12b5_7407) && (i_vtype == 9'h010) &&
               (i_vl == 16'd2) && (i_rs1 == XLEN'(DdrBase)) && (i_rs2 == 64'd5)));
      assume (i_vstart == (irq_flushed_q ? saved_vstart_q : 16'd0));
    end
    assert (zvvm_datapaths(1'b1, VLEN) == 3'b111);
  end

  logic [11:0] span_exit_q, prev_redir_q;
  logic p1_restart_q;
  logic [2:0] prefix_done_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      span_exit_q   <= 12'd0;
      prev_redir_q  <= 12'd0;
      p1_restart_q  <= 1'b0;
      prefix_done_q <= '0;
    end else begin
      span_exit_q  <= u_dut.u_tile_probe.redir_hit;
      prev_redir_q <= u_dut.u_tile_probe.st_tile_retry ? span_exit_q : 12'd0;
      if (u_dut.u_tile_probe.st_tile_restart) begin
        p1_restart_q  <= prev_redir_q[7];
        prefix_done_q <= '0;
      end else if (u_dut.u_tile_probe.st_run_wait && i_vmu_done &&
                   !i_vmu_run_error && (u_dut.run_elem_q < 16'd3)) begin
        prefix_done_q[u_dut.run_elem_q[1:0]] <= 1'b1;
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (past_valid && !i_rst) begin
      if (MODE == 0) begin
        // Eleven redirects on the default map. Exit 6 needs an uncached
        // window adjacent to cached DDR. Here that address faults (exit 7).
        c_redir_0_p0_bare_unc : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[0]);
        c_redir_1_p0_bare_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[1]);
        c_redir_2_p0_sv39_nc : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[2]);
        c_redir_3_p0_walk_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[3]);
        c_redir_4_p0_eval_unc : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[4]);
        c_redir_5_p0_eval_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[5]);
        c_redir_7_p1_bare_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[7]);
        c_redir_8_p1_sv39_nc : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[8]);
        c_redir_9_p1_walk_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[9]);
        c_redir_10_p1_eval_unc : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[10]);
        c_redir_11_p1_eval_flt : cover (u_dut.u_tile_probe.st_tile_restart && prev_redir_q[11]);

        // Linear span commits for all 3 eligible forms, loads and stores.
        c_span_vmtl_m1_ld :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && !u_dut.tile_trans &&
               !u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd0));
        c_span_vmtl_m1_st :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && !u_dut.tile_trans &&
               u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd0));
        c_span_vmttl_m1_ld :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && u_dut.tile_trans &&
               !u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd0));
        c_span_vmttl_m1_st :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && u_dut.tile_trans &&
               u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd0) &&
               (u_dut.stride_q == 64'd5));
        c_span_vmttl_mgt1_ld :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && u_dut.tile_trans &&
               !u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd3));
        c_span_vmttl_mgt1_st :
        cover (desc_valid && u_dut.tile_mode && !u_dut.run_q && u_dut.tile_trans &&
               u_dut.is_store_q && (u_dut.emul_regs_log2_q == 2'd3));

        // Masked v0 store legal vs masked v0 load trap.
        c_masked_v0_store_ok :
        cover (u_dut.tile_mode && (u_dut.insn_q == 32'h10b5_7027) && desc_valid);
        c_masked_v0_load_trap :
        cover (u_dut.tile_mode && (u_dut.insn_q == 32'h10b5_7007) &&
               vhead_complete.valid && vhead_complete.exception &&
               (vhead_complete.exc_cause == ExcCauseWidth'(ExcIllegalInstr)));

        // LD = 2^62 at SEW = 32: zero-test BEFORE shift -> tile_ld_bytes == 0.
        c_ld_2p62_vmtl :
        cover (u_dut.u_tile_probe.st_span0 && u_dut.tile_mode && !u_dut.tile_trans &&
               (u_dut.eew_log2_q == 2'd2) && (u_dut.stride_q == 64'h4000_0000_0000_0000) &&
               (u_dut.u_tile_probe.tile_elem_step_q == 64'd4) &&
               (u_dut.u_tile_probe.tile_line_step_q == 64'd0) && !u_dut.tile_span_ok);
        c_ld_2p62_vmttl_m1 :
        cover (u_dut.u_tile_probe.st_span0 && u_dut.tile_mode && u_dut.tile_trans &&
               (u_dut.eew_log2_q == 2'd2) && (u_dut.emul_regs_log2_q == 2'd0) &&
               (u_dut.stride_q == 64'h4000_0000_0000_0000) && u_dut.tile_span_ok);
        c_ld_2p62_vmttl_mgt1 :
        cover (u_dut.u_tile_probe.st_span0 && u_dut.tile_mode && u_dut.tile_trans &&
               (u_dut.eew_log2_q == 2'd2) && (u_dut.emul_regs_log2_q != 2'd0) &&
               (u_dut.stride_q == 64'h4000_0000_0000_0000) &&
               (u_dut.u_tile_probe.tile_elem_step_q == 64'd0) &&
               (u_dut.u_tile_probe.tile_line_step_q == 64'd4) && !u_dut.tile_span_ok);
      end else begin
        // All 5 advance sites in element runs.
        c_adv_1_seek_skip :
        cover (u_dut.tile_mode && u_dut.u_tile_probe.st_run_seek_raw && !u_dut.prepare_hold &&
               !u_dut.active_mask_q[u_dut.run_elem_q[$clog2(
            VLEN
        )-1:0]]);
        c_adv_2_run_addr : cover (u_dut.tile_mode && u_dut.u_tile_probe.st_run_addr_raw);
        c_adv_3_run_wait :
        cover (u_dut.tile_mode && u_dut.u_tile_probe.st_run_wait && i_vmu_done &&
               !i_vmu_run_error && (u_dut.run_last_q != u_dut.last_active_elem_q));
        c_adv_4_unc_wait_st :
        cover (u_dut.tile_mode && u_dut.u_tile_probe.st_run_unc_wait &&
               !u_dut.unc_req_q && i_unc_resp_valid && !i_unc_resp_error &&
               u_dut.is_store_q && (u_dut.run_elem_q != u_dut.last_active_elem_q));
        c_adv_5_unc_wb_ld :
        cover (u_dut.tile_mode && u_dut.u_tile_probe.st_run_unc_wb &&
               (u_dut.run_elem_q != u_dut.last_active_elem_q));

        // Split-page vmttl.v e32/m4/VL32/LD8 faulting at i = 3 after HM_TILE_RESTART.
        c_split_vmttl_i3_fault :
        cover ((i_head_insn == 32'h16b5_7407) && (i_vtype == 9'h012) &&
               (i_vl == 16'd32) && (i_rs1 == (XLEN'(DdrLimit) - 64'd96)) && (i_rs2 == 64'd8) &&
               u_dut.tile_mode && u_dut.tile_trans && p1_restart_q &&
               u_dut.vm_q && !u_dut.is_store_q && (&prefix_done_q) &&
               (vhead_complete.exc_cause == ExcCauseWidth'(ExcLoadAccessFault)) &&
               (vhead_complete.value == XLEN'(DdrLimit)) &&
               (u_dut.eew_log2_q == 2'd2) && (u_dut.emul_regs_log2_q == 2'd2) &&
               (u_dut.vl_q == 16'd32) && (u_dut.stride_q == 64'd8) &&
               vhead_complete.valid && vhead_complete.exception &&
               vmem_fault_vstart_valid && (vmem_fault_vstart == 16'd3));

        // Mid-tile interrupt -> vstart save -> restart at vstart != 0 -> completion.
        c_midtile_irq_resume_done :
        cover ((i_head_insn == 32'h12b5_7407) && (i_vtype == 9'h010) &&
               (i_vl == 16'd2) && (i_rs1 == XLEN'(DdrBase)) && (i_rs2 == 64'd5) &&
               irq_flushed_q && (u_dut.vstart_q != 16'd0) && u_dut.tile_mode &&
               u_dut.run_q && cdb_done && !vhead_complete.exception);
      end
    end
  end
endmodule
// Encode the equalities in the run-cover environment directly. Each
// allowed operand has a selector. The underlying harness still checks
// the same bounds and holds operands stable. Leave interrupt timing free.
module zvvm_tile_equiv #(
    parameter int unsigned VLEN = 256,
    parameter bit STRIDE_SPAN = 1'b1
) (
    input logic i_clk,
    input logic i_flush_all,
    input logic i_trans,
    input logic i_vm,
    input logic i_store,
    input logic i_m4,
    input logic i_long,
    input logic [1:0] i_base,
    input logic [1:0] i_stride,
    input logic [3:0] i_mask
);
  import riscv_pkg::*;

  logic rst, allow_flush;
  logic [31:0] insn;
  logic [63:0] base, stride;
  assign rst = !u_cover.past_valid;
  assign insn = {3'd0, 2'b10, i_trans, i_vm, 5'd11, 5'd10, 3'b111, 5'd8, i_store ? 7'h27 : 7'h07};
  assign base = i_base[1] ? XLEN'(DdrLimit) - 64'd96 : i_base[0] ? 64'h29000 : XLEN'(DdrBase);
  assign stride = i_stride[1] ? 64'd8 : i_stride[0] ? 64'd5 : 64'd0;

  // Exactly the temporal interrupt condition assumed by u_cover.
  assign allow_flush = !u_cover.irq_flushed_q && u_cover.u_dut.u_tile_probe.st_run_seek_raw &&
      u_cover.vmem_fault_vstart_valid && !u_cover.u_dut.shield_q &&
      (u_cover.vmem_fault_vstart == 16'd1) && (u_cover.i_head_insn == 32'h12b5_7407) &&
      (u_cover.i_vtype == 9'h010) && (u_cover.i_vl == 16'd2) &&
      (u_cover.i_rs1 == XLEN'(DdrBase)) && (u_cover.i_rs2 == 64'd5);

  zvvm_tile_cover #(
      .VLEN(VLEN),
      .STRIDE_SPAN(STRIDE_SPAN),
      .MODE(1)
  ) u_cover (
      .i_clk(i_clk),
      .i_rst(rst),
      .i_head_insn(rst ? insn : u_cover.hold_insn_q),
      .i_flush_all(i_flush_all && allow_flush),
      .i_commit_valid(u_cover.u_dut.u_tile_probe.st_wait_retire && !u_cover.retired_q),
      .i_vec_idle(1'b1),
      .i_prepare_enable(1'b1),
      .i_span_admit(1'b1),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed(1'b0),
      .i_vl(rst ? (i_long ? 16'd32 : 16'd2) : u_cover.hold_vl_q),
      .i_vtype(rst ? (i_m4 ? 9'h12 : 9'h10) : u_cover.hold_vtype_q),
      .i_vstart(u_cover.irq_flushed_q ? u_cover.saved_vstart_q : 16'd0),
      .i_rs1(rst ? base : u_cover.hold_rs1_q),
      .i_rs2(rst ? stride : u_cover.hold_rs2_q),
      .i_v0_mask(rst ? VLEN'(i_mask) : u_cover.hold_v0_mask_q),
      .i_translate(1'b0),
      .i_walk_req_ready(1'b1),
      .i_walk_resp_valid(u_cover.walk_pend_q),
      .i_walk_resp('0),
      .i_grant(1'b1),
      .i_vmu_done(u_cover.vmu_busy_q),
      .i_vmu_run_error(1'b0),
      .i_unc_port_ready(1'b1),
      .i_unc_resp_valid(u_cover.unc_busy_q),
      .i_unc_resp_data('0),
      .i_unc_resp_error(1'b0)
  );
endmodule
