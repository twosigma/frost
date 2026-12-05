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
// pipeline only as a fault: it reaches the data MMU and the queues
// marked refused. The statements between the COPY markers are tomasulo_wrapper's
// own, verbatim (tests/test_mem_auth_boundary.py checks each against the
// wrapper); every other signal is a free input. For every input:
//
//  * untranslated, an issuing access with mem_iss_refused set:
//    - p_refused_store_faults: a store-queue resident raises the store fault
//      strobe (store_misalign_issue_legacy);
//    - p_refused_store_never_completes: it never completes at issue (the
//      untranslated store completion is i_issue_without_pma && ...);
//    - p_refused_store_no_sq_valid: it sets neither the store queue's address
//      nor its data valid, so the entry never writes memory (store_queue
//      p_write_needs_data) and never forwards;
//    - p_refused_load_parks: a load-queue resident's address update carries a
//      parked fault, which never reads memory and completes only with its
//      exception (load_queue p_parked_fault_reads_nothing,
//      p_parked_fault_completes_with_exception);
//  * translated: the data MMU takes the refusal (i_iss_cheri is
//    mem_iss_refused) and leaves S2 with a fault (dmmu
//    p_rvy_refused_leaves_as_fault, assumed here as f_dmmu_contract), so
//    p_refused_translated_store_not_ok: the store is never resolved clean
//    (no SQ update, no completion).
module mem_auth_boundary (
    input riscv_pkg::rs_issue_t o_mem_rs_issue,
    input logic i_translation_active,
    input logic i_trap_misaligned_accesses,
    input logic store_pma_issue,
    input logic store_addr_misaligned,
    input logic store_addr_pma_ok,
    input logic mem_rs_issue_is_sc,
    input logic mem_iss_refused,
    input logic dmmu_out_valid,
    input logic dmmu_out_needs_sq,
    input riscv_pkg::data_fault_kind_e dmmu_out_fault,
    input logic dmmu_out_cap_pma_fault,
    input logic dmmu_out_cheri,
    input logic f_complete_rest,
    input logic f_pma_ok_rest
);
  logic store_misalign_issue_legacy, store_issue_untranslated_without_pma;
  logic store_update_without_pma, dmmu_store_ok, dmmu_store_fault;
  logic complete_without_pma, o_complete, o_pma_ok, i_issue_without_pma;
  riscv_pkg::lq_addr_update_t lq_addr_update;
  logic dmmu_i_iss_cheri;

  // COPY BEGIN store_misalign_issue_legacy
  assign store_misalign_issue_legacy =
      store_pma_issue ||
      (riscv_pkg::RVY && !i_translation_active &&
       o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && mem_iss_refused) ||
      (!i_translation_active && i_trap_misaligned_accesses &&
       o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
       store_addr_misaligned);
  // COPY END
  // COPY BEGIN store_issue_untranslated_without_pma
  assign store_issue_untranslated_without_pma =
      o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq && !mem_rs_issue_is_sc &&
      !(riscv_pkg::RVY && mem_iss_refused) &&
      (!i_trap_misaligned_accesses || !store_addr_misaligned);
  // COPY END
  // coherent_store_pm_select, as the wrapper connects it
  // (.i_issue_without_pma(store_issue_untranslated_without_pma)); both forms
  // of complete_without_pma start with the issue term.
  assign i_issue_without_pma = store_issue_untranslated_without_pma;
  // COPY BEGIN complete_without_pma
  assign complete_without_pma = i_issue_without_pma &&
      // COPY END
      f_complete_rest;
  assign o_pma_ok = f_pma_ok_rest;
  // COPY BEGIN o_complete
  assign o_complete = complete_without_pma && o_pma_ok;
  // COPY END
  // COPY BEGIN store_update_without_pma
  assign store_update_without_pma = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
      !(riscv_pkg::RVY && mem_iss_refused) &&
      (!i_trap_misaligned_accesses || !store_addr_misaligned);
  // COPY END
  always_comb begin
    lq_addr_update = '0;
    // COPY BEGIN lq_fault_kind
    lq_addr_update.fault_kind = (riscv_pkg::RVY && mem_iss_refused) ?
        riscv_pkg::DFAULT_ACCESS : riscv_pkg::DFAULT_NONE;
    // COPY END
  end
  // COPY BEGIN dmmu_i_iss_cheri
  //    .i_iss_cheri(mem_iss_refused),
  // COPY END
  assign dmmu_i_iss_cheri = mem_iss_refused;
  // COPY BEGIN dmmu_store_ok
  assign dmmu_store_ok = dmmu_out_valid && dmmu_out_needs_sq &&
      (dmmu_out_fault == riscv_pkg::DFAULT_NONE) &&
      !(riscv_pkg::RVY && dmmu_out_cap_pma_fault);
  // COPY END

  // The data MMU's guarantee (dmmu p_rvy_refused_leaves_as_fault).
  logic f_dmmu_contract;
  assign f_dmmu_contract = !dmmu_out_cheri || (dmmu_out_fault != riscv_pkg::DFAULT_NONE);

  always_comb begin
    if (!i_translation_active && o_mem_rs_issue.valid && mem_iss_refused) begin
      if (o_mem_rs_issue.mem_needs_sq) begin
        p_refused_store_faults : assert (store_misalign_issue_legacy);
      end
      p_refused_store_never_completes : assert (!o_complete);
      p_refused_store_no_sq_valid : assert (!(store_update_without_pma && store_addr_pma_ok));
      p_refused_load_parks : assert (lq_addr_update.fault_kind == riscv_pkg::DFAULT_ACCESS);
      p_refused_reaches_dmmu_refused : assert (dmmu_i_iss_cheri);
    end
    if (f_dmmu_contract && dmmu_out_cheri) begin
      p_refused_translated_store_not_ok : assert (!dmmu_store_ok);
    end
    c_refused_store :
    cover (!i_translation_active && o_mem_rs_issue.valid &&
                             o_mem_rs_issue.mem_needs_sq && mem_iss_refused && store_addr_pma_ok);
    c_clean_store_completes : cover (o_complete && !mem_iss_refused);
  end
endmodule : mem_auth_boundary
