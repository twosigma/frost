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

// Formal equivalence and 4-lane caller-contract checks for vec_fp_fma_lite_lane:
// KIND 0: vec_fp_lane vs vec_fp_fma_lite_lane (EXECUTOR_ONLY=0) on kinds 0 & 1.
// KIND 1: vec_fp_lane vs vec_fp_fma_lite_lane (EXECUTOR_ONLY=1) on kinds 0 & 1.
// KIND 2: 4-lane vec_fp_exec caller contract at VLEN=256/512, REG_DATA=1
//         (discharging upper-lane kind 0/1 routing, beat_width=2 masking,
//         EXECUTOR_ONLY widening preconditions, and VRF_REG_DATA=1 contract).
module vec_fp_lite_equiv_formal #(
    parameter int KIND = 0,
    parameter int VLEN = 256,
    parameter bit COVER_MODE = 0
) (
    input logic i_clk,
    input logic raw_i_rst,
    input logic raw_i_valid,
    input logic i_prepare,
    input logic raw_i_signed,
    input logic raw_i_neg_prod,
    input logic raw_i_neg_add,
    input logic [2:0] raw_i_kind,
    input logic [2:0] raw_i_rm,
    input logic [2:0] lmul,
    input logic [3:0] raw_i_op,
    input logic [1:0] raw_i_aw,
    input logic [1:0] raw_i_bw,
    input logic [1:0] raw_i_dw,
    input logic [63:0] raw_i_a,
    input logic [63:0] raw_i_b,
    input logic [63:0] raw_i_c,
    input logic [15:0] vl,
    input logic [15:0] start,
    input logic [31:0] word,
    input logic [31:0] rw,
    input logic [31:0] wr,
    input logic [31:0] next_rw,
    input logic [31:0] next_wr,
    input logic next_a,
    input logic next_b,
    input logic [3:0][VLEN-1:0] data,
    input logic [3:0][VLEN-1:0] other_data,
    // Shared symbolic leaf return bundles for KIND 0/1 compositional proofs.
    input logic fd_valid_sym,
    input logic fd_double_sym,
    input logic [68:0] fd_value,
    input logic misc_valid_sym,
    input logic [1:0] misc_fmt_sym,
    input logic [68:0] misc_value,
    input logic [64:0] wa_value,
    input logic [64:0] wb_value
);
  localparam int Bytes = VLEN / 8;
  logic seen = 1'b0;
  always @(posedge i_clk) begin
    if (!seen) assume (raw_i_rst);
    seen <= 1'b1;
  end

  if (KIND <= 1) begin : g_lane_miter
    localparam bit ExecOnly = (KIND == 1);
    // COVER_MODE drives the real FMA, miscellaneous and widening lanes at
    // FP16, FP32 and FP64, including sNaNs and a wide_valid_q[0] stall.
    // Widening covers use narrow/narrow or wide/narrow operand widths. The
    // cycle-two wide-A, narrow-B stimulus is a lane FMA with operation zero.
    logic [7:0] cyc = 8'd0;
    if (COVER_MODE) always @(posedge i_clk) cyc <= cyc + 8'd1;
    wire i_rst = COVER_MODE ? (cyc == 8'd0) : raw_i_rst;
    wire i_valid = COVER_MODE ?
        (cyc == 8'd1 || cyc == 8'd2 || cyc == 8'd3 || cyc == 8'd5 ||
         cyc == 8'd6 || cyc == 8'd11 || cyc == 8'd14 || cyc == 8'd25 || cyc == 8'd32) :
        raw_i_valid;
    wire [2:0] i_kind = COVER_MODE ? (cyc == 8'd32 ? 3'd1 : 3'd0) : raw_i_kind;
    wire [3:0] i_op = COVER_MODE ? (cyc == 8'd32 ? 4'd4 : 4'd0) : raw_i_op;
    wire [1:0] i_dw = COVER_MODE ?
        (cyc == 8'd1 ? 2'd2 :
         cyc == 8'd2 ? 2'd2 :
         cyc == 8'd3 ? 2'd3 :
         cyc == 8'd6 ? 2'd1 :
         cyc == 8'd11 ? 2'd2 :
         cyc == 8'd14 ? 2'd2 :
         cyc == 8'd25 ? 2'd3 : 2'd2) : raw_i_dw;
    wire [1:0] i_aw = COVER_MODE ?
        (cyc == 8'd1 ? 2'd1 :
         cyc == 8'd2 ? 2'd2 :
         cyc == 8'd3 ? 2'd2 :
         cyc == 8'd6 ? 2'd1 :
         cyc == 8'd11 ? 2'd2 :
         cyc == 8'd14 ? 2'd2 :
         cyc == 8'd25 ? 2'd3 : 2'd2) : raw_i_aw;
    wire [1:0] i_bw = COVER_MODE ?
        (cyc == 8'd1 ? 2'd1 :
         cyc == 8'd2 ? 2'd1 :
         cyc == 8'd3 ? 2'd2 :
         cyc == 8'd6 ? 2'd1 :
         cyc == 8'd11 ? 2'd2 :
         cyc == 8'd14 ? 2'd2 :
         cyc == 8'd25 ? 2'd3 : 2'd2) : raw_i_bw;
    wire [2:0] i_rm = COVER_MODE ? 3'd0 : raw_i_rm;
    wire i_signed = COVER_MODE ? 1'b0 : raw_i_signed;
    wire i_neg_prod = COVER_MODE ? 1'b0 : raw_i_neg_prod;
    wire i_neg_add = COVER_MODE ? 1'b0 : raw_i_neg_add;
    wire [63:0] i_a = COVER_MODE ?
        (cyc == 8'd1 ? 64'h0000_0000_0000_7c01 :
         cyc == 8'd2 ? 64'h0000_0000_3f80_0000 :
         cyc == 8'd3 ? 64'h0000_0000_7f80_0001 :
         cyc == 8'd6 ? 64'h0000_0000_0000_3c00 :
         cyc == 8'd25 ? 64'h3ff0_0000_0000_0000 :
         64'h0000_0000_4000_0000) : raw_i_a;
    wire [63:0] i_b = COVER_MODE ?
        (cyc == 8'd1 ? 64'h0000_0000_0000_3c00 :
         cyc == 8'd2 ? 64'h0000_0000_0000_7c01 :
         cyc == 8'd3 ? 64'h0000_0000_3f80_0000 :
         cyc == 8'd6 ? 64'h0000_0000_0000_4000 :
         cyc == 8'd25 ? 64'h4000_0000_0000_0000 :
         64'h0000_0000_3f80_0000) : raw_i_b;
    wire [63:0] i_c = COVER_MODE ? 64'd0 : raw_i_c;

    logic fr, lr, fn, ln, fv, lv;
    logic [4:0] fl, ll, ff, lf;
    logic [63:0] fy, ly;

    vec_fp_lane #(
        .EXECUTOR_ONLY(ExecOnly)
    ) full (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid),
        .i_kind(i_kind),
        .i_op(i_op),
        .i_aw(i_aw),
        .i_bw(i_bw),
        .i_dw(i_dw),
        .i_rm(i_rm),
        .i_signed(i_signed),
        .i_neg_prod(i_neg_prod),
        .i_neg_add(i_neg_add),
        .i_a(i_a),
        .i_b(i_b),
        .i_c(i_c),
        .o_pmu_normalize(),
        .o_ready(fr),
        .o_ready_next(fn),
        .o_latency(fl),
        .o_valid(fv),
        .o_result(fy),
        .o_flags(ff)
    );

    vec_fp_fma_lite_lane #(
        .EXECUTOR_ONLY(ExecOnly)
    ) lite (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid),
        .i_kind(i_kind),
        .i_op(i_op),
        .i_aw(i_aw),
        .i_bw(i_bw),
        .i_dw(i_dw),
        .i_rm(i_rm),
        .i_neg_prod(i_neg_prod),
        .i_neg_add(i_neg_add),
        .i_a(i_a),
        .i_b(i_b),
        .i_c(i_c),
        .o_ready(lr),
        .o_ready_next(ln),
        .o_latency(ll),
        .o_valid(lv),
        .o_result(ly),
        .o_flags(lf)
    );

    wire fire = i_valid && fr;
    wire wide = (i_kind == 3'd0) && (i_aw != i_dw || i_bw != i_dw);
    wire half_op = (i_kind == 3'd0) && !wide && (i_dw == 2'd1);
    logic [17:0] due;
    logic [4:0] latest;
    logic saw_blocked;

    always @(posedge i_clk) begin
      // Restrict inputs to the lite lane's documented domain (kinds 0 and 1).
      assume (i_kind == 3'd0 || i_kind == 3'd1);
      if (i_rst) begin
        due <= '0;
        latest <= '0;
        saw_blocked <= 1'b0;
      end else begin
        due <= due >> 1;
        if (latest != 5'd0) latest <= latest - 5'd1;
        if (fire) begin
          assume (i_dw > 2'd0);
          assume (fl > latest);
          if (wide) begin
            assume (i_dw >= 2'd2 && (i_aw == i_dw || i_aw == i_dw - 2'd1) &&
                    (i_bw == i_dw || i_bw == i_dw - 2'd1));
            if (ExecOnly) assume (i_bw != i_dw);
          end
          due[fl-5'd1] <= 1'b1;
          latest <= fl - 5'd1;
        end
        if (!fr && i_kind == 3'd0 && !wide) saw_blocked <= 1'b1;
      end

      if (seen) begin
        // External interface lockstep equivalence.
        assert (fr == lr);
        assert (fn == ln);
        assert (fl == ll);
        assert (fv == lv);
        if (COVER_MODE) assert (fv == due[0]);
        if (fv) begin
          assert (fy == ly);
          assert (ff == lf);
        end
        if ($past(
                seen && !i_rst
            ) && {i_kind, i_aw, i_bw, i_dw} == $past(
                {i_kind, i_aw, i_bw, i_dw}
            )) begin
          assert (fr == $past(fn));
          assert (lr == $past(ln));
        end

        // Inductive state alignment for k-induction at depth 2.
        assert (!full.u_div.i_valid && !full.u_estimate.i_valid);
        assert (full.entry_valid_q == lite.entry_valid_q);
        assert (full.wide_valid_q == lite.wide_valid_q);
        assert (full.select_valid_q == lite.select_valid_q);
        assert (full.wide_nv_q == lite.wide_nv_q);
        if (full.wide_valid_q[1]) begin
          assert (full.wide_a_nv_q == lite.wide_a_nv_q);
          assert (full.wide_b_nv_q == lite.wide_b_nv_q);
        end
        if (full.entry_valid_q) begin
          assert (full.entry_kind_q == 3'd0 || full.entry_kind_q == 3'd1);
          assert ({
            full.entry_kind_q,
            full.entry_op_q,
            full.entry_aw_q,
            full.entry_bw_q,
            full.entry_dw_q,
            full.entry_rm_q,
            full.entry_neg_prod_q,
            full.entry_neg_add_q,
            full.entry_a_q,
            full.entry_b_q,
            full.entry_c_q
          } == {
            lite.entry_kind_q,
            lite.entry_op_q,
            lite.entry_aw_q,
            lite.entry_bw_q,
            lite.entry_dw_q,
            lite.entry_rm_q,
            lite.entry_neg_prod_q,
            lite.entry_neg_add_q,
            lite.entry_a_q,
            lite.entry_b_q,
            lite.entry_c_q
          });
        end
        for (int k = 0; k < full.MetaDepth; k++) begin
          if (full.select_valid_q[k]) begin
            assert (full.select_q[k][6:4] == (lite.select_q[k][2] ? 3'd1 : 3'd0));
            assert (full.select_q[k][1:0] == lite.select_q[k][1:0]);
          end
        end
        for (int k = 0; k < 2; k++) begin
          if (full.wide_valid_q[k]) begin
            assert ({
              full.wide_a_q[k],
              full.wide_b_q[k],
              full.wide_c_q[k],
              full.wide_dw_q[k],
              full.wide_op_q[k],
              full.wide_rm_q[k],
              full.wide_neg_q[k]
            } == {
              lite.wide_a_q[k],
              lite.wide_b_q[k],
              lite.wide_c_q[k],
              lite.wide_dw_q[k],
              lite.wide_op_q[k],
              lite.wide_rm_q[k],
              lite.wide_neg_q[k]
            });
          end
        end
        if (full.wide_valid_q[0]) assert (full.wide_a_narrow_q == lite.wide_a_narrow_q);

        // Leaf unit input lockstep equivalence (discharges compositional leaf abstraction).
        assert (full.fma_start == lite.fma_start);
        if (full.fma_start) begin
          assert (full.u_fd_fma.i_half == lite.u_fd_fma.i_half);
          assert ({
            full.fma_dw,
            full.fma_op,
            full.fma_rm,
            full.fma_neg_prod,
            full.fma_neg_add,
            full.fma_a,
            full.fma_b,
            full.fma_c
          } == {
            lite.fma_dw,
            lite.fma_op,
            lite.fma_rm,
            lite.fma_neg_prod,
            lite.fma_neg_add,
            lite.fma_a,
            lite.fma_b,
            lite.fma_c
          });
        end
        assert (full.u_misc.i_valid == lite.u_misc.i_valid);
        if (full.u_misc.i_valid) begin
          assert ({
            full.u_misc.i_fmt, full.u_misc.i_op, full.u_misc.i_a, full.u_misc.i_b
          } == {
            lite.u_misc.i_fmt, lite.u_misc.i_op, lite.u_misc.i_a, lite.u_misc.i_b
          });
        end
        if (full.accept && full.widening) begin
          assert (full.u_widen_a.i_double == lite.u_widen_a.i_double);
          assert (full.u_widen_a.i_a == lite.u_widen_a.i_a);
          assert (full.u_widen_b.i_double == lite.u_widen_b.i_double);
          assert (full.u_widen_b.i_a == lite.u_widen_b.i_a);
        end

        if (COVER_MODE) begin
          // Real unabstracted arithmetic witnesses.
          cover (fv && ff[4]);
          cover (fire && half_op);
          cover (fire && wide && i_dw == 2'd2 && i_aw == 2'd1);
          cover (fire && wide && i_dw == 2'd2 && i_aw == 2'd2);
          cover (fire && wide && i_dw == 2'd3 && i_aw == 2'd2);
          cover (fire && i_kind == 3'd1 && i_dw == 2'd2);
          cover (saw_blocked && fire && i_kind == 3'd0 && !wide);
        end
      end
    end

    if (!ExecOnly) begin : g_general_b_check
      always @(posedge i_clk) begin
        if (seen) begin
          if (full.wide_valid_q[0]) assert (full.g_general_b.narrow_q == lite.g_general_b.narrow_q);
        end
      end
    end
  end else begin : g_caller4
    wire [8:0] vt = {4'd0, raw_i_aw, lmul};
    wire fp = word[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(word);
    wire [15:0] max_vl = lmul[2] ? 16'(Bytes) >> (3'(-lmul) + 4'(raw_i_aw)) :
                         (16'(Bytes) << lmul) >> raw_i_aw;
    wire illegal = riscv_pkg::vector_arith_illegal(vt, word, VLEN, vl, start);
    wire fp_reduce = fp && word[14:12] == 3'd1 &&
        (word[31:26] inside {6'h01, 6'h03, 6'h05, 6'h07, 6'h31, 6'h33});
    wire overlap = vec_pkg::vector_fp_overlap(word);

    // Drive independent data when VRF registered read data is not valid yet.
    wire [3:0][VLEN-1:0] caller_rdata =
        (dut.state == 5'd1 || dut.state == 5'd2 ||
         dut.state == 5'd5 || dut.state == 5'd6 ||
         (dut.state == 5'd0 && !dut.prepare_forward_q)) ? other_data : data;

    vec_fp_exec #(
        .VLEN(VLEN),
        .LANES(4),
        .VRF_REG_DATA(1'b1),
        .PREDECODED_OVERLAP(1'b1),
        .REGISTERED_HAZARD(1'b1)
    ) dut (
        .i_clk(i_clk),
        .i_rst(raw_i_rst),
        .i_valid(raw_i_valid),
        .i_prepare(i_prepare),
        .i_overlap(overlap),
        .i_next_a(next_a),
        .i_next_a_rw_mask(next_rw),
        .i_next_a_wr_mask(next_wr),
        .i_next_b(next_b),
        .i_next_b_rw_mask(next_rw),
        .i_next_b_wr_mask(next_wr),
        .i_insn(word),
        .i_sew(raw_i_aw),
        .i_vl(vl),
        .i_vstart(start),
        .i_scalar(raw_i_a),
        .i_frm(raw_i_rm),
        .i_rw_mask(rw),
        .i_wr_mask(wr),
        .i_rdata(caller_rdata)
    );

    wire active_exec = (dut.state != 5'd0 && dut.state != 5'd1) || dut.mm_active_q;
    wire active_widening_fma = (dut.lane_kind_q == 3'd0) && (dut.aw != dut.dw || dut.bw != dut.dw);

    always @(posedge i_clk) begin
      if (seen && !raw_i_rst && !$past(raw_i_rst)) begin
        assume ({rw, wr} == $past((next_a || next_b) ? {next_rw, next_wr} : {rw, wr}));
        if ((i_prepare || raw_i_valid) && $past(i_prepare && !raw_i_valid))
          assume ({word, raw_i_aw, vl, start, rw, wr} == $past(
              {word, raw_i_aw, vl, start, rw, wr}
          ));
      end
      // Under REGISTERED_HAZARD, the queued head stays stable while prepared.
      if (!raw_i_rst && dut.prepare_forward_q && (i_prepare || raw_i_valid))
        assume (word == dut.prefetch_insn_q);
      if (!raw_i_rst && raw_i_valid) begin
        assume (dut.o_ready);
        assume (fp && lmul != 3'd4 && max_vl != 16'd0 && vl <= max_vl && !illegal);
        if (fp_reduce) assume (start == 16'd0);
        if (riscv_pkg::vector_fp_uses_frm(word)) assume (raw_i_rm <= 3'd4);
      end

      if (seen && !raw_i_rst) begin
        // Rolling mode registers these phase decodes on the same edge as
        // state. An arbitrary induction state must preserve that relation.
        assert (dut.pre_q == (dut.state == 5'd1));
        assert (dut.pre2_q == (dut.state == 5'd2));
        assert (dut.snap_q == (dut.state == 5'd3));
        assert (dut.extract_q == (dut.state == 5'd8));
        assert (dut.issue_q == (dut.state == 5'd15 && !dut.sum_q));
        assert (dut.idle_port_q == (dut.state == 5'd0));
        assert (dut.bc_port_q == (dut.state == 5'd17));
        // Inductive control invariants linking PRE/fast_accept decode to execution.
        assert (!(dut.state == 5'd9 && dut.stream_q));
        assert (!(dut.state == 5'd16 || dut.state == 5'd18));
        if (dut.state == 5'd15) assert (dut.stream_q);
        if (dut.mm_active_q || dut.cmp_q || dut.redminmax_q)
          assert (!dut.forwardable_q[dut.context_q]);
        if (dut.state == 5'd1) begin
          // Accepted legal FP instruction in PRE satisfies widening width legality.
          assert (dut.insn_q[6:0] == 7'h57 && riscv_pkg::vector_fp_ok(dut.insn_q));
          if (dut.redminmax_q) assert (dut.lane_kind == 3'd1 && dut.op_uses_4lanes_d);
          if (dut.lane_kind == 3'd0 && (dut.aw_d != dut.dw_d || dut.bw_d != dut.dw_d)) begin
            if (dut.reduce_op_d) begin
              assert (!dut.stream_q && !dut.redminmax_q && dut.dw_d >= 2'd1 &&
                      (dut.f6 == 6'h31 || dut.f6 == 6'h33));
            end else begin
              assert (dut.dw_d == dut.sew_q + 2'd1 && dut.dw_d >= 2'd2 && dut.bw_d == dut.sew_q);
              assert (dut.aw_d == dut.bw_d || dut.aw_d == dut.dw_d);
            end
          end
        end
        if (dut.prepare_forward_q) begin
          assert (dut.prefetch_insn_q[31:26] == 6'h00 || dut.prefetch_insn_q[31:26] == 6'h02 ||
                  dut.prefetch_insn_q[31:26] == 6'h24 || dut.prefetch_insn_q[31:26] == 6'h27 ||
                  (dut.prefetch_insn_q[31:26] >= 6'h28 && dut.prefetch_insn_q[31:26] <= 6'h2f));
        end
        if (dut.redminmax_q) assert (dut.stream_q && !dut.broadcast_q && !dut.mask_skip_q);
        if (dut.redminmax_q && active_exec) assert (!dut.scalar_move);
        if (dut.mm_active_q) begin
          assert (dut.redminmax_q &&
                  (dut.state == 5'd0 || dut.state == 5'd4 || dut.state == 5'd5 ||
                   dut.state == 5'd6 || dut.state == 5'd7 || dut.state == 5'd8 ||
                   dut.state == 5'd15));
          assert (!(dut.state == 5'd4 && dut.idx_done_q));
        end
        if (active_exec) begin
          assert (dut.op_uses_4lanes_q == (dut.lane_kind_q == 3'd0 || dut.lane_kind_q == 3'd1));
          if (active_widening_fma) begin
            if (dut.reduce_op) begin
              assert (!dut.stream_q && !dut.redminmax_q && dut.ordered_sum_q);
            end else begin
              assert (dut.dw == dut.sew_q + 2'd1 && dut.dw >= 2'd2 && dut.bw == dut.sew_q);
              assert (dut.aw == dut.bw || dut.aw == dut.dw);
            end
          end
        end
        if (dut.redminmax_q && active_exec) begin
          assert (dut.lane_kind_q == 3'd1 && dut.op_uses_4lanes_q);
        end
        if (dut.state == 5'd15 && dut.stream_q && !dut.op_uses_4lanes_q) begin
          assert (dut.stream_active_q[3:2] == 2'b00);
        end

        // Direct 4-lane caller obligations on every lane launch.
        if (|dut.lane_launch[3:2]) begin
          assert (dut.op_uses_4lanes_q);
          assert (dut.lane_kind_q == 3'd0 || dut.lane_kind_q == 3'd1);
        end
        if (!dut.op_uses_4lanes_q && dut.stream_q && dut.issue_q) begin
          assert (dut.lane_launch[3:2] == 2'b00);
        end
        if (|dut.lane_launch && active_widening_fma) begin
          assert (dut.dw == dut.sew_q + 2'd1 && dut.dw >= 2'd2 && dut.bw == dut.sew_q);
          assert (dut.aw == dut.bw || dut.aw == dut.dw);
        end

        if (COVER_MODE) begin
          cover (&dut.lane_launch && dut.lane_kind_q == 3'd0);
          cover (&dut.lane_launch && dut.lane_kind_q == 3'd0 &&
                 dut.aw != dut.dw && dut.bw != dut.dw);
          cover (&dut.lane_launch && dut.lane_kind_q == 3'd0 &&
                 dut.aw == dut.dw && dut.bw != dut.dw);
          cover (&dut.lane_launch && dut.cmp_q);
          cover (dut.mm_active_q && (|dut.lane_launch[3:2]));
          cover (!dut.op_uses_4lanes_q && dut.stream_launch && dut.lane_launch[3:2] == 2'b00);
        end
      end
    end
  end
endmodule
