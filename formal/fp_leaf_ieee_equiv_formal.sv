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

// Independent integer oracle. Normalize with the binary point at bit 64.
// Compare a single owned result, including the precision-only rounding at
// the normal boundary. Kind 0..5 = F2I, I2F, F2F, div/root, estimate, scalar.
module fp_leaf_ieee_equiv_formal #(
    parameter int K = 0,
    parameter int W = 32,
    parameter int IW = 32,
    parameter int DW = 64,
    parameter bit COVER_MODE = 0,
    parameter bit SCALAR_ROOT = 0
) (
    input logic clk,
    input logic [63:0] x,
    y,
    input logic signed_int,
    root,
    input logic [2:0] rm
);
  localparam int E = W == 16 ? 5 : W == 32 ? 8 : 11;
  localparam int F = W - 1 - E, B = (1 << (E - 1)) - 1;
  // For the scalar divide witnesses use 1/1, 1/3 and min-normal/3
  // to exercise exact, inexact, and tiny inexact writeback; for scalar root
  // use 4.0, 9.0, 2.0 and -1.0 to exercise power-of-4, exact, inexact, and NV.
  if (COVER_MODE && K == 5 && W == 64 && !SCALAR_ROOT) begin : g_examples
    always @(posedge clk) begin
      assume (x == 64'h3ff0000000000000 || x == 64'h0010000000000000);
      assume (y == 64'h3ff0000000000000 || y == 64'h4008000000000000);
      assume (rm == 0);
    end
  end else if (COVER_MODE && K == 5 && W == 64 && SCALAR_ROOT) begin : g_sqrt_examples
    always @(posedge clk) begin
      assume (x == 64'h4010000000000000 || x == 64'h4022000000000000 ||
              x == 64'h4000000000000000 || x == 64'hbff0000000000000);
      assume (rm == 0);
    end
  end
  localparam int D = K == 2 ? DW : W;
  localparam int DE = D == 16 ? 5 : D == 32 ? 8 : 11;
  localparam int DF = D - 1 - DE, DB = (1 << (DE - 1)) - 1;
  localparam logic [D-1:0] Inf = {1'b0, {DE{1'b1}}, {DF{1'b0}}};
  localparam logic [D-1:0] Nan = Inf | (D'(1) << (DF - 1));
  // Nearest integer to 256/x - 128 for midpoints of 128 equal bins
  // on [1,2), or 256/sqrt(x) - 128 for 64 bins each on [2,4), [1,2).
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
  logic [6:0] cycle = 0;
  // Hold the symbolic transaction across all phases, including retirement.
  // read_slang leaves undriven anyconst wires free to change each cycle.
  always @(posedge clk) if (cycle != 0) assume ($stable({x, y, signed_int, root, rm}));

  wire rst = cycle == 0, go = cycle == 1;
  logic valid, seen;
  logic [ 4:0] flags;
  logic [63:0] result;
  if (K == 0) begin : g_f2i
    logic [IW-1:0] r;
    vec_f2i #(
        .EXP (E),
        .FRAC(F),
        .IW  (IW)
    ) u (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(go),
        .i_signed(signed_int),
        .i_rm(rm),
        .i_a(x[W-1:0]),
        .o_valid(valid),
        .o_result(r),
        .o_flags(flags)
    );
    assign result = 64'(r);
  end else if (K == 1) begin : g_i2f
    logic [W-1:0] r;
    vec_i2f #(
        .EXP (E),
        .FRAC(F),
        .IW  (IW)
    ) u (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(go),
        .i_signed(signed_int),
        .i_rm(rm),
        .i_a(x[IW-1:0]),
        .o_valid(valid),
        .o_result(r),
        .o_flags(flags)
    );
    assign result = 64'(r);
  end else if (K == 2) begin : g_f2f
    logic [D-1:0] r;
    vec_f2f #(
        .SEXP (E),
        .SFRAC(F),
        .DEXP (DE),
        .DFRAC(DF)
    ) u (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(go),
        .i_rm(rm),
        .i_a(x[W-1:0]),
        .o_valid(valid),
        .o_result(r),
        .o_flags(flags)
    );
    assign result = 64'(r);
  end else if (K == 3) begin : g_divsqrt
    logic [W-1:0] r;
    vec_fdivsqrt #(
        .EXP (E),
        .FRAC(F)
    ) u (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(go),
        .o_ready(),
        .o_ready_next(),
        .i_sqrt(root),
        .i_rm(rm),
        .i_a(x[W-1:0]),
        .i_b(y[W-1:0]),
        .o_valid(valid),
        .o_result(r),
        .o_flags(flags)
    );
    assign result = 64'(r);
  end else if (K == 4) begin : g_estimate
    logic [W-1:0] r;
    vec_fp_estimate #(
        .EXP (E),
        .FRAC(F)
    ) u (
        .i_clk(clk),
        .i_rst(rst),
        .i_valid(go),
        .i_rsqrt(root),
        .i_rm(rm),
        .i_a(x[W-1:0]),
        .o_ready(),
        .o_ready_next(),
        .o_valid(valid),
        .o_result(r),
        .o_flags(flags)
    );
    assign result = 64'(r);
  end else begin : g_scalar
    fp_div_unit u (
        .i_clk(clk),
        .i_rst_n(!rst),
        .i_start(go),
        .i_op(SCALAR_ROOT ? (W == 64 ? riscv_pkg::FSQRT_D : riscv_pkg::FSQRT_S) :
              (W == 64 ? riscv_pkg::FDIV_D : riscv_pkg::FDIV_S)),
        .i_half(W == 16),
        .i_rm(rm),
        .i_src1(x),
        .i_src2(y),
        .i_kill(1'b0),
        .o_idle(),
        .o_done(valid),
        .o_result(result),
        .o_flags(flags)
    );
  end

  localparam logic [63:0] Box = W == 16 ? {{48{1'b1}}, 16'b0} : W == 32 ? {{32{1'b1}}, 32'b0} : 0;
  function automatic logic boxed(input logic [63:0] v);
    boxed = (v & Box) == Box;
  endfunction

  function automatic logic [64:0] rounded(input logic [64:0] v, input integer shift,
                                          input logic tail, input logic neg,
                                          input logic [2:0] mode);
    logic [64:0] m;
    logic guard_bit, below;
    m = v >> shift;
    guard_bit = shift <= 65 && shift > 0 && v[shift-1];
    below = tail || (shift > 1 && |(v & ((65'd1 << (shift - 1)) - 1)));
    case (mode)
      0: rounded = m + (guard_bit && (below || m[0]));
      2: rounded = m + (neg && (guard_bit || below));
      3: rounded = m + (!neg && (guard_bit || below));
      4: rounded = m + guard_bit;
      5: rounded = m | (guard_bit || below);
      default: rounded = m;
    endcase
  endfunction

  `include "fp_ieee_digits.svh"

  function automatic logic [68:0] oracle(input logic [63:0] ax, input logic [63:0] bx);
    logic [W-1:0] a, b;
    logic [64:0] av, bv, m, q, limit;
    logic [D-1:0] r;
    logic [ 63:0] z;
    logic [  4:0] fl;
    logic neg, az, bz, ai, bi, an, bn, asn, bsn, tail, nx, tiny, finite, op_root;
    logic [6:0] idx;
    integer ea, eb, e, s, ec, biased;
    op_root = (K == 5) ? SCALAR_ROOT : root;
    a = ax[W-1:0];
    b = bx[W-1:0];
    // A scalar register holds a narrow value below a box of ones.
    if (K == 5 && !boxed(ax)) a = W'(Nan);
    if (K == 5 && !boxed(bx)) b = W'(Nan);
    ea  = int'(a[F+:E]);
    eb  = int'(b[F+:E]);
    az  = !a[W-2:0];
    bz  = !b[W-2:0];
    ai  = ea == 2 * B + 1 && !a[F-1:0];
    bi  = eb == 2 * B + 1 && !b[F-1:0];
    an  = ea == 2 * B + 1 && !ai;
    bn  = eb == 2 * B + 1 && !bi;
    asn = an && !a[F-1];
    bsn = bn && !b[F-1];
    neg = a[W-1];
    av  = 65'({ea != 0, a[F-1:0]});
    bv  = 65'({eb != 0, b[F-1:0]});
    ea  = (ea ? ea : 1) - B - F;
    eb  = (eb ? eb : 1) - B - F;
    if (K == 1) begin
      neg = signed_int && ax[IW-1];
      av  = 65'(neg ? IW'(-ax) : ax[IW-1:0]);
      ea  = 0;
    end
    for (int i = 0; i < 64; i++) begin
      if (!av[64]) begin
        av = av << 1;
        ea = ea - 1;
      end
      if (!bv[64]) begin
        bv = bv << 1;
        eb = eb - 1;
      end
    end
    ea = ea + 64;
    eb = eb + 64;
    e = ea;
    q = av;
    fl = 0;
    tail = 0;
    if (K == 3 || K == 5) begin
      ea = exponent(a);
      eb = exponent(b);
      e  = op_root ? (ea >>> 1) : ea - eb - int'(normalized(a) < normalized(b));
      if (!op_root) neg = neg ^ b[W-1];
      q = digits;
      tail = residue;
    end
    finite = rm == 1 || (rm == 2 && !neg) || (rm == 3 && neg) || rm == 5;
    s = 64 - DF;
    m = rounded(q, s, tail, neg, rm);
    // Widen the carry to signed int before comparing against signed Emin.
    tiny = e + int'(m[DF+1]) < 1 - DB;
    ec = e < 1 - DB ? 1 - DB : e;
    s = s + ec - e;
    nx = tail || |(q & ((65'd1 << s) - 1));
    m = rounded(q, s, tail, neg, rm);
    biased = m[DF+1] ? ec + DB + 1 : m[DF] ? ec + DB : 0;
    r = {neg, DE'(biased), m[DF-1:0]};
    fl = {3'b0, nx && tiny, nx};
    if (biased > 2 * DB) begin
      r  = (Inf - finite) | (D'(neg) << (D - 1));
      fl = 5;
    end
    if (K == 4) begin
      biased = ea + B;
      idx = root ? {biased[0], av[63:58]} : av[63:57];
      biased = root ? (3 * B - 1 - biased) >>> 1 : 2 * B - 1 - biased;
      m = {1'b1, root ? Rsq[7*idx+:7] : Rec[7*idx+:7]} << (DF - 7);
      fl = 0;
      if (biased > 2 * B) begin
        r  = (Inf - finite) | (D'(neg) << (D - 1));
        fl = 5;
      end else if (biased <= 0) r = (D'(neg) << (D - 1)) | D'(m >> (1 - biased));
      else r = {neg, DE'(biased), m[DF-1:0]};
    end
    if (K == 2 || K == 4 || ((K == 3 || K == 5) && op_root)) begin
      if (an || (K != 2 && op_root && neg && !az)) begin
        r  = Nan;
        fl = {asn || !an, 4'b0};
      end else if (ai || az) begin
        r  = (D'(neg) << (D - 1)) | ((ai ^ (K == 4)) ? Inf : 0);
        fl = (K == 4 && az) ? 8 : 0;
      end
    end
    if ((K == 3 || K == 5) && !op_root) begin
      if (an || bn || (az && bz) || (ai && bi)) begin
        r  = Nan;
        fl = {asn || bsn || !(an || bn), 4'b0};
      end else if (ai || bi || az || bz) begin
        r  = (D'(neg) << (D - 1)) | ((ai || bz) ? Inf : 0);
        fl = bz && !ai ? 8 : 0;
      end
    end
    z = 64'(r);
    if (K == 5) z |= Box;
    if (K == 0) begin
      limit = 65'd1 << (IW - signed_int);
      s = 64 - ea;
      m = rounded(av, s, 0, neg, rm);
      fl = |(av & ((65'd1 << s) - 1));
      if (an || ai || ea >= IW || (neg ? m > (signed_int ? limit : 0) : m >= limit)) begin
        fl = 16;
        m  = neg && !an ? (signed_int ? limit : 0) : limit - 1;
      end else if (neg) m = -m;
      z = 64'(m[IW-1:0]);
    end
    oracle = {fl, z};
  endfunction
  always @(posedge clk) begin
    assume (rm <= 4 || (K == 2 && W > D && rm == 5));
    if (cycle < 72) cycle <= cycle + 1;
    if (rst) seen <= 0;
    else begin
      if (valid) begin
        assert (!seen && {flags, result} == oracle(x, y));
        seen <= 1;
      end
      if (cycle == 70) assert (seen);
      if (K == 3 || (K == 5 && !SCALAR_ROOT)) begin
        cover (valid && flags[1] && flags[0]);
        cover (valid && flags[0] && !flags[1] && !flags[2]);
      end
      if (K == 5 && SCALAR_ROOT) begin
        cover (valid && flags[0] && !flags[1] && !flags[2]);
        cover (valid && flags[4]);
      end
      cover (valid && flags == 0);
      if (K != 1 || IW > F + 1) cover (valid && flags != 0);
    end
  end
endmodule
