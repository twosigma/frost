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
 * Integer ALU Shim
 *
 * Translates rs_issue_t from the INT reservation station into the ALU's native
 * port interface and packs the result into fu_complete_t for the CDB.
 *
 * The ALU presents the result in the issue cycle. For a capability
 * address change the station first presents the same operands for one
 * cycle with valid low, to form the new address for the range check.
 * M-extension operations issue
 * through MUL_RS to int_muldiv_shim.
 *
 * Dispatch puts JALR's link address (PC + 2 or PC + 4) in imm and its
 * I-immediate in jalr_imm for branch resolution. For AUIPC, imm is PC + imm_u.
 *
 * Conditional branches do not write the CDB: o_fu_complete.valid follows the
 * RS's predecoded i_issue_writes_cdb_hint, which is clear for them, and branch
 * resolution runs on its own path. JALR does complete here, so its link
 * address wakes dependents. ECALL, EBREAK, illegal instructions and fetch
 * faults complete as exceptions. A CSR instruction sends its write operand to
 * the CDB; the CSR itself is read and written at commit. The CSR operand and
 * the fetch-fault value enter the result through the ALU's i_side_result.
 *
 * With RVY the shim supplies capability addresses on i_side_result
 * and takes AUIPC and JALR links from dispatch's capability operands.
 * The upper bits come from the capability operation in parallel.
 */
