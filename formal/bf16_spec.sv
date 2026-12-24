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

// An exact finite term uses units of 2**-266. No host floating point,
// sticky alignment, RTL unpacker or instruction helpers enter this model.
package bf16_spec;
  typedef logic [523:0] magnitude_t;
  typedef logic [36:0] answer_t;  // zero-extended result followed by NV DZ OF UF NX

  function automatic int exponent(input logic [7:0] e);
    return (e == 0 ? 1 : int'(e)) - 127;
  endfunction

  function automatic logic [25:0] rounded(input magnitude_t x, input int shift, input logic neg,
                                          input logic [2:0] rm);
    logic [24:0] q;
    magnitude_t rest, half;
    logic up;
    q = shift > 0 ? 25'(x >> shift) : 25'(x << -shift);
    rest = shift > 0 ? x - (524'(q) << shift) : '0;
    half = shift > 0 ? 524'd1 << (shift - 1) : '0;
    case (rm)
      0: up = rest > half || (rest == half && q[0]);
      2: up = neg;
      3: up = !neg;
      4: up = rest >= half;
      default: up = 0;
    endcase
    return {q + 25'(up && |rest), |rest};
  endfunction

  function automatic answer_t finite(input magnitude_t x, input logic neg, input logic narrow,
                                     input logic [2:0] rm, input int scale = 0);
    int h, p, unbiased;
    logic [24:0] unlimited, stored;
    logic inexact, ignored, outward;
    logic [31:0] result;
    h = -266;
    for (int i = 0; i < 524; i++) if (x[i]) h = i - 266;
    p = narrow ? 8 : 24;
    // The tininess decision and the stored precision both start from x.
    {unlimited, ignored} = rounded(x, h + 267 - p, neg, rm);
    {stored, inexact} = rounded(x, (h < -126 ? -126 : h) + 267 - p, neg, rm);
    // A nonzero scale is used only for a normal input rebased to
    // h = -126. Neither precision has lost bits to the exponent floor,
    // so restoring the scale commutes with both roundings.
    h += scale;
    unbiased = h + int'(unlimited[p]);
    outward  = rm == 0 || rm == 4 || (rm == 2 && neg) || (rm == 3 && !neg);
    result   = 32'(neg) << (narrow ? 15 : 31);
    if (unbiased > 127) begin
      result |= (narrow ? 32'h7f80 : 32'h7f800000) - 32'(!outward);
      return {result, 5'b00101};
    end
    // Include the hidden bit in the sum, so a carry increments the exponent.
    result |= 32'(stored) + ((h > -126 ? h + 126 : 0) << (p - 1));
    return {result, 3'b0, inexact && unbiased < -126, inexact};
  endfunction

  function automatic answer_t convert(input logic [31:0] src, input logic narrow,
                                      input logic [2:0] rm);
    logic [31:0] x;
    magnitude_t mag;
    x = narrow ? src : {src[15:0], 16'b0};
    if (&x[30:23]) begin
      if (|x[22:0]) return {narrow ? 32'h7fc0 : 32'h7fc00000, !x[22], 4'b0};
      return {narrow ? x >> 16 : x, 5'b0};
    end
    // Factor out the known power of two instead of shifting a single
    // significand across the whole accumulator and finding it again.
    // 2**-149 is bit 117 in units of 2**-266. Subnormals and zero
    // already have this spacing and keep scale zero.
    mag = 524'({|x[30:23], x[22:0]}) << 117;
    return finite(mag, x[31], narrow, rm, exponent(x[30:23]) + 126);
  endfunction

  // A product and an addend, each an integer times a power of two.
  typedef struct packed {
    logic sp, sc;
    logic [15:0] mp;
    logic [23:0] mc;
    logic [9:0] ep, ec;  // units of 2**-266
  } terms_t;

  typedef struct packed {
    logic neg;
    magnitude_t mag;
  } exact_t;

  // The signed sum of two placed magnitudes, as a sign and a magnitude. Equal
  // signs add. Otherwise the smaller magnitude is taken from the larger. An
  // exact zero keeps a common sign and is otherwise negative only in RDN.
  function automatic exact_t exact_sum(input magnitude_t p, input magnitude_t c, input logic sp,
                                       input logic sc, input logic [2:0] rm);
    if (sp == sc) return {sp, p + c};
    if (p == c) return {rm == 2, 524'd0};
    return p > c ? {sp, p - c} : {sc, c - p};
  endfunction

  function automatic terms_t terms(input logic [15:0] a, input logic [15:0] b,
                                   input logic [31:0] c);
    terms_t t;
    logic [7:0] ma, mb;
    ma   = {|a[14:7], a[6:0]};
    mb   = {|b[14:7], b[6:0]};
    t.sp = a[15] ^ b[15];
    t.sc = c[31];
    t.mp = 16'(ma * mb);
    t.mc = {|c[30:23], c[22:0]};
    t.ep = 10'(exponent(a[14:7]) + exponent(b[14:7]) + 252);
    t.ec = 10'(exponent(c[30:23]) + 243);
    return t;
  endfunction

  // NaN and infinite operands need no arithmetic. The top bit marks them.
  function automatic logic [37:0] exceptional(input logic [15:0] a, input logic [15:0] b,
                                              input logic [31:0] c);
    logic na, nb, nc, ia, ib, ic, invalid, sp;
    na = (&a[14:7]) && |a[6:0];
    nb = (&b[14:7]) && |b[6:0];
    nc = (&c[30:23]) && |c[22:0];
    ia = a[14:0] == 15'h7f80;
    ib = b[14:0] == 15'h7f80;
    ic = c[30:0] == 31'h7f800000;
    sp = a[15] ^ b[15];
    invalid = (na && !a[6]) || (nb && !b[6]) || (nc && !c[22]) ||
        (ia && b[14:0] == 0) || (ib && a[14:0] == 0) ||
        ((ia || ib) && !na && !nb && ic && sp != c[31]);
    if (na || nb || nc || invalid) return {1'b1, 32'h7fc00000, invalid, 4'b0};
    if (ia || ib) return {1'b1, sp, 31'h7f800000, 5'b0};
    if (ic) return {1'b1, c, 5'b0};
    return '0;
  endfunction

  function automatic answer_t mac(input logic [15:0] a, input logic [15:0] b, input logic [31:0] c,
                                  input logic [2:0] rm);
    logic special;
    answer_t answer;
    terms_t t;
    exact_t x;
    {special, answer} = exceptional(a, b, c);
    t = terms(a, b, c);
    x = exact_sum(524'(t.mp) << t.ep, 524'(t.mc) << t.ec, t.sp, t.sc, rm);
    return special ? answer : finite(x.mag, x.neg, 0, rm);
  endfunction
endpackage
