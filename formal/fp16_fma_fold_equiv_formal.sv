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

// The registers of one stage, compared one by one. CHECK is assume or assert.
`define FMA_R1(CHECK, GOLD, DUT) \
  CHECK (GOLD.r1_a == DUT.r1_a); \
  CHECK (GOLD.r1_b == DUT.r1_b); \
  CHECK (GOLD.r1_c == DUT.r1_c); \
  CHECK (GOLD.r1_d == DUT.r1_d); \
  CHECK (GOLD.r1_mul == DUT.r1_mul); \
  CHECK (GOLD.r1_neg_prod == DUT.r1_neg_prod); \
  CHECK (GOLD.r1_neg_c == DUT.r1_neg_c); \
  CHECK (GOLD.r1_rm == DUT.r1_rm); \
  CHECK (GOLD.r1_ma == DUT.r1_ma); \
  CHECK (GOLD.r1_mb == DUT.r1_mb);
`define FMA_R2(CHECK, GOLD, DUT) \
  CHECK (GOLD.r2_t00 == DUT.r2_t00); \
  CHECK (GOLD.r2_t01 == DUT.r2_t01); \
  CHECK (GOLD.r2_t10 == DUT.r2_t10); \
  CHECK (GOLD.r2_t11 == DUT.r2_t11); \
  CHECK (GOLD.r2_mc == DUT.r2_mc); \
  CHECK (GOLD.r2_mc_tz == DUT.r2_mc_tz); \
  CHECK (GOLD.r2_shamt == DUT.r2_shamt); \
  CHECK (GOLD.r2_bt == DUT.r2_bt); \
  CHECK (GOLD.r2_d == DUT.r2_d); \
  CHECK (GOLD.r2_sp == DUT.r2_sp); \
  CHECK (GOLD.r2_sc == DUT.r2_sc); \
  CHECK (GOLD.r2_sub == DUT.r2_sub); \
  CHECK (GOLD.r2_prod_zero == DUT.r2_prod_zero); \
  CHECK (GOLD.r2_c_zero == DUT.r2_c_zero); \
  CHECK (GOLD.r2_res_nan == DUT.r2_res_nan); \
  CHECK (GOLD.r2_res_inf == DUT.r2_res_inf); \
  CHECK (GOLD.r2_res_inf_sign == DUT.r2_res_inf_sign); \
  CHECK (GOLD.r2_nv == DUT.r2_nv); \
  CHECK (GOLD.r2_rm == DUT.r2_rm);
`define FMA_R3(CHECK, GOLD, DUT) \
  CHECK (GOLD.r3_pa == DUT.r3_pa); \
  CHECK (GOLD.r3_pb == DUT.r3_pb); \
  CHECK (GOLD.r3_cw == DUT.r3_cw); \
  CHECK (GOLD.r3_barrier == DUT.r3_barrier); \
  CHECK (GOLD.r3_bt == DUT.r3_bt); \
  CHECK (GOLD.r3_d == DUT.r3_d); \
  CHECK (GOLD.r3_sp == DUT.r3_sp); \
  CHECK (GOLD.r3_sc == DUT.r3_sc); \
  CHECK (GOLD.r3_sub == DUT.r3_sub); \
  CHECK (GOLD.r3_both_zero == DUT.r3_both_zero); \
  CHECK (GOLD.r3_res_nan == DUT.r3_res_nan); \
  CHECK (GOLD.r3_res_inf == DUT.r3_res_inf); \
  CHECK (GOLD.r3_res_inf_sign == DUT.r3_res_inf_sign); \
  CHECK (GOLD.r3_nv == DUT.r3_nv); \
  CHECK (GOLD.r3_rm == DUT.r3_rm);
`define FMA_R4(CHECK, GOLD, DUT) \
  CHECK (GOLD.r4_s1 == DUT.r4_s1); \
  CHECK (GOLD.r4_s2 == DUT.r4_s2); \
  CHECK (GOLD.r4_barrier == DUT.r4_barrier); \
  CHECK (GOLD.r4_bt == DUT.r4_bt); \
  CHECK (GOLD.r4_d == DUT.r4_d); \
  CHECK (GOLD.r4_sp == DUT.r4_sp); \
  CHECK (GOLD.r4_sc == DUT.r4_sc); \
  CHECK (GOLD.r4_sub == DUT.r4_sub); \
  CHECK (GOLD.r4_both_zero == DUT.r4_both_zero); \
  CHECK (GOLD.r4_res_nan == DUT.r4_res_nan); \
  CHECK (GOLD.r4_res_inf == DUT.r4_res_inf); \
  CHECK (GOLD.r4_res_inf_sign == DUT.r4_res_inf_sign); \
  CHECK (GOLD.r4_nv == DUT.r4_nv); \
  CHECK (GOLD.r4_rm == DUT.r4_rm);
