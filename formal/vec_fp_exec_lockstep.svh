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

// Caller induction for two instances of vec_fp_exec with estimates,
// divide and square root excluded. In the ordinary mode both run
// current control, including the same masked-beat scan. The launch
// checks compare pins and both copies see a common payload on matching
// lane and ordered-sum returns. This tests independence from early
// read data and uninitialized state under the selected configuration.
// In the compare/min/max and FP16 sum modes only dut runs. Return tags
// require tracking the observed launches. Check the control protocol and
// the initial min/max snapshot separately. This does not establish that
// every required element launches or that all operands and writes are
// correct. The standalone lane and sum checks have their own domains.
wire lane0_ret_eq = gold.lane_returns[0] && dut.lane_returns[0];
wire lane1_ret_eq = gold.lane_returns[1] && dut.lane_returns[1];
wire ord_ret_eq = gold.ordered_valid && dut.ordered_valid;
(* keep *) wire [68:0] lane0_gold = cv_value[0];
(* keep *) wire [68:0] lane0_dut = lane0_ret_eq ? cv_value[0] : cv_value[1];
(* keep *) wire [68:0] lane1_gold = cv_value[2];
(* keep *) wire [68:0] lane1_dut = lane1_ret_eq ? cv_value[2] : cv_value[3];
(* keep *) wire [68:0] ord_gold = cv_value[4];
(* keep *) wire [68:0] ord_dut = ord_ret_eq ? cv_value[4] : cv_value[5];

// The design's ordered-sum request in this cycle and the previous one.
wire [134:0] ordered_pins = {
  dut.u_ordered_sum.i_aw,
  dut.u_ordered_sum.i_dw,
  dut.u_ordered_sum.i_rm,
  dut.u_ordered_sum.i_a,
  dut.u_ordered_sum.i_acc
};
logic [134:0] ordered_pins_q;
always @(posedge i_clk) ordered_pins_q <= ordered_pins;

// Structural helper for REGISTERED_HAZARD conflict check.
function automatic logic ctx_conflicts(input logic [31:0] a_rw, input logic [31:0] a_wr,
                                       input logic [31:0] b_rw, input logic [31:0] b_wr);
  ctx_conflicts = |((a_rw & b_wr) | (a_wr & b_rw));
endfunction

// Active lane-control lockstep for both candidate lanes (u_lane and g_lane[1].u_lane).
// Reuses the exact control/timing invariants verified in specialized_prove.
// In compare/min-max mode only the DUT runs. The entry, two miscellaneous
// stages and registered return account for every occupied calendar slot.
wire lock_en = seen && !changed_mode;

`define LANE_CTRL_LOCKSTEP(G_L, D_L, K_IDX) \
  always_comb \
    if (lock_en) begin \
      assert (G_L.o_valid == D_L.o_valid); \
      assert (G_L.o_valid == due[K_IDX][0]); \
      if (gold.state >= 4 || gold.mm_active_q) \
        assert ({G_L.o_ready, G_L.o_ready_next, G_L.o_latency} == \
                {D_L.o_ready, D_L.o_ready_next, D_L.o_latency}); \
      assert (G_L.entry_valid_q == D_L.entry_valid_q); \
      assert (G_L.wide_valid_q == D_L.wide_valid_q); \
      assert (G_L.select_valid_q == D_L.select_valid_q); \
      for (int j = 0; j < 9; j++) \
        if (G_L.select_valid_q[j]) assert (G_L.select_q[j] == D_L.select_q[j]); \
      assert (remaining[K_IDX] <= 65 && (due[K_IDX] >> (remaining[K_IDX] + 1)) == 0); \
      assert (due[K_IDX] == 0 ? remaining[K_IDX] == 0 : due[K_IDX][remaining[K_IDX]]); \
      if (G_L.accept) begin \
        assert ({G_L.entry_kind_q, G_L.entry_op_q, G_L.entry_aw_q, G_L.entry_bw_q, \
                 G_L.entry_dw_q, G_L.entry_signed_q, G_L.entry_rm_q} == \
                {D_L.entry_kind_q, D_L.entry_op_q, D_L.entry_aw_q, D_L.entry_bw_q, \
                 D_L.entry_dw_q, D_L.entry_signed_q, D_L.entry_rm_q}); \
        assert (G_L.entry_kind_q < 6 && G_L.entry_kind_q != 2); \
        if (G_L.entry_kind_q == 0) begin \
          assert (G_L.entry_dw_q != 0); \
          if (G_L.widening) begin \
            assert (G_L.entry_dw_q >= 2 && G_L.entry_bw_q + 1 == G_L.entry_dw_q && \
                    (G_L.entry_aw_q == G_L.entry_dw_q || G_L.entry_aw_q + 1 == G_L.entry_dw_q)); \
          end \
        end \
        if (G_L.entry_kind_q == 1) assert (G_L.entry_dw_q != 0); \
        if (G_L.entry_kind_q inside {3, 4, 5}) begin \
          assert (G_L.entry_aw_q + 1 >= G_L.entry_dw_q && G_L.entry_dw_q + 1 >= G_L.entry_aw_q); \
          if (G_L.entry_kind_q != 4) assert (G_L.entry_aw_q != 0); \
          if (G_L.entry_kind_q != 3) assert (G_L.entry_dw_q != 0); \
          if (G_L.entry_kind_q == 5) assert (G_L.entry_dw_q != G_L.entry_aw_q); \
        end \
      end \
      assert (!exclusive[K_IDX] && !iter_out[K_IDX]); \
      if (iter_ret[K_IDX]) assert (due[K_IDX][0]); \
      assert (remaining[K_IDX] <= 10); \
      assert (due[K_IDX][65:11] == 0); \
      if (G_L.accept) assert (G_L.entry_kind_q != 2 && G_L.entry_kind_q != 6); \
      assert (due[K_IDX][10:1] == ({1'b0, G_L.select_valid_q} | \
              (G_L.accept ? (10'd1 << G_L.accept_depth) : 10'd0))); \
      assert (!({1'b0, G_L.select_valid_q} & \
              (G_L.accept ? (10'd1 << G_L.accept_depth) : 10'd0))); \
      if (G_L.accept) \
        assert (G_L.accept_depth > 0 && G_L.accept_depth <= 9 && \
                remaining[K_IDX] == G_L.accept_depth + 1); \
      assert (G_L.u_div.state == 0 && D_L.u_div.state == 0); \
      assert (G_L.u_estimate.valid_q == 3'b0 && D_L.u_estimate.valid_q == 3'b0); \
      assert (!G_L.div_v && !D_L.div_v && !G_L.estimate_v && !D_L.estimate_v); \
      assert (G_L.div_ready == D_L.div_ready && G_L.estimate_ready == D_L.estimate_ready); \
      assert (G_L.div_ready_next == D_L.div_ready_next && \
              G_L.estimate_ready_next == D_L.estimate_ready_next); \
      if (!iter_out[K_IDX] && !G_L.select_valid_q[0]) \
        assert (!G_L.result_valid && !D_L.result_valid); \
      if (G_L.wide_valid_q[1] && G_L.accept) \
        assert (G_L.entry_kind_q != 0 || G_L.widening); \
    end else if (seen && changed_cmp_mm) begin \
      assert (!exclusive[K_IDX] && !iter_out[K_IDX] && !iter_ret[K_IDX]); \
      assert (D_L.u_div.state == 0 && !D_L.div_v); \
      assert (due[K_IDX] == 66'({D_L.entry_valid_q, D_L.u_misc.s0_valid, \
                                 D_L.misc_v, D_L.o_valid})); \
      assert (remaining[K_IDX] == (due[K_IDX][3] ? 7'd3 : due[K_IDX][2] ? 7'd2 : \
                                   due[K_IDX][1] ? 7'd1 : 7'd0)); \
      if (D_L.entry_valid_q) assert (D_L.entry_kind_q == 1 && D_L.entry_dw_q != 0); \
      assert (D_L.select_valid_q == 9'(due[K_IDX][2:1])); \
      if (D_L.u_misc.s0_valid) \
        assert (D_L.select_q[1][6:4] == 1 && D_L.select_q[1][1:0] == D_L.u_misc.fmt); \
      if (D_L.misc_v) \
        assert (D_L.select_q[0][6:4] == 1 && D_L.select_q[0][1:0] == D_L.misc_fmt); \
    end

// Per-slot candidate lane control lockstep for both lanes (MetaDepth = 9).
`define LANE_SLOTS_LOCKSTEP(G_L, D_L) \
  for (genvar j = 0; j < 9; j++) begin : g_slot \
    wire [6:0] tag = G_L.select_q[j]; \
    wire [2:0] kind = tag[6:4]; \
    wire [1:0] aw = tag[3:2]; \
    wire [1:0] dw = tag[1:0]; \
    wire live = G_L.select_valid_q[j]; \
    wire misc = live && kind == 1; \
    wire to_int = live && kind == 3; \
    wire to_fp = live && kind == 4; \
    wire cv = live && kind == 5; \
    wire half = live && kind == 0 && dw == 1; \
    wire fd = live && kind == 0 && dw >= 2; \
    always_comb \
      if (lock_en && live) begin \
        assert (misc || to_int || to_fp || cv || half || fd); \
        if (misc) assert (j < 2 && dw > 0); \
        if (to_int) assert (j < 6 && aw > 0 && aw + 1 >= dw && dw + 1 >= aw); \
        if (to_fp) assert (j < 8 && dw > 0 && aw + 1 >= dw && dw + 1 >= aw); \
        if (cv) assert (aw > 0 && dw > 0 && ((aw + 1 == dw && j < 2) || (aw == dw + 1 && j < 9))); \
        if (half) assert (j < 7); \
        if (fd) assert (j < 9); \
      end \
    if (j < 2) begin : g_misc \
      wire g_mv = j == 0 ? G_L.misc_v : G_L.u_misc.s0_valid; \
      wire d_mv = j == 0 ? D_L.misc_v : D_L.u_misc.s0_valid; \
      wire [1:0] g_mf = j == 0 ? G_L.misc_fmt : G_L.u_misc.fmt; \
      wire [1:0] d_mf = j == 0 ? D_L.misc_fmt : D_L.u_misc.fmt; \
      always_comb \
        if (lock_en) begin \
          assert (g_mv == misc && d_mv == misc); \
          if (misc) assert (g_mf == dw && d_mf == dw); \
        end \
    end \
    if (j < 7) begin : g_fd \
      localparam int A = 6 - j; \
      always_comb \
        if (lock_en) begin \
          assert (G_L.u_fd_fma.u_pipe.valid_q[A] == (fd || half)); \
          assert (D_L.u_fd_fma.u_pipe.valid_q[A] == (fd || half)); \
          if (fd || half) begin \
            assert (G_L.u_fd_fma.half_q[A] == half && D_L.u_fd_fma.half_q[A] == half); \
            assert (G_L.u_fd_fma.double_q[A] == (fd && dw == 3)); \
            assert (D_L.u_fd_fma.double_q[A] == (fd && dw == 3)); \
          end \
        end \
    end else begin : g_wide \
      localparam int WIdx = 8 - j; \
      always_comb \
        if (lock_en) begin \
          assert (G_L.wide_valid_q[WIdx] == fd && D_L.wide_valid_q[WIdx] == fd); \
          if (fd) assert (G_L.wide_dw_q[WIdx] == dw && D_L.wide_dw_q[WIdx] == dw); \
        end \
    end \
    if (j < 6) begin : g_f2i \
      if (j == 0) begin : g_out \
        always_comb \
          if (lock_en) begin \
            assert (G_L.f2i_v == to_int && D_L.f2i_v == to_int); \
            if (to_int) \
              assert (G_L.f2i_fmt == aw && G_L.f2i_iw == dw && \
                      D_L.f2i_fmt == aw && D_L.f2i_iw == dw); \
          end \
      end else begin : g_mid \
        localparam int A = 5 - j; \
        always_comb \
          if (lock_en) begin \
            assert (G_L.u_f2i.valid_q[A] == to_int && D_L.u_f2i.valid_q[A] == to_int); \
            if (to_int) \
              assert (G_L.u_f2i.fmt_q[A] == aw && G_L.u_f2i.iw_q[A] == dw && \
                      D_L.u_f2i.fmt_q[A] == aw && D_L.u_f2i.iw_q[A] == dw); \
          end \
      end \
    end \
    if (j < 8) begin : g_i2f \
      if (j == 0) begin : g_out \
        always_comb \
          if (lock_en) begin \
            assert (G_L.i2f_v == to_fp && D_L.i2f_v == to_fp); \
            if (to_fp) \
              assert (G_L.i2f_fmt == dw && G_L.i2f_iw == aw && \
                      D_L.i2f_fmt == dw && D_L.i2f_iw == aw); \
          end \
      end else begin : g_mid \
        localparam int A = 7 - j; \
        always_comb \
          if (lock_en) begin \
            assert (G_L.u_i2f.valid_q[A] == to_fp && D_L.u_i2f.valid_q[A] == to_fp); \
            if (to_fp) \
              assert (G_L.u_i2f.fmt_q[A] == dw && G_L.u_i2f.iw_q[A] == aw && \
                      D_L.u_i2f.fmt_q[A] == dw && D_L.u_i2f.iw_q[A] == aw); \
          end \
      end \
    end \
    for (genvar s = 2; s <= 3; s++) begin : g_narrow \
      always_comb \
        if (lock_en && cv && aw == s && dw == s - 1) begin \
          assert (G_L.g_source[s].g_dest[s-1].g_f2f.u_convert.v[8-j]); \
          assert (D_L.g_source[s].g_dest[s-1].g_f2f.u_convert.v[8-j]); \
        end \
    end \
  end

