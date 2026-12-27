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

// Compare two predictions of the same instruction at the execution boundary.
// ID precomputes a direct branch's target comparison from its PC-relative
// target, carried in imm. JALR (including a return) compares the actual target.
module branch_prediction_resolution_formal (
    input riscv_pkg::rs_issue_t i_issue,
    input logic [1:0] i_taken,
    input logic [1:0][riscv_pkg::XLEN-1:0] i_target,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_branch_predicate_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_head_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] i_early_mispredict_tag,
    input logic i_early_mispredict_active,
    input logic i_early_backend_recovery_pending,
    input logic i_mispredict_recovery_pending,
    input logic i_flush_for_trap,
    input logic i_flush_for_mret,
    input logic i_fence_i_flush,
    input logic [riscv_pkg::NumCheckpoints-1:0] i_checkpoint_in_use,
    input logic [riscv_pkg::NumCheckpoints-1:0][riscv_pkg::ReorderBufferTagWidth-1:0]
        i_checkpoint_owner_tag
);

  riscv_pkg::reorder_buffer_branch_update_t update[2];
  logic [1:0] correct;
  // A checkpointed issue names a real checkpoint: the 4-bit ID encodes more
  // than riscv_pkg::NumCheckpoints.
  always_comb begin
    if (i_issue.has_checkpoint)
      assume (i_issue.checkpoint_id < riscv_pkg::CheckpointIdWidth'(riscv_pkg::NumCheckpoints));
  end
  // Trap, return and fence flushes discard every issued branch. Partial
  // recovery preserves strictly older issues and takes priority over the
  // commit-pending indication when both controls are presented.
  // Use tag-width modular distances from the head, including wrap.
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] issue_age, cutoff_age;
  logic partial_recovery, full_flush, checkpoint_live, eligible_issue, expected_valid;
  assign issue_age = i_branch_predicate_tag - i_head_tag;
  assign cutoff_age = i_early_mispredict_tag - i_head_tag;
  assign partial_recovery = i_early_mispredict_active || i_early_backend_recovery_pending;
  assign full_flush = i_flush_for_trap || i_flush_for_mret || i_fence_i_flush;
  assign checkpoint_live = !i_issue.has_checkpoint ||
      (i_checkpoint_in_use[i_issue.checkpoint_id] &&
       i_checkpoint_owner_tag[i_issue.checkpoint_id] == i_branch_predicate_tag);
  assign eligible_issue = i_issue.valid && i_issue.is_branch_class && !i_issue.is_jal &&
                          checkpoint_live;
  assign expected_valid = eligible_issue && !full_flush &&
                          (partial_recovery ? issue_age < cutoff_age :
                                              !i_mispredict_recovery_pending);

  // A shared error in both predictions must not become the reference
  // outcome. Use the predecoded operation and the operands at issue.
  localparam int unsigned Width = riscv_pkg::XLEN;
  localparam logic [Width-1:0] Bias = {1'b1, {(Width - 1) {1'b0}}};
  logic [Width-1:0] a, b, indirect_sum, expected_target;
  logic expected_taken, is_conditional, is_indirect;
  assign a = i_issue.src1_value[Width-1:0];
  assign b = i_issue.src2_value[Width-1:0];
  assign indirect_sum = a + {{(Width - 12) {i_issue.jalr_imm[11]}}, i_issue.jalr_imm};
  assign expected_target = i_issue.is_jalr ? {indirect_sum[Width-1:1], 1'b0} : i_issue.imm;
  assign is_indirect = i_issue.is_jalr && i_issue.branch_op == riscv_pkg::JUMP;
  always_comb begin
    is_conditional = !i_issue.is_jalr;
    case (i_issue.branch_op)
      riscv_pkg::BREQ:  expected_taken = a == b;
      riscv_pkg::BRNE:  expected_taken = a != b;
      riscv_pkg::BRLT:  expected_taken = (a ^ Bias) < (b ^ Bias);
      riscv_pkg::BRGE:  expected_taken = (a ^ Bias) >= (b ^ Bias);
      riscv_pkg::BRLTU: expected_taken = a < b;
      riscv_pkg::BRGEU: expected_taken = a >= b;
      default: begin
        is_conditional = 1'b0;
        expected_taken = is_indirect;
      end
    endcase
  end

  // Prediction independence below transfers these checks to both copies.
  // Keep arbitrary class combinations for the recovery checks.
  always_comb begin
    if (expected_valid) begin
      p_issue_identity : assert (update[0].tag == i_issue.rob_tag);
      p_issue_target : assert (update[0].target == expected_target);
      if (is_conditional || is_indirect) begin
        p_issue_direction : assert (update[0].taken == expected_taken);
      end
    end
  end

  for (genvar p = 0; p < 2; p++) begin : gen_prediction
    riscv_pkg::rs_issue_t issue;
    always_comb begin
      issue = i_issue;
      issue.predicted_taken = i_taken[p];
      issue.predicted_target = i_target[p];
      issue.predicted_target_ok = (i_issue.imm == i_target[p]);
    end
    branch_resolution u_resolve (
        .i_rs_issue_int(issue),
        .i_branch_predicate_tag,
        .i_head_tag,
        .i_early_mispredict_tag,
        .i_early_mispredict_active,
        .i_early_backend_recovery_pending,
        .i_mispredict_recovery_pending,
        .i_flush_for_trap,
        .i_flush_for_mret,
        .i_fence_i_flush,
        .i_checkpoint_in_use,
        .i_checkpoint_owner_tag,
        .o_branch_update(update[p]),
        .o_branch_resolved_correct(correct[p]),
        .o_is_jalr_issue(),
        .o_branch_taken_resolved(),
        .o_branch_target_resolved()
    );
    logic missed;
    assign missed = (i_taken[p] != update[p].taken) ||
                    (update[p].taken && i_target[p] != update[p].target);
    always_comb begin
      p_wrong_direction_or_taken_target_recovers :
      assert (update[p].mispredicted == (update[p].valid && missed));
      p_correct_resolution : assert (correct[p] == (update[p].valid && !update[p].mispredicted));
      p_only_surviving_issues_update : assert (update[p].valid == expected_valid);
    end
  end
  always_comb begin
    p_prediction_independent_resolution :
    assert ({update[0].valid, update[0].tag, update[0].taken, update[0].target} ==
            {update[1].valid, update[1].tag, update[1].taken, update[1].target});
    // Witness the predecode and tag copies of real, uncompressed operations.
    // A comparison with a stray JALR flag cannot satisfy the target cover.
    if (i_issue.rob_tag == i_branch_predicate_tag && !i_issue.is_compressed &&
        !i_issue.pc[0] && !i_target[0][0] && !i_target[1][0]) begin
      c_indirect_target :
      cover (correct[0] && update[1].mispredicted && is_indirect && i_issue.op == riscv_pkg::JALR &&
             i_issue.imm == i_issue.link_addr && i_issue.link_addr == i_issue.pc + 4 &&
             (&i_taken) && i_target[0] == expected_target && i_target[1] != expected_target);
      if (is_conditional && i_issue.op == riscv_pkg::BLTU &&
          i_issue.branch_op == riscv_pkg::BRLTU && i_issue.imm == i_issue.pc + 8 &&
          a[Width-1] != b[Width-1]) begin
        c_taken :
        cover (correct[0] && update[1].mispredicted && i_taken == 2'b01 && expected_taken);
        c_fall_through :
        cover (correct[0] && update[1].mispredicted && i_taken == 2'b10 && !expected_taken);
        c_unused_targets : cover ((&correct) && i_taken == 2'b00 && i_target[0] != i_target[1]);
        // The head immediately precedes a cutoff at zero. Exercise both
        // sides of the strict age test with a live checkpoint.
        if (eligible_issue && i_issue.has_checkpoint && !full_flush && partial_recovery &&
            (&i_head_tag) && i_early_mispredict_tag == '0) begin
          c_older_survives :
          cover (i_mispredict_recovery_pending && i_issue.rob_tag == i_head_tag && update[0].valid);
          c_cutoff_discarded :
          cover (!i_mispredict_recovery_pending && i_issue.rob_tag == '0 && !update[0].valid);
        end
      end
    end
  end

endmodule : branch_prediction_resolution_formal
