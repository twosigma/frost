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

// Checks the preselected mperfdata/mperfdatah half (PreselectCsrHalf in
// perf_counter_aggregator, UsePerfCsrHalf in csr_file) against the full-width
// read. Two csr_file instances, with and without UsePerfCsrHalf, share one
// aggregator and take their accesses from a real commit_bus_pipeline, including
// its same-cycle flush mask. The full-width instance gets the inverted half, so
// the equality checks also show that it ignores i_perf_counter_csr_half.
// A third instance enables vector completion for flags concurrent with frm
// and unrelated CSR commits. Both original scalar configurations stay intact.
module perf_csr_half_test_harness #(
    parameter int unsigned PERF_COUNTERS = 1
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_flush,
    input logic i_raw_valid,
    input logic i_raw_is_csr,
    input logic i_raw_exception,
    input logic [11:0] i_raw_address,
    input logic [2:0] i_raw_op,
    input logic [4:0] i_raw_rd,
    input logic [63:0] i_raw_value,
    input logic [63:0] i_wrapper_data,
    input logic i_dispatch_event,
    input logic i_cache_access,
    input logic [cache_perf_pkg::MissOutstandingBits-1:0] i_l1d_misses,
    input logic [4:0] i_vec_fp_flags,
    input logic i_vec_fp_flags_valid,
    input logic [4:0] i_fp_flags,
    input logic i_fp_flags_valid,
    input logic [63:0] i_mtime,
    input logic [1:0] i_hpm_branches,
    input logic [1:0] i_hpm_mispredicts,
    input logic [3:0] i_hpm_events,
    // {SFENCE.VMA invalidate start, walker busy} for selectors 17 and 16.
    input logic [1:0] i_hpm_translation_events,
    // {L2 prefetch miss, L2 demand miss, L1I refill} for selectors 21..19.
    input logic [2:0] i_hpm_refill_events,
    input logic [1:0] i_hpm_instret,
    input logic i_mret,
    input logic i_sret,
    input logic i_trap,
    input logic i_trap_to_s,
    input logic [63:0] i_trap_pc,
    input logic [63:0] i_trap_cause,
    input logic [63:0] i_trap_value,
    input riscv_pkg::interrupt_t i_interrupts,
    input logic i_seip_line,
    output logic [63:0] o_mstatus,
    output logic [riscv_pkg::CounterMaskBits-1:0] o_counter_blocked,
    output logic [1:0] o_priv,
    // One data-mode register and six queue copies in each CSR instance.
    output logic [20:0] o_data_modes,
    output logic o_lcof_pending,
    output logic o_mideleg_lcof,
    output logic [63:0] o_mie,
    output logic [63:0] o_reference,
    output logic [63:0] o_candidate,
    output logic [63:0] o_vector,
    output logic o_rd_we,
    output logic [4:0] o_rd,
    output logic [63:0] o_rd_value,
    output logic [63:0] o_reference_comb,
    output logic [63:0] o_candidate_comb,
    output logic [63:0] o_perf_data,
    output logic [31:0] o_perf_half,
    output logic [11:0] o_commit_address,
    output logic o_read_enable,
    output logic [7:0] o_selector,
    output logic o_capture,
    output logic o_previous
);

