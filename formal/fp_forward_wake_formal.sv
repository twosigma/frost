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

// The environment supplies dispatch and memory, the two sides of the wrapper.
// Tags always come from an accepted ROB allocation. Ready operands and all
// three dependencies may vary independently. A dependency names an older
// resident instruction; dequeue, issue, both CDBs and flush are the DUT's.
module fp_forward_wake_formal (
    input logic clk
);
  localparam int TagWidth = riscv_pkg::ReorderBufferTagWidth;
  typedef logic [TagWidth-1:0] tag_t;
  // The delivery and slot-two program profiles share the witness dispatch
  // sequence. The slot-two profile can also issue a second initial load.
  // The DUT allocates tags, issues, arbitrates and squashes.
`ifdef FP_FORWARD_WITNESS
  `define FP_FORWARD_PROGRAM_PROOF
`elsif FP_FORWARD_DELIVERY
`ifndef FP_ISSUE_REUSE
  `define FP_FORWARD_PROGRAM_PROOF
`endif
`elsif FP_FORWARD_SLOT2_PROGRAM
  `define FP_FORWARD_PROGRAM_PROOF
`endif
`ifdef FP_FORWARD_PROGRAM_PROOF
  logic [4:0] cycle = '0;
  always @(posedge clk) if (!(&cycle)) cycle <= cycle + 1'b1;
  (* anyseq *)logic [1:0] delay_choice;
  logic [1:0] delay_producer;
  always @(posedge clk) if (cycle == 0) delay_producer <= delay_choice;
  wire [4:0] producer_at = 5'd2 + 5'(delay_producer);
  wire load_op = cycle == 1;
`ifdef FP_FORWARD_WITNESS
  wire dual = cycle == producer_at;
`else
  (* anyseq *) logic extra_dual_at_consumer;
`ifdef FP_FORWARD_SLOT2_PROGRAM
  (* anyseq *) logic second_initial_load;
  wire dual = (load_op && second_initial_load) || (cycle == producer_at) ||
      (extra_dual_at_consumer && (cycle == producer_at + 1));
`else
  wire dual = (cycle == producer_at) || (extra_dual_at_consumer && (cycle == producer_at + 1));
`endif
`endif
  wire consumer = cycle == producer_at + 1;
  wire [TagWidth-1:0] src1 = TagWidth'(1), src2 = TagWidth'(1), src3 = TagWidth'(1);
`ifdef FP_FORWARD_WITNESS
  (* anyseq *) logic [17:0] schedule_choice;
  logic [4:0] response_at, release_at, flush_at;
  logic kill_producer, send_recovery, recover_all;
  always @(posedge clk)
    if (cycle == 0)
      {response_at, release_at, flush_at, kill_producer, send_recovery, recover_all} <=
          schedule_choice;
  wire engine_op = 1'b0;
  wire return_memory = cycle == response_at;
  wire release_external = cycle >= release_at;
  wire full = recover_all && send_recovery && cycle == flush_at;
  wire partial = !recover_all && send_recovery && cycle == flush_at;
  wire hold_commit = 1'b1;
  wire fp_ready = 1'b1;
  wire [2:0] dependencies = consumer ? 3'b111 : '0;
  wire [TagWidth-1:0] target = kill_producer ? '0 : TagWidth'(1);
`else
  (* anyseq *) logic send_engine, return_memory, release_external, partial, full, hold_commit;
  (* anyseq *) logic fp_ready;
  (* anyseq *) tag_t target;
  (* anyseq *) logic [2:0] waits_for_producer;
  (* anyseq *) logic extra_fp2, extra_fp3;
  wire engine_op = send_engine && cycle == producer_at + 2;
  wire extra_pipe_fp = (!send_engine && extra_fp2 && cycle == producer_at + 2) ||
      (extra_fp3 && cycle == producer_at + 3);
  wire [2:0] dependencies = consumer ? waits_for_producer : '0;
`endif
`ifdef FP_FORWARD_WITNESS
  wire dispatch = load_op || dual || consumer || engine_op || cycle == 18;
