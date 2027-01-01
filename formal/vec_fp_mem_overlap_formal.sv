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

// Composes the production vec_unit issue/reservation logic, the production
// two-context vec_vmu, and the production two-owner vec_fp_contexts at
// VLEN=128 or 256. Both overlapping FP instructions and overlapping cached vector
// loads/stores compete over registers v8..v11 under arbitrary FP execution
// schedules, line-client backpressure and out-of-order memory replies.
//
// Proves that:
//   - Every live FP context's read/write and write masks are exported into
//     vec_unit's arithmetic reservations.
//   - No vec_vmu load ever writes a register still read or written by any
//     live FP context (actual-access WAR/WAW check), and no write-eligible
//     load (one without an active vmu_wb_hold under EARLY_LOAD=1) or live
//     store overlaps conflicting arithmetic reservations.
//   - No vec_vmu store ever gathers a register still written by any live FP
//     context (actual-access RAW check).
//   - The registered memory hazard verdict (vmu_hazard_q) matches the
//     age-qualified live verdict (older loads via !ctx_older[c][0] plus live
//     stores, reducing to raw VMU occupancy in ordered mode and for launches
//     with an empty VIQ) whenever the VIQ is non-empty,
//     and pop_fp_exec never admits an instruction that conflicts with those
//     older loads or active stores.
//
// With VEC_FP_MEM_OVERLAP_QUEUE, a retired span may also enter the second
// retired descriptor entry behind a waiting one, as admission permits. The
// same properties then cover both entries, and two more check the summaries
// that the head and the off-head read path consume: every retired store
// keeps the older-store summary set until its write is acknowledged, and
// every retired load that has not written its register keeps an off-head
// read of that register blocked. Covers reach a store that the memory unit
// accepted beside its load waiting for the load's write while an FP context
// is live, and the older-store summary held by a store that only the
// memory unit's posted-store record still holds.
//
// With FROST_VEC_SUM_UNIT=1 the contexts release an instruction's sources when
// it finishes, as they do in that build of the engine. The read/write mask of
// a finished context is then its write mask in every property above, and a
// cover reaches a load that replaces a released source beside a pending result.
module vec_fp_mem_overlap_formal #(
    parameter int unsigned ClassW = 3,
    parameter int unsigned Width = 128,
    parameter bit Shared = 0,
    localparam int unsigned SegW = 1 + riscv_pkg::VmtPpnBits + 14
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_fatal_stop,
    input logic i_flush_all,
    input logic i_flush_spec,
    input logic i_flush_en,
    input logic i_alloc,
    input logic i_alloc_2,
    input logic i_commit_valid,
    input logic i_rob_empty,
    input logic i_lc_req_ready,
    input logic o_lc_req_valid,
    input logic [3:0] o_lc_req_id,
    input logic i_lc_resp_valid,
    input logic [3:0] i_lc_resp_id,
    input logic i_lc_resp_error,
    input logic cpush_valid_q,
    input logic [31:0] staged_insn,
    input logic [4:0] cpush_vd_q,
    input logic [1:0] cpush_wlog2_q,
    input logic [4:0] push_vs2,
    input logic [4:0] push_vs1,
    input logic [ClassW-1:0] push_class,
    input logic push_rd_v0,
    input logic [1:0] push_vs2_log2,
    input logic [1:0] push_vs1_log2,
    input logic varith_commit_only,
    input logic push,
    input logic pop,
    input logic pop_fp_exec,
    input logic [3:0] count_q,
    input logic [2:0] head_q,
    input logic viq_fp_overlap_q[8],
    input logic [31:0] e_rw_mask,
    input logic [31:0] e_wr_mask,
    input logic fp_head_from_push,
    input logic [2:0] following_head,
    input logic [31:0] viq_rw_mask_q[8],
    input logic [31:0] viq_wr_mask_q[8],
    input logic [31:0] push_rd_mask,
    input logic [31:0] push_wr_mask,
    input logic aux_res_valid_q,
    input logic [31:0] int_wr,
    input logic [31:0] int_rw,
    input logic non_grp_busy_q,
    input logic [31:0] non_grp_wr_mask_q,
    input logic [31:0] non_grp_rw_mask_q,
    input logic eng_idle,
    input logic eng_grp_ready,
    input logic eng_fp_ready,
    input logic [31:0] eng_wr_mask,
    input logic [31:0] eng_rd_mask,
    input logic o_vxsat_set,
    input logic o_fp_flags_valid,
    input logic [4:0] o_fp_flags,
    input logic [31:0] arith_res_rd,
    input logic [31:0] arith_res_wr,
    input logic vmu_hazard,
    input logic vmu_hazard_q,
    input logic [31:0] vmu_load_mask,
    input logic [31:0] vmu_store_mask,
    input logic vmu_xw_en,
    input logic [4:0] vmu_xw_addr,
    input logic vmu_xr_en,
    input logic [4:0] vmu_xr_addr,
    input logic vmu_accept,
    input logic o_vmu_fatal,
    input logic vmem_desc_valid_q,
    input logic vmem_desc_is_store_q,
    input logic [31:0] vmem_desc_mask_q,
    input logic vmem_tail_valid_q,
    input logic tail_is_store,
    input logic [31:0] tail_mask,
    input logic older_vec_store_busy_q,
    input logic vmu_store_busy,
    input logic backend_vload_live,
    input logic backend_vload_d1_q,
    input logic [31:0] backend_wr_mask_q,
    input logic o_lc_req_write,
    input logic desc_arith_hazard,
    input logic desc_launch_valid,
    input logic [riscv_pkg::VmtPpnBits-1:0] desc_launch_ppn0,
    input logic [riscv_pkg::VmtPpnBits-1:0] desc_launch_ppn1,
    input logic [11:0] desc_launch_page_offset,
    input logic [15:0] desc_launch_first_elem,
    input logic [15:0] desc_launch_last_elem,
    input logic [1:0] desc_launch_eew_log2,
    input logic desc_launch_stride2,
    input logic [Width-1:0] desc_launch_active_mask,
    input logic desc_launch_is_store,
    input logic [4:0] desc_launch_vd_vs3,
    input logic desc_launch_free_vmt,
    input logic [SegW-1:0] desc_launch_seg0,
    input logic [SegW-1:0] desc_launch_seg1,
    input logic vhead_vrf_read_req,
    input logic vhead_vrf_read_en,
    input logic vhead_vrf_write_en,
    input logic zero_vmt_done_valid,
    input logic o_vmem_head_shield,
    input logic o_vmem_head_fault,
    input logic vhead_cdb_done,
    input logic vhead_retire_vload,
    input logic vhead_retire_vstore,
    input riscv_pkg::fu_complete_t vhead_complete,
    // The memory unit's store waits for a forwarded register, its
    // posted-store record, and its contexts holding stores.
    input logic vmu_fwd_wait,
    input logic vmu_rec_valid,
    input logic [1:0] vmu_ctx_store_live,
    input logic [63:0] vmu_ctx_mask,
    input logic [1:0] vmu_wb_hold,
    input logic [1:0] vmu_ctx_load_report,
    input logic [1:0][1:0] ctx_older,
    input logic vmu_accept_ctx
);
  logic past_valid = 1'b0;
  logic [15:0] lc_pending_q;
  logic older_war_held_q;
  logic [1:0] older_war_ctx_q;
  (* anyseq *) logic f_lc_reply;
  (* anyseq *) logic f_reserve, f_reserve_id, f_write, f_write_id;
  (* anyseq *) logic f_finish, f_finish_id, f_flags_valid, f_flags_id;
  (* anyseq *) logic [4:0] f_flags;

  logic fp_ready, fp_busy, fp_flags_valid;
  logic [4:0] fp_flags;
  logic [31:0] fp_wr_mask, fp_rw_mask;

  localparam bit Release = vec_pkg::FpSumUnit;
  vec_fp_contexts #(
      .REGISTERED_HAZARD(1'b1),
      .SOURCE_RELEASE(Release)
  ) u_fp_ctx (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(pop_fp_exec),
      .i_overlap(viq_fp_overlap_q[head_q]),
      .i_rw_mask(e_rw_mask),
      .i_wr_mask(e_wr_mask),
      .i_next_a(fp_head_from_push),
      .i_next_a_rw_mask(push_rd_mask | push_wr_mask),
      .i_next_a_wr_mask(push_wr_mask),
      .i_next_b(pop_fp_exec),
      .i_next_b_rw_mask(viq_rw_mask_q[following_head]),
      .i_next_b_wr_mask(viq_wr_mask_q[following_head]),
      .o_ready(fp_ready),
      .o_allocate_id(),
      .o_busy(fp_busy),
      .o_wr_mask(fp_wr_mask),
      .o_rw_mask(fp_rw_mask),
      .i_reserve(f_reserve),
      .i_reserve_id(f_reserve_id),
      .i_write(f_write),
      .i_write_id(f_write_id),
      .i_finish(f_finish),
      .i_finish_id(f_finish_id),
      .i_flags_valid(f_flags_valid),
      .i_flags_id(f_flags_id),
      .i_flags(f_flags),
      .o_done(),
      .o_done_id(),
      .o_flags_valid(fp_flags_valid),
      .o_flags(fp_flags)
  );

  logic [31:0] fp_wr_union, fp_rw_union;
  logic [31:0] older_rw, older_wr, younger_rw, younger_wr;
  // The registers each context may still read or write
  logic [1:0][31:0] held_rw;
  for (genvar k = 0; k < 2; k++) begin : g_held
    assign held_rw[k] = Release && u_fp_ctx.finished_q[k] ? u_fp_ctx.wr_q[k] : u_fp_ctx.rw_q[k];
  end
  always_comb begin
    fp_wr_union = (u_fp_ctx.valid_q[0] ? u_fp_ctx.wr_q[0] : 32'd0) |
        (u_fp_ctx.valid_q[1] ? u_fp_ctx.wr_q[1] : 32'd0);
    fp_rw_union = (u_fp_ctx.valid_q[0] ? held_rw[0] : 32'd0) |
        (u_fp_ctx.valid_q[1] ? held_rw[1] : 32'd0);
    older_rw = u_fp_ctx.head_q ? held_rw[1] : held_rw[0];
    older_wr = u_fp_ctx.head_q ? u_fp_ctx.wr_q[1] : u_fp_ctx.wr_q[0];
    younger_rw = u_fp_ctx.head_q ? held_rw[0] : held_rw[1];
    younger_wr = u_fp_ctx.head_q ? u_fp_ctx.wr_q[0] : u_fp_ctx.wr_q[1];
  end

  logic [31:0] older_load_mask, writing_load_mask;
  logic [1:0] war_older_ctx, war_younger_ctx;
  always_comb begin
    older_load_mask   = 32'd0;
    writing_load_mask = 32'd0;
    war_older_ctx     = 2'b00;
    war_younger_ctx   = 2'b00;
    for (int c = 0; c < 2; c++) begin
      if (vmu_ctx_load_report[c]) begin
        if (!ctx_older[c][0]) older_load_mask = older_load_mask | vmu_ctx_mask[32*c+:32];
        if (!vmu_wb_hold[c]) writing_load_mask = writing_load_mask | vmu_ctx_mask[32*c+:32];
        if (vmu_wb_hold[c] && (&u_fp_ctx.valid_q)) begin
          war_older_ctx[c] = (|(vmu_ctx_mask[32*c+:32] & (older_rw & ~older_wr))) &&
              ((vmu_ctx_mask[32*c+:32] & (fp_wr_union | younger_rw)) == 32'd0);
          war_younger_ctx[c] = (|(vmu_ctx_mask[32*c+:32] & (younger_rw & ~younger_wr))) &&
              ((vmu_ctx_mask[32*c+:32] & (fp_wr_union | older_rw)) == 32'd0);
        end
      end
    end
  end

  wire war_hold_older_src = vec_pkg::EarlyLoad ? (|war_older_ctx) :
      ((&u_fp_ctx.valid_q) && vmem_desc_valid_q && !vmem_desc_is_store_q &&
      desc_arith_hazard && (|(vmem_desc_mask_q & (older_rw & ~older_wr))) &&
      ((vmem_desc_mask_q & (fp_wr_union | younger_rw)) == 32'd0));
  wire war_hold_younger_src = vec_pkg::EarlyLoad ? (|war_younger_ctx) :
      ((&u_fp_ctx.valid_q) && vmem_desc_valid_q && !vmem_desc_is_store_q &&
      desc_arith_hazard && (|(vmem_desc_mask_q & (younger_rw & ~younger_wr))) &&
      ((vmem_desc_mask_q & (fp_wr_union | older_rw)) == 32'd0));

  wire [15:0] last_elem = Width == 256 && !desc_launch_stride2 ? 16'd7 : 16'd3;

  always_comb begin
    assume (i_rst == !past_valid);
    assume (!i_fatal_stop && !i_flush_all && !i_flush_spec && !i_flush_en);
    assume (!i_alloc && !i_alloc_2 && !i_commit_valid && i_rob_empty);
    assume (!varith_commit_only);

    // FP instructions arrive through the staged VIQ push boundary over v8..v11.
    if (cpush_valid_q) begin
      assume (push_class == ClassW'(2));
      assume (staged_insn[6:0] == 7'h57);
      assume (staged_insn[14:12] == 3'd1 || staged_insn[14:12] == 3'd5);
      assume (cpush_vd_q >= 5'd8 && cpush_vd_q <= 5'd11 && cpush_wlog2_q == 2'd0);
      assume (push_vs2 >= 5'd8 && push_vs2 <= 5'd11 && push_vs2_log2 == 2'd0);
      assume (push_vs1 >= 5'd8 && push_vs1 <= 5'd11 && push_vs1_log2 == 2'd0);
      assume (!push_rd_v0);
    end
    assume (!(push && count_q == 4'd8 && !pop));

    // Blackboxed vec_engine wired directly to the production vec_fp_contexts.
    assume (eng_fp_ready == fp_ready);
    assume (eng_idle == (!fp_busy && !fp_flags_valid));
    assume (eng_grp_ready == eng_idle);
    assume (eng_wr_mask == fp_wr_mask);
    assume (eng_rd_mask == fp_rw_mask);
    assume (o_fp_flags_valid == fp_flags_valid && o_fp_flags == fp_flags && !o_vxsat_set);

    if (!i_rst) begin
      if (f_reserve)
        assume (u_fp_ctx.valid_q[f_reserve_id] && u_fp_ctx.pending_q[f_reserve_id] < 6'd63);
      if (f_write) assume (u_fp_ctx.valid_q[f_write_id] && u_fp_ctx.pending_q[f_write_id] != 6'd0);
      if (f_finish) assume (u_fp_ctx.valid_q[f_finish_id] && !u_fp_ctx.finished_q[f_finish_id]);
      if (f_flags_valid) assume (u_fp_ctx.valid_q[f_flags_id]);
    end

    // Blackboxed vec_head_mmu launches a cached descriptor only into a free
    // retired descriptor entry (one entry, or with VEC_FP_MEM_OVERLAP_QUEUE,
    // either entry; the admission proofs in vec_unit_prepare check that
    // capacity). An early span can start with older arithmetic queued.
    // The launch credit excludes a staged push in both modes. Exercise
    // nonempty launches in the source-release composition.
    assume (!vhead_vrf_read_req && !vhead_vrf_read_en && !vhead_vrf_write_en);
    assume (!zero_vmt_done_valid && !o_vmem_head_shield && !o_vmem_head_fault);
    assume (!vhead_cdb_done && !vhead_retire_vload && !vhead_retire_vstore);
    assume (!vhead_complete.valid);
    if (desc_launch_valid) begin
`ifdef VEC_FP_MEM_OVERLAP_QUEUE
      assume ((Release && vec_pkg::EarlyLoad) || (count_q == 4'd0));
      assume (!(vmem_tail_valid_q && !vmu_accept) && !cpush_valid_q &&
              !i_fatal_stop && !o_vmu_fatal);
`else
      assume (!vmem_desc_valid_q && (count_q == 4'd0) && !cpush_valid_q &&
              !i_fatal_stop && !o_vmu_fatal);
`endif
      assume (desc_launch_vd_vs3 >= 5'd8 && desc_launch_vd_vs3 <= 5'd11);
      // Stay inside one aligned 32-byte sector, including stride eight.
      assume (desc_launch_first_elem == 16'd0 && desc_launch_last_elem == last_elem);
      assume (desc_launch_eew_log2 == 2'd2);
      assume (desc_launch_active_mask == '1);
      assume (desc_launch_ppn0 == riscv_pkg::VmtPpnBits'(44'h80001) &&
              desc_launch_ppn1 == riscv_pkg::VmtPpnBits'(44'h80001));
      assume (desc_launch_page_offset == 12'h100 || desc_launch_page_offset == 12'h120);
      assume (desc_launch_free_vmt == 1'b1);
      assume (desc_launch_seg0 == {
        1'b1,
        riscv_pkg::VmtPpnBits'(44'h80001),
        desc_launch_page_offset[11:5],
        desc_launch_page_offset[11:5]
      });
      assume (desc_launch_seg1 == '0);
    end

    // Arbitrary line-client request stalls and out-of-order responses.
    assume (!i_lc_resp_error);
    assume (i_lc_resp_valid == (f_lc_reply && lc_pending_q[i_lc_resp_id]));
  end

`ifdef VEC_FP_MEM_OVERLAP_QUEUE
  // One watched register among v8..v11, chosen in the reset cycle.
  (* anyseq *)logic [ 1:0] f_watch_in;
  logic [ 1:0] watch_q;
  wire  [ 4:0] watch_reg = 5'd8 + 5'(watch_q);
  // Independent lifecycles: a store from its retirement until its single
  // write acknowledgement, and a load of the watched register from its
  // retirement until its register write. Each command covers one sector.
  logic [15:0] write_id_q;
  logic [3:0] store_enq_q, store_ack_q;
  logic store_out_q;
  logic [2:0] load_pend_q;
  logic promoted_q, promoted_war_q, tail_store_behind_load_q, tail_load_behind_store_q;
  // Per-context ownership and pure-WAR hold history for promoted early loads.
  logic [1:0] promoted_ctx_q, promoted_war_ctx_q;
  wire store_launch = desc_launch_valid && desc_launch_is_store;
  wire store_ack = i_lc_resp_valid && write_id_q[i_lc_resp_id];
  wire watch_launch = desc_launch_valid && !desc_launch_is_store &&
      (desc_launch_vd_vs3 == watch_reg);
  wire watch_write = vmu_xw_en && (vmu_xw_addr == watch_reg);
  // A load promoted from the second entry, held only by live FP sources, and
  // its release for that same promoted context under EARLY_LOAD=1.
  logic [1:0] promoted_war_hold_ctx, promoted_war_release_ctx;
  always_comb begin
    promoted_war_hold_ctx    = 2'b00;
    promoted_war_release_ctx = 2'b00;
    for (int c = 0; c < 2; c++) begin
      promoted_war_hold_ctx[c] = promoted_ctx_q[c] && vmu_ctx_load_report[c] && vmu_wb_hold[c] &&
          (|(vmu_ctx_mask[32*c+:32] & fp_rw_union)) &&
          ((vmu_ctx_mask[32*c+:32] & fp_wr_union) == 32'd0);
      promoted_war_release_ctx[c] = promoted_ctx_q[c] && promoted_war_ctx_q[c] &&
          vmu_ctx_load_report[c] && !vmu_wb_hold[c];
    end
  end
  wire promoted_war_hold = vec_pkg::EarlyLoad ? (|promoted_war_hold_ctx) :
      (promoted_q && vmem_desc_valid_q && !vmem_desc_is_store_q &&
      desc_arith_hazard && (|(vmem_desc_mask_q & fp_rw_union)) &&
      ((vmem_desc_mask_q & fp_wr_union) == 32'd0));
  wire tail_store_behind_load = vmem_tail_valid_q && tail_is_store && vmem_desc_valid_q &&
      !vmem_desc_is_store_q && !vmu_store_busy;
  wire tail_load_behind_store = vmem_tail_valid_q && !tail_is_store && vmem_desc_valid_q &&
      vmem_desc_is_store_q && !backend_wr_mask_q[watch_reg];
`ifdef VEC_FP_OWNER_WITNESS
  // A four-element load fits one register at VLEN 128. The queue
  // contract also excludes masked pushes, head reads, errors and flushes.
  wire [31:0] later_regs = tail_mask & (tail_mask - 32'd1);
  logic promoted_store_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) promoted_store_q <= 1'b0;
    else if (vmu_accept) promoted_store_q <= promoted_q && vmem_desc_is_store_q;
    if (past_valid && !i_rst) begin
      p_excluded_tail :
      assert (!($past(
          !i_rst && desc_launch_valid
      ) && vmem_tail_valid_q && !tail_is_store && |(later_regs & fp_rw_union) &&
          !(|(tail_mask & ~later_regs & fp_rw_union))));
      p_excluded_mask : assert (!(cpush_valid_q && push_rd_v0 && vmu_load_mask[0]));
      p_excluded_head : assert (!(vhead_vrf_read_req && (vmu_xr_en || vmu_xw_en)));
      p_excluded_error :
      assert (!(vmu_accept && vmem_tail_valid_q && i_lc_resp_valid && i_lc_resp_error));
      p_excluded_flush : assert (!(vmu_accept && vmem_tail_valid_q && i_flush_all));
      c_witness_gather : cover (promoted_store_q && vmu_xr_en && f_write);
    end
  end
`endif
  always_ff @(posedge i_clk) begin
    if (i_rst) begin
      watch_q <= f_watch_in;
      write_id_q <= '0;
      store_enq_q <= '0;
      store_ack_q <= '0;
      store_out_q <= 1'b0;
      load_pend_q <= '0;
      promoted_q <= 1'b0;
      promoted_war_q <= 1'b0;
      promoted_ctx_q <= 2'b00;
      promoted_war_ctx_q <= 2'b00;
      tail_store_behind_load_q <= 1'b0;
      tail_load_behind_store_q <= 1'b0;
    end else begin
      if (o_lc_req_valid && i_lc_req_ready) write_id_q[o_lc_req_id] <= o_lc_req_write;
      store_enq_q <= store_enq_q + 4'(store_launch);
      store_ack_q <= store_ack_q + 4'(store_ack);
      store_out_q <= (store_enq_q + 4'(store_launch)) != store_ack_q;
      load_pend_q <= load_pend_q + 3'(watch_launch) - 3'(watch_write);
      if (vmu_accept) promoted_q <= vmem_tail_valid_q;
      // Track promoted load ownership and WAR hold history per context so
      // allocation or completion on one context cannot contaminate the other.
      for (int c = 0; c < 2; c++) begin
        if (vmu_accept && (vmu_accept_ctx == 1'(c))) begin
          promoted_ctx_q[c] <= promoted_q && !vmem_desc_is_store_q;
          promoted_war_ctx_q[c] <= 1'b0;
        end else if (!vmu_ctx_load_report[c]) begin
          promoted_ctx_q[c] <= 1'b0;
          promoted_war_ctx_q[c] <= 1'b0;
        end else if (!vmu_wb_hold[c]) begin
          promoted_war_ctx_q[c] <= 1'b0;
        end else if (promoted_war_hold_ctx[c]) begin
          promoted_war_ctx_q[c] <= 1'b1;
        end
      end
      if (promoted_war_hold) promoted_war_q <= 1'b1;
      else if (vmu_accept) promoted_war_q <= 1'b0;
      tail_store_behind_load_q <= tail_store_behind_load;
      tail_load_behind_store_q <= tail_load_behind_store && (load_pend_q != 3'd0);

      // The head waits for this summary before a translated walk; a store in
      // either entry or in the memory unit keeps it set.
      p_q_store_summary : assert (!store_out_q || older_vec_store_busy_q);
      // The off-head read path blocks on these terms for any register.
      p_q_load_summary :
      assert (load_pend_q == 3'd0 || backend_vload_live || backend_vload_d1_q ||
              backend_wr_mask_q[watch_reg]);

      c_q_two_queued_beside_two_fp :
      cover (vmem_tail_valid_q && !tail_is_store && (&u_fp_ctx.valid_q) &&
             (|(tail_mask & fp_rw_union)));
      c_q_promoted_war_hold : cover (promoted_war_hold);
      c_q_promoted_war_release :
      cover ((vec_pkg::EarlyLoad ? (|promoted_war_release_ctx) :
              (promoted_war_q && vmu_accept)) && (|u_fp_ctx.valid_q));
      c_q_tail_store_behind_load :
      cover (tail_store_behind_load_q && tail_store_behind_load && store_out_q);
      c_q_tail_load_behind_store :
      cover (tail_load_behind_store_q && tail_load_behind_store && (load_pend_q != 3'd0));
      // A store accepted beside its load waits for the load's write while an
      // FP context is live.
      c_q_forwarded_wait_beside_fp : cover (vmu_fwd_wait && (|u_fp_ctx.valid_q));
      // The older-store summary is held by a store that only the posted-store
      // record holds: no store waits in a descriptor entry or a context.
      c_q_store_summary_record :
      cover (store_out_q && older_vec_store_busy_q && vmu_rec_valid &&
             (vmu_ctx_store_live == 2'b00) && !(vmem_desc_valid_q && vmem_desc_is_store_q) &&
             !(vmem_tail_valid_q && tail_is_store));
    end
  end
`endif

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (i_rst) begin
      lc_pending_q <= '0;
      older_war_held_q <= 1'b0;
      older_war_ctx_q <= 2'b00;
    end else begin
      if (i_lc_resp_valid) lc_pending_q[i_lc_resp_id] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) lc_pending_q[o_lc_req_id] <= 1'b1;
      if (war_hold_older_src) older_war_held_q <= 1'b1;
      else if (!vmem_desc_valid_q) older_war_held_q <= 1'b0;
      for (int c = 0; c < 2; c++) begin
        if (vmu_accept && (vmu_accept_ctx == 1'(c))) older_war_ctx_q[c] <= 1'b0;
        else if (!vmu_ctx_load_report[c] || !vmu_wb_hold[c]) older_war_ctx_q[c] <= 1'b0;
        else if (war_older_ctx[c]) older_war_ctx_q[c] <= 1'b1;
      end

      // Safety properties: every live FP context's read and write reservations
      // exclude conflicting VMU accesses, and registered issue hazards stay exact.
      p_no_vmu_load_write_fp_rw : assert (!vmu_xw_en || !fp_rw_union[vmu_xw_addr]);
      p_no_vmu_store_read_fp_wr : assert (!vmu_xr_en || !fp_wr_union[vmu_xr_addr]);
      p_reservations_disjoint :
      assert ((((arith_res_rd | arith_res_wr) & writing_load_mask) == 32'd0) &&
              ((arith_res_wr & vmu_store_mask) == 32'd0));
      p_fp_masks_in_arith_res :
      assert (((fp_rw_union & ~arith_res_rd) == 32'd0) && ((fp_wr_union & ~arith_res_wr) == 32'd0));
      p_vmu_hazard_q_exact :
      assert ((count_q == 4'd0) ||
              (vmu_hazard_q == (|((e_rw_mask & older_load_mask) |
                                  (e_wr_mask & vmu_store_mask)))));
      p_fp_pop_disjoint_from_vmu :
      assert (!pop_fp_exec ||
              (((e_rw_mask & older_load_mask) == 32'd0) &&
               ((e_wr_mask & vmu_store_mask) == 32'd0)));
      p_fp_admitted_only_when_ready : assert (!pop_fp_exec || fp_ready);
      // With port sharing, issuing FP leaves the unowned integer payload
      // untouched. Its effective contribution must remain empty.
      p_fp_non_grp_masks_zero :
      assert (Shared ? (!aux_res_valid_q && int_wr == 0 && int_rw == 0) :
          (!non_grp_busy_q || (non_grp_wr_mask_q == 32'd0 && non_grp_rw_mask_q == 32'd0)));

      // Reachability witnesses for WAR holds, release beside the younger FP
      // context, disjoint overlap, and registered hazard blocking.
      c_war_hold_older_fp_src : cover (war_hold_older_src);
      c_war_hold_younger_fp_src : cover (war_hold_younger_src);
      c_war_release_after_older_fp :
      cover ((vec_pkg::EarlyLoad ?
              (|(older_war_ctx_q & vmu_ctx_load_report & ~vmu_wb_hold)) :
              (older_war_held_q && vmu_accept)) &&
             (|u_fp_ctx.valid_q));
      c_disjoint_load_beside_two_fp : cover ((&u_fp_ctx.valid_q) && vmu_xw_en);
      c_two_fp_beside_load_and_blocked_third :
      cover ((|vmu_load_mask) && (&u_fp_ctx.valid_q) && (count_q != 4'd0) &&
             vmu_hazard_q && !pop_fp_exec);
    end
  end
  for (genvar k = 0; k < 2; k++) begin : g_conflict_equiv
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst && u_fp_ctx.valid_q[k]) begin
        p_conflict_equiv :
        assert (u_fp_ctx.conflict_q[k] ==
            |((e_rw_mask & u_fp_ctx.wr_q[k]) |
              (Release ? 32'd0 : e_wr_mask & u_fp_ctx.rw_q[k])));
      end
    end
  end
  if (Release && vec_pkg::EarlyLoad) begin : g_queued
    // A conflicting instruction can stay queued even on the launch edge.
    // Check the hold through its issue in either physical context.
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        c_load_beside_queued_fp :
        cover (desc_launch_valid && !desc_launch_is_store && count_q != 0 &&
               !pop && e_rw_mask[desc_launch_vd_vs3]);
        p_queued_load_held :
        assert (!(vmu_ctx_load_report[0] && ctx_older[0][0] && !vmu_wb_hold[0]) &&
                !(vmu_ctx_load_report[1] && ctx_older[1][0] && !vmu_wb_hold[1]));
        c_older_fp_issues_beside_load :
        cover (pop_fp_exec && ((vmu_ctx_load_report[0] && ctx_older[0][0] &&
               vmu_wb_hold[0] && |(vmu_ctx_mask[31:0] & e_rw_mask)) ||
               (vmu_ctx_load_report[1] && ctx_older[1][0] &&
               vmu_wb_hold[1] && |(vmu_ctx_mask[63:32] & e_rw_mask))));
      end
    end
  end
  if (Release) begin : g_release
    always_ff @(posedge i_clk) begin
      if (past_valid && !i_rst) begin
        c_load_replaces_released_source :
        cover (vmu_xw_en && u_fp_ctx.valid_q[0] && u_fp_ctx.finished_q[0] &&
               u_fp_ctx.pending_q[0] != 6'd0 && u_fp_ctx.rw_q[0][vmu_xw_addr]);
      end
    end
  end
endmodule

bind vec_unit vec_fp_mem_overlap_formal #(
    .ClassW(ClassW),
    .Width (VLEN),
    .Shared(Pair)
) fp_mem_overlap_properties (
    .staged_insn(cpush_entry_q[EntryW-1-:32]),
    .tail_is_store(vmem_tail_q.is_store),
    .tail_mask(vmem_tail_q.mask),
    // Store gather waiting for a forwarded register with its registered verdict clear
    .vmu_fwd_wait(u_vmu.g_rd_valid_q && !u_vmu.g_fwd_ready_q),
    .vmu_rec_valid(u_vmu.rec_valid_q),
    .vmu_ctx_store_live(u_vmu.ctx_live_q & u_vmu.ctx_store_q),
    .vmu_ctx_load_report(u_vmu.ctx_load_report_q),
    .*
);
