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

// Register pairs for the induction of bf16_off_equiv. The executor's return
// stage is checked at its capture edge. The induction asserts that the
// remaining pairs are equal. The reference lanes of these tasks are a copy of the
// current lane without its BF16 additions (bf16_reference/README.md), so
// the lane registers pair by name.
//
// A reset clears the registers in the CLEARED lists. The registers in the HELD
// lists keep a value that no reset defines. bf16_off_equiv compares runs in
// which both copies leave the first reset with the same such values.

// vec_f2f_widen
`define WIDEN_HELD(p) \
  {p.double_q, p.sign_q, p.zero_q, p.special_q, p.nan_q, p.exp_q, p.frac_q, p.distance_q}

// vec_f2f
`define F2F_CLEARED(p) \
  {p.v}
`define F2F_HELD(p) \
  {p.o_flags, p.o_result, p.s0_a, p.s0_rm, p.s1_exp, p.s1_sig, p.s2_blz, p.s2_bz, p.s2_exp, \
   p.s2_sig, p.s3_exp, p.s3_lz, p.s3_sig, p.s4_exp, p.s4_rsh, p.s4_win, p.s5_carry_full, \
   p.s5_exp, p.s5_exp_full, p.s5_win, p.s5_xsticky, p.s6_ef0, p.s6_ef1, p.s6_inexact, p.s6_jam, \
   p.s6_ovf_eq, p.s6_ovf_gt, p.s6_sig, p.s6_tiny, p.s6_up, p.s7_ef0, p.s7_ef1, p.s7_inexact, \
   p.s7_ovf_eq, p.s7_ovf_gt, p.s7_sig, p.s7_tiny}

// fp_fma_pipe
`define PIPE_CLEARED(p) \
  {p.valid_q}
`define PIPE_HELD(p) \
  {p.r1_a, p.r1_b, p.r1_c, p.r1_d, p.r1_ma, p.r1_mb, p.r1_mul, p.r1_neg_c, p.r1_neg_prod, \
   p.r1_rm, p.r2_bt, p.r2_c_zero, p.r2_d, p.r2_mc, p.r2_mc_tz, p.r2_nv, p.r2_prod_zero, \
   p.r2_res_inf, p.r2_res_inf_sign, p.r2_res_nan, p.r2_rm, p.r2_shamt, p.r2_sp, p.r2_sub, \
   p.r2_t00, p.r2_t01, p.r2_t10, p.r2_t11, p.r3_barrier, p.r3_both_zero, p.r3_bt, p.r3_cw, \
   p.r3_d, p.r3_nv, p.r3_pa, p.r3_pb, p.r3_res_inf, p.r3_res_inf_sign, p.r3_res_nan, p.r3_rm, \
   p.r3_sp, p.r3_sub, p.r4_barrier, p.r4_both_zero, p.r4_bt, p.r4_d, p.r4_nv, p.r4_res_inf, \
   p.r4_res_inf_sign, p.r4_res_nan, p.r4_rm, p.r4_s1, p.r4_s2, p.r4_sp, p.r4_sub, p.r5_bt, \
   p.r5_d, p.r5_lz, p.r5_mag, p.r5_nv, p.r5_res_inf, p.r5_res_inf_sign, p.r5_res_nan, p.r5_rm, \
   p.r5_sign, p.r5_tz, p.r5_zero, p.r5_zero_sign, p.r6_d, p.r6_ebase, p.r6_nv, p.r6_res_inf, \
   p.r6_res_inf_sign, p.r6_res_nan, p.r6_rm, p.r6_sign, p.r6_stk_d, p.r6_stk_s, p.r6_top, \
   p.r6_xstk_d, p.r6_xstk_s, p.r6_zero, p.r6_zero_sign, p.r7_flags, p.r7_result}

// vec_fdivsqrt_multi
`define DIV_CLEARED(p) \
  {p.state, p.o_valid, p.early_exact_q}
