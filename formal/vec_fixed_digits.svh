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

// Euclidean long division of the two magnitudes. Each step consumes
// the next dividend bit and leaves a residual strictly below the divisor.
// The proof checks all 64 steps, even for a narrow element. The signed
// quotient, signed remainder and division by zero are checked at retirement.
`define DIV dut.u_div
wire signed [128:0] dividend = ext(a, W, f[0]);
wire signed [128:0] divisor = ext(b, W, f[0]);
wire [63:0] num = dividend < 0 ? -dividend : dividend;
wire [63:0] den = divisor < 0 ? -divisor : divisor;
logic [63:0] quo_mag, rem_mag;
logic [6:0] left;
// Check a single step against the last checked registers. The first
// step checks the original dividend. Each subsequent comparison ties
// both outputs to the Euclidean recurrence on the previous edge.
wire [64:0] numerator = {`DIV.remainder_q, `DIV.quotient_q[63]};
wire [64:0] difference = numerator - {1'b0, `DIV.divisor_q};
wire one = !difference[64];
always @(posedge clk) begin
  if (rst) left <= 0;
  else begin
    assert (`DIV.busy_q == (left != 0));
    if (`DIV.i_valid) begin
      assert (divop && left == 0);
      quo_mag <= num;
      rem_mag <= 0;
      left <= 64;
    end else if (left != 0) begin
      assert (`DIV.count_q + left == 64);
      assert (`DIV.divisor_q == den && `DIV.quotient_q == quo_mag && `DIV.remainder_q == rem_mag);
      quo_mag <= {`DIV.quotient_q[62:0], one};
      rem_mag <= one ? difference : numerator;
      left <= left - 1;
    end
  end
end
`undef DIV
