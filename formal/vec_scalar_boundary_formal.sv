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

// Production LQ/SQ and VMT: NC/IO classification arrives on the address-update
// edge. Memory responses may be delayed indefinitely; safety assumes no
// fairness. A disjoint cached control and a younger-vector control may issue
// while the vector entry remains live.
module vec_scalar_boundary_formal #(
    parameter int unsigned ACCESS = 0,
    parameter bit OLDER = 1'b1,
    parameter bit TWO = 1'b0
) (
    input logic i_clk
);
  localparam int TW = riscv_pkg::ReorderBufferTagWidth;
  localparam int IW = $clog2(riscv_pkg::VmtDepth);
  localparam int SW = 1 + riscv_pkg::VmtPpnBits + 14;
  logic past_q = 1'b0;
  wire rst = !past_q;
  logic [5:0] step_q;
  always_ff @(posedge i_clk) begin
    past_q <= 1'b1;
    if (rst) step_q <= 0;
    else if (step_q < 40) step_q <= step_q + 1'b1;
  end
  (* anyseq *) logic release_vector, release_second;
  logic released_q, released_first_q, released_second_q;
  localparam int DoneStep =
`ifdef VSCALAR_WRAP
      12;
`else
      8;
`endif
  wire vector_done = OLDER && step_q >= DoneStep && release_vector && !released_first_q;
  wire second_done = TWO && step_q >= DoneStep && release_second && !released_second_q;
  assign released_q = released_first_q && (!TWO || released_second_q);
  always_ff @(posedge i_clk) begin
    if (rst) begin
      released_first_q  <= 1'b0;
      released_second_q <= 1'b0;
    end else begin
      if (vector_done) released_first_q <= 1'b1;
      if (second_done) released_second_q <= 1'b1;
    end
  end
`ifdef VSCALAR_WRAP
  // Two older owners straddle the ROB wrap. Recovery discards only tag 2.
  localparam int ScalarTag = 0;
  (* anyconst *) logic late;
  wire [5:0] address_step = late ? 14 : 8;
  wire [TW-1:0] head_tag = step_q <= 5 ? TW'(30) : step_q <= 7 ? TW'(31) : TW'(0);
  wire scalar_alloc = step_q == 3;
  wire partial_flush = step_q == 10;
  wire [TW-1:0] cutoff = TW'(1);
  wire [5:0] commit_step = address_step + 4;
`else
  localparam int ScalarTag   = TWO ? 2 : 1;
  wire [5:0] address_step = TWO ? 6 : 4;
  wire [TW-1:0] head_tag = (OLDER && step_q < 2) ? TW'(0) :
                          (TWO && step_q < 4) ? TW'(1) : TW'(ScalarTag);
  wire scalar_alloc = step_q == (OLDER ? address_step - 1 : 1);
  wire partial_flush = 1'b0;
  wire [TW-1:0] cutoff = '0;
  wire [5:0] commit_step = address_step + 1;
`endif
  wire [63:0] address = ACCESS == 0 ? 64'hc0000040 : ACCESS == 1 ? 64'h40000040 : 64'h80001040;
  riscv_pkg::vmt_view_t view;
  riscv_pkg::vmt_seg_t segment;
  always_comb begin
    segment = '0;
    segment.valid = 1'b1;
    segment.ppn = riscv_pkg::VmtPpnBits'(20'h80000);
    segment.s_lo = 7'd2;
    segment.s_hi = 7'd2;
  end
