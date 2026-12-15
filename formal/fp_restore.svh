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

// Recognize the sequence without restricting the dispatch stream.
logic [2:0] phase;
logic [5:0] prefix_count;
logic [riscv_pkg::CheckpointIdWidth-1:0] saved;
wire fp_dest = rob_alloc_req.dest_valid && rob_alloc_req.dest_rf;
wire fmadd_wait = fp_rs_dispatch.valid && fp_rs_dispatch.op == riscv_pkg::FMADD_D &&
    !fp_rs_dispatch.src1_ready && fp_dest;
wire consumer = fmadd_wait && fp_rs_dispatch.src1_tag == 1 && fp_rs_dispatch.src2_ready &&
    fp_rs_dispatch.src3_ready && rob_alloc_req.dest_reg == 10;
wire restored = early_mispredict_active && early_mispredict_tag == 3 &&
    checkpoint_restore && checkpoint_restore_id == saved && head_tag > 4;
wire [31:0] waking = u_tomasulo.u_fp_rs.gen_forward_source_checks.consumers;
always_ff @(posedge i_clk) begin
  if (i_rst) begin
    phase <= 0;
    prefix_count <= 0;
  end else begin
    if (prefix_count < 31) prefix_count <= prefix_count + 6'(alloc_a) + 6'(alloc_b);
    if (phase < 6 && (flush_all || flush_en || (checkpoint_restore && !(phase == 5 && restored))))
      phase <= 0;
    else if ((phase == 4 || phase == 5) &&
        ((alloc_a && (rob_alloc_resp.alloc_tag <= 4 || rob_alloc_resp.alloc_tag == 31)) ||
         (alloc_b && (rob_alloc_resp_2.alloc_tag <= 4 || rob_alloc_resp_2.alloc_tag == 31))))
      phase <= 0;
    else
      case (phase)
        0:
        if (prefix_count >= 31 && alloc_a && alloc_b && rob_alloc_resp.alloc_tag == 31 &&
          rob_alloc_resp_2.alloc_tag == 0 && mem_rs_dispatch_2.valid &&
          mem_rs_dispatch_2.op == riscv_pkg::LOAD_FP && rob_alloc_req_2.dest_valid &&
          rob_alloc_req_2.dest_rf && rob_alloc_req_2.dest_reg == 8)
          phase <= 1;
        1:
        if (alloc_a || alloc_b)
          phase <= alloc_a && !alloc_b && rob_alloc_resp.alloc_tag == 1 &&
          fmadd_wait && fp_rs_dispatch.src1_tag == 0 && rob_alloc_req.dest_reg == 9 ? 2 : 0;
        2:
        if (alloc_a || alloc_b) begin
          saved <= checkpoint_id;
          phase <= alloc_a && alloc_b && rob_alloc_resp.alloc_tag == 2 &&
            rob_alloc_resp_2.alloc_tag == 3 && consumer && rob_alloc_req_2.is_branch &&
                !rob_alloc_req_2.is_jal && !rob_alloc_req_2.is_jalr &&
            checkpoint_save && checkpoint_save_for_slot2 && checkpoint_branch_tag == 3 ? 3 : 0;
        end
        3:
        if (alloc_a || alloc_b)
          phase <= alloc_a && rob_alloc_resp.alloc_tag == 4 && consumer ? 4 : 0;
        4:
        if (u_tomasulo.fp_fwd_wake_valid && u_tomasulo.fp_fwd_wake_tag == 1 &&
          waking[2] && waking[4])
          phase <= 5;
        5: if (restored) phase <= 6;
        6: phase <= 7;
        default: phase <= 0;
      endcase
  end
end
always_ff @(posedge i_clk)
  if (!i_rst) begin
    c_two_forwarded : cover (phase == 5);
    c_restore_split : cover (phase == 6);
    if (phase == 6 && !flush_all) begin
      p_boundary : assert (flush_en && flush_tag == 3);
      p_restored :
      assert (u_tomasulo.u_rat.fp_rat_valid[10] && u_tomasulo.u_rat.fp_rat_tag[10] == 2);
    end
    if (phase == 7 && !$past(flush_all)) begin
      p_split : assert (u_tomasulo.rob_entry_valid[2] && !u_tomasulo.rob_entry_valid[4]);
    end
  end
