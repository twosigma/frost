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
  Combinational decoder for RV64GCB (Zba/Zbb/Zbs), Zfh, Zfa, Zicond, Zbc, Zbkb, Zbkc,
  Zbkx, Zicsr, Zicboz, Zicbom, Zimop, and M/S/U-mode privileged instructions. Compressed
  instructions arrive already expanded. o_instr_op selects the operation; o_illegal flags any
  encoding not decoded here, including reserved FP rounding modes. A
  half-precision operation decodes to the single-precision member of
  instr_op_e where one exists (riscv_pkg::FpHalfFmtBit). Zfbfmin
  enables scalar BF16 conversion independently of VECTOR. VECTOR adds
  the vector floating-point and optional packed dot-product forms, and the strided,
  indexed, segment and fault-only-first loads and stores; without it they are
  illegal here.
 */
module instr_decoder #(
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256
) (
    input  riscv_pkg::instr_t    i_instr,
    // cbo.inval executes as cbo.flush (CBIE = 01 at a less privileged level,
    // see csr_file), so it decodes as CBO_FLUSH.
    input  logic                 i_cbo_inval_flush = 1'b0,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: the pointer mode (1 for Integer Pointer Mode) and the
    // effective Y enable (riscv-priv-integration.adoc, "Y Enable"), which
    // change only at a flush.
    input  logic                 i_rvy_int_mode = 1'b0,
    input  logic                 i_rvy_y_enabled = 1'b1,
`endif
    output riscv_pkg::instr_op_e o_instr_op,
    output logic                 o_illegal
);
  localparam logic [2:0] ZvvmEnabled = riscv_pkg::zvvm_datapaths(VECTOR, VLEN);

  // The pointer mode and the Y enable; constant in the builds without
  // Zyhybrid, which are always in Capability Pointer Mode with RVY.
  logic rvy_int_mode, rvy_y_enabled;
`ifdef FROST_RVY_HYBRID
  assign rvy_int_mode  = i_rvy_int_mode;
  assign rvy_y_enabled = i_rvy_y_enabled;
`else
  assign rvy_int_mode  = 1'b0;
  assign rvy_y_enabled = 1'b1;
`endif

  // The enabled tile forms use mew 1 and take priority over ordinary
  // vector memory decode. The following VLOAD and VSTORE forms use a
  // vector width (riscv_pkg::is_vector_mem) and mew 0. Unit-stride
  // addressing (mop 00) by lumop/sumop (bits 24:20):
  //   00000 unit-stride, nf + 1 fields (a segment form when nf > 0);
  //   01000 whole-register, nf 0, 1, 3 or 7 (1, 2, 4 or 8 registers),
  //         unmasked; a store only with width 000;
  //   01011 mask (vlm.v, vsm.v), nf 0, unmasked, width 000;
  //   10000 fault-only-first, loads only, nf + 1 fields.
  // Strided addressing (mop 10); bits 24:20 are rs2. Indexed addressing,
  // unordered (mop 01) and ordered (mop 11); bits 24:20 are vs2 and the width
  // is the index EEW. Both take nf + 1 fields.
  // Rules that depend on the register numbers or vtype are not checked here.
  // Without the vector unit (VECTOR 0) only the one-field unit-stride, the
  // whole-register and the mask forms decode as VLOAD and VSTORE, and the
  // others are illegal here; VS is Off without the unit, so all of them trap.
  function automatic logic vector_mem_ok(input logic [31:0] insn, input logic is_store);
    logic [2:0] nf, width;
    logic [4:0] umop;
    logic vm;
    nf = insn[31:29];
    vm = insn[25];
    umop = insn[24:20];
    width = insn[14:12];
    vector_mem_ok = 1'b0;
    if (VECTOR && riscv_pkg::vector_tile_ok(insn, ZvvmEnabled[0])) begin
      vector_mem_ok = 1'b1;
    end else if (!insn[28] && (insn[27:26] == 2'b00)) begin
      unique case (umop)
        5'b00000: vector_mem_ok = VECTOR || (nf == 3'd0);
        5'b01000:
        vector_mem_ok = vm && ((nf == 3'd0) || (nf == 3'd1) || (nf == 3'd3) || (nf == 3'd7)) &&
            (!is_store || (width == 3'b000));
        5'b01011: vector_mem_ok = vm && (nf == 3'd0) && (width == 3'b000);
        5'b10000: vector_mem_ok = VECTOR && !is_store;
        default: vector_mem_ok = 1'b0;
      endcase
    end else if (VECTOR && !insn[28] && (insn[27:26] != 2'b00)) begin
      vector_mem_ok = 1'b1;
    end
  endfunction

  // The vector arithmetic encodings implemented so far (see vec_engine).
  function automatic logic vector_arith_ok(input logic [5:0] funct6, input logic [2:0] funct3,
                                           input logic vm, input logic [4:0] vs1,
                                           input logic [4:0] vs2);
    logic vv, vx, vi;
    vv = funct3 == 3'b000;
    vx = funct3 == 3'b100;
    vi = funct3 == 3'b011;
    vector_arith_ok = 1'b0;
    if (funct3 == 3'b010) begin
      // vbrev8, vrev8, vbrev, vclz, vctz, vcpop.v
      vector_arith_ok = (funct6 == 6'b010010) &&
          ((vs1 == 5'b01000) || (vs1 == 5'b01001) || (vs1 == 5'b01010) ||
           (vs1 == 5'b01100) || (vs1 == 5'b01101) || (vs1 == 5'b01110));
    end else if (vv || vx || vi) begin
      unique case (funct6)
        // vadd, vand, vor, vxor, vmseq, vmsne, vmsleu, vmsle, vsll, vsrl, vsra,
        // vror (and vror.vi with imm[5] clear)
        6'b000000, 6'b001001, 6'b001010, 6'b001011, 6'b011000, 6'b011001, 6'b011100,
        6'b011101, 6'b100101, 6'b101000, 6'b101001, 6'b010100:
        vector_arith_ok = 1'b1;
        // vandn, vsub, vminu, vmin, vmaxu, vmax, vmsltu, vmslt
        6'b000001, 6'b000010, 6'b000100, 6'b000101, 6'b000110, 6'b000111, 6'b011010, 6'b011011:
        vector_arith_ok = vv || vx;
        // vrsub, vmsgtu, vmsgt
        6'b000011, 6'b011110, 6'b011111: vector_arith_ok = vx || vi;
        // vrol (.vv, .vx); with .vi this is vror.vi with imm[5] set
        6'b010101: vector_arith_ok = 1'b1;
        // vmerge (vm = 0) and vmv.v.* (vm = 1, vs2 = 0)
        6'b010111: vector_arith_ok = !vm || (vs2 == 5'd0);
        default: vector_arith_ok = 1'b0;
      endcase
    end
  endfunction

  always_comb begin
    o_instr_op = riscv_pkg::ADDI;
    o_illegal  = 1'b0;

    unique case (i_instr.opcode)
      // Register-register operations (R-type format)
      riscv_pkg::OPC_OP:
      unique case ({
        i_instr.funct7, i_instr.funct3
      })
        // Base integer arithmetic and logical operations
        10'b0000000_000: o_instr_op = riscv_pkg::ADD;
        10'b0100000_000: o_instr_op = riscv_pkg::SUB;
        10'b0000000_111: o_instr_op = riscv_pkg::AND;
        10'b0000000_110: o_instr_op = riscv_pkg::OR;
        10'b0000000_100: o_instr_op = riscv_pkg::XOR;
        10'b0000000_001: o_instr_op = riscv_pkg::SLL;
        10'b0000000_101: o_instr_op = riscv_pkg::SRL;
        10'b0100000_101: o_instr_op = riscv_pkg::SRA;
        10'b0000000_010: o_instr_op = riscv_pkg::SLT;
        10'b0000000_011: o_instr_op = riscv_pkg::SLTU;
        // M-extension multiply and divide operations
        10'b0000001_000: o_instr_op = riscv_pkg::MUL;
        10'b0000001_001: o_instr_op = riscv_pkg::MULH;
        10'b0000001_010: o_instr_op = riscv_pkg::MULHSU;
        10'b0000001_011: o_instr_op = riscv_pkg::MULHU;
        10'b0000001_100: o_instr_op = riscv_pkg::DIV;
        10'b0000001_101: o_instr_op = riscv_pkg::DIVU;
        10'b0000001_110: o_instr_op = riscv_pkg::REM;
        10'b0000001_111: o_instr_op = riscv_pkg::REMU;
        // Zba extension (address generation)
        10'b0010000_010: o_instr_op = riscv_pkg::SH1ADD;
        10'b0010000_100: o_instr_op = riscv_pkg::SH2ADD;
        10'b0010000_110: o_instr_op = riscv_pkg::SH3ADD;
        // Zbs extension (single-bit operations, register form)
        10'b0010100_001: o_instr_op = riscv_pkg::BSET;
        10'b0100100_001: o_instr_op = riscv_pkg::BCLR;
        10'b0110100_001: o_instr_op = riscv_pkg::BINV;
        10'b0100100_101: o_instr_op = riscv_pkg::BEXT;
        // Zbb extension (basic bit manipulation, register form)
        10'b0100000_111: o_instr_op = riscv_pkg::ANDN;
        10'b0100000_110: o_instr_op = riscv_pkg::ORN;
        10'b0100000_100: o_instr_op = riscv_pkg::XNOR;
        10'b0000101_110: o_instr_op = riscv_pkg::MAX;
        10'b0000101_111: o_instr_op = riscv_pkg::MAXU;
        10'b0000101_100: o_instr_op = riscv_pkg::MIN;
        10'b0000101_101: o_instr_op = riscv_pkg::MINU;
        10'b0110000_001: o_instr_op = riscv_pkg::ROL;
        10'b0110000_101: o_instr_op = riscv_pkg::ROR;
        // Zbc and Zbkc carry-less multiplication
        10'b0000101_001: o_instr_op = riscv_pkg::CLMUL;
        10'b0000101_010: o_instr_op = riscv_pkg::CLMULR;
        10'b0000101_011: o_instr_op = riscv_pkg::CLMULH;
        // Zbkb extension (bit manipulation for crypto)
        10'b0000100_100: o_instr_op = riscv_pkg::PACK;  // Pack the low XLEN/2-bit halves
        10'b0000100_111: o_instr_op = riscv_pkg::PACKH;  // Pack bytes
        // Zbkx extension (crossbar permutations); funct3 001 is BSET above
        10'b0010100_010: o_instr_op = riscv_pkg::XPERM4;  // Permute nibbles
        10'b0010100_100: o_instr_op = riscv_pkg::XPERM8;  // Permute bytes
        // Zicond extension (conditional operations)
        10'b0000111_101: o_instr_op = riscv_pkg::CZERO_EQZ;
        10'b0000111_111: o_instr_op = riscv_pkg::CZERO_NEZ;
        default: o_illegal = 1'b1;
      endcase

      // =========================================================================
      // Register-immediate operations (I-type format)
      // Decoding: opcode -> funct3 -> funct7 -> rs2 (for some Zbb/Zbkb)
      // =========================================================================
      riscv_pkg::OPC_OP_IMM:
      unique case (i_instr.funct3)
        // --- Simple I-type (no funct7 disambiguation) ---
        3'b000: o_instr_op = riscv_pkg::ADDI;  // Add immediate
        3'b111: o_instr_op = riscv_pkg::ANDI;  // AND immediate
        3'b110: o_instr_op = riscv_pkg::ORI;  // OR immediate
        3'b100: o_instr_op = riscv_pkg::XORI;  // XOR immediate
        3'b010: o_instr_op = riscv_pkg::SLTI;  // Set less than immediate (signed)
        3'b011: o_instr_op = riscv_pkg::SLTIU;  // Set less than immediate (unsigned)

        // --- funct3=001: Shift-left family (uses funct7) ---
        3'b001:
        unique case (i_instr.funct7)
          7'b0000000: o_instr_op = riscv_pkg::SLLI;  // Base: Shift left logical
          // shamt[5]=1 (bit 25) is a legal 6-bit base shamt.
          7'b0000001: o_instr_op = riscv_pkg::SLLI;
          7'b0010100: o_instr_op = riscv_pkg::BSETI;  // Zbs: Set single bit
          7'b0100100: o_instr_op = riscv_pkg::BCLRI;  // Zbs: Clear single bit
          7'b0110100: o_instr_op = riscv_pkg::BINVI;  // Zbs: Invert single bit
          // Zbs immediates take 6-bit indices, so bit 25 (index[5]) set is a
          // distinct funct7 that must also decode (funct7[6:1] match).
          7'b0010101: o_instr_op = riscv_pkg::BSETI;
          7'b0100101: o_instr_op = riscv_pkg::BCLRI;
          7'b0110101: o_instr_op = riscv_pkg::BINVI;
          7'b0110000:
          unique case (i_instr.source_reg_2)  // Zbb unary ops (use rs2 field)
            5'b00000: o_instr_op = riscv_pkg::CLZ;  // Count leading zeros
            5'b00001: o_instr_op = riscv_pkg::CTZ;  // Count trailing zeros
            5'b00010: o_instr_op = riscv_pkg::CPOP;  // Population count
            5'b00100: o_instr_op = riscv_pkg::SEXT_B;  // Sign-extend byte
            5'b00101: o_instr_op = riscv_pkg::SEXT_H;  // Sign-extend halfword
            default:  o_illegal = 1'b1;
          endcase
          // Zbkb ZIP (funct7 0000100) is RV32-only; reserved (illegal) here.
          default: o_illegal = 1'b1;
        endcase

        // --- funct3=101: Shift-right family (uses funct7) ---
        3'b101:
        unique case (i_instr.funct7)
          7'b0000000: o_instr_op = riscv_pkg::SRLI;  // Base: Shift right logical
          7'b0100000: o_instr_op = riscv_pkg::SRAI;  // Base: Shift right arithmetic
          // shamt[5]=1 (bit 25) legal for the base shifts (see funct3=001)
          7'b0000001: o_instr_op = riscv_pkg::SRLI;
          7'b0100001: o_instr_op = riscv_pkg::SRAI;
          7'b0100100: o_instr_op = riscv_pkg::BEXTI;  // Zbs: Extract single bit
          7'b0110000: o_instr_op = riscv_pkg::RORI;  // Zbb: Rotate right
          // 6-bit Zbs index / rotate shamt, so bit 25 set decodes too.
          7'b0100101: o_instr_op = riscv_pkg::BEXTI;
          7'b0110001: o_instr_op = riscv_pkg::RORI;
          7'b0010100:
          if (i_instr.source_reg_2 == 5'b00111)
            o_instr_op = riscv_pkg::ORC_B;  // Zbb: OR-combine bytes (shamt=7 only)
          else o_illegal = 1'b1;
          7'b0110100:
          if (i_instr.source_reg_2 == 5'b00111)
            o_instr_op = riscv_pkg::BREV8;  // Zbkb: Bit-reverse bytes
          else o_illegal = 1'b1;
          // REV8's immediate is RV64-keyed (0110101_11000); the RV32 key
          // (0110100_11000) is reserved here.
          7'b0110101:
          if (i_instr.source_reg_2 == 5'b11000) o_instr_op = riscv_pkg::REV8;  // Zbb: Byte-reverse
          else o_illegal = 1'b1;
          // Zbkb UNZIP (funct7 0000100) is RV32-only; reserved (illegal) here.
          default: o_illegal = 1'b1;
        endcase

        default: o_illegal = 1'b1;
      endcase

      // Load upper immediate (U-type)
      riscv_pkg::OPC_LUI: o_instr_op = riscv_pkg::LUI;

      // Add upper immediate to PC (U-type)
      riscv_pkg::OPC_AUIPC: o_instr_op = riscv_pkg::AUIPC;

      // Jump and link (J-type) - unconditional jump, save return address
      riscv_pkg::OPC_JAL: o_instr_op = riscv_pkg::JAL;

      // Jump and link register (I-type) - jump to register value + offset
      riscv_pkg::OPC_JALR:
      if (i_instr.funct3 == 3'b000) o_instr_op = riscv_pkg::JALR;
      else o_illegal = 1'b1;

      // Branch instructions (B-type) - conditional branches
      riscv_pkg::OPC_BRANCH:
      unique case (i_instr.funct3)
        3'b000:  o_instr_op = riscv_pkg::BEQ;  // Branch if equal
        3'b001:  o_instr_op = riscv_pkg::BNE;  // Branch if not equal
        3'b100:  o_instr_op = riscv_pkg::BLT;  // Branch if less than (signed)
        3'b101:  o_instr_op = riscv_pkg::BGE;  // Branch if greater or equal (signed)
        3'b110:  o_instr_op = riscv_pkg::BLTU;  // Branch if less than (unsigned)
        3'b111:  o_instr_op = riscv_pkg::BGEU;  // Branch if greater or equal (unsigned)
        default: o_illegal = 1'b1;
      endcase

      // Load instructions (I-type) - read from memory to register
      riscv_pkg::OPC_LOAD:
      unique case (i_instr.funct3)
        3'b000, 3'b001, 3'b010, 3'b011, 3'b100, 3'b101, 3'b110: o_instr_op = riscv_pkg::LOAD;
        default: o_illegal = 1'b1;
      endcase

      // Store instructions (S-type) - write from register to memory
      riscv_pkg::OPC_STORE:
      unique case (i_instr.funct3)
        3'b000, 3'b001, 3'b010, 3'b011: o_instr_op = riscv_pkg::STORE;
        default: o_illegal = 1'b1;
      endcase

      // RV64 register-immediate word operations (I-type, sext32 results)
      riscv_pkg::OPC_OP_IMM_32: begin
        unique case (i_instr.funct3)
          3'b000: o_instr_op = riscv_pkg::ADDIW;  // Add immediate word
          3'b001:
          unique case (i_instr.funct7)
            // W-form base shift keeps a 5-bit shamt: bit 25 set is illegal.
            7'b0000000: o_instr_op = riscv_pkg::SLLIW;
            // Zba SLLI.UW takes a 6-bit shamt (funct7[6:1] match).
            7'b0000100, 7'b0000101: o_instr_op = riscv_pkg::SLLI_UW;
            7'b0110000:
            unique case (i_instr.source_reg_2)  // Zbb unary word ops
              5'b00000: o_instr_op = riscv_pkg::CLZW;
              5'b00001: o_instr_op = riscv_pkg::CTZW;
              5'b00010: o_instr_op = riscv_pkg::CPOPW;
              default:  o_illegal = 1'b1;
            endcase
            default: o_illegal = 1'b1;
          endcase
          3'b101:
          unique case (i_instr.funct7)
            7'b0000000: o_instr_op = riscv_pkg::SRLIW;
            7'b0100000: o_instr_op = riscv_pkg::SRAIW;
            7'b0110000: o_instr_op = riscv_pkg::RORIW;  // Zbb: 5-bit shamt
            default:    o_illegal = 1'b1;
          endcase
          default: o_illegal = 1'b1;
        endcase
      end

      // RV64 register-register word operations (R-type, sext32 results)
      riscv_pkg::OPC_OP_32: begin
        unique case ({
          i_instr.funct7, i_instr.funct3
        })
          10'b0000000_000: o_instr_op = riscv_pkg::ADDW;
          10'b0100000_000: o_instr_op = riscv_pkg::SUBW;
          10'b0000000_001: o_instr_op = riscv_pkg::SLLW;
          10'b0000000_101: o_instr_op = riscv_pkg::SRLW;
          10'b0100000_101: o_instr_op = riscv_pkg::SRAW;
          // Zba unsigned-word add / shift-adds
          10'b0000100_000: o_instr_op = riscv_pkg::ADD_UW;
          10'b0010000_010: o_instr_op = riscv_pkg::SH1ADD_UW;
          10'b0010000_100: o_instr_op = riscv_pkg::SH2ADD_UW;
          10'b0010000_110: o_instr_op = riscv_pkg::SH3ADD_UW;
          // Zbb word rotates
          10'b0110000_001: o_instr_op = riscv_pkg::ROLW;
          10'b0110000_101: o_instr_op = riscv_pkg::RORW;
          // Zbkb pack word (zext.h rd,rs at 64 encodes as packw rd,rs,x0)
          10'b0000100_100: o_instr_op = riscv_pkg::PACKW;
          // RV64M word forms
          10'b0000001_000: o_instr_op = riscv_pkg::MULW;
          10'b0000001_100: o_instr_op = riscv_pkg::DIVW;
          10'b0000001_101: o_instr_op = riscv_pkg::DIVUW;
          10'b0000001_110: o_instr_op = riscv_pkg::REMW;
          10'b0000001_111: o_instr_op = riscv_pkg::REMUW;
          default: o_illegal = 1'b1;
        endcase
      end

      // FENCE.I (Zifencei) commits after store drain and instruction synchronization.
      // Its full flush clears the front end, Tomasulo state, and fetch_provider
      // buffer, then refetches the fall-through address.
      riscv_pkg::OPC_MISC_MEM:
      unique case (i_instr.funct3)
        3'b000:
        // PAUSE is FENCE with fm=0, pred=W, succ=0 and rd=rs1=x0, which is
        // 0x0100000F. Other funct3=000 encodings, including fence r,0
        // (0x0200000F), decode as FENCE.
        if (i_instr.funct7 == 7'b0000000 && i_instr.source_reg_2 == 5'b10000 &&
            i_instr.source_reg_1 == 5'b0 && i_instr.dest_reg == 5'b0)
          o_instr_op = riscv_pkg::PAUSE;  // Zihintpause: hint to pause
        else o_instr_op = riscv_pkg::FENCE;  // FENCE (memory ordering)
        3'b001: o_instr_op = riscv_pkg::FENCE_I;  // FENCE.I (instruction fetch ordering)
        // CBO.ZERO (Zicboz) is 0x0040A00F with any rs1: funct12 0x004, rd x0.
        // Zicbom: CBO.INVAL funct12 0x000, CBO.CLEAN 0x001, CBO.FLUSH 0x002,
        // each with rd x0 and any rs1. Other funct12 values are illegal.
        3'b010:
        if (i_instr.funct7 != 7'b0000000 || i_instr.dest_reg != 5'b0) o_illegal = 1'b1;
        else
          unique case (i_instr.source_reg_2)
            5'b00100: o_instr_op = riscv_pkg::CBO_ZERO;
            5'b00000: o_instr_op = i_cbo_inval_flush ? riscv_pkg::CBO_FLUSH : riscv_pkg::CBO_INVAL;
            5'b00001: o_instr_op = riscv_pkg::CBO_CLEAN;
            5'b00010: o_instr_op = riscv_pkg::CBO_FLUSH;
            default:  o_illegal = 1'b1;
          endcase
        default: o_illegal = 1'b1;
      endcase

      // CSR and SYSTEM instructions (Zicsr extension + privileged)
      // funct3=000 is privileged, 100 is Zimop, and the others are CSR operations.
      riscv_pkg::OPC_CSR:
      unique case (i_instr.funct3)
        3'b000:  // PRIV - privileged system instructions
        // SFENCE.VMA (funct7 0x09) and Svinval's SINVAL.VMA (funct7 0x0B) use
        // rs1 and rs2 as their address and ASID filters; rd != x0 is reserved.
        if (i_instr.funct7 == 7'b0001001 || i_instr.funct7 == 7'b0001011)
          if (i_instr.dest_reg == 5'b0) o_instr_op = riscv_pkg::SFENCE_VMA;
          else o_illegal = 1'b1;
        else if (i_instr.source_reg_1 != 5'b0 || i_instr.dest_reg != 5'b0)
          // Every remaining SYSTEM funct3=000 instruction has rs1 = rd = x0.
          o_illegal = 1'b1;
        else
          unique case ({
            i_instr.funct7, i_instr.source_reg_2
          })
            // ECALL: environment call (system call) - encoding 0x00000073
            12'b0000000_00000: o_instr_op = riscv_pkg::ECALL;
            // EBREAK: breakpoint exception - encoding 0x00100073
            12'b0000000_00001: o_instr_op = riscv_pkg::EBREAK;
            // MRET: return from machine-mode trap - encoding 0x30200073
            12'b0011000_00010: o_instr_op = riscv_pkg::MRET;
            // SRET: return from supervisor-mode trap - encoding 0x10200073
            12'b0001000_00010: o_instr_op = riscv_pkg::SRET;
            // WFI: wait for interrupt - encoding 0x10500073
            12'b0001000_00101: o_instr_op = riscv_pkg::WFI;
            // DRET: return from Debug Mode - encoding 0x7B200073
            12'b0111101_10010: o_instr_op = riscv_pkg::DRET;
            // Svinval SFENCE.W.INVAL (0x18000073) and SFENCE.INVAL.IR
            // (0x18100073), rs1 = rd = 0. SINVAL.VMA performs the full SFENCE
            // invalidation, so these retire as FENCE; id_stage rejects U-mode.
            12'b0001100_00000, 12'b0001100_00001: o_instr_op = riscv_pkg::FENCE;
            // Zawrs WRS.NTO (0x00D00073) and WRS.STO (0x01D00073), rs1 = rd = 0.
            // FROST never stalls (the stall is optional), so both retire as
            // the no-operand PAUSE hint. id_stage makes WRS.NTO illegal below
            // M while mstatus.TW is set.
            12'b0000000_01101, 12'b0000000_11101: o_instr_op = riscv_pkg::PAUSE;
            default: o_illegal = 1'b1;
          endcase
        // Zimop: MOP.R.n is 1 n[4] 00 n[3:2] 0111 n[1:0] rs1 100 rd and
        // MOP.RR.n is 1 n[2] 00 n[1:0] 1 rs2 rs1 100 rd. FROST implements no
        // extension that redefines them, so each writes zero to rd. Other
        // funct3=100 encodings (the hypervisor loads and stores) are illegal.
        3'b100:
        if (i_instr.funct7[6] && i_instr.funct7[4:3] == 2'b00 &&
            (i_instr.funct7[0] || i_instr.source_reg_2[4:2] == 3'b111))
          o_instr_op = riscv_pkg::MOP;
        else o_illegal = 1'b1;
        riscv_pkg::CSR_RW, riscv_pkg::CSR_RS, riscv_pkg::CSR_RC:
        o_instr_op = riscv_pkg::CSR_REG;  // Register-source CSR read/modify/write
        riscv_pkg::CSR_RWI, riscv_pkg::CSR_RSI, riscv_pkg::CSR_RCI:
        o_instr_op = riscv_pkg::CSR_IMM;  // Immediate-source CSR read/modify/write
        default: o_illegal = 1'b1;
      endcase

      // A extension (atomics): funct3=010 selects the .W forms, 011 the RV64 .D
      // forms (dispatch reads funct3[1:0] for mem_size). funct5 is in funct7[6:2].
      riscv_pkg::OPC_AMO:
      if (i_instr.funct3 == 3'b010 || i_instr.funct3 == 3'b011)
        unique case (i_instr.funct7[6:2])  // funct5
          5'b00010:
          if (i_instr.source_reg_2 == 5'b0) o_instr_op = riscv_pkg::LR;
          else o_illegal = 1'b1;
          5'b00011: o_instr_op = riscv_pkg::SC;
          5'b00001: o_instr_op = riscv_pkg::AMOSWAP;
          5'b00000: o_instr_op = riscv_pkg::AMOADD;
          5'b00100: o_instr_op = riscv_pkg::AMOXOR;
          5'b01100: o_instr_op = riscv_pkg::AMOAND;
          5'b01000: o_instr_op = riscv_pkg::AMOOR;
          5'b10000: o_instr_op = riscv_pkg::AMOMIN;
          5'b10100: o_instr_op = riscv_pkg::AMOMAX;
          5'b11000: o_instr_op = riscv_pkg::AMOMINU;
          5'b11100: o_instr_op = riscv_pkg::AMOMAXU;
          default: o_illegal = 1'b1;
        endcase
      // RVY: Zabhlrsc. funct3=000 (.B) and 001 (.H) define LR and SC only
      // (riscv-cheri a-st-ext.adoc: required with RVY and Zalrsc); the Zabha
      // byte and halfword AMOs stay illegal. Without RVY the arm does not
      // exist.
      else if (riscv_pkg::RVY && (i_instr.funct3 == 3'b000 || i_instr.funct3 == 3'b001))
        unique case (i_instr.funct7[6:2])  // funct5
          5'b00010:
          if (i_instr.source_reg_2 == 5'b0) o_instr_op = riscv_pkg::LR;
          else o_illegal = 1'b1;
          5'b00011: o_instr_op = riscv_pkg::SC;
          default: o_illegal = 1'b1;
        endcase
      else o_illegal = 1'b1;

      // =========================================================================
      // F/D extensions (single- and double-precision floating-point)
      // =========================================================================

      // FLH/FLW/FLD - Load floating-point half/word/double (I-type format; width from funct3[1:0])
      // Uses integer rs1 for address, writes to FP rd
      // Vector loads share the opcode, with a vector width (VLOAD).
      riscv_pkg::OPC_LOAD_FP:
      if (i_instr.funct3 == 3'b001 || i_instr.funct3 == 3'b010 || i_instr.funct3 == 3'b011) begin
        o_instr_op = riscv_pkg::LOAD_FP;
      end else if (riscv_pkg::is_vector_mem(
              i_instr.opcode, i_instr.funct3
          ) && vector_mem_ok(
              32'(i_instr), 1'b0
          )) begin
        o_instr_op = riscv_pkg::VLOAD;
      end else o_illegal = 1'b1;

      // FSH/FSW/FSD - Store floating-point half/word/double (S-type format; width from funct3[1:0])
      // Uses integer rs1 for address, FP rs2 for data
      // Vector stores share the opcode, with a vector width (VSTORE).
      riscv_pkg::OPC_STORE_FP:
      if (i_instr.funct3 == 3'b001 || i_instr.funct3 == 3'b010 || i_instr.funct3 == 3'b011) begin
        o_instr_op = riscv_pkg::STORE_FP;
      end else if (riscv_pkg::is_vector_mem(
              i_instr.opcode, i_instr.funct3
          ) && vector_mem_ok(
              32'(i_instr), 1'b1
          )) begin
        o_instr_op = riscv_pkg::VSTORE;
      end else o_illegal = 1'b1;

      // Fused multiply-add variants (R4-type format)
      // rs3 is in funct7[6:2], fmt is in funct7[1:0] (00=S, 01=D, 10=H)
      riscv_pkg::OPC_FMADD:
      if (!i_instr.funct7[0])  // fmt=S or H
        o_instr_op = riscv_pkg::FMADD_S;  // rd = (rs1 * rs2) + rs3
      else if (i_instr.funct7[1:0] == 2'b01)  // fmt=D
        o_instr_op = riscv_pkg::FMADD_D;
      else o_illegal = 1'b1;

      riscv_pkg::OPC_FMSUB:
      if (!i_instr.funct7[0])  // fmt=S or H
        o_instr_op = riscv_pkg::FMSUB_S;  // rd = (rs1 * rs2) - rs3
      else if (i_instr.funct7[1:0] == 2'b01)  // fmt=D
        o_instr_op = riscv_pkg::FMSUB_D;
      else o_illegal = 1'b1;

      riscv_pkg::OPC_FNMSUB:
      if (!i_instr.funct7[0])  // fmt=S or H
        o_instr_op = riscv_pkg::FNMSUB_S;  // rd = -(rs1 * rs2) + rs3
      else if (i_instr.funct7[1:0] == 2'b01)  // fmt=D
        o_instr_op = riscv_pkg::FNMSUB_D;
      else o_illegal = 1'b1;

      riscv_pkg::OPC_FNMADD:
      if (!i_instr.funct7[0])  // fmt=S or H
        o_instr_op = riscv_pkg::FNMADD_S;  // rd = -(rs1 * rs2) - rs3
      else if (i_instr.funct7[1:0] == 2'b01)  // fmt=D
        o_instr_op = riscv_pkg::FNMADD_D;
      else o_illegal = 1'b1;

      // Vector configuration (OP-V, funct3 111): vsetvli (bit 31 clear),
      // vsetivli (bits 31:30 set), vsetvl (bits 31:25 = 1000000). Every other
      // reserved configuration encoding is illegal. VS Off rejects OP-V.
      riscv_pkg::OPC_OP_V:
      if (i_instr.funct3 == 3'b010 && i_instr.funct7[6:1] == 6'b010000 &&
          (i_instr.source_reg_1 == 5'b10000 || i_instr.source_reg_1 == 5'b10001 ||
           (i_instr.source_reg_1 == 5'b00000 && i_instr.funct7[0]))) begin
        // vcpop.m, vfirst.m, vmv.x.s (unmasked only)
        o_instr_op = riscv_pkg::VTOX;
      end else if (VECTOR && riscv_pkg::vector_matrix_ok(
              32'(i_instr), ZvvmEnabled[1], ZvvmEnabled[2]
          )) begin
        o_instr_op = riscv_pkg::VARITH_M;
      end else if (VECTOR && riscv_pkg::vector_fp_ok(32'(i_instr))) begin
        // Vector FP, with the vector unit: vfmv.f.s (VTOF), the f-register
        // scalar forms (OPFVF, VARITH_F) and the vector-vector forms (OPFVV,
        // VARITH)
        if (i_instr.funct3 == 1 && i_instr.funct7[6:1] == 6'h10) o_instr_op = riscv_pkg::VTOF;
        else o_instr_op = i_instr.funct3 == 5 ? riscv_pkg::VARITH_F : riscv_pkg::VARITH;
      end else if (i_instr.funct3 != 3'b111) begin
        // Vector arithmetic the engine executes: OPIVV (000), OPIVX (100),
        // OPIVI (011) by funct6 with each form the specification defines, and
        // the Zvbb unary group and the integer element sequencer's encodings.
        if (vector_arith_ok(
                i_instr.funct7[6:1],
                i_instr.funct3,
                i_instr.funct7[0],
                i_instr.source_reg_1,
                i_instr.source_reg_2
            ) || riscv_pkg::vector_int_extra_ok(
                32'(i_instr)
            ) || (VECTOR && riscv_pkg::VectorDot4 && riscv_pkg::vector_dot4(
                32'(i_instr)
            )) || (VECTOR && riscv_pkg::vector_crypto_ok(
                32'(i_instr)
            )))
          o_instr_op = ((i_instr.funct3 == 3'b100) || (i_instr.funct3 == 3'b110)) ?
              riscv_pkg::VARITH_X : riscv_pkg::VARITH;
        else o_illegal = 1'b1;
      end else if (!i_instr.funct7[6]) o_instr_op = riscv_pkg::VSETVLI;
      else if (i_instr.funct7[6:5] == 2'b11) o_instr_op = riscv_pkg::VSETIVLI;
      else if (i_instr.funct7 == 7'b1000000) o_instr_op = riscv_pkg::VSETVL;
      else o_illegal = 1'b1;

      riscv_pkg::OPC_OP_VE:
      if (VECTOR && riscv_pkg::vector_crypto_ok(32'(i_instr))) o_instr_op = riscv_pkg::VARITH_C;
      else o_illegal = 1'b1;

      // FP arithmetic operations (R-type format)
      // funct7 determines the operation, funct3 is rounding mode (or sub-operation).
      // Half precision (funct7[1:0] = 10) shares the single-precision arms.
      riscv_pkg::OPC_OP_FP:
      unique case (i_instr.funct7)
        // Basic arithmetic (rd = fs1 op fs2)
        7'b0000000, 7'b0000010: o_instr_op = riscv_pkg::FADD_S;  // Floating-point add
        7'b0000001: o_instr_op = riscv_pkg::FADD_D;  // Floating-point add (double)
        7'b0000100, 7'b0000110: o_instr_op = riscv_pkg::FSUB_S;  // Floating-point subtract
        7'b0000101: o_instr_op = riscv_pkg::FSUB_D;  // Floating-point subtract (double)
        7'b0001000, 7'b0001010: o_instr_op = riscv_pkg::FMUL_S;  // Floating-point multiply
        7'b0001001: o_instr_op = riscv_pkg::FMUL_D;  // Floating-point multiply (double)
        7'b0001100, 7'b0001110: o_instr_op = riscv_pkg::FDIV_S;  // Floating-point divide
        7'b0001101: o_instr_op = riscv_pkg::FDIV_D;  // Floating-point divide (double)

        // Square root (rd = sqrt(fs1), rs2 must be 0)
        7'b0101100, 7'b0101110:
        if (i_instr.source_reg_2 == 5'b00000) o_instr_op = riscv_pkg::FSQRT_S;
        else o_illegal = 1'b1;
        7'b0101101:
        if (i_instr.source_reg_2 == 5'b00000) o_instr_op = riscv_pkg::FSQRT_D;
        else o_illegal = 1'b1;

        // Sign injection (rd = sign-manipulated fs1 using fs2's sign)
        7'b0010000, 7'b0010010:
        unique case (i_instr.funct3)
          3'b000:  o_instr_op = riscv_pkg::FSGNJ_S;  // Copy fs2's sign to fs1
          3'b001:  o_instr_op = riscv_pkg::FSGNJN_S;  // Copy negated fs2's sign to fs1
          3'b010:  o_instr_op = riscv_pkg::FSGNJX_S;  // XOR fs1's sign with fs2's sign
          default: o_illegal = 1'b1;
        endcase
        7'b0010001:
        unique case (i_instr.funct3)
          3'b000:  o_instr_op = riscv_pkg::FSGNJ_D;
          3'b001:  o_instr_op = riscv_pkg::FSGNJN_D;
          3'b010:  o_instr_op = riscv_pkg::FSGNJX_D;
          default: o_illegal = 1'b1;
        endcase

        // Min/Max (rd = min/max(fs1, fs2))
        7'b0010100, 7'b0010110:
        unique case (i_instr.funct3)
          3'b000:  o_instr_op = riscv_pkg::FMIN_S;  // Floating-point minimum
          3'b001:  o_instr_op = riscv_pkg::FMAX_S;  // Floating-point maximum
          3'b010:  o_instr_op = riscv_pkg::FMINM_S;  // Zfa: NaN-propagating minimum
          3'b011:  o_instr_op = riscv_pkg::FMAXM_S;  // Zfa: NaN-propagating maximum
          default: o_illegal = 1'b1;
        endcase
        7'b0010101:
        unique case (i_instr.funct3)
          3'b000:  o_instr_op = riscv_pkg::FMIN_D;
          3'b001:  o_instr_op = riscv_pkg::FMAX_D;
          3'b010:  o_instr_op = riscv_pkg::FMINM_D;
          3'b011:  o_instr_op = riscv_pkg::FMAXM_D;
          default: o_illegal = 1'b1;
        endcase

        // Convert FP to signed/unsigned integer (rd = int(fs1)). rs2 selects
        // the signedness and, on RV64, the integer width (the L forms).
        7'b1100000, 7'b1100010:
        unique case (i_instr.source_reg_2)
          5'b00000: o_instr_op = riscv_pkg::FCVT_W_S;  // Convert to signed 32-bit
          5'b00001: o_instr_op = riscv_pkg::FCVT_WU_S;  // Convert to unsigned 32-bit
          5'b00010: o_instr_op = riscv_pkg::FCVT_L_S;  // Convert to signed 64-bit
          5'b00011: o_instr_op = riscv_pkg::FCVT_LU_S;  // Convert to unsigned 64-bit
          default:  o_illegal = 1'b1;
        endcase
        7'b1100001:
        unique case (i_instr.source_reg_2)
          5'b00000: o_instr_op = riscv_pkg::FCVT_W_D;
          5'b00001: o_instr_op = riscv_pkg::FCVT_WU_D;
          5'b00010: o_instr_op = riscv_pkg::FCVT_L_D;
          5'b00011: o_instr_op = riscv_pkg::FCVT_LU_D;
          // Zfa FCVTMOD.W.D: only rm = RTZ is legal
          5'b01000:
          if (i_instr.funct3 == 3'b001) o_instr_op = riscv_pkg::FCVTMOD_W_D;
          else o_illegal = 1'b1;
          default: o_illegal = 1'b1;
        endcase

        // Convert signed/unsigned integer to FP (fd = float(rs1)). rs2 selects
        // the signedness and, on RV64, the integer width (the L forms).
        7'b1101000, 7'b1101010:
        unique case (i_instr.source_reg_2)
          5'b00000: o_instr_op = riscv_pkg::FCVT_S_W;  // Convert from signed 32-bit
          5'b00001: o_instr_op = riscv_pkg::FCVT_S_WU;  // Convert from unsigned 32-bit
          5'b00010: o_instr_op = riscv_pkg::FCVT_S_L;  // Convert from signed 64-bit
          5'b00011: o_instr_op = riscv_pkg::FCVT_S_LU;  // Convert from unsigned 64-bit
          default:  o_illegal = 1'b1;
        endcase
        7'b1101001:
        unique case (i_instr.source_reg_2)
          5'b00000: o_instr_op = riscv_pkg::FCVT_D_W;
          5'b00001: o_instr_op = riscv_pkg::FCVT_D_WU;
          5'b00010: o_instr_op = riscv_pkg::FCVT_D_L;
          5'b00011: o_instr_op = riscv_pkg::FCVT_D_LU;
          default:  o_illegal = 1'b1;
        endcase

        // Convert between half, single and double precision. rs2
        // names the source format: 00000 S, 00001 D, 00010 H.
        // Zfbfmin uses rs2=6 for widening and rs2=8 for narrowing.
        // Zfa FROUND (rs2 00100) and FROUNDNX (rs2 00101) share these funct7s.
        7'b0100000:
        if (i_instr.source_reg_2 == 5'b00001) o_instr_op = riscv_pkg::FCVT_S_D;
        else if (i_instr.source_reg_2 == 5'b00010) o_instr_op = riscv_pkg::FCVT_S_H;
        else if (riscv_pkg::Zfbfmin && i_instr.source_reg_2 == 5'd6)
          o_instr_op = riscv_pkg::FCVT_S_BF16;
        else if (i_instr.source_reg_2 == 5'b00100) o_instr_op = riscv_pkg::FROUND_S;
        else if (i_instr.source_reg_2 == 5'b00101) o_instr_op = riscv_pkg::FROUNDNX_S;
        else o_illegal = 1'b1;
        7'b0100001:
        if (i_instr.source_reg_2 == 5'b00000) o_instr_op = riscv_pkg::FCVT_D_S;
        else if (i_instr.source_reg_2 == 5'b00010) o_instr_op = riscv_pkg::FCVT_D_H;
        else if (i_instr.source_reg_2 == 5'b00100) o_instr_op = riscv_pkg::FROUND_D;
        else if (i_instr.source_reg_2 == 5'b00101) o_instr_op = riscv_pkg::FROUNDNX_D;
        else o_illegal = 1'b1;
        7'b0100010:
        if (i_instr.source_reg_2 == 5'b00000) o_instr_op = riscv_pkg::FCVT_H_S;
        else if (i_instr.source_reg_2 == 5'b00001) o_instr_op = riscv_pkg::FCVT_H_D;
        else if (riscv_pkg::Zfbfmin && i_instr.source_reg_2 == 5'd8)
          o_instr_op = riscv_pkg::FCVT_BF16_S;
        else if (i_instr.source_reg_2 == 5'b00100) o_instr_op = riscv_pkg::FROUND_S;
        else if (i_instr.source_reg_2 == 5'b00101) o_instr_op = riscv_pkg::FROUNDNX_S;
        else o_illegal = 1'b1;

        // Move FP bits to integer register, or classify (rd = bits(fs1) or class(fs1))
        7'b1110000:
        if (i_instr.source_reg_2 == 5'b00000)
          unique case (i_instr.funct3)
            3'b000:  o_instr_op = riscv_pkg::FMV_X_W;  // Move FP bits to integer
            3'b001:  o_instr_op = riscv_pkg::FCLASS_S;  // Classify FP value
            default: o_illegal = 1'b1;
          endcase
        else o_illegal = 1'b1;
        7'b1110001:
        if (i_instr.source_reg_2 == 5'b00000)
          unique case (i_instr.funct3)
            // Move double bits to integer register (rd = bits(fs1))
            3'b000:  o_instr_op = riscv_pkg::FMV_X_D;
            3'b001:  o_instr_op = riscv_pkg::FCLASS_D;
            default: o_illegal = 1'b1;
          endcase
        else o_illegal = 1'b1;

        7'b1110010:
        if (i_instr.source_reg_2 == 5'b00000)
          unique case (i_instr.funct3)
            // Move half bits to integer register (rd = sext16(fs1[15:0]))
            3'b000:  o_instr_op = riscv_pkg::FMV_X_H;
            3'b001:  o_instr_op = riscv_pkg::FCLASS_S;
            default: o_illegal = 1'b1;
          endcase
        else o_illegal = 1'b1;

        // Move integer bits to FP register (fd = bits(rs1))
        // Zfa FLI.S (rs2 00001): rs1 indexes the constant table
        7'b1111000:
        if (i_instr.source_reg_2 == 5'b00000 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FMV_W_X;
        else if (i_instr.source_reg_2 == 5'b00001 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FLI_S;
        else o_illegal = 1'b1;
        // RV64: move integer bits to double register (fd = bits(rs1))
        7'b1111001:
        if (i_instr.source_reg_2 == 5'b00000 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FMV_D_X;
        else if (i_instr.source_reg_2 == 5'b00001 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FLI_D;
        else o_illegal = 1'b1;
        // Move integer bits to half register (fd = NaN-boxed rs1[15:0])
        7'b1111010:
        if (i_instr.source_reg_2 == 5'b00000 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FMV_H_X;
        else if (i_instr.source_reg_2 == 5'b00001 && i_instr.funct3 == 3'b000)
          o_instr_op = riscv_pkg::FLI_H;
        else o_illegal = 1'b1;

        // Comparison (rd = compare(fs1, fs2), result is 0 or 1 in integer register)
        7'b1010000, 7'b1010010:
        unique case (i_instr.funct3)
          3'b010:  o_instr_op = riscv_pkg::FEQ_S;  // Floating-point equal
          3'b001:  o_instr_op = riscv_pkg::FLT_S;  // Floating-point less than
          3'b000:  o_instr_op = riscv_pkg::FLE_S;  // Floating-point less than or equal
          3'b100:  o_instr_op = riscv_pkg::FLEQ_S;  // Zfa: quiet less than or equal
          3'b101:  o_instr_op = riscv_pkg::FLTQ_S;  // Zfa: quiet less than
          default: o_illegal = 1'b1;
        endcase
        7'b1010001:
        unique case (i_instr.funct3)
          3'b010:  o_instr_op = riscv_pkg::FEQ_D;
          3'b001:  o_instr_op = riscv_pkg::FLT_D;
          3'b000:  o_instr_op = riscv_pkg::FLE_D;
          3'b100:  o_instr_op = riscv_pkg::FLEQ_D;
          3'b101:  o_instr_op = riscv_pkg::FLTQ_D;
          default: o_illegal = 1'b1;
        endcase

        default: o_illegal = 1'b1;
      endcase

`ifdef FROST_RVY
      // RVY capability operations (riscv-cheri, "RVY instruction encodings"),
      // with Zylg. Every encoding of this opcode that is not listed is
      // illegal: Zyseal's YUNSEALT and Zybndsrdw's YBNDSRDW, which are not
      // implemented, and the Zyhybrid forms (YMODEW and YMODESW at funct7
      // 0101011, YMODER at funct5 00110) unless the build is the hybrid one.
      // With Zyhybrid the opcode is RVY's only while the Y enable is set;
      // otherwise it is custom-3 again, which FROST leaves illegal.
      riscv_pkg::OPC_RVY_A:
      if (!rvy_y_enabled) o_illegal = 1'b1;
      else begin
        unique case (i_instr.funct3)
          3'b000:
          unique case (i_instr.funct7)
            // funct7[2:0] names the capability operands: rs2, rs1, rd.
            7'b0000001: o_instr_op = riscv_pkg::YHIW;
            // YADD with rs2 = x0 is YMV.
            7'b0000011:
            o_instr_op = (i_instr.source_reg_2 == 5'd0) ? riscv_pkg::YMV : riscv_pkg::YADD;
            7'b0001011: o_instr_op = riscv_pkg::YADDRW;
            7'b0010011: o_instr_op = riscv_pkg::YPERMC;
            7'b0011011: o_instr_op = riscv_pkg::YBNDSW;
            7'b0100011: o_instr_op = riscv_pkg::YBNDSRW;
            7'b0000101: o_instr_op = riscv_pkg::YSH1ADD;
            7'b0001101: o_instr_op = riscv_pkg::YSH2ADD;
            7'b0010101: o_instr_op = riscv_pkg::YSH3ADD;
            7'b0011101: o_instr_op = riscv_pkg::YSH4ADD;
            7'b0100101: o_instr_op = riscv_pkg::YSH1ADD_UW;
            7'b0101101: o_instr_op = riscv_pkg::YSH2ADD_UW;
            7'b0110101: o_instr_op = riscv_pkg::YSH3ADD_UW;
            7'b0111101: o_instr_op = riscv_pkg::YSH4ADD_UW;
            7'b0000110: o_instr_op = riscv_pkg::YEQ;
            7'b0001110: o_instr_op = riscv_pkg::YSS;
            7'b0000111: o_instr_op = riscv_pkg::YUNSEALS;
            7'b0001111: o_instr_op = riscv_pkg::YBLD;
            // YSEALE defines rs1 as 0.
            7'b0010111:
            if (i_instr.source_reg_1 == 5'd0) o_instr_op = riscv_pkg::YSEALE;
            else o_illegal = 1'b1;
`ifdef FROST_RVY_HYBRID
            // Zyhybrid's YMODEW defines rd as not x0: with rd = x0 the funct7
            // holds YMODESW, which changes the PCC's pointer mode and is
            // decoded as FENCE.I: it retires alone with a full flush and a
            // refetch at the next instruction, so the mode changes only at a
            // flush (cpu_ooo installs the new mode from the committed
            // instruction's bits, riscv_pkg::rvy_insn_is_ymodesw).
            7'b0101011:
            if (i_instr.dest_reg != 5'd0) o_instr_op = riscv_pkg::YMODEW;
            else if (riscv_pkg::rvy_insn_is_ymodesw(i_instr)) o_instr_op = riscv_pkg::FENCE_I;
            else o_illegal = 1'b1;
`endif
            // One-operand forms: bits 24:20 select the operation.
            7'b1111000:
            if (i_instr.source_reg_2 == 5'd0) o_instr_op = riscv_pkg::YAMASK;
            else o_illegal = 1'b1;
            7'b1111010:
            unique case (i_instr.source_reg_2)
              5'b00000: o_instr_op = riscv_pkg::YBASER;
              5'b00001: o_instr_op = riscv_pkg::YPERMR;
              5'b00010: o_instr_op = riscv_pkg::YTOPR;
              5'b00011: o_instr_op = riscv_pkg::YLENR;
              5'b00100: o_instr_op = riscv_pkg::YTAGR;
              5'b00101: o_instr_op = riscv_pkg::YTYPER;
              5'b00111: o_instr_op = riscv_pkg::YHIR;
`ifdef FROST_RVY_HYBRID
              5'b00110: o_instr_op = riscv_pkg::YMODER;
`endif
              default:  o_illegal = 1'b1;
            endcase
            default: o_illegal = 1'b1;
          endcase
          // LY (I-type) and SY (S-type): the capability load and store are
          // the LOAD and STORE operations at capability width, which dispatch
          // marks from this opcode and funct3 (riscv_pkg::rvy_is_cap_mem).
          3'b001: o_instr_op = riscv_pkg::LOAD;
          3'b010: o_instr_op = riscv_pkg::STORE;
          // LR.Y, SC.Y and AMOSWAP.Y (R-type, funct5 in bits 31:27, aq and rl
          // in bits 26:25): the LR, SC and AMOSWAP operations at capability
          // width, marked as LY and SY are. LR.Y's rs2 field is 0.
          3'b011:
          unique case (i_instr.funct7[6:2])
            5'b00010:
            if (i_instr.source_reg_2 == 5'd0) o_instr_op = riscv_pkg::LR;
            else o_illegal = 1'b1;
            5'b00011: o_instr_op = riscv_pkg::SC;
            5'b00001: o_instr_op = riscv_pkg::AMOSWAP;
            default: o_illegal = 1'b1;
          endcase
          // YADDI and YBNDSWI are YADD and YBNDSW with an immediate, which
          // dispatch selects by funct3.
          3'b100: o_instr_op = riscv_pkg::YADD;
          // YBNDSWI: bits 31:29 are 111 and bits 28:20 the 9-bit immediate.
          3'b101:
          if (i_instr.funct7[6:4] == 3'b111) o_instr_op = riscv_pkg::YBNDSW;
          else o_illegal = 1'b1;
          default: o_illegal = 1'b1;
        endcase
      end
`endif

      default: begin
        o_instr_op = riscv_pkg::ADDI;
        o_illegal  = 1'b1;
      end
    endcase

    // RVY: a memory access is authorised by the capability in its base
    // register, and x0 holds the NULL capability, so every load, store and
    // atomic encoding with rs1 = x0 is reserved (riscv-cheri, "Capability
    // Checks"; the Sail's valid_mem_base_reg) and decoded as illegal, LY, SY
    // and the capability atomics included. The vector loads and stores share
    // the FP opcodes. The cache-block operations (MISC-MEM funct3 010:
    // CBO.CLEAN, CBO.FLUSH, CBO.INVAL and CBO.ZERO) are authorised the same
    // way; prefetch is a hint on OP-IMM and stays a no-op. In Integer Pointer
    // Mode the authority is ddc and rs1 = x0 is an address of zero, so the
    // encodings are legal there.
    if (riscv_pkg::RVY && !rvy_int_mode && (i_instr.source_reg_1 == 5'd0) &&
        ((i_instr.opcode == riscv_pkg::OPC_LOAD) || (i_instr.opcode == riscv_pkg::OPC_STORE) ||
         (i_instr.opcode == riscv_pkg::OPC_LOAD_FP) ||
         (i_instr.opcode == riscv_pkg::OPC_STORE_FP) ||
         (i_instr.opcode == riscv_pkg::OPC_AMO) ||
         ((i_instr.opcode == riscv_pkg::OPC_MISC_MEM) && (i_instr.funct3 == 3'b010)) ||
        // LY, SY, LR.Y, SC.Y and AMOSWAP.Y (the test of
        // riscv_pkg::rvy_is_cap_mem, written out: a function call here would
        // exist without RVY).
        ((i_instr.opcode == riscv_pkg::OPC_RVY_A) &&
          ((i_instr.funct3 == 3'b001) || (i_instr.funct3 == 3'b010) ||
           (i_instr.funct3 == 3'b011))))) begin
      o_illegal = 1'b1;
    end

    // Zyhybrid: with the Y enable clear, the CSRs RVY adds do not exist
    // (riscv-priv-integration.adoc, "Y Enable"), so a CSR instruction naming
    // one is illegal: the thread identifier capabilities and the debug root
    // capability with its selector, and ddc.
    if (riscv_pkg::RVYHybrid && !rvy_y_enabled && (i_instr.opcode == riscv_pkg::OPC_CSR) &&
        (i_instr.funct3[1:0] != 2'b00) &&
        (({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrDdc) ||
         ({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrMtidc) ||
         ({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrStidc) ||
         ({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrUtidc) ||
         ({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrDrootcsel) ||
         ({i_instr.funct7, i_instr.source_reg_2} == riscv_pkg::CsrDrootc))) begin
      o_illegal = 1'b1;
    end

    // Reserved rounding mode check: rm=101 and rm=110 are reserved per RISC-V spec.
    // FP instructions that use funct3 as sub-operation (FSGNJ, FMIN/FMAX, FEQ/FLT/FLE,
    // FCLASS, FMV) already validate funct3 via specific case arms above.
    if (i_instr.funct3 == 3'b101 || i_instr.funct3 == 3'b110) begin
      case (i_instr.opcode)
        riscv_pkg::OPC_FMADD, riscv_pkg::OPC_FMSUB, riscv_pkg::OPC_FNMSUB, riscv_pkg::OPC_FNMADD:
        o_illegal = 1'b1;
        riscv_pkg::OPC_OP_FP:
        case (i_instr.funct7)
          7'b0000000, 7'b0000001, 7'b0000010,  // FADD.S/D/H
          7'b0000100, 7'b0000101, 7'b0000110,  // FSUB.S/D/H
          7'b0001000, 7'b0001001, 7'b0001010,  // FMUL.S/D/H
          7'b0001100, 7'b0001101, 7'b0001110,  // FDIV.S/D/H
          7'b0101100, 7'b0101101, 7'b0101110,  // FSQRT.S/D/H
          7'b1100000, 7'b1100001, 7'b1100010,  // FCVT.{W,WU,L,LU}.S/D/H
          7'b1101000, 7'b1101001, 7'b1101010,  // FCVT.S/D/H.{W,WU,L,LU}
          7'b0100000, 7'b0100001,  // FCVT.S.D/S.H/S.BF16, FCVT.D.S/D.H, FROUND.S/D
          7'b0100010:  // FCVT.H.S, FCVT.H.D, FCVT.BF16.S, FROUND.H
          o_illegal = 1'b1;
          default: ;  // Other OPC_OP_FP ops use funct3 for sub-op, already checked
        endcase
        default: ;  // Non-FP opcodes don't use funct3 as rm
      endcase
    end
  end

endmodule : instr_decoder