module int_alu_shim #(
    parameter bit USE_SHIFT_AMOUNT_HINT = 1'b0
) (
    input logic i_clk,
    input logic i_rst_n,

    // From INT reservation station (issue output)
    input riscv_pkg::rs_issue_t       i_rs_issue,
    input logic                       i_issue_writes_cdb_hint,
    // Used only with USE_SHIFT_AMOUNT_HINT. The hint belongs to
    // the same issue packet and must equal the amount the ALU would select.
    input logic                 [5:0] i_shift_amount_hint,

    // FU completion to CDB adapter
    output riscv_pkg::fu_complete_t o_fu_complete,

    // The RS holds address changes for preparation. Issue is always ready.
    output logic o_fu_busy
);

  // ---------------------------------------------------------------------------
  // Reconstruct instruction fields needed by the ALU
  // ---------------------------------------------------------------------------
  riscv_pkg::instr_t alu_instruction;

  always_comb begin
    alu_instruction              = '0;
    // Opcode controls the ALU's internal operand_b mux:
    //   OPC_OP_IMM -> use sign-extended i_immediate_i_type
    //   OPC_OP     -> use i_operand_b (register value)
    alu_instruction.opcode       = i_rs_issue.use_imm ? riscv_pkg::OPC_OP_IMM : riscv_pkg::OPC_OP;
    // source_reg_2 provides the shift amount for immediate-shift operations
    // (SLLI, SRLI, SRAI, BSETI, BCLRI, BINVI, BEXTI, RORI); on RV64 the
    // base shifts carry shamt[5] in instruction bit 25 = funct7[0].
    alu_instruction.source_reg_2 = i_rs_issue.imm[4:0];
    alu_instruction.funct7[0]    = i_rs_issue.imm[5];
  end

  // ---------------------------------------------------------------------------
  // Operation classes the ALU has no result group for
  // ---------------------------------------------------------------------------
  logic is_csr_imm_op;
  assign is_csr_imm_op = (i_rs_issue.op == riscv_pkg::CSR_IMM);

  // CSR register ops and vector arithmetic with a scalar operand hand rs1 to
  // the ROB (a CSR's write operand; the vector engine's scalar).
  logic is_csr_reg_op;
  assign is_csr_reg_op = (i_rs_issue.op == riscv_pkg::CSR_REG) ||
                          (i_rs_issue.op == riscv_pkg::VARITH_X);

  logic is_ecall_op;
  logic is_ebreak_op;
  logic is_illegal_op;
  logic is_fetch_fault_op;
  logic is_fetch_page_fault_op;
  assign is_ecall_op = (i_rs_issue.op == riscv_pkg::ECALL);
  assign is_ebreak_op = (i_rs_issue.op == riscv_pkg::EBREAK);
  assign is_illegal_op = (i_rs_issue.op == riscv_pkg::ILLEGAL);
  // Fetch-fault pseudo-ops carry an instruction access fault
  // (cause 1) or an instruction page fault (cause 12). epc is the entry's PC.
  // xtval arrives precomputed in imm: PC + the offset of the faulting
  // portion (2 for a page-straddling instruction whose second halfword
  // faulted, 0 otherwise). It rides the CDB value slot, like a data fault's VA.
  assign is_fetch_fault_op = (i_rs_issue.op == riscv_pkg::FETCH_FAULT);
  assign is_fetch_page_fault_op = (i_rs_issue.op == riscv_pkg::FETCH_PAGE_FAULT);

  // The ALU ORs in a CSR write operand or a fetch fault's xtval. These ops
  // select no ALU result group; all other ops contribute zero here.
  // ECALL, EBREAK and ILLEGAL complete with a zero value.
  logic [riscv_pkg::XLEN-1:0] side_result;
  assign side_result =
      ({riscv_pkg::XLEN{is_fetch_fault_op || is_fetch_page_fault_op}} & i_rs_issue.imm) |
      ({riscv_pkg::XLEN{is_csr_imm_op}} & riscv_pkg::XLEN'(i_rs_issue.csr_imm)) |
      ({riscv_pkg::XLEN{is_csr_reg_op}} & i_rs_issue.src1_value[riscv_pkg::XLEN-1:0]);

  // ---------------------------------------------------------------------------
  // ALU instantiation
  // ---------------------------------------------------------------------------
  logic [riscv_pkg::XLEN-1:0] alu_result;
`ifdef FROST_RVY
  logic [riscv_pkg::XLEN-1:0] capability_address;
`endif

  alu #(
      .XLEN(riscv_pkg::XLEN),
      .USE_SHIFT_AMOUNT_HINT(USE_SHIFT_AMOUNT_HINT)
  ) u_alu (
`ifndef SYNTHESIS
`ifndef FORMAL
      .i_clk(i_clk),
`endif
`endif
      .i_instruction(alu_instruction),
      .i_instruction_operation(i_rs_issue.op),
      .i_operand_a(i_rs_issue.src1_value[riscv_pkg::XLEN-1:0]),
      .i_operand_b(i_rs_issue.src2_value[riscv_pkg::XLEN-1:0]),
      .i_shift_amount_hint(i_shift_amount_hint),
`ifdef FROST_RVY
      // Keep integer arithmetic off the capability result mux. Dispatch
      // supplies the PC-relative capability in the otherwise unused source.
      .i_immediate_u_type((i_rs_issue.op == riscv_pkg::AUIPC) ?
          i_rs_issue.src1_value[riscv_pkg::XLEN-1:0] : i_rs_issue.imm),
      .i_immediate_i_type(i_rs_issue.imm),
      .i_link_address((i_rs_issue.op == riscv_pkg::JALR) ?
          i_rs_issue.src2_value[riscv_pkg::XLEN-1:0] : i_rs_issue.imm),
      .i_side_result(side_result | capability_address),
`else
      .i_immediate_u_type(i_rs_issue.imm),
      .i_immediate_i_type(i_rs_issue.imm),
      // JALR's link address rides the immediate word (dispatch puts it there).
      .i_link_address(i_rs_issue.imm),
      .i_side_result(side_result),
`endif
      .o_result(alu_result)
  );

  // ---------------------------------------------------------------------------
  // RVY address arithmetic (RVY only)
  // ---------------------------------------------------------------------------
  // YMV, YADD[I], YADDRW and YSHnADD[.UW] keep the metadata and derived
  // fields of the capability operand and change its address. The result's
  // capability tag survives if the operand has it, is not sealed and the new
  // address is in its Representable Range (which a capability failing
  // integrity never is). YMV copies the operand whole. The shifted forms take
  // the capability from rs2 and the integer from rs1.
  logic                       rvy_op;
  logic [riscv_pkg::ValW-1:0] rvy_value;
`ifdef FROST_RVY
  if (riscv_pkg::RVY) begin : gen_rvy_alu
    riscv_pkg::yval_t src1, src2, cap;
    riscv_pkg::yval_t cap_q;
    logic [riscv_pkg::XLEN-1:0] new_addr_q;
    logic is_shift_add, is_uw;
    logic [2:0] shift;
    logic [riscv_pkg::XLEN-1:0] increment, sum, new_addr;
    logic representable;

    assign src1   = riscv_pkg::yval_t'(i_rs_issue.src1_value);
    assign src2   = riscv_pkg::yval_t'(i_rs_issue.src2_value);
    assign rvy_op = riscv_pkg::rvy_is_alu_op(i_rs_issue.op);
    // These operations select no native ALU group. A move uses the
    // incoming address and a change uses the prepared address.
    assign capability_address = {riscv_pkg::XLEN{rvy_op}} &
        rvy_value[riscv_pkg::XLEN-1:0];

    always_comb begin
      is_shift_add = 1'b1;
      is_uw = 1'b0;
      shift = 3'd0;
      unique case (i_rs_issue.op)
        riscv_pkg::YSH1ADD: shift = 3'd1;
        riscv_pkg::YSH2ADD: shift = 3'd2;
        riscv_pkg::YSH3ADD: shift = 3'd3;
        riscv_pkg::YSH4ADD: shift = 3'd4;
        riscv_pkg::YSH1ADD_UW: begin
          is_uw = 1'b1;
          shift = 3'd1;
        end
        riscv_pkg::YSH2ADD_UW: begin
          is_uw = 1'b1;
          shift = 3'd2;
        end
        riscv_pkg::YSH3ADD_UW: begin
          is_uw = 1'b1;
          shift = 3'd3;
        end
        riscv_pkg::YSH4ADD_UW: begin
          is_uw = 1'b1;
          shift = 3'd4;
        end
        default: is_shift_add = 1'b0;
      endcase

      cap = is_shift_add ? src2 : src1;
      if (is_shift_add)
        increment = (is_uw ? riscv_pkg::XLEN'(src1.addr[31:0]) : src1.addr) << shift;
      else if (i_rs_issue.use_imm) increment = i_rs_issue.imm;  // YADDI
      else increment = src2.addr;
      sum = cap.addr + increment;

      new_addr = (i_rs_issue.op == riscv_pkg::YADDRW) ? src2.addr : sum;
    end

    // The station owns the tag, flush and hold state for both cycles.
    // Repeating a blocked packet recomputes the same pair. YMV bypasses
    // the registers and passes the whole value through in one cycle.
    always_ff @(posedge i_clk) begin
      cap_q <= cap;
      new_addr_q <= new_addr;
    end
    assign representable = riscv_pkg::yrep_set(cap_q.addr, new_addr_q, riscv_pkg::ydrv(cap_q));
    assign rvy_value = (i_rs_issue.op == riscv_pkg::YMV) ? riscv_pkg::ValW'(src1) :
        riscv_pkg::ValW'({
          cap_q.drv_x,
          cap_q.ctag && !cap_q.meta[riscv_pkg::YMetaCT] && representable,
          cap_q.meta,
          new_addr_q
        });

