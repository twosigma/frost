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

// Four-stage pipelined equivalence proof for vec_fp_estimate_multi against an
// independent RVV 1.0 / IEEE-754 combinational oracle across FP16, FP32, and
// FP64, back-to-back mixed formats, all rounding modes, and mid-flight resets.
module vec_fp_estimate_multi_equiv_formal #(
    parameter int FMT = 0
) (
    input logic i_clk,
    i_rst,
    i_valid,
    i_rsqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b
);
  // Nearest integer to 256/x - 128 for midpoints of 128 equal bins on [1,2),
  // or 256/sqrt(x) - 128 for 64 bins each on [2,4) and [1,2).
  localparam logic [895:0] Rec = {
    224'h0004082040c18408142860e1c408122450b163060d1c3878f2044892,
    224'h264ca152a58b973064c9a3670e1d3c7cfa042891a3489532750a14aa,
    224'h56b16ae5ec18b266d1ab66ee1cba76f1ebe7f020c28916347912a5cc,
    224'h9b3e851a752ad7b16adddbd830e3c99b469d7b7770e5d3af7f3efeff
  };
  localparam logic [895:0] Rsq = {
    224'h6ad9bb870e5d3b76f1ebe7efe041850e2458d1a3c8932a5cc9b3a7d0,
    224'ha54ea55ad5ec5ab772edfc1871e4cd9f4ead9b77f1e5d3b77f3efeff,
    224'h0004082040c18408143060e1c409122850b183068e1c3c8102248993,
    224'h2854b172e60c9a3670e9e3c7d021448d2264ea14aa56b172f60c99b4
  };

  logic seen = 1'b0;
  logic killed = 1'b0;
  logic prev_valid = 1'b0;
  logic [1:0] prev_fmt = 2'd0;
  logic pmu_normalize;
  logic [3:0] ready, prediction;
  logic valid;
  logic [1:0] fmt;
  logic [63:0] result;
  logic [4:0] flags;

  vec_fp_estimate_multi dut (
      .i_clk,
      .i_rst,
      .i_valid,
      .i_rsqrt,
      .i_fmt,
      .i_rm,
      .i_a,
      .o_pmu_normalize(pmu_normalize),
      .o_ready(ready),
      .o_ready_next(prediction),
      .o_valid(valid),
      .o_fmt(fmt),
      .o_result(result),
      .o_flags(flags)
  );

  logic [68:0] oracle_by_fmt[4];
  logic [3:0] cov_odd_by_fmt, cov_sub_out0_by_fmt, cov_sub_outm1_by_fmt;
  logic [3:0] cov_blz1_by_fmt, cov_blz2_by_fmt, cov_blz3_by_fmt;

  assign oracle_by_fmt[0] = 69'd0;
  assign cov_odd_by_fmt[0] = 1'b0;
  assign cov_sub_out0_by_fmt[0] = 1'b0;
  assign cov_sub_outm1_by_fmt[0] = 1'b0;
  assign cov_blz1_by_fmt[0] = 1'b0;
  assign cov_blz2_by_fmt[0] = 1'b0;
  assign cov_blz3_by_fmt[0] = 1'b0;

  for (genvar f = 1; f <= 3; f++) begin : g_oracle
    localparam int W = 8 << f;
    localparam int E = f == 1 ? 5 : f == 2 ? 8 : 11;
    localparam int F = W - 1 - E;
    localparam int B = (1 << (E - 1)) - 1;
    localparam logic [W-1:0] Inf = {1'b0, {E{1'b1}}, {F{1'b0}}};
    localparam logic [W-1:0] Nan = Inf | (W'(1) << (F - 1));

    if (FMT == 0 || FMT == f) begin : g_active
      always_comb begin
        logic [W-1:0] a, r;
        logic [F:0] av, m;
        logic [4:0] fl;
        logic neg, az, ai, an, asn, finite;
        logic [6:0] idx;
        integer ea, biased, out_e, lz;
        a = i_a[W-1:0];
        neg = a[W-1];
        ea = int'(a[F+:E]);
        az = a[W-2:0] == '0;
        ai = (ea == 2 * B + 1) && (a[F-1:0] == '0);
        an = (ea == 2 * B + 1) && !ai;
        asn = an && !a[F-1];
        av = {ea != 0, a[F-1:0]};
        biased = ea == 0 ? 1 : ea;
        lz = 0;
        for (int i = 0; i < F; i++) begin
          if (!av[F]) begin
            av = av << 1;
            biased = biased - 1;
            lz = lz + 1;
          end
        end
        idx = i_rsqrt ? {biased[0], av[F-1-:6]} : av[F-1-:7];
        out_e = i_rsqrt ? ((3 * B - 1 - biased) >>> 1) : (2 * B - 1 - biased);
        m = {1'b1, i_rsqrt ? Rsq[7*idx+:7] : Rec[7*idx+:7], {(F - 7) {1'b0}}};
        finite = (i_rm == 3'd1) || (i_rm == 3'd2 && !neg) || (i_rm == 3'd3 && neg);
        fl = 5'd0;
        if (out_e > 2 * B) begin
          r  = (Inf - W'(finite)) | (W'(neg) << (W - 1));
          fl = 5'b00101;
        end else if (out_e <= 0) begin
          r = (W'(neg) << (W - 1)) | W'(m >> (1 - out_e));
        end else begin
          r = {neg, E'(out_e), m[F-1:0]};
        end
        if (an || (i_rsqrt && neg && !az)) begin
          r  = Nan;
          fl = {asn || !an, 4'b0};
        end else if (az) begin
          r  = (W'(neg) << (W - 1)) | Inf;
          fl = 5'b01000;
        end else if (ai) begin
          r  = W'(neg) << (W - 1);
          fl = 5'b0;
        end
        oracle_by_fmt[f] = {fl, 64'(r)};
        cov_odd_by_fmt[f] = biased[0];
        cov_sub_out0_by_fmt[f] = !an && !ai && !az && !i_rsqrt && (out_e == 0);
        cov_sub_outm1_by_fmt[f] = !an && !ai && !az && !i_rsqrt && (out_e == -1);
        cov_blz1_by_fmt[f] = !az && (ea == 0) && (lz == 1);
        cov_blz2_by_fmt[f] = !az && (ea == 0) && (lz == 2);
        cov_blz3_by_fmt[f] = !az && (ea == 0) && (lz == 3);
      end
    end else begin : g_unused
      assign oracle_by_fmt[f] = 69'd0;
      assign cov_odd_by_fmt[f] = 1'b0;
      assign cov_sub_out0_by_fmt[f] = 1'b0;
      assign cov_sub_outm1_by_fmt[f] = 1'b0;
      assign cov_blz1_by_fmt[f] = 1'b0;
      assign cov_blz2_by_fmt[f] = 1'b0;
      assign cov_blz3_by_fmt[f] = 1'b0;
    end
  end

  logic [3:0] due;
  logic [1:0] exp_fmt[4];
  logic [63:0] exp_result[4];
  logic [4:0] exp_flags[4];
  logic [3:0] exp_rsqrt, exp_odd, exp_sub0, exp_subm1, exp_blz1, exp_blz2, exp_blz3;
  logic [2:0] exp_rm[4];

  wire [68:0] oracle_now = oracle_by_fmt[i_fmt];

  always @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1'b1;
    if (!i_rst && i_valid) assume (i_fmt != 2'd0 && (FMT == 0 || i_fmt == FMT[1:0]));

    if (i_rst) begin
      if (seen && (|due[2:0])) killed <= 1'b1;
      due <= 4'b0;
      prev_valid <= 1'b0;
    end else begin
      due <= {due[2:0], i_valid};
      prev_valid <= valid;
      if (valid) prev_fmt <= fmt;
    end

    exp_fmt[0] <= i_fmt;
    exp_result[0] <= oracle_now[63:0];
    exp_flags[0] <= oracle_now[68:64];
    exp_rsqrt[0] <= i_rsqrt;
    exp_rm[0] <= i_rm;
    exp_odd[0] <= cov_odd_by_fmt[i_fmt];
    exp_sub0[0] <= cov_sub_out0_by_fmt[i_fmt];
    exp_subm1[0] <= cov_sub_outm1_by_fmt[i_fmt];
    exp_blz1[0] <= cov_blz1_by_fmt[i_fmt];
    exp_blz2[0] <= cov_blz2_by_fmt[i_fmt];
    exp_blz3[0] <= cov_blz3_by_fmt[i_fmt];
    for (int k = 1; k < 4; k++) begin
      exp_fmt[k] <= exp_fmt[k-1];
      exp_result[k] <= exp_result[k-1];
      exp_flags[k] <= exp_flags[k-1];
      exp_rsqrt[k] <= exp_rsqrt[k-1];
      exp_rm[k] <= exp_rm[k-1];
      exp_odd[k] <= exp_odd[k-1];
      exp_sub0[k] <= exp_sub0[k-1];
      exp_subm1[k] <= exp_subm1[k-1];
      exp_blz1[k] <= exp_blz1[k-1];
      exp_blz2[k] <= exp_blz2[k-1];
      exp_blz3[k] <= exp_blz3[k-1];
    end

    if (seen) begin
      assert (ready == 4'b1110 && prediction == 4'b1110);
      assert (!pmu_normalize);
      assert (dut.valid_q == due[2:0]);
      assert (valid == due[3]);
      if (valid) begin
        assert (fmt == exp_fmt[3] && result == exp_result[3] && flags == exp_flags[3]);
      end
      cover (valid && prev_valid && (FMT != 0 || fmt != prev_fmt));
      cover (killed && valid);
      cover (!i_rst && !valid && prev_valid);
    end
  end

  for (genvar f = 1; f <= 3; f++) begin : g_goals
    if (FMT == 0 || FMT == f) begin : g_cov
      always @(posedge i_clk)
        if (seen && valid && fmt == 2'(f)) begin
          cover (exp_rsqrt[3]);
          cover (!exp_rsqrt[3]);
          cover (flags[4]);
          cover (flags[3]);
          cover (flags[2] && flags[0]);
          cover (exp_rsqrt[3] && exp_odd[3] && flags == 5'd0);
          cover (exp_rsqrt[3] && !exp_odd[3] && flags == 5'd0);
          cover (exp_sub0[3] && flags == 5'd0);
          cover (exp_subm1[3] && flags == 5'd0);
          cover (!exp_rsqrt[3] && exp_blz1[3] && flags == 5'd0);
          cover (!exp_rsqrt[3] && exp_blz2[3] && flags == 5'd0);
          cover (!exp_rsqrt[3] && exp_blz3[3] && flags == 5'b00101);
          cover (!exp_rsqrt[3] && flags == 5'b00101 && exp_rm[3] == 3'd0);
          cover (!exp_rsqrt[3] && flags == 5'b00101 && exp_rm[3] == 3'd1);
          cover (!exp_rsqrt[3] && flags == 5'b00101 && exp_rm[3] == 3'd2);
          cover (!exp_rsqrt[3] && flags == 5'b00101 && exp_rm[3] == 3'd3);
          cover (!exp_rsqrt[3] && flags == 5'b00101 && exp_rm[3] == 3'd4);
        end
    end
  end
endmodule
