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
// marked refused. The statements between the COPY markers come from
// tomasulo_wrapper and dmmu. tests/test_mem_auth_boundary.py checks each
// against its source. The pending check starts in arbitrary state. Across one edge
// a bare owner must survive and stay in stage 2. A translated owner
// instead takes the same answer in the MMU's S0 or S1.
// With arbitrary decoded bounds, the registered endpoints must give the
// same decision as checking the range length or block directly.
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
//  * translated: the data MMU takes the initial decision at issue and
//    the bounds result one cycle later. A refusal leaves S2 with a fault (dmmu
//    p_rvy_refused_leaves_as_fault, assumed here as f_dmmu_contract), so
//    p_refused_translated_store_not_ok: the store is never resolved clean
//    (no SQ update, no completion).
module mem_auth_boundary (
    input logic i_clk,
    input logic i_rst_n,
    input logic killed,
    input logic mem_rs_issue_staged,
    input logic check_bounds,
    input logic permitted,
    input logic mem_iss_offset_ok,
    input logic mem_rs_ready_without_auth,
    input logic [riscv_pkg::XLEN-1:0] f_pa,
    input logic f_cap_atomic,
    input logic f_low_ram_caps,
    input logic mem_iss_is_cap,
    input logic mem_rs_issue_is_cbo,
    input logic mem_iss_cbo_whole,
    input logic [63:0] mem_rs_issue_base,
    input logic [63:0] f_base,
    input logic [64:0] f_top,
    input riscv_pkg::yval_t mem_authority_cap,
    input riscv_pkg::rs_issue_t f_issue,
    input logic i_translation_active,
    input logic i_trap_misaligned_accesses,
    input logic store_pma_issue,
    input logic store_addr_misaligned,
    input logic store_addr_pma_ok,
    input logic mem_rs_issue_is_sc,
    input logic dmmu_out_valid,
    input logic dmmu_out_needs_sq,
    input riscv_pkg::data_fault_kind_e dmmu_out_fault,
    input logic dmmu_out_cheri,
    input logic f_complete_rest
);
  // reservation_station drives o_issue.valid from stage2_valid (also
  // o_issue_staged) and i_fu_ready. All other fields are arbitrary.
  logic mem_rs_fu_ready_base, mem_auth_wait, sq_bare_capture;
  riscv_pkg::rs_issue_t o_mem_rs_issue;
  always_comb begin
    o_mem_rs_issue = f_issue;
    o_mem_rs_issue.valid = mem_rs_issue_staged && mem_rs_fu_ready_base;
  end
  // COPY BEGIN issue_ready
  assign mem_rs_fu_ready_base = mem_rs_ready_without_auth && !mem_auth_wait;
  // COPY END
  // COPY BEGIN bare_capture
  assign sq_bare_capture = mem_rs_issue_staged && mem_rs_ready_without_auth &&
      o_mem_rs_issue.mem_needs_sq;
  // COPY END
  logic mem_iss_refused, mem_iss_refused_without_pma, mem_iss_cap_fault;
  logic store_misalign_issue_legacy, store_issue_untranslated_without_pma;
  logic store_update_without_pma, dmmu_store_ok, dmmu_store_fault;
  logic complete_without_pma, o_complete, o_pma_ok, i_issue_without_pma;
  riscv_pkg::lq_addr_update_t lq_addr_update;
  logic dmmu_iss_refused, mem_range_pending, mem_range_denied;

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
      !(riscv_pkg::RVY && mem_iss_refused_without_pma) &&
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
  assign o_pma_ok = store_addr_pma_ok;
  // COPY BEGIN o_complete
  assign o_complete = complete_without_pma && o_pma_ok;
  // COPY END
  // COPY BEGIN store_update_without_pma
  assign store_update_without_pma = o_mem_rs_issue.valid && o_mem_rs_issue.mem_needs_sq &&
      !(riscv_pkg::RVY && mem_iss_refused_without_pma) &&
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
  //    .i_iss_cheri(dmmu_iss_refused),
  // COPY END
  // COPY BEGIN dmmu_i_iss_range
  //    .i_iss_range_pending(mem_range_pending),
  //    .i_range_denied(mem_range_denied),
  //    .o_iss_out_range_denied(dmmu_out_range_denied),
  // COPY END
  // COPY BEGIN dmmu_store_ok
  assign dmmu_store_ok = dmmu_out_valid && dmmu_out_needs_sq &&
      (dmmu_out_fault == riscv_pkg::DFAULT_NONE);
  // COPY END

  // The direct path recognizes infinite bounds without assuming that the
  // derived fields match the stored metadata.
  riscv_pkg::ydrv_t mem_authority_drv;
  riscv_pkg::yacc_t f_decoded;
  assign mem_authority_drv = riscv_pkg::ydrv(mem_authority_cap);
  assign f_decoded = riscv_pkg::yaccess_decode(mem_authority_cap);
  logic cap_infinite;
  // COPY BEGIN cap_infinite
  assign cap_infinite = mem_authority_drv.e == 6'd52 && mem_authority_drv.t_msb[0] &&
        (mem_authority_cap.meta[11:3] == '0) &&
        (!mem_authority_cap.meta[riscv_pkg::YMetaEF] || mem_authority_cap.meta[2:0] == '0);
  // COPY END
  always_comb begin
    if (cap_infinite && !mem_authority_drv.malformed)
      p_infinite_direct : assert (f_decoded.infinite);
  end

  logic pending, decoded_q;
  // COPY BEGIN pending
  assign pending = mem_rs_issue_staged &&
        (o_mem_rs_issue.mem_needs_lq || o_mem_rs_issue.mem_needs_sq) && check_bounds;
  // COPY END
  // COPY BEGIN wait_for_decode
  assign mem_range_pending = check_bounds;
  assign mem_auth_wait = !i_translation_active && pending && !decoded_q;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || killed || mem_rs_fu_ready_base) decoded_q <= 1'b0;
    else decoded_q <= !i_translation_active && pending;
  end
  // COPY END

  // Use both candidates equal to arbitrary bounds. Validity and R/W are
  // checked separately. The reference sees the access length or block.
  riscv_pkg::yacc_t  authority;
  riscv_pkg::yspan_t span_q;
  logic [63:0] lq_effective_addr, first, last, first_q, last_q;
  logic [3:0] last_delta;
  logic overlap_q, translated_q, range_ok;
  assign authority = {
    f_top, f_base, f_top, f_top, f_base, f_base, 1'b0, 3'b111, (f_base == '0) && f_top[64]
  };
  assign lq_effective_addr = mem_rs_issue_base + o_mem_rs_issue.imm;
  // COPY BEGIN endpoints
  assign last_delta = mem_iss_is_cap ? 4'd15 : (4'd1 << o_mem_rs_issue.mem_size) - 4'd1;
  always_comb begin
    first = lq_effective_addr;
    last  = mem_rs_issue_base + o_mem_rs_issue.imm + riscv_pkg::XLEN'(last_delta);
    if (mem_rs_issue_is_cbo) begin
      first[riscv_pkg::CboBlockLog2-1:0] = {riscv_pkg::CboBlockLog2{!mem_iss_cbo_whole}};
      last = {
        lq_effective_addr[riscv_pkg::XLEN-1:riscv_pkg::CboBlockLog2],
        {riscv_pkg::CboBlockLog2{mem_iss_cbo_whole}}
      };
    end
  end
  // COPY END
  always_ff @(posedge i_clk) begin
    // COPY BEGIN capture_addresses
    first_q <= first;
    last_q <= last;
    // COPY END
    // COPY BEGIN capture_bounds
    span_q <= {authority.top, authority.base, authority.ok, authority.infinite};
    overlap_q <= mem_rs_issue_is_cbo && !mem_iss_cbo_whole;
    translated_q <= i_translation_active;
  end
  // COPY END
  // COPY BEGIN range_ok
  assign range_ok = riscv_pkg::yspan_ok(span_q, first_q, last_q, translated_q);
  // COPY END
  logic mem_iss_cheri_fault;
  // COPY BEGIN check_span
  assign mem_range_denied = !range_ok || (overlap_q && span_q.top <= {1'b0, span_q.base});
  assign mem_iss_cheri_fault = !mem_iss_offset_ok || !permitted || (decoded_q && mem_range_denied);
  // COPY END
  // COPY BEGIN initial_refusal
  assign dmmu_iss_refused = !mem_iss_offset_ok || !permitted ||
        (mem_iss_is_cap && (|lq_effective_addr[3:0]));
  // COPY END

  logic [riscv_pkg::YAccLenW-1:0] f_bytes;
  logic f_reference;
  assign f_bytes = mem_iss_is_cap ? riscv_pkg::YAccLenW'(16) :
      (riscv_pkg::YAccLenW'(1) << o_mem_rs_issue.mem_size);
  assign f_reference = mem_rs_issue_is_cbo ? riscv_pkg::yaccess_block_ok(
      authority, lq_effective_addr, 1'b0, mem_iss_cbo_whole, i_translation_active
  ) : riscv_pkg::yaccess_range_ok(
      authority, lq_effective_addr, f_bytes, 1'b0, 1'b0, i_translation_active
  );
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    f_past_valid <= 1'b1;
    if (f_past_valid) begin
      p_answer_owner :
      assert (decoded_q == $past(
          i_rst_n && !killed && !i_translation_active && pending && !mem_rs_fu_ready_base
      ));
      if (decoded_q) begin
        p_answer_exact :
        assert (mem_iss_cheri_fault == !(mem_iss_offset_ok && permitted && $past(f_reference)));
        c_answer_refused : cover (mem_iss_cheri_fault && $past(mem_auth_wait));
      end
      if ($past(i_translation_active && check_bounds)) begin
        p_translation_answer : assert (mem_range_denied == !$past(f_reference));
        c_translation_refused :
        cover (mem_range_denied && $past(pending && mem_rs_fu_ready_base && !killed));
      end
      c_cancel : cover ($past(mem_auth_wait && killed && i_rst_n) && !decoded_q);
    end
    if (i_translation_active && check_bounds)
      p_translation_pending : assert (mem_range_pending && !mem_auth_wait);
    if (!i_translation_active && mem_rs_issue_staged && check_bounds &&
        (o_mem_rs_issue.mem_needs_sq || o_mem_rs_issue.mem_needs_lq) && !decoded_q)
      p_hold_for_answer : assert (mem_auth_wait);
  end

  // The ordinary store decoder is shared with loads. For any legal
  // immediate prove the additional restriction using either decoder.
  wire mem_iss_is_cap_atomic = f_cap_atomic;
  wire LOW_RAM_CAPS = f_low_ram_caps;
  // COPY BEGIN bare_cap_region_ok
  function automatic logic bare_cap_region_ok(input logic [riscv_pkg::XLEN-1:0] base,
                                              input logic [riscv_pkg::XLEN-1:0] addr,
                                              input logic atomic, input logic low_ram_caps);
    logic cached, local_ram;
    if (riscv_pkg::PmaUsesFrostMap && riscv_pkg::DdrLimit < 64'h2_0000_0000) begin
      cached = !base[34] && ((|base[33:31]) || (&base[30:29]));
      local_ram = base[34] || !(|base[33:29]);
      bare_cap_region_ok = cached || (local_ram && !atomic && low_ram_caps);
    end else begin
      bare_cap_region_ok = atomic ? riscv_pkg::pma_cap_atomic_ok(addr) :
          riscv_pkg::pma_cap_ok(addr, low_ram_caps);
    end
  endfunction
  // COPY END
  // COPY BEGIN bare_refusal
  wire cap_region_ok = bare_cap_region_ok(
      mem_rs_issue_base, lq_effective_addr, mem_iss_is_cap_atomic, LOW_RAM_CAPS
  );
  assign mem_iss_refused_without_pma = mem_iss_cheri_fault ||
        (mem_iss_is_cap &&
         ((|lq_effective_addr[3:0]) || (!i_translation_active && !cap_region_ok)));
  assign mem_iss_refused = mem_iss_refused_without_pma ||
        (!i_translation_active && mem_iss_is_cap && !store_addr_pma_ok);
  assign mem_iss_cap_fault = mem_iss_refused && !mem_iss_cheri_fault;
  // COPY END
  wire f_cap_map_ok = f_cap_atomic ? riscv_pkg::pma_cap_atomic_ok(
      lq_effective_addr
  ) : riscv_pkg::pma_cap_ok(
      lq_effective_addr, f_low_ram_caps
  );
  always_comb begin
    if (o_mem_rs_issue.imm == 64'($signed(o_mem_rs_issue.imm[11:0]))) begin
      p_bare_cap_region :
      assert ((cap_region_ok && riscv_pkg::pma_store_ok(lq_effective_addr)) == f_cap_map_ok);
      p_bare_atomic_region :
      assert ((cap_region_ok && riscv_pkg::pma_atomic_ok(lq_effective_addr)) == f_cap_map_ok);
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
  assign f_dmmu_contract = !dmmu_out_cheri || (dmmu_out_fault != riscv_pkg::DFAULT_NONE);

  always_comb begin
    if (!i_translation_active) begin
      p_store_capture :
      assert (sq_bare_capture == (o_mem_rs_issue.mem_needs_sq &&
              (o_mem_rs_issue.valid || (mem_auth_wait && mem_rs_ready_without_auth))));
      if (mem_auth_wait) begin
        p_pending_issues_nothing : assert (!o_mem_rs_issue.valid);
        p_pending_store_hidden : assert (!store_update_without_pma && !o_complete);
        c_provisional_store : cover (sq_bare_capture && store_addr_pma_ok && !killed);
      end
    end
    if (!i_translation_active && o_mem_rs_issue.valid && mem_iss_refused) begin
      if (o_mem_rs_issue.mem_needs_sq) begin
        p_refused_store_faults : assert (store_misalign_issue_legacy);
      end
      p_refused_store_never_completes : assert (!o_complete);
      p_refused_store_no_sq_valid : assert (!(store_update_without_pma && store_addr_pma_ok));
      p_refused_load_parks : assert (lq_addr_update.fault_kind == riscv_pkg::DFAULT_ACCESS);
    end
    if (i_translation_active && (!permitted || !mem_iss_offset_ok ||
        (mem_iss_is_cap && lq_effective_addr[3:0] != '0)))
      p_refused_reaches_dmmu_refused : assert (dmmu_iss_refused);
    if (f_dmmu_contract && dmmu_out_cheri) begin
      p_refused_translated_store_not_ok : assert (!dmmu_store_ok);
    end
    c_refused_store :
    cover (!i_translation_active && o_mem_rs_issue.valid &&
                             o_mem_rs_issue.mem_needs_sq && mem_iss_refused && store_addr_pma_ok);
    c_clean_store_completes : cover (o_complete && !mem_iss_refused);
  end
endmodule : mem_auth_boundary
