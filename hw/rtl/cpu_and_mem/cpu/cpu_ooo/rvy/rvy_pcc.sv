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
 * RVY program counter capability (PCC).
 *
 * PCC's address is the PC, which the front end and the ROB already carry.
 * This module holds the rest of it (riscv_pkg::ypcc_t: the metadata, its
 * derived fields and the capability tag), an address its bounds decode at,
 * and the fetch-check operands decoded from both (riscv_pkg::ypcc_chk_t).
 *
 * There is one copy. The PCC is installed only by a commit that discards
 * every younger instruction:
 *   - trap entry (PCC := mtvec or stvec, at the vector address);
 *   - MRET, SRET (PCC := mepc or sepc, unsealed) and DRET (dpc, unsealed);
 *   - Debug Mode entry and the debugger's go and re-park redirects
 *     (PCC := the Infinite capability, the authority Debug Mode runs under);
 *   - a capability JALR whose target capability is not the PCC apart from
 *     its address. branch_resolution reports it as mispredicted, so it
 *     redirects at commit, never by early recovery, and the commit-time
 *     recovery discards everything younger;
 *   - with Zyhybrid, a YMODESW that commits (P := the mode it names, if the
 *     PCC grants X). It is decoded as FENCE.I, so its commit is followed by
 *     a full flush and a refetch at the next instruction.
 * So the PCC never changes under an instruction in flight, and the front end
 * (fetch check), dispatch (link and AUIPC results) and the ROB read this one
 * copy. cpu_ooo checks the invariant (p_rvy_pcc_changes_at_flush).
 *
 * The fetch-check operands of a trap, Debug Mode or xRET install are decoded
 * from the installed PCC and address registers in the cycle after the
 * install (chk_pend_q), not from the incoming target, so the trap decision
 * and target do not feed the bounds decode. In that cycle o_chk still holds
 * the previous PCC's operands, and nothing uses them: every such install is
 * a trap or xRET take, so the pipeline flush registered from it
 * (ooo_pipeline_control's flush, through misprediction_flush_controller's
 * frontend_flush_all_q) discards what PD checks in that cycle, fetch is
 * redirected only in that cycle (trap_taken_reg), and trap_unit takes no
 * exception there (trap_taken_prev; an xRET empties the ROB with the same
 * flush). A JALR install keeps its operands decoded at the install: its
 * commit-time recovery redirects fetch in the install cycle itself.
 *
 * A resolving JALR writes its target capability, and whether it changes the
 * PCC, to a side RAM indexed by its ROB tag. The ROB head's entry is read
 * every cycle, a cycle ahead of the registered commit it belongs to.
 *
 * o_int_mode is the pointer mode the core decodes and executes in. Without
 * Zyhybrid it is Capability Pointer Mode, the constant 0. With it, it is
 * Integer Pointer Mode (1) when the effective Y enable is clear and
 * otherwise the PCC's mode (the Sail's effective_cheri_mode), registered: it
 * follows a change of the PCC, or of the enable at a trap or xRET, a cycle
 * later, before anything fetched after the flush is decoded.
 */
