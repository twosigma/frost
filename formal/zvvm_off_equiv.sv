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
      .o_queue_translation_active  (),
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
  // 5. Decoder bit-exact equivalence vs baseline & vec_arith_legality check
  // -------------------------------------------------------------------------
  instr_op_e dec_vec_op, dec_novec_op, gold_dec_vec_op, gold_dec_novec_op;
  logic dec_vec_illegal, dec_novec_illegal, gold_dec_vec_illegal, gold_dec_novec_illegal;
  instr_decoder #(
      .VLEN  (VLEN),
      .VECTOR(1'b1)
  ) u_dec_vec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_vec_op),
      .o_illegal        (dec_vec_illegal)
  );
  instr_decoder #(
      .VLEN  (VLEN),
      .VECTOR(1'b0)
  ) u_dec_novec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (dec_novec_op),
      .o_illegal        (dec_novec_illegal)
  );
  baseline_instr_decoder #(
      .VECTOR(1'b1)
  ) u_gold_dec_vec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (gold_dec_vec_op),
      .o_illegal        (gold_dec_vec_illegal)
  );
  baseline_instr_decoder #(
      .VECTOR(1'b0)
  ) u_gold_dec_novec (
      .i_instr          (instr_t'(i_insn)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op       (gold_dec_novec_op),
      .o_illegal        (gold_dec_novec_illegal)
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

    assert (!zvvm_state_enabled(1'b1, VLEN));
    assert (ZvvmLanded == 3'b111);
    assert (zvvm_datapaths(1'b1, VLEN) == 3'b000);

    // Full instr_decoder bit-exact equivalence across every arbitrary 32-bit word.
    assert (dec_vec_op == gold_dec_vec_op);
    assert (dec_vec_illegal == gold_dec_vec_illegal);
    assert (dec_novec_op == gold_dec_novec_op);
    assert (dec_novec_illegal == gold_dec_novec_illegal);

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

`ifdef ZVVM_OFF_VHEAD
module zvvm_vhead_probe (
    input logic       base_states_only,
    input logic       st_wait,
    input logic       st_stride,
    input logic       st_decode,
    input logic       st_span0,
    input logic [1:0] span_step_val,
    input logic       stride_span_val
);
endmodule

bind vec_head_mmu zvvm_vhead_probe u_vhead_probe (
    .base_states_only((6'(state_q) <= 6'(HM_PREPARED)) &&
                      (6'(prepared_resume_q) <= 6'(HM_PREPARED))),
    .st_wait(state_q == HM_WAIT),
    .st_stride((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP)),
    .st_decode(state_q == HM_DECODE),
    .st_span0(state_q == HM_SPAN0),
    .span_step_val(span_step),
    .stride_span_val(stride_span)
);

bind ordinary_vec_head_mmu zvvm_vhead_probe u_vhead_probe (
    .base_states_only((6'(state_q) <= 6'(HM_PREPARED)) &&
                      (6'(prepared_resume_q) <= 6'(HM_PREPARED))),
    .st_wait(state_q == HM_WAIT),
    .st_stride((state_q == HM_STRIDE_RD) || (state_q == HM_STRIDE_CAP)),
    .st_decode(state_q == HM_DECODE),
    .st_span0(state_q == HM_SPAN0),
    .span_step_val(span_step),
    .stride_span_val(stride_span)
);

// Compare against ordinary_vec_head_mmu for all inputs with tiles disabled at
// VLEN 128, 256, and 512, or for ordinary instructions with tiles enabled at
// VLEN 128 and 256.
module zvvm_vhead_off_equiv #(
    parameter  int unsigned VLEN        = 256,
    parameter  bit          STRIDE_SPAN = 1'b0,
    parameter  bit          TILE_ON     = 1'b0,
    parameter  bit          INDUCTION   = 1'b0,
    localparam int unsigned XLEN        = riscv_pkg::XLEN,
    localparam int unsigned VlenBytes   = VLEN / 8,
    localparam int unsigned TagW        = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned VmtIdxW     = $clog2(riscv_pkg::VmtDepth),
    localparam int unsigned SegW        = 1 + riscv_pkg::VmtPpnBits + 14
) (
    input logic i_clk,
    input logic i_rst,

    input logic [   TagW-1:0] i_head_tag,
    input logic               i_rob_empty,
    input logic               i_head_safe,
    input logic               i_head_is_vmem,
    input logic [       31:0] i_head_insn,
    input logic [VmtIdxW-1:0] i_head_vmt_idx,
    input logic               i_flush_all,
    input logic               i_fatal_stop,

    input logic            i_commit_valid,
    input logic [TagW-1:0] i_commit_tag,
    input logic            i_commit_exception,

    input logic i_vec_idle,
    input logic i_prepare_enable,
    input logic i_span_admit,
    input logic i_older_vec_store_busy,
    input logic i_vcfg_commit_valid,
    input logic i_vl_trim_pending,
    input logic i_flush_en,
    input logic i_csr_wb_pending,
    input logic i_sq_committed_empty,
    input logic i_int_take_armed,

    input logic [15:0] i_vl,
    input logic [ 8:0] i_vtype,
    input logic [15:0] i_vstart,

    input logic [XLEN-1:0] i_rf_read_data,
    input logic            i_vrf_read_grant,
    input logic [VLEN-1:0] i_vrf_read_data,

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

  // DUT outputs
  logic dut_desc_reserved, gold_desc_reserved;
  logic dut_rf_read_en, gold_rf_read_en;
  logic [4:0] dut_rf_read_addr, gold_rf_read_addr;
  logic dut_vrf_read_req, gold_vrf_read_req;
  logic dut_vrf_read_en, gold_vrf_read_en;
  logic [4:0] dut_vrf_read_addr, gold_vrf_read_addr;
  logic dut_walk_req_valid, gold_walk_req_valid;
  logic [Sv39VpnBits-1:0] dut_walk_vpn, gold_walk_vpn;
  logic dut_vmt_range_valid, gold_vmt_range_valid;
  logic [VmtIdxW-1:0] dut_vmt_range_idx, gold_vmt_range_idx;
  logic [SegW-1:0] dut_vmt_range_seg0, gold_vmt_range_seg0;
  logic [SegW-1:0] dut_vmt_range_seg1, gold_vmt_range_seg1;
  logic dut_zero_vmt_done_valid, gold_zero_vmt_done_valid;
  logic [VmtIdxW-1:0] dut_zero_vmt_done_idx, gold_zero_vmt_done_idx;
  fu_complete_t dut_vhead_complete, gold_vhead_complete;
  logic dut_cdb_done, gold_cdb_done;
  logic [TagW-1:0] dut_cdb_done_tag, gold_cdb_done_tag;
  logic dut_pmu_active, gold_pmu_active;
  logic dut_pmu_wait, gold_pmu_wait;
  logic dut_pmu_run, gold_pmu_run;
  logic dut_vmem_head_shield, gold_vmem_head_shield;
  logic dut_vmem_head_fault, gold_vmem_head_fault;
  logic dut_vmem_fault_vstart_valid, gold_vmem_fault_vstart_valid;
  logic [15:0] dut_vmem_fault_vstart, gold_vmem_fault_vstart;
  logic dut_retire_vload, gold_retire_vload;
  logic dut_retire_vstore, gold_retire_vstore;
  logic dut_vmem_vs_dirty, gold_vmem_vs_dirty;
  logic dut_vl_trim_valid, gold_vl_trim_valid;
  logic [15:0] dut_vl_trim, gold_vl_trim;
  logic dut_desc_valid, gold_desc_valid;
  logic [VmtPpnBits-1:0] dut_desc_ppn0, gold_desc_ppn0;
  logic [VmtPpnBits-1:0] dut_desc_ppn1, gold_desc_ppn1;
  logic [11:0] dut_desc_page_offset, gold_desc_page_offset;
  logic [15:0] dut_desc_first_elem, gold_desc_first_elem;
  logic [15:0] dut_desc_last_elem, gold_desc_last_elem;
  logic [1:0] dut_desc_eew_log2, gold_desc_eew_log2;
  logic dut_desc_run_element, gold_desc_run_element;
  logic dut_desc_run_sector, gold_desc_run_sector;
  logic dut_desc_stride2, gold_desc_stride2;
  logic [VLEN-1:0] dut_desc_active_mask, gold_desc_active_mask;
  logic dut_desc_is_store, gold_desc_is_store;
  logic [4:0] dut_desc_vd_vs3, gold_desc_vd_vs3;
  logic [VmtIdxW-1:0] dut_desc_vmt_idx, gold_desc_vmt_idx;
  logic dut_desc_free_vmt_on_done, gold_desc_free_vmt_on_done;
  logic [SegW-1:0] dut_desc_seg0, gold_desc_seg0;
  logic [SegW-1:0] dut_desc_seg1, gold_desc_seg1;
  logic dut_unc_bus_hold, gold_unc_bus_hold;
  logic dut_unc_req_valid, gold_unc_req_valid;
  logic dut_unc_req_write, gold_unc_req_write;
  logic [PhysAddrBits-1:0] dut_unc_req_addr, gold_unc_req_addr;
  mem_size_e dut_unc_req_size, gold_unc_req_size;
  logic dut_unc_req_pbmt, gold_unc_req_pbmt;
  logic [MemDataBits-1:0] dut_unc_req_wdata, gold_unc_req_wdata;
  logic [MemStrbBits-1:0] dut_unc_req_wstrb, gold_unc_req_wstrb;
  logic dut_vrf_write_en, gold_vrf_write_en;
  logic [4:0] dut_vrf_write_addr, gold_vrf_write_addr;
  logic [VLEN-1:0] dut_vrf_write_data, gold_vrf_write_data;
  logic [VlenBytes-1:0] dut_vrf_write_be, gold_vrf_write_be;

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
      .o_desc_reserved          (dut_desc_reserved),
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
      .o_rf_read_en             (dut_rf_read_en),
      .o_rf_read_addr           (dut_rf_read_addr),
      .i_rf_read_data           (i_rf_read_data),
      .o_vrf_read_req           (dut_vrf_read_req),
      .i_vrf_read_grant         (i_vrf_read_grant),
      .o_vrf_read_en            (dut_vrf_read_en),
      .o_vrf_read_addr          (dut_vrf_read_addr),
      .i_vrf_read_data          (i_vrf_read_data),
      .i_translate              (i_translate),
      .i_eff_priv_u             (i_eff_priv_u),
      .i_sum                    (i_sum),
      .i_mxr                    (i_mxr),
      .i_pm_mode                (i_pm_mode),
      .i_tlb_invalidate         (i_tlb_invalidate),
      .o_walk_req_valid         (dut_walk_req_valid),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (dut_walk_vpn),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (dut_vmt_range_valid),
      .o_vmt_range_idx          (dut_vmt_range_idx),
      .o_vmt_range_seg0         (dut_vmt_range_seg0),
      .o_vmt_range_seg1         (dut_vmt_range_seg1),
      .o_zero_vmt_done_valid    (dut_zero_vmt_done_valid),
      .o_zero_vmt_done_idx      (dut_zero_vmt_done_idx),
      .i_grant                  (i_grant),
      .o_vhead_complete         (dut_vhead_complete),
      .o_cdb_done               (dut_cdb_done),
      .o_cdb_done_tag           (dut_cdb_done_tag),
      .o_pmu_active             (dut_pmu_active),
      .o_pmu_wait               (dut_pmu_wait),
      .o_pmu_run                (dut_pmu_run),
      .o_vmem_head_shield       (dut_vmem_head_shield),
      .o_vmem_head_fault        (dut_vmem_head_fault),
      .o_vmem_fault_vstart_valid(dut_vmem_fault_vstart_valid),
      .o_vmem_fault_vstart      (dut_vmem_fault_vstart),
      .o_retire_vload           (dut_retire_vload),
      .o_retire_vstore          (dut_retire_vstore),
      .o_vmem_vs_dirty          (dut_vmem_vs_dirty),
      .o_vl_trim_valid          (dut_vl_trim_valid),
      .o_vl_trim                (dut_vl_trim),
      .o_desc_valid             (dut_desc_valid),
      .o_desc_ppn0              (dut_desc_ppn0),
      .o_desc_ppn1              (dut_desc_ppn1),
      .o_desc_page_offset       (dut_desc_page_offset),
      .o_desc_first_elem        (dut_desc_first_elem),
      .o_desc_last_elem         (dut_desc_last_elem),
      .o_desc_eew_log2          (dut_desc_eew_log2),
      .o_desc_run_element       (dut_desc_run_element),
      .o_desc_run_sector        (dut_desc_run_sector),
      .o_desc_stride2           (dut_desc_stride2),
      .o_desc_active_mask       (dut_desc_active_mask),
      .o_desc_is_store          (dut_desc_is_store),
      .o_desc_vd_vs3            (dut_desc_vd_vs3),
      .o_desc_vmt_idx           (dut_desc_vmt_idx),
      .o_desc_free_vmt_on_done  (dut_desc_free_vmt_on_done),
      .o_desc_seg0              (dut_desc_seg0),
      .o_desc_seg1              (dut_desc_seg1),
      .i_vmu_done               (i_vmu_done),
      .i_vmu_fatal              (i_vmu_fatal),
      .i_vmu_run_error          (i_vmu_run_error),
      .i_vmu_run_error_upper    (i_vmu_run_error_upper),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (dut_unc_bus_hold),
      .o_unc_req_valid          (dut_unc_req_valid),
      .o_unc_req_write          (dut_unc_req_write),
      .o_unc_req_addr           (dut_unc_req_addr),
      .o_unc_req_size           (dut_unc_req_size),
      .o_unc_req_pbmt           (dut_unc_req_pbmt),
      .o_unc_req_wdata          (dut_unc_req_wdata),
      .o_unc_req_wstrb          (dut_unc_req_wstrb),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (dut_vrf_write_en),
      .o_vrf_write_addr         (dut_vrf_write_addr),
      .o_vrf_write_data         (dut_vrf_write_data),
      .o_vrf_write_be           (dut_vrf_write_be)
  );

  ordinary_vec_head_mmu #(
      .VLEN       (VLEN),
      .STRIDE_SPAN(STRIDE_SPAN)
  ) u_gold (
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
      .o_desc_reserved          (gold_desc_reserved),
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
      .o_rf_read_en             (gold_rf_read_en),
      .o_rf_read_addr           (gold_rf_read_addr),
      .i_rf_read_data           (i_rf_read_data),
      .o_vrf_read_req           (gold_vrf_read_req),
      .i_vrf_read_grant         (i_vrf_read_grant),
      .o_vrf_read_en            (gold_vrf_read_en),
      .o_vrf_read_addr          (gold_vrf_read_addr),
      .i_vrf_read_data          (i_vrf_read_data),
      .i_translate              (i_translate),
      .i_eff_priv_u             (i_eff_priv_u),
      .i_sum                    (i_sum),
      .i_mxr                    (i_mxr),
      .i_pm_mode                (i_pm_mode),
      .i_tlb_invalidate         (i_tlb_invalidate),
      .o_walk_req_valid         (gold_walk_req_valid),
      .i_walk_req_ready         (i_walk_req_ready),
      .o_walk_vpn               (gold_walk_vpn),
      .i_walk_resp_valid        (i_walk_resp_valid),
      .i_walk_resp              (i_walk_resp),
      .o_vmt_range_valid        (gold_vmt_range_valid),
      .o_vmt_range_idx          (gold_vmt_range_idx),
      .o_vmt_range_seg0         (gold_vmt_range_seg0),
      .o_vmt_range_seg1         (gold_vmt_range_seg1),
      .o_zero_vmt_done_valid    (gold_zero_vmt_done_valid),
      .o_zero_vmt_done_idx      (gold_zero_vmt_done_idx),
      .i_grant                  (i_grant),
      .o_vhead_complete         (gold_vhead_complete),
      .o_cdb_done               (gold_cdb_done),
      .o_cdb_done_tag           (gold_cdb_done_tag),
      .o_pmu_active             (gold_pmu_active),
      .o_pmu_wait               (gold_pmu_wait),
      .o_pmu_run                (gold_pmu_run),
      .o_vmem_head_shield       (gold_vmem_head_shield),
      .o_vmem_head_fault        (gold_vmem_head_fault),
      .o_vmem_fault_vstart_valid(gold_vmem_fault_vstart_valid),
      .o_vmem_fault_vstart      (gold_vmem_fault_vstart),
      .o_retire_vload           (gold_retire_vload),
      .o_retire_vstore          (gold_retire_vstore),
      .o_vmem_vs_dirty          (gold_vmem_vs_dirty),
      .o_vl_trim_valid          (gold_vl_trim_valid),
      .o_vl_trim                (gold_vl_trim),
      .o_desc_valid             (gold_desc_valid),
      .o_desc_ppn0              (gold_desc_ppn0),
      .o_desc_ppn1              (gold_desc_ppn1),
      .o_desc_page_offset       (gold_desc_page_offset),
      .o_desc_first_elem        (gold_desc_first_elem),
      .o_desc_last_elem         (gold_desc_last_elem),
      .o_desc_eew_log2          (gold_desc_eew_log2),
      .o_desc_run_element       (gold_desc_run_element),
      .o_desc_run_sector        (gold_desc_run_sector),
      .o_desc_stride2           (gold_desc_stride2),
      .o_desc_active_mask       (gold_desc_active_mask),
      .o_desc_is_store          (gold_desc_is_store),
      .o_desc_vd_vs3            (gold_desc_vd_vs3),
      .o_desc_vmt_idx           (gold_desc_vmt_idx),
      .o_desc_free_vmt_on_done  (gold_desc_free_vmt_on_done),
      .o_desc_seg0              (gold_desc_seg0),
      .o_desc_seg1              (gold_desc_seg1),
      .i_vmu_done               (i_vmu_done),
      .i_vmu_fatal              (i_vmu_fatal),
      .i_vmu_run_error          (i_vmu_run_error),
      .i_vmu_run_error_upper    (i_vmu_run_error_upper),
      .i_unc_port_ready         (i_unc_port_ready),
      .o_unc_bus_hold           (gold_unc_bus_hold),
      .o_unc_req_valid          (gold_unc_req_valid),
      .o_unc_req_write          (gold_unc_req_write),
      .o_unc_req_addr           (gold_unc_req_addr),
      .o_unc_req_size           (gold_unc_req_size),
      .o_unc_req_pbmt           (gold_unc_req_pbmt),
      .o_unc_req_wdata          (gold_unc_req_wdata),
      .o_unc_req_wstrb          (gold_unc_req_wstrb),
      .i_unc_resp_valid         (i_unc_resp_valid),
      .i_unc_resp_data          (i_unc_resp_data),
      .i_unc_resp_error         (i_unc_resp_error),
      .o_vrf_write_en           (gold_vrf_write_en),
      .o_vrf_write_addr         (gold_vrf_write_addr),
      .o_vrf_write_data         (gold_vrf_write_data),
      .o_vrf_write_be           (gold_vrf_write_be)
  );

  // Use the frozen state encodings. HM_PREPARED resumes the saved state.
  // Induction must establish the span arithmetic, run ownership and sector
  // constraints used when reordering the address logic for tile support.
  logic [5:0] st;
  assign st = (6'(u_gold.state_q) == 6'd49) ? 6'(u_gold.prepared_resume_q) : 6'(u_gold.state_q);
  logic on_inv;
  assign on_inv =
      ((st != 6'd2) || (64'(u_dut.span_offset) ==
          ((64'(u_dut.dec_span_last) << u_dut.span_step) | u_dut.operand_byte_mask))) &&
      (!(((st >= 6'd33) && (st <= 6'd37)) || ((st >= 6'd43) && (st <= 6'd46)) ||
         (u_gold.run_q && (((st >= 6'd11) && (st <= 6'd16)) || (st == 6'd47) || (st == 6'd48)))) ||
       (u_gold.run_sector_q && !((st >= 6'd43) && (st <= 6'd46))) ||
       (u_gold.run_next_addr_q == (u_gold.run_addr_q + u_gold.stride_q))) &&
      (!((st >= 6'd43) && (st <= 6'd46)) || !u_gold.run_sector_q) &&
      (!((st >= 6'd31) && (st <= 6'd46)) || u_gold.run_q) &&
      (!((st >= 6'd5) && (st <= 6'd10)) || !u_gold.run_q) &&
      (!((st == 6'd33) || (st == 6'd34) ||
         (u_gold.run_q && (((st >= 6'd11) && (st <= 6'd16)) || (st == 6'd47) ||
          (st == 6'd48)))) || !u_gold.run_sector_q) &&
      (!((st >= 6'd35) && (st <= 6'd37)) || !u_gold.run_sector_q ||
       (u_gold.p0_cached_q && !u_gold.has_p1_q)) &&
      (!(((st >= 6'd33) && (st <= 6'd37)) || ((st >= 6'd43) && (st <= 6'd46)) ||
         (u_gold.run_q && (((st >= 6'd11) && (st <= 6'd16)) || (st == 6'd47) || (st == 6'd48)))) ||
       (u_gold.field_q <= u_gold.nf_q)) &&
      (!(((st >= 6'd33) && (st <= 6'd37)) || ((st >= 6'd43) && (st <= 6'd46)) ||
         (u_gold.run_q && (((st >= 6'd11) && (st <= 6'd16)) ||
          (st == 6'd47) || (st == 6'd48)))) ||
       (!u_gold.run_sector_q && !u_gold.sector_candidate_q) ||
       ((u_gold.nf_q == 3'd0) && !u_gold.idx_q && !u_gold.is_store_q)) &&
      ((6'(u_gold.state_q) != 6'd49) || (6'(u_gold.prepared_resume_q) == 6'd20) ||
       (6'(u_gold.prepared_resume_q) == 6'd24) || (6'(u_gold.prepared_resume_q) == 6'd17) ||
       (6'(u_gold.prepared_resume_q) == 6'd31));

  // The data array can capture a walk reply on the reset edge. A lookup
  // only matches a valid entry. A saved result only supplies a translation
  // on a hit. Compare the enables unconditionally and each live payload.
  logic [3:0] entry_eq;
  logic [1:0] result_eq;
  for (genvar s = 0; s < 4; s++) begin : gen_entry_eq
    assign entry_eq[s] = !u_dut.u_page_reuse.ent_valid_q[s] ||
        ((u_dut.u_page_reuse.ent_vpn_q[s] == u_gold.u_page_reuse.ent_vpn_q[s]) &&
         (u_dut.u_page_reuse.ent_data_q[s] == u_gold.u_page_reuse.ent_data_q[s]));
  end
  for (genvar p = 0; p < 2; p++) begin : gen_result_eq
    assign result_eq[p] = !u_dut.u_page_reuse.res_hit_q[p] ||
        (u_dut.u_page_reuse.res_data_q[p] == u_gold.u_page_reuse.res_data_q[p]);
  end
  always_ff @(posedge i_clk) begin
    if (past_valid && $past(i_rst)) begin
      assert (u_dut.u_page_reuse.ent_valid_q == '0 && u_gold.u_page_reuse.ent_valid_q == '0);
      assert (u_dut.u_page_reuse.res_hit_q == '0 && u_gold.u_page_reuse.res_hit_q == '0);
    end
  end

  // With tiles enabled, page-one
  // masks only feed HM_P1_SPAN0/1 and cand_p1_q only feeds HM_SPAN2
  // when that span reaches a second page.
  logic state_eq;
  assign state_eq =
      (6'(u_dut.state_q) == 6'(u_gold.state_q)) &&
      (6'(u_dut.prepared_resume_q) == 6'(u_gold.prepared_resume_q)) &&
      (u_dut.preparing_q == u_gold.preparing_q) &&
      (u_dut.walk_safe_q == u_gold.walk_safe_q) &&
      (u_dut.prepare_epoch_q == u_gold.prepare_epoch_q) &&
      (u_dut.walk_epoch_q == u_gold.walk_epoch_q) &&
      (u_dut.walk_owner_pending_q == u_gold.walk_owner_pending_q) &&
      (u_dut.walk_owner_usable_q == u_gold.walk_owner_usable_q) &&
      (u_dut.walk_owner_vpn_q == u_gold.walk_owner_vpn_q) &&
      (u_dut.wait_q == u_gold.wait_q) &&
      (u_dut.tag_q == u_gold.tag_q) &&
      (u_dut.insn_q == u_gold.insn_q) &&
      (u_dut.vmt_idx_q == u_gold.vmt_idx_q) &&
      (u_dut.vl_q == u_gold.vl_q) &&
      (u_dut.vstart_q == u_gold.vstart_q) &&
      (u_dut.vtype_q == u_gold.vtype_q) &&
      (u_dut.translate_q == u_gold.translate_q) &&
      (u_dut.eff_priv_u_q == u_gold.eff_priv_u_q) &&
      (u_dut.sum_q == u_gold.sum_q) &&
      (u_dut.mxr_q == u_gold.mxr_q) &&
      (u_dut.pm_mode_q == u_gold.pm_mode_q) &&
      (u_dut.rs1_q == u_gold.rs1_q) &&
      (u_dut.run_q == u_gold.run_q) &&
      (u_dut.run_started_q == u_gold.run_started_q) &&
      (u_dut.idx_q == u_gold.idx_q) &&
      (u_dut.vs2_q == u_gold.vs2_q) &&
      (u_dut.ieew_log2_q == u_gold.ieew_log2_q) &&
      (u_dut.nf_q == u_gold.nf_q) &&
      (u_dut.field_q == u_gold.field_q) &&
      (u_dut.field_vd_q == u_gold.field_vd_q) &&
      (u_dut.field_off_q == u_gold.field_off_q) &&
      (u_dut.ff_q == u_gold.ff_q) &&
      (u_dut.trim_q == u_gold.trim_q) &&
      (u_dut.trim_vl_q == u_gold.trim_vl_q) &&
      (u_dut.emul_regs_log2_q == u_gold.emul_regs_log2_q) &&
      (u_dut.seg_last_q == u_gold.seg_last_q) &&
      (u_dut.run_elem_q == u_gold.run_elem_q) &&
      (u_dut.run_addr_q == u_gold.run_addr_q) &&
      (u_dut.stride_q == u_gold.stride_q) &&
      (u_dut.run_sector_q == u_gold.run_sector_q) &&
      (u_dut.run_stride2_q == u_gold.run_stride2_q) &&
      (u_dut.sector_candidate_q == u_gold.sector_candidate_q) &&
      (u_dut.sector_last_q == u_gold.sector_last_q) &&
      (u_dut.run_last_q == u_gold.run_last_q) &&
      (u_dut.sector_next_addr_q == u_gold.sector_next_addr_q) &&
      (u_dut.run_next_addr_q == u_gold.run_next_addr_q) &&
      (u_dut.idx_vrf_q == u_gold.idx_vrf_q) &&
      (u_dut.idx_group_q == u_gold.idx_group_q) &&
      (u_dut.idx_vrf_cap_q == u_gold.idx_vrf_cap_q) &&
      (u_dut.vs_dirty_q == u_gold.vs_dirty_q) &&
      (u_dut.is_store_q == u_gold.is_store_q) &&
      (u_dut.is_whole_q == u_gold.is_whole_q) &&
      (u_dut.is_mask_q == u_gold.is_mask_q) &&
      (u_dut.vm_q == u_gold.vm_q) &&
      (u_dut.vd_vs3_q == u_gold.vd_vs3_q) &&
      (u_dut.eew_log2_q == u_gold.eew_log2_q) &&
      (u_dut.evl_q == u_gold.evl_q) &&
      (u_dut.active_mask_q == u_gold.active_mask_q) &&
      (u_dut.zero_active_q == u_gold.zero_active_q) &&
      (u_dut.grp_lo_any_q == u_gold.grp_lo_any_q) &&
      (u_dut.grp_hi_any_q == u_gold.grp_hi_any_q) &&
      (u_dut.grp_lo_idx_q == u_gold.grp_lo_idx_q) &&
      (u_dut.grp_hi_idx_q == u_gold.grp_hi_idx_q) &&
      ((TILE_ON && ((st != 6'd7) && (st != 6'd8))) || (u_dut.p1_mask_q == u_gold.p1_mask_q)) &&
      ((TILE_ON && ((st != 6'd7) && (st != 6'd8))) ||
       (u_dut.p0_only_mask_q == u_gold.p0_only_mask_q)) &&
      (u_dut.first_p0_elem_q == u_gold.first_p0_elem_q) &&
      (u_dut.last_active_elem_q == u_gold.last_active_elem_q) &&
      (u_dut.first_p1_elem_q == u_gold.first_p1_elem_q) &&
      (u_dut.last_p0_only_elem_q == u_gold.last_p0_only_elem_q) &&
      (u_dut.has_p1_q == u_gold.has_p1_q) &&
      (u_dut.has_p0_only_elems_q == u_gold.has_p0_only_elems_q) &&
      (u_dut.va_first_q == u_gold.va_first_q) &&
      (u_dut.va_last_end_q == u_gold.va_last_end_q) &&
      (u_dut.va_first_p1_q == u_gold.va_first_p1_q) &&
      (u_dut.va_last_p0_only_end_q == u_gold.va_last_p0_only_end_q) &&
      (u_dut.p1_tval_q == u_gold.p1_tval_q) &&
      (u_dut.walk_vpn_q == u_gold.walk_vpn_q) &&
      (u_dut.walk_reissue_q == u_gold.walk_reissue_q) &&
      (u_dut.xlate_stale_q == u_gold.xlate_stale_q) &&
      (2'(u_dut.walk_eval_kind_q) == 2'(u_gold.walk_eval_kind_q)) &&
      (u_dut.ppn0_q == u_gold.ppn0_q) &&
      (u_dut.ppn1_q == u_gold.ppn1_q) &&
      (u_dut.p0_cached_q == u_gold.p0_cached_q) &&
      (u_dut.p1_cached_q == u_gold.p1_cached_q) &&
      (u_dut.p0_pbmt_q == u_gold.p0_pbmt_q) &&
      (u_dut.p1_pbmt_q == u_gold.p1_pbmt_q) &&
      (u_dut.seg0_q == u_gold.seg0_q) &&
      (u_dut.seg1_q == u_gold.seg1_q) &&
      (u_dut.unc_bus_hold_q == u_gold.unc_bus_hold_q) &&
      (u_dut.unc_req_q == u_gold.unc_req_q) &&
      (u_dut.unc_is_store_q == u_gold.unc_is_store_q) &&
      (u_dut.unc_addr_q == u_gold.unc_addr_q) &&
      (u_dut.unc_pbmt_q == u_gold.unc_pbmt_q) &&
      (u_dut.unc_size_q == u_gold.unc_size_q) &&
      (u_dut.unc_wdata_q == u_gold.unc_wdata_q) &&
      (u_dut.unc_wstrb_q == u_gold.unc_wstrb_q) &&
      (u_dut.unc_rdata_q == u_gold.unc_rdata_q) &&
      (u_dut.fault_cause_q == u_gold.fault_cause_q) &&
      (u_dut.fault_tval_q == u_gold.fault_tval_q) &&
      (u_dut.fault_vstart_en_q == u_gold.fault_vstart_en_q) &&
      (u_dut.fault_vstart_q == u_gold.fault_vstart_q) &&
      (u_dut.shield_q == u_gold.shield_q) &&
      (u_dut.fault_pending_q == u_gold.fault_pending_q) &&
      (u_dut.zero_vmt_done_valid_q == u_gold.zero_vmt_done_valid_q) &&
      (u_dut.zero_vmt_done_idx_q == u_gold.zero_vmt_done_idx_q) &&
      (u_dut.vrf_read_d1_q == u_gold.vrf_read_d1_q) &&
      (u_dut.decode_valid_q == u_gold.decode_valid_q) &&
      (u_dut.decode_insn_q[0] == u_gold.decode_insn_q[0]) &&
      (u_dut.decode_insn_q[1] == u_gold.decode_insn_q[1]) &&
      (u_dut.decode_vtype_q[0] == u_gold.decode_vtype_q[0]) &&
      (u_dut.decode_vtype_q[1] == u_gold.decode_vtype_q[1]) &&
      (u_dut.decode_desc_q[0] == u_gold.decode_desc_q[0]) &&
      (u_dut.decode_desc_q[1] == u_gold.decode_desc_q[1]) &&
      (u_dut.cached_decode_q == u_gold.cached_decode_q) &&
      (u_dut.checked_span_q == u_gold.checked_span_q) &&
      (u_dut.span_eew_q == u_gold.span_eew_q) &&
      (u_dut.span_p1_q == u_gold.span_p1_q) &&
      ((TILE_ON && ((st != 6'd6) || !u_gold.span_has_p1)) ||
       (u_dut.cand_p1_q == u_gold.cand_p1_q)) &&
      (u_dut.head_matches_q == u_gold.head_matches_q) &&
      (u_dut.head_vmem_q == u_gold.head_vmem_q) &&
      (u_dut.flush_q == u_gold.flush_q) &&
      (u_dut.fatal_q == u_gold.fatal_q) &&
      (u_dut.head_tag_q == u_gold.head_tag_q) &&
      (u_dut.head_insn_q == u_gold.head_insn_q) &&
      (u_dut.head_vmt_idx_q == u_gold.head_vmt_idx_q) &&
      (u_dut.cdb_accepted_q == u_gold.cdb_accepted_q) &&
      (u_dut.rf_read_addr_q == u_gold.rf_read_addr_q) &&
      (u_dut.u_page_reuse.ent_valid_q == u_gold.u_page_reuse.ent_valid_q) &&
      (&entry_eq) &&
      (u_dut.u_page_reuse.victim_q == u_gold.u_page_reuse.victim_q) &&
      (u_dut.u_page_reuse.res_hit_q == u_gold.u_page_reuse.res_hit_q) &&
      (&result_eq);

  logic stride_state_eq;
  assign stride_state_eq =
      (u_dut.u_vhead_probe.span_step_val == u_gold.u_vhead_probe.span_step_val) &&
      (u_dut.u_vhead_probe.stride_span_val == u_gold.u_vhead_probe.stride_span_val);

  logic outputs_eq;
  assign outputs_eq =
      (dut_desc_reserved == gold_desc_reserved) &&
      (dut_rf_read_en == gold_rf_read_en) &&
      (dut_rf_read_addr == gold_rf_read_addr) &&
      (dut_vrf_read_req == gold_vrf_read_req) &&
      (dut_vrf_read_en == gold_vrf_read_en) &&
      (dut_vrf_read_addr == gold_vrf_read_addr) &&
      (dut_walk_req_valid == gold_walk_req_valid) &&
      (dut_walk_vpn == gold_walk_vpn) &&
      (dut_vmt_range_valid == gold_vmt_range_valid) &&
      (dut_vmt_range_idx == gold_vmt_range_idx) &&
      (dut_vmt_range_seg0 == gold_vmt_range_seg0) &&
      (dut_vmt_range_seg1 == gold_vmt_range_seg1) &&
      (dut_zero_vmt_done_valid == gold_zero_vmt_done_valid) &&
      (dut_zero_vmt_done_idx == gold_zero_vmt_done_idx) &&
      (dut_vhead_complete == gold_vhead_complete) &&
      (dut_cdb_done == gold_cdb_done) &&
      (dut_cdb_done_tag == gold_cdb_done_tag) &&
      (dut_pmu_active == gold_pmu_active) &&
      (dut_pmu_wait == gold_pmu_wait) &&
      (dut_pmu_run == gold_pmu_run) &&
      (dut_vmem_head_shield == gold_vmem_head_shield) &&
      (dut_vmem_head_fault == gold_vmem_head_fault) &&
      (dut_vmem_fault_vstart_valid == gold_vmem_fault_vstart_valid) &&
      (dut_vmem_fault_vstart == gold_vmem_fault_vstart) &&
      (dut_retire_vload == gold_retire_vload) &&
      (dut_retire_vstore == gold_retire_vstore) &&
      (dut_vmem_vs_dirty == gold_vmem_vs_dirty) &&
      (dut_vl_trim_valid == gold_vl_trim_valid) &&
      (dut_vl_trim == gold_vl_trim) &&
      (dut_desc_valid == gold_desc_valid) &&
      (dut_desc_ppn0 == gold_desc_ppn0) &&
      (dut_desc_ppn1 == gold_desc_ppn1) &&
      (dut_desc_page_offset == gold_desc_page_offset) &&
      (dut_desc_first_elem == gold_desc_first_elem) &&
      (dut_desc_last_elem == gold_desc_last_elem) &&
      (dut_desc_eew_log2 == gold_desc_eew_log2) &&
      (dut_desc_run_element == gold_desc_run_element) &&
      (dut_desc_run_sector == gold_desc_run_sector) &&
      (dut_desc_stride2 == gold_desc_stride2) &&
      (dut_desc_active_mask == gold_desc_active_mask) &&
      (dut_desc_is_store == gold_desc_is_store) &&
      (dut_desc_vd_vs3 == gold_desc_vd_vs3) &&
      (dut_desc_vmt_idx == gold_desc_vmt_idx) &&
      (dut_desc_free_vmt_on_done == gold_desc_free_vmt_on_done) &&
      (dut_desc_seg0 == gold_desc_seg0) &&
      (dut_desc_seg1 == gold_desc_seg1) &&
      (dut_unc_bus_hold == gold_unc_bus_hold) &&
      (dut_unc_req_valid == gold_unc_req_valid) &&
      (dut_unc_req_write == gold_unc_req_write) &&
      (dut_unc_req_addr == gold_unc_req_addr) &&
      (dut_unc_req_size == gold_unc_req_size) &&
      (dut_unc_req_pbmt == gold_unc_req_pbmt) &&
      (dut_unc_req_wdata == gold_unc_req_wdata) &&
      (dut_unc_req_wstrb == gold_unc_req_wstrb) &&
      (dut_vrf_write_en == gold_vrf_write_en) &&
      (dut_vrf_write_addr == gold_vrf_write_addr) &&
      (dut_vrf_write_data == gold_vrf_write_data) &&
      (dut_vrf_write_be == gold_vrf_write_be);

  logic base_states_only;
  // The instruction and its tile bit are unreset. Require the ordinary
  // decode only in the two states that consume the captured fields.
  assign base_states_only = u_dut.u_vhead_probe.base_states_only && (!TILE_ON || (on_inv &&
      !u_dut.tile_mode && !u_dut.tile_span_ok &&
      (!(u_dut.u_vhead_probe.st_wait || u_dut.u_vhead_probe.st_decode) ||
       (!u_dut.dec_tile && !vector_tile_ok(
      u_dut.insn_q, 1'b1
  ))) && (!u_dut.u_vhead_probe.st_stride || (u_dut.insn_q[27:26] == 2'b10)) && !vector_tile_ok(
      u_dut.head_insn_q, 1'b1
  ) && (!u_dut.decode_valid_q[0] || !vector_tile_ok(
      u_dut.decode_insn_q[0], 1'b1
  )) && (!u_dut.decode_valid_q[1] || !vector_tile_ok(
      u_dut.decode_insn_q[1], 1'b1
  ))));

  always_comb begin
    if (!past_valid) assume (i_rst);
    if (TILE_ON) begin
      assert (zvvm_state_enabled(1'b1, VLEN) && ((zvvm_datapaths(1'b1, VLEN) & 3'b001) != 0));
      assume (!vector_tile_ok(i_head_insn, 1'b1));
    end else begin
      assert (!zvvm_state_enabled(
          1'b1, VLEN
      ) && (zvvm_datapaths(
          1'b1, VLEN
      ) == 3'b000) && (ZvvmLanded == 3'b111));
      assert (!u_dut.head_is_tile && !u_dut.prepare_tile && !u_dut.dec_tile);
      assert (!u_dut.tile_mode && !u_dut.tile_trans && !u_dut.tile_span_ok);
      assert ((u_dut.tile_desc_elem == '0) && (u_dut.tile_next_addr == '0));
    end
  end

  if (INDUCTION) begin : g_vhead_induct
    logic initial_state;
    initial_state u_initial (.o_initial(initial_state));

    always_comb begin
      // Pair unreset flops before the reset edge. The first post-reset
      // state is an obligation of the base case, including STRIDE_SPAN.
      if (initial_state) begin
        assume (state_eq && stride_state_eq && base_states_only);
      end
      if (!initial_state) begin
        assert (state_eq && stride_state_eq && base_states_only);
        assert (outputs_eq);
      end
    end
  end else begin : g_vhead_bmc
    // Pair unreset datapath flops on the initial reset cycle so BMC compares
    // identical power-on state across u_dut and u_gold (matching g_vhead_induct).
    always_comb begin
      if (!past_valid) assume (state_eq && stride_state_eq && base_states_only);
    end
    always_ff @(posedge i_clk) begin
      if (past_valid) begin
        assert (state_eq && stride_state_eq && base_states_only);
        assert (outputs_eq);
        cover (!i_rst && u_dut.u_vhead_probe.st_decode);
        cover (!i_rst && u_dut.u_vhead_probe.st_span0);
        cover (!i_rst && vector_tile_ok(u_dut.insn_q, 1'b1) && u_dut.u_vhead_probe.st_decode);
      end
    end
  end
  // Unconditional cover for prove tasks (where g_vhead_bmc is inactive).
  always_ff @(posedge i_clk) begin
    if (past_valid) begin
      cover (!i_rst && u_dut.u_vhead_probe.st_wait);
    end
  end
endmodule
`endif
