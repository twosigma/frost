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
 * RVY capability unit
 *
 * Executes the RVY instructions that inspect or manipulate a capability and
 * are not address arithmetic (that runs in the integer ALUs, int_alu_shim):
 * inspection (YBASER, YPERMR, YTOPR, YLENR, YTAGR, YTYPER, YHIR, YEQ, YSS,
 * YAMASK, and in the hybrid build YMODER) and manipulation (YPERMC, YHIW,
 * YBNDSW, YBNDSWI, YBNDSRW, YBLD, YSEALE, YUNSEALS, and in the hybrid build
 * YMODEW), as the riscv-cheri specification defines them
 * (src/cheri/insns). None of them traps: a failed check clears the result's
 * capability tag. The arithmetic is riscv_pkg's capability helpers, which
 * formal/rvy_bounds_equiv.sby and formal/rvy_cap_equiv.sby prove against the
 * specification.
 *
 * The unit sits behind MUL_RS inside int_muldiv_shim, which routes these
 * operations here and shares the divider's completion port (CDB slot 2) with
 * it.
 *
 * Three cycles, one result per cycle:
 *   issue cycle  the operands, behind MUL_RS's CDB bypass mux, and the
 *                selection of base and length; registered in stage P
 *   stage P      the bounds decode of cs1 and cs2 (ybounds), the requested
 *                top (base + length) and the length's exponent (ysb_e);
 *                registered in stage A
 *   stage A      the bounds encode (ysetbounds), the subset test, the
 *                permissions and the result mux; written to the result FIFO
 *   FIFO output  expansion of YAMASK's exponent into its mask, the
 *                result's derived fields (yderive of its metadata; zero
 *                for an integer result), and the tag cleared if a set-bounds
 *                or build result fails integrity. The DIV adapter registers it.
 * Flush handling, the 4-entry result FIFO and its credit-based busy follow
 * int_muldiv_shim's multiplier path.
 */
