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

// Compare the consuming ROB pins, including the distinction between a
// concurrent launch and a redirect already active at the retiring head.
module w3_flush_parent (
    input logic i_clk,
    input logic live,
    input logic accept,
    input logic [63:0] i_instr,
    input logic [riscv_pkg::ImemFetchSidebandWidth-1:0] i_instr_sideband,
    input logic raw,
    input logic launch,
    input logic active,
    input logic backend,
    input logic pending,
    input logic partial,
    input logic full,
    input logic after_head,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] head,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] issued,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] delayed
);
  logic retired, race;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] retired_tag;
  always @(posedge i_clk) begin
    retired <= live && raw;
    race <= live && raw && launch;
    retired_tag <= head;
    if (live) begin
      if (accept)
        a_coherent_window :
        assume (i_instr_sideband == {riscv_pkg::imem_make_sideband(
            i_instr[63:32]
        ), riscv_pkg::imem_make_sideband(
            i_instr[31:0]
        )});
      p_exclude_active : assert (!(active && raw));
      p_exclude_pending : assert (!(backend && pending));
      p_after_head : assert (after_head == retired);
      p_partial : assert (partial == (!full && (backend || retired)));
      if (!full && retired) p_head_tag : assert (issued == retired_tag);
      if (!full && backend) p_early_tag : assert (issued == delayed);
      if (race) p_race : assert (pending && !active);
      c_early_tag : cover (!full && backend);
      c_head_tag : cover (!full && retired);
      c_race : cover (!full && race);
    end
  end
endmodule

bind cpu_ooo w3_flush_parent rob_checks (
    .i_clk,
    .live(fv_started && !rst_self),
    .accept(if_stage_inst.f1_accept || if_stage_inst.f1_collapsed_accept),
    .i_instr,
    .i_instr_sideband,
    .raw(u_tomasulo.u_rob.o_commit_misprediction_raw),
    .launch(early_mispredict_fire),
    .active(early_mispredict_active),
    .backend(early_backend_recovery_pending),
    .pending(mispredict_recovery_pending),
    .partial(u_tomasulo.u_rob.i_flush_en),
    .full(u_tomasulo.u_rob.i_flush_all),
    .after_head(u_tomasulo.u_rob.i_flush_after_head_commit),
    .head(u_tomasulo.u_rob.o_head_tag),
    .issued(u_tomasulo.u_rob.i_flush_tag),
    .delayed(early_backend_flush_tag)
);
