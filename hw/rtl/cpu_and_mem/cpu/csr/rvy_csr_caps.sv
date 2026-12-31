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
 * Zyhybrid. In Integer Pointer Mode (which a clear Y enable implies) the
 * CSRs RVY widens (the code-pointer and scratch CSRs, the Debug Mode ones
 * included) are accessed at XLEN: a read gives the address with zero
 * metadata and no tag, and every write, CSRRW included, sets the address by
 * the address-set rule, an odd mepc, sepc or dpc address included (the
 * Sail's handle_csr_op and xepc_xlen_write_is_integer). The CSRs RVY and
 * Zyhybrid add (the thread identifiers, the debug root, ddc and dddc) stay
 * capabilities in both modes, and so does ddata, the debug module's data
 * registers, which is not an architectural CSR: abstract commands move a
 * whole capability through it in either mode. Debug Mode runs in the mode
 * of drootc's P bit, Integer Pointer Mode from reset; a YMODESW in Debug
 * Mode changes both (debug-integration.adoc, "Integrating Zyhybrid with
 * Sdext"), so a debugger that needs dpc or the scratch CSRs whole switches
 * Debug Mode to Capability Pointer Mode once. The mode changes only at a
 * flush, so it is the same at the head and at commit.
 *
 * ddc (Zyhybrid) authorises data accesses in Integer Pointer Mode; this
 * module also gives its decode for that check, registered. dddc holds it
 * in Debug Mode, whose entry gives ddc the root at the same address.
 *
 * The write arms and their priority are those of csr_file's address
 * registers: i_storage_csr_write and i_debug_csr_write are its write
 * strobes, which it raises for every committing CSR instruction, and
 * i_csr_write_intent marks one that writes.
 *
 * The write is decided before commit, off the commit path.
 * A CSR instruction waits at the ROB head from its start to its retirement
 * and commits (the strobes) in the cycle after it retires. The head's CSR
 * address, op and value (i_head_csr_*) are registered every cycle (stage 0);
 * with the CSR state they give the capability to write, its addresses and
 * the first half of each check (stage 1); the commit cycle finishes the
 * checks and writes (stage 2). This relies on cpu_ooo's contract: when a
 * write happens in cycle t, the head in cycle t - 2 was the committing CSR
 * with the same address, op and value, and no CSR state changed at the end
 * of cycle t - 1 (CSRs commit one at a time, and a take in t - 1 flushes,
 * which suppresses the write). cpu_ooo asserts it; the formal properties
 * below assume it.
 */
module rvy_csr_caps #(
    parameter int unsigned XLEN = riscv_pkg::XLEN
) (
    input logic i_clk,
    input logic i_rst,

    // The committing CSR instruction: the write strobes and its intent. Its
    // address also selects the read value; its op and value are read only by
    // the formal properties (the write itself comes from the head, below).
    input logic                       i_storage_csr_write,
    input logic                       i_debug_csr_write,
    input logic                       i_csr_write_intent,
    input logic [               11:0] i_csr_address,
    input logic [                2:0] i_csr_op,
    input logic [riscv_pkg::ValW-1:0] i_csr_write_yval,     // whole rs1 value

    // The CSR instruction at the ROB head, every cycle: its address, op
    // (funct3, [1:0] = 0 for a pure read) and value (the whole rs1 value, or
    // the zero-extended immediate).
    input logic [               11:0] i_head_csr_address,
    input logic [                2:0] i_head_csr_op,
    input logic [riscv_pkg::ValW-1:0] i_head_csr_yval,

    input logic i_fetch_translation_active,

    // Current address halves held by csr_file.
    input logic [XLEN-1:0] i_mtvec,
    input logic [XLEN-1:0] i_stvec,
    input logic [XLEN-1:0] i_mepc,
    input logic [XLEN-1:0] i_sepc,
    input logic [XLEN-1:0] i_dpc,
    input logic [XLEN-1:0] i_mscratch,
    input logic [XLEN-1:0] i_sscratch,
    input logic [XLEN-1:0] i_dscratch0,
    input logic [XLEN-1:0] i_dscratch1,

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
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Integer Pointer Mode.
    ,
    input logic i_int_mode,
    // ddc, the default data capability, decoded for the integer-pointer-mode
    // data access check (riscv_pkg::yaccess_decode) and its load and store
    // rules, both registered a cycle after ddc changes; o_ddc_settling is set
    // in that cycle.
    output riscv_pkg::yacc_t  o_ddc_acc,
    output riscv_pkg::yauth_t o_ddc_yauth,
    output logic              o_ddc_settling,
    // Debug Mode (debug-integration.adoc, "Integrating Zyhybrid with
    // Sdext"): Debug Mode is active, DRET leaves it, and the registered
    // commit of a YMODESW with the mode it names (1 for Integer Pointer
    // Mode). o_drootc_int is the P bit of drootc, the mode Debug Mode runs
    // in from its entry.
    input  logic              i_debug_mode,
    input  logic              i_dret,
    input  logic              i_modesw_commit,
    input  logic              i_modesw_int,
    output logic              o_drootc_int
`endif
);

  // The largest interrupt cause trap_unit takes: the Sscofpmf local counter
  // overflow interrupt, 13, whose vectored offset is 52.
  localparam int unsigned HiCause = riscv_pkg::MieLcofBit;

  riscv_pkg::ypcc_t mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q;
  riscv_pkg::ypcc_t mscratch_cap_q, sscratch_cap_q;
  riscv_pkg::ypcc_t mtidc_cap_q, stidc_cap_q, utidc_cap_q;
  riscv_pkg::ypcc_t dpc_cap_q, dscratch0_cap_q, dscratch1_cap_q;
  logic [XLEN-1:0] mtidc_q, stidc_q, utidc_q;
`ifdef FROST_RVY_HYBRID
  // Zyhybrid: ddc and dddc, held whole like the thread identifiers.
  riscv_pkg::ypcc_t ddc_cap_q, dddc_cap_q;
  logic [XLEN-1:0] ddc_q, dddc_q;
`endif

  riscv_pkg::ypcc_t pcc;
  assign pcc = riscv_pkg::ypcc_t'(i_pcc);

  // Whether a code-pointer CSR may hold a tagged capability at addr.
  function automatic logic code_addr_valid(input logic translation_active,
                                           input riscv_pkg::ydrv_t drv,
                                           input logic [XLEN-1:0] addr);
    code_addr_valid = !translation_active || (drv.e == 6'(riscv_pkg::YMaxE)) ||
        riscv_pkg::sv39_va_canonical(addr);
  endfunction

  // Select a window on a 16-bit boundary with the high bits of E.
  // In parallel its low 4 bits align R and the mask. Comparing
  // the masked window to the shifted R compares exactly the YMW
  // bits starting at E, including zero fill above the address.
  localparam int unsigned MidW = riscv_pkg::YMW + 15;
  function automatic logic below_r(input logic [MidW-1:0] group_bits, input riscv_pkg::ydrv_t d);
    logic [MidW-1:0] mask, threshold;
    mask = MidW'({riscv_pkg::YMW{1'b1}}) << d.e[3:0];
    threshold = MidW'(d.r) << d.e[3:0];
    below_r = (group_bits & mask) < threshold;
  endfunction
  function automatic logic [MidW-1:0] mid_group(input logic [XLEN-1:0] addr,
                                               input riscv_pkg::ydrv_t d);
    mid_group = MidW'(addr >> {d.e[5:4], 4'b0000});
  endfunction

  // riscv_pkg::yrep_set(a, b, d) in two halves, for a check whose a and d
  // are known a cycle before b. Register the window and prefix of a
  // and compare both mantissas with R together in the second half.
  // rep_fin(rep_pre(a, d), b, d) equals yrep_set(a, b, d).
  typedef struct packed {
    logic [MidW-1:0] mid;
    logic [XLEN-1:0] x;
  } rep_pre_t;
  function automatic logic [XLEN-1:0] rep_hi_mask(input riscv_pkg::ydrv_t d);
    rep_hi_mask = (~(XLEN'(0)) << riscv_pkg::YMW) << d.e;
  endfunction
  function automatic rep_pre_t rep_pre(input logic [XLEN-1:0] a, input riscv_pkg::ydrv_t d);
    rep_pre = {mid_group(a, d), a & rep_hi_mask(d)};
  endfunction
  function automatic logic rep_fin(input rep_pre_t pre, input logic [XLEN-1:0] b,
                                   input riscv_pkg::ydrv_t d);
    logic b_hi, same;
    logic [XLEN-1:0] p, z;
    b_hi = below_r(mid_group(b, d), d);
    p = (XLEN'(1) << riscv_pkg::YMW) << d.e;
    z = b & rep_hi_mask(d);
    if (below_r(pre.mid, d) == b_hi) same = (pre.x == z);
    else if (b_hi) same = riscv_pkg::ysum_eq(pre.x, p, z);
    else same = riscv_pkg::ysum_eq(z, p, pre.x);
    rep_fin = !d.malformed && ((d.e >= 6'd50) || same);
  endfunction

  // ---------------------------------------------------------------------------
  // The CSR write, decided before commit
  // ---------------------------------------------------------------------------
  // A CSR instruction writes at most one CSR, so one datapath serves all
  // twelve written capability CSRs, which a one-hot names (drootc and
  // drootcsel ignore writes and are not in it).
`ifdef FROST_RVY_HYBRID
  // With Zyhybrid, ddc and dddc are the thirteenth and fourteenth.
  localparam int unsigned NCaps = 14;
  localparam int unsigned KDdc = 12, KDddc = 13;
`else
  localparam int unsigned NCaps = 12;
`endif
  localparam int unsigned KMtvec = 0, KStvec = 1, KMepc = 2, KSepc = 3, KDpc = 4;
  localparam int unsigned KMscratch = 5, KSscratch = 6, KDscratch0 = 7, KDscratch1 = 8;
  localparam int unsigned KMtidc = 9, KStidc = 10, KUtidc = 11;

  function automatic logic [NCaps-1:0] cap_onehot(input logic [11:0] addr);
    cap_onehot = '0;
    unique case (addr)
      riscv_pkg::CsrMtvec: cap_onehot[KMtvec] = 1'b1;
      riscv_pkg::CsrStvec: cap_onehot[KStvec] = 1'b1;
      riscv_pkg::CsrMepc: cap_onehot[KMepc] = 1'b1;
      riscv_pkg::CsrSepc: cap_onehot[KSepc] = 1'b1;
      riscv_pkg::CsrDpc: cap_onehot[KDpc] = 1'b1;
      riscv_pkg::CsrMscratch: cap_onehot[KMscratch] = 1'b1;
      riscv_pkg::CsrSscratch: cap_onehot[KSscratch] = 1'b1;
      riscv_pkg::CsrDscratch0: cap_onehot[KDscratch0] = 1'b1;
      riscv_pkg::CsrDscratch1: cap_onehot[KDscratch1] = 1'b1;
      riscv_pkg::CsrMtidc: cap_onehot[KMtidc] = 1'b1;
      riscv_pkg::CsrStidc: cap_onehot[KStidc] = 1'b1;
      riscv_pkg::CsrUtidc: cap_onehot[KUtidc] = 1'b1;
`ifdef FROST_RVY_HYBRID
      riscv_pkg::CsrDdc: cap_onehot[KDdc] = 1'b1;
      riscv_pkg::CsrDddc: cap_onehot[KDddc] = 1'b1;
`endif
      default: ;
    endcase
  endfunction

  // Stage 0: the head's CSR instruction, registered every cycle. The target
  // is decoded here; the op keeps funct3 (CSRRW, funct3 001, is the only
  // whole-capability write).
  logic [NCaps-1:0] s0_hot;
  logic [2:0] s0_op;
  riscv_pkg::yval_t s0_yval;
  always_ff @(posedge i_clk) begin
    s0_hot  <= cap_onehot(i_head_csr_address);
    s0_op   <= i_head_csr_op;
    s0_yval <= riscv_pkg::yval_t'(i_head_csr_yval);
  end

  // Stage 1: the CSR state is read, and the capability this write moves, the
  // address its bounds decode at (from), the address the CSR stores (to,
  // with each class's WARL bit cleared as csr_file stores it), the largest
  // vector, the stored address's code-pointer check and the aligned
  // fields of the old address for the Representable Range checks are
  // registered.
  //   - CSRRW writes the whole value: its derived fields are recomputed and
  //     its tag dropped on metadata failing integrity or derived fields that
  //     disagree. Every other form moves the CSR's current capability.
  //   - to is the Zicsr result (csr_file's masks: funct3[1:0] 01 writes,
  //     10 sets, 11 clears, 00 keeps), for CSRRW the written address.
  //   - A whole write that stores its address unchanged (not a trap vector)
  //     keeps the value as written; otherwise the address-set rule applies.
  //   - mepc, sepc and dpc: an odd written address clears the tag.
  // Just after a save, the bank supplies the saved metadata with
  // a zero tag. Each read path merges the checked tag separately
  // using the same CSR address and access width as the bank lookup.
  riscv_pkg::ypcc_t mepc_base, sepc_base, dpc_base;
  riscv_pkg::ypcc_t saved_pcc_q, trap_pcc, debug_entry_pcc;
  logic saved_m_q, saved_s_q, saved_d_q;

  function automatic logic saved_tag(input logic m, input logic s, input logic d);
    saved_tag = (((m && saved_m_q) || (s && saved_s_q)) && trap_pcc.ctag) ||
        (d && saved_d_q && debug_entry_pcc.ctag);
  endfunction

  riscv_pkg::ypcc_t c1_old_cap, c1_cap;
  logic [XLEN-1:0] c1_old_addr, c1_from, c1_rmw, c1_to, c1_top;
  logic c1_ylen, c1_vector, c1_code, c1_epc;
  riscv_pkg::ydrv_t c1_val_drv;
  always_comb begin
    // The target's current capability and address (a one-hot select).
    c1_old_cap = ({riscv_pkg::YPccW{s0_hot[KMtvec]}} & mtvec_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KStvec]}} & stvec_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KMepc]}} & mepc_base) |
        ({riscv_pkg::YPccW{s0_hot[KSepc]}} & sepc_base) |
        ({riscv_pkg::YPccW{s0_hot[KDpc]}} & dpc_base) |
        ({riscv_pkg::YPccW{s0_hot[KMscratch]}} & mscratch_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KSscratch]}} & sscratch_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KDscratch0]}} & dscratch0_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KDscratch1]}} & dscratch1_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KMtidc]}} & mtidc_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KStidc]}} & stidc_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KUtidc]}} & utidc_cap_q);