`define DIV_HELD(p) \
  {p.a_q, p.b_q, p.cnt, p.divisor, p.ef0, p.ef1, p.exp_a, p.exp_b, p.exp_n, p.exp_r, p.fmt_q, \
   p.inexact, p.lz_a, p.lz_b, p.o_flags, p.o_result, p.op_sqrt, p.ovf_eq, p.ovf_gt, p.q, p.q3p1, \
   p.rad, p.rem, p.rm, p.sig_a, p.sig_b, p.sig_r, p.sign_q, p.spec_flags_q, p.spec_q, \
   p.spec_val_q, p.tiny, p.win, p.xsticky}

// vec_fp_estimate_multi
`define ESTIMATE_CLEARED(p) \
  {p.valid_q, p.o_valid}
`define ESTIMATE_HELD(p) \
  {p.ef_s0_q, p.estimate_s2_q, p.exp_s1_q, p.fmt_s0_q, p.fmt_s1_q, p.fmt_s2_q, p.frac_s0_q, \
   p.inf_s0_q, p.inf_s1_q, p.inf_s2_q, p.lz_s0_q, p.nan_s0_q, p.nan_s1_q, p.nan_s2_q, \
   p.o_flags, p.o_fmt, p.o_result, p.out_exp_s2_q, p.rm_s0_q, p.rm_s1_q, p.rm_s2_q, \
   p.rsqrt_s0_q, p.rsqrt_s1_q, p.rsqrt_s2_q, p.sig7_s1_q, p.sign_s0_q, p.sign_s1_q, \
   p.sign_s2_q, p.snan_s0_q, p.snan_s1_q, p.snan_s2_q, p.zero_s0_q, p.zero_s1_q, p.zero_s2_q}

// vec_f2i_multi
`define F2I_CLEARED(p) \
  {p.valid_q, p.o_valid}
`define F2I_HELD(p) \
  {p.amount, p.discard, p.fixed_q, p.inc_q, p.integer_q, p.invalid_q, p.nan_q, p.nx, p.nx_q, \
   p.o_flags, p.o_fmt, p.o_iw, p.o_result, p.raw, p.rounded, p.sig, p.sign_q, p.signed_q, \
   p.sticky_q, p.xsticky}

// vec_i2f_multi
`define I2F_CLEARED(p) \
  {p.valid_q, p.o_valid}
`define I2F_HELD(p) \
  {p.blocks, p.e, p.exp5, p.exp6, p.inc5, p.lz, p.mag2, p.mag3, p.magnitude, p.nx5, p.nx6, \
   p.o_flags, p.o_fmt, p.o_iw, p.o_result, p.raw, p.rounded, p.sig5, p.sign_q, p.signed_q, \
   p.win, p.zero_q}

// vec_fp_misc_multi
`define MISC_CLEARED(p) \
  {p.s0_valid, p.o_valid}
`define MISC_HELD(p) \
  {p.fmt, p.o_flags, p.o_fmt, p.o_result, p.op, p.raw_a, p.raw_b}

// vec_fp_lane
`define LANE_CLEARED(p) \
  {p.entry_valid_q, p.select_valid_q, p.wide_valid_q, p.wide_nv_q, p.o_valid}
`define LANE_HELD(p) \
  {p.aw_q, p.dw_q, p.entry_a_q, p.entry_aw_q, p.entry_b_q, p.entry_bw_q, p.entry_c_q, \
   p.entry_dw_q, p.entry_kind_q, p.entry_neg_add_q, p.entry_neg_prod_q, p.entry_op_q, \
   p.entry_rm_q, p.entry_signed_q, p.kind_q, p.o_flags, p.o_result, p.wide_a_narrow_q, \
   p.wide_a_nv_q, p.wide_b_nv_q}

// vec_ordered_add
`define ADD_CLEARED(p) \
  {p.valid_q}
