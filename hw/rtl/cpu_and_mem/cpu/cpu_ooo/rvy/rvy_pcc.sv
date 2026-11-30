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
 *     recovery discards everything younger.
 * So the PCC never changes under an instruction in flight, and the front end
 * (fetch check), dispatch (link and AUIPC results) and the ROB read this one
 * copy. cpu_ooo checks the invariant (p_rvy_pcc_changes_at_flush).
 *
 * A resolving JALR writes its target capability, and whether it changes the
 * PCC, to a side RAM indexed by its ROB tag. The ROB head's entry is read
 * every cycle, a cycle ahead of the registered commit it belongs to.
 *
 * o_int_mode is the pointer mode the core decodes and executes in. Without
 * Zyhybrid it is Capability Pointer Mode, the constant 0. It is a function
 * of the installed PCC, so it too changes only at a flushing commit.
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

    output riscv_pkg::ypcc_t                       o_pcc,
    output logic                 [riscv_pkg::XLEN-1:0] o_pcc_addr,
    output riscv_pkg::ypcc_chk_t                   o_chk,
    // The PCC a trap taken in this cycle saves, with an address its bounds
    // decode at: a JALR installing in this cycle is older than the trap.
    output riscv_pkg::ypcc_t                       o_save_pcc,
    output logic                 [riscv_pkg::XLEN-1:0] o_save_pcc_addr,
    output logic                                   o_int_mode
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

  jalr_ent_t jalr_ram[2**TagW];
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

  riscv_pkg::ypcc_t pcc_q, jalr_pcc, trap_pcc, xret_pcc;
  riscv_pkg::ypcc_chk_t chk_q, jalr_chk;
  logic [XLEN-1:0] addr_q;
  logic jalr_install;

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
    if (i_fetch_translation_active && !jalr_chk.infinite &&
        !riscv_pkg::sv39_va_canonical(i_jalr_target)) begin
      jalr_pcc.ctag = 1'b0;
      jalr_chk.ok   = 1'b0;
    end

    trap_pcc = i_debug_install ? riscv_pkg::YPccRoot : (i_trap_to_s ? i_stvec_cap : i_mtvec_cap);
    xret_pcc = i_dret ? i_dpc_cap : (i_sret ? i_sepc_cap : i_mepc_cap);
    xret_pcc.meta[riscv_pkg::YMetaCT] = 1'b0;
  end

  assign jalr_install = i_jalr_commit && jalr_rd_q.change;

  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      pcc_q  <= riscv_pkg::YPccRoot;
      addr_q <= '0;
      chk_q  <= riscv_pkg::ypcc_chk('0, riscv_pkg::YPccRoot);
    end else if (i_trap_install || i_debug_install) begin
      pcc_q  <= trap_pcc;
      addr_q <= i_trap_target;
      chk_q  <= riscv_pkg::ypcc_chk(i_trap_target, trap_pcc);
    end else if (i_mret || i_sret || i_dret) begin
      pcc_q  <= xret_pcc;
      addr_q <= i_xret_target;
      chk_q  <= riscv_pkg::ypcc_chk(i_xret_target, xret_pcc);
    end else if (jalr_install) begin
      pcc_q  <= jalr_pcc;
      addr_q <= i_jalr_target;
      chk_q  <= jalr_chk;
    end
  end

  assign o_pcc           = pcc_q;
  assign o_pcc_addr      = addr_q;
  assign o_chk           = chk_q;
  assign o_save_pcc      = jalr_install ? jalr_pcc : pcc_q;
  assign o_save_pcc_addr = jalr_install ? i_jalr_target : addr_q;
  assign o_int_mode      = 1'b0;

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
    end
  end
  // The installed PCC is well formed, its check operands are those of its
  // metadata at its address, and the core stays in Capability Pointer Mode.
  always_ff @(posedge i_clk) begin
    if (past_valid_q && !i_rst) begin
      p_pcc_wellformed :
      assert ((pcc_q.drv == riscv_pkg::yderive(pcc_q.meta)) &&
              !(pcc_q.ctag && pcc_q.drv.malformed));
      p_chk_matches_pcc :
      assert ((chk_q.top == riscv_pkg::ypcc_chk(addr_q, pcc_q).top) &&
              (chk_q.base == riscv_pkg::ypcc_chk(addr_q, pcc_q).base));
      p_chk_ok_needs_tag : assert (!chk_q.ok || pcc_q.ctag);
      p_capability_mode : assert (!o_int_mode);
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
  end

  // A watched ROB tag: the last target capability written for it.
  // A free input held constant (read_slang does not take the anyconst
  // attribute).
  logic [TagW-1:0] f_tag;
  always_ff @(posedge i_clk) if (f_past_valid) assume (f_tag == $past(f_tag));
  logic f_written;
  jalr_ent_t f_ent;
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
      // The PCC, its address and its check operands change only at an
      // install: trap entry, Debug Mode, xRET, or a committing JALR whose
      // resolution said it changes the PCC.
      p_changes_only_at_install :
      `RVY_PCC_LEMMA ((pcc_q == $past(pcc_q)) && (addr_q == $past(addr_q)) &&
                      (chk_q == $past(chk_q)) ||
                      $past(i_trap_install || i_debug_install || i_mret || i_sret || i_dret ||
                            (i_jalr_commit && jalr_rd_q.change)));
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
        p_debug_installs_root : `RVY_PCC_LEMMA (pcc_q == riscv_pkg::YPccRoot);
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
                        (!pcc_q.ctag ||
                         ($past(jalr_rd_q.ctag) && !pcc_q.meta[riscv_pkg::YMetaCT] &&
                          riscv_pkg::yrep_set($past(jalr_rd_q.addr), $past(i_jalr_target),
                                              pcc_q.drv))));
      end
      p_wellformed : `RVY_PCC_LEMMA (f_wellformed(pcc_q));
      p_chk_matches_pcc :
      `RVY_PCC_LEMMA ((chk_q.top == riscv_pkg::ypcc_chk(addr_q, pcc_q).top) &&
                      (chk_q.base == riscv_pkg::ypcc_chk(addr_q, pcc_q).base) &&
                      (chk_q.infinite == riscv_pkg::ypcc_chk(addr_q, pcc_q).infinite));
      p_chk_ok_is_pcc :
      `RVY_PCC_LEMMA (chk_q.ok == (pcc_q.ctag && riscv_pkg::ypcc_chk(addr_q, pcc_q).ok));
      p_capability_mode : `RVY_PCC_LEMMA (!o_int_mode);
    end
  end

  // A trap in the cycle a JALR installs saves the JALR's PCC.
  always_comb begin
    if (f_past_valid && !i_rst && i_jalr_commit && jalr_rd_q.change) begin
      p_save_is_jalr_pcc :
      `RVY_PCC_LEMMA ((o_save_pcc == jalr_pcc) && (o_save_pcc_addr == i_jalr_target));
    end
  end

  always_ff @(posedge i_clk) begin
    if (f_past_valid && !i_rst) begin
      c_jalr_install : cover (i_jalr_commit && jalr_rd_q.change && jalr_pcc.ctag);
      c_trap_then_xret : cover ($past(i_trap_install) && i_mret);
      c_jalr_untagged_target : cover (i_jalr_commit && jalr_rd_q.change && jalr_rd_q.ctag &&
                                      !jalr_pcc.ctag);
    end
  end
`undef RVY_PCC_LEMMA
`endif
endmodule : rvy_pcc
