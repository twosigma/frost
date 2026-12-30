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
  RISC-V Compressed (RVC) instruction decompressor: expands a 16-bit
  compressed instruction into its 32-bit equivalent.

  Bits [1:0] select the quadrant:
  - Quadrant 0 (00): Register-relative (x8-x15) loads/stores, C.ADDI4SPN
  - Quadrant 1 (01): Control flow, arithmetic, immediates
  - Quadrant 2 (10): Register ops, stack-pointer-relative ops
  - Quadrant 3 (11): Not compressed (32-bit instruction)

  Compressed registers (3-bit) map to x8-x15: reg' = {2'b01, 3-bit-value}

  This is the RV64C table. RV64C reinterprets several RV32C slots: C.JAL
  becomes C.ADDIW (rd!=0), C.FLW/C.FSW become C.LD/C.SD, C.FLWSP/C.FSWSP
  become C.LDSP (rd!=0) / C.SDSP, the bit12=1 arithmetic slots are
  C.SUBW/C.ADDW, and the base shifts take 6-bit shamts with bit 12 as
  shamt[5]. C.FLD/C.FSD/C.FLDSP/C.FSDSP keep their RV32C meanings.

  Zcb fills reserved slots: quadrant 0 funct3=100 holds C.LBU, C.LHU, C.LH,
  C.SB and C.SH; quadrant 1 funct3=100 with bits [12:10]=111 holds C.MUL
  ([6:5]=10) and, at [6:5]=11, C.ZEXT.B, C.SEXT.B, C.ZEXT.H, C.SEXT.H,
  C.ZEXT.W and C.NOT selected by bits [4:2]. Zcmop C.MOP.n (n odd, 1-15)
  is C.LUI xn, 0; it writes no register and expands to the canonical NOP.
  Zihintntl C.NTL.* are C.ADD x0 hints and need no special case.

  With RVY the build is purecap and this is the RV64Y capability-mode table
  (riscv-cheri, "Zca"), applied after the RV64C table:
  the Zcd slots are C.LY, C.SY, C.LYSP and C.SYSP with 16-scaled offsets,
  C.MV is the capability move C.YMV, C.ADDI4SPN and C.ADDI16SP are YADDI, and
  the RV64Y-reserved hints (C.ADDI rd != x0 with a zero immediate, C.SLLI
  rd != x0, C.SRLI and C.SRAI with a zero shift amount) are illegal. The
  RV64C forms, including Zcd, are the integer-pointer-mode table, which the hybrid
  build (FROST_RVY_HYBRID) selects in Integer Pointer Mode.

  IF and PD use expansions computed on instruction-memory writes by
  riscv_pkg::imem_rvc_expand and the related imem_rvc_* functions. PD
  instantiates this module only in simulation as an independent reference.
