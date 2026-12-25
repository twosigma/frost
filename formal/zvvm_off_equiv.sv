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

// Option-off equivalence harness for Zvvm 0.9.0 vtype state and decode
// predicates across VLEN 128, 256, and 512. Compares production vec_cfg_unit,
// vec_vtype_tracker, int_muldiv_shim (gen_vcfg), and csr_file (vector CSRs and
// full readback) against frozen baseline snapshots, and proves that every
// matrix and tile encoding remains illegal in instr_decoder.
module zvvm_off_equiv #(
    parameter int unsigned VLEN      = 256,
    parameter bit          INDUCTION = 0
) (
    input logic i_clk,
    input logic i_rst,

    // vec_cfg_unit inputs
    input riscv_pkg::instr_op_e i_cfg_op,
    input logic [63:0] i_cfg_avl,
    input logic [63:0] i_cfg_vtype,
    input logic [11:0] i_cfg_imm,
    input logic [4:0] i_cfg_rs1_field,

    // vec_vtype_tracker inputs
    input logic i_trk_alloc,
    input riscv_pkg::instr_op_e i_trk_alloc_op,
    input logic [11:0] i_trk_alloc_imm,
    input logic i_trk_ckpt_save,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_trk_ckpt_id,
    input logic i_trk_restore,
    input logic [riscv_pkg::CheckpointIdWidth-1:0] i_trk_restore_id,
    input logic i_trk_flush_all,
    input logic i_trk_vcfg_in_flight,
    input logic [8:0] i_trk_arch_vtype,
    input logic i_trk_arch_vstart_nonzero,
    input logic i_trk_arch_reload,

    // int_muldiv_shim inputs
    input riscv_pkg::rs_issue_t i_shim_issue,
    input logic i_shim_flush,
    input logic i_shim_flush_en,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_shim_flush_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_shim_rob_head_tag,
    input logic i_shim_vcfg_accepted,

    // csr_file inputs
    input logic i_csr_read_enable,
    input logic [11:0] i_csr_address,
    input logic [2:0] i_csr_op,
    input logic [63:0] i_csr_write_data,
    input logic i_csr_write_enable,
    input logic i_trap_taken,
    input logic i_trap_to_s,
    input logic i_trap_save_m,
    input logic i_trap_save_s,
    input logic i_trap_enter_d,
    input logic i_mret_taken,
    input logic i_sret_taken,
    input logic i_trap_to_d,
    input logic [2:0] i_trap_dbg_cause,
    input logic i_dret_taken,
    input riscv_pkg::vcfg_commit_t i_vcfg_commit,
    input logic i_varith_commit,
    input logic i_vtox_commit,
    input logic i_vec_vxsat_set,
    input logic i_vstore_commit,
    input logic i_vmem_fault_vstart_valid,
    input logic [15:0] i_vmem_fault_vstart,
    input logic i_vmem_vs_dirty,
    input logic i_vl_trim_valid,
    input logic [15:0] i_vl_trim,

    // Decoder and legality inputs
    input logic [31:0] i_insn,
    input logic i_cbo_inval_flush,
    input logic [8:0] i_leg_vtype,
    input logic [15:0] i_leg_vl,
    input logic [15:0] i_leg_vstart
);
  import riscv_pkg::*;

  logic past_valid = 1'b0;
  logic past2_valid = 1'b0;
  logic [NumCheckpoints-1:0] ckpt_saved_q;
  always_ff @(posedge i_clk) begin
    past_valid  <= 1'b1;
    past2_valid <= past_valid;
    if (i_rst) ckpt_saved_q <= '0;
    else if (i_trk_ckpt_save && (i_trk_ckpt_id < CheckpointIdWidth'(NumCheckpoints)))
      ckpt_saved_q[i_trk_ckpt_id] <= 1'b1;
  end

  // -------------------------------------------------------------------------
  // 1. vec_cfg_unit vs baseline_vec_cfg_unit
  // -------------------------------------------------------------------------
  logic dut_cfg_vill, gold_cfg_vill;
  logic [7:0] dut_cfg_vtype, gold_cfg_vtype;
  logic dut_cfg_written, dut_cfg_bs, dut_cfg_altfmt_a, dut_cfg_altfmt_b;
  logic dut_cfg_rs1_x0, gold_cfg_rs1_x0;
  logic [15:0] dut_cfg_vlmax, gold_cfg_vlmax;
  logic [15:0] dut_cfg_vl, gold_cfg_vl;

  vec_cfg_unit #(
      .VLEN(VLEN)
  ) u_dut_cfg (
      .i_op       (i_cfg_op),
      .i_avl      (i_cfg_avl),
      .i_vtype    (i_cfg_vtype),
      .i_imm      (i_cfg_imm),
      .i_rs1_field(i_cfg_rs1_field),
      .o_vill     (dut_cfg_vill),
      .o_vtype    (dut_cfg_vtype),
      .o_written  (dut_cfg_written),
      .o_bs       (dut_cfg_bs),
      .o_altfmt_a (dut_cfg_altfmt_a),
      .o_altfmt_b (dut_cfg_altfmt_b),
      .o_rs1_x0   (dut_cfg_rs1_x0),
      .o_vlmax    (dut_cfg_vlmax),
      .o_vl       (dut_cfg_vl)
  );

  baseline_vec_cfg_unit #(
      .VLEN(VLEN)
  ) u_gold_cfg (
      .i_op       (i_cfg_op),
      .i_avl      (i_cfg_avl),
      .i_vtype    (i_cfg_vtype),
      .i_imm      (i_cfg_imm),
      .i_rs1_field(i_cfg_rs1_field),
      .o_vill     (gold_cfg_vill),
      .o_vtype    (gold_cfg_vtype),
      .o_rs1_x0   (gold_cfg_rs1_x0),
      .o_vlmax    (gold_cfg_vlmax),
      .o_vl       (gold_cfg_vl)
  );

  // -------------------------------------------------------------------------
  // 2. vec_vtype_tracker vs baseline_vec_vtype_tracker
  // -------------------------------------------------------------------------
  logic dut_trk_vstart_nz, gold_trk_vstart_nz;
  logic [8:0] dut_trk_vtype, gold_trk_vtype;
  logic dut_trk_valid, gold_trk_valid;

  vec_vtype_tracker #(
      .VLEN(VLEN)
  ) u_dut_trk (
      .i_clk                (i_clk),
      .i_rst                (i_rst),
      .i_alloc              (i_trk_alloc),
      .i_alloc_op           (i_trk_alloc_op),
      .i_alloc_imm          (i_trk_alloc_imm),
      .i_ckpt_save          (i_trk_ckpt_save),
      .i_ckpt_id            (i_trk_ckpt_id),
      .i_restore            (i_trk_restore),
      .i_restore_id         (i_trk_restore_id),
      .i_flush_all          (i_trk_flush_all),
      .i_vcfg_in_flight     (i_trk_vcfg_in_flight),
      .i_arch_vtype         (i_trk_arch_vtype),
      .i_arch_vstart_nonzero(i_trk_arch_vstart_nonzero),
      .i_arch_reload        (i_trk_arch_reload),
      .o_vstart_nonzero     (dut_trk_vstart_nz),
      .o_vtype              (dut_trk_vtype),
      .o_valid              (dut_trk_valid)
  );

  baseline_vec_vtype_tracker #(
      .VLEN(VLEN)
  ) u_gold_trk (
      .i_clk                (i_clk),
      .i_rst                (i_rst),
      .i_alloc              (i_trk_alloc),
      .i_alloc_op           (i_trk_alloc_op),
      .i_alloc_imm          (i_trk_alloc_imm),
      .i_ckpt_save          (i_trk_ckpt_save),
      .i_ckpt_id            (i_trk_ckpt_id),
      .i_restore            (i_trk_restore),
      .i_restore_id         (i_trk_restore_id),
      .i_flush_all          (i_trk_flush_all),
      .i_vcfg_in_flight     (i_trk_vcfg_in_flight),
      .i_arch_vtype         (i_trk_arch_vtype),
      .i_arch_vstart_nonzero(i_trk_arch_vstart_nonzero),
      .i_arch_reload        (i_trk_arch_reload),
      .o_vstart_nonzero     (gold_trk_vstart_nz),
      .o_vtype              (gold_trk_vtype),
      .o_valid              (gold_trk_valid)
  );

  // -------------------------------------------------------------------------
  // 3. int_muldiv_shim (VECTOR=1) vs baseline_int_muldiv_shim (VECTOR=1)
  // -------------------------------------------------------------------------
  fu_complete_t dut_shim_vcfg_cpl, gold_shim_vcfg_cpl;
  vcfg_record_t dut_shim_vcfg_rec, gold_shim_vcfg_rec;

  int_muldiv_shim #(
      .VECTOR(1'b1),
      .VLEN  (VLEN)
  ) u_dut_shim (
      .i_clk             (i_clk),
      .i_rst_n           (!i_rst),
      .i_rs_issue        (i_shim_issue),
      .o_mul_fu_complete (),
      .o_div_fu_complete (),
      .o_vcfg_fu_complete(dut_shim_vcfg_cpl),
      .o_vcfg_record     (dut_shim_vcfg_rec),
      .o_mul_is_cl       (),
      .o_mul_next_tag    (),
      .o_fu_busy         (),
      .o_div_busy        (),
      .i_flush           (i_shim_flush),
      .i_flush_en        (i_shim_flush_en),
      .i_flush_tag       (i_shim_flush_tag),
      .i_rob_head_tag    (i_shim_rob_head_tag),
      .i_mul_accepted    (1'b0),
      .i_div_accepted    (1'b0),
      .i_vcfg_accepted   (i_shim_vcfg_accepted)
  );

  baseline_int_muldiv_shim #(
      .VECTOR(1'b1),
      .VLEN  (VLEN)
  ) u_gold_shim (
      .i_clk             (i_clk),
      .i_rst_n           (!i_rst),
      .i_rs_issue        (i_shim_issue),
      .o_mul_fu_complete (),
      .o_div_fu_complete (),
      .o_vcfg_fu_complete(gold_shim_vcfg_cpl),
      .o_vcfg_record     (gold_shim_vcfg_rec),
      .o_mul_is_cl       (),
      .o_mul_next_tag    (),
      .o_fu_busy         (),
      .o_div_busy        (),
      .i_flush           (i_shim_flush),
      .i_flush_en        (i_shim_flush_en),
      .i_flush_tag       (i_shim_flush_tag),
      .i_rob_head_tag    (i_shim_rob_head_tag),
      .i_mul_accepted    (1'b0),
      .i_div_accepted    (1'b0),
      .i_vcfg_accepted   (i_shim_vcfg_accepted)
  );

  // -------------------------------------------------------------------------
  // 4. csr_file (VECTOR=1, PERF_COUNTERS=0) vs baseline_csr_file
  // -------------------------------------------------------------------------
  logic [63:0] dut_csr_rdata, gold_csr_rdata;
  logic [63:0] dut_csr_rdata_comb, gold_csr_rdata_comb;
  logic dut_vs_off, gold_vs_off;
  logic [1:0] dut_vxrm, gold_vxrm;
  logic [15:0] dut_vl, gold_vl;
  logic [8:0] dut_vtype, gold_vtype;
  logic [1:0] dut_altfmt;
  logic [15:0] dut_vstart, gold_vstart;
  logic [63:0] dut_mstatus, gold_mstatus;

  csr_file #(
      .PERF_COUNTERS(0),
      .VECTOR       (1'b1),
      .VLEN         (VLEN)
  ) u_dut_csr (
      .i_clk                       (i_clk),
      .i_rst                       (i_rst),
      .i_csr_read_enable           (i_csr_read_enable),
      .i_csr_address               (i_csr_address),
      .i_csr_op                    (i_csr_op),
      .i_csr_write_data            (i_csr_write_data),
      .i_csr_write_enable          (i_csr_write_enable),
      .o_csr_read_data             (dut_csr_rdata),
      .o_csr_read_data_comb        (dut_csr_rdata_comb),
      .i_instruction_retired_count (2'd0),
      .o_hpm_perf_event_select     (),
      .i_interrupts                ('0),
      .i_mtime                     (64'd0),
      .i_seip_line                 (1'b0),
      .o_m_iselect                 (),
      .o_s_iselect                 (),
      .o_m_select_onehot           (),
      .o_s_select_onehot           (),
      .o_m_ireg_we                 (),
      .o_s_ireg_we                 (),
      .o_m_topei_claim             (),
      .o_s_topei_claim             (),
      .o_ireg_keep                 (),
      .o_ireg_set                  (),
      .o_stateen_blocked           (),
      .o_mireg_illegal             (),
      .o_sireg_illegal             (),
      .o_stopei_illegal            (),
      .i_trap_taken                (i_trap_taken),
      .i_trap_to_s                 (i_trap_to_s),
      .i_trap_pc                   (64'd0),
      .i_trap_cause                (64'd0),
      .i_trap_value                (64'd0),
      .i_trap_save_m               (i_trap_save_m),
      .i_trap_save_s               (i_trap_save_s),
      .i_trap_enter_d              (i_trap_enter_d),
      .i_mret_taken                (i_mret_taken),
      .i_sret_taken                (i_sret_taken),
      .i_trap_to_d                 (i_trap_to_d),
      .i_trap_dbg_cause            (i_trap_dbg_cause),
      .i_dret_taken                (i_dret_taken),
      .i_dbg_data                  (64'd0),
      .o_dbg_data_we               (),
      .o_dbg_data_wdata            (),
      .o_mstatus                   (dut_mstatus),
      .o_mie                       (),
      .o_mtvec                     (),
      .o_mtvec_traps_misaligned    (),
      .o_mepc                      (),
      .o_stvec                     (),
      .o_sepc                      (),
      .o_mstatus_mie_direct        (),
      .o_sstatus_sie_direct        (),
      .o_medeleg                   (),
      .o_mideleg_s                 (),
      .o_s_pending                 (),
      .o_lcof_pending              (),
      .o_mideleg_lcof              (),
      .o_priv                      (),
      .o_mcounteren                (),
      .o_scounteren                (),
      .o_counter_blocked           (),
      .o_stimecmp_blocked          (),
      .o_sret_illegal              (),
      .o_sfence_illegal            (),
      .o_wfi_illegal               (),
      .o_priv_is_u                 (),
      .o_csr_translation_flush_req (),
      .o_csr_tlb_flush_all_req     (),
      .o_translation_active        (),
      .o_mmu_sum                   (),
      .o_mmu_mxr                   (),
      .o_mmu_eff_priv_u            (),
      .o_mmu_pm_mode               (),
      .o_mmu_asid                  (),
      .o_fetch_translation_active  (),
      .o_fetch_priv_u              (),
      .o_fetch_asid                (),
      .o_satp_root_ppn             (),
      .o_menvcfg_pbmte             (),
      .o_mstatus_fs_off            (),
      .o_mstatus_vs_off            (dut_vs_off),
      .i_vcfg_commit               (i_vcfg_commit),
      .i_varith_commit             (i_varith_commit),
      .i_vtox_commit               (i_vtox_commit),
      .i_vec_vxsat_set             (i_vec_vxsat_set),
      .o_vec_vxrm                  (dut_vxrm),
      .i_vstore_commit             (i_vstore_commit),
      .i_vmem_fault_vstart_valid   (i_vmem_fault_vstart_valid),
      .i_vmem_fault_vstart         (i_vmem_fault_vstart),
      .i_vmem_vs_dirty             (i_vmem_vs_dirty),
      .i_vl_trim_valid             (i_vl_trim_valid),
      .i_vl_trim                   (i_vl_trim),
      .o_vec_vl                    (dut_vl),
      .o_vec_vtype                 (dut_vtype),
      .o_vec_altfmt                (dut_altfmt),
      .o_vec_vstart                (dut_vstart),
      .o_cbo_zero_illegal          (),
      .o_cbo_cf_illegal            (),
      .o_cbo_inval_illegal         (),
      .o_cbo_inval_flush           (),
      .o_wrs_nto_illegal           (),
      .o_debug_mode                (),
      .o_dcsr_step                 (),
      .o_dcsr_ebreak               (),
      .o_dpc                       (),
      .i_fp_flags                  ('0),
      .i_fp_flags_valid            (1'b0),
      .i_fp_dest_write             (1'b0),
      .i_fp_flags_wb_valid         (1'b0),
      .i_fp_flags_ma               ('0),
      .i_fp_flags_ma_valid         (1'b0),
      .o_frm                       (),
      .o_perf_counter_select       (),
      .o_perf_snapshot_capture     (),
      .o_perf_cache_previous_select(),
      .i_perf_counter_data         (64'd0),
      .i_perf_counter_csr_half     (32'd0),
      .i_perf_counter_count        (32'd0)
  );

  baseline_csr_file #(
      .PERF_COUNTERS(0),
      .VECTOR       (1'b1),
      .VLEN         (VLEN)
  ) u_gold_csr (
      .i_clk                       (i_clk),
      .i_rst                       (i_rst),
      .i_csr_read_enable           (i_csr_read_enable),
      .i_csr_address               (i_csr_address),
      .i_csr_op                    (i_csr_op),
      .i_csr_write_data            (i_csr_write_data),
      .i_csr_write_enable          (i_csr_write_enable),
      .o_csr_read_data             (gold_csr_rdata),
      .o_csr_read_data_comb        (gold_csr_rdata_comb),
      .i_instruction_retired_count (2'd0),
      .o_hpm_perf_event_select     (),
      .i_interrupts                ('0),
      .i_mtime                     (64'd0),
      .i_seip_line                 (1'b0),
      .o_m_iselect                 (),
      .o_s_iselect                 (),
      .o_m_select_onehot           (),
      .o_s_select_onehot           (),
      .o_m_ireg_we                 (),
      .o_s_ireg_we                 (),
      .o_m_topei_claim             (),
      .o_s_topei_claim             (),
      .o_ireg_keep                 (),
      .o_ireg_set                  (),
      .o_stateen_blocked           (),
      .o_mireg_illegal             (),
      .o_sireg_illegal             (),
      .o_stopei_illegal            (),
      .i_trap_taken                (i_trap_taken),
      .i_trap_to_s                 (i_trap_to_s),
      .i_trap_pc                   (64'd0),
      .i_trap_cause                (64'd0),
      .i_trap_value                (64'd0),
      .i_trap_save_m               (i_trap_save_m),
      .i_trap_save_s               (i_trap_save_s),
      .i_trap_enter_d              (i_trap_enter_d),
      .i_mret_taken                (i_mret_taken),
      .i_sret_taken                (i_sret_taken),
      .i_trap_to_d                 (i_trap_to_d),
      .i_trap_dbg_cause            (i_trap_dbg_cause),
      .i_dret_taken                (i_dret_taken),
      .i_dbg_data                  (64'd0),
      .o_dbg_data_we               (),
      .o_dbg_data_wdata            (),
      .o_mstatus                   (gold_mstatus),
      .o_mie                       (),
      .o_mtvec                     (),
      .o_mtvec_traps_misaligned    (),
      .o_mepc                      (),
      .o_stvec                     (),
      .o_sepc                      (),
      .o_mstatus_mie_direct        (),
      .o_sstatus_sie_direct        (),
      .o_medeleg                   (),
      .o_mideleg_s                 (),
      .o_s_pending                 (),
      .o_lcof_pending              (),
      .o_mideleg_lcof              (),
      .o_priv                      (),
      .o_mcounteren                (),
      .o_scounteren                (),
      .o_counter_blocked           (),
      .o_stimecmp_blocked          (),
      .o_sret_illegal              (),
      .o_sfence_illegal            (),
      .o_wfi_illegal               (),
      .o_priv_is_u                 (),
      .o_csr_translation_flush_req (),
      .o_csr_tlb_flush_all_req     (),
      .o_translation_active        (),
      .o_mmu_sum                   (),
      .o_mmu_mxr                   (),
      .o_mmu_eff_priv_u            (),
      .o_mmu_pm_mode               (),
      .o_mmu_asid                  (),
      .o_fetch_translation_active  (),
      .o_fetch_priv_u              (),
      .o_fetch_asid                (),
      .o_satp_root_ppn             (),
      .o_menvcfg_pbmte             (),
      .o_mstatus_fs_off            (),
      .o_mstatus_vs_off            (gold_vs_off),
      .i_vcfg_commit               (i_vcfg_commit),
      .i_varith_commit             (i_varith_commit),
      .i_vtox_commit               (i_vtox_commit),
      .i_vec_vxsat_set             (i_vec_vxsat_set),
      .o_vec_vxrm                  (gold_vxrm),
      .i_vstore_commit             (i_vstore_commit),
      .i_vmem_fault_vstart_valid   (i_vmem_fault_vstart_valid),
      .i_vmem_fault_vstart         (i_vmem_fault_vstart),
      .i_vmem_vs_dirty             (i_vmem_vs_dirty),
      .i_vl_trim_valid             (i_vl_trim_valid),
      .i_vl_trim                   (i_vl_trim),
      .o_vec_vl                    (gold_vl),
      .o_vec_vtype                 (gold_vtype),
      .o_vec_vstart                (gold_vstart),
      .o_cbo_zero_illegal          (),
      .o_cbo_cf_illegal            (),
      .o_cbo_inval_illegal         (),
      .o_cbo_inval_flush           (),
      .o_wrs_nto_illegal           (),
      .o_debug_mode                (),
      .o_dcsr_step                 (),
      .o_dcsr_ebreak               (),
      .o_dpc                       (),
      .i_fp_flags                  ('0),
      .i_fp_flags_valid            (1'b0),
      .i_fp_dest_write             (1'b0),
      .i_fp_flags_wb_valid         (1'b0),
      .i_fp_flags_ma               ('0),
      .i_fp_flags_ma_valid         (1'b0),
      .o_frm                       (),
      .o_perf_counter_select       (),
      .o_perf_snapshot_capture     (),
      .o_perf_cache_previous_select(),
      .i_perf_counter_data         (64'd0),
      .i_perf_counter_csr_half     (32'd0),
      .i_perf_counter_count        (32'd0)
  );

  // -------------------------------------------------------------------------
  // 5. Decoder trap guarantee & vec_arith_legality check
  // -------------------------------------------------------------------------
  logic dec_vec_illegal, dec_novec_illegal;
  instr_decoder #(
      .VECTOR(1'b1)
  ) u_dec_vec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (),
      .o_illegal        (dec_vec_illegal)
  );
  instr_decoder #(
      .VECTOR(1'b0)
  ) u_dec_novec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (),
      .o_illegal        (dec_novec_illegal)
  );

  logic arith_illegal;
  vec_arith_legality #(
      .VLEN(VLEN)
  ) u_arith_leg (
      .i_vtype  (i_leg_vtype),
      .i_insn   (i_insn),
      .i_vl     (i_leg_vl),
      .i_vstart (i_leg_vstart),
      .o_illegal(arith_illegal)
  );

  // -------------------------------------------------------------------------
  // Combinational assertions and covers
  // -------------------------------------------------------------------------
  always_comb begin
    if (!past_valid) assume (i_rst);
    // RAT allocates checkpoint IDs in 0 .. NumCheckpoints - 1 (NumCheckpoints = 12).
    assume (i_trk_ckpt_id < CheckpointIdWidth'(NumCheckpoints));
    assume (i_trk_restore_id < CheckpointIdWidth'(NumCheckpoints));
    // A bounded run restores only checkpoints saved after reset.
    if (!INDUCTION && i_trk_restore) assume (ckpt_saved_q[i_trk_restore_id]);

    // Switches are all off in this target.
    assert (!ZvvmState);
    assert (ZvvmLanded == 3'b000);
    assert (!ZvvmTileEnabled && !ZvvmIntEnabled && !ZvvmBf16Enabled);

    // vec_cfg_unit equivalence and tied-off Zvvm outputs.
    assert (dut_cfg_vill == gold_cfg_vill);
    assert (dut_cfg_vtype == gold_cfg_vtype);
    assert (dut_cfg_rs1_x0 == gold_cfg_rs1_x0);
    assert (dut_cfg_vlmax == gold_cfg_vlmax);
    assert (dut_cfg_vl == gold_cfg_vl);
    assert (!dut_cfg_written && !dut_cfg_bs && !dut_cfg_altfmt_a && !dut_cfg_altfmt_b);

    // Every matrix and tile instruction word must still trap.
    if (vector_matrix_ok(i_insn, 1'b1, 1'b1) || vector_tile_ok(i_insn, 1'b1)) begin
      assert (dec_vec_illegal);
      assert (dec_novec_illegal);
    end

    // Existing arithmetic legality module (with head-deferred crypto group
    // alignment) stays aligned with the package reference.
    assert ((arith_illegal || vector_partial_group(
        opc_e'(i_insn[6:0]), i_leg_vl[1:0], i_leg_vstart[1:0]
    )) == vector_arith_illegal(
        i_leg_vtype, i_insn, VLEN, i_leg_vl, i_leg_vstart
    ));

    // Exported altfmt is zero when ZvvmState is off.
    assert (dut_altfmt == 2'b00);
  end

  // Sequential output checks after initial reset.
  always_ff @(posedge i_clk) begin
    if (past_valid) begin
      // vec_vtype_tracker outputs (payload registers are unreset until valid).
      assert (dut_trk_valid == gold_trk_valid);
      if (dut_trk_valid) begin
        assert (dut_trk_vstart_nz == gold_trk_vstart_nz);
        assert (dut_trk_vtype == gold_trk_vtype);
      end

      // int_muldiv_shim vcfg path outputs and tied-off Zvvm record fields.
      assert (u_dut_shim.vcfg_busy == u_gold_shim.vcfg_busy);
      assert (dut_shim_vcfg_cpl.valid == gold_shim_vcfg_cpl.valid);
      assert (dut_shim_vcfg_rec.valid == gold_shim_vcfg_rec.valid);
      if (dut_shim_vcfg_rec.valid) begin
        assert (dut_shim_vcfg_cpl == gold_shim_vcfg_cpl);
        assert (dut_shim_vcfg_rec.tag == gold_shim_vcfg_rec.tag);
        assert (dut_shim_vcfg_rec.vill == gold_shim_vcfg_rec.vill);
        assert (dut_shim_vcfg_rec.vtype == gold_shim_vcfg_rec.vtype);
        assert (dut_shim_vcfg_rec.rs1_x0 == gold_shim_vcfg_rec.rs1_x0);
        assert (dut_shim_vcfg_rec.vlmax == gold_shim_vcfg_rec.vlmax);
        assert (dut_shim_vcfg_rec.vl == gold_shim_vcfg_rec.vl);
      end
      assert (!dut_shim_vcfg_rec.written && !dut_shim_vcfg_rec.bs &&
              !dut_shim_vcfg_rec.altfmt_a && !dut_shim_vcfg_rec.altfmt_b);

      // csr_file vector outputs and vector CSR readback.
      assert (dut_vl == gold_vl);
      assert (dut_vtype == gold_vtype);
      assert (dut_vstart == gold_vstart);
      assert (dut_vxrm == gold_vxrm);
      assert (dut_vs_off == gold_vs_off);
      assert (dut_altfmt == 2'b00);
      assert (u_dut_csr.vec_read_value == u_gold_csr.vec_read_value);
      assert (u_dut_csr.gen_vector_csrs.vtype_value == u_gold_csr.gen_vector_csrs.vtype_value);

      if (!INDUCTION) begin
        // Bounded check from reset compares full CSR readback and mstatus.
        // o_csr_read_data lags o_csr_read_data_comb by one cycle, so compare
        // it starting one cycle after the initial reset edge.
        assert (dut_csr_rdata_comb == gold_csr_rdata_comb);
        if (past2_valid) assert (dut_csr_rdata == gold_csr_rdata);
        assert (dut_mstatus == gold_mstatus);
      end

      // Reachability witnesses.
      cover (!i_rst && (i_cfg_op == VSETVL) && !dut_cfg_vill);
      cover (!i_rst && (i_cfg_op == VSETVL) && dut_cfg_vill && |i_cfg_vtype[62:57]);
      cover (!i_rst && dut_shim_vcfg_rec.valid);
      cover (!i_rst && i_csr_read_enable && (i_csr_address == CsrVtype) && !dut_vtype[8]);
      cover (!i_rst && vector_matrix_ok(i_insn, 1'b1, 1'b1) && dec_vec_illegal);
      cover (!i_rst && vector_tile_ok(i_insn, 1'b1) && dec_vec_illegal);
    end
  end

  // Induction state pairing for unbounded proofs.
  if (INDUCTION) begin : g_induct
    logic initial_state, first_state;
    initial_state u_initial (.o_initial(initial_state));
    always_ff @(posedge i_clk) first_state <= initial_state;

    always_comb begin
      if (first_state) begin
        // Unreset held registers paired after the initial reset edge.
        assume (u_dut_trk.o_vtype == u_gold_trk.o_vtype);
        assume (u_dut_trk.o_vstart_nonzero == u_gold_trk.o_vstart_nonzero);
        assume (u_dut_shim.gen_vcfg.held_tag_q == u_gold_shim.gen_vcfg.held_q.tag);
        assume (u_dut_shim.gen_vcfg.held_vill_q == u_gold_shim.gen_vcfg.held_q.vill);
        assume (u_dut_shim.gen_vcfg.held_vtype_q == u_gold_shim.gen_vcfg.held_q.vtype);
        assume (u_dut_shim.gen_vcfg.held_rs1_x0_q == u_gold_shim.gen_vcfg.held_q.rs1_x0);
        assume (u_dut_shim.gen_vcfg.held_vlmax_q == u_gold_shim.gen_vcfg.held_q.vlmax);
        assume (u_dut_shim.gen_vcfg.held_vl_q == u_gold_shim.gen_vcfg.held_q.vl);
        assume (u_dut_csr.gen_vector_csrs.vmem_fault_vstart_q ==
                u_gold_csr.gen_vector_csrs.vmem_fault_vstart_q);
      end
      if (!initial_state) begin
        // Cleared registers remain equal on every reachable state.
        assert (u_dut_trk.o_valid == u_gold_trk.o_valid);
        assert (u_dut_trk.start_predicted_q == u_gold_trk.start_predicted_q);
        assert (u_dut_trk.quiet_q == u_gold_trk.quiet_q);
        assert (u_dut_trk.o_vtype == u_gold_trk.o_vtype);
        assert (u_dut_trk.o_vstart_nonzero == u_gold_trk.o_vstart_nonzero);

        assert (u_dut_shim.gen_vcfg.held_valid_q == u_gold_shim.gen_vcfg.held_q.valid);
        assert (u_dut_shim.gen_vcfg.held_tag_q == u_gold_shim.gen_vcfg.held_q.tag);
        assert (u_dut_shim.gen_vcfg.held_vill_q == u_gold_shim.gen_vcfg.held_q.vill);
        assert (u_dut_shim.gen_vcfg.held_vtype_q == u_gold_shim.gen_vcfg.held_q.vtype);
        assert (u_dut_shim.gen_vcfg.held_rs1_x0_q == u_gold_shim.gen_vcfg.held_q.rs1_x0);
        assert (u_dut_shim.gen_vcfg.held_vlmax_q == u_gold_shim.gen_vcfg.held_q.vlmax);
        assert (u_dut_shim.gen_vcfg.held_vl_q == u_gold_shim.gen_vcfg.held_q.vl);

        assert (u_dut_csr.gen_vector_csrs.vstart_q == u_gold_csr.gen_vector_csrs.vstart_q);
        assert (u_dut_csr.gen_vector_csrs.vxsat_q == u_gold_csr.gen_vector_csrs.vxsat_q);
        assert (u_dut_csr.gen_vector_csrs.vxrm_q == u_gold_csr.gen_vector_csrs.vxrm_q);
        assert (u_dut_csr.gen_vector_csrs.vl_q == u_gold_csr.gen_vector_csrs.vl_q);
        assert (u_dut_csr.gen_vector_csrs.vill_q == u_gold_csr.gen_vector_csrs.vill_q);
        assert (u_dut_csr.gen_vector_csrs.vtype_low_q == u_gold_csr.gen_vector_csrs.vtype_low_q);
        assert (u_dut_csr.gen_vector_csrs.vmem_fault_write_q ==
                u_gold_csr.gen_vector_csrs.vmem_fault_write_q);
        assert (u_dut_csr.gen_vector_csrs.vmem_fault_vstart_q ==
                u_gold_csr.gen_vector_csrs.vmem_fault_vstart_q);
        assert (u_dut_csr.mstatus_vs == u_gold_csr.mstatus_vs);
      end
    end

    for (genvar c = 0; c < NumCheckpoints; c++) begin : g_ckpt
      always_comb begin
        if (first_state) assume (u_dut_trk.ckpt_q[c] == u_gold_trk.ckpt_q[c]);
        if (!initial_state) assert (u_dut_trk.ckpt_q[c] == u_gold_trk.ckpt_q[c]);
      end
    end
  end
endmodule
