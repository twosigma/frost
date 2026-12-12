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

// The tuple contains 43 input ports and five blackboxed engine outputs.
// Each expression restates a store-to-walk harness equality. The certificate
// checks the complete tuple on its unbound scenario. The BMC and matching
// cover substitute it before unrolling the production control logic.
(* keep *) wire [1-1:0] f_bound_i_rst = !f_past_valid;
(* keep *) wire [TagW-1:0] f_bound_i_head_tag = (f_first_retired_q ? TagW'(4) : TagW'(3));
(* keep *) wire [1-1:0] f_bound_i_rob_empty = f_second_retired_q;
(* keep *) wire [1-1:0] f_bound_i_alloc = (f_start_q == 1 || f_start_q == 2);
(* keep *) wire [TagW-1:0] f_bound_i_alloc_tag = (f_start_q == 1 ? TagW'(3) : TagW'(4));
(* keep *) wire [1-1:0] f_bound_i_alloc_is_vload = !(FStoreWalk && f_start_q == 1);
(* keep *) wire [32-1:0] f_bound_i_alloc_insn;
assign f_bound_i_alloc_insn = ((FStoreWalk && f_start_q == 1) ? 32'h02008427 :
                             (FStoreWalk && FStoreSerial) ? 32'h08108407 : 32'h02008407);
(* keep *) wire [VmtIdxW-1:0] f_bound_i_alloc_vmt_idx;
assign f_bound_i_alloc_vmt_idx = (f_start_q == 1 ? VmtIdxW'(0) : VmtIdxW'(1));
(* keep *) wire [1-1:0] f_bound_i_commit_valid = f_cdb_d2_q;
(* keep *) wire [TagW-1:0] f_bound_i_commit_tag = f_tag_d2_q;
(* keep *) wire [64-1:0] f_bound_i_rf_read_data;
assign f_bound_i_rf_read_data =
    (!f_first_retired_q ? 64'h80000100 : FStoreWalk ? 64'h400100 : 64'h20100);
(* keep *)wire [ 1-1:0] f_bound_i_translate = (FStoreWalk && f_first_retired_q);
(* keep *)wire [ 1-1:0] f_bound_i_lc_resp_valid = (f_reply && f_lc_pending_q[i_lc_resp_id]);
(* keep *)wire [ 1-1:0] f_bound_i_unc_resp_valid = (f_unc_reply && f_unc_pending_q);
(* keep *)wire [ 1-1:0] f_bound_i_walk_resp_valid = (f_walk_reply && f_walk_pending_q);
(* keep *)wire [ 1-1:0] f_bound_i_fatal_stop = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_flush_all = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_flush_spec = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_flush_en = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_csr_wb_pending = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_int_take_armed = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_2 = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_is_vtox = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_is_vcfg = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_is_vfscalar = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_is_varith = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_commit_exception = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_vcfg_commit_valid = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_eff_priv_u = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_sum = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_mxr = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_tlb_invalidate = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_lc_resp_error = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_unc_resp_error = 1'b0;
(* keep *)wire [ 1-1:0] f_bound_i_sq_committed_empty = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_i_head_safe = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_i_alloc_is_vmem = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_i_grant = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_eng_idle = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_eng_grp_ready = 1'b1;
(* keep *)wire [ 1-1:0] f_bound_eng_fp_ready = 1'b1;
(* keep *)wire [ 9-1:0] f_bound_i_alloc_vtype = 9'd0;
(* keep *)wire [16-1:0] f_bound_i_vl = 16'd1;
(* keep *)wire [ 9-1:0] f_bound_i_vtype = 9'd0;
(* keep *)wire [16-1:0] f_bound_i_vstart = 16'd0;
(* keep *)wire [ 2-1:0] f_bound_i_pm_mode = riscv_pkg::EnvcfgPmmOff;
(* keep *)wire [32-1:0] f_bound_eng_wr_mask = 32'd0;
(* keep *)wire [32-1:0] f_bound_eng_rd_mask = 32'd0;

`ifdef VEC_UNIT_STORE_WALK_INPUTS_PROOF
always_comb begin
  p_store_walk_input_bindings :
  assert ({
    i_rst,
    i_head_tag,
    i_rob_empty,
    i_alloc,
    i_alloc_tag,
    i_alloc_is_vload,
    i_alloc_insn,
    i_alloc_vmt_idx,
    i_commit_valid,
    i_commit_tag,
    i_rf_read_data,
    i_translate,
    i_lc_resp_valid,
    i_unc_resp_valid,
    i_walk_resp_valid,
    i_fatal_stop,
    i_flush_all,
    i_flush_spec,
    i_flush_en,
    i_csr_wb_pending,
    i_int_take_armed,
    i_alloc_2,
    i_alloc_is_vtox,
    i_alloc_is_vcfg,
    i_alloc_is_vfscalar,
    i_alloc_is_varith,
    i_commit_exception,
    i_vcfg_commit_valid,
    i_eff_priv_u,
    i_sum,
    i_mxr,
    i_tlb_invalidate,
    i_lc_resp_error,
    i_unc_resp_error,
    i_sq_committed_empty,
    i_head_safe,
    i_alloc_is_vmem,
    i_grant,
    eng_idle,
    eng_grp_ready,
    eng_fp_ready,
    i_alloc_vtype,
    i_vl,
    i_vtype,
    i_vstart,
    i_pm_mode,
    eng_wr_mask,
    eng_rd_mask
  } == {
    f_bound_i_rst,
    f_bound_i_head_tag,
    f_bound_i_rob_empty,
    f_bound_i_alloc,
    f_bound_i_alloc_tag,
    f_bound_i_alloc_is_vload,
    f_bound_i_alloc_insn,
    f_bound_i_alloc_vmt_idx,
    f_bound_i_commit_valid,
    f_bound_i_commit_tag,
    f_bound_i_rf_read_data,
    f_bound_i_translate,
    f_bound_i_lc_resp_valid,
    f_bound_i_unc_resp_valid,
    f_bound_i_walk_resp_valid,
    f_bound_i_fatal_stop,
    f_bound_i_flush_all,
    f_bound_i_flush_spec,
    f_bound_i_flush_en,
    f_bound_i_csr_wb_pending,
    f_bound_i_int_take_armed,
    f_bound_i_alloc_2,
    f_bound_i_alloc_is_vtox,
    f_bound_i_alloc_is_vcfg,
    f_bound_i_alloc_is_vfscalar,
    f_bound_i_alloc_is_varith,
    f_bound_i_commit_exception,
    f_bound_i_vcfg_commit_valid,
    f_bound_i_eff_priv_u,
    f_bound_i_sum,
    f_bound_i_mxr,
    f_bound_i_tlb_invalidate,
    f_bound_i_lc_resp_error,
    f_bound_i_unc_resp_error,
    f_bound_i_sq_committed_empty,
    f_bound_i_head_safe,
    f_bound_i_alloc_is_vmem,
    f_bound_i_grant,
    f_bound_eng_idle,
    f_bound_eng_grp_ready,
    f_bound_eng_fp_ready,
    f_bound_i_alloc_vtype,
    f_bound_i_vl,
    f_bound_i_vtype,
    f_bound_i_vstart,
    f_bound_i_pm_mode,
    f_bound_eng_wr_mask,
    f_bound_eng_rd_mask
  });
end
`endif
