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

/*
 * RVY capability CSRs (instantiated by csr_file only with riscv_pkg::RVY).
 *
 * With RVY the code-pointer CSRs (mtvec, stvec, mepc, sepc, dpc) and the
 * scratch CSRs (mscratch, sscratch, dscratch0, dscratch1) are capabilities
 * (riscv-cheri riscv-priv-integration.adoc, debug-integration.adoc and
 * csv/CHERI_CSR.csv). csr_file keeps their address halves, with upstream's
 * WARL rules. This module holds the rest of each: the metadata, its derived
 * fields and the capability tag (riscv_pkg::ypcc_t). It also holds the
 * thread identifier capabilities mtidc, stidc and utidc whole, answers
 * the read-only debug root drootc and its selector drootcsel, and forms the
 * capability that ddata reads from the debug module's data registers.
 *
 * Reset. mtvec, stvec, mepc and sepc reset to the Infinite capability; every
 * other capability CSR resets to a null capability with no tag.
 *
 * Writes by a CSR instruction. CSRRW with a register operand writes the whole
 * capability. Every other form writes the address only, by the address-set
 * rule: the capability tag is cleared if the capability is sealed or the new
 * address is outside its Representable Range. In addition:
 *   - mtvec, stvec: both forms apply the address-set rule to the stored
 *     (legalized) address, so a sealed capability never keeps its tag. The
 *     tag is also cleared unless the vector base and, in vectored mode, the
 *     vector of the largest interrupt cause (base + 4 * HiCause) are
 *     representable.
 *   - mepc, sepc, dpc: a written address with bit 0 set cannot be stored
 *     unmodified and clears the tag. A whole write of an even address is
 *     stored as written, so a sealed capability (a sentry) keeps its tag.
 *   - The code-pointer CSRs do not hold a tagged capability with finite
 *     bounds at an invalid (non-canonical) address while fetch translation
 *     is active ("Invalid Virtual Address Handling").
 *   - drootc and drootcsel ignore writes. Only the Root Executable
 *     capability is exposed, so drootcsel is read-only zero.
 *
 * Trap entry. A trap into M or S mode writes the PCC to mepc or sepc, and
 * Debug Mode entry writes it to dpc, with the address set to the saved pc by
 * the address-set rule.
 *
 * The write arms and their priority are those of csr_file's address
 * registers: i_storage_csr_write and i_debug_csr_write are its write
 * strobes, which it raises for every committing CSR instruction, and
 * i_csr_write_intent marks one that writes.
 */
