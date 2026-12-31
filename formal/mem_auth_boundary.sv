/*
 *    Copyright (c) 2026 John Goodacre.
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

// RVY: an access its authority refuses at MEM_RS issue enters the memory
// pipeline only as a fault: it reaches the data MMU and the queues marked
// refused. This harness instantiates the production tomasulo_wrapper with its
// child modules blackboxed (keeping coherent_store_pm_select and
// coherent_store_pma live) and checks the actual outputs feeding the store
// queue, load queue, ROB store-completion port, and data MMU in both purecap
// and Zyhybrid builds and across DDR sizes. tests/test_mem_auth_boundary.py
// checks that tomasulo_wrapper binds these checked signals directly to u_sq,
// u_lq, u_dmmu, and u_rob, and that cap_region_denied matches dmmu.sv.
//
// Assumptions (explicit):
//  * a_mem_rs_issue_valid / a_mem_rs_next_issue_valid /
//    a_mem_rs_next_issue_needs_lq: u_mem_rs drives o_issue.valid from
//    stage2_valid (mem_rs_issue_staged) and i_fu_ready (mem_rs_fu_ready),
//    and drives o_next_issue_valid / o_next_issue_needs_lq from stage2
//    (reservation_station.sv). The wrapper gate onto o_mem_rs_issue.valid
//    is asserted (p_wrapper_issue_gate), not assumed.
//  * a_mem_rs_bounds_pending: The boundary assumes the bounds request matches
//    src1. The station proof establishes this after the first payload load. A
//    staged packet after reset satisfies that condition. Guarded by
//    mem_rs_issue_staged here.
//  * Operand hold while !mem_rs_fu_ready_base is not composed here with
//    u_mem_rs: when decoded_q rises on a bare finite-bounds check, u_mem_rs
//    holds the issuing operands across the wait cycle so the registered
//    previous-cycle range verdict describes the issuing access (checked by
//    verif/cocotb_tests/tomasulo/tomasulo_wrapper/test_tomasulo_wrapper.py,
//    including test_rvy_integer_ddc_wait, and simulation p_authority_exact).
//  * Under translation, dmmu's proved guarantee p_rvy_refused_leaves_as_fault
//    (formal/mmu_rvy.sby) is guarded via f_dmmu_contract.
//  * In Zyhybrid integer pointer mode, i_rvy_ddc_acc has consistent base/top
//    candidates and infinite flag (produced by yaccess_decode in rvy_csr_caps).
module mem_auth_boundary #(
    parameter bit LOW_RAM_CAPS = 1'b1
) (
    input logic i_clk,
    input logic i_rst_n,
    input logic i_translation_active,
    input logic i_trap_misaligned_accesses,
    input logic i_flush_all,
    input logic i_flush_en,
    input logic i_flush_after_head_commit,
    input logic i_early_recovery_flush,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input riscv_pkg::pm_mode_t i_mmu_pm_mode,
    input logic i_mem_rs_fu_ready,
    input logic i_backend_recovery_hold,
    input logic [riscv_pkg::XLEN-1:0] f_pa,
    input logic f_cap_atomic,
    input logic f_low_ram_caps
`ifdef FROST_RVY_HYBRID
    , input logic i_rvy_int_mode
    , input logic [63:0] f_ddc_base
    , input logic [64:0] f_ddc_top
    , input logic f_ddc_ok
    , input logic f_ddc_r
    , input logic f_ddc_w
    , input riscv_pkg::yauth_t i_rvy_ddc_yauth
`endif
);
`ifdef FROST_RVY_HYBRID
  riscv_pkg::yacc_t f_ddc_acc;
  always_comb begin
    f_ddc_acc.top        = f_ddc_top;
    f_ddc_acc.base       = f_ddc_base;
    f_ddc_acc.cand.top1  = f_ddc_top;
    f_ddc_acc.cand.top0  = f_ddc_top;
    f_ddc_acc.cand.base1 = f_ddc_base;
    f_ddc_acc.cand.base0 = f_ddc_base;
    f_ddc_acc.cand.a_hi  = 1'b0;
    f_ddc_acc.ok         = f_ddc_ok;
    f_ddc_acc.r          = f_ddc_r;
    f_ddc_acc.w          = f_ddc_w;
    f_ddc_acc.infinite   = (f_ddc_base == '0) && f_ddc_top[64];
  end
`endif

  tomasulo_wrapper #(
      .CACHE_NORMAL_MEMORY(1'b1),
      .MEM_RESPONSE_ERRORS(1'b1),
      .LOW_RAM_CAPS(LOW_RAM_CAPS)
  ) dut (
      .i_clk(i_clk),
      .i_rst_n(i_rst_n),
      .i_translation_active(i_translation_active),
      .i_queue_translation_active({6{i_translation_active}}),
      .i_trap_misaligned_accesses(i_trap_misaligned_accesses),
      .i_flush_all(i_flush_all),
      .i_flush_en(i_flush_en),
      .i_flush_after_head_commit(i_flush_after_head_commit),
      .i_early_recovery_flush(i_early_recovery_flush),
      .i_flush_tag(i_flush_tag),
      .i_mmu_pm_mode(i_mmu_pm_mode),
      .i_mem_rs_fu_ready(i_mem_rs_fu_ready),
      .i_backend_recovery_hold(i_backend_recovery_hold)
`ifdef FROST_RVY_HYBRID
      , .i_rvy_int_mode(i_rvy_int_mode)
      , .i_rvy_ddc_acc(f_ddc_acc)
      , .i_rvy_ddc_yauth(i_rvy_ddc_yauth)
`endif
  );

  // reservation_station drives its raw issue outputs from stage2 and
  // i_fu_ready (reservation_station.sv), and registers o_mem_bounds_pending
  // with src1 (proved in rvy_mem_bounds.sby). Assert the wrapper gate.
  always_comb begin
    a_mem_rs_issue_valid :
    assume (dut.mem_rs_issue_raw.valid == (dut.mem_rs_issue_staged && dut.mem_rs_fu_ready));
    a_mem_rs_next_issue_valid : assume (dut.mem_rs_next_issue_valid == dut.mem_rs_issue_staged);
    a_mem_rs_next_issue_needs_lq :
    assume (dut.mem_rs_next_issue_needs_lq ==
        (dut.mem_rs_issue_staged && dut.mem_rs_issue_raw.mem_needs_lq));
    if (dut.mem_rs_issue_staged)
      a_mem_rs_bounds_pending :
      assume (dut.mem_rs_bounds_pending ==
          (dut.gen_rvy_mem_auth.cap_valid && !dut.gen_rvy_mem_auth.cap_infinite));
    p_wrapper_issue_gate :
    assert (dut.o_mem_rs_issue.valid ==
        (dut.mem_rs_issue_raw.valid && !i_backend_recovery_hold) &&
        dut.o_mem_rs_issue.valid == (dut.mem_rs_issue_staged && dut.mem_rs_fu_ready_base));
  end

  // The direct path recognizes infinite bounds without assuming that the
  // derived fields match the stored metadata.
  riscv_pkg::yacc_t f_cap_decoded;
  assign f_cap_decoded = riscv_pkg::yaccess_decode(dut.gen_rvy_mem_auth.mem_authority_cap);
  always_comb begin
    if (dut.gen_rvy_mem_auth.cap_infinite && !dut.gen_rvy_mem_auth.mem_authority_drv.malformed)
      p_infinite_direct : assert (f_cap_decoded.infinite);
  end

  // Reference range/block verdict for the active authority (base register in
  // capability pointer mode; ddc with pointer masking in Zyhybrid integer
  // pointer mode). Validity and R/W are checked separately via permitted.
  riscv_pkg::yacc_t f_ref_auth;
  always_comb begin
    f_ref_auth   = dut.gen_rvy_mem_auth.authority;
    f_ref_auth.r = 1'b1;
    f_ref_auth.w = 1'b1;
  end
  logic [riscv_pkg::YAccLenW-1:0] f_bytes;
  logic f_reference;
  assign f_bytes = dut.mem_iss_is_cap ? riscv_pkg::YAccLenW'(16) :
      (riscv_pkg::YAccLenW'(1) << dut.o_mem_rs_issue.mem_size);
`ifdef FROST_RVY_HYBRID
  assign f_reference = dut.gen_rvy_mem_auth.mem_rs_issue_is_cbo ?
      riscv_pkg::yaccess_block_pm_ok(
          f_ref_auth,
          dut.lq_effective_addr,
          1'b0,
          dut.gen_rvy_mem_auth.mem_iss_cbo_whole,
          i_translation_active,
          dut.gen_rvy_mem_auth.mode
      ) :
      riscv_pkg::yaccess_range_pm_ok(
          f_ref_auth,
          dut.lq_effective_addr,
          f_bytes,
          1'b0,
          1'b0,
          i_translation_active,
          dut.gen_rvy_mem_auth.mode
      );
`else
  assign f_reference = dut.gen_rvy_mem_auth.mem_rs_issue_is_cbo ?
      riscv_pkg::yaccess_block_ok(
          f_ref_auth,
          dut.lq_effective_addr,
          1'b0,
          dut.gen_rvy_mem_auth.mem_iss_cbo_whole,
          i_translation_active
      ) :
      riscv_pkg::yaccess_range_ok(
          f_ref_auth,
          dut.lq_effective_addr,
          f_bytes,
          1'b0,
          1'b0,
          i_translation_active
      );
`endif

`ifdef FROST_RVY_HYBRID
  wire f_pmm_legal = (i_mmu_pm_mode == riscv_pkg::EnvcfgPmmPmlen7) ||
      (i_mmu_pm_mode == riscv_pkg::EnvcfgPmmPmlen16);
  wire f_pm_base_changed =
      dut.mem_rs_issue_base != dut.o_mem_rs_issue.src1_value[riscv_pkg::XLEN-1:0];
`endif

  logic f_past_valid = 1'b0;
  logic f_rst_seen_q = 1'b0;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (!i_rst_n) f_rst_seen_q <= 1'b1;
    if (f_past_valid) begin
      p_answer_owner :
      assert (dut.gen_rvy_mem_auth.decoded_q == $past(
          i_rst_n && !dut.gen_rvy_mem_auth.killed && !i_translation_active &&
          dut.gen_rvy_mem_auth.pending && !dut.mem_rs_fu_ready_base
      ));
      if (dut.gen_rvy_mem_auth.decoded_q) begin
        p_answer_exact :
        assert (dut.mem_iss_cheri_fault == !(
            dut.gen_rvy_mem_auth.mem_iss_offset_ok &&
            dut.gen_rvy_mem_auth.permitted &&
            $past(f_reference)
        ));
        c_answer_refused :
        cover (f_rst_seen_q && i_rst_n && dut.mem_iss_cheri_fault && $past(dut.mem_auth_wait));
`ifdef FROST_RVY_HYBRID
        c_hybrid_ddc_refused :
        cover (f_rst_seen_q && i_rst_n && !i_translation_active &&
               !dut.speculative_flush_all && !dut.speculative_flush_en && $stable(f_ddc_acc) &&
               (!dut.gen_rvy_mem_auth.mem_rs_issue_is_cbo || dut.o_mem_rs_issue.imm == '0) &&
               dut.o_mem_rs_issue.valid &&
               (dut.o_mem_rs_issue.mem_needs_lq || dut.o_mem_rs_issue.mem_needs_sq) &&
               dut.gen_rvy_mem_auth.permitted &&
               dut.gen_rvy_mem_auth.mem_iss_offset_ok &&
               dut.mem_range_denied && dut.mem_iss_cheri_fault &&
               i_rvy_int_mode && f_pmm_legal && f_pm_base_changed &&
               $past(i_rst_n && dut.mem_auth_wait && !dut.gen_rvy_mem_auth.killed &&
                     i_rvy_int_mode && f_pmm_legal && f_pm_base_changed) &&
               dut.o_mem_rs_issue.rob_tag == $past(dut.o_mem_rs_issue.rob_tag) &&
               dut.o_mem_rs_issue.op == $past(dut.o_mem_rs_issue.op) &&
               dut.o_mem_rs_issue.rm == $past(dut.o_mem_rs_issue.rm) &&
               dut.o_mem_rs_issue.mem_size == $past(dut.o_mem_rs_issue.mem_size) &&
               dut.o_mem_rs_issue.mem_needs_lq == $past(dut.o_mem_rs_issue.mem_needs_lq) &&
               dut.o_mem_rs_issue.mem_needs_sq == $past(dut.o_mem_rs_issue.mem_needs_sq) &&
               dut.o_mem_rs_issue.src1_value == $past(dut.o_mem_rs_issue.src1_value) &&
               dut.mem_rs_issue_base == $past(dut.mem_rs_issue_base) &&
               i_mmu_pm_mode == $past(i_mmu_pm_mode) &&
               dut.o_mem_rs_issue.imm == $past(dut.o_mem_rs_issue.imm));
`endif
      end
      if ($past(i_translation_active && dut.gen_rvy_mem_auth.check_bounds)) begin
        p_translation_answer : assert (dut.mem_range_denied == !$past(f_reference));
        c_translation_refused :
        cover (f_rst_seen_q && i_rst_n && dut.mem_range_denied &&
               $past(i_rst_n && dut.gen_rvy_mem_auth.pending && dut.mem_rs_fu_ready_base &&
                     !dut.gen_rvy_mem_auth.killed));
`ifdef FROST_RVY_HYBRID
        c_hybrid_ddc_translation_refused :
        cover (f_rst_seen_q && i_rst_n && dut.mem_range_denied &&
               !dut.speculative_flush_all && !dut.speculative_flush_en && $stable(f_ddc_acc) &&
               i_translation_active && i_rvy_int_mode && $stable(i_mmu_pm_mode) &&
               $past(f_rst_seen_q && i_rst_n && i_translation_active && dut.dmmu_iss_valid &&
                     (!dut.gen_rvy_mem_auth.mem_rs_issue_is_cbo || dut.o_mem_rs_issue.imm == '0) &&
                     dut.o_mem_rs_issue.valid && dut.gen_rvy_mem_auth.pending &&
                     dut.mem_rs_fu_ready_base && !dut.gen_rvy_mem_auth.killed &&
                     dut.gen_rvy_mem_auth.permitted &&
                     dut.gen_rvy_mem_auth.mem_iss_offset_ok &&
                     !dut.dmmu_iss_refused && i_rvy_int_mode &&
                     f_pmm_legal && f_pm_base_changed));
`endif
      end
      c_cancel :
      cover (f_rst_seen_q && i_rst_n &&
             $past(dut.mem_auth_wait && dut.gen_rvy_mem_auth.killed && i_rst_n) &&
             !dut.gen_rvy_mem_auth.decoded_q);
    end
    if (i_translation_active && dut.gen_rvy_mem_auth.check_bounds)
      p_translation_pending : assert (dut.mem_range_pending && !dut.mem_auth_wait);
    if (!i_translation_active && dut.mem_rs_issue_staged && dut.gen_rvy_mem_auth.check_bounds &&
        (dut.o_mem_rs_issue.mem_needs_sq || dut.o_mem_rs_issue.mem_needs_lq) &&
        !dut.gen_rvy_mem_auth.decoded_q)
      p_hold_for_answer : assert (dut.mem_auth_wait);
  end

  // Bare capability memory-map check on the wrapper's own bare_cap_region_ok
  // across both choices of atomic and local-RAM capability support.
  wire f_bare_cap_region_ok = dut.gen_rvy_mem_auth.bare_cap_region_ok(
      dut.mem_rs_issue_base, dut.lq_effective_addr, f_cap_atomic, f_low_ram_caps
  );
  wire f_cap_map_ok = f_cap_atomic ? riscv_pkg::pma_cap_atomic_ok(
      dut.lq_effective_addr
  ) : riscv_pkg::pma_cap_ok(
      dut.lq_effective_addr, f_low_ram_caps
  );
  always_comb begin
    if (dut.o_mem_rs_issue.imm == 64'($signed(dut.o_mem_rs_issue.imm[11:0]))) begin
      p_bare_cap_region :
      assert ((f_bare_cap_region_ok && riscv_pkg::pma_store_ok(dut.lq_effective_addr)) ==
              f_cap_map_ok);
      p_bare_atomic_region :
      assert ((f_bare_cap_region_ok && riscv_pkg::pma_atomic_ok(dut.lq_effective_addr)) ==
              f_cap_map_ok);
    end
  end

  // A clean capability translation is in Normal memory
  // (dmmu p_rvy_clean_memory). Check both choices of local RAM support.
  // COPY BEGIN cap_region_denied
  function automatic logic cap_region_denied(input logic [riscv_pkg::XLEN-1:0] addr,
                                             input logic cached_only);
    if (riscv_pkg::PmaUsesFrostMap && riscv_pkg::DdrLimit <= 64'h2_0000_0000)
      cap_region_denied = cached_only && !(|addr[32:31]);
    else if (riscv_pkg::PmaUncachedBase <= riscv_pkg::PmaUncachedLimit &&
        riscv_pkg::PmaUncachedLimit <= riscv_pkg::DdrBase)
      cap_region_denied = cached_only && (addr < riscv_pkg::DdrBase);
    else cap_region_denied = cached_only && !riscv_pkg::pma_cap_atomic_ok(addr);
  endfunction
  // COPY END
  always_comb begin
    if (riscv_pkg::pma_atomic_ok(f_pa)) begin
      p_legal_region :
      assert (cap_region_denied(
          f_pa, f_cap_atomic || !f_low_ram_caps
      ) == (f_cap_atomic ? !riscv_pkg::pma_cap_atomic_ok(
          f_pa
      ) : !riscv_pkg::pma_cap_ok(
          f_pa, f_low_ram_caps
      )));
    end
  end

  // The data MMU's guarantee (dmmu p_rvy_refused_leaves_as_fault).
  logic f_dmmu_contract;
  assign f_dmmu_contract = !dut.dmmu_out_cheri || (dut.dmmu_out_fault != riscv_pkg::DFAULT_NONE);

  always_comb begin
    if (!i_translation_active) begin
      p_store_capture :
      assert (
          (dut.sq_addr_update_capture_valid == (dut.o_mem_rs_issue.mem_needs_sq &&
              (dut.o_mem_rs_issue.valid ||
               (dut.mem_auth_wait && dut.mem_rs_ready_without_auth)))) &&
          (dut.sq_data_update_capture_valid == dut.sq_addr_update_capture_valid)
      );
      if (dut.mem_auth_wait) begin
        p_pending_issues_nothing : assert (!dut.o_mem_rs_issue.valid);
        p_pending_store_hidden :
        assert (!dut.sq_addr_update.valid && !dut.sq_data_update.valid &&
                !dut.store_complete_valid && !dut.lq_addr_update_final.valid);
        c_provisional_store :
        cover (f_rst_seen_q && i_rst_n &&
               dut.sq_addr_update_capture_valid && dut.sq_data_update_capture_valid &&
               dut.store_addr_pma_ok && !dut.gen_rvy_mem_auth.killed);
      end
    end
    if (!i_translation_active && dut.o_mem_rs_issue.valid && dut.mem_iss_refused) begin
      if (dut.o_mem_rs_issue.mem_needs_sq) begin
        p_refused_store_faults :
        assert (dut.store_misalign_issue && dut.store_misalign_fu_complete.valid &&
                dut.store_misalign_fu_complete.exception &&
                dut.store_misalign_fu_complete.tag == dut.o_mem_rs_issue.rob_tag);
      end
      p_refused_store_never_completes : assert (!dut.store_complete_valid);
      p_refused_store_no_sq_addr_valid : assert (!dut.sq_addr_update.valid);
      p_refused_store_no_sq_data_valid : assert (!dut.sq_data_update.valid);
      if (dut.o_mem_rs_issue.mem_needs_lq) begin
        p_refused_load_parks :
        assert (dut.lq_addr_update_final.valid &&
                dut.lq_addr_update_final.rob_tag == dut.o_mem_rs_issue.rob_tag &&
                dut.lq_addr_update_final.address == dut.lq_effective_addr &&
                dut.lq_addr_update_final.fault_kind == riscv_pkg::DFAULT_ACCESS);
      end
    end
    if (i_translation_active && dut.o_mem_rs_issue.valid &&
        (dut.o_mem_rs_issue.mem_needs_lq || dut.o_mem_rs_issue.mem_needs_sq))
      p_dmmu_issue_live : assert (dut.dmmu_iss_valid);
    if (i_translation_active && (!dut.gen_rvy_mem_auth.permitted ||
        !dut.gen_rvy_mem_auth.mem_iss_offset_ok ||
        (dut.mem_iss_is_cap && dut.lq_effective_addr[3:0] != '0)))
      p_refused_reaches_dmmu_refused : assert (dut.dmmu_iss_refused);
    if (i_translation_active && f_dmmu_contract && dut.dmmu_out_cheri) begin
      p_refused_translated_store_not_ok : assert (!dut.dmmu_store_ok);
      if (dut.dmmu_out_valid && dut.dmmu_out_needs_sq)
        p_refused_translated_store_faults :
        assert (dut.dmmu_store_fault && dut.store_misalign_issue &&
                dut.store_misalign_fu_complete.valid &&
                dut.store_misalign_fu_complete.exception &&
                dut.store_misalign_fu_complete.tag == dut.dmmu_out_tag);
      p_refused_translated_store_no_sq_addr_valid : assert (!dut.sq_addr_update.valid);
      p_refused_translated_store_no_sq_data_valid : assert (!dut.sq_data_update.valid);
      p_refused_translated_store_never_completes : assert (!dut.store_complete_valid);
      if (dut.dmmu_out_lq_capture_valid) begin
        p_refused_translated_load_parks :
        assert (dut.lq_addr_update_final.valid &&
                dut.lq_addr_update_final.rob_tag == dut.dmmu_out_tag &&
                dut.lq_addr_update_final.address == dut.dmmu_out_addr &&
                dut.lq_addr_update_final.fault_kind != riscv_pkg::DFAULT_NONE);
        if (dut.dmmu_out_cap_fault)
          p_refused_translated_cap_load_access_fault :
          assert (dut.lq_addr_update_final.valid &&
                  dut.lq_addr_update_final.fault_kind == riscv_pkg::DFAULT_ACCESS);
      end
    end
    c_refused_store :
    cover (f_rst_seen_q && i_rst_n && !i_translation_active && dut.o_mem_rs_issue.valid &&
           dut.o_mem_rs_issue.mem_needs_sq && dut.mem_iss_refused && dut.store_addr_pma_ok);
    c_refused_load :
    cover (f_rst_seen_q && i_rst_n && !i_translation_active && dut.o_mem_rs_issue.valid &&
           dut.o_mem_rs_issue.mem_needs_lq && dut.mem_iss_refused &&
           dut.lq_addr_update_final.valid);
    c_clean_store_completes :
    cover (f_rst_seen_q && i_rst_n && !i_translation_active && dut.store_complete_valid &&
           !dut.mem_iss_refused && dut.sq_addr_update.valid && dut.sq_data_update.valid);
    c_translated_refused_store :
    cover (f_rst_seen_q && i_rst_n && i_translation_active && f_dmmu_contract &&
           dut.dmmu_out_valid && dut.dmmu_out_needs_sq && dut.dmmu_out_cheri);
  end
endmodule : mem_auth_boundary
