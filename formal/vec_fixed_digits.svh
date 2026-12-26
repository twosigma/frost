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

// Prove the two combinational product equations on an unmodified
// instance, including the first edge where the source registers are
// independent and arbitrary. In the executor replace only these two
// arrays of products by fresh values. Every concrete product sequence
// is included. The operand checks below establish the architectural
// inputs for each sampled product, including the mixed-sign swap.
vec_mul_lane certificate (
    .i_clk(clk),
    .i_rst(rst),
    .i_valid(1'b1),
    .i_op(dut.mul_op),
    .i_sew(vec_pkg::sew_e'(S)),
    .i_x(a[63:0]),
    .i_y(b[63:0]),
    .i_z(c[63:0]),
    .o_valid(),
    .o_result(),
    .o_wide()
);
always @(posedge clk) begin
  for (int k = 0; k < 4; k++)
  assert (certificate.m_comb[k] == $signed(certificate.sa_ax[k]) * $signed(certificate.sa_ay[k]));
  for (int k = 0; k < 8; k++)
  assert (certificate.p8_comb[16*k+:16] == 16'($signed(
      certificate.sa_a8x[k]
  ) * $signed(
      certificate.sa_a8y[k]
  )));
end
// Each p8 output above is the low 16 bits of a 9x9 signed product.
// One arbitrary pair on the first edge suffices to check all combinations
// of signed and unsigned bytes, including the reversed mixed-sign product.
if (DOT_PARTIALS) begin : g_byte_lemma
  wire signed [8:0] x = certificate.sa_a8x[0];
  wire signed [8:0] y = certificate.sa_a8y[0];
  wire [15:0] p = certificate.p8_comb[15:0];
  always @(posedge clk)
    if (rst) begin
      assert (byte_product(x, y) == byte_product(y, x));
      if (x >= 0 && y >= 0) assert (byte_product(x, y) == {2'b0, p});
      if (x >= -128 && y >= -128 && (x <= 127 || y <= 127))
        assert (byte_product(x, y) == $signed(p));
    end
end
`define MUL dut.u_mul
logic [255:0] products;
logic second;
wire frac = integer_form && f == 39;
wire sign_x = frac || f == 58 || f == 59 || f == 61 || f == 62;
wire sign_y = frac || f == 59 || f == 61 || f == 63;
wire [63:0] aa = wide && second ? a[127:64] : a[63:0];
wire [63:0] bb = wide && second && !vx ? b[127:64] : b[63:0];
logic [127:0] beat;
wire signed [65:0] quad[4];
for (genvar k = 0; k < 4; k++) begin : g_quad
  assign quad[k] = `MUL.m_comb[k];
end
always_comb begin
  beat = 0;
  if (dot || W == 8) begin
    beat = `MUL.p8_comb;
  end else if (W == 64) begin
    beat = {64'b0, quad[0][63:0]} + (128'($signed(quad[1])) << 64) +
        (128'($signed(quad[2])) << 32) + (128'($signed(quad[3])) << 32);
  end else begin
    for (int k = 0; k < 64 / W; k++) beat[2*W*k+:2*W] = (2 * W)'(quad[k]);
  end
end
always @(posedge clk) begin
  if (rst) second <= 0;
  else if (`MUL.sa_valid) begin
    assert ((wide || frac || dot) && `MUL.sa_sew == S);
    if (wide) second <= 1;
    if (second) products[255:128] <= beat;
    else products[127:0] <= beat;
    if (DOT_PARTIALS) begin
      for (int j = 0; j < 4; j++) begin
        assert ($signed(`MUL.sa_a8x[j]) == ext(a >> (8 * j), 8, f == 42 || f == 44));
        assert ($signed(`MUL.sa_a8y[j]) == ext(b >> (8 * j), 8, f == 44 || f == 46));
      end
    end else if (W == 64) begin
      assert (`MUL.sa_ax[0] == {1'b0, aa[31:0]} && `MUL.sa_ax[2] == `MUL.sa_ax[0]);
      assert (`MUL.sa_ay[0] == {1'b0, bb[31:0]} && `MUL.sa_ay[3] == `MUL.sa_ay[0]);
      assert (`MUL.sa_ax[1] == {aa[63], aa[63:32]} && `MUL.sa_ax[3] == `MUL.sa_ax[1]);
      assert (`MUL.sa_ay[1] == {bb[63], bb[63:32]} && `MUL.sa_ay[2] == `MUL.sa_ay[1]);
    end else begin
      for (int k = 0; k < 64 / W; k++)
      if (wide || (frac && k == 0)) begin
        logic signed [128:0] x, y;
        x = ext(128'(aa) >> (k * W), W, sign_x);
        y = ext(128'(bb) >> (vx ? 0 : k * W), W, sign_y);
        if (W == 8) begin
          assert ($signed(`MUL.sa_a8x[k]) == (f == 63 ? y : x));
          assert ($signed(`MUL.sa_a8y[k]) == (f == 63 ? x : y));
        end else begin
          assert ($signed(`MUL.sa_ax[k]) == (f == 63 ? y : x));
          assert ($signed(`MUL.sa_ay[k]) == (f == 63 ? x : y));
        end
      end
    end
  end
end
`undef MUL

// Euclidean radix-4 division of the two magnitudes. Fast paths and
// power-of-two divisors verify their algebraic identities directly;
// general divisions verify the alignment preload and match every radix-4
// step against two independent radix-2 restoring division steps. The
// signed quotient, signed remainder and division by zero are checked at
// retirement.
`define DIV dut.u_div
localparam logic [2:0] DivIdle  = 3'd0;
localparam logic [2:0] DivPrep  = 3'd1;
localparam logic [2:0] DivAlign = 3'd2;
localparam logic [2:0] DivRun   = 3'd3;
localparam logic [2:0] DivSign  = 3'd4;
wire signed [128:0] dividend = ext(a, W, f[0]);
wire signed [128:0] divisor = ext(b, W, f[0]);
wire [63:0] num = dividend < 0 ? -dividend : dividend;
wire [63:0] den = divisor < 0 ? -divisor : divisor;
logic [63:0] quo_mag, rem_mag;
logic [ 6:0] left;
wire  [63:0] clz_a_msb = 64'd1 << (6'd63 - `DIV.lz_dividend);
wire  [63:0] clz_b_msb = 64'd1 << (6'd63 - `DIV.lz_divisor);
wire  [ 6:0] pow2_k = 7'd64 - {1'b0, `DIV.align_shift_q};
wire  [63:0] pow2_q = `DIV.align_shifted[127:64];
wire  [63:0] pow2_r = num & `DIV.remainder_q;
wire  [64:0] r2_num0 = {rem_mag, quo_mag[63]};
wire  [64:0] r2_diff0 = r2_num0 - {1'b0, den};
wire         r2_bit0 = !r2_diff0[64];
wire  [63:0] r2_rem0 = r2_bit0 ? r2_diff0[63:0] : r2_num0[63:0];
wire  [64:0] r2_num1 = {r2_rem0, quo_mag[62]};
wire  [64:0] r2_diff1 = r2_num1 - {1'b0, den};
wire         r2_bit1 = !r2_diff1[64];
wire  [63:0] r2_rem1 = r2_bit1 ? r2_diff1[63:0] : r2_num1[63:0];
always @(posedge clk) begin
  if (rst) left <= 0;
  else begin
    assert (`DIV.state_q <= DivSign);
    assert (`DIV.busy_q == (`DIV.state_q != DivIdle));
    if (`DIV.i_valid) begin
      assert (divop && !`DIV.busy_q && left == 0);
      assert (`DIV.i_signed == f[0] && `DIV.i_rem == f[1]);
      assert (`DIV.i_a == dividend[63:0] && `DIV.i_b == divisor[63:0]);
    end else if (`DIV.state_q == DivPrep) begin
      assert (`DIV.dividend_q == dividend[63:0]);
      assert (`DIV.dividend_mag_q == num && `DIV.d1_q == den);
      if (den == 64'd0) begin
        assert (`DIV.is_prep_done);
        quo_mag <= '1;
        rem_mag <= num;
      end else if (num < den) begin
        assert (`DIV.is_prep_done);
        quo_mag <= 64'd0;
        rem_mag <= num;
      end else if (den == 64'd1) begin
        assert (`DIV.is_prep_done);
        quo_mag <= num;
        rem_mag <= 64'd0;
      end else if (num == den) begin
        assert (`DIV.is_prep_done);
        quo_mag <= 64'd1;
        rem_mag <= 64'd0;
      end else begin
        assert (!`DIV.is_prep_done);
        assert ((num & ~(clz_a_msb - 64'd1)) == clz_a_msb);
        assert ((den & ~(clz_b_msb - 64'd1)) == clz_b_msb);
      end
    end else if (`DIV.state_q == DivAlign) begin
      assert (`DIV.dividend_mag_q == num && `DIV.d1_q == den);
      if (`DIV.pow2_q) begin
        assert (pow2_k >= 7'd1 && pow2_k <= 7'd63);
        assert (den == (64'd1 << pow2_k[5:0]));
        assert (`DIV.remainder_q == (den - 64'd1));
        assert (((pow2_q << pow2_k[5:0]) | pow2_r) == num && pow2_r < den);
        quo_mag <= pow2_q;
        rem_mag <= pow2_r;
      end else begin
        assert (`DIV.d2_q == {den, 1'b0});
        assert (`DIV.d3_q == ({1'b0, den, 1'b0} + {2'b0, den}));
        assert (`DIV.align_shift_q[0] == 1'b0);
        assert ({1'b0, `DIV.align_shift_q} + ({2'b0, `DIV.steps_left_q} + 7'd1) * 7'd2 == 7'd64);
        assert (`DIV.align_shifted[127:64] < den);
        assert ((`DIV.align_shifted >> `DIV.align_shift_q) == {64'd0, num});
        quo_mag <= `DIV.align_shifted[63:0];
        rem_mag <= `DIV.align_shifted[127:64];
        left    <= {2'b0, `DIV.steps_left_q} + 7'd1;
      end
    end else if (`DIV.state_q == DivRun) begin
      assert (left != 0 && {2'b0, `DIV.steps_left_q} + 7'd1 == left);
      assert (`DIV.d1_q == den && `DIV.quotient_q == quo_mag && `DIV.remainder_q == rem_mag);
      assert (rem_mag < den);
      assert (`DIV.q_digit == {r2_bit0, r2_bit1} && `DIV.next_remainder == r2_rem1);
      assert (r2_rem1 < den);
      quo_mag <= {quo_mag[61:0], r2_bit0, r2_bit1};
      rem_mag <= r2_rem1;
      left    <= left - 7'd1;
    end else if (`DIV.state_q == DivSign) begin
      assert (left == 0);
      assert (`DIV.quotient_q == quo_mag && `DIV.remainder_q == rem_mag && rem_mag < den);
    end
  end
end
`undef DIV
