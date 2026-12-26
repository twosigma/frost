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

// Reduced-area vector FP execution lane supporting FMA (including FP16 and
// widening FMA via exact operand wideners) and miscellaneous operations
// (sign-injection, min/max, compare, classify). Matches vec_fp_lane latency
// and structural ready timing for kinds 0 and 1 so full and reduced lanes
// return in lockstep; iterative, conversion and estimate operations run on the
// full lanes only.
module vec_fp_fma_lite_lane #(
    // The executor routes wide reductions separately. Standalone callers
    // may supply an already-wide operand on either side.
    parameter bit EXECUTOR_ONLY = 1'b0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    input logic [2:0] i_kind,
    input logic [3:0] i_op,
    input logic [1:0] i_aw,
    i_bw,
    i_dw,
    input logic [2:0] i_rm,
    input logic i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_ready,
    o_ready_next,
    o_valid,
    output logic [4:0] o_latency,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic entry_valid_q;
  logic [2:0] entry_kind_q, entry_rm_q;
  logic [3:0] entry_op_q;
  logic [1:0] entry_aw_q, entry_bw_q, entry_dw_q;
  logic entry_neg_prod_q, entry_neg_add_q;
  logic [63:0] entry_a_q, entry_b_q, entry_c_q;

  always_ff @(posedge i_clk) begin
    if (i_rst) entry_valid_q <= 1'b0;
    else entry_valid_q <= i_valid && o_ready;
    if (i_valid && o_ready) begin
      entry_kind_q <= i_kind;
      entry_op_q <= i_op;
      entry_aw_q <= i_aw;
      entry_bw_q <= i_bw;
      entry_dw_q <= i_dw;
      entry_rm_q <= i_rm;
      entry_neg_prod_q <= i_neg_prod;
      entry_neg_add_q <= i_neg_add;
      entry_a_q <= i_a;
      entry_b_q <= i_b;
      entry_c_q <= i_c;
    end
  end

  logic accept, widening, half;
  localparam int MetaDepth = riscv_pkg::FpPipeDepth + 2 > 9 ? riscv_pkg::FpPipeDepth + 2 : 9;
  typedef struct packed {
    logic       misc;
    logic [1:0] dw;
  } result_meta_t;
  result_meta_t select_head;
  logic [$bits(select_head)-1:0] select_q[MetaDepth];
  logic [MetaDepth-1:0] select_valid_q;
  logic [4:0] accept_depth;

  function automatic logic [4:0] unit_depth(input logic [2:0] kind, input logic [1:0] aw,
                                            input logic [1:0] bw, input logic [1:0] dw);
    case (kind)
      3'd0:
      unit_depth = aw != dw || bw != dw ? 5'(riscv_pkg::FpPipeDepth + 2) :
          5'(riscv_pkg::FpPipeDepth);
      3'd1: unit_depth = 5'd2;
      default: unit_depth = '0;
    endcase
  endfunction

  assign accept_depth = unit_depth(entry_kind_q, entry_aw_q, entry_bw_q, entry_dw_q);
  assign o_latency = (i_kind == 3'd0 || i_kind == 3'd1) ? unit_depth(
      i_kind, i_aw, i_bw, i_dw
  ) + 5'd2 : 5'd0;
  assign select_head = select_q[0];

  always_ff @(posedge i_clk) begin
    if (i_rst) select_valid_q <= '0;
    else begin
      select_valid_q <= {1'b0, select_valid_q[MetaDepth-1:1]};
      if (accept && accept_depth != 0)
        select_valid_q[$clog2(MetaDepth)'(accept_depth-1'b1)] <= 1'b1;
    end
    for (int k = 0; k < MetaDepth - 1; k++) select_q[k] <= select_q[k+1];
    if (accept && accept_depth != 0)
      select_q[$clog2(MetaDepth)'(accept_depth-1'b1)] <= {entry_kind_q == 3'd1, entry_dw_q};
  end

  // Operands of widening arithmetic wait in a two-register pipeline while
  // narrow inputs pass through vec_f2f_widen beside stage 0 and register into
  // stage 1. Direct FP16, FP32 and FP64 FMA operations launch immediately on
  // accept into the shared multiply-add pipeline.
  logic [1:0] wide_valid_q;
  logic [63:0] wide_a_q[2], wide_b_q[2], wide_c_q[2];
  logic [1:0] wide_dw_q[2];
  // Whether stage 0's A operand is narrow, compared on entry so the stage-1
  // mux reads a register.
  logic wide_a_narrow_q;
  logic wide_b_narrow;
  logic [3:0] wide_op_q[2];
  logic [2:0] wide_rm_q[2];
  logic [1:0] wide_neg_q[2];
  logic fma_start;
  logic [1:0] fma_dw;
  logic [3:0] fma_op;
  logic [2:0] fma_rm;
  logic fma_neg_prod, fma_neg_add;
  logic [63:0] fma_a, fma_b, fma_c;
  logic [63:0] widen_a, widen_b;
  logic widen_a_nv, widen_b_nv, wide_a_nv_q, wide_b_nv_q;
  logic [riscv_pkg::FpPipeDepth-1:0] wide_nv_q;
  assign accept = entry_valid_q;
  assign widening = entry_kind_q == 0 && (entry_aw_q != entry_dw_q || entry_bw_q != entry_dw_q);
  assign half = entry_kind_q == 0 && !widening && entry_dw_q == 1;
  assign o_ready = !(i_kind == 0 && i_aw == i_dw && i_bw == i_dw && wide_valid_q[0]);
  assign o_ready_next = !(i_kind == 0 && i_aw == i_dw && i_bw == i_dw && accept && widening);

  // Both conversions read the entry register directly; each has one internal
  // register beside stage 0 and feeds stage 1.
  vec_f2f_widen u_widen_a (
      .i_clk(i_clk),
      .i_double(entry_dw_q == 2'd3),
      .i_a(entry_a_q[31:0]),
      .o_result(widen_a),
      .o_invalid(widen_a_nv)
  );
  vec_f2f_widen u_widen_b (
      .i_clk(i_clk),
      .i_double(entry_dw_q == 2'd3),
      .i_a(entry_b_q[31:0]),
      .o_result(widen_b),
      .o_invalid(widen_b_nv)
  );
  // The executor's widening operations always convert B, so its lanes do not
  // need to bypass a wide B operand around u_widen_b.
  if (EXECUTOR_ONLY) begin : g_narrow_b
    assign wide_b_narrow = 1'b1;
  end else begin : g_general_b
    logic narrow_q;
    always_ff @(posedge i_clk) narrow_q <= entry_bw_q != entry_dw_q;
    assign wide_b_narrow = narrow_q;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) wide_valid_q <= '0;
    else wide_valid_q <= {wide_valid_q[0], accept && widening};
    wide_a_q[0] <= entry_a_q;
    wide_b_q[0] <= entry_b_q;
    wide_c_q[0] <= entry_c_q;
    wide_dw_q[0] <= entry_dw_q;
    wide_a_narrow_q <= entry_aw_q != entry_dw_q;
    wide_op_q[0] <= entry_op_q;
    wide_rm_q[0] <= entry_rm_q;
    wide_neg_q[0] <= {entry_neg_prod_q, entry_neg_add_q};
    wide_a_q[1] <= wide_a_narrow_q ? widen_a : wide_a_q[0];
    wide_b_q[1] <= wide_b_narrow ? widen_b : wide_b_q[0];
    wide_c_q[1] <= wide_c_q[0];
    wide_dw_q[1] <= wide_dw_q[0];
    wide_op_q[1] <= wide_op_q[0];
    wide_rm_q[1] <= wide_rm_q[0];
    wide_neg_q[1] <= wide_neg_q[0];
    wide_a_nv_q <= wide_a_narrow_q && widen_a_nv;
    wide_b_nv_q <= wide_b_narrow && widen_b_nv;
    // Only signaling-NaN invalid can arise in an exact conversion. Delay it
    // from the FMA launch to the matching result, before the output register.
    if (i_rst) wide_nv_q <= '0;
    else
      wide_nv_q <= {
        wide_nv_q[riscv_pkg::FpPipeDepth-2:0], wide_valid_q[1] && (wide_a_nv_q || wide_b_nv_q)
      };
  end

  // o_ready blocks direct FMA acceptance while wide_valid_q[0] is set, so a
  // widening launch (wide_valid_q[1]) and a direct launch never meet.
  always_comb begin
    fma_start = 1'b1;
    if (wide_valid_q[1]) begin
      fma_dw = wide_dw_q[1];
      fma_op = wide_op_q[1];
      fma_rm = wide_rm_q[1];
      {fma_neg_prod, fma_neg_add} = wide_neg_q[1];
      fma_a = wide_a_q[1];
      fma_b = wide_b_q[1];
      fma_c = wide_c_q[1];
    end else begin
      fma_start = accept && entry_kind_q == 0 && !widening;
      fma_dw = entry_dw_q;
      fma_op = entry_op_q;
      fma_rm = entry_rm_q;
      {fma_neg_prod, fma_neg_add} = {entry_neg_prod_q, entry_neg_add_q};
      fma_a = half ? 64'(vec_fp_format_pkg::half_fields(entry_a_q[15:0])) : entry_a_q;
      fma_b = half ? 64'(vec_fp_format_pkg::half_fields(entry_b_q[15:0])) : entry_b_q;
      fma_c = half ? 64'(vec_fp_format_pkg::half_fields(entry_c_q[15:0])) : entry_c_q;
    end
  end

  logic [3:0] fma_v;
  logic fd_valid, fd_double;
  logic [63:0] fd_result;
  logic [ 4:0] fd_flags;
  vec_fd_fma u_fd_fma (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(fma_start),
      .i_double(fma_dw == 2'd3),
      .i_half(!wide_valid_q[1] && accept && half),
      .i_op(fma_op[1:0]),
      .i_neg_prod(fma_neg_prod),
      .i_neg_add(fma_neg_add),
      .i_rm(fma_rm),
      .i_a(fma_a),
      .i_b(fma_b),
      .i_c(fma_op[1:0] == 2'd2 ? fma_b : fma_c),
      .o_valid(fd_valid),
      .o_double(fd_double),
      .o_result(fd_result),
      .o_flags(fd_flags)
  );
  assign fma_v[0] = 1'b0;
  assign fma_v[1] = riscv_pkg::VectorZvfh && fd_valid && !fd_double;
  assign fma_v[2] = fd_valid && !fd_double;
  assign fma_v[3] = fd_valid && fd_double;

  function automatic logic enabled(input logic [1:0] fmt);
    enabled = fmt >= 2'd2 || (fmt == 2'd1 && riscv_pkg::VectorZvfh);
  endfunction

  logic misc_v;
  logic [63:0] misc_r;
  logic [4:0] misc_f;
  logic [1:0] misc_fmt;
  vec_fp_misc_multi u_misc (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 3'd1 && enabled(entry_dw_q)),
      .i_fmt(entry_dw_q),
      .i_a(entry_a_q),
      .i_b(entry_b_q),
      .i_op(entry_op_q),
      .o_valid(misc_v),
      .o_fmt(misc_fmt),
      .o_result(misc_r),
      .o_flags(misc_f)
  );

  logic result_valid;
  logic [63:0] result;
  logic [4:0] flags;
  always_comb begin
    result_valid = 1'b0;
    result = '0;
    flags = '0;
    if (select_valid_q[0]) begin
      if (select_head.misc) begin
        result_valid = misc_v && misc_fmt == select_head.dw;
        result = misc_r;
        flags = misc_f;
      end else begin
        result_valid = fma_v[select_head.dw];
        result = fd_result;
        flags = fd_flags | {wide_nv_q[riscv_pkg::FpPipeDepth-1], 4'b0};
      end
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= result_valid;
    o_result <= result;
    o_flags  <= flags;
  end

`ifndef SYNTHESIS
  logic sim_reset_seen_q = 1'b0;
  logic ready_next_q, reset_edge_q;
  logic [8:0] controls_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) sim_reset_seen_q <= 1'b1;
    ready_next_q <= o_ready_next;
    reset_edge_q <= i_rst;
    controls_q   <= {i_kind, i_aw, i_bw, i_dw};
    if (sim_reset_seen_q && !i_rst && !reset_edge_q && controls_q == {i_kind, i_aw, i_bw, i_dw})
      assert (o_ready == ready_next_q);
    if (sim_reset_seen_q && !i_rst) begin
      if (accept) assert (entry_kind_q == 3'd0 || entry_kind_q == 3'd1);
      if (accept && EXECUTOR_ONLY && widening)
        assert (entry_bw_q + 2'd1 == entry_dw_q && entry_dw_q >= 2'd2 &&
                (entry_aw_q == entry_bw_q || entry_aw_q == entry_dw_q));
      if (accept && accept_depth != 0 && accept_depth < 5'(MetaDepth))
        assert (!select_valid_q[$clog2(MetaDepth)'(accept_depth)]);
      if (select_valid_q[0]) assert (result_valid);
      assert ($onehot0({wide_valid_q[1], accept && entry_kind_q == 3'd0 && !widening}));
    end
  end
`endif
endmodule
