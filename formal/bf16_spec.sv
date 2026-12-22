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

  function automatic answer_t mac(input logic [15:0] a, input logic [15:0] b, input logic [31:0] c,
                                  input logic [2:0] rm);
    logic na, nb, nc, ia, ib, ic, invalid, sp, neg;
    logic [7:0] ma, mb;
    logic [23:0] mc;
    magnitude_t product, addend, sum;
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
    if (na || nb || nc || invalid) return {32'h7fc00000, invalid, 4'b0};
    if (ia || ib) return {sp, 31'h7f800000, 5'b0};
    if (ic) return {c, 5'b0};
    ma = {|a[14:7], a[6:0]};
    mb = {|b[14:7], b[6:0]};
    mc = {|c[30:23], c[22:0]};
    product = 524'(16'(ma * mb)) << (exponent(a[14:7]) + exponent(b[14:7]) + 252);
    addend = 524'(mc) << (exponent(c[30:23]) + 243);
    sum = (sp ? -product : product) + (c[31] ? -addend : addend);
    neg = |sum ? sum[523] : (sp == c[31] ? sp : rm == 2);
    return finite(neg ? -sum : sum, neg, 0, rm);
  endfunction
endpackage