module rvy_pcc #(
    // ROB tag width; a proof may reduce it (formal/rvy_pcc.sby).
    parameter int unsigned TAG_W = riscv_pkg::ReorderBufferTagWidth
) (
    input logic i_clk,
    input logic i_rst,

    // A resolving JALR: its ROB tag, its target capability (riscv_pkg::yjalr_meta
    // applied, address not yet set) and whether it changes the PCC.
    input logic                                        i_jalr_wr,
    input logic [                           TAG_W-1:0] i_jalr_wr_tag,
    input logic                                        i_jalr_wr_change,
    input riscv_pkg::yval_t                            i_jalr_wr_cap,
    // The ROB head tag, one cycle ahead of the registered commit.
    input logic [                           TAG_W-1:0] i_head_tag,
    // The registered commit of a JALR that recovers at commit, and its target.
    input logic                                        i_jalr_commit,
    input logic [                 riscv_pkg::XLEN-1:0] i_jalr_target,
    input logic                                        i_fetch_translation_active,

    // Trap entry into M or S, Debug Mode entry or a Debug Mode redirect, and
    // the address they go to.
    input logic                       i_trap_install,
    input logic                       i_trap_to_s,
    input logic                       i_debug_install,
    input logic [riscv_pkg::XLEN-1:0] i_trap_target,
    // xRET and the address it returns to.
    input logic                       i_mret,
    input logic                       i_sret,
    input logic                       i_dret,
    input logic [riscv_pkg::XLEN-1:0] i_xret_target,
    input riscv_pkg::ypcc_t           i_mtvec_cap,
    input riscv_pkg::ypcc_t           i_stvec_cap,
    input riscv_pkg::ypcc_t           i_mepc_cap,
    input riscv_pkg::ypcc_t           i_sepc_cap,
    input riscv_pkg::ypcc_t           i_dpc_cap,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: the registered commit of a YMODESW and the mode it names (1
    // for Integer Pointer Mode), and the effective Y enable.
    input logic                       i_modesw_commit,
    input logic                       i_modesw_int,
    input logic                       i_y_enabled,
    // drootc's P bit: Debug Mode's PCC, the root, takes its mode from it.
    input logic                       i_debug_int,
`endif

    output riscv_pkg::ypcc_t                       o_pcc,
    output logic                 [riscv_pkg::XLEN-1:0] o_pcc_addr,
    output riscv_pkg::ypcc_chk_t                   o_chk,
    // The PCC a trap taken in this cycle saves, with an address its bounds
    // decode at: a JALR installing in this cycle is older than the trap.
    output riscv_pkg::ypcc_t                       o_save_pcc,
    output logic                 [riscv_pkg::XLEN-1:0] o_save_pcc_addr,
    output logic                                   o_int_mode
`ifdef FROST_RVY_HYBRID
    // The mode o_int_mode takes in the next cycle, from the installed PCC
    // and enable: the mode of what fetch returns in this cycle, which
    // follows a flush.
    ,
    output logic                                   o_fetch_int_mode
`endif
`ifdef FROST_PROBE_PORTS
    // Observation port for proofs and checkers: the side RAM row at a tag,
    // as {change, derived fields, capability tag, metadata, address}.
    ,
    input  logic [TAG_W-1:0] i_probe_jalr_tag,
    output logic [1+riscv_pkg::YDrvW+1+riscv_pkg::YMetaW+riscv_pkg::XLEN-1:0] o_probe_jalr_row
`endif
);
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned TagW = TAG_W;

  typedef struct packed {
    logic                         change;
    riscv_pkg::ydrv_t             drv;
    logic                         ctag;
    logic [riscv_pkg::YMetaW-1:0] meta;
    logic [XLEN-1:0]              addr;
  } jalr_ent_t;

  // Each row holds a value and its change flag. Use a vector for
  // the memory so the native Verilog reader keeps the row index on
  // both ports. Unpack the fields in the read register.
  logic [riscv_pkg::YValW:0] jalr_ram[2**TagW];
  jalr_ent_t jalr_rd_q;
  always_ff @(posedge i_clk) begin
    if (i_jalr_wr) begin
      // The fields in jalr_ent_t's order, as a concatenation (Yosys's Verilog
      // frontend, which the ASIC elaboration uses, takes no assignment pattern).
      jalr_ram[i_jalr_wr_tag] <= {
        i_jalr_wr_change,
        riscv_pkg::ydrv(i_jalr_wr_cap),
        i_jalr_wr_cap.ctag,
        i_jalr_wr_cap.meta,
        i_jalr_wr_cap.addr
      };
    end
    jalr_rd_q <= jalr_ram[i_head_tag];
  end
`ifdef FROST_PROBE_PORTS
  assign o_probe_jalr_row = jalr_ram[i_probe_jalr_tag];
`endif

  riscv_pkg::ypcc_t pcc_q, jalr_pcc, trap_pcc;
  (* keep = "true" *) riscv_pkg::ypcc_t xret_pcc;
  riscv_pkg::ypcc_chk_t chk_q, jalr_chk;
  logic [XLEN-1:0] addr_q;
  logic jalr_install;
  (* keep = "true" *) logic entry_install, xret_install;
  assign entry_install = i_trap_install || i_debug_install;
  assign xret_install = i_mret || i_sret || i_dret;

  // A trap, Debug Mode or xRET install in the last cycle: chk_q is decoded
  // from pcc_q and addr_q in this one.
  logic chk_pend_q;

  always_comb begin
    // setCapAddrChecked on the target capability, then the invalid-address
    // rule for jumps: under fetch translation a finite-bounds PCC keeps no
    // capability tag at a non-canonical address.
    jalr_pcc.meta = jalr_rd_q.meta;
    jalr_pcc.drv  = jalr_rd_q.drv;
    jalr_pcc.ctag = riscv_pkg::yjalr_tag(
        jalr_rd_q.meta, jalr_rd_q.drv, jalr_rd_q.ctag, jalr_rd_q.addr, i_jalr_target
    );
    jalr_chk = riscv_pkg::ypcc_chk(i_jalr_target, jalr_pcc);
    // For a well-formed target E == CAP_MAX_E iff bounds are infinite
    // (rvy_inf_equiv). A malformed target already lost the tag. This
    // keeps the bounds adders out of the tag and permission checks.
    if (i_fetch_translation_active && (jalr_rd_q.drv.e != 6'(riscv_pkg::YMaxE)) &&
        !riscv_pkg::sv39_va_canonical(i_jalr_target)) begin
      jalr_pcc.ctag = 1'b0;
      jalr_chk.ok   = 1'b0;
    end

    trap_pcc = i_debug_install ? riscv_pkg::YPccRoot : (i_trap_to_s ? i_stvec_cap : i_mtvec_cap);
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Debug Mode runs in the mode of drootc's P bit (the root
    // grants X, so P is the mode; P is not among the derived fields).
    if (i_debug_install) trap_pcc.meta[riscv_pkg::YMetaP] = i_debug_int;
`endif
    xret_pcc = i_dret ? i_dpc_cap : (i_sret ? i_sepc_cap : i_mepc_cap);
    xret_pcc.meta[riscv_pkg::YMetaCT] = 1'b0;
  end

  assign jalr_install = i_jalr_commit && jalr_rd_q.change;

`ifdef FROST_RVY_HYBRID
  // YMODESW: setCapMode on the PCC (riscv_pkg::ymodew, which leaves a PCC
  // without X as it is). P is not among the bounds or the fetch check's
  // permissions, so the derived fields and the check operands stay.
  riscv_pkg::ypcc_t modesw_pcc;
  logic modesw_install;
  always_comb begin
    modesw_pcc = pcc_q;
    {modesw_pcc.meta, modesw_pcc.ctag} =
        riscv_pkg::ymodew(pcc_q.meta, pcc_q.ctag, pcc_q.drv.malformed, i_modesw_int);
  end
  assign modesw_install = i_modesw_commit;
`endif

  // The save output already holds the result of the committing
  // instruction, including an unchanged PCC. Select an entry or
  // return over that value. A trap still saves the commit result.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pcc_q  <= riscv_pkg::YPccRoot;
      addr_q <= '0;
    end else begin
      pcc_q <= entry_install ? trap_pcc : xret_install ? xret_pcc : o_save_pcc;
      if (entry_install) addr_q <= i_trap_target;
      else if (xret_install) addr_q <= i_xret_target;
      else if (jalr_install) addr_q <= i_jalr_target;
    end
  end

  // The check operands: decoded at a JALR install as before, and from the
  // installed registers one cycle after any other install. A JALR install
  // in the same cycle as a trap is overwritten by the trap's decode in the
  // next. ypcc_chk(addr_q, pcc_q).ok includes pcc_q's capability tag.
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      chk_pend_q <= 1'b0;
      chk_q      <= riscv_pkg::YPccRootChk;
    end else begin
      chk_pend_q <= entry_install || xret_install;
      if (jalr_install) chk_q <= jalr_chk;
      else if (chk_pend_q) chk_q <= riscv_pkg::ypcc_chk(addr_q, pcc_q);
    end
  end

  assign o_pcc           = pcc_q;
  assign o_pcc_addr      = addr_q;
  // Reduce the registered endpoints in parallel with the parcel address
  // comparisons. Neither reduction has to settle at the install edge.
  always_comb begin
    o_chk = chk_q;
    o_chk.infinite = (chk_q.base == '0) && chk_q.top[XLEN];
    o_chk.wrap_ok = (chk_q.base == '0) && (|chk_q.top[XLEN:1]);
  end
`ifdef FROST_RVY_HYBRID
  assign o_save_pcc = jalr_install ? jalr_pcc : modesw_install ? modesw_pcc : pcc_q;
`else
  assign o_save_pcc      = jalr_install ? jalr_pcc : pcc_q;
`endif
  assign o_save_pcc_addr = jalr_install ? i_jalr_target : addr_q;
`ifdef FROST_RVY_HYBRID
  // Reset: M-mode, where the enable is set, and the Infinite capability,
  // whose P is 1 with Zyhybrid.
  logic int_mode_q, int_mode_d;
  assign int_mode_d = !i_y_enabled || riscv_pkg::ymoder(pcc_q.meta, pcc_q.drv.malformed);
  always_ff @(posedge i_clk) begin
    if (i_rst) int_mode_q <= 1'b1;
    else int_mode_q <= int_mode_d;
  end
  assign o_int_mode = int_mode_q;
  assign o_fetch_int_mode = int_mode_d;
`else
  assign o_int_mode      = 1'b0;
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
  logic past_valid_q = 1'b0;
  always_ff @(posedge i_clk) past_valid_q <= 1'b1;
  // At most one install per cycle, except a trap taken in the cycle a JALR
  // installs: the trap is younger and saves the JALR's PCC (o_save_pcc).
  always_comb begin
    if (past_valid_q && !i_rst) begin
      p_one_xret : assert ($onehot0({i_mret, i_sret, i_dret}));
      p_no_trap_and_xret :
      assert (!((i_trap_install || i_debug_install) && (i_mret || i_sret || i_dret)));
      p_no_jalr_and_xret : assert (!(jalr_install && (i_mret || i_sret || i_dret)));
      p_no_jalr_and_debug : assert (!(jalr_install && i_debug_install));
`ifdef FROST_RVY_HYBRID
      p_no_modesw_and_jalr_or_xret :
      assert (!(modesw_install && (i_jalr_commit || i_mret || i_sret || i_dret)));
`endif
    end
  end
  // The installed PCC is well formed, its check operands are those of its
  // metadata at its address except in the cycle after a trap, Debug Mode or
  // xRET install, and without Zyhybrid the core stays in Capability Pointer
  // Mode.
  always_ff @(posedge i_clk) begin
    if (past_valid_q && !i_rst) begin
      p_pcc_wellformed :
      assert ((pcc_q.drv == riscv_pkg::yderive(pcc_q.meta)) &&
              !(pcc_q.ctag && pcc_q.drv.malformed));
      if (!chk_pend_q) begin
        p_chk_matches_pcc :
        assert (o_chk == riscv_pkg::ypcc_chk(addr_q, pcc_q));
        p_chk_ok_needs_tag : assert (!chk_q.ok || pcc_q.ctag);
      end
`ifndef FROST_RVY_HYBRID
      p_capability_mode : assert (!o_int_mode);
`endif
    end
  end
`endif
`endif

`ifdef FORMAL
  // Properties proved by formal/rvy_pcc.sby. With FV_LEMMA_RVY_PCC defined
  // they become assumptions, for a proof of a block that contains this one.
`ifdef FV_LEMMA_RVY_PCC
`define RVY_PCC_LEMMA assume
`else
`define RVY_PCC_LEMMA assert
`endif
  logic f_past_valid = 1'b0;
  always_ff @(posedge i_clk) f_past_valid <= 1'b1;

  // Which side RAM rows a resolution has written since reset, and whether
  // the row the registered read took had been written then.
  logic [2**TagW-1:0] f_row_written = '0;
  logic f_head_written_q;
  always_ff @(posedge i_clk) begin
    f_head_written_q <= f_row_written[i_head_tag];
    if (i_rst) f_row_written <= '0;
    else if (i_jalr_wr) f_row_written[i_jalr_wr_tag] <= 1'b1;
  end

  // A YMODESW install (Zyhybrid only).
  logic f_modesw;
`ifdef FROST_RVY_HYBRID
  assign f_modesw = i_modesw_commit;
`else
  assign f_modesw = 1'b0;
`endif

  function automatic logic f_wellformed(input riscv_pkg::ypcc_t c);
    f_wellformed = (c.drv == riscv_pkg::yderive(c.meta)) && !(c.ctag && c.drv.malformed);
  endfunction

  // The environment: reset first; the CSR capabilities and the JALR target
  // capability are well formed (rvy_csr_caps and the CDB checks prove and
  // check that); at most one install source per cycle, except a trap in the
  // cycle a JALR installs; a JALR commit follows the JALR's resolution.
  always_comb begin
    if (!f_past_valid) assume (i_rst);
    assume (f_wellformed(i_mtvec_cap) && f_wellformed(i_stvec_cap) && f_wellformed(i_mepc_cap) &&
            f_wellformed(i_sepc_cap) && f_wellformed(i_dpc_cap));
    // The JALR target is a register value: well formed, its tag possibly set
    // on malformed metadata. Installing it clears that tag
    // (yjalr_tag, as setCapAddrChecked), so p_wellformed still holds.
    assume (riscv_pkg::val_is_wellformed(riscv_pkg::ValW'(i_jalr_wr_cap)));
    assume ($onehot0({i_mret, i_sret, i_dret}));
    assume (!((i_trap_install || i_debug_install) && (i_mret || i_sret || i_dret)));
    assume (!(i_jalr_commit && (i_mret || i_sret || i_dret || i_debug_install)));
    // A JALR commits only after it resolved: its side RAM row was written
    // before the cycle that read it.
    if (f_past_valid && !i_rst) assume (!i_jalr_commit || f_head_written_q);
    // A YMODESW commit is the registered commit of one instruction: never
    // with a JALR's, an xRET or Debug Mode entry. A trap may follow it in
    // the same cycle.
    assume (!(f_modesw && (i_jalr_commit || i_mret || i_sret || i_dret || i_debug_install)));
  end

  // A watched ROB tag: the last target capability written for it.
  // A free input held constant (read_slang does not take the anyconst
  // attribute).
  logic [TagW-1:0] f_tag;
  always_ff @(posedge i_clk) if (f_past_valid) assume (f_tag == $past(f_tag));
  logic f_written;
  jalr_ent_t f_ent;
`ifdef FROST_RVY_HYBRID
  localparam logic [riscv_pkg::YMetaW-1:0] FPMetaBit = riscv_pkg::YMetaW'(1) << riscv_pkg::YMetaP;
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) f_written <= 1'b0;
    else if (i_jalr_wr && (i_jalr_wr_tag == f_tag)) f_written <= 1'b1;
    if (i_jalr_wr && (i_jalr_wr_tag == f_tag)) begin
      f_ent <= '{
          change: i_jalr_wr_change,
          drv: riscv_pkg::ydrv(i_jalr_wr_cap),
          ctag: i_jalr_wr_cap.ctag,
          meta: i_jalr_wr_cap.meta,
          addr: i_jalr_wr_cap.addr
      };
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !$past(i_rst) && !i_rst) begin
      // The PCC and its address change only at an install: trap entry,
      // Debug Mode, xRET, or a committing JALR whose resolution said it
      // changes the PCC. The check operands change only at a JALR install
      // and in the cycle after any other install.
      p_changes_only_at_install :
      `RVY_PCC_LEMMA (((pcc_q == $past(pcc_q)) && (addr_q == $past(addr_q)) ||
                       $past(i_trap_install || i_debug_install || i_mret || i_sret || i_dret ||
                             (i_jalr_commit && jalr_rd_q.change) || f_modesw)) &&
                      ((chk_q == $past(chk_q)) ||
                       $past((i_jalr_commit && jalr_rd_q.change) || chk_pend_q)));
      // The check operands are pending exactly in the cycle after a trap,
      // Debug Mode or xRET install.
      p_chk_pend_after_install :
      `RVY_PCC_LEMMA (chk_pend_q == $past(i_trap_install || i_debug_install || i_mret || i_sret ||
                                          i_dret));
      // The head's side RAM entry, read a cycle earlier, is the last one
      // written for its tag.
      if ($past(f_written) && ($past(i_head_tag) == f_tag) &&
          !($past(i_jalr_wr) && ($past(i_jalr_wr_tag) == f_tag))) begin
        p_side_ram_read : `RVY_PCC_LEMMA (jalr_rd_q == $past(f_ent));
      end
      // What each install writes.
      if ($past(i_trap_install && !i_debug_install)) begin
        p_trap_installs_tvec :
        `RVY_PCC_LEMMA ((pcc_q == $past(i_trap_to_s ? i_stvec_cap : i_mtvec_cap)) &&
                        (addr_q == $past(i_trap_target)));
      end
      if ($past(i_debug_install)) begin
`ifdef FROST_RVY_HYBRID
        // The root but for P, which p_debug_mode_from_drootc checks.
        p_debug_installs_root :
        `RVY_PCC_LEMMA ((pcc_q.ctag == riscv_pkg::YPccRoot.ctag) &&
                        (pcc_q.drv == riscv_pkg::YPccRoot.drv) &&
                        ((pcc_q.meta | FPMetaBit) == (riscv_pkg::YPccRoot.meta | FPMetaBit)));
`else
        p_debug_installs_root : `RVY_PCC_LEMMA (pcc_q == riscv_pkg::YPccRoot);
`endif
      end
      if ($past((i_mret || i_sret || i_dret) && !i_trap_install && !i_debug_install)) begin
        p_xret_unseals :
        `RVY_PCC_LEMMA ((pcc_q.meta == ($past(i_dret ? i_dpc_cap.meta : i_sret ?
                                               i_sepc_cap.meta : i_mepc_cap.meta) &
                                        ~(riscv_pkg::YMetaW'(1) << riscv_pkg::YMetaCT))) &&
                        (pcc_q.ctag == $past(i_dret ? i_dpc_cap.ctag : i_sret ?
                                             i_sepc_cap.ctag : i_mepc_cap.ctag)) &&
                        (addr_q == $past(i_xret_target)));
      end
      if ($past(i_jalr_commit && jalr_rd_q.change && !i_trap_install && !i_debug_install)) begin
        // setCapAddrChecked: the target capability's metadata, and a tag
        // only for an unsealed, well-formed source representable at the
        // target.
        p_jalr_installs_target :
        `RVY_PCC_LEMMA ((pcc_q.meta == $past(jalr_rd_q.meta)) && (addr_q == $past(i_jalr_target)) &&
                        (pcc_q.ctag ==
                         ($past(jalr_rd_q.ctag) && !pcc_q.meta[riscv_pkg::YMetaCT] &&
                          !pcc_q.drv.malformed &&
                          (!$past(i_fetch_translation_active) || chk_q.infinite ||
                           riscv_pkg::sv39_va_canonical(addr_q)) &&
                          riscv_pkg::yrep_set($past(jalr_rd_q.addr), $past(i_jalr_target),
                                              pcc_q.drv))));
      end
      p_wellformed : `RVY_PCC_LEMMA (f_wellformed(pcc_q));
      // Outside the cycle after a trap, Debug Mode or xRET install, the check
      // operands are those of the PCC at its address, every field.
      if (!chk_pend_q) begin
        p_chk_matches_pcc :
        `RVY_PCC_LEMMA ((chk_q.top == riscv_pkg::ypcc_chk(addr_q, pcc_q).top) &&
                        (chk_q.base == riscv_pkg::ypcc_chk(addr_q, pcc_q).base) &&
                        (chk_q.infinite == riscv_pkg::ypcc_chk(addr_q, pcc_q).infinite));
        p_chk_ok_is_pcc :
        `RVY_PCC_LEMMA (chk_q.ok == (pcc_q.ctag && riscv_pkg::ypcc_chk(addr_q, pcc_q).ok));
        p_chk_is_pcc_decode : `RVY_PCC_LEMMA (o_chk == riscv_pkg::ypcc_chk(addr_q, pcc_q));
      end
`ifdef FROST_RVY_HYBRID
      // YMODESW keeps the address and the derived fields and, for an
      // unsealed PCC that passes integrity and grants X, sets P to the mode
      // named; a sealed or malformed PCC loses its tag (setCapMode). Nothing
      // else changes.
      if ($past(f_modesw && !i_trap_install)) begin
        p_modesw_sets_mode :
        `RVY_PCC_LEMMA ((addr_q == $past(addr_q)) && (pcc_q.drv == $past(pcc_q.drv)) &&
                        (pcc_q.ctag == $past(pcc_q.ctag && !pcc_q.meta[riscv_pkg::YMetaCT] &&
                                             !pcc_q.drv.malformed)) &&
                        ((pcc_q.meta ^ $past(pcc_q.meta)) ==
                         ($past(!pcc_q.meta[riscv_pkg::YMetaCT] && !pcc_q.drv.malformed &&
                                pcc_q.meta[riscv_pkg::YMetaX] &&
                                (pcc_q.meta[riscv_pkg::YMetaP] != i_modesw_int)) ?
                              (riscv_pkg::YMetaW'(1) << riscv_pkg::YMetaP) : '0)));
      end
      // Debug Mode's root takes its mode from drootc's P bit.
      if ($past(i_debug_install && !i_rst))
        p_debug_mode_from_drootc :
        `RVY_PCC_LEMMA (pcc_q.meta[riscv_pkg::YMetaP] == $past(i_debug_int));
      // The mode is the PCC's (P with X on metadata that passes integrity,
      // the Sail's getCapMode) while the Y enable is set, and integer
      // otherwise, a cycle later.
      p_int_mode_is_effective_mode :
      `RVY_PCC_LEMMA (o_int_mode == $past(!i_y_enabled || (!pcc_q.drv.malformed &&
                                                           pcc_q.meta[riscv_pkg::YMetaX] &&
                                                           pcc_q.meta[riscv_pkg::YMetaP])));
`else
      p_capability_mode : `RVY_PCC_LEMMA (!o_int_mode);
`endif
    end
  end

  // A trap in the cycle a JALR installs saves the JALR's PCC.
  always_comb begin
    if (f_past_valid && !i_rst && i_jalr_commit && jalr_rd_q.change) begin
      p_save_is_jalr_pcc :
      `RVY_PCC_LEMMA ((o_save_pcc == jalr_pcc) && (o_save_pcc_addr == i_jalr_target));
    end
  end

  // A trap install two cycles ago, out of reset, and the last cycle's
  // check operands.
  logic f_trap_q = 1'b0, f_trap_q2 = 1'b0;
  riscv_pkg::ypcc_chk_t f_chk_prev_q;
  always_ff @(posedge i_clk) begin
    f_trap_q <= !i_rst && i_trap_install;
    f_trap_q2 <= !i_rst && f_trap_q;
    f_chk_prev_q <= chk_q;
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      c_jalr_install : cover (i_jalr_commit && jalr_rd_q.change && jalr_pcc.ctag);
      c_trap_then_xret : cover ($past(i_trap_install) && i_mret);
      c_jalr_untagged_target : cover (i_jalr_commit && jalr_rd_q.change && jalr_rd_q.ctag &&
                                      !jalr_pcc.ctag);
      // A trap's check operands settle in the cycle after its install, and
      // differ from those of the PCC before it.
      c_trap_chk_settles : cover (f_trap_q2 && !chk_pend_q && (chk_q != f_chk_prev_q));
`ifdef FROST_RVY_HYBRID
      // Both mode switches, each changing the mode, with a fetchable PCC.
      c_modesw_to_int : cover ($past(f_modesw && !o_int_mode && i_modesw_int, 2) && o_int_mode &&
                               chk_q.ok);
      c_modesw_to_cap : cover ($past(f_modesw && o_int_mode && !i_modesw_int, 2) && !o_int_mode &&
                               chk_q.ok);
`endif
    end
  end
`undef RVY_PCC_LEMMA
`endif
endmodule : rvy_pcc
