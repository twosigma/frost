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

// Committed FP elements of one instruction. Width codes are log2(bytes).
// Arithmetic and conversions accept one element per cycle. The
// caller keeps the operation class and widths fixed until all results drain.
// Divide and reciprocal estimates retain their iterative acceptance interval.
// kind: 0 FMA, 1 miscellaneous, 2 divide/sqrt, 3 FP-to-integer,
// 4 integer-to-FP, 5 FP-to-FP, 6 reciprocal estimate. Widening arithmetic
// converts each narrow operand exactly before launching the wider FMA.
// The FP16 arithmetic, estimate and FP16/integer conversion instances exist
// only with riscv_pkg::VectorZvfh; the FP16/FP32 conversions (Zvfhmin)
// always do.
module vec_fp_lane (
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
    output logic o_ready,
    o_valid,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [2:0] kind_q;
  logic [1:0] aw_q, dw_q;
  logic accept, widening;
  logic [8:0] wide_valid_q;
  logic [63:0] wide_a_q[9], wide_b_q[9], wide_c_q[9];
  logic [1:0] wide_aw_q[9], wide_bw_q[9], wide_dw_q[9];
  logic [3:0] wide_op_q[9];
  logic [2:0] wide_rm_q[9];
  logic [1:0] wide_neg_q[9];
  logic fma_start;
  logic [1:0] fma_dw;
  logic [3:0] fma_op;
  logic [2:0] fma_rm;
  logic fma_neg_prod, fma_neg_add;
  logic [63:0] fma_a, fma_b, fma_c;
  logic [4:0] fma_input_flags;
  logic [4:0] fma_extra_flags_q[15];
  logic [3:0] div_ready, estimate_ready;
  logic [3:0][63:0] widen_b_result;
  logic [3:0][ 4:0] widen_b_flags;
  assign accept = i_valid && o_ready;
  assign widening = i_kind == 0 && (i_aw != i_dw || i_bw != i_dw);
  assign o_ready = i_kind == 2 ? div_ready[i_dw] : i_kind == 6 ? estimate_ready[i_dw] : 1'b1;
  assign div_ready[0] = 1'b0;
  assign estimate_ready[0] = 1'b0;
  assign widen_b_result[0] = '0;
  assign widen_b_result[1] = '0;
  assign widen_b_flags[0] = '0;
  assign widen_b_flags[1] = '0;

  // Both narrow operands widen in parallel. The addend and any already-wide
  // operand follow the same nine-register path as vec_f2f, including stage 0.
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
        .i_valid(accept && widening && i_bw != i_dw && i_dw == 2'(d)),
        .i_rm(3'd0),
        .i_a(i_b[SW-1:0]),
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
      kind_q <= i_kind;
      aw_q   <= i_aw;
      dw_q   <= i_dw;
    end
    wide_a_q[0]   <= i_a;
    wide_b_q[0]   <= i_b;
    wide_c_q[0]   <= i_c;
    wide_aw_q[0]  <= i_aw;
    wide_bw_q[0]  <= i_bw;
    wide_dw_q[0]  <= i_dw;
    wide_op_q[0]  <= i_op;
    wide_rm_q[0]  <= i_rm;
    wide_neg_q[0] <= {i_neg_prod, i_neg_add};
    for (int k = 1; k < 9; k++) begin
      wide_a_q[k]   <= wide_a_q[k-1];
      wide_b_q[k]   <= wide_b_q[k-1];
      wide_c_q[k]   <= wide_c_q[k-1];
      wide_aw_q[k]  <= wide_aw_q[k-1];
      wide_bw_q[k]  <= wide_bw_q[k-1];
      wide_dw_q[k]  <= wide_dw_q[k-1];
      wide_op_q[k]  <= wide_op_q[k-1];
      wide_rm_q[k]  <= wide_rm_q[k-1];
      wide_neg_q[k] <= wide_neg_q[k-1];
    end
    fma_extra_flags_q[0] <= fma_input_flags;
    for (int k = 1; k < 15; k++) fma_extra_flags_q[k] <= fma_extra_flags_q[k-1];
  end

  logic [1:0] cv_sw, cv_dw;
  logic [63:0] cv_a;
  logic [2:0] cv_rm;
  logic cv_start;
  assign cv_sw = i_aw;
  assign cv_dw = i_dw;
  assign cv_a = i_a;
  assign cv_rm = i_kind == 5 ? i_rm : 3'd0;
  assign cv_start = accept && (i_kind == 5 || (widening && i_aw != i_dw));

  logic [3:0] fma_v, misc_v, div_v, estimate_v;
  logic [3:0][63:0] fma_r, misc_r, div_r, estimate_r;
  logic [3:0][4:0] fma_f, misc_f, div_f, estimate_f;
  assign fma_v[0] = 1'b0;
  assign misc_v[0] = 1'b0;
  assign div_v[0] = 1'b0;
  assign estimate_v[0] = 1'b0;
  assign fma_r[0] = '0;
  assign misc_r[0] = '0;
  assign div_r[0] = '0;
  assign estimate_r[0] = '0;
  assign fma_f[0] = '0;
  assign misc_f[0] = '0;
  assign div_f[0] = '0;
  assign estimate_f[0] = '0;
  for (genvar w = 1; w <= 3; w++) begin : g_format
    if (w > 1 || riscv_pkg::VectorZvfh) begin : g_units
      localparam int W = 8 << w;
      localparam int E = w == 1 ? 5 : w == 2 ? 8 : 11;
      localparam int F = W - E - 1;
      logic [W-1:0] fr, mr, dr, er;
      vec_fma #(
          .EXP (E),
          .FRAC(F)
      ) u_fma (
          .i_clk(i_clk),
          .i_rst(i_rst),
          .i_valid(fma_start && fma_dw == 2'(w)),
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
      vec_fp_misc #(
          .EXP (E),
          .FRAC(F)
      ) u_misc (
          .i_clk(i_clk),
          .i_rst(i_rst),
          .i_valid(accept && i_kind == 1 && i_dw == 2'(w)),
          .i_op(i_op),
          .i_a(i_a[W-1:0]),
          .i_b(i_b[W-1:0]),
          .o_valid(misc_v[w]),
          .o_result(mr),
          .o_flags(misc_f[w])
      );
      vec_fdivsqrt #(
          .EXP (E),
          .FRAC(F)
      ) u_div (
          .i_clk(i_clk),
          .i_rst(i_rst),
          .i_valid(accept && i_kind == 2 && i_dw == 2'(w)),
          .o_ready(div_ready[w]),
          .i_sqrt(i_op[0]),
          .i_rm(i_rm),
          .i_a(i_a[W-1:0]),
          .i_b(i_b[W-1:0]),
          .o_valid(div_v[w]),
          .o_result(dr),
          .o_flags(div_f[w])
      );
      vec_fp_estimate #(
          .EXP (E),
          .FRAC(F)
      ) u_estimate (
          .i_clk(i_clk),
          .i_rst(i_rst),
          .i_valid(accept && i_kind == 6 && i_dw == 2'(w)),
          .o_ready(estimate_ready[w]),
          .i_rsqrt(i_op[0]),
          .i_rm(i_rm),
          .i_a(i_a[W-1:0]),
          .o_valid(estimate_v[w]),
          .o_result(er),
          .o_flags(estimate_f[w])
      );
      assign fma_r[w] = 64'(fr);
      assign misc_r[w] = 64'(mr);
      assign div_r[w] = 64'(dr);
      assign estimate_r[w] = 64'(er);
    end else begin : g_no_units
      assign div_ready[w] = 1'b0;
      assign estimate_ready[w] = 1'b0;
      assign fma_v[w] = 1'b0;
      assign misc_v[w] = 1'b0;
      assign div_v[w] = 1'b0;
      assign estimate_v[w] = 1'b0;
      assign fma_r[w] = '0;
      assign misc_r[w] = '0;
      assign div_r[w] = '0;
      assign estimate_r[w] = '0;
      assign fma_f[w] = '0;
      assign misc_f[w] = '0;
      assign div_f[w] = '0;
      assign estimate_f[w] = '0;
    end
  end

  logic [3:0][3:0] f2i_v, i2f_v, f2f_v;
  logic [3:0][3:0][63:0] f2i_r, i2f_r, f2f_r;
  logic [3:0][3:0][4:0] f2i_f, i2f_f, f2f_f;
  for (genvar s = 0; s <= 3; s++) begin : g_source
    for (genvar d = 0; d <= 3; d++) begin : g_dest
      localparam int SW = 8 << s;
      localparam int DW = 8 << d;
      localparam int SE = s == 1 ? 5 : s == 2 ? 8 : 11;
      localparam int DE = d == 1 ? 5 : d == 2 ? 8 : 11;
      if (s >= 1 && d >= s - 1 && d <= s + 1 && (s > 1 || riscv_pkg::VectorZvfh)) begin : g_f2i
        logic [DW-1:0] result;
        vec_f2i #(
            .EXP (SE),
            .FRAC(SW - SE - 1),
            .IW  (DW)
        ) u_convert (
            .i_clk(i_clk),
            .i_rst(i_rst),
            .i_valid(accept && i_kind == 3 && i_aw == 2'(s) && i_dw == 2'(d)),
            .i_signed(i_signed),
            .i_rm(i_rm),
            .i_a(i_a[SW-1:0]),
            .o_valid(f2i_v[s][d]),
            .o_result(result),
            .o_flags(f2i_f[s][d])
        );
        assign f2i_r[s][d] = 64'(result);
      end else begin : g_no_f2i
        assign f2i_v[s][d] = 1'b0;
        assign f2i_r[s][d] = '0;
        assign f2i_f[s][d] = '0;
      end
      if (d >= 1 && s >= d - 1 && s <= d + 1 && (d > 1 || riscv_pkg::VectorZvfh)) begin : g_i2f
        logic [DW-1:0] result;
        vec_i2f #(
            .IW  (SW),
            .EXP (DE),
            .FRAC(DW - DE - 1)
        ) u_convert (
            .i_clk(i_clk),
            .i_rst(i_rst),
            .i_valid(accept && i_kind == 4 && i_aw == 2'(s) && i_dw == 2'(d)),
            .i_signed(i_signed),
            .i_rm(i_rm),
            .i_a(i_a[SW-1:0]),
            .o_valid(i2f_v[s][d]),
            .o_result(result),
            .o_flags(i2f_f[s][d])
        );
        assign i2f_r[s][d] = 64'(result);
      end else begin : g_no_i2f
        assign i2f_v[s][d] = 1'b0;
        assign i2f_r[s][d] = '0;
        assign i2f_f[s][d] = '0;
      end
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
            .i_valid(cv_start && cv_sw == 2'(s) && cv_dw == 2'(d)),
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
  assign fma_start = wide_valid_q[8] || (accept && i_kind == 0 && !widening);
  assign fma_dw = wide_valid_q[8] ? wide_dw_q[8] : i_dw;
  assign fma_op = wide_valid_q[8] ? wide_op_q[8] : i_op;
  assign fma_rm = wide_valid_q[8] ? wide_rm_q[8] : i_rm;
  assign {fma_neg_prod, fma_neg_add} = wide_valid_q[8] ? wide_neg_q[8] : {i_neg_prod, i_neg_add};
  assign fma_a = !wide_valid_q[8] ? i_a : wide_aw_q[8] == wide_dw_q[8] ?
      wide_a_q[8] : f2f_r[wide_aw_q[8]][wide_dw_q[8]];
  assign fma_b = !wide_valid_q[8] ? i_b : wide_bw_q[8] == wide_dw_q[8] ?
      wide_b_q[8] : widen_b_result[wide_dw_q[8]];
  assign fma_c = wide_valid_q[8] ? wide_c_q[8] : i_c;
  assign fma_input_flags = !wide_valid_q[8] ? 5'b0 :
      (wide_aw_q[8] == wide_dw_q[8] ? 5'b0 : f2f_f[wide_aw_q[8]][wide_dw_q[8]]) |
      (wide_bw_q[8] == wide_dw_q[8] ? 5'b0 : widen_b_flags[wide_dw_q[8]]);

  logic result_valid;
  logic [63:0] result;
  logic [4:0] flags;
  always_comb begin
    result_valid = 1'b0;
    result = '0;
    flags = '0;
    case (kind_q)
      0: begin
        result_valid = fma_v[dw_q];
        result = fma_r[dw_q];
        flags = fma_f[dw_q] | fma_extra_flags_q[14];
      end
      1: begin
        result_valid = misc_v[dw_q];
        result = misc_r[dw_q];
        flags = misc_f[dw_q];
      end
      2: begin
        result_valid = div_v[dw_q];
        result = div_r[dw_q];
        flags = div_f[dw_q];
      end
      3: begin
        result_valid = f2i_v[aw_q][dw_q];
        result = f2i_r[aw_q][dw_q];
        flags = f2i_f[aw_q][dw_q];
      end
      4: begin
        result_valid = i2f_v[aw_q][dw_q];
        result = i2f_r[aw_q][dw_q];
        flags = i2f_f[aw_q][dw_q];
      end
      5: begin
        result_valid = f2f_v[aw_q][dw_q];
        result = f2f_r[aw_q][dw_q];
        flags = f2f_f[aw_q][dw_q];
      end
      6: begin
        result_valid = estimate_v[dw_q];
        result = estimate_r[dw_q];
        flags = estimate_f[dw_q];
      end
      default: ;
    endcase
  end
  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= result_valid;
    o_result <= result;
    o_flags  <= flags;
  end
endmodule