module rvy_cap_unit (
    input  logic                                                           i_clk,
    input  logic                                                           i_rst_n,
    // From MUL_RS (issue output); i_issue_valid is the qualified issue into
    // the CU (a CU op, station valid, not busy).
    input  riscv_pkg::rs_issue_t                                           i_rs_issue,
    input  logic                                                           i_issue_valid,
    // Result towards the CDB adapter, and its acceptance
    output riscv_pkg::fu_complete_t                                        o_fu_complete,
    input  logic                                                           i_accepted,
    // Back-pressure: the result FIFO could overflow
    output logic                                                           o_busy,
    // Pipeline flush (full), and partial flush of results younger than the tag
    input  logic                                                           i_flush,
    input  logic                                                           i_flush_en,
    input  logic                    [riscv_pkg::ReorderBufferTagWidth-1:0] i_flush_tag,
    input  logic                    [riscv_pkg::ReorderBufferTagWidth-1:0] i_rob_head_tag
);
`ifdef FROST_RVY
  localparam int unsigned TagW = riscv_pkg::ReorderBufferTagWidth;
  localparam int unsigned XLEN = riscv_pkg::XLEN;
  localparam int unsigned CT   = riscv_pkg::YMetaCT;
  function automatic logic is_younger(input logic [TagW-1:0] entry_tag,
                                      input logic [TagW-1:0] flush_tag,
                                      input logic [TagW-1:0] head);
    logic [TagW:0] entry_age;
    logic [TagW:0] flush_age;
    begin
      entry_age  = {1'b0, entry_tag} - {1'b0, head};
      flush_age  = {1'b0, flush_tag} - {1'b0, head};
      is_younger = entry_age > flush_age;
    end
  endfunction
  // ---------------------------------------------------------------------------
  // Issue cycle: operand decode
  // ---------------------------------------------------------------------------
  riscv_pkg::yval_t            c1_in;
  riscv_pkg::yval_t            c2_in;
  logic             [XLEN-1:0] len_in;  // YBNDS*: rs2 or the decoded immediate; YAMASK: rs1
  logic             [XLEN-1:0] base_in;  // YBNDS*: cs1's address; YAMASK: 0
  logic                        is_yamask_in;
  assign c1_in = riscv_pkg::yval_t'(i_rs_issue.src1_value);
  assign c2_in = riscv_pkg::yval_t'(i_rs_issue.src2_value);
  assign is_yamask_in = (i_rs_issue.op == riscv_pkg::YAMASK);
  // YBNDS*: rs2 or the decoded immediate; YAMASK: rs1 with base 0.
  assign len_in = is_yamask_in ? c1_in.addr : (i_rs_issue.use_imm ? i_rs_issue.imm : c2_in.addr);
  assign base_in = is_yamask_in ? '0 : c1_in.addr;
  // ---------------------------------------------------------------------------
  // Stage P registers: the operands as issued
  // ---------------------------------------------------------------------------
  // TIMING: MUL_RS's issue value comes through its CDB bypass mux; the bounds
  // reconstruction (ybounds) behind it did not fit the issue cycle, so the
  // operands are registered first and decoded in stage P.
  logic                            p_valid;
  logic                            p_flushed;
  logic                 [TagW-1:0] p_tag;
  riscv_pkg::instr_op_e            p_op;
  riscv_pkg::yval_t                p_c1;
  riscv_pkg::yval_t                p_c2;
  logic                 [XLEN-1:0] p_base;
  logic                 [XLEN-1:0] p_len;

  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      p_valid   <= 1'b0;
      p_flushed <= 1'b0;
    end else if (i_flush) begin
      p_valid <= 1'b0;
    end else begin
      p_valid <= i_issue_valid;
      p_flushed <= i_issue_valid && i_flush_en && is_younger(
          i_rs_issue.rob_tag, i_flush_tag, i_rob_head_tag
      );
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_issue_valid) begin
      p_tag  <= i_rs_issue.rob_tag;
      p_op   <= i_rs_issue.op;
      p_c1   <= c1_in;
      p_c2   <= c2_in;
      p_base <= base_in;
      p_len  <= len_in;
    end
  end

  // ---------------------------------------------------------------------------
  // Stage A registers (stage P: the bounds decodes, top and exponent)
  // ---------------------------------------------------------------------------
  logic                            a_valid;
  logic                            a_flushed;
  logic                 [TagW-1:0] a_tag;
  riscv_pkg::instr_op_e            a_op;
  riscv_pkg::yval_t                a_c1;
  riscv_pkg::yval_t                a_c2;
  riscv_pkg::ybounds_t             a_b1;
  riscv_pkg::ybounds_t             a_b2;
  logic                 [XLEN-1:0] a_base;
  logic                 [XLEN-1:0] a_len;
  logic                 [  XLEN:0] a_top;
  logic                 [     5:0] a_e;
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
      a_valid   <= 1'b0;
      a_flushed <= 1'b0;
    end else if (i_flush) begin
      a_valid <= 1'b0;
    end else begin
      a_valid <= p_valid;
      // A partial flush while in stage P marks the entry here.
      a_flushed <= p_valid && (p_flushed || (i_flush_en && is_younger(
          p_tag, i_flush_tag, i_rob_head_tag
      )));
    end
  end
  always_ff @(posedge i_clk) begin
    if (p_valid) begin
      a_tag  <= p_tag;
      a_op   <= p_op;
      a_c1   <= p_c1;
      a_c2   <= p_c2;
      a_b1   <= riscv_pkg::ybounds(p_c1.addr, p_c1.meta, riscv_pkg::ydrv(p_c1));
      a_b2   <= riscv_pkg::ybounds(p_c2.addr, p_c2.meta, riscv_pkg::ydrv(p_c2));
      a_base <= p_base;
      a_len  <= p_len;
      a_top  <= {1'b0, p_base} + {1'b0, p_len};
      a_e    <= riscv_pkg::ysb_e(p_len);
    end
  end
  // ---------------------------------------------------------------------------
  // Stage A: the operation
  // ---------------------------------------------------------------------------
  // res_*: the result's tag, metadata and address; res_clr_mal: clear the tag
  // at the FIFO output if the result fails integrity (YBNDS*: a new encoding).
  logic                          res_tag;
  logic               [    63:0] res_meta;
  logic               [XLEN-1:0] res_addr;
  logic                          res_clr_mal;
  logic                          mal1;
  logic                          mal2;
  logic                          sealed1;
  logic                          sealed2;
  logic                          subset;
  riscv_pkg::ysetb_t             sb;
  riscv_pkg::ypermc_t            pc;
  logic               [  XLEN:0] len65;
  logic                          in_bounds;
  logic               [XLEN-1:0] rs2v;
  riscv_pkg::ydrv_t              d1;
  riscv_pkg::ydrv_t              d2;
`ifdef FROST_RVY_HYBRID
  riscv_pkg::ymt_t mw;
`endif
  always_comb begin
    // Through variables: Yosys cannot select a member of a call's result.
    d1 = riscv_pkg::ydrv(a_c1);
    d2 = riscv_pkg::ydrv(a_c2);
    mal1 = d1.malformed;
    mal2 = d2.malformed;
    sealed1 = a_c1.meta[CT];
    sealed2 = a_c2.meta[CT];
    rs2v = a_c2.addr;  // the integer rs2 of YPERMC, YHIW and YMODEW
    subset = riscv_pkg::ysubset_dec(a_b2, a_c2.meta, a_b1, a_c1.meta);
    sb = riscv_pkg::ysetbounds(a_base, a_len, a_top, a_e);
    pc = riscv_pkg::ypermc_insn(a_c1.meta, mal1, rs2v);
`ifdef FROST_RVY_HYBRID
    mw = riscv_pkg::ymodew(a_c1.meta, a_c1.ctag, mal1, rs2v[0]);
