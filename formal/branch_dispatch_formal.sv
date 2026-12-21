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

// Dispatch boundary shared by the recovery and FTQ checks. The decoded queue
// offers independent scalar classes in both lanes. Leave both branch candidates
// possible and let dispatch enforce bundle admission. Other resource stalls
// can be expressed by withholding the offer.
module branch_dispatch_formal #(
    localparam int unsigned TagBits = riscv_pkg::ReorderBufferTagWidth,
    localparam int unsigned IdBits  = riscv_pkg::CheckpointIdWidth
) (
    input logic i_clk,
    input logic i_rst,
    input logic [1:0] i_valid,
    input logic [1:0][1:0] i_class,
    input logic [TagBits-1:0] i_tail,
    input logic [TagBits:0] i_count,
    input logic i_flush,
    input logic i_hold,
    input logic i_kill,
    input logic i_checkpoint_available,
    input logic [IdBits-1:0] i_checkpoint_alloc_id,
    output riscv_pkg::reorder_buffer_alloc_req_t [1:0] o_req,
    output logic [1:0] o_rename,
    output logic [1:0] o_has_dest,
    output logic o_save,
    output logic [IdBits-1:0] o_id,
    output logic o_save_second,
    output logic o_second_candidate,
    output logic [TagBits-1:0] o_branch_tag,
    output logic o_rob_save,
    output logic [IdBits-1:0] o_rob_id
);
  localparam int unsigned Depth = riscv_pkg::ReorderBufferDepth;
  localparam logic [1:0] Other = 0, Cond = 1, Jalr = 2, Jal = 3;

  riscv_pkg::from_id_to_ex_t [1:0] packet;
  riscv_pkg::reorder_buffer_alloc_resp_t [1:0] resp;
  riscv_pkg::reorder_buffer_alloc_req_t [1:0] req;
  logic [1:0] rename_raw;
  logic save_raw, save_second_raw, rob_save_raw;
  for (genvar s = 0; s < 2; s++) begin : g_slot
    always_comb begin
      packet[s] = '0;
      packet[s].is_real = i_valid[s];
      packet[s].is_branch_or_jump = i_class[s] != Other;
      packet[s].is_jump_and_link = i_class[s] == Jal;
      packet[s].is_jump_and_link_register = i_class[s] == Jalr;
      packet[s].has_int_dest = i_class[s] != Cond;
      packet[s].instruction.dest_reg = 5'(s + 1);
      resp[s] = '0;
      resp[s].alloc_tag = i_tail + TagBits'(s);
      resp[s].alloc_ready = !i_kill && i_count < Depth - s;
      o_req[s] = req[s];
      o_req[s].alloc_valid = req[s].alloc_valid && !i_kill;
    end
  end

  dispatch #(
      .SLOT2_VALID_FROM_BUNDLE(riscv_pkg::DecodedQueueDepth > 0),
      .QUEUED_RESTART_CHECK(riscv_pkg::DecodedQueueDepth > 0),
      .RAW_INT_RF_VALUES(1'b1)
  ) u_dispatch (
      .i_clk,
      .i_rst_n(!i_rst),
      .i_from_id_to_ex(packet[0]),
      .i_from_id_to_ex_2(packet[1]),
      .i_valid(i_valid[0]),
      .i_valid_2(&i_valid),
      .i_rs1_addr('0),
      .i_rs2_addr('0),
      .i_fp_rs3_addr('0),
      .i_rs1_addr_2('0),
      .i_rs2_addr_2('0),
      .i_fp_rs3_addr_2('0),
      .i_frm_csr('0),
      .i_int_src1('0),
      .i_int_src2('0),
      .i_fp_src1('0),
      .i_fp_src2('0),
      .i_fp_src3('0),
      .i_int_src1_2('0),
      .i_int_src2_2('0),
      .i_fp_src1_2('0),
      .i_fp_src2_2('0),
      .i_fp_src3_2('0),
      .i_int_rf_rs1_data('0),
      .i_int_rf_rs2_data('0),
      .i_int_rf_rs1_data_2('0),
      .i_int_rf_rs2_data_2('0),
      .i_rob_alloc_resp(resp[0]),
      .i_rob_alloc_resp_2(resp[1]),
      .o_rob_alloc_req(req[0]),
      .o_rob_alloc_req_2(req[1]),
      .o_rat_alloc_valid(rename_raw[0]),
      .o_rat_alloc_valid_2(rename_raw[1]),
      .i_checkpoint_available,
      .i_checkpoint_alloc_id,
      .o_checkpoint_save(save_raw),
      .o_checkpoint_id(o_id),
      .o_checkpoint_branch_tag(o_branch_tag),
      .o_checkpoint_save_for_slot2(save_second_raw),
      .o_alloc_has_dest(o_has_dest[0]),
      .o_alloc_has_dest_2(o_has_dest[1]),
      .o_checkpoint_slot2_candidate(o_second_candidate),
      .i_ras_tos('0),
      .i_ras_valid_count('0),
      .o_rob_checkpoint_valid(rob_save_raw),
      .o_rob_checkpoint_id(o_rob_id),
      .i_rob_full(i_count == Depth),
      .i_rob_full_for_2(i_count >= Depth - 1),
      .i_int_rs_full('0),
      .i_mul_rs_full('0),
      .i_mem_rs_full('0),
      .i_fp_rs_full('0),
      .i_lq_full('0),
      .i_sq_full('0),
      .i_int_rs_full_for_2('0),
      .i_mul_rs_full_for_2('0),
      .i_mem_rs_full_for_2('0),
      .i_fp_rs_full_for_2('0),
      .i_lq_full_for_2('0),
      .i_sq_full_for_2('0),
      .i_flush,
      .i_hold
  );

  // cpu_ooo gates both allocation requests, both RAT writes, and both
  // checkpoint consumers with full_flush_side_effect_kill.
  assign o_rename = rename_raw & {2{!i_kill}};
  assign o_save = save_raw && !i_kill;
  assign o_save_second = save_second_raw && !i_kill;
  assign o_rob_save = rob_save_raw && !i_kill;
endmodule