`define ADD_HELD(p) \
  {p.big_q, p.small_q, p.shift_q, p.exp_q, p.subtract_q, p.meta_q, p.add_big, p.add_small, \
   p.add_exp, p.add_subtract, p.add_meta, p.barrier_q, p.sum_q, p.sum_exp_q, p.sum_meta_q, \
   p.zero_q, p.norm_q, p.norm_exp_q, p.norm_meta_q, p.o_result, p.o_flags}

// vec_fp_contexts
`define CONTEXTS_CLEARED(p) \
  {p.valid_q, p.head_q, p.tail_q, p.o_done, p.o_flags_valid}
`define CONTEXTS_HELD(p) \
  {p.conflict_q, p.finished_q, p.o_flags, p.overlap_q}

// vec_fp_exec
`define EXEC_CLEARED(p) \
  {p.broadcast_pending_q, p.feedback_active_q, p.feedback_q, p.ordered_more_q, \
   p.prefetch_age_q, p.prepare_forward_q, p.prepare_match_q, p.state, \
   p.stream_we_q, p.tag_count_q, p.tag_head_q, p.tag_tail_q, p.return_remaining_q}
`define EXEC_HELD(p) \
  {p.a_q, p.acc_flags_q, p.acc_q, p.active_q, p.aw, p.b_q, p.broadcast_byte_q, \
   p.broadcast_context_q, p.broadcast_last_q, p.broadcast_limit_q, p.broadcast_live_q, \
   p.broadcast_pattern_q, p.broadcast_q, p.bw, p.c_q, p.context_q, p.conversion, p.dest_a_q, \
   p.dw, p.first_snapshot_q, p.flags_q, p.forward_owner_q, p.forward_sources_q, p.forwardable_q, \
   p.group_width, p.idx_done_q, p.idx_q, p.insn_q, p.lane_kind_q, p.lane_neg_add_q, \
   p.lane_neg_prod_q, p.lane_op_q, p.lane_rm_q, p.lane_signed_q, p.limit_q, \
   p.mask_dest, p.mask_q, p.merge_op, p.ordered_next_a_q, p.ordered_next_active_q, \
   p.ordered_sum_q, p.prefetch_insn_q, p.prefetch_rw_q, p.prepare_sew_q, p.raddr_q, p.reduce_op, \
   p.regs_q, p.result_q, p.rm_q, p.scalar_element_q, \
   p.scalar_form, p.scalar_move, p.scalar_q, p.serial_waddr_q, p.serial_wbe_q, p.serial_wdata_q, \
   p.sew_q, p.slide_op, p.source_idx_q, p.stream_a_q, p.stream_active_q, p.stream_b_q, \
   p.stream_c_q, p.stream_context_q, p.stream_offsets_q, p.stream_q, p.stream_waddr_q, \
   p.stream_wbe_q, p.stream_wdata_q, p.swap_ab_q, p.take_b_q, p.vl_q, p.write_q}

// fp_engine
`define ENGINE_CLEARED(p) \
  {p.state_q}
`define ENGINE_HELD(p) \
  {p.ca_q, p.cb_q, p.cc_q, p.cnt_q, p.dec_q, p.div_rem_q, p.e_q, p.ea_q, p.eb_q, p.ec_q, \
   p.eff_sub_q, p.ex_q, p.f2i_edge_q, p.f2i_over_q, p.fast_i2f_abs_q, p.fast_i2f_lz_q, \
   p.fast_i2f_norm_q, p.flags_q, p.fli_q, p.inexact_q, p.mul_a_q, p.mul_b_q, p.oor_q, p.opa_q, \
   p.opb_q, p.opc_q, p.q_q, p.qlast_q, p.r_q, p.rem_nz_q, p.res_q, p.ret_q, p.rm_q, \
   p.round_up_q, p.sh_cnt_q, p.sh_collapse_q, p.sh_x_q, p.sr_q, p.sx_q, p.tiny_q, p.x_q, \
   p.zero_res_q, p.zr_q, p.zx_q}

// Compare from the state after the first reset edge. Later resets are part of
// the run. A flag that the induction knows to be low in every state it starts
// from leaves each pair as one equality, which lets the solver merge the copies.
logic initial_state, first_state;
initial_state u_initial (.o_initial(initial_state));
always_ff @(posedge i_clk) first_state <= initial_state;

`define CLEARED(A, B) \
  always_comb if (!initial_state) assert ((A) == (B));
