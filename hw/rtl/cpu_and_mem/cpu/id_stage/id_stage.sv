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
 * Third in-order front-end stage. Decodes up to two instructions and registers
 * their dispatch packets, with flush and stall handling. Parallel helpers
 * decode operations, immediates, instruction classes, and branch targets.
 */
module id_stage #(
    parameter int unsigned XLEN = riscv_pkg::XLEN,
    // With the vector unit, the vector FP words (OPFVV, OPFVF) decode and
    // count as FP instructions. Without it they stay decoder-illegal and
    // outside the FP class; VS is then always Off, so every OP-V word is
    // illegal anyway.
    parameter bit VECTOR = 1'b0,
    parameter int unsigned VLEN = 256
) (
    input logic i_clk,
    input riscv_pkg::pipeline_ctrl_t i_pipeline_ctrl,
    input riscv_pkg::from_pd_to_id_t i_from_pd_to_id,
    // Direction override from PD registers, shared with IF: the new
    // direction and, when taken, the target. It applies to slot 1, or to
    // slot 2 when i_pd_redirect_slot2 is set (a slot-2 tagged branch
    // override, backing BTB or indirect target prediction, or cold return).
    // Apply it here to keep target arithmetic out of PD's packet register.
    input logic i_pd_redirect,
    input logic i_pd_redirect_taken,
    input logic [XLEN-1:0] i_pd_redirect_target,
    input logic i_pd_redirect_slot2,
    // mstatus.FS == Off makes F/D instructions illegal. cpu_ooo registers
    // this one cycle after the CSR. FS enters or leaves Off only through a
    // write-intending mstatus/sstatus access; its FENCE-class flush discards
    // the decode using the old value and refetches earlier instructions.
    input logic i_mstatus_fs_off,
    // mstatus.VS == Off (always set without the vector unit): vector
    // instructions decode as illegal, as F/D instructions do with FS Off.
    input logic i_mstatus_vs_off = 1'b1,
    // cbo.zero is illegal in the current privilege mode: S without
    // menvcfg.CBZE, or U without both CBZE bits. cpu_ooo registers it like
    // FS-Off. Legal envcfg writes affect only lower privilege; traps, xRETs
    // and debug transitions flush the decode that used the old permission.
    input logic i_cbo_zero_illegal,
    // Zicbom gates, registered by cpu_ooo the same way: cbo.clean/cbo.flush
    // illegal (CBCFE) and cbo.inval illegal (CBIE = 00 or RVY ASR denied).
    // The CSR file requests CBO_FLUSH for every permitted cbo.inval.
    input logic i_cbo_cf_illegal,
    input logic i_cbo_inval_illegal,
    input logic i_cbo_inval_flush,
    // Zawrs: wrs.nto is illegal below M while mstatus.TW is set.
    input logic i_wrs_nto_illegal,
    // Svinval: sfence.w.inval and sfence.inval.ir are illegal in U-mode.
    input logic i_priv_is_u = 1'b0,
`ifdef FROST_RVY_HYBRID
    // Zyhybrid: the pointer mode (1 for Integer Pointer Mode) and the
    // effective Y enable, registered by cpu_ooo. Both change only at a trap,
    // an xRET, Debug Mode entry or exit or a mode-changing commit, each of
    // which flushes the decode that used the old value.
    input logic i_rvy_int_mode = 1'b0,
    input logic i_rvy_y_enabled = 1'b1,
`endif
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex,
    // Next-edge value of o_from_id_to_ex (its register D), for a consumer
    // that keeps a registered copy of fields it selects against this output.
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next,
    // Next-edge values for advance and hold, both including reset.
    // o_from_id_to_ex_next selects between them using stall.
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_go,
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_hold,
    // Slot 2 carries its own staged BTB metadata, which only a slot-2 PD
    // override replaces. Slot-2 mispredictions recover in the back end.
    input riscv_pkg::from_pd_to_id_t i_from_pd_to_id_2,
    // RVY: pd_stage's registered PCC fetch-check verdict per slot (cause 32
    // decides the instruction's fetch fault). Zero without RVY.
    input logic i_rvy_fetch_cheri = 1'b0,
    input logic i_rvy_fetch_cheri_2 = 1'b0,
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_2,
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_2,
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_go_2,
    output riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_hold_2
);

  // PD's redirect and veto metadata align with this cycle's packet. A
  // not-taken override keeps the BTB target, which only a taken prediction
  // uses.
  logic [XLEN-1:0] effective_btb_predicted_target;
  logic            effective_btb_predicted_taken;
  logic [XLEN-1:0] effective_btb_predicted_target_2;
  logic            effective_btb_predicted_taken_2;
  logic            pd_redirect_slot1;
  logic            pd_redirect_slot2;
  assign pd_redirect_slot1 = i_pd_redirect && !i_pd_redirect_slot2;
  assign pd_redirect_slot2 = i_pd_redirect && i_pd_redirect_slot2;
  assign effective_btb_predicted_target = (pd_redirect_slot1 && i_pd_redirect_taken) ?
                                          i_pd_redirect_target :
                                          i_from_pd_to_id.btb_predicted_target;
  assign effective_btb_predicted_taken = pd_redirect_slot1 ? i_pd_redirect_taken :
                                                             i_from_pd_to_id.btb_predicted_taken;
  assign effective_btb_predicted_target_2 = (pd_redirect_slot2 && i_pd_redirect_taken) ?
                                            i_pd_redirect_target :
                                            i_from_pd_to_id_2.btb_predicted_target;
  assign effective_btb_predicted_taken_2 = pd_redirect_slot2 ? i_pd_redirect_taken :
                                           i_from_pd_to_id_2.btb_predicted_taken;

  // Slot-1 instruction and decoder outputs
  riscv_pkg::instr_t instruction;
  riscv_pkg::instr_op_e instruction_operation;

  // Immediate values for different instruction formats
  logic [XLEN-1:0] immediate_i_type;
  logic [XLEN-1:0] immediate_s_type;
  logic [XLEN-1:0] immediate_b_type;
  logic [XLEN-1:0] immediate_u_type;
  logic [XLEN-1:0] immediate_j_type;

  // Instruction type detection signals
  logic is_load_instruction;
  logic is_load_unsigned_direct;
  logic is_csr_instruction;
  logic [11:0] csr_address;
  logic [4:0] csr_imm;
  logic is_amo_instruction;
  logic is_lr;
  logic is_sc;
  logic is_mret;
  logic is_sret;
  logic is_dret;
  logic is_wfi;
  logic is_jal_direct;
  logic is_jalr_direct;
  logic is_ras_return_precomputed;
  logic is_ras_call_precomputed;

  // Pre-computed branch/jump targets and prediction verification
  logic [XLEN-1:0] branch_target_precomputed;
  logic [XLEN-1:0] jal_target_precomputed;
  logic [XLEN-1:0] link_address_precomputed;
  logic btb_correct_non_jalr_precomputed;
  logic [XLEN-1:0] pc_relative_precomputed;

  // A fetch fault is a real packet, but its bytes cannot select instruction
  // classes such as AMO and shield the ROB head from interrupts. Decode it
  // like a NOP while keeping the fault and its PC for dispatch.
  logic decode_nop;
  assign decode_nop = i_from_pd_to_id.inject_nop || i_from_pd_to_id.fetch_fault ||
      (riscv_pkg::RVY && i_rvy_fetch_cheri);
  assign instruction = decode_nop ? riscv_pkg::NOP : i_from_pd_to_id.instruction;
  // Sstvala: the raw instruction bits, xtval for an illegal-instruction
  // exception: a compressed instruction's 16-bit parcel zero-extended, or the
  // 32-bit instruction (PD's native instruction is its raw word).
  logic [31:0] insn_bits;
  assign insn_bits = i_from_pd_to_id.is_compressed ? {16'b0, i_from_pd_to_id.raw_parcel} :
                                                     i_from_pd_to_id.instruction;
  assign link_address_precomputed =
      i_from_pd_to_id.program_counter +
      (i_from_pd_to_id.is_compressed ? riscv_pkg::PcIncrementCompressed :
                                       riscv_pkg::PcIncrement32bit);

  // ===========================================================================
  // Submodule Instantiations
  // ===========================================================================

  logic decoder_illegal;

  // Decode the raw instruction and select the legal ADDI result for a NOP.
  riscv_pkg::instr_op_e decoded_operation;
  logic decoded_illegal;
  instr_decoder #(
      .VECTOR(VECTOR),
      .VLEN(VLEN)
  ) instr_decoder_inst (
      .i_instr(i_from_pd_to_id.instruction),
      .i_cbo_inval_flush(i_cbo_inval_flush),
`ifdef FROST_RVY_HYBRID
      .i_rvy_int_mode(i_rvy_int_mode),
      .i_rvy_y_enabled(i_rvy_y_enabled),
`endif
      .o_instr_op(decoded_operation),
      .o_illegal(decoded_illegal)
  );
  assign instruction_operation = decode_nop ? riscv_pkg::ADDI : decoded_operation;
  assign decoder_illegal = !decode_nop && decoded_illegal;

  // A valid fetch fault overrides decode, including illegal instruction bytes:
  // invalid packet status is ignored; fetched bytes cannot determine a fault operation.
  logic is_fetch_fault;
  // Fetch-fault qualifiers (meaningful only with is_fetch_fault): page fault
  // vs access fault, and a fault on the second halfword only (xtval = PC + 2).
  logic is_fetch_fault_page;
  logic is_fetch_fault_hi;
  // RVY: a fetch the PCC check alone faults becomes an access fault on the
  // second halfword. cpu_ooo turns the cause into 32 at commit
  // (riscv_pkg::ypcc_commit_cheri), whose trap value is zero.
  if (riscv_pkg::RVY) begin : gen_rvy_fetch_fault
    assign is_fetch_fault = !i_from_pd_to_id.inject_nop && decode_nop;
    assign is_fetch_fault_page = i_from_pd_to_id.fetch_fault && i_from_pd_to_id.fetch_fault_page;
    assign is_fetch_fault_hi = i_from_pd_to_id.fetch_fault ? i_from_pd_to_id.fetch_fault_hi :
                                                             i_rvy_fetch_cheri;
  end else begin : gen_fetch_fault
    assign is_fetch_fault      = !i_from_pd_to_id.inject_nop && i_from_pd_to_id.fetch_fault;
    assign is_fetch_fault_page = i_from_pd_to_id.fetch_fault_page;
    assign is_fetch_fault_hi   = i_from_pd_to_id.fetch_fault_hi;
  end

  immediate_decoder #(
      .XLEN(XLEN)
  ) immediate_decoder_inst (
      .i_instruction(instruction),
      .o_immediate_i_type(immediate_i_type),
      .o_immediate_s_type(immediate_s_type),
      .o_immediate_b_type(immediate_b_type),
      .o_immediate_u_type(immediate_u_type),
      .o_immediate_j_type(immediate_j_type)
  );

  // The parallel type decoder recognizes the whole capability atomic
  // space. A reserved encoding or a disabled Y extension must not mark
  // the ROB head as an atomic or a store-conditional.
  logic raw_amo, raw_lr, raw_sc;
  assign {is_amo_instruction, is_lr, is_sc} =
      (riscv_pkg::RVY && instruction.opcode == riscv_pkg::OPC_RVY_A && decoder_illegal) ?
      '0 : {raw_amo, raw_lr, raw_sc};

  instruction_type_decoder #(
      .XLEN(XLEN)
  ) instruction_type_decoder_inst (
      .i_instruction(instruction),
      .i_immediate_i_type(immediate_i_type),
      .o_is_load_instruction(is_load_instruction),
      .o_is_load_unsigned(is_load_unsigned_direct),
      .o_is_csr_instruction(is_csr_instruction),
      .o_csr_address(csr_address),
      .o_csr_imm(csr_imm),
      .o_is_amo_instruction(raw_amo),
      .o_is_lr(raw_lr),
      .o_is_sc(raw_sc),
      .o_is_mret(is_mret),
      .o_is_sret(is_sret),
      .o_is_dret(is_dret),
      .o_is_wfi(is_wfi),
      .o_is_jal(is_jal_direct),
      .o_is_jalr(is_jalr_direct),
      .o_is_ras_return(is_ras_return_precomputed),
      .o_is_ras_call(is_ras_call_precomputed)
  );

  branch_target_precompute #(
      .XLEN(XLEN)
  ) branch_target_precompute_inst (
      .i_program_counter(i_from_pd_to_id.program_counter),
      .i_immediate_b_type(immediate_b_type),
      .i_immediate_j_type(immediate_j_type),
      .i_btb_predicted_target(effective_btb_predicted_target),
      .i_immediate_u_type(immediate_u_type),
      .i_is_jal(is_jal_direct),
      .i_is_fetch_fault(is_fetch_fault),
      .i_is_fetch_fault_hi(is_fetch_fault_hi),
      .o_branch_target_precomputed(branch_target_precomputed),
      .o_jal_target_precomputed(jal_target_precomputed),
      .o_pc_relative_precomputed(pc_relative_precomputed),
      .o_btb_correct_non_jalr(btb_correct_non_jalr_precomputed)
  );

  // F/D instruction classes, decoded directly from the fields.
  logic is_fp_load_direct;  // FLH/FLW/FLD
  logic is_fp_store_direct;  // FSH/FSW/FSD
  logic is_fp_compute_direct;  // All F arithmetic/compare/convert ops
  logic is_fp_fma_direct;  // FMA instructions (separate opcode)
  logic is_fp_instruction_direct;

  assign is_fp_load_direct = (instruction.opcode == riscv_pkg::OPC_LOAD_FP) &&
                             ((instruction.funct3 == 3'b001) ||
                              (instruction.funct3 == 3'b010) ||
                              (instruction.funct3 == 3'b011));
  assign is_fp_store_direct = (instruction.opcode == riscv_pkg::OPC_STORE_FP) &&
                              ((instruction.funct3 == 3'b001) ||
                               (instruction.funct3 == 3'b010) ||
                               (instruction.funct3 == 3'b011));
  assign is_fp_compute_direct = instruction.opcode == riscv_pkg::OPC_OP_FP;
  assign is_fp_fma_direct = (instruction.opcode == riscv_pkg::OPC_FMADD) |
                            (instruction.opcode == riscv_pkg::OPC_FMSUB) |
                            (instruction.opcode == riscv_pkg::OPC_FNMSUB) |
                            (instruction.opcode == riscv_pkg::OPC_FNMADD);
  // With the vector unit, vector FP instructions (OPFVV, OPFVF) are FP
  // instructions too: FS=Off makes them illegal, and they use frm.
  assign is_fp_instruction_direct = is_fp_load_direct | is_fp_store_direct |
                                   is_fp_compute_direct | is_fp_fma_direct |
      (VECTOR && (instruction.opcode == riscv_pkg::OPC_OP_V) &&
       ((instruction.funct3 == 3'b001) || (instruction.funct3 == 3'b101)));

  // FS=Off makes F/D instructions illegal alongside decoder and PD errors.
  // The illegal INT_RS operation cannot issue an FP memory access, so a
  // memory fault cannot replace its illegal-instruction cause.
  // The CBZE gate applies the same way: an illegal cbo.zero routes to INT_RS
  // with no store-queue entry, so no store fault can replace its cause.
  // The Zicbom gates follow it, selected by funct12 bits 22:20 (100 zero, 000
  // inval, 001 clean, 010 flush; the decoder rejects the other encodings).
  function automatic logic cbo_illegal_for(input logic [2:0] funct12_low);
    cbo_illegal_for = funct12_low[2] ? i_cbo_zero_illegal :
        (|funct12_low[1:0]) ? i_cbo_cf_illegal : i_cbo_inval_illegal;
  endfunction
  // The legality terms beside the decoder's (FS off, VS off, CBO, WRS.NTO,
  // U-mode Svinval fence), on an instruction as fetched. Bubbles mask
  // these terms and fetch faults independently kill every operand class.
  /* verilator lint_off UNUSEDSIGNAL */  // the compares read four fields of r
  function automatic logic csr_gated_illegal(input riscv_pkg::instr_t r);
    logic fp, vec, cbo, wrs, svinval_fence;
    fp = (((r.opcode == riscv_pkg::OPC_LOAD_FP) || (r.opcode == riscv_pkg::OPC_STORE_FP)) &&
          ((r.funct3 == 3'b001) || (r.funct3 == 3'b010) || (r.funct3 == 3'b011))) ||
        (r.opcode == riscv_pkg::OPC_OP_FP) || (r.opcode == riscv_pkg::OPC_FMADD) ||
        (r.opcode == riscv_pkg::OPC_FMSUB) || (r.opcode == riscv_pkg::OPC_FNMSUB) ||
        (r.opcode == riscv_pkg::OPC_FNMADD) ||
        (VECTOR && (r.opcode == riscv_pkg::OPC_OP_V) &&
         ((r.funct3 == 3'b001) || (r.funct3 == 3'b101)));
    vec = (r.opcode == riscv_pkg::OPC_OP_V) ||
        (VECTOR && r.opcode == riscv_pkg::OPC_OP_VE) || riscv_pkg::is_vector_mem(r.opcode,
                                                                                 r.funct3);
    cbo = (r.opcode == riscv_pkg::OPC_MISC_MEM) && (r.funct3 == 3'b010);
    wrs = (r.opcode == riscv_pkg::OPC_CSR) && (r.funct3 == 3'b000) &&
        ({r.funct7, r.source_reg_2} == 12'h00D);
    svinval_fence = (r.opcode == riscv_pkg::OPC_CSR) && (r.funct3 == 3'b000) &&
        (r.funct7 == 7'b0001100);
    csr_gated_illegal = (i_mstatus_fs_off & fp) | (i_mstatus_vs_off & vec) |
        (cbo_illegal_for(r.source_reg_2[2:0]) & cbo) | (i_wrs_nto_illegal & wrs) |
        (i_priv_is_u & svinval_fence);
  endfunction
  /* verilator lint_on UNUSEDSIGNAL */
  logic is_cbo_direct;
  assign is_cbo_direct = (instruction.opcode == riscv_pkg::OPC_MISC_MEM) &&
                         (instruction.funct3 == 3'b010);
  logic cbo_gate_illegal;
  assign cbo_gate_illegal = cbo_illegal_for(instruction.source_reg_2[2:0]);
  logic is_wrs_nto_direct;
  assign is_wrs_nto_direct = (instruction.opcode == riscv_pkg::OPC_CSR) &&
                             (instruction.funct3 == 3'b000) &&
                             ({instruction.funct7, instruction.source_reg_2} == 12'h00D);
  logic is_svinval_fence_direct;
  assign is_svinval_fence_direct = (instruction.opcode == riscv_pkg::OPC_CSR) &&
                                   (instruction.funct3 == 3'b000) &&
                                   (instruction.funct7 == 7'b0001100);
  logic is_illegal_instruction;
  // VS=Off makes vector instructions illegal: OP-V, OP-VE and the vector loads and
  // stores (LOAD-FP and STORE-FP with a vector width).
  logic is_vector_direct;
  assign is_vector_direct = (instruction.opcode == riscv_pkg::OPC_OP_V) ||
        (VECTOR && instruction.opcode == riscv_pkg::OPC_OP_VE) || riscv_pkg::is_vector_mem(
      instruction.opcode, instruction.funct3
  );
  assign is_illegal_instruction = decoder_illegal |
                                  (!decode_nop && i_from_pd_to_id.illegal_instruction) |
                                  (i_mstatus_fs_off & is_fp_instruction_direct) |
                                  (i_mstatus_vs_off & is_vector_direct) |
                                  (cbo_gate_illegal & is_cbo_direct) |
                                  (i_wrs_nto_illegal & is_wrs_nto_direct) |
                                  (i_priv_is_u & is_svinval_fence_direct);

  // Rounding mode: for FP operations funct3 (bits [14:12]) encodes rm.
  logic [2:0] fp_rm_direct;
  assign fp_rm_direct = instruction.funct3;

  // ===========================================================================
  // Operand Classification
  // ===========================================================================
  // Dispatch uses the registered class. Both slots classify in parallel with
  // operation decode, then apply legality, fetch-fault, and NOP overrides.
  logic has_int_dest_pre;
  logic has_fp_dest_pre;
  logic uses_int_rs1_pre;
  logic uses_int_rs2_pre;
  logic uses_fp_rs1_pre;
  logic uses_fp_rs2_pre;
  logic uses_fp_rs3_pre;
  logic [2:0] rs_type_pre;
  logic is_int_store_pre;
  logic needs_lq_pre;
  logic needs_sq_pre;
  logic is_branch_or_jump_pre;
  logic is_fence_pre;
  logic is_fence_i_pre;
  logic is_sfence_vma_pre;
  logic is_csr_imm_pre;
  logic has_fp_flags_pre;

  // ID applies one kill for the class fields: the illegal and
  // fetch-fault terms meet the classification last, as an AND-NOT. The classifier's neutral
  // class is all zeros (RS_INT is 0), so the class equals the unkilled class
  // with every bit cleared by the kill. The non-decoder terms form beside
  // the decoder from the fetched instruction (csr_gated_illegal), so the
  // decoder's illegal flag passes one OR before the kill.
  (* keep = "true" *) logic id_kill_early, id_kill;
  assign id_kill_early = (!i_from_pd_to_id.inject_nop && i_from_pd_to_id.illegal_instruction) |
      is_fetch_fault |
      (!i_from_pd_to_id.inject_nop && csr_gated_illegal(
      i_from_pd_to_id.instruction
  ));
  assign id_kill = id_kill_early | decoder_illegal;
  logic has_int_dest_nokill;
  logic has_fp_dest_nokill;
  logic uses_int_rs1_nokill;
  logic uses_int_rs2_nokill;
  logic uses_fp_rs1_nokill;
  logic uses_fp_rs2_nokill;
  logic uses_fp_rs3_nokill;
  logic [2:0] rs_type_nokill;
  logic is_int_store_nokill;
  logic is_branch_or_jump_nokill;
  logic is_fence_nokill;
  logic is_fence_i_nokill;
  logic is_sfence_vma_nokill;
  logic is_csr_imm_nokill;
  logic has_fp_flags_nokill;
  logic needs_lq_nokill;
  logic needs_sq_nokill;
  instr_operand_classifier #(
      .VECTOR(VECTOR),
      .VLEN(VLEN)
  ) operand_classifier (
      .i_instr(i_from_pd_to_id.instruction),
      .i_inject_nop(i_from_pd_to_id.inject_nop),
      .i_illegal(1'b0),
      .i_fetch_fault(1'b0),
      .o_has_int_dest(has_int_dest_nokill),
      .o_has_fp_dest(has_fp_dest_nokill),
      .o_uses_int_rs1(uses_int_rs1_nokill),
      .o_uses_int_rs2(uses_int_rs2_nokill),
      .o_uses_fp_rs1(uses_fp_rs1_nokill),
      .o_uses_fp_rs2(uses_fp_rs2_nokill),
      .o_uses_fp_rs3(uses_fp_rs3_nokill),
      .o_rs_type(rs_type_nokill),
      .o_is_int_store(is_int_store_nokill),
      .o_is_branch_or_jump(is_branch_or_jump_nokill),
      .o_is_fence(is_fence_nokill),
      .o_is_fence_i(is_fence_i_nokill),
      .o_is_sfence_vma(is_sfence_vma_nokill),
      .o_is_csr_imm(is_csr_imm_nokill),
      .o_has_fp_flags(has_fp_flags_nokill),
      .o_needs_lq(needs_lq_nokill),
      .o_needs_sq(needs_sq_nokill)
  );
  // 19 class bits (rs_type is 3).
  assign {
    has_int_dest_pre, has_fp_dest_pre, uses_int_rs1_pre, uses_int_rs2_pre, uses_fp_rs1_pre,
    uses_fp_rs2_pre, uses_fp_rs3_pre, rs_type_pre, is_int_store_pre, is_branch_or_jump_pre,
    is_fence_pre, is_fence_i_pre, is_sfence_vma_pre, is_csr_imm_pre, has_fp_flags_pre,
    needs_lq_pre, needs_sq_pre
  } = {
    has_int_dest_nokill, has_fp_dest_nokill, uses_int_rs1_nokill, uses_int_rs2_nokill,
    uses_fp_rs1_nokill, uses_fp_rs2_nokill, uses_fp_rs3_nokill, rs_type_nokill,
    is_int_store_nokill, is_branch_or_jump_nokill, is_fence_nokill, is_fence_i_nokill,
    is_sfence_vma_nokill, is_csr_imm_nokill, has_fp_flags_nokill, needs_lq_nokill, needs_sq_nokill
  } & {19{!id_kill}};
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (!$isunknown(
            {
              i_from_pd_to_id,
              i_mstatus_fs_off,
              i_mstatus_vs_off,
              i_cbo_zero_illegal,
              i_cbo_cf_illegal,
              i_cbo_inval_illegal,
              i_wrs_nto_illegal,
              i_priv_is_u
            }
        )) begin
      p_kill_matches_legality : assert (id_kill == (is_illegal_instruction || is_fetch_fault));
    end
  end
`endif

  // ===========================================================================
  // Pipeline Register
  // ===========================================================================
  // Register the decoded packet, which reaches dispatch through the decoded
  // bundle queue (directly when DECODED_QUEUE_DEPTH is 0).

  // Shared advance enable for both slots. keep preserves the fanout cap
  // when synthesis optimizes the enable logic.
  (* keep = "true", max_fanout = 64 *) logic id_advance;
  assign id_advance = ~i_pipeline_ctrl.stall;


  always_ff @(posedge i_clk) begin
    // Reset loads a NOP into the pipeline register.
    if (i_pipeline_ctrl.reset) begin
      o_from_id_to_ex.instruction               <= riscv_pkg::NOP;
      o_from_id_to_ex.is_compressed             <= 1'b0;
      o_from_id_to_ex.instruction_operation     <= riscv_pkg::ADDI;  // ADDI x0, x0, 0 (NOP)
      o_from_id_to_ex.is_load_instruction       <= 1'b0;
      o_from_id_to_ex.is_load_unsigned          <= 1'b0;
      o_from_id_to_ex.rs_type                   <= riscv_pkg::RS_INT;
      o_from_id_to_ex.is_int_store              <= 1'b0;
      o_from_id_to_ex.needs_lq                  <= 1'b0;
      o_from_id_to_ex.needs_sq                  <= 1'b0;
      o_from_id_to_ex.is_branch_or_jump         <= 1'b0;
      o_from_id_to_ex.is_fence                  <= 1'b0;
      o_from_id_to_ex.is_fence_i                <= 1'b0;
      o_from_id_to_ex.is_csr_imm                <= 1'b0;
      o_from_id_to_ex.has_fp_flags              <= 1'b0;
      o_from_id_to_ex.is_jump_and_link          <= 1'b0;
      o_from_id_to_ex.is_jump_and_link_register <= 1'b0;
      o_from_id_to_ex.is_csr_instruction        <= 1'b0;
      // A extension (atomics)
      o_from_id_to_ex.is_amo_instruction        <= 1'b0;
      o_from_id_to_ex.is_lr                     <= 1'b0;
      o_from_id_to_ex.is_sc                     <= 1'b0;
      // Privileged instructions (trap handling)
      o_from_id_to_ex.is_mret                   <= 1'b0;
      o_from_id_to_ex.is_sret                   <= 1'b0;
      o_from_id_to_ex.is_dret                   <= 1'b0;
      o_from_id_to_ex.is_sfence_vma             <= 1'b0;
      o_from_id_to_ex.is_wfi                    <= 1'b0;
      o_from_id_to_ex.is_illegal_instruction    <= 1'b0;
      o_from_id_to_ex.is_fetch_fault            <= 1'b0;
      o_from_id_to_ex.is_fetch_fault_page       <= 1'b0;
      // Branch prediction metadata
      o_from_id_to_ex.btb_predicted_taken       <= 1'b0;
      // Pre-computed RAS instruction type flags
      o_from_id_to_ex.is_ras_return             <= 1'b0;
      o_from_id_to_ex.is_ras_call               <= 1'b0;
      // Pre-computed BTB verification
      o_from_id_to_ex.btb_correct_non_jalr      <= 1'b0;
      // F extension
      o_from_id_to_ex.is_fp_instruction         <= 1'b0;
      o_from_id_to_ex.is_fp_load                <= 1'b0;
      o_from_id_to_ex.is_fp_store               <= 1'b0;
      // Pre-decoded operand-classification flags
      o_from_id_to_ex.has_int_dest              <= 1'b0;
      o_from_id_to_ex.has_fp_dest               <= 1'b0;
      o_from_id_to_ex.uses_int_rs1              <= 1'b0;
      o_from_id_to_ex.uses_int_rs2              <= 1'b0;
      o_from_id_to_ex.uses_fp_rs1               <= 1'b0;
      o_from_id_to_ex.uses_fp_rs2               <= 1'b0;
      o_from_id_to_ex.uses_fp_rs3               <= 1'b0;
      o_from_id_to_ex.is_real                   <= 1'b0;
    end else if (id_advance) begin
      // While the pipeline advances, pass the decoded instruction on, or a NOP
      // when flushing.
      o_from_id_to_ex.instruction <= i_pipeline_ctrl.flush ? riscv_pkg::NOP : instruction;
      o_from_id_to_ex.is_compressed <= i_pipeline_ctrl.flush ? 1'b0 : i_from_pd_to_id.is_compressed;
      o_from_id_to_ex.instruction_operation <= i_pipeline_ctrl.flush ? riscv_pkg::ADDI :
                                                                       instruction_operation;
      o_from_id_to_ex.is_load_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_load_instruction;
      o_from_id_to_ex.is_load_unsigned <= i_pipeline_ctrl.flush ? 1'b0 : is_load_unsigned_direct;
      o_from_id_to_ex.rs_type <= i_pipeline_ctrl.flush ? riscv_pkg::RS_INT : rs_type_pre;
      o_from_id_to_ex.is_int_store <= i_pipeline_ctrl.flush ? 1'b0 : is_int_store_pre;
      o_from_id_to_ex.needs_lq <= i_pipeline_ctrl.flush ? 1'b0 : needs_lq_pre;
      o_from_id_to_ex.needs_sq <= i_pipeline_ctrl.flush ? 1'b0 : needs_sq_pre;
      o_from_id_to_ex.is_branch_or_jump <= i_pipeline_ctrl.flush ? 1'b0 : is_branch_or_jump_pre;
      o_from_id_to_ex.is_fence <= i_pipeline_ctrl.flush ? 1'b0 : is_fence_pre;
      o_from_id_to_ex.is_fence_i <= i_pipeline_ctrl.flush ? 1'b0 : is_fence_i_pre;
      o_from_id_to_ex.is_csr_imm <= i_pipeline_ctrl.flush ? 1'b0 : is_csr_imm_pre;
      o_from_id_to_ex.has_fp_flags <= i_pipeline_ctrl.flush ? 1'b0 : has_fp_flags_pre;
      o_from_id_to_ex.is_jump_and_link <= i_pipeline_ctrl.flush ? 1'b0 : is_jal_direct;
      o_from_id_to_ex.is_jump_and_link_register <= i_pipeline_ctrl.flush ? 1'b0 : is_jalr_direct;
      // CSR instruction fields (Zicsr extension)
      o_from_id_to_ex.is_csr_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_csr_instruction;
      // A extension (atomics)
      o_from_id_to_ex.is_amo_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_amo_instruction;
      o_from_id_to_ex.is_lr <= i_pipeline_ctrl.flush ? 1'b0 : is_lr;
      o_from_id_to_ex.is_sc <= i_pipeline_ctrl.flush ? 1'b0 : is_sc;
      // Privileged instructions (trap handling)
      // is_mret covers all xRET operations; is_sret and is_dret select the kind.
      o_from_id_to_ex.is_mret <= i_pipeline_ctrl.flush ? 1'b0 : (is_mret || is_sret || is_dret);
      o_from_id_to_ex.is_sret <= i_pipeline_ctrl.flush ? 1'b0 : is_sret;
      o_from_id_to_ex.is_dret <= i_pipeline_ctrl.flush ? 1'b0 : is_dret;
      o_from_id_to_ex.is_sfence_vma <= i_pipeline_ctrl.flush ? 1'b0 : is_sfence_vma_pre;
      o_from_id_to_ex.is_wfi <= i_pipeline_ctrl.flush ? 1'b0 : is_wfi;
      o_from_id_to_ex.is_illegal_instruction <= i_pipeline_ctrl.flush ? 1'b0 :
                                                is_illegal_instruction;
      o_from_id_to_ex.is_fetch_fault <= i_pipeline_ctrl.flush ? 1'b0 : is_fetch_fault;
      o_from_id_to_ex.is_fetch_fault_page <= is_fetch_fault_page;
      o_from_id_to_ex.btb_predicted_taken <= i_pipeline_ctrl.flush ? 1'b0 :
                                              effective_btb_predicted_taken;
      // Dispatch carries these flags to the ROB for RAS recovery.
      o_from_id_to_ex.is_ras_return <= i_pipeline_ctrl.flush ? 1'b0 : is_ras_return_precomputed;
      o_from_id_to_ex.is_ras_call <= i_pipeline_ctrl.flush ? 1'b0 : is_ras_call_precomputed;
      // ID checks PC-relative targets; JALR is checked at resolution.
      o_from_id_to_ex.btb_correct_non_jalr <= i_pipeline_ctrl.flush ? 1'b0 :
                                              btb_correct_non_jalr_precomputed;
      o_from_id_to_ex.is_fp_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_fp_instruction_direct;
      o_from_id_to_ex.is_fp_load <= i_pipeline_ctrl.flush ? 1'b0 : is_fp_load_direct;
      o_from_id_to_ex.is_fp_store <= i_pipeline_ctrl.flush ? 1'b0 : is_fp_store_direct;
      o_from_id_to_ex.has_int_dest <= i_pipeline_ctrl.flush ? 1'b0 : has_int_dest_pre;
      o_from_id_to_ex.has_fp_dest <= i_pipeline_ctrl.flush ? 1'b0 : has_fp_dest_pre;
      o_from_id_to_ex.uses_int_rs1 <= i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs1_pre;
      o_from_id_to_ex.uses_int_rs2 <= i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs2_pre;
      o_from_id_to_ex.uses_fp_rs1 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs1_pre;
      o_from_id_to_ex.uses_fp_rs2 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs2_pre;
      o_from_id_to_ex.uses_fp_rs3 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs3_pre;
      // A real instruction rather than a bubble: reset, flush, and PD's
      // inject_nop (flush, PD redirect, or sel_nop) clear it. A NOP in the
      // program is real, so it dispatches, retires, and counts in instret.
      o_from_id_to_ex.is_real <= i_pipeline_ctrl.flush ? 1'b0 : !i_from_pd_to_id.inject_nop;
    end
    // Datapath payload (immediates and targets): not reset, only stalled.
    if (id_advance) begin
      o_from_id_to_ex.program_counter <= i_from_pd_to_id.program_counter;
      o_from_id_to_ex.csr_address <= csr_address;
      o_from_id_to_ex.csr_imm <= csr_imm;
      o_from_id_to_ex.link_address <= link_address_precomputed;
      // Pre-computed targets (see branch_target_precompute)
      o_from_id_to_ex.branch_target_precomputed <= branch_target_precomputed;
      o_from_id_to_ex.jal_target_precomputed <= jal_target_precomputed;
      o_from_id_to_ex.pc_relative_precomputed <= pc_relative_precomputed;
      o_from_id_to_ex.btb_predicted_target <= effective_btb_predicted_target;
      o_from_id_to_ex.ras_checkpoint_tos <= i_from_pd_to_id.ras_checkpoint_tos;
      o_from_id_to_ex.ras_checkpoint_valid_count <= i_from_pd_to_id.ras_checkpoint_valid_count;
      o_from_id_to_ex.ras_checkpoint_top <= i_from_pd_to_id.ras_checkpoint_top;
      // Carry the predict-time bimodal index through to commit.
      o_from_id_to_ex.bp_dir_idx <= i_from_pd_to_id.bp_dir_idx;
      o_from_id_to_ex.fp_rm <= fp_rm_direct;
      o_from_id_to_ex.immediate_u_type <= immediate_u_type;
      o_from_id_to_ex.immediate_s_type <= immediate_s_type;
      o_from_id_to_ex.immediate_i_type <= immediate_i_type;
      o_from_id_to_ex.insn_bits <= insn_bits;
    end
  end

  // Next-edge value of o_from_id_to_ex: the always_ff update above, repeated
  // with a hold default, as a function of the advance so that the go and hold
  // outcomes are also available. Change both together; the assertion below
  // checks that the register matches.
  riscv_pkg::from_id_to_ex_t id_next;
  assign o_from_id_to_ex_next = id_next;
  function automatic riscv_pkg::from_id_to_ex_t id_next_for(input logic advance);
    riscv_pkg::from_id_to_ex_t n;
    n = o_from_id_to_ex;
    // The decoded queue's shadow copies have no reset and take the NOP from here.
    if (i_pipeline_ctrl.reset) begin
      n.instruction = riscv_pkg::NOP;
      n.is_compressed = 1'b0;
      n.instruction_operation = riscv_pkg::ADDI;  // ADDI x0, x0, 0 (NOP)
      n.is_load_instruction = 1'b0;
      n.is_load_unsigned = 1'b0;
      n.rs_type = riscv_pkg::RS_INT;
      n.is_int_store = 1'b0;
      n.needs_lq = 1'b0;
      n.needs_sq = 1'b0;
      n.is_branch_or_jump = 1'b0;
      n.is_fence = 1'b0;
      n.is_fence_i = 1'b0;
      n.is_csr_imm = 1'b0;
      n.has_fp_flags = 1'b0;
      n.is_jump_and_link = 1'b0;
      n.is_jump_and_link_register = 1'b0;
      n.is_csr_instruction = 1'b0;
      n.is_amo_instruction = 1'b0;
      n.is_lr = 1'b0;
      n.is_sc = 1'b0;
      n.is_mret = 1'b0;
      n.is_sret = 1'b0;
      n.is_dret = 1'b0;
      n.is_sfence_vma = 1'b0;
      n.is_wfi = 1'b0;
      n.is_illegal_instruction = 1'b0;
      n.is_fetch_fault = 1'b0;
      n.is_fetch_fault_page = 1'b0;
      n.btb_predicted_taken = 1'b0;
      n.is_ras_return = 1'b0;
      n.is_ras_call = 1'b0;
      n.btb_correct_non_jalr = 1'b0;
      n.is_fp_instruction = 1'b0;
      n.is_fp_load = 1'b0;
      n.is_fp_store = 1'b0;
      n.has_int_dest = 1'b0;
      n.has_fp_dest = 1'b0;
      n.uses_int_rs1 = 1'b0;
      n.uses_int_rs2 = 1'b0;
      n.uses_fp_rs1 = 1'b0;
      n.uses_fp_rs2 = 1'b0;
      n.uses_fp_rs3 = 1'b0;
      n.is_real = 1'b0;
    end else if (advance) begin
      n.instruction = i_pipeline_ctrl.flush ? riscv_pkg::NOP : instruction;
      n.is_compressed = i_pipeline_ctrl.flush ? 1'b0 : i_from_pd_to_id.is_compressed;
      n.instruction_operation = i_pipeline_ctrl.flush ? riscv_pkg::ADDI : instruction_operation;
      n.is_load_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_load_instruction;
      n.is_load_unsigned = i_pipeline_ctrl.flush ? 1'b0 : is_load_unsigned_direct;
      n.rs_type = i_pipeline_ctrl.flush ? riscv_pkg::RS_INT : rs_type_pre;
      n.is_int_store = i_pipeline_ctrl.flush ? 1'b0 : is_int_store_pre;
      n.needs_lq = i_pipeline_ctrl.flush ? 1'b0 : needs_lq_pre;
      n.needs_sq = i_pipeline_ctrl.flush ? 1'b0 : needs_sq_pre;
      n.is_branch_or_jump = i_pipeline_ctrl.flush ? 1'b0 : is_branch_or_jump_pre;
      n.is_fence = i_pipeline_ctrl.flush ? 1'b0 : is_fence_pre;
      n.is_fence_i = i_pipeline_ctrl.flush ? 1'b0 : is_fence_i_pre;
      n.is_csr_imm = i_pipeline_ctrl.flush ? 1'b0 : is_csr_imm_pre;
      n.has_fp_flags = i_pipeline_ctrl.flush ? 1'b0 : has_fp_flags_pre;
      n.is_jump_and_link = i_pipeline_ctrl.flush ? 1'b0 : is_jal_direct;
      n.is_jump_and_link_register = i_pipeline_ctrl.flush ? 1'b0 : is_jalr_direct;
      n.is_csr_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_csr_instruction;
      n.is_amo_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_amo_instruction;
      n.is_lr = i_pipeline_ctrl.flush ? 1'b0 : is_lr;
      n.is_sc = i_pipeline_ctrl.flush ? 1'b0 : is_sc;
      n.is_mret = i_pipeline_ctrl.flush ? 1'b0 : (is_mret || is_sret || is_dret);
      n.is_sret = i_pipeline_ctrl.flush ? 1'b0 : is_sret;
      n.is_dret = i_pipeline_ctrl.flush ? 1'b0 : is_dret;
      n.is_sfence_vma = i_pipeline_ctrl.flush ? 1'b0 : is_sfence_vma_pre;
      n.is_wfi = i_pipeline_ctrl.flush ? 1'b0 : is_wfi;
      n.is_illegal_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_illegal_instruction;
      n.is_fetch_fault = i_pipeline_ctrl.flush ? 1'b0 : is_fetch_fault;
      n.is_fetch_fault_page = is_fetch_fault_page;
      n.btb_predicted_taken = i_pipeline_ctrl.flush ? 1'b0 : effective_btb_predicted_taken;
      n.is_ras_return = i_pipeline_ctrl.flush ? 1'b0 : is_ras_return_precomputed;
      n.is_ras_call = i_pipeline_ctrl.flush ? 1'b0 : is_ras_call_precomputed;
      n.btb_correct_non_jalr = i_pipeline_ctrl.flush ? 1'b0 : btb_correct_non_jalr_precomputed;
      n.is_fp_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_fp_instruction_direct;
      n.is_fp_load = i_pipeline_ctrl.flush ? 1'b0 : is_fp_load_direct;
      n.is_fp_store = i_pipeline_ctrl.flush ? 1'b0 : is_fp_store_direct;
      n.has_int_dest = i_pipeline_ctrl.flush ? 1'b0 : has_int_dest_pre;
      n.has_fp_dest = i_pipeline_ctrl.flush ? 1'b0 : has_fp_dest_pre;
      n.uses_int_rs1 = i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs1_pre;
      n.uses_int_rs2 = i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs2_pre;
      n.uses_fp_rs1 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs1_pre;
      n.uses_fp_rs2 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs2_pre;
      n.uses_fp_rs3 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs3_pre;
      n.is_real = i_pipeline_ctrl.flush ? 1'b0 : !i_from_pd_to_id.inject_nop;
    end
    // Datapath payload (immediates and targets): not reset, only stalled.
    if (advance) begin
      n.program_counter = i_from_pd_to_id.program_counter;
      n.csr_address = csr_address;
      n.csr_imm = csr_imm;
      n.link_address = link_address_precomputed;
      n.branch_target_precomputed = branch_target_precomputed;
      n.jal_target_precomputed = jal_target_precomputed;
      n.pc_relative_precomputed = pc_relative_precomputed;
      n.btb_predicted_target = effective_btb_predicted_target;
      n.ras_checkpoint_tos = i_from_pd_to_id.ras_checkpoint_tos;
      n.ras_checkpoint_valid_count = i_from_pd_to_id.ras_checkpoint_valid_count;
      n.ras_checkpoint_top = i_from_pd_to_id.ras_checkpoint_top;
      n.bp_dir_idx = i_from_pd_to_id.bp_dir_idx;
      n.fp_rm = fp_rm_direct;
      n.immediate_u_type = immediate_u_type;
      n.immediate_s_type = immediate_s_type;
      n.immediate_i_type = immediate_i_type;
      n.insn_bits = insn_bits;
    end
    id_next_for = n;
  endfunction
  assign id_next = id_next_for(id_advance);
  assign o_from_id_to_ex_next_go = id_next_for(1'b1);
  assign o_from_id_to_ex_next_hold = id_next_for(1'b0);
`ifndef SYNTHESIS
  logic o_from_id_to_ex_next_checks_armed = 1'b0;
  riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_q;
  always_ff @(posedge i_clk) begin
    o_from_id_to_ex_next_q <= o_from_id_to_ex_next;
    o_from_id_to_ex_next_checks_armed <= 1'b1;
    if (o_from_id_to_ex_next_checks_armed && !$isunknown(o_from_id_to_ex_next_q)) begin
      p_next_state_matches_register : assert (o_from_id_to_ex == o_from_id_to_ex_next_q);
    end
  end
`endif

  // ===========================================================================
  // Slot-2: Decoders + FP Detect + Pipeline Register
  // ===========================================================================
  // Slot 2 uses the same decode and NOP handling, with BTB/RAS metadata
  // from IF updated by any slot-2 PD redirect override.

  riscv_pkg::instr_t               instruction_2;
  riscv_pkg::instr_op_e            instruction_operation_2;

  logic                 [XLEN-1:0] immediate_i_type_2;
  logic                 [XLEN-1:0] immediate_s_type_2;
  logic                 [XLEN-1:0] immediate_b_type_2;
  logic                 [XLEN-1:0] immediate_u_type_2;
  logic                 [XLEN-1:0] immediate_j_type_2;

  logic                            is_load_instruction_2;
  logic                            is_load_unsigned_direct_2;
  logic                            is_csr_instruction_2;
  logic                 [    11:0] csr_address_2;
  logic                 [     4:0] csr_imm_2;
  logic                            is_amo_instruction_2;
  logic                            is_lr_2;
  logic                            is_sc_2;
  logic                            is_mret_2;
  logic                            is_sret_2;
  logic                            is_dret_2;
  logic                            is_wfi_2;
  logic                            is_jal_direct_2;
  logic                            is_jalr_direct_2;
  logic                            is_ras_return_precomputed_2;
  logic                            is_ras_call_precomputed_2;

  logic                 [XLEN-1:0] branch_target_precomputed_2;
  logic                 [XLEN-1:0] jal_target_precomputed_2;
  logic                 [XLEN-1:0] link_address_precomputed_2;
  logic                            btb_correct_non_jalr_precomputed_2;
  logic                 [XLEN-1:0] pc_relative_precomputed_2;
  logic decode_nop_2;
  assign decode_nop_2 = i_from_pd_to_id_2.inject_nop || i_from_pd_to_id_2.fetch_fault ||
      (riscv_pkg::RVY && i_rvy_fetch_cheri_2);
  assign instruction_2 = decode_nop_2 ? riscv_pkg::NOP : i_from_pd_to_id_2.instruction;
  // Sstvala raw instruction bits (see slot 1).
  logic [31:0] insn_bits_2;
  assign insn_bits_2 = i_from_pd_to_id_2.is_compressed ?
      {16'b0, i_from_pd_to_id_2.raw_parcel} : i_from_pd_to_id_2.instruction;
  assign link_address_precomputed_2 =
      i_from_pd_to_id_2.program_counter +
      (i_from_pd_to_id_2.is_compressed ? riscv_pkg::PcIncrementCompressed :
                                         riscv_pkg::PcIncrement32bit);

  logic decoder_illegal_2;

  // As for slot 1, substitute a NOP at the decoder outputs.
  riscv_pkg::instr_op_e decoded_operation_2;
  logic decoded_illegal_2;
  instr_decoder #(
      .VECTOR(VECTOR),
      .VLEN(VLEN)
  ) instr_decoder_inst_2 (
      .i_instr(i_from_pd_to_id_2.instruction),
      .i_cbo_inval_flush(i_cbo_inval_flush),
`ifdef FROST_RVY_HYBRID
      .i_rvy_int_mode(i_rvy_int_mode),
      .i_rvy_y_enabled(i_rvy_y_enabled),
`endif
      .o_instr_op(decoded_operation_2),
      .o_illegal(decoded_illegal_2)
  );
  assign instruction_operation_2 = decode_nop_2 ? riscv_pkg::ADDI : decoded_operation_2;
  assign decoder_illegal_2 = !decode_nop_2 && decoded_illegal_2;

  logic is_fetch_fault_2;
  logic is_fetch_fault_page_2;
  logic is_fetch_fault_hi_2;
  // RVY: as slot 1 (gen_rvy_fetch_fault).
  if (riscv_pkg::RVY) begin : gen_rvy_fetch_fault_2
    assign is_fetch_fault_2 = !i_from_pd_to_id_2.inject_nop && decode_nop_2;
    assign is_fetch_fault_page_2 = i_from_pd_to_id_2.fetch_fault &&
                                   i_from_pd_to_id_2.fetch_fault_page;
    assign is_fetch_fault_hi_2 = i_from_pd_to_id_2.fetch_fault ?
        i_from_pd_to_id_2.fetch_fault_hi : i_rvy_fetch_cheri_2;
  end else begin : gen_fetch_fault_2
    assign is_fetch_fault_2      = !i_from_pd_to_id_2.inject_nop && i_from_pd_to_id_2.fetch_fault;
    assign is_fetch_fault_page_2 = i_from_pd_to_id_2.fetch_fault_page;
    assign is_fetch_fault_hi_2   = i_from_pd_to_id_2.fetch_fault_hi;
  end

  immediate_decoder #(
      .XLEN(XLEN)
  ) immediate_decoder_inst_2 (
      .i_instruction(instruction_2),
      .o_immediate_i_type(immediate_i_type_2),
      .o_immediate_s_type(immediate_s_type_2),
      .o_immediate_b_type(immediate_b_type_2),
      .o_immediate_u_type(immediate_u_type_2),
      .o_immediate_j_type(immediate_j_type_2)
  );

  logic raw_amo_2, raw_lr_2, raw_sc_2;
  assign {is_amo_instruction_2, is_lr_2, is_sc_2} =
      (riscv_pkg::RVY && instruction_2.opcode == riscv_pkg::OPC_RVY_A && decoder_illegal_2) ?
      '0 : {raw_amo_2, raw_lr_2, raw_sc_2};

  instruction_type_decoder #(
      .XLEN(XLEN)
  ) instruction_type_decoder_inst_2 (
      .i_instruction(instruction_2),
      .i_immediate_i_type(immediate_i_type_2),
      .o_is_load_instruction(is_load_instruction_2),
      .o_is_load_unsigned(is_load_unsigned_direct_2),
      .o_is_csr_instruction(is_csr_instruction_2),
      .o_csr_address(csr_address_2),
      .o_csr_imm(csr_imm_2),
      .o_is_amo_instruction(raw_amo_2),
      .o_is_lr(raw_lr_2),
      .o_is_sc(raw_sc_2),
      .o_is_mret(is_mret_2),
      .o_is_sret(is_sret_2),
      .o_is_dret(is_dret_2),
      .o_is_wfi(is_wfi_2),
      .o_is_jal(is_jal_direct_2),
      .o_is_jalr(is_jalr_direct_2),
      .o_is_ras_return(is_ras_return_precomputed_2),
      .o_is_ras_call(is_ras_call_precomputed_2)
  );

  branch_target_precompute #(
      .XLEN(XLEN)
  ) branch_target_precompute_inst_2 (
      .i_program_counter(i_from_pd_to_id_2.program_counter),
      .i_immediate_b_type(immediate_b_type_2),
      .i_immediate_j_type(immediate_j_type_2),
      .i_btb_predicted_target(effective_btb_predicted_target_2),
      .i_immediate_u_type(immediate_u_type_2),
      .i_is_jal(is_jal_direct_2),
      .i_is_fetch_fault(is_fetch_fault_2),
      .i_is_fetch_fault_hi(is_fetch_fault_hi_2),
      .o_branch_target_precomputed(branch_target_precomputed_2),
      .o_jal_target_precomputed(jal_target_precomputed_2),
      .o_pc_relative_precomputed(pc_relative_precomputed_2),
      .o_btb_correct_non_jalr(btb_correct_non_jalr_precomputed_2)
  );

  // F extension: slot-2 floating-point instruction detection
  logic is_fp_load_direct_2;
  logic is_fp_store_direct_2;
  logic is_fp_compute_direct_2;
  logic is_fp_fma_direct_2;
  logic is_fp_instruction_direct_2;

  assign is_fp_load_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_LOAD_FP) &&
                               ((instruction_2.funct3 == 3'b001) ||
                                (instruction_2.funct3 == 3'b010) ||
                                (instruction_2.funct3 == 3'b011));
  assign is_fp_store_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_STORE_FP) &&
                                ((instruction_2.funct3 == 3'b001) ||
                                 (instruction_2.funct3 == 3'b010) ||
                                 (instruction_2.funct3 == 3'b011));
  assign is_fp_compute_direct_2 = instruction_2.opcode == riscv_pkg::OPC_OP_FP;
  assign is_fp_fma_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_FMADD) |
                              (instruction_2.opcode == riscv_pkg::OPC_FMSUB) |
                              (instruction_2.opcode == riscv_pkg::OPC_FNMSUB) |
                              (instruction_2.opcode == riscv_pkg::OPC_FNMADD);
  assign is_fp_instruction_direct_2 = is_fp_load_direct_2 | is_fp_store_direct_2 |
                                     is_fp_compute_direct_2 | is_fp_fma_direct_2 |
      (VECTOR && (instruction_2.opcode == riscv_pkg::OPC_OP_V) &&
       ((instruction_2.funct3 == 3'b001) || (instruction_2.funct3 == 3'b101)));

  logic is_cbo_direct_2;
  assign is_cbo_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_MISC_MEM) &&
                           (instruction_2.funct3 == 3'b010);
  logic cbo_gate_illegal_2;
  assign cbo_gate_illegal_2 = cbo_illegal_for(instruction_2.source_reg_2[2:0]);
  logic is_wrs_nto_direct_2;
  assign is_wrs_nto_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_CSR) &&
                               (instruction_2.funct3 == 3'b000) &&
                               ({instruction_2.funct7, instruction_2.source_reg_2} == 12'h00D);
  logic is_svinval_fence_direct_2;
  assign is_svinval_fence_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_CSR) &&
                                     (instruction_2.funct3 == 3'b000) &&
                                     (instruction_2.funct7 == 7'b0001100);
  logic is_illegal_instruction_2;
  logic is_vector_direct_2;
  assign is_vector_direct_2 = (instruction_2.opcode == riscv_pkg::OPC_OP_V) ||
        (VECTOR && instruction_2.opcode == riscv_pkg::OPC_OP_VE) ||
                              riscv_pkg::is_vector_mem(
      instruction_2.opcode, instruction_2.funct3
  );
  assign is_illegal_instruction_2 = decoder_illegal_2 |
                                    (!decode_nop_2 && i_from_pd_to_id_2.illegal_instruction) |
                                    (i_mstatus_fs_off & is_fp_instruction_direct_2) |
                                    (i_mstatus_vs_off & is_vector_direct_2) |
                                    (cbo_gate_illegal_2 & is_cbo_direct_2) |
                                    (i_wrs_nto_illegal & is_wrs_nto_direct_2) |
                                    (i_priv_is_u & is_svinval_fence_direct_2);

  logic [2:0] fp_rm_direct_2;
  assign fp_rm_direct_2 = instruction_2.funct3;

  // Slot-2 pre-decoded operand-classification flags (mirror of slot 1).
  logic has_int_dest_pre_2;
  logic has_fp_dest_pre_2;
  logic uses_int_rs1_pre_2;
  logic uses_int_rs2_pre_2;
  logic uses_fp_rs1_pre_2;
  logic uses_fp_rs2_pre_2;
  logic uses_fp_rs3_pre_2;
  logic [2:0] rs_type_pre_2;
  logic is_int_store_pre_2;
  logic needs_lq_pre_2;
  logic needs_sq_pre_2;
  logic is_branch_or_jump_pre_2;
  logic is_fence_pre_2;
  logic is_fence_i_pre_2;
  logic is_sfence_vma_pre_2;
  logic is_csr_imm_pre_2;
  logic has_fp_flags_pre_2;

  // Slot 2 applies the same one kill for the class fields: the illegal and
  // fetch-fault terms meet the classification last, as an AND-NOT. The classifier's neutral
  // class is all zeros (RS_INT is 0), so the class equals the unkilled class
  // with every bit cleared by the kill. The non-decoder terms form beside
  // the decoder from the fetched instruction (csr_gated_illegal), so the
  // decoder's illegal flag passes one OR before the kill.
  (* keep = "true" *) logic id_kill_early_2, id_kill_2;
  assign id_kill_early_2 = (!i_from_pd_to_id_2.inject_nop &&
                          i_from_pd_to_id_2.illegal_instruction) |
      is_fetch_fault_2 |
      (!i_from_pd_to_id_2.inject_nop && csr_gated_illegal(
      i_from_pd_to_id_2.instruction
  ));
  assign id_kill_2 = id_kill_early_2 | decoder_illegal_2;
  logic has_int_dest_nokill_2;
  logic has_fp_dest_nokill_2;
  logic uses_int_rs1_nokill_2;
  logic uses_int_rs2_nokill_2;
  logic uses_fp_rs1_nokill_2;
  logic uses_fp_rs2_nokill_2;
  logic uses_fp_rs3_nokill_2;
  logic [2:0] rs_type_nokill_2;
  logic is_int_store_nokill_2;
  logic is_branch_or_jump_nokill_2;
  logic is_fence_nokill_2;
  logic is_fence_i_nokill_2;
  logic is_sfence_vma_nokill_2;
  logic is_csr_imm_nokill_2;
  logic has_fp_flags_nokill_2;
  logic needs_lq_nokill_2;
  logic needs_sq_nokill_2;
  instr_operand_classifier #(
      .VECTOR(VECTOR),
      .VLEN(VLEN)
  ) operand_classifier_2 (
      .i_instr(i_from_pd_to_id_2.instruction),
      .i_inject_nop(i_from_pd_to_id_2.inject_nop),
      .i_illegal(1'b0),
      .i_fetch_fault(1'b0),
      .o_has_int_dest(has_int_dest_nokill_2),
      .o_has_fp_dest(has_fp_dest_nokill_2),
      .o_uses_int_rs1(uses_int_rs1_nokill_2),
      .o_uses_int_rs2(uses_int_rs2_nokill_2),
      .o_uses_fp_rs1(uses_fp_rs1_nokill_2),
      .o_uses_fp_rs2(uses_fp_rs2_nokill_2),
      .o_uses_fp_rs3(uses_fp_rs3_nokill_2),
      .o_rs_type(rs_type_nokill_2),
      .o_is_int_store(is_int_store_nokill_2),
      .o_is_branch_or_jump(is_branch_or_jump_nokill_2),
      .o_is_fence(is_fence_nokill_2),
      .o_is_fence_i(is_fence_i_nokill_2),
      .o_is_sfence_vma(is_sfence_vma_nokill_2),
      .o_is_csr_imm(is_csr_imm_nokill_2),
      .o_has_fp_flags(has_fp_flags_nokill_2),
      .o_needs_lq(needs_lq_nokill_2),
      .o_needs_sq(needs_sq_nokill_2)
  );
  // 19 class bits (rs_type is 3).
  assign {
    has_int_dest_pre_2, has_fp_dest_pre_2, uses_int_rs1_pre_2, uses_int_rs2_pre_2,
    uses_fp_rs1_pre_2, uses_fp_rs2_pre_2, uses_fp_rs3_pre_2, rs_type_pre_2, is_int_store_pre_2,
    is_branch_or_jump_pre_2, is_fence_pre_2, is_fence_i_pre_2, is_sfence_vma_pre_2,
    is_csr_imm_pre_2, has_fp_flags_pre_2, needs_lq_pre_2, needs_sq_pre_2
  } = {
    has_int_dest_nokill_2, has_fp_dest_nokill_2, uses_int_rs1_nokill_2, uses_int_rs2_nokill_2,
    uses_fp_rs1_nokill_2, uses_fp_rs2_nokill_2, uses_fp_rs3_nokill_2, rs_type_nokill_2,
    is_int_store_nokill_2, is_branch_or_jump_nokill_2, is_fence_nokill_2, is_fence_i_nokill_2,
    is_sfence_vma_nokill_2, is_csr_imm_nokill_2, has_fp_flags_nokill_2, needs_lq_nokill_2,
    needs_sq_nokill_2
  } & {19{!id_kill_2}};
`ifndef SYNTHESIS
`ifdef FORMAL
  always_comb begin
`else
  always @(posedge i_clk) begin
`endif
    if (!$isunknown(
            {
              i_from_pd_to_id_2,
              i_mstatus_fs_off,
              i_mstatus_vs_off,
              i_cbo_zero_illegal,
              i_cbo_cf_illegal,
              i_cbo_inval_illegal,
              i_wrs_nto_illegal,
              i_priv_is_u
            }
        )) begin
      p_kill_2_matches_legality :
      assert (id_kill_2 == (is_illegal_instruction_2 || is_fetch_fault_2));
    end
  end
`endif


  // Slot-2 Pipeline Register
  always_ff @(posedge i_clk) begin
    if (i_pipeline_ctrl.reset) begin
      o_from_id_to_ex_2.instruction               <= riscv_pkg::NOP;
      o_from_id_to_ex_2.is_compressed             <= 1'b0;
      o_from_id_to_ex_2.instruction_operation     <= riscv_pkg::ADDI;
      o_from_id_to_ex_2.is_load_instruction       <= 1'b0;
      o_from_id_to_ex_2.is_load_unsigned          <= 1'b0;
      o_from_id_to_ex_2.rs_type                   <= riscv_pkg::RS_INT;
      o_from_id_to_ex_2.is_int_store              <= 1'b0;
      o_from_id_to_ex_2.needs_lq                  <= 1'b0;
      o_from_id_to_ex_2.needs_sq                  <= 1'b0;
      o_from_id_to_ex_2.is_branch_or_jump         <= 1'b0;
      o_from_id_to_ex_2.is_fence                  <= 1'b0;
      o_from_id_to_ex_2.is_fence_i                <= 1'b0;
      o_from_id_to_ex_2.is_csr_imm                <= 1'b0;
      o_from_id_to_ex_2.has_fp_flags              <= 1'b0;
      o_from_id_to_ex_2.is_jump_and_link          <= 1'b0;
      o_from_id_to_ex_2.is_jump_and_link_register <= 1'b0;
      o_from_id_to_ex_2.is_csr_instruction        <= 1'b0;
      o_from_id_to_ex_2.is_amo_instruction        <= 1'b0;
      o_from_id_to_ex_2.is_lr                     <= 1'b0;
      o_from_id_to_ex_2.is_sc                     <= 1'b0;
      o_from_id_to_ex_2.is_mret                   <= 1'b0;
      o_from_id_to_ex_2.is_sret                   <= 1'b0;
      o_from_id_to_ex_2.is_dret                   <= 1'b0;
      o_from_id_to_ex_2.is_sfence_vma             <= 1'b0;
      o_from_id_to_ex_2.is_wfi                    <= 1'b0;
      o_from_id_to_ex_2.is_illegal_instruction    <= 1'b0;
      o_from_id_to_ex_2.is_fetch_fault            <= 1'b0;
      o_from_id_to_ex_2.is_fetch_fault_page       <= 1'b0;
      o_from_id_to_ex_2.btb_predicted_taken       <= 1'b0;
      o_from_id_to_ex_2.is_ras_return             <= 1'b0;
      o_from_id_to_ex_2.is_ras_call               <= 1'b0;
      o_from_id_to_ex_2.btb_correct_non_jalr      <= 1'b0;
      o_from_id_to_ex_2.is_fp_instruction         <= 1'b0;
      o_from_id_to_ex_2.is_fp_load                <= 1'b0;
      o_from_id_to_ex_2.is_fp_store               <= 1'b0;
      // Pre-decoded operand-classification flags
      o_from_id_to_ex_2.has_int_dest              <= 1'b0;
      o_from_id_to_ex_2.has_fp_dest               <= 1'b0;
      o_from_id_to_ex_2.uses_int_rs1              <= 1'b0;
      o_from_id_to_ex_2.uses_int_rs2              <= 1'b0;
      o_from_id_to_ex_2.uses_fp_rs1               <= 1'b0;
      o_from_id_to_ex_2.uses_fp_rs2               <= 1'b0;
      o_from_id_to_ex_2.uses_fp_rs3               <= 1'b0;
      o_from_id_to_ex_2.is_real                   <= 1'b0;
    end else if (id_advance) begin
      o_from_id_to_ex_2.instruction <= i_pipeline_ctrl.flush ? riscv_pkg::NOP : instruction_2;
      o_from_id_to_ex_2.is_compressed <= i_pipeline_ctrl.flush ? 1'b0 :
                                                                   i_from_pd_to_id_2.is_compressed;
      o_from_id_to_ex_2.instruction_operation <= i_pipeline_ctrl.flush ? riscv_pkg::ADDI :
                                                                         instruction_operation_2;
      o_from_id_to_ex_2.is_load_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_load_instruction_2;
      o_from_id_to_ex_2.is_load_unsigned <= i_pipeline_ctrl.flush ? 1'b0 :
                                            is_load_unsigned_direct_2;
      o_from_id_to_ex_2.rs_type <= i_pipeline_ctrl.flush ? riscv_pkg::RS_INT : rs_type_pre_2;
      o_from_id_to_ex_2.is_int_store <= i_pipeline_ctrl.flush ? 1'b0 : is_int_store_pre_2;
      o_from_id_to_ex_2.needs_lq <= i_pipeline_ctrl.flush ? 1'b0 : needs_lq_pre_2;
      o_from_id_to_ex_2.needs_sq <= i_pipeline_ctrl.flush ? 1'b0 : needs_sq_pre_2;
      o_from_id_to_ex_2.is_branch_or_jump <= i_pipeline_ctrl.flush ? 1'b0 : is_branch_or_jump_pre_2;
      o_from_id_to_ex_2.is_fence <= i_pipeline_ctrl.flush ? 1'b0 : is_fence_pre_2;
      o_from_id_to_ex_2.is_fence_i <= i_pipeline_ctrl.flush ? 1'b0 : is_fence_i_pre_2;
      o_from_id_to_ex_2.is_csr_imm <= i_pipeline_ctrl.flush ? 1'b0 : is_csr_imm_pre_2;
      o_from_id_to_ex_2.has_fp_flags <= i_pipeline_ctrl.flush ? 1'b0 : has_fp_flags_pre_2;
      o_from_id_to_ex_2.is_jump_and_link <= i_pipeline_ctrl.flush ? 1'b0 : is_jal_direct_2;
      o_from_id_to_ex_2.is_jump_and_link_register <= i_pipeline_ctrl.flush ? 1'b0 :
                                                     is_jalr_direct_2;
      o_from_id_to_ex_2.is_csr_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_csr_instruction_2;
      o_from_id_to_ex_2.is_amo_instruction <= i_pipeline_ctrl.flush ? 1'b0 : is_amo_instruction_2;
      o_from_id_to_ex_2.is_lr <= i_pipeline_ctrl.flush ? 1'b0 : is_lr_2;
      o_from_id_to_ex_2.is_sc <= i_pipeline_ctrl.flush ? 1'b0 : is_sc_2;
      o_from_id_to_ex_2.is_mret <= i_pipeline_ctrl.flush ? 1'b0 :
                                   (is_mret_2 || is_sret_2 || is_dret_2);
      o_from_id_to_ex_2.is_sret <= i_pipeline_ctrl.flush ? 1'b0 : is_sret_2;
      o_from_id_to_ex_2.is_dret <= i_pipeline_ctrl.flush ? 1'b0 : is_dret_2;
      o_from_id_to_ex_2.is_sfence_vma <= i_pipeline_ctrl.flush ? 1'b0 : is_sfence_vma_pre_2;
      o_from_id_to_ex_2.is_wfi <= i_pipeline_ctrl.flush ? 1'b0 : is_wfi_2;
      o_from_id_to_ex_2.is_illegal_instruction <= i_pipeline_ctrl.flush ? 1'b0 :
                                                  is_illegal_instruction_2;
      o_from_id_to_ex_2.is_fetch_fault <= i_pipeline_ctrl.flush ? 1'b0 : is_fetch_fault_2;
      o_from_id_to_ex_2.is_fetch_fault_page <= is_fetch_fault_page_2;
      o_from_id_to_ex_2.btb_predicted_taken <= i_pipeline_ctrl.flush ? 1'b0 :
                                               effective_btb_predicted_taken_2;
      o_from_id_to_ex_2.is_ras_return <= i_pipeline_ctrl.flush ? 1'b0 : is_ras_return_precomputed_2;
      o_from_id_to_ex_2.is_ras_call <= i_pipeline_ctrl.flush ? 1'b0 : is_ras_call_precomputed_2;
      o_from_id_to_ex_2.btb_correct_non_jalr <= i_pipeline_ctrl.flush ? 1'b0 :
                                                btb_correct_non_jalr_precomputed_2;
      o_from_id_to_ex_2.is_fp_instruction <= i_pipeline_ctrl.flush ? 1'b0 :
                                             is_fp_instruction_direct_2;
      o_from_id_to_ex_2.is_fp_load <= i_pipeline_ctrl.flush ? 1'b0 : is_fp_load_direct_2;
      o_from_id_to_ex_2.is_fp_store <= i_pipeline_ctrl.flush ? 1'b0 : is_fp_store_direct_2;
      o_from_id_to_ex_2.has_int_dest <= i_pipeline_ctrl.flush ? 1'b0 : has_int_dest_pre_2;
      o_from_id_to_ex_2.has_fp_dest <= i_pipeline_ctrl.flush ? 1'b0 : has_fp_dest_pre_2;
      o_from_id_to_ex_2.uses_int_rs1 <= i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs1_pre_2;
      o_from_id_to_ex_2.uses_int_rs2 <= i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs2_pre_2;
      o_from_id_to_ex_2.uses_fp_rs1 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs1_pre_2;
      o_from_id_to_ex_2.uses_fp_rs2 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs2_pre_2;
      o_from_id_to_ex_2.uses_fp_rs3 <= i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs3_pre_2;
      // A real instruction rather than a bubble, as for slot 1.
      o_from_id_to_ex_2.is_real <= i_pipeline_ctrl.flush ? 1'b0 : !i_from_pd_to_id_2.inject_nop;
    end
    if (id_advance) begin
      o_from_id_to_ex_2.program_counter <= i_from_pd_to_id_2.program_counter;
      o_from_id_to_ex_2.csr_address <= csr_address_2;
      o_from_id_to_ex_2.csr_imm <= csr_imm_2;
      o_from_id_to_ex_2.link_address <= link_address_precomputed_2;
      o_from_id_to_ex_2.branch_target_precomputed <= branch_target_precomputed_2;
      o_from_id_to_ex_2.jal_target_precomputed <= jal_target_precomputed_2;
      o_from_id_to_ex_2.pc_relative_precomputed <= pc_relative_precomputed_2;
      o_from_id_to_ex_2.btb_predicted_target <= effective_btb_predicted_target_2;
      o_from_id_to_ex_2.ras_checkpoint_tos <= i_from_pd_to_id_2.ras_checkpoint_tos;
      o_from_id_to_ex_2.ras_checkpoint_valid_count <= i_from_pd_to_id_2.ras_checkpoint_valid_count;
      o_from_id_to_ex_2.ras_checkpoint_top <= i_from_pd_to_id_2.ras_checkpoint_top;
      // Carry the predict-time bimodal index through to commit.
      o_from_id_to_ex_2.bp_dir_idx <= i_from_pd_to_id_2.bp_dir_idx;
      o_from_id_to_ex_2.fp_rm <= fp_rm_direct_2;
      o_from_id_to_ex_2.immediate_u_type <= immediate_u_type_2;
      o_from_id_to_ex_2.immediate_s_type <= immediate_s_type_2;
      o_from_id_to_ex_2.immediate_i_type <= immediate_i_type_2;
      o_from_id_to_ex_2.insn_bits <= insn_bits_2;
    end
  end

  // Next-edge value of o_from_id_to_ex_2: the always_ff update above,
  // repeated with a hold default. Change both together; the assertion below
  // checks that the register matches.
  riscv_pkg::from_id_to_ex_t id_next_2;
  assign o_from_id_to_ex_next_2 = id_next_2;
  function automatic riscv_pkg::from_id_to_ex_t id_next_2_for(input logic advance);
    riscv_pkg::from_id_to_ex_t n;
    n = o_from_id_to_ex_2;
    // The decoded queue's shadow copies have no reset and take the NOP from here.
    if (i_pipeline_ctrl.reset) begin
      n.instruction = riscv_pkg::NOP;
      n.is_compressed = 1'b0;
      n.instruction_operation = riscv_pkg::ADDI;
      n.is_load_instruction = 1'b0;
      n.is_load_unsigned = 1'b0;
      n.rs_type = riscv_pkg::RS_INT;
      n.is_int_store = 1'b0;
      n.needs_lq = 1'b0;
      n.needs_sq = 1'b0;
      n.is_branch_or_jump = 1'b0;
      n.is_fence = 1'b0;
      n.is_fence_i = 1'b0;
      n.is_csr_imm = 1'b0;
      n.has_fp_flags = 1'b0;
      n.is_jump_and_link = 1'b0;
      n.is_jump_and_link_register = 1'b0;
      n.is_csr_instruction = 1'b0;
      n.is_amo_instruction = 1'b0;
      n.is_lr = 1'b0;
      n.is_sc = 1'b0;
      n.is_mret = 1'b0;
      n.is_sret = 1'b0;
      n.is_dret = 1'b0;
      n.is_sfence_vma = 1'b0;
      n.is_wfi = 1'b0;
      n.is_illegal_instruction = 1'b0;
      n.is_fetch_fault = 1'b0;
      n.is_fetch_fault_page = 1'b0;
      n.btb_predicted_taken = 1'b0;
      n.is_ras_return = 1'b0;
      n.is_ras_call = 1'b0;
      n.btb_correct_non_jalr = 1'b0;
      n.is_fp_instruction = 1'b0;
      n.is_fp_load = 1'b0;
      n.is_fp_store = 1'b0;
      // Pre-decoded operand-classification flags
      n.has_int_dest = 1'b0;
      n.has_fp_dest = 1'b0;
      n.uses_int_rs1 = 1'b0;
      n.uses_int_rs2 = 1'b0;
      n.uses_fp_rs1 = 1'b0;
      n.uses_fp_rs2 = 1'b0;
      n.uses_fp_rs3 = 1'b0;
      n.is_real = 1'b0;
    end else if (advance) begin
      n.instruction = i_pipeline_ctrl.flush ? riscv_pkg::NOP : instruction_2;
      n.is_compressed = i_pipeline_ctrl.flush ? 1'b0 : i_from_pd_to_id_2.is_compressed;
      n.instruction_operation = i_pipeline_ctrl.flush ? riscv_pkg::ADDI : instruction_operation_2;
      n.is_load_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_load_instruction_2;
      n.is_load_unsigned = i_pipeline_ctrl.flush ? 1'b0 : is_load_unsigned_direct_2;
      n.rs_type = i_pipeline_ctrl.flush ? riscv_pkg::RS_INT : rs_type_pre_2;
      n.is_int_store = i_pipeline_ctrl.flush ? 1'b0 : is_int_store_pre_2;
      n.needs_lq = i_pipeline_ctrl.flush ? 1'b0 : needs_lq_pre_2;
      n.needs_sq = i_pipeline_ctrl.flush ? 1'b0 : needs_sq_pre_2;
      n.is_branch_or_jump = i_pipeline_ctrl.flush ? 1'b0 : is_branch_or_jump_pre_2;
      n.is_fence = i_pipeline_ctrl.flush ? 1'b0 : is_fence_pre_2;
      n.is_fence_i = i_pipeline_ctrl.flush ? 1'b0 : is_fence_i_pre_2;
      n.is_csr_imm = i_pipeline_ctrl.flush ? 1'b0 : is_csr_imm_pre_2;
      n.has_fp_flags = i_pipeline_ctrl.flush ? 1'b0 : has_fp_flags_pre_2;
      n.is_jump_and_link = i_pipeline_ctrl.flush ? 1'b0 : is_jal_direct_2;
      n.is_jump_and_link_register = i_pipeline_ctrl.flush ? 1'b0 : is_jalr_direct_2;
      n.is_csr_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_csr_instruction_2;
      n.is_amo_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_amo_instruction_2;
      n.is_lr = i_pipeline_ctrl.flush ? 1'b0 : is_lr_2;
      n.is_sc = i_pipeline_ctrl.flush ? 1'b0 : is_sc_2;
      n.is_mret = i_pipeline_ctrl.flush ? 1'b0 : (is_mret_2 || is_sret_2 || is_dret_2);
      n.is_sret = i_pipeline_ctrl.flush ? 1'b0 : is_sret_2;
      n.is_dret = i_pipeline_ctrl.flush ? 1'b0 : is_dret_2;
      n.is_sfence_vma = i_pipeline_ctrl.flush ? 1'b0 : is_sfence_vma_pre_2;
      n.is_wfi = i_pipeline_ctrl.flush ? 1'b0 : is_wfi_2;
      n.is_illegal_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_illegal_instruction_2;
      n.is_fetch_fault = i_pipeline_ctrl.flush ? 1'b0 : is_fetch_fault_2;
      n.is_fetch_fault_page = is_fetch_fault_page_2;
      n.btb_predicted_taken = i_pipeline_ctrl.flush ? 1'b0 : effective_btb_predicted_taken_2;
      n.is_ras_return = i_pipeline_ctrl.flush ? 1'b0 : is_ras_return_precomputed_2;
      n.is_ras_call = i_pipeline_ctrl.flush ? 1'b0 : is_ras_call_precomputed_2;
      n.btb_correct_non_jalr = i_pipeline_ctrl.flush ? 1'b0 : btb_correct_non_jalr_precomputed_2;
      n.is_fp_instruction = i_pipeline_ctrl.flush ? 1'b0 : is_fp_instruction_direct_2;
      n.is_fp_load = i_pipeline_ctrl.flush ? 1'b0 : is_fp_load_direct_2;
      n.is_fp_store = i_pipeline_ctrl.flush ? 1'b0 : is_fp_store_direct_2;
      n.has_int_dest = i_pipeline_ctrl.flush ? 1'b0 : has_int_dest_pre_2;
      n.has_fp_dest = i_pipeline_ctrl.flush ? 1'b0 : has_fp_dest_pre_2;
      n.uses_int_rs1 = i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs1_pre_2;
      n.uses_int_rs2 = i_pipeline_ctrl.flush ? 1'b0 : uses_int_rs2_pre_2;
      n.uses_fp_rs1 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs1_pre_2;
      n.uses_fp_rs2 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs2_pre_2;
      n.uses_fp_rs3 = i_pipeline_ctrl.flush ? 1'b0 : uses_fp_rs3_pre_2;
      n.is_real = i_pipeline_ctrl.flush ? 1'b0 : !i_from_pd_to_id_2.inject_nop;
    end
    if (advance) begin
      n.program_counter = i_from_pd_to_id_2.program_counter;
      n.csr_address = csr_address_2;
      n.csr_imm = csr_imm_2;
      n.link_address = link_address_precomputed_2;
      n.branch_target_precomputed = branch_target_precomputed_2;
      n.jal_target_precomputed = jal_target_precomputed_2;
      n.pc_relative_precomputed = pc_relative_precomputed_2;
      n.btb_predicted_target = effective_btb_predicted_target_2;
      n.ras_checkpoint_tos = i_from_pd_to_id_2.ras_checkpoint_tos;
      n.ras_checkpoint_valid_count = i_from_pd_to_id_2.ras_checkpoint_valid_count;
      n.ras_checkpoint_top = i_from_pd_to_id_2.ras_checkpoint_top;
      // Carry the predict-time bimodal index through to commit.
      n.bp_dir_idx = i_from_pd_to_id_2.bp_dir_idx;
      n.fp_rm = fp_rm_direct_2;
      n.immediate_u_type = immediate_u_type_2;
      n.immediate_s_type = immediate_s_type_2;
      n.immediate_i_type = immediate_i_type_2;
      n.insn_bits = insn_bits_2;
    end
    id_next_2_for = n;
  endfunction
  assign id_next_2 = id_next_2_for(id_advance);
  assign o_from_id_to_ex_next_go_2 = id_next_2_for(1'b1);
  assign o_from_id_to_ex_next_hold_2 = id_next_2_for(1'b0);
`ifndef SYNTHESIS
  logic o_from_id_to_ex_next_2_checks_armed = 1'b0;
  riscv_pkg::from_id_to_ex_t o_from_id_to_ex_next_2_q;
  always_ff @(posedge i_clk) begin
    o_from_id_to_ex_next_2_q <= o_from_id_to_ex_next_2;
    o_from_id_to_ex_next_2_checks_armed <= 1'b1;
    if (o_from_id_to_ex_next_2_checks_armed && !$isunknown(o_from_id_to_ex_next_2_q)) begin
      p_slot2_next_state_matches_register : assert (o_from_id_to_ex_2 == o_from_id_to_ex_next_2_q);
    end
  end
`endif

endmodule : id_stage