module rvy_csr_caps #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,

    // The committing CSR instruction.
    input logic                       i_storage_csr_write,
    input logic                       i_debug_csr_write,
    input logic                       i_csr_write_intent,
    input logic [               11:0] i_csr_address,
    input logic [                2:0] i_csr_op,
    input logic [riscv_pkg::ValW-1:0] i_csr_write_yval,     // whole rs1 value
    input logic [           XLEN-1:0] i_csr_rmw_keep,       // Zicsr result = (old & keep) | set
    input logic [           XLEN-1:0] i_csr_rmw_set,

    input logic i_fetch_translation_active,

    // Address halves held by csr_file: the current value, and the value this
    // write stores (for mepc, sepc and dpc the Zicsr result before bit 0 is
    // cleared).
    input logic [XLEN-1:0] i_mtvec,
    input logic [XLEN-1:0] i_mtvec_next,
    input logic [XLEN-1:0] i_stvec,
    input logic [XLEN-1:0] i_stvec_next,
    input logic [XLEN-1:0] i_mepc,
    input logic [XLEN-1:0] i_mepc_new_value,
    input logic [XLEN-1:0] i_sepc,
    input logic [XLEN-1:0] i_sepc_new_value,
    input logic [XLEN-1:0] i_dpc,
    input logic [XLEN-1:0] i_dpc_new_value,
    input logic [XLEN-1:0] i_mscratch,
    input logic [XLEN-1:0] i_mscratch_next,
    input logic [XLEN-1:0] i_sscratch,
    input logic [XLEN-1:0] i_sscratch_next,
    input logic [XLEN-1:0] i_dscratch0,
    input logic [XLEN-1:0] i_dscratch0_next,
    input logic [XLEN-1:0] i_dscratch1,
    input logic [XLEN-1:0] i_dscratch1_next,

    // Trap entry: the PCC of the trapping instruction without its address,
    // an address its bounds decode at, and the pc to save.
    input logic                        i_trap_save_m,
    input logic                        i_trap_save_s,
    input logic                        i_trap_enter_d,
    input logic [            XLEN-1:0] i_trap_pc,
    input logic [riscv_pkg::YPccW-1:0] i_pcc,
    input logic [            XLEN-1:0] i_pcc_addr,

    // ddata: the metadata and, in the top bit, the capability tag the debug
    // module presents with data0/data1 (riscv_pkg::DbgDataW above XLEN).
    input logic [riscv_pkg::YMetaW:0] i_dbg_data_cap,

    // Read: csr_file's XLEN read value (zero for the CSRs held here whole),
    // and the value the instruction reads.
    input  logic                       i_csr_read_enable,
    input  logic [           XLEN-1:0] i_csr_read_addr,
    output logic [riscv_pkg::ValW-1:0] o_csr_read_value,

    // The code-pointer CSRs without their addresses, which rvy_pcc installs
    // as the PCC on trap entry (mtvec, stvec) and xRET (mepc, sepc, dpc).
    output logic [riscv_pkg::YPccW-1:0] o_mtvec_cap,
    output logic [riscv_pkg::YPccW-1:0] o_stvec_cap,
    output logic [riscv_pkg::YPccW-1:0] o_mepc_cap,
    output logic [riscv_pkg::YPccW-1:0] o_sepc_cap,
    output logic [riscv_pkg::YPccW-1:0] o_dpc_cap
);

  // The largest interrupt cause trap_unit takes: the Sscofpmf local counter
  // overflow interrupt, 13, whose vectored offset is 52.
  localparam int unsigned HiCause = riscv_pkg::MieLcofBit;

  riscv_pkg::ypcc_t mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q;
  riscv_pkg::ypcc_t mscratch_cap_q, sscratch_cap_q;
  riscv_pkg::ypcc_t mtidc_cap_q, stidc_cap_q, utidc_cap_q;
  riscv_pkg::ypcc_t dpc_cap_q, dscratch0_cap_q, dscratch1_cap_q;
  logic [XLEN-1:0] mtidc_q, stidc_q, utidc_q;

  logic [XLEN-1:0] mtidc_next, stidc_next, utidc_next;
  assign mtidc_next = (mtidc_q & i_csr_rmw_keep) | i_csr_rmw_set;
  assign stidc_next = (stidc_q & i_csr_rmw_keep) | i_csr_rmw_set;
  assign utidc_next = (utidc_q & i_csr_rmw_keep) | i_csr_rmw_set;

  riscv_pkg::yval_t wr_yval;
  riscv_pkg::ypcc_t pcc;
  logic ylen_write;
  assign wr_yval = riscv_pkg::yval_t'(i_csr_write_yval);
  assign pcc = riscv_pkg::ypcc_t'(i_pcc);
  assign ylen_write = (i_csr_op == riscv_pkg::CSR_RW);

  // Whether a code-pointer CSR may hold a tagged capability at addr.
  function automatic logic code_addr_valid(input logic translation_active,
                                           input riscv_pkg::ydrv_t drv,
                                           input logic [XLEN-1:0] addr);
    code_addr_valid = !translation_active || (drv.e == 6'(riscv_pkg::YMaxE)) ||
        riscv_pkg::sv39_va_canonical(addr);
  endfunction

  // The address-set rule: cap, whose bounds decode at old_addr, with its
  // address replaced by new_addr.
  function automatic riscv_pkg::ypcc_t cap_set_addr(
      input riscv_pkg::ypcc_t cap, input logic [XLEN-1:0] old_addr,
      input logic [XLEN-1:0] new_addr, input logic vector_csr, input logic code_csr,
      input logic translation_active);
    logic [XLEN-1:0] base_addr, top_addr;
    logic keep_tag;
    base_addr = {new_addr[XLEN-1:2], 2'b00};
    top_addr = base_addr + XLEN'(4 * HiCause);
    keep_tag = cap.ctag && !cap.meta[riscv_pkg::YMetaCT] &&
        riscv_pkg::yrep_set(old_addr, new_addr, cap.drv) &&
        (!vector_csr ||
         (riscv_pkg::yrep_set(old_addr, base_addr, cap.drv) &&
          (!new_addr[0] || (riscv_pkg::yrep_set(old_addr, top_addr, cap.drv) &&
                            code_addr_valid(translation_active, cap.drv, top_addr))))) &&
        (!code_csr || code_addr_valid(translation_active, cap.drv, new_addr));
    cap_set_addr = {cap.meta, cap.drv, keep_tag};
  endfunction

  // A whole write of value to a CSR that stores stored_addr for it. A
  // capability tag is kept only on a well-formed value.
  function automatic riscv_pkg::ypcc_t cap_full_write(
      input riscv_pkg::yval_t value, input logic [XLEN-1:0] stored_addr,
      input logic vector_csr, input logic code_csr, input logic translation_active);
    riscv_pkg::ypcc_t cap, moved;
    riscv_pkg::ydrv_t drv;
    logic ctag;
    drv = riscv_pkg::yderive(value.meta);
    ctag = value.ctag && !drv.malformed && (riscv_pkg::ydrv(value) == drv);
    cap = {value.meta, drv, ctag};
    moved = cap_set_addr(cap, value.addr, stored_addr, vector_csr, code_csr, translation_active);
    if (vector_csr || (value.addr != stored_addr)) cap_full_write = moved;
    else
      cap_full_write = {
        value.meta,
        drv,
        ctag && (!code_csr || code_addr_valid(translation_active, drv, stored_addr))
      };
  endfunction

  // The next value of each capability CSR if this CSR instruction writes it.
  riscv_pkg::ypcc_t mtvec_wr, stvec_wr, mepc_wr, sepc_wr, dpc_wr;
  riscv_pkg::ypcc_t mscratch_wr, sscratch_wr, dscratch0_wr, dscratch1_wr;
  riscv_pkg::ypcc_t mtidc_wr, stidc_wr, utidc_wr;
  riscv_pkg::ypcc_t trap_pcc, debug_entry_pcc;
  logic ta;
  assign ta = i_fetch_translation_active;
  always_comb begin
    mtvec_wr = ylen_write ? cap_full_write(wr_yval, i_mtvec_next, 1'b1, 1'b1, ta) :
        cap_set_addr(mtvec_cap_q, i_mtvec, i_mtvec_next, 1'b1, 1'b1, ta);
    stvec_wr = ylen_write ? cap_full_write(wr_yval, i_stvec_next, 1'b1, 1'b1, ta) :
        cap_set_addr(stvec_cap_q, i_stvec, i_stvec_next, 1'b1, 1'b1, ta);

    mepc_wr = ylen_write ?
        cap_full_write(wr_yval, {i_mepc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta) :
        cap_set_addr(mepc_cap_q, i_mepc, {i_mepc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta);
    sepc_wr = ylen_write ?
        cap_full_write(wr_yval, {i_sepc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta) :
        cap_set_addr(sepc_cap_q, i_sepc, {i_sepc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta);
    dpc_wr = ylen_write ?
        cap_full_write(wr_yval, {i_dpc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta) :
        cap_set_addr(dpc_cap_q, i_dpc, {i_dpc_new_value[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta);
    // An odd written address clears the capability tag: the written
    // capability's address for a whole write, the Zicsr result otherwise.
    if (ylen_write ? wr_yval.addr[0] : i_mepc_new_value[0]) mepc_wr.ctag = 1'b0;
    if (ylen_write ? wr_yval.addr[0] : i_sepc_new_value[0]) sepc_wr.ctag = 1'b0;
    if (ylen_write ? wr_yval.addr[0] : i_dpc_new_value[0]) dpc_wr.ctag = 1'b0;

    mscratch_wr = ylen_write ? cap_full_write(wr_yval, i_mscratch_next, 1'b0, 1'b0, ta) :
        cap_set_addr(mscratch_cap_q, i_mscratch, i_mscratch_next, 1'b0, 1'b0, ta);
    sscratch_wr = ylen_write ? cap_full_write(wr_yval, i_sscratch_next, 1'b0, 1'b0, ta) :
        cap_set_addr(sscratch_cap_q, i_sscratch, i_sscratch_next, 1'b0, 1'b0, ta);
    dscratch0_wr = ylen_write ? cap_full_write(wr_yval, i_dscratch0_next, 1'b0, 1'b0, ta) :
        cap_set_addr(dscratch0_cap_q, i_dscratch0, i_dscratch0_next, 1'b0, 1'b0, ta);
    dscratch1_wr = ylen_write ? cap_full_write(wr_yval, i_dscratch1_next, 1'b0, 1'b0, ta) :
        cap_set_addr(dscratch1_cap_q, i_dscratch1, i_dscratch1_next, 1'b0, 1'b0, ta);
    mtidc_wr = ylen_write ? cap_full_write(wr_yval, mtidc_next, 1'b0, 1'b0, ta) :
        cap_set_addr(mtidc_cap_q, mtidc_q, mtidc_next, 1'b0, 1'b0, ta);
    stidc_wr = ylen_write ? cap_full_write(wr_yval, stidc_next, 1'b0, 1'b0, ta) :
        cap_set_addr(stidc_cap_q, stidc_q, stidc_next, 1'b0, 1'b0, ta);
    utidc_wr = ylen_write ? cap_full_write(wr_yval, utidc_next, 1'b0, 1'b0, ta) :
        cap_set_addr(utidc_cap_q, utidc_q, utidc_next, 1'b0, 1'b0, ta);

    // The PCC with its address set to the saved pc.
    trap_pcc = cap_set_addr(pcc, i_pcc_addr, i_trap_pc, 1'b0, 1'b1, ta);
    debug_entry_pcc = cap_set_addr(
        pcc, i_pcc_addr, {i_trap_pc[XLEN-1:1], 1'b0}, 1'b0, 1'b1, ta
    );
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      mtvec_cap_q    <= riscv_pkg::YPccRoot;
      stvec_cap_q    <= riscv_pkg::YPccRoot;
      mepc_cap_q     <= riscv_pkg::YPccRoot;
      sepc_cap_q     <= riscv_pkg::YPccRoot;
      mscratch_cap_q <= riscv_pkg::YPccNull;
      sscratch_cap_q <= riscv_pkg::YPccNull;
      mtidc_cap_q    <= riscv_pkg::YPccNull;
      stidc_cap_q    <= riscv_pkg::YPccNull;
      utidc_cap_q    <= riscv_pkg::YPccNull;
      mtidc_q        <= '0;
      stidc_q        <= '0;
      utidc_q        <= '0;
    end else if (i_storage_csr_write) begin
      if (i_csr_write_intent) begin
        unique case (i_csr_address)
          riscv_pkg::CsrMtvec: mtvec_cap_q <= mtvec_wr;
          riscv_pkg::CsrStvec: stvec_cap_q <= stvec_wr;
          riscv_pkg::CsrMepc: mepc_cap_q <= mepc_wr;
          riscv_pkg::CsrSepc: sepc_cap_q <= sepc_wr;
          riscv_pkg::CsrMscratch: mscratch_cap_q <= mscratch_wr;
          riscv_pkg::CsrSscratch: sscratch_cap_q <= sscratch_wr;
          riscv_pkg::CsrMtidc: begin
            mtidc_q     <= mtidc_next;
            mtidc_cap_q <= mtidc_wr;
          end
          riscv_pkg::CsrStidc: begin
            stidc_q     <= stidc_next;
            stidc_cap_q <= stidc_wr;
          end
          riscv_pkg::CsrUtidc: begin
            utidc_q     <= utidc_next;
            utidc_cap_q <= utidc_wr;
          end
          default: ;
        endcase
      end
    end else if (i_trap_save_s) begin
      sepc_cap_q <= trap_pcc;
    end else if (i_trap_save_m) begin
      mepc_cap_q <= trap_pcc;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      dpc_cap_q       <= riscv_pkg::YPccNull;
      dscratch0_cap_q <= riscv_pkg::YPccNull;
      dscratch1_cap_q <= riscv_pkg::YPccNull;
    end else if (i_debug_csr_write) begin
      if (i_csr_write_intent) begin
        unique case (i_csr_address)
          riscv_pkg::CsrDpc: dpc_cap_q <= dpc_wr;
          riscv_pkg::CsrDscratch0: dscratch0_cap_q <= dscratch0_wr;
          riscv_pkg::CsrDscratch1: dscratch1_cap_q <= dscratch1_wr;
          default: ;
        endcase
      end
    end else if (i_trap_enter_d) begin
      dpc_cap_q <= debug_entry_pcc;
    end
  end

  // Read value. csr_file's read multiplexer gives the address of every CSR
  // it holds; the thread identifiers join it here, and drootc and drootcsel
  // read a zero address.
  //
  // ddata reads the capability the debug module presents. Its derived fields
  // are decoded here, and the tag is refused on metadata failing integrity,
  // so the value read is well formed whatever the debug module holds.
  riscv_pkg::ypcc_t ddata_cap;
  riscv_pkg::ydrv_t ddata_drv;
  assign ddata_drv = riscv_pkg::yderive(i_dbg_data_cap[riscv_pkg::YMetaW-1:0]);
  assign ddata_cap = {
    i_dbg_data_cap[riscv_pkg::YMetaW-1:0],
    ddata_drv,
    i_dbg_data_cap[riscv_pkg::YMetaW] && !ddata_drv.malformed
  };

  riscv_pkg::ypcc_t read_cap;
  logic [XLEN-1:0] read_addr;
  always_comb begin
    read_cap  = riscv_pkg::YPccNull;
    read_addr = i_csr_read_addr;
    if (i_csr_read_enable) begin
      unique case (i_csr_address)
        riscv_pkg::CsrMtvec: read_cap = mtvec_cap_q;
        riscv_pkg::CsrStvec: read_cap = stvec_cap_q;
        riscv_pkg::CsrMepc: read_cap = mepc_cap_q;
        riscv_pkg::CsrSepc: read_cap = sepc_cap_q;
        riscv_pkg::CsrMscratch: read_cap = mscratch_cap_q;
        riscv_pkg::CsrSscratch: read_cap = sscratch_cap_q;
        riscv_pkg::CsrDpc: read_cap = dpc_cap_q;
        riscv_pkg::CsrDscratch0: read_cap = dscratch0_cap_q;
        riscv_pkg::CsrDscratch1: read_cap = dscratch1_cap_q;
        riscv_pkg::CsrMtidc: begin
          read_cap  = mtidc_cap_q;
          read_addr = mtidc_q;
        end
        riscv_pkg::CsrStidc: begin
          read_cap  = stidc_cap_q;
          read_addr = stidc_q;
        end
        riscv_pkg::CsrUtidc: begin
          read_cap  = utidc_cap_q;
          read_addr = utidc_q;
        end
        riscv_pkg::CsrDrootc: read_cap = riscv_pkg::YPccRoot;
        riscv_pkg::CsrDdata: read_cap = ddata_cap;
        default: ;
      endcase
    end
  end
  assign o_csr_read_value = riscv_pkg::ValW'({
    read_cap.drv ^ riscv_pkg::YDrvZero, read_cap.ctag, read_cap.meta, read_addr
  });

  assign o_mtvec_cap = mtvec_cap_q;
  assign o_stvec_cap = stvec_cap_q;
  assign o_mepc_cap  = mepc_cap_q;
  assign o_sepc_cap  = sepc_cap_q;
  assign o_dpc_cap   = dpc_cap_q;

`ifdef FORMAL
  // Properties of the rules above, proved by formal/rvy_csr_caps.sby.
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;
  always_ff @(posedge i_clk) if (!f_past_valid) assume (i_rst);

  // What the environment guarantees: the written register value is well
  // formed, its derived fields those of its metadata (cpu_ooo asserts it of
  // every register write); its tag may be set on malformed metadata
  // (a capability load keeps that tag), so the CSRs' own
  // invariant below, a tag implies integrity, rests on cap_full_write. The
  // PCC is well formed with that stronger invariant (rvy_pcc proves it), and
  // csr_file raises one strobe at a time.
  always_comb begin
    assume (riscv_pkg::val_is_wellformed(i_csr_write_yval));
    assume (pcc.drv == riscv_pkg::yderive(pcc.meta));
    assume (!(pcc.ctag && pcc.drv.malformed));
    assume (!(i_storage_csr_write && (i_trap_save_m || i_trap_save_s)));
    assume (!(i_trap_save_m && i_trap_save_s));
    assume (!(i_debug_csr_write && i_trap_enter_d));
  end

  function automatic logic f_wellformed(input riscv_pkg::ypcc_t c);
    f_wellformed = (c.drv == riscv_pkg::yderive(c.meta)) && !(c.ctag && c.drv.malformed);
  endfunction

  logic f_wr_s, f_wr_d;
  assign f_wr_s = i_storage_csr_write && i_csr_write_intent;
  assign f_wr_d = i_debug_csr_write && i_csr_write_intent;

  // A vectored mtvec write whose largest vector, base + 4 * 13, is outside
  // the Representable Range of the capability being written.
  logic [XLEN-1:0] f_mtvec_from;
  riscv_pkg::ydrv_t f_mtvec_drv;
  logic f_mtvec_top_unrep_q;
  assign f_mtvec_from = ylen_write ? wr_yval.addr : i_mtvec;
  assign f_mtvec_drv  = ylen_write ? riscv_pkg::yderive(wr_yval.meta) : mtvec_cap_q.drv;
  always_ff @(posedge i_clk) begin
    f_mtvec_top_unrep_q <= !i_rst && f_wr_s && (i_csr_address == riscv_pkg::CsrMtvec) &&
        i_mtvec_next[0] && !riscv_pkg::yrep_set(
        f_mtvec_from, {i_mtvec_next[XLEN-1:2], 2'b00} + XLEN'(52), f_mtvec_drv
    );
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      // Every capability CSR is well formed in every cycle, from reset: its
      // derived fields are those of its metadata (so a null capability's
      // cached bounds are those of zero metadata) and a tag implies integrity.
      p_mtvec_wellformed : assert (f_wellformed(mtvec_cap_q));
      p_stvec_wellformed : assert (f_wellformed(stvec_cap_q));
      p_mepc_wellformed : assert (f_wellformed(mepc_cap_q));
      p_sepc_wellformed : assert (f_wellformed(sepc_cap_q));
      p_dpc_wellformed : assert (f_wellformed(dpc_cap_q));
      p_mscratch_wellformed : assert (f_wellformed(mscratch_cap_q));
      p_sscratch_wellformed : assert (f_wellformed(sscratch_cap_q));
      p_dscratch0_wellformed : assert (f_wellformed(dscratch0_cap_q));
      p_dscratch1_wellformed : assert (f_wellformed(dscratch1_cap_q));
      p_mtidc_wellformed : assert (f_wellformed(mtidc_cap_q));
      p_stidc_wellformed : assert (f_wellformed(stidc_cap_q));
      p_utidc_wellformed : assert (f_wellformed(utidc_cap_q));
      // A read value is well formed too, so it may be written to a register,
      // and it keeps the CSRs' invariant: its tag implies integrity.
      p_read_wellformed :
      assert (riscv_pkg::val_is_wellformed(o_csr_read_value) &&
              riscv_pkg::val_tag_has_integrity(o_csr_read_value));
    end
    if (f_past_valid && !i_rst && $past(i_rst)) begin
      // Reset values: null capabilities with the bounds of zero metadata,
      // and Infinite code pointers.
      p_reset_null :
      assert ({mscratch_cap_q, sscratch_cap_q, dscratch0_cap_q, dscratch1_cap_q,
               mtidc_cap_q, stidc_cap_q, utidc_cap_q, dpc_cap_q} == {8{riscv_pkg::YPccNull}});
      p_reset_root :
      assert ({mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q} == {4{riscv_pkg::YPccRoot}});
    end
    if (f_past_valid && !i_rst && !$past(i_rst)) begin
      // An odd write to mepc, sepc or dpc clears the capability tag, in both
      // forms of the write.
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrMepc) &&
                (ylen_write ? wr_yval.addr[0] : i_mepc_new_value[0])))
        p_mepc_odd_untagged : assert (!mepc_cap_q.ctag);
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrSepc) &&
                (ylen_write ? wr_yval.addr[0] : i_sepc_new_value[0])))
        p_sepc_odd_untagged : assert (!sepc_cap_q.ctag);
      if ($past(f_wr_d && (i_csr_address == riscv_pkg::CsrDpc) &&
                (ylen_write ? wr_yval.addr[0] : i_dpc_new_value[0])))
        p_dpc_odd_untagged : assert (!dpc_cap_q.ctag);
      // A whole write of an even address to mepc keeps a sentry as written.
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrMepc) && ylen_write &&
                !wr_yval.addr[0] && !i_fetch_translation_active &&
                (i_mepc_new_value == wr_yval.addr)))
        p_mepc_whole_write_kept :
        assert ((mepc_cap_q.meta == $past(wr_yval.meta)) &&
                (mepc_cap_q.ctag == $past(wr_yval.ctag)));
      // mtvec and stvec never hold a tagged sealed capability, nor a tagged
      // one whose largest vector is unrepresentable in vectored mode.
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrMtvec)))
        p_mtvec_never_sealed : assert (!(mtvec_cap_q.ctag && mtvec_cap_q.meta[riscv_pkg::YMetaCT]));
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrStvec)))
        p_stvec_never_sealed : assert (!(stvec_cap_q.ctag && stvec_cap_q.meta[riscv_pkg::YMetaCT]));
      if (f_mtvec_top_unrep_q) p_mtvec_vector_range : assert (!mtvec_cap_q.ctag);
      // A code-pointer CSR written while fetch translation is active does
      // not keep a tag on a finite-bounds capability at an invalid address.
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrStvec) && i_fetch_translation_active &&
                !riscv_pkg::sv39_va_canonical(i_stvec_next)) &&
          (stvec_cap_q.drv.e != 6'(riscv_pkg::YMaxE)))
        p_stvec_invalid_va_untagged : assert (!stvec_cap_q.ctag);
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrSepc) && i_fetch_translation_active &&
                !riscv_pkg::sv39_va_canonical({i_sepc_new_value[XLEN-1:1], 1'b0})) &&
          (sepc_cap_q.drv.e != 6'(riscv_pkg::YMaxE)))
        p_sepc_invalid_va_untagged : assert (!sepc_cap_q.ctag);
      // A write without intent, and a write to another CSR, change nothing.
      if ($past(i_storage_csr_write && !i_csr_write_intent))
        p_read_only_access_keeps :
        assert ({mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q, mscratch_cap_q, sscratch_cap_q,
                 mtidc_cap_q, stidc_cap_q, utidc_cap_q} ==
                $past({mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q, mscratch_cap_q,
                       sscratch_cap_q, mtidc_cap_q, stidc_cap_q, utidc_cap_q}));
      // Trap entry saves the PCC's metadata; its tag survives only if the
      // PCC had it.
      if ($past(i_trap_save_m && !i_storage_csr_write))
        p_trap_saves_pcc_m :
        assert ((mepc_cap_q.meta == $past(pcc.meta)) && (!mepc_cap_q.ctag || $past(pcc.ctag)));
      if ($past(i_trap_save_s && !i_storage_csr_write))
        p_trap_saves_pcc_s :
        assert ((sepc_cap_q.meta == $past(pcc.meta)) && (!sepc_cap_q.ctag || $past(pcc.ctag)));
    end
  end

  // drootc reads the Infinite capability at a zero address whatever was
  // written, and drootcsel reads zero.
  always_comb begin
    if (i_csr_read_enable && (i_csr_address == riscv_pkg::CsrDrootc)) begin
      assume (i_csr_read_addr == '0);
      p_drootc_reads_root :
      assert (o_csr_read_value == riscv_pkg::ValW'(riscv_pkg::YRootVal));
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      c_mepc_sentry : cover (mepc_cap_q.ctag && mepc_cap_q.meta[riscv_pkg::YMetaCT]);
      c_mtvec_untagged : cover (!mtvec_cap_q.ctag);
      c_mtidc_tagged : cover (mtidc_cap_q.ctag);
      c_sepc_from_trap : cover ($past(i_trap_save_s) && sepc_cap_q.ctag);
    end
  end
`endif

endmodule : rvy_csr_caps
