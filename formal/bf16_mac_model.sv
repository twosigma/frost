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

// The finite part of bf16_spec::mac over 66 bits instead of 524. The common
// power of two is factored out before the sum. Beyond a gap of 49 places
// below the product, or 41 below the addend, the smaller term lies under half
// of the last place that rounding can reach, so it only decides the direction
// and inexactness, and the gap is held at that limit.
package bf16_mac_model;
  import bf16_spec::*;

  localparam int ProductGap = 49;
  localparam int AddendGap  = 41;
  typedef logic [65:0] compact_t;
  typedef struct packed {
    logic neg;
    compact_t mag;
    logic [9:0] place;  // of the lowest bit, in units of 2**-266
  } sum_t;

  function automatic sum_t compact_sum(input compact_t p, input compact_t c,
                                       input logic [9:0] place, input logic sp, input logic sc,
                                       input logic [2:0] rm);
    if (sp == sc) return {sp, p + c, place};
    if (p == c) return {rm == 2, 66'd0, place};
    return p > c ? {sp, p - c, place} : {sc, c - p, place};
  endfunction

  function automatic sum_t compact_terms(input terms_t t, input logic [2:0] rm);
    logic [9:0] ep, ec, place;
    ep = t.ep;
    ec = t.ec;
    if (t.mp == 0) ep = ec;
    else if (t.mc == 0) ec = ep;
    else if (ep > ec + 10'(ProductGap)) ec = ep - 10'(ProductGap);
    else if (ec > ep + 10'(AddendGap)) ep = ec - 10'(AddendGap);
    place = ep < ec ? ep : ec;
    return compact_sum(66'(t.mp) << (ep - place), 66'(t.mc) << (ec - place), place, t.sp, t.sc, rm);
  endfunction

  // Round the integer quotient by comparing the remainder with the midpoint.
  function automatic logic [25:0] compact_round(input compact_t x, input int shift, input logic neg,
                                                input logic [2:0] rm);
    logic [24:0] q;
    logic [66:0] rest, half;
    logic up;
    // From 67 places on, the midpoint exceeds the whole magnitude.
    if (shift > 67) shift = 67;
    q = shift > 0 ? 25'(x >> shift) : 25'(x << -shift);
    rest = shift > 0 ? 67'(x) - (67'(q) << shift) : '0;
    half = shift > 0 ? 67'd1 << (shift - 1) : '0;
    case (rm)
      0: up = rest > half || (rest == half && q[0]);
      2: up = neg;
      3: up = !neg;
      4: up = rest >= half;
      default: up = 0;
    endcase
    return {q + 25'(up && |rest), |rest};
  endfunction

  function automatic answer_t compact_finite(input sum_t s, input logic [2:0] rm);
    int top, h, unbiased;
    logic [24:0] unlimited, stored;
    logic ignored, inexact, outward;
    logic [31:0] result;
    if (s.mag == 0) return {s.neg, 31'b0, 5'b0};
    top = 0;
    for (int i = 0; i < 66; i++) if (s.mag[i]) top = i;
    h = top + int'(s.place) - 266;
    {unlimited, ignored} = compact_round(s.mag, top - 23, s.neg, rm);
    {stored, inexact} = compact_round(s.mag, h < -126 ? 117 - int'(s.place) : top - 23, s.neg, rm);
    unbiased = h + int'(unlimited[24]);
    outward = rm == 0 || rm == 4 || (rm == 2 && s.neg) || (rm == 3 && !s.neg);
    result = 32'(s.neg) << 31;
    if (unbiased > 127) begin
      result |= 32'h7f800000 - 32'(!outward);
      return {result, 5'b00101};
    end
    result |= 32'(stored) + ((h > -126 ? h + 126 : 0) << 23);
    return {result, 3'b0, inexact && unbiased < -126, inexact};
  endfunction
endpackage

// The compact model equals bf16_spec::mac. Each clock takes one exponent from
// a counter that starts at FIRST, so every shift by it is a constant in the
// bounded check, and leaves the other operands free. The depth of each task is
// the number of exponents it covers, except that part 1 needs one step.
// Together the parts cover every finite operand:
//   0 place  Within both gaps, a term moved by its own exponent equals the
//            compact term moved by the smaller exponent. A zero term is zero
//            at any place. The terms meet the conditions of the other parts.
//   1 sum    The sums agree at place 0, and doubling both terms doubles their
//            exact sum. By induction, they agree at every place where the
//            terms fit, and the placed sum loses no bit.
//   2 round  Both models round every such magnitude to the same answer.
//   3 tail   A nonzero addend anywhere far below the product gives the answer
//            the compact model has with the gap at its limit.
//   4 tail   The same for a product far below the addend.
module bf16_mac_model_equiv #(
    parameter int PART  = 0,
    parameter int FIRST = 0
) (
    input logic clk,
    input logic [15:0] mp,
    input logic [23:0] mc,
    input logic [65:0] p,
    c,
    input logic [523:0] tail,
    other,
    input logic [5:0] gap,
    input logic sp,
    sc,
    input logic [2:0] rm
);
  import bf16_spec::*;
  import bf16_mac_model::*;
  localparam int LastProduct = 506, LastAddend = 370;
  logic [9:0] place = 10'(FIRST);
  exact_t x, twice;
  sum_t y;
  always_ff @(posedge clk) place <= place + 1'b1;

  // The placed term loses no bit and leaves room for a carry.
  function automatic logic fits(input compact_t v, input logic [9:0] at);
    return (524'(v) << at) >> 522 == 0 && (524'(v) << at) >> at == 524'(v);
  endfunction
  function automatic logic adds(input compact_t v, input compact_t w);
    return (67'(v) + 67'(w)) >> 65 == 0;
  endfunction
  // A nonzero tail of a given width that starts more than the gap below.
  function automatic logic below(input magnitude_t t, input int gaps, input int width);
    return t != 0 && t >> (int'(place) - gaps - 1 + width) == 0;
  endfunction

  always_comb begin
    x = '0;
    y = '0;
    twice = '0;
    if (PART == 0 && place <= LastProduct) begin
      if (gap <= ProductGap && place + 10'(gap) <= LastProduct) begin
        assert (524'(mp) << (place + 10'(gap)) == 524'(66'(mp) << gap) << place);
        assert (fits(66'(mp) << gap, place) && adds(66'(mp) << gap, 66'(mc)));
      end
      if (gap <= AddendGap && place + 10'(gap) <= LastAddend) begin
        assert (524'(mc) << (place + 10'(gap)) == 524'(66'(mc) << gap) << place);
        assert (fits(66'(mc) << gap, place) && adds(66'(mc) << gap, 66'(mp)));
      end
      if (mc != 0 && place <= LastAddend)
        assert (524'(mc) << place != 0 && (524'(mc) << place) >> (place + 10'd24) == 0);
      if (mp != 0) assert (524'(mp) << place != 0 && (524'(mp) << place) >> (place + 10'd16) == 0);
    end
    if (PART == 1) begin
      y = compact_sum(p, c, 0, sp, sc, rm);
      if (adds(p, c)) assert (exact_sum(524'(p), 524'(c), sp, sc, rm) == {y.neg, 524'(y.mag)});
      x = exact_sum(tail, other, sp, sc, rm);
      twice = exact_sum(tail << 1, other << 1, sp, sc, rm);
      if (tail >> 522 == 0 && other >> 522 == 0)
        assert (twice == {x.neg, x.mag << 1} && !x.mag[523]);
    end
    if (PART == 2 && place <= LastProduct && rm <= 4) begin
      y = '{neg: sp, mag: p, place: place};
      x = '{neg: sp, mag: 524'(p) << place};
      if (x.mag >> place == 524'(p) && !x.mag[523])
        assert (finite(x.mag, x.neg, 0, rm) == compact_finite(y, rm));
    end
    if (PART == 3 && place > ProductGap && place <= LastProduct && rm <= 4) begin
      x = exact_sum(524'(mp) << place, tail, sp, sc, rm);
      y = compact_sum(66'(mp) << ProductGap, 66'(mc), place - 10'(ProductGap), sp, sc, rm);
      if (mp != 0 && mc != 0 && below(tail, ProductGap, 24))
        assert (finite(x.mag, x.neg, 0, rm) == compact_finite(y, rm));
    end
    if (PART == 4 && place > AddendGap && place <= LastAddend && rm <= 4) begin
      x = exact_sum(tail, 524'(mc) << place, sp, sc, rm);
      y = compact_sum(66'(mp), 66'(mc) << AddendGap, place - 10'(AddendGap), sp, sc, rm);
      if (mp != 0 && mc != 0 && below(tail, AddendGap, 16))
        assert (finite(x.mag, x.neg, 0, rm) == compact_finite(y, rm));
    end
  end
endmodule

// fp_fma_pipe computes bf16_spec::mac on a single-precision addend and
// operands that hold BF16 values. A transaction starts every clock. A counter
// selects which alignment of the addend the check at that depth covers, so
// every shift by it is a constant. Every operand has exactly one alignment
// from 0 to 256, and the tasks step through all of them. The pipeline is built
// as the vector lanes build it, with FP16 (ENABLE_FP16), and i_half stays low.
// verilog_lint: waive module-filename
module bf16_mac_arith #(
    parameter int FIRST = 0
) (
    input logic clk,
    input logic [15:0] a,
    b,
    input logic [31:0] c,
    input logic [2:0] rm
);
  import bf16_spec::*;
  import bf16_mac_model::*;
  localparam int Depth = riscv_pkg::FpPipeDepth;
  // Index 0 holds the operands of this clock.
  logic [8:0] alignment[6];
  logic hit[Depth+1];  // the operands have the counter's alignment
  logic plain[6];  // finite with neither term zero
  logic [15:0] product[3];
  sum_t sums[6];
  answer_t expected[Depth+1];
  logic [3:0] age = 0;
  logic [8:0] counter = 9'(FIRST);
  logic special, valid;
  answer_t answer;
  terms_t t;
  logic signed [11:0] shift;
  logic [63:0] result;
  riscv_pkg::fp_flags_t flags;
  always_comb begin
    t = terms(a, b, c);
    {special, answer} = exceptional(a, b, c);
    sums[0] = compact_terms(t, rm);
    // The pipeline moves the addend down by this many places. It moves by none
    // for a negative distance or a zero product and by at most 255.
    shift = 12'(t.ep) - 12'(t.ec) + 12'sd47;
    alignment[0] = counter;
    hit[0] = rm <= 4 && counter ==
        (special || t.mp == 0 || shift < 0 ? 9'd0 : shift >= 255 ? 9'd256 : 9'(shift) + 9'd1);
    plain[0] = !special && t.mp != 0 && t.mc != 0;
    product[0] = t.mp;
    expected[0] = special ? answer : compact_finite(sums[0], rm);
  end
  always_ff @(posedge clk) begin
    if (counter != 256) counter <= counter + 1'b1;
    if (age != Depth) age <= age + 1'b1;
    for (int i = 1; i <= Depth; i++) begin
      hit[i] <= hit[i-1];
      expected[i] <= expected[i-1];
    end
    for (int i = 1; i < 6; i++) begin
      alignment[i] <= alignment[i-1];
      plain[i] <= plain[i-1];
      sums[i] <= sums[i-1];
    end
    for (int i = 1; i < 3; i++) product[i] <= product[i-1];
  end
  fp_fma_pipe #(
      .BOXED_SOURCES(1),
      .ENABLE_FP16  (1'b1)
  ) pipeline (
      .i_clk(clk),
      .i_rst_n(1'b1),
      .i_valid(1'b1),
      .i_op(riscv_pkg::FMADD_S),
      .i_rm(rm),
      .i_src1({32'hffffffff, a, 16'd0}),
      .i_src2({32'hffffffff, b, 16'd0}),
      .i_src3({32'hffffffff, c}),
      .i_half(1'b0),
      .o_valid(valid),
      .o_result(result),
      .o_flags(flags)
  );

  // Within both gaps the pipeline holds the compact sum with its lowest bit in
  // one fixed column. These equalities only shorten the final check.
  function automatic logic near(input logic [8:0] k);
    return k >= 7 && k <= 97;
  endfunction
  function automatic logic [7:0] column(input logic [8:0] k);
    return k >= 48 ? 8'(9'd193 - k) : 8'd145;
  endfunction
  wire [217:0] placed = 218'(sums[4].mag) << column(alignment[4]);
  always_comb begin
    if (age >= 2)
      assert (pipeline.r2_t11 == 44'(product[2]) << 28 && pipeline.r2_t00 == 0 &&
              pipeline.r2_t01 == 0 && pipeline.r2_t10 == 0);
    if (age >= 4 && hit[4] && plain[4] && near(alignment[4])) begin
      assert (pipeline.r4_s1 == (sums[4].neg != pipeline.r4_sp && sums[4].mag != 0 ? -placed :
                                 placed));
      assert (!pipeline.r4_sub || pipeline.r4_s2[216:0] == -pipeline.r4_s1[216:0]);
    end
    if (age >= 5 && hit[5] && plain[5] && near(alignment[5])) begin
      assert (pipeline.r5_mag == 217'(sums[5].mag) << column(alignment[5]));
      assert (pipeline.r5_zero == (sums[5].mag == 0));
      assert (pipeline.r5_zero || pipeline.r5_sign == sums[5].neg);
    end
    if (age == Depth && hit[Depth])
      assert (result[63:32] == '1 && {result[31:0], flags} == expected[Depth]);
  end
endmodule
