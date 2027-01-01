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

// Keep direct producer and pop controls for the FIFO scoreboard. In coupled
// mode the validity tracker supplies the producer enable and a real ROB
// allocation from dispatch pops the queue, including on the empty bypass.
module decoded_bundle_queue_tb #(
    parameter int unsigned DEPTH = 4,
    parameter int unsigned WIDTH = 32,
    parameter int unsigned SHADOW_WIDTH = 12,
    parameter bit SPLIT_SHADOW_STALL = 1'b0,
    parameter int unsigned STALL_LATE_COPIES = 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_flush,
    input logic i_advance,
    input logic i_valid,
    input logic [WIDTH-1:0] i_packet,
    input logic [SHADOW_WIDTH-1:0] i_shadow,
    input logic [SHADOW_WIDTH-1:0] i_shadow_next,
    input logic [SHADOW_WIDTH-1:0] i_shadow_next_go,
    input logic [SHADOW_WIDTH-1:0] i_shadow_next_hold,
    input logic i_stall_early,
    input logic [STALL_LATE_COPIES-1:0] i_stall_late,
    input logic i_stall_flush,
    input logic i_indirect,
    input logic i_pop,
    input logic i_coupled,
    input logic i_if_valid,
    input logic i_dispatch_ready,
    output logic o_full,
    output logic o_valid,
    output logic [WIDTH-1:0] o_packet,
    output logic [SHADOW_WIDTH-1:0] o_shadow,
    output logic [SHADOW_WIDTH-1:0] o_shadow_next,
    output logic o_indirect_pending,
    output logic o_if_valid,
    output logic o_pd_valid,
    output logic [1:0] o_holdoff,
    output logic [1:0] o_alloc_valid,
    output logic [31:0] o_alloc_pcs
);
  riscv_pkg::pipeline_ctrl_t ctrl;
  riscv_pkg::from_if_to_pd_t fetch;
  riscv_pkg::from_id_to_ex_t head, head_2;
  riscv_pkg::reorder_buffer_alloc_req_t alloc, alloc_2;
  logic dispatch_stall;
  logic checkpoint_valid;
  logic [riscv_pkg::CheckpointIdWidth-1:0] checkpoint_id;

  // Use two 16-bit PC tags for the payload. The shadow carries the two
  // is_real bits and slot 1's unpredicted JALR classification in bits 0..2.
  always_comb begin
    fetch = '0;
    fetch.sel_nop = !i_if_valid;
    head = '0;
    head.program_counter = riscv_pkg::XLEN'(o_packet[15:0]);
    head.is_real = o_shadow[0];
    head.instruction_operation = o_shadow[2] ? riscv_pkg::JALR : riscv_pkg::ADD;
    head.is_jump_and_link_register = o_shadow[2];
    head.is_branch_or_jump = o_shadow[2];
    head.rs_type = riscv_pkg::RS_INT;
    head_2 = '0;
    head_2.program_counter = riscv_pkg::XLEN'(o_packet[31:16]);
    head_2.is_real = o_shadow[1];
    head_2.instruction_operation = riscv_pkg::ADD;
    head_2.rs_type = riscv_pkg::RS_INT;
  end
  assign o_alloc_valid = {alloc_2.alloc_valid, alloc.alloc_valid};
  assign o_alloc_pcs   = {alloc_2.pc[15:0], alloc.pc[15:0]};

  ooo_pipeline_control #(
      .QUEUED_FRONTEND(1'b1)
  ) u_control (
      .i_clk,
      .i_rst,
      .i_rob_alloc_req(alloc),
      .i_rob_alloc_req_2(alloc_2),
      .i_rob_checkpoint_valid(checkpoint_valid),
      .i_rob_checkpoint_id(checkpoint_id),
      .i_checkpoint_in_use('0),
      .i_csr_commit_fire('0),
      .i_rob_commit('0),
      .i_trap_taken('0),
      .i_mret_taken('0),
      .i_trap_target('0),
      .i_dispatch_stall(dispatch_stall),
      .i_frontend_resource_stall(i_stall_early),
      .i_csr_wb_pending('0),
      .i_branch_resolved_correct('0),
      .i_branch_resolved_checkpoint_id('0),
      .i_front_end_indirect_control_flow_pending(o_indirect_pending),
      .i_disable_branch_prediction('0),
      .i_flush_pipeline(i_flush),
      .i_fetch_pa_hold(i_stall_late[0]),
      .o_pipeline_ctrl(ctrl),
      .o_serializing_alloc_fire(),
      .o_csr_in_flight(),
      .o_disable_branch_prediction_ooo(),
      .o_front_end_cf_serialize_stall(),
      .o_stall_q(),
      .o_frontend_stall_without_pa_hold(),
      .o_id_stall_q(),
      .o_replay_after_dispatch_stall_q(),
      .o_replay_after_serialize_stall_q(),
      .o_post_flush_holdoff_q(o_holdoff),
      .o_trap_taken_reg(),
      .o_mret_taken_reg(),
      .o_trap_target_reg(),
      .o_checkpoint_unresolved()
  );

  // cpu_ooo uses the tracker's PD valid bit in queued configurations.
  // Dispatch sees the queue candidate before flush qualification.
  frontend_validity_tracker u_tracker (
      .i_clk,
      .i_rst,
      .i_pipeline_ctrl(ctrl),
      .i_from_if_to_pd(fetch),
      .i_if_has_control_flow('0),
      .i_if_is_indirect('0),
      .i_from_pd_to_id('0),
      .i_from_id_to_ex('0),
      .i_from_id_to_ex_2('0),
      .i_post_flush_holdoff_q(o_holdoff),
      .i_dispatch_flush(i_flush),
      .i_id_stall_q('0),
      .i_replay_after_dispatch_stall_q('0),
      .i_flush_pipeline(i_flush),
      .o_if_valid_q(o_if_valid),
      .o_pd_valid_q(o_pd_valid),
      .o_id_valid_preflush(),
      .o_id_valid_2_preflush(),
      .o_id_valid(),
      .o_id_valid_2(),
      .o_front_end_indirect_control_flow_pending(),
      .o_prediction_fence_branch(),
      .o_prediction_fence_jal(),
      .o_prediction_fence_indirect()
  );

  decoded_bundle_queue #(
      .DEPTH(DEPTH),
      .WIDTH(WIDTH),
      .SHADOW_WIDTH(SHADOW_WIDTH),
      .SPLIT_SHADOW_STALL(SPLIT_SHADOW_STALL),
      .STALL_LATE_COPIES(STALL_LATE_COPIES)
  ) u_queue (
      .i_clk,
      .i_rst,
      .i_flush,
      .i_advance(i_coupled ? !ctrl.stall : i_advance),
      .i_valid(i_coupled ? o_pd_valid && (|i_shadow[1:0]) : i_valid),
      .i_packet,
      .i_shadow,
      .i_shadow_next,
      .i_shadow_next_go,
      .i_shadow_next_hold,
      .i_stall_early,
      .i_stall_late,
      .i_stall_flush,
      .i_indirect(i_coupled ? i_shadow[2] : i_indirect),
      .i_pop(i_coupled ? alloc.alloc_valid : i_pop),
      .o_full,
      .o_valid,
      .o_packet,
      .o_shadow,
      .o_shadow_next,
      .o_indirect_pending
  );

  dispatch #(
      .SLOT2_VALID_FROM_BUNDLE(1'b1)
  ) u_dispatch (
      .i_clk,
      .i_rst_n(!i_rst),
      .i_from_id_to_ex(head),
      .i_vtype_spec('0),
      .i_vec_arith_illegal('0),
      .i_vec_restart_ok('0),
      .i_slot1_rs_select('0),
      .i_vec_lmul_illegal('0),
      .i_vec_restart_forbidden('0),
      .i_vec_vstart_nonzero('0),
      .i_slot2_is_vector('0),
      .i_valid(i_coupled && o_valid),
      .i_from_id_to_ex_2(head_2),
      .i_valid_2(i_coupled && o_valid && head_2.is_real),
      .i_rs1_addr('0),
      .i_rs2_addr('0),
      .i_fp_rs3_addr('0),
      .i_rs1_addr_2('0),
      .i_rs2_addr_2('0),
      .i_fp_rs3_addr_2('0),
      .i_frm_csr('0),
      .o_rob_alloc_req(alloc),
      .i_rob_alloc_resp('{alloc_ready: 1'b1, default: '0}),
      .o_rob_alloc_req_2(alloc_2),
      .i_rob_alloc_resp_2('{alloc_ready: 1'b1, alloc_tag: 1, full: 1'b0}),
      .o_int_src1_addr(),
      .o_int_src2_addr(),
      .o_fp_src1_addr(),
      .o_fp_src2_addr(),
      .o_fp_src3_addr(),
      .i_int_src1('0),
      .i_int_src2('0),
      .i_fp_src1('0),
      .i_fp_src2('0),
      .i_fp_src3('0),
      .o_int_src1_addr_2(),
      .o_int_src2_addr_2(),
      .o_fp_src1_addr_2(),
      .o_fp_src2_addr_2(),
      .o_fp_src3_addr_2(),
      .i_int_src1_2('0),
      .i_int_src2_2('0),
      .i_fp_src1_2('0),
      .i_fp_src2_2('0),
      .i_fp_src3_2('0),
      .i_int_rf_rs1_data('0),
      .i_int_rf_rs2_data('0),
      .i_int_rf_rs1_data_2('0),
      .i_int_rf_rs2_data_2('0),
      .o_rat_alloc_valid(),
      .o_rat_alloc_dest_rf(),
      .o_rat_alloc_dest_reg(),
      .o_rat_alloc_rob_tag(),
      .o_rat_alloc_valid_2(),
      .o_rat_alloc_dest_rf_2(),
      .o_rat_alloc_dest_reg_2(),
      .o_rat_alloc_rob_tag_2(),
      .o_bypass_valid_1(),
      .o_bypass_tag_1(),
      .o_bypass_valid_2(),
      .o_bypass_tag_2(),
      .o_bypass_valid_3(),
      .o_bypass_tag_3(),
      .o_bypass_valid_4(),
      .o_bypass_tag_4(),
      .o_bypass_valid_5(),
      .o_bypass_tag_5(),
      .o_bypass_valid_6(),
      .o_bypass_tag_6(),
      .o_station_bypass_valid(),
      .o_station_bypass_tag(),
      .o_rs_dispatch(),
      .o_int_rs_dispatch(),
      .o_mul_rs_dispatch(),
      .o_mem_rs_dispatch(),
      .o_fp_rs_dispatch(),
      .o_int_rs_dispatch_2(),
      .o_mul_rs_dispatch_2(),
      .o_mem_rs_dispatch_2(),
      .o_fp_rs_dispatch_2(),
      .i_checkpoint_available(1'b1),
      .i_checkpoint_alloc_id('0),
      .o_checkpoint_save(),
      .o_checkpoint_id(),
      .o_checkpoint_branch_tag(),
      .o_checkpoint_save_for_slot2(),
      .o_alloc_has_dest(),
      .o_alloc_has_dest_2(),
      .o_checkpoint_slot2_candidate(),
      .i_ras_tos('0),
      .i_ras_valid_count('0),
      .o_ras_tos(),
      .o_ras_valid_count(),
      .o_ras_top(),
      .o_rob_checkpoint_valid(checkpoint_valid),
      .o_rob_checkpoint_id(checkpoint_id),
      .i_rob_full('0),
      .i_int_rs_full('0),
      .i_mul_rs_full('0),
      .i_mem_rs_full('0),
      .i_fp_rs_full('0),
      .o_queue_pop(),
      .o_dir_fire(),
      .o_ras_fire(),
      .o_vector_fire(),
      .o_rename_fire(),
      .i_lq_full('0),
      .i_sq_full('0),
      .i_rob_full_for_2('0),
      .i_int_rs_full_for_2('0),
      .i_mul_rs_full_for_2('0),
      .i_mem_rs_full_for_2('0),
      .i_fp_rs_full_for_2('0),
      .i_lq_full_for_2('0),
      .i_sq_full_for_2('0),
      .i_flush,
      .i_hold(!i_dispatch_ready),
      .o_status(),
      .o_stall(dispatch_stall)
  );
endmodule