`ifdef FROST_RVY_HYBRID
    c1_old_cap = c1_old_cap | ({riscv_pkg::YPccW{s0_hot[KDdc]}} & ddc_cap_q) |
        ({riscv_pkg::YPccW{s0_hot[KDddc]}} & dddc_cap_q);
`endif
    c1_old_addr = ({XLEN{s0_hot[KMtvec]}} & i_mtvec) | ({XLEN{s0_hot[KStvec]}} & i_stvec) |
        ({XLEN{s0_hot[KMepc]}} & i_mepc) | ({XLEN{s0_hot[KSepc]}} & i_sepc) |
        ({XLEN{s0_hot[KDpc]}} & i_dpc) | ({XLEN{s0_hot[KMscratch]}} & i_mscratch) |
        ({XLEN{s0_hot[KSscratch]}} & i_sscratch) | ({XLEN{s0_hot[KDscratch0]}} & i_dscratch0) |
        ({XLEN{s0_hot[KDscratch1]}} & i_dscratch1) | ({XLEN{s0_hot[KMtidc]}} & mtidc_q) |
        ({XLEN{s0_hot[KStidc]}} & stidc_q) | ({XLEN{s0_hot[KUtidc]}} & utidc_q);
`ifdef FROST_RVY_HYBRID
    c1_old_addr = c1_old_addr | ({XLEN{s0_hot[KDdc]}} & ddc_q) | ({XLEN{s0_hot[KDddc]}} & dddc_q);
`endif