`endif
    len65 = a_b1.top - {1'b0, a_b1.base};
    // The requested bounds [base, base + length) inside cs1's (65-bit, no wrap);
    // false for a cs1 failing integrity.
    in_bounds = a_b1.valid && (a_base >= a_b1.base) && (a_top <= a_b1.top);
    // Integer results by default: metadata and tag 0.
    res_tag = 1'b0;
    res_meta = '0;
    res_addr = '0;
    res_clr_mal = 1'b0;
    unique case (a_op)
      riscv_pkg::YBASER: res_addr = a_b1.base;
      riscv_pkg::YPERMR: res_addr = riscv_pkg::yperms_word(a_c1.meta, mal1);
      riscv_pkg::YTOPR: res_addr = a_b1.top[XLEN] ? '1 : a_b1.top[XLEN-1:0];
      riscv_pkg::YLENR: res_addr = len65[XLEN] ? '1 : len65[XLEN-1:0];
      riscv_pkg::YTAGR: res_addr = XLEN'(a_c1.ctag);
      riscv_pkg::YTYPER: res_addr = XLEN'(sealed1);
      riscv_pkg::YHIR: res_addr = a_c1.meta;
      riscv_pkg::YEQ:
      res_addr = XLEN'({a_c1.ctag, a_c1.meta, a_c1.addr} == {a_c2.ctag, a_c2.meta, a_c2.addr});
      riscv_pkg::YSS: res_addr = XLEN'((a_c1.ctag == a_c2.ctag) && subset);
      // [0, rs1) encoded with base 0. Carry only the rounded exponent
      // across the queue so the mask shift follows the memory read.
      riscv_pkg::YAMASK: res_addr = XLEN'({sb.ie, sb.e});
      riscv_pkg::YPERMC: begin
        res_addr = a_c1.addr;
        res_meta = pc.meta;
        res_tag  = a_c1.ctag && !mal1 && !(sealed1 && pc.changed);
      end
      riscv_pkg::YHIW: begin
        res_addr = a_c1.addr;
        res_meta = rs2v;
      end
      riscv_pkg::YBNDSW, riscv_pkg::YBNDSRW: begin
        res_addr = a_c1.addr;
        res_meta = {a_c1.meta[63:27], sb.bnd};
        res_tag = a_c1.ctag && !sealed1 && in_bounds && (sb.exact || (a_op == riscv_pkg::YBNDSRW));
        res_clr_mal = 1'b1;
      end
      riscv_pkg::YBLD: begin
        res_addr = a_c2.addr;
        res_meta = a_c2.meta;
        res_tag = a_c1.ctag && !sealed1 && subset;
        // The integrity check on cs2 is mandatory before a tag is granted
        // (insns/cbld_32bit.adoc). The subset test has it from cs2's stored
        // derived fields; recompute it from the result's metadata as well.
        // YBLD does not unseal: the result keeps cs2's CT.
        res_clr_mal = 1'b1;
      end
      riscv_pkg::YSEALE: begin
        res_addr = a_c2.addr;
        res_meta = a_c2.meta;
        res_meta[CT] = 1'b1;
        res_tag = a_c2.ctag && !sealed2 && !mal2;
      end
      riscv_pkg::YUNSEALS: begin
        res_addr = a_c2.addr;
        res_meta = a_c2.meta;
        res_meta[CT] = 1'b0;
        // CT takes no part in the subset test
        res_tag = a_c1.ctag && !sealed1 && a_c2.ctag && sealed2 && subset;
      end
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODER: res_addr = XLEN'(riscv_pkg::ymoder(a_c1.meta, mal1));
      // The mode is rs2's bit 0.
      riscv_pkg::YMODEW: begin
        res_addr = a_c1.addr;
        res_meta = mw.meta;
        res_tag  = mw.ctag;
      end
`endif
      default: ;
    endcase
  end
  // ---------------------------------------------------------------------------
  // Result FIFO (4 entries, FF control with LUTRAM payload), as the MUL path
  // ---------------------------------------------------------------------------
  localparam int unsigned FifoDepth = 4;
  localparam int unsigned PayW = 2 + 64 + XLEN + 1;  // {mask, clr_mal, tag, meta, addr}
  logic [TagW-1:0] fifo_tag[FifoDepth];
  logic [FifoDepth-1:0] fifo_valid;
  logic [FifoDepth-1:0] fifo_flushed;
  logic [$clog2(FifoDepth+1)-1:0] fifo_count;
  logic [$clog2(FifoDepth)-1:0] fifo_wr_ptr;
  logic [$clog2(FifoDepth)-1:0] fifo_rd_ptr;
  logic fifo_push;
  logic fifo_pop;
  logic fifo_head_flushed;
  logic push_flush_young;
  logic [PayW-1:0] fifo_rd;
  sdp_dist_ram #(
      .ADDR_WIDTH($clog2(FifoDepth)),
      .DATA_WIDTH(PayW)
  ) u_fifo_value (
      .i_clk,
      .i_write_enable (fifo_push),
      .i_write_address(fifo_wr_ptr),
      .i_write_data   ({a_op == riscv_pkg::YAMASK, res_clr_mal, res_tag, res_meta, res_addr}),
      .i_read_address (fifo_rd_ptr),
      .o_read_data    (fifo_rd)
  );
  assign fifo_push = a_valid && !a_flushed;
  assign push_flush_young = i_flush_en && is_younger(a_tag, i_flush_tag, i_rob_head_tag);
  assign fifo_head_flushed = fifo_valid[fifo_rd_ptr] && fifo_flushed[fifo_rd_ptr];
  assign fifo_pop = (fifo_count != '0) && (i_accepted || fifo_head_flushed);
  always_ff @(posedge i_clk) begin
    if (!i_rst_n || i_flush) begin
      for (int i = 0; i < FifoDepth; i++) begin
        fifo_valid[i]   <= 1'b0;
        fifo_flushed[i] <= 1'b0;
      end
      fifo_wr_ptr <= '0;
      fifo_rd_ptr <= '0;
      fifo_count  <= '0;
    end else begin
      if (i_flush_en) begin
        for (int i = 0; i < FifoDepth; i++) begin
          if (fifo_valid[i] && !fifo_flushed[i] && is_younger(
                  fifo_tag[i], i_flush_tag, i_rob_head_tag
              ))
            fifo_flushed[i] <= 1'b1;
        end
      end
      // A popped slot is no longer valid, so a later partial flush does not
      // mark it. A push into the same slot in this cycle sets it again below.
      if (fifo_pop) fifo_valid[fifo_rd_ptr] <= 1'b0;
      if (fifo_push) begin
        fifo_tag[fifo_wr_ptr]     <= a_tag;
        fifo_valid[fifo_wr_ptr]   <= 1'b1;
        fifo_flushed[fifo_wr_ptr] <= push_flush_young;
        fifo_wr_ptr               <= fifo_wr_ptr + 1;
      end
      if (fifo_pop) fifo_rd_ptr <= fifo_rd_ptr + 1;
      case ({
        fifo_push, fifo_pop
      })
        2'b10:   fifo_count <= fifo_count + 1;
        2'b01:   fifo_count <= fifo_count - 1;
        default: fifo_count <= fifo_count;
      endcase
    end
  end
  // FIFO head: the result's derived fields follow from its metadata (an
  // integer result, metadata 0, gets drv_x = 0); YBNDS*/YBLD results failing
  // integrity lose their tag here.
  riscv_pkg::ydrv_t out_drv;
  logic out_clr_mal, out_mask;
  riscv_pkg::ysetb_t            out_sb;
  logic                         out_tag;
  logic              [    63:0] out_meta;
  logic              [XLEN-1:0] out_addr;
  always_comb begin
    {out_mask, out_clr_mal, out_tag, out_meta, out_addr} = fifo_rd;
    out_sb = '0;
    {out_sb.ie, out_sb.e} = out_addr[6:0];
    out_drv = riscv_pkg::yderive(out_meta);
    o_fu_complete.tag = fifo_tag[fifo_rd_ptr];
    o_fu_complete.valid = (fifo_count != '0) && !fifo_flushed[fifo_rd_ptr];
    o_fu_complete.value = riscv_pkg::ValW'({
      out_drv ^ riscv_pkg::YDrvZero,
      out_tag && !(out_clr_mal && out_drv.malformed),
      out_meta,
      out_mask ? riscv_pkg::yamask(out_sb) : out_addr
    });
    o_fu_complete.exception = 1'b0;
    o_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
    o_fu_complete.fp_flags = riscv_pkg::fp_flags_t'('0);
  end
  // Credit-based busy: a result in stage P, A or the FIFO holds a slot.
  logic [2:0] occupancy;
  assign occupancy = 3'(fifo_count) + 3'(p_valid && !p_flushed) + 3'(a_valid && !a_flushed);
  assign o_busy = occupancy >= 3'(FifoDepth);
`else
  // Without RVY nothing instantiates the unit, and its operations do not exist.
  assign o_fu_complete = '0;
  assign o_busy = 1'b0;
`endif
endmodule : rvy_cap_unit
