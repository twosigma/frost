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

// verilog_syntax: parse-as-module-body

// ID supplies at most one serializing class per instruction, and a branch or
// jump has none. SFENCE.VMA is a FENCE.I subtype and SRET/DRET are MRET
// subtypes, so their qualifier bits sit outside this rule. The ROB takes the
// same contract at its interface. Without it a WFI that also carries the
// FENCE.I bit retires through the WFI path, and the commit bus shows FENCE.I
// without the flush that a FENCE.I retirement raises.
always_comb begin
  assume (!i_alloc_req.alloc_valid || $onehot0(
      {i_alloc_req.is_wfi, i_alloc_req.is_csr, i_alloc_req.is_fence,
                    i_alloc_req.is_fence_i, i_alloc_req.is_mret}
  ));
  assume (!i_alloc_req_2.alloc_valid || $onehot0(
      {i_alloc_req_2.is_wfi, i_alloc_req_2.is_csr, i_alloc_req_2.is_fence,
                    i_alloc_req_2.is_fence_i, i_alloc_req_2.is_mret}
  ));
  assume (!(i_alloc_req.alloc_valid && i_alloc_req.is_branch &&
            (i_alloc_req.is_wfi || i_alloc_req.is_csr || i_alloc_req.is_fence ||
             i_alloc_req.is_fence_i || i_alloc_req.is_mret)));
  assume (!(i_alloc_req_2.alloc_valid && i_alloc_req_2.is_branch &&
            (i_alloc_req_2.is_wfi || i_alloc_req_2.is_csr || i_alloc_req_2.is_fence ||
             i_alloc_req_2.is_fence_i || i_alloc_req_2.is_mret)));
end

// The controller raises a commit-time recovery for one cycle, the cycle after
// a mispredicted branch retires, together with the partial flush. A full flush
// or reset clears it. The ROB takes the same contract at its interface. Without
// it a recovery that flushes a WFI from the head leaves the serializer in
// WFI_WAIT, and a FENCE that reaches the head retires on the interrupt wake
// without the store drain.
logic f_recovery_branch_q;
always_ff @(posedge i_clk) begin
  if (!i_rst_n || i_flush_all) f_recovery_branch_q <= 0;
  else f_recovery_branch_q <= o_commit_misprediction_raw;
end
always_comb begin
  assume (!i_flush_after_head_commit || f_recovery_branch_q);
  assume (!i_flush_after_head_commit || i_flush_en || i_flush_all);
end

// The PTW aliases a non-PMA leaf that overlaps cached DDR or returns an
// access fault. The DTLB can install a successful response without a matching
// issue, and a later lookup can use any address in the leaf.
logic [riscv_pkg::XLEN-1:0] f_walk_mask, f_walk_first, f_walk_last;
always_comb begin
  case (i_walk_resp.level)
    2'd2: f_walk_mask = riscv_pkg::XLEN'(64'h3fff_ffff);
    2'd1: f_walk_mask = riscv_pkg::XLEN'(64'h001f_ffff);
    default: f_walk_mask = riscv_pkg::XLEN'(64'h0000_0fff);
  endcase
  f_walk_first = riscv_pkg::XLEN'({i_walk_resp.ppn, 12'b0}) & ~f_walk_mask;
  f_walk_last  = f_walk_first | f_walk_mask;
  if (i_walk_resp_valid &&
      i_walk_resp.fault_kind == riscv_pkg::DFAULT_NONE &&
      i_walk_resp.pbmt != riscv_pkg::PbmtPma)
    a_ptw_non_pma_disjoint :
    assume (f_walk_first >= riscv_pkg::DdrLimit || f_walk_last < riscv_pkg::DdrBase);
end