`define HELD(A, B) \
  always_comb begin \
    if (first_state) assume ((A) == (B)); \
    if (!initial_state) assert ((A) == (B)); \
  end

`define F2F_PAIR(G, D) \
  `CLEARED(`F2F_CLEARED(G), `F2F_CLEARED(D)) \
  `HELD(`F2F_HELD(G), `F2F_HELD(D)) \
  for (genvar k = 1; k <= 7; k++) begin : g_stage \
    `HELD(({G.rmq[k], G.sgn[k], G.spec[k]}), ({D.rmq[k], D.sgn[k], D.spec[k]})) \
  end

`define LANE_PAIR(G, D) \
  `CLEARED(`LANE_CLEARED(G), `LANE_CLEARED(D)) \
  `HELD(`LANE_HELD(G), `LANE_HELD(D)) \
  always_comb begin \
    if (first_state) assume (D.kind_q != 7); \
    if (!initial_state) begin \
      assert (D.kind_q != 7); \
      if (D.entry_valid_q) assert (D.entry_kind_q != 7); \
    end \
  end \
  for (genvar k = 0; k < 9; k++) begin : g_select \
    `HELD(G.select_q[k], D.select_q[k]) \
    always_comb \
      if (!initial_state && D.select_valid_q[k]) assert (D.select_q[k][6:4] != 7); \
  end \
  for (genvar k = 0; k < 2; k++) begin : g_wide \
    `HELD( \
        ({G.wide_a_q[k], G.wide_b_q[k], G.wide_c_q[k], G.wide_dw_q[k], G.wide_neg_q[k], \
          G.wide_op_q[k], G.wide_rm_q[k]}), \
        ({D.wide_a_q[k], D.wide_b_q[k], D.wide_c_q[k], D.wide_dw_q[k], D.wide_neg_q[k], \
          D.wide_op_q[k], D.wide_rm_q[k]})) \
  end \
  `HELD(`WIDEN_HELD(G.u_widen_a), `WIDEN_HELD(D.u_widen_a)) \
  `HELD(`WIDEN_HELD(G.u_widen_b), `WIDEN_HELD(D.u_widen_b)) \
  `CLEARED(`PIPE_CLEARED(G.u_fd_fma.u_pipe), `PIPE_CLEARED(D.u_fd_fma.u_pipe)) \
  `HELD(`PIPE_HELD(G.u_fd_fma.u_pipe), `PIPE_HELD(D.u_fd_fma.u_pipe)) \
  `HELD(({G.u_fd_fma.double_q, G.u_fd_fma.half_q}), \
      ({D.u_fd_fma.double_q, D.u_fd_fma.half_q})) \
  `CLEARED(`DIV_CLEARED(G.u_div), `DIV_CLEARED(D.u_div)) \
  `HELD(`DIV_HELD(G.u_div), `DIV_HELD(D.u_div)) \
  `CLEARED(`ESTIMATE_CLEARED(G.u_estimate), `ESTIMATE_CLEARED(D.u_estimate)) \
  `HELD(`ESTIMATE_HELD(G.u_estimate), `ESTIMATE_HELD(D.u_estimate)) \
  `CLEARED(`MISC_CLEARED(G.u_misc), `MISC_CLEARED(D.u_misc)) \
  `HELD(`MISC_HELD(G.u_misc), `MISC_HELD(D.u_misc)) \
  `CLEARED(`F2I_CLEARED(G.u_f2i), `F2I_CLEARED(D.u_f2i)) \
  `HELD(`F2I_HELD(G.u_f2i), `F2I_HELD(D.u_f2i)) \
  for (genvar k = 0; k < 5; k++) begin : g_f2i \
    `HELD(({G.u_f2i.fmt_q[k], G.u_f2i.iw_q[k]}), ({D.u_f2i.fmt_q[k], D.u_f2i.iw_q[k]})) \
    if (k < 3) begin : g_rm \
      `HELD(G.u_f2i.rm_q[k], D.u_f2i.rm_q[k]) \
    end \
  end \
  `CLEARED(`I2F_CLEARED(G.u_i2f), `I2F_CLEARED(D.u_i2f)) \
  `HELD(`I2F_HELD(G.u_i2f), `I2F_HELD(D.u_i2f)) \
  for (genvar k = 0; k < 7; k++) begin : g_i2f \
    `HELD(({G.u_i2f.fmt_q[k], G.u_i2f.iw_q[k], G.u_i2f.rm_q[k]}), \
        ({D.u_i2f.fmt_q[k], D.u_i2f.iw_q[k], D.u_i2f.rm_q[k]})) \
  end \
  if (VectorZvfh) begin : g_half \
    `HELD(({G.u_fd_fma.u_pipe.g_half.half_q, G.u_fd_fma.u_pipe.g_half.r6_stk, \
            G.u_fd_fma.u_pipe.g_half.r6_xstk, G.u_fd_fma.u_pipe.g_half.r7_half_result, \
            G.u_fd_fma.u_pipe.g_half.r7_half_flags}), \
        ({D.u_fd_fma.u_pipe.g_half.half_q, D.u_fd_fma.u_pipe.g_half.r6_stk, \
          D.u_fd_fma.u_pipe.g_half.r6_xstk, D.u_fd_fma.u_pipe.g_half.r7_half_result, \
          D.u_fd_fma.u_pipe.g_half.r7_half_flags})) \
  end \
  for (genvar w = 2; w <= 3; w++) begin : g_width \
    if (1) begin : g_narrower \
      `F2F_PAIR(G.g_source[w].g_dest[w-1].g_f2f.u_convert, \
          D.g_source[w].g_dest[w-1].g_f2f.u_convert) \
    end \
  end