`else
  wire dispatch = load_op || dual || consumer || engine_op || extra_pipe_fp || cycle == 18;
`endif
`else
  (* anyseq *) logic dispatch, load_op, engine_op, dual, release_external;
  (* anyseq *) logic partial, full, hold_commit, fp_ready;
  (* anyseq *) tag_t target, src1, src2, src3;
  (* anyseq *) logic [2:0] dependencies;
  (* anyseq *) logic return_memory_bmc;
`endif
  (* anyseq *) logic [riscv_pkg::FLEN-1:0] external_value;
`ifdef FP_FORWARD_WITNESS
  wire [1:0] fp_op_choice = 2'd0;
  wire [1:0] ext_hi_slot = 2'd0;
  wire mem_cached_addr = 1'b0;
  wire [riscv_pkg::FLEN-1:0] lq_read_data = '0;
  wire release_external2 = 1'b0;
  wire [riscv_pkg::FLEN-1:0] external_value2 = '0;
`else
  (* anyseq *) logic [1:0] fp_op_choice;
  (* anyseq *) logic [1:0] ext_hi_slot;
  (* anyseq *) logic mem_cached_addr;
  (* anyseq *) logic [riscv_pkg::FLEN-1:0] lq_read_data;
  (* anyseq *) logic release_external2;
  (* anyseq *) logic [riscv_pkg::FLEN-1:0] external_value2;
`endif
`ifdef FP_FORWARD_DELIVERY
  (* anyseq *) logic use_stale_done;
  (* anyseq *) logic recovery_hold;
  (* anyseq *) logic flush_after_head_any;
  (* anyseq *) logic [1:0] slot2_kind;
  (* anyseq *) logic br_resolve_go;
  (* anyseq *) logic br_taken;
  (* anyseq *) logic br_mispred;
  (* anyseq *) logic trap_taken_any;
`else
  wire use_stale_done = 1'b0;
  wire recovery_hold = 1'b0;
  wire flush_after_head_any = 1'b0;
`ifdef FP_FORWARD_SLOT2
  (* anyseq *) logic [1:0] slot2_kind;
`else
  wire [1:0] slot2_kind = 2'd0;
`endif
  wire br_resolve_go = 1'b0;
  wire br_taken = 1'b0;
  wire br_mispred = 1'b0;
  wire trap_taken_any = 1'b0;
`endif
  logic rst_n = 1'b0;
  always @(posedge clk) rst_n <= 1'b1;

  tag_t head;
  logic [TagWidth:0] count;
  logic [riscv_pkg::ReorderBufferDepth-1:0] done;
`ifdef FP_FORWARD_DELIVERY
  logic [riscv_pkg::ReorderBufferDepth-1:0] done_prev;
  always @(posedge clk) begin
    if (!rst_n) done_prev <= '0;
    else done_prev <= done;
  end
`endif
  logic fp_full, mem_full, lq_full, mem_full_for_2, lq_full_for_2;
  riscv_pkg::reorder_buffer_alloc_req_t alloc, second;
  riscv_pkg::reorder_buffer_alloc_resp_t resp, resp2;
  riscv_pkg::rs_dispatch_t int_d, fp, mem, mem2;
  function automatic logic resident(input tag_t tag);
    resident = {1'b0, tag_t'(tag - head)} < count;
  endfunction
  wire flush = partial && resident(target);
`ifdef FP_FORWARD_DELIVERY
  wire flush_after_head = rst_n && flush_after_head_any && (count != 0) && !full && !flush;
  wire trap_taken = rst_n && trap_taken_any && full;
  wire [riscv_pkg::ReorderBufferDepth-1:0] eff_done = use_stale_done ? done_prev : done;
  wire fire = rst_n && dispatch && !flush && !full && !flush_after_head && !recovery_hold &&
              resp.alloc_ready && (load_op ? !mem_full && !lq_full : !fp_full);
