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

// Check ID's instruction-to-target path and PD's high address candidates.
// The free operand case also checks ID's adders outside the subset of
// B, J and U values that can be encoded together in a single instruction.
module decode_targets_formal (
    input logic [31:0] word,
    input logic [63:0] pc,
    input logic [63:0] prediction,
    input logic jal,
    input logic fault,
    input logic fault_hi,
    input logic free_operands,
    input logic [63:0] operand_b,
    input logic [63:0] operand_j,
    input logic [63:0] operand_u
);
  logic [63:0] imm_i, imm_s, imm_b, imm_u, imm_j;
  logic [63:0] branch, jump, relative;
  logic prediction_match;
  logic [50:0] plus_one, minus_one;

  immediate_decoder decode (
      .i_instruction(word),
      .o_immediate_i_type(imm_i),
      .o_immediate_s_type(imm_s),
      .o_immediate_b_type(imm_b),
      .o_immediate_u_type(imm_u),
      .o_immediate_j_type(imm_j)
  );

  branch_target_precompute targets (
      .i_program_counter(pc),
      .i_immediate_b_type(free_operands ? operand_b : imm_b),
      .i_immediate_j_type(free_operands ? operand_j : imm_j),
      .i_immediate_u_type(free_operands ? operand_u : imm_u),
      .i_btb_predicted_target(prediction),
      .i_is_jal(jal),
      .i_is_fetch_fault(fault),
      .i_is_fetch_fault_hi(fault_hi),
      .o_branch_target_precomputed(branch),
      .o_jal_target_precomputed(jump),
      .o_pc_relative_precomputed(relative),
      .o_btb_correct_non_jalr(prediction_match)
  );

  pd_target_high_precompute high (
      .i_pc_high(pc[63:13]),
      .o_pc_high_plus_one(plus_one),
      .o_pc_high_minus_one(minus_one)
  );

  // Extract signed fields from the raw instruction, then scale the
  // halfword and page displacements to bytes after widening.
  wire [63:0] ref_i = 64'($signed(word[31:20]));
  wire [63:0] ref_s = 64'($signed({word[31:25], word[11:7]}));
  wire [63:0] ref_b = 64'($signed({word[31], word[7], word[30:25], word[11:8]})) << 1;
  wire [63:0] ref_j = 64'($signed({word[31], word[19:12], word[20], word[30:21]})) << 1;
  wire [63:0] ref_u = 64'($signed(word[31:12])) << 12;
  wire [63:0] ref_branch = pc + (free_operands ? operand_b : ref_b);
  wire [63:0] ref_jump = pc + (free_operands ? operand_j : ref_j);
  wire [63:0] auipc = pc + (free_operands ? operand_u : ref_u);
  wire [63:0] fault_address = fault_hi ? pc + 64'd2 : pc;
  wire [63:0] next_region = pc + 64'd8192;
  wire [63:0] prev_region = pc - 64'd8192;

  always_comb begin
    p_i : assert (imm_i == ref_i);
    p_s : assert (imm_s == ref_s);
    p_b : assert (imm_b == ref_b && !imm_b[0]);
    p_j : assert (imm_j == ref_j && !imm_j[0]);
    p_u : assert (imm_u == ref_u);
    p_branch : assert (branch == ref_branch);
    p_jump : assert (jump == ref_jump);
    p_relative : assert (relative == (fault ? fault_address : auipc));
    p_match : assert (prediction_match == (prediction == (jal ? ref_jump : ref_branch)));
    p_plus : assert (plus_one == next_region[63:13]);
    p_minus : assert (minus_one == prev_region[63:13]);

    if (!free_operands) begin
      c_negative :
      cover (word == 32'h8000_0000 && imm_i[63] && imm_s[63] && imm_u[63] &&
                          imm_b == -64'd4096 && imm_j == -64'd1048576);
      c_carry :
      cover (!fault && !jal && pc == 64'hffff_ffff_ffff_fffe &&
                       imm_b == 2 && branch == 0 && plus_one == 0 && prediction_match);
      c_borrow :
      cover (!fault && !jal && pc == 0 && imm_b == -64'd2 &&
                        branch == 64'hffff_ffff_ffff_fffe && (&minus_one) && prediction_match);
      c_jump_wrap :
      cover (!fault && jal && pc == 64'hffff_ffff_ffff_fffe &&
                           imm_j == 2 && jump == 0 && prediction_match);
      c_jump_negative :
      cover (!fault && jal && pc == 0 && imm_j == -64'd2 &&
                               jump == 64'hffff_ffff_ffff_fffe && prediction_match);
      // Compare against the other candidate for the misses. A stuck
      // selector cannot satisfy both the match and mismatch checks.
      if (fault && ref_branch != ref_jump) begin
        c_low_hit : cover (!fault_hi && !jal && prediction == ref_branch && prediction_match);
        c_low_miss : cover (!fault_hi && jal && prediction == ref_branch && !prediction_match);
        c_high_hit :
        cover (fault_hi && jal && prediction == ref_jump && prediction_match &&
                            pc == 64'hffff_ffff_ffff_fffe && relative == 0);
        c_high_miss : cover (fault_hi && !jal && prediction == ref_jump && !prediction_match);
      end
    end
  end
endmodule
