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

// The exclusive iterative owner reserves only its own projected ready bit.
// A different width may be probed while this owner is in flight.
// Decoupled radix-4 FDIV and FSQRT with special-case (3 cycles),
// power-of-2/power-of-4 (7 cycles), and exact-remainder early-out
// (max 13/20/34 unit cycles across FP16/FP32/FP64).
module vec_fdivsqrt_multi (
    input logic i_clk,
    i_rst,
    i_valid,
    i_sqrt,
    input logic [1:0] i_fmt,
    input logic [2:0] i_rm,
    input logic [63:0] i_a,
    i_b,
    output logic [3:0] o_ready,
    o_ready_next,
    output logic o_valid,
    output logic [1:0] o_fmt,
    output logic [63:0] o_result,
    output logic [4:0] o_flags
);
  logic [1:0] fmt_q;
  assign o_fmt = fmt_q;
  // P sizes the storage. Native precision controls the recurrence and rounding.
  localparam int P = 53;
  localparam int W = 64;
  localparam int XW = 15;
  localparam int CW = 5;
  localparam int WN = 55;
  localparam int RW = 6;
  localparam int RemW = 57;
  wire vec_fp_format_pkg::exp_t max_exp = vec_fp_format_pkg::bias(fmt_q);
  wire vec_fp_format_pkg::exp_t min_exp = 15'sd1 - max_exp;
  wire [5:0] native_p = vec_fp_format_pkg::precision_bits(fmt_q);
  wire [5:0] window = native_p + 6'd2;
  typedef enum logic [2:0] {
    IDLE,
    UNPACK,
    NORM,
    SETUP,
    ITER,
    POST,
    ROUND,
    OUT
  } state_e;
  state_e state;

  logic op_sqrt;
  logic [2:0] rm;
  logic [W-1:0] a_q, b_q;
  logic [CW-1:0] cnt;

  assign o_ready[0] = 1'b0;
  assign o_ready_next[0] = 1'b0;
  for (genvar f = 1; f <= 3; f++) begin : g_ready
    assign o_ready[f] = state == IDLE || fmt_q != f[1:0];
    // Each idle format sees its own valid, even when reset cancels a
    // different owner. Only the busy format predicts the last state.
    assign o_ready_next[f] = o_ready[f] ? !(i_valid && i_fmt == f[1:0]) : state == OUT;
  end

  vec_fp_format_pkg::operand_t a, b;
  assign a = vec_fp_format_pkg::decode_fp(fmt_q, a_q);
  assign b = vec_fp_format_pkg::decode_fp(fmt_q, b_q);
  wire res_sign = op_sqrt ? a.sign : a.sign ^ b.sign;
  logic spec_hit;
  logic [4:0] spec_flags;
  logic [63:0] spec_val;
  always_comb begin
    spec_hit   = 1'b1;
    spec_flags = '0;
    spec_val   = vec_fp_format_pkg::canonical(fmt_q);
    if (op_sqrt) begin
      if (a.nan) spec_flags[4] = a.snan;
      else if (a.zero) spec_val = vec_fp_format_pkg::encode_fp(fmt_q, a.sign, '0, '0);
      else if (a.sign) spec_flags[4] = 1'b1;
      else if (a.infinite) spec_val = vec_fp_format_pkg::encode_fp(fmt_q, 1'b0, '1, '0);
      else spec_hit = 1'b0;
    end else begin
      if (a.nan || b.nan) spec_flags[4] = a.snan || b.snan;
      else if ((a.infinite && b.infinite) || (a.zero && b.zero)) spec_flags[4] = 1'b1;
      else if (a.infinite || b.zero) begin
        spec_val = vec_fp_format_pkg::encode_fp(fmt_q, res_sign, '1, '0);
        spec_flags[3] = b.zero && !a.infinite;
      end else if (a.zero || b.infinite)
        spec_val = vec_fp_format_pkg::encode_fp(fmt_q, res_sign, '0, '0);
      else spec_hit = 1'b0;
    end
  end

  logic sign_q, spec_q;
  logic [ 4:0] spec_flags_q;
  logic [63:0] spec_val_q;
  logic [52:0] sig_a, sig_b;
  vec_fp_format_pkg::exp_t exp_a, exp_b;
  logic [5:0] lz_a, lz_b;

  // --------------------------------------------------------------------------
  // Radix-4 Recurrence (decoupled FDIV and FSQRT 58-bit subtractors)
  // --------------------------------------------------------------------------
  logic [RemW-1:0] rem;
  logic [P:0] q;  // quotient or root, up to 54 bits (FP32 uses 26 bits)
  logic [P-1:0] divisor;
  logic [P:0] rad;  // remaining radicand bits, shifted 4 per step
  logic [P+1:0] q3p1;  // FDIV: 3*divisor (55b); FSQRT: 3*Q + 1 (54b in [53:0])
  logic early_exact_q;
  logic signed [XW-1:0] exp_r;
  logic signed [XW-1:0] exp_even;  // the square root's exponent made even
  assign exp_even = exp_a[0] ? exp_a - XW'(1) : exp_a;

  wire b_is_pow2 = !op_sqrt && (sig_b[51:0] == 52'd0);
  wire a_is_pow4 = op_sqrt && (sig_a[51:0] == 52'd0) && !exp_a[0];
  wire setup_fast_hit = b_is_pow2 || a_is_pow4;
  wire iter_early_exit = (rem == '0) && (!op_sqrt || rad == '0);

  // Dedicated FDIV trial path: tests 4*rem against {2D, 4D, 6D} (D = divisor)
  // so Q_k = floor(N0*4^k/(2D)), keeping op_sqrt out of the subtractor cone.
  logic [RemW-1:0] div_trial, div_c1, div_c2, div_c3, div_rem_next;
  logic [RemW:0] div_d1, div_d2, div_d3;
  logic [1:0] div_digit;
  assign div_trial = {rem[54:0], 2'b00};
  assign div_c1    = {3'b0, divisor, 1'b0};
  assign div_c2    = {2'b0, divisor, 2'b00};
  assign div_c3    = {1'b0, q3p1, 1'b0};
  assign div_d1    = {1'b0, div_trial} - {1'b0, div_c1};
  assign div_d2    = {1'b0, div_trial} - {1'b0, div_c2};
  assign div_d3    = {1'b0, div_trial} - {1'b0, div_c3};
  always_comb begin
    if (!div_d3[RemW]) begin
      div_digit    = 2'd3;
      div_rem_next = div_d3[RemW-1:0];
    end else if (!div_d2[RemW]) begin
      div_digit    = 2'd2;
      div_rem_next = div_d2[RemW-1:0];
    end else if (!div_d1[RemW]) begin
      div_digit    = 2'd1;
      div_rem_next = div_d1[RemW-1:0];
    end else begin
      div_digit    = 2'd0;
      div_rem_next = div_trial;
    end
  end

  // Dedicated FSQRT trial path: tests 16*rem + rad[53:50] against
  // {8Q+1, 16Q+4, 8*(3Q+1)+1} with 58-bit signed diffs (c3_max = 0x17ffffffffffff1).
  logic [RemW-1:0] sq_trial, sq_c1, sq_c2, sq_c3, sq_rem_next;
  logic [RemW:0] sq_d1, sq_d2, sq_d3;
  logic [1:0] sq_digit;
  assign sq_trial = {rem[52:0], rad[53:50]};
  assign sq_c1    = {2'b0, q[51:0], 3'b001};
  assign sq_c2    = {1'b0, q[51:0], 4'b0100};
  assign sq_c3    = {q3p1[53:0], 3'b001};
  assign sq_d1    = {1'b0, sq_trial} - {1'b0, sq_c1};
  assign sq_d2    = {1'b0, sq_trial} - {1'b0, sq_c2};
  assign sq_d3    = {1'b0, sq_trial} - {1'b0, sq_c3};
  always_comb begin
    if (!sq_d3[RemW]) begin
      sq_digit    = 2'd3;
      sq_rem_next = sq_d3[RemW-1:0];
    end else if (!sq_d2[RemW]) begin
      sq_digit    = 2'd2;
      sq_rem_next = sq_d2[RemW-1:0];
    end else if (!sq_d1[RemW]) begin
      sq_digit    = 2'd1;
      sq_rem_next = sq_d1[RemW-1:0];
    end else begin
      sq_digit    = 2'd0;
      sq_rem_next = sq_trial;
    end
  end

  logic [1:0] digit;
  logic [RemW-1:0] rem_next;
  assign digit    = op_sqrt ? sq_digit : div_digit;
  assign rem_next = op_sqrt ? sq_rem_next : div_rem_next;

  // Parallel update of 3Q + 1 -> 3(4Q + d) + 1 for d in 0..3 (FSQRT only).
  logic [53:0] q3p1_m1, q3p1_p1, q3p1_next;
  assign q3p1_m1 = q3p1[53:0] - 54'd1;
  assign q3p1_p1 = q3p1[53:0] + 54'd1;
  always_comb begin
    unique case (sq_digit)
      2'd0:    q3p1_next = {q3p1_m1[51:0], 2'b01};
      2'd1:    q3p1_next = {q3p1[51:0], 2'b00};
      2'd2:    q3p1_next = {q3p1[51:0], 2'b11};
      default: q3p1_next = {q3p1_p1[51:0], 2'b10};
    endcase
  end

  // --------------------------------------------------------------------------
  // Rounding (folded POST -> ROUND -> OUT)
  // --------------------------------------------------------------------------
  logic [5:0] early_shift;
  logic [P:0] q_shifted, q_aligned;
  logic rem_nz, all_ones_d, carry_full_d, tiny_d;
  logic [RW-1:0] rsh_d;
  logic [WN-1:0] win_in, win_shifted, rmask_d;
  logic signed [XW-1:0] exp_diff_min, exp_n_d;
  assign early_shift = {cnt + 5'd1, 1'b0};
  assign q_shifted   = early_exact_q ? (q << early_shift) : q;
  always_comb begin
    // FP32 produces 26 bits (13 radix-4 steps): align q_shifted[25:1] and fold bit 0 into sticky.
    q_aligned = (fmt_q == 2'd2) ? {29'b0, q_shifted[25:1]} : q_shifted;
    rem_nz = (rem != '0) || (fmt_q == 2'd2 && q_shifted[0]);
    win_in = {q_aligned, 1'b0};
    exp_diff_min = min_exp - exp_r;
    if (exp_r >= min_exp) rsh_d = '0;
    else if (exp_diff_min > vec_fp_format_pkg::exp_t'(window)) rsh_d = window;
    else rsh_d = RW'(exp_diff_min);
    for (int j = 0; j < WN; j++) rmask_d[j] = (32'(rsh_d) > $unsigned(j));
    win_shifted = win_in >> rsh_d;
    case (fmt_q)
      1:       all_ones_d = &q_shifted[11:1];
      2:       all_ones_d = &q_shifted[25:2];
      default: all_ones_d = &q_shifted[53:1];
    endcase
    carry_full_d = all_ones_d &&
        vec_fp_format_pkg::increment(rm, sign_q, q_aligned[1], q_aligned[0], rem_nz);
    exp_n_d = (exp_r < min_exp) ? min_exp : exp_r;
    tiny_d = (exp_r < min_exp) && !((exp_r == (min_exp - 15'sd1)) && carry_full_d);
  end

  logic [WN-1:0] win;
  logic xsticky, tiny, inexact, ovf_gt, ovf_eq;
  logic signed [XW-1:0] exp_n;
  logic [10:0] ef0, ef1;
  logic [P:0] sig_r;
  logic up_d, inexact_d;
  assign up_d = vec_fp_format_pkg::increment(
      rm, sign_q, win[WN-P], win[WN-1-P], (|win[WN-2-P:0]) || xsticky
  );
  assign inexact_d = win[WN-1-P] || (|win[WN-2-P:0]) || xsticky;

  logic carry, hidden;
  always_comb begin
    case (fmt_q)
      1:       {carry, hidden} = sig_r[11:10];
      2:       {carry, hidden} = sig_r[24:23];
      default: {carry, hidden} = sig_r[53:52];
    endcase
  end

  always_ff @(posedge i_clk) begin
    o_valid <= 1'b0;
    if (i_rst) begin
      state         <= IDLE;
      early_exact_q <= 1'b0;
    end else begin
      unique case (state)
        IDLE:
        if (i_valid) begin
          fmt_q   <= i_fmt;
          op_sqrt <= i_sqrt;
          rm      <= i_rm;
          a_q     <= i_a;
          b_q     <= i_b;
          state   <= UNPACK;
        end
        UNPACK: begin
          sign_q       <= res_sign;
          spec_q       <= spec_hit;
          spec_flags_q <= spec_flags;
          spec_val_q   <= spec_val;
          sig_a        <= a.sig;
          sig_b        <= b.sig;
          exp_a        <= vec_fp_format_pkg::exponent(a, fmt_q);
          exp_b        <= vec_fp_format_pkg::exponent(b, fmt_q);
          lz_a         <= vec_fp_format_pkg::lz_total(vec_fp_format_pkg::lz_blocks({a.sig, 11'b0}));
          lz_b         <= vec_fp_format_pkg::lz_total(vec_fp_format_pkg::lz_blocks({b.sig, 11'b0}));
          state        <= spec_hit ? OUT : NORM;
        end
        NORM: begin
          sig_a <= sig_a << lz_a;
          sig_b <= sig_b << lz_b;
          exp_a <= exp_a - XW'(lz_a);
          exp_b <= exp_b - XW'(lz_b);
          state <= SETUP;
        end
        SETUP: begin
          // Division: quotient in [1, 2) with D1 = 2*sig_b and rem_0 in [D1/2, D1).
          // Square root: even exponent, radicand in [1, 4), Q_0 = 0, q3p1 = 1.
          // Exact power-of-2 divisor / power-of-4 radicand skips ITER and routes
          // through POST -> ROUND -> OUT for subnormal/overflow/rounding fidelity.
          early_exact_q <= 1'b0;
          divisor       <= sig_b;
          if (setup_fast_hit) begin
            rem   <= '0;
            rad   <= '0;
            cnt   <= 5'd0;
            exp_r <= op_sqrt ? (exp_a >>> 1) : (exp_a - exp_b);
            if (op_sqrt) begin
              q <= (fmt_q == 2'd1) ? {42'd0, 1'b1, 10'd0, 1'b0} :
                   (fmt_q == 2'd2) ? {28'd0, 1'b1, 23'd0, 2'b0} :
                   {1'b1, 52'd0, 1'b0};
            end else begin
              q <= (fmt_q == 2'd1) ? {42'd0, sig_a[52:42], 1'b0} :
                   (fmt_q == 2'd2) ? {28'd0, sig_a[52:29], 2'b0} :
                   {sig_a, 1'b0};
            end
            state <= POST;
          end else begin
            q   <= '0;
            cnt <= (fmt_q == 2'd1) ? 5'd5 : (fmt_q == 2'd2) ? 5'd12 : 5'd26;
            if (op_sqrt) begin
              rem   <= '0;
              rad   <= exp_a[0] ? {sig_a, 1'b0} : {1'b0, sig_a};
              q3p1  <= 55'd1;
              exp_r <= exp_even >>> 1;
            end else begin
              rad  <= '0;
              q3p1 <= {2'b0, sig_b} + {1'b0, sig_b, 1'b0};
              if (sig_a < sig_b) begin
                rem   <= RemW'({sig_a, 1'b0});
                exp_r <= exp_a - exp_b - 15'sd1;
              end else begin
                rem   <= RemW'(sig_a);
                exp_r <= exp_a - exp_b;
              end
            end
            state <= ITER;
          end
        end
        ITER: begin
          if (iter_early_exit) begin
            early_exact_q <= 1'b1;
            state         <= POST;
          end else begin
            q   <= {q[P-2:0], digit};
            rem <= rem_next;
            if (op_sqrt) begin
              rad  <= {rad[P-4:0], 4'b0};
              q3p1 <= {1'b0, q3p1_next};
            end
            if (cnt == 5'd0) state <= POST;
            else cnt <= cnt - 5'd1;
          end
        end
        POST: begin
          win     <= win_shifted;
          xsticky <= rem_nz || |(win_in & rmask_d);
          exp_n   <= exp_n_d;
          tiny    <= tiny_d;
          state   <= ROUND;
        end
        ROUND: begin
          sig_r   <= {1'b0, win[WN-1-:P]} + (P + 1)'(up_d);
          inexact <= inexact_d;
          ovf_gt  <= exp_n > max_exp;
          ovf_eq  <= exp_n == max_exp;
          ef0     <= 11'(exp_n + max_exp);
          ef1     <= 11'(exp_n + (max_exp + 15'sd1));
          state   <= OUT;
        end
        OUT: begin
          o_valid       <= 1'b1;
          o_flags       <= '0;
          early_exact_q <= 1'b0;
          if (spec_q) begin
            o_result <= spec_val_q;
            o_flags  <= spec_flags_q;
          end else if (ovf_gt || (ovf_eq && carry)) begin
            o_flags  <= 5'b00101;
            o_result <= vec_fp_format_pkg::overflow_fp(fmt_q, sign_q, rm);
          end else begin
            o_result <= vec_fp_format_pkg::encode_fp(
                fmt_q, sign_q, carry ? ef1 : (hidden ? ef0 : '0), sig_r[51:0]
            );
            o_flags <= {3'b000, inexact && tiny, inexact};
          end
          state <= IDLE;
        end
        default: state <= IDLE;
      endcase
    end
  end

`ifndef SYNTHESIS
`ifndef FORMAL
  logic range_reset_seen_q;
  initial range_reset_seen_q = 1'b0;
  always @(posedge i_clk) begin
    if (i_rst) range_reset_seen_q <= 1'b1;
    else if (range_reset_seen_q && state == ITER) begin
      // Only an incoming partial root needs to fit the trial slices.
      // The last digit expands the result and leaves ITER.
      if (op_sqrt) begin
        p_root_fits : assert (q[53:52] == '0 && rem[56:53] == '0 && !q3p1[54]);
        p_root_rem : assert (rem <= {4'd0, q[51:0], 1'b0});
        p_root_digit : assert (sq_rem_next <= {2'd0, q[51:0], sq_digit, 1'b0});
      end else begin
        p_div_rem : assert (rem < {3'd0, divisor, 1'b0});
        p_div_reduced : assert (div_rem_next < {3'd0, divisor, 1'b0});
      end
    end
  end
`endif
`endif

endmodule