for (genvar kl = 0; kl < 2; kl++) begin : g_lane_ctl
  if (kl == 0) begin : g_l0
    `LANE_CTRL_LOCKSTEP(gold.u_lane, dut.u_lane, 0)
    `LANE_SLOTS_LOCKSTEP(gold.u_lane, dut.u_lane)
  end else begin : g_l1
    `LANE_CTRL_LOCKSTEP(gold.g_lane[1].u_lane, dut.g_lane[1].u_lane, 1)
    `LANE_SLOTS_LOCKSTEP(gold.g_lane[1].u_lane, dut.g_lane[1].u_lane)
  end
end
`undef LANE_CTRL_LOCKSTEP
`undef LANE_SLOTS_LOCKSTEP

// Executor-level lockstep, ordered-sum pin/valid lockstep, and tag-to-lane alignment.
wire [4:0] gst = gold.state;
wire gold_sched_changed = (gold.insn_q[31:26] >= 6'h18 && gold.insn_q[31:26] <= 6'h1f) ||
    (gold.insn_q[14:12] == 3'd1 && (gold.insn_q[31:26] == 6'h05 || gold.insn_q[31:26] == 6'h07));
wire [4:0] dst = dut.state;
wire d_ctx = dut.context_q;
wire [5:0] d_f6 = dut.insn_q[31:26];
wire d_fp_ok = dut.insn_q[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(dut.insn_q);
wire d_is_cmp = d_fp_ok && d_f6 >= 6'h18 && d_f6 <= 6'h1f;
wire d_is_mm = d_fp_ok && dut.insn_q[14:12] == 3'd1 && (d_f6 == 6'h05 || d_f6 == 6'h07);
// The saved interval is live only at SNAP. Its upper bound includes
// the bit for a full eight groups. Keep the mask check independent
// by using the entire element limit for the active pairs.
logic [4*Bytes-1:0] snap_interval, snap_live;
logic [2*Bytes-1:0] snap_pairs;
always_comb begin
  for (int unsigned e = 0; e < 4 * Bytes; e++) begin
    snap_interval[e] = e >= dut.idx_q && e < dut.limit_q[$clog2(4*Bytes):0];
    snap_live[e] = data[3][e] && e >= dut.idx_q && e < dut.limit_q;
  end
  for (int j = 0; j < 2 * Bytes; j++) snap_pairs[j] = snap_live[2*j] || snap_live[2*j+1];
end
always_comb begin
  if (lock_en && gst == 5'd3) begin
    p_snap_same : assert (gold.snap_range_q == dut.snap_range_q);
    p_snap_interval : assert (dut.snap_range_q == snap_interval);
  end
  // PRE captures the larger of the two element widths. It bounds
  // the number of pairs included in the group scan during SNAP.
  if (seen && !changed_mode && dst inside {5'd2, 5'd3} && dut.mask_skip_q)
    p_snap_width : assert (dut.group_width == dut.widest_d);
  if (seen && !changed_mode && dst == 5'd3 && dut.mask_skip_q) begin
    p_snap_pairs : assert (dut.snap_beats == snap_pairs);
    p_snap_any : assert (dut.snap_any_active == (|snap_live));
  end
end

// Check the first capture directly against the valid port data. The
// other executor is held in reset in this mode. Min/max starts at zero.
wire mm_sample = seen && changed_cmp_mm && dst == 5'd3 && d_is_mm && dut.vl_q != 0;
wire [63:0] seed = dut.sew_q == 1 ? 64'(data[1][15:0]) :
    dut.sew_q == 2 ? 64'(data[1][31:0]) : data[1][63:0];
wire [1:0] first_active = {dut.vl_q > 1, 1'b1} & ({2{dut.insn_q[25]}} | data[3][1:0]);
// Record the values on the valid read edge and compare the resulting
// state directly, including at the first frame of an induction step.
logic sample_q;
logic [63:0] seed_q;
logic [VLEN-1:0] v0_q;
logic [1:0] first_q;
always @(posedge i_clk) begin
  if (i_rst) sample_q <= 0;
  else sample_q <= mm_sample;
  seed_q <= seed;
  v0_q <= data[3];
  first_q <= first_active;
end
always_comb begin
  if (seen && changed_cmp_mm && d_is_mm && dst inside {5'd1, 5'd2, 5'd3}) begin
    p_mm_rows :
    assert (dut.o_raddr[0] == dut.insn_q[24:20] &&
        dut.o_raddr[1] == dut.insn_q[19:15] && dut.o_raddr[3] == 5'd0);
  end
  if (seen && sample_q) begin
    p_mm_seed : assert (dut.mm_active_q && dut.mm_cnt_q == 1 && dut.mm_acc_q[0] == seed_q);
    p_mm_mask : assert (dut.mask_q == v0_q);
    p_mm_first : assert (dut.stream_active_q == first_q);
    if (dut.u_lane.i_valid && $onehot(first_q)) p_mm_operand : assert (dut.u_lane.i_b == seed_q);
  end
end
wire [3:0] mm_due_pop = 4'(due[0][0]) + 4'(due[0][1]) + 4'(due[0][2]) + 4'(due[0][3]) +
    4'(due[1][0]) + 4'(due[1][1]) + 4'(due[1][2]) + 4'(due[1][3]);
wire [65:0] beat_union = due[0] | due[1];
wire [1:0] iter_busy = exclusive | iter_out | iter_ret;
wire serial_wait = gst == 11 && !gold.ordered_sum_q && !gold.stream_q;
wire [6:0] r0_plus = due[0] != 0 ? remaining[0] + 7'd1 : 7'd0;
wire [6:0] r1_plus = due[1] != 0 ? remaining[1] + 7'd1 : 7'd0;
wire [6:0] max_plus = r0_plus >= r1_plus ? r0_plus : r1_plus;
localparam int LockMaskBits = $clog2(VLEN);
localparam int LockByteBits = $clog2(Bytes);
localparam int LockHeadByteBits = LockByteBits > 7 ? LockByteBits : 7;
wire [3:0] mm_due_count = 4'(due[0][0]) + 4'(due[0][1]) + 4'(due[0][2]) + 4'(due[0][3]) +
    4'(due[1][0]) + 4'(due[1][1]) + 4'(due[1][2]) + 4'(due[1][3]);

// Decode legality helper on the captured instruction so induction keeps
// the in-flight instruction inside the legal FP domain.
wire active_fp_divsqrt = gold.insn_q[6:0] == 7'h57 &&
    ((gold.insn_q[31:26] inside {6'h20, 6'h21}) ||
     (gold.insn_q[31:26] == 6'h13 && gold.insn_q[19:15] == 5'd0));
wire active_fp_ok = gold.insn_q[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(
    gold.insn_q
) && !active_fp_divsqrt;

always_comb begin
  logic act_cvt, act_wide, act_narrow, act_int_src, act_fp_dst;
  logic [2:0] act_ae, act_de;
  logic [5:0] wb0, wb1, old_tags, wb_h, wb_n, rank;
  logic has0, has1, h;
  act_cvt = 1'b0;
  act_wide = 1'b0;
  act_narrow = 1'b0;
  act_int_src = 1'b0;
  act_fp_dst = 1'b0;
  act_ae = 3'd0;
  act_de = 3'd0;
  wb0 = 6'd0;
  wb1 = 6'd0;
  old_tags = 6'd0;
  wb_h = 6'd0;
  wb_n = 6'd0;
  rank = 6'd0;
  has0 = 1'b0;
  has1 = 1'b0;
  h = 1'b0;
  // Divide and square root are excluded in every caller mode. Neither
  // executor can start an iterative beat or retain a partial return.
  if (seen) begin
    assert (!gold.iter_flight_q && gold.iter_done_q == '0);
    assert (!dut.iter_flight_q && dut.iter_done_q == '0);
  end
  if (lock_en) begin
    // State bounds and always-live control registers.
    assert (gst <= 17 && gst != 16);
    if (!REG_DATA) assert (gst != 2 && gst != 6);
    assert ({gold.state, gold.tag_count_q, gold.tag_head_q, gold.tag_tail_q,
             gold.return_remaining_q, gold.u_contexts.valid_q,
             gold.cmp_q, gold.cmp_reserved_q, gold.cmp_prod_done_q,
             gold.redminmax_q, gold.mm_active_q, gold.mm_prod_done_q,
             gold.mm_cnt_q, gold.mm_flt_q, gold.mm_pmu_q, gold.mask_skip_q} ==
            {dut.state, dut.tag_count_q, dut.tag_head_q, dut.tag_tail_q,
             dut.return_remaining_q, dut.u_contexts.valid_q,
             dut.cmp_q, dut.cmp_reserved_q, dut.cmp_prod_done_q,
             dut.redminmax_q, dut.mm_active_q, dut.mm_prod_done_q,
             dut.mm_cnt_q, dut.mm_flt_q, dut.mm_pmu_q, dut.mask_skip_q});
    // These callers leave read-ahead disabled. Its controls stay clear from
    // reset, so every register boundary takes the original address stages.
    assert (!gold.roll_q && !gold.roll_more_next_q && !gold.force_addr_q && !gold.swapped_q &&
            !dut.roll_q && !dut.roll_more_next_q && !dut.force_addr_q && !dut.swapped_q);
    assert (gold.stream_src_rdata_q == {2{gst == 3 || gst == 7}} &&
            dut.stream_src_rdata_q == {2{gst == 3 || gst == 7}});
    assert (gold.stream_nonstream_en_q ==
            {2{gold.stream_q && ((gst == 3 && gold.first_snapshot_q) || gst == 7 || gst == 8)}} &&
            dut.stream_nonstream_en_q ==
            {2{dut.stream_q && ((gst == 3 && dut.first_snapshot_q) || gst == 7 || gst == 8)}});
    assert (gold.stream_in_stream_q == {2{gold.stream_q && gst == 15}} &&
            dut.stream_in_stream_q == {2{dut.stream_q && gst == 15}});
    assert (!dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
            !dut.redminmax_q && !dut.mm_active_q && !dut.mm_prod_done_q &&
            dut.mm_flt_q == 4'd0);
    if (!gold.o_idle) assert (gold.o_raddr == dut.o_raddr);
    if (gold.o_idle)
      assert (gold.o_ready && !gold.o_we && !gold.o_flags_valid &&
              gold.o_wr_mask == 32'd0 && gold.o_rw_mask == 32'd0);
    assert (gold.tag_count_q <= 32 && gold.tag_tail_q == 5'(gold.tag_head_q + gold.tag_count_q));
    assert (gold.tag_present_q == (gold.tag_count_q != 0) &&
            dut.tag_present_q == (dut.tag_count_q != 0));
    assert (gold.tag_room_q == (gold.tag_count_q < 6'd32) &&
            dut.tag_room_q == (dut.tag_count_q < 6'd32));
    assert (gold.tag_forward_q == ({2{gold.tag_present_q}} & gold.forwardable_q) &&
            dut.tag_forward_q == ({2{dut.tag_present_q}} & dut.forwardable_q));
    assert ({gold.stream_we_q, gold.broadcast_pending_q, gold.ordered_more_q,
             gold.feedback_q, gold.feedback_active_q, gold.prefetch_age_q,
             gold.prepare_forward_q, gold.query_valid_q, gold.prefetch_insn_q,
             gold.prefetch_rw_q, gold.prepare_wr_q, gold.prepare_sew_q,
             gold.prepare_vl_q, gold.query_vstart_q, gold.query_overlap_q} ==
            {dut.stream_we_q, dut.broadcast_pending_q, dut.ordered_more_q,
             dut.feedback_q, dut.feedback_active_q, dut.prefetch_age_q,
             dut.prepare_forward_q, dut.query_valid_q, dut.prefetch_insn_q,
             dut.prefetch_rw_q, dut.prepare_wr_q, dut.prepare_sew_q,
             dut.prepare_vl_q, dut.query_vstart_q, dut.query_overlap_q});
    assert (gold.serial_we_q == (gst == 13 && gold.write_q) &&
            dut.serial_we_q == (gst == 13 && gold.write_q));
    assert (gold.feedback_q == gold.ordered_feedback);
    assert (gold.feedback_active_q == (gold.ordered_feedback && gold.active_q));
    if (gst inside {0, 1, 2, 3, 4, 5, 6, 7, 12, 13, 14, 15, 17})
      assert (!gold.ordered_more_q);
      else assert (!gold.ordered_more_q || (gold.ordered_sum_q && gold.aw == gold.dw));
    if (gst >= 4 && gst <= 15) assert (!gold.broadcast_q);
    if (gst inside {9, 10, 11, 12, 13, 14}) assert (!gold.stream_q);
    if (gst == 14) assert (!gold.reduce_op);
    if (gold.query_valid_q)
      assert (gold.query_overlap_q == vec_pkg::vector_fp_overlap(gold.prefetch_insn_q));
    if (gold.prepare_forward_q) begin
      assert (gold.query_valid_q);
      assert (gold.prepare_sew_q >= 2 && gold.query_vstart_q == 0 &&
              gold.prepare_vl_q != 0 &&
              gold.prepare_vl_q <= (16'(Bytes) >> gold.prepare_sew_q) &&
              gold.prefetch_insn_q[25] &&
              gold.prepare_wr_q == (32'h1 << gold.prefetch_insn_q[11:7]));
      assert (gold.prefetch_insn_q[31:26] == 0 || gold.prefetch_insn_q[31:26] == 2 ||
              gold.prefetch_insn_q[31:26] == 6'h24 || gold.prefetch_insn_q[31:26] == 6'h27 ||
              (gold.prefetch_insn_q[31:26] >= 6'h28 && gold.prefetch_insn_q[31:26] <= 6'h2f));
    end
    if (REG_DATA && !i_rst && (gold.prepare_forward_q || gold.prefetch_age_q != 0)) begin
      assert (gold.query_valid_q);
      if (i_prepare || i_valid) assert (gold.query_same);
    end
    if (gst == 15 || gold.mm_active_q) begin
      assert (gold.lane_ready_q == dut.lane_ready_q);
    end
    if (gst == 15) begin
      assert (gold.order_ok_q == dut.order_ok_q);
    end

    // Contexts and forwarding valid bits.
    assert ({gold.u_contexts.head_q, gold.u_contexts.tail_q,
             gold.u_contexts.o_done, gold.u_contexts.o_flags_valid} ==
            {dut.u_contexts.head_q, dut.u_contexts.tail_q,
             dut.u_contexts.o_done, dut.u_contexts.o_flags_valid});
    if (gold.u_contexts.o_done) assert (gold.u_contexts.o_done_id == dut.u_contexts.o_done_id);
    if (gold.u_contexts.o_flags_valid) assert (gold.u_contexts.o_flags == dut.u_contexts.o_flags);
    if (gold.u_contexts.valid_q == 2'b00) assert (gold.u_contexts.head_q == gold.u_contexts.tail_q);
    if (gold.u_contexts.valid_q == 2'b01)
      assert (!gold.u_contexts.head_q && gold.u_contexts.tail_q);
    if (gold.u_contexts.valid_q == 2'b10)
      assert (gold.u_contexts.head_q && !gold.u_contexts.tail_q);
    if (gold.u_contexts.valid_q == 2'b11) assert (gold.u_contexts.head_q == gold.u_contexts.tail_q);
    if (gst == 0) assert ((gold.u_contexts.valid_q & ~gold.u_contexts.finished_q) == 2'b00);
    if (|gold.u_contexts.valid_q) begin
      assert (gold.context_q == dut.context_q && gold.context_q == !gold.u_contexts.tail_q &&
              gold.u_contexts.valid_q[gold.context_q]);
      if (gold.forwardable_q[gold.context_q]) assert (gold.vd == dut.vd);
    end
    for (int k = 0; k < 2; k++) begin
      assert (gold.u_forward.valid_q[k] == dut.u_forward.valid_q[k]);
      if (|gold.u_forward.valid_q[k]) begin
        assert (gold.forwardable_q[k] == dut.forwardable_q[k] && gold.forwardable_q[k]);
        assert (gold.forward_vl_q[k] == dut.forward_vl_q[k] &&
                gold.forward_sew_q[k] == dut.forward_sew_q[k]);
      end
      for (int b = 0; b < (VLEN / 64); b++)
      if (gold.u_forward.valid_q[k][b] && gold.forwardable_q[k])
        for (int l = 0; l < 2; l++)
        if ((16'(2 * b + l)) < gold.forward_vl_q[k])
          assert (gold.u_forward.data_q[k][b][l] == dut.u_forward.data_q[k][b][l]);
      if (gold.u_contexts.valid_q[k]) begin
        assert ({gold.u_contexts.finished_q[k], gold.u_contexts.overlap_q[k],
                 gold.u_contexts.pending_q[k], gold.u_contexts.flags_q[k],
                 gold.u_contexts.rw_q[k], gold.u_contexts.wr_q[k],
                 gold.forwardable_q[k], gold.forward_sew_q[k], gold.forward_vl_q[k],
                 gold.prepare_match_q[k]} ==
                {dut.u_contexts.finished_q[k], dut.u_contexts.overlap_q[k],
                 dut.u_contexts.pending_q[k], dut.u_contexts.flags_q[k],
                 dut.u_contexts.rw_q[k], dut.u_contexts.wr_q[k],
                 dut.forwardable_q[k], dut.forward_sew_q[k], dut.forward_vl_q[k],
                 dut.prepare_match_q[k]});
        if (gold.forwardable_q[k]) begin
          assert (gold.forward_sew_q[k] >= 2 && gold.forward_vl_q[k] != 0 &&
                  gold.forward_vl_q[k] <= (16'(Bytes) >> gold.forward_sew_q[k]));
        end
        if (gold.prepare_match_q[k]) begin
          assert (gold.query_valid_q && gold.prepare_forward_q && gold.forwardable_q[k] &&
                  gold.prepare_sew_q == gold.forward_sew_q[k] &&
                  gold.prepare_vl_q <= gold.forward_vl_q[k]);
        end
        if (REG_DATA) begin
          assert (gold.u_contexts.conflict_q[k] == dut.u_contexts.conflict_q[k]);
          if (!i_rst)
            assert (gold.u_contexts.conflict_q[k] == ctx_conflicts(
                rw, wr, gold.u_contexts.rw_q[k], gold.u_contexts.wr_q[k]
            ));
        end
      end
    end

    // Ordered-sum valid pipelines, launch pin equality, and widening held-input
    // contract (discharging vec_ordered_sum_equiv for 2-cycle widening).
    assert (gold.u_ordered_sum.g_format[1].u_add.valid_q == 3'd0 &&
            dut.u_ordered_sum.g_format[1].u_add.valid_q == 3'd0);
    assert (gold.u_ordered_sum.widen_valid_q == dut.u_ordered_sum.widen_valid_q);
    assert (gold.u_ordered_sum.g_format[2].u_add.valid_q ==
            dut.u_ordered_sum.g_format[2].u_add.valid_q);
    assert (gold.u_ordered_sum.g_format[3].u_add.valid_q ==
            dut.u_ordered_sum.g_format[3].u_add.valid_q);
    // One request at a time: nothing is in flight at a launch, except a result
    // returned in the same cycle. The rest of the state does not repeat.
    assert ($onehot0(
        {
          gold.u_ordered_sum.widen_valid_q,
          gold.u_ordered_sum.g_format[2].u_add.valid_q,
          gold.u_ordered_sum.g_format[3].u_add.valid_q
        }
    ));
    if (gold.u_ordered_sum.widen_valid_q != 0 ||
        gold.u_ordered_sum.g_format[2].u_add.valid_q != 0 ||
        gold.u_ordered_sum.g_format[3].u_add.valid_q != 0)
      assert (gst == 11 && gold.ordered_sum_q);
    if (gold.ordered_launch)
      assert (gold.u_ordered_sum.widen_valid_q == 0 &&
              gold.u_ordered_sum.g_format[2].u_add.valid_q[2:0] == 0 &&
              gold.u_ordered_sum.g_format[3].u_add.valid_q[2:0] == 0);
    // A widening request holds its operands and rounding mode from the request
    // through the cycle that returns its result, and no request starts in that
    // time. It is in the two-cycle conversion until its addition starts and in
    // an adder from then on; the adder's valid bits include the returning one.
    if (dut.u_ordered_sum.widen_valid_q != 0 || (gold.aw != gold.dw &&
        (dut.u_ordered_sum.g_format[2].u_add.valid_q != 0 ||
         dut.u_ordered_sum.g_format[3].u_add.valid_q != 0))) begin
      assert (gold.aw != gold.dw && !dut.feedback_q && !dut.feedback_active_q);
      assert (!gold.ordered_launch);
      assert (ordered_pins == ordered_pins_q);
    end
    assert (gold.ordered_launch == dut.ordered_launch);
    if (gold.ordered_launch) begin
      assert ({gold.u_ordered_sum.i_aw, gold.u_ordered_sum.i_dw, gold.u_ordered_sum.i_rm,
               gold.u_ordered_sum.i_a, gold.u_ordered_sum.i_acc} ==
              {dut.u_ordered_sum.i_aw, dut.u_ordered_sum.i_dw, dut.u_ordered_sum.i_rm,
               dut.u_ordered_sum.i_a, dut.u_ordered_sum.i_acc});
    end

    // Launch pin equality for both lanes (discharging specialized_prove inputs).
    if (gold.lane_launch[0]) begin
      assert ({gold.u_lane.i_kind, gold.u_lane.i_op, gold.u_lane.i_aw, gold.u_lane.i_bw,
               gold.u_lane.i_dw, gold.u_lane.i_rm, gold.u_lane.i_signed,
               gold.u_lane.i_neg_prod, gold.u_lane.i_neg_add,
               gold.u_lane.i_a, gold.u_lane.i_b} ==
              {dut.u_lane.i_kind, dut.u_lane.i_op, dut.u_lane.i_aw, dut.u_lane.i_bw,
               dut.u_lane.i_dw, dut.u_lane.i_rm, dut.u_lane.i_signed,
               dut.u_lane.i_neg_prod, dut.u_lane.i_neg_add,
               dut.u_lane.i_a, dut.u_lane.i_b});
      if (!gold.redminmax_q) assert (gold.u_lane.i_c == dut.u_lane.i_c);
    end
    if (gold.lane_launch[1]) begin
      assert ({gold.g_lane[1].u_lane.i_kind, gold.g_lane[1].u_lane.i_op,
               gold.g_lane[1].u_lane.i_aw, gold.g_lane[1].u_lane.i_bw,
               gold.g_lane[1].u_lane.i_dw, gold.g_lane[1].u_lane.i_rm,
               gold.g_lane[1].u_lane.i_signed, gold.g_lane[1].u_lane.i_neg_prod,
               gold.g_lane[1].u_lane.i_neg_add, gold.g_lane[1].u_lane.i_a,
               gold.g_lane[1].u_lane.i_b} ==
              {dut.g_lane[1].u_lane.i_kind, dut.g_lane[1].u_lane.i_op,
               dut.g_lane[1].u_lane.i_aw, dut.g_lane[1].u_lane.i_bw,
               dut.g_lane[1].u_lane.i_dw, dut.g_lane[1].u_lane.i_rm,
               dut.g_lane[1].u_lane.i_signed, dut.g_lane[1].u_lane.i_neg_prod,
               dut.g_lane[1].u_lane.i_neg_add, dut.g_lane[1].u_lane.i_a,
               dut.g_lane[1].u_lane.i_b});
      if (!gold.redminmax_q) assert (gold.g_lane[1].u_lane.i_c == dut.g_lane[1].u_lane.i_c);
    end

    // Active instruction registers and decode legality.
    if (gst != 0) begin
      act_cvt = gold.insn_q[31:26] == 6'h12;
      act_wide = gold.insn_q[31:26] >= 6'h30 ||
          (act_cvt && gold.insn_q[19:15] >= 5'd8 && gold.insn_q[19:15] < 5'd16);
      act_narrow = act_cvt && gold.insn_q[19:15] >= 5'd16;
      act_int_src = act_cvt && ((gold.insn_q[17:15] == 3'd2) || (gold.insn_q[17:15] == 3'd3));
      act_fp_dst = act_cvt && (gold.insn_q[17:15] >= 3'd2 && gold.insn_q[17:15] <= 3'd5);
      act_de = {1'b0, gold.sew_q} + {2'b0, act_wide};
      act_ae = {1'b0, gold.sew_q} +
          {2'b0, act_narrow || gold.insn_q[31:26] == 6'h34 || gold.insn_q[31:26] == 6'h36};
      assert (gold.u_contexts.valid_q[gold.context_q]);
      assert (!gold.u_contexts.finished_q[gold.context_q]);
      assert (active_fp_ok && !gold_sched_changed);
      assert (!(gold.insn_q[14:12] == 3'd1 && gold.insn_q[31:26] == 6'h13 &&
                (gold.insn_q[19:15] == 5'd4 || gold.insn_q[19:15] == 5'd5)));
      assert (!(gold.insn_q[14:12] == 3'd1 && gold.sew_q == 2'd1 &&
                (gold.insn_q[31:26] == 6'h01 || gold.insn_q[31:26] == 6'h03)));
      assert (act_ae <= 3'd3 && act_de <= 3'd3);
      if (act_cvt) begin
        if (!act_int_src) assert (act_ae >= 3'd1);
        if (act_fp_dst) assert (act_de >= 3'd1);
      end else begin
        assert (gold.sew_q >= 2'd1);
      end
      assert (gold.stream_q == (vec_pkg::vector_fp_stream(
          gold.insn_q
      ) || (gold.f6 >= 6'h18 && gold.f6 <= 6'h1f) ||
          (gold.insn_q[14:12] != 5 && (gold.f6 == 6'h05 || gold.f6 == 6'h07))));
      assert (gold.cmp_q == (gold.f6 >= 6'h18 && gold.f6 <= 6'h1f));
      assert (gold.redminmax_q == (gold.insn_q[14:12] != 5 &&
              (gold.f6 == 6'h05 || gold.f6 == 6'h07)));
      assert (gold.broadcast_q == (gold.insn_q[31:26] == 6'h17 && gold.insn_q[25]));
      assert (gold.u_contexts.overlap_q[gold.context_q] == vec_pkg::vector_fp_overlap(gold.insn_q));
      assert ({gold.insn_q, gold.sew_q, gold.rm_q, gold.vl_q, gold.idx_q, gold.limit_q,
               gold.scalar_q, gold.stream_q, gold.broadcast_q, gold.first_snapshot_q,
               gold.forward_sources_q, gold.forward_owner_q, gold.acc_flags_q,
               gold.idx_done_q, gold.raddr_q} ==
              {dut.insn_q, dut.sew_q, dut.rm_q, dut.vl_q, dut.idx_q, dut.limit_q,
               dut.scalar_q, dut.stream_q, dut.broadcast_q, dut.first_snapshot_q,
               dut.forward_sources_q, dut.forward_owner_q, dut.acc_flags_q,
               dut.idx_done_q, dut.raddr_q});
      if (gold.reduce_op_d)
        assert (!gold.broadcast_q && (gold.stream_q == (gold.f6 == 6'h05 || gold.f6 == 6'h07)));
      if (gst == 1 && gold.reduce_op_d) assert (gold.idx_q == 0);
      if (gst inside {1, 2, 3}) begin
        assert (gold.idx_done_q == (gold.idx_q >= gold.limit_q));
        assert (gold.first_snapshot_q == (gold.stream_q && gold.idx_q == 0 && gold.limit_q != 0));
      end
      if (gst == 1)
        assert (!gold.mask_skip_q);
        else assert (gold.mask_skip_q == gold.mask_skip_d);
      if (gold.mask_skip_q) begin
        if (gst inside {4, 5, 6, 7, 8, 15}) begin
          assert (gold.group_active_q == dut.group_active_q);
          if (!(gst == 4 && gold.idx_done_q)) assert (gold.cur_grp_q == dut.cur_grp_q);
        end
        if (REG_DATA && gst == 6)
          assert (gold.read_grp_beats_q == dut.read_grp_beats_q &&
                  gold.read_grp_beats_q == gold.read_grp_beats);
        if (gst inside {7, 8, 15}) assert (gold.cur_grp_beats_q == dut.cur_grp_beats_q);
        if (gst == 15) begin
          assert ({gold.skip_next_group_end_q, gold.skip_next_final_q} ==
                  {dut.skip_next_group_end_q, dut.skip_next_final_q});
          if (!gold.skip_next_final_q) begin
            assert (gold.skip_next_idx_q == dut.skip_next_idx_q);
            if (gold.skip_next_group_end_q) assert (gold.skip_next_grp_q == dut.skip_next_grp_q);
          end
        end
      end
      if (gold.forwardable_q[gold.context_q]) begin
        assert (gold.vl_q == gold.forward_vl_q[gold.context_q] &&
                gold.sew_q == gold.forward_sew_q[gold.context_q] &&
                gold.limit_q == gold.vl_q && gold.insn_q[25] && !gold.idx_q[0]);
        assert (gold.insn_q[31:26] == 0 || gold.insn_q[31:26] == 2 ||
                gold.insn_q[31:26] == 6'h24 || gold.insn_q[31:26] == 6'h27 ||
                (gold.insn_q[31:26] >= 6'h28 && gold.insn_q[31:26] <= 6'h2f));
        if (gst == 15) begin
          assert (gold.stream_active_q[0] == (gold.idx_q < gold.limit_q));
          assert (gold.stream_active_q[1] == ((gold.idx_q + 16'd1) < gold.limit_q));
        end
      end
      if (|gold.forward_sources_q) begin
        assert (gold.forwardable_q[gold.context_q]);
        assert (gold.forwardable_q[gold.forward_owner_q]);
        assert (dut.forwardable_q[gold.forward_owner_q]);
        assert (gold.forward_vl_q[gold.forward_owner_q] == dut.forward_vl_q[gold.forward_owner_q] &&
                gold.vl_q <= gold.forward_vl_q[gold.forward_owner_q] &&
                gold.sew_q == gold.forward_sew_q[gold.forward_owner_q] &&
                gold.limit_q == gold.vl_q);
      end
      if (gst != 1) begin
        assert ({gold.scalar_form, gold.reduce_op, gold.ordered_sum_q, gold.conversion,
                 gold.mask_dest, gold.scalar_move, gold.merge_op, gold.slide_op,
                 gold.aw, gold.bw, gold.dw, gold.group_width, gold.scalar_element_q} ==
                {dut.scalar_form, dut.reduce_op, dut.ordered_sum_q, dut.conversion,
                 dut.mask_dest, dut.scalar_move, dut.merge_op, dut.slide_op,
                 dut.aw, dut.bw, dut.dw, dut.group_width, dut.scalar_element_q});
        assert (gold.scalar_form == gold.scalar_form_d && gold.reduce_op == gold.reduce_op_d &&
                gold.conversion == gold.conversion_d && gold.mask_dest == gold.mask_dest_d &&
                gold.scalar_move == gold.scalar_move_d && gold.merge_op == gold.merge_op_d &&
                gold.slide_op == gold.slide_op_d && gold.aw == gold.aw_d &&
                gold.bw == gold.bw_d && gold.dw == gold.dw_d);
        assert (gold.ordered_sum_q == (gold.reduce_op_d && gold.dw_d >= 2 &&
                (gold.f6 == 1 || gold.f6 == 3 || gold.f6 == 6'h31 || gold.f6 == 6'h33)));
        if (gold.reduce_op && gst inside {2, 3}) assert (gold.idx_q == 0);
        if (gst >= 4 && gold.ordered_sum_q) begin
          assert (gold.u_ordered_sum.widening == dut.u_ordered_sum.widening);
          assert (gold.u_ordered_sum.widening == (gold.aw != gold.dw));
        end
        assert ({gold.lane_kind_q, gold.lane_op_q, gold.lane_rm_q, gold.lane_signed_q,
                 gold.lane_neg_prod_q, gold.lane_neg_add_q, gold.swap_ab_q, gold.dest_a_q} ==
                {dut.lane_kind_q, dut.lane_op_q, dut.lane_rm_q, dut.lane_signed_q,
                 dut.lane_neg_prod_q, dut.lane_neg_add_q, dut.swap_ab_q, dut.dest_a_q});
        assert ({gold.lane_kind_q, gold.lane_op_q,
                 gold.lane_neg_prod_q, gold.lane_neg_add_q, gold.swap_ab_q, gold.dest_a_q} ==
                {gold.lane_kind, gold.lane_op,
                 gold.lane_neg_prod, gold.lane_neg_add, gold.swap_ab, gold.dest_a});
        if (gold.conversion) assert (gold.lane_signed_q == gold.lane_signed);
        assert (gold.lane_kind_q < 6);
        if (gold.lane_kind_q == 0 && !gold.ordered_sum_q) begin
          assert (gold.dw > 0);
          if (gold.aw != gold.dw || gold.bw != gold.dw) begin
            assert (gold.dw == gold.sew_q + 2'd1 && gold.dw >= 2 && gold.bw == gold.sew_q &&
                    (gold.aw == gold.bw || gold.aw == gold.dw));
          end
        end
        if (gold.lane_kind_q inside {3, 4, 5}) begin
          assert (gold.aw + 1 >= gold.dw && gold.dw + 1 >= gold.aw);
          if (gold.lane_kind_q != 4) assert (gold.aw != 0);
          if (gold.lane_kind_q != 3) assert (gold.dw != 0);
          if (gold.lane_kind_q == 5) assert (gold.aw != gold.dw);
        end
        if (gold.lane_kind_q inside {1, 2}) assert (gold.dw != 0);
        if (gold.lane_kind_q == 2) assert (!gold.u_contexts.overlap_q[gold.context_q]);
      end
      // Scalar inserts bypass the register snapshots and operand muxes.
      if (gst != 1 && gold.scalar_move) begin
        assert (gold.idx_q == 0 && gold.limit_q <= 1);
        assert (gold.idx_done_q == (gold.limit_q == 0));
        assert (gold.idx_done_q ? gst == 4 : (gst inside {12, 13}) && gold.write_q);
        assert (!gold.flags_q && !dut.flags_q);
        assert (gold.result_q == gold.scalar_element_q && dut.result_q == dut.scalar_element_q);
        assert (gold.result_q == dut.result_q);
      end
      if (gst >= 4 && !gold.scalar_move) begin
        assert (gold.mask_q == dut.mask_q);
      end
      if (gst == 17) begin
        assert (gold.broadcast_q);
        assert ({gold.broadcast_byte_q, gold.broadcast_limit_q, gold.broadcast_live_q,
                 gold.broadcast_last_q, gold.broadcast_pattern_q} ==
                {dut.broadcast_byte_q, dut.broadcast_limit_q, dut.broadcast_live_q,
                 dut.broadcast_last_q, dut.broadcast_pattern_q});
      end
      if (!gold.scalar_move && (gst inside {5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}))
        assert (gold.source_idx_q == dut.source_idx_q);
      if (!gold.scalar_move && (gst inside {8, 9, 10, 11, 12, 13, 15}))
        assert (gold.regs_q == dut.regs_q);
      if (!gold.scalar_move && (gst inside {9, 10, 11, 12})) begin
        assert ({gold.a_q, gold.b_q, gold.c_q, gold.active_q, gold.flags_q} ==
                {dut.a_q, dut.b_q, dut.c_q, dut.active_q, dut.flags_q});
      end
      if (gst != 1 && gold.reduce_op && !gold.redminmax_q &&
          (gold.idx_q != 0 || (gst inside {9, 10, 11, 12, 13})))
        assert (gold.acc_q == dut.acc_q);
      if (gst inside {10, 11, 12, 13}) assert (gold.write_q == dut.write_q);
      if (gst == 10) assert (gold.take_b_q == dut.take_b_q);
      if (gold.ordered_more_q)
        assert ({gold.ordered_next_a_q, gold.ordered_next_active_q} ==
                {dut.ordered_next_a_q, dut.ordered_next_active_q});
      if (gst inside {12, 13}) assert (gold.result_q == dut.result_q);
      if ((gst inside {2, 3, 7, 8, 15}) && gold.stream_q)
        assert (gold.stream_offsets_q == dut.stream_offsets_q);
      if (gst == 15) begin
        assert (gold.stream_q && gold.stream_active_q == dut.stream_active_q);
        for (int l = 0; l < 2; l++)
        if (gold.stream_active_q[l])
          assert ({gold.stream_a_q[l], gold.stream_b_q[l], gold.stream_c_q[l]} ==
                    {dut.stream_a_q[l], dut.stream_b_q[l], dut.stream_c_q[l]});
      end
    end

    // Streamed FP compare and pipelined min/max reduction invariants.
    assert (!(gold.cmp_q && gold.redminmax_q));
    if (!gold.cmp_q) assert (!gold.cmp_reserved_q && !gold.cmp_prod_done_q);
    if (!gold.redminmax_q) assert (!gold.mm_active_q && !gold.mm_prod_done_q && gold.mm_flt_q == 0);
    if (gold.cmp_q) begin
      assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q) &&
              !gold.u_contexts.overlap_q[gold.context_q]);
      assert (gold.u_contexts.finished_q[gold.context_q] == gold.cmp_prod_done_q);
      assert (gold.cmp_prod_done_q == (gst == 0));
      assert (gold.vd == dut.vd && gold.context_q == dut.context_q);
      assert (!gold.stream_we_q && !gold.broadcast_pending_q);
      if ((gst inside {1, 2, 3}) || (gst == 4 && gold.idx_done_q))
        assert (!gold.cmp_reserved_q && !gold.cmp_prod_done_q && gold.tag_count_q == 0);
      if (gold.cmp_prod_done_q || gold.tag_count_q != 0) assert (gold.cmp_reserved_q);
      if (gst == 0 || gst >= 4) begin
        assert ({gold.mask_accum_q, gold.mask_wbe_q, gold.cmp_ne_q} ==
                {dut.mask_accum_q, dut.mask_wbe_q, dut.cmp_ne_q});
      end
    end
    if (gold.redminmax_q) begin
      assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q) &&
              !gold.u_contexts.overlap_q[gold.context_q]);
      assert (gold.tag_count_q == 0 && !gold.stream_we_q && !gold.broadcast_pending_q);
      assert (gold.u_contexts.finished_q[gold.context_q] ==
              (gold.mm_active_q && gold.mm_prod_done_q));
      assert (gold.vd == dut.vd && gold.context_q == dut.context_q);
      if (gst == 0) assert (gold.mm_active_q && gold.mm_prod_done_q);
      assert (gold.mm_active_q ==
              (gst == 0 || (gst inside {5, 6, 7, 8, 15}) || (gst == 4 && !gold.idx_done_q)));
      if (!gold.mm_active_q) assert (!gold.mm_prod_done_q && gold.mm_flt_q == 0);
      if (gold.mm_active_q) begin
        assert (gold.mm_prod_done_q == (gst == 0));
        assert (gold.mm_cnt_q <= 2'd3);
        assert ({gold.dw, gold.aw, gold.bw, gold.lane_kind_q, gold.lane_op_q, gold.lane_rm_q,
                 gold.lane_signed_q, gold.lane_neg_prod_q, gold.lane_neg_add_q, gold.mm_flags_q} ==
                {dut.dw, dut.aw, dut.bw, dut.lane_kind_q, dut.lane_op_q, dut.lane_rm_q,
                 dut.lane_signed_q, dut.lane_neg_prod_q, dut.lane_neg_add_q, dut.mm_flags_q});
        assert (gold.lane_kind_q == 1 && (gold.lane_op_q == 4'd3 || gold.lane_op_q == 4'd4) &&
                gold.dw >= 1);
        for (int i = 0; i < 3; i++)
        if (2'(i) < gold.mm_cnt_q) assert (gold.mm_acc_q[i] == dut.mm_acc_q[i]);
      end
    end

    // Writeback and tag FIFO payload lockstep + exact pending_q conservation.
    // Older context tags always occupy a contiguous prefix of the tag FIFO.
    assert (!(gst == 13 && (gold.stream_we_q || gold.broadcast_pending_q)));
    wb0 = 6'(gold.stream_we_q && !gold.stream_context_q) +
          6'(gold.broadcast_pending_q && !gold.broadcast_context_q) +
          6'(gst == 13 && gold.write_q && !gold.context_q) +
          6'(gold.cmp_reserved_q && !gold.context_q) +
          6'(gold.mm_active_q && !gold.context_q);
    wb1 = 6'(gold.stream_we_q && gold.stream_context_q) +
          6'(gold.broadcast_pending_q && gold.broadcast_context_q) +
          6'(gst == 13 && gold.write_q && gold.context_q) +
          6'(gold.cmp_reserved_q && gold.context_q) +
          6'(gold.mm_active_q && gold.context_q);
    if (gold.u_contexts.valid_q == 2'b00) begin
      assert (wb0 == 6'd0 && wb1 == 6'd0 && gold.tag_count_q == 6'd0);
    end else if (gold.u_contexts.valid_q == 2'b01) begin
      assert (wb1 == 6'd0 &&
              gold.u_contexts.pending_q[0] == (gold.cmp_q ? 6'd0 : gold.tag_count_q) + wb0);
      for (int k = 0; k < 32; k++)
      if (5'(k - gold.tag_head_q) < gold.tag_count_q) assert (!gold.tag_context_q[k]);
    end else if (gold.u_contexts.valid_q == 2'b10) begin
      assert (wb0 == 6'd0 &&
              gold.u_contexts.pending_q[1] == (gold.cmp_q ? 6'd0 : gold.tag_count_q) + wb1);
      for (int k = 0; k < 32; k++)
      if (5'(k - gold.tag_head_q) < gold.tag_count_q) assert (gold.tag_context_q[k]);
    end else begin
      h = gold.u_contexts.head_q;
      wb_h = h ? wb1 : wb0;
      wb_n = h ? wb0 : wb1;
      assert (gold.u_contexts.finished_q[h]);
      assert (gold.u_contexts.pending_q[h] >= wb_h);
      old_tags = gold.u_contexts.pending_q[h] - wb_h;
      assert (old_tags <= gold.tag_count_q);
      assert (gold.u_contexts.pending_q[!h] == (gold.tag_count_q - old_tags) + wb_n);
      for (int k = 0; k < 32; k++)
      if (5'(k - gold.tag_head_q) < gold.tag_count_q)
        assert (gold.tag_context_q[k] == ({1'b0, 5'(k - gold.tag_head_q)} < old_tags ? h : !h));
    end
    if (gst == 13 || gold.broadcast_pending_q) begin
      assert ({gold.serial_waddr_q, gold.serial_wdata_q, gold.serial_wbe_q} ==
              {dut.serial_waddr_q, dut.serial_wdata_q, dut.serial_wbe_q});
      if (gold.broadcast_pending_q) assert (gold.broadcast_context_q == dut.broadcast_context_q);
    end
    if (gold.tag_count_q != 0) begin
      assert ({gold.head_idx_q, gold.head_byte_q, gold.head_waddr_q,
               gold.head_active_q, gold.head_context_q, gold.head_dw_q} ==
              {dut.head_idx_q, dut.head_byte_q, dut.head_waddr_q,
               dut.head_active_q, dut.head_context_q, dut.head_dw_q});
      assert (gold.head_idx_q == gold.tags_q[gold.tag_head_q][LockMaskBits-1:0]);
      assert (gold.head_byte_q ==
              LockHeadByteBits'(gold.tags_q[gold.tag_head_q] << gold.tag_dw_q[gold.tag_head_q]));
      assert (gold.head_waddr_q == gold.tag_vd_q[gold.tag_head_q] +
              5'((gold.tags_q[gold.tag_head_q] << gold.tag_dw_q[gold.tag_head_q]) >> LockByteBits));
      assert (gold.head_active_q == gold.tag_active_q[gold.tag_head_q]);
      assert (gold.head_context_q == gold.tag_context_q[gold.tag_head_q]);
      assert (gold.head_dw_q == gold.tag_dw_q[gold.tag_head_q]);
    end
    if (gold.stream_we_q) begin
      assert ({gold.stream_context_q, gold.stream_waddr_q, gold.stream_wbe_q} ==
              {dut.stream_context_q, dut.stream_waddr_q, dut.stream_wbe_q});
      for (int b = 0; b < Bytes; b++)
      if (gold.stream_wbe_q[b]) assert (gold.stream_wdata_q[8*b+:8] == dut.stream_wdata_q[8*b+:8]);
    end
    for (int k = 0; k < 32; k++)
    if (5'(k - gold.tag_head_q) < gold.tag_count_q) begin
      assert ({gold.tags_q[k], gold.tag_active_q[k], gold.tag_context_q[k],
                 gold.tag_vd_q[k], gold.tag_dw_q[k]} ==
                {dut.tags_q[k], dut.tag_active_q[k], dut.tag_context_q[k],
                 dut.tag_vd_q[k], dut.tag_dw_q[k]});
      assert (|gold.tag_active_q[k]);
      assert (gold.u_contexts.valid_q[gold.tag_context_q[k]]);
      if (gold.forwardable_q[gold.tag_context_q[k]]) begin
        assert (!gold.tags_q[k][0] && gold.tags_q[k] < gold.forward_vl_q[gold.tag_context_q[k]]);
        assert (gold.tag_active_q[k][0] ==
                  (gold.tags_q[k] < gold.forward_vl_q[gold.tag_context_q[k]]));
        assert (gold.tag_active_q[k][1] ==
                  ((gold.tags_q[k] + 16'd1) < gold.forward_vl_q[gold.tag_context_q[k]]));
      end
    end

    // Tag FIFO <-> lane due[] alignment and return_remaining_q exactness.
    if (serial_wait) begin
      assert (gold.return_remaining_q == 0);
      assert (gold.tag_count_q == 0 && due[1] == 0 && !iter_busy[1] && $onehot(due[0]));
      assert (!gold.stream_we_q && !gold.broadcast_pending_q);
      assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q) &&
              !gold.u_contexts.overlap_q[gold.context_q]);
    end else if (gold.redminmax_q) begin
      assert (gold.return_remaining_q == 0 && gold.tag_count_q == 0);
      assert (!iter_busy[0] && !iter_busy[1]);
      assert (due[0][65:4] == 0 && due[1][65:4] == 0);
      assert (gold.mm_flt_q == mm_due_count);
      if (gold.mm_active_q)
        assert (gold.mm_cnt_q != 0 || gold.mm_flt_q != 0);
        else assert (beat_union == 0);
    end else begin
      if (gst != 0 && !gold.u_contexts.overlap_q[gold.context_q]) begin
        assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q));
        if (!gold.stream_q) assert (!iter_busy[0] && !iter_busy[1]);
        if (!iter_busy[0] && !iter_busy[1]) begin
          if (!gold.cmp_q) assert (gold.tag_count_q == 0 && beat_union == 0);
        end
      end
      if (gst != 0 && !gold.stream_q && !gold.broadcast_q) begin
        assert (gold.tag_count_q == 0 && beat_union == 0 && !iter_busy[0] && !iter_busy[1] &&
                !gold.stream_we_q && !gold.broadcast_pending_q);
        assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q) &&
                !gold.u_contexts.overlap_q[gold.context_q]);
      end
      if (iter_busy[0] || iter_busy[1]) begin
        has0 = exclusive[0] || iter_out[0];
        has1 = exclusive[1] || iter_out[1];
        assert (gold.return_remaining_q == 0);
        assert (!(gst inside {1, 2, 3}));
        assert (gold.u_contexts.valid_q == (2'b01 << gold.context_q) &&
                !gold.u_contexts.overlap_q[gold.context_q]);
        assert (due[0][0] == iter_ret[0] && due[1][0] == iter_ret[1]);
        if (!has0) assert (due[0][65:1] == 0);
        if (!has1) assert (due[1][65:1] == 0);
        if (gst inside {4, 5, 6, 7, 8, 15}) begin
          assert (gold.lane_kind_q == 2);
          if (has0) begin
            assert (gold.u_lane.accept ?
                    (gold.u_lane.entry_kind_q == gold.lane_kind_q &&
                     gold.u_lane.entry_dw_q == gold.dw) :
                    (gold.u_lane.kind_q == gold.lane_kind_q && gold.u_lane.dw_q == gold.dw));
          end
          if (has1) begin
            assert (gold.g_lane[1].u_lane.accept ?
                    (gold.g_lane[1].u_lane.entry_kind_q == gold.lane_kind_q &&
                     gold.g_lane[1].u_lane.entry_dw_q == gold.dw) :
                    (gold.g_lane[1].u_lane.kind_q == gold.lane_kind_q &&
                     gold.g_lane[1].u_lane.dw_q == gold.dw));
          end
        end
        rank = 0;
        if (iter_ret[0] || iter_ret[1]) begin
          assert (gold.tag_active_q[gold.tag_head_q] == {iter_ret[1], iter_ret[0]});
          rank = 6'd1;
        end
        if (has0 && has1) begin
          if (remaining[0] == remaining[1]) begin
            assert (gold.tag_active_q[5'(gold.tag_head_q+rank)] == 2'b11);
            rank = rank + 6'd1;
          end else if (remaining[0] < remaining[1]) begin
            assert (gold.tag_active_q[5'(gold.tag_head_q + rank)] == 2'b01 &&
                    gold.tag_active_q[5'(gold.tag_head_q + rank + 1)] == 2'b10);
            rank = rank + 6'd2;
          end else begin
            assert (gold.tag_active_q[5'(gold.tag_head_q + rank)] == 2'b10 &&
                    gold.tag_active_q[5'(gold.tag_head_q + rank + 1)] == 2'b01);
            rank = rank + 6'd2;
          end
        end else if (has0) begin
          assert (gold.tag_active_q[5'(gold.tag_head_q+rank)] == 2'b01);
          rank = rank + 6'd1;
        end else if (has1) begin
          assert (gold.tag_active_q[5'(gold.tag_head_q+rank)] == 2'b10);
          rank = rank + 6'd1;
        end
        assert (gold.tag_count_q == rank);
      end else begin
        assert (beat_union[65:11] == 0);
        assert (gold.return_remaining_q == max_plus[4:0]);
        rank = 0;
        for (int b = 0; b < 11; b++) begin
          if (beat_union[b]) begin
            assert (gold.tag_active_q[5'(gold.tag_head_q+rank)] == {due[1][b], due[0][b]});
            rank = rank + 1'b1;
          end
        end
        assert (gold.tag_count_q == rank);
        if (gst == 15 && gold.lane_kind_q == 2) begin
          assert (beat_union == 0 && gold.tag_count_q == 0);
        end
      end
    end
    // Order-check register invariant in STREAM.
    if (gst == 15 && !gold.order_ok_q) begin
      assert (gold.lane_latency != 0 && gold.lane_latency < gold.return_remaining_q);
    end
    if (gst == 15 && gold.order_ok_q && gold.lane_latency != 0) begin
      assert (gold.lane_latency >= gold.return_remaining_q);
    end
    if (gst == 15 || gold.mm_active_q) begin
      assert (gold.lane_ready_q == gold.lane_readies);
      assert (dut.lane_ready_q == dut.lane_readies);
    end
  end else if (seen && changed_cmp_mm) begin
    // Changed-schedule inductive caller contract: streamed two-lane FP
    // compares (vmfeq..vmfge) and pipelined two-lane vfredmin.vs/vfredmax.vs.
    assert (dst <= 5'd15 && !(dst inside {5'd9, 5'd10, 5'd11, 5'd12, 5'd13, 5'd14}));
    if (!REG_DATA) assert (dst != 5'd2 && dst != 5'd6);
    assert (dut.tag_count_q <= 6'd32 && dut.tag_tail_q == 5'(dut.tag_head_q + dut.tag_count_q));
    assert (dut.tag_present_q == (dut.tag_count_q != 0));
    assert (dut.tag_room_q == (dut.tag_count_q < 6'd32));
    assert (dut.tag_forward_q == ({2{dut.tag_present_q}} & dut.forwardable_q));
    assert (!dut.roll_q && !dut.force_addr_q && !dut.swapped_q && !dut.mask_skip_q &&
            !dut.broadcast_pending_q && !dut.serial_we_q &&
            !dut.ordered_more_q && !dut.feedback_q && !dut.feedback_active_q &&
            dut.prefetch_age_q == 2'd0 &&
            dut.u_ordered_sum.widen_valid_q == 0 &&
            dut.u_ordered_sum.g_format[1].u_add.valid_q == 0 &&
            dut.u_ordered_sum.g_format[2].u_add.valid_q == 0 &&
            dut.u_ordered_sum.g_format[3].u_add.valid_q == 0 &&
            dut.u_forward.valid_q[0] == 0 && dut.u_forward.valid_q[1] == 0);
    assert (dut.u_contexts.valid_q != 2'b11);
    if (dut.u_contexts.valid_q == 2'b00) assert (dut.u_contexts.head_q == dut.u_contexts.tail_q);
    if (dut.u_contexts.valid_q == 2'b01) assert (!dut.u_contexts.head_q && dut.u_contexts.tail_q);
    if (dut.u_contexts.valid_q == 2'b10) assert (dut.u_contexts.head_q && !dut.u_contexts.tail_q);
    for (int k = 0; k < 2; k++) begin
      if (dut.u_contexts.valid_q[k]) begin
        assert (!dut.u_contexts.overlap_q[k] && !dut.forwardable_q[k] && !dut.prepare_match_q[k]);
      end
    end
    if (|dut.u_contexts.valid_q) begin
      assert (dut.u_contexts.valid_q == (2'b01 << d_ctx));
      assert (dut.u_contexts.finished_q[d_ctx] == (dst == 5'd0));
    end
    if (dut.o_idle)
      assert (dut.o_ready && !dut.o_we && !dut.o_flags_valid &&
              dut.o_wr_mask == 32'd0 && dut.o_rw_mask == 32'd0);
    if (dut.o_we) assert (dut.stream_we_q && dut.o_waddr == dut.vd);

    if (dst != 5'd0) begin
      assert (dut.u_contexts.valid_q == (2'b01 << d_ctx));
      assert (d_is_cmp || d_is_mm);
      assert (dut.cmp_q == d_is_cmp && dut.redminmax_q == d_is_mm);
      assert (dut.stream_q && !dut.broadcast_q && !dut.stream_we_q && dut.sew_q >= 2'd1 &&
              dut.forward_sources_q == 3'd0);
      assert (dut.idx_done_q == (dut.idx_q >= dut.limit_q));
      if (d_is_mm && dst inside {5'd1, 5'd2, 5'd3}) assert (dut.idx_q == 16'd0);
      if (dst inside {5'd1, 5'd2, 5'd3})
        assert (dut.limit_q == dut.vl_q &&
                dut.first_snapshot_q == (dut.idx_q == 16'd0 && dut.vl_q != 16'd0));
      if (dst != 5'd1) begin
        assert (dut.reduce_op == d_is_mm && dut.mask_dest == d_is_cmp &&
                !dut.ordered_sum_q && !dut.conversion && !dut.scalar_move &&
                !dut.merge_op && !dut.slide_op &&
                dut.scalar_form == dut.scalar_form_d &&
                dut.aw == dut.sew_q && dut.bw == dut.sew_q && dut.dw == dut.sew_q &&
                dut.group_width == dut.sew_q);
        // PRE latches the lane decode. SNAP can enter STREAM directly.
        assert (dut.lane_kind_q == 3'd1 && dut.lane_op_q == dut.lane_op &&
                dut.swap_ab_q == dut.swap_ab && !dut.dest_a_q &&
                dut.lane_latency == 5'd4 && dut.lane_readies == 2'b11 &&
                dut.lane_readies_next == 2'b11);
      end
      if (dst >= 5'd4) assert (dut.lane_ready_q == 2'b11);
      if (dst == 5'd15) assert (dut.order_ok_q);
    end

    if (dut.cmp_q) begin
      assert (!dut.redminmax_q && !dut.mm_active_q && !dut.mm_prod_done_q &&
              dut.mm_flt_q == 4'd0 && !dut.stream_we_q && d_is_cmp);
      assert (dut.u_contexts.valid_q == (2'b01 << d_ctx));
      assert (dut.u_contexts.pending_q[d_ctx] == 6'(dut.cmp_reserved_q));
      assert (dut.cmp_prod_done_q == (dst == 5'd0));
      if (dst == 5'd0) assert (dut.cmp_reserved_q);
      if (dst inside {5'd1, 5'd2, 5'd3} || (dst == 5'd4 && dut.idx_done_q))
        assert (!dut.cmp_reserved_q);
      if (!dut.cmp_reserved_q)
        assert (dut.tag_count_q == 6'd0 && dut.return_remaining_q == 5'd0 && beat_union == 66'd0);
      assert (dut.return_remaining_q == max_plus[4:0]);
      if (dut.tag_count_q != 0) assert (dut.head_context_q == d_ctx);
      rank = 6'd0;
      for (int b = 0; b < 4; b++) begin
        if (beat_union[b]) begin
          assert (dut.tag_active_q[5'(dut.tag_head_q+rank)] == {due[1][b], due[0][b]});
          assert (dut.tag_context_q[5'(dut.tag_head_q+rank)] == d_ctx);
          rank = rank + 6'd1;
        end
      end
      assert (dut.tag_count_q == rank);
    end else if (dut.redminmax_q) begin
      // The in-flight count alone would also allow a lane swap.
      p_mm_launch : assert (dut.lane_launch == (dut.mm_active_q ? dut.mm_l_launch : 2'b00));
      assert (!dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
              !dut.stream_we_q && d_is_mm &&
              dut.tag_count_q == 6'd0 &&
              dut.return_remaining_q == 5'd0);
      assert (dut.u_contexts.valid_q == (2'b01 << d_ctx));
      assert (dut.u_contexts.pending_q[d_ctx] == 6'(dut.mm_active_q));
      assert (dut.mm_prod_done_q == (dst == 5'd0));
      if (dut.mm_active_q) begin
        assert (!(dst inside {5'd1, 5'd2, 5'd3, 5'd4}));
        assert (dut.dw >= 2'd1 && dut.lane_kind_q == 3'd1 && dut.lane_op_q == dut.lane_op &&
                dut.lane_latency == 5'd4 && dut.lane_readies == 2'b11 &&
                dut.lane_readies_next == 2'b11 && dut.lane_ready_q == 2'b11);
        assert (dut.mm_cnt_q <= 2'd3 && dut.g_redminmax.mm_rem <= 2'd1 &&
                dut.mm_flt_q == mm_due_pop &&
                (dut.mm_cnt_q != 2'd0 || dut.mm_flt_q != 4'd0));
      end else begin
        assert (dst inside {5'd1, 5'd2, 5'd3, 5'd4});
        if (dst == 5'd4) assert (dut.idx_done_q);
        assert (!dut.mm_prod_done_q && dut.mm_cnt_q == 2'd0 &&
                dut.mm_flt_q == 4'd0 && beat_union == 66'd0);
      end
    end else begin
      assert (dst == 5'd0 && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
              !dut.mm_active_q && !dut.mm_prod_done_q && dut.mm_flt_q == 4'd0 &&
              dut.tag_count_q == 6'd0 &&
              dut.return_remaining_q == 5'd0 && beat_union == 66'd0);
      if (dut.stream_we_q) begin
        assert (dut.u_contexts.valid_q == (2'b01 << d_ctx) &&
                dut.stream_context_q == d_ctx &&
                dut.stream_waddr_q == dut.vd &&
                dut.u_contexts.pending_q[d_ctx] == 6'd1 &&
                dut.u_contexts.finished_q[d_ctx]);
      end else begin
        assert (dut.u_contexts.valid_q == 2'b00);
      end
    end
  end else if (seen && changed_fp16sum) begin
    // Caller state, ordered-sum and address invariants for FP16 sum
    // reductions (vfredosum.vs, vfredusum.vs) executing in vec_ordered_sum.
    assert (dut.state <= 5'd13);
    if (!REG_DATA) assert (dut.state != 5'd2 && dut.state != 5'd6);
    assert (!dut.roll_q && !dut.force_addr_q && !dut.swapped_q);
    assert (!dut.cmp_q && !dut.cmp_reserved_q && !dut.cmp_prod_done_q &&
            !dut.redminmax_q && !dut.mm_active_q && !dut.mm_prod_done_q &&
            dut.mm_flt_q == 4'd0 && !dut.mask_skip_q && !dut.stream_we_q &&
            !dut.broadcast_pending_q && dut.tag_count_q == 6'd0 &&
            !dut.tag_present_q && dut.tag_room_q && dut.tag_forward_q == 2'b00 &&
            dut.return_remaining_q == 5'd0 && dut.lane_launch == 2'b00);
    assert (dut.idle_port_q == (dut.state == 5'd0) &&
            dut.bc_port_q == (dut.state == 5'd16) &&
            dut.pre_q == (dut.state == 5'd1) &&
            dut.pre2_q == (dut.state == 5'd2) &&
            dut.snap_q == (dut.state == 5'd3) &&
            dut.extract_q == (dut.state == 5'd8) &&
            !dut.issue_q);
    assert (dut.serial_we_q == (dut.state == 5'd13 && dut.write_q));
    assert (dut.feedback_q == dut.ordered_feedback &&
            dut.feedback_active_q == (dut.ordered_feedback && dut.active_q));
    assert (dut.u_ordered_sum.widen_valid_q == 2'd0 &&
            dut.u_ordered_sum.g_format[2].u_add.valid_q == 4'd0 &&
            dut.u_ordered_sum.g_format[3].u_add.valid_q == 4'd0 &&
            $onehot0(
        dut.u_ordered_sum.g_format[1].u_add.valid_q
    ));
    if (dut.u_ordered_sum.g_format[1].u_add.valid_q != 3'd0)
      assert (dut.state == 5'd11 && dut.ordered_sum_q);
    if (dut.ordered_launch)
      assert (dut.u_ordered_sum.i_aw == 2'd1 && dut.u_ordered_sum.i_dw == 2'd1 &&
              dut.u_ordered_sum.g_format[1].u_add.valid_q[1:0] == 2'b00);
    assert (dut.u_forward.valid_q[0] == '0 && dut.u_forward.valid_q[1] == '0 &&
            !dut.prefetch_window && !dut.prefetch_candidate &&
            dut.prefetch_age_q == 2'd0 && !dut.fast_accept);
    if (dut.state != 5'd11) assert (!dut.ordered_more_q);
    if (dut.state == 5'd11 && dut.u_ordered_sum.g_format[1].u_add.valid_q[2:1] != 2'b00)
      assert (dut.ordered_more_q == dut.ordered_more_d);
    if (dut.query_valid_q)
      assert (dut.query_overlap_q == vec_pkg::vector_fp_overlap(dut.prefetch_insn_q));
    if (dut.o_idle)
      assert (dut.o_ready && !dut.o_we && !dut.o_flags_valid &&
              dut.o_wr_mask == 32'd0 && dut.o_rw_mask == 32'd0);
    if (dut.state == 5'd0) begin
      assert (dut.u_contexts.valid_q == 2'b00 &&
              dut.u_contexts.head_q == dut.u_contexts.tail_q &&
              !dut.o_we && dut.o_wr_mask == 32'd0 && dut.o_rw_mask == 32'd0);
    end else begin
      assert (!dut.stream_q && !dut.broadcast_q && dut.forward_sources_q == 3'd0);
      assert (dut.u_contexts.valid_q == (2'b01 << dut.context_q) &&
              !dut.u_contexts.finished_q[dut.context_q] &&
              !dut.u_contexts.overlap_q[dut.context_q] &&
              !dut.forwardable_q[dut.context_q] &&
              dut.u_contexts.head_q == dut.context_q &&
              dut.u_contexts.tail_q == !dut.context_q &&
              dut.u_contexts.pending_q[dut.context_q] == 6'(dut.state == 5'd13 && dut.write_q));
      if (REG_DATA && !i_rst)
        assert (dut.u_contexts.conflict_q[dut.context_q] == ctx_conflicts(
            rw, wr, dut.u_contexts.rw_q[dut.context_q], dut.u_contexts.wr_q[dut.context_q]
        ));
      assert (dut.insn_q[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(
          dut.insn_q
      ) && dut.insn_q[14:12] == 3'd1 && dut.sew_q == 2'd1 &&
          (dut.insn_q[31:26] == 6'h01 || dut.insn_q[31:26] == 6'h03));
      assert (dut.idx_done_q == (dut.idx_q >= dut.limit_q));
      if (dut.state inside {5'd1, 5'd2, 5'd3}) assert (dut.idx_q == 16'd0 && !dut.first_snapshot_q);
      if (dut.state >= 5'd5) assert (!dut.idx_done_q);
      if (dut.state != 5'd1)
        assert (dut.reduce_op && dut.ordered_sum_q && !dut.conversion && !dut.mask_dest &&
                !dut.scalar_move && !dut.merge_op && !dut.slide_op && !dut.scalar_form &&
                dut.aw == 2'd1 && dut.bw == 2'd1 && dut.dw == 2'd1 &&
                dut.group_width == 2'd1);
      if (dut.state >= 5'd4) assert (!dut.u_ordered_sum.widening);
      if (dut.state == 5'd11) assert ($onehot(dut.u_ordered_sum.g_format[1].u_add.valid_q));
    end
  end
end