// Check the current FIFO even when the old executor uses a different
// issue clock. The separate control induction uses the same assertions.
`include "bf16_tag_checks.svh"

// The executor.
if (1) begin : g_executor
  `CLEARED(`EXEC_CLEARED(gold), `EXEC_CLEARED(dut))
  `HELD(`EXEC_HELD(gold), `EXEC_HELD(dut))
  // The reference registers a lane return before packing it. The executor
  // packs directly from the lanes and the head tag on the capture edge.
  always_ff @(posedge i_clk) begin
    if (!initial_state) begin
      assert (gold.return_valid_q == $past(!i_rst && dut.stream_result));
      if (gold.return_valid_q) begin
        assert (gold.return_data_q == $past(dut.lane_results));
        assert (gold.return_active_q == $past(dut.head_active_q));
        assert (gold.return_context_q == $past(dut.head_context_q));
        assert (gold.return_dw_q == $past(dut.head_dw_q));
        assert (gold.return_flags_q == $past(dut.beat_flags));
        assert (gold.return_vd_q == $past(dut.tag_vd_q[dut.tag_head_q]));
        assert (gold.return_byte_q == $past(dut.tags_q[dut.tag_head_q] << dut.head_dw_q));
      end
    end
  end
  for (genvar k = 0; k < 32; k++) begin : g_tag
    `HELD(({
          gold.tags_q[k],
          gold.tag_active_q[k],
          gold.tag_context_q[k],
          gold.tag_vd_q[k],
          gold.tag_dw_q[k]
          }), ({
          dut.tags_q[k], dut.tag_active_q[k], dut.tag_context_q[k], dut.tag_vd_q[k], dut.tag_dw_q[k]
          }))
  end
  `CLEARED(`CONTEXTS_CLEARED(gold.u_contexts), `CONTEXTS_CLEARED(dut.u_contexts))
  `HELD(`CONTEXTS_HELD(gold.u_contexts), `CONTEXTS_HELD(dut.u_contexts))
  for (genvar k = 0; k < 2; k++) begin : g_owner
    `HELD(({
          gold.forward_sew_q[k],
          gold.forward_vl_q[k],
          gold.u_contexts.rw_q[k],
          gold.u_contexts.wr_q[k],
          gold.u_contexts.pending_q[k],
          gold.u_contexts.flags_q[k]
          }), ({
          dut.forward_sew_q[k],
          dut.forward_vl_q[k],
          dut.u_contexts.rw_q[k],
          dut.u_contexts.wr_q[k],
          dut.u_contexts.pending_q[k],
          dut.u_contexts.flags_q[k]
          }))
    `CLEARED(gold.u_forward.valid_q[k], dut.u_forward.valid_q[k])
    for (genvar b = 0; b < VLEN / 64; b++) begin : g_beat
      `HELD(gold.u_forward.data_q[k][b], dut.u_forward.data_q[k][b])
    end
  end
  `CLEARED(gold.u_ordered_sum.widen_valid_q, dut.u_ordered_sum.widen_valid_q)
  `HELD(({
        gold.u_ordered_sum.widening, gold.u_ordered_sum.converted_q, gold.u_ordered_sum.signaling_q
        }), ({
        dut.u_ordered_sum.widening, dut.u_ordered_sum.converted_q, dut.u_ordered_sum.signaling_q}))
  `HELD(`WIDEN_HELD(gold.u_ordered_sum.u_widen), `WIDEN_HELD(dut.u_ordered_sum.u_widen))
  for (genvar w = 1; w <= 3; w++) begin : g_width
    if (w > 1) begin : g_widen
      `HELD(gold.u_ordered_sum.g_format[w].g_widen_invalid.invalid_q,
            dut.u_ordered_sum.g_format[w].g_widen_invalid.invalid_q)
    end
    `CLEARED(`ADD_CLEARED(gold.u_ordered_sum.g_format[w].u_add),
             `ADD_CLEARED(dut.u_ordered_sum.g_format[w].u_add))
    `HELD(`ADD_HELD(gold.u_ordered_sum.g_format[w].u_add),
          `ADD_HELD(dut.u_ordered_sum.g_format[w].u_add))
    if (w == 3) begin : g_distance
      `HELD(({
            gold.u_ordered_sum.g_format[w].u_add.g_parallel_distance.a_big_q,
            gold.u_ordered_sum.g_format[w].u_add.g_parallel_distance.ab_q,
            gold.u_ordered_sum.g_format[w].u_add.g_parallel_distance.ba_q
            }), ({
            dut.u_ordered_sum.g_format[w].u_add.g_parallel_distance.a_big_q,
            dut.u_ordered_sum.g_format[w].u_add.g_parallel_distance.ab_q,
            dut.u_ordered_sum.g_format[w].u_add.g_parallel_distance.ba_q
            }))
    end
  end
