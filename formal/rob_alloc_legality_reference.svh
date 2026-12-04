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

// Original allocation predicate, retained for the equivalence check.
function automatic logic f_alloc_legality_fault_reference(
    input riscv_pkg::reorder_buffer_alloc_req_t req);
  logic needs_m_priv;
  logic needs_s_priv;
  logic is_debug_csr;
  logic is_satp_csr;
  logic is_stimecmp_csr;
  logic [riscv_pkg::CounterMaskBits-1:0] ucounter_sel;
  begin
    needs_m_priv =
          (req.is_mret && !req.is_sret && !req.is_dret) ||
          (req.is_csr && ((req.csr_addr[9:8] == 2'b11) || csr_is_uhpm_zero(req.csr_addr)));
    needs_s_priv = req.is_sret || req.is_sfence_vma || (req.is_csr && (req.csr_addr[9:8] == 2'b01));
    is_debug_csr = req.is_csr && (req.csr_addr[11:4] == 8'h7B);
    is_satp_csr = req.is_csr && (req.csr_addr == riscv_pkg::CsrSatp);
    is_stimecmp_csr = req.is_csr && (req.csr_addr == riscv_pkg::CsrStimecmp);
    ucounter_sel = ucounter_onehot(req.is_csr, req.csr_addr);

    f_alloc_legality_fault_reference =
          (needs_m_priv && (i_priv != riscv_pkg::PrivM)) ||
          (needs_s_priv && i_priv_is_u) ||
          (is_stimecmp_csr && i_stimecmp_blocked) ||
          (req.is_csr && (req.csr_addr[11:2] == riscv_pkg::CsrSstateen0[11:2]) &&
           i_stateen_blocked[{1'b1, req.csr_addr[1:0]}]) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrSenvcfg) && i_stateen_blocked[3]) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrSiselect) && i_stateen_blocked[2]) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrStopi) && i_stateen_blocked[1]) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrMireg) && i_mireg_illegal) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrSireg) && i_sireg_illegal) ||
          (req.is_csr && (req.csr_addr == riscv_pkg::CsrStopei) && i_stopei_illegal) ||
          (|(ucounter_sel & i_counter_blocked)) ||
          (req.is_sret && i_sret_illegal) ||
          (req.is_dret && !i_debug_mode) ||
          (is_debug_csr && !i_debug_mode) ||
          ((req.is_sfence_vma || is_satp_csr) && i_sfence_illegal) ||
          (req.is_wfi && i_wfi_illegal) ||
          csr_static_illegal(req.is_csr, req.csr_addr, req.csr_write_intent) ||
        (fs_gated_op(req.is_fp_instruction, req.is_csr, req.csr_addr) && i_mstatus_fs_off) ||
        (req.is_csr && csr_is_vector(req.csr_addr) && i_mstatus_vs_off) ||
        (req.fp_dyn_rm && (i_frm > riscv_pkg::FRM_RMM)) || req.vec_illegal;
  end
endfunction