`define FMA_R5(CHECK, GOLD, DUT) \
  CHECK (GOLD.r5_mag == DUT.r5_mag); \
  CHECK (GOLD.r5_lz == DUT.r5_lz); \
  CHECK (GOLD.r5_tz == DUT.r5_tz); \
  CHECK (GOLD.r5_zero == DUT.r5_zero); \
  CHECK (GOLD.r5_bt == DUT.r5_bt); \
  CHECK (GOLD.r5_d == DUT.r5_d); \
  CHECK (GOLD.r5_sign == DUT.r5_sign); \
  CHECK (GOLD.r5_zero_sign == DUT.r5_zero_sign); \
  CHECK (GOLD.r5_res_nan == DUT.r5_res_nan); \
  CHECK (GOLD.r5_res_inf == DUT.r5_res_inf); \
  CHECK (GOLD.r5_res_inf_sign == DUT.r5_res_inf_sign); \
  CHECK (GOLD.r5_nv == DUT.r5_nv); \
  CHECK (GOLD.r5_rm == DUT.r5_rm);
`define FMA_R6(CHECK, GOLD, DUT) \
  CHECK (GOLD.r6_top == DUT.r6_top); \
  CHECK (GOLD.r6_ebase == DUT.r6_ebase); \
  CHECK (GOLD.r6_stk_d == DUT.r6_stk_d); \
  CHECK (GOLD.r6_xstk_d == DUT.r6_xstk_d); \
  CHECK (GOLD.r6_stk_s == DUT.r6_stk_s); \
  CHECK (GOLD.r6_xstk_s == DUT.r6_xstk_s); \
  CHECK (GOLD.r6_zero == DUT.r6_zero); \
  CHECK (GOLD.r6_d == DUT.r6_d); \
  CHECK (GOLD.r6_sign == DUT.r6_sign); \
  CHECK (GOLD.r6_zero_sign == DUT.r6_zero_sign); \
  CHECK (GOLD.r6_res_nan == DUT.r6_res_nan); \
  CHECK (GOLD.r6_res_inf == DUT.r6_res_inf); \
  CHECK (GOLD.r6_res_inf_sign == DUT.r6_res_inf_sign); \
  CHECK (GOLD.r6_nv == DUT.r6_nv); \
  CHECK (GOLD.r6_rm == DUT.r6_rm);
