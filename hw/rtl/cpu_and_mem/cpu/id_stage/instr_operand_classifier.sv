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

// Classify dispatch operands in parallel with instr_decoder. i_instr is PD's
// instruction before NOP injection. i_inject_nop selects the NOP class;
// i_illegal or i_fetch_fault overrides it with the neutral class. i_illegal
// combines the decoder's flag for the selected instruction, PD's illegal
// flag, and ID's mstatus.FS=Off check. VECTOR adds the vector floating-point
// classes.
module instr_operand_classifier #(
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256
) (
    input riscv_pkg::instr_t i_instr,
    input logic i_inject_nop,
    input logic i_illegal,
    input logic i_fetch_fault,
    output logic o_has_int_dest,
    output logic o_has_fp_dest,
    output logic o_uses_int_rs1,
    output logic o_uses_int_rs2,
    output logic o_uses_fp_rs1,
    output logic o_uses_fp_rs2,
    output logic o_uses_fp_rs3,
    output logic [2:0] o_rs_type,
    output logic o_is_int_store,
    output logic o_is_branch_or_jump,
    output logic o_is_fence,
    output logic o_is_fence_i,
    output logic o_is_sfence_vma,
    output logic o_is_csr_imm,
    output logic o_has_fp_flags,
    // The instruction takes a load-queue or store-queue entry at dispatch.
    output logic o_needs_lq,
    output logic o_needs_sq
);
  localparam logic [2:0] ZvvmEnabled = riscv_pkg::zvvm_datapaths(VECTOR, VLEN);
  typedef struct packed {
    logic has_int_dest, has_fp_dest;
    logic uses_int_rs1, uses_int_rs2, uses_fp_rs1, uses_fp_rs2, uses_fp_rs3;
    logic [2:0] rs_type;
    logic is_int_store, is_branch_or_jump, is_fence, is_fence_i;
    logic is_sfence_vma, is_csr_imm, has_fp_flags;
    logic needs_lq, needs_sq;
  } operand_class_t;

  operand_class_t raw_class, selected_class;
  logic fp_int_input, fp_int_output, fp_two_sources, fp_no_source;
  // funct7[6:2] names the operation and funct7[1:0] its format (S, D or H),
  // which has no effect on the operand classes.
  // Integer to FP: FCVT.fmt.int (11010), FMV.fmt.X and FLI (11110).
  assign fp_int_input = (i_instr.funct7[6:2] == 5'b11010) || (i_instr.funct7[6:2] == 5'b11110);
  // FP to integer: FCVT.int.fmt (11000), FMV.X.fmt and FCLASS (11100), compares (10100).
  assign fp_int_output = (i_instr.funct7[6:2] == 5'b11000) ||
      (i_instr.funct7[6:2] == 5'b11100) || (i_instr.funct7[6:2] == 5'b10100);
  // Zfa FLI (rs2 00001): rs1 indexes a constant.
  assign fp_no_source = (i_instr.funct7[6:2] == 5'b11110) && i_instr.source_reg_2[0];
  // FADD, FSUB, FMUL, FDIV (000xx), FSGNJ (00100), FMIN/FMAX (00101), compares (10100).
  assign fp_two_sources = (i_instr.funct7[6:4] == 3'b000) ||
      (i_instr.funct7[6:3] == 4'b0010) || (i_instr.funct7[6:2] == 5'b10100);

  logic vector_mem;
  assign vector_mem = riscv_pkg::is_vector_mem(i_instr.opcode, i_instr.funct3);

  always_comb begin
    raw_class = '0;
    raw_class.rs_type = riscv_pkg::RS_INT;
    case (i_instr.opcode)
      riscv_pkg::OPC_OP, riscv_pkg::OPC_OP_32: begin
        raw_class.has_int_dest = 1'b1;
        raw_class.uses_int_rs1 = 1'b1;
        raw_class.uses_int_rs2 = 1'b1;
        raw_class.rs_type = ((i_instr.funct7 == 7'b0000001) ||
            (i_instr.opcode == riscv_pkg::OPC_OP && i_instr.funct7 == 7'b0000101 &&
             (i_instr.funct3 == 3'b001 || i_instr.funct3 == 3'b010 ||
              i_instr.funct3 == 3'b011))) ? riscv_pkg::RS_MUL : riscv_pkg::RS_INT;
      end
      riscv_pkg::OPC_OP_IMM, riscv_pkg::OPC_OP_IMM_32: begin
        raw_class.has_int_dest = 1'b1;
        raw_class.uses_int_rs1 = 1'b1;
      end
      riscv_pkg::OPC_LUI, riscv_pkg::OPC_AUIPC: raw_class.has_int_dest = 1'b1;
      riscv_pkg::OPC_JAL: begin
        raw_class.has_int_dest = 1'b1;
        raw_class.is_branch_or_jump = 1'b1;
        raw_class.rs_type = riscv_pkg::RS_NONE;
      end
      riscv_pkg::OPC_JALR: begin
        raw_class.has_int_dest = 1'b1;
        raw_class.uses_int_rs1 = 1'b1;
        raw_class.is_branch_or_jump = 1'b1;
      end
      riscv_pkg::OPC_BRANCH: begin
        raw_class.uses_int_rs1 = 1'b1;
        raw_class.uses_int_rs2 = 1'b1;
        raw_class.is_branch_or_jump = 1'b1;
      end
      // A vector load or store (a vector width) executes at the ROB head
      // without a reservation station or load/store-queue entry, reading its
      // rs1 base from the extra integer register-file port at the head.
      riscv_pkg::OPC_LOAD, riscv_pkg::OPC_LOAD_FP: begin
        if (vector_mem) begin
          raw_class.rs_type = riscv_pkg::RS_NONE;
        end else begin
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.has_int_dest = i_instr.opcode == riscv_pkg::OPC_LOAD;
          raw_class.has_fp_dest = i_instr.opcode == riscv_pkg::OPC_LOAD_FP;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_lq = 1'b1;
        end
      end
      riscv_pkg::OPC_STORE, riscv_pkg::OPC_STORE_FP: begin
        if (vector_mem) begin
          raw_class.rs_type = riscv_pkg::RS_NONE;
        end else begin
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.uses_int_rs2 = i_instr.opcode == riscv_pkg::OPC_STORE;
          raw_class.uses_fp_rs2 = i_instr.opcode == riscv_pkg::OPC_STORE_FP;
          raw_class.is_int_store = i_instr.opcode == riscv_pkg::OPC_STORE;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_sq = 1'b1;
        end
      end
      riscv_pkg::OPC_AMO: begin
        raw_class.has_int_dest = 1'b1;
        raw_class.uses_int_rs1 = 1'b1;
        raw_class.uses_int_rs2 = i_instr.funct7[6:2] != 5'b00010;  // LR has no rs2.
        raw_class.rs_type = riscv_pkg::RS_MEM;
        // SC takes a store-queue entry; LR and every other AMO a load-queue one.
        raw_class.needs_lq = i_instr.funct7[6:2] != 5'b00011;
        raw_class.needs_sq = i_instr.funct7[6:2] == 5'b00011;
      end
      riscv_pkg::OPC_FMADD, riscv_pkg::OPC_FMSUB,
      riscv_pkg::OPC_FNMSUB, riscv_pkg::OPC_FNMADD: begin
        raw_class.has_fp_dest = 1'b1;
        raw_class.uses_fp_rs1 = 1'b1;
        raw_class.uses_fp_rs2 = 1'b1;
        raw_class.uses_fp_rs3 = 1'b1;
        raw_class.has_fp_flags = 1'b1;
        raw_class.rs_type = riscv_pkg::RS_FP;
      end
      riscv_pkg::OPC_OP_FP: begin
        raw_class.has_int_dest = fp_int_output;
        raw_class.has_fp_dest = !fp_int_output;
        raw_class.uses_int_rs1 = fp_int_input && !fp_no_source;
        raw_class.uses_fp_rs1 = !fp_int_input;
        raw_class.uses_fp_rs2 = fp_two_sources;
        raw_class.has_fp_flags = 1'b1;
        raw_class.rs_type = riscv_pkg::RS_FP;
      end
      riscv_pkg::OPC_MISC_MEM: begin
        // PAUSE (0x0100000F) uses INT_RS with no operands and does not drain
        // committed stores. Keep this encoding in sync with instr_decoder.
        if (i_instr.funct3 == 3'b000 && i_instr.funct7 == 7'b0000000 &&
            i_instr.source_reg_2 == 5'b10000 && i_instr.source_reg_1 == '0 &&
            i_instr.dest_reg == '0)
          raw_class.rs_type = riscv_pkg::RS_INT;
        else if (i_instr.funct3 == 3'b010) begin
          // CBO.ZERO: a store of the block containing rs1. Bits 24:20 hold
          // funct12, not rs2; i_illegal covers the encodings that are not it.
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.is_int_store = 1'b1;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_sq = 1'b1;
        end else begin
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.is_fence = i_instr.funct3 == 3'b000;
          raw_class.is_fence_i = i_instr.funct3 == 3'b001;
        end
      end
      riscv_pkg::OPC_CSR: begin
        if (i_instr.funct3[1:0] != 2'b00) begin
          raw_class.has_int_dest = 1'b1;
          raw_class.uses_int_rs1 = !i_instr.funct3[2];
          raw_class.is_csr_imm   = i_instr.funct3[2];
        end else if (i_instr.funct3[2]) begin
          // Zimop MOP.R / MOP.RR: INT_RS, no operands, writes zero to rd.
          // i_illegal covers the funct3=100 encodings that are not MOPs.
          raw_class.has_int_dest = 1'b1;
        end else if (i_instr.funct7 == 7'b0001001 || i_instr.funct7 == 7'b0001011) begin
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.is_fence_i = 1'b1;
          raw_class.is_sfence_vma = 1'b1;
          // rs1 is the address filter and rs2 the ASID filter. The MEM_RS
          // entry waits for both and hands them to the ROB when it issues
          // (x0 reads as ready zero; dispatch records which are nonzero).
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.uses_int_rs2 = 1'b1;
        end else if (i_instr.funct7 == 7'b0001100) begin
          raw_class.rs_type  = riscv_pkg::RS_MEM;
          raw_class.is_fence = 1'b1;
        end else if ({i_instr.funct7, i_instr.source_reg_2} != 12'h000 &&
                     {i_instr.funct7, i_instr.source_reg_2} != 12'h001 &&
                     {i_instr.funct7, i_instr.source_reg_2[3:0]} != 11'b0000000_1101) begin
          // Legal xRET / WFI. ECALL, EBREAK and Zawrs WRS.NTO/WRS.STO (both
          // PAUSE) keep the INT_RS class.
          raw_class.rs_type = riscv_pkg::RS_NONE;
        end
      end
      // Vector configuration (funct3 111): rd, AVL in rs1 (not vsetivli),
      // vtype in rs2 (vsetvl only), MUL_RS. Vector arithmetic: no rd, rs1
      // only as the .vx scalar, INT_RS (which hands the scalar to the ROB).
      riscv_pkg::OPC_OP_V:
      if (i_instr.funct3 == 3'b111) begin
        raw_class.has_int_dest = 1'b1;
        raw_class.uses_int_rs1 = i_instr.funct7[6:5] != 2'b11;
        raw_class.uses_int_rs2 = i_instr.funct7 == 7'b1000000;
        raw_class.rs_type = riscv_pkg::RS_MUL;
      end else if (i_instr.funct3 == 3'b010 && i_instr.funct7[6:1] == 6'b010000) begin
        // vmv.x.s, vcpop.m, vfirst.m: rd only, completed off the ROB head
        raw_class.has_int_dest = 1'b1;
        raw_class.rs_type = riscv_pkg::RS_NONE;
      end else if (VECTOR && riscv_pkg::vector_matrix_ok(
              32'(i_instr), ZvvmEnabled[1], ZvvmEnabled[2]
          )) begin
        raw_class.rs_type = riscv_pkg::RS_NONE;
        raw_class.has_fp_flags = (i_instr.funct3 == 3'b001);
      end else if (VECTOR && (i_instr.funct3 == 1 || i_instr.funct3 == 5)) begin
        // Vector FP, with the vector unit. vfmv.f.s writes its f register
        // and the .vf forms carry their scalar through FP_RS. Every vector FP
        // completion carries zero flags, so retirement dirties FS only by
        // vfmv.f.s's register write; the committed engine sends the flags
        // its active elements raise, and only nonzero flags dirty FS.
        raw_class.has_fp_flags = 1'b1;
        if (i_instr.funct3 == 1 && i_instr.funct7[6:1] == 6'h10) begin
          raw_class.has_fp_dest = 1'b1;
          raw_class.rs_type = riscv_pkg::RS_NONE;
        end else if (i_instr.funct3 == 5) begin
          raw_class.uses_fp_rs1 = 1'b1;
          raw_class.rs_type = riscv_pkg::RS_FP;
        end
      end else begin
        raw_class.uses_int_rs1 = (i_instr.funct3 == 3'b100) || (i_instr.funct3 == 3'b110);
      end
      riscv_pkg::OPC_OP_VE: if (VECTOR) raw_class.rs_type = riscv_pkg::RS_NONE;
      default: ;  // Illegal opcode: i_illegal selects the neutral class.
    endcase

    // RVY capability operations. The decoder owns legality (i_illegal);
    // this follows funct7[2:0], which names the register operands. Address
    // arithmetic uses INT_RS, the capability unit's operations MUL_RS.
    // Without RVY the opcode has no arm above and this does not exist.
    if (riscv_pkg::RVY && (i_instr.opcode == riscv_pkg::OPC_RVY_A)) begin
      raw_class.has_int_dest = 1'b1;
      unique case (i_instr.funct3)
        3'b000:
        unique case (i_instr.funct7)
          // YADD; with rs2 = x0 it is YMV, which reads rs1 only.
          7'b0000011: begin
            raw_class.uses_int_rs1 = 1'b1;
            raw_class.uses_int_rs2 = i_instr.source_reg_2 != '0;
          end
          // YADDRW and YSHnADD[.UW]
          7'b0001011, 7'b0000101, 7'b0001101, 7'b0010101, 7'b0011101,
          7'b0100101, 7'b0101101, 7'b0110101, 7'b0111101: begin
            raw_class.uses_int_rs1 = 1'b1;
            raw_class.uses_int_rs2 = 1'b1;
          end
          // One-operand forms: bits 24:20 select the operation.
          7'b1111010, 7'b1111000: begin
            raw_class.rs_type = riscv_pkg::RS_MUL;
            raw_class.uses_int_rs1 = 1'b1;
          end
          // YSEALE reads cs2 only; its rs1 field is 0.
          7'b0010111: begin
            raw_class.rs_type = riscv_pkg::RS_MUL;
            raw_class.uses_int_rs2 = 1'b1;
          end
`ifdef FROST_RVY_HYBRID
          // Zyhybrid: YMODEW (rd != x0) is a two-operand capability unit
          // operation; YMODESW (rd = x0) is decoded as FENCE.I and takes its
          // class (no operands, no result).
          7'b0101011:
          if (i_instr.dest_reg == 5'd0) begin
            raw_class.has_int_dest = 1'b0;
            raw_class.rs_type = riscv_pkg::RS_MEM;
            raw_class.is_fence_i = 1'b1;
          end else begin
            raw_class.rs_type = riscv_pkg::RS_MUL;
            raw_class.uses_int_rs1 = 1'b1;
            raw_class.uses_int_rs2 = 1'b1;
          end
`endif
          default: begin
            raw_class.rs_type = riscv_pkg::RS_MUL;
            raw_class.uses_int_rs1 = 1'b1;
            raw_class.uses_int_rs2 = 1'b1;
          end
        endcase
        // LY: a load-queue resident with cs1 as its base and a capability
        // result.
        3'b001: begin
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_lq = 1'b1;
        end
        // SY: a store-queue resident with cs1 as its base and cs2 as its
        // data; it writes no register.
        3'b010: begin
          raw_class.has_int_dest = 1'b0;
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.uses_int_rs2 = 1'b1;
          raw_class.is_int_store = 1'b1;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_sq = 1'b1;
        end
        // LR.Y, SC.Y and AMOSWAP.Y: classed as OPC_AMO's LR, SC and AMOs are.
        // SC.Y takes a store-queue entry and LR.Y and AMOSWAP.Y a load-queue
        // one; LR.Y has no cs2.
        3'b011: begin
          raw_class.uses_int_rs1 = 1'b1;
          raw_class.uses_int_rs2 = i_instr.funct7[6:2] != 5'b00010;
          raw_class.rs_type = riscv_pkg::RS_MEM;
          raw_class.needs_lq = i_instr.funct7[6:2] != 5'b00011;
          raw_class.needs_sq = i_instr.funct7[6:2] == 5'b00011;
        end
        // YADDI: cs1 and an immediate.
        3'b100: raw_class.uses_int_rs1 = 1'b1;
        // YBNDSWI: cs1 and an immediate.
        default: begin
          raw_class.rs_type = riscv_pkg::RS_MUL;
          raw_class.uses_int_rs1 = 1'b1;
        end
      endcase

    end

    selected_class = raw_class;
    if (i_inject_nop) begin
      selected_class = '0;
      selected_class.rs_type = riscv_pkg::RS_INT;
      selected_class.has_int_dest = 1'b1;
      selected_class.uses_int_rs1 = 1'b1;
    end
    // Illegal instructions and fetch faults use INT_RS without operands or
    // load- or store-queue entries. Fetch-fault fields are not valid operands.
    if (i_illegal || i_fetch_fault) begin
      selected_class = '0;
      selected_class.rs_type = riscv_pkg::RS_INT;
    end
  end

  assign {o_has_int_dest, o_has_fp_dest, o_uses_int_rs1, o_uses_int_rs2,
          o_uses_fp_rs1, o_uses_fp_rs2, o_uses_fp_rs3, o_rs_type,
          o_is_int_store, o_is_branch_or_jump, o_is_fence, o_is_fence_i,
          o_is_sfence_vma, o_is_csr_imm, o_has_fp_flags, o_needs_lq, o_needs_sq} =
      selected_class;
endmodule : instr_operand_classifier
