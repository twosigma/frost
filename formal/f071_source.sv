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
// Serialized dispatch into the actual scalar backend. Gaps and load latency
// can align JALR resolution with both higher-priority completions.
module f071_source (
    input logic clk
);
  import riscv_pkg::*;
  (* anyconst *) logic [5:0] again;
  (* anyseq *) logic enable, return_memory_bmc;
  logic [5:0] cycle = 0;
  always_ff @(posedge clk) cycle <= cycle + 1;
  wire rst_n = cycle != 0 && cycle != again;
  logic [2:0] step;
  logic [5:0] count;
  logic [4:0] head, predicate;
  logic mem_full, lq_full, mul_full, int_full, available, resolved;
  logic [CheckpointIdWidth-1:0] cid;
  logic [NumCheckpoints-1:0] in_use;
  logic [NumCheckpoints-1:0][ReorderBufferTagWidth-1:0] owner;
  reorder_buffer_alloc_req_t alloc;
  reorder_buffer_alloc_resp_t resp;
  rs_dispatch_t packet, mem, mul, integer_packet, fp;
  rs_issue_t issued;
  reorder_buffer_branch_update_t branch_upd;
  wire fire = rst_n && enable && resp.alloc_ready && count < 32 &&
      ((step == 0 && !mem_full && !lq_full) || (step == 1 && !mul_full) ||
       (step == 2 && !int_full && available) || step == 3);
  wire save = fire && step == 2;
  always_ff @(posedge clk) begin
    if (!rst_n) begin
      step   <= 0;
      in_use <= 0;
      owner  <= 0;
    end else begin
      if (fire) step <= step + 1;
      if (resolved) in_use[issued.checkpoint_id] <= 0;
      if (save) begin
        in_use[cid] <= 1;
        owner[cid]  <= resp.alloc_tag;
      end
    end
  end
  always_comb begin
    alloc = '0;
    alloc.alloc_valid = fire;
    alloc.pc = step == 3 ? 'h9000 : 'h8000 + XLEN'(step) * 4;
    alloc.link_addr = alloc.pc + 4;
    alloc.rs_type = step == 0 ? RS_MEM : step == 1 ? RS_MUL : step == 2 ? RS_INT : RS_NONE;
    alloc.dest_valid = step < 3;
    alloc.dest_reg = step == 0 ? 3 : step == 1 ? 4 : step == 2 ? 1 : 0;
    alloc.is_branch = step == 2;
    alloc.is_call = step == 2;
    alloc.is_jalr = step == 2;
    alloc.predicted_taken = step == 2;
    alloc.predicted_target = 'h9000;
    alloc.is_wfi = step == 3;
    case (step)
      0: alloc.insn_bits = 32'h00013183;
      1: alloc.insn_bits = 32'h02730233;
      2: alloc.insn_bits = 32'h000400e7;
      default: alloc.insn_bits = 32'h10500073;
    endcase
    packet = '0;
    packet.pc = alloc.pc;
    packet.link_addr = alloc.link_addr;
    packet.rob_tag = resp.alloc_tag;
    packet.rs_type = alloc.rs_type;
    packet.op = step == 0 ? LOAD : step == 1 ? MUL : JALR;
    packet.src1_ready = 1;
    packet.src2_ready = 1;
    packet.src3_ready = 1;
    packet.src1_value = step == 0 ? FLEN'(DdrBase) : step == 1 ? 3 : 'h9000;
    packet.src2_value = step == 1 ? 5 : 0;
    packet.use_imm = step != 1;
    packet.imm = step == 2 ? 'h800c : 0;
    packet.mem_size = MEM_SIZE_DOUBLE;
    packet.mem_signed = step == 0;
    packet.has_checkpoint = step == 2;
    packet.predicted_target_ok = step == 2;
    packet.mem_needs_lq = step == 0;
    packet.is_call = step == 2;
    packet.checkpoint_id = cid;
    packet.predicted_taken = step == 2;
    packet.predicted_target = 'h9000;
    mem = packet;
    mul = packet;
    integer_packet = packet;
    fp = packet;
    mem.valid = fire && step == 0;
    mul.valid = fire && step == 1;
    integer_packet.valid = fire && step == 2;
  end
  branch_resolution branch (
      .i_rs_issue_int(issued),
      .i_branch_predicate_tag(predicate),
      .i_head_tag(head),
      .i_early_mispredict_tag('0),
      .i_early_mispredict_active('0),
      .i_early_backend_recovery_pending('0),
      .i_mispredict_recovery_pending('0),
      .i_flush_for_trap('0),
      .i_flush_for_mret('0),
      .i_fence_i_flush('0),
      .i_checkpoint_in_use(in_use),
      .i_checkpoint_owner_tag(owner),
      .o_branch_update(branch_upd),
      .o_branch_resolved_correct(resolved),
      .o_is_jalr_issue(),
      .o_branch_taken_resolved(),
      .o_branch_target_resolved()
  );
  logic read_en, read_valid, read_cached_q;
  logic [riscv_pkg::XLEN-1:0] read_addr;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] read_id, read_id_q;
  // Hold the real request identity and memory type until the chosen return
  // (variable latency across both bmc and program-proof tasks).
  logic read_pending, pending_cached;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] pending_id;
  wire respond = read_pending && return_memory_bmc;
  always @(posedge clk) begin
    if (!rst_n) begin
      read_pending <= 1'b0;
      read_valid   <= 1'b0;
    end else begin
      read_valid <= respond;
      if (respond) begin
        read_pending <= 1'b0;
        read_id_q <= pending_id;
        read_cached_q <= pending_cached;
      end
      if (read_en && (!read_pending || respond)) begin
        read_pending <= 1'b1;
        pending_id <= read_id;
        pending_cached <= riscv_pkg::pma_cached_ok(read_addr);
      end
    end
  end

  tomasulo_wrapper #(
      .SPLIT_RS_DISPATCH(1'b1),
      .ENABLE_DISPATCH_DONE_REPAIR(1'b1),
      .EARLY_LOAD_WAKEUP(1'b1),
      .REGISTERED_SECTOR_MATCH(1),
      .ROB_SHARED_LINK_BANK(1),
      .VECTOR(0),
      .PERF_COUNTERS(0)
  ) dut (
      .i_alloc_fire(fire),
      .i_alloc_has_dest(alloc.dest_valid),
      .o_checkpoint_alloc_id(cid),
      .o_checkpoint_available(available),
      .o_int_rs_full(int_full),
      .o_mul_rs_full(mul_full),
      .o_rs_issue(issued),
      .o_rs_issue_branch_predicate_tag(predicate),
      .i_clk(clk),
      .i_rst_n(rst_n),
      .i_alloc_req(alloc),
      .i_alloc_req_2('0),
      .i_fp_rs_dispatch(fp),
      .i_mem_rs_dispatch(mem),
      .i_fp_rs_fu_ready(1'b1),
      .i_mem_rs_fu_ready(1'b1),
      .i_rs_fu_ready(1'b1),
      .i_mul_rs_fu_ready(1'b1),
      .i_flush_all('0),
      .i_flush_en('0),
      .i_flush_tag('0),
      .i_early_recovery_flush('0),
      .i_early_recovery_en('0),
      .i_early_recovery_tag('0),
      .i_commit_hold('0),
      .i_fu_complete_0('0),
      .i_fu_complete_1('0),
      .i_fu_complete_2('0),
      .i_fu_complete_6('0),
      .i_fu_complete_7('0),
      .i_lq_mem_read_valid(read_valid),
      .i_lq_mem_read_id(read_id_q),
      .i_lq_mem_read_is_cached(read_cached_q),
      .i_widen_commit_ok(1'b1),
      .o_alloc_resp(resp),
      .o_alloc_resp_2(),
      .o_rob_count(count),
      .o_head_tag(head),
      .o_rob_entry_done_vec(),
      .o_fp_rs_full(),
      .o_mem_rs_full(mem_full),
      .o_mem_rs_full_for_2(),
      .o_lq_full(lq_full),
      .o_lq_full_for_2(),
      .o_cdb_grant(),
      .o_lq_mem_read_en(read_en),
      .o_lq_mem_read_addr(read_addr),
      .o_lq_mem_read_id(read_id),
      // Other inputs without declaration defaults are inactive.
      .i_frm_csr('0),
      .i_fu_complete_3('0),
      .i_fu_complete_4('0),
      .i_fu_complete_5('0),
      .i_branch_update(branch_upd),
      .i_rob_checkpoint_valid(save),
      .i_rob_checkpoint_id(cid),
      .i_csr_done('0),
      .i_trap_taken('0),
      .i_mret_done('0),
      .i_mepc('0),
      .i_sepc('0),
      .i_dpc('0),
      .i_interrupt_pending('0),
      .i_priv(2'b11),
      .i_counter_blocked('0),
      .i_stimecmp_blocked('0),
      .i_sret_illegal('0),
      .i_sfence_illegal('0),
      .i_wfi_illegal('0),
      .i_priv_is_u('0),
      .i_debug_mode('0),
      .i_mcounteren('0),
      .i_mstatus_fs_off('0),
      .i_trap_misaligned_accesses('0),
      .i_translation_active('0),
      .i_queue_translation_active('0),
      .i_mmu_sum('0),
      .i_mmu_mxr('0),
      .i_mmu_eff_priv_u('0),
      .i_mmu_pm_mode('0),
      .i_csr_translation_flush_req('0),
      .i_csr_tlb_flush_all_req('0),
      .i_mmu_asid('0),
      .i_walk_req_ready('0),
      .i_walk_resp_valid('0),
      .i_walk_resp('0),
      .i_flush_after_head_commit('0),
      .i_backend_recovery_hold('0),
      .i_slow_write_inflight('0),
      .i_cached_read_held('0),
      .i_lq_mem_request_pending('0),
      .i_coh_admit_valid('0),
      .i_coh_admit_slot('0),
      .i_coh_admit_addr('0),
      .i_coh_inval_valid('0),
      .i_coh_inval_slot('0),
      .i_coh_release_valid('0),
      .i_coh_release_slot('0),
      .i_fence_i_sync_done('0),
      .i_rob_entry_epoch('0),
      .i_bypass_valid_1('0),
      .i_bypass_tag_1('0),
      .i_bypass_valid_2('0),
      .i_bypass_tag_2('0),
      .i_bypass_valid_3('0),
      .i_bypass_tag_3('0),
      .i_bypass_valid_4('0),
      .i_bypass_tag_4('0),
      .i_bypass_valid_5('0),
      .i_bypass_tag_5('0),
      .i_bypass_valid_6('0),
      .i_bypass_tag_6('0),
      .i_int_src1_addr('0),
      .i_int_src2_addr('0),
      .i_fp_src1_addr('0),
      .i_fp_src2_addr('0),
      .i_fp_src3_addr('0),
      .i_int_src1_addr_2('0),
      .i_int_src2_addr_2('0),
      .i_fp_src1_addr_2('0),
      .i_fp_src2_addr_2('0),
      .i_fp_src3_addr_2('0),
      .i_int_regfile_data1('0),
      .i_int_regfile_data2('0),
      .i_fp_regfile_data1('0),
      .i_fp_regfile_data2('0),
      .i_fp_regfile_data3('0),
      .i_int_regfile_data1_2('0),
      .i_int_regfile_data2_2('0),
      .i_fp_regfile_data1_2('0),
      .i_fp_regfile_data2_2('0),
      .i_fp_regfile_data3_2('0),
      .i_rat_alloc_valid(fire && alloc.dest_valid),
      .i_rat_alloc_dest_rf('0),
      .i_rat_alloc_dest_reg(alloc.dest_reg),
      .i_rat_alloc_rob_tag(resp.alloc_tag),
      .i_rat_alloc_valid_2('0),
      .i_rat_alloc_dest_rf_2('0),
      .i_rat_alloc_dest_reg_2('0),
      .i_rat_alloc_rob_tag_2('0),
      .i_checkpoint_save(save),
      .i_checkpoint_id(cid),
      .i_checkpoint_branch_tag(resp.alloc_tag),
      .i_ras_tos('0),
      .i_ras_valid_count('0),
      .i_ras_top('0),
      .i_checkpoint_save_for_slot2('0),
      .i_alloc_has_dest_2('0),
      .i_checkpoint_slot2_candidate('0),
      .i_checkpoint_restore('0),
      .i_checkpoint_restore_id('0),
      .i_checkpoint_restore_reclaim_all('0),
      .i_checkpoint_flush_free_mask('0),
      .i_checkpoint_free(resolved),
      .i_checkpoint_free_id(issued.checkpoint_id),
      .i_checkpoint_free_2('0),
      .i_checkpoint_free_id_2('0),
      .i_rs_dispatch('0),
      .i_int_rs_dispatch(integer_packet),
      .i_mul_rs_dispatch(mul),
      .i_int_rs_dispatch_2('0),
      .i_mul_rs_dispatch_2('0),
      .i_mem_rs_dispatch_2('0),
      .i_fp_rs_dispatch_2('0),
      .i_sq_mem_write_done('0),
      .i_lq_mem_read_data('0),
      .i_amo_mem_write_done('0),
      .i_perf_snapshot_capture('0),
      .i_perf_counter_select('0)
  );
endmodule