`ifdef FROST_RVY_HYBRID
    c1_ylen = (s0_op == riscv_pkg::CSR_RW) &&
        (!i_int_mode || s0_hot[KMtidc] || s0_hot[KStidc] || s0_hot[KUtidc] || s0_hot[KDdc] ||
         s0_hot[KDddc]);
`else
    c1_ylen = (s0_op == riscv_pkg::CSR_RW);
`endif
    c1_vector = s0_hot[KMtvec] || s0_hot[KStvec];
    c1_epc = s0_hot[KMepc] || s0_hot[KSepc] || s0_hot[KDpc];
    c1_code = c1_vector || c1_epc;

    c1_val_drv = riscv_pkg::yderive(s0_yval.meta);
    c1_cap = c1_ylen ? {s0_yval.meta, c1_val_drv,
                        s0_yval.ctag && !c1_val_drv.malformed &&
                        (riscv_pkg::ydrv(s0_yval) == c1_val_drv)} : c1_old_cap;
    if (!c1_ylen) begin
      c1_cap.ctag = c1_cap.ctag || saved_tag(s0_hot[KMepc], s0_hot[KSepc], s0_hot[KDpc]);
    end
    c1_from = c1_ylen ? s0_yval.addr : c1_old_addr;

    unique case (s0_op[1:0])
      2'b01:   c1_rmw = s0_yval.addr;
      2'b10:   c1_rmw = c1_old_addr | s0_yval.addr;
      2'b11:   c1_rmw = c1_old_addr & ~s0_yval.addr;
      default: c1_rmw = c1_old_addr;
    endcase
    c1_to = c1_rmw;
    if (c1_vector) c1_to[1] = 1'b0;
    if (c1_epc) c1_to[0] = 1'b0;
    c1_top = {c1_to[XLEN-1:2], 2'b00} + XLEN'(4 * HiCause);
  end

  logic [NCaps-1:0] s1_hot;
  riscv_pkg::ypcc_t s1_cap;
  logic [XLEN-1:0] s1_to, s1_top;
  rep_pre_t s1_rep_pre;
  logic s1_check_lsb, s1_odd, s1_whole, s1_to_valid, s1_ta;
  always_ff @(posedge i_clk) begin
    s1_hot <= s0_hot;
    s1_cap <= c1_cap;
    s1_to <= c1_to;
    s1_top <= c1_top;
    s1_rep_pre <= rep_pre(c1_from, c1_cap.drv);
    // A vector CSR checks the aligned base. Preserve the mode bit
    // separately in s1_to for the write and the highest vector check.
    s1_check_lsb <= !c1_vector && c1_to[0];
`ifdef FROST_RVY_HYBRID
    s1_odd <= c1_epc && c1_rmw[0] && !i_int_mode;
