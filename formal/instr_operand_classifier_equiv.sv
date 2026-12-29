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

// Checks instr_operand_classifier, which classifies operands directly from
// the instruction fields, against a reference that decodes the operation enum
// with instr_decoder and classifies it by operation lists. Covers every
// instruction bit pattern and every combination of injected NOP, illegal
// flag, and fetch fault. Both elaborate with VECTOR, 0 in task bmc (the
// default build) and 1 in task vector_bmc, which adds the vector
// floating-point forms and classes.
//
// Also checks the decoder on every scalar floating-point instruction of format
// H (Zfh, and Zfa with Zfh) against a list of the encodings: which are legal,
// and that each selects the operation of its single-precision counterpart.
module instr_operand_classifier_equiv #(
    parameter bit VECTOR = 1'b0
) (
    input riscv_pkg::instr_t i_instr,
    input logic i_inject_nop,
    input logic i_pd_illegal,
    input logic i_fetch_fault,
    input logic i_cbo_inval_flush
);
  riscv_pkg::instr_t instruction;
  riscv_pkg::instr_op_e instruction_operation;
  logic decoder_illegal, is_illegal_instruction, is_fetch_fault;
  logic spec_mop, spec_lr;
  // Fixed bits from the Zimop MOP.R and MOP.RR encoding diagrams.
  assign spec_mop = ((instruction & 32'hb3c0_707f) == 32'h81c0_4073) ||
                   ((instruction & 32'hb200_707f) == 32'h8200_4073);
  // RVY: LR.Y is OPC_RVY_A with funct3 011 and the same funct5 and rs2, and
  // Zabhlrsc adds LR.B and LR.H (OPC_AMO funct3 000 and 001).
  assign spec_lr = ((instruction.opcode == riscv_pkg::OPC_AMO) ||
                    (riscv_pkg::RVY && (instruction.opcode == riscv_pkg::OPC_RVY_A))) &&
                   ((instruction.funct3 == 3'b011) ||
                    ((instruction.opcode == riscv_pkg::OPC_AMO) &&
                     ((instruction.funct3 == 3'b010) ||
                      (riscv_pkg::RVY && (instruction.funct3[2:1] == 2'b00))))) &&
                   (instruction.funct7[6:2] == 5'b00010) &&
                   (instruction.source_reg_2 == 5'b0) &&
      // RVY: a memory access with base x0 is reserved.
      !(riscv_pkg::RVY && (instruction.source_reg_1 == 5'b0));
  // Format field 10 (H) of the FP opcodes, from the instruction listings. The
  // forms with a rounding mode accept modes 0 to 4 and 7 (dynamic).
  logic fp_opcode, fma_opcode, rm_ok, spec_half, spec_half_transfer;
  assign fma_opcode = (instruction.opcode == riscv_pkg::OPC_FMADD) ||
      (instruction.opcode == riscv_pkg::OPC_FMSUB) ||
      (instruction.opcode == riscv_pkg::OPC_FNMSUB) ||
      (instruction.opcode == riscv_pkg::OPC_FNMADD);
  assign fp_opcode = fma_opcode || (instruction.opcode == riscv_pkg::OPC_OP_FP);
  assign rm_ok = (instruction.funct3 != 3'd5) && (instruction.funct3 != 3'd6);
  always_comb begin
    spec_half = 1'b0;
    spec_half_transfer = 1'b0;
    if (fma_opcode) spec_half = rm_ok;
    else
      case (instruction.funct7[6:2])
        // fadd.h, fsub.h, fmul.h, fdiv.h
        5'h00, 5'h01, 5'h02, 5'h03: spec_half = rm_ok;
        // fsgnj.h, fsgnjn.h, fsgnjx.h
        5'h04: spec_half = instruction.funct3 <= 3'd2;
        // fmin.h, fmax.h, fminm.h, fmaxm.h
        5'h05: spec_half = instruction.funct3 <= 3'd3;
        // fround.h, froundnx.h; fcvt.h.s, fcvt.h.d
        5'h08: begin
          spec_half = rm_ok && (instruction.source_reg_2[4:1] == 4'd2);
          spec_half_transfer = rm_ok && (instruction.source_reg_2[4:1] == 4'd0);
        end
        // fsqrt.h
        5'h0B: spec_half = rm_ok && (instruction.source_reg_2 == 5'd0);
        // fle.h, flt.h, feq.h, fleq.h, fltq.h
        5'h14: spec_half = (instruction.funct3 <= 3'd5) && (instruction.funct3 != 3'd3);
        // fcvt.{w,wu,l,lu}.h, fcvt.h.{w,wu,l,lu}
        5'h18, 5'h1A: spec_half = rm_ok && (instruction.source_reg_2 <= 5'd3);
        // fclass.h; fmv.x.h
        5'h1C: begin
          spec_half = (instruction.funct3 == 3'd1) && (instruction.source_reg_2 == 5'd0);
          spec_half_transfer = (instruction.funct3 == 3'd0) && (instruction.source_reg_2 == 5'd0);
        end
        // fli.h; fmv.h.x
        5'h1E: begin
          spec_half = (instruction.funct3 == 3'd0) && (instruction.source_reg_2 == 5'd1);
          spec_half_transfer = (instruction.funct3 == 3'd0) && (instruction.source_reg_2 == 5'd0);
        end
        default: ;
      endcase
    if (!fp_opcode || (instruction.funct7[1:0] != 2'b10)) begin
      spec_half = 1'b0;
      spec_half_transfer = 1'b0;
    end
  end
  // fcvt.bf16.s, where the build has it.
  logic spec_bf16;
  assign spec_bf16 = riscv_pkg::Zfbfmin && (instruction.opcode == riscv_pkg::OPC_OP_FP) &&
      (instruction.funct7 == 7'b0100010) && (instruction.source_reg_2 == 5'd8) && rm_ok;

  // The same instruction with format S.
  logic [31:0] single_bits, instruction_bits;
  riscv_pkg::instr_op_e single_operation;
  logic single_illegal;
  assign instruction_bits = instruction;
  assign single_bits = instruction_bits & ~(32'd1 << 26);
  instr_decoder #(
      .VECTOR(VECTOR)
  ) single_decoder (
      .i_instr(riscv_pkg::instr_t'(single_bits)),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op(single_operation),
      .o_illegal(single_illegal)
  );
  // Dispatch hands the I-immediate, bits 31:20, to the FP unit.
  logic [11:0] i_immediate;
  assign i_immediate = instruction_bits[31:20];

  assign instruction = i_inject_nop ? riscv_pkg::NOP : i_instr;
  assign is_illegal_instruction = decoder_illegal || i_pd_illegal;
  assign is_fetch_fault = i_fetch_fault;
  instr_decoder #(
      .VECTOR(VECTOR)
  ) decoder (
      .i_instr(instruction),
      .i_cbo_inval_flush(i_cbo_inval_flush),
      .o_instr_op(instruction_operation),
      .o_illegal(decoder_illegal)
  );
  riscv_pkg::instr_op_e op_for_pre_decode;
  assign op_for_pre_decode = is_fetch_fault ? riscv_pkg::FETCH_FAULT :
      is_illegal_instruction ? riscv_pkg::ILLEGAL : instruction_operation;

  logic has_int_dest_pre;
  logic has_fp_dest_pre;
  logic uses_int_rs1_pre;
  logic uses_int_rs2_pre;
  logic uses_fp_rs1_pre;
  logic uses_fp_rs2_pre;
  logic uses_fp_rs3_pre;
  logic [2:0] rs_type_pre;
  logic is_int_store_pre;
  logic is_branch_or_jump_pre;
  logic is_fence_pre;
  logic is_fence_i_pre;
  logic is_sfence_vma_pre;
  logic is_csr_imm_pre;
  logic has_fp_flags_pre;
  logic needs_lq_pre;
  logic needs_sq_pre;

  always_comb begin
    case (op_for_pre_decode)
      riscv_pkg::ADD, riscv_pkg::SUB, riscv_pkg::AND,
      riscv_pkg::OR, riscv_pkg::XOR, riscv_pkg::SLL,
      riscv_pkg::SRL, riscv_pkg::SRA,
      riscv_pkg::SLT, riscv_pkg::SLTU,
      riscv_pkg::ADDI, riscv_pkg::ANDI, riscv_pkg::ORI,
      riscv_pkg::XORI, riscv_pkg::SLTI,
      riscv_pkg::SLTIU, riscv_pkg::SLLI,
      riscv_pkg::SRLI, riscv_pkg::SRAI,
      riscv_pkg::LUI, riscv_pkg::AUIPC, riscv_pkg::JALR,
      riscv_pkg::BEQ, riscv_pkg::BNE, riscv_pkg::BLT,
      riscv_pkg::BGE, riscv_pkg::BLTU, riscv_pkg::BGEU,
      riscv_pkg::SH1ADD, riscv_pkg::SH2ADD,
      riscv_pkg::SH3ADD,
      riscv_pkg::BSET, riscv_pkg::BCLR,
      riscv_pkg::BINV, riscv_pkg::BEXT,
      riscv_pkg::BSETI, riscv_pkg::BCLRI,
      riscv_pkg::BINVI, riscv_pkg::BEXTI,
      riscv_pkg::ANDN, riscv_pkg::ORN,
      riscv_pkg::XNOR, riscv_pkg::CLZ,
      riscv_pkg::CTZ, riscv_pkg::CPOP,
      riscv_pkg::MAX, riscv_pkg::MAXU,
      riscv_pkg::MIN, riscv_pkg::MINU,
      riscv_pkg::SEXT_B, riscv_pkg::SEXT_H,
      riscv_pkg::ROL, riscv_pkg::ROR, riscv_pkg::RORI,
      riscv_pkg::ORC_B, riscv_pkg::REV8,
      riscv_pkg::CZERO_EQZ, riscv_pkg::CZERO_NEZ,
      riscv_pkg::PACK, riscv_pkg::PACKH,
      riscv_pkg::BREV8, riscv_pkg::XPERM4, riscv_pkg::XPERM8,
      riscv_pkg::ADDIW, riscv_pkg::SLLIW, riscv_pkg::SRLIW, riscv_pkg::SRAIW,
      riscv_pkg::SLLI_UW, riscv_pkg::RORIW,
      riscv_pkg::CLZW, riscv_pkg::CTZW, riscv_pkg::CPOPW,
      riscv_pkg::ADDW, riscv_pkg::SUBW,
      riscv_pkg::SLLW, riscv_pkg::SRLW, riscv_pkg::SRAW,
      riscv_pkg::ADD_UW, riscv_pkg::SH1ADD_UW,
      riscv_pkg::SH2ADD_UW, riscv_pkg::SH3ADD_UW,
      riscv_pkg::ROLW, riscv_pkg::RORW, riscv_pkg::PACKW,
      riscv_pkg::CSR_REG, riscv_pkg::CSR_IMM,
      riscv_pkg::ECALL, riscv_pkg::EBREAK, riscv_pkg::ILLEGAL,
`ifdef FROST_RVY
      riscv_pkg::YMV, riscv_pkg::YADD, riscv_pkg::YADDRW,
      riscv_pkg::YSH1ADD, riscv_pkg::YSH2ADD, riscv_pkg::YSH3ADD, riscv_pkg::YSH4ADD,
      riscv_pkg::YSH1ADD_UW, riscv_pkg::YSH2ADD_UW, riscv_pkg::YSH3ADD_UW,
      riscv_pkg::YSH4ADD_UW,
`endif
      riscv_pkg::PAUSE, riscv_pkg::MOP:
      rs_type_pre = riscv_pkg::RS_INT;

      riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR,
      riscv_pkg::MUL, riscv_pkg::MULH,
      riscv_pkg::MULHSU, riscv_pkg::MULHU,
      riscv_pkg::DIV, riscv_pkg::DIVU,
      riscv_pkg::REM, riscv_pkg::REMU,
      riscv_pkg::MULW, riscv_pkg::DIVW, riscv_pkg::DIVUW,
      riscv_pkg::REMW, riscv_pkg::REMUW,
`ifdef FROST_RVY
      riscv_pkg::YBASER, riscv_pkg::YPERMR, riscv_pkg::YTOPR, riscv_pkg::YLENR,
      riscv_pkg::YTAGR, riscv_pkg::YTYPER, riscv_pkg::YHIR,
      riscv_pkg::YEQ, riscv_pkg::YSS, riscv_pkg::YAMASK, riscv_pkg::YPERMC,
      riscv_pkg::YHIW, riscv_pkg::YBNDSW, riscv_pkg::YBNDSRW,
      riscv_pkg::YBLD, riscv_pkg::YSEALE, riscv_pkg::YUNSEALS,
`endif
      riscv_pkg::VSETVLI, riscv_pkg::VSETIVLI, riscv_pkg::VSETVL:
      rs_type_pre = riscv_pkg::RS_MUL;
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODER, riscv_pkg::YMODEW: rs_type_pre = riscv_pkg::RS_MUL;
`endif

      riscv_pkg::LOAD, riscv_pkg::STORE,
      riscv_pkg::LOAD_FP, riscv_pkg::STORE_FP,
      riscv_pkg::LR, riscv_pkg::SC,
      riscv_pkg::AMOSWAP, riscv_pkg::AMOADD,
      riscv_pkg::AMOXOR, riscv_pkg::AMOAND,
      riscv_pkg::AMOOR,
      riscv_pkg::AMOMIN, riscv_pkg::AMOMAX,
      riscv_pkg::AMOMINU, riscv_pkg::AMOMAXU,
      riscv_pkg::FENCE, riscv_pkg::FENCE_I, riscv_pkg::SFENCE_VMA,
      riscv_pkg::CBO_ZERO, riscv_pkg::CBO_CLEAN, riscv_pkg::CBO_FLUSH, riscv_pkg::CBO_INVAL:
      rs_type_pre = riscv_pkg::RS_MEM;

      riscv_pkg::FADD_S, riscv_pkg::FSUB_S,
      riscv_pkg::FADD_D, riscv_pkg::FSUB_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S,
      riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S,
      riscv_pkg::FLE_S, riscv_pkg::FEQ_D,
      riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S, riscv_pkg::FCVT_S_W, riscv_pkg::FCVT_S_WU,
      riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D, riscv_pkg::FCVT_D_W, riscv_pkg::FCVT_D_WU,
      riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S, riscv_pkg::FCVT_S_L, riscv_pkg::FCVT_S_LU,
      riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D, riscv_pkg::FCVT_D_L, riscv_pkg::FCVT_D_LU,
      riscv_pkg::FCVT_S_D, riscv_pkg::FCVT_D_S,
      riscv_pkg::FCVT_S_H, riscv_pkg::FCVT_H_S, riscv_pkg::FCVT_D_H, riscv_pkg::FCVT_H_D,
      riscv_pkg::FCVT_S_BF16, riscv_pkg::FCVT_BF16_S,
      riscv_pkg::FMV_X_W, riscv_pkg::FMV_W_X, riscv_pkg::FMV_X_D, riscv_pkg::FMV_D_X,
      riscv_pkg::FMV_X_H, riscv_pkg::FMV_H_X,
      riscv_pkg::FLI_S, riscv_pkg::FLI_D, riscv_pkg::FLI_H, riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S,
      riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D, riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S,
      riscv_pkg::FROUND_D, riscv_pkg::FROUNDNX_D, riscv_pkg::FCVTMOD_W_D,
      riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_S, riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D,
      riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FMUL_S, riscv_pkg::FMUL_D,
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S,
      riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S,
      riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
      riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D,
      riscv_pkg::FDIV_S, riscv_pkg::FSQRT_S, riscv_pkg::FDIV_D, riscv_pkg::FSQRT_D,
      riscv_pkg::VARITH_F:
      rs_type_pre = riscv_pkg::RS_FP;

      riscv_pkg::JAL, riscv_pkg::WFI, riscv_pkg::MRET, riscv_pkg::SRET, riscv_pkg::DRET,
      riscv_pkg::VTOX, riscv_pkg::VTOF, riscv_pkg::VARITH_C, riscv_pkg::VARITH_M,
      riscv_pkg::VLOAD, riscv_pkg::VSTORE:
      rs_type_pre = riscv_pkg::RS_NONE;

      default: rs_type_pre = riscv_pkg::RS_INT;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::STORE, riscv_pkg::CBO_ZERO,
      riscv_pkg::CBO_CLEAN, riscv_pkg::CBO_FLUSH, riscv_pkg::CBO_INVAL:
      is_int_store_pre = 1'b1;
      default: is_int_store_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::LOAD, riscv_pkg::LOAD_FP,
      riscv_pkg::LR,
      riscv_pkg::AMOSWAP, riscv_pkg::AMOADD, riscv_pkg::AMOXOR,
      riscv_pkg::AMOAND, riscv_pkg::AMOOR, riscv_pkg::AMOMIN,
      riscv_pkg::AMOMAX, riscv_pkg::AMOMINU, riscv_pkg::AMOMAXU:
      needs_lq_pre = 1'b1;
      default: needs_lq_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::STORE, riscv_pkg::STORE_FP, riscv_pkg::SC, riscv_pkg::CBO_ZERO,
      riscv_pkg::CBO_CLEAN, riscv_pkg::CBO_FLUSH, riscv_pkg::CBO_INVAL:
      needs_sq_pre = 1'b1;
      default: needs_sq_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::BEQ, riscv_pkg::BNE, riscv_pkg::BLT, riscv_pkg::BGE,
      riscv_pkg::BLTU, riscv_pkg::BGEU, riscv_pkg::JAL, riscv_pkg::JALR:
      is_branch_or_jump_pre = 1'b1;
      default: is_branch_or_jump_pre = 1'b0;
    endcase

    is_fence_pre = op_for_pre_decode == riscv_pkg::FENCE;
    // SFENCE.VMA uses the FENCE.I path: FENCE.I's back-end serialization and
    // cache sync are a superset of what it needs. is_sfence_vma_pre marks it
    // for the TVM/U-mode privilege check and the TLB invalidate.
    is_fence_i_pre = (op_for_pre_decode == riscv_pkg::FENCE_I) ||
                     (op_for_pre_decode == riscv_pkg::SFENCE_VMA);
    is_sfence_vma_pre = op_for_pre_decode == riscv_pkg::SFENCE_VMA;
    is_csr_imm_pre = op_for_pre_decode == riscv_pkg::CSR_IMM;

    case (op_for_pre_decode)
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FMUL_S, riscv_pkg::FDIV_S,
      riscv_pkg::FSQRT_S, riscv_pkg::FADD_D, riscv_pkg::FSUB_D,
      riscv_pkg::FMUL_D, riscv_pkg::FDIV_D, riscv_pkg::FSQRT_D,
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S,
      riscv_pkg::FNMSUB_S, riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
      riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S,
      riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S, riscv_pkg::FCVT_S_W,
      riscv_pkg::FCVT_S_WU, riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D,
      riscv_pkg::FCVT_D_W, riscv_pkg::FCVT_D_WU,
      riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S, riscv_pkg::FCVT_S_L,
      riscv_pkg::FCVT_S_LU, riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D,
      riscv_pkg::FCVT_D_L, riscv_pkg::FCVT_D_LU,
      riscv_pkg::FCVT_S_D, riscv_pkg::FCVT_D_S,
      riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FMV_X_W, riscv_pkg::FMV_W_X,
      riscv_pkg::FMV_X_D, riscv_pkg::FMV_D_X,
      riscv_pkg::FCVT_S_H, riscv_pkg::FCVT_H_S, riscv_pkg::FCVT_D_H, riscv_pkg::FCVT_H_D,
      riscv_pkg::FCVT_S_BF16, riscv_pkg::FCVT_BF16_S,
      riscv_pkg::FMV_X_H, riscv_pkg::FMV_H_X,
      riscv_pkg::FLI_S, riscv_pkg::FLI_D, riscv_pkg::FLI_H, riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S,
      riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D, riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S,
      riscv_pkg::FROUND_D, riscv_pkg::FROUNDNX_D, riscv_pkg::FCVTMOD_W_D,
      riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_S, riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D:
      has_fp_flags_pre = 1'b1;
      default: has_fp_flags_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::LOAD_FP,
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S,
      riscv_pkg::FMUL_S, riscv_pkg::FDIV_S, riscv_pkg::FSQRT_S,
      riscv_pkg::FADD_D, riscv_pkg::FSUB_D,
      riscv_pkg::FMUL_D, riscv_pkg::FDIV_D, riscv_pkg::FSQRT_D,
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S,
      riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D, riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FCVT_S_W, riscv_pkg::FCVT_S_WU, riscv_pkg::FCVT_D_W, riscv_pkg::FCVT_D_WU,
      riscv_pkg::FCVT_S_L, riscv_pkg::FCVT_S_LU, riscv_pkg::FCVT_D_L, riscv_pkg::FCVT_D_LU,
      riscv_pkg::FCVT_S_D, riscv_pkg::FCVT_D_S,
      riscv_pkg::FCVT_S_H, riscv_pkg::FCVT_H_S, riscv_pkg::FCVT_D_H, riscv_pkg::FCVT_H_D,
      riscv_pkg::FCVT_S_BF16, riscv_pkg::FCVT_BF16_S,
      riscv_pkg::FMV_W_X, riscv_pkg::FMV_D_X, riscv_pkg::FMV_H_X,
      riscv_pkg::FLI_S, riscv_pkg::FLI_D, riscv_pkg::FLI_H, riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S,
      riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D, riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S,
      riscv_pkg::FROUND_D, riscv_pkg::FROUNDNX_D:
      has_fp_dest_pre = 1'b1;
      default: has_fp_dest_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::ADD, riscv_pkg::SUB, riscv_pkg::AND,
      riscv_pkg::OR, riscv_pkg::XOR, riscv_pkg::SLL,
      riscv_pkg::SRL, riscv_pkg::SRA,
      riscv_pkg::SLT, riscv_pkg::SLTU,
      riscv_pkg::ADDI, riscv_pkg::ANDI, riscv_pkg::ORI,
      riscv_pkg::XORI, riscv_pkg::SLTI,
      riscv_pkg::SLTIU, riscv_pkg::SLLI,
      riscv_pkg::SRLI, riscv_pkg::SRAI,
      riscv_pkg::LUI, riscv_pkg::AUIPC,
      riscv_pkg::JAL, riscv_pkg::JALR,
      riscv_pkg::SH1ADD, riscv_pkg::SH2ADD, riscv_pkg::SH3ADD,
      riscv_pkg::BSET, riscv_pkg::BCLR, riscv_pkg::BINV, riscv_pkg::BEXT,
      riscv_pkg::BSETI, riscv_pkg::BCLRI, riscv_pkg::BINVI, riscv_pkg::BEXTI,
      riscv_pkg::ANDN, riscv_pkg::ORN, riscv_pkg::XNOR,
      riscv_pkg::CLZ, riscv_pkg::CTZ, riscv_pkg::CPOP,
      riscv_pkg::MAX, riscv_pkg::MAXU, riscv_pkg::MIN, riscv_pkg::MINU,
      riscv_pkg::SEXT_B, riscv_pkg::SEXT_H,
      riscv_pkg::ROL, riscv_pkg::ROR, riscv_pkg::RORI,
      riscv_pkg::ORC_B, riscv_pkg::REV8,
      riscv_pkg::CZERO_EQZ, riscv_pkg::CZERO_NEZ,
      riscv_pkg::PACK, riscv_pkg::PACKH,
      riscv_pkg::BREV8, riscv_pkg::XPERM4, riscv_pkg::XPERM8,
      riscv_pkg::ADDIW, riscv_pkg::SLLIW, riscv_pkg::SRLIW, riscv_pkg::SRAIW,
      riscv_pkg::SLLI_UW, riscv_pkg::RORIW,
      riscv_pkg::CLZW, riscv_pkg::CTZW, riscv_pkg::CPOPW,
      riscv_pkg::ADDW, riscv_pkg::SUBW,
      riscv_pkg::SLLW, riscv_pkg::SRLW, riscv_pkg::SRAW,
      riscv_pkg::ADD_UW, riscv_pkg::SH1ADD_UW,
      riscv_pkg::SH2ADD_UW, riscv_pkg::SH3ADD_UW,
      riscv_pkg::ROLW, riscv_pkg::RORW, riscv_pkg::PACKW,
      riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR,
      riscv_pkg::MUL, riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU,
      riscv_pkg::DIV, riscv_pkg::DIVU, riscv_pkg::REM, riscv_pkg::REMU,
      riscv_pkg::MULW, riscv_pkg::DIVW, riscv_pkg::DIVUW,
      riscv_pkg::REMW, riscv_pkg::REMUW,
      riscv_pkg::LOAD,
      riscv_pkg::LR, riscv_pkg::SC,
      riscv_pkg::AMOSWAP, riscv_pkg::AMOADD,
      riscv_pkg::AMOXOR, riscv_pkg::AMOAND, riscv_pkg::AMOOR,
      riscv_pkg::AMOMIN, riscv_pkg::AMOMAX,
      riscv_pkg::AMOMINU, riscv_pkg::AMOMAXU,
      riscv_pkg::CSR_REG, riscv_pkg::CSR_IMM,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S,
      riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S,
      riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D,
      riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S,
      riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D,
      riscv_pkg::MOP,
      riscv_pkg::FMV_X_W, riscv_pkg::FMV_X_D, riscv_pkg::FMV_X_H,
      riscv_pkg::FCVTMOD_W_D, riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_S,
      riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D,
`ifdef FROST_RVY
      riscv_pkg::YMV, riscv_pkg::YADD, riscv_pkg::YADDRW,
      riscv_pkg::YSH1ADD, riscv_pkg::YSH2ADD, riscv_pkg::YSH3ADD, riscv_pkg::YSH4ADD,
      riscv_pkg::YSH1ADD_UW, riscv_pkg::YSH2ADD_UW, riscv_pkg::YSH3ADD_UW,
      riscv_pkg::YSH4ADD_UW,
      riscv_pkg::YBASER, riscv_pkg::YPERMR, riscv_pkg::YTOPR, riscv_pkg::YLENR,
      riscv_pkg::YTAGR, riscv_pkg::YTYPER, riscv_pkg::YHIR,
      riscv_pkg::YEQ, riscv_pkg::YSS, riscv_pkg::YAMASK, riscv_pkg::YPERMC,
      riscv_pkg::YHIW, riscv_pkg::YBNDSW, riscv_pkg::YBNDSRW,
      riscv_pkg::YBLD, riscv_pkg::YSEALE, riscv_pkg::YUNSEALS,
`endif
      riscv_pkg::VSETVLI, riscv_pkg::VSETIVLI, riscv_pkg::VSETVL, riscv_pkg::VTOX:
      has_int_dest_pre = 1'b1;
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODER, riscv_pkg::YMODEW: has_int_dest_pre = 1'b1;
`endif
      default: has_int_dest_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S,
      riscv_pkg::FMUL_S, riscv_pkg::FDIV_S, riscv_pkg::FSQRT_S,
      riscv_pkg::FADD_D, riscv_pkg::FSUB_D,
      riscv_pkg::FMUL_D, riscv_pkg::FDIV_D, riscv_pkg::FSQRT_D,
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S,
      riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D, riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S,
      riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::FCLASS_S, riscv_pkg::FCLASS_D,
      riscv_pkg::FCVT_W_S, riscv_pkg::FCVT_WU_S,
      riscv_pkg::FCVT_W_D, riscv_pkg::FCVT_WU_D,
      riscv_pkg::FCVT_L_S, riscv_pkg::FCVT_LU_S,
      riscv_pkg::FCVT_L_D, riscv_pkg::FCVT_LU_D,
      riscv_pkg::FMV_X_W, riscv_pkg::FMV_X_D, riscv_pkg::FMV_X_H,
      riscv_pkg::FCVT_S_D, riscv_pkg::FCVT_D_S,
      riscv_pkg::FCVT_S_H, riscv_pkg::FCVT_H_S, riscv_pkg::FCVT_D_H, riscv_pkg::FCVT_H_D,
      riscv_pkg::FCVT_S_BF16, riscv_pkg::FCVT_BF16_S,
      riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S, riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D,
      riscv_pkg::FROUND_S, riscv_pkg::FROUNDNX_S, riscv_pkg::FROUND_D, riscv_pkg::FROUNDNX_D,
      riscv_pkg::FCVTMOD_W_D, riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_S,
      riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D, riscv_pkg::VARITH_F:
      uses_fp_rs1_pre = 1'b1;
      default: uses_fp_rs1_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::FADD_S, riscv_pkg::FSUB_S, riscv_pkg::FMUL_S, riscv_pkg::FDIV_S,
      riscv_pkg::FADD_D, riscv_pkg::FSUB_D, riscv_pkg::FMUL_D, riscv_pkg::FDIV_D,
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S, riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S,
      riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D, riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D,
      riscv_pkg::FMIN_S, riscv_pkg::FMAX_S, riscv_pkg::FMIN_D, riscv_pkg::FMAX_D,
      riscv_pkg::FSGNJ_S, riscv_pkg::FSGNJN_S, riscv_pkg::FSGNJX_S,
      riscv_pkg::FSGNJ_D, riscv_pkg::FSGNJN_D, riscv_pkg::FSGNJX_D,
      riscv_pkg::FEQ_S, riscv_pkg::FLT_S, riscv_pkg::FLE_S,
      riscv_pkg::FEQ_D, riscv_pkg::FLT_D, riscv_pkg::FLE_D,
      riscv_pkg::STORE_FP,
      riscv_pkg::FMINM_S, riscv_pkg::FMAXM_S, riscv_pkg::FMINM_D, riscv_pkg::FMAXM_D,
      riscv_pkg::FLEQ_S, riscv_pkg::FLTQ_S, riscv_pkg::FLEQ_D, riscv_pkg::FLTQ_D:
      uses_fp_rs2_pre = 1'b1;
      default: uses_fp_rs2_pre = 1'b0;
    endcase

    case (op_for_pre_decode)
      riscv_pkg::FMADD_S, riscv_pkg::FMSUB_S,
      riscv_pkg::FNMADD_S, riscv_pkg::FNMSUB_S,
      riscv_pkg::FMADD_D, riscv_pkg::FMSUB_D,
      riscv_pkg::FNMADD_D, riscv_pkg::FNMSUB_D:
      uses_fp_rs3_pre = 1'b1;
      default: uses_fp_rs3_pre = 1'b0;
    endcase

    uses_int_rs1_pre = !uses_fp_rs1_pre && (
      op_for_pre_decode != riscv_pkg::LUI &&
      op_for_pre_decode != riscv_pkg::AUIPC &&
      op_for_pre_decode != riscv_pkg::JAL &&
      op_for_pre_decode != riscv_pkg::ECALL &&
      op_for_pre_decode != riscv_pkg::EBREAK &&
      op_for_pre_decode != riscv_pkg::FENCE &&
      op_for_pre_decode != riscv_pkg::FENCE_I &&
      op_for_pre_decode != riscv_pkg::WFI &&
      op_for_pre_decode != riscv_pkg::MRET &&
      op_for_pre_decode != riscv_pkg::SRET &&
      op_for_pre_decode != riscv_pkg::DRET &&
      op_for_pre_decode != riscv_pkg::PAUSE &&
      op_for_pre_decode != riscv_pkg::MOP &&
      op_for_pre_decode != riscv_pkg::CSR_IMM &&
      op_for_pre_decode != riscv_pkg::FLI_S &&
      op_for_pre_decode != riscv_pkg::FLI_D &&
      op_for_pre_decode != riscv_pkg::FLI_H &&
      op_for_pre_decode != riscv_pkg::ILLEGAL &&
      op_for_pre_decode != riscv_pkg::FETCH_FAULT &&
`ifdef FROST_RVY
      op_for_pre_decode != riscv_pkg::YSEALE &&
`endif
      op_for_pre_decode != riscv_pkg::VSETIVLI &&
      op_for_pre_decode != riscv_pkg::VARITH &&
      op_for_pre_decode != riscv_pkg::VTOX &&
      op_for_pre_decode != riscv_pkg::VTOF && op_for_pre_decode != riscv_pkg::VARITH_F &&
      op_for_pre_decode != riscv_pkg::VARITH_C &&
      op_for_pre_decode != riscv_pkg::VARITH_M &&
      op_for_pre_decode != riscv_pkg::VLOAD &&
      op_for_pre_decode != riscv_pkg::VSTORE);

    case (op_for_pre_decode)
      riscv_pkg::BEQ, riscv_pkg::BNE, riscv_pkg::BLT,
      riscv_pkg::BGE, riscv_pkg::BLTU, riscv_pkg::BGEU,
      riscv_pkg::ADD, riscv_pkg::SUB, riscv_pkg::AND,
      riscv_pkg::OR, riscv_pkg::XOR, riscv_pkg::SLL,
      riscv_pkg::SRL, riscv_pkg::SRA,
      riscv_pkg::SLT, riscv_pkg::SLTU,
      riscv_pkg::CLMUL, riscv_pkg::CLMULH, riscv_pkg::CLMULR,
      riscv_pkg::MUL, riscv_pkg::MULH, riscv_pkg::MULHSU, riscv_pkg::MULHU,
      riscv_pkg::DIV, riscv_pkg::DIVU, riscv_pkg::REM, riscv_pkg::REMU,
      riscv_pkg::MULW, riscv_pkg::DIVW, riscv_pkg::DIVUW,
      riscv_pkg::REMW, riscv_pkg::REMUW,
      riscv_pkg::SH1ADD, riscv_pkg::SH2ADD, riscv_pkg::SH3ADD,
      riscv_pkg::BSET, riscv_pkg::BCLR, riscv_pkg::BINV, riscv_pkg::BEXT,
      riscv_pkg::ANDN, riscv_pkg::ORN, riscv_pkg::XNOR,
      riscv_pkg::MAX, riscv_pkg::MAXU, riscv_pkg::MIN, riscv_pkg::MINU,
      riscv_pkg::ROL, riscv_pkg::ROR,
      riscv_pkg::CZERO_EQZ, riscv_pkg::CZERO_NEZ,
      riscv_pkg::PACK, riscv_pkg::PACKH,
      riscv_pkg::XPERM4, riscv_pkg::XPERM8,
      riscv_pkg::SFENCE_VMA,
      riscv_pkg::ADDW, riscv_pkg::SUBW,
      riscv_pkg::SLLW, riscv_pkg::SRLW, riscv_pkg::SRAW,
      riscv_pkg::ADD_UW, riscv_pkg::SH1ADD_UW,
      riscv_pkg::SH2ADD_UW, riscv_pkg::SH3ADD_UW,
      riscv_pkg::ROLW, riscv_pkg::RORW, riscv_pkg::PACKW,
      riscv_pkg::STORE,
      riscv_pkg::SC,
      riscv_pkg::AMOSWAP, riscv_pkg::AMOADD,
      riscv_pkg::AMOXOR, riscv_pkg::AMOAND, riscv_pkg::AMOOR,
      riscv_pkg::AMOMIN, riscv_pkg::AMOMAX,
      riscv_pkg::AMOMINU, riscv_pkg::AMOMAXU,
`ifdef FROST_RVY
      riscv_pkg::YADDRW,
      riscv_pkg::YSH1ADD, riscv_pkg::YSH2ADD, riscv_pkg::YSH3ADD, riscv_pkg::YSH4ADD,
      riscv_pkg::YSH1ADD_UW, riscv_pkg::YSH2ADD_UW, riscv_pkg::YSH3ADD_UW,
      riscv_pkg::YSH4ADD_UW,
      riscv_pkg::YEQ, riscv_pkg::YSS, riscv_pkg::YPERMC, riscv_pkg::YHIW,
      riscv_pkg::YBNDSRW, riscv_pkg::YBLD, riscv_pkg::YSEALE,
      riscv_pkg::YUNSEALS,
`endif
      riscv_pkg::VSETVL:
      uses_int_rs2_pre = !uses_fp_rs2_pre;
      // The immediate forms, YADDI and YBNDSWI, share these operations.
`ifdef FROST_RVY
      riscv_pkg::YADD, riscv_pkg::YBNDSW:
      uses_int_rs2_pre = !uses_fp_rs2_pre && (instruction.funct3 == 3'b000);
`endif
`ifdef FROST_RVY_HYBRID
      riscv_pkg::YMODEW: uses_int_rs2_pre = !uses_fp_rs2_pre;
`endif
      default: uses_int_rs2_pre = 1'b0;
    endcase
  end

  logic has_int_dest_direct;
  logic has_fp_dest_direct;
  logic uses_int_rs1_direct;
  logic uses_int_rs2_direct;
  logic uses_fp_rs1_direct;
  logic uses_fp_rs2_direct;
  logic uses_fp_rs3_direct;
  logic [2:0] rs_type_direct;
  logic is_int_store_direct;
  logic is_branch_or_jump_direct;
  logic is_fence_direct;
  logic is_fence_i_direct;
  logic is_sfence_vma_direct;
  logic is_csr_imm_direct;
  logic has_fp_flags_direct;
  logic needs_lq_direct;
  logic needs_sq_direct;
  instr_operand_classifier #(
      .VECTOR(VECTOR)
  ) dut (
      .i_instr,
      .i_inject_nop,
      .i_illegal(is_illegal_instruction),
      .i_fetch_fault,
      .o_has_int_dest(has_int_dest_direct),
      .o_has_fp_dest(has_fp_dest_direct),
      .o_uses_int_rs1(uses_int_rs1_direct),
      .o_uses_int_rs2(uses_int_rs2_direct),
      .o_uses_fp_rs1(uses_fp_rs1_direct),
      .o_uses_fp_rs2(uses_fp_rs2_direct),
      .o_uses_fp_rs3(uses_fp_rs3_direct),
      .o_rs_type(rs_type_direct),
      .o_is_int_store(is_int_store_direct),
      .o_is_branch_or_jump(is_branch_or_jump_direct),
      .o_is_fence(is_fence_direct),
      .o_is_fence_i(is_fence_i_direct),
      .o_is_sfence_vma(is_sfence_vma_direct),
      .o_is_csr_imm(is_csr_imm_direct),
      .o_has_fp_flags(has_fp_flags_direct),
      .o_needs_lq(needs_lq_direct),
      .o_needs_sq(needs_sq_direct)
  );
  always_comb begin
    p_mop_encoding : assert ((instruction_operation == riscv_pkg::MOP) == spec_mop);
    if (spec_mop) begin
      p_mop_legal : assert (!decoder_illegal);
    end
    p_lr_encoding :
    assert (((instruction_operation == riscv_pkg::LR) && !decoder_illegal) == spec_lr);
    if (fp_opcode && instruction.funct7[1]) begin
      p_half_legal : assert (decoder_illegal == !(spec_half || spec_half_transfer || spec_bf16));
    end
    if (spec_half) begin
      p_half_operation :
      assert (!single_illegal && instruction_operation ==
              ((instruction.opcode == riscv_pkg::OPC_OP_FP && instruction.funct7[6:2] == 5'h1E) ?
               riscv_pkg::FLI_H : single_operation));
    end
    // fp_shim computes a member that names single precision at half precision
    // exactly when this bit is set.
    if (fp_opcode) begin
      p_half_format_bit : assert (i_immediate[riscv_pkg::FpHalfFmtBit] == instruction.funct7[1]);
    end
    p_has_int_dest : assert (has_int_dest_direct == has_int_dest_pre);
    p_has_fp_dest :
    assert (has_fp_dest_direct == (has_fp_dest_pre || op_for_pre_decode == riscv_pkg::VTOF));
    p_uses_int_rs1 : assert (uses_int_rs1_direct == uses_int_rs1_pre);
    p_uses_int_rs2 : assert (uses_int_rs2_direct == uses_int_rs2_pre);
    p_uses_fp_rs1 : assert (uses_fp_rs1_direct == uses_fp_rs1_pre);
    p_uses_fp_rs2 : assert (uses_fp_rs2_direct == uses_fp_rs2_pre);
    p_uses_fp_rs3 : assert (uses_fp_rs3_direct == uses_fp_rs3_pre);
    p_rs_type : assert (rs_type_direct == rs_type_pre);
    p_is_int_store : assert (is_int_store_direct == is_int_store_pre);
    p_is_branch_or_jump : assert (is_branch_or_jump_direct == is_branch_or_jump_pre);
    p_is_fence : assert (is_fence_direct == is_fence_pre);
    p_is_fence_i : assert (is_fence_i_direct == is_fence_i_pre);
    p_is_sfence_vma : assert (is_sfence_vma_direct == is_sfence_vma_pre);
    p_is_csr_imm : assert (is_csr_imm_direct == is_csr_imm_pre);
    p_has_fp_flags :
    assert (has_fp_flags_direct ==
        (has_fp_flags_pre || op_for_pre_decode == riscv_pkg::VARITH_F ||
         op_for_pre_decode == riscv_pkg::VTOF ||
         ((op_for_pre_decode == riscv_pkg::VARITH || op_for_pre_decode == riscv_pkg::VARITH_M) &&
          instruction.funct3 == 1)));
    p_needs_lq : assert (needs_lq_direct == needs_lq_pre);
    p_needs_sq : assert (needs_sq_direct == needs_sq_pre);
    // Only FMA operations read FP source 3. Dispatch sends them to FP_RS
    // through slot 1, so slot 2 never needs that source.
    p_fp_rs3_only_fp_rs : assert (!uses_fp_rs3_direct || (rs_type_direct == riscv_pkg::RS_FP));
    // Svinval and SYSTEM funct3=000 encodings with no front-end fault.
    if (!i_inject_nop && !i_pd_illegal && !i_fetch_fault &&
        (i_instr.opcode == riscv_pkg::OPC_CSR) && (i_instr.funct3 == 3'b000)) begin
      if (i_instr.funct7 == 7'b0001001 || i_instr.funct7 == 7'b0001011) begin
        if (i_instr.dest_reg == 5'b0) begin
          p_sfence_sinval_vma_legal :
          assert (!decoder_illegal &&
                  (instruction_operation == riscv_pkg::SFENCE_VMA) &&
                  (rs_type_direct == riscv_pkg::RS_MEM) &&
                  is_fence_i_direct && is_sfence_vma_direct && !is_fence_direct &&
                  uses_int_rs1_direct && uses_int_rs2_direct && !has_int_dest_direct);
        end else begin
          p_sfence_sinval_vma_bad_rd :
          assert (decoder_illegal &&
                  (rs_type_direct == riscv_pkg::RS_INT) &&
                  !is_fence_i_direct && !is_sfence_vma_direct && !is_fence_direct);
        end
      end else if (i_instr.source_reg_1 != 5'b0 || i_instr.dest_reg != 5'b0) begin
        p_system_priv_reserved_reg_fields :
        assert (decoder_illegal &&
                (rs_type_direct == riscv_pkg::RS_INT) &&
                !is_fence_direct && !is_fence_i_direct && !is_sfence_vma_direct);
      end
      if (i_instr.funct7 == 7'b0001100) begin
        if ((i_instr.source_reg_2[4:1] == 4'b0) &&
            (i_instr.source_reg_1 == 5'b0) &&
            (i_instr.dest_reg == 5'b0)) begin
          p_svinval_fence_legal :
          assert (!decoder_illegal &&
                  (instruction_operation == riscv_pkg::FENCE) &&
                  (rs_type_direct == riscv_pkg::RS_MEM) &&
                  is_fence_direct && !is_fence_i_direct && !is_sfence_vma_direct &&
                  !uses_int_rs1_direct && !uses_int_rs2_direct && !has_int_dest_direct);
        end else begin
          p_svinval_fence_reserved :
          assert (decoder_illegal &&
                  (rs_type_direct == riscv_pkg::RS_INT) &&
                  !is_fence_direct && !is_fence_i_direct && !is_sfence_vma_direct);
        end
      end
    end
  end
endmodule : instr_operand_classifier_equiv
