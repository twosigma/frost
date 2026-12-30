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

// The fill-time RV64C expansion (with Zcb and Zcmop) must equal the
// independent reference decoder for every 16-bit parcel, including reserved
// and native encodings. With FROST_RVY=1 both are the RV64Y capability-mode
// expansion, and the capability opcode is told from c.ebreak's by bit 3.
// With FROST_RVY_HYBRID=1 the reference decoder also runs in Integer Pointer
// Mode, with the RV64C table, from which IF takes a parcel's fields in that
// mode (if_stage's gen_rvc_int_table): there the fill-time functions, which
// have the capability-mode table, are not compared, and c.ebreak is told
// the same way.
module rvc_predecode_equiv;
  (* anyconst *) logic [15:0] parcel;
  logic [31:0] expanded;
  logic illegal;
  logic cap_table;
`ifdef FROST_RVY_HYBRID
  (* anyconst *) logic int_mode;
  assign cap_table = !int_mode;
  rvc_decompressor dut (
      .i_instr_compressed(parcel),
      .o_instr_expanded(expanded),
      .o_illegal(illegal),
      .i_int_mode(int_mode)
  );
`else
  assign cap_table = 1'b1;
  rvc_decompressor dut (
      .i_instr_compressed(parcel),
      .o_instr_expanded(expanded),
      .o_illegal(illegal)
  );
`endif
  // The stored source fields equal the expansion's: bits [24:20], rs1 and
  // rs2[1], for every compressed parcel including reserved ones.
  logic rd_is_x2;
  logic [5:0] source_fields;
  assign rd_is_x2 = parcel[11:7] == 5'd2;
  assign source_fields = riscv_pkg::imem_rvc_source_fields(parcel, rd_is_x2);
  logic [riscv_pkg::ImemSidebandWidth-1:0] paired_sideband;
  assign paired_sideband = riscv_pkg::imem_make_sideband({parcel, parcel});
`ifdef FROST_RVY_HYBRID
  // Apply the IF conversion to the actual stored fields. They include
  // the split source register, separate from the rest of the expansion.
  wire [22:0] extra = paired_sideband[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  wire [ 2:0] rest = paired_sideband[riscv_pkg::ImemSbRvcRs1RestLoLsb+:3];
  wire [32:0] integer_expansion;
  rvc_integer_expansion convert (
      .i_cap({
        extra[22:15],
        paired_sideband[riscv_pkg::ImemSbRvcBits24To20LoLsb+:5],
        rest[2:1],
        paired_sideband[riscv_pkg::ImemSbRvcSourceHotLoLsb+:2],
        rest[0],
        extra[14:0]
      }),
      .o_integer(integer_expansion)
  );
  always_comb begin
    if (int_mode && parcel[1:0] != 2'b11)
      p_integer_expansion : assert (integer_expansion == {illegal, expanded});
  end
`endif
  // Either half of a fetch word can supply slot 2. An RV64C direct jump
  // expands to JAL x0 and cannot carry the illegal bit that suppresses
  // checkpoint allocation. Check the provider independently of the CPU.
  (* anyconst *) logic [31:0] word;
  wire [riscv_pkg::ImemSidebandWidth-1:0] sideband = riscv_pkg::imem_make_sideband(word);
  wire [22:0] extra_lo = sideband[riscv_pkg::ImemSbRvcExtraLoLsb+:23];
  wire [22:0] extra_hi = sideband[riscv_pkg::ImemSbRvcExtraHiLsb+:23];
  // Check both positions independently against the parcel decode used for
  // branch validation. The two disjoint start classes must also reconstruct
  // ordinary slot-2 eligibility, including reserved branch conditions.
  for (genvar h = 0; h < 2; h++) begin : gen_pair_class
    wire [15:0] hw = word[16*h+:16];
    wire compressed = hw[1:0] != 2'b11;
    wire control = compressed ? (riscv_pkg::imem_indirect_parcel(
        hw
    ) || (hw[1:0] == 2'b01 && hw[15] && (hw[14] || hw[13]))) :
        (hw[6:4] == 3'b110 && hw[3:2] != 2'b10);
    wire branch = compressed ? (hw[1:0] == 2'b01 && (hw[15:13] == 3'b110 || hw[15:13] == 3'b111)) :
        (hw[6:0] == riscv_pkg::OPC_BRANCH && hw[14:12] != 3'd2 && hw[14:12] != 3'd3);
    wire start = sideband[riscv_pkg::ImemSbSlot2StartValidLo+h];
    wire nonctrl = sideband[riscv_pkg::ImemSbSlot2StartNonctrlLo+h];
    always_comb begin
      assert (sideband[riscv_pkg::ImemSbIsControlLo+h] == control);
      assert (sideband[riscv_pkg::ImemSbCondBranchLo+h] == branch);
      assert (nonctrl == (start && !control));
      assert (start == (control || nonctrl));
      assert (sideband[riscv_pkg::ImemSbAllowsSlot2AfterLo+h] ==
              (!control && (compressed || !riscv_pkg::imem_native_serialize(
          hw
      ))));
    end
  end
  always_comb begin
    if (sideband[riscv_pkg::ImemSbIsCompressedLo] && extra_lo[6:0] == riscv_pkg::OPC_JAL)
      assert (!extra_lo[22] && extra_lo[11:7] == 0);
    if (sideband[riscv_pkg::ImemSbIsCompressedHi] && extra_hi[6:0] == riscv_pkg::OPC_JAL)
      assert (!extra_hi[22] && extra_hi[11:7] == 0);
    if (cap_table) assert (riscv_pkg::imem_rvc_expand(parcel) == {illegal, expanded});
    if (parcel[1:0] != 2'b11) begin
      if (cap_table) begin
        assert (riscv_pkg::imem_rvc_bits24_20(parcel, rd_is_x2) == expanded[24:20]);
        assert (source_fields == {expanded[21], expanded[19:15]});
      end
      assert ((expanded[6] && expanded[4] && !(riscv_pkg::RVY && expanded[3])) ==
              (parcel == 16'h9002));
    end
    if (parcel[6:0] == 7'h73) begin
      assert (paired_sideband[riscv_pkg::ImemSbNativeSerializeLo] == (parcel[14:12] != 3'b100));
      assert (paired_sideband[riscv_pkg::ImemSbNativeSerializeHi] == (parcel[14:12] != 3'b100));
      assert (paired_sideband[riscv_pkg::ImemSbAllowsSlot2AfterLo] == (parcel[14:12] == 3'b100));
      assert (paired_sideband[riscv_pkg::ImemSbSlot2StartValidHi] == (parcel[14:12] == 3'b100));
    end
  end
endmodule