`else
    s1_odd <= c1_epc && c1_rmw[0];
`endif
    // For CSRRW, to is the written address with the class's WARL bit
    // cleared, so it differs from from exactly for an odd mepc/sepc/dpc.
    s1_whole <= c1_ylen && !c1_vector && !(c1_epc && s0_yval.addr[0]);
    s1_to_valid <= !c1_code || code_addr_valid(i_fetch_translation_active, c1_cap.drv, c1_to);
    s1_ta <= i_fetch_translation_active;
  end

  // Stage 2 (the commit cycle) completes the Representable Range
  // checks, the largest vector's address check and the capability tag.
  riscv_pkg::ypcc_t csr_wr, vector_wr;
  logic wr_keep_tag;
  always_comb begin
    // In direct mode the stored address is the base. In vectored mode
    // it is base + 1. If both base and base + 4 * HiCause are in the
    // representable range, so is base + 1, even across address wrap.
    // The range and any gap are wider than the vector table. See
    // p_vector_mode_representable in rvy_rep_set_equiv.
    wr_keep_tag = s1_cap.ctag && !s1_cap.meta[riscv_pkg::YMetaCT] &&
        rep_fin(s1_rep_pre, {s1_to[XLEN-1:1], s1_check_lsb}, s1_cap.drv) && s1_to_valid;
    csr_wr = {s1_cap.meta, s1_cap.drv,
              !s1_odd && (s1_whole ? (s1_cap.ctag && s1_to_valid) : wr_keep_tag)};
    vector_wr = {s1_cap.meta, s1_cap.drv,
                 wr_keep_tag && (!s1_to[0] || (rep_fin(s1_rep_pre, s1_top, s1_cap.drv) &&
                    code_addr_valid(s1_ta, s1_cap.drv, s1_top)))};
  end

  // The interrupt decision selects the saved PC late. Capture it on
  // the save edge along with the source of the address change. In the
  // first cycle after entry the saved PCC supplies the metadata and
  // checked tag. Write both back to the individual EPC unless
  // a CSR write replaces it. Another save forwards the newer word as
  // the previous one writes back. Only the flags need the late save
  // decision, even when the same EPC is saved on consecutive cycles.
  riscv_pkg::ypcc_t mepc_raw_q, sepc_raw_q, dpc_raw_q;
  logic [XLEN-1:0] saved_from_q, saved_pc_q;
  logic saved_ta_q;
  wire save_m = !i_storage_csr_write && !i_trap_save_s && i_trap_save_m;
  wire save_s = !i_storage_csr_write && i_trap_save_s;
  wire save_d = !i_debug_csr_write && i_trap_enter_d;

  always_ff @(posedge i_clk) begin
    saved_m_q <= !i_rst && save_m;
    saved_s_q <= !i_rst && save_s;
    saved_d_q <= !i_rst && save_d;
    saved_pcc_q <= pcc;
    saved_from_q <= i_pcc_addr;
    saved_pc_q <= i_trap_pc;
    saved_ta_q <= i_fetch_translation_active;
  end
  // Use the same Representable Range check for a saved PCC. The
  // save path has both addresses together, so use both halves here.
  function automatic riscv_pkg::ypcc_t checked_pcc(input logic [XLEN-1:0] pc);
    riscv_pkg::ypcc_t value;
    value = saved_pcc_q;
    value.ctag = saved_pcc_q.ctag && !saved_pcc_q.meta[riscv_pkg::YMetaCT] &&
        rep_fin(rep_pre(saved_from_q, saved_pcc_q.drv), pc, saved_pcc_q.drv) &&
        code_addr_valid(saved_ta_q, saved_pcc_q.drv, pc);
    checked_pcc = value;
  endfunction
  assign trap_pcc = checked_pcc(saved_pc_q);
  assign debug_entry_pcc = checked_pcc({saved_pc_q[XLEN-1:1], 1'b0});
  always_comb begin
    mepc_base = saved_m_q ? {saved_pcc_q.meta, saved_pcc_q.drv, 1'b0} : mepc_raw_q;
    sepc_base = saved_s_q ? {saved_pcc_q.meta, saved_pcc_q.drv, 1'b0} : sepc_raw_q;
    dpc_base = saved_d_q ? {saved_pcc_q.meta, saved_pcc_q.drv, 1'b0} : dpc_raw_q;
    mepc_cap_q = mepc_base;
    sepc_cap_q = sepc_base;
    dpc_cap_q = dpc_base;
    if (saved_m_q) mepc_cap_q.ctag = trap_pcc.ctag;
    if (saved_s_q) sepc_cap_q.ctag = trap_pcc.ctag;
    if (saved_d_q) dpc_cap_q.ctag = debug_entry_pcc.ctag;
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      mepc_raw_q <= riscv_pkg::YPccRoot;
      sepc_raw_q <= riscv_pkg::YPccRoot;
      dpc_raw_q <= riscv_pkg::YPccNull;
    end else begin
      if (i_storage_csr_write && i_csr_write_intent && s1_hot[KMepc]) mepc_raw_q <= csr_wr;
      else if (saved_m_q) mepc_raw_q <= trap_pcc;
      if (i_storage_csr_write && i_csr_write_intent && s1_hot[KSepc]) sepc_raw_q <= csr_wr;
      else if (saved_s_q) sepc_raw_q <= trap_pcc;
      if (i_debug_csr_write && i_csr_write_intent && s1_hot[KDpc]) dpc_raw_q <= csr_wr;
      else if (saved_d_q) dpc_raw_q <= debug_entry_pcc;
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      mtvec_cap_q    <= riscv_pkg::YPccRoot;
      stvec_cap_q    <= riscv_pkg::YPccRoot;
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
        if (s1_hot[KMtvec]) mtvec_cap_q <= vector_wr;
        if (s1_hot[KStvec]) stvec_cap_q <= vector_wr;
        if (s1_hot[KMscratch]) mscratch_cap_q <= csr_wr;
        if (s1_hot[KSscratch]) sscratch_cap_q <= csr_wr;
        if (s1_hot[KMtidc]) begin
          mtidc_q     <= s1_to;
          mtidc_cap_q <= csr_wr;
        end
        if (s1_hot[KStidc]) begin
          stidc_q     <= s1_to;
          stidc_cap_q <= csr_wr;
        end
        if (s1_hot[KUtidc]) begin
          utidc_q     <= s1_to;
          utidc_cap_q <= csr_wr;
        end
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      dscratch0_cap_q <= riscv_pkg::YPccNull;
      dscratch1_cap_q <= riscv_pkg::YPccNull;
    end else if (i_debug_csr_write) begin
      if (i_csr_write_intent) begin
        if (s1_hot[KDscratch0]) dscratch0_cap_q <= csr_wr;
        if (s1_hot[KDscratch1]) dscratch1_cap_q <= csr_wr;
      end
    end
  end

`ifdef FROST_RVY_HYBRID
  // ddc (Zyhybrid, riscv-hybrid-integration.adoc): reset to the Infinite
  // capability at address zero (the Sail's root_cap), written like the
  // thread identifiers: CSRRW with a register operand writes the whole
  // capability in both pointer modes, dropping the tag of metadata failing
  // integrity; every other form sets the address by the address-set rule.
  // It has no invalid-address rule of its own: the data access check tests
  // the access's addresses (riscv_pkg::yaccess_range_ok).
  logic ddc_write;
  assign ddc_write = i_storage_csr_write && i_csr_write_intent && s1_hot[KDdc];
  //
  // Debug Mode entry saves ddc in dddc and sets ddc to the root with its
  // address unchanged (the Infinite capability, the only root, which every
  // address leaves representable); DRET restores ddc from dddc, which the
  // debugger may have rewritten. dddc is written like ddc and resets to a
  // null capability.
  logic dddc_write;
  assign dddc_write = i_debug_csr_write && i_csr_write_intent && s1_hot[KDddc];
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      ddc_cap_q <= riscv_pkg::YPccRoot;
      ddc_q     <= '0;
    end else if (ddc_write) begin
      ddc_q     <= s1_to;
      ddc_cap_q <= csr_wr;
    end else if (i_trap_enter_d) begin
      ddc_cap_q <= riscv_pkg::YPccRoot;
    end else if (i_dret) begin
      ddc_cap_q <= dddc_cap_q;
      ddc_q     <= dddc_q;
    end
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      dddc_cap_q <= riscv_pkg::YPccNull;
      dddc_q     <= '0;
    end else if (dddc_write) begin
      dddc_q     <= s1_to;
      dddc_cap_q <= csr_wr;
    end else if (i_trap_enter_d) begin
      dddc_cap_q <= ddc_cap_q;
      dddc_q     <= ddc_q;
    end
  end

  // drootc's P bit: the pointer mode Debug Mode enters in, Integer Pointer
  // Mode from reset. Only a YMODESW committing in Debug Mode changes it,
  // together with the current mode (rvy_pcc installs the PCC with the same
  // P); Debug Mode then keeps that mode on every later entry.
  logic drootc_int_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) drootc_int_q <= 1'b1;
    else if (i_modesw_commit && i_debug_mode) drootc_int_q <= i_modesw_int;
  end
  assign o_drootc_int = drootc_int_q;
  riscv_pkg::ypcc_t drootc_cap;
  always_comb begin
    drootc_cap = riscv_pkg::YPccRoot;
    drootc_cap.meta[riscv_pkg::YMetaP] = drootc_int_q;
  end

  // The data access check's view of ddc, decoded from the registers above
  // a cycle later, so that the decode is not in series with the access
  // check. In that cycle no data access issues: a CSR instruction holds
  // dispatch until it commits (cpu_ooo, csr_in_flight), so nothing younger
  // is in MEM_RS when it writes ddc. Debug Mode entry and DRET, which also
  // change ddc, flush everything in that cycle. tomasulo_wrapper asserts it
  // with o_ddc_settling.
  riscv_pkg::yval_t ddc_val;
  assign ddc_val = {ddc_cap_q.drv ^ riscv_pkg::YDrvZero, ddc_cap_q.ctag, ddc_cap_q.meta, ddc_q};
  riscv_pkg::yacc_t ddc_acc_q, ddc_decode;
  always_comb begin
    ddc_decode = riscv_pkg::yaccess_decode(ddc_val);
    // The exponent identifies infinite bounds directly after integrity
    // checking (rvy_inf_equiv), independently of prefix correction.
    ddc_decode.infinite = !ddc_cap_q.drv.malformed &&
        (ddc_cap_q.drv.e == 6'(riscv_pkg::YMaxE));
  end
  riscv_pkg::yauth_t ddc_yauth_q;
  logic ddc_settling_q;
  always_ff @(posedge i_clk) begin
    ddc_acc_q <= ddc_decode;
    ddc_yauth_q <= riscv_pkg::yauth_of(ddc_cap_q.meta, ddc_cap_q.drv.malformed);
    ddc_settling_q <= i_rst || ddc_write || i_trap_enter_d || i_dret;
  end
  assign o_ddc_acc = ddc_acc_q;
  assign o_ddc_yauth = ddc_yauth_q;
  assign o_ddc_settling = ddc_settling_q;
`endif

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
        riscv_pkg::CsrMepc: read_cap = mepc_base;
        riscv_pkg::CsrSepc: read_cap = sepc_base;
        riscv_pkg::CsrMscratch: read_cap = mscratch_cap_q;
        riscv_pkg::CsrSscratch: read_cap = sscratch_cap_q;
        riscv_pkg::CsrDpc: read_cap = dpc_base;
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
`ifdef FROST_RVY_HYBRID
        riscv_pkg::CsrDdc: begin
          read_cap  = ddc_cap_q;
          read_addr = ddc_q;
        end
        riscv_pkg::CsrDddc: begin
          read_cap  = dddc_cap_q;
          read_addr = dddc_q;
        end
`endif
        default: ;
      endcase
`ifdef FROST_RVY_HYBRID
      if (i_int_mode && (i_csr_address != riscv_pkg::CsrMtidc) &&
          (i_csr_address != riscv_pkg::CsrStidc) && (i_csr_address != riscv_pkg::CsrUtidc) &&
          (i_csr_address != riscv_pkg::CsrDrootc) && (i_csr_address != riscv_pkg::CsrDdata) &&
          (i_csr_address != riscv_pkg::CsrDdc) && (i_csr_address != riscv_pkg::CsrDddc))
        read_cap = riscv_pkg::YPccNull;
      if (i_csr_address == riscv_pkg::CsrDrootc) read_cap = drootc_cap;
`endif
    end
  end
  // An address-only read must also suppress the forwarded tag.
`ifdef FROST_RVY_HYBRID
  wire read_epc = i_csr_read_enable && !i_int_mode;
`else
  wire read_epc = i_csr_read_enable;
`endif
  wire read_tag = read_cap.ctag || (read_epc && saved_tag(
      i_csr_address == riscv_pkg::CsrMepc, i_csr_address == riscv_pkg::CsrSepc,
      i_csr_address == riscv_pkg::CsrDpc));
  assign o_csr_read_value = riscv_pkg::ValW'({
    read_cap.drv ^ riscv_pkg::YDrvZero, read_tag, read_cap.meta, read_addr
  });

  assign o_mtvec_cap = mtvec_cap_q;
  assign o_stvec_cap = stvec_cap_q;
  assign o_mepc_cap  = mepc_cap_q;
  assign o_sepc_cap  = sepc_cap_q;
  assign o_dpc_cap   = dpc_cap_q;

`ifdef FORMAL
  // Properties of the rules above, proved by formal/rvy_csr_caps.sby.
  // Check the full saved PCC against the package address-set rule.
  function automatic riscv_pkg::ypcc_t f_saved_pcc(input logic [XLEN-1:0] pc);
    logic keep_tag;
    keep_tag = pcc.ctag && !pcc.meta[riscv_pkg::YMetaCT] &&
        riscv_pkg::yrep_set(i_pcc_addr, pc, pcc.drv) &&
        code_addr_valid(i_fetch_translation_active, pcc.drv, pc);
    f_saved_pcc = {pcc.meta, pcc.drv, keep_tag};
  endfunction
  riscv_pkg::ypcc_t f_epc, f_debug_epc;
  assign f_epc = f_saved_pcc(i_trap_pc);
  assign f_debug_epc = f_saved_pcc({i_trap_pc[XLEN-1:1], 1'b0});
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;
  always_ff @(posedge i_clk) if (!f_past_valid) assume (i_rst);

  // What the environment guarantees: the written register value is well
  // formed, its derived fields those of its metadata (cpu_ooo asserts it of
  // every register write); its tag may be set on malformed metadata
  // (a capability load keeps that tag), so the CSRs' own
  // invariant below, a tag implies integrity, rests on the whole write's
  // integrity check. The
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

  // cpu_ooo's contract for the write decided before commit (header comment):
  // a write in cycle t follows the same CSR instruction at the head in t - 2
  // and a cycle t - 1 that changes no CSR state, and none happens in the two
  // cycles after reset.
  // Integer Pointer Mode (Zyhybrid only).
  logic f_int;
`ifdef FROST_RVY_HYBRID
  assign f_int = i_int_mode;
`else
  assign f_int = 1'b0;
`endif
  wire f_read_tag = o_csr_read_value[XLEN+riscv_pkg::YMetaW];
  logic [1:0] f_since_rst;
  logic [11:0] f_head_addr_q1, f_head_addr_q2;
  logic [2:0] f_head_op_q1, f_head_op_q2;
  logic [riscv_pkg::ValW-1:0] f_head_yval_q1, f_head_yval_q2;
  logic f_event_q1, f_ta_q1, f_int_q1, f_int_q2;
  logic [9*XLEN-1:0] f_addrs, f_addrs_q1;
  assign f_addrs = {
    i_mtvec, i_stvec, i_mepc, i_sepc, i_dpc, i_mscratch, i_sscratch, i_dscratch0, i_dscratch1
  };
  always_ff @(posedge i_clk) begin
    f_since_rst <= i_rst ? 2'd0 : ((f_since_rst == 2'd2) ? 2'd2 : f_since_rst + 2'd1);
    f_head_addr_q1 <= i_head_csr_address;
    f_head_addr_q2 <= f_head_addr_q1;
    f_head_op_q1 <= i_head_csr_op;
    f_head_op_q2 <= f_head_op_q1;
    f_head_yval_q1 <= i_head_csr_yval;
    f_head_yval_q2 <= f_head_yval_q1;
    f_event_q1 <= i_storage_csr_write || i_debug_csr_write || i_trap_save_m || i_trap_save_s ||
        i_trap_enter_d;
    f_ta_q1 <= i_fetch_translation_active;
    f_int_q1 <= f_int;
    f_int_q2 <= f_int_q1;
    f_addrs_q1 <= f_addrs;
  end
  always_comb begin
    if (!i_rst && (i_storage_csr_write || i_debug_csr_write)) begin
      assume (f_since_rst == 2'd2);
      assume (f_head_addr_q2 == i_csr_address);
      assume (f_head_op_q2 == i_csr_op);
      assume (f_head_yval_q2 == i_csr_write_yval);
      assume (!f_event_q1);
      assume (f_ta_q1 == i_fetch_translation_active);
      assume (f_addrs_q1 == f_addrs);
      // The pointer mode changes only at a flush, never under a CSR.
      assume ((f_int_q1 == f_int) && (f_int_q2 == f_int));
    end
  end

  // The commit-time view of the write, as csr_file forms it: the Zicsr
  // result of each CSR, and whether this is a whole (YLEN) write.
  riscv_pkg::yval_t wr_yval;
  logic ylen_write;
  logic [XLEN-1:0] f_keep, f_set;
  logic [XLEN-1:0] f_mtvec_next, f_stvec_next, f_mepc_new, f_sepc_new;
  logic [XLEN-1:0] f_dpc_new;
  assign wr_yval = riscv_pkg::yval_t'(i_csr_write_yval);
  assign ylen_write = (i_csr_op == riscv_pkg::CSR_RW) &&
      (!f_int || (i_csr_address == riscv_pkg::CsrMtidc) ||
       (i_csr_address == riscv_pkg::CsrStidc) || (i_csr_address == riscv_pkg::CsrUtidc) ||
`ifdef FROST_RVY_HYBRID
       (i_csr_address == riscv_pkg::CsrDdc) || (i_csr_address == riscv_pkg::CsrDddc));
`else
       (i_csr_address == riscv_pkg::CsrDpc) || (i_csr_address == riscv_pkg::CsrDscratch0) ||
       (i_csr_address == riscv_pkg::CsrDscratch1));
`endif
  always_comb begin
    unique case (i_csr_op[1:0])
      2'b01: begin
        f_keep = '0;
        f_set  = wr_yval.addr;
      end
      2'b10: begin
        f_keep = '1;
        f_set  = wr_yval.addr;
      end
      2'b11: begin
        f_keep = ~wr_yval.addr;
        f_set  = '0;
      end
      default: begin
        f_keep = '1;
        f_set  = '0;
      end
    endcase
  end
  logic [XLEN-1:0] f_mtvec_new, f_stvec_new;
  assign f_mtvec_new = (i_mtvec & f_keep) | f_set;
  assign f_stvec_new = (i_stvec & f_keep) | f_set;
  assign f_mtvec_next = {f_mtvec_new[XLEN-1:2], 1'b0, f_mtvec_new[0]};
  assign f_stvec_next = {f_stvec_new[XLEN-1:2], 1'b0, f_stvec_new[0]};
  assign f_mepc_new = (i_mepc & f_keep) | f_set;
  assign f_sepc_new = (i_sepc & f_keep) | f_set;
  assign f_dpc_new = (i_dpc & f_keep) | f_set;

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
        f_mtvec_next[0] && !riscv_pkg::yrep_set(
        f_mtvec_from, {f_mtvec_next[XLEN-1:2], 2'b00} + XLEN'(52), f_mtvec_drv
    );
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      // Both paths must see the checked EPC tag, including on the
      // first cycle after a trap or Debug Mode entry.
      if (i_csr_read_enable) begin
        p_epc_read_tag :
        assert (((i_csr_address != riscv_pkg::CsrMepc) ||
                 (f_read_tag == (!f_int && mepc_cap_q.ctag))) &&
                ((i_csr_address != riscv_pkg::CsrSepc) ||
                 (f_read_tag == (!f_int && sepc_cap_q.ctag))) &&
                ((i_csr_address != riscv_pkg::CsrDpc) ||
                 (f_read_tag == (!f_int && dpc_cap_q.ctag))));
      end
      if (!c1_ylen) begin
        p_epc_rmw_tag :
        assert ((!s0_hot[KMepc] || (c1_cap.ctag == mepc_cap_q.ctag)) &&
                (!s0_hot[KSepc] || (c1_cap.ctag == sepc_cap_q.ctag)) &&
                (!s0_hot[KDpc] || (c1_cap.ctag == dpc_cap_q.ctag)));
      end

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
`ifdef FROST_RVY_HYBRID
      p_ddc_wellformed : assert (f_wellformed(ddc_cap_q));
      p_dddc_wellformed : assert (f_wellformed(dddc_cap_q));
`endif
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
      // forms of the write, in Capability Pointer Mode.
      if ($past(f_wr_s && !f_int && (i_csr_address == riscv_pkg::CsrMepc) &&
                (ylen_write ? wr_yval.addr[0] : f_mepc_new[0])))
        p_mepc_odd_untagged : assert (!mepc_cap_q.ctag);
      if ($past(f_wr_s && !f_int && (i_csr_address == riscv_pkg::CsrSepc) &&
                (ylen_write ? wr_yval.addr[0] : f_sepc_new[0])))
        p_sepc_odd_untagged : assert (!sepc_cap_q.ctag);
      if ($past(f_wr_d && !f_int && (i_csr_address == riscv_pkg::CsrDpc) &&
                (ylen_write ? wr_yval.addr[0] : f_dpc_new[0])))
        p_dpc_odd_untagged : assert (!dpc_cap_q.ctag);
`ifdef FROST_RVY_HYBRID
      // In Integer Pointer Mode a write to a widened CSR keeps its metadata
      // (it sets the address only), so it never adds a tag; one to mepc
      // keeps the tag of a capability whose bounds take the new address.
      if ($past(f_wr_s && f_int && (i_csr_address == riscv_pkg::CsrMepc)))
        p_int_mepc_address_only :
        assert ((mepc_cap_q.meta == $past(mepc_cap_q.meta)) &&
                (!mepc_cap_q.ctag || $past(mepc_cap_q.ctag)));
      if ($past(f_wr_s && f_int && (i_csr_address == riscv_pkg::CsrMscratch)))
        p_int_mscratch_address_only :
        assert ((mscratch_cap_q.meta == $past(mscratch_cap_q.meta)) &&
                (!mscratch_cap_q.ctag || $past(mscratch_cap_q.ctag)));
      // So is dpc, the Debug Mode CSRs being widened like the rest.
      if ($past(f_wr_d && f_int && (i_csr_address == riscv_pkg::CsrDpc)))
        p_int_dpc_address_only :
        assert ((dpc_cap_q.meta == $past(dpc_cap_q.meta)) &&
                (!dpc_cap_q.ctag || $past(dpc_cap_q.ctag)));
      // ddc and dddc are capabilities in both modes: a whole write of a
      // value that passes integrity keeps it as written.
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrDdc) && ylen_write))
        p_ddc_whole_write :
        assert ((ddc_cap_q.meta == $past(wr_yval.meta)) && (ddc_q == $past(wr_yval.addr)) &&
                (ddc_cap_q.ctag == $past(wr_yval.ctag && !riscv_pkg::ymalformed(wr_yval.meta))));
      if ($past(f_wr_d && (i_csr_address == riscv_pkg::CsrDddc) && ylen_write))
        p_dddc_whole_write :
        assert ((dddc_cap_q.meta == $past(wr_yval.meta)) && (dddc_q == $past(wr_yval.addr)));
      // Debug Mode entry saves ddc in dddc and gives ddc the root at the
      // same address; DRET restores it.
      if ($past(i_trap_enter_d && !i_storage_csr_write && !i_debug_csr_write))
        p_debug_entry_ddc :
        assert ((dddc_cap_q == $past(ddc_cap_q)) && (dddc_q == $past(ddc_q)) &&
                (ddc_cap_q == riscv_pkg::YPccRoot) && (ddc_q == $past(ddc_q)));
      if ($past(i_dret && !i_storage_csr_write && !i_trap_enter_d))
        p_dret_restores_ddc :
        assert ((ddc_cap_q == $past(dddc_cap_q)) && (ddc_q == $past(dddc_q)));
      // drootc's P changes only by a YMODESW in Debug Mode.
      if (drootc_int_q != $past(drootc_int_q))
        p_drootc_p_by_modesw :
        assert ($past(i_modesw_commit && i_debug_mode) && (drootc_int_q == $past(i_modesw_int)));
      // The access check's view of ddc is its decode a cycle later.
      p_ddc_acc_decode :
      assert (ddc_acc_q == riscv_pkg::yaccess_decode($past(ddc_val)));
`endif
      // A whole write of an even address to mepc keeps a sentry as written,
      // its tag too unless its metadata fails integrity (cap_full_write drops
      // a malformed value's tag; a register may hold one).
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrMepc) && ylen_write &&
                !wr_yval.addr[0] && !i_fetch_translation_active &&
                (f_mepc_new == wr_yval.addr)))
        p_mepc_whole_write_kept :
        assert ((mepc_cap_q.meta == $past(wr_yval.meta)) &&
                (mepc_cap_q.ctag == $past(wr_yval.ctag && !riscv_pkg::ymalformed(wr_yval.meta))));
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
                !riscv_pkg::sv39_va_canonical(f_stvec_next)) &&
          (stvec_cap_q.drv.e != 6'(riscv_pkg::YMaxE)))
        p_stvec_invalid_va_untagged : assert (!stvec_cap_q.ctag);
      if ($past(f_wr_s && (i_csr_address == riscv_pkg::CsrSepc) && i_fetch_translation_active &&
                !riscv_pkg::sv39_va_canonical({f_sepc_new[XLEN-1:1], 1'b0})) &&
          (sepc_cap_q.drv.e != 6'(riscv_pkg::YMaxE)))
        p_sepc_invalid_va_untagged : assert (!sepc_cap_q.ctag);
      // A write without intent, and a write to another CSR, change nothing.
      if ($past(i_storage_csr_write && !i_csr_write_intent))
        p_read_only_access_keeps :
        assert ({mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q, mscratch_cap_q, sscratch_cap_q,
                 mtidc_cap_q, stidc_cap_q, utidc_cap_q} ==
                $past({mtvec_cap_q, stvec_cap_q, mepc_cap_q, sepc_cap_q, mscratch_cap_q,
                       sscratch_cap_q, mtidc_cap_q, stidc_cap_q, utidc_cap_q}));
      // Compare the visible EPC, including its tag, to an address
      // change on the trapping cycle. Also check retention while a
      // different EPC is being saved, including consecutive saves.
      if ($past(i_trap_save_m && !i_storage_csr_write)) begin
        p_trap_saves_pcc_m : assert (mepc_cap_q == $past(f_epc));
      end else if (!$past(f_wr_s && s1_hot[KMepc])) begin
        p_trap_keeps_m : assert (mepc_cap_q == $past(mepc_cap_q));
      end
      if ($past(i_trap_save_s && !i_storage_csr_write)) begin
        p_trap_saves_pcc_s : assert (sepc_cap_q == $past(f_epc));
      end else if (!$past(f_wr_s && s1_hot[KSepc])) begin
        p_trap_keeps_s : assert (sepc_cap_q == $past(sepc_cap_q));
      end
      if ($past(i_trap_enter_d && !i_debug_csr_write)) begin
        p_trap_saves_pcc_d : assert (dpc_cap_q == $past(f_debug_epc));
      end else if (!$past(f_wr_d && s1_hot[KDpc])) begin
        p_trap_keeps_d : assert (dpc_cap_q == $past(dpc_cap_q));
      end
    end
  end

  // drootc reads the Infinite capability at a zero address whatever was
  // written, and drootcsel reads zero. With Zyhybrid, in Integer Pointer
  // Mode a widened CSR other than the debug CSRs reads its address alone.
  always_comb begin
`ifdef FROST_RVY_HYBRID
    if (i_int_mode && i_csr_read_enable &&
        ((i_csr_address == riscv_pkg::CsrMtvec) || (i_csr_address == riscv_pkg::CsrStvec) ||
         (i_csr_address == riscv_pkg::CsrMepc) || (i_csr_address == riscv_pkg::CsrSepc) ||
         (i_csr_address == riscv_pkg::CsrMscratch) || (i_csr_address == riscv_pkg::CsrSscratch) ||
         (i_csr_address == riscv_pkg::CsrDpc) || (i_csr_address == riscv_pkg::CsrDscratch0) ||
         (i_csr_address == riscv_pkg::CsrDscratch1)))
      p_int_widened_reads_xlen :
      assert (o_csr_read_value == riscv_pkg::ValW'(i_csr_read_addr));
`endif
    if (i_csr_read_enable && (i_csr_address == riscv_pkg::CsrDrootc)) begin
      assume (i_csr_read_addr == '0);
`ifdef FROST_RVY_HYBRID
      // With Zyhybrid its P bit is the mode Debug Mode enters in.
      p_drootc_reads_root :
      assert (o_csr_read_value == (riscv_pkg::ValW'(riscv_pkg::YRootVal) ^
                                   (riscv_pkg::ValW'(!drootc_int_q) <<
                                    (riscv_pkg::XLEN + riscv_pkg::YMetaP))));
`else
      p_drootc_reads_root :
      assert (o_csr_read_value == riscv_pkg::ValW'(riscv_pkg::YRootVal));
`endif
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