`ifndef SYNTHESIS
  logic reset_seen_q = 1'b0;
  always_ff @(posedge i_clk) if (i_rst) reset_seen_q <= 1'b1;
`endif
  riscv_pkg::reorder_buffer_commit_t raw_commit, commit_q;
  riscv_pkg::reorder_buffer_alloc_req_t allocation;
  cache_perf_pkg::cache_perf_events_t cache_events;
  logic commit_valid;
  logic [63:0] read_comb[3];
  // The registered read value: with RVY a capability-wide value, whose
  // address half is compared (the profiling CSRs are not capabilities).
  logic [riscv_pkg::ValW-1:0] read_data[3];
  logic [7:0] selectors[3];
  logic captures[3], previous[3];
  logic [31:0] counter_count;
  logic [riscv_pkg::CounterMaskBits-1:0] counter_blocked[3];
  assign o_counter_blocked = counter_blocked[0];
  logic [1:0] priv[3];
  logic lcof_pending[3], mideleg_lcof[3];
  logic [63:0] mie[3], mstatus[3];
  assign o_mstatus = mstatus[0];
  assign o_priv = priv[0];
  assign o_lcof_pending = lcof_pending[0];
  assign o_mideleg_lcof = mideleg_lcof[0];
  assign o_mie = mie[0];

  always_comb begin
    raw_commit = '0;
    raw_commit.valid = i_raw_valid;
    raw_commit.is_csr = i_raw_is_csr;
    raw_commit.exception = i_raw_exception;
    raw_commit.csr_addr = i_raw_address;
    raw_commit.csr_op = i_raw_op;
    raw_commit.value = riscv_pkg::ValW'(i_raw_value);
    raw_commit.dest_reg = i_raw_rd;
    raw_commit.dest_valid = |i_raw_rd;
    allocation = '0;
    allocation.alloc_valid = i_dispatch_event;
    cache_events = '0;
    cache_events.hierarchy.l1i.access = i_cache_access;
    cache_events.hierarchy.l1d.miss_outstanding = i_l1d_misses;
  end
  assign o_read_enable = commit_valid && commit_q.is_csr && !commit_q.exception;
  assign o_commit_address = commit_q.csr_addr;
  assign o_reference = read_data[0][63:0];
  assign o_candidate = read_data[1][63:0];
  assign o_vector = read_data[2][63:0];
  assign o_reference_comb = read_comb[0];
  assign o_candidate_comb = read_comb[1];
  assign o_selector = selectors[0];
  assign o_capture = captures[0];
  assign o_previous = previous[0];
  commit_bus_pipeline u_commit (
      .i_clk(i_clk),
      .i_rst_n(!i_rst),
      .i_flush_all(i_flush),
      .i_commit_bus(raw_commit),
      .i_commit_bus_2('0),
      .o_commit_bus_q(commit_q),
      .o_commit_bus_q_valid(commit_valid),
      .o_commit_bus_q_valid_raw(),
      .o_commit_q_dest_valid(),
      .o_commit_q_dest_rf(),
      .o_commit_q_dest_reg(),
      .o_commit_q_tag(),
      .o_commit_q_is_sc(),
      .o_commit_q_is_store_like(),
      .o_commit_q_sc_failed(),
      .o_commit_bus_2_q(),
      .o_commit_bus_2_q_valid(),
      .o_commit_bus_2_q_valid_raw(),
      .o_commit_q_2_dest_valid(),
      .o_commit_q_2_dest_rf(),
      .o_commit_q_2_dest_reg(),
      .o_commit_q_2_tag(),
      .o_commit_q_2_is_store_like()
  );
  // Match the wrapper's registered commit qualification. A nonzero CSR
  // destination exercises the real one-cycle writeback from the vector file.
  riscv_pkg::reorder_buffer_commit_t qualified;
  logic [riscv_pkg::ValW-1:0] rd_value;
  assign o_rd_value = rd_value[63:0];
  always_comb begin
    qualified = commit_q;
    qualified.valid = commit_valid;
  end
  commit_actions u_actions (
      .i_clk,
      .i_rst,
      .i_rob_commit(qualified),
      .i_rob_commit_2('0),
      .i_rob_commit_valid(commit_valid),
      .i_csr_read_data(read_data[2]),
      .i_retired_without_commit(1'b0),
      .o_port0_int_we(o_rd_we),
      .o_port0_int_addr(o_rd),
      .o_port0_int_data(rd_value),
      .o_port0_fp_we(),
      .o_port0_fp_addr(),
      .o_port0_fp_data(),
      .o_port1_int_we(),
      .o_port1_int_addr(),
      .o_port1_int_data(),
      .o_port1_fp_we(),
      .o_port1_fp_addr(),
      .o_port1_fp_data(),
      .o_csr_commit_fire(),
      .o_csr_wb_pending(),
      .o_vld(),
      .o_pc_vld(),
      .o_instruction_retired_count()
  );
  // Profiling events on the HPM counters: instance 0's per-counter index
  // drives the aggregator's HPM routing, and all instances count its pulses.
  logic [riscv_pkg::HpmCounterLast-3:0][7:0] hpm_perf_select[3];
  logic [riscv_pkg::HpmCounterLast-3:0] hpm_perf_event;
  logic unused_hpm_perf_select;
  assign unused_hpm_perf_select = ^{hpm_perf_select[1], hpm_perf_select[2]};
  perf_counter_aggregator #(
      .PreselectCsrHalf(1'b1)
  ) u_perf (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_rob_alloc_req(allocation),
      .i_dispatch_fire_2('0),
      .i_if_width_events('0),
      .i_mem_rs_two_ready_one_issued('0),
      .i_cdb_oversubscribed('0),
      .i_dispatch_status('0),
      .i_rob_commit_comb(raw_commit),
      .i_flush_pipeline(i_flush),
      .i_post_flush_holdoff_q('0),
      .i_csr_in_flight('0),
      .i_csr_wb_pending('0),
      .i_serializing_alloc_fire('0),
      .i_front_end_cf_serialize_stall('0),
      .i_rob_empty('0),
      .i_disable_branch_prediction_ooo('0),
      .i_disable_branch_prediction('0),
      .i_prediction_fence_branch('0),
      .i_prediction_fence_jal('0),
      .i_prediction_fence_indirect('0),
      .i_cache_perf_events(cache_events),
      .i_perf_counter_select(selectors[0]),
      .i_perf_snapshot_capture(captures[0]),
      .i_perf_cache_previous_select(previous[0]),
      .i_wrapper_perf_counter_data(i_wrapper_data),
      .o_wrapper_perf_counter_select(),
      .o_perf_counter_data_q(o_perf_data),
      .o_perf_counter_csr_half_q(o_perf_half),
      .o_perf_counter_count(counter_count),
      .i_wrapper_perf_event_pulse_q('0),
      .i_hpm_perf_event_select(hpm_perf_select[0]),
      .o_hpm_perf_event_q(hpm_perf_event)
  );
  for (genvar k = 0; k < 3; k++) begin : gen_csr
    csr_file #(
        .UsePerfCsrHalf(k == 1),
        .VECTOR(k == 2),
        .PERF_COUNTERS(PERF_COUNTERS)
    ) u_csr (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_csr_read_enable(o_read_enable),
        .i_csr_address(commit_q.csr_addr),
        .i_csr_op(commit_q.csr_op),
        .i_csr_write_data(commit_q.value[riscv_pkg::XLEN-1:0]),
        .i_csr_write_enable(o_read_enable),
        .o_csr_read_data(read_data[k]),
        .o_csr_read_data_comb(read_comb[k]),
        .i_instruction_retired_count(i_hpm_instret),
        .i_branch_retired_count(i_hpm_branches),
        .i_branch_mispredict_count(i_hpm_mispredicts),
        .i_itlb_miss(i_hpm_events[0]),
        .i_dtlb_miss(i_hpm_events[1]),
        .i_l1d_miss(i_hpm_events[2]),
        .i_sq_full_stall(i_hpm_events[3]),
        .i_walk_busy(i_hpm_translation_events[0]),
        .i_sfence_tlb_flush(i_hpm_translation_events[1]),
        .i_l1i_refill(i_hpm_refill_events[0]),
        .i_l2_demand_miss(i_hpm_refill_events[1]),
        .i_l2_prefetch_miss(i_hpm_refill_events[2]),
        .i_hpm_perf_event(hpm_perf_event),
        .o_hpm_perf_event_select(hpm_perf_select[k]),
        .i_interrupts(i_interrupts),
        .i_mtime(i_mtime),
        .i_seip_line(i_seip_line),
        .o_m_iselect(),
        .o_s_iselect(),
        .o_m_select_onehot(),
        .o_s_select_onehot(),
        .i_m_ireg('0),
        .i_s_ireg('0),
        .i_m_topei('0),
        .i_s_topei('0),
        .o_m_ireg_we(),
        .o_s_ireg_we(),
        .o_m_topei_claim(),
        .o_s_topei_claim(),
        .o_ireg_keep(),
        .o_ireg_set(),
        .o_mireg_illegal(),
        .o_sireg_illegal(),
        .o_stopei_illegal(),
        .o_stateen_blocked(),
        .o_mstatus_vs_off(),
        .o_rvy_tidc_blocked(),
        .o_rvy_mtvec_cap(),
        .o_rvy_stvec_cap(),
        .o_rvy_mepc_cap(),
        .o_rvy_sepc_cap(),
        .o_rvy_dpc_cap(),
`ifdef FROST_RVY_HYBRID
        .o_rvy_y_enabled(),
        .o_rvy_ddc_acc(),
        .o_rvy_ddc_yauth(),
        .o_rvy_ddc_settling(),
        .o_rvy_drootc_int(),
`endif
        .i_trap_taken(i_trap),
        .i_trap_to_s(i_trap_to_s),
        .i_trap_pc(i_trap_pc),
        .i_trap_cause(i_trap_cause),
        .i_trap_value(i_trap_value),
        .i_trap_save_m(i_trap && !i_trap_to_s),
        .i_trap_save_s(i_trap && i_trap_to_s),
        .i_trap_enter_d('0),
        .i_mret_taken(i_mret),
        .i_sret_taken(i_sret),
        .i_trap_to_d('0),
        .i_trap_dbg_cause('0),
        .i_dret_taken('0),
        .o_vec_vl(),
        .o_vec_vtype(),
        .o_vec_altfmt(),
        .o_vec_vstart(),
        .o_vec_vxrm(),
        .i_vtox_commit(1'b0),
        .i_vec_vxsat_set(1'b0),
        .i_vec_fp_flags_valid(i_vec_fp_flags_valid),
        .i_vec_fp_flags(i_vec_fp_flags),
        .i_dbg_data('0),
        .o_dbg_data_we(),
        .o_dbg_data_wdata(),
        .o_mstatus(mstatus[k]),
        .o_mie(mie[k]),
        .o_mtvec(),
        .o_mtvec_traps_misaligned(),
        .o_mepc(),
        .o_stvec(),
        .o_sepc(),
        .o_mstatus_mie_direct(),
        .o_sstatus_sie_direct(),
        .o_medeleg(),
        .o_mideleg_s(),
        .o_s_pending(),
        .o_lcof_pending(lcof_pending[k]),
        .o_mideleg_lcof(mideleg_lcof[k]),
        .o_priv(priv[k]),
        .o_mcounteren(),
        .o_scounteren(),
        .o_counter_blocked(counter_blocked[k]),
        .o_stimecmp_blocked(),
        .o_sret_illegal(),
        .o_sfence_illegal(),
        .o_wfi_illegal(),
        .o_priv_is_u(),
        .o_csr_translation_flush_req(),
        .o_csr_tlb_flush_all_req(),
        .o_mmu_asid(),
        .o_fetch_asid(),
        .o_translation_active(o_data_modes[7*k]),
        .o_queue_translation_active(o_data_modes[7*k+1+:6]),
        .o_mmu_sum(),
        .o_mmu_mxr(),
        .o_mmu_eff_priv_u(),
        .o_mmu_yrge(),
        .o_mmu_uyrg(),
        .o_mmu_syrg(),
        .o_mmu_pm_mode(),
        .o_fetch_translation_active(),
        .o_fetch_priv_u(),
        .o_satp_root_ppn(),
        .o_menvcfg_pbmte(),
        .o_mstatus_fs_off(),
        .o_cbo_zero_illegal(),
        .o_cbo_cf_illegal(),
        .o_cbo_inval_illegal(),
        .o_cbo_inval_flush(),
        .o_wrs_nto_illegal(),
        .o_debug_mode(),
        .o_dcsr_step(),
        .o_dcsr_ebreak(),
        .o_dpc(),
        .i_fp_flags(riscv_pkg::fp_flags_t'(i_fp_flags)),
        .i_fp_flags_valid(i_fp_flags_valid),
        .i_fp_dest_write('0),
        .i_fp_flags_wb_valid(i_fp_flags_valid),
        .i_fp_flags_ma('0),
        .i_fp_flags_ma_valid('0),
        .o_frm(),
        .o_perf_counter_select(selectors[k]),
        .o_perf_snapshot_capture(captures[k]),
        .o_perf_cache_previous_select(previous[k]),
        .i_perf_counter_data(o_perf_data),
        .i_perf_counter_csr_half((k == 1) ? o_perf_half : ~o_perf_half),
        .i_perf_counter_count(counter_count)
    );
  end

`ifndef SYNTHESIS
  // After reset, the scalar CSR files must agree on the combinational
  // and registered read data and on the counter select, capture, and bank-select
  // outputs. On a committing read of mperfdata or mperfdatah, the preselected
  // half must equal that half of the aggregator's 64-bit value. o_read_enable
  // is the same expression as the core's csr_commit_fire (commit_actions).
  always @(posedge i_clk) begin
    if (reset_seen_q && !i_rst) begin
      assert (read_comb[0] == read_comb[1]);
      assert (read_data[0] == read_data[1]);
      assert (selectors[0] == selectors[1]);
      assert (captures[0] == captures[1]);
      assert (previous[0] == previous[1]);
      assert (mstatus[0] == mstatus[1]);
      assert (lcof_pending[0] == lcof_pending[1]);
      if (o_read_enable && commit_q.csr_addr == riscv_pkg::CsrMperfData)
        assert (o_perf_half == o_perf_data[31:0]);
      if (o_read_enable && commit_q.csr_addr == riscv_pkg::CsrMperfDataH)
        assert (o_perf_half == o_perf_data[63:32]);
    end
  end
`endif
endmodule