`define FMA_R7(CHECK, GOLD, DUT) \
  CHECK (GOLD.r7_result == DUT.r7_result); \
  CHECK (GOLD.r7_flags == DUT.r7_flags);

// One edge of stage s: equal registers before it, equal registers after it.
`define FMA_STEP(GOLD, DUT) \
  if (!WHOLE) begin : g_registers \
    always @(posedge i_clk) begin \
      if (age == 0 && s > 0) assume (GOLD.valid_q[Before] == DUT.valid_q[Before]); \
      if (age == 1) assert (GOLD.valid_q[s] == DUT.valid_q[s]); \
    end \
    case (s) \
      0: begin : g_r1 \
        always @(posedge i_clk) begin \
          if (age == 1) begin \
            `FMA_R1(assert, GOLD, DUT) \
          end \
        end \
      end \
      1: begin : g_r2 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R1(assume, GOLD, DUT) \
          end \
          if (age == 1) begin \
            `FMA_R2(assert, GOLD, DUT) \
          end \
        end \
      end \
      2: begin : g_r3 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R2(assume, GOLD, DUT) \
          end \
          if (age == 1) begin \
            `FMA_R3(assert, GOLD, DUT) \
          end \
        end \
      end \
      3: begin : g_r4 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R3(assume, GOLD, DUT) \
          end \
          if (age == 1) begin \
            `FMA_R4(assert, GOLD, DUT) \
          end \
        end \
      end \
      4: begin : g_r5 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R4(assume, GOLD, DUT) \
          end \
          if (age == 1) begin \
            `FMA_R5(assert, GOLD, DUT) \
          end \
        end \
      end \
      5: begin : g_r6 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R5(assume, GOLD, DUT) \
          end \
          if (age == 1) begin \
            `FMA_R6(assert, GOLD, DUT) \
          end \
        end \
      end \
      6: begin : g_r7 \
        always @(posedge i_clk) begin \
          if (age == 0) begin \
            `FMA_R6(assume, GOLD, DUT) \
          end \
          if (age == 1 && KIND != 4) begin \
            `FMA_R7(assert, GOLD, DUT) \
          end \
        end \
      end \
      default: begin : g_none \
      end \
    endcase \
  end

