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
// VLEN=128. Both overlapping FP instructions and overlapping cached vector
// loads/stores compete over registers v8..v11 under arbitrary FP execution
// schedules, line-client backpressure and out-of-order memory replies.
//
// Proves that:
//   - Every live FP context's read/write and write masks are exported into
//     vec_unit's arithmetic reservations.
//   - No vec_vmu load ever writes a register still read or written by any
//     live FP context (preventing WAR/WAW corruption across overlapping FPs).
//   - No vec_vmu store ever gathers a register still written by any live FP
//     context (preventing RAW corruption).
//   - The registered memory hazard verdict (vmu_hazard_q) matches live
//     vmu_hazard whenever the VIQ is non-empty, and pop_fp_exec never admits
//     an instruction that conflicts with an active VMU load or store.
module vec_fp_mem_overlap_formal #(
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
    input logic [2:0] push_class,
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
    input logic head_from_push,
    input logic [2:0] following_head,
    input logic [31:0] viq_rw_mask_q[8],
    input logic [31:0] viq_wr_mask_q[8],
    input logic [31:0] push_rd_mask,
    input logic [31:0] push_wr_mask,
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
    input logic desc_arith_hazard,
    input logic desc_launch_valid,
    input logic [riscv_pkg::VmtPpnBits-1:0] desc_launch_ppn0,
    input logic [riscv_pkg::VmtPpnBits-1:0] desc_launch_ppn1,
    input logic [11:0] desc_launch_page_offset,
    input logic [15:0] desc_launch_first_elem,
    input logic [15:0] desc_launch_last_elem,
    input logic [1:0] desc_launch_eew_log2,
    input logic [127:0] desc_launch_active_mask,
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
    input riscv_pkg::fu_complete_t vhead_complete
);
  logic past_valid = 1'b0;
  logic [15:0] lc_pending_q;
  logic older_war_held_q;
  (* anyseq *) logic f_lc_reply;
  (* anyseq *) logic f_reserve, f_reserve_id, f_write, f_write_id;
  (* anyseq *) logic f_finish, f_finish_id, f_flags_valid, f_flags_id;
  (* anyseq *) logic [4:0] f_flags;

  logic fp_ready, fp_busy, fp_flags_valid;
  logic [4:0] fp_flags;
  logic [31:0] fp_wr_mask, fp_rw_mask;

  vec_fp_contexts #(
      .REGISTERED_HAZARD(1'b1)
  ) u_fp_ctx (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_allocate(pop_fp_exec),
      .i_overlap(viq_fp_overlap_q[head_q]),
      .i_rw_mask(e_rw_mask),
      .i_wr_mask(e_wr_mask),
      .i_next_a(head_from_push),
      .i_next_a_rw_mask(push_rd_mask | push_wr_mask),
      .i_next_a_wr_mask(push_wr_mask),
      .i_next_b(pop),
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
  always_comb begin
    fp_wr_union = (u_fp_ctx.valid_q[0] ? u_fp_ctx.wr_q[0] : 32'd0) |
        (u_fp_ctx.valid_q[1] ? u_fp_ctx.wr_q[1] : 32'd0);
    fp_rw_union = (u_fp_ctx.valid_q[0] ? u_fp_ctx.rw_q[0] : 32'd0) |
        (u_fp_ctx.valid_q[1] ? u_fp_ctx.rw_q[1] : 32'd0);
    older_rw = u_fp_ctx.head_q ? u_fp_ctx.rw_q[1] : u_fp_ctx.rw_q[0];
    older_wr = u_fp_ctx.head_q ? u_fp_ctx.wr_q[1] : u_fp_ctx.wr_q[0];
    younger_rw = u_fp_ctx.head_q ? u_fp_ctx.rw_q[0] : u_fp_ctx.rw_q[1];
    younger_wr = u_fp_ctx.head_q ? u_fp_ctx.wr_q[0] : u_fp_ctx.wr_q[1];
  end

  wire war_hold_older_src = (&u_fp_ctx.valid_q) && vmem_desc_valid_q && !vmem_desc_is_store_q &&
      desc_arith_hazard && (|(vmem_desc_mask_q & (older_rw & ~older_wr))) &&
      ((vmem_desc_mask_q & (fp_wr_union | younger_rw)) == 32'd0);
  wire war_hold_younger_src = (&u_fp_ctx.valid_q) && vmem_desc_valid_q && !vmem_desc_is_store_q &&
      desc_arith_hazard && (|(vmem_desc_mask_q & (younger_rw & ~younger_wr))) &&
      ((vmem_desc_mask_q & (fp_wr_union | older_rw)) == 32'd0);

  always_comb begin
    assume (i_rst == !past_valid);
    assume (!i_fatal_stop && !i_flush_all && !i_flush_spec && !i_flush_en);
    assume (!i_alloc && !i_alloc_2 && !i_commit_valid && i_rob_empty);
    assume (!varith_commit_only);

    // FP instructions arrive through the staged VIQ push boundary over v8..v11.
    if (cpush_valid_q) begin
      assume (push_class == 3'b010);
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

    // Blackboxed vec_head_mmu obeys the production span_admit_q contract:
    // a cached descriptor launches only when the handoff latch is empty and
    // every older arithmetic instruction has already left the VIQ.
    assume (!vhead_vrf_read_req && !vhead_vrf_read_en && !vhead_vrf_write_en);
    assume (!zero_vmt_done_valid && !o_vmem_head_shield && !o_vmem_head_fault);
    assume (!vhead_cdb_done && !vhead_retire_vload && !vhead_retire_vstore);
    assume (!vhead_complete.valid);
    if (desc_launch_valid) begin
      assume (!vmem_desc_valid_q && (count_q == 4'd0) && !cpush_valid_q &&
              !i_fatal_stop && !o_vmu_fatal);
      assume (desc_launch_vd_vs3 >= 5'd8 && desc_launch_vd_vs3 <= 5'd11);
      assume (desc_launch_first_elem == 16'd0 && desc_launch_last_elem == 16'd3);
      assume (desc_launch_eew_log2 == 2'd2);
      assume (desc_launch_active_mask == 128'hffff_ffff_ffff_ffff_ffff_ffff_ffff_ffff);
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

  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (i_rst) begin
      lc_pending_q <= '0;
      older_war_held_q <= 1'b0;
    end else begin
      if (i_lc_resp_valid) lc_pending_q[i_lc_resp_id] <= 1'b0;
      if (o_lc_req_valid && i_lc_req_ready) lc_pending_q[o_lc_req_id] <= 1'b1;
      if (war_hold_older_src) older_war_held_q <= 1'b1;
      else if (!vmem_desc_valid_q) older_war_held_q <= 1'b0;

      // Safety properties: every live FP context's read and write reservations
      // exclude conflicting VMU accesses, and registered issue hazards stay exact.
      p_no_vmu_load_write_fp_rw : assert (!vmu_xw_en || !fp_rw_union[vmu_xw_addr]);
      p_no_vmu_store_read_fp_wr : assert (!vmu_xr_en || !fp_wr_union[vmu_xr_addr]);
      p_reservations_disjoint :
      assert ((((arith_res_rd | arith_res_wr) & vmu_load_mask) == 32'd0) &&
              ((arith_res_wr & vmu_store_mask) == 32'd0));
      p_fp_masks_in_arith_res :
      assert (((fp_rw_union & ~arith_res_rd) == 32'd0) && ((fp_wr_union & ~arith_res_wr) == 32'd0));
      p_vmu_hazard_q_exact : assert ((count_q == 4'd0) || (vmu_hazard_q == vmu_hazard));
      p_fp_pop_disjoint_from_vmu :
      assert (!pop_fp_exec ||
              (((e_rw_mask & vmu_load_mask) == 32'd0) &&
               ((e_wr_mask & vmu_store_mask) == 32'd0)));
      p_fp_admitted_only_when_ready : assert (!pop_fp_exec || fp_ready);
      p_fp_non_grp_masks_zero :
      assert (!non_grp_busy_q || (non_grp_wr_mask_q == 32'd0 && non_grp_rw_mask_q == 32'd0));

      // Reachability witnesses for WAR holds, release beside the younger FP
      // context, disjoint overlap, and registered hazard blocking.
      c_war_hold_older_fp_src : cover (war_hold_older_src);
      c_war_hold_younger_fp_src : cover (war_hold_younger_src);
      c_war_release_after_older_fp : cover (older_war_held_q && vmu_accept && (|u_fp_ctx.valid_q));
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
            |((e_rw_mask & u_fp_ctx.wr_q[k]) | (e_wr_mask & u_fp_ctx.rw_q[k])));
      end
    end
  end
endmodule

bind vec_unit vec_fp_mem_overlap_formal fp_mem_overlap_properties (
    .staged_insn(cpush_entry_q[EntryW-1-:32]),
    .*
);