`ifdef VSCALAR_WRAP
  riscv_pkg::vmt_seg_t leading, trailing;
  always_comb begin
    leading = segment;
    leading.ppn = riscv_pkg::VmtPpnBits'(20'h80002);
    trailing = '0;
    if (step_q == 6) begin
      leading.ppn = riscv_pkg::VmtPpnBits'(20'h80000);
      leading.s_lo = 127;
      leading.s_hi = 127;
      trailing.valid = 1'b1;
      trailing.ppn = riscv_pkg::VmtPpnBits'(20'h80001);
      trailing.s_hi = 2;
    end
  end
`endif
  vec_vmt vmt (
      .i_clk(i_clk),
      .i_rst(rst),
`ifdef VSCALAR_WRAP
      .i_alloc_valid(step_q == 1 || step_q == 2 || step_q == 8),
      .i_alloc_tag(step_q == 1 ? TW'(30) : step_q == 2 ? TW'(31) : TW'(2)),
      .o_full(),
      .o_alloc_idx(),
      .i_commit_valid(step_q == 5 || step_q == 7),
      .i_commit_tag(step_q == 5 ? TW'(30) : TW'(31)),
`else
      .i_alloc_valid(step_q == (OLDER ? 1 : 2) || (TWO && step_q == 3)),
      .i_alloc_tag((TWO && step_q == 3) ? TW'(1) : OLDER ? TW'(0) : TW'(2)),
      .o_full(),
      .o_alloc_idx(),
      .i_commit_valid(OLDER && (step_q == 2 || (TWO && step_q == 4))),
      .i_commit_tag((TWO && step_q == 4) ? TW'(1) : TW'(0)),
`endif
      .i_flush_all(1'b0),
      .i_flush_en(partial_flush),
      .i_flush_tag(cutoff),
      .i_head_tag(head_tag),
`ifdef VSCALAR_WRAP
      .i_range_valid(step_q == 4 || step_q == 6),
      .i_range_idx(IW'(step_q == 6)),
      .i_range_seg0(leading),
      .i_range_seg1(trailing),
`else
      .i_range_valid(step_q == 3 || (TWO && step_q == 5)),
      .i_range_idx((TWO && step_q == 5) ? IW'(1) : IW'(0)),
      .i_range_seg0(segment),
      .i_range_seg1('0),
`endif
      .i_done_mask(riscv_pkg::VmtDepth'({second_done, vector_done})),
      .o_view(view),
      .o_gen(),
      .o_quiet_q()
  );
  riscv_pkg::lq_alloc_req_t   lalloc;
  riscv_pkg::sq_alloc_req_t   salloc;
  riscv_pkg::lq_addr_update_t laddr;
  riscv_pkg::sq_addr_update_t saddr;
  riscv_pkg::sq_data_update_t sdata;
  always_comb begin
    lalloc = '0;
    lalloc.valid = scalar_alloc;
    lalloc.rob_tag = TW'(ScalarTag);
    lalloc.size = riscv_pkg::mem_size_e'(2);
    salloc = '0;
    salloc.valid = scalar_alloc;
    salloc.rob_tag = TW'(ScalarTag);
    salloc.size = riscv_pkg::mem_size_e'(2);
    laddr = '0;
    laddr.valid = step_q == address_step;
    laddr.rob_tag = TW'(ScalarTag);
    laddr.address = address;
    laddr.is_mmio = ACCESS != 2;
    saddr = '0;
    saddr.valid = step_q == address_step;
    saddr.rob_tag = TW'(ScalarTag);
    saddr.address = address;
    saddr.is_mmio = ACCESS != 2;
    sdata = '0;
    sdata.valid = step_q == address_step;
    sdata.rob_tag = TW'(ScalarTag);
    sdata.data = 64'h1234;
  end
  logic load_en, store_en;
  logic [63:0] load_address, store_address;
  logic load_done_q, store_done_q;
  logic load_pending_q, store_pending_q;
  (* anyseq *) logic load_reply, store_reply;
  logic [2:0] load_id, load_id_q;
  always_ff @(posedge i_clk) begin
    if (rst) begin
      load_done_q     <= 1'b0;
      store_done_q    <= 1'b0;
      load_pending_q  <= 1'b0;
      store_pending_q <= 1'b0;
    end else begin
      load_done_q  <= load_pending_q && load_reply;
      store_done_q <= store_pending_q && store_reply;
      if (load_pending_q && load_reply) load_pending_q <= 1'b0;
      if (store_pending_q && store_reply) store_pending_q <= 1'b0;
      if (load_en) begin
        load_pending_q <= 1'b1;
        load_id_q      <= load_id;
      end
      if (store_en) store_pending_q <= 1'b1;
    end
  end
  load_queue #(
      .DEPTH(2),
      .L0_CACHE_DEPTH(8),
      .CACHE_NORMAL_MEMORY(1'b1),
      .ENABLE_SQ_FORWARD_FAST_PATH(1'b1),
      .PROBE_LAUNCH(1'b1)
  ) load_dut (
      .i_coherent_cut_hold('0),
      .i_coherent_cut_addr('0),
      .i_coherent_block_valid('0),
      .i_coherent_block_word_mask('1),
      .i_coherent_block_addr('0),
      .i_coherent_store_push('0),
      .i_coherent_store_push_addr('0),
      .i_coherent_atomic_live('0),
      .i_coherent_atomic_protected('0),
      .o_coherent_arm_valid(),
      .o_coherent_arm_tag(),
      .o_coherent_read_kind(),
      .o_coherent_read_tag(),
      .o_coherent_write_tag(),
      .o_reservation_size(),
      .i_clk(i_clk),
      .i_rst_n(!rst),
      .i_alloc(lalloc),
      .i_alloc_2('0),
      .o_full(),
      .o_full_for_2(),
      .o_dispatch_full(),
      .o_dispatch_full_for_2(),
      .i_addr_update(laddr),
      .i_vmt(view),
      .i_pre_issue_rob_tag(TW'(ScalarTag)),
      .i_pre_issue_rob_tags({8{TW'(ScalarTag)}}),
      .i_pre_issue_sel('0),
      .i_pre_issue_needs_lq(step_q == address_step - 1),
      .i_pre_issue_ready('0),
      .i_pre_issue_entry_tags('0),
      .i_pre_issue_direct('0),
      .i_pre_issue_direct_tag('0),
      .o_sq_check_valid(),
      .o_sq_check_capture_valid(),
      .o_sq_check_addr(),
      .o_sq_check_addr_b(),
      .o_sq_check_addr_c(),
      .o_sq_check_addr_d(),
      .o_sq_check_rob_tag(),
      .o_sq_check_size(),
      .i_sq_all_older_addrs_known(1'b1),
      .i_sq_forward('0),
      .o_mem_read_en(load_en),
      .o_mem_addr_valid(),
      .o_mem_read_addr(load_address),
      .o_mem_read_size(),
      .o_mem_read_id(load_id),
      .o_mem_read_no_merge(),
      .o_mem_read_is_mmio(),
      .i_mem_read_data(64'h1234),
      .i_mem_read_valid(load_done_q),
      .i_mem_read_error('0),
      .i_mem_read_is_cached(ACCESS == 2),
      .i_mem_read_id(load_id_q),
      .i_mem_bus_busy('0),
      .i_mem_request_pending('0),
      .i_cached_resp_held('0),
      .o_fu_complete(),
      .o_fu_complete_bus_error(),
      .o_fu_complete_staged(),
      .o_fu_complete_tag_next(),
      .o_fu_complete_tag_fire(),
      .o_fu_complete_tag_fired(),
      .i_adapter_result_pending('0),
      .i_result_accepted(1'b1),
      .i_rob_head_tag(head_tag),
      .o_reservation_valid(),
      .o_reservation_addr(),
      .i_sc_clear_reservation('0),
      .i_reservation_snoop_invalidate('0),
      .i_sq_empty(1'b1),
      .i_sq_committed_empty(1'b1),
      .i_trap_misaligned_accesses('0),
      .o_amo_mem_write_en(),
      .o_amo_mem_write_addr(),
      .o_amo_mem_write_data(),
      .o_amo_mem_write_is_dword(),
      .o_amo_mem_write_is_cached(),
      .i_amo_mem_write_done('0),
      .i_amo_mem_write_error('0),
      .i_flush_en(partial_flush),
      .i_flush_tag(cutoff),
      .i_flush_all('0),
      .i_full_flush('0),
      .i_early_recovery_flush('0),
      .i_cache_invalidate_valid('0),
      .i_cache_invalidate_addr('0),
      .i_cache_invalidate_block('0),
      .i_cache_store_data('0),
      .i_cache_store_strb('0),
      .i_l0_hit_allowed('0),
      .i_vec_inval_valid('0),
      .i_vec_inval_addr('0),
      .i_coh_inval_valid('0),
      .i_coh_inval_addr('0),
      .i_coh_block_valid('0),
      .i_coh_block_addr('0),
      .i_coh_admit_pulse('0),
      .i_coh_query_addr('0),
      .o_coh_query_busy(),
      .o_coh_query_held(),
      .o_coh_observe_valid(),
      .o_coh_observe_rob_tag(),
      .o_coh_observe_addr(),
      .o_empty(),
      .o_dispatch_empty(),
      .o_count(),
      .o_dispatch_count(),
      .o_l0_hit(),
      .o_l0_fill(),
      .o_mem_outstanding(),
      .o_head_load_addr_pending(),
      .o_head_load_sq_disambig(),
      .o_head_load_bus_blocked(),
      .o_head_load_cdb_wait(),
      .o_head_load_post_lq(),
      .o_head_load_bb_bus_busy(),
      .o_head_load_bb_sq_wait(),
      .o_head_load_bb_staging(),
      .o_head_load_bbs_other_in_staging(),
      .o_head_load_bbs_launch_gated(),
      .o_head_load_bbs_capture_gap()
  );
  store_queue #(
      .DEPTH(4),
      .CACHE_NORMAL_MEMORY(1'b1),
      .PRECISE_UNCACHED(1'b1)
  ) store_dut (
      .o_cmo_valid(),
      .o_cmo_kind(),
      .o_cmo_addr(),
      .i_cmo_ready('0),
      .i_cmo_done('0),
      .i_coherent_store_pending('0),
      .i_coherent_store_ready(1'b1),
      .i_coherent_sc_pending('0),
      .i_coherent_sc_tag('0),
      .o_coherent_write_sc(),
      .o_coherent_write_zero(),
      .o_coherent_write_more(),
      .o_coherent_next_same(),
      .o_coherent_write_tag(),
      .i_clk(i_clk),
      .i_rst_n(!rst),
      .i_alloc(salloc),
      .i_alloc_2('0),
      .o_full(),
      .o_full_for_2(),
      .o_dispatch_full(),
      .o_dispatch_full_for_2(),
      .i_early_addr_update('0),
      .i_early_addr_update_2('0),
      .i_early_addr_hi('0),
      .i_early_addr_hi_2('0),
      .i_early_addr_capture_valid('0),
      .i_early_addr_capture_valid_2('0),
      .i_addr_update(saddr),
      .i_vmt(view),
      .i_addr_update_capture_valid(saddr.valid),
      .i_data_update(sdata),
      .i_data_update_capture_valid(sdata.valid),
      .i_commit_valid(ACCESS == 2 && step_q == commit_step),
      .i_commit_rob_tag(TW'(ScalarTag)),
      .i_commit_valid_comb(ACCESS == 2 && step_q == commit_step),
      .i_commit_valid_2('0),
      .i_commit_rob_tag_2('0),
      .i_commit_valid_comb_2('0),
      .i_commit_valid_scan(ACCESS == 2 && step_q == commit_step),
      .i_commit_valid_scan_2('0),
      .i_sq_check_capture_valid('0),
      .i_sq_check_addr('0),
      .i_sq_check_addr_b('0),
      .i_sq_check_addr_c('0),
      .i_sq_check_addr_d('0),
      .i_sq_check_rob_tag('0),
      .i_sq_check_size(riscv_pkg::MEM_SIZE_BYTE),
      .o_sq_all_older_addrs_known(),
      .o_sq_forward(),
      .o_mem_write_en(store_en),
      .o_mem_write_addr(store_address),
      .o_mem_write_data(),
      .o_mem_write_byte_en(),
      .o_mem_write_size(),
      .o_mem_write_buffered(),
      .o_mem_write_is_mmio(),
      .o_mem_write_is_cached(),
      .i_mem_write_done(store_done_q),
      .i_mem_write_error('0),
      .o_uncached_store_pending(),
      .i_uncached_store_shield(1'b1),
      .i_head_side_effects_allowed(1'b1),
      .i_uncached_sc_success('0),
      .i_uncached_sc_tag('0),
      .o_uncached_store_complete(),
      .o_uncached_store_wakeup_valid(),
      .i_uncached_store_result_ready(1'b1),
      .o_cache_invalidate_valid(),
      .o_cache_invalidate_addr(),
      .o_cache_invalidate_block(),
      .o_cache_store_writethrough(),
      .i_rob_head_tag(head_tag),
      .i_flush_en(partial_flush),
      .i_flush_tag(cutoff),
      .i_flush_all('0),
      .i_flush_after_head_commit('0),
      .i_sc_discard('0),
      .i_sc_discard_rob_tag('0),
      .o_empty(),
      .o_dispatch_empty(),
      .o_committed_empty(),
      .o_committed_empty_rob(),
      .o_committed_empty_trap(),
      .o_committed_empty_lq(),
      .o_count(),
      .o_dispatch_count()
  );
  // The cached single-owner control must issue before slot zero drains.
  // In the wrap model a second owner overlaps this cached address.
  riscv_pkg::vmt_entry_t first_owner;
  assign first_owner = view[0+:riscv_pkg::VmtEntryBits];
  wire live_owner = first_owner.live && first_owner.range_known &&
      first_owner.retired == OLDER && !vector_done && !released_first_q;
  wire issue_window = !OLDER ? live_owner :
      ACCESS == 2 ? (TWO || live_owner) : released_q;
  always_ff @(posedge i_clk) begin
    if (!rst) begin
      if (load_en) p_load_address : assert (load_address == address);
      if (store_en) p_store_address : assert (store_address == address);
      c_load_released : cover (load_en && issue_window);
      c_store_released : cover (store_en && issue_window);
    end
  end
  if (TWO) begin : gen_two_owners
    always_ff @(posedge i_clk) begin
      if (!rst) begin
        c_one_completion_still_holds :
        cover (step_q >= 12 && (released_first_q != released_second_q) && !load_en && !store_en);
      end
    end
  end
  if (OLDER && ACCESS != 2) begin : gen_maturation_cover
    always_ff @(posedge i_clk) begin
      if (!rst) begin
        if (!released_q) begin
          p_no_alias_load : assert (!load_en);
          p_no_alias_store : assert (!store_en);
        end
        c_mature_held : cover (step_q == 12 && !released_q && !load_en && !store_en);
      end
    end
  end

`ifdef VSCALAR_WRAP
wire last_done = !released_q && (released_first_q || vector_done) &&
                               (released_second_q || second_done);
wire must_hold = ACCESS == 2 ? !released_second_q : !released_q;
logic saw_l, saw_s;
always_ff @(posedge i_clk) begin
  if (rst) begin
    saw_l <= 0;
    saw_s <= 0;
  end else begin
    saw_l <= saw_l || load_en;
    saw_s <= saw_s || store_en;
    if (must_hold) begin
      p_wait_l: assert (!load_en);
      p_wait_s: assert (!store_en);
    end
    c_wrap: cover (step_q == 4 && head_tag == 30 && ScalarTag == 0);
    c_first: cover (released_first_q && second_done);
    c_second: cover (released_second_q && vector_done);
    c_last_addr: cover (laddr.valid && saddr.valid && last_done);
    c_retry_l: cover (!late && step_q > 10 && !must_hold && load_en && !saw_l);
    c_retry_s: cover (!late && step_q > 10 && !must_hold && store_en && !saw_s);
  end
end
`endif

endmodule