`else
  wire flush_after_head = 1'b0;
  wire trap_taken = 1'b0;
  wire [riscv_pkg::ReorderBufferDepth-1:0] eff_done = done;
  wire fire = rst_n && dispatch && !flush && !full && resp.alloc_ready &&
              (load_op ? !mem_full && !lq_full : !fp_full);
`endif
  always_comb begin
    alloc = '0;
    alloc.link_addr = 4;
    alloc.alloc_valid = fire;
    alloc.rs_type = load_op ? riscv_pkg::RS_MEM : riscv_pkg::RS_FP;
    alloc.dest_valid = 1'b1;
    alloc.dest_rf = 1'b1;
    alloc.is_fp_instruction = 1'b1;
    alloc.has_fp_flags = !load_op;
    int_d = '0;
`ifdef FP_FORWARD_DELIVERY
    int_d.rs_type = load_op ? riscv_pkg::RS_MEM : riscv_pkg::RS_FP;
`elsif FP_FORWARD_SLOT2
    // The split router uses this type for the first lane's allocation intent.
    int_d.rs_type = load_op ? riscv_pkg::RS_MEM : riscv_pkg::RS_FP;
`endif
    fp = '0;
    fp.valid = fire && !load_op;
    fp.rob_tag = resp.alloc_tag;
    fp.rs_type = riscv_pkg::RS_FP;
    if (engine_op) begin
      case (fp_op_choice)
        2'd0: fp.op = riscv_pkg::FDIV_D;
        2'd1: fp.op = riscv_pkg::FSQRT_D;
        2'd2: fp.op = riscv_pkg::FDIV_S;
        default: fp.op = riscv_pkg::FCVT_D_S;
      endcase
    end else begin
      case (fp_op_choice)
        2'd0: fp.op = riscv_pkg::FMADD_D;
        2'd1: fp.op = riscv_pkg::FADD_D;
        2'd2: fp.op = riscv_pkg::FMUL_D;
        default: fp.op = riscv_pkg::FADD_S;
      endcase
    end
    fp.src1_ready = !(dependencies[0] && resident(src1) && !eff_done[src1]);
    fp.src2_ready = !(dependencies[1] && resident(src2) && !eff_done[src2]);
    fp.src3_ready = !(dependencies[2] && resident(src3) && !eff_done[src3]);
    fp.src1_tag = src1;
    fp.src2_tag = src2;
    fp.src3_tag = src3;

    mem = '0;
    mem.valid = fire && load_op;
    mem.rob_tag = resp.alloc_tag;
    mem.rs_type = riscv_pkg::RS_MEM;
    mem.op = riscv_pkg::LOAD_FP;
    mem.src1_ready = 1'b1;
    mem.src2_ready = 1'b1;
    mem.src3_ready = 1'b1;
    mem.src1_value = mem_cached_addr ?
        riscv_pkg::FLEN'(riscv_pkg::DdrBase) : riscv_pkg::FLEN'(32'h1000);
    mem.use_imm = 1'b1;
    mem.mem_needs_lq = 1'b1;
    mem.is_fp_mem = 1'b1;
    mem.mem_size = riscv_pkg::MEM_SIZE_DOUBLE;
  end

  // A second allocation can drive competing completions across CDB slots
  // (slot 6 vector or higher-priority slots 0/1/2/7). Hold each tag until
  // grant or recovery. No FP producer tag is assumed fresh and no restriction
  // is placed on either station wakeup lane.
  (* anyseq *) logic pick_vector;
  logic pending, vector_q;
  logic [1:0] ext_slot_q;
  tag_t other_tag;
  logic pending2;
  tag_t other2_tag;
`ifdef FP_FORWARD_DELIVERY
  logic br_pending;
  tag_t br_tag;
`endif
  logic [riscv_pkg::NumFus-1:0] grant;
  riscv_pkg::fu_complete_t other, other2, ext_slot0, ext_slot1, ext_slot2, ext_slot7, vector_result;
  riscv_pkg::reorder_buffer_branch_update_t branch_upd;
  wire any_full_flush = full || flush_after_head;
  wire killed = any_full_flush || (flush && tag_t'(other_tag - head) > tag_t'(target - head));
  wire killed2 = any_full_flush || (flush && tag_t'(other2_tag - head) > tag_t'(target - head));
`ifdef FP_FORWARD_DELIVERY
  wire br_killed = any_full_flush || (flush && tag_t'(br_tag - head) > tag_t'(target - head));