*/
module rvc_decompressor (
    input  logic [15:0] i_instr_compressed,
    output logic [31:0] o_instr_expanded,
    output logic        o_is_compressed,
    output logic        o_illegal
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: Integer Pointer Mode, which takes the RV64C table.
    ,
    input  logic        i_int_mode = 1'b0
`endif
);

  logic [1:0] quadrant;
  logic [2:0] funct3;

  assign quadrant = i_instr_compressed[1:0];
  assign funct3 = i_instr_compressed[15:13];

  assign o_is_compressed = (quadrant != 2'b11);

  // Standard RISC-V opcodes for expansion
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

  // ===========================================================================
  // Pre-compute register fields (used across multiple instructions)
  // ===========================================================================
  logic [4:0] rd_full, rs1_full, rs2_full;  // Full 5-bit register specifiers
  logic [4:0] rd_prime, rs1_prime, rs2_prime;  // Compressed reg -> x8-x15

  assign rd_full   = i_instr_compressed[11:7];
  assign rs1_full  = i_instr_compressed[11:7];  // Same bits for C2 quadrant
  assign rs2_full  = i_instr_compressed[6:2];
  assign rd_prime  = {2'b01, i_instr_compressed[4:2]};  // x8-x15
  assign rs1_prime = {2'b01, i_instr_compressed[9:7]};  // x8-x15
  assign rs2_prime = {2'b01, i_instr_compressed[4:2]};  // x8-x15

  // ===========================================================================
  // Pre-compute all immediates in parallel
  // ===========================================================================

  // C.ADDI4SPN: nzuimm[5:4|9:6|2|3] from bits [12:5], scaled by 4
  logic [11:0] imm_addi4spn;
  assign imm_addi4spn = {
    2'b0,
    i_instr_compressed[10:7],
    i_instr_compressed[12:11],
    i_instr_compressed[5],
    i_instr_compressed[6],
    2'b00
  };

  // C.LW/C.SW: uimm[5:3|2|6] from bits [12:10,6,5], scaled by 4
  logic [11:0] imm_lw_sw;
  assign imm_lw_sw = {
    5'b0, i_instr_compressed[5], i_instr_compressed[12:10], i_instr_compressed[6], 2'b00
  };

  // C.FLD/C.FSD and C.LD/C.SD: uimm[5:3|7:6] from bits [12:10,6:5], scaled by 8
  logic [11:0] imm_ld_sd;
  assign imm_ld_sd = {4'b0, i_instr_compressed[6:5], i_instr_compressed[12:10], 3'b000};

  // C.ADDI/C.LI/C.ANDI: 6-bit sign-extended immediate
  logic [11:0] imm_ci;
  assign imm_ci = {{6{i_instr_compressed[12]}}, i_instr_compressed[12], i_instr_compressed[6:2]};

  // C.ADDI16SP: nzimm[9|4|6|8:7|5] from bits [12,6:2], scaled by 16
  logic [11:0] imm_addi16sp;
  assign imm_addi16sp = {
    {2{i_instr_compressed[12]}},
    i_instr_compressed[12],
    i_instr_compressed[4:3],
    i_instr_compressed[5],
    i_instr_compressed[2],
    i_instr_compressed[6],
    4'b0000
  };

  // C.LUI: 6-bit immediate for upper bits (sign-extended)
  logic [19:0] imm_lui;
  assign imm_lui = {{14{i_instr_compressed[12]}}, i_instr_compressed[12], i_instr_compressed[6:2]};

  // C.J: 12-bit jump offset (RV64C has no C.JAL; that slot is C.ADDIW)
  logic [11:0] imm_j;
  assign imm_j = {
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

  // C.BEQZ/C.BNEZ: 9-bit branch offset
  logic [8:0] imm_b;
  assign imm_b = {
    i_instr_compressed[12],
    i_instr_compressed[6:5],
    i_instr_compressed[2],
    i_instr_compressed[11:10],
    i_instr_compressed[4:3],
    1'b0
  };

  // C.LWSP: uimm[5|4:2|7:6] from bits [12,6:2], scaled by 4
  logic [11:0] imm_lwsp;
  assign imm_lwsp = {
    4'b0, i_instr_compressed[3:2], i_instr_compressed[12], i_instr_compressed[6:4], 2'b00
  };

  // C.FLDSP/C.LDSP: uimm[5] from bit 12, uimm[4:3|8:6] from bits [6:2], scaled by 8
  logic [11:0] imm_ldsp;
  assign imm_ldsp = {
    3'b0, i_instr_compressed[4:2], i_instr_compressed[12], i_instr_compressed[6:5], 3'b000
  };

  // C.SWSP: uimm[5:2|7:6] from bits [12:7], scaled by 4
  logic [7:0] imm_swsp;
  assign imm_swsp = {i_instr_compressed[8:7], i_instr_compressed[12:9], 2'b00};

  // C.FSDSP/C.SDSP: uimm[5:3|8:6] from bits [12:7], scaled by 8
  logic [11:0] imm_sdsp;
  assign imm_sdsp = {3'b0, i_instr_compressed[9:7], i_instr_compressed[12:10], 3'b000};

  // Shift amount: 6-bit, with shamt[5] carried in bit 12
  logic [5:0] shamt6;
  assign shamt6 = {i_instr_compressed[12], i_instr_compressed[6:2]};

  // Zcb C.LBU/C.SB: uimm[1|0] from bits [5,6]; C.LHU/C.LH/C.SH: uimm[1] from bit 5
  logic [11:0] imm_lb, imm_lh;
  assign imm_lb = {10'b0, i_instr_compressed[5], i_instr_compressed[6]};
  assign imm_lh = {10'b0, i_instr_compressed[5], 1'b0};

  // ===========================================================================
  // Instruction Expansion
  // ===========================================================================
  always_comb begin
    // Illegal encodings can still produce a nonzero expansion.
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
          3'b001: o_instr_expanded = {imm_ld_sd, rs1_prime, 3'b011, rd_prime, OpcLoadFp};  // C.FLD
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
            if (rd_full == 5'd2) begin  // C.ADDI16SP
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
                        3'b000:
                        o_instr_expanded = {
                          12'h0ff, rs1_prime, 3'b111, rs1_prime, OpcOpImm
                        };  // C.ZEXT.B = andi rd', rd', 0xff
                        3'b001:
                        o_instr_expanded = {
                          12'h604, rs1_prime, 3'b001, rs1_prime, OpcOpImm
                        };  // C.SEXT.B
                        3'b010:
                        o_instr_expanded = {
                          12'h080, rs1_prime, 3'b100, rs1_prime, OpcOp32
                        };  // C.ZEXT.H = zext.h (RV64 encoding)
                        3'b011:
                        o_instr_expanded = {
                          12'h605, rs1_prime, 3'b001, rs1_prime, OpcOpImm
                        };  // C.SEXT.H
                        3'b100:
                        o_instr_expanded = {
                          12'h080, rs1_prime, 3'b000, rs1_prime, OpcOp32
                        };  // C.ZEXT.W = add.uw rd', rd', x0
                        3'b101:
                        o_instr_expanded = {
                          12'hfff, rs1_prime, 3'b100, rs1_prime, OpcOpImm
                        };  // C.NOT = xori rd', rd', -1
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
          3'b000:  // C.SLLI (rd=0 is a legal HINT; bit12 = shamt[5])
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
              end else begin  // C.MV (rd=0 is a legal HINT)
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
                // C.ADD (rd=0 is a legal HINT)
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
      // Quadrant 3 (11): not compressed; zero-extend the input parcel
      // -----------------------------------------------------------------------
      default: o_instr_expanded = {16'b0, i_instr_compressed};
    endcase

`ifdef FROST_RVY
    // -------------------------------------------------------------------------
    // RV64Y capability mode: the forms that differ from RV64C
    // -------------------------------------------------------------------------
    // C.LY/C.SY offset[8|7:6|5:4] is in bits [10], [6:5], [12:11]; C.LYSP
    // offset[9:6|5|4] in bits [5:2], [12], [6]; C.SYSP offset[9:6|5:4] in
    // bits [10:7], [12:11]. LY is I-type with funct3 001 and SY S-type with
    // funct3 010 on the capability opcode.
`ifdef FROST_RVY_HYBRID
    if (riscv_pkg::ImemRvcCapMode && !i_int_mode) begin
`else
    if (riscv_pkg::ImemRvcCapMode) begin
`endif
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
          if ((rd_full != 5'd0) && (imm_ci == 12'b0)) begin
            if (riscv_pkg::RvyCAddiZeroIllegal) o_illegal = 1'b1;
            else o_instr_expanded[11:7] = 5'd0;  // ADDI x0, rd, 0
          end
        end
        5'b01_011: begin  // C.ADDI16SP = YADDI sp, sp, nzimm (zero stays illegal)
          if (rd_full == 5'd2) begin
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
  end

endmodule : rvc_decompressor

`ifdef FROST_RVY_HYBRID
// Reconstruct the integer-mode expansion of an already expanded compressed
// instruction. The stored expansion supplies all operands, even for the Zcd
// encodings reused for capabilities. No raw parcel bits feed this decoder.
// Bit 32 is the illegal flag in both tables.
module rvc_integer_expansion (
    input  logic [32:0] i_cap,
    output logic [32:0] o_integer
);
  logic [11:0] offset, fp_offset;
  logic store, stack;
  always_comb begin
    store = i_cap[14:12] == 3'b010;
    // The register-relative forms use x8..x15, the stack forms x2.
    stack = i_cap[19:15] == 5'd2;
    offset = store ? {i_cap[31:25], i_cap[11:7]} : i_cap[31:20];
    // The high capability offset bit moves to bit 3 for doublewords.
    fp_offset = stack ? {3'b0, offset[8:4], offset[9], 3'b0} :
                        {4'b0, offset[7:4], offset[8], 3'b0};
    o_integer = i_cap;
    if (i_cap[6:0] == riscv_pkg::OPC_RVY_A) begin
      unique case (i_cap[14:12])
        3'b000: begin  // C.YMV -> C.MV
          o_integer[31:0] = {7'b0, i_cap[19:15], 5'b0, 3'b000, i_cap[11:7], riscv_pkg::OPC_OP};
        end
        3'b001: begin  // C.LY[SP] -> C.FLD[SP]. f0 is a valid destination.
          o_integer = {1'b0, fp_offset, i_cap[19:15], 3'b011, i_cap[11:7],
                       riscv_pkg::OPC_LOAD_FP};
        end
        3'b010: begin  // C.SY[SP] -> C.FSD[SP]
          o_integer[31:0] = {fp_offset[11:5], i_cap[24:15], 3'b011,
                             fp_offset[4:0], riscv_pkg::OPC_STORE_FP};
        end
        3'b100: begin  // C.ADDI4SPN and C.ADDI16SP keep the zero-immediate restriction.
          o_integer[14:12] = 3'b000;
          o_integer[6:0] = riscv_pkg::OPC_OP_IMM;
        end
        default: ;
      endcase
    end else if (i_cap[6:0] == riscv_pkg::OPC_OP_IMM) begin
      // C.ADDI with immediate zero and the zero shifts are RV64C hints.
      // Recover C.ADDI's rd from rs1 even when its capability-mode
      // expansion writes x0. C.LI also uses ADDI but has rs1 = x0.
      o_integer[32] = 1'b0;
      if (i_cap[14:12] == 3'b000 && i_cap[19:15] != 0) o_integer[11:7] = i_cap[19:15];
    end
  end
endmodule : rvc_integer_expansion
`endif
