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

// This boundary is the selected CPU fetch window, after the provider mux.
// Constrain metadata only when IF consumes the matching words. No premise
// mentions an opcode, the decoded legality decision or a checkpoint.
module w3_fetch_contract (
    input logic i_clk,
    input logic live,
    input logic accept,
    input logic [63:0] i_instr,
    input logic [riscv_pkg::ImemFetchSidebandWidth-1:0] i_instr_sideband,
    input riscv_pkg::from_id_to_ex_t first,
    input riscv_pkg::from_id_to_ex_t second,
    input logic take1,
    input logic take2,
    input logic jal_launch,
    input logic jal_launch_slot2,
    input logic checkpoint_save,
    input logic checkpoint_save_for_slot2,
    input logic checkpoint_restore,
    input logic restore_live,
    input logic flush_all,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] restore_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] owner_tag,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag2
);
  logic track;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] saved_tag;
  wire bad1 = take1 && first.is_compressed && first.is_illegal_instruction;
  wire bad2 = take2 && second.is_compressed && second.is_illegal_instruction;
  wire launch2 = jal_launch && jal_launch_slot2;
  always @(posedge i_clk) begin
    if (!live) track <= 0;
    else begin
      if (accept)
        a_coherent_window :
        assume (i_instr_sideband == {riscv_pkg::imem_make_sideband(
            i_instr[63:32]
        ), riscv_pkg::imem_make_sideband(
            i_instr[31:0]
        )});

      if (bad1)
        p_killed_first :
        assert (!first.is_jump_and_link && !(jal_launch && !jal_launch_slot2) &&
                !(checkpoint_save && !checkpoint_save_for_slot2));
      if (bad2)
        p_killed_second :
        assert (!second.is_jump_and_link && !launch2 &&
                !(checkpoint_save && checkpoint_save_for_slot2));
      if (checkpoint_restore) begin
        p_live : assert (restore_live);
        p_owner : assert (owner_tag == restore_tag);
      end

      if (flush_all || checkpoint_restore) track <= 0;
      else if (take2 && launch2 && checkpoint_save && checkpoint_save_for_slot2 &&
               !second.is_illegal_instruction) begin
        track <= 1;
        saved_tag <= tag2;
      end
      c_accept : cover (accept);
      c_illegal_first : cover (bad1);
      c_illegal_second : cover (bad2);
      // The reserved C.JR x0 can retain its raw JALR bit even though ID
      // kills the branch class. Observe that distinction without masking it.
      c_reserved :
      cover (bad1 && first.insn_bits == 32'h8002 &&
                          first.is_jump_and_link_register && !first.is_branch_or_jump);
      c_legal_jump : cover (take2 && launch2 && !second.is_illegal_instruction);
      c_jump_restore : cover (track && checkpoint_restore && restore_tag == saved_tag);
    end
  end
endmodule

bind cpu_ooo w3_fetch_contract fetch_checks (
    .i_clk,
    .live(fv_started && !rst_self),
    .accept(if_stage_inst.f1_accept || if_stage_inst.f1_collapsed_accept),
    .i_instr,
    .i_instr_sideband,
    .first(from_id_to_ex),
    .second(from_id_to_ex_2),
    .take1(rob_alloc_req.alloc_valid && rob_alloc_resp.alloc_ready),
    .take2(rob_alloc_req_2.alloc_valid && rob_alloc_resp_2.alloc_ready),
    .jal_launch,
    .jal_launch_slot2,
    .checkpoint_save,
    .checkpoint_save_for_slot2,
    .checkpoint_restore,
    .restore_live(checkpoint_in_use[checkpoint_restore_id]),
    .flush_all,
    .restore_tag(mispredict_recovery_pending ? mispredict_commit_q.tag : early_mispredict_tag),
    .owner_tag(checkpoint_owner_tag[checkpoint_restore_id]),
    .tag2(rob_alloc_resp_2.alloc_tag)
);
