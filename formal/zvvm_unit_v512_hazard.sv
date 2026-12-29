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

// Inductive proof of VLEN 512 16-register matrix hazards and BF16 fflags
// CSR-pending capture, queue retention, pop transfer and busy ownership in
// vec_unit (with vec_engine blackboxed for the assumption-free prove task, and
// with vec_engine + vec_matrix_exec live from reset in the cover task):
//   1. An older VLEN 512 matrix write (rob_half_q[j]=1, rob_wlog2_q[j]=3,
//      16-reg aligned rob_vd_q[j]) blocks every off-head VTOX/VTOF/vcpop.m/
//      vfirst.m reading any of the 16 registers in its C half, blocks masked
//      off-head ops when targeting v0..v15, and never false-blocks an unmasked
//      non-mask-reduction off-head op reading the opposite 16-register half.
//   2. A staged VLEN 512 matrix op in cpush reserves the exact 16-reg mask.
//   3. The allocation check requires the half-file bit, size code 3 and the
//      v0 write indicator on the next cycle. It excludes reset, speculative
//      flush and a simultaneous commit or second allocation to the same tag.
//   4. vfwmmacc.vv keeps o_csr_pending[1] asserted at commit, captures into
//      cpush, captures viq_valid_q and viq_csr_q[1] on VIQ push (even with a
//      simultaneous pop), retains queued slots across pushes/pops, transfers
//      viq_csr_q[head_q] into active_csr_q on pop_non_grp (including
//      simultaneous push/pop), and retains active_csr_q[1] and o_csr_pending[1]
//      on every edge while issued_non_grp_q || !eng_idle.
module zvvm_unit_v512_hazard #(
    parameter int unsigned ClassW           = 4,
    parameter int unsigned RobDepth         = riscv_pkg::ReorderBufferDepth,
    parameter int unsigned TagW             = riscv_pkg::ReorderBufferTagWidth,
    parameter bit          COVER_FROM_RESET = 1'b0
) (
    input logic                i_clk,
    input logic                i_rst,
    input logic                alloc_q_live,
    input logic                alloc_q_is_varith,
    input logic [    TagW-1:0] alloc_q_tag,
    input logic                alloc_q_2_valid,
    input logic [    TagW-1:0] alloc_q_2_tag,
    input logic                i_flush_spec,
    input logic                i_flush_en,
    input logic [    TagW-1:0] i_flush_tag,
    input logic                i_commit_valid,
    input logic [    TagW-1:0] i_commit_tag,
    input logic [        31:0] alloc_q_insn,
    input logic [  ClassW-1:0] alloc_class,
    input logic [RobDepth-1:0] rob_vwrite_q,
    input logic [RobDepth-1:0] rob_vload_q,
    input logic [RobDepth-1:0] rob_wr_v0_q,
    input logic [RobDepth-1:0] rob_half_q,
    input logic [         4:0] rob_vd_q          [RobDepth],
    input logic [         1:0] rob_wlog2_q       [RobDepth],
    input logic [    TagW-1:0] head_tag_q,
    input logic [    TagW-1:0] ov_tag_q,
    input logic                ov_in_chk,
    input logic [         4:0] ov_vs2,
    input logic                ov_masked,
    input logic                ov_is_mask_red,
    input logic [RobDepth-1:0] ov_rob_blk,
    input logic                cpush_valid_q,
    input logic [         4:0] cpush_vd_q,
    input logic [  ClassW-1:0] push_class,
    input logic [        31:0] push_wr_mask,
    input logic [        31:0] cpush_insn,
    input logic                varith_commit_only,
    input logic [        31:0] commit_insn,
    input logic                push,
    input logic                pop,
    input logic                pop_non_grp,
    input logic                pop_mx_exec,
    input logic [        31:0] e_insn,
    input logic [         2:0] head_q,
    input logic [         2:0] tail_q,
    input logic [         7:0] viq_valid_q,
    input logic [         1:0] viq_csr_q         [       8],
    input logic [         1:0] o_csr_pending,
    input logic                eng_idle,
    input logic                issued_non_grp_q,
    input logic                non_grp_busy_q,
    input logic [         1:0] active_csr_q,
    input logic                o_fp_flags_valid,
    input logic                mx_flags_valid
);
  function automatic logic is_bf16_mx(input logic [31:0] insn);
    is_bf16_mx = (insn[6:0] == 7'h57) && (insn[14:12] == 3'd1) &&
                 (insn[25] == 1'b1) && (insn[31:26] == 6'h15);
  endfunction

  function automatic logic is_younger_tag(input logic [TagW-1:0] entry_tag,
                                          input logic [TagW-1:0] flush_tag,
                                          input logic [TagW-1:0] head);
    is_younger_tag = (entry_tag > flush_tag) ^ (entry_tag < head) ^ (flush_tag < head);
  endfunction

  function automatic logic viq_retained(
      input logic [7:0] prev_valid, input logic [1:0] prev_csr[8], input logic prev_pop,
      input logic [2:0] prev_head, input logic prev_push, input logic [2:0] prev_tail,
      input logic [7:0] cur_valid, input logic [1:0] cur_csr[8], input logic cur_pend);
    logic ok;
    ok = 1'b1;
    for (int q = 0; q < 8; q++) begin
      if (prev_valid[q] && prev_csr[q][1] && !(prev_pop && (prev_head == 3'(q))) &&
          !(prev_push && (prev_tail == 3'(q)))) begin
        if (!(cur_valid[q] && cur_csr[q][1] && cur_pend)) ok = 1'b0;
      end
    end
    viq_retained = ok;
  endfunction

  logic ov_no_wrap;
  assign ov_no_wrap = (head_tag_q <= ov_tag_q);

  logic half_blocks_all16_ok;
  logic half_blocks_v0_ok;
  logic opp_half_free_ok;
  logic viq_csr_ok;

  always_comb begin
    half_blocks_all16_ok = 1'b1;
    half_blocks_v0_ok    = 1'b1;
    opp_half_free_ok     = 1'b1;
    for (int j = 0; j < RobDepth; j++) begin
      logic j_older;
      logic same_half;
      j_older = ov_no_wrap ?
          ((TagW'(j) >= head_tag_q) && (TagW'(j) < ov_tag_q)) :
          ((TagW'(j) >= head_tag_q) || (TagW'(j) < ov_tag_q));
      same_half = (ov_vs2[4] == rob_vd_q[j][4]);

      if (j_older && rob_vwrite_q[j] && rob_half_q[j] && (rob_wlog2_q[j] == 2'd3) &&
          (rob_vd_q[j][3:0] == 4'd0) && (rob_wr_v0_q[j] == (rob_vd_q[j] == 5'd0))) begin
        if (same_half && !ov_rob_blk[j]) half_blocks_all16_ok = 1'b0;
        if (ov_masked && (rob_vd_q[j] == 5'd0) && !ov_rob_blk[j]) half_blocks_v0_ok = 1'b0;
        if (!same_half && !ov_masked && !ov_is_mask_red && !rob_vload_q[j] && ov_rob_blk[j]) begin
          opp_half_free_ok = 1'b0;
        end
      end
    end
    p_v512_half_blocks_all16 : assert (half_blocks_all16_ok);
    p_v512_half_blocks_v0_mask : assert (half_blocks_v0_ok);
    p_v512_opp_half_free : assert (opp_half_free_ok);

    if (cpush_valid_q && push_class[ClassW-1]) begin
      p_v512_push_wr_mask :
      assert (push_wr_mask == (cpush_vd_q[4] ? 32'hFFFF_0000 : 32'h0000_FFFF));
    end

    if (varith_commit_only && is_bf16_mx(commit_insn)) begin
      p_v512_bf16_commit_csr : assert (o_csr_pending[1]);
    end
    if (cpush_valid_q && is_bf16_mx(cpush_insn)) begin
      p_v512_bf16_cpush_csr : assert (o_csr_pending[1]);
    end
    viq_csr_ok = 1'b1;
    for (int i = 0; i < 8; i++) begin
      if (viq_valid_q[i] && viq_csr_q[i][1] && !o_csr_pending[1]) viq_csr_ok = 1'b0;
    end
    p_v512_viq_csr : assert (viq_csr_ok);
    if (non_grp_busy_q && active_csr_q[1]) begin
      p_v512_active_csr : assert (o_csr_pending[1]);
    end
  end

  logic past_valid = 1'b0;
  always_ff @(posedge i_clk) begin
    past_valid <= 1'b1;
    if (past_valid && !$past(i_rst) && !i_rst) begin
      if ($past(
              alloc_q_live
          ) && $past(
              alloc_q_is_varith
          ) && !$past(
              i_flush_spec
          ) && !$past(
              alloc_q_2_valid && (alloc_q_2_tag == alloc_q_tag)
          ) && !$past(
              i_commit_valid && (i_commit_tag == alloc_q_tag)
          )) begin
        if (riscv_pkg::vector_matrix_ok($past(alloc_q_insn), 1'b1, 1'b1)) begin
          p_alloc_sets_rob_half : assert (rob_half_q[$past(alloc_q_tag)] == 1'b1);
          p_alloc_sets_wlog2_3 : assert (rob_wlog2_q[$past(alloc_q_tag)] == 2'd3);
          p_alloc_sets_wr_v0 :
          assert (rob_wr_v0_q[$past(alloc_q_tag)] == ($past(alloc_q_insn[11:7]) == 5'd0));
        end
      end

      // These checks follow pending bits across actual queue operations. They
      // do not prove queue order.
      if ($past(varith_commit_only) && is_bf16_mx($past(commit_insn))) begin
        p_cpush_captures_bf16 :
        assert (cpush_valid_q && is_bf16_mx(cpush_insn) && o_csr_pending[1]);
      end

      if ($past(push) && is_bf16_mx($past(cpush_insn))) begin
        p_push_bf16_captures_csr :
        assert (viq_valid_q[$past(tail_q)] && viq_csr_q[$past(tail_q)][1] && o_csr_pending[1]);
      end

      p_viq_retains_valid_csr :
      assert (viq_retained(
          $past(viq_valid_q),
          $past(viq_csr_q),
          $past(pop),
          $past(head_q),
          $past(push),
          $past(tail_q),
          viq_valid_q,
          viq_csr_q,
          o_csr_pending[1]
      ));

      if ($past(pop_non_grp)) begin
        p_pop_transfers_active_csr :
        assert (non_grp_busy_q && issued_non_grp_q &&
                (active_csr_q ==
                 ($past(viq_csr_q[head_q]) | ($past(eng_idle) ? 2'b00 : $past(active_csr_q)))));
      end

      if ($past(
              pop_non_grp
          ) && ($past(viq_csr_q[head_q][1]) || (!$past(eng_idle) && $past(active_csr_q[1])))) begin
        p_pop_bf16_keeps_pending : assert (non_grp_busy_q && active_csr_q[1] && o_csr_pending[1]);
      end

      if ($past(non_grp_busy_q && active_csr_q[1] && (issued_non_grp_q || !eng_idle))) begin
        p_active_owns_pending : assert (non_grp_busy_q && active_csr_q[1] && o_csr_pending[1]);
      end
    end
  end

  // Six covers check reachability from reset in the abstract unit model.
  if (COVER_FROM_RESET) begin : gen_reset_covers
    logic c_started_q = 1'b0;
    logic c_armed_q = 1'b0;
    logic [TagW-1:0] c_tag_q = '0;
    logic [4:0] c_vd_q = 5'd0;
    logic c_bf16_q = 1'b0;
    logic c_committed_q = 1'b0;
    logic c_popped_q = 1'b0;
    logic c_any_mx_popped_q = 1'b0;

    logic c_tag_older;
    assign c_tag_older = ov_no_wrap ?
        ((c_tag_q >= head_tag_q) && (c_tag_q < ov_tag_q)) :
        ((c_tag_q >= head_tag_q) || (c_tag_q < ov_tag_q));

    always_ff @(posedge i_clk) begin
      if (!c_started_q) begin
        assume (i_rst);
        c_started_q <= 1'b1;
      end else begin
        assume (!i_rst);
      end

      if (i_rst) begin
        c_armed_q         <= 1'b0;
        c_tag_q           <= '0;
        c_vd_q            <= 5'd0;
        c_bf16_q          <= 1'b0;
        c_committed_q     <= 1'b0;
        c_popped_q        <= 1'b0;
        c_any_mx_popped_q <= 1'b0;
      end else begin
        if (pop_mx_exec) c_any_mx_popped_q <= 1'b1;

        if (!c_armed_q) begin
          if (alloc_q_live && alloc_q_is_varith && !i_flush_spec &&
              !(alloc_q_2_valid && (alloc_q_2_tag == alloc_q_tag)) &&
              !(i_commit_valid && (i_commit_tag == alloc_q_tag)) &&
              riscv_pkg::vector_matrix_ok(alloc_q_insn, 1'b1, 1'b1) &&
              (alloc_q_insn[10:7] == 4'd0)) begin
            c_armed_q     <= 1'b1;
            c_tag_q       <= alloc_q_tag;
            c_vd_q        <= alloc_q_insn[11:7];
            c_bf16_q      <= is_bf16_mx(alloc_q_insn);
            c_committed_q <= 1'b0;
            c_popped_q    <= 1'b0;
          end
        end else begin
          if (!c_committed_q) begin
            if (i_flush_spec ||
                (i_flush_en && is_younger_tag(c_tag_q, i_flush_tag, head_tag_q)) ||
                (alloc_q_2_valid && (alloc_q_2_tag == c_tag_q)) ||
                (alloc_q_live && (alloc_q_tag == c_tag_q))) begin
              c_armed_q <= 1'b0;
            end else if (i_commit_valid && (i_commit_tag == c_tag_q)) begin
              if (varith_commit_only && (!c_bf16_q || is_bf16_mx(commit_insn))) begin
                c_committed_q <= 1'b1;
              end
              else c_armed_q <= 1'b0;
            end
          end else if (!c_popped_q && pop_mx_exec && !c_any_mx_popped_q && is_bf16_mx(e_insn)) begin
            c_popped_q <= 1'b1;
          end
        end

        c_v512_same_tag_blk_hi_half :
        cover (c_armed_q && !c_committed_q && (c_vd_q == 5'd0) && ov_in_chk &&
               (ov_vs2 == 5'd15) && !ov_masked && ov_rob_blk[c_tag_q]);
        c_v512_same_tag_blk_v0_mask :
        cover (c_armed_q && !c_committed_q && (c_vd_q == 5'd0) && ov_in_chk &&
               ov_masked && (ov_vs2 == 5'd24) && ov_rob_blk[c_tag_q]);
        c_v512_same_tag_opp_half_free :
        cover (c_armed_q && !c_committed_q && (c_vd_q == 5'd0) && ov_in_chk &&
               c_tag_older && !ov_masked && !ov_is_mask_red && (ov_vs2 == 5'd24) &&
               !ov_rob_blk[c_tag_q]);
        c_v512_same_tag_wraparound_blk :
        cover (c_armed_q && !c_committed_q && (c_vd_q == 5'd16) && ov_in_chk &&
               (head_tag_q > ov_tag_q) && (ov_vs2 == 5'd31) && !ov_masked &&
               ov_rob_blk[c_tag_q]);
        c_v512_bf16_sim_push_pop :
        cover (push && is_bf16_mx(cpush_insn) && pop_non_grp && viq_csr_q[head_q][1] &&
               o_csr_pending[1]);
        c_v512_bf16_real_flag_pulse :
        cover (c_armed_q && c_bf16_q && c_committed_q && c_popped_q &&
               mx_flags_valid && o_fp_flags_valid && o_csr_pending[1]);
      end
    end
  end
endmodule

`ifdef UNIT_COVER_WITH_MX
bind vec_unit zvvm_unit_v512_hazard #(
    .ClassW          (ClassW),
    .COVER_FROM_RESET(1'b1)
) u_zvvm_v512_hazard_props (
`else
bind vec_unit zvvm_unit_v512_hazard #(
    .ClassW          (ClassW),
    .COVER_FROM_RESET(1'b0)
) u_zvvm_v512_hazard_props (
`endif
    .i_clk             (i_clk),
    .i_rst             (i_rst),
    .alloc_q_live      (alloc_q_live),
    .alloc_q_is_varith (alloc_q_is_varith),
    .alloc_q_tag       (alloc_q_tag),
    .alloc_q_2_valid   (alloc_q_2_valid),
    .alloc_q_2_tag     (alloc_q_2_tag),
    .i_flush_spec      (i_flush_spec),
    .i_flush_en        (i_flush_en),
    .i_flush_tag       (i_flush_tag),
    .i_commit_valid    (i_commit_valid),
    .i_commit_tag      (i_commit_tag),
    .alloc_q_insn      (alloc_q_insn),
    .alloc_class       (alloc_class),
    .rob_vwrite_q      (rob_vwrite_q),
    .rob_vload_q       (rob_vload_q),
    .rob_wr_v0_q       (rob_wr_v0_q),
    .rob_half_q        (rob_half_q),
    .rob_vd_q          (rob_vd_q),
    .rob_wlog2_q       (rob_wlog2_q),
    .head_tag_q        (head_tag_q),
    .ov_tag_q          (ov_tag_q),
    .ov_in_chk         (ov_state_q == OV_CHK),
    .ov_vs2            (ov_vs2),
    .ov_masked         (ov_masked),
    .ov_is_mask_red    (ov_is_mask_red),
    .ov_rob_blk        (ov_rob_blk),
    .cpush_valid_q     (cpush_valid_q),
    .cpush_vd_q        (cpush_vd_q),
    .push_class        (push_class),
    .push_wr_mask      (push_wr_mask),
    .cpush_insn        (cpush_entry_q[EntryW-1-:32]),
    .varith_commit_only(varith_commit_only),
    .commit_insn       (insn_q[i_commit_tag]),
    .push              (push),
    .pop               (pop),
    .pop_non_grp       (pop_non_grp),
    .pop_mx_exec       (pop_mx_exec),
    .e_insn            (e_insn),
    .head_q            (head_q),
    .tail_q            (tail_q),
    .viq_valid_q       (viq_valid_q),
    .viq_csr_q         (viq_csr_q),
    .o_csr_pending     (o_csr_pending),
    .eng_idle          (eng_idle),
    .issued_non_grp_q  (issued_non_grp_q),
    .non_grp_busy_q    (non_grp_busy_q),
    .active_csr_q      (active_csr_q),
    .o_fp_flags_valid  (o_fp_flags_valid),
`ifdef UNIT_COVER_WITH_MX
    .mx_flags_valid    (u_engine.mx_flags_valid)
`else
    .mx_flags_valid    (1'b0)
`endif
);
