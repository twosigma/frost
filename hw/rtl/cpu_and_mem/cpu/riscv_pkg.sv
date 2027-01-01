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
 * Shared types, constants, helpers, and pipeline payloads for FROST RV64GCB.
 *
 * Keep these definitions in one package: Yosys does not support the
 * inter-package references they require.
 */
package riscv_pkg;

  // The core's architectural width, fixed at 64. Module-level XLEN parameters
  // default to it; overriding them is supported only in standalone unit
  // benches, since package payload widths stay 64.
  localparam int unsigned XLEN = 64;

  // The static CPU integration configuration (described with its defaults
  // further down) is read here, ahead of everything that depends on it: the
  // instruction-memory predecode below expands 16-bit instructions by FROST_RVY.
`ifdef FROST_CPU_CONFIG
  `include `FROST_CPU_CONFIG
`endif
  // RVY is on exactly when FROST_RVY is defined, as 1 (coherence_types.svh
  // derives FROST_RVY_ON with the same text; cpu_top rejects other values).
`ifdef FROST_RVY
  `define FROST_RVY_ON 1
`else
  `define FROST_RVY_ON 0
`endif
  // Zyhybrid, the hybrid build of RVY, is on exactly when FROST_RVY_HYBRID
  // is defined, as 1, beside FROST_RVY (cpu_top rejects it without RVY and
  // rejects other values).
`ifdef FROST_RVY_HYBRID
  `define FROST_RVY_HYBRID_ON 1
`else
  `define FROST_RVY_HYBRID_ON 0
`endif

  // ===========================================================================
  // Section 1: Instruction Opcodes
  // ===========================================================================
  // Primary opcode field (bits [6:0]) identifies instruction category.
  // These map directly to the RISC-V base instruction encoding.

  typedef enum bit [6:0] {
    OPC_LUI       = 7'b0110111,
    OPC_AUIPC     = 7'b0010111,
    OPC_JAL       = 7'b1101111,
    OPC_JALR      = 7'b1100111,
    OPC_BRANCH    = 7'b1100011,
    OPC_LOAD      = 7'b0000011,
    OPC_STORE     = 7'b0100011,
    OPC_OP_IMM    = 7'b0010011,
    OPC_OP        = 7'b0110011,
    // W-form opcodes
    OPC_OP_IMM_32 = 7'b0011011,  // ADDIW, SLLIW, SRLIW, SRAIW
    OPC_OP_32     = 7'b0111011,  // ADDW, SUBW, SLLW, SRLW, SRAW
    OPC_MISC_MEM  = 7'b0001111,  // FENCE, FENCE.I (Zifencei)
    OPC_CSR       = 7'b1110011,
    OPC_AMO       = 7'b0101111,  // A extension (atomics)
    // Shared F, D and Zfh opcodes
    OPC_LOAD_FP   = 7'b0000111,  // FLW, FLD, FLH, vector loads
    OPC_STORE_FP  = 7'b0100111,  // FSW, FSD, FSH, vector stores
    OPC_FMADD     = 7'b1000011,  // FMADD.S/D/H
    OPC_FMSUB     = 7'b1000111,  // FMSUB.S/D/H
    OPC_FNMSUB    = 7'b1001011,  // FNMSUB.S/D/H
    OPC_FNMADD    = 7'b1001111,  // FNMADD.S/D/H
    OPC_OP_FP     = 7'b1010011,  // Scalar FP operations (S/D/H)
    OPC_OP_V      = 7'b1010111,  // Vector configuration and element arithmetic
    OPC_OP_VE     = 7'b1110111,  // Vector cryptographic element groups
    OPC_RVY_A     = 7'b1111011   // RVY capability operations (custom-3), with RVY only
  } opc_e;

  // Instruction-memory predecode sideband bits, stored per 32-bit word.
  // The fetch interface returns two words, so its sideband bus is twice this
  // width: {next_word_sideband, current_word_sideband}.
  localparam int unsigned ImemSidebandWidth = 86;
  // {illegal, expanded[31:25], expanded[14:0]}; source fields are stored below.
  localparam int unsigned ImemSbRvcExtraLoLsb = 32;
  localparam int unsigned ImemSbRvcExtraHiLsb = 55;
  localparam int unsigned ImemFetchSidebandWidth = 2 * ImemSidebandWidth;
  localparam int unsigned ImemSbIsCompressedLo = 0;
  localparam int unsigned ImemSbIsCompressedHi = 1;
  // Bundle predicates; compressed-control and FP-class intermediates are
  // computed in imem_make_sideband but are not stored.
  localparam int unsigned ImemSbEvenLocalPairValid = 2;
  localparam int unsigned ImemSbPairableNativeLo = 3;
  localparam int unsigned ImemSbNativeSerializeLo = 4;
  localparam int unsigned ImemSbNativeSerializeHi = 5;
  localparam int unsigned ImemSbPairableCompressedHi = 6;
  localparam int unsigned ImemSbPairableNativeHi = 7;
  localparam int unsigned ImemSbAllowsSlot2AfterLo = 8;
  localparam int unsigned ImemSbAllowsSlot2AfterHi = 9;
  localparam int unsigned ImemSbSlot2StartValidLo = 10;
  localparam int unsigned ImemSbSlot2StartValidHi = 11;
  // rs1[2:1] for each halfword start. rs2[1] comes from Bits24To20 below.
  localparam int unsigned ImemSbRvcSourceHotLoLsb = 12;
  localparam int unsigned ImemSbRvcSourceHotHiLsb = 14;
  // Expanded bits [24:20] at each halfword start: rs2 in register formats,
  // immediate bits otherwise. Both slots use these without decompression.
  localparam int unsigned ImemSbRvcBits24To20LoLsb = 16;
  localparam int unsigned ImemSbRvcBits24To20HiLsb = 21;
  // The other three rs1 bits; rs1[2:1] already live in SourceHot.
  localparam int unsigned ImemSbRvcRs1RestLoLsb = 26;
  localparam int unsigned ImemSbRvcRs1RestHiLsb = 29;
  // Each halfword start's indirect-jump class (imem_indirect_parcel), read by
  // the frontend validity tracker instead of decoding the fetched parcel.
  localparam int unsigned ImemSbIsIndirectLo = 78;
  localparam int unsigned ImemSbIsIndirectHi = 79;
  // Per-parcel classes used by fast prediction validation and queue drain.
  localparam int unsigned ImemSbIsControlLo = 80;
  localparam int unsigned ImemSbIsControlHi = 81;
  localparam int unsigned ImemSbCondBranchLo = 82;
  localparam int unsigned ImemSbCondBranchHi = 83;
  localparam int unsigned ImemSbSlot2StartNonctrlLo = 84;
  localparam int unsigned ImemSbSlot2StartNonctrlHi = 85;

  // The compressed decode mode of the imem_rvc_* functions: 0 is RV64C, 1 the
  // RV64Y capability-mode table (riscv-cheri, "Zca"),
  // which each function applies after its RV64C table. An RVY build is
  // purecap, so the mode is the constant RVY; a build with an integer pointer
  // mode would pass it as an argument and keep both expansions.
  localparam bit ImemRvcCapMode = (`FROST_RVY_ON != 0);
  // Zyhybrid (RVYHybrid below, for the predecode functions).
  localparam bit ImemRvyHybrid = ImemRvcCapMode && (`FROST_RVY_HYBRID_ON != 0);

  // RV64Y reserves C.ADDI rd, 0 with rd != x0 ("Zca HINT Encodings") and the
  // capability-mode expansion makes it illegal. The specification may yet
  // make it a no-op that keeps rd and its tag: FROST_RVY_C_ADDI_ZERO_NOP
  // selects that, expanding it to ADDI x0, rd, 0. No effect without RVY.
`ifdef FROST_RVY_C_ADDI_ZERO_NOP
  localparam bit RvyCAddiZeroIllegal = 1'b0;
`else
  localparam bit RvyCAddiZeroIllegal = 1'b1;
`endif

  // Predecode is word-local: each halfword's fields depend only on that
  // halfword; native classes use its opcode and funct3.
  // imem_predecode and the L1I fill path use these functions. The mirror is
  // sw/common/generate_imem_predecode_init.py, for Vivado power-up images.
  // Use opcode literals because Yosys cannot resolve package-function enums.

  // Compressed control flow: C.J/C.BEQZ/C.BNEZ (quadrant 01; the RV32
  // C.JAL slot is C.ADDIW on RV64, not control flow) and C.JR/C.JALR
  // (quadrant 10 with rs2=0, rs1!=0).
  function automatic logic imem_compressed_control(input logic [15:0] parcel);
    logic [2:0] funct3;
    logic [3:0] funct4;
    logic [4:0] rs1;
    logic [4:0] rs2;
    logic [1:0] op;
    begin
      funct3 = parcel[15:13];
      funct4 = parcel[15:12];
      rs1 = parcel[11:7];
      rs2 = parcel[6:2];
      op = parcel[1:0];
      imem_compressed_control =
          ((op == 2'b01) &&
           ((funct3 == 3'b101) ||
            (funct3 == 3'b110) || (funct3 == 3'b111))) ||
          ((op == 2'b10) &&
           (rs2 == 5'b00000) &&
           (rs1 != 5'b00000) &&
           ((funct4 == 4'b1000) || (funct4 == 4'b1001)));
    end
  endfunction

  // Indirect jump starting at this halfword: native JALR (the low 7 bits are
  // the JALR opcode) or C.JR/C.JALR (quadrant 10, funct4 100x, rs1 != 0,
  // rs2 = 0).
  function automatic logic imem_indirect_parcel(input logic [15:0] parcel);
    begin
      imem_indirect_parcel = (parcel[6:0] == 7'b1100111) ||
          ((parcel[1:0] == 2'b10) &&
           (parcel[6:2] == 5'b00000) &&
           (parcel[11:7] != 5'b00000) &&
           ((parcel[15:12] == 4'b1000) || (parcel[15:12] == 4'b1001)));
    end
  endfunction

  // IF can pair a branch with its sequential successor or a queued
  // branch, JAL x0 or return with the first instruction at its target.
  // Keep the stored sideband independent of prediction and of this switch.
  localparam bit PairBranchFallthrough = 1'b1;

  // A slot-2 conditional branch with no tagged prediction is taken when the
  // BTB or the bimodal bit of its own halfword says so, as in slot 1. Off: only
  // the BTB decides.
  localparam bit Slot2BimodalFallback  = 1'b0;

  function automatic logic imem_cond_branch(input logic [15:0] parcel);
    begin
      imem_cond_branch = ((parcel[6:0] == 7'b1100011) && (parcel[14:13] != 2'b01)) ||
          ((parcel[1:0] == 2'b01) && (parcel[15:14] == 2'b11));
    end
  endfunction

  // Native serializing class, which never pairs in a fetch bundle: SYSTEM
  // except funct3=100 (Zimop), MISC-MEM, and AMO. The first parcel contains
  // both the opcode and funct3, including instructions spanning words.
  // RVY: the capability atomics LR.Y, SC.Y and AMOSWAP.Y (OPC_RVY_A, funct3
  // 011) are AMOs and take the same class.
  // Zyhybrid: YMODESW (OPC_RVY_A, funct3 000, rd x0) decodes as FENCE.I and
  // takes it too: dispatch never admits a FENCE.I behind a branch, so an
  // offered pair would wait forever. The first parcel does not hold funct7,
  // so the other operations of that funct3 with rd x0, which write nothing,
  // do not pair either.
  function automatic logic imem_native_serialize(input logic [15:0] parcel);
    begin
      imem_native_serialize = ((parcel[6:0] == 7'b1110011) &&
                               (parcel[14:12] != 3'b100)) ||
      (parcel[6:0] == 7'b0001111) ||  // OPC_MISC_MEM
      (parcel[6:0] == 7'b0101111) ||  // OPC_AMO
      (ImemRvcCapMode && (parcel[6:0] == 7'b1111011) &&  // OPC_RVY_A
      ((parcel[14:12] == 3'b011) ||
       (ImemRvyHybrid && (parcel[14:12] == 3'b000) && (parcel[11:7] == 5'd0))));
    end
  endfunction

  // Native control flow: BRANCH, JAL, JALR.
  function automatic logic imem_native_control(input logic [6:0] opcode);
    begin
      imem_native_control = (opcode == 7'b1100011) ||  // OPC_BRANCH
      (opcode == 7'b1101111) ||  // OPC_JAL
      (opcode == 7'b1100111);  // OPC_JALR
    end
  endfunction

  // A vector load or store: LOAD-FP or STORE-FP with a vector width (funct3
  // 000, 101, 110 or 111; the scalar FP widths are 001 to 100).
  function automatic logic is_vector_mem(input logic [6:0] opcode, input logic [2:0] funct3);
    begin
      is_vector_mem = ((opcode == 7'b0000111) || (opcode == 7'b0100111)) &&
          ((funct3 == 3'b000) || (funct3[2] && (funct3[1:0] != 2'b00)));
    end
  endfunction

  // Native instructions that never pair as slot 2: those that use an FP
  // compute unit (OP-FP and the four FMAs) and vector instructions (OP-V and OP-VE).
  // Vector loads and stores are excluded by their width as well
  // (is_vector_mem, in imem_make_sideband).
  function automatic logic imem_native_fp_compute(input logic [6:0] opcode);
    begin
      imem_native_fp_compute = (opcode == 7'b1010011) ||  // OPC_OP_FP
      (opcode == 7'b1000011) ||  // OPC_FMADD
      (opcode == 7'b1000111) ||  // OPC_FMSUB
      (opcode == 7'b1001011) ||  // OPC_FNMSUB
      (opcode == 7'b1001111) ||  // OPC_FNMADD
      (opcode == 7'b1010111) ||  // OPC_OP_V
      (opcode == 7'b1110111);  // OPC_OP_VE
    end
  endfunction

  // Bits [24:20] of a Zcb unary expansion (quadrant 1, bits [15:10]=100111,
  // [6:5]=11), selected by bits [4:2]: the C.ZEXT.B and C.NOT immediates
  // (0xff, -1), the SEXT.B/SEXT.H funct12 low bits, and x0 for ZEXT.H and
  // ZEXT.W. The reserved [4:2]=110/111 expand to zero.
  function automatic logic [4:0] imem_rvc_zcb_unary_bits24_20(input logic [2:0] sel);
    unique case (sel)
      3'b000, 3'b101: imem_rvc_zcb_unary_bits24_20 = 5'b11111;
      3'b001: imem_rvc_zcb_unary_bits24_20 = 5'b00100;
      3'b011: imem_rvc_zcb_unary_bits24_20 = 5'b00101;
      default: imem_rvc_zcb_unary_bits24_20 = 5'b00000;
    endcase
  endfunction

  // Return {expanded instruction[21], expanded instruction[19:15]}, i.e.
  // {rs2[1], rs1}, for one RVC parcel. These bits match the literal expansion,
  // including unused fields, illegal encodings and hints. The two wrappers
  // below split rs1 into the stored SourceHot bits (rs1[2:1]) and Rs1Rest
  // bits ({rs1[4:3], rs1[0]}), from which PD builds its early rs1.
  function automatic logic [5:0] imem_rvc_source_fields(input logic [15:0] parcel,
                                                        input logic rd_is_x2);
    logic [ 4:0] rs1;
    logic [ 4:0] rs2;
    logic [ 4:0] rd_full;
    logic [ 4:0] rs2_full;
    logic [ 4:0] rs1_prime;
    logic [ 4:0] rs2_prime;
    logic [ 4:0] shamt;
    logic [11:0] imm_addi4spn;
    logic [11:0] imm_lw_sw;
    logic [11:0] imm_ld_sd;
    logic [11:0] imm_ci;
    logic [11:0] imm_addi16sp;
    logic [19:0] imm_lui;
    logic [11:0] imm_j;
    logic [11:0] imm_lwsp;
    logic [11:0] imm_ldsp;
    begin
      rd_full = parcel[11:7];
      rs2_full = parcel[6:2];
      rs1_prime = {2'b01, parcel[9:7]};
      rs2_prime = {2'b01, parcel[4:2]};
      shamt = parcel[6:2];
      imm_addi4spn = {2'b0, parcel[10:7], parcel[12:11], parcel[5], parcel[6], 2'b00};
      imm_lw_sw = {5'b0, parcel[5], parcel[12:10], parcel[6], 2'b00};
      imm_ld_sd = {4'b0, parcel[6:5], parcel[12:10], 3'b000};
      imm_ci = {{6{parcel[12]}}, parcel[12], parcel[6:2]};
      imm_addi16sp = {
        {2{parcel[12]}}, parcel[12], parcel[4:3], parcel[5], parcel[2], parcel[6], 4'b0000
      };
      imm_lui = {{14{parcel[12]}}, parcel[12], parcel[6:2]};
      imm_j = {
        parcel[12],
        parcel[8],
        parcel[10:9],
        parcel[6],
        parcel[7],
        parcel[2],
        parcel[11],
        parcel[5:3],
        1'b0
      };
      imm_lwsp = {4'b0, parcel[3:2], parcel[12], parcel[6:4], 2'b00};
      imm_ldsp = {3'b0, parcel[4:2], parcel[12], parcel[6:5], 3'b000};

      rs1 = 5'd0;
      rs2 = 5'd0;
      unique case (parcel[1:0])
        2'b00: begin
          unique case (parcel[15:13])
            3'b000: begin  // C.ADDI4SPN
              rs1 = 5'd2;
              rs2 = imm_addi4spn[4:0];
            end
            3'b010, 3'b011: begin  // C.LW / C.LD: C.LD can share C.LW's form
              // because only rs2[1] survives into the hot encoding and bit 1
              // of both the 4- and 8-scaled immediates is zero
              rs1 = rs1_prime;
              rs2 = imm_lw_sw[4:0];
            end
            3'b001: begin  // C.FLD
              rs1 = rs1_prime;
              rs2 = imm_ld_sd[4:0];
            end
            3'b101, 3'b110, 3'b111: begin  // C.FSD / C.SW / C.SD
              rs1 = rs1_prime;
              rs2 = rs2_prime;
            end
            3'b100: begin  // Zcb; reserved forms expand to zero
              if (!parcel[12] && !parcel[11]) begin  // C.LBU / C.LHU / C.LH
                rs1 = rs1_prime;
                rs2 = {3'b000, parcel[5], parcel[6] && !parcel[10]};
              end else if (!parcel[12] && (!parcel[10] || !parcel[6])) begin  // C.SB / C.SH
                rs1 = rs1_prime;
                rs2 = rs2_prime;
              end
            end
            default: begin  // Reserved encoding expands to zero.
              rs1 = 5'd0;
              rs2 = 5'd0;
            end
          endcase
        end
        2'b01: begin
          unique case (parcel[15:13])
            3'b000: begin  // C.ADDI / C.NOP
              rs1 = rd_full;
              rs2 = imm_ci[4:0];
            end
            3'b001: begin  // C.ADDIW (rd is also rs1)
              rs1 = rd_full;
              rs2 = imm_ci[4:0];
            end
            3'b101: begin  // C.J
              rs1 = {5{imm_j[11]}};
              rs2 = {imm_j[4:1], imm_j[11]};
            end
            3'b010: begin  // C.LI
              rs1 = 5'd0;
              rs2 = imm_ci[4:0];
            end
            3'b011: begin
              if (rd_is_x2) begin  // C.ADDI16SP
                rs1 = 5'd2;
                rs2 = imm_addi16sp[4:0];
              end else begin  // C.LUI
                rs1 = imm_lui[7:3];
                rs2 = imm_lui[12:8];
              end
            end
            3'b100: begin
              unique case (parcel[11:10])
                2'b00, 2'b01, 2'b10: begin  // C.SRLI / C.SRAI / C.ANDI
                  rs1 = rs1_prime;
                  rs2 = shamt;
                end
                default: begin  // C.SUB/XOR/OR/AND, C.SUBW/ADDW, Zcb C.MUL and unary
                  if (!parcel[12] || !parcel[6] || !parcel[5]) begin
                    rs1 = rs1_prime;
                    rs2 = rs2_prime;
                  end else if (!(parcel[4] && parcel[3])) begin
                    // Zcb unary forms: rs1 = rd'; bits [24:20] hold the
                    // immediate or the funct12 low bits.
                    rs1 = rs1_prime;
                    rs2 = imem_rvc_zcb_unary_bits24_20(parcel[4:2]);
                  end
                  // With parcel[12]=1, [6:5]=11 and [4:2]=110/111 stay
                  // reserved (zero expansion).
                end
              endcase
            end
            3'b110, 3'b111: begin  // C.BEQZ / C.BNEZ
              rs1 = rs1_prime;
              rs2 = 5'd0;
            end
            default: begin
              rs1 = 5'd0;
              rs2 = 5'd0;
            end
          endcase
        end
        2'b10: begin
          unique case (parcel[15:13])
            3'b000: begin  // C.SLLI
              rs1 = rd_full;
              rs2 = shamt;
            end
            3'b010, 3'b011: begin  // C.LWSP / C.LDSP: C.LDSP can share
              // C.LWSP's form because bit 1 of both scaled immediates is zero
              rs1 = 5'd2;
              rs2 = imm_lwsp[4:0];
            end
            3'b001: begin  // C.FLDSP
              rs1 = 5'd2;
              rs2 = imm_ldsp[4:0];
            end
            3'b100: begin
              if (!parcel[12]) begin
                if (rs2_full == 5'd0) begin  // C.JR
                  rs1 = rd_full;
                  rs2 = 5'd0;
                end else begin  // C.MV
                  rs1 = 5'd0;
                  rs2 = rs2_full;
                end
              end else if (rs2_full == 5'd0) begin
                if (rd_full == 5'd0) begin  // C.EBREAK
                  rs1 = 5'd0;
                  rs2 = 5'd1;
                end else begin  // C.JALR
                  rs1 = rd_full;
                  rs2 = 5'd0;
                end
              end else begin  // C.ADD
                rs1 = rd_full;
                rs2 = rs2_full;
              end
            end
            3'b101, 3'b110, 3'b111: begin  // C.FSDSP / C.SWSP / C.SDSP
              rs1 = 5'd2;
              rs2 = rs2_full;
            end
            default: begin
              rs1 = 5'd0;
              rs2 = 5'd0;
            end
          endcase
        end
        default: begin
          // Quadrant 3 is native and never consumes the RVC metadata.
          rs1 = 5'd0;
          rs2 = 5'd0;
        end
      endcase
`ifdef FROST_RVY
      // Capability mode: C.YMV (C.MV with rd != x0) is YMV rd, rs2, whose
      // rs1 field holds the source. The other capability forms keep rs1 and
      // rs2[1] of the RV64C forms in their encodings.
      if (ImemRvcCapMode && (parcel[1:0] == 2'b10) && (parcel[15:12] == 4'b1000) &&
          (rs2_full != 5'd0) && (rd_full != 5'd0)) begin
        rs1 = rs2_full;
        rs2 = 5'd0;
      end
`endif
      imem_rvc_source_fields = {rs2[1], rs1};
    end
  endfunction

  function automatic logic [2:0] imem_rvc_source_hot(input logic [15:0] parcel,
                                                     input logic rd_is_x2);
    logic [5:0] fields;
    fields = imem_rvc_source_fields(parcel, rd_is_x2);
    imem_rvc_source_hot = {fields[5], fields[2:1]};
  endfunction

  function automatic logic [2:0] imem_rvc_rs1_rest(input logic [15:0] parcel, input logic rd_is_x2);
    logic [5:0] fields;
    fields = imem_rvc_source_fields(parcel, rd_is_x2);
    imem_rvc_rs1_rest = {fields[4:3], fields[0]};
  endfunction

  // Bits [24:20] of the RVC expansion of one parcel, equal to those of
  // rvc_decompressor's expansion, including reserved encodings; a quadrant-3
  // (native) parcel returns zero.
  function automatic logic [4:0] imem_rvc_bits24_20(input logic [15:0] c, input logic rd_is_x2);
    logic zcb_unary;
    logic ebreak;
    begin
      zcb_unary = c[12] && (&c[11:10]) && (&c[6:5]);
      ebreak = c[12] && (c[11:7] == 5'd0) && (c[6:2] == 5'd0);
      imem_rvc_bits24_20 = 5'd0;
      unique case (c[1:0])
        2'b00: begin
          unique case (c[15:13])
            3'b000: imem_rvc_bits24_20 = {c[11], c[5], c[6], 2'b00};
            3'b001, 3'b011: imem_rvc_bits24_20 = {c[11:10], 3'b000};
            3'b010: imem_rvc_bits24_20 = {c[11:10], c[6], 2'b00};
            3'b101, 3'b110, 3'b111: imem_rvc_bits24_20 = {2'b01, c[4:2]};
            // Zcb: C.LBU/C.LHU/C.LH uimm, C.SB/C.SH rs2'; reserved forms zero
            3'b100:
            imem_rvc_bits24_20 = c[12] ? 5'd0 :
                !c[11] ? {3'b000, c[5], c[6] && !c[10]} :
                (!c[10] || !c[6]) ? {2'b01, c[4:2]} : 5'd0;
            default: imem_rvc_bits24_20 = 5'd0;
          endcase
        end
        2'b01: begin
          unique case (c[15:13])
            3'b000, 3'b001, 3'b010: imem_rvc_bits24_20 = c[6:2];
            3'b011: imem_rvc_bits24_20 = rd_is_x2 ? {c[6], 4'b0000} : {5{c[12]}};
            3'b100:
            imem_rvc_bits24_20 = zcb_unary ?
                imem_rvc_zcb_unary_bits24_20(c[4:2]) : ((&c[11:10]) ? {2'b01, c[4:2]} : c[6:2]);
            3'b101: imem_rvc_bits24_20 = {c[11], c[5:3], c[12]};
            default: imem_rvc_bits24_20 = 5'd0;
          endcase
        end
        2'b10: begin
          unique case (c[15:13])
            3'b001, 3'b011: imem_rvc_bits24_20 = {c[6:5], 3'b000};
            3'b010: imem_rvc_bits24_20 = {c[6:4], 2'b00};
            3'b100: imem_rvc_bits24_20 = {c[6:3], c[2] || ebreak};
            default: imem_rvc_bits24_20 = c[6:2];
          endcase
        end
        default: imem_rvc_bits24_20 = 5'd0;
      endcase
`ifdef FROST_RVY
      // Capability mode: the 16-scaled offsets of C.LY and C.LYSP, and the
      // empty rs2 field of C.YMV. C.SY and C.SYSP keep rs2 here, and the two
      // stack adjustments keep their immediates.
      if (ImemRvcCapMode) begin
        unique case ({
          c[1:0], c[15:13]
        })
          5'b00_001: imem_rvc_bits24_20 = {c[11], 4'b0000};
          5'b10_001: imem_rvc_bits24_20 = {c[6], 4'b0000};
          5'b10_100: if (!c[12] && (c[6:2] != 5'd0) && (c[11:7] != 5'd0)) imem_rvc_bits24_20 = 5'd0;
          default: ;
        endcase
      end
`endif
    end
  endfunction

  // Full RV64C expansion: {illegal, instruction[31:0]}. Must match
  // rvc_decompressor, including reserved encodings and hints. In capability
  // mode (ImemRvcCapMode) it is the RV64Y expansion.
  function automatic logic [32:0] imem_rvc_expand(input logic [15:0] i_instr_compressed);
    logic i_rd_is_x2;
    logic [31:0] o_instr_expanded;
    logic o_illegal;
    logic [1:0] quadrant;
    logic [2:0] funct3;
    localparam logic [6:0] OpcLui = 7'b0110111;
    localparam logic [6:0] OpcJal = 7'b1101111;
    localparam logic [6:0] OpcJalr = 7'b1100111;
    localparam logic [6:0] OpcBranch = 7'b1100011;
    localparam logic [6:0] OpcLoad = 7'b0000011;
    localparam logic [6:0] OpcLoadFp = 7'b0000111;
    localparam logic [6:0] OpcStore = 7'b0100011;
    localparam logic [6:0] OpcStoreFp = 7'b0100111;
    localparam logic [6:0] OpcOpImm = 7'b0010011;
    localparam logic [6:0] OpcOp = 7'b0110011;
    localparam logic [6:0] OpcOpImm32 = 7'b0011011;
    localparam logic [6:0] OpcOp32 = 7'b0111011;
`ifdef FROST_RVY
    localparam logic [6:0] OpcRvyA = 7'b1111011;
`endif
    logic [4:0] rd_full, rs1_full, rs2_full;
    logic [4:0] rd_prime, rs1_prime, rs2_prime;
    logic [11:0] imm_addi4spn;
    logic [11:0] imm_lw_sw;
    logic [11:0] imm_ld_sd;
    logic [11:0] imm_ci;
    logic [11:0] imm_addi16sp;
    logic [19:0] imm_lui;
    logic [11:0] imm_j;
    logic [ 8:0] imm_b;
    logic [11:0] imm_lwsp;
    logic [11:0] imm_ldsp;
    logic [ 7:0] imm_swsp;
    logic [11:0] imm_sdsp;
    logic [ 5:0] shamt6;
    logic [11:0] imm_lb;
    logic [11:0] imm_lh;
    begin
      i_rd_is_x2 = (i_instr_compressed[11:7] == 5'd2);
      quadrant = i_instr_compressed[1:0];
      funct3 = i_instr_compressed[15:13];
      rd_full = i_instr_compressed[11:7];
      rs1_full = i_instr_compressed[11:7];
      rs2_full = i_instr_compressed[6:2];
      rd_prime = {2'b01, i_instr_compressed[4:2]};
      rs1_prime = {2'b01, i_instr_compressed[9:7]};
      rs2_prime = {2'b01, i_instr_compressed[4:2]};
      imm_addi4spn = {
        2'b0,
        i_instr_compressed[10:7],
        i_instr_compressed[12:11],
        i_instr_compressed[5],
        i_instr_compressed[6],
        2'b00
      };
      imm_lw_sw = {
        5'b0, i_instr_compressed[5], i_instr_compressed[12:10], i_instr_compressed[6], 2'b00
      };
      imm_ld_sd = {4'b0, i_instr_compressed[6:5], i_instr_compressed[12:10], 3'b000};
      imm_ci = {{6{i_instr_compressed[12]}}, i_instr_compressed[12], i_instr_compressed[6:2]};
      imm_addi16sp = {
        {2{i_instr_compressed[12]}},
        i_instr_compressed[12],
        i_instr_compressed[4:3],
        i_instr_compressed[5],
        i_instr_compressed[2],
        i_instr_compressed[6],
        4'b0000
      };
      imm_lui = {{14{i_instr_compressed[12]}}, i_instr_compressed[12], i_instr_compressed[6:2]};
      imm_j = {
        i_instr_compressed[12],
        i_instr_compressed[8],
        i_instr_compressed[10:9],
        i_instr_compressed[6],
        i_instr_compressed[7],
        i_instr_compressed[2],
        i_instr_compressed[11],
        i_instr_compressed[5:3],
        1'b0
      };
      imm_b = {
        i_instr_compressed[12],
        i_instr_compressed[6:5],
        i_instr_compressed[2],
        i_instr_compressed[11:10],
        i_instr_compressed[4:3],
        1'b0
      };
      imm_lwsp = {
        4'b0, i_instr_compressed[3:2], i_instr_compressed[12], i_instr_compressed[6:4], 2'b00
      };
      imm_ldsp = {
        3'b0, i_instr_compressed[4:2], i_instr_compressed[12], i_instr_compressed[6:5], 3'b000
      };
      imm_swsp = {i_instr_compressed[8:7], i_instr_compressed[12:9], 2'b00};
      imm_sdsp = {3'b0, i_instr_compressed[9:7], i_instr_compressed[12:10], 3'b000};
      shamt6 = {i_instr_compressed[12], i_instr_compressed[6:2]};
      imm_lb = {10'b0, i_instr_compressed[5], i_instr_compressed[6]};
      imm_lh = {10'b0, i_instr_compressed[5], 1'b0};
      // Default outputs: zero instruction for reserved encodings.
      o_instr_expanded = 32'b0;
      o_illegal = 1'b0;

      unique case (quadrant)
        // -----------------------------------------------------------------------
        // Quadrant 0 (00)
        // -----------------------------------------------------------------------
        2'b00: begin
          unique case (funct3)
            3'b000: begin  // C.ADDI4SPN
              o_instr_expanded = {imm_addi4spn, 5'd2, 3'b000, rd_prime, OpcOpImm};
              if (imm_addi4spn == 12'b0) o_illegal = 1'b1;
            end
            3'b010: o_instr_expanded = {imm_lw_sw, rs1_prime, 3'b010, rd_prime, OpcLoad};  // C.LW
            3'b001:
            o_instr_expanded = {imm_ld_sd, rs1_prime, 3'b011, rd_prime, OpcLoadFp};  // C.FLD
            3'b011: o_instr_expanded = {imm_ld_sd, rs1_prime, 3'b011, rd_prime, OpcLoad};  // C.LD
            3'b110:
            o_instr_expanded = {
              imm_lw_sw[11:5], rs2_prime, rs1_prime, 3'b010, imm_lw_sw[4:0], OpcStore
            };  // C.SW
            3'b101:
            o_instr_expanded = {
              imm_ld_sd[11:5], rs2_prime, rs1_prime, 3'b011, imm_ld_sd[4:0], OpcStoreFp
            };  // C.FSD
            3'b111:
            o_instr_expanded = {
              imm_ld_sd[11:5], rs2_prime, rs1_prime, 3'b011, imm_ld_sd[4:0], OpcStore
            };  // C.SD
            3'b100: begin  // Zcb loads and stores; reserved forms expand to zero
              unique case (i_instr_compressed[12:10])
                3'b000: o_instr_expanded = {imm_lb, rs1_prime, 3'b100, rd_prime, OpcLoad};  // C.LBU
                3'b001:  // C.LHU (bit 6 = 0) / C.LH (bit 6 = 1)
                o_instr_expanded = {
                  imm_lh, rs1_prime, i_instr_compressed[6] ? 3'b001 : 3'b101, rd_prime, OpcLoad
                };
                3'b010:
                o_instr_expanded = {
                  7'b0, rs2_prime, rs1_prime, 3'b000, imm_lb[4:0], OpcStore
                };  // C.SB
                3'b011: begin  // C.SH (bit 6 = 1 is reserved)
                  if (!i_instr_compressed[6])
                    o_instr_expanded = {7'b0, rs2_prime, rs1_prime, 3'b001, imm_lh[4:0], OpcStore};
                  else o_illegal = 1'b1;
                end
                default: o_illegal = 1'b1;
              endcase
            end
            default: o_illegal = 1'b1;  // Reserved encoding
          endcase
        end

        // -----------------------------------------------------------------------
        // Quadrant 1 (01)
        // -----------------------------------------------------------------------
        2'b01: begin
          unique case (funct3)
            3'b000: o_instr_expanded = {imm_ci, rd_full, 3'b000, rd_full, OpcOpImm};  // C.ADDI/NOP
            3'b001: begin  // C.ADDIW (rd=0 reserved)
              o_instr_expanded = {imm_ci, rd_full, 3'b000, rd_full, OpcOpImm32};
              if (rd_full == 5'd0) o_illegal = 1'b1;
            end
            3'b010: o_instr_expanded = {imm_ci, 5'd0, 3'b000, rd_full, OpcOpImm};  // C.LI
            3'b011: begin
              if (i_rd_is_x2) begin  // C.ADDI16SP
                o_instr_expanded = {imm_addi16sp, 5'd2, 3'b000, 5'd2, OpcOpImm};
                if (imm_addi16sp == 12'b0) o_illegal = 1'b1;
              end else begin  // C.LUI (rd=0 is a HINT: lui x0)
                o_instr_expanded = {imm_lui, rd_full, OpcLui};
                if ({i_instr_compressed[12], i_instr_compressed[6:2]} == 6'b0) begin
                  // Zcmop C.MOP.n: rd = n odd in 1..15; writes no register.
                  if (!rd_full[4] && rd_full[0]) o_instr_expanded = 32'h0000_0013;
                  else o_illegal = 1'b1;
                end
              end
            end
            3'b100: begin
              unique case (i_instr_compressed[11:10])
                2'b00:  // C.SRLI (bit12 = shamt[5])
                o_instr_expanded = {6'b000000, shamt6, rs1_prime, 3'b101, rs1_prime, OpcOpImm};
                2'b01:  // C.SRAI (bit12 = shamt[5])
                o_instr_expanded = {6'b010000, shamt6, rs1_prime, 3'b101, rs1_prime, OpcOpImm};
                2'b10: begin  // C.ANDI
                  o_instr_expanded = {imm_ci, rs1_prime, 3'b111, rs1_prime, OpcOpImm};
                end
                2'b11: begin  // C.SUB/C.XOR/C.OR/C.AND; bit12=1: RV64 C.SUBW/C.ADDW
                  if (i_instr_compressed[12]) begin
                    unique case (i_instr_compressed[6:5])
                      2'b00:
                      o_instr_expanded = {
                        7'b0100000, rs2_prime, rs1_prime, 3'b000, rs1_prime, OpcOp32
                      };  // C.SUBW
                      2'b01:
                      o_instr_expanded = {
                        7'b0000000, rs2_prime, rs1_prime, 3'b000, rs1_prime, OpcOp32
                      };  // C.ADDW
                      2'b10:
                      o_instr_expanded = {
                        7'b0000001, rs2_prime, rs1_prime, 3'b000, rs1_prime, OpcOp
                      };  // Zcb C.MUL
                      2'b11: begin  // Zcb unary forms; [4:2]=110/111 stay reserved
                        unique case (i_instr_compressed[4:2])
                          3'b000:  // C.ZEXT.B = andi rd', rd', 0xff
                          o_instr_expanded = {12'h0ff, rs1_prime, 3'b111, rs1_prime, OpcOpImm};
                          3'b001:  // C.SEXT.B
                          o_instr_expanded = {12'h604, rs1_prime, 3'b001, rs1_prime, OpcOpImm};
                          3'b010:  // C.ZEXT.H = zext.h (RV64 encoding)
                          o_instr_expanded = {12'h080, rs1_prime, 3'b100, rs1_prime, OpcOp32};
                          3'b011:  // C.SEXT.H
                          o_instr_expanded = {12'h605, rs1_prime, 3'b001, rs1_prime, OpcOpImm};
                          3'b100:  // C.ZEXT.W = add.uw rd', rd', x0
                          o_instr_expanded = {12'h080, rs1_prime, 3'b000, rs1_prime, OpcOp32};
                          3'b101:  // C.NOT = xori rd', rd', -1
                          o_instr_expanded = {12'hfff, rs1_prime, 3'b100, rs1_prime, OpcOpImm};
                          default: o_illegal = 1'b1;
                        endcase
                      end
                    endcase
                  end else begin
                    unique case (i_instr_compressed[6:5])
                      2'b00:
                      o_instr_expanded = {
                        7'b0100000, rs2_prime, rs1_prime, 3'b000, rs1_prime, OpcOp
                      };  // C.SUB
                      2'b01:
                      o_instr_expanded = {
                        7'b0000000, rs2_prime, rs1_prime, 3'b100, rs1_prime, OpcOp
                      };  // C.XOR
                      2'b10:
                      o_instr_expanded = {
                        7'b0000000, rs2_prime, rs1_prime, 3'b110, rs1_prime, OpcOp
                      };  // C.OR
                      2'b11:
                      o_instr_expanded = {
                        7'b0000000, rs2_prime, rs1_prime, 3'b111, rs1_prime, OpcOp
                      };  // C.AND
                    endcase
                  end
                end
              endcase
            end
            3'b101:
            o_instr_expanded = {imm_j[11], imm_j[10:1], imm_j[11], {8{imm_j[11]}}, 5'd0, OpcJal};
            3'b110: begin
              o_instr_expanded = {
                imm_b[8],
                {3{imm_b[8]}},
                imm_b[7:5],
                5'd0,
                rs1_prime,
                3'b000,
                imm_b[4:1],
                imm_b[8],
                OpcBranch
              };  // C.BEQZ
            end
            3'b111: begin
              o_instr_expanded = {
                imm_b[8],
                {3{imm_b[8]}},
                imm_b[7:5],
                5'd0,
                rs1_prime,
                3'b001,
                imm_b[4:1],
                imm_b[8],
                OpcBranch
              };  // C.BNEZ
            end
            default: o_illegal = 1'b1;  // Reserved encoding
          endcase
        end

        // -----------------------------------------------------------------------
        // Quadrant 2 (10)
        // -----------------------------------------------------------------------
        2'b10: begin
          unique case (funct3)
            3'b000:  // C.SLLI (rd=0 is a HINT; bit12 = shamt[5])
            o_instr_expanded = {6'b000000, shamt6, rd_full, 3'b001, rd_full, OpcOpImm};
            3'b010: begin  // C.LWSP
              o_instr_expanded = {imm_lwsp, 5'd2, 3'b010, rd_full, OpcLoad};
              if (rd_full == 5'd0) o_illegal = 1'b1;
            end
            3'b001: begin  // C.FLDSP
              o_instr_expanded = {imm_ldsp, 5'd2, 3'b011, rd_full, OpcLoadFp};
            end
            3'b011: begin  // C.LDSP (integer, rd=0 reserved)
              o_instr_expanded = {imm_ldsp, 5'd2, 3'b011, rd_full, OpcLoad};
              if (rd_full == 5'd0) o_illegal = 1'b1;
            end
            3'b100: begin
              if (!i_instr_compressed[12]) begin
                if (rs2_full == 5'd0) begin  // C.JR
                  o_instr_expanded = {12'b0, rs1_full, 3'b000, 5'd0, OpcJalr};
                  if (rd_full == 5'd0) o_illegal = 1'b1;
                end else begin  // C.MV (rd=0 is a HINT)
                  o_instr_expanded = {7'b0, rs2_full, 5'd0, 3'b000, rd_full, OpcOp};
                end
              end else begin
                if (rs2_full == 5'd0) begin
                  if (rd_full == 5'd0) begin
                    o_instr_expanded = 32'h0010_0073;  // C.EBREAK
                  end else begin
                    o_instr_expanded = {12'b0, rs1_full, 3'b000, 5'd1, OpcJalr};  // C.JALR
                  end
                end else begin
                  // C.ADD (rd=0 is a HINT)
                  o_instr_expanded = {7'b0, rs2_full, rd_full, 3'b000, rd_full, OpcOp};
                end
              end
            end
            3'b110:
            o_instr_expanded = {
              4'b0, imm_swsp[7:5], rs2_full, 5'd2, 3'b010, imm_swsp[4:0], OpcStore
            };  // C.SWSP
            3'b101:
            o_instr_expanded = {
              imm_sdsp[11:5], rs2_full, 5'd2, 3'b011, imm_sdsp[4:0], OpcStoreFp
            };  // C.FSDSP
            3'b111:  // C.SDSP (integer, 8-scaled)
            o_instr_expanded = {imm_sdsp[11:5], rs2_full, 5'd2, 3'b011, imm_sdsp[4:0], OpcStore};
            default: o_illegal = 1'b1;  // Reserved encoding
          endcase
        end

        // -----------------------------------------------------------------------
        // Quadrant 3 (11): not compressed, passthrough
        // -----------------------------------------------------------------------
        default: o_instr_expanded = {16'b0, i_instr_compressed};
      endcase
`ifdef FROST_RVY

      // -------------------------------------------------------------------------
      // RV64Y capability mode: the forms that differ from RV64C
      // -------------------------------------------------------------------------
      // The Zcd encodings are the capability loads and stores, with 16-scaled
      // offsets: C.LY/C.SY offset[8|7:6|5:4] in bits [10], [6:5], [12:11];
      // C.LYSP offset[9:6|5|4] in bits [5:2], [12], [6]; C.SYSP
      // offset[9:6|5:4] in bits [10:7], [12:11]. LY is I-type with funct3 001
      // and SY S-type with funct3 010 on the capability opcode.
      if (ImemRvcCapMode) begin
        unique case ({
          quadrant, funct3
        })
          5'b00_000: begin  // C.ADDI4SPN = YADDI rd', sp, nzuimm (zero stays illegal)
            o_instr_expanded[14:12] = 3'b100;
            o_instr_expanded[6:0]   = OpcRvyA;
          end
          5'b00_001:  // C.LY = LY rd', offset(rs1')
          o_instr_expanded = {
            3'b0,
            i_instr_compressed[10],
            i_instr_compressed[6:5],
            i_instr_compressed[12:11],
            4'b0000,
            rs1_prime,
            3'b001,
            rd_prime,
            OpcRvyA
          };
          5'b00_101:  // C.SY = SY rs2', offset(rs1')
          o_instr_expanded = {
            3'b0,
            i_instr_compressed[10],
            i_instr_compressed[6:5],
            i_instr_compressed[12],
            rs2_prime,
            rs1_prime,
            3'b010,
            i_instr_compressed[11],
            4'b0000,
            OpcRvyA
          };
          5'b01_000: begin  // C.ADDI rd != x0, imm = 0: reserved
            if ((rd_full != 5'd0) && (shamt6 == 6'b0)) begin
              if (RvyCAddiZeroIllegal) o_illegal = 1'b1;
              else o_instr_expanded[11:7] = 5'd0;  // ADDI x0, rd, 0
            end
          end
          5'b01_011: begin  // C.ADDI16SP = YADDI sp, sp, nzimm (zero stays illegal)
            if (i_rd_is_x2) begin
              o_instr_expanded[14:12] = 3'b100;
              o_instr_expanded[6:0]   = OpcRvyA;
            end
          end
          5'b01_100: begin  // C.SRLI and C.SRAI with shamt = 0: reserved
            if (!i_instr_compressed[11] && (shamt6 == 6'b0)) o_illegal = 1'b1;
          end
          5'b10_000: begin  // C.SLLI rd != x0, shamt = 0: reserved
            if ((rd_full != 5'd0) && (shamt6 == 6'b0)) o_illegal = 1'b1;
          end
          5'b10_001: begin  // C.LYSP = LY rd, offset(sp); rd = x0 reserved
            o_instr_expanded = {
              2'b0,
              i_instr_compressed[5:2],
              i_instr_compressed[12],
              i_instr_compressed[6],
              4'b0000,
              5'd2,
              3'b001,
              rd_full,
              OpcRvyA
            };
            if (rd_full == 5'd0) o_illegal = 1'b1;
          end
          5'b10_100: begin  // C.YMV = YMV rd, rs2; rd = x0 stays the C.MV hint
            if (!i_instr_compressed[12] && (rs2_full != 5'd0) && (rd_full != 5'd0))
              o_instr_expanded = {7'b0000011, 5'd0, rs2_full, 3'b000, rd_full, OpcRvyA};
          end
          5'b10_101:  // C.SYSP = SY rs2, offset(sp)
          o_instr_expanded = {
            2'b0,
            i_instr_compressed[10:7],
            i_instr_compressed[12],
            rs2_full,
            5'd2,
            3'b010,
            i_instr_compressed[11],
            4'b0000,
            OpcRvyA
          };
          default: ;
        endcase
      end
`endif
      imem_rvc_expand = {o_illegal, o_instr_expanded};
    end
  endfunction

  function automatic logic [ImemSidebandWidth-1:0] imem_make_sideband(input logic [31:0] word);
    logic [ImemSidebandWidth-1:0] sb;
    logic [32:0] expanded_lo, expanded_hi;
    logic compressed_control_lo;
    logic compressed_control_hi;
    logic native_fp_compute_lo;
    logic native_fp_compute_hi;
    logic allows_slot2_after_lo;
    logic allows_slot2_after_hi;
    logic slot2_start_valid_lo;
    logic slot2_start_valid_hi;
    begin
      sb = '0;
      sb[ImemSbIsCompressedLo] = (word[1:0] != 2'b11);
      sb[ImemSbIsCompressedHi] = (word[17:16] != 2'b11);
      compressed_control_lo = imem_compressed_control(word[15:0]);
      compressed_control_hi = imem_compressed_control(word[31:16]);
      sb[ImemSbNativeSerializeLo] = imem_native_serialize(word[15:0]);
      sb[ImemSbNativeSerializeHi] = imem_native_serialize(word[31:16]);
      native_fp_compute_lo = imem_native_fp_compute(word[6:0]) ||
          is_vector_mem(word[6:0], word[14:12]);
      native_fp_compute_hi = imem_native_fp_compute(word[22:16]) ||
          is_vector_mem(word[22:16], word[30:28]);
      sb[ImemSbIsControlLo] = compressed_control_lo || imem_native_control(word[6:0]);
      sb[ImemSbIsControlHi] = compressed_control_hi || imem_native_control(word[22:16]);
      sb[ImemSbCondBranchLo] = imem_cond_branch(word[15:0]);
      sb[ImemSbCondBranchHi] = imem_cond_branch(word[31:16]);
      // Static pairing excludes control flow. IF adds eligible transfers
      // using the prediction and queue position. Serializing instructions cannot pair.
      // CSR results are read at commit, while the CDB carries only the
      // write operand, so a slot-2 partner could bypass the CSR dispatch hold.
      // Native slot 1 pairs via NEXT_LO/NEXT_HI; FP compute can use slot 1.
      allows_slot2_after_lo = !sb[ImemSbIsControlLo] && !sb[ImemSbNativeSerializeLo];
      allows_slot2_after_hi = !sb[ImemSbIsControlHi] && !sb[ImemSbNativeSerializeHi];
      slot2_start_valid_lo =
          sb[ImemSbIsCompressedLo] ||
          !(sb[ImemSbNativeSerializeLo] || native_fp_compute_lo);
      slot2_start_valid_hi =
          sb[ImemSbIsCompressedHi] ||
          !(sb[ImemSbNativeSerializeHi] || native_fp_compute_hi);

      sb[ImemSbAllowsSlot2AfterLo] = allows_slot2_after_lo;
      sb[ImemSbAllowsSlot2AfterHi] = allows_slot2_after_hi;
      sb[ImemSbSlot2StartValidLo] = slot2_start_valid_lo;
      sb[ImemSbSlot2StartValidHi] = slot2_start_valid_hi;
      sb[ImemSbSlot2StartNonctrlLo] = slot2_start_valid_lo && !sb[ImemSbIsControlLo];
      sb[ImemSbSlot2StartNonctrlHi] = slot2_start_valid_hi && !sb[ImemSbIsControlHi];

      // Only a low-halfword RVC has slot 2 in the same word, allowing full
      // eligibility predecode. Other shapes still need the next word's size
      // and start-valid bits in the aligner.
      sb[ImemSbEvenLocalPairValid] =
          sb[ImemSbIsCompressedLo] && allows_slot2_after_lo && slot2_start_valid_hi;
      sb[ImemSbPairableNativeLo] = !sb[ImemSbIsCompressedLo] && allows_slot2_after_lo;
      sb[ImemSbPairableCompressedHi] = sb[ImemSbIsCompressedHi] && allows_slot2_after_hi;
      sb[ImemSbPairableNativeHi] = !sb[ImemSbIsCompressedHi] && allows_slot2_after_hi;
      sb[ImemSbRvcSourceHotLoLsb+:2] = 2'(imem_rvc_source_hot(word[15:0], word[11:7] == 5'd2));
      sb[ImemSbRvcSourceHotHiLsb+:2] = 2'(imem_rvc_source_hot(word[31:16], word[27:23] == 5'd2));
      sb[ImemSbRvcBits24To20LoLsb+:5] = imem_rvc_bits24_20(word[15:0], word[11:7] == 5'd2);
      sb[ImemSbRvcBits24To20HiLsb+:5] = imem_rvc_bits24_20(word[31:16], word[27:23] == 5'd2);
      sb[ImemSbRvcRs1RestLoLsb+:3] = imem_rvc_rs1_rest(word[15:0], word[11:7] == 5'd2);
      sb[ImemSbRvcRs1RestHiLsb+:3] = imem_rvc_rs1_rest(word[31:16], word[27:23] == 5'd2);
      expanded_lo = imem_rvc_expand(word[15:0]);
      expanded_hi = imem_rvc_expand(word[31:16]);
      sb[ImemSbRvcExtraLoLsb+:23] = {expanded_lo[32:25], expanded_lo[14:0]};
      sb[ImemSbRvcExtraHiLsb+:23] = {expanded_hi[32:25], expanded_hi[14:0]};
      sb[ImemSbIsIndirectLo] = imem_indirect_parcel(word[15:0]);
      sb[ImemSbIsIndirectHi] = imem_indirect_parcel(word[31:16]);
      imem_make_sideband = sb;
    end
  endfunction

  // ===========================================================================
  // Section 2: Instruction Operations
  // ===========================================================================
  // Every instruction operation, grouped by extension. The decoder passes one
  // of these to the ALU and the other execution units.

  // Explicit anchors (ROL = 76, ADDIW = 170) hold ROL..RORI and
  // SLLIW..RORIW at the ordinals projected_shift_controls decodes by bit
  // position (SLL..SRAI sit ahead of any folded member); alu.sv checks the
  // table in simulation and formal verification (alu_shift_hint). The
  // anchors are unsized, so they fit the hybrid build's width as well. Append
  // new members after the last member so none of the shift ordinals move.
  // Operations carry one enum member per operation across widths and CSR
  // source forms when width, sign or CSR operation travels in other fields
  // (scalar integer and FP loads and stores, LR/SC, AMO W/D pairs, CSR
  // reg/imm forms). Half-precision arithmetic, comparisons, classification,
  // sign injection, rounding and integer conversions (Zfh, and Zfa with Zfh)
  // use the _S members; FpHalfFmtBit tells the two formats apart. The
  // unsigned 8-bit base bounds payload width and keeps values >=128
  // nonnegative. The capability operations of an RVY build need a ninth bit.
`ifdef FROST_RVY
  localparam int unsigned InstrOpWidth = 9;
`else
  localparam int unsigned InstrOpWidth = 8;
`endif
  typedef enum bit [InstrOpWidth-1:0] {
    // base-ISA integer ops
    ADD,
    SUB,
    AND,
    OR,
    XOR,
    SLL,
    SRL,
    SRA,
    SLT,
    SLTU,
    ADDI,
    ANDI,
    ORI,
    XORI,
    SLTI,
    SLTIU,
    SLLI,
    SRLI,
    SRAI,
    // base-ISA upper-imm/jumps
    LUI,
    AUIPC,
    JAL,
    JALR,
    // base-ISA branches
    BEQ,
    BNE,
    BLT,
    BGE,
    BLTU,
    BGEU,
    // Scalar integer loads and stores (width/sign carried in funct3)
    LOAD,
    STORE,
    // M-extension for multiply/divide
    MUL,
    MULH,
    MULHSU,
    MULHU,
    DIV,
    DIVU,
    REM,
    REMU,
    // Fences (base ISA and Zifencei)
    FENCE,
    FENCE_I,
    // Zicsr extension (CSR op carried in funct3)
    CSR_REG,
    CSR_IMM,
    // Zba extension (address generation)
    SH1ADD,
    SH2ADD,
    SH3ADD,
    // Zbs extension (single-bit operations)
    BSET,
    BCLR,
    BINV,
    BEXT,
    BSETI,
    BCLRI,
    BINVI,
    BEXTI,
    // Zbb extension (basic bit manipulation)
    ANDN,
    ORN,
    XNOR,
    CLZ,
    CTZ,
    CPOP,
    MAX,
    MAXU,
    MIN,
    MINU,
    SEXT_B,
    SEXT_H,
    // Non-shift operations placed before ROL = 76 to preserve shift ordinals
    CLZW,                       // Zbb: count leading zeros in word
    CTZW,                       // Zbb: count trailing zeros in word
    CPOPW,                      // Zbb: population count of word
    PACKW,                      // Zbkb: pack halfwords into sext32 word (ZEXT.H alias at 64)
    MULW,                       // Multiply word (sext32 of low-32 product)
    DIVW,                       // Divide word signed (sext32 result)
    DIVUW,                      // Divide word unsigned (sext32 result)
    REMW,                       // Remainder word signed (sext32 result)
    REMUW,                      // Remainder word unsigned (sext32 result)
    ILLEGAL,                    // Illegal instruction trap marker
    // Zbb shifts/rotates (pinned at 76..78 for projected_shift_controls)
    ROL              = 76,
    ROR,
    RORI,
    ORC_B,
    REV8,
    // Zicond extension (conditional operations)
    CZERO_EQZ,
    CZERO_NEZ,
    // Zbkb extension (bit manipulation for crypto)
    PACK,
    PACKH,
    BREV8,
    SRET,                       // Return from supervisor-mode trap
    SFENCE_VMA,                 // Supervisor fence.vma with address and ASID filters
    // Zihintpause extension
    PAUSE,
    // Privileged instructions (trap handling)
    MRET,                       // Return from machine-mode trap
    WFI,                        // Wait for interrupt
    ECALL,                      // Environment call (system call)
    EBREAK,                     // Breakpoint exception
    // A extension atomics (W/D width carried in funct3 / mem_size)
    LR,                         // Load-reserved (word or doubleword)
    SC,                         // Store-conditional (word or doubleword)
    AMOSWAP,                    // Atomic swap
    AMOADD,                     // Atomic add
    AMOXOR,                     // Atomic XOR
    AMOAND,                     // Atomic AND
    AMOOR,                      // Atomic OR
    AMOMIN,                     // Atomic minimum (signed)
    AMOMAX,                     // Atomic maximum (signed)
    AMOMINU,                    // Atomic minimum (unsigned)
    AMOMAXU,                    // Atomic maximum (unsigned)
    // Scalar FP loads and stores (width carried in funct3)
    LOAD_FP,                    // Load floating-point scalar
    STORE_FP,                   // Store floating-point scalar
    // F extension (single-precision floating-point)
    FADD_S,                     // FP add
    FSUB_S,                     // FP subtract
    FMUL_S,                     // FP multiply
    FDIV_S,                     // FP divide
    FSQRT_S,                    // FP square root
    FMADD_S,                    // FP fused multiply-add
    FMSUB_S,                    // FP fused multiply-subtract
    FNMADD_S,                   // FP negated fused multiply-add
    FNMSUB_S,                   // FP negated fused multiply-subtract
    FSGNJ_S,                    // FP sign inject
    FSGNJN_S,                   // FP sign inject negated
    FSGNJX_S,                   // FP sign inject XOR
    FMIN_S,                     // FP minimum
    FMAX_S,                     // FP maximum
    FCVT_W_S,                   // FP to signed int
    FCVT_WU_S,                  // FP to unsigned int
    FCVT_S_W,                   // Signed int to FP
    FCVT_S_WU,                  // Unsigned int to FP
    FMV_X_W,                    // Move FP bits to int reg
    FMV_W_X,                    // Move int bits to FP reg
    FEQ_S,                      // FP equal
    FLT_S,                      // FP less than
    FLE_S,                      // FP less than or equal
    FCLASS_S,                   // FP classify
    // D extension (double-precision floating-point)
    FADD_D,                     // FP add (double)
    FSUB_D,                     // FP subtract (double)
    FMUL_D,                     // FP multiply (double)
    FDIV_D,                     // FP divide (double)
    FSQRT_D,                    // FP square root (double)
    FMADD_D,                    // FP fused multiply-add (double)
    FMSUB_D,                    // FP fused multiply-subtract (double)
    FNMADD_D,                   // FP negated fused multiply-add (double)
    FNMSUB_D,                   // FP negated fused multiply-subtract (double)
    FSGNJ_D,                    // FP sign inject (double)
    FSGNJN_D,                   // FP sign inject negated (double)
    FSGNJX_D,                   // FP sign inject XOR (double)
    FMIN_D,                     // FP minimum (double)
    FMAX_D,                     // FP maximum (double)
    FCVT_W_D,                   // FP to signed int (double)
    FCVT_WU_D,                  // FP to unsigned int (double)
    FCVT_D_W,                   // Signed int to FP (double)
    FCVT_D_WU,                  // Unsigned int to FP (double)
    FCVT_S_D,                   // Convert double to single
    FCVT_D_S,                   // Convert single to double
    FEQ_D,                      // FP equal (double)
    FLT_D,                      // FP less than (double)
    FLE_D,                      // FP less than or equal (double)
    FCLASS_D,                   // FP classify (double)
    // Fault, debug, carry-less multiply, CMO, and vector control/arith ops
    FETCH_FAULT,                // Fetch access-fault pseudo-op (cause 1)
    FETCH_PAGE_FAULT,           // Fetch page-fault pseudo-op (cause 12)
    DRET,                       // Return from Debug Mode
    CLMUL,                      // Zbc/Zbkc: low polynomial product
    CLMULH,                     // Zbc/Zbkc: high polynomial product
    CLMULR,                     // Zbc: reversed polynomial product
    CBO_ZERO,                   // Zicboz: zero the 64-byte block containing rs1
    // Zicbom: clean, flush or invalidate the 64-byte block containing rs1.
    // id_stage decodes cbo.inval as CBO_FLUSH while CBIE selects a flush, so
    // CBO_INVAL always means an invalidate.
    CBO_CLEAN,
    CBO_FLUSH,
    CBO_INVAL,
    VSETVLI,                    // V: set vl and vtype; AVL in rs1, vtype immediate
    VSETIVLI,                   // V: set vl and vtype; AVL and vtype immediates
    VSETVL,                     // V: set vl and vtype; AVL in rs1, vtype in rs2
    VARITH,                     // V: vector arithmetic with no scalar operand; the engine
                                // executes it after commit, INT_RS only completes it
    VARITH_X,                   // V: vector arithmetic with rs1 as its scalar operand, which
                                // INT_RS passes to the ROB for the engine
    VTOX,                       // V: vmv.x.s, vcpop.m, vfirst.m: executed off the ROB head
                                // once source writes drain; no reservation station
    // RV64I and B-extension word shifts/ops (pinned at 170 for projected_shift_controls)
    ADDIW            = 'sd170,  // Add immediate word (sext32 result)
    SLLIW,                      // Shift left logical immediate word
    SRLIW,                      // Shift right logical immediate word
    SRAIW,                      // Shift right arithmetic immediate word
    ADDW,                       // Add word
    SUBW,                       // Subtract word
    SLLW,                       // Shift left logical word
    SRLW,                       // Shift right logical word
    SRAW,                       // Shift right arithmetic word
    ADD_UW,                     // Zba: add unsigned word (zext32(rs1) + rs2)
    SH1ADD_UW,                  // Zba: shift-add unsigned word
    SH2ADD_UW,                  // Zba: shift-add unsigned word
    SH3ADD_UW,                  // Zba: shift-add unsigned word
    SLLI_UW,                    // Zba: shift-left immediate unsigned word (6-bit shamt)
    ROLW,                       // Zbb: rotate left word (sext32 result)
    RORW,                       // Zbb: rotate right word (sext32 result)
    RORIW,                      // Zbb: rotate right immediate word (5-bit shamt)
    // RV64 F/D conversions and moves.
    FCVT_L_S,                   // FP to signed 64-bit int (single)
    FCVT_LU_S,                  // FP to unsigned 64-bit int (single)
    FCVT_S_L,                   // Signed 64-bit int to FP (single)
    FCVT_S_LU,                  // Unsigned 64-bit int to FP (single)
    FCVT_L_D,                   // FP to signed 64-bit int (double)
    FCVT_LU_D,                  // FP to unsigned 64-bit int (double)
    FCVT_D_L,                   // Signed 64-bit int to FP (double)
    FCVT_D_LU,                  // Unsigned 64-bit int to FP (double)
    FMV_X_D,                    // Move double bits to int reg
    FMV_D_X,                    // Move int bits to double reg
    VLOAD,                      // V: every vector load form: translated at the ROB head once
                                // older vector work drains; no RS
    VSTORE,                     // V: the same forms of stores; as VLOAD
    // Half-precision moves and format conversions (loads/stores use LOAD_FP/STORE_FP).
    FMV_X_H,                    // Move half bits to int reg (sign-extended)
    FMV_H_X,                    // Move int bits to half reg (NaN-boxed)
    FCVT_S_H,                   // Convert half to single
    FCVT_H_S,                   // Convert single to half
    FCVT_D_H,                   // Convert half to double
    FCVT_H_D,                   // Convert double to half
    // Zfa; the D high-half moves need RV32.
    FLI_S,                      // Load one of 32 single-precision constants
    FLI_D,                      // Load one of 32 double-precision constants
    FMINM_S,                    // Minimum, NaN if either operand is NaN
    FMAXM_S,                    // Maximum, NaN if either operand is NaN
    FMINM_D,
    FMAXM_D,
    FROUND_S,                   // Round to integral value, no NX
    FROUNDNX_S,                 // Round to integral value, NX when inexact
    FROUND_D,
    FROUNDNX_D,
    FCVTMOD_W_D,                // Double to 32-bit int, modular (RTZ)
    FLEQ_S,                     // Quiet less than or equal
    FLTQ_S,                     // Quiet less than
    FLEQ_D,
    FLTQ_D,
    // Zimop MOP.R.n / MOP.RR.n: no extension redefines them, so each writes
    // zero to rd. It reads no register and selects no ALU result group.
    MOP,
    VARITH_F,                   // V: vector FP arithmetic with an f-register scalar operand,
                                // captured through FP_RS; the engine executes it after commit
    VTOF,                       // V: vfmv.f.s, executed off the ROB head once source writes
                                // drain; no reservation station
    VARITH_C,                   // Cryptographic element groups
    FLI_H,                      // Zfa: load one of 32 half-precision constants
    FCVT_S_BF16,                // Zfbfmin, exact widening
    FCVT_BF16_S,                // Zfbfmin, rounded narrowing
    // Zbkx (crossbar permutations): each element of rs2 selects an element of
    // rs1, and an index past the end of rs1 gives zero.
    XPERM4,                     // Permute nibbles
    XPERM8,                     // Permute bytes
    VARITH_M                    // Zvvm matrix multiply-accumulate
    // verilog_format: off (it would move the comma onto the directive)
`ifdef FROST_RVY
    ,
    // verilog_format: on
    // RVY capability operations, members of an RVY build only. Each of
    // the two groups is contiguous: rvy_is_alu_op and rvy_is_cu_op below
    // classify an operation by its ordinal, between the group's first and
    // last member. Add a member inside its group, never between the groups.
    // Address arithmetic, executed in the integer ALUs (int_alu_shim):
    YMV,                        // Copy a capability
    YADD,                       // Add rs2, or an immediate (use_imm), to the address
    YADDRW,                     // Replace the address with rs2
    YSH1ADD,                    // Add rs1 << n to the address of cs2
    YSH2ADD,
    YSH3ADD,
    YSH4ADD,
    YSH1ADD_UW,                 // Add zext(rs1[31:0]) << n to the address of cs2
    YSH2ADD_UW,
    YSH3ADD_UW,
    YSH4ADD_UW,
    // Inspection and manipulation, executed in the capability unit
    // (rvy_cap_unit, behind MUL_RS):
    YBASER,                     // Read the base
    YPERMR,                     // Read the permissions
    YTOPR,                      // Read the top, saturated
    YLENR,                      // Read the length, saturated
    YTAGR,                      // Read the capability tag
    YTYPER,                     // Read the capability type
    YHIR,                       // Read the metadata
    YEQ,                        // Compare every bit, tags included
    YSS,                        // Subset test
    YAMASK,                     // Representable alignment mask of a length
    YPERMC,                     // Clear permissions
    YHIW,                       // Write the metadata; clears the tag
    YBNDSW,                     // Set bounds, exact, by rs2 or an immediate (use_imm)
    YBNDSRW,                    // Set bounds, rounding
    YBLD,                       // Build a capability from a superset
    YSEALE,                     // Seal as a sentry
`ifdef FROST_RVY_HYBRID
    YMODER,                     // Zyhybrid: read the pointer mode
    YMODEW,                     // Zyhybrid: write the pointer mode
`endif
    YUNSEALS                    // Unseal with a superset authority
`endif
  } instr_op_e;

  // Instruction bit 26, the high bit of a scalar FP instruction's fmt field
  // (00 S, 01 D, 10 H), as an index into its I-immediate, bits 31:20. Dispatch
  // puts these bits in jalr_imm. fp_shim reads this one to select half
  // precision for an operation with an _S member.
  localparam int unsigned FpHalfFmtBit = 6;

  // The ordinal ranges of the two RVY groups, taken from the enum members
  // here at package scope. The functions below compare against these
  // constants because some tools do not resolve enum members inside package
  // functions.
`ifdef FROST_RVY
  localparam logic [InstrOpWidth-1:0] YOpAluFirst = YMV;
  localparam logic [InstrOpWidth-1:0] YOpAluLast  = YSH4ADD_UW;
  localparam logic [InstrOpWidth-1:0] YOpCuFirst  = YBASER;
  localparam logic [InstrOpWidth-1:0] YOpCuLast   = YUNSEALS;
`endif

  function automatic logic rvy_is_alu_op(input logic [InstrOpWidth-1:0] op);
`ifdef FROST_RVY
    rvy_is_alu_op = (op >= YOpAluFirst) && (op <= YOpAluLast);
`else
    rvy_is_alu_op = 1'b0;
`endif
  endfunction

  function automatic logic rvy_is_cu_op(input logic [InstrOpWidth-1:0] op);
`ifdef FROST_RVY
    rvy_is_cu_op = (op >= YOpCuFirst) && (op <= YOpCuLast);
`else
    rvy_is_cu_op = 1'b0;
`endif
  endfunction

  // Barrel-shifter controls decoded from operation bits:
  // {full_left, full_rotate, full_arithmetic, word_left, word_rotate,
  //  word_arithmetic, immediate_amount}.
  // Each bit is valid only for the shift/rotate operations that consume it.
  // alu.sv checks the encoding. INT issue port 2 uses immediate_amount,
  // rather than use_imm, to capture the shift amount.
  function automatic logic [6:0] projected_shift_controls(input instr_op_e op_bits);
    projected_shift_controls[6] = !op_bits[1] && (op_bits[0] ^ (op_bits[4] || op_bits[6]));
    projected_shift_controls[5] = op_bits[6];
    projected_shift_controls[4] = op_bits[1] && (op_bits[0] || op_bits[4]);
    projected_shift_controls[3] = !op_bits[2] && (op_bits[0] ~^ op_bits[1]);
    projected_shift_controls[2] = op_bits[3] && op_bits[4];
    projected_shift_controls[1] = (!op_bits[3] && op_bits[1]) || (op_bits[2] && op_bits[0]);
    projected_shift_controls[0] = (op_bits[3] && op_bits[1]) ||
        (op_bits[7] ? (op_bits[3] && op_bits[2]) : !op_bits[2]);
  endfunction

  // ===========================================================================
  // Section 3: CSR Definitions
  // ===========================================================================
  // Control and Status Register addresses, bit positions, and cause codes.
  // Includes Zicsr instruction encodings and M/S/U-mode trap support.

  // CSR instruction funct3 encoding
  typedef enum bit [2:0] {
    CSR_RW  = 3'b001,  // CSRRW  - read/write
    CSR_RS  = 3'b010,  // CSRRS  - read/set bits
    CSR_RC  = 3'b011,  // CSRRC  - read/clear bits
    CSR_RWI = 3'b101,  // CSRRWI - read/write immediate
    CSR_RSI = 3'b110,  // CSRRSI - read/set bits immediate
    CSR_RCI = 3'b111   // CSRRCI - read/clear bits immediate
  } csr_op_e;

  // Zicntr counters use one 64-bit CSR each. ROB allocation rejects RV32
  // high-half addresses.
  localparam bit [11:0] CsrCycle = 12'hC00;  // Cycle counter
  localparam bit [11:0] CsrTime = 12'hC01;  // Timer (mtime)
  localparam bit [11:0] CsrInstret = 12'hC02;  // Instructions retired
  localparam bit [11:0] CsrHpmcounter3 = 12'hC03;  // Retired branches
  localparam bit [11:0] CsrHpmcounter4 = 12'hC04;  // Branch mispredictions
  localparam bit [11:0] CsrHpmcounter5 = 12'hC05;  // ITLB misses
  localparam bit [11:0] CsrHpmcounter6 = 12'hC06;  // DMMU walk requests
  localparam bit [11:0] CsrHpmcounter7 = 12'hC07;  // L1D permission misses
  localparam bit [11:0] CsrHpmcounter8 = 12'hC08;  // Store-queue full stall cycles
  localparam bit [11:0] CsrHpmcounter9 = 12'hC09;  // Cycles, mode-filtered
  localparam bit [11:0] CsrHpmcounter10 = 12'hC0A;  // Instructions retired, mode-filtered
  localparam bit [11:0] CsrCycleH = 12'hC80;  // cycleh (RV32 only)
  localparam bit [11:0] CsrTimeH = 12'hC81;  // timeh (RV32 only)
  localparam bit [11:0] CsrInstretH = 12'hC82;  // instreth (RV32 only)

  // Machine-mode counter CSRs (aliases for the same physical counters)
  localparam bit [11:0] CsrMcycle = 12'hB00;  // mcycle
  localparam bit [11:0] CsrMcycleH = 12'hB80;  // mcycleh (RV32 only)
  localparam bit [11:0] CsrMinstret = 12'hB02;  // minstret
  localparam bit [11:0] CsrMinstretH = 12'hB82;  // minstreth (RV32 only)
  localparam bit [11:0] CsrMhpmcounter3 = 12'hB03;  // mhpmcounter3
  localparam bit [11:0] CsrMhpmcounter4 = 12'hB04;  // mhpmcounter4
  localparam bit [11:0] CsrMhpmcounter5 = 12'hB05;  // mhpmcounter5
  localparam bit [11:0] CsrMhpmcounter6 = 12'hB06;  // mhpmcounter6
  localparam bit [11:0] CsrMhpmcounter7 = 12'hB07;  // mhpmcounter7
  localparam bit [11:0] CsrMhpmcounter8 = 12'hB08;  // mhpmcounter8
  localparam bit [11:0] CsrMhpmevent3 = 12'h323;  // mhpmevent3
  localparam bit [11:0] CsrMhpmevent4 = 12'h324;  // mhpmevent4
  localparam bit [11:0] CsrMhpmevent5 = 12'h325;  // mhpmevent5
  localparam bit [11:0] CsrMhpmevent6 = 12'h326;  // mhpmevent6
  localparam bit [11:0] CsrMhpmevent7 = 12'h327;  // mhpmevent7
  localparam bit [11:0] CsrMhpmevent8 = 12'h328;  // mhpmevent8
  localparam bit [11:0] CsrMhpmcounter9 = 12'hB09;  // mhpmcounter9
  localparam bit [11:0] CsrMhpmcounter10 = 12'hB0A;  // mhpmcounter10
  localparam bit [11:0] CsrMhpmevent9 = 12'h329;  // mhpmevent9
  localparam bit [11:0] CsrMhpmevent10 = 12'h32A;  // mhpmevent10
  // Sscofpmf: scountovf shadows mhpmevent3..31.OF (read-only, S-level).
  localparam bit [11:0] CsrScountovf = 12'hDA0;
  // Sscofpmf mhpmevent fields. VSINH (59) and VUINH (58) are read-only zero
  // without the H extension; 57:56 are WPRI; 55:0 select the event.
  localparam int unsigned MhpmeventOfBit = 63;
  localparam int unsigned MhpmeventMinhBit = 62;
  localparam int unsigned MhpmeventSinhBit = 61;
  localparam int unsigned MhpmeventUinhBit = 60;
  localparam int unsigned MhpmeventSelectBits = 56;
  // With PERF_COUNTERS, an event field of MhpmeventPerfBase + i selects
  // profiling counter i's per-cycle event on any of mhpmcounter3..10
  // (cpu_ooo/perf/README.md, "Profiling events on the HPM counters"). Only
  // events that add 0 or 1 per cycle are selectable: bit i of
  // PerfHpmEventSelectable. Reserved and always-zero indices, the occupancy
  // and miss-cycle sums (67-73, 119, 120, 131) and the L1D access, hit and
  // hit-under-miss counts (110, 111, 122), which can add 2 or 3 per cycle,
  // are not, nor are the L2 write-back and DMA counters (134-140); their
  // codes select zero like any other unsupported value.
  localparam int unsigned MhpmeventPerfBase = 32'h100;
  localparam logic [255:0] PerfHpmEventSelectable = 256'h7f27f3efff5fff0079ff3ffffffffcfff;
  // Implemented HPM counters 3..HpmCounterLast; counter-enable and inhibit
  // masks are HpmCounterLast+1 bits wide.
  localparam int unsigned HpmCounterLast = 10;
  localparam int unsigned CounterMaskBits = HpmCounterLast + 1;

  // Machine-mode CSR addresses (for trap/interrupt handling)
  localparam bit [11:0] CsrMstatus = 12'h300;  // Machine status register
  localparam bit [11:0] CsrMisa = 12'h301;  // Machine ISA register (writes ignored)
  localparam bit [11:0] CsrMedeleg = 12'h302;  // Machine exception delegation
  localparam bit [11:0] CsrMideleg = 12'h303;  // Machine interrupt delegation
  localparam bit [11:0] CsrMie = 12'h304;  // Machine interrupt enable
  localparam bit [11:0] CsrMtvec = 12'h305;  // Machine trap vector base
  localparam bit [11:0] CsrMcounteren = 12'h306;  // S/U counter enable (CY/TM/IR/HPM3..10)
  // mcountinhibit.CY/IR and HPM3..10 inhibit their counters; TM and bits 31:11 read zero.
  // OpenSBI probes this v1.11 CSR before using v1.12 menvcfg to enable Sstc.
  localparam bit [11:0] CsrMcountinhibit = 12'h320;
  localparam bit [11:0] CsrMenvcfg = 12'h30A;  // Machine environment configuration
  // menvcfg.STCE (bit 63, Sstc): S-mode stimecmp enable. WARL {0,1}.
  localparam int unsigned MenvcfgStceBit = 63;
  // FIOM (bit 0 of menvcfg and senvcfg): WARL {0,1}, required writable
  // because satp can leave Bare. Stored only: FENCE ignores its predecessor
  // and successor bits, so it already treats I/O like memory, and atomics to
  // devices fault.
  localparam int unsigned EnvcfgFiomBit = 0;
  // CBZE (bit 7 of menvcfg and senvcfg, Zicboz): WARL {0,1}. cbo.zero is
  // legal in M, in S with menvcfg.CBZE, and in U with both bits set.
  localparam int unsigned EnvcfgCbzeBit = 7;
  // Zicboz cache-block size in bytes: one L2 line, two L1D sectors.
  localparam int unsigned CboZeroBlockBytes = 64;
  // Zicbom (menvcfg and senvcfg). CBIE (bits 5:4) is WARL {00, 01, 11}: 00
  // makes cbo.inval illegal below the CSR's level, 01 executes it as a flush
  // and 11 as an invalidate. A write of the reserved 10 stores 00, as Spike
  // does. CBCFE (bit 6) enables cbo.clean and cbo.flush below M.
  localparam int unsigned EnvcfgCbieLsb = 4;
  localparam int unsigned EnvcfgCbcfeBit = 6;
  localparam bit [1:0] EnvcfgCbieIllegal = 2'b00;
  localparam bit [1:0] EnvcfgCbieFlush = 2'b01;
  localparam bit [1:0] EnvcfgCbieInval = 2'b11;
  // Zicbom cache-block size in bytes: the Zicboz block, one L2 line.
  localparam int unsigned CboMgmtBlockBytes = CboZeroBlockBytes;
  // A Zicbom operation's kind: the low bits of its funct12.
  typedef enum logic [1:0] {
    CMO_INVAL = 2'b00,
    CMO_CLEAN = 2'b01,
    CMO_FLUSH = 2'b10
  } cmo_kind_e;
  // menvcfg.PBMTE (bit 62, Svpbmt): WARL {0,1}. csr_file exports it to the
  // page-table walker, which accepts a nonzero PTE PBMT field only while it
  // is set (see ptw.sv and "Svpbmt" below).
  localparam int unsigned MenvcfgPbmteBit = 62;
  // senvcfg.PMM (bits 33:32, Ssnpm): pointer masking for U-mode. WARL
  // {00, 10, 11}: 00 off, 10 PMLEN=7, 11 PMLEN=16 (while SsnpmPmlen16 below
  // holds). A write of the reserved 01, or of an unsupported PMLEN, keeps the
  // old value, as the Sail model does. See "Pointer masking" below.
  localparam int unsigned EnvcfgPmmLsb = 32;
  localparam bit [1:0] EnvcfgPmmOff = 2'b00;
  localparam bit [1:0] EnvcfgPmmPmlen7 = 2'b10;
  localparam bit [1:0] EnvcfgPmmPmlen16 = 2'b11;
  localparam bit [11:0] CsrMscratch = 12'h340;  // Machine scratch register
  localparam bit [11:0] CsrMepc = 12'h341;  // Machine exception PC
  localparam bit [11:0] CsrMcause = 12'h342;  // Machine trap cause
  localparam bit [11:0] CsrMtval = 12'h343;  // Machine trap value
  localparam bit [11:0] CsrMiselect = 12'h350;  // Machine indirect select
  localparam bit [11:0] CsrMireg = 12'h351;  // Machine indirect register
  localparam bit [11:0] CsrMtopei = 12'h35C;  // Machine top external interrupt
  localparam bit [11:0] CsrMtopi = 12'hFB0;  // Machine top interrupt (read-only)
  localparam bit [11:0] CsrMvien = 12'h308;  // Virtual interrupt enables (read-only zero)
  localparam bit [11:0] CsrMvip = 12'h309;  // Virtual interrupt pending aliases
  localparam bit [11:0] CsrSiselect = 12'h150;  // Supervisor indirect select
  localparam bit [11:0] CsrSireg = 12'h151;  // Supervisor indirect register
  localparam bit [11:0] CsrStopei = 12'h15C;  // Supervisor top external interrupt
  localparam bit [11:0] CsrStopi = 12'hDB0;  // Supervisor top interrupt (read-only)
  localparam bit [11:0] CsrMip = 12'h344;  // Machine interrupt pending

  // Supervisor-mode CSR addresses. sstatus/sie/sip are
  // restricted views of the mstatus/mie/mip storage (mideleg gates the
  // sie/sip visibility); the rest are dedicated registers.
  localparam bit [11:0] CsrSstatus = 12'h100;  // Supervisor status (mstatus view)
  localparam bit [11:0] CsrSie = 12'h104;  // Supervisor interrupt enable (mie view)
  localparam bit [11:0] CsrStvec = 12'h105;  // Supervisor trap vector base
  localparam bit [11:0] CsrScounteren = 12'h106;  // U-mode counter enable below S
  // Smstateen/Ssstateen v1.0, RV64 without H.
  localparam bit [11:0] CsrMstateen0 = 12'h30C;
  localparam bit [11:0] CsrMstateen1 = 12'h30D;
  localparam bit [11:0] CsrMstateen2 = 12'h30E;
  localparam bit [11:0] CsrMstateen3 = 12'h30F;
  localparam bit [11:0] CsrSstateen0 = 12'h10C;
  localparam bit [11:0] CsrSstateen1 = 12'h10D;
  localparam bit [11:0] CsrSstateen2 = 12'h10E;
  localparam bit [11:0] CsrSstateen3 = 12'h10F;
  // SE0, ENVCFG, CSRIND, AIA and IMSIC; other bits are read-only zero.
  localparam bit [63:0] Mstateen0Mask = 64'hDC00_0000_0000_0000;
  localparam bit [63:0] MstateenMask = 64'h8000_0000_0000_0000;

  localparam bit [11:0] CsrSenvcfg = 12'h10A;  // Supervisor environment configuration
  localparam bit [11:0] CsrSscratch = 12'h140;  // Supervisor scratch register
  localparam bit [11:0] CsrSepc = 12'h141;  // Supervisor exception PC
  localparam bit [11:0] CsrScause = 12'h142;  // Supervisor trap cause
  localparam bit [11:0] CsrStval = 12'h143;  // Supervisor trap value
  localparam bit [11:0] CsrSip = 12'h144;  // Supervisor interrupt pending (mip view)
  localparam bit [11:0] CsrStimecmp = 12'h14D;  // Supervisor timer compare (Sstc)
  localparam bit [11:0] CsrSatp = 12'h180;  // Supervisor address translation and protection
  // Machine information CSRs (read-only)
  localparam bit [11:0] CsrMhartid = 12'hF14;  // Hardware thread ID (always 0 for single-core)
  // Debug CSRs (RISC-V Debug Spec 0.13.2) require Debug Mode; the ROB rejects
  // other accesses at allocation. Custom ddata exposes the debug module's
  // {data1, data0} through one CSR (hartinfo dataaccess=0, dataaddr=0x7B4).
  localparam bit [11:0] CsrDcsr = 12'h7B0;
  localparam bit [11:0] CsrDpc = 12'h7B1;
  localparam bit [11:0] CsrDscratch0 = 12'h7B2;
  localparam bit [11:0] CsrDscratch1 = 12'h7B3;
  localparam bit [11:0] CsrDdata = 12'h7B4;
  // RVY CSRs (riscv-cheri CHERI_CSR.csv); they exist only with RVY. The
  // thread identifier capabilities, one per privilege level:
  localparam bit [11:0] CsrUtidc = 12'h07F;
  localparam bit [11:0] CsrStidc = 12'h17F;
  localparam bit [11:0] CsrMtidc = 12'h37F;
  // The debug root capability and its selector. They require Debug Mode, as
  // the other debug CSRs do. Only the Root Executable capability is exposed,
  // so the selector is read-only zero.
  localparam bit [11:0] CsrDrootcsel = 12'h7BD;
  localparam bit [11:0] CsrDrootc = 12'h7BE;
  // Zyhybrid (riscv-hybrid-integration.adoc, CHERI_CSR.csv): the default
  // data capability ddc, which authorises data accesses in Integer Pointer
  // Mode, and dddc, where Debug Mode entry saves it. They exist only in the
  // hybrid build, ddc at every privilege and dddc in Debug Mode.
  localparam bit [11:0] CsrDdc = 12'h03F;
  localparam bit [11:0] CsrDddc = 12'h7BF;
  // menvcfg.Y and senvcfg.Y (bit 9, riscv-cheri img/menvcfgmodereg.edn and
  // img/senvcfgreg.edn): RVY is enabled below the CSR's level. Read-only one
  // with RVY, which has no integer-pointer mode to fall back to; read-only
  // zero without it.
  localparam int unsigned EnvcfgYBit = 9;
  // The TIDC bit (bit 3) of mstateen0 and sstateen0 (riscv-cheri
  // riscv-priv-integration.adoc, "Smstateen Integration" and "Ssstateen
  // Integration"): below M, stidc and utidc need mstateen0.TIDC, and in
  // U-mode utidc also needs sstateen0.TIDC. Writable with RVY; read-only
  // zero without it.
  localparam int unsigned StateenTidcBit = 3;

  // Whether a CSR access needs the system-register permission (ASR) of the
  // PCC, with RVY (riscv-unpriv-integration.adoc, "ASR-permission"): every
  // access to a privileged CSR, which is one whose address names a privilege
  // level above U (bits 9:8), and a write to a thread identifier CSR at any
  // level. Unprivileged CSRs (FP state, vector state, the user counters)
  // need none. Debug Mode grants the permission (debug-integration.adoc);
  // the caller applies that.
  function automatic logic rvy_csr_needs_asr(input logic [11:0] addr, input logic write_intent);
    unique case (addr)
      CsrMtidc, CsrStidc, CsrUtidc: rvy_csr_needs_asr = write_intent;
      default: rvy_csr_needs_asr = (addr[9:8] != 2'b00);
    endcase
  endfunction
  // dcsr fields. xdebugver=4 (0.13); stepie/stopcount/stoptime hardwired 0;
  // mprven hardwired 1 (MPRV keeps its M-mode meaning in Debug Mode).
  localparam int unsigned DcsrEbreakMBit = 15;
  localparam int unsigned DcsrEbreakSBit = 13;
  localparam int unsigned DcsrEbreakUBit = 12;
  localparam int unsigned DcsrCauseLo = 6;  // [8:6]
  localparam int unsigned DcsrStepBit = 2;
  localparam int unsigned DcsrPrvLo = 0;  // [1:0]
  // dcsr.cause values (spec priority for coinciding causes: ebreak > haltreq > step).
  localparam bit [2:0] DcsrCauseEbreak = 3'd1;
  localparam bit [2:0] DcsrCauseHaltreq = 3'd3;
  localparam bit [2:0] DcsrCauseStep = 3'd4;
  // Custom machine CSRs for Tomasulo performance profiling
  localparam bit [11:0] CsrMperfSel = 12'h7C0;  // Profiling counter selector
  // Profiling control: bit 0 captures; bit 1 selects the preceding cache snapshot.
  localparam bit [11:0] CsrMperfCtl = 12'h7C1;
  localparam bit [11:0] CsrMperfData = 12'hFC0;  // Selected counter low 32 bits
  localparam bit [11:0] CsrMperfDataH = 12'hFC1;  // Selected counter high 32 bits
  localparam bit [11:0] CsrMperfCount = 12'hFC2;  // Number of profiling counters

  // F extension: Floating-point CSRs
  localparam bit [11:0] CsrFflags = 12'h001;  // FP exception flags (NV, DZ, OF, UF, NX)
  localparam bit [11:0] CsrFrm = 12'h002;  // FP rounding mode
  localparam bit [11:0] CsrFcsr = 12'h003;  // FP control/status (frm[7:5] + fflags[4:0])

  // V extension: vector CSRs (present only in builds with the vector unit)
  localparam bit [11:0] CsrVstart = 12'h008;  // First element to execute
  localparam bit [11:0] CsrVxsat = 12'h009;  // Fixed-point saturation flag
  localparam bit [11:0] CsrVxrm = 12'h00A;  // Fixed-point rounding mode
  localparam bit [11:0] CsrVcsr = 12'h00F;  // vxrm[2:1] + vxsat[0]
  localparam bit [11:0] CsrVl = 12'hC20;  // Vector length (read-only)
  localparam bit [11:0] CsrVtype = 12'hC21;  // Vector type (read-only)
  localparam bit [11:0] CsrVlenb = 12'hC22;  // VLEN/8 (read-only)

  // F extension: Rounding modes
  typedef enum bit [2:0] {
    FRM_RNE = 3'b000,  // Round to Nearest, ties to Even
    FRM_RTZ = 3'b001,  // Round towards Zero
    FRM_RDN = 3'b010,  // Round Down (towards -inf)
    FRM_RUP = 3'b011,  // Round Up (towards +inf)
    FRM_RMM = 3'b100,  // Round to Nearest, ties to Max Magnitude
    FRM_DYN = 3'b111   // Dynamic (use frm CSR)
  } fp_rounding_mode_e;

  // F extension: Exception flags (sticky, accumulated in fflags CSR)
  typedef struct packed {
    logic nv;  // [4] Invalid operation (e.g., sqrt(-1), 0/0, inf-inf)
    logic dz;  // [3] Divide by zero
    logic of;  // [2] Overflow (result too large for format)
    logic uf;  // [1] Underflow (tiny and inexact)
    logic nx;  // [0] Inexact result
  } fp_flags_t;

  // IEEE 754 special values
  localparam bit [31:0] FpPosZero = 32'h0000_0000;  // +0.0
  localparam bit [31:0] FpNegZero = 32'h8000_0000;  // -0.0
  localparam bit [31:0] FpPosInf = 32'h7F80_0000;  // +infinity
  localparam bit [31:0] FpNegInf = 32'hFF80_0000;  // -infinity
  localparam bit [31:0] FpCanonicalNan = 32'h7FC0_0000;  // Canonical quiet NaN (single)
  localparam bit [63:0] FpCanonicalNan64 = 64'h7FF8_0000_0000_0000;  // Canonical quiet NaN (double)

  // IEEE 754 rounding decision: returns 1 if the mantissa should be incremented.
  function automatic logic fp_compute_round_up(input logic [2:0] rounding_mode, input logic guard,
                                               input logic round_bit, input logic sticky,
                                               input logic lsb, input logic sign);
    case (rounding_mode)
      3'b000:  fp_compute_round_up = guard & (round_bit | sticky | lsb);  // RNE
      3'b001:  fp_compute_round_up = 1'b0;  // RTZ
      3'b010:  fp_compute_round_up = sign & (guard | round_bit | sticky);  // RDN
      3'b011:  fp_compute_round_up = ~sign & (guard | round_bit | sticky);  // RUP
      3'b100:  fp_compute_round_up = guard;  // RMM
      default: fp_compute_round_up = guard & (round_bit | sticky | lsb);
    endcase
  endfunction

  // Tininess after rounding (IEEE 754-2008 section 7.5, the RISC-V choice): a
  // nonzero result is tiny when rounding it to full precision with an
  // unbounded exponent leaves it below the minimum normal. The caller passes
  // the normalized value before the subnormal shift: exp_le_zero and
  // exp_is_zero describe its biased exponent (1 is the minimum normal), and
  // guard, round_bit and sticky are its full-precision rounding bits. Only an
  // all-ones mantissa at exponent 0 can round up to the minimum normal.
  function automatic logic fp_is_tiny(input logic exp_le_zero, input logic exp_is_zero,
                                      input logic mant_all_ones, input logic [2:0] rounding_mode,
                                      input logic guard, input logic round_bit, input logic sticky,
                                      input logic sign);
    fp_is_tiny = exp_le_zero && !(exp_is_zero && mant_all_ones && fp_compute_round_up(
                                  rounding_mode, guard, round_bit, sticky, 1'b1, sign));
  endfunction

  // mstatus bit positions (low word)
  localparam int unsigned MstatusSieBit = 1;  // Supervisor Interrupt Enable
  localparam int unsigned MstatusMieBit = 3;  // Machine Interrupt Enable
  localparam int unsigned MstatusSpieBit = 5;  // Supervisor Previous Interrupt Enable
  localparam int unsigned MstatusMpieBit = 7;  // Machine Previous Interrupt Enable
  localparam int unsigned MstatusSppBit = 8;  // Supervisor Previous Privilege (1 bit: U/S)
  // mstatus.VS occupies [10:9] and mstatus.FS [14:13].
  localparam int unsigned MstatusVsLo = 9;
  // mstatus.MPP occupies [12:11]; mstatus.MPRV is bit 17.
  localparam int unsigned MstatusMppLo = 11;
  localparam int unsigned MstatusMprvBit = 17;
  // Translation-permission and trap-virtualization fields.
  localparam int unsigned MstatusSumBit = 18;  // permit Supervisor User Memory access
  localparam int unsigned MstatusMxrBit = 19;  // Make eXecutable Readable
  localparam int unsigned MstatusTvmBit = 20;  // Trap Virtual Memory (satp/sfence.vma in S)
  localparam int unsigned MstatusTwBit = 21;  // Timeout Wait (WFI below M)
  localparam int unsigned MstatusTsrBit = 22;  // Trap SRET (sret in S)

  // Privilege modes (RISC-V encoding). FROST implements M, S, and U.
  localparam logic [1:0] PrivU = 2'b00;
  localparam logic [1:0] PrivS = 2'b01;
  localparam logic [1:0] PrivM = 2'b11;

  // mie/mip bit positions
  localparam int unsigned MieSsiBit = 1;  // Supervisor Software Interrupt
  localparam int unsigned MieMsiBit = 3;  // Machine Software Interrupt
  localparam int unsigned MieStiBit = 5;  // Supervisor Timer Interrupt
  localparam int unsigned MieMtiBit = 7;  // Machine Timer Interrupt
  localparam int unsigned MieSeiBit = 9;  // Supervisor External Interrupt
  localparam int unsigned MieMeiBit = 11;  // Machine External Interrupt
  localparam int unsigned MieLcofBit = 13;  // Local Counter Overflow Interrupt (Sscofpmf)

  // Exception cause codes (mcause values when the interrupt bit is clear),
  // XLEN-wide.
  localparam bit [XLEN-1:0] ExcInstrAccessFault = XLEN'(1);
  localparam bit [XLEN-1:0] ExcIllegalInstr = XLEN'(2);
  localparam bit [XLEN-1:0] ExcBreakpoint = XLEN'(3);
  localparam bit [XLEN-1:0] ExcLoadAddrMisalign = XLEN'(4);
  localparam bit [XLEN-1:0] ExcLoadAccessFault = XLEN'(5);
  localparam bit [XLEN-1:0] ExcStoreAddrMisalign = XLEN'(6);
  localparam bit [XLEN-1:0] ExcStoreAccessFault = XLEN'(7);
  localparam bit [XLEN-1:0] ExcEcallUmode = XLEN'(8);
  localparam bit [XLEN-1:0] ExcEcallSmode = XLEN'(9);
  localparam bit [XLEN-1:0] ExcEcallMmode = XLEN'(11);
  // Sv39 page faults, all delegable (MedelegMask bits 12, 13, and 15).
  localparam bit [XLEN-1:0] ExcInstrPageFault = XLEN'(12);
  localparam bit [XLEN-1:0] ExcLoadPageFault = XLEN'(13);
  localparam bit [XLEN-1:0] ExcStorePageFault = XLEN'(15);
  // Internal DMA-coherence replay: restart an unretired load at its PC after
  // an external write to its line. trap_unit changes no CSR or privilege
  // state; this custom-use cause is never architecturally visible.
  localparam bit [XLEN-1:0] ExcMemReplay = XLEN'(24);
  // RVY causes (riscv-cheri attributes.adoc, cheri_excep_cause_*), raised
  // only with RVY: the CHERI instruction, load and store/AMO access faults of
  // a failed PCC or authority check, the load capability fault of Svyrg and
  // the store/AMO page fault of a capability store that its page refuses.
  localparam bit [XLEN-1:0] ExcCheriInstrFault = XLEN'(32);
  localparam bit [XLEN-1:0] ExcCheriLoadFault = XLEN'(33);
  localparam bit [XLEN-1:0] ExcCheriStoreFault = XLEN'(34);
  localparam bit [XLEN-1:0] ExcCheriPteLoadFault = XLEN'(35);
  localparam bit [XLEN-1:0] ExcCheriPteStoreFault = XLEN'(36);

  // medeleg implemented-bit mask (WARL): causes 0-9, 12, 13, and 15 are
  // delegable. Cause 11 (ecall from M) is read-only zero per the privileged
  // spec, and FROST raises no architectural cause 10, 14, or 16 and above.
  localparam bit [XLEN-1:0] MedelegMask = XLEN'(64'h0000_B3FF);
  // mideleg implemented-bit mask (WARL): the supervisor interrupt classes
  // (SSI/STI/SEI) and the local counter-overflow interrupt (LCOFI). The
  // machine classes are read-only zero per the spec.
  localparam bit [XLEN-1:0] MidelegMask =
      XLEN'((64'h1 << MieSsiBit) | (64'h1 << MieStiBit) | (64'h1 << MieSeiBit) |
            (64'h1 << MieLcofBit));

  // Interrupt causes include mcause[XLEN-1]. Compare at full width; a
  // 32-bit slice loses the interrupt bit on RV64.
  localparam bit [XLEN-1:0] IntSupervisorSoftware = {1'b1, {(XLEN - 4) {1'b0}}, 3'd1};
  localparam bit [XLEN-1:0] IntMachineSoftware = {1'b1, {(XLEN - 4) {1'b0}}, 3'd3};
  localparam bit [XLEN-1:0] IntSupervisorTimer = {1'b1, {(XLEN - 4) {1'b0}}, 3'd5};
  localparam bit [XLEN-1:0] IntMachineTimer = {1'b1, {(XLEN - 4) {1'b0}}, 3'd7};
  localparam bit [XLEN-1:0] IntSupervisorExternal = {1'b1, {(XLEN - 5) {1'b0}}, 4'd9};
  localparam bit [XLEN-1:0] IntMachineExternal = {1'b1, {(XLEN - 5) {1'b0}}, 4'd11};
  localparam bit [XLEN-1:0] IntLocalCounterOverflow = {1'b1, {(XLEN - 5) {1'b0}}, 4'd13};

  // ===========================================================================
  // Section 4: Control Enumerations
  // ===========================================================================
  // Branch condition encoding for resolution.

  typedef enum bit [2:0] {
    BREQ,
    BRNE,
    BRLT,
    BRGE,
    BRLTU,
    BRGEU,
    JUMP,
    NULL
  } branch_taken_op_e;

  // ===========================================================================
  // Section 5: Instruction Format
  // ===========================================================================
  // Packed struct matching the RISC-V R-type instruction format.
  // Other formats (I, S, B, U, J) reuse the same fields differently.

  typedef struct packed {
    logic [6:0] funct7;        // Operation variant
    logic [4:0] source_reg_2;  // Second source register (rs2)
    logic [4:0] source_reg_1;  // First source register (rs1)
    logic [2:0] funct3;        // Operation class
    logic [4:0] dest_reg;      // Destination register (rd)
    logic [6:0] opcode;        // Primary opcode
  } instr_t;

  localparam bit [31:0] NOP = 32'h0000_0013;  // addi x0, x0, 0

  // Static CPU integration configuration. Define settings on the compiler
  // command line or in FROST_CPU_CONFIG (a quoted include-file path). All
  // users of riscv_pkg in one build share this configuration. FROST's SoC
  // uses the defaults; an independent SoC supplies its own map.
  // FROST_CPU_CONFIG is included at the top of the package.
`ifndef FROST_DDR_CAPACITY_LOG2_BYTES
  `define FROST_DDR_CAPACITY_LOG2_BYTES 30
`endif
`ifndef FROST_PMA_CACHED_BASE
  `define FROST_PMA_CACHED_BASE 64'h0000_0000_8000_0000
`endif
`ifndef FROST_PMA_UNCACHED_BASE
  `define FROST_PMA_UNCACHED_BASE 64'd0
`endif
`ifndef FROST_PMA_UNCACHED_BYTES
  `define FROST_PMA_UNCACHED_BYTES 64'd262144
`endif
`ifndef FROST_PMA_UNCACHED_EXEC_BYTES
  `define FROST_PMA_UNCACHED_EXEC_BYTES 64'd131072
`endif
`ifndef FROST_PMA_DEVICE0_BASE
  `define FROST_PMA_DEVICE0_BASE 64'h0000_0000_4000_0000
`endif
`ifndef FROST_PMA_DEVICE0_BYTES
  `define FROST_PMA_DEVICE0_BYTES 64'h0000_0000_0003_1000
`endif
`ifndef FROST_PMA_DEVICE1_BASE
  `define FROST_PMA_DEVICE1_BASE 64'h0000_0000_4400_0000
`endif
`ifndef FROST_PMA_DEVICE1_BYTES
  `define FROST_PMA_DEVICE1_BYTES 64'h0000_0000_0040_0000
`endif
`ifndef FROST_PMA_DEVICE2_BASE
  `define FROST_PMA_DEVICE2_BASE 64'h0000_0000_4800_0000
`endif
`ifndef FROST_PMA_DEVICE2_BYTES
  `define FROST_PMA_DEVICE2_BYTES 64'h0000_0000_0020_0000
`endif
`ifndef FROST_PMA_LEGACY_DEVICE_STORES
  `define FROST_PMA_LEGACY_DEVICE_STORES 1
`endif
`ifndef FROST_CPU_DEBUG_BASE
  `define FROST_CPU_DEBUG_BASE 32'h0001_7C00
`endif
  localparam int unsigned DdrCapacityLog2Bytes = `FROST_DDR_CAPACITY_LOG2_BYTES;
  localparam longint unsigned DdrBase = `FROST_PMA_CACHED_BASE;
  localparam longint unsigned DdrCapacityBytes = 64'(1) << DdrCapacityLog2Bytes;
  localparam int unsigned DdrAxiAddrBits = DdrCapacityLog2Bytes;
  localparam longint unsigned DdrLimit = DdrBase + DdrCapacityBytes;
  // An RVY build with the tag controller (cpu_top EXTERNAL_TAGS = 0) keeps
  // the capability tags of main memory in a table in its top 1/128
  // (frost_tag_controller). The table is not memory to software: cached DDR
  // ends at the table's base, PmaCachedLimit, and an access to the table
  // faults as an access above main memory does. Main memory itself, and the
  // physical address width, still end at DdrLimit. FROST_RVY_EXTERNAL_TAGS=1
  // selects the external tag setup, which has no table; cpu_top checks its
  // EXTERNAL_TAGS parameter against it. Without RVY the two limits are equal.
`ifdef FROST_RVY_EXTERNAL_TAGS
  localparam bit RvyExternalTags = (`FROST_RVY_ON != 0) && (`FROST_RVY_EXTERNAL_TAGS != 0);
`else
  localparam bit RvyExternalTags = 1'b0;
`endif
  localparam bit RvyTagTable = (`FROST_RVY_ON != 0) && !RvyExternalTags;
  localparam longint unsigned RvyTagTableBytes = RvyTagTable ? (DdrCapacityBytes >> 7) : 64'd0;
  localparam longint unsigned PmaCachedLimit = DdrLimit - RvyTagTableBytes;
  localparam longint unsigned PmaUncachedBase = `FROST_PMA_UNCACHED_BASE;
  localparam longint unsigned PmaUncachedBytes = `FROST_PMA_UNCACHED_BYTES;
  localparam longint unsigned PmaUncachedLimit =
      PmaUncachedBytes == 0 ? 0 : PmaUncachedBase + PmaUncachedBytes;
  localparam longint unsigned PmaUncachedExecBytes = `FROST_PMA_UNCACHED_EXEC_BYTES;
  localparam longint unsigned PmaUncachedExecLimit = PmaUncachedBase + PmaUncachedExecBytes;
  localparam longint unsigned PmaDevice0Base = `FROST_PMA_DEVICE0_BASE;
  localparam longint unsigned PmaDevice0Bytes = `FROST_PMA_DEVICE0_BYTES;
  localparam longint unsigned PmaDevice0Limit =
      PmaDevice0Bytes == 0 ? 0 : PmaDevice0Base + PmaDevice0Bytes;
  localparam longint unsigned PmaDevice1Base = `FROST_PMA_DEVICE1_BASE;
  localparam longint unsigned PmaDevice1Bytes = `FROST_PMA_DEVICE1_BYTES;
  localparam longint unsigned PmaDevice1Limit =
      PmaDevice1Bytes == 0 ? 0 : PmaDevice1Base + PmaDevice1Bytes;
  localparam longint unsigned PmaDevice2Base = `FROST_PMA_DEVICE2_BASE;
  localparam longint unsigned PmaDevice2Bytes = `FROST_PMA_DEVICE2_BYTES;
  localparam longint unsigned PmaDevice2Limit =
      PmaDevice2Bytes == 0 ? 0 : PmaDevice2Base + PmaDevice2Bytes;
  localparam longint unsigned PmaMemoryLimit =
      DdrLimit > PmaUncachedLimit ? DdrLimit : PmaUncachedLimit;
  localparam longint unsigned PmaDevice01Limit =
      PmaDevice0Limit > PmaDevice1Limit ? PmaDevice0Limit : PmaDevice1Limit;
  localparam longint unsigned PmaDeviceLimit =
      PmaDevice01Limit > PmaDevice2Limit ? PmaDevice01Limit : PmaDevice2Limit;
  localparam longint unsigned PmaAddressLimit =
      PmaMemoryLimit > PmaDeviceLimit ? PmaMemoryLimit : PmaDeviceLimit;
  localparam bit PmaUsesFrostMap = (`FROST_PMA_LEGACY_DEVICE_STORES != 0) &&
      DdrBase == 64'h8000_0000 &&
      PmaUncachedBase == 0 && PmaUncachedBytes == 262144 && PmaUncachedExecBytes == 131072 &&
      PmaDevice0Base == 64'h4000_0000 && PmaDevice0Bytes == 64'h31000 &&
      PmaDevice1Base == 64'h4400_0000 && PmaDevice1Bytes == 64'h400000 &&
      PmaDevice2Base == 64'h4800_0000 && PmaDevice2Bytes == 64'h200000;

  // ---------------------------------------------------------------------------
  // Svpbmt: the uncached alias of DDR
  // ---------------------------------------------------------------------------
  // A page whose leaf PTE has PBMT = NC or IO over cached DDR must not be
  // cached. The walker gives such a leaf the PPN of its alias: the same DDR
  // byte with bit PbmtAliasBit set, in an otherwise unused part of the
  // physical space. The window is not part of the PMA map: an untranslated
  // access to it and a leaf whose own PPN names it are access faults (the
  // pma_* map decodes below refuse a PMA leaf, and the walker an NC or IO
  // one). Only the PPN the walker gives an NC or IO leaf over DDR names it, and
  // the MMUs classify that access as MMIO. NC/IO loads over the alias or low
  // BRAM issue at the ROB head and bypass caches and store forwarding. The
  // LQ passes PBMT=IO to the router as LqReadDevice. IO is non-idempotent
  // even over RAM, so the router parks it until committed stores drain and
  // the interrupt/debug shield is up. NC memory can issue live and replay.
  // Alias stores retire after their bus response; NC/IO low-BRAM stores are
  // buffered and can retire before it. Every NC/IO data access leaves the
  // core with Device attributes and its own byte address and size, over low
  // BRAM as over the alias. Device registers use the full device
  // mechanism regardless of PBMT. The load queue's PMA check accepts the alias
  // for MMIO entries. soc_top turns an alias access into one single-beat transfer
  // of the real DDR address through the coherent DMA port, so it is coherent
  // with cacheable copies of the same bytes (the L1D is probed, dirty data
  // merged) and leaves nothing in the hart's caches.
  // The window sits in physical space that the PMA map does not use:
  //   For 1 GiB of DDR (c = 30), bit 30 aliases the full DDR window
  //     to [0xC000_0000, 0x1_0000_0000), within 32 bits.
  //   For 2 GiB (c = 31), DDR ends at 4 GiB, so bit 32 aliases the full DDR
  //     window to [0x1_8000_0000, 0x2_0000_0000), and PhysAddrBits is 33.
  //   c >= 32 (PhysAddrBits = c + 1): bit c; DDR below 2**c aliases to
  //     [2**c + 2**31, 2**(c+1)). The top 2 GiB of the DDR window,
  //     [2**c, 2**c + 2**31), has no alias: the walker answers an NC or IO
  //     leaf there with an access fault (an implementation PMA override,
  //     norm:Svpbmt_impl_may_override_pmas). For example, a 64 GiB window
  //     (c = 36) aliases its first 62 GiB.
  //   For c < 30 or a map other than FROST's, NC and IO leaves over DDR raise
  //     an access fault.
  localparam bit PbmtAliasEnabled = PmaUsesFrostMap && DdrCapacityLog2Bytes >= 30;
  localparam int unsigned PbmtAliasBit = (DdrCapacityLog2Bytes <= 30) ? 30 :
      (DdrCapacityLog2Bytes == 31) ? 32 : DdrCapacityLog2Bytes;
  // DDR addresses in [DdrBase, PbmtAliasCoverLimit) have an alias.
  // An RVY build's tag table (above PmaCachedLimit) has no alias either.
  localparam longint unsigned PbmtAliasCoverLimit = !PbmtAliasEnabled ? DdrBase :
      (DdrCapacityLog2Bytes <= 31) ? PmaCachedLimit : (64'(1) << DdrCapacityLog2Bytes);
  localparam longint unsigned PbmtAliasOffset = 64'(1) << PbmtAliasBit;
  // An NC or IO leaf may not name any address in
  // [PbmtAliasCoverLimit, PbmtFaultLimit): DDR without an alias and, on maps
  // with an alias, the window and any unused addresses below it (c = 31).
  // The window's top would be the alias of an RVY build's tag table, and is
  // refused with it.
  localparam longint unsigned PbmtFaultLimit = !PbmtAliasEnabled ? DdrLimit :
      ((DdrCapacityLog2Bytes <= 31) ? DdrLimit : PbmtAliasCoverLimit) + PbmtAliasOffset;

  // The physical width covers the PMA map and the alias window, which ends at
  // PbmtFaultLimit. At least 32 bits keeps the fixed-width ISA/debug and
  // legacy SoC ports available; an external map can grow the physical fabric
  // up to 56 bits.
  localparam longint unsigned PhysAddrLimit =
      PbmtFaultLimit > PmaAddressLimit ? PbmtFaultLimit : PmaAddressLimit;
  localparam int unsigned PhysAddrBits = $clog2(PhysAddrLimit) > 32 ? $clog2(PhysAddrLimit) : 32;

  // Low BRAM: loads, stores and atomics reach all 2**LowBramAddrBits bytes;
  // instruction fetch reaches only the first 2**LowBramCodeAddrBits, the
  // code region the instruction memory holds (soc_top sizes it from
  // this constant). Fetch above the code region raises an instruction
  // access fault.
  localparam int unsigned LowBramAddrBits = 18;
  localparam int unsigned LowBramCodeAddrBits = 17;

  // Debug execution occupies the top 1 KiB of the first 96 KiB of BRAM.
  // Low-BRAM linker scripts reserve it between ROM and RAM; the debug
  // module fills it through the programming port. Word offsets:
  //   0x00 park (jal x0,0)   0x04 nop (the parked window's word 1)
  //   0x08..0x10 abstract a0..a2   0x14..0x30 progbuf[0..7]
  //   0x34 ebreak (impebreak)   0x38 dret (resume)   0x3C ebreak
  // Fits MEM_SIZE_BYTES >= 96 KiB and uses fixed physical address bits.
  localparam bit [31:0] DebugSliceBase = `FROST_CPU_DEBUG_BASE;
  localparam int unsigned DebugSliceBytes = 1024;
  localparam bit [XLEN-1:0] DebugSliceLast = XLEN'(DebugSliceBase) + XLEN'(DebugSliceBytes) - 1'b1;
  localparam bit [31:0] DebugParkAddr = DebugSliceBase + 32'h00;
  localparam bit [31:0] DebugAbstractAddr = DebugSliceBase + 32'h08;
  localparam bit [31:0] DebugProgbufAddr = DebugSliceBase + 32'h14;
  localparam bit [31:0] DebugImpebreakAddr = DebugSliceBase + 32'h34;
  localparam bit [31:0] DebugResumeAddr = DebugSliceBase + 32'h38;
  localparam int unsigned DebugProgbufWords = 8;

  // Data-tier beat width (hw/rtl/README.md, "Data-tier bus contract"), a
  // separate constant from XLEN. Every data-side bus carries the aligned
  // dword selected by the configured physical address bits above bit 2;
  // byte lane i has the same beat address and byte offset i.
  // Sub-beat writes replicate their data across the beat and select lanes
  // with the strobe; reads return the full beat and consumers extract by
  // addr[2:0].
  localparam int unsigned MemDataBits = 64;
  localparam int unsigned MemStrbBits = MemDataBits / 8;

  // Eight slot IDs tag outstanding cached loads through the router and
  // adapter. With MISSES > 1, ordinary L1D load misses use endpoints 1
  // through MISSES-1, seven in the default hierarchy. With one endpoint,
  // all acquisitions share endpoint 0.
  localparam int unsigned CachedLoadSlots = 8;
  localparam int unsigned CachedLoadSlotBits = 3;

  // LQ request kind. The first three encodings match coherence_l1d. The
  // fourth carries PBMT=IO to the router on uncached requests. NC memory
  // uses LqReadLoad. The router recognizes physical devices by address. The
  // LQ's MMIO bit, not the kind, gives an NC read its Device attributes.
  localparam bit [1:0] LqReadLoad = 2'd0;
  localparam bit [1:0] LqReadLr = 2'd1;
  localparam bit [1:0] LqReadAmo = 2'd2;
  localparam bit [1:0] LqReadDevice = 2'd3;

  // Entries in the load queue's direct-mapped L0 cache, eight bytes each.
  // Default when Normal read caching is disabled. L0_CACHE_DEPTH can override
  // this capacity without changing the queue or coherence-table capacity.
  localparam int unsigned LqL0Depth = 128;
  // Normal AXI reads have a longer miss path than the legacy local port.
  // The optional read-cache policy defaults to 4 KiB of clean data.
  localparam int unsigned NormalLqL0Depth = 512;
  // With cacheable normal memory a store writes the L0 one cycle after its
  // launch, from its registered tag verdict (lq_l0_cache STORE_DEFER).
  localparam bit NormalLqL0StoreDefer = 1'b1;
  // A plain cached store (not SC, cbo.zero, NC or IO) writes its bytes into
  // a matching L0 dword, or allocates one with a full dword, when it reaches
  // the router port, as a write-through store does; 0 clears the dword
  // instead (tomasulo_wrapper ENABLE_L0_CACHED_STORE_UPDATE).
  localparam bit NormalL0CachedStoreUpdate = 1'b1;
  // With CMO_HOME and CACHE_NORMAL_MEMORY enabled, the post-commit write
  // buffer (store_wbuf) coalesces committed plain cached stores in four
  // ordered entries and drains them into the L1D. An entry holds a 32-byte
  // sector or a 64-byte zero block. With Normal caching disabled, the SQ
  // bypasses the buffer.
  localparam bit NormalStoreWbuf = 1'b1;
  localparam int unsigned StoreWbufDepth = 4;

  // DMA sequencer lock count (frost_cluster_cache NUM_DMA_LOCK), mirrored
  // by lq_coherence_port. A write holds a lock from admission until the
  // shared cache level orders it.
  localparam int unsigned DmaCoherenceLocks = 3;
  localparam int unsigned DmaCoherenceLockBits = 2;
  // Line offset width for 32-byte cache lines ($clog2(LINE_BYTES)).
  // All core DMA comparisons must use this split, including LQ invalidate,
  // block/query checks, lq_coherence_port, and sc_pending_unit.
  localparam int unsigned DmaCoherenceLineLsb = 5;

  // 8-lane strobe for a sub-beat access at the given offset (see the
  // contract above; DOUBLE covers the whole beat).
  function automatic logic [MemStrbBits-1:0] mem_strobe_for(input logic [1:0] size_bits,
                                                            input logic [2:0] offset);
    unique case (size_bits)
      2'b00:   mem_strobe_for = MemStrbBits'(8'h01) << offset;  // byte
      2'b01:   mem_strobe_for = MemStrbBits'(8'h03) << {offset[2:1], 1'b0};  // half
      2'b10:   mem_strobe_for = offset[2] ? 8'hF0 : 8'h0F;  // word
      default: mem_strobe_for = 8'hFF;  // double
    endcase
  endfunction

  // Zero-extended physical address. Use only at physical consumers:
  // IF's served-window PC and LQ store-forwarding checks. Keep architectural
  // PCs, targets, and AGU outputs full-width until PMA checks reject faults.
  function automatic logic [XLEN-1:0] canonical_paddr(input logic [XLEN-1:0] addr);
    canonical_paddr = XLEN'(addr[PhysAddrBits-1:0]);
  endfunction

  // PMA map:
  //   [0x0000_0000, 0x0002_0000)  128 KiB BRAM code fetch, loads, stores, atomics
  //   [0x0002_0000, 0x0004_0000)  128 KiB BRAM      loads, stores, atomics
  //   [0x4000_0000, 0x4003_1000)  MMIO registers    loads and stores
  //   [0x4400_0000, 0x4440_0000)  APLIC             loads and stores
  //   [0x4800_0000, 0x4820_0000)  IMSIC             loads and stores
  //   [DdrBase, PmaCachedLimit)    configured cached DDR (to DdrLimit unless
  //                                an RVY build keeps its tag table above it)
  // Other addresses fault. Devices support neither AMOs nor reservations
  // (privileged spec AMONone/RsrvNone); AMO/LR/SC faults use causes 7/5/7.
  //
  // Failed PMA checks never launch: fetch supplies a fault-tagged bundle;
  // LQ/SQ issue checks fault beside misalignment checks. Under Sv39, the
  // data MMU checks the translated PA exactly. Physical consumers must retain
  // all PhysAddrBits, including the high DDR address bits.
  //
  // Device windows use whole 4 KiB pages. Keep them aligned with the register
  // decode in soc_top.sv (hw/rtl/README.md, "Memory Map"). Its startup
  // checks validate the layout used by the store-issue and DTLB page decodes.
  localparam logic [19:0] MmioFirstPage  = 20'h4_0000;
  localparam logic [19:0] MmioLastPage   = 20'h4_0030;
  localparam logic [19:0] AplicFirstPage = 20'h4_4000;
  localparam logic [19:0] AplicLastPage  = 20'h4_43FF;
  localparam logic [19:0] ImsicFirstPage = 20'h4_8000;
  localparam logic [19:0] ImsicLastPage  = 20'h4_81FF;

  // Eligible private Normal memory for the optional read-cache/write-through
  // profile. Both pages of a straddling debug slice must bypass L0 so that
  // data reads observe transport updates immediately. The last byte is inclusive.
  function automatic logic pma_writethrough_ok(input logic [XLEN-1:0] addr);
    pma_writethrough_ok = PmaUncachedBytes != 0 &&
        ((addr - PmaUncachedBase) < PmaUncachedBytes) &&
        ((addr >> 12) != (XLEN'(DebugSliceBase) >> 12)) &&
        ((addr >> 12) != (DebugSliceLast >> 12));
  endfunction

  // The L0 store-update permission of a write on the router port outside
  // the write-through PMA: a plain cached store (not SC, cbo.zero, NC or IO
  // class), and no coherent cut hold, so that no store updates or allocates
  // an L0 dword between a cut's L0 line query and its invalidation. The
  // write's class bits are registered with its beat.
  function automatic logic l0_cached_store_update_ok(input logic is_cached, input logic is_mmio,
                                                     input logic is_sc, input logic is_zero,
                                                     input logic cut_hold);
    l0_cached_store_update_ok = is_cached && !is_mmio && !is_sc && !is_zero && !cut_hold;
  endfunction

  // Cached DDR, the same for fetch and data.
  function automatic logic pma_cached_ok(input logic [XLEN-1:0] addr);
    pma_cached_ok = (addr >= XLEN'(DdrBase)) && (addr < XLEN'(PmaCachedLimit));
  endfunction

  // A fault needs no second read and its PA may be a placeholder from
  // the page lookup. Keep the fault in word 0's provider in that case.
  function automatic logic fetch_word1_cached(input logic cached0,
                                              input logic [PhysAddrBits-1:0] pa1, input logic valid,
                                              input logic fault0, input logic fault1);
    fetch_word1_cached = valid && !fault0 && !fault1 ? pma_cached_ok(XLEN'(pa1)) : cached0;
  endfunction

  // Instruction fetch: configured executable Normal memory regions.
  function automatic logic pma_fetch_ok(input logic [XLEN-1:0] addr);
    pma_fetch_ok = ((PmaUncachedExecBytes != 0) &&
        ((addr - PmaUncachedBase) <= PmaUncachedExecBytes - 1)) ||
        pma_cached_ok(addr);
  endfunction

  // Data accesses: configured uncached and cached Normal memory.
  function automatic logic pma_memory_ok(input logic [XLEN-1:0] addr);
    pma_memory_ok = ((PmaUncachedBytes != 0) &&
        ((addr - PmaUncachedBase) <= PmaUncachedBytes - 1)) ||
        pma_cached_ok(addr);
  endfunction

  // Device-page check for PA[31:12]. MMIO occupies part of one aligned
  // 64-page block; APLIC occupies 1024 pages and IMSIC 512 pages. Match the
  // block, then look up the MMIO page offset in MmioBlockPages, for timing.
  localparam logic [63:0] MmioBlockPages =
      ~(64'hFFFF_FFFF_FFFF_FFFF << (MmioLastPage[5:0] + 1)) &
      (64'hFFFF_FFFF_FFFF_FFFF << MmioFirstPage[5:0]);
  function automatic logic pma_device_page_ok(input logic [19:0] page);
    pma_device_page_ok = ((page[19:6] == MmioFirstPage[19:6]) && MmioBlockPages[page[5:0]]) ||
                         (page[19:10] == AplicFirstPage[19:10]) ||
                         (page[19:9] == 11'h240);
  endfunction

  // ---------------------------------------------------------------------------
  // Svpbmt: decoding the uncached alias of DDR (PbmtAliasBit, above)
  // ---------------------------------------------------------------------------
  // The alias window: bit PbmtAliasBit set and the address without it inside
  // the covered DDR range (which also bounds every higher bit).
  function automatic logic pma_pbmt_alias_ok(input logic [XLEN-1:0] addr);
    if (!PbmtAliasEnabled) pma_pbmt_alias_ok = 1'b0;
    else if (DdrCapacityLog2Bytes <= 30) begin
      // The whole alias is one aligned DDR-sized window.
      pma_pbmt_alias_ok = (addr & XLEN'(~(DdrCapacityBytes - 1))) == (DdrBase | PbmtAliasOffset);
    end else begin
      // Only the alias bit may be set above the covered range. At least one
      // bit between the DDR base and that bit must be set to exclude the gap.
      pma_pbmt_alias_ok = ((addr & XLEN'(~(PbmtAliasOffset - 1))) == XLEN'(PbmtAliasOffset)) &&
          ((addr & XLEN'(PbmtAliasOffset - DdrBase)) != '0);
    end
    // An RVY build's tag table, at the top of DDR, has no alias.
    if (RvyTagTable && (DdrCapacityLog2Bytes <= 31) &&
        (addr >= XLEN'(PbmtAliasCoverLimit + PbmtAliasOffset)))
      pma_pbmt_alias_ok = 1'b0;
  endfunction
  // The DDR address an alias names.
  function automatic logic [XLEN-1:0] pbmt_alias_real(input logic [XLEN-1:0] addr);
    pbmt_alias_real = addr;
    pbmt_alias_real[PbmtAliasBit] = 1'b0;
  endfunction

  function automatic logic pma_device_ok(input logic [XLEN-1:0] addr);
    pma_device_ok = PmaUsesFrostMap ? (addr[XLEN-1:32] == '0) && pma_device_page_ok(addr[31:12]) :
        ((PmaDevice0Bytes != 0) && ((addr - PmaDevice0Base) <= PmaDevice0Bytes - 1)) ||
        ((PmaDevice1Bytes != 0) && ((addr - PmaDevice1Base) <= PmaDevice1Bytes - 1)) ||
        ((PmaDevice2Bytes != 0) && ((addr - PmaDevice2Base) <= PmaDevice2Bytes - 1));
  endfunction

  // Coarse device classification for ordering. The upper bits distinguish
  // the device quadrant from DDR above 4 GiB.
  function automatic logic pma_device_quadrant(input logic [XLEN-1:0] addr);
    pma_device_quadrant = PmaUsesFrostMap ?
        (addr[XLEN-1:32] == '0) && (addr[31:30] == 2'b01) : pma_device_ok(addr);
  endfunction

  // Loads and stores.
  function automatic logic pma_data_ok(input logic [XLEN-1:0] addr);
    pma_data_ok = pma_memory_ok(addr) || pma_device_ok(addr);
  endfunction

  // Ordinary stores use the same physical map as loads.
  function automatic logic pma_store_ok(input logic [XLEN-1:0] addr);
    pma_store_ok = pma_data_ok(addr);
  endfunction

  // RVY: the physical addresses a capability-width access (LY, SY) may use.
  // Every other address is an access fault for it, cause 5 for a load and 7
  // for a store. The wrapper checks the bare address at MEM_RS issue.
  // The data MMU checks each translated leaf against this map before
  // checking the read generation. It is cached main memory, where the L1D holds
  // a tag for every 16-byte granule, and the low block RAM where that has a
  // 16-byte access and a tag store (low_ram_caps): FROST's SoC, through the
  // uncached adapter. The one-cycle local port of cpu_tb and of the RVFI
  // platform has neither, so low RAM refuses the access there. Device
  // windows always refuse it, whatever the tag.
  function automatic logic pma_cap_ok(input logic [XLEN-1:0] addr, input logic low_ram_caps);
    pma_cap_ok = pma_cached_ok(addr) || (low_ram_caps && (PmaUncachedBytes != 0) &&
                                         ((addr - PmaUncachedBase) <= PmaUncachedBytes - 1));
  endfunction

  // AMO, LR and SC: BRAM and cached DDR only.
  function automatic logic pma_atomic_ok(input logic [XLEN-1:0] addr);
    pma_atomic_ok = pma_memory_ok(addr);
  endfunction

  // RVY: the physical addresses a capability atomic (LR.Y, SC.Y, AMOSWAP.Y)
  // may use: cached main memory only, whatever pma_cap_ok admits for LY and
  // SY. The coherent L1D serves every atomic and keeps a tag
  // for each granule it holds. Anywhere else the access is an access fault,
  // cause 5 for LR.Y and 7 for SC.Y and AMOSWAP.Y, the causes this core
  // gives an integer atomic outside pma_atomic_ok. The wrapper checks
  // bare addresses and the data MMU checks translated addresses.
  function automatic logic pma_cap_atomic_ok(input logic [XLEN-1:0] addr);
    pma_cap_atomic_ok = pma_cached_ok(addr);
  endfunction

  // The MMIO window base: the default MMIO_ADDR of cpu_ooo and
  // data_mem_request_router.
  localparam int unsigned MmioWindowAddr = {MmioFirstPage, 12'h000};

  // PMA of the page after va's, without a wide next-page incrementer on the
  // fetch path. Compare the *current* page with each fetchable range shifted
  // down by one page. The all-ones VA page wraps to low BRAM page zero.
  function automatic logic pma_fetch_next_page_ok(input logic [XLEN-1:0] va);
    logic [XLEN-1:0] page_base;
    page_base = {va[XLEN-1:12], 12'b0};
    pma_fetch_next_page_ok = !PmaUsesFrostMap ? pma_fetch_ok(page_base + XLEN'(4096)) :
        (page_base < XLEN'((64'(1) << LowBramCodeAddrBits) - 4096)) || (&va[XLEN-1:12]) ||
        ((page_base >= XLEN'(DdrBase - 4096)) && (page_base < XLEN'(PmaCachedLimit - 4096)));
  endfunction

  // VA-only facts for a fetch window {va, aligned-word-after-va}: whether it
  // straddles a 4 KiB page, the Bare PMA faults of its two words (word 1 is
  // the next page's base when straddling), and whether the line after word
  // 0's line stays in-page (1 when word 1 starts the next line, where the
  // fetch provider uses word 1's own fault flag instead). The IMMU evaluates
  // this directly on registered i_pc for its Bare bypass.
  typedef struct packed {
    logic straddle;
    logic bare_fault0;
    logic bare_fault1;
    logic line_after_in_page;
  } fetch_verdict_t;

  function automatic fetch_verdict_t fetch_verdict(input logic [XLEN-1:0] va);
    fetch_verdict_t v;
    v.straddle = &va[11:2];
    v.bare_fault0 = !pma_fetch_ok(va);
    v.bare_fault1 = v.straddle ? !pma_fetch_next_page_ok(va) : v.bare_fault0;
    v.line_after_in_page = (va[11:5] != 7'h7F) || (va[4:2] == 3'b111);
    fetch_verdict = v;
  endfunction

  // ---------------------------------------------------------------------------
  // Sv39 data and instruction translation
  // ---------------------------------------------------------------------------
  // A virtual address is 39 bits: three 9-bit VPN levels over a 4 KiB page
  // offset. Bits [63:39] must equal bit 38 (canonical form); a non-canonical
  // data address raises the access-type page fault without walking.
  localparam int unsigned Sv39VaBits = 39;
  localparam int unsigned Sv39PageOffsetBits = 12;
  localparam int unsigned Sv39VpnFieldBits = 9;
  localparam int unsigned Sv39Levels = 3;
  localparam int unsigned Sv39VpnBits = Sv39Levels * Sv39VpnFieldBits;  // 27

  // PTE layout (RV64): PPN in [53:10], flags in [7:0], Svpbmt's PBMT in
  // [62:61], Svnapot's N in 63. N is legal only in a level-0 leaf whose
  // PPN[3:0] is 1000 (a 64 KiB range, see ptw.sv); set anywhere else, and
  // bits [60:54] set anywhere, raise a page fault. PBMT must be zero in a non-leaf
  // PTE, must not be 3 in a leaf, and must be zero in a leaf while
  // menvcfg.PBMTE is clear; each of these raises a page fault too.
  // With RVY, bits [58:55] are the capability field (PteRvyLsb, below).
  localparam int unsigned PtePpnBits = 44;
  localparam int unsigned PtePbmtLsb = 61;
  localparam int unsigned PteNapotBit = 63;
  // PBMT encodings (Svpbmt): 0 PMA, 1 NC (non-cacheable, idempotent, weakly
  // ordered main memory), 2 IO (non-cacheable, non-idempotent, strongly
  // ordered I/O), 3 reserved. FROST uses the same uncached classification
  // for NC and IO. The ordering and retry behavior for each physical address
  // range are described above with the alias map.
  localparam bit [1:0] PbmtPma = 2'd0;
  localparam bit [1:0] PbmtNc = 2'd1;
  localparam bit [1:0] PbmtIo = 2'd2;
  localparam bit [1:0] PbmtReserved = 2'd3;
  localparam int unsigned PteFlagV = 0;
  localparam int unsigned PteFlagR = 1;
  localparam int unsigned PteFlagW = 2;
  localparam int unsigned PteFlagX = 3;
  localparam int unsigned PteFlagU = 4;
  localparam int unsigned PteFlagG = 5;
  localparam int unsigned PteFlagA = 6;
  localparam int unsigned PteFlagD = 7;

  function automatic logic sv39_va_canonical(input logic [XLEN-1:0] va);
    sv39_va_canonical = (va[XLEN-1:Sv39VaBits-1] == '0) || (va[XLEN-1:Sv39VaBits-1] == '1);
  endfunction

  // ---------------------------------------------------------------------------
  // Pointer masking (Ssnpm: senvcfg.PMM for U-mode)
  // ---------------------------------------------------------------------------
  // The ignore transformation replaces an explicit access's top PMLEN address
  // bits with the sign extension of bit XLEN-PMLEN-1 under Sv39 and with
  // zeros under Bare. csr_file registers the mode in force for data accesses
  // (pm_mode_t: off, PMLEN 7 or PMLEN 16; nonzero only at effective data
  // privilege U, with mstatus.MXR clear).
  //
  // FROST applies one transform for both translation modes, to the base
  // register at MEM_RS issue: pm_base_transform sign-extends the base from
  // bit XLEN-PMLEN-1, before the address adders. Every consumer of the address
  // (data MMU, PMA decoders, LQ/SQ, forwarding) is then unchanged:
  //   Let W = XLEN-PMLEN. base' lies in [-2**(W-1), 2**(W-1)) and every
  //   immediate here is a 12-bit signed value (zero for AMO, LR/SC and CBO),
  //   so s = base' + imm leaves that range by at most 2048. Bits [W-1:0] of s
  //   equal those of the effective address.
  //   - Sv39: inside the range s is its own sign extension from bit W-1, the
  //     transformed address. Outside it, bit W-1 of s differs from bits
  //     [W-2:38], so s and the transformed address are both non-canonical.
  //   - Bare: the transformed address is s mod 2**W. Inside [0, 2**(W-1)) the
  //     two are equal. Otherwise s is negative or at least 2**(W-1), and
  //     s mod 2**W is at least 2**(W-1) - 2048. With every PMA region below
  //     2**(W-2) (SsnpmPmlen7, SsnpmPmlen16) both fail the PMA map.
  // A fault's xtval is the transformed address (norm:pm_csr_hw_apply):
  // pm_tval applies the exact transform to the faulting base' + imm.
  // Instruction fetch, page-table walks and SFENCE.VMA are never masked.
  typedef logic [1:0] pm_mode_t;  // EnvcfgPmm* encoding; 01 is never produced

  // Offer each PMLEN only when every configured physical region lies below
  // 2**(XLEN-PMLEN-2), as required by the equivalence argument above.
  // An RVY build without Zyhybrid offers neither: every access is made through
  // a capability, whose address is not masked, so senvcfg.PMM is read-only
  // zero there (the RVY pointer-masking chapter is experimental and changes
  // the base capability instructions). With Zyhybrid both are offered as
  // without RVY, and masking applies in Integer Pointer Mode only: csr_file
  // holds the mode off in Capability Pointer Mode, whatever PMM holds.
  localparam bit SsnpmPmlen7  = ((`FROST_RVY_ON == 0) || (`FROST_RVY_HYBRID_ON == 1)) &&
      (PmaAddressLimit <= (64'(1) << (XLEN - 7 - 2)));
  localparam bit SsnpmPmlen16 = ((`FROST_RVY_ON == 0) || (`FROST_RVY_HYBRID_ON == 1)) &&
      (PmaAddressLimit <= (64'(1) << (XLEN - 16 - 2)));

  // senvcfg.PMM write legalization: an unsupported value keeps the old one.
  function automatic logic [1:0] pmm_warl(input logic [1:0] written, input logic [1:0] old);
    pmm_warl = ((written == EnvcfgPmmOff) || (SsnpmPmlen7 && (written == EnvcfgPmmPmlen7)) ||
                (SsnpmPmlen16 && (written == EnvcfgPmmPmlen16))) ? written : old;
  endfunction

  // The base-register transform at MEM_RS issue (sign extension from bit
  // XLEN-PMLEN-1). Only bits [XLEN-1:XLEN-16] can change.
  function automatic logic [XLEN-1:0] pm_base_transform(input logic [XLEN-1:0] base,
                                                        input pm_mode_t mode);
    pm_base_transform = (mode == EnvcfgPmmPmlen7) ? {{7{base[XLEN-8]}}, base[XLEN-8:0]} :
        (mode == EnvcfgPmmPmlen16) ? {{16{base[XLEN-17]}}, base[XLEN-17:0]} : base;
  endfunction

  // xtval of a data fault: the ignore transformation of the faulting address,
  // sign extension under Sv39 (virt), zero extension under Bare.
  function automatic logic [XLEN-1:0] pm_tval(input logic [XLEN-1:0] addr, input pm_mode_t mode,
                                              input logic virt);
    pm_tval = (mode == EnvcfgPmmPmlen7) ? {{7{virt && addr[XLEN-8]}}, addr[XLEN-8:0]} :
        (mode == EnvcfgPmmPmlen16) ? {{16{virt && addr[XLEN-17]}}, addr[XLEN-17:0]} : addr;
  endfunction

  // Data-side translation fault classification, carried from the translation
  // stage into the LQ entry (loads/AMOs/LR) or the store fault strobe. The
  // faulting op parks its virtual address for xtval and never launches; the
  // cause is derived from {kind, is_amo/is_store} at completion.
  typedef enum logic [1:0] {
    DFAULT_NONE = 2'd0,
    DFAULT_MISALIGN = 2'd1,  // VA misalignment on an otherwise permitted access
    DFAULT_PAGE = 2'd2,  // page fault: walk-refused, non-canonical, or permission
    DFAULT_ACCESS = 2'd3  // access fault: PTE address or leaf PA outside the PMA map
  } data_fault_kind_e;

  // Page-table walk response (ptw -> requesting MMU). fault_kind NONE means a
  // leaf PTE with A=1 was found: install {ppn, level, flags} for the echoed
  // vpn. PAGE/ACCESS deliver the walk's refusal to the op that asked
  // (matched by the vpn echo: the requester may have been flushed and
  // replaced since it asked). ACCESS with nonzero PBMT carries a valid NC or
  // IO leaf that pbmt_leaf_access_fault refuses: its page permissions take
  // priority over the PMA refusal. Other refused walks have PBMT zero.
  // DFAULT_MISALIGN never occurs here.
  //
  // pbmt is the leaf's PBMT field (never 3). For NC/IO the first page
  // selects the alias PPN even if a later page in the leaf causes an access
  // fault. TLB fills store the PPN and field together. PBMT occupies
  // the most significant bits of the packed response.
  typedef struct packed {
    logic [1:0] pbmt;
    data_fault_kind_e fault_kind;
    logic [Sv39VpnBits-1:0] vpn;  // echo of the request
    logic [PtePpnBits-1:0] ppn;
    logic [1:0] level;  // 0 = 4 KiB leaf, 1 = 2 MiB, 2 = 1 GiB
    logic perm_r;
    logic perm_w;
    logic perm_x;
    logic perm_u;
    logic perm_d;  // D=0 install is legal; a store to it faults at lookup
    // Global mapping: the leaf's G bit, or G on any non-leaf PTE above it
    // (which makes every mapping below it global). Not matched by ASID.
    logic perm_g;
  } ptw_resp_t;

  // On maps with an alias, DDR and alias boundaries are 1 GiB aligned.
  // The base PPN therefore suffices to select the alias for any leaf size.
  // An RVY build's tag table is the exception to the alignment: the alias
  // ends at the table, so pbmt_leaf_access_fault refuses an NC or IO leaf
  // that reaches it, as any DDR without an alias.
  function automatic logic pbmt_ddr_leaf(input logic [PtePpnBits-1:0] ppn);
    // The exclusive limit can be 2**56 even though each PA fits in 56 bits.
    pbmt_ddr_leaf = pma_cached_ok(XLEN'({ppn, 12'h000}));
  endfunction
  function automatic logic pbmt_alias_covered(input logic [PtePpnBits-1:0] ppn);
    pbmt_alias_covered = PbmtAliasEnabled && (XLEN'({ppn, 12'h000}) < PbmtAliasCoverLimit);
  endfunction
  function automatic logic [PtePpnBits-1:0] pbmt_leaf_ppn(input logic [PtePpnBits-1:0] ppn,
                                                          input logic [1:0] pbmt);
    pbmt_leaf_ppn = ((pbmt != PbmtPma) && pbmt_ddr_leaf(ppn) && pbmt_alias_covered(ppn)) ?
        (ppn | PtePpnBits'(PbmtAliasOffset >> 12)) : ppn;
  endfunction
  function automatic logic pbmt_leaf_access_fault(input logic [PtePpnBits-1:0] ppn,
                                                  input logic [1:0] pbmt, input logic [1:0] level);
    // A TLB fill can serve the entire leaf. Refuse any overlap with DDR
    // lacking an alias or with the alias window, even when the first page
    // precedes relocated DDR. Only pbmt_leaf_ppn's answer names the window.
    logic [PtePpnBits-1:0] last_ppn;
    last_ppn = ppn;
    if (level == 2'd2) last_ppn[17:0] = '1;
    else if (level == 2'd1) last_ppn[8:0] = '1;
    pbmt_leaf_access_fault = (pbmt != PbmtPma) &&
        (XLEN'({ppn, 12'h000}) < PbmtFaultLimit) &&
        (XLEN'({last_ppn, 12'hfff}) >= PbmtAliasCoverLimit);
  endfunction

  // satp.ASID is 9 bits (ASIDLEN = 9). Linux discovers it by writing all ones
  // to satp.ASID and reading back; satp[59:53] stay zero.
  localparam int unsigned AsidBits = 9;

  // SFENCE.VMA, as the TLBs see it, for the cycles of its serialized window,
  // or one cycle for a CSR-requested flush (use_va = use_asid = 0: everything).
  //   use_va = 0, use_asid = 0: every entry.
  //   use_va = 0, use_asid = 1: every non-global entry of that ASID.
  //   use_va = 1, use_asid = 0: every entry (any ASID, global too) whose page
  //                             covers vpn, of any size.
  //   use_va = 1, use_asid = 1: every non-global entry of that ASID whose
  //                             page covers vpn.
  typedef struct packed {
    logic en;
    logic use_va;
    logic [Sv39VpnBits-1:0] vpn;
    logic use_asid;
    logic [AsidBits-1:0] asid;
  } tlb_flush_t;
  // FP register width: 64-bit to support the D extension.
  localparam int unsigned FpWidth = 64;
  localparam int unsigned FpSingleWidth = 32;
  localparam int unsigned FpDoubleWidth = 64;

  // PC increment constants for instruction length handling
  localparam logic [XLEN-1:0] PcIncrementCompressed = 2;  // 16-bit compressed instruction
  localparam logic [XLEN-1:0] PcIncrement32bit = 4;  // 32-bit standard instruction
  localparam int unsigned PcAdvanceSelWidth = 2;
  // Arms of fetch_pc_decoupled's next-PC priority selector. if_stage uses the
  // one-hot winner and sequential-arm mask to classify provider retargets;
  // translation itself starts from the selected, registered PC.
  localparam int unsigned PcNextArms = 14;
  localparam logic [PcAdvanceSelWidth-1:0] PcAdvancePlus2 = 2'd0;
  localparam logic [PcAdvanceSelWidth-1:0] PcAdvancePlus4 = 2'd1;
  localparam logic [PcAdvanceSelWidth-1:0] PcAdvancePlus6 = 2'd2;
  localparam logic [PcAdvanceSelWidth-1:0] PcAdvancePlus8 = 2'd3;

  // How a PC candidate v relates to a branch PC P: v == P, v[XLEN-1:1] below
  // or above P[XLEN-1:1], and the compressed and 32-bit predecessor tags
  // v == P - 2 and v == P - 4.
  typedef struct packed {
    logic at;
    logic below;
    logic above;
    logic pred;
    logic pred_native;
  } pc_pending_rel_t;

  // XLEN-wide DIV/REM special-case values (overflow and divide-by-zero).
  // The RV64M W forms need no 32-bit variants: int_muldiv_shim shares the
  // XLEN divider with sign/zero-extended operands.
  localparam bit [XLEN-1:0] SignedIntMin = {1'b1, {(XLEN - 1) {1'b0}}};  // -2^(XLEN-1)
  localparam bit [XLEN-1:0] SignedIntMax = {1'b0, {(XLEN - 1) {1'b1}}};  // 2^(XLEN-1) - 1
  localparam bit [XLEN-1:0] UnsignedIntMax = '1;  // All ones
  localparam bit [XLEN-1:0] NegativeOne = '1;  // -1 in two's complement

  // ===========================================================================
  // Section 6: Pipeline Control
  // ===========================================================================
  // Control signals distributed through the pipeline control bundle.
  typedef struct packed {
    logic reset;
    logic stall;  // Freeze pipeline (don't advance)
    logic stall_registered;  // Stall signal from previous cycle
    logic stall_for_trap_check;  // Stall conditions for trap unit (before trap/mret gating)
    logic flush;  // Clear pipeline (insert bubble/NOP)
    // Registered recovery pulses, for timing.
    logic trap_taken_registered;  // trap_taken from previous cycle
    logic mret_taken_registered;  // mret_taken from previous cycle
  } pipeline_ctrl_t;

  // ===========================================================================
  // Section 7: Inter-Stage Data Structures
  // ===========================================================================
  // Packed structs for passing data between pipeline stages.
  // Named as from_<source>_to_<dest>_t (e.g., from_if_to_pd_t).
  // These are registered at stage boundaries (pipeline registers).

  // RAS (Return Address Stack) constants
  localparam int unsigned RasDepth = 16;
  localparam int unsigned RasPtrBits = $clog2(RasDepth);

  // Backing BTB (if_stage/branch_prediction/backing_btb.sv): entries and
  // ways. Two or four ways.
  localparam int unsigned BackingBtbEntries = 1024;
  localparam int unsigned BackingBtbWays = 2;

  // Redirect a return that neither BTB predicted to the return stack's top in
  // PD. Correctly predicted returns and eligible direct jumps (JAL/C.J) then
  // also install their fast-BTB entry at commit.
  localparam bit ColdReturnRedirect = 1'b1;

  // Bimodal index width; must match fetch_dir_4b.BIM_BITS.
  // Branches carry the prediction-time index through commit for training.
  localparam int unsigned BpDirIdxBits = 10;

  // Tagged direction predictor (tage_predictor): global path-history length,
  // the history its short table hashes, per-bank index and tag widths, and
  // the history bits each taken control-flow instruction shifts in.
  localparam int unsigned TageHistBits = 64;
  // Tables and each table's history length, a geometric series over the
  // direction history.
  localparam int unsigned TageTables = 4;
  localparam int unsigned TageHist1Bits = 6;
  localparam int unsigned TageHist2Bits = 18;
  localparam int unsigned TageHist3Bits = 54;
  localparam int unsigned TageHist4Bits = 128;
  localparam int unsigned TageIndexBits = 9;
  localparam int unsigned TageTagBits = 10;
  // Give the two halfwords of a word separate direction entries. An
  // instruction that starts in the upper halfword looks up and trains with
  // bit 0 of each table's tag inverted. Off: every instruction of the word
  // uses the word's tags, so two compressed branches in it share entries.
  localparam bit TageHalfwordKey = 1'b1;
  localparam int unsigned TagePathBits = 2;
  // The predictor hashes word-address bits [TageLookupHiBit:2] of the lookup
  // PC: the index's two slices end there and the tag's begins at bit 2.
  localparam int unsigned TageLookupHiBit = 2 + 2 * TageIndexBits;
  // Index width of the saved-lookup buffer (cpu_ooo/branch_recovery/
  // tage_history.sv). Its entries outnumber the conditional branches the
  // front end and ROB can hold.
  localparam int unsigned TageFtqIdxBits = 6;
  // Direction history the tagged predictor hashes (tage_history): one bit per
  // conditional branch and per jump, pushed as PD passes the packet to ID.
  localparam int unsigned TageDirHistBits = 128;
  // Indirect target predictor (ittage_predictor): per-bank index and tag
  // widths, and each table's history length in bits of the tagged
  // predictor's lookup history.
  // Sign extension reconstructs the full indirect target in either mode.
  // Above a wide bare physical address, keep one zero so its top bit is
  // never mistaken for the sign of a translated address.
  localparam int unsigned IttAddrBits = PhysAddrBits < Sv39VaBits ? Sv39VaBits : PhysAddrBits + 1;
  localparam int unsigned IttIndexBits = 7;
  localparam int unsigned IttTagBits = 11;
  localparam int unsigned IttHist1Bits = 8;
  localparam int unsigned IttHist2Bits = 24;
  localparam int unsigned IttHist3Bits = 64;

  // One bank's registered tagged lookup: each table's index and tag, which
  // tables matched, the provider's direction (meaningful when any matched),
  // and the next shorter match as the alternate behind it. Saved with a
  // conditional branch to train the same entries at commit.
  typedef struct packed {
    logic [TageTables-1:0][TageIndexBits-1:0] index;
    logic [TageTables-1:0][TageTagBits-1:0] tag;
    logic [TageTables-1:0] hit;
    logic taken;
    logic alt_tagged;
    logic alt_tagged_taken;
  } tage_lookup_t;
  localparam int unsigned TageLookupBits = TageTables * (TageIndexBits + TageTagBits + 1) + 3;

  // The fields of a tagged lookup that depend on the compared tags, for a
  // word's upper halfword. Its indices are the word's, and its tags differ
  // from the word's in bit 0 only.
  typedef struct packed {
    logic [TageTables-1:0] hit;
    logic taken;
    logic alt_tagged;
    logic alt_tagged_taken;
  } tage_match_t;
  localparam int unsigned TageMatchBits = TageTables + 3;

  // One bank's registered indirect-target lookup: each table's index and tag
  // and whether it matched. Saved with a JALR to train the same entries at
  // commit.
  typedef struct packed {
    logic [2:0][IttIndexBits-1:0] index;
    logic [2:0][IttTagBits-1:0] tag;
    logic [2:0] hit;
  } itt_lookup_t;
  localparam int unsigned IttLookupBits = 3 * IttIndexBits + 3 * IttTagBits + 3;

  // IF-to-PD payload. IF assembles spanning instructions in one cycle.
  // PD expands compressed slot 1 from its selected sideband fields;
  // IF's aligner expands slot 2 (see decomp_illegal).
  // PdTargetSplit divides the redirect addition: add low PC/offset bits,
  // then select PC-high, PC-high+1, or PC-high-1. Both branch offsets fit.
  localparam int unsigned PdTargetSplit = 13;

  typedef struct packed {
    // Slot 2 carries the sequential position for the PD target adders.
    // A paired transfer supplies its full target as slot 2's PC at PD.
    logic [XLEN-1:0] program_counter;
    // Raw 16-bit parcel at the instruction's start. PD takes slot 1's size and
    // compressed branch offset from it, and expands it only in simulation, as
    // the reference for its checks.
    logic [15:0] raw_parcel;
    // Selection signals for final instruction mux (computed in IF, used in PD)
    logic sel_nop;
    logic sel_compressed;  // True if raw_parcel is a compressed instruction
    // Effective 32-bit instruction word (aligned or spanning-assembled)
    instr_t effective_instr;
    // {rs2[1], rs1[2:1]} of the selected instruction, from the sideband
    // for RVC or effective_instr for native code. PD uses these with the
    // other predecoded fields to build source registers.
    logic [2:0] source_hot_predecoded;
    // The selected instruction's bits [24:20]: the IMEM sideband's RVC
    // expansion, or the native instruction's own bits.
    logic [4:0] bits24_20_predecoded;
    // Remaining rs1 field bits {instruction[19:18], instruction[15]}.
    logic [2:0] rs1_rest_predecoded;
    // Slot 1 only (0 for slot 2): the IMEM sideband's
    // {illegal, expanded[31:25], expanded[14:0]} for the selected parcel.
    logic [22:0] rvc_extra_predecoded;
    // Branch prediction metadata (from BTB)
    logic btb_predicted_taken;  // BTB predicts taken
    // Valid only with btb_predicted_taken; unspecified for invalid/NOP packets.
    logic [XLEN-1:0] btb_predicted_target;
    // Return address stack state for this packet: after every older push and
    // pop and before this packet's own, for recovery. The top entry lets the
    // restore undo a wrong-path overwrite of it.
    logic [RasPtrBits-1:0] ras_checkpoint_tos;
    logic [RasPtrBits:0] ras_checkpoint_valid_count;
    logic [XLEN-1:0] ras_checkpoint_top;
    // Bimodal prediction, independent of BTB hit, consumed in PD. If no
    // tagged entry matched (tage_valid low), PD can redirect slot 1 when this
    // predicts taken without a taken BTB prediction, for either offset sign.
    // Zero for slot 2 unless Slot2BimodalFallback is set, which gives slot 2
    // the same rule.
    logic bp_dir_taken;
    // Prediction-time index carried to commit to train the same entry.
    logic [BpDirIdxBits-1:0] bp_dir_idx;
    // Tagged-predictor direction for this instruction, valid only when a
    // tagged entry matched. For a conditional branch in either slot it
    // replaces the BTB direction (and the bimodal direction, where the slot has
    // one) in PD, which then redirects IF to the branch target or the
    // fall-through as needed. Consumed in PD.
    logic tage_valid;
    logic tage_taken;
    // The instruction bytes could not be fetched; the payload is invalid.
    // Decode substitutes FETCH_FAULT (cause 1) or FETCH_PAGE_FAULT (cause 12).
    // IF/PD suppress prediction and redirect use so invalid bytes cannot
    // redirect execution. For an instruction whose separately fetched upper
    // halfword faulted (next page or failed read), fetch_fault_hi selects
    // PC+2 for xtval if the lower halfword fetched successfully.
    logic fetch_fault;
    logic fetch_fault_page;
    logic fetch_fault_hi;
    // Slot-2 only: illegal-RVC flag for the expanded effective_instr (if_stage
    // takes each parcel's flag from its sideband; see if_stage.sv). 0 for slot
    // 1, whose illegal flag PD takes from rvc_extra_predecoded.
    logic decomp_illegal;
    // Slot-2 only: conditional-branch opcode flag (effective_instr[6:0] ==
    // OPC_BRANCH), predecoded for slot 2 in if_stage's parcel-queue drain.
    // Zero for slot 1.
    logic is_cond_branch;
    // Split-target redirect candidates from if_stage: low PC+offset bits for
    // native and compressed branches in this slot, with {offset sign, carry}
    // selecting PC-high. PD registers these and decodes the high select
    // afterward.
    logic [PdTargetSplit-1:0] pd_target_native_low;
    logic [1:0] pd_target_native_high_select;
    logic [PdTargetSplit-1:0] pd_target_compressed_low;
    logic [1:0] pd_target_compressed_high_select;
  } from_if_to_pd_t;

  // Clocked signals passed from Pre-Decode (PD) stage to Instruction Decode (ID) stage
  typedef struct packed {
    logic [XLEN-1:0] program_counter;
    instr_t instruction;
    // Packet validity: when set, every other field is unspecified. ID selects
    // NOP and ignores status; PD redirect/history and frontend_validity_tracker
    // qualify payload with this bit. Only this packet control needs reset.
    logic inject_nop;
    // Original instruction size before RVC decompression.
    logic is_compressed;
    // Source registers from IF's predecoded fields. pd_stage builds slot 2's
    // registered instruction from rs1 and rs2 here.
    logic [4:0] source_reg_1_early;
    logic [4:0] source_reg_2_early;
    logic illegal_instruction;  // Illegal compressed instruction (predecoded illegal-RVC flag)
    logic fetch_fault;  // Fetch fault (overrides decode with FETCH_[PAGE_]FAULT)
    logic fetch_fault_page;  // ...page fault (cause 12) rather than access fault (1)
    logic fetch_fault_hi;  // ...on the second halfword only (xtval = PC + 2)
    // Branch prediction metadata (passed through from IF)
    logic btb_predicted_taken;
    logic [XLEN-1:0] btb_predicted_target;  // Valid only with btb_predicted_taken
    // Return address stack recovery point (passed through from IF)
    logic [RasPtrBits-1:0] ras_checkpoint_tos;
    logic [RasPtrBits:0] ras_checkpoint_valid_count;
    logic [XLEN-1:0] ras_checkpoint_top;
    // Predict-time bimodal index carried to commit for training.
    logic [BpDirIdxBits-1:0] bp_dir_idx;
    // The raw 16-bit parcel at the instruction's start; ID forms Sstvala's
    // insn_bits from it for a compressed instruction.
    logic [15:0] raw_parcel;
  } from_pd_to_id_t;

  // Clocked signals passed from Instruction Decode (ID) stage to Execute (EX) stage
  typedef struct packed {
    logic [XLEN-1:0] program_counter;
    // Immediate values decoded from instruction (different formats),
    // sign-extended to XLEN by immediate_decoder.
    logic [XLEN-1:0] immediate_i_type;  // I-type: 12-bit sign-extended
    logic [XLEN-1:0] immediate_s_type;  // S-type: for stores
    logic [XLEN-1:0] immediate_u_type;  // U-type: upper 20 bits
    // Instruction type flags
    logic is_load_instruction;
    logic is_load_unsigned;
    instr_op_e instruction_operation;
    // Pre-decoded reservation-station route. Stored as raw bits because
    // rs_type_e is declared later in this package.
    logic [2:0] rs_type;
    logic is_int_store;
    logic is_branch_or_jump;
    logic is_fence;
    logic is_fence_i;
    logic is_csr_imm;
    logic has_fp_flags;
    // The instruction takes a load-queue or store-queue entry (the operand
    // classifier's class, clear for an illegal instruction or fetch fault).
    logic needs_lq;
    logic needs_sq;
    logic is_jump_and_link;  // JAL instruction
    logic is_jump_and_link_register;  // JALR instruction
    // CSR instruction fields (Zicsr)
    logic is_csr_instruction;
    logic [11:0] csr_address;
    logic [4:0] csr_imm;  // Zero-extended immediate for CSRRWI/CSRRSI/CSRRCI
    // A extension (atomics)
    logic is_amo_instruction;  // Any AMO operation (LR, SC, or AMO*)
    logic is_lr;  // Load-reserved
    logic is_sc;  // Store-conditional
    // Privileged instructions (trap handling)
    logic is_mret;  // Any xRET: MRET, SRET or DRET (the latter two ride the MRET machinery)
    logic is_sret;  // Qualifies is_mret as SRET (sepc/SPP/SPIE side, S-priv gate)
    logic is_dret;  // Qualifies is_mret as DRET (dpc/dcsr side, Debug-Mode gate)
    logic is_sfence_vma;  // Qualifies is_fence_i as SFENCE.VMA (TVM/U-priv gate)
    logic is_wfi;  // WFI instruction
    logic is_illegal_instruction;  // Illegal instruction (unknown opcode or illegal compressed)
    logic is_fetch_fault;  // Fetch fault pseudo-op (cause 1 or 12 at the FU shim)
    logic is_fetch_fault_page;  // ...FETCH_PAGE_FAULT (cause 12) instead of FETCH_FAULT
    // F extension fields
    logic is_fp_instruction;  // Any FP instruction
    logic is_fp_load;  // FLW, FLD or FLH: data goes to the FP regfile
    logic is_fp_store;  // FSW, FSD or FSH
    logic [2:0] fp_rm;  // Rounding mode from instruction (funct3)
    // Pre-computed link address, PC+2 or PC+4 by compression: rd for
    // JAL/JALR, and the ROB's fall-through PC for every instruction
    logic [XLEN-1:0] link_address;
    // Original instruction size before RVC decompression.
    logic is_compressed;
    // ID computes PC-relative targets. JALR waits for rs1 at execute.
    logic [XLEN-1:0] branch_target_precomputed;  // PC + imm_b (for conditional branches)
    logic [XLEN-1:0] jal_target_precomputed;  // PC + imm_j (for JAL)
    instr_t instruction;
    // Branch prediction metadata (passed through from IF via PD/ID)
    logic btb_predicted_taken;
    logic [XLEN-1:0] btb_predicted_target;  // Valid only with btb_predicted_taken
    // Return address stack recovery point (passed through from IF via PD/ID)
    logic [RasPtrBits-1:0] ras_checkpoint_tos;
    logic [RasPtrBits:0] ras_checkpoint_valid_count;
    logic [XLEN-1:0] ras_checkpoint_top;
    // Predict-time bimodal index carried to commit for training.
    logic [BpDirIdxBits-1:0] bp_dir_idx;
    // ID computes RAS actions for commit-time replay after checkpoint
    // restore (ex_comb_synthesizer). Both bits set encode a coroutine swap.
    // Plain returns require rd=x0; calls require rd in {x1,x5}, so these
    // actions are otherwise exclusive. See instruction_type_decoder.sv.
    logic is_ras_return;  // JALR with rs1=x1, rd=x0, imm=0
    logic is_ras_call;  // JAL/JALR with rd in {x1,x5}
    // BTB check for JAL and branches: their target is PC-relative and known
    // in ID, so ID compares it with btb_predicted_target directly.
    logic btb_correct_non_jalr;  // True if non-JALR target matches BTB prediction
    // PC-relative value for the ops whose execute-time result is a pure
    // function of the PC and the instruction: PC + imm_u for AUIPC, PC + the
    // faulting-halfword offset (the xtval) for the fetch-fault pseudo-ops.
    // Dispatch carries it in the RS immediate, so the stations need no PC.
    logic [XLEN-1:0] pc_relative_precomputed;
    // Registered operand classification for dispatch, for timing. Clear on
    // flush/reset and for illegal instructions, matching dispatch's ILLEGAL
    // override.
    logic has_int_dest;
    logic has_fp_dest;
    logic uses_int_rs1;
    logic uses_int_rs2;
    logic uses_fp_rs1;
    logic uses_fp_rs2;
    logic uses_fp_rs3;
    // Set for program instructions, including NOP; clear for PD bubbles.
    // Used by dispatch validity and slot-2 presence checks.
    logic is_real;
    // Sstvala: the raw instruction bits ({16'b0, parcel} for a compressed
    // instruction), carried to the ROB for illegal-instruction xtval.
    logic [31:0] insn_bits;
  } from_id_to_ex_t;

  // Control fields of from_id_to_ex_t, with matching names and types.
  // The decoded-bundle queue registers the next dispatch view from ID's
  // next-edge values, for timing. btb_correct_non_jalr is left out: ID's
  // target compare sets it late in the cycle, and dispatch only stores it,
  // so it comes from the queue's packet.
  typedef struct packed {
    logic is_load_instruction;
    logic is_load_unsigned;
    instr_op_e instruction_operation;
    logic [2:0] rs_type;
    logic is_int_store;
    logic is_branch_or_jump;
    logic is_fence;
    logic is_fence_i;
    logic is_csr_imm;
    logic has_fp_flags;
    // The instruction takes a load-queue or store-queue entry (the operand
    // classifier's class, clear for an illegal instruction or fetch fault).
    logic needs_lq;
    logic needs_sq;
    logic is_jump_and_link;
    logic is_jump_and_link_register;
    logic is_csr_instruction;
    logic is_amo_instruction;
    logic is_lr;
    logic is_sc;
    logic is_mret;
    logic is_sret;
    logic is_dret;
    logic is_sfence_vma;
    logic is_wfi;
    logic is_illegal_instruction;
    logic is_fetch_fault;
    logic is_fetch_fault_page;
    logic is_fp_instruction;
    logic is_fp_load;
    logic is_fp_store;
    logic is_compressed;
    instr_t instruction;
    logic btb_predicted_taken;
    logic is_ras_return;
    logic is_ras_call;
    logic has_int_dest;
    logic has_fp_dest;
    logic uses_int_rs1;
    logic uses_int_rs2;
    logic uses_fp_rs1;
    logic uses_fp_rs2;
    logic uses_fp_rs3;
    logic is_real;
    // Vector arithmetic (OP-V other than vsetvl*, or OP-VE), for the hold
    // until the queue head's vtype and registered legality are ready
    logic is_varith;
    // A vector load or store encoding (is_vector_mem), for the hold while the
    // vector memory table is full
    logic is_vmem;
  } id_dispatch_ctrl_t;

  // Zvdot4a8i packed byte dots (vdot4a*), draft 0.7, riscv-isa-manual PR 2576 (df736009d09c).
  // OP-V (0x57), vm either, SEW=32. Keep the proposal out of the base table.
  // funct6   OPMVV (010)    OPMVX (110)    byte signs (vs2, vs1/rs1)
  // 101000   vdot4au.vv     vdot4au.vx     u,u
  // 101010   vdot4asu.vv    vdot4asu.vx    s,u
  // 101100   vdot4a.vv      vdot4a.vx      s,s
  // 101110   reserved       vdot4aus.vx    u,s (swap vdot4asu.vv sources for vv)
`ifdef FROST_VECTOR_DOT4
  localparam bit VectorDot4 = `FROST_VECTOR_DOT4;
`else
  localparam bit VectorDot4 = 1'b1;
`endif

  function automatic logic vector_dot4(input logic [31:0] insn);
    vector_dot4 = (insn[6:0] == 7'h57) && (insn[13:12] == 2'b10) &&
        (insn[31:29] == 3'b101) && !insn[26] && (insn[14] || insn[28:27] != 2'b11);
  endfunction

  // The accumulator and both vector inputs use the same e32 group. A
  // restart in the tail is a no-op. Indices outside VLMAX are reserved.
  function automatic logic vector_dot4_bounds(input logic [2:0] lmul, input int unsigned vlen,
                                              input logic [15:0] vl, input logic [15:0] start);
    logic [15:0] limit;
    // One-hot VLMAX. Compare vstart by testing the high bits of
    // the index. Configuration already clamps the read-only vl.
    case (lmul)
      3'd0: limit = 16'(vlen / 32);
      3'd1: limit = 16'(vlen / 16);
      3'd2: limit = 16'(vlen / 8);
      3'd3: limit = 16'(vlen / 4);
      default: limit = 16'(vlen / 64);
    endcase
    vector_dot4_bounds = (vl > limit) || (start >= limit);
  endfunction

  // The BF16 minimum extensions are independent. The MAC needs both.
  // Vector binary16 arithmetic is independent of the scalar Zfh, which is always present.
`ifdef FROST_ZFBFMIN
  localparam int ZfbfminSetting = `FROST_ZFBFMIN;
`else
  localparam int ZfbfminSetting = 1;
`endif
  localparam bit Zfbfmin = ZfbfminSetting == 1;
`ifdef FROST_VECTOR_ZVFBFMIN
  localparam int VectorZvfbfminSetting = `FROST_VECTOR_ZVFBFMIN;
`else
  localparam int VectorZvfbfminSetting = 1;
`endif
  localparam bit VectorZvfbfmin = VectorZvfbfminSetting == 1;
`ifdef FROST_VECTOR_ZVFBFWMA
  localparam int VectorZvfbfwmaSetting = `FROST_VECTOR_ZVFBFWMA;
`else
  localparam int VectorZvfbfwmaSetting = 1;
`endif
  localparam bit VectorZvfbfwma = VectorZvfbfwmaSetting == 1;
`ifdef FROST_VECTOR_BF16_ROLLING
  localparam int VectorBf16RollingSetting  = `FROST_VECTOR_BF16_ROLLING;
  localparam bit VectorBf16RollingExplicit = 1'b1;
`else
  localparam int VectorBf16RollingSetting  = VectorZvfbfmin ? 1 : 0;
  localparam bit VectorBf16RollingExplicit = 1'b0;
`endif
  localparam bit VectorBf16Rolling = VectorBf16RollingSetting == 1;
`ifdef FROST_VECTOR_ZVFH
  localparam int VectorZvfhSetting = `FROST_VECTOR_ZVFH;
`else
  localparam int VectorZvfhSetting = 1;
`endif
  localparam bit VectorZvfh = VectorZvfhSetting == 1;

  localparam bit Bf16Mac = Zfbfmin && VectorZvfbfmin && VectorZvfbfwma;
  localparam bit Bf16ConfigValid =
      (ZfbfminSetting == 0 || Zfbfmin) &&
      (VectorZvfbfminSetting == 0 || VectorZvfbfmin) &&
      (VectorZvfbfwmaSetting == 0 || Bf16Mac) &&
      (VectorBf16RollingSetting == 0 || (VectorBf16Rolling && VectorZvfbfmin)) &&
      (VectorZvfhSetting == 0 || VectorZvfh);

  function automatic logic vector_bf16_narrow(input logic [31:0] insn);
    vector_bf16_narrow = VectorZvfbfmin && (insn & 32'hfc0ff07f) == 32'h480e9057;
  endfunction

  function automatic logic vector_bf16_mac(input logic [31:0] insn);
    // OPFVV and OPFVF differ only at bit 14.
    vector_bf16_mac = Bf16Mac && (insn & 32'hfc00307f) == 32'hec001057;
  endfunction

  function automatic logic vector_bf16(input logic [31:0] insn);
    vector_bf16 = vector_bf16_mac(insn) || vector_bf16_narrow(insn) ||
        (VectorZvfbfmin && (insn & 32'hfc0ff07f) == 32'h48069057);
  endfunction

  function automatic logic vector_bf16_bounds(input logic [2:0] lmul, input int unsigned vlen,
                                              input logic [15:0] vl, input logic [15:0] start);
    int unsigned limit;
    case (lmul)
      3'd6: limit = vlen / 64;
      3'd7: limit = vlen / 32;
      3'd0: limit = vlen / 16;
      3'd1: limit = vlen / 8;
      3'd2: limit = vlen / 4;
      default: limit = 0;
    endcase
    vector_bf16_bounds = (32'(vl) > limit) || (32'(start) >= limit);
  endfunction

  // Integrated Matrix Extension (Zvvm 0.9.0) switches. Each switch accepts
  // only the literal 0 or 1. Datapath defaults depend on the instance's
  // vector configuration. STATE requests format state even without compute or tiles.
`ifdef FROST_VECTOR_ZVVM_STATE
  localparam bit ZvvmStateValue0Bit = 1'b0;
  localparam bit ZvvmStateValue1Bit = 1'b1;
  `define FROST_ZVVM_STATE_LITERAL(x) ZvvmStateValue``x``Bit
  localparam bit VectorZvvmState = `FROST_ZVVM_STATE_LITERAL(`FROST_VECTOR_ZVVM_STATE);
  `undef FROST_ZVVM_STATE_LITERAL
`else
  localparam bit VectorZvvmState = 1'b0;
`endif

`ifdef FROST_VECTOR_ZVVM_TILE
  localparam bit ZvvmTileExplicit  = 1'b1;
  localparam bit ZvvmTileValue0Bit = 1'b0;
  localparam bit ZvvmTileValue1Bit = 1'b1;
  `define FROST_ZVVM_TILE_LITERAL(x) ZvvmTileValue``x``Bit
  localparam bit VectorZvvmTile = `FROST_ZVVM_TILE_LITERAL(`FROST_VECTOR_ZVVM_TILE);
  `undef FROST_ZVVM_TILE_LITERAL
`else
  localparam bit VectorZvvmTile   = 1'b1;
  localparam bit ZvvmTileExplicit = 1'b0;
`endif

`ifdef FROST_VECTOR_ZVVM_INT
  localparam bit ZvvmIntExplicit  = 1'b1;
  localparam bit ZvvmIntValue0Bit = 1'b0;
  localparam bit ZvvmIntValue1Bit = 1'b1;
  `define FROST_ZVVM_INT_LITERAL(x) ZvvmIntValue``x``Bit
  localparam bit VectorZvvmInt = `FROST_ZVVM_INT_LITERAL(`FROST_VECTOR_ZVVM_INT);
  `undef FROST_ZVVM_INT_LITERAL
`else
  localparam bit VectorZvvmInt   = 1'b1;
  localparam bit ZvvmIntExplicit = 1'b0;
`endif

`ifdef FROST_VECTOR_ZVVM_BF16
  localparam bit ZvvmBf16Explicit  = 1'b1;
  localparam bit ZvvmBf16Value0Bit = 1'b0;
  localparam bit ZvvmBf16Value1Bit = 1'b1;
  `define FROST_ZVVM_BF16_LITERAL(x) ZvvmBf16Value``x``Bit
  localparam bit VectorZvvmBf16 = `FROST_ZVVM_BF16_LITERAL(`FROST_VECTOR_ZVVM_BF16);
  `undef FROST_ZVVM_BF16_LITERAL
`else
  localparam bit VectorZvvmBf16   = 1'b1;
  localparam bit ZvvmBf16Explicit = 1'b0;
`endif

  // Bit 0 selects tile memory, bit 1 integer products and bit 2 BF16 products.
  localparam logic [2:0] ZvvmLanded = 3'b111;
  localparam logic [2:0] ZvvmRequested = {VectorZvvmBf16, VectorZvvmInt, VectorZvvmTile};
  localparam logic [2:0] ZvvmExplicitOn =
      ZvvmRequested & {ZvvmBf16Explicit, ZvvmIntExplicit, ZvvmTileExplicit};
  localparam bit ZvvmRequired = VectorZvvmState || (|ZvvmExplicitOn);

  function automatic bit zvvm_supported(input bit vector_enabled, input int unsigned vlen);
    zvvm_supported = vector_enabled && (vlen == 128 || vlen == 256 || vlen == 512);
  endfunction

  function automatic logic [2:0] zvvm_datapaths(input bit vector_enabled, input int unsigned vlen);
    zvvm_datapaths = zvvm_supported(vector_enabled, vlen) ? (ZvvmRequested & ZvvmLanded) : 3'b000;
  endfunction

  function automatic bit zvvm_compute_enabled(input bit vector_enabled, input int unsigned vlen);
    logic [2:0] paths;
    paths = zvvm_datapaths(vector_enabled, vlen);
    zvvm_compute_enabled = |paths[2:1];
  endfunction

  function automatic bit zvvm_state_enabled(input bit vector_enabled, input int unsigned vlen);
    zvvm_state_enabled = (zvvm_supported(vector_enabled, vlen) && VectorZvvmState) ||
        (|zvvm_datapaths(vector_enabled, vlen));
  endfunction

  // Supported Zvvm lambda code for each legal SEW: 4, 2, 1, 1 -> codes 3, 2, 1, 1.
  function automatic logic [2:0] zvvm_lambda_code(input logic [2:0] vsew);
    case (vsew)
      3'd0:       zvvm_lambda_code = 3'd3;
      3'd1:       zvvm_lambda_code = 3'd2;
      3'd2, 3'd3: zvvm_lambda_code = 3'd1;
      default:    zvvm_lambda_code = 3'd0;
    endcase
  endfunction

  // Zvvm 0.9.0 matrix multiply-accumulate encodings (opcode 0x57, vm = 1).
  function automatic logic vector_matrix_ok(input logic [31:0] insn, input logic int_enabled,
                                            input logic bf16_enabled);
    logic [5:0] f6;
    logic [2:0] f3;
    f6 = insn[31:26];
    f3 = insn[14:12];
    vector_matrix_ok = (insn[6:0] == 7'h57) && insn[25] &&
        ((int_enabled && (f3 == 3'b000) &&
          ((f6 == 6'h39) || (f6 == 6'h3a) || (f6 == 6'h3b))) ||
         (bf16_enabled && (f3 == 3'b001) && (f6 == 6'h15)));
  endfunction

  // Zvvm 0.9.0 tile load/store encodings (opcodes 0x07/0x27, width 111, mew 1, bit 27 0).
  function automatic logic vector_tile_ok(input logic [31:0] insn, input logic tile_enabled);
    vector_tile_ok = tile_enabled &&
        ((insn[6:0] == 7'h07) || (insn[6:0] == 7'h27)) &&
        (insn[14:12] == 3'b111) && (insn[28:27] == 2'b10);
  endfunction

  // Committed-state head check for matrix compute: vstart = 0, VL a multiple
  // of LMUL, and both altfmt bits set for vfwmmacc.vv.
  function automatic logic matrix_head_illegal(input logic [31:0] insn, input logic [2:0] vl_low,
                                               input logic [1:0] lmul_low,
                                               input logic start_nonzero, input logic [1:0] altfmt);
    logic [2:0] div_mask;
    div_mask = {lmul_low == 2'd3, lmul_low >= 2'd2, lmul_low >= 2'd1};
    matrix_head_illegal = start_nonzero || (|(vl_low & div_mask)) ||
        ((insn[14:12] == 3'b001) && (altfmt != 2'b11));
  endfunction

  // Matrix compute dispatch legality reference (independent of VL): VLEN 128,
  // 256 or 512, !vill, SEW 32, integer LMUL, aligned A/B (LMUL) and C (VLEN/32),
  // C disjoint from A and B (using max(EMUL_C, LMUL)), and vstart = 0.
  function automatic logic vector_matrix_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                                 input int unsigned vlen,
                                                 input logic start_nonzero);
    int unsigned ec, p0, ov;
    logic [4:0] vd, vs1, vs2;
    logic [4:0] ec_mask, p0_mask;
    ec = (vlen == 128) ? 2 : ((vlen == 512) ? 4 : 3);
    p0 = int'(vt[1:0]);
    ov = (ec > p0) ? ec : p0;
    vd = insn[11:7];
    vs1 = insn[19:15];
    vs2 = insn[24:20];
    ec_mask = 5'((1 << ec) - 1);
    p0_mask = 5'((1 << p0) - 1);
    vector_matrix_illegal = !zvvm_supported(1'b1, vlen) || vt[8] || (vt[5:3] != 3'd2) || vt[2] ||
        start_nonzero || (|(vd & ec_mask)) || (|(vs1 & p0_mask)) || (|(vs2 & p0_mask)) ||
        ((vd >> ov) == (vs1 >> ov)) || ((vd >> ov) == (vs2 >> ov));
  endfunction

  // Tile load/store legality reference: VLEN 128, 256 or 512, !vill, SEW 8..64,
  // integer LMUL, lambda override 0 or supported code, VL a multiple of
  // lambda * LMUL, aligned vd/vs3, and no masked load targeting v0 (masked
  // stores from v0 are legal).
  function automatic logic vector_tile_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                               input int unsigned vlen, input logic [15:0] vl);
    logic [2:0] vsew, vlmul, lam_code, override_code, lam_log2;
    logic [1:0] p0;
    logic [3:0] group_log2;
    logic [4:0] vd, p0_mask;
    logic [15:0] ls_mask;
    logic is_load, vm;
    vsew = vt[5:3];
    vlmul = vt[2:0];
    p0 = vlmul[1:0];
    lam_code = zvvm_lambda_code(vsew);
    override_code = insn[31:29];
    lam_log2 = (vsew == 3'd0) ? 3'd2 : (vsew == 3'd1) ? 3'd1 : 3'd0;
    group_log2 = {1'b0, lam_log2} + {2'b0, p0};
    vd = insn[11:7];
    p0_mask = 5'((1 << p0) - 1);
    ls_mask = 16'((17'd1 << group_log2) - 17'd1);
    is_load = insn[6:0] == 7'h07;
    vm = insn[25];
    vector_tile_illegal = !zvvm_supported(1'b1, vlen) || vt[8] || vsew[2] || vlmul[2] ||
        ((override_code != 3'd0) && (override_code != lam_code)) || (|(vl & ls_mask)) ||
        (|(vd & p0_mask)) || (is_load && !vm && (vd == 5'd0));
  endfunction

  // Instruction-only vector exception classes used by the equivalence checks.
  // Dispatch samples vill, LMUL legality and vstart from the current state.
  // Bits 0/1/2 request vill/arithmetic/nonzero-vstart checks respectively.
  function automatic logic [2:0] vector_exception_checks(
      input from_id_to_ex_t d, input logic vector_enabled, input int unsigned vlen);
    logic arithmetic, extract_int, extract_fp, restart_forbidden;
    arithmetic = (d.instruction_operation == riscv_pkg::VARITH) ||
        (d.instruction_operation == riscv_pkg::VARITH_X) ||
        (vector_enabled && ((d.instruction_operation == riscv_pkg::VARITH_F) ||
                            (d.instruction_operation == riscv_pkg::VARITH_C) ||
                            (zvvm_compute_enabled(vector_enabled, vlen) &&
        (d.instruction_operation == riscv_pkg::VARITH_M))));
    extract_int = d.instruction_operation == riscv_pkg::VTOX;
    extract_fp = vector_enabled && (d.instruction_operation == riscv_pkg::VTOF);
    restart_forbidden =
        (arithmetic && !(vector_enabled && ((d.instruction_operation == riscv_pkg::VARITH_C) ||
          vector_dot4(d.insn_bits) || vector_bf16(d.insn_bits) ||
        ((d.insn_bits[31:27] == 5'b00110) && (d.insn_bits[13:12] == 2'b10)))) &&
        !(d.insn_bits[14:12] == 3'b011 && d.insn_bits[31:26] == 6'h27)) ||
        (extract_int && d.insn_bits[19:15] != 0);
    vector_exception_checks = {
      restart_forbidden, arithmetic || extract_fp, arithmetic || extract_int || extract_fp
    } & {3{!d.is_fetch_fault && !d.is_illegal_instruction}};
  endfunction

  // Only restart eligibility needs instruction-bit classification before the
  // queue. The vill and arithmetic classes use the registered operation.
  function automatic logic vector_restart_forbidden(
      input from_id_to_ex_t d, input logic vector_enabled, input int unsigned vlen);
    logic [2:0] checks;
    checks = vector_exception_checks(d, vector_enabled, vlen);
    vector_restart_forbidden = checks[2];
  endfunction

  // Control-flow feedback consumed by the front-end.
  typedef struct packed {
    logic branch_taken;  // Whether branch or jump should be taken
    logic [XLEN-1:0] branch_target_address;  // Target address for branch/jump
    // BTB update signals (for branch prediction)
    logic btb_update;  // Update BTB entry
    logic [XLEN-1:0] btb_update_pc;  // PC of branch instruction
    logic [XLEN-1:0] btb_update_target;  // Actual branch target
    logic btb_update_taken;  // Actual branch outcome (taken/not-taken)
    logic btb_update_compressed;  // Branch was a compressed (16-bit) instruction
    // The trained instruction is a call or a return (both for a coroutine
    // swap), so a later hit takes its target from the return address stack
    // or pushes onto it.
    logic btb_update_call;
    logic btb_update_return;
    // The trained instruction is a JAL or JALR. Its recovery (branch_taken
    // set) also trains the backing BTB. With ColdReturnRedirect set, a
    // correct return or JAL install (branch_taken clear) does not.
    logic btb_update_jump;
    // RAS misprediction recovery signals
    logic ras_misprediction;  // Restore the mispredicted instruction's recovery point
    logic [RasPtrBits-1:0] ras_restore_tos;  // TOS to restore on misprediction
    logic [RasPtrBits:0] ras_restore_valid_count;  // Valid count to restore
    logic [XLEN-1:0] ras_restore_top;  // Top entry to write back at the restored TOS
    // Both bits set == coroutine swap replay (pop then push): replaces the
    // restored top entry and leaves the depth unchanged.  Mirrors the
    // {is_ras_return, is_ras_call} == 2'b11 encoding that carries it here.
    logic ras_pop_after_restore;  // Pop RAS after restoring (for returns that triggered restore)
    logic ras_push_after_restore;  // Push after restoring (for mispredicted calls)
    logic [XLEN-1:0] ras_push_address_after_restore;  // Link address to push after restore
  } from_ex_comb_t;

  // ===========================================================================
  // Section 8: Trap/Exception Handling
  // ===========================================================================
  // Trap-control structures for M/S/U-mode exception and interrupt handling.
  // Trap and xRET redirect to IF (the trap unit's outputs, registered in
  // ooo_pipeline_control).
  typedef struct packed {
    logic            trap_taken;   // Trap is being taken this cycle
    logic            mret_taken;   // Any xRET (MRET, SRET, DRET) is being taken
    logic [XLEN-1:0] trap_target;  // Trap vector, xRET return PC, Debug Mode address, or replay PC
  } trap_ctrl_t;

  // Interrupt pending signals (from peripherals to CPU)
  typedef struct packed {
    logic meip;  // Machine external interrupt pending
    logic mtip;  // Machine timer interrupt pending
    logic msip;  // Machine software interrupt pending
  } interrupt_t;

  // ===========================================================================
  // Section 9: Bit Manipulation Helper Functions (Zbb Extension)
  // ===========================================================================
  // Bit counts use byte priority scans or parallel addition trees.

  // 8-bit CLZ: returns 0-8 (8 means all zeros).
  function automatic [3:0] clz8(input logic [7:0] val);
    if (val[7]) clz8 = 4'd0;
    else if (val[6]) clz8 = 4'd1;
    else if (val[5]) clz8 = 4'd2;
    else if (val[4]) clz8 = 4'd3;
    else if (val[3]) clz8 = 4'd4;
    else if (val[2]) clz8 = 4'd5;
    else if (val[1]) clz8 = 4'd6;
    else if (val[0]) clz8 = 4'd7;
    else clz8 = 4'd8;
  endfunction

  // 32-bit CLZ from byte counts.
  function automatic [31:0] clz32(input logic [31:0] val);
    logic [3:0] clz_byte[4];  // CLZ result for each byte
    logic       nz_byte [4];  // Non-zero flag for each byte

    for (int i = 0; i < 4; i++) begin
      clz_byte[i] = clz8(val[i*8+:8]);
      nz_byte[i]  = |val[i*8+:8];
    end

    // Scan bytes from MSB to LSB; add the preceding byte count (0, 8, 16, 24).
    if (nz_byte[3]) clz32 = {28'd0, clz_byte[3]};
    else if (nz_byte[2]) clz32 = {28'd0, clz_byte[2]} + 32'd8;
    else if (nz_byte[1]) clz32 = {28'd0, clz_byte[1]} + 32'd16;
    else if (nz_byte[0]) clz32 = {28'd0, clz_byte[0]} + 32'd24;
    else clz32 = 32'd32;  // All zeros
  endfunction

  // 8-bit CTZ: returns 0-8 (8 means all zeros).
  function automatic [3:0] ctz8(input logic [7:0] val);
    if (val[0]) ctz8 = 4'd0;
    else if (val[1]) ctz8 = 4'd1;
    else if (val[2]) ctz8 = 4'd2;
    else if (val[3]) ctz8 = 4'd3;
    else if (val[4]) ctz8 = 4'd4;
    else if (val[5]) ctz8 = 4'd5;
    else if (val[6]) ctz8 = 4'd6;
    else if (val[7]) ctz8 = 4'd7;
    else ctz8 = 4'd8;
  endfunction

  // 32-bit CTZ from byte counts.
  function automatic [31:0] ctz32(input logic [31:0] val);
    logic [3:0] ctz_byte[4];  // CTZ result for each byte
    logic       nz_byte [4];  // Non-zero flag for each byte

    for (int i = 0; i < 4; i++) begin
      ctz_byte[i] = ctz8(val[i*8+:8]);
      nz_byte[i]  = |val[i*8+:8];
    end

    // Scan bytes from LSB to MSB; add the preceding byte count (0, 8, 16, 24).
    if (nz_byte[0]) ctz32 = {28'd0, ctz_byte[0]};
    else if (nz_byte[1]) ctz32 = {28'd0, ctz_byte[1]} + 32'd8;
    else if (nz_byte[2]) ctz32 = {28'd0, ctz_byte[2]} + 32'd16;
    else if (nz_byte[3]) ctz32 = {28'd0, ctz_byte[3]} + 32'd24;
    else ctz32 = 32'd32;  // All zeros
  endfunction

  // 4-bit popcount (LUT-friendly: 16 input values).
  function automatic [2:0] cpop4(input logic [3:0] val);
    cpop4 = 3'd0;
    for (int i = 0; i < 4; i++) begin
      cpop4 = cpop4 + {2'b0, val[i]};
    end
  endfunction

  // 32-bit CPOP as an addition tree: 8x 4-bit -> 4x 8-bit -> 2x 16-bit ->
  // 1x 32-bit result.
  function automatic [31:0] cpop32(input logic [31:0] val);
    logic [2:0] pop4 [8];  // 8 groups of 4-bit popcounts
    logic [3:0] pop8 [4];  // 4 groups of 8-bit popcounts
    logic [4:0] pop16[2];  // 2 groups of 16-bit popcounts

    // Level 1: 8 parallel 4-bit popcounts
    for (int i = 0; i < 8; i++) begin
      pop4[i] = cpop4(val[i*4+:4]);
    end

    // Level 2: Combine pairs into 8-bit counts
    for (int i = 0; i < 4; i++) begin
      pop8[i] = {1'b0, pop4[2*i]} + {1'b0, pop4[2*i+1]};
    end

    // Level 3: Combine pairs into 16-bit counts
    for (int i = 0; i < 2; i++) begin
      pop16[i] = {1'b0, pop8[2*i]} + {1'b0, pop8[2*i+1]};
    end

    cpop32 = {26'd0, pop16[0]} + {26'd0, pop16[1]};
  endfunction

  // 64-bit CLZ from byte counts; returns 0-64.
  function automatic [6:0] clz64(input logic [63:0] val);
    logic [3:0] clz_byte[8];  // CLZ result for each byte
    logic       nz_byte [8];  // Non-zero flag for each byte

    for (int i = 0; i < 8; i++) begin
      clz_byte[i] = clz8(val[i*8+:8]);
      nz_byte[i]  = |val[i*8+:8];
    end

    // Scan from MSB to LSB; add eight for each preceding zero byte.
    if (nz_byte[7]) clz64 = {3'd0, clz_byte[7]};
    else if (nz_byte[6]) clz64 = {3'd0, clz_byte[6]} + 7'd8;
    else if (nz_byte[5]) clz64 = {3'd0, clz_byte[5]} + 7'd16;
    else if (nz_byte[4]) clz64 = {3'd0, clz_byte[4]} + 7'd24;
    else if (nz_byte[3]) clz64 = {3'd0, clz_byte[3]} + 7'd32;
    else if (nz_byte[2]) clz64 = {3'd0, clz_byte[2]} + 7'd40;
    else if (nz_byte[1]) clz64 = {3'd0, clz_byte[1]} + 7'd48;
    else if (nz_byte[0]) clz64 = {3'd0, clz_byte[0]} + 7'd56;
    else clz64 = 7'd64;  // All zeros
  endfunction

  // ==========================================================================
  // Shared multiplier depth for dsp_tiled_multiplier_unsigned and
  // int_muldiv_shim's in-flight tracker (MulPipeDepth).
  // ==========================================================================
  function automatic int unsigned dsp_tiled_stages(
      input int unsigned a_width, input int unsigned b_width, input int unsigned a_tile_width,
      input int unsigned b_tile_width);
    int unsigned num_terms;
    int unsigned reduce_stages;
    int unsigned staged;
    num_terms = (((a_width + a_tile_width - 1) / a_tile_width) *
                 ((b_width + b_tile_width - 1) / b_tile_width));
    reduce_stages = (num_terms <= 1) ? 0 : $clog2(num_terms);
    staged = reduce_stages + 1;
    // Floor of 3 stages: a single-tile product (FP single precision) takes
    // as long as the double-precision multiply.
    dsp_tiled_stages = (staged < 3) ? 3 : staged;
  endfunction

  // Full-product latency includes operand capture, a 32x32 tiled reduction,
  // an alignment stage and signed correction. The depth calculation below
  // uses the equivalent stage count for the default tile geometry.
  localparam int unsigned MulAWidth = XLEN;
  // Fetch hold copies for the decoded-queue shadow select, for fanout.
  localparam int unsigned FetchPaHoldCopies = 4;
  localparam int unsigned MulPipeDepth = 1 + dsp_tiled_stages(MulAWidth, MulAWidth, 27, 35) + 1;

  // The carry-less multiplier registers the result in one cycle. Setting
  // ClMulTwoStage also registers the partial products, for two cycles.
  localparam bit ClMulTwoStage = 1'b0;

  // 64-bit CTZ from byte counts, scanning from LSB to MSB; returns 0-64.
  function automatic [6:0] ctz64(input logic [63:0] val);
    logic [3:0] ctz_byte[8];  // CTZ result for each byte
    logic       nz_byte [8];  // Non-zero flag for each byte

    for (int i = 0; i < 8; i++) begin
      ctz_byte[i] = ctz8(val[i*8+:8]);
      nz_byte[i]  = |val[i*8+:8];
    end

    if (nz_byte[0]) ctz64 = {3'd0, ctz_byte[0]};
    else if (nz_byte[1]) ctz64 = {3'd0, ctz_byte[1]} + 7'd8;
    else if (nz_byte[2]) ctz64 = {3'd0, ctz_byte[2]} + 7'd16;
    else if (nz_byte[3]) ctz64 = {3'd0, ctz_byte[3]} + 7'd24;
    else if (nz_byte[4]) ctz64 = {3'd0, ctz_byte[4]} + 7'd32;
    else if (nz_byte[5]) ctz64 = {3'd0, ctz_byte[5]} + 7'd40;
    else if (nz_byte[6]) ctz64 = {3'd0, ctz_byte[6]} + 7'd48;
    else if (nz_byte[7]) ctz64 = {3'd0, ctz_byte[7]} + 7'd56;
    else ctz64 = 7'd64;  // All zeros
  endfunction

  // 64-bit population count as the sum of two 32-bit tree popcounts.
  function automatic [6:0] cpop64(input logic [63:0] val);
    cpop64 = 7'(cpop32(val[31:0])) + 7'(cpop32(val[63:32]));
  endfunction

  // ===========================================================================
  // Section 10: Tomasulo Out-of-Order Execution Structures
  // ===========================================================================
  // Parameters, types, and data structures for the Tomasulo OOO execution engine.
  // Includes Reorder Buffer, Reservation Stations, Load/Store Queues, CDB, RAT.

  // ---------------------------------------------------------------------------
  // Tomasulo Core Parameters
  // ---------------------------------------------------------------------------
  // Configurable depths for all major structures. Power-of-2 sizes simplify
  // circular buffer pointer arithmetic.

  // Reorder Buffer parameters
  localparam int unsigned ReorderBufferDepth = 32;  // Number of Reorder Buffer entries (power of 2)
  localparam int unsigned ReorderBufferTagWidth = $clog2(
      ReorderBufferDepth
  );  // 5 bits for 32-entry Reorder Buffer

  // Shared CPU defaults for board builds, simulation and synthesis checks.
  localparam bit EarlyLoadWakeup = 1'b1;
  localparam bit PrepareLoadWhileBusy = 1'b1;
  localparam int unsigned DecodedQueueDepth = 4;  // Two-instruction bundles

  // Reservation station depths. The core's second integer issue port
  // checks the entire integer station, which has 16 entries by default.
  localparam int unsigned IntRsDepth = 16;  // Integer ALU operations
  // Frozen eight-entry setting for proofs of the limited issue window.
  localparam int unsigned IntRsIssue2Window = 8;
  localparam int unsigned MulRsDepth = 4;  // Multiply/divide operations
  localparam int unsigned MemRsDepth = 8;  // Load/store operations
  // 1: FP work closes the integer back-to-back guard only while MEM_RS holds
  // an FP store. 0: it closes the guard whenever MEM_RS holds two operations.
  localparam bit MemRsFpStoreScope = 1'b1;
  // 1: that guard reopens after 4 consecutive cycles without the overlap that
  // closes it. 0: after 16.
  localparam bit MemRsFpCooldownShort = 1'b0;
  localparam int unsigned FpRsDepth = 6;  // Every FP compute operation (3 sources)
  // Dispatch done-repair: register copies of the six repair requests, one per
  // station that captures repaired values (INT_RS, MUL_RS, MEM_RS), so each
  // station's ROB done lookup and entry compares load a copy beside it.
  localparam int unsigned RepairCopies = 3;
  localparam int unsigned RepairCopyInt = 0;
  localparam int unsigned RepairCopyMul = 1;
  localparam int unsigned RepairCopyMem = 2;
  // fp_fma_pipe latency, from the issue cycle to its result register.
  localparam int unsigned FpPipeDepth = 7;

  // Memory queue depths
  localparam int unsigned LqDepth = 8;  // Load queue entries
  localparam int unsigned SqDepth = 16;  // Store queue entries

  // Checkpoint parameters
  // Branch speculation recovery checkpoints. The count need not be a power of
  // two: IDs run 0 to NumCheckpoints - 1, and the RAT allocates only those.
  localparam int unsigned NumCheckpoints = 12;
  localparam int unsigned CheckpointIdWidth = $clog2(NumCheckpoints);  // 4 bits
  // A mispredicted JALR (indirect jump, indirect call or return) recovers
  // when it resolves, like a conditional branch. Clear to recover JALRs at
  // commit.
  localparam bit EarlyJalrRecovery = 1'b1;
  // A mispredicted JAL (a BTB miss, or a BTB hit with a stale target) launches
  // the early recovery from allocation, through a one-cycle staging register,
  // instead of waiting for commit. Clear to recover JALs at commit.
  localparam bit EarlyJalRecovery = 1'b1;

  // Register file sizes
  localparam int unsigned NumIntRegs = 32;  // x0-x31
  localparam int unsigned NumFpRegs = 32;  // f0-f31
  localparam int unsigned RegAddrWidth = 5;  // $clog2(32)

  // Alias for FP register width (FLEN) - uses FpWidth from Section 5
  localparam int unsigned FLEN = FpWidth;  // 64 bits for D extension

  // RVY (CHERI capabilities) is an optional build, off by default: FROST_RVY=1
  // selects capability-valued integer registers. The static CPU configuration
  // above supplies the setting.
  localparam bit RVY = (`FROST_RVY_ON != 0);
  // FROST_RVY's own value when it is defined, which cpu_top requires to be 1.
`ifdef FROST_RVY
  localparam int RvyDefine = `FROST_RVY;
`else
  localparam int RvyDefine = 1;
`endif
  // Zyhybrid (riscv-hybrid-integration.adoc): FROST_RVY_HYBRID=1 with
  // FROST_RVY=1 adds integer pointer mode to the RVY build. Hybrid logic is
  // selected by RVYHybrid, so the purecap build is unchanged by it.
  // RvyHybridDefined and RvyHybridDefine are for cpu_top's checks.
  localparam bit RvyHybridDefined = (`FROST_RVY_HYBRID_ON != 0);
  localparam bit RVYHybrid = RVY && RvyHybridDefined;
`ifdef FROST_RVY_HYBRID
  localparam int RvyHybridDefine = `FROST_RVY_HYBRID;
`else
  localparam int RvyHybridDefine = 1;
`endif

  // An RV64Y integer register value: the 64-bit address, the 64 metadata bits
  // of the in-memory capability format, and the capability tag (ctag, the
  // specification's name for the validity bit; not a ROB tag). drv_x holds 25
  // bits decoded from the metadata, kept beside it so that consumers do not
  // decode again: ydrv_t below itemises them. It is stored XORed with the
  // decode of zero metadata, so an all-zero value is the NULL capability.
  localparam int unsigned YDrvW  = 25;
  localparam int unsigned YMetaW = 64;
  typedef struct packed {
    logic [YDrvW-1:0]  drv_x;
    logic              ctag;
    logic [YMetaW-1:0] meta;
    logic [XLEN-1:0]   addr;
  } yval_t;
  // $bits(yval_t), written as a sum for tools that do not evaluate $bits of a
  // struct type in a constant expression.
  localparam int unsigned YValW = YDrvW + 1 + YMetaW + XLEN;

  // Width of a register value in the rename, issue, completion and commit
  // paths. Without RVY it is FLEN; with RVY the same paths carry a yval_t,
  // and a scalar or FP value occupies the low bits with zeros above.
  localparam int unsigned ValW = RVY ? YValW : FLEN;

  // Width of the debug module's data registers as the hart's ddata CSR reads
  // and writes them. Without RVY it is {data1, data0}. With RVY ddata moves a
  // capability: the address in {data1, data0}, the metadata in
  // {data3, data2} above it, and the capability tag in the top bit.
  localparam int unsigned DbgDataW = RVY ? (XLEN + YMetaW + 1) : 64;

  // LY and SY, the capability load and store: OPC_RVY_A with funct3 001 and
  // 010; and the capability atomics LR.Y, SC.Y and AMOSWAP.Y, funct3 011.
  // They decode to the LOAD, STORE, LR, SC and AMOSWAP operations (the
  // operation enum is not widened); what tells them from a scalar access is
  // this test of the instruction, made at dispatch, and from there one bit
  // beside the access size: bit YMemCapRmBit of the reservation station's
  // rounding-mode field, which no memory operation uses (dispatch writes the
  // field for every MEM_RS entry with RVY). Always 0 without RVY.
  localparam int unsigned YMemCapRmBit = 0;
  function automatic logic rvy_is_cap_mem(input logic [6:0] opcode, input logic [2:0] funct3);
    // 7'b1111011 is OPC_RVY_A (a literal: Yosys does not size an enumeration
    // member inside a package function).
    rvy_is_cap_mem = RVY && (opcode == 7'b1111011) &&
        ((funct3 == 3'b001) || (funct3 == 3'b010) || (funct3 == 3'b011));
  endfunction

  // medeleg with RVY: the CHERI causes 32 to 36 are also delegable
  // (riscv-priv-integration.adoc, "Machine Trap Delegation Register"), so
  // the register is 37 bits wide. Without RVY it is the 16 bits of
  // MedelegMask.
  localparam int unsigned MedelegW = RVY ? 37 : 16;
  localparam bit [XLEN-1:0] MedelegMaskFull =
      MedelegMask | (RVY ? XLEN'(64'h0000_001F_0000_0000) : XLEN'(0));

  // Whether a carried value is a scalar: zero above XLEN. Always true without
  // RVY. Checks of what a carrier may hold are written with this function.
  function automatic logic val_is_scalar(input logic [ValW-1:0] v);
    val_is_scalar = (v == ValW'(v[XLEN-1:0]));
  endfunction

  // ---------------------------------------------------------------------------
  // RV64Y capability format and helpers
  // ---------------------------------------------------------------------------
  // The functions below implement the RV64Y capability encoding of the
  // riscv-cheri specification (rvy64-encoding.adoc) with Zylg, and with
  // Zyhybrid in the hybrid build (RVYHybrid): there the P bit is the pointer
  // mode, legal only with X, and without it P is reserved. Only RVY logic
  // calls them.
  // formal/rvy_bounds_equiv.sby and formal/rvy_cap_equiv.sby prove them equal
  // to a plain transcription of the specification for every input.

  // Metadata bit positions (rvy64-encoding.adoc, "Capability-Encoding Format").
  // AP holds C, W, R, X, ASR, LM, LG, SL from bit YMetaApLo upwards; SDP is
  // bits 63:60. Bits 59:53 and 42:28 are reserved.
  localparam int unsigned YMetaEF = 26;  // exponent format
  localparam int unsigned YMetaCT = 27;  // capability type: 1 is sealed
  localparam int unsigned YMetaG = 43;  // Zylg global flag
  localparam int unsigned YMetaP = 44;  // Zyhybrid pointer mode; reserved without it
  localparam int unsigned YMetaApLo = 45;
  localparam int unsigned YMetaX = YMetaApLo + 3;  // execute permission
  localparam int unsigned YMetaAsr = YMetaApLo + 4;  // system-register permission
  localparam int unsigned YMW = 14;  // mantissa width of T and B
  localparam int unsigned YMaxE = 52;  // CAP_MAX_E

  // The Infinite capability's metadata: every permission, global, unsealed,
  // bounds covering the address space ("Infinite Capability Encoding"). With
  // Zyhybrid it has P set: a root granting X is in Integer Pointer Mode
  // (riscv-hybrid-integration.adoc).
  localparam logic [YMetaW-1:0] YRootMeta =
      RVYHybrid ? 64'hF01F_F800_0000_0000 : 64'hF01F_E800_0000_0000;

  // Bounds fields decoded from the metadata alone, kept in yval_t.drv_x:
  // the exponent E (not meaningful when the capability is malformed), the
  // reconstituted T[13:12], R = B - 2^12 (the base of the representable
  // region in the mantissa), whether T and B lie below R, and the integrity
  // verdict: malformed bounds, a nonzero reserved bit or a reserved
  // permission combination.
  typedef struct packed {
    logic [5:0]     e;
    logic [1:0]     t_msb;
    logic [YMW-1:0] r;
    logic           t_hi;
    logic           b_hi;
    logic           malformed;
  } ydrv_t;

  // Decoded bounds: top is XLEN+1 bits. A malformed capability decodes to
  // base 0, top 0 and valid 0.
  typedef struct packed {
    logic [XLEN:0]   top;
    logic [XLEN-1:0] base;
    logic            valid;
  } ybounds_t;

  // The derived fields of a capability's metadata ("Calculation of
  // Variables", "Malformed Capability Bounds", and the permission rules of
  // "Architectural Permissions (AP) Encoding" with Zylg).
  function automatic ydrv_t yderive(input logic [YMetaW-1:0] meta);
    logic ef;
    logic [5:0] ie;
    logic [11:0] t_lo;
    logic [YMW-1:0] b, t, r;
    logic lcout;
    logic [1:0] t_msb;
    logic bounds_bad, reserved_bad, perms_bad;
    logic c, w, rd, x, asr, lm, lg, sl;
    ef = meta[YMetaEF];
    ie = {meta[16:14], meta[2:0]};
    t_lo = {meta[25:17], ef ? meta[16:14] : 3'b000};
    b = {meta[13:3], ef ? meta[2:0] : 3'b000};
    lcout = (t_lo < b[11:0]);
    t_msb = b[13:12] + {1'b0, lcout} + {1'b0, !ef};
    t = {t_msb, t_lo};
    r = b - YMW'(14'h1000);
    // E = CAP_MAX_E - ie: malformed for E = 52 with B != 0, E = 51 with
    // B[13] set, and E < 0.
    bounds_bad = !ef && (((ie == 6'd0) && (b != '0)) || ((ie == 6'd1) && b[YMW-1]) ||
                         (ie > 6'(YMaxE)));
    reserved_bad = (meta[59:53] != '0) || (meta[42:28] != '0) || (meta[YMetaP] && !RVYHybrid);
    {sl, lg, lm, asr, x, rd, w, c} = meta[YMetaApLo+:8];
    // With Zyhybrid, Integer Pointer Mode needs X (Zyhybrid-1).
    perms_bad = (c && !(rd || w)) || (lm && !(c && rd)) || (asr && !x) ||
                (lg && !(c && rd)) || (sl && !(c && w)) || (RVYHybrid && meta[YMetaP] && !x);
    yderive = {
      ef ? 6'd0 : 6'(YMaxE) - ie, t_msb, r, t < r, b < r, bounds_bad || reserved_bad || perms_bad
    };
  endfunction

  // yderive of zero metadata. yval_t.drv_x holds the derived fields XORed with
  // this constant, so that an all-zero register value is the NULL capability
  // with correct derived fields and a scalar result needs zeros above XLEN.
  localparam ydrv_t YDrvZero = {6'd52, 2'b01, 14'h3000, 1'b1, 1'b1, 1'b0};

  function automatic yval_t ymake(input logic [XLEN-1:0] addr, input logic [YMetaW-1:0] meta,
                                  input logic ctag);
    ymake = {yderive(meta) ^ YDrvZero, ctag, meta, addr};
  endfunction

  function automatic ydrv_t ydrv(input yval_t v);
    ydrv = v.drv_x ^ YDrvZero;
  endfunction

  // Whether metadata fails the integrity check (yderive's verdict alone).
  function automatic logic ymalformed(input logic [YMetaW-1:0] meta);
    ydrv_t d;
    d = yderive(meta);
    ymalformed = d.malformed;
  endfunction

  // The Infinite capability with address 0 and its tag set.
  localparam yval_t YRootVal = {YDrvW'(0), 1'b1, YRootMeta, XLEN'(0)};

  // Bounds decode from an address, its metadata and the derived fields
  // ("Format of the Bounds", "Correction Factors", "Top Bound Address MSB
  // Correction"). Both corrections of each bound are computed beside the
  // address comparison and selected by it: ybounds_cand gives the two
  // candidates of each bound and the comparison (a_hi: the bounds are those
  // of candidate 1), ybounds the selection. A client that compares a bound
  // with something late can compare it with both candidates and select the
  // result (yaccess_range_ok, yaccess_block_ok).
  typedef struct packed {
    logic [XLEN:0]   top0;
    logic [XLEN:0]   top1;
    logic [XLEN-1:0] base0;
    logic [XLEN-1:0] base1;
    logic            a_hi;
  } ycand_t;
  function automatic ycand_t ybounds_cand(input logic [XLEN-1:0] addr,
                                          input logic [YMetaW-1:0] meta, input ydrv_t d);
    logic ef;
    logic [YMW-1:0] b, t, a_mid;
    logic a_hi;
    logic [5:0] sh;
    logic [XLEN:0] prefix_mask, prefix, next_prefix, prev_prefix, b_bits, t_bits;
    logic [XLEN:0] base0, base1, top0, top1;
    ef = meta[YMetaEF];
    b = {meta[13:3], ef ? meta[2:0] : 3'b000};
    t = {d.t_msb, meta[25:17], ef ? meta[16:14] : 3'b000};
    a_mid = YMW'(addr >> d.e);
    a_hi = (a_mid < d.r);
    sh = d.e;
    // The correction moves only the prefix above the mantissa. Set
    // every lower bit for the carry into the next prefix, or clear
    // them for the borrow from the previous one. Both bounds share
    // these three prefixes, including wrap in XLEN+1 bits.
    prefix_mask = (~((XLEN + 1)'(0)) << YMW) << sh;
    prefix = {1'b0, addr} & prefix_mask;
    next_prefix = ({1'b0, addr} | ~prefix_mask) + 1'b1;
    prev_prefix = (prefix - 1'b1) & prefix_mask;
    b_bits = (XLEN + 1)'(b) << sh;
    t_bits = (XLEN + 1)'(t) << sh;
    base0 = (d.b_hi ? next_prefix : prefix) | b_bits;
    base1 = (d.b_hi ? prefix : prev_prefix) | b_bits;
    top0 = (d.t_hi ? next_prefix : prefix) | t_bits;
    top1 = (d.t_hi ? prefix : prev_prefix) | t_bits;
    // Flipping bit 64 on a negative two-bit difference cancels its
    // original value, leaving just the borrow from bit 63.
    if (d.e < 6'(YMaxE - 1)) begin
      top0[XLEN] = base0[XLEN-1] && !top0[XLEN-1];
      top1[XLEN] = base1[XLEN-1] && !top1[XLEN-1];
    end
    ybounds_cand = {top0, top1, XLEN'(base0), XLEN'(base1), a_hi};
  endfunction
  // The selected bounds; a malformed capability decodes to base 0, top 0
  // and valid 0.
  function automatic ybounds_t ybounds_sel(input ycand_t k, input logic malformed);
    logic [  XLEN:0] top_sel;
    logic [XLEN-1:0] base_sel;
    top_sel  = k.a_hi ? k.top1 : k.top0;
    base_sel = k.a_hi ? k.base1 : k.base0;
    if (malformed) begin
      top_sel  = '0;
      base_sel = '0;
    end
    ybounds_sel = {top_sel, base_sel, !malformed};
  endfunction
  function automatic ybounds_t ybounds(input logic [XLEN-1:0] addr, input logic [YMetaW-1:0] meta,
                                       input ydrv_t d);
    ybounds = ybounds_sel(ybounds_cand(addr, meta, d), d.malformed);
  endfunction

  // x + y == z without a carry chain (the carries z implies must match).
  function automatic logic ysum_eq(input logic [XLEN-1:0] x, input logic [XLEN-1:0] y,
                                   input logic [XLEN-1:0] z);
    logic [XLEN-1:0] g;
    g = (x & y) | ((x | y) & ~z);
    ysum_eq = ((x ^ y ^ z) == {g[XLEN-2:0], 1'b0});
  endfunction

  // Representable Range check ("Representable Range Check") for an address
  // increment: whether a + inc, given as sum, decodes to the bounds of a
  // under the metadata whose derived fields are d. False when malformed.
  function automatic logic yrep_inc(input logic [XLEN-1:0] a, input logic [XLEN-1:0] inc,
                                    input logic [XLEN-1:0] sum, input ydrv_t d);
    logic [XLEN-1:0] carries, hi_mask, hi;
    logic [YMW-1:0] x_mid, i_mid;
    logic [YMW:0] s;
    carries = sum ^ a ^ inc;
    x_mid = YMW'(a >> d.e) - d.r;
    i_mid = YMW'(inc >> d.e);
    s = {1'b0, x_mid} + {1'b0, i_mid} + (YMW + 1)'(carries[d.e]);
    hi_mask = ~(XLEN'(0)) << (7'(d.e) + 7'(YMW));
    hi = inc & hi_mask;
    yrep_inc = !d.malformed && ((d.e >= 6'd50) || (s[YMW] ? (hi == hi_mask) : (hi == '0)));
  endfunction

  // yrep_inc(a, inc, a + inc, d) from the operands alone, for a check that
  // must run beside the address adder rather than after it. The one bit of
  // the sum yrep_inc reads is the carry into bit E, which is whether the
  // operands' bits below E overflow; that is a comparison of those bits. The
  // mantissa sum is formed for both values of the carry, which then selects.
  // Below E = 50, the only exponents where the carry matters, it comes from
  // bits 48:0.
  function automatic logic yrep_add(input logic [XLEN-1:0] a, input logic [XLEN-1:0] inc,
                                    input ydrv_t d);
    logic [YMaxE-4:0] lo_mask;
    logic carry_e;
    logic [XLEN-1:0] hi_mask, hi;
    logic [YMW-1:0] x_mid, i_mid;
    logic [YMW:0] s0, s1;
    logic in0, in1;
    lo_mask = ~(~((YMaxE - 3)'(0)) << d.e);
    carry_e = ((a[YMaxE-4:0] & lo_mask) > (~inc[YMaxE-4:0] & lo_mask));
    x_mid = YMW'(a >> d.e) - d.r;
    i_mid = YMW'(inc >> d.e);
    s0 = {1'b0, x_mid} + {1'b0, i_mid};
    s1 = s0 + (YMW + 1)'(1);
    hi_mask = ~(XLEN'(0)) << (7'(d.e) + 7'(YMW));
    hi = inc & hi_mask;
    in0 = s0[YMW] ? (hi == hi_mask) : (hi == '0);
    in1 = s1[YMW] ? (hi == hi_mask) : (hi == '0);
    yrep_add = !d.malformed && ((d.e >= 6'd50) || (carry_e ? in1 : in0));
  endfunction

  // yrep_inc for a sum that arrives with its operands, as AUIPC's precomputed
  // one does. The carry that yrep_inc takes from two adders in series is the
  // majority of three bits found side by side: a lies below the limit, the sum
  // does not, and the mantissas carry out, which bit E + YMW of the sum shows.
  // Where the sum has no such bit, from E = 50, every address is representable.
  function automatic logic yrep_sum(input logic [XLEN-1:0] a, input logic [XLEN-1:0] inc,
                                    input logic [XLEN-1:0] sum, input ydrv_t d);
    logic [XLEN-1:0] carries, hi_mask, hi;
    logic a_below, sum_above, carry, hi_ones;
    carries = sum ^ a ^ inc;
    a_below = (YMW'(a >> d.e) < d.r);
    sum_above = (YMW'(sum >> d.e) >= d.r);
    carry = 1'(carries >> (7'(d.e) + 7'(YMW)));
    hi_ones = a_below ? (carry || sum_above) : (carry && sum_above);
    hi_mask = ~(XLEN'(0)) << (7'(d.e) + 7'(YMW));
    hi = inc & hi_mask;
    yrep_sum = !d.malformed && ((d.e >= 6'd50) || (hi_ones ? (hi == hi_mask) : (hi == '0)));
  endfunction

  // The same check for replacing address a by address b.
  function automatic logic yrep_set(input logic [XLEN-1:0] a, input logic [XLEN-1:0] b,
                                    input ydrv_t d);
    logic a_hi, b_hi, same;
    logic [XLEN-1:0] hi_mask, p, x, z;
    a_hi = (YMW'(a >> d.e) < d.r);
    b_hi = (YMW'(b >> d.e) < d.r);
    hi_mask = ~(XLEN'(0)) << (7'(d.e) + 7'(YMW));
    p = XLEN'(1) << (7'(d.e) + 7'(YMW));
    x = a & hi_mask;
    z = b & hi_mask;
    if (a_hi == b_hi) same = (x == z);
    else if (b_hi) same = ysum_eq(x, p, z);
    else same = ysum_eq(z, p, x);
    yrep_set = !d.malformed && ((d.e >= 6'd50) || same);
  endfunction

  // YBNDSWI's length from its 9-bit immediate.
  function automatic logic [XLEN-1:0] ybndswi_len(input logic [8:0] imm);
    if (imm == 9'd0) ybndswi_len = XLEN'(13'h1000);
    else if (!imm[8]) ybndswi_len = XLEN'(imm[7:0]);
    else if (imm[7:5] == 3'b000) ybndswi_len = XLEN'({1'b1, imm[3:0], imm[4], 3'b000});
    else ybndswi_len = XLEN'({imm[7:0], 4'b0000});
  endfunction

  // Bounds encode for a requested [base, base + len): metadata bits 26:0
  // (EF, T, TE, B, BE), whether the encoding is exact, whether it has an
  // internal exponent, and the exponent chosen.
  typedef struct packed {
    logic [26:0] bnd;
    logic        exact;
    logic        ie;
    logic [5:0]  e;
  } ysetb_t;

  // The exponent that puts the top set bit of len at mantissa bit 12.
  function automatic logic [5:0] ysb_e(input logic [XLEN-1:0] len);
    ysb_e = 6'd0;
    for (int i = 0; i < XLEN - 13; i++) if (len[13+i]) ysb_e = 6'(i + 1);
  endfunction

  // top is base + len in XLEN+1 bits and e is ysb_e(len); a caller may
  // register both ahead of the encode.
  function automatic ysetb_t ysetbounds(input logic [XLEN-1:0] base, input logic [XLEN-1:0] len,
                                        input logic [XLEN:0] top, input logic [5:0] e);
    logic ie;
    logic [XLEN:0] mask;
    logic [11:0] b12, t12;
    logic lost_b, lost_t, lost_b1, lost_t1;
    logic [10:0] t_ie, delta, t_ie1;
    logic grow;
    logic [5:0] e_f, ie_f;
    logic [13:0] bb, tb;
    logic exact;
    ie = (e != 6'd0) || len[12];
    // With an internal exponent three bits always lie below the
    // mantissa. Remove them before the variable shift.
    mask = ~((~((XLEN + 1)'(0)) << 3) << e);
    b12 = 12'(base[XLEN-1:3] >> e);
    t12 = 12'(top[XLEN:3] >> e);
    lost_b = |({1'b0, base} & mask);
    lost_t = |(top & mask);
    t_ie = t12[10:0] + 11'(lost_t);
    // Rounding adds lost_t to the unrounded length. Only a carry
    // through its low ten bits changes bit 10. Compute both rounded
    // tops in parallel, including the discarded bit on growth.
    delta = t12[10:0] - b12[10:0];
    grow = delta[10] ^ (lost_t && (&delta[9:0]));
    lost_b1 = lost_b | b12[0];
    lost_t1 = lost_t | t12[0];
    t_ie1 = t12[11:1] + 11'(lost_t1);
    if (!ie) begin
      bb = base[13:0];
      tb = top[13:0];
      exact = 1'b1;
      e_f = 6'd0;
    end else if (grow) begin
      // Rounding grew the length past the mantissa: one exponent higher.
      bb = {b12[11:1], 3'b000};
      tb = {t_ie1, 3'b000};
      exact = !(lost_b1 || lost_t1);
      e_f = e + 6'd1;
    end else begin
      bb = {b12[10:0], 3'b000};
      tb = {t_ie, 3'b000};
      exact = !(lost_b || lost_t);
      e_f = e;
    end
    // Select the encoded exponent alongside the mantissas.
    ie_f = grow ? (6'(YMaxE - 1) - e) : (6'(YMaxE) - e);
    ysetbounds = {
      !ie, tb[11:3], ie ? ie_f[5:3] : tb[2:0], bb[13:3], ie ? ie_f[2:0] : bb[2:0], exact, ie, e_f
    };
  endfunction

  // YAMASK's result from the encode of [0, len).
  function automatic logic [XLEN-1:0] yamask(input ysetb_t sb);
    yamask = sb.ie ? (~(XLEN'(0)) << (7'(sb.e) + 7'd3)) : ~(XLEN'(0));
  endfunction

  // The permission bit field of YPERMR and YPERMC (acperm_bit_field with
  // Zylg): W, LM, LG, SL, G, C in bits 0 to 5, SDP in 9:6, ASR, X, R in 16 to
  // 18, and ones in the unallocated bits of 23:0. A capability failing
  // integrity reports zero in every allocated bit.
  function automatic logic [XLEN-1:0] yperms_word(input logic [YMetaW-1:0] meta,
                                                  input logic malformed);
    logic [XLEN-1:0] w;
    w = '0;
    w[23:19] = 5'h1F;
    w[15:10] = 6'h3F;
    if (!malformed) begin
      w[0]   = meta[YMetaApLo+1];
      w[1]   = meta[YMetaApLo+5];
      w[2]   = meta[YMetaApLo+6];
      w[3]   = meta[YMetaApLo+7];
      w[4]   = meta[YMetaG];
      w[5]   = meta[YMetaApLo+0];
      w[9:6] = meta[63:60];
      w[16]  = meta[YMetaApLo+4];
      w[17]  = meta[YMetaApLo+3];
      w[18]  = meta[YMetaApLo+2];
    end
    yperms_word = w;
  endfunction

  // Metadata after clearing the permissions selected by mask m, and whether
  // AP or SDP changed (G is not subject to the sealed check).
  typedef struct packed {
    logic [YMetaW-1:0] meta;
    logic              changed;
  } ypermc_t;

  // Permission reduction: clear, then apply the permission rules so that the
  // result is a legal combination. With Zyhybrid, P survives only while X
  // does (Zyhybrid-1). A capability failing integrity gets AP = SDP = P = 0
  // (acperm_32bit.adoc) and G reduced by the mask alone;
  // ypermc_insn is the YPERMC instruction, this form is what a capability
  // load applies to the value it loads.
  function automatic ypermc_t ypermc(input logic [YMetaW-1:0] meta, input logic malformed,
                                     input logic [XLEN-1:0] m);
    logic [YMetaW-1:0] n;
    logic c, w, r, x, asr, lm, lg, sl;
    n = meta;
    n[YMetaG] = meta[YMetaG] & !m[4];
    // Without Zyhybrid P is reserved zero: a well-formed capability has it
    // clear already.
    n[YMetaP] = 1'b0;
    if (malformed) begin
      n[63:60] = 4'b0;
      n[YMetaApLo+:8] = 8'b0;
    end else begin
      c = meta[YMetaApLo] & !m[5];
      w = meta[YMetaApLo+1] & !m[0];
      r = meta[YMetaApLo+2] & !m[18];
      x = meta[YMetaApLo+3] & !m[17];
      asr = meta[YMetaApLo+4] & !m[16];
      lm = meta[YMetaApLo+5] & !m[1];
      lg = meta[YMetaApLo+6] & !m[2];
      sl = meta[YMetaApLo+7] & !m[3];
      c = c & (r | w);
      lm = lm & c & r;
      lg = lg & c & r;
      sl = sl & c & w;
      asr = asr & x;
      n[63:60] = meta[63:60] & ~m[9:6];
      n[YMetaApLo+:8] = {sl, lg, lm, asr, x, r, w, c};
      if (RVYHybrid) n[YMetaP] = meta[YMetaP] & x;
    end
    ypermc = {n, (n[YMetaApLo+:8] != meta[YMetaApLo+:8]) || (n[63:60] != meta[63:60])};
  endfunction

  // The YPERMC instruction. G is a permission for YPERMC and YPERMR under
  // Zylg (zylevels1.adoc, "Interaction with YPERMC and YPERMR"), and YPERMR
  // reports it 0 for a capability failing integrity, so YPERMC of such a
  // capability also clears G.
  function automatic ypermc_t ypermc_insn(input logic [YMetaW-1:0] meta, input logic malformed,
                                          input logic [XLEN-1:0] m);
    ypermc_t r;
    r = ypermc(meta, malformed, m);
    if (malformed) r.meta[YMetaG] = 1'b0;
    ypermc_insn = r;
  endfunction

  // Whether capability 2 (decoded bounds b2, metadata m2) is a subset of
  // capability 1: both pass integrity, bounds within bounds, and no
  // permission, SDP bit or G that capability 1 lacks. Tags and CT take no part.
  function automatic logic ysubset_dec(input ybounds_t b2, input logic [YMetaW-1:0] m2,
                                       input ybounds_t b1, input logic [YMetaW-1:0] m1);
    logic [XLEN-1:0] p1, p2;
    p1 = yperms_word(m1, 1'b0);
    p2 = yperms_word(m2, 1'b0);
    ysubset_dec = b1.valid && b2.valid && (b2.base >= b1.base) && (b2.top <= b1.top) &&
                  ((p2 & p1) == p2);
  endfunction

  function automatic logic ysubset(input yval_t c2, input yval_t c1);
    ysubset = ysubset_dec(ybounds(c2.addr, c2.meta, ydrv(c2)), c2.meta,
                          ybounds(c1.addr, c1.meta, ydrv(c1)), c1.meta);
  endfunction

  // The permissions of a memory authority that decide what a capability load
  // or store does to the capability it moves: C, LM, LG and SL. All are clear
  // for an authority failing integrity.
  typedef struct packed {
    logic c;
    logic lm;
    logic lg;
    logic sl;
  } yauth_t;

  function automatic yauth_t yauth_of(input logic [YMetaW-1:0] meta, input logic malformed);
    yauth_of = {
      !malformed && meta[YMetaApLo+0],
      !malformed && meta[YMetaApLo+5],
      !malformed && meta[YMetaApLo+6],
      !malformed && meta[YMetaApLo+7]
    };
  endfunction

  // Metadata and capability tag of a capability in memory.
  typedef struct packed {
    logic [YMetaW-1:0] meta;
    logic              ctag;
  } ymt_t;

  // What a capability load returns for the metadata and tag read from memory
  // (riscv-cheri, C, LM and LG permissions): without C the tag is cleared;
  // a tagged, unsealed capability loses W and LM without LM; a tagged
  // capability loses G without LG, and LG too if it is unsealed. The
  // permissions are reduced as YPERMC reduces them.
  function automatic ymt_t yload_filter(input logic [YMetaW-1:0] meta, input logic ctag,
                                        input yauth_t a);
    logic t;
    logic sealed;
    logic [XLEN-1:0] m;
    ydrv_t d;
    ypermc_t pc;
    t = ctag && a.c;
    sealed = meta[YMetaCT];
    m = '0;
    if (t && !sealed && !a.lm) begin
      m[0] = 1'b1;  // W
      m[1] = 1'b1;  // LM
    end
    if (t && !a.lg) begin
      m[4] = 1'b1;  // G
      m[2] = !sealed;  // LG
    end
    d = yderive(meta);
    pc = ypermc(meta, d.malformed, m);
    yload_filter = {(m != '0) ? pc.meta : meta, t};
  endfunction

  // The tag a capability store writes: cleared without C on the authority,
  // and for a capability that is not global unless the authority has SL.
  function automatic logic ystore_tag(input logic [YMetaW-1:0] meta, input logic ctag,
                                      input yauth_t a);
    ystore_tag = ctag && a.c && (a.sl || meta[YMetaG]);
  endfunction

  // Zyhybrid's YMODER (insns/gcmode_32bit.adoc): the pointer mode of a
  // capability, 1 for Integer Pointer Mode; 0 if it fails integrity or lacks
  // X (P without X fails integrity).
  function automatic logic ymoder(input logic [YMetaW-1:0] meta, input logic malformed);
    ymoder = !malformed && meta[YMetaX] && meta[YMetaP];
  endfunction

  // Zyhybrid's YMODEW (insns/scmode_32bit.adoc): the capability loses its tag
  // if it is sealed or fails integrity; otherwise, if it grants X, P becomes
  // the mode. The result passes integrity if the capability does.
  function automatic ymt_t ymodew(input logic [YMetaW-1:0] meta, input logic ctag,
                                  input logic malformed, input logic mode);
    logic keep;
    logic [YMetaW-1:0] m;
    keep = !meta[YMetaCT] && !malformed;
    m = meta;
    if (keep && meta[YMetaX]) m[YMetaP] = mode;
    ymodew = {m, ctag && keep};
  endfunction

  // Zyhybrid's YMODESW (insns/modesw_32bit.adoc: ymodeswy, ymodeswi), from
  // its instruction bits: OPC_RVY_A with funct7 0101011, rd, rs1 and funct3
  // zero, and bits 24:20 00000 (Capability Pointer Mode) or 00001 (Integer
  // Pointer Mode), so bit 20 is the mode it selects. With rd = x0 the funct7
  // is not YMODEW.
  function automatic logic rvy_insn_is_ymodesw(input logic [31:0] insn);
    rvy_insn_is_ymodesw = RVYHybrid && (insn[6:0] == 7'b1111011) && (insn[31:25] == 7'b0101011) &&
        (insn[24:21] == 4'b0000) && (insn[19:7] == 13'b0);
  endfunction

  // A capability as memory holds it: {tag, high dword, low dword}. The high
  // dword is the metadata and the low dword the address, so it is the low
  // YMemW bits of a yval_t.
  localparam int unsigned YMemW = 1 + YMetaW + XLEN;

  // The register value a capability load (LY) writes: the granule read from
  // memory with the authorising capability's load rules applied to its
  // metadata and tag, and the derived fields of the result.
  function automatic yval_t yload_value(input logic [YMemW-1:0] granule, input yauth_t a);
    ymt_t f;
    f = yload_filter(granule[XLEN+:YMetaW], granule[YMemW-1], a);
    yload_value = ymake(granule[XLEN-1:0], f.meta, f.ctag);
  endfunction

  // The authority check of a data access (riscv-cheri, "Capability Checks";
  // the Sail's ext_data_get_addr), in two parts so that a client checking
  // many ranges against one capability (a vector access) decodes it once.
  //
  // yaccess_decode gives what the check needs of the authorising capability:
  // its bounds, whether it may authorise anything (capability tag set,
  // unsealed, passing integrity), its R and W permissions, and whether its
  // bounds are infinite (base 0 and top at least 2^XLEN). It also keeps both
  // candidates of each bound (cand), so that the range checks compare an
  // access with each and the decode's selection follows the comparison.
  typedef struct packed {
    logic [XLEN:0]   top;
    logic [XLEN-1:0] base;
    ycand_t          cand;
    logic            ok;
    logic            r;
    logic            w;
    logic infinite;
  } yacc_t;

  // Width of an access length in bytes: a scalar is 1 to 8, a capability 16,
  // a cache block 64, a vector span up to 512.
  localparam int unsigned YAccLenW = 12;

  function automatic yacc_t yaccess_decode(input yval_t authority);
    yacc_t acc;
    ydrv_t d;
    ycand_t k;
    ybounds_t b;
    d = ydrv(authority);
    k = ybounds_cand(authority.addr, authority.meta, d);
    b = ybounds_sel(k, d.malformed);
    acc.top = b.top;
    acc.base = b.base;
    acc.cand = k;
    acc.ok = authority.ctag && !authority.meta[YMetaCT] && !d.malformed;
    acc.r = authority.meta[YMetaApLo+2];
    acc.w = authority.meta[YMetaApLo+1];
    // b.base == 0 && b.top[XLEN], with the selection after the tests.
    acc.infinite = !d.malformed &&
        (k.a_hi ? ((k.base1 == '0) && k.top1[XLEN]) : ((k.base0 == '0) && k.top0[XLEN]));
    yaccess_decode = acc;
  endfunction

  // yaccess_range_ok says whether the decoded authority allows a data access
  // of `bytes` bytes (at least 1) at effective_addr: R for a read, W for a
  // write, and every byte in bounds (inCapBounds). The range is compared in
  // XLEN+1 bits, and every byte must lie below 2^XLEN (the Sail's min(top,
  // 2^XLEN)), so an access that wraps past the top of the address space is in
  // bounds only of infinite bounds, which contain every access. Under
  // translation an access that is not wholly at valid (canonical Sv39)
  // addresses also fails unless the bounds are infinite ("Invalid Virtual
  // Address Handling": the bounds cannot be decoded there). An access may end
  // at the top of the address space: its last byte, 2^XLEN - 1, is valid.
  function automatic logic yaccess_va_ok(input logic [XLEN-1:0] effective_addr,
                                         input logic [XLEN:0] end_excl);
    yaccess_va_ok = sv39_va_canonical(effective_addr) && (end_excl <= {1'b1, {XLEN{1'b0}}}) &&
        sv39_va_canonical(XLEN'(end_excl - (XLEN + 1)'(1)));
  endfunction
  function automatic logic yaccess_range_ok(input yacc_t c, input logic [XLEN-1:0] effective_addr,
                                            input logic [YAccLenW-1:0] bytes, input logic need_read,
                                            input logic need_write, input logic translation_active);
    logic range_ok, in0, in1;
    logic [XLEN:0] end_excl;
    end_excl = {1'b0, effective_addr} + (XLEN + 1)'(bytes);
    // Against each candidate of the bounds, then selected as the decode
    // selects them (c.base, c.top).
    in0 = (effective_addr >= c.cand.base0) && (end_excl <= c.cand.top0);
    in1 = (effective_addr >= c.cand.base1) && (end_excl <= c.cand.top1);
    range_ok = (c.cand.a_hi ? in1 : in0) && (end_excl <= {1'b1, {XLEN{1'b0}}});
    yaccess_range_ok = c.ok && (!need_read || c.r) && (!need_write || c.w) &&
        (c.infinite || (range_ok && (!translation_active || yaccess_va_ok(effective_addr, end_excl))
        ));
  endfunction

  // The authority check of a cache-block operation (riscv-cheri
  // insns/cbo_exceptions.adoc and cbo.zero.adoc; the Sail's ext_data_get_addr
  // with Cache(CleanFlush), Cache(Inval) or Cache(Zero)): the span is the
  // whole cache block containing effective_addr. Every operation needs W;
  // CBO.CLEAN, CBO.FLUSH and CBO.INVAL also need R. With `whole` (CBO.INVAL,
  // also when CSR state executes it as a flush, and CBO.ZERO) every byte of
  // the block must be in bounds (inCapBounds); without it (CBO.CLEAN,
  // CBO.FLUSH) one byte is enough (anyByteInCapBounds: the bounds are not
  // empty, the block starts below the top and ends above the base).
  //
  // The block is aligned, so each test is of its index i (the address above
  // the block offset) against the bounds' bits at and above the block size,
  // with the bounds' low bits deciding a tie; no block-end adder:
  //   every byte: base <= i*B          iff i > base/B, or i == base/B and base % B == 0
  //               (i+1)*B <= top       iff i < top/B (rounded down)
  //   one byte:   i*B < top            iff i < top/B, or i == top/B and top % B != 0
  //               (i+1)*B > base       iff i >= base/B (rounded down)
  // The block never runs past 2^XLEN (it ends at most at (2^XLEN/B)*B), and
  // its first and last bytes share every address bit Sv39 validity reads, so
  // it is at valid addresses exactly when effective_addr is.
  // The tests are made against each candidate of the bounds and the results
  // selected as the decode selects the bounds. tomasulo_wrapper checks the
  // block beside the data access, each with its own comparators.
  localparam int unsigned CboBlockLog2 = $clog2(CboMgmtBlockBytes);
  // {every byte, one byte} of the block in [base, top).
  function automatic logic [1:0] yblock_in(input logic [XLEN:0] top, input logic [XLEN-1:0] base,
                                           input logic [XLEN-1:0] effective_addr);
    logic [XLEN-CboBlockLog2:0] idx, top_idx;
    logic [XLEN-CboBlockLog2-1:0] base_idx;
    logic below_top, at_top, from_base, at_base, every_ok, any_ok;
    idx = {1'b0, effective_addr[XLEN-1:CboBlockLog2]};
    top_idx = top[XLEN:CboBlockLog2];
    base_idx = base[XLEN-1:CboBlockLog2];
    below_top = idx < top_idx;
    at_top = idx == top_idx;
    from_base = effective_addr[XLEN-1:CboBlockLog2] >= base_idx;
    at_base = effective_addr[XLEN-1:CboBlockLog2] == base_idx;
    every_ok = from_base && (!at_base || (base[CboBlockLog2-1:0] == '0)) && below_top;
    any_ok = (top > {1'b0, base}) &&
        (below_top || (at_top && (top[CboBlockLog2-1:0] != '0))) && from_base;
    yblock_in = {every_ok, any_ok};
  endfunction
  function automatic logic yaccess_block_ok(input yacc_t c, input logic [XLEN-1:0] effective_addr,
                                            input logic need_read, input logic whole,
                                            input logic translation_active);
    logic [1:0] in0, in1, in_sel;
    in0 = yblock_in(c.cand.top0, c.cand.base0, effective_addr);
    in1 = yblock_in(c.cand.top1, c.cand.base1, effective_addr);
    in_sel = c.cand.a_hi ? in1 : in0;
    yaccess_block_ok = c.ok && (!need_read || c.r) && c.w &&
        (c.infinite || ((whole ? in_sel[1] : in_sel[0]) &&
                   (!translation_active || sv39_va_canonical(effective_addr))));
  endfunction

  // A cbo.inval, from its instruction bits (MISC-MEM, funct3 010, funct12 0):
  // the encoding needs ASR in PCC and every byte of its block in bounds even
  // when CSR state executes it as a flush, which decodes as CBO_FLUSH. The
  // mark that carries it from dispatch to MEM_RS issue is bit
  // YMemCboInvalRmBit of the rounding-mode field, beside YMemCapRmBit.
  localparam int unsigned YMemCboInvalRmBit = 1;
  function automatic logic rvy_insn_is_cbo_inval(input logic [31:0] insn);
    rvy_insn_is_cbo_inval = RVY && (insn[6:0] == 7'b0001111) && (insn[14:12] == 3'b010) &&
        (insn[31:20] == 12'h000);
  endfunction

  // Both parts, for a client that checks one range.
  function automatic logic yaccess_ok(input yval_t authority, input logic [XLEN-1:0] effective_addr,
                                      input logic [YAccLenW-1:0] bytes, input logic need_read,
                                      input logic need_write, input logic translation_active);
    yaccess_ok = yaccess_range_ok(yaccess_decode(authority), effective_addr, bytes, need_read,
                                  need_write, translation_active);
  endfunction

  // The data check for a client that holds the first and last byte of a range
  // in registers and checks many of them against one authority (the vector
  // unit's memory head). yspan_decode keeps what one kind of access needs of
  // yaccess_decode: the selected bounds, and the static verdict with the
  // access's permission. yspan_ok compares the two addresses with the bounds
  // and needs no end adder. A range is shorter than 2^YAccLenW bytes, so it
  // wraps past 2^XLEN exactly when it starts in the upper half of the address
  // space and ends in the lower. It equals yaccess_range_ok, and the reference
  // from the Sail, for every range up to 512 bytes, and a range it passes
  // passes for each part of it (formal/rvy_access_equiv.sv, p_span_*).
  typedef struct packed {
    logic [XLEN:0]   top;
    logic [XLEN-1:0] base;
    logic            ok;
    logic infinite;
  } yspan_t;
  function automatic yspan_t yspan_decode(input yacc_t c, input logic is_write);
    yspan_t span;
    span.top = c.top;
    span.base = c.base;
    span.ok = c.ok && (is_write ? c.w : c.r);
    span.infinite = c.infinite;
    yspan_decode = span;
  endfunction
  function automatic logic yspan_ok(input yspan_t s, input logic [XLEN-1:0] first,
                                    input logic [XLEN-1:0] last, input logic translation_active);
    logic in_bounds, wraps, valid;
    wraps = first[XLEN-1] && !last[XLEN-1];
    in_bounds = (first >= s.base) && ({1'b0, last} < s.top) && !wraps;
    valid = sv39_va_canonical(first) && sv39_va_canonical(last);
    yspan_ok = s.ok && (s.infinite || (in_bounds && (!translation_active || valid)));
  endfunction

`ifdef FROST_RVY_HYBRID
  // The authority checks of an Integer Pointer Mode access under pointer
  // masking (Ssnpm). The access checked is the one at the address after the
  // ignore transformation, pm_tval of the effective address. The riscv-cheri
  // draft says so (riscv-priv-integration.adoc, "Pointer Masking", proposed
  // text that is not ratified): the address validity test and the bounds
  // check against ddc are both done on the transformed address.
  //
  // Without translation that address is zero-extended from bit XLEN-PMLEN-1,
  // so the masked address space ends at 2^57 or 2^48 and the byte after its
  // last is byte 0. A range that runs past the end is within infinite bounds
  // only, as one that runs past 2^XLEN is without masking. A range is shorter
  // than 2^YAccLenW bytes, so it does exactly when it starts in the upper
  // half of the masked space and ends in the lower. No memory region reaches
  // the end (SsnpmPmlen7, SsnpmPmlen16), so such an access faults in any case,
  // and the rule decides only between a CHERI fault and an access fault. A
  // check of its bytes one by one would differ only for finite bounds that
  // hold the whole masked space (formal/pointer_masking.sv). Under Sv39 the address is
  // sign-extended, and the ends of the masked space are not canonical.
  function automatic logic pm_bare_wraps(input logic [XLEN-1:0] first, input logic [XLEN-1:0] last,
                                         input logic translation_active, input pm_mode_t mode);
    pm_bare_wraps = !translation_active &&
        (((mode == EnvcfgPmmPmlen7) && first[XLEN-8] && !last[XLEN-8]) ||
         ((mode == EnvcfgPmmPmlen16) && first[XLEN-17] && !last[XLEN-17]));
  endfunction

  // yspan_ok for a range given by its first and last byte addresses, each
  // after the transformation.
  function automatic logic yspan_pm_ok(input yspan_t s, input logic [XLEN-1:0] first,
                                       input logic [XLEN-1:0] last, input logic translation_active,
                                       input pm_mode_t mode);
    yspan_pm_ok = yspan_ok(s, first, last, translation_active) &&
        (s.infinite || !pm_bare_wraps(first, last, translation_active, mode));
  endfunction

  // The checks at MEM_RS issue, given the issue address: pm_base_transform of
  // the base plus the immediate. Under Sv39 it equals the transformed address
  // when either is canonical, and both are refused by finite bounds when not.
  // Without translation the transformed address is the issue address with the
  // masked bits zero (formal/pointer_masking.sv).
  function automatic logic [XLEN-1:0] pm_check_addr(
      input logic [XLEN-1:0] issue_addr, input logic translation_active, input pm_mode_t mode);
    logic clear7, clear16;
    clear7 = !translation_active && mode[1];
    clear16 = !translation_active && (mode == EnvcfgPmmPmlen16);
    pm_check_addr = {
      issue_addr[XLEN-1:XLEN-7] & ~{7{clear7}},
      issue_addr[XLEN-8:XLEN-16] & ~{9{clear16}},
      issue_addr[XLEN-17:0]
    };
  endfunction
  // yaccess_range_ok of an access of 1 to 16 bytes. It runs past the end of
  // the masked space when every address bit from bit 4 up to the last kept
  // one is set and the low bits carry out.
  function automatic logic yaccess_range_pm_ok(
      input yacc_t c, input logic [XLEN-1:0] issue_addr, input logic [YAccLenW-1:0] bytes,
      input logic need_read, input logic need_write, input logic translation_active,
      input pm_mode_t mode);
    logic wraps;
    logic [XLEN-1:0] check_addr;
    check_addr = pm_check_addr(issue_addr, translation_active, mode);
    wraps = !translation_active && mode[1] && (&issue_addr[XLEN-17:4]) &&
        ((mode == EnvcfgPmmPmlen16) || (&issue_addr[XLEN-8:XLEN-16])) &&
        ((6'(issue_addr[3:0]) + bytes[5:0]) > 6'd16);
    yaccess_range_pm_ok = yaccess_range_ok(c, check_addr, bytes, need_read, need_write,
                                           translation_active) && (c.infinite || !wraps);
  endfunction
  // yaccess_block_ok: an aligned block does not run past the end.
  function automatic logic yaccess_block_pm_ok(
      input yacc_t c, input logic [XLEN-1:0] issue_addr, input logic need_read, input logic whole,
      input logic translation_active, input pm_mode_t mode);
    yaccess_block_pm_ok = yaccess_block_ok(c, pm_check_addr(issue_addr, translation_active, mode),
                                           need_read, whole, translation_active);
  endfunction
`endif

  // Reference for the staged MEM_RS data range and cache block checks
  // in capability pointer mode. The authority is the base register and
  // the effective address is its address plus a 12-bit signed offset.
  // yaccess_rel_ok equals
  // yaccess_range_ok (is_block clear) or yaccess_block_ok (is_block set) of
  // yaccess_decode(authority) at authority.addr + offset, for every input
  // (formal/rvy_access_equiv.sby, tasks rel_*; formal/mem_auth_miter).
  //
  // The bounds are never formed. Below the exponent's window, each bound is
  // the address's bits above the window, A = addr[63:sh] (sh = E + 14),
  // moved by a correction c in {-1, 0, +1} (ybounds_cand's choice, by a_hi),
  // with the mantissa (B or T, shifted by E) below. The access's address and
  // end move A by d in {-1, 0, +1}: the carry of the low 12 bits plus the
  // offset, through the address bits [sh-1:12] when they are all ones (up) or
  // all zeros (down). So each comparison of an address with a bound is a
  // comparison of d with c, made exact at the edges of the address space by
  // whether A is zero or all ones (q: a whole 2^(64-sh) gained or lost by a
  // wrap, the top's bit-64 correction included), and only on a tie a
  // comparison of the low sh bits of the sum with the shifted mantissa: one
  // adder and one masked comparator in series, where the decode had a bound
  // adder and a comparator after the shifts. Every other term is of the
  // authority and the offset alone and runs beside the adder. With E >= 50
  // the window reaches bit 64: the bounds are the shifted mantissas, and
  // the top's bit 64 is a function of the metadata and a_hi.
  //
  // The offset is 12 bits: every MEM_RS access has a sign-extended I or S
  // immediate, or none (the caller refuses anything else).
  //
  // yaccess_rel_ok_c is the check with the decode's candidate choice (a_hi)
  // given; yaccess_rel_ok makes it for both choices and selects by a_hi last,
  // so the address shift and comparison that decide a_hi run beside the rest.
  function automatic logic yaccess_rel_ok_c(
      input yval_t authority, input logic [11:0] offset, input logic [4:0] bytes,
      input logic need_read, input logic need_write, input logic is_block, input logic block_whole,
      input logic translation_active, input logic a_hi);
    ydrv_t d;
    logic ef, ok, wide, e50, kw1;
    logic [YMW-1:0] b, t;
    logic [6:0] sh;
    logic [XLEN-1:0] addr, mask, ea, s, s1, bsh, tsh, el, nl;
    logic [XLEN:0] t65;
    logic [12:0] k, k1;
    logic [13:0] z, z2;
    logic xones, xzero, ones62, zero62, a63, amax, azero;
    logic de_p, de_n, dn_p, dn_n, cb_p, cb_n, ct_p, ct_n, wrap_p, wrap_n;
    logic bh65, th0w, th0w1, flip, top64, end64, infinite;
    logic [6:0] de, dn, cb, ct, qe, qb, qt, dEB, dNT, dET, dTB;
    logic el_ge, nl_le, nl_zero, blk_ge_b, blk_eq_b, blk_lt_t, blk_eq_t;
    logic ge_base, le_top, end_le, from_base, at_base, below_top, at_top, top_gt_base;
    logic every, any_b, va_ok;
    d = ydrv(authority);
    addr = authority.addr;
    ef = authority.meta[YMetaEF];
    b = {authority.meta[13:3], ef ? authority.meta[2:0] : 3'b000};
    t = {d.t_msb, authority.meta[25:17], ef ? authority.meta[16:14] : 3'b000};
    ok = authority.ctag && !authority.meta[YMetaCT] && !d.malformed;
    sh = 7'(d.e) + 7'(YMW);
    // E >= 50: no address bits above the window (sh >= 64).
    wide = (d.e >= 6'd50);
    e50 = (d.e == 6'd50);
    kw1 = (sh == 7'd63);  // one address bit above the window
    // The window: bits below sh.
    for (int i = 0; i < XLEN; i++) mask[i] = (7'(i) < sh);
    // The authority's address: the bits of the window above the low 12 (all
    // ones, all zeros), and the bits above the window.
    xones = &(addr[XLEN-1:12] | ~mask[XLEN-1:12]);
    xzero = ~|(addr[XLEN-1:12] & mask[XLEN-1:12]);
    ones62 = &(addr[XLEN-2:0] | mask[XLEN-2:0]);
    zero62 = ~|(addr[XLEN-2:0] & ~mask[XLEN-2:0]);
    a63 = addr[XLEN-1];
    amax = a63 && ones62;
    azero = !a63 && zero62;
    // The offset and the access's end: the carries of the low 12 bits.
    k = {offset[11], offset} + 13'(bytes);
    k1 = k - 13'd1;
    z = {2'b00, addr[11:0]} + {{2{offset[11]}}, offset};
    z2 = {2'b00, addr[11:0]} + {k[12], k};
    de_p = (z[13:12] == 2'b01) && xones;
    de_n = z[13] && xzero;
    dn_p = (z2[13:12] == 2'b01) && xones;
    dn_n = z2[13] && xzero;
    // The corrections of the bounds (ybounds_cand, selected by a_hi).
    cb_p = !a_hi && d.b_hi;
    cb_n = a_hi && !d.b_hi;
    ct_p = !a_hi && d.t_hi;
    ct_n = a_hi && !d.t_hi;
    de = de_p ? 7'd1 : (de_n ? 7'h7f : 7'd0);
    dn = dn_p ? 7'd1 : (dn_n ? 7'h7f : 7'd0);
    cb = cb_p ? 7'd1 : (cb_n ? 7'h7f : 7'd0);
    ct = ct_p ? 7'd1 : (ct_n ? 7'h7f : 7'd0);
    // Wraps of A: the access's address past 2^64 or below 0; the base's
    // high part (64 - sh bits) and the top's (65 - sh bits), with the top's
    // bit-64 correction (ybounds_cand's flip of top[64]).
    wrap_p = amax && de_p;
    wrap_n = azero && de_n;
    qe = wrap_n ? 7'd1 : (wrap_p ? 7'h7f : 7'd0);
    qb = (azero && cb_n) ? 7'd1 : ((amax && cb_p) ? 7'h7f : 7'd0);
    bh65 = cb_p ? (a63 ^ ones62) : (cb_n ? (a63 ^ zero62) : a63);
    th0w1 = ct_p ? (a63 ^ ones62) : (ct_n ? (a63 ^ zero62) : a63);
    th0w = (amax && ct_p) || (azero && ct_n);
    flip = 2'({th0w, th0w1} - {1'b0, bh65}) >= 2'd2;
    qt = ((azero && ct_n) ? 7'd2 : 7'd0) + (flip ? (th0w ? 7'h7f : 7'd1) : 7'd0);
    // Each difference of high parts: q times 2^(64-sh), read as 2 or 4
    // (|d - c| <= 2), plus d - c.
    dEB = (kw1 ? 7'(qe - qb) << 1 : 7'(qe - qb) << 2) + de - cb;
    dNT = (kw1 ? 7'(qe - qt) << 1 : 7'(qe - qt) << 2) + dn - ct;
    dET = (kw1 ? 7'(qe - qt) << 1 : 7'(qe - qt) << 2) + de - ct;
    dTB = (kw1 ? 7'(qt - qb) << 1 : 7'(qt - qb) << 2) + ct - cb;
    // The adders, and the comparisons of the window bits with the mantissas.
    ea = addr + {{(XLEN - 12) {offset[11]}}, offset};
    s = addr + {{(XLEN - 13) {k[12]}}, k};
    s1 = addr + {{(XLEN - 13) {k1[12]}}, k1};
    bsh = XLEN'(b) << d.e;
    tsh = XLEN'(t) << d.e;
    t65 = (XLEN + 1)'(t) << d.e;
    el = ea & mask;
    nl = s & mask;
    el_ge = (el >= bsh);
    nl_le = (nl <= tsh);
    nl_zero = (nl == '0);
    blk_ge_b = (el[XLEN-1:CboBlockLog2] >= bsh[XLEN-1:CboBlockLog2]);
    blk_eq_b = (el[XLEN-1:CboBlockLog2] == bsh[XLEN-1:CboBlockLog2]);
    blk_lt_t = (el[XLEN-1:CboBlockLog2] < tsh[XLEN-1:CboBlockLog2]);
    blk_eq_t = (el[XLEN-1:CboBlockLog2] == tsh[XLEN-1:CboBlockLog2]);
    if (!wide) begin
      top64 = 1'b0;
      ge_base = (!dEB[6] && (dEB != '0)) || ((dEB == '0) && el_ge);
      le_top = dNT[6] || ((dNT == '0) && nl_le);
      end64 = (!wrap_p && !wrap_n && amax && dn_p) || (wrap_n && !dn_p && !dn_n);
      from_base = (!dEB[6] && (dEB != '0)) || ((dEB == '0) && blk_ge_b);
      at_base = (dEB == '0) && blk_eq_b;
      below_top = dET[6] || ((dET == '0) && blk_lt_t);
      at_top = (dET == '0) && blk_eq_t;
      top_gt_base = (!dTB[6] && (dTB != '0)) || ((dTB == '0) && (t > b));
      infinite = 1'b0;
    end else begin
      top64 = e50 ? ((a_hi ^ d.t_hi) ^ (2'({a_hi ^ d.t_hi, t[YMW-1]} - {1'b0, b[YMW-1]}) >= 2'd2)) :
                    t65[XLEN];
      end64 = (dn_p && !de_p && !de_n) || (!dn_p && !dn_n && de_n);
      ge_base = el_ge;
      le_top = (!end64 && top64) || ((end64 == top64) && nl_le);
      from_base = blk_ge_b;
      at_base = blk_eq_b;
      below_top = top64 || blk_lt_t;
      at_top = !top64 && blk_eq_t;
      top_gt_base = top64 || (tsh > bsh);
      // E = 50 never: T << 50 stops below bit 64.
      infinite = !d.malformed && (bsh == '0) && t65[XLEN];
    end
    end_le = !end64 || nl_zero;
    va_ok  = sv39_va_canonical(ea) && end_le && sv39_va_canonical(s1);
    every  = from_base && (!at_base || (bsh[CboBlockLog2-1:0] == '0)) && below_top;
    any_b  = top_gt_base && (below_top || (at_top && (tsh[CboBlockLog2-1:0] != '0))) && from_base;
    if (is_block)
      yaccess_rel_ok_c = ok && (!need_read || authority.meta[YMetaApLo+2]) &&
          authority.meta[YMetaApLo+1] &&
          (infinite || ((block_whole ? every : any_b) && (!translation_active || sv39_va_canonical(
          ea
      ))));
    else
      yaccess_rel_ok_c = ok && (!need_read || authority.meta[YMetaApLo+2]) &&
          (!need_write || authority.meta[YMetaApLo+1]) &&
          (infinite || (ge_base && le_top && end_le && (!translation_active || va_ok)));
  endfunction
  function automatic logic yaccess_rel_ok(input yval_t authority, input logic [11:0] offset,
                                          input logic [4:0] bytes, input logic need_read,
                                          input logic need_write, input logic is_block,
                                          input logic block_whole, input logic translation_active);
    ydrv_t d;
    logic a_hi, ok0, ok1;
    d = ydrv(authority);
    // ybounds_cand's choice: the bounds are those of candidate 1.
    a_hi = (YMW'(authority.addr >> d.e) < d.r);
    ok0 = yaccess_rel_ok_c(
        authority,
        offset,
        bytes,
        need_read,
        need_write,
        is_block,
        block_whole,
        translation_active,
        1'b0
    );
    ok1 = yaccess_rel_ok_c(
        authority,
        offset,
        bytes,
        need_read,
        need_write,
        is_block,
        block_whole,
        translation_active,
        1'b1
    );
    yaccess_rel_ok = a_hi ? ok1 : ok0;
  endfunction

  // ---------------------------------------------------------------------------
  // The capability field of the Sv39 PTE (riscv-cheri "The pte.rvy Field" and
  // "Svyrg")
  // ---------------------------------------------------------------------------
  // PTE bits 58:55. While mstatus.YRGE is clear only bit 58 (Y) has meaning
  // and bits 57:55 are reserved; while it is set (Svyrg) the four bits are
  // YD, YW, YRG and YR. The field is reserved in a non-leaf PTE. Bits 60:59
  // and 54 stay reserved.
  localparam int unsigned PteRvyLsb = 55;
  localparam int unsigned PteRvyBits = 4;
  localparam int unsigned YPteYr = 0;  // capability readable
  localparam int unsigned YPteYrg = 1;  // capability read generation
  localparam int unsigned YPteYw = 2;  // capability writable
  localparam int unsigned YPteYd = 3;  // capability dirty
  localparam int unsigned YPteY = 3;  // capability access enable (YRGE clear)
  // mstatus and sstatus fields of Svyrg.
  localparam int unsigned MstatusYrgeBit = 59;
  localparam int unsigned MstatusSyrgBit = 60;
  localparam int unsigned MstatusUyrgBit = 61;
  // Svyrg is part of every RVY build. Its logic tests this constant alone, so
  // a build switch would change only this line.
  localparam bit RVYSvyrg = RVY;

  // Beside ptw_resp_t on the walk response path, driven only with RVY. rvy is
  // the leaf's capability field whenever the response carries a leaf payload.
  // leaf_a0 marks a DFAULT_PAGE response whose only reason is the Svade A = 0
  // test of an otherwise valid, aligned leaf; the response then carries that
  // leaf's payload, because the U test and the capability-store tests come
  // before the A test. Such a response is never installed.
  typedef struct packed {
    logic leaf_a0;
    logic [PteRvyBits-1:0] rvy;
  } ptw_rvy_t;

  // Which CHERI cause a DFAULT_PAGE result of the data MMU is: the CHERI
  // Store/AMO Page Fault (36), the CHERI Load Capability Fault (35), or
  // neither (an ordinary page fault).
  typedef enum logic [1:0] {
    YPTE_FAULT_NONE  = 2'd0,
    YPTE_FAULT_STORE = 2'd1,
    YPTE_FAULT_LOAD  = 2'd2
  } ypte_fault_e;

  // The fields hold the encodings of data_fault_kind_e and ypte_fault_e as
  // plain bits (YFk*, YPf*): Yosys's frontend cannot resolve an enum item
  // inside a package function that a module in another file calls.
  localparam bit [1:0] YFkNone   = 2'd0;  // DFAULT_NONE
  localparam bit [1:0] YFkPage   = 2'd2;  // DFAULT_PAGE
  localparam bit [1:0] YFkAccess = 2'd3;  // DFAULT_ACCESS
  localparam bit [1:0] YPfNone   = 2'd0;  // YPTE_FAULT_NONE
  localparam bit [1:0] YPfStore  = 2'd1;  // YPTE_FAULT_STORE
  localparam bit [1:0] YPfLoad   = 2'd2;  // YPTE_FAULT_LOAD
  typedef struct packed {
    logic [1:0] fault;
    logic [1:0] y_fault;
    logic load_clear;  // clean, and a capability loaded through the page loses its tag
  } ypte_verdict_t;

  // Step 7 checks permission to store a set tag on every page, including
  // mappings whose physical target cannot hold tags. Only the later dirty
  // check depends on tag storage.
  function automatic logic ypte_store_refused(input logic [PteRvyBits-1:0] rvy, input logic yrge);
    begin
      ypte_store_refused = (RVYSvyrg && yrge) ? !rvy[YPteYw] : !rvy[YPteY];
    end
  endfunction
  // Step 10 without hardware dirty updates: capability dirty tracking refuses
  // the same store on a page whose YD is clear.
  function automatic logic ypte_store_not_dirty(input logic [PteRvyBits-1:0] rvy, input logic yrge,
                                                input logic tag_mem);
    begin
      ypte_store_not_dirty = RVYSvyrg && yrge && tag_mem && !rvy[YPteYd];
    end
  endfunction
  // A capability load through a page of a stale read generation. The
  // generation compared is UYRG for a user page and SYRG otherwise.
  function automatic logic ypte_load_stale(input logic [PteRvyBits-1:0] rvy, input logic u,
                                           input logic yrge, input logic tag_mem, input logic uyrg,
                                           input logic syrg);
    begin
      ypte_load_stale = RVYSvyrg && yrge && tag_mem && rvy[YPteYr] &&
          (rvy[YPteYrg] != (u ? uyrg : syrg));
    end
  endfunction
  // A capability loaded through the page is written with its tag clear.
  function automatic logic ypte_load_clear(input logic [PteRvyBits-1:0] rvy, input logic yrge,
                                           input logic tag_mem);
    begin
      ypte_load_clear = (RVYSvyrg && yrge) ? (tag_mem && !rvy[YPteYr] && !rvy[YPteYrg]) :
          !rvy[YPteY];
    end
  endfunction

  // What one leaf PTE decides for one data access, in the order of the
  // translation algorithm (riscv-cheri, pte.rvy and Svyrg). The leaf is valid
  // and aligned; a0 says its A bit is clear. tag_mem: the page maps memory
  // that holds capability tags. pma_ok: every physical-address test passes
  // for this access. store: the access needs store permission. y_store_tag: a
  // capability store whose stored tag is set. y_load_c: a capability load
  // whose authority grants C. y_cap: a capability-width access. The data MMU
  // forms the same result in a faster shape and is checked against this.
  function automatic ypte_verdict_t ypte_leaf_verdict(
      input logic [PteRvyBits-1:0] rvy, input logic r, input logic w, input logic x, input logic u,
      input logic d, input logic a0, input logic tag_mem, input logic pma_ok, input logic store,
      input logic y_cap, input logic y_store_tag, input logic y_load_c, input logic priv_u,
      input logic sum, input logic mxr, input logic yrge, input logic uyrg, input logic syrg);
    ypte_verdict_t v;
    begin
      v.fault = YFkNone;
      v.y_fault = YPfNone;
      v.load_clear = 1'b0;
      if (!(u ? (priv_u || sum) : !priv_u)) begin
        v.fault = YFkPage;
      end else if (y_store_tag && !rvy[(RVYSvyrg && yrge) ? YPteYw : YPteY]) begin
        // Select the required bit independently of the hardware helper.
        v.fault   = YFkPage;
        v.y_fault = YPfStore;
      end else if (store ? !w : !(r || (mxr && x))) begin
        v.fault = YFkPage;
      end else if (y_store_tag && ypte_store_not_dirty(rvy, yrge, tag_mem)) begin
        v.fault   = YFkPage;
        v.y_fault = YPfStore;
      end else if (a0 || (store && !d)) begin
        v.fault = YFkPage;
      end else if (!pma_ok) begin
        v.fault = YFkAccess;
      end else if (y_load_c && ypte_load_stale(rvy, u, yrge, tag_mem, uyrg, syrg)) begin
        v.fault   = YFkPage;
        v.y_fault = YPfLoad;
      end else begin
        v.load_clear = y_cap && ypte_load_clear(rvy, yrge, tag_mem);
      end
      ypte_leaf_verdict = v;
    end
  endfunction

  // Whether a carried value is well formed: its derived fields are those of
  // its metadata. This is the invariant of every register value. A
  // tagged capability may fail integrity: a capability load keeps
  // the tag of one it reads from memory ("This instruction can propagate
  // valid capabilities which fail integrity checks", insns/load_32bit_cap),
  // and its derived fields then carry the malformed flag, so every use of it
  // as an authority, a bound or a PCC faults or clears the tag. Every scalar
  // is well formed. Always true without RVY.
  function automatic logic val_is_wellformed(input logic [ValW-1:0] v);
    yval_t y;
    y = yval_t'(YValW'(v));
    val_is_wellformed = !RVY || (ydrv(y) == yderive(y.meta));
  endfunction

  // Whether a carried value's capability tag, if set, implies integrity: the
  // stronger invariant of the holders that drop the tag of a malformed value
  // on every write (the capability CSRs, cap_full_write in rvy_csr_caps, and
  // the PCC). It is not an invariant of register values. Always true
  // without RVY.
  function automatic logic val_tag_has_integrity(input logic [ValW-1:0] v);
    yval_t y;
    ydrv_t d;
    y = yval_t'(YValW'(v));
    d = yderive(y.meta);
    val_tag_has_integrity = !RVY || !(y.ctag && d.malformed);
  endfunction

  // The program counter capability without its address, which is the PC:
  // metadata, its derived fields (not XORed) and the capability tag.
  typedef struct packed {
    logic [YMetaW-1:0] meta;
    ydrv_t             drv;
    logic              ctag;
  } ypcc_t;
  localparam int unsigned YPccW = YMetaW + YDrvW + 1;  // $bits(ypcc_t)
  localparam ypcc_t YPccRoot = {YRootMeta, YDrvZero, 1'b1};
  // A null capability in the same form: zero metadata, the derived fields of
  // zero metadata, no capability tag.
  localparam ypcc_t YPccNull = {YMetaW'(0), YDrvZero, 1'b0};

  // ---------------------------------------------------------------------------
  // The live PCC: fetch check, capability jumps, links and AUIPC
  // ---------------------------------------------------------------------------
  // rvy_pcc installs a new PCC only at a commit that discards every younger
  // instruction (a trap, an xRET, Debug Mode entry, or a capability JALR
  // that redirects at commit). So every instruction in flight was fetched,
  // decoded and dispatched under the PCC rvy_pcc holds, and the helpers
  // below read that one PCC.

  // The metadata bits a capability JALR's target capability is compared on
  // to decide whether it installs a new PCC. Every bit is compared, the
  // Zyhybrid pointer-mode bit YMetaP among them.
  localparam logic [YMetaW-1:0] YPccMetaMask = '1;

  // The fetch-check operands of an installed PCC, decoded once from its
  // address and metadata when it is installed: its bounds, whether it may be
  // fetched from at all (capability tag set, unsealed, X, not malformed),
  // whether its bounds are infinite (base 0 and top at least 2^XLEN), and
  // whether a parcel at address 0 is in bounds (base 0 and top at least 2).
  typedef struct packed {
    logic [XLEN:0]   top;
    logic [XLEN-1:0] base;
    logic            ok;
    logic infinite;
    logic            wrap_ok;
  } ypcc_chk_t;

  function automatic ypcc_chk_t ypcc_chk(input logic [XLEN-1:0] addr, input ypcc_t p);
    ypcc_chk_t chk;
    ybounds_t  b;
    b = ybounds(addr, p.meta, p.drv);
    chk.top = b.top;
    chk.base = b.base;
    chk.ok = p.ctag && !p.meta[YMetaCT] && p.meta[YMetaX] && !p.drv.malformed;
    chk.infinite = (b.base == '0) && b.top[XLEN];
    chk.wrap_ok = (b.base == '0) && (b.top >= (XLEN + 1)'(2));
    ypcc_chk = chk;
  endfunction

  // ypcc_chk('0, YPccRoot), the reset value of rvy_pcc's check operands. It is
  // written out because the native Yosys reader cannot evaluate the function
  // as a constant. rvy_pcc's p_chk_matches_pcc compares the two after reset.
  localparam ypcc_chk_t YPccRootChk = {1'b1, XLEN'(0), XLEN'(0), 1'b1, 1'b1, 1'b1};

  // The PCC check of the instruction at pc (cheri_fetch_addr_check in the
  // Sail): {first parcel fails, second parcel fails}. The first parcel needs
  // the PCC to allow fetching and [pc, pc + 2) in bounds; the second needs
  // only [pc + 2, pc + 4) in bounds, its address taken modulo 2^XLEN. Under
  // fetch translation a parcel at an invalid (non-canonical Sv39) address
  // also fails unless the bounds are infinite (riscv-priv-integration.adoc,
  // "Invalid Virtual Address Handling": the bounds cannot be decoded there,
  // and a jump or branch to such an address clears the PCC's tag).
  function automatic logic [1:0] ypcc_fetch_fault(input ypcc_chk_t c, input logic [XLEN-1:0] pc,
                                                  input logic translation_active);
    logic [XLEN+1:0] room;
    logic va_check, lo_ok, hi_ok;
    room = {1'b0, c.top} - {2'b00, pc};
    va_check = translation_active && !c.infinite;
    lo_ok = c.ok && (pc >= c.base) && !room[XLEN+1] && (room[XLEN:1] != '0) &&
        !(va_check && !sv39_va_canonical(pc));
    hi_ok = ((&pc[XLEN-1:1]) ? c.wrap_ok : (!room[XLEN+1] && (room[XLEN:2] != '0))) &&
        !(va_check && !sv39_va_canonical(pc + XLEN'(2)));
    ypcc_fetch_fault = {!lo_ok, !hi_ok};
  endfunction

  // Whether the PCC check decides an instruction's fetch fault (cause 32),
  // given the IF fault (cause 1 or 12) of the same instruction, in the order
  // the Sail fetches: first parcel's PCC check, its translation, the second
  // parcel's PCC check (a 32-bit instruction only), its translation.
  function automatic logic ypcc_fetch_cheri(input logic [1:0] lohi, input logic if_fault,
                                            input logic if_fault_hi, input logic compressed);
    ypcc_fetch_cheri = lohi[1] || (!(if_fault && !if_fault_hi) && !compressed && lohi[0]);
  endfunction

  // The same decision at commit, for an entry that carries cause 1 or 12 with
  // its trap value: hi is set when that value is pc + 2. The front end marks
  // an instruction whose fault the PCC check alone raised with an access
  // fault on its second parcel (value pc + 2), so this needs neither the IF
  // verdict nor the instruction size (a fault on the second parcel implies
  // a 32-bit instruction).
  function automatic logic ypcc_commit_cheri(input logic [1:0] lohi, input logic hi);
    ypcc_commit_cheri = lohi[1] || (hi && lohi[0]);
  endfunction

  // A capability JALR's target capability before its address is set
  // (JALR_capmode in the Sail): a sentry is unsealed when the offset is zero
  // and the source address even.
  function automatic logic [YMetaW-1:0] yjalr_meta(input logic [YMetaW-1:0] meta, input logic addr0,
                                                   input logic imm_zero);
    yjalr_meta = meta;
    if (!addr0 && imm_zero) yjalr_meta[YMetaCT] = 1'b0;
  endfunction

  // Its capability tag once its address is set to target (setCapAddrChecked):
  // cleared for a sealed or malformed capability and for an unrepresentable
  // target. The invalid-address rule is applied where the target's bounds are
  // decoded (rvy_pcc).
  function automatic logic yjalr_tag(input logic [YMetaW-1:0] meta, input ydrv_t d,
                                     input logic ctag, input logic [XLEN-1:0] addr,
                                     input logic [XLEN-1:0] target);
    yjalr_tag = ctag && !meta[YMetaCT] && !d.malformed && yrep_set(addr, target, d);
  endfunction

  // Whether a capability JALR leaves the PCC as it is, apart from its
  // address: both capability tags set, the same metadata under YPccMetaMask,
  // the source address within the PCC's representable range (so the bounds
  // decode the same) and the target representable and even. Anything else is
  // treated as a change, which costs a redirect at commit but is never wrong.
  // pcc_addr is an address the PCC's bounds decode at.
  function automatic logic yjalr_pcc_same(input yval_t cs1, input logic [XLEN-1:0] imm,
                                          input logic [XLEN-1:0] sum, input ypcc_t pcc,
                                          input logic [XLEN-1:0] pcc_addr);
    yjalr_pcc_same = cs1.ctag && pcc.ctag &&
        (((yjalr_meta(cs1.meta, cs1.addr[0], imm == '0) ^ pcc.meta) & YPccMetaMask) == '0) &&
        yrep_set(pcc_addr, cs1.addr, pcc.drv) && yrep_inc(cs1.addr, imm, sum, pcc.drv) && !sum[0];
  endfunction

  // The upper part of a link capability (JAL_capmode, JALR_capmode): the PCC
  // sealed as a sentry, with the fall-through address. The Sail asserts the
  // fall-through address is representable and the PCC unsealed: an
  // instruction that passed the fetch check has both, so the PCC's capability
  // tag is taken as it is.
  function automatic logic [YValW-1:XLEN] ylink_hi(input ypcc_t pcc);
    logic [YMetaW-1:0] meta;
    meta = pcc.meta;
    meta[YMetaCT] = 1'b1;
    ylink_hi = {pcc.drv ^ YDrvZero, pcc.ctag, meta};
  endfunction

  // AUIPC's result (AUIPC_capmode): the PCC with its address set to
  // pc + offset, the capability tag cleared if that is unrepresentable.
  function automatic yval_t yauipc_result(input ypcc_t pcc, input logic [XLEN-1:0] pc,
                                          input logic [XLEN-1:0] offset,
                                          input logic [XLEN-1:0] target);
    yauipc_result = {
      pcc.drv ^ YDrvZero, pcc.ctag && yrep_sum(pc, offset, target, pcc.drv), pcc.meta, target
    };
  endfunction

  // CDB arbiter input slots
  localparam int unsigned NumFus = 8;

  // ---------------------------------------------------------------------------
  // Functional Unit Enumeration and RS Assignment
  // ---------------------------------------------------------------------------
  // Identifies the CDB input slot for a completion. The CDB arbiter indexes
  // grants by slot and tags each broadcast with that slot. Dispatch routes
  // by rs_type_e.
  // Slot 5 uses i_fu_complete_5 when no vector-config result is valid.
  // Slot 6 gives i_fu_complete_6 priority over pipelined FP results. cpu_ooo
  // connects that input to the vector unit's scalar results and ROB-head
  // completions.

  typedef enum logic [2:0] {
    FU_ALU    = 3'd0,  // Integer ALU pipe 0 (ADD, SUB, AND, OR, XOR, SLT, branches)
    FU_MUL    = 3'd1,  // Integer multiplier
    FU_DIV    = 3'd2,  // Integer divider
    FU_MEM    = 3'd3,  // Load/store unit (both INT and FP)
    FU_FP_ADD = 3'd4,  // fp_engine and fp_div_unit (every FP operation not pipelined)
    FU_FP_MUL = 3'd5,  // Vector configuration when VECTOR is enabled
    FU_FP_DIV = 3'd6,  // fp_fma_pipe (FADD, FSUB, FMUL, FMA), through fp_shim's FIFO
    FU_ALU2   = 3'd7   // Integer ALU pipe 1 (plain ALU ops only; branches stay on pipe 0)
  } fu_type_e;

  // The units whose result can be a capability: the divider slot carries the
  // RVY capability unit's results, the integer ALUs execute the address
  // arithmetic, and the memory unit completes capability loads (the load
  // queue checks that every other load's value is a scalar). Every other
  // unit broadcasts a scalar.
  function automatic logic fu_produces_capability(input logic [2:0] fu_type);
    fu_produces_capability = RVY &&
        ((fu_type == 3'd2) || (fu_type == 3'd0) || (fu_type == 3'd7) ||  // FU_DIV, FU_ALU, FU_ALU2
    (fu_type == 3'd3));  // FU_MEM
  endfunction

  // Reservation station type (for dispatch routing)
  typedef enum logic [2:0] {
    RS_INT  = 3'd0,  // INT_RS: Integer ALU ops, branches, CSR
    RS_MUL  = 3'd1,  // MUL_RS: integer and carry-less multiply, divide
    RS_MEM  = 3'd2,  // MEM_RS: All loads/stores (INT and FP)
    RS_FP   = 3'd3,  // FP_RS: every FP compute operation (3 sources)
    RS_NONE = 3'd6   // No RS needed (JAL, WFI, MRET/SRET/DRET; ROB only)
  } rs_type_e;

  // ---------------------------------------------------------------------------
  // Reorder Buffer Interface Structures
  // ---------------------------------------------------------------------------
  // Low five bits of Exc* (ExcBreakpoint -> 3, ExcStorePageFault -> 15).
  // Also holds internal ExcMemReplay (24), substituted at the ROB head.
  // The ROB tracks synchronous exceptions; trap_unit handles interrupts.
  // cpu_ooo zero-extends this cause for trap_unit.
  localparam int unsigned ExcCauseWidth = 5;

  typedef logic [ExcCauseWidth-1:0] exc_cause_t;

  // RVY: the CHERI causes 32 to 36 do not fit exc_cause_t. Inside the core
  // they travel as 16 to 20, which no other cause uses (like ExcMemReplay,
  // these codes are never architecturally visible), and exc_cause_arch gives
  // the architectural cause where cpu_ooo hands it to trap_unit.
  localparam exc_cause_t ExcCodeCheriInstrFault = 5'd16;  // ExcCheriInstrFault (32)
  localparam exc_cause_t ExcCodeCheriLoadFault = 5'd17;  // ExcCheriLoadFault (33)
  localparam exc_cause_t ExcCodeCheriStoreFault = 5'd18;  // ExcCheriStoreFault (34)
  localparam exc_cause_t ExcCodeCheriPteLoadFault = 5'd19;  // ExcCheriPteLoadFault (35)
  localparam exc_cause_t ExcCodeCheriPteStoreFault = 5'd20;  // ExcCheriPteStoreFault (36)

  function automatic logic [XLEN-1:0] exc_cause_arch(input exc_cause_t cause);
    exc_cause_arch = (RVY && (cause[4:3] == 2'b10) && (cause[2:0] <= 3'd4)) ?
        (ExcCheriInstrFault | XLEN'(cause[2:0])) : XLEN'(cause);
  endfunction

  // xtval of a synchronous exception at the ROB head; cpu_ooo ("xtval for
  // synchronous exceptions") says where each source comes from. A data
  // misaligned, page or access fault reports its address after the
  // pointer-masking transform (pm_tval) under mode and virt.
  function automatic logic [XLEN-1:0] exception_tval(
      input exc_cause_t cause, input logic [XLEN-1:0] pc, input logic [XLEN-1:0] value,
      input logic bus_fault, input logic [XLEN-1:0] bus_fault_va, input logic [31:0] insn,
      input pm_mode_t mode, input logic virt);
    unique case (cause)
      // Breakpoint: the breakpoint instruction's own (virtual) address.
      ExcBreakpoint[ExcCauseWidth-1:0]: exception_tval = pc;
      // Instruction access and page faults: the address of the faulting
      // portion of the instruction, parked in the entry's value slot.
      ExcInstrAccessFault[ExcCauseWidth-1:0], ExcInstrPageFault[ExcCauseWidth-1:0]:
      exception_tval = value;
      // Misaligned and data page faults: the faulting data address, parked
      // in the entry's value slot.
      ExcLoadAddrMisalign[ExcCauseWidth-1:0], ExcStoreAddrMisalign[ExcCauseWidth-1:0],
          ExcLoadPageFault[ExcCauseWidth-1:0], ExcStorePageFault[ExcCauseWidth-1:0]:
      exception_tval = pm_tval(value, mode, virt);
      // Data access faults: a bus-response fault takes the issue address
      // from the bus-fault table, which holds it after the base transform.
      ExcLoadAccessFault[ExcCauseWidth-1:0], ExcStoreAccessFault[ExcCauseWidth-1:0]:
      exception_tval = pm_tval(bus_fault ? bus_fault_va : value, mode, virt);
      ExcIllegalInstr[ExcCauseWidth-1:0]: exception_tval = XLEN'(insn);
      default: exception_tval = '0;
    endcase
    // RVY: a CHERI load or store/AMO access fault, and the CHERI Load
    // Capability Fault and Store/AMO Page Fault of the page tables (35, 36;
    // riscv-priv-integration.adoc:305-312), report the virtual
    // address of the access, parked in the entry's value slot like a page
    // fault's. A CHERI instruction access fault reports zero (the default
    // above); xepc has its address. Pointer masking reaches them with
    // Zyhybrid only.
`ifdef FROST_RVY_HYBRID
    if ((cause == ExcCodeCheriLoadFault) || (cause == ExcCodeCheriStoreFault) ||
        (cause == ExcCodeCheriPteLoadFault) || (cause == ExcCodeCheriPteStoreFault))
      exception_tval = pm_tval(value, mode, virt);
`else
    if (RVY && ((cause == ExcCodeCheriLoadFault) || (cause == ExcCodeCheriStoreFault) ||
                (cause == ExcCodeCheriPteLoadFault) || (cause == ExcCodeCheriPteStoreFault)))
      exception_tval = value;
`endif
  endfunction

  // The pointer-masking mode exception_tval applies for a cause, Off for a
  // cause that reports no data address. pm_tval under Off is the identity,
  // so pm_tval(exception_tval(cause, ..., EnvcfgPmmOff, virt),
  // exception_tval_pm_mode(cause, mode), virt) equals exception_tval(cause,
  // ..., mode, virt): the trap unit registers the untransformed value with
  // this mode and applies the transform after its register.
  function automatic logic [1:0] exception_tval_pm_mode(input exc_cause_t cause,
                                                        input pm_mode_t mode);
    unique case (cause)
      ExcLoadAddrMisalign[ExcCauseWidth-1:0], ExcStoreAddrMisalign[ExcCauseWidth-1:0],
          ExcLoadPageFault[ExcCauseWidth-1:0], ExcStorePageFault[ExcCauseWidth-1:0],
          ExcLoadAccessFault[ExcCauseWidth-1:0], ExcStoreAccessFault[ExcCauseWidth-1:0]:
      exception_tval_pm_mode = mode;
`ifdef FROST_RVY_HYBRID
      ExcCodeCheriLoadFault, ExcCodeCheriStoreFault, ExcCodeCheriPteLoadFault,
          ExcCodeCheriPteStoreFault:
      exception_tval_pm_mode = mode;
`endif
      default: exception_tval_pm_mode = EnvcfgPmmOff;
    endcase
  endfunction

  // Reorder Buffer interface signals (for module ports)
  typedef struct packed {
    logic alloc_valid;  // Request Reorder Buffer allocation
    logic [XLEN-1:0] pc;
    rs_type_e rs_type;
    logic dest_rf;
    logic [RegAddrWidth-1:0] dest_reg;
    logic dest_valid;
    logic is_store;
    logic is_fp_store;
    // Any F/D instruction, including flagless integer results (FMV.X/FCLASS).
    // ROB allocation checks FS==Off; FP CSRs are classified by csr_addr.
    logic is_fp_instruction;
    // An F/D instruction whose rm field selects the dynamic rounding mode
    // (rm = 111). The ROB marks it illegal at allocation while frm holds a
    // reserved value (5 to 7).
    logic fp_dyn_rm;
    logic is_branch;
    logic predicted_taken;
    logic [XLEN-1:0] predicted_target;  // BTB/RAS predicted target
    logic [XLEN-1:0] branch_target;  // Architectural taken target when known at dispatch
    logic is_call;
    logic is_return;
    // PC+2/PC+4, stored as fall-through for every instruction and as the
    // FLEN-wide result for JAL/JALR at allocation. JAL is done immediately;
    // JALR waits for execute to resolve its target.
    logic [XLEN-1:0] link_addr;
    logic is_jal;  // JAL: can mark done=1 at dispatch
    logic is_jalr;  // JALR: must wait for execute to resolve target
    logic is_csr;
    logic is_fence;
    logic is_fence_i;
    logic is_wfi;
    logic is_mret;  // Any xRET (SRET and DRET set this too and ride the MRET machinery)
    // SRET/DRET use is_mret; SFENCE.VMA uses is_fence_i. Allocation records
    // legality faults; these qualifiers select the return/synchronization path.
    logic is_sret;
    logic is_dret;
    logic is_sfence_vma;
    logic is_amo;
    logic is_lr;
    logic is_sc;
    logic is_compressed;  // Compressed (16-bit) instruction
    // CSR info (stored in ROB entry for commit-time serialized execution)
    // Write intent per the Zicsr rules: CSRRW/CSRRWI always write; the
    // set/clear forms write only when the rs1/uimm field is nonzero. A
    // write-intending access to a read-only CSR (addr[11:10] == 2'b11) is
    // an illegal instruction, folded into the ROB exception state at
    // allocation.
    logic csr_write_intent;
    logic [11:0] csr_addr;
    logic [2:0] csr_op;  // funct3; [1:0] cleared for a CSR with no write intent
    logic [XLEN-1:0] csr_write_data;  // rs1 value or zero-ext immediate
    // FP flags validity
    logic has_fp_flags;  // Instruction produces FP flags
    // vsetvli/vsetivli/vsetvl: retires alone (never beside a second entry)
    // and updates vl and vtype at commit
    logic is_vcfg;
    // Vector arithmetic: retires alone and goes to the
    // vector engine at commit; vec_illegal: illegal under the vtype in
    // effect at its place in program order (decided at dispatch)
    logic is_varith;
    logic vec_illegal;
    // Sstvala: the instruction's raw bits (a compressed parcel zero-extended),
    // xtval for an illegal-instruction exception.
    logic [31:0] insn_bits;
  } reorder_buffer_alloc_req_t;

  typedef struct packed {
    logic                             alloc_ready;  // Reorder Buffer can accept allocation
    logic [ReorderBufferTagWidth-1:0] alloc_tag;    // Allocated Reorder Buffer entry index
    logic                             full;         // Reorder Buffer is full
  } reorder_buffer_alloc_resp_t;

  // CDB write to Reorder Buffer for ALU, FPU and load results. Branch/jump
  // completion uses reorder_buffer_branch_update_t instead.
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] tag;
    logic [ValW-1:0]                  value;      // Result value to write to Reorder Buffer entry
    logic                             exception;
    exc_cause_t                       exc_cause;
    fp_flags_t                        fp_flags;
  } reorder_buffer_cdb_write_t;

  // Completes conditional branches and JALRs independently of the CDB.
  // Conditional branches never broadcast. JALR broadcasts its link to wake
  // dependents; the ROB already holds that value from allocation.
  typedef struct packed {
    logic                             valid;         // Branch resolution valid
    logic [ReorderBufferTagWidth-1:0] tag;           // Reorder Buffer entry of the branch
    logic                             taken;         // Actual branch outcome
    logic [XLEN-1:0]                  target;        // Actual branch target
    // Computed by branch_resolution:
    //   taken != predicted_taken, or
    //   taken && predicted_taken && target != predicted_target.
    // The target comparison matters only when both predict and resolve taken.
    logic                             mispredicted;
    // JAL never sends this update: allocation records its outcome/target
    // and marks it done. This update completes JALR and conditional branches.
  } reorder_buffer_branch_update_t;

  // Reorder Buffer commit signals. Exposes the serializing-instruction flags
  // so outer control logic can react.
  typedef struct packed {
    logic valid;  // Commit this cycle
    logic [ReorderBufferTagWidth-1:0] tag;  // Reorder Buffer entry being committed
    logic dest_rf;  // 0=INT, 1=FP
    logic [RegAddrWidth-1:0] dest_reg;
    logic dest_valid;  // Has destination register to write
    logic [ValW-1:0] value;
    logic is_store;
    logic is_fp_store;
    logic exception;
    logic [XLEN-1:0] pc;  // PC of the retiring instruction
    exc_cause_t exc_cause;
    fp_flags_t fp_flags;  // FP flags to accumulate
    logic has_fp_flags;  // FP flags are valid (FP compute op, not FP load)
    // Branch misprediction recovery
    logic misprediction;  // Branch mispredicted (raw, not gated by early recovery)
    logic early_recovered;  // Misprediction already handled by early execute-time recovery
    logic has_checkpoint;
    logic [CheckpointIdWidth-1:0] checkpoint_id;
    logic [XLEN-1:0] redirect_pc;  // Correct target on misprediction
    // Branch info (for BTB update and RAS restore at commit)
    logic predicted_taken;  // Front-end predicted this control flow as taken
    logic branch_taken;  // Actual branch outcome
    logic [XLEN-1:0] branch_target;  // Actual branch target
    logic is_branch;  // Conditional branch or jump
    logic is_call;  // Call instruction (for RAS update)
    logic is_return;  // Return instruction (for RAS restore)
    logic is_jal;  // JAL instruction
    logic is_jalr;  // JALR instruction
    // CSR info (for commit-time CSR execution)
    logic [11:0] csr_addr;  // CSR address
    logic [2:0] csr_op;  // funct3; for a CSR, [1:0] = 0 marks a pure read
    logic [XLEN-1:0] csr_write_data;  // CSR write data (rs1 or zero-ext imm)
    // Serializing instruction flags (for outer control logic)
    logic is_csr;  // CSR instruction (Reorder Buffer executes at commit)
    logic is_fence;  // FENCE (SQ must be drained)
    logic is_fence_i;  // FENCE.I (SQ drained, pipeline flush)
    logic is_wfi;  // WFI (stall until interrupt)
    logic is_mret;  // Any xRET (restore status, redirect to mepc/sepc/dpc)
    // Atomic operation flags (for memory ordering and reservation handling)
    logic is_amo;  // AMO instruction (executed at head with SQ empty)
    logic is_lr;  // LR (load-reserved, sets reservation)
    logic is_sc;  // SC (store-conditional, checks reservation)
    logic is_compressed;  // Compressed (16-bit) instruction (for BTB update)
  } reorder_buffer_commit_t;

  typedef struct packed {
    logic rob_empty;
    logic head_wait_total;
    logic head_wait_int;
    logic head_wait_branch;
    logic head_wait_mul;
    logic head_wait_mem_load;
    logic head_wait_mem_store;
    logic head_wait_mem_amo;
    logic head_wait_fp;
    logic commit_blocked_csr;
    logic commit_blocked_fence;
    logic commit_blocked_wfi;
    logic commit_blocked_mret;
    logic commit_blocked_trap;
    // Commit fires and head+1 is valid and done: an upper bound on two-wide
    // retirement opportunities.
    logic head_and_next_done;
    // Head+1 is valid and done, with no full flush. Subtract head_and_next_done
    // to count cycles where finished work waits behind a noncommitting head.
    logic head_plus_one_done;
    // Both head entries pass the two-wide readiness and hazard checks,
    // before applying the widening enable and slot-2 permission.
    logic commit_2_opportunity;
    // An actual two-wide commit, including the widening enable and
    // i_widen_commit_ok (clear during a Debug Mode single step).
    logic commit_2_fire_actual;
    // These mutually exclusive blockers sum to
    // head_and_next_done - commit_2_opportunity:
    //   HeadSerial: head is serial, exceptional, or mispredicted.
    //   NextSerial: head is eligible; head+1 is serial or exceptional, not a branch.
    //   NextBranchMispred: head+1 mispredicted, including early recovery.
    //   NextBranchCorrect: head+1 is a correct branch but remains blocked.
    // Correct branches may retire in slot 2; a persistent NextBranchCorrect
    // count indicates a problem with that path.
    logic commit_2_blocked_head_serial;
    logic commit_2_blocked_next_serial;
    logic commit_2_blocked_next_branch_mispred;
    logic commit_2_blocked_next_branch_correct;
  } rob_perf_events_t;

  // ---------------------------------------------------------------------------
  // RAT Lookup Structure
  // ---------------------------------------------------------------------------

  // RAT lookup result (returned on source register read)
  typedef struct packed {
    logic                             renamed;  // Source is renamed (wait for Reorder Buffer tag)
    logic [ReorderBufferTagWidth-1:0] tag;      // Meaningful only if renamed; otherwise unspecified
    logic [ValW-1:0]                  value;    // Value from regfile if not renamed
  } rat_lookup_t;

  // ---------------------------------------------------------------------------
  // Memory Operation Size Encoding
  // ---------------------------------------------------------------------------
  // Size encoding for memory operations.

  typedef enum logic [1:0] {
    MEM_SIZE_BYTE   = 2'b00,  // 8-bit
    MEM_SIZE_HALF   = 2'b01,  // 16-bit
    MEM_SIZE_WORD   = 2'b10,  // 32-bit
    MEM_SIZE_DOUBLE = 2'b11   // 64-bit (FLD/FSD and RV64 LD/SD/LR.D/SC.D/AMO*.D)
  } mem_size_e;

  // ---------------------------------------------------------------------------
  // Reservation Station Interface Structures
  // ---------------------------------------------------------------------------

  // RS dispatch request (from dispatch unit to RS)
  typedef struct packed {
    logic                             valid;                // Dispatch request valid
    rs_type_e                         rs_type;              // Which RS to dispatch to
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    instr_op_e                        op;
    // Source 1
    logic                             src1_ready;
    logic [ReorderBufferTagWidth-1:0] src1_tag;
    logic [ValW-1:0]                  src1_value;
    // Source 2
    logic                             src2_ready;
    logic [ReorderBufferTagWidth-1:0] src2_tag;
    logic [ValW-1:0]                  src2_value;
    // Source 3 (FMA only)
    logic                             src3_ready;
    logic [ReorderBufferTagWidth-1:0] src3_tag;
    logic [ValW-1:0]                  src3_value;
    // Immediate or precomputed PC value: branch target, AUIPC result,
    // fetch-fault xtval, or JALR link address. JAL's target is also carried
    // here at dispatch, but JAL never enters a station.
    logic [XLEN-1:0]                  imm;
    logic                             use_imm;
    // JALR's 12-bit I-immediate for the execute-time target add, since imm
    // carries its link address. FP operations read their format from bit
    // FpHalfFmtBit. Unused by every other op.
    logic [11:0]                      jalr_imm;
    // FP rounding mode
    logic [2:0]                       rm;
    // Branch info (the precomputed target itself travels in imm, above)
    logic                             predicted_taken;
    logic [XLEN-1:0]                  predicted_target;     // BTB/RAS predicted target
    // ID's target-match result for direct branches. JALR compares its
    // execute-time target against predicted_target instead.
    logic                             predicted_target_ok;
    // Original instruction size before RVC decompression (BTB training image
    // of an early-recovered branch).
    logic                             is_compressed;
    // Memory info
    logic                             is_fp_mem;
    logic                             mem_needs_lq;
    logic                             mem_needs_sq;
    mem_size_e                        mem_size;
    logic                             mem_signed;
    // CSR info
    logic [11:0]                      csr_addr;
    logic [4:0]                       csr_imm;
    // PC and PC+2/PC+4 link. INT stores these and predicted_target in a
    // ROB-tag-indexed side RAM. AUIPC and fetch-fault ALU results use imm.
    logic [XLEN-1:0]                  pc;
    logic [XLEN-1:0]                  link_addr;
    // Early misprediction recovery: checkpoint info and branch type
    logic                             has_checkpoint;
    logic [CheckpointIdWidth-1:0]     checkpoint_id;
    logic                             is_call;
    logic                             is_return;
  } rs_dispatch_t;

  // RS issue signals (from RS to functional unit)
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    instr_op_e                        op;
    logic [ValW-1:0]                  src1_value;
    logic [ValW-1:0]                  src2_value;
    logic [ValW-1:0]                  src3_value;           // For FMA
    logic [XLEN-1:0]                  imm;                  // See rs_dispatch_t.imm
    logic                             use_imm;
    logic [11:0]                      jalr_imm;             // See rs_dispatch_t.jalr_imm
    logic [2:0]                       rm;                   // Rounding mode
    // Direct branches use predicted_target_ok from ID. predicted_target
    // is valid only on INT port 0, read by stage2 tag from the side RAM
    // for JALR's target comparison. The actual PC-relative target uses imm.
    logic                             predicted_taken;
    logic [XLEN-1:0]                  predicted_target;
    logic                             predicted_target_ok;
    logic                             is_compressed;
    // Memory info (for MEM_RS)
    logic                             is_fp_mem;
    logic                             mem_needs_lq;
    logic                             mem_needs_sq;
    mem_size_e                        mem_size;
    logic                             mem_signed;
    // CSR info
    logic [11:0]                      csr_addr;
    logic [4:0]                       csr_imm;
    // PC and link for early recovery and BTB training, valid only on INT
    // port 0; zero on port 1 and other stations. JALR's CDB result uses imm,
    // so it does not depend on the side RAM.
    logic [XLEN-1:0]                  pc;
    logic [XLEN-1:0]                  link_addr;
    // Early misprediction recovery: checkpoint info and branch type
    logic                             has_checkpoint;
    logic [CheckpointIdWidth-1:0]     checkpoint_id;
    logic                             is_call;
    logic                             is_return;
    // Branch class registered through dispatch and issue for branch_resolution,
    // for timing.
    logic                             is_branch_class;      // BEQ..BGEU | JAL | JALR
    logic                             is_jal;
    logic                             is_jalr;
    branch_taken_op_e                 branch_op;
  } rs_issue_t;

  // ---------------------------------------------------------------------------
  // Load Queue Interface Structures
  // ---------------------------------------------------------------------------

  // LQ allocation request (from MEM_RS)
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic                             is_fp;
    mem_size_e                        size;
    logic                             sign_ext;
    logic                             is_lr;     // Load-reserved
    logic                             is_amo;    // AMO instruction
    instr_op_e                        amo_op;    // AMO operation type
  } lq_alloc_req_t;

  // LQ address update. With translation active, address is the PA. The
  // lookup and result stages take at least two cycles; queued work and
  // walks can add delay. The pre-issue lookahead follows the same delay.
  // A fault carries the VA for xtval and uses the misalignment bypass without
  // launching. With translation off, the raw AGU address passes through
  // in the same cycle with DFAULT_NONE; LQ checks misalignment and PMA.
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic [XLEN-1:0]                  address;
    logic                             is_mmio;
    data_fault_kind_e                 fault_kind;
    logic [XLEN-1:0]                  amo_rs2;     // AMO rs2 operand value
  } lq_addr_update_t;

  // ---------------------------------------------------------------------------
  // Store Queue Interface Structures
  // ---------------------------------------------------------------------------

  // SQ allocation request (from MEM_RS)
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic                             is_fp;
    mem_size_e                        size;
    logic                             is_sc;       // Store-conditional
    // cbo.zero: the entry keeps rs1 and writes the 64-byte block containing it
    logic                             is_zero;
    // cbo.clean/flush/inval: the entry keeps rs1, names the 64-byte block
    // containing it and writes no data (see store_queue)
    logic                             is_cmo;
    cmo_kind_e                        cmo_kind;
    logic                             addr_valid;  // Address already known at dispatch
    logic [XLEN-1:0]                  address;
    logic                             is_mmio;
  } sq_alloc_req_t;

  // SQ address update (from address calculation)
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic [XLEN-1:0]                  address;
    logic                             is_mmio;
  } sq_addr_update_t;

  // SQ data update (from RS operand becoming ready)
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic [ValW-1:0]                  data;
  } sq_data_update_t;

  // Store-to-load forwarding check result
  typedef struct packed {
    logic            match;        // Address match found
    logic            can_forward;  // Size compatible, can forward
    logic [ValW-1:0] data;         // Forwarded data
  } sq_forward_result_t;

  // ---------------------------------------------------------------------------
  // CDB (Common Data Bus) Structures
  // ---------------------------------------------------------------------------
  // ValW-wide CDB: an integer register value or an FP double precision result.

  // CDB broadcast (from functional unit to RS/Reorder Buffer/RAT)
  typedef struct packed {
    logic                             valid;      // Broadcast valid
    logic [ReorderBufferTagWidth-1:0] tag;        // Reorder Buffer tag of producing instruction
    logic [ValW-1:0]                  value;      // Result value (see ValW)
    logic                             exception;  // Exception occurred
    exc_cause_t                       exc_cause;  // Exception cause
    fp_flags_t                        fp_flags;   // FP exception flags
    fu_type_e                         fu_type;    // Which FU produced this result
  } cdb_broadcast_t;

  // FU completion request (from FU to CDB arbiter)
  typedef struct packed {
    logic                             valid;      // FU has result ready
    logic [ReorderBufferTagWidth-1:0] tag;
    logic [ValW-1:0]                  value;
    logic                             exception;
    exc_cause_t                       exc_cause;
    fp_flags_t                        fp_flags;
  } fu_complete_t;

  // The vector memory table as the load and store queues see it: one entry
  // per vector memory instruction in flight, in program order. An entry is
  // live from dispatch until the instruction completes; retired entries are
  // older than anything in the ROB; until its range is known an entry overlaps
  // everything. A range is up to two segments (one per page): a physical page
  // number and the first and last 32-byte sector index in that page.
  localparam int unsigned VmtDepth   = 4;
  localparam int unsigned VmtPpnBits = PhysAddrBits - 12;
  typedef struct packed {
    logic                  valid;
    logic [VmtPpnBits-1:0] ppn;
    logic [6:0]            s_lo;
    logic [6:0]            s_hi;
  } vmt_seg_t;
  typedef struct packed {
    logic                             live;
    logic                             retired;
    logic [ReorderBufferTagWidth-1:0] rob_tag;
    logic                             range_known;
    // Two named segments: Yosys does not select within packed arrays of
    // structs.
    vmt_seg_t                         seg1;
    vmt_seg_t                         seg0;
  } vmt_entry_t;
  // The table as a flat vector, entry t at [VmtEntryBits*t +: VmtEntryBits]
  // (Yosys does not select members of packed arrays of structs).
  localparam int unsigned VmtEntryBits = 3 + ReorderBufferTagWidth + 2 * (1 + VmtPpnBits + 14);
  typedef logic [VmtDepth*VmtEntryBits-1:0] vmt_view_t;

  // Vector-config completion: what the CSR file needs at commit, kept per ROB
  // tag in the wrapper's side record. vl and VLMAX are element counts.
  typedef struct packed {
    logic                             valid;
    logic [ReorderBufferTagWidth-1:0] tag;
    logic                             vill;
    logic [7:0]                       vtype;     // vma, vta, vsew, vlmul (0 when vill)
    logic                             written;   // vsetvl wrote Zvvm upper vtype fields
    logic                             bs;        // vtype[59]
    logic                             altfmt_a;  // vtype[58]
    logic                             altfmt_b;  // vtype[57]
    logic                             rs1_x0;    // vsetvli/vsetvl with rs1 = x0
    logic [15:0]                      vlmax;
    logic [15:0]                      vl;
  } vcfg_record_t;

  // Commit update of vl and vtype for the CSR file, one per retired
  // vector-config instruction. keep: rs1 = rd = x0 with a legal vtype, so
  // the CSR file sets vl to min(vl, vlmax) instead of vl.
  typedef struct packed {
    logic        valid;
    logic        vill;
    logic [7:0]  vtype;
    logic        written;
    logic        bs;
    logic        altfmt_a;
    logic        altfmt_b;
    logic        keep;
    logic [15:0] vlmax;
    logic [15:0] vl;
  } vcfg_commit_t;

  // ---------------------------------------------------------------------------
  // Dispatch Interface Structures
  // ---------------------------------------------------------------------------

  // Dispatch status (from dispatch to front-end)
  typedef struct packed {
    logic dispatch_valid;
    logic stall;                  // Stall decode (Reorder Buffer/RS/LQ/SQ full)
    logic reorder_buffer_full;
    logic int_rs_full;
    logic mul_rs_full;
    logic mem_rs_full;
    logic fp_rs_full;
    logic lq_full;
    logic sq_full;
    logic checkpoint_full;        // All checkpoints in use (branch)
    // Slot-2 profiling. block_* fires only when slot 1 could dispatch but
    // slot 2 holds the whole bundle. Multiple capacity checks may fail together.
    logic slot2_present;          // Real slot-2 instruction at the dispatch input
    logic slot2_fp_serialized;    // Slot-2 targets FP_RS (FP compute never dispatches as slot-2)
    logic slot2_block_s1_branch;  // Slot-2 refused by the control-flow pairing rule
    logic slot2_block_rob_full2;  // Slot-2 refused: no ROB room for 2
    logic slot2_block_rs_full2;   // Slot-2 refused: slot-2's RS room check failed
    logic slot2_block_lsq_full2;  // Slot-2 refused: LQ/SQ room check for slot-2 failed
    logic slot2_block_ckpt;       // Slot-2 refused: no checkpoint for a slot-2 branch
  } dispatch_status_t;

  // IF-stage 2-wide delivery events (perf counters only).  deliver1/deliver2
  // pulse exactly once per accepted IF->PD handoff (stall-qualified inside
  // if_stage); the kill_* causes are mutually exclusive and meaningful only
  // on deliver1 && !deliver2 cycles, replaying the stall-captured aligner
  // classification so they describe the bundle PD received. A handoff held
  // one-wide by a pending slot-1 prediction can have no cause set.
  // slot2_pred_taken is an independent event pulse, not a kill cause.
  typedef struct packed {
    logic deliver1;  // IF handed PD a real slot-1 instruction
    logic deliver2;  // ...and a real slot-2 instruction with it
    logic kill_s1_native_ctrl;  // No slot-2: slot-1 is native 32-bit control flow
    logic kill_s1_native_serialize;  // No slot-2: slot-1 is a native serializing-class op
    logic kill_slot1_ctrl;  // No slot-2: slot-1 is compressed control flow
    logic kill_class;  // No slot-2: slot-2 starts a serialize/FP-compute class op
    logic kill_window_limit;  // No slot-2: 32-bit slot-2 at NEXT_HI exceeds the 64-bit window
    logic kill_transient;  // No slot-2: aligner buffer/BRAM transient state
    logic slot2_pred_taken;  // Slot-2 BTB predicted-taken accepted (the 1-bubble redirect)
  } if_width_events_t;

  // Additional integer encodings beyond the base ALU table in instr_decoder.
  // Keep instruction acceptance independent of the choice of execution unit.
  // Width, register-group, overlap and vstart rules are checked separately.
  function automatic logic vector_int_extra_ok(input logic [31:0] insn);
    logic [5:0] f6;
    logic [2:0] f3;
    logic [4:0] vs1, vs2;
    logic vm, iv, mv, vv, vx, vi;
    f6 = insn[31:26];
    f3 = insn[14:12];
    vs1 = insn[19:15];
    vs2 = insn[24:20];
    vm = insn[25];
    vv = f3 == 0;
    vx = f3 == 4;
    vi = f3 == 3;
    iv = vv || vx || vi;
    mv = (f3 == 2) || (f3 == 6);
    vector_int_extra_ok = 1'b0;
    if (insn[6:0] == 7'h57) begin
      if (iv) begin
        case (f6)
          6'h0c, 6'h0e, 6'h0f: vector_int_extra_ok = (f6 != 6'h0f) || !vv;
          6'h10: vector_int_extra_ok = !vm;
          6'h11: vector_int_extra_ok = 1'b1;
          6'h12: vector_int_extra_ok = !vi && !vm;
          6'h13: vector_int_extra_ok = !vi;
          6'h20, 6'h21: vector_int_extra_ok = 1'b1;
          6'h22, 6'h23: vector_int_extra_ok = !vi;
          6'h27:
          vector_int_extra_ok = !vi || (vm &&
              ((vs1 == 0) || (vs1 == 1) || (vs1 == 3) || (vs1 == 7)));
          6'h2a, 6'h2b, 6'h2c, 6'h2d, 6'h2e, 6'h2f, 6'h35: vector_int_extra_ok = 1'b1;
          6'h30, 6'h31: vector_int_extra_ok = vv;
          default: ;
        endcase
      end else if (mv) begin
        case (f6)
          6'h00, 6'h01, 6'h02, 6'h03, 6'h04, 6'h05, 6'h06, 6'h07: vector_int_extra_ok = f3 == 2;
          6'h08, 6'h09, 6'h0a, 6'h0b: vector_int_extra_ok = 1'b1;
          6'h0e, 6'h0f: vector_int_extra_ok = f3 == 6;
          6'h10: vector_int_extra_ok = (f3 == 6) && vm && (vs2 == 0);
          6'h12: vector_int_extra_ok = (f3 == 2) && (vs1 >= 2) && (vs1 <= 7);
          6'h14:
          vector_int_extra_ok = (f3 == 2) &&
              ((vs1 == 1) || (vs1 == 2) || (vs1 == 3) || (vs1 == 16) ||
               ((vs1 == 17) && (vs2 == 0)));
          6'h17, 6'h18, 6'h19, 6'h1a, 6'h1b, 6'h1c, 6'h1d, 6'h1e, 6'h1f:
          vector_int_extra_ok = (f3 == 2) && vm;
          6'h20, 6'h21, 6'h22, 6'h23, 6'h24, 6'h25, 6'h26, 6'h27,
          6'h29, 6'h2b, 6'h2d, 6'h2f,
          6'h30, 6'h31, 6'h32, 6'h33, 6'h34, 6'h35, 6'h36, 6'h37,
          6'h38, 6'h3a, 6'h3b, 6'h3c, 6'h3d, 6'h3f:
          vector_int_extra_ok = 1'b1;
          6'h3e: vector_int_extra_ok = f3 == 6;
          default: ;
        endcase
      end
    end
  endfunction

  // Whole moves use the group ALU. The immediate encodes NREG - 1.
  function automatic logic vector_whole_move_ok(input logic [31:0] insn);
    logic [4:0] nr;
    nr = insn[19:15];
    vector_whole_move_ok = (insn[6:0] == 7'h57) && (insn[14:12] == 3'd3) &&
        (insn[31:25] == 7'h4f) &&
        ((nr == 0) || (nr == 1) || (nr == 3) || (nr == 7));
  endfunction

  // Mixed-width integer operations with one 2*SEW element per ALU element.
  // OPIV and OPM share funct6 values with reductions and multiply forms.
  function automatic logic vector_mixed_alu_ok(input logic [31:0] insn);
    logic [2:0] f3;
    logic [5:0] f6;
    f3 = insn[14:12];
    f6 = insn[31:26];
    vector_mixed_alu_ok = (insn[6:0] == 7'h57) &&
        ((((f3 == 2) || (f3 == 6)) && (f6[5:3] == 3'b110)) ||
         (((f3 == 0) || (f3 == 3) || (f3 == 4)) && ((f6[5:1] == 5'b10110) || (f6 == 6'h35))));
  endfunction

  // Execution dispatch distinguishes the group forms in the table
  // above from operations that need the auxiliary integer executor, including packed dots.
  function automatic logic vector_int_exec_ok(input logic [31:0] insn);
    vector_int_exec_ok = (vector_int_extra_ok(insn) && !vector_whole_move_ok(insn) &&
                          !vector_mixed_alu_ok(insn)) || (VectorDot4 && vector_dot4(insn));
  endfunction

  // Register counts for a signed log2(EMUL). A fractional group occupies
  // the low part of one register, while alignment concerns whole registers.
  function automatic int vector_group_regs(input int emul);
    vector_group_regs = (emul > 0) ? (1 << emul) : 1;
  endfunction

  function automatic logic vector_groups_overlap(input int a, input int an, input int b,
                                                 input int bn);
    vector_groups_overlap = (a < b + bn) && (b < a + an);
  endfunction

  function automatic logic vector_overlap_illegal(input int d, input int dn, input int deew,
                                                  input int s, input int sn, input int seew,
                                                  input int semul);
    vector_overlap_illegal = 1'b0;
    if (vector_groups_overlap(d, dn, s, sn)) begin
      if (deew < seew) vector_overlap_illegal = d != s;
      else if (deew > seew) vector_overlap_illegal = (semul < 0) || ((s + sn) != (d + dn));
    end
  endfunction

  // Restart permissions of a vector encoding, sampled with the queue head.
  // Bit 0 is the arithmetic element-restart exception. Bit 1 selects an
  // element-zero scalar extraction instead of a mask count/first-set.
  function automatic logic [1:0] vector_restart_ok(input logic [31:0] insn);
    logic [5:0] f;
    logic [2:0] form_code;
    f = insn[31:26];
    form_code = insn[14:12];
    vector_restart_ok[0] = vector_dot4(insn) || vector_bf16(insn) ||
        ((f[5:1] == 5'b00110) && (form_code[1:0] == 2)) || ((f == 6'h27) && (form_code == 3));
    vector_restart_ok[1] = insn[19:15] == 0;
  endfunction

  // Exact Zvbc and cryptographic element-group encodings.
  function automatic logic vector_crypto_ok(input logic [31:0] insn);
    logic [5:0] f;
    logic [4:0] sub;
    f = insn[31:26];
    sub = insn[19:15];
    vector_crypto_ok = 1'b0;
    if (insn[6:0] == 7'h57)
      vector_crypto_ok = (insn[14:12] == 2 || insn[14:12] == 6) && (f == 12 || f == 13);
    else if (insn[6:0] == 7'h77 && insn[14:12] == 2 && insn[25]) begin
      case (f)
        6'h22, 6'h2a, 6'h2c, 6'h2d, 6'h2e, 6'h2f: vector_crypto_ok = 1'b1;
        6'h28: vector_crypto_ok = sub < 4 || sub == 17;
        6'h29: vector_crypto_ok = sub < 4 || sub == 7;
        default: ;
      endcase
    end
  endfunction

  // Only the architectural bounds are needed at the ROB head. Each OP-VE
  // element group contains four elements.
  function automatic logic vector_partial_group(input logic [6:0] opcode, input logic [1:0] vl_low,
                                                input logic [1:0] start_low);
    vector_partial_group = opcode == 7'h77 && ((|vl_low) || (|start_low));
  endfunction

  // Reference for the register geometry, element-group capacity and bounds.
  function automatic logic vector_crypto_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                                 input int unsigned vlen, input logic [15:0] vl,
                                                 input logic [15:0] vstart);
    int ml, sew, n, d, a, b;
    logic group_op, scalar_key, sha, uses_b, bad;
    ml = int'($signed(vt[2:0]));
    sew = int'(vt[4:3]);
    n = vector_group_regs(ml);
    d = int'(insn[11:7]);
    a = int'(insn[24:20]);
    b = int'(insn[19:15]);
    group_op = insn[6:0] == 7'h77;
    scalar_key = group_op && insn[31:26] == 6'h29;
    sha = group_op && insn[31:26] >= 6'h2d;
    uses_b = group_op ? (sha || insn[31:26] == 6'h2c) : insn[14:12] == 2;
    bad = vt[8] || vt[5] || ml == -4 || ml < sew - 3;
    bad |= group_op ? (sha ? vt[4:3] < 2 : vt[4:3] != 2) : vt[4:3] != 3;
    bad |= (d & (n - 1)) != 0 || (!scalar_key && (a & (n - 1)) != 0);
    bad |= uses_b && (b & (n - 1)) != 0;
    if (!group_op && !insn[25]) bad |= d == 0 || a == 0 || (uses_b && b == 0);
    if (group_op) begin
      bad |= !vector_crypto_ok(insn) || (vl % 4 != 0) || (vstart % 4 != 0);
      bad |= ((ml < 0) ? vlen >> -ml : vlen << ml) < (32 << vt[4:3]);
    end
    if (sha) bad |= vector_groups_overlap(d, n, a, n) || vector_groups_overlap(d, n, b, n);
    if (scalar_key) bad |= vector_groups_overlap(d, n, a, 1);
    vector_crypto_illegal = bad;
  endfunction

  // The FP encodings the vector unit executes (OPFVV and OPFVF). Element
  // widths, register groups and overlaps are checked against vtype by
  // vector_fp_illegal.
  function automatic logic vector_fp_ok(input logic [31:0] insn);
    localparam logic [63:0] CommonOps = 64'hf155ff111b000755;
    localparam logic [63:0] ReductionOps = 64'h000a0000000000aa;
    localparam logic [63:0] ScalarOps = 64'h00000082a000c000;
    localparam logic [31:0] ConversionOps = 32'h00ffdfcf;
    logic [5:0] f6;
    logic vf, vv, vm;
    logic [4:0] sub;
    f6 = insn[31:26];
    vf = insn[14:12] == 5;
    vv = insn[14:12] == 1;
    vm = insn[25];
    sub = insn[19:15];
    vector_fp_ok = vector_bf16(insn) || ((vf || vv) && CommonOps[f6]) || (vv && ReductionOps[f6]) ||
        (vf && ScalarOps[f6]);
    vector_fp_ok |=
        ((vf || vv) && f6 == 6'h10 && vm && (vf ? insn[24:20] == 0 : sub == 0)) ||
        (vf && f6 == 6'h17 && (!vm || insn[24:20] == 0)) ||
        (vv && f6 == 6'h12 && ConversionOps[sub]) ||
        (vv && f6 == 6'h13 && (sub == 0 || sub == 4 || sub == 5 || sub == 16));
  endfunction

  // Rounding policy for admitted OPFVV/OPFVF encodings. Legality, including
  // the available precisions, is checked separately. Exact widenings can
  // still signal invalid. BF16 widening (selector 13) checks frm;
  // FP widening (selector 12) is mode-independent. Reciprocal estimate
  // needs frm on overflow.
  function automatic logic vector_fp_uses_frm(input logic [31:0] insn);
    case (insn[31:26])
      6'h04, 6'h05, 6'h06, 6'h07, 6'h08, 6'h09, 6'h0a, 6'h0e, 6'h0f, 6'h10,
      6'h17, 6'h18, 6'h19, 6'h1a, 6'h1b, 6'h1c, 6'h1d, 6'h1e, 6'h1f:
      vector_fp_uses_frm = 1'b0;
      6'h13: vector_fp_uses_frm = insn[19:15] == 0 || insn[19:15] == 5;
      6'h12: begin
        case (insn[19:15])
          6, 7, 10, 11, 12, 14, 15, 21, 22, 23: vector_fp_uses_frm = 1'b0;
          default: vector_fp_uses_frm = 1'b1;
        endcase
      end
      default: vector_fp_uses_frm = 1'b1;
    endcase
  endfunction

  // Geometry of an accepted FP instruction: FP element widths of 16 to 64
  // bits (conversions check their integer and FP sides separately), EEW and
  // EMUL, aligned groups, permitted source/destination overlaps and the
  // implicit EEW1 mask versus data-source widths, as for integer arithmetic.
  // Reductions, vfmv.s.f and vfmv.f.s use one register independently of
  // LMUL; vfslide1up's destination may not overlap its source.
  function automatic logic vector_fp_illegal(input logic [8:0] vt, input logic [31:0] insn);
    int ml, sew, de, ae, be, dm, am, bm, nd, na, nb, da, sa, sb;
    logic [5:0] f6;
    logic vf, cvt, red, wide, narrow, mask_dest, scalar_move, scalar_read, uses_a, uses_b, bad;
    logic int_src, fp_dst, fp16;
    f6 = insn[31:26];
    vf = insn[14:12] == 5;
    da = int'(insn[11:7]);
    sa = int'(insn[24:20]);
    sb = int'(insn[19:15]);
    ml = int'($signed(vt[2:0]));
    sew = int'(vt[5:3]);
    cvt = f6 == 6'h12;
    red = !vf && (f6 == 1 || f6 == 3 || f6 == 5 || f6 == 7 || f6 == 6'h31 || f6 == 6'h33);
    wide = f6 >= 6'h30 || (cvt && sb >= 8 && sb < 16);
    narrow = cvt && sb >= 16;
    mask_dest = f6 >= 6'h18 && f6 <= 6'h1f;
    scalar_move = f6 == 6'h10 && vf;
    scalar_read = f6 == 6'h10 && !vf;
    uses_a = !scalar_move && !(f6 == 6'h17 && insn[25]);
    uses_b = !vf && !cvt && f6 != 6'h13 && !scalar_read;
    de = sew + int'(wide);
    ae = sew + int'(narrow || f6 == 6'h34 || f6 == 6'h36);
    be = red ? de : sew;
    dm = ml + de - sew;
    am = ml + ae - sew;
    bm = red ? 0 : ml;
    // Conversion subopcodes with sb[2:1] = 1 read an integer; with
    // sb[2:1] = 1 or 2 they write FP
    int_src = cvt && ((sb & 7) == 2 || (sb & 7) == 3);
    fp_dst = cvt && ((sb & 7) == 2 || (sb & 7) == 3 || (sb & 7) == 4 || (sb & 7) == 5);
    bad = vt[8] || sew > 3 || ml == -4 || ml < sew - 3 || ae > 3 || de > 3;
    if (cvt) begin
      if (!int_src) bad |= ae < 1;
      if (fp_dst) bad |= de < 1;
    end else bad |= sew < 1;
    // A 16-bit FP operand outside vfwcvt.f.f.v and vfncvt.f.f.w
    fp16 = cvt ? ((!int_src && ae == 1) || (fp_dst && de == 1)) && sb != 12 && sb != 20 : sew == 1;
    if (vector_bf16(insn)) bad |= vt[5:3] != 3'b001;
    else bad |= !VectorZvfh && fp16;
    if (red || scalar_move) dm = 0;
    if (scalar_read) am = 0;
    if (mask_dest) begin
      dm = 0;
      de = -3;
    end
    nd = vector_group_regs(dm);
    na = vector_group_regs(am);
    nb = vector_group_regs(bm);
    bad |= dm > 3 || dm < -3 || (uses_a && (am > 3 || am < -3));
    bad |= !scalar_read && (da & (nd - 1)) != 0;
    bad |= uses_a && (sa & (na - 1)) != 0;
    bad |= uses_b && (sb & (nb - 1)) != 0;
    bad |= !insn[25] && da == 0 && !mask_dest && !red;
    // The mask has EEW=1 and cannot also be a data source at another EEW.
    bad |= !insn[25] && ((uses_a && sa == 0) || (uses_b && sb == 0));
    if (uses_a && uses_b && ae != be && vector_groups_overlap(sa, na, sb, nb)) bad = 1'b1;
    // A widening fused operation reads old vd at the destination EEW.
    if ((f6 >= 6'h3c || vector_bf16_mac(
            insn
        )) && (vector_groups_overlap(
            da, nd, sa, na
        ) || (uses_b && vector_groups_overlap(
            da, nd, sb, nb
        ))))
      bad = 1'b1;
    if (!red && !scalar_read && !scalar_move) begin
      if (uses_a) bad |= vector_overlap_illegal(da, nd, de, sa, na, ae, am);
      if (uses_b) bad |= vector_overlap_illegal(da, nd, de, sb, nb, be, bm);
    end
    if (f6 == 6'h0e && vector_groups_overlap(da, nd, sa, na)) bad = 1'b1;
    vector_fp_illegal = bad;
  endfunction

  // Geometry of accepted integer arithmetic: EEW and EMUL, aligned groups,
  // permitted source/destination overlaps, including the implicit EEW1 mask
  // versus data-source widths, and instructions using masks or
  // scalar vector elements independently of LMUL. Whole-register moves ignore
  // vl and LMUL but still use SEW and require a supported vtype. FP
  // encodings take vector_fp_illegal's rules.
  function automatic logic vector_arith_illegal(input logic [8:0] vt, input logic [31:0] insn,
                                                input int unsigned vlen, input logic [15:0] vl,
                                                input logic [15:0] vstart);
    logic [2:0] paths;
    int ml, sew, da, sa, sb, nd, na, nb, de, ae, be, dm, am, bm;
    logic [5:0] f6;
    logic [2:0] f3;
    logic vm, vv, mv, whole, red, wred, masks, scan, iota, id_op, ext;
    logic uses_a, uses_b, mask_dest, scalar_move, widen, narrow, gather, slideup, compress;
    logic illegal;
    f6 = insn[31:26];
    f3 = insn[14:12];
    vm = insn[25];
    da = int'(insn[11:7]);
    sa = int'(insn[24:20]);
    sb = int'(insn[19:15]);
    ml = int'($signed(vt[2:0]));
    sew = int'(vt[5:3]);
    vv = (f3 == 0) || (f3 == 2);
    mv = (f3 == 2) || (f3 == 6);
    whole = (f3 == 3) && (f6 == 6'h27);
    wred = (f3 == 0) && (f6 == 6'h30 || f6 == 6'h31);
    red = wred || (f3 == 2 && f6 < 8);
    masks = (f3 == 2) && (f6[5:3] == 3'b011);
    scan = (f3 == 2) && (f6 == 6'h14) && sb < 16;
    iota = (f3 == 2) && (f6 == 6'h14) && sb == 16;
    id_op = (f3 == 2) && (f6 == 6'h14) && sb == 17;
    ext = (f3 == 2) && (f6 == 6'h12) && sb < 8;
    scalar_move = (f3 == 6) && (f6 == 6'h10);
    widen = (mv && f6 >= 6'h30) || (!mv && f6 == 6'h35);
    narrow = !mv && (f6 >= 6'h2c) && (f6 <= 6'h2f);
    gather = !mv && (f6 == 6'h0c || (f3 == 0 && f6 == 6'h0e));
    slideup = f6 == 6'h0e && !gather;
    compress = (f3 == 2) && (f6 == 6'h17);
    mask_dest = masks || scan || (!mv && ((f6[5:3] == 3'b011) || f6 == 6'h11 || f6 == 6'h13));
    uses_a = !id_op && !scalar_move && !(f6 == 6'h17 && !mv && vm);
    uses_b = vv && !ext && !(f3 == 2 && (f6 == 6'h12 || f6 == 6'h14));
    de = sew + int'(widen || wred);
    ae = sew + int'(narrow || (mv && f6 >= 6'h34 && f6 <= 6'h37));
    be = red ? de : (gather && f6 == 6'h0e) ? 1 : sew;
    if (ext) ae = sew - (4 - (sb >> 1));
    dm = ml + de - sew;
    am = ml + ae - sew;
    bm = red ? 0 : ml + be - sew;
    if (red || scalar_move) dm = 0;
    if (mask_dest) begin
      de = -3;
      dm = 0;
    end
    if (masks || scan || iota) begin
      ae = -3;
      am = 0;
    end
    if (masks || compress) begin
      be = -3;
      bm = 0;
    end
    nd = vector_group_regs(dm);
    na = vector_group_regs(am);
    nb = vector_group_regs(bm);
    illegal = vt[8] || sew > 3 || ml == -4 || (ml < sew - 3) ||
        dm > 3 || dm < -3 ||
        (uses_a && (am > 3 || am < -3 || (ae < 0 && !(masks || scan || iota)) || ae > 3)) ||
        (uses_b && (bm > 3 || bm < -3 || be > 3)) || de > 3 ||
        ((da & (nd - 1)) != 0) ||
        (uses_a && (sa & (na - 1)) != 0) || (uses_b && (sb & (nb - 1)) != 0) ||
        (!vm && da == 0 && !mask_dest && !red);
    if (vector_dot4(insn))
      illegal |= !VectorDot4 || sew != 2 || vector_dot4_bounds(vt[2:0], vlen, vl, vstart);
    // Explicit sources and the implicit EEW=1 mask must agree on EEW
    // wherever their register groups overlap, including reduction seeds.
    illegal |= !vm && ((uses_a && sa == 0 && ae != -3) || (uses_b && sb == 0 && be != -3));
    if (uses_a && uses_b && ae != be && vector_groups_overlap(sa, na, sb, nb)) illegal = 1'b1;
    // Widening multiply-accumulate also reads its double-width destination.
    // A narrow input overlapping it would read one register at two EEWs.
    if (mv && f6 >= 6'h3c && (vector_groups_overlap(
            da, nd, sa, na
        ) || (uses_b && vector_groups_overlap(
            da, nd, sb, nb
        ))))
      illegal = 1'b1;
    if (!red && !scalar_move) begin
      if (uses_a) illegal |= vector_overlap_illegal(da, nd, de, sa, na, ae, am);
      if (uses_b) illegal |= vector_overlap_illegal(da, nd, de, sb, nb, be, bm);
    end
    if ((gather || slideup || compress || scan || iota) && vector_groups_overlap(da, nd, sa, na))
      illegal = 1'b1;
    if ((gather || compress) && uses_b && vector_groups_overlap(da, nd, sb, nb)) illegal = 1'b1;
    if (scan && !vm && da == 0) illegal = 1'b1;
    if (whole) begin
      nd = sb + 1;
      illegal = vt[8] || sew > 3 || ml == -4 || (ml < sew - 3) ||
          !(sb == 0 || sb == 1 || sb == 3 || sb == 7) ||
          ((da & (nd - 1)) != 0) || ((sa & (nd - 1)) != 0);
    end
    paths = zvvm_datapaths(1'b1, vlen);
    if (vector_matrix_ok(insn, paths[1], paths[2]))
      vector_arith_illegal = vector_matrix_illegal(vt, insn, vlen, 1'b0);
    else if (insn[6:0] == 7'h77 || vector_crypto_ok(insn))
      vector_arith_illegal = vector_crypto_illegal(vt, insn, vlen, vl, vstart);
    else if (vector_fp_ok(insn))
      vector_arith_illegal = vector_fp_illegal(
          vt, insn
      ) || (vector_bf16(
          insn
      ) && vector_bf16_bounds(
          vt[2:0], vlen, vl, vstart
      ));
    else vector_arith_illegal = illegal;
  endfunction

  // ---------------------------------------------------------------------------
  // Instruction Routing Table
  // ---------------------------------------------------------------------------
  // RS assignment for each instruction operation.
  // Guarded from synthesis because Yosys cannot resolve enum values inside
  // package functions.  Modules that need these during synthesis must inline
  // equivalent logic using fully-qualified riscv_pkg:: enum references.
  // These tables do not list the RVY capability operations: the core takes
  // their station and operands from instr_operand_classifier, and nothing
  // calls these functions for them.
`ifndef SYNTHESIS

  function automatic rs_type_e get_rs_type(instr_op_e op);
    case (op)
      // Integer ALU operations -> INT_RS
      ADD, SUB, AND, OR, XOR, SLL, SRL, SRA, SLT, SLTU,
      ADDI, ANDI, ORI, XORI, SLTI, SLTIU, SLLI, SRLI, SRAI,
      LUI, AUIPC, JALR,
      BEQ, BNE, BLT, BGE, BLTU, BGEU,
      // Zba/Zbb/Zbs/Zbkb/Zbkx/Zicond -> INT_RS (all 1-cycle ALU ops)
      SH1ADD, SH2ADD, SH3ADD,
      BSET, BCLR, BINV, BEXT, BSETI, BCLRI, BINVI, BEXTI,
      ANDN, ORN, XNOR, CLZ, CTZ, CPOP, MAX, MAXU, MIN, MINU,
      SEXT_B, SEXT_H, ROL, ROR, RORI, ORC_B, REV8,
      CZERO_EQZ, CZERO_NEZ,
      PACK, PACKH, BREV8, XPERM4, XPERM8,
      // RV64 W-form ALU ops -> INT_RS
      ADDIW, SLLIW, SRLIW, SRAIW, ADDW, SUBW, SLLW, SRLW, SRAW,
      ADD_UW, SH1ADD_UW, SH2ADD_UW, SH3ADD_UW, SLLI_UW,
      ROLW, RORW, RORIW, CLZW, CTZW, CPOPW, PACKW,
      // CSR instructions -> INT_RS (execute at Reorder Buffer head)
      CSR_REG, CSR_IMM,
      // Privileged (exceptions) -> INT_RS
      ECALL, EBREAK, FETCH_FAULT, FETCH_PAGE_FAULT,
      // Zihintpause: a no-operand NOP that completes through INT_RS
      PAUSE:
      get_rs_type = RS_INT;

      // Integer and carry-less multiply, divide, vector configuration -> MUL_RS
      CLMUL, CLMULH, CLMULR,
      MUL, MULH, MULHSU, MULHU, DIV, DIVU, REM, REMU, MULW, DIVW, DIVUW, REMW, REMUW,
      VSETVLI, VSETIVLI, VSETVL:
      get_rs_type = RS_MUL;

      // Memory operations -> MEM_RS (both INT and FP)
      LOAD, STORE,
      LOAD_FP, STORE_FP,
      LR, SC,
      AMOSWAP, AMOADD, AMOXOR, AMOAND, AMOOR,
      AMOMIN, AMOMAX, AMOMINU, AMOMAXU,
      FENCE, FENCE_I, SFENCE_VMA,
      // Zicboz: a store-queue entry that writes a whole block. Zicbom: a
      // store-queue entry that names a block
      CBO_ZERO, CBO_CLEAN, CBO_FLUSH, CBO_INVAL:
      get_rs_type = RS_MEM;

      // Every FP compute operation -> FP_RS
      FADD_S, FSUB_S, FADD_D, FSUB_D,
      FMUL_S, FMUL_D, FMADD_S, FMSUB_S, FNMADD_S, FNMSUB_S, FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D,
      FDIV_S, FSQRT_S, FDIV_D, FSQRT_D,
      FMIN_S, FMAX_S, FMIN_D, FMAX_D,
      FEQ_S, FLT_S, FLE_S, FEQ_D, FLT_D, FLE_D,
      FCVT_W_S, FCVT_WU_S, FCVT_S_W, FCVT_S_WU,
      FCVT_W_D, FCVT_WU_D, FCVT_D_W, FCVT_D_WU,
      FCVT_L_S, FCVT_LU_S, FCVT_S_L, FCVT_S_LU,
      FCVT_L_D, FCVT_LU_D, FCVT_D_L, FCVT_D_LU,
      FCVT_S_D, FCVT_D_S,
      FCVT_S_H, FCVT_H_S, FCVT_D_H, FCVT_H_D,
      FCVT_S_BF16, FCVT_BF16_S,
      FMV_X_W, FMV_W_X, FMV_X_D, FMV_D_X, FMV_X_H, FMV_H_X,
      FLI_S, FLI_D, FLI_H, FMINM_S, FMAXM_S, FMINM_D, FMAXM_D,
      FROUND_S, FROUNDNX_S, FROUND_D, FROUNDNX_D,
      FCVTMOD_W_D, FLEQ_S, FLTQ_S, FLEQ_D, FLTQ_D,
      FCLASS_S, FCLASS_D,
      FSGNJ_S, FSGNJN_S, FSGNJX_S,
      FSGNJ_D, FSGNJN_D, FSGNJX_D, VARITH_F:
      get_rs_type = RS_FP;

      // Instructions that don't need RS (dispatch directly to Reorder Buffer).
      // SRET and DRET ride the MRET machinery.
      // VARITH_C, VARITH_M, VLOAD and VSTORE complete from the vector unit at
      // the ROB head; VTOX and VTOF complete in its off-head path. VARITH_F
      // captures its scalar operand through FP_RS (above).
      JAL, WFI, MRET, SRET, DRET, VTOX, VTOF, VARITH_C, VARITH_M, VLOAD, VSTORE:
      get_rs_type = RS_NONE;

      default: get_rs_type = RS_INT;  // Default fallback
    endcase
  endfunction

  // Instructions with an integer destination (rd).
  function automatic logic has_int_dest(instr_op_e op);
    case (op)
      // Integer ALU ops with rd
      ADD, SUB, AND, OR, XOR, SLL, SRL, SRA, SLT, SLTU,
      ADDI, ANDI, ORI, XORI, SLTI, SLTIU, SLLI, SRLI, SRAI,
      LUI, AUIPC, JAL, JALR,
      // B-extension
      SH1ADD, SH2ADD, SH3ADD,
      BSET, BCLR, BINV, BEXT, BSETI, BCLRI, BINVI, BEXTI,
      ANDN, ORN, XNOR, CLZ, CTZ, CPOP, MAX, MAXU, MIN, MINU,
      SEXT_B, SEXT_H, ROL, ROR, RORI, ORC_B, REV8,
      CZERO_EQZ, CZERO_NEZ, PACK, PACKH, BREV8, XPERM4, XPERM8,
      // RV64 W-form ALU ops
      ADDIW, SLLIW, SRLIW, SRAIW, ADDW, SUBW, SLLW, SRLW, SRAW,
      ADD_UW, SH1ADD_UW, SH2ADD_UW, SH3ADD_UW, SLLI_UW,
      ROLW, RORW, RORIW, CLZW, CTZW, CPOPW, PACKW,
      // Integer and carry-less multiplication, division
      CLMUL, CLMULH, CLMULR,
      MUL, MULH, MULHSU, MULHU, DIV, DIVU, REM, REMU, MULW, DIVW, DIVUW, REMW, REMUW,
      // Vector configuration writes the new vl to rd; vector-to-scalar ops
      // write their result
      VSETVLI, VSETIVLI, VSETVL, VTOX,
      // Integer loads
      LOAD,
      // LR/AMO return memory data; SC returns success/failure status.
      LR, SC, AMOSWAP, AMOADD, AMOXOR, AMOAND, AMOOR, AMOMIN, AMOMAX, AMOMINU, AMOMAXU,
      // CSR (return old CSR value to rd)
      CSR_REG, CSR_IMM,
      // FP compare -> INT rd
      FEQ_S, FLT_S, FLE_S, FEQ_D, FLT_D, FLE_D,
      // FP classify -> INT rd
      FCLASS_S, FCLASS_D,
      // FP to INT conversion -> INT rd
      FCVT_W_S, FCVT_WU_S, FCVT_W_D, FCVT_WU_D, FCVT_L_S, FCVT_LU_S, FCVT_L_D, FCVT_LU_D,
      // Zimop: writes zero to rd
      MOP,
      // FP to INT bit move -> INT rd
      FMV_X_W, FMV_X_D, FMV_X_H,
      // Zfa
      FCVTMOD_W_D, FLEQ_S, FLTQ_S, FLEQ_D, FLTQ_D:
      has_int_dest = 1'b1;

      default: has_int_dest = 1'b0;
    endcase
  endfunction

  // Instructions with an FP destination (fd).
  function automatic logic has_fp_dest(instr_op_e op);
    case (op)
      // FP loads and the vector-to-FP move
      LOAD_FP, VTOF,
      // FP compute ops
      FADD_S, FSUB_S, FMUL_S, FDIV_S, FSQRT_S,
      FADD_D, FSUB_D, FMUL_D, FDIV_D, FSQRT_D,
      FMADD_S, FMSUB_S, FNMADD_S, FNMSUB_S,
      FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D,
      FMIN_S, FMAX_S, FMIN_D, FMAX_D,
      FSGNJ_S, FSGNJN_S, FSGNJX_S,
      FSGNJ_D, FSGNJN_D, FSGNJX_D,
      // INT to FP conversion -> FP fd
      FCVT_S_W, FCVT_S_WU, FCVT_D_W, FCVT_D_WU, FCVT_S_L, FCVT_S_LU, FCVT_D_L, FCVT_D_LU,
      // FP format conversion
      FCVT_S_D, FCVT_D_S, FCVT_S_H, FCVT_H_S, FCVT_D_H, FCVT_H_D, FCVT_S_BF16, FCVT_BF16_S,
      // INT to FP bit move -> FP fd
      FMV_W_X, FMV_D_X, FMV_H_X,
      // Zfa
      FLI_S, FLI_D, FLI_H, FMINM_S, FMAXM_S, FMINM_D, FMAXM_D,
      FROUND_S, FROUNDNX_S, FROUND_D, FROUNDNX_D:
      has_fp_dest = 1'b1;

      default: has_fp_dest = 1'b0;
    endcase
  endfunction

  // Instructions that read FP rs1.
  function automatic logic uses_fp_rs1(instr_op_e op);
    case (op)
      // FP compute ops (fs1)
      FADD_S, FSUB_S, FMUL_S, FDIV_S, FSQRT_S,
      FADD_D, FSUB_D, FMUL_D, FDIV_D, FSQRT_D,
      FMADD_S, FMSUB_S, FNMADD_S, FNMSUB_S,
      FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D,
      FMIN_S, FMAX_S, FMIN_D, FMAX_D,
      FSGNJ_S, FSGNJN_S, FSGNJX_S,
      FSGNJ_D, FSGNJN_D, FSGNJX_D,
      // FP compare (fs1, fs2) -> INT rd
      FEQ_S, FLT_S, FLE_S, FEQ_D, FLT_D, FLE_D,
      // FP classify (fs1) -> INT rd
      FCLASS_S, FCLASS_D,
      // FP to INT conversion (fs1) -> INT rd
      FCVT_W_S, FCVT_WU_S, FCVT_W_D, FCVT_WU_D, FCVT_L_S, FCVT_LU_S, FCVT_L_D, FCVT_LU_D,
      // FP to INT bit move (fs1) -> INT rd
      FMV_X_W, FMV_X_D, FMV_X_H,
      // FP format conversion
      FCVT_S_D, FCVT_D_S, FCVT_S_H, FCVT_H_S, FCVT_D_H, FCVT_H_D, FCVT_S_BF16, FCVT_BF16_S,
      // Zfa (FLI reads no register)
      FMINM_S, FMAXM_S, FMINM_D, FMAXM_D, FROUND_S, FROUNDNX_S, FROUND_D, FROUNDNX_D,
      FCVTMOD_W_D, FLEQ_S, FLTQ_S, FLEQ_D, FLTQ_D, VARITH_F:
      uses_fp_rs1 = 1'b1;

      default: uses_fp_rs1 = 1'b0;
    endcase
  endfunction

  // Instructions that read FP rs2.
  function automatic logic uses_fp_rs2(instr_op_e op);
    case (op)
      // FP compute ops with 2+ sources
      FADD_S, FSUB_S, FMUL_S, FDIV_S,
      FADD_D, FSUB_D, FMUL_D, FDIV_D,
      FMADD_S, FMSUB_S, FNMADD_S, FNMSUB_S,
      FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D,
      FMIN_S, FMAX_S, FMIN_D, FMAX_D,
      FSGNJ_S, FSGNJN_S, FSGNJX_S,
      FSGNJ_D, FSGNJN_D, FSGNJX_D,
      // FP compare (fs1, fs2)
      FEQ_S, FLT_S, FLE_S, FEQ_D, FLT_D, FLE_D,
      // FP stores (base=INT rs1, data=FP rs2)
      STORE_FP,
      // Zfa
      FMINM_S, FMAXM_S, FMINM_D, FMAXM_D, FLEQ_S, FLTQ_S, FLEQ_D, FLTQ_D:
      uses_fp_rs2 = 1'b1;

      default: uses_fp_rs2 = 1'b0;
    endcase
  endfunction

  // Instructions that read FP rs3 (FMA only).
  function automatic logic uses_fp_rs3(instr_op_e op);
    case (op)
      FMADD_S, FMSUB_S, FNMADD_S, FNMSUB_S, FMADD_D, FMSUB_D, FNMADD_D, FNMSUB_D:
      uses_fp_rs3 = 1'b1;

      default: uses_fp_rs3 = 1'b0;
    endcase
  endfunction

  // Integer rs1 use, excluding FP sources, immediate-only fields, and
  // operations with no source. SFENCE.VMA reads rs1 (address filter) and rs2
  // (ASID filter); x0 reads as zero and selects "all".
  function automatic logic uses_int_rs1(instr_op_e op);
    if (uses_fp_rs1(op)) begin
      uses_int_rs1 = 1'b0;
    end else begin
      case (op)
        LUI, AUIPC, JAL, ECALL, EBREAK, FENCE, FENCE_I, WFI, MRET, SRET, DRET, PAUSE, CSR_IMM, MOP,
        // Zfa FLI: rs1 is the constant index, not a register
        FLI_S, FLI_D, FLI_H, ILLEGAL, FETCH_FAULT, FETCH_PAGE_FAULT, VSETIVLI,
        VARITH, VARITH_F, VARITH_C, VARITH_M, VTOX, VTOF, VLOAD, VSTORE:
        uses_int_rs1 = 1'b0;
        default: uses_int_rs1 = 1'b1;
      endcase
    end
  endfunction

  // Instructions that read integer rs2: branches, R-type integer ALU,
  // integer stores, AMO/SC. FP stores (STORE_FP) read FP rs2 for their data
  // instead.
  function automatic logic uses_int_rs2(instr_op_e op);
    if (uses_fp_rs2(op)) begin
      uses_int_rs2 = 1'b0;
    end else begin
      case (op)
        // Conditional branches
        BEQ, BNE, BLT, BGE, BLTU, BGEU,
        // R-type integer ALU (have rs2)
        ADD, SUB, AND, OR, XOR, SLL, SRL, SRA, SLT, SLTU,
        // Integer and carry-less multiplication, division
        CLMUL, CLMULH, CLMULR,
        MUL, MULH, MULHSU, MULHU, DIV, DIVU, REM, REMU, MULW, DIVW, DIVUW, REMW, REMUW,
        // vsetvl's vtype
        VSETVL,
        // B-extension with rs2
        SH1ADD, SH2ADD, SH3ADD,
        BSET, BCLR, BINV, BEXT,
        ANDN, ORN, XNOR,
        MAX, MAXU, MIN, MINU,
        ROL, ROR,
        CZERO_EQZ, CZERO_NEZ,
        PACK, PACKH, XPERM4, XPERM8,
        // SFENCE.VMA: rs2 is the ASID filter
        SFENCE_VMA,
        // RV64 W-form R-type ops
        ADDW, SUBW, SLLW, SRLW, SRAW, ADD_UW, SH1ADD_UW, SH2ADD_UW, SH3ADD_UW, ROLW, RORW, PACKW,
        // Integer stores
        STORE,
        // Atomics (rs2 is source value for AMO/SC)
        SC, AMOSWAP, AMOADD, AMOXOR, AMOAND, AMOOR, AMOMIN, AMOMAX, AMOMINU, AMOMAXU:
        uses_int_rs2 = 1'b1;
        default: uses_int_rs2 = 1'b0;
      endcase
    end
  endfunction

  // ---------------------------------------------------------------------------
  // Control Flow Classification Helpers
  // ---------------------------------------------------------------------------

  // Control flow that can mispredict and use a checkpoint.
  function automatic logic is_branch_or_jump_op(instr_op_e op);
    case (op)
      BEQ, BNE, BLT, BGE, BLTU, BGEU,  // Conditional branches
      JAL, JALR:  // Unconditional jumps
      is_branch_or_jump_op = 1'b1;
      default: is_branch_or_jump_op = 1'b0;
    endcase
  endfunction

  // JAL's target is known at decode; allocation can mark it done.
  function automatic logic is_jal_op(instr_op_e op);
    is_jal_op = (op == JAL);
  endfunction

  // JALR waits for rs1 and resolves at execute.
  function automatic logic is_jalr_op(instr_op_e op);
    is_jalr_op = (op == JALR);
  endfunction

  // Potential RAS push; the caller must also check rd.
  function automatic logic is_potential_call_op(instr_op_e op);
    is_potential_call_op = (op == JAL) || (op == JALR);
  endfunction

  // Potential RAS pop; the caller must also check rs1, rd, and imm.
  function automatic logic is_potential_return_op(instr_op_e op);
    is_potential_return_op = (op == JALR);
  endfunction

  // Conditional branches, excluding jumps.
  function automatic logic is_conditional_branch_op(instr_op_e op);
    case (op)
      BEQ, BNE, BLT, BGE, BLTU, BGEU: is_conditional_branch_op = 1'b1;
      default: is_conditional_branch_op = 1'b0;
    endcase
  endfunction

`endif  // SYNTHESIS

  // ---------------------------------------------------------------------------
  // cpu_ooo-internal recovery capture structs
  // ---------------------------------------------------------------------------
  // Shared recovery payloads. Keep these in riscv_pkg: Yosys read_verilog -sv
  // cannot resolve another package's members inside a typedef.

  // Mispredicting ROB-head data for commit-time redirect, BTB update,
  // and RAS restore.
  typedef struct packed {
    logic [ReorderBufferTagWidth-1:0] tag;
    logic has_checkpoint;
    logic [CheckpointIdWidth-1:0] checkpoint_id;
    logic [XLEN-1:0] redirect_pc;
    logic [XLEN-1:0] pc;
    logic [XLEN-1:0] branch_target;
    logic branch_taken;
    logic is_branch;
    logic is_call;
    logic is_return;
    logic is_jal;
    logic is_jalr;
    logic is_compressed;
  } mispredict_commit_capture_t;

  // Captured for a correctly-predicted branch commit; drives the BTB update
  // (no PC redirect) using registered commit data.
  typedef struct packed {
    logic [ReorderBufferTagWidth-1:0] tag;
    logic [CheckpointIdWidth-1:0] checkpoint_id;
    logic [XLEN-1:0] pc;
    logic [XLEN-1:0] branch_target;
    logic branch_taken;
    logic is_branch;
    logic is_call;
    logic is_return;
    logic is_jal;
    logic is_jalr;
    logic is_compressed;
  } correct_branch_commit_capture_t;


  // Reorder-buffer serializing-instruction FSM state, shared by
  // reorder_buffer and its rob_serializer submodule.
  typedef enum logic [2:0] {
    SERIAL_IDLE,                  // No serializing instruction at head
    SERIAL_WAIT_SQ,               // Waiting for SQ to drain (FENCE/FENCE.I)
    SERIAL_CSR_EXEC,              // CSR executing
    SERIAL_MRET_EXEC,             // xRET (MRET, SRET, DRET) executing
    SERIAL_WFI_WAIT,              // WFI waiting for interrupt
    SERIAL_TRAP_WAIT,             // Exception waiting for trap unit
    SERIAL_FENCE_I_SYNC,          // FENCE.I/SFENCE.VMA waiting for cache/TLB sync
    SERIAL_CSR_TRANSLATION_DRAIN  // Translation-class CSR completed its
                                  // handshake and is waiting for committed
                                  // stores to drain before retirement
  } serial_state_e;
endpackage : riscv_pkg
