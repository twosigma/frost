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

// Keep the RV64 register map independent of the decoder and its CSR
// constants. A missing address, extra alias or misplaced permission must
// change the result even when both allocation slots use the same helper.
function automatic logic f_csr_denied(input logic [11:0] addr, input logic write_intent);
  logic denied;
  logic below_m;
  begin
    below_m = i_priv != riscv_pkg::PrivM;
    case (addr)
      12'h001, 12'h002, 12'h003: denied = i_mstatus_fs_off;
      12'h008, 12'h009, 12'h00A, 12'h00F, 12'hC20, 12'hC21, 12'hC22:
      denied = !VECTOR || i_mstatus_vs_off;

      // S-mode state, including independent gates on sstateen0..3.
      12'h100, 12'h104, 12'h105, 12'h106, 12'h140, 12'h141, 12'h142, 12'h143, 12'h144, 12'hDA0:
      denied = i_priv_is_u;
      12'h10A: denied = i_priv_is_u || i_stateen_blocked[3];
      12'h10C: denied = i_priv_is_u || i_stateen_blocked[4];
      12'h10D: denied = i_priv_is_u || i_stateen_blocked[5];
      12'h10E: denied = i_priv_is_u || i_stateen_blocked[6];
      12'h10F: denied = i_priv_is_u || i_stateen_blocked[7];
      12'h14D: denied = i_priv_is_u || i_stimecmp_blocked;
      12'h150: denied = i_priv_is_u || i_stateen_blocked[2];
      12'h151: denied = i_priv_is_u || i_sireg_illegal;
      12'h15C: denied = i_priv_is_u || i_stopei_illegal;
      12'h180: denied = i_priv_is_u || i_sfence_illegal;
      12'hDB0: denied = i_priv_is_u || i_stateen_blocked[1];

      // Machine, identification and profiling CSRs.
      12'h300, 12'h301, 12'h302, 12'h303, 12'h304, 12'h305, 12'h306, 12'h308, 12'h309, 12'h30A,
      12'h30C, 12'h30D, 12'h30E, 12'h30F, 12'h320, 12'h340, 12'h341, 12'h342, 12'h343, 12'h344,
      12'h350, 12'h35C, 12'h7C0, 12'h7C1, 12'hB00, 12'hF11, 12'hF12, 12'hF13, 12'hF14, 12'hF15,
      12'hFB0, 12'hFC0, 12'hFC1, 12'hFC2:
      denied = below_m;
      12'h351: denied = below_m || i_mireg_illegal;
      12'h7B0, 12'h7B1, 12'h7B2, 12'h7B3, 12'h7B4: denied = below_m || !i_debug_mode;

      default: begin
        // Event selectors, minstret and machine HPM counters. There is no
        // mtime CSR. User shadows 11..31 have hardwired zero enables.
        if ((addr >= 12'h323 && addr <= 12'h33F) || (addr >= 12'hB02 && addr <= 12'hB1F) ||
            (addr >= 12'hC0B && addr <= 12'hC1F))
          denied = below_m;
        else if (addr >= 12'hC00 && addr <= 12'hC0A) denied = i_counter_blocked[addr[3:0]];
        else denied = 1'b1;
      end
    endcase
    f_csr_denied = denied || (write_intent && addr >= 12'hC00);
  end
endfunction

// The CSR file supplies resolved gates. Keep them independent of i_priv
// so the proof also catches a dropped or cross-connected input.
function automatic logic f_alloc_legality_fault_reference(
    input riscv_pkg::reorder_buffer_alloc_req_t req);
  f_alloc_legality_fault_reference = (req.is_csr && f_csr_denied(req.csr_addr, req.csr_write_intent)
      ) || (req.is_mret && !req.is_sret && !req.is_dret && i_priv != riscv_pkg::PrivM) ||
      (req.is_sret && (i_priv_is_u || i_sret_illegal)) ||
      (req.is_sfence_vma && (i_priv_is_u || i_sfence_illegal)) || (req.is_dret && !i_debug_mode) ||
      (req.is_wfi && i_wfi_illegal) || (req.is_fp_instruction && i_mstatus_fs_off) ||
      (req.fp_dyn_rm && i_frm > riscv_pkg::FRM_RMM) || req.vec_illegal;
endfunction
