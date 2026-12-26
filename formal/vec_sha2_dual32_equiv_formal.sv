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

// Unmodified single-group SHA-2 reference (one 128-bit group at SEW 32, one
// 256-bit group at SEW 64) used to prove dual-128b packed vec_sha2_group
// equivalence for both REG_INPUT=0 and REG_INPUT=1.
module ref_vec_sha2_group #(
    parameter bit REG_INPUT = 1'b1
) (
    input  logic                     i_clk,
    input  logic                     i_rst,
    input  logic                     i_valid,
    input  vec_pkg::sha_op_e         i_op,
    input  logic                     i_sew64,
    input  logic             [255:0] i_vd,
    input  logic             [255:0] i_vs2,
    input  logic             [255:0] i_vs1,
    output logic                     o_valid,
    output logic             [255:0] o_result
);

  function automatic logic [63:0] ror(input logic [63:0] x, input int n, input logic w64);
    if (w64) ror = (x >> n) | (x << (64 - n));
    else ror = 64'(32'((x[31:0] >> n) | (x[31:0] << (32 - n))));
  endfunction

  function automatic logic [63:0] big_sigma0(input logic [63:0] x, input logic w64);
    big_sigma0 = w64 ? (ror(x, 28, 1) ^ ror(x, 34, 1) ^ ror(x, 39, 1)) :
        (ror(x, 2, 0) ^ ror(x, 13, 0) ^ ror(x, 22, 0));
  endfunction

  function automatic logic [63:0] big_sigma1(input logic [63:0] x, input logic w64);
    big_sigma1 = w64 ? (ror(x, 14, 1) ^ ror(x, 18, 1) ^ ror(x, 41, 1)) :
        (ror(x, 6, 0) ^ ror(x, 11, 0) ^ ror(x, 25, 0));
  endfunction

  function automatic logic [63:0] small_sigma0(input logic [63:0] x, input logic w64);
    small_sigma0 = w64 ? (ror(x, 1, 1) ^ ror(x, 8, 1) ^ (x >> 7)) :
        (ror(x, 7, 0) ^ ror(x, 18, 0) ^ 64'(x[31:0] >> 3));
  endfunction

  function automatic logic [63:0] small_sigma1(input logic [63:0] x, input logic w64);
    small_sigma1 = w64 ? (ror(x, 19, 1) ^ ror(x, 61, 1) ^ (x >> 6)) :
        (ror(x, 17, 0) ^ ror(x, 19, 0) ^ 64'(x[31:0] >> 10));
  endfunction

  function automatic logic [63:0] sum5(input logic [63:0] p, input logic [63:0] q,
                                       input logic [63:0] r, input logic [63:0] s,
                                       input logic [63:0] t);
    logic [63:0] s1, c1, s2, c2, s3, c3;
    s1   = p ^ q ^ r;
    c1   = ((p & q) | (p & r) | (q & r)) << 1;
    s2   = s1 ^ c1 ^ s;
    c2   = ((s1 & c1) | (s1 & s) | (c1 & s)) << 1;
    s3   = s2 ^ c2 ^ t;
    c3   = ((s2 & c2) | (s2 & t) | (c2 & t)) << 1;
    sum5 = s3 + c3;
  endfunction

  function automatic logic [63:0] word(input logic [255:0] v, input int k, input logic w64);
    word = w64 ? v[64*k+:64] : 64'(v[32*k+:32]);
  endfunction

  logic s0_valid, s0_w64;
  vec_pkg::sha_op_e s0_op;
  logic [255:0] s0_vd, s0_vs2, s0_vs1;
  if (REG_INPUT) begin : g_reg_input
    always_ff @(posedge i_clk) begin
      if (i_rst) s0_valid <= 1'b0;
      else s0_valid <= i_valid;
      s0_op  <= i_op;
      s0_w64 <= i_sew64;
      s0_vd  <= i_vd;
      s0_vs2 <= i_vs2;
      s0_vs1 <= i_vs1;
    end
  end else begin : g_direct_input
    assign s0_valid = i_valid;
    assign s0_op    = i_op;
    assign s0_w64   = i_sew64;
    assign s0_vd    = i_vd;
    assign s0_vs2   = i_vs2;
    assign s0_vs1   = i_vs1;
  end

  logic [63:0] a, b, c, d, e, f, g, h, wk0, wk1;
  logic [63:0] w[16];
  always_comb begin
    h   = word(s0_vd, 0, s0_w64);
    g   = word(s0_vd, 1, s0_w64);
    d   = word(s0_vd, 2, s0_w64);
    c   = word(s0_vd, 3, s0_w64);
    f   = word(s0_vs2, 0, s0_w64);
    e   = word(s0_vs2, 1, s0_w64);
    b   = word(s0_vs2, 2, s0_w64);
    a   = word(s0_vs2, 3, s0_w64);
    wk0 = word(s0_vs1, (s0_op == vec_pkg::VS_CH) ? 2 : 0, s0_w64);
    wk1 = word(s0_vs1, (s0_op == vec_pkg::VS_CH) ? 3 : 1, s0_w64);
    for (int k = 0; k < 16; k++) w[k] = '0;
    for (int k = 0; k < 4; k++) begin
      w[k] = word(s0_vd, k, s0_w64);
      w[12+k] = word(s0_vs1, k, s0_w64);
    end
    w[4]  = word(s0_vs2, 0, s0_w64);
    w[9]  = word(s0_vs2, 1, s0_w64);
    w[10] = word(s0_vs2, 2, s0_w64);
    w[11] = word(s0_vs2, 3, s0_w64);
  end

  typedef struct packed {
    logic [63:0] a,  b,  c,   d,  e,   f, g, h, wk1;
    logic [63:0] s0, s1, maj, ch, hwk;
  } round_t;
  logic s1_valid, s1_w64;
  vec_pkg::sha_op_e s1_op;
  round_t s1_r;
  logic [3:0][63:0] s1_m16, s1_m17;
  logic [63:0] s1_w2, s1_w3, s1_w11, s1_w12, s1_sg3, s1_sg4;
  always_ff @(posedge i_clk) begin
    if (i_rst) s1_valid <= 1'b0;
    else s1_valid <= s0_valid;
    s1_op <= s0_op;
    s1_w64 <= s0_w64;
    s1_r.a <= a;
    s1_r.b <= b;
    s1_r.c <= c;
    s1_r.d <= d;
    s1_r.e <= e;
    s1_r.f <= f;
    s1_r.g <= g;
    s1_r.h <= h;
    s1_r.wk1 <= wk1;
    s1_r.s0 <= big_sigma0(a, s0_w64);
    s1_r.s1 <= big_sigma1(e, s0_w64);
    s1_r.maj <= (a & b) ^ (a & c) ^ (b & c);
    s1_r.ch <= (e & f) ^ (~e & g);
    s1_r.hwk <= h + wk0;
    s1_m16 <= {small_sigma1(w[14], s0_w64), w[9], small_sigma0(w[1], s0_w64), w[0]};
    s1_m17 <= {small_sigma1(w[15], s0_w64), w[10], small_sigma0(w[2], s0_w64), w[1]};
    s1_w2 <= w[2];
    s1_w3 <= w[3];
    s1_w11 <= w[11];
    s1_w12 <= w[12];
    s1_sg3 <= small_sigma0(w[3], s0_w64);
    s1_sg4 <= small_sigma0(w[4], s0_w64);
  end

  logic s2_valid, s2_w64;
  vec_pkg::sha_op_e s2_op;
  logic [63:0] s2_a1, s2_e1, s2_a, s2_b, s2_c, s2_e, s2_f, s2_g, s2_wk1;
  logic [63:0] s2_w16, s2_w17, s2_r18, s2_r19;
  always_ff @(posedge i_clk) begin
    if (i_rst) s2_valid <= 1'b0;
    else s2_valid <= s1_valid;
    s2_op  <= s1_op;
    s2_w64 <= s1_w64;
    s2_a1  <= sum5(s1_r.hwk, s1_r.s1, s1_r.ch, s1_r.s0, s1_r.maj);
    s2_e1  <= sum5(s1_r.hwk, s1_r.s1, s1_r.ch, s1_r.d, 64'd0);
    s2_a   <= s1_r.a;
    s2_b   <= s1_r.b;
    s2_c   <= s1_r.c;
    s2_e   <= s1_r.e;
    s2_f   <= s1_r.f;
    s2_g   <= s1_r.g;
    s2_wk1 <= s1_r.wk1;
    s2_w16 <= sum5(s1_m16[0], s1_m16[1], s1_m16[2], s1_m16[3], 64'd0);
    s2_w17 <= sum5(s1_m17[0], s1_m17[1], s1_m17[2], s1_m17[3], 64'd0);
    s2_r18 <= s1_w11 + s1_sg3 + s1_w2;
    s2_r19 <= s1_w12 + s1_sg4 + s1_w3;
  end

  logic s3_valid, s3_w64;
  vec_pkg::sha_op_e s3_op;
  logic [63:0] s3_a1, s3_e1, s3_s0, s3_s1, s3_maj, s3_ch, s3_gwk, s3_c;
  logic [63:0] s3_w16, s3_w17, s3_sg16, s3_sg17, s3_r18, s3_r19;
  always_ff @(posedge i_clk) begin
    if (i_rst) s3_valid <= 1'b0;
    else s3_valid <= s2_valid;
    s3_op <= s2_op;
    s3_w64 <= s2_w64;
    s3_a1 <= s2_a1;
    s3_e1 <= s2_e1;
    s3_s0 <= big_sigma0(s2_a1, s2_w64);
    s3_s1 <= big_sigma1(s2_e1, s2_w64);
    s3_maj <= (s2_a1 & s2_a) ^ (s2_a1 & s2_b) ^ (s2_a & s2_b);
    s3_ch <= (s2_e1 & s2_e) ^ (~s2_e1 & s2_f);
    s3_gwk <= s2_g + s2_wk1;
    s3_c <= s2_c;
    s3_w16 <= s2_w16;
    s3_w17 <= s2_w17;
    s3_sg16 <= small_sigma1(s2_w16, s2_w64);
    s3_sg17 <= small_sigma1(s2_w17, s2_w64);
    s3_r18 <= s2_r18;
    s3_r19 <= s2_r19;
  end

  logic [63:0] a2, e2, w18, w19;
  logic [255:0] result;
  logic [3:0][63:0] r;
  assign a2  = sum5(s3_gwk, s3_s1, s3_ch, s3_s0, s3_maj);
  assign e2  = sum5(s3_gwk, s3_s1, s3_ch, s3_c, 64'd0);
  assign w18 = s3_sg16 + s3_r18;
  assign w19 = s3_sg17 + s3_r19;
  always_comb begin
    if (s3_op == vec_pkg::VS_MS) r = {w19, w18, s3_w17, s3_w16};
    else r = {a2, s3_a1, e2, s3_e1};
    result = '0;
    for (int k = 0; k < 4; k++) begin
      if (s3_w64) result[64*k+:64] = r[k];
      else result[32*k+:32] = r[k][31:0];
    end
  end

  always_ff @(posedge i_clk) begin
    if (i_rst) o_valid <= 1'b0;
    else o_valid <= s3_valid;
    o_result <= result;
  end

endmodule

// Unbounded 1-frame induction proving dual-128b packed vec_sha2_group matches
// two independent single-group SHA-256 references (i_sew64=0) and one SHA-512
// reference (i_sew64=1) for both REG_INPUT=0 and REG_INPUT=1 across all ops.
module vec_sha2_dual32_equiv_formal (
    input logic                     i_clk,
    input logic                     i_rst,
    input logic                     i_valid,
    input vec_pkg::sha_op_e         i_op,
    input logic                     i_sew64,
    input logic             [255:0] i_vd,
    input logic             [255:0] i_vs2,
    input logic             [255:0] i_vs1
);
  logic seen = 1'b0;
  always_ff @(posedge i_clk) begin
    if (!seen) assume (i_rst);
    seen <= 1'b1;
  end

  always_comb begin
    assume (i_op inside {vec_pkg::VS_MS, vec_pkg::VS_CL, vec_pkg::VS_CH});
  end

  function automatic logic [63:0] pack_w(input logic [63:0] lo, input logic [63:0] hi,
                                         input logic w64);
    pack_w = w64 ? lo : {hi[31:0], lo[31:0]};
  endfunction

  for (genvar reg_in = 0; reg_in < 2; reg_in++) begin : g_cfg
    logic dut_v, lo_v, hi_v;
    logic [255:0] dut_y, lo_y, hi_y;
    logic out_w64_q;
    vec_pkg::sha_op_e out_op_q;
    logic carry_cut_s1, carry_cut_s2, carry_cut_s3, carry_cut_out;

    vec_sha2_group #(
        .REG_INPUT(reg_in[0])
    ) dut (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid),
        .i_op(i_op),
        .i_sew64(i_sew64),
        .i_vd(i_vd),
        .i_vs2(i_vs2),
        .i_vs1(i_vs1),
        .o_valid(dut_v),
        .o_result(dut_y)
    );

    ref_vec_sha2_group #(
        .REG_INPUT(reg_in[0])
    ) ref_lo (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid),
        .i_op(i_op),
        .i_sew64(i_sew64),
        .i_vd(i_sew64 ? i_vd : {128'd0, i_vd[127:0]}),
        .i_vs2(i_sew64 ? i_vs2 : {128'd0, i_vs2[127:0]}),
        .i_vs1(i_sew64 ? i_vs1 : {128'd0, i_vs1[127:0]}),
        .o_valid(lo_v),
        .o_result(lo_y)
    );

    ref_vec_sha2_group #(
        .REG_INPUT(reg_in[0])
    ) ref_hi (
        .i_clk(i_clk),
        .i_rst(i_rst),
        .i_valid(i_valid && !i_sew64),
        .i_op(i_op),
        .i_sew64(1'b0),
        .i_vd({128'd0, i_vd[255:128]}),
        .i_vs2({128'd0, i_vs2[255:128]}),
        .i_vs1({128'd0, i_vs1[255:128]}),
        .o_valid(hi_v),
        .o_result(hi_y)
    );

    // Track whether the low 32-bit word addition (h + wk0) carries out of bit 31.
    wire [32:0] lo_sum32 = {1'b0, dut.s0_vd[31:0]} +
        {1'b0, dut.s0_vs1[32*((dut.s0_op == vec_pkg::VS_CH) ? 2 : 0)+:32]};
    always_ff @(posedge i_clk) begin
      out_w64_q <= dut.s3_w64;
      out_op_q  <= dut.s3_op;
      if (i_rst) begin
        carry_cut_s1  <= 1'b0;
        carry_cut_s2  <= 1'b0;
        carry_cut_s3  <= 1'b0;
        carry_cut_out <= 1'b0;
      end else begin
        carry_cut_s1  <= dut.s0_valid && lo_sum32[32];
        carry_cut_s2  <= carry_cut_s1;
        carry_cut_s3  <= carry_cut_s2;
        carry_cut_out <= carry_cut_s3;
      end
    end

    always_comb begin
      if (seen) begin
        assert (dut.s0_valid == ref_lo.s0_valid);
        assert (ref_hi.s0_valid == (dut.s0_valid && !dut.s0_w64));
        if (dut.s0_valid) begin
          assert (dut.s0_op == ref_lo.s0_op);
          assert (dut.s0_w64 == ref_lo.s0_w64);
          assert (dut.s0_op inside {vec_pkg::VS_MS, vec_pkg::VS_CL, vec_pkg::VS_CH});
          if (dut.s0_w64) begin
            assert (dut.s0_vd == ref_lo.s0_vd);
            assert (dut.s0_vs2 == ref_lo.s0_vs2);
            assert (dut.s0_vs1 == ref_lo.s0_vs1);
          end else begin
            assert (ref_hi.s0_op == dut.s0_op && !ref_hi.s0_w64);
            assert (dut.s0_vd == {ref_hi.s0_vd[127:0], ref_lo.s0_vd[127:0]});
            assert (dut.s0_vs2 == {ref_hi.s0_vs2[127:0], ref_lo.s0_vs2[127:0]});
            assert (dut.s0_vs1 == {ref_hi.s0_vs1[127:0], ref_lo.s0_vs1[127:0]});
          end
        end

        assert (dut.s1_valid == ref_lo.s1_valid);
        assert (ref_hi.s1_valid == (dut.s1_valid && !dut.s1_w64));
        if (dut.s1_valid) begin
          assert (dut.s1_op == ref_lo.s1_op);
          assert (dut.s1_w64 == ref_lo.s1_w64);
          assert (dut.s1_op inside {vec_pkg::VS_MS, vec_pkg::VS_CL, vec_pkg::VS_CH});
          if (!dut.s1_w64) assert (ref_hi.s1_op == dut.s1_op && !ref_hi.s1_w64);
          assert (dut.s1_r.a == pack_w(ref_lo.s1_r.a, ref_hi.s1_r.a, dut.s1_w64));
          assert (dut.s1_r.b == pack_w(ref_lo.s1_r.b, ref_hi.s1_r.b, dut.s1_w64));
          assert (dut.s1_r.c == pack_w(ref_lo.s1_r.c, ref_hi.s1_r.c, dut.s1_w64));
          assert (dut.s1_r.d == pack_w(ref_lo.s1_r.d, ref_hi.s1_r.d, dut.s1_w64));
          assert (dut.s1_r.e == pack_w(ref_lo.s1_r.e, ref_hi.s1_r.e, dut.s1_w64));
          assert (dut.s1_r.f == pack_w(ref_lo.s1_r.f, ref_hi.s1_r.f, dut.s1_w64));
          assert (dut.s1_r.g == pack_w(ref_lo.s1_r.g, ref_hi.s1_r.g, dut.s1_w64));
          assert (dut.s1_r.h == pack_w(ref_lo.s1_r.h, ref_hi.s1_r.h, dut.s1_w64));
          assert (dut.s1_r.wk1 == pack_w(ref_lo.s1_r.wk1, ref_hi.s1_r.wk1, dut.s1_w64));
          assert (dut.s1_r.s0 == pack_w(ref_lo.s1_r.s0, ref_hi.s1_r.s0, dut.s1_w64));
          assert (dut.s1_r.s1 == pack_w(ref_lo.s1_r.s1, ref_hi.s1_r.s1, dut.s1_w64));
          assert (dut.s1_r.maj == pack_w(ref_lo.s1_r.maj, ref_hi.s1_r.maj, dut.s1_w64));
          assert (dut.s1_r.ch == pack_w(ref_lo.s1_r.ch, ref_hi.s1_r.ch, dut.s1_w64));
          assert (dut.s1_r.hwk == pack_w(ref_lo.s1_r.hwk, ref_hi.s1_r.hwk, dut.s1_w64));
          for (int k = 0; k < 4; k++) begin
            assert (dut.s1_m16[k] == pack_w(ref_lo.s1_m16[k], ref_hi.s1_m16[k], dut.s1_w64));
            assert (dut.s1_m17[k] == pack_w(ref_lo.s1_m17[k], ref_hi.s1_m17[k], dut.s1_w64));
          end
          assert (dut.s1_w2 == pack_w(ref_lo.s1_w2, ref_hi.s1_w2, dut.s1_w64));
          assert (dut.s1_w3 == pack_w(ref_lo.s1_w3, ref_hi.s1_w3, dut.s1_w64));
          assert (dut.s1_w11 == pack_w(ref_lo.s1_w11, ref_hi.s1_w11, dut.s1_w64));
          assert (dut.s1_w12 == pack_w(ref_lo.s1_w12, ref_hi.s1_w12, dut.s1_w64));
          assert (dut.s1_sg3 == pack_w(ref_lo.s1_sg3, ref_hi.s1_sg3, dut.s1_w64));
          assert (dut.s1_sg4 == pack_w(ref_lo.s1_sg4, ref_hi.s1_sg4, dut.s1_w64));
        end

        assert (dut.s2_valid == ref_lo.s2_valid);
        assert (ref_hi.s2_valid == (dut.s2_valid && !dut.s2_w64));
        if (dut.s2_valid) begin
          assert (dut.s2_op == ref_lo.s2_op);
          assert (dut.s2_w64 == ref_lo.s2_w64);
          assert (dut.s2_op inside {vec_pkg::VS_MS, vec_pkg::VS_CL, vec_pkg::VS_CH});
          if (!dut.s2_w64) assert (ref_hi.s2_op == dut.s2_op && !ref_hi.s2_w64);
          assert (dut.s2_a1 == pack_w(ref_lo.s2_a1, ref_hi.s2_a1, dut.s2_w64));
          assert (dut.s2_e1 == pack_w(ref_lo.s2_e1, ref_hi.s2_e1, dut.s2_w64));
          assert (dut.s2_a == pack_w(ref_lo.s2_a, ref_hi.s2_a, dut.s2_w64));
          assert (dut.s2_b == pack_w(ref_lo.s2_b, ref_hi.s2_b, dut.s2_w64));
          assert (dut.s2_c == pack_w(ref_lo.s2_c, ref_hi.s2_c, dut.s2_w64));
          assert (dut.s2_e == pack_w(ref_lo.s2_e, ref_hi.s2_e, dut.s2_w64));
          assert (dut.s2_f == pack_w(ref_lo.s2_f, ref_hi.s2_f, dut.s2_w64));
          assert (dut.s2_g == pack_w(ref_lo.s2_g, ref_hi.s2_g, dut.s2_w64));
          assert (dut.s2_wk1 == pack_w(ref_lo.s2_wk1, ref_hi.s2_wk1, dut.s2_w64));
          assert (dut.s2_w16 == pack_w(ref_lo.s2_w16, ref_hi.s2_w16, dut.s2_w64));
          assert (dut.s2_w17 == pack_w(ref_lo.s2_w17, ref_hi.s2_w17, dut.s2_w64));
          assert (dut.s2_r18 == pack_w(ref_lo.s2_r18, ref_hi.s2_r18, dut.s2_w64));
          assert (dut.s2_r19 == pack_w(ref_lo.s2_r19, ref_hi.s2_r19, dut.s2_w64));
        end

        assert (dut.s3_valid == ref_lo.s3_valid);
        assert (ref_hi.s3_valid == (dut.s3_valid && !dut.s3_w64));
        if (dut.s3_valid) begin
          assert (dut.s3_op == ref_lo.s3_op);
          assert (dut.s3_w64 == ref_lo.s3_w64);
          assert (dut.s3_op inside {vec_pkg::VS_MS, vec_pkg::VS_CL, vec_pkg::VS_CH});
          if (!dut.s3_w64) assert (ref_hi.s3_op == dut.s3_op && !ref_hi.s3_w64);
          assert (dut.s3_a1 == pack_w(ref_lo.s3_a1, ref_hi.s3_a1, dut.s3_w64));
          assert (dut.s3_e1 == pack_w(ref_lo.s3_e1, ref_hi.s3_e1, dut.s3_w64));
          assert (dut.s3_s0 == pack_w(ref_lo.s3_s0, ref_hi.s3_s0, dut.s3_w64));
          assert (dut.s3_s1 == pack_w(ref_lo.s3_s1, ref_hi.s3_s1, dut.s3_w64));
          assert (dut.s3_maj == pack_w(ref_lo.s3_maj, ref_hi.s3_maj, dut.s3_w64));
          assert (dut.s3_ch == pack_w(ref_lo.s3_ch, ref_hi.s3_ch, dut.s3_w64));
          assert (dut.s3_gwk == pack_w(ref_lo.s3_gwk, ref_hi.s3_gwk, dut.s3_w64));
          assert (dut.s3_c == pack_w(ref_lo.s3_c, ref_hi.s3_c, dut.s3_w64));
          assert (dut.s3_w16 == pack_w(ref_lo.s3_w16, ref_hi.s3_w16, dut.s3_w64));
          assert (dut.s3_w17 == pack_w(ref_lo.s3_w17, ref_hi.s3_w17, dut.s3_w64));
          assert (dut.s3_sg16 == pack_w(ref_lo.s3_sg16, ref_hi.s3_sg16, dut.s3_w64));
          assert (dut.s3_sg17 == pack_w(ref_lo.s3_sg17, ref_hi.s3_sg17, dut.s3_w64));
          assert (dut.s3_r18 == pack_w(ref_lo.s3_r18, ref_hi.s3_r18, dut.s3_w64));
          assert (dut.s3_r19 == pack_w(ref_lo.s3_r19, ref_hi.s3_r19, dut.s3_w64));
        end

        assert (dut_v == lo_v);
        assert (hi_v == (dut_v && !out_w64_q));
        if (dut_v) begin
          if (out_w64_q)
            assert (dut_y == lo_y);
            else assert (dut_y == {hi_y[127:0], lo_y[127:0]});
        end
      end
    end

    always_ff @(posedge i_clk) begin
      if (seen && !i_rst) begin
        cover (dut_v && !out_w64_q && out_op_q == vec_pkg::VS_MS &&
               dut_y[127:0] != '0 && dut_y[255:128] != '0 &&
               dut_y[127:0] != dut_y[255:128]);
        cover (dut_v && !out_w64_q && out_op_q == vec_pkg::VS_CL && carry_cut_out &&
               dut_y[127:0] != '0 && dut_y[255:128] != '0 &&
               dut_y[127:0] != dut_y[255:128]);
        cover (dut_v && !out_w64_q && out_op_q == vec_pkg::VS_CH && carry_cut_out &&
               dut_y[127:0] != '0 && dut_y[255:128] != '0 &&
               dut_y[127:0] != dut_y[255:128]);
        cover (dut_v && out_w64_q && out_op_q == vec_pkg::VS_MS && dut_y != '0);
        cover (dut_v && out_w64_q && out_op_q == vec_pkg::VS_CL && carry_cut_out && dut_y != '0);
        cover (dut_v && out_w64_q && out_op_q == vec_pkg::VS_CH && carry_cut_out && dut_y != '0);
      end
    end
  end
endmodule