`ifndef SYNTHESIS
    always_ff @(posedge i_clk) begin
      if (i_rst_n && i_rs_issue.valid && rvy_op && i_rs_issue.op != riscv_pkg::YMV) begin
        p_address_pair : assert (cap_q == cap && new_addr_q == new_addr);
        p_address_tag :
        assert (representable == ((i_rs_issue.op == riscv_pkg::YADDRW) ?
                riscv_pkg::yrep_set(cap.addr, src2.addr, riscv_pkg::ydrv(cap)) :
                riscv_pkg::yrep_add(cap.addr, increment, riscv_pkg::ydrv(cap))));
      end
    end
`endif
  end
`else
  assign rvy_op = 1'b0;
  assign rvy_value = '0;
`endif

  // ---------------------------------------------------------------------------
  // Pack output into fu_complete_t
  // ---------------------------------------------------------------------------
  always_comb begin
    o_fu_complete.tag       = i_rs_issue.rob_tag;
    // The RS clears this hint for conditional branches.
    o_fu_complete.valid     = i_rs_issue.valid & i_issue_writes_cdb_hint;
    // RVY: a CSR register operation hands over the whole rs1 value, since
    // CSRRW of a capability CSR writes its metadata and capability tag too.
    // AUIPC's result and a JALR's link are built from the PCC by dispatch,
    // in the operand each does not use (rs1 and rs2).
