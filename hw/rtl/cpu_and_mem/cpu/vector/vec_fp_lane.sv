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

// Committed FP elements with registered result ownership. Width codes are
// log2(bytes). Arithmetic and conversions accept one element per cycle. The
// caller orders fixed-latency returns using o_latency; iterative operations
// remain exclusive. Latency counts from input sampling to return consumption.
// An input register separates operand selection from the arithmetic units.
// Divide and reciprocal estimates reserve it while an accepted element enters
// the iterative unit.
// kind: 0 FMA, 1 miscellaneous, 2 divide/sqrt, 3 FP-to-integer,
// 4 integer-to-FP, 5 FP-to-FP, 6 reciprocal estimate, 7 BF16 conversion.
// FP16 and FP32 widening arithmetic converts each narrow operand exactly before launching the wider FMA.
// VectorZvfh enables half arithmetic, estimates and integer conversion.
// FP16/FP32 conversions (Zvfhmin) are always present. FP32 and FP64 arithmetic share the scalar F/D pipeline;
// FP16 retains its separate arithmetic pipeline. o_ready_next is o_ready
// after this edge for the same i_kind, i_aw, i_bw and i_dw, unless it is a
// reset edge.
module vec_fp_lane #(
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
    input logic i_signed,
    i_neg_prod,
    i_neg_add,
    input logic [63:0] i_a,
    i_b,
    i_c,
    output logic o_pmu_normalize,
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
  logic entry_signed_q, entry_neg_prod_q, entry_neg_add_q;
  logic [63:0] entry_a_q, entry_b_q, entry_c_q;
  // Keep operand selection and instruction decode ahead of each unit's enables.
  // An iterative unit reserves this input stage until the accepted element enters it.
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
      entry_signed_q <= i_signed;
      entry_neg_prod_q <= i_neg_prod;
      entry_neg_add_q <= i_neg_add;
      entry_a_q <= i_a;
      entry_b_q <= i_b;
      entry_c_q <= i_c;
    end
  end

  logic accept, widening;
  logic [2:0] kind_q;
  logic [1:0] aw_q, dw_q;
  localparam int MetaDepth = riscv_pkg::FpPipeDepth + 9 > 15 ? riscv_pkg::FpPipeDepth + 9 : 15;
  typedef struct packed {
    logic [2:0] kind;
    logic [1:0] aw,   dw;
  } result_meta_t;
  // read_verilog cannot select members of struct array elements, so entries
  // are plain vectors and the head is read through the struct type.
  result_meta_t select_head;
  logic [$bits(select_head)-1:0] select_q[MetaDepth];
  logic [MetaDepth-1:0] select_valid_q;
  logic [4:0] accept_depth;
  logic [2:0] result_kind;
  logic [1:0] result_aw, result_dw;

  function automatic logic [4:0] unit_depth(input logic [2:0] kind, input logic [1:0] aw,
                                            input logic [1:0] bw, input logic [1:0] dw);
    case (kind)
      0:
      unit_depth = aw != dw || bw != dw ? 5'(riscv_pkg::FpPipeDepth + 9) :
          dw == 1 ? 5'd15 : 5'(riscv_pkg::FpPipeDepth);
      1: unit_depth = 5'd2;
      3: unit_depth = 5'd6;
      4: unit_depth = 5'd8;
      5: unit_depth = 5'd9;
      7: unit_depth = riscv_pkg::VectorZvfbfmin ? 5'd7 : 5'd0;
      default: unit_depth = '0;
    endcase
  endfunction
  assign accept_depth = unit_depth(entry_kind_q, entry_aw_q, entry_bw_q, entry_dw_q);
  assign o_latency = i_kind == 2 || i_kind == 6 ? 5'd0 : unit_depth(
      i_kind, i_aw, i_bw, i_dw
  ) + 5'd2;
  assign select_head = select_q[0];
  assign result_kind = select_valid_q[0] ? select_head.kind : kind_q;
  assign result_aw = select_valid_q[0] ? select_head.aw : aw_q;
  assign result_dw = select_valid_q[0] ? select_head.dw : dw_q;

  // Reserve only selector bits. Returned operands retain the existing unit mux
  // and output register; internal widening conversions have no external slot.
  always_ff @(posedge i_clk) begin
    if (i_rst) select_valid_q <= '0;
    else begin
      select_valid_q <= {1'b0, select_valid_q[MetaDepth-1:1]};
      if (accept && accept_depth != 0)
        select_valid_q[$clog2(MetaDepth)'(accept_depth-1'b1)] <= 1'b1;
    end
    for (int k = 0; k < MetaDepth - 1; k++) select_q[k] <= select_q[k+1];
    if (accept && accept_depth != 0)
      select_q[$clog2(MetaDepth)'(accept_depth-1'b1)] <= {entry_kind_q, entry_aw_q, entry_dw_q};
  end
  logic [8:0] wide_valid_q;
  logic [63:0] wide_a_q[9], wide_c_q[9];
  logic [1:0] wide_aw_q[9], wide_dw_q[9];
  // Whether each stage's a and b operands are narrow (converted), compared
  // when they enter the pipeline so the FMA input selection reads registers.
  logic [8:0] wide_a_narrow_q;
  logic [3:0] wide_op_q[9];
  logic [2:0] wide_rm_q[9];
  logic [1:0] wide_neg_q[9];
  logic fma_start;
  logic [1:0] fma_dw;
  logic [3:0] fma_op;
  logic [2:0] fma_rm;
  logic fma_neg_prod, fma_neg_add;
  logic [63:0] fma_a, fma_b, fma_c;
  logic [3:0][3:0][4:0] f2f_f;
  logic b_nv;
  logic [riscv_pkg::FpPipeDepth-1:0] wide_nv_q;
  logic [3:0] div_ready, estimate_ready, div_ready_next, estimate_ready_next;
  logic [3:0][63:0] widen_b_result;
  logic [3:0][ 4:0] widen_b_flags;
  assign accept = entry_valid_q;
  assign widening = entry_kind_q == 0 && (entry_aw_q != entry_dw_q || entry_bw_q != entry_dw_q);
  assign o_ready = i_kind == 2 ? div_ready[i_dw] && !entry_valid_q :
      i_kind == 6 ? estimate_ready[i_dw] && !entry_valid_q :
      !(i_kind == 0 && i_aw == i_dw && i_bw == i_dw && wide_valid_q[7]);
  // The same choice from the input register and the units after this edge.
  logic entry_next;
  assign entry_next = i_valid && o_ready;
  assign o_ready_next = i_kind == 2 ? div_ready_next[i_dw] && !entry_next :
      i_kind == 6 ? estimate_ready_next[i_dw] && !entry_next :
      !(i_kind == 0 && i_aw == i_dw && i_bw == i_dw && wide_valid_q[6]);
  assign widen_b_result[0] = '0;
  assign widen_b_result[1] = '0;
  assign widen_b_flags[0] = '0;
  assign widen_b_flags[1] = '0;

  // Both narrow operands widen in parallel. The addend and any already-wide
  // operand (B only in the general lane) follow the same nine-register path as vec_f2f, including stage 0.
  for (genvar d = 2; d <= 3; d++) begin : g_widen_b
    localparam int SW = 8 << (d - 1);
    localparam int DW = 8 << d;
    localparam int SE = d == 2 ? 5 : 8;
    localparam int DE = d == 2 ? 8 : 11;
    logic [DW-1:0] result;
    vec_f2f #(
        .SEXP (SE),
        .SFRAC(SW - SE - 1),
        .DEXP (DE),
        .DFRAC(DW - DE - 1)
    ) u_convert (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(accept && widening && entry_bw_q != entry_dw_q && entry_dw_q == d[1:0]),
        .i_rm(3'd0),
        .i_a(entry_b_q[SW-1:0]),
        .o_valid(),
        .o_result(result),
        .o_flags(widen_b_flags[d])
    );
    assign widen_b_result[d] = 64'(result);
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) wide_valid_q <= '0;
    else wide_valid_q <= {wide_valid_q[7:0], accept && widening};
    if (accept) begin
      kind_q <= entry_kind_q;
      aw_q   <= entry_aw_q;
      dw_q   <= entry_dw_q;
    end
    wide_a_q[0] <= entry_a_q;
    wide_c_q[0] <= entry_c_q;
    wide_aw_q[0] <= entry_aw_q;
    wide_dw_q[0] <= entry_dw_q;
    wide_a_narrow_q <= {wide_a_narrow_q[7:0], entry_aw_q != entry_dw_q};
    wide_op_q[0] <= entry_op_q;
    wide_rm_q[0] <= entry_rm_q;
    wide_neg_q[0] <= {entry_neg_prod_q, entry_neg_add_q};
    for (int k = 1; k < 9; k++) begin
      wide_a_q[k]   <= wide_a_q[k-1];
      wide_c_q[k]   <= wide_c_q[k-1];
      wide_aw_q[k]  <= wide_aw_q[k-1];
      wide_dw_q[k]  <= wide_dw_q[k-1];
      wide_op_q[k]  <= wide_op_q[k-1];
      wide_rm_q[k]  <= wide_rm_q[k-1];
      wide_neg_q[k] <= wide_neg_q[k-1];
    end
    // Only signaling-NaN invalid can arise in an exact conversion. Delay it
    // from the F/D launch to the matching result, before the output register.
    if (i_rst) wide_nv_q <= '0;
    else
      wide_nv_q <= {
        wide_nv_q[riscv_pkg::FpPipeDepth-2:0],
        wide_valid_q[8] && (b_nv || (wide_a_narrow_q[8] && f2f_f[wide_aw_q[8]][wide_dw_q[8]][4]))
      };
  end

  logic [1:0] cv_sw, cv_dw;
  logic [63:0] cv_a;
  logic [2:0] cv_rm;
  logic cv_start;
  assign cv_sw = entry_aw_q;
  assign cv_dw = entry_dw_q;
  assign cv_a = entry_a_q;
  assign cv_rm = entry_kind_q == 5 ? entry_rm_q : 3'd0;
  assign cv_start = accept && (entry_kind_q == 5 || (widening && entry_aw_q != entry_dw_q));

  logic [3:0] fma_v;
  logic [3:0][63:0] fma_r;
  logic [3:0][4:0] fma_f;
  logic [3:0][3:0] f2f_v;
  logic [3:0][3:0][63:0] f2f_r;
  assign fma_v[0] = 1'b0;
  assign fma_r[0] = '0;
  assign fma_f[0] = '0;
  logic fd_valid, fd_double;
  logic [63:0] fd_result;
  logic [ 4:0] fd_flags;
  vec_fd_fma u_fd_fma (
      .i_clk(i_clk),
      .i_rst(i_rst),
      .i_valid(fma_start && fma_dw >= 2),
      .i_double(fma_dw == 3),
      .i_op(fma_op[1:0]),
      .i_neg_prod(fma_neg_prod),
      .i_neg_add(fma_neg_add),
      .i_rm(fma_rm),
      .i_a(fma_a),
      .i_b(fma_b),
      .i_c(fma_op[1:0] == 2 ? fma_b : fma_c),
      .o_valid(fd_valid),
      .o_double(fd_double),
      .o_result(fd_result),
      .o_flags(fd_flags)
  );
  for (genvar w = 1; w <= 3; w++) begin : g_format
    if (w > 1 || riscv_pkg::VectorZvfh) begin : g_units
      localparam int W = 8 << w;
      localparam int E = w == 1 ? 5 : w == 2 ? 8 : 11;
      localparam int F = W - E - 1;
      if (w == 1) begin : g_half_fma
        logic [W-1:0] fr;
        vec_fma #(
            .EXP (E),
            .FRAC(F)
        ) u_fma (
            .i_clk(i_clk),
            .i_rst(i_rst),
            .i_valid(fma_start && fma_dw == w[1:0]),
            .i_op(fma_op[1:0]),
            .i_neg_prod(fma_neg_prod),
            .i_neg_add(fma_neg_add),
            .i_rm(fma_rm),
            .i_a(fma_a[W-1:0]),
            .i_b(fma_b[W-1:0]),
            .i_c(fma_op[1:0] == 2 ? fma_b[W-1:0] : fma_c[W-1:0]),
            .o_valid(fma_v[w]),
            .o_result(fr),
            .o_flags(fma_f[w])
        );
        assign fma_r[w] = 64'(fr);
      end else begin : g_shared_fd
        assign fma_v[w] = fd_valid && (fd_double == (w == 3));
        assign fma_r[w] = fd_result;
        assign fma_f[w] = fd_flags | {wide_nv_q[riscv_pkg::FpPipeDepth-1], 4'b0};
      end
    end else begin : g_no_units
      assign fma_v[w] = 1'b0;
      assign fma_r[w] = '0;
      assign fma_f[w] = '0;
    end
  end

  function automatic logic enabled(input logic [1:0] fmt);
    enabled = fmt >= 2 || (fmt == 1 && riscv_pkg::VectorZvfh);
  endfunction
  wire adjacent = entry_aw_q == entry_dw_q ||
      (entry_aw_q > entry_dw_q ? entry_aw_q - entry_dw_q : entry_dw_q - entry_aw_q) == 2'd1;
  localparam logic [3:0] FormatMask = {2'b11, riscv_pkg::VectorZvfh, 1'b0};

  logic misc_v;
  logic [63:0] misc_r;
  logic [4:0] misc_f;
  logic [1:0] misc_fmt;
  vec_fp_misc_multi u_misc (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 1 && enabled(entry_dw_q)),
      .i_fmt(entry_dw_q),
      .i_a(entry_a_q),
      .i_b(entry_b_q),
      .i_op(entry_op_q),
      .o_valid(misc_v),
      .o_fmt(misc_fmt),
      .o_result(misc_r),
      .o_flags(misc_f)
  );

  logic div_v;
  logic [63:0] div_r;
  logic [4:0] div_f;
  logic [1:0] div_fmt;
  logic [3:0] div_idle, div_next;
  assign div_ready = div_idle & FormatMask;
  assign div_ready_next = div_next & FormatMask;
  vec_fdivsqrt_multi u_div (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 2 && enabled(entry_dw_q)),
      .i_fmt(entry_dw_q),
      .i_a(entry_a_q),
      .i_b(entry_b_q),
      .i_sqrt(entry_op_q[0]),
      .o_ready(div_idle),
      .o_ready_next(div_next),
      .i_rm(entry_rm_q),
      .o_valid(div_v),
      .o_fmt(div_fmt),
      .o_result(div_r),
      .o_flags(div_f)
  );

  logic f2i_v;
  logic [63:0] f2i_r;
  logic [4:0] f2i_f;
  logic [1:0] f2i_fmt;
  logic [1:0] f2i_iw;
  vec_f2i_multi u_f2i (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 3 && enabled(entry_aw_q) && adjacent),
      .i_fmt(entry_aw_q),
      .i_a(entry_a_q),
      .i_signed(entry_signed_q),
      .i_iw(entry_dw_q),
      .o_iw(f2i_iw),
      .i_rm(entry_rm_q),
      .o_valid(f2i_v),
      .o_fmt(f2i_fmt),
      .o_result(f2i_r),
      .o_flags(f2i_f)
  );

  logic i2f_v;
  logic [63:0] i2f_r;
  logic [4:0] i2f_f;
  logic [1:0] i2f_fmt;
  logic [1:0] i2f_iw;
  vec_i2f_multi u_i2f (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 4 && enabled(entry_dw_q) && adjacent),
      .i_fmt(entry_dw_q),
      .i_a(entry_a_q),
      .i_signed(entry_signed_q),
      .i_iw(entry_aw_q),
      .o_iw(i2f_iw),
      .i_rm(entry_rm_q),
      .o_valid(i2f_v),
      .o_fmt(i2f_fmt),
      .o_result(i2f_r),
      .o_flags(i2f_f)
  );

  logic estimate_v;
  logic [63:0] estimate_r;
  logic [4:0] estimate_f;
  logic [1:0] estimate_fmt;
  logic [3:0] estimate_idle, estimate_next;
  assign estimate_ready = estimate_idle & FormatMask;
  assign estimate_ready_next = estimate_next & FormatMask;
  vec_fp_estimate_multi u_estimate (
      .i_clk,
      .i_rst,
      .i_valid(accept && entry_kind_q == 6 && enabled(entry_dw_q)),
      .i_fmt(entry_dw_q),
      .i_a(entry_a_q),
      .i_rsqrt(entry_op_q[0]),
      .o_pmu_normalize(o_pmu_normalize),
      .o_ready(estimate_idle),
      .o_ready_next(estimate_next),
      .i_rm(entry_rm_q),
      .o_valid(estimate_v),
      .o_fmt(estimate_fmt),
      .o_result(estimate_r),
      .o_flags(estimate_f)
  );

  for (genvar s = 0; s <= 3; s++) begin : g_source
    for (genvar d = 0; d <= 3; d++) begin : g_dest
      localparam int SW = 8 << s;
      localparam int DW = 8 << d;
      localparam int SE = s == 1 ? 5 : s == 2 ? 8 : 11;
      localparam int DE = d == 1 ? 5 : d == 2 ? 8 : 11;
      if (s >= 1 && d >= 1 && (d == s + 1 || s == d + 1)) begin : g_f2f
        logic [DW-1:0] result;
        vec_f2f #(
            .SEXP (SE),
            .SFRAC(SW - SE - 1),
            .DEXP (DE),
            .DFRAC(DW - DE - 1)
        ) u_convert (
            .i_clk(i_clk),
            .i_rst(i_rst),
            .i_valid(cv_start && cv_sw == s[1:0] && cv_dw == d[1:0]),
            .i_rm(cv_rm),
            .i_a(cv_a[SW-1:0]),
            .o_valid(f2f_v[s][d]),
            .o_result(result),
            .o_flags(f2f_f[s][d])
        );
        assign f2f_r[s][d] = 64'(result);
      end else begin : g_no_f2f
        assign f2f_v[s][d] = 1'b0;
        assign f2f_r[s][d] = '0;
        assign f2f_f[s][d] = '0;
      end
    end
  end
  assign fma_start = wide_valid_q[8] || (accept && entry_kind_q == 0 && !widening);
  assign fma_dw = wide_valid_q[8] ? wide_dw_q[8] : entry_dw_q;
  assign fma_op = wide_valid_q[8] ? wide_op_q[8] : entry_op_q;
  assign fma_rm = wide_valid_q[8] ? wide_rm_q[8] : entry_rm_q;
  assign fma_neg_prod = wide_valid_q[8] ? wide_neg_q[8][1] : entry_neg_prod_q;
  assign fma_neg_add = wide_valid_q[8] ? wide_neg_q[8][0] : entry_neg_add_q;
  assign fma_a = !wide_valid_q[8] ? entry_a_q : !wide_a_narrow_q[8] ?
      wide_a_q[8] : f2f_r[wide_aw_q[8]][wide_dw_q[8]];
  if (EXECUTOR_ONLY) begin : g_narrow_b
    assign fma_b = wide_valid_q[8] ? widen_b_result[wide_dw_q[8]] : entry_b_q;
    assign b_nv  = widen_b_flags[wide_dw_q[8]][4];
  end else begin : g_general_b
    logic [63:0] wide_b_q [9];
    logic [ 8:0] narrow_q;
    always_ff @(posedge i_clk) begin
      narrow_q <= {narrow_q[7:0], entry_bw_q != entry_dw_q};
      wide_b_q[0] <= entry_b_q;
      for (int k = 1; k < 9; k++) wide_b_q[k] <= wide_b_q[k-1];
    end
    assign fma_b = !wide_valid_q[8] ? entry_b_q :
        narrow_q[8] ? widen_b_result[wide_dw_q[8]] : wide_b_q[8];
    assign b_nv = narrow_q[8] && widen_b_flags[wide_dw_q[8]][4];
  end
  assign fma_c = wide_valid_q[8] ? wide_c_q[8] : entry_c_q;

  logic bf_valid;
  logic [31:0] bf_result;
  logic [4:0] bf_flags;
  if (riscv_pkg::VectorZvfbfmin) begin : g_bf16
    bf16_convert u_convert (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(accept && entry_kind_q == 7),
        .i_narrow(entry_op_q[0]),
        .i_rm(entry_rm_q),
        .i_data(entry_a_q[31:0]),
        .o_valid(bf_valid),
        .o_result(bf_result),
        .o_flags(bf_flags)
    );
  end else begin : g_no_bf16
    assign bf_valid  = 1'b0;
    assign bf_result = '0;
    assign bf_flags  = '0;
  end

  logic result_valid;
  logic [63:0] result;
  logic [4:0] flags;
  always_comb begin
    result_valid = 1'b0;
    result = '0;
    flags = '0;
    case (result_kind)
      0: begin
        result_valid = fma_v[result_dw];
        result = fma_r[result_dw];
        flags = fma_f[result_dw];
      end
      1: begin
        result_valid = misc_v && misc_fmt == result_dw;
        result = misc_r;
        flags = misc_f;
      end
      2: begin
        result_valid = div_v && div_fmt == result_dw;
        result = div_r;
        flags = div_f;
      end
      3: begin
        result_valid = f2i_v && f2i_fmt == result_aw && f2i_iw == result_dw;
        result = f2i_r;
        flags = f2i_f;
      end
      4: begin
        result_valid = i2f_v && i2f_fmt == result_dw && i2f_iw == result_aw;
        result = i2f_r;
        flags = i2f_f;
      end
      5: begin
        result_valid = f2f_v[result_aw][result_dw];
        result = f2f_r[result_aw][result_dw];
        flags = f2f_f[result_aw][result_dw];
      end
      6: begin
        result_valid = estimate_v && estimate_fmt == result_dw;
        result = estimate_r;
        flags = estimate_f;
      end
      7: begin
        result_valid = bf_valid;
        result = {32'd0, bf_result};
        flags = bf_flags;
      end
      default: ;
    endcase
    if (!select_valid_q[0] && result_kind != 2 && result_kind != 6) result_valid = 1'b0;
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= result_valid;
    o_result <= result;
    o_flags  <= flags;
  end
`ifndef SYNTHESIS
  // Checks start at the first reset: registers are arbitrary before it in
  // random-start simulation. o_ready_next predicts o_ready after a non-reset
  // edge when the operation controls hold.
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
      if (accept && EXECUTOR_ONLY && widening)
        assert (entry_bw_q + 2'd1 == entry_dw_q && entry_dw_q >= 2 &&
                (entry_aw_q == entry_bw_q || entry_aw_q == entry_dw_q));
      if (accept) assert (&div_idle[3:1] && &estimate_idle[3:1]);
    end
  end
  always_ff @(posedge i_clk) begin
    if (sim_reset_seen_q && !i_rst) begin
      if (accept && accept_depth != 0 && accept_depth < 5'(MetaDepth))
        assert (!select_valid_q[$clog2(MetaDepth)'(accept_depth)]);
      if (select_valid_q[0]) assert (result_valid);
      assert (!(wide_valid_q[8] && accept && entry_kind_q == 0 && !widening));
    end
  end
`endif
endmodule