// The shared multiply-add against the units and formats it replaces.
//
// Every register starts in an arbitrary state and every input not named below
// is free, so a run of fixed length covers one operation of any stream, with
// any traffic, bubbles and resets around it.
//
// FP32, FP64 and the scalar configuration keep the pipeline's arithmetic. They
// are compared one stage at a time: from equal registers of stage s, one edge
// gives equal registers of stage s + 1. Each step has a separate pair of
// pipelines. Only step zero constrains the incoming format. In later steps
// both pipelines see a free opcode and half selector beside the older
// operation. By induction over the seven stages equal inputs give equal results.
//
// FP16 is compared with the separate unit over a whole operation. The two
// products are free there and assumed equal once their operands are shown to
// agree; the product run proves that step on the real multipliers.
//
// The scalar unit gives the pipeline FP16 register values. One stage at a time,
// they are compared with the lanes' configuration on the same elements, where a
// value outside its box is the canonical NaN.
module fp16_fma_fold_equiv_formal #(
    // 0 compares FP16 with vec_fma, 1 FP32 and FP64 with the earlier vector
    // adapter, 2 FP32 and FP64 in the scalar configuration with the earlier
    // pipeline, 3 the FP16 products, 4 FP16 in the scalar configuration with
    // the lanes' configuration.
    parameter int KIND  = 0,
    // For KIND 1, 2 and 4, follows a whole operation instead of single stages.
    parameter bit WHOLE = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_double,
    i_half,
    i_neg_prod,
    i_neg_add,
    input logic [1:0] i_op,
    input logic [2:0] i_rm,
    input riscv_pkg::instr_op_e i_scalar_op,
    input riscv_pkg::instr_op_e i_later_op,
    input logic i_later_half,
    input logic [63:0] i_a,
    i_b,
    i_c
);
  localparam int Depth = riscv_pkg::FpPipeDepth;
  // Cycles since the run started.
  logic [4:0] age = 0;
  always @(posedge i_clk) if (age != '1) age <= age + 1'b1;

  // The properties of a product that alignment and normalization rely on.
  // A nonzero product has at least the weight of its normal factors.
  function automatic logic product_ok(input logic [10:0] a, input logic [10:0] b,
                                      input logic [21:0] p);
    product_ok = (p == 0) == (a == 0 || b == 0);
    if (p != 0 && (a[10] || b[10]) && !(|p[21:10])) product_ok = 1'b0;
    if (a[10] && b[10] && !(|p[21:20])) product_ok = 1'b0;
  endfunction

  if (KIND == 0) begin : g_half
    // Only this comparison delays the shared pipeline's launch by eight
    // cycles to align its seven stages with the reference's fifteen.
    localparam int Launch = 8;
    localparam int Due = Launch + Depth;
    logic valid, neg_prod, neg_add, gold_live, live;
    logic [1:0] op;
    logic [2:0] rm;
    logic [15:0] a, b, c;
    wire launch = age == Launch;
    always @(posedge i_clk) begin
      if (age == 0)
        {valid, neg_prod, neg_add, op, rm, a, b, c} <= {
          i_valid, i_neg_prod, i_neg_add, i_op, i_rm, i_a[15:0], i_b[15:0], i_c[15:0]
        };
      gold_live <= !i_rst && (age == 0 ? i_valid : gold_live);
      live <= !i_rst && (launch ? valid : live);
    end
    logic gold_valid, dut_valid, dut_double;
    logic [15:0] gold_result;
    logic [63:0] dut_result;
    logic [4:0] gold_flags, dut_flags;
    vec_fma #(
        .EXP (5),
        .FRAC(10)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_op,
        .i_neg_prod,
        .i_neg_add,
        .i_rm,
        .i_a(i_a[15:0]),
        .i_b(i_b[15:0]),
        .i_c(i_c[15:0]),
        .o_valid(gold_valid),
        .o_result(gold_result),
        .o_flags(gold_flags)
    );
    vec_fd_fma dut (
        .i_clk,
        .i_rst,
        .i_valid(launch ? valid : i_valid),
        .i_double(!launch && i_double),
        .i_half(launch || i_half),
        .i_op(launch ? op : i_op),
        .i_neg_prod(launch ? neg_prod : i_neg_prod),
        .i_neg_add(launch ? neg_add : i_neg_add),
        .i_rm(launch ? rm : i_rm),
        // The upper word is ignored.
        .i_a(launch ? {i_a[63:32], vec_fp_format_pkg::half_fields(a)} : i_a),
        .i_b(launch ? {i_b[63:32], vec_fp_format_pkg::half_fields(b)} : i_b),
        .i_c(launch ? {i_c[63:32], vec_fp_format_pkg::half_fields(c)} : i_c),
        .o_valid(dut_valid),
        .o_double(dut_double),
        .o_result(dut_result),
        .o_flags(dut_flags)
    );

    // Values of the reference held until the shared pipeline reaches the same
    // point, which splits the comparison at the operands, the product, the sum
    // and the normalized sum.
    //
    // Bit 37 of the reference's sum is column 173 of the shared one. Where the
    // reference moves a far larger addend, or one beside a zero product, to its
    // top, the shared pipeline keeps the exact distance and its sum stands
    // lift columns higher.
    logic [37:0] sum;
    logic signed [10:0] sum_exp;
    logic sum_sign;
    logic [5:0] lift;
    logic [216:0] lifted, dropped;
    assign lifted  = dut.u_pipe.r5_mag >> lift;
    assign dropped = dut.u_pipe.r5_mag & ~({217{1'b1}} << lift);
    logic [10:0] sig_a, sig_b;
    logic [21:0] product;
    logic [37:0] norm;
    logic signed [10:0] norm_exp;
    logic norm_sticky, norm_sign, norm_zero;
    always @(posedge i_clk) begin
      if (age == 2) {sig_a, sig_b} <= {gold.s1_a.sig, gold.s1_b.sig};
      if (age == 3) begin
        product <= gold.prod[0];
        assume (product_ok(sig_a, sig_b, gold.prod[0]));
        lift <= gold.s2_pzero ? 6'd42 : gold.s2_shift_raw < 0 ? 6'(-gold.s2_shift_raw) : 6'd0;
      end
      if (age == 8) {sum, sum_sign, sum_exp} <= {gold.s7_mag, gold.s7_sign, gold.s7_e0};
      if (age == 12) begin
        {norm, norm_sticky, norm_sign, norm_zero} <= {
          gold.s11_norm, gold.s11_nsticky, gold.s11_sign, gold.s11_zero
        };
        norm_exp <= gold.s11_exp;
      end
      if (age == Launch + 1) begin
        assert (dut.u_pipe.r1_ma == {sig_a, 42'b0});
        assert (dut.u_pipe.r1_mb == {sig_b, 42'b0});
      end
      if (age == Launch + 2) begin
        assume (dut.u_pipe.r2_t11 == {product, 22'b0});
        assume (dut.u_pipe.r2_t00 == 0);
        assume (dut.u_pipe.r2_t01 == 0);
        assume (dut.u_pipe.r2_t10 == 0);
      end
      if (age == Launch + 5 && !dut.u_pipe.r5_res_nan && !dut.u_pipe.r5_res_inf) begin
        assert (dut.u_pipe.r5_sign == sum_sign);
        assert (dut.u_pipe.r5_bt == 14'(sum_exp) + 14'd58 - 14'(lift));
        assert (lifted[216:161] == {43'b0, sum[37:25]});
        assert ((|lifted[160:0] || |dropped) == |sum[24:0]);
        if (lift == 0) assert ({lifted[160:137], |lifted[136:0]} == sum[24:0]);
      end
      if (age == Launch + 6 && !dut.u_pipe.r6_res_nan && !dut.u_pipe.r6_res_inf) begin
        assert (dut.u_pipe.r6_zero == norm_zero);
        if (!norm_zero) begin
          assert (dut.u_pipe.r6_sign == norm_sign);
          assert (dut.u_pipe.r6_ebase == 14'(norm_exp) + 14'd14);
          assert (dut.u_pipe.r6_top[55:44] == norm[37:26]);
          assert (dut.u_pipe.g_half.r6_stk == (|norm[25:0] || norm_sticky));
          // The second rounding position only decides tininess.
          if (!norm[37])
            assert ({dut.u_pipe.r6_top[43], dut.u_pipe.g_half.r6_xstk} ==
                    {norm[25], |norm[24:0] || norm_sticky});
        end
      end
      if (age == Due) begin
        assert (gold_valid == gold_live && dut_valid == live && !dut_double);
        assert (dut_result == 64'(gold_result) && dut_flags == gold_flags);
        for (int k = 0; k < 3; k++) cover (live && op == 2'(k) && gold_live && dut_flags == 1);
        for (int k = 0; k < 8; k++) cover (live && rm == 3'(k) && dut_flags == 5'b00011);
        cover (live && op == 0 && dut_flags == 5'b00101 && gold_result == 16'h7bff);
        cover (live && op == 0 && dut_flags == 5'b00101 && gold_result == 16'hfc00);
        cover (live && op == 0 && dut_flags == 5'b10000 && c[14:0] == 15'h7e00);
        cover (live && op == 2 && dut_flags == 0 && gold_result == 16'h8000 && a[15] != c[15]);
        // An inexact least normal that is not tiny.
        cover (live && op == 0 && dut_flags == 1 && gold_result == 16'h0400);
      end
    end
  end else if (KIND == 3) begin : g_product
    vec_fma #(
        .EXP (5),
        .FRAC(10)
    ) gold (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_op,
        .i_neg_prod,
        .i_neg_add,
        .i_rm,
        .i_a(i_a[15:0]),
        .i_b(i_b[15:0]),
        .i_c(i_c[15:0]),
        .o_valid(),
        .o_result(),
        .o_flags()
    );
    vec_fd_fma dut (
        .i_clk,
        .i_rst,
        .i_valid,
        .i_double,
        .i_half,
        .i_op,
        .i_neg_prod,
        .i_neg_add,
        .i_rm,
        .i_a,
        .i_b,
        .i_c,
        .o_valid (),
        .o_double(),
        .o_result(),
        .o_flags ()
    );
    logic [10:0] sig_a, sig_b;
    always @(posedge i_clk) begin
      if (age == 0) begin
        assume (dut.u_pipe.r1_ma == {gold.s1_a.sig, 42'b0});
        assume (dut.u_pipe.r1_mb == {gold.s1_b.sig, 42'b0});
        {sig_a, sig_b} <= {gold.s1_a.sig, gold.s1_b.sig};
      end
      if (age == 1) begin
        assert (dut.u_pipe.r2_t11 == {gold.prod[0], 22'b0});
        assert (dut.u_pipe.r2_t00 == 0);
        assert (dut.u_pipe.r2_t01 == 0);
        assert (dut.u_pipe.r2_t10 == 0);
        assert (product_ok(sig_a, sig_b, gold.prod[0]));
        cover (gold.prod[0] == 22'h3ff001);
        cover (gold.prod[0] == 22'h000400);
        cover (gold.prod[0] == 0 && sig_a[10]);
      end
    end
  end else begin : g_wide
    // The followed operation is FP16 for KIND 4 and another format for the
    // others. In the step runs it is the one that starts in stage s, and in the
    // whole run the first input.
    localparam bit Half   = KIND == 4;
    localparam int Copies = WHOLE ? 1 : Depth;
    for (genvar s = 0; s < Copies; s++) begin : g_step
      localparam int Before = s > 0 ? s - 1 : 0;
      logic dut_valid, dut_double, half_now, half_next;
      logic [63:0] dut_result;
      logic [4:0] dut_flags;
      // The assumption on half_now refers to X0 only in the first copy.
      // Keep its format constraints off the input of every later copy.
      wire launch_half = s == 0 ? i_half : i_later_half;
      riscv_pkg::instr_op_e launch_op;
      assign launch_op = s == 0 ? i_scalar_op : i_later_op;
      logic gold_valid, gold_double;
      logic [63:0] gold_result;
      logic [ 4:0] gold_flags;
      if (KIND == 1) begin : g_vector_ref
        gold_vec_fd_fma gold (
            .i_clk,
            .i_rst,
            .i_valid,
            .i_double,
            .i_op,
            .i_neg_prod,
            .i_neg_add,
            .i_rm,
            .i_a,
            .i_b,
            .i_c,
            .o_valid (gold_valid),
            .o_double(gold_double),
            .o_result(gold_result),
            .o_flags (gold_flags)
        );
      end else if (Half) begin : g_lane_ref
        function automatic logic [63:0] lane(input logic [63:0] v);
          lane = {32'hFFFF_FFFF, vec_fp_format_pkg::half_fields((&v[63:16]) ? v[15:0] : 16'h7E00)};
        endfunction
        fp_fma_pipe #(
            .BOXED_SOURCES(1'b1),
            .ENABLE_FP16  (1'b1)
        ) gold (
            .i_clk,
            .i_rst_n (!i_rst),
            .i_valid,
            .i_op    (launch_op),
            .i_rm,
            .i_src1  (lane(i_a)),
            .i_src2  (lane(i_b)),
            .i_src3  (lane(i_c)),
            .i_half  (launch_half),
            .o_valid (gold_valid),
            .o_result(gold_result),
            .o_flags (gold_flags)
        );
        assign gold_double = 1'b0;
      end else begin : g_scalar_ref
        // Narrower than its box or not, a single-precision source reads as before.
        gold_fp_fma_pipe gold (
            .i_clk,
            .i_rst_n (!i_rst),
            .i_valid,
            .i_op    (launch_op),
            .i_rm,
            .i_src1  (i_a),
            .i_src2  (i_b),
            .i_src3  (i_c),
            .o_valid (gold_valid),
            .o_result(gold_result),
            .o_flags (gold_flags)
        );
        assign gold_double = 1'b0;
      end
      if (KIND == 1) begin : g_vector
        vec_fd_fma dut (
            .i_clk,
            .i_rst,
            .i_valid,
            .i_double,
            .i_half  (launch_half),
            .i_op,
            .i_neg_prod,
            .i_neg_add,
            .i_rm,
            .i_a,
            .i_b,
            .i_c,
            .o_valid (dut_valid),
            .o_double(dut_double),
            .o_result(dut_result),
            .o_flags (dut_flags)
        );
        // Either copy of the operation's FP16 tag, before and after the edge.
        assign half_next = dut.half_q[s] || dut.u_pipe.g_half.half_q[s];
        if (s == 0) assign half_now = launch_half;
        else assign half_now = dut.half_q[Before] || dut.u_pipe.g_half.half_q[Before];
        `FMA_STEP(g_vector_ref.gold.u_pipe, dut.u_pipe)
        if (!WHOLE) begin : g_tag
          always @(posedge i_clk) begin
            if (age == 0 && s > 0)
              assume (g_vector_ref.gold.double_q[Before] == dut.double_q[Before]);
            if (age == 1) assert (g_vector_ref.gold.double_q[s] == dut.double_q[s]);
          end
        end
      end else begin : g_scalar
        fp_fma_pipe #(
            .ENABLE_FP16(1'b1)
        ) dut (
            .i_clk,
            .i_rst_n (!i_rst),
            .i_valid,
            .i_op    (launch_op),
            .i_rm,
            .i_src1  (i_a),
            .i_src2  (i_b),
            .i_src3  (i_c),
            .i_half  (launch_half),
            .o_valid (dut_valid),
            .o_result(dut_result),
            .o_flags (dut_flags)
        );
        // i_half beside a double-precision operation has no effect.
        assign half_next = dut.g_half.half_q[s];
        if (s == 0) assign half_now = dut.x0_half;
        else assign half_now = dut.g_half.half_q[Before];
        assign dut_double = 1'b0;
        if (Half) begin : g_lane
          `FMA_STEP(g_lane_ref.gold, dut)
          // The FP16 tag and the FP16 sticky bits beside R6.
          if (!WHOLE) begin : g_half_registers
            always @(posedge i_clk) begin
              if (age == 0 && s > 0) assume (g_lane_ref.gold.g_half.half_q[Before]);
              if (age == 1) assert (g_lane_ref.gold.g_half.half_q[s]);
              if (age == 0 && s == 6)
                assume ({g_lane_ref.gold.g_half.r6_stk, g_lane_ref.gold.g_half.r6_xstk} ==
                        {dut.g_half.r6_stk, dut.g_half.r6_xstk});
              if (age == 1 && s == 5)
                assert ({g_lane_ref.gold.g_half.r6_stk, g_lane_ref.gold.g_half.r6_xstk} ==
                        {dut.g_half.r6_stk, dut.g_half.r6_xstk});
            end
          end
        end else begin : g_earlier
          `FMA_STEP(g_scalar_ref.gold, dut)
        end
      end
      if (WHOLE) begin : g_whole
        logic live, unboxed_one;
        logic [Depth:1] other_after;
        always @(posedge i_clk) begin
          if (age == 0) assume (half_now == Half);
          if (age == 0) live <= i_valid && !i_rst;
          else if (i_rst) live <= 1'b0;
          if (age == 0) unboxed_one <= !(&i_a[63:16]) && i_a[15:0] == 16'h3C00;
          // A valid operation behind it: FP16, or for KIND 4 another format. The
          // vector adapter has no FP16 operation with i_double.
          if (age != 0 && age <= Depth)
            other_after[age] <= i_valid && half_now != Half && !(KIND == 1 && i_double);
          if (age == Depth) begin
            assert (gold_valid == live && dut_valid == live);
            cover (live && dut_flags == 5'b00001 && other_after[1]);
            cover (live && dut_flags == 5'b00011 && other_after[1]);
            cover (live && dut_flags == 5'b00101 && other_after[1]);
            cover (live && dut_flags == 5'b10000 && other_after[1]);
            // Such operations behind it in every stage.
            cover (live && dut_flags == 0 && (&other_after[Depth-1:1]));
            if (Half) cover (live && dut_flags == 0 && unboxed_one && dut_result[15:0] == 16'h7E00);
          end
        end
      end else begin : g_edge
        always @(posedge i_clk) begin
          if (age == 0) assume (half_now == Half);
          if (age == 1) assert (half_next == Half);
          if (age == 1 && s == Depth - 1) begin
            assert (gold_valid == dut_valid && gold_double == dut_double);
            assert (dut_result == gold_result);
            assert (dut_flags == gold_flags);
          end
        end
      end
    end
  end
endmodule