`ifdef FROST_RVY
    o_fu_complete.value[riscv_pkg::XLEN-1:0] = alu_result;
    o_fu_complete.value[riscv_pkg::ValW-1:riscv_pkg::XLEN] =
        rvy_op ? rvy_value[riscv_pkg::ValW-1:riscv_pkg::XLEN] :
        (i_rs_issue.op == riscv_pkg::CSR_REG || i_rs_issue.op == riscv_pkg::AUIPC) ?
        i_rs_issue.src1_value[riscv_pkg::ValW-1:riscv_pkg::XLEN] :
        (i_rs_issue.op == riscv_pkg::JALR) ?
        i_rs_issue.src2_value[riscv_pkg::ValW-1:riscv_pkg::XLEN] : '0;
`else
    o_fu_complete.value     = rvy_op ? rvy_value :
        (riscv_pkg::RVY && ((i_rs_issue.op == riscv_pkg::CSR_REG) ||
                            (i_rs_issue.op == riscv_pkg::AUIPC))) ? i_rs_issue.src1_value :
        (riscv_pkg::RVY && (i_rs_issue.op == riscv_pkg::JALR)) ? i_rs_issue.src2_value :
        riscv_pkg::ValW'(alu_result);
`endif
    o_fu_complete.exception = 1'b0;
    o_fu_complete.exc_cause = riscv_pkg::exc_cause_t'('0);
    o_fu_complete.fp_flags  = riscv_pkg::fp_flags_t'('0);

    if (is_ecall_op || is_ebreak_op || is_illegal_op || is_fetch_fault_op ||
        is_fetch_page_fault_op) begin
      // Synchronous traps complete on CDB so the ROB can take them precisely at commit.
      o_fu_complete.exception = 1'b1;
      o_fu_complete.exc_cause = riscv_pkg::exc_cause_t'(
          is_fetch_page_fault_op ? riscv_pkg::ExcInstrPageFault[riscv_pkg::ExcCauseWidth-1:0] :
          is_fetch_fault_op ? riscv_pkg::ExcInstrAccessFault[riscv_pkg::ExcCauseWidth-1:0] :
          is_illegal_op ? riscv_pkg::ExcIllegalInstr[riscv_pkg::ExcCauseWidth-1:0] :
          is_ecall_op ? riscv_pkg::ExcEcallMmode[riscv_pkg::ExcCauseWidth-1:0] :
          riscv_pkg::ExcBreakpoint[riscv_pkg::ExcCauseWidth-1:0]);
    end
  end

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (!i_rst_n) reset_seen_q <= 1'b1;
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (reset_seen_q && i_rst_n && i_rs_issue.valid) begin
`ifndef FORMAL
      // The wrapper's formal harness leaves op/RS pairing symbolic, so this
      // check runs in simulation only.
      assert (!(i_rs_issue.op inside {
        riscv_pkg::MUL, riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU,
        riscv_pkg::DIV, riscv_pkg::DIVU, riscv_pkg::REM, riscv_pkg::REMU,
        riscv_pkg::MULW, riscv_pkg::DIVW, riscv_pkg::DIVUW,
        riscv_pkg::REMW, riscv_pkg::REMUW
      }))
      else $error("int_alu_shim: M-extension operation must issue through int_muldiv_shim");
`endif

      if (i_issue_writes_cdb_hint) begin
        assert (i_rs_issue.op != riscv_pkg::BEQ && i_rs_issue.op != riscv_pkg::BNE &&
                i_rs_issue.op != riscv_pkg::BLT && i_rs_issue.op != riscv_pkg::BGE &&
                i_rs_issue.op != riscv_pkg::BLTU && i_rs_issue.op != riscv_pkg::BGEU)
        else $error("int_alu_shim: writeback hint asserted for conditional branch");
      end else begin
        assert (i_rs_issue.op == riscv_pkg::BEQ || i_rs_issue.op == riscv_pkg::BNE ||
                i_rs_issue.op == riscv_pkg::BLT || i_rs_issue.op == riscv_pkg::BGE ||
                i_rs_issue.op == riscv_pkg::BLTU || i_rs_issue.op == riscv_pkg::BGEU)
        else $error("int_alu_shim: writeback hint cleared for non-branch op");
      end
    end
  end
`endif

  assign o_fu_busy = 1'b0;

endmodule : int_alu_shim
