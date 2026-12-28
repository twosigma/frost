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

// Add two values of one format, rounding once. This unit serves the sequential
// accumulator of ordered vector reductions. It accepts an independent pair on
// every edge; a dependent pair may use the registered result on the next edge.
// FP16 has three registers (sort, align/add, normalize/round/pack); FP32 and
// FP64 have four, adding a normalize register. Reset discards all pending pairs.
// The interface carries raw FP bits, canonical NaNs and RISC-V fflags.
module vec_ordered_add #(
    parameter int unsigned EXP = 8,
    parameter int unsigned FRAC = 23,
    localparam int unsigned W = 1 + EXP + FRAC
) (
    input logic i_clk,
    input logic i_rst,
    input logic i_valid,
    input logic [2:0] i_rm,
    input logic [W-1:0] i_a,
    input logic [W-1:0] i_b,
    output logic o_valid,
    output logic [W-1:0] o_result,
    output logic [4:0] o_flags
);
  localparam int P = FRAC + 1;
  localparam int S = P + 3;  // significand, guard, round and sticky
  localparam int ShiftW = $clog2(S + 1);
  localparam int Stages = FRAC < 23 ? 3 : 4;
  localparam logic [W-1:0] CanonicalNan = {1'b0, {EXP{1'b1}}, 1'b1, {(FRAC - 1) {1'b0}}};

  typedef struct packed {
    logic [2:0] rm;
    logic sign, zero_sign, nan, invalid, is_inf;
  } meta_t;

  logic [Stages-1:0] valid_q;
  always_ff @(posedge i_clk) begin
    if (i_rst) valid_q <= '0;
    else valid_q <= {valid_q[Stages-2:0], i_valid};
  end
  assign o_valid = valid_q[Stages-1];

  // Subnormals share the smallest normal's exponent and omit its hidden bit.
  // Sorting the unsigned encodings also sorts their finite magnitudes.
  logic [EXP-1:0] ae, be, ax, bx;
  logic [P-1:0] asig, bsig;
  logic a_big, a_nan, b_nan, a_inf, b_inf;
  meta_t input_meta;
  assign ae = i_a[W-2-:EXP];
  assign be = i_b[W-2-:EXP];
  assign ax = ae == 0 ? EXP'(1) : ae;
  assign bx = be == 0 ? EXP'(1) : be;
  assign asig = {ae != 0, i_a[FRAC-1:0]};
  assign bsig = {be != 0, i_b[FRAC-1:0]};
  assign a_big = i_a[W-2:0] >= i_b[W-2:0];
  assign a_nan = (&ae) && (|i_a[FRAC-1:0]);
  assign b_nan = (&be) && (|i_b[FRAC-1:0]);
  assign a_inf = (&ae) && !(|i_a[FRAC-1:0]);
  assign b_inf = (&be) && !(|i_b[FRAC-1:0]);
  always_comb begin
    input_meta.rm = i_rm;
    input_meta.sign = a_big ? i_a[W-1] : i_b[W-1];
    input_meta.zero_sign = i_a[W-2:0] == 0 && i_b[W-2:0] == 0 &&
        i_a[W-1] == i_b[W-1] ? i_a[W-1] : i_rm == 3'd2;
    input_meta.nan = a_nan || b_nan;
    input_meta.invalid = (a_nan && !i_a[FRAC-1]) || (b_nan && !i_b[FRAC-1]) ||
        (a_inf && b_inf && i_a[W-1] != i_b[W-1]);
    input_meta.is_inf = a_inf || b_inf;
  end

  logic [P-1:0] big_q, small_q;
  logic [ShiftW-1:0] shift_q;
  logic [EXP:0] exp_q;
  logic subtract_q;
  meta_t meta_q;
  if (FRAC > 23) begin : g_parallel_distance
    logic [EXP:0] ab, ba;
    logic [ShiftW-1:0] from_a, from_b;
    // The extra bit makes a negative difference saturate to all ones.
    // AND selects the nonnegative distance, or zero when both are zero.
    // Shifts of S or more leave only the sticky bit.
    assign ab = {1'b0, ax} - {1'b0, bx};
    assign ba = {1'b0, bx} - {1'b0, ax};
    assign from_a = |ab[EXP:ShiftW] ? '1 : ShiftW'(ab);
    assign from_b = |ba[EXP:ShiftW] ? '1 : ShiftW'(ba);
    always_ff @(posedge i_clk) shift_q <= from_a & from_b;
  end else begin : g_selected_distance
    logic [EXP-1:0] delta_ab, delta_ba;
    logic [ShiftW-1:0] ab, ba;
    assign delta_ab = ax - bx;
    assign delta_ba = bx - ax;
    assign ab = delta_ab >= EXP'(S) ? ShiftW'(S) : ShiftW'(delta_ab);
    assign ba = delta_ba >= EXP'(S) ? ShiftW'(S) : ShiftW'(delta_ba);
    // Equal effective exponents give zero distance for either ordering.
    // Select the bounded distance without comparing the significands.
    always_ff @(posedge i_clk) begin
      shift_q <= ax >= bx ? ab : ba;
    end
  end
  always_ff @(posedge i_clk) begin
    big_q <= a_big ? asig : bsig;
    small_q <= a_big ? bsig : asig;
    exp_q <= {1'b0, a_big ? ax : bx};
    subtract_q <= i_a[W-1] ^ i_b[W-1];
    meta_q <= input_meta;
  end

  logic [S-1:0] aligned, small_extended, lost_mask;
  assign small_extended = {small_q, 3'b0};
  always_comb begin
    for (int k = 0; k < S; k++) lost_mask[k] = shift_q > ShiftW'(k);
    aligned = small_extended >> shift_q;
    aligned[0] = aligned[0] || |(small_extended & lost_mask);
  end

  logic [S-1:0] add_big, add_small;
  logic add_subtract;
  logic [EXP:0] add_exp;
  meta_t add_meta;
  assign add_big = {big_q, 3'b0};
  assign add_small = aligned;
  assign add_subtract = subtract_q;
  assign add_exp = exp_q;
  assign add_meta = meta_q;

  // For opposite signs and a distance of zero or one, alignment is exact;
  // this includes every case of deep cancellation. At larger distances at
  // most one left shift is needed, so the jammed bit remains below the guard.
  // Normalization stops at the smallest normal exponent. A barrier bit
  // sum_exp_q - 1 places below the top of the sum, registered beside it,
  // limits the leading-zero count to sum_exp_q - 1 (the exponent is at least 1).
  logic [S:0] sum_q;
  logic [S-1:0] barrier_q;
  logic [EXP:0] sum_exp_q;
  meta_t sum_meta_q;
  // FP64 aligns and adds on the same edge. Compute both carry cases
  // within each 14-bit section. Inverting the low S bits and starting
  // with carry one implements subtraction. The high bit is inverted
  // as well, so the extended difference keeps its borrow bit.
  if (FRAC == 52) begin : g_add64
    localparam int Chunk  = 14;
    localparam int Chunks = S / Chunk;
    logic [S-1:0] rhs, total;
    logic [Chunks:0] carry;
    assign rhs = add_small ^ {S{add_subtract}};
    assign carry[0] = add_subtract;
    for (genvar i = 0; i < Chunks; i++) begin : g_chunk
      logic [Chunk:0] a, b, lo, hi, selected;
      assign a = {1'b0, add_big[i*Chunk+:Chunk]};
      assign b = {1'b0, rhs[i*Chunk+:Chunk]};
      assign lo = a + b;
      assign hi = a + b + 1'b1;
      assign selected = carry[i] ? hi : lo;
      assign carry[i+1] = selected[Chunk];
      assign total[i*Chunk+:Chunk] = selected[Chunk-1:0];
    end
    always_ff @(posedge i_clk) sum_q <= {carry[Chunks] ^ add_subtract, total};
  end else begin : g_add_narrow
    always_ff @(posedge i_clk) begin
      sum_q <= add_subtract ? {1'b0, add_big} - {1'b0, add_small} :
          {1'b0, add_big} + {1'b0, add_small};
    end
  end
  always_ff @(posedge i_clk) begin
    for (int k = 0; k < S; k++) barrier_q[S-1-k] <= add_exp == (EXP + 1)'(k + 1);
    sum_exp_q  <= add_exp;
    sum_meta_q <= add_meta;
  end

  logic [8:0] leading_zeros;
  fp_pipe_lzc #(
      .WIDTH(S)
  ) u_lzc (
      .i_value(sum_q[S-1:0] | barrier_q),
      .o_count(leading_zeros)
  );
  logic [ShiftW-1:0] left_shift;
  logic [S-1:0] normalized;
  logic [EXP:0] normalized_exp;
  always_comb begin
    left_shift = ShiftW'(leading_zeros);
    if (sum_q[S]) begin
      normalized = sum_q[S:1];
      normalized[0] = sum_q[1] || sum_q[0];
      normalized_exp = sum_exp_q + 1'b1;
    end else begin
      normalized = sum_q[S-1:0] << left_shift;
      normalized_exp = sum_exp_q - (EXP + 1)'(left_shift);
    end
  end

  logic [S-1:0] norm_q;
  logic [EXP:0] norm_exp_q;
  logic zero_q;
  meta_t norm_meta_q;
  if (Stages == 3) begin : g_norm_direct
    always_comb begin
      norm_q = normalized;
      norm_exp_q = normalized_exp;
      zero_q = sum_q == 0;
      norm_meta_q = sum_meta_q;
    end
  end else begin : g_norm_register
    always_ff @(posedge i_clk) begin
      norm_q <= normalized;
      norm_exp_q <= normalized_exp;
      zero_q <= sum_q == 0;
      norm_meta_q <= sum_meta_q;
    end
  end

  // The incremented significand and exponent, the carry out of the increment
  // and both overflow verdicts are formed beside the rounding decision, which
  // then selects among them. The kept sums stop synthesis from folding the
  // selection back into a carry input.
  logic inexact, increment, overflow, carry;
  logic [  P:0] rounded;
  logic [EXP:0] rounded_exp;
  (* keep = "true" *)logic [  P:0] significand_up;
  (* keep = "true" *)logic [EXP:0] exponent_up;
  logic [W-1:0] result;
  logic [  4:0] flags;
  assign significand_up = {1'b0, norm_q[S-1:3]} + (P + 1)'(1);
  assign exponent_up = norm_exp_q + (EXP + 1)'(1);
  always_comb begin
    inexact = |norm_q[2:0];
    case (norm_meta_q.rm)
      3'd0: increment = norm_q[2] && (norm_q[3] || |norm_q[1:0]);
      3'd1: increment = 1'b0;
      3'd2: increment = norm_meta_q.sign && inexact;
      3'd3: increment = !norm_meta_q.sign && inexact;
      default: increment = norm_q[2];
    endcase
    rounded = increment ? significand_up : {1'b0, norm_q[S-1:3]};
    carry = increment && (&norm_q[S-1:3]);
    rounded_exp = carry ? exponent_up : norm_exp_q;
    overflow = carry ? exponent_up >= {1'b0, {EXP{1'b1}}} : norm_exp_q >= {1'b0, {EXP{1'b1}}};
    result = {
      norm_meta_q.sign,
      (rounded[P] || rounded[P-1]) ? rounded_exp[EXP-1:0] : {EXP{1'b0}},
      rounded[FRAC-1:0]
    };
    flags = 5'(inexact);
    // A finite sum is an integer multiple of the least subnormal. A tiny
    // result is therefore exact, including cancellation into that range.
    if (norm_meta_q.nan || norm_meta_q.invalid) begin
      result = CanonicalNan;
      flags  = {norm_meta_q.invalid, 4'b0};
    end else if (norm_meta_q.is_inf) begin
      result = {norm_meta_q.sign, {EXP{1'b1}}, {FRAC{1'b0}}};
      flags  = '0;
    end else if (zero_q) begin
      result = {norm_meta_q.zero_sign, {(W - 1) {1'b0}}};
      flags  = '0;
    end else if (overflow) begin
      flags = 5'b00101;
      if (norm_meta_q.rm == 3'd1 || (norm_meta_q.rm == 3'd2 && !norm_meta_q.sign) ||
          (norm_meta_q.rm == 3'd3 && norm_meta_q.sign))
        result = {norm_meta_q.sign, {(EXP - 1) {1'b1}}, 1'b0, {FRAC{1'b1}}};
      else result = {norm_meta_q.sign, {EXP{1'b1}}, {FRAC{1'b0}}};
    end
  end
  always_ff @(posedge i_clk) begin
    o_result <= result;
    o_flags  <= flags;
  end
endmodule