// Model responses from registered router launches, never from SQ absorb
// pulses. A cached scalar returns on the following cycle. The source may
// delay a zero until the L1D has a slot for its twin, including across flush.
logic f_plain_q, f_waiting_zero_q, f_zero_stalled_q, f_absorb_q;
logic [2:0] f_pass_count_q;
wire f_pass_launch = o_sq_mem_write_en && !wbuf_drain_write;
wire f_pass_reply = i_sq_mem_write_done && !f_plain_q && !f_waiting_zero_q;
logic f_partial_q, f_check_q, f_fence_q, f_walk_q, f_csr_flush_q;
logic [riscv_pkg::XLEN-1:0] f_check_addr_q, f_partial_addr_q;
logic [riscv_pkg::ReorderBufferTagWidth-1:0] f_fence_tag_q;
always_ff @(posedge i_clk) begin
  if (!i_rst_n) begin
    f_plain_q <= 0;
    f_absorb_q <= 0;
    f_waiting_zero_q <= 0;
    f_zero_stalled_q <= 0;
    f_pass_count_q <= 0;
    f_partial_q <= 0;
    f_check_q <= 0;
    f_fence_q <= 0;
    f_walk_q <= 0;
    f_csr_flush_q <= 0;
  end else begin
    if (f_plain_q) assume (i_sq_mem_write_done);
    if (f_pass_reply) assume (f_pass_count_q != 0);
    if (i_sq_mem_write_error) assume (f_pass_reply);
    // Absorbed writes have already completed at the SQ. A drain reply
    // must never retire them there again, including during a full flush.
    f_absorb_q <= sq_wr_en && sq_wr_is_cached && !sq_wr_is_mmio && !sq_wr_sc;
    p_wbuf_one_completion : assert (!(f_absorb_q && f_pass_reply));
    p_wbuf_done : assert (sq_wr_done == (f_absorb_q || f_pass_reply));
    p_wbuf_error : assert (sq_wr_error == (f_pass_reply && i_sq_mem_write_error));
    p_wbuf_pass_credit : assert (!(f_pass_launch && !f_pass_reply && &f_pass_count_q));
    f_pass_count_q <= f_pass_count_q + 3'(f_pass_launch) - 3'(f_pass_reply);
    f_plain_q <= wbuf_drain_write && !o_coherent_write_zero;
    if (wbuf_drain_write && o_coherent_write_zero) begin
      f_waiting_zero_q <= 1;
      f_zero_stalled_q <= 0;
    end else if (f_waiting_zero_q) begin
      if (i_sq_mem_write_done) f_waiting_zero_q <= 0;
      else f_zero_stalled_q <= 1;
    end
    if (f_waiting_zero_q)
      p_wbuf_held : assert (wbuf_count != 0 && sq_store_pending && !wbuf_drain_write);
    c_wbuf_zero_delayed : cover (f_waiting_zero_q && f_zero_stalled_q && i_sq_mem_write_done);
    c_recovery_store :
    cover (i_flush_all && i_sq_mem_write_done && (f_plain_q || f_waiting_zero_q));

    f_check_q <= sq_check_capture_valid;
    if (sq_check_capture_valid) f_check_addr_q <= sq_check_addr;
    if (sq_forward_sq.match && !sq_forward_sq.can_forward && wbuf_forward.can_forward) begin
      if (f_check_q) begin
        f_partial_q <= 1;
        f_partial_addr_q <= f_check_addr_q;
      end
      p_wbuf_partial_stalls : assert (sq_forward.match && !sq_forward.can_forward);
    end
    if (i_flush_en || i_flush_all || wbuf_count == 0) f_partial_q <= 0;
    if (!sq_forward_sq.match && wbuf_forward.can_forward)
      p_wbuf_forward : assert (sq_forward.can_forward && sq_forward.data == wbuf_forward.data);
    c_wbuf_partial :
    cover (f_check_q && sq_forward_sq.match && !sq_forward_sq.can_forward &&
        wbuf_forward.can_forward);
    c_wbuf_retry :
    cover (f_check_q && f_partial_q && f_partial_addr_q == f_check_addr_q &&
                          !sq_forward_sq.match && wbuf_forward.can_forward);
    if (i_alloc_req.alloc_valid && o_alloc_resp.alloc_ready && i_alloc_req.is_fence &&
        wbuf_count != 0) begin
      f_fence_q <= 1;
      f_fence_tag_q <= o_alloc_resp.alloc_tag;
    end
    if (i_flush_en || i_flush_all || (o_commit_comb.valid && o_commit_comb.tag == f_fence_tag_q))
      f_fence_q <= 0;
    if (f_fence_q && o_commit_comb.valid && o_commit_comb.is_fence &&
        o_commit_comb.tag == f_fence_tag_q)
      p_wbuf_fence_empty : assert (wbuf_count == 0);
    c_wbuf_fence :
    cover (f_fence_q && o_commit_comb.valid && o_commit_comb.is_fence &&
                          o_commit_comb.tag == f_fence_tag_q && wbuf_count == 0);
    if (wbuf_count != 0) p_wbuf_pending : assert (sq_store_pending && !lq_sq_empty);
    c_l0_drain : cover (wbuf_drain_write && |o_sq_mem_write_addr[(3+$clog2(L0_CACHE_DEPTH))+:3]);

    if (i_translation_active && o_walk_req_valid) f_walk_q <= 1;
    if (f_walk_q && i_csr_translation_flush_req) f_csr_flush_q <= 1;
    c_recovery_translation :
    cover (f_csr_flush_q && i_translation_active &&
                                    !i_csr_translation_flush_req && o_mem_rs_issue.valid);
  end
end

