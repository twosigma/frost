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

// Connect only values already required by the admission assumptions.
// Every other input and all initial payload storage remain unconstrained.
module vec_unit_admit_formal #(
    parameter int unsigned VLEN = 128,
    localparam int unsigned XLEN = riscv_pkg::XLEN,
    localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW = $clog2(riscv_pkg::VmtDepth)
) (
    input logic i_clk
);

  (* anyseq *) logic [TagW-1:0] alloc_tag_2;
  (* anyseq *) logic [63:0] commit_value;
  (* anyseq *) logic [1:0] vxrm;
  (* anyseq *) logic [2:0] frm;
  (* anyseq *) logic [63:0] fp_read_data;
  (* anyseq *) logic walk_req_ready;
  (* anyseq *) riscv_pkg::ptw_resp_t walk_resp;
  (* anyseq *) logic lc_req_ready;
  (* anyseq *) logic [3:0] lc_resp_id;
  (* anyseq *) logic [255:0] lc_resp_data;
  (* anyseq *) logic unc_port_ready;
  (* anyseq *) logic [riscv_pkg::MemDataBits-1:0] unc_resp_data;

  vec_unit #(
      .VLEN(VLEN)
  ) dut (
      .i_clk(i_clk),
      .i_rst(!dut.f_admit_past),
      .i_fatal_stop(1'b0),
      .i_alloc(dut.f_alloc_count < 4),
      .i_alloc_tag(TagW'(3 + dut.f_alloc_count)),
      .i_alloc_is_varith(1'b0),
      .i_alloc_fault(1'b0),
      .i_alloc_is_vtox(1'b0),
      .i_alloc_is_vmem(1'b1),
      .i_alloc_is_vload(!dut.f_alloc_count[1]),
      .i_alloc_is_vcfg(1'b0),
      .i_alloc_vtype(9'd0),
      .i_alloc_vmt_idx(VmtIdxW'(dut.f_alloc_count)),
      .i_alloc_insn({12'h020, 5'd1, 3'd0, dut.f_alloc_reg, dut.f_alloc_count[1] ? 7'h27 : 7'h07}),
      .i_alloc_2(1'b0),
      .i_alloc_tag_2(alloc_tag_2),
      .i_commit_valid(dut.f_cdb_d2),
      .i_commit_tag(dut.f_cdb_tag_d2),
      .i_commit_exception(1'b0),
      .i_commit_value(commit_value),
      .i_vcfg_commit_valid(dut.f_config && dut.u_head_mmu.preparing_q),
      .i_vl(16'd1),
      .i_vtype(9'd0),
      .i_vstart(16'd0),
      .i_vxrm(vxrm),
      .i_frm(frm),
      .i_alloc_is_vfscalar(1'b0),
      .i_fp_read_data(fp_read_data),
      .i_head_tag(TagW'(3 + dut.f_retired_count)),
      .i_rob_empty(dut.f_retired_count == 4 || dut.f_armed_flushed_q),
      .i_head_safe(!(dut.f_flush && (dut.f_retired_count == 4 || dut.f_armed_ok))),
      .i_flush_all(dut.f_flush && (dut.f_retired_count == 4 || dut.f_armed_ok)),
      .i_flush_spec(dut.f_flush && (dut.f_retired_count == 4 || dut.f_armed_ok)),
      .i_flush_en(dut.f_partial && dut.f_alloc_count == 4 && dut.u_head_mmu.preparing_q),
      .i_flush_tag(TagW'(6)),
      .i_csr_wb_pending(1'b0),
      .i_sq_committed_empty(1'b1),
      .i_int_take_armed(1'b0),
      .i_rf_read_data(64'h80000100 + (64'(dut.f_retired_count) << 5)),
      .i_translate(1'b0),
      .i_eff_priv_u(1'b0),
      .i_sum(1'b0),
      .i_mxr(1'b0),
      .i_pm_mode(riscv_pkg::EnvcfgPmmOff),
      .i_tlb_invalidate(1'b0),
      .i_walk_req_ready(walk_req_ready),
      .i_walk_resp_valid(1'b0),
      .i_walk_resp(walk_resp),
      .i_lc_req_ready(lc_req_ready),
      .i_lc_resp_valid(dut.f_reply && dut.f_pending_ids[lc_resp_id]),
      .i_lc_resp_id(lc_resp_id),
      .i_lc_resp_data(lc_resp_data),
      .i_lc_resp_error(1'b0),
      .i_unc_port_ready(unc_port_ready),
      .i_unc_resp_valid(1'b0),
      .i_unc_resp_data(unc_resp_data),
      .i_unc_resp_error(1'b0),
      .i_grant(1'b1),
      .o_vxsat_set(),
      .o_vtox_commit(),
      .o_fp_flags_valid(),
      .o_fp_flags(),
      .o_rf_read_en(),
      .o_rf_read_addr(),
      .o_walk_req_valid(),
      .o_walk_vpn(),
      .o_vmt_range_valid(),
      .o_vmt_range_idx(),
      .o_vmt_range_seg0(),
      .o_vmt_range_seg1(),
      .o_vmt_done_mask(),
      .o_lc_req_valid(),
      .o_lc_req_write(),
      .o_lc_req_addr(),
      .o_lc_req_data(),
      .o_lc_req_mask(),
      .o_lc_req_id(),
      .o_unc_bus_hold(),
      .o_unc_req_valid(),
      .o_unc_req_write(),
      .o_unc_req_addr(),
      .o_unc_req_size(),
      .o_unc_req_pbmt(),
      .o_unc_req_wdata(),
      .o_unc_req_wstrb(),
      .o_vtox_complete(),
      .o_varith_commit(),
      .o_vstore_commit(),
      .o_vmem_fault_vstart_valid(),
      .o_vmem_fault_vstart(),
      .o_vmem_vs_dirty(),
      .o_vl_trim_valid(),
      .o_vl_trim(),
      .o_vmem_head_shield(),
      .o_vmem_head_fault(),
      .o_vmu_fatal(),
      .o_vmu_fatal_addr(),
      .o_commit_hold(),
      .o_csr_pending(),
      .o_idle()
  );
endmodule

`ifdef VEC_UNIT_ADMIT_CONTRACT_PROOF
`ifndef VEC_UNIT_ADMIT_ABSTRACT_PROOF
// Name the state predicates where the controller's enum is in scope.
// The four admitted commands are unmasked, single-byte loads and stores.
bind vec_head_mmu vec_admit_decode decode_checks (
    .i_clk,
    .i_rst,
    .allowed(service_state inside {
        HM_IDLE, HM_WAIT, HM_DECODE, HM_SPAN1_ADD, HM_SPAN2, HM_CHECK_P0,
        HM_COMMIT_ARM, HM_COMMIT_SETTLE, HM_CDB_OK, HM_WAIT_RETIRE, HM_FATAL
    }),
    .resume_ok(state_q != HM_PREPARED || service_state == HM_COMMIT_ARM),
    .pending(state_q inside {HM_WAIT, HM_DECODE}),
    .decoding(state_q == HM_DECODE),
    .span(state_q inside {HM_SPAN1_ADD, HM_SPAN2, HM_CHECK_P0}),
    .split(state_q == HM_SPAN2),
    .page(state_q == HM_CHECK_P0)
);

module vec_admit_decode (
    input logic i_clk,
    input logic i_rst,
    input logic allowed,
    input logic resume_ok,
    input logic pending,
    input logic decoding,
    input logic span,
    input logic split,
    input logic page
);
  // Bits 11:7 select the register and bit 5 distinguishes load from store.
  function automatic logic byte_access(input logic [31:0] insn);
    return {insn[31:12], insn[6], insn[4:0]} == {12'h020, 5'd1, 3'd0, 1'b0, 5'h07};
  endfunction

  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      p_decode_head : assert (!vec_head_mmu.head_vmem_q || byte_access(vec_head_mmu.head_insn_q));
      p_decode_cache :
      assert ((!vec_head_mmu.decode_valid_q[0] || vec_head_mmu.decode_desc_q[0][3:2] == 0) &&
              (!vec_head_mmu.decode_valid_q[1] || vec_head_mmu.decode_desc_q[1][3:2] == 0));
      p_decode_path : assert (allowed);
      p_decode_resume : assert (resume_ok);
      if (pending) begin
        p_decode_instruction :
        assert (byte_access(
            vec_head_mmu.insn_q
        ) && !vec_head_mmu.dec_tile_q && vec_head_mmu.span_eew_q == 0);
      end
      if (decoding) begin
        p_decode_operands :
        assert (vec_head_mmu.vl_q == 1 && vec_head_mmu.vtype_q == 0 &&
                vec_head_mmu.vstart_q == 0 && !vec_head_mmu.translate_q &&
                vec_head_mmu.span_offset == 0);
      end
      // Both the captured and general address paths stay in one cached
      // page. A later element run could otherwise change the proved shape.
      if (span) begin
        p_decode_span :
        assert (vec_unit.f_h_shape_seen && !vec_head_mmu.translate_q &&
                vec_head_mmu.rs1_q[63:8] == 56'h800001);
      end
      if (split || page) begin
        p_decode_page :
        assert (vec_head_mmu.bare_cached_ok[0] && !vec_head_mmu.span_has_p1 &&
                (!page || !vec_head_mmu.has_p1_q));
      end
    end
  end
endmodule
`endif
`endif
