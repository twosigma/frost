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

// The issue and response interfaces are free in the proof. Track a first
// request and its matching response separately for the coverage goals.
module tomasulo_translation_formal (
    input logic i_clk,
    input logic head_tags_match,
    input logic i_rst_n,
    input logic i_translation_active,
    input logic accepted,
    input logic [riscv_pkg::Sv39VpnBits-1:0] o_walk_vpn,
    input logic i_walk_resp_valid,
    input riscv_pkg::ptw_resp_t i_walk_resp,
    input logic match_s1,
    killed,
    flush_all,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] request_tag,
    input logic dmmu_out_valid,
    input logic dmmu_out_needs_sq,
    input logic dmmu_out_is_sc,
    input logic dmmu_out_is_mmio,
    input logic [riscv_pkg::ReorderBufferTagWidth-1:0] dmmu_out_tag,
    input logic [63:0] dmmu_out_store_data,
    input logic [63:0] dmmu_out_addr,
    input riscv_pkg::data_fault_kind_e dmmu_out_fault,
    input logic dmmu_out_sq_capture_valid,
    input logic store_issue_fire,
    input riscv_pkg::fu_complete_t failed,
    input riscv_pkg::sq_addr_update_t addr,
    input riscv_pkg::sq_data_update_t data,
    input riscv_pkg::lq_addr_update_t load
);
  logic started = 0;
  wire store = dmmu_out_valid && dmmu_out_needs_sq;
  wire ok = dmmu_out_fault == riscv_pkg::DFAULT_NONE;
  wire page = dmmu_out_fault == riscv_pkg::DFAULT_PAGE;
  wire fault = store && !ok;
  wire [riscv_pkg::ExcCauseWidth-1:0] cause = page ? riscv_pkg::ExcCauseWidth'(15) :
      (dmmu_out_fault == riscv_pkg::DFAULT_ACCESS ? riscv_pkg::ExcCauseWidth'(7) :
                                                   riscv_pkg::ExcCauseWidth'(6));
  logic cold, pending, reply, dropped;
  logic [riscv_pkg::ReorderBufferTagWidth-1:0] tag;
  logic [riscv_pkg::Sv39VpnBits-1:0] vpn;
  wire clean = i_walk_resp_valid && i_walk_resp.vpn == vpn && i_walk_resp.level == 0 &&
               i_walk_resp.pbmt == 0 && i_walk_resp.fault_kind != riscv_pkg::DFAULT_MISALIGN;
  always_ff @(posedge i_clk) begin
    if (!started) assume (!i_rst_n);
    // The ROB is free here. rob_occupancy proves its head tag copies.
    if (started) assume (head_tags_match);
    started <= 1;
    if (!i_rst_n) begin
      cold <= 1;
      pending <= 0;
      reply <= 0;
      dropped <= 0;
    end else begin
      cold <= cold && !i_walk_resp_valid && !accepted;
      pending <= cold && accepted && !i_walk_resp_valid && i_translation_active && !killed;
      if (accepted) begin
        vpn <= o_walk_vpn;
        tag <= request_tag;
      end
      reply   <= pending && clean && match_s1 && !killed && i_translation_active && !accepted;
      dropped <= pending && !i_walk_resp_valid && flush_all;
    end
    if (started && i_rst_n && i_translation_active) begin
      p_store : assert ({addr.valid, data.valid} == {2{store && ok}});
      p_issue : assert (store_issue_fire == (store && ok && !dmmu_out_is_sc));
      p_fault : assert (failed.valid == fault);
      if (store && ok) begin
        p_address :
        assert (addr.rob_tag == dmmu_out_tag && addr.address == dmmu_out_addr &&
            addr.is_mmio == dmmu_out_is_mmio);
        p_data : assert (data.rob_tag == dmmu_out_tag && data.data == dmmu_out_store_data);
      end
      if (fault) begin
        p_cause : assert (failed.exception && failed.exc_cause == cause);
        p_trap : assert (failed.tag == dmmu_out_tag && failed.value[63:0] == dmmu_out_addr);
      end
      if (dmmu_out_valid && !dmmu_out_needs_sq)
        p_load :
        assert (load.valid && load.rob_tag == dmmu_out_tag &&
                         load.address == dmmu_out_addr &&
                   load.is_mmio == dmmu_out_is_mmio && load.fault_kind == dmmu_out_fault);
      if (reply && dmmu_out_valid && tag == dmmu_out_tag) begin
        c_store : cover (store && ok && store_issue_fire);
        c_sc : cover (store && ok && dmmu_out_is_sc && addr.valid);
        c_load : cover (!store && ok && load.valid);
        c_store_page : cover (store && page && failed.valid);
        c_load_page : cover (!store && page && load.valid);
        c_access : cover (store && dmmu_out_fault == riscv_pkg::DFAULT_ACCESS);
      end
      c_killed : cover (reply && dmmu_out_sq_capture_valid && !dmmu_out_valid && !data.valid);
      c_late : cover (dropped && clean && !dmmu_out_valid);
    end
  end
endmodule

bind tomasulo_wrapper tomasulo_translation_formal transfer (
    .i_clk,
    .head_tags_match(head_tags == {HeadTagCopies{head_tag}}),
    .i_rst_n,
    .i_translation_active,
    .accepted(o_walk_req_valid && i_walk_req_ready),
    .o_walk_vpn,
    .i_walk_resp_valid,
    .i_walk_resp,
    .match_s1(u_dmmu.walk_resp_for_s1),
    .killed(u_dmmu.s1_killed),
    .flush_all(speculative_flush_all),
    .request_tag(u_dmmu.s1_q.tag),
    .dmmu_out_valid,
    .dmmu_out_needs_sq,
    .dmmu_out_is_sc,
    .dmmu_out_is_mmio,
    .dmmu_out_tag,
    .dmmu_out_store_data,
    .dmmu_out_addr,
    .dmmu_out_fault,
    .dmmu_out_sq_capture_valid,
    .store_issue_fire,
    .failed(store_misalign_fu_complete),
    .addr(sq_addr_update),
    .data(sq_data_update),
    .load(lq_addr_update_final)
);
