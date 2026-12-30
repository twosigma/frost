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
  The front end may offer an instruction as the second of a pair only if
  dispatch can admit it. Behind a conditional branch dispatch refuses control
  flow, CSR accesses, fences, atomics, xRET and WFI (branch_pair_block) for as
  long as the pair waits, so one offered pair of that kind would hang the core.

  For every 32-bit word, taken as a native instruction or as a 16-bit one, the
  stored fetch predecode is compared with the ID decoders' own flags: a word
  that sets any flag dispatch refuses is never offered. The 16-bit forms go
  through the decompressor, and in the Zyhybrid build in either pointer mode
  and with the Y enable on or off.
*/
module rvy_slot2_class #(
    parameter bit VECTOR = 1'b0
) (
    input logic [31:0] insn,
    input logic [15:0] other,
    input logic cbo_inval_flush,
    input logic int_mode,
    input logic y_enabled
);
  logic [31:0] expanded, instr;
  logic compressed, rvc_illegal;
  rvc_decompressor u_decompressor (
      .i_instr_compressed(insn[15:0]),
`ifdef FROST_RVY_HYBRID
      .i_int_mode(int_mode),
`endif
      .o_instr_expanded(expanded),
      .o_is_compressed(compressed),
      .o_illegal(rvc_illegal)
  );
  assign instr = compressed ? expanded : insn;

  riscv_pkg::instr_op_e op;
  logic decoder_illegal;
  instr_decoder #(
      .VECTOR(VECTOR)
  ) u_decoder (
      .i_instr(instr),
      .i_cbo_inval_flush(cbo_inval_flush),
`ifdef FROST_RVY_HYBRID
      .i_rvy_int_mode(int_mode),
      .i_rvy_y_enabled(y_enabled),
`endif
      .o_instr_op(op),
      .o_illegal(decoder_illegal)
  );
  logic branch_or_jump, fence, fence_i;
  instr_operand_classifier #(
      .VECTOR(VECTOR)
  ) u_classifier (
      .i_instr(instr),
      .i_inject_nop(1'b0),
      .i_illegal(1'b0),
      .i_fetch_fault(1'b0),
      .o_has_int_dest(),
      .o_has_fp_dest(),
      .o_uses_int_rs1(),
      .o_uses_int_rs2(),
      .o_uses_fp_rs1(),
      .o_uses_fp_rs2(),
      .o_uses_fp_rs3(),
      .o_rs_type(),
      .o_is_int_store(),
      .o_is_branch_or_jump(branch_or_jump),
      .o_is_fence(fence),
      .o_is_fence_i(fence_i),
      .o_is_sfence_vma(),
      .o_is_csr_imm(),
      .o_has_fp_flags(),
      .o_needs_lq(),
      .o_needs_sq()
  );
  logic csr, amo, mret, sret, dret, wfi;
  instruction_type_decoder u_type (
      .i_instruction(instr),
      .i_immediate_i_type({{52{instr[31]}}, instr[31:20]}),
      .o_is_load_instruction(),
      .o_is_load_unsigned(),
      .o_is_csr_instruction(csr),
      .o_csr_address(),
      .o_csr_imm(),
      .o_is_amo_instruction(amo),
      .o_is_lr(),
      .o_is_sc(),
      .o_is_mret(mret),
      .o_is_sret(sret),
      .o_is_dret(dret),
      .o_is_wfi(wfi),
      .o_is_jal(),
      .o_is_jalr(),
      .o_is_ras_return(),
      .o_is_ras_call()
  );
  // Check a superset of the flags seen by branch_pair_block. Keep the
  // type decoder's raw AMO class even for a reserved or disabled capability
  // atomic that ID masks. An illegal parcel loses the classifier's flags
  // (reserved C.JR x0, 0x8002, is no jump to dispatch).
  wire illegal = decoder_illegal || (compressed && rvc_illegal);
  wire serial = csr || amo || mret || sret || dret || wfi || (!illegal && (fence || fence_i));
  wire control = !illegal && branch_or_jump;

  // The word's first parcel at each halfword of a fetched word, beside any
  // other parcel.
  wire [riscv_pkg::ImemSidebandWidth-1:0] sb_lo = riscv_pkg::imem_make_sideband(
      {other, insn[15:0]}
  );
  wire [riscv_pkg::ImemSidebandWidth-1:0] sb_hi = riscv_pkg::imem_make_sideband(
      {insn[15:0], other}
  );
  always_comb begin
    // Behind a conditional branch.
    p_branch_partner_lo :
    assert (!(serial || control) || !sb_lo[riscv_pkg::ImemSbSlot2StartNonctrlLo]);
    p_branch_partner_hi :
    assert (!(serial || control) || !sb_hi[riscv_pkg::ImemSbSlot2StartNonctrlHi]);
    // Behind any other instruction.
    p_partner_lo : assert (!serial || !sb_lo[riscv_pkg::ImemSbSlot2StartValidLo]);
    p_partner_hi : assert (!serial || !sb_hi[riscv_pkg::ImemSbSlot2StartValidHi]);
    // As the first of a pair.
    p_first_lo : assert (!serial || !sb_lo[riscv_pkg::ImemSbAllowsSlot2AfterLo]);
    p_first_hi : assert (!serial || !sb_hi[riscv_pkg::ImemSbAllowsSlot2AfterHi]);
  end
endmodule
