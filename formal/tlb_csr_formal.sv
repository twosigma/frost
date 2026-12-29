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

// The CPU selects the committed-write path. A change needing a full flush
// must cancel translations on the very same edge, including at the ports
// seen by the MMUs. ASID-only changes may keep tagged translations.
module tlb_csr_formal (
    input logic i_clk,
    input logic i_rst,
    input logic i_csr_read_enable,
    input logic i_csr_write_enable,
    input logic [11:0] i_csr_address,
    input logic [43:0] satp_ppn,
    input logic [riscv_pkg::AsidBits-1:0] satp_asid,
    input logic satp_mode_sv39,
    input logic mstatus_mprv,
    input logic [1:0] mstatus_mpp,
    input logic csr_translation_flush_req_d,
    input logic csr_tlb_flush_all_req_d,
    input logic csr_satp_root_switch,
    input logic o_csr_translation_flush_req,
    input logic o_csr_tlb_flush_all_req
);
  wire commit = !i_rst && i_csr_write_enable && i_csr_read_enable;
  wire satp = commit && i_csr_address == riscv_pkg::CsrSatp;
  wire status_write = commit && (i_csr_address == riscv_pkg::CsrMstatus ||
                                 i_csr_address == riscv_pkg::CsrSstatus);
  logic started = 1'b0;
  always @(posedge i_clk) begin
    started <= 1'b1;
    if (!started) assume (i_rst);
    if (started) begin
      p_capture :
      assert ({o_csr_tlb_flush_all_req, o_csr_translation_flush_req} == $past(
          i_rst ? 2'b00 : {csr_tlb_flush_all_req_d, csr_translation_flush_req_d}
      ));
      p_output : assert (!o_csr_tlb_flush_all_req || o_csr_translation_flush_req);
      // Derive the expected event from the committed state after WARL
      // filtering, independently of the combinational flush decoder.
      if ($past(satp)) begin
        p_cancel_satp : assert (o_csr_translation_flush_req);
        p_root :
        assert (o_csr_tlb_flush_all_req == (satp_ppn != $past(
            satp_ppn
        ) && satp_asid == $past(
            satp_asid
        )));
        c_root_and_asid :
        cover (satp_mode_sv39 && $past(
            satp_mode_sv39
        ) && satp_ppn != $past(
            satp_ppn
        ) && satp_asid != $past(
            satp_asid
        ) && o_csr_translation_flush_req && !o_csr_tlb_flush_all_req);
        c_same_asid :
        cover (satp_mode_sv39 && $past(
            satp_mode_sv39
        ) && satp_ppn != $past(
            satp_ppn
        ) && satp_asid == $past(
            satp_asid
        ) && o_csr_tlb_flush_all_req);
      end
      if ($past(status_write)) begin
        p_status :
        assert (o_csr_tlb_flush_all_req == (mstatus_mprv != $past(
            mstatus_mprv
        ) || ($past(
            mstatus_mprv
        ) && mstatus_mpp != $past(
            mstatus_mpp
        ))));
        c_mprv : cover (mstatus_mprv != $past(mstatus_mprv) && o_csr_tlb_flush_all_req);
        c_mpp :
        cover (mstatus_mprv && $past(
            mstatus_mprv
        ) && mstatus_mpp != $past(
            mstatus_mpp
        ) && o_csr_tlb_flush_all_req);
      end
      if (!i_rst) begin
        p_decode : assert (!csr_tlb_flush_all_req_d || csr_translation_flush_req_d);
        c_root : cover (csr_satp_root_switch && csr_tlb_flush_all_req_d);
        c_status : cover (!csr_satp_root_switch && csr_tlb_flush_all_req_d);
        c_flush : cover (o_csr_tlb_flush_all_req);
        c_discard : cover (o_csr_translation_flush_req && !o_csr_tlb_flush_all_req);
      end
    end
  end
endmodule

bind csr_file tlb_csr_formal flush_ports (.*);