end
if (1) begin : g_lane_0
  `LANE_PAIR(gold.u_lane, dut.u_lane)
end
if (1) begin : g_lane_1
  `LANE_PAIR(gold.g_lane[1].u_lane, dut.g_lane[1].u_lane)
end

// The scalar engine.
if (1) begin : g_scalar
  `CLEARED(`ENGINE_CLEARED(old_engine), `ENGINE_CLEARED(engine))
  `HELD(`ENGINE_HELD(old_engine), `ENGINE_HELD(engine))
  `HELD(({old_engine.g_fma_div.div_d1_q, old_engine.g_fma_div.div_d3_q}), ({
        engine.g_fma_div.div_d1_q, engine.g_fma_div.div_d3_q}))
  // Without half-precision arithmetic, only conversions between formats and
  // moves have a half operand or result, and none has both. Fast-path
  // FP-to-integer and normal-range FP-to-FP launches are excluded on scalar
  // start while special operands, FCVTMOD.W.D, and subnormal format
  // conversions remain in lockstep.
  always_comb
    if (!initial_state && engine.state_q != 0) begin
      assert (!engine.dec_q.src_h || !engine.dec_q.dst_h);
      assert (!engine.dec_q.src_h || engine.dec_q.cls == 5 || engine.dec_q.cls == 12);
      assert (!engine.dec_q.dst_h || engine.dec_q.cls == 5 || engine.dec_q.cls == 13);
      if (engine.state_q == 1)
        assert (!is_fast_fcvt_dec(
            engine.dec_q.cls,
            engine.dec_q.src_d,
            engine.dec_q.src_h,
            engine.dec_q.dst_d,
            engine.dec_q.dst_h,
            engine.dec_q.int_w,
            engine.dec_q.int_u,
            engine.dec_q.alt,
            engine.opa_q
        ));
      if (engine.state_q == 2) begin
        if (engine.dec_q.cls == 7 && !engine.dec_q.alt) assert (engine.f2i_special);
        if (engine.dec_q.cls == 5)
          assert ((engine.sp_kind != 0) || engine.ca_q.exp_zero ||
                  (!((engine.dec_q.dst_d && !engine.dec_q.src_d) ||
                     (!engine.dec_q.dst_d && !engine.dec_q.dst_h && engine.dec_q.src_h)) &&
                   (engine.ea_q < engine.emin_p)));
      end
      if (engine.state_q == 34 || engine.state_q == 35) assert (engine.dec_q.cls == 6);
    end
  for (genvar s = 0; s < 3; s++) begin : g_stage
    for (genvar t = 0; t < 4; t++) begin : g_term
      `HELD(old_engine.g_fma_div.u_sig_mul.pipe_terms[s][t],
            engine.g_fma_div.u_sig_mul.pipe_terms[s][t])
    end
  end