`ifdef WBUF_FENCE_PAIR
// Single-bus dispatch, with arbitrary gaps. The wrapper already requires
// the RS tag to equal the allocated ROB tag. With no flush or second lane,
// tags 0 and 1 select CBO.ZERO (x1) and FENCE rw,rw, respectively.
// Start with zeroed packets so neither op can carry unrelated classes.
riscv_pkg::reorder_buffer_alloc_req_t f_pair_alloc;
riscv_pkg::rs_dispatch_t f_pair_rs;
always_comb begin
  f_pair_alloc = '0;
  f_pair_rs = '0;
  if (i_alloc_req.alloc_valid) begin
    assume (i_rst_n && o_alloc_resp.alloc_ready);
    f_pair_alloc.alloc_valid = 1;
    f_pair_alloc.rs_type = riscv_pkg::RS_MEM;
    f_pair_alloc.is_store = !i_alloc_req.is_fence;
    f_pair_alloc.is_fence = i_alloc_req.is_fence;
    f_pair_alloc.insn_bits = i_alloc_req.is_fence ? 32'h0330_000f : 32'h0040_a00f;
    f_pair_alloc.pc = riscv_pkg::DdrBase + (i_alloc_req.is_fence ? 4 : 0);
    f_pair_alloc.link_addr = f_pair_alloc.pc + 4;
    f_pair_rs.valid = 1;
    f_pair_rs.rs_type = riscv_pkg::RS_MEM;
    f_pair_rs.rob_tag = riscv_pkg::ReorderBufferTagWidth'(i_alloc_req.is_fence);
    f_pair_rs.pc = f_pair_alloc.pc;
    f_pair_rs.link_addr = f_pair_alloc.link_addr;
    f_pair_rs.src1_ready = 1;
    f_pair_rs.src2_ready = 1;
    f_pair_rs.src3_ready = 1;
    if (i_alloc_req.is_fence) begin
      f_pair_rs.op = riscv_pkg::FENCE;
      f_pair_rs.mem_size = riscv_pkg::MEM_SIZE_WORD;
    end else begin
      f_pair_rs.op = riscv_pkg::CBO_ZERO;
      f_pair_rs.src1_value = riscv_pkg::DdrBase + 4096;
      f_pair_rs.mem_needs_sq = 1;
      f_pair_rs.mem_size = riscv_pkg::MEM_SIZE_BYTE;
    end
  end
  a_pair_alloc : assume (i_alloc_req == f_pair_alloc && i_alloc_req_2 == '0);
  a_pair_rs : assume (i_rs_dispatch == f_pair_rs);

  // Keep unrelated requests and completions idle. Neither dispatch time
  // nor the cycle of the owned write reply is prescribed.
  assume (!i_alloc_has_dest && !i_alloc_has_dest_2 && !i_backend_recovery_hold);
  assume (!i_checkpoint_save && !i_checkpoint_restore && !i_rob_checkpoint_valid);
  assume (!i_checkpoint_free && !i_checkpoint_free_2 && !i_commit_hold);
  assume (!i_trap_taken && !i_mret_done && !i_csr_done && !i_fence_i_sync_done);
  assume (!i_branch_update.valid && !i_walk_resp_valid && !i_lq_mem_read_valid);
  assume (!i_coh_admit_valid && !i_coh_inval_valid && !i_coh_release_valid);
  assume (!i_coherent_cut_hold && !i_coherent_store_pending && !i_coherent_sc_pending);
  assume (!i_coherent_sc_result_valid && !i_coherent_sc_write_done && !i_amo_mem_write_done);
  assume (!i_cmo_done && !i_coherent_store_push && !i_vec_inval_valid);
  assume (i_mem_rs_fu_ready && i_coherent_store_ready && i_vmem_quiet);
  if (!i_rst_n) assume (!i_sq_mem_write_done);
  assume (!i_sq_mem_write_error && i_mmu_pm_mode == riscv_pkg::EnvcfgPmmOff);
end
`endif

`ifdef WBUF_FENCE_PREFIX
// Overapproximate legal dispatch for the lower bound. Neither store lane
// can also be a jump or a serializing instruction (in particular, a JAL
// would be done at allocation). branch_resolution only updates the tag of
// a branch issuing from INT. A free update could mark a store done instead.
function automatic logic f_store_class_ok(input riscv_pkg::reorder_buffer_alloc_req_t req);
  f_store_class_ok = !req.alloc_valid || !(req.is_store || req.is_fp_store || req.is_sc) ||
      !(req.is_branch || req.is_jal || req.is_jalr || req.is_csr || req.is_wfi ||
        req.is_fence || req.is_fence_i || req.is_mret);
endfunction
always_comb begin
  a_first_store_class : assume (f_store_class_ok(i_alloc_req));
  a_second_store_class : assume (f_store_class_ok(i_alloc_req_2));
  if (i_branch_update.valid)
    a_branch_source :
    assume (o_rs_issue.valid && o_rs_issue.is_branch_class &&
            i_branch_update.tag == o_rs_issue.rob_tag);
end

// Exclude any first-lane retirement of the watched tag, even without
// testing the retiring class or the buffer count required by c_wbuf_fence.
always_ff @(posedge i_clk) begin
  if (i_rst_n && f_fence_q && o_commit_comb.valid)
    p_fence_prefix : assert (o_commit_comb.tag != f_fence_tag_q);
end
`endif