`endif
  wire can_alloc_other1 = !pending;
`ifdef FP_FORWARD_WITNESS
  wire can_alloc_other2 = 1'b0;
`else
  wire can_alloc_other2 = pending && !pending2;
`endif
`ifdef FP_FORWARD_SLOT2_MEM
  wire slot2_mem_fire =
      fire && dual && (slot2_kind == 2'd1) && resp2.alloc_ready &&
      (load_op ? !mem_full_for_2 && !lq_full_for_2 : !mem_full && !lq_full);
`else
  wire slot2_mem_fire = 1'b0;
`endif
`ifdef FP_FORWARD_DELIVERY
  wire slot2_br_fire = fire && dual && (slot2_kind == 2'd2) && resp2.alloc_ready && !br_pending;
`else
  wire slot2_br_fire = 1'b0;
`endif
  wire slot2_ext_fire =
      fire && dual && (slot2_kind == 2'd0 || slot2_kind == 2'd3) && resp2.alloc_ready &&
      (can_alloc_other1 || can_alloc_other2);
  logic other_granted;
  always_comb begin
    second = '0;
    second.pc = 4;
    second.link_addr = 8;
    second.alloc_valid = slot2_ext_fire || slot2_mem_fire || slot2_br_fire;
    if (slot2_mem_fire) begin
      second.rs_type = riscv_pkg::RS_MEM;
      second.dest_valid = 1'b1;
      second.dest_rf = 1'b1;
      second.is_fp_instruction = 1'b1;
    end else if (slot2_br_fire) begin
      second.rs_type   = riscv_pkg::RS_INT;
      second.is_branch = 1'b1;
    end
    mem2 = '0;
    if (slot2_mem_fire) begin
      mem2.valid = 1'b1;
      mem2.rob_tag = resp2.alloc_tag;
      mem2.rs_type = riscv_pkg::RS_MEM;
      mem2.op = riscv_pkg::LOAD_FP;
      mem2.src1_ready = 1'b1;
      mem2.src2_ready = 1'b1;
      mem2.src3_ready = 1'b1;
      mem2.src1_value = mem_cached_addr ?
          riscv_pkg::FLEN'(riscv_pkg::DdrBase) : riscv_pkg::FLEN'(32'h1000);
      mem2.use_imm = 1'b1;
      mem2.mem_needs_lq = 1'b1;
      mem2.is_fp_mem = 1'b1;
      mem2.mem_size = riscv_pkg::MEM_SIZE_DOUBLE;
    end
    branch_upd = '0;
`ifdef FP_FORWARD_DELIVERY
    branch_upd.valid = rst_n && br_pending && br_resolve_go && !br_killed;
    branch_upd.tag = br_tag;
    branch_upd.taken = br_taken;
    branch_upd.target = riscv_pkg::XLEN'(8);
    branch_upd.mispredicted = br_mispred;
`endif
    other = '0;
    other.valid = pending && release_external && !killed;
    other.tag = other_tag;
    other.value = external_value;
    other2 = '0;
    other2.valid = pending2 && release_external2 && !killed2;
    other2.tag = other2_tag;
    other2.value = external_value2;
    ext_slot0 = '0;
    ext_slot1 = '0;
    ext_slot2 = '0;
    ext_slot7 = '0;
    vector_result = '0;
    other_granted = 1'b0;
    if (vector_q) begin
      vector_result = other;
      other_granted = grant[6];
    end else begin
      case (ext_slot_q)
        2'd0: begin
          ext_slot1 = other;
          other_granted = grant[1];
        end
        2'd1: begin
          ext_slot0 = other;
          other_granted = grant[0];
        end
        2'd2: begin
          ext_slot2 = other;
          other_granted = grant[2];
        end
        default: begin
          ext_slot7 = other;
          other_granted = grant[7];
        end
      endcase
    end
    // Second concurrent external completion drives slot 7 (or slot 0 if slot 7 is assigned to other).
    if (other2.valid) begin
      if (!vector_q && (ext_slot_q == 2'd3)) ext_slot0 = other2;
      else ext_slot7 = other2;
    end
  end
  wire other2_granted = other2.valid && ((!vector_q && (ext_slot_q == 2'd3)) ? grant[0] : grant[7]);
`ifdef FP_FORWARD_DELIVERY
  logic bypass_valid_1_q, bypass_valid_2_q, bypass_valid_3_q;
  tag_t bypass_tag_1_q, bypass_tag_2_q, bypass_tag_3_q;
`else
  wire bypass_valid_1_q = 1'b0;
  wire bypass_valid_2_q = 1'b0;
  wire bypass_valid_3_q = 1'b0;
  wire tag_t bypass_tag_1_q = '0;
  wire tag_t bypass_tag_2_q = '0;
  wire tag_t bypass_tag_3_q = '0;
`endif
  always @(posedge clk) begin
    if (!rst_n || killed) pending <= 1'b0;
    else if (slot2_ext_fire && can_alloc_other1) begin
      pending    <= 1'b1;
      other_tag  <= resp2.alloc_tag;
      vector_q   <= pick_vector;
      ext_slot_q <= ext_hi_slot;
    end else if (other.valid && other_granted) pending <= 1'b0;

    if (!rst_n || killed2) pending2 <= 1'b0;
    else if (slot2_ext_fire && can_alloc_other2) begin
      pending2   <= 1'b1;
      other2_tag <= resp2.alloc_tag;
    end else if (other2_granted) pending2 <= 1'b0;

`ifdef FP_FORWARD_DELIVERY
    if (!rst_n || br_killed) br_pending <= 1'b0;
    else if (slot2_br_fire) begin
      br_pending <= 1'b1;
      br_tag     <= resp2.alloc_tag;
    end else if (branch_upd.valid) br_pending <= 1'b0;

    if (!rst_n || any_full_flush || flush) begin
      bypass_valid_1_q <= 1'b0;
      bypass_valid_2_q <= 1'b0;
      bypass_valid_3_q <= 1'b0;
      bypass_tag_1_q   <= '0;
      bypass_tag_2_q   <= '0;
      bypass_tag_3_q   <= '0;
    end else begin
      bypass_valid_1_q <= fire && !load_op && !fp.src1_ready;
      bypass_tag_1_q   <= fp.src1_tag;
      bypass_valid_2_q <= fire && !load_op && !fp.src2_ready;
      bypass_tag_2_q   <= fp.src2_tag;
      bypass_valid_3_q <= fire && !load_op && !fp.src3_ready;
      bypass_tag_3_q   <= fp.src3_tag;
    end
`endif
  end

  logic read_en, read_valid, read_cached_q;
  logic [riscv_pkg::XLEN-1:0] read_addr;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] read_id, read_id_q;
  // Hold the real request identity and memory type until the chosen return
  // (variable latency across both bmc and program-proof tasks).
  logic read_pending, pending_cached;
  logic [riscv_pkg::CachedLoadSlotBits-1:0] pending_id;
`ifdef FP_FORWARD_PROGRAM_PROOF
  wire respond = read_pending && return_memory;
  `undef FP_FORWARD_PROGRAM_PROOF
`else
  wire respond = read_pending && return_memory_bmc;
`endif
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
      .PERF_COUNTERS(0)
  ) dut (
      .i_clk(clk),
      .i_rst_n(rst_n),
      .i_alloc_req(alloc),
      .i_alloc_req_2(second),
      .i_fp_rs_dispatch(fp),
      .i_mem_rs_dispatch(mem),
      .i_fp_rs_fu_ready(fp_ready),
      .i_mem_rs_fu_ready(1'b1),
      .i_rs_fu_ready(1'b1),
      .i_mul_rs_fu_ready(1'b1),
      .i_flush_all(full),
      .i_flush_en(flush),
      .i_flush_tag(target),
      .i_early_recovery_flush(flush),
      .i_early_recovery_en(flush),
      .i_early_recovery_tag(target),
      .i_commit_hold(hold_commit),
      .i_fu_complete_0(ext_slot0),
      .i_fu_complete_1(ext_slot1),
      .i_fu_complete_2(ext_slot2),
      .i_fu_complete_6(vector_result),
      .i_fu_complete_7(ext_slot7),
      .i_lq_mem_read_valid(read_valid),
      .i_lq_mem_read_id(read_id_q),
      .i_lq_mem_read_is_cached(read_cached_q),
      .i_widen_commit_ok(1'b1),
      .o_alloc_resp(resp),
      .o_alloc_resp_2(resp2),
      .o_rob_count(count),
      .o_head_tag(head),
      .o_rob_entry_done_vec(done),
      .o_fp_rs_full(fp_full),
      .o_mem_rs_full(mem_full),
      .o_mem_rs_full_for_2(mem_full_for_2),
      .o_lq_full(lq_full),
      .o_lq_full_for_2(lq_full_for_2),
      .o_cdb_grant(grant),
      .o_lq_mem_read_en(read_en),
      .o_lq_mem_read_addr(read_addr),
      .o_lq_mem_read_id(read_id),
      // Other inputs without declaration defaults are inactive.
      .i_frm_csr('0),
      .i_fu_complete_3('0),
      .i_fu_complete_4('0),
      .i_fu_complete_5('0),
      .i_branch_update(branch_upd),
      .i_rob_checkpoint_valid('0),
      .i_rob_checkpoint_id('0),
      .i_csr_done('0),
      .i_trap_taken(trap_taken),
      .i_mret_done('0),
      .i_mepc('0),
      .i_sepc('0),
      .i_dpc('0),
      .i_interrupt_pending('0),
      .i_priv('0),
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
      .i_flush_after_head_commit(flush_after_head),
      .i_backend_recovery_hold(recovery_hold),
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
      .i_bypass_valid_1(bypass_valid_1_q),
      .i_bypass_tag_1(bypass_tag_1_q),
      .i_bypass_valid_2(bypass_valid_2_q),
      .i_bypass_tag_2(bypass_tag_2_q),
      .i_bypass_valid_3(bypass_valid_3_q),
      .i_bypass_tag_3(bypass_tag_3_q),
      .i_bypass_valid_4('0),
      .i_bypass_tag_4('0),
      .i_bypass_valid_5('0),
      .i_bypass_tag_5('0),
      .i_bypass_valid_6('0),
      .i_bypass_tag_6('0),
      .i_station_bypass_valid({riscv_pkg::RepairCopies{{
        1'b0, 1'b0, 1'b0, bypass_valid_3_q, bypass_valid_2_q, bypass_valid_1_q
      }}}),
      .i_station_bypass_tag({riscv_pkg::RepairCopies{{
        riscv_pkg::ReorderBufferTagWidth'(0),
        riscv_pkg::ReorderBufferTagWidth'(0),
        riscv_pkg::ReorderBufferTagWidth'(0),
        bypass_tag_3_q,
        bypass_tag_2_q,
        bypass_tag_1_q
      }}}),
      .i_station_backend_recovery_hold({4{recovery_hold}}),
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
      .i_rat_alloc_valid('0),
      .i_rat_alloc_dest_rf('0),
      .i_rat_alloc_dest_reg('0),
      .i_rat_alloc_rob_tag('0),
      .i_rat_alloc_valid_2('0),
      .i_rat_alloc_dest_rf_2('0),
      .i_rat_alloc_dest_reg_2('0),
      .i_rat_alloc_rob_tag_2('0),
      .i_checkpoint_save('0),
      .i_checkpoint_id('0),
      .i_checkpoint_branch_tag('0),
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
      .i_checkpoint_free('0),
      .i_checkpoint_free_id('0),
      .i_checkpoint_free_2('0),
      .i_checkpoint_free_id_2('0),
      .i_rs_dispatch('0),
      .i_int_rs_dispatch(int_d),
      .i_mul_rs_dispatch('0),
      .i_int_rs_dispatch_2('0),
      .i_mul_rs_dispatch_2('0),
      .i_mem_rs_dispatch_2(mem2),
      .i_fp_rs_dispatch_2('0),
      .i_sq_mem_write_done('0),
      .i_lq_mem_read_data(lq_read_data),
      .i_amo_mem_write_done('0),
      .i_perf_snapshot_capture('0),
      .i_perf_counter_select('0)
  );
`ifdef FP_FORWARD_WAKE_PROOF
`ifndef FP_FORWARD_WITNESS
  logic f_read_held_q;
  always @(posedge clk) begin
    if (!rst_n) f_read_held_q <= 1'b0;
    else if (read_pending && !respond) f_read_held_q <= 1'b1;
    else if (read_valid) f_read_held_q <= 1'b0;
    if (rst_n && dut.gen_forward_contract.armed) begin
`ifdef FP_FORWARD_SLOT2_PREFIX
      // These stronger prefix checks imply the offer and consumer obligations
      // whose offer or consumer state is absent in the free-input prefix task.
      p_prefix_no_offer : assert (!dut.gen_forward_contract.gen_tag[0].offer_q);
      p_prefix_no_registered_wake : assert (!dut.gen_forward_contract.gen_tag[0].wake_q);
      p_prefix_no_forwarded_consumers :
      assert (dut.u_fp_rs.gen_forward_source_checks.gen_producer[0].consumers_q == '0);
`endif
      c_engine_issue_and_busy :
      cover (dut.gen_forward_contract.engine_launch_q && dut.gen_forward_contract.engine_busy);
`ifdef FP_FORWARD_DELIVERY
      c_offer_two_entry_fifo_and_held :
      cover (dut.gen_forward_contract.gen_tag[0].offer_q &&
             !dut.gen_forward_contract.gen_tag[0].killed &&
             dut.gen_forward_contract.gen_tag[0].held &&
             (dut.u_fp_shim.g_pipe.fifo_count >= 5'd2));
`else
      c_offer_queued_fifo_and_held :
      cover (dut.gen_forward_contract.gen_tag[0].offer_q &&
             !dut.gen_forward_contract.gen_tag[0].killed &&
             dut.gen_forward_contract.gen_tag[0].held &&
             (dut.u_fp_shim.g_pipe.fifo_count >= 5'd1));
`endif
`ifdef FP_FORWARD_SLOT2
      // Exercise each forward-source arm and the registered wake term as well
      // as the assertion enables generated by the cover task.
      c_src1_forward_rows : cover (|dut.u_fp_rs.src1_fwd_wake);
      c_src2_forward_rows : cover (|dut.u_fp_rs.src2_fwd_wake);
      c_src3_forward_rows : cover (|dut.u_fp_rs.src3_fwd_wake);
      c_previous_wake :
      cover (dut.gen_forward_contract.gen_tag[0].wake_q &&
          !dut.gen_forward_contract.gen_tag[0].wake);
      c_engine_launch_transition : cover (dut.gen_forward_contract.engine_launch_q);
      c_offer_three_entry_fifo_and_held :
      cover (dut.gen_forward_contract.gen_tag[0].offer_q &&
             !dut.gen_forward_contract.gen_tag[0].killed &&
             dut.gen_forward_contract.gen_tag[0].held &&
             (dut.u_fp_shim.g_pipe.fifo_count >= 5'd3));
`endif
      c_var_latency_mem_resp : cover (read_valid && f_read_held_q);
      c_dual_ext_cdb_contention :
      cover (other.valid && other2.valid && !vector_q && (ext_slot_q != 2'd0));
`ifdef FP_FORWARD_DELIVERY
      c_fp_pending_done_repair :
      cover (dut.fp_dispatch_pending_valid && dut.fp_pending_repair_capture_q &&
             (dut.done_repair_valid_1 || dut.done_repair_valid_2 || dut.done_repair_valid_3));
      c_backend_recovery_hold_blocks_fp : cover (recovery_hold && dut.fp_dispatch_pending_valid);
      c_flush_after_head_commit_kills_offer :
      cover (dut.gen_forward_contract.gen_tag[0].offer_q && flush_after_head);
      c_slot2_branch_update : cover (branch_upd.valid);
`endif
`ifdef FP_FORWARD_SLOT2_MEM
      c_slot2_mem_dispatch : cover (mem2.valid);
      c_both_mem_dispatch : cover (mem.valid && mem2.valid && dut.mem_rs_intent_1);
`endif
    end
  end
`endif
`endif
`ifdef FP_FORWARD_CREDIT_PROOF
  always @(posedge clk) begin
    if (rst_n) begin
      if (dut.fp_rs_issue_w.valid) p_route_pipeline_credit : assert (!dut.fp_pipe_busy);
      c_pipe_credit_reached :
      cover (dut.fp_pipe_busy && dut.u_fp_rs.stage2_valid && !dut.fp_rs_issue_w.valid);
    end
  end
`endif

`ifdef FP_ISSUE_REUSE
  // The two unconstrained issue classes use the real interlock. Reuse
  // follows an accepted younger generation across a resident branch kill.
  wire piped = dut.u_fp_shim.g_pipe.pipe_in;
  wire [TagWidth-1:0] tag = dut.gen_forward_contract.gen_tag[0].tag;
  wire pipe_issue = piped && dut.fp_rs_issue_w.rob_tag == tag;
  wire kill = dut.gen_forward_contract.gen_tag[0].killed;
  wire allocation = dut.gen_forward_contract.gen_tag[0].allocated;
  wire broadcast = dut.gen_forward_contract.gen_tag[0].bus0 ||
      dut.gen_forward_contract.gen_tag[0].bus1;
  logic live;
  logic [2:0] phase;
  logic [TagWidth-1:0] branch;
  logic branch_live;
  always_ff @(posedge clk) begin
    if (!rst_n) begin
      live <= 0;
      phase <= 0;
      branch_live <= 0;
    end else begin
      if (piped) p_issue_credit : assert (!dut.fp_pipe_busy && !dut.u_fp_shim.g_pipe.f_tag_live);
      if (dut.u_fp_shim.eng_issue) p_engine_idle : assert (dut.u_fp_shim.eng_idle);
      if (live) p_generation : assert (!allocation && !pipe_issue);
      if (kill || broadcast) live <= 0;
      else if (pipe_issue) live <= 1;
      if (slot2_br_fire) begin
        branch_live <= 1;
        branch <= resp2.alloc_tag;
      end else if (any_full_flush || !resident(
              branch
          ) || (flush && tag_t'(branch - head) > tag_t'(target - head)))
        branch_live <= 0;
      if (any_full_flush) phase <= 0;
      else
        case (phase)
          0: if (pipe_issue && !kill) phase <= 1;
          1:
          if (kill || broadcast) phase <= 0;
          else if (dut.u_fp_shim.o_pipe_complete.valid &&
                    dut.u_fp_shim.o_pipe_complete.tag == tag && !dut.u_fp_shim.i_pipe_accepted)
            phase <= 2;
          2:
          if (kill) phase <= flush && branch_live && target == branch ? 3 : 0;
          else if (broadcast) phase <= 0;
          3:
          if (allocation) phase <= fire && !load_op && !engine_op && resp.alloc_tag == tag ? 4 : 0;
          4:
          if (kill || allocation) phase <= 0;
          else if (pipe_issue) phase <= 5;
          5: if (kill || broadcast) phase <= 0;
          default: phase <= 0;
        endcase
      c_reuse_issue : cover (phase == 1);
      c_reuse_stall : cover (phase == 2);
      c_reuse_kill : cover (phase == 3);
      c_reuse_alloc : cover (phase == 4);
      c_reuse_reissue : cover (phase == 5);
      c_reuse_delivery : cover (phase == 5 && !kill && broadcast);
    end
  end
`endif

endmodule