end

// The registers only the current copy has. No BF16 instruction is presented,
// so none is in flight. PRE and SNAP load the selects that steer one.
wire decoded = dut.state != 0 && dut.state != 1;  // after PRE
wire selected = decoded && dut.state != 2 && dut.state != 3;  // after SNAP
wire settled = selected && dut.state != 4 && dut.state != 8 && dut.state != 17;  // a cycle later
always_comb
  if (!initial_state) begin
    if (dut.state != 0)
      assert (!vector_bf16(
          dut.insn_q
      ) && !((dut.insn_q[14:12] == 3'd5) && (dut.insn_q[31:26] == 6'h10)));
    if (decoded) assert (!dut.bf_q && !dut.bf_mac_q && !dut.scalar_move);
    if (selected) assert (!dut.expand_q && dut.lane_kind_q != 7);
    // Both issue predictions are computed from those selects one cycle early.
    // Only the issuing state reads them.
    if (settled)
      assert ({gold.lane_ready_q, gold.order_ok_q} == {dut.lane_ready_q, dut.order_ok_q});
    assert (!dut.roll_q && !dut.force_addr_q && !dut.swapped_q && !dut.bf_roll_q);
    assert (!dut.bf_roll_installed_q);
    assert (dut.serial_we_q == (dut.state == 13 && dut.write_q));
    assert (!(engine.state_q inside {37, 38, 39, 40}));
  end
if (VectorZvfbfmin) begin : g_vector_converter
  always_comb
    if (!initial_state)
      assert (dut.u_lane.g_bf16.u_convert.valid_q == 0 &&
              dut.g_lane[1].u_lane.g_bf16.u_convert.valid_q == 0);
end
if (Zfbfmin) begin : g_scalar_converter
  always_comb if (!initial_state) assert (engine.g_bf16.u_convert.valid_q == 0);
end
