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

// One vlse32.v v8, (x10), x11 at LMUL 8 on the head translation unit with
// STRIDE_SPAN = 1. The base, the stride and vl are symbolic, and the address
// is untranslated or an Sv39 address in the low half.
//
// The load retires as one span exactly when the stride is eight bytes, the
// base is word aligned, vl is not zero and every byte lies in one page. That
// span names every element, orders scalar accesses against its first to its
// last sector, and loads nothing when its page faults; the fault then reports
// the base address and element 0. Every other nonempty load takes the element
// and sector run, whose descriptors name each element once, in ascending
// order. An empty load has no descriptor and publishes two invalid segments.
//
// The page walker, the CDB, the store queue, older vector work, the memory
// unit and the ROB answer after any number of cycles, and early preparation
// and admission are free in every cycle. The base page and the other pages
// fault independently under translation. All memory is cached. Flushes,
// interrupts, a nonzero vstart, pointer masking and TLB invalidation are
// outside this proof.
module vec_head_stride_span_formal #(
    parameter int unsigned VLEN = 128,
    // These split the search into loads that must retire as one span and the
    // others, and into untranslated and translated addresses.
    parameter bit SPAN_ONLY = 1'b0,
    parameter bit RUN_ONLY = 1'b0,
    parameter bit BARE_ONLY = 1'b0,
    parameter bit SV39_ONLY = 1'b0
) (
    input logic i_clk,
    input logic i_rst,
    // Free in every cycle
    input logic grant,
    input logic walk_ready,
    input logic walk_valid,
    input logic vmu_done,
    input logic commit_valid,
    input logic sq_empty,
    input logic vec_idle,
    input logic prepare,
    input logic span_admit,
    // Sampled during reset and held
    input logic [63:0] base,
    input logic [63:0] stride,
    input logic [15:0] vl,
    input logic [15:0] watch,
    input logic translate,
    input logic page_faults,
    input logic other_faults,
    input logic clear_late,
    input logic [11:0] ppn_low,
    input logic [11:0] other_ppn_low
);
  localparam int unsigned PpnBits = riscv_pkg::VmtPpnBits;
  localparam int unsigned VpnBits = riscv_pkg::Sv39VpnBits;
  localparam logic [riscv_pkg::ReorderBufferTagWidth-1:0] Tag = 3;
  localparam logic [15:0] VlMax = 16'(VLEN / 4);

  // ---------------------------------------------------------------------
  // The load
  // ---------------------------------------------------------------------
  logic [63:0] base_q, stride_q;
  logic [15:0] vl_q, watch_q;
  logic translate_q, page_faults_q, other_faults_q, clear_late_q;
  logic [11:0] ppn_q, other_ppn_q;
  // The last byte's offset from the start of the base's page at stride 8
  logic [16:0] last_byte;
  logic span_form;
  logic [PpnBits-1:0] base_ppn;
  assign last_byte = 17'(base_q[11:0]) + (17'(vl_q - 16'd1) << 3) + 17'd3;
  assign span_form = (vl_q != 16'd0) && (stride_q == 64'd8) && (base_q[1:0] == 2'b00) &&
      (last_byte < 17'd4096);
  assign base_ppn = translate_q ? PpnBits'({8'h83, ppn_q}) : base_q[12+:PpnBits];

  // ---------------------------------------------------------------------
  // The head unit
  // ---------------------------------------------------------------------
  logic past = 1'b0;
  logic done_q, registered_q, retired_q, faulted_q, walking_q, busy_q, descriptor_q, early_q;
  logic [15:0] next_elem_q;
  logic [VpnBits-1:0] walk_vpn, walk_vpn_q;
  logic walk_req, rf_read_en, cdb_done, uncached;
  logic [4:0] rf_addr, vd;
  logic range_valid, desc_valid, run_element, run_sector, stride2, is_store, free_vmt;
  logic retire_vload, retire_vstore, fault_vstart_valid;
  logic [PpnBits-1:0] ppn0;
  logic [11:0] offset;
  logic [15:0] first, last, fault_vstart;
  logic [1:0] eew;
  logic [VLEN-1:0] active_mask;
  riscv_pkg::vmt_seg_t range0, range1, seg0, seg1, span_range;
  riscv_pkg::fu_complete_t complete;
  riscv_pkg::ptw_resp_t walk_resp;

  // The sectors a span of this load reaches
  always_comb begin
    span_range = '0;
    span_range.valid = 1'b1;
    span_range.ppn = base_ppn;
    span_range.s_lo = base_q[11:5];
    span_range.s_hi = last_byte[11:5];
  end

  // A walk answers for the page it accepted. Each page maps to cached memory.
  always_comb begin
    walk_resp = '0;
    walk_resp.vpn = walk_vpn_q;
    walk_resp.perm_r = 1'b1;
    walk_resp.perm_w = 1'b1;
    walk_resp.perm_d = 1'b1;
    if (walk_vpn_q == base_q[12+:VpnBits]) begin
      walk_resp.ppn = 44'({8'h83, ppn_q});
      walk_resp.fault_kind = page_faults_q ? riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE;
    end else begin
      walk_resp.ppn = 44'({8'h83, other_ppn_q});
      walk_resp.fault_kind = other_faults_q ? riscv_pkg::DFAULT_PAGE : riscv_pkg::DFAULT_NONE;
    end
  end

  vec_head_mmu #(
      .VLEN       (VLEN),
      .STRIDE_SPAN(1'b1)
  ) dut (
      .i_clk,
      .i_rst,
      .i_head_tag               (Tag),
      .i_rob_empty              (1'b0),
      .i_head_safe              (1'b1),
      .i_head_is_vmem           (!(clear_late_q ? registered_q : done_q)),
      .i_head_insn              (32'h0ab5_6407),
      .i_head_vmt_idx           ('0),
      .i_flush_all              (1'b0),
      .i_fatal_stop             (1'b0),
      .i_commit_valid           (commit_valid),
      .i_commit_tag             (Tag),
      .i_commit_exception       (1'b0),
      .i_vec_idle               (vec_idle),
      .i_prepare_enable         (prepare),
      .i_span_admit             (span_admit),
      .o_desc_reserved          (),
      .i_older_vec_store_busy   (1'b0),
      .i_vcfg_commit_valid      (1'b0),
      .i_vl_trim_pending        (1'b0),
      .i_flush_en               (1'b0),
      .i_csr_wb_pending         (1'b0),
      .i_sq_committed_empty     (sq_empty),
      .i_int_take_armed         (1'b0),
      .i_vl                     (vl_q),
      .i_vtype                  (9'h13),
      .i_vstart                 (16'd0),
      .o_rf_read_en             (rf_read_en),
      .o_rf_read_addr           (rf_addr),
      .i_rf_read_data           ((rf_addr == 5'd10) ? base_q : (rf_addr == 5'd11) ? stride_q : '0),
      .o_vrf_read_req           (),
      .i_vrf_read_grant         (1'b1),
      .o_vrf_read_en            (),
      .o_vrf_read_addr          (),
      .i_vrf_read_data          ('1),
      .i_translate              (translate_q),
      .i_eff_priv_u             (1'b0),
      .i_sum                    (1'b0),
      .i_mxr                    (1'b0),
      .i_pm_mode                (riscv_pkg::EnvcfgPmmOff),
      .i_tlb_invalidate         (1'b0),
      .o_walk_req_valid         (walk_req),
      .i_walk_req_ready         (walk_ready),
      .o_walk_vpn               (walk_vpn),
      .i_walk_resp_valid        (walk_valid),
      .i_walk_resp              (walk_resp),
      .o_vmt_range_valid        (range_valid),
      .o_vmt_range_idx          (),
      .o_vmt_range_seg0         (range0),
      .o_vmt_range_seg1         (range1),
      .o_zero_vmt_done_valid    (),
      .o_zero_vmt_done_idx      (),
      .i_grant                  (grant),
      .o_vhead_complete         (complete),
      .o_cdb_done               (cdb_done),
      .o_cdb_done_tag           (),
      .o_pmu_active             (),
      .o_pmu_wait               (),
      .o_pmu_run                (),
      .o_vmem_head_shield       (),
      .o_vmem_head_fault        (),
      .o_vmem_fault_vstart_valid(fault_vstart_valid),
      .o_vmem_fault_vstart      (fault_vstart),
      .o_retire_vload           (retire_vload),
      .o_retire_vstore          (retire_vstore),
      .o_vmem_vs_dirty          (),
      .o_vl_trim_valid          (),
      .o_vl_trim                (),
      .o_desc_valid             (desc_valid),
      .o_desc_ppn0              (ppn0),
      .o_desc_ppn1              (),
      .o_desc_page_offset       (offset),
      .o_desc_first_elem        (first),
      .o_desc_last_elem         (last),
      .o_desc_eew_log2          (eew),
      .o_desc_run_element       (run_element),
      .o_desc_run_sector        (run_sector),
      .o_desc_stride2           (stride2),
      .o_desc_active_mask       (active_mask),
      .o_desc_is_store          (is_store),
      .o_desc_vd_vs3            (vd),
      .o_desc_vmt_idx           (),
      .o_desc_free_vmt_on_done  (free_vmt),
      .o_desc_seg0              (seg0),
      .o_desc_seg1              (seg1),
      .i_vmu_done               (vmu_done),
      .i_vmu_fatal              (1'b0),
      .o_unc_req_valid          (uncached),
      .i_unc_port_ready         (1'b1),
      .i_unc_resp_valid         (1'b0),
      .i_unc_resp_error         (1'b0),
      .i_unc_resp_data          ('0)
  );

  // A descriptor outside a run is the span.
  logic span;
  assign span = desc_valid && !run_element && !run_sector;

  // ---------------------------------------------------------------------
  // Environment
  // ---------------------------------------------------------------------
  always_comb begin
    assume (i_rst == !past);
    assume (vl <= VlMax);
    // 16 MiB of cached memory without translation, or an address whose upper
    // bits repeat bit 38 = 0. A page can only fault under translation.
    assume (translate ? (base[63:38] == '0) :
            (base[63:24] == 40'h83 && !page_faults && !other_faults));
    if (past) begin
      assume (span_form || !SPAN_ONLY);
      assume (!span_form || !RUN_ONLY);
      assume (!translate_q || !BARE_ONLY);
      assume (translate_q || !SV39_ONLY);
    end
    // Answers follow their requests. The ROB retires a completed load once
    // unless it completed with an exception.
    assume (!walk_valid || walking_q);
    assume (!vmu_done || busy_q);
    assume (!commit_valid || (registered_q && !retired_q && !faulted_q));
  end

  always_ff @(posedge i_clk) begin
    past <= 1'b1;
    if (i_rst) begin
      {done_q, registered_q, retired_q, faulted_q} <= '0;
      {walking_q, busy_q, descriptor_q, early_q} <= '0;
      next_elem_q <= '0;
      base_q <= base;
      stride_q <= stride;
      vl_q <= vl;
      watch_q <= watch;
      translate_q <= translate;
      page_faults_q <= page_faults;
      other_faults_q <= other_faults;
      clear_late_q <= clear_late;
      ppn_q <= ppn_low;
      other_ppn_q <= other_ppn_low;
    end else begin
      if (walk_req && walk_ready) begin
        walking_q  <= 1'b1;
        walk_vpn_q <= walk_vpn;
      end else if (walk_valid) begin
        walking_q <= 1'b0;
      end
      if (cdb_done) done_q <= 1'b1;
      registered_q <= done_q;
      if (commit_valid) retired_q <= 1'b1;
      if (complete.valid && complete.exception) faulted_q <= 1'b1;
      if (desc_valid) begin
        descriptor_q <= 1'b1;
        next_elem_q  <= last + 16'd1;
      end
      busy_q <= desc_valid || (busy_q && !vmu_done);
      if (rf_read_en && !vec_idle) early_q <= 1'b1;
    end
  end

  // ---------------------------------------------------------------------
  // Properties
  // ---------------------------------------------------------------------
  logic range_seen_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) range_seen_q <= 1'b0;
    else if (range_valid) range_seen_q <= 1'b1;
  end

  always_ff @(posedge i_clk) begin
    if (!i_rst) begin
      // Descriptors name the elements once each, from element 0. A run's
      // descriptor waits for the memory unit.
      if (desc_valid) begin
        p_order : assert (first == next_elem_q && last >= first && last < vl_q && !is_store);
        p_memory_unit_free : assert (!busy_q || span);
      end
      // The span is the only descriptor. It leaves at retirement and names
      // every element, the base address and the load's sectors.
      if (span) begin
        p_span_form : assert (span_form && !descriptor_q && commit_valid && retire_vload);
        p_span_elements :
        assert (first == 16'd0 && last == vl_q - 16'd1 && eew == 2'd2 && stride2 && vd == 5'd8);
        if (watch_q < vl_q) p_span_mask : assert (active_mask[watch_q[$clog2(VLEN)-1:0]]);
        p_span_address : assert (ppn0 == base_ppn && offset == base_q[11:0]);
        p_span_range : assert (seg0 == span_range && !seg1.valid && free_vmt);
        p_span_walked : assert (!translate_q || !page_faults_q);
      end
      // A load of the span form never takes the run, and its data is
      // requested as it retires. Any other load ends after its last element.
      if (desc_valid && !span) p_run_form : assert (!span_form);
      if (commit_valid && span_form) p_span_retires : assert (span);
      if (commit_valid && !span_form) p_run_complete : assert (next_elem_q == vl_q);
      // A successful span publishes its range once before completion. An
      // empty load publishes invalid segments for the same handshake.
      if (range_valid) begin
        p_published_range :
        assert (!range_seen_q && !faulted_q && !complete.valid &&
                (span_form ? (range0 == span_range && !range1.valid) :
                             (vl_q == 16'd0 && !range0.valid && !range1.valid)));
      end
      if (complete.valid)
        p_completion_range :
        assert (range_seen_q == (!complete.exception && (span_form || (vl_q == 16'd0))));
      // A span completes with an exception exactly when its page faults.
      if (complete.valid && span_form) begin
        p_span_fault : assert (complete.exception == (translate_q && page_faults_q));
        if (complete.exception) begin
          p_span_cause :
          assert (complete.exc_cause == riscv_pkg::ExcLoadPageFault &&
                  complete.value[63:0] == base_q && !descriptor_q);
          p_span_vstart : assert (fault_vstart_valid && fault_vstart == 16'd0);
        end
      end
      p_one_completion : assert (!(cdb_done && done_q));
      // Another stride can leave the cached memory after element 0.
      p_no_uncached_span : assert (!(uncached && span_form) && !retire_vstore);

      c_span_longest : cover (span && vl_q == VlMax && base_q[2:0] == 3'd4);
      c_span_page_end : cover (span && last_byte == 17'd4095 && vl_q > 16'd2);
      c_span_translated : cover (span && translate_q && offset[4:0] == 5'd12);
      // The load reads its registers before older vector work has finished.
      c_span_prepared : cover (span && early_q);
      c_span_admitted : cover (complete.valid && span_form && !vec_idle);
      c_span_fault : cover (complete.valid && span_form && complete.exception);
      c_run_other_stride : cover (desc_valid && !span && stride_q == 64'd12);
      c_run_page_end :
      cover (desc_valid && !span && stride_q == 64'd8 && base_q[1:0] == 2'd0 &&
             last_byte == 17'd4099);
      c_run_misaligned : cover (desc_valid && !span && stride_q == 64'd8 && base_q[1:0] == 2'd2);
      c_no_elements : cover (commit_valid && vl_q == 16'd0);
    end
  end
endmodule
